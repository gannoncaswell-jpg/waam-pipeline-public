from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import threading
from contextlib import contextmanager
from pathlib import Path

from . import cell_link, runs
from .job_archive import safe_read

LOCK_FILE = "stage2-lock.json"
GUARD_FILE = ".stage2-lock.guard"


LEGACY_MARKER = "stage2-lock.legacy-done"


AUDIT_FILE = "stage2-lock-audit.jsonl"
GUARD_TIMEOUT_S = 5.0
MAX_BYTES = 256 * 1024
HISTORY_KEEP = 50
DRIVER_RE = re.compile(r"[0-9a-f]{32}")


HEARTBEAT_S = 10.0
FRESH_SLACK_S = 5.0
FRESH_S = 2 * HEARTBEAT_S + FRESH_SLACK_S


UTILITY_JOBS = frozenset({"CLEAN_R1"})


ROUTES = {
    "/api/stage2/status": "read",
    "/api/stage2/health": "read",
    "/api/stage2/lock": "lock",
    "/api/stage2/arm": "stage2",
    "/api/stage2/attest": "stage2",
    "/api/stage2/temperature": "stage2",
    "/api/stage2/retire": "stage2",
    "/api/programs/cycle": "export",
    "/api/programs/stage2-master": "export",
    "/api/cycle-import": "build",
    "/api/run/cycle-applied": "build",
    "/api/run/finish": "build",
    "/api/cell/send": "send",
    "/api/cell/cancel": "cancel",
    "/api/cell/fetch": "cell",
    "/api/cell/thermal/control": "cell",
    "/api/cell/status": "read",
    "/api/cell/live": "read",
    "/api/cell/var-fresh": "read",
    "/api/cell/thermal": "read",
    "/api/cell/thermal/image": "read",
    "/api/cell/thermal/preview": "read",
    "/api/cell/thermal/range-calibration": "read",
    "/api/controller-files": "local",
    "/api/controller-files/entry": "read",
    "/api/controller-files/cell": "read",
    "/api/controller-files/fetch": "cell",
    "/api/controller-files/send": "cell",
    "/api/controller-files/send/withdraw": "unwind",
    "/api/admin/thermal": "read",
    "/api/admin/thermal/calibrate": "cell",
    "/api/admin/thermal/cancel": "unwind",
    "/api/admin/thermal/monitor": "local",
    "/api/admin/thermal/monitor/csv": "read",
    "/api/admin/thermal/procedure": "local",
    "/api/admin/thermal/range-calibration": "local",
    "/api/admin/thermal/units": "local",
    "/api/admin/thermal/reference": "local",

    "/api/builds/create": "write",
    "/api/builds/save": "write",
    "/api/builds/source": "write",
    "/api/builds/copy": "write",
    "/api/builds/sheet": "write",
    "/api/builds/check": "write",
    "/api/builds/replay": "write",
    "/api/builds/revert": "write",
    "/api/builds/correct": "write",
    "/api/builds/library-source": "write",
    "/api/builds/working": "write",
    "/api/builds/working/discard": "write",
    "/api/builds/layer-plan": "write",
    "/api/builds/plate": "write",
    "/api/builds/fit": "write",
    "/api/builds/layer-history": "write",
    "/api/builds/touch": "local",
    "/api/records/save": "local",
    "/api/records/source": "write",
    "/api/records/asset": "read",
    "/api/setups/check": "local",
    "/api/programs/emit": "write",
    "/api/programs/gcode": "write",
    "/api/programs/ros2": "write",
    "/api/programs/sense": "write",
    "/api/programs/layer-touch": "write",
    "/api/programs/reindex-touch": "write",
    "/api/programs/reindex": "write",
    "/api/programs/recover": "write",
    "/api/logs/build-target": "write",
    "/api/logs/create": "local",
    "/api/logs/update": "local",
    "/api/logs/link": "local",
    "/api/logs/unlink": "local",
    "/api/logs/select-attempt": "local",
    "/api/logs/issue-amendment": "local",

    "/api/run/add": "write",
    "/api/run/temperature": "write",
    "/api/run/layer-row": "write",
    "/api/run/note": "write",
    "/api/var-dat": "write",
    "/api/reindex/setup": "write",
    "/api/reindex/source": "write",
    "/api/reindex/touches": "write",
    "/api/reindex/preview": "write",
    "/api/reindex/profile": "local",
    "/api/reindex/touch-job": "local",
    "/api/reindex/emit": "local",
    "/api/run-logs/update": "write",
    "/api/run-logs/add": "write",
    "/api/run-logs/width-record": "write",
    "/api/run-logs/width-void": "write",
    "/api/run-logs/delete-empty": "write",
    "/api/run-logs/restore": "write",
    "/api/run-logs/trash": "write",
    "/api/run-logs/restore-trash": "write",
    "/api/run-logs/drafts/file": "write",
    "/api/run-logs/packets": "write",
    "/api/run-logs/scans/confirm": "write",
    "/api/run-logs/start": "pin",
    "/api/run-logs/pin": "pin",
    "/api/run-logs/unpin": "pin",
    "/api/run-logs/drafts/start": "local",
    "/api/run-logs/drafts/dismiss": "local",
    "/api/run-logs/drafts/restore": "local",
    "/api/run-logs/packets/void": "local",
    "/api/run-logs/scans": "local",
    "/api/run-logs/scans/discard": "local",
    "/api/run-logs/workbooks/retire": "local",
    "/api/run-logs/excel-access": "local",
}


TARGETS = {
    **{path: "body:id" for path in (
        "/api/builds/create", "/api/builds/save", "/api/builds/copy", "/api/builds/sheet", "/api/builds/check",
        "/api/builds/replay", "/api/builds/revert", "/api/builds/correct", "/api/builds/library-source",
        "/api/builds/working", "/api/builds/working/discard", "/api/builds/layer-plan", "/api/builds/plate",
        "/api/builds/fit", "/api/builds/layer-history")},
    "/api/builds/source": "query:id",
    "/api/records/source": "query:kind-id",
    **{path: "body:build_id" for path in (
        "/api/programs/emit", "/api/programs/gcode", "/api/programs/ros2", "/api/programs/sense",
        "/api/programs/layer-touch", "/api/programs/reindex-touch", "/api/programs/reindex",
        "/api/logs/build-target")},
    "/api/programs/recover": "program:id",
    **{path: "query:build_id" for path in (
        "/api/run/add", "/api/run/temperature", "/api/run/layer-row", "/api/run/note", "/api/var-dat",
        "/api/reindex/setup", "/api/reindex/source", "/api/reindex/touches", "/api/reindex/preview")},
    **{path: "run:query" for path in (
        "/api/run-logs/update", "/api/run-logs/add", "/api/run-logs/delete-empty", "/api/run-logs/restore",
        "/api/run-logs/trash", "/api/run-logs/restore-trash")},
    **{path: "run:body" for path in (
        "/api/run-logs/width-record", "/api/run-logs/width-void", "/api/run-logs/drafts/file",
        "/api/run-logs/packets", "/api/run-logs/scans/confirm")},
}

PIN_ROUTES = {"/api/run-logs/pin": "always", "/api/run-logs/unpin": "always", "/api/run-logs/start": "body"}
NEVER_REFUSED = frozenset({"read", "lock", "local", "unwind"})


ACCOUNT_ROUTE_KINDS = frozenset({"cell", "send", "stage2", "cancel"})
PREFIX = "/api/stage2/"
CELL_PREFIXES = ("/api/cell/", "/api/controller-files", "/api/admin/thermal")
AGENT_PREFIX = "/api/cell/agent/"


WRITE_PREFIXES = ("/api/builds/", "/api/programs/", "/api/records/", "/api/setups/", "/api/logs/",
                  "/api/run/", "/api/run-logs/", "/api/reindex/")
WRITE_PATHS = frozenset({"/api/var-dat", "/api/cycle-import"})

CELL_TEXT = {
    "/api/cell/fetch": "Reading the controller through the cell box is refused while it is held: an FTP read of "
                       "VAR.DAT resets the pendant position-variable page, and the run's own touch reads wait in "
                       "the same queue.",
    "/api/cell/thermal/control": "Camera control (on, off, positioning, autofocus) is refused while it is held: "
                                 "the run's camera protection depends on it.",
    "/api/controller-files/fetch": "Fetching condition files from the controller is refused while it is held.",
    "/api/controller-files/send": "Sending condition files to the controller is refused while it is held.",
    "/api/admin/thermal/calibrate": "Camera calibration is refused while it is held: the run's camera protection "
                                    "depends on the camera.",
}
WRITE_TEXT = ("Changing that run's build, its programs or its run record is refused while it is held: the run's "
              "later cycles are exported from that build and run without a pendant review.")
CANCEL_TEXT = ("Taking that run's queued job back off the cell queue is refused: the queue never reuses a job name, so "
               "the run's chain could not send it again. Only the account that holds the cell may.")
PIN_TEXT = ("Changing this workspace's pinned run is refused while it is held: a build's export is refused while the "
            "workspace pin names another run, so a new pin would stop the held run. Only the account that holds the "
            "cell may.")
ACCOUNT_TEXT = "Sign in with your account: the cell and Stage 2 runs are driven by one signed-in account at a time."


def governed(path: str, method: str = "POST") -> bool:


    if path in ROUTES or path.startswith(PREFIX):
        return True
    if path.startswith(CELL_PREFIXES) and not path.startswith(AGENT_PREFIX):
        return True
    return method == "POST" and (path.startswith(WRITE_PREFIXES) or path in WRITE_PATHS)


class Unreadable(Exception):


    def __init__(self, what: str, detail: str):
        super().__init__(f"{what}: {detail}")
        self.what = what
        self.detail = detail

    def text(self) -> str:
        return unreadable_text(self)


class Refused(Exception):


    def __init__(self, message: str, *, status: int = 409, reason: str = "stage2_lock", extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.extra = dict(extra or {})


REFUSED_WHILE_UNREADABLE = (
    "Until then Fred refuses, in every workspace: every Stage 2 action and every send or request to the cell, every "
    "Auto cycle export, import, apply and Finish, and every change to a saved build, its programs or a run. Reading, "
    "cancelling a waiting condition-file send or calibration, and the cell box's own reports go on.")


def unreadable_text(exc: Unreadable) -> str:
    if exc.what == "queue":
        return ("Fred checks once whether a Stage 2 run opened before the cell's lock existed still holds the cell, "
                f"and the cell queue it reads (saves/_cell) cannot be read ({exc.detail}), so Fred cannot tell who "
                f"holds the cell. {REFUSED_WHILE_UNREADABLE} Repair the cell queue; nothing needs restarting.")
    return ("The cell's Stage 2 lock file (saves/_cell/stage2-lock.json) cannot be read or does not validate "
            f"({exc.detail}), so Fred cannot tell who holds the cell. {REFUSED_WHILE_UNREADABLE} An administrator "
            "repairs it with Force free on the Stage 2 panel after checking the controller at the pendant; Fred "
            "records why in saves/_cell/stage2-lock-audit.jsonl.")


_HELD = threading.local()


def _paths(saves) -> tuple[Path, Path]:
    try:
        root = cell_link._root(saves)
    except ValueError as exc:
        raise Unreadable("lock", str(exc)) from None
    return root / LOCK_FILE, root / GUARD_FILE


@contextmanager
def guard(saves):


    from .accounts import exclusive_file_lock

    path, guard_path = _paths(saves)
    key = str(guard_path)
    held = getattr(_HELD, "paths", frozenset())
    if key in held:
        yield path
        return
    guard_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with exclusive_file_lock(guard_path, timeout=GUARD_TIMEOUT_S):
        _HELD.paths = held | {key}
        try:
            yield path
        finally:
            _HELD.paths = held


def driver_hash(driver: str | None) -> str | None:
    if not isinstance(driver, str) or not DRIVER_RE.fullmatch(driver):
        return None
    return hashlib.sha256(("waam-stage2-driver/1:" + driver).encode("ascii")).hexdigest()


def _iso(moment: float | None = None) -> str:
    return cell_link._iso(cell_link._moment(moment))


def _free() -> dict:
    return {"v": 1, "state": "free", "history": [], "released": []}


def _str_or_none(value) -> bool:
    return value is None or isinstance(value, str)


RELEASED_REQUIRED = frozenset({"workspace", "run", "by", "at"})
RELEASED_OPTIONAL = frozenset({"build_id", "forced_by", "record_sha256", "build_sha256", "cycles", "files", "queue",
                               "master", "first", "last"})


def _valid_released(item) -> bool:
    if not isinstance(item, dict) or not RELEASED_REQUIRED <= set(item) <= RELEASED_REQUIRED | RELEASED_OPTIONAL:
        return False
    if not all(isinstance(item[key], str) for key in RELEASED_REQUIRED):
        return False
    if not all(_str_or_none(item.get(key)) for key in ("build_id", "forced_by", "record_sha256", "build_sha256",
                                                        "master")):
        return False
    if not all(item.get(key) is None or type(item[key]) is int for key in ("first", "last")):
        return False
    if item.get("files") is not None and type(item["files"]) is not int:
        return False
    if not all(isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int and _str_or_none(pair[1])
               for pair in item.get("cycles") or []):
        return False
    return all(isinstance(pair, list) and len(pair) == 2 and all(isinstance(part, str) for part in pair)
               for pair in item.get("queue") or [])


def _valid(value) -> bool:
    if not isinstance(value, dict) or value.get("v") != 1 or value.get("state") not in ("free", "held"):
        return False
    if not isinstance(value.get("history"), list) or not isinstance(value.get("released"), list):
        return False
    if any(not isinstance(item, dict) for item in value["history"]):
        return False
    if not all(_valid_released(item) for item in value["released"]):
        return False
    if value["state"] == "free":
        return True
    try:
        runs._workspace(value.get("workspace"))
        if value.get("run") is not None:
            runs._run_id(value["run"])
    except ValueError:
        return False
    driver = value.get("driver")
    return (isinstance(value.get("holder"), str) and value["holder"] != ""
            and _str_or_none(value.get("build_id")) and _str_or_none(value.get("master"))
            and (driver is None or (isinstance(driver, str) and re.fullmatch(r"[0-9a-f]{64}", driver)))
            and isinstance(value.get("since"), str) and _str_or_none(value.get("driver_since"))
            and isinstance(value.get("claim"), str)
            and all(value.get(key) is None or type(value.get(key)) is int for key in ("first", "last")))


def _read_unlocked(path: Path) -> dict:
    try:
        body = safe_read(path, MAX_BYTES)
    except FileNotFoundError:
        return _free()
    except (OSError, ValueError) as exc:
        raise Unreadable("lock", str(exc)) from None
    try:
        value = cell_link.parse_json(body)
    except ValueError as exc:
        raise Unreadable("lock", str(exc)) from None
    if not _valid(value):
        raise Unreadable("lock", "the lock file does not match its schema")
    return value


def read(saves) -> dict:

    with guard(saves) as path:
        return _read_unlocked(path)


def free_now(saves, workspace: str | None = None) -> bool:


    path, _guard_path = _paths(saves)
    if not path.parent.exists():
        return True
    stored = _read_unlocked(path)
    if stored["state"] != "free" or not (path.parent / LEGACY_MARKER).exists():
        return False
    return not any(workspace is None or entry["workspace"] == workspace for entry in stored["released"])


def governed_runs(saves) -> set[str]:

    path, _guard_path = _paths(saves)
    if not path.parent.exists():
        return set()
    stored = _read_unlocked(path)
    found = {entry["run"] for entry in stored["released"]}
    if stored["state"] == "held" and stored.get("run"):
        found.add(stored["run"])
    return found


def released_runs(saves) -> set[str]:

    path, _guard_path = _paths(saves)
    if not path.parent.exists():
        return set()
    return {entry["run"] for entry in _read_unlocked(path)["released"]}


def _write_unlocked(path: Path, value: dict) -> None:
    value["history"] = value["history"][-HISTORY_KEEP:]
    runs._atomic(path, cell_link._json(value))
    cell_link._fsync_directory(path.parent)


def _when(stamp) -> str:
    try:
        return dt.datetime.fromisoformat(str(stamp)).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return "an unknown time"


def _run_name(lock: dict) -> str:
    return lock.get("run") or "(starting)"


def _run_build(saves, workspace: str, actor: str | None, run: str | None) -> str | None:

    from . import build_routes

    if run is None or not actor:
        return None
    found = build_routes.job_builds(saves, workspace, actor, {run})
    return None if found is None else found.get(run)


def build_open_run(saves, workspace: str, actor: str | None, build_id) -> str | None:

    from . import build_routes, record_store, run_contexts

    if not build_id or not actor:
        return None
    try:
        store = build_routes.store_for(saves, workspace, actor)
        context = run_contexts.RunContexts(store).open_context(actor, record_store.Ref(workspace, "build", build_id))
    except (OSError, ValueError, LookupError, PermissionError):
        return None
    return None if context is None else context.ref.id


def _open_stage2_run(saves, workspace: str, run: str | None) -> bool:

    from . import stage2_chain

    if run is None:
        return False
    try:
        record = runs.load(saves, workspace, run)
        return record.get("status") == "open" and stage2_chain.plan(record) is not None
    except (OSError, ValueError, LookupError):
        return False


def _plan_facts(saves, lock) -> dict:
    from . import stage2, stage2_chain

    try:
        plan = stage2_chain.plan(runs.load(saves, lock["workspace"], lock["run"]))
        return {} if plan is None else {"master": stage2.master_name(plan["base"]), "first": plan["first"],
                                        "last": plan["last"]}
    except (OSError, ValueError, LookupError):
        return {}


def _released_by(lock: dict, workspace: str, run: str) -> dict | None:
    return next((item for item in reversed(lock["released"])
                 if item["workspace"] == workspace and item["run"] == run), None)


def _legacy_scan(saves) -> list[tuple[dict, str]]:


    from . import stage2, stage2_chain

    try:
        sends = cell_link.jobs(saves)
    except (OSError, ValueError) as exc:
        raise Unreadable("queue", str(exc)) from None
    found, results = {}, []
    for send in sorted(sends, key=lambda item: item.get("seq") or 0):
        if isinstance(send.get("stage2"), dict) and send["stage2"].get("kind") in ("master", "cycle"):
            found.setdefault((send["workspace"], send["run"]), send)
    for (workspace, run), send in sorted(found.items(), key=lambda item: item[1].get("seq") or 0):
        try:
            record = runs.load(saves, workspace, run)
            plan = stage2_chain.plan(record)
        except (OSError, ValueError, LookupError):
            continue
        if plan is None or record.get("status") != "open":
            continue
        moment = _iso()
        results.append(({"v": 1, "state": "held", "holder": send["by"], "workspace": workspace,
                         "build_id": _run_build(saves, workspace, send["by"], run),
                         "run": run, "master": stage2.master_name(plan["base"]), "first": plan["first"],
                         "last": plan["last"], "driver": None, "since": send.get("created") or moment,
                         "driver_since": None, "claim": secrets.token_hex(8),
                         "history": [{"event": "claim-legacy", "by": send["by"], "at": moment, "run": run}],
                         "released": []}, send["by"]))
    return results


def _migrate(saves, path: Path, stored: dict) -> dict:


    found = None
    if not path.exists():
        legacy = _legacy_scan(saves)
        if legacy:
            found = legacy[0][0]

            found["released"] = [_released_entry(saves, holding, by=owner, at=_iso())
                                 for holding, owner in legacy[1:]]
            _write_unlocked(path, found)
            stored = found
    marker = {"v": 1, "at": _iso(), "found": None if found is None else {"workspace": found["workspace"],
                                                                       "run": found["run"]}}
    runs._atomic(path.parent / LEGACY_MARKER, cell_link._json(marker))
    cell_link._fsync_directory(path.parent)
    return stored


def build_revision(saves, workspace: str, actor: str | None, build_id) -> str | None:

    from . import build_routes, record_store

    if not build_id or not actor:
        return None
    try:
        store = build_routes.store_for(saves, workspace, actor)
        revision = store.read(actor, record_store.Ref(workspace, "build", build_id))
    except (OSError, ValueError, LookupError, PermissionError):
        return None
    return None if revision is None else revision.sha256


def _snapshot(saves, workspace: str, run: str, build_id, actor) -> dict:


    out = {"record_sha256": None, "cycles": [], "files": None, "build_sha256": None, "queue": []}
    try:
        record, sha = runs.load_revision(saves, workspace, run)
        out.update(record_sha256=sha, files=len(record.get("files") or []),
                   cycles=[[item["cycle"], item.get("status") if isinstance(item.get("status"), str) else None]
                           for item in record.get("cycles") or []
                           if isinstance(item, dict) and type(item.get("cycle")) is int])
    except (OSError, ValueError, LookupError):
        pass
    out["build_sha256"] = build_revision(saves, workspace, actor, build_id)
    try:
        out["queue"] = [[job["name"], job["state"]] for job in sorted(cell_link.jobs(saves),
                                                                      key=lambda item: item.get("seq") or 0)
                        if job.get("workspace") == workspace and job.get("run") == run]
    except (OSError, ValueError):
        pass
    return out


def _released_entry(saves, lock: dict, *, by: str, at: str, forced_by: str | None = None) -> dict:
    entry = {"workspace": lock["workspace"], "run": lock["run"], "by": by, "at": at, "build_id": lock.get("build_id"),
             **_snapshot(saves, lock["workspace"], lock["run"], lock.get("build_id"), lock.get("holder") or by)}
    facts = {key: lock.get(key) for key in ("master", "first", "last")}
    if not facts["master"]:
        facts = {**facts, **_plan_facts(saves, lock)}
    entry.update({key: value for key, value in facts.items() if value is not None})
    if forced_by:
        entry["forced_by"] = forced_by
    return entry


def _changes(saves, entry: dict, actor: str) -> list[str]:


    now = _snapshot(saves, entry["workspace"], entry["run"], entry.get("build_id"), entry.get("by") or actor)
    changes = []
    if now["record_sha256"] != entry.get("record_sha256"):
        old, new = dict(map(tuple, entry.get("cycles") or [])), dict(map(tuple, now["cycles"]))
        for number in sorted(set(old) | set(new)):
            if old.get(number) != new.get(number):
                changes.append(f"cycle {number}: {old.get(number) or 'none'} -> {new.get(number) or 'removed'}")
        if entry.get("files") != now["files"]:
            changes.append(f"run files: {entry.get('files')} -> {now['files']}")
        if not changes:
            changes.append("the run record changed (not its cycles or files)" if entry.get("record_sha256")
                           else "the run record's state at release is unknown")
    if entry.get("build_id") and now["build_sha256"] != entry.get("build_sha256"):
        changes.append("its build was saved or checked since the release" if entry.get("build_sha256")
                       else "its build's revision at release is unknown")
    old_jobs, new_jobs = dict(map(tuple, entry.get("queue") or [])), dict(map(tuple, now["queue"]))
    for name in sorted(set(old_jobs) | set(new_jobs)):
        if old_jobs.get(name) != new_jobs.get(name):
            changes.append(f"cell job {name}: {old_jobs.get(name) or 'none'} -> {new_jobs.get(name) or 'gone'}")
    return changes


def changes_digest(changes: list[str]) -> str:
    return hashlib.sha256(json.dumps(changes, ensure_ascii=True).encode("ascii")).hexdigest()[:16]


def _frozen(lock: dict, workspace, *, build_id=None, run=None, unknown=False, whole_workspace=False) -> dict | None:


    for entry in reversed(lock["released"]):
        if workspace is not None and entry["workspace"] != workspace:
            continue
        if whole_workspace or unknown or (run is not None and run == entry["run"]):
            return entry
        if build_id is not None and (entry.get("build_id") is None or build_id == entry["build_id"]):
            return entry
    return None


def frozen_text(entry: dict, *, reveal: bool = True, held: bool = False) -> str:


    who = ""
    if reveal:
        who = f" by {entry['by']}" + (f" (forced free by {entry['forced_by']})" if entry.get("forced_by") else "")
    run = entry["run"] if reveal else "(of another workspace)"
    text = (f"Stage 2 run {run} was released{who} at {_when(entry['at'])} and is frozen until it is taken back: "
            "nothing may import, apply, change, send, cancel or finish it, or change its build or its workspace's "
            "pin, until an account takes it back with Resume on its build's Stage 2 panel (the takeover rules apply, "
            "and it shows what changed since the release).")
    if held:
        text += (" The cell is held for another Stage 2 run now, so it can be taken back only once that run is "
                 "finished or released.")
    return text


def _run_state(saves, lock: dict) -> str:


    from . import run_trash

    try:
        record = runs.load(saves, lock["workspace"], lock["run"])
    except FileNotFoundError:
        try:
            return "closed" if run_trash.read(saves, lock["workspace"], lock["run"]) is not None else "missing"
        except (OSError, ValueError):
            return "missing"
    except (OSError, ValueError):
        return "missing"
    return "open" if record.get("status") == "open" else "closed"


def _closer(saves, lock: dict) -> str | None:


    try:
        record = runs.load(saves, lock["workspace"], lock["run"])
    except (OSError, ValueError):
        return None
    finish = next((item for item in reversed(record.get("audit") or [])
                   if isinstance(item, dict) and item.get("action") == "finish"), None)
    if finish is not None and isinstance(finish.get("actor"), str):
        return finish["actor"]
    waiver = (record.get("arc_monitor") or {}).get("waiver")
    return waiver.get("by") if isinstance(waiver, dict) and isinstance(waiver.get("by"), str) else None


def record_missing_text(lock: dict) -> str:
    return (f"The record of run {lock.get('run')} (workspace {lock.get('workspace')}), which holds the cell, is missing "
            "or cannot be read, so Fred cannot tell whether that run is finished. The cell stays held by "
            f"{lock.get('holder')}: Fred never frees it on a missing record, because the controller may still be "
            "running its master, and a takeover or release is written into that record before the lock changes, "
            "so neither can go ahead until the record reads again. Restore the run record, or an administrator can "
            "force the cell free from the Stage 2 panel after checking the controller at the pendant (recorded in "
            "saves/_cell/stage2-lock-audit.jsonl).")


def _started_after(saves, workspace: str, run: str, since: str) -> bool:
    try:
        started = dt.datetime.fromisoformat(runs.load(saves, workspace, run)["started_at"])
        claimed = dt.datetime.fromisoformat(since)
    except (OSError, ValueError, LookupError, TypeError):
        return False
    if started.tzinfo is None or claimed.tzinfo is None:
        return False
    return started >= claimed - dt.timedelta(seconds=5)


def _bind_open(saves, path: Path, stored: dict) -> dict:


    run = build_open_run(saves, stored["workspace"], stored["holder"], stored.get("build_id"))
    if (run is None or _released_by(stored, stored["workspace"], run) is not None
            or not _open_stage2_run(saves, stored["workspace"], run)
            or not _started_after(saves, stored["workspace"], run, stored["since"])):
        return stored
    facts = _plan_facts(saves, {"workspace": stored["workspace"], "run": run})
    if not facts:
        return stored
    stored = {**stored, "run": run, **facts}
    _write_unlocked(path, stored)
    return stored


def _current(saves, path: Path, stored: dict) -> tuple[dict, dict]:


    if not (path.parent / LEGACY_MARKER).exists():
        stored = _migrate(saves, path, stored)


    kept = [entry for entry in stored["released"] if _run_state(saves, entry) != "closed"]


    kept = [{**entry, "build_id": _run_build(saves, entry["workspace"], entry["by"], entry["run"])}
            if entry.get("build_id") is None and _run_build(saves, entry["workspace"], entry["by"], entry["run"])
            else entry for entry in kept]
    if kept != stored["released"]:
        stored = {**stored, "released": kept}
        _write_unlocked(path, stored)
    if stored["state"] != "held":
        return stored, stored
    if stored.get("run") is None:
        stored = _bind_open(saves, path, stored)
        if stored.get("run") is None:
            return stored, stored
    state = _run_state(saves, stored)
    if state == "open":
        return stored, stored
    if state == "missing":
        return stored, {**stored, "record_missing": True}
    freed = {**_free(), "history": [*stored["history"], {
        "event": "closed", "by": _closer(saves, stored), "holder": stored["holder"], "at": _iso(),
        "run": stored["run"]}], "released": stored["released"]}
    _write_unlocked(path, freed)
    return freed, freed


def current(saves) -> dict:

    with guard(saves) as path:
        return _current(saves, path, _read_unlocked(path))[1]


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def box_state(saves, lock: dict, *, now=None) -> dict:


    box = cell_link.box(saves, now=now)

    def unknown(why):
        return {"state": "unknown", "why": why, "job": None, "running": None, "last_seen": box.get("last_seen")}

    age = _number(box.get("last_seen_age_s"))
    if not box["online"] or age is None:
        return unknown(f"the cell box has sent no heartbeat in the last {FRESH_S:g} s")
    status = (box.get("controller") or {}).get("stage2")
    if not isinstance(status, dict) or not isinstance(status.get("running"), bool):
        return unknown("the box is not reporting the controller's Stage 2 state")
    reading = _number(status.get("age_s"))
    if reading is None:
        return unknown("the box did not say how old its controller reading is")
    if age + reading > FRESH_S:
        return unknown(f"the last controller reading is {age + reading:.0f} s old; Fred trusts one only within "
                       f"{FRESH_S:g} s (two heartbeats and {FRESH_SLACK_S:g} s)")
    job = status.get("job")
    master = lock.get("master")
    mine = set(UTILITY_JOBS)
    if master:
        mine.add(master)
    if type(lock.get("first")) is int and type(lock.get("last")) is int:
        mine.update(str(number) for number in range(lock["first"], lock["last"] + 1))
    ours = bool(master) and job in mine
    running = status["running"] is True and ours
    halted = not running and ours and (status.get("hold") is True or status.get("alarm") is True or job != master)
    why = None
    if halted:
        why = "held" if status.get("hold") is True else "stopped on an alarm" if status.get("alarm") is True \
            else "stopped"
    return {"state": "running" if running else "in_progress" if halted else "stopped", "why": why, "job": job,
            "running": status["running"], "hold": status.get("hold"), "alarm": status.get("alarm"),
            "last_seen": box.get("last_seen")}


PENDANT_STATES = ("unknown", "in_progress")


def run_box(saves, lock: dict, *, now=None) -> dict:


    if lock.get("master"):
        return box_state(saves, lock, now=now)
    state = box_state(saves, {}, now=now)
    named = f"Stage 2 run {lock['run']}" if lock.get("run") else "this Stage 2 run"
    why = "its Stage 2 record cannot be read" if lock.get("run") else "its Start has not named its run yet"
    return {**state, "unnamed": f"Fred cannot name the jobs of {named} ({why})", "pendant_required": True}


def _any_job_running(state: dict) -> bool:
    return state["state"] != "unknown" and state.get("running") is True


def unnamed_text(state: dict, *, act: str, then: str) -> tuple[bool, str]:


    if _any_job_running(state):
        return False, (f"The controller is running job {state['job']}, and {state['unnamed']}, so it cannot tell that "
                       f"job is not this run's. {act} only when the controller is not running a job.")
    return True, (f"{state['unnamed']}, so the controller cannot show that run stopped. Confirm you have checked the "
                  f"pendant: the controller must not be running this run's master, then {then}.")


def unnamed_rule(state: dict, *, pendant_checked, act: str, then: str) -> None:

    allowed, why = unnamed_text(state, act=act, then=then)
    if not allowed:
        raise Refused(why)
    if pendant_checked is not True:
        raise Refused(why, reason="stage2_pendant")


def _box_words(state: dict) -> str:
    if state["state"] == "unknown":
        return f"The controller state is unknown ({state['why']})"
    if state["state"] == "in_progress":
        return (f"The controller is {state['why']} in this run's job {state['job']}: a cycle may be part done, "
                "and the master can be restarted from there")
    if state["state"] == "running":
        return f"The controller is running this run ({state['job']})"
    return "The controller is not running this run" + (f" (it shows {state['job']})" if state.get("job") else "")


def in_use_text(lock: dict) -> str:
    return (f"The cell is in use by a Stage 2 run of another workspace (since {_when(lock['since'])}). It cannot be "
            "used from here until that run is finished or released.")


def holder_text(lock: dict, *, reveal: bool = True) -> str:


    if not reveal:
        return in_use_text(lock)
    master = f", master {lock['master']}" if lock.get("master") else ""
    run = f"run {lock['run']}{master}" if lock.get("run") else "a Stage 2 run that is starting"
    text = (f"The cell is held by {lock['holder']} since {_when(lock['since'])} for {run}. Only that account can "
            "drive the cell while the run is open.")
    if lock.get("record_missing"):
        return text + " " + record_missing_text(lock)
    return text + (" When the controller is not running that run, an account of its workspace (or an administrator) "
                   "can take it over from the Stage 2 panel; otherwise ask that person.")


def driver_text(lock: dict, driver: str | None) -> str:


    if lock.get("driver") is None:
        return ("This Stage 2 run is not bound to any page. Resume on this page to drive it from here (the takeover "
                "rules apply).")
    since = _when(lock.get("driver_since") or lock["since"])
    mine = driver_hash(driver)
    displaced = mine is not None and any(item.get("from_driver") == mine for item in lock["history"])
    if displaced:
        return (f"Another page of this account has driven this Stage 2 run since {since}; this page has stopped "
                "driving it. Take over again here only after checking that page.")
    return f"This Stage 2 run is being driven from another page (since {since}). Take over on this page to drive it from here."


def free_text(run: str) -> str:
    return (f"No account holds the cell for Stage 2 run {run}, and the cell's lock has no record of it being released, "
            "so nobody can take it back to drive it. Finish it from its build.")


def _matches(lock: dict, workspace: str | None, *, build_id=None, run=None, unknown=False) -> bool:


    if lock["state"] != "held" or (workspace is not None and workspace != lock["workspace"]):
        return False
    if unknown:
        return True
    if run is not None and run == lock.get("run"):
        return True
    if build_id is not None:
        return lock.get("build_id") is None or build_id == lock["build_id"]
    return False


def check(saves, *, kind: str, actor: str | None, guest: bool, driver: str | None, workspace: str,
          admin: bool = False, build_id=None, run=None, target_workspace=..., unknown: bool = False,
          start: bool = False, finish: bool = False, stage2: bool = False, what: str | None = None,
          pin: bool = False, pendant_checked: bool = False) -> dict | None:


    anonymous = bool(guest) or not actor
    if anonymous and (start or stage2 or kind in ACCOUNT_ROUTE_KINDS):
        raise Refused(ACCOUNT_TEXT, status=403)
    target_ws = workspace if target_workspace is ... else target_workspace
    with guard(saves) as path:
        stored, lock = _current(saves, path, _read_unlocked(path))
        held = lock["state"] == "held"
        if kind != "pin" or pin:


            in_held_ws = held and (target_ws is None or target_ws == lock["workspace"])
            own_run = in_held_ws and run is not None and run == lock.get("run")
            own_build = in_held_ws and build_id is not None and build_id == lock.get("build_id")
            entry = _frozen(lock, target_ws, build_id=None if own_build else build_id,
                            run=None if own_run else run, unknown=unknown, whole_workspace=kind == "pin")
            if entry is not None:
                reveal = bool(admin) or workspace == entry["workspace"]
                raise Refused(frozen_text(entry, reveal=reveal, held=held), status=403 if anonymous else 409,
                              reason="stage2_free")
        if not held:
            open_run = None
            if kind in ("stage2", "send") and (kind == "stage2" or stage2) and _open_stage2_run(saves, workspace, run):
                open_run = run
            elif kind == "export" and stage2 and not anonymous:


                candidate = build_open_run(saves, workspace, actor, build_id)
                open_run = candidate if _open_stage2_run(saves, workspace, candidate) else None
            if open_run is not None:
                raise Refused(free_text(open_run), reason="stage2_free")
            if start:
                return _claim(path, stored, actor=actor, driver=driver, workspace=workspace, build_id=build_id)
            if finish:

                return _unheld_finish(saves, workspace=target_ws or workspace, actor=actor, build_id=build_id,
                                      run=run, pendant_checked=pendant_checked)
            return None
        reveal = bool(admin) or workspace == lock["workspace"] or lock["holder"] == actor
        target = _matches(lock, target_ws, build_id=build_id, run=run, unknown=unknown)
        if anonymous:
            if target or (kind == "pin" and pin and target_ws == lock["workspace"]):
                raise Refused(ACCOUNT_TEXT + " " + holder_text(lock, reveal=reveal), status=403)
            return None
        mine = lock["holder"] == actor
        if kind == "cell":
            if not mine:
                raise Refused(holder_text(lock, reveal=reveal) + " " + (
                    what or "This request to the cell is refused while it is held."))
            return None
        if kind == "pin":
            if pin and target_ws == lock["workspace"] and not mine:
                raise Refused(holder_text(lock, reveal=reveal) + " " + PIN_TEXT)
            return None
        if kind in ("write", "cancel"):
            if target and not mine:
                raise Refused(holder_text(lock, reveal=reveal) + " " + (WRITE_TEXT if kind == "write" else CANCEL_TEXT))
            return None
        if kind == "send" and not target:
            if not mine:
                raise Refused(holder_text(lock, reveal=reveal) + " Sending a job to the cell is refused while it is held.")
            raise Refused(f"The cell is reserved for your Stage 2 run {_run_name(lock)}: while it is open only that "
                          "run's chain jobs may go to the cell. Finish or release the run first.")
        if start and not target:
            if not mine:
                raise Refused(holder_text(lock, reveal=reveal))
            raise Refused(f"You already hold the cell for Stage 2 run {_run_name(lock)}. Finish that run, or release "
                          "the cell from its Stage 2 panel, before starting another.")
        if kind == "stage2" and not target:
            raise Refused(holder_text(lock, reveal=reveal) if not mine else
                          f"The cell is held for your Stage 2 run {_run_name(lock)}, not this one.")
        if not target:
            if finish:


                return _unheld_finish(saves, workspace=target_ws or workspace, actor=actor, build_id=build_id,
                                      run=run, pendant_checked=pendant_checked)
            return None
        if not mine:
            raise Refused(holder_text(lock, reveal=reveal))
        if finish:
            finish_rule(saves, lock, pendant_checked=pendant_checked)


            return _unheld_finish(saves, workspace=target_ws or workspace, actor=actor, build_id=build_id, run=run,
                                  pendant_checked=pendant_checked, skip=lock.get("run"))
        hashed = driver_hash(driver)
        if hashed is None or hashed != lock.get("driver"):
            raise Refused(driver_text(lock, driver), reason="stage2_driver")
        if kind == "send":
            return {"chain_only": _run_name(lock)}
        return None


def _claim(path: Path, stored: dict, *, actor: str, driver: str | None, workspace: str, build_id) -> dict:

    hashed = driver_hash(driver)
    if hashed is None:
        raise Refused("This page did not identify itself as the Stage 2 driver. Reload the page, then Start or "
                      "Resume again.", reason="stage2_driver")
    moment = _iso()
    claim = secrets.token_hex(8)
    value = {"v": 1, "state": "held", "holder": actor, "workspace": workspace, "build_id": build_id, "run": None,
             "master": None, "first": None, "last": None, "driver": hashed, "since": moment,
             "driver_since": moment, "claim": claim,
             "history": [*stored["history"], {"event": "claim", "by": actor, "at": moment, "run": None,
                                              "build_id": build_id}],
             "released": stored["released"]}
    _write_unlocked(path, value)
    return {"claimed": claim}


def rollback(saves, claim: str) -> None:


    with guard(saves) as path:
        stored = _read_unlocked(path)
        if stored["state"] == "held" and stored.get("claim") == claim:
            moment = _iso()
            run = stored.get("run")
            if run is None:

                candidate = build_open_run(saves, stored["workspace"], stored["holder"], stored.get("build_id"))
                if (candidate and _open_stage2_run(saves, stored["workspace"], candidate)
                        and _started_after(saves, stored["workspace"], candidate, stored["since"])):
                    run = candidate
            released = [*stored["released"]]
            if run is not None and _open_stage2_run(saves, stored["workspace"], run):
                released.append(_released_entry(saves, {**stored, "run": run}, by=stored["holder"], at=moment))
            _write_unlocked(path, {**_free(), "history": [*stored["history"], {
                "event": "rollback", "by": stored["holder"], "at": moment, "run": run}],
                "released": released})


def bind_run(saves, claim: str, *, run: str, master: str, first: int, last: int) -> None:

    with guard(saves) as path:
        stored = _read_unlocked(path)
        if stored["state"] == "held" and stored.get("claim") == claim:
            stored.update(run=run, master=master, first=first, last=last)
            _write_unlocked(path, stored)


def complete(saves, lock: dict) -> dict:

    if lock["state"] != "held" or lock.get("run") is None or lock.get("master"):
        return lock
    facts = _plan_facts(saves, lock)
    if not facts:
        return lock
    with guard(saves) as path:
        stored = _read_unlocked(path)
        if stored["state"] == "held" and stored.get("claim") == lock.get("claim") and not stored.get("master"):
            stored.update(facts)
            _write_unlocked(path, stored)
            return stored
    return lock


def _may_take(lock: dict, *, actor: str, workspace: str, admin: bool) -> bool:


    return lock["holder"] == actor or bool(admin) or workspace == lock["workspace"]


def _retake_facts(saves, lock: dict, workspace: str, run: str) -> dict | None:


    entry = _released_by(lock, workspace, run)
    if entry is None or not _open_stage2_run(saves, workspace, run):
        return None
    facts = _plan_facts(saves, {"workspace": workspace, "run": run})
    return {"state": "held", "holder": entry["by"], "workspace": workspace, "run": run, "since": None,
            "build_id": entry.get("build_id") or _run_build(saves, workspace, entry["by"], run), "driver": None,
            "history": [], "released": [], "entry": entry, **facts}


def view(saves, *, actor: str | None, driver: str | None, workspace: str | None, admin: bool = False,
         run: str | None = None, now=None) -> dict:


    force = {"allowed": bool(admin)}
    try:
        lock = complete(saves, current(saves))
    except Unreadable as exc:
        return {"held": None, "error": exc.text(), "force": force}
    if lock["state"] != "held":
        answer = {"held": False}
        if admin:

            answer["frozen"] = frozen_runs(saves)
        if run is not None and workspace is not None and actor:
            facts = _retake_facts(saves, lock, workspace, run)
            if facts is not None:
                state = run_box(saves, facts, now=now)
                mine = facts["holder"] == actor
                allowed, why = _takeover_rule(facts, state, mine=mine)
                changes = _changes(saves, facts["entry"], actor)
                answer["retake"] = {"allowed": allowed, "from": facts["holder"], "mine": mine, "run": run,
                                    "forced_by": facts["entry"].get("forced_by"), "changes": changes,
                                    "changes_digest": changes_digest(changes) if changes else None,
                                    "master": facts.get("master"), "confirm": not (mine and state["state"] == "stopped"),
                                    "pendant": _needs_pendant(state), "reason": why,
                                    "box": {"state": state["state"], "why": state["why"], "job": state["job"]}}
        return answer
    mine = lock["holder"] == actor
    if not (mine or admin or workspace == lock["workspace"]):
        return {"held": True, "in_use": True, "holder": None, "since": lock["since"], "run": None, "master": None,
                "mine": False, "driving": False, "here": False, "box": None,
                "takeover": {"allowed": False, "confirm": True, "pendant": False, "reason": in_use_text(lock)},
                "release": {"allowed": False, "pendant": False}, "force": {"allowed": False}}
    state = run_box(saves, lock, now=now)
    hashed = driver_hash(driver)
    driving = mine and hashed is not None and hashed == lock.get("driver")
    allowed, why = _takeover_rule(lock, state, mine=mine)
    missing = bool(lock.get("record_missing"))
    return {"held": True, "holder": lock["holder"], "since": lock["since"], "run": lock.get("run"),
            "master": lock.get("master"), "mine": mine, "driving": driving,
            "here": workspace == lock["workspace"], "workspace": lock["workspace"],
            "box": {"state": state["state"], "why": state["why"], "job": state["job"]},
            "takeover": {"allowed": allowed and not driving, "confirm": not (mine and state["state"] == "stopped"),
                         "pendant": _needs_pendant(state), "reason": why},
            "release": {"allowed": mine and not missing and state["state"] != "running"
                                   and not (state.get("unnamed") and _any_job_running(state)),
                        "pendant": _needs_pendant(state),
                        **({"reason": unnamed_text(state, act="Release the cell", then="release the cell")[1]}
                           if state.get("unnamed") else {})},
            "force": force, **({"record": record_missing_text(lock)} if missing else {})}


def _needs_pendant(state: dict) -> bool:


    return state["state"] in PENDANT_STATES or bool(state.get("unnamed"))


def _takeover_rule(lock: dict, state: dict, *, mine: bool) -> tuple[bool, str]:
    if lock.get("record_missing"):
        return False, record_missing_text(lock)
    if state.get("unnamed"):
        return unnamed_text(state, act="Take it over", then="take it over")
    if state["state"] == "running" and not mine:
        return False, (f"{_box_words(state)}, so it cannot be taken over from another account. "
                       f"Ask {lock['holder']}, or wait until the master has stopped.")
    if state["state"] in PENDANT_STATES:
        return True, (f"{_box_words(state)}. Taking over needs you to confirm you have checked the pendant: "
                      "the controller must not be running this run's master.")
    if state["state"] == "running":
        return True, f"{_box_words(state)}. You may take it over from your other page; it stops at its next step."
    return True, f"{_box_words(state)}."


def _confirms(typed, holder: str) -> bool:
    return isinstance(typed, str) and typed.strip().casefold() == holder.casefold()


def takeover(saves, *, actor: str, guest: bool, driver: str | None, workspace: str, confirm_holder,
             pendant_checked, record_event, admin: bool = False, run: str | None = None, changes_seen=None,
             now=None) -> dict:


    if guest or not actor:
        raise Refused(ACCOUNT_TEXT, status=403)
    hashed = driver_hash(driver)
    if hashed is None:
        raise Refused("This page did not identify itself as the Stage 2 driver. Reload the page.",
                      reason="stage2_driver")
    with guard(saves) as path:
        stored, lock = _current(saves, path, _read_unlocked(path))
        retake = lock["state"] != "held"
        if retake:
            facts = _retake_facts(saves, lock, workspace, run) if run is not None else None
            if facts is None:
                raise Refused("No Stage 2 run holds the cell. Start a Stage 2 run, or Resume one, from its build.",
                              reason="stage2_free")
            lock = facts
        else:
            if not _may_take(lock, actor=actor, workspace=workspace, admin=admin):
                raise Refused(in_use_text(lock), status=403)
            if run is not None and run != lock.get("run"):
                raise Refused(f"The cell is held for Stage 2 run {_run_name(lock)}, not run {run}. "
                              + holder_text(lock), reason="stage2_lock")
            if not lock.get("master") and lock.get("run"):
                lock = {**lock, **_plan_facts(saves, lock)}
        mine = lock["holder"] == actor
        if not retake and mine and hashed == lock.get("driver"):
            return {"event": "none"}
        state = run_box(saves, lock, now=now)
        allowed, why = _takeover_rule(lock, state, mine=mine)
        if not allowed:
            raise Refused(why)
        needs_confirm = not (mine and state["state"] == "stopped")
        if needs_confirm and not _confirms(confirm_holder, lock["holder"]):
            whose = "released it" if retake else "holds the cell"
            raise Refused(f"Confirm the takeover by typing the email of the account that {whose} "
                          f"({lock['holder']}). " + why, reason="stage2_confirm")
        if _needs_pendant(state) and pendant_checked is not True:
            raise Refused(why, reason="stage2_pendant")
        changes = _changes(saves, lock["entry"], actor) if retake else []
        if changes and changes_seen != changes_digest(changes):
            raise Refused(f"Stage 2 run {lock['run']} changed since it was released: " + "; ".join(changes)
                          + ". Check these, then confirm them to take it back.", reason="stage2_changed",
                          extra={"changes": changes, "changes_digest": changes_digest(changes)})
        moment = _iso(now)
        event = {"event": "resume" if mine else "takeover", "by": actor, "from": lock["holder"],
                 "from_driver": lock.get("driver"), "at": moment, "run": lock.get("run"),
                 "box": _audit_box(state), "pendant_checked": pendant_checked is True}
        if retake:
            event["released"] = True
            if changes:
                event["changes"] = changes
        record_event(lock, event)
        value = {key: lock.get(key) for key in ("workspace", "build_id", "run", "master", "first", "last")}
        value.update(v=1, state="held", holder=actor, driver=hashed, driver_since=moment,
                     since=lock["since"] if mine and not retake else moment, claim=secrets.token_hex(8),
                     history=[*stored["history"], event],
                     released=[item for item in stored["released"]
                               if (item["workspace"], item["run"]) != (lock["workspace"], lock.get("run"))])
        _write_unlocked(path, value)
        return event


def release(saves, *, actor: str, guest: bool, pendant_checked, record_event, workspace: str | None = None,
            admin: bool = False, now=None) -> dict:


    if guest or not actor:
        raise Refused(ACCOUNT_TEXT, status=403)
    with guard(saves) as path:
        stored, lock = _current(saves, path, _read_unlocked(path))
        if lock["state"] != "held":
            raise Refused("No Stage 2 run holds the cell.", reason="stage2_free")
        if lock["holder"] != actor:
            if not _may_take(lock, actor=actor, workspace=workspace, admin=admin):
                raise Refused(in_use_text(lock), status=403)
            raise Refused(holder_text(lock) + " Only that account releases it; take it over first.")
        if lock.get("record_missing"):
            raise Refused(record_missing_text(lock))
        if not lock.get("master") and lock.get("run"):
            lock = {**lock, **_plan_facts(saves, lock)}
        state = run_box(saves, lock, now=now)
        if state.get("unnamed"):
            unnamed_rule(state, pendant_checked=pendant_checked, act="Release the cell", then="release the cell")
        elif state["state"] == "running":
            raise Refused(f"{_box_words(state)}. Release the cell only when the controller is not running it.")
        elif state["state"] in PENDANT_STATES and pendant_checked is not True:
            raise Refused(f"{_box_words(state)}. Confirm you have checked the pendant: the controller must not be "
                          "running this run's master.", reason="stage2_pendant")
        moment = _iso(now)
        event = {"event": "release", "by": actor, "from": actor, "at": moment, "run": lock.get("run"),
                 "box": _audit_box(state), "pendant_checked": pendant_checked is True}
        record_event(lock, event)
        released = [*stored["released"]]
        if lock.get("run"):

            released.append(_released_entry(saves, lock, by=actor, at=moment))
        _write_unlocked(path, {**_free(), "history": [*stored["history"], event], "released": released})
        return event


def _audit_box(state: dict) -> dict:

    return {key: state.get(key) for key in ("state", "job", "running", "hold", "alarm", "why", "last_seen")}


def _append_audit(saves, entry: dict) -> None:

    path = _paths(saves)[0].parent / AUDIT_FILE
    line = (json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(descriptor, line)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    cell_link._fsync_directory(path.parent)


def force_free(saves, *, actor: str, admin: bool, reason, pendant_checked, record_event, now=None) -> dict:


    if not admin or not actor:
        raise Refused("Only an administrator can force the cell free.", status=403)
    if not isinstance(reason, str) or not reason.strip():
        raise Refused("Say why the cell is being forced free: it is recorded.", reason="stage2_reason")
    if pendant_checked is not True:
        raise Refused("Forcing the cell free needs you to confirm you have checked the pendant: the controller must "
                      "not be running the held run's master.", reason="stage2_pendant")
    reason = reason.strip()[:500]
    with guard(saves) as path:
        problem = None
        try:
            stored, lock = _current(saves, path, _read_unlocked(path))
        except Unreadable as exc:
            stored, lock, problem = _free(), None, exc.text()
        if lock is not None and lock["state"] != "held":
            raise Refused("No Stage 2 run holds the cell.", reason="stage2_free")
        if lock is not None and not lock.get("master") and lock.get("run"):
            lock = {**lock, **_plan_facts(saves, lock)}
        state = run_box(saves, lock or {}, now=now)
        if state.get("unnamed"):
            unnamed_rule(state, pendant_checked=pendant_checked, act="Force the cell free",
                         then="force the cell free")
        if state["state"] == "running":
            raise Refused(f"{_box_words(state)}. Force the cell free only when the controller is not running it: stop "
                          "the master at the pendant first.")
        moment = _iso(now)
        event = {"event": "force-free", "by": actor, "from": None if lock is None else lock["holder"], "at": moment,
                 "run": None if lock is None else lock.get("run"), "box": _audit_box(state), "pendant_checked": True,
                 "reason": reason}
        written = "no run record"
        if lock is not None and lock.get("run"):
            try:
                record_event(lock, event)
                written = "written"
            except Exception as exc:
                written = f"not written: {type(exc).__name__}: {str(exc)[:300]}"
        _append_audit(saves, {**event, "workspace": None if lock is None else lock["workspace"],
                              "run_record": written, "lock_file": problem or "read"})
        released = [*stored["released"]]
        if lock is not None and lock.get("run"):


            released.append(_released_entry(saves, lock, by=lock["holder"], at=moment, forced_by=actor))
        _write_unlocked(path, {**_free(), "history": [*stored["history"], {**event, "run_record": written}],
                               "released": released})
        return {**event, "run_record": written}


FORCE_CLEARED = "stage2-force-clear"


def frozen_runs(saves) -> list[dict]:


    try:
        lock = current(saves)
    except Unreadable:
        return []
    if lock["state"] == "held":
        return []
    out = []
    for entry in lock["released"]:
        state = _run_state(saves, entry)
        if state == "open" and not _open_stage2_run(saves, entry["workspace"], entry["run"]):
            state = "no plan"
        out.append({"workspace": entry["workspace"], "run": entry["run"], "by": entry["by"], "at": entry["at"],
                    "forced_by": entry.get("forced_by"), "record": state})
    return out


def force_clear(saves, *, actor: str, admin: bool, run, workspace, reason, pendant_checked, record_event,
                now=None) -> dict:


    if not admin or not actor:
        raise Refused("Only an administrator can clear a frozen Stage 2 run.", status=403)
    if not isinstance(reason, str) or not reason.strip():
        raise Refused("Say why the frozen run is being cleared: it is recorded.", reason="stage2_reason")
    if pendant_checked is not True:
        raise Refused("Clearing a frozen run needs you to confirm you have checked the pendant: the controller must "
                      "not be running that run's master.", reason="stage2_pendant")
    if not isinstance(run, str) or not runs.RUN_RE.fullmatch(run):
        raise Refused("Name the frozen run to clear.", status=400, reason="stage2_run")
    reason = reason.strip()[:500]
    with guard(saves) as path:
        stored, lock = _current(saves, path, _read_unlocked(path))
        if lock["state"] == "held":
            raise Refused("The cell is held. Clear a frozen run only while the cell is free (take the held run over, "
                          "release it or force the cell free first).", reason="stage2_lock")
        matches = [entry for entry in stored["released"]
                   if entry["run"] == run and (workspace is None or entry["workspace"] == workspace)]
        if not matches:
            raise Refused(f"Stage 2 run {run} is not frozen: the cell's lock has no release of it.",
                          reason="stage2_free")
        if len({entry["workspace"] for entry in matches}) > 1:
            raise Refused(f"Stage 2 run {run} is frozen in more than one workspace: name the workspace.",
                          status=400, reason="stage2_run")
        entry = matches[-1]
        facts = {key: entry.get(key) for key in ("master", "first", "last")}
        if not facts["master"]:
            facts.update(_plan_facts(saves, entry))
        state = box_state(saves, facts, now=now)
        if state["state"] == "running":
            raise Refused(f"{_box_words(state)}. Clear it only when the controller is not running it: stop the "
                          "master at the pendant first.")
        if not facts.get("master") and state.get("running") is True and state["state"] != "unknown":
            raise Refused(f"The controller is running job {state['job']}, and Fred cannot name this run's jobs (its "
                          "record and its release say nothing), so it cannot tell that job is not this run's. Clear "
                          "it only when the controller is not running a job.")
        moment = _iso(now)
        event = {"event": "force-clear", "by": actor, "from": entry["by"], "at": moment, "run": run,
                 "box": _audit_box(state), "pendant_checked": True, "reason": reason,
                 **{key: value for key, value in facts.items() if value is not None}}
        try:
            record_event({"workspace": entry["workspace"], "run": run, "holder": entry["by"]}, event)
            written = "written"
        except Exception as exc:
            written = f"not written: {type(exc).__name__}: {str(exc)[:300]}"
        _append_audit(saves, {**event, "workspace": entry["workspace"], "run_record": written,
                              "released": {key: entry.get(key) for key in ("by", "at", "forced_by", "build_id")}})
        _write_unlocked(path, {**stored, "history": [*stored["history"], {**event, "run_record": written}],
                               "released": [item for item in stored["released"] if item is not entry]})
        return {**event, "run_record": written}


def force_cleared(record: dict) -> dict | None:


    entry = next((item for item in reversed(record.get("audit") or [])
                  if isinstance(item, dict) and item.get("action") == FORCE_CLEARED), None)
    if entry is None:
        return None


    detail = entry.get("detail") if isinstance(entry.get("detail"), dict) else entry
    return {"master": detail.get("master") if isinstance(detail.get("master"), str) else None,
            **{key: detail.get(key) if type(detail.get(key)) is int else None for key in ("first", "last")}}


def cleared_finish_rule(saves, workspace: str, record: dict, *, pendant_checked: bool, now=None) -> dict | None:


    if force_cleared(record) is None:
        return None
    with guard(saves) as path:
        _stored, lock = _current(saves, path, _read_unlocked(path))
    if _matches(lock, workspace, run=record.get("run")) or _released_by(lock, workspace, record.get("run")):
        return None
    facts = _record_finish_facts(record) or {}
    facts.pop("cleared", None)

    return finish_rule(saves, {"workspace": workspace, "run": record.get("run"), **facts},
                       pendant_checked=pendant_checked, now=now)


def note_cleared_finish(saves, *, workspace: str, run: str, actor: str, box: dict, now=None,
                        pendant_checked: bool | None = None, via: str = "run-logs") -> None:


    if pendant_checked is None:
        pendant_checked = box.get("state") in PENDANT_STATES or box.get("pendant_required") is True
    _append_audit(saves, {"event": "finish-cleared", "by": actor, "at": _iso(now), "workspace": workspace,
                          "run": run, "box": _audit_box(box), "pendant_checked": pendant_checked is True, "via": via})


def _record_finish_facts(record: dict) -> dict | None:


    from . import stage2, stage2_chain

    if not isinstance(record, dict) or record.get("status") != "open":
        return None
    cleared = force_cleared(record)
    try:
        plan = stage2_chain.plan(record)
        unreadable = False
    except ValueError:
        plan, unreadable = None, True
    if plan is None and not unreadable and cleared is None:
        return None
    facts = {"cleared": cleared is not None}
    if plan is not None:
        try:
            facts.update(master=stage2.master_name(plan["base"]), first=plan["first"], last=plan["last"])
        except (ValueError, LookupError, TypeError):
            plan = None
    if plan is None and cleared is not None:
        facts.update({key: value for key, value in cleared.items() if value is not None})
    return facts


def _unheld_finish(saves, *, workspace: str, actor: str | None, build_id, run, pendant_checked,
                   skip: str | None = None, now=None) -> dict | None:


    candidates = [run] if run else []
    opened = build_open_run(saves, workspace, actor, build_id)
    if opened and opened not in candidates:
        candidates.append(opened)
    result = None
    for name in candidates:
        if name == skip:
            continue
        try:
            record = runs.load(saves, workspace, name)
        except (OSError, ValueError, LookupError):
            continue
        facts = _record_finish_facts(record)
        if facts is None:
            continue
        cleared = facts.pop("cleared")
        state = finish_rule(saves, {"workspace": workspace, "run": name, **facts}, pendant_checked=pendant_checked,
                            now=now)
        if cleared:
            result = {"cleared_finish": {"workspace": workspace, "run": name, "box": state,
                                         "pendant_checked": pendant_checked is True}}
    return result


def finish_rule(saves, lock: dict, *, pendant_checked: bool, now=None) -> dict:


    if not lock.get("master") and lock.get("run"):
        lock = {**lock, **_plan_facts(saves, lock)}
    state = run_box(saves, lock, now=now)
    if state.get("unnamed"):
        unnamed_rule(state, pendant_checked=pendant_checked, act="Finish the run", then="finish the run")
        return state
    if state["state"] == "running":
        raise Refused(f"{_box_words(state)}. Finish the run only when the controller is not running it: stop the "
                      "master at the pendant first.")
    if state["state"] in PENDANT_STATES and pendant_checked is not True:
        raise Refused(f"{_box_words(state)}. Confirm you have checked the pendant: the controller must not be "
                      "running this run's master, then finish the run.", reason="stage2_pendant")
    return state


def finished(saves, *, workspace: str, actor: str, run: str | None = None, build_id: str | None = None) -> None:


    with guard(saves) as path:
        try:
            stored = _read_unlocked(path)
        except Unreadable:
            return
        if stored["state"] != "held" or stored["workspace"] != workspace:
            return
        if not ((run is not None and run == stored.get("run"))
                or (build_id is not None and build_id == stored.get("build_id"))):
            return
        if stored.get("run") is not None and _run_state(saves, stored) == "open":
            return
        _write_unlocked(path, {**_free(), "history": [*stored["history"], {
            "event": "finish", "by": actor, "at": _iso(), "run": stored.get("run")}],
            "released": stored["released"]})


def write_run_event(saves, lock: dict, event: dict) -> None:


    from . import build_routes, record_store, run_contexts

    workspace, run, holder = lock["workspace"], lock.get("run"), lock["holder"]
    if run is None:
        return
    detail = {"from": event["from"], "box": event["box"], "pendant_checked": event["pendant_checked"],
              "stage2_run": run}
    for key in ("released", "reason", "changes", "master", "first", "last"):
        if key in event:
            detail[key] = event[key]
    action = "stage2-" + event["event"]
    build_id = (build_routes.job_builds(saves, workspace, holder, {run}) or {}).get(run)
    if build_id is None:
        runs.add_stage2_lock_event(saves, workspace, run=run, actor=event["by"], action=action, detail=detail)
        return
    store = build_routes.store_for(saves, workspace, holder)
    with run_contexts.RunContexts(store).bound(holder, record_store.Ref(workspace, "build", build_id),
                                               run_id=run, allow_archived=True):
        runs.add_stage2_lock_event(saves, workspace, run=run, actor=event["by"], action=action, detail=detail)
