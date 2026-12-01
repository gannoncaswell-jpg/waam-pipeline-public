import argparse
import base64
import binascii
import datetime as dt
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time

from . import pvar_map, runs, var_dat
from .job_archive import safe_read, safe_read_stat


KEY_FILE = ".waam-cell-key"
DIRNAME = "_cell"
CONTEXT = "waam-cell-v1"
TIME_WINDOW_S = 120
NONCE_TTL_S = 600

NONCE_CAP = 16384
MAX_NONCE_CAP = 65536
ONLINE_S = 45
MAX_BODY = 64 * 1024
FETCH_FILES = {"VAR.DAT": "DAT/VAR.DAT"}
FETCH_TTL_S = 600
MAX_FETCH_BYTES = 256 * 1024
MAX_FETCHED_BODY = 512 * 1024
ID_RE = re.compile(r"[0-9a-f]{32}")
NAME_RE = re.compile(r"[A-Z0-9][A-Z0-9_-]{0,31}")
STATES = ("pending", "claimed", "uploaded", "refused", "failed", "cancelled")


STAGE2_UPLOADS = ({"kind": "master"}, {"kind": "cycle"})

SEND_KINDS = frozenset(("WELD-JOB", "CYCLE-JOB", "STAGE2-MASTER", "PLATE-SENSE-JOB", "LAYER-TOUCH-JOB",
                        "REINDEX-TOUCH-JOB", "REINDEX-JOB"))
FETCH_STATES = ("pending", "claimed", "done", "failed", "expired")
CONTROLLER_LINK_STATES = frozenset({"ok", "off", "no_login", "error"})
WATCH_STATES = frozenset({"off", "paused", "waiting", "watching"})
CONTROLLER_OFF_TEXT = "Can't reach the controller. Is it on?"
DEFAULT_KEY_PATH = Path(__file__).resolve().parents[2] / KEY_FILE

_HEX_64_RE = re.compile(r"[0-9a-f]{64}")
_KEY_HEX_RE = re.compile(rb"[0-9a-fA-F]{64}")
_TIME_RE = re.compile(r"[0-9]{1,12}")
_LOCK = threading.RLock()
_KEY_LOCK = threading.Lock()


class NotConfigured(Exception):
    pass


class KeyUnavailable(Exception):
    pass


class NotFound(LookupError):
    pass


class Conflict(Exception):
    pass


class FetchIntegrityError(OSError):
    pass


def controller_no_login_text(since: str) -> str:
    try:
        parsed = dt.datetime.fromisoformat(since)
        hour = parsed.hour % 12 or 12
        clock_text = f"{hour}:{parsed.minute:02d} {'AM' if parsed.hour < 12 else 'PM'}"
    except (TypeError, ValueError):
        clock_text = "an unknown time"
    return (
        "The controller's file link is stuck: it answers but won't log in "
        f"(since {clock_text}). If no other computer is using the controller's FTP, "
        "turn the controller off and on."
    )


def _clock() -> float:
    return time.time()


def key_id(key: bytes) -> str:
    return hashlib.sha256(b"waam-cell-key-id:" + key).hexdigest()[:12]


def load_key(path) -> bytes:
    path = Path(path).absolute()
    try:
        runs._no_links(path)
        body, info = safe_read_stat(path, 256)
    except FileNotFoundError:
        raise NotConfigured(f"The cell key {path.name} is missing.") from None
    except (OSError, ValueError) as exc:
        raise KeyUnavailable(f"The cell key {path.name} cannot be read ({type(exc).__name__}).") from None
    if os.name == "posix" and info.st_mode & 0o077:
        raise KeyUnavailable(f"The cell key {path.name} must have mode 0600.")
    stripped = body.strip()
    if not _KEY_HEX_RE.fullmatch(stripped):
        raise KeyUnavailable(f"The cell key {path.name} is damaged.")
    return bytes.fromhex(stripped.decode("ascii"))


def _fsync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def create_key(path) -> tuple[bytes, bool]:
    path = Path(path).absolute()
    with _KEY_LOCK:
        try:
            return load_key(path), False
        except NotConfigured:
            pass

        key = secrets.token_bytes(32)
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=path.name + ".pending-", dir=path.parent)
            with os.fdopen(fd, "wb") as output:
                os.chmod(temporary, 0o600)
                output.write(key.hex().encode("ascii") + b"\n")
                output.flush()
                os.fsync(output.fileno())
            try:

                os.link(temporary, path)
            except FileExistsError:
                os.unlink(temporary)
                temporary = None
                return load_key(path), False
            os.unlink(temporary)
            temporary = None
            _fsync_directory(path.parent)
            return key, True
        except (NotConfigured, KeyUnavailable):
            raise
        except OSError as exc:
            raise KeyUnavailable(f"The cell key {path.name} could not be created ({type(exc).__name__}).") from None
        finally:
            if temporary is not None and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass


def message(method, path, time_s, nonce, body: bytes) -> bytes:
    digest = hashlib.sha256(body).hexdigest()
    return f"{CONTEXT}\n{method.upper()}\n{path}\n{time_s}\n{nonce}\n{digest}".encode("utf-8")


def sign(key: bytes, method, path, time_s, nonce, body: bytes) -> str:
    return hmac.new(key, message(method, path, time_s, nonce, body), hashlib.sha256).hexdigest()


class NonceCapacityUnavailable(RuntimeError):
    pass


def _nonce_capacity() -> int:
    raw = os.environ.get("WAAM_CELL_NONCE_CAPACITY", str(NONCE_CAP))
    if not re.fullmatch(r"[0-9]{1,5}", raw) or not 4096 <= int(raw) <= MAX_NONCE_CAP:
        raise ValueError("WAAM_CELL_NONCE_CAPACITY must be an integer from 4096 to 65536")
    return int(raw)


class NonceCache:
    def __init__(self, ttl=NONCE_TTL_S, cap=None, *, path=None):
        cap = _nonce_capacity() if cap is None else cap
        if type(cap) is not int or not 1 <= cap <= MAX_NONCE_CAP:
            raise ValueError("invalid nonce cache capacity")
        self.ttl = ttl
        self.cap = cap
        self.path = None if path is None else Path(path)
        self._entries: dict[str, float] = {}
        self._latest = None
        self._lock = threading.Lock() if path is None else _LOCK

    def add(self, nonce, now) -> bool:
        now = _moment(now)
        with self._lock:
            entries, latest = self._entries, self._latest
            if self.path is not None:
                runs._no_links(self.path)
                try:
                    stored = parse_json(safe_read(self.path, MAX_NONCE_CAP * 128))
                except FileNotFoundError:
                    entries, latest = {}, None
                else:
                    latest = None if stored.get("latest") is None else _moment(stored["latest"])
                    entries = stored.get("entries")
                    if latest is None or not isinstance(entries, dict) or len(entries) > MAX_NONCE_CAP:
                        raise ValueError("invalid nonce store")
                    for value, seen in entries.items():
                        if not ID_RE.fullmatch(value) or seen is None or _moment(seen) > latest:
                            raise ValueError("invalid nonce store")

            if latest is not None and now < latest - TIME_WINDOW_S:
                return False
            entries = {value: seen for value, seen in entries.items() if now - seen < self.ttl}
            if nonce in entries:
                return False


            if len(entries) >= self.cap:
                raise NonceCapacityUnavailable("cell authentication replay cache is full")
            entries[nonce] = now
            latest = now if latest is None else max(latest, now)
            if self.path is not None:

                runs._atomic(self.path, _json({"latest": latest, "entries": entries}))
                _fsync_directory(self.path.parent)
                _fsync_directory(self.path.parent.parent)
            self._entries, self._latest = entries, latest
            return True

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._latest = None


NONCES = NonceCache()


def _header(headers, name):
    try:
        get_all = getattr(headers, "get_all", None)
        if callable(get_all):
            values = get_all(name)
            values = [] if values is None else list(values)
        else:
            values = [value for key, value in headers.items()
                      if isinstance(key, str) and key.lower() == name.lower()]
    except (AttributeError, TypeError, ValueError):
        return None
    if len(values) != 1 or not isinstance(values[0], str):
        return None
    return values[0]


def _auth_headers(headers, *, now=None):
    timestamp = _header(headers, "X-Waam-Cell-Time")
    nonce = _header(headers, "X-Waam-Cell-Nonce")
    signature = _header(headers, "X-Waam-Cell-Sig")
    if timestamp is None or nonce is None or signature is None:
        return None
    if not _TIME_RE.fullmatch(timestamp):
        return None
    try:
        moment = _moment(now)
        if abs(moment - int(timestamp)) > TIME_WINDOW_S:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    if not ID_RE.fullmatch(nonce):
        return None
    if not _HEX_64_RE.fullmatch(signature):
        return None
    return timestamp, nonce, signature, moment


def verify(key, method, path, headers, body, *, now=None, nonces=None) -> bool:

    auth = _auth_headers(headers, now=now)
    if auth is None:
        return False
    timestamp, nonce, signature, moment = auth
    try:
        expected = sign(key, method, path, timestamp, nonce, body)
    except (AttributeError, TypeError, ValueError):
        return False
    if not hmac.compare_digest(signature, expected):
        return False
    cache = NONCES if nonces is None else nonces
    try:
        return bool(cache.add(nonce, moment))
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return False


def _reject_constant(_value):
    raise ValueError("non-finite JSON number")


def _finite_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("non-finite JSON number")
    return parsed


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


MAX_JSON_DEPTH = 32


def _check_depth(text: str) -> None:


    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("JSON nested too deeply")
        elif char in "]}":
            depth -= 1


def parse_json(body: bytes) -> dict:
    try:
        text = body.decode("utf-8", "strict")
        _check_depth(text)
        value = json.loads(text, parse_constant=_reject_constant,
                           parse_float=_finite_float, object_pairs_hook=_unique_object)
    except Exception as exc:
        raise ValueError("invalid JSON object") from exc
    if not isinstance(value, dict):
        raise ValueError("JSON body must be an object")
    return value


def _moment(now) -> float:
    value = _clock() if now is None else now
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("invalid time")
    return float(value)


def _iso(value: float) -> str:
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat(timespec="seconds")


def _json(value) -> bytes:
    try:
        return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid cell metadata") from exc


def _root(saves) -> Path:
    path = Path(saves).absolute() / DIRNAME
    runs._no_links(path)
    return path


def _valid_id(job_id) -> None:
    if not isinstance(job_id, str) or not ID_RE.fullmatch(job_id):
        raise ValueError("invalid job id")


def _job_path(root: Path, job_id: str, suffix: str) -> Path:
    _valid_id(job_id)
    return root / "jobs" / f"{job_id}{suffix}"


def _valid_job(record, expected_id=None) -> bool:
    if not isinstance(record, dict) or record.get("v") != 1:
        return False
    job_id = record.get("id")
    if not isinstance(job_id, str) or not ID_RE.fullmatch(job_id) or (expected_id and job_id != expected_id):
        return False
    if type(record.get("seq")) is not int or record["seq"] < 1:
        return False
    if not isinstance(record.get("name"), str) or not NAME_RE.fullmatch(record["name"]):
        return False
    if record.get("state") not in STATES:
        return False
    try:
        runs._workspace(record.get("workspace"))
        runs._run_id(record.get("run"))
    except ValueError:
        return False
    if not isinstance(record.get("run_file"), str):
        return False
    if not isinstance(record.get("sha256"), str) or not _HEX_64_RE.fullmatch(record["sha256"]):
        return False
    if type(record.get("size")) is not int or record["size"] < 0:
        return False
    if not isinstance(record.get("by"), str) or not isinstance(record.get("created"), str):
        return False
    for key in ("claimed_at", "finished_at", "cancelled_at"):
        if record.get(key) is not None and not isinstance(record.get(key), str):
            return False
    if record.get("cancelled_by") is not None and not isinstance(record.get("cancelled_by"), str):
        return False
    if "stage2" in record and record["stage2"] not in STAGE2_UPLOADS:
        return False
    return record.get("result") is None or isinstance(record.get("result"), dict)


def _read_job_file(path: Path):
    if not ID_RE.fullmatch(path.stem):
        return None
    try:
        record = parse_json(safe_read(path, runs.MAX_FILE_BYTES))
    except (OSError, ValueError):
        return None
    return record if _valid_job(record, path.stem) else None


def _jobs_unlocked(root: Path, *, fail_closed=False) -> list[dict]:
    directory = root / "jobs"
    runs._no_links(directory)
    if not directory.exists():
        return []
    if not directory.is_dir():
        raise ValueError("invalid cell job store")
    records = []
    for path in directory.iterdir():
        if path.suffix == ".json":
            record = _read_job_file(path)
            if record is None:
                if fail_closed:
                    raise ValueError(f"cell job store has an unreadable record {path.name}")
                continue
            records.append(record)
    records.sort(key=lambda item: item["seq"])
    return records


def _read_job(root: Path, job_id: str):
    path = _job_path(root, job_id, ".json")
    return _read_job_file(path)


def _write_job(root: Path, record: dict) -> None:
    path = _job_path(root, record["id"], ".json")
    runs._atomic(path, _json(record))

    _fsync_directory(path.parent)


def jobs(saves, workspace=None) -> list[dict]:
    if workspace is not None:
        runs._workspace(workspace)
    root = _root(saves)
    with _LOCK:
        records = _jobs_unlocked(root)
        return records if workspace is None else [item for item in records if item["workspace"] == workspace]


def queued_names(saves) -> frozenset[str]:
    root = _root(saves)
    with _LOCK:
        return frozenset(item["name"] for item in _jobs_unlocked(root, fail_closed=True))


def queue(saves, *, workspace, run, run_file, name, body: bytes, sha256, by, now=None, stage2=None) -> dict:
    runs._workspace(workspace)
    if stage2 is not None and stage2 not in STAGE2_UPLOADS:
        raise ValueError("invalid Stage 2 upload kind")
    runs._run_id(run)
    if not isinstance(run_file, str):
        raise ValueError("invalid run file")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError("invalid job name")
    if not isinstance(body, bytes) or len(body) > runs.MAX_FILE_BYTES:
        raise ValueError("invalid job bytes")
    digest = hashlib.sha256(body).hexdigest()
    if not isinstance(sha256, str) or digest != sha256:
        raise ValueError("job sha256 does not match")
    if not isinstance(by, str):
        raise ValueError("invalid actor")
    moment = _moment(now)
    root = _root(saves)
    with _LOCK:
        existing = _jobs_unlocked(root, fail_closed=True)
        if name in {item["name"] for item in existing}:
            raise Conflict("job name is already queued")
        sequence = 1 + max((item["seq"] for item in existing), default=0)
        while True:
            job_id = secrets.token_hex(16)
            if not _job_path(root, job_id, ".json").exists() and not _job_path(root, job_id, ".JBI").exists():
                break
        record = {
            "v": 1,
            "id": job_id,
            "seq": sequence,
            "name": name,
            "state": "pending",
            "workspace": workspace,
            "run": run,
            "run_file": run_file,
            "sha256": digest,
            "size": len(body),
            "by": by,
            "created": _iso(moment),
            "claimed_at": None,
            "finished_at": None,
            "cancelled_at": None,
            "cancelled_by": None,
            "result": None,
            **({} if stage2 is None else {"stage2": dict(stage2)}),
        }
        runs._atomic(_job_path(root, job_id, ".JBI"), body)
        _write_job(root, record)
        _fsync_directory(root)
        _fsync_directory(root.parent)
        return record


def _fetch_path(root: Path, fetch_id: str, suffix: str) -> Path:
    if not isinstance(fetch_id, str) or not ID_RE.fullmatch(fetch_id):
        raise ValueError("invalid fetch id")
    return root / "fetch" / f"{fetch_id}{suffix}"


def valid_touch_count(count):
    return type(count) is int and 1 <= count <= pvar_map.size("layer_sense")


def _valid_fetch(record, expected_id=None) -> bool:
    if not isinstance(record, dict) or record.get("v") != 1:
        return False
    fetch_id = record.get("id")
    if not isinstance(fetch_id, str) or not ID_RE.fullmatch(fetch_id) \
            or (expected_id and fetch_id != expected_id):
        return False
    if type(record.get("seq")) is not int or record["seq"] < 1:
        return False
    file = record.get("file")
    if not isinstance(file, str) or file not in FETCH_FILES or record.get("path") != FETCH_FILES[file]:
        return False
    state = record.get("state")
    if state not in FETCH_STATES:
        return False
    try:
        runs._workspace(record.get("workspace"))
    except ValueError:
        return False
    if not isinstance(record.get("by"), str) or not isinstance(record.get("created"), str):
        return False
    created_s = record.get("created_s")
    if isinstance(created_s, bool) or not isinstance(created_s, (int, float)) \
            or not math.isfinite(created_s):
        return False
    for key in ("claimed_at", "finished_at", "detail"):
        if record.get(key) is not None and not isinstance(record.get(key), str):
            return False
    digest = record.get("sha256")
    size = record.get("size")
    if digest is not None and (not isinstance(digest, str) or not _HEX_64_RE.fullmatch(digest)):
        return False
    if size is not None and (type(size) is not int or not 0 <= size <= MAX_FETCH_BYTES):
        return False
    source_present = "source" in record
    elapsed_present = "elapsed_ms" in record
    source = record.get("source")
    elapsed_ms = record.get("elapsed_ms")
    if source_present and source not in ("ftp", "hses"):
        return False
    if "hses_only" in record and (record["hses_only"] is not True or source == "ftp"):
        return False
    if "touch_count" in record and (not record.get("hses_only") or not valid_touch_count(record["touch_count"])):
        return False
    if elapsed_present and (
            type(elapsed_ms) not in (int, float)
            or (type(elapsed_ms) is float and not math.isfinite(elapsed_ms))
            or not 0 <= elapsed_ms <= 60000):
        return False
    if source == "hses":
        if state != "done" or not elapsed_present:
            return False
    elif source == "ftp":
        if state != "done" or elapsed_present:
            return False
    elif elapsed_present:
        return False
    if state == "pending":
        return all(record.get(key) is None for key in
                   ("claimed_at", "finished_at", "detail", "sha256", "size"))
    if state == "claimed":
        return isinstance(record.get("claimed_at"), str) and all(
            record.get(key) is None for key in ("finished_at", "detail", "sha256", "size")
        )
    if state == "done":
        return all(isinstance(record.get(key), str) for key in
                   ("claimed_at", "finished_at", "sha256")) and type(size) is int
    if state == "failed":
        return isinstance(record.get("finished_at"), str) and digest is None and size is None
    return isinstance(record.get("finished_at"), str) and digest is None and size is None


def _read_fetch_file(path: Path):
    if not ID_RE.fullmatch(path.stem):
        return None
    try:
        record = parse_json(safe_read(path, MAX_BODY))
    except (OSError, ValueError):
        return None
    return record if _valid_fetch(record, path.stem) else None


def _fetches_unlocked(root: Path, *, fail_closed=False) -> list[dict]:
    directory = root / "fetch"
    runs._no_links(directory)
    if not directory.exists():
        return []
    if not directory.is_dir():
        raise ValueError("invalid cell fetch store")
    records = []
    for path in directory.iterdir():
        if path.suffix != ".json":
            continue
        record = _read_fetch_file(path)
        if record is None:
            if fail_closed:
                raise ValueError(f"cell fetch store has an unreadable record {path.name}")
            continue
        records.append(record)
    records.sort(key=lambda item: item["seq"])
    return records


def _write_fetch(root: Path, record: dict) -> None:
    path = _fetch_path(root, record["id"], ".json")
    runs._atomic(path, _json(record))
    _fsync_directory(path.parent)


def _expire_fetches_unlocked(root: Path, records: list[dict], moment: float) -> None:
    for record in records:
        if record["state"] not in ("pending", "claimed"):
            continue
        age = moment - record["created_s"]
        if 0 <= age < FETCH_TTL_S:
            continue

        record["state"] = "expired"
        record["finished_at"] = _iso(moment)
        record["detail"] = "expired 10 minutes after it was requested"
        _write_fetch(root, record)


def request_fetch(saves, *, workspace, file, by, now=None, hses_only=False, touch_count=None) -> dict:
    runs._workspace(workspace)
    if type(hses_only) is not bool:
        raise ValueError("invalid HSES-only flag")
    if touch_count is not None and (not hses_only or not valid_touch_count(touch_count)):
        raise ValueError("invalid Stage 2 touch count")
    if not isinstance(file, str) or file not in FETCH_FILES:
        raise ValueError("invalid fetch file")
    if not isinstance(by, str):
        raise ValueError("invalid actor")
    root = _root(saves)
    with _LOCK:
        records = _fetches_unlocked(root, fail_closed=True)
        moment = _moment(now)
        _expire_fetches_unlocked(root, records, moment)
        heartbeat = _read_heartbeat(root)
        if heartbeat is not None and 0 <= moment - heartbeat["last_seen"] < ONLINE_S:
            link = heartbeat["controller"].get("link")
            if isinstance(link, dict) and link.get("state") == "no_login":
                raise Conflict(controller_no_login_text(link["since"]))
        for record in records:
            if record["workspace"] != workspace or record["state"] not in ("pending", "claimed"):
                continue
            _expire_fetches_unlocked(root, [record], _moment(now))
            if record["state"] in ("pending", "claimed"):
                raise Conflict("workspace already has an active fetch")
        sequence = 1 + max((record["seq"] for record in records), default=0)
        while True:
            fetch_id = secrets.token_hex(16)
            if not _fetch_path(root, fetch_id, ".json").exists() \
                    and not _fetch_path(root, fetch_id, ".dat").exists() \
                    and not _fetch_path(root, fetch_id, ".vars").exists():
                break
        moment = _moment(now)
        record = {
            "v": 1,
            "id": fetch_id,
            "seq": sequence,
            "file": file,
            "path": FETCH_FILES[file],
            "state": "pending",
            "workspace": workspace,
            "by": by,
            "created": _iso(moment),
            "created_s": moment,
            "claimed_at": None,
            "finished_at": None,
            "detail": None,
            "sha256": None,
            "size": None,


            **({"hses_only": True} if hses_only else {}),
            **({"touch_count": touch_count} if touch_count is not None else {}),
        }
        _write_fetch(root, record)
        _fsync_directory(root)
        _fsync_directory(root.parent)
        return record


def get_fetch(saves, fetch_id, workspace, *, now=None) -> tuple[dict, bytes | None]:
    _fetch_path(Path(), fetch_id, ".json")
    runs._workspace(workspace)
    root = _root(saves)
    with _LOCK:
        records = _fetches_unlocked(root)
        moment = _moment(now)
        _expire_fetches_unlocked(root, records, moment)
        record = next((item for item in records if item["id"] == fetch_id), None)
        if record is None or record["workspace"] != workspace:
            raise NotFound("fetch not found")
        _expire_fetches_unlocked(root, [record], _moment(now))
        if record["state"] != "done":
            return record, None
        source = record.get("source", "ftp")
        path = _fetch_path(root, fetch_id, ".vars" if source == "hses" else ".dat")
        try:
            body = safe_read(path, MAX_FETCH_BYTES)
        except FileNotFoundError:
            raise
        except (OSError, ValueError) as exc:
            raise FetchIntegrityError("fetched bytes cannot be read") from exc
        if len(body) != record["size"] or hashlib.sha256(body).hexdigest() != record["sha256"]:
            raise FetchIntegrityError("fetched bytes do not match their record")
        if source == "hses":
            try:
                variables = var_dat.from_hses(parse_json(body))
                canonical = _canonical_hses(variables)
            except (TypeError, ValueError) as exc:
                raise FetchIntegrityError("fetched variables cannot be read") from exc
            if canonical != body or variables.elapsed_ms != record["elapsed_ms"]:
                raise FetchIntegrityError("fetched variables do not match their record")
        return record, body


def claim_fetch(saves, *, now=None) -> dict | None:
    root = _root(saves)
    with _LOCK:
        records = _fetches_unlocked(root)
        heartbeat = _read_heartbeat(root)
        moment = _moment(now)
        _expire_fetches_unlocked(root, records, moment)
        if heartbeat is None or not 0 <= moment - heartbeat["last_seen"] < ONLINE_S \
                or not _can_attempt_controller(heartbeat["controller"], fetch=True):
            return None
        for record in records:
            if record["state"] != "pending":
                continue

            moment = _moment(now)
            _expire_fetches_unlocked(root, [record], moment)
            if record["state"] != "pending":
                continue
            if not 0 <= moment - heartbeat["last_seen"] < ONLINE_S:
                return None
            record["state"] = "claimed"
            record["claimed_at"] = _iso(moment)
            _write_fetch(root, record)
            return {**{key: record[key] for key in ("id", "file", "path")}, "vars": True,
                    **({"hses_only": True} if record.get("hses_only") else {}),
                    **({"touch_count": record["touch_count"]} if "touch_count" in record else {})}
        return None


def _canonical_hses(variables: var_dat.HsesVariables) -> bytes:
    return json.dumps(
        variables.as_dict(), ensure_ascii=False, allow_nan=False,
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def _clean_fetched(report) -> tuple[
        str, str, str | None, bytes | None, str | None, str | None, int | float | None]:
    if not isinstance(report, dict):
        raise ValueError("invalid fetched report")
    fetch_id = report.get("id")
    _fetch_path(Path(), fetch_id, ".json")
    outcome = report.get("outcome")
    if outcome not in ("done", "failed"):
        raise ValueError("invalid fetched outcome")
    detail = report.get("detail")
    if detail is not None and not isinstance(detail, str):
        raise ValueError("invalid fetched detail")
    detail = None if detail is None else detail[:2000]
    encoded = report.get("b64")
    digest = report.get("sha256")
    has_vars = "vars" in report
    if outcome == "failed":
        if encoded is not None or digest is not None or has_vars:
            raise ValueError("failed fetch must not include bytes or variables")
        return fetch_id, outcome, detail, None, None, None, None
    if has_vars:
        if encoded is not None or digest is not None:
            raise ValueError("fetched report must include variables or bytes, not both")
        variables = var_dat.from_hses(report["vars"])
        body = _canonical_hses(variables)
        if len(body) > MAX_FETCH_BYTES:
            raise ValueError("fetched variables exceed 256 KiB")
        return (
            fetch_id, outcome, detail, body, hashlib.sha256(body).hexdigest(),
            "hses", variables.elapsed_ms,
        )
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_FETCH_BYTES + 2) // 3):
        raise ValueError("invalid fetched bytes")
    if not isinstance(digest, str) or not _HEX_64_RE.fullmatch(digest):
        raise ValueError("invalid fetched sha256")
    try:
        body = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid fetched bytes") from exc
    if len(body) > MAX_FETCH_BYTES or hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("fetched bytes do not match their sha256")
    return fetch_id, outcome, detail, body, digest, "ftp", None


def record_fetched(saves, report, *, now=None) -> dict:
    fetch_id, outcome, detail, body, digest, source, elapsed_ms = _clean_fetched(report)
    root = _root(saves)
    with _LOCK:
        records = _fetches_unlocked(root)
        moment = _moment(now)
        _expire_fetches_unlocked(root, records, moment)
        record = next((item for item in records if item["id"] == fetch_id), None)
        moment = _moment(now)
        if record is not None:
            _expire_fetches_unlocked(root, [record], moment)
        if record is None or record["state"] != "claimed":

            raise Conflict("fetch is not claimed")
        if outcome == "done" and record.get("hses_only") and source != "hses":

            outcome, detail = "failed", "The box answered an HSES-only fetch with VAR.DAT over FTP."
        if outcome == "done":
            path = _fetch_path(root, fetch_id, ".vars" if source == "hses" else ".dat")
            runs._atomic(path, body)
            _fsync_directory(path.parent)
            record["sha256"] = digest
            record["size"] = len(body)
            record["source"] = source
            if source == "hses":
                record["elapsed_ms"] = elapsed_ms
        record["state"] = outcome
        record["finished_at"] = _iso(moment)
        record["detail"] = detail
        _write_fetch(root, record)
        return record


def public_fetch(record, body=None) -> dict:
    answer = {
        "id": record["id"],
        "file": record["file"],
        "state": record["state"],
        "detail": record["detail"],
        "created": record["created"],
        "finished": record["finished_at"],
    }
    if record["state"] == "done":
        source = record.get("source", "ftp")
        answer["source"] = source
        if body is not None and source == "hses":
            variables = var_dat.from_hses(parse_json(body))
            answer.update(vars=variables.as_dict(), elapsed_ms=record["elapsed_ms"])
        elif body is not None:
            answer["text"] = body.decode("latin-1")
    return answer


def _valid_stored_heartbeat(value) -> bool:
    if not isinstance(value, dict):
        return False
    seen = value.get("last_seen")
    if isinstance(seen, bool) or not isinstance(seen, (int, float)) or not math.isfinite(seen):
        return False
    if not isinstance(value.get("agent_version"), str):
        return False
    controller = value.get("controller")
    hardened = value.get("hardened")
    if not isinstance(controller, dict) or not isinstance(hardened, dict):
        return False
    if hardened.get("ftp_password_changed") is not True and hardened.get("ftp_password_changed") is not False:
        return False
    if hardened.get("acl_confirmed") is not True and hardened.get("acl_confirmed") is not False:
        return False
    names = controller.get("job_names")
    if names is not None and not (
            isinstance(names, list) and all(isinstance(item, str) for item in names)):
        return False
    listed_at = controller.get("listed_at")
    if listed_at is not None and (not isinstance(listed_at, str) or len(listed_at) > 64):
        return False
    running = controller.get("running")
    if running is not None and not isinstance(running, bool):
        return False
    hses = controller.get("hses")
    if hses is not None and not (isinstance(hses, dict) and isinstance(hses.get("connected"), bool)
                                 and isinstance(hses.get("age_s"), float)):
        return False
    stage2 = controller.get("stage2")
    if stage2 is not None:
        try:
            if parse_stage2_status(stage2) != stage2:
                return False
        except ValueError:
            return False
    link = controller.get("link")
    return link is None or (
        isinstance(link, dict)
        and isinstance(link.get("state"), str)
        and link.get("state") in CONTROLLER_LINK_STATES
        and isinstance(link.get("since"), str)
        and len(link["since"]) <= 64
        and isinstance(link.get("detail"), str)
        and len(link["detail"]) <= 500
    )


def _read_heartbeat(root: Path):
    try:
        value = parse_json(safe_read(root / "heartbeat.json", runs.MAX_FILE_BYTES))
    except (FileNotFoundError, OSError, ValueError):
        return None
    return value if _valid_stored_heartbeat(value) else None


def _can_attempt_controller(controller: dict, *, fetch=False) -> bool:
    link = controller.get("link")
    if isinstance(link, dict):


        if fetch:
            return link.get("state") != "no_login"
        return link.get("state") in ("ok", "error")
    return controller.get("listed") is True


def claim(saves, *, now=None) -> dict | None:
    root = _root(saves)
    with _LOCK:
        heartbeat = _read_heartbeat(root)
        moment = _moment(now)
        if heartbeat is None or not 0 <= moment - heartbeat["last_seen"] < ONLINE_S:
            return None
        hardened = heartbeat["hardened"]
        if hardened.get("ftp_password_changed") is not True or hardened.get("acl_confirmed") is not True:
            return None
        if not _can_attempt_controller(heartbeat["controller"]):
            return None
        for record in _jobs_unlocked(root):
            if record["state"] != "pending":
                continue
            try:
                body = safe_read(_job_path(root, record["id"], ".JBI"), runs.MAX_FILE_BYTES)
            except (OSError, ValueError):
                body = None
            if body is None or hashlib.sha256(body).hexdigest() != record["sha256"]:
                record["state"] = "failed"
                record["finished_at"] = _iso(moment)
                record["result"] = {
                    "outcome": "failed",
                    "detail": "queued bytes do not match their sha256",
                }
                _write_job(root, record)
                continue
            moment = _moment(now)
            if not 0 <= moment - heartbeat["last_seen"] < ONLINE_S:
                return None
            record["state"] = "claimed"
            record["claimed_at"] = _iso(moment)
            _write_job(root, record)
            return {
                "id": record["id"],
                "name": record["name"],
                "sha256": record["sha256"],
                "size": len(body),
                "b64": base64.b64encode(body).decode("ascii"),
                **({"stage2": dict(record["stage2"])} if "stage2" in record else {}),
            }
        return None


def _qualified_readback(record, result):

    details = result.get("stage2")
    mapping = details.get("qualification") if isinstance(details, dict) else None
    keys = {"schema", "upload_id", "job", "kind", "source_sha256", "readback_sha256"}
    name = record.get("name")
    if (not isinstance(mapping, dict) or set(mapping) != keys or mapping["schema"] != "waam-stage2-readback/1"
            or record.get("stage2") != {"kind": "cycle"} or mapping["kind"] != "cycle"
            or not isinstance(name, str) or not re.fullmatch(r"[1-9][0-9]{3}", name)
            or mapping["job"] != name or mapping["upload_id"] != record.get("id")
            or mapping["source_sha256"] != record.get("sha256")
            or mapping["readback_sha256"] != result.get("readback_sha256")
            or not isinstance(mapping["readback_sha256"], str) or not _HEX_64_RE.fullmatch(mapping["readback_sha256"])
            or not isinstance(mapping["source_sha256"], str) or not _HEX_64_RE.fullmatch(mapping["source_sha256"])
            or mapping["source_sha256"] == mapping["readback_sha256"]
            or result.get("outcome") != "uploaded" or result.get("listed_after") is not True
            or result.get("readback_identical") is not False or details.get("error") is not None
            or details.get("written") != [f"jobs/{name}.{record.get('id')}.source.JBI",
                                          f"jobs/{name}.{record.get('id')}.readback.JBI",
                                          f"jobs/{name}.{record.get('id')}.qualification.json",
                                          f"jobs/{name}.JBI", f"jobs/{name}.json", f"jobs/{name}.provenance.json"]):
        raise ValueError("invalid Stage 2 source/readback qualification")
    return mapping


def qualified_readback(record) -> bool:
    try:
        _qualified_readback(record, record.get("result") or {})
    except (ValueError, TypeError, KeyError):
        return False
    return True


def _clean_result(report) -> tuple[str, dict]:
    if not isinstance(report, dict):
        raise ValueError("invalid result report")
    job_id = report.get("id")
    _valid_id(job_id)
    outcome = report.get("outcome")
    if outcome not in ("uploaded", "refused", "failed"):
        raise ValueError("invalid result outcome")
    detail = report.get("detail")
    if detail is not None and not isinstance(detail, str):
        raise ValueError("invalid result detail")
    listed = report.get("listed_after")
    if listed is not None and not isinstance(listed, bool):
        raise ValueError("invalid result listing")
    readback_sha256 = report.get("readback_sha256")
    if readback_sha256 is not None and (not isinstance(readback_sha256, str)
                                        or not _HEX_64_RE.fullmatch(readback_sha256)):
        raise ValueError("invalid readback sha256")
    identical = report.get("readback_identical")
    if identical is not None and not isinstance(identical, bool):
        raise ValueError("invalid readback result")
    stage2 = report.get("stage2")
    if stage2 is not None:
        written, error = (stage2.get("written"), stage2.get("error")) if isinstance(stage2, dict) else (None, 0)
        if (not isinstance(stage2, dict) or set(stage2) not in ({"written", "error"}, {"written", "error", "qualification"})
                or not isinstance(written, list) or len(written) > 8
                or any(not isinstance(item, str) or len(item) > 200 for item in written)
                or (error is not None and not isinstance(error, str))):
            raise ValueError("invalid Stage 2 result")
        stage2 = {"written": list(written), "error": None if error is None else error[:500],
                  **({"qualification": stage2["qualification"]} if "qualification" in stage2 else {})}
    return job_id, {
        "outcome": outcome,
        "detail": None if detail is None else detail[:2000],
        "listed_after": listed,
        "readback_sha256": readback_sha256,
        "readback_identical": identical,
        **({} if stage2 is None else {"stage2": stage2}),
    }


def record_result(saves, report: dict, *, now=None) -> dict:
    job_id, cleaned = _clean_result(report)
    moment = _moment(now)
    root = _root(saves)
    with _LOCK:
        record = _read_job(root, job_id)
        if record is None or record["state"] != "claimed":
            raise Conflict("job is not claimed")


        if cleaned["outcome"] == "uploaded" and (
                cleaned["listed_after"] is not True
                or cleaned["readback_sha256"] is None
                or cleaned["readback_identical"] is not (cleaned["readback_sha256"] == record["sha256"])):
            raise ValueError("uploaded result requires the job listed and a consistent readback")
        if "qualification" in (cleaned.get("stage2") or {}):
            _qualified_readback(record, cleaned)
        record["state"] = cleaned["outcome"]
        record["finished_at"] = _iso(moment)
        record["result"] = cleaned
        _write_job(root, record)
        return record


def cancel(saves, job_id, workspace, *, by, now=None) -> dict:
    _valid_id(job_id)
    runs._workspace(workspace)
    if not isinstance(by, str):
        raise ValueError("invalid actor")
    moment = _moment(now)
    root = _root(saves)
    with _LOCK:
        record = _read_job(root, job_id)
        if record is None or record["workspace"] != workspace:
            raise NotFound("job not found")
        if record["state"] != "pending":
            raise Conflict("job is not pending")
        record["state"] = "cancelled"
        record["cancelled_at"] = _iso(moment)
        record["cancelled_by"] = by
        _write_job(root, record)
        return record


_STAGE2_STATE_RE = re.compile(r"[a-z_]{1,32}")
_STAGE2_FLAGS = ("enabled", "camera_preparation", "job_retirement", "running", "play", "servo", "hold", "alarm", "teach")


def _stage2_gate(value, label):
    if value is None:
        return None
    state = value.get("state") if isinstance(value, dict) else None
    if not isinstance(state, str) or not _STAGE2_STATE_RE.fullmatch(state):
        raise ValueError(f"invalid Stage 2 {label} status")
    out = {"state": value["state"]}
    for key, limit in (("reason", 300), ("token", 128), ("job", 32), ("at", 64), ("wait_since", 64)):
        item = value.get(key)
        if item is not None and not isinstance(item, str):
            raise ValueError(f"invalid Stage 2 {label} status")
        out[key] = None if item is None else item[:limit]
    return out


def parse_stage2_status(value) -> dict | None:


    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("invalid Stage 2 status")
    out = {}
    for key in _STAGE2_FLAGS:
        item = value.get(key)
        if item is not None and not isinstance(item, bool):
            raise ValueError("invalid Stage 2 status")
        out[key] = item
    if out["enabled"] is None:
        raise ValueError("invalid Stage 2 status")
    for key in ("job", "interrupted_at", "hold_sha256", "advance_sha256", "recorder_version"):
        item = value.get(key)
        if item is not None and (not isinstance(item, str) or len(item) > 64):
            raise ValueError("invalid Stage 2 status")
        out[key] = item


    reason = value.get("job_retirement_error")
    out["job_retirement_error"] = reason[:300] if isinstance(reason, str) else None
    for key, low, high in (("line", 0, 99999), ("counter", -32768, 32767), ("b079", 0, 255)):
        item = value.get(key)
        if item is not None and (type(item) is not int or not low <= item <= high):
            raise ValueError("invalid Stage 2 status")
        out[key] = item
    age = value.get("age_s")
    if age is not None and (isinstance(age, bool) or not isinstance(age, (int, float))
                            or not math.isfinite(age) or age < 0):
        raise ValueError("invalid Stage 2 status")
    out["age_s"] = None if age is None else float(min(age, 10 ** 7))
    out["advance"] = _stage2_gate(value.get("advance"), "advance")
    out["hold_release"] = _stage2_gate(value.get("hold_release"), "hold")
    return out


def parse_heartbeat(report: dict) -> dict:
    if not isinstance(report, dict):
        raise ValueError("invalid heartbeat")
    try:
        agent_version = report["agent_version"]
        agent_time = report["time"]
        controller = report["controller"]
        hardened = report["hardened"]
    except KeyError as exc:
        raise ValueError("invalid heartbeat") from exc
    if not isinstance(agent_version, str):
        raise ValueError("invalid agent version")
    if isinstance(agent_time, bool) or not isinstance(agent_time, (int, float)) or not math.isfinite(agent_time):
        raise ValueError("invalid agent time")
    if not isinstance(controller, dict) or not isinstance(hardened, dict):
        raise ValueError("invalid heartbeat blocks")
    required_controller = ("host", "ftp_reachable", "listed", "job_names", "error")
    if any(key not in controller for key in required_controller):
        raise ValueError("invalid controller report")
    host = controller["host"]
    if host is not None and (not isinstance(host, str) or len(host) > 255):
        raise ValueError("invalid controller host")
    if not isinstance(controller["ftp_reachable"], bool) or not isinstance(controller["listed"], bool):
        raise ValueError("invalid controller status")
    names = controller["job_names"]
    if names is not None:
        if not isinstance(names, list) or len(names) > 10000:
            raise ValueError("invalid controller job list")
        if any(not isinstance(item, str) or len(item) > 64 for item in names):
            raise ValueError("invalid controller job list")
        cleaned_names = []
        for item in names:
            name = re.split(r"[/\\]", item)[-1].strip()
            if name.lower().endswith(".jbi"):
                name = name[:-4]
            name = name.upper()
            if name:
                cleaned_names.append(name)
        names = cleaned_names
    error = controller["error"]
    if error is not None and not isinstance(error, str):
        raise ValueError("invalid controller error")


    any_password = controller.get("ftp_any_password")
    if any_password is not None and not isinstance(any_password, bool):
        raise ValueError("invalid controller status")
    listed_at = controller.get("listed_at")
    if listed_at is not None and (not isinstance(listed_at, str) or len(listed_at) > 64):
        raise ValueError("invalid controller listed time")

    running = controller.get("running")
    if running is not None and not isinstance(running, bool):
        raise ValueError("invalid controller running state")

    hses = controller.get("hses")
    if hses is not None:
        age = hses.get("age_s") if isinstance(hses, dict) else None
        if (not isinstance(hses, dict) or not isinstance(hses.get("connected"), bool)
                or not (hses.get("play") is None or isinstance(hses.get("play"), bool))
                or isinstance(age, bool) or not isinstance(age, (int, float))
                or not math.isfinite(age) or age < 0):
            raise ValueError("invalid controller HSES status")

        hses = {"connected": hses["connected"], "play": hses.get("play"), "age_s": float(min(age, 10 ** 7))}
    stage2 = parse_stage2_status(controller.get("stage2"))
    link = controller.get("link")
    if link is not None:
        if not isinstance(link, dict):
            raise ValueError("invalid controller link")
        state = link.get("state")
        if not isinstance(state, str) or state not in CONTROLLER_LINK_STATES:
            raise ValueError("invalid controller link")
        since = link.get("since")
        detail = link.get("detail")
        if not isinstance(since, str) or len(since) > 64 or not isinstance(detail, str):
            raise ValueError("invalid controller link")
        link = {
            "state": state,
            "since": since,
            "detail": detail[:500],
        }
    disk, watch = _parse_box_report(report)
    if "ftp_password_changed" not in hardened or "acl_confirmed" not in hardened:
        raise ValueError("invalid hardening report")
    if not isinstance(hardened["ftp_password_changed"], bool) or not isinstance(hardened["acl_confirmed"], bool):
        raise ValueError("invalid hardening report")
    return {
        "agent_version": agent_version[:64],
        "time": agent_time,
        "controller": {
            "host": host,
            "ftp_reachable": controller["ftp_reachable"],
            "listed": controller["listed"],
            "job_names": names,
            "listed_at": listed_at,
            "error": None if error is None else error[:500],
            "ftp_any_password": any_password,
            "link": link,
            "running": running,
            "hses": hses,
            "stage2": stage2,
        },
        "hardened": {
            "ftp_password_changed": hardened["ftp_password_changed"],
            "acl_confirmed": hardened["acl_confirmed"],
        },
        "disk": disk,
        "watch": watch,

        "stage2_evidence": _stage2_evidence_block(report.get("stage2_evidence")),
    }


def _stage2_evidence_block(value) -> dict | None:
    from . import stage2_evidence
    return stage2_evidence.parse_heartbeat_block(value)


def _parse_box_report(report: dict) -> tuple[dict | None, dict | None]:

    disk = None
    box_report = report.get("box")
    if box_report is not None:
        if not isinstance(box_report, dict):
            raise ValueError("invalid box report")
        free = box_report.get("disk_free_bytes")
        low = box_report.get("disk_low")
        if free is not None and (type(free) is not int or not 0 <= free < 2 ** 63):
            raise ValueError("invalid box report")
        if not isinstance(low, bool):
            raise ValueError("invalid box report")
        disk = {"free_bytes": free, "low": low}
    watch = None
    watch_report = report.get("watch")
    if watch_report is not None:
        if not isinstance(watch_report, dict):
            raise ValueError("invalid watch report")
        state = watch_report.get("state")
        slow = watch_report.get("slow")
        detail = watch_report.get("detail")
        if state not in WATCH_STATES or not isinstance(slow, bool) or not isinstance(detail, str):
            raise ValueError("invalid watch report")
        watch = {"state": state, "slow": slow, "detail": detail[:300]}
    return disk, watch


def record_heartbeat(saves, report, *, now=None) -> dict:
    cleaned = parse_heartbeat(report)
    moment = _moment(now)
    stored = {
        "last_seen": moment,
        "agent_version": cleaned["agent_version"],
        "agent_time": cleaned["time"],
        "controller": cleaned["controller"],
        "hardened": cleaned["hardened"],
        "disk": cleaned["disk"],
        "watch": cleaned["watch"],
        "stage2_evidence": cleaned["stage2_evidence"],
    }
    root = _root(saves)
    with _LOCK:
        previous = _read_heartbeat(root)
        stored["clock_samples"] = _clock_samples(previous, cleaned["time"], moment)
        runs._atomic(root / "heartbeat.json", _json(stored))
        _note_stage2_advance(root, cleaned["controller"], moment)
        link = cleaned["controller"].get("link")
        if isinstance(link, dict) and link.get("state") == "no_login":
            detail = controller_no_login_text(link["since"])
            for record in _fetches_unlocked(root):
                if record["state"] not in ("pending", "claimed"):
                    continue
                record["state"] = "failed"
                record["finished_at"] = _iso(moment)
                record["detail"] = detail
                _write_fetch(root, record)
    return stored


def box(saves, *, now=None) -> dict:
    root = _root(saves)
    with _LOCK:
        heartbeat = _read_heartbeat(root)
    moment = _moment(now)
    if heartbeat is None:
        return {
            "last_seen": None,
            "last_seen_age_s": None,
            "online": False,
            "agent_version": None,
            "controller": None,
            "hardened": None,
            "disk": None,
            "watch": None,
            "stage2_evidence": None,
        }
    age = moment - heartbeat["last_seen"]
    disk, watch = heartbeat.get("disk"), heartbeat.get("watch")
    return {
        "last_seen": _iso(heartbeat["last_seen"]),
        "last_seen_age_s": float(age),
        "online": 0 <= age < ONLINE_S,
        "agent_version": heartbeat["agent_version"],
        "controller": heartbeat["controller"],
        "hardened": heartbeat["hardened"],
        "disk": disk if isinstance(disk, dict) else None,
        "watch": watch if isinstance(watch, dict) else None,
        "stage2_evidence": _stage2_evidence_block(heartbeat.get("stage2_evidence")),
    }


CLOCK_SAMPLES = 6
CLOCK_WINDOW_S = 90.0


def _clock_samples(previous, agent_time, moment: float) -> list[list[float]]:
    kept = []
    for item in (previous or {}).get("clock_samples") or []:
        if (isinstance(item, list) and len(item) == 2
                and all(not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
                        for value in item) and item[1] < moment):
            kept.append([float(item[0]), float(item[1])])


    if kept and agent_time < max(kept, key=lambda item: item[1])[0]:
        kept = []
    return [*kept[-(CLOCK_SAMPLES - 1):], [float(agent_time), float(moment)]]


def box_clock(saves, *, now=None) -> dict | None:


    root = _root(saves)
    with _LOCK:
        heartbeat = _read_heartbeat(root)
    moment = _moment(now)
    latest = [(heartbeat or {}).get("agent_time"), (heartbeat or {}).get("last_seen")]
    if (not all(not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
                for value in latest) or not 0 <= moment - latest[1] <= CLOCK_WINDOW_S):
        return None
    samples = [item for item in (heartbeat or {}).get("clock_samples") or []
               if isinstance(item, list) and len(item) == 2
               and all(not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
                       for value in item) and 0 <= moment - item[1] <= CLOCK_WINDOW_S]
    if not samples:
        return None
    return {"offset_s": max(agent - fred for agent, fred in samples), "samples": len(samples),
            "latest_offset_s": latest[0] - latest[1], "at": _iso(latest[1])}


ADVANCE_SEEN_FILE = "stage2-advance-seen.json"
ADVANCE_SEEN_KEPT = 256


def _note_stage2_advance(root: Path, controller, moment: float) -> None:
    from . import stage2_chain

    stage2 = controller.get("stage2") if isinstance(controller, dict) else None
    advance = stage2.get("advance") if isinstance(stage2, dict) else None
    if not isinstance(advance, dict):
        return
    token, reason = advance.get("token"), advance.get("reason")
    kind = stage2_chain.advance_kind(advance.get("state"), reason)
    if not isinstance(token, str) or not token or kind is None:
        return
    reason = reason if isinstance(reason, str) else ""
    seen = _advance_seen_unlocked(root)
    entry = dict(seen.get(token, {}))
    changed = False
    for name in (kind, "refused") if advance.get("state") == "refused" else (kind,):
        if name not in entry:
            entry[name] = [reason, moment]
            changed = True
    if kind == "camera" and entry.get("camera_last", [None])[0] != reason:
        entry["camera_last"] = [reason, moment]
        changed = True
    if not changed:
        return
    seen[token] = entry
    kept = dict(sorted(seen.items(), key=lambda item: min(value[1] for value in item[1].values()))
                [-ADVANCE_SEEN_KEPT:])
    runs._atomic(root / ADVANCE_SEEN_FILE, _json(kept))


def _advance_seen_unlocked(root: Path) -> dict[str, dict]:
    from . import stage2_chain

    try:
        value = parse_json(safe_read(root / ADVANCE_SEEN_FILE, runs.MAX_FILE_BYTES))
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    result = {}
    for token, entry in value.items():
        if not isinstance(token, str) or not isinstance(entry, dict):
            continue
        clean = {kind: [item[0], float(item[1])] for kind, item in entry.items()
                 if kind in (*stage2_chain.ADVANCE_KINDS, "camera_last") and isinstance(item, list)
                 and len(item) == 2 and isinstance(item[0], str) and not isinstance(item[1], bool)
                 and isinstance(item[1], (int, float)) and math.isfinite(item[1])}
        if clean:
            result[token] = clean
    return result


def stage2_advance_seen(saves) -> dict[str, dict]:


    root = _root(saves)
    with _LOCK:
        return _advance_seen_unlocked(root)


def live_job_names(saves) -> frozenset[str]:
    root = _root(saves)
    with _LOCK:
        heartbeat = _read_heartbeat(root)
    if heartbeat is None or heartbeat["controller"].get("job_names") is None:
        return frozenset()
    return frozenset(heartbeat["controller"]["job_names"])


def free_job_name(saves, base, taken=frozenset(), *, cell=True, first_suffix=2) -> tuple[str, str | None]:


    if not isinstance(base, str) or not NAME_RE.fullmatch(base):
        raise ValueError("invalid job name")
    taken = frozenset(taken)
    live = held = frozenset()
    if cell:
        with _LOCK:
            live = live_job_names(saves)
            held = live | queued_names(saves)
    held = held | taken
    if base not in held:
        return base, None
    where = "is already on the controller" if base in taken or base in live else "is already in the cell queue"
    for number in range(first_suffix, 1000):
        suffix = f"_{number}"
        name = base[:32 - len(suffix)] + suffix
        if name not in held:
            return name, where
    raise Conflict(f"no free job name left for {base}")


def public_job(record) -> dict:
    return {key: record[key] for key in ("id", "name", "state", "created", "by", "run", "result")} | {
        "qualified_readback": qualified_readback(record)}


def run_job(saves, workspace, run_id, name, file_name=None) -> tuple[bytes, dict]:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError("invalid job name")
    folder = runs._folder(saves, workspace, run_id)
    with runs._lock(workspace, saves):
        if not folder.is_dir():
            raise NotFound("run not found")
        try:
            record = runs._read(folder / f"{run_id}_run.json")
        except (FileNotFoundError, OSError, ValueError):
            raise NotFound("run not found") from None
        if record.get("run") != run_id or record.get("workspace") != workspace:
            raise NotFound("run not found")
        files = record.get("files")
        if not isinstance(files, list):
            raise NotFound("run not found")
        candidates = []
        for item in files:
            kind = item.get("kind") if isinstance(item, dict) else None
            if kind not in SEND_KINDS:
                continue
            item_name = item.get("name")
            if not isinstance(item_name, str) or not item_name.endswith(".JBI"):
                continue
            if file_name is not None and item_name != file_name:
                continue
            if not runs.valid_file_name(run_id, item_name):
                continue
            try:
                sidecar = runs._read(folder / (Path(item_name).stem + ".json"))
            except (FileNotFoundError, OSError, ValueError):
                continue
            if sidecar.get("kind") == kind and sidecar.get("job") == name:
                candidates.append((item, sidecar))
        if not candidates:
            raise NotFound("job not found")
        item, sidecar = candidates[-1]
        item_name = item["name"]
        try:
            body = safe_read(folder / item_name, runs.MAX_FILE_BYTES)
        except (OSError, ValueError):
            raise ValueError("job bytes do not match its run record") from None
        digest = hashlib.sha256(body).hexdigest()
        if digest != item.get("sha256") or digest != sidecar.get("sha256"):
            raise ValueError("job bytes do not match its run record")
        lines = body.splitlines()
        try:
            job_line = lines.index(b"/JOB")
        except ValueError:
            job_line = -1
        names = (line for line in lines[job_line + 1:] if line.startswith(b"//NAME ")) if job_line >= 0 else ()
        found = next(names, None)
        if found != b"//NAME " + name.encode("ascii"):
            raise ValueError("job //NAME does not match the requested name")
        return body, {
            "run": run_id,
            "run_file": item_name,
            "sha256": digest,
            "size": len(body),
        }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m waam_pipeline.cell_link")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init-key")
    init.add_argument("--path", type=Path, default=DEFAULT_KEY_PATH)
    args = parser.parse_args(argv)
    if args.command == "init-key":
        try:
            key, created = create_key(args.path)
        except (NotConfigured, KeyUnavailable) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        action = "created" if created else "kept existing"
        print(f"{action} {args.path.name} (key id {key_id(key)})")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
