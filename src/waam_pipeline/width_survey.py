from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import math

import numpy as np

from . import cell_lc, layer_sense, width_evidence, width_measurement
from .backends.jbi import PARK_PULSES, emit_search_jbi
from .clearance import (CONTACT_OK, DEFAULT_MARGIN_MM, ClearanceError, PlannedWireContacts,
                        TorchModel, WireContactLeg, blocking, check, sweep_check)
from .emit import _calibration_gate, _platter_gate, _scene_gate
from .toolpath import Move, single_part
from .touch import Probe


@dataclass(frozen=True)
class WidthProbe(Probe):
    via: np.ndarray
    seat: float
    bead_move_index: int


def geometry(toolpath, stations, *, hover_mm=50.0):


    single_part(toolpath, "Width survey")
    if type(hover_mm) not in (int, float) or not math.isfinite(hover_mm) or hover_mm < 5:
        raise ValueError("Width review needs at least 5 mm clear height above the measured top")
    stations = width_evidence.stations_from_record([s.as_dict() for s in stations])
    layer = stations[0].layer
    toolpath.require_sense_coverage(layer)
    passes = layer_sense._passes(toolpath, layer)
    if len(passes) != 1:
        raise ValueError("Width review supports one continuous wall pass")
    probes = []
    for index, station in enumerate(stations):
        if station.arc_mm > float(layer_sense._chords(passes[0])[3].sum()):
            raise ValueError("Width station is beyond the exported wall pass")
        point, seat = layer_sense._at(passes[0], station.arc_mm)
        _, _, starts, lengths = layer_sense._chords(passes[0])
        chord = int(np.clip(np.searchsorted(starts, station.arc_mm, side="right") - 1, 0, len(lengths) - 1))
        bead_index = passes[0][chord][2]
        if np.linalg.norm(np.asarray(station.centre[:2]) - point[:2]) > 1:
            raise ValueError("Width station is off the exported wall path")
        centre = np.asarray(station.centre)
        normal = np.array([*station.normal, 0.0])
        for side, sign in (("left", 1), ("right", -1)):
            expected = centre + sign * normal * station.nominal_width_mm / 2
            start = expected + sign * normal * 5.0
            target = expected - sign * normal * 2.0
            via = start + [0.0, 0.0, station.depth_mm + hover_mm]
            probes.append(WidthProbe(f"width{index + 1}_{side}", start, target, expected, via, float(seat), bead_index))
    last = max(i for i, move in enumerate(toolpath.moves) if move.layer <= layer)
    moves = list(toolpath.moves[:last + 1])
    end = moves[-1]
    line = max(move.line_no for move in toolpath.moves) + 1

    def travel(point, seat):
        return Move(*map(float, point), None, False, layer, line, seat=seat, copy=end.copy)


    moves.append(travel(probes[0].via, probes[0].seat))
    begin = len(moves)
    contact_legs = []
    for probe in probes:
        guard_end = probe.start - [0.0, 0.0, 0.1]
        for offset, point in enumerate((probe.via, probe.start, guard_end, probe.start,
                                       probe.expected, probe.target, probe.start, probe.via)):
            if offset in (4, 5, 6):
                contact_legs.append(WireContactLeg(len(moves), probe.bead_move_index, layer,
                    tuple(map(float, probe.expected)), tuple(map(float, probe.direction[:2])),
                    stations[0].exposed_wire_mm))
            moves.append(travel(point, probe.seat))
    contacts = PlannedWireContacts(begin, len(moves) - 1, tuple(contact_legs))
    return probes, replace(toolpath, moves=moves), begin, contacts


def _park_sweeps(toolpath, probes, solve, torch, scene, bead_width_mm, bead_height_mm, margin_mm):


    boxes = list(scene.boxes)
    wire_names = []
    last_layer = toolpath.moves[probes[0].bead_move_index].layer
    for i, move in enumerate(toolpath.moves):
        if not i or not move.deposit or move.layer > last_layer:
            continue
        a, b = np.asarray(toolpath.moves[i - 1].target), np.asarray(move.target)
        lo, hi = np.minimum(a, b).copy(), np.maximum(a, b).copy()
        lo[:2] -= bead_width_mm / 2
        hi[:2] += bead_width_mm / 2
        hi[2] += bead_height_mm
        boxes.append((f"width-body-{i}", lo, hi))
        name = f"width-wire-{i}"
        wire_names.append(name)
        boxes.append((name, lo, hi))
    scene = replace(scene, boxes=boxes)
    park_q = np.asarray(PARK_PULSES) / np.asarray(cell_lc.ar1440.PULSES_PER_DEG)


    for q_from, q_to in ((park_q, solve(probes[0].via)), (solve(probes[-1].via), park_q)):
        hits = blocking(sweep_check(q_from, q_to, scene, torch, pose=solve.pose, margin_mm=margin_mm,
            contact_ok=CONTACT_OK + tuple(wire_names)), contact_ok=CONTACT_OK + tuple(wire_names))
        if hits:
            worst = min(hits, key=lambda v: v.clearance_mm)
            raise ClearanceError(f"Width park joint sweep: {worst.clearance_mm:.1f} mm to {worst.obstacle}")


def emit_review_job(toolpath, top, *, origin, run_id, cycle, job_name, date,
                    height_evidence_sha256, nominal_width_mm, depth_mm, wire_diameter_mm,
                    exposed_wire_mm, scene, torch, platter, bead_height_mm, pairs=1,
                    hover_mm=50.0, margin_mm=5.0, experimental=False):


    if experimental is not True:
        raise ValueError("Width emission is experimental and disabled; explicit review opt-in required")
    if (type(margin_mm) not in (int, float) or not math.isfinite(margin_mm)
            or margin_mm < DEFAULT_MARGIN_MM):
        raise ValueError("Width review needs the normal finite clearance margin")
    if (torch is None or torch.stackup is None or torch.samples is None or torch.rings is None
            or type(torch.sphere_step_mm) not in (int, float) or not math.isfinite(torch.sphere_step_mm)
            or not 0 < torch.sphere_step_mm <= 6.0):
        raise ValueError("Width review needs the measured LC torch geometry, not a placeholder")
    reference = TorchModel.yaskawa_accufast_45(sphere_step_mm=torch.sphere_step_mm, stackup=torch.stackup)
    if torch.samples != reference.samples or torch.rings != reference.rings:
        raise ValueError("Width review needs the unchanged LC controller envelope")
    if type(bead_height_mm) not in (int, float) or not math.isfinite(bead_height_mm) or bead_height_mm <= 0:
        raise ValueError("Width review needs a finite positive bead height")
    _calibration_gate()
    _scene_gate(scene)
    _platter_gate(platter, scene)
    stations = width_measurement.plan(toolpath, top, nominal_width_mm=nominal_width_mm,
        depth_mm=depth_mm, wire_diameter_mm=wire_diameter_mm, exposed_wire_mm=exposed_wire_mm, pairs=pairs)
    if any(move.ctwd_lift for move in toolpath.moves):
        raise ValueError("Width review needs the cut-wire path, without welding CTWD lift")
    torch = replace(torch, stackup=replace(torch.stackup, ctwd_mm=stations[0].exposed_wire_mm))
    probes, clearance_path, begin, contacts = geometry(toolpath, stations, hover_mm=hover_mm)
    violations = [v for v in blocking(check(clearance_path, torch, scene,
        bead_width_mm=nominal_width_mm, bead_height_mm=bead_height_mm, margin_mm=margin_mm,
        contact_ok=CONTACT_OK, sample_mm=1.0, workers=1, wire_contacts=contacts)) if v.move_index >= begin]
    if violations:
        worst = min(violations, key=lambda value: value.clearance_mm)
        raise ClearanceError(f"Width review move {worst.move_index}: {worst.clearance_mm:.1f} mm to {worst.obstacle}")
    solve = cell_lc.pulse_solver(np.asarray(origin))
    _park_sweeps(toolpath, probes, solve, torch, scene, nominal_width_mm, bead_height_mm, margin_mm)
    geometry_hash = width_evidence.digest({"moves": [asdict(m) for m in toolpath.moves],
        "copies": toolpath.copies, "sense_qualified_through": toolpath.sense_qualified_through})
    plan = width_evidence.make_plan(stations, run_id=run_id, cycle=cycle, job_name=job_name,
        origin=list(origin), toolpath_sha256=geometry_hash, height_evidence_sha256=height_evidence_sha256)
    plan_hash = width_evidence.digest(plan)
    provenance = tuple(f"WIDTH {i} {plan_hash[i * 22:(i + 1) * 22]}" for i in range(3))
    job = emit_search_jbi(probes, solve, purpose="width_sense",
        name=job_name, date=date, scene=scene, torch=torch, margin_mm=margin_mm,
        flag_base=width_measurement.FLAG_BASE, search_v="5.0", guard_v="10.0", overtravel_mm=2.0,
        clean_job="CLEAN_R1", provenance=provenance + (platter.stamp(),), experimental_width=True)
    return job, width_evidence.bind_job(plan, job.encode("ascii"))
