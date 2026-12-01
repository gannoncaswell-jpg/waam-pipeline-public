from __future__ import annotations

from dataclasses import replace
from math import hypot, isfinite

from .toolpath import Move, Toolpath


HOP_MM = 10.0
_EPS = 1e-6


def _finite(value, what: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError(f"{what} must be a finite number")
    if positive and value <= 0:
        raise ValueError(f"{what} must be positive")
    return float(value)


def _pattern(offsets_mm, what: str) -> list[float]:
    if isinstance(offsets_mm, (int, float)):
        offsets_mm = (offsets_mm,)
    values = [_finite(v, what) for v in offsets_mm]
    if not values:
        raise ValueError(f"{what} needs at least one value")
    return values


def stagger_pattern(stagger_mm: float, period: int = 3) -> list[float]:


    d = _finite(stagger_mm, "stop stagger", positive=True)
    if type(period) is not int or period < 2:
        raise ValueError("stagger period must be a whole number >= 2")
    return [d * (2 * i / (period - 1) - 1) for i in range(period)]


def _xy_same(a: Move, b: Move) -> bool:
    return hypot(a.x - b.x, a.y - b.y) <= _EPS


def _passes(moves: list[Move]) -> list[tuple[int, int]]:

    out, i = [], 0
    while i < len(moves):
        if not moves[i].deposit:
            i += 1
            continue
        j = i
        while j + 1 < len(moves) and moves[j + 1].deposit:
            j += 1
        if i > 0:
            out.append((i, j))
        i = j + 1
    return out


def _planar(moves: list[Move], first: int, last: int) -> bool:
    start = moves[first - 1]
    return all(abs(m.z - start.z) <= _EPS and m.layer == moves[first].layer
               for m in moves[first:last + 1])


def _closed(moves: list[Move], first: int, last: int) -> bool:
    return _xy_same(moves[first - 1], moves[last])


def _length(points) -> float:
    return sum(hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:]))


def _travel(like: Move, x: float, y: float, z: float) -> Move:
    return replace(like, x=float(x), y=float(y), z=float(z), feed=None, deposit=False)


def _clear_after(moves: list[Move], stop: int, old: Move, hop_mm: float) -> None:

    j = stop + 1
    if j >= len(moves):
        return
    new, nxt = moves[stop], moves[j]
    if _xy_same(nxt, new):
        return
    pure_lift = (_xy_same(nxt, old) and nxt.z > old.z + _EPS
                 and (j + 1 >= len(moves) or not moves[j + 1].deposit))
    if pure_lift:
        moves[j] = replace(nxt, x=new.x, y=new.y)
        return
    h = max(new.z, nxt.z) + hop_mm
    moves[j:j] = [_travel(new, new.x, new.y, h), _travel(new, nxt.x, nxt.y, h)]


def _relocate_start(moves: list[Move], t: int, x: float, y: float, hop_mm: float) -> int:


    old = moves[t]
    moves[t] = replace(old, x=float(x), y=float(y))
    if t == 0:
        return 0
    r = moves[t - 1]
    if _xy_same(r, moves[t]):
        return 0
    if not r.deposit and _xy_same(r, old) and r.z > old.z + _EPS:
        if t >= 2 and _xy_same(moves[t - 2], old):

            moves[t:t] = [_travel(r, x, y, r.z)]
            return 1
        moves[t - 1] = replace(r, x=float(x), y=float(y))
        return 0
    h = max(r.z, old.z) + hop_mm
    moves[t:t] = [_travel(r, r.x, r.y, h), _travel(r, x, y, h)]
    return 2


def _arc_point(points, distance: float):

    run = 0.0
    for k, (a, b) in enumerate(zip(points, points[1:])):
        seg = hypot(b[0] - a[0], b[1] - a[1])
        if seg > 0 and run + seg >= distance - 1e-12:
            f = min(1.0, max(0.0, (distance - run) / seg))
            return (a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1])), k, f
        run += seg
    return tuple(points[-1][:2]), len(points) - 2, 1.0


def reseam_closed(tp: Toolpath, min_shift_mm: float, *, hop_mm: float = HOP_MM) -> Toolpath:


    shift_min = _finite(min_shift_mm, "minimum seam shift", positive=True)
    hop = _finite(hop_mm, "hop height", positive=True)
    moves = list(tp.moves)
    passes = _passes(moves)
    delta, shifts = 0, []
    for p, (first0, last0) in enumerate(passes):
        first, last = first0 + delta, last0 + delta
        if p == 0 or not _planar(moves, first, last) or not _closed(moves, first, last):
            continue
        end = moves[passes[p - 1][1] + delta]
        deps = moves[first:last + 1]
        verts = [moves[first - 1]] + deps[:-1]
        pts = [(v.x, v.y) for v in verts] + [(verts[0].x, verts[0].y)]
        perimeter = _length(pts)
        if shift_min >= perimeter:
            raise ValueError(f"minimum seam shift {shift_min:g} mm is not less than the "
                             f"{perimeter:.1f} mm loop at move {first}")
        target = (_project(pts, (end.x, end.y)) + shift_min) % perimeter
        (x, y), i, f = _arc_point(pts, target)
        if f >= 1 - 1e-9:
            i, f = (i + 1) % len(deps), 0.0
        if f <= 1e-9:
            rotated = deps[i:] + deps[:i]
            x, y = verts[i].x, verts[i].y
        else:

            split = replace(deps[i], x=x, y=y)
            rotated = deps[i:] + deps[:i] + [split]
        shifts.append(round(shift_min, 6))
        added = len(rotated) - len(deps)
        moves[first:last + 1] = rotated
        delta += added + _relocate_start(moves, first - 1, x, y, hop)
    out = replace(tp, moves=moves, meta=dict(tp.meta))
    out.meta["reseam"] = {"min_shift_mm": shift_min, "passes": len(shifts)}
    return out


def _project(pts, q) -> float:

    best, best_s, run = float("inf"), 0.0, 0.0
    for a, b in zip(pts, pts[1:]):
        ex, ey = b[0] - a[0], b[1] - a[1]
        seg2 = ex * ex + ey * ey
        f = 0.0 if seg2 == 0 else min(1.0, max(0.0, ((q[0] - a[0]) * ex + (q[1] - a[1]) * ey) / seg2))
        d = hypot(a[0] + f * ex - q[0], a[1] + f * ey - q[1])
        if d < best - 1e-12:
            best, best_s = d, run + f * seg2 ** 0.5
        run += seg2 ** 0.5
    return best_s


def stagger_stops(tp: Toolpath, offsets_mm, *, hop_mm: float = HOP_MM) -> Toolpath:


    pattern = _pattern(offsets_mm, "stop offset")
    hop = _finite(hop_mm, "hop height", positive=True)
    moves = list(tp.moves)
    delta, applied = 0, []
    for first0, last0 in _passes(tp.moves):
        first, last = first0 + delta, last0 + delta
        if not _planar(moves, first, last) or _closed(moves, first, last):
            continue
        offset = pattern[moves[first].layer % len(pattern)]
        if abs(offset) <= _EPS:
            continue
        before = len(moves)
        old = moves[last]
        pts = [(m.x, m.y) for m in moves[first - 1:last + 1]]
        if offset > 0:
            k = len(pts) - 1
            while k > 0 and hypot(pts[k][0] - pts[k - 1][0], pts[k][1] - pts[k - 1][1]) <= _EPS:
                k -= 1
            if k == 0:
                continue
            a, b = pts[k - 1], pts[k]
            seg = hypot(b[0] - a[0], b[1] - a[1])
            ux, uy = (b[0] - a[0]) / seg, (b[1] - a[1]) / seg
            moves.insert(last + 1, replace(old, x=old.x + offset * ux, y=old.y + offset * uy))
            stop = last + 1
        else:
            total = _length(pts)
            if -offset > total / 2 + 1e-9:
                raise ValueError(f"a {-offset:g} mm back-step leaves less than half of the "
                                 f"{total:.1f} mm pass ending at move {last}")
            (x, y), k, f = _arc_point(pts, total + offset)
            stop = first + k
            moves[stop] = replace(moves[stop], x=x, y=y)
            del moves[stop + 1:last + 1]
        applied.append((moves[stop].layer, offset))
        _clear_after(moves, stop, old, hop)
        delta += len(moves) - before
    out = replace(tp, moves=moves, meta=dict(tp.meta))
    out.meta["stop_stagger"] = {"offsets_mm": pattern, "applied": applied}
    return out


def stagger_starts(tp: Toolpath, offsets_mm, *, radius_mm: float = 1.0,
                   hop_mm: float = HOP_MM) -> Toolpath:


    pattern = _pattern(offsets_mm, "start offset")
    if any(v < 0 for v in pattern):
        raise ValueError("start offsets must be >= 0 (they run along the pass)")
    radius = _finite(radius_mm, "stop radius", positive=True)
    hop = _finite(hop_mm, "hop height", positive=True)
    moves = list(tp.moves)
    passes = _passes(moves)
    stops: dict[tuple[int, int], list[Move]] = {}
    for _, last in passes:
        stops.setdefault((moves[last].copy, moves[last].layer), []).append(moves[last])
    delta, applied = 0, []
    for first0, last0 in passes:
        first, last = first0 + delta, last0 + delta
        if not _planar(moves, first, last) or _closed(moves, first, last):
            continue
        layer, copy = moves[first].layer, moves[first].copy
        offset = pattern[layer % len(pattern)]
        start = moves[first - 1]
        earlier = [k for c, k in stops if c == copy and k < layer]
        below = stops[(copy, max(earlier))] if earlier else []
        if offset <= _EPS or not any(hypot(s.x - start.x, s.y - start.y) <= radius for s in below):
            continue
        pts = [(m.x, m.y) for m in moves[first - 1:last + 1]]
        total = _length(pts)
        if offset > total / 2 + 1e-9:
            raise ValueError(f"a {offset:g} mm start offset is more than half of the "
                             f"{total:.1f} mm pass starting at move {first - 1}")
        (x, y), _, _ = _arc_point(pts, offset)
        back = replace(moves[first], x=start.x, y=start.y, z=start.z)
        moves.insert(first, back)
        delta += 1 + _relocate_start(moves, first - 1, x, y, hop)
        applied.append((layer, offset))
    out = replace(tp, moves=moves, meta=dict(tp.meta))
    out.meta["start_stagger"] = {"offsets_mm": pattern, "radius_mm": radius, "applied": applied}
    return out


def crater_slowdown(tp: Toolpath, length_mm: float, feed_scale: float) -> Toolpath:


    length = _finite(length_mm, "crater length", positive=True)
    scale = _finite(feed_scale, "crater feed scale", positive=True)
    if scale >= 1:
        raise ValueError("crater feed scale must be below 1 (it slows the end of the pass)")
    moves = list(tp.moves)
    slowed: set[int] = set()
    for first, last in reversed(_passes(moves)):
        if any(m.feed is None for m in moves[first:last + 1]):
            raise ValueError(f"the pass ending at move {last} has a deposit move with no feed "
                             "to scale")
        remaining, i = length, last
        while i >= first and remaining > 1e-9:
            a, b = moves[i - 1], moves[i]
            seg = ((b.x - a.x) ** 2 + (b.y - a.y) ** 2 + (b.z - a.z) ** 2) ** 0.5
            moves[i] = replace(b, feed=b.feed * scale)
            slowed.add(id(moves[i]))
            if seg > remaining + 1e-9:
                f = 1.0 - remaining / seg
                moves.insert(i, replace(b, x=a.x + f * (b.x - a.x), y=a.y + f * (b.y - a.y),
                                        z=a.z + f * (b.z - a.z)))
                break
            remaining -= seg
            i -= 1
    out = replace(tp, moves=moves, meta=dict(tp.meta))
    out.meta["crater"] = {"length_mm": length, "feed_scale": scale,
                          "moves": [k for k, m in enumerate(moves) if id(m) in slowed]}
    return out


def travel_report(tp: Toolpath, *, hover_mm: float = 50.0,
                  travel_mm_min: float | None = None) -> dict:


    from .plan import build_plan
    from .robots.ar1440 import AIR_MM_MIN

    speed = AIR_MM_MIN if travel_mm_min is None else _finite(
        travel_mm_min, "travel speed", positive=True)
    steps = build_plan(tp, lambda xyz: (0.0,) * 6, hover_mm=hover_mm, settle_s=0.0)
    total, last = 0.0, None
    for st in steps:
        if st.xyz is None or not st.is_motion:
            continue
        if last is not None and st.role in ("hover", "descend", "air"):
            total += sum((b - a) ** 2 for a, b in zip(last, st.xyz)) ** 0.5
        last = st.xyz
    return {"ir_travel_mm": tp.travel_length(), "job_travel_mm": total,
            "job_travel_s": total * 60.0 / speed, "travel_mm_min": speed}
