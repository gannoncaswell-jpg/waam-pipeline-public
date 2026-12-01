from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
from pathlib import Path
import stat
import threading

from . import record_store as records, runs
from .job_archive import safe_read

DIRECTORY = "_run-trash"
RETENTION = dt.timedelta(days=7)
LOG = logging.getLogger(__name__)
STATES = {"trashed", "restored", "purging", "purged"}


def _now(now=None):
    return runs._now(now).astimezone(dt.timezone.utc)


def _path(root, workspace, run_id):
    runs._workspace(workspace)
    runs._run_id(run_id)
    path = Path(root).absolute() / workspace / DIRECTORY / (run_id + ".json")
    runs._no_links(path)
    return path


def read(root, workspace, run_id):
    path = _path(root, workspace, run_id)
    try:
        body = safe_read(path, 1024 * 1024)
    except FileNotFoundError:
        return None
    return validate(json.loads(body), workspace, run_id)


def validate(data, workspace, run_id):
    runs._workspace(workspace)
    runs._run_id(run_id)
    if (type(data) is not dict or data.get("schema") != "run-trash/1" or data.get("workspace") != workspace
            or data.get("run") != run_id or data.get("state") not in STATES):
        raise records.RecoveryRequired("Invalid run trash journal.")
    deadline = dt.datetime.fromisoformat(data["purge_after"])
    if deadline.tzinfo is None:
        raise records.RecoveryRequired("Invalid run trash deadline.")
    records._digest(data["source_sha256"])
    records._uuid(data["operation_id"], "op_")
    for operation in data.get("history_operations", []):
        records._uuid(operation, "op_")
    return data


def _revision(data):
    return hashlib.sha256(records._json(data)).hexdigest() if data else None


def hidden(root, workspace, run_id):
    data = read(root, workspace, run_id)
    return None if data is None else data["state"] != "restored"


def erased(root, workspace, run_id):
    data = read(root, workspace, run_id)
    return bool(data and data["state"] in ("purging", "purged"))


def entries(root):
    root = Path(root)
    runs._no_links(root)
    for workspace in sorted(root.iterdir()) if root.exists() else []:
        if not runs.WORKSPACE_RE.fullmatch(workspace.name):
            continue
        folder = workspace / DIRECTORY
        runs._no_links(folder)
        if folder.exists():
            for path in sorted(folder.glob("*.json")):
                yield read(root, workspace.name, path.stem)


def lifecycle(root, record, *, admin=False, now=None):
    data = read(root, record["workspace"], record["run"])
    active = data is not None and data["state"] != "restored"
    return {"trash_revision": _revision(data), "trashed": active,
            "purge_after": data["purge_after"] if active else None,
            "can_trash": admin and record["status"] == "finished" and not active,
            "can_restore_trash": bool(admin and data and data["state"] == "trashed"
                                      and _now(now) < dt.datetime.fromisoformat(data["purge_after"]))}


def _write(root, data):
    path = _path(root, data["workspace"], data["run"])
    records._atomic(path, records._json(data))
    records._sync_dir(path.parent)


def change(root, actor, run_id, *, admin=False, action, revision: str, history_revision,
           trash_revision, operation_id, reason, confirmation, now=None):
    from . import run_history, run_log_store
    if not admin:
        raise run_log_store.ManageRefused("Only an administrator can move runs to Trash or restore them.")
    actor = run_log_store._actor(actor)
    runs._run_id(run_id)
    records._uuid(operation_id, "op_")
    if action not in ("trash", "restore-trash"):
        raise ValueError("Invalid trash action.")
    reason = runs._text(reason, "reason", 1000).strip()
    if not reason or confirmation != run_id:
        raise ValueError("Enter a reason and type the exact run ID to confirm.")
    request_sha = records._sha(records._json([actor, action, run_id, revision, history_revision,
                                              trash_revision, operation_id, reason, confirmation]))
    with run_log_store._CATALOG_LOCK:
        workspace = run_log_store._locate(root, run_id)
        store = run_history.store_for(root, workspace, actor)
        with store._boundary(), runs._lock(workspace, root):
            current = read(root, workspace, run_id)
            if current and current["operation_id"] == operation_id:
                if current["request_sha256"] != request_sha:
                    raise records.Conflict("Operation ID already used with different input.")
            else:
                if _revision(current) != trash_revision:
                    raise records.Conflict("This run's Trash status changed. Reload before continuing.")
                record, actual = run_log_store._read(root, workspace, run_id)
                amendment = run_history.history(root, workspace, run_id, actor)
                if actual != revision or (amendment.sha256 if amendment else None) != history_revision:
                    raise records.Conflict("This run changed. Reload before continuing.")
                if record["status"] != "finished" or not runs._sealed(root, workspace, record):
                    raise ValueError("Finish the run before moving it to Trash.")
                moment = _now(now)
                if action == "trash":
                    if current and current["state"] != "restored":
                        raise records.Conflict("This run is already in Trash.")
                    _check_pending_sends(root, workspace, run_id)
                    data = {"schema": "run-trash/1", "workspace": workspace, "run": run_id,
                            "source_sha256": actual, "purge_after": (moment + RETENTION).isoformat(),
                            "state": "trashed", "events": list(current["events"]) if current else []}
                else:
                    if not current or current["state"] != "trashed":
                        raise records.Conflict("This run is not available to restore.")
                    if moment >= dt.datetime.fromisoformat(current["purge_after"]):
                        raise records.Conflict("The seven-day restore period has expired.")
                    data = {**current, "state": "restored", "events": list(current["events"])}
                data["events"].append({"actor": actor, "action": action, "at": moment.isoformat(), "reason": reason})
                data.update(operation_id=operation_id, request_sha256=request_sha)
                _write(root, data)
        run_log_store._refresh_after_write(root)
    return run_log_store.get_run(root, actor, run_id, admin=True)


def _check_pending_sends(root, workspace, run_id):
    from . import cell_link
    folder = Path(root) / cell_link.DIRNAME
    with cell_link._LOCK:
        for item in cell_link._jobs_unlocked(folder, fail_closed=True):
            if (item["workspace"] == workspace and item["run"] == run_id
                    and item["state"] in ("pending", "claimed")):
                raise records.Conflict("This run has a pending cell upload. Resolve it before deleting the run.")


def _tree(path, root):

    runs._no_links(path)
    if not path.exists():
        return []
    if path.resolve() == root.resolve() or root.resolve() not in path.resolve().parents:
        raise ValueError("Deletion target is outside the saves directory.")
    info = path.lstat()
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return [path]
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Deletion target must contain only private regular files and directories.")
    result = []
    for child in path.iterdir():
        result.extend(_tree(child, root))
    return [*result, path]


def _erase(path, root):
    for item in _tree(path, root):
        runs._no_links(item)
        if item.is_dir():
            item.rmdir()
        else:
            item.unlink()
    if path.parent.exists():
        records._sync_dir(path.parent)


def _history_operations(store, workspace, run_id):
    ref = records.Ref(workspace, "run-history", run_id)
    result = []
    for operation in (store.root / records.TRANSACTIONS).iterdir():
        if operation.name.startswith("."):
            continue
        manifest = store._manifest(operation)
        refs = [records.Ref(**item["ref"]) for item in manifest["entries"]]
        if ref in refs:
            if refs != [ref]:
                raise records.RecoveryRequired("Run recovery history shares a transaction with another record.")
            result.append(operation.name)


    asset_prefix = f"_run-history/{run_id}/assets/"
    def uses_history(value):
        if isinstance(value, list):
            return any(uses_history(item) for item in value)
        if not isinstance(value, dict):
            return False
        if value.get("workspace") == workspace and (
                (value.get("kind") == "run-history" and value.get("id") == run_id)
                or str(value.get("path", "")).startswith(asset_prefix)):
            return True
        return any(uses_history(item) for item in value.values())
    for ws in store.root.iterdir():
        if not runs.WORKSPACE_RE.fullmatch(ws.name):
            continue
        for collection, _ in records.COLLECTIONS.values():
            base = ws / collection
            runs._no_links(base)
            for path in base.glob("*/revisions/*.json") if base.exists() else []:
                if path.parent.parent == store._folder(ref):
                    continue
                if uses_history(json.loads(safe_read(path, records.MAX_REVISION_BYTES))):
                    raise records.RecoveryRequired("Run recovery evidence is referenced by another record.")
    return result


def _purge(root, entry, now):
    from . import run_history, run_log_store, run_presentation
    ws, run_id = entry["workspace"], entry["run"]
    with run_log_store._CATALOG_LOCK:
        store = run_history.store_for(root, ws, "run-trash-worker")
        with store._boundary(), runs._lock(ws, root):
            data = read(root, ws, run_id)
            if data["state"] not in ("trashed", "purging") or now < dt.datetime.fromisoformat(data["purge_after"]):
                return False
            archive = runs._folder(root, ws, run_id)
            history = store._folder(records.Ref(ws, "run-history", run_id))
            presentation = run_presentation._path(root, ws, run_id)
            if data["state"] == "trashed":
                record, actual = run_log_store._read(root, ws, run_id)
                if actual != data["source_sha256"] or record["status"] != "finished" or not runs._sealed(root, ws, record):
                    raise records.RecoveryRequired("Trashed run changed; deletion requires reconciliation.")
                _check_pending_sends(root, ws, run_id)
                operations = _history_operations(store, ws, run_id)
                for path in [archive, history, presentation,
                             *(store.root / records.TRANSACTIONS / op for op in operations)]:
                    _tree(path, store.root)
                data.update(state="purging", history_operations=operations)
                _write(root, data)
            _erase(archive, store.root)
            _erase(history, store.root)
            _erase(presentation, store.root)
            for operation in data["history_operations"]:
                source = store.root / records.TRANSACTIONS / operation
                staging = store.root / ws / DIRECTORY / "pending" / run_id / operation
                runs._no_links(source)
                runs._no_links(staging)
                if source.exists():
                    if staging.exists():
                        raise records.RecoveryRequired("Duplicate pending history erasure.")
                    staging.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(source, staging)
                    records._sync_dir(source.parent)
                    records._sync_dir(staging.parent)
                _erase(staging, store.root)
            data.update(state="purged", purged_at=now.isoformat())
            _write(root, data)
        run_log_store._refresh_after_write(root)
    return True


def run_once(root, *, now=None, stop=None):
    results = []
    for entry in entries(root):
        if stop is not None and stop.is_set():
            break
        if entry["state"] not in ("trashed", "purging"):
            continue
        try:
            if _purge(root, entry, _now(now)):
                results.append(entry["run"])
        except (OSError, ValueError, RuntimeError, LookupError):
            LOG.exception("Run deletion deferred for %s", entry["run"])
    return results


def start(root, *, interval=60):
    stop = threading.Event()
    def work():
        while not stop.is_set():
            try:
                run_once(root, stop=stop)
            except (OSError, ValueError, RuntimeError, LookupError):
                LOG.exception("Run Trash cleanup deferred")
            stop.wait(interval)
    threading.Thread(target=work, name="fred-run-trash", daemon=True).start()
    return stop
