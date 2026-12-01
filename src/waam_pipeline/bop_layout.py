from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field

from .cell_lc import PLATTER_DIMENSIONS

VERSION = 1
STARTS = ("same", "alternate", "nearest")
MAX_ROWS = 8
MAX_PER_ROW = 20
MAX_BEADS = 60
MAX_JSON_BYTES = 16384

CORNER_CLEAR_MM = 15.0
_LABEL = re.compile(r"([A-H])([1-9][0-9]?)")
_PRESET_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_LIMITS = {
    "length_mm": (10.0, 2000.0), "width_mm": (10.0, 2000.0), "thickness_mm": (0.0, 100.0),
    "bead_length_mm": (1.0, 1000.0), "pitch_mm": (1.0, 300.0), "row_spacing_mm": (1.0, 2000.0),
    "margin_mm": (0.0, 100.0),
}


@dataclass(frozen=True)
class Plate:
    length_mm: float = PLATTER_DIMENSIONS[0]
    width_mm: float = PLATTER_DIMENSIONS[1]
    thickness_mm: float = PLATTER_DIMENSIONS[2]


@dataclass(frozen=True)
class Grid:
    rows: int = 1
    per_row: int = 4
    length_mm: float = 101.6
    pitch_mm: float = 25.0
    row_spacing_mm: float = 130.0
    angles: tuple[int, ...] = (0,)
    margin_mm: float = 15.0

    def angle(self, row: int) -> int:
        return self.angles[row] if row < len(self.angles) else self.angles[-1]


@dataclass(frozen=True)
class Override:
    length_mm: float | None = None
    preset: str | None = None
    asf: int | None = None
    skip: bool = False


@dataclass(frozen=True)
class Layout:
    plate: Plate = Plate()
    grid: Grid = Grid()
    start: str = "same"
    beads: dict[str, Override] = field(default_factory=dict)


@dataclass(frozen=True)
class Bead:
    label: str
    row: int
    index: int
    start: tuple[float, float]
    end: tuple[float, float]
    length_mm: float
    preset: str | None
    asf: int | None
    skip: bool


def label(row: int, index: int) -> str:
    return f"{chr(ord('A') + row)}{index + 1}"


def _number(raw, name, where):
    low, high = _LIMITS[name]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) \
            or not low <= raw <= high:
        raise ValueError(f"BOP layout {where}: enter {low:g} to {high:g} mm")
    return float(raw)


def _count(raw, high, where):
    if type(raw) is not int or not 1 <= raw <= high:
        raise ValueError(f"BOP layout {where}: enter a whole number from 1 to {high}")
    return raw


def _keys(raw, allowed, where):
    if not isinstance(raw, dict):
        raise ValueError(f"BOP layout {where} must be an object")
    extra = set(raw) - set(allowed)
    if extra:
        raise ValueError(f"BOP layout {where}: unknown {', '.join(sorted(extra))}")


def from_dict(raw) -> Layout:
    _keys(raw, ("version", "plate", "grid", "start", "beads"), "")
    if raw.get("version", VERSION) != VERSION:
        raise ValueError(f"BOP layout: version must be {VERSION}")
    p = raw.get("plate", {})
    _keys(p, ("length_mm", "width_mm", "thickness_mm"), "plate")
    d = Plate()
    plate = Plate(_number(p.get("length_mm", d.length_mm), "length_mm", "plate length"),
                  _number(p.get("width_mm", d.width_mm), "width_mm", "plate width"),
                  _number(p.get("thickness_mm", d.thickness_mm), "thickness_mm", "plate thickness"))
    g = raw.get("grid", {})
    _keys(g, ("rows", "per_row", "length_mm", "pitch_mm", "row_spacing_mm", "angles", "margin_mm"), "grid")
    dg = Grid()
    rows = _count(g.get("rows", dg.rows), MAX_ROWS, "rows")
    per_row = _count(g.get("per_row", dg.per_row), MAX_PER_ROW, "beads per row")
    if rows * per_row > MAX_BEADS:
        raise ValueError(f"BOP layout: at most {MAX_BEADS} beads on one plate")
    angles = g.get("angles", list(dg.angles))
    if not isinstance(angles, list) or not 1 <= len(angles) <= rows \
            or any(type(a) is not int or a not in (0, 90) for a in angles):
        raise ValueError("BOP layout row angles: 0 or 90 for each row, at most one per row")
    grid = Grid(rows, per_row,
                _number(g.get("length_mm", dg.length_mm), "bead_length_mm", "bead length"),
                _number(g.get("pitch_mm", dg.pitch_mm), "pitch_mm", "bead pitch"),
                _number(g.get("row_spacing_mm", dg.row_spacing_mm), "row_spacing_mm", "row spacing"),
                tuple(angles),
                _number(g.get("margin_mm", dg.margin_mm), "margin_mm", "edge margin"))
    start = raw.get("start", "same")
    if start not in STARTS:
        raise ValueError(f"BOP layout start: choose {', '.join(STARTS)}")
    overrides = raw.get("beads", {})
    if not isinstance(overrides, dict):
        raise ValueError("BOP layout beads must be an object keyed by bead label")
    beads = {}
    for name, o in overrides.items():
        m = _LABEL.fullmatch(name)
        if not m or ord(m[1]) - ord("A") >= rows or int(m[2]) > per_row:
            raise ValueError(f"BOP layout bead {name!r} is not on the {rows} x {per_row} grid")
        _keys(o, ("length_mm", "preset", "asf", "skip"), f"bead {name}")
        length = o.get("length_mm")
        preset, asf, skip = o.get("preset"), o.get("asf"), o.get("skip", False)
        if length is not None:
            length = _number(length, "bead_length_mm", f"bead {name} length")
        if preset is not None and (not isinstance(preset, str) or not _PRESET_ID.fullmatch(preset)):
            raise ValueError(f"BOP layout bead {name}: preset must be a bead preset id")
        if asf is not None and (type(asf) is not int or not 1 <= asf <= 1000):
            raise ValueError(f"BOP layout bead {name}: ASF# is a whole number from 1 to 1000")
        if preset is not None and asf is not None:
            raise ValueError(f"BOP layout bead {name}: give a preset or an ASF#, not both")
        if type(skip) is not bool:
            raise ValueError(f"BOP layout bead {name}: skip must be true or false")
        beads[name] = Override(length, preset, asf, skip)
    return Layout(plate, grid, start, beads)


def _num(v: float):
    return int(v) if float(v).is_integer() else float(v)


def to_dict(layout: Layout) -> dict:

    p, g = layout.plate, layout.grid
    beads = {}
    for name in sorted(layout.beads, key=_order):
        o = layout.beads[name]
        entry = {k: v for k, v in (("length_mm", None if o.length_mm is None else _num(o.length_mm)),
                                   ("preset", o.preset), ("asf", o.asf)) if v is not None}
        if o.skip:
            entry["skip"] = True
        if entry:
            beads[name] = entry
    return {"version": VERSION,
            "plate": {"length_mm": _num(p.length_mm), "width_mm": _num(p.width_mm),
                      "thickness_mm": _num(p.thickness_mm)},
            "grid": {"rows": g.rows, "per_row": g.per_row, "length_mm": _num(g.length_mm),
                     "pitch_mm": _num(g.pitch_mm), "row_spacing_mm": _num(g.row_spacing_mm),
                     "angles": list(g.angles), "margin_mm": _num(g.margin_mm)},
            "start": layout.start, "beads": beads}


def _order(name: str):
    m = _LABEL.fullmatch(name)
    return (m[1], int(m[2])) if m else (name, 0)


def to_json(layout: Layout) -> str:
    return json.dumps(to_dict(layout), sort_keys=True, separators=(",", ":"))


def from_json(text) -> Layout:
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_JSON_BYTES:
        raise ValueError(f"BOP layout must be JSON of at most {MAX_JSON_BYTES} bytes")
    try:
        raw = json.loads(text)
    except ValueError:
        raise ValueError("BOP layout is not valid JSON") from None
    return from_dict(raw)


def default_layout(plate: Plate | None = None) -> Layout:
    return Layout(plate=plate or Plate())


def beads(layout: Layout) -> list[Bead]:

    g = layout.grid
    out, previous, k = [], None, 0
    for r in range(g.rows):
        cx = (r - (g.rows - 1) / 2.0) * g.row_spacing_mm
        vertical = g.angle(r) == 90
        for j in range(g.per_row):
            name = label(r, j)
            o = layout.beads.get(name, Override())
            across = (j - (g.per_row - 1) / 2.0) * g.pitch_mm
            half = (o.length_mm if o.length_mm is not None else g.length_mm) / 2.0
            x, y = (cx + across, 0.0) if vertical else (cx, across)
            a, b = ((x, y - half), (x, y + half)) if vertical else ((x - half, y), (x + half, y))
            if not o.skip:
                if layout.start == "alternate" and k % 2:
                    a, b = b, a
                elif layout.start == "nearest" and previous is not None \
                        and math.dist(previous, b) < math.dist(previous, a) - 1e-9:
                    a, b = b, a
                previous, k = b, k + 1
            out.append(Bead(name, r, j, a, b, 2.0 * half, o.preset, o.asf, o.skip))
    return out


def welded(layout: Layout) -> list[Bead]:
    return [b for b in beads(layout) if not b.skip]


def pivot(layout: Layout) -> tuple[float, float]:

    pts = [p for b in welded(layout) for p in (b.start, b.end)]
    if not pts:
        return 0.0, 0.0
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0


def _segment_gap(a, b, c, d) -> float:

    def point(p, q, r):
        qx, qy, rx, ry = q[0] - p[0], q[1] - p[1], r[0] - p[0], r[1] - p[1]
        n = qx * qx + qy * qy
        t = 0.0 if n == 0 else max(0.0, min(1.0, (rx * qx + ry * qy) / n))
        return math.hypot(rx - t * qx, ry - t * qy)

    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])
    if cross(a, b, c) * cross(a, b, d) < 0 and cross(c, d, a) * cross(c, d, b) < 0:
        return 0.0
    return min(point(a, b, c), point(a, b, d), point(c, d, a), point(c, d, b))


def schedule(layout: Layout, *, bead_width_mm: float, feed_mm_min: float,
             presets: dict | None = None) -> list[dict]:

    presets = presets or {}
    rows = []
    for layer, b in enumerate(welded(layout)):
        p = None
        if b.preset is not None:
            p = presets.get(b.preset)
            if p is None:
                raise ValueError(f"BOP bead {b.label}: no bead preset {b.preset!r}")
        rows.append({"label": b.label, "layer": layer, "length_mm": b.length_mm,
                     "preset": b.preset, "asf": p["asf"] if p else b.asf,
                     "travel_mm_min": float(p["travel_mm_min"]) if p else float(feed_mm_min),
                     "width_mm": float(p["bead_width_mm"]) if p else float(bead_width_mm),
                     "start": list(b.start), "end": list(b.end)})
    return rows


def check(layout: Layout, rows: list[dict], *, corners=None) -> list[str]:


    if not rows:
        raise ValueError("BOP layout: every bead is skipped; weld at least one")
    hx = layout.plate.length_mm / 2.0 - layout.grid.margin_mm
    hy = layout.plate.width_mm / 2.0 - layout.grid.margin_mm
    for r in rows:
        w = r["width_mm"] / 2.0
        for x, y in (r["start"], r["end"]):
            if abs(x) + w > hx + 1e-6 or abs(y) + w > hy + 1e-6:
                raise ValueError(f"BOP bead {r['label']} runs into the {layout.grid.margin_mm:g} mm space left at the "
                                 "plate edges; shorten it, move the rows or enlarge the plate")
        for i, c in enumerate(corners or (), 1):
            gap = _segment_gap(r["start"], r["end"], c, c) - w
            if gap < CORNER_CLEAR_MM - 1e-6:
                raise ValueError(f"BOP bead {r['label']} passes {max(gap, 0.0):.1f} mm from registration "
                                 f"corner {i}; keep {CORNER_CLEAR_MM:g} mm clear so it can be re-touched")
    warnings = []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            need = (a["width_mm"] + b["width_mm"]) / 2.0
            gap = _segment_gap(a["start"], a["end"], b["start"], b["end"])
            if gap < need - 1e-6:
                warnings.append(f"{a['label']} and {b['label']} are {gap:.1f} mm apart, under their "
                                f"{need:g} mm bead width: they will touch")
    return warnings


def arc_schedule(rows: list[dict], default_asf: int | None = None) -> str:


    if not any(r["asf"] is not None for r in rows):
        return ""
    numbers = [r["asf"] if r["asf"] is not None else default_asf for r in rows]
    if any(n is None for n in numbers):
        return ""
    parts, first = [], 0
    for i in range(1, len(numbers) + 1):
        if i == len(numbers) or numbers[i] != numbers[first]:
            span = f"{first}" if i - 1 == first else f"{first}-{i - 1}"
            parts.append(f"{span}:{numbers[first]}")
            first = i
    return ";".join(parts)
