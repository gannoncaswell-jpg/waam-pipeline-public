from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import datetime as dt
import getpass
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import threading
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import zipfile
import zlib

from . import run_log_store, runs
from .accounts import exclusive_file_lock
from .job_archive import safe_read

REGISTRY = "_run-workbooks"
LOCK_FILE = ".lock"
SYNC_LOG = "sync-log.jsonl"
RELEASE_SCHEMA = "waam-run-workbook-release/1"
COPY_SCHEMA = "waam-run-workbook-copy/1"
VERSION_RE = runs.RELEASE_RE
WORKBOOK_ID_RE = runs.WORKBOOK_ID_RE
PUSH_ID_RE = re.compile(r"[0-9a-f]{32}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
XLSM_TYPE = "application/vnd.ms-excel.sheet.macroEnabled.12"
MACRO_MAIN = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
CONTENT_TYPES = "[Content_Types].xml"
ROOT_RELS = "_rels/.rels"
VBA_PART = "xl/vbaProject.bin"
CUSTOM_PART = "docProps/custom.xml"
CUSTOM_TYPE = "application/vnd.openxmlformats-officedocument.custom-properties+xml"
CUSTOM_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/custom-properties"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
PROPS_NS = "http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"
VT_NS = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
FMTID = "{D5CDD505-2E9C-101B-9397-08002B2CF9AE}"
PROPERTY_NAMES = ("WAAMWorkbookID", "WAAMServer", "WAAMAccount", "WAAMRelease", "WAAMCodeSHA256")
MAX_XLSM_BYTES = 20 * 1024 * 1024
MAX_MEMBERS = 2000
MAX_UNCOMPRESSED = 200 * 1024 * 1024
MAX_RATIO = 200
RATIO_FLOOR = 1024 * 1024
MAX_XML_BYTES = 4 * 1024 * 1024
MAX_RECORD_BYTES = 256 * 1024
MAX_RESULT_BYTES = 2 * 1024 * 1024
RESULTS_BUDGET = 32 * 1024 * 1024
MAX_PUSH_IDS = 256
MAX_COPIES_PER_HOUR = 20
MAX_COPIES = 50000
MAX_SYNC_LOG_BYTES = 64 * 1024 * 1024
LOCK_TIMEOUT_S = 15.0
DEFAULT_SAVES = Path(__file__).resolve().parents[2] / "saves"
RETIRED = "This workbook copy (or release) is retired; download a current workbook from Run Logs."
_DECLARATION = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
_PREFIXES = {PROPS_NS: "", VT_NS: "vt:"}
_RELEASE_KEYS = ("schema", "version", "file_sha256", "code_sha256", "size", "published_at", "published_by",
                 "retired_at", "retired_reason")
_COPY_KEYS = ("schema", "workbook_id", "account", "release", "release_sha256", "code_sha256", "copy_sha256",
              "server", "issued_at", "retired_at", "retired_by", "retired_reason", "last_sync_at", "push_ids")
_SYNC_KEYS = ("at", "account", "workbook", "release", "code_sha256", "action", "dataset", "run", "push_id", "rows",
              "status", "detail")
_SYNC_LOG_RE = re.compile(r"sync-log(?:\.([1-9][0-9]{0,8}))?\.jsonl")

_LOCK = threading.RLock()
_HELD = [0]


class WorkbookError(ValueError):
    pass


class LimitError(WorkbookError):
    pass


class Unavailable(RuntimeError):
    pass


class SyncRefused(Exception):


    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _registry(root: Path) -> Path:
    path = Path(root).absolute() / REGISTRY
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


def _folder(root: Path, name: str) -> Path:
    path = _registry(root) / name
    runs._no_links(path)
    return path


def _fsync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _publish_new(path: Path, body: bytes) -> None:


    runs._no_links(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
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


def _entries(folder: Path) -> list[Path]:


    if not folder.exists():
        return []
    found = []
    for path in sorted(folder.iterdir()):
        runs._no_links(path)
        if path.name.startswith(".pending-"):
            try:
                if path.stat().st_nlink > 1:
                    path.unlink()
            except FileNotFoundError:
                pass
            continue
        if path.is_file():
            found.append(path)
    return found


def _moment(value) -> dt.datetime:
    moment = dt.datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("timestamp without a zone")
    return moment


def _version(value) -> str:
    if not isinstance(value, str) or not VERSION_RE.fullmatch(value):
        raise WorkbookError("A release version is MAJOR.MINOR.PATCH, e.g. 1.0.0 (no 'v' or leading zeros).")
    return value


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _workbook_id(value) -> str:
    if not isinstance(value, str) or not WORKBOOK_ID_RE.fullmatch(value):
        raise WorkbookError("A workbook copy id looks like WB- and 26 letters and digits.")
    return value


def new_workbook_id() -> str:

    return "WB-" + base64.b32encode(secrets.token_bytes(16)).decode("ascii").rstrip("=")


def _optional_text(value) -> bool:
    return value is None or isinstance(value, str)


def _valid_release(record, version: str) -> dict:
    try:
        valid = (set(record) == set(_RELEASE_KEYS) and record["schema"] == RELEASE_SCHEMA
                 and record["version"] == version and SHA256_RE.fullmatch(record["file_sha256"])
                 and SHA256_RE.fullmatch(record["code_sha256"]) and type(record["size"]) is int
                 and 0 < record["size"] <= MAX_XLSM_BYTES and _moment(record["published_at"])
                 and isinstance(record["published_by"], str)
                 and (record["retired_at"] is None or _moment(record["retired_at"]))
                 and _optional_text(record["retired_reason"]))
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError(f"invalid workbook release record {version}")
    return record


def _valid_copy(record, workbook_id: str) -> dict:
    try:
        valid = (set(record) == set(_COPY_KEYS) and record["schema"] == COPY_SCHEMA
                 and record["workbook_id"] == workbook_id and isinstance(record["account"], str)
                 and VERSION_RE.fullmatch(record["release"])
                 and all(SHA256_RE.fullmatch(record[key]) for key in ("release_sha256", "code_sha256", "copy_sha256"))
                 and isinstance(record["server"], str) and _moment(record["issued_at"])
                 and all(record[key] is None or _moment(record[key]) for key in ("retired_at", "last_sync_at"))
                 and _optional_text(record["retired_by"]) and _optional_text(record["retired_reason"])
                 and isinstance(record["push_ids"], list) and len(record["push_ids"]) <= MAX_PUSH_IDS
                 and all(isinstance(item, str) and PUSH_ID_RE.fullmatch(item) for item in record["push_ids"]))
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError(f"invalid workbook copy record {workbook_id}")
    return record


def _read_record(path: Path) -> tuple[dict, str]:
    body = safe_read(path, MAX_RECORD_BYTES)
    return json.loads(body), hashlib.sha256(body).hexdigest()


def _release_path(root: Path, version: str, suffix: str) -> Path:
    return _folder(root, "releases") / f"{_version(version)}{suffix}"


def _copy_path(root: Path, workbook_id: str) -> Path:
    return _folder(root, "copies") / f"{_workbook_id(workbook_id)}.json"


def _load_release(root: Path, version: str) -> dict:
    record, _ = _read_record(_release_path(root, version, ".json"))
    return _valid_release(record, version)


def _load_copy(root: Path, workbook_id: str) -> dict:
    record, _ = _read_record(_copy_path(root, workbook_id))
    return _valid_copy(record, workbook_id)


def _records(folder: Path, pattern: re.Pattern, valid) -> list[tuple[dict, str]]:


    found = []
    for path in _entries(folder):
        if path.suffix == ".json" and pattern.fullmatch(path.stem):
            try:
                record, revision = _read_record(path)
                found.append((valid(record, path.stem), revision))
            except (OSError, ValueError) as exc:
                print(f"[waam] run-log workbook registry: skipped {folder.name}/{path.name} "
                      f"({type(exc).__name__}: {exc})", file=sys.stderr, flush=True)
    return found


def _releases(root: Path) -> list[tuple[dict, str]]:
    found = _records(_folder(root, "releases"), VERSION_RE, _valid_release)
    return sorted(found, key=lambda item: _version_key(item[0]["version"]), reverse=True)


def _copies(root: Path) -> list[tuple[dict, str]]:
    return _records(_folder(root, "copies"), WORKBOOK_ID_RE, _valid_copy)


def _current(root: Path) -> dict | None:
    return next((record for record, _ in _releases(root) if record["retired_at"] is None), None)


def _write_copy(root: Path, record: dict) -> None:
    body = runs._json(_valid_copy(record, record["workbook_id"]))
    if len(body) > MAX_RECORD_BYTES:
        raise ValueError("workbook copy record too large")
    runs._atomic(_copy_path(root, record["workbook_id"]), body)


def _public_release(record: dict | None) -> dict | None:
    if record is None:
        return None
    return {key: record[key] for key in ("version", "file_sha256", "code_sha256", "size", "published_at",
                                         "retired_at", "retired_reason")}


def _public_copy(record: dict, *, can_retire: bool = False) -> dict:
    view = {key: record[key] for key in _COPY_KEYS if key not in ("schema", "push_ids")}
    view.update(pushes=len(record["push_ids"]), can_retire=bool(can_retire and record["retired_at"] is None))
    return view


def _check_members(infos: list[zipfile.ZipInfo]) -> None:
    if len(infos) > MAX_MEMBERS:
        raise WorkbookError(f"The workbook holds more than {MAX_MEMBERS} members.")
    seen, total = set(), 0
    for info in infos:

        name = info.orig_filename
        parts = name.rstrip("/").split("/")
        if (not name or name != info.filename or name.startswith("/") or "\\" in name or ":" in name
                or any(ord(character) < 32 or ord(character) == 127 for character in name)
                or any(part in ("", ".", "..") for part in parts)):
            raise WorkbookError("The workbook holds a member with an unsafe name (absolute, '..' or a backslash).")
        if name.casefold() in seen:
            raise WorkbookError("The workbook names one member twice.")
        seen.add(name.casefold())
        if info.flag_bits & 0x1:
            raise WorkbookError("The workbook holds an encrypted member.")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise WorkbookError("The workbook uses a compression method Excel does not write.")
        total += info.file_size
        if info.file_size > RATIO_FLOOR and info.file_size > MAX_RATIO * max(info.compress_size, 1):
            raise WorkbookError(f"A workbook member expands more than {MAX_RATIO}:1; refused as a zip bomb.")
    if total > MAX_UNCOMPRESSED:
        raise WorkbookError(f"The workbook expands to more than {MAX_UNCOMPRESSED // 1024 // 1024} MB.")


def _open_zip(body) -> zipfile.ZipFile:
    if not isinstance(body, bytes) or not body:
        raise WorkbookError("Choose a workbook file.")
    if len(body) > MAX_XLSM_BYTES:
        raise WorkbookError(f"The workbook is larger than {MAX_XLSM_BYTES // 1024 // 1024} MB.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError):
        raise WorkbookError("The file is not a workbook package (.xlsm is a zip archive).") from None
    try:
        _check_members(archive.infolist())
    except BaseException:
        archive.close()
        raise
    return archive


def _member(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    try:
        with archive.open(info) as source:
            data = source.read(info.file_size + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError, ValueError):
        raise WorkbookError(f"Workbook member {info.filename} is damaged.") from None
    if len(data) != info.file_size:
        raise WorkbookError(f"Workbook member {info.filename} is damaged.")
    return data


def _xml(data: bytes, name: str) -> tuple[ET.Element, str, bool]:

    if len(data) > MAX_XML_BYTES:
        raise WorkbookError(f"{name} is larger than {MAX_XML_BYTES // 1024 // 1024} MB.")
    bom = data.startswith(b"\xef\xbb\xbf")
    try:
        text = data[3 if bom else 0:].decode("utf-8")
    except UnicodeDecodeError:
        raise WorkbookError(f"{name} is not UTF-8 XML.") from None
    declared = re.match(r"\s*<\?xml[^>]*?\bencoding\s*=\s*[\"']([^\"']*)", text)
    if declared and declared[1].casefold() not in ("utf-8", "utf8"):
        raise WorkbookError(f"{name} is not UTF-8 XML.")

    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise WorkbookError(f"{name} declares a DTD or entity, which no workbook part needs.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        raise WorkbookError(f"{name} is not well-formed XML.") from None
    return root, text, bom


def _append_child(data: bytes, name: str, root_name: str, element: str) -> bytes:

    _, text, bom = _xml(data, name)
    match = re.search(rf"</(?:([A-Za-z_][\w.-]*):)?{root_name}\s*>\s*\Z", text)
    if match is None:
        raise WorkbookError(f"{name} cannot be stamped: its root element has no closing tag.")
    if match[1]:
        element = "<" + match[1] + ":" + element[1:]
    body = (b"\xef\xbb\xbf" if bom else b"") + (text[:match.start()] + element + text[match.start():]).encode("utf-8")
    _xml(body, name)
    return body


def _ensure_override(data: bytes) -> bytes:
    root = _xml(data, CONTENT_TYPES)[0]
    if root.tag != f"{{{CT_NS}}}Types":
        raise WorkbookError(f"{CONTENT_TYPES} is not an OPC content-types part.")
    declared = [item.get("ContentType") for item in root.findall(f"{{{CT_NS}}}Override")
                if (item.get("PartName") or "").casefold() == "/" + CUSTOM_PART.casefold()]
    if declared:
        if declared != [CUSTOM_TYPE]:
            raise WorkbookError(f"{CONTENT_TYPES} declares {CUSTOM_PART} with another content type.")
        return data
    return _append_child(data, CONTENT_TYPES, "Types", f'<Override PartName="/{CUSTOM_PART}" ContentType="{CUSTOM_TYPE}"/>')


def _ensure_relationship(data: bytes) -> bytes:
    root = _xml(data, ROOT_RELS)[0]
    if root.tag != f"{{{REL_NS}}}Relationships":
        raise WorkbookError(f"{ROOT_RELS} is not an OPC relationships part.")
    items = root.findall(f"{{{REL_NS}}}Relationship")
    custom = [item for item in items if item.get("Type") == CUSTOM_REL]
    if custom:
        if (len(custom) != 1 or custom[0].get("TargetMode") == "External"
                or (custom[0].get("Target") or "").lstrip("/") != CUSTOM_PART):
            raise WorkbookError(f"{ROOT_RELS} points custom properties somewhere other than {CUSTOM_PART}.")
        return data
    ids = {item.get("Id") for item in items}
    number = 1
    while f"rId{number}" in ids:
        number += 1
    return _append_child(data, ROOT_RELS, "Relationships",
                         f'<Relationship Id="rId{number}" Type="{CUSTOM_REL}" Target="{CUSTOM_PART}"/>')


def _escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
            .replace("\r", "&#13;"))


def _serialize(element: ET.Element, depth: int = 0) -> str:
    uri, _, local = element.tag[1:].partition("}") if element.tag.startswith("{") else ("", "", "")
    if depth > 16 or uri not in _PREFIXES or any(key.startswith("{") for key in element.attrib):
        raise WorkbookError(f"{CUSTOM_PART} holds a property this server cannot keep.")
    name = _PREFIXES[uri] + local
    attributes = "".join(f' {key}="{_escape(value)}"' for key, value in element.attrib.items())
    inner = _escape(element.text or "") + "".join(_serialize(child, depth + 1) + _escape(child.tail or "")
                                                  for child in element)
    return f"<{name}{attributes}>{inner}</{name}>"


def _custom_xml(existing: bytes | None, properties: dict[str, str]) -> bytes:

    ours = {name.casefold() for name in properties}
    kept, pids = [], set()
    if existing is not None:
        root = _xml(existing, CUSTOM_PART)[0]
        if root.tag != f"{{{PROPS_NS}}}Properties":
            raise WorkbookError(f"{CUSTOM_PART} is not a custom-properties part.")
        for item in root:
            name, pid = item.get("name") or "", item.get("pid") or ""
            if item.tag != f"{{{PROPS_NS}}}property" or not name or len(item) != 1 or not re.fullmatch(r"[0-9]{1,9}", pid):
                raise WorkbookError(f"{CUSTOM_PART} holds a property this server cannot keep.")
            if name.casefold() in ours:
                continue
            if int(pid) < 2 or int(pid) in pids:
                raise WorkbookError(f"{CUSTOM_PART} numbers two properties alike.")
            pids.add(int(pid))
            kept.append(_serialize(item))
    parts = [_DECLARATION, f'<Properties xmlns="{PROPS_NS}" xmlns:vt="{VT_NS}">', *kept]
    pid = max(pids, default=1) + 1
    for offset, (name, value) in enumerate(properties.items()):
        parts.append(f'<property fmtid="{FMTID}" pid="{pid + offset}" name="{_escape(name)}">'
                     f"<vt:lpwstr>{_escape(value)}</vt:lpwstr></property>")
    parts.append("</Properties>")
    return "".join(parts).encode("utf-8")


def _clone(info: zipfile.ZipInfo) -> zipfile.ZipInfo:
    clone = zipfile.ZipInfo(info.filename, date_time=info.date_time)
    clone.compress_type = info.compress_type
    clone.comment = info.comment
    clone.external_attr = info.external_attr
    clone.internal_attr = info.internal_attr
    clone.create_system = info.create_system
    return clone


def inspect(body: bytes) -> dict:

    with _open_zip(body) as archive:
        infos = archive.infolist()
        names = {info.filename: info for info in infos}
        for required, what in ((CONTENT_TYPES, CONTENT_TYPES), (ROOT_RELS, ROOT_RELS),
                               (VBA_PART, f"VBA project ({VBA_PART}); it is not a macro-enabled workbook")):
            if required not in names:
                raise WorkbookError(f"The workbook has no {what}.")
        root = _xml(_member(archive, names[CONTENT_TYPES]), CONTENT_TYPES)[0]
        if root.tag != f"{{{CT_NS}}}Types":
            raise WorkbookError(f"{CONTENT_TYPES} is not an OPC content-types part.")
        main = [item.get("PartName") or "" for item in root.findall(f"{{{CT_NS}}}Override")
                if item.get("ContentType") == MACRO_MAIN]
        if len(main) != 1 or not main[0].startswith("/") or main[0][1:] not in names:
            raise WorkbookError(f"{CONTENT_TYPES} does not declare one macro-enabled workbook part ({MACRO_MAIN}).")
        code = None
        for info in infos:
            data = _member(archive, info)
            if info.filename == VBA_PART:
                code = hashlib.sha256(data).hexdigest()
    return {"code_sha256": code, "members": len(infos)}


def _property_text(name, value) -> None:
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}", name)
            or not isinstance(value, str) or len(value) > 1024
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise WorkbookError("A stamped property is a short single-line text.")


def stamp(body: bytes, properties: dict[str, str]) -> bytes:


    if not isinstance(properties, dict) or not properties:
        raise WorkbookError("Nothing to stamp.")
    for name, value in properties.items():
        _property_text(name, value)
    with _open_zip(body) as archive:
        infos = archive.infolist()
        names = {info.filename: info for info in infos}
        if CONTENT_TYPES not in names or ROOT_RELS not in names:
            raise WorkbookError(f"The workbook has no {CONTENT_TYPES} or {ROOT_RELS}.")
        existing = _member(archive, names[CUSTOM_PART]) if CUSTOM_PART in names else None
        replaced = {CONTENT_TYPES: _ensure_override(_member(archive, names[CONTENT_TYPES])),
                    ROOT_RELS: _ensure_relationship(_member(archive, names[ROOT_RELS])),
                    CUSTOM_PART: _custom_xml(existing, properties)}
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as target:
            for info in infos:
                data = replaced.get(info.filename)
                target.writestr(_clone(info), _member(archive, info) if data is None else data)
            if CUSTOM_PART not in names:
                added = zipfile.ZipInfo(CUSTOM_PART, date_time=infos[0].date_time if infos else (1980, 1, 1, 0, 0, 0))
                added.compress_type = zipfile.ZIP_DEFLATED
                target.writestr(added, replaced[CUSTOM_PART])
            target.comment = archive.comment
    return output.getvalue()


def read_properties(body: bytes) -> dict[str, str]:

    with _open_zip(body) as archive:
        names = {info.filename: info for info in archive.infolist()}
        if CUSTOM_PART not in names:
            return {}
        root = _xml(_member(archive, names[CUSTOM_PART]), CUSTOM_PART)[0]
    return {item.get("name"): "".join(item[0].itertext()) for item in root if len(item) == 1 and item.get("name")}


def vba_sha256(body: bytes) -> str:
    with _open_zip(body) as archive:
        names = {info.filename: info for info in archive.infolist()}
        if VBA_PART not in names:
            raise WorkbookError("The workbook has no VBA project.")
        return hashlib.sha256(_member(archive, names[VBA_PART])).hexdigest()


def publish(root: Path, body: bytes, version, *, by: str, now=None) -> tuple[dict, bool]:


    version = _version(version)
    by = runs._text(by, "publisher", 320).strip() if isinstance(by, str) else ""
    if not by:
        raise WorkbookError("Name who is publishing the release.")
    info = inspect(body)

    stamp(body, {"WAAMWorkbookID": "WB-" + "A" * 26, "WAAMServer": "https://example.invalid",
                 "WAAMAccount": "publisher@example.invalid", "WAAMRelease": version,
                 "WAAMCodeSHA256": info["code_sha256"]})
    digest = hashlib.sha256(body).hexdigest()
    moment = runs._now(now).isoformat()
    with _registry_lock(root):
        _entries(_folder(root, "releases"))
        try:
            existing = _load_release(root, version)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if not hmac.compare_digest(existing["file_sha256"], digest):
                raise WorkbookError(f"Release {version} is already published with different bytes; "
                                    "publish them as a new version.")
            return existing, False
        package = _release_path(root, version, ".xlsm")
        orphan = package.exists()
        if orphan and hashlib.sha256(safe_read(package, MAX_XLSM_BYTES)).hexdigest() != digest:
            raise WorkbookError(f"An unrecorded package for release {version} is in the registry; "
                                "it needs attention before this version can be published.")
        record = {"schema": RELEASE_SCHEMA, "version": version, "file_sha256": digest,
                  "code_sha256": info["code_sha256"], "size": len(body), "published_at": moment,
                  "published_by": by, "retired_at": None, "retired_reason": None}
        if not orphan:
            _publish_new(package, body)
        try:
            _publish_new(_release_path(root, version, ".json"), runs._json(record))
        except BaseException:
            if not orphan:
                package.unlink()
            raise
    return record, True


def list_releases(root: Path) -> list[dict]:
    with _registry_lock(root):
        return [record for record, _ in _releases(root)]


def retire_release(root: Path, version, *, reason, now=None) -> dict:

    version = _version(version)
    reason = runs._text(reason, "retire reason", 200).strip() if isinstance(reason, str) else ""
    if not reason:
        raise WorkbookError("Give a reason for retiring the release.")
    with _registry_lock(root):
        try:
            record = _load_release(root, version)
        except FileNotFoundError:
            raise WorkbookError(f"Release {version} is not published.") from None
        if record["retired_at"] is not None:
            raise WorkbookError(f"Release {version} is already retired.")
        record.update(retired_at=runs._now(now).isoformat(), retired_reason=reason)
        runs._atomic(_release_path(root, version, ".json"), runs._json(_valid_release(record, version)))
    return record


def _release_body(root: Path, record: dict) -> bytes:
    try:
        body = safe_read(_release_path(root, record["version"], ".xlsm"), MAX_XLSM_BYTES)
    except (OSError, ValueError):
        body = b""
    if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), record["file_sha256"]):
        raise Unavailable(f"The stored workbook release {record['version']} is missing or damaged; "
                          "an administrator must publish it again.")
    return body


def _server(value) -> str:
    parsed = urlparse(value) if isinstance(value, str) else None
    if (parsed is None or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise Unavailable("Excel workbooks need this server's public HTTPS address; ask an administrator.")
    return f"https://{parsed.netloc}"


def _admit(root: Path, actor: str, moment: dt.datetime) -> None:
    copies = [record for record, _ in _copies(root)]
    recent = [record for record in copies if record["account"] == actor
              and dt.timedelta(0) <= moment - _moment(record["issued_at"]) < dt.timedelta(hours=1)]
    if len(recent) >= MAX_COPIES_PER_HOUR:
        raise LimitError(f"Workbook limit: {MAX_COPIES_PER_HOUR} copies an hour for one account. "
                         "Try again later.")
    if len(copies) >= MAX_COPIES:
        raise WorkbookError("The workbook registry is full; ask an administrator.")


def issue_copy(root: Path, actor: str, *, server, now=None) -> tuple[bytes, str, dict]:


    actor = run_log_store._actor(actor)
    server = _server(server)
    moment = runs._now(now)
    with _registry_lock(root):
        _admit(root, actor, moment)
        release = _current(root)
    if release is None:
        raise Unavailable("No Excel workbook has been published on this server yet.")


    body = _release_body(root, release)
    workbook_id = new_workbook_id()
    properties = {"WAAMWorkbookID": workbook_id, "WAAMServer": server, "WAAMAccount": actor,
                  "WAAMRelease": release["version"], "WAAMCodeSHA256": release["code_sha256"]}
    stamped = stamp(body, properties)
    stamped_properties = read_properties(stamped)
    if (any(stamped_properties.get(name) != value for name, value in properties.items())
            or vba_sha256(stamped) != release["code_sha256"]):
        raise Unavailable(f"Release {release['version']} did not stamp cleanly; nothing was issued.")
    record = {"schema": COPY_SCHEMA, "workbook_id": workbook_id, "account": actor,
              "release": release["version"], "release_sha256": release["file_sha256"],
              "code_sha256": release["code_sha256"], "copy_sha256": hashlib.sha256(stamped).hexdigest(),
              "server": server, "issued_at": moment.isoformat(), "retired_at": None, "retired_by": None,
              "retired_reason": None, "last_sync_at": None, "push_ids": []}
    with _registry_lock(root):
        _admit(root, actor, moment)
        try:
            live = _load_release(root, release["version"])["retired_at"] is None
        except (OSError, ValueError):
            live = False
        if not live:
            raise Unavailable(f"Release {release['version']} was retired meanwhile; download again.")
        try:

            _publish_new(_copy_path(root, workbook_id), runs._json(_valid_copy(record, workbook_id)))
        except FileExistsError:
            raise Unavailable("That copy id is already taken; download again.") from None
    return stamped, f"WAAM-Run-Logs-{release['version']}-{workbook_id[-6:]}.xlsm", record


def list_copies(root: Path, actor: str, *, admin=False, every=False) -> dict:

    actor = run_log_store._actor(actor)
    every = bool(admin and every)
    with _registry_lock(root):
        copies = [record for record, _ in _copies(root)]
        current = _current(root)
    shown = sorted((record for record in copies if every or record["account"] == actor),
                   key=lambda record: (_moment(record["issued_at"]), record["workbook_id"]), reverse=True)
    return {"copies": [_public_copy(record, can_retire=admin or record["account"] == actor) for record in shown],
            "release": _public_release(current), "every": every, "can_list_every": bool(admin)}


def retire_copy(root: Path, actor: str, workbook_id, *, reason, admin=False, now=None) -> dict:

    actor = run_log_store._actor(actor)
    workbook_id = _workbook_id(workbook_id)
    reason = runs._text(reason, "retire reason", 200).strip() if isinstance(reason, str) else ""
    if not reason:
        raise WorkbookError("Give a reason for retiring the workbook copy.")
    with _registry_lock(root):
        try:
            record = _load_copy(root, workbook_id)
        except FileNotFoundError:
            raise FileNotFoundError("Workbook copy not found.") from None
        except ValueError as exc:
            raise Unavailable("This workbook copy's record is damaged; ask an administrator.") from exc
        if not admin and record["account"] != actor:
            raise PermissionError("This workbook copy is not yours.")
        if record["retired_at"] is not None:
            raise WorkbookError("This workbook copy is already retired.")
        record.update(retired_at=runs._now(now).isoformat(), retired_by=actor, retired_reason=reason)
        _write_copy(root, record)
    return _public_copy(record)


def sync_copy(root: Path, account: str, workbook, release, code) -> dict:


    if not all(isinstance(value, str) and value for value in (workbook, release, code)):
        raise SyncRefused(403, "Sync requests must come from a registered WAAM workbook copy "
                               "(X-WAAM-Workbook, X-WAAM-Release and X-WAAM-Code-SHA256).")
    foreign = SyncRefused(403, "This workbook copy is not registered to your account. "
                               "Download your own workbook from Run Logs.")
    if not WORKBOOK_ID_RE.fullmatch(workbook):
        raise foreign
    try:
        with _registry_lock(root):
            try:
                try:
                    record = _load_copy(root, workbook)
                except ValueError:
                    _entries(_folder(root, "copies"))
                    record = _load_copy(root, workbook)
            except FileNotFoundError:
                raise foreign from None
            if record["account"] != account:
                raise foreign
            try:
                retired = _load_release(root, record["release"])["retired_at"] is not None
            except FileNotFoundError:
                retired = True
    except (OSError, ValueError):
        raise SyncRefused(503, "Workbook sync is temporarily unavailable. Nothing was changed.") from None
    if record["retired_at"] is not None or retired:
        raise SyncRefused(410, RETIRED)
    if not (hmac.compare_digest(release.encode("utf-8", "replace"), record["release"].encode("ascii"))
            and hmac.compare_digest(code.encode("utf-8", "replace"), record["code_sha256"].encode("ascii"))):
        raise SyncRefused(409, "This workbook's release or code does not match its registered copy. "
                               "Download a current workbook from Run Logs.")
    return record


def _push_folder(root: Path, workbook_id: str) -> Path:
    path = _folder(root, "pushes") / _workbook_id(workbook_id)
    runs._no_links(path)
    return path


def push_replay(root: Path, workbook_id: str, push_id: str, request_sha256: str) -> dict | None:

    with _registry_lock(root):
        if push_id not in _load_copy(root, workbook_id)["push_ids"]:
            return None
        try:
            stored = json.loads(safe_read(_push_folder(root, workbook_id) / f"{push_id}.json", MAX_RESULT_BYTES))
        except FileNotFoundError:
            stored = None
    if not isinstance(stored, dict) or not isinstance(stored.get("result"), dict):
        raise run_log_store.ConflictError("This push was already applied. Pull to see the stored rows.")
    if not hmac.compare_digest(str(stored.get("request_sha256")), request_sha256):
        raise run_log_store.ConflictError("This push id was already used for a different push. "
                                          "Generate a new push id.")
    return stored["result"]


def record_push(root: Path, workbook_id: str, push_id: str, request_sha256: str, result: dict) -> None:

    body = runs._json({"push_id": push_id, "request_sha256": request_sha256, "result": result})
    with _registry_lock(root):
        record = _load_copy(root, workbook_id)
        _folder(root, "pushes").mkdir(exist_ok=True, mode=0o700)
        folder = _push_folder(root, workbook_id)
        if len(body) <= MAX_RESULT_BYTES:
            runs._atomic(folder / f"{push_id}.json", body)
        record["push_ids"] = [*(item for item in record["push_ids"] if item != push_id), push_id][-MAX_PUSH_IDS:]
        _write_copy(root, record)
        stored = {path.stem: path for path in _entries(folder)}
        for stem in set(stored) - set(record["push_ids"]):
            stored.pop(stem).unlink()

        total = sum(path.stat().st_size for path in stored.values())
        for stem in record["push_ids"]:
            if total <= RESULTS_BUDGET:
                break
            if stem in stored and stem != push_id:
                total -= stored[stem].stat().st_size
                stored.pop(stem).unlink()


def _log_files(registry: Path) -> list[Path]:
    logs = [(int(match[1] or 0) or 1 << 40, path) for path in _entries(registry)
            if (match := _SYNC_LOG_RE.fullmatch(path.name))]
    return [path for _, path in sorted(logs)]


def _open_log(path: Path, flags: int) -> int:
    runs._no_links(path)
    descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(descriptor)
        raise ValueError("sync log must be a regular, unlinked file")
    return descriptor


def log_sync(root: Path, *, account: str, action: str, status: int, detail: str = "", workbook=None,
             release=None, code_sha256=None, dataset=None, run=None, push_id=None, rows=None) -> dict:

    entry = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds"), "account": account,
             "workbook": workbook, "release": release, "code_sha256": code_sha256, "action": action,
             "dataset": dataset, "run": run, "push_id": push_id, "rows": rows, "status": status,
             "detail": (detail or "")[:200]}
    body = (json.dumps(entry, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    with _registry_lock(root):
        registry = _registry(root)
        path = registry / SYNC_LOG
        size = path.stat().st_size if path.exists() else 0
        if size and size + len(body) > MAX_SYNC_LOG_BYTES:
            rotated = [int(match[1]) for match in map(_SYNC_LOG_RE.fullmatch, os.listdir(registry))
                       if match and match[1]]
            os.rename(path, registry / f"sync-log.{max(rotated, default=0) + 1}.jsonl")
            size = 0
        descriptor = _open_log(path, os.O_RDWR | os.O_CREAT)
        with os.fdopen(descriptor, "r+b") as log:
            if size:
                log.seek(-1, os.SEEK_END)

                if log.read(1) != b"\n":
                    body = b"\n" + body
            log.seek(0, os.SEEK_END)
            log.write(body)
            log.flush()
            os.fsync(log.fileno())
        if status == 200 and isinstance(workbook, str) and WORKBOOK_ID_RE.fullmatch(workbook):
            try:
                record = _load_copy(root, workbook)
            except FileNotFoundError:
                record = None
            if record is not None and record["account"] == account:
                record["last_sync_at"] = entry["at"]
                _write_copy(root, record)
    return entry


def _first_line(path: Path) -> bytes | None:
    descriptor = _open_log(path, os.O_RDONLY)
    with os.fdopen(descriptor, "rb") as log:
        head = log.read(65536)
    end = head.find(b"\n")
    return head[:end + 1] if end >= 0 else None


def _tail(path: Path, offset: int) -> bytes:
    descriptor = _open_log(path, os.O_RDONLY)
    with os.fdopen(descriptor, "rb") as log:
        log.seek(offset)
        return log.read(MAX_SYNC_LOG_BYTES * 2)


def _sync_row(raw: bytes) -> tuple | None:
    try:
        entry = json.loads(raw)
        valid = (isinstance(entry, dict) and set(entry) == set(_SYNC_KEYS) and isinstance(entry["at"], str)
                 and isinstance(entry["account"], str) and isinstance(entry["action"], str)
                 and type(entry["status"]) is int and (entry["rows"] is None or type(entry["rows"]) is int)
                 and all(_optional_text(entry[key]) for key in ("workbook", "release", "code_sha256", "dataset",
                                                                "run", "push_id", "detail")))
    except ValueError:
        return None
    if not valid:
        return None
    entry = run_log_store._catalog_copy(entry)
    return tuple(entry[key] for key in _SYNC_KEYS)


def _project_syncs(connection, registry: Path) -> None:
    seen = set()
    for path in _log_files(registry):
        head = _first_line(path)
        if head is None:
            continue

        log_id = hashlib.sha256(head).hexdigest()
        seen.add(log_id)
        row = connection.execute("SELECT max(line) AS line, max(end_offset) AS end_offset FROM workbook_syncs "
                                 "WHERE log_id = ?", (log_id,)).fetchone()
        line, offset = row["line"] or 0, row["end_offset"] or 0
        size = path.stat().st_size
        if size < offset:
            connection.execute("DELETE FROM workbook_syncs WHERE log_id = ?", (log_id,))
            line = offset = 0
        if size == offset:
            continue
        rows = []
        for raw in _tail(path, offset).split(b"\n")[:-1]:
            offset += len(raw) + 1
            line += 1
            values = _sync_row(raw)
            if values is not None:
                rows.append((log_id, line, offset, *values))
        connection.executemany("INSERT INTO workbook_syncs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    for row in connection.execute("SELECT DISTINCT log_id FROM workbook_syncs").fetchall():
        if row["log_id"] not in seen:
            connection.execute("DELETE FROM workbook_syncs WHERE log_id = ?", (row["log_id"],))


_PROJECTIONS = {
    "releases": ("SELECT version AS name, revision FROM workbook_releases",
                 "DELETE FROM workbook_releases WHERE version = ?",
                 "INSERT INTO workbook_releases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"),
    "copies": ("SELECT workbook_id AS name, revision FROM workbooks",
               "DELETE FROM workbooks WHERE workbook_id = ?",
               "INSERT INTO workbooks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"),
}


def _replace(connection, projection: str, current: dict, row) -> None:
    select, delete, insert = _PROJECTIONS[projection]
    known = {item["name"]: item["revision"] for item in connection.execute(select)}
    connection.executemany(delete, [(name,) for name in known.keys() - current.keys()])
    for name, (record, revision) in current.items():
        if known.get(name) != revision:
            connection.execute(delete, (name,))
            connection.execute(insert, row(run_log_store._catalog_copy(record), revision))


def _release_row(record: dict, revision: str) -> tuple:
    return (*(record[key] for key in _RELEASE_KEYS[1:]), revision, runs._json(record).decode("utf-8"))


def _copy_row(record: dict, revision: str) -> tuple:
    return (*(record[key] for key in _COPY_KEYS[1:-1]), len(record["push_ids"]), revision,
            runs._json(record).decode("utf-8"))


def _refresh(connection, root: Path) -> None:
    with _registry_lock(root):
        registry = _registry(root)
        releases = {record["version"]: (record, revision) for record, revision in _releases(root)}
        copies = {record["workbook_id"]: (record, revision) for record, revision in _copies(root)}
        with connection:
            _replace(connection, "releases", releases, _release_row)
            _replace(connection, "copies", copies, _copy_row)
            _project_syncs(connection, registry)


def refresh_projection(root: Path) -> None:

    with run_log_store._CATALOG_LOCK, run_log_store._database(root) as connection:
        _refresh(connection, root)


def syncs(root: Path, *, workbook="", limit=100) -> list[dict]:

    if workbook:
        _workbook_id(workbook)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise WorkbookError("Choose a limit from 1 to 500.")
    with run_log_store._CATALOG_LOCK, run_log_store._database(root) as connection:
        _refresh(connection, root)
        rows = connection.execute(
            "SELECT at, account, workbook, release, code_sha256, action, dataset, run_id AS run, push_id, rows, "
            "status, detail FROM workbook_syncs WHERE (? = '' OR workbook = ?) ORDER BY at DESC, line DESC LIMIT ?",
            (workbook or "", workbook or "", limit)).fetchall()
    return [dict(row) for row in rows]


def _operator() -> str:
    try:
        return "admin:" + getpass.getuser()
    except (KeyError, OSError, ImportError):
        return "admin"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Publish and retire Excel workbook releases and copies "
                                                 "(deployment documentation, \"Excel workbook sync\").")
    parser.add_argument("--saves", type=Path, default=DEFAULT_SAVES, help="the server's saves directory")
    parser.add_argument("--by", help="who is acting (default admin:<OS user>)")
    commands = parser.add_subparsers(dest="command", required=True)
    publish_parser = commands.add_parser("publish", help="validate and store a release")
    publish_parser.add_argument("--file", type=Path, required=True)
    publish_parser.add_argument("--version", required=True)
    commands.add_parser("list", help="releases, newest first")
    retire_parser = commands.add_parser("retire", help="retire a release: every copy of it is refused")
    retire_parser.add_argument("--version", required=True)
    retire_parser.add_argument("--reason", required=True)
    copy_parser = commands.add_parser("retire-copy", help="retire one issued copy")
    copy_parser.add_argument("--id", required=True)
    copy_parser.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    by = args.by or _operator()
    try:
        if args.command == "publish":
            if args.file.stat().st_size > MAX_XLSM_BYTES:
                raise WorkbookError(f"The workbook is larger than {MAX_XLSM_BYTES // 1024 // 1024} MB.")
            record, created = publish(args.saves, safe_read(args.file, MAX_XLSM_BYTES), args.version, by=by)
            print(f"release {record['version']}: {'published' if created else 'already published, same bytes'}; "
                  f"file sha256 {record['file_sha256']}, code sha256 {record['code_sha256']}")
        elif args.command == "list":
            for record in list_releases(args.saves):
                state = f"retired {record['retired_at']} ({record['retired_reason']})" if record["retired_at"] else "live"
                print(f"{record['version']}  {state}  published {record['published_at']} by {record['published_by']}  "
                      f"code {record['code_sha256'][:12]}")
        elif args.command == "retire":
            record = retire_release(args.saves, args.version, reason=args.reason)
            print(f"release {record['version']} retired")
        else:
            record = retire_copy(args.saves, by, args.id, reason=args.reason, admin=True)
            print(f"copy {record['workbook_id']} retired")
    except (WorkbookError, Unavailable, OSError, ValueError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
