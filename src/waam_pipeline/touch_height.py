from __future__ import annotations

import hashlib
import json
import copy
from pathlib import Path

import numpy as np

from . import cell_lc, runs, substrate, var_dat
from .job_archive import safe_read


def _hull(points):
    points = sorted(set(map(tuple, points)))
    def half(values):
        out = []
        for p in values:
            while len(out) > 1:
                a, b = out[-2:]
                if (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]) > 0:
                    break
                out.pop()
            out.append(p)
        return out
    return np.asarray(half(points)[:-1] + half(points[::-1])[:-1], dtype=float)


def _extension(point, polygon):
    edges = np.roll(polygon, -1, axis=0) - polygon
    delta = point - polygon
    if np.all(edges[:, 0] * delta[:, 1] - edges[:, 1] * delta[:, 0] >= -1e-7):
        return 0.0
    t = np.clip(np.sum(delta * edges, axis=1) / np.sum(edges * edges, axis=1), 0, 1)
    return float(np.min(np.linalg.norm(delta - t[:, None] * edges, axis=1)))


def derive(sidecar, cycle):


    try:
        return _derive(sidecar, cycle)
    except (ValueError, TypeError, KeyError, IndexError, OverflowError):
        return {"reason": "Touch height unavailable: incomplete or inconsistent archived contact/reference evidence."}


def _derive(sidecar, cycle):
    params = sidecar.get("params") or {}
    raw = params.get("substrate_registration")
    registration = json.loads(raw) if isinstance(raw, str) else raw
    if (not isinstance(registration, dict) or registration.get("version") != 3
            or (registration.get("sensed") or {}).get("height_source") != "touches"):
        return {"reason": "Touch height unavailable: no archived substrate baseline determined by touch sensing."}
    if cycle.get("status") not in ("imported", "applied") or cycle.get("voided"):
        return {"reason": "Touch height unavailable: cycle has no accepted touch import."}
    config = sidecar["cycle"]
    if config["cycle"] != cycle["cycle"] or [config["first"], config["last"]] != cycle["layers"]:
        raise ValueError("different cycle")
    plate = substrate.from_request(json.dumps(registration), float(params["sub"]))
    ground = np.asarray([cell_lc.tcp_from_pulses(p) for p in registration["sensed"]["points"]])
    polygon = _hull(ground[:, :2])
    if len(polygon) < 3:
        raise ValueError("no baseline coverage polygon")
    points, hits, stations = cycle["records"], cycle.get("hits"), sidecar["stations"]
    if len(points) != len(stations) or hits is not None and len(hits) != len(points):
        raise ValueError("different contact count")
    origin = np.asarray(config["origin"], dtype=float)
    base = cycle.get("sense_base", 44)
    labels = (cycle.get("summary") or {}).get("labels") or []
    if not labels or len(set(labels)) != len(labels):
        raise ValueError("missing accepted contact labels")
    contacts = []
    for label in labels:
        if not isinstance(label, str) or not label.startswith("P"):
            raise ValueError("invalid contact label")
        i = int(label[1:]) - base
        if not 0 <= i < len(points) or hits is not None and hits[i] != 1:
            raise ValueError("label is not a successful contact")
        xyz = np.asarray(cell_lc.tcp_from_pulses(points[i]), dtype=float)
        expected = np.asarray(stations[i]["expected"], dtype=float) + origin
        if not np.isfinite(xyz).all() or np.linalg.norm(xyz[:2] - expected[:2]) > 1.0:
            raise ValueError("contact does not match station")
        if not plate._horizontal(xyz[None, :2])[1][0]:
            return {"reason": "Touch height unavailable: a contact is outside the registered substrate footprint."}
        baseline = float(plate.surface(xyz[0], xyz[1]))
        height = float(xyz[2] - baseline)
        if not np.isfinite(height) or abs(height) > runs.MAX_PART_MM:
            raise ValueError("invalid height")
        contacts.append({"label": label, "robot_xyz_mm": xyz.tolist(), "substrate_z_mm": baseline,
                         "height_mm": height, "fit_extension_mm": _extension(xyz[:2], polygon)})
    heights = [p["height_mm"] for p in contacts]
    extension = max(p["fit_extension_mm"] for p in contacts)
    return {"schema": "touch-height/1", "reference": "archived_sensed_substrate_surface",
            "height_mm": float(np.mean(heights)), "min_mm": min(heights), "max_mm": max(heights),
            "contacts": contacts, "count": len(contacts), "fit_extension_mm": extension,
            "estimated": extension > 0, "below_substrate": sum(h < 0 for h in heights),
            "registration_sha256": hashlib.sha256(runs._json(registration)).hexdigest()}


def describe(value):
    if value.get("reason"):
        return value["reason"]
    text = (f"Touch height: mean of {value['count']} raw contacts above the archived sensed substrate fit "
            f"(range {value['min_mm']:.2f}–{value['max_mm']:.2f} mm). "
            "Assumes unchanged setup and wire calibration; not accumulated growth or a raised safety seat.")
    if value.get("estimated"):
        text += (f" * Height estimated: substrate fit extends {value['fit_extension_mm']:.2f} mm beyond sampled "
                 "touches; uncertainty not quantified.")
    if value.get("below_substrate"):
        text += f" {value['below_substrate']} contacts below the fitted substrate were retained."
    return text


def project(root, workspace, record):

    result = {**record, "cycles": copy.deepcopy(record.get("cycles") or [])}
    files = {item["name"]: item for item in record.get("files") or []}
    folder = runs._folder(root, workspace, record["run"])
    def evidence(name):
        if not runs.valid_file_name(record["run"], name) or name not in files:
            raise ValueError("unfiled evidence")
        body = safe_read(folder / name, runs.MAX_FILE_BYTES)
        if hashlib.sha256(body).hexdigest() != files[name].get("sha256"):
            raise ValueError("evidence hash differs")
        return body
    for cycle in result["cycles"]:
        if cycle.get("status") not in ("imported", "applied") or cycle.get("voided"):
            continue
        summary = cycle.setdefault("summary", {})
        if summary.get("touch_height"):
            continue
        try:
            name = cycle["file"]
            job = evidence(name)
            sidecar_body = evidence(str(Path(name).with_suffix(".json")))
            sidecar = json.loads(sidecar_body)
            variables = evidence(cycle["var_file"])
            source = var_dat.from_hses(json.loads(variables)) if variables.lstrip().startswith(b'{') \
                else variables.decode('latin-1') + '\n'
            base = cycle.get("sense_base", 44)
            count = len(sidecar["stations"])
            if cycle.get("hits") is None:
                points, hits = var_dat.probe_records(source, base, count), None
            else:
                points, hits = var_dat.probe_hits(source, base, count, flag_base=cycle["flag_base"])
            if points != cycle.get("records") or hits != cycle.get("hits"):
                raise ValueError("import differs from archived variables")
            if sidecar.get("sha256") != hashlib.sha256(job).hexdigest():
                raise ValueError("sidecar is for a different job")
            value = derive(sidecar, cycle)
            value.update(source_sidecar=str(Path(name).with_suffix(".json")),
                         sidecar_sha256=hashlib.sha256(sidecar_body).hexdigest(), source_var=cycle["var_file"])
        except (OSError, ValueError, KeyError, TypeError):
            value = {"reason": "Touch height unavailable: archived job, sidecar or variables could not be verified."}
        summary["touch_height"] = value
    return result
