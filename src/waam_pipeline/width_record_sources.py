from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import json
import math
import re

from . import cell_arc_log, var_dat, width_evidence
from .backends.jbi_read import read_jbi

CAPTURE_PATH = "HSES/WIDTH.json"
MAX_JOB_BYTES = 1024 * 1024
MAX_CAPTURE_BYTES = 256 * 1024
MAX_BUNDLE_BYTES = 25 * 1024 * 1024
_KEY = re.compile(r"[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")
_STATE_KEYS = {"at", "job", "line", "running", "play", "teach", "servo", "hold",
               "alarm", "error", "arc_on", "err_code"}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(body):
    return hashlib.sha256(body).hexdigest()


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate width capture field")
        result[key] = value
    return result


def _constant(_value):
    raise ValueError("Non-finite width capture number")


def _decode(body):
    if type(body) is not bytes or not 0 < len(body) <= MAX_CAPTURE_BYTES:
        raise ValueError("Width capture exceeds its bounded JSON contract")
    try:
        return json.loads(body, object_pairs_hook=_pairs, parse_constant=_constant)
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("Invalid width capture JSON") from exc


def _fields(value, keys, label):
    if type(value) is not dict or set(value) != keys:
        raise ValueError("Invalid width " + label + " fields")
    return value


def _time(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("Width capture needs an offset-aware timestamp")
    try:
        result = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Invalid width capture timestamp") from None
    if result.utcoffset() is None:
        raise ValueError("Width capture needs an offset-aware timestamp")
    return result.astimezone(dt.timezone.utc)


def _millisecond(value):
    value = _time(value)
    return value.replace(microsecond=value.microsecond // 1000 * 1000)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _state(value, *, job, end_line, boundary):
    _fields(value, _STATE_KEYS, "capture state")
    age = (boundary - _time(value["at"])).total_seconds()
    if (value["job"] != job or type(value["line"]) is not int or value["line"] != end_line
            or any(value[key] is not False for key in ("running", "teach", "hold", "alarm", "error", "arc_on"))
            or value["play"] is not True or value["servo"] is not True
            or type(value["err_code"]) is not int or value["err_code"] != 0
            or not 0 <= age < 3):
        raise ValueError("Width capture was not at a fresh, uninterrupted stopped END")


def _normalize(variables, count):


    parsed = var_dat.from_hses(variables)
    positions = {row.index: row for row in parsed.p}
    flags = {row.index: row.value for row in parsed.b}
    if set(positions) != set(range(81, 81 + count)) or set(flags) != set(range(61, 61 + count)):
        raise ValueError("Width capture does not contain exactly the planned position and flag ranges")
    lines = ['"UNUSED"'] * (81 + count)
    values = [0] * (61 + count)
    for offset in range(count):
        flag, row = flags[61 + offset], positions[81 + offset]
        if flag not in (0, 1):
            raise ValueError("Width contact flags must be zero or one")
        values[61 + offset] = flag
        if not flag:
            continue
        if row.data_type != 0 or row.axes[-2:] != (0, 0):
            raise ValueError("Width hits require RB1-only PULSE positions")
        lines[81 + offset] = ('"PULSE"0,0,0,000000000000000000000000,0,0,'
                              + ",".join(map(str, row.axes)))
    return ("//VAR\r\n///B\r\n" + ",".join(map(str, values)) + "\r\n///P\r\n"
            + "\r\n".join(lines) + "\r\n///BP\r\n").encode("ascii")


def verify_archive(*, recording, files, manifest, source_job, run_id, cycle, layer, calibration=None):


    if (type(source_job) is not bytes or not 0 < len(source_job) <= MAX_JOB_BYTES
            or not isinstance(manifest, dict)
            or width_evidence.digest(width_evidence.bind_job(manifest.get("plan"), source_job))
            != width_evidence.digest(manifest)):
        raise ValueError("Retained width export and source job differ")
    plan = manifest["plan"]
    if (plan["run_id"] != run_id or type(cycle) is not int or plan["cycle"] != cycle
            or type(layer) is not int or any(row["layer"] != layer for row in plan["stations"])):
        raise ValueError("Width plan belongs to a different run, cycle or layer")
    key, job = recording.get("run_key"), plan["job_name"]
    if (not isinstance(key, str) or _KEY.fullmatch(key) is None
            or recording.get("job") != job or recording.get("main_job") not in (None, job)
            or recording.get("runlog_run_id") not in (None, run_id)
            or recording.get("end_reason") != "stopped"):
        raise ValueError("Width source is not the exact completed cell recording")
    required = {("start", "JOB/" + job + ".JBI"), ("end", "JOB/" + job + ".JBI"),
                ("end", CAPTURE_PATH)}
    retained = {}
    sources = []
    for item in files:
        slot = (item.get("phase"), item.get("path"))
        if slot not in required or slot in retained or item.get("kind") != "snapshot":
            raise ValueError("Width archive membership is missing, duplicated or ambiguous")
        body, sha = item.get("body"), item.get("sha256")
        limit = MAX_CAPTURE_BYTES if slot[1] == CAPTURE_PATH else MAX_JOB_BYTES
        if (type(body) is not bytes or not 0 < len(body) <= limit
                or type(item.get("size")) is not int or item["size"] != len(body)
                or not isinstance(sha, str) or _SHA.fullmatch(sha) is None or _digest(body) != sha):
            raise ValueError("Retained width source failed its size or SHA-256 check")
        retained[slot] = body
        sources.append({key: item[key] for key in ("phase", "kind", "path", "sha256", "size")}
                       | {"base64": base64.b64encode(body).decode("ascii")})
    if set(retained) != required:
        raise ValueError("Width needs its new capture receipt and both retained controller jobs")
    if any(retained[(phase, "JOB/" + job + ".JBI")] != source_job for phase in ("start", "end")):
        raise ValueError("Width source and controller start/end bytes must be identical")
    raw = retained[("end", CAPTURE_PATH)]
    receipt = _decode(raw)
    _fields(receipt, {"schema", "binding", "execution", "capture", "vars", "sha256"}, "receipt")
    if (receipt["schema"] != "wire-width-capture/1"
            or receipt["sha256"] != _digest(_json({k: v for k, v in receipt.items() if k != "sha256"}))):
        raise ValueError("Width receipt schema or content digest differs")
    instructions = read_jbi(source_job.decode("ascii")).instructions
    entry = instructions.index("SET B061 0")
    end = len(instructions) - 1
    expected = {"run_key": key, "job": job, "job_sha256": manifest["job_sha256"],
                "plan_sha256": manifest["plan_sha256"], "entry_line": entry,
                "end_line": end, "pairs": len(plan["stations"])}
    if _json(receipt["binding"]) != _json(expected):
        raise ValueError("Width capture binding differs from the retained export")
    execution = _fields(receipt["execution"], {"boot_id", "interrupted_at", "started_at", "completed_at",
        "first_line", "last_line", "primary_observations", "max_observation_gap_s"}, "execution")
    started, completed = _time(execution["started_at"]), _time(execution["completed_at"])
    gap = execution["max_observation_gap_s"]
    if (not isinstance(execution["boot_id"], str) or _KEY.fullmatch(execution["boot_id"]) is None
            or not _integer(execution["first_line"], 0, entry)
            or not _integer(execution["last_line"], end, end)
            or not _integer(execution["primary_observations"], 2, 1_000_000)
            or type(gap) not in (int, float) or not math.isfinite(gap) or not 0 <= gap <= 2
            or not _time(execution["interrupted_at"]) <= started < completed
            or _millisecond(execution["started_at"]) != _millisecond(recording.get("started_at"))
            or _millisecond(execution["completed_at"]) != _millisecond(recording.get("ended_at"))):
        raise ValueError("Width execution entry, END, continuity or interruption proof is invalid")
    capture = _fields(receipt["capture"], {"started_at", "completed_at", "before", "after"}, "capture")
    cap_start, cap_end = _time(capture["started_at"]), _time(capture["completed_at"])
    if not completed <= cap_start <= cap_end or (cap_end - cap_start).total_seconds() > 60:
        raise ValueError("Width capture does not follow the completed execution")
    _state(capture["before"], job=job, end_line=end, boundary=cap_end)
    _state(capture["after"], job=job, end_line=end, boundary=cap_end)
    if not cap_start <= _time(capture["before"]["at"]) <= _time(capture["after"]["at"]) <= cap_end:
        raise ValueError("Width capture state falls outside capture or moves backwards")
    normalized = _normalize(receipt["vars"], 2 * len(plan["stations"]))
    provenance = {"run_id": run_id, "cycle": cycle, "job_name": job,
        "job_sha256": manifest["job_sha256"], "snapshot_sha256": _digest(normalized),
        "execution_id": key, "started_at": execution["started_at"],
        "completed_at": execution["completed_at"], "captured_at": capture["completed_at"],
        "association_verified": True}
    evidence = width_evidence.reduce_snapshot(manifest, source_job, normalized,
                                              provenance=provenance, calibration=calibration)
    evidence = json.loads(_json(evidence))
    summary = {"cycle": cycle, "layer": layer, "job_name": job, "execution_id": key,
        "plan_sha256": manifest["plan_sha256"], "calibration_id": None if calibration is None else calibration["id"],
        "calibration_sha256": evidence["calibration_sha256"], "review_only": True,
        "physically_qualified": False, "readings": copy.deepcopy(evidence["readings"]), "note": evidence["note"]}
    bundle = _json({"schema": "wire-width-record-bundle/1", "export": manifest,
        "source_job": {"sha256": manifest["job_sha256"], "base64": base64.b64encode(source_job).decode("ascii")},
        "recording": {k: recording.get(k) for k in ("run_key", "job", "main_job", "started_at", "ended_at", "end_reason", "runlog_run_id")},
        "sources": sorted(sources, key=lambda item: (item["phase"], item["path"])),
        "derived_width_only_var": {"sha256": _digest(normalized), "base64": base64.b64encode(normalized).decode("ascii")},
        "evidence": evidence, "summary": summary})
    if len(bundle) > MAX_BUNDLE_BYTES:
        raise ValueError("Width evidence bundle exceeds the retained-file limit")
    return {"bundle": bundle, "summary": summary, "evidence": evidence}


def collect(root, *, cell_run_key, manifest, source_job, run_id, cycle, layer, calibration=None):

    if not isinstance(cell_run_key, str) or _KEY.fullmatch(cell_run_key) is None:
        raise ValueError("Select an exact retained cell run key for width evidence")
    if not isinstance(manifest, dict) or type(source_job) is not bytes or not 0 < len(source_job) <= MAX_JOB_BYTES:
        raise ValueError("Retain the bounded width export manifest and exact source job")

    checked = width_evidence.bind_job(manifest.get("plan"), source_job)
    if width_evidence.digest(checked) != width_evidence.digest(manifest):
        raise ValueError("Width export manifest differs from its source")
    job_path = "JOB/" + checked["plan"]["job_name"] + ".JBI"
    with cell_arc_log._database(root, read_only=True) as connection:
        row = connection.execute("SELECT id, run_key, job, main_job, started_at, ended_at, end_reason, "
            "runlog_run_id FROM runs WHERE run_key = ?", (cell_run_key,)).fetchone()
        if row is None:
            raise ValueError("The selected width recording has not been archived")
        recording = dict(row)
        rows = connection.execute("SELECT rf.phase, rf.kind, rf.path, rf.sha256, f.size, f.content AS body "
            "FROM run_files rf JOIN files f ON f.sha256 = rf.sha256 WHERE rf.run_id = ? "
            "AND ((rf.path = ? AND rf.phase IN ('start', 'end')) OR (rf.path = ? AND rf.phase = 'end'))",
            (recording["id"], job_path, CAPTURE_PATH)).fetchall()
        files = [{**dict(item), "body": bytes(item["body"])} for item in rows]
    return verify_archive(recording=recording, files=files, manifest=manifest, source_job=source_job,
        run_id=run_id, cycle=cycle, layer=layer, calibration=calibration)
