from __future__ import annotations

from dataclasses import asdict, dataclass
import math

import numpy as np

from .toolpath import Move, Toolpath

PATTERNS = ("lines", "concentric", "none")
PASS_ORDERS = ("nearest", "outside_in", "inside_out")
REGIONS = ("perimeter", "inset", "infill")
MAX_MOVES = 30_000
_SCALE = 1e4
_ARC_TOLERANCE_MM = 0.05
_EDGE_MM = 0.01
_MISSING = ("Solid fill needs the pyclipper package, which is not installed on this server. "
            "Ask the server owner to install it: pip install pyclipper (deployment documentation).")


class FillError(ValueError):
    pass


@dataclass(frozen=True)
class FillOptions:
    bead_width_mm: float
    contours: int = 2
    stepover_percent: float = 75.0
    pattern: str = "lines"
    angle_deg: float = 0.0
    angle_rotation_deg: float = 90.0
    travel_lift_mm: float = 5.0
    pass_order: str = "nearest"

    def __post_init__(self):
        for key, low, high in (("bead_width_mm", .1, 100), ("stepover_percent", 10, 100),
                               ("angle_deg", -360, 360), ("angle_rotation_deg", -360, 360),
                               ("travel_lift_mm", .1, 100)):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
                    or not low <= value <= high:
                raise FillError(f"Fill the inside {key}: enter {low:g}–{high:g}")
        if isinstance(self.contours, bool) or not isinstance(self.contours, int) or not 1 <= self.contours <= 20:
            raise FillError("Outline passes: enter a whole number from 1 to 20")
        if self.pattern not in PATTERNS:
            raise FillError("Fill pattern: choose lines, concentric or none")
        if self.pass_order not in PASS_ORDERS:
            raise FillError("Weld order: choose nearest, outside_in or inside_out")

    @property
    def spacing_mm(self) -> float:
        return self.bead_width_mm * self.stepover_percent / 100


def _clipper():
    try:
        import pyclipper
    except ImportError:
        raise FillError(_MISSING) from None
    return pyclipper


def _version() -> str | None:
    from importlib import metadata
    try:
        return metadata.version("pyclipper")
    except metadata.PackageNotFoundError:
        return None


def availability() -> dict:
    try:
        _clipper()
    except FillError as exc:
        return {"available": False, "package": "pyclipper", "version": None, "message": str(exc)}
    return {"available": True, "package": "pyclipper", "version": _version(),
            "message": "Built-in solid fill available."}


def require() -> None:
    _clipper()


def _ints(points) -> list:
    return np.rint(np.asarray(points, float)[:, :2] * _SCALE).astype(np.int64).tolist()


def _length(loop: np.ndarray) -> float:
    return float(np.linalg.norm(np.roll(loop, -1, axis=0) - loop, axis=1).sum())


def _outline(pc, loops) -> list:

    return pc.SimplifyPolygons([_ints(loop) for loop in loops], pc.PFT_EVENODD)


def _offset(pc, outline, depth_mm: float, open_mm: float = 0.0) -> list[np.ndarray]:


    if not outline:
        return []
    offset = pc.PyclipperOffset()
    offset.ArcTolerance = _ARC_TOLERANCE_MM * _SCALE
    offset.AddPaths(outline, pc.JT_ROUND, pc.ET_CLOSEDPOLYGON)
    paths = offset.Execute(-(depth_mm + open_mm) * _SCALE)
    if open_mm and paths:
        grow = pc.PyclipperOffset()
        grow.MiterLimit = 10.0
        grow.AddPaths(paths, pc.JT_MITER, pc.ET_CLOSEDPOLYGON)
        paths = grow.Execute(open_mm * _SCALE)
    return [np.asarray(path, float) / _SCALE for path in paths if len(path) >= 3]


def _rings(pc, outline, depth_mm: float, bead_mm: float, open_mm: float) -> list[np.ndarray]:

    return [loop for loop in _offset(pc, outline, depth_mm, open_mm) if _length(loop) >= bead_mm]


def _edges(loops) -> np.ndarray:

    if not loops:
        return np.zeros((0, 4))
    return np.concatenate([np.hstack([loop, np.roll(loop, -1, axis=0)]) for loop in loops])


def _raster(true_region, clip_region, link_region, spacing: float, angle_deg: float) -> list[np.ndarray]:


    if not true_region:
        return []
    theta = math.radians(angle_deg)
    frame = np.array([[math.cos(theta), math.sin(theta)], [-math.sin(theta), math.cos(theta)]]).T
    across = np.concatenate([loop @ frame for loop in true_region])[:, 0]
    low, width = float(across.min()), float(np.ptp(across))
    gaps = int((width + _EDGE_MM) // spacing)
    positions = low + (width - gaps * spacing) / 2 + spacing * np.arange(gaps + 1)
    edges = _edges([loop @ frame for loop in clip_region])
    x1, y1, x2, y2 = edges.T
    lines = []
    for c in positions:
        cross = (x1 >= c) != (x2 >= c)
        ys = np.sort(y1[cross] + (c - x1[cross]) * (y2[cross] - y1[cross]) / (x2[cross] - x1[cross]))
        spans = ys.reshape(-1, 2)
        lines.append([tuple(span) for span in spans if span[1] - span[0] > 1e-3])
    lx1, ly1, lx2, ly2 = (column[None, :] for column in _edges([loop @ frame for loop in link_region]).T)
    rise = np.where(ly2 != ly1, ly2 - ly1, 1.0)

    def joins(a, b) -> bool:
        gap = math.dist(a, b)
        if gap > 2 * spacing:
            return False
        count = max(2, math.ceil(gap / (spacing / 4)))
        t = (np.arange(1, count) / count)[:, None]
        px, py = (np.asarray(a) + t * (np.asarray(b) - np.asarray(a))).T[:, :, None]
        crossings = ((ly1 > py) != (ly2 > py)) & (px < lx1 + (py - ly1) * (lx2 - lx1) / rise)
        return bool((crossings.sum(axis=1) % 2 == 1).all())

    chains = []
    for first in range(len(lines)):
        while lines[first]:
            lo, hi = lines[first].pop(0)
            chain, k, up = [(positions[first], lo), (positions[first], hi)], first, True
            while k + 1 < len(lines):
                end, c = chain[-1], positions[k + 1]

                options = [(abs((top if up else bottom) - end[1]), j)
                           for j, (bottom, top) in enumerate(lines[k + 1]) if joins(end, (c, top if up else bottom))]
                if not options:
                    break
                lo, hi = lines[k + 1].pop(min(options)[1])
                chain += [(c, hi), (c, lo)] if up else [(c, lo), (c, hi)]
                k, up = k + 1, not up
            chains.append(np.asarray(chain) @ frame.T)
    return chains


def _seam_loop(loop: np.ndarray, seam_deg: float) -> np.ndarray:
    from .slicer import _seam_start

    return _seam_start(loop, seam_deg)


def _layer_passes(pc, loops, options: FillOptions, layer: int, seam_deg: float) -> tuple[list[dict], int]:

    w, s, n = options.bead_width_mm, options.spacing_mm, options.contours
    outline = _outline(pc, loops)
    passes = []

    def ring_passes(depth, region, rank):

        rings = _rings(pc, outline, w / 2 + depth * s, w, w / 4 if depth else 0.0)
        for loop in sorted(rings, key=lambda lp: -abs(_area(lp))):
            passes.append({"region": region, "rank": rank, "points": _seam_loop(loop, seam_deg), "closed": True})

    for k in range(n):
        ring_passes(k, "perimeter" if k == 0 else "inset", k)
    if options.pattern == "concentric":
        k = n
        while True:
            before = len(passes)
            ring_passes(k, "infill", k)
            if len(passes) == before:
                break
            k += 1
    elif options.pattern == "lines":
        depth = w / 2 + n * s
        chains = _raster(_offset(pc, outline, depth), _offset(pc, outline, depth - _EDGE_MM),
                         _offset(pc, outline, depth - s / 4), s,
                         options.angle_deg + layer * options.angle_rotation_deg)
        passes += [{"region": "infill", "rank": n, "points": chain, "closed": False} for chain in chains]
    starts = [p["points"][0] for p in passes if p["region"] == "perimeter"]
    bare = sum(1 for path in outline if pc.Orientation(path)
               and not any(pc.PointInPolygon(_ints([q])[0], path) for q in starts))
    return passes, bare


def _area(loop: np.ndarray) -> float:
    return 0.5 * float(np.sum(loop[:, 0] * np.roll(loop[:, 1], -1) - loop[:, 1] * np.roll(loop[:, 0], -1)))


def _stages(passes: list[dict], order: str) -> list[list[dict]]:

    if order == "nearest":
        keys = [REGIONS.index(p["region"]) for p in passes]
    else:
        keys = [p["rank"] if p["closed"] else math.inf for p in passes]
    stages = [[p for p, key in zip(passes, keys) if key == value] for value in sorted(set(keys))]
    return stages[::-1] if order == "inside_out" else stages


def _nearest_first(stage: list[dict], point) -> list[tuple[np.ndarray, bool, str]]:

    pending, out = list(stage), []
    while pending:
        if point is None:
            best, flip = 0, False
        else:
            best, flip, best_d = 0, False, float("inf")
            for i, p in enumerate(pending):
                ends = (p["points"][0],) if p["closed"] else (p["points"][0], p["points"][-1])
                for e, end in enumerate(ends):
                    d = float(np.hypot(*(end - point)))
                    if d < best_d - 1e-9:
                        best, flip, best_d = i, e == 1, d
        p = pending.pop(best)
        points = p["points"][::-1] if flip else p["points"]
        out.append((points, p["closed"], p["region"]))
        point = points[0] if p["closed"] else points[-1]
    return out


def fill_toolpath(layer_loops: list[list[np.ndarray]], layer_height_mm: float, feed_mm_min: float,
                  seam_rotation_deg_per_layer: float, options: FillOptions, *,
                  input_height_mm: float | None = None) -> Toolpath:


    pc = _clipper()
    tp = Toolpath()
    moves = tp.moves
    bare_total, bare_layer = 0, None
    for k, loops in enumerate(layer_loops):
        z = (k + 1) * layer_height_mm
        for loop in loops:
            if np.linalg.norm(loop[0] - loop[-1]) >= 1.0:
                raise FillError(f"Fill the inside needs closed sections; Layer {k + 1} of {len(layer_loops)} has an "
                                "open contour. Repair the mesh, or slice with Fill the inside off")
        passes, bare = _layer_passes(pc, [lp[:, :2] for lp in loops], options, k, k * seam_rotation_deg_per_layer)
        if not passes:
            raise FillError(f"Solid fill: Layer {k + 1} of {len(layer_loops)} has no section wider than the "
                            f"{options.bead_width_mm:g} mm bead. Slice thin walls with Solid fill off")
        if bare:
            bare_total += bare
            bare_layer = k if bare_layer is None else bare_layer
        point = np.asarray(moves[-1].target[:2]) if moves else None
        for stage in _stages(passes, options.pass_order):
            for points, closed, region in _nearest_first(stage, point):
                x, y = float(points[0][0]), float(points[0][1])
                if moves:
                    last = moves[-1]
                    lift = max(last.z, z) + options.travel_lift_mm
                    moves.append(Move(last.x, last.y, lift, None, False, k, len(moves) + 1))
                    if math.hypot(x - last.x, y - last.y) > 1e-6:
                        moves.append(Move(x, y, lift, None, False, k, len(moves) + 1))
                moves.append(Move(x, y, z, None, False, k, len(moves) + 1))
                for px, py in list(points[1:]) + ([points[0]] if closed else []):
                    moves.append(Move(float(px), float(py), z, feed_mm_min, True, k, len(moves) + 1, region=region))
                point = np.asarray(moves[-1].target[:2])
            if len(moves) > MAX_MOVES:
                raise FillError(f"Fill the inside: more than {MAX_MOVES:,} moves. Increase Space between weld lines "
                                "or Height each layer adds, or simplify the part")
    lengths = dict.fromkeys(REGIONS, 0.0)
    for a, b in zip(moves, moves[1:]):
        if b.deposit:
            lengths[b.region] += math.dist(a.target, b.target)
    tp.meta["fill"] = {
        "fill": asdict(options), "spacing_mm": options.spacing_mm,
        "region_length_mm": {key: round(value, 3) for key, value in lengths.items()},
        "input_height_mm": input_height_mm,
        "build_height_mm": max(m.z for m in moves if m.deposit),
        "unfilled_strip": unfilled_strip(tp, options),
        "narrow_sections": {"count": bare_total, "layer": bare_layer} if bare_total else None,
        "clipper": f"pyclipper {_version() or 'unknown version'}",
    }
    return tp


def _inside(points, edges) -> np.ndarray:

    px, py = points[:, 0], points[:, 1]
    inside = np.zeros(len(points), bool)
    for x1, y1, x2, y2 in edges:
        if y1 != y2:
            inside ^= ((y1 > py) != (y2 > py)) & (px < x1 + (py - y1) * (x2 - x1) / (y2 - y1))
    return inside


def _nearest(points, segments) -> np.ndarray:

    best = np.full(len(points), np.inf)
    px, py = points[:, :1], points[:, 1:]
    chunk = max(8, 200_000 // max(len(points), 1))
    for i in range(0, len(segments), chunk):
        x1, y1, x2, y2 = segments[i:i + chunk].T
        dx, dy = x2 - x1, y2 - y1
        t = np.clip(((px - x1) * dx + (py - y1) * dy) / np.maximum(dx * dx + dy * dy, 1e-12), 0, 1)
        best = np.minimum(best, np.hypot(px - x1 - t * dx, py - y1 - t * dy).min(axis=1))
    return best


def _covered(xs, ys, step, segments, radius) -> np.ndarray:


    count = (np.hypot(*(segments[:, 2:] - segments[:, :2]).T) // (2 * radius)).astype(int) + 1
    owner = np.repeat(np.arange(len(segments)), count)
    k = np.arange(count.sum()) - np.repeat(np.cumsum(count) - count, count)
    start, delta = segments[owner, :2], segments[owner, 2:] - segments[owner, :2]
    a = start + delta * (k / count[owner])[:, None]
    b = start + delta * ((k + 1) / count[owner])[:, None]
    reach = np.arange(-int(np.ceil(2 * radius / step)) - 1, int(np.ceil(2 * radius / step)) + 2)
    covered = np.zeros((len(ys), len(xs)), bool)
    for c in range(0, len(a), 512):
        pa, d = a[c:c + 512, :, None, None], (b - a)[c:c + 512, :, None, None]
        mid = (pa + d / 2)[:, :, 0, 0]
        i = np.rint((mid[:, 0] - xs[0]) / step).astype(int)[:, None, None] + reach[None, None, :]
        j = np.rint((mid[:, 1] - ys[0]) / step).astype(int)[:, None, None] + reach[None, :, None]
        i, j = np.broadcast_arrays(i, j)
        rx, ry = xs[0] + i * step - pa[:, 0], ys[0] + j * step - pa[:, 1]
        t = np.clip((rx * d[:, 0] + ry * d[:, 1]) / np.maximum(d[:, 0] ** 2 + d[:, 1] ** 2, 1e-12), 0, 1)
        near = np.hypot(rx - t * d[:, 0], ry - t * d[:, 1]) <= radius
        near &= (i >= 0) & (i < len(xs)) & (j >= 0) & (j < len(ys))
        covered[j[near], i[near]] = True
    return covered


def unfilled_strip(tp: Toolpath, options, *, max_layers: int = 12,
                   max_cells: int = 40_000) -> dict | None:


    if options.pattern == "none":
        return None
    half = options.bead_width_mm / 2
    rows = {}
    for a, b in zip(tp.moves, tp.moves[1:]):
        if b.deposit:
            rows.setdefault(b.layer, []).append((a.x, a.y, b.x, b.y, b.region == "perimeter"))
    layers = sorted(rows)
    worst, seen = None, set()
    for layer in layers[::max(1, -(-len(layers) // max_layers))]:
        table = np.array(rows[layer])
        segments, edges = table[:, :4], table[table[:, 4] > 0, :4]
        key = segments.round(3).tobytes()
        if not len(edges) or key in seen:
            continue
        seen.add(key)
        low, high = edges.reshape(-1, 2).min(axis=0), edges.reshape(-1, 2).max(axis=0)
        step = max(half / 4, float(np.sqrt(np.prod(high - low) / max_cells)))
        xs, ys = np.arange(low[0], high[0], step) + step / 2, np.arange(low[1], high[1], step) + step / 2
        if not len(xs) or not len(ys):
            continue
        uncovered = ~_covered(xs, ys, step, segments, half)
        points = np.stack(np.meshgrid(xs, ys), -1)[uncovered]
        points = points[_inside(points, edges)]
        if not len(points):
            continue
        distance = _nearest(points, segments)

        local = points[distance.argmax()] + np.stack(np.meshgrid(*[np.linspace(-step, step, 21)] * 2),
                                                     -1).reshape(-1, 2)
        local = local[_inside(local, edges)]
        width = 2 * (max(float(distance.max()), float(_nearest(local, segments).max(initial=0))) - half)
        if width > options.bead_width_mm / 8 and (worst is None or width > worst["width_mm"]):
            worst = {"width_mm": round(width, 2), "layer": int(layer)}
    return worst
