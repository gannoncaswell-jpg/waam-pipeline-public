from __future__ import annotations

import argparse
from contextlib import contextmanager
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import arcmon
from . import passes as pass_tables
from .job_archive import safe_read
from .accounts import exclusive_file_lock


WORKSPACE_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,79}")
RUN_RE = re.compile(r"\d{4}-\d{2}-\d{2}_[A-Z0-9](?:[A-Z0-9-]{0,22}[A-Z0-9])?_r(?:0[1-9]|[1-9][0-9]+)")
JOB_RE = re.compile(r"[A-Z0-9][A-Z0-9_-]{0,31}")
ATTACHMENT_EXTENSIONS = frozenset("jpg jpeg png heic webp gif pdf txt csv xlsx xls docx md json mp4 mov dat jbi zip".split())
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_RUN_BYTES = 1024 * 1024 * 1024
MAX_FILES = 10_000


SEQ = r"\d{2,5}"
MAX_WORKSPACE_BYTES = 4 * 1024 * 1024 * 1024
MAX_LOG_INDEX = 2 ** 63 - 1


MAX_PART_MM = 1000
NO_RUN = "No run is open. A run starts with the plate's first VAR.DAT or the first robot job you export."
FINISHED = "this run is finished; start a new one"
_EXTENSIONS = {
    "WELD-JOB": "JBI", "PLATE-SENSE-JOB": "JBI", "LAYER-TOUCH-JOB": "JBI", "CYCLE-JOB": "JBI", "STAGE2-MASTER": "JBI",
    "REINDEX-TOUCH-JOB": "JBI", "REINDEX-JOB": "JBI", "ROS2-JOB": "json", "GCODE": "gcode", "PLATE-CORNERS-VAR": "DAT",
    "PLATE-SENSE-VAR": "DAT", "LAYER-TOUCH-VAR": "DAT", "CYCLE-VAR": "DAT", "PART": "stl",
    "CONTROLLER-CND": "CND",
}
_JBI_KINDS = frozenset(("WELD-JOB", "PLATE-SENSE-JOB", "LAYER-TOUCH-JOB", "CYCLE-JOB", "STAGE2-MASTER",
                        "REINDEX-TOUCH-JOB", "REINDEX-JOB"))

_PASS_KINDS = {"WELD-JOB": "JBI", "CYCLE-JOB": "JBI", "ROS2-JOB": "json"}

_MAX_SUMMARY_PASSES = 200
_FIXED_FILES = ("run.json", "files.csv", "temperatures.csv", "README.txt", "SEALED.json")

_SEAL_FILES = (*_FIXED_FILES, "cycles.csv", "layer_log.csv")


DERIVED_FILES = ("weld_data_log.csv",)
_CYCLE_FIELDS = (
    "cycle", "first", "last", "n", "step_mm", "growth_raw_mm", "growth_mm", "clamped",
    "mean_error_mm", "min_error_mm", "max_error_mm", "touches",
    "measurement_only", "top_reference", "mean_top_z_mm", "min_top_z_mm", "max_top_z_mm",
    "height_reference", "height_count", "height_mean_mm", "height_min_mm", "height_max_mm",
    "t_before_value", "t_before_unit", "t_before_at", "t_after_value", "t_after_unit", "t_after_at",
    "exported_at", "imported_at", "job", "interpass_s",
    "bead_height_mm", "bead_width_mm", "travel_mm_min", "wire_feed_m_min", "weld_ctwd_mm",


    "s2_hold_ended_by", "s2_hold_release_at", "s2_hold_release_c", "s2_hold_frames",
    "s2_hold_threshold_c", "s2_hold_script_sha", "s2_advance_at",


    "t_basis",
)
_STAGES = frozenset(("before-interpass", "after-interpass", "before-weld", "after-weld", "other"))
_PRIVATE_KEYS = frozenset(("k", "token", "session", "password", "sessionid", "accountpassword",
                           "accesstoken", "refreshtoken", "idtoken", "authorization", "cookie", "passwordhash"))
_LOCKS: dict[str, threading.RLock] = {}
_LOCK_GUARD = threading.Lock()
_ID_LOCK = threading.Lock()
_ROOT_LOCKS: dict[str, threading.RLock] = {}
_ARCHIVE_CONTEXT = threading.local()


def _workspace(ws: str) -> None:
    if not isinstance(ws, str) or not WORKSPACE_RE.fullmatch(ws):
        raise ValueError("invalid workspace")


def _run_id(run_id: str) -> None:
    if not isinstance(run_id, str) or not RUN_RE.fullmatch(run_id):
        raise ValueError("invalid run id")
    try:
        dt.date.fromisoformat(run_id[:10])
    except ValueError as exc:
        raise ValueError("invalid run id") from exc


def _lock(ws: str, root: Path | None = None):
    _workspace(ws)
    with _LOCK_GUARD:
        lock = _LOCKS.setdefault(ws, threading.RLock())
    if root is None:
        return lock
    return _archive_lock(root, lock)


@contextmanager
def _archive_lock(root, workspace_lock):


    path = Path(root).absolute()
    _no_links(path)
    path = path.resolve()
    identity = os.path.normcase(str(path))
    with _LOCK_GUARD:
        root_lock = _ROOT_LOCKS.setdefault(identity, threading.RLock())
    with root_lock:
        held = getattr(_ARCHIVE_CONTEXT, "held", set())
        if identity in held:
            with workspace_lock:
                yield
            return


        path.parent.mkdir(parents=True, exist_ok=True)
        lock_name = ".waam-run-" + hashlib.sha256(identity.encode()).hexdigest()[:24] + ".lock"
        with exclusive_file_lock(path.parent / lock_name):
            _ARCHIVE_CONTEXT.held = held | {identity}
            try:
                from . import run_transactions
                run_transactions.recover(path)
                with workspace_lock:
                    yield
            finally:
                _ARCHIVE_CONTEXT.held = held


def _bound(root, ws, run_id):
    path = Path(root) / ws / "_run-contexts" / run_id
    _no_links(path)
    return path.exists()


def _write_scope(root, ws, run_id):


    if _bound(root, ws, run_id) and (os.path.normcase(str(Path(root).resolve())), ws, run_id) not in getattr(_ARCHIVE_CONTEXT, "allowed", set()):
        raise ValueError("This archive belongs to a saved build. Open that build to change its evidence.")


@contextmanager
def _bound_adapter(root, ws, run_id):

    _workspace(ws)
    _run_id(run_id)
    identity = os.path.normcase(str(Path(root).resolve()))
    if identity not in getattr(_ARCHIVE_CONTEXT, "held", set()):
        raise RuntimeError("bound archive adapter requires the archive lock")
    previous = getattr(_ARCHIVE_CONTEXT, "allowed", set())
    _ARCHIVE_CONTEXT.allowed = previous | {(identity, ws, run_id)}
    try:
        yield
    finally:
        _ARCHIVE_CONTEXT.allowed = previous


def _no_links(path: Path) -> None:
    for component in (path, *path.parents):
        if component.is_symlink() or (hasattr(component, "is_junction") and component.is_junction()):
            raise ValueError("run path contains a link")


def _base(root: Path, ws: str) -> Path:
    _workspace(ws)
    root = Path(root).absolute()
    path = root / ws / "_runs"
    _no_links(path)
    resolved = path.resolve()
    if resolved.parent.parent != root.resolve() or resolved.parent.name != ws:
        raise ValueError("invalid run path")
    return resolved


def _folder(root: Path, ws: str, run_id: str) -> Path:
    _workspace(ws)
    _run_id(run_id)
    base = _base(root, ws)
    path = base / run_id
    _no_links(path)
    if path.resolve().parent != base:
        raise ValueError("invalid run path")
    return path


def _now(now=None) -> dt.datetime:
    value = now() if callable(now) else now
    if value is None:
        try:
            return dt.datetime.now(ZoneInfo(os.environ.get("WAAM_RUN_TZ", "America/Chicago")))
        except ZoneInfoNotFoundError:
            return dt.datetime.now().astimezone()
    if not isinstance(value, dt.datetime):
        raise ValueError("now must be a datetime or a clock")
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _json(value) -> bytes:
    try:
        return (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    except TypeError as exc:
        raise ValueError("run metadata must be JSON serializable") from exc


def _read(path: Path) -> dict:
    value = json.loads(safe_read(path, MAX_FILE_BYTES))
    if not isinstance(value, dict):
        raise ValueError("invalid run metadata")
    return value


def _atomic(path: Path, body: bytes) -> None:
    _no_links(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            os.chmod(temporary, 0o600)
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _usage(path: Path) -> tuple[int, int]:
    size = count = 0
    _no_links(path)
    for parent, directories, files in os.walk(path, followlinks=False):
        for name in directories + files:
            _no_links(Path(parent) / name)
        for name in files:
            info = (Path(parent) / name).stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("runs must contain regular, unlinked files")
            size += info.st_size
            count += 1
    return size, count


def _capacity(base: Path, folder: Path, changes: dict[str, bytes], extra_bytes: int = 0) -> None:
    run_bytes, count = _usage(folder)
    workspace_bytes, _ = _usage(base)
    delta = 0
    names = {p.name for p in folder.iterdir()} if folder.exists() else set()
    for name, body in changes.items():
        if len(body) > MAX_FILE_BYTES:
            raise ValueError("single file limit: 25 MB")
        path = folder / name
        delta += len(body) - (path.stat().st_size if path.exists() else 0)
        if name not in names:
            count += 1
        names.add(name)
    reserved = sum(f"{folder.name}_{suffix}" not in names for suffix in _SEAL_FILES)
    if count + reserved > MAX_FILES:
        raise ValueError(f"run file count limit: {MAX_FILES} files")
    seal_bytes = _seal_reserve(folder, changes, names)
    if run_bytes + delta + seal_bytes > MAX_RUN_BYTES:
        raise ValueError("run storage limit: 1 GB")
    if workspace_bytes + delta + extra_bytes + seal_bytes > MAX_WORKSPACE_BYTES:
        raise ValueError("workspace runs storage limit: 4 GB")


def _seal_reserve(folder: Path, changes: dict[str, bytes], names: set[str]) -> int:
    run_id = folder.name
    metadata = changes[f"{run_id}_run.json"]
    record = json.loads(metadata)
    if record["status"] == "finished":
        return 0
    derived = {
        f"{run_id}_files.csv": _csv(("name", "kind", "sha256", "bytes", "added_at", "source"), record["files"]),
        f"{run_id}_temperatures.csv": _csv(("at", "value", "unit", "value_c", "stage", "note", "cycle"), record["temperatures"]),
        f"{run_id}_layer_log.csv": _layer_log_csv(record),
        f"{run_id}_cycles.csv": _cycles_csv(record, folder, changes),
        f"{run_id}_README.txt": _readme(record, folder, changes),
    }
    if any(len(body) > MAX_FILE_BYTES for body in derived.values()):
        raise ValueError("single file limit: 25 MB including seal summaries")
    if len(metadata) + 32768 > MAX_FILE_BYTES or len(derived[f"{run_id}_README.txt"]) + 32768 > MAX_FILE_BYTES:
        raise ValueError("single file limit: 25 MB including Finish run notes")
    inventory = []
    for name in sorted(names | set(derived)):
        size = (len(derived[name]) if name in derived else len(changes[name]) if name in changes
                else (folder / name).stat().st_size)
        inventory.append({"name": name, "sha256": "0" * 64, "bytes": size})
    derived[f"{run_id}_SEALED.json"] = _json({"run": run_id, "sealed_at": record["started_at"], "files": inventory})

    return 65536 + sum(len(body) - ((folder / name).stat().st_size if (folder / name).exists() else 0)
                       for name, body in derived.items())


def _text(value, label: str, maximum: int) -> str:
    if not isinstance(value, str) or len(value) > maximum:
        raise ValueError(f"{label} limit: {maximum} characters")

    if "\x00" in value:
        raise ValueError(f"{label} cannot contain a NUL character")
    return value


def _finite(value) -> bool:
    try:
        return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    except OverflowError:
        return False


def _basename(value: str) -> str:
    if not isinstance(value, str) or value in (".", "..") or any(c in value for c in "/\\:\x00"):
        raise ValueError("invalid file name")
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("invalid file name")
    return value


def _part(value: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "-", value.upper()).strip("-")[:24].rstrip("-") or "PART"


def job_key(value) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid run job")
    key = value.strip().upper()
    if not JOB_RE.fullmatch(key):
        raise ValueError("invalid run job")
    return key


def cycle_base(name) -> str:
    return re.sub(r"_C[0-9]{2}$", "", job_key(name))


def _detail(value: str, *, cycle_job: bool = False) -> str:
    pattern = r"[^A-Za-z0-9._-]+" if cycle_job else r"[^A-Za-z0-9.-]+"
    return re.sub(pattern, "-", _basename(value))[:40]


def _extension(kind: str, ext: str) -> str:
    if not isinstance(ext, str) or not re.fullmatch(r"\.?[A-Za-z0-9]+", ext):
        raise ValueError("invalid file extension")
    ext = ext.lstrip(".")
    if kind in _EXTENSIONS:
        if _EXTENSIONS[kind] == "DAT" and ext.lower() == "json":
            return "json"
        if ext.lower() != _EXTENSIONS[kind].lower():
            raise ValueError("invalid file extension for kind")
        return _EXTENSIONS[kind]
    if kind == "ATTACH" and ext.lower() in ATTACHMENT_EXTENSIONS:
        return ext
    if kind == "ARCMON" and ext.lower() in ("csv", "dat"):
        return ext
    raise ValueError("attachment extension limit: extension is not allowed")


def valid_file_name(run_id: str, name: str) -> bool:
    try:
        _run_id(run_id)
        _basename(name)
    except ValueError:
        return False
    if name in {f"{run_id}_{suffix}" for suffix in (*_SEAL_FILES, *DERIVED_FILES)}:
        return True

    for suffix, parents in ((".passes.csv", _PASS_KINDS), (".passes.json", _PASS_KINDS),
                            (".metadata.json", {"ROS2-JOB": "json", "GCODE": "gcode"}),
                            (".arcmon-passes.csv", {"ARCMON": "csv"})):
        if name.endswith(suffix):
            stem = name[:-len(suffix)]
            return any(re.fullmatch(re.escape(run_id) + rf"_{SEQ}_{re.escape(kind)}(?:_.+)?", stem)
                       and valid_file_name(run_id, f"{stem}.{ext}") for kind, ext in parents.items())
    kinds = "|".join((*_EXTENSIONS, "ARCMON", "ATTACH"))
    match = re.fullmatch(re.escape(run_id) + rf"_({SEQ})_({kinds})(?:_([A-Za-z0-9._-]{{1,40}}))?\.([A-Za-z0-9]+)", name)
    if not match or int(match[1]) == 0 or match[1] != f"{int(match[1]):02d}":
        return False
    if match[2] != "CYCLE-JOB" and "_" in (match[3] or ""):
        return False
    if match[2] in _JBI_KINDS and match[4] == "json":
        return True
    try:
        return _extension(match[2], match[4]) == match[4]
    except ValueError:
        return False


def _clean(value):
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()
                if re.sub(r"[^a-z0-9]", "", str(key).lower()) not in _PRIVATE_KEYS}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    return value


def layer_log(record: dict) -> list[dict]:

    log = record.get("layer_log", []) if isinstance(record, dict) else []
    if not isinstance(log, list):
        raise ValueError("invalid run layer_log")
    for index, row in enumerate(log, 1):
        if not isinstance(row, dict):
            raise ValueError(f"invalid run layer_log row {index}")
        pass_number = row.get("pass")
        if pass_number is None:
            continue
        if row.get("pass_base") != 1:
            raise ValueError(
                f"Run layer_log row {index} has pass {pass_number!r} but no pass_base: 1 "
                "marker; refusing to guess pass numbering")
        if type(pass_number) is not int or pass_number < 1:
            raise ValueError(
                f"Run layer_log row {index} has invalid 1-based pass {pass_number!r}")
    return log


def _record(root: Path, ws: str, run_id: str) -> dict:
    from . import run_trash
    if run_trash.erased(root, ws, run_id):
        raise FileNotFoundError("This run was permanently deleted.")
    _run_id(run_id)
    folder = _folder(root, ws, run_id)
    record = _read(folder / f"{run_id}_run.json")
    if record.get("run") != run_id or record.get("workspace") != ws:
        raise ValueError("invalid run metadata")
    record.setdefault("layer_log", [])
    layer_log(record)
    return record


def _active(root: Path, ws: str) -> dict | None:
    path = _base(root, ws) / "active.json"
    if not path.exists():
        return None
    from . import run_trash
    run_id = _read(path).get("run")
    return None if run_trash.erased(root, ws, run_id) else _record(root, ws, run_id)


def active(root: Path, ws: str) -> dict | None:
    with _lock(ws, root):
        record = _active(root, ws)
        return None if record is not None and _sealed(root, ws, record) else record


def load(root: Path, ws: str, run_id: str) -> dict:

    with _lock(ws, root):
        return _record(root, ws, run_id)


def load_revision(root: Path, ws: str, run_id: str) -> tuple[dict, str]:


    with _lock(ws, root):
        record = _record(root, ws, run_id)
        body = safe_read(_folder(root, ws, record["run"]) / f"{record['run']}_run.json", MAX_FILE_BYTES)
        return record, hashlib.sha256(body).hexdigest()


def _sealed(root: Path, ws: str, record: dict) -> bool:
    return (_folder(root, ws, record["run"]) / f"{record['run']}_SEALED.json").exists()


def _open(root: Path, ws: str, run_id: str | None = None) -> tuple[dict, Path]:
    if run_id is None:
        record = _active(root, ws)
    else:
        _run_id(run_id)
        try:
            record = _record(root, ws, run_id)
        except FileNotFoundError:
            raise ValueError(FINISHED) from None
    if record is None:
        raise ValueError(NO_RUN)
    _write_scope(root, ws, record["run"])
    folder = _folder(root, ws, record["run"])
    if (folder / f"{record['run']}_SEALED.json").exists() or record.get("status") != "open":
        raise ValueError(FINISHED)
    return record, folder


def takes_entries(root: Path, ws: str, run_id: str) -> bool:
    _run_id(run_id)
    with _lock(ws, root):
        try:
            record = _record(root, ws, run_id)
        except FileNotFoundError:
            return False
        return record.get("status") == "open" and not _sealed(root, ws, record)


def _audit(record: dict, actor, action: str, now=None, detail: dict | None = None) -> None:

    if actor is not None:
        actor = _text(actor, "audit actor", 320)
        record.setdefault("audit", []).append({"actor": actor, "action": action, "at": _now(now).isoformat(),
                                               **(detail or {})})


def _create(root: Path, ws: str, *, operator, name, part_hint, now, commit,
            setup=None, collaborators=None, audit_actor=None, auto_job=None,
            point_active: bool, prepare_only=False) -> dict:
    name = _text("" if name is None else name, "run name", 40)
    _basename(name)
    operator = _text(operator, "operator", 320)
    if not isinstance(part_hint, str):
        raise ValueError("invalid part hint")
    part = _part(name or part_hint)
    moment = _now(now)
    prefix = f"{moment.date().isoformat()}_{part}_r"
    base = _base(root, ws)
    with _ID_LOCK:
        used = set()
        from . import run_trash
        used.update(item["run"] for item in run_trash.entries(root))
        root_path = Path(root).absolute()
        _no_links(root_path)
        if root_path.exists():
            for workspace in root_path.iterdir():
                if WORKSPACE_RE.fullmatch(workspace.name):
                    other = _base(root, workspace.name)
                    if other.exists():
                        used.update(p.name for p in other.iterdir() if RUN_RE.fullmatch(p.name))


                    contexts = workspace / "_run-contexts"
                    _no_links(contexts)
                    if contexts.exists():
                        used.update(p.name for p in contexts.iterdir() if RUN_RE.fullmatch(p.name))
        number = 1
        while f"{prefix}{number:02d}" in used:
            number += 1
        run_id = f"{prefix}{number:02d}"
        folder = _folder(root, ws, run_id)
        record = {"schema": "waam-run/1", "run": run_id, "status": "open", "outcome": None,
                  "workspace": ws, "operator": operator, "part": part, "name": name or None,
                  "started_at": moment.isoformat(), "finished_at": None,
                  "commit": commit or os.environ.get("WAAM_COMMIT") or None,
                  "cell": "lc50s", "data_class": "preliminary", "files": [],
                  "temperatures": [], "layer_log": [], "notes": [], "measurements": None,
                  "arc_monitor": {"files": [], "summaries": [], "waiver": None}, "cycles": []}
        if auto_job is not None:
            record.update(auto=True, job=job_key(auto_job))
        if setup is not None:
            record["setup"] = setup
        if collaborators is not None:
            record["collaborators"] = collaborators
        _audit(record, audit_actor, "create", moment)
        metadata_name = f"{run_id}_run.json"
        pointer = _json({"run": run_id})
        body = _json(record)
        _capacity(base, folder, {metadata_name: body}, len(pointer) if point_active else 0)
        if prepare_only:
            return record
        folder.mkdir(parents=True, exist_ok=False, mode=0o700)
        try:
            _atomic(folder / metadata_name, body)
            if point_active:
                _atomic(base / "active.json", pointer)
        except (OSError, ValueError):
            (folder / metadata_name).unlink(missing_ok=True)
            folder.rmdir()
            raise
        return record


def _start(root: Path, ws: str, *, operator, name, part_hint, now, commit,
           setup=None, collaborators=None, audit_actor=None) -> dict:
    previous = _active(root, ws)
    if previous is not None:
        if not _sealed(root, ws, previous):
            raise ValueError("A run is already open; finish it before starting another.")
        (_base(root, ws) / "active.json").unlink()
    return _create(root, ws, operator=operator, name=name, part_hint=part_hint, now=now, commit=commit,
                   setup=setup, collaborators=collaborators, audit_actor=audit_actor, point_active=True)


def _start_auto(root: Path, ws: str, key: str, *, operator, now, commit) -> dict:
    key = job_key(key)
    return _create(root, ws, operator=operator, name=key, part_hint=key, now=now, commit=commit,
                   auto_job=key, point_active=False)


def start(root: Path, ws: str, *, operator, name=None, part_hint="", now=None, commit=None,
          setup=None, collaborators=None, audit_actor=None) -> dict:
    with _lock(ws, root):
        return _start(root, ws, operator=operator, name=name, part_hint=part_hint, now=now, commit=commit,
                      setup=setup, collaborators=collaborators, audit_actor=audit_actor)


def _pin_path(root: Path, ws: str) -> Path:
    return _base(root, ws) / "pin.json"


def _pinned_record(root: Path, ws: str) -> tuple[dict, dict] | None:
    path = _pin_path(root, ws)
    if not path.exists():
        return None
    pointer = _read(path)
    run_id = pointer.get("run")
    try:
        _run_id(run_id)
        record = _record(root, ws, run_id)
    except FileNotFoundError:
        return None
    if record.get("status") != "open" or _sealed(root, ws, record):
        return None
    return record, pointer


def pinned(root: Path, ws: str) -> dict | None:
    with _lock(ws, root):
        found = _pinned_record(root, ws)
        if found is None:
            return None
        record, pointer = found
        return {"run": record["run"], "name": record.get("name"), "job": record.get("job"),
                "auto": record.get("auto") is True, "by": pointer.get("by"), "at": pointer.get("at")}


def pin(root: Path, ws: str, run_id: str, *, by, now=None) -> dict:
    _run_id(run_id)
    by = _text(by, "pin actor", 320)
    with _lock(ws, root):
        _open(root, ws, run_id)
        _atomic(_pin_path(root, ws), _json({"run": run_id, "by": by, "at": _now(now).isoformat()}))
        return pinned(root, ws)


def unpin(root: Path, ws: str, run_id: str | None = None) -> dict | None:
    if run_id is not None:
        _run_id(run_id)
    with _lock(ws, root):
        path = _pin_path(root, ws)
        if path.exists() and (run_id is None or _read(path).get("run") == run_id):
            path.unlink()
        return pinned(root, ws)


def _filing_target(root: Path, ws: str, key: str, *, skip=frozenset()) -> dict | None:
    found = _pinned_record(root, ws)
    if found is not None:
        _write_scope(root, ws, found[0]["run"])
        return found[0]
    return _job_target(root, ws, key, skip=skip)


def _job_target(root: Path, ws: str, key: str, *, skip=frozenset()) -> dict | None:
    from . import run_trash
    base = _base(root, ws)
    candidates = []
    if base.exists():
        for candidate in base.iterdir():
            if not RUN_RE.fullmatch(candidate.name) or candidate.name in skip:
                continue
            if run_trash.hidden(root, ws, candidate.name):
                continue
            if _bound(root, ws, candidate.name):
                continue
            record = _record(root, ws, candidate.name)
            if (record.get("status") == "open" and not _sealed(root, ws, record)
                    and record.get("auto") is True and record.get("job") == key):
                started = record.get("started_at")
                if not isinstance(started, str):
                    raise ValueError("invalid run metadata")
                try:
                    started_at = dt.datetime.fromisoformat(started)
                except ValueError:
                    raise ValueError("invalid run metadata") from None
                candidates.append((started_at, record["run"], record))
    return max(candidates, default=(None, None, None))[-1]


def _skip_ids(skip) -> frozenset[str]:
    return frozenset(skip() if callable(skip) else skip)


def filing_target(root: Path, ws: str, key, *, skip=frozenset()) -> dict | None:
    key = job_key(key)
    with _lock(ws, root):
        return _filing_target(root, ws, key, skip=_skip_ids(skip))


def find_or_create_auto(root: Path, ws: str, key, *, operator, now=None, commit=None,
                        skip=frozenset()) -> dict:

    key = job_key(key)
    with _lock(ws, root):
        record = _job_target(root, ws, key, skip=_skip_ids(skip))
        return record or _start_auto(root, ws, key, operator=operator, now=now, commit=commit)


def _save(root: Path, ws: str, record: dict, folder: Path) -> None:
    _write_scope(root, ws, record["run"])
    filename = f"{record['run']}_run.json"
    body = _json(record)
    _capacity(_base(root, ws), folder, {filename: body})
    _atomic(folder / filename, body)


def _latest_passes(record: dict, folder: Path, job: str | None) -> tuple[str, list] | None:


    tables = [item["name"] for item in record["files"] if item["name"].endswith(".passes.json")
              and re.search(rf"_{SEQ}_(WELD|CYCLE)-JOB", item["name"])]
    for name in reversed(tables):
        data = json.loads(safe_read(folder / name, MAX_FILE_BYTES))
        if not job or data.get("job") == job:
            return name, data.get("passes") or []
    if tables:
        data = json.loads(safe_read(folder / tables[-1], MAX_FILE_BYTES))
        return tables[-1], data.get("passes") or []
    return None


def add_file(root: Path, ws: str, *, kind, body, detail="", ext, source, sidecar=None,
             operator="", part_hint="", start_if_none=False, now=None, name=None,
             commit=None, arcmon_summary=None, passes=None, audit_actor=None,
             job=None, run=None, skip=frozenset(), _plan_only=False, cycle=None) -> str | dict | None:


    _workspace(ws)
    if _plan_only and (run is None or job is not None or start_if_none):
        raise ValueError("archive planning requires an explicit existing run")
    if cycle is not None and (not _plan_only or kind != "CYCLE-JOB" or not isinstance(cycle, dict)
                              or type(cycle.get("cycle")) is not int or cycle["cycle"] < 1):
        raise ValueError("a cycle record joins only a planned CYCLE-JOB filing")
    if not isinstance(kind, str) or kind not in {*_EXTENSIONS, "ARCMON", "ATTACH"}:
        raise ValueError("invalid run file kind")
    if not isinstance(body, bytes) or len(body) > MAX_FILE_BYTES:
        raise ValueError("single file limit: 25 MB")
    if source not in ("workbench", "robot", "operator"):
        raise ValueError("invalid run file source")
    if sidecar is not None and not isinstance(sidecar, dict):
        raise ValueError("invalid job sidecar")
    if job is not None and run is not None:
        raise ValueError("job and run are mutually exclusive")
    key = job_key(job) if job is not None else None
    if run is not None:
        _run_id(run)
    detail = _detail(detail, cycle_job=kind == "CYCLE-JOB")
    extension = _extension(kind, ext)
    moment = _now(now)
    with _lock(ws, root):
        if key is not None:
            record = _filing_target(root, ws, key, skip=_skip_ids(skip))
            if record is None:
                if not start_if_none:
                    return None
                record = _start_auto(root, ws, key, operator=operator, now=moment,
                                     commit=commit or (sidecar or {}).get("commit"))
            record, folder = _open(root, ws, record["run"])
        elif run is not None:
            record, folder = _open(root, ws, run)
        else:
            record = _active(root, ws)
            if record is None or (start_if_none and _sealed(root, ws, record)):
                if not start_if_none:
                    return None
                record = _start(root, ws, operator=operator, name=name, part_hint=part_hint,
                                now=moment, commit=commit or (sidecar or {}).get("commit"))
            record, folder = _open(root, ws)
        digest = hashlib.sha256(body).hexdigest()
        if kind == "PART":
            for item in record["files"]:
                if item["kind"] == "PART" and item["sha256"] == digest:
                    return item["name"]
        sequence = 1 + max((int(item["name"][len(record["run"]) + 1:].split("_", 1)[0])
                            for item in record["files"]), default=0)
        stem = f"{record['run']}_{sequence:02d}_{kind}" + (f"_{detail}" if detail else "")
        filename = f"{stem}.{extension}"
        changes = {filename: body}
        if kind in _JBI_KINDS or (_plan_only and kind in ("GCODE", "ROS2-JOB")):
            sidecar = sidecar or {}
            metadata = {"kind": kind, "job": sidecar.get("job", detail),
                        "exported_at": moment.isoformat(), "commit": sidecar.get("commit", record["commit"]),
                        "params": _clean(sidecar.get("params", {})), "query": _clean(sidecar.get("query", {})),
                        "summary": _clean(sidecar.get("summary")), "sha256": digest}
            measure_stops = sidecar.get("measure_stops")
            if measure_stops is None and isinstance(metadata["summary"], dict):
                measure_stops = metadata["summary"].get("measure_stops")
            if measure_stops is not None:
                metadata["measure_stops"] = _clean(measure_stops)
            if kind == "CYCLE-JOB":
                metadata.update(cycle=_clean(sidecar.get("cycle")), stations=_clean(sidecar.get("stations", [])))
            if "condition_files" in sidecar:

                metadata["condition_files"] = _clean(sidecar["condition_files"])
            if "fred" in sidecar:
                if not _plan_only or not _bound(root, ws, record["run"]):
                    raise ValueError("Fred identity requires the canonical program filing adapter")
                metadata["fred"] = _clean(sidecar["fred"])
            if passes is not None and kind in _PASS_KINDS:
                metadata.update(passes={**_clean(sidecar.get("passes") or {}),
                                        "csv": f"{stem}.passes.csv", "json": f"{stem}.passes.json"})
            changes[f"{stem}.json" if kind in _JBI_KINDS else f"{stem}.metadata.json"] = _json(metadata)
        derived = {}
        if passes is not None and kind in _PASS_KINDS:
            rows = _clean(list(passes))
            job = (sidecar or {}).get("job", detail)
            derived[f"{stem}.passes.csv"] = pass_tables.to_csv(rows)
            derived[f"{stem}.passes.json"] = pass_tables.to_json(rows, run=record["run"], job=job,
                                                                 job_file=filename)
        if kind == "ARCMON" and (arcmon_summary or {}).get("kind") == "realtime-csv":
            try:
                found = _latest_passes(record, folder, arcmon_summary.get("job"))
                joined = None if found is None else arcmon.per_pass(body, found[1])
            except (ValueError, OSError) as exc:

                found, joined = None, None
                arcmon_summary = {**arcmon_summary, "passes": {"error": str(exc)[:300]}}
            if joined is not None:
                derived[f"{stem}.arcmon-passes.csv"] = arcmon.passes_csv(joined["rows"])
                shown = joined["rows"][:_MAX_SUMMARY_PASSES]
                arcmon_summary = {**arcmon_summary, "passes": {
                    **joined, "rows": shown, "rows_total": len(joined["rows"]),
                    "table": found[0], "file": f"{stem}.arcmon-passes.csv"}}
        changes.update(derived)
        for stored, data in changes.items():
            if not valid_file_name(record["run"], stored) or (folder / stored).exists():
                raise ValueError("invalid or existing run file name")
            stored_kind = ("ARCMON-PASSES" if stored.endswith(".arcmon-passes.csv")
                           else "PASSES" if stored in derived else kind)
            record["files"].append({"name": stored, "kind": stored_kind, "sha256": hashlib.sha256(data).hexdigest(),
                                    "bytes": len(data), "added_at": moment.isoformat(), "source": source})
        if kind == "ARCMON":
            record["arc_monitor"]["files"].append(filename)
            if arcmon_summary is not None:
                record["arc_monitor"]["summaries"].append(_clean(arcmon_summary))
        if cycle is not None:
            item = json.loads(_json(_clean({**cycle, "file": filename})))
            cycles = record.setdefault("cycles", [])
            index = next((i for i, old in enumerate(cycles) if old["cycle"] == item["cycle"]), len(cycles))
            cycles[index:index + 1] = [item]
            sync_cycle_entries(record, item)
            backfill_cycle_entries(record)
        _audit(record, audit_actor, "add", moment)
        metadata_name = f"{record['run']}_run.json"
        changes[metadata_name] = _json(record)
        _capacity(_base(root, ws), folder, changes)
        if _plan_only:
            return {"filename": filename, "files": changes,
                    "previous_sha256": hashlib.sha256(safe_read(folder / metadata_name, MAX_FILE_BYTES)).hexdigest()}
        written = []
        try:
            for stored, data in changes.items():
                _atomic(folder / stored, data)
                if stored != metadata_name:
                    written.append(folder / stored)
        except (OSError, ValueError):
            for path in written:
                path.unlink(missing_ok=True)
            raise
        return filename


def _derived_changes(run_id: str, derived) -> dict[str, bytes]:
    if not isinstance(derived, dict) or not all(
            suffix in DERIVED_FILES and isinstance(body, bytes) for suffix, body in derived.items()):
        raise ValueError("invalid derived run file")
    return {f"{run_id}_{suffix}": body for suffix, body in derived.items()}


def put_derived(root: Path, ws: str, derived: dict, *, run=None) -> list[str]:


    with _lock(ws, root):
        record, folder = _open(root, ws, run)
        changes = _derived_changes(record["run"], derived)
        metadata = f"{record['run']}_run.json"
        _capacity(_base(root, ws), folder, {**changes, metadata: safe_read(folder / metadata, MAX_FILE_BYTES)})
        for name, body in changes.items():
            path = folder / name
            if not (path.exists() and safe_read(path, MAX_FILE_BYTES) == body):
                _atomic(path, body)
        return sorted(changes)


def temperature_item(*, value, unit, stage, note="", cycle=None, now=None, source=None,
                     case=None, range_case=None, emissivity=None, serial=None,
                     image=None, raw_image=None, voided=None, void_reason=None,
                     frame_sha=None, settings_hash=None, ir_format=None,
                     image_status=None, image_note=None, run_key=None, cell_run_id=None,
                     arc_off_at=None, plus_minus_c=None, calibration=None, raw_max_c=None) -> dict:


    if not isinstance(unit, str) or unit not in ("F", "C") or not isinstance(stage, str) or stage not in _STAGES:
        raise ValueError("invalid temperature unit or stage")
    if not _finite(value):
        raise ValueError("temperature must be finite")
    if not -40 <= value <= (2500 if unit == "F" else 1400):
        raise ValueError("temperature limit: -40..2500 F or -40..1400 C")
    if cycle is not None and (type(cycle) is not int or not 1 <= cycle <= MAX_LOG_INDEX):
        raise ValueError("cycle must be a positive whole number within the supported range")
    note = _text(note, "temperature note", 200)
    at_str = _text(now, "temperature time", 64) if isinstance(now, str) and now else _now(now).isoformat()
    item = {"at": at_str, "value": value, "unit": unit,
            "value_c": (value - 32) * 5 / 9 if unit == "F" else value, "stage": stage, "note": note, "cycle": cycle}
    if source is not None:
        if source not in ("camera", "manual", "estimate"):
            raise ValueError("invalid temperature source")
        item["source"] = source
    rc = case if case is not None else range_case
    if rc is not None:
        if type(rc) is not int or rc not in (1, 2):
            raise ValueError("invalid temperature range case")
        if case is not None:
            item["case"] = rc
        if range_case is not None:
            item["range_case"] = rc
    if emissivity is not None:
        if not _finite(emissivity) or not 0.01 <= float(emissivity) <= 1.0:
            raise ValueError("invalid emissivity")
        item["emissivity"] = float(emissivity)
    if serial is not None:
        item["serial"] = _text(serial, "camera serial", 64)
    if image is not None:
        item["image"] = _basename(image)
    if raw_image is not None:
        item["raw_image"] = _basename(raw_image)
    if voided is not None:
        if type(voided) is not bool:
            raise ValueError("voided must be a bool")
        item["voided"] = voided
    if void_reason is not None:
        item["void_reason"] = _text(void_reason, "void reason", 200)
    for key, digest, length in (("frame_sha", frame_sha, 64), ("settings_hash", settings_hash, 16)):
        if digest is not None:
            if not isinstance(digest, str) or not re.fullmatch(rf"[0-9a-f]{{{length}}}", digest):
                raise ValueError(f"invalid {key}")
            item[key] = digest
    if ir_format is not None:
        if ir_format not in ("TemperatureLinear10mK", "TemperatureLinear100mK"):
            raise ValueError("invalid temperature IR format")
        item["ir_format"] = ir_format
    if image_status is not None:
        if image_status not in ("available", "unavailable"):
            raise ValueError("invalid temperature image status")
        item["image_status"] = image_status
    if image_note is not None:
        item["image_note"] = _text(image_note, "temperature image note", 200)
    if run_key is not None:
        if not isinstance(run_key, str) or not re.fullmatch(r"[0-9a-f]{32}", run_key):
            raise ValueError("invalid cell run key")
        item["run_key"] = run_key
    if cell_run_id is not None:
        if type(cell_run_id) is not int or not 1 <= cell_run_id <= 2 ** 63 - 1:
            raise ValueError("invalid cell run id")
        item["cell_run_id"] = cell_run_id
    if arc_off_at is not None:
        event_time = _text(arc_off_at, "arc-off time", 64)
        try:
            event, captured = dt.datetime.fromisoformat(event_time), dt.datetime.fromisoformat(at_str)
        except ValueError:
            raise ValueError("arc-off and capture times must include valid time zones") from None
        if any(moment.tzinfo is None or moment.utcoffset() is None for moment in (event, captured)):
            raise ValueError("arc-off and capture times must include valid time zones")
        if event > captured:
            raise ValueError("arc-off time cannot follow the capture time")
        item["arc_off_at"] = event_time
    if plus_minus_c is not None:
        if not _finite(plus_minus_c) or not 0 < float(plus_minus_c) <= 500:
            raise ValueError("invalid temperature uncertainty")
        item["plus_minus_c"] = float(plus_minus_c)
    if calibration is not None:
        if not isinstance(calibration, str) or re.fullmatch(r"[0-9a-f]{64}", calibration) is None:
            raise ValueError("invalid range calibration id")
        item["calibration"] = calibration
    if raw_max_c is not None:
        if not _finite(raw_max_c) or not -273.15 <= raw_max_c <= 2000:
            raise ValueError("invalid raw camera temperature")
        item["raw_max_c"] = float(raw_max_c)
    return item


def add_temperature(root: Path, ws: str, *, value, unit, stage, note="", cycle=None, now=None,
                    source=None, case=None, range_case=None, emissivity=None, serial=None,
                    image=None, raw_image=None, voided=None, void_reason=None,
                    frame_sha=None, settings_hash=None, ir_format=None,
                    image_status=None, image_note=None, run_key=None, cell_run_id=None, arc_off_at=None,
                    plus_minus_c=None, calibration=None, raw_max_c=None, audit_actor=None, run=None) -> dict:
    item = temperature_item(value=value, unit=unit, stage=stage, note=note, cycle=cycle, now=now,
                            source=source, case=case, range_case=range_case, emissivity=emissivity,
                            serial=serial, image=image, raw_image=raw_image,
                            voided=voided, void_reason=void_reason,
                            frame_sha=frame_sha, settings_hash=settings_hash, ir_format=ir_format,
                            image_status=image_status, image_note=image_note,
                            run_key=run_key, cell_run_id=cell_run_id, arc_off_at=arc_off_at,
                            plus_minus_c=plus_minus_c, calibration=calibration, raw_max_c=raw_max_c)
    with _lock(ws, root):
        record, folder = _open(root, ws, run)
        record["temperatures"].append(item)
        _audit(record, audit_actor, "temperature", None if isinstance(now, str) else now)
        _save(root, ws, record, folder)
        return record


WRITE_ONCE_CYCLE_KEYS = ("stage2_evidence",)


def set_cycle(root: Path, ws: str, record: dict, *, run=None, audit_actor=None, audit_action="cycle",
              audit_detail: dict | None = None) -> dict:


    if not isinstance(record, dict) or type(record.get("cycle")) is not int or record["cycle"] < 1:
        raise ValueError("cycle must be a positive whole number")
    item = json.loads(_json(_clean(record)))
    with _lock(ws, root):
        target, folder = _open(root, ws, run)
        cycles = target.setdefault("cycles", [])
        index = next((i for i, old in enumerate(cycles) if old["cycle"] == item["cycle"]), len(cycles))
        if index == len(cycles):
            cycles.append(item)
        else:


            for key in WRITE_ONCE_CYCLE_KEYS:
                if key in cycles[index] and key not in item:
                    item[key] = cycles[index][key]
            cycles[index] = item
        sync_cycle_entries(target, item)
        backfill_cycle_entries(target)
        _audit(target, audit_actor, audit_action,
               detail={**(audit_detail or {}), "cycle": item["cycle"], "status": item.get("status")})
        _save(root, ws, target, folder)
        return target


def _entry_reading(value) -> dict | None:
    if not isinstance(value, dict) or value.get("voided") or not _finite(value.get("value_c")):
        return None
    return {"value_c": float(value["value_c"]), "source": value.get("source") or "manual", "at": value.get("at")}


def sync_cycle_entries(record: dict, cycle: dict) -> list[dict]:


    layers = cycle.get("layers")
    number = cycle.get("cycle")
    if (type(number) is not int or not isinstance(layers, (list, tuple)) or len(layers) != 2
            or any(type(layer) is not int or layer < 0 for layer in layers) or layers[0] > layers[1]
            or layers[1] - layers[0] > 10_000):
        return record.get("cycle_entries", [])
    entries = record.setdefault("cycle_entries", [])
    kept = {entry["layer"]: entry for entry in entries if entry.get("cycle") == number}
    others = [entry for entry in entries if entry.get("cycle") != number]
    imported = cycle.get("status") in ("imported", "applied")
    hits = cycle.get("hits")
    fresh = []
    for layer in range(layers[0], layers[1] + 1):
        old = kept.get(layer) or {}
        entry = {"layer": layer, "cycle": number, "source": "auto", "file": cycle.get("file"),
                 "opened_at": old.get("opened_at") or cycle.get("exported_at"),
                 "status": "recorded" if imported else "open"}
        if imported:
            entry.update(recorded_at=cycle.get("imported_at"), var_file=cycle.get("var_file"),
                         touches=cycle.get("touches"),
                         hits=successful_hits(hits))
            if layer == layers[1]:
                entry.update(t_before=_entry_reading(cycle.get("t_before")),
                             t_after=_entry_reading(cycle.get("t_after")))
                _entry_height(entry, cycle)
        fresh.append(entry)
    entries[:] = sorted(others + fresh, key=lambda entry: (entry["layer"], entry["cycle"]))
    return entries


def backfill_cycle_entries(record: dict) -> list[dict]:


    have = {entry.get("cycle") for entry in record.get("cycle_entries") or [] if isinstance(entry, dict)}
    for cycle in record.get("cycles") or []:
        if isinstance(cycle, dict) and cycle.get("cycle") not in have:
            sync_cycle_entries(record, cycle)
        elif isinstance(cycle, dict):


            for entry in record.get("cycle_entries") or []:
                if entry.get("cycle") == cycle.get("cycle") and entry.get("source") == "auto" \
                        and entry.get("status") == "recorded":
                    entry["hits"] = successful_hits(cycle.get("hits"))
                    if entry.get("layer") == (cycle.get("layers") or [None])[-1]:
                        _entry_height(entry, cycle)
    return record.get("cycle_entries", [])


def successful_hits(hits) -> int | None:

    if type(hits) is int:
        return hits if hits >= 0 else None
    if isinstance(hits, (list, dict)):
        values = hits.values() if isinstance(hits, dict) else hits
        return sum(type(value) in (bool, int) and value == 1 for value in values)
    return None


def _entry_height(entry, cycle):
    from .touch_height import describe
    value = (cycle.get("summary") or {}).get("touch_height") or {}
    if value:
        entry["touch_height"] = value
        entry["height_note"] = describe(value)


def camera_layer_row(record: dict, layer: int) -> dict | None:

    rows = [row for row in record.get("layer_log", []) if row.get("layer") == layer]
    return next((row for row in rows if row.get("pass") is None), rows[0] if len(rows) == 1 else None)


def writable_camera_marks(previous: dict, selected: dict) -> dict:


    provenance = previous.get("reading_provenance") or {}
    protected = {key for key in previous.get("readings") or {}
                 if (provenance.get(key) or {}).get("source", previous.get("readings_source"))
                 not in ("camera", "estimate")}
    if protected and previous.get("readings_basis") != "arc_off":
        return {}
    return {str(key): value for key, value in selected.items() if str(key) not in protected}


_READING_PROVENANCE_KEYS = frozenset((
    "at", "unit", "source", "case", "range_case", "emissivity", "serial",
    "frame_sha", "settings_hash", "ir_format", "image_status", "image_note",
    "run_key", "cell_run_id", "arc_off_at", "calibration", "raw_max_c", "plus_minus_c",
))


def _reading_provenance(value) -> dict:
    if not isinstance(value, dict) or set(value) - _READING_PROVENANCE_KEYS:
        raise ValueError("invalid reading provenance")
    at = _text(value.get("at"), "reading time", 64)
    try:
        captured = dt.datetime.fromisoformat(at)
    except ValueError:
        raise ValueError("reading time must include a valid time zone") from None
    if captured.tzinfo is None or captured.utcoffset() is None:
        raise ValueError("reading time must include a valid time zone")
    if value.get("unit") not in ("C", "F"):
        raise ValueError("reading provenance needs a temperature unit")
    item = temperature_item(value=0, stage="other", now=at, **{
        key: field for key, field in value.items() if key != "at"
    })
    return {key: field for key, field in item.items() if key in _READING_PROVENANCE_KEYS}


def superseded_camera_marks(previous: dict, selected: dict, *, scalar_readings=(), recording_keys=()) -> frozenset[str]:


    camera_sources = ("camera", "estimate")
    continuation_keys = frozenset(recording_keys)
    if any(not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key) for key in continuation_keys):
        raise ValueError("invalid camera continuation key")
    provenance = previous.get("reading_provenance") or {}

    def source(second):
        return (provenance.get(second) or {}).get("source") or previous.get("readings_source")

    def execution(reading):
        key = reading.get("run_key")
        ident = reading.get("cell_run_id", reading.get("run_id"))
        return (key if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{32}", key) else None,
                ident if type(ident) is int and ident > 0 else None)

    def relation(left, right):
        left_key, left_id = execution(left)
        right_key, right_id = execution(right)
        if left_key is not None and right_key is not None:
            return left_key == right_key or {left_key, right_key} <= continuation_keys
        if left_id is not None and right_id is not None:
            return left_id == right_id
        return None

    def moment(raw):
        if not isinstance(raw, str):
            return None
        try:
            value = dt.datetime.fromisoformat(raw)
            return value.astimezone(dt.timezone.utc) if value.utcoffset() is not None else None
        except (ValueError, OverflowError):
            return None

    def same_capture(second, old, new):
        old_value = (previous.get("readings") or {}).get(second)
        new_value = new.get("value_c")
        if not _finite(old_value) or not _finite(new_value):
            return False
        tolerance = 1e-6
        if previous.get("unit") == "F":
            old_value = (old_value - 32) * 5 / 9

            tolerance = 0.005 * 5 / 9 + 1e-9
        return (math.isclose(old_value, new_value, rel_tol=0, abs_tol=tolerance)
                and moment(old.get("at")) == moment(new.get("at"))
                and (old.get("source") or source(second)) == (new.get("source") or "camera")
                and all(old.get(key) is None or new.get(key) is None or old[key] == new[key]
                        for key in ("frame_sha", "settings_hash", "ir_format")))

    current = [reading for reading in (*selected.values(), *scalar_readings) if isinstance(reading, dict)]
    identified = [reading for reading in current if any(value is not None for value in execution(reading))]
    reference = identified[0] if identified else {}
    if any(relation(reference, reading) is False for reading in identified):
        raise ValueError("Camera readings must belong to one execution.")
    events = {event for reading in selected.values()
              if (event := moment(reading.get("arc_off_at"))) is not None}
    new_curve = bool(selected) and (bool(identified) or bool(events))
    changed_overlap = any(
        source(second) in camera_sources and relation(provenance.get(second) or {}, reference) is True
        and not same_capture(second, provenance.get(second) or {}, reading)
        for second, reading in selected.items() if second in (previous.get("readings") or {})
    )
    retired = set()
    for second in previous.get("readings") or {}:
        if second in selected or source(second) not in camera_sources:
            continue
        old = provenance.get(second) or {}
        same_execution = relation(old, reference)
        old_event = moment(old.get("arc_off_at"))
        if (same_execution is False or (old_event is not None and events and old_event not in events)
                or (same_execution is True and changed_overlap and (old_event is None or not events))
                or (same_execution is None and new_curve and (old_event is None or old_event not in events))):
            retired.add(second)
    return frozenset(retired)


def layer_item(row: dict, now=None) -> dict:

    fields = {"layer", "pass", "pass_base", "unit", "pre_weld", "readings", "readings_basis",
              "park_travel_s_est", "height_mm", "height_source", "width_mm", "current_a", "voltage_v",
              "arc_time_s", "interpass_held", "note", "at",
              "pre_weld_source", "pre_weld_at", "pre_weld_image", "readings_source", "reading_images",
              "reading_provenance", "pre_weld_provenance"}
    if not isinstance(row, dict) or set(row) - fields:
        raise ValueError("invalid layer row")
    layer, pass_number = row.get("layer"), row.get("pass")
    if type(layer) is not int or not 0 <= layer <= MAX_LOG_INDEX:
        raise ValueError("layer must be a nonnegative whole number within the supported range")
    if pass_number is not None and (type(pass_number) is not int or not 1 <= pass_number <= MAX_LOG_INDEX):
        raise ValueError("pass must be a whole number >= 1 within the supported range")
    if row.get("pass_base", 1) != 1:
        raise ValueError("pass_base must be 1")
    unit = row.get("unit")
    if not isinstance(unit, str) or unit not in ("F", "C"):
        raise ValueError("invalid temperature unit")
    item = {"layer": layer, "pass": pass_number, "unit": unit}
    if pass_number is not None:
        item["pass_base"] = 1
    for key, low, high in (("pre_weld", -50, 2000), ("park_travel_s_est", 0, 7200),
                           ("height_mm", 0, MAX_PART_MM), ("width_mm", 0, MAX_PART_MM),
                           ("current_a", 0, 2000), ("voltage_v", 0, 200), ("arc_time_s", 0, 3600)):
        if key in ("current_a", "voltage_v", "arc_time_s") and key not in row:
            continue
        value = row.get(key)
        if value is not None and (not _finite(value) or not low <= value <= high):
            raise ValueError(f"{key} must be finite and in {low}..{high}")
        item[key] = float(value) if value is not None else None
    readings = row.get("readings", {})
    if not isinstance(readings, dict):
        raise ValueError("readings must be a seconds-to-temperature object")
    item["readings"] = {}
    for key, value in readings.items():
        if not isinstance(key, str) or not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", key):
            raise ValueError("reading seconds must be numeric keys in 0..7200")
        seconds = float(key)
        if not math.isfinite(seconds) or not 0 <= seconds <= 7200:
            raise ValueError("reading seconds must be numeric keys in 0..7200")
        canonical = str(int(seconds)) if seconds.is_integer() else str(seconds)
        if canonical in item["readings"]:
            raise ValueError("reading seconds must be distinct")
        if not _finite(value) or not -50 <= value <= 2000:
            raise ValueError("reading temperature must be finite and in -50..2000")
        item["readings"][canonical] = float(value)
    basis = row.get("readings_basis")
    if basis is not None:
        if not isinstance(basis, str) or basis != "arc_off":
            raise ValueError("readings_basis must be arc_off")
        item["readings_basis"] = basis
    held = row.get("interpass_held")
    if held is not None:
        if type(held) is not bool:
            raise ValueError("interpass_held must be true or false")
        item["interpass_held"] = held
    source = row.get("height_source")
    if source is not None and (not isinstance(source, str) or source not in ("sense", "manual")):
        raise ValueError("invalid height source")
    item.update(height_source=source, note=_text(row.get("note", ""), "layer note", 200), at=_now(now).isoformat())
    for opt_src in ("pre_weld_source", "readings_source"):
        if opt_src in row and row[opt_src] is not None:
            if row[opt_src] not in ("camera", "manual", "estimate"):
                raise ValueError(f"invalid {opt_src}")
            item[opt_src] = row[opt_src]
    if "pre_weld_at" in row and row["pre_weld_at"] is not None:
        item["pre_weld_at"] = _text(row["pre_weld_at"], "pre_weld_at", 64)
    if "pre_weld_image" in row and row["pre_weld_image"] is not None:
        item["pre_weld_image"] = _basename(row["pre_weld_image"])
    if "reading_images" in row and row["reading_images"] is not None:
        if not isinstance(row["reading_images"], dict):
            raise ValueError("reading_images must be an object")
        item["reading_images"] = {str(k): _basename(v) for k, v in row["reading_images"].items() if v is not None}
    if row.get("pre_weld_provenance") is not None:
        if item["pre_weld"] is None:
            raise ValueError("pre-weld provenance needs a reading")
        item["pre_weld_provenance"] = _reading_provenance(row["pre_weld_provenance"])
    if row.get("reading_provenance") is not None:
        provenance = row["reading_provenance"]
        if not isinstance(provenance, dict):
            raise ValueError("reading_provenance must be an object")
        item["reading_provenance"] = {}
        for key, value in provenance.items():
            if not isinstance(key, str) or key not in readings:
                raise ValueError("reading provenance must name a saved reading")
            seconds = float(key)
            canonical = str(int(seconds)) if seconds.is_integer() else str(seconds)
            if canonical in item["reading_provenance"]:
                raise ValueError("reading provenance seconds must be distinct")
            item["reading_provenance"][canonical] = _reading_provenance(value)
    return item


def _upsert_layer(rows: list, item: dict, provenance: dict | None = None) -> dict | None:


    index = next((i for i, old in enumerate(rows)
                  if (old["layer"], old.get("pass")) == (item["layer"], item["pass"])), len(rows))
    previous = rows[index] if index < len(rows) else None
    merged = {**(previous or {}), **item}
    if previous and "cell_evidence" in previous:
        from .human_cell_entries import field_value
        evidence = dict(previous["cell_evidence"])
        evidence["fields"] = {field: value for field, value in evidence["fields"].items()
            if field_value(merged, field) == value and (not field.startswith("reading_") or
                (previous.get("unit") == merged.get("unit") and previous.get("readings_basis") == item.get("readings_basis")))}
        incoming = item.get("cell_evidence")
        if incoming is not None and provenance is None:
            retained = {field: value for field, value in evidence["fields"].items() if field not in incoming["fields"]}
            if retained and any(evidence.get(key) != incoming.get(key)
                                for key in ("archive", "run_key", "evidence_sha256")):
                raise ValueError("This row still contains accepted values from another attempt. Review those values before replacing its evidence.")
            merged["cell_evidence"] = {**incoming, "fields": {**retained, **incoming["fields"]}}
        elif evidence["fields"] and provenance is None:
            merged["cell_evidence"] = evidence
        else:
            merged.pop("cell_evidence", None)
    if previous is not None:
        same_unit = previous.get("unit") == item.get("unit")
        same_basis = previous.get("readings_basis") == item.get("readings_basis")
        unchanged = {key for key, value in item.get("readings", {}).items()
                     if same_unit and same_basis and previous.get("readings", {}).get(key) == value}
        for field in ("reading_provenance", "reading_images"):
            if field not in item:
                kept = {key: value for key, value in (previous.get(field) or {}).items() if key in unchanged}
                if kept:
                    merged[field] = kept
                else:
                    merged.pop(field, None)
        if not same_unit or previous.get("pre_weld") != item.get("pre_weld"):
            for field in ("pre_weld_provenance", "pre_weld_source", "pre_weld_at", "pre_weld_image"):
                if field not in item:
                    merged.pop(field, None)
        if ("readings_source" not in item and
                (not same_basis or not same_unit or previous.get("readings") != item.get("readings"))):
            merged.pop("readings_source", None)
    if "readings_basis" not in item:
        merged.pop("readings_basis", None)
    merged.pop("provenance", None)
    if provenance is not None:
        merged["provenance"] = provenance
    if previous is None:
        rows.append(merged)
    else:
        rows[index] = merged
    return previous


def set_layer_row(root: Path, ws: str, row: dict, *, now=None, audit_actor=None, run=None) -> dict:

    item = layer_item(row, now)
    with _lock(ws, root):
        record, folder = _open(root, ws, run)
        previous = _upsert_layer(record["layer_log"], item)
        detail = None
        if (previous is not None and previous.get("readings")
                and previous.get("readings_basis") != item.get("readings_basis")):
            detail = {"replaced_rows": [previous],
                      "readings_basis_before": previous.get("readings_basis") or "after_park",
                      "readings_basis_after": item.get("readings_basis") or "after_park"}
        _audit(record, audit_actor, "layer-row", now, detail)
        _save(root, ws, record, folder)
        return record


_PAGE_KEYS = ("serial", "page", "nonce", "scan_sha256", "scan_file", "draft", "rows", "confirmed_by", "confirmed_at")
_PROVENANCE_KEYS = ("source", "packet", "page", "nonce", "slot", "scan_sha256", "scan_file", "draft", "units",
                    "entered", "edited", "read", "flags", "acknowledged", "reviewed_by", "reviewed_at")


_EXCEL_PROVENANCE_KEYS = ("source", "workbook", "release", "code_sha256", "push", "row_sha256", "pushed_by",
                          "pushed_at")
_EXCEL_PUSH_KEYS = ("workbook", "release", "code_sha256", "push_id")
WORKBOOK_ID_RE = re.compile(r"WB-[A-Z2-7]{26}")
RELEASE_RE = re.compile(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})")
WORKBOOK_READINGS = ("20", "40", "60")


def keep_unpushed(saved: dict | None, item: dict) -> dict:


    if not saved:
        return {**item}
    readings = {key: value for key, value in saved.get("readings", {}).items()
                if key not in item["readings"] and key not in WORKBOOK_READINGS}
    if readings and item.get("readings_basis", saved.get("readings_basis")) != saved.get("readings_basis"):
        raise ValueError("preserved readings cannot change their time basis")
    if readings and saved.get("unit") != item.get("unit"):
        if saved.get("unit") not in ("C", "F") or item.get("unit") not in ("C", "F"):
            raise ValueError("preserved readings need valid temperature units")
        for key, value in readings.items():
            if not _finite(value):
                raise ValueError("preserved reading temperature must be finite and in -50..2000")
            value = value * 9 / 5 + 32 if item["unit"] == "F" else (value - 32) * 5 / 9
            if not _finite(value) or not -50 <= value <= 2000:
                raise ValueError("preserved reading temperature must be finite and in -50..2000")
            readings[key] = value
    readings.update(item["readings"])
    result = {**item, "readings": readings}
    for key in ("arc_time_s", "readings_basis", "interpass_held"):
        if key in saved and key not in item:
            result[key] = saved[key]
    return result


def _workbook_push(workbook, release, code_sha256, push_id) -> bool:
    return (all(isinstance(item, str) for item in (workbook, release, code_sha256, push_id))
            and bool(WORKBOOK_ID_RE.fullmatch(workbook)) and bool(RELEASE_RE.fullmatch(release))
            and bool(re.fullmatch(r"[0-9a-f]{64}", code_sha256)) and bool(re.fullmatch(r"[0-9a-f]{32}", push_id)))


def _provenance(value: dict, source: str = "ocr") -> dict:


    if source == "excel":
        if (not isinstance(value, dict) or set(value) != set(_EXCEL_PROVENANCE_KEYS) or value["source"] != "excel"
                or not _workbook_push(value["workbook"], value["release"], value["code_sha256"], value["push"])
                or not isinstance(value["row_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["row_sha256"])):
            raise ValueError("invalid layer row provenance")
        _text(value["pushed_by"], "pusher", 320)
        _text(value["pushed_at"], "push time", 64)
        return json.loads(_json(value))
    if source != "ocr" or not isinstance(value, dict) or set(value) != set(_PROVENANCE_KEYS) or value["source"] != "ocr":
        raise ValueError("invalid layer row provenance")
    if (not re.fullmatch(r"RL-[0-9]{6,9}", str(value["packet"])) or type(value["page"]) is not int
            or not 1 <= value["page"] <= 999 or type(value["slot"]) is not int or not 0 <= value["slot"] < 100
            or not re.fullmatch(r"[A-Z2-7]{5}", str(value["nonce"]))
            or not re.fullmatch(r"[0-9a-f]{64}", str(value["scan_sha256"]))
            or not re.fullmatch(r"[0-9a-f]{32}", str(value["draft"])) or value["units"] not in ("metric", "imperial")
            or not isinstance(value["entered"], dict) or not isinstance(value["read"], dict)
            or not isinstance(value["flags"], dict)):
        raise ValueError("invalid layer row provenance")
    for names in (value["edited"], value["acknowledged"], *value["flags"].values()):
        if (not isinstance(names, list) or len(names) > 20
                or not all(isinstance(item, str) and len(item) <= 40 for item in names)):
            raise ValueError("invalid layer row provenance")
    for mapping in (value["entered"], value["read"], value["flags"]):
        if len(mapping) > 20 or not all(isinstance(key, str) and len(key) <= 40 for key in mapping):
            raise ValueError("invalid layer row provenance")
    _basename(value["scan_file"])
    _text(value["reviewed_by"], "reviewer", 320)
    _text(value["reviewed_at"], "review time", 64)
    if len(_json(value)) > 4096:
        raise ValueError("invalid layer row provenance")
    return json.loads(_json(value))


def check_scanned_page(run_id: str, *, rows: list[tuple[dict, dict]], page: dict, note: str = "", now=None,
                       audit_actor) -> tuple[list[tuple[dict, dict]], str]:


    _run_id(run_id)
    if not isinstance(page, dict) or set(page) != set(_PAGE_KEYS):
        raise ValueError("invalid scanned page")
    if (not re.fullmatch(r"RL-[0-9]{6,9}", str(page["serial"])) or type(page["page"]) is not int
            or not isinstance(page["rows"], list)):
        raise ValueError("invalid scanned page")
    _basename(page["scan_file"])
    json.loads(_json(page))
    if audit_actor is not None:
        _text(audit_actor, "audit actor", 320)
    items = [(layer_item(row, now), _provenance(provenance)) for row, provenance in rows]
    return items, _text(note or "", "note", 2000)


def _from_page(row: dict, page: dict) -> bool:

    provenance = row.get("provenance") or {}
    return provenance.get("source") == "ocr" and (provenance.get("packet"), provenance.get("page")) == (
        page["serial"], page["page"])


def add_scanned_page(root: Path, ws: str, run_id: str, *, rows: list[tuple[dict, dict]], page: dict,
                     note: str = "", now=None, audit_actor) -> dict:


    items, note = check_scanned_page(run_id, rows=rows, page=page, note=note, now=now, audit_actor=audit_actor)
    moment = _now(now).isoformat()
    with _lock(ws, root):
        record, folder = _open(root, ws, run_id)
        pages = record.setdefault("packet_pages", [])
        earlier = [entry for entry in pages if (entry["serial"], entry["page"]) == (page["serial"], page["page"])]
        written = {(item["layer"], item["pass"]) for item, _ in items}
        dropped = {tuple(pair) for entry in earlier for pair in entry.get("rows") or []} - written
        replaced = [row for row in record["layer_log"]
                    if (row["layer"], row.get("pass")) in dropped and _from_page(row, page)]
        record["layer_log"] = [row for row in record["layer_log"] if not any(row is gone for gone in replaced)]
        for item, provenance in items:
            previous = _upsert_layer(record["layer_log"], item, provenance)
            if previous is not None:
                replaced.append(previous)
        record["packet_pages"] = [entry for entry in pages if entry not in earlier] + [json.loads(_json(page))]
        if note.strip():
            record["notes"].append({"at": moment, "text": note})
        _audit(record, audit_actor, "packet-page", now, {
            "packet": page["serial"], "page": page["page"], "scan_sha256": page["scan_sha256"],
            "rows": [[item["layer"], item["pass"]] for item, _ in items],
            "edited": sum(len(provenance["edited"]) for _, provenance in items),
            "replaced_page": earlier[-1]["confirmed_at"] if earlier else None, "replaced_rows": replaced})
        _save(root, ws, record, folder)
        return record


def _layer_key(run_id: str, item: dict) -> str:
    return f"{run_id}|{item['layer']}|{'' if item.get('pass') is None else item['pass']}"


def add_excel_push(root: Path, ws: str, run_id: str, *, layers: list[tuple[dict, dict]],
                   temperatures: list[tuple[dict, str]], push: dict, now=None, audit_actor) -> dict:


    _run_id(run_id)
    if (not isinstance(push, dict) or set(push) != set(_EXCEL_PUSH_KEYS)
            or not _workbook_push(push["workbook"], push["release"], push["code_sha256"], push["push_id"])):
        raise ValueError("invalid workbook push")
    _text(audit_actor, "audit actor", 320)
    items = [(layer_item(row, now), _provenance(provenance, "excel")) for row, provenance in layers]
    if len({_layer_key(run_id, item) for item, _ in items}) != len(items):
        raise ValueError("a push names the same layer and pass twice")
    observations = []
    for fields, row_sha256 in temperatures:
        if not isinstance(fields, dict) or set(fields) != {"value", "unit", "stage", "note", "cycle"}:
            raise ValueError("invalid temperature observation")
        if not isinstance(row_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", row_sha256):
            raise ValueError("invalid temperature row hash")
        observations.append((temperature_item(**fields, now=now), row_sha256))
    if not items and not observations:
        raise ValueError("a push needs at least one row")
    with _lock(ws, root):
        record, folder = _open(root, ws, run_id)

        saved = {(row["layer"], row.get("pass")): row for row in record["layer_log"]}
        changed, unchanged = [], []
        for item, provenance in items:
            previous = saved.get((item["layer"], item["pass"]))
            item = keep_unpushed(previous, item)
            if previous is not None and same_layer_values(previous, item):
                unchanged.append(_layer_key(run_id, item))
            else:
                changed.append((item, provenance))
        if not changed and not observations:
            return record
        replaced = []
        for item, provenance in changed:
            previous = _upsert_layer(record["layer_log"], item, provenance)
            if previous is not None:
                replaced.append(previous)
        first = len(record["temperatures"])
        record["temperatures"].extend(item for item, _ in observations)
        rows = [{"dataset": "layers", "key": _layer_key(run_id, item), "row_sha256": provenance["row_sha256"]}
                for item, provenance in changed]
        rows += [{"dataset": "temperatures", "key": f"{run_id}|{first + index}", "row_sha256": row_sha256}
                 for index, (_, row_sha256) in enumerate(observations)]
        _audit(record, audit_actor, "excel-push", now, {**push, "rows": rows, "unchanged": unchanged,
                                                         "replaced_rows": replaced})
        _save(root, ws, record, folder)
        return record


def same_layer_values(saved: dict, item: dict) -> bool:

    if (saved.get("layer"), saved.get("pass")) != (item["layer"], item["pass"]):
        return False
    return all(saved.get(key) == value for key, value in item.items() if key != "at")


_PACKET_KEYS = ("serial", "nonce", "reserved", "form", "rev", "layout", "units", "pages", "pdf_sha256",
                "bound_at", "bound_by")


def add_packet(root: Path, ws: str, run_id: str, entry: dict, *, now=None, audit_actor=None) -> dict:


    _run_id(run_id)
    if not isinstance(entry, dict) or set(entry) != set(_PACKET_KEYS):
        raise ValueError("invalid run-log packet entry")
    if (not isinstance(entry["serial"], str) or not re.fullmatch(r"RL-[0-9]{6,9}", entry["serial"])
            or not isinstance(entry["nonce"], str) or not re.fullmatch(r"[A-Z2-7]{5}", entry["nonce"])
            or not (entry["reserved"] is None or isinstance(entry["reserved"], str)
                    and re.fullmatch(r"RN-[0-9]{6,9}", entry["reserved"]))
            or entry["units"] not in ("metric", "imperial")
            or type(entry["pages"]) is not int or not 1 <= entry["pages"] <= 999
            or type(entry["layout"]) is not int
            or not isinstance(entry["pdf_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", entry["pdf_sha256"])):
        raise ValueError("invalid run-log packet entry")
    entry = {key: entry[key] if key in ("reserved", "layout", "pages") else _text(entry[key], key, 320)
             for key in _PACKET_KEYS}
    with _lock(ws, root):
        record, folder = _open(root, ws, run_id)
        packets = record.setdefault("packets", [])
        if any(item.get("serial") == entry["serial"] for item in packets):
            return record
        packets.append(entry)
        _audit(record, audit_actor, "packet", now)
        _save(root, ws, record, folder)
        return record


def add_note(root: Path, ws: str, *, text, now=None, audit_actor=None, run=None) -> dict:
    text = _text(text, "note", 2000)
    with _lock(ws, root):
        record, folder = _open(root, ws, run)
        record["notes"].append({"at": _now(now).isoformat(), "text": text})
        _audit(record, audit_actor, "note", now)
        _save(root, ws, record, folder)
        return record


def add_stage2_lock_event(root: Path, ws: str, *, run: str, actor: str, action: str, detail: dict,
                          now=None) -> dict:


    if action not in ("stage2-takeover", "stage2-resume", "stage2-release", "stage2-force-free",
                      "stage2-force-clear"):
        raise ValueError("unknown Stage 2 lock event")
    clean = json.loads(_json(_clean(detail)))
    with _lock(ws, root):
        record, folder = _open(root, ws, run)
        _audit(record, actor, action, now, clean)
        _save(root, ws, record, folder)
        return record


def _csv(fields, rows) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def cycle_t_basis(cycle: dict, *values) -> str | None:


    if all(value is None for value in values):
        return None
    return "stage2-hold" if isinstance(cycle.get("stage2"), dict) else "read-temp"


def _cycles_csv(record: dict, folder: Path, changes: dict[str, bytes] | None = None) -> bytes:
    rows = []
    files = {item["name"] for item in record["files"]}
    for cycle in record.get("cycles", []):
        info = {**(cycle.get("summary") or {}), **cycle}
        row = {key: info.get(key) for key in _CYCLE_FIELDS}
        first, last = cycle.get("layers", (None, None))
        row.update(first=first, last=last, n=last - first + 1 if first is not None and last is not None else None)
        error_range = info.get("error_range_mm") or (None, None)
        row.update(min_error_mm=error_range[0], max_error_mm=error_range[1])
        for label, stage in (("t_before", "before-interpass"), ("t_after", "after-interpass")):
            temperature = cycle.get(label)
            if not temperature or temperature.get("voided"):
                temperature = next((reading for reading in reversed(record["temperatures"])
                                    if not reading.get("voided")
                                    and reading.get("cycle") == cycle["cycle"] and reading["stage"] == stage), {})

            for key in ("value", "unit", "at"):
                row[f"{label}_{key}"] = temperature.get(key)
        sidecar_name = str(Path(cycle.get("file", "")).with_suffix(".json")) if cycle.get("file") else ""
        sidecar = {}
        if sidecar_name in files:
            sidecar = (json.loads(changes[sidecar_name]) if changes and sidecar_name in changes
                       else _read(folder / sidecar_name))
        params = sidecar.get("params") or {}
        settings = {"bead_height_mm": params.get("lh"), "bead_width_mm": params.get("bead"),
                    "travel_mm_min": params.get("travel"),
                    "wire_feed_m_min": (sidecar.get("summary") or {}).get("wfs_m_min"),
                    "weld_ctwd_mm": (sidecar.get("summary") or {}).get("weld_ctwd_mm")}
        settings.update(cycle.get("build_settings") or {})
        row.update({key: settings.get(key) for key in ("bead_height_mm", "bead_width_mm", "travel_mm_min",
                                                        "wire_feed_m_min", "weld_ctwd_mm")})
        from . import stage2_evidence
        row.update(stage2_evidence.csv_row(cycle))
        row["t_basis"] = cycle_t_basis(cycle, row.get("t_before_value"), row.get("t_after_value"))
        rows.append(row)
    return _csv(_CYCLE_FIELDS, rows)


def _layer_log_csv(record: dict) -> bytes:
    log = layer_log(record)
    seconds = sorted({key for row in log for key in row["readings"]}, key=float)
    fields = ["layer", "pass", "pass_base", "unit", "pre_weld", "pre_weld_value_c", "park_travel_s_est",
              "height_mm", "height_source", "width_mm", "note", "at"]
    fields.extend(("current_a", "voltage_v"))
    if any("arc_time_s" in row for row in log):
        fields.append("arc_time_s")
    if any("readings_basis" in row for row in log):
        fields.append("readings_basis")
    if any("interpass_held" in row for row in log):
        fields.append("interpass_held")
    fixed_fields = len(fields)
    fields.extend(field for key in seconds for field in (f"reading_{key}_s", f"reading_{key}_s_value_c"))
    rows = []
    for item in log:
        row = {key: item.get(key) for key in fields[:fixed_fields]}
        if "interpass_held" in item:
            row["interpass_held"] = "true" if item["interpass_held"] else "false"
        value = item["pre_weld"]
        row["pre_weld_value_c"] = ((value - 32) * 5 / 9 if item["unit"] == "F" else value) if value is not None else None
        for key, value in item["readings"].items():
            row[f"reading_{key}_s"] = value
            row[f"reading_{key}_s_value_c"] = (value - 32) * 5 / 9 if item["unit"] == "F" else value
        rows.append(row)
    return _csv(fields, rows)


def _readme(record: dict, folder: Path, changes: dict[str, bytes] | None = None) -> bytes:
    lines = [f"Run {record['run']}", f"Operator: {record['operator']}",
             f"Started: {record['started_at']}", f"Finished: {record['finished_at']}",
             f"Part: {record['part']}", f"Outcome: {record['outcome']}",
             f"Data class: {record['data_class']}", "", "Settings of the last weld export:"]
    weld = next((item for item in reversed(record["files"])
                 if item["kind"] in ("WELD-JOB", "CYCLE-JOB") and item["name"].endswith(".json")), None)
    if weld:
        settings = (json.loads(changes[weld["name"]]) if changes and weld["name"] in changes
                    else _read(folder / weld["name"]))
        ctwd = (settings.get("summary") or {}).get("weld_ctwd_mm")
        if isinstance(ctwd, (int, float)):
            lines.append(f"Weld CTWD: {ctwd:g} mm ({ctwd / 25.4:.3f} in)")
        lines.extend((json.dumps(settings["params"], indent=2, ensure_ascii=False),
                      json.dumps(settings["query"], indent=2, ensure_ascii=False)))
    else:
        lines.append("No weld job was exported.")
    lines.extend(("", "Files in arrival order:"))
    lines.extend(f"{item['name']} ({item['kind']}, {item['bytes']} bytes)" for item in record["files"])
    lines.extend(("", "Temperatures:"))
    lines.extend(f"{item['at']}: {item['value']} {item['unit']} ({item['value_c']:.2f} C), "
                 f"{item['stage']}; {item['note']}" for item in record["temperatures"])
    lines.extend(("", "Arc monitor:"))
    lines.extend(record["arc_monitor"]["files"])
    cell_runs = record["arc_monitor"].get("cell_runs") or []
    lines.extend(f"Cell run {item['run_key']} ({item['job']}, {item['started_at']}): arc on {item['arc_on_s']:g} s, "
                 f"{item['arc_samples']} arc samples" for item in cell_runs)
    waiver = record["arc_monitor"]["waiver"]
    if waiver:
        lines.append(f"Waiver by {waiver['by']} at {waiver['at']}: {waiver['reason']}")
    elif not record["arc_monitor"]["files"] and not cell_runs:
        lines.append("Not run; no arc was struck.")
    if record.get("packets"):
        lines.extend(("", "Paper run-log packets:"))
        lines.extend(f"{item['serial']} ({item['form']} rev {item['rev']}, {item['pages']} pages, {item['units']}"
                     + (f", spare {item['reserved']}" if item["reserved"] else "")
                     + f"), bound {item['bound_at']} by {item['bound_by']}" for item in record["packets"])
    if record["measurements"]:
        lines.extend(("", "Measurements (mm): " + json.dumps(record["measurements"])))
    if record["notes"]:
        lines.extend(("", "Notes:"))
        lines.extend(f"{item['at']}: {item['text']}" for item in record["notes"])
    return ("\n".join(lines) + "\n").encode("utf-8")


def _cell_arc(value) -> list[dict]:

    if not isinstance(value, list) or len(value) > 1000:
        raise ValueError("invalid cell arc data")
    result = []
    for item in value:
        if (not isinstance(item, dict) or set(item) != {"run_key", "job", "started_at", "arc_on_s", "arc_samples"}
                or not isinstance(item["run_key"], str) or not re.fullmatch(r"[0-9a-f]{32}", item["run_key"])
                or not _finite(item["arc_on_s"]) or type(item["arc_samples"]) is not int or item["arc_samples"] < 1):
            raise ValueError("invalid cell arc data")
        result.append({"run_key": item["run_key"], "job": _text(item["job"], "cell job", 64),
                       "started_at": _text(item["started_at"] or "", "cell run start", 64),
                       "arc_on_s": float(item["arc_on_s"]), "arc_samples": item["arc_samples"]})
    return result


def finish(root: Path, ws: str, *, outcome, data_class="preliminary", measurements=None,
           notes="", waiver=None, by="", now=None, audit_actor=None, cell_arc=None,
           run=None, derived=None, derived_basis=None) -> dict:


    if outcome not in ("completed", "stopped", "not-run"):
        raise ValueError("invalid run outcome")
    cell_arc = _cell_arc(cell_arc) if cell_arc else []
    if data_class not in ("preliminary", "controlled"):
        raise ValueError("invalid data class")
    by = _text(by, "operator", 320)
    notes = _text(notes, "finish notes", 2000)
    if measurements is not None:
        if not isinstance(measurements, dict) or set(measurements) - {"height_mm", "width_mm"}:
            raise ValueError("invalid measurements")
        measurements = {key: measurements.get(key) for key in ("height_mm", "width_mm")}
        for value in measurements.values():
            if value is not None and (not _finite(value) or value < 0):
                raise ValueError("measurements must be finite nonnegative millimetres")
    if waiver is not None and waiver is not False and waiver is not True and not isinstance(waiver, dict):
        raise ValueError("invalid arc monitor waiver")
    moment = _now(now).isoformat()
    waiver_record = None
    if waiver is True or isinstance(waiver, dict):
        reason = waiver.get("reason") if isinstance(waiver, dict) else ""
        waiver_record = {"by": by, "at": moment,
                         "reason": _text(reason or "Arc monitor export not set up yet", "waiver reason", 2000)}
    with _lock(ws, root):
        record, folder = _open(root, ws, run)
        if outcome != "not-run" and not record["arc_monitor"]["files"] and waiver_record is None and not cell_arc:
            raise ValueError("Finish run requires an arc monitor export or a recorded waiver "
                             "(or a linked cell run with arc data).")
        record.update(status="finished", outcome=outcome, data_class=data_class,
                      measurements=measurements, finished_at=moment)
        record["arc_monitor"]["waiver"] = waiver_record
        if cell_arc:
            record["arc_monitor"]["cell_runs"] = cell_arc
        if notes:
            record["notes"].append({"at": moment, "text": notes})
        _audit(record, audit_actor, "finish", now)
        run_id = record["run"]


        for stale in folder.glob(".pending-*"):
            if stale.is_file() and not stale.is_symlink():
                stale.unlink()
        original_metadata = safe_read(folder / f"{run_id}_run.json", MAX_FILE_BYTES)
        changes = {f"{run_id}_run.json": _json(record),
                   f"{run_id}_files.csv": _csv(("name", "kind", "sha256", "bytes", "added_at", "source"), record["files"]),
                   f"{run_id}_temperatures.csv": _csv(("at", "value", "unit", "value_c", "stage", "note", "cycle"), record["temperatures"]),
                   f"{run_id}_layer_log.csv": _layer_log_csv(record),
                   f"{run_id}_cycles.csv": _cycles_csv(record, folder),
                   f"{run_id}_README.txt": _readme(record, folder)}
        extra = _derived_changes(run_id, derived) if derived else {}
        if extra and derived_basis is not None and hashlib.sha256(original_metadata).hexdigest() != derived_basis:
            print(f"[waam] {', '.join(sorted(extra))} not sealed at Finish of {run_id}: the run changed after it "
                  "was built", file=sys.stderr, flush=True)
            extra = {}
        if extra:
            try:
                _capacity(_base(root, ws), folder, {**changes, **extra})
            except ValueError:
                extra = {}


        for suffix in DERIVED_FILES:
            stale = folder / f"{run_id}_{suffix}"
            if stale.name not in extra and stale.exists():
                stale.unlink()
        changes.update(extra)
        names = {path.name for path in folder.iterdir()} | set(changes)
        manifest_files = []
        for filename in sorted(names):
            if not valid_file_name(run_id, filename):
                raise ValueError("invalid file in run")
            body = changes[filename] if filename in changes else safe_read(folder / filename, MAX_FILE_BYTES)
            manifest_files.append({"name": filename, "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)})
        changes[f"{run_id}_SEALED.json"] = _json({"run": run_id, "sealed_at": moment, "files": manifest_files})
        _capacity(_base(root, ws), folder, changes)
        written = []
        try:
            for filename, body in changes.items():
                _atomic(folder / filename, body)
                written.append(filename)
        except (OSError, ValueError):
            if not (folder / f"{run_id}_SEALED.json").exists():
                for filename in written:
                    if filename != f"{run_id}_run.json":
                        (folder / filename).unlink(missing_ok=True)
                if f"{run_id}_run.json" in written:
                    _atomic(folder / f"{run_id}_run.json", original_metadata)
            raise
        active_path = _base(root, ws) / "active.json"
        if active_path.exists() and _read(active_path).get("run") == run_id:
            active_path.unlink()
        pin_path = _pin_path(root, ws)
        if pin_path.exists() and _read(pin_path).get("run") == run_id:
            pin_path.unlink()
        return record


def summary(root: Path, ws: str, *, job=None, run=None, skip=frozenset(), only=None) -> dict:

    from . import run_trash
    key = job_key(job) if job is not None else None
    if run is not None:
        _run_id(run)
    with _lock(ws, root):
        skipped = _skip_ids(skip)
        base = _base(root, ws)
        recent = []
        if base.exists():
            for candidate in base.iterdir():
                if not RUN_RE.fullmatch(candidate.name):
                    continue
                if run_trash.hidden(root, ws, candidate.name):
                    continue
                folder = _folder(root, ws, candidate.name)
                if not (folder / f"{candidate.name}_SEALED.json").exists():
                    continue
                if only is not None and candidate.name not in only:
                    continue
                record = _read(folder / f"{candidate.name}_run.json")
                record.setdefault("layer_log", [])
                layer_log(record)
                ack_file = base / ".acks" / f"{candidate.name}.json"
                record["ack"] = _read(ack_file) if ack_file.exists() else None
                recent.append(record)
        recent.sort(key=lambda record: dt.datetime.fromisoformat(record["finished_at"]), reverse=True)
        if run is not None and only is not None:

            current = None
            if run in only:
                try:
                    candidate = _record(root, ws, run)
                except FileNotFoundError:
                    candidate = None
                if candidate is not None and candidate.get("status") == "open" and not _sealed(root, ws, candidate):
                    current = candidate
        elif run is not None:
            try:
                current, _ = _open(root, ws, run)
            except ValueError as exc:
                if str(exc) != FINISHED:
                    raise
                current = None
        elif key is not None:
            current = _filing_target(root, ws, key, skip=skipped)
        elif only is not None:
            current = None
            for run_id in sorted(only):
                try:
                    candidate = _record(root, ws, run_id)
                except FileNotFoundError:
                    continue
                if candidate.get("status") == "open" and not _sealed(root, ws, candidate):
                    current = candidate
        else:
            selected = _pinned_record(root, ws)
            current = selected[0] if selected is not None else _active(root, ws)
            if current is not None and _sealed(root, ws, current):
                current = None
        shown = pinned(root, ws)
        if only is not None and shown is not None and shown["run"] not in only:
            shown = None
        return {"active": current, "recent": recent[:10], "pinned": shown, "job": key}


def sealed_runs(root: Path) -> list[dict]:
    from . import run_trash
    root = Path(root).absolute()
    _no_links(root)
    result = []
    if not root.exists():
        return result
    for workspace in sorted(root.iterdir()):
        if not WORKSPACE_RE.fullmatch(workspace.name):
            continue
        with _lock(workspace.name):
            base = _base(root, workspace.name)
            if not base.exists():
                continue
            for candidate in sorted(base.iterdir()):
                if not RUN_RE.fullmatch(candidate.name):
                    continue
                if run_trash.erased(root, workspace.name, candidate.name):
                    continue
                folder = _folder(root, workspace.name, candidate.name)
                seal = folder / f"{candidate.name}_SEALED.json"
                if seal.exists():
                    manifest = _read(seal)
                    if manifest.get("run") != candidate.name:
                        raise ValueError("invalid sealed run manifest")
                    result.append({"workspace": workspace.name, "run": candidate.name,
                                   "sealed_at": manifest["sealed_at"], "files": manifest["files"]})
    return result


def ack(root: Path, ws: str, run_id: str, *, to, now=None) -> dict:
    _workspace(ws)
    _run_id(run_id)
    to = _text(to, "copy destination label", 200)
    with _lock(ws, root):
        folder = _folder(root, ws, run_id)
        if not (folder / f"{run_id}_SEALED.json").exists():
            raise ValueError("only sealed runs can be acknowledged")
        record = {"run": run_id, "to": to, "at": _now(now).isoformat()}
        base = _base(root, ws)
        target = base / ".acks" / f"{run_id}.json"
        _no_links(target)
        if target.exists():
            existing = _read(target)
            if existing.get("run") == run_id and existing.get("to") == to:
                return existing
        body = _json(record)
        size, _ = _usage(base)
        if size + len(body) - (target.stat().st_size if target.exists() else 0) > MAX_WORKSPACE_BYTES:
            raise ValueError("workspace runs storage limit: 4 GB")
        _atomic(target, body)
        return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Named, bounded run records and immutable manifests for the host copy.')
    commands = parser.add_subparsers(dest="command", required=True)
    default = Path(__file__).resolve().parents[2] / "saves"
    manifest_parser = commands.add_parser("manifest")
    manifest_parser.add_argument("--saves", type=Path, default=default)
    ack_parser = commands.add_parser("ack")
    ack_parser.add_argument("workspace")
    ack_parser.add_argument("run")
    ack_parser.add_argument("--to", required=True)
    ack_parser.add_argument("--saves", type=Path, default=default)
    args = parser.parse_args(argv)
    try:
        if args.command == "manifest":
            records = [record for record in sealed_runs(args.saves)
                       if _read(_folder(args.saves, record["workspace"], record["run"]) /
                                f"{record['run']}_run.json")["outcome"] != "not-run"]
            print(json.dumps(records, allow_nan=False))
        else:
            ack(args.saves, args.workspace, args.run, to=args.to)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
