from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading

from . import cell_link, job_archive, pvar_map, var_dat
from .accounts import exclusive_file_lock


MAX_IMPORT_BYTES = 32 * 1024
MAX_HSES_SNAPSHOT_BYTES = 256 * 1024
_WORKSPACE_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
_PENDANT_RANGES = frozenset({"plate_corners", "reindex_setup"})
HSES_SNAPSHOT_RANGES = tuple(
    pvar_map.get(name) for name in (
        "plate_corners", "plate_sense", "reindex_setup", "reindex_reference",
        "lab", "layer_sense", "platter_map", "touch_calibration",
        "touch_detect", "layer_sense_flags",
    )
)


HSES_OPTIONAL_RANGES = tuple(pvar_map.get(name) for name in ("hold_release", "hold_timeout"))
_IMPORT_LOCK = threading.Lock()


def _decode(body: bytes) -> tuple[list[str], dict[int, list[int]], list[int]]:
    if not isinstance(body, bytes):
        raise TypeError("VAR.DAT body must be bytes")
    text = body.decode("latin-1")
    positions = var_dat.position_lines(text)
    pulses = var_dat.parse_position_pulses(text if "\n" in text or "\r" in text else text + "\n")
    byte_values = var_dat.byte_values(text)
    if len(positions) != 250:
        raise ValueError("VAR.DAT: ///P section must contain 250 values")
    if len(byte_values) != 250 or any(not 0 <= value <= 255 for value in byte_values):
        raise ValueError("VAR.DAT: ///B section must contain 250 byte values")
    return positions, pulses, byte_values


def _position_value(index: int, lines: list[str], pulses: dict[int, list[int]]):
    if index >= len(lines):
        return None
    raw = lines[index]
    if index in pulses:
        return pulses[index]
    if raw.strip().startswith('"UNUSED"'):
        return None
    return raw


def var_changes(start_bytes: bytes, end_bytes: bytes) -> list[tuple[str, bool, dict[str, object]]]:

    start_positions, start_pulses, start_bytes_values = _decode(start_bytes)
    end_positions, end_pulses, end_bytes_values = _decode(end_bytes)
    if len(start_bytes_values) != 250 or len(end_bytes_values) != 250:
        raise ValueError("VAR.DAT: ///B section must contain 250 values")

    flags = pvar_map.get("layer_sense_flags")
    layer_flag_rose = any(
        start_bytes_values[index] == 0 and end_bytes_values[index] == 1
        for index in range(flags.first, flags.last + 1)
    )
    changes = []
    for item in pvar_map.all_ranges():
        if item.kind == "I":
            continue
        if item.kind == "P":
            indexes = range(item.first, item.last + 1)
            changed = any(
                (start_positions[index] if index < len(start_positions) else None)
                != (end_positions[index] if index < len(end_positions) else None)
                for index in indexes
            )
            new_values = {
                f"P{index:03d}": _position_value(index, end_positions, end_pulses)
                for index in range(item.first, item.last + 1)
            }
            if item.name == "layer_sense":
                changed = changed or layer_flag_rose
        else:
            changed = any(
                start_bytes_values[index] != end_bytes_values[index]
                for index in range(item.first, item.last + 1)
            )
            new_values = {
                f"B{index:03d}": end_bytes_values[index]
                for index in range(item.first, item.last + 1)
            }
        changes.append((item.name, changed, new_values))
    return changes


def _decode_hses(body: bytes) -> var_dat.HsesVariables:
    if type(body) is not bytes:
        raise TypeError("HSES/VARS.json body must be bytes")
    if len(body) > MAX_HSES_SNAPSHOT_BYTES:
        raise ValueError("HSES/VARS.json exceeds 256 KiB")
    return var_dat.from_hses(cell_link.parse_json(body))


def _span(kind: str, first: int, last: int) -> str:
    return f"{kind}{first:03d}" if first == last else f"{kind}{first:03d}-{kind}{last:03d}"


def _missing_spans(kind: str, first: int, last: int, present: set[int]) -> list[str]:
    missing = [index for index in range(first, last + 1) if index not in present]
    spans = []
    offset = 0
    while offset < len(missing):
        end = offset
        while end + 1 < len(missing) and missing[end + 1] == missing[end] + 1:
            end += 1
        spans.append(_span(kind, missing[offset], missing[end]))
        offset = end + 1
    return spans


def _hses_records(snapshot: var_dat.HsesVariables, phase: str):


    positions = {record.index: record for record in snapshot.p}
    byte_values = {record.index: record.value for record in snapshot.b}
    gaps = {}
    for item in (*HSES_SNAPSHOT_RANGES, *HSES_OPTIONAL_RANGES):
        present = positions.keys() if item.kind == "P" else byte_values.keys()
        missing = _missing_spans(item.kind, item.first, item.last, set(present))
        if missing:
            gaps[item.name] = f"{phase} HSES snapshot is missing {', '.join(missing)}"
    return positions, byte_values, gaps


def _manifest_reason(errors, item) -> str | None:

    for text in errors or ():
        if not isinstance(text, str) or "HSES/VARS.json" not in text:
            continue
        for kind, low, high in re.findall(r"\b([PB])(\d{3})(?:-(?:[PB])?(\d{3}))?\b", text):
            first, last = int(low), int(high or low)
            if kind == item.kind and first <= item.last and last >= item.first:
                return text[:300]
    return None


def _hses_position_value(record: var_dat.HsesPosition):
    if record.data_type == 0:
        return list(record.axes[:6])
    value = record.as_dict()
    del value["index"]
    return value


def var_changes_hses(
    start_body: bytes, end_body: bytes,
) -> list[tuple[str, bool, dict[str, object]]]:


    changes, unavailable = var_changes_hses_detail(start_body, end_body)
    if unavailable:
        raise ValueError(unavailable[0][1])
    return changes


def var_changes_hses_detail(start_body: bytes, end_body: bytes, errors=None):


    start_positions, start_bytes, start_gaps = _hses_records(_decode_hses(start_body), "start")
    end_positions, end_bytes, end_gaps = _hses_records(_decode_hses(end_body), "end")
    errors = errors or {}
    flags = pvar_map.get("layer_sense_flags")
    flags_present = "layer_sense_flags" not in start_gaps and "layer_sense_flags" not in end_gaps
    layer_flag_rose = flags_present and any(
        start_bytes[index] == 0 and end_bytes[index] == 1
        for index in range(flags.first, flags.last + 1)
    )

    changes, unavailable = [], []
    for item in (*HSES_SNAPSHOT_RANGES, *HSES_OPTIONAL_RANGES):
        gaps = [gap for gap in (start_gaps.get(item.name), end_gaps.get(item.name)) if gap]
        if gaps:
            if item not in HSES_OPTIONAL_RANGES:
                reasons = [_manifest_reason(errors.get(phase), item) for phase in ("start", "end")]
                unavailable.append((item.name, "; ".join(dict.fromkeys(
                    [reason for reason in reasons if reason] or gaps))))
            continue
        if item.name == "layer_sense" and not flags_present:


            unavailable.append((item.name, "its hit flags (layer_sense_flags) were not read in both phases: "
                                + "; ".join(dict.fromkeys(gap for gap in (start_gaps.get("layer_sense_flags"),
                                                                         end_gaps.get("layer_sense_flags")) if gap))))
            continue
        indexes = range(item.first, item.last + 1)
        if item.kind == "P":
            changed = any(start_positions[index] != end_positions[index] for index in indexes)
            new_values = {
                f"P{index:03d}": _hses_position_value(end_positions[index])
                for index in indexes
            }
            if item.name == "layer_sense":
                changed = changed or layer_flag_rose
        else:
            changed = any(start_bytes[index] != end_bytes[index] for index in indexes)
            new_values = {f"B{index:03d}": end_bytes[index] for index in indexes}
        changes.append((item.name, changed, new_values))
    return changes, unavailable


def _iso_at(value) -> str:
    moment = dt.datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(moment, dt.datetime) or moment.utcoffset() is None:
        raise ValueError("stored run time must include an offset")

    return moment.astimezone(dt.timezone.utc).isoformat(timespec="milliseconds")


def _linked(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _refuse_links(path: Path) -> None:
    if any(_linked(candidate) for candidate in (path, *path.parents)):
        raise OSError("variable import path contains a link")


def _import_path(saves, workspace: str, *, create: bool = False) -> Path:
    if not isinstance(workspace, str) or _WORKSPACE_RE.fullmatch(workspace) is None:
        raise ValueError("invalid archive destination")
    root = Path(saves).absolute()
    personal = root / workspace
    path = personal / ".var-imports.json"
    _refuse_links(root)
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        _refuse_links(root)
        personal.mkdir(exist_ok=True, mode=0o700)
    _refuse_links(personal)
    _refuse_links(path)
    return path


def _records(value, maximum: int) -> list[list[int]]:
    if not isinstance(value, list) or not 1 <= len(value) <= maximum:
        raise ValueError("invalid imported position records")
    copied = []
    for record in value:
        if (not isinstance(record, list) or len(record) != 6
                or any(type(axis) is not int for axis in record)):
            raise ValueError("invalid imported position records")
        copied.append(list(record))
    return copied


def _validated_imports(value) -> dict[str, dict]:
    if not isinstance(value, dict) or len(value) > len(pvar_map.all_ranges()):
        raise ValueError("invalid variable imports")
    result = {}
    for name, stored in value.items():
        item = pvar_map.get(name)
        if item.kind != "P" or name == "lab" or not isinstance(stored, dict):
            raise ValueError("invalid variable imports")
        expected = {"at", "base", "records"} if name in _PENDANT_RANGES else {"at", "base"}
        if set(stored) != expected or type(stored.get("base")) is not int \
                or not 0 <= stored["base"] <= 249:
            raise ValueError("invalid variable imports")
        record = {"at": _iso_at(stored.get("at")), "base": stored["base"]}
        if name in _PENDANT_RANGES:
            record["records"] = _records(stored.get("records"), item.size)
        result[name] = record
    return result


def _read_imports(saves, workspace: str) -> dict[str, dict]:
    path = _import_path(saves, workspace)
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("variable import store is not a regular, unlinked file")
    if info.st_size > MAX_IMPORT_BYTES:
        return {}
    try:
        body = job_archive.safe_read(path, MAX_IMPORT_BYTES)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise OSError("variable import store is unavailable") from exc
    try:
        return _validated_imports(json.loads(body.decode("utf-8")))
    except (UnicodeError, ValueError, TypeError, RecursionError):
        return {}


def imports(saves, workspace: str) -> dict[str, dict]:

    with _IMPORT_LOCK:
        return _read_imports(saves, workspace)


def record_import(saves, workspace: str, range_name: str, *, base: int,
                  records, at=None) -> None:

    item = pvar_map.get(range_name)
    if item.kind != "P" or range_name == "lab":
        raise ValueError("invalid variable import range")
    if type(base) is not int or not 0 <= base <= 249:
        raise ValueError("invalid variable import base")
    record = {
        "at": _iso_at(dt.datetime.now(dt.timezone.utc) if at is None else at),
        "base": base,
    }
    if range_name in _PENDANT_RANGES:
        record["records"] = _records(records, item.size)

    temporary = None
    with _IMPORT_LOCK:
        path = _import_path(saves, workspace, create=True)
        lock_path = path.with_suffix(".lock")
        _refuse_links(lock_path)
        with exclusive_file_lock(lock_path):
            stored = _read_imports(saves, workspace)
            stored[range_name] = record
            body = json.dumps(stored, ensure_ascii=False, allow_nan=False,
                              sort_keys=True, separators=(",", ":")).encode("utf-8")
            if len(body) > MAX_IMPORT_BYTES:
                raise ValueError("variable import storage limit")
            try:
                descriptor, name = tempfile.mkstemp(prefix=".var-imports-", suffix=".tmp", dir=path.parent)
                temporary = Path(name)
                with os.fdopen(descriptor, "wb") as output:
                    output.write(body)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, path)
                temporary = None
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)


def latest_writes(saves) -> dict[str, dict]:

    from . import cell_arc_log

    statement = """WITH ranked AS (
        SELECT vc.range_name, r.id AS run_id, r.run_key, coalesce(r.main_job, r.job) AS job,
               coalesce(r.ended_at, r.started_at) AS at,
               row_number() OVER (
                   PARTITION BY vc.range_name
                   ORDER BY coalesce(r.ended_at, r.started_at) DESC, r.id DESC
               ) AS newest
        FROM var_changes AS vc
        JOIN runs AS r ON r.id = vc.run_id
        WHERE vc.changed
    )
    SELECT range_name, run_id, run_key, job, at
    FROM ranked
    WHERE newest = 1
    ORDER BY range_name"""
    with cell_arc_log._database(saves) as connection:
        rows = connection.execute(statement).fetchall()
    return {
        row["range_name"]: {
            "run_id": row["run_id"],
            "run_key": row["run_key"],
            "job": row["job"],
            "at": _iso_at(row["at"]),
        }
        for row in rows
    }


def latest_var_dat(saves) -> dict | None:

    from . import cell_arc_log

    snapshot_at = (
        "CASE WHEN rf.phase = 'end' THEN coalesce(r.ended_at, r.started_at) "
        "ELSE r.started_at END"
    )
    statement = f"""SELECT f.content AS body, r.id AS run_id,
                             coalesce(r.main_job, r.job) AS job, rf.phase, rf.path,
                             {snapshot_at} AS at
                     FROM run_files AS rf
                     JOIN runs AS r ON r.id = rf.run_id
                     JOIN files AS f ON f.sha256 = rf.sha256
                     WHERE rf.kind = 'snapshot'
                           AND rf.path IN ('DAT/VAR.DAT', 'HSES/VARS.json')
                           AND rf.phase IN ('start', 'end')
                     ORDER BY {snapshot_at} DESC, r.id DESC,
                              CASE WHEN rf.phase = 'end' THEN 1 ELSE 0 END DESC
                     LIMIT 1"""
    with cell_arc_log._database(saves) as connection:
        row = connection.execute(statement).fetchone()
    if row is None:
        return None
    return {
        "body": bytes(row["body"]),
        "run_id": row["run_id"],
        "job": row["job"],
        "phase": row["phase"],
        "at": _iso_at(row["at"]),
        "source": "hses" if row["path"] == "HSES/VARS.json" else "var_dat",
    }


def _pendant_changed(snapshot: dict | None, item, imported: dict | None) -> bool | None:
    if snapshot is None:
        return None
    try:
        if snapshot.get("source", "var_dat") == "hses":
            variables = _decode_hses(snapshot["body"])
            present = {record.index for record in variables.p}
            if imported is None:
                indexes = range(item.first, item.last + 1)
                if any(index not in present for index in indexes):
                    return None
                return any(not var_dat.slot_empty(variables, index) for index in indexes)

            expected = imported["records"]
            indexes = range(imported["base"], imported["base"] + len(expected))
            if any(index not in present for index in indexes):
                return None
            pulses = var_dat.parse_position_pulses(variables)
            actual = []
            for index in indexes:
                if var_dat.slot_empty(variables, index):
                    actual.append(None)
                elif index in pulses:
                    actual.append(pulses[index])
                else:
                    return True
            return actual != expected

        text = snapshot["body"].decode("latin-1")
        lines = var_dat.position_lines(text)
        text += "\n"
        pulses = var_dat.parse_position_pulses(text)
        if imported is None:
            indexes = range(item.first, item.last + 1)
            if item.last >= len(lines):
                raise ValueError("VAR.DAT position range is incomplete")
            return any(not var_dat.slot_empty(text, index) for index in indexes)

        expected = imported["records"]
        base = imported["base"]
        if base + len(expected) > len(lines):
            raise ValueError("VAR.DAT imported range is incomplete")
        actual = []
        for index in range(base, base + len(expected)):
            if var_dat.slot_empty(text, index):
                actual.append(None)
            elif index in pulses:
                actual.append(pulses[index])
            else:
                actual.append(lines[index])
        return actual != expected
    except (AttributeError, IndexError, TypeError, UnicodeError, ValueError):
        return None


def latest_unavailable(saves) -> dict[str, dict]:


    from . import cell_arc_log

    with cell_arc_log._database(saves) as connection:
        row = connection.execute(
            "SELECT id, coalesce(main_job, job) AS job, coalesce(ended_at, started_at) AS at, summary FROM runs "
            "ORDER BY coalesce(ended_at, started_at) DESC, id DESC LIMIT 1").fetchone()
    if row is None:
        return {}
    try:
        missing = (json.loads(row["summary"] or "{}").get("server_ingest") or {}).get("hses_vars_unavailable") or []
    except (TypeError, ValueError, AttributeError):
        return {}
    return {item["range"]: {"at": _iso_at(row["at"]), "job": row["job"], "run_id": row["id"],
                            "reason": str(item.get("reason") or "")[:300]}
            for item in missing if isinstance(item, dict) and isinstance(item.get("range"), str)}


def freshness(saves, workspace: str) -> dict:

    written = latest_writes(saves)
    try:
        lacking = latest_unavailable(saves)
    except Exception:
        lacking = {}
    imported = imports(saves, workspace)
    snapshot = latest_var_dat(saves)
    result = {}
    for item in pvar_map.all_ranges():
        if item.kind != "P" or item.name == "lab":
            continue
        source = None if item.name in _PENDANT_RANGES else written.get(item.name)
        entry = {
            "written": None if source is None else {
                key: source[key] for key in ("at", "job", "run_id")
            },
            "imported_at": (imported.get(item.name) or {}).get("at"),
        }
        if item.name in lacking and item.name not in _PENDANT_RANGES:
            entry["unavailable"] = lacking[item.name]
        if item.name in _PENDANT_RANGES:
            entry.update(
                pendant=True,
                seen_at=None if snapshot is None else snapshot["at"],
                changed=_pendant_changed(snapshot, item, imported.get(item.name)),
            )
        result[item.name] = entry
    return result
