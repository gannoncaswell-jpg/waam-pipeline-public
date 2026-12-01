from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import statistics

import numpy as np

from . import layer_sense, pvar_map
from .toolpath import single_part

MAX_PAIRS = 8
POSITION_BASE = pvar_map.base("width_sense")
FLAG_BASE = pvar_map.base("width_sense_flags")
SEARCH_SPEED_MM_S = 5.0


def _number(value, label, *, positive=False):
    if type(value) not in (int, float) or not math.isfinite(value) or (positive and value <= 0):
        raise ValueError(f"{label} must be a finite {'positive ' if positive else ''}number")
    return float(value)


@dataclass(frozen=True)
class Station:
    layer: int
    pass_index: int
    arc_mm: float
    centre: tuple[float, float, float]
    normal: tuple[float, float]
    nominal_width_mm: float
    depth_mm: float
    wire_diameter_mm: float
    exposed_wire_mm: float
    left_p: int
    right_p: int
    left_b: int
    right_b: int

    def __post_init__(self):
        for name, count in (("centre", 3), ("normal", 2)):
            values = getattr(self, name)
            if not isinstance(values, (tuple, list)) or len(values) != count:
                raise ValueError(f"Width station needs {count} {name} coordinates")
            for value in values:
                _number(value, name)
        if abs(sum(v * v for v in self.normal) - 1) > 1e-6:
            raise ValueError("Width station needs a unit normal")
        for name in ("nominal_width_mm", "depth_mm", "wire_diameter_mm", "exposed_wire_mm"):
            _number(getattr(self, name), name, positive=True)
        if self.depth_mm >= self.exposed_wire_mm:
            raise ValueError("Probe depth must keep the contact tip above the measured top")

    def as_dict(self):
        return asdict(self)


def plan(toolpath, top, *, nominal_width_mm, depth_mm, wire_diameter_mm, exposed_wire_mm, pairs=5):


    single_part(toolpath, "Width survey")
    width = _number(nominal_width_mm, "Nominal width", positive=True)
    depth = _number(depth_mm, "Probe depth", positive=True)
    wire = _number(exposed_wire_mm, "Exposed wire length", positive=True)
    diameter = _number(wire_diameter_mm, "Wire diameter", positive=True)
    if depth >= wire:
        raise ValueError("Probe depth must keep the contact tip above the measured top")
    if type(pairs) is not int or not 1 <= pairs <= MAX_PAIRS:
        raise ValueError("Choose 1 to 8 width pairs (P081-P096 and B061-B076)")
    passes = layer_sense._passes(toolpath, top.layer)
    if len(passes) != 1:
        raise ValueError("The first width survey supports one continuous wall pass")
    a, b, starts, lengths = layer_sense._chords(passes[0])
    raw = top.measured if top.raw_measured is None else top.raw_measured
    candidates = []
    for index, (pass_index, arc) in enumerate(top.stations):
        if pass_index != 0:
            raise ValueError("Height stations do not belong to this wall pass")
        k = int(np.clip(np.searchsorted(starts, arc, side="right") - 1, 0, len(lengths) - 1))
        if lengths[k] <= 1e-9:
            continue
        tangent = (b[k] - a[k]) / lengths[k]

        corner = False
        for j in (k - 1, k + 1):
            if 0 <= j < len(lengths) and lengths[j] > 1e-9:
                boundary = starts[k] if j < k else starts[j]
                other = (b[j] - a[j]) / lengths[j]
                corner |= abs(arc - boundary) <= 1.0 and float(tangent @ other) < 0.999
        if corner:
            continue
        xy = top.station_xy[index]
        candidates.append((arc, (float(xy[0]), float(xy[1]), float(raw[index]) - depth),
                           (float(-tangent[1]), float(tangent[0]))))
    if not candidates:
        raise ValueError("No measured straight station is available for a width pair")
    chosen = sorted(set(int(i) for i in np.linspace(0, len(candidates) - 1, min(pairs, len(candidates)))))
    return [Station(top.layer, 0, candidates[index][0], candidates[index][1], candidates[index][2],
                    width, depth, diameter, wire, POSITION_BASE + 2 * i, POSITION_BASE + 2 * i + 1,
                    FLAG_BASE + 2 * i, FLAG_BASE + 2 * i + 1) for i, index in enumerate(chosen)]


def calibrate(samples, *, calibration_id, accepted_by, accepted_at, wire_diameter_mm, exposed_wire_mm, depth_mm):


    if any(not isinstance(v, str) or not v.strip() for v in (calibration_id, accepted_by, accepted_at)):
        raise ValueError("Calibration needs an ID, named acceptance and acceptance time")
    setup = {name: _number(value, name, positive=True) for name, value in
             (("wire_diameter_mm", wire_diameter_mm), ("exposed_wire_mm", exposed_wire_mm), ("depth_mm", depth_mm))}
    if setup["depth_mm"] >= setup["exposed_wire_mm"]:
        raise ValueError("Calibration depth must keep the contact tip above the top")
    samples = list(samples)
    if len(samples) < 3:
        raise ValueError("At least three paired contact/caliper measurements are required")
    differences = [_number(span, "Contact span", positive=True) - _number(width, "Caliper width", positive=True)
                   for span, width in samples]
    offset = statistics.median(differences)
    spread = 2 * 1.4826 * statistics.median(abs(value - offset) for value in differences)
    return {"schema": "wire-width-calibration/1", "id": calibration_id, "offset_mm": offset,
            "repeatability_2sigma_mm": spread, "samples": samples, "accepted_by": accepted_by,
            "accepted_at": accepted_at, "search_speed_mm_s": SEARCH_SPEED_MM_S, **setup}


def reduce_pair(station, left, right, *, left_hit, right_hit, calibration=None):


    for hit in (left_hit, right_hit):
        if type(hit) not in (bool, int) or hit not in (0, 1):
            raise ValueError("Each side needs its own 0/1 contact flag")
    result = {"station": station.as_dict(), "left_hit": bool(left_hit), "right_hit": bool(right_hit),
              "width_mm": None, "raw_span_mm": None, "centre_offset_mm": None, "calibration": None}
    if not left_hit or not right_hit:
        return dict(result, status="missing contact")
    points = []
    centre = np.asarray(station.centre, float)
    normal = np.asarray(station.normal, float)
    if not np.isfinite(centre).all() or not np.isfinite(normal).all() or abs(float(normal @ normal) - 1) > 1e-6:
        raise ValueError("Width station needs a finite centre and unit normal")
    tangent = np.array([normal[1], -normal[0]])
    for point, side in ((left, 1), (right, -1)):
        if not isinstance(point, (list, tuple)) or len(point) != 3:
            raise ValueError("Each contact needs three part-frame coordinates")
        p = np.array([_number(v, "Contact coordinate") for v in point])
        relative = p - centre
        lateral = float(relative[:2] @ normal) * side
        if abs(float(relative[:2] @ tangent)) > 1 or abs(float(relative[2])) > 1:
            raise ValueError("A width contact is off its station or probe depth")
        if not max(0.0, station.nominal_width_mm / 2 - 2) <= lateral <= station.nominal_width_mm / 2 + 5:
            raise ValueError("A width contact is on the wrong side or outside the proposed search window")
        points.append(p)
    span = float((points[0][:2] - points[1][:2]) @ normal)
    result.update(raw_span_mm=span, centre_offset_mm=float(((points[0][:2] + points[1][:2]) / 2 - centre[:2]) @ normal),
                  left=list(left), right=list(right))
    if calibration is None:
        return dict(result, status="uncalibrated")
    if (not isinstance(calibration, dict) or calibration.get("schema") != "wire-width-calibration/1"
            or any(not isinstance(calibration.get(key), str) or not calibration[key].strip()
                   for key in ("id", "accepted_by", "accepted_at"))
            or calibration.get("search_speed_mm_s") != SEARCH_SPEED_MM_S):
        raise ValueError("Use a named, accepted calibration for the 5 mm/s side-touch survey")
    for key in ("wire_diameter_mm", "exposed_wire_mm", "depth_mm"):
        if _number(calibration.get(key), key, positive=True) != getattr(station, key):
            raise ValueError("Width calibration does not match this wire and probe depth")
    width = span - _number(calibration.get("offset_mm"), "Calibration offset")
    if width <= 0:
        raise ValueError("The calibrated width is not positive")
    return dict(result, width_mm=width, calibration=calibration["id"], status="measured")
