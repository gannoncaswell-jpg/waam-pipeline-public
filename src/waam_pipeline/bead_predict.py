from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import arcparams
from .bead_geometry import (CIRCULAR_ARC, PARABOLA, PROFILES, BeadCrossSection, Profile,
                            nominal_wall_bead, wet_out)
from .bead_presets import (FAMILIES, NOMINAL_W_H, TRAVEL_TOL_MM_MIN, WFS_TOL_IPM, BeadPreset,
                           _filler_key)

NOMINAL, MEASURED, FITTED = "NOMINAL", "MEASURED", "FITTED"

CAVEAT = ("Geometric predictor, not a weld-pool simulation: the area is a mass balance "
          "(wire area x WFS / travel) and the width/height split comes from measured sections "
          "or a nominal relation. Arc physics, heat flow, penetration, humping and start/stop "
          "transients are not modelled. Display and advice only: clearance and export use the "
          "Weld line width and Height each layer adds fields.")


DEFAULT_BAND_FRACTION = 0.15
MEASURED_BAND_MM = (0.5, 0.2)

RETENTION_BAND = (0.90, 1.0)

REFERENCE_INTERPASS_C = 25.0


CTWD_TOL_MM = 0.5

TRAVEL_WINDOW_MM_MIN = (250.0, 600.0)


PENDANT_WFS_IPM = {
    ("STT", 0.045, "steel"): ((90.0, 225.0), "process 4 STT ArMix Steel 0.045 in"),
    ("STT", 0.035, "steel"): ((100.0, 300.0), "process 6 STT ArMix Steel 0.035 in"),
    ("STT", 0.035, "stainless"): ((100.0, 300.0), "processes 5/15 STT Stainless 0.035 in"),
    ("CV", 0.045, "steel"): ((50.0, 800.0), "process 3 CV ArMix Steel 0.045 in"),
    ("Pulse", 0.045, "steel"): ((50.0, 800.0), "process 2 Pulse ArMix Steel 0.045 in"),
}

WFS_SEARCH_IPM = (50.0, 800.0)
_ALLOY = {"er70s6": "steel", "er308l": "stainless", "er316l": "stainless"}


FAMILY_PROFILES = {
    "STT": (PARABOLA, "Goodwin et al. 2024 fit 1.2 mm ER70S-6 STT beads: parabola tied with sine"),
    "CV": (PARABOLA, "no CV-specific fit held; the parabola is the codebase convention"),
    "Pulse": (PARABOLA, "spray-like transfer: Goodwin et al. 2024 found the parabola best on spray"),
    "Rapid X": (PARABOLA, "no published Rapid X fit; the parabola is the codebase convention"),
    None: (PARABOLA, "process not given; the parabola is the codebase convention"),
}


def _finite(name: str, value, *, positive=True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or (positive and value <= 0):
        raise ValueError(f"{name} must be a finite{' positive' if positive else ''} number")
    return float(value)


def _wire_in(wire_dia_mm: float) -> float:
    return round(wire_dia_mm / arcparams.INCH, 3)


def mass_area_mm2(wire_dia_mm: float, wfs_ipm: float, travel_mm_min: float) -> float:
    return arcparams.deposited_area_mm2(wire_dia_mm, wfs_ipm * arcparams.INCH / 1000.0, travel_mm_min)


def pendant_wfs_range(process: str | None, wire_dia_mm: float,
                      filler: str | None = None) -> tuple[tuple[float, float] | None, str]:

    alloy = _ALLOY.get(filler or "er70s6")
    hit = PENDANT_WFS_IPM.get((process, _wire_in(wire_dia_mm), alloy))
    if hit is None:
        return None, (f"no recorded pendant WFS range for {process or 'this process'} on "
                      f"{_wire_in(wire_dia_mm):g} in {alloy or 'wire'}")
    return hit[0], f"WELDPROC.DAT {hit[1]}"


@dataclass(frozen=True)
class Layout:

    spacing_mm: float | None = None
    beads_across: int = 1
    thickness_mm: float | None = None
    basis: str = "lone bead"


def layout_for(bead_width_mm: float, bead_height_mm: float, *, wall_thickness_mm: float = 0.0,
               ornl_stepover_pct: float | None = None, spacing_label: str = "ORNL bead spacing") -> Layout:


    w = _finite("bead width", bead_width_mm)
    if ornl_stepover_pct is not None:
        pct = _finite(spacing_label, ornl_stepover_pct)
        return Layout(w * pct / 100.0, 2, None, f"{spacing_label} {pct:g}% of the {w:g} mm Bead width")
    if wall_thickness_mm and wall_thickness_mm > w:
        wb = arcparams.wall_beads(wall_thickness_mm, w, bead_height_mm)
        if wb.count > 1:
            return Layout(wb.spacing_mm, wb.count, float(wall_thickness_mm),
                          f"{wb.count} beads across the {wall_thickness_mm:g} mm wall")
    return Layout()


@dataclass(frozen=True)
class BeadSettings:
    wire_dia_mm: float
    wfs_ipm: float
    travel_mm_min: float
    process: str | None = None
    ctwd_mm: float | None = None
    interpass_c: float | None = None
    preset: BeadPreset | None = None
    filler: str | None = None
    layout: Layout = field(default_factory=Layout)
    field_width_mm: float | None = None
    field_height_mm: float | None = None

    def __post_init__(self):
        _finite("wire diameter", self.wire_dia_mm)
        _finite("wire feed", self.wfs_ipm)
        _finite("travel speed", self.travel_mm_min)
        if self.process is not None and self.process not in FAMILIES:
            raise ValueError(f"process must be one of {', '.join(FAMILIES)}")
        for name, value in (("CTWD", self.ctwd_mm), ("Weld line width", self.field_width_mm),
                            ("Height each layer adds", self.field_height_mm)):
            if value is not None:
                _finite(name, value)
        if self.interpass_c is not None and not -50 <= _finite(
                "interpass temperature", self.interpass_c, positive=False) <= 2000:
            raise ValueError("interpass temperature must be -50 to 2000 C")


@dataclass(frozen=True)
class Value:
    value: float
    low: float
    high: float
    provenance: str
    basis: str

    def to_dict(self) -> dict:
        return {"value": _r(self.value), "low": _r(self.low), "high": _r(self.high),
                "provenance": self.provenance, "basis": self.basis}


def _r(x: float) -> float:
    return round(float(x), 4)


@dataclass(frozen=True)
class _Split:

    profile: Profile
    profile_reason: str
    aspect: float
    retention: float
    provenance: str
    basis: str
    preset: BeadPreset | None = None


def _closure_profile(preset: BeadPreset) -> tuple[Profile, str]:

    closure = preset.bead_height_mm / preset.crown_height_mm
    best = min((p for p in PROFILES.values() if p is not CIRCULAR_ARC),
               key=lambda p: abs(p.area_coefficient - closure))
    return best, f"nearest the measured area closure A/(w h) = {closure:.3f} ({preset.id})"


def _split(process: str | None, wire_dia_mm: float, preset: BeadPreset | None,
           warnings: list[str]) -> _Split:
    if preset is not None and not math.isclose(preset.wire_dia_mm, wire_dia_mm, abs_tol=1e-3):
        warnings.append(f"Preset {preset.id} is {preset.wire_dia_in:g} in wire, not "
                        f"{wire_dia_mm:g} mm; its bead is not used.")
        preset = None
    if preset is not None and preset.provenance == "MEASURED":
        profile, reason = _closure_profile(preset)
        retention = preset.bead_height_mm * preset.bead_width_mm / preset.deposited_area_mm2
        if retention > 1.0:
            warnings.append(f"Preset {preset.id}'s section holds {retention:.0%} of the mass balance; "
                            "retention is capped at 100 %.")
        return _Split(profile, reason, preset.bead_width_mm / preset.crown_height_mm,
                      min(retention, 1.0), FITTED,
                      f"measured w/h {preset.bead_width_mm / preset.crown_height_mm:.2f} of {preset.id}",
                      preset)
    profile, reason = FAMILY_PROFILES.get(process, FAMILY_PROFILES[None])
    return _Split(profile, reason, NOMINAL_W_H, 1.0, NOMINAL,
                  f"nominal w/h {NOMINAL_W_H:g} (bead_presets), not measured on this cell")


def _on_schedule(preset: BeadPreset, s: BeadSettings) -> bool:
    return (abs(s.wfs_ipm - preset.wfs_ipm) <= WFS_TOL_IPM
            and abs(s.travel_mm_min - preset.travel_mm_min) <= TRAVEL_TOL_MM_MIN
            and (s.ctwd_mm is None or abs(s.ctwd_mm - preset.weld_ctwd_mm) <= CTWD_TOL_MM))


def _section(area: float, split: _Split, wire_dia_mm: float) -> BeadCrossSection:
    width = math.sqrt(split.aspect * area / split.profile.area_coefficient)
    if split.provenance == NOMINAL:

        return nominal_wall_bead(layer_height_mm=area / width, bead_width_mm=width,
                                 wire_dia_mm=wire_dia_mm, profile=split.profile)
    return BeadCrossSection.from_area_and_aspect(area, split.aspect, profile=split.profile,
                                                 source=split.basis)


def _stepover(width: float, crown: float) -> tuple[float, str]:
    lo, hi = arcparams.STEPOVER_WHR_RANGE
    whr = width / crown
    if lo <= whr <= hi:
        return arcparams.optimal_stepover_fraction(width, crown), ""
    edge = lo if whr < lo else hi
    return (arcparams.optimal_stepover_fraction(edge, 1.0),
            f"w/h {whr:.2f} is outside the overlap model's {lo:g}-{hi:g} (Hu et al. 2019); "
            "its edge value is used.")


def _neighbour(xs: BeadCrossSection, layout: Layout) -> dict:
    w = xs.width_mm
    optimum, model_note = _stepover(w, xs.height_mm)
    spacing, basis = layout.spacing_mm, layout.basis
    if spacing is None:
        spacing, basis = optimum * w, "lone bead: neighbour drawn at the overlap model's target"
    lo, hi = arcparams.STEPOVER_FRACTION_RANGE
    fraction = spacing / w
    polygon, overlap = [], 0.0
    if spacing < w:
        a, b, n = spacing - w / 2.0, w / 2.0, 33
        for i in range(n):
            s = a + (b - a) * i / (n - 1)
            polygon.append((s, min(xs.crown_at(s), xs.crown_at(s - spacing))))
        overlap = sum(0.5 * (t0 + t1) * (s1 - s0) for (s0, t0), (s1, t1) in zip(polygon, polygon[1:]))
    if fraction >= 1:
        note = f"Beads {spacing:.2f} mm apart do not overlap ({fraction:.0%} of the width): expect a gap and lack of fusion."
    elif fraction < lo:
        note = f"{fraction:.0%} of the predicted width is tighter than the model's {lo:.0%}-{hi:.0%}: expect a ridged layer top."
    elif fraction > hi:
        note = f"{fraction:.0%} of the predicted width is wider than the model's {lo:.0%}-{hi:.0%}: expect a valley, or lack of fusion."
    else:
        note = ""
    return {"spacing_mm": _r(spacing), "basis": basis, "fraction": _r(fraction),
            "overlap_percent": _r(arcparams.overlap_percent(fraction)), "window": [lo, hi],
            "in_window": lo <= fraction <= hi, "optimum": _r(optimum), "overlap_mm2": _r(overlap),
            "overlap_outline": [[_r(s), _r(t)] for s, t in polygon],
            "note": " ".join(x for x in (note, model_note) if x)}


def _layer_pitch(area: float, width: float, s: BeadSettings) -> dict:
    lay = s.layout
    if lay.beads_across > 1 and lay.thickness_mm:
        pitch = arcparams.predicted_layer_pitch_mm(area, lay.thickness_mm, lay.beads_across)
        basis = f"{lay.beads_across} beads x area / {lay.thickness_mm:g} mm wall"
    elif lay.spacing_mm is not None and lay.spacing_mm < width:
        pitch, basis = area / lay.spacing_mm, "area / bead spacing (overlapped infill)"
    else:
        pitch, basis = area / width, "area / width (lone bead)"
    out = {"value": _r(pitch), "basis": basis, "field_mm": s.field_height_mm, "note": ""}
    if s.field_height_mm is not None:
        out["note"] = arcparams.pitch_note(pitch, s.field_height_mm)
    return out


@dataclass(frozen=True)
class BeadPrediction:
    settings: BeadSettings
    process: str | None
    area_mm2: Value
    width_mm: Value | None
    crown_mm: Value | None
    pitch_mm: Value | None
    section: BeadCrossSection | None
    profile_reason: str
    split_provenance: str
    split_basis: str
    neighbour: dict | None
    layer_pitch: dict | None
    wet_out: dict
    ctwd_note: str
    wfs_range: dict
    warnings: tuple[str, ...]
    caveat: str = CAVEAT

    def to_dict(self) -> dict:
        xs, s = self.section, self.settings
        out = {
            "ok": True, "process": self.process,
            "settings": {"wire_dia_mm": _r(s.wire_dia_mm), "wfs_ipm": s.wfs_ipm,
                         "travel_mm_min": s.travel_mm_min, "ctwd_mm": s.ctwd_mm,
                         "interpass_c": s.interpass_c, "preset": s.preset.id if s.preset else None},
            "area_mm2": self.area_mm2.to_dict(),
            "width_mm": self.width_mm.to_dict() if self.width_mm else None,
            "crown_mm": self.crown_mm.to_dict() if self.crown_mm else None,
            "pitch_mm": self.pitch_mm.to_dict() if self.pitch_mm else None,
            "profile": {"name": xs.profile.name, "reason": self.profile_reason} if xs else None,
            "split": {"provenance": self.split_provenance, "basis": self.split_basis},
            "outline": [[_r(a), _r(b)] for a, b in xs.outline(33)] if xs else [],
            "neighbour": self.neighbour, "layer_pitch": self.layer_pitch,
            "wet_out": self.wet_out, "ctwd_note": self.ctwd_note, "wfs_range": self.wfs_range,
            "warnings": list(self.warnings), "caveat": self.caveat,
        }
        if xs and s.field_width_mm is not None and s.field_height_mm is not None:

            out["slab"] = {"width_mm": s.field_width_mm, "height_mm": s.field_height_mm,
                           "width_delta_mm": _r(s.field_width_mm - xs.width_mm),
                           "top_delta_mm": _r(s.field_height_mm - xs.height_mm)}
        return out


def _derived(provenance: str) -> str:

    return FITTED if provenance == MEASURED else provenance


def _band(value: float, provenance: str, tol_mm: float) -> tuple[float, float]:
    if provenance == MEASURED:
        return max(value - tol_mm, 1e-6), value + tol_mm
    return value * (1 - DEFAULT_BAND_FRACTION), value * (1 + DEFAULT_BAND_FRACTION)


def predict(settings: BeadSettings) -> BeadPrediction:

    s, warnings = settings, []
    process = s.process or (s.preset.process if s.preset else None)
    rng, rng_source = pendant_wfs_range(process, s.wire_dia_mm, s.filler)
    if rng and not rng[0] <= s.wfs_ipm <= rng[1]:
        warnings.append(f"Wire feed {s.wfs_ipm:g} in/min is outside the pendant's {rng[0]:g}-{rng[1]:g} "
                        f"in/min for {rng_source}; the pendant will not accept it.")
    split = _split(process, s.wire_dia_mm, s.preset, warnings)
    mass = mass_area_mm2(s.wire_dia_mm, s.wfs_ipm, s.travel_mm_min)
    measured_here = split.preset is not None and _on_schedule(split.preset, s)
    xs, shape_note = None, ""
    if measured_here:
        p = split.preset
        xs = BeadCrossSection.measured(p.bead_width_mm, p.crown_height_mm, source=p.id, profile=split.profile)
        area = p.bead_height_mm * p.bead_width_mm
        area_v = Value(area, *_band_area(area, MEASURED, xs), MEASURED, f"sectioned area of {p.id}")
        provenance, basis = MEASURED, f"measured section of {p.id} on its own schedule"
    else:
        area = mass * split.retention
        if split.provenance == FITTED:
            area_v = Value(area, *_band_area(area, FITTED, None), FITTED,
                           f"mass balance x {split.retention:.0%} retention measured on {split.preset.id}")
        else:
            area_v = Value(area, area * RETENTION_BAND[0], area * RETENTION_BAND[1], NOMINAL,
                           "mass balance, wire area x WFS / travel at 100 % retention")
        provenance, basis = split.provenance, split.basis
        try:
            xs = _section(area, split, s.wire_dia_mm)
        except ValueError as exc:
            shape_note = str(exc)
            warnings.append(f"No bead shape: {exc}")
    wet = {"applied": False, "interpass_c": s.interpass_c, "reference_c": REFERENCE_INTERPASS_C, "note": ""}
    if s.interpass_c is not None and xs is not None:
        try:
            xs = wet_out(xs, s.interpass_c, REFERENCE_INTERPASS_C)
            wet.update(applied=True, note=f"Wet-out applied at {s.interpass_c:g} C (constant area).")
            provenance, basis = _derived(provenance), f"{basis}; wet-out at {s.interpass_c:g} C"
        except ValueError as exc:
            wet["note"] = "Wet-out not applied: " + str(exc).split(". ")[0] + "."
    ctwd_note = ""
    if s.ctwd_mm is not None:
        ref = split.preset.weld_ctwd_mm if split.preset else None
        if ref is not None and abs(s.ctwd_mm - ref) > CTWD_TOL_MM and xs is not None:
            try:
                width = arcparams.width_for_ctwd(xs.width_mm, s.ctwd_mm - ref)
                xs = BeadCrossSection.from_area_and_width(xs.area_mm2, width, profile=xs.profile)
                provenance, ctwd_note = _derived(provenance), f"Width moved for CTWD {s.ctwd_mm:g} vs {ref:g} mm."
            except ValueError:
                ctwd_note = (f"CTWD {s.ctwd_mm:g} mm differs from the {ref:g} mm {split.preset.id} was "
                             "measured at; its effect on width is unmeasured, so the split is unchanged.")
        else:
            ctwd_note = ("CTWD does not change the deposited area, and its effect on width is unmeasured "
                         "(arcparams.width_for_ctwd).")
    width_v = crown_v = pitch_v = neighbour = layer = None
    if xs is not None:
        tw, tc = MEASURED_BAND_MM
        width_v = Value(xs.width_mm, *_band(xs.width_mm, provenance, tw), provenance, basis)
        crown_v = Value(xs.height_mm, *_band(xs.height_mm, provenance, tc), provenance,
                        f"{xs.profile.name} crown; {basis}")
        pitch_v = Value(area_v.value / xs.width_mm, area_v.low / width_v.high, area_v.high / width_v.low,
                        provenance, "area / width")
        neighbour = _neighbour(xs, s.layout)
        layer = _layer_pitch(area_v.value, xs.width_mm, s)
        warnings.extend(x for x in (neighbour["note"], layer["note"]) if x)
    return BeadPrediction(
        settings=s, process=process, area_mm2=area_v, width_mm=width_v, crown_mm=crown_v,
        pitch_mm=pitch_v, section=xs, profile_reason=split.profile_reason if xs else shape_note,
        split_provenance=provenance, split_basis=basis, neighbour=neighbour, layer_pitch=layer,
        wet_out=wet, ctwd_note=ctwd_note,
        wfs_range={"ipm": list(rng) if rng else None, "source": rng_source},
        warnings=tuple(warnings))


def _band_area(area: float, provenance: str, xs: BeadCrossSection | None) -> tuple[float, float]:
    if provenance == MEASURED and xs is not None:
        rel = MEASURED_BAND_MM[0] / xs.width_mm + MEASURED_BAND_MM[1] / xs.height_mm
        return area * (1 - rel), area * (1 + rel)
    return area * (1 - DEFAULT_BAND_FRACTION), area * (1 + DEFAULT_BAND_FRACTION)


def match_preset(presets, *, wire_dia_mm: float, wfs_ipm: float, travel_mm_min: float,
                 filler: str | None = None) -> BeadPreset | None:

    for p in presets:
        if (math.isclose(p.wire_dia_mm, wire_dia_mm, abs_tol=1e-3)
                and (filler is None or _filler_key(p.material) == filler)
                and abs(p.wfs_ipm - wfs_ipm) <= WFS_TOL_IPM
                and abs(p.travel_mm_min - travel_mm_min) <= TRAVEL_TOL_MM_MIN):
            return p
    return None


class Infeasible(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    width_mm: float | None = None
    height_mm: float | None = None

    def __post_init__(self):
        if self.width_mm is None and self.height_mm is None:
            raise ValueError("give a target width, height, or both")
        for name, value in (("target width", self.width_mm), ("target height", self.height_mm)):
            if value is not None:
                _finite(name, value)


@dataclass(frozen=True)
class Constraints:
    wire_dia_mm: float
    process: str | None = None
    filler: str | None = None
    current_wfs_ipm: float | None = None
    current_travel_mm_min: float | None = None
    preset: BeadPreset | None = None
    presets: tuple = ()
    travel_range_mm_min: tuple[float, float] = TRAVEL_WINDOW_MM_MIN
    limit: int = 5


@dataclass(frozen=True)
class Setting:
    wfs_ipm: float
    travel_mm_min: float
    width_mm: float
    height_mm: float
    crown_mm: float
    area_mm2: float
    provenance: str
    distance: float
    nearest_preset: str | None
    nearest_preset_label: str | None
    note: str

    def to_dict(self) -> dict:
        return {k: (_r(v) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


def _distance(wfs, travel, ref_wfs, ref_travel) -> float:

    return math.hypot(math.log(wfs / ref_wfs), math.log(travel / ref_travel))


def _nearest(presets, process, wire_dia_mm, filler, wfs, travel) -> BeadPreset | None:
    pool = [p for p in presets if math.isclose(p.wire_dia_mm, wire_dia_mm, abs_tol=1e-3)
            and (process is None or p.process == process)
            and (filler is None or _filler_key(p.material) == filler)]
    return min(pool, key=lambda p: (_distance(wfs, travel, p.wfs_ipm, p.travel_mm_min), p.id), default=None)


def suggest(target: Target, c: Constraints) -> list[Setting]:


    _finite("wire diameter", c.wire_dia_mm)
    process = c.process or (c.preset.process if c.preset else None)
    warnings: list[str] = []
    split = _split(process, c.wire_dia_mm, c.preset, warnings)
    k = split.profile.area_coefficient
    if split.provenance == NOMINAL and abs(c.wire_dia_mm - arcparams.WIRE_035_MM) < 1e-3:
        raise Infeasible(f"No bead shape is seeded for {arcparams.WIRE_035_MM} mm (0.035 in) wire, so no "
                         "width or height can be targeted. Section a test bead to measure it.")
    w_t, p_t = target.width_mm, target.height_mm
    notes = []
    if w_t is not None and p_t is not None:
        area = w_t * p_t
        w_model = math.sqrt(split.aspect * area / k)
        if abs(w_model / w_t - 1) > 0.05:
            notes.append(f"WFS and travel set only the area: at {area:.1f} mm² this model's split gives "
                         f"{w_model:.2f} mm wide x {area / w_model:.2f} mm pitch, not {w_t:g} x {p_t:g}.")
    elif w_t is not None:
        area = k * w_t * w_t / split.aspect
    else:
        width = p_t * split.aspect / k
        area = p_t * width
    rng, source = pendant_wfs_range(process, c.wire_dia_mm, c.filler)
    if rng is None:
        rng = WFS_SEARCH_IPM
        notes.append(f"{source[0].upper() + source[1:]}; searched {rng[0]:g}-{rng[1]:g} in/min. Check the pendant.")
    t_lo, t_hi = c.travel_range_mm_min
    wire_area = arcparams.wire_area_mm2(c.wire_dia_mm)
    per_ipm = wire_area * arcparams.INCH * split.retention
    ref_wfs = c.current_wfs_ipm or (c.preset.wfs_ipm if c.preset else sum(rng) / 2)
    ref_travel = c.current_travel_mm_min or (c.preset.travel_mm_min if c.preset else (t_lo + t_hi) / 2)
    feeds = {float(f) for f in range(int(math.ceil(rng[0] / 5) * 5), int(rng[1]) + 1, 5)}
    feeds |= {float(f) for f in (c.current_wfs_ipm, c.preset.wfs_ipm if c.preset else None,
                                 round(area * ref_travel / per_ipm)) if f is not None and rng[0] <= f <= rng[1]}
    out = []
    for wfs in sorted(feeds):
        travel = float(round(per_ipm * wfs / area))
        if not t_lo <= travel <= t_hi:
            continue
        settings = BeadSettings(c.wire_dia_mm, wfs, travel, process=process, preset=c.preset, filler=c.filler)
        pred = predict(settings)
        near = _nearest(c.presets, process, c.wire_dia_mm,
                        c.filler or (_filler_key(c.preset.material) if c.preset else None), wfs, travel)
        note = list(notes)
        if c.preset is not None and abs(wfs - c.preset.wfs_ipm) > WFS_TOL_IPM:
            note.append(f"WFS differs from ASF #{c.preset.asf}'s {c.preset.wfs_ipm:g} in/min: "
                        "needs another arc file.")
        out.append(Setting(wfs, travel, pred.width_mm.value, pred.pitch_mm.value, pred.crown_mm.value,
                           pred.area_mm2.value, pred.split_provenance,
                           _distance(wfs, travel, ref_wfs, ref_travel),
                           near.id if near else None, near.label if near else None, " ".join(note)))
    if not out:
        lo_area, hi_area = per_ipm * rng[0] / t_hi, per_ipm * rng[1] / t_lo
        what = f"{process or 'This process'} on {_wire_in(c.wire_dia_mm):g} in wire"
        if area > hi_area:
            reason = (f"needs {area:.1f} mm², more than {what} lays inside the limits: at most "
                      f"{hi_area:.1f} mm² ({rng[1]:g} in/min at {t_lo:g} mm/min)")
        elif area < lo_area:
            reason = (f"needs {area:.1f} mm², less than {what} lays inside the limits: at least "
                      f"{lo_area:.1f} mm² ({rng[0]:g} in/min at {t_hi:g} mm/min)")
        else:
            reason = f"needs {area:.1f} mm², and no whole-number setting inside the limits lands on it"
        raise Infeasible(f"No feasible setting: this bead {reason}.")
    out.sort(key=lambda x: (x.distance, x.wfs_ipm, x.travel_mm_min))
    keep = [x for x in out if x.wfs_ipm == ref_wfs][:1]
    best = out[:c.limit]
    if keep and keep[0] not in best:
        best = sorted(best[:c.limit - 1] + keep, key=lambda x: (x.distance, x.wfs_ipm, x.travel_mm_min))
    return best
