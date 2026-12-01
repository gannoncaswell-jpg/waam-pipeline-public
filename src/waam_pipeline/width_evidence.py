from __future__ import annotations

from dataclasses import fields
from datetime import datetime
import hashlib
import json
import math
from numbers import Real
import re

import numpy as np

from . import cell_lc, pvar_map, var_dat, width_measurement as width
from .backends.jbi_read import read_jbi


def digest(value):

    raw = value if isinstance(value, bytes) else json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ValueError(f"Width evidence needs {name}")
    return value


def _sha(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError("Width evidence needs a lowercase SHA-256")
    return value


def _when(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Width evidence needs an ISO timestamp with timezone") from None
    if result.tzinfo is None:
        raise ValueError("Width evidence needs an ISO timestamp with timezone")
    return result


def stations_from_record(rows):

    if not isinstance(rows, list) or not 1 <= len(rows) <= width.MAX_PAIRS:
        raise ValueError("Width evidence needs 1 to 8 station pairs")
    stations = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != {f.name for f in fields(width.Station)}:
            raise ValueError("Width station fields do not match the plan schema")
        station = width.Station(**row)
        for key in ("layer", "pass_index", "left_p", "right_p", "left_b", "right_b"):
            if type(row[key]) is not int or row[key] < 0:
                raise ValueError("Width layer, pass and register identities must be integers")
        if (station.pass_index != 0 or type(station.arc_mm) not in (int, float)
                or not math.isfinite(station.arc_mm) or station.arc_mm < 0):
            raise ValueError("Width stations need a non-negative position on the single wall pass")
        if (station.left_p, station.right_p, station.left_b, station.right_b) != (
                width.POSITION_BASE + index * 2, width.POSITION_BASE + index * 2 + 1,
                width.FLAG_BASE + index * 2, width.FLAG_BASE + index * 2 + 1):
            raise ValueError("Width stations must use P081-P096 and B061-B076 in pair order")
        if stations and (station.layer != stations[0].layer or station.arc_mm <= stations[-1].arc_mm):
            raise ValueError("Width stations must advance along one layer")
        if stations and any(getattr(station, key) != getattr(stations[0], key) for key in (
                "nominal_width_mm", "depth_mm", "wire_diameter_mm", "exposed_wire_mm")):
            raise ValueError("Width stations must share one wire and probe profile")
        stations.append(station)
    return stations


def make_plan(stations, *, run_id, cycle, job_name, origin, toolpath_sha256, height_evidence_sha256):

    if type(cycle) is not int or cycle < 1:
        raise ValueError("Width cycle must be a positive integer")
    if not isinstance(job_name, str) or re.fullmatch(r"[A-Z0-9_-]{1,32}", job_name) is None:
        raise ValueError("Width job needs its exact uppercase controller name")
    if (not isinstance(origin, (tuple, list)) or len(origin) != 3
            or any(not isinstance(v, Real) or isinstance(v, bool) or not math.isfinite(v) for v in origin)):
        raise ValueError("Width origin must be three finite robot-frame millimetres")
    rows = [s.as_dict() for s in stations]
    stations_from_record(rows)
    return {"schema": "wire-width-plan/1", "run_id": _text(run_id, "run identity"),
            "cycle": cycle, "job_name": job_name, "origin_robot_mm": [float(v) for v in origin],
            "toolpath_sha256": _sha(toolpath_sha256), "height_evidence_sha256": _sha(height_evidence_sha256),
            "search_speed_mm_s": width.SEARCH_SPEED_MM_S, "stations": rows}


def validate_plan(plan):
    try:
        rebuilt = make_plan(stations_from_record(plan["stations"]), run_id=plan["run_id"],
                            cycle=plan["cycle"], job_name=plan["job_name"], origin=plan["origin_robot_mm"],
                            toolpath_sha256=plan["toolpath_sha256"],
                            height_evidence_sha256=plan["height_evidence_sha256"])
    except (KeyError, TypeError):
        raise ValueError("Incomplete width plan") from None
    if digest(rebuilt) != digest(plan):
        raise ValueError("Width plan schema or profile changed")
    return rebuilt


def bind_job(plan, job):

    plan = validate_plan(plan)
    if not isinstance(job, bytes):
        raise ValueError("Retain the exact width job bytes")
    parsed = read_jbi(job.decode("ascii"))
    if parsed.name != plan["job_name"] or parsed.groups != ["RB1"]:
        raise ValueError("Width job must match the plan and use RB1 only")
    pvar_map.check_job(job.decode("ascii"), "width_sense", flags="width_sense_flags")
    count = 2 * len(plan["stations"])
    pvars, bvars = pvar_map.job_refs(job.decode("ascii"))
    if (pvars != set(range(width.POSITION_BASE, width.POSITION_BASE + count))
            or bvars != {0, *range(width.FLAG_BASE, width.FLAG_BASE + count)}):
        raise ValueError("Width job registers do not match this plan")
    for number in range(width.FLAG_BASE, width.FLAG_BASE + count):
        if (f"SET B{number:03d} 0" not in parsed.instructions
                or f"GETS B{number:03d} $B002" not in parsed.instructions):
            raise ValueError("Width job must clear and independently record every contact flag")
    plan_sha = digest(plan)
    if any(f"' WIDTH {i} {plan_sha[i * 22:(i + 1) * 22]}" not in parsed.instructions for i in range(3)):
        raise ValueError("Width job does not carry the exact plan hash")
    return {"schema": "wire-width-export/1", "review_only": True, "plan": plan,
            "plan_sha256": plan_sha, "job_sha256": digest(job)}


def _calibration(calibration):
    if calibration is None:
        return None
    try:
        recomputed = width.calibrate(calibration["samples"], calibration_id=calibration["id"],
            accepted_by=calibration["accepted_by"], accepted_at=calibration["accepted_at"],
            **{key: calibration[key] for key in ("wire_diameter_mm", "exposed_wire_mm", "depth_mm")})
    except (KeyError, TypeError):
        raise ValueError("Width calibration is incomplete") from None
    _when(calibration["accepted_at"])
    if digest(recomputed) != digest(calibration):
        raise ValueError("Width calibration must match its accepted source pairs and current speed profile")
    return recomputed


def reduce_snapshot(manifest, job, snapshot, *, provenance, calibration=None):


    if not isinstance(manifest, dict) or digest(bind_job(manifest.get("plan"), job)) != digest(manifest):
        raise ValueError("Width export manifest or job bytes changed")
    if not isinstance(snapshot, bytes):
        raise ValueError("Width reduction needs retained raw VAR.DAT bytes")
    expected = {"run_id", "cycle", "job_name", "job_sha256", "snapshot_sha256", "execution_id",
                "started_at", "completed_at", "captured_at", "association_verified"}
    if not isinstance(provenance, dict) or set(provenance) != expected:
        raise ValueError("Width snapshot needs complete execution provenance")
    plan = manifest["plan"]
    for key in ("run_id", "cycle", "job_name"):
        if type(provenance[key]) is not type(plan[key]) or provenance[key] != plan[key]:
            raise ValueError("Width snapshot belongs to a different run, cycle or job")
    if provenance["association_verified"] is not True:
        raise ValueError("Width snapshot association has not been independently verified")
    _text(provenance["execution_id"], "execution identity")
    if provenance["job_sha256"] != manifest["job_sha256"] or provenance["snapshot_sha256"] != digest(snapshot):
        raise ValueError("Width job or snapshot hash does not match its execution evidence")
    if not _when(provenance["started_at"]) <= _when(provenance["completed_at"]) <= _when(provenance["captured_at"]):
        raise ValueError("Width snapshot predates the completed execution")
    calibration = _calibration(calibration)
    stations = stations_from_record(plan["stations"])
    text = snapshot.decode("ascii")
    pulses, flags = var_dat.probe_hits(text, width.POSITION_BASE, len(stations) * 2, flag_base=width.FLAG_BASE)
    position_rows = var_dat.position_lines(text)
    readings = []
    for i, station in enumerate(stations):
        points = []
        for offset in (2 * i, 2 * i + 1):
            record = pulses[offset]
            if record is None:
                points.append(None)
                continue


            axes = [int(v) for v in position_rows[width.POSITION_BASE + offset].split(",")[-8:]]
            if any(not -(2 ** 31) <= v < 2 ** 31 for v in axes) or axes[-2:] != [0, 0]:
                raise ValueError("Width contacts must be RB1-only signed 32-bit PULSE records")
            if not any(record):
                raise ValueError("A width hit has an empty PULSE position")
            point = cell_lc.tcp_from_pulses(record) - np.asarray(plan["origin_robot_mm"])
            points.append(point.tolist())
        value = width.reduce_pair(station, *points, left_hit=flags[2 * i], right_hit=flags[2 * i + 1],
                                  calibration=calibration)
        value.update(left_pulses=pulses[2 * i], right_pulses=pulses[2 * i + 1],
                     vertical_band_z_mm=[station.centre[2], station.centre[2] + station.exposed_wire_mm])
        readings.append(value)
    return {"schema": "wire-width-evidence/1", "review_only": True, "physically_qualified": False,
            "plan_sha256": manifest["plan_sha256"], "provenance": dict(provenance),
            "calibration": calibration, "calibration_sha256": None if calibration is None else digest(calibration),
            "readings": readings,
            "note": "Wire contact envelope over the recorded vertical band; no process feedback. "
                    "Calibration spread is repeatability, not total measurement uncertainty."}
