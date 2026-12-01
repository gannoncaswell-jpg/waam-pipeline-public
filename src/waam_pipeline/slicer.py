from __future__ import annotations

import re
import struct
from dataclasses import replace
from math import acos, atan2, ceil, copysign, cos, degrees, hypot, isfinite, pi, radians, sin, sqrt, tan
import operator
from itertools import repeat
from pathlib import Path

import numpy as np

from .toolpath import Move, Toolpath


def wall(
    length_mm: float,
    layers: int,
    layer_height_mm: float,
    feed_mm_min: float = 200.0,
) -> Toolpath:


    tp = Toolpath()
    x0, x1 = 0.0, length_mm
    for k in range(layers):
        z = (k + 1) * layer_height_mm
        start, end = (x0, x1) if k % 2 == 0 else (x1, x0)
        tp.moves.append(Move(start, 0.0, z, None, False, k, k * 2 + 1))
        tp.moves.append(Move(end, 0.0, z, feed_mm_min, True, k, k * 2 + 2))
    return tp


BEAD_LIFT_MM = 10.0
BEAD_ORDERS = ("serpentine", "alternate")


def _real(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and isfinite(value)


SCHEDULE_MAX_ROWS = 50
SCHEDULE_MAX_CHARS = 1000
SCHEDULE_ANGLE_MAX = 85.0
_SCHEDULE_ROW = re.compile(r"(\d+)\s*@\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:deg|°)?", re.IGNORECASE)


def parse_angle_schedule(text) -> tuple[tuple[int, float], ...]:


    if text is None:
        return ()
    if not isinstance(text, str) or len(text) > SCHEDULE_MAX_CHARS:
        raise ValueError(f"Angle schedule: enter at most {SCHEDULE_MAX_CHARS} characters")
    rows = []
    for token in re.split(r"[,;\n]", text):
        if not token.strip():
            continue
        match = _SCHEDULE_ROW.fullmatch(token.strip())
        if match is None:
            raise ValueError(f"Angle schedule: write each row as whole layers@angle, for example 5@15, 5@30; "
                             f"\"{token.strip()[:20]}\" is not one")
        rows.append((int(match.group(1)), float(match.group(2))))
    return _schedule_rows(rows)


def format_angle_schedule(rows) -> str:

    return ", ".join(f"{count}@{angle:g}" for count, angle in rows)


def _schedule_rows(rows) -> tuple[tuple[int, float], ...]:
    rows = tuple(rows or ())
    if len(rows) > SCHEDULE_MAX_ROWS:
        raise ValueError(f"Angle schedule: enter at most {SCHEDULE_MAX_ROWS} rows")
    out = []
    for row in rows:
        count, angle = row
        if type(count) is not int or not 1 <= count <= 200:
            raise ValueError("Angle schedule: each row's layers must be a whole number from 1 to 200")
        if not _real(angle) or abs(angle) > SCHEDULE_ANGLE_MAX:
            raise ValueError("Angle schedule: each row's angle must be -85 to 85 degrees from vertical; "
                             "a minus sign leans back the other way")
        out.append((count, float(angle)))
    return tuple(out)


def _overhang_counts(layers, base_layers, angle_deg) -> None:

    if type(layers) is not int or not 2 <= layers <= 200:
        raise ValueError("overhang layers must be a whole number from 2 to 200")
    if type(base_layers) is not int or not 1 <= base_layers < layers:
        raise ValueError("overhang base layers must be at least 1 and less than total layers")
    if not _real(angle_deg) or not 0 <= angle_deg <= 85:
        raise ValueError("overhang angle must be 0 to 85 degrees from vertical; 90 needs a different slicing strategy")


def _layer_angles(layers, base_layers, angle_deg, schedule) -> list[float]:

    if not schedule:
        return [0.0] * base_layers + [float(angle_deg)] * (layers - base_layers)
    total = sum(count for count, _ in schedule)
    if total != layers - base_layers:
        raise ValueError(f"Angle schedule: its rows add up to {total} layers, but Total layers minus "
                         f"Straight base layers is {layers - base_layers}; make them equal")
    angles = [0.0] * base_layers
    for count, angle in schedule:
        angles += [angle] * count
    return angles


def _schedule_meta(schedule, angles, steps, offsets) -> dict:

    return {"schedule": [[count, angle] for count, angle in schedule],
            "schedule_text": format_angle_schedule(schedule),
            "angles_deg": list(angles), "steps_mm": list(steps), "offsets_mm": list(offsets)}


def overhang_wall(length_mm: float = 80.0, layers: int = 15,
                  layer_height_mm: float = 1.9, feed_mm_min: float = 130.0,
                  *, base_layers: int = 3, angle_deg: float = 45.0,
                  follow_growth: bool = False, max_step_mm: float = 1.0,
                  schedule=None) -> Toolpath:


    for name, value in (("wall length", length_mm), ("layer height", layer_height_mm),
                        ("feed", feed_mm_min)):
        if not _real(value) or value <= 0:
            raise ValueError(f"overhang {name} must be finite and positive")
    _overhang_counts(layers, base_layers, angle_deg)
    schedule = _schedule_rows(schedule)
    if follow_growth:
        _require_step_cap(max_step_mm)
    if schedule:
        return _scheduled_wall(length_mm, layers, layer_height_mm, feed_mm_min, base_layers, schedule,
                               max_step_mm if follow_growth else None)
    step = layer_height_mm * tan(radians(angle_deg))
    if follow_growth:
        step = min(step, max_step_mm)
    lift = max(BEAD_LIFT_MM, layer_height_mm + 5.0)
    tp = _wall_moves(length_mm, [max(0, k - base_layers + 1) * step for k in range(layers)],
                     layer_height_mm, feed_mm_min, lift)
    tp.meta["overhang"] = dict(angle_deg=float(angle_deg), base_layers=base_layers, layers=layers,
                               step_mm=step, offset_mm=(layers - base_layers) * step,
                               rise_mm=(layers - base_layers) * layer_height_mm, lift_mm=lift)
    if follow_growth:
        tp.meta["overhang"].update(follow_growth=True, max_step_mm=float(max_step_mm),
                                   offsets_mm=[max(0, k - base_layers + 1) * step for k in range(layers)],
                                   side_direction=[0.0, 1.0, 0.0])
    return tp


def _wall_moves(length_mm, offsets, layer_height_mm, feed_mm_min, lift) -> Toolpath:

    tp = Toolpath()
    line = 1
    for k, y in enumerate(offsets):
        z = (k + 1) * layer_height_mm
        start, end = (0.0, length_mm) if k % 2 == 0 else (length_mm, 0.0)
        if k:
            prev = tp.moves[-1]
            tp.moves.extend((Move(prev.x, prev.y, prev.z + lift, None, False, k, line),
                             Move(start, y, z + lift, None, False, k, line + 1)))
            line += 2
        tp.moves.extend((Move(start, y, z, None, False, k, line),
                         Move(end, y, z, feed_mm_min, True, k, line + 1)))
        line += 2
    prev = tp.moves[-1]
    tp.moves.append(Move(prev.x, prev.y, prev.z + lift, None, False, len(offsets) - 1, line))
    return tp


def _require_step_cap(max_step_mm) -> None:

    if (isinstance(max_step_mm, bool) or not isinstance(max_step_mm, (int, float))
            or not isfinite(max_step_mm) or not 0.1 <= max_step_mm <= 10):
        raise ValueError("overhang step cap must be 0.1 to 10 mm")


def _steps_and_offsets(angles, layer_height_mm, cap=None):

    if cap is None:
        steps = [layer_height_mm * tan(radians(angle)) for angle in angles]
    else:
        steps = [copysign(min(layer_height_mm * tan(radians(abs(angle))), cap), angle) for angle in angles]
    offsets, total = [], 0.0
    for step in steps:
        total += step
        offsets.append(total)
    return steps, offsets


def _steepest(angles, layer_height_mm, cap=None):
    angle = max(abs(a) for a in angles)
    step = layer_height_mm * tan(radians(angle))
    return angle, step if cap is None else min(step, cap)


def _scheduled_wall(length_mm, layers, layer_height_mm, feed_mm_min, base_layers, schedule, cap) -> Toolpath:

    angles = _layer_angles(layers, base_layers, None, schedule)
    steps, offsets = _steps_and_offsets(angles, layer_height_mm, cap)
    lift = max(BEAD_LIFT_MM, layer_height_mm + 5.0)
    tp = _wall_moves(length_mm, offsets, layer_height_mm, feed_mm_min, lift)
    steepest, step = _steepest(angles, layer_height_mm, cap)
    tp.meta["overhang"] = dict(angle_deg=steepest, base_layers=base_layers, layers=layers,
                               step_mm=step, offset_mm=offsets[-1],
                               rise_mm=(layers - base_layers) * layer_height_mm, lift_mm=lift,
                               **_schedule_meta(schedule, angles, steps, offsets))
    if cap is not None:
        tp.meta["overhang"].update(follow_growth=True, max_step_mm=float(cap), side_direction=[0.0, 1.0, 0.0])
    return tp


RING_CHORD_SAG_MM = 0.1
RING_SEGMENTS = (24, 100)
RING_DIRECTIONS = ("outward", "inward")


RING_MIN_RADIUS_BEADS = 1.0


def ring_segments(radius_mm: float) -> int:

    low, high = RING_SEGMENTS
    if radius_mm <= RING_CHORD_SAG_MM:
        return low
    return min(high, max(low, ceil(pi / acos(1.0 - RING_CHORD_SAG_MM / radius_mm))))


def overhang_ring(diameter_mm: float = 100.0, layers: int = 15,
                  layer_height_mm: float = 1.9, feed_mm_min: float = 130.0,
                  *, base_layers: int = 3, angle_deg: float = 45.0, direction: str = "inward",
                  schedule=None, bead_width_mm: float = 8.6, seam_deg_per_layer: float = 25.0,
                  follow_growth: bool = False, max_step_mm: float = 1.0) -> Toolpath:


    for name, value in (("diameter", diameter_mm), ("layer height", layer_height_mm),
                        ("feed", feed_mm_min), ("bead width", bead_width_mm)):
        if not _real(value) or value <= 0:
            raise ValueError(f"overhang ring {name} must be finite and positive")
    if not _real(seam_deg_per_layer):
        raise ValueError("overhang ring seam rotation must be a finite angle")
    if direction not in RING_DIRECTIONS:
        raise ValueError("Ring direction: choose outward or inward")
    _overhang_counts(layers, base_layers, angle_deg)
    if follow_growth:
        _require_step_cap(max_step_mm)
    cap = max_step_mm if follow_growth else None
    schedule = _schedule_rows(schedule)
    angles = _layer_angles(layers, base_layers, angle_deg, schedule)
    steps, offsets = _steps_and_offsets(angles, layer_height_mm, cap)
    sign = 1.0 if direction == "outward" else -1.0
    radii = [diameter_mm / 2.0 + sign * offset for offset in offsets]
    floor = RING_MIN_RADIUS_BEADS * bead_width_mm
    for k, radius in enumerate(radii):
        if radius < floor:
            raise ValueError(f"Overhang ring: layer {k + 1} of {layers} would weld at a {radius:.1f} mm radius, "
                             f"under one bead width ({bead_width_mm:g} mm), so the bead would close the opening. "
                             "Enter a larger Ring diameter, a smaller angle or fewer inward layers")
    if cap is not None:
        reach = _ring_reach(diameter_mm / 2.0, angles, sign, cap)
        for k, (smallest, _largest) in enumerate(reach):
            if smallest < floor:
                raise ValueError(f"Overhang ring: layer {k + 1} of {layers} could weld at a {smallest:.1f} mm radius "
                                 f"if Auto follows measured growth at the {max_step_mm:g} mm Maximum lateral step, "
                                 f"under one bead width ({bead_width_mm:g} mm), so the bead would close the opening. "
                                 "Enter a larger Ring diameter, a smaller Maximum lateral step or fewer inward "
                                 "layers, or turn Follow measured growth off")
    lift = max(BEAD_LIFT_MM, layer_height_mm + 5.0)

    segments = [ring_segments(radius) for radius in (radii if cap is None else [hi for _, hi in reach])]
    tp = Toolpath()
    line = 1
    for k, (radius, count) in enumerate(zip(radii, segments)):
        z = (k + 1) * layer_height_mm
        seam = radians(seam_deg_per_layer * k)
        points = [(radius * cos(seam + 2 * pi * i / count), radius * sin(seam + 2 * pi * i / count))
                  for i in range(count)]
        x0, y0 = points[0]
        if k:
            prev = tp.moves[-1]
            tp.moves.extend((Move(prev.x, prev.y, prev.z + lift, None, False, k, line),
                             Move(x0, y0, z + lift, None, False, k, line + 1)))
            line += 2
        tp.moves.append(Move(x0, y0, z, None, False, k, line))
        line += 1
        for x, y in points[1:] + [points[0]]:
            tp.moves.append(Move(x, y, z, feed_mm_min, True, k, line))
            line += 1
    prev = tp.moves[-1]
    tp.moves.append(Move(prev.x, prev.y, prev.z + lift, None, False, layers - 1, line))
    steepest, step = _steepest(angles, layer_height_mm, cap)
    tp.meta["overhang"] = dict(
        form="ring", direction=direction, diameter_mm=float(diameter_mm),
        angle_deg=steepest, base_layers=base_layers, layers=layers, step_mm=step,
        offset_mm=offsets[-1], rise_mm=(layers - base_layers) * layer_height_mm, lift_mm=lift,
        radii_mm=radii, angles_deg=angles, steps_mm=steps, offsets_mm=offsets,
        min_radius_mm=min(radii), radius_floor_mm=floor, segments=segments,
        chord_sag_mm=max(r * (1.0 - cos(pi / n)) for r, n in zip(radii, segments)),
        seam_deg_per_layer=float(seam_deg_per_layer))
    if schedule:
        tp.meta["overhang"].update(schedule=[[count, angle] for count, angle in schedule],
                                   schedule_text=format_angle_schedule(schedule))
    if cap is not None:
        tp.meta["overhang"].update(
            follow_growth=True, max_step_mm=float(cap), plate_axes=np.eye(3).tolist(), reach_radii_mm=reach,
            reach_chord_sag_mm=max(hi * (1.0 - cos(pi / n)) for (_, hi), n in zip(reach, segments)))
    return tp


def _ring_reach(radius_mm, angles, sign, cap) -> list[list[float]]:


    smallest = largest = radius_mm
    reach = []
    for angle in angles:
        if sign * angle > 0:
            largest += cap
        elif sign * angle < 0:
            smallest -= cap
        reach.append([smallest, largest])
    return reach


def _outside_in(count: int) -> list[int]:
    order, lo, hi = [], 0, count - 1
    while lo <= hi:
        order.append(lo)
        if hi != lo:
            order.append(hi)
        lo, hi = lo + 1, hi - 1
    return order


def bead_sequence(count: int, layer: int, bead_order: str = "serpentine") -> list[int]:


    if bead_order not in BEAD_ORDERS:
        raise ValueError(f"bead order must be one of {', '.join(BEAD_ORDERS)}")
    base = list(range(count)) if bead_order == "serpentine" else _outside_in(count)
    return base if layer % 2 == 0 else base[::-1]


def multi_bead_wall(
    length_mm: float,
    layers: int,
    layer_height_mm: float,
    feed_mm_min: float = 200.0,
    *,
    thickness_mm: float,
    bead_width_mm: float,
    lift_mm: float = BEAD_LIFT_MM,
    bead_order: str = "serpentine",
    stepover_fraction: float | None = None,
) -> Toolpath:


    from . import arcparams

    if bead_order not in BEAD_ORDERS:
        raise ValueError(f"bead order must be one of {', '.join(BEAD_ORDERS)}")
    if isinstance(lift_mm, bool) or not isinstance(lift_mm, (int, float))             or not isfinite(lift_mm) or lift_mm <= 0:
        raise ValueError("wall bead lift must be a positive finite distance")
    beads = arcparams.wall_beads(thickness_mm, bead_width_mm, layer_height_mm,
                                 stepover_fraction=stepover_fraction)
    if beads.count == 1:
        tp = wall(length_mm, layers, layer_height_mm, feed_mm_min)
        tp.meta["wall_beads"] = _wall_report(beads, bead_width_mm, stepover_fraction,
                                             bead_order, [[0]] * layers)
        return tp
    half = (beads.count - 1) * beads.spacing_mm / 2.0
    across = [i * beads.spacing_mm - half for i in range(beads.count)]
    tp, line, x, y_last = Toolpath(), 1, 0.0, across[bead_sequence(beads.count, 0, bead_order)[0]]
    orders = []
    for k in range(layers):
        z = (k + 1) * layer_height_mm
        order = bead_sequence(beads.count, k, bead_order)
        orders.append(order)
        for j, index in enumerate(order):
            y = across[index]
            if j:
                tp.moves += [Move(x, y_last, z + lift_mm, None, False, k, line),
                             Move(x, y, z + lift_mm, None, False, k, line + 1)]
                line += 2
            end = length_mm if x == 0.0 else 0.0
            tp.moves += [Move(x, y, z, None, False, k, line),
                         Move(end, y, z, feed_mm_min, True, k, line + 1)]
            line += 2
            x, y_last = end, y
    tp.meta["wall_beads"] = _wall_report(beads, bead_width_mm, stepover_fraction, bead_order, orders)
    return tp


def _wall_report(beads, bead_width_mm, target, bead_order, orders) -> dict:

    from .arcparams import STEPOVER_FRACTION_RANGE

    single = beads.count == 1
    return {
        "count": beads.count,
        "spacing_mm": None if single else float(beads.spacing_mm),
        "stepover_fraction": None if single else float(beads.fraction),
        "overlap_fraction": None if single else 1.0 - float(beads.fraction),
        "overlap_mm": None if single else float(bead_width_mm) - float(beads.spacing_mm),
        "optimum": None if single else float(beads.optimum),
        "target": None if target is None else float(target),
        "window": [float(v) for v in STEPOVER_FRACTION_RANGE],
        "bead_order": bead_order,
        "orders": [list(o) for o in orders],
        "note": beads.note,
    }


THICK_SECTION_BEADS = 1.5

OVERHANG_NOTE_DEG = 30.0


SHAPE_NOTE_POINTS = 1024
SHAPE_NOTE_SEGMENTS = 384
SHAPE_NOTE_WORK = 2_000_000


SHAPE_NOTE_TOLERANCE = 0.02
SHAPE_NOTE_BULGE = 0.06


def mesh_is_closed(triangles) -> bool:

    try:
        tri = np.asarray(triangles, dtype=float)
        if tri.ndim != 3 or tri.shape[1:] != (3, 3) or len(tri) == 0:
            return False
        if not np.isfinite(tri).all():
            return False
        _, ids = np.unique(tri.reshape(-1, 3), axis=0, return_inverse=True)
        ids = ids.reshape(-1, 3)
        edges = np.concatenate([ids[:, [0, 1]], ids[:, [1, 2]], ids[:, [2, 0]]])
        _, counts = np.unique(np.sort(edges, axis=1), axis=0, return_counts=True)
        return bool(np.all(counts == 2))
    except Exception:
        return False


def _shape_paths(toolpath: Toolpath) -> tuple[dict[int, list[np.ndarray]], dict[int, list[np.ndarray]], set[int]]:

    moves = toolpath.moves
    n = len(moves)
    if n == 0:
        return {}, {}, set()

    xs = np.fromiter(map(operator.attrgetter("x"), moves), float, n)
    ys = np.fromiter(map(operator.attrgetter("y"), moves), float, n)
    layers = np.fromiter(map(operator.attrgetter("layer"), moves), int, n)
    deposits = np.fromiter(map(operator.attrgetter("deposit"), moves), bool, n)

    codes = {None: 0, "perimeter": 0, "inset": 1, "infill": 1}
    region_code = np.fromiter(map(codes.get, map(operator.attrgetter("region"), moves), repeat(2)), np.int8, n)
    outer_mask = region_code == 0
    solid_mask = region_code == 1

    solid_deposit = deposits & solid_mask
    if np.any(solid_deposit):
        solid_layers = set(np.unique(layers[solid_deposit]).tolist())
    else:
        solid_layers = set()

    coords = np.column_stack([xs, ys])

    def _extract_runs(mask: np.ndarray) -> dict[int, list[np.ndarray]]:
        if not np.any(mask):
            return {}


        is_true = mask

        prev_true = np.empty(n, dtype=bool)
        prev_true[0] = False
        prev_true[1:] = is_true[:-1]

        layer_change = np.empty(n, dtype=bool)
        layer_change[0] = True
        layer_change[1:] = layers[1:] != layers[:-1]

        starts = np.where(is_true & (~prev_true | layer_change))[0]
        if len(starts) == 0:
            return {}


        next_true = np.empty(n, dtype=bool)
        next_true[-1] = False
        next_true[:-1] = is_true[1:]

        next_layer_change = np.empty(n, dtype=bool)
        next_layer_change[-1] = True
        next_layer_change[:-1] = layers[1:] != layers[:-1]

        ends = np.where(is_true & (~next_true | next_layer_change))[0]

        result: dict[int, list[np.ndarray]] = {}
        for s_idx, e_idx in zip(starts, ends):

            poly_start = s_idx - 1 if s_idx > 0 else s_idx
            poly = coords[poly_start : e_idx + 1]
            if len(poly) >= 2:
                lay = int(layers[s_idx])
                result.setdefault(lay, []).append(poly)
        return result

    all_by_layer = _extract_runs(deposits)
    outline_by_layer = _extract_runs(deposits & outer_mask)
    return all_by_layer, outline_by_layer, solid_layers


def _toolpath_polylines_by_layer(toolpath: Toolpath, outline: bool = False) -> dict[int, list[np.ndarray]]:
    all_by_layer, outline_by_layer, _ = _shape_paths(toolpath)
    return outline_by_layer if outline else all_by_layer


def _decimate_layer(polys: list[np.ndarray], stride: int) -> tuple[list[np.ndarray], float, np.ndarray | None]:


    if stride <= 1 or not polys:
        return polys, 0.0, None
    lens = np.array([len(q) for q in polys])
    pts = np.concatenate(polys, axis=0)
    n = len(pts)
    first = np.concatenate([[0], np.cumsum(lens)[:-1]])
    last = first + lens - 1
    pid = np.repeat(np.arange(len(polys)), lens)
    keep = ((np.arange(n) - first[pid]) % stride) == 0
    keep[last] = True
    if n > 2:
        v1 = pts[1:-1] - pts[:-2]
        v2 = pts[2:] - pts[1:-1]
        dot = v1[:, 0] * v2[:, 0] + v1[:, 1] * v2[:, 1]
        sq = (v1[:, 0] ** 2 + v1[:, 1] ** 2) * (v2[:, 0] ** 2 + v2[:, 1] ** 2)

        corner = np.zeros(n, dtype=bool)
        corner[1:-1] = (sq > 1e-24) & ((dot < 0.0) | (dot * dot < 0.75 * sq))
        corner[first] = False
        corner[last] = False
        keep |= corner
    deviation = 0.0
    drop = ~keep
    if drop.any():
        idx = np.arange(n)

        before = np.maximum.accumulate(np.where(keep, idx, 0))[drop]
        after = np.minimum.accumulate(np.where(keep, idx, n - 1)[::-1])[::-1][drop]
        q, a0, ab = pts[drop], pts[before], pts[after] - pts[before]
        len2 = np.sum(ab * ab, axis=1)
        t = np.zeros(len(q))
        np.divide(np.sum((q - a0) * ab, axis=1), len2, out=t, where=len2 > 1e-12)
        np.clip(t, 0.0, 1.0, out=t)
        off = q - a0 - t[:, np.newaxis] * ab
        drop_dev = np.hypot(off[:, 0], off[:, 1])
        deviation = float(np.max(drop_dev))
    else:
        return polys, 0.0, None
    kept_pid = pid[keep]


    kept_pos = np.cumsum(keep) - 1
    seg_dev = np.zeros(int(keep.sum()) - len(polys))
    np.maximum.at(seg_dev, kept_pos[before] - pid[before], drop_dev)
    return np.split(pts[keep], np.flatnonzero(np.diff(kept_pid)) + 1), deviation, seg_dev


def _decimate(poly: np.ndarray, stride: int) -> tuple[np.ndarray, float]:

    if len(poly) <= 2 or stride <= 1:
        return poly, 0.0
    kept, deviation, _ = _decimate_layer([poly], stride)
    return kept[0], deviation


def _capped_layer(polys: list[np.ndarray]) -> tuple[list[np.ndarray], float, np.ndarray | None]:


    total = sum(len(q) for q in polys) - len(polys)

    if total <= SHAPE_NOTE_SEGMENTS or total == len(polys):
        return polys, 0.0, None
    stride = int(ceil(total / SHAPE_NOTE_SEGMENTS))
    large = [i for i, q in enumerate(polys) if len(q) > 64]
    if not large or len(large) > 32:
        return _decimate_layer(polys, stride)
    out, seg_devs, deviation = list(polys), [None] * len(polys), 0.0
    for i in large:
        k = stride
        while k >= 2:
            kept, dev, seg_dev = _decimate_layer([polys[i]], k)
            if dev <= SHAPE_NOTE_TOLERANCE:
                out[i], seg_devs[i], deviation = kept[0], seg_dev, max(deviation, dev)
                break
            k //= 2
    if deviation == 0.0:
        return out, 0.0, None
    return out, deviation, np.concatenate([d if d is not None else np.zeros(len(q) - 1) for q, d in zip(out, seg_devs)])


def _chord_sagitta(polys: list[np.ndarray]) -> float:


    lens = np.array([len(q) for q in polys])
    pts = np.concatenate(polys, axis=0)
    n = len(pts)
    if n < 3:
        return 0.0
    first = np.concatenate([[0], np.cumsum(lens)[:-1]])
    interior = np.ones(n, dtype=bool)
    interior[first] = False
    interior[first + lens - 1] = False
    v1 = pts[1:-1] - pts[:-2]
    v2 = pts[2:] - pts[1:-1]
    turn = np.arctan2(np.abs(v1[:, 0] * v2[:, 1] - v1[:, 1] * v2[:, 0]), v1[:, 0] * v2[:, 0] + v1[:, 1] * v2[:, 1])
    c_in, c_out = np.hypot(v1[:, 0], v1[:, 1]), np.hypot(v2[:, 0], v2[:, 1])
    smooth = interior[1:-1] & (turn < radians(30.0)) & (c_in + c_out > 1e-9)
    if not smooth.any():
        return 0.0
    curvature = turn[smooth] / ((c_in[smooth] + c_out[smooth]) / 2.0)
    return min(0.1, float(np.max(np.maximum(c_in[smooth], c_out[smooth]) ** 2 * curvature / 8.0)))


def _segments(polys: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    return (np.concatenate([q[:-1] for q in polys], axis=0), np.concatenate([q[1:] for q in polys], axis=0))


def _grid_inside(gx: np.ndarray, gy: np.ndarray, starts: np.ndarray, ends: np.ndarray) -> np.ndarray:


    if len(gy) > len(gx):

        return _grid_inside(gy, gx, starts[:, ::-1], ends[:, ::-1]).reshape(len(gx), len(gy)).T.ravel()
    x1, y1, x2, y2 = starts[:, 0], starts[:, 1], ends[:, 0], ends[:, 1]
    y_lo, y_hi = np.minimum(y1, y2), np.maximum(y1, y2)
    inside = np.zeros((len(gy), len(gx)), dtype=bool)
    for r, y in enumerate(gy):
        m = (y >= y_lo) & (y < y_hi)
        if not m.any():
            continue
        xc = np.sort(x1[m] + (y - y1[m]) * (x2[m] - x1[m]) / (y2[m] - y1[m]))
        inside[r] = ((len(xc) - np.searchsorted(xc, gx, side="right")) % 2) == 1
    return inside.ravel()


def _point_to_segments_dist_chunked(points: np.ndarray, seg_starts: np.ndarray, seg_ends: np.ndarray, chunk_size: int | None = None,
                                    slack: np.ndarray | None = None) -> np.ndarray:


    if len(points) == 0:
        return np.empty(0, dtype=float)
    if len(seg_starts) == 0:
        return np.full(len(points), np.inf, dtype=float)

    centre = points.mean(axis=0)
    p = (points - centre).astype(np.float32)
    a = (seg_starts - centre).astype(np.float32)
    b = (seg_ends - centre).astype(np.float32)
    vx, vy = b[:, 0] - a[:, 0], b[:, 1] - a[:, 1]
    len2 = vx * vx + vy * vy
    inv_len2 = np.zeros_like(len2)
    np.divide(1.0, len2, out=inv_len2, where=len2 > 0.0)

    slack_f = None if slack is None else np.asarray(slack, dtype=np.float32)

    if chunk_size is None:
        chunk_size = max(1, 131072 // len(a))
    min_dists = np.empty(len(p), dtype=float)
    for i in range(0, len(p), chunk_size):
        dx = p[i:i + chunk_size, 0:1] - a[:, 0]
        dy = p[i:i + chunk_size, 1:2] - a[:, 1]
        t = (dx * vx + dy * vy) * inv_len2
        np.clip(t, 0.0, 1.0, out=t)
        dx -= t * vx
        dy -= t * vy
        if slack is None:
            min_dists[i:i + chunk_size] = np.sqrt(np.min(dx * dx + dy * dy, axis=1))
        else:

            min_dists[i:i + chunk_size] = np.min(np.sqrt(dx * dx + dy * dy) - slack_f, axis=1)
    return min_dists


def _inside_closed_loops(points: np.ndarray, loops: list[np.ndarray], chunk_size: int | None = None) -> np.ndarray:

    if len(points) == 0 or not loops:
        return np.zeros(len(points), dtype=bool)

    starts = np.concatenate([loop[:-1] for loop in loops], axis=0)
    ends = np.concatenate([loop[1:] for loop in loops], axis=0)
    if len(starts) == 0:
        return np.zeros(len(points), dtype=bool)

    x1, y1 = starts[:, 0], starts[:, 1]
    x2, y2 = ends[:, 0], ends[:, 1]
    y_min, y_max = np.minimum(y1, y2), np.maximum(y1, y2)
    dy, dx = y2 - y1, x2 - x1

    if chunk_size is None:
        chunk_size = max(1, 131072 // len(starts))

    inside_counts = np.zeros(len(points), dtype=int)
    for i in range(0, len(points), chunk_size):
        px, py = points[i:i + chunk_size, 0:1], points[i:i + chunk_size, 1:2]
        y_cross = (py >= y_min) & (py < y_max)
        with np.errstate(divide="ignore", invalid="ignore"):
            x_cross = x1 + (py - y1) * dx / dy
        inside_counts[i:i + chunk_size] = np.sum(y_cross & (px < x_cross), axis=1)

    return (inside_counts % 2) == 1


def _layer_runs(layers: list[int], gap: int = 2) -> list[tuple[int, int]]:


    if not layers:
        return []
    s = sorted(set(layers))
    runs: list[tuple[int, int]] = []
    start = prev = s[0]
    for layer in s[1:]:
        if layer - prev <= gap + 1:
            prev = layer
        else:
            runs.append((start, prev))
            start = prev = layer
    runs.append((start, prev))
    return runs


def _format_layer_runs(runs: list[tuple[int, int]]) -> str:

    formatted = [f"{a} to {b}" if a != b else str(a) for a, b in runs]
    if len(formatted) > 3:
        shown = formatted[:3]
        extra = len(formatted) - 3
        return f"{', '.join(shown)} and {extra} more {'place' if extra == 1 else 'places'}"
    if len(formatted) == 3:
        return f"{formatted[0]}, {formatted[1]} and {formatted[2]}"
    if len(formatted) == 2:
        return f"{formatted[0]} and {formatted[1]}"
    return formatted[0] if formatted else ""


def shape_notes(toolpath: Toolpath, *, bead_height_mm: float, bead_width_mm: float, outline_only: bool) -> list[str]:


    notes: list[str] = []
    polys_by_layer, outlines, solid_layers = _shape_paths(toolpath)
    if not polys_by_layer:
        return notes

    if outline_only:

        layer_keys = sorted(polys_by_layer.keys())
        if len(layer_keys) <= 24:
            sample_layers = layer_keys
        else:
            idxs = np.round(np.linspace(0, len(layer_keys) - 1, 24)).astype(int)
            sample_layers = [layer_keys[i] for i in idxs]

        sampled_closed: dict[int, list[np.ndarray]] = {}
        for lk in sample_layers:
            polys = polys_by_layer[lk]
            closed = []
            for p in polys:
                if len(p) >= 3 and hypot(p[0, 0] - p[-1, 0], p[0, 1] - p[-1, 1]) <= bead_width_mm / 2.0:
                    closed.append(p if np.array_equal(p[0], p[-1]) else np.vstack([p, p[:1]]))
            if closed:
                sampled_closed[lk] = closed

        if sampled_closed:

            thick_geo = {}
            for lk, loops in sampled_closed.items():
                capped, _, seg_dev = _capped_layer(loops)
                thick_geo[lk] = (capped, *_segments(capped), seg_dev)
            coarse_widths: dict[int, float] = {}
            coarse_spacings: dict[int, float] = {}
            upper_bounds: dict[int, float] = {}

            for lk in sampled_closed:
                loops, seg_starts, seg_ends, seg_dev = thick_geo[lk]
                all_pts = np.concatenate(loops, axis=0)
                min_x, min_y = np.min(all_pts[:, 0]), np.min(all_pts[:, 1])
                max_x, max_y = np.max(all_pts[:, 0]), np.max(all_pts[:, 1])
                bbox_area = max(0.0, float((max_x - min_x) * (max_y - min_y)))


                c_spacing = max(bead_width_mm / 4.0, sqrt(bbox_area / 1600.0), max(max_x - min_x, max_y - min_y) / 400.0)
                coarse_spacings[lk] = c_spacing

                gx = np.arange(min_x, max_x + c_spacing * 0.5, c_spacing)
                gy = np.arange(min_y, max_y + c_spacing * 0.5, c_spacing)
                if len(gx) == 0 or len(gy) == 0:
                    upper_bounds[lk] = 2.0 * c_spacing
                    coarse_widths[lk] = 0.0
                    continue
                grid_x, grid_y = np.meshgrid(gx, gy)
                pts = np.column_stack([grid_x.ravel(), grid_y.ravel()])

                inside_pts = pts[_grid_inside(gx, gy, seg_starts, seg_ends)]
                if len(inside_pts) == 0:
                    upper_bounds[lk] = 2.0 * c_spacing
                    coarse_widths[lk] = 0.0
                    continue

                if len(inside_pts) > SHAPE_NOTE_WORK // len(seg_starts):

                    keep_n = max(64, SHAPE_NOTE_WORK // len(seg_starts))
                    inside_pts = inside_pts[np.round(np.linspace(0, len(inside_pts) - 1, keep_n)).astype(int)]
                dists = _point_to_segments_dist_chunked(inside_pts, seg_starts, seg_ends, slack=seg_dev)
                layer_max_dist = float(np.max(dists)) if len(dists) > 0 else 0.0

                c_w = max(0.0, 2.0 * layer_max_dist)
                coarse_widths[lk] = c_w
                upper_bounds[lk] = c_w + 2.0 * c_spacing

            best_coarse = max(coarse_widths.values()) if coarse_widths else 0.0
            refine_thresh = max(best_coarse, THICK_SECTION_BEADS * bead_width_mm)


            qualifying = [(ub, lk) for lk, ub in upper_bounds.items() if ub >= refine_thresh]
            qualifying.sort(reverse=True)
            refine_layers = [lk for _, lk in qualifying[:3]]

            refined_widths = []
            for lk in refine_layers:
                loops, seg_starts, seg_ends, seg_dev = thick_geo[lk]
                all_pts = np.concatenate(loops, axis=0)
                min_x, min_y = np.min(all_pts[:, 0]), np.min(all_pts[:, 1])
                max_x, max_y = np.max(all_pts[:, 0]), np.max(all_pts[:, 1])
                bbox_area = max(0.0, float((max_x - min_x) * (max_y - min_y)))

                f_spacing = max(bead_width_mm / 4.0, sqrt(bbox_area / 10000.0), max(max_x - min_x, max_y - min_y) / 1000.0)

                gx = np.arange(min_x, max_x + f_spacing * 0.5, f_spacing)
                gy = np.arange(min_y, max_y + f_spacing * 0.5, f_spacing)
                if len(gx) == 0 or len(gy) == 0:
                    continue
                grid_x, grid_y = np.meshgrid(gx, gy)
                pts = np.column_stack([grid_x.ravel(), grid_y.ravel()])

                inside_pts = pts[_grid_inside(gx, gy, seg_starts, seg_ends)]
                if len(inside_pts) == 0:
                    continue

                if len(inside_pts) > SHAPE_NOTE_WORK // len(seg_starts):

                    keep_n = max(64, SHAPE_NOTE_WORK // len(seg_starts))
                    inside_pts = inside_pts[np.round(np.linspace(0, len(inside_pts) - 1, keep_n)).astype(int)]
                dists = _point_to_segments_dist_chunked(inside_pts, seg_starts, seg_ends, slack=seg_dev)
                layer_max_dist = float(np.max(dists)) if len(dists) > 0 else 0.0
                refined_widths.append(max(0.0, 2.0 * layer_max_dist))

            max_width = max(max(refined_widths, default=0.0), best_coarse)

            if max_width > THICK_SECTION_BEADS * bead_width_mm:
                notes.append(
                    f"Thick wall (about {max_width:.0f} mm): the slicer only welds the outside faces and leaves the inside empty. "
                    "To fill it, go to 2 Part › Slicing and set Solid fill to Contours and infill."
                )

    steep_layers = []
    max_lean = 0.0
    any_wide = False

    all_pairs = [(k - 1, k) for k in sorted(outlines.keys()) if (k - 1) in outlines]
    spacing = bead_width_mm / 2.0
    geo: dict[int, dict] = {}

    def layer_geo(layer: int) -> dict:

        g = geo.get(layer)
        if g is None:
            polys = outlines[layer]
            starts, ends = _segments(polys)
            capped, _, seg_dev = _capped_layer(polys)
            g = {"starts": starts, "ends": ends, "seg_dev": seg_dev, "capped_polys": capped, "capped": _segments(capped),
                 "sag": min(_chord_sagitta(polys), SHAPE_NOTE_BULGE),
                 "tips": np.array([q[i] for q in polys for i in (0, -1)], dtype=float)}
            geo[layer] = g
            geo.pop(layer - 2, None)
        return g

    for prev_k, k in all_pairs:
        upper, lower = layer_geo(k), layer_geo(prev_k)


        seg_starts, seg_diffs = upper["starts"], upper["ends"] - upper["starts"]
        seg_len = np.hypot(seg_diffs[:, 0], seg_diffs[:, 1])
        cum = np.concatenate([[0.0], np.cumsum(seg_len)])
        prev_starts, prev_ends = lower["capped"]
        n_pts = max(32, min(int(ceil(cum[-1] / spacing)) + 1 + len(upper["tips"]), SHAPE_NOTE_POINTS,
                            SHAPE_NOTE_POINTS * SHAPE_NOTE_SEGMENTS // len(prev_starts)))


        tips = upper["tips"]
        if len(tips) > n_pts // 2:
            tips = tips[np.round(np.linspace(0, len(tips) - 1, n_pts // 2)).astype(int)]
        n_even = n_pts - len(tips)
        at = np.linspace(0.0, cum[-1], n_even)
        idx = np.clip(np.searchsorted(cum, at, side="right") - 1, 0, len(seg_len) - 1)
        t = np.zeros(n_even)
        np.divide(at - cum[idx], seg_len[idx], out=t, where=seg_len[idx] > 0.0)
        np.clip(t, 0.0, 1.0, out=t)
        all_k_pts = np.vstack([seg_starts[idx] + t[:, np.newaxis] * seg_diffs[idx], tips])


        if prev_k in solid_layers:
            prev_closed = [p if np.array_equal(p[0], p[-1]) else np.vstack([p, p[:1]]) for p in lower["capped_polys"]
                           if len(p) >= 3 and hypot(p[0, 0] - p[-1, 0], p[0, 1] - p[-1, 1]) <= bead_width_mm / 2.0]
            if prev_closed:
                all_k_pts = all_k_pts[~_inside_closed_loops(all_k_pts, prev_closed)]
                if len(all_k_pts) == 0:
                    continue


        deviation = max(lower["sag"], upper["sag"])
        dists = _point_to_segments_dist_chunked(all_k_pts, prev_starts, prev_ends, slack=lower["seg_dev"])
        raw_step = float(np.max(dists)) if len(dists) > 0 else 0.0
        step = max(0.0, raw_step - deviation)
        lean = degrees(atan2(step, bead_height_mm))


        if lean > OVERHANG_NOTE_DEG + 0.5:
            steep_layers.append(k)
            if lean > max_lean:
                max_lean = lean
            if step > bead_width_mm / 2.0:
                any_wide = True

    if steep_layers:
        tail = ", more than half a bead past the layer below, so the weld may sag." if any_wide else ", so the weld may sag."
        n = len(steep_layers)
        if n == 1:
            notes.append(f"Steep overhang: layer {steep_layers[0] + 1} leans {max_lean:.0f}° from upright{tail}")
        else:
            runs_str = _format_layer_runs(_layer_runs([k + 1 for k in steep_layers], gap=2))
            notes.append(
                f"Steep overhang: {n} layers lean more than {OVERHANG_NOTE_DEG:.0f}° from upright "
                f"(within layers {runs_str}), up to {max_lean:.0f}°{tail}"
            )

    return notes


STEPOVER_NOTE_PERCENT = 50.0


def process_notes(toolpath: Toolpath, *, bead_height_mm: float,
                  stepover_percent: float | None = None,
                  unfilled_strip: dict | None = None, engine: str = "ORNL",
                  narrow_sections: dict | None = None,
                  bead_width_mm: float | None = None) -> list[str]:


    notes = []
    overhang = toolpath.meta.get("overhang")
    if overhang and (overhang.get("form") == "ring" or overhang.get("schedule")):
        notes += _shaped_overhang_notes(overhang, bead_height_mm, bead_width_mm)
    elif overhang:
        adaptive = overhang.get("follow_growth", False)
        notes.append(f"Fixed-table overhang {'up to ' if adaptive else ''}{overhang['angle_deg']:g} degrees from vertical: "
                     f"{overhang['step_mm']:.3f} mm sideways per {bead_height_mm:g} mm rise, "
                     f"{overhang['offset_mm']:.3f} mm total offset after {overhang['base_layers']} base layers. "
                     "Torch orientation and positioner stay fixed.")
        if bead_width_mm is not None:
            overlap = max(0.0, bead_width_mm - overhang["step_mm"])
            notes.append(f"Nominal projected bead-strip overlap: {overlap:.3f} mm "
                         f"({100.0 * overlap / bead_width_mm:.1f}%). "
                         "This is geometry only, not a prediction of support, sag or fusion. " +
                         (f"Auto follows raw measured growth with a {overhang['max_step_mm']:g} mm lateral cap; "
                          "manual mode uses the initial capped step. Angle is a target limit, not a measured result."
                          if adaptive else
                          "Layer-touch corrections change the rise while the sideways step stays fixed; "
                          "the stated angle is nominal after those corrections."))
    count = max((m.layer for m in toolpath.moves), default=0) + 1
    bead_z, lift = None, float("inf")
    for prev, move in zip(toolpath.moves, toolpath.moves[1:]):
        if prev.deposit:
            bead_z = prev.z - prev.seat
        elif bead_z is not None and not move.deposit and hypot(move.x - prev.x, move.y - prev.y) > 1e-6:
            lift = min(lift, prev.z - prev.seat - bead_z)
    if lift <= bead_height_mm + 1e-6:
        notes.append(f"Lift when moving ({round(lift, 3):g} mm) is not above the {bead_height_mm:g} mm each layer adds: "
                     "horizontal travels start inside the bead just laid and the clearance gate will "
                     f"refuse them; raise the lift above {bead_height_mm:g} mm.")
    if stepover_percent is not None and stepover_percent <= STEPOVER_NOTE_PERCENT:
        notes.append(f"Stepover {round(stepover_percent, 1):g}% puts each pass start inside the previous "
                     "bead's half-width; the gate refuses the descents below about 55%.")
    if unfilled_strip:
        notes.append(f"{engine} leaves a strip up to about {unfilled_strip['width_mm']:.1f} mm wide that no bead "
                     f"covers (widest on Layer {unfilled_strip['layer'] + 1} of {count}): neighbouring passes there are more "
                     "than a bead width apart, typically where a section is too narrow for another pass. "
                     "Expect lack of fusion; change the bead width or spacing.")
    if narrow_sections:
        notes.append(f"{engine} lays no bead in {narrow_sections['count']} section(s) narrower than the bead "
                     f"(first on Layer {narrow_sections['layer'] + 1} of {count}): the perimeter sits half a bead inside the "
                     "outline. Slice thin walls with Fill the inside off, or narrow the bead.")
    if bead_width_mm is not None:
        from .clearance import same_height_overlaps

        overlaps = same_height_overlaps(toolpath, bead_width_mm=bead_width_mm, bead_height_mm=bead_height_mm)
        if overlaps:
            notes.append(_overlap_note(overlaps, len(toolpath.layers())))
    return notes


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _steepest_layer_step(overhang: dict) -> float:


    if not overhang.get("follow_growth") or "steps_mm" not in overhang:
        return overhang["step_mm"]
    angles = overhang["angles_deg"]
    steepest = max(range(len(angles)), key=lambda k: abs(angles[k]))
    return abs(overhang["steps_mm"][steepest])


def _shaped_overhang_notes(overhang: dict, bead_height_mm: float, bead_width_mm: float | None) -> list[str]:

    ring = overhang.get("form") == "ring"
    base = overhang["base_layers"]
    rows = overhang.get("schedule")
    way = "of radius" if ring else "sideways"
    adaptive = overhang.get("follow_growth", False)
    cap = overhang["max_step_mm"] if adaptive else float("inf")
    if rows:
        counts = [f"{count} layer{'' if count == 1 else 's'} at {angle:g}" if i == 0 else f"{count} at {angle:g}"
                  for i, (count, angle) in enumerate(rows)]
        steps = [f"{min(abs(bead_height_mm * tan(radians(angle))), cap):.3f}" for _, angle in rows]
        asked = (f"an angle schedule after {base} base layers: {_and(counts)} degrees from vertical "
                 f"({_and(steps)} mm {way} per {bead_height_mm:g} mm rise)")
        back = any(angle < 0 for _, angle in rows)
    else:
        asked = (f"{overhang['angle_deg']:g} degrees from vertical after {base} base layers, "
                 f"{_steepest_layer_step(overhang):.3f} mm {way} per {bead_height_mm:g} mm rise")
        back = False
    if ring:
        lean = overhang["direction"]
        other = "outward" if lean == "inward" else "inward"
        radii, segments = overhang["radii_mm"], overhang["segments"]
        chords = (f"{segments[0]} chords" if min(segments) == max(segments)
                  else f"{min(segments)} to {max(segments)} chords (by radius)")
        first = (f"Fixed-table overhang ring leaning {lean}, {asked}"
                 + (f"; a minus angle leans {other}" if back else "")
                 + f". Bead-centreline diameter {2 * radii[0]:.3f} mm at the base, {2 * radii[-1]:.3f} mm "
                 f"at the top, narrowest {2 * overhang['min_radius_mm']:.3f} mm. Each layer is one closed loop of "
                 f"{chords}, at most {overhang['chord_sag_mm']:.3f} mm off the circle; its seam walks "
                 f"{overhang['seam_deg_per_layer']:g} degrees per layer. Torch orientation and positioner stay fixed.")
        if adaptive:
            reach = overhang["reach_radii_mm"]
            first += (f" Following measured growth, the bead-centreline diameter can reach "
                      f"{2 * min(lo for lo, _ in reach):.3f} to {2 * max(hi for _, hi in reach):.3f} mm; the chords "
                      f"hold {overhang['reach_chord_sag_mm']:.3f} mm at the largest.")
    else:
        first = (f"Fixed-table overhang wall with {asked}; {overhang['offset_mm']:.3f} mm net offset toward +Y"
                 + ("; a minus angle steps back toward -Y" if back else "")
                 + ". Torch orientation and positioner stay fixed.")
    notes = [first]
    if bead_width_mm is not None:
        overlap = max(0.0, bead_width_mm - _steepest_layer_step(overhang))
        notes.append(f"Nominal projected bead-strip overlap at the steepest layer ({overhang['angle_deg']:g} degrees): "
                     f"{overlap:.3f} mm ({100.0 * overlap / bead_width_mm:.1f}%). "
                     "This is geometry only, not a prediction of support, sag or fusion. " +
                     (f"Auto follows raw measured growth with a {overhang['max_step_mm']:g} mm lateral cap, each layer "
                      f"at its own angle{', scaling each unprinted loop about its own centre' if ring else ''}; "
                      "manual mode uses the initial capped steps. Angles are target limits, not measured results."
                      if adaptive else
                      f"Layer-touch corrections change the rise while the {'radius' if ring else 'sideways'} steps "
                      "stay fixed; the stated angles are nominal after those corrections."))
    return notes


def _overlap_note(rows: list[dict], layer_count: int) -> str:

    shown = [row["layer"] + 1 for row in rows]
    if len(shown) == 1:
        where = f"Layer {shown[0]} of {layer_count}"
    elif shown[-1] - shown[0] == len(shown) - 1:
        where = f"Layers {shown[0]}-{shown[-1]} of {layer_count}"
    elif len(shown) <= 4:
        where = f"Layers {', '.join(map(str, shown[:-1]))} and {shown[-1]} of {layer_count}"
    else:
        where = f"{len(shown)} of {layer_count} layers ({shown[0]} to {shown[-1]})"
    moves = sum(row["moves"] for row in rows)
    length = sum(row["length_mm"] for row in rows)
    span = f"{length / 1000:.1f} m" if length >= 1000 else f"{length:.0f} mm"
    return (f"{where}: {moves} deposit {'move' if moves == 1 else 'moves'} ({span}) "
            f"{'runs' if moves == 1 else 'run'} inside a bead laid earlier at the same height, up to "
            f"{round(max(row['depth_mm'] for row in rows), 2):g} mm deep (closest axis "
            f"{round(min(row['axis_mm'] for row in rows), 2):g} mm); the wire re-melts metal there. "
            "Not refused: check the pass spacing or the engine's inset settings.")


def interleave(
    parts: list[Toolpath],
    offsets_xy: list[tuple[float, float]],
    *,
    lift_mm: float,
    bead_height_mm: float,
    copy_order: str = "fixed",
) -> Toolpath:


    if copy_order not in ("fixed", "travel"):
        raise ValueError("interleave copy order must be 'fixed' or 'travel'")
    if not 2 <= len(parts) <= 4:
        raise ValueError("interleave needs 2 to 4 parts")
    if len(offsets_xy) != len(parts):
        raise ValueError("interleave needs one XY offset per part")
    if isinstance(lift_mm, bool) or not isinstance(lift_mm, (int, float)) \
            or not isfinite(lift_mm) or lift_mm <= 0:
        raise ValueError("interleave lift must be a positive finite distance")
    if isinstance(bead_height_mm, bool) or not isinstance(bead_height_mm, (int, float)) \
            or not isfinite(bead_height_mm) or bead_height_mm <= 0:
        raise ValueError("interleave bead height must be a positive finite distance")
    if any(not isinstance(part, Toolpath) for part in parts):
        raise ValueError("interleave parts must be Toolpaths")

    groups = []
    for copy_index, part in enumerate(parts):
        normalised = []
        offset = 0
        for group in part.layers():
            layer = list(group)
            if layer[0].deposit:
                if offset == 0:
                    raise ValueError(
                        f"copy {copy_index + 1} starts with a deposit move and has no weld start"
                    )
                layer.insert(0, replace(part.moves[offset - 1], deposit=False,
                                        feed=None, layer=layer[0].layer))
            normalised.append(layer)
            offset += len(group)
        groups.append(normalised)
    counts = [len(layer_groups) for layer_groups in groups]
    if not counts[0] or any(count != counts[0] for count in counts[1:]):
        raise ValueError("interleave parts must have the same layer count")
    labels = [[group[0].layer for group in layer_groups] for layer_groups in groups]
    if any(layer_labels != labels[0] for layer_labels in labels[1:]):
        raise ValueError("interleave parts must have matching layer indices")

    offsets = []
    for index, offset in enumerate(offsets_xy):
        if (not isinstance(offset, (tuple, list)) or len(offset) != 2
                or any(isinstance(value, bool) or not isinstance(value, (int, float))
                       or not isfinite(value) for value in offset)):
            raise ValueError(f"copy {index + 1} needs a finite XY offset")
        offsets.append((float(offset[0]), float(offset[1])))

    footprints = []
    for index, (part, (dx, dy)) in enumerate(zip(parts, offsets)):
        points = part.deposit_points()
        if not points:
            raise ValueError(f"copy {index + 1} has no deposited footprint")
        xs = [point[0] + dx for point in points]
        ys = [point[1] + dy for point in points]
        footprints.append((min(xs), max(xs), min(ys), max(ys)))
    for left in range(len(footprints)):
        ax0, ax1, ay0, ay1 = footprints[left]
        for right in range(left + 1, len(footprints)):
            bx0, bx1, by0, by1 = footprints[right]
            gap_x = max(0.0, ax0 - bx1, bx0 - ax1)
            gap_y = max(0.0, ay0 - by1, by0 - ay1)
            if hypot(gap_x, gap_y) < 10.0 - 1e-9:
                raise ValueError(
                    f"copies {left + 1} and {right + 1} overlap their 10 mm clearance"
                )

    translated = []
    for copy_index, (layer_groups, (dx, dy)) in enumerate(zip(groups, offsets)):
        translated.append([
            [replace(move, x=move.x + dx, y=move.y + dy, copy=copy_index)
             for move in layer]
            for layer in layer_groups
        ])

    sequence = list(range(len(parts)))
    if copy_order == "travel":
        sequence = _copy_sequence(translated)
    moves = []
    tallest = -float("inf")
    ordered = [(layer_index, copy_index)
               for layer_index in range(counts[0])
               for copy_index in sequence]
    for order_index, (layer_index, copy_index) in enumerate(ordered):
        layer = translated[copy_index][layer_index]
        moves.extend(layer)
        for previous, move in zip(layer, layer[1:]):
            if move.deposit:
                tallest = max(tallest, previous.z + float(bead_height_mm),
                              move.z + float(bead_height_mm))
        if order_index + 1 == len(ordered):
            continue
        next_layer, next_copy = ordered[order_index + 1]
        approach = translated[next_copy][next_layer][0]
        last = moves[-1]
        travel_z = max(last.z, tallest + float(lift_mm))
        moves.append(replace(last, z=travel_z, feed=None, deposit=False))
        moves.append(replace(last, x=approach.x, y=approach.y, z=travel_z,
                             feed=None, deposit=False))

    unhandled = [entry for part in parts for entry in part.unhandled]
    limits = [part.sense_qualified_through for part in parts if part.sense_qualified_through is not None]
    out = Toolpath(moves, unhandled, copies=len(parts),
                   sense_qualified_through=min(limits) if limits else None)
    if copy_order != "fixed":
        out.meta["copy_order"] = list(sequence)
    if any(part.meta.get("bead_set") for part in parts):
        out.meta["bead_set"] = True
    return out


def _copy_sequence(translated) -> list[int]:

    from itertools import permutations

    def gap(a: Move, b: Move) -> float:
        return hypot(b.x - a.x, b.y - a.y)

    layers = len(translated[0])

    def cost(order) -> float:
        total, last = 0.0, None
        for k in range(layers):
            for c in order:
                group = translated[c][k]
                if last is not None:
                    total += gap(last, group[0])
                last = group[-1]
        return total

    best = list(range(len(translated)))
    best_cost = cost(best)
    for order in permutations(best):
        trial = cost(order)
        if trial < best_cost - 1e-9:
            best, best_cost = list(order), trial
    return best


def load_stl(path: str | Path, scale: float = 1.0) -> np.ndarray:

    return parse_stl(Path(path).read_bytes(), scale)


def parse_stl(raw: bytes, scale: float = 1.0) -> np.ndarray:

    if raw[:5].lower() == b"solid" and b"facet" in raw[:1000]:
        floats = re.findall(
            rb"vertex\s+([-\d.eE+]+)\s+([-\d.eE+]+)\s+([-\d.eE+]+)", raw
        )
        tri = np.array(floats, dtype=float).reshape(-1, 3, 3)
    else:
        (count,) = struct.unpack_from("<I", raw, 80)
        rec = np.frombuffer(raw, dtype=np.uint8, count=count * 50, offset=84)
        rec = rec.reshape(count, 50)[:, 12:48].copy()
        tri = rec.view(np.float32).reshape(count, 3, 3).astype(float)
    return tri * scale


_STL_UNIT_SCALE_MM = {"mm": 1.0, "in": 25.4, "m": 1000.0}
_STL_UNIT_ALIASES = {
    "mm": "mm",
    "millimeter": "mm",
    "millimeters": "mm",
    "millimetre": "mm",
    "millimetres": "mm",
    "in": "in",
    "inch": "in",
    "inches": "in",
    "m": "m",
    "meter": "m",
    "meters": "m",
    "metre": "m",
    "metres": "m",
}


def scale_stl_to_mm(
    triangles: np.ndarray, units: str = "auto"
) -> tuple[np.ndarray, str, float]:


    tri = np.asarray(triangles, dtype=float)
    if tri.ndim != 3 or tri.shape[1:] != (3, 3) or len(tri) == 0:
        raise ValueError("STL contains no triangles")
    if not np.isfinite(tri).all():
        raise ValueError("STL contains non-finite coordinates")

    extent = np.ptp(tri, axis=(0, 1))
    longest = float(np.max(extent))
    if longest <= 1e-9:
        raise ValueError("STL has zero-size geometry")

    requested = str(units or "auto").strip().lower()
    if requested == "auto":
        resolved = "m" if longest < 1.0 else "in" if longest < 10.0 else "mm"
    else:
        try:
            resolved = _STL_UNIT_ALIASES[requested]
        except KeyError as exc:
            raise ValueError("Units in the 3D file must be auto, mm, in, or m") from exc
    scale = _STL_UNIT_SCALE_MM[resolved]
    return tri * scale, resolved, scale


def transform(
    triangles: np.ndarray,
    rotate_deg: float = 0.0,
    axis: str = "y",
    translate: tuple[float, float, float] = (0.0, 0.0, 0.0),
    drop_to_z0: bool = True,
) -> np.ndarray:


    t = np.radians(rotate_deg)
    c, s = np.cos(t), np.sin(t)
    rot = {
        "x": np.array([[1, 0, 0], [0, c, -s], [0, s, c]]),
        "y": np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]]),
        "z": np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]]),
    }[axis]
    out = triangles @ rot.T + np.asarray(translate, float)
    if drop_to_z0:
        out[..., 2] -= out[..., 2].min()
    return out


def inflate_mesh(triangles: np.ndarray, offset_mm: float) -> np.ndarray:


    verts = triangles.reshape(-1, 3)
    keys = np.round(verts / 1e-3).astype(np.int64)
    _, index, inverse = np.unique(keys, axis=0, return_index=True, return_inverse=True)
    unique_verts = verts[index]
    normals_acc = np.zeros_like(unique_verts)
    tri_n = np.cross(
        triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]
    )
    lengths = np.linalg.norm(tri_n, axis=1, keepdims=True)
    tri_n = np.divide(tri_n, np.maximum(lengths, 1e-12))
    for corner in range(3):
        np.add.at(normals_acc, inverse[corner::3], tri_n)
    norms = np.linalg.norm(normals_acc, axis=1, keepdims=True)
    normals = np.divide(normals_acc, np.maximum(norms, 1e-12))
    moved = unique_verts + offset_mm * normals
    return moved[inverse].reshape(triangles.shape)


def write_stl(triangles: np.ndarray, path: str | Path, name: bytes = b"waam") -> Path:

    import struct

    out = bytearray(name.ljust(80, b"\0"))
    out += struct.pack("<I", len(triangles))
    for tri in triangles:
        n = np.cross(tri[1] - tri[0], tri[2] - tri[0])
        n = n / max(np.linalg.norm(n), 1e-12)
        out += struct.pack("<3f", *n)
        for v in tri:
            out += struct.pack("<3f", *v)
        out += b"\0\0"
    p = Path(path)
    p.write_bytes(bytes(out))
    return p


MAX_LAYERS = 500


def _plane_segments(triangles: np.ndarray, z: float) -> list[tuple[np.ndarray, np.ndarray]]:


    above = triangles[:, :, 2] >= z
    count = above.sum(axis=1)
    tris = triangles[(count > 0) & (count < 3)]
    if not len(tris):
        return []
    a, b = tris, np.roll(tris, -1, axis=1)
    za, zb = a[:, :, 2], b[:, :, 2]
    cross = (za >= z) != (zb >= z)
    with np.errstate(divide="ignore", invalid="ignore"):
        f = np.where(cross, (z - za) / np.where(cross, zb - za, 1.0), 0.0)
    pts = a + f[:, :, None] * (b - a)
    first = np.argmax(cross, axis=1)
    second = 2 - np.argmax(cross[:, ::-1], axis=1)
    rows = np.arange(len(tris))
    p0, p1 = pts[rows, first], pts[rows, second]
    keep = np.linalg.norm(p0 - p1, axis=1) > 1e-9
    return [(p0[i], p1[i]) for i in np.flatnonzero(keep)]


def _chain_loops(
    segments: list[tuple[np.ndarray, np.ndarray]], tol: float = 0.05
) -> list[np.ndarray]:

    def key(p):
        return (round(p[0] / tol), round(p[1] / tol))

    index: dict[tuple[int, int], list[int]] = {}
    for i, (a, b) in enumerate(segments):
        index.setdefault(key(a), []).append(i)
        index.setdefault(key(b), []).append(i)
    used = [False] * len(segments)
    loops = []
    for start in range(len(segments)):
        if used[start]:
            continue
        used[start] = True
        a, b = segments[start]
        loop = [a, b]
        while True:
            candidates = [
                i for i in index.get(key(loop[-1]), []) if not used[i]
            ]
            if not candidates:
                break
            i = candidates[0]
            used[i] = True
            sa, sb = segments[i]
            loop.append(sb if np.linalg.norm(sa - loop[-1]) < np.linalg.norm(sb - loop[-1]) else sa)
            if np.linalg.norm(loop[-1] - loop[0]) < tol:
                break
        if len(loop) >= 3:
            loops.append(np.array(loop))
    return loops


def _reduce_collinear(loop: np.ndarray, deviation_mm: float = 0.05) -> np.ndarray:


    keep = [0]
    i = 0
    while i < len(loop) - 1:
        j = i + 2
        while j < len(loop):
            a, b = loop[i], loop[j]
            chord = b - a
            n = np.linalg.norm(chord)
            if n < 1e-9:
                break
            mids = loop[i + 1 : j]
            d = np.linalg.norm(np.cross(mids - a, chord / n), axis=1)
            if np.max(d) > deviation_mm:
                break
            j += 1
        keep.append(j - 1)
        i = j - 1
    return loop[sorted(set(keep))]


def _seam_start(loop: np.ndarray, seam_angle_deg: float) -> np.ndarray:


    center = loop.mean(axis=0)
    angles = np.degrees(np.arctan2(loop[:, 1] - center[1], loop[:, 0] - center[0]))
    idx = int(np.argmin(np.abs((angles - seam_angle_deg + 180) % 360 - 180)))
    return np.roll(loop, -idx, axis=0)


def _nearest_seam(loop: np.ndarray, point: np.ndarray) -> np.ndarray:
    edges = np.roll(loop, -1, axis=0) - loop
    lengths2 = np.sum(edges[:, :2] ** 2, axis=1)
    fractions = np.divide(
        np.sum((point[:2] - loop[:, :2]) * edges[:, :2], axis=1),
        lengths2,
        out=np.zeros(len(loop)),
        where=lengths2 > 0,
    ).clip(0, 1)
    candidates = loop + fractions[:, None] * edges
    idx = int(np.argmin(np.linalg.norm(candidates[:, :2] - point[:2], axis=1)))
    if fractions[idx] == 0:
        return np.roll(loop, -idx, axis=0)
    if fractions[idx] == 1:
        return np.roll(loop, -(idx + 1), axis=0)
    return np.vstack([candidates[idx], loop[idx + 1 :], loop[: idx + 1]])


def _spiralize_run(
    tp: Toolpath,
    loops: list[np.ndarray],
    start_layer: int,
    layer_height_mm: float,
    feed_mm_min: float,
    seam_angle_deg: float,
) -> None:
    winding = None
    for offset, loop in enumerate(loops):
        k = start_layer + offset
        z_base = k * layer_height_mm
        z_top = (k + 1) * layer_height_mm
        if np.linalg.norm(loop[0] - loop[-1]) < 1e-6:
            loop = loop[:-1]
        area = np.sum(
            loop[:, 0] * np.roll(loop[:, 1], -1)
            - loop[:, 1] * np.roll(loop[:, 0], -1)
        )
        if winding is None:
            winding = area
        elif area * winding < 0:
            loop = loop[::-1]

        if offset == 0:
            loop = _seam_start(loop, seam_angle_deg)

            if tp.moves and tp.moves[-1].target == (loop[0][0], loop[0][1], z_base):
                loop = np.roll(loop, -1, axis=0)
            tp.moves.append(Move(loop[0][0], loop[0][1], z_base, None, False, k, len(tp.moves) + 1))
        else:
            loop = _nearest_seam(loop, np.asarray(tp.moves[-1].target))

        targets = np.vstack([loop, loop[0]])
        origin = np.asarray(tp.moves[-1].target)
        lengths = np.linalg.norm(np.diff(np.vstack([origin, targets])[:, :2], axis=0), axis=1)
        distances = np.cumsum(lengths)

        for p, length, distance in zip(targets, lengths, distances):
            if length == 0:
                continue
            z = z_base + (z_top - z_base) * distance / distances[-1]
            tp.moves.append(Move(p[0], p[1], z, feed_mm_min, True, k, len(tp.moves) + 1))


    for p in list(loop[1:]) + [loop[0]]:
        tp.moves.append(Move(p[0], p[1], z_top, feed_mm_min, True, k, len(tp.moves) + 1))


def _travel_order(
    loops: list[np.ndarray], point: np.ndarray | None, two_opt: bool = False,
) -> list[tuple[np.ndarray, bool]]:
    pending = []
    for loop in loops:
        closed = np.linalg.norm(loop[0] - loop[-1]) < 1.0
        if closed and np.linalg.norm(loop[0] - loop[-1]) < 1e-6:
            loop = loop[:-1]
        pending.append((loop, closed))
    start = point
    if point is None and pending:
        point = pending[0][0][0]
    ordered = []
    while pending:
        best_distance = float("inf")
        for i, (loop, closed) in enumerate(pending):
            candidates = loop if closed else loop[[0, -1]]
            distances = np.sum((candidates[:, :2] - point[:2]) ** 2, axis=1)
            entry = int(np.argmin(distances))

            if distances[entry] < best_distance:
                best_distance = distances[entry]
                best = i, entry
        i, entry = best
        loop, closed = pending.pop(i)
        if closed:
            loop = np.roll(loop, -entry, axis=0)
        elif entry == 1:
            loop = loop[::-1]
        ordered.append((loop, closed))
        point = loop[0] if closed else loop[-1]
    if two_opt and len(ordered) >= 3:
        return _two_opt(ordered, start)
    return ordered


def _enter(loop: np.ndarray, closed: bool, point: np.ndarray | None) -> np.ndarray:


    if point is None:
        return loop
    candidates = loop if closed else loop[[0, -1]]
    entry = int(np.argmin(np.sum((candidates[:, :2] - point[:2]) ** 2, axis=1)))
    if closed:
        return np.roll(loop, -entry, axis=0)
    return loop[::-1] if entry == 1 else loop


def _tour(order, start: np.ndarray | None) -> tuple[float, list[tuple[np.ndarray, bool]]]:
    point, cost, out = start, 0.0, []
    for loop, closed in order:
        loop = _enter(loop, closed, point)
        if point is not None:
            cost += float(np.linalg.norm(loop[0][:2] - point[:2]))
        out.append((loop, closed))
        point = loop[0] if closed else loop[-1]
    return cost, out


def _two_opt(ordered, start: np.ndarray | None, sweeps: int = 20):


    order = list(ordered)
    best, _ = _tour(order, start)
    improved = False
    for _ in range(sweeps):
        changed = False
        for i in range(len(order) - 1):
            for j in range(i + 1, len(order)):
                trial = order[:i] + order[i:j + 1][::-1] + order[j + 1:]
                cost, _ = _tour(trial, start)
                if cost < best - 1e-9:
                    order, best, changed = trial, cost, True
        if not changed:
            break
        improved = True
    return _tour(order, start)[1] if improved else ordered


def _add_run_ins(tp: Toolpath, run_in_mm: float) -> None:
    moves = []
    for i, start in enumerate(tp.moves):
        moves.append(start)
        if start.layer != 0 or start.deposit:
            continue
        direction = None
        previous = start
        for j in range(i + 1, len(tp.moves)):
            target = tp.moves[j]
            if not target.deposit or target.layer != 0:
                break
            edge = np.asarray(target.target[:2]) - previous.target[:2]
            length = np.linalg.norm(edge)
            if length >= 1e-9:
                direction = edge / length
                break
            previous = target
        if direction is None:
            continue
        x, y = np.asarray(start.target[:2]) - run_in_mm * direction
        moves[-1] = replace(start, x=x, y=y)

        moves.append(replace(start, feed=tp.moves[i + 1].feed, deposit=True))
    tp.moves = moves


def slice_mesh(
    triangles: np.ndarray,
    layer_height_mm: float,
    feed_mm_min: float = 200.0,
    seam_rotation_deg_per_layer: float = 25.0,
    point_deviation_mm: float = 0.05,
    spiralize: bool = False,
    optimize_travel: bool = False,
    run_in_mm: float = 0.0,
    travel_two_opt: bool = False,
    fill=None,
) -> Toolpath:


    if not np.isfinite(run_in_mm) or run_in_mm < 0:
        raise ValueError("run_in_mm must be finite and >= 0")
    if travel_two_opt and not optimize_travel:
        raise ValueError("travel_two_opt refines optimize_travel; set both")
    if fill is not None:
        from . import fill as fill_module

        if spiralize or optimize_travel or run_in_mm:
            raise fill_module.FillError("Fill the inside sets its own pass order and starts; "
                                        "spiralize, travel optimisation and run-in do not apply")
        fill_module.require()
    tp = Toolpath()
    z_min = float(triangles[:, :, 2].min())
    z_max = float(triangles[:, :, 2].max())


    if abs(z_min) > 1e-3:
        raise ValueError(
            f"the mesh must be transformed to millimetres with its bottom at "
            f"Z=0; its lowest point is z={z_min:.3f} mm. slicer.transform() "
            "drops it, at any tilt"
        )
    n_layers = max(1, int(round(z_max / layer_height_mm)))
    if n_layers > MAX_LAYERS:


        raise ValueError(
            f"this part needs {n_layers} layers at {layer_height_mm:g} mm; the limit "
            f"is {MAX_LAYERS}. Increase the bead height or reduce the part height"
        )
    layer_loops = []
    for k in range(n_layers):
        z_cut = (k + 0.5) * layer_height_mm
        loops = _chain_loops(_plane_segments(triangles, z_cut))
        loops = [_reduce_collinear(lp, point_deviation_mm) for lp in loops]
        loops = [lp for lp in loops if len(lp) >= 3]
        layer_loops.append(loops)


    empty = [k for k, loops in enumerate(layer_loops) if not loops]
    if empty:
        raise ValueError(
            f"{len(empty)} of {n_layers} cut planes inside the mesh produced no "
            f"contour, the first at z={(empty[0] + 0.5) * layer_height_mm:g} mm. "
            "The mesh is not closed, or the wall there is thinner than the "
            "chaining tolerance -- slicing on would drop those layers silently"
        )
    if fill is not None:
        return fill_module.fill_toolpath(layer_loops, layer_height_mm, feed_mm_min,
                                         seam_rotation_deg_per_layer, fill, input_height_mm=z_max)

    line = 1
    k = 0
    while k < n_layers:
        if spiralize:
            end = k
            while end < n_layers:
                loops = layer_loops[end]
                if len(loops) != 1 or not (np.linalg.norm(loops[0][0] - loops[0][-1]) < 1.0):
                    break
                end += 1
            if end - k >= 2:
                _spiralize_run(
                    tp, [layer_loops[i][0] for i in range(k, end)], k,
                    layer_height_mm, feed_mm_min, k * seam_rotation_deg_per_layer,
                )
                line = len(tp.moves) + 1
                k = end
                continue
        loops = layer_loops[k]
        z_dep = (k + 1) * layer_height_mm
        ordered = [(loop, np.linalg.norm(loop[0] - loop[-1]) < 1.0) for loop in loops]
        if optimize_travel:
            point = np.asarray(tp.moves[-1].target) if tp.moves else None
            ordered = _travel_order(loops, point, two_opt=travel_two_opt)
        for loop, closed in ordered:
            if closed and not optimize_travel:
                if np.linalg.norm(loop[0] - loop[-1]) < 1e-6:
                    loop = loop[:-1]
                loop = _seam_start(loop, k * seam_rotation_deg_per_layer)
            tp.moves.append(Move(loop[0][0], loop[0][1], z_dep, None, False, k, line))
            line += 1


            targets = list(loop[1:]) + ([loop[0]] if closed else [])
            for p in targets:
                tp.moves.append(Move(p[0], p[1], z_dep, feed_mm_min, True, k, line))
                line += 1
        k += 1
    if run_in_mm > 0:
        _add_run_ins(tp, run_in_mm)
    return tp


def to_gcode(toolpath: Toolpath) -> str:

    toolpath.require_sense_coverage()
    lines = ["; generated by waam_pipeline.slicer", "G21", "G90", "M83"]
    layer = None
    for m in toolpath.moves:
        if m.layer != layer:
            lines.append(f";LAYER:{m.layer}")
            layer = m.layer
        cmd = "G1" if m.deposit else "G0"
        words = f"{cmd} X{m.x:.3f} Y{m.y:.3f} Z{m.z:.3f}"
        if m.deposit:
            words += " E1"
        if m.feed is not None and m.deposit:
            words += f" F{m.feed:.0f}"
        lines.append(words)
    return "\n".join(lines) + "\n"


def elbow_mesh(
    bend_radius_mm: float = 100.0,
    tube_radius_mm: float = 25.0,
    rings: int = 60,
    around: int = 40,
) -> np.ndarray:


    us = np.linspace(0.0, np.pi / 2, rings)
    vs = np.linspace(0.0, 2 * np.pi, around, endpoint=False)
    grid = np.empty((rings, around, 3))
    for i, u in enumerate(us):
        center = np.array([bend_radius_mm * (1 - np.cos(u)), 0.0, bend_radius_mm * np.sin(u)])
        n_hat = np.array([-np.cos(u), 0.0, np.sin(u)])
        b_hat = np.array([0.0, 1.0, 0.0])
        for j, v in enumerate(vs):
            grid[i, j] = center + tube_radius_mm * (np.cos(v) * n_hat + np.sin(v) * b_hat)
    tris = []
    for i in range(rings - 1):
        for j in range(around):
            j2 = (j + 1) % around
            a, b, c, d = grid[i, j], grid[i, j2], grid[i + 1, j], grid[i + 1, j2]
            tris.append([a, b, c])
            tris.append([b, d, c])
    return np.array(tris)
