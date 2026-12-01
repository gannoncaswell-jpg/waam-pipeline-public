from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading

from . import run_log_store, run_packet_layout as layout_spec, runs
from .accounts import exclusive_file_lock
from .job_archive import safe_read, safe_read_stat

REGISTRY = "_run-packets"
KEY_FILE = ".waam-run-packet-key"
LOCK_FILE = ".lock"
SCHEMA = "waam-run-packet/1"
SERIAL_RE = re.compile(r"RL-([0-9]{6,9})")
RESERVED_RE = re.compile(r"RN-([0-9]{6,9})")
NONCE_RE = re.compile(r"[A-Z2-7]{5}")
QR_PREFIX = "WRL1"
QR_CAPACITY = 67
MAX_LAYERS = 400
MAX_LAYER_NUMBER = 9999
MAX_PAGES = 100
MAX_OPEN_SPARES = 10
MAX_PAGES_PER_HOUR = 200
MAX_RUN_PACKETS = 50
MAX_REGISTRY_BYTES = 1024 * 1024 * 1024
MAX_ACCOUNT_BYTES = MAX_REGISTRY_BYTES // 10
MAX_RECORD_BYTES = 1024 * 1024
MAX_PDF_BYTES = 16 * 1024 * 1024
MAX_KEY_BYTES = 8192
LOCK_TIMEOUT_S = 15.0
_PAGE_BYTES = 16 * 1024
STATUSES = ("issued", "bound", "void")
_REVISIONS = dict(layout_spec.REVS)
ISSUE_LAYOUT = layout_spec.VERSION
_GENERAL_KEYS = frozenset(("wfs", "voltage", "gas", "gas_flow", "travel", "ctwd", "wire", "weave",
                           "weave_type"))
_BASE32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"

_QR_RE = re.compile(r"WRL1:(RL-[0-9]{6,9}):([A-Z2-7]{5}):([1-9][0-9]{0,2}):([1-9][0-9]{0,2}):"
                    r"(WAAM-RL-[0-9]{2}):([A-Z]{1,2}):([MI]):([1-9][0-9]?):([A-Z2-7]{16})")
_INSERT = "INSERT INTO packets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"


_LOCK = threading.RLock()
_HELD = [0]
_KEY_LOCK = threading.Lock()
_PENDING: dict[str, dict] = {}


class PacketError(ValueError):
    pass


class LimitError(PacketError):
    pass


class KeyUnavailable(RuntimeError):
    pass


class KeyMissing(KeyUnavailable):
    pass


class QrRefused(ValueError):


    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PacketPage:


    serial: str
    nonce: str
    page: int
    pages: int
    form: str
    rev: str
    units: str
    layout: int
    mac: str

    @property
    def body(self) -> str:
        return (f"{QR_PREFIX}:{self.serial}:{self.nonce}:{self.page}:{self.pages}:{self.form}:{self.rev}:"
                f"{layout_spec.UNIT_CODES[self.units]}:{self.layout}")


def key_id(key: bytes) -> str:

    return hashlib.sha256(b"waam-run-packet-key-id:" + key).hexdigest()[:12]


@dataclass(frozen=True)
class Keyring:
    keys: tuple[bytes, ...]

    @property
    def current(self) -> bytes:
        return self.keys[0]

    def get(self, wanted: str) -> bytes | None:
        return next((key for key in self.keys if key_id(key) == wanted), None)


def _missing(path: Path) -> str:
    return f"The packet signing key is missing — restore {path.name} from backup."


def _refused_file(path: Path) -> str:

    try:
        info = os.lstat(path)
    except OSError:
        info = None
    if info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        strays = []
        for other in path.parent.iterdir():
            try:
                if other.name.startswith(path.name + ".pending-") and os.path.samefile(other, path):
                    strays.append(other.name)
            except OSError:
                continue
        if strays:
            return (f"The packet signing key {path.name} has a second hard link, {sorted(strays)[0]}, left by an "
                    f"interrupted key creation. Delete {sorted(strays)[0]} (never {path.name}), then retry.")
        return (f"The packet signing key {path.name} has {info.st_nlink} hard links. Remove the other link "
                f"(find {path.parent} -samefile {path}), then retry.")
    return (f"The packet signing key {path.name} must be a regular, unlinked file of at most {MAX_KEY_BYTES} "
            "bytes; restore it from the state backup.")


def _keyring(path: Path) -> Keyring:
    try:
        runs._no_links(path)
        body, info = safe_read_stat(path, MAX_KEY_BYTES)
    except FileNotFoundError:
        raise KeyMissing(_missing(path)) from None
    except ValueError:
        raise KeyUnavailable(_refused_file(path)) from None
    except OSError as exc:

        raise KeyUnavailable(f"The packet signing key {path.name} cannot be read ({type(exc).__name__}); it must "
                             "belong to the service user, mode 0600.") from None
    if os.name == "posix" and info.st_mode & 0o077:
        raise KeyUnavailable(f"{path.name} must be private to the service user: chmod 600 {path.name}")
    lines = [line.strip() for line in body.decode("ascii", "replace").splitlines() if line.strip()]
    if not lines or not all(re.fullmatch(r"[0-9a-f]{64}", line) for line in lines) or len(set(lines)) != len(lines):
        raise KeyUnavailable(f"The packet signing key file {path.name} is damaged; restore it from the state backup.")
    return Keyring(tuple(bytes.fromhex(line) for line in lines))


def load_keyring(path: Path) -> Keyring:

    with _KEY_LOCK:
        return _keyring(Path(path).absolute())


def load_key(path: Path, *, create: bool = False) -> bytes:

    path = Path(path).absolute()
    with _KEY_LOCK:
        try:
            return _keyring(path).current
        except KeyMissing:
            if not create:
                raise
            return _create_key(path)


def _fsync_directory(path: Path) -> None:

    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _create_key(path: Path) -> bytes:
    key = secrets.token_bytes(32)
    try:
        fd, temporary = tempfile.mkstemp(prefix=path.name + ".pending-", dir=path.parent)
    except OSError as exc:
        raise KeyUnavailable(f"The packet signing key {path.name} could not be created ({type(exc).__name__}).") from None
    try:
        with os.fdopen(fd, "wb") as output:
            os.chmod(temporary, 0o600)
            output.write(key.hex().encode("ascii") + b"\n")
            output.flush()
            os.fsync(output.fileno())
        try:


            os.link(temporary, path)
        except FileExistsError:
            os.unlink(temporary)
            return _keyring(path).current
        os.unlink(temporary)
        _fsync_directory(path.parent)
    except OSError as exc:
        raise KeyUnavailable(f"The packet signing key {path.name} could not be created ({type(exc).__name__}).") from None
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return key


def _mac(key: bytes, body: str) -> str:

    return base64.b32encode(hmac.new(key, body.encode("ascii"), hashlib.sha256).digest()[:10]).decode("ascii")


def new_nonce() -> str:

    return "".join(secrets.choice(_BASE32) for _ in range(5))


def qr_payload(serial: str, nonce: str, page: int, pages: int, units: str, key: bytes, *,
               form: str = layout_spec.FORM, rev: str | None = None, layout: int | None = None) -> str:

    layout = ISSUE_LAYOUT if layout is None else layout
    rev = _REVISIONS.get(layout) if rev is None else rev
    if (not isinstance(serial, str) or not SERIAL_RE.fullmatch(serial) or not isinstance(nonce, str)
            or not NONCE_RE.fullmatch(nonce)
            or not (type(page) is int and type(pages) is int and 1 <= page <= pages <= 999)):
        raise ValueError("invalid packet page")
    body = f"{QR_PREFIX}:{serial}:{nonce}:{page}:{pages}:{form}:{rev}:{layout_spec.UNIT_CODES[units]}:{layout}"
    payload = f"{body}:{_mac(key, body)}"

    if len(payload) > QR_CAPACITY or not _QR_RE.fullmatch(payload):
        raise ValueError("invalid packet page")
    return payload


def _fields(payload) -> re.Match:
    if not isinstance(payload, str) or len(payload) > 4 * QR_CAPACITY:
        raise QrRefused("format", "This is not a WAAM run-log QR code.")
    payload = payload.strip()
    if payload.split(":", 1)[0] != QR_PREFIX:
        raise QrRefused("version", "This QR code is not a run-log packet format this server reads.")
    match = _QR_RE.fullmatch(payload)
    if not match:
        raise QrRefused("format", "The run-log QR code is damaged or incomplete.")
    return match


def verify_qr(payload, key: bytes) -> PacketPage:

    match = _fields(payload)
    body, mac = match.group(0).rsplit(":", 1)
    if not hmac.compare_digest(_mac(key, body), mac):
        raise QrRefused("signature", "This QR code was not issued by this server.")
    serial, nonce, page, pages, form, rev, unit, layout = match.groups()[:8]
    if form != layout_spec.FORM or _REVISIONS.get(int(layout)) != rev:
        raise QrRefused("version", f"Form {form} rev {rev}, layout {layout} is not one this server reads.")
    if int(page) > int(pages):
        raise QrRefused("format", "The run-log QR code names a page beyond its packet.")
    return PacketPage(serial, nonce, int(page), int(pages), form, rev, "metric" if unit == "M" else "imperial",
                      int(layout), mac)


def _registry(root: Path) -> Path:
    root = Path(root).absolute()
    path = root / REGISTRY
    runs._no_links(path)
    return path


@contextmanager
def _registry_lock(root: Path):

    with _LOCK:
        if _HELD[0]:
            _HELD[0] += 1
            try:
                yield
            finally:
                _HELD[0] -= 1
            return
        registry = _registry(root)
        registry.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive_file_lock(registry / LOCK_FILE, timeout=LOCK_TIMEOUT_S):
            _HELD[0] = 1
            try:
                yield
            finally:
                _HELD[0] = 0


def _serial(value) -> str:
    if not isinstance(value, str) or not SERIAL_RE.fullmatch(value):
        raise PacketError("Choose a packet serial such as RL-000123.")
    return value


def _path(root: Path, serial: str, suffix: str) -> Path:
    path = _registry(root) / f"{_serial(serial)}{suffix}"
    runs._no_links(path)
    return path


def _link_new(path: Path, body: bytes) -> None:


    runs._no_links(path)
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            os.chmod(temporary, 0o600)
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        os.link(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    _fsync_directory(path.parent)


def _moment(value: str) -> dt.datetime:
    moment = dt.datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError
    return moment


def _entry_identity(value):
    if isinstance(value, str) and value.startswith("log_"):
        from .record_store import _uuid
        _uuid(value, "log_")
    else:
        runs._run_id(value)
    return True


def _validate(record, serial: str) -> dict:
    try:
        rows, pdf = record["rows"], record["pdf"]
        general = record.get("general")
        general_valid = ((record["layout"] == 1 and "general" not in record)
                         or (record["layout"] >= 2 and isinstance(general, dict)
                             and set(general).issubset(_GENERAL_KEYS)
                             and all(isinstance(value, str) and bool(value.strip()) and len(value) <= 60
                                     for value in general.values())
                             and general.get("weave", "YES") in ("YES", "NO")))
        test_job_valid = ("test_job" not in record
                          or (record["layout"] >= 3 and record["run"] is not None
                              and record["test_job"] is True))
        valid = (record["schema"] == SCHEMA and record["serial"] == serial
                 and isinstance(record["nonce"], str) and NONCE_RE.fullmatch(record["nonce"])
                 and record["units"] in layout_spec.UNITS and record["status"] in STATUSES
                 and record["layout"] in _REVISIONS and isinstance(record["form"], str)
                 and type(record["first_layer"]) is int and type(record["layers"]) is int
                 and isinstance(record["issued_by"], str) and _moment(record["issued_at"])
                 and isinstance(rows, list) and rows
                 and all(isinstance(row, list) and len(row) == 2 and all(type(n) is int for n in row)
                         and row[0] >= 0 and row[1] >= 1 for row in rows)
                 and isinstance(record["setup"], list)
                 and all(isinstance(item, list) and len(item) == 2 and all(isinstance(text, str) for text in item)
                         for item in record["setup"])
                 and general_valid and test_job_valid
                 and isinstance(record["history"], list)
                 and isinstance(record["key_id"], str) and re.fullmatch(r"[0-9a-f]{12}", record["key_id"])
                 and record["pages"] == layout_spec.pages_for(len(rows), record["layout"])
                 and (record["run"] is None) != (record["reserved"] is None)
                 and (record["run"] is None or _entry_identity(record["run"]))
                 and (record["reserved"] is None or RESERVED_RE.fullmatch(record["reserved"]))
                 and (record["bound_run"] is None or _entry_identity(record["bound_run"]))
                 and (record["status"] == "bound") == (record["bound_run"] is not None)
                 and isinstance(pdf, dict) and re.fullmatch(r"[0-9a-f]{64}", pdf["sha256"])
                 and type(pdf["bytes"]) is int and pdf["name"] == f"{serial}.pdf")
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError(f"invalid run-log packet record {serial}")
    return record


def _read(root: Path, serial: str) -> tuple[dict, str]:
    body = safe_read(_path(root, serial, ".json"), MAX_RECORD_BYTES)
    return _validate(json.loads(body), serial), hashlib.sha256(body).hexdigest()


def _load(root: Path, serial: str) -> dict:
    try:
        return _read(root, serial)[0]
    except FileNotFoundError:
        raise FileNotFoundError("Packet not found.") from None


@dataclass
class _Snapshot:
    records: list[tuple[dict, str]]
    size: int
    sizes: dict[str, int]
    highest: int
    counters: bool


def _scan(root: Path) -> _Snapshot:
    registry = _registry(root)
    snapshot = _Snapshot([], 0, {}, 0, False)
    if not registry.exists():
        return snapshot
    for path in sorted(registry.iterdir()):
        runs._no_links(path)
        if path.name.startswith(".pending-"):


            try:
                if path.stat().st_nlink > 1:
                    path.unlink()
            except (FileNotFoundError, PermissionError):


                pass
            continue
        if not path.is_file():
            continue
        size = path.stat().st_size
        snapshot.size += size
        snapshot.counters = snapshot.counters or path.name == "counters.json"
        match = SERIAL_RE.fullmatch(path.stem)
        if match and path.suffix in (".json", ".pdf"):
            snapshot.highest = max(snapshot.highest, int(match[1]))
            snapshot.sizes[path.stem] = snapshot.sizes.get(path.stem, 0) + size
            if path.suffix == ".json":
                snapshot.records.append(_read(root, path.stem))
    return snapshot


def _number(text: str | None, pattern: re.Pattern) -> int:
    return int(pattern.fullmatch(text)[1]) if text else 0


def _counters(root: Path, snapshot: _Snapshot) -> dict:

    path = _registry(root) / "counters.json"
    counters = {"next_serial": 1, "next_reserved": 1}
    try:
        stored = json.loads(safe_read(path, 4096))
    except FileNotFoundError:
        stored = None
    except ValueError:
        stored = False
    if stored is not None:

        if (not isinstance(stored, dict) or any(type(stored.get(key)) is not int or stored[key] < 1
                                                for key in counters)):
            raise PacketError("The packet counter file is damaged; no packet can be numbered until it is "
                              "restored from the state backup.")
        counters.update({key: stored[key] for key in counters})

    counters["next_serial"] = max(counters["next_serial"], snapshot.highest + 1)
    for record, _ in snapshot.records:
        counters["next_reserved"] = max(counters["next_reserved"], _number(record["reserved"], RESERVED_RE) + 1)
    return counters


def _write_counters(root: Path, counters: dict) -> None:
    runs._atomic(_registry(root) / "counters.json",
                 runs._json({"schema": "waam-run-packet-counters/1", **counters}))


def _belongs(record: dict) -> str | None:

    return record["bound_run"] or record["run"]


def _public(record: dict, *, can_void: bool = False) -> dict:
    view = {key: record[key] for key in (
        "serial", "status", "form", "rev", "layout", "units", "first_layer", "layers", "pages", "run",
        "reserved", "bound_run", "issued_by", "issued_at", "bound_at", "bound_by", "voided_at", "voided_by",
        "void_reason")}
    view.update(row_count=len(record["rows"]), last_layer=record["rows"][-1][0],
                pdf_sha256=record["pdf"]["sha256"], pdf_bytes=record["pdf"]["bytes"],
                can_void=bool(can_void and record["status"] == "issued"))
    return view


def _archived(path: Path) -> dict:

    try:
        data = json.loads(safe_read(path, runs.MAX_FILE_BYTES))
    except (OSError, ValueError):
        raise PacketError(f"The run file {path.name} could not be read; nothing was issued.") from None
    return data if isinstance(data, dict) else {}


def _job_tables(record: dict) -> list[str]:
    return [item["name"] for item in record.get("files", [])
            if item.get("name", "").endswith(".passes.json") and re.search(rf"_{runs.SEQ}_(WELD|CYCLE)-JOB", item["name"])
            and runs.valid_file_name(record["run"], item["name"])]


def _planned(root: Path, workspace: str, record: dict) -> tuple[dict[int, set[int]], list[str]]:

    if record.get("human_log"):
        planned, tables = {}, []
        for link in record["links"]:
            if link["active"] and link["role"] == "contributes":
                source = link["archive"]
                with runs._lock(source["workspace"], root):
                    raw = run_log_store._read(root, source["workspace"], source["run"])[0]
                    rows, names = _planned(root, source["workspace"], raw)
                for layer, passes in rows.items():
                    planned.setdefault(layer, set()).update(passes)
                tables.extend(names)
        return planned, tables
    folder = runs._folder(root, workspace, record["run"])
    planned: dict[int, set[int]] = {}
    tables = _job_tables(record)
    for name in tables:
        data = _archived(folder / name)
        for row in data.get("passes") or []:
            layer, bead = (row.get("layer"), row.get("bead")) if isinstance(row, dict) else (None, None)
            if type(layer) is int and type(bead) is int and 0 <= layer <= MAX_LAYER_NUMBER and 1 <= bead <= 999:
                planned.setdefault(layer, set()).add(bead)
    return planned, tables


def _rows(planned: dict[int, set[int]], first_layer: int, layers: int) -> list[list[int]]:

    return [[layer, number] for layer in range(first_layer, first_layer + layers)
            for number in sorted(planned.get(layer) or {1})]


def plan_summary(planned: dict[int, set[int]], tables: list[str]) -> dict | None:
    if not planned:
        return None
    return {"first_layer": min(planned), "last_layer": max(planned),
            "rows": sum(len(passes) for passes in planned.values()), "tables": tables}


def _finite(value) -> float | None:
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    return float(value) if runs._finite(value) else None


def _setup_sources(root: Path, workspace: str, record: dict) -> tuple[dict, dict, dict, dict]:
    if record.get("human_log"):
        return record.get("setup") or {}, {}, {}, {}
    sidecar = {}
    export = next((item["name"] for item in reversed(record.get("files", []))
                   if item.get("kind") in ("WELD-JOB", "CYCLE-JOB") and item.get("name", "").endswith(".json")
                   and not item["name"].endswith(".passes.json")), None)
    if export and runs.valid_file_name(record["run"], export):
        sidecar = _archived(runs._folder(root, workspace, record["run"]) / export)
    summary = sidecar.get("summary") if isinstance(sidecar.get("summary"), dict) else {}
    params = sidecar.get("params") if isinstance(sidecar.get("params"), dict) else {}
    setup = record.get("setup") if isinstance(record.get("setup"), dict) else {}
    return setup, sidecar, params, summary


def _test_job(root: Path, workspace: str, record: dict) -> bool:

    if record.get("human_log"):
        for link in record["links"]:
            if link["active"] and link["role"] == "contributes":
                source = link["archive"]
                with runs._lock(source["workspace"], root):
                    if _test_job(root, source["workspace"], run_log_store._read(root, source["workspace"], source["run"])[0]):
                        return True
        return False
    export = next((item["name"] for item in reversed(record.get("files", []))
                   if item.get("kind") == "WELD-JOB" and item.get("name", "").endswith(".json")
                   and not item["name"].endswith(".passes.json")), None)
    if not export or not runs.valid_file_name(record["run"], export):
        return False
    params = _archived(runs._folder(root, workspace, record["run"]) / export).get("params")
    return isinstance(params, dict) and params.get("test_job") is True


def _setup(root: Path, workspace: str, record: dict, units: str) -> list[list[str]]:

    imperial = units == "imperial"
    items: list[list[str]] = []

    def add(label, value):
        if value is not None and str(value).strip():
            items.append([label, str(value).strip()[:60]])

    def length(mm):
        return None if mm is None else f"{mm:g} mm" + (f" ({mm / 25.4:.3f} in)" if imperial else "")

    setup, sidecar, params, summary = _setup_sources(root, workspace, record)
    if isinstance(sidecar.get("job"), str):
        add("Job", sidecar["job"])
    asf = summary.get("asf")
    if isinstance(asf, list) and asf and all(type(n) is int for n in asf):
        add("ASF# (job)", ", ".join(str(n) for n in asf))
    add("Arc file", setup.get("arc_file"))
    wfs = _finite(params.get("wfs"))
    add("WFS (job)", None if wfs is None else f"{wfs:g} in/min" + ("" if imperial else f" ({wfs * 0.0254:.2f} m/min)"))
    feed = _finite(setup.get("wire_feed_m_min"))
    add("WFS", None if feed is None else f"{feed:g} m/min" + (f" ({feed / 0.0254:.0f} in/min)" if imperial else ""))
    travel = _finite(params.get("travel"))
    add("Travel (job)", None if travel is None else f"{travel:g} mm/min" + (f" ({travel / 25.4:.1f} in/min)" if imperial else ""))
    travel = _finite(setup.get("travel_mm_min"))
    add("Travel", None if travel is None else f"{travel:g} mm/min" + (f" ({travel / 25.4:.1f} in/min)" if imperial else ""))
    add("Weld CTWD (job)", length(_finite(summary.get("weld_ctwd_mm"))))
    add("CTWD", length(_finite(setup.get("ctwd_mm"))))
    add("Wire", setup.get("wire_material"))
    add("Wire Ø", length(_finite(setup.get("wire_diameter_mm"))))
    if isinstance(params.get("filler"), str):
        add("Filler (job)", params["filler"])
    add("Gas", setup.get("shielding_gas"))
    flow = _finite(setup.get("gas_flow_l_min"))
    add("Gas flow", None if flow is None else f"{flow:g} L/min" + (f" ({flow / 0.4719:.1f} CFH)" if imperial else ""))
    volts = _finite(setup.get("voltage_v"))
    add("Set voltage", None if volts is None else f"{volts:g} V")
    add("Specimen", setup.get("specimen_id"))
    add("Substrate", setup.get("substrate_id"))
    add("Material", setup.get("material"))
    bounds = summary.get("layers")
    if isinstance(bounds, list) and len(bounds) == 2 and all(type(n) is int for n in bounds):
        add("Job layers", f"{bounds[0]}–{bounds[1]}")
    return items


def _general(root: Path, workspace: str, record: dict, units: str) -> dict[str, str]:

    imperial = units == "imperial"
    setup, _, params, summary = _setup_sources(root, workspace, record)
    values: dict[str, str] = {}

    def number(value: float, places: int) -> str:
        text = f"{value:.{places}f}"
        if places:
            text = text.rstrip("0").rstrip(".")
        return "0" if text == "-0" else text

    def add(key: str, value, *, job: bool = False) -> None:
        if value is None or not str(value).strip():
            return
        text = str(value).strip()
        suffix = " (job)" if job else ""
        values[key] = text[:60 - len(suffix)] + suffix

    feed = _finite(setup.get("wire_feed_m_min"))
    if feed is not None:
        add("wfs", number(feed / 0.0254, 0) if imperial else number(feed, 2))
    else:
        feed = _finite(params.get("wfs"))
        if feed is not None:
            add("wfs", number(feed, 0) if imperial else number(feed * 0.0254, 2), job=True)

    voltage = _finite(setup.get("voltage_v"))
    add("voltage", None if voltage is None else number(voltage, 1))
    add("gas", setup.get("shielding_gas"))
    flow = _finite(setup.get("gas_flow_l_min"))
    if flow is not None:
        add("gas_flow", number(flow / 0.4719, 1) if imperial else number(flow, 1))

    travel = _finite(setup.get("travel_mm_min"))
    if travel is not None:
        add("travel", number(travel / 25.4, 1) if imperial else number(travel, 0))
    else:
        travel = _finite(params.get("travel"))
        if travel is not None:
            add("travel", number(travel / 25.4, 1) if imperial else number(travel, 0), job=True)

    ctwd = _finite(setup.get("ctwd_mm"))
    ctwd_job = False
    if ctwd is None:
        ctwd = _finite(summary.get("weld_ctwd_mm"))
        ctwd_job = ctwd is not None
    if ctwd is not None:
        add("ctwd", number(ctwd / 25.4, 3) if imperial else number(ctwd, 1), job=ctwd_job)

    material = setup.get("wire_material")
    material = material.strip() if isinstance(material, str) and material.strip() else None
    material_job = False
    if material is None and isinstance(params.get("filler"), str) and params["filler"].strip():
        material = params["filler"].strip()
        material_job = True
    diameter = _finite(setup.get("wire_diameter_mm"))
    diameter_text = None
    if diameter is not None:
        diameter_text = ((number(diameter / 25.4, 3) + " in") if imperial
                         else (number(diameter, 2) + " mm"))
    add("wire", " ".join(part for part in (material, diameter_text) if part), job=material_job)

    weave = summary.get("weave")
    if isinstance(weave, list) and all(type(item) is int for item in weave):
        add("weave", "YES" if weave else "NO")
        if weave:
            add("weave_type", "WEV# " + ", ".join(str(item) for item in weave), job=True)
    return values


def _row(record: dict, revision: str) -> tuple:
    record = run_log_store._catalog_copy(record)
    return (record["serial"], record["status"], _belongs(record), record["reserved"], record["form"],
            record["rev"], record["layout"], record["units"], record["first_layer"], record["layers"],
            len(record["rows"]), record["pages"], record["issued_by"], record["issued_at"], record["bound_at"],
            record["bound_by"], record["voided_at"], record["voided_by"], record["void_reason"],
            record["pdf"]["sha256"], revision, runs._json(record).decode("utf-8"))


def _refresh(connection, root: Path) -> int:
    with _LOCK:
        records = _scan(root).records
    current = {record["serial"]: (record, revision) for record, revision in records}
    known = {row["serial"]: row["revision"] for row in connection.execute("SELECT serial, revision FROM packets")}
    with connection:

        connection.executemany("DELETE FROM packets WHERE serial = ?", [(serial,) for serial in known.keys() - current.keys()])
        for serial, (record, revision) in current.items():
            if known.get(serial) != revision:
                connection.execute("DELETE FROM packets WHERE serial = ?", (serial,))
                connection.execute(_INSERT, _row(record, revision))
    return len(current)


def refresh_packets(root: Path) -> int:

    with run_log_store._CATALOG_LOCK, run_log_store._database(root) as connection:
        return _refresh(connection, root)


def _select(root: Path, statement: str, parameters: tuple) -> list[str]:
    with run_log_store._CATALOG_LOCK, run_log_store._database(root) as connection:
        _refresh(connection, root)
        return [row["serial"] for row in connection.execute(statement, parameters)]


def _refresh_after_write(root: Path) -> None:
    try:
        refresh_packets(root)
    except (OSError, ValueError) as exc:
        raise run_log_store.CatalogError("Packet recorded in its registry, but the SQL refresh failed. "
                                         "Reload the packet list before retrying.") from exc


def _whole(value, label: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise PacketError(f"{label} must be a whole number from {low} to {high}.")
    return value


def _limits(entries: list[dict], sizes: dict[str, int], actor: str, run: str | None, pages: int,
            moment: dt.datetime) -> None:
    mine = [entry for entry in entries if entry["issued_by"] == actor]
    recent = sum(entry["pages"] for entry in mine
                 if dt.timedelta(0) <= moment - _moment(entry["issued_at"]) < dt.timedelta(hours=1))
    if recent + pages > MAX_PAGES_PER_HOUR:
        raise LimitError(f"Packet limit: {MAX_PAGES_PER_HOUR} pages per hour for one account ({recent} in the last "
                         f"hour, {pages} more asked). Try again later or choose fewer layers.")
    used = sum(sizes.get(entry["serial"], entry["pages"] * _PAGE_BYTES) for entry in mine)
    if used + pages * _PAGE_BYTES > MAX_ACCOUNT_BYTES:
        raise LimitError("Your packets fill your account's share of the packet registry; ask an administrator.")
    if run is None:
        spares = sum(1 for entry in mine if entry["reserved"] and entry["status"] == "issued")
        if spares >= MAX_OPEN_SPARES:
            raise LimitError(f"You already hold {MAX_OPEN_SPARES} unused spare packets. Use or void one first.")
    elif sum(1 for entry in entries if _belongs(entry) == run and entry["status"] != "void") >= MAX_RUN_PACKETS:
        raise LimitError(f"This run already has {MAX_RUN_PACKETS} packets. Void unused ones first.")


def _signing_key(key_path: Path, used: bool) -> bytes:


    try:
        return load_key(key_path)
    except KeyMissing as exc:
        if used:
            raise KeyUnavailable(f"{exc} Packets were issued under it, so no new key is made; "
                                 "nothing was issued.") from None
    return load_key(key_path, create=True)


def _allocate(root: Path, actor: str, *, run: str | None, rows: list[list[int]], setup: list,
              general: dict[str, str], test_job: bool, plan: dict | None, units: str, first_layer: int, layers: int,
              key_path: Path, moment: dt.datetime) -> tuple[dict, bytes]:

    from . import run_packet_pdf
    issue_layout = ISSUE_LAYOUT
    pages = layout_spec.pages_for(len(rows), issue_layout)
    if pages > MAX_PAGES:
        raise PacketError(f"That packet would be {pages} pages; the limit is {MAX_PAGES}. Choose fewer layers.")
    with _registry_lock(root):
        snapshot = _scan(root)
        entries = [record for record, _ in snapshot.records] + list(_PENDING.values())
        _limits(entries, snapshot.sizes, actor, run, pages, moment)
        if snapshot.size > MAX_REGISTRY_BYTES:
            raise PacketError("The packet registry is full; nothing was issued.")
        key = _signing_key(key_path, bool(snapshot.records or snapshot.highest or snapshot.counters or _PENDING))
        counters = _counters(root, snapshot)
        serial = f"RL-{counters['next_serial']:06d}"
        reserved = None if run else f"RN-{counters['next_reserved']:06d}"
        for path in (_path(root, serial, ".json"), _path(root, serial, ".pdf")):
            if path.exists():
                raise PacketError(f"Packet {serial} already exists; the registry needs attention.")


        _write_counters(root, {"next_serial": counters["next_serial"] + 1,
                               "next_reserved": counters["next_reserved"] + (0 if run else 1)})
        record = {"schema": SCHEMA, "serial": serial, "nonce": new_nonce(), "status": "issued",
                  "form": layout_spec.FORM, "rev": _REVISIONS[issue_layout], "layout": issue_layout, "units": units,
                  "first_layer": first_layer, "layers": layers, "rows": rows,
                  "rows_per_page": layout_spec.rows_per_page(issue_layout), "pages": pages,
                  "run": run, "reserved": reserved,
                  "bound_run": None, "issued_by": actor, "issued_at": moment.isoformat(), "bound_at": None,
                  "bound_by": None, "voided_at": None, "voided_by": None, "void_reason": None,
                  "setup": setup, "plan": plan, "key_id": key_id(key), "renderer": run_packet_pdf.versions(),
                  "history": [{"action": "issue", "by": actor, "at": moment.isoformat()}]}
        if issue_layout >= 2:
            record["general"] = general
        if issue_layout >= 3 and run is not None and test_job:
            record["test_job"] = True

        _PENDING[serial] = {key: record[key] for key in ("serial", "issued_by", "issued_at", "pages", "run",
                                                           "reserved", "bound_run", "status")}
    return record, key


def _payloads(record: dict, key: bytes) -> list[str]:
    return [qr_payload(record["serial"], record["nonce"], page, record["pages"], record["units"], key,
                       form=record["form"], rev=record["rev"], layout=record["layout"])
            for page in range(1, record["pages"] + 1)]


def _render(record: dict, key: bytes) -> bytes:
    from . import run_packet_pdf
    pdf = run_packet_pdf.render(record, _payloads(record, key))
    if len(pdf) > MAX_PDF_BYTES:
        raise PacketError("That packet's PDF is too large; choose fewer layers.")
    record["pdf"] = {"name": f"{record['serial']}.pdf", "sha256": hashlib.sha256(pdf).hexdigest(), "bytes": len(pdf)}
    _validate(record, record["serial"])
    return pdf


def _publish(root: Path, record: dict, pdf: bytes) -> None:
    serial = record["serial"]
    with _registry_lock(root):
        try:
            _link_new(_path(root, serial, ".pdf"), pdf)
            try:
                _link_new(_path(root, serial, ".json"), runs._json(record))
            except BaseException:
                _path(root, serial, ".pdf").unlink()
                raise
        except FileExistsError:
            raise PacketError(f"Packet {serial} already exists in the registry (restored or written by another "
                              "process); it was not replaced and nothing was issued.") from None
        finally:
            _PENDING.pop(serial, None)


def _open_run(root: Path, workspace: str, run: str, actor: str, admin: bool) -> dict:
    record, _ = run_log_store._read(root, workspace, run)
    if record["status"] != "open" or runs._sealed(root, workspace, record):
        raise PacketError("This run is finished; a finished run cannot gain packets.")
    return record


def issue(root: Path, actor: str, *, layers, units, run=None, first_layer=0, admin=False,
          key_path: Path, now=None) -> dict:

    actor = run_log_store._actor(actor)
    if units not in layout_spec.UNITS:
        raise PacketError("Choose metric or imperial units.")
    layers = _whole(layers, "Layers", 1, MAX_LAYERS)
    first_layer = _whole(first_layer, "First layer", 0, MAX_LAYER_NUMBER - layers + 1)
    if run is not None:
        _entry_identity(run)
    from . import run_packet_pdf
    run_packet_pdf.require()
    moment = runs._now(now)
    refresh_packets(root)
    from . import human_log_compat, human_log_packets
    if human_log_compat.enabled() and run is not None:
        return human_log_packets.issue(root, actor, run, layers=layers, units=units, first_layer=first_layer,
                                       admin=admin, key_path=key_path, now=now)
    options = {"units": units, "first_layer": first_layer, "layers": layers, "key_path": key_path, "moment": moment}
    workspace, can_void = None, True
    if run is None:
        record, key = _allocate(root, actor, run=None, rows=_rows({}, first_layer, layers), setup=[], general={},
                                test_job=False, plan=None, **options)
    else:
        detail = run_log_store.get_run(root, actor, run, admin=admin)
        workspace, can_void = detail["record"]["workspace"], detail["can_manage"]
        with runs._lock(workspace, root):
            current = _open_run(root, workspace, run, actor, admin)
            planned, tables = _planned(root, workspace, current)
            record, key = _allocate(root, actor, run=run, rows=_rows(planned, first_layer, layers),
                                    setup=_setup(root, workspace, current, units),
                                    general=_general(root, workspace, current, units),
                                    test_job=_test_job(root, workspace, current), plan=plan_summary(planned, tables), **options)
    try:
        pdf = _render(record, key)
        if workspace is None:
            _publish(root, record, pdf)
        else:
            with runs._lock(workspace, root):
                _open_run(root, workspace, run, actor, admin)
                _publish(root, record, pdf)
    finally:
        with _LOCK:
            _PENDING.pop(record["serial"], None)
    _refresh_after_write(root)
    return _public(record, can_void=can_void)


def _run_manager(root: Path, actor: str, run: str | None, admin: bool) -> tuple[bool, bool]:

    if run is None:
        return False, False
    try:
        from . import human_log_compat
        read = human_log_compat.get if human_log_compat.enabled() else run_log_store.get_run
        detail = read(root, actor, run, admin=admin)
    except FileNotFoundError:
        return False, False
    return True, detail["can_manage"]


def list_packets(root: Path, actor: str, *, run=None, admin=False, every=False) -> dict:


    actor = run_log_store._actor(actor)
    every = bool(admin and every)
    plan, manage = None, False
    if run:
        from . import human_log_compat
        read = human_log_compat.get if human_log_compat.enabled() else run_log_store.get_run
        detail = read(root, actor, run, admin=admin)
        run = detail["record"]["run"]
        manage = detail["can_manage"]
        serials = _select(root, "SELECT serial FROM packets WHERE run_id = ?", (run,))
        if detail["record"].get("human_log"):
            plan = plan_summary(*_planned(root, detail["record"]["workspace"], detail["record"]))
        elif detail["record"]["status"] == "open":
            workspace = detail["record"]["workspace"]
            with runs._lock(workspace, root):
                try:
                    plan = plan_summary(*_planned(root, workspace, run_log_store._read(root, workspace, run)[0]))
                except PacketError:
                    plan = None
    else:
        serials = _select(root, "SELECT serial FROM packets WHERE reserved IS NOT NULL AND status <> 'bound' "
                          "AND (? = 1 OR issued_by = ?)", (1 if every else 0, actor))
    with _LOCK:
        records = [_load(root, serial) for serial in serials]

    if run:
        shown = [record for record in records if _belongs(record) == run]
    else:
        shown = [record for record in records if record["reserved"] and record["bound_run"] is None
                 and (every or record["issued_by"] == actor)]
    shown.sort(key=lambda record: _number(record["serial"], SERIAL_RE), reverse=True)
    return {"packets": [_public(record, can_void=manage if run else True)
                        for record in shown],
            "plan": plan, "rows_per_page": layout_spec.rows_per_page(ISSUE_LAYOUT), "every_spare": every,
            "can_list_every": bool(admin)}


def _visible(root: Path, actor: str, record: dict, admin: bool) -> tuple[bool, bool]:

    run = _belongs(record)
    if run is None:
        own = admin or record["issued_by"] == actor
        return own, own
    seen, manage = _run_manager(root, actor, run, admin)
    return seen, manage


def packet_pdf(root: Path, actor: str, serial, *, admin=False, key_path: Path) -> tuple[bytes, str]:

    actor = run_log_store._actor(actor)
    serial = _serial(serial)
    with _LOCK:
        record = _load(root, serial)
    if not _visible(root, actor, record, admin)[0]:
        raise PermissionError("This packet is not visible to your account.")
    if record["status"] == "void":
        raise PacketError(f"Packet {serial} is void; issue a new packet instead of reprinting it.")
    expected = record["pdf"]["sha256"]
    with _LOCK:
        try:
            body = safe_read(_path(root, serial, ".pdf"), MAX_PDF_BYTES)
        except (FileNotFoundError, ValueError):
            body = None
    if body is not None and hashlib.sha256(body).hexdigest() == expected:
        return body, record["pdf"]["name"]
    from . import run_packet_pdf
    key = load_keyring(key_path).get(record["key_id"])
    if key is None:
        raise PacketError(f"The stored PDF of {serial} is missing and it was signed with another key; "
                          "restore the PDF or the key from the state backup.")
    again = run_packet_pdf.render(record, _payloads(record, key))
    if hashlib.sha256(again).hexdigest() != expected:
        raise PacketError(f"The stored PDF of {serial} is missing or damaged, and a re-render does not "
                          "reproduce it. Nothing was served; restore it from the state backup.")
    return again, record["pdf"]["name"]


def void(root: Path, actor: str, serial, *, reason, admin=False, now=None) -> dict:

    actor = run_log_store._actor(actor)
    serial = _serial(serial)
    reason = runs._text(reason, "void reason", 200).strip() if isinstance(reason, str) else ""
    if not reason:
        raise PacketError("Give a reason for voiding this packet.")
    moment = runs._now(now).isoformat()
    with _LOCK:
        record = _load(root, serial)
    seen, allowed = _visible(root, actor, record, admin)
    if not seen:
        raise PermissionError("This packet is not visible to your account.")
    if not allowed:
        raise run_log_store.ManageRefused("Only the run's owner or an administrator can void its packets.")
    with _registry_lock(root):
        record = _load(root, serial)
        if record["status"] != "issued":
            raise PacketError(f"Packet {serial} is {record['status']}; only an unused packet can be voided.")
        record.update(status="void", voided_at=moment, voided_by=actor, void_reason=reason)
        record["history"].append({"action": "void", "by": actor, "at": moment, "reason": reason})
        runs._atomic(_path(root, serial, ".json"), runs._json(record))
    _refresh_after_write(root)
    return _public(record)


def _matching(record: dict, page: PacketPage) -> dict:

    if (record["nonce"], record["pages"], record["form"], record["rev"], record["layout"], record["units"]) != (
            page.nonce, page.pages, page.form, page.rev, page.layout, page.units):
        raise QrRefused("mismatch", f"This page does not match packet {page.serial} as issued.")
    if record["status"] == "void":
        raise QrRefused("void", f"Packet {page.serial} is void.")
    return record


def _registered(root: Path, serial: str) -> dict:
    with _LOCK:
        try:
            return _load(root, serial)
        except FileNotFoundError:
            raise QrRefused("unknown", f"Packet {serial} is not in this server's registry.") from None


def resolve_page(root: Path, page: PacketPage) -> dict:

    return _matching(_registered(root, page.serial), page)


def verify_page(root: Path, payload, keyring: Keyring) -> tuple[PacketPage, dict]:

    record = _registered(root, _fields(payload).group(1))
    key = keyring.get(record["key_id"])
    if key is None:
        raise QrRefused("key", f"Packet {record['serial']} was signed with a key this server does not hold; "
                               f"restore it to {KEY_FILE}.")
    page = verify_qr(payload, key)
    return page, _matching(record, page)


def _proven(record: dict, page: PacketPage, keyring: Keyring) -> None:
    key = keyring.get(record["key_id"])
    payload = f"{page.body}:{page.mac}" if page.units in layout_spec.UNITS else ""
    if key is None or not _QR_RE.fullmatch(payload) or not hmac.compare_digest(_mac(key, page.body), page.mac):
        raise QrRefused("signature", "This page's QR code did not verify; scan the printed page again.")
    _matching(record, page)


def bind(root: Path, actor: str, page: PacketPage, run: str, *, key_path: Path, admin=False, now=None) -> dict:


    actor = run_log_store._actor(actor)
    if not isinstance(page, PacketPage):
        raise PacketError("Bind a packet from a scanned page whose QR code verified.")
    serial = _serial(page.serial)
    from . import human_log_compat, human_log_packets
    if human_log_compat.enabled():
        return human_log_packets.bind(root, actor, page, run, key_path=key_path, admin=admin, now=now)
    runs._run_id(run)
    moment = runs._now(now).isoformat()
    keyring = load_keyring(key_path)
    workspace = run_log_store.get_run(root, actor, run, admin=admin)["record"]["workspace"]
    with runs._lock(workspace, root):
        _open_run(root, workspace, run, actor, admin)
        with _registry_lock(root):
            record = _registered(root, serial)
            _proven(record, page, keyring)
            if _belongs(record) not in (None, run):
                raise PacketError(f"Packet {serial} belongs to another run; upload its pages to that run.")
            if record["status"] == "bound":
                return _public(record)
            entry = {"serial": serial, "nonce": record["nonce"], "reserved": record["reserved"],
                     "form": record["form"], "rev": record["rev"], "layout": record["layout"],
                     "units": record["units"], "pages": record["pages"], "pdf_sha256": record["pdf"]["sha256"],
                     "bound_at": moment, "bound_by": actor}
            archived = runs.add_packet(root, workspace, run, entry, audit_actor=actor)
            entry = next(item for item in archived["packets"] if item["serial"] == serial)
            record.update(status="bound", bound_run=run, bound_at=entry["bound_at"], bound_by=entry["bound_by"])
            record["history"].append({"action": "bind", "by": actor, "at": entry["bound_at"], "run": run})
            runs._atomic(_path(root, serial, ".json"), runs._json(record))
    run_log_store._refresh_after_write(root)
    _refresh_after_write(root)
    return _public(record)
