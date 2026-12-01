from __future__ import annotations

import bisect
from collections.abc import Mapping
import copy
import datetime as dt
import json
import math
import re
import threading
import time

from . import execution_evidence, interpass, run_log_store, runs, weld_evidence
from .job_archive import safe_read

ITEMS = ("plan", "arc", "thermal", "t_before", "t_after", "row", "size")
MISSING = {"plan": "no pass table", "arc": "no arc samples", "thermal": "no thermal trace",
           "t_before": "no T-before", "t_after": "no T-after", "row": "no log row", "size": "no height/width"}
ARC_EFFICIENCY = 0.8
AMBIENT_C = 25.0
MIN_ARC_SAMPLES = 10
STEADY_LEAD_S = 2.0
STEADY_TAIL_S = 1.0
MAX_SAMPLE_GAP_S = 1.0
STEADY_DEFINITION = "steady-v1"


INCOMPLETE_COVERAGE = "caveat"
_BLANKED = ("volts", "amps", "wfs", "arc_power_w", "arc_energy_j_mm", "heat_input_j_mm", "heat_input_kj_mm")
DWELL_WINDOW_S = 600.0
MAX_DWELL_WINDOW_S = 1800.0
SERIES_POINTS = 400
FIT_TIMES = (10, 20, 30, 45, 60, 90, 120, 180, 240, 300, 420, 600, 900, 1200, 1800)
_CHANNELS = ("volts", "amps", "wfs")
_DIGITS = {"volts": 3, "amps": 2, "wfs": 2}


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _round(value, digits=1):
    return None if value is None or not _finite(value) else round(float(value), digits)


def _percentile(ordered: list[float], fraction: float) -> float:
    position = (len(ordered) - 1) * fraction
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def stats(values) -> dict | None:

    values = [float(value) for value in values if _finite(value)]
    if not values:
        return None
    mean = math.fsum(values) / len(values)
    sd = math.sqrt(math.fsum((value - mean) ** 2 for value in values) / len(values))
    ordered = sorted(values)
    return {"mean": round(mean, 2), "sd": round(sd, 2), "p5": round(_percentile(ordered, .05), 2),
            "p95": round(_percentile(ordered, .95), 2)}


def _thin(points: list, limit: int = SERIES_POINTS) -> list:
    if len(points) <= limit:
        return points
    step = len(points) / limit
    return [points[int(index * step)] for index in range(limit - 1)] + [points[-1]]


def _moment(value) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=dt.timezone.utc)


def _at(started: str | None, seconds) -> str | None:
    moment = _moment(started)
    if moment is None or not _finite(seconds):
        return None
    return (moment + dt.timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _celsius(value, unit) -> float | None:
    if not _finite(value) or unit not in ("C", "F"):
        return None
    return (float(value) - 32.0) * 5.0 / 9.0 if unit == "F" else float(value)


_COVERAGE_RANK = {"complete": 0, "partial": 1, "unknown": 2}


def _coverage(passes: dict, coverage, period, complete) -> dict:

    found = []
    for key, samples in passes.items():
        given = coverage.get(key) if isinstance(coverage, Mapping) and "status" not in coverage else coverage
        if isinstance(given, Mapping):
            found.append(given)
            continue
        rows = [(sample[0], None, None, bool(sample[1]), *sample[2:5]) for sample in samples]
        summary = weld_evidence.summarize(rows, lambda row: "pass" if row[3] else None, (1.0, 1.0, 1.0),
                                          period=period, complete=complete).get("pass")
        if summary is not None:
            found.append(summary["coverage"])
    if not found:
        return {"status": "unknown", "sample_period_s": weld_evidence.cadence(period), "csv_complete": bool(complete),
                "reasons": ["No arc-on samples."]}
    status = max((item.get("status") or "unknown" for item in found), key=lambda name: _COVERAGE_RANK.get(name, 2))
    reasons = list(dict.fromkeys(reason for item in found for reason in item.get("reasons") or []))
    periods = {item.get("sample_period_s") for item in found}
    folded = {"status": status, "sample_period_s": periods.pop() if len(periods) == 1 else None,
              "csv_complete": bool(complete) if coverage is None else
              not any("Complete recording coverage" in reason for reason in reasons),
              "reasons": reasons}
    return execution_evidence.apply_fold(folded, found)


def _usable(sample) -> bool:
    return bool(sample[1]) and _finite(sample[0]) and all(_finite(value) for value in sample[2:5])


def _covered_s(samples, period) -> float:


    limit = 2 * period + 1e-9 if period is not None else MAX_SAMPLE_GAP_S + 1e-9
    return math.fsum(later[0] - earlier[0] for earlier, later in zip(samples, samples[1:])
                     if _usable(earlier) and _usable(later) and 0 < later[0] - earlier[0] <= limit)


def steady_figures(samples_by_pass, travel_mm_min, *, coverage=None, period=None, complete=False,
                   efficiency=ARC_EFFICIENCY, incomplete=None) -> dict:


    incomplete = INCOMPLETE_COVERAGE if incomplete is None else incomplete
    if incomplete not in ("caveat", "blank"):
        raise ValueError("incomplete must be 'caveat' or 'blank'")
    passes = dict(samples_by_pass) if isinstance(samples_by_pass, Mapping) else dict(enumerate(samples_by_pass))

    def period_for(key):
        given = coverage.get(key) if isinstance(coverage, Mapping) and "status" not in coverage else coverage
        return weld_evidence.cadence(given.get("sample_period_s") if isinstance(given, Mapping) else period)
    steady = []
    arc_samples, arc_s = 0, 0.0
    first = last = None
    for key, samples in passes.items():
        arc = [sample for sample in samples if sample[1] and _finite(sample[0])
               and all(_finite(value) for value in sample[2:5])]
        if not arc:
            continue
        arc_samples += len(arc)
        start, end = arc[0][0], arc[-1][0]
        first = start if first is None else min(first, start)
        last = end if last is None else max(last, end)
        arc_s += _covered_s(samples, period_for(key))
        steady.extend((key, sample) for sample in arc
                      if start + STEADY_LEAD_S <= sample[0] <= end - STEADY_TAIL_S)
    count = len(steady)
    columns = {name: [sample[2 + index] for _key, sample in steady] for index, name in enumerate(_CHANNELS)}
    commanded = [sample for _key, sample in steady if len(sample) >= 8]
    result = {"definition": STEADY_DEFINITION, "steady_samples": count, "arc_samples": arc_samples,
              "passes": sum(1 for samples in passes.values() if any(sample[1] for sample in samples)),
              "arc_s": round(arc_s, 3) if arc_samples else None,
              "first_s": first, "last_s": last,
              **{name: (round(math.fsum(columns[name]) / count, _DIGITS[name]) if count else None)
                 for name in _CHANNELS},
              "fb": {name: stats(columns[name]) for name in _CHANNELS},
              "cmd": {name: stats(sample[5 + index] for sample in commanded) for index, name in enumerate(_CHANNELS)}
              if commanded else None,
              "arc_power_w": None, "arc_energy_j_mm": None, "heat_input_j_mm": None, "heat_input_kj_mm": None,
              "heat_input_estimate": True, "efficiency": efficiency, "travel_mm_min": None,
              "travel_basis": "commanded (pass table)", "flags": [], "notes": []}
    if count:
        result["arc_power_w"] = round(math.fsum(sample[2] * sample[3] for _key, sample in steady) / count, 1)

    def travel_for(key):
        value = travel_mm_min.get(key) if isinstance(travel_mm_min, Mapping) else travel_mm_min
        return float(value) if _finite(value) and value > 0 else None

    speeds = {key: travel_for(key) for key in {key for key, _sample in steady}}
    known = {value for value in speeds.values() if value is not None}
    if len(known) == 1 and all(value is not None for value in speeds.values()):
        result["travel_mm_min"] = round(known.pop(), 1)
    if count < MIN_ARC_SAMPLES:
        result["flags"].append("few-steady-samples")
        if arc_samples:
            result["notes"].append(f"Fewer than {MIN_ARC_SAMPLES} steady arc samples: no arc energy or heat input.")
    elif not speeds or any(value is None for value in speeds.values()):
        result["flags"].append("no-travel")
        result["notes"].append("No commanded travel speed in the pass table: no arc energy or heat input.")
    else:
        energy = math.fsum(sample[2] * sample[3] / (speeds[key] / 60.0) for key, sample in steady) / count
        result["arc_energy_j_mm"] = round(energy, 1)
        result["heat_input_j_mm"] = round(efficiency * energy, 1)
        result["heat_input_kj_mm"] = round(efficiency * energy / 1000.0, 4)
    result["coverage"] = _coverage(passes, coverage, period, complete)
    result["coverage"]["handling"] = incomplete
    result["coverage_ok"] = result["coverage"]["status"] == "complete"
    result["blanked"] = False
    if result["coverage"].get("dropouts") and arc_samples:
        result["flags"].append("dropouts")
        if result["coverage"].get("excessive_gaps"):
            result["flags"].append("excessive-gaps")
    if not result["coverage_ok"] and arc_samples:
        result["flags"].append("coverage-" + result["coverage"]["status"])
        reasons = " ".join(result["coverage"]["reasons"])
        if incomplete == "blank":
            for name in _BLANKED:
                result[name] = None
            result["fb"] = {name: None for name in _CHANNELS}
            result["blanked"] = True
            result["flags"].append("blanked")
            result["notes"].append(f"WARNING: recording coverage is {result['coverage']['status']}: {reasons} "
                                   "The weld figures are withheld.")
        else:
            result["notes"].append(f"Recording coverage is {result['coverage']['status']}: {reasons} "
                                   "The figures are an estimate over the samples that were recorded.")
    return result


def _plan_index(tables: list[list[dict]]) -> dict:


    index = {}
    for rows in tables:
        rows = [row for row in rows or [] if isinstance(row, dict) and type(row.get("layer")) is int
                and row["layer"] >= 0]
        rank: dict[int, int] = {}
        for row in rows:
            rank[row["layer"]] = rank.get(row["layer"], 0) + 1

            ordinal = row.get("bead") if type(row.get("bead")) is int and row["bead"] > 0 else rank[row["layer"]]
            physical = row.get("physical_layer")
            physical = physical if type(physical) is int and physical > 0 else row["layer"] + 1
            region = row.get("region") if isinstance(row.get("region"), str) and row.get("region") else None
            bead_set = physical != row["layer"] + 1
            label = region or (str(row["layer"] + 1) if bead_set else str(row.get("bead_label") or ordinal))
            number = row.get("pass") if type(row.get("pass")) is int else None
            planned = {"pass": number, "travel_mm_min": row.get("travel_mm_min"), "dwell_s": row.get("dwell_s"),
                       "asf": row.get("asf")}
            earlier = index.get((row["layer"], ordinal)) or {"numbers": set(), "claims": set(), "by_artifact": {}}
            artifact = row.get("_artifact") if isinstance(row.get("_artifact"), str) else None
            index[(row["layer"], ordinal)] = {
                "physical_layer": physical, "bead_label": label, "ordinal": ordinal, **planned,
                "numbers": earlier["numbers"] | ({number} if number is not None else set()),
                "claims": earlier["claims"] | ({(artifact, number)} if artifact and number is not None else set()),
                "by_artifact": {**earlier["by_artifact"], **({artifact: planned} if artifact else {})}}
    return index


def _owner(plan: dict, item: dict):


    number, layer = item.get("pass"), item.get("ir_layer_index")
    claim = (item.get("artifact_id"), number)
    for key, row in plan.items():
        if claim in row["claims"]:
            return key
    named = sorted((row["pass"] != number, key[1], key) for key, row in plan.items()
                   if key[0] == layer and number in row["numbers"])
    return named[0][2] if named else None


def _planned(plan: dict, bead: dict, item=None) -> dict:


    row = plan.get((bead["ir_layer"], bead["ordinal"])) or {}
    own = (row.get("by_artifact") or {}).get((item or {}).get("artifact_id"))
    return own if own is not None else row


def _singles(plan: dict) -> set:

    layers = [layer for layer, _ordinal in plan]
    return {layer for layer in layers if layers.count(layer) == 1}


def _attempt_plan(plan: dict, attempts: list[dict]) -> None:


    seen = sorted({(item.get("ir_layer_index"), item.get("pass"), item.get("artifact_id")) for item in attempts
                   if type(item.get("ir_layer_index")) is int and type(item.get("pass")) is int},
                  key=lambda key: (key[0], key[1], str(key[2])))
    physical_of = {(item.get("ir_layer_index"), item.get("pass")): item.get("physical_layer") for item in attempts}
    labels = {(item.get("ir_layer_index"), item.get("pass")): item.get("bead_label") for item in attempts}
    for layer, number, artifact in seen:
        if _owner(plan, {"ir_layer_index": layer, "pass": number, "artifact_id": artifact}) is not None:
            continue
        used = {ordinal for other, ordinal in plan if other == layer}
        ordinal = next(n for n in range(1, len(used) + 2) if n not in used)
        physical = physical_of.get((layer, number))
        plan[(layer, ordinal)] = {
            "physical_layer": physical if type(physical) is int and physical > 0 else layer + 1,
            "bead_label": str(labels.get((layer, number)) or 1), "ordinal": ordinal, "pass": number,
            "travel_mm_min": None, "dwell_s": None, "asf": None, "numbers": {number},
            "claims": {(artifact, number)} if isinstance(artifact, str) else set(), "by_artifact": {}}


def _slots(record: dict, plan: dict) -> list[dict]:


    layers: dict[int, dict] = {}

    def add(physical, label, ir_layer, ordinal, number, planned):
        layer = layers.setdefault(physical, {"layer": physical, "beads": {}})
        bead = layer["beads"].setdefault((ir_layer, ordinal), {
            "key": f"{ir_layer}.{ordinal}", "bead": label, "ir_layer": ir_layer, "ordinal": ordinal,
            "pass": number, "planned": False})
        bead["planned"] = bead["planned"] or planned

    for (ir_layer, _ordinal), row in plan.items():
        add(row["physical_layer"], row["bead_label"], ir_layer, row["ordinal"], row["pass"], True)
    planned_ir = {ir for ir, _ in plan}
    extra = set()
    for row in runs.layer_log(record):
        if type(row.get("layer")) is int and row["layer"] >= 0 and row["layer"] not in planned_ir:
            if type(row.get("pass")) is int and row["pass"] > 0:
                add(row["layer"] + 1, str(row["pass"]), row["layer"], row["pass"], None, False)
            else:
                extra.add(row["layer"])
    for entry in record.get("cycle_entries") or []:
        if isinstance(entry, dict) and type(entry.get("layer")) is int and entry["layer"] not in planned_ir:
            extra.add(entry["layer"])
    for cycle in record.get("cycles") or []:
        span = cycle.get("layers") if isinstance(cycle, dict) else None
        if isinstance(span, list) and len(span) == 2 and all(type(v) is int and v >= 0 for v in span):
            extra.update(layer for layer in range(span[0], min(span[1], span[0] + 10_000) + 1)
                         if layer not in planned_ir)
    for ir_layer in extra:
        if not any(ir == ir_layer for physical in layers.values() for ir, _o in physical["beads"]):
            add(ir_layer + 1, "1", ir_layer, 1, None, False)
    ordered = []
    for physical in sorted(layers):
        beads = sorted(layers[physical]["beads"].values(), key=lambda bead: (bead["ir_layer"], bead["ordinal"]))
        labels = [bead["bead"] for bead in beads]
        for bead in beads:
            if labels.count(bead["bead"]) > 1:
                bead["bead"] = f"{bead['bead']} (IR layer {bead['ir_layer']})"
        ordered.append({"layer": physical, "beads": beads})
    return ordered


def _bead_set(slots) -> bool:
    return any(len({bead["ir_layer"] for bead in layer["beads"]}) > 1 for layer in slots)


def _slot_key(ir_layer, number) -> str:
    return str(ir_layer) if number is None else f"{ir_layer}:p{number}"


def _choice(bead: dict, evidence: dict, singles: set, plan=None) -> dict:


    if bead["pass"] is None:
        return {"candidates": [], "chosen": None, "selected": False, "competing": False}
    here = (bead["ir_layer"], bead["ordinal"])
    row = (plan or {}).get(here)
    numbers = sorted(row["numbers"]) if row and row.get("numbers") else [bead["pass"]]
    keys = [_slot_key(bead["ir_layer"], number) for number in numbers]
    if bead["ir_layer"] in singles:
        keys.append(_slot_key(bead["ir_layer"], None))

    def mine(item) -> bool:
        if item.get("pass") is None:
            return True
        if row is None:
            return item["pass"] == bead["pass"]
        return _owner(plan, {"ir_layer_index": bead["ir_layer"], **item}) == here
    candidates, seen = [], set()
    for key in keys:
        for item in (evidence.get("candidates") or {}).get(key, []):
            identity = (json.dumps(item.get("archive"), sort_keys=True), item.get("execution_id") or item.get("run_key"))
            if identity not in seen and mine(item):
                seen.add(identity)
                candidates.append(item)
    candidates.sort(key=lambda item: (item.get("started_at") or "", item.get("seq_from") or 0))
    saved = next((item for key in keys for item in [(evidence.get("selected") or {}).get(key)]
                  if isinstance(item, dict) and mine(item)), None)
    if saved is not None:
        return {"candidates": candidates, "chosen": saved, "selected": bool(saved.get("selected")),
                "competing": False}
    return {"candidates": candidates, "chosen": candidates[0] if len(candidates) == 1 else None,
            "selected": False, "competing": len(candidates) > 1}


def _attempt_public(item: dict) -> dict:
    keep = ("execution_id", "run_key", "started_at", "label", "seq_from", "seq_to", "elapsed_start_s",
            "elapsed_end_s", "evidence_sha256", "archive", "coverage", "arc_s", "covered_arc_s", "samples",
            "dropouts", "merged_selection", "basis")
    return {key: copy.deepcopy(item.get(key)) for key in keep if key in item}


def weld_figures(parts: list[dict], *, coverage_by_pass=None) -> dict:


    series = {"t": [], **{f"cmd_{name}": [] for name in _CHANNELS}, **{f"fb_{name}": [] for name in _CHANNELS},
              "bead_starts": []}
    clock = 0.0
    first = last = None
    passes, travel = {}, {}
    for part in parts:
        series["bead_starts"].append({"t": round(clock, 2), "bead": part["label"]})
        previous = None
        physical = []
        for sample in part["samples"]:
            t, on = sample[0], sample[1]
            delta = 0.0 if previous is None else min(MAX_SAMPLE_GAP_S, max(0.0, t - previous))
            previous = t
            physical.append((t, on, sample[5], sample[6], sample[7], sample[2], sample[3], sample[4]))
            if not on:
                continue
            clock += delta
            series["t"].append(round(clock, 2))
            for offset, name in enumerate(f"{side}_{channel}" for side in ("cmd", "fb") for channel in _CHANNELS):
                series[name].append(round(sample[2 + offset], 2))
            moment = _at(part.get("started_at"), t)
            first = first or moment
            last = moment or last
        passes[part["key"]] = physical
        travel[part["key"]] = part.get("travel")
    summary = steady_figures(passes, travel, coverage=coverage_by_pass)
    summary.update(samples=summary["arc_samples"], arc_start=first, arc_end=last)
    thinned = _thin(list(range(len(series["t"]))))
    shown = {name: [values[i] for i in thinned] if name != "bead_starts" else values
             for name, values in series.items()}
    return {"summary": summary, "series": shown}


def _value_at(times: list[float], values: list[float], wanted: float, tolerance: float = 5.0):
    position = bisect.bisect_left(times, wanted)
    best = None
    for index in (position - 1, position):
        if 0 <= index < len(times) and abs(times[index] - wanted) <= tolerance:
            if best is None or abs(times[index] - wanted) < abs(times[best] - wanted):
                best = index
    return None if best is None else values[best]


def _window(item: dict, attempts: list[dict]) -> dict | None:

    end = item.get("elapsed_end_s")
    if not _finite(end):
        return None
    following = [other["elapsed_start_s"] for other in attempts
                 if other.get("run_key") == item.get("run_key") and other.get("archive") == item.get("archive")
                 and _finite(other.get("elapsed_start_s")) and other["elapsed_start_s"] > end]
    until = min(following) if following else None
    span = min(until - end, MAX_DWELL_WINDOW_S) if until is not None else DWELL_WINDOW_S
    return {"from_s": float(end), "to_s": float(end) + span, "until": "next pass" if until is not None else "window"}


def windows(attempts: list[dict]) -> dict:

    found = {}
    for item in attempts:
        window = _window(item, attempts)
        if window is not None and item.get("execution_id"):
            found[item["execution_id"]] = {**window, "run_key": item.get("run_key")}
    return found


def trace(item: dict | None, attempts: list[dict], frames: list | None, marks=None) -> dict | None:


    if item is None:
        return None
    window = _window(item, attempts)
    if window is None:
        return None
    arc_off = window["from_s"]
    shown_marks = {}
    for mark, reading in (marks or {}).items():
        shown_marks[str(mark)] = None if not reading else {
            "max_c": reading.get("max_c"), "range": reading.get("range"), "settling": reading.get("settling"),
            "roi": reading.get("roi")}
    points = [(t - arc_off, value, flag) for t, value, flag in frames or [] if arc_off <= t <= window["to_s"]]
    shown = _thin(points)
    return {"run_key": item.get("run_key"), "execution_id": item.get("execution_id"),
            "arc_off_at": _at(item.get("started_at"), arc_off), "frames": len(points),
            "t": [round(t, 2) for t, _, _ in shown], "max_c": [round(v, 1) for _, v, _ in shown],
            "out_of_range": [index for index, (_, _, flag) in enumerate(shown) if flag in ("above", "below")],
            "marks": shown_marks, "window_s": round(window["to_s"] - arc_off, 1), "until": window["until"],
            "_all": points}


def _hold_marks(hold: dict, item: dict) -> dict:


    same = hold.get("run_key") == item.get("run_key") and _finite(item.get("elapsed_end_s"))

    def after(key):
        value = hold.get(key + "_t_s")
        return _round(value - item["elapsed_end_s"]) if same and _finite(value) else None
    return {"entered_s": after("entered"), "exited_s": after("exited"),
            "duration_s": hold.get("duration_s"), "ended_by": hold.get("ended_by"), "roi": hold.get("roi"),
            "roi_note": hold.get("roi_note"), "wait_line": hold.get("wait_line"),
            "entry_c": (hold.get("entry") or {}).get("value_c"), "exit_c": (hold.get("exit") or {}).get("value_c")}


def cooling_fit(series: dict, *, threshold_c=None, planned_s=None) -> dict:

    frames = series.pop("_all", None) or []
    times = [t for t, _, flag in frames if flag not in ("above", "below")]
    values = [v for _, v, flag in frames if flag not in ("above", "below")]
    readings = {}
    for wanted in FIT_TIMES:
        if wanted > series["window_s"]:
            break
        value = _value_at(times, values, wanted)
        mark = (series["marks"].get(str(wanted)) or {}) if str(wanted) in series["marks"] else {}
        if value is None and _finite(mark.get("max_c")) and mark.get("range") is None and not mark.get("settling"):
            value = mark["max_c"]
        if value is not None:
            readings[str(wanted)] = value
    result = {"threshold_c": threshold_c, "planned_dwell_s": planned_s, "fit": None, "fit_reason": None,
              "observed_crossing_s": None, "fitted_crossing_s": None}
    try:
        fitted = interpass.fit_decay([{"layer": None, "pass": None, "unit": "C", "readings": readings,
                                       "readings_basis": "arc_off"}], ambient_c=AMBIENT_C)
        row = fitted["used"][0]
        tau, t0 = row["tau_s"], row["t0_c"]
        curve_t = [10.0 + (series["window_s"] - 10.0) * index / 59 for index in range(60)] \
            if series["window_s"] > 10 else []
        result["fit"] = {"tau_s": round(tau, 1), "t0_c": round(t0, 1), "ambient_c": AMBIENT_C,
                         "rms_c": round(row["rms_c"], 2), "count": row["count"], "valid": fitted["valid"],
                         "basis": "camera frame max, 10 s after arc-off on", "estimate": True,
                         "curve": {"t": [round(t, 1) for t in curve_t],
                                   "c": [round(AMBIENT_C + (t0 - AMBIENT_C) * math.exp(-t / tau), 1)
                                         for t in curve_t]}}
    except (ValueError, ZeroDivisionError, OverflowError) as exc:
        result["fit_reason"] = str(exc).split(".")[0][:200]
    if _finite(threshold_c):
        peak = max(range(len(values)), key=values.__getitem__) if values else None
        if peak is not None:
            crossing = next((times[i] for i in range(peak, len(values)) if values[i] <= threshold_c), None)
            result["observed_crossing_s"] = _round(crossing)
        fit = result["fit"]
        if fit is not None:
            if fit["t0_c"] <= threshold_c:
                result["fitted_crossing_s"] = 0.0
            elif threshold_c - AMBIENT_C >= interpass.MIN_EXCESS_C:
                result["fitted_crossing_s"] = round(
                    fit["tau_s"] * math.log((fit["t0_c"] - AMBIENT_C) / (threshold_c - AMBIENT_C)), 1)
    return result


def _reading(item: dict | None, *, basis: str, cycle=None, seconds=None) -> dict | None:
    if not isinstance(item, dict):
        return None
    value_c = item.get("value_c")
    if not _finite(value_c):
        value_c = _celsius(item.get("value"), item.get("unit"))
    if value_c is None:
        return None
    source = item.get("source") or "manual"
    after = seconds
    off, at = _moment(item.get("arc_off_at")), _moment(item.get("at"))
    if after is None and off is not None and at is not None:
        after = (at - off).total_seconds()
    case = item.get("range_case", item.get("case"))
    return {"value_c": round(float(value_c), 1), "value": item.get("value"), "unit": item.get("unit"),
            "source": source, "estimate": source == "estimate", "measured": source in ("camera", "manual"),
            "s_after_arc_off": _round(after), "range": f"case {case}" if case in (1, 2) else None,
            "note": item.get("note") or item.get("image_note") or "", "at": item.get("at"), "cycle": cycle,
            "image": item.get("image"), "basis": basis,
            "plus_minus_c": item.get("plus_minus_c"), "calibration": item.get("calibration")}


def _cycle_for(record: dict, ir_layer: int) -> dict | None:
    for cycle in record.get("cycles") or []:
        span = cycle.get("layers") if isinstance(cycle, dict) else None
        if (isinstance(span, list) and len(span) == 2 and all(type(v) is int for v in span)
                and span[0] <= ir_layer <= span[1]):
            return cycle
    return None


def _row(record: dict, ir_layer: int, ordinal=None) -> dict | None:
    rows = [row for row in runs.layer_log(record) if row.get("layer") == ir_layer]
    exact = [row for row in rows if row.get("pass") == ordinal]
    whole = [row for row in rows if row.get("pass") is None]
    return (exact or whole or [None])[-1]


def _stage2_cycle(record: dict, cycle: dict) -> bool:

    from . import stage2, stage2_chain
    try:
        plan = stage2_chain.plan(record)
        return (plan is not None and type(cycle.get("cycle")) is int and 1 <= cycle["cycle"] <= plan["count"]
                and cycle.get("job") == stage2.cycle_job_name(plan["first"], cycle["cycle"]))
    except ValueError:
        return False


def _hold(hold: dict | None, cycle) -> dict | None:

    from . import interpass_camera
    if not isinstance(hold, dict):
        return None
    return {**{key: hold.get(key) for key in ("job", "wait_line", "fallback_s", "run_key", "roi", "roi_note",
                                              "entered_at", "entered_after", "exited_at", "entered_t_s",
                                              "exited_t_s", "duration_s", "exit_observed", "ended_by",
                                              "b078_source", "valid_frames", "visits")},
            "entry": _reading(hold.get("entry"), basis="stage2 hold", cycle=cycle),
            "exit": _reading(hold.get("exit"), basis="stage2 hold", cycle=cycle),
            "labels": dict(interpass_camera.HOLD_LABELS)}


def _rearms(value) -> list[dict]:

    return [{key: item.get(key) for key in ("cause", "reason", "at", "requested_by", "attested_by",
                                            "release_confirmed_by")}
            for item in (value if isinstance(value, list) else []) if isinstance(item, dict)][:8]


def interpass_readings(record: dict, ir_layer: int, *, last_ir: int | None, label_for=None) -> dict:


    label_for = label_for or (lambda layer: f"layer {layer + 1}")
    cycle = _cycle_for(record, ir_layer)
    if cycle is not None:
        number = cycle.get("cycle")
        name = f"C{number:02d}" if type(number) is int else "this cycle"
        if ir_layer != cycle["layers"][1]:
            return {"basis": "cycle", "cycle": number, "expected": False, "t_before": None, "t_after": None,
                    "why": f"Within cycle {name}: its readings follow {label_for(cycle['layers'][1])}."}
        if _stage2_cycle(record, cycle) and (isinstance(cycle.get("camera_hold"), dict)
                                             or not any(cycle.get(key) for key in ("t_before", "t_after"))):


            from . import stage2_evidence
            hold = _hold(cycle.get("camera_hold"), number)
            return {"basis": "stage2-hold", "cycle": number, "expected": True, "t_before": None, "t_after": None,
                    "hold": hold, "interpass_s": cycle.get("interpass_s"),

                    "evidence": stage2_evidence.compact(cycle.get("stage2_evidence")),
                    "disagreements": stage2_evidence.disagreement(cycle),

                    "rearms": _rearms(cycle.get("stage2_rearms")),
                    "why": None if hold else (f"Stage 2 cycle {name}: its camera hold readings are filed once the "
                                              "master's recording has arrived and been attributed.")}
        before = interpass._pick_cycle_reading(record, cycle, "t_before", "before-interpass")
        after = interpass._pick_cycle_reading(record, cycle, "t_after", "after-interpass")
        return {"basis": "cycle", "cycle": number, "expected": True,
                "t_before": _reading(before, basis="cycle", cycle=number),
                "t_after": _reading(after, basis="cycle", cycle=number), "why": None,
                "interpass_s": cycle.get("interpass_s")}
    row = _row(record, ir_layer)
    before = None
    if row and isinstance(row.get("readings"), dict) and row["readings"]:
        timed = sorted(((float(key), value) for key, value in row["readings"].items()
                        if re.fullmatch(r"\d+(\.\d+)?", str(key)) and _finite(value)), key=lambda pair: pair[0])
        if timed:
            seconds, value = timed[0]
            provenance = (row.get("reading_provenance") or {}).get(str(int(seconds)) if seconds.is_integer()
                                                                    else str(seconds)) or {}
            basis_seconds = seconds if row.get("readings_basis") == "arc_off" else None
            before = _reading({**provenance, "value": value, "unit": row.get("unit")}, basis="layer row",
                              seconds=basis_seconds)
    following = _row(record, ir_layer + 1)
    after = None
    if following and _finite(following.get("pre_weld")):
        after = _reading({**(following.get("pre_weld_provenance") or {}), "value": following["pre_weld"],
                          "unit": following.get("unit")}, basis="next layer row")
    return {"basis": "layer row", "cycle": None, "expected": True, "t_before": before, "t_after": after,
            "why": None, "last": last_ir is not None and ir_layer >= last_ir}


def _combine(states: list[str]) -> str:
    wanted = [state for state in states if state != "na"]
    if not wanted:
        return "na"
    if all(state == "ok" for state in wanted):
        return "ok"
    if all(state == "missing" for state in wanted):
        return "missing"
    return "partial"


def _status(items: dict) -> str:
    expected = {key: value for key, value in items.items() if value != "na"}
    evidence = [value for key, value in expected.items() if key != "plan"]
    if expected and all(value == "ok" for value in expected.values()):
        return "recorded"
    if not evidence or all(value == "missing" for value in evidence):
        return "missing"
    return "partial"


def _missing(items: dict, *, competing=False) -> list[str]:
    named = []
    for key in ITEMS:
        if key == "arc" and competing and items.get(key) == "partial":
            named.append("competing attempts: none selected")
        elif items.get(key) == "missing":
            named.append(MISSING[key])
        elif items.get(key) == "partial":
            named.append("partial " + MISSING[key].removeprefix("no "))
    return named


class _NoLoader:


    def samples(self, item):
        return None

    def frames(self, item, from_s, to_s):
        return []


def build(record: dict, tables: list[list[dict]], evidence: dict, *, layer=None, bead=None, ir_layer=None,
          pass_=None, attempt=None, threshold_c=None, loader=None) -> dict:


    loader = loader or _NoLoader()
    wanted_layer, wanted_bead = layer, bead
    plan = _plan_index(tables)
    all_attempts = list(evidence.get("attempts") or [])
    _attempt_plan(plan, all_attempts)
    slots = _slots(record, plan)
    bead_set = _bead_set(slots)
    singles = _singles(plan)
    last_ir = max((bead["ir_layer"] for slot in slots for bead in slot["beads"]), default=None)
    auto = bool(record.get("cycles"))
    thermal_index = evidence.get("thermal") or {}
    entries = {}
    for entry in record.get("cycle_entries") or []:
        if isinstance(entry, dict):
            entries.setdefault(entry.get("layer"), []).append(entry)
    order = [(slot, bead) for slot in slots for bead in slot["beads"]]
    last_in_ir = {}
    for _slot, bead in order:
        last_in_ir[bead["ir_layer"]] = bead["ordinal"]
    physical_of = {}
    for slot, bead in order:
        multi = len(slot["beads"]) > 1
        physical_of.setdefault(bead["ir_layer"], f"layer {slot['layer']}" + (f" · bead {bead['bead']}" if multi else ""))

    def label_for(ir):
        return physical_of.get(ir, f"layer {ir + 1}")

    choices = {(bead["ir_layer"], bead["ordinal"]): _choice(bead, evidence, singles, plan) for _slot, bead in order}

    def bead_items(bead) -> dict:
        choice = choices[(bead["ir_layer"], bead["ordinal"])]
        chosen = choice["chosen"]
        ends_ir = last_in_ir[bead["ir_layer"]] == bead["ordinal"]
        thermal = "na"
        if ends_ir:
            seen = thermal_index.get((chosen or {}).get("execution_id")) or {}
            thermal = "ok" if (seen.get("frames") or 0) >= 2 or any((seen.get("marks") or {}).values()) else "missing"
        readings = interpass_readings(record, bead["ir_layer"], last_ir=last_ir, label_for=label_for) \
            if ends_ir else None
        row = _row(record, bead["ir_layer"], None if bead_set else bead["ordinal"])
        if readings is None or not readings["expected"] or readings["basis"] == "stage2-hold":
            t_before = t_after = "na"
        else:
            t_before = "ok" if readings["t_before"] else "missing"
            t_after = "ok" if readings["t_after"] else ("na" if readings.get("last") else "missing")
        sized = [row is not None and _finite(row.get(name)) for name in ("height_mm", "width_mm")]
        if ends_ir and any(_finite((entry.get("touch_height") or {}).get("height_mm"))
                           for entry in entries.get(bead["ir_layer"], [])):
            sized[0] = True
        arc = "ok" if chosen else "partial" if choice["competing"] else "missing"
        return {"plan": "ok" if bead["planned"] else "missing", "arc": arc, "thermal": thermal,
                "t_before": t_before, "t_after": t_after, "row": "ok" if row is not None else "missing",
                "size": "ok" if all(sized) else "partial" if any(sized) else "missing"}

    def entry_for(slot, bead) -> dict:
        return {"layer": bead["ir_layer"], "pass": None if bead_set or len(slot["beads"]) < 2 else bead["ordinal"]}

    def auto_state(ir_layers) -> dict | None:
        mine = [entry for ir in ir_layers for entry in entries.get(ir, [])]
        if not mine:
            return None
        latest = max(mine, key=lambda entry: entry.get("cycle") or 0)
        return {"status": "open" if any(entry.get("status") == "open" for entry in mine) else "recorded",
                "cycle": latest.get("cycle")}

    listing = []
    for slot in slots:
        beads = []
        for bead in slot["beads"]:
            items = bead_items(bead)
            choice = choices[(bead["ir_layer"], bead["ordinal"])]
            beads.append({"key": bead["key"], "bead": bead["bead"], "label": f"layer {slot['layer']} · bead {bead['bead']}",
                          "ir_layer": bead["ir_layer"], "status": _status(items), "items": items,
                          "missing": _missing(items, competing=choice["competing"]), "entry": entry_for(slot, bead),
                          "attempts": len(choice["candidates"]), "selected": choice["selected"],
                          "competing": choice["competing"]})
        items = {key: _combine([item["items"][key] for item in beads]) for key in ITEMS}
        multi = len(beads) > 1
        competing = any(item["competing"] for item in beads)
        listing.append({"layer": slot["layer"], "label": f"layer {slot['layer']}", "status": _status(items),
                        "items": items, "missing": _missing(items, competing=competing),
                        "entry": {"layer": slot["beads"][0]["ir_layer"], "pass": None},
                        "ir_layers": sorted({bead["ir_layer"] for bead in slot["beads"]}),
                        "auto": auto_state({bead["ir_layer"] for bead in slot["beads"]}),
                        "attempts": sum(item["attempts"] for item in beads), "competing": competing,
                        "selected_attempts": sum(1 for item in beads if item["selected"]),
                        "beads": beads if multi else []})
    selected = _select(listing, layer=wanted_layer, bead=wanted_bead, ir_layer=ir_layer, pass_=pass_)
    answer = {"run": record.get("run"), "log_id": record.get("log_id"), "name": record.get("name"),
              "status": record.get("status"), "auto": auto, "bead_set": bead_set, "layers": listing,
              "selected": None, "note": evidence.get("note"), "definitions": {
                  "efficiency": ARC_EFFICIENCY, "ambient_c": AMBIENT_C, "min_arc_samples": MIN_ARC_SAMPLES,
                  "steady_lead_s": STEADY_LEAD_S, "steady_tail_s": STEADY_TAIL_S, "steady": STEADY_DEFINITION,
                  "items": MISSING},
              "cell_runs": [{key: run.get(key) for key in ("run_key", "job", "started_at", "archive", "role")}
                            | {"available": (run.get("layer_availability") or {}).get("available"),
                               "reason": (run.get("layer_availability") or {}).get("reason"),
                               "caveat": (run.get("layer_availability") or {}).get("caveat")}
                            for run in evidence.get("cell_runs") or []]}


    answer["width_observations"] = copy.deepcopy(record.get("width_observations") or [])
    answer["width_recordings"] = copy.deepcopy(evidence.get("width_recordings") or [])
    if selected is not None:
        answer["selected"] = _detail(record, slots, plan, selected, listing, choices, all_attempts, thermal_index,
                                     loader, threshold_c=threshold_c, last_ir=last_ir, bead_set=bead_set,
                                     entries=entries, attempt=attempt, label_for=label_for)
    return answer


def _select(listing, *, layer, bead, ir_layer, pass_):
    if not listing:
        return None
    if ir_layer is not None:
        for item in listing:
            if ir_layer in item["ir_layers"]:
                if item["beads"] and (len(item["ir_layers"]) > 1 or pass_ is not None):
                    for candidate in item["beads"]:
                        if candidate["ir_layer"] == ir_layer and (len(item["ir_layers"]) > 1
                                                                  or candidate["entry"]["pass"] == pass_):
                            return item["layer"], candidate["key"]
                return item["layer"], None
    if layer is not None:
        for item in listing:
            if item["layer"] == layer:
                if bead not in (None, "", "all") and any(candidate["key"] == bead for candidate in item["beads"]):
                    return item["layer"], bead
                return item["layer"], None
    preferred = next((item for item in listing if (item["auto"] or {}).get("status") == "open"), None) \
        or next((item for item in listing if item["status"] != "recorded"), None) or listing[0]
    return preferred["layer"], None


def _detail(record, slots, plan, selected, listing, choices, all_attempts, thermal_index, loader, *, threshold_c,
            last_ir, bead_set, entries, attempt, label_for) -> dict:
    physical, bead_key = selected
    slot = next(item for item in slots if item["layer"] == physical)
    shown = next(item for item in listing if item["layer"] == physical)
    beads = [bead for bead in slot["beads"] if bead_key is None or bead["key"] == bead_key]
    competing, preview = [], None
    parts, coverage, used = [], {}, []
    notes = []
    for bead in beads:
        choice = choices[(bead["ir_layer"], bead["ordinal"])]
        chosen = choice["chosen"]
        if choice["competing"] or (bead_key is not None and len(choice["candidates"]) > 1):
            competing.append({"bead": bead["bead"], "key": bead["key"], "selected": choice["selected"],
                              "chosen": (chosen or {}).get("execution_id"),
                              "attempts": [_attempt_public(item) for item in choice["candidates"]]})
        if attempt is not None:
            found = next((item for item in choice["candidates"] if item.get("execution_id") == attempt), None)
            if found is not None:
                preview = chosen = found
        if chosen is None:
            continue
        if chosen.get("selected") and chosen.get("newer_evidence"):
            notes.append(f"{bead['bead']}: newer evidence exists for the selected attempt; the saved selection is shown.")
        if chosen.get("merged_selection"):
            notes.append(f"{bead['bead']}: the saved selection is part of an attempt that now folds in recording "
                         "gaps or arc-detect blips; the whole attempt is used.")
        if chosen.get("source_unavailable"):
            notes.append(f"{bead['bead']}: the selected attempt's recording is no longer available.")
        if chosen.get("basis") == "name-only":
            notes.append(f"{bead['bead']}: {execution_evidence.NAME_ONLY_CAVEAT}")
        if chosen.get("basis") == execution_evidence.STAGE2_UPLOAD:
            notes.append(f"{bead['bead']}: job {chosen.get('job')}: {execution_evidence.STAGE2_UPLOAD_QUALIFICATION}")
        if chosen.get("seq_from") is None:
            notes.append(f"{bead['bead']}: the saved selection names a whole recording, not one attempt; "
                         "select the attempt again to see its samples.")
        samples = loader.samples(chosen)
        if not samples:
            continue
        row = _planned(plan, bead, chosen)
        key = bead["key"]
        parts.append({"key": key, "label": bead["bead"], "samples": samples, "travel": row.get("travel_mm_min"),
                      "started_at": chosen.get("started_at")})
        if isinstance(chosen.get("coverage"), Mapping):
            coverage[key] = chosen["coverage"]
        used.append({**_attempt_public(chosen), "bead": bead["bead"], "selected": bool(chosen.get("selected")),
                     "preview": preview is not None and chosen is preview})
    weld = weld_figures(parts, coverage_by_pass=coverage or None)
    weld["summary"]["notes"][:0] = notes
    weld["attempts"] = used
    weld["competing"] = competing
    last = beads[-1]
    end_choice = choices[(last["ir_layer"], last["ordinal"])]
    end_item = preview if preview is not None and any(
        item is preview for item in end_choice["candidates"]) else end_choice["chosen"]
    thermal = None
    if end_item is not None:
        window = _window(end_item, all_attempts)
        frames = loader.frames(end_item, window["from_s"], window["to_s"]) if window else []
        series = trace(end_item, all_attempts, frames,
                       (thermal_index.get(end_item.get("execution_id")) or {}).get("marks"))
        readings = interpass_readings(record, last["ir_layer"], last_ir=last_ir, label_for=label_for)
        planned = readings.get("interpass_s") if readings.get("basis") in ("cycle", "stage2-hold") else (
            _planned(plan, last, end_item).get("dwell_s"))
        if series is not None:
            fitted = cooling_fit(series, threshold_c=threshold_c, planned_s=planned)
            thermal = {**series, **fitted}
            if readings.get("basis") == "stage2-hold" and readings.get("hold"):
                thermal["hold"] = _hold_marks(readings["hold"], end_item)
            flat = [(bead_item, slot_item) for slot_item in slots for bead_item in slot_item["beads"]]
            position = next(i for i, (bead_item, _) in enumerate(flat) if bead_item is last)
            for bead_item, slot_item in reversed(flat[:position]):
                earlier = choices[(bead_item["ir_layer"], bead_item["ordinal"])]["chosen"]
                if earlier is None:
                    continue
                span = _window(earlier, all_attempts)
                previous = trace(earlier, all_attempts, loader.frames(earlier, span["from_s"], span["to_s"])
                                 if span else [])
                if previous and previous["t"]:
                    previous.pop("_all", None)
                    multi = len(slot_item["beads"]) > 1
                    thermal["previous"] = {"label": f"layer {slot_item['layer']}" + (
                        f" · bead {bead_item['bead']}" if multi else ""), "t": previous["t"], "max_c": previous["max_c"]}
                break
    readings = interpass_readings(record, last["ir_layer"], last_ir=last_ir, label_for=label_for)
    ir_layers = sorted({bead["ir_layer"] for bead in beads})
    rows = [dict(row) for row in runs.layer_log(record) if row.get("layer") in ir_layers
            and (bead_key is None or bead_set or row.get("pass") in (None, beads[0]["ordinal"]))]
    cycles = {readings.get("cycle")} | {(_cycle_for(record, ir) or {}).get("cycle") for ir in ir_layers}
    cycles.discard(None)
    temperatures = [{key: item.get(key) for key in ("at", "value", "unit", "value_c", "stage", "source", "note",
                                                    "cycle", "image", "voided", "arc_off_at")}
                    for item in record.get("temperatures") or [] if isinstance(item, dict) and item.get("cycle") in cycles]
    attachments = [{"name": item["image"], "kind": "camera image", "stage": item.get("stage")}
                   for item in temperatures if item.get("image")]
    pattern = re.compile(rf"\blayer\s*{physical}\b", re.IGNORECASE)
    notes = [note for note in record.get("notes") or [] if isinstance(note, dict)
             and pattern.search(str(note.get("text") or ""))]
    chosen_bead = next((item for item in shown["beads"] if item["key"] == bead_key), None) if bead_key else None
    label = f"layer {physical}" + (f" · bead {chosen_bead['bead']}" if chosen_bead else "")
    chosen = chosen_bead or shown
    return {"layer": physical, "bead": bead_key, "label": label, "status": chosen["status"],
            "missing": chosen["missing"], "items": chosen["items"], "entry": chosen["entry"],
            "beads": [{"key": bead["key"], "bead": bead["bead"]} for bead in slot["beads"]]
            if len(slot["beads"]) > 1 else [],
            "weld": weld, "interpass": readings, "thermal": thermal,
            "entries": {"rows": rows, "auto": [entry for ir in ir_layers for entry in entries.get(ir, [])],
                        "temperatures": temperatures, "attachments": attachments, "notes": notes,
                        "width_observations": [copy.deepcopy(item) for item in record.get("width_observations") or []
                                               if item["layer"] in ir_layers]}}


def filed_tables(root, run_id: str, record: dict) -> list[list[dict]]:


    workspace = run_log_store.run_workspace(root, run_id)
    if workspace is None:
        return []
    folder = runs._folder(root, workspace, run_id)
    from . import pass_attribution
    pass_attribution.validate_files(root, workspace, record)
    files = [item for item in record.get("files") or [] if isinstance(item, dict) and isinstance(item.get("name"), str)]
    jobs = {item["name"][:-4]: item.get("sha256") for item in files if item["name"].upper().endswith(".JBI")}
    tables = []
    for item in files:
        name = item["name"]
        if item.get("kind") != "PASSES" or not name.endswith(".passes.json"):
            continue
        try:
            table = json.loads(safe_read(folder / name, runs.MAX_FILE_BYTES))
        except (OSError, ValueError):
            continue
        rows = table.get("passes") if isinstance(table, dict) else None
        if isinstance(rows, list):
            artifact = jobs.get(name[:-len(".passes.json")])
            artifact = artifact if isinstance(artifact, str) and re.fullmatch(r"[0-9a-f]{64}", artifact) else None
            rows = pass_attribution.project(root, workspace, record, artifact, rows)
            tables.append([{**row, "_artifact": artifact} if isinstance(row, dict) and artifact else row
                           for row in rows])
    return tables


_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()
_CACHE_BUILDING: dict = {}
CACHE_SECONDS = 60.0
CACHE_WAIT_SECONDS = 120.0
_CACHE_ENTRIES = 32


def _archive_evidence(root, actor: str, run_id: str, *, owners=None, now=None) -> tuple[dict, dict]:


    from . import run_drafts
    detail = run_log_store.get_run(root, actor, run_id)
    revision = (detail["revision"], (detail.get("lifecycle") or {}).get("history_revision"))
    key = (str(root), run_id, revision, run_drafts.cell_fingerprint(root, run_id))
    waited = False
    while True:
        moment = time.monotonic()
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
            if hit is not None and moment - hit[0] < CACHE_SECONDS:
                return copy.deepcopy(hit[1]), copy.deepcopy(hit[2])
            building = None if waited else _CACHE_BUILDING.get(key)
            if building is None:
                mine = _CACHE_BUILDING[key] = threading.Event()
                break


        building.wait(CACHE_WAIT_SECONDS)
        waited = True
    try:
        return _archive_compute(root, actor, run_id, key, moment, owners=owners, now=now)
    finally:
        with _CACHE_LOCK:
            if _CACHE_BUILDING.get(key) is mine:
                del _CACHE_BUILDING[key]
        mine.set()


def _archive_compute(root, actor, run_id, key, moment, *, owners, now):
    from . import run_drafts
    view = run_drafts.cell_view(root, actor, run_id, owners=owners, now=now, granular=True)
    thermal = run_drafts.thermal_windows(root, run_id, windows(view.get("pass_attempts") or []))
    detail = run_log_store.get_run(root, actor, run_id)
    revision = (detail["revision"], (detail.get("lifecycle") or {}).get("history_revision"))
    if revision != key[2] or run_drafts.cell_fingerprint(root, run_id) != key[3]:
        return view, thermal
    with _CACHE_LOCK:
        for stale in [name for name, value in _CACHE.items()
                      if name[:2] == key[:2] or moment - value[0] >= CACHE_SECONDS]:
            _CACHE.pop(stale, None)
        while len(_CACHE) >= _CACHE_ENTRIES:
            _CACHE.pop(min(_CACHE, key=lambda name: _CACHE[name][0]))
        _CACHE[key] = (moment, copy.deepcopy(view), copy.deepcopy(thermal))
    return view, thermal


def _gather(root, actor: str, identity: str, *, admin=False, owners=None, now=None):

    from . import human_log_compat, run_drafts
    if human_log_compat.enabled():
        service = human_log_compat.service_for(root, actor)
        revision = human_log_compat.resolve(service, actor, identity)
        detail = human_log_compat.detail(service, actor, revision, admin)
        archives = [link["archive"] for link in revision.record["data"]["links"]
                    if link["active"] and link["role"] == "contributes"]
        thermal = {}

        def view(root_, actor_, run_id, granular=True, **_ignored):
            source, found = _archive_evidence(root_, actor_, run_id, owners=owners, now=now)
            thermal.update(found)
            return source
        cell = human_log_compat.cell(root, actor, identity, view=view)
        evidence = {"candidates": cell["layer_candidates"], "selected": cell["layers"],
                    "attempts": cell.get("pass_attempts") or [], "thermal": thermal,
                    "cell_runs": [item for item in cell["cell_runs"] if item.get("role") == "contributes"],
                    "note": cell.get("layer_note")}
    else:
        detail = run_log_store.get_run(root, actor, identity, admin=admin)
        archives = [{"workspace": run_log_store.run_workspace(root, identity), "run": identity}]
        source, thermal = _archive_evidence(root, actor, identity, owners=owners, now=now)
        tag = archives[0]
        evidence = {"candidates": {slot: [{**item, "archive": tag} for item in items]
                                   for slot, items in source["layer_candidates"].items()},
                    "selected": {slot: {**item, "archive": tag} for slot, item in source["layers"].items()},
                    "attempts": [{**item, "archive": tag} for item in source.get("pass_attempts") or []],
                    "thermal": thermal, "cell_runs": source["cell_runs"], "note": source.get("layer_note")}
    human = detail["record"]
    record = dict(human)
    machine = {"cycles": [], "temperatures": [], "cycle_entries": [], "width_observations": []}
    tables, width_recordings, attributions = [], [], []
    for archive in archives:
        own_detail = detail if archive["run"] == human.get("run") and not human.get("human_log") else \
            run_log_store.get_run(root, actor, archive["run"], admin=admin)
        own = own_detail["record"]
        width_recordings.append(_width_recording(own_detail))
        from . import touch_height
        own = touch_height.project(root, archive["workspace"], own)
        from . import stage2_evidence
        own = stage2_evidence.project(root, archive["workspace"], own)


        own = {**own, "cycle_entries": [dict(item) for item in own.get("cycle_entries") or [] if isinstance(item, dict)]}
        runs.backfill_cycle_entries(own)
        for name in machine:
            machine[name].extend({**copy.deepcopy(item), "archive": dict(archive)} if name == "width_observations" else item
                                 for item in own.get(name) or [] if isinstance(item, dict))
        tables.extend(filed_tables(root, archive["run"], own))
        attributions.extend(copy.deepcopy(own.get("pass_attributions") or []))
    record.update(machine)
    if attributions:

        record["pass_attributions"] = attributions
    evidence["width_recordings"] = width_recordings
    if len(archives) > 1:
        evidence["note"] = " ".join(filter(None, [evidence.get("note"), f"{len(archives)} archives contribute to "
                                                  "this log; their cycles are shown together."]))
    return detail, record, tables, evidence, _Loader(root, run_drafts)


def _width_recording(detail):

    record, life = detail["record"], detail.get("lifecycle") or {}
    return {"run": record["run"], "workspace": record.get("workspace"), "revision": detail["revision"],
            "history_revision": life.get("history_revision"),
            "can_manage": detail.get("can_manage") is True and not life.get("deleted"),
            "plans": copy.deepcopy(record.get("width_plans") or []),
            "calibrations": copy.deepcopy(record.get("width_calibrations") or [])}


class _Loader:


    def __init__(self, root, run_drafts):
        self.root, self.run_drafts, self._samples = root, run_drafts, {}

    def samples(self, item):
        archive = item.get("archive") or {}
        key = (archive.get("run"), item.get("run_key"), item.get("seq_from"), item.get("seq_to"))
        if key not in self._samples:
            self._samples[key] = None
            if all(value is not None for value in key):
                try:
                    found = self.run_drafts.attempt_samples(self.root, key[0], key[1], key[2], key[3])
                except (OSError, LookupError, ValueError):
                    found = None
                if found is not None and found["scales_recorded"]:
                    self._samples[key] = found["samples"]
        return self._samples[key]

    def frames(self, item, from_s, to_s):
        archive = item.get("archive") or {}
        if not archive.get("run") or not item.get("run_key"):
            return []
        try:
            return self.run_drafts.frame_trace(self.root, archive["run"], item["run_key"], from_s, to_s)
        except (OSError, LookupError, ValueError):
            return []


def _whole(raw, label, low=0, high=runs.MAX_LOG_INDEX):
    if raw in (None, ""):
        return None
    if not isinstance(raw, str) or not raw.isdigit() or len(raw) > 9 or not low <= int(raw) <= high:
        raise ValueError(f"{label} must be a whole number")
    return int(raw)


def record_view(root, actor: str, run_id: str, query: dict, *, admin=False, owners=None, now=None) -> dict:


    first = {key: (query.get(key) or [""])[0]
             for key in ("layer", "bead", "ir_layer", "pass", "threshold_c", "attempt")}
    threshold = None
    if first["threshold_c"]:
        try:
            threshold = float(first["threshold_c"])
        except ValueError:
            threshold = math.nan
        if not math.isfinite(threshold) or not -40 <= threshold <= 1400:
            raise ValueError("threshold_c must be a temperature from -40 to 1400 °C")
    bead = first["bead"] or None
    if bead is not None and not re.fullmatch(r"[A-Za-z0-9 _.()-]{1,60}", bead):
        raise ValueError("invalid bead")
    attempt = first["attempt"] or None
    if attempt is not None and not re.fullmatch(r"recording:[0-9a-f]{8,64}:arc:\d{1,12}", attempt):
        raise ValueError("invalid attempt")
    detail, record, tables, evidence, loader = _gather(root, actor, run_id, admin=admin, owners=owners, now=now)
    answer = build(record, tables, evidence, layer=_whole(first["layer"], "layer", 1), bead=bead,
                   ir_layer=_whole(first["ir_layer"], "ir_layer"), pass_=_whole(first["pass"], "pass", 1),
                   attempt=attempt, threshold_c=threshold, loader=loader)
    answer["revision"] = detail["revision"]

    if not detail["record"].get("human_log"):
        answer["width_recording"] = _width_recording(detail)
    return answer
