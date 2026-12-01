from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading

from . import condition_files
from .job_archive import safe_read

DIRNAME = "_controller-cnd"
FILES = {kind: spec.file for kind, spec in condition_files.KINDS.items()}
ID_RE = re.compile(r"(\d{8}T\d{6}Z)(?:-([2-9]|[1-9][0-9]{1,2}))?")
MAX_SNAPSHOTS = 200
MAX_NOTE = 200
_META = "snapshot.json"
_LOCK = threading.Lock()
_CACHE: dict[str, condition_files.Table] = {}
_CACHE_LIMIT = 6


def _no_links(path: Path) -> None:
    for component in (path, *path.parents):
        if component.is_symlink() or (hasattr(component, "is_junction") and component.is_junction()):
            raise ValueError("controller file path contains a link")


def _base(root) -> Path:
    base = Path(root).absolute() / DIRNAME
    _no_links(base)
    return base


def _order(snapshot_id: str) -> tuple[str, int]:
    match = ID_RE.fullmatch(snapshot_id)
    return match.group(1), int(match.group(2) or 1)


class SnapshotDamaged(OSError):
    pass


def _read_meta(folder: Path) -> dict:
    try:
        meta = json.loads(safe_read(folder / _META, 65536))
    except (OSError, ValueError):
        meta = None
    files = meta.get("files") if isinstance(meta, dict) else None
    if (not isinstance(files, dict) or meta.get("id") != folder.name or set(files) != set(FILES)
            or not all(isinstance(f, dict) and isinstance(f.get("sha256"), str) and type(f.get("bytes")) is int
                       for f in files.values())):
        raise SnapshotDamaged(f"controller file snapshot {folder.name} has damaged metadata")
    return meta


def snapshots(root) -> list[dict]:


    base = _base(root)
    if not base.is_dir():
        return []
    folders = [p for p in base.iterdir() if ID_RE.fullmatch(p.name) and p.is_dir() and not p.is_symlink()]
    return [_read_meta(p) for p in sorted(folders, key=lambda p: _order(p.name), reverse=True)]


def latest(root) -> dict | None:
    found = snapshots(root)
    return found[0] if found else None


def _snapshot(root, snapshot_id: str | None) -> dict:
    if snapshot_id is None:
        meta = latest(root)
        if meta is None:
            raise FileNotFoundError("No controller files have been uploaded yet.")
        return meta
    if not isinstance(snapshot_id, str) or not ID_RE.fullmatch(snapshot_id):
        raise ValueError("Unknown snapshot id.")
    folder = _base(root) / snapshot_id
    if not folder.is_dir():
        raise FileNotFoundError("No such controller file snapshot.")
    return _read_meta(folder)


def raw(root, snapshot_id: str | None, kind: str) -> tuple[dict, bytes]:

    if kind not in FILES:
        raise ValueError(f"kind must be one of {', '.join(FILES)}")
    meta = _snapshot(root, snapshot_id)
    record = meta["files"][kind]
    try:
        body = safe_read(_base(root) / meta["id"] / FILES[kind], condition_files.MAX_BYTES)
    except (OSError, ValueError):
        body = None
    digest = hashlib.sha256(body).hexdigest() if body is not None else None
    if digest is None or digest != record.get("sha256") or len(body) != record.get("bytes"):
        raise SnapshotDamaged(f"{FILES[kind]} in snapshot {meta['id']} failed its integrity check")
    return meta, body


def load(root, snapshot_id: str | None, kind: str) -> tuple[dict, condition_files.Table]:

    meta, body = raw(root, snapshot_id, kind)
    digest = hashlib.sha256(body).hexdigest()
    with _LOCK:
        table = _CACHE.get(digest)
    if table is None:
        table = condition_files.parse(body, kind)
        with _LOCK:
            if len(_CACHE) >= _CACHE_LIMIT:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[digest] = table
    return meta, table


USB_SOURCE = {"kind": "usb"}
_SOURCE_TEXT = {"host": 255, "fetched_at": 64, "agent_version": 64}


def _clean_source(source) -> dict:

    if source is None:
        return dict(USB_SOURCE)
    if not isinstance(source, dict) or source.get("kind") not in ("usb", "cell"):
        raise ValueError("A snapshot source is usb or cell.")
    if source["kind"] == "usb":
        if set(source) != {"kind"}:
            raise ValueError("A USB snapshot records nothing else about its source.")
        return dict(USB_SOURCE)
    if set(source) != {"kind", "fetch_id", *_SOURCE_TEXT}:
        raise ValueError("A cell snapshot records the fetch, controller host, time and agent version.")
    if not isinstance(source["fetch_id"], str) or not re.fullmatch(r"[0-9a-f]{32}", source["fetch_id"]):
        raise ValueError("Invalid fetch id.")
    for key, limit in _SOURCE_TEXT.items():
        value = source[key]
        if value is not None and (not isinstance(value, str) or len(value) > limit or not value.isprintable()):
            raise ValueError(f"Invalid snapshot source {key}.")
    return {key: source[key] for key in ("kind", "fetch_id", *_SOURCE_TEXT)}


def source_of(meta: dict) -> dict:

    source = meta.get("source")
    return dict(source) if isinstance(source, dict) and source.get("kind") in ("usb", "cell") else dict(USB_SOURCE)


def public(meta: dict) -> dict:
    keys = ("id", "created_at", "uploaded_by", "note", "files")
    return {**{key: meta.get(key) for key in keys}, "source": source_of(meta)}


def store(root, files: dict, *, uploaded_by: str, note: str = "", now=None, source=None) -> dict:


    source = _clean_source(source)
    if not isinstance(files, dict) or set(files) != set(FILES):
        raise ValueError("Upload ARCSRT.CND, ARCEND.CND and WEAV.CND together.")
    if not isinstance(uploaded_by, str) or not uploaded_by:
        raise ValueError("A snapshot records who uploaded it.")
    if not isinstance(note, str) or len(note) > MAX_NOTE or not note.isprintable():
        raise ValueError(f"The note is at most {MAX_NOTE} printable characters.")
    records = {}
    for kind, body in files.items():
        if not isinstance(body, bytes):
            raise ValueError(f"{FILES[kind]} must be the file's bytes.")
        table = condition_files.parse(body, kind)
        records[kind] = {"name": FILES[kind], "sha256": hashlib.sha256(body).hexdigest(),
                         "bytes": len(body), "entries": len(table.entries)}
    moment = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    with _LOCK:
        base = _base(root)
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        existing = snapshots(root)
        if existing and all(existing[0]["files"][k]["sha256"] == records[k]["sha256"] for k in FILES):
            return {"snapshot": public(existing[0]), "duplicate": True}
        if len(existing) >= MAX_SNAPSHOTS:
            raise ValueError(f"The controller file store holds {MAX_SNAPSHOTS} snapshots; "
                             "ask an administrator to archive old ones.")
        stamp = moment.strftime("%Y%m%dT%H%M%SZ")
        taken = {meta["id"] for meta in existing}
        snapshot_id = next(candidate for candidate in
                           (stamp, *(f"{stamp}-{n}" for n in range(2, 1000))) if candidate not in taken)
        meta = {"format": 1, "id": snapshot_id, "created_at": moment.isoformat(), "uploaded_by": uploaded_by,
                "note": note, "files": records, "source": source}
        writes = [*((FILES[k], files[k]) for k in FILES), (_META, json.dumps(meta, indent=2).encode("utf-8"))]
        pending = Path(tempfile.mkdtemp(prefix=".pending-", dir=base))
        try:
            for name, data in writes:
                with (pending / name).open("xb") as out:
                    os.chmod(out.name, 0o600)
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
            pending.rename(base / snapshot_id)
        finally:
            if pending.exists():
                shutil.rmtree(pending)
    return {"snapshot": public(meta), "duplicate": False}


def entry_view(root, snapshot_id: str | None, kind: str, number) -> dict:

    if isinstance(number, str):
        if not re.fullmatch(r"[1-9][0-9]{0,3}", number):
            raise ValueError("Enter the file number as a whole number.")
        number = int(number)
    meta, table = load(root, snapshot_id, kind)
    return {"snapshot": public(meta), "entry": condition_files.describe(table, number)}


def _numbers(values, limit: int, what: str) -> list[int]:
    out = set()
    for value in values:
        if type(value) is not int or not 1 <= value <= limit:
            raise ValueError(f"{what} must be whole numbers from 1 to {limit}")
        out.add(value)
    return sorted(out)


def condition_record(root, asf_numbers, wev_numbers=(), *, aef_numbers=None) -> dict | None:


    meta = latest(root)
    if meta is None:
        return None
    wanted = {"asf": asf_numbers, "aef": asf_numbers if aef_numbers is None else aef_numbers,
              "wev": wev_numbers}
    record = {"snapshot": meta["id"], "created_at": meta.get("created_at"), "uploaded_by": meta.get("uploaded_by"),
              "files": {k: {key: meta["files"][k].get(key) for key in ("name", "sha256", "bytes")} for k in FILES}}
    for kind, values in wanted.items():
        spec = condition_files.KINDS[kind]
        numbers = _numbers(values, spec.count, f"{kind.upper()} numbers")
        if not numbers:
            record[kind] = {}
            continue
        _, table = load(root, meta["id"], kind)
        record[kind] = {str(n): {"process": condition_files.process_slot(table, table.entry(n)),
                                 "lines": list(table.entry(n).lines)} for n in numbers}
    return record


_CALLS = {"asf": re.compile(r"\bARCON ASF#\(([0-9]{1,4})\)"), "aef": re.compile(r"\bARCOF AEF#\(([0-9]{1,4})\)"),
          "wev": re.compile(r"\bWVON WEV#\(([0-9]{1,3})\)")}


def called_numbers(job: bytes) -> dict[str, list[int]]:

    text = "\n".join(line for line in job.decode("latin-1").splitlines() if not line.lstrip().startswith("'"))
    return {kind: [int(n) for n in pattern.findall(text)] for kind, pattern in _CALLS.items()}


def job_record(root, job: bytes) -> dict | None:


    calls = called_numbers(job)
    try:
        from . import cell_cnd
        record = condition_record(root, calls["asf"], calls["wev"], aef_numbers=calls["aef"])
        pending = cell_cnd.unverified_send(root)
        if pending is not None:
            record = {**(record or {}), "unverified": f"controller files unverified since {pending}",
                      "send": pending}
        return record
    except (OSError, ValueError) as exc:
        return {"error": f"Controller file snapshot could not be read: {exc}"[:300]}
