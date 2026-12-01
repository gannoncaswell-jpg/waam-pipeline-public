from __future__ import annotations

import base64
import binascii
from collections import deque
import datetime as dt
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import struct
import threading
import time

from . import cell_arc_log, thermocouple_reference


InvalidRequest = cell_arc_log.InvalidRequest
TooLarge = cell_arc_log.TooLarge
Conflict = cell_arc_log.Conflict
StoreUnavailable = cell_arc_log.StoreUnavailable


class TooFrequent(Exception):
    pass

RUN_MAX_BODY = 16 * 1024 * 1024
LIVE_MAX_BODY = 128 * 1024
RUN_FRAME_MAX = 512 * 1024
LIVE_IMAGE_MAX = 96 * 1024
MAX_STATS = 20_000
MAX_COOLING = 2_000
MAX_RANGES = 2_000
MAX_FRAMES = 64
CALIBRATION_MAX_BYTES = 8 * 1024 * 1024
CALIBRATION_HISTORY_MAX = 5_000
COOLING_EVENTS_MAX = 500

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_RUN_KEY_RE = re.compile(r"[0-9a-f]{32}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_SETTINGS_HASH_RE = re.compile(r"[0-9a-f]{16}")
_ROI_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_RANGE_REASON_RE = re.compile(r"[a-z][a-z ]*")
_ISO_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{3}|\.[0-9]{6})?[+-][0-9]{2}:[0-9]{2}"
)
_SETTINGS_KEYS = frozenset({
    "ir_format", "frame_rate", "emissivity", "reflected_k", "atmospheric_k",
    "distance_m", "humidity", "case", "case_low_k", "case_high_k", "conversion",
})
_STAT_VALUE_KEYS = frozenset({"max_c", "mean_c", "max_x", "max_y", "range"})
_RUN_KEYS = frozenset({"run_key", "settings", "stats", "cooling", "ranges", "frames", "complete"})
_RUN_STAT_KEYS = frozenset({"time", "roi", "settings", "case", "settling", *_STAT_VALUE_KEYS})
_COOLING_KEYS = frozenset({
    "arc_off_at", "mark_s", "roi", "max_c", "mean_c", "range", "job", "line",
    "settings", "case", "settling", "frame_sha", "note",
})
_RANGE_KEYS = frozenset({"time", "case", "low_c", "high_c", "reason"})
_FRAME_KEYS = frozenset({"sha256", "size", "kind", "time", "png_b64"})
_LIVE_KEYS = frozenset({
    "time", "frame_time", "state", "run_key", "job", "line", "arc_on", "stats", "settings", "rois",
    "image", "interpass_max_c", "dropped", "incomplete", "settling", "calibration",
})
_LIVE_STATES = frozenset({"off", "no_camera", "idle", "recording", "cooling", "calibrating", "error"})
_MARKS = (0, 10, 30, 60)
_LOG = logging.getLogger(__name__)


def _exact(value, keys: frozenset[str], label: str) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        raise InvalidRequest(f"invalid {label} fields")
    return value


def _integer(value, label: str, *, low=0, high=2 ** 53) -> int:
    if type(value) is not int or not low <= value <= high:
        raise InvalidRequest(f"invalid {label}")
    return value


def _range_case(value, *, nullable=False) -> int | None:
    if value is None and nullable:
        return None
    value = _integer(value, "range case", low=1, high=2)
    if value not in (1, 2):
        raise InvalidRequest("invalid range case")
    return value


def _boolean(value, label: str) -> bool:
    if type(value) is not bool:
        raise InvalidRequest(f"invalid {label}")
    return value


def _number(value, label: str, *, low=-100.0, high=2500.0, nullable=False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRequest(f"invalid {label}")
    number = float(value)
    if not math.isfinite(number) or not low <= number <= high:
        raise InvalidRequest(f"invalid {label}")
    return number


def _text(value, label: str, *, maximum: int, nullable=False, empty=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value):
        raise InvalidRequest(f"invalid {label}")
    return value


def _parse_time(value, label="time") -> dt.datetime:
    if not isinstance(value, str) or _ISO_RE.fullmatch(value) is None:
        raise InvalidRequest(f"invalid {label}")
    try:
        moment = dt.datetime.fromisoformat(value)
        if moment.utcoffset() is None:
            raise ValueError
        moment = moment.astimezone(dt.timezone.utc)
    except (OverflowError, ValueError) as exc:
        raise InvalidRequest(f"invalid {label}") from exc
    return moment


def _iso(moment: dt.datetime) -> str:

    return moment.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")


def _canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _settings(value) -> dict:
    keys = _SETTINGS_KEYS | ({"serial"} if isinstance(value, dict) and "serial" in value else set())
    value = _exact(value, keys, "settings")
    ir_format = _text(value["ir_format"], "IR format", maximum=64)
    frame_rate = _text(value["frame_rate"], "frame rate", maximum=32)
    formats = {
        "TemperatureLinear10mK": "linear10mK",
        "TemperatureLinear100mK": "linear100mK",
    }
    if ir_format not in formats or value["conversion"] != formats[ir_format]:
        raise InvalidRequest("invalid conversion")
    emissivity = _number(value["emissivity"], "emissivity", low=0.05, high=1.0)
    reflected = _number(value["reflected_k"], "reflected temperature", low=0.0, high=4000.0)
    atmospheric = _number(value["atmospheric_k"], "atmospheric temperature", low=0.0, high=4000.0)
    distance = _number(value["distance_m"], "distance", low=0.1, high=100.0)
    humidity = _number(value["humidity"], "humidity", low=0.0, high=1.0)
    case = _integer(value["case"], "case", high=100)
    low_k = _number(value["case_low_k"], "case low", low=0.0, high=4000.0)
    high_k = _number(value["case_high_k"], "case high", low=0.0, high=4000.0)
    if low_k >= high_k:
        raise InvalidRequest("invalid case range")
    result = {
        "ir_format": ir_format, "frame_rate": frame_rate, "emissivity": emissivity,
        "reflected_k": reflected, "atmospheric_k": atmospheric, "distance_m": distance,
        "humidity": humidity, "case": case, "case_low_k": low_k, "case_high_k": high_k,
        "conversion": value["conversion"],
    }
    if "serial" in value:
        result["serial"] = _text(value["serial"], "camera serial", maximum=64)
    return result


def _roi(value, *, empty=False) -> str:
    if value == "" and empty:
        return value
    if not isinstance(value, str) or _ROI_RE.fullmatch(value) is None:
        raise InvalidRequest("invalid ROI")
    return value


def _stat_value(value, label="stats") -> dict:
    value = _exact(value, _STAT_VALUE_KEYS, label)
    maximum = _number(value["max_c"], "maximum temperature", nullable=True)
    mean = _number(value["mean_c"], "mean temperature", nullable=True)
    max_x = None if value["max_x"] is None else _integer(value["max_x"], "maximum x", high=319)
    max_y = None if value["max_y"] is None else _integer(value["max_y"], "maximum y", high=239)
    range_flag = value["range"]
    if range_flag not in (None, "below", "above"):
        raise InvalidRequest("invalid range flag")
    if maximum is None and (max_x is not None or max_y is not None):
        raise InvalidRequest("maximum location requires a maximum")
    if maximum is not None and (max_x is None or max_y is None):
        raise InvalidRequest("maximum requires its location")


    if maximum is None and mean is None and range_flag is None:
        raise InvalidRequest("invalid missing readings")
    if range_flag == "below" and maximum is not None:
        raise InvalidRequest("below-range readings must be null")
    return {"max_c": maximum, "mean_c": mean, "max_x": max_x, "max_y": max_y, "range": range_flag}


def _settings_reference(value) -> str | None:
    if value is not None and (not isinstance(value, str) or _SETTINGS_HASH_RE.fullmatch(value) is None):
        raise InvalidRequest("invalid settings hash")
    return value


def _decode_b64(value, cap: int, label: str) -> bytes:
    if not isinstance(value, str) or len(value) % 4:
        raise InvalidRequest(f"invalid {label}")
    if len(value) > ((cap + 2) // 3) * 4 + 4:
        raise TooLarge(f"{label} is too large")
    try:
        body = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidRequest(f"invalid {label}") from exc
    if len(body) > cap:
        raise TooLarge(f"{label} is too large")
    return body


def _png(body: bytes, label: str) -> None:
    if not body.startswith(_PNG_SIGNATURE):
        raise InvalidRequest(f"invalid {label}")


def _run_stat(value) -> dict:
    if not isinstance(value, dict) or set(value) not in (_RUN_STAT_KEYS, _RUN_STAT_KEYS | {"job", "line"}):
        raise InvalidRequest("invalid statistics row fields")
    parsed = _stat_value({key: value[key] for key in _STAT_VALUE_KEYS}, "statistics row")
    return {"time": _iso(_parse_time(value["time"])), "roi": _roi(value["roi"]),
            "settings": _settings_reference(value["settings"]),
            "range_case": _range_case(value["case"]),
            "settling": _boolean(value["settling"], "settling flag"),
            "job": _job(value.get("job")),
            "line": None if value.get("line") is None else _integer(value["line"], "line", high=2 ** 31 - 1), **parsed}


def _job(value) -> str | None:

    return _text(value, "job", maximum=64, nullable=True, empty=True)


def _cooling(value) -> dict:
    if not isinstance(value, dict) or set(value) not in (_COOLING_KEYS, _COOLING_KEYS | {"time"}):
        raise InvalidRequest("invalid cooling row fields")
    arc_off_at = _iso(_parse_time(value["arc_off_at"], "arc-off time"))
    captured_at = _iso(_parse_time(value["time"], "capture time")) if value.get("time") else None
    if captured_at is not None and captured_at < arc_off_at:
        raise InvalidRequest("capture time precedes arc off")
    mark = _integer(value["mark_s"], "cooling mark", high=60)
    if mark not in _MARKS:
        raise InvalidRequest("invalid cooling mark")
    roi = _roi(value["roi"], empty=True)
    maximum = _number(value["max_c"], "maximum temperature", nullable=True)
    mean = _number(value["mean_c"], "mean temperature", nullable=True)
    range_flag = value["range"]
    if range_flag not in (None, "below", "above"):
        raise InvalidRequest("invalid range flag")
    line = None if value["line"] is None else _integer(value["line"], "line", high=2 ** 31 - 1)
    frame_sha = value["frame_sha"]
    if frame_sha is not None and (not isinstance(frame_sha, str) or _SHA_RE.fullmatch(frame_sha) is None):
        raise InvalidRequest("invalid frame sha256")
    note = _text(value["note"], "cooling note", maximum=200, nullable=True)
    skipped = note is not None and note.startswith("skipped:")
    settings = _settings_reference(value["settings"])
    range_case = _range_case(value["case"], nullable=True)
    settling = _boolean(value["settling"], "settling flag")
    if skipped:
        if roi != "" or any(item is not None for item in (
                maximum, mean, range_flag, settings, range_case, frame_sha)):
            raise InvalidRequest("invalid skipped cooling row")
    elif roi == "" or note not in (None, "settling_adjacent") or range_case is None:
        raise InvalidRequest("invalid cooling row")
    elif maximum is None and mean is None and range_flag is None:
        raise InvalidRequest("invalid cooling readings")
    if note == "settling_adjacent" and (settling or captured_at is None or frame_sha is None):
        raise InvalidRequest("adjacent cooling requires a non-settling captured frame")
    if range_flag == "below" and maximum is not None:
        raise InvalidRequest("below-range readings must be null")
    return {
        "arc_off_at": arc_off_at, "mark_s": mark, "roi": roi, "max_c": maximum, "mean_c": mean,
        "range": range_flag, "settings": settings, "range_case": range_case, "settling": settling,
        "job": _job(value["job"]), "line": line, "frame_sha": frame_sha, "note": note,
        "captured_at": captured_at,
    }


def _range_event(value) -> dict:
    value = _exact(value, _RANGE_KEYS, "range row")
    low = _number(value["low_c"], "range low")
    high = _number(value["high_c"], "range high")
    if low >= high:
        raise InvalidRequest("invalid range limits")
    reason = _text(value["reason"], "range reason", maximum=64)
    if reason != "under 320" and _RANGE_REASON_RE.fullmatch(reason) is None:
        raise InvalidRequest("invalid range reason")
    return {"time": _iso(_parse_time(value["time"])), "range_case": _range_case(value["case"]),
            "low_c": low, "high_c": high, "reason": reason}


def _frame(value) -> dict:
    metadata_keys = {"settings", "job", "line"}
    if not isinstance(value, dict) or set(value) not in (_FRAME_KEYS, _FRAME_KEYS | metadata_keys):
        raise InvalidRequest("invalid frame fields")
    sha = value["sha256"]
    if not isinstance(sha, str) or _SHA_RE.fullmatch(sha) is None:
        raise InvalidRequest("invalid frame sha256")
    size = _integer(value["size"], "frame size", high=RUN_FRAME_MAX)
    if value["kind"] not in ("cooling", "thumb", "reading"):
        raise InvalidRequest("invalid frame kind")
    body = _decode_b64(value["png_b64"], RUN_FRAME_MAX, "encoded frame")
    _png(body, "PNG frame")
    if len(body) != size:
        raise InvalidRequest("frame size differs")
    if hashlib.sha256(body).hexdigest() != sha:
        raise InvalidRequest("frame sha256 differs")
    settings = _settings_reference(value.get("settings"))
    job = _job(value.get("job"))
    line = None if value.get("line") is None else _integer(value["line"], "line", high=2 ** 31 - 1)
    if value["kind"] == "reading":
        if settings is None or not job or line is None:
            raise InvalidRequest("reading frame requires settings and controller location")
        from .interpass_camera import _decode_raw16_png
        try:
            _decode_raw16_png(body)
        except ValueError as exc:
            raise InvalidRequest("invalid raw reading frame") from exc
    return {"sha256": sha, "size": size, "kind": value["kind"],
            "time": _iso(_parse_time(value["time"])), "body": body,
            "settings": settings, "job": job, "line": line}


def validate_run_chunk(obj) -> dict:

    obj = _exact(obj, _RUN_KEYS, "request")
    run_key = obj["run_key"]
    if not isinstance(run_key, str) or _RUN_KEY_RE.fullmatch(run_key) is None:
        raise InvalidRequest("invalid run key")
    if not isinstance(obj["settings"], dict):
        raise InvalidRequest("invalid settings")
    settings = {}
    for digest, record in obj["settings"].items():
        if not isinstance(digest, str) or _SETTINGS_HASH_RE.fullmatch(digest) is None:
            raise InvalidRequest("invalid settings hash")
        _settings(record)
        if hashlib.sha256(_canonical_json(record).encode("utf-8")).hexdigest()[:16] != digest:
            raise InvalidRequest("settings hash differs")
        settings[digest] = dict(record)
    for key, limit, invalid, too_many in (
            ("stats", MAX_STATS, "invalid statistics", "too many statistics rows"),
            ("cooling", MAX_COOLING, "invalid cooling rows", "too many cooling rows"),
            ("ranges", MAX_RANGES, "invalid range rows", "too many range rows"),
            ("frames", MAX_FRAMES, "invalid frames", "too many frames")):
        if not isinstance(obj[key], list):
            raise InvalidRequest(invalid)
        if len(obj[key]) > limit:
            raise TooLarge(too_many)
    complete = obj["complete"]
    if complete is not None:
        count_keys = ("stats", "cooling", "frames", "ranges")
        complete = _exact(complete, frozenset(count_keys), "complete count")
        complete = {key: _integer(complete[key], f"complete {key}") for key in count_keys}
    return {
        "run_key": run_key, "settings": settings, "stats": [_run_stat(row) for row in obj["stats"]],
        "cooling": [_cooling(row) for row in obj["cooling"]],
        "ranges": [_range_event(row) for row in obj["ranges"]],
        "frames": [_frame(row) for row in obj["frames"]], "complete": complete,
    }


def _count(connection, statement: str, parameters) -> int:
    return int(connection.execute(statement, parameters).fetchone()["n"])


def _stored_counts(connection, run_id: int) -> dict:
    return {
        "stats": _count(connection, "SELECT count(*) AS n FROM thermal_stats WHERE run_id = ?", (run_id,)),
        "cooling": _count(connection, "SELECT count(*) AS n FROM thermal_cooling WHERE run_id = ?", (run_id,)),
        "frames": _count(
            connection,
            "SELECT count(*) AS n FROM run_files WHERE run_id = ? AND phase = 'run' "
            "AND kind IN ('thermal-cooling', 'thermal-thumb', 'thermal-reading')",
            (run_id,),
        ),
        "ranges": _count(connection, "SELECT count(*) AS n FROM thermal_ranges WHERE run_id = ?", (run_id,)),
    }


def _ingest_counts(connection, run_id: int) -> dict:
    return {
        "settings": _count(
            connection, "SELECT count(*) AS n FROM thermal_settings WHERE run_id = ?", (run_id,),
        ),
        **_stored_counts(connection, run_id),
    }


def _latest_persisted_settings(connection, run_id: int, request: dict):
    latest = None
    queries = (
        (request["stats"], "time",
         "SELECT settings, t AS observed_at FROM thermal_stats WHERE run_id = ? "
         "AND settings IS NOT NULL AND t >= ? AND t <= ? ORDER BY t DESC LIMIT 1"),
        (request["cooling"], "arc_off_at",
         "SELECT settings, arc_off_at AS observed_at FROM thermal_cooling WHERE run_id = ? "
         "AND settings IS NOT NULL AND arc_off_at >= ? AND arc_off_at <= ? "
         "ORDER BY arc_off_at DESC LIMIT 1"),
    )
    for rows, time_key, statement in queries:
        if not rows:
            continue
        times = [row[time_key] for row in rows]
        row = connection.execute(statement, (run_id, min(times), max(times))).fetchone()
        if row is not None:
            candidate = (_db_moment(row["observed_at"]), row["settings"])
            if latest is None or candidate[0] > latest[0]:
                latest = candidate
    return (None, None) if latest is None else (_iso(latest[0]), latest[1])


def _update_run_summary(connection, run_id: int, request: dict) -> None:
    frame_rows = [row for row in request["stats"] if row["roi"] == "frame"]
    peak = peak_range = None
    if frame_rows:
        first = min(row["time"] for row in frame_rows)
        last = max(row["time"] for row in frame_rows)
        persisted = connection.execute(
            "SELECT max(max_c) AS peak, "
            "max(CASE WHEN range_flag = 'above' THEN 1 ELSE 0 END) AS above "
            "FROM thermal_stats WHERE run_id = ? AND roi = 'frame' AND NOT settling "
            "AND t >= ? AND t <= ?",
            (run_id, first, last),
        ).fetchone()
        peak = None if persisted["peak"] is None else float(persisted["peak"])
        peak_range = "above" if persisted["above"] else None
    settings_at, settings = _latest_persisted_settings(connection, run_id, request)
    cooling = _count(
        connection,
        "SELECT count(*) AS n FROM (SELECT DISTINCT arc_off_at, mark_s FROM thermal_cooling "
        "WHERE run_id = ? AND roi <> '' AND (note IS NULL OR note = 'settling_adjacent')) AS cooling_marks",
        (run_id,),
    )
    connection.execute(
        """INSERT INTO thermal_runs (
            run_id, peak_c, peak_range, cooling, settings, settings_at, revision
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (run_id) DO UPDATE SET
            peak_c = CASE
                WHEN thermal_runs.peak_c IS NULL THEN excluded.peak_c
                WHEN excluded.peak_c IS NULL THEN thermal_runs.peak_c
                WHEN excluded.peak_c > thermal_runs.peak_c THEN excluded.peak_c
                ELSE thermal_runs.peak_c
            END,
            peak_range = CASE
                WHEN thermal_runs.peak_range = 'above' OR excluded.peak_range = 'above'
                    THEN 'above'
                ELSE NULL
            END,
            cooling = excluded.cooling,
            settings = CASE
                WHEN excluded.settings_at IS NOT NULL AND
                     (thermal_runs.settings_at IS NULL OR excluded.settings_at > thermal_runs.settings_at)
                    THEN excluded.settings
                ELSE thermal_runs.settings
            END,
            settings_at = CASE
                WHEN excluded.settings_at IS NOT NULL AND
                     (thermal_runs.settings_at IS NULL OR excluded.settings_at > thermal_runs.settings_at)
                    THEN excluded.settings_at
                ELSE thermal_runs.settings_at
            END,
            revision = thermal_runs.revision + excluded.revision""",
        (run_id, peak, peak_range, cooling, settings, settings_at, 1),
    )


def store_run_chunk(saves, obj) -> dict:

    request = validate_run_chunk(obj)
    stored = {"settings": 0, "stats": 0, "cooling": 0, "frames": 0, "ranges": 0}
    counts = None
    with cell_arc_log._LOCK, cell_arc_log._database(saves) as connection, connection:
        found = connection.execute("SELECT id FROM runs WHERE run_key = ?", (request["run_key"],)).fetchone()
        if found is None:
            raise Conflict("cell run is pending", {"pending": True})
        run_id = int(found["id"])
        references = {row["settings"] for rows in (request["stats"], request["cooling"])
                      for row in rows if row["settings"] is not None}
        references.update(frame["settings"] for frame in request["frames"] if frame["settings"] is not None)
        known = set(request["settings"])
        if references - known:
            known.update(row["hash"] for row in connection.execute(
                "SELECT hash FROM thermal_settings WHERE run_id = ?", (run_id,),
            ))
        if references - known:
            raise InvalidRequest("unknown settings hash")
        for frame in request["frames"]:
            if frame["kind"] not in ("reading", "cooling"):
                continue
            previous = connection.execute(
                "SELECT frame_sha, settings, job, line FROM thermal_frames "
                "WHERE run_id = ? AND captured_at = ? AND kind = ?",
                (run_id, frame["time"], frame["kind"]),
            ).fetchone()
            if previous is not None and (
                    previous["frame_sha"] != frame["sha256"]
                    or any(previous[key] is not None and frame[key] is not None
                           and previous[key] != frame[key] for key in ("settings", "job", "line"))):
                raise InvalidRequest("captured frame identity differs")
        before = _ingest_counts(connection, run_id)
        connection.executemany(
            "INSERT INTO thermal_settings (run_id, hash, settings) VALUES (?, ?, ?) "
            "ON CONFLICT (run_id, hash) DO NOTHING",
            [(run_id, digest, _canonical_json(settings))
             for digest, settings in request["settings"].items()],
        )
        connection.executemany(
            "INSERT INTO files (sha256, size, content) VALUES (?, ?, ?) ON CONFLICT (sha256) DO NOTHING",
            [(frame["sha256"], frame["size"], frame["body"]) for frame in request["frames"]],
        )
        connection.executemany(
            "INSERT INTO run_files (run_id, phase, kind, path, sha256) "
            "VALUES (?, 'run', ?, ?, ?) ON CONFLICT (run_id, phase, path) DO NOTHING",
            [(run_id, "thermal-" + frame["kind"],
              f"thermal/{frame['kind']}/{frame['sha256']}.png", frame["sha256"])
             for frame in request["frames"]],
        )
        connection.executemany(
            "INSERT INTO thermal_frames (run_id, captured_at, frame_sha, kind, settings, job, line) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (run_id, captured_at, kind) DO NOTHING",
            [(run_id, frame["time"], frame["sha256"], frame["kind"], frame["settings"], frame["job"], frame["line"])
             for frame in request["frames"] if frame["kind"] in ("reading", "cooling")],
        )
        connection.executemany(
            "INSERT INTO thermal_stats "
            "(run_id, t, roi, max_c, mean_c, max_x, max_y, range_flag, settings, range_case, settling, job, line) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (run_id, t, roi) DO NOTHING",
            [(run_id, row["time"], row["roi"], row["max_c"], row["mean_c"], row["max_x"],
              row["max_y"], row["range"], row["settings"], row["range_case"], row["settling"], row["job"], row["line"])
             for row in request["stats"]],
        )
        connection.executemany(
            "INSERT INTO thermal_cooling "
            "(run_id, arc_off_at, mark_s, roi, max_c, mean_c, max_x, max_y, range_flag, job, line, "
            "settings, range_case, settling, frame_sha, note, captured_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (run_id, arc_off_at, mark_s, roi) DO NOTHING",
            [(run_id, row["arc_off_at"], row["mark_s"], row["roi"], row["max_c"], row["mean_c"],
              row["range"], row["job"], row["line"], row["settings"], row["range_case"],
              row["settling"], row["frame_sha"], row["note"], row["captured_at"])
             for row in request["cooling"]],
        )
        connection.executemany(
            "INSERT INTO thermal_ranges (run_id, t, range_case, low_c, high_c, reason) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (run_id, t, range_case) DO NOTHING",
            [(run_id, row["time"], row["range_case"], row["low_c"], row["high_c"], row["reason"])
             for row in request["ranges"]],
        )
        after = _ingest_counts(connection, run_id)
        stored = {key: after[key] - before[key] for key in stored}
        if any(stored.values()):
            _update_run_summary(connection, run_id, request)
        if request["complete"] is not None:
            counts = {key: after[key] for key in ("stats", "cooling", "frames", "ranges")}
    if request["complete"] is not None:
        if counts != request["complete"]:
            raise Conflict("counts differ", {"counts": counts})


        try:
            from .thermal_calibration_ingest import fit_runs
            fit_runs(Path(saves), [run_id])
        except (ValueError, OSError, StoreUnavailable):
            _LOG.exception("range calibration refit failed for recording %s", run_id)
        return {"ok": True, "run_id": run_id, "complete": True}
    return {"ok": True, "run_id": run_id, "complete": False, "stored": stored}


_LIVE_LOCK = threading.RLock()
_LIVE_RING: deque[dict] = deque(maxlen=30)
_LIVE_LATEST: dict | None = None
_LIVE_SEQ = 0
_LIVE_ACCEPTED_AT: float | None = None
_WATCHED_AT: float | None = None
_clock = time.time


def _seconds(now=None) -> float:
    if now is None:
        return float(_clock())
    if isinstance(now, dt.datetime):
        if now.utcoffset() is None:
            raise ValueError("now must include an offset")
        return now.timestamp()
    return float(now)


def _now(now=None) -> dt.datetime:
    if isinstance(now, dt.datetime):
        if now.utcoffset() is None:
            raise ValueError("now must include an offset")
        return now.astimezone(dt.timezone.utc)
    return dt.datetime.fromtimestamp(_seconds(now), tz=dt.timezone.utc)


def _live_rois(value) -> list[dict]:
    if not isinstance(value, list) or len(value) > 16:
        raise InvalidRequest("invalid ROIs")
    found, answer = set(), []
    keys = frozenset({"name", "x", "y", "w", "h"})
    for item in value:
        item = _exact(item, keys, "ROI")
        name = _roi(item["name"])
        if name == "frame" or name in found:
            raise InvalidRequest("invalid ROI")
        x = _integer(item["x"], "ROI x", high=319)
        y = _integer(item["y"], "ROI y", high=239)
        w = _integer(item["w"], "ROI width", low=1, high=320)
        h = _integer(item["h"], "ROI height", low=1, high=240)
        if x + w > 320 or y + h > 240:
            raise InvalidRequest("ROI is outside the frame")
        found.add(name)
        answer.append({"name": name, "x": x, "y": y, "w": w, "h": h})
    return answer


def _live_image(value):
    if value is None:
        return None
    keys = frozenset({"png_b64", "width", "height", "min_c", "max_c"})
    if not isinstance(value, dict) or set(value) not in (keys, keys | {"markers"}):
        raise InvalidRequest("invalid image fields")
    if type(value["width"]) is not int or type(value["height"]) is not int \
            or (value["width"], value["height"]) != (160, 120):
        raise InvalidRequest("invalid image dimensions")
    body = _decode_b64(value["png_b64"], LIVE_IMAGE_MAX, "encoded image")
    _png(body, "PNG image")
    if len(body) < 24 or body[8:12] != b"\0\0\0\r" or body[12:16] != b"IHDR" \
            or struct.unpack(">II", body[16:24]) != (160, 120):
        raise InvalidRequest("invalid PNG dimensions")
    minimum = _number(value["min_c"], "image minimum", nullable=True)
    maximum = _number(value["max_c"], "image maximum", nullable=True)

    if (minimum is None) != (maximum is None):
        raise InvalidRequest("image temperature bounds must both be present or absent")
    if minimum is not None and minimum > maximum:
        raise InvalidRequest("image minimum exceeds maximum")
    markers, names = [], set()
    raw_markers = value.get("markers", [])
    if not isinstance(raw_markers, list) or len(raw_markers) > 35:
        raise InvalidRequest("invalid image markers")
    for marker in raw_markers:
        marker = _exact(marker, frozenset({"name", "x", "y", "c"}), "image marker")
        name = _roi(marker["name"])
        if name in names:
            raise InvalidRequest("duplicate image marker")
        names.add(name)
        reading = _number(marker["c"], "marker temperature")
        if minimum is None or not minimum - 0.011 <= reading <= maximum + 0.011:
            raise InvalidRequest("marker is outside image temperature bounds")
        markers.append({"name": name, "x": _number(marker["x"], "marker x", low=0, high=1),
                        "y": _number(marker["y"], "marker y", low=0, high=1), "c": reading})
    return {"width": 160, "height": 120, "png_b64": value["png_b64"],
            "min_c": minimum, "max_c": maximum, "body": body, "markers": markers}


def _progress(value):
    if value is None:
        return None
    keys = frozenset({"id", "state", "steps", "emissivity", "reading_c", "error"})
    value = _exact(value, keys, "calibration progress")
    identifier = value["id"]
    if not isinstance(identifier, str) or _RUN_KEY_RE.fullmatch(identifier) is None:
        raise InvalidRequest("invalid calibration id")
    if value["state"] not in ("running", "done", "failed"):
        raise InvalidRequest("invalid calibration state")
    if not isinstance(value["steps"], list) or len(value["steps"]) > 9:
        raise InvalidRequest("invalid calibration steps")
    steps = []
    for step in value["steps"]:
        step = _exact(step, frozenset({"emissivity", "reading_c"}), "calibration step")
        steps.append({"emissivity": _number(step["emissivity"], "emissivity", low=0.05, high=1.0),
                      "reading_c": _number(step["reading_c"], "calibration reading")})
    emissivity = _number(value["emissivity"], "emissivity", low=0.05, high=1.0, nullable=True)
    reading = _number(value["reading_c"], "calibration reading", nullable=True)
    error = _text(value["error"], "calibration error", maximum=500, nullable=True, empty=True)
    return {"id": identifier, "state": value["state"], "steps": steps, "emissivity": emissivity,
            "reading_c": reading, "error": error}


def _camera_ack(value):
    if value is None:
        return None
    if not isinstance(value, dict) or not {"id", "enabled"} <= value.keys() \
            or value.keys() - {"id", "enabled", "aiming", "error", "attempted_id", "action", "expires_at", "focus", "autofocus_version"}:
        raise InvalidRequest("invalid camera control acknowledgment")
    identifier = value["id"]
    if identifier is not None and (not isinstance(identifier, str)
                                    or _RUN_KEY_RE.fullmatch(identifier) is None):
        raise InvalidRequest("invalid camera control id")
    attempted = value.get("attempted_id")
    if attempted is not None and (not isinstance(attempted, str)
                                 or _RUN_KEY_RE.fullmatch(attempted) is None):
        raise InvalidRequest("invalid attempted camera control id")
    enabled = _boolean(value["enabled"], "camera enabled")
    aiming = _boolean(value.get("aiming", False), "camera positioning")
    if aiming and not enabled:
        raise InvalidRequest("positioning requires the camera on")
    result = {"id": identifier, "enabled": enabled, "aiming": aiming, "attempted_id": attempted,
              "error": _text(value.get("error"), "camera control error", maximum=240, nullable=True)}
    if "autofocus_version" in value:
        version = value["autofocus_version"]
        if type(version) is not int or not 1 <= version <= 1000:
            raise InvalidRequest("invalid autofocus capability")
        result["autofocus_version"] = version
    if "action" in value or "expires_at" in value:
        if value.get("action") != "autofocus":
            raise InvalidRequest("invalid camera action")
        result.update(action="autofocus", expires_at=_number(value.get("expires_at"), "focus expiry", low=0, high=10_000_000_000))
    if "focus" in value:
        focus = _exact(value["focus"], frozenset({"state", "position"}), "focus result")
        if focus["state"] not in ("running", "done", "failed") or (
                focus["position"] is not None and (type(focus["position"]) is not int
                                                   or not 0 <= focus["position"] <= 65535)):
            raise InvalidRequest("invalid autofocus result")
        result["focus"] = dict(focus)
    return result


def _validate_live(obj) -> dict:
    if not isinstance(obj, dict) or set(obj) not in (_LIVE_KEYS, _LIVE_KEYS | {"camera_control"}):
        raise InvalidRequest("invalid live request fields")
    control = _camera_ack(obj.get("camera_control"))
    if obj.get("state") == "off" and (control is None or control["enabled"]):
        raise InvalidRequest("off camera requires an acknowledgment")
    if control is not None and not control["enabled"] and (
            obj.get("image") is not None or obj.get("stats") or obj.get("frame_time") is not None):
        raise InvalidRequest("off camera cannot contain a current frame")
    if obj["state"] not in _LIVE_STATES:
        raise InvalidRequest("invalid live state")
    run_key = obj["run_key"]
    if run_key is not None and (not isinstance(run_key, str) or _RUN_KEY_RE.fullmatch(run_key) is None):
        raise InvalidRequest("invalid run key")
    job = _text(obj["job"], "job", maximum=64, nullable=True, empty=True)
    line = None if obj["line"] is None else _integer(obj["line"], "line", high=2 ** 31 - 1)
    if obj["arc_on"] is not None and type(obj["arc_on"]) is not bool:
        raise InvalidRequest("invalid arc state")
    rois = _live_rois(obj["rois"])
    names = {item["name"] for item in rois} | {"frame"}
    if not isinstance(obj["stats"], dict) or len(obj["stats"]) > 17:
        raise InvalidRequest("invalid statistics")
    stats = {}
    for name, value in obj["stats"].items():
        if name not in names:
            raise InvalidRequest("invalid statistics ROI")
        stats[name] = _stat_value(value)
    settings = None if obj["settings"] == {} else _settings(obj["settings"])
    frame_time = None if obj["frame_time"] is None else _iso(_parse_time(obj["frame_time"], "frame time"))
    return {
        "time": _iso(_parse_time(obj["time"])), "frame_time": frame_time,
        "state": obj["state"], "run_key": run_key, "job": job,
        "line": line, "arc_on": obj["arc_on"], "stats": stats, "settings": settings, "rois": rois,
        "image": _live_image(obj["image"]),
        "interpass_max_c": _number(obj["interpass_max_c"], "interpass maximum", nullable=True),
        "dropped": _integer(obj["dropped"], "dropped count"),
        "incomplete": _integer(obj["incomplete"], "incomplete count"),
        "settling": _boolean(obj["settling"], "settling flag"),
        "calibration": _progress(obj["calibration"]),
        "camera_control": control,
    }


def mark_watched(now=None) -> None:
    global _WATCHED_AT
    with _LIVE_LOCK:
        _WATCHED_AT = _seconds(now)


def _wire_pending(pending):
    if pending is None:
        return None
    return {key: pending[key] for key in ("id", "roi", "stat", "target_c", "reflected_k", "atmospheric_k")}


def store_live(obj, now=None, *, saves=None) -> dict:

    global _LIVE_ACCEPTED_AT, _LIVE_LATEST, _LIVE_SEQ
    request = _validate_live(obj)
    moment = _seconds(now)
    with _LIVE_LOCK:
        watched = _WATCHED_AT is not None and 0.0 <= moment - _WATCHED_AT < 30.0

        if _LIVE_ACCEPTED_AT is not None and 0.0 <= moment - _LIVE_ACCEPTED_AT < (0.08 if watched else 0.15):
            raise TooFrequent("too frequent")
        _LIVE_ACCEPTED_AT = moment
        _LIVE_SEQ += 1
        request["seq"] = _LIVE_SEQ
        request["received_at"] = moment
        _LIVE_LATEST = request
        _LIVE_RING.append(request)
    pending = None
    root = Path(saves) if saves is not None else _ACTIVE_SAVES
    if root is not None:
        pending = _live_calibration(root, request["calibration"], now)
    reply = {"ok": True, "push_s": 1 if watched or pending is not None else 5,
             "calibration": pending, "cancel": _cancel_reply(now)}
    if watched:

        reply["preview_s"] = 0.25
        reply["fast_preview_s"] = 0.125
    control = None if root is None else _read_control(root)
    if control is not None:
        reply["camera_control"] = {key: control[key] for key in ("id", "enabled", "aiming", "action", "expires_at")
                                   if key in control}
    return reply


_CONTROL_LOCK = threading.RLock()


def _read_control(saves):
    path = Path(saves) / "_cell" / "thermal-control.json"
    with _CONTROL_LOCK:
        try:
            if path.stat().st_size > 4096:
                raise StoreUnavailable("camera control store is too large")
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise StoreUnavailable("camera control store is unavailable") from exc
        try:
            if not isinstance(value, dict) or set(value) not in (
                    {"id", "enabled", "aiming", "by", "at"},
                    {"id", "enabled", "aiming", "by", "at", "action", "expires_at"}):
                raise InvalidRequest("invalid camera control fields")
            if not isinstance(value["id"], str) or _RUN_KEY_RE.fullmatch(value["id"]) is None:
                raise InvalidRequest("invalid camera control id")
            _boolean(value["enabled"], "camera enabled")
            _boolean(value["aiming"], "camera positioning")
            if value["aiming"] and not value["enabled"]:
                raise InvalidRequest("positioning requires the camera on")
            if "action" in value:
                if value["action"] != "autofocus" or not value["aiming"]:
                    raise InvalidRequest("invalid camera action")
                _number(value["expires_at"], "focus expiry", low=0, high=10_000_000_000)
            _by(value["by"])
            _parse_time(value["at"])
        except InvalidRequest as exc:
            raise StoreUnavailable("camera control store is invalid") from exc
        return value


def request_control(saves, by, obj, now=None) -> dict:
    if not isinstance(obj, dict) or set(obj) not in ({"enabled"}, {"enabled", "aiming"}, {"action"}):
        raise InvalidRequest("invalid camera control fields")
    focus = "action" in obj
    if focus and obj["action"] != "autofocus":
        raise InvalidRequest("unsupported camera action")
    enabled = True if focus else _boolean(obj["enabled"], "camera enabled")
    aiming = True if focus else _boolean(obj.get("aiming", False), "camera positioning")
    if aiming and not enabled:
        raise InvalidRequest("positioning requires the camera on")
    if aiming:
        with _LIVE_LOCK:
            latest = _LIVE_LATEST
            if latest is not None and _seconds(now) - latest["received_at"] < 15 \
                    and (latest["run_key"] is not None or latest["state"] in ("cooling", "calibrating")
                         or latest["arc_on"] is True):
                raise Conflict("Camera positioning is unavailable while recording or calibrating.")
    value = {"id": secrets.token_hex(16), "enabled": enabled, "aiming": aiming,
             "by": _by(by), "at": _iso(_now(now))}
    path = Path(saves) / "_cell" / "thermal-control.json"
    temporary = path.with_name("." + path.name + "." + secrets.token_hex(8) + ".tmp")
    with _CONTROL_LOCK:
        _read_control(saves)
        current = control_view(saves, now)
        if current.get("focus", {}).get("state") == "running":
            raise Conflict("Autofocus is still running; wait before changing camera controls.")
        if focus:
            if not current["autofocus_supported"]:
                raise Conflict("Autofocus is unavailable on this camera agent; update it before requesting focus.")
            with _LIVE_LOCK:
                latest = _LIVE_LATEST
                failed_focus = current.get("focus", {}).get("state") == "failed"
                if (latest is None or not 0 <= _seconds(now) - latest["received_at"] < 3
                        or latest["state"] != "idle" or latest["run_key"] is not None
                        or latest["arc_on"] is not False or latest["settling"]
                        or latest["settings"].get("case") != 1
                        or (current["pending"] and not failed_focus) or not current["reported_aiming"]):
                    raise Conflict("Autofocus requires fresh camera positioning on an idle, cool scene.")


                value.update(action="autofocus", expires_at=_parse_time(latest["time"]).timestamp() + 15)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(value, stream, sort_keys=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            if os.name != "nt":
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except OSError as exc:
            raise StoreUnavailable("camera control could not be saved") from exc
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        return control_view(saves, now)


def control_view(saves=None, now=None) -> dict:
    requested = None if saves is None else _read_control(saves)
    with _LIVE_LOCK:
        latest = _LIVE_LATEST
        reported = None if latest is None else latest.get("camera_control")
        stale = latest is None or not 0 <= _seconds(now) - latest["received_at"] <= 15
    enabled = requested["enabled"] if requested else reported["enabled"] if reported else True
    aiming = requested["aiming"] if requested else reported["aiming"] if reported else False
    identifier = None if requested is None else requested["id"]
    relevant = reported is not None and (requested is None or reported["id"] == identifier
                                         or reported["attempted_id"] == identifier)
    error = None if stale or not relevant else reported["error"]
    pending = stale or reported is None or bool(error) or reported["enabled"] != enabled \
        or reported["aiming"] != aiming or (identifier is not None and reported["id"] != identifier)
    focus = None if stale or not relevant else reported.get("focus")
    if requested and requested.get("action") == "autofocus":
        pending = pending or focus is None or focus["state"] == "running"
    result = {"id": identifier, "enabled": enabled, "aiming": aiming,
            "reported_enabled": None if reported is None else reported["enabled"],
            "reported_aiming": None if reported is None else reported["aiming"],
            "pending": pending, "supported": reported is not None, "stale": stale,
            "autofocus_supported": not stale and reported is not None and reported.get("autofocus_version") == 1,
            "error": error}
    if focus is not None:
        result["focus"] = focus
    return result


def _frame_max(push: dict):
    frame = push["stats"].get("frame")
    return None if frame is None else frame["max_c"]


def _fresh_at(push: dict) -> float:

    captured = push.get("frame_time")
    if captured is None:
        return push["received_at"]
    lag = _parse_time(push["time"]).timestamp() - _parse_time(captured, "frame time").timestamp()
    return push["received_at"] - max(0.0, lag)


def view(now=None, *, saves=None, preview=False) -> dict:
    moment = _seconds(now)
    control = control_view(saves, now)
    with _LIVE_LOCK:
        latest = _LIVE_LATEST
        ring = [] if preview else list(_LIVE_RING)
        if latest is None:
            return {"seq": None, "age_s": None, "stale": True, "emissivity_default": False,
                    "recent": [], "image": None, "settings_line": None, "control": control,
                    "thermocouple": thermocouple_reference.view(now)}
        shown = {key: value for key, value in latest.items()
                 if key not in ("received_at", "calibration", "seq", "image")}
        image_value = latest["image"]
        image_keys = ("width", "height", "min_c", "max_c", "markers")
        if preview:
            image_keys += ("png_b64",)
        shown["image"] = None if image_value is None else {
            key: image_value[key] for key in image_keys}
        age = max(0.0, moment - _fresh_at(latest))
        settings = latest["settings"]
        settings_line = None if settings is None else {
            "emissivity": settings["emissivity"],
            "reflected_c": round(settings["reflected_k"] - 273.15, 2),
            "ambient_c": round(settings["atmospheric_k"] - 273.15, 2),
            "case": settings["case"], "low_c": round(settings["case_low_k"] - 273.15, 2),
            "high_c": round(settings["case_high_k"] - 273.15, 2),
        }
        shown.update({
            "seq": latest["seq"], "age_s": round(age, 1), "stale": age > (3.0 if preview else 15.0),
            "emissivity_default": settings is not None and abs(settings["emissivity"] - 0.95) < 1e-9,
            "recent": [{"seq": item["seq"], "time": item["time"], "frame_max_c": _frame_max(item)}
                       for item in ring],
            "settings_line": settings_line,
            "control": control,
            "thermocouple": thermocouple_reference.view(now),
        })
        return shown


def image(seq: int):
    if type(seq) is not int or seq < 0:
        return None
    with _LIVE_LOCK:
        found = next((item for item in _LIVE_RING if item["seq"] == seq), None)
        return None if found is None or found["image"] is None else found["image"]["body"]


_CALIBRATION_LOCK = threading.RLock()
_ACTIVE_SAVES: Path | None = None
_CALIBRATION_CACHE: dict[Path, tuple[tuple[int, int] | None, dict]] = {}
_CALIBRATION_ERROR_LOGGED = False
_CANCELLED: deque[tuple[float, str]] = deque()


def _calibration_path(saves) -> Path:
    global _ACTIVE_SAVES
    _ACTIVE_SAVES = Path(saves).absolute()
    return _ACTIVE_SAVES / "_cell" / "thermal-calibration.json"


def _empty_store() -> dict:
    return {"pending": None, "history": []}


def _calibration_stamp(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StoreUnavailable("thermal calibration store is unavailable") from exc
    if info.st_size > CALIBRATION_MAX_BYTES:
        raise StoreUnavailable("thermal calibration store is too large")
    return info.st_mtime_ns, info.st_size


def _read_calibration(path: Path) -> dict:
    stamp = _calibration_stamp(path)
    cached = _CALIBRATION_CACHE.get(path)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    if stamp is None:
        value = _empty_store()
        _CALIBRATION_CACHE[path] = (None, value)
        return value
    try:
        value = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise StoreUnavailable("thermal calibration store is unavailable") from exc
    if not isinstance(value, dict) or set(value) != {"pending", "history"} \
            or value["pending"] is not None and not isinstance(value["pending"], dict) \
            or not isinstance(value["history"], list) \
            or len(value["history"]) > CALIBRATION_HISTORY_MAX + 1 \
            or len(value["history"]) == CALIBRATION_HISTORY_MAX + 1 and value["pending"] is not None:
        raise StoreUnavailable("thermal calibration store is invalid")
    _CALIBRATION_CACHE[path] = (stamp, value)
    return value


def _write_calibration(path: Path, value: dict) -> None:
    body = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(body) > CALIBRATION_MAX_BYTES:
        raise StoreUnavailable("thermal calibration store is too large")
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise
        os.replace(temporary, path)
        stamp = _calibration_stamp(path)
        _CALIBRATION_CACHE[path] = (stamp, value)
    except StoreUnavailable:
        _CALIBRATION_CACHE.pop(path, None)
        raise
    except OSError as exc:
        _CALIBRATION_CACHE.pop(path, None)
        try:
            temporary.unlink()
        except OSError:
            pass
        raise StoreUnavailable("thermal calibration store is unavailable") from exc


def _history_room(store: dict, reserve=1) -> None:
    if len(store["history"]) + reserve > CALIBRATION_HISTORY_MAX:
        raise Conflict("calibration history is full")


def _calibration_entry(pending: dict, *, at: dt.datetime, state: str, progress=None, by=None) -> dict:
    progress = progress or {}
    return {
        "kind": "emissivity", "id": pending["id"], "by": by or pending["by"], "at": _iso(at),
        "requested_at": pending["requested_at"], "roi": pending["roi"], "stat": pending["stat"],
        "thermocouple_c": pending["thermocouple_c"],
        "thermocouple_time": pending["thermocouple_time"], "reflected_c": pending["reflected_c"],
        "ambient_c": pending["ambient_c"], "state": state, "emissivity": progress.get("emissivity"),
        "reading_c": progress.get("reading_c"), "steps": progress.get("steps", []),
        "error": progress.get("error"),
    }


def _expire(store: dict, moment: dt.datetime) -> bool:
    pending = store["pending"]
    if pending is None:
        return False
    try:
        requested = _parse_time(pending["requested_at"], "calibration request time")
    except (KeyError, InvalidRequest) as exc:
        raise StoreUnavailable("thermal calibration store is invalid") from exc
    if (moment - requested).total_seconds() <= 300.0:
        return False
    store["history"].append(_calibration_entry(pending, at=moment, state="expired"))
    store["pending"] = None
    return True


def _load_current(path: Path, moment: dt.datetime) -> dict:
    store = _read_calibration(path)
    if _expire(store, moment):
        _write_calibration(path, store)
    return store


def _process_progress(saves, progress, now=None):
    moment = _now(now)
    path = _calibration_path(saves)
    with _CALIBRATION_LOCK:
        store = _load_current(path, moment)
        pending = store["pending"]
        if progress is not None and pending is not None and progress["id"] == pending["id"] \
                and progress["state"] in ("done", "failed"):
            store["history"].append(_calibration_entry(
                pending, at=moment, state=progress["state"], progress=progress,
            ))
            store["pending"] = None
            _write_calibration(path, store)
            pending = None
        return pending


def _live_calibration(saves, progress, now=None):
    global _CALIBRATION_ERROR_LOGGED
    try:
        pending = _wire_pending(_process_progress(saves, progress, now))
    except Exception:
        with _CALIBRATION_LOCK:
            if not _CALIBRATION_ERROR_LOGGED:
                _LOG.exception("thermal calibration store failed during a live push")
            _CALIBRATION_ERROR_LOGGED = True
        return None
    with _CALIBRATION_LOCK:
        _CALIBRATION_ERROR_LOGGED = False
    return pending


def _prune_cancelled(moment: float) -> None:
    while _CANCELLED and moment - _CANCELLED[0][0] >= 600.0:
        _CANCELLED.popleft()


def _remember_cancel(identifier: str, now=None) -> None:
    moment = _seconds(now)
    with _CALIBRATION_LOCK:
        _prune_cancelled(moment)
        _CANCELLED.append((moment, identifier))


def _cancel_reply(now=None) -> str | None:
    moment = _seconds(now)
    with _CALIBRATION_LOCK:
        _prune_cancelled(moment)
        return None if not _CANCELLED else _CANCELLED[-1][1]


def _live_for_action(now, maximum_age: float) -> dict:
    moment = _seconds(now)
    with _LIVE_LOCK:
        latest = _LIVE_LATEST
        age = None if latest is None else moment - _fresh_at(latest)
        if latest is None or age < 0.0 or age >= maximum_age:
            raise StoreUnavailable("a fresh thermal live push is required")
        return latest


def _by(value) -> str:
    return _text(value, "administrator", maximum=320)


def request_calibration(saves, by, obj, now=None) -> dict:

    if not isinstance(obj, dict):
        raise InvalidRequest("invalid calibration request")
    thermocouple_key = "thermocouple_c" if "thermocouple_c" in obj else "target_c"
    expected = {"roi", "stat", thermocouple_key, "thermocouple_time", "reflected_c", "ambient_c"}
    if set(obj) != expected:
        raise InvalidRequest("invalid calibration request fields")
    moment = _now(now)
    latest = _live_for_action(now, 15.0)
    if latest["run_key"] is not None:
        raise Conflict("calibration is refused while a run is open")
    roi = obj["roi"]
    available = {"frame", *(item["name"] for item in latest["rois"])}
    if not isinstance(roi, str) or roi not in available:
        raise InvalidRequest("invalid calibration ROI")
    if obj["stat"] not in ("max", "mean"):
        raise InvalidRequest("invalid calibration statistic")
    target = _number(obj[thermocouple_key], "thermocouple temperature", low=0.0, high=1500.0)
    reflected = _number(obj["reflected_c"], "reflected temperature", low=-40.0, high=100.0)
    ambient = _number(obj["ambient_c"], "ambient temperature", low=-40.0, high=100.0)
    measured = _parse_time(obj["thermocouple_time"], "thermocouple time")
    age = (moment - measured).total_seconds()
    if age < -60.0 or age > 1800.0:
        raise InvalidRequest("thermocouple time is not current")
    pending = {
        "id": secrets.token_hex(16), "by": _by(by), "requested_at": _iso(moment), "roi": roi,
        "stat": obj["stat"], "target_c": target, "thermocouple_c": target,
        "thermocouple_time": _iso(measured), "reflected_c": reflected, "ambient_c": ambient,
        "reflected_k": reflected + 273.15, "atmospheric_k": ambient + 273.15,
    }
    path = _calibration_path(saves)
    with _CALIBRATION_LOCK:
        store = _load_current(path, moment)
        _history_room(store, reserve=2)
        if store["pending"] is not None:
            raise Conflict("a calibration is already pending")
        store["pending"] = pending
        _write_calibration(path, store)
    return pending


def cancel(saves, by, identifier, now=None) -> dict:
    if not isinstance(identifier, str) or _RUN_KEY_RE.fullmatch(identifier) is None:
        raise InvalidRequest("invalid calibration id")
    moment = _now(now)
    path = _calibration_path(saves)
    with _CALIBRATION_LOCK:
        store = _load_current(path, moment)
        pending = store["pending"]
        if pending is None or pending.get("id") != identifier:
            raise Conflict("calibration is not pending")
        entry = _calibration_entry(pending, at=moment, state="cancelled", by=_by(by))
        store["history"].append(entry)
        store["pending"] = None
        _write_calibration(path, store)
        _remember_cancel(identifier, now)
    return entry


def units_check(saves, by, obj, now=None) -> dict:
    obj = _exact(obj, frozenset({"roi", "stat", "reference_c", "note"}), "units check")
    latest = _live_for_action(now, 10.0)
    roi = obj["roi"]
    available = {"frame", *(item["name"] for item in latest["rois"])}
    if not isinstance(roi, str) or roi not in available or obj["stat"] not in ("max", "mean"):
        raise InvalidRequest("invalid units-check region")
    stat = latest["stats"].get(roi)
    reading = None if stat is None else stat[obj["stat"] + "_c"]
    settings = latest["settings"]
    if stat is None or stat["range"] is not None or reading is None or settings is None:
        raise Conflict("thermal reading is unavailable")
    reference = _number(obj["reference_c"], "reference temperature")
    note = _text(obj["note"], "units-check note", maximum=200, empty=True)
    moment = _now(now)
    ir_format = settings["ir_format"]
    if ir_format == "TemperatureLinear10mK":
        raw = (reading + 273.15) * 100.0
        other_format = "TemperatureLinear100mK"
        as_other = raw / 10.0 - 273.15
    else:
        raw = (reading + 273.15) * 10.0
        other_format = "TemperatureLinear10mK"
        as_other = raw / 100.0 - 273.15
    entry = {
        "kind": "units", "by": _by(by), "at": _iso(moment), "roi": roi, "stat": obj["stat"],
        "reference_c": reference, "reading_c": reading, "ir_format": ir_format,
        "as_other_c": as_other, "other_format": other_format,
        "within_3c": abs(reading - reference) <= 3.0, "note": note,
    }
    path = _calibration_path(saves)
    with _CALIBRATION_LOCK:
        store = _load_current(path, moment)
        _history_room(store, reserve=2)
        store["history"].append(entry)
        _write_calibration(path, store)
    return entry


def reference_point(saves, by, obj, now=None) -> dict:

    automatic = isinstance(obj, dict) and obj.get("source") == "sap_t4"
    common = {"seq", "frame_time", "series", "label", "probe", "stable", "note"}
    if isinstance(obj, dict) and "procedure" in obj:
        common.add("procedure")
    fields = {"source", "sample_id"} if automatic else {"reference_c", "uncertainty_c", "meter", "channel", "tc_type"}
    obj = _exact(obj, frozenset(common | fields), "reference point")
    by = _by(by)
    _integer(obj["seq"], "frame sequence", low=1)
    _parse_time(obj["frame_time"], "frame time")
    if automatic:
        if not isinstance(obj["sample_id"], str) or _SHA_RE.fullmatch(obj["sample_id"]) is None:
            raise InvalidRequest("invalid thermocouple sample")
        reference = uncertainty = None
    else:
        reference = _number(obj["reference_c"], "reference temperature")
        uncertainty = _number(obj["uncertainty_c"], "total reference uncertainty", low=0, high=100,
                              nullable=True)
    descriptions = ("series", "label", "probe", "note") if automatic else ("series", "label", "meter", "probe", "note")
    metadata = {key: _text(obj[key], key, maximum=200, empty=key == "note").strip()
                for key in descriptions}
    if any(not metadata[key] for key in descriptions if key != "note"):
        raise InvalidRequest("check, point, meter and probe descriptions are required")
    if not automatic and (obj["tc_type"] not in ("J", "K", "T", "E") or obj["channel"] not in ("T1", "T2")):
        raise InvalidRequest("select the actual thermocouple type and input")
    if obj["stable"] is not True:
        raise InvalidRequest("confirm a valid Celsius reading and a stable plate and probe")
    identifier = hashlib.sha256(_canonical_json([by, obj]).encode()).hexdigest()
    path = _calibration_path(saves)
    with _CALIBRATION_LOCK:
        store = _load_current(path, _now(now))
        previous = next((p for p in store["history"] if p.get("id") == identifier), None)
        if previous is not None:
            return previous
        procedure = None
        if "procedure" in obj:
            from . import thermal_procedure
            procedure = thermal_procedure.context(store["history"], obj["procedure"])
            if any(r.get("procedure", {}).get("id") == procedure["id"]
                   and r.get("frame_time") == obj["frame_time"] for r in store["history"]):
                raise Conflict("each procedure repeat requires a new camera observation")
        if store["pending"] is not None:
            raise Conflict("finish or cancel emissivity tuning before recording points")
        with _LIVE_LOCK:
            source = thermocouple_reference.snapshot(obj["sample_id"], now) if automatic else None
            if automatic:
                if source is None:
                    raise Conflict("wait for a fresh, advancing T4 reading with no invalid sensor flags")
                reference, uncertainty = source["temperature_c"], source["uncertainty_c"]
                metadata["meter"] = "SAP " + source["device"]["model"]
            latest = _live_for_action(now, 3.0)
            selected = next((p for p in _LIVE_RING if p["seq"] == obj["seq"]
                             and p["frame_time"] == obj["frame_time"]), None)
            if selected is None or not 0 <= _seconds(now) - _fresh_at(selected) < 3.0:
                raise Conflict("the selected camera frame expired; read the meter again")
            if _parse_time(selected["frame_time"]) > _parse_time(selected["time"]):
                raise Conflict("camera capture time is ahead of its cell timestamp")
            if automatic and abs((_parse_time(source["sample_time"]) - _parse_time(selected["frame_time"])).total_seconds()) > 1.5:
                raise Conflict("T4 and camera capture must be within 1.5 seconds on the cell clock")
            for push in (latest, selected):
                control = push.get("camera_control")
                if (push["state"] != "idle" or push["run_key"] is not None or push["arc_on"] is True
                        or push["settling"] or push["calibration"] is not None and push["calibration"]["state"] == "running"
                        or control is not None and (not control["enabled"] or control["aiming"] or control["error"])):
                    raise Conflict("wait for an idle camera with no settling, positioning or tuning")
            settings = selected["settings"]
            if not settings or not settings.get("serial") or settings != latest["settings"]:
                raise Conflict("camera identity or settings unavailable or changed; read the meter again")
            centre = selected["stats"].get("centre20")
            expected_roi = {"name": "centre20", "x": 150, "y": 110, "w": 20, "h": 20}
            if (expected_roi not in selected["rois"] or centre is None or centre["range"] is not None
                    or centre["mean_c"] is None or selected["image"] is None):
                raise Conflict("a valid, unclipped centre 20 × 20 reading is required")
            reading = centre["mean_c"]
            low, high = settings["case_low_k"] - 273.15, settings["case_high_k"] - 273.15
            if not low <= reading < high:
                raise Conflict("camera reading is outside its active range")

            if not any(p["seq"] < selected["seq"] and p["frame_time"] is not None
                       and 0 < (_parse_time(selected["frame_time"]) - _parse_time(p["frame_time"])).total_seconds() <= 3
                       and p["settings"] == settings and not p["settling"] for p in _LIVE_RING):
                raise Conflict("wait for advancing camera frames before recording")
            error = reading - reference
            tolerance = max(2.0, 0.02 * abs(reference))
            provisional = automatic and source["quality"] != "ok"
            if provisional:
                assessment = "reference_provisional"
            elif not low <= reference < high:
                assessment = "reference_outside_range"
            elif uncertainty is None:
                assessment = "uncertainty_unknown"
            elif abs(error) + uncertainty <= tolerance:
                assessment = "within_with_uncertainty"
            elif abs(error) - uncertainty > tolerance:
                assessment = "outside_with_uncertainty"
            else:
                assessment = "overlaps_limit"
            entry = {"kind": "reference", "id": identifier, "by": by, "at": _iso(_now(now)),
                     **metadata, "meter_channel": source["channel"] if automatic else obj["channel"],
                     "tc_type": source["tc_type"] if automatic else obj["tc_type"],
                     "reference_c": reference, "uncertainty_c": uncertainty, "units": "C",
                     "reference_timing": "cell_clock_received_sample_pair" if automatic else "manual_at_recording_stable_plate",
                     "stable_attested": True,
                     "roi": "centre20", "stat": "mean", "reading_c": reading,
                     "error_c": error, "tolerance_c": tolerance,
                     "within_nominal": None if provisional else abs(error) <= tolerance,
                     "assessment": assessment, "seq": selected["seq"], "frame_time": selected["frame_time"],
                     "cell_time": selected["time"], "received_at": _iso(_now(selected["received_at"])),
                     "frame_age_s": _seconds(now) - _fresh_at(selected), "settings": dict(settings),
                     "camera_stats": selected["stats"], "rois": selected["rois"],
                     "settling": selected["settling"], "state": selected["state"],
                     "nuc": None, "quality_basis": "operator_stability_attestation;live_feed_has_no_nuc_flag",
                     "image_sha256": hashlib.sha256(selected["image"]["body"]).hexdigest(),
                     "reading_basis": "device_before_fred_range_correction"}
            if automatic:
                entry.update(reference_source=source, thermocouple_time=source["sample_time"],
                             source_quality=source["quality"], source="sap_t4",
                             pair_skew_s=abs((_parse_time(source["sample_time"]) - _parse_time(selected["frame_time"])).total_seconds()))
        _history_room(store, reserve=2)
        if procedure is not None:
            entry["procedure"] = procedure
        store["history"].append(entry)
        _write_calibration(path, store)
        return entry


def admin_view(saves, now=None) -> dict:
    moment = _now(now)
    path = _calibration_path(saves)
    with _CALIBRATION_LOCK:
        store = _load_current(path, moment)
        pending = store["pending"]
        history = list(reversed(store["history"][-200:]))
    with _LIVE_LOCK:
        progress = None if _LIVE_LATEST is None else _LIVE_LATEST.get("calibration")
    if pending is not None and progress is not None and progress["id"] == pending["id"]:
        pending = {**pending, **progress}
    return {"pending": pending, "history": history, "live": view(now, saves=saves)}


def _chunks(values, size=500):
    values = list(values)
    return [values[index:index + size] for index in range(0, len(values), size)]


def _in(column: str, count: int) -> str:
    return column + " IN (" + ", ".join("?" * count) + ")"


def _json_value(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _db_moment(value) -> dt.datetime:
    if isinstance(value, str):
        value = dt.datetime.fromisoformat(value)
    return value.astimezone(dt.timezone.utc)


def _db_iso(value) -> str:
    return _iso(_db_moment(value))


def _summary_rows(connection, run_ids):
    for chunk in _chunks(sorted(set(run_ids))):
        statement = (
            "SELECT thermal_runs.run_id, thermal_runs.peak_c, thermal_runs.peak_range, "
            "thermal_runs.cooling, thermal_runs.revision, thermal_runs.settings AS settings_hash, "
            "thermal_settings.settings AS settings_record FROM thermal_runs "
            "LEFT JOIN thermal_settings ON thermal_settings.run_id = thermal_runs.run_id "
            "AND thermal_settings.hash = thermal_runs.settings WHERE "
            + _in("thermal_runs.run_id", len(chunk))
        )
        yield from connection.execute(statement, tuple(chunk))


def _summary_settings(row):
    record = _json_value(row["settings_record"])
    if row["settings_hash"] is None or not isinstance(record, dict):
        return None
    return {"hash": row["settings_hash"], **record}


def run_summaries(connection, run_ids) -> dict[int, dict]:

    return {
        row["run_id"]: {
            "peak_c": None if row["peak_c"] is None else float(row["peak_c"]),
            "peak_range": row["peak_range"],
            "cooling": int(row["cooling"]),
            "revision": int(row["revision"]),
            "settings": _summary_settings(row),
        }
        for row in _summary_rows(connection, run_ids)
    }


def _aggregate_reading(row) -> tuple[float | None, str | None]:
    value = None if row is None or row["value"] is None else float(row["value"])
    if row is not None and row["above"]:
        return value, "above"
    if value is None and row is not None and row["below"]:
        return None, "below"
    return value, None


def frame_window(connection, run_id: int, first: dt.datetime, last: dt.datetime):
    row = connection.execute(
        "SELECT max(max_c) AS value, "
        "max(CASE WHEN range_flag = 'above' THEN 1 ELSE 0 END) AS above, "
        "max(CASE WHEN range_flag = 'below' THEN 1 ELSE 0 END) AS below "
        "FROM thermal_stats WHERE run_id = ? AND roi = 'frame' AND NOT settling "
        "AND t >= ? AND t <= ?",
        (run_id, _iso(first), _iso(last)),
    ).fetchone()
    return _aggregate_reading(row)


def spot_window(connection, run_id: int, first: dt.datetime, last: dt.datetime):
    rows = connection.execute(
        "SELECT roi, max(CASE WHEN roi = 'centre20' THEN mean_c ELSE max_c END) AS value, "
        "max(CASE WHEN range_flag = 'above' THEN 1 ELSE 0 END) AS above, "
        "max(CASE WHEN range_flag = 'below' THEN 1 ELSE 0 END) AS below "
        "FROM thermal_stats WHERE run_id = ? AND roi IN ('interpass', 'centre20', 'frame') "
        "AND NOT settling AND t >= ? AND t < ? GROUP BY roi",
        (run_id, _iso(first), _iso(last)),
    )
    choices = {row["roi"]: row for row in rows}
    for roi in ("interpass", "centre20", "frame"):
        if roi in choices:
            return _aggregate_reading(choices[roi])
    return None, None


def cooling_runs(connection, run_ids, limit=COOLING_EVENTS_MAX) -> tuple[dict[int, list[dict]], set[int]]:

    groups: dict[tuple[int, str], dict] = {}
    truncated = set()
    for run_id in sorted(set(run_ids)):
        stamp_rows = list(connection.execute(
            "SELECT DISTINCT arc_off_at FROM thermal_cooling WHERE run_id = ? "
            "AND roi IN ('', 'interpass', 'frame') ORDER BY arc_off_at DESC LIMIT ?",
            (run_id, limit + 1),
        ))
        if len(stamp_rows) > limit:
            truncated.add(run_id)
        stamps = [row["arc_off_at"] for row in stamp_rows[:limit]]
        if not stamps:
            continue
        statement = (
            "SELECT run_id, arc_off_at, mark_s, roi, max_c, mean_c, range_flag, settling, job, line, note "
            "FROM thermal_cooling WHERE run_id = ? AND roi IN ('', 'interpass', 'frame') AND "
            + _in("arc_off_at", len(stamps))
            + " ORDER BY arc_off_at, mark_s, roi"
        )
        for row in connection.execute(statement, (run_id, *stamps)):
            stamp = _db_iso(row["arc_off_at"])
            group = groups.setdefault((row["run_id"], stamp), {
                "arc_off_at": stamp, "job": row["job"], "line": row["line"],
                "marks": {str(mark): None for mark in _MARKS}, "skipped": [], "_choices": {},
            })
            if group["job"] is None and row["job"] is not None:
                group["job"] = row["job"]
            if group["line"] is None and row["line"] is not None:
                group["line"] = row["line"]
            mark = int(row["mark_s"])
            if row["roi"] == "" or isinstance(row["note"], str) and row["note"].startswith("skipped:"):
                if mark not in group["skipped"]:
                    group["skipped"].append(mark)
                continue
            priority = 2 if row["roi"] == "interpass" else 1 if row["roi"] == "frame" else 0
            if priority > group["_choices"].get(mark, -1):
                group["_choices"][mark] = priority
                group["marks"][str(mark)] = {
                    "roi": row["roi"], "max_c": None if row["max_c"] is None else float(row["max_c"]),
                    "mean_c": None if row["mean_c"] is None else float(row["mean_c"]),
                    "range": row["range_flag"], "settling": bool(row["settling"]),
                }
    answer: dict[int, list[dict]] = {}
    for (run_id, _stamp), group in groups.items():
        group.pop("_choices", None)
        group["skipped"].sort()
        answer.setdefault(run_id, []).append(group)
    for values in answer.values():
        values.sort(key=lambda item: item["arc_off_at"])
    return answer, truncated


def range_events(connection, run_id: int, started: dt.datetime, limit=MAX_RANGES) -> list[dict]:

    rows = connection.execute(
        "SELECT t, range_case, low_c, high_c, reason FROM thermal_ranges "
        "WHERE run_id = ? ORDER BY t, range_case LIMIT ?",
        (run_id, limit),
    )
    return [{
        "t": round((_db_moment(row["t"]) - started).total_seconds(), 6),
        "case": int(row["range_case"]), "low_c": float(row["low_c"]),
        "high_c": float(row["high_c"]), "reason": row["reason"],
    } for row in rows]


def reset_live_for_tests() -> None:

    global _ACTIVE_SAVES, _CALIBRATION_ERROR_LOGGED, _LIVE_ACCEPTED_AT
    global _LIVE_LATEST, _LIVE_SEQ, _WATCHED_AT
    with _LIVE_LOCK:
        _LIVE_RING.clear()
        _LIVE_LATEST = None
        _LIVE_SEQ = 0
        _LIVE_ACCEPTED_AT = None
        _WATCHED_AT = None
    with _CALIBRATION_LOCK:
        _ACTIVE_SAVES = None
        _CALIBRATION_CACHE.clear()
        _CALIBRATION_ERROR_LOGGED = False
        _CANCELLED.clear()
