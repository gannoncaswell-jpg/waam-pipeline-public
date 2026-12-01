from __future__ import annotations

from dataclasses import dataclass, field, replace
from fractions import Fraction

import numpy as np

from . import cell_lc, pvar_map
from .substrate import MAX_TILT_DEG, Substrate
from .touch import SEARCH_OVERTRAVEL_MM, Probe


CHORD_TOL_MM = 0.05

PIT_MM = 1.0

MIN_STATION_GAP_MM = 2.0
_SENSE_BASE = pvar_map.base("plate_sense")
_SENSE_SIZE = pvar_map.size("plate_sense")


def _require_physical(plate):
    if plate.gap_direction is None:
        raise ValueError("Sensing needs a version 2 substrate with a verified TOOL 0 offset and physical surface; register the plate again")


def sense_plan(plate, *, spacing_mm=40.0, inset_mm=10.0, max_points=_SENSE_SIZE,
               approach_mm=25.0, overtravel_mm=SEARCH_OVERTRAVEL_MM) -> list[Probe]:
    _require_physical(plate)
    for name, value, positive in (("spacing_mm", spacing_mm, True),
                                  ("inset_mm", inset_mm, False),
                                  ("approach_mm", approach_mm, True),
                                  ("overtravel_mm", overtravel_mm, True)):
        if (type(value) not in (int, float) or not np.isfinite(value)
                or value < 0 or (positive and value == 0)):
            raise ValueError(f"{name} must be finite and {'positive' if positive else 'nonnegative'}")
    if type(max_points) is not int or not 2 <= max_points <= _SENSE_SIZE:
        raise ValueError(f"max_points must be an integer from 2 to {_SENSE_SIZE} "
                         f"({pvar_map.label('plate_sense')})")
    lo = plate.corners.min(axis=0) + inset_mm
    hi = plate.corners.max(axis=0) - inset_mm
    span = hi - lo
    if np.any(span < 0) or span.max() <= 0:
        raise ValueError("Fewer than two sense points fit inside the substrate inset")
    spacing = min(spacing_mm, float(span.max()))
    while True:
        counts = [int(np.floor(length / spacing)) + 1 for length in span]
        first = (lo + hi - (np.asarray(counts) - 1) * spacing) / 2
        uv = []
        for row in range(counts[1]):
            for column in range(counts[0]):
                point = first + spacing * np.array([column, row])
                if np.min(plate.edge_distances(point)) >= inset_mm - 1e-8:
                    uv.append(point)
                    if len(uv) > max_points:
                        break
            if len(uv) > max_points:
                break
        if len(uv) <= max_points:
            break
        spacing *= 1.1
    if len(uv) < 2:
        raise ValueError("Fewer than two sense points fit inside the substrate inset")
    probes = []
    for i, point in enumerate(uv):
        expected = plate.origin + plate.basis[:, :2] @ point + plate.physical_shift_robot
        probes.append(Probe(name=f"sense_{i:02d}", expected=expected,
                            start=expected + [0, 0, approach_mm],
                            target=expected - [0, 0, overtravel_mm]))
    return probes


def _terms(xy, quadratic):
    x, y = np.asarray(xy, float).T
    terms = [np.ones_like(x), x, y]
    if quadratic:
        terms.extend((x * x, x * y, y * y))
    return np.column_stack(terms)


def _touch_quadratic(xy):


    xy = np.asarray(xy, float)
    centered = xy - xy.mean(axis=0)
    _, _, axes = np.linalg.svd(centered, full_matrices=False)
    uv = centered @ axes.T
    span = np.ptp(uv, axis=0)
    if len(xy) < 3 or len(span) < 2 or span.min() < MIN_STATION_GAP_MM:
        raise ValueError("Sensed Z needs at least three non-collinear touches spread across the substrate. "
                         "These touches are on or too close to one line to measure transverse slope. "
                         "Use a grid with separated rows; corner heights are not used.")
    if len(xy) < 10:
        return False


    terms = _terms(uv / span, True)
    norms = np.linalg.norm(terms, axis=0)
    if np.any(norms < 1e-12):
        return False
    terms /= norms
    singular = np.linalg.svd(terms, compute_uv=False)
    return bool(singular[-1] > 1e-3 * singular[0])


def sense_plan_along(plate, toolpath, origin, *, spacing_mm=20.0, inset_mm=10.0,
                     max_points=_SENSE_SIZE, approach_mm=25.0,
                     overtravel_mm=SEARCH_OVERTRAVEL_MM) -> list[Probe]:

    from .layer_sense import _at, _chords, _positive

    _require_physical(plate)
    spacing = _positive("spacing_mm", spacing_mm)
    inset = _positive("inset_mm", inset_mm, zero=True)
    approach = _positive("approach_mm", approach_mm)
    overtravel = _positive("overtravel_mm", overtravel_mm)
    if type(max_points) is not int or not 2 <= max_points <= _SENSE_SIZE:
        raise ValueError(f"max_points must be an integer from 2 to {_SENSE_SIZE} "
                         f"({pvar_map.label('plate_sense')})")
    origin = np.asarray(origin, float)
    if origin.shape != (3,) or not np.isfinite(origin).all():
        raise ValueError("Path sensing needs a finite robot-frame origin")
    deposits = [move for move in toolpath.moves if move.deposit]
    if not deposits:
        raise ValueError("The build has no weld moves to sense")
    if toolpath.moves[0].deposit:
        raise ValueError("The toolpath's first move deposits, so it has no weld start")
    lowest = min(move.z - move.seat for move in deposits)
    passes, run = [], []
    for i, move in enumerate(toolpath.moves):
        if move.deposit:
            run.append((toolpath.moves[i - 1], move, i))
        elif run:
            passes.append(run)
            run = []
    if run:
        passes.append(run)
    passes = [run for run in passes
              if all(abs(move.z - move.seat - lowest) <= 1e-6
                     for start, end, _ in run for move in (start, end))]
    lengths = [float(_chords(run)[3].sum()) for run in passes]
    shift = np.asarray(plate.physical_shift_robot)
    inverse = np.linalg.inv(plate.basis[:2, :2])

    def stations(step):
        points = []
        for run, length in zip(passes, lengths):
            if length <= 1e-9:
                continue


            intervals = max(1, int(np.ceil(length / step - 1e-9))) if np.isfinite(step) else 1
            for j in range(intervals + 1):
                point, _ = _at(run, length * j / intervals)
                xy = point[:2] + origin[:2]
                uv = inverse @ (xy - plate.origin[:2] - shift[:2])
                if np.min(plate.edge_distances(uv)) < inset - 1e-8:
                    continue
                if any(np.linalg.norm(xy - previous[:2]) < MIN_STATION_GAP_MM for previous in points):
                    continue
                points.append(plate.origin + plate.basis[:, :2] @ uv + shift)
                if len(points) > max_points:
                    return points
        return points

    if len(stations(np.inf)) > max_points:
        raise ValueError("The base passes need more endpoint touches than max_points allows")
    while True:
        expected = stations(spacing)
        if len(expected) <= max_points:
            break
        spacing *= 1.1
    if len(expected) < 2:
        raise ValueError("Fewer than two sense points fit along the base passes inside the substrate inset")
    return [Probe(name=f"path_{i:02d}", expected=point,
                  start=point + [0, 0, approach], target=point - [0, 0, overtravel])
            for i, point in enumerate(expected)]


def _cross(a, b):
    return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]


def _orient(p, q, r):
    return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])


def _in_circle(a, b, c, d):

    rows = [(p[0] - d[0], p[1] - d[1]) for p in (a, b, c)]
    (a1, a2), (b1, b2), (c1, c2) = rows
    a3, b3, c3 = (x * x + y * y for x, y in rows)
    return a1 * (b2 * c3 - b3 * c2) - a2 * (b1 * c3 - b3 * c1) + a3 * (b1 * c2 - b2 * c1)


def _triangulate(xy):


    pts = [(Fraction(float(x)), Fraction(float(y))) for x, y in np.asarray(xy, float)]
    count = len(pts)
    a, b, c, d = (0, 1, 2, 3) if _orient(pts[0], pts[1], pts[2]) > 0 else (3, 2, 1, 0)
    triangles = [(a, b, c), (a, c, d)]
    if _in_circle(pts[a], pts[b], pts[c], pts[d]) > 0:
        triangles = [(a, b, d), (b, c, d)]
    for i in range(4, count):
        cavity = [tri for tri in triangles if _in_circle(*(pts[k] for k in tri), pts[i]) > 0]
        boundary = {}
        for a, b, c in cavity:
            for edge in ((a, b), (b, c), (c, a)):
                key = tuple(sorted(edge))
                if key in boundary:
                    del boundary[key]
                else:
                    boundary[key] = edge
        triangles = [tri for tri in triangles if tri not in cavity]
        for a, b in boundary.values():
            area = _orient(pts[a], pts[b], pts[i])
            if area > 0:
                triangles.append((a, b, i))
            elif area < 0:
                raise ValueError("Sensed points could not be triangulated; recheck the touch stations")
    hull = abs(_orient(pts[0], pts[1], pts[2])) + abs(_orient(pts[0], pts[2], pts[3]))
    areas = [_orient(*(pts[k] for k in tri)) for tri in triangles]
    used = {k for tri in triangles for k in tri}
    if not triangles or min(areas) <= 0 or sum(areas) != hull or used != set(range(count)):
        raise ValueError("Sensed points could not be triangulated; recheck the touch stations")
    return np.asarray(triangles, dtype=int)


@dataclass(frozen=True)
class SensedPlate(Substrate):
    _coefficients: np.ndarray = field(default_factory=lambda: np.zeros(3))
    _fit_center: np.ndarray = field(default_factory=lambda: np.zeros(2))
    _scale: float = 100.0
    _samples: np.ndarray = field(default_factory=lambda: np.empty((0, 3)))
    _tin_xyz: np.ndarray = field(default_factory=lambda: np.empty((0, 3)))
    _tin_tri: np.ndarray = field(default_factory=lambda: np.empty((0, 3), dtype=int))
    _rms: float = 0.0
    _worst: str = ""
    _height_source: str = "corners-and-touches"


    _corner_offsets: tuple = ()

    def shifted(self, offset):
        offset = np.asarray(offset, float)
        coefficients = self._coefficients.copy()
        coefficients[0] -= offset[2]
        return replace(self, origin=self.origin - offset, points=self.points - offset,
                       _fit_center=self._fit_center - offset[:2],
                       _coefficients=coefficients, _samples=self._samples - offset,
                       _tin_xyz=self._tin_xyz - offset)

    def _polygon(self):
        if len(self._tin_tri):
            xy = self._tin_xyz[:4, :2]
            return xy if _cross(xy[1] - xy[0], xy[2] - xy[1]) > 0 else xy[::-1]
        return self.corners @ self.basis[:2, :2].T + self.origin[:2]

    def _uv(self, xy):
        return (np.asarray(xy, float).reshape(-1, 2) - self.origin[:2]) @ np.linalg.inv(self.basis[:2, :2]).T

    def _horizontal(self, xy):
        xy = np.asarray(xy, float).reshape(-1, 2)
        sides = self.edge_distances(self._uv(xy))
        inside = np.all(sides >= -1e-8, axis=1)
        a = self._polygon()
        ab = np.roll(a, -1, axis=0) - a
        if len(self._tin_tri):
            inside = np.all(_cross(ab, xy[:, None, :] - a) / np.linalg.norm(ab, axis=1) >= -1e-8, axis=1)
        t = np.clip(((xy[:, None, :] - a) * ab).sum(2) / (ab * ab).sum(1), 0, 1)
        nearest = a + t[:, :, None] * ab
        distances = np.linalg.norm(xy[:, None, :] - nearest, axis=2)
        edge = distances.argmin(axis=1)
        horizontal = distances[np.arange(len(xy)), edge]
        horizontal[inside] *= -1
        clamped = nearest[np.arange(len(xy)), edge].copy()
        clamped[inside] = xy[inside]
        return horizontal, inside, clamped

    def _evaluate(self, xy):
        if len(self._tin_tri):
            triangle, weights = self._facet(xy)
            return (self._tin_xyz[self._tin_tri[triangle], 2] * weights).sum(axis=1)
        q = (np.asarray(xy, float).reshape(-1, 2) - self._fit_center) / self._scale
        return _terms(q, len(self._coefficients) == 6) @ self._coefficients

    def _facet(self, xy):
        xy = np.asarray(xy, float).reshape(-1, 2)
        vertices = self._tin_xyz[self._tin_tri, :2]
        a = vertices[:, 0]
        ab, ac = vertices[:, 1] - a, vertices[:, 2] - a
        delta = xy[:, None, :] - a
        determinant = _cross(ab, ac)
        u = _cross(delta, ac) / determinant
        v = _cross(ab, delta) / determinant
        weights = np.stack((1 - u - v, u, v), axis=2)
        score = weights.min(axis=2)
        triangle = score.argmax(axis=1)
        chosen = weights[np.arange(len(xy)), triangle]
        if np.any(chosen.min(axis=1) < -1e-8):
            raise ValueError("Point lies outside the sensed triangulation")
        return triangle, chosen

    def _facet_gradients(self):
        vertices = self._tin_xyz[self._tin_tri]
        delta = vertices[:, 1:] - vertices[:, :1]
        return np.linalg.solve(delta[:, :, :2], delta[:, :, 2, None])[:, :, 0]

    def surface(self, x, y):

        x, y = np.broadcast_arrays(np.asarray(x, float), np.asarray(y, float))
        xy = np.column_stack((x.ravel(), y.ravel()))
        return self._evaluate(self._horizontal(xy)[2]).reshape(x.shape)

    def datum(self, x, y):
        return self.surface(x, y) - self.physical_shift_robot[2]

    def _gradient(self, xy):
        if len(self._tin_tri):
            return self._facet_gradients()[self._facet(xy)[0]]
        q = (np.asarray(xy, float).reshape(-1, 2) - self._fit_center) / self._scale
        c = self._coefficients
        gradient = np.tile(c[1:3], (len(q), 1))
        if len(c) == 6:
            gradient += q @ np.array([[2 * c[3], c[4]], [c[4], 2 * c[5]]])
        return gradient / self._scale

    def _height_range(self):
        if len(self._tin_tri):
            return [float(self._tin_xyz[:, 2].min()), float(self._tin_xyz[:, 2].max())]
        polygon = self._polygon()
        candidates = list(polygon)
        c = self._coefficients
        if len(c) == 6:
            hessian = np.array([[2 * c[3], c[4]], [c[4], 2 * c[5]]]) / self._scale**2
            for a, b in zip(polygon, np.roll(polygon, -1, axis=0)):
                edge = b - a
                denominator = float(edge @ hessian @ edge)
                if abs(denominator) > 1e-12:
                    t = -float(self._gradient(a)[0] @ edge) / denominator
                    if 0 < t < 1:
                        candidates.append(a + t * edge)
            if np.linalg.matrix_rank(hessian) == 2:
                stationary = self._fit_center - np.linalg.solve(hessian, c[1:3] / self._scale)
                if np.min(self.edge_distances(self._uv(stationary))) >= -1e-8:
                    candidates.append(stationary)
        heights = self._evaluate(candidates)
        return [float(heights.min()), float(heights.max())]

    def distance(self, points, *, contact=False):
        points = np.asarray(points, float).reshape(-1, 3)
        horizontal, inside, clamped = self._horizontal(points[:, :2])
        top = self._evaluate(clamped)
        if contact:
            top -= self.physical_shift_robot[2]
        height = points[:, 2] - top
        vertical = np.maximum(height, -self.thickness - height)
        d = np.hypot(np.maximum(horizontal, 0), np.maximum(vertical, 0)) + np.minimum(np.maximum(horizontal, vertical), 0)
        if contact:
            d[inside] = height[inside]
        d[np.abs(d) < 1e-6] = 0
        return d

    def mesh(self):
        if len(self._tin_tri):
            top = self._tin_xyz[self._tin_tri]
            bottom = top[:, ::-1] - [0, 0, self.thickness]
            boundary = {}
            for a, b, c in self._tin_tri:
                for edge in ((a, b), (b, c), (c, a)):
                    key = tuple(sorted(edge))
                    if key in boundary:
                        del boundary[key]
                    else:
                        boundary[key] = edge
            sides = []
            for i, j in boundary.values():
                a, b = self._tin_xyz[[i, j]]
                c, d = np.array([a, b]) - [0, 0, self.thickness]
                sides.extend(((a, c, d), (a, d, b)))
            return np.concatenate((top, bottom, np.asarray(sides)))
        a, b, c, d = self._polygon()
        axis = np.linspace(0, 1, 9)
        u, v = np.meshgrid(axis, axis)
        xy = ((1 - u)[..., None] * (1 - v)[..., None] * a
              + u[..., None] * (1 - v)[..., None] * b
              + u[..., None] * v[..., None] * c
              + (1 - u)[..., None] * v[..., None] * d)
        top = np.column_stack((xy.reshape(-1, 2), self._evaluate(xy.reshape(-1, 2))))
        vertices = np.vstack((top, top - [0, 0, self.thickness]))
        faces = []
        for row in range(8):
            for column in range(8):
                i = row * 9 + column
                faces.extend(((i, i + 1, i + 10), (i, i + 10, i + 9),
                              (i + 81, i + 91, i + 82), (i + 81, i + 90, i + 91)))
        perimeter = list(range(9)) + list(range(17, 81, 9)) + list(range(79, 71, -1)) + list(range(63, 0, -9))
        for i, j in zip(perimeter, perimeter[1:] + perimeter[:1]):
            faces.extend(((i, i + 81, j + 81), (i, j + 81, j)))
        return vertices[np.asarray(faces)]

    def _edge_splits(self, start, end):
        direction = end - start
        length2 = float(direction @ direction)
        edges = {}
        for a, b, c in self._tin_tri:
            for edge in ((a, b), (b, c), (c, a)):
                key = tuple(sorted(edge))
                edges[key] = edges.get(key, 0) + 1
        exterior = not self._horizontal([start, end])[1].all()
        splits = [1.0]
        for i, j in sorted(edges):
            a, b = self._tin_xyz[[i, j], :2]
            edge = b - a
            if exterior and edges[i, j] == 1:

                projection = float(direction @ edge)
                if abs(projection) > 1e-12 * np.sqrt(length2 * float(edge @ edge)):
                    splits.extend(float((p - start) @ edge / projection) for p in (a, b))
            denominator = _cross(direction, edge)
            if abs(denominator) <= 1e-12 * np.sqrt(length2 * float(edge @ edge)):
                if abs(_cross(a - start, direction)) <= 1e-8 * np.sqrt(length2):
                    splits.extend(float((p - start) @ direction / length2) for p in (a, b))
                continue
            t = float(_cross(a - start, edge) / denominator)
            u = float(_cross(a - start, direction) / denominator)
            if -1e-8 <= u <= 1 + 1e-8:
                splits.append(t)
        result = []
        for t in sorted(v for v in splits if 1e-10 < v <= 1):
            if not result or t - result[-1] > 1e-10:
                result.append(t)
        result[-1] = 1.0
        return np.asarray(result)

    def _edge_required(self, bead_width, edge_margin):
        return bead_width / 2 + edge_margin

    def _inner_distance(self, uv):

        return -self._horizontal(np.asarray(uv, float) @ self.basis[:2, :2].T + self.origin[:2])[0]

    def _curved(self):
        return len(self._coefficients) == 6 and np.any(self._coefficients[3:] != 0)

    def _chord_splits(self, start, end, curved, line_no):


        if start is None or np.array_equal(start, end):
            return np.array([1.0]), None
        if len(self._tin_tri):
            t = self._edge_splits(start, end)
            if len(t) > 1024:
                raise ValueError(f"G-code line {line_no}: seating the surface chord needs more than 1024 pieces")
            return t, None
        ends = np.vstack((start, end))
        heights = self.datum(ends[:, 0], ends[:, 1])
        midpoint = (start + end) / 2
        sag = float(self.datum(*midpoint) - heights.mean())
        n = max(1, int(np.ceil(np.sqrt(abs(sag) / CHORD_TOL_MM)))) if curved else 1


        boundary = self._boundary_splits(start, end)
        while True:
            if n > 1024:
                raise ValueError(f"G-code line {line_no}: seating the surface chord needs more than 1024 pieces")
            t = np.linspace(0, 1, n + 1)
            if len(boundary):
                t = np.unique(np.r_[t, boundary])
                if len(t) > 1025:
                    raise ValueError(f"G-code line {line_no}: seating the surface chord needs more than 1024 pieces")
            points = start + t[:, None] * (end - start)
            points[-1] = end
            heights = self.datum(points[:, 0], points[:, 1])
            midpoints = (points[:-1] + points[1:]) / 2
            dips = (self.datum(midpoints[:, 0], midpoints[:, 1])
                    - (heights[:-1] + heights[1:]) / 2)
            if not curved or np.max(np.abs(dips)) <= CHORD_TOL_MM:
                break
            n *= 2
        return t[1:], float(dips.max()) if curved else None

    def _boundary_splits(self, start, end):


        if self._horizontal([start, end])[1].all():
            return np.empty(0)
        direction = end - start
        out = []
        polygon = self._polygon()
        for a, b in zip(polygon, np.roll(polygon, -1, axis=0)):
            edge = b - a
            denominator = _cross(direction, edge)
            if abs(denominator) > 1e-12:
                t = float(_cross(a - start, edge) / denominator)
                u = float(_cross(a - start, direction) / denominator)
                if -1e-8 <= u <= 1 + 1e-8:
                    out.append(t)
            projection = float(direction @ edge)
            if abs(projection) > 1e-12:
                out.extend(float((p - start) @ edge / projection) for p in (a, b))
        return np.asarray(sorted(t for t in out if 1e-10 < t < 1 - 1e-10))

    def place(self, toolpath, *, ox=0, oy=0, bottom=None, gap=0, bead_width=8.6, edge_margin=5):


        if bottom is None:
            bottom = cell_lc.lowest_weld_z(toolpath)
        points = np.asarray(toolpath.deposit_points())
        pivot = (points[:, :2].min(0) + points[:, :2].max(0)) / 2
        self.require_fit(self.fit_report(toolpath, ox=ox, oy=oy, bead_width=bead_width, edge_margin=edge_margin,
                                         bottom=bottom, gap=gap))
        from .overhang import follows_growth

        required = self._edge_required(bead_width, edge_margin)
        band = not follows_growth(toolpath) and self._edge_band_needed(toolpath, ox, oy, required)
        moves = []
        prev = None
        lift = 0.0
        curved = self._curved()
        for move in toolpath.moves:
            local = np.array([move.x - pivot[0] + ox, move.y - pivot[1] + oy])
            xy = self.origin[:2] + self.basis[:2, :2] @ local
            target = np.r_[xy, move.z, move.seat]
            t, dip = self._chord_splits(None if prev is None else prev[:2], xy, curved, move.line_no)
            if dip is not None:
                lift = max(lift, dip)
            pieces = target[None, :] if prev is None else prev + t[:, None] * (target - prev)
            pieces[-1] = target
            heights = self.datum(pieces[:, 0], pieces[:, 1])
            for point, height in zip(pieces, heights):
                z = height + point[2] - bottom + gap
                p = np.r_[point[:2], z] - self.origin
                moves.append(replace(move, x=float(p[0]), y=float(p[1]), z=float(p[2]),
                                     seat=float(point[3] + height - self.origin[2])))
            prev = target
        if lift:
            moves = [replace(move, z=move.z + lift, seat=move.seat + lift) for move in moves]
        placed = self._held(replace(toolpath, moves=moves))
        if not follows_growth(toolpath):


            layers = 1 + max(move.layer for move in toolpath.moves)
            record = {"surface": self.follow_model(required, lift, layers, len(toolpath.moves))} if band else None
            return self._carry_edge_band(placed, record)
        return self._carry_follow(toolpath, placed, lift, required)

    def _held(self, placed):


        from .substrate import held_record

        points = np.asarray(placed.deposit_points(), float).reshape(-1, 3)
        if not len(points):
            return placed
        outside = self._horizontal(points[:, :2] + self.origin[:2])[0]
        return replace(placed, meta=held_record(placed.meta, outside))

    def _carry_follow(self, source, placed, lift, required):


        from .overhang import transform_frame

        if any(_source_key(a) == _source_key(b) for a, b in zip(source.moves, source.moves[1:])):
            raise ValueError("Growth-following overhang requires each sliced move on its own G-code line to "
                             "re-seat on a sensed surface; turn off the path options that split moves, or "
                             "turn off Follow measured growth")
        frame = np.eye(3)
        frame[:2, :2] = self.basis[:2, :2]
        placed = transform_frame(placed, frame)
        layers = len(placed.meta["overhang"]["offsets_mm"])
        data = dict(placed.meta["overhang"],
                    surface=self.follow_model(required, lift, layers, len(source.moves)))
        return replace(placed, meta={**placed.meta, "overhang": data})

    def follow_model(self, required_mm, lift_mm, layers, source_moves):


        return {"kind": "sensed", "origin": self.origin.tolist(), "basis": self.basis.tolist(),
                "corners": self.corners.tolist(),
                "shift": [float(v) for v in self.physical_shift_robot],
                "coefficients": self._coefficients.tolist(), "fit_center": self._fit_center.tolist(),
                "scale": float(self._scale), "tin_xyz": self._tin_xyz.tolist(),
                "tin_tri": self._tin_tri.astype(int).tolist(),
                "edge_required_mm": float(required_mm), "lift_mm": [float(lift_mm)] * layers,
                "source_moves": int(source_moves)}

    @classmethod
    def from_follow_model(cls, model, layers):

        try:
            return _read_follow_model(cls, model, layers)
        except (KeyError, TypeError, ValueError, IndexError):
            raise ValueError("Auto cycle: the sensed-surface record is invalid; Slice & check again") from None

    def metadata(self):
        data = super().metadata()

        data["surface_fit"] = dict(data["surface_fit"], model="sensed")
        data["sensed"] = {
            "points": len(self._samples),
            "fit": "quadratic" if len(self._coefficients) == 6 else "plane",
            "rms_residual_mm": self._rms,
            "max_residual_mm": self.residual,
            "worst": self._worst,
            "height_range_mm": self._height_range(),
            "height_source": self._height_source,
        }
        if self._corner_offsets:
            offsets = [round(float(value), 3) for value in self._corner_offsets]
            data["sensed"].update(corner_offsets_mm=offsets,
                                  corner_offset_mean_mm=round(float(np.mean(self._corner_offsets)), 3))
        if len(self._tin_tri):
            data["sensed"].update(fit="interpolated", max_facet_slope_deg=self.tilt)
        return data

    def setup_metadata(self, platter_z, platter_center_xy):
        data = super().setup_metadata(platter_z, platter_center_xy)
        xy = np.vstack((self._polygon(), self._samples[:, :2]))
        heights = self.datum(xy[:, 0], xy[:, 1]) - float(platter_z)
        data.update(center_height_above_platter_mm=float(self.datum(*self.origin[:2]) - float(platter_z)),
                    height_range_above_platter_mm=[float(heights.min()), float(heights.max())],
                    height_variation_mm=float(np.ptp(heights)))
        return data


def _source_key(move):

    return (move.line_no, move.layer, move.feed, move.deposit, move.region, move.ctwd_lift, move.copy)


def _source_groups(moves):


    groups = []
    for i, move in enumerate(moves):
        if groups and _source_key(moves[groups[-1][-1]]) == _source_key(move):
            groups[-1].append(i)
        else:
            groups.append([i])
    return groups


def _array(value, shape, *, rows=None):

    a = np.asarray(value, float)
    if a.ndim != len(shape) or not np.isfinite(a).all():
        raise ValueError
    for size, want in zip(a.shape, shape):
        if (want is None and not rows[0] <= size <= rows[1]) or (want is not None and size != want):
            raise ValueError
    return a


def _read_follow_model(cls, model, layers):
    if not isinstance(model, dict) or model.get("kind") != "sensed":
        raise ValueError
    coefficients = _array(model["coefficients"], (None,), rows=(3, 6))
    tin_xyz = _array(model["tin_xyz"], (None, 3), rows=(0, 4 + _SENSE_SIZE)) if model["tin_xyz"] else np.empty((0, 3))
    tin_tri = (_array(model["tin_tri"], (None, 3), rows=(1, 2 * len(tin_xyz))) if len(tin_xyz)
               else _array(model["tin_tri"], (0,)).reshape(0, 3))
    basis = _array(model["basis"], (3, 3))
    scale = float(model["scale"])
    required = float(model["edge_required_mm"])
    lifts = [float(v) for v in model["lift_mm"]]
    sources = model["source_moves"]
    if (len(coefficients) not in (3, 6) or (len(tin_xyz) and len(tin_xyz) < 4)
            or np.any(tin_tri != np.round(tin_tri)) or np.any(tin_tri < 0) or np.any(tin_tri >= max(len(tin_xyz), 1))
            or abs(np.linalg.det(basis[:2, :2])) < 1e-9 or not (np.isfinite(scale) and scale > 0)
            or not (np.isfinite(required) and required >= 0) or len(lifts) != layers
            or not all(np.isfinite(v) and v >= 0 for v in lifts)
            or type(sources) is not int or sources < 1):
        raise ValueError
    if len(tin_xyz):
        corners = tin_xyz[tin_tri.astype(int), :2]
        if np.any(_cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]) <= 0):
            raise ValueError
    plate = cls(np.zeros((4, 3)), _array(model["origin"], (3,)), basis, _array(model["corners"], (4, 2)),
                1.0, 0.0, 0.0, physical_shift_robot=tuple(_array(model["shift"], (3,)).tolist()),
                _coefficients=coefficients, _fit_center=_array(model["fit_center"], (2,)), _scale=scale,
                _tin_xyz=tin_xyz, _tin_tri=tin_tri.astype(int))
    return plate, lifts, required, sources


def follow_reseat(toolpath, model, shifts, moved, owners, last, layers):


    moves = toolpath.moves
    plate, lifts, required, sources = SensedPlate.from_follow_model(model, layers)
    groups = _source_groups(moves)
    if len(groups) != sources:
        raise ValueError("Auto cycle: the seated path no longer matches the sliced moves it came from; "
                         "Slice & check again")
    ends = [group[-1] for group in groups]
    origin = plate.origin
    curved = plate._curved()
    old_xy = np.array([[m.x, m.y] for m in moves], float).reshape(-1, 2)
    new_xy = old_xy + np.asarray(shifts, float).reshape(-1, 2) * np.asarray(moved, bool)[:, None]
    unprinted = range(last + 1, len(lifts))
    lift = max((lifts[k] for k in unprinted), default=0.0)
    plans = {}
    for g, group in enumerate(groups):
        end = ends[g]
        if g == 0 or not (moved[end] or moved[ends[g - 1]]):
            continue
        start = ends[g - 1]
        rows = [start] + group
        sigma = plate.datum(old_xy[rows, 0] + origin[0], old_xy[rows, 1] + origin[1]) - origin[2]
        slicer = np.array([moves[i].z - moves[i].seat for i in rows])
        rest = np.array([moves[i].seat - lifts[owners[i]] for i in rows]) - sigma
        along = _along(old_xy[start], old_xy[group])
        a, b = new_xy[start] + origin[:2], new_xy[end] + origin[:2]
        refusal = (f"Auto cycle: overhang layer {owners[end] + 1} of {len(lifts)}, G-code line "
                   f"{moves[end].line_no}: re-seating the moved chord on the sensed surface needs more "
                   "than 1024 pieces. Stop and inspect the part; Slice & check again")
        try:
            t, dip = plate._chord_splits(a, b, curved, moves[end].line_no)
        except ValueError:
            raise ValueError(refusal) from None
        t = _with_kinks(t, along, rest)
        if len(t) > 1024:
            raise ValueError(refusal)
        if dip is not None:

            lift = max(lift, dip)
        xy = a + t[:, None] * (b - a)
        xy[-1] = b
        plans[g] = (t, xy, along, rest, slicer)
    out = []
    for g, group in enumerate(groups):
        if g not in plans:
            for i in group:
                move, rise = moves[i], (lift - lifts[owners[i]] if owners[i] > last else 0.0)
                out.append(replace(move, z=move.z + rise, seat=move.seat + rise) if rise else move)
            continue
        t, xy, along, rest, slicer = plans[g]
        height = plate.datum(xy[:, 0], xy[:, 1]) - origin[2]

        seat = height + np.r_[np.interp(t[:-1], along, rest), rest[-1]] + lift
        z = seat + np.r_[np.interp(t[:-1], along, slicer), slicer[-1]]
        template = moves[group[-1]]
        out.extend(replace(template, x=float(p[0] - origin[0]), y=float(p[1] - origin[1]),
                           z=float(zk), seat=float(sk)) for p, zk, sk in zip(xy, z, seat))
    model = dict(model, lift_mm=[lifts[k] if k <= last else float(lift) for k in range(len(lifts))])
    return out, model


def _along(start, members):

    chord = members[-1] - start
    length2 = float(chord @ chord)
    t = np.ones(len(members)) if length2 <= 1e-18 else np.clip((members - start) @ chord / length2, 0.0, 1.0)
    t[-1] = 1.0
    return np.r_[0.0, np.maximum.accumulate(t)]


def _with_kinks(t, along, rest):


    kinks = []
    for j in range(1, len(along) - 1):
        span = along[j + 1] - along[j - 1]
        if span <= 1e-12:
            continue
        line = rest[j - 1] + (along[j] - along[j - 1]) / span * (rest[j + 1] - rest[j - 1])
        if abs(rest[j] - line) > 1e-9 and 1e-10 < along[j] < 1 - 1e-10:
            kinks.append(along[j])
    merged = []
    for value in sorted(np.r_[t, kinks]):
        if not merged or value - merged[-1] > 1e-10:
            merged.append(float(value))
    merged[-1] = 1.0
    return np.asarray(merged)


def check_reseat(model, moves, last, layers, limit=None, follow=True):


    from .overhang import _owners
    from .substrate import band_heights, in_edge_band

    plate, lifts, required, _ = SensedPlate.from_follow_model(model, layers)
    groups = _source_groups(moves)
    owners = _owners(moves)
    xy = np.array([[m.x, m.y] for m in moves], float).reshape(-1, 2) + plate.origin[:2]
    surface = plate.datum(xy[:, 0], xy[:, 1]) - plate.origin[2] + np.asarray([lifts[o] for o in owners], float)
    band = in_edge_band(band_heights(moves, surface))
    chords = []
    for g, group in enumerate(groups):
        if g and owners[group[-1]] > last:
            rows = [i for i in [groups[g - 1][-1]] + group if band[i]]
            if rows:
                chords.append((xy[rows], moves[group[-1]].deposit, owners[group[-1]]))
    return _require_on_surface(plate, chords, required, layers, limit, follow), required


def _require_on_surface(plate, chords, required, layers, limit=None, follow=True):


    from .overhang import edge_verdict


    worst = {}
    for xy, deposit, layer in chords:
        inner = -float(plate._horizontal(xy)[0].max())
        every, weld = worst.get(layer, (np.inf, np.inf))
        worst[layer] = (min(every, inner), min(weld, inner) if deposit else weld)
    rows = [row for layer in sorted(worst) for row in ((worst[layer][0], layer, False), (worst[layer][1], layer, True))]
    refusal, previews = edge_verdict(rows, required, limit)
    if refusal is not None:
        kind, worst, layer = refusal
        if not follow and kind == "off":
            raise ValueError(f"Layer touch: layer {layer + 1} of {layers} welds {-worst:.2f} mm off the sensed "
                             "plate, where its surface was never measured, and the layer touches put it within "
                             "the part's first 25.4 mm. Stop and inspect the part; move the part further inside "
                             "the plate and re-slice")
        if not follow:
            raise ValueError(f"Layer touch: layer {layer + 1} of {layers} welds {worst:.2f} mm inside the plate "
                             f"edge, under the {required:.2f} mm the placement kept clear (half the bead width "
                             "plus the edge margin), and the layer touches put it within the part's first "
                             "25.4 mm. Stop and inspect the part; move the part further from that edge and re-slice")
        if kind == "off":
            raise ValueError(f"Auto cycle: overhang layer {layer + 1} of {layers} would move {-worst:.2f} mm off "
                             "the sensed plate, where its surface was never measured. Stop and inspect the part; "
                             "re-slice with a smaller Maximum lateral step, or place the part further inside the plate")
        raise ValueError(f"Auto cycle: overhang layer {layer + 1} of {layers} would weld {worst:.2f} mm inside the "
                         f"plate edge, under the {required:.2f} mm the placement kept clear (half the bead width "
                         "plus the edge margin). Stop and inspect the part; re-slice with a smaller Maximum "
                         "lateral step, or place the part further from that edge")
    return previews


def _spikes(physical, triangles, limit_mm):

    spikes = set()
    for i in range(4, len(physical)):
        ring = sorted(set(triangles[np.any(triangles == i, axis=1)].ravel()) - {i})
        design = np.column_stack((np.ones(len(ring)), physical[ring, :2] - physical[i, :2]))
        if np.linalg.matrix_rank(design) == 3:
            height = np.linalg.lstsq(design, physical[ring, 2], rcond=None)[0][0]
            if physical[i, 2] - height > limit_mm:
                spikes.add(i)
    return spikes


def _plate_reference(physical, center, limit_mm, labels, spikes, polygon, *, height_source="corners-and-touches"):


    q = (physical[:, :2] - center) / 100.0
    start = 4 if height_source == "touches" else 0
    fit_q = q[start:]
    quadratic = (_touch_quadratic(physical[start:, :2]) if height_source == "touches" else
                 len(fit_q) >= 10 and np.linalg.matrix_rank(_terms(fit_q, True)) == 6)
    coefficients = np.linalg.lstsq(_terms(fit_q, quadratic), physical[start:, 2], rcond=None)[0]
    residuals = physical[:, 2] - _terms(q, quadratic) @ coefficients
    for i in np.argsort(-np.abs(residuals)):
        r = float(residuals[i])
        if abs(r) <= limit_mm:
            break
        if i >= 4 and r > 0 and i in spikes:
            continue
        kind = "a low reading" if r < 0 else "a raised region that is not an isolated high spot"
        raise ValueError(f"{labels[i]} differs from the smooth fit by {r:+.2f} mm (limit {limit_mm:g} mm, as for "
                         f"the smooth fit): {kind}. Only an isolated high spot, above its own neighbouring "
                         "touches, may stand further above it. Recheck the touches")

    corners = (np.asarray(polygon, float) - center) / 100.0
    gradient = np.tile(coefficients[1:3], (len(corners), 1))
    if quadratic:
        c = coefficients
        gradient = gradient + corners @ np.array([[2 * c[3], c[4]], [c[4], 2 * c[5]]])

    tilt = float(np.degrees(np.arctan(np.linalg.norm(gradient / 100.0, axis=1).max())))
    if tilt > MAX_TILT_DEG:
        raise ValueError(f"The plate's smooth trend tilts {tilt:.2f} degrees (limit {MAX_TILT_DEG:g}). "
                         "Level the plate for vertical-torch welding, or recheck the touches")
    return coefficients, quadratic


def _fit_interpolated(plate, physical, samples, labels, max_low_mm, *, height_source="corners-and-touches"):
    for i, point in enumerate(physical):
        near = np.flatnonzero(np.linalg.norm(physical[:i, :2] - point[:2], axis=1) < 1.0)
        if len(near):
            raise ValueError(f"{labels[i]} and {labels[int(near[0])]} are closer than 1.0 mm in XY; each touch needs its own station")
    polygon = physical[:4, :2]
    if _cross(polygon[1] - polygon[0], polygon[2] - polygon[1]) < 0:
        polygon = polygon[::-1]
    edges = np.roll(polygon, -1, axis=0) - polygon
    distances = _cross(edges, physical[4:, None, :2] - polygon) / np.linalg.norm(edges, axis=1)
    outside = np.flatnonzero(np.any(distances < -1e-8, axis=1))
    if len(outside):
        raise ValueError(f"{labels[int(outside[0]) + 4]}: sensed point lies outside the physical corner polygon. Recheck the touch and corner registration.")
    triangles = _triangulate(physical[:, :2])
    delta = physical[triangles][:, 1:] - physical[triangles][:, :1]
    gradients = np.linalg.solve(delta[:, :, :2], delta[:, :, 2, None])[:, :, 0]
    slopes = np.degrees(np.arctan(np.linalg.norm(gradients, axis=1)))
    steepest = int(np.argmax(slopes))
    if slopes[steepest] > MAX_TILT_DEG:
        names = ", ".join(labels[i] for i in triangles[steepest])
        raise ValueError(f"Facet {names} has slope {slopes[steepest]:.2f} degrees (limit {MAX_TILT_DEG:g} degrees). Level the plate or recheck the touches.")
    for i in range(4, len(physical)):
        neighbours = set(triangles[np.any(triangles == i, axis=1)].ravel()) - {i}
        depth = min(physical[j, 2] for j in neighbours) - physical[i, 2]
        if depth > PIT_MM:
            raise ValueError(f"{labels[i]} is a narrow pit, {depth:.2f} mm below its lowest neighbour; recheck the touch, or use the smooth fit")
    center = plate.origin[:2].copy()
    coefficients, quadratic = _plate_reference(physical, center, max_low_mm, labels,
                                               _spikes(physical, triangles, max_low_mm),
                                               plate.corners @ plate.basis[:2, :2].T + plate.origin[:2],
                                               height_source=height_source)
    terms = _terms((physical[:, :2] - center) / 100.0, quadratic)
    residuals = (physical[:, 2] - terms @ coefficients)[4:]
    worst = int(np.argmax(np.abs(residuals)))
    result = SensedPlate(points=plate.points.copy(), origin=plate.origin.copy(),
                         basis=plate.basis.copy(), corners=plate.corners.copy(),
                         thickness=plate.thickness, residual=float(abs(residuals[worst])),
                         tilt=0.0, torch_tilt_deg=plate.torch_tilt_deg,
                         gap_direction=plate.gap_direction,
                         tool0_tip_offset_mm=plate.tool0_tip_offset_mm,
                         physical_shift_robot=plate.physical_shift_robot,
                         _coefficients=coefficients, _fit_center=center,
                         _samples=np.asarray(samples), _tin_xyz=physical,
                         _tin_tri=triangles, _rms=float(np.sqrt(np.mean(residuals**2))),
                         _worst=labels[worst + 4], _height_source=height_source)
    origin = result.origin.copy()
    origin[2] = result.datum(*origin[:2])
    return replace(result, origin=origin, tilt=float(slopes[steepest]))


def fit_sensed(plate, records, *, base=_SENSE_BASE, max_residual_mm=2.0,
               fit="smooth", height_source="corners-and-touches", corner_z=None) -> SensedPlate:


    _require_physical(plate)
    if height_source not in ("corners-and-touches", "touches"):
        raise ValueError("Sensed height source must be touches or corners-and-touches")
    if height_source == "touches":


        flat = plate.points.copy()
        flat[:, 2] = plate.origin[2]
        footprint = Substrate.fit(flat, plate.thickness, band_mm=plate.band_mm)
        plate = replace(footprint, gap_direction=plate.gap_direction,
                        tool0_tip_offset_mm=plate.tool0_tip_offset_mm,
                        physical_shift_robot=plate.physical_shift_robot,
                        torch_tilt_deg=plate.torch_tilt_deg)
    if fit not in ("smooth", "interpolate"):
        raise ValueError("Sensed fit must be smooth or interpolate")
    if type(base) is not int or base != _SENSE_BASE:
        raise ValueError(f"Sensed touches must come from plate sense "
                         f"({pvar_map.label('plate_sense')}). Run the sense job again.")
    if not isinstance(records, list) or not 2 <= len(records) <= _SENSE_SIZE:
        raise ValueError(f"Sensed substrate needs from 2 to {_SENSE_SIZE} PULSE records")
    if (type(max_residual_mm) not in (int, float) or not np.isfinite(max_residual_mm)
            or max_residual_mm < 0):
        raise ValueError("Maximum sensed residual must be finite and nonnegative")
    samples = []
    labels = [f"corner {i}" for i in range(1, 5)]
    for i, record in enumerate(records):
        label = f"P{base + i:03d}"
        if (not isinstance(record, list) or len(record) != 6 or
                any(type(v) not in (float, int) or not np.isfinite(v) or float(v) != int(v) for v in record)):
            raise ValueError(f"{label}: enter six whole PULSE values in S, L, U, R, B, T order")
        try:
            point = cell_lc.tcp_from_pulses(record)
        except ValueError as exc:
            raise ValueError(f"{label}: {exc}") from None
        uv = np.linalg.solve(plate.basis[:2, :2], point[:2] - plate.origin[:2])
        if np.min(plate.edge_distances(uv)) < -1e-8:
            raise ValueError(f"{label}: sensed point lies outside the substrate polygon. Recheck the touch and corner registration.")
        samples.append(point)
        labels.append(label)
    physical = np.vstack((plate.points + plate.physical_shift_robot, samples))
    corner_offsets = ()
    if height_source == "touches":
        center = plate.origin[:2]
        q = (np.asarray(samples)[:, :2] - center) / 100.0
        quadratic = _touch_quadratic(np.asarray(samples)[:, :2])
        terms = _terms(q, quadratic)
        if np.linalg.matrix_rank(terms) < terms.shape[1]:
            raise ValueError("Sensed Z needs at least three non-collinear touches. Use a grid across the substrate; corner heights are not used.")
        coefficients = np.linalg.lstsq(terms, np.asarray(samples)[:, 2], rcond=None)[0]


        physical[:4, 2] = _terms((physical[:4, :2] - center) / 100.0, quadratic) @ coefficients
        plate = replace(plate, points=physical[:4] - plate.physical_shift_robot)
        if corner_z is not None:
            measured = np.asarray(corner_z, float)
            if measured.shape != (4,) or not np.all(np.isfinite(measured)):
                raise ValueError("Corner heights for the touch comparison must be four finite values")
            corner_offsets = tuple(float(value) for value in measured - physical[:4, 2])
    if fit == "interpolate":
        result = _fit_interpolated(plate, physical, samples, labels, max_residual_mm, height_source=height_source)
        return replace(result, _corner_offsets=corner_offsets)
    center = plate.origin[:2].copy()
    scale = 100.0
    observations = physical[4:] if height_source == "touches" else physical
    fit_labels = labels[4:] if height_source == "touches" else labels
    q = (observations[:, :2] - center) / scale
    quadratic = len(observations) >= 10
    if height_source == "touches":
        quadratic = _touch_quadratic(observations[:, :2])
    terms = _terms(q, quadratic)
    coefficients, _, rank, _ = np.linalg.lstsq(terms, observations[:, 2], rcond=None)
    if rank < terms.shape[1]:
        raise ValueError("Sensed points do not span a surface fit. Spread the touches across the substrate.")
    residuals = observations[:, 2] - terms @ coefficients
    worst = int(np.argmax(np.abs(residuals)))
    residual = float(abs(residuals[worst]))
    if residual > max_residual_mm:
        raise ValueError(f"{fit_labels[worst]} differs from the fitted surface by {residual:.2f} mm (limit {max_residual_mm:g} mm). Recheck the touch and substrate surface.")
    origin = plate.origin.copy()
    origin[2] = coefficients[0] - plate.physical_shift_robot[2]
    result = SensedPlate(points=plate.points.copy(), origin=origin, basis=plate.basis.copy(),
                         corners=plate.corners.copy(), thickness=plate.thickness,
                         residual=residual, tilt=0.0, torch_tilt_deg=plate.torch_tilt_deg,
                         gap_direction=plate.gap_direction,
                         tool0_tip_offset_mm=plate.tool0_tip_offset_mm,
                         physical_shift_robot=plate.physical_shift_robot,
                         _coefficients=coefficients, _fit_center=center, _scale=scale,
                         _samples=np.asarray(samples), _rms=float(np.sqrt(np.mean(residuals**2))),
                         _worst=fit_labels[worst], _height_source=height_source,
                         _corner_offsets=corner_offsets)

    slope = np.linalg.norm(result._gradient(result._polygon()), axis=1).max()
    tilt = float(np.degrees(np.arctan(slope)))
    if tilt > MAX_TILT_DEG:
        raise ValueError(f"Sensed surface slope is {tilt:.2f} degrees (limit {MAX_TILT_DEG:g} degrees). "
                         "Recheck the surface measurements. "
                         "Level the plate if the slope is physical.")
    return replace(result, tilt=tilt)
