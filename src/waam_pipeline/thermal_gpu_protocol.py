from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import re
import uuid

from .interpass import Profile, _passes
from .toolpath import Move, Toolpath

JOB_SCHEMA = "waam-thermal-gpu-job/1"
RESULT_SCHEMA = "waam-thermal-gpu-result/1"
HEALTH_SCHEMA = "waam-thermal-gpu-health/1"
MAX_JOB_BYTES = 4 * 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_MOVES = 20000
MAX_PASSES = 4000
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_ID = re.compile(r"[0-9a-f]{32}\Z")
_SOURCES = ("interpass.py", "thermal.py", "thermal_opencl.py", "toolpath.py", "thermal_gpu_protocol.py")
_JOB_KEYS = {"schema", "id", "request_digest", "source_fingerprint", "profile", "moves",
             "policy", "substrate_z_mm", "viz"}
_MOVE_KEYS = {"x", "y", "z", "feed", "deposit", "layer", "line_no"}
_METRICS = {"peak_interpass_c", "width_error_mm", "height_error_mm", "support_fraction",
            "support_reserve", "reasons"}
_REASONS = {"response_range", "support_coverage", "hot_support", "width_error", "height_error"}


def _pairs(pairs):
    answer = {}
    for key, value in pairs:
        if key in answer:
            raise ValueError("Duplicate JSON object key")
        answer[key] = value
    return answer


def _constant(value):
    raise ValueError("Nonfinite JSON number")


def _parse_integer(value):
    if len(value.lstrip("-")) > 18:
        raise ValueError("JSON integer exceeds its digit limit")
    return int(value)


def _finite_tree(value, depth=0):
    if depth > 24:
        raise ValueError("JSON nesting limit exceeded")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Nonfinite JSON number")
    if isinstance(value, dict):
        for child in value.values():
            _finite_tree(child, depth + 1)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _finite_tree(child, depth + 1)


def loads_json(body, *, limit=MAX_JOB_BYTES):
    if isinstance(body, str):
        body = body.encode("utf-8")
    if not isinstance(body, bytes) or len(body) > limit:
        raise ValueError("JSON body exceeds its byte limit")
    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant,
                           parse_int=_parse_integer)
        _finite_tree(value)
        return value
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Invalid JSON body") from exc


def dumps_json(value, *, limit=MAX_JOB_BYTES):
    try:
        _finite_tree(value)
        body = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                          allow_nan=False).encode("ascii")
    except (TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("Value cannot be encoded as bounded JSON") from exc
    if len(body) > limit:
        raise ValueError("JSON body exceeds its byte limit")
    return body


def source_fingerprint():

    digest = hashlib.sha256()
    root = Path(__file__).resolve().parent
    for name in _SOURCES:
        body = (root / name).read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        digest.update(name.encode("ascii") + b"\0" + len(body).to_bytes(8, "big") + body)
    return digest.hexdigest()


def job_digest(job):
    return hashlib.sha256(dumps_json({key: value for key, value in job.items()
                                     if key != "request_digest"})).hexdigest()


def _keys(value, expected, what):
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError(f"{what} has missing or unknown fields")


def _number(value, what, low=-1e12, high=1e12):
    try:
        finite = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(f"{what} must be finite numeric data")
    if not low <= value <= high:
        raise ValueError(f"{what} is outside its supported range")
    return value


def _integer(value, what, low=0, high=100000):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{what} must be a bounded integer")
    return value


def make_job(toolpath, profile, *, policy="adaptive", substrate_z_mm=0.0):
    if not isinstance(toolpath, Toolpath) or not isinstance(profile, Profile):
        raise ValueError("A Toolpath and Profile are required")
    if toolpath.unhandled:
        raise ValueError("A thermal worker job may not contain unhandled commands")
    job = {"schema": JOB_SCHEMA, "id": uuid.uuid4().hex, "source_fingerprint": source_fingerprint(),
           "profile": asdict(profile), "moves": [{key: getattr(move, key) for key in _MOVE_KEYS}
                                                   for move in toolpath.moves],
           "policy": policy, "substrate_z_mm": substrate_z_mm, "viz": False}
    job["request_digest"] = job_digest(job)

    job = loads_json(dumps_json(job))
    parse_job(job)
    return job


def parse_job(job):

    dumps_json(job)
    _keys(job, _JOB_KEYS, "Thermal job")
    if job["schema"] != JOB_SCHEMA or not isinstance(job["id"], str) or not _ID.fullmatch(job["id"]):
        raise ValueError("Unsupported thermal job schema or ID")
    for key in ("request_digest", "source_fingerprint"):
        if not isinstance(job[key], str) or not _HEX.fullmatch(job[key]):
            raise ValueError(f"Invalid {key}")
    if job["request_digest"] != job_digest(job):
        raise ValueError("Thermal request digest mismatch")
    if job["source_fingerprint"] != source_fingerprint():
        raise ValueError("Thermal model source fingerprint mismatch")
    if job["viz"] is not False:
        raise ValueError("The remote thermal worker currently requires viz=false")
    if job["policy"] not in ("adaptive", "continuous"):
        raise ValueError("Unsupported thermal cooling policy")
    substrate = _number(job["substrate_z_mm"], "Substrate plane", -1e6, 1e6)
    profile = Profile.from_dict(job["profile"])
    if profile.heat_model != "goldak":
        raise ValueError("The GPU worker accepts explicit Goldak profiles only")
    raw_moves = job["moves"]
    if not isinstance(raw_moves, list) or not 2 <= len(raw_moves) <= MAX_MOVES:
        raise ValueError("Thermal job exceeds its move count limit")
    moves = []
    for raw in raw_moves:
        _keys(raw, _MOVE_KEYS, "Thermal move")
        for key in ("x", "y", "z"):
            _number(raw[key], f"Move {key}", -1e6, 1e6)
        if raw["feed"] is not None:
            _number(raw["feed"], "Move feed", 1, 1e6)
        if type(raw["deposit"]) is not bool:
            raise ValueError("Move deposit must be boolean")
        _integer(raw["layer"], "Move layer", -100000, 100000)
        _integer(raw["line_no"], "Move source line", 0, 10**9)
        moves.append(Move(**raw))
    toolpath = Toolpath(moves)
    _passes(toolpath, profile)
    return {"toolpath": toolpath, "profile": profile, "policy": job["policy"],
            "substrate_z_mm": substrate}


def _metrics(row):
    _keys(row, _METRICS, "Thermal pass metrics")
    reasons = row["reasons"]
    if not isinstance(reasons, list) or len(reasons) > len(_REASONS) or any(
            not isinstance(value, str) or value not in _REASONS for value in reasons):
        raise ValueError("Invalid thermal failure reasons")
    _number(row["peak_interpass_c"], "Interpass temperature", -273.15, 5000)
    for key in _METRICS - {"reasons", "peak_interpass_c"}:
        if row[key] is not None:
            _number(row[key], key, 0, 1 if key == "support_fraction" else 1e12)


def validate_report(report, job):
    _finite_tree(report)
    keys = {"status", "policy", "substrate_z_mm", "planning_only", "profile", "passes", "heat",
            "total_passes", "completed_passes", "cooling_s", "elapsed_s", "viz", "limitations"}
    _keys(report, keys, "Thermal report")
    if report["planning_only"] is not True or report["viz"] is not None:
        raise ValueError("Remote output must be a planning report without visualization")
    if report["policy"] != job["policy"] or report["substrate_z_mm"] != job["substrate_z_mm"]:
        raise ValueError("Thermal report does not match the requested policy/plane")
    if dumps_json(report["profile"]) != dumps_json(job["profile"]):
        raise ValueError("Thermal report profile does not match its request")
    if not isinstance(report["limitations"], str) or not 1 <= len(report["limitations"]) <= 2000:
        raise ValueError("Thermal limitations are missing or too large")
    total = _integer(report["total_passes"], "Total passes", 1, MAX_PASSES)
    values = parse_job(job)
    expected_passes = _passes(values["toolpath"], values["profile"])
    if total != len(expected_passes):
        raise ValueError("Thermal total passes do not match the submitted toolpath")
    completed = _integer(report["completed_passes"], "Completed passes", 0, total)
    rows = report["passes"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= total:
        raise ValueError("Invalid thermal report pass count")
    for index, row in enumerate(rows):
        _keys(row, _METRICS | {"pass_index", "layer", "start_move", "end_move", "status", "start_s",
                              "duration_s", "pause_s", "trigger"}, "Thermal pass")
        if _integer(row["pass_index"], "Pass index", 0, MAX_PASSES) != index:
            raise ValueError("Thermal pass indices are not sequential")
        _integer(row["layer"], "Pass layer", -100000, 100000)
        start = _integer(row["start_move"], "Pass start", 1, len(job["moves"]) - 1)
        _integer(row["end_move"], "Pass end", start, len(job["moves"]) - 1)
        if row["status"] not in ("continue", "cool", "stop"):
            raise ValueError("Invalid thermal pass status")
        for key in ("start_s", "duration_s", "pause_s"):
            _number(row[key], key, 0, 86400)
        samples = expected_passes[index][0]
        if (row["layer"], row["start_move"], row["end_move"]) != (
                samples[0][4], samples[0][3], samples[-1][3]) or not math.isclose(
                    row["duration_s"], sum(sample[2] for sample in samples), rel_tol=1e-10, abs_tol=1e-8):
            raise ValueError("Thermal pass does not match the submitted toolpath")
        _metrics({key: row[key] for key in _METRICS})
        _metrics(row["trigger"])
    if completed != sum(row["status"] != "stop" for row in rows):
        raise ValueError("Thermal completion counter does not match pass statuses")
    complete = report["status"] == "complete"
    if report["status"] not in ("complete", "stopped") or (complete and completed != total) or (
            not complete and (rows[-1]["status"] != "stop" or completed != len(rows) - 1)):
        raise ValueError("Inconsistent thermal completion status")
    for key in ("cooling_s", "elapsed_s"):
        _number(report[key], key, 0, 86400)
    heat = report["heat"]
    _keys(heat, {"model", "cells", "steps", "trial_cell_steps", "trial_steps", "active_cells", "input_j",
                 "loss_j", "stored_j", "balance_error_j", "peak_material_c", "source_capture_min",
                 "source_capture_max"}, "Thermal heat diagnostics")
    if heat["model"] != "goldak_finite_volume":
        raise ValueError("Worker returned an unexpected thermal model")
    cells = _integer(heat["cells"], "Thermal cells", 1, 25000)
    steps = _integer(heat["steps"], "Thermal steps", 0, 100000)
    trials = _integer(heat["trial_steps"], "Trial steps", steps, 100000)
    if _integer(heat["trial_cell_steps"], "Trial cell steps", 0, 150000000) != trials * cells:
        raise ValueError("Inconsistent thermal trial work accounting")
    _integer(heat["active_cells"], "Active cells", 0, cells)
    for key in ("input_j", "loss_j", "stored_j", "balance_error_j", "peak_material_c"):
        _number(heat[key], key)
    for key in ("source_capture_min", "source_capture_max"):
        if heat[key] is not None:
            _number(heat[key], key, 0, 2)
    scale = max(1.0, abs(heat["input_j"]), abs(heat["stored_j"]))
    if abs(heat["stored_j"] + heat["loss_j"] - heat["input_j"] - heat["balance_error_j"]) > 1e-8 * scale:
        raise ValueError("Inconsistent thermal energy accounting")
    if abs(heat["balance_error_j"]) > 1e-8 * scale:
        raise ValueError("Thermal energy conservation exceeds its numerical tolerance")
    expected_input = values["profile"].net_power_w * sum(row["duration_s"] for row in rows
                                                        if row["status"] != "stop")
    if not math.isclose(heat["input_j"], expected_input, rel_tol=1e-8, abs_tol=1e-8):
        raise ValueError("Thermal absorbed energy does not match accepted pass durations")
    return report


def make_response(job, report, *, metadata=None):
    response = {"schema": RESULT_SCHEMA, "id": job["id"], "request_digest": job["request_digest"],
                "source_fingerprint": source_fingerprint(), "ok": True, "report": report,
                "worker": metadata or {}}
    response = loads_json(dumps_json(response, limit=MAX_RESPONSE_BYTES), limit=MAX_RESPONSE_BYTES)
    validate_response(response, job)
    return response


def validate_response(response, job):
    dumps_json(response, limit=MAX_RESPONSE_BYTES)
    _keys(response, {"schema", "id", "request_digest", "source_fingerprint", "ok", "report", "worker"},
          "Thermal worker response")
    if response["schema"] != RESULT_SCHEMA or response["ok"] is not True:
        raise ValueError("Unsupported thermal result schema/status")
    for key in ("id", "request_digest", "source_fingerprint"):
        if response[key] != job[key]:
            raise ValueError(f"Thermal result {key} does not match its request")
    worker = response["worker"]
    _keys(worker, {"backend", "device", "wait_mode", "elapsed_s"}, "GPU worker metadata")
    if worker.get("backend") != "opencl_fp64" or worker.get(
            "wait_mode") != "cooperative":
        raise ValueError("Worker did not identify cooperative FP64 GPU execution")
    device = worker.get("device")
    if not isinstance(device, dict) or device.get("is_gpu") is not True or device.get("fp64") is not True:
        raise ValueError("Worker did not identify an FP64 GPU")
    if not set(device) <= {"platform", "name", "vendor", "version", "driver_version", "is_gpu", "fp64",
                           "double_fp_config", "global_mem_bytes", "available", "compiler_available", "usable"}:
        raise ValueError("Unknown GPU device metadata field")
    _number(worker.get("elapsed_s"), "Worker duration", 0, 600)
    return validate_report(response["report"], job)
