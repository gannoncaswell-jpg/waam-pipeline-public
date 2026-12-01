from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from copy import deepcopy
import csv
import datetime as dt
import io
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
import zipfile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import execution_evidence, interpass, run_presentation
from . import passes as pass_tables
from . import run_log_figures as shared
from . import run_packet_layout as layout
from . import runs
from .job_archive import safe_read

KIND = "WELD-DATA-LOG"
SUFFIX = "weld_data_log.csv"
UNITS = layout.UNITS
HEAD_S = shared.STEADY_LEAD_S
TAIL_S = shared.STEADY_TAIL_S
ARC_EFFICIENCY = shared.ARC_EFFICIENCY
HOT_CRATER_S = 30.0
DEFAULT_ZONE = "America/Chicago"
TITLE = (f"{layout.FORM} rev {layout.REVS[layout.VERSION]} — {layout.FORM_NAMES[layout.VERSION]} "
         "(summary from recorded data)")
RAW_TITLES = (
    "RAW DATA 1 — WELD BY LAYER (cell arc recorder, steady-arc statistics per layer)",
    "RAW DATA 2 — INTERPASS CAMERA (T-before / T-after at each READ TEMP pause)",
    "RAW DATA 3 — WELD SAMPLES (every sample of the attempt used for each layer; recorder scales applied; "
    f"steady = arc on minus first {HEAD_S:g} s / last {TAIL_S:g} s of each pass)",
)
BY_LAYER_FIELDS = (
    "layer", "label", "cycle", "job", "arc_start", "arc_end", "arc_s", "attempts", "attempt_used", "selection",
    "coverage", "arcsrt_sha", "asf", "cmd_amps", "cmd_amps_range", "cmd_volts", "cmd_volts_range", "cmd_wfs",
    "cmd_wfs_range",
    *(f"fb_{channel}_{stat}" for channel in ("amps", "volts", "wfs", "motor_amps")
      for stat in ("mean", "sd", "p5", "p95")),
    "arc_power_w", "travel_mm_min", "arc_energy_j_mm", f"heat_input_j_mm_eta{ARC_EFFICIENCY:g}", "steady_samples",
    "wfs_unit",
)

RAW_TITLE_HOLD = ("RAW DATA 2 — INTERPASS CAMERA (T-before / T-after at each READ TEMP pause; Stage 2 hold entry / "
                  "exit at each cycle job's WAIT B060)")

_HOLD_ENDED = {"no_timeout": "no timeout reported (B078 = 0)", "timeout": "timed out (B078 = 1)",
               "unknown": "timeout unknown"}
CAMERA_FIELDS = ("layer", "cycle", "job", "reading", "value_c", "time", "s_after_arc_off", "range_c", "note",
                 "estimate_c", "estimate_plus_minus_c", "reading_status")
SAMPLE_FIELDS = ("time", "layer", "cycle", "job", "line", "steady", "cmd_amps", "cmd_volts", "cmd_wfs",
                 "fb_amps", "fb_volts", "fb_wfs", "fb_motor_amps", "source",
                 "run_key", "execution_id", "seq", "wfs_unit")
_CHANNELS = ("amps", "volts", "wfs", "motor_amps")
_READINGS = (("t_before", "before-interpass", "T-before (READ TEMP 1)"),
             ("t_after", "after-interpass", "T-after (READ TEMP 2)"))
_COOLING_MARKS = ("0", "10", "30", "60")
_TYPED = {"current_a": "amps", "voltage_v": "volts", "arc_time_s": "arc_s"}
_TYPED_NAMES = {"current_a": "Amperage", "voltage_v": "Voltage", "arc_time_s": "Time"}


_ARCSET = re.compile(r"^\s*ARCSET\b(.*)$", re.I)
_TAG = {"wfs": re.compile(r"(?<![A-Za-z0-9_#])WFS=([0-9]+(?:\.[0-9]+)?)", re.I),
        "volts": re.compile(r"(?<![A-Za-z0-9_#])V=([0-9]+(?:\.[0-9]+)?)", re.I)}
_JOB_NAME = re.compile(r"^//NAME\s+(\S+)", re.M)
_RANGES = {1: "0-350", 2: "200-1200"}
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
IN_PER_MIN_TO_M_PER_MIN = 0.0254
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
L_MIN_TO_CFH = 2.118880


class Unavailable(RuntimeError):
    pass


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _text(value, digits: int = 0) -> str:

    if not _finite(value):
        return ""

    text = str(Decimal(repr(float(value))).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))
    return text[1:] if text.startswith("-") and not text.strip("-0.") else text


def _g(value) -> str:


    if not _finite(value):
        return ""
    text = format(Decimal(f"{float(value):.6g}"), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _f(celsius):
    return None if not _finite(celsius) else celsius * 9 / 5 + 32


def _mode(values: list[float]):
    if not values:
        return None
    counts: dict[float, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return max(counts, key=lambda value: (counts[value], -values.index(value)))


def _spans(numbers) -> str:

    ordered = sorted(set(numbers))
    out, start = [], None
    for index, number in enumerate(ordered):
        if start is None:
            start = number
        if index + 1 == len(ordered) or ordered[index + 1] != number + 1:
            out.append(str(start) if start == number else f"{start}–{number}")
            start = None
    return ", ".join(out)


def _moment(value) -> dt.datetime | None:

    if isinstance(value, dt.datetime):
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = dt.datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return moment if moment.utcoffset() is not None else moment.replace(tzinfo=dt.timezone.utc)


def _zone(name):

    for candidate in (name or DEFAULT_ZONE, DEFAULT_ZONE):
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return dt.datetime.now().astimezone().tzinfo


def _local(value, zone) -> str:

    moment = _moment(value)
    if moment is None:
        return "" if value is None else str(value)
    return moment.astimezone(_zone(zone)).isoformat(timespec="milliseconds")


def _cell(value: str) -> str:


    if value.startswith(_FORMULA_START) and not _NUMBER.fullmatch(value):
        return "'" + value
    return value


def _cycle_for(cycles: list[dict], layer: int, job: str | None) -> dict | None:
    found = [cycle for cycle in cycles if isinstance(cycle.get("layers"), list) and cycle["layers"]
             and cycle["layers"][0] <= layer <= cycle["layers"][-1]]
    if job:
        named = [cycle for cycle in found if str(cycle.get("job") or "").upper() == job.upper()]
        found = named or found
    return max(found, key=lambda cycle: cycle["cycle"]) if found else None


def _physical(sample) -> tuple:


    return (sample[0], bool(sample[1]), sample[5], sample[6], sample[7], sample[2], sample[3], sample[4])


def _steady_flags(physical: list[tuple]) -> list[bool]:

    arc = [index for index, sample in enumerate(physical) if sample[1] and _finite(sample[0])
           and all(_finite(value) for value in sample[2:5])]
    flags = [False] * len(physical)
    if arc:
        start, end = physical[arc[0]][0], physical[arc[-1]][0]
        for index in arc:
            flags[index] = start + HEAD_S <= physical[index][0] <= end - TAIL_S
    return flags


def _layer_arc(beads: list[dict], zone) -> tuple[dict | None, list[dict]]:

    used = [bead for bead in beads if bead.get("attempt")]
    if not used:
        return None, []
    passes, travel, coverage, steady_rows, every, rows = {}, {}, {}, [], [], []
    for bead in used:
        attempt = bead["attempt"]
        key = bead.get("ordinal", bead["pass"])
        physical = [_physical(sample) for sample in attempt["samples"]]
        passes[key] = physical
        travel[key] = attempt.get("travel_mm_min")
        if isinstance(attempt.get("coverage"), dict):
            coverage[key] = attempt["coverage"]
        flags = _steady_flags(physical)
        started = _moment(attempt.get("started_at"))
        for sample, steady in zip(attempt["samples"], flags):
            if not sample[1]:
                continue
            at = sample[10] if len(sample) > 10 and sample[10] else (
                (started + dt.timedelta(seconds=sample[0])).isoformat() if started else None)
            item = {"t": sample[0], "at": at, "line": sample[8] if len(sample) > 8 else None, "steady": steady,
                    "cmd_volts": sample[2], "cmd_amps": sample[3], "cmd_wfs": sample[4],
                    "fb_volts": sample[5], "fb_amps": sample[6], "fb_wfs": sample[7],
                    "fb_motor_amps": sample[9] if len(sample) > 9 else None,
                    "job": attempt.get("job"), "run_key": attempt.get("run_key"),
                    "execution_id": attempt.get("execution_id"), "seq": sample[11] if len(sample) > 11 else None}
            every.append(item)
            if steady:
                steady_rows.append(item)
            rows.append(item)
    figures = shared.steady_figures(passes, travel, coverage=coverage or None)
    first = used[0]["attempt"]
    commanded = {}
    for channel in ("amps", "volts", "wfs"):
        values = [item[f"cmd_{channel}"] for item in (steady_rows or every)]
        span = [item[f"cmd_{channel}"] for item in every]
        commanded[channel] = _mode(values)
        commanded[f"{channel}_range"] = f"{min(span):g}-{max(span):g}" if span else ""
    fb = dict(figures["fb"] or {})
    fb["motor_amps"] = shared.stats(item["fb_motor_amps"] for item in steady_rows
                                    if _finite(item["fb_motor_amps"])) if not figures["blanked"] else None
    selections = {"saved selection" if bead["selected"] else "only attempt" for bead in used}
    arc = {"run_key": first.get("run_key"), "job": first.get("job"), "arcsrt_sha": first.get("arcsrt_sha"),
           "asf": first.get("asf"), "travel_mm_min": figures["travel_mm_min"],
           "attempts": sum(bead.get("candidates") or 0 for bead in beads),
           "attempt_used": "; ".join(str(bead["attempt"].get("execution_id") or "") for bead in used),
           "selection": ", ".join(sorted(selections)),
           "arc_start": _local(every[0]["at"], zone) if every else "",
           "arc_end": _local(every[-1]["at"], zone) if every else "",
           "_arc_end": _moment(every[-1]["at"]) if every else None,
           "arc_s": figures["arc_s"], "steady_samples": figures["steady_samples"],
           "amps": figures["amps"], "volts": figures["volts"], "wfs": figures["wfs"], "fb": fb, "cmd": commanded,
           "arc_power_w": figures["arc_power_w"], "arc_energy_j_mm": figures["arc_energy_j_mm"],
           "heat_input_j_mm": figures["heat_input_j_mm"], "coverage": figures["coverage"]["status"],
           "blanked": figures["blanked"], "notes": list(figures["notes"])}
    if any(bead["attempt"].get("basis") == "name-only" for bead in used):
        arc["notes"].insert(0, execution_evidence.NAME_ONLY_CAVEAT)
    return arc, rows


def _layer_row(record: dict, layer: int) -> dict | None:


    rows = [row for row in record.get("layer_log") or [] if row.get("layer") == layer]
    whole = [row for row in rows if row.get("pass") is None]
    passes = [row for row in rows if row.get("pass") is not None]
    candidates = whole + (passes if len(passes) == 1 else [])
    merged = {"unit": "C", "readings_basis": "arc_off", "readings": {}, "reading_provenance": {}}
    for row in candidates:
        for key in ("current_a", "voltage_v", "arc_time_s", "height_mm", "width_mm"):
            if key not in merged and _finite(row.get(key)):
                merged[key] = row[key]
                if key == "height_mm":
                    merged["height_source"] = row.get("height_source")
        if "pre_weld" not in merged and _finite(row.get("pre_weld")):
            merged.update(pre_weld=_to_c(row["pre_weld"], row.get("unit")),
                          pre_weld_source=row.get("pre_weld_source"),
                          pre_weld_provenance=row.get("pre_weld_provenance"))
        if row.get("readings_basis") == "arc_off":
            for mark, value in (row.get("readings") or {}).items():
                if mark not in merged["readings"] and _finite(value):
                    metadata = (row.get("reading_provenance") or {}).get(mark) or {}
                    source = metadata.get("source") or row.get("readings_source")
                    if source in ("camera", "estimate") and _moment(metadata.get("arc_off_at")) is None:
                        continue
                    merged["readings"][mark] = _to_c(value, row.get("unit"))
                    merged["reading_provenance"][mark] = {
                        **metadata, "unit": "C", "source": source}
    return merged if candidates else None


def _to_c(value, unit):
    if not _finite(value):
        return None
    return (value - 32) * 5 / 9 if unit == "F" else float(value)


def _basis(source) -> str:
    return {"camera": "measured", "estimate": "estimate"}.get(source, "typed entry")


def _reading(item: dict | None, arc_end: dt.datetime | None = None) -> dict | None:


    if not item or item.get("voided") or not _finite(item.get("value_c")):
        return None
    captured = _moment(item.get("at"))
    own = _moment(item.get("arc_off_at"))
    off = own or arc_end
    after = (captured - off).total_seconds() if captured and off and captured >= off else None
    case = item.get("range_case", item.get("case"))
    return {"value_c": float(item["value_c"]), "basis": _basis(item.get("source")),
            "plus_minus_c": float(item["plus_minus_c"]) if _finite(item.get("plus_minus_c")) else None,
            "at": item.get("at"), "s_after_arc_off": after,
            "after_from": None if after is None else ("reading" if own else "recorder"),
            "range_c": _RANGES.get(case), "calibration": item.get("calibration"),
            "note": str(item.get("note") or "")}


def _parse_arcset(text: str) -> list[dict]:

    found = []
    for line in text.splitlines():
        if line.lstrip().startswith("'"):
            continue
        match = _ARCSET.match(line)
        if not match:
            continue
        values = {}
        for name, pattern in _TAG.items():
            tag = pattern.search(match[1])
            values[name] = float(tag[1]) if tag else None
        if any(value is not None for value in values.values()):
            found.append(values)
    return found


def figures_from(record: dict, *, jobs=(), beads=(), cell_runs=(), problems=(), zone=DEFAULT_ZONE) -> dict:


    cycles = sorted((cycle for cycle in record.get("cycles") or [] if type(cycle.get("cycle")) is int),
                    key=lambda cycle: cycle["cycle"])
    plans: dict[int, tuple[dict, list[dict]]] = {}
    table_rows: dict[int, list[dict]] = {}
    for job in jobs:
        rows = [row for row in job.get("passes") or [] if isinstance(row, dict) and type(row.get("layer")) is int]
        for row in rows:
            plans.setdefault(row["layer"], (row, rows))
            table_rows.setdefault(row["layer"], []).append(row)
    by_layer: dict[int, list[dict]] = {}
    for bead in beads:
        if type(bead.get("ir_layer")) is int:
            by_layer.setdefault(bead["ir_layer"], []).append(bead)
    arc: dict[int, dict] = {}
    samples_by_layer: dict[int, list[dict]] = {}
    for layer, items in by_layer.items():
        figures, rows = _layer_arc(items, zone)
        if figures is not None:
            arc[layer] = figures
            samples_by_layer[layer] = rows

    competing = {layer: sum(1 for bead in items if not bead.get("attempt") and not bead.get("problem")
                            and (bead.get("candidates") or 0) > 1)
                 for layer, items in by_layer.items()}
    competing = {layer: count for layer, count in competing.items() if count}
    lost = {}
    for layer, items in by_layer.items():
        for bead in items:
            if bead.get("problem") and not bead.get("attempt"):
                lost.setdefault(bead["problem"], []).append(layer)
    merged = sorted({layer for layer, items in by_layer.items() for bead in items
                     if bead.get("attempt") and bead.get("merged")})
    layer_numbers = set(arc) | set(plans) | set(by_layer)
    for cycle in cycles:
        if isinstance(cycle.get("layers"), list) and cycle["layers"]:
            layer_numbers.update(range(cycle["layers"][0], cycle["layers"][-1] + 1))
    layer_numbers.update(row["layer"] for row in record.get("layer_log") or [] if type(row.get("layer")) is int)
    camera, layers = [], []
    readings_by_layer: dict[int, dict] = {}
    for cycle in cycles:
        last = cycle["layers"][-1] if isinstance(cycle.get("layers"), list) and cycle["layers"] else None
        if last is None:
            continue
        status_note = " (cycle status: exported)" if cycle.get("status") == "exported" else ""
        arc_end = (arc.get(last) or {}).get("_arc_end")
        if shared._stage2_cycle(record, cycle) and (
                isinstance(cycle.get("camera_hold"), dict) or not any(cycle.get(key) for key in ("t_before", "t_after"))):


            hold = cycle.get("camera_hold") if isinstance(cycle.get("camera_hold"), dict) else {}
            line = hold.get("wait_line")
            for key, column, label in (("entry", "t_before", "Hold entry (WAIT B060{}, first valid)"),
                                       ("exit", "t_after", "Hold exit (WAIT B060{}, last valid)")):
                found = _reading(hold.get(key), arc_end)
                if found:
                    found.update(hold=key, roi=hold.get("roi"), ended_by=hold.get("ended_by"))
                    if key == "exit" and hold.get("roi_note"):
                        found["note"] = (found["note"] + "; " + hold["roi_note"]).lstrip("; ")
                reason = ("no camera hold reading was filed for this cycle" if not hold
                          else "no valid camera reading while the cycle was at its hold") + status_note

                readings_by_layer.setdefault(last, {})[column] = found if found else {"reason": reason, "hold": key}
                camera.append({"layer": last, "cycle": cycle["cycle"], "job": cycle.get("job"),
                               "reading": label.format(f" line {line}" if line is not None else ""),
                               **(found or {"reason": reason})})
            continue
        for key, stage, label in _READINGS:
            found = _reading(interpass._pick_cycle_reading(record, cycle, key, stage), arc_end)
            reading = found or {"reason": "no camera reading was filed for this pause" + status_note}
            readings_by_layer.setdefault(last, {})[key] = reading
            camera.append({"layer": last, "cycle": cycle["cycle"], "job": cycle.get("job"), "reading": label,
                           **reading})
    samples_out: list[dict] = []
    for layer in sorted(layer_numbers):
        figures = arc.get(layer)

        first, table = plans.get(layer) or (None, None)
        label = pass_tables.pass_label(first, table) if first is not None else None
        if first is not None and first.get("report_attribution"):

            label = pass_tables.pass_label(first)
        cycle = _cycle_for(cycles, layer, figures["job"] if figures else None)
        log_row = _layer_row(record, layer) or {}


        survey = next((item for item in reversed(cycles)
                       if item.get("status") in ("imported", "applied") and not item.get("voided")
                       and item.get("layers") and item["layers"][-1] == layer), None)
        touch = ((survey or {}).get("summary") or {}).get("touch_height") or {}
        unit = log_row.get("unit")
        manual = {key: log_row.get(key) for key in ("current_a", "voltage_v", "arc_time_s")
                  if _finite(log_row.get(key))}
        cooling = {}
        provenance = log_row.get("reading_provenance") or {}
        for mark in _COOLING_MARKS:
            value = _to_c((log_row.get("readings") or {}).get(mark), unit)
            if value is not None and log_row.get("readings_basis") == "arc_off":
                source = (provenance.get(mark) or {}).get("source") or log_row.get("readings_source")
                cooling[mark] = {"value_c": value, "estimate": source == "estimate",
                                 "plus_minus_c": (provenance.get(mark) or {}).get("plus_minus_c"),
                                 "calibration": (provenance.get(mark) or {}).get("calibration")}
        entry = {
            "layer": layer, "label": label if label and "bead" in label else None,
            "cycle": cycle["cycle"] if cycle else None,
            "job": (figures or {}).get("job") or (cycle or {}).get("job"),
            "arc": {key: value for key, value in (figures or {}).items() if not key.startswith("_")} or None,
            "travel_mm_min": (figures or {}).get("travel_mm_min") or _travel(table_rows.get(layer, [])),
            "asf": (figures or {}).get("asf") or (first or {}).get("asf"),
            "width_mm": log_row.get("width_mm") if _finite(log_row.get("width_mm")) else None,
            "height_mm": log_row.get("height_mm") if _finite(log_row.get("height_mm")) else touch.get("height_mm"),
            "touch_height": touch if not _finite(log_row.get("height_mm")) else {},
            "height_cycle": survey["cycle"] if survey and not _finite(log_row.get("height_mm")) else None,
            "manual": manual, "cooling": cooling,


            "typed": {key: value for key, value in manual.items()
                      if not figures or not _finite(figures.get(_TYPED[key]))},
        }
        if cycles:
            entry["temp_before"] = readings_by_layer.get(layer, {}).get("t_before")
            entry["temp_after"] = readings_by_layer.get(layer, {}).get("t_after")
        else:
            pre = _to_c(log_row.get("pre_weld"), unit)
            entry["temp_before"] = None if pre is None else {
                "value_c": pre, "basis": _basis(log_row.get("pre_weld_source")),
                "plus_minus_c": (log_row.get("pre_weld_provenance") or {}).get("plus_minus_c"),
                "calibration": (log_row.get("pre_weld_provenance") or {}).get("calibration"),
                "s_after_arc_off": None}
            entry["temp_after"] = None
        layers.append(entry)
        for item in samples_by_layer.get(layer, []):
            samples_out.append({"time": _local(item["at"], zone), "_at": _moment(item["at"]), "layer": layer,
                                "cycle": entry["cycle"],
                                "job": item["job"], "line": item["line"], "steady": item["steady"],
                                **{key: item[key] for key in SAMPLE_FIELDS if key.startswith(("cmd_", "fb_"))},
                                "source": f"cell run {(item['run_key'] or '')[:8]}",
                                "run_key": item["run_key"], "execution_id": item["execution_id"],
                                "seq": item["seq"], "wfs_unit": "in/min"})

    samples_out.sort(key=lambda row: (row["_at"] is None, row["_at"] or _EPOCH, row["layer"]))
    for reading in camera:
        reading["time"] = _local(reading.get("at"), zone) if _finite(reading.get("value_c")) else ""
    unavailable = list({(item.get("run_key"), item.get("job"), item.get("reason") or "no matching pass table"):
                        None for item in cell_runs if not item.get("available")})
    return {"layers": layers, "camera": camera, "samples": samples_out, "jobs": [
        {key: job.get(key) for key in ("name", "job_name", "kind", "sidecar", "passes", "arcset")} for job in jobs],
        "unavailable": [{"run_key": key, "job": job, "reason": reason} for key, job, reason in unavailable],
        "competing": competing, "lost": lost, "merged": merged, "problems": list(problems), "cycles": bool(cycles),
        "measurements": record.get("measurements") if isinstance(record.get("measurements"), dict) else None,
        "width_observations": width_observations(record),
        "zone": zone, "general": _general(record, jobs, layers)}


def width_observations(record: dict) -> list[dict]:


    archive = {key: record.get(key) for key in ("workspace", "run")}
    return [{**deepcopy(item), "archive": deepcopy(item.get("archive") or archive)}
            for item in record.get("width_observations") or []]


def width_rows(observations: list[dict]) -> list[dict]:

    rows = []
    for observation in observations:
        archive, source = observation.get("archive") or {}, observation["source"]
        void = observation.get("voided") or {}
        for index, reading in enumerate(observation["readings"], 1):
            station = reading["station"]
            band = reading.get("vertical_band_z_mm") or [None, None]
            rows.append({
                "archive_workspace": archive.get("workspace"), "archive_run": archive.get("run"),
                "observation_id": observation["id"], "cycle": observation["cycle"], "ir_layer": observation["layer"],
                "job_name": observation["job_name"], "execution_id": observation["execution_id"], "station": index,
                "pass_index": station["pass_index"], "arc_mm": station["arc_mm"],
                "status": "voided — excluded" if void else "experimental — " + reading["status"],
                "left_hit": reading["left_hit"], "right_hit": reading["right_hit"],
                "raw_span_mm": reading["raw_span_mm"], "width_mm": reading["width_mm"],
                "centre_offset_mm": reading["centre_offset_mm"], "band_min_z_mm": band[0], "band_max_z_mm": band[1],
                "review_only": observation["review_only"], "physically_qualified": observation["physically_qualified"],
                "calibration_id": observation["calibration_id"], "calibration_sha256": observation["calibration_sha256"],
                "plan_sha256": observation["plan_sha256"], "source_file": source["file"], "source_sha256": source["sha256"],
                "recorded_at": observation["recorded_at"], "recorded_by": observation["recorded_by"],
                "voided_at": void.get("at"), "voided_by": void.get("by"), "void_reason": void.get("reason"),
                "note": observation["note"],
            })
    return rows


def width_notes(observations: list[dict], units: str) -> list[str]:

    if not observations:
        return []
    u = _units(units)
    result = ["EXPERIMENTAL WIDTH SURVEYS — wire contact envelope over the recorded vertical band. "
              "These readings are not physically qualified and are not used for process feedback or measurement coverage. "
              "The primary Width column retains manual entries. Voided surveys are history only and excluded. "
              "Calibration spread is repeatability, not total measurement uncertainty."]
    for observation in observations:
        archive = (observation.get("archive") or {}).get("run") or "unknown archive"
        void = observation.get("voided")
        label = f"Archive {archive}; layer index {observation['layer']}; cycle C{observation['cycle']:02d}; "
        label += f"survey {observation['id']}; job {observation['job_name']}; execution {observation['execution_id']}. "
        label += (f"VOIDED — excluded: {void['reason']} ({void['by']}, {void['at']}). " if void else "Experimental. ")
        label += ("Calibration " + observation["calibration_id"] + ". " if observation["calibration_id"]
                  else "Uncalibrated: raw span only. ")
        label += f"Source {observation['source']['file']}; SHA256 {observation['source']['sha256']}."
        result.append(label)
        for index, reading in enumerate(observation["readings"], 1):
            station = reading["station"]
            parts = [f"Station {index}, path distance {_length(station['arc_mm'], u)} {u['length']}",
                     "left " + ("hit" if reading["left_hit"] else "miss"),
                     "right " + ("hit" if reading["right_hit"] else "miss"),
                     "raw span " + (_length(reading["raw_span_mm"], u) or "unavailable"),
                     "calibrated width " + (_length(reading["width_mm"], u) or "unavailable")]
            band = reading.get("vertical_band_z_mm")
            if band:
                parts.append(f"vertical band Z {_length(band[0], u)} to {_length(band[1], u)}")
            result.append("; ".join(parts) + f" ({u['length']}); {reading['status']}." +
                          (" Voided — excluded." if void else " Experimental."))
    return result


def _travel(rows: list[dict]):
    values = [float(row["travel_mm_min"]) for row in rows if _finite(row.get("travel_mm_min"))]
    return statistics.median(values) if values else None


def _setup(record: dict) -> dict:
    return record.get("setup") or {}


def _sidecars(jobs) -> list[dict]:
    return [job["sidecar"] for job in jobs if isinstance(job.get("sidecar"), dict)]


def _first_weld(jobs, layers: list[dict]) -> tuple[dict | None, str]:

    with_arcset = [job for job in jobs if job.get("arcset")]
    recorded = [layer for layer in layers if layer["arc"] and layer.get("job")]
    if recorded:
        name = str(recorded[0]["job"]).upper()
        found = next((job for job in jobs if str(job.get("job_name") or "").upper() == name), None)
        if found is not None:
            return found, f"the job that ran layer {recorded[0]['label'] or recorded[0]['layer']} ({found['job_name']})"
    planned = [layer["layer"] for layer in layers]
    if planned:
        first = min(planned)
        found = next((job for job in with_arcset if any(
            isinstance(row, dict) and row.get("layer") == first for row in job.get("passes") or [])), None)
        if found is not None:
            return found, f"the job whose pass table holds layer {first}"
    if with_arcset:
        return with_arcset[0], "the first job filed (the job that ran the first weld layer is not identified)"
    return None, ""


def _general(record: dict, jobs, layers: list[dict]) -> dict:


    setup, sidecars = _setup(record), _sidecars(jobs)
    recorded = [layer["arc"] for layer in layers if layer["arc"]]
    out = {}

    def commanded(channel):
        values = [figures["cmd"][channel] for figures in recorded if _finite(figures["cmd"].get(channel))]
        return _mode(values) if values else None

    def live(channel):
        means = [figures[channel] for figures in recorded if _finite(figures.get(channel))]
        return (min(means), max(means)) if means else None

    nominal, found_by = _first_weld(jobs, layers)
    arcset = (nominal or {}).get("arcset") or []
    first_cmd = recorded[0]["cmd"] if recorded else {}

    def from_job(channel, label, panel):
        value = next((entry[channel] for entry in arcset if _finite(entry.get(channel))), None)
        if value is None:
            return None
        note = f"job ARCSET {label}{panel} of {found_by}"
        others = sorted({entry[channel] for job in jobs if job is not nominal for entry in job.get("arcset") or []
                         if _finite(entry.get(channel)) and entry[channel] != value})
        if others:
            note += f"; other jobs set {label}{', '.join(_g(other) for other in others)}"
        recorder = first_cmd.get(channel)
        if _finite(recorder) and abs(recorder - value) > max(0.005 * abs(value), 1e-9):
            note += f"; DIFFERS from the recorder's commanded {_g(recorder)} on that layer"
        return {"value": value, "note": note, "disagrees": _finite(recorder) and
                abs(recorder - value) > max(0.005 * abs(value), 1e-9)}

    wfs_live = live("wfs")
    out["wfs"] = from_job("wfs", "WFS=", " (welder panel units, in/min)")
    if out["wfs"] is not None:
        pass
    elif commanded("wfs") is not None:
        note = "welder panel units (in/min); commanded M302 (cell recorder)"
        if wfs_live:
            note += f", feedback {_spread(wfs_live, 0)}"
        out["wfs"] = {"value": commanded("wfs"), "note": note}
    elif _finite(setup.get("wire_feed_m_min")):
        out["wfs"] = {"value": setup["wire_feed_m_min"] / IN_PER_MIN_TO_M_PER_MIN, "note": "run setup entry"}
    else:
        model = next((s.get("summary", {}).get("wfs_m_min") for s in reversed(sidecars)
                      if _finite((s.get("summary") or {}).get("wfs_m_min"))), None)
        model = model if model is not None else next(
            ((cycle.get("build_settings") or {}).get("wire_feed_m_min") for cycle in reversed(record.get("cycles") or [])
             if _finite((cycle.get("build_settings") or {}).get("wire_feed_m_min"))), None)
        out["wfs"] = ({"value": model / IN_PER_MIN_TO_M_PER_MIN, "note": "Fred's arc model at export (not a reading)"}
                      if model is not None else {"value": None, "note": "not recorded"})
    volts_live = live("volts")
    out["voltage"] = from_job("volts", "V=", "")
    if out["voltage"] is not None:
        pass
    elif commanded("volts") is not None:
        note = "V commanded (M301, cell recorder)"
        if volts_live:
            note += f"; live average {_spread(volts_live, 1)} V"
        out["voltage"] = {"value": commanded("volts"), "note": note}
    elif _finite(setup.get("voltage_v")):
        out["voltage"] = {"value": setup["voltage_v"], "note": "run setup entry"}
    else:
        out["voltage"] = {"value": None, "note": "not recorded"}
    out["gas"] = ({"value": setup["shielding_gas"], "note": "run setup entry"} if setup.get("shielding_gas")
                  else {"value": None, "note": "not recorded"})
    out["gas_flow"] = ({"value": setup["gas_flow_l_min"], "note": "run setup entry"}
                       if _finite(setup.get("gas_flow_l_min")) else {"value": None, "note": "not recorded"})
    travels = [layer["travel_mm_min"] for layer in layers if _finite(layer.get("travel_mm_min"))]
    if travels:
        out["travel"] = {"value": _mode(travels), "note": "pass table"}
    else:
        travel = next((s.get("params", {}).get("travel") for s in reversed(sidecars)
                       if _finite((s.get("params") or {}).get("travel"))), None)
        if travel is not None:
            out["travel"] = {"value": travel, "note": "job export settings"}
        elif _finite(setup.get("travel_mm_min")):
            out["travel"] = {"value": setup["travel_mm_min"], "note": "run setup entry"}
        else:
            out["travel"] = {"value": None, "note": "not recorded"}
    asfs = sorted({int(layer["asf"]) for layer in layers if _finite(layer.get("asf"))})
    if asfs:
        notes = []
        process = _process_slots(sidecars, asfs)
        if process:
            notes.append(process)
        notes.append(_arcsrt_note(layers))
        out["waveform"] = {"value": ", ".join(f"ASF#{number}" for number in asfs),
                           "note": "; ".join(note for note in notes if note)}
    elif setup.get("arc_file"):
        out["waveform"] = {"value": setup["arc_file"], "note": "run setup entry"}
    else:
        out["waveform"] = {"value": None, "note": "not recorded"}
    ctwd = next(((s.get("summary") or {}).get("weld_ctwd_mm") for s in reversed(sidecars)
                 if _finite((s.get("summary") or {}).get("weld_ctwd_mm"))), None)
    if ctwd is not None:
        out["ctwd"] = {"value": ctwd, "note": "welding stick-out of the exported job"}
    elif _finite(setup.get("ctwd_mm")):
        out["ctwd"] = {"value": setup["ctwd_mm"], "note": "run setup entry"}
    else:
        out["ctwd"] = {"value": None, "note": "not recorded"}
    wire = setup.get("wire_material")
    diameter = setup.get("wire_diameter_mm") if _finite(setup.get("wire_diameter_mm")) else None
    out["wire"] = ({"value": wire, "diameter_mm": diameter, "note": "run setup entry"} if wire or diameter
                   else {"value": None, "diameter_mm": None, "note": "not recorded"})
    lc_jobs = any(job.get("kind") in ("WELD-JOB", "CYCLE-JOB") for job in jobs) or bool(recorded)
    out["machine"] = ({"value": "IND", "note": "Yaskawa AR1440 / LC cell"} if lc_jobs
                      else {"value": None, "note": "not recorded"})
    out["crater"] = {"value": None, "note": "not recorded"}
    interpass = next((((s.get("query") or {}).get("max_interpass"), (s.get("query") or {}).get("max_unit"))
                      for s in reversed(sidecars) if (s.get("query") or {}).get("max_interpass")), None)
    if interpass is not None:
        try:
            value = float(interpass[0])
        except (TypeError, ValueError):
            value = None
        out["interpass"] = ({"value": _to_c(value, "F" if str(interpass[1]).upper() == "F" else "C"),
                             "note": "maximum set at export"} if _finite(value)
                            else {"value": None, "note": "not recorded"})
    else:
        out["interpass"] = {"value": None, "note": "not recorded"}
    if sidecars:
        weaves = [str((s.get("query") or {}).get(key) or "").strip() for s in sidecars
                  for key in ("weave", "weave_schedule")]
        weaves = [value for value in weaves if value]
        out["weave"] = ({"value": "YES", "note": "; ".join(f"WEV {value}" for value in dict.fromkeys(weaves))}
                        if weaves else {"value": "NO", "note": ""})
    else:
        out["weave"] = {"value": None, "note": "not recorded"}
    return out


def _spread(pair, digits) -> str:
    low, high = pair
    return _text(low, digits) if _text(low, digits) == _text(high, digits) else \
        f"{_text(low, digits)}–{_text(high, digits)}"


def _process_slots(sidecars, asfs) -> str:
    slots = {}
    for sidecar in sidecars:
        record = sidecar.get("condition_files") or {}
        for number, entry in (record.get("asf") or {}).items():
            if isinstance(entry, dict) and entry.get("process") is not None and int(number) in asfs:
                slots[int(number)] = entry["process"]
    return ", ".join(f"ASF#{number} on WELDPROC process {slot}" for number, slot in sorted(slots.items()))


def _arcsrt_note(layers: list[dict]) -> str:
    recorded = [layer for layer in layers if layer["arc"]]
    shas = {layer["layer"]: layer["arc"].get("arcsrt_sha") for layer in recorded}
    seen = {layer: sha for layer, sha in shas.items() if sha}
    if not seen:
        return ""
    missing = sorted(layer for layer, sha in shas.items() if not sha)
    if len(set(seen.values())) == 1:
        note = (f"ARCSRT.CND byte-identical for layers {_spans(seen)}" if len(seen) > 1
                else f"ARCSRT.CND captured for layer {_spans(seen)} only")
    else:
        note = "ARCSRT.CND changed between layers (see RAW DATA 1 arcsrt_sha)"
    if missing:
        note += f"; layer {_spans(missing)} snapshot not captured"
    return note


def _units(units: str) -> dict:
    if units not in UNITS:
        raise ValueError(f"units must be one of {', '.join(UNITS)}")
    imperial = units == "imperial"
    return {"imperial": imperial, "temp": "°F" if imperial else "°C", "other_temp": "°C" if imperial else "°F",
            "length": "in" if imperial else "mm", "wfs": "in/min" if imperial else "m/min",
            "speed": "in/min" if imperial else "mm/min", "flow": "CFH" if imperial else "L/min"}


def _temps(celsius, u) -> tuple[str, str]:

    if not _finite(celsius):
        return "", ""
    fahrenheit, celsius_text = _text(_f(celsius), 0), _text(celsius, 1)
    return (fahrenheit, celsius_text) if u["imperial"] else (celsius_text, fahrenheit)


def _temp(celsius, u) -> str:
    return _temps(celsius, u)[0]


def _length(mm, u) -> str:
    return "" if not _finite(mm) else _text(mm / 25.4, 3) if u["imperial"] else _text(mm, 1)


def height_text(entry, u) -> str:
    text = _length(entry.get("height_mm"), u)
    return text + " *" if text and (entry.get("touch_height") or {}).get("estimated") else text


def _fraction(inches: float) -> str | None:
    sixteenths = inches * 16
    whole = round(sixteenths)
    if whole <= 0 or abs(sixteenths - whole) > 1e-3:
        return None
    numerator, denominator = whole, 16
    while numerator % 2 == 0 and denominator > 1:
        numerator, denominator = numerator // 2, denominator // 2
    return f"{numerator // denominator}" if denominator == 1 else (
        f"{numerator // denominator} {numerator % denominator}/{denominator}" if numerator > denominator
        else f"{numerator}/{denominator}")


def _general_rows(general: dict, u) -> list[list[str]]:
    cells = {cell.key: cell for cell in layout.layout("imperial" if u["imperial"] else "metric", layout.VERSION).general}

    def label(key):
        cell = cells[key]
        options = "/".join(cell.options)
        unit = cell.unit or options
        return f"{cell.label} ({unit})" if unit else cell.label

    rows = []
    item = general["wfs"]
    value = item["value"]
    rows.append([label("wfs"), "" if value is None else _text(value, 0) if u["imperial"]
                 else _text(value * IN_PER_MIN_TO_M_PER_MIN, 2),
                 item["note"] if value is None or u["imperial"] else f"{_text(value, 0)} in/min; {item['note']}"])
    item = general["voltage"]
    rows.append([label("voltage"), _text(item["value"], 1), item["note"]])
    rows.append([label("gas"), general["gas"]["value"] or "", general["gas"]["note"]])
    item = general["gas_flow"]
    rows.append([label("gas_flow"), "" if item["value"] is None else _text(
        item["value"] * L_MIN_TO_CFH if u["imperial"] else item["value"], 1),
        item["note"] if item["value"] is None or not u["imperial"]
        else f"{item['note']}; {_text(item['value'], 1)} L/min"])
    item = general["travel"]
    travel = item["value"]
    if travel is None:
        rows.append([label("travel"), "", item["note"]])
    elif u["imperial"]:
        rows.append([label("travel"), _text(travel / 25.4, 2),
                     f"{_g(round(travel, 1))} mm/min ({_g(round(travel / 60, 2))} mm/s); {item['note']}"])
    else:
        rows.append([label("travel"), _text(travel, 0),
                     f"{_g(round(travel / 60, 2))} mm/s ({_text(travel / 25.4, 2)} in/min); {item['note']}"])
    rows.append([label("waveform"), general["waveform"]["value"] or "", general["waveform"]["note"]])
    item = general["ctwd"]
    if item["value"] is None:
        rows.append([label("ctwd"), "", item["note"]])
    elif u["imperial"]:
        inches = item["value"] / 25.4
        rows.append([label("ctwd"), _fraction(inches) or _text(inches, 3),
                     f"{_g(round(item['value'], 3))} mm {item['note']}"])
    else:
        rows.append([label("ctwd"), _g(round(item["value"], 3)), f"{_text(item['value'] / 25.4, 3)} in {item['note']}"])
    item = general["wire"]
    parts = [item["value"]] if item["value"] else []
    if item["diameter_mm"] is not None:
        parts.append(f"{_text(item['diameter_mm'] / 25.4, 3)} in" if u["imperial"]
                     else f"{_g(round(item['diameter_mm'], 2))} mm")
    rows.append([label("wire"), " ".join(parts), item["note"]])
    rows.append([label("machine"), general["machine"]["value"] or "", general["machine"]["note"]])
    rows.append([label("crater"), "", general["crater"]["note"]])
    item = general["interpass"]
    rows.append([label("interpass"), _temp(item["value"], u) if item["value"] is not None else "", item["note"]])
    rows.append([label("weave"), general["weave"]["value"] or "", general["weave"]["note"]])
    return rows


def _weave_rows(general: dict, u) -> list[list[str]]:
    weave = general["weave"]
    if weave["value"] == "NO":
        return [["WEAVE DATA", "n/a"]]
    if weave["value"] is None:
        return [["WEAVE DATA", "", "not recorded"]]
    cells = layout.layout("imperial" if u["imperial"] else "metric", layout.VERSION).weave
    rows = [["WEAVE DATA"]]
    for cell in cells:
        rows.append([f"{cell.label} ({cell.unit})" if cell.unit else cell.label, "",
                     "not decoded: the WEV# entry is in the job's condition-file record, its fields unverified"])
    return rows


def _layer_header(u) -> tuple[list[str], list[str]]:
    t, o, length = u["temp"], u["other_temp"], u["length"]
    columns = ["Layer", "Cycle / job", "Amperage (A, live mean)", "Voltage (V, live mean)", "Time (s, arc)",
               f"Width ({length})", f"Height ({length})", f"Temp before weld ({t})", f"Temp before weld ({o})",
               "basis (before weld)",
               *(f"{spec[1]} ({t})" for spec in layout.COOLING_COMBS_V3),
               f"Temp at READ TEMP 2 ({t})", f"({o})", "s after arc off", "basis (READ TEMP 2)",
               "Arc energy (J/mm)", f"Heat input η{ARC_EFFICIENCY:g} (J/mm)", "Commanded A", "Commanded V",
               f"Commanded WFS ({u['wfs']})"]
    first = [""] * len(columns)
    first[0] = "LAYER DATA"
    first[columns.index(f"{layout.COOLING_COMBS_V3[0][1]} ({t})")] = "COOLING DATA"
    return first, columns


def _hold_note(reading: dict | None) -> str:

    note = str((reading or {}).get("note") or "")
    return note if note.startswith(("First recorded frame at camera hold", "Last recorded frame at camera hold")) else ""


HOLD_LABELS = {"temp_before": "Stage 2 hold entry (WAIT B060)", "temp_after": "Stage 2 hold exit (WAIT B060)"}
PAUSE_LABELS = {"temp_before": "T-before (READ TEMP 1)", "temp_after": "T-after (READ TEMP 2)"}


def reading_label(key: str, reading: dict | None, *, pause_labels=None) -> str:


    if isinstance(reading, dict) and reading.get("hold"):
        return HOLD_LABELS[key]
    return (pause_labels or PAUSE_LABELS)[key]


def _stage2_evidence_notes(record: dict) -> list[str]:


    from . import stage2_evidence
    out, zone = [], _zone_name()
    for cycle in record.get("cycles") or []:
        if not isinstance(cycle, dict) or not shared._stage2_cycle(record, cycle):
            continue
        name = f"C{cycle['cycle']:02d}"
        evidence = stage2_evidence.compact(cycle.get("stage2_evidence"))
        if evidence is None:
            out.append(f"Stage 2 cycle {name}: the box's hold and advance gate log is not filed for this cycle, so "
                       "what released its hold is not recorded here.")
            continue
        parts = [f"hold {stage2_evidence.HOLD_ENDED.get(evidence['ended_by'], 'release or timeout unknown')}"]
        if evidence["hold_write"] == "failed":
            parts.append("the B060 write's acknowledgement was not received")
        if evidence["released_at"]:
            parts.append(f"B060 written at {_local(evidence['released_at'], zone)}")
        if _finite(evidence["release_max_c"]):
            parts.append(f"{_text(evidence['release_max_c'], 1)} °C interpass ROI maximum on the last of "
                         f"{evidence['frames']} frames at or under {_text(evidence['threshold_c'], 0)} °C "
                         f"(rule: {evidence['n_frames']} frames)")
        if evidence["script_short"]:
            parts.append(f"hold script sha256 {evidence['script_short']}")
        if evidence.get("camera_prepared"):

            when = [f"requested {_local(evidence['camera_requested_at'], zone)}"] if evidence.get("camera_requested_at") else []
            if evidence.get("camera_ready_at"):
                when.append(f"ready {_local(evidence['camera_ready_at'], zone)}")
            parts.append(f"camera preparation before the advance: {evidence['camera_prepared']}"
                         + (f" ({', '.join(when)})" if when else ""))
        parts.append(f"advance B079 written at {_local(evidence['advance_at'], zone)}" if evidence["advance_at"]
                     else "advance not recorded")
        if evidence.get("incomplete"):
            parts.append("INCOMPLETE evidence: " + "; ".join(evidence["incomplete"]))
        where = "box gate log" if evidence.get("filed", True) else \
            "box gate log, shown from the evidence store, not filed in the run record"
        out.append(f"Stage 2 cycle {name} ({where}): " + "; ".join(parts) + ".")
        out.extend(f"Stage 2 cycle {name}: {message}" for message in stage2_evidence.disagreement(cycle))
    return out


def _basis_text(reading: dict | None) -> str:
    if reading is None:
        return ""
    if "reason" in reading and not _finite(reading.get("value_c")):
        return f"no reading: {reading['reason']}"
    if reading.get("hold"):
        region = "interpass ROI" if reading.get("roi") == "interpass" else "whole-frame max, no interpass ROI"
        ended = f", {_HOLD_ENDED.get(reading.get('ended_by'), _HOLD_ENDED['unknown'])}" if reading["hold"] == "exit" else ""
        return f"{reading['basis']} (Stage 2 hold {reading['hold']}{ended}; {region})"
    if reading["basis"] == "estimate":


        return (f"estimate ±{_g(reading['plus_minus_c'])} °C" if _finite(reading.get("plus_minus_c"))
                else "estimate (uncertainty not stated)")
    return reading["basis"]


def _layer_cells(entry: dict, u) -> list[str]:
    arc = entry["arc"]
    typed = entry.get("typed") or {}
    amps, volts, seconds = ((arc or {}).get(_TYPED[key]) if key not in typed else typed[key]
                            for key in ("current_a", "voltage_v", "arc_time_s"))
    before, after = entry.get("temp_before"), entry.get("temp_after")
    before_cells = _temps((before or {}).get("value_c"), u)
    after_cells = _temps((after or {}).get("value_c"), u)
    cooling = [_temp((entry["cooling"].get(mark) or {}).get("value_c"), u) for mark in _COOLING_MARKS]
    layer = entry["label"] or str(entry["layer"])
    if entry.get("cycle") is not None:
        job = f"{entry['cycle']} / {entry['job']}" if entry.get("job") else str(entry["cycle"])
    else:
        job = entry.get("job") or ""
    cmd = (arc or {}).get("cmd") or {}
    wfs = cmd.get("wfs")
    return [layer, job, _text(amps, 0), _text(volts, 1), _text(seconds, 0),
            _length(entry["width_mm"], u), height_text(entry, u),
            *before_cells, _basis_text(before), *cooling, *after_cells,
            _text((after or {}).get("s_after_arc_off"), 1), _basis_text(after),
            _text((arc or {}).get("arc_energy_j_mm"), 0), _text((arc or {}).get("heat_input_j_mm"), 0),
            _text(cmd.get("amps"), 0), _text(cmd.get("volts"), 1),
            "" if not _finite(wfs) else _text(wfs, 0) if u["imperial"] else _text(wfs * IN_PER_MIN_TO_M_PER_MIN, 2)]


def _name(layer: dict) -> str:
    return str(layer["label"] or layer["layer"])


def _grouped(pairs) -> list[tuple[str, list]]:

    found: dict[str, list] = {}
    for text, layer in pairs:
        found.setdefault(text, []).append(layer)
    return list(found.items())


def _layers_text(numbers) -> str:
    numbers = sorted(set(numbers))
    return f"Layer {_spans(numbers)}" if len(numbers) == 1 else f"Layers {_spans(numbers)}"


def _estimate_note(estimates: list[tuple[str, dict]]) -> str:
    line = ("Readings marked 'estimate' were outside the camera's calibrated range and were estimated from "
            "another range (RAW DATA 2's note says how); they are estimates, not measurements.")
    bounds = [reading["plus_minus_c"] for _where, reading in estimates if _finite(reading.get("plus_minus_c"))]
    unbounded = [where for where, reading in estimates if not _finite(reading.get("plus_minus_c"))]
    if bounds:
        usual = _mode(bounds)
        others = [f"{where} ±{_g(reading['plus_minus_c'])} °C" for where, reading in estimates
                  if _finite(reading.get("plus_minus_c")) and reading["plus_minus_c"] != usual]
        line += f" Stated uncertainty: ±{_g(usual)} °C" + (f", except {', '.join(others)}" if others else "") + "."
    if unbounded:
        line += f" No uncertainty was stated for {', '.join(unbounded)}."
    calibrations = sorted({reading["calibration"] for _where, reading in estimates if reading.get("calibration")})
    if calibrations:
        line += " Range calibration record(s): " + ", ".join(calibrations) + "."
    return line


CURVE_NOTE = (
    "NOTE ON ESTIMATES WITHOUT A STATED UNCERTAINTY: where the camera import made the estimate, it is Fred's "
    "piecewise sub-floor curve (interpass_camera.estimate_below_floor_c), which is NOT the WALL1 README's "
    "range-switch per-pixel calibration and has NOT been validated against it. The two disagree by 15–73 °C "
    "(a 200–1200 °C range reading of 146 °C: curve 73 °C, approved 130 °C; 125 °C: curve 27 °C, approved "
    "100 °C), so no ±band is printed for these; treat them as rough.")


def notes(record: dict, figures: dict, units: str = "imperial") -> list[str]:

    u = _units(units)
    layers, general = figures["layers"], figures["general"]
    recorded = [layer for layer in layers if layer["arc"]]
    out = []
    for item in record.get("notes") or []:
        if isinstance(item, dict) and str(item.get("text") or "").strip():
            out.append("Run note: " + str(item["text"]).strip())
    for row in record.get("layer_log") or []:
        where = f"Layer {row.get('layer')}" + (f", pass {row['pass']}" if row.get("pass") is not None else "")
        if str(row.get("note") or "").strip():
            out.append(f"{where}: {str(row['note']).strip()}")
        if row.get("readings") and row.get("readings_basis") != "arc_off":
            values = ", ".join(f"{mark} s: {_text(_to_c(value, row.get('unit')), 1)} °C"
                               for mark, value in row["readings"].items() if _finite(value))
            out.append(f"{where}: legacy readings after parking ({values}); not arc-off cooling marks.")
        elif row.get("readings"):
            unverified = []
            for mark, value in row["readings"].items():
                metadata = (row.get("reading_provenance") or {}).get(mark) or {}
                if ((metadata.get("source") or row.get("readings_source")) in ("camera", "estimate")
                        and _moment(metadata.get("arc_off_at")) is None):
                    unverified.append(f"{mark} s: {_text(_to_c(value, row.get('unit')), 1)} °C")
            if unverified:
                out.append(f"{where}: camera timing has no recorded arc-off event ({', '.join(unverified)}); "
                           "preserved here, excluded from arc-off cooling columns.")
    for layer in layers:
        if layer.get("touch_height"):
            from .touch_height import describe
            out.append(f"Layer {layer['layer']}, touch survey cycle {layer.get('height_cycle')}: "
                       + describe(layer["touch_height"]))
        passes = [row for row in record.get("layer_log") or []
                  if row.get("layer") == layer["layer"] and row.get("pass") is not None]
        if len(passes) > 1:
            out.append(f"Layer {layer['layer']}: multiple pass rows; pass-specific measurements are not "
                       "promoted to whole-layer figures. See the run record for the individual passes.")
    for cycle in record.get("cycles") or []:
        if cycle.get("camera_timed"):
            values = ", ".join(f"{mark} s: {_text(value.get('value_c'), 1)} °C"
                               for mark, value in cycle["camera_timed"].items())
            out.append(f"Cycle {cycle.get('cycle')}: camera at pendant timed pauses ({values}); "
                       "these pause labels are not measured seconds after arc off.")
    if recorded:
        line = (f"Source: the cell box's arc recorder (linked cell runs), the attempt the run record page uses for "
                f"each bead (a saved selection, or the only one recorded). Amperage/Voltage are steady-arc means "
                f"(arc on minus the first {HEAD_S:g} s and last {TAIL_S:g} s of each pass); Time is the covered arc "
                "time of that attempt (intervals between adjacent arc-on samples of at most 2 recorder sample "
                "periods; gaps are not arc time). An arc-off or recording break longer than "
                f"{execution_evidence.DROPOUT_MERGE_S:g} s, a pass change or a line run going backwards splits a pass "
                "into separate attempts; a shorter break in the same pass (a recording gap or an arc-detect blip) is "
                "folded into the attempt and noted below, and past "
                f"{execution_evidence.DROPOUT_MAX_FRACTION:.0%} of the attempt or "
                f"{execution_evidence.DROPOUT_MAX_COUNT_PER_MIN:g} per minute it is flagged as excessive gaps.")
        amps = [layer["arc"]["fb"]["amps"] for layer in recorded if (layer["arc"]["fb"] or {}).get("amps")]
        volts = [layer["arc"]["fb"]["volts"] for layer in recorded if (layer["arc"]["fb"] or {}).get("volts")]
        if amps and volts:
            low_a, high_a = min(item["p5"] for item in amps), max(item["p95"] for item in amps)
            low_v, high_v = min(item["p5"] for item in volts), max(item["p95"] for item in volts)
            if high_a > 2 * max(low_a, 1e-9):
                line += (f" The samples swing {_text(low_a, 0)}–{_text(high_a, 0)} A / {_text(low_v, 0)}–"
                         f"{_text(high_v, 0)} V (5th–95th percentile) within layers, as a pulsed waveform does; "
                         "use the means.")
        out.append(line)
    for text, where in _grouped((note, layer["layer"]) for layer in recorded for note in layer["arc"]["notes"]):
        out.append(f"{_layers_text(where)}: {text}")
    flagged = []
    for layer in recorded:
        commanded, mean = layer["arc"]["cmd"].get("volts"), layer["arc"].get("volts")
        if _finite(commanded) and commanded > 0 and _finite(mean) and abs(mean - commanded) / commanded > 0.15:
            flagged.append(layer)
    if flagged:
        means = [layer["arc"]["volts"] for layer in flagged]
        commanded = sorted({layer["arc"]["cmd"]["volts"] for layer in flagged})
        every = "on every recorded layer" if len(flagged) == len(recorded) else \
            "on layers " + _spans(layer["layer"] for layer in flagged)
        out.append(f"Live mean voltage ({_spread((min(means), max(means)), 1)} V) differs by more than 15 % from the "
                   f"commanded {', '.join(_g(value) for value in commanded)} V {every}. Confirm on the welder whether "
                   "the commanded value is a trim/volts setting for this process mode and where voltage is sensed.")
    for key, label in (("wfs", "WFS"), ("voltage", "voltage")):
        if general[key].get("disagrees"):
            out.append(f"The nominal {label} is the job's ARCSET, which differs from what the recorder saw "
                       "commanded on the first weld layer; check which ARCSET the controller ran.")
    manual = [layer["layer"] for layer in layers if not layer["arc"] and layer["manual"]]
    if manual:
        out.append(f"Amperage/Voltage/Time for layer {_spans(manual)} are the run sheet's typed entries: the cell "
                   "recorder has no figures for those layers.")
    filled = [(", ".join(_TYPED_NAMES[key] for key in _TYPED if key in layer.get("typed", {})), layer["layer"])
              for layer in layers if layer["arc"] and layer.get("typed")]
    for text, where in _grouped(filled):
        out.append(f"{_layers_text(where)}: {text} — typed entry from the run sheet, because the recorder's own "
                   "figure is blank there (too few steady-arc samples for a mean).")
    measured = figures.get("measurements") or {}
    part = [(name, measured.get(f"{name}_mm")) for name in ("height", "width") if _finite(measured.get(f"{name}_mm"))]
    if part:
        out.append("At Finish the part measured " + " and ".join(
            f"{name} {_length(value, u)} {u['length']}" for name, value in part)
                   + " (the whole part, not one layer; the layer cells are the run sheet's per-layer entries).")
    survey = next((cycle.get("summary") or {} for cycle in reversed(record.get("cycles") or [])
                   if cycle.get("measurement_only") and cycle.get("status") == "imported"), {})
    final_height = survey.get("height_mean_mm")
    if _finite(final_height):
        out.append(f"Final automatic touch survey: height {_length(final_height, u)} {u['length']} above the "
                   f"first-layer weld surface, averaged over {survey.get('height_count', 0)} matched stations. "
                   "This is the whole-part height at those stations, not per-layer bead height.")
    if _finite(survey.get("mean_top_z_mm")):
        out.append(f"Final touched top Z: {_length(survey['mean_top_z_mm'], u)} {u['length']} in the exported "
                   "part frame (raw contacts; no next-layer correction).")
    unmeasured = [layer for layer in layers if layer["width_mm"] is None and layer["height_mm"] is None]
    if layers and len(unmeasured) == len(layers):
        out.append(f"Width and Height were not measured {'per layer ' if part or _finite(final_height) else ''}on this run; the cells are "
                   "left blank rather than estimated.")
    elif unmeasured:
        out.append(f"Width and Height were not measured on layer {_spans(layer['layer'] for layer in unmeasured)}; "
                   "those cells are left blank rather than estimated.")
    held = [reading for reading in figures["camera"] if reading["reading"].startswith("Hold ")]
    if held:
        out.append("Stage 2 cycles have no READ TEMP pauses: the camera releases each cycle's WAIT B060 hold. On "
                   "their last layers 'Temp before weld' is the hold ENTRY (the first valid camera reading after "
                   "the cycle job reached its WAIT B060 line) and 'Temp at READ TEMP 2' is the hold EXIT (the last "
                   "valid reading before the controller left it); the basis cells say so, and whether the touch "
                   "read reported a timeout (B078 from that cycle's recorded hold result; 'unknown' without it; "
                   "B078 = 0 is no timeout reported, not proof of a camera release). "
                   "They are one hold reading set, not a T-before/T-after pair.")

    out.extend(_stage2_evidence_notes(record))
    if figures["cycles"] and figures["camera"] and len(held) < len(figures["camera"]):
        gaps = [reading["s_after_arc_off"] for reading in figures["camera"]
                if reading["reading"].startswith("T-after") and _finite(reading.get("s_after_arc_off"))]
        has_cooling = any(layer["cooling"] for layer in layers)
        has_hold = any(_hold_note(reading) for reading in figures["camera"])
        if has_hold:
            line = ("For camera-hold cycles, 'Temp before weld' holds the first recorded WAIT frame and "
                    "'Temp at READ TEMP 2' holds the last recorded WAIT frame before an observed exit. "
                    "Both are post-weld whole-frame maxima, not the release gate's interpass ROI or proof of "
                    "automatic release. Pause-based cycles retain their READ TEMP 1/2 readings")
        else:
            line = ("'Temp before weld' is the camera's T-before at the cycle's READ TEMP 1 pause, after that cycle's "
                    "weld: the interpass temperature the next layer was welded onto. 'Temp at READ TEMP 2' is the "
                    "T-after reading")
        if gaps:
            line += f", {_spread((min(gaps), max(gaps)), 0)} s after arc off"
        line += " — it is NOT the form's +10/+30/+60 s cooling series"
        line += "." if has_cooling else ", which was not recorded; those columns are blank."
        if any(reading.get("after_from") == "recorder" for reading in figures["camera"]):
            boundary = "capture" if has_hold else "pause"
            line += (f" 's after arc off' counts from the arc recorder's last arc-on sample of the layer the {boundary} "
                     "follows where the reading carries no arc-off time of its own.")
        out.append(line)
    elif not figures["cycles"]:
        out.append("This run has no Auto cycles, so there is no READ TEMP 2 pause; those columns are blank. "
                   "'Temp before weld' is the run sheet's pre-weld temperature where one was recorded.")
    estimates = []
    for layer in layers:
        for key in ("temp_before", "temp_after"):
            reading = layer.get(key)
            label = reading_label(key, reading, pause_labels={"temp_before": "T-before", "temp_after": "T-after"})
            if _hold_note(reading):
                out.append(f"Layer {_name(layer)} {label}: {_hold_note(reading)}")
            if reading and reading.get("basis") == "estimate":
                estimates.append((f"layer {_name(layer)} {label}", reading))
        for mark, value in layer["cooling"].items():
            if value["estimate"]:
                estimates.append((f"layer {_name(layer)} {mark} s", value))
    if estimates:
        out.append(_estimate_note(estimates))
        if any(not _finite(reading.get("plus_minus_c")) for _where, reading in estimates):
            out.append(CURVE_NOTE)
    blanks = [reading for layer in layers for reading in (layer.get("temp_before"), layer.get("temp_after"))
              if reading and "reason" in reading and not _finite(reading.get("value_c"))]
    if blanks:
        out.append("'no reading' = no camera reading was filed for that pause (the job did not stop there while "
                   "the camera recorded, or the camera was in its 200–1200 °C range); the cells are blank.")
    for layer in layers:
        before = layer.get("temp_before")


        if before and not before.get("hold") and _finite(before.get("value_c")) \
                and _finite(before.get("s_after_arc_off")) and before["s_after_arc_off"] < HOT_CRATER_S:
            boundary = "capture" if _hold_note(before) else "pause"
            out.append(f"Layer {_name(layer)} T-before ({_text(before['value_c'], 0)} °C, "
                       f"{_text(before['s_after_arc_off'], 1)} s after arc off) is a hot-crater reading, not an "
                       f"interpass temperature: the {boundary} fell immediately after arc off.")
    if any((layer["arc"] or {}).get("arc_energy_j_mm") is not None for layer in layers):
        out.append(f"Arc energy = mean(V × I) of the steady samples / the pass table's travel speed; heat input "
                   f"applies an arc efficiency of {ARC_EFFICIENCY:g} and is an estimate.")
    if record.get("pass_attributions"):
        out.append("Recovered test-bead rows are labelled by physical layer and bead. Numeric layer references in "
                   "general data, notes and raw sections are report slots (0-based); the archived jobs and "
                   "pass tables are unchanged.")
        for item in record["pass_attributions"]:
            out.append(f"Report slot {item['layer']} (layer {item['physical_layer']} · bead {item['bead_label']}): "
                       f"native IR layer {item['native_layer']}, pass {item['pass']}; "
                       f"artifact SHA-256 {item['artifact_sha256']}.")
    elif any(layer["label"] for layer in layers):
        out.append("Bead-set rows are labelled by physical layer and bead (1-based, as the pass table prints them); "
                   "the raw sections keep the IR layer index (0-based).")
    for layer, count in sorted(figures.get("competing", {}).items()):
        out.append(f"Layer {layer}: the cell recorded more than one attempt for {count} of its passes and none is "
                   "selected, so those passes have no arc figures; choose the attempt on the run record page.")
    for problem, where in sorted(figures.get("lost", {}).items()):
        out.append(f"{_layers_text(where)}: {problem}.")
    if figures.get("merged"):
        out.append(f"{_layers_text(figures['merged'])}: the saved selection is part of an attempt that now folds in "
                   "recording gaps or arc-detect blips; the whole attempt is used.")
    for item in figures["unavailable"]:
        out.append(f"Cell run {(item['run_key'] or '?')[:8]} ({item['job'] or 'unknown job'}) gives no layer "
                   f"figures: {item['reason'].rstrip('.')}.")
    explained = set(figures.get("competing", {})) | {layer for where in figures.get("lost", {}).values()
                                                       for layer in where}
    no_figures = [layer["layer"] for layer in layers if not layer["arc"] and not layer["manual"]
                  and layer["layer"] not in explained]
    if no_figures:
        line = f"{_layers_text(no_figures)} {'has' if len(set(no_figures)) == 1 else 'have'} no arc figures"
        line += ": see the cell-run notes above" if figures["unavailable"] else ": no linked cell recording covers it"
        out.append(line + ".")
    missing = [key for key in ("gas", "gas_flow", "wire", "crater", "interpass", "wfs", "voltage", "travel",
                               "waveform", "ctwd", "machine", "weave") if general[key]["value"] is None]
    if missing:
        names = {"gas": "shielding gas", "gas_flow": "gas flow", "wire": "wire type/diameter",
                 "crater": "crater fill", "interpass": "nominal interpass", "wfs": "WFS", "voltage": "voltage",
                 "travel": "travel speed", "waveform": "waveform", "ctwd": "CTWD", "machine": "machine",
                 "weave": "weave"}
        listed = [names[key] for key in missing]
        text = listed[0] if len(listed) == 1 else ", ".join(listed[:-1]) + " and " + listed[-1]
        out.append(f"{text[0].upper()}{text[1:]} {'was' if len(listed) == 1 else 'were'} not captured by the "
                   "recorder, the exported job or the run setup; fill from the run sheet.")
    for problem in figures["problems"]:
        out.append(f"Could not read {problem}; figures that depend on it are blank.")
    if figures.get("oversize"):
        out.append(f"This log is larger than the run archive's single-file limit "
                   f"({runs.MAX_FILE_BYTES // (1024 * 1024)} MB), so it is NOT filed in the run folder and Finish "
                   "does not seal it; keep this download.")
    out.extend(width_notes(figures.get("width_observations") or [], units))
    return [f"{index}. {line}" for index, line in enumerate(out, 1)]


class _Writer:


    def __init__(self, buffer):
        self._writer = csv.writer(buffer, lineterminator="\r\n")

    def writerow(self, row):
        self._writer.writerow([_cell("" if value is None else str(value)) for value in row])

    def writerows(self, rows):
        for row in rows:
            self.writerow(row)


def record_source(detail: dict) -> dict:

    human = detail["record"].get("human_log")
    history = (detail.get("lifecycle") or {}).get("history_revision")
    return {"record_source": "human log" if human else "amended archive" if history else "run archive",
            "record_revision": detail.get("revision"), "history_revision": history}


def source_text(figures: dict) -> str:
    data = figures.get("record_source") or {}
    if not data:
        return ""
    text = f"Record source: {data['record_source']}."
    if data.get("record_revision"):
        text += f" Record revision: {data['record_revision']}."
    if data.get("history_revision"):
        text += f" Amendment revision: {data['history_revision']}."
    return text


def _raw_tables(figures):
    yield ("weld-by-layer", RAW_TITLES[0], BY_LAYER_FIELDS,
           (_by_layer_row(e) for e in figures.get("layers", []) if e["arc"]))
    camera = figures.get("camera") or []
    title = RAW_TITLE_HOLD if any(r["reading"].startswith("Hold ") for r in camera) else RAW_TITLES[1]
    yield "camera", title, CAMERA_FIELDS, (_camera_row(r) for r in camera)
    yield ("selected-samples", RAW_TITLES[2], SAMPLE_FIELDS,
           ([_sample_cell(s.get(k)) for k in SAMPLE_FIELDS] for s in figures.get("samples") or []))
    widths = width_rows(figures.get("width_observations") or [])
    if widths:
        yield ("width-surveys", "Experimental width surveys — raw station data (mm); voided rows excluded from use",
               list(widths[0]), ([_sample_cell(v) for v in row.values()] for row in widths))


FILED_FIELDS = ("scope", "reading", "value", "unit", "source", "timing_basis", "recorded_at")


def filed_readings(record):

    for row in record.get("layer_log") or []:
        scope = f"Layer {row['layer']}"
        if row.get("pass") is not None:
            scope += f", pass {row['pass']}"
        for key, label, unit in (("height_mm", "Height", "mm"), ("width_mm", "Width", "mm"),
                                 ("current_a", "Current", "A"), ("voltage_v", "Voltage", "V"),
                                 ("arc_time_s", "Arc time", "s")):
            if _finite(row.get(key)):
                source = row.get("height_source") if key == "height_mm" else None
                yield scope, label, row[key], unit, source or "Filed", "", row.get("at")
        if _finite(row.get("pre_weld")):
            yield (scope, "Pre-weld", row["pre_weld"], row.get("unit"), row.get("pre_weld_source") or "Filed",
                   "", row.get("pre_weld_at"))
        for mark, value in (row.get("readings") or {}).items():
            if _finite(value):
                meta = (row.get("reading_provenance") or {}).get(mark) or {}
                source = meta.get("source") or row.get("readings_source") or "Filed"
                basis = row.get("readings_basis") or "after parking"
                if basis == "arc_off" and source in ("camera", "estimate") and _moment(meta.get("arc_off_at")) is None:
                    basis = "arc-off unverified"
                yield scope, f"{mark} s mark", value, row.get("unit"), source, basis, meta.get("at")
    for obs in record.get("temperatures") or []:
        unit = obs.get("unit")
        original = unit in ("C", "F") and _finite(obs.get("value"))
        if obs.get("voided") or not (original or _finite(obs.get("value_c"))):
            continue
        scope = f"Cycle {obs['cycle']}" if obs.get("cycle") is not None else "Run"
        yield (scope, obs.get("stage") or "Temperature", obs["value"] if original else obs["value_c"],
               unit if original else "C", obs.get("source") or "Filed", "", obs.get("at"))
    for cycle in record.get("cycles") or []:
        if cycle.get("voided"):
            continue
        scope = f"Cycle {cycle['cycle']}"
        for key, basis in (("camera_timed", "pendant timed pause"), ("camera_cooling", "arc-off cooling")):
            for mark, obs in (cycle.get(key) or {}).items():
                if not isinstance(obs, dict) or obs.get("voided") or not _finite(obs.get("value_c")):
                    continue
                timing = basis
                if key == "camera_cooling" and _moment(obs.get("arc_off_at")) is None:
                    timing = "arc-off unverified"
                yield scope, f"{mark} s mark", obs["value_c"], "C", obs.get("source") or "Filed", timing, obs.get("at")
    for key in ("height_mm", "width_mm"):
        value = (record.get("measurements") or {}).get(key)
        if _finite(value):
            yield "Finished part", key.split("_")[0].capitalize(), value, "mm", "Filed", "", ""


def tables_zip(record, figures) -> bytes:

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        def write(name, fields, rows):
            info = zipfile.ZipInfo(name + ".csv")
            info.compress_type = zipfile.ZIP_DEFLATED
            with archive.open(info, "w") as stream, io.TextIOWrapper(stream, encoding="utf-8-sig", newline="") as text:
                writer = _Writer(text)
                writer.writerow(fields)
                writer.writerows(rows)

        provenance = figures.get("record_source") or {}
        keys = ("record_source", "record_revision", "history_revision")
        write("record", ("run", *keys), [(record["run"], *(provenance.get(k) for k in keys))])
        for name, _title, fields, rows in _raw_tables(figures):
            write(name, fields, rows)
        write("filed-readings", FILED_FIELDS, filed_readings(record))
        write("layer-coverage", ("layer", "label", "selected_attempts", "unselected_competing_passes"),
              ((e["layer"], e.get("label"), (e.get("arc") or {}).get("attempt_used"),
                (figures.get("competing") or {}).get(e["layer"], 0)) for e in figures.get("layers") or []))
    return output.getvalue()


def build(run_record: dict, figures: dict, *, units: str = "imperial") -> bytes:

    u = _units(units)
    general = figures["general"]
    zone = figures.get("zone") or DEFAULT_ZONE
    buffer = io.StringIO(newline="")
    writer = _Writer(buffer)
    run_id = run_record["run"]
    weld = run_id + (f" (part: {run_record['part']})" if run_record.get("part") else "")
    started = _moment(run_record.get("started_at"))
    writer.writerow([TITLE])
    writer.writerow(["Name", run_presentation.owner(run_record), "Date",
                     started.astimezone(_zone(zone)).date().isoformat() if started else "", "Weld #", weld])
    writer.writerow([f"Units: {units}"])
    provenance = source_text(figures)
    if provenance:
        writer.writerow([provenance])
    writer.writerow([])
    writer.writerow(["GENERAL DATA"])
    writer.writerows(_general_rows(general, u))
    writer.writerow([])
    writer.writerows(_weave_rows(general, u))
    writer.writerow([])
    first, columns = _layer_header(u)
    writer.writerow(first)
    writer.writerow(columns)
    for entry in figures["layers"]:
        writer.writerow(_layer_cells(entry, u))
    writer.writerow([])
    writer.writerow(["NOTES"])
    for line in notes(run_record, figures, units):
        writer.writerow([line])
    for _name, title, fields, rows in _raw_tables(figures):
        writer.writerow([])
        writer.writerow([title])
        writer.writerow(fields)
        writer.writerows(rows)
    observations = list(filed_readings(run_record))
    if observations:
        writer.writerow([])
        writer.writerow(["Filed observations in their recorded units"])
        writer.writerow(FILED_FIELDS)
        writer.writerows(observations)

    body = buffer.getvalue().encode("utf-8-sig")
    if len(body) > runs.MAX_FILE_BYTES and not figures.get("oversize"):
        return build(run_record, {**figures, "oversize": True}, units=units)
    return body


def _sample_cell(value) -> str:
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float):
        return _g(round(value, 3))
    return "" if value is None else str(value)


def _by_layer_row(entry: dict) -> list[str]:
    arc = entry["arc"]
    row = {"layer": entry["layer"], "label": entry["label"] or "", "cycle": entry.get("cycle"), "job": arc["job"],
           "arc_start": arc["arc_start"], "arc_end": arc["arc_end"], "arc_s": _text(arc["arc_s"], 1),
           "attempts": arc["attempts"], "attempt_used": arc["attempt_used"], "selection": arc["selection"],
           "coverage": arc["coverage"], "arcsrt_sha": arc.get("arcsrt_sha") or "", "wfs_unit": "in/min",
           "asf": "" if arc.get("asf") is None else arc["asf"], "steady_samples": arc["steady_samples"],
           "arc_power_w": _text(arc["arc_power_w"], 0), "travel_mm_min": _g(arc.get("travel_mm_min")),
           "arc_energy_j_mm": _text(arc["arc_energy_j_mm"], 0),
           f"heat_input_j_mm_eta{ARC_EFFICIENCY:g}": _text(arc["heat_input_j_mm"], 0)}
    for channel in ("amps", "volts", "wfs"):
        row[f"cmd_{channel}"] = _g(arc["cmd"].get(channel))
        row[f"cmd_{channel}_range"] = arc["cmd"].get(f"{channel}_range") or ""
    for channel in _CHANNELS:
        stats = (arc["fb"] or {}).get(channel) or {}
        for stat in ("mean", "sd", "p5", "p95"):
            row[f"fb_{channel}_{stat}"] = _text(stats.get(stat), 2)
    return ["" if row[key] is None else row[key] for key in BY_LAYER_FIELDS]


def _camera_row(reading: dict) -> list[str]:
    measured = _finite(reading.get("value_c")) and reading.get("basis") != "estimate"
    estimate = _finite(reading.get("value_c")) and reading.get("basis") == "estimate"
    note = reading.get("note") or ""
    if "reason" in reading and not _finite(reading.get("value_c")):
        note = reading["reason"]
    elif reading.get("basis") == "typed entry":
        note = ("typed entry; " + note).rstrip("; ")
    return [str(reading["layer"]), "" if reading.get("cycle") is None else str(reading["cycle"]),
            reading.get("job") or "", reading["reading"], _text(reading["value_c"], 1) if measured else "",
            reading.get("time") or "", _text(reading.get("s_after_arc_off"), 1), reading.get("range_c") or "", note,
            _text(reading["value_c"], 1) if estimate else "",
            _g(reading.get("plus_minus_c")) if estimate else "",
            "estimated" if estimate else "measured" if measured else "missing"]


def _jobs(root: Path, workspace: str, record: dict) -> tuple[list[dict], list[str]]:
    folder = runs._folder(root, workspace, record["run"])
    from . import pass_attribution
    pass_attribution.validate_files(root, workspace, record)
    jobs, problems = [], []
    for item in record.get("files") or []:
        name = item.get("name") or ""
        if item.get("kind") not in ("WELD-JOB", "CYCLE-JOB") or not name.endswith(".json"):
            continue
        try:
            sidecar = json.loads(safe_read(folder / name, runs.MAX_FILE_BYTES))
            job_name = name[:-len(".json")] + ".JBI"
            text = safe_read(folder / job_name, runs.MAX_FILE_BYTES).decode("latin-1") \
                if (folder / job_name).exists() else ""
            table = (sidecar.get("passes") or {}).get("json") if isinstance(sidecar.get("passes"), dict) else None
            rows = None
            if table and runs.valid_file_name(record["run"], table):
                rows = json.loads(safe_read(folder / table, runs.MAX_FILE_BYTES)).get("passes")
        except (OSError, ValueError, AttributeError) as exc:
            problems.append(f"{name} ({type(exc).__name__})")
            continue
        inner = _JOB_NAME.search(text)
        if isinstance(rows, list):
            artifact = next((file.get("sha256") for file in record.get("files", [])
                             if file.get("name") == job_name), None)
            rows = pass_attribution.project(root, workspace, record, artifact, rows)
        jobs.append({"name": job_name, "job_name": inner[1] if inner else (sidecar.get("job") or None),
                     "kind": item["kind"], "sidecar": sidecar,
                     "passes": rows if isinstance(rows, list) else None, "arcset": _parse_arcset(text)})
    return jobs, problems


def _cell_beads(root: Path, actor: str, record: dict, *, owners=None, evidence=None,
                tables=None) -> tuple[list[dict], list[dict]]:


    from . import run_drafts
    run_id = record["run"]
    if evidence is None:
        view = run_drafts.cell_view(root, actor, run_id, owners=owners, granular=True)
        evidence = {"candidates": view.get("layer_candidates") or {}, "selected": view.get("layers") or {},
                    "attempts": view.get("pass_attempts") or [], "cell_runs": view.get("cell_runs") or []}
        tables = shared.filed_tables(root, run_id, record)
    plan = shared._plan_index(tables or [])
    shared._attempt_plan(plan, evidence.get("attempts") or [])
    singles = shared._singles(plan)
    jobs = {item["run_key"]: item.get("job") for item in evidence.get("cell_runs") or []}
    arcsrt: dict[str, str | None] = {}
    beads = []
    for slot in shared._slots(record, plan):
        for bead in slot["beads"]:
            if bead["pass"] is None:
                continue
            choice = shared._choice(bead, evidence, singles, plan)
            chosen = choice["chosen"]
            row = shared._planned(plan, bead, chosen)
            entry = {"ir_layer": bead["ir_layer"], "pass": bead["pass"], "ordinal": bead["ordinal"],
                     "candidates": len(choice["candidates"]), "selected": choice["selected"], "attempt": None,
                     "problem": None, "merged": bool((chosen or {}).get("merged_selection"))}
            if chosen is not None and chosen.get("seq_from") is None:
                entry["problem"] = ("the saved selection names a whole recording, not one attempt; select the "
                                    "attempt again on the run record page")
            elif chosen is not None:
                run_key = chosen.get("run_key")
                source = (chosen.get("archive") or {}).get("run") or run_id
                try:
                    found = run_drafts.attempt_samples(root, source, run_key, chosen["seq_from"], chosen["seq_to"],
                                                       detail=True)
                    if run_key not in arcsrt:
                        sha = run_drafts.start_snapshot_sha(root, source, run_key, "CND/ARCSRT.CND")
                        arcsrt[run_key] = sha[:12] if sha else None
                except (OSError, LookupError, ValueError):
                    found = None
                if found is None:
                    entry["problem"] = "the selected attempt's recording is no longer available"
                elif not found["scales_recorded"]:
                    entry["problem"] = "the recording's channel scales are not recorded, so it has no engineering values"
                else:
                    entry["attempt"] = {
                        "run_key": run_key, "execution_id": chosen.get("execution_id"),

                        "job": chosen.get("job") or jobs.get(run_key),
                        "started_at": found["started_at"], "arcsrt_sha": arcsrt.get(run_key),
                        "coverage": chosen.get("coverage"), "travel_mm_min": row.get("travel_mm_min"),
                        "asf": row.get("asf"), "samples": found["samples"], "basis": chosen.get("basis")}
            beads.append(entry)
    cell_runs = []
    for item in evidence.get("cell_runs") or []:
        availability = item.get("layer_availability") or {}

        for part in availability.get("segments") or [availability]:
            cell_runs.append({"run_key": item.get("run_key"), "job": part.get("job") or item.get("job"),
                              "available": bool(part.get("available")), "reason": part.get("reason")})
    return beads, cell_runs


def _zone_name() -> str:
    return os.environ.get("WAAM_RUN_TZ", DEFAULT_ZONE) or DEFAULT_ZONE


def gather(root: Path, workspace: str, record: dict, *, actor: str, owners=None, measurements=None) -> dict:


    from . import cell_arc_log, touch_height
    record = touch_height.project(root, workspace, record)
    if measurements is not None:
        record = {**record, "measurements": measurements}
    jobs, problems = _jobs(root, workspace, record)
    try:
        beads, cell_runs = _cell_beads(root, actor, record, owners=owners)
    except cell_arc_log.StoreUnavailable as exc:
        raise Unavailable("The cell's arc data can't be read right now.") from exc
    return figures_from(record, jobs=jobs, beads=beads, cell_runs=cell_runs, problems=problems, zone=_zone_name())


def gather_log(root: Path, actor: str, identity: str, *, admin=False, owners=None,
               include_record_source=False) -> tuple[dict, dict]:


    from . import cell_arc_log, run_log_store
    try:
        detail, record, tables, evidence, _loader = shared._gather(root, actor, identity, admin=admin, owners=owners)
        jobs, problems = [], []
        for link in detail["record"].get("links") or []:
            if not link.get("active") or link.get("role") != "contributes":
                continue
            archive = run_log_store.get_run(root, actor, link["archive"]["run"], admin=admin)["record"]
            found, failed = _jobs(root, archive["workspace"], archive)
            jobs.extend(found)
            problems.extend(failed)
        beads, cell_runs = _cell_beads(root, actor, record, evidence=evidence, tables=tables)
    except cell_arc_log.StoreUnavailable as exc:
        raise Unavailable("The cell's arc data can't be read right now.") from exc
    figures = figures_from(record, jobs=jobs, beads=beads, cell_runs=cell_runs, problems=problems, zone=_zone_name())


    if include_record_source:
        figures["record_source"] = record_source(detail)
    return run_presentation.decorate(root, record), figures


def render(root: Path, workspace: str, record: dict, *, actor: str, units: str = "imperial", owners=None,
           measurements=None) -> bytes:
    figures = gather(root, workspace, record, actor=actor, owners=owners, measurements=measurements)
    return build(run_presentation.decorate(root, record), figures, units=units)


def file_name(run_id: str) -> str:

    return f"{run_id}_{SUFFIX}"


def download_name(run_id: str, units: str) -> str:

    return f"{run_id}_weld_data_log_{'in' if units == 'imperial' else 'mm'}.csv"


def file_copy(root: Path, workspace: str, record: dict, body: bytes) -> str:


    runs.put_derived(root, workspace, {SUFFIX: body}, run=record["run"])
    return file_name(record["run"])


def finish_files(root: Path, workspace: str, record: dict, *, actor: str, owners=None,
                 measurements=None) -> dict[str, bytes]:


    try:
        return {SUFFIX: render(root, workspace, record, actor=actor, owners=owners, measurements=measurements)}
    except Exception as exc:
        print(f"[waam] weld data log for {record.get('run')} not filed at Finish: {type(exc).__name__}: {exc}"[:400],
              file=sys.stderr, flush=True)
        return {}
