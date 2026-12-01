from __future__ import annotations

import base64
import binascii
import json
import sys

from . import cell_cnd, cell_link, condition_files, controller_files

GET_PATHS = ("/api/controller-files", "/api/controller-files/entry", "/api/controller-files/cell",
             "/api/controller-files/fetch", "/api/controller-files/send")
POST_PATHS = ("/api/controller-files", "/api/controller-files/fetch", "/api/controller-files/send",
              "/api/controller-files/send/withdraw")
CELL_POST_PATHS = POST_PATHS[1:]
MAX_CELL_REQUEST_BYTES = 4096

MAX_REQUEST_BYTES = 3 * 4 * -(-condition_files.MAX_BYTES // 3) + 4096


def _decode(files) -> dict[str, bytes]:
    if not isinstance(files, dict) or set(files) != set(controller_files.FILES):
        raise ValueError("Upload ARCSRT.CND, ARCEND.CND and WEAV.CND together.")
    out = {}
    for kind, text in files.items():
        if not isinstance(text, str):
            raise ValueError("Each file is sent as base64 text.")
        try:
            out[kind] = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(f"{controller_files.FILES[kind]} was not valid base64.") from None
    return out


def _one(query: dict, key: str) -> str:
    values = query.get(key, [""])
    return values[0] if isinstance(values, list) and len(values) == 1 else ""


def _cell_post(handler, root, path: str, email: str, *, workspace, cell_key, live_running, log, run) -> dict:
    obj = json.loads(handler._read_run_body(MAX_CELL_REQUEST_BYTES))
    if not isinstance(obj, dict):
        raise ValueError("Send a JSON object.")
    try:
        cell_link.load_key(cell_key)
    except cell_link.NotConfigured:
        raise cell_cnd.Refused("not_configured", "The cell link is not configured on this server.") from None
    except cell_link.KeyUnavailable:
        raise cell_cnd.Refused("unavailable", "The cell link is unavailable on this server.") from None
    if path == "/api/controller-files/fetch":
        if obj:
            raise ValueError("A fetch takes no fields.")
        record = cell_cnd.request_fetch(root, workspace=workspace, by=email)
        log(f"cnd-fetch-{record['id']}")
        return {"fetch": cell_cnd.public(record)}
    if path == "/api/controller-files/send":
        required = {"snapshot", "base", "diff_sha256", "looked_by", "typed"}
        if not required <= set(obj) <= required | {"build_id"}:
            raise ValueError("Send snapshot, base, diff_sha256, looked_by, typed and an optional build_id only.")
        record = cell_cnd.request_send(root, workspace=workspace, by=email, snapshot=obj["snapshot"],
                                       base=obj["base"], diff=obj["diff_sha256"], looked_by=obj["looked_by"],
                                       typed=obj["typed"], target=run(obj.get("build_id")),
                                       live_running=bool(live_running()))
        log("cnd-send-{}-{}".format(record["id"], "+".join(item["name"] for item in record["files"].values())))
        return {"send": cell_cnd.public(record)}
    if set(obj) != {"id"}:
        raise ValueError("Withdraw takes the send id only.")
    record = cell_cnd.withdraw(root, obj["id"], workspace=workspace, by=email)
    log(f"cnd-withdraw-{record['id']}")
    return {"send": cell_cnd.public(record)}


def dispatch(handler, root, path: str, method: str, query: dict, *, workspace=None, cell_key=None,
             live_running=lambda: False, log=lambda outcome: None,
             run=lambda build_id=None: None) -> None:

    who = getattr(handler, "waam_who", None) or {}
    email = who.get("email")
    if not email or who.get("guest"):
        handler._json(403, {"ok": False, "error": "Sign in to use controller files."})
        return
    try:
        if method == "POST" and path in CELL_POST_PATHS:
            result = _cell_post(handler, root, path, email, workspace=workspace, cell_key=cell_key,
                                live_running=live_running, log=log, run=run)
        elif method == "POST":
            obj = json.loads(handler._read_run_body(MAX_REQUEST_BYTES))
            if not isinstance(obj, dict) or "files" not in obj or set(obj) - {"files", "note"}:
                raise ValueError("Send files (and an optional note) only.")
            result = controller_files.store(root, _decode(obj["files"]), uploaded_by=email,
                                            note=obj.get("note", ""))
        elif path == "/api/controller-files":
            result = {"snapshots": [controller_files.public(meta) for meta in controller_files.snapshots(root)]}
        elif path == "/api/controller-files/cell":
            result = cell_cnd.status(root)
        elif path == "/api/controller-files/fetch":
            fetch = cell_cnd.get(root, _one(query, "id"))
            if fetch["op"] != "fetch":
                raise cell_link.NotFound("fetch not found")
            result = {"fetch": fetch}
            if fetch["state"] == "done":
                result["snapshot"] = controller_files.public(controller_files._snapshot(root, fetch["snapshot"]))
        elif path == "/api/controller-files/send":
            result = {"preview": cell_cnd.preview(root, _one(query, "snapshot"), workspace)}
        else:
            result = controller_files.entry_view(root, query.get("snapshot", [""])[0] or None,
                                                 query.get("kind", [""])[0], query.get("n", [""])[0])
        handler._json(200, {"ok": True, **result})
    except cell_cnd.Refused as exc:
        status = 503 if exc.reason in ("not_configured", "unavailable") else 409
        handler._json(status, {"ok": False, "error": str(exc), "reason": exc.reason})
    except cell_link.Conflict as exc:
        handler._json(409, {"ok": False, "error": str(exc), "reason": "conflict"})
    except (FileNotFoundError, cell_link.NotFound) as exc:
        handler._json(404, {"ok": False, "error": str(exc) or "No such controller file snapshot."})
    except RecursionError:
        handler._json(400, {"ok": False, "error": "The request nests too deeply."})
    except (ValueError, TypeError) as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
    except OSError as exc:
        print(f"[waam] controller-files {method} failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        handler._json(500, {"ok": False, "error": "Controller files could not be saved or read. Nothing was changed."})
