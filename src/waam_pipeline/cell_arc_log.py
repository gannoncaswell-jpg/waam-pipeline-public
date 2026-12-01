from __future__ import annotations

import base64
import binascii
from bisect import bisect_right
from contextlib import ExitStack, contextmanager
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
import uuid
import zlib

from . import cell_link, run_log_store, runs, var_fresh


ARCHIVE_ENV = "WAAM_ARC_ARCHIVE_DIR"
MAX_BODY = 64 * 1024 * 1024
MAX_RUN_FILES = 400
MAX_RUN_BYTES = 2 * 1024 * 1024 * 1024
MAX_EVENTS_CHUNK = 16 * 1024 * 1024
MAX_EVENTS_DAY = 256 * 1024 * 1024
MAX_HSES_VARS_BYTES = 256 * 1024

REGISTER_CHANNELS = (
    "cmd_amps",
    "cmd_volts",
    "cmd_wfs",
    "cmd_job",
    "fb_amps",
    "fb_volts",
    "fb_wfs",
    "fb_motor_amps",
    "robot_speed",
    "robot_speed_type",
    "torch_ang1",
    "torch_ang2",
    "travel_ang1",
    "travel_ang2",
    "down_ang1",
    "down_ang2",
    "err_code",
)
LEGACY_CSV_COLUMNS = (
    "t_s",
    "job",
    "line",
    "running",
    "servo",
    "alarm",
) + REGISTER_CHANNELS + ("arc_on",)
POSITION_COLUMNS = ("r1_s", "r1_l", "r1_u", "r1_r", "r1_b", "r1_t", "s1")
CSV_COLUMNS = LEGACY_CSV_COLUMNS + POSITION_COLUMNS
_ARC_ON_INDEX = LEGACY_CSV_COLUMNS.index("arc_on")
UTILITY_JOBS = frozenset({"CLEAN_R1"})
_JOB_SEEN_BACKFILL = """UPDATE runs SET job_seen = coalesce((
    SELECT samples.job FROM samples
    WHERE samples.run_id = runs.id
    GROUP BY samples.job
    ORDER BY upper(samples.job) IN ({placeholders}), count(*) DESC, min(samples.seq)
    LIMIT 1
), runs.job)"""

_CAPS = {
    "csv": 64 * 1024 * 1024,
    "summary": 1024 * 1024,
    "start": 64 * 1024,
    "manifest": 1024 * 1024,
    "snapshot": 256 * 1024,
}
_RUN_KEY_RE = re.compile(r"[0-9a-f]{32}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*")
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ARCON_RE = re.compile(r"^ARCON(?:\s+ASF#\((\d+)\))?(?:\s|$)")
_ARCOF_RE = re.compile(r"^ARCOF(?:\s+AEF#\((\d+)\))?(?:\s|$)")
_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)
}
_FILE_KEYS = frozenset({"run_key", "name", "kind", "phase", "path", "sha256", "size", "gzip_b64"})
_LISTED_FILE_KEYS = frozenset({"name", "kind", "phase", "path", "sha256", "size"})
_LOCK = threading.RLock()

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    run_key TEXT COLLATE BINARY NOT NULL UNIQUE,
    job TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    end_reason TEXT,
    samples INTEGER NOT NULL,
    arc_on_s REAL NOT NULL,
    summary TEXT NOT NULL,
    scales TEXT,
    scaling_confirmed INTEGER,
    uploaded_at TEXT NOT NULL,
    runlog_run_id TEXT,
    link_source TEXT CHECK (link_source IN ('auto', 'manual')),
    main_job TEXT,
    job_seen TEXT
);
CREATE TABLE IF NOT EXISTS samples (
    run_id INTEGER NOT NULL REFERENCES runs ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    t_s REAL NOT NULL,
    at TEXT NOT NULL,
    job TEXT NOT NULL,
    line INTEGER,
    running INTEGER NOT NULL,
    servo INTEGER NOT NULL,
    alarm INTEGER NOT NULL,
    arc_on INTEGER NOT NULL,
    cmd_amps INTEGER NOT NULL,
    cmd_volts INTEGER NOT NULL,
    cmd_wfs INTEGER NOT NULL,
    cmd_job INTEGER NOT NULL,
    fb_amps INTEGER NOT NULL,
    fb_volts INTEGER NOT NULL,
    fb_wfs INTEGER NOT NULL,
    fb_motor_amps INTEGER NOT NULL,
    robot_speed INTEGER NOT NULL,
    robot_speed_type INTEGER NOT NULL,
    torch_ang1 INTEGER NOT NULL,
    torch_ang2 INTEGER NOT NULL,
    travel_ang1 INTEGER NOT NULL,
    travel_ang2 INTEGER NOT NULL,
    down_ang1 INTEGER NOT NULL,
    down_ang2 INTEGER NOT NULL,
    err_code INTEGER NOT NULL,
    r1_s INTEGER,
    r1_l INTEGER,
    r1_u INTEGER,
    r1_r INTEGER,
    r1_b INTEGER,
    r1_t INTEGER,
    s1 INTEGER,
    PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS files (
    sha256 TEXT COLLATE BINARY PRIMARY KEY,
    size INTEGER NOT NULL,
    content BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS run_files (
    run_id INTEGER NOT NULL REFERENCES runs ON DELETE CASCADE,
    phase TEXT NOT NULL CHECK (phase IN ('start', 'end', 'run')),
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    sha256 TEXT COLLATE BINARY NOT NULL REFERENCES files,
    PRIMARY KEY (run_id, phase, path)
);
CREATE TABLE IF NOT EXISTS var_changes (
    run_id INTEGER NOT NULL REFERENCES runs ON DELETE CASCADE,
    range_name TEXT NOT NULL,
    changed INTEGER NOT NULL CHECK (changed IN (0, 1)),
    new_values TEXT NOT NULL,
    PRIMARY KEY (run_id, range_name)
);
CREATE INDEX IF NOT EXISTS var_changes_latest_changed
    ON var_changes (range_name, run_id) WHERE changed = 1;
CREATE TABLE IF NOT EXISTS segments (
    run_id INTEGER NOT NULL REFERENCES runs ON DELETE CASCADE,
    asf INTEGER,
    aef INTEGER,
    line_from INTEGER NOT NULL,
    line_to INTEGER NOT NULL,
    t_start REAL,
    t_end REAL,
    samples INTEGER NOT NULL,
    arc_on_s REAL NOT NULL,
    PRIMARY KEY (run_id, line_from)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    date TEXT COLLATE BINARY NOT NULL,
    byte_offset INTEGER NOT NULL,
    line_no INTEGER NOT NULL,
    at TEXT,
    event TEXT NOT NULL,
    job TEXT,
    run_key TEXT,
    detail TEXT NOT NULL,
    UNIQUE (date, byte_offset, line_no)
);
CREATE INDEX IF NOT EXISTS events_run_key ON events (run_key);
CREATE INDEX IF NOT EXISTS events_at ON events (at);
CREATE VIEW IF NOT EXISTS file_changes AS
WITH snap AS (
    SELECT run_id, path,
           max(CASE WHEN phase = 'start' THEN sha256 END) AS start_sha256,
           max(CASE WHEN phase = 'end' THEN sha256 END) AS end_sha256
    FROM run_files
    WHERE kind = 'snapshot'
    GROUP BY run_id, path
)
SELECT r.id AS run_id, r.run_key, r.job, r.started_at, s.path,
       s.start_sha256, s.end_sha256,
       LAG(coalesce(s.end_sha256, s.start_sha256))
           OVER (PARTITION BY s.path ORDER BY r.started_at, r.id) AS previous_sha256
FROM snap AS s
JOIN runs AS r ON r.id = s.run_id;
CREATE TABLE IF NOT EXISTS controller_file_versions (
    id INTEGER PRIMARY KEY,
    path TEXT COLLATE BINARY NOT NULL,
    sha256 TEXT COLLATE BINARY NOT NULL REFERENCES files,
    size INTEGER NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    uploaded_at TEXT NOT NULL,
    UNIQUE (path, first_seen),
    CHECK (last_seen >= first_seen)
);
CREATE INDEX IF NOT EXISTS controller_file_versions_first_seen ON controller_file_versions (first_seen);
CREATE TABLE IF NOT EXISTS live_samples (
    run_key TEXT COLLATE BINARY NOT NULL,
    seq INTEGER NOT NULL,
    received_at TEXT NOT NULL,
    t_s REAL NOT NULL,
    job TEXT NOT NULL,
    line INTEGER,
    running INTEGER NOT NULL,
    servo INTEGER NOT NULL,
    alarm INTEGER NOT NULL,
    arc_on INTEGER NOT NULL,
    cmd_amps INTEGER NOT NULL,
    cmd_volts INTEGER NOT NULL,
    cmd_wfs INTEGER NOT NULL,
    cmd_job INTEGER NOT NULL,
    fb_amps INTEGER NOT NULL,
    fb_volts INTEGER NOT NULL,
    fb_wfs INTEGER NOT NULL,
    fb_motor_amps INTEGER NOT NULL,
    robot_speed INTEGER NOT NULL,
    robot_speed_type INTEGER NOT NULL,
    torch_ang1 INTEGER NOT NULL,
    torch_ang2 INTEGER NOT NULL,
    travel_ang1 INTEGER NOT NULL,
    travel_ang2 INTEGER NOT NULL,
    down_ang1 INTEGER NOT NULL,
    down_ang2 INTEGER NOT NULL,
    err_code INTEGER NOT NULL,
    r1_s INTEGER,
    r1_l INTEGER,
    r1_u INTEGER,
    r1_r INTEGER,
    r1_b INTEGER,
    r1_t INTEGER,
    s1 INTEGER,
    PRIMARY KEY (run_key, seq)
);
CREATE VIEW IF NOT EXISTS run_file_versions AS
WITH v AS (
    SELECT path, sha256, first_seen, last_seen,
           LAG(sha256) OVER w AS previous_sha256,
           LAG(last_seen) OVER w AS previous_last_seen,
           LEAD(first_seen) OVER w AS next_first_seen
    FROM controller_file_versions
    WINDOW w AS (PARTITION BY path ORDER BY first_seen)
)
SELECT r.id AS run_id, r.run_key, r.job, v.path, v.sha256, v.first_seen, v.last_seen,
       v.previous_sha256,
       coalesce(v.first_seen > r.started_at AND v.previous_last_seen >= r.started_at, false)
           AS changed_during_run
FROM runs AS r
JOIN v ON v.first_seen <= coalesce(r.ended_at, r.started_at)
      AND (v.next_first_seen IS NULL OR v.next_first_seen > r.started_at);
CREATE TABLE IF NOT EXISTS thermal_settings (
    run_id INTEGER NOT NULL REFERENCES runs ON DELETE CASCADE,
    hash TEXT COLLATE BINARY NOT NULL,
    settings TEXT NOT NULL,
    PRIMARY KEY (run_id, hash)
);
CREATE TABLE IF NOT EXISTS thermal_stats (
    run_id INTEGER NOT NULL REFERENCES runs ON DELETE CASCADE,
    t TEXT NOT NULL,
    roi TEXT NOT NULL,
    max_c REAL,
    mean_c REAL,
    max_x INTEGER,
    max_y INTEGER,
    range_flag TEXT CHECK (range_flag IN ('below', 'above')),
    settings TEXT,
    range_case INTEGER CHECK (range_case IN (1, 2)),
    settling INTEGER NOT NULL DEFAULT 0 CHECK (settling IN (0, 1)),
    job TEXT,
    line INTEGER,
    PRIMARY KEY (run_id, t, roi)
);
CREATE TABLE IF NOT EXISTS thermal_cooling (
    run_id INTEGER NOT NULL REFERENCES runs ON DELETE CASCADE,
    arc_off_at TEXT NOT NULL,
    mark_s INTEGER NOT NULL CHECK (mark_s IN (0, 10, 30, 60)),
    roi TEXT NOT NULL,
    max_c REAL,
    mean_c REAL,
    max_x INTEGER,
    max_y INTEGER,
    range_flag TEXT CHECK (range_flag IN ('below', 'above')),
    settings TEXT,
    range_case INTEGER CHECK (range_case IN (1, 2)),
    settling INTEGER NOT NULL DEFAULT 0 CHECK (settling IN (0, 1)),
    job TEXT,
    line INTEGER,
    frame_sha TEXT REFERENCES files,
    note TEXT,
    captured_at TEXT,
    PRIMARY KEY (run_id, arc_off_at, mark_s, roi)
);
CREATE TABLE IF NOT EXISTS thermal_frames (
    run_id INTEGER NOT NULL REFERENCES runs ON DELETE CASCADE,
    captured_at TEXT NOT NULL,
    frame_sha TEXT NOT NULL REFERENCES files,
    kind TEXT NOT NULL CHECK (kind IN ('reading', 'cooling')),
    settings TEXT,
    job TEXT,
    line INTEGER,
    PRIMARY KEY (run_id, captured_at, kind)
);
CREATE TABLE IF NOT EXISTS thermal_ranges (
    run_id INTEGER NOT NULL REFERENCES runs ON DELETE CASCADE,
    t TEXT NOT NULL,
    range_case INTEGER NOT NULL CHECK (range_case IN (1, 2)),
    low_c REAL NOT NULL,
    high_c REAL NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (run_id, t, range_case)
);
CREATE TABLE IF NOT EXISTS thermal_runs (
    run_id INTEGER PRIMARY KEY REFERENCES runs ON DELETE CASCADE,
    peak_c REAL,
    peak_range TEXT,
    cooling INTEGER NOT NULL DEFAULT 0,
    settings TEXT,
    settings_at TEXT,
    revision INTEGER NOT NULL DEFAULT 0
);
"""

_SAMPLE_INSERT = """INSERT INTO samples (
    run_id, seq, t_s, at, job, line, running, servo, alarm, arc_on,
    cmd_amps, cmd_volts, cmd_wfs, cmd_job, fb_amps, fb_volts, fb_wfs,
    fb_motor_amps, robot_speed, robot_speed_type, torch_ang1, torch_ang2,
    travel_ang1, travel_ang2, down_ang1, down_ang2, err_code,
    r1_s, r1_l, r1_u, r1_r, r1_b, r1_t, s1
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
          ?, ?, ?, ?, ?, ?, ?)"""


class InvalidRequest(ValueError):
    pass


class TooLarge(ValueError):
    pass


class Conflict(Exception):
    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message)
        self.detail = detail or {}


class ParseError(ValueError):
    pass


class ArchiveUnavailable(OSError):
    pass


class StoreUnavailable(OSError):
    pass


def _exact_object(value, keys: frozenset[str]) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        raise InvalidRequest("invalid request fields")
    return value


def _run_key(value) -> str:
    if not isinstance(value, str) or _RUN_KEY_RE.fullmatch(value) is None:
        raise InvalidRequest("invalid run key")
    return value


def _sha256(value) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise InvalidRequest("invalid sha256")
    return value


def _name(value) -> str:
    if not isinstance(value, str) or len(value) > 128 or _NAME_RE.fullmatch(value) is None:
        raise InvalidRequest("invalid file name")
    if value.split(".", 1)[0].upper() in _DEVICE_NAMES:
        raise InvalidRequest("invalid file name")
    return value


def _cap(metadata: dict) -> int:
    name = metadata["name"]
    if metadata["kind"] == "snapshot":
        if metadata["path"] == "JOB/" + name and name.lower().endswith(".jbi"):
            return 16 * 1024 * 1024
        if metadata["path"] == "CND/" + name:
            return 4 * 1024 * 1024
        if metadata["path"] == "HSES/VARS.json":
            return MAX_HSES_VARS_BYTES
    return _CAPS[metadata["kind"]]


def _validate_metadata(value, *, body: bool) -> dict:
    metadata = _exact_object(value, _FILE_KEYS if body else _LISTED_FILE_KEYS)
    if body:
        _run_key(metadata["run_key"])
    name = _name(metadata["name"])
    kind = metadata["kind"]
    if not isinstance(kind, str) or kind not in _CAPS:
        raise InvalidRequest("invalid file kind")
    phase = metadata["phase"]
    path = metadata["path"]
    if kind == "csv":
        valid = phase is None and path is None and name.endswith(".csv")
    elif kind == "summary":
        valid = phase is None and path is None and name.endswith(".summary.json")
    elif kind == "start":
        valid = phase is None and path is None and name.endswith(".start.json")
    elif kind == "manifest":
        valid = phase in ("start", "end") and path is None and name == "manifest.json"
    else:
        valid = (
            phase in ("start", "end")
            and isinstance(path, str)
            and name != "manifest.json"
            and (
                path in {"JOB/" + name, "CND/" + name}
                or (name == "VAR.DAT" and path == "DAT/VAR.DAT")
                or (name == "VARS.json" and path == "HSES/VARS.json")
            )
        )
    if not valid:
        raise InvalidRequest("invalid file metadata")
    _sha256(metadata["sha256"])
    size = metadata["size"]
    if type(size) is not int or size < 0:
        raise InvalidRequest("invalid file size")
    if size > _cap(metadata):
        raise TooLarge("file is too large")
    if body:
        encoded = metadata["gzip_b64"]
        if not isinstance(encoded, str):
            raise InvalidRequest("invalid encoded file")
        if len(encoded) > MAX_BODY:
            raise TooLarge("encoded file is too large")
    return metadata


def _gunzip(encoded: str, cap: int) -> bytes:
    padding = encoded.find("=")
    if len(encoded) % 4 or (padding != -1 and padding < len(encoded) - 2):
        raise InvalidRequest("invalid encoded file")
    decompressor = zlib.decompressobj(wbits=31)
    output = []
    size = 0
    try:
        for start in range(0, len(encoded), 64 * 1024):
            pending = base64.b64decode(encoded[start:start + 64 * 1024], validate=True)
            while pending:
                block = decompressor.decompress(pending, min(64 * 1024, cap + 1 - size))
                size += len(block)
                if size > cap:
                    raise TooLarge("decompressed file is too large")
                output.append(block)
                if decompressor.unused_data:
                    raise InvalidRequest("invalid gzip file")
                pending = decompressor.unconsumed_tail
        if not decompressor.eof or decompressor.unused_data:
            raise InvalidRequest("invalid gzip file")
    except (binascii.Error, ValueError) as exc:
        if isinstance(exc, (TooLarge, InvalidRequest)):
            raise
        raise InvalidRequest("invalid encoded file") from exc
    except zlib.error as exc:
        raise InvalidRequest("invalid gzip file") from exc
    return b"".join(output)


def _decode_file(metadata: dict) -> bytes:
    body = _gunzip(metadata["gzip_b64"], _cap(metadata))
    if len(body) != metadata["size"] or hashlib.sha256(body).hexdigest() != metadata["sha256"]:
        raise InvalidRequest("file integrity check failed")
    return body


def _no_links(path: Path) -> None:
    for component in (path, *path.parents):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("archive path contains a link")


def _windows_open(path: Path, flags: int, *, directory: bool = False) -> int:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    inspect = kernel.GetFileInformationByHandleEx
    inspect.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    inspect.restype = wintypes.BOOL
    access = 0xC0000000 if flags & os.O_RDWR else (0x40000000 if flags & os.O_WRONLY else 0x80000000)
    if directory:
        access = 0
    creation = 1 if flags & os.O_EXCL else (4 if flags & os.O_CREAT else 3)

    handle = create(str(path), access, 3, None, creation, 0x02200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = (wintypes.DWORD * 2)()
        if not inspect(handle, 9, ctypes.byref(attributes), ctypes.sizeof(attributes)):
            raise ctypes.WinError(ctypes.get_last_error())
        if attributes[0] & 0x400 or bool(attributes[0] & 0x10) != directory:
            raise ValueError("archive path contains a link or wrong file type")
        descriptor = msvcrt.open_osfhandle(handle, (flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND)) | os.O_BINARY)
    except BaseException:
        close(handle)
        raise
    return descriptor


@contextmanager
def _pinned_directory(path: Path, *, create: bool = False):
    path = path.absolute()
    descriptors = []
    try:
        if os.name == "posix":
            descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
            descriptors.append(descriptor)
            for component in path.parts[1:]:
                if create:
                    try:
                        os.mkdir(component, 0o700, dir_fd=descriptor)
                        os.fsync(descriptor)
                    except FileExistsError:
                        pass
                descriptor = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                     dir_fd=descriptor)
                descriptors.append(descriptor)
            yield descriptor
        else:
            current = Path(path.anchor)
            descriptors.append(_windows_open(current, os.O_RDONLY, directory=True))
            for component in path.parts[1:]:
                current /= component
                if create:
                    try:
                        current.mkdir(mode=0o700)
                    except FileExistsError:
                        pass
                descriptors.append(_windows_open(current, os.O_RDONLY, directory=True))
            yield None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _open_at(path: Path, flags: int, directory_fd) -> int:
    if os.name == "posix":
        return os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory_fd)
    return _windows_open(path, flags)


def _regular_file(descriptor: int, cap: int) -> os.stat_result:
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 <= info.st_size <= cap:
        raise ValueError("archive must contain bounded regular, unlinked files")
    return info


@contextmanager
def _archive_reader(path: Path, cap: int):
    with _pinned_directory(path.parent) as directory_fd:
        descriptor = _open_at(path, os.O_RDONLY, directory_fd)
        with os.fdopen(descriptor, "rb") as source:
            info = _regular_file(source.fileno(), cap)
            yield source, info


def _safe_read(path: Path, cap: int) -> bytes:
    with _archive_reader(path, cap) as (source, info):
        body = source.read(cap + 1)
        if len(body) != info.st_size or len(body) > cap:
            raise ValueError("archive changed while reading")
        return body


def _secure_directory(path: Path) -> None:
    with _pinned_directory(path.parent) as directory_fd:
        try:
            if directory_fd is None:
                path.mkdir(mode=0o700)
            else:
                os.mkdir(path.name, 0o700, dir_fd=directory_fd)
                os.fsync(directory_fd)
        except FileExistsError:
            pass
        with _pinned_directory(path):
            pass


def _create_directories(path: Path) -> None:
    with _pinned_directory(path, create=True):
        pass


def archive_dir(saves) -> Path:
    try:
        if ARCHIVE_ENV in os.environ:
            configured = os.environ[ARCHIVE_ENV]
            if not configured.strip():
                raise ValueError("empty archive path")
            root = Path(configured).absolute()
            with _pinned_directory(root):
                pass
        else:
            root = Path(saves).absolute() / "_cell" / "arc-raw"
            _create_directories(root)
        _no_links(root)
        return root
    except (OSError, ValueError) as exc:
        raise ArchiveUnavailable("cell arc archive is unavailable") from exc


def _inside(root: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _archive_target(root: Path, metadata: dict, *, create: bool) -> Path:
    try:
        directory = root
        for component in (metadata["run_key"], metadata["phase"] or "run"):
            directory = directory / component
            if create:
                _secure_directory(directory)
            else:
                _no_links(directory)
                if directory.exists() and not stat.S_ISDIR(directory.stat().st_mode):
                    raise ValueError("archive path is not a directory")
        target = directory / metadata["name"]
        _no_links(target)
        if not _inside(root, target.parent):
            raise ValueError("archive destination escapes its root")
        return target
    except (OSError, ValueError) as exc:
        raise ArchiveUnavailable("cell arc archive is unavailable") from exc


def _existing_matches(path: Path, body: bytes, cap: int) -> bool:

    with _archive_reader(path, MAX_BODY) as (source, info):
        if info.st_size != len(body):
            return False
        existing = source.read(cap + 1)
        if len(existing) != info.st_size or len(existing) > cap:
            raise ValueError("archive changed while reading")
    return hashlib.sha256(existing).digest() == hashlib.sha256(body).digest()


def _store_archive_file(path: Path, body: bytes, cap: int) -> bool:
    with _pinned_directory(path.parent) as directory_fd:
        try:
            if _existing_matches(path, body, cap):
                return False
            raise Conflict("a different file is already stored under that name")
        except FileNotFoundError:
            pass
        temporary = path.with_name(".pending-" + uuid.uuid4().hex)
        descriptor = _open_at(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, directory_fd)
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(body)
                output.flush()
                os.fsync(output.fileno())
                try:
                    if directory_fd is None:
                        os.link(temporary, path, follow_symlinks=False)
                    else:

                        os.link(f"/proc/self/fd/{output.fileno()}", path.name,
                                dst_dir_fd=directory_fd, follow_symlinks=True)
                except FileExistsError:
                    if _existing_matches(path, body, cap):
                        return False
                    raise Conflict("a different file is already stored under that name") from None
        finally:
            if directory_fd is None:
                temporary.unlink()
            else:
                os.unlink(temporary.name, dir_fd=directory_fd)
                os.fsync(directory_fd)
    return True


def store_file(saves, obj) -> dict:
    metadata = _validate_metadata(obj, body=True)
    with _LOCK:
        body = _decode_file(metadata)
        root = archive_dir(saves)
        target = _archive_target(root, metadata, create=True)
        try:
            stored = _store_archive_file(target, body, _cap(metadata))
        except Conflict:
            raise
        except (OSError, ValueError) as exc:
            raise ArchiveUnavailable("cell arc archive is unavailable") from exc
    return {"stored": stored}


def _catalog_path(saves) -> Path:
    root = Path(saves).absolute()
    _no_links(root)
    path = root / "_cell" / ".cell-arc.sqlite3"
    for candidate in (path, *(Path(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm"))):
        _no_links(candidate)
        try:
            info = candidate.stat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("cell arc store must contain regular, unlinked files")
    return path


@contextmanager
def _database(saves, *, read_only=False):
    from . import run_log_postgres

    if run_log_postgres.DSN_ENV in os.environ:
        dsn = os.environ[run_log_postgres.DSN_ENV]
        if not dsn.strip():
            raise StoreUnavailable(f"{run_log_postgres.DSN_ENV} is set but empty")
        try:
            with run_log_postgres.connect(dsn) as connection:
                with connection:
                    search_path = f'"{run_log_postgres.arc_schema()}", pg_temp'
                    connection.execute("SELECT set_config('search_path', ?, false)", (search_path,))
                if read_only:
                    connection.execute("SET TRANSACTION READ ONLY")
                yield connection
        except run_log_postgres.RunLogDatabaseError as exc:
            raise StoreUnavailable("cell arc SQL store is unavailable") from exc
        return

    if read_only:
        connection = None
        try:
            path = _catalog_path(saves)
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
            connection.row_factory = sqlite3.Row
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version != 7:
                raise StoreUnavailable("cell arc SQL schema needs migration before preview")
            yield connection
        except StoreUnavailable:
            raise
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise StoreUnavailable("read-only cell arc SQL store is unavailable") from exc
        finally:
            if connection is not None:
                connection.close()
        return

    connection = None
    try:
        path = _catalog_path(saves)
        _create_directories(path.parent)
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        connection = sqlite3.connect(path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        version = connection.execute("PRAGMA user_version").fetchone()[0]

        if version not in (0, 1, 2, 3, 4, 5, 6, 7):
            raise StoreUnavailable("unsupported cell arc SQL schema")
        connection.executescript(_SQLITE_SCHEMA)
        if version < 4:

            for table in ("samples", "live_samples"):
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                for name in POSITION_COLUMNS:
                    if name not in columns:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} INTEGER")
        if version < 5:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
            if "main_job" not in columns:
                connection.execute("ALTER TABLE runs ADD COLUMN main_job TEXT")
            for row in connection.execute("SELECT id, summary FROM runs WHERE main_job IS NULL").fetchall():
                try:
                    value = json.loads(row[1])
                except (TypeError, ValueError):
                    continue
                main_job = value.get("main_job") if isinstance(value, dict) else None
                if isinstance(main_job, str) and 1 <= len(main_job) <= 64:
                    connection.execute(
                        "UPDATE runs SET main_job = ? WHERE id = ?",
                        (run_log_store._catalog_copy(main_job), row[0]),
                    )
        run_columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
        added_job_seen = "job_seen" not in run_columns
        if added_job_seen:
            connection.execute("ALTER TABLE runs ADD COLUMN job_seen TEXT")
        if version < 6 or added_job_seen:
            utilities = tuple(sorted(UTILITY_JOBS))

            backfill = _JOB_SEEN_BACKFILL.format(placeholders=", ".join("?" for _ in utilities))
            connection.execute(backfill, utilities)
        if version < 7:
            for table, additions in (("thermal_stats", (("job", "TEXT"), ("line", "INTEGER"))),
                                     ("thermal_cooling", (("captured_at", "TEXT"),))):
                columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                for name, sql_type in additions:
                    if name not in columns:
                        connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
        connection.execute("PRAGMA user_version = 7")

        connection.commit()
    except StoreUnavailable:
        if connection is not None:
            connection.close()
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        if connection is not None:
            connection.close()
        raise StoreUnavailable("cell arc SQL store is unavailable") from exc
    try:
        yield connection
    except sqlite3.Error as exc:
        raise StoreUnavailable("cell arc SQL store is unavailable") from exc
    finally:
        connection.close()


def _phase(metadata: dict) -> str:
    return metadata["phase"] or "run"


def _stored_path(metadata: dict) -> str:
    return metadata["path"] if metadata["kind"] == "snapshot" else metadata["name"]


def _validate_complete(obj) -> tuple[str, list[dict]]:
    request = _exact_object(obj, frozenset({"run_key", "files"}))
    run_key = _run_key(request["run_key"])
    files = request["files"]
    if not isinstance(files, list) or not 1 <= len(files) <= MAX_RUN_FILES:
        raise InvalidRequest("invalid run file list")
    result = []
    seen = {}
    total = 0
    for value in files:
        metadata = {**_validate_metadata(value, body=False), "run_key": run_key}
        destination = (_phase(metadata), metadata["name"].casefold())
        if destination in seen:
            previous = seen[destination]
            if (
                metadata["kind"] == previous["kind"] == "snapshot"
                and metadata["path"] != previous["path"]
            ):
                raise InvalidRequest("snapshot paths clash in the flat archive")
            raise InvalidRequest("duplicate run file")
        seen[destination] = metadata
        total += metadata["size"]
        if total > MAX_RUN_BYTES:
            raise TooLarge("run files are too large")
        result.append(metadata)
    summaries = [item for item in result if item["kind"] == "summary"]
    starts = [item for item in result if item["kind"] == "start"]
    manifests = [item for item in result if item["kind"] == "manifest"]
    if len(summaries) != 1 or len(starts) > 1:
        raise InvalidRequest("invalid run metadata files")
    if any(sum(item["phase"] == phase for item in manifests) > 1 for phase in ("start", "end")):
        raise InvalidRequest("duplicate snapshot manifest")
    manifest_phases = {item["phase"] for item in manifests}
    if any(item["phase"] not in manifest_phases for item in result if item["kind"] == "snapshot"):
        raise InvalidRequest("snapshot manifest is missing")
    return run_key, result


def _read_verified(root: Path, metadata: dict) -> bytes:
    target = _archive_target(root, metadata, create=False)
    try:
        body = _safe_read(target, metadata["size"])
    except (OSError, ValueError) as exc:
        raise Conflict("files not in the archive", {"missing": [metadata["name"]]}) from exc
    if len(body) != metadata["size"] or hashlib.sha256(body).hexdigest() != metadata["sha256"]:
        raise Conflict("files not in the archive", {"missing": [metadata["name"]]})
    return body


def _precheck_archive(root: Path, files: list[dict]) -> None:
    missing = []
    for metadata in files:
        try:
            _read_verified(root, metadata)
        except Conflict:
            missing.append(metadata["name"])
    if missing:
        raise Conflict("files not in the archive", {"missing": sorted(missing)})


def _check_json_structure(body: bytes, max_tokens: int = 100000) -> None:
    in_string, escaped_at, depth, tokens = False, -1, 0, 0
    for token in re.finditer(rb'["\\{}\[\],:]|[^ \t\r\n"\\{}\[\],:]+', body):
        start = token.start()
        char = body[start]
        if in_string:
            if start == escaped_at:
                continue
            if char == 92:
                escaped_at = start + 1
            elif char == 34:
                in_string = False
            continue
        tokens += 1
        if tokens > max_tokens:
            raise ValueError("too many JSON values")
        if char == 34:
            in_string = True
        elif char in (123, 91):
            depth += 1
            if depth > 64:
                raise ValueError("JSON is nested too deeply")
        elif char in (125, 93):
            depth -= 1
        elif token.end() - start > 4301:
            raise ValueError("JSON scalar is too large")


def _json_integer(value: str) -> int:
    if len(value.lstrip("-")) > 4300:
        raise ValueError("JSON integer is too large")
    return int(value)


def _validate_json(value, depth: int = 0) -> None:

    if depth > 64:
        raise ValueError("JSON is nested too deeply")
    if isinstance(value, str):
        if re.search(r"[\ud800-\udfff]", value):
            raise ValueError("invalid Unicode in JSON")
    elif isinstance(value, dict):
        for key, item in value.items():
            _validate_json(key, depth + 1)
            _validate_json(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_json(item, depth + 1)


def parse_json(body: bytes, *, max_tokens: int = 100000) -> dict:
    try:
        _check_json_structure(body, max_tokens)
        value = json.loads(
            body.decode("utf-8", "strict"),
            parse_int=_json_integer,
            parse_float=cell_link._finite_float,
            parse_constant=cell_link._reject_constant,
            object_pairs_hook=cell_link._unique_object,
        )
        if not isinstance(value, dict):
            raise ValueError("JSON body must be an object")
        _validate_json(value)
        return value
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid JSON object") from exc


def _parse_json(body: bytes, kind: str, name: str) -> dict:
    try:
        return parse_json(body)
    except ValueError as exc:
        raise ParseError(f"{kind} {name}: invalid JSON") from exc


def _parse_time(value, kind: str, name: str, label: str) -> tuple[dt.datetime, str]:
    if not isinstance(value, str):
        raise ParseError(f"{kind} {name}: invalid {label}")
    try:
        moment = dt.datetime.fromisoformat(value)
        if moment.utcoffset() is None:
            raise ValueError
        moment = moment.astimezone(dt.timezone.utc)
    except (OverflowError, ValueError) as exc:
        raise ParseError(f"{kind} {name}: invalid {label}") from exc
    return moment, moment.isoformat(timespec="milliseconds")


def effective_job(job: str, main_job: str | None) -> str:
    return main_job or job


def resolve_recording_job(start_job: str, main_job: str | None,
                          observed_jobs: list[dict] | None = None) -> dict:


    groups: dict[str, dict] = {}
    for index, row in enumerate(observed_jobs or ()):
        job = row.get("job") if isinstance(row, dict) else None
        samples = row.get("samples") if isinstance(row, dict) else None
        arc_samples = row.get("arc_samples") if isinstance(row, dict) else None
        if (not isinstance(job, str) or len(job) > 64
                or type(samples) is not int or type(arc_samples) is not int
                or not 0 <= arc_samples <= samples):
            raise ValueError("invalid observed job counts")
        if not samples:
            continue
        name = job.upper() or "Unknown job"
        first = row.get("first_seq", index)
        if type(first) is not int or first < 0:
            raise ValueError("invalid observed job order")
        group = groups.setdefault(name, {"samples": 0, "arc_samples": 0, "first_seq": first, "valid": True})
        group["samples"] += samples
        group["arc_samples"] += arc_samples
        group["first_seq"] = min(first, group["first_seq"])
        group["valid"] = group["valid"] and job.isascii() and cell_link.NAME_RE.fullmatch(job.upper()) is not None
    ordered = sorted(groups, key=lambda job: (groups[job]["first_seq"], job))
    welds = [job for job in ordered if job not in UTILITY_JOBS and groups[job]["arc_samples"]]
    motions = [job for job in ordered if job not in UTILITY_JOBS]
    if welds:
        candidates, kind, source = welds, "weld", "arc_samples"
    elif motions:
        candidates, kind, source = motions, "motion", "samples"
    elif ordered:
        candidates, kind, source = ordered, "cleanup", "samples"
        if any(groups[job]["arc_samples"] for job in ordered):
            kind, source = "unknown", "arc_samples"
    else:
        job = str(main_job or start_job or "Unknown job")
        return {"job": job, "job_identity": {"kind": "unknown", "jobs": [job],
                "source": "summary" if main_job else "start", "automatic": False}}
    if len(candidates) > 1:
        kind = "multiple"
    automatic = kind not in {"multiple", "unknown"} and all(
        groups[job]["valid"] for job in candidates)
    if len(candidates) == 1 and not automatic:
        kind = "unknown"
    return {"job": candidates[0] if len(candidates) == 1 else "Multiple jobs",
            "job_identity": {"kind": kind, "jobs": candidates, "source": source,
                             "automatic": automatic}}


def recording_job_observations(connection, run_ids) -> dict[int, list[dict]]:

    result: dict[int, list[dict]] = {}
    ids = sorted(set(run_ids))
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        rows = connection.execute(

            "SELECT run_id, job, count(*) AS samples, sum(arc_on) AS arc_samples, min(seq) AS first_seq, "
            "min(at) AS first_at "
            "FROM samples WHERE run_id IN (" + ",".join("?" for _ in batch) + ") "
            "GROUP BY run_id, job ORDER BY run_id, min(seq), job", tuple(batch),
        )
        for row in rows:
            result.setdefault(row["run_id"], []).append({
                "job": str(row["job"]), "samples": int(row["samples"]),
                "arc_samples": int(row["arc_samples"]), "first_seq": int(row["first_seq"]),


                "first_at": (row["first_at"].isoformat() if isinstance(row["first_at"], dt.datetime)
                             else row["first_at"]),
            })
    return result


def controller_job_captures(connection, recordings: list[dict]) -> dict[int, dict]:


    from . import run_drafts
    eligible = [run for run in recordings if run["job_identity"]["automatic"]
                and run["started"] is not None and run["ended"] is not None
                and run["started"] <= run["ended"]]
    paths = sorted({"JOB/" + run["job"].upper() + ".JBI" for run in eligible})
    versions: dict[str, list[dict]] = {}
    invalid = set()
    for offset in range(0, len(paths), 500):
        batch = paths[offset:offset + 500]

        statement = ("SELECT path,sha256,size,first_seen,last_seen FROM controller_file_versions "
                     "WHERE upper(path) IN (" + ",".join("?" for _ in batch) + ") ORDER BY first_seen")
        for row in connection.execute(statement, tuple(batch)):
            path = row["path"].upper()
            first, last = run_drafts._moment(row["first_seen"]), run_drafts._moment(row["last_seen"])
            if (first is None or last is None or first > last or type(row["size"]) is not int
                    or not 0 <= row["size"] <= _VERSION_CAPS["JOB"]
                    or _SHA256_RE.fullmatch(row["sha256"]) is None):
                invalid.add(path)
                continue
            versions.setdefault(path, []).append({**dict(row), "first": first, "last": last})
    selected = {}
    for run in eligible:
        path = "JOB/" + run["job"].upper() + ".JBI"
        if path in invalid:
            continue
        overlaps = [v for v in versions.get(path, []) if v["first"] <= run["ended"] and v["last"] >= run["started"]]
        spans = [v for v in overlaps if v["first"] < run["started"] and v["last"] > run["ended"]]
        hashes = {v["sha256"] for v in overlaps}
        if not spans or len(hashes) != 1 or len({v["size"] for v in overlaps}) != 1:
            continue
        version = max(spans, key=lambda v: (v["first"], v["last"]))
        selected[run["id"]] = (run, version)
    shas = sorted({v["sha256"] for _run, v in selected.values()})
    blobs = {}
    for offset in range(0, len(shas), 500):
        batch = shas[offset:offset + 500]

        statement = ("SELECT sha256,size,content FROM files WHERE sha256 IN ("
                     + ",".join("?" for _ in batch) + ") AND length(content)=size AND size<=?")
        for row in connection.execute(statement, (*batch, _VERSION_CAPS["JOB"])):
            body = bytes(row["content"])
            if len(body) == row["size"] and hashlib.sha256(body).hexdigest() == row["sha256"]:
                blobs[row["sha256"]] = body
    result = {}
    for row_id, (run, version) in selected.items():
        body = blobs.get(version["sha256"])
        if (body is None or len(body) != version["size"]
                or run_drafts._job_name(body).upper() != run["job"].upper()):
            continue
        result[row_id] = {"body": body, "capture": {
            "source": "controller-watch", "path": version["path"], "sha256": version["sha256"],
            "first_seen": version["first"].isoformat(timespec="milliseconds"),
            "last_seen": version["last"].isoformat(timespec="milliseconds"),
            "qualification": "Controller reads bracket this recording; unobserved transient edits are not excluded.",
        }}
    return result


def _parse_summary(body: bytes, name: str, run_key: str) -> dict:
    value = _parse_json(body, "summary", name)
    job = value.get("job")
    if not isinstance(job, str) or not 1 <= len(job) <= 64:
        raise ParseError(f"summary {name}: invalid job")
    main_job = value.get("main_job")
    if main_job is not None and (not isinstance(main_job, str) or not 1 <= len(main_job) <= 64):
        raise ParseError(f"summary {name}: invalid main job")
    started, started_iso = _parse_time(value.get("start"), "summary", name, "start time")
    ended_value = value.get("end")
    if ended_value is None:
        ended, ended_iso = None, None
    else:
        ended, ended_iso = _parse_time(ended_value, "summary", name, "end time")
    end_reason = value.get("end_reason")
    if end_reason is not None and not isinstance(end_reason, str):
        raise ParseError(f"summary {name}: invalid end reason")
    samples = value.get("samples")
    if type(samples) is not int or not 0 <= samples <= 9223372036854775807:
        raise ParseError(f"summary {name}: invalid sample count")
    arc_on_s = value.get("arc_on_s")
    if isinstance(arc_on_s, bool) or not isinstance(arc_on_s, (int, float)):
        raise ParseError(f"summary {name}: invalid arc time")
    try:
        valid_arc_time = math.isfinite(arc_on_s) and arc_on_s >= 0
    except OverflowError:
        valid_arc_time = False
    if not valid_arc_time:
        raise ParseError(f"summary {name}: invalid arc time")
    csv_files = value.get("csv_files")
    if not isinstance(csv_files, list) or any(not isinstance(item, str) for item in csv_files):
        raise ParseError(f"summary {name}: invalid CSV list")
    if not isinstance(value.get("scales"), dict) or type(value.get("scaling_confirmed")) is not bool:
        raise ParseError(f"summary {name}: invalid scaling metadata")
    recovered = "recovered" in value
    if recovered:
        recovery = value["recovered"]
        if (
            not isinstance(recovery, dict)
            or not isinstance(recovery.get("at"), str)
            or not isinstance(recovery.get("notes"), list)
            or any(not isinstance(note, str) for note in recovery["notes"])
        ):
            raise ParseError(f"summary {name}: invalid recovered metadata")
    if "server_ingest" in value:
        raise ParseError(f"summary {name}: invalid server ingest metadata")
    if "run_key" in value:
        if value["run_key"] != run_key:
            raise ParseError(f"summary {name}: run key does not match")
    elif hashlib.sha256(body).hexdigest()[:32] != run_key:
        raise ParseError(f"summary {name}: legacy run key does not match")
    return {
        "value": value,
        "run_key": run_key,
        "job": job,
        "main_job": main_job,
        "started": started,
        "started_iso": started_iso,
        "ended": ended,
        "ended_iso": ended_iso,
        "end_reason": end_reason,
        "samples": samples,
        "arc_on_s": float(arc_on_s),
        "csv_files": [re.split(r"[/\\]", item)[-1] for item in csv_files],
        "scales": value["scales"],
        "scaling_confirmed": value["scaling_confirmed"],
        "recovered": recovered,
    }


def _parse_start(body: bytes, metadata: dict, run_key: str, job: str) -> None:
    value = _parse_json(body, "start", metadata["name"])
    if value.get("run_key") != run_key or value.get("job") != job:
        raise ParseError(f"start {metadata['name']}: run metadata does not match")


def _parse_manifest(body: bytes, metadata: dict, snapshots: set[tuple[str, int, str]]) -> list:
    value = _parse_json(body, "manifest", metadata["name"])
    if value.get("phase") != metadata["phase"] or not isinstance(value.get("files"), list):
        raise ParseError(f"manifest {metadata['name']}: invalid manifest")
    if not isinstance(value.get("errors"), list):
        raise ParseError(f"manifest {metadata['name']}: invalid errors")
    listed = set()
    for item in value["files"]:
        if not isinstance(item, dict) or set(item) != {"path", "size", "sha256"}:
            raise ParseError(f"manifest {metadata['name']}: invalid file list")
        if not isinstance(item["path"], str) or type(item["size"]) is not int or item["size"] < 0:
            raise ParseError(f"manifest {metadata['name']}: invalid file list")
        if not isinstance(item["sha256"], str) or _SHA256_RE.fullmatch(item["sha256"]) is None:
            raise ParseError(f"manifest {metadata['name']}: invalid file list")
        listed.add((item["path"], item["size"], item["sha256"]))
    if listed != snapshots:
        raise ParseError(f"manifest {metadata['name']}: snapshot files do not match")

    return [item for item in value["errors"] if isinstance(item, str)]


def _job_segments(body: bytes, name: str) -> list[dict]:
    lines = body.decode("latin-1").splitlines()
    try:
        first = next(index for index, line in enumerate(lines) if line.strip() == "NOP")
        last = next(index for index in range(first, len(lines)) if lines[index].strip() == "END")
    except StopIteration as exc:
        raise ParseError(f"snapshot {name}: job has no NOP or END") from exc
    instructions = [line.strip() for line in lines[first : last + 1]]
    segments = []
    state = (None, None)
    line_from = 0
    for number, instruction in enumerate(instructions):
        asf, aef = state
        match = _ARCON_RE.match(instruction)
        if match is not None:
            asf = _arc_file_number(match[1], name)
        match = _ARCOF_RE.match(instruction)
        if match is not None:
            aef = _arc_file_number(match[1], name)
        changed = (asf, aef) != state
        if changed and number:
            segments.append(_segment(state, line_from, number - 1))
            line_from = number
        state = (asf, aef)
    segments.append(_segment(state, line_from, len(instructions) - 1))
    return segments


def _arc_file_number(value: str | None, name: str) -> int | None:
    if value is None:
        return None
    if len(value) > 32:
        raise ParseError(f"snapshot {name}: invalid arc file number")
    try:
        number = int(value)
    except ValueError as exc:
        raise ParseError(f"snapshot {name}: invalid arc file number") from exc
    if number > 2147483647:
        raise ParseError(f"snapshot {name}: invalid arc file number")
    return number


def _segment(state: tuple[int | None, int | None], line_from: int, line_to: int) -> dict:
    return {
        "asf": state[0],
        "aef": state[1],
        "line_from": line_from,
        "line_to": line_to,
        "t_start": None,
        "t_end": None,
        "samples": 0,
        "arc_on_s": 0.0,
    }


def _csv_error(name: str, line: int, reason: str) -> ParseError:
    return ParseError(f"csv {name} line {line}: {reason}")


def _bounded_integer(value: str, maximum: int, name: str, line: int, reason: str) -> int:
    if not isinstance(value, str) or len(value) > 32:
        raise _csv_error(name, line, reason)
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise _csv_error(name, line, reason) from exc
    if not 0 <= number <= maximum:
        raise _csv_error(name, line, reason)
    return number


def _position(value: str, name: str, line: int) -> int | None:
    if value == "":
        return None
    if (
        not isinstance(value, str)
        or len(value) > 11
        or re.fullmatch(r"-?[0-9]+", value) is None
    ):
        raise _csv_error(name, line, "bad position")
    number = int(value)
    if not -2147483648 <= number <= 2147483647:
        raise _csv_error(name, line, "bad position")
    return number


def _update_segment(segments: list[dict] | None, starts: list[int], *, line, job: str, run_job: str,
                    elapsed: float, arc_on: int, delta: float) -> None:
    if segments is None or line is None or job.upper() != run_job.upper():
        return
    index = bisect_right(starts, line) - 1
    if index < 0 or line > segments[index]["line_to"]:
        return
    segment = segments[index]
    segment["samples"] += 1
    segment["t_start"] = elapsed if segment["t_start"] is None else min(segment["t_start"], elapsed)
    segment["t_end"] = elapsed if segment["t_end"] is None else max(segment["t_end"], elapsed)
    if arc_on:
        segment["arc_on_s"] += delta


def _recorded_segments(connection, run_id: int, start_job: str, identity: dict,
                       snapshots: dict) -> list[dict] | None:

    if not identity["job_identity"]["automatic"]:
        return None
    from . import run_drafts
    job = identity["job"]
    path = "JOB/" + job.upper() + ".JBI"
    phases = ("start", "end") if job.upper() != start_job.upper() else ("start",)
    copies = [snapshots[(phase, path)] for phase in ("start", "end") if (phase, path) in snapshots]
    if len({tuple(run_drafts._normalized(body)) for body, _name in copies}) > 1:
        return None
    selected = next((snapshots[(phase, path)] for phase in phases if (phase, path) in snapshots), None)
    if selected is None:
        return None
    segments = _job_segments(*selected)
    starts = [segment["line_from"] for segment in segments]
    previous = None
    for row in connection.execute(
            "SELECT t_s,job,line,arc_on FROM samples WHERE run_id=? ORDER BY seq", (run_id,)):
        elapsed = float(row["t_s"])
        delta = 0.0 if previous is None else elapsed - previous
        _update_segment(segments, starts, line=row["line"], job=row["job"], run_job=job,
                        elapsed=elapsed, arc_on=row["arc_on"], delta=delta)
        previous = elapsed
    return segments


def _csv_lines(body: bytes, name: str):
    with io.TextIOWrapper(io.BytesIO(body), encoding="utf-8", errors="surrogateescape", newline="") as text:
        for number, line in enumerate(text, 1):
            if re.search(r"[\udc80-\udcff]", line):
                raise _csv_error(name, number, "invalid UTF-8")
            yield line.replace("\x00", "\ufffd")


def _insert_csv(connection, run_id: int, body: bytes, metadata: dict, summary: dict, state: dict,
                *, run_job: str) -> None:
    name = metadata["name"]
    reader = csv.reader(_csv_lines(body, name), strict=True)
    try:
        header = next(reader)
    except (StopIteration, csv.Error) as exc:
        raise _csv_error(name, 1, "bad header") from exc
    columns = tuple(header)
    if columns not in (LEGACY_CSV_COLUMNS, CSV_COLUMNS):
        raise _csv_error(name, 1, "bad header")
    has_position = columns == CSV_COLUMNS
    batch = []
    starts = [segment["line_from"] for segment in state["segments"] or ()]
    try:
        for row in reader:
            line_number = reader.line_num
            if len(row) != len(columns):
                raise _csv_error(name, line_number, "wrong column count")
            try:
                elapsed = float(row[0])
                valid_elapsed = math.isfinite(elapsed) and elapsed >= 0
            except (OverflowError, ValueError):
                valid_elapsed = False
            if not valid_elapsed:
                raise _csv_error(name, line_number, "bad elapsed time")
            job = row[1]
            if len(job) > 64:
                raise _csv_error(name, line_number, "bad job")
            job_count = state["jobs"].setdefault(job, [0, state["seq"]])
            job_count[0] += 1
            line = None if row[2] == "" else _bounded_integer(row[2], 99999, name, line_number, "bad line")
            flags = []
            for value in (row[3], row[4], row[5], row[_ARC_ON_INDEX]):
                if value not in {"0", "1"}:
                    raise _csv_error(name, line_number, "bad state flag")
                flags.append(int(value))
            registers = [
                _bounded_integer(value, 65535, name, line_number, "bad register value")
                for value in row[6:_ARC_ON_INDEX]
            ]
            positions = (
                [_position(value, name, line_number) for value in row[len(LEGACY_CSV_COLUMNS):]]
                if has_position else [None] * len(POSITION_COLUMNS)
            )
            try:
                at = (summary["started"] + dt.timedelta(seconds=elapsed)).isoformat(timespec="milliseconds")
            except OverflowError as exc:
                raise _csv_error(name, line_number, "bad elapsed time") from exc
            delta = 0.0 if state["previous_t"] is None else elapsed - state["previous_t"]
            if delta < 0:
                raise _csv_error(name, line_number, "elapsed time moved backwards")
            _update_segment(
                state["segments"],
                starts,
                line=line,
                job=job,
                run_job=run_job,
                elapsed=elapsed,
                arc_on=flags[3],
                delta=delta,
            )
            batch.append(
                (
                    run_id,
                    state["seq"],
                    elapsed,
                    at,
                    run_log_store._catalog_copy(job),
                    line,
                    flags[0],
                    flags[1],
                    flags[2],
                    flags[3],
                    *registers,
                    *positions,
                )
            )
            state["seq"] += 1
            state["previous_t"] = elapsed
            if len(batch) >= 5000:
                connection.executemany(_SAMPLE_INSERT, batch)
                batch.clear()
    except csv.Error as exc:
        raise _csv_error(name, reader.line_num, "invalid CSV") from exc
    if batch:
        connection.executemany(_SAMPLE_INSERT, batch)


def _job_seen(jobs: dict[str, list[int]], fallback: str) -> str:
    if not jobs:
        return fallback
    return min(
        jobs,
        key=lambda job: (job.upper() in UTILITY_JOBS, -jobs[job][0], jobs[job][1]),
    )


def _json_text(value) -> str:
    _validate_json(value)
    return json.dumps(
        run_log_store._catalog_copy(value),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
    )


def _stage2_identity(saves, summary: dict, observed: list[dict], job_snapshots: dict) -> dict | None:


    try:
        from . import run_drafts, run_trash, stage2_attribution
        archived = frozenset(draft_id[2:] for draft_id, entry in run_drafts._registry_records(Path(saves)).items()
                             if draft_id.startswith("r-") and entry.get("dismissed"))

        deleted = frozenset(item["run"] for item in run_trash.entries(Path(saves)) if item["state"] != "restored")
        snapshots: dict[str, list[bytes]] = {}
        for (_phase, path), (body, _name) in job_snapshots.items():
            snapshots.setdefault(path.upper(), []).append(body)
        return stage2_attribution.resolve(saves, observed, started=summary["started"], snapshots=snapshots,
                                          archived=archived, deleted=deleted, key=summary.get("run_key"))
    except Exception:
        return None


def _auto_link(saves, summary: dict, identity: dict) -> tuple[str | None, str | None]:
    try:
        from . import run_drafts
        registry = run_drafts._registry_records(Path(saves))
        decision = registry.get("c-" + summary["run_key"]) or {}
        filed = decision.get("filed") or {}
        if filed.get("run_key") == summary["run_key"] and isinstance(filed.get("run"), str):
            return filed["run"], "manual"
        if decision.get("dismissed") or not identity["job_identity"]["automatic"]:
            return None, None
        from . import run_trash


        deleted = {item["run"] for item in run_trash.entries(Path(saves)) if item["state"] != "restored"}
        if identity["job_identity"]["kind"] == "stage2":

            target = identity["job_identity"]["run"]
            return (None, None) if target in deleted else (target, "auto")
        run_job = identity["job"]
        candidates = {}
        for send in cell_link.jobs(saves):
            if send["name"].upper() != run_job.upper():
                continue
            sent_at = run_drafts._moment(send.get("created"))
            if sent_at is not None and sent_at <= summary["started"] + run_drafts.CLOCK_SLACK:
                target = (send["workspace"], send["run"])
                candidates[target] = candidates.get(target, False) or send["state"] == "uploaded"
        matches = set()
        for workspace, run_id in candidates:
            if (registry.get("r-" + run_id) or {}).get("dismissed") or run_id in deleted:
                continue
            record, _ = run_log_store._read(saves, workspace, run_id)
            started = dt.datetime.fromisoformat(record["started_at"])
            if started.utcoffset() is None:
                continue
            finished_value = record.get("finished_at")
            finished = None if finished_value is None else dt.datetime.fromisoformat(finished_value)
            if finished is not None and finished.utcoffset() is None:
                continue
            if (started <= summary["started"] + run_drafts.CLOCK_SLACK
                    and (finished is None or finished >= summary["started"] - run_drafts.CLOCK_SLACK)):
                matches.add((workspace, record["run"]))
        if len(matches) == 1:
            target = matches.pop()
            if candidates[target]:
                return target[1], "auto"
    except Exception:

        return None, None
    return None, None


def _requested_file_set(files: list[dict]) -> set[tuple[str, str, str, str]]:
    return {(_phase(item), item["kind"], _stored_path(item), item["sha256"]) for item in files}


def _existing_run(connection, run_key: str, files: list[dict]) -> int | None:
    row = connection.execute("SELECT id FROM runs WHERE run_key = ?", (run_key,)).fetchone()
    if row is None:
        return None
    run_id = row["id"]


    existing = {
        (item["phase"], item["kind"], item["path"], item["sha256"])
        for item in connection.execute(
            "SELECT phase, kind, path, sha256 FROM run_files WHERE run_id = ? "
            "AND NOT (phase = 'run' AND kind IN ('thermal-reading', 'thermal-cooling', 'thermal-thumb'))",
            (run_id,),
        )
    }
    if existing != _requested_file_set(files):
        raise Conflict("run already ingested with different files")
    return run_id


def _insert_file(connection, run_id: int, metadata: dict, body: bytes) -> None:
    connection.execute(
        "INSERT INTO files (sha256, size, content) VALUES (?, ?, ?) ON CONFLICT (sha256) DO NOTHING",
        (metadata["sha256"], metadata["size"], body),
    )
    connection.execute(
        "INSERT INTO run_files (run_id, phase, kind, path, sha256) VALUES (?, ?, ?, ?, ?)",
        (run_id, _phase(metadata), metadata["kind"], _stored_path(metadata), metadata["sha256"]),
    )


def _uploaded_at(now) -> str:
    return runs._now(now).astimezone(dt.timezone.utc).isoformat(timespec="milliseconds")


def complete_run(saves, obj, *, now=None) -> int:
    run_id = _complete_run(saves, obj, now=now)

    _drop_live_run(obj["run_key"])
    with _LOCK, _database(saves) as connection, connection:
        connection.execute("DELETE FROM live_samples WHERE run_key = ?", (obj["run_key"],))
        ended = connection.execute(
            "SELECT job, main_job, ended_at, end_reason FROM runs WHERE run_key = ?", (obj["run_key"],),
        ).fetchone()
    if ended is not None:
        _remember_ended(*ended)
    return run_id


def _complete_run(saves, obj, *, now=None) -> int:
    run_key, files = _validate_complete(obj)
    with _LOCK:
        root = archive_dir(saves)
        _precheck_archive(root, files)
        with _database(saves) as connection:
            with connection:
                existing = _existing_run(connection, run_key, files)
            if existing is not None:
                return existing

            summary_metadata = next(item for item in files if item["kind"] == "summary")
            summary_body = _read_verified(root, summary_metadata)
            summary = _parse_summary(summary_body, summary_metadata["name"], run_key)
            csv_files = [item for item in files if item["kind"] == "csv"]
            if (
                len(csv_files) != len(summary["csv_files"])
                or {item["name"] for item in csv_files} != set(summary["csv_files"])
            ):
                raise ParseError(f"summary {summary_metadata['name']}: CSV files do not match")
            uploaded_at = _uploaded_at(now)
            snapshots = {
                phase: {
                    (item["path"], item["size"], item["sha256"])
                    for item in files
                    if item["kind"] == "snapshot" and item["phase"] == phase
                }
                for phase in ("start", "end")
            }
            var_dat_bodies = {}
            hses_var_bodies = {}
            manifest_errors = {}
            run_job = effective_job(summary["job"], summary["main_job"])

            with connection:
                row = connection.execute(
                    """INSERT INTO runs (
                        run_key, job, started_at, ended_at, end_reason, samples, arc_on_s,
                        summary, scales, scaling_confirmed, uploaded_at, runlog_run_id, link_source, main_job
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (run_key) DO NOTHING RETURNING id""",
                    (
                        run_key,
                        run_log_store._catalog_copy(summary["job"]),
                        summary["started_iso"],
                        summary["ended_iso"],
                        run_log_store._catalog_copy(summary["end_reason"]),
                        summary["samples"],
                        summary["arc_on_s"],
                        _json_text(summary["value"]),
                        _json_text(summary["scales"]),
                        summary["scaling_confirmed"],
                        uploaded_at,
                        None,
                        None,
                        (run_log_store._catalog_copy(summary["main_job"])
                         if summary["main_job"] is not None else None),
                    ),
                ).fetchone()
                if row is None:

                    return _existing_run(connection, run_key, files)
                run_id = row["id"]
                connection.execute("DELETE FROM live_samples WHERE run_key = ?", (run_key,))
                job_snapshots = {}
                for metadata in (item for item in files if item["kind"] != "csv"):
                    body = _read_verified(root, metadata)
                    _insert_file(connection, run_id, metadata, body)
                    if metadata["kind"] == "snapshot" and metadata["path"] == "DAT/VAR.DAT":
                        var_dat_bodies[metadata["phase"]] = body
                    if metadata["kind"] == "snapshot" and metadata["path"] == "HSES/VARS.json":
                        hses_var_bodies[metadata["phase"]] = body
                    if metadata["kind"] == "summary":
                        _parse_summary(body, metadata["name"], run_key)
                    elif metadata["kind"] == "start":
                        _parse_start(body, metadata, run_key, summary["job"])
                    elif metadata["kind"] == "manifest":
                        manifest_errors[metadata["phase"]] = _parse_manifest(
                            body, metadata, snapshots[metadata["phase"]])
                    elif (
                        metadata["kind"] == "snapshot"
                        and metadata["phase"] in ("start", "end")
                        and metadata["path"].upper().startswith("JOB/")
                        and metadata["path"].upper().endswith(".JBI")
                    ):
                        job_snapshots[(metadata["phase"], metadata["path"].upper())] = (body, metadata["name"])
                segments = None

                variable_message = None
                var_change_rows = None
                unavailable_ranges = []
                phases = {"start", "end"}
                if phases <= var_dat_bodies.keys():
                    try:
                        var_change_rows = var_fresh.var_changes(
                            var_dat_bodies["start"], var_dat_bodies["end"]
                        )
                    except Exception:
                        variable_message = ("var_dat", "could not decode DAT/VAR.DAT snapshots")
                elif phases <= hses_var_bodies.keys():
                    try:
                        var_change_rows, unavailable_ranges = var_fresh.var_changes_hses_detail(
                            hses_var_bodies["start"], hses_var_bodies["end"], manifest_errors
                        )
                    except Exception:
                        variable_message = (
                            "hses_vars", "could not decode HSES/VARS.json snapshots",
                        )
                elif (
                    ("start" in var_dat_bodies and "end" in hses_var_bodies)
                    or ("start" in hses_var_bodies and "end" in var_dat_bodies)
                ):
                    variable_message = (
                        "hses_vars", "start and end variable snapshots came from different sources",
                    )
                elif hses_var_bodies:
                    missing = next(phase for phase in ("start", "end") if phase not in hses_var_bodies)
                    variable_message = (
                        "hses_vars", f"missing {missing} HSES/VARS.json snapshot",
                    )
                elif var_dat_bodies:
                    missing = next(phase for phase in ("start", "end") if phase not in var_dat_bodies)
                    variable_message = ("var_dat", f"missing {missing} DAT/VAR.DAT snapshot")
                if var_change_rows is not None:
                    connection.executemany(
                        """INSERT INTO var_changes (
                            run_id, range_name, changed, new_values
                        ) VALUES (?, ?, ?, ?)""",
                        [
                            (run_id, range_name, changed, _json_text(new_values))
                            for range_name, changed, new_values in var_change_rows
                        ],
                    )

                state = {"seq": 0, "previous_t": None, "segments": segments, "jobs": {}}
                dropped_fragments = []
                by_name = {item["name"]: item for item in csv_files}
                for name in summary["csv_files"]:
                    metadata = by_name[name]
                    body = _read_verified(root, metadata)
                    _insert_file(connection, run_id, metadata, body)
                    if summary["recovered"] and not body:

                        dropped_fragments.append({"file": metadata["name"], "bytes": 0})
                        continue
                    ingest_body = body
                    trimmed_final_fragment = False
                    if summary["recovered"] and body and not body.endswith(b"\n"):
                        complete_bytes = body.rfind(b"\n") + 1
                        ingest_body = body[:complete_bytes]
                        if complete_bytes < len(body):
                            dropped_fragments.append(
                                {"file": metadata["name"], "bytes": len(body) - complete_bytes}
                            )
                        trimmed_final_fragment = True
                    if ingest_body or not trimmed_final_fragment:
                        _insert_csv(
                            connection, run_id, ingest_body, metadata, summary, state, run_job=run_job,
                        )
                connection.execute(
                    "UPDATE runs SET job_seen = ? WHERE id = ?",
                    (run_log_store._catalog_copy(_job_seen(state["jobs"], summary["job"])), run_id),
                )
                observed = recording_job_observations(connection, [run_id]).get(run_id, [])
                identity = resolve_recording_job(summary["job"], summary["main_job"], observed)
                segments = _recorded_segments(connection, run_id, summary["job"], identity, job_snapshots)
                runlog_run_id, link_source = _auto_link(
                    saves, summary, _stage2_identity(saves, summary, observed, job_snapshots) or identity)
                if runlog_run_id is not None:
                    connection.execute("UPDATE runs SET runlog_run_id = ?, link_source = ? WHERE id = ?",
                                       (runlog_run_id, link_source, run_id))
                server_ingest = {}
                if dropped_fragments:
                    server_ingest["dropped_fragments"] = dropped_fragments
                if variable_message is not None:
                    server_ingest[variable_message[0]] = variable_message[1]
                if unavailable_ranges:

                    server_ingest["hses_vars_unavailable"] = [
                        {"range": name, "reason": reason} for name, reason in unavailable_ranges]
                if server_ingest:
                    stored_summary = dict(summary["value"])
                    stored_summary["server_ingest"] = server_ingest
                    connection.execute(
                        "UPDATE runs SET summary = ? WHERE id = ?",
                        (_json_text(stored_summary), run_id),
                    )
                if segments is not None:
                    connection.executemany(
                        """INSERT INTO segments (
                            run_id, asf, aef, line_from, line_to, t_start, t_end, samples, arc_on_s
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        [
                            (
                                run_id,
                                segment["asf"],
                                segment["aef"],
                                segment["line_from"],
                                segment["line_to"],
                                segment["t_start"],
                                segment["t_end"],
                                segment["samples"],
                                segment["arc_on_s"],
                            )
                            for segment in segments
                        ],
                    )
                return run_id


def _validate_events(obj) -> tuple[str, int, bytes]:
    request = _exact_object(obj, frozenset({"date", "offset", "gzip_b64", "sha256"}))
    date = request["date"]
    if not isinstance(date, str) or _DATE_RE.fullmatch(date) is None:
        raise InvalidRequest("invalid event date")
    try:
        dt.date.fromisoformat(date)
    except ValueError as exc:
        raise InvalidRequest("invalid event date") from exc
    offset = request["offset"]
    if type(offset) is not int or offset < 0:
        raise InvalidRequest("invalid event offset")
    digest = _sha256(request["sha256"])
    encoded = request["gzip_b64"]
    if not isinstance(encoded, str):
        raise InvalidRequest("invalid encoded events")
    if len(encoded) > MAX_BODY:
        raise TooLarge("encoded events are too large")
    body = _gunzip(encoded, MAX_EVENTS_CHUNK)
    if not body or not body.endswith(b"\n"):
        raise InvalidRequest("event chunk must end with a newline")
    if hashlib.sha256(body).hexdigest() != digest:
        raise InvalidRequest("event chunk integrity check failed")
    return date, offset, body


def _event_time(value) -> str | None:
    try:
        moment = dt.datetime.fromisoformat(value)
        if moment.utcoffset() is None:
            return None
        return moment.astimezone(dt.timezone.utc).isoformat(timespec="milliseconds")
    except (AttributeError, OverflowError, ValueError):
        return None


def _event_row(date: str, offset: int, line_no: int, line: bytes) -> tuple:
    raw = line[:-1] if line.endswith(b"\n") else line
    try:
        detail = parse_json(raw)
    except ValueError:
        detail = None
    if isinstance(detail, dict) and isinstance(detail.get("time"), str) and isinstance(detail.get("event"), str):
        event = run_log_store._catalog_copy(detail["event"])
        at = _event_time(detail["time"])
        job = detail.get("job") if isinstance(detail.get("job"), str) else None
        run_key = detail.get("run_key")
        if not isinstance(run_key, str) or _RUN_KEY_RE.fullmatch(run_key) is None:
            run_key = None
    else:
        event = "unparsed"
        at = job = run_key = None
        detail = {"raw": raw.decode("utf-8", errors="replace")}
    return (
        date,
        offset,
        line_no,
        at,
        event,
        run_log_store._catalog_copy(job),
        run_key,
        _json_text(detail),
    )


def _ingest_events(saves, date: str, source) -> int:
    with _database(saves) as connection, connection:
        batch = []
        offset = 0
        batch_bytes = 0
        line_no = 0
        while True:
            line = source.readline(min(MAX_EVENTS_CHUNK, MAX_EVENTS_DAY - offset) + 1)
            if not line:
                break
            if len(line) > MAX_EVENTS_CHUNK or offset + len(line) > MAX_EVENTS_DAY:
                raise ArchiveUnavailable("event archive size limit")
            if not line.endswith(b"\n"):
                break
            line_no += 1
            batch.append(_event_row(date, offset, line_no, line))
            offset += len(line)
            batch_bytes += len(line)
            if len(batch) >= 5000 or batch_bytes >= 1024 * 1024:
                connection.executemany(
                    """INSERT INTO events (date, byte_offset, line_no, at, event, job, run_key, detail)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (date, byte_offset, line_no) DO NOTHING""",
                    batch,
                )
                batch.clear()
                batch_bytes = 0
        if batch:
            connection.executemany(
                """INSERT INTO events (date, byte_offset, line_no, at, event, job, run_key, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (date, byte_offset, line_no) DO NOTHING""",
                batch,
            )
        row = connection.execute("SELECT count(*) AS total FROM events WHERE date = ?", (date,)).fetchone()
        return row["total"]


def _events_path(root: Path, date: str) -> Path:
    try:
        directory = root / "events"
        _secure_directory(directory)
        path = directory / f"{date}.jsonl"
        _no_links(path)
        if not _inside(root, path.parent):
            raise ValueError("event path escapes its root")
        return path
    except (OSError, ValueError) as exc:
        raise ArchiveUnavailable("cell arc archive is unavailable") from exc


@contextmanager
def _read_day(path: Path):
    with ExitStack() as stack:
        try:
            pair = stack.enter_context(_archive_reader(path, MAX_EVENTS_DAY))
        except FileNotFoundError:
            pair = stack.enter_context(io.BytesIO()), None
        except (OSError, ValueError) as exc:
            raise ArchiveUnavailable("cell arc archive is unavailable") from exc
        yield pair


def _append_events(path: Path, expected_size: int, body: bytes) -> None:
    try:
        with _pinned_directory(path.parent) as directory_fd:
            descriptor = _open_at(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, directory_fd)
            try:
                info = _regular_file(descriptor, MAX_EVENTS_DAY)
                if info.st_size != expected_size:
                    raise OSError("event archive changed before append")
                view = memoryview(body)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise OSError("short event archive write")
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            if directory_fd is not None:
                os.fsync(directory_fd)
    except (OSError, ValueError) as exc:
        raise ArchiveUnavailable("cell arc archive is unavailable") from exc


def store_events(saves, obj) -> dict:
    with _LOCK:
        date, requested_offset, chunk = _validate_events(obj)
        root = archive_dir(saves)
        path = _events_path(root, date)
        with _read_day(path) as (source, info):
            current = 0 if info is None else info.st_size
            if requested_offset != current:
                try:
                    _ingest_events(saves, date, source)
                except OSError:
                    pass
                raise Conflict("offset mismatch", {"expected_offset": current})
        if current + len(chunk) > MAX_EVENTS_DAY:
            raise TooLarge("event day is too large")
        _append_events(path, current, chunk)
        with _read_day(path) as (source, info):
            if info is None or info.st_size != current + len(chunk):
                raise ArchiveUnavailable("event archive changed after append")
            lines = _ingest_events(saves, date, source)
            return {"offset": info.st_size, "lines": lines}


MAX_VERSIONS = 512
_VERSION_KEYS = frozenset({"path", "sha256", "size", "first_seen", "last_seen", "gzip_b64"})
_VERSION_CAPS = {"CND": 4 * 1024 * 1024, "JOB": 16 * 1024 * 1024, "DAT": 256 * 1024}


def _version_path(value) -> str:
    if not isinstance(value, str) or value.count("/") != 1:
        raise InvalidRequest("invalid version path")
    if value == "DAT/VAR.DAT":
        return value
    folder, name = value.split("/")
    _name(name)
    if folder == "CND" and name.casefold() != "var.dat":
        return value
    if folder == "JOB" and re.fullmatch(r"[A-Za-z0-9_-]{1,32}\.JBI", name):
        return value
    raise InvalidRequest("invalid version path")


def _validate_versions(obj) -> list[dict]:
    request = _exact_object(obj, frozenset({"versions"}))
    versions = request["versions"]
    if not isinstance(versions, list) or not 1 <= len(versions) <= MAX_VERSIONS:
        raise InvalidRequest("invalid version list")
    result = []
    total = 0
    for value in versions:
        item = _exact_object(value, _VERSION_KEYS)
        path = _version_path(item["path"])
        digest = _sha256(item["sha256"])
        first, first_iso = _parse_time(item["first_seen"], "version", path, "first seen")
        last, last_iso = _parse_time(item["last_seen"], "version", path, "last seen")
        if last < first:
            raise InvalidRequest("last seen is before first seen")
        encoded = item["gzip_b64"]
        size = item["size"]
        if encoded is None:
            if size is not None:
                raise InvalidRequest("a last-seen update carries no size")
        else:
            cap = _VERSION_CAPS[path.split("/", 1)[0]]
            if not isinstance(encoded, str) or type(size) is not int or size < 0:
                raise InvalidRequest("invalid version file")
            if size > cap:
                raise TooLarge("version file is too large")
            total += size
            if total > MAX_BODY:
                raise TooLarge("versions are too large")
        result.append({
            "path": path, "sha256": digest, "size": size, "first_seen": first_iso,
            "last_seen": last_iso, "gzip_b64": encoded,
        })
    return result


def store_versions(saves, obj, *, now=None) -> dict:

    try:
        versions = _validate_versions(obj)
    except ParseError as exc:
        raise InvalidRequest(str(exc)) from exc
    stored = updated = 0
    missing = []
    uploaded_at = _uploaded_at(now)
    with _LOCK, _database(saves) as connection, connection:
        for item in versions:
            row = connection.execute(
                "SELECT sha256 FROM controller_file_versions WHERE path = ? AND first_seen = ?",
                (item["path"], item["first_seen"]),
            ).fetchone()
            if row is not None and row["sha256"] != item["sha256"]:
                raise Conflict("a different version is already stored for that time")
            if item["gzip_b64"] is not None:
                body = _gunzip(item["gzip_b64"], _VERSION_CAPS[item["path"].split("/", 1)[0]])
                if len(body) != item["size"] or hashlib.sha256(body).hexdigest() != item["sha256"]:
                    raise InvalidRequest("version integrity check failed")
                connection.execute(
                    "INSERT INTO files (sha256, size, content) VALUES (?, ?, ?) ON CONFLICT (sha256) DO NOTHING",
                    (item["sha256"], item["size"], body),
                )
                if row is None:
                    connection.execute(
                        """INSERT INTO controller_file_versions (
                            path, sha256, size, first_seen, last_seen, uploaded_at
                        ) VALUES (?, ?, ?, ?, ?, ?)""",
                        (item["path"], item["sha256"], item["size"], item["first_seen"],
                         item["last_seen"], uploaded_at),
                    )
                    stored += 1
                    continue
            elif row is None:
                missing.append({"path": item["path"], "first_seen": item["first_seen"]})
                continue
            connection.execute(
                """UPDATE controller_file_versions SET last_seen = ?
                WHERE path = ? AND first_seen = ? AND last_seen < ?""",
                (item["last_seen"], item["path"], item["first_seen"], item["last_seen"]),
            )
            updated += 1
    return {"stored": stored, "updated": updated, "missing": missing}


def _iso_text(value) -> str:
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc).isoformat(timespec="milliseconds")
    return value


def run_versions(saves, run_id: int) -> dict:


    with _database(saves) as connection:
        rows = connection.execute(
            """SELECT path, sha256, first_seen, last_seen, previous_sha256, changed_during_run
            FROM run_file_versions WHERE run_id = ? ORDER BY path, first_seen""",
            (run_id,),
        ).fetchall()
    files = {}
    for row in rows:
        files.setdefault(row["path"], []).append({
            "sha256": row["sha256"],
            "first_seen": _iso_text(row["first_seen"]),
            "last_seen": _iso_text(row["last_seen"]),
            "previous_sha256": row["previous_sha256"],
            "changed_during_run": bool(row["changed_during_run"]),
        })
    changed = sorted(path for path, items in files.items() if any(item["changed_during_run"] for item in items))
    return {"files": files, "changed": changed}


def sample_versions(saves, run_id: int, path: str) -> list[tuple[int, str | None]]:

    with _database(saves) as connection:
        samples = connection.execute(
            "SELECT seq, at FROM samples WHERE run_id = ? ORDER BY seq", (run_id,),
        ).fetchall()
        versions = connection.execute(
            "SELECT sha256, first_seen FROM controller_file_versions WHERE path = ? ORDER BY first_seen",
            (path,),
        ).fetchall()
    starts = [_iso_text(row["first_seen"]) for row in versions]
    result = []
    for sample in samples:
        index = bisect_right(starts, _iso_text(sample["at"])) - 1
        result.append((sample["seq"], versions[index]["sha256"] if index >= 0 else None))
    return result


LIVE_MAX_BODY = 256 * 1024
LIVE_MAX_ROWS = 5000
LIVE_WINDOW_S = 600.0
LIVE_MEMORY_ROWS = 6000
LIVE_REPLY_ROWS = 1200
LIVE_QUIET_S = 10.0
LIVE_IDLE_S = 120.0
LIVE_RUNS_KEPT = 2
_LIVE_KEYS = frozenset({"run_key", "job", "started", "from_seq", "rows", "ended"})
_LIVE_INSERT = """INSERT INTO live_samples (
    run_key, seq, received_at, t_s, job, line, running, servo, alarm, arc_on,
    cmd_amps, cmd_volts, cmd_wfs, cmd_job, fb_amps, fb_volts, fb_wfs,
    fb_motor_amps, robot_speed, robot_speed_type, torch_ang1, torch_ang2,
    travel_ang1, travel_ang2, down_ang1, down_ang2, err_code,
    r1_s, r1_l, r1_u, r1_r, r1_b, r1_t, s1
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
          ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (run_key, seq) DO NOTHING"""

_LIVE_FIELDS = ("seq", "t_s", "line", "arc_on", "alarm", "cmd_volts", "cmd_wfs", "cmd_amps", "fb_volts",
                "fb_wfs", "fb_amps", "fb_motor_amps", "robot_speed", "err_code", *POSITION_COLUMNS, "job")
_LIVE_LOCK = threading.Lock()
_LIVE_RUNS: dict[str, dict] = {}


_LIVE_LAST: dict | None = None
_live_clock = time.monotonic


def _live_row(cells, seq: int) -> dict:
    name = f"live row {seq}"
    if (
        not isinstance(cells, list)
        or len(cells) not in (len(LEGACY_CSV_COLUMNS), len(CSV_COLUMNS))
        or not all(isinstance(c, str) for c in cells)
    ):
        raise InvalidRequest(f"{name}: wrong columns")
    try:
        elapsed = float(cells[0])
        valid = len(cells[0]) <= 32 and math.isfinite(elapsed) and 0 <= elapsed <= 10 ** 7
    except (OverflowError, ValueError):
        valid = False
    if not valid or len(cells[1]) > 64:
        raise InvalidRequest(f"{name}: bad time or job")
    try:
        line = None if cells[2] == "" else _bounded_integer(cells[2], 99999, name, 0, "bad line")
        registers = [
            _bounded_integer(value, 65535, name, 0, "bad register")
            for value in cells[6:_ARC_ON_INDEX]
        ]
        positions = (
            [_position(value, name, 0) for value in cells[len(LEGACY_CSV_COLUMNS):]]
            if len(cells) == len(CSV_COLUMNS) else [None] * len(POSITION_COLUMNS)
        )
    except ParseError as exc:
        raise InvalidRequest(str(exc)) from exc
    flags = []
    for value in (cells[3], cells[4], cells[5], cells[_ARC_ON_INDEX]):
        if value not in {"0", "1"}:
            raise InvalidRequest(f"{name}: bad state flag")
        flags.append(int(value))
    row = {"seq": seq, "t_s": elapsed, "job": run_log_store._catalog_copy(cells[1]), "line": line,
           "running": flags[0], "servo": flags[1], "alarm": flags[2], "arc_on": flags[3]}
    row.update(zip(REGISTER_CHANNELS, registers, strict=True))
    row.update(zip(POSITION_COLUMNS, positions, strict=True))
    return row


def _validate_live(obj) -> dict:
    if not isinstance(obj, dict) or not {"run_key", "job", "from_seq", "rows"} <= set(obj) <= _LIVE_KEYS:
        raise InvalidRequest("invalid request fields")
    run_key = _run_key(obj["run_key"])
    job = obj["job"]
    started = obj.get("started")
    ended = obj.get("ended", False)
    from_seq = obj["from_seq"]
    rows = obj["rows"]
    if not isinstance(job, str) or len(job) > 64:
        raise InvalidRequest("invalid job")
    if started is not None:
        try:
            _, started = _parse_time(started, "live", run_key, "start")
        except ParseError as exc:
            raise InvalidRequest(str(exc)) from exc
    if type(ended) is not bool or type(from_seq) is not int or not 0 <= from_seq <= 2 ** 53:
        raise InvalidRequest("invalid live position")
    if not isinstance(rows, list) or len(rows) > LIVE_MAX_ROWS:
        raise InvalidRequest("invalid live rows")
    parsed = [_live_row(cells, from_seq + index) for index, cells in enumerate(rows)]
    if any(later["t_s"] < earlier["t_s"] for earlier, later in zip(parsed, parsed[1:])):
        raise InvalidRequest("live rows went back in time")
    return {"run_key": run_key, "job": run_log_store._catalog_copy(job), "started": started,
            "ended": ended, "rows": parsed}


def _remember_ended(job, main_job, ended_at, end_reason) -> None:
    global _LIVE_LAST
    if not isinstance(ended_at, str):
        return
    with _LIVE_LOCK:

        if _LIVE_LAST is not None and _LIVE_LAST["ended_at"] > ended_at:
            return
        _LIVE_LAST = {"job": effective_job(job, main_job), "ended_at": ended_at,
                      "end_reason": end_reason if isinstance(end_reason, str) else None}


def _drop_live_run(run_key: str) -> None:
    with _LIVE_LOCK:
        _LIVE_RUNS.pop(run_key, None)


def _remember_live(request: dict, moment: float) -> None:
    with _LIVE_LOCK:
        run = _LIVE_RUNS.get(request["run_key"])
        if run is None:
            run = {"run_key": request["run_key"], "job": request["job"], "started": request["started"],
                   "rows": [], "ended": False, "opened": moment}
            _LIVE_RUNS[request["run_key"]] = run

            for stale in sorted(_LIVE_RUNS.values(), key=lambda item: item["opened"])[:-LIVE_RUNS_KEPT]:
                _LIVE_RUNS.pop(stale["run_key"], None)
        last = run["rows"][-1][0] if run["rows"] else -1
        run["rows"].extend(
            tuple(row[key] for key in _LIVE_FIELDS) for row in request["rows"] if row["seq"] > last
        )
        if run["rows"]:
            newest = run["rows"][-1][1]
            run["rows"] = [row for row in run["rows"][-LIVE_MEMORY_ROWS:] if row[1] >= newest - LIVE_WINDOW_S]
        run["job"] = run["job"] or request["job"]
        run["started"] = run["started"] or request["started"]
        run["ended"] = run["ended"] or request["ended"]
        run["pushed"] = moment


def store_live(saves, obj, *, now=None) -> dict:

    request = _validate_live(obj)
    moment = _live_clock() if now is None else now
    received = _uploaded_at(None)
    with _LOCK:
        with _database(saves) as connection, connection:
            final = connection.execute(
                "SELECT 1 FROM runs WHERE run_key = ?", (request["run_key"],),
            ).fetchone() is not None
            if not final and request["rows"]:
                connection.executemany(_LIVE_INSERT, [
                    (request["run_key"], row["seq"], received, row["t_s"], row["job"], row["line"],
                     row["running"], row["servo"], row["alarm"], row["arc_on"],
                     *(row[name] for name in REGISTER_CHANNELS),
                     *(row[name] for name in POSITION_COLUMNS))
                    for row in request["rows"]
                ])
        if final:
            _drop_live_run(request["run_key"])
            return {"final": True, "accepted": 0}
        _remember_live(request, moment)
    return {"final": False, "accepted": len(request["rows"])}


def live_view(after: int = -1, *, now=None) -> dict:

    moment = _live_clock() if now is None else now
    with _LIVE_LOCK:
        runs_now = sorted(_LIVE_RUNS.values(), key=lambda item: item["opened"])
        run = runs_now[-1] if runs_now else None
        if run is None or run["ended"] or moment - run["pushed"] >= LIVE_IDLE_S:
            last_run = dict(_LIVE_LAST) if _LIVE_LAST is not None else None


            newer = (run is not None and last_run is not None and isinstance(run["started"], str)
                     and last_run["ended_at"] >= run["started"])
            if run is not None and not newer:
                last_run = {"job": run["job"], "ended_at": None, "end_reason": None, "pending": True,
                            "ended": bool(run["ended"])}
            return {"state": "idle", "run": None, "rows": [], "last_seq": None, "last_run": last_run}
        rows = [row for row in run["rows"] if row[0] > after][-LIVE_REPLY_ROWS:]
        latest = dict(zip(_LIVE_FIELDS, run["rows"][-1], strict=True)) if run["rows"] else None
        return {
            "state": "quiet" if moment - run["pushed"] >= LIVE_QUIET_S else "running",
            "run": {
                "run_key": run["run_key"],
                "job": run["job"],
                "current_job": latest["job"] if latest else run["job"],
                "started": run["started"],
                "line": latest["line"] if latest else None,
                "arc_on": bool(latest["arc_on"]) if latest else None,
                "elapsed_s": latest["t_s"] if latest else 0.0,
                "pushed_age_s": round(moment - run["pushed"], 1),
            },
            "rows": [dict(zip(_LIVE_FIELDS, row, strict=True)) for row in rows],
            "last_seq": latest["seq"] if latest else None,
        }
