from __future__ import annotations

import hashlib
import statistics

from . import cell_thermal as thermal

METHOD = "WAAM-TC-01 Rev A draft"
PHASES = ("baseline", "emissivity_trial", "verification")
LIMITS = {"window_s": 60, "span_c": .5, "slope_c_min": .2, "uniformity_c": .5,
          "target_band_c": 1.0, "repeats": 3}
METRICS = ("window_s", "camera_span_c", "reference_span_c", "camera_slope_c_min",
           "reference_slope_c_min", "uniformity_c")


def _text(value, name, *, empty=False):
    value = thermal._text(value, name, maximum=200, empty=empty).strip()
    if not empty and not value:
        raise thermal.InvalidRequest(name + " is required")
    return value


def _id(value):
    if not isinstance(value, str) or thermal._SHA_RE.fullmatch(value) is None:
        raise thermal.InvalidRequest("invalid procedure identifier")
    return value


def plans(history):
    return [{k: row[k] for k in ("id", "name", "at", "method")}
            for row in reversed(history) if row.get("kind") == "procedure"]


def _plan(history, identifier):
    _id(identifier)
    found = next((r for r in history if r.get("kind") == "procedure" and r["id"] == identifier), None)
    if found is None:
        raise thermal.Conflict("procedure plan not found")
    return found


def create(saves, by, obj, now=None):
    keys = {"nonce", "name", "surface", "reference_evidence", "uncertainty_basis", "ambient_c",
            "reflected_c", "reflected_method", "distance_m", "probe_limit_c", "plateaus_c",
            "cell_idle", "warmup_complete", "geometry_checked"}
    thermal._exact(obj, frozenset(keys), "procedure plan")
    if not isinstance(obj["nonce"], str) or thermal._RUN_KEY_RE.fullmatch(obj["nonce"]) is None:
        raise thermal.InvalidRequest("invalid procedure request identity")
    text = {k: _text(obj[k], k) for k in ("name", "surface", "reference_evidence", "uncertainty_basis", "reflected_method")}
    numbers = {k: thermal._number(obj[k], k, low=-40, high=100) for k in ("ambient_c", "reflected_c")}
    numbers["distance_m"] = thermal._number(obj["distance_m"], "distance", low=.01, high=100)
    numbers["probe_limit_c"] = thermal._number(obj["probe_limit_c"], "probe rating", low=0, high=2500)
    targets = obj["plateaus_c"]
    if not isinstance(targets, list) or not 3 <= len(targets) <= 8:
        raise thermal.InvalidRequest("plan three to eight increasing plateaus")
    targets = [thermal._number(v, "plateau", low=0, high=numbers["probe_limit_c"]) for v in targets]
    if any(a >= b for a, b in zip(targets, targets[1:])) or targets[-1] >= numbers["probe_limit_c"]:
        raise thermal.InvalidRequest("plateaus must increase and remain below the probe rating")
    for key in ("cell_idle", "warmup_complete", "geometry_checked"):
        if obj[key] is not True:
            raise thermal.InvalidRequest("confirm idle bench, warmup and measurement geometry")
    by = thermal._by(by)
    identifier = hashlib.sha256(thermal._canonical_json([by, obj]).encode()).hexdigest()
    path = thermal._calibration_path(saves)
    with thermal._CALIBRATION_LOCK:
        store = thermal._load_current(path, thermal._now(now))
        previous = next((r for r in store["history"] if r.get("id") == identifier), None)
        if previous is not None:
            return previous
        entry = {"kind": "procedure", "id": identifier, "method": METHOD, "by": by,
                 "at": thermal._iso(thermal._now(now)), **text, **numbers, "plateaus_c": targets,
                 "setup_attested": True, "limits": dict(LIMITS), "limits_basis": "proposed_project_controls"}
        thermal._history_room(store, reserve=2)
        store["history"].append(entry)
        thermal._write_calibration(path, store)
        return entry


def context(history, value):
    thermal._exact(value, frozenset({"id", "phase", "plateau", "repeat", "window_evidence", *METRICS}),
                   "procedure point context")
    plan = _plan(history, value["id"])
    if value["phase"] not in PHASES:
        raise thermal.InvalidRequest("select baseline, trial or verification")
    plateau = thermal._integer(value["plateau"], "plateau index", high=len(plan["plateaus_c"]) - 1)
    repeat = thermal._integer(value["repeat"], "repeat index", low=1, high=plan["limits"]["repeats"])
    if any(r.get("procedure", {}).get("id") == plan["id"]
           and (r["procedure"]["phase"], r["procedure"]["plateau"], r["procedure"]["repeat"])
           == (value["phase"], plateau, repeat) for r in history):
        raise thermal.Conflict("this phase, plateau and repeat already has a point; preserve it and use a new slot or plan")
    metrics = {k: thermal._number(value[k], k, low=-100 if "slope" in k else 0,
                                 high=3600 if k == "window_s" else 100, nullable=True) for k in METRICS}
    return {"id": plan["id"], "phase": value["phase"], "plateau": plateau, "repeat": repeat,
            "target_c": plan["plateaus_c"][plateau], **metrics,
            "window_evidence": _text(value["window_evidence"], "stability evidence", empty=True),
            "metrics_basis": "operator_reported_from_recording"}


def report(history, identifier):
    plan = _plan(history, identifier)
    limits = plan["limits"]
    points = [r for r in history if r.get("kind") == "reference" and r.get("procedure", {}).get("id") == identifier]
    issues = set()
    groups = []
    for phase in PHASES:
        for index, target in enumerate(plan["plateaus_c"]):
            rows = [r for r in points if r["procedure"]["phase"] == phase and r["procedure"]["plateau"] == index]
            errors = [r["error_c"] for r in rows]
            groups.append({"phase": phase, "target_c": target, "count": len(rows),
                           "mean_error_c": statistics.mean(errors) if errors else None,
                           "stdev_error_c": statistics.stdev(errors) if len(errors) > 1 else None,
                           "worst_absolute_error_c": max(map(abs, errors)) if errors else None})
            if phase != "emissivity_trial" and len(rows) < limits["repeats"]:
                issues.add("missing baseline or verification repeats")
    settings = {phase: set() for phase in PHASES}
    devices = set()
    for row in points:
        c = row["procedure"]
        settings[c["phase"]].add(thermal._canonical_json(row["settings"]))
        devices.add(thermal._canonical_json([row["settings"].get("serial"), row.get("source"),
                                            row.get("reference_source", {}).get("device"), row.get("probe"),
                                            row.get("meter"), row.get("meter_channel"), row.get("tc_type")]))
        if row.get("source_quality", "manual") != "ok":
            issues.add("reference quality requires independent review")
        if row.get("uncertainty_c") is None:
            issues.add("reference uncertainty unknown")
        if row.get("nuc") is not False:
            issues.add("explicit NUC exclusion evidence requires review")
        if abs(row["reference_c"] - c["target_c"]) > limits["target_band_c"]:
            issues.add("point outside proposed target band")
        if row["reference_c"] >= plan["probe_limit_c"]:
            issues.add("point outside declared probe rating")
        if (abs(row["settings"]["distance_m"] - plan["distance_m"]) > .01
                or abs(row["settings"]["reflected_k"] - 273.15 - plan["reflected_c"]) > .1
                or abs(row["settings"]["atmospheric_k"] - 273.15 - plan["ambient_c"]) > .1):
            issues.add("camera compensation settings differ from plan")
        if not c["window_evidence"] or any(c[k] is None for k in METRICS):
            issues.add("stability or uniformity evidence incomplete")
        elif (c["window_s"] < limits["window_s"]
              or max(c["camera_span_c"], c["reference_span_c"]) > limits["span_c"]
              or c["uniformity_c"] > limits["uniformity_c"]
              or max(abs(c["camera_slope_c_min"]), abs(c["reference_slope_c_min"])) > limits["slope_c_min"]):
            issues.add("proposed stability or uniformity limit not met")
        if c["phase"] == "emissivity_trial" and row["reference_c"] < plan["ambient_c"] + 20:
            issues.add("emissivity trial less than 20 C above ambient")
    if len(devices) > 1:
        issues.add("camera or reference identity changed")
    if any(len(settings[p]) > 1 for p in ("baseline", "verification")):
        issues.add("settings changed within baseline or verification")
    earlier = [r["frame_time"] for r in points if r["procedure"]["phase"] != "verification"]
    later = [r["frame_time"] for r in points if r["procedure"]["phase"] == "verification"]
    if earlier and later and min(map(thermal._parse_time, later)) <= max(map(thermal._parse_time, earlier)):
        issues.add("verification must follow baseline and all emissivity trials")
    issues.add("full comparison uncertainty budget and signed disposition require manual review")
    result = {"schema": "thermal-procedure-evidence/1", "plan": plan, "points": points,
              "groups": groups, "review_issues": sorted(issues), "automatic_conformance": False,
              "assessment": "observations_only", "point_count": len(points),
              "assessment_basis": "Individual observations and operator-reported stability; no automatic correction or calibration acceptance"}
    result["evidence_sha256"] = hashlib.sha256(thermal._canonical_json(result).encode()).hexdigest()
    return result


def view(saves, identifier=None, now=None):
    path = thermal._calibration_path(saves)
    with thermal._CALIBRATION_LOCK:
        history = thermal._load_current(path, thermal._now(now))["history"]
        return report(history, identifier) if identifier is not None else {"plans": plans(history)}
