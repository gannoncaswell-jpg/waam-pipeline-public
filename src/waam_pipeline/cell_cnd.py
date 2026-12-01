from __future__ import annotations

import base64
import binascii
import hashlib
import math
import re
import secrets
from pathlib import Path

from . import cell_link, condition_files, controller_files, runs
from .job_archive import safe_read

DIRNAME = "cnd"
TTL_S = 600
MIN_AGENT = (1, 6, 0)
MAX_RESULT_BODY = 4 * ((3 * condition_files.MAX_BYTES + 2) // 3) + 64 * 1024
FETCH_STATES = ("pending", "claimed", "done", "failed", "expired")
SEND_STATES = ("pending", "claimed", "pending_pendant", "verified", "refused", "failed", "expired",
               "withdrawn")
ACTIVE = ("pending", "claimed")
FILES = controller_files.FILES
KIND_OF = {name: kind for kind, name in FILES.items()}
PREFIX = {"asf": "ASF", "aef": "AEF", "wev": "WEV"}
PENDING_TEXT = (
    "Placed in CND/ on the controller. Controller Ethernet documentation does not confirm the controller "
    "applies a condition file written over FTP, so this is pending pendant load: check the entries on "
    "the pendant (ARC START COND. / ARC END COND. / WEAVING), load the file from USB if they did not "
    "change, then Fetch from cell. It is verified only when a fetch matches what was sent."
)
_ID_RE = re.compile(r"[0-9a-f]{32}")
_HEX_64_RE = re.compile(r"[0-9a-f]{64}")
_VERSION_RE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)")


class Refused(ValueError):


    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _root(saves) -> Path:
    path = cell_link._root(saves) / DIRNAME
    runs._no_links(path)
    return path


def _path(root: Path, op_id: str, suffix: str) -> Path:
    if not isinstance(op_id, str) or not _ID_RE.fullmatch(op_id):
        raise ValueError("invalid controller-file request id")
    return root / f"{op_id}{suffix}"


def _bytes_path(root: Path, op_id: str, kind: str) -> Path:
    if kind not in FILES:
        raise ValueError("invalid condition file kind")
    return _path(root, op_id, f".{kind}.CND")


def _valid(record) -> bool:
    if not isinstance(record, dict) or record.get("v") != 1:
        return False
    if not isinstance(record.get("id"), str) or not _ID_RE.fullmatch(record["id"]):
        return False
    if type(record.get("seq")) is not int or record["seq"] < 1:
        return False
    op = record.get("op")
    states = FETCH_STATES if op == "fetch" else SEND_STATES if op == "send" else None
    if states is None or record.get("state") not in states:
        return False
    try:
        runs._workspace(record.get("workspace"))
    except ValueError:
        return False
    created = record.get("created_s")
    if isinstance(created, bool) or not isinstance(created, (int, float)) or not math.isfinite(created):
        return False
    if not all(isinstance(record.get(key), str) for key in ("by", "created")):
        return False
    files = record.get("files")
    if files is not None:
        if not isinstance(files, dict) or not set(files) <= set(FILES) or not files:
            return False
        for kind, item in files.items():
            if not isinstance(item, dict) or item.get("name") != FILES[kind] \
                    or not isinstance(item.get("sha256"), str) or not _HEX_64_RE.fullmatch(item["sha256"]) \
                    or type(item.get("bytes")) is not int or not 0 < item["bytes"] <= condition_files.MAX_BYTES:
                return False
    if op == "send":
        if not isinstance(files, dict) or not all(
                isinstance(item.get("base_sha256"), str) and _HEX_64_RE.fullmatch(item["base_sha256"])
                for item in files.values()):
            return False
        if not all(isinstance(record.get(key), str) for key in ("snapshot", "base", "base_fetch", "looked_by")):
            return False
    elif record["state"] == "done" and (files is None or set(files) != set(FILES)):
        return False
    return True


def _read(path: Path):
    if not _ID_RE.fullmatch(path.stem):
        return None
    try:
        record = cell_link.parse_json(safe_read(path, cell_link.MAX_BODY))
    except (OSError, ValueError):
        return None
    return record if _valid(record) and record["id"] == path.stem else None


def _records(root: Path, *, fail_closed=True) -> list[dict]:
    runs._no_links(root)
    if not root.exists():
        return []
    if not root.is_dir():
        raise ValueError("invalid controller-file request store")
    out = []
    for path in root.iterdir():
        if path.suffix != ".json":
            continue
        record = _read(path)
        if record is None:
            if fail_closed:
                raise ValueError(f"controller-file request store has an unreadable record {path.name}")
            continue
        out.append(record)
    out.sort(key=lambda item: item["seq"])
    return out


def _write(root: Path, record: dict) -> None:
    path = _path(root, record["id"], ".json")
    runs._atomic(path, cell_link._json(record))
    cell_link._fsync_directory(path.parent)


def _since(record: dict, key: str) -> float:
    value = record.get(key)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) \
        else record["created_s"]


def _stuck(record: dict, moment: float) -> bool:

    return record["op"] == "send" and record["state"] == "claimed" \
        and not 0 <= moment - _since(record, "claimed_s") < TTL_S


def _expire(root: Path, records: list[dict], moment: float) -> None:
    for record in records:


        if record["state"] == "pending":
            started = record["created_s"]
        elif record["state"] == "claimed" and record["op"] == "fetch":
            started = _since(record, "claimed_s")
        else:
            continue
        if 0 <= moment - started < TTL_S:
            continue
        record["state"] = "expired"
        record["finished_at"] = cell_link._iso(moment)
        record["detail"] = "expired 10 minutes after it was requested; nothing was sent" \
            if record["op"] == "send" else "expired 10 minutes after it was requested"
        _write(root, record)


def _latest_fetch(records: list[dict]) -> dict | None:
    done = [item for item in records if item["op"] == "fetch" and item["state"] == "done"
            and isinstance(item.get("snapshot"), str)]
    return done[-1] if done else None


def _version(text) -> tuple[int, int, int] | None:
    match = _VERSION_RE.match(text) if isinstance(text, str) else None
    return tuple(int(part) for part in match.groups()) if match else None


def _box(root_saves, moment: float) -> dict | None:
    heartbeat = cell_link._read_heartbeat(cell_link._root(root_saves))
    if heartbeat is None or not 0 <= moment - heartbeat["last_seen"] < cell_link.ONLINE_S:
        return None
    return heartbeat


def _check_box(heartbeat: dict | None, *, send: bool) -> None:
    if heartbeat is None:
        raise Refused("offline", "The cell box has not reported in the last 45 s; check it is on.")
    version = _version(heartbeat.get("agent_version"))
    if version is None or version < MIN_AGENT:
        raise Refused("agent_version", "The cell box runs agent {}; controller files need {} or later.".format(
            heartbeat.get("agent_version"), ".".join(map(str, MIN_AGENT))))
    controller = heartbeat["controller"]
    link = controller.get("link")
    if isinstance(link, dict) and link.get("state") == "no_login":
        raise Refused("controller_link", cell_link.controller_no_login_text(link["since"]))
    if not send:
        return
    hardened = heartbeat["hardened"]
    if hardened.get("ftp_password_changed") is not True or hardened.get("acl_confirmed") is not True:
        raise Refused("hardening", "The cell box is not hardened, so it writes nothing to the controller.")
    if not cell_link._can_attempt_controller(controller):
        raise Refused("controller_link", controller.get("error") or cell_link.CONTROLLER_OFF_TEXT)
    if controller.get("running") is True:
        raise Refused("running", "A job is running (or held) on the controller. Send condition files only "
                                 "while nothing is running.")
    if controller.get("running") is not False:
        raise Refused("running", "The cell box can't tell whether a job is running (no fresh status from the "
                                 "arc recorder). Send condition files only while it reports nothing running.")


def _new_id(root: Path) -> str:
    while True:
        op_id = secrets.token_hex(16)
        if not _path(root, op_id, ".json").exists():
            return op_id


def _base_record(records, op, workspace, by, moment) -> dict:
    return {"v": 1, "id": None, "seq": 1 + max((item["seq"] for item in records), default=0), "op": op,
            "state": "pending", "workspace": workspace, "by": by, "created": cell_link._iso(moment),
            "created_s": moment, "claimed_at": None, "finished_at": None, "detail": None, "files": None}


def request_fetch(saves, *, workspace, by, now=None) -> dict:

    runs._workspace(workspace)
    if not isinstance(by, str) or not by:
        raise ValueError("invalid actor")
    root = _root(saves)
    with cell_link._LOCK:
        records = _records(root)
        moment = cell_link._moment(now)
        _expire(root, records, moment)
        _check_box(_box(saves, moment), send=False)
        for item in records:
            if item["state"] in ACTIVE and not _stuck(item, moment):
                raise Refused("busy", "A controller-file fetch or send is already waiting for the cell box.")
            if _stuck(item, moment):
                raise Refused("stuck", "The cell box took a send more than 10 minutes ago and never answered. "
                                       "Withdraw it on the Controller files card, then fetch.")
        record = _base_record(records, "fetch", workspace, by, moment)
        record.update(id=_new_id(root), snapshot=None, duplicate=None, host=None, agent_version=None)
        _write(root, record)
        return record


def _changed_numbers(entries: list[dict]) -> list[int]:
    return [item["number"] for item in entries]


def diff_sha256(base_fetch: str, files: list[dict]) -> str:

    parts = [base_fetch, *(f"{item['name']}:{item['sha256']}" for item in files if item["changed"])]
    return hashlib.sha256("\n".join(parts).encode("ascii")).hexdigest()


def phrase(files: list[dict], digest: str, in_use=()) -> str:


    parts = [f"{item['name']} {PREFIX[item['kind']]}#{','.join(str(n) for n in _changed_numbers(item['entries']))}"
             for item in files if item["changed"]]
    text = "SEND " + "; ".join(parts) + " DIFF " + digest[:6]
    return text + (" IN USE " + ",".join(in_use) if in_use else "")


def _job_bodies(saves, workspace) -> list[tuple[str, bytes]]:


    out = []
    jobs_root = cell_link._root(saves) / "jobs"
    for job in cell_link.jobs(saves):
        if job["state"] not in ("pending", "claimed", "uploaded"):
            continue
        if job["state"] == "uploaded":
            try:
                run = runs.load(saves, job["workspace"], job["run"])
            except (OSError, ValueError):
                continue
            if run.get("status") != "open" or runs._sealed(saves, job["workspace"], run):
                continue
        try:
            out.append((f"{job['name']} (cell queue)", safe_read(jobs_root / f"{job['id']}.JBI", runs.MAX_FILE_BYTES)))
        except (OSError, ValueError):
            continue
    if workspace is not None:
        try:
            run = runs.active(saves, workspace)
        except (OSError, ValueError):
            run = None
        if run is not None:
            folder = runs._folder(saves, workspace, run["run"])
            for item in run.get("files") or []:
                if item.get("kind") in runs._JBI_KINDS and str(item.get("name", "")).upper().endswith(".JBI"):
                    try:
                        out.append((f"{item['name']} (run {run['run']})",
                                    safe_read(folder / item["name"], runs.MAX_FILE_BYTES)))
                    except (OSError, ValueError):
                        continue
    return out


def in_use(saves, workspace=None) -> dict[str, set[int]]:

    used = {kind: set() for kind in FILES}
    for _, body in _job_bodies(saves, workspace):
        for kind, numbers in controller_files.called_numbers(body).items():
            used[kind].update(numbers)
    return used


def preview(saves, snapshot_id, workspace=None) -> dict:

    if not isinstance(snapshot_id, str) or not controller_files.ID_RE.fullmatch(snapshot_id):
        raise ValueError("Choose a snapshot to send.")
    root = _root(saves)
    with cell_link._LOCK:
        records = _records(root)
        base = _latest_fetch(records)
    if base is None:
        raise Refused("no_fetch", "Fetch from cell first: a send is compared with what the controller holds.")
    meta = controller_files._snapshot(saves, snapshot_id)
    files = []
    for kind, name in FILES.items():
        new_sha = meta["files"][kind]["sha256"]
        base_sha = base["files"][kind]["sha256"]
        entries = []
        if new_sha != base_sha:
            _, old_table = controller_files.load(saves, base["snapshot"], kind)
            _, new_table = controller_files.load(saves, snapshot_id, kind)
            entries = condition_files.compare(old_table, new_table)
        files.append({"kind": kind, "name": name, "changed": new_sha != base_sha, "sha256": new_sha,
                      "base_sha256": base_sha, "bytes": meta["files"][kind]["bytes"], "entries": entries})
    protected = [f"{PREFIX[item['kind']]}#{n}" for item in files for n in _changed_numbers(item["entries"])
                 if n in condition_files.PROTECTED[item["kind"]]]
    used = in_use(saves, workspace)
    live = [f"{PREFIX[item['kind']]}#{n}" for item in files for n in _changed_numbers(item["entries"])
            if n in used[item["kind"]]]
    changed = any(item["changed"] for item in files)
    digest = diff_sha256(base["id"], files)
    return {"snapshot": controller_files.public(meta),
            "base": {"fetch": base["id"], "snapshot": base["snapshot"], "fetched_at": base["finished_at"],
                     "by": base["by"], "host": base.get("host")},
            "files": files, "changed": changed, "protected": protected, "in_use": live,
            "diff_sha256": digest, "confirm_phrase": phrase(files, digest, live) if changed else None}


def _clean_name(value, what) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 80 or not value.isprintable():
        raise Refused("confirm", f"Type {what}.")
    return value.strip()


def resolve_run(saves, workspace, actor, build_id=None) -> dict | None:


    from . import build_routes, record_store, run_contexts
    if build_id is not None:
        if not isinstance(build_id, str):
            raise ValueError("invalid build id")
        try:
            store = build_routes.store_for(saves, workspace, actor)
            context = run_contexts.RunContexts(store).open_context(
                actor, record_store.Ref(workspace, "build", build_id))
        except (record_store.Conflict, record_store.RecoveryRequired, FileNotFoundError, PermissionError,
                ValueError) as exc:
            raise Refused("build_run", f"That build's run cannot take the sent files: {exc}"[:300]) from None
        return None if context is None else {"run": context.ref.id, "build_id": build_id}
    record = runs.active(saves, workspace)
    if record is None:
        return None
    if runs._bound(saves, workspace, record["run"]):
        raise Refused("build_run", "The open run belongs to a saved build. Send from that build so the sent "
                                   "files are filed into its run.")
    return {"run": record["run"], "build_id": None}


def request_send(saves, *, workspace, by, snapshot, base, looked_by, typed, diff=None, target=None,
                 live_running=False, now=None) -> dict:


    runs._workspace(workspace)
    if not isinstance(by, str) or not by:
        raise ValueError("invalid actor")
    looked_by = _clean_name(looked_by, "who looked at the diff")
    if not isinstance(typed, str):
        raise Refused("confirm", "Type the confirmation shown under the diff.")
    if target is not None:
        runs._run_id(target["run"])
    view = preview(saves, snapshot, workspace)
    root = _root(saves)
    with cell_link._LOCK:
        records = _records(root)
        moment = cell_link._moment(now)
        _expire(root, records, moment)
        latest = _latest_fetch(records)
        if latest is None or base != latest["snapshot"] or view["base"]["fetch"] != latest["id"] \
                or diff != view["diff_sha256"]:
            raise Refused("stale", "The controller's files or the snapshot changed since this diff. Review the "
                                   "new diff before sending.")
        if not view["changed"]:
            raise Refused("unchanged", "This snapshot matches what the controller holds; nothing to send.")
        if view["protected"]:
            raise Refused("protected", "The send would change {}, which is protected (a lab staff file); nothing "
                                       "was sent.".format(", ".join(view["protected"])))
        if typed.strip() != view["confirm_phrase"]:
            raise Refused("confirm", "The confirmation does not match. Type exactly: " + view["confirm_phrase"])
        _check_box(_box(saves, moment), send=True)
        if live_running:
            raise Refused("running", "The arc recorder shows a run in progress. Send condition files only "
                                     "while nothing is running.")
        for item in records:
            if item["state"] in ACTIVE:
                raise Refused("busy", "A controller-file fetch or send is already waiting for the cell box."
                              + (" It is stuck: withdraw it first." if _stuck(item, moment) else ""))
            if item["op"] == "send" and item["state"] == "pending_pendant":
                raise Refused("unverified", "The last send is still pending pendant load. Fetch from cell to "
                                            "verify it, or withdraw it, before sending again.")
        op_id = _new_id(root)
        files, entries = {}, {}
        for item in view["files"]:
            if not item["changed"]:
                continue
            _, body = controller_files.raw(saves, snapshot, item["kind"])
            if hashlib.sha256(body).hexdigest() != item["sha256"]:
                raise controller_files.SnapshotDamaged("snapshot changed while it was being queued")
            runs._atomic(_bytes_path(root, op_id, item["kind"]), body)
            files[item["kind"]] = {"name": item["name"], "sha256": item["sha256"], "bytes": len(body),
                                   "base_sha256": item["base_sha256"]}
            entries[item["kind"]] = _changed_numbers(item["entries"])
        record = _base_record(records, "send", workspace, by, moment)
        record.update(id=op_id, files=files, entries=entries, snapshot=snapshot, base=base,
                      base_fetch=latest["id"], looked_by=looked_by, confirm=view["confirm_phrase"],
                      diff_sha256=view["diff_sha256"], in_use=view["in_use"],
                      run=target["run"] if target else None, build_id=target["build_id"] if target else None,
                      base_files={kind: dict(item) for kind, item in latest["files"].items()},
                      result=None, last_check=None, verified_by=None, verified_at=None, withdrawn_by=None,
                      partial=None, run_filed=None)
        _write(root, record)
        return record


def _unsafe(record: dict) -> bool:
    return bool(record.get("partial") or (record.get("result") or {}).get("uncertain"))


def _evidence(records: list[dict], record: dict) -> dict | None:

    check = record.get("last_check") or {}
    fetch = next((item for item in records if item["id"] == check.get("fetch") and item["op"] == "fetch"
                  and item["state"] == "done"), None)
    if fetch is None or _since(fetch, "claimed_s") <= _since(record, "claimed_s"):
        return None
    return fetch


def withdraw(saves, op_id, *, workspace, by, now=None) -> dict:

    runs._workspace(workspace)
    root = _root(saves)
    with cell_link._LOCK:
        records = _records(root)
        moment = cell_link._moment(now)
        _expire(root, records, moment)
        record = next((item for item in records if item["id"] == op_id and item["op"] == "send"), None)
        if record is None:
            raise cell_link.NotFound("send not found")
        stuck = _stuck(record, moment)
        if record["state"] not in ("pending", "pending_pendant") and not stuck:
            raise cell_link.Conflict("only a pending send, one pending pendant load, or a claim older than "
                                     "10 minutes can be withdrawn")
        if record["state"] == "pending_pendant" and _unsafe(record) and _evidence(records, record) is None:

            raise Refused("fetch_first", "Fetch from cell first: this send may have left a file half-written, "
                                         "so it can be withdrawn only after a fetch shows what the controller "
                                         "holds.")
        was = record["state"]
        record["state"] = "withdrawn"
        record["withdrawn_from"] = was
        record["withdrawn_by"] = by
        record["finished_at"] = cell_link._iso(moment)
        record["detail"] = {
            "pending": "withdrawn before the cell box took it; nothing was sent",
            "pending_pendant": "withdrawn while pending pendant load; the controller may hold the sent files. "
                               "Fetch from cell to see what it holds.",
        }.get(was, "withdrawn while the cell box held it; whether any file landed is unknown. Fetch from cell "
                   "to see what the controller holds.")
        _write(root, record)
        return record


def claim(saves, *, now=None) -> dict | None:

    root = _root(saves)
    with cell_link._LOCK:
        records = _records(root, fail_closed=False)
        moment = cell_link._moment(now)
        _expire(root, records, moment)
        heartbeat = _box(saves, moment)
        for record in records:
            if record["state"] != "pending":
                continue
            try:
                _check_box(heartbeat, send=record["op"] == "send")
            except Refused:
                return None
            if record["op"] == "fetch":
                record["state"] = "claimed"
                record["claimed_at"] = cell_link._iso(moment)
                record["claimed_s"] = moment
                _write(root, record)
                return {"id": record["id"], "op": "fetch", "paths": [f"CND/{name}" for name in FILES.values()]}
            payload = []
            for kind, item in record["files"].items():
                try:
                    body = safe_read(_bytes_path(root, record["id"], kind), condition_files.MAX_BYTES)
                except (OSError, ValueError):
                    body = None
                if body is None or hashlib.sha256(body).hexdigest() != item["sha256"]:
                    record["state"] = "failed"
                    record["finished_at"] = cell_link._iso(moment)
                    record["detail"] = "queued bytes do not match their sha256; nothing was sent"
                    _write(root, record)
                    payload = None
                    break
                payload.append({"name": item["name"], "sha256": item["sha256"], "size": len(body),
                                "base_sha256": item["base_sha256"],
                                "b64": base64.b64encode(body).decode("ascii")})
            if payload is None:
                continue
            record["state"] = "claimed"
            record["claimed_at"] = cell_link._iso(moment)
            record["claimed_s"] = moment
            _write(root, record)
            return {"id": record["id"], "op": "send", "files": payload}
        return None


def _decode_files(files) -> dict[str, bytes]:
    if not isinstance(files, dict) or set(files) != set(FILES.values()):
        raise ValueError("a fetch returns ARCSRT.CND, ARCEND.CND and WEAV.CND")
    out = {}
    for name, item in files.items():
        if not isinstance(item, dict) or set(item) != {"b64", "sha256"}:
            raise ValueError("invalid fetched file")
        encoded, digest = item["b64"], item["sha256"]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((condition_files.MAX_BYTES + 2) // 3):
            raise ValueError("invalid fetched bytes")
        if not isinstance(digest, str) or not _HEX_64_RE.fullmatch(digest):
            raise ValueError("invalid fetched sha256")
        try:
            body = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("invalid fetched bytes") from exc
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("fetched bytes do not match their sha256")
        out[KIND_OF[name]] = body
    return out


def _detail(report) -> str | None:
    detail = report.get("detail")
    if detail is not None and not isinstance(detail, str):
        raise ValueError("invalid detail")
    return None if detail is None else detail[:2000]


def _numeric_equal(a: str, b: str) -> bool:
    try:
        return float(a) == float(b)
    except ValueError:
        return False


def _check_file(saves, root, record, kind, fetched_table, fetched_sha) -> dict:

    name = FILES[kind]
    sent = record["files"].get(kind)
    base_sha = (record.get("base_files") or {}).get(kind, {}).get("sha256") or (sent or {}).get("base_sha256")
    if sent is None:
        if base_sha is None or fetched_sha == base_sha:
            return {"name": name, "status": "matches", "entries": []}
        return {"name": name, "status": "changed_elsewhere", "entries": [],
                "words": f"{name} changed on the controller since the base fetch, not by this send"}
    if fetched_sha == sent["sha256"]:
        return {"name": name, "status": "matches", "entries": []}
    if fetched_sha == base_sha:
        return {"name": name, "status": "not_loaded", "entries": [],
                "words": f"{name} was NOT loaded: the controller still holds the file from before the send"}
    try:
        sent_table = condition_files.parse(safe_read(_bytes_path(root, record["id"], kind),
                                                     condition_files.MAX_BYTES), kind)
        changes = condition_files.compare(sent_table, fetched_table)
    except (OSError, ValueError):
        return {"name": name, "status": "differs", "entries": [],
                "words": f"{name} differs from what was sent (the sent copy could not be read to compare)"}
    numbers = [item["number"] for item in changes]
    if all(_numeric_equal(f["old"], f["new"]) for item in changes for f in item["fields"]):
        return {"name": name, "status": "normalized", "entries": numbers,
                "words": f"{name} was loaded but the controller wrote it differently (" + (
                    f"same values, different formatting in {PREFIX[kind]}#{','.join(map(str, numbers))})"
                    if numbers else "formatting only (values identical))")}
    return {"name": name, "status": "differs", "entries": numbers,
            "words": f"{name} holds neither what was sent nor what was there before "
                     f"({PREFIX[kind]}#{','.join(map(str, numbers[:20]))}{'...' if len(numbers) > 20 else ''})"}


def _verify_sends(saves, root: Path, records: list[dict], fetch: dict, moment: float) -> None:


    pending = [item for item in records if item["op"] == "send" and item["state"] == "pending_pendant"]
    if not pending:
        return
    tables = {kind: controller_files.load(saves, fetch["snapshot"], kind)[1] for kind in FILES}
    for record in pending:
        files = [_check_file(saves, root, record, kind, tables[kind], fetch["files"][kind]["sha256"])
                 for kind in FILES]
        bad = [item for item in files if item["status"] != "matches"]
        record["last_check"] = {"fetch": fetch["id"], "at": cell_link._iso(moment), "files": files,
                                "mismatched": [item["name"] for item in bad]}
        if bad:
            record["mismatch"] = "The Fetch from cell at {} does not match this send: {}.".format(
                cell_link._iso(moment), "; ".join(item["words"] for item in bad))
        else:
            record["state"] = "verified"
            record["mismatch"] = None
            record["verified_by"] = fetch["id"]
            record["verified_at"] = cell_link._iso(moment)
            record["detail"] = "verified: a Fetch from cell returned exactly the bytes that were sent, and the " \
                               "files it did not send are unchanged"
        _write(root, record)


def _finish_fetch(saves, root, records, record, report, heartbeat, moment) -> None:
    outcome = report.get("outcome")
    detail = _detail(report)
    if outcome == "failed":
        if "files" in report:
            raise ValueError("a failed fetch carries no files")
        record.update(state="failed", detail=detail or "fetch failed")
        return
    if outcome != "done":
        raise ValueError("invalid fetch outcome")
    files = _decode_files(report.get("files"))
    record["files"] = {kind: {"name": FILES[kind], "sha256": hashlib.sha256(body).hexdigest(),
                              "bytes": len(body)} for kind, body in files.items()}
    if not all(0 < item["bytes"] <= condition_files.MAX_BYTES for item in record["files"].values()):
        record.update(files=None, state="failed", detail="the controller returned an empty or oversized file")
        return
    for kind, body in files.items():
        runs._atomic(_bytes_path(root, record["id"], kind), body)
    host = heartbeat["controller"].get("host") if heartbeat else None
    version = heartbeat.get("agent_version") if heartbeat else None
    source = {"kind": "cell", "fetch_id": record["id"], "host": host, "fetched_at": cell_link._iso(moment),
              "agent_version": version}
    try:
        stored = controller_files.store(saves, files, uploaded_by=record["by"], note="Fetched from cell",
                                        source=source)
    except condition_files.ConditionFileError as exc:
        record.update(state="failed", detail=f"The controller's files did not read as condition files: {exc}"[:2000])
        record["files"] = None
        return
    record.update(state="done", detail=detail or "fetched", snapshot=stored["snapshot"]["id"],
                  duplicate=stored["duplicate"], host=host, agent_version=version)
    _verify_sends(saves, root, records, record, moment)


def _file_into_run(saves, record, stored_kinds) -> dict | None:


    if record.get("run") is None or not stored_kinds:
        return None
    root = _root(saves)
    filed, errors = [], []

    def already_filed() -> dict:
        try:
            run = runs.load(saves, record["workspace"], record["run"])
        except (OSError, ValueError):
            return {}
        return {item["sha256"]: item["name"] for item in run.get("files") or []
                if item.get("kind") == "CONTROLLER-CND"}

    def add_all():
        held = already_filed()
        for kind in stored_kinds:
            if record["files"][kind]["sha256"] in held:
                filed.append(held[record["files"][kind]["sha256"]])
                continue
            try:
                body = safe_read(_bytes_path(root, record["id"], kind), condition_files.MAX_BYTES)
                filed.append(runs.add_file(saves, record["workspace"], kind="CONTROLLER-CND", body=body,
                                           detail=FILES[kind].split(".")[0], ext="CND", source="workbench",
                                           run=record["run"], audit_actor=record["by"]))
            except (OSError, ValueError) as exc:
                errors.append(f"{FILES[kind]}: {exc}"[:300])

    if record.get("build_id"):
        from . import build_routes, record_store, run_contexts
        try:
            store = build_routes.store_for(saves, record["workspace"], record["by"])
            with run_contexts.RunContexts(store).bound(
                    record["by"], record_store.Ref(record["workspace"], "build", record["build_id"]),
                    run_id=record["run"], allow_archived=True):
                add_all()
        except (run_contexts.NoOpenRun, record_store.Conflict, record_store.RecoveryRequired,
                FileNotFoundError, PermissionError, OSError, ValueError) as exc:
            errors.append(f"build run: {exc}"[:300])
    else:
        add_all()
    return {"run": record["run"], "build_id": record.get("build_id"), "files": filed, "errors": errors}


def _finish_send(saves, record, report) -> None:
    outcome = report.get("outcome")
    if outcome not in ("sent", "refused", "failed"):
        raise ValueError("invalid send outcome")
    detail = _detail(report)
    stored = report.get("stored")
    readback = report.get("readback")
    if not isinstance(stored, list) or len(set(stored)) != len(stored) \
            or not all(isinstance(name, str) and name in KIND_OF and KIND_OF[name] in record["files"]
                       for name in stored):
        raise ValueError("invalid stored list")
    if not isinstance(readback, dict) or not set(readback) <= set(stored) or not all(
            isinstance(value, str) and _HEX_64_RE.fullmatch(value) for value in readback.values()):
        raise ValueError("invalid readback")
    if outcome == "sent" and set(stored) != {item["name"] for item in record["files"].values()}:
        raise ValueError("a completed send stored every file")
    uncertain = report.get("uncertain", False)
    if not isinstance(uncertain, bool) or (uncertain and outcome != "failed"):
        raise ValueError("invalid uncertain flag")
    in_flight = report.get("in_flight")
    if in_flight is not None and (not uncertain or in_flight not in KIND_OF
                                  or KIND_OF[in_flight] not in record["files"] or in_flight in stored):
        raise ValueError("invalid in-flight file")
    if outcome == "refused" and stored:
        raise ValueError("a refused send stored nothing")
    record["result"] = {"outcome": outcome, "detail": detail, "stored": stored, "uncertain": uncertain,
                        "in_flight": in_flight, "readback": readback,
                        "readback_identical": {name: readback[name] == record["files"][KIND_OF[name]]["sha256"]
                                               for name in readback}}
    if not stored and not uncertain:
        record.update(state=outcome, detail=detail or outcome)
        return

    record["partial"] = outcome != "sent"
    record["state"] = "pending_pendant"
    record["detail"] = PENDING_TEXT if outcome == "sent" else (
        "The send stopped ({}); {} reached CND/{}. ".format(
            detail or outcome, ", ".join(stored) or "no file is known to have",
            "; {} may be half-written".format(in_flight or ", ".join(
                item["name"] for item in record["files"].values() if item["name"] not in stored))
            if uncertain else "") + PENDING_TEXT)


def record_result(saves, report, *, now=None) -> dict:
    if not isinstance(report, dict) or report.get("op") not in ("fetch", "send"):
        raise ValueError("invalid controller-file result")
    op_id = report.get("id")
    root = _root(saves)
    _path(root, op_id, ".json")
    with cell_link._LOCK:
        records = _records(root, fail_closed=False)
        moment = cell_link._moment(now)
        _expire(root, records, moment)
        record = next((item for item in records if item["id"] == op_id), None)
        late = record is not None and record["op"] == "send" and record["state"] == "withdrawn" \
            and report["op"] == "send" and record.get("late_result") is None \
            and record.get("withdrawn_from") == "claimed"
        if late:

            probe = dict(record, state="claimed")
            _finish_send(saves, probe, report)
            record["late_result"] = probe["result"]
            if probe["result"]["stored"] or probe["result"]["uncertain"]:


                record.update(state="pending_pendant", result=probe["result"], partial=probe["partial"],
                              detail="The cell box answered after the send was withdrawn: " + probe["detail"])
        elif record is None or record["state"] != "claimed" or record["op"] != report["op"]:
            raise cell_link.Conflict("controller-file request is not claimed")
        elif record["op"] == "fetch":
            _finish_fetch(saves, root, records, record, report, _box(saves, moment), moment)
        else:
            _finish_send(saves, record, report)
        if not late:
            record["finished_at"] = cell_link._iso(moment)
        stored = [KIND_OF[name] for name in (record.get("result") or {}).get("stored") or []] \
            if record["op"] == "send" else []
        if stored and record.get("run"):

            record["run_filed"] = {"pending": True, "run": record["run"], "build_id": record.get("build_id"),
                                   "files": [], "errors": []}
        _write(root, record)

    if stored and record.get("run"):
        record = _complete_filing(saves, record)
    return record


def _complete_filing(saves, record: dict) -> dict:
    root = _root(saves)
    stored = [KIND_OF[name] for name in (record.get("result") or {}).get("stored") or []]
    filed = _file_into_run(saves, record, stored)
    with cell_link._LOCK:
        current = _read(_path(root, record["id"], ".json")) or record
        current["run_filed"] = filed
        _write(root, current)
    return current


def _retry_filing(saves, records: list[dict]) -> None:


    for record in records:
        if record["op"] == "send" and (record.get("run_filed") or {}).get("pending") is True:
            try:
                _complete_filing(saves, record)
            except (OSError, ValueError):
                continue


def blocking_warning(saves) -> str | None:

    root = _root(saves)
    with cell_link._LOCK:
        records = _records(root, fail_closed=False)
    for record in reversed(records):
        if record["op"] == "send" and record["state"] == "pending_pendant" \
                and (record.get("partial") or (record.get("result") or {}).get("uncertain")):
            return _warning(record)
    return None


def _warning(record: dict) -> str | None:
    result = record.get("result") or {}
    if record["state"] != "pending_pendant" or not (record.get("partial") or result.get("uncertain")):
        return None
    if result.get("in_flight"):
        return (f"{result['in_flight']} may be half-written on the controller — Fetch from cell and compare "
                "before running any job")
    if result.get("uncertain"):
        unknown = [item["name"] for item in record["files"].values() if item["name"] not in result["stored"]]
        return (f"{', '.join(unknown)} may be half-written on the controller — Fetch from cell and compare "
                "before running any job")
    return ("The send stopped part way: only {} reached the controller — Fetch from cell and compare before "
            "running any job").format(", ".join(result.get("stored") or []) or "no file")


def unverified_send(saves) -> str | None:


    root = _root(saves)
    with cell_link._LOCK:
        records = _records(root, fail_closed=False)
    pending = [item for item in records if item["op"] == "send" and item["state"] == "pending_pendant"]
    return pending[-1]["id"] if pending else None


_PUBLIC = ("id", "op", "state", "by", "created", "claimed_at", "finished_at", "detail", "files")
_PUBLIC_FETCH = ("snapshot", "duplicate", "host", "agent_version")
_PUBLIC_SEND = ("snapshot", "base", "base_fetch", "entries", "looked_by", "confirm", "diff_sha256", "in_use", "run",
                "build_id", "result", "last_check", "mismatch", "verified_by", "verified_at", "withdrawn_by",
                "partial", "run_filed", "late_result", "withdrawn_from")


def public(record: dict, moment: float | None = None) -> dict:
    keys = _PUBLIC + (_PUBLIC_FETCH if record["op"] == "fetch" else _PUBLIC_SEND)
    out = {key: record.get(key) for key in keys}
    if record["op"] == "send":
        out["warning"] = _warning(record)
        out["withdrawable"] = record["state"] in ("pending", "pending_pendant") or (
            moment is not None and _stuck(record, moment))
    return out


def get(saves, op_id, *, now=None) -> dict:
    root = _root(saves)
    _path(root, op_id, ".json")
    with cell_link._LOCK:
        records = _records(root, fail_closed=False)
        _expire(root, records, cell_link._moment(now))
        record = next((item for item in records if item["id"] == op_id), None)
    if record is None:
        raise cell_link.NotFound("controller-file request not found")
    return public(record, cell_link._moment(now))


def status(saves, *, now=None) -> dict:

    root = _root(saves)
    with cell_link._LOCK:
        records = _records(root, fail_closed=False)
        moment = cell_link._moment(now)
        _expire(root, records, moment)
        heartbeat = _box(saves, moment)
    _retry_filing(saves, records)
    with cell_link._LOCK:
        records = _records(root, fail_closed=False)
    fetches = [item for item in records if item["op"] == "fetch"]
    sends = [item for item in records if item["op"] == "send"]
    base = _latest_fetch(records)
    box = None
    if heartbeat is not None:
        controller = heartbeat["controller"]
        version = _version(heartbeat.get("agent_version"))
        box = {"online": True, "agent_version": heartbeat.get("agent_version"),
               "supported": version is not None and version >= MIN_AGENT, "host": controller.get("host"),
               "running": controller.get("running"), "link": controller.get("link"),
               "hardened": heartbeat["hardened"]}
    return {"box": box, "fetch": public(fetches[-1]) if fetches else None,
            "send": public(sends[-1], moment) if sends else None, "base": public(base) if base else None}
