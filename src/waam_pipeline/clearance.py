from __future__ import annotations

import atexit
from collections import OrderedDict
from concurrent import futures
import json
from dataclasses import dataclass, field, fields, replace
import hashlib
import inspect
import logging
import math
import multiprocessing
import os
from pathlib import Path
import pickle
import signal
import struct
import sys
import threading
import time
import types

import numpy as np

from .substrate import Substrate
from .toolpath import Move, Toolpath


_LOG = logging.getLogger(__name__)
_CLEARANCE_IMPORTED_AT = time.time()
_PACKAGE_DIR = Path(__file__).resolve().parent


_CLEARANCE_EPS_MM = 1e-6


DEFAULT_MARGIN_MM = 5.0

YASKAWA_45_TCP = np.array([-110.247, 0.324, 351.972])
YASKAWA_45_CAPSULES: tuple[tuple[tuple[float, float, float], tuple[float, float, float], float], ...] = (
    ((0.0, 0.0, 0.0), (0.0, 0.0, 154.0), 50.0),
    ((0.0, 0.0, 154.0), (0.0, 0.0, 261.0), 20.0),
    ((0.0, 0.0, 261.0), (-90.0, 0.0, 351.0), 20.0),
)


@dataclass(frozen=True)
class TorchStackup:


    ctwd_mm: float
    contact_tip_protrusion_mm: float | None = None
    nozzle_diameter_mm: float | None = None
    nozzle_length_mm: float | None = None

    def __post_init__(self) -> None:
        for name in ("ctwd_mm", "contact_tip_protrusion_mm",
                     "nozzle_diameter_mm", "nozzle_length_mm"):
            value = getattr(self, name)
            if value is None and name != "ctwd_mm":
                continue
            if value is None or not np.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and nonnegative")
            if name in ("nozzle_diameter_mm", "nozzle_length_mm") and value == 0:
                raise ValueError(f"{name} must be positive when known")

    @classmethod
    def from_profile(cls, path: str | Path | None = None) -> "TorchStackup":


        if path is None:
            path = Path(__file__).resolve().parents[2] / "examples" / "cell_lc50s.json"
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        dimensions = data.get("torch_stackup", {})
        return cls(ctwd_mm=data["ctwd_mm"], **{
            name: dimensions.get(name) for name in (
                "contact_tip_protrusion_mm", "nozzle_diameter_mm", "nozzle_length_mm")
        })


    @property
    def contact_tip_end_z_mm(self) -> float:
        return self.ctwd_mm

    @property
    def nozzle_face_z_mm(self) -> float | None:
        if self.contact_tip_protrusion_mm is None:
            return None
        return self.contact_tip_end_z_mm + self.contact_tip_protrusion_mm

    @property
    def nozzle_body_end_z_mm(self) -> float | None:
        face = self.nozzle_face_z_mm
        if face is None or self.nozzle_length_mm is None:
            return None
        return face + self.nozzle_length_mm

    def bead_clearance(self, rho, dz, env, bead_r, bead_bottom, bead_top):


        face, end = self.nozzle_face_z_mm, self.nozzle_body_end_z_mm
        sections = [(self.contact_tip_end_z_mm, np.inf, None)]
        if face is not None and end is not None and self.nozzle_diameter_mm is not None:
            sections = [
                (self.contact_tip_end_z_mm, face, None),
                (face, end, self.nozzle_diameter_mm / 2),
                (end, np.inf, None),
            ]
        best = np.full(rho.shape, np.inf)
        for lower, upper, radius in sections:
            if lower == upper:
                continue
            if radius is None:
                d = np.full(rho.shape, np.inf)
                for axial, tube_r, lat in env:
                    ring = np.hypot(rho - lat, dz - axial) - tube_r - bead_r
                    ring = np.maximum(ring, axial - tube_r - bead_top)
                    np.minimum(d, ring, out=d)
            else:
                d = rho - radius - bead_r
            d = np.maximum(d, lower - bead_top)
            d = np.maximum(d, bead_bottom - upper)
            np.minimum(best, d, out=best)
        return best


@dataclass(frozen=True)
class TorchModel:


    standoff_mm: float = 6.0
    nozzle_diameter_mm: float = 16.0
    nozzle_length_mm: float = 25.0
    body_diameter_mm: float = 35.0
    body_length_mm: float = 80.0
    sphere_step_mm: float = 4.0
    samples: tuple[tuple[float, float], ...] | None = None


    rings: tuple[tuple[float, float, float], ...] | None = None


    stackup: TorchStackup | None = None

    @classmethod
    def yaskawa_accufast_45(
        cls, sphere_step_mm: float = 6.0, *, stackup: TorchStackup | None = None,
    ) -> "TorchModel":


        u = np.array([1.0, 0.0, -1.0]) / np.sqrt(2.0)
        rings: list[tuple[float, float, float]] = []
        for p0, p1, r in YASKAWA_45_CAPSULES:
            a, b = np.asarray(p0) - YASKAWA_45_TCP, np.asarray(p1) - YASKAWA_45_TCP
            length = float(np.linalg.norm(b - a))
            n = max(2, int(length / sphere_step_mm) + 1)
            for t in np.linspace(0.0, 1.0, n):
                p = a + t * (b - a)
                axial = float(p @ u)
                lateral = float(np.linalg.norm(p - axial * u))
                if axial > 0:
                    rings.append((axial, r, lateral))
        rings.sort()


        pts = tuple((axial, r + lateral) for axial, r, lateral in rings)
        return cls(sphere_step_mm=sphere_step_mm, samples=pts, rings=tuple(rings),
                   stackup=stackup if stackup is not None else TorchStackup.from_profile())

    def envelope(self) -> np.ndarray:


        if self.rings is not None:
            return np.array(self.rings, float)
        s = self.spheres()
        return np.column_stack([s[:, 0], s[:, 1], np.zeros(len(s))])

    def spheres(self) -> np.ndarray:


        if self.samples is not None:
            return np.array(self.samples, float)
        out: list[tuple[float, float]] = []
        r0, r1 = self.nozzle_diameter_mm / 2, self.body_diameter_mm / 2
        z = self.standoff_mm
        top_nozzle = z + self.nozzle_length_mm
        while z < top_nozzle:
            t = (z - self.standoff_mm) / self.nozzle_length_mm
            out.append((z, r0 + t * (r1 - r0)))
            z += self.sphere_step_mm
        top_body = top_nozzle + self.body_length_mm
        while z <= top_body:
            out.append((z, r1))
            z += self.sphere_step_mm
        return np.array(out)


@dataclass(frozen=True)
class Violation:
    move_index: int
    gcode_line: int
    point: tuple[float, float, float]
    obstacle: str
    clearance_mm: float
    bead_move_index: int | None = field(default=None, kw_only=True, compare=False, repr=False)

    def __post_init__(self) -> None:

        if abs(self.clearance_mm) < _CLEARANCE_EPS_MM:
            object.__setattr__(self, "clearance_mm", 0.0)


@dataclass(frozen=True)
class SweepViolation(Violation):


    fraction: float


@dataclass(frozen=True)
class WireContactLeg:


    move_index: int
    bead_move_index: int
    layer: int
    expected: tuple[float, float, float]
    inward: tuple[float, float]
    exposed_wire_mm: float


@dataclass(frozen=True)
class PlannedWireContacts:


    first_move: int
    last_move: int
    legs: tuple[WireContactLeg, ...]

    def validate(self, toolpath, bead_width_mm, bead_height_mm, margin_mm, station_transform):
        if any(type(v) not in (int, float) or not np.isfinite(v) or v <= 0
               for v in (bead_width_mm, bead_height_mm)):
            raise ValueError("Planned wire contact needs finite positive bead dimensions")
        if (station_transform is not None or type(margin_mm) not in (int, float)
                or not np.isfinite(margin_mm) or margin_mm < DEFAULT_MARGIN_MM):
            raise ValueError("Planned wire contact needs the normal clearance margin and no station transform")
        if (type(self.first_move) is not int or type(self.last_move) is not int
                or not 1 <= self.first_move <= self.last_move < len(toolpath.moves)
                or not isinstance(self.legs, tuple) or not self.legs):
            raise ValueError("Invalid planned wire-contact move scope")
        moves = toolpath.moves
        if any(m.deposit or m.ctwd_lift for m in moves[self.first_move:self.last_move + 1]):
            raise ValueError("Planned contact applies only to width travels with the cut wire")
        used = set()
        for leg in self.legs:
            if (not isinstance(leg, WireContactLeg) or type(leg.move_index) is not int
                    or leg.move_index in used or not self.first_move <= leg.move_index <= self.last_move
                    or type(leg.bead_move_index) is not int or not 1 <= leg.bead_move_index < self.first_move):
                raise ValueError("Invalid or duplicated planned wire-contact leg")
            used.add(leg.move_index)
            bead = moves[leg.bead_move_index]
            if not bead.deposit or type(leg.layer) is not int or bead.layer != leg.layer:
                raise ValueError("Planned contact must identify the exact deposited bead and layer")
            expected, inward = np.asarray(leg.expected, float), np.asarray(leg.inward, float)
            if (expected.shape != (3,) or inward.shape != (2,) or not np.isfinite(expected).all()
                    or not np.isfinite(inward).all() or abs(float(inward @ inward) - 1) > 1e-6
                    or type(leg.exposed_wire_mm) not in (int, float)
                    or not np.isfinite(leg.exposed_wire_mm) or leg.exposed_wire_mm <= 0):
                raise ValueError("Planned contact needs a finite point, unit normal and exposed wire length")
            a, b = moves[leg.bead_move_index - 1], bead
            axis = np.asarray(b.target[:2]) - a.target[:2]
            length = float(np.linalg.norm(axis))
            if length <= 1e-6 or abs(float(axis @ inward)) > length * 1e-6:
                raise ValueError("Planned contact must be normal to its nonzero bead segment")
            centre = expected[:2] + inward * bead_width_mm / 2
            along = float((centre - a.target[:2]) @ axis) / length ** 2
            if not 0 <= along <= 1 or np.linalg.norm(centre - (np.asarray(a.target[:2]) + along * axis)) > 1e-6:
                raise ValueError("Planned contact is not on the designated bead flank")
            top = a.z + along * (b.z - a.z) + bead_height_mm
            if not top - bead_height_mm - 1e-6 <= expected[2] < top:
                raise ValueError("Planned contact depth must stay in the designated bead layer")
            if expected[2] + leg.exposed_wire_mm <= top:
                raise ValueError("The contact tip would enter the designated bead")
            for move in (moves[leg.move_index - 1], moves[leg.move_index]):
                delta = np.asarray(move.target) - expected
                lateral = float(delta[:2] @ inward)
                tangent = delta[:2] - lateral * inward
                if (abs(float(delta[2])) > 1e-6 or np.linalg.norm(tangent) > 1e-6
                        or not -5.0 - 1e-6 <= lateral <= 2.0 + 1e-6):
                    raise ValueError("Planned wire contact is limited to the horizontal 5 mm approach / 2 mm overtravel")


def _check_box(name: str, lo: np.ndarray, hi: np.ndarray) -> None:


    if lo.shape != (3,) or hi.shape != (3,):
        raise ValueError(f"box {name!r}: min and max are 3 numbers each")
    if not (np.all(np.isfinite(lo)) and np.all(np.isfinite(hi))):
        raise ValueError(f"box {name!r}: min/max carry a non-finite value "
                         f"({lo.tolist()}, {hi.tolist()})")
    if np.any(hi <= lo):
        raise ValueError(
            f"box {name!r} has min {lo.tolist()} >= max {hi.tolist()} on at "
            "least one axis, so it encloses nothing and no torch position can "
            "ever violate it -- it would be counted as an obstacle and checked "
            "against nothing. Swap the corners, or give it a real size"
        )


def _check_capsule(name: str, p0: np.ndarray, p1: np.ndarray, radius: float) -> None:

    if p0.shape != (3,) or p1.shape != (3,):
        raise ValueError(f"capsule {name!r}: p0 and p1 are 3 numbers each")
    if not (np.all(np.isfinite(p0)) and np.all(np.isfinite(p1))
            and np.isfinite(radius)):
        raise ValueError(f"capsule {name!r}: p0/p1/radius carry a non-finite value")
    if radius < 0:
        raise ValueError(f"capsule {name!r}: radius {radius:g} is negative")
    if radius == 0 and float(np.linalg.norm(p1 - p0)) == 0.0:
        raise ValueError(
            f"capsule {name!r} is a single point of zero radius, so nothing can "
            "collide with it. Give it a length, a radius, or leave it out"
        )


@dataclass
class Scene:


    boxes: list[tuple[str, np.ndarray, np.ndarray]] = field(default_factory=list)
    capsules: list[tuple[str, np.ndarray, np.ndarray, float]] = field(default_factory=list)
    part_fixed: tuple[str, ...] | None = None
    substrates: list = field(default_factory=list)

    @classmethod
    def load(cls, path: str | Path) -> "Scene":
        data = json.loads(Path(path).read_text(encoding="utf-8"))


        if "boxes" not in data and "capsules" not in data:
            raise ValueError(
                f"{Path(path).name} declares no recognised geometry: found "
                f"{sorted(data)}, expected 'boxes' and/or 'capsules'. An "
                "unreadable scene is not an empty cell -- fix the key rather "
                "than emitting against nothing"
            )
        scene = cls()
        for i, b in enumerate(data.get("boxes", [])):
            name = b.get("name", f"box{i}")
            lo, hi = np.asarray(b["min"], float), np.asarray(b["max"], float)
            _check_box(name, lo, hi)
            scene.boxes.append((name, lo, hi))
        for i, c in enumerate(data.get("capsules", [])):
            name = c.get("name", f"capsule{i}")
            p0, p1 = np.asarray(c["p0"], float), np.asarray(c["p1"], float)
            radius = float(c["radius"])
            _check_capsule(name, p0, p1, radius)
            scene.capsules.append((name, p0, p1, radius))
        declared = data.get("part_fixed")
        if declared is not None:
            scene.part_fixed = tuple(str(n) for n in declared)
        return scene


LC_PART_FIXED = ("work_platter", "manpro_training_block", "platter_gusset",
                 "faceplate_168941-1")
LC_ROBOT_FIXED = ("mh185_headstock", "positioner_stand", "robot_pedestal",
                  "robot_pedestal_top_plate", "robot_pedestal_foot", "floor", "reamer_yair_185091",
                  "reamer_base", "reamer_foot", "reamer_post", "reamer_mount",
                  "cell_base_rear_rail", "cell_base_front_rail", "cell_base_left_rail",
                  "cell_base_right_rail", "cell_base_station_crossmember",
                  *(f"cell_base_anchor_{i}" for i in range(8)))


def _part_fixed_names(scene: Scene) -> frozenset[str]:
    if scene.part_fixed is not None:
        return frozenset(scene.part_fixed)
    names = {n for n, *_ in scene.boxes} | {n for n, *_ in scene.capsules} | {s.name for s in scene.substrates}
    unknown = sorted(names - set(LC_PART_FIXED) - set(LC_ROBOT_FIXED))
    if unknown:
        raise ValueError(
            "a station angle was given, but these obstacles never said which "
            f"frame they are in: {unknown}. Set Scene.part_fixed to the names "
            "bolted to the platter (they turn with the station); everything "
            "else is taken as fixed to the robot's world."
        )
    return frozenset(LC_PART_FIXED)


def _station_frame(station_transform):


    if station_transform is None:
        return None
    T = np.asarray(station_transform, float)
    if T.shape != (4, 4):
        raise ValueError(
            "station_transform is a 4x4 part-frame matrix "
            "(station.part_frame_transform builds it)"
        )
    R = T[:3, :3]
    return R, T[:3, 3], R.T @ np.array([0.0, 0.0, 1.0])


def _point_segment_dist(points: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:

    ab = b - a
    length_sq = np.maximum((ab * ab).sum(axis=1), 1e-12)
    ap = points[:, None, :] - a[None, :, :]
    t = np.clip((ap * ab[None, :, :]).sum(axis=2) / length_sq[None, :], 0.0, 1.0)
    closest = a[None, :, :] + t[:, :, None] * ab[None, :, :]
    return np.linalg.norm(points[:, None, :] - closest, axis=2)


def _point_box_dist(points: np.ndarray, bmin: np.ndarray, bmax: np.ndarray) -> np.ndarray:


    q = np.maximum(bmin - points, points - bmax)
    outside = np.linalg.norm(np.maximum(q, 0.0), axis=1)
    inside = np.minimum(q.max(axis=1), 0.0)
    return outside + inside


def _sample_params(p0: np.ndarray, p1: np.ndarray, step: float) -> np.ndarray:
    n = max(2, int(np.ceil(np.linalg.norm(p1 - p0) / step)) + 1)
    return np.linspace(0.0, 1.0, n)


def _sample_segment(p0: np.ndarray, p1: np.ndarray, step: float) -> np.ndarray:
    t = _sample_params(p0, p1, step)
    return p0[None, :] + t[:, None] * (p1 - p0)[None, :]


def bead_slab(prev, target, bead_height_mm: float):


    lift = np.array([0.0, 0.0, bead_height_mm / 2])
    a, b = np.asarray(prev, float) + lift, np.asarray(target, float) + lift
    lay = (float(min(prev[2], target[2])), float(max(prev[2], target[2])))
    return a, b, lay[1] + bead_height_mm, lay


def weld_zone(near, sample_z, start_z, top, lay_lo, lay_hi):


    eps = _CLEARANCE_EPS_MM
    sample_z = np.asarray(sample_z, float)[:, None]
    lay_lo, lay_hi = np.asarray(lay_lo, float)[None, :], np.asarray(lay_hi, float)[None, :]
    under = np.asarray(top, float)[None, :] <= sample_z + eps
    same_pass = (start_z >= lay_lo - eps) & (start_z <= lay_hi + eps) & (sample_z >= lay_lo - eps)
    return near & (under | same_pass)


def _work_surface_dist(points, bmin, bmax):


    d = _point_box_dist(points, bmin, bmax)
    inside_xy = np.all((points[:, :2] >= bmin[:2]) &
                       (points[:, :2] <= bmax[:2]), axis=1)
    d[inside_xy] = points[inside_xy, 2] - bmax[2]
    return d


class _Rows:


    def __init__(self, width: int | None, dtype=float):
        self._buf = np.empty((64,) if width is None else (64, width), dtype)
        self._n = 0

    def extend(self, rows) -> None:
        rows = np.asarray(rows, self._buf.dtype)
        n = self._n + len(rows)
        if n > len(self._buf):
            grown = np.empty((max(2 * len(self._buf), n),) + self._buf.shape[1:], self._buf.dtype)
            grown[:self._n] = self._buf[:self._n]
            self._buf = grown
        self._buf[self._n:n] = rows
        self._n = n

    def __len__(self) -> int:
        return self._n

    @property
    def view(self) -> np.ndarray:
        return self._buf[:self._n]


def _box_dist_many(centers: np.ndarray, bmin: np.ndarray, bmax: np.ndarray) -> np.ndarray:


    q = np.maximum(bmin[None, :, None, :] - centers, centers - bmax[None, :, None, :])
    o = np.maximum(q, 0.0)
    outside = np.sqrt(np.add.reduce(o * o, axis=-1))
    inside = np.minimum(q.max(axis=-1), 0.0)
    return outside + inside


_BOX_BLOCK = 200_000


_PARALLEL_WORK_THRESHOLD = 7_000_000
_PARALLEL_CHUNKS_PER_WORKER = 4
_PARALLEL_CHUNK_TIMEOUT_S = 1800.0


_PARALLEL_QUEUE_BACKSTOP = 3.0
_CHUNK_START_POLL_S = 0.5
_POOL_STARTUP_TIMEOUT_S = 30.0
_POOL_FAILURE_COOLDOWN_S = 300.0
_POOL_STOP_GRACE_S = 2.0
_WORKER_CONTEXT_CACHE_ENTRIES = 2


_PREFILTER_ENABLED = True
_PREFILTER_EPS_MM = 1e-3
_PREFILTER_MAX_COORD_MM = 1e5
_PREFILTER_MAX_ORTHO_ERROR = 1e-9
_PREFILTER_MAX_BANDS = 4
_PREFILTER_MAX_CELLS_PER_BEAD = 4096
_PREFILTER_MAX_QUERY_CELLS = 4096


_UNIT_MEMORY_MIB = 7168
_OCR_MEMORY_MIB = 2048
_IDLE_MEMORY_MIB = 300
_PARENT_SLICE_HEADROOM_MIB = 96
_WORKER_PEAK_MIB = 592

_MEMO_MAX_ENTRIES = 8
_MEMO_MAX_TOTAL_VIOLATIONS = 10_000
_MEMO_ENABLED = True

_POOL_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_POOL = None
_POOL_SIZE = 0
_POOL_SLOTS = None
_POOL_IMPORT_RECORDS: tuple[tuple[int, bool, bool], ...] = ()
_POOL_RETRY_AFTER = 0.0
_POOL_CLOSED = False
_POOL_RESOURCES = []

_EXEC_SHUTDOWN_REFS = []
_SOURCE_CHANGE_DISABLED = False
_SOURCE_CHANGE_LOGGED = False
_MEMO = OrderedDict()
_MEMO_VIOLATIONS = 0
_CHUNK_TOKEN_LOCK = threading.Lock()
_CHUNK_TOKEN = 0
_STATS = {
    "worker_chunks": 0,
    "worker_context_hits": 0,
    "worker_context_misses": 0,
    "serial_checks": 0,
    "serial_fallbacks": 0,
    "prefilter_checks": 0,
    "prefilter_fallbacks": 0,
    "memo_hits": 0,
    "memo_misses": 0,
    "memo_unencodable": 0,
    "pool_creations": 0,
    "worker_initializers": 0,
    "worker_imported_main": 0,
    "worker_imported_server": 0,
    "last_context_bytes": 0,
}

_WORKER_CONTEXTS = OrderedDict()
_WORKER_IMPORT_STATE = (False, False)
_WORKER_CHUNK_SLOTS = None
_WORKER_CHUNK_SLOT_INDEX = None
_LAST_WORKER_CONTEXT_PROBE = None


@dataclass(frozen=True)
class _PoolResources:
    pool: object
    processes: tuple[object, ...]
    manager: object | None
    queues: tuple[object, ...]


@dataclass
class _CheckContext:
    target: np.ndarray | tuple[np.ndarray, ...]
    metal: np.ndarray | tuple[np.ndarray, ...]
    flat: np.ndarray | tuple[np.ndarray, ...]
    wire: np.ndarray | tuple[np.ndarray, ...]
    flat_wire: np.ndarray | tuple[np.ndarray, ...]
    segment_wire_start: np.ndarray | tuple[np.ndarray, ...]
    segment_flat_wire_start: np.ndarray | tuple[np.ndarray, ...]
    wire_drop: tuple[object, ...]
    deposit: tuple[bool, ...]
    line_no: tuple[int, ...]
    bead_prefix: np.ndarray
    point_prefix: np.ndarray
    bead_pts: np.ndarray
    bead_owner: np.ndarray
    bead_top: np.ndarray
    bead_a: np.ndarray
    bead_b: np.ndarray
    flat_bead_a: np.ndarray
    flat_bead_b: np.ndarray
    flat_bead_top: np.ndarray
    flat_bead_lay: np.ndarray
    bead_line: tuple[int, ...]
    torch: TorchModel
    scene: Scene
    spheres: np.ndarray
    station_transform: np.ndarray | None
    st: tuple[np.ndarray, np.ndarray, np.ndarray] | None
    part_fixed: frozenset[str]
    solid_names: tuple[str, ...]
    solid_min: np.ndarray
    solid_max: np.ndarray
    solid_part_fixed: np.ndarray
    bead_width_mm: float
    bead_r: float
    bead_height_mm: float
    margin_mm: float
    exclusion_mm: float
    sample_mm: float
    contact_ok: tuple[str, ...]
    env: np.ndarray
    reach_xy: float
    reach_lo: float
    reach_hi: float
    work: np.ndarray
    entry_wire_drop_mm: float | None
    entry_wire_through_move: int | None
    workers: int | None
    numpy_err: dict[str, str]
    bead_point_start: np.ndarray
    prefilter_offsets: np.ndarray | None
    prefilter_beads: np.ndarray | None
    wire_contacts: PlannedWireContacts | None = None


class _Unencodable(TypeError):
    pass


_MEMO_DATACLASS_TYPES = (Toolpath, Move, TorchModel, TorchStackup, Scene, Substrate,
                         WireContactLeg, PlannedWireContacts)


def _length(n: int) -> bytes:
    return struct.pack(">Q", n)


def _canonical(value, active: set[int] | None = None) -> bytes:

    if active is None:
        active = set()
    if value is None:
        return b"N"
    if type(value) is bool:
        return b"B1" if value else b"B0"
    if type(value) is int:
        raw = str(value).encode("ascii")
        return b"I" + _length(len(raw)) + raw
    if type(value) is float:
        return b"F" + struct.pack(">d", value)
    if type(value) is str:
        raw = value.encode("utf-8")
        return b"S" + _length(len(raw)) + raw
    if isinstance(value, np.generic):
        return b"G" + _canonical(np.asarray(value), active)
    if isinstance(value, np.ndarray):
        if value.dtype.hasobject:
            raise _Unencodable("object-dtype array")
        array = np.ascontiguousarray(value)
        dtype = value.dtype.str.encode("ascii")
        shape = _canonical(tuple(int(n) for n in value.shape), active)
        strides = _canonical(tuple(int(n) for n in value.strides), active)
        raw = array.tobytes(order="C")
        return (b"A" + _length(len(dtype)) + dtype + shape
                + strides + _length(len(raw)) + raw)

    tracked = isinstance(value, (tuple, list, dict)) or type(value) in _MEMO_DATACLASS_TYPES
    ident = id(value)
    if tracked:
        if ident in active:
            raise _Unencodable("recursive value")
        active.add(ident)
    try:
        if type(value) is tuple or type(value) is list:
            tag = b"T" if type(value) is tuple else b"L"
            return tag + _length(len(value)) + b"".join(
                _canonical(item, active) for item in value)
        if type(value) is dict:
            pairs = [(_canonical(key, active), _canonical(item, active))
                     for key, item in value.items()]
            pairs.sort(key=lambda pair: pair[0])
            return b"D" + _length(len(pairs)) + b"".join(
                _length(len(key)) + key + item for key, item in pairs)
        if type(value) in _MEMO_DATACLASS_TYPES:
            kind = f"{type(value).__module__}.{type(value).__qualname__}"
            members_fields = fields(value)
            if set(vars(value)) != {member.name for member in members_fields}:
                raise _Unencodable("dataclass instance has extra attributes")
            members = []
            for member in members_fields:
                members.append(_canonical(member.name, active))
                members.append(_canonical(getattr(value, member.name), active))
            return (b"C" + _canonical(kind, active) + _length(len(members) // 2)
                    + b"".join(members))
    finally:
        if tracked:
            active.remove(ident)
    raise _Unencodable(f"unsupported {type(value).__module__}.{type(value).__qualname__}")


def _memo_key(arguments) -> bytes | None:
    try:
        encoded = _canonical(tuple(arguments.items()))
    except (_Unencodable, AttributeError, OverflowError, ValueError):
        with _STATE_LOCK:
            _STATS["memo_unencodable"] += 1
        return None
    return hashlib.sha256(encoded).digest()


def _memo_get(key: bytes | None) -> list[Violation] | None:
    if key is None or not _MEMO_ENABLED:
        return None
    with _STATE_LOCK:
        cached = _MEMO.get(key)
        if cached is None:
            _STATS["memo_misses"] += 1
            return None
        _MEMO.move_to_end(key)
        _STATS["memo_hits"] += 1
        return list(cached)


def _memo_put(key: bytes | None, result: list[Violation]) -> None:
    global _MEMO_VIOLATIONS
    if key is None or not _MEMO_ENABLED or _MEMO_MAX_ENTRIES <= 0:
        return
    count = len(result)
    if count > _MEMO_MAX_TOTAL_VIOLATIONS:
        return
    with _STATE_LOCK:
        old = _MEMO.pop(key, None)
        if old is not None:
            _MEMO_VIOLATIONS -= len(old)
        while (_MEMO and (len(_MEMO) >= _MEMO_MAX_ENTRIES or
                          _MEMO_VIOLATIONS + count > _MEMO_MAX_TOTAL_VIOLATIONS)):
            _, evicted = _MEMO.popitem(last=False)
            _MEMO_VIOLATIONS -= len(evicted)
        if len(_MEMO) < _MEMO_MAX_ENTRIES and (
                _MEMO_VIOLATIONS + count <= _MEMO_MAX_TOTAL_VIOLATIONS):
            _MEMO[key] = tuple(result)
            _MEMO_VIOLATIONS += count


def _clear_memo() -> None:
    global _MEMO_VIOLATIONS
    with _STATE_LOCK:
        _MEMO.clear()
        _MEMO_VIOLATIONS = 0


def _stats() -> dict:
    with _STATE_LOCK:
        out = dict(_STATS)
        out["memo_entries"] = len(_MEMO)
        out["memo_violations"] = _MEMO_VIOLATIONS
        out["worker_context_probe"] = _LAST_WORKER_CONTEXT_PROBE
    with _POOL_LOCK:
        out["pool_size"] = _POOL_SIZE
        out["worker_import_records"] = _POOL_IMPORT_RECORDS
    return out


def _reset_stats() -> None:
    global _LAST_WORKER_CONTEXT_PROBE
    with _STATE_LOCK:
        for name in _STATS:
            _STATS[name] = 0
        _LAST_WORKER_CONTEXT_PROBE = None


def _stat(name: str, amount: int = 1) -> None:
    with _STATE_LOCK:
        _STATS[name] += amount


def _usable_cpus() -> int:
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def _default_pool_workers() -> int:
    budget = (_UNIT_MEMORY_MIB - _OCR_MEMORY_MIB - _IDLE_MEMORY_MIB
              - _PARENT_SLICE_HEADROOM_MIB)
    by_memory = max(0, budget // _WORKER_PEAK_MIB)
    return max(0, min(_usable_cpus() - 1, by_memory))


def _configured_pool_workers() -> int:
    raw = os.environ.get("WAAM_CHECK_WORKERS")
    default = _default_pool_workers()
    if raw is None:
        return default
    try:
        value = int(raw)
        if value < 0:
            raise ValueError
    except ValueError:
        _LOG.warning("invalid WAAM_CHECK_WORKERS=%r; using default %d", raw, default)
        return default
    if value <= 1:
        return 0
    return min(value, _usable_cpus())


def _latest_package_source_mtime() -> float:
    latest = 0.0
    for root, _, names in os.walk(_PACKAGE_DIR):
        for name in names:
            if name.endswith(".py"):
                try:
                    latest = max(latest, os.path.getmtime(os.path.join(root, name)))
                except OSError:
                    continue
    return latest


def _parallel_code_current() -> bool:
    global _SOURCE_CHANGE_DISABLED, _SOURCE_CHANGE_LOGGED
    with _STATE_LOCK:
        if _SOURCE_CHANGE_DISABLED:
            return False
    if _latest_package_source_mtime() <= _CLEARANCE_IMPORTED_AT:
        return True
    with _STATE_LOCK:
        _SOURCE_CHANGE_DISABLED = True
        should_log = not _SOURCE_CHANGE_LOGGED
        _SOURCE_CHANGE_LOGGED = True
    if should_log:
        _LOG.warning(
            "waam_pipeline source changed after clearance import; disabling the "
            "process pool until reload")
    return False


def _worker_module_state() -> tuple[bool, bool]:
    mp_main = sys.modules.get("__mp_main__")
    imported_main = bool(
        mp_main is not None
        and (getattr(mp_main, "__file__", None) is not None
             or getattr(getattr(mp_main, "__spec__", None), "name", None) is not None))
    return imported_main, "waam_pipeline.server" in sys.modules


def _next_chunk_token() -> int:
    global _CHUNK_TOKEN
    with _CHUNK_TOKEN_LOCK:
        if _CHUNK_TOKEN == (1 << 63) - 1:
            raise OverflowError("clearance chunk token space exhausted")
        _CHUNK_TOKEN += 1
        return _CHUNK_TOKEN


def _run_chunk(fn, token: int, *args):
    if _WORKER_CHUNK_SLOTS is None or _WORKER_CHUNK_SLOT_INDEX is None:
        return fn(*args)
    _WORKER_CHUNK_SLOTS[_WORKER_CHUNK_SLOT_INDEX] = token
    try:
        return fn(*args)
    finally:
        _WORKER_CHUNK_SLOTS[_WORKER_CHUNK_SLOT_INDEX] = 0


def _worker_initializer(start_gate, records, slots, counter) -> None:
    global _WORKER_IMPORT_STATE, _WORKER_CHUNK_SLOTS, _WORKER_CHUNK_SLOT_INDEX
    with counter.get_lock():
        slot_index = counter.value
        counter.value += 1
    if slot_index >= len(slots):
        raise RuntimeError("clearance worker has no start slot")
    slots[slot_index] = 0
    _WORKER_CHUNK_SLOTS = slots
    _WORKER_CHUNK_SLOT_INDEX = slot_index
    _WORKER_IMPORT_STATE = _worker_module_state()
    records.put((os.getpid(), *_WORKER_IMPORT_STATE))
    if sys.platform.startswith("linux"):
        try:
            Path("/proc/self/oom_score_adj").write_text("800", encoding="ascii")
        except OSError:
            pass
    start_gate.wait()


def _warm_worker() -> tuple[int, bool, bool]:
    return os.getpid(), *_worker_module_state()


def _pool_context():
    if sys.platform.startswith("linux"):
        context = multiprocessing.get_context("forkserver")
        context.set_forkserver_preload(["waam_pipeline.clearance"])
        from multiprocessing import forkserver

        forkserver.ensure_running()
        return context
    return multiprocessing.get_context("spawn")


def _create_pool(size: int):
    context = _pool_context()
    start_gate = context.Event()
    records = context.Queue()
    slots = context.Array("q", size, lock=False)
    counter = context.Value("i", 0)
    main = sys.modules["__main__"]
    pool = None
    try:
        pool = futures.ProcessPoolExecutor(
            max_workers=size, mp_context=context, initializer=_worker_initializer,
            initargs=(start_gate, records, slots, counter))
        deadline = time.monotonic() + _POOL_STARTUP_TIMEOUT_S


        try:
            sys.modules["__main__"] = types.ModuleType("__main__")
            warm = [pool.submit(_warm_worker) for _ in range(size)]
        finally:
            sys.modules["__main__"] = main

        imported_list = []
        for _ in range(size):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("clearance worker pool startup timed out")
            imported_list.append(records.get(timeout=remaining))
        start_gate.set()
        for pending in warm:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("clearance worker pool startup timed out")
            pending.result(timeout=remaining)
        return pool, tuple(imported_list), slots
    except BaseException:
        start_gate.set()
        if pool is not None:
            _stop_pool(_pool_resources(pool))
        raise


def _pool_resources(pool) -> _PoolResources:

    queues = (getattr(pool, "_call_queue", None), getattr(pool, "_result_queue", None),
              *getattr(pool, "_initargs", ()))
    return _PoolResources(
        pool, tuple((getattr(pool, "_processes", None) or {}).values()),
        getattr(pool, "_executor_manager_thread", None),
        tuple(item for item in queues if item is not None))


def _alive(item) -> bool:
    try:
        return item is not None and bool(item.is_alive())
    except Exception:
        return False


def _remember_pool_locked(pool) -> _PoolResources:
    _POOL_RESOURCES[:] = [
        item for item in _POOL_RESOURCES
        if item.pool is _POOL or _alive(item.manager)
        or any(_alive(process) for process in item.processes)]
    resources = _pool_resources(pool)
    _POOL_RESOURCES.append(resources)
    return resources


def _resources_locked(pool) -> _PoolResources:
    for item in _POOL_RESOURCES:
        if item.pool is pool:
            return item
    return _pool_resources(pool)


def _stop_workers(processes) -> None:

    workers = [process for process in processes if _alive(process)]
    for action in ("terminate", "kill"):
        for process in workers:
            try:
                getattr(process, action)()
            except Exception:
                _LOG.warning("failed to %s a clearance worker", action, exc_info=True)
        deadline = time.monotonic() + _POOL_STOP_GRACE_S
        for process in workers:
            process.join(max(0.0, deadline - time.monotonic()))
        workers = [process for process in workers if _alive(process)]
        if not workers:
            return
    _LOG.warning("clearance workers survived SIGKILL: %s",
                 [process.pid for process in workers])


def _stop_pool(resources: _PoolResources) -> None:
    try:
        resources.pool.shutdown(wait=False, cancel_futures=True)
    except Exception:
        _LOG.warning("failed to shut down a clearance pool", exc_info=True)
    _stop_workers(resources.processes)
    manager = resources.manager
    if _alive(manager) and manager is not threading.current_thread():
        manager.join(_POOL_STOP_GRACE_S)


def _reap(pid: int, name: str) -> None:
    for kill in (False, True):
        if kill:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        deadline = time.monotonic() + _POOL_STOP_GRACE_S
        while True:
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    return
            except ChildProcessError:
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.01)
    _LOG.warning("multiprocessing %s pid %s was not reaped", name, pid)


def _stop_mp_helper(owner, name: str, fd_attr: str, pid_attr: str) -> None:


    lock = getattr(owner, "_lock", None)
    if lock is None or not (hasattr(owner, fd_attr) and hasattr(owner, pid_attr)):
        _LOG.warning("unexpected multiprocessing %s layout; it may outlive re-exec", name)
        return
    if not lock.acquire(timeout=_POOL_STOP_GRACE_S):
        _LOG.warning("multiprocessing %s is busy; it may outlive re-exec", name)
        return
    try:
        fd, pid = getattr(owner, fd_attr), getattr(owner, pid_attr)
        setattr(owner, fd_attr, None)
        setattr(owner, pid_attr, None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if pid is not None:
            _reap(pid, name)
        address = getattr(owner, "_forkserver_address", None)
        if address is not None:
            from multiprocessing import util

            owner._forkserver_address = None
            if not util.is_abstract_socket_namespace(address):
                try:
                    os.unlink(address)
                except OSError:
                    pass
    finally:
        lock.release()


def _stop_posix_pool_children() -> None:


    if os.name != "posix":
        return
    from multiprocessing import forkserver, resource_tracker

    _stop_mp_helper(getattr(forkserver, "_forkserver", None), "forkserver",
                    "_forkserver_alive_fd", "_forkserver_pid")
    _stop_mp_helper(getattr(resource_tracker, "_resource_tracker", None),
                    "resource tracker", "_fd", "_pid")


def _get_pool():
    global _POOL, _POOL_SIZE, _POOL_SLOTS, _POOL_IMPORT_RECORDS, _POOL_RETRY_AFTER
    with _POOL_LOCK:
        if _POOL_CLOSED:
            return None, 0, None
        if _POOL is not None:
            return _POOL, _POOL_SIZE, _POOL_SLOTS
        if time.monotonic() < _POOL_RETRY_AFTER:
            return None, 0, None
        size = _configured_pool_workers()
        if size <= 1 or not _parallel_code_current():
            return None, 0, None
        try:
            pool, records, slots = _create_pool(size)
        except BaseException:
            _POOL_RETRY_AFTER = time.monotonic() + _POOL_FAILURE_COOLDOWN_S
            raise
        resources = _remember_pool_locked(pool)
        if _POOL_CLOSED:
            _stop_pool(resources)
            return None, 0, None
        _POOL, _POOL_SIZE, _POOL_SLOTS = pool, size, slots
        _POOL_IMPORT_RECORDS = records
        _POOL_RETRY_AFTER = 0.0
        _stat("pool_creations")
        _stat("worker_initializers", len(records))
        _stat("worker_imported_main", sum(record[1] for record in records))
        _stat("worker_imported_server", sum(record[2] for record in records))
        return pool, size, slots


def _discard_pool(pool, *, prompt: bool = False) -> None:

    global _POOL, _POOL_SIZE, _POOL_SLOTS, _POOL_IMPORT_RECORDS, _POOL_RETRY_AFTER
    with _POOL_LOCK:
        resources = _resources_locked(pool)
        if pool is _POOL:
            _POOL, _POOL_SIZE, _POOL_SLOTS = None, 0, None
            _POOL_IMPORT_RECORDS = ()
        _POOL_RETRY_AFTER = time.monotonic() + _POOL_FAILURE_COOLDOWN_S
    if prompt:
        _stop_pool(resources)
        return
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except Exception:
        _LOG.warning("failed to shut down a discarded clearance pool", exc_info=True)


def _shutdown_pool() -> None:

    global _POOL, _POOL_SIZE, _POOL_SLOTS, _POOL_IMPORT_RECORDS, _POOL_RETRY_AFTER
    with _POOL_LOCK:
        pool = _POOL
        resources = None if pool is None else _resources_locked(pool)
        _POOL, _POOL_SIZE, _POOL_SLOTS = None, 0, None
        _POOL_IMPORT_RECORDS = ()
        _POOL_RETRY_AFTER = 0.0
    if resources is not None:
        _stop_pool(resources)


def _shutdown_for_exec() -> None:


    global _POOL, _POOL_SIZE, _POOL_SLOTS, _POOL_IMPORT_RECORDS, _POOL_CLOSED
    _POOL_CLOSED = True
    with _POOL_LOCK:
        if _POOL is not None and all(item.pool is not _POOL for item in _POOL_RESOURCES):
            _POOL_RESOURCES.append(_pool_resources(_POOL))
        _POOL, _POOL_SIZE, _POOL_SLOTS = None, 0, None
        _POOL_IMPORT_RECORDS = ()
        resources = tuple(_POOL_RESOURCES)
        _EXEC_SHUTDOWN_REFS.extend(resources)
    for item in resources:
        _stop_pool(item)
    _stop_posix_pool_children()


atexit.register(_shutdown_pool)


def _prepare_context(
    toolpath,
    torch,
    scene,
    bead_width_mm,
    bead_height_mm,
    margin_mm,
    exclusion_mm,
    sample_mm,
    contact_ok,
    station_transform,
    entry_wire_drop_mm,
    entry_wire_through_move,
    workers=None,
    *,
    prefilter: bool | None = None,
    wire_contacts: PlannedWireContacts | None = None,
) -> _CheckContext:
    spheres = torch.spheres()
    st = _station_frame(station_transform)
    part_fixed = _part_fixed_names(scene) if st is not None else frozenset()

    bead_pts = _Rows(3)
    bead_owner = _Rows(None, int)
    bead_top = _Rows(None)
    bead_a = _Rows(3)
    bead_b = _Rows(3)
    flat_bead_a = _Rows(3)
    flat_bead_b = _Rows(3)
    flat_bead_top = _Rows(None)
    flat_bead_lay = _Rows(2)
    bead_line: list[int] = []
    bead_point_start: list[int] = []

    solid = [(name, bmin, bmax) for name, bmin, bmax in scene.boxes
             if name not in contact_ok]
    solid_names = tuple(name for name, _, _ in solid)
    solid_min = np.array([bmin for _, bmin, _ in solid], float).reshape(-1, 3)
    solid_max = np.array([bmax for _, _, bmax in solid], float).reshape(-1, 3)
    solid_part_fixed = np.array([name in part_fixed for name in solid_names], bool)
    bead_r = bead_width_mm / 2

    env = torch.envelope()
    reach_xy = float(np.max(env[:, 1] + env[:, 2])) + bead_r + margin_mm
    reach_lo = float(np.min(env[:, 0] - env[:, 1])) - bead_r - margin_mm
    reach_hi = float(np.max(env[:, 0] + env[:, 1])) + bead_r + margin_mm
    if torch.stackup is not None:
        stack = torch.stackup
        end = stack.nozzle_body_end_z_mm
        if end is not None and stack.nozzle_diameter_mm is not None:
            reach_xy = max(reach_xy, stack.nozzle_diameter_mm / 2 + bead_r + margin_mm)
            reach_lo = min(reach_lo, stack.contact_tip_end_z_mm - bead_r - margin_mm)
            reach_hi = max(reach_hi, end + bead_r + margin_mm)

    target_rows = []
    metal_rows = []
    flat_rows = []
    wire_rows = []
    flat_wire_rows = []
    segment_wire_rows = []
    segment_flat_wire_rows = []
    wire_drop_values = []
    deposit = []
    line_no = []
    bead_prefix = []
    point_prefix = []
    sample_counts = []

    prev = flat_prev = metal_prev = wire_prev = flat_wire_prev = None
    for i, move in enumerate(toolpath.moves):
        target = np.asarray(move.target, float)
        lift = getattr(move, "ctwd_lift", 0.0)
        metal_target = target - np.array([0.0, 0.0, lift]) if lift else target
        flat_target = metal_target - np.array(
            [0.0, 0.0, getattr(move, "seat", 0.0)])
        if entry_wire_through_move is not None and i <= entry_wire_through_move:
            wire_drop = 0.0 if entry_wire_drop_mm is None else entry_wire_drop_mm
        else:
            wire_drop = lift
        wire_target = target - np.array([0.0, 0.0, wire_drop]) if wire_drop else target
        flat_wire_target = wire_target - np.array(
            [0.0, 0.0, getattr(move, "seat", 0.0)])

        bead_prefix.append(len(bead_line))
        point_prefix.append(len(bead_pts))
        sample_counts.append(1 if prev is None else len(_sample_params(prev, target, sample_mm)))
        if prev is None:
            segment_wire_prev = wire_target
            segment_flat_wire_prev = flat_wire_target
        elif entry_wire_through_move is not None and i > entry_wire_through_move:
            segment_wire_prev = metal_prev
            segment_flat_wire_prev = flat_prev
        else:
            segment_wire_prev = wire_prev
            segment_flat_wire_prev = flat_wire_prev

        target_rows.append(target)
        metal_rows.append(metal_target)
        flat_rows.append(flat_target)
        wire_rows.append(wire_target)
        flat_wire_rows.append(flat_wire_target)
        segment_wire_rows.append(segment_wire_prev)
        segment_flat_wire_rows.append(segment_flat_wire_prev)
        wire_drop_values.append(wire_drop)
        deposit.append(bool(move.deposit))
        line_no.append(move.line_no)

        if move.deposit and prev is not None:
            a0, b0, top, _ = bead_slab(metal_prev, metal_target, bead_height_mm)
            flat_a, flat_b, flat_top, flat_lay = bead_slab(
                flat_prev, flat_target, bead_height_mm)
            axis_pts = _sample_segment(a0, b0, sample_mm)
            bead_a.extend(a0[None])
            bead_b.extend(b0[None])
            bead_point_start.append(len(bead_pts))
            bead_pts.extend(axis_pts)
            bead_owner.extend(np.full(len(axis_pts), len(bead_line), dtype=int))
            bead_top.extend([top])
            flat_bead_a.extend(flat_a[None])
            flat_bead_b.extend(flat_b[None])
            flat_bead_top.extend([flat_top])
            flat_bead_lay.extend([flat_lay])
            bead_line.append(move.line_no)
        prev = target
        metal_prev = metal_target
        flat_prev = flat_target
        wire_prev = wire_target
        flat_wire_prev = flat_wire_target

    bead_point_start.append(len(bead_pts))
    point_prefix_array = np.asarray(point_prefix, dtype=np.int64)
    samples_array = np.asarray(sample_counts, dtype=np.int64)
    scene_points = max(1, len(scene.boxes) + len(scene.capsules) + len(scene.substrates))
    scene_term = max(1, len(spheres)) * scene_points
    work = samples_array * (point_prefix_array + scene_term)

    def copied(rows):
        return rows.view.copy(order="C")

    endpoint_groups = (
        target_rows, metal_rows, flat_rows, wire_rows, flat_wire_rows,
        segment_wire_rows, segment_flat_wire_rows)
    packed_endpoints = all(
        np.asarray(row).dtype == np.dtype(np.float64)
        for group in endpoint_groups for row in group)

    def endpoints(rows):
        if packed_endpoints:
            return np.asarray(rows, dtype=float).reshape(-1, 3).copy(order="C")
        return tuple(rows)

    ctx = _CheckContext(
        target=endpoints(target_rows), metal=endpoints(metal_rows),
        flat=endpoints(flat_rows), wire=endpoints(wire_rows),
        flat_wire=endpoints(flat_wire_rows),
        segment_wire_start=endpoints(segment_wire_rows),
        segment_flat_wire_start=endpoints(segment_flat_wire_rows),
        wire_drop=tuple(wire_drop_values), deposit=tuple(deposit),
        line_no=tuple(line_no), bead_prefix=np.asarray(bead_prefix, dtype=np.int64),
        point_prefix=point_prefix_array, bead_pts=copied(bead_pts),
        bead_owner=copied(bead_owner), bead_top=copied(bead_top),
        bead_a=copied(bead_a), bead_b=copied(bead_b),
        flat_bead_a=copied(flat_bead_a), flat_bead_b=copied(flat_bead_b),
        flat_bead_top=copied(flat_bead_top), flat_bead_lay=copied(flat_bead_lay),
        bead_line=tuple(bead_line), torch=torch, scene=scene, spheres=spheres,
        station_transform=station_transform, st=st, part_fixed=part_fixed,
        solid_names=solid_names, solid_min=solid_min, solid_max=solid_max,
        solid_part_fixed=solid_part_fixed, bead_width_mm=bead_width_mm, bead_r=bead_r,
        bead_height_mm=bead_height_mm, margin_mm=margin_mm,
        exclusion_mm=exclusion_mm, sample_mm=sample_mm, contact_ok=contact_ok,
        env=env, reach_xy=reach_xy, reach_lo=reach_lo, reach_hi=reach_hi,
        work=work, entry_wire_drop_mm=entry_wire_drop_mm,
        entry_wire_through_move=entry_wire_through_move, workers=workers,
        numpy_err=np.geterr(),
        bead_point_start=np.asarray(bead_point_start, dtype=np.int64),
        prefilter_offsets=None, prefilter_beads=None, wire_contacts=wire_contacts)

    enabled = _PREFILTER_ENABLED if prefilter is None else prefilter
    if enabled:
        try:
            built = _build_prefilter(ctx)
        except Exception:
            _stat("prefilter_fallbacks")
            _LOG.warning(
                "bead prefilter failed; using the unfiltered kernel", exc_info=True)
        else:
            if built is None:
                _stat("prefilter_fallbacks")
            else:
                offsets, beads, points_per_move = built
                ctx.prefilter_offsets = offsets
                ctx.prefilter_beads = beads
                ctx.work = samples_array * (points_per_move + scene_term)
                _stat("prefilter_checks")
    return ctx


def _prefilter_geometry(
    ctx: _CheckContext,
) -> types.SimpleNamespace | None:
    if not isinstance(ctx.target, np.ndarray):
        return None
    if type(ctx.torch) is not TorchModel:
        return None
    stackup = ctx.torch.stackup
    if stackup is not None and type(stackup) is not TorchStackup:
        return None
    if np.geterr()["under"] != "ignore":
        return None

    arrays = (
        ctx.target, ctx.metal, ctx.flat, ctx.wire, ctx.flat_wire,
        ctx.segment_wire_start, ctx.segment_flat_wire_start, ctx.bead_pts,
        ctx.bead_top, ctx.bead_a, ctx.bead_b, ctx.flat_bead_a,
        ctx.flat_bead_b, ctx.flat_bead_top, ctx.flat_bead_lay, ctx.env,
    )
    for value in arrays:
        array = np.asarray(value)
        if array.size and (
                not np.all(np.isfinite(array))
                or float(np.max(np.abs(array))) > _PREFILTER_MAX_COORD_MM):
            return None

    def bounded(value) -> bool:
        return bool(np.isfinite(value)) and abs(float(value)) <= _PREFILTER_MAX_COORD_MM

    if not all(bounded(value) for value in (
            ctx.bead_r, ctx.margin_mm, ctx.reach_xy, ctx.reach_lo, ctx.reach_hi)):
        return None

    nozzle_diameter = nozzle_face = nozzle_end = None
    if stackup is not None:
        nozzle_diameter = stackup.nozzle_diameter_mm
        nozzle_face = stackup.nozzle_face_z_mm
        nozzle_end = stackup.nozzle_body_end_z_mm
        stack_values = (
            None if nozzle_diameter is None else nozzle_diameter / 2,
            nozzle_face,
            nozzle_end,
        )
        if any(value is not None and not bounded(value) for value in stack_values):
            return None

    env = np.asarray(ctx.env)
    if env.ndim != 2 or env.shape[1:] != (3,) or len(env) < 1:
        return None

    if ctx.st is None:
        R = np.eye(3)
    else:
        R, t = np.asarray(ctx.st[0]), np.asarray(ctx.st[1])
        if R.shape != (3, 3) or t.shape != (3,):
            return None
        if (not np.all(np.isfinite(R)) or not np.all(np.isfinite(t))
                or float(np.max(np.abs(t))) > _PREFILTER_MAX_COORD_MM):
            return None
    ortho_error = float(np.max(np.abs(R @ R.T - np.eye(3))))
    if not np.isfinite(ortho_error) or ortho_error > _PREFILTER_MAX_ORTHO_ERROR:
        return None

    eps = float(_PREFILTER_EPS_MM)
    pad = float(ctx.bead_r + ctx.margin_mm)
    r_tip = max(0.0, pad) + eps


    shapes: list[tuple[float, float, float]] = []
    for axial, tube, lateral in env:
        axial, tube, lateral = float(axial), float(tube), float(lateral)
        lo = max(axial - tube - pad, float(ctx.reach_lo))
        hi = min(axial + tube + pad, float(ctx.reach_hi))
        radius = min(max(lateral + tube + pad, 0.0), float(ctx.reach_xy))
        if lo <= hi and radius >= 0.0:
            shapes.append((lo, hi, radius))
    if (stackup is not None and nozzle_face is not None and nozzle_end is not None
            and nozzle_diameter is not None):
        lo, hi = float(ctx.reach_lo), float(ctx.reach_hi)
        radius = min(
            max(float(nozzle_diameter) / 2 + pad, 0.0), float(ctx.reach_xy))
        if lo <= hi and radius >= 0.0:
            shapes.append((lo, hi, radius))

    shapes.sort(key=lambda shape: (shape[0], shape[1], shape[2]))

    def cost(shape) -> float:
        lo, hi, radius = shape
        return (hi - lo + 1.0) * (radius + 1.0) ** 2

    while len(shapes) > _PREFILTER_MAX_BANDS:
        choices = []
        for j in range(len(shapes) - 1):
            left, right = shapes[j], shapes[j + 1]
            merged = (
                min(left[0], right[0]),
                max(left[1], right[1]),
                max(left[2], right[2]),
            )
            choices.append((cost(merged) - cost(left) - cost(right), j, merged))
        _, at, merged = min(choices, key=lambda item: (item[0], item[1]))
        shapes[at:at + 2] = [merged]

    bands = (np.asarray(shapes, dtype=float).reshape(-1, 3)
             if shapes else np.empty((0, 3), dtype=float))
    H = np.array([np.hypot(R[0, k], R[1, k]) for k in range(3)], dtype=float)
    Rz = R[2, :].copy()
    axis_lo = np.minimum(ctx.bead_a, ctx.bead_b)
    axis_hi = np.maximum(ctx.bead_a, ctx.bead_b)
    return types.SimpleNamespace(
        eps=eps, r_tip=r_tip, bands=bands, H=H, Rz=Rz,
        axis_lo=axis_lo, axis_hi=axis_hi, flat_top=ctx.flat_bead_top,
        margin=float(ctx.margin_mm))


def _prefilter_boxes(geom, ctx: _CheckContext, i: int):
    p, q = ctx.target[i - 1], ctx.target[i]
    s_lo, s_hi = np.minimum(p, q), np.maximum(p, q)
    tip_lo = s_lo[:2] - geom.r_tip
    tip_hi = s_hi[:2] + geom.r_tip
    tip_limit = (
        min(float(ctx.segment_flat_wire_start[i][2]),
            float(ctx.flat_wire[i][2]))
        - geom.margin - geom.eps)
    tip = (tip_lo, tip_hi, tip_limit)
    bands = []
    for dz_lo, dz_hi, radius in geom.bands:
        v1, v2 = dz_lo * geom.Rz, dz_hi * geom.Rz
        h = radius * geom.H
        lo3 = s_lo + np.minimum(v1, v2) - h - geom.eps
        hi3 = s_hi + np.maximum(v1, v2) + h + geom.eps
        bands.append((lo3, hi3))
    return tip, bands


def _prefilter_relevant(
    geom, ctx: _CheckContext, i: int, ids: np.ndarray,
) -> np.ndarray:
    tip, bands = _prefilter_boxes(geom, ctx, i)
    tip_lo, tip_hi, tip_limit = tip
    A, Bh = geom.axis_lo[ids], geom.axis_hi[ids]
    relevant = (
        (A[:, 0] <= tip_hi[0])
        & (Bh[:, 0] >= tip_lo[0])
        & (A[:, 1] <= tip_hi[1])
        & (Bh[:, 1] >= tip_lo[1])
        & (geom.flat_top[ids] >= tip_limit)
    )
    for lo3, hi3 in bands:
        relevant |= np.all((A <= hi3) & (Bh >= lo3), axis=1)
    return relevant


class _BeadGrid:
    def __init__(self, geom):
        band_radius = (
            float(np.min(geom.bands[:, 2])) if len(geom.bands) else geom.r_tip)
        self.cxy = max(1.0, geom.r_tip, band_radius)
        self.cz = max(1.0, geom.r_tip)
        self.cells: dict[tuple[int, int, int], list[int]] = {}
        self.big: list[int] = []
        self.zmax = float("-inf")
        self._flat_top = geom.flat_top

    def add(self, b: int, lo3: np.ndarray, hi3: np.ndarray) -> None:
        lo_z = min(float(lo3[2]), float(self._flat_top[b]))
        hi_z = max(float(hi3[2]), float(self._flat_top[b]))
        self.zmax = max(self.zmax, hi_z)
        ix0, ix1 = (
            math.floor(float(lo3[0]) / self.cxy),
            math.floor(float(hi3[0]) / self.cxy),
        )
        iy0, iy1 = (
            math.floor(float(lo3[1]) / self.cxy),
            math.floor(float(hi3[1]) / self.cxy),
        )
        iz0, iz1 = math.floor(lo_z / self.cz), math.floor(hi_z / self.cz)
        cell_count = (ix1 - ix0 + 1) * (iy1 - iy0 + 1) * (iz1 - iz0 + 1)
        if cell_count > _PREFILTER_MAX_CELLS_PER_BEAD:
            self.big.append(b)
            return
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                for iz in range(iz0, iz1 + 1):
                    self.cells.setdefault((ix, iy, iz), []).append(b)

    def query(self, lo3, hi3) -> list[int] | None:
        hi_z = min(float(hi3[2]), self.zmax)
        lo_z = float(lo3[2])
        if lo_z > hi_z:
            return []
        ix0, ix1 = (
            math.floor(float(lo3[0]) / self.cxy),
            math.floor(float(hi3[0]) / self.cxy),
        )
        iy0, iy1 = (
            math.floor(float(lo3[1]) / self.cxy),
            math.floor(float(hi3[1]) / self.cxy),
        )
        iz0, iz1 = math.floor(lo_z / self.cz), math.floor(hi_z / self.cz)
        cell_count = (ix1 - ix0 + 1) * (iy1 - iy0 + 1) * (iz1 - iz0 + 1)
        if cell_count > _PREFILTER_MAX_QUERY_CELLS:
            return None
        found = list(self.big)
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                for iz in range(iz0, iz1 + 1):
                    found.extend(self.cells.get((ix, iy, iz), ()))
        return found


def _build_prefilter(
    ctx: _CheckContext,
) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:


    under_mode = np.geterr()["under"]
    with np.errstate(all="ignore"):
        if under_mode != "ignore":
            return None
        geom = _prefilter_geometry(ctx)
        if geom is None:
            return None

        n, bead_total = len(ctx.target), len(ctx.bead_line)
        counts = np.diff(ctx.bead_point_start)
        offsets = np.empty(n + 1, dtype=np.int64)
        points = np.zeros(n, dtype=np.int64)
        output = []
        output_count = 0
        grid = _BeadGrid(geom)

        for i in range(n):
            offsets[i] = output_count
            prefix = int(ctx.bead_prefix[i])
            if i > 0 and prefix > 0:
                tip, bands = _prefilter_boxes(geom, ctx, i)
                tip_lo, tip_hi, tip_limit = tip
                query_boxes = [(
                    np.array([tip_lo[0], tip_lo[1], tip_limit], dtype=float),
                    np.array([tip_hi[0], tip_hi[1], np.inf], dtype=float),
                )]
                query_boxes.extend(bands)
                gathered = []
                use_prefix = False
                for lo3, hi3 in query_boxes:
                    found = grid.query(lo3, hi3)
                    if found is None:
                        use_prefix = True
                        break
                    gathered.extend(found)
                if use_prefix:
                    ids = np.arange(prefix, dtype=np.int64)
                else:
                    gathered.extend(grid.big)
                    ids = np.unique(np.asarray(gathered, dtype=np.int64))
                    ids = ids[ids < prefix]
                keep = ids[_prefilter_relevant(geom, ctx, i, ids)]
                kept = np.asarray(keep, dtype=np.int32)
                output.append(kept)
                output_count += len(kept)
                points[i] = int(counts[keep].sum())

            next_prefix = (
                int(ctx.bead_prefix[i + 1]) if i + 1 < n else bead_total)
            for b in range(prefix, next_prefix):
                grid.add(b, geom.axis_lo[b], geom.axis_hi[b])

        offsets[n] = output_count
        beads = (np.concatenate(output) if output
                 else np.empty(0, dtype=np.int32))
        return offsets, beads, points


def _check_move(ctx: _CheckContext, i: int) -> list[Violation]:
    target = ctx.target[i]
    if i == 0:
        return [replace(v, move_index=i, gcode_line=ctx.line_no[i])
                for v in check_point(target, ctx.torch, ctx.scene, ctx.margin_mm,
                                     ctx.contact_ok, ctx.station_transform,
                                     wire_drop_mm=ctx.wire_drop[i])]

    prev = ctx.target[i - 1]
    t = _sample_params(prev, target, ctx.sample_mm)
    samples = prev[None, :] + t[:, None] * (target - prev)[None, :]
    flat_prev, flat_target = ctx.flat[i - 1], ctx.flat[i]
    flat_samples = flat_prev[None, :] + t[:, None] * (flat_target - flat_prev)[None, :]
    segment_flat_wire_prev = ctx.segment_flat_wire_start[i]
    flat_wire_target = ctx.flat_wire[i]
    flat_wire_samples = (segment_flat_wire_prev[None, :] + t[:, None]
                         * (flat_wire_target - segment_flat_wire_prev)[None, :])
    samples_w = samples if ctx.st is None else samples @ ctx.st[0].T + ctx.st[1]
    segment_wire_prev = ctx.segment_wire_start[i]
    wire_target = ctx.wire[i]
    wire_samples = (segment_wire_prev[None, :] + t[:, None]
                    * (wire_target - segment_wire_prev)[None, :])
    wire_w = wire_samples if ctx.st is None else wire_samples @ ctx.st[0].T + ctx.st[1]
    violations: list[Violation] = []

    prefix_points = int(ctx.point_prefix[i])
    point_count = prefix_points
    bead_count = int(ctx.bead_prefix[i])
    sel = None
    if ctx.prefilter_offsets is not None:
        sel = ctx.prefilter_beads[
            ctx.prefilter_offsets[i]:ctx.prefilter_offsets[i + 1]]
        starts = ctx.bead_point_start[sel]
        counts = ctx.bead_point_start[sel + 1] - starts
        point_count = int(counts.sum())
    if point_count:
        if sel is None:
            pts = ctx.bead_pts[:point_count]
            owner = ctx.bead_owner[:point_count]
            bead_a = ctx.bead_a[:bead_count]
            bead_b = ctx.bead_b[:bead_count]
            bead_top = ctx.bead_top[:bead_count]
            flat_bead_a = ctx.flat_bead_a[:bead_count]
            flat_bead_b = ctx.flat_bead_b[:bead_count]
            flat_bead_top = ctx.flat_bead_top[:bead_count]
            flat_bead_lay = ctx.flat_bead_lay[:bead_count]
        else:


            owner = np.repeat(np.arange(len(sel)), counts)
            index = (
                np.repeat(starts - (np.cumsum(counts) - counts), counts)
                + np.arange(point_count))
            pts = ctx.bead_pts[index]
            bead_a = ctx.bead_a[sel]
            bead_b = ctx.bead_b[sel]
            bead_top = ctx.bead_top[sel]
            flat_bead_a = ctx.flat_bead_a[sel]
            flat_bead_b = ctx.flat_bead_b[sel]
            flat_bead_top = ctx.flat_bead_top[sel]
            flat_bead_lay = ctx.flat_bead_lay[sel]

        if ctx.st is None:
            pts_w = pts
            ceiling = bead_top
            floor = np.minimum(bead_a[:, 2], bead_b[:, 2]) - ctx.bead_height_mm / 2
        else:


            rot, shift = ctx.st[0], ctx.st[1]
            if sel is None:
                pts_w = pts @ rot.T + shift
                aa_w = bead_a @ rot.T + shift
                bb_w = bead_b @ rot.T + shift
            else:
                pts_w = (ctx.bead_pts[:prefix_points] @ rot.T)[index] + shift
                aa_w = (ctx.bead_a[:bead_count] @ rot.T)[sel] + shift
                bb_w = (ctx.bead_b[:bead_count] @ rot.T)[sel] + shift
            extent = (ctx.bead_r * np.linalg.norm(ctx.st[0][2, :2])
                      + ctx.bead_height_mm / 2 * abs(ctx.st[0][2, 2]))
            ceiling = np.maximum(aa_w[:, 2], bb_w[:, 2]) + extent
            floor = np.minimum(aa_w[:, 2], bb_w[:, 2]) - extent
        dx = pts_w[None, :, 0] - samples_w[:, None, 0]
        dy = pts_w[None, :, 1] - samples_w[:, None, 1]
        rho = np.hypot(dx, dy)
        dz = pts_w[None, :, 2] - samples_w[:, None, 2]

        seg = _point_segment_dist(flat_samples, flat_bead_a, flat_bead_b)
        near = seg < ctx.exclusion_mm
        tip_height = flat_wire_samples[:, None, 2] - flat_bead_top[None, :]
        vertical = np.linalg.norm(target[:2] - prev[:2]) < 1e-6
        in_zone = weld_zone(near, flat_samples[:, 2], float(flat_prev[2]),
                            flat_bead_top, flat_bead_lay[:, 0], flat_bead_lay[:, 1])
        in_zone &= bool(ctx.deposit[i] or vertical)
        if ctx.wire_contacts is not None and ctx.wire_contacts.first_move <= i <= ctx.wire_contacts.last_move:


            in_zone = np.zeros_like(in_zone)
        excluded = in_zone[:, owner]

        footprint = _point_segment_dist(samples[:, :2], bead_a[:, :2], bead_b[:, :2])
        tip_d = np.maximum(footprint - ctx.bead_r, tip_height)
        tip_d = np.where(in_zone, np.inf, tip_d)
        if ctx.wire_contacts is not None:
            leg = next((item for item in ctx.wire_contacts.legs if item.move_index == i), None)
            if leg is not None:
                bead_id = int(ctx.bead_prefix[leg.bead_move_index])
                local = bead_id if sel is None else next((n for n, value in enumerate(sel) if value == bead_id), None)
                if local is not None and local < tip_d.shape[1]:


                    allowed = tip_d[:, local] >= -2.0 - _CLEARANCE_EPS_MM
                    tip_d[allowed, local] = np.inf
        m, b = np.unravel_index(int(np.argmin(tip_d)), tip_d.shape)
        bead_hit = (float(tip_d[m, b]), int(m), int(b))

        cand = np.nonzero(
            ~excluded
            & (rho <= ctx.reach_xy)
            & (dz >= ctx.reach_lo)
            & (dz <= ctx.reach_hi)
        )
        if cand[0].size:
            rho_c, dz_c = rho[cand], dz[cand]
            if ctx.torch.stackup is not None:
                tcp_z = samples_w[cand[0], 2]
                dbest = ctx.torch.stackup.bead_clearance(
                    rho_c, dz_c, ctx.env, ctx.bead_r,
                    floor[owner[cand[1]]] - tcp_z,
                    ceiling[owner[cand[1]]] - tcp_z,
                )
            else:
                dbest = np.full(rho_c.shape, np.inf)
                for axial, tube_r, lat in ctx.env:
                    d = np.hypot(rho_c - lat, dz_c - axial) - tube_r - ctx.bead_r
                    vertical_gap = (samples_w[cand[0], 2] + axial - tube_r
                                    - ceiling[owner[cand[1]]])
                    d = np.maximum(d, vertical_gap)
                    np.minimum(dbest, d, out=dbest)
            k = int(np.argmin(dbest))
            if dbest[k] < bead_hit[0]:
                m, p = int(cand[0][k]), int(cand[1][k])
                bead_hit = (float(dbest[k]), m, int(owner[p]))
        clearance, m, b = bead_hit
        if clearance < ctx.margin_mm:
            violations.append(Violation(
                move_index=i, gcode_line=ctx.line_no[i],
                point=tuple(float(c) for c in np.round(samples[m], 2)),
                obstacle=f"bead(line {ctx.bead_line[b if sel is None else int(sel[b])]})",
                clearance_mm=clearance,
                bead_move_index=int(np.searchsorted(
                    ctx.bead_prefix, b if sel is None else int(sel[b]), side="right")) - 1))

    worst_by_obstacle: dict[str, tuple[np.ndarray, float]] = {}

    def note(name: str, point: np.ndarray, distance: float) -> None:
        previous = worst_by_obstacle.get(name)
        if previous is None or distance < previous[1]:
            worst_by_obstacle[name] = (point, distance)

    for name, bmin, bmax in ctx.scene.boxes:
        if name not in ctx.contact_ok:
            continue
        tip = wire_samples if ctx.st is None or name in ctx.part_fixed else wire_w
        d = _work_surface_dist(tip, bmin, bmax)
        m = int(np.argmin(d))
        if d[m] < ctx.margin_mm:
            note(name, samples[m], float(d[m]))

    for substrate in ctx.scene.substrates:
        if substrate.name in ctx.contact_ok:
            tip = (wire_samples if ctx.st is None or substrate.name in ctx.part_fixed
                   else wire_w)
            d = substrate.distance(tip, contact=True)
            m = int(np.argmin(d))
            if d[m] < ctx.margin_mm:
                note(substrate.name, samples[m], float(d[m]))

    if ctx.solid_names:
        count = len(samples)
        sphere_lift = np.zeros((len(ctx.spheres), 3))
        sphere_lift[:, 2] = ctx.spheres[:, 0]
        if ctx.st is None:
            centers_all = np.broadcast_to(
                (samples[None, :, :] + sphere_lift[:, None, :])[:, None],
                (len(ctx.spheres), len(ctx.solid_names), count, 3))
        else:
            leaning = (samples[None, :, :]
                       + (ctx.spheres[:, 0, None] * ctx.st[2][None, :])[:, None, :])
            upright = samples_w[None, :, :] + sphere_lift[:, None, :]
            centers_all = np.where(ctx.solid_part_fixed[None, :, None, None],
                                   leaning[:, None], upright[:, None])
        box_at = np.empty((len(ctx.spheres), len(ctx.solid_names)), int)
        box_d = np.empty((len(ctx.spheres), len(ctx.solid_names)))
        step = max(1, _BOX_BLOCK // (len(ctx.solid_names) * count))
        for k0 in range(0, len(ctx.spheres), step):
            d = (_box_dist_many(centers_all[k0:k0 + step], ctx.solid_min, ctx.solid_max)
                 - ctx.spheres[k0:k0 + step, 1, None, None])
            at = d.argmin(axis=2)
            box_at[k0:k0 + step] = at
            box_d[k0:k0 + step] = np.take_along_axis(
                d, at[:, :, None], axis=2)[:, :, 0]
        box_hit = box_d < ctx.margin_mm

    for k, (zoff, radius) in enumerate(ctx.spheres):
        if ctx.st is None:
            centers = centers_w = samples + np.array([0.0, 0.0, zoff])
        else:
            centers = samples + zoff * ctx.st[2]
            centers_w = samples_w + np.array([0.0, 0.0, zoff])
        if ctx.solid_names:
            for j in np.flatnonzero(box_hit[k]):
                note(ctx.solid_names[j], samples[int(box_at[k, j])], float(box_d[k, j]))
        for name, p0, p1, radius0 in ctx.scene.capsules:
            center = centers if name in ctx.part_fixed else centers_w
            d = _point_segment_dist(center, p0[None], p1[None])[:, 0] - radius0 - radius
            m = int(np.argmin(d))
            if d[m] < ctx.margin_mm:
                note(name, samples[m], float(d[m]))
        for substrate in ctx.scene.substrates:
            if substrate.name not in ctx.contact_ok:
                center = centers if substrate.name in ctx.part_fixed else centers_w
                d = substrate.distance(center) - radius
                m = int(np.argmin(d))
                if d[m] < ctx.margin_mm:
                    note(substrate.name, samples[m], float(d[m]))

    for name, (point, distance) in sorted(
            worst_by_obstacle.items(), key=lambda item: item[1][1]):
        violations.append(Violation(
            move_index=i, gcode_line=ctx.line_no[i],
            point=tuple(float(c) for c in np.round(point, 2)), obstacle=name,
            clearance_mm=float(distance)))
    return violations


def _serial_check(ctx: _CheckContext) -> list[Violation]:
    return [violation for i in range(len(ctx.target)) for violation in _check_move(ctx, i)]


def _decode_worker_context(digest: bytes, payload: bytes):
    cached = _WORKER_CONTEXTS.get(digest)
    if cached is not None:
        _WORKER_CONTEXTS.move_to_end(digest)
        return cached, True
    if hashlib.sha256(payload).digest() != digest:
        raise ValueError("clearance worker context digest mismatch")
    ctx = pickle.loads(payload)
    ctx.st = _station_frame(ctx.station_transform)
    _WORKER_CONTEXTS[digest] = ctx
    while len(_WORKER_CONTEXTS) > _WORKER_CONTEXT_CACHE_ENTRIES:
        _WORKER_CONTEXTS.popitem(last=False)
    return ctx, False


def _worker_chunk(digest: bytes, payload: bytes, start: int, stop: int):
    ctx, cache_hit = _decode_worker_context(digest, payload)
    with np.errstate(**ctx.numpy_err):
        probe = (None if ctx.st is None else ctx.st[0].strides,
                 tuple(sorted(np.geterr().items())))
        result = [violation for i in range(start, stop)
                  for violation in _check_move(ctx, i)]
    return start, result, cache_hit, _worker_module_state(), probe


def _process_memory_bytes() -> tuple[int, int]:

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("faults", wintypes.DWORD),
                ("peak", ctypes.c_size_t), ("current", ctypes.c_size_t),
                ("quota_peak_paged", ctypes.c_size_t),
                ("quota_paged", ctypes.c_size_t),
                ("quota_peak_nonpaged", ctypes.c_size_t),
                ("quota_nonpaged", ctypes.c_size_t),
                ("pagefile", ctypes.c_size_t), ("peak_pagefile", ctypes.c_size_t),
            ]
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        get_current = ctypes.windll.kernel32.GetCurrentProcess
        get_current.restype = wintypes.HANDLE
        get_memory = ctypes.windll.psapi.GetProcessMemoryInfo
        get_memory.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        get_memory.restype = wintypes.BOOL
        if not get_memory(get_current(), ctypes.byref(counters), counters.cb):
            raise OSError("GetProcessMemoryInfo failed")
        return int(counters.current), int(counters.peak)
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform != "darwin":
        peak *= 1024
    try:
        pages = int(Path("/proc/self/statm").read_text(encoding="ascii").split()[1])
        current = pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError, AttributeError):
        current = peak
    return int(current), int(peak)


def _measure_worker_chunk(digest: bytes, payload: bytes, start: int, stop: int):
    ctx, _ = _decode_worker_context(digest, payload)
    with np.errstate(**ctx.numpy_err):
        result = [violation for i in range(start, stop)
                  for violation in _check_move(ctx, i)]
    return len(result), _process_memory_bytes()


def _balanced_chunks(work: np.ndarray, count: int) -> list[tuple[int, int]]:
    size = len(work)
    if not size:
        return []
    count = max(1, min(size, count))
    cumulative = np.cumsum(work, dtype=np.float64)
    total = float(cumulative[-1])
    boundaries = [0]
    for part in range(1, count):
        wanted = total * part / count
        at = int(np.searchsorted(cumulative, wanted, side="right")) + 1
        at = max(boundaries[-1] + 1, min(at, size - (count - part)))
        boundaries.append(at)
    boundaries.append(size)
    return list(zip(boundaries, boundaries[1:]))


def _parallel_check(ctx: _CheckContext, requested: int | None) -> list[Violation]:
    global _LAST_WORKER_CONTEXT_PROBE
    pool, pool_size, slots = _get_pool()
    if pool is None:
        _stat("serial_checks")
        return _serial_check(ctx)
    pending = {}
    try:
        if not _parallel_code_current():
            _stat("serial_checks")
            return _serial_check(ctx)
        cap = pool_size if requested is None else min(requested, pool_size)
        chunks = _balanced_chunks(ctx.work, cap * _PARALLEL_CHUNKS_PER_WORKER)
        payload = pickle.dumps(ctx, protocol=pickle.HIGHEST_PROTOCOL)
        digest = hashlib.sha256(payload).digest()
        with _STATE_LOCK:
            _STATS["last_context_bytes"] = len(payload)

        waiting = iter(chunks)
        completed = {}

        def submit(start, stop):
            token = _next_chunk_token()
            future = pool.submit(
                _run_chunk, _worker_chunk, token, digest, payload, start, stop)
            submitted = time.monotonic()
            started = submitted if slots is None else None
            pending[future] = [start, stop, token, started, submitted]

        for _ in range(min(cap, len(chunks))):
            submit(*next(waiting))
        poll = min(_CHUNK_START_POLL_S, _PARALLEL_CHUNK_TIMEOUT_S)
        while pending:
            now = time.monotonic()
            if slots is not None:
                active_tokens = set(slots[:])
                for item in pending.values():
                    if item[3] is None and item[2] in active_tokens:
                        item[3] = now
            deadline = min(_chunk_deadline(item) for item in pending.values())
            timeout = max(0.0, min(poll, deadline - now))
            done, _ = futures.wait(
                pending, timeout=timeout, return_when=futures.FIRST_COMPLETED)
            if not done:
                if time.monotonic() >= min(_chunk_deadline(item) for item in pending.values()):
                    raise TimeoutError("clearance worker chunk exceeded its deadline")
                continue
            for future in done:
                expected_start, _, _, _, _ = pending.pop(future)
                start, result, cache_hit, state, probe = future.result()
                if start != expected_start or start in completed:
                    raise RuntimeError("clearance worker returned an unexpected chunk")
                completed[start] = result
                _stat("worker_chunks")
                _stat("worker_context_hits" if cache_hit else "worker_context_misses")
                with _STATE_LOCK:
                    _LAST_WORKER_CONTEXT_PROBE = probe
                if state[0]:
                    _stat("worker_imported_main")
                if state[1]:
                    _stat("worker_imported_server")
                try:
                    next_chunk = next(waiting)
                except StopIteration:
                    continue
                submit(*next_chunk)
        if sorted(completed) != [start for start, _ in chunks]:
            raise RuntimeError("parallel clearance check returned an incomplete result")
        return [violation for start in sorted(completed)
                for violation in completed[start]]
    except Exception:
        for future in pending:
            future.cancel()


        _discard_pool(pool, prompt=True)
        raise


def _chunk_deadline(item) -> float:
    _, _, _, started, submitted = item
    backstop = submitted + _PARALLEL_QUEUE_BACKSTOP * _PARALLEL_CHUNK_TIMEOUT_S
    return backstop if started is None else min(started + _PARALLEL_CHUNK_TIMEOUT_S, backstop)


def _context_can_parallel(ctx: _CheckContext) -> bool:
    if not isinstance(ctx.target, np.ndarray):
        return False
    if ctx.station_transform is not None:
        transform = np.asarray(ctx.station_transform, float)
        if not (transform.flags.c_contiguous or transform.flags.f_contiguous):
            return False
    if np.geterrcall() is not None:
        return False
    return all(mode not in ("call", "log") for mode in ctx.numpy_err.values())


def check(
    toolpath: Toolpath,
    torch: TorchModel | None = None,
    scene: Scene | None = None,
    bead_width_mm: float = 9.0,
    bead_height_mm: float = 3.0,
    margin_mm: float = 3.0,
    exclusion_mm: float = 12.0,
    sample_mm: float = 4.0,
    contact_ok: tuple[str, ...] = (),
    station_transform: np.ndarray | None = None,
    entry_wire_drop_mm: float | None = None,
    entry_wire_through_move: int | None = None,
    *,
    workers: int | None = None,
    wire_contacts: PlannedWireContacts | None = None,
) -> list[Violation]:


    prefilter = _PREFILTER_ENABLED
    if workers is not None and (type(workers) is not int or workers < 1):
        raise ValueError("workers must be None or a positive integer")
    if wire_contacts is not None:
        if not isinstance(wire_contacts, PlannedWireContacts):
            raise ValueError("Wire contact needs an explicit planned-contact contract")
        wire_contacts.validate(toolpath, bead_width_mm, bead_height_mm, margin_mm, station_transform)
        if (torch is None or torch.stackup is None
                or any(torch.stackup.ctwd_mm != leg.exposed_wire_mm for leg in wire_contacts.legs)):
            raise ValueError("Planned wire contact needs the matching cut-wire solid-tool stackup")
        if entry_wire_drop_mm not in (None, 0) or entry_wire_through_move is not None:
            raise ValueError("Planned width contact cannot alter the wire-drop model")

    signature = inspect.signature(check)
    bound = signature.bind(
        toolpath, torch, scene, bead_width_mm, bead_height_mm, margin_mm,
        exclusion_mm, sample_mm, contact_ok, station_transform,
        entry_wire_drop_mm, entry_wire_through_move, workers=workers, wire_contacts=wire_contacts)
    bound.apply_defaults()
    memo_key = _memo_key({**bound.arguments, "_prefilter": prefilter})
    cached = _memo_get(memo_key)
    if cached is not None:
        return cached

    resolved_torch = torch or TorchModel()
    resolved_scene = scene or Scene()
    ctx = _prepare_context(
        toolpath, resolved_torch, resolved_scene, bead_width_mm, bead_height_mm,
        margin_mm, exclusion_mm, sample_mm, contact_ok, station_transform,
        entry_wire_drop_mm, entry_wire_through_move, workers,
        prefilter=prefilter, wire_contacts=wire_contacts)
    work = sum(int(value) for value in ctx.work)
    if (workers == 1 or work < _PARALLEL_WORK_THRESHOLD
            or not _context_can_parallel(ctx)):
        _stat("serial_checks")
        result = _serial_check(ctx)
    else:
        try:
            result = _parallel_check(ctx, workers)
        except Exception as exc:
            _stat("serial_fallbacks")
            _LOG.warning(
                "parallel clearance check failed; rerunning whole check serially: %s", exc)
            result = _serial_check(ctx)
    _memo_put(memo_key, result)
    return result

class ClearanceError(RuntimeError):


    def __init__(self, *args, where=None, obstacle=None, clearance_mm=None,
                 point=None, fraction=None):
        super().__init__(*args)
        self.where = where
        self.obstacle = obstacle
        self.clearance_mm = clearance_mm
        self.point = point
        self.fraction = fraction


class WireHangError(ClearanceError):
    pass


CONTACT_OK = ("work_platter", "bead_test_coupon")


def blocking(
    violations: list[Violation],
    *,
    contact_ok: tuple[str, ...] = CONTACT_OK,
    max_penetration_mm: float = 0.0,
) -> list[Violation]:


    out: list[Violation] = []
    for v in violations:
        forgiving = v.obstacle in contact_ok or v.obstacle.startswith("bead(")
        if not forgiving or v.clearance_mm < -max_penetration_mm:
            out.append(v)
    return out


def same_height_overlaps(
    toolpath: Toolpath,
    *,
    bead_width_mm: float,
    bead_height_mm: float,
    exclusion_mm: float = 12.0,
    sample_mm: float = 4.0,
) -> list[dict]:


    ctx = _prepare_context(toolpath, TorchModel(), Scene(), bead_width_mm, bead_height_mm, 0.0,
                           exclusion_mm, sample_mm, (), None, None, None, prefilter=False)
    moves = toolpath.moves
    run = np.cumsum([m.deposit and not (i and moves[i - 1].deposit) for i, m in enumerate(moves)])
    bead_run = run[[i for i in range(1, len(moves)) if moves[i].deposit]]
    geom, grid = _prefilter_geometry(ctx), None
    if geom is not None:

        geom = types.SimpleNamespace(**{**vars(geom), "bands": np.empty((0, 3))})
        grid = _BeadGrid(geom)
    layers: dict[int, tuple] = {}
    for i in range(1, len(moves)):
        prefix = int(ctx.bead_prefix[i])
        if moves[i].deposit and prefix:
            ids = _overlap_candidates(ctx, geom, grid, i, prefix, bead_run, run[i])
            hit = _overlap_hit(ctx, i, ids) if len(ids) else None
            if hit is not None:
                n, length, depth, axis = layers.get(moves[i].layer, (0, 0.0, 0.0, np.inf))
                layers[moves[i].layer] = (n + 1, length + hit[0], max(depth, hit[1]), min(axis, hit[2]))
        if grid is not None:
            end = int(ctx.bead_prefix[i + 1]) if i + 1 < len(moves) else len(ctx.bead_line)
            for b in range(prefix, end):
                grid.add(b, geom.axis_lo[b], geom.axis_hi[b])
    return [{"layer": layer, "moves": n, "length_mm": length, "depth_mm": depth, "axis_mm": axis}
            for layer, (n, length, depth, axis) in sorted(layers.items())]


def _overlap_candidates(ctx, geom, grid, i, prefix, bead_run, run) -> np.ndarray:

    found = None
    if grid is not None:
        (lo, hi, limit), _ = _prefilter_boxes(geom, ctx, i)
        found = grid.query(np.array([lo[0], lo[1], limit]), np.array([hi[0], hi[1], np.inf]))
    ids = np.arange(prefix) if found is None else np.unique(np.asarray(found, dtype=np.int64))

    tip_floor = min(ctx.segment_flat_wire_start[i][2], ctx.flat_wire[i][2])
    ids = ids[(bead_run[ids] != run) & (ctx.flat_bead_top[ids] - tip_floor > _CLEARANCE_EPS_MM)]
    if grid is not None and len(ids):
        ids = ids[_prefilter_relevant(geom, ctx, i, ids)]
    return ids


def _overlap_hit(ctx: _CheckContext, i: int, sel: np.ndarray) -> tuple[float, float, float] | None:

    prev, target = ctx.target[i - 1], ctx.target[i]
    t = _sample_params(prev, target, ctx.sample_mm)
    samples = prev[None, :] + t[:, None] * (target - prev)[None, :]
    footprint = _point_segment_dist(samples[:, :2], ctx.bead_a[sel, :2], ctx.bead_b[sel, :2])
    if not (footprint < ctx.bead_r - _CLEARANCE_EPS_MM).any():
        return None
    flat_prev, flat_target = ctx.flat[i - 1], ctx.flat[i]
    flat = flat_prev[None, :] + t[:, None] * (flat_target - flat_prev)[None, :]
    start = ctx.segment_flat_wire_start[i]
    tip_z = start[2] + t * (ctx.flat_wire[i][2] - start[2])
    top, lay = ctx.flat_bead_top[sel], ctx.flat_bead_lay[sel]
    near = _point_segment_dist(flat, ctx.flat_bead_a[sel], ctx.flat_bead_b[sel]) < ctx.exclusion_mm
    forgiven = weld_zone(near, flat[:, 2], float(flat_prev[2]), top, lay[:, 0], lay[:, 1])
    depth = -np.maximum(footprint - ctx.bead_r, tip_z[:, None] - top[None, :])
    inside = forgiven & (depth > _CLEARANCE_EPS_MM)
    if not inside.any():
        return None
    covered = inside.any(axis=1).astype(float)
    length = float(np.linalg.norm(target - prev)) * float(np.mean(covered[1:] + covered[:-1])) / 2
    return length, float(depth[inside].max()), float(footprint[inside].min())


def check_point(
    point: tuple[float, float, float] | np.ndarray,
    torch: TorchModel,
    scene: Scene,
    margin_mm: float = 3.0,
    contact_ok: tuple[str, ...] = (),
    station_transform: np.ndarray | None = None,
    *,
    wire_drop_mm: float = 0.0,
) -> list[Violation]:


    p = np.asarray(point, float).reshape(1, 3)
    st = _station_frame(station_transform)
    part_fixed = _part_fixed_names(scene) if st is not None else frozenset()
    p_w = p if st is None else p @ st[0].T + st[1]
    wire, wire_w = p, p_w
    if wire_drop_mm:
        wire = p - np.array([0.0, 0.0, wire_drop_mm])
        wire_w = wire if st is None else wire @ st[0].T + st[1]
    out: list[Violation] = []
    for name, bmin, bmax in scene.boxes:
        if name not in contact_ok:
            continue
        tip = wire if st is None or name in part_fixed else wire_w
        d = float(_work_surface_dist(tip, bmin, bmax)[0])
        if d < margin_mm:
            out.append(Violation(-1, -1, tuple(float(c) for c in p[0]), name, d))
    for substrate in scene.substrates:
        if substrate.name in contact_ok:
            tip = wire if st is None or substrate.name in part_fixed else wire_w
            d = float(substrate.distance(tip, contact=True)[0])
            if d < margin_mm:
                out.append(Violation(-1, -1, tuple(float(c) for c in p[0]), substrate.name, d))
    for zoff, radius in torch.spheres():
        if st is None:
            centers = centers_w = p + np.array([0.0, 0.0, zoff])
        else:
            centers = p + zoff * st[2]
            centers_w = p_w + np.array([0.0, 0.0, zoff])
        for name, bmin, bmax in scene.boxes:
            if name in contact_ok:
                continue
            c = centers if name in part_fixed else centers_w
            d = float(_point_box_dist(c, bmin, bmax)[0]) - radius
            if d < margin_mm:
                out.append(Violation(-1, -1, tuple(float(c) for c in p[0]), name, d))
        for name, p0, p1, r in scene.capsules:
            c = centers if name in part_fixed else centers_w
            d = float(_point_segment_dist(c, p0[None], p1[None])[0, 0]) - r - radius
            if d < margin_mm:
                out.append(Violation(-1, -1, tuple(float(c) for c in p[0]), name, d))
        for substrate in scene.substrates:
            if substrate.name not in contact_ok:
                c = centers if substrate.name in part_fixed else centers_w
                d = float(substrate.distance(c)[0]) - radius
                if d < margin_mm:
                    out.append(Violation(-1, -1, tuple(float(c) for c in p[0]), substrate.name, d))
    return out


SWEEP_MAX_STEP_DEG = 1.0
_SWEEP_MAX_SAMPLES = 100_000


def _sweep_samples(q_from, q_to, torch: TorchModel, pose, max_step_deg: float):


    q0, q1 = np.asarray(q_from, float), np.asarray(q_to, float)
    if q0.ndim != 1 or q0.shape != q1.shape:
        raise ValueError("q_from and q_to must be joint vectors of the same length")
    if not (np.all(np.isfinite(q0)) and np.all(np.isfinite(q1))):
        raise ValueError("a joint move needs finite joint angles")
    if not (math.isfinite(max_step_deg) and max_step_deg > 0):
        raise ValueError(f"max_step_deg must be finite and positive, got {max_step_deg!r}")
    spheres = torch.spheres()
    reach = float(spheres[:, 1].min())
    count = max(1, math.ceil(float(np.abs(q1 - q0).max()) / max_step_deg))
    while True:
        fractions = np.linspace(0.0, 1.0, count + 1)
        tcp, axis = (np.asarray(v, float) for v in pose(q0 + fractions[:, None] * (q1 - q0)))
        if (tcp.shape != (count + 1, 3) or axis.shape != tcp.shape
                or not np.all(np.isfinite(tcp)) or not np.all(np.isfinite(axis))):
            raise ValueError("pose(qs) must map an (N, 6) stack to finite (N, 3) TCPs and axes")
        axis = axis / np.linalg.norm(axis, axis=1, keepdims=True)
        points = np.concatenate(
            [tcp[:, None], tcp[:, None] + spheres[None, :, 0, None] * axis[:, None]], axis=1)
        moved = float(np.linalg.norm(np.diff(points, axis=0), axis=2).max())
        if moved <= reach:
            return fractions, tcp, axis
        count = math.ceil(count * moved / reach) + 1
        if count > _SWEEP_MAX_SAMPLES:
            raise ValueError(f"a joint move needing over {_SWEEP_MAX_SAMPLES} samples "
                             "means pose(q) is not continuous")


def sweep_check(
    q_from,
    q_to,
    scene: Scene,
    torch: TorchModel,
    *,
    pose,
    margin_mm: float = 3.0,
    contact_ok: tuple[str, ...] = (),
    station_transform: np.ndarray | None = None,
    max_step_deg: float = SWEEP_MAX_STEP_DEG,
    wire_drop_mm: float = 0.0,
) -> list[SweepViolation]:


    fractions, tcp_w, axis_w = _sweep_samples(q_from, q_to, torch, pose, max_step_deg)
    spheres = torch.spheres()

    def lay(tcp, axis):
        return (tcp[:, None] + spheres[None, :, 0, None] * axis[:, None]).reshape(-1, 3)

    st = _station_frame(station_transform)
    part_fixed = _part_fixed_names(scene) if st is not None else frozenset()


    tcp_p, axis_p = (tcp_w, axis_w) if st is None else ((tcp_w - st[1]) @ st[0], axis_w @ st[0])
    tip_p, body_p = tcp_p - wire_drop_mm * axis_p, lay(tcp_p, axis_p)
    tip_w, body_w = ((tip_p, body_p) if st is None
                     else (tcp_w - wire_drop_mm * axis_w, lay(tcp_w, axis_w)))

    def turns(name):
        return st is None or name in part_fixed


    reach = float(spheres[:, 1].max()) + margin_mm
    bounds_p = (body_p.min(axis=0), body_p.max(axis=0))
    bounds_w = bounds_p if st is None else (body_w.min(axis=0), body_w.max(axis=0))

    def out_of_reach(name, bmin, bmax):
        lo, hi = bounds_p if turns(name) else bounds_w
        return float(np.linalg.norm(np.maximum(np.maximum(bmin - hi, lo - bmax), 0.0))) >= reach

    def per_sample(distances):
        return (distances.reshape(len(fractions), -1) - spheres[None, :, 1]).min(axis=1)

    worst: dict[str, tuple[float, int]] = {}

    def note(name, distances):
        k = int(np.argmin(distances))
        if distances[k] < margin_mm and (name not in worst or distances[k] < worst[name][0]):
            worst[name] = (float(distances[k]), k)

    for name, bmin, bmax in scene.boxes:
        if name in contact_ok:
            note(name, _work_surface_dist(tip_p if turns(name) else tip_w, bmin, bmax))
        elif not out_of_reach(name, bmin, bmax):
            note(name, per_sample(_point_box_dist(body_p if turns(name) else body_w, bmin, bmax)))
    for name, p0, p1, radius in scene.capsules:
        body = body_p if turns(name) else body_w
        note(name, per_sample(_point_segment_dist(body, p0[None], p1[None])[:, 0]) - radius)
    for substrate in scene.substrates:
        name = substrate.name
        if name in contact_ok:
            note(name, substrate.distance(tip_p if turns(name) else tip_w, contact=True))
        else:
            note(name, per_sample(substrate.distance(body_p if turns(name) else body_w)))
    return [SweepViolation(-1, -1, tuple(float(c) for c in np.round(tcp_p[k], 2)), name,
                           distance, fraction=float(fractions[k]))
            for name, (distance, k) in sorted(worst.items(), key=lambda item: item[1][0])]


def plot(
    toolpath: Toolpath,
    violations: list[Violation],
    path: str | Path,
) -> Path:


    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import cm

    fig = plt.figure(figsize=(9, 7))
    ax = fig.add_subplot(projection="3d")
    n_layers = max(1, len(toolpath.layers()))
    prev = None
    for move in toolpath.moves:
        if prev is not None:
            xs, ys, zs = zip(prev, move.target)
            if move.deposit:
                color = cm.viridis(move.layer / n_layers)
                ax.plot(xs, ys, zs, color=color, linewidth=2)
            else:
                ax.plot(xs, ys, zs, color="0.6", linewidth=0.8, linestyle="--")
        prev = move.target
    if violations:
        vx, vy, vz = zip(*(v.point for v in violations))
        ax.scatter(vx, vy, vz, color="red", marker="x", s=80, linewidths=2, label="violation")
        ax.legend()
    (x0, x1), (y0, y1), (z0, z1) = toolpath.bbox()
    ax.set_box_aspect((max(x1 - x0, 1), max(y1 - y0, 1), max(z1 - z0, 1)))
    ax.set_xlabel("X mm")
    ax.set_ylabel("Y mm")
    ax.set_zlabel("Z mm")
    title = "clean" if not violations else f"{len(violations)} clearance violation(s)"
    ax.set_title(f"waam-pipeline clearance check: {title}")
    out = Path(path)
    fig.savefig(out, dpi=130, bbox_inches="tight")
    plt.close(fig)
    return out


def point_guard(torch: TorchModel | None, scene: Scene | None,
                margin_mm: float = DEFAULT_MARGIN_MM,
                station_transform: np.ndarray | None = None,
                *, contact_ok: tuple[str, ...] = CONTACT_OK):


    if scene is None or torch is None:
        return None

    def guard(xyz, where: str, wire_drop_mm: float = 0.0) -> None:
        def hits_at(drop):
            return blocking(check_point(xyz, torch, scene, margin_mm,
                                        contact_ok=contact_ok,
                                        station_transform=station_transform,
                                        wire_drop_mm=drop),
                            contact_ok=contact_ok)

        hits = hits_at(0.0)
        if not hits and wire_drop_mm:
            hits = hits_at(wire_drop_mm)
            if hits:
                w = min(hits, key=lambda v: v.clearance_mm)
                raise WireHangError(
                    f"{where}: a wire hanging {wire_drop_mm:.2f} mm longer than the default "
                    f"comes {w.clearance_mm:.1f} mm to {w.obstacle}. Cut the wire (run "
                    "CLEAN_R1) before this job, or raise Lift when moving")
        if hits:
            w = min(hits, key=lambda v: v.clearance_mm)
            raise ClearanceError(
                f"{where}: {w.clearance_mm:.1f} mm to {w.obstacle} at "
                f"{tuple(round(c, 1) for c in w.point)}",
                where=where, obstacle=w.obstacle, clearance_mm=w.clearance_mm,
                point=w.point,
            )

    def sweep(q_from, q_to, where: str, *, pose, wire_drop_mm: float = 0.0) -> None:
        if pose is None:
            raise ClearanceError(f"{where}: the solver has no forward kinematics "
                                 "(solve.pose), so this joint move cannot be checked")

        def hits_at(drop):
            return blocking(sweep_check(q_from, q_to, scene, torch, pose=pose,
                                        margin_mm=margin_mm, contact_ok=contact_ok,
                                        station_transform=station_transform,
                                        wire_drop_mm=drop),
                            contact_ok=contact_ok)

        hits = hits_at(0.0)
        if hits:
            w = min(hits, key=lambda v: v.clearance_mm)
            raise ClearanceError(
                f"{where}: {_worst_along(hits)}",
                where=where, obstacle=w.obstacle, clearance_mm=w.clearance_mm,
                point=w.point, fraction=w.fraction,
            )
        if wire_drop_mm:
            hits = hits_at(wire_drop_mm)
            if hits:
                raise WireHangError(
                    f"{where}: a wire hanging {wire_drop_mm:.2f} mm longer than the default "
                    f"comes {_worst_along(hits)}. Cut the wire (run CLEAN_R1) before this "
                    "job, or raise Lift when moving")

    guard.sweep = sweep
    return guard


def _worst_along(hits: list[SweepViolation]) -> str:
    w = min(hits, key=lambda v: v.clearance_mm)
    return (f"{w.clearance_mm:.1f} mm to {w.obstacle} at fraction {w.fraction:.2f} of the "
            f"joint move, TCP {tuple(round(c, 1) for c in w.point)}")
