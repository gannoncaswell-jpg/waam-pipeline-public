from __future__ import annotations

import datetime as dt
import hashlib
import math
import os
from pathlib import Path
import re
import struct
import zlib

from . import cell_arc_log, cell_thermal, run_log_postgres, runs
from .backends.jbi_read import JbiJob, read_jbi
from .job_archive import safe_read

DEFAULT_CAMERA_SERIAL = "48201434"
DEFAULT_EMISSIVITY = 0.95
CASE_BOUNDS_C = {
    1: (0.0, 350.0),
    2: (200.0, 1200.0),
}
CASE_LABELS = {
    1: "0-350 C",
    2: "200-1200 C",
}
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_IR_SCALES = {"TemperatureLinear10mK": 0.01, "TemperatureLinear100mK": 0.1}
_RAW_MAX_BYTES = 512 * 1024
_TIMED_MSG_RE = re.compile(r'^MSG "TEMP (\d+) S AFTER WELD"$')
_TIMER_RE = re.compile(r"^TIMER T=([0-9]+(?:\.[0-9]+)?)$")

_FONT_5X7 = {
    " ": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00),
    "-": (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),
    ".": (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),
    ":": (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x0C, 0x00),
    "/": (0x01, 0x02, 0x04, 0x08, 0x10, 0x00, 0x00),
    "+": (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),
    "(": (0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02),
    ")": (0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08),
    "=": (0x00, 0x00, 0x1F, 0x00, 0x1F, 0x00, 0x00),
    "0": (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "2": (0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F),
    "3": (0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E),
    "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    "6": (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    "A": (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "B": (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),
    "C": (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),
    "D": (0x1C, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1C),
    "E": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),
    "F": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),
    "G": (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    "H": (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "I": (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "J": (0x07, 0x02, 0x02, 0x02, 0x02, 0x12, 0x0C),
    "K": (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),
    "L": (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),
    "M": (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),
    "N": (0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11),
    "O": (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "P": (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),
    "Q": (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),
    "R": (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),
    "S": (0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E),
    "T": (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "U": (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "V": (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "W": (0x11, 0x11, 0x11, 0x15, 0x15, 0x15, 0x0A),
    "X": (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
    "Y": (0x11, 0x11, 0x11, 0x0A, 0x04, 0x04, 0x04),
    "Z": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),
}


def _parse_jbi(source: str | Path | JbiJob) -> JbiJob:
    if isinstance(source, JbiJob):
        return source
    return read_jbi(source)


def cycle_job_lines(source: str | Path | JbiJob) -> dict:

    job = _parse_jbi(source)
    instructions = job.instructions
    t_before = None
    timer = None
    timer_s = 0.0
    t_after = None
    measure_pause = None
    pre_weld = None
    timed: dict[int, int] = {}
    arc_off_lines: list[int] = []
    holds = []

    def next_pause(start_index: int) -> int | None:
        for idx in range(start_index + 1, min(len(instructions), start_index + 5)):
            if instructions[idx] == "PAUSE":
                return idx
        return None

    for idx, line in enumerate(instructions):
        hold = re.fullmatch(r"WAIT B060=1 T=(\d+\.\d{2})", line)
        if hold is not None:
            holds.append({"line": idx, "fallback_s": float(hold[1])})
        if line.startswith("ARCOF"):
            arc_off_lines.append(idx)
            continue
        matched = _TIMED_MSG_RE.fullmatch(line)
        if matched is not None:
            timed[int(matched.group(1))] = idx
            continue
        if line in ('MSG "READ TEMP 1 THEN PRESS START"', 'MSG "READ TEMP THEN PRESS START"'):
            pause_line = next_pause(idx)
            if pause_line is not None and t_before is None:
                t_before = pause_line
        elif line == 'MSG "READ TEMP 2 THEN PRESS START"':
            pause_line = next_pause(idx)
            if pause_line is not None:
                t_after = pause_line
        elif line == 'MSG "MEASURE BEAD THEN PRESS START"':
            pause_line = next_pause(idx)
            if pause_line is not None:
                measure_pause = pause_line
        elif line == 'MSG "READ PRE WELD TEMP THEN START"':
            pause_line = next_pause(idx)
            if pause_line is not None:
                pre_weld = pause_line

    if t_before is not None:
        end_idx = t_after if t_after is not None else len(instructions)
        for idx in range(t_before + 1, end_idx):
            matched = _TIMER_RE.fullmatch(instructions[idx])
            if matched is not None:
                if timer is None:
                    timer = idx
                timer_s += float(matched.group(1))

    return {
        "job": job.name,
        "t_before": t_before,
        "timer": timer,
        "timer_s": round(timer_s, 2) if timer is not None else None,
        "t_after": t_after,
        "timed": timed,
        "measure_pause": measure_pause,
        "pre_weld": pre_weld,
        "arc_off_lines": arc_off_lines,
        "holds": holds,
    }


def frame_exclusion_reason(frame: dict) -> str | None:

    if not isinstance(frame, dict):
        return "invalid_frame"
    if frame.get("settling") is True:
        return "settling"
    range_flag = frame.get("range") or frame.get("range_flag")
    if range_flag == "below":
        return "below_range"
    if range_flag == "above":
        return "above_range"
    max_c = frame.get("max_c")
    if isinstance(max_c, bool) or not isinstance(max_c, (int, float)) or not math.isfinite(float(max_c)):
        return "missing_max_c"
    val = float(max_c)
    case = frame.get("case") if frame.get("case") is not None else frame.get("range_case")
    if type(case) is not int or case not in CASE_BOUNDS_C:
        return "missing_range_case"
    if case in CASE_BOUNDS_C:
        low, high = CASE_BOUNDS_C[case]
        if val < low:
            return f"below_case_{case}_floor"
        if val >= high:
            return f"above_case_{case}_ceiling"
    return None


def is_valid_frame(frame: dict) -> bool:

    return frame_exclusion_reason(frame) is None


def estimate_below_floor_c(
    reported_c: float,
    *,
    anchor_raw_c: float = 162.87,
    anchor_true_c: float = 109.75,
    zero_raw_c: float = 123.5,
    ambient_c: float = 24.0,
) -> float:


    val = float(reported_c)
    if val >= 200.0:
        return round(val, 2)
    if val <= zero_raw_c:
        return round(ambient_c, 2)
    if val <= anchor_raw_c:
        frac = (val - zero_raw_c) / (anchor_raw_c - zero_raw_c)
        return round(ambient_c + frac * (anchor_true_c - ambient_c), 2)
    frac = (val - anchor_raw_c) / (200.0 - anchor_raw_c)
    return round(anchor_true_c + frac * (200.0 - anchor_true_c), 2)


def _finite_band(value) -> bool:

    return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            and 0 < value <= 500)


def _moment(value) -> dt.datetime | None:
    try:
        moment = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(str(value))
        if moment.utcoffset() is None:
            return None
        return moment.astimezone(dt.timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def _frame_time_key(frame: dict) -> str:
    moment = _moment(frame.get("time") or frame.get("at"))
    return moment.isoformat(timespec="microseconds") if moment is not None else ""


def _normalize_reading(frame: dict, *, line: int | None = None, job: str | None = None,
                       source: str = "camera", value_c: float | None = None, note: str = "") -> dict:
    raw_c = float(frame["max_c"])
    final_c = round(raw_c if value_c is None else float(value_c), 2)
    case = frame.get("case") if frame.get("case") is not None else frame.get("range_case")
    if case not in (1, 2):
        case = 1 if final_c < 200.0 else 2
    emissivity = frame.get("emissivity")
    if not isinstance(emissivity, (int, float)) or isinstance(emissivity, bool):
        emissivity = DEFAULT_EMISSIVITY
    serial = str(frame.get("serial") or DEFAULT_CAMERA_SERIAL)
    reading = {
        "at": _frame_time_key(frame),
        "value": final_c,
        "unit": "C",
        "value_c": final_c,
        "source": source,
        "case": int(case),
        "range_case": int(case),
        "emissivity": round(float(emissivity), 4),
        "serial": serial,
        "line": frame.get("line") if frame.get("line") is not None else line,
        "job": frame.get("job") or job,
        "max_x": frame.get("max_x"),
        "max_y": frame.get("max_y"),
        "mean_c": round(float(frame["mean_c"]), 2) if isinstance(frame.get("mean_c"), (int, float)) else None,
        "raw_max_c": round(raw_c, 2),
        "frame_sha": frame.get("frame_sha") or frame.get("sha256"),
        "run_id": frame.get("run_id"),
        "run_key": frame.get("run_key"),
        "settings_hash": frame.get("settings_hash"),
        "ir_format": frame.get("ir_format"),
        "raw16_png": frame.get("raw16_png"),
        "note": note or str(frame.get("note") or ""),
    }

    if _finite_band(frame.get("plus_minus_c")):
        reading["plus_minus_c"] = float(frame["plus_minus_c"])
    reason = image_availability(reading)
    reading["image_status"] = "unavailable" if reason else "available"
    if reason:
        reading["image_note"] = reason
    return reading


def _calibrated_estimate(frame: dict, *, line=None, job=None) -> dict | None:
    from . import thermal_calibration
    calibration = frame.get("_range_calibration")
    case = frame.get("case", frame.get("range_case"))
    if (case != 2 or frame.get("range") not in (None, "below")
            or frame.get("settling") or frame.get("nuc") or not isinstance(calibration, dict)
            or not calibration.get("accepted_by") or not calibration.get("accepted_at")
            or frame.get("serial") != calibration.get("serial")
            or not thermal_calibration.finite(frame.get("emissivity"))
            or not 0 < frame["emissivity"] <= 1
            or thermal_calibration.emissivity_key(frame["emissivity"])
            != thermal_calibration.emissivity_key(calibration.get("emissivity"))
            or image_availability({**frame, "raw_max_c": frame.get("max_c")}) is not None):
        return None
    _width, _height, pixels = _decode_raw16_png(frame["raw16_png"])
    sample = sorted([pixel for row in pixels for pixel in row][::17])
    if (sample[int(len(sample) * .99)] - sample[int(len(sample) * .01)]) * _pixel_scale(frame) < .5:
        return None
    mapped = thermal_calibration.apply(calibration, frame.get("max_c"))
    if mapped is None:
        return None
    estimate, uncertainty = mapped
    reading = _normalize_reading(frame, line=line, job=job, source="estimate", value_c=estimate,
        note=f"Range calibration {calibration['id']}; raw {frame['max_c']:.2f} C; estimate +/-{uncertainty:.2f} C")
    reading.update(plus_minus_c=uncertainty, calibration=calibration["id"], basis="estimate",
                   _range_calibration=calibration)
    return reading


def _candidates_at_line(frames: list[dict], line: int, *, job: str | None = None,
                        after_time: str | None = None, before_time: str | None = None) -> list[dict]:
    matched = []
    first, last = _moment(after_time), _moment(before_time)
    if (after_time and first is None) or (before_time and last is None):
        return []
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        if frame.get("roi", "frame") != "frame":
            continue
        if frame.get("line") != line:
            continue
        if job and str(frame.get("job") or "").upper() != job.upper():
            continue
        ftime = _moment(frame.get("time") or frame.get("at"))
        if ftime is None or (first and ftime < first) or (last and ftime >= last):
            continue
        matched.append(frame)
    matched.sort(key=_frame_time_key)
    return matched


def pick_line_reading(
    frames: list[dict],
    line: int | None,
    *,
    job: str | None = None,
    after_time: str | None = None,
    before_time: str | None = None,
    allow_estimate: bool = True,
) -> dict | None:

    if line is None:
        return None
    candidates = _candidates_at_line(frames, line, job=job, after_time=after_time, before_time=before_time)
    for frame in candidates:
        if is_valid_frame(frame):
            return _normalize_reading(frame, line=line, job=job, source=frame.get("source") or "camera")
    if allow_estimate:
        for frame in candidates:
            reason = frame_exclusion_reason(frame)
            if reason in ("below_range", "below_case_2_floor") and isinstance(frame.get("max_c"), (int, float)):
                estimate = _calibrated_estimate(frame, line=line, job=job)
                if estimate is not None:
                    return estimate
    return None


def diagnose_line_reading(
    frames: list[dict],
    line: int | None,
    *,
    job: str | None = None,
    after_time: str | None = None,
    before_time: str | None = None,
) -> str:

    if line is None:
        return "job has no controller pause line for this reading"
    candidates = _candidates_at_line(frames, line, job=job, after_time=after_time, before_time=before_time)
    if not candidates:
        return f"no camera frames recorded at controller line {line}"
    reasons = [frame_exclusion_reason(frame) for frame in candidates]
    if all(r == "settling" for r in reasons):
        return f"all {len(candidates)} frame(s) at line {line} were during detector settling"
    if any(r in ("below_range", "below_case_2_floor") for r in reasons):
        raw_vals = [float(f["max_c"]) for f in candidates if isinstance(f.get("max_c"), (int, float))]
        raw_note = f" (raw {raw_vals[0]:.2f} °C)" if raw_vals else ""
        return f"no calibrated reading at line {line}: below case 2 floor, no accepted coverage{raw_note}"
    if any(r in ("above_range", "above_case_1_ceiling", "above_case_2_ceiling") for r in reasons):
        return f"frame(s) at line {line} saturated above the active temperature range"
    return f"no valid in-range frame at line {line}"


def pick_hold_readings(frames: list[dict], lines: dict, *, job: str | None,
                       after_time: str, before_time: str) -> tuple[dict | None, dict | None, dict]:


    holds, arc_off = lines.get("holds") or [], lines.get("arc_off_lines") or []
    unavailable = "camera hold needs one unambiguous post-weld WAIT"
    if len(holds) != 1 or not arc_off or holds[0]["line"] <= max(arc_off):
        return None, None, {"t_before": unavailable, "t_after": unavailable}
    line = holds[0]["line"]
    first, last = _moment(after_time), _moment(before_time)
    if first is None or last is None or first >= last:
        return None, None, {"t_before": "invalid camera hold time window", "t_after": "invalid camera hold time window"}
    observed = sorted((row for row in frames
                       if row.get("roi", "frame") == "frame"
                       and str(row.get("job") or "").upper() == str(job or "").upper()
                       and (at := _moment(row.get("time") or row.get("at"))) is not None
                       and first <= at < last), key=_frame_time_key)
    indices = [i for i, row in enumerate(observed) if type(row.get("line")) is int and row["line"] == line]
    if not indices:
        reason = f"no camera hold frames recorded at controller line {line}"
        return None, None, {"t_before": reason, "t_after": reason}
    start, finish = indices[0], indices[-1]


    ambiguous = (any(row.get("line") != line for row in observed[start:finish + 1])
                 or any(type(row.get("line")) is int and row["line"] > line for row in observed[:start])
                 or any(type(row.get("line")) is not int or row["line"] <= line
                        for row in observed[finish + 1:]))
    if ambiguous:
        reason = "camera hold has repeated, reversed or unknown controller-line observations"
        return None, None, {"t_before": reason, "t_after": reason}
    entered = _moment(_frame_time_key(observed[start]))
    final_wait = _moment(_frame_time_key(observed[finish]))
    exited = _moment(_frame_time_key(observed[finish + 1])) if finish + 1 < len(observed) else None
    diagnostics = {}

    def edge(rows, *, opening):
        for row in rows:
            captured = _moment(_frame_time_key(row))
            distance = (captured - entered if opening else exited - captured).total_seconds()
            if distance > 2.0:
                break
            if (row.get("case", row.get("range_case")) != 1 or row.get("nuc") is True
                    or not is_valid_frame(row)):
                continue
            reading = _normalize_reading(row, line=line, job=job)
            if reading["image_status"] != "available":
                continue


            _width, _height, pixels = _decode_raw16_png(reading["raw16_png"])
            sample = sorted([pixel for pixel_row in pixels for pixel in pixel_row][::17])
            end = len(sample) - 1
            if (sample[int(end * .99)] - sample[int(end * .01)]) * _pixel_scale(reading) < .5:
                continue
            boundary = "first" if opening else "last"
            exit_note = exited.isoformat() if exited else "not observed"
            reading["note"] = (f"{boundary.capitalize()} recorded frame at camera hold (whole-frame maximum, WAIT {line}); "
                               f"observed WAIT {entered.isoformat()} / exit {exit_note}; "
                               "not proof of automatic release.")
            return reading
        return None

    waiting = observed[start:finish + 1]
    before = edge(waiting, opening=True)
    after = None
    if exited is not None and 0 < (exited - final_wait).total_seconds() <= 2.0:
        after = edge(reversed(waiting), opening=False)
        if before and after and _moment(after["at"]) <= _moment(before["at"]):
            after = None
    if before is None:
        diagnostics["t_before"] = "no SHA-verified non-flat valid case-1 frame within 2 s of the first observed camera WAIT"
    if after is None:
        diagnostics["t_after"] = ("no distinct SHA-verified non-flat valid case-1 frame within 2 s before an observed "
                                  "forward camera-WAIT exit; no timeout-derived reading inferred")
    return before, after, diagnostics


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def make_raw16_png(reading: dict, *, width: int = 320, height: int = 240) -> bytes:

    existing = reading.get("raw16_png")
    if not isinstance(existing, (bytes, bytearray)):
        raise ValueError("Image unavailable: the original raw frame was not uploaded")
    body = bytes(existing)
    digest = reading.get("frame_sha")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("Image unavailable: the raw frame identity is missing")
    if hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("Image unavailable: the raw frame hash differs")
    actual_width, actual_height, _pixels = _decode_raw16_png(body)
    if (actual_width, actual_height) != (width, height):
        raise ValueError("Image unavailable: the raw frame dimensions differ")
    return body


def _decode_raw16_png(raw16_png: bytes) -> tuple[int, int, list[list[int]]]:

    if (not isinstance(raw16_png, (bytes, bytearray)) or len(raw16_png) > _RAW_MAX_BYTES
            or not bytes(raw16_png).startswith(_PNG_SIGNATURE)):
        raise ValueError("invalid raw16 PNG")
    pos = 8
    header = None
    idat = bytearray()
    ended = False
    data = bytes(raw16_png)
    while pos + 12 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        if length > _RAW_MAX_BYTES or pos + 12 + length > len(data):
            raise ValueError("truncated raw16 PNG")
        ctype = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
        if zlib.crc32(ctype + chunk) & 0xffffffff != crc:
            raise ValueError("raw16 PNG checksum differs")
        pos += 12 + length
        if ctype == b"IHDR":
            if header is not None or len(chunk) != 13:
                raise ValueError("invalid raw16 PNG header")
            header = struct.unpack(">IIBBBBB", chunk)
            if header != (320, 240, 16, 0, 0, 0, 0):
                raise ValueError("unsupported raw16 PNG format")
        elif ctype == b"IDAT":
            if header is None:
                raise ValueError("raw16 PNG has no header")
            idat.extend(chunk)
        elif ctype == b"IEND":
            if chunk:
                raise ValueError("invalid raw16 PNG end")
            ended = True
            break
    if header is None or not ended or pos != len(data):
        raise ValueError("incomplete raw16 PNG")
    width, height = header[:2]
    stride = width * 2
    expected = height * (stride + 1)
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(bytes(idat), expected + 1)
        if len(raw) != expected or decoder.unconsumed_tail or not decoder.eof or decoder.unused_data:
            raise ValueError("invalid raw16 PNG pixel count")
    except zlib.error as exc:
        raise ValueError("invalid raw16 PNG compression") from exc
    pixels: list[list[int]] = []
    previous = bytearray(stride)
    for y in range(height):
        offset = y * (stride + 1)
        filter_kind = raw[offset]
        row = bytearray(raw[offset + 1:offset + 1 + stride])
        if filter_kind not in (0, 1, 2, 3, 4):
            raise ValueError("unsupported raw16 PNG filter")
        for i in range(stride):
            left = row[i - 2] if i >= 2 else 0
            up = previous[i]
            upper_left = previous[i - 2] if i >= 2 else 0
            if filter_kind == 1:
                predictor = left
            elif filter_kind == 2:
                predictor = up
            elif filter_kind == 3:
                predictor = (left + up) // 2
            elif filter_kind == 4:
                estimate = left + up - upper_left
                distances = (abs(estimate - left), abs(estimate - up), abs(estimate - upper_left))
                predictor = (left, up, upper_left)[distances.index(min(distances))]
            else:
                predictor = 0
            row[i] = (row[i] + predictor) & 0xff
        pixels.append(list(struct.unpack(f">{width}H", row)))
        previous = row
    return width, height, pixels


def _pixel_scale(reading: dict) -> float:
    try:
        return _IR_SCALES[reading.get("ir_format")]
    except (KeyError, TypeError) as exc:
        raise ValueError("Image unavailable: the recorded raw pixel units are unknown") from exc


def image_availability(reading: dict) -> str | None:

    try:
        body = make_raw16_png(reading)
        scale = _pixel_scale(reading)
        if not re.fullmatch(r"[0-9a-f]{16}", str(reading.get("settings_hash") or "")):
            raise ValueError("Image unavailable: the recorded settings identity is missing")
        _width, _height, pixels = _decode_raw16_png(body)
        actual_max = max(max(row) for row in pixels) * scale - 273.15
        recorded_max = reading.get("raw_max_c", reading.get("value_c"))
        if (isinstance(recorded_max, bool) or not isinstance(recorded_max, (int, float))
                or not math.isfinite(recorded_max) or abs(actual_max - recorded_max) > scale + 0.011):
            raise ValueError("Image unavailable: the raw frame maximum differs from the reading")
    except ValueError as exc:
        return str(exc) if str(exc).startswith("Image unavailable:") else f"Image unavailable: {exc}"
    return None


def _iron_rgb(fraction: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, float(fraction)))
    stops = (
        (0.00, (12, 8, 38)),
        (0.25, (92, 18, 110)),
        (0.50, (188, 52, 42)),
        (0.75, (242, 148, 22)),
        (1.00, (255, 250, 210)),
    )
    for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
        if t <= t1:
            u = 0.0 if t1 <= t0 else (t - t0) / (t1 - t0)
            return (
                int(round(c0[0] + u * (c1[0] - c0[0]))),
                int(round(c0[1] + u * (c1[1] - c0[1]))),
                int(round(c0[2] + u * (c1[2] - c0[2]))),
            )
    return stops[-1][1]


def _draw_text(canvas: list[bytearray], width: int, height: int, x: int, y: int,
               text: str, color: tuple[int, int, int] = (255, 255, 255)) -> None:
    cx = x
    for ch in text.upper():
        glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
        for gy, bits in enumerate(glyph):
            py = y + gy
            if not 0 <= py < height:
                continue
            row = canvas[py]
            for gx in range(5):
                if bits & (1 << (4 - gx)):
                    px = cx + gx
                    if 0 <= px < width:
                        idx = 1 + px * 3
                        row[idx:idx + 3] = bytes(color)
        cx += 6


def render_annotated_png(
    raw16_png: bytes,
    reading: dict,
    *,
    cycle: int,
    layer: int,
    which: str,
) -> bytes:

    if raw16_png != make_raw16_png(reading):
        raise ValueError("raw frame differs from the reading")
    reason = image_availability(reading)
    if reason:
        raise ValueError(reason)
    width, height, pixels = _decode_raw16_png(raw16_png)
    scale = _pixel_scale(reading)

    source = reading.get("source") or "camera"
    is_estimate = source == "estimate"
    temp_grid: list[list[float]] = []
    min_c = math.inf
    max_c = -math.inf
    best_xy = (width // 2, height // 2)
    for y, row in enumerate(pixels):
        t_row: list[float] = []
        for x, ck in enumerate(row):
            c_val = ck * scale - 273.15
            if is_estimate and reading.get("_range_calibration"):
                from .thermal_calibration import apply
                mapped = apply(reading["_range_calibration"], c_val)
                c_val = mapped[0] if mapped else math.nan
            t_row.append(c_val)
            if c_val < min_c:
                min_c = c_val
            if c_val > max_c:
                max_c = c_val
                best_xy = (x, y)
        temp_grid.append(t_row)

    hx = reading.get("max_x") if isinstance(reading.get("max_x"), int) else best_xy[0]
    hy = reading.get("max_y") if isinstance(reading.get("max_y"), int) else best_xy[1]
    hx = max(0, min(width - 1, int(hx)))
    hy = max(0, min(height - 1, int(hy)))

    banner_top = 14
    banner_bottom = 14
    out_h = height + banner_top + banner_bottom
    canvas = [bytearray(1 + width * 3) for _ in range(out_h)]
    for y in range(out_h):
        row = canvas[y]
        for x in range(width):
            row[1 + x * 3:1 + x * 3 + 3] = b"\x10\x12\x18"

    span = max(1.0, max_c - min_c)
    for y in range(height):
        row = canvas[banner_top + y]
        t_row = temp_grid[y]
        for x in range(width):
            r, g, b = (_iron_rgb((t_row[x] - min_c) / span)
                       if math.isfinite(t_row[x]) else (40, 40, 40))
            idx = 1 + x * 3
            row[idx] = r
            row[idx + 1] = g
            row[idx + 2] = b


    cross_color = (80, 220, 255) if is_estimate else (255, 255, 255)
    for dx in range(-6, 7):
        if abs(dx) >= 2 and 0 <= hx + dx < width:
            idx = 1 + (hx + dx) * 3
            canvas[banner_top + hy][idx:idx + 3] = bytes(cross_color)
    for dy in range(-6, 7):
        if abs(dy) >= 2 and 0 <= hy + dy < height:
            idx = 1 + hx * 3
            canvas[banner_top + hy + dy][idx:idx + 3] = bytes(cross_color)

    case = reading.get("case") or reading.get("range_case") or 2
    range_label = CASE_LABELS.get(int(case), f"CASE {case}")
    eps = float(reading.get("emissivity") or DEFAULT_EMISSIVITY)
    val_c = float(reading["value_c"])
    val_f = val_c * 9.0 / 5.0 + 32.0
    line_no = reading.get("line")
    line_part = f" L{line_no}" if line_no is not None else ""
    src_badge = "ESTIMATE" if is_estimate else "CAMERA"
    top_text = f"C{cycle:02d} L{layer} {which.upper()} {val_c:.1f}C ({val_f:.1f}F) {src_badge}"
    at_short = str(reading.get("at") or "")[:19].replace("T", " ")
    bot_text = f"RNG {range_label} EPS {eps:.2f}{line_part} {at_short}"

    _draw_text(canvas, width, out_h, 4, 3, top_text, (255, 240, 150) if is_estimate else (255, 255, 255))
    _draw_text(canvas, width, out_h, 4, banner_top + height + 3, bot_text, (200, 210, 225))

    comment = (
        f"cycle={cycle} layer={layer} mark={which} value_c={val_c:.2f} unit=C "
        f"source={source} range={range_label} case={case} emissivity={eps:.2f} "
        f"serial={reading.get('serial') or DEFAULT_CAMERA_SERIAL} "
        f"line={line_no} at={reading.get('at') or ''} hotspot=({hx},{hy}) "
        f"frame_sha={reading.get('frame_sha')} settings_hash={reading.get('settings_hash')} "
        f"ir_format={reading.get('ir_format')} kelvin_per_count={scale} "
        f"image_min_c={min_c:.2f} image_max_c={max_c:.2f}"
    )
    ihdr = struct.pack(">IIBBBBB", width, out_h, 8, 2, 0, 0, 0)
    text_chunk = b"Comment\x00" + comment.encode("latin-1", "replace")
    compressed = zlib.compress(b"".join(bytes(r) for r in canvas), level=6)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"tEXt", text_chunk)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def render_reading_images(
    reading: dict,
    *,
    cycle: int,
    layer: int,
    which: str,
) -> tuple[bytes, bytes]:

    raw16 = make_raw16_png(reading)
    annotated = render_annotated_png(raw16, reading, cycle=cycle, layer=layer, which=which)
    return raw16, annotated


def _matching_attachment(saves: Path, workspace: str, record: dict, detail: str, body: bytes) -> str | None:
    digest = hashlib.sha256(body).hexdigest()
    folder = runs._folder(saves, workspace, record["run"])
    suffix = f"_ATTACH_{detail}.png"
    for item in record.get("files", []):
        name = item.get("name") or ""
        if not name.endswith(suffix) or item.get("sha256") != digest:
            continue
        try:
            saved = safe_read(folder / name, runs.MAX_FILE_BYTES)
        except (OSError, ValueError):
            continue
        if hashlib.sha256(saved).hexdigest() == digest:
            return name
    return None


def prepare_reading_images(reading: dict, *, cycle: int, layer: int, which: str) -> tuple:

    reason = image_availability(reading)
    if reason:
        return reason, None, None
    safe_which = re.sub(r"[^A-Za-z0-9-]+", "", which)
    raw16_bytes, annotated_bytes = render_reading_images(reading, cycle=cycle, layer=layer, which=safe_which)
    return None, raw16_bytes, annotated_bytes


def cycle_image_targets(extracted: dict) -> list[tuple[dict, str]]:

    targets = []
    if extracted["t_before"] is not None:
        targets.append((extracted["t_before"], "Tbefore"))
    if extracted["t_after"] is not None:
        targets.append((extracted["t_after"], "Tafter"))
    for sec, item in extracted["timed"].items():
        targets.append((item, f"pause-T{sec}s" if sec in extracted["cooling"] else f"T{sec}s"))
    for sec, item in extracted["cooling"].items():
        targets.append((item, f"T{sec}s"))
    for key in ("entry", "exit"):
        reading = (extracted.get("hold") or {}).get(key)
        if reading is not None:
            targets.append((reading, f"hold-{key}"))
    return targets


def prepare_cycle_images(extracted: dict, cycle_record: dict) -> list[tuple]:

    cycle_num, last_layer = _cycle_numbers(cycle_record)
    return [prepare_reading_images(reading, cycle=cycle_num, layer=last_layer, which=which)
            for reading, which in cycle_image_targets(extracted)]


def attach_cycle_images(saves: Path, workspace: str, extracted: dict, cycle_record: dict, *, run: str,
                        prepared: list | None = None, now=None) -> None:

    cycle_num, last_layer = _cycle_numbers(cycle_record)
    for index, (reading, which) in enumerate(cycle_image_targets(extracted)):
        attach_reading_images(saves, workspace, reading, cycle=cycle_num, layer=last_layer, which=which, run=run,
                              now=now, prepared=None if prepared is None else prepared[index])


def _cycle_numbers(cycle_record: dict) -> tuple[int, int]:
    cycle_num = int(cycle_record["cycle"])
    layers = cycle_record.get("layers") or [cycle_num - 1, cycle_num - 1]
    return cycle_num, int(layers[-1])


def attach_reading_images(
    saves: Path,
    workspace: str,
    reading: dict,
    *,
    cycle: int,
    layer: int,
    which: str,
    run: str | None = None,
    now=None,
    prepared: tuple | None = None,
) -> tuple[str | None, str | None]:


    selected = runs.load(saves, workspace, run) if run else runs.active(saves, workspace)
    if selected is None:
        return None, None
    if selected.get("status") != "open" or runs._sealed(saves, workspace, selected):
        raise ValueError(runs.FINISHED)
    if prepared is None:
        prepared = prepare_reading_images(reading, cycle=cycle, layer=layer, which=which)
    reason, raw16_bytes, annotated_bytes = prepared
    reading["image_status"] = "unavailable" if reason else "available"
    if reason:
        prior = str(reading.get("image_note") or "").strip()
        reading["image_note"] = ((prior + " " + reason) if prior and reason not in prior else prior or reason)[:200]
        reading.pop("image", None)
        reading.pop("raw_image", None)
        return None, None
    reading.pop("image_note", None)
    source_tag = "estimate" if reading.get("source") == "estimate" else "camera"
    safe_which = re.sub(r"[^A-Za-z0-9-]+", "", which)
    raw_detail = f"C{cycle:02d}-L{layer}-{safe_which}-{source_tag}-raw16"
    ann_detail = f"C{cycle:02d}-L{layer}-{safe_which}-{source_tag}-thermal"
    raw_name = _matching_attachment(saves, workspace, selected, raw_detail, raw16_bytes)
    if raw_name is None:
        raw_name = runs.add_file(
            saves, workspace, kind="ATTACH", body=raw16_bytes,
            detail=raw_detail, ext="png", source="workbench", run=selected["run"], now=now,
        )
    selected = runs.load(saves, workspace, selected["run"])
    ann_name = _matching_attachment(saves, workspace, selected, ann_detail, annotated_bytes)
    if ann_name is None:
        ann_name = runs.add_file(
            saves, workspace, kind="ATTACH", body=annotated_bytes,
            detail=ann_detail, ext="png", source="workbench", run=selected["run"], now=now,
        )
    if raw_name:
        reading["raw_image"] = raw_name
    if ann_name:
        reading["image"] = ann_name
    return raw_name, ann_name


def _cycle_window(run_record: dict, cycle_record: dict | None = None) -> tuple[dt.datetime, dt.datetime]:
    first = _moment(run_record.get("started_at"))
    if first is None:
        raise ValueError("run has no valid timezone-aware start time")
    last = _moment(run_record.get("finished_at")) or dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    if cycle_record:
        exported = _moment(cycle_record.get("exported_at"))
        if exported:
            first = max(first, exported)
        for other in run_record.get("cycles", []):
            if other.get("cycle", 0) <= cycle_record.get("cycle", 0):
                continue
            following = _moment(other.get("exported_at"))
            if following is not None and following > first:
                last = min(last, following)
    return first, last


def load_run_thermal_data(
    saves: Path,
    workspace: str,
    run_record: dict,
    *,
    job_name: str | None = None,
    cycle_record: dict | None = None,
    run_key: str | None = None,
    read_only: bool = False,
    rois: tuple[str, ...] = ("frame",),
) -> tuple[list[dict], list[dict]]:


    runs._workspace(workspace)
    runs._run_id(run_record["run"])
    if run_record.get("workspace", workspace) != workspace:
        raise ValueError("run belongs to another workspace")
    if run_key is not None and re.fullmatch(r"[0-9a-f]{32}", run_key) is None:
        raise ValueError("invalid cell run key")
    if not rois or any(not isinstance(roi, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", roi) for roi in rois):
        raise ValueError("invalid thermal ROI list")
    if run_log_postgres.DSN_ENV not in os.environ:
        if not (Path(saves).absolute() / "_cell" / ".cell-arc.sqlite3").exists():
            return [], []
    first, last = _cycle_window(run_record, cycle_record)
    first_text, last_text = cell_thermal._iso(first), cell_thermal._iso(last)
    frames: list[dict] = []
    cooling: list[dict] = []
    with cell_arc_log._LOCK, cell_arc_log._database(saves, read_only=read_only) as connection:
        statement = "SELECT id, run_key, job, main_job, started_at FROM runs WHERE runlog_run_id = ?"
        parameters = [run_record["run"]]
        if run_key:
            statement += " AND run_key = ?"
            parameters.append(run_key)
        for cell_run in connection.execute(statement, parameters).fetchall():
            run_id = int(cell_run["id"])
            settings_map = {
                row["hash"]: cell_thermal._json_value(row["settings"])
                for row in connection.execute(
                    "SELECT hash, settings FROM thermal_settings WHERE run_id = ?", (run_id,),
                )
            }
            evidence = {}
            for row in connection.execute(
                "SELECT e.captured_at, e.frame_sha, e.kind, e.settings, e.job, e.line, f.content "
                "FROM thermal_frames AS e JOIN files AS f ON f.sha256 = e.frame_sha "
                "WHERE e.run_id = ? AND e.captured_at >= ? AND e.captured_at < ? "
                "ORDER BY e.captured_at, e.kind", (run_id, first_text, last_text),
            ):
                key = (cell_thermal._db_iso(row["captured_at"]), row["settings"])

                evidence[key] = dict(row)
            sample_lines = [dict(row) for row in connection.execute(
                "SELECT at, job, line FROM samples WHERE run_id = ? AND at >= ? AND at < ? "
                "ORDER BY at, seq", (run_id, first_text, last_text),
            )]
            sample_index = 0
            latest = None

            for row in connection.execute(
                "SELECT t, roi, settings, range_case, settling, max_c, mean_c, max_x, max_y, "
                "range_flag, job, line FROM thermal_stats "
                "WHERE run_id = ? AND roi IN (" + ",".join("?" for _ in rois) + ") AND t >= ? AND t < ? "
                "ORDER BY t, roi",
                (run_id, *rois, first_text, last_text),
            ):
                ftime = cell_thermal._db_iso(row["t"])
                moment = _moment(ftime)
                while sample_index < len(sample_lines) and cell_thermal._db_moment(sample_lines[sample_index]["at"]) <= moment:
                    latest = sample_lines[sample_index]
                    sample_index += 1
                raw = evidence.get((ftime, row["settings"])) or {}
                job, line = row["job"] or raw.get("job"), row["line"]
                if line is None:
                    line = raw.get("line")

                if (line is None and latest is not None
                        and (moment - cell_thermal._db_moment(latest["at"])).total_seconds() <= 2.0
                        and (not job or str(job).upper() == str(latest["job"]).upper())):
                    job, line = job or latest["job"], latest["line"]
                if job_name and str(job or "").upper() != job_name.upper():
                    continue
                settings = settings_map.get(row["settings"]) or {}
                frames.append({
                    "run_id": run_id, "run_key": cell_run["run_key"], "runlog_run_id": run_record["run"],
                    "run_started_at": cell_thermal._db_iso(cell_run["started_at"]),
                    "time": ftime, "roi": row["roi"], "case": row["range_case"],
                    "range_case": row["range_case"], "settling": bool(row["settling"]),
                    "max_c": row["max_c"], "mean_c": row["mean_c"], "max_x": row["max_x"], "max_y": row["max_y"],
                    "range": row["range_flag"], "range_flag": row["range_flag"],
                    "emissivity": settings.get("emissivity"), "serial": settings.get("serial"),
                    "ir_format": settings.get("ir_format"),
                    "settings_hash": row["settings"], "job": job, "line": line,
                    "frame_sha": raw.get("frame_sha"),
                    "raw16_png": bytes(raw["content"]) if raw.get("content") is not None else None,
                })
            for row in connection.execute(
                "SELECT arc_off_at, captured_at, mark_s, roi, max_c, mean_c, max_x, max_y, "
                "range_flag, job, line, settings, range_case, settling, frame_sha, note "
                "FROM thermal_cooling WHERE run_id = ? AND roi = 'frame' "
                "AND arc_off_at >= ? AND arc_off_at < ? ORDER BY arc_off_at, mark_s",
                (run_id, first_text, last_text),
            ):
                if job_name and str(row["job"] or "").upper() != job_name.upper():
                    continue
                settings = settings_map.get(row["settings"]) or {}
                captured_at = cell_thermal._db_iso(row["captured_at"]) if row["captured_at"] else None
                if captured_at and not first <= _moment(captured_at) < last:
                    continue
                raw = evidence.get((captured_at, row["settings"])) or {}
                if raw.get("frame_sha") != row["frame_sha"]:
                    raw = {}
                cooling.append({
                    "run_id": run_id, "run_key": cell_run["run_key"], "runlog_run_id": run_record["run"],
                    "run_started_at": cell_thermal._db_iso(cell_run["started_at"]),
                    "arc_off_at": cell_thermal._db_iso(row["arc_off_at"]), "time": captured_at,
                    "mark_s": int(row["mark_s"]), "roi": row["roi"],
                    "max_c": row["max_c"], "mean_c": row["mean_c"], "max_x": row["max_x"], "max_y": row["max_y"],
                    "range": row["range_flag"], "range_flag": row["range_flag"], "job": row["job"], "line": row["line"],
                    "case": row["range_case"], "range_case": row["range_case"], "settling": bool(row["settling"]),
                    "frame_sha": row["frame_sha"],
                    "raw16_png": bytes(raw["content"]) if raw.get("content") is not None else None,
                    "emissivity": settings.get("emissivity"), "serial": settings.get("serial"),
                    "settings_hash": row["settings"],
                    "ir_format": settings.get("ir_format"), "note": row["note"] or "",
                })
    frames.sort(key=_frame_time_key)
    cooling.sort(key=lambda row: (row["arc_off_at"], row["mark_s"]))
    return frames, cooling


def compact_readings(readings: dict) -> dict:

    fields = ("value_c", "source", "at", "arc_off_at", "mark_s", "elapsed_s", "line", "job",
              "run_key", "run_id", "frame_sha", "settings_hash", "ir_format", "case", "range_case",
              "serial", "emissivity", "plus_minus_c", "calibration", "raw_max_c", "note",
              "image", "raw_image", "image_status", "image_note")
    return {str(mark): {key: reading[key] for key in fields if reading.get(key) is not None}
            for mark, reading in readings.items()}


HOLD_ROI = "interpass"


HOLD_ENDED = ("no_timeout", "timeout", "unknown")
HOLD_LABELS = {
    "entry": "Hold entry: first valid camera reading after the controller reached WAIT B060",
    "exit": "Hold exit: last valid camera reading before the controller left WAIT B060",
}
_HOLD_FIELDS = ("job", "wait_line", "fallback_s", "run_key", "roi", "roi_note", "entered_at", "entered_after",
                "last_at_line", "exited_at", "entered_t_s", "exited_t_s", "duration_s", "exit_observed", "ended_by",
                "b078", "b078_source", "valid_frames", "visits")


def hold_timeout_flag(saves: Path, workspace: str, run_record: dict, cycle_record: dict) -> tuple[int | None, str | None]:


    del saves, workspace, run_record
    result = cycle_record.get("stage2_hold")
    if not isinstance(result, dict):
        return None, "this cycle's import recorded no hold result (B078)"
    flag = result.get("timeout_flag")
    valid = (result.get("schema") == "stage2-hold-result/1" and result.get("source") == "hses"
             and type(flag) is int and flag in (0, 1)
             and result.get("state") == ("timed_out" if flag == 1 else "no_timeout"))
    if not valid:
        return None, "the saved import does not confirm the camera hold timeout flag (B078)"
    sha = result.get("snapshot_sha256")
    return flag, "the touch read's hold result" + (f" (snapshot {sha[:12]})" if isinstance(sha, str) else "")


def _hold_visits(connection, run_id: str, job: str, line: int, first_text: str, last_text: str) -> list[dict]:


    rows = connection.execute(
        "SELECT r.id AS cell_id, r.run_key, s.seq, s.t_s, s.at, s.line FROM samples AS s "
        "JOIN runs AS r ON r.id = s.run_id "
        "WHERE r.runlog_run_id = ? AND upper(s.job) = ? AND s.at >= ? AND s.at < ? "
        "ORDER BY r.started_at, r.id, s.seq", (run_id, job.upper(), first_text, last_text)).fetchall()
    visits, current, previous = [], None, None
    for row in rows:
        at_line = row["line"] == line
        contiguous = (previous is not None and previous["cell_id"] == row["cell_id"]
                      and row["seq"] == previous["seq"] + 1 and previous["line"] == line)
        if at_line and not contiguous:
            current = {"cell_id": row["cell_id"], "run_key": row["run_key"], "first_seq": row["seq"],
                       "last_seq": row["seq"], "entered_at": cell_thermal._db_iso(row["at"]),
                       "last_at_line": cell_thermal._db_iso(row["at"]), "entered_t_s": float(row["t_s"])}
            visits.append(current)
        elif at_line:
            current.update(last_seq=row["seq"], last_at_line=cell_thermal._db_iso(row["at"]))
        previous = row
    for visit in visits:
        before = connection.execute("SELECT at FROM samples WHERE run_id = ? AND seq < ? ORDER BY seq DESC LIMIT 1",
                                    (visit["cell_id"], visit["first_seq"])).fetchone()
        after = connection.execute("SELECT at, t_s FROM samples WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT 1",
                                   (visit["cell_id"], visit["last_seq"])).fetchone()
        visit["entered_after"] = cell_thermal._db_iso(before["at"]) if before else None
        visit["exited_at"] = cell_thermal._db_iso(after["at"]) if after else None
        visit["exited_t_s"] = float(after["t_s"]) if after else None
    return visits


def extract_hold_readings(saves: Path, workspace: str, run_record: dict, cycle_record: dict, lines: dict, *,
                          job_name: str | None, frames: list[dict] | None = None, read_only: bool = False) -> tuple:


    diagnostics: dict[str, str] = {}
    holds = lines.get("holds") or []
    if not holds or not job_name:
        return None, diagnostics
    wait = holds[0]
    if run_log_postgres.DSN_ENV not in os.environ and not (
            Path(saves).absolute() / "_cell" / ".cell-arc.sqlite3").exists():
        diagnostics["hold"] = "no cell recording store, so the hold cannot be located"
        return None, diagnostics
    first, last = _cycle_window(run_record, cycle_record)
    with cell_arc_log._LOCK, cell_arc_log._database(saves, read_only=read_only) as connection:
        visits = _hold_visits(connection, run_record["run"], job_name, wait["line"],
                              cell_thermal._iso(first), cell_thermal._iso(last))
    if not visits:
        diagnostics["hold"] = (f"no linked recording shows job {job_name} at its WAIT B060 line "
                               f"{wait['line']}")
        return None, diagnostics
    visit = visits[-1]
    if len(visits) > 1:
        diagnostics["hold_visits"] = (f"job {job_name} reached its WAIT B060 line {len(visits)} times; "
                                      "the latest stay is used")
    if frames is None:
        frames, _cooling = load_run_thermal_data(saves, workspace, run_record, cycle_record=cycle_record,
                                                 run_key=visit["run_key"], read_only=read_only,
                                                 rois=(HOLD_ROI, "frame"))
    low, high = _moment(visit["entered_at"]), _moment(visit["last_at_line"])
    inside = [frame for frame in frames if isinstance(frame, dict) and frame.get("run_key") == visit["run_key"]
              and (moment := _moment(frame.get("time") or frame.get("at"))) is not None and low <= moment <= high]
    roi = HOLD_ROI if any(frame.get("roi") == HOLD_ROI for frame in inside) else "frame"
    chosen = sorted((frame for frame in inside if frame.get("roi", "frame") == roi), key=_frame_time_key)
    valid = [frame for frame in chosen if is_valid_frame(frame)]
    where = f"WAIT B060 line {wait['line']}"
    region = "interpass ROI" if roi == HOLD_ROI else "whole frame"
    flag, flag_source = hold_timeout_flag(saves, workspace, run_record, cycle_record)
    entered, exited = _moment(visit["entered_at"]), _moment(visit["exited_at"])
    hold = {
        "job": job_name, "wait_line": wait["line"], "fallback_s": wait["fallback_s"], "run_key": visit["run_key"],
        "roi": roi,
        "roi_note": None if roi == HOLD_ROI else (
            "Frame maximum: this recording has no interpass ROI rows, while the hold release judged the "
            "interpass ROI."),
        "entered_at": visit["entered_at"], "entered_after": visit["entered_after"],
        "last_at_line": visit["last_at_line"], "exited_at": visit["exited_at"],

        "entered_t_s": visit["entered_t_s"], "exited_t_s": visit["exited_t_s"],
        "duration_s": round(((exited or high) - entered).total_seconds(), 3),
        "exit_observed": exited is not None,
        "ended_by": {0: "no_timeout", 1: "timeout"}.get(flag, "unknown"), "b078": flag,
        "b078_source": flag_source if flag is not None else None,
        "valid_frames": len(valid), "visits": len(visits),
        "entry": None, "exit": None,
    }
    if flag is None:
        diagnostics["hold_ended_by"] = f"timeout unknown: {flag_source}"
    for key, frame in (("entry", valid[0] if valid else None), ("exit", valid[-1] if valid else None)):
        if frame is None:
            continue
        reading = _normalize_reading(frame, line=wait["line"], job=job_name, source="camera",
                                     note=f"FLIR A325sc {region} max, {key} of the {where} hold")
        reading.update(roi=roi, hold=key)
        hold[key] = reading
    if not valid:
        diagnostics["hold_readings"] = (
            f"no valid {region} camera reading while job {job_name} was at its {where}"
            if chosen else f"no camera frames recorded while job {job_name} was at its {where}")
    return hold, diagnostics


def _stage2_cycle(run_record: dict, cycle_record: dict) -> bool:
    from . import run_log_figures
    return run_log_figures._stage2_cycle(run_record, cycle_record)


def compact_hold(hold: dict | None) -> dict | None:

    if not hold:
        return None
    result = {key: hold.get(key) for key in _HOLD_FIELDS}
    readings = compact_readings({key: hold[key] for key in ("entry", "exit") if hold.get(key)})
    for key in ("entry", "exit"):
        result[key] = readings.get(key)
        if result[key] is not None:
            result[key]["roi"] = hold.get("roi")
    return result


def extract_cycle_camera_readings(
    saves: Path,
    workspace: str,
    run_record: dict,
    cycle_record: dict,
    *,
    jbi_text: str | None = None,
    frames: list[dict] | None = None,
    cooling: list[dict] | None = None,
    attach_images: bool = True,
    allow_estimate: bool = True,
    read_only: bool = False,
    now=None,
) -> dict:

    if read_only and attach_images:
        raise ValueError("read-only extraction cannot attach images")
    _cycle_numbers(cycle_record)
    job_name = cycle_record.get("job")

    if jbi_text is None and cycle_record.get("file"):
        folder = runs._folder(saves, workspace, run_record["run"])
        jbi_path = folder / cycle_record["file"]
        if jbi_path.exists():
            jbi_text = safe_read(jbi_path, runs.MAX_FILE_BYTES).decode("ascii", "replace")

    lines = cycle_job_lines(jbi_text) if jbi_text else {
        "job": job_name, "t_before": None, "timer": None, "timer_s": None,
        "t_after": None, "timed": {}, "measure_pause": None, "pre_weld": None, "arc_off_lines": [], "holds": [],
    }
    if not job_name and lines.get("job"):
        job_name = lines["job"]

    from_catalog = frames is None or cooling is None
    if from_catalog:
        db_frames, db_cooling = load_run_thermal_data(saves, workspace, run_record, job_name=job_name,
                                                        cycle_record=cycle_record, run_key=cycle_record.get("run_key"),
                                                        read_only=read_only)
        if frames is None:
            frames = db_frames
        if cooling is None:
            cooling = db_cooling

    first, last = _cycle_window(run_record, cycle_record)
    after_export, before_next = cell_thermal._iso(first), cell_thermal._iso(last)
    frames = [row for row in frames if row.get("runlog_run_id", run_record["run"]) == run_record["run"]]
    cooling = [row for row in cooling if row.get("runlog_run_id", run_record["run"]) == run_record["run"]]
    if allow_estimate:
        from .thermal_calibration_store import current, for_recording
        calibrations = {}
        for row in [*frames, *cooling]:
            if row.get("serial") and isinstance(row.get("emissivity"), (int, float)):
                key = (row["serial"], row["emissivity"])
                if key not in calibrations:
                    calibrations[key] = current(saves, *key)
        legacy = {}
        def with_calibration(row):
            calibration = calibrations.get((row.get("serial"), row.get("emissivity")))
            if not row.get("serial"):
                key = row.get("run_key"), row.get("emissivity")
                if key not in legacy:
                    legacy[key] = for_recording(saves, *key)
                calibration = legacy[key]
                if calibration:
                    row = {**row, "serial": calibration["serial"]}
            return {**row, "_range_calibration": calibration}
        frames, cooling = [with_calibration(r) for r in frames], [with_calibration(r) for r in cooling]
    diagnostics: dict[str, str] = {}

    recording_groups = {}
    if (from_catalog and jbi_text and job_name and not cycle_record.get("run_key")
            and (run_log_postgres.DSN_ENV in os.environ
                 or (Path(saves).absolute() / "_cell" / ".cell-arc.sqlite3").exists())):
        from . import camera_recordings
        recording_groups = camera_recordings.load(
            saves, run_record["run"], job_name, after_export, before_next, _parse_jbi(jbi_text).instructions)

    def execution(row: dict):
        key = row.get("run_key") or row.get("run_id")
        return recording_groups.get(key, (key, None))[0]

    executions: dict[object, list[dict]] = {}
    for row in [*frames, *cooling]:
        when = _moment(row.get("time") or row.get("at") or row.get("arc_off_at"))
        if when is not None and first <= when < last:
            executions.setdefault(execution(row), []).append(row)


    for group, _started in recording_groups.values():
        executions.setdefault(group, [])
    selected_execution = cycle_record.get("run_key")
    if selected_execution is None and executions:
        def execution_order(key):
            rows = executions[key]
            if key in recording_groups:
                started = _moment(recording_groups[key][1])
                return started, started, str(key)
            observed = min(_moment(row.get("time") or row.get("at") or row.get("arc_off_at")) for row in rows)
            started = min((_moment(row.get("run_started_at")) or observed) for row in rows)
            return started, observed, str(key)

        known = [key for key in executions if key is not None]
        selected_execution = max(known or list(executions), key=execution_order)
        if len(executions) > 1:
            diagnostics["recording"] = f"Selected latest camera recording {selected_execution} from {len(executions)} executions"
    members = [key for key, (group, _started) in recording_groups.items() if group == selected_execution]
    if len(members) > 1:
        diagnostics["continuation"] = f"Joined {len(members)} forward post-weld recording segments; original capture keys retained"
    frames = [row for row in frames if execution(row) == selected_execution]
    cooling = [row for row in cooling if execution(row) == selected_execution]
    t_before = pick_line_reading(
        frames, lines["t_before"], job=job_name, after_time=after_export, before_time=before_next, allow_estimate=allow_estimate
    )
    after_before = t_before["at"] if t_before else after_export
    t_after = pick_line_reading(
        frames, lines["t_after"], job=job_name, after_time=after_before, before_time=before_next, allow_estimate=allow_estimate
    )

    if t_before is None and lines["t_before"] is not None:
        diagnostics["t_before"] = diagnose_line_reading(frames, lines["t_before"], job=job_name, after_time=after_export, before_time=before_next)
    if t_after is None and lines["t_after"] is not None:
        diagnostics["t_after"] = diagnose_line_reading(frames, lines["t_after"], job=job_name, after_time=after_before, before_time=before_next)
    if lines["t_before"] is None and lines["t_after"] is None and lines.get("holds"):
        t_before, t_after, hold_diagnostics = pick_hold_readings(
            frames, lines, job=job_name, after_time=after_export, before_time=before_next)
        diagnostics.update(hold_diagnostics)

    timed_readings: dict[str, dict] = {}
    for sec, line_no in sorted((lines.get("timed") or {}).items()):
        picked = pick_line_reading(
            frames, line_no, job=job_name, after_time=after_export, before_time=before_next, allow_estimate=allow_estimate
        )
        if picked is not None:
            timed_readings[str(sec)] = picked
        else:
            diagnostics[f"timed_{sec}s"] = diagnose_line_reading(frames, line_no, job=job_name, after_time=after_export, before_time=before_next)

    cooling_readings: dict[str, dict] = {}
    cooling_events: dict[dt.datetime, list[dict]] = {}
    before_pause = _moment(t_before["at"]) if t_before else None
    for row in cooling or []:
        if job_name and str(row.get("job") or "").upper() != job_name.upper():
            continue
        arc_off = _moment(row.get("arc_off_at"))
        if arc_off is None or not first <= arc_off < last or (before_pause and arc_off > before_pause):
            continue
        cooling_events.setdefault(arc_off, []).append(row)

    chosen_event = max(cooling_events) if cooling_events else None
    for row in cooling_events.get(chosen_event, []):
        captured = _moment(row.get("time") or row.get("at"))
        if captured is None:
            diagnostics[f"cooling_{row.get('mark_s')}s"] = "camera capture time was not retained; no timed reading inferred"
            continue
        if not first <= captured < last:
            continue
        mark_s = row.get("mark_s")
        if mark_s is None:
            continue
        key = str(int(mark_s))
        if key in cooling_readings:
            continue
        if is_valid_frame(row):
            cooling_readings[key] = _normalize_reading(row, line=row.get("line"), job=job_name, source="camera")
        elif allow_estimate and frame_exclusion_reason(row) in ("below_range", "below_case_2_floor"):
            estimate = _calibrated_estimate(row, line=row.get("line"), job=job_name)
            if estimate is not None:
                cooling_readings[key] = estimate
            else:
                diagnostics[f"cooling_{key}s"] = "no calibrated reading: below case 2 floor, no accepted coverage"
        if key in cooling_readings:
            cooling_readings[key]["arc_off_at"] = chosen_event.isoformat(timespec="microseconds")
            cooling_readings[key]["mark_s"] = int(mark_s)
            cooling_readings[key]["elapsed_s"] = round((captured - chosen_event).total_seconds(), 6)

    for label, item in (("t_before", t_before), ("t_after", t_after),
                        *((f"timed_{sec}s", item) for sec, item in timed_readings.items()),
                        *((f"cooling_{sec}s", item) for sec, item in cooling_readings.items())):
        if item and item.get("image_status") == "unavailable":
            diagnostics[label + "_image"] = item["image_note"]
    extracted = {"t_before": t_before, "t_after": t_after, "timed": timed_readings, "cooling": cooling_readings}
    hold = None
    if (lines.get("holds") and lines.get("t_before") is None and lines.get("t_after") is None
            and _stage2_cycle(run_record, cycle_record)):


        hold, found = extract_hold_readings(saves, workspace, run_record, cycle_record, lines, job_name=job_name,
                                            read_only=read_only, frames=None if from_catalog else frames)
        diagnostics.update(found)
        for key in ("entry", "exit"):
            if hold and hold.get(key) and hold[key].get("image_status") == "unavailable":
                diagnostics[f"hold_{key}_image"] = hold[key]["image_note"]
        if hold is not None:
            extracted["hold"] = hold
    if attach_images:
        attach_cycle_images(saves, workspace, extracted, cycle_record, run=run_record["run"], now=now)

    answer = {
        "lines": lines,
        "t_before": t_before,
        "t_after": t_after,
        "timed": timed_readings,
        "cooling": cooling_readings,
        "diagnostics": diagnostics,
        "recording_keys": members,
    }
    if hold is not None:
        answer["hold"] = hold
    return answer
