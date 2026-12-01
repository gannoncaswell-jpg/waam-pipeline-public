from __future__ import annotations

from dataclasses import dataclass, replace
import json
import math

import numpy as np

from . import pvar_map
from .touch import fit_plane


MAX_TILT_DEG = 5.0


DEFAULT_RESIDUAL_BAND_MM = 2.0
RESIDUAL_BAND_LIMITS_MM = (0.1, 10.0)


SURFACE_FLAT_TOL_MM = 0.05


CHORD_TOL_MM = 0.05


EDGE_MARGIN_HEIGHT_MM = 25.4


def in_edge_band(heights):


    return np.asarray(heights, float) <= EDGE_MARGIN_HEIGHT_MM + 1e-9


def band_heights(moves, surface=None):


    nominal = np.array([m.z - m.seat for m in moves], float)
    level = nominal if surface is None else np.array([m.z for m in moves], float) - np.asarray(surface, float)
    welds = sorted({j for i, m in enumerate(moves) if m.deposit for j in ((i - 1, i) if i else (i,))})
    if not welds:
        return np.full(len(moves), np.inf)
    base = nominal[welds].min()
    reference = [j for j in welds if nominal[j] <= base + 1e-9]
    return level - level[reference].min()


def weld_points(toolpath):

    heights = band_heights(toolpath.moves)
    points, out = [], []
    for i, move in enumerate(toolpath.moves):
        if move.deposit:
            for j in ((i - 1,) if i else ()) + (i,):
                points.append(toolpath.moves[j].target)
                out.append(heights[j])
    return np.asarray(points, float).reshape(-1, 3), np.asarray(out, float)


def held_record(meta, outside):


    outside = np.asarray(outside, float)
    held = outside > 1e-8
    meta = {k: v for k, v in meta.items() if k not in ("surface_held_points", "surface_held_max_mm")}
    if held.any():
        meta.update(surface_held_points=int(held.sum()), surface_held_max_mm=float(outside[held].max()))
    return meta


def check_band(value, what="surface_residual_band_mm"):

    low, high = RESIDUAL_BAND_LIMITS_MM
    if type(value) not in (int, float) or not np.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{what}={value!r} must be a number of millimetres from {low:g} to {high:g}")
    return float(value)


def _calibrated_band():
    from . import cell_lc

    return cell_lc.SURFACE_RESIDUAL_BAND_MM


def _inverse_bilinear(quad, uv):


    c0, c1, c2, c3 = np.asarray(quad, float)
    e, f, g = c1 - c0, c3 - c0, c0 - c1 + c2 - c3
    p = np.asarray(uv, float).reshape(-1, 2)
    s = np.full(len(p), 0.5)
    t = np.full(len(p), 0.5)
    for _ in range(40):
        r = c0 + s[:, None] * e + t[:, None] * f + (s * t)[:, None] * g - p
        js = e + t[:, None] * g
        jt = f + s[:, None] * g
        det = js[:, 0] * jt[:, 1] - js[:, 1] * jt[:, 0]
        det = np.where(np.abs(det) < 1e-12, 1e-12, det)
        ds = (r[:, 0] * jt[:, 1] - r[:, 1] * jt[:, 0]) / det
        dt = (js[:, 0] * r[:, 1] - js[:, 1] * r[:, 0]) / det
        s, t = np.clip(s - ds, -1.0, 2.0), np.clip(t - dt, -1.0, 2.0)
        if np.max(np.abs(ds), initial=0) < 1e-13 and np.max(np.abs(dt), initial=0) < 1e-13:
            break
    return np.clip(s, 0.0, 1.0), np.clip(t, 0.0, 1.0)


V1_MAX_TORCH_TILT_DEG = 3.0


@dataclass(frozen=True)
class Substrate:
    points: np.ndarray
    origin: np.ndarray
    basis: np.ndarray
    corners: np.ndarray
    thickness: float
    residual: float
    tilt: float
    name: str = "bead_test_coupon"
    torch_tilt_deg: tuple[float, ...] = ()
    gap_direction: str | None = None
    tool0_tip_offset_mm: float | None = None
    physical_shift_robot: tuple[float, float, float] = (0.0, 0.0, 0.0)


    warp: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    band_mm: float = DEFAULT_RESIDUAL_BAND_MM

    @classmethod
    def fit(cls, points, thickness, *, band_mm=None):
        band_mm = check_band(_calibrated_band() if band_mm is None else band_mm, "band_mm")
        p = np.asarray(points, dtype=float)
        if p.shape != (4, 3) or not np.isfinite(p).all() or np.abs(p).max() > 10000:
            raise ValueError("Substrate: enter four finite corner points in robot-base millimetres")
        if not np.isfinite(thickness) or not 0 < thickness <= 100:
            raise ValueError("Plate thickness (model only): enter more than 0 and at most 100 mm. It draws the plate below the measured top; it does not set the torch height.")
        fit = fit_plane(p)
        if fit.residual_mm > band_mm + 1e-9:
            raise ValueError(_band_refusal(fit.residual_mm, band_mm))
        if fit.tilt_deg > MAX_TILT_DEG:
            raise ValueError("Substrate tilt exceeds 5 degrees. Level the plate for the vertical-torch bead test.")
        u = p[1] - p[0]
        u -= np.dot(u, fit.normal) * fit.normal
        if np.linalg.norm(u) < 1:
            raise ValueError("Corners 1 and 2 must be distinct adjacent corners")
        u /= np.linalg.norm(u)
        basis = np.column_stack((u, np.cross(fit.normal, u), fit.normal))
        uv = ((p - fit.point) @ basis)[:, :2]
        edges = np.roll(uv, -1, axis=0) - uv
        turns = edges[:, 0] * np.roll(edges[:, 1], -1) - edges[:, 1] * np.roll(edges[:, 0], -1)
        if np.min(np.linalg.norm(edges, axis=1)) < 1 or not (np.all(turns > 1) or np.all(turns < -1)):
            raise ValueError("Enter corners 1, 2, 3, 4 around the perimeter, without crossing or repeating a corner")
        heights = (p - fit.point) @ fit.normal
        if np.all(turns < 0):
            uv = uv[::-1].copy()
            heights = heights[::-1]
        warp = (tuple(float(h) for h in heights) if fit.residual_mm > SURFACE_FLAT_TOL_MM
                else (0.0, 0.0, 0.0, 0.0))
        return cls(p.copy(), fit.point.copy(), basis, uv, float(thickness), fit.residual_mm, fit.tilt_deg,
                   warp=warp, band_mm=band_mm)

    @property
    def warped(self):

        return any(self.warp)

    def warp_at(self, u, v):


        u, v = np.broadcast_arrays(np.asarray(u, float), np.asarray(v, float))
        if not self.warped:
            return np.zeros(u.shape)
        s, t = _inverse_bilinear(self.corners, np.column_stack((u.ravel(), v.ravel())))
        w0, w1, w2, w3 = self.warp
        w = (1 - s) * (1 - t) * w0 + s * (1 - t) * w1 + s * t * w2 + (1 - s) * t * w3
        return w.reshape(u.shape)

    def surface_point(self, u, v):

        u, v = np.broadcast_arrays(np.asarray(u, float), np.asarray(v, float))
        local = np.stack((u, v, self.warp_at(u, v)), axis=-1)
        return local @ self.basis.T + self.origin

    def surface_z(self, u, v):


        return self.surface_point(u, v)[..., 2]

    def surface_lift(self, u, v):


        u, v = np.broadcast_arrays(np.asarray(u, float), np.asarray(v, float))
        if not self.warped:
            return np.zeros(u.shape)
        uv = np.column_stack((u.ravel(), v.ravel()))
        n_z, slide = self.basis[2, 2], self.basis[2, :2]
        lift = self.warp_at(uv[:, 0], uv[:, 1]) / n_z
        for _ in range(12):
            moved = uv + lift[:, None] * slide
            previous, lift = lift, self.warp_at(moved[:, 0], moved[:, 1]) / n_z
            if np.max(np.abs(lift - previous), initial=0.0) < 1e-13:
                break
        return lift.reshape(u.shape)

    def surface_model(self):

        return {"basis": self.basis.tolist(), "corners": self.corners.tolist(),
                "warp": [float(w) for w in self.warp]}

    @classmethod
    def from_surface_model(cls, model):


        basis = np.asarray(model["basis"], float)
        corners = np.asarray(model["corners"], float)
        warp = tuple(float(w) for w in model["warp"])
        if basis.shape != (3, 3) or corners.shape != (4, 2) or len(warp) != 4 \
                or not (np.isfinite(basis).all() and np.isfinite(corners).all() and np.isfinite(warp).all()):
            raise ValueError("Auto cycle: the measured-surface record is invalid; Slice & check again")
        return cls(np.zeros((4, 3)), np.zeros(3), basis, corners, 1.0, 0.0, 0.0, warp=warp)

    def surface_record(self):

        return {
            "model": "bilinear" if self.warped else "plane",
            "tilt_deg": float(self.tilt),
            "max_residual_mm": float(self.residual),
            "band_mm": float(self.band_mm),
            "chord_tol_mm": CHORD_TOL_MM,
            "corner_residuals_mm": [float(w) for w in self.warp],
        }

    def shifted(self, offset):
        return replace(self, origin=self.origin - np.asarray(offset, float))

    def edge_distances(self, xy):
        xy = np.asarray(xy, float).reshape(-1, 2)
        edge = np.roll(self.corners, -1, axis=0) - self.corners
        delta = xy[:, None, :] - self.corners
        return (edge[:, 0] * delta[:, :, 1] - edge[:, 1] * delta[:, :, 0]) / np.linalg.norm(edge, axis=1)

    def datum(self, x, y):

        x, y = np.broadcast_arrays(np.asarray(x, float), np.asarray(y, float))
        normal = self.basis[:, 2]
        return self.origin[2] - ((x - self.origin[0]) * normal[0]
                                 + (y - self.origin[1]) * normal[1]) / normal[2]

    def distance(self, points, *, contact=False):


        origin = self.origin if contact else self.origin + self.physical_shift_robot
        q = (np.asarray(points, float).reshape(-1, 3) - origin) @ self.basis
        if self.warped:
            q[:, 2] -= self.warp_at(q[:, 0], q[:, 1])
        sides = self.edge_distances(q[:, :2])
        inside = np.all(sides >= -1e-8, axis=1)
        a, b = self.corners, np.roll(self.corners, -1, axis=0)
        ab = b - a
        t = np.clip(((q[:, None, :2] - a) * ab).sum(2) / (ab * ab).sum(1), 0, 1)
        horizontal = np.linalg.norm(q[:, None, :2] - a - t[:, :, None] * ab, axis=2).min(1)
        horizontal[inside] = -sides[inside].min(1)
        vertical = np.maximum(q[:, 2], -self.thickness - q[:, 2])
        d = np.hypot(np.maximum(horizontal, 0), np.maximum(vertical, 0)) + np.minimum(np.maximum(horizontal, vertical), 0)
        if contact:
            d[inside] = q[inside, 2]
        d[np.abs(d) < 1e-6] = 0
        return d

    def mesh(self):
        if self.warped:
            return self._warped_mesh()
        local = np.array([[x, y, z] for z in (0, -self.thickness) for x, y in self.corners])
        vertices = local @ self.basis.T + self.origin + self.physical_shift_robot
        faces = [(0, 1, 2), (0, 2, 3), (4, 6, 5), (4, 7, 6)]
        for i in range(4):
            j = (i + 1) % 4
            faces.extend(((i, i + 4, j + 4), (i, j + 4, j)))
        return vertices[np.array(faces)]

    def _warped_mesh(self):

        c0, c1, c2, c3 = self.corners
        axis = np.linspace(0, 1, 9)
        s, t = (a.reshape(-1, 1) for a in np.meshgrid(axis, axis))
        uv = (1 - s) * (1 - t) * c0 + s * (1 - t) * c1 + s * t * c2 + (1 - s) * t * c3
        top = self.surface_point(uv[:, 0], uv[:, 1]) + self.physical_shift_robot
        vertices = np.vstack((top, top - self.thickness * self.basis[:, 2]))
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

    def _edge_required(self, bead_width, edge_margin):

        return bead_width / (2 * self.basis[2, 2]) + edge_margin

    def _inner_distance(self, uv):

        return np.min(self.edge_distances(uv), axis=1)

    def fit_report(self, toolpath, *, ox=0, oy=0, bead_width=8.6, edge_margin=5, bottom=None, gap=0):


        points, heights = weld_points(toolpath)
        pivot = (points[:, :2].min(0) + points[:, :2].max(0)) / 2
        band = in_edge_band(heights)
        if not band.any():
            raise RuntimeError("fit_report: no weld point in the edge band, but the lowest weld is at height 0")
        uv = (points[:, :2] - pivot + [ox, oy])[band]
        required = float(self._edge_required(bead_width, edge_margin))
        inner = float(self._inner_distance(uv).min())
        part = np.ptp(uv, axis=0)
        usable = np.ptp(self.corners, axis=0) - 2 * required
        report = {"spare_mm": inner - required, "inner_mm": inner, "required_mm": required,
                  "part_mm": [float(v) for v in part], "usable_mm": [float(v) for v in usable],
                  "plate_mm": [float(v) for v in np.ptp(self.corners, axis=0)],
                  "edge_margin_mm": float(edge_margin), "bead_width_mm": float(bead_width),

                  "too_big": bool(np.any(part > usable + 1e-6)),
                  "fits_turned": bool(np.all(part[::-1] <= usable + 1e-6))}
        if not band.all():
            report.update(edge_band_mm=EDGE_MARGIN_HEIGHT_MM, welds_above_band=int((~band).sum()))
        return report

    @staticmethod
    def require_fit(report):


        if report["inner_mm"] >= report["required_mm"] - 1e-6:
            return
        margin = report["edge_margin_mm"]
        if report["too_big"]:


            edge = 2 * (report["required_mm"] - margin)
            size = [value + edge for value in report["part_mm"]]
            inner = [max(value + edge, 0.0) for value in report["usable_mm"]]
            digits = [1 if part > room and round(part) <= round(room) else 0 for part, room in zip(size, inner)]
            size, inner = ([f"{value:.{d}f}" for value, d in zip(values, digits)] for values in (size, inner))
            turn = " It would fit turned 90 degrees: rotate it in Place." if report["fits_turned"] else ""
            raise ValueError(
                f"The part is too big for this plate: it measures {size[0]} x {size[1]} mm to its bead "
                f"edges, and the plate has {inner[0]} x {inner[1]} mm inside its {margin:g} mm edge "
                f"margin. Make the part smaller in Part, or use a larger plate.{turn}")
        over = max(math.ceil(-report["spare_mm"] * 10 - 1e-6), 1) / 10
        raise ValueError(f"The weld lines cross into the space left at the plate edges by {over:.1f} mm. "
                         "Move or rotate it in Place.")

    def _edge_band_needed(self, toolpath, ox, oy, required):


        points, heights = weld_points(toolpath)
        above = ~in_edge_band(heights)
        if not above.any():
            return False
        pivot = (points[:, :2].min(0) + points[:, :2].max(0)) / 2
        uv = (points[:, :2] - pivot + [ox, oy])[above]
        return bool(np.any(self._inner_distance(uv) < required - 1e-6))

    def _carry_edge_band(self, placed, record):


        if record is None:
            return placed
        layers = 1 + max(move.layer for move in placed.moves)
        return replace(placed, meta={**placed.meta, "edge_band": {**record, "layers": int(layers)}})

    def place(self, toolpath, *, ox=0, oy=0, bottom=0, gap=0, bead_width=8.6, edge_margin=5):


        from .overhang import carry_edge, carry_surface, follows_growth, transform_frame

        points = np.asarray(toolpath.deposit_points())
        pivot = (points[:, :2].min(0) + points[:, :2].max(0)) / 2
        fit = self.fit_report(toolpath, ox=ox, oy=oy, bead_width=bead_width, edge_margin=edge_margin,
                              bottom=bottom, gap=gap)
        self.require_fit(fit)


        band = None
        if not follows_growth(toolpath) and self._edge_band_needed(toolpath, ox, oy, fit["required_mm"]):
            band = {"plate_edge": {"basis": self.basis.tolist(), "corners": self.corners.tolist(),
                                   "required_mm": float(fit["required_mm"])}}
            if self.warped:
                band["surface"] = self.surface_model()

        toolpath = carry_edge(toolpath, self, fit["required_mm"])
        source = toolpath.moves

        rows = np.array([[m.x - pivot[0] + ox, m.y - pivot[1] + oy, m.z - bottom + gap, m.seat]
                         for m in source], float).reshape(-1, 4)
        if not self.warped:
            moves = []
            for move, (u, v, height, seat) in zip(source, rows):
                local = np.array([u, v])
                p = self.basis[:, :2] @ local + [0, 0, height]
                moves.append(replace(move, x=float(p[0]), y=float(p[1]), z=float(p[2]),
                                     seat=seat + float(self.basis[2, :2] @ local)))
            placed = replace(toolpath, moves=moves)
            return self._carry_edge_band(transform_frame(self._held(placed), self.basis), band)
        pieces = self._split_chords(source, rows)
        flat = np.vstack([chunk for chunk in pieces])
        lifts = self.surface_lift(flat[:, 0], flat[:, 1])
        rise = self._deepest_dip(source, pieces)
        lifts = lifts + rise
        world = flat[:, :2] @ self.basis[:2, :2].T
        plane = flat[:, :2] @ self.basis[2, :2]
        moves, k = [], 0
        for move, chunk in zip(source, pieces):
            for _ in range(len(chunk)):
                lift = float(lifts[k])
                moves.append(replace(move, x=float(world[k, 0]), y=float(world[k, 1]),
                                     z=float(plane[k] + flat[k, 2] + lift),
                                     seat=float(flat[k, 3] + plane[k] + lift)))
                k += 1
        placed = self._held(replace(toolpath, moves=moves,
                                    meta={**toolpath.meta, "surface_split_moves": len(moves) - len(source),
                                          "surface_chord_lift_mm": rise}))


        return self._carry_edge_band(carry_surface(transform_frame(placed, self.basis), self), band)

    def _held(self, placed):


        points = np.asarray(placed.deposit_points(), float).reshape(-1, 3)
        if not len(points):
            return placed
        uv = np.linalg.solve(self.basis[:2, :2], points[:, :2].T).T
        return replace(placed, meta=held_record(placed.meta, -self._inner_distance(uv)))

    def _deepest_dip(self, moves, pieces):


        starts, ends = [], []
        previous = None
        for move, chunk in zip(moves, pieces):
            if move.deposit and previous is not None:
                points = np.vstack((previous[None, :2], chunk[:, :2]))
                keep = np.any(points[1:] != points[:-1], axis=1)
                starts.append(points[:-1][keep])
                ends.append(points[1:][keep])
            previous = chunk[-1]
        if not starts or not sum(len(a) for a in starts):
            return 0.0
        a, b = np.vstack(starts), np.vstack(ends)
        both = self.surface_lift(*np.vstack((a, b)).T)
        la, lb = both[:len(a)], both[len(a):]

        def dip(t):
            point = a + t[:, None] * (b - a)
            return self.surface_lift(point[:, 0], point[:, 1]) - ((1 - t) * la + t * lb)

        ratio = (np.sqrt(5) - 1) / 2
        lo, hi = np.zeros(len(a)), np.ones(len(a))
        x1, x2 = hi - ratio * (hi - lo), lo + ratio * (hi - lo)
        f1, f2 = dip(x1), dip(x2)
        for _ in range(40):
            left = f1 > f2
            hi, lo = np.where(left, x2, hi), np.where(left, lo, x1)
            new = np.where(left, hi - ratio * (hi - lo), lo + ratio * (hi - lo))
            f_new = dip(new)
            x2, f2, x1, f1 = (np.where(left, x1, new), np.where(left, f1, f_new),
                              np.where(left, new, x2), np.where(left, f_new, f2))
        deepest = float(np.max(np.maximum(f1, f2)))
        return deepest if deepest > 1e-9 else 0.0

    def _split_chords(self, moves, rows):


        pieces = [rows[i:i + 1] for i in range(len(rows))]
        welds = [i for i, m in enumerate(moves) if i and m.deposit and not np.array_equal(rows[i - 1, :2], rows[i, :2])]
        if not welds:
            return pieces
        a, b = rows[[i - 1 for i in welds]], rows[welds]

        def lift(uv):
            return self.surface_lift(uv[:, 0], uv[:, 1])

        ends = lift(np.vstack((a[:, :2], b[:, :2])))
        sag = lift((a[:, :2] + b[:, :2]) / 2) - (ends[:len(a)] + ends[len(a):]) / 2
        counts = np.maximum(1, np.ceil(np.sqrt(np.abs(sag) / CHORD_TOL_MM))).astype(int)
        pending = np.arange(len(welds))
        while len(pending):
            if counts[pending].max() > 1024:
                line = moves[welds[int(pending[np.argmax(counts[pending])])]].line_no
                raise ValueError(f"G-code line {line}: seating the surface chord needs more than 1024 pieces")
            owner = np.repeat(pending, counts[pending])
            step = np.concatenate([np.arange(counts[j]) for j in pending])
            n = counts[owner].astype(float)
            span = (b[owner, :2] - a[owner, :2])
            t0, t1 = step / n, (step + 1) / n
            p0 = a[owner, :2] + t0[:, None] * span
            p1 = a[owner, :2] + t1[:, None] * span
            values = lift(np.vstack((p0, p1, (p0 + p1) / 2)))
            m = len(owner)
            dips = np.abs(values[2 * m:] - (values[:m] + values[m:2 * m]) / 2)
            worst = np.zeros(len(welds))
            np.maximum.at(worst, owner, dips)
            failed = pending[worst[pending] > CHORD_TOL_MM / 2]
            counts[failed] *= 2
            pending = failed
        for j, i in enumerate(welds):
            crossings = self.outline_crossings(a[j, :2], b[j, :2])
            if counts[j] > 1 or len(crossings):
                t = np.arange(1, counts[j] + 1) / counts[j]
                if len(crossings):


                    t = np.unique(np.r_[t, crossings])
                    if len(t) > 1024:
                        raise ValueError(f"G-code line {moves[i].line_no}: seating the surface chord needs "
                                         "more than 1024 pieces")
                chunk = a[j] + t[:, None] * (b[j] - a[j])
                chunk[-1] = b[j]
                pieces[i] = chunk
        return pieces

    def outline_crossings(self, a, b):

        out = []
        direction = np.asarray(b, float) - a
        for c, d in zip(self.corners, np.roll(self.corners, -1, axis=0)):
            matrix = np.column_stack((direction, c - d))
            if abs(np.linalg.det(matrix)) < 1e-12:
                continue
            t, w = np.linalg.solve(matrix, c - a)
            if 1e-9 < t < 1 - 1e-9 and -1e-12 <= w <= 1 + 1e-12:
                out.append(float(t))
        return np.asarray(sorted(out))

    def setup_metadata(self, platter_z, platter_center_xy):


        reference_z = float(platter_z)
        reference_xy = np.asarray(platter_center_xy, float)
        if (not np.isfinite(reference_z) or reference_xy.shape != (2,)
                or not np.isfinite(reference_xy).all()):
            raise ValueError("Surface setup needs a finite platter command height and XY center")
        command_corners = (np.column_stack((self.corners, np.zeros(len(self.corners))))
                           @ self.basis.T + self.origin)
        physical_shift = np.asarray(self.physical_shift_robot, float)
        relative_xy = command_corners[:, :2] + physical_shift[:2] - reference_xy
        heights = command_corners[:, 2] - reference_z
        return {
            "reference": "registered_platter_at_s1_home",
            "reference_command_z_robot_mm": reference_z,
            "reference_center_xy_robot_mm": reference_xy.tolist(),
            "center_xy_from_platter_center_mm":
                (self.origin[:2] + physical_shift[:2] - reference_xy).tolist(),
            "center_height_above_platter_mm": float(self.origin[2] - reference_z),
            "height_range_above_platter_mm": [float(heights.min()), float(heights.max())],
            "height_variation_mm": float(np.ptp(heights)),
            "bounds_xy_from_platter_center_mm": {
                "min": relative_xy.min(axis=0).tolist(),
                "max": relative_xy.max(axis=0).tolist(),
            },
        }

    def metadata(self):
        data = {
            "points_robot_mm": self.points.tolist(), "origin_robot_mm": self.origin.tolist(),
            "basis": self.basis.T.tolist(), "corners_uv_mm": self.corners.tolist(),
            "thickness_mm": self.thickness, "max_residual_mm": self.residual,
            "tilt_deg": self.tilt,
            "size_mm": np.ptp(self.corners, axis=0).tolist(),
            "surface_fit": self.surface_record(),
        }
        if self.gap_direction is not None:
            data.update(torch_tilt_deg=list(self.torch_tilt_deg),
                        gap_direction=self.gap_direction,
                        tool0_tip_offset_mm=self.tool0_tip_offset_mm,
                        physical_shift_robot_mm=list(self.physical_shift_robot),
                        command_origin_robot_mm=self.origin.tolist(),
                        physical_origin_robot_mm=(self.origin + self.physical_shift_robot).tolist(),
                        command_points_robot_mm=self.points.tolist(),
                        points_robot_mm=(self.points + self.physical_shift_robot).tolist())
        return data


def _band_refusal(residual, band):
    return (f"Corners differ from flat by {residual:.2f} mm (band {band:.2f} mm): "
            "shim the plate, flip it, or re-measure.")


def _normal_gap_projection(contact_tips, gaps):


    tips = np.asarray(contact_tips, float)
    gaps = np.asarray(gaps, float)
    centered = tips - tips.mean(axis=0)
    measured = gaps - gaps.mean()
    slopes = np.zeros(2)
    for _ in range(80):
        direction = np.r_[slopes, 1.0]
        length = np.linalg.norm(direction)
        normal = direction / length
        residual = centered @ normal - measured
        derivative = (np.eye(3) - np.outer(normal, normal))[:, :2] / length
        jacobian = centered @ derivative
        step, _, rank, _ = np.linalg.lstsq(jacobian, -residual, rcond=None)
        if rank < 2:
            raise ValueError("The contact-tip readings do not span a substrate plane")
        if np.linalg.norm(step) < 1e-9:
            return tips - gaps[:, None] * normal
        objective = float(residual @ residual)
        scale = 1.0
        for _ in range(32):
            trial = slopes + scale * step
            trial_normal = np.r_[trial, 1.0]
            trial_normal /= np.linalg.norm(trial_normal)
            trial_residual = centered @ trial_normal - measured
            if float(trial_residual @ trial_residual) < objective:
                slopes = trial
                break
            scale *= 0.5
        else:

            if np.linalg.norm(jacobian.T @ residual) <= 1e-8:
                return tips - gaps[:, None] * normal
            raise ValueError("The perpendicular contact-tip measurements did not converge to a plane; recheck the readings")
    raise ValueError("The perpendicular contact-tip measurements did not converge to a plane; recheck the readings")


def from_request(raw, thickness):

    from . import cell_lc
    from .robots import ar1440

    if not isinstance(raw, str) or len(raw.encode("utf-8")) > 4096:
        raise ValueError("Substrate registration must be a JSON record of at most 4 KB")
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise ValueError("Substrate registration is not valid JSON") from None
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] not in (1, 2, 3)
            or data.get("frame") != "lc50s_tool0_pulse"):
        raise ValueError("Substrate registration requires LC50S TOOL 0 PULSE records; pendant XYZ and user frames are not interchangeable")
    records = data.get("corners")
    if not isinstance(records, list) or len(records) != 4:
        raise ValueError("Substrate registration needs exactly four corner records")
    version = data["version"]
    readings = data.get("sensed") if version == 3 else None
    if version == 3 and not isinstance(readings, dict):
        raise ValueError("Sensed substrate registration needs a base position and touch PULSE records")
    height_source = readings.get("height_source", "corners-and-touches") if readings is not None else "corners-and-touches"
    if height_source not in ("corners-and-touches", "touches"):
        raise ValueError("Sensed height source must be touches or corners-and-touches")
    direction = data.get("gap_direction")
    offset = data.get("tool0_tip_offset_mm")
    if version in (2, 3):
        if direction not in ("normal", "vertical", "torch"):
            raise ValueError("Choose whether the measured contact-tip gap is perpendicular to the substrate, vertical, or along the torch")
        if (type(offset) not in (int, float) or not np.isfinite(offset)
                or not -100 <= offset <= 100):
            raise ValueError("Enter the verified contact-tip-to-TOOL-0 axial offset from -100 to 100 mm; weld CTWD is not that calibration")
    points = []
    axes, gaps, tilts = [], [], []
    from .clearance import TorchStackup
    target = data.get("weld_ctwd_mm")
    expected = TorchStackup.from_profile().ctwd_mm
    if type(target) not in (float, int) or not np.isfinite(target) or abs(target - expected) > 1e-6:
        raise ValueError(f"Weld contact-tip distance must match the LC profile ({expected:g} mm). Reopen the registration form.")
    for i, corner in enumerate(records, 1):
        if not isinstance(corner, dict):
            raise ValueError(f"Corner {i}: enter a pulse record and measured contact-tip distance")
        record = corner.get("pulses")
        if (not isinstance(record, list) or len(record) != 6 or
                any(type(v) not in (float, int) or not np.isfinite(v) or float(v) != int(v) for v in record)):
            raise ValueError(f"Corner {i}: enter six whole PULSE values in S, L, U, R, B, T order")
        q = np.asarray(record, float) / ar1440.PULSES_PER_DEG
        try:
            pose = ar1440.fk(q)["flange"]
        except ValueError as exc:
            raise ValueError(f"Corner {i}: {exc}") from None
        wire_axis = cell_lc._rot((0, 1, 0), -cell_lc.FLANGE_PITCH_DEG) @ [0, 0, -1]
        wire_down = pose[:3, :3] @ wire_axis
        tilt = float(np.degrees(np.arccos(np.clip(-wire_down[2], -1.0, 1.0))))
        if version == 1 and tilt > V1_MAX_TORCH_TILT_DEG:
            raise ValueError(
                f"Corner {i}: TOOL 0 is {tilt:.1f} deg off vertical (v1 limit "
                f"{V1_MAX_TORCH_TILT_DEG:g} deg). Record the contact-tip offset "
                f"and register as version 2 to use a more tilted pose.")
        gap = corner.get("tip_distance_mm")
        if type(gap) not in (float, int) or not np.isfinite(gap) or not 0 <= gap <= 100:
            raise ValueError(f"Corner {i}: enter the measured contact-tip distance from 0 to 100 mm")
        point = cell_lc.tcp_from_pulses(record)
        if version == 1:
            point[2] += target - gap
        points.append(point)
        axes.append(wire_down)
        gaps.append(gap)
        tilts.append(tilt)
    if version == 1:
        return Substrate.fit(points, thickness)


    axes = np.asarray(axes)
    gaps = np.asarray(gaps)
    tips = np.asarray(points) - float(offset) * axes
    if direction == "normal":
        surface_points = _normal_gap_projection(tips, gaps)
    elif direction == "vertical":
        surface_points = tips - gaps[:, None] * [0, 0, 1]
    else:
        surface_points = tips + gaps[:, None] * axes

    datum_shift = np.array([0.0, 0.0, target - float(offset)])
    corner_z = surface_points[:, 2].copy()
    if height_source == "touches":


        surface_points[:, 2] = np.mean(surface_points[:, 2])
    plate = Substrate.fit(surface_points + datum_shift, thickness)
    normal = plate.basis[:, 2]
    away = np.flatnonzero(axes @ normal >= -1e-8)
    if len(away):
        raise ValueError(f"Corner {int(away[0]) + 1}: the torch points away from the substrate surface")
    if direction == "normal" and height_source != "touches":
        actual_gaps = (tips - (plate.origin - datum_shift)) @ normal
        worst = float(np.max(np.abs(actual_gaps - gaps)))
        if worst > plate.band_mm:
            raise ValueError(_band_refusal(worst, plate.band_mm))
    plate = replace(plate, torch_tilt_deg=tuple(tilts), gap_direction=direction,
                    tool0_tip_offset_mm=float(offset),
                    physical_shift_robot=tuple(-datum_shift))
    if version == 3:
        from . import sensed

        readings = data.get("sensed")
        if not isinstance(readings, dict):
            raise ValueError("Sensed substrate registration needs a base position and touch PULSE records")
        base = readings.get("base")
        if type(base) is not int or base != pvar_map.base("plate_sense"):
            raise ValueError(f"Sensed touches must come from plate sense "
                             f"({pvar_map.label('plate_sense')}). Run the sense job again.")
        fit = readings.get("fit", "smooth")
        if fit not in ("smooth", "interpolate"):
            raise ValueError("Sensed fit must be smooth or interpolate")
        return sensed.fit_sensed(plate, readings.get("points"), base=base, fit=fit, height_source=height_source,
                                 corner_z=corner_z if height_source == "touches" else None)
    return plate
