from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from .backends.jbi import (DEFAULT_AIR_MM_MIN, DEFAULT_WELD_MM_MIN, MAX_DWELL_S, _check_arc_file,
                           _check_weave_file, emit_cycle_jbi, emit_jbi_pulse, v_speed_mm_min,
                           v_token)
from .backends.jbi_read import read_jbi
from .backends.ros2 import ArcIo, Ros2Job, Ros2Refused, build_ros2_job
from .clearance import (CONTACT_OK, DEFAULT_MARGIN_MM, ClearanceError, Scene,
                        TorchModel, WireHangError, blocking, check, point_guard)
from .passes import arc_numbers, asf_label, narrow_arc, normalize_arc, pass_table
from .plan import MeasureStop, Step, bead_dwell_note
from .robots.ar1440 import V_TOKEN_MM_PER_MIN as LC_V_UNIT_MM_PER_MIN
from .toolpath import Toolpath, single_part
from . import weld_ctwd

TEST_FIRST_READING_S = 10.0


class EmitRefused(RuntimeError):


    def __init__(self, reason: str, detail: str, *, plain=None, facts=None):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail
        self.plain = plain
        self.facts = {} if facts is None else dict(facts)


_OBSTACLE_WORDS = {
    "work_platter": "the platter",
    "manpro_training_block": "the ManPro training block",
    "platter_gusset": "the platter gusset",
    "mh185_headstock": "the positioner headstock",
    "positioner_stand": "the positioner stand",
    "floor": "the floor",
    "reamer_yair_185091": "the wire cleaner",
    "bead_test_coupon": "the bead test coupon",
}
_BEAD_NAME = re.compile(r"^bead\(line (-?\d+)\)$")


def _moves(path):
    return path.moves if hasattr(path, "moves") else path


def _pass_numbers(path) -> dict[int, int]:

    counts: dict[int, int] = {}
    result: dict[int, int] = {}
    previous_deposit = False
    previous_layer = None
    for index, move in enumerate(_moves(path)):
        if not move.deposit:
            previous_deposit = False
            previous_layer = None
            continue
        layer = int(move.layer)
        if not previous_deposit or layer != previous_layer:
            counts[layer] = counts.get(layer, 0) + 1
        result[index] = counts[layer]
        previous_deposit = True
        previous_layer = layer
    return result


def _bead_layer_pass(path, obstacle: str, bead_move_index=None) -> tuple[int, int] | None:

    match = _BEAD_NAME.fullmatch(obstacle)
    if match is None:
        return None
    line_no = int(match.group(1))
    moves = _moves(path)
    passes = _pass_numbers(moves)
    if bead_move_index is not None:
        move = moves[bead_move_index]
        return int(move.layer), passes[bead_move_index]
    matches = [(index, move) for index, move in enumerate(moves)
               if move.deposit and move.line_no == line_no]
    if not matches:
        return None
    pairs = {(int(move.layer), passes[index]) for index, move in matches}
    if len(pairs) == 1:
        return next(iter(pairs))

    return None


def _obstacle_words(name: str, bead: tuple[int, int] | None = None) -> str:
    if bead is not None:
        return f"layer {bead[0]}'s bead (pass {bead[1]})"
    if _BEAD_NAME.fullmatch(name):
        return "a deposited bead"
    return _OBSTACLE_WORDS.get(name, "the " + name.replace("_", " "))


def _depth_phrase(clearance_mm: float, margin_mm: float, obstacle_words: str,
                  *, bead: bool = False) -> str:
    clearance_mm = float(clearance_mm)
    if clearance_mm < 0:
        verb = "cut" if bead else "go"
        return f"{verb} {-clearance_mm:.1f} mm into {obstacle_words}"
    if clearance_mm == 0:
        return f"touch {obstacle_words}"
    return (f"pass {clearance_mm:.1f} mm from {obstacle_words}, inside the "
            f"{margin_mm:g} mm minimum clearance")


def _place(point) -> str:
    x, y, z = (float(value) for value in point)
    return f"(X {x:.1f}, Y {y:.1f}, Z {z:.1f} mm, part frame)"


def _capitalized(words: str) -> str:
    return words[:1].upper() + words[1:]


def _refusal_facts(kind: str, violation, bead, motion_words: str) -> dict:
    clearance_mm = float(violation.clearance_mm)
    return {
        "kind": kind,
        "obstacle": violation.obstacle,
        "point": [round(float(value), 1) for value in violation.point],
        "clearance_mm": round(clearance_mm, 2),
        "depth_mm": round(max(0.0, -clearance_mm), 2),
        "layer": None if bead is None else bead[0],
        "pass": None if bead is None else bead[1],
        "motion_words": motion_words,
    }


def _path_move_words(path, index: int) -> tuple[str, str, int | None, int | None]:
    moves = _moves(path)
    passes = _pass_numbers(moves)
    move = moves[index]
    if move.deposit:
        layer = int(move.layer)
        move_pass = passes[index]
        return f"the weld of layer {layer}, pass {move_pass}", "weld", layer, move_pass
    for later in range(index + 1, len(moves)):
        if moves[later].deposit:
            layer = int(moves[later].layer)
            move_pass = passes[later]
            return f"the travel to layer {layer}, pass {move_pass}", "travel", layer, move_pass
    layer = getattr(move, "layer", None)
    return "the travel after the last weld", "travel", None if layer is None else int(layer), None


def _path_refusal(violation, path, margin_mm: float) -> dict:
    move_words, motion, move_layer, move_pass = _path_move_words(path, violation.move_index)
    bead = _bead_layer_pass(path, violation.obstacle, violation.bead_move_index)
    obstacle_words = _obstacle_words(violation.obstacle, bead)
    depth = _depth_phrase(violation.clearance_mm, margin_mm, obstacle_words,
                          bead=bead is not None)
    facts = _refusal_facts("path", violation, bead, move_words)
    facts.update(motion=motion, move_layer=move_layer, move_pass=move_pass)
    return {
        "plain": (f"{_capitalized(move_words)} would {depth} {_place(violation.point)}."
                  " Nothing was exported."),
        "facts": facts,
    }


def _touch_motion(k: int, n: int, *, hop_mm, last: int,
                  lift_from_crater: bool, base: int = 120) -> tuple[str, str, int | None, str | None]:
    if k == 0:
        words = (f"the lift off layer {last}'s crater" if lift_from_crater
                 else f"the lift after layer {last}")
        return "lift", words, None, None
    if hop_mm is not None:
        if k == 1:
            return "first_approach", "the move to the first approach", None, None
        if k == 2 + 3 * n:
            return "last_approach", "the move to the last approach", None, None
        offset = k - 2
        if offset >= 0:
            touch_index, phase = divmod(offset, 3)
            if touch_index < n:
                touch = touch_index + 1
                station = f"P{base + touch_index:03d}"
                kind, words = (
                    ("hop", f"the hop to touch {touch} ({station})"),
                    ("descent", f"the descent at touch {touch} ({station})"),
                    ("rise", f"the rise after touch {touch} ({station})"),
                )[phase]
                return kind, words, touch, station
    else:
        offset = k - 1
        if offset >= 0:
            touch_index, phase = divmod(offset, 3)
            if touch_index < n:
                touch = touch_index + 1
                station = f"P{base + touch_index:03d}"
                kind, words = (
                    ("approach", f"the approach to touch {touch} ({station})"),
                    ("descent", f"the descent at touch {touch} ({station})"),
                    ("retreat", f"the retreat after touch {touch} ({station})"),
                )[phase]
                return kind, words, touch, station
    return "touch", "a touch motion", None, None


def _touch_refusal(violation, path, begin: int, *, last: int, plan, hop_mm,
                   margin_mm: float, lead: str, cycle: int | None = None,
                   base: int = 120) -> dict:
    moves = _moves(path)
    motion, motion_words, touch, station = _touch_motion(
        violation.move_index - begin,
        len(plan),
        hop_mm=hop_mm,
        last=last,
        lift_from_crater=begin > 0 and moves[begin - 1].deposit,
        base=base,
    )
    bead_path = moves[:begin]
    bead = _bead_layer_pass(bead_path, violation.obstacle, violation.bead_move_index)
    obstacle_words = _obstacle_words(violation.obstacle, bead)
    depth = _depth_phrase(violation.clearance_mm, margin_mm, obstacle_words,
                          bead=bead is not None)
    facts = _refusal_facts("touch_tail", violation, bead, motion_words)
    facts.update(cycle=cycle, touched_layer=int(last), motion=motion,
                 touch=touch, station=station)
    return {
        "plain": (f"{lead} would {depth} at {motion_words} {_place(violation.point)}."
                  " Nothing was exported."),
        "facts": facts,
    }


def _where_words(where: str, path, *, base: int = 120) -> str:
    match = re.fullmatch(r"MOVJ (.+?) -> (.+)", where)
    if match:
        return (f"the joint move from {_where_words(match.group(1), path, base=base)} to "
                f"{_where_words(match.group(2), path, base=base)}")
    if where in ("park", "CLEAN_R1"):
        return where
    match = re.fullmatch(r"move (\d+) \(layer -?\d+\)", where)
    if match:
        return _path_move_words(path, int(match.group(1)))[0]
    match = re.fullmatch(r"separator before move (\d+) \(layer -?\d+\)", where)
    if match:
        return f"the split point before {_path_move_words(path, int(match.group(1)))[0]}"
    match = re.fullmatch(r"test return above move (\d+) \(layer -?\d+\)", where)
    if match:
        return f"the test return above {_path_move_words(path, int(match.group(1)))[0]}"
    match = re.fullmatch(r"descend to layer (-?\d+) start", where)
    if match:
        return f"the descent to layer {int(match.group(1))}'s weld start"
    match = re.fullmatch(r"probe layer(-?\d+)_(\d+) (approach|hop|descent|via|contact)", where)
    if match:
        number = int(match.group(2)) + 1
        station = f"P{base + int(match.group(2)):03d}"
        action = match.group(3)
        return {
            "approach": f"the approach to touch {number} ({station})",
            "hop": f"the hop to touch {number} ({station})",
            "descent": f"the descent at touch {number} ({station})",
            "via": f"the via point before touch {number} ({station})",
            "contact": f"the contact at touch {number} ({station})",
        }[action]
    return "the " + where


def _clearance_refusal(exc: ClearanceError, path, margin_mm: float, *, base: int = 120) -> dict:
    motion_words = _where_words(exc.where, path, base=base)
    bead = _bead_layer_pass(path, exc.obstacle)
    obstacle_words = _obstacle_words(exc.obstacle, bead)
    depth = _depth_phrase(exc.clearance_mm, margin_mm, obstacle_words, bead=bead is not None)
    kind = "sweep" if exc.fraction is not None else "point"
    facts = _refusal_facts(kind, exc, bead, motion_words)
    facts["where"] = exc.where
    if exc.fraction is not None:
        fraction = float(exc.fraction)
        facts["fraction"] = round(fraction, 2)
        plain = (f"{_capitalized(motion_words)} would {depth} {round(100 * fraction)} % "
                 f"of the way along {_place(exc.point)}. Nothing was exported.")
    else:
        plain = (f"{_capitalized(motion_words)} would {depth} {_place(exc.point)}."
                 " Nothing was exported.")
    return {"plain": plain, "facts": facts}


def _worded(build, *args, **kwargs) -> dict:


    try:
        return build(*args, **kwargs)
    except Exception:
        return {}


@dataclass(frozen=True)
class PlatterState:


    clear: bool
    training_block_on: bool = False
    fixture: str | None = None
    attested_by: str = ""

    def validation_errors(self) -> list[str]:
        e: list[str] = []
        if not self.clear:
            e.append("platter not attested clear: look at it, take off anything "
                     "undeclared, then attest")
        if not (self.attested_by or "").strip():
            e.append("attested_by is empty: say who looked")
        if self.fixture is not None and not str(self.fixture).strip():
            e.append("fixture must be a registered name or None")
        return e

    def stamp(self) -> str:

        return (f"platter attested by {self.attested_by.strip()}: training block "
                f"{'ON' if self.training_block_on else 'off'}, fixture "
                f"{self.fixture or 'none (bare platter)'}")


class _PreflightPlatterState(PlatterState):


    def stamp(self) -> str:
        return (f"platter NOT ATTESTED (preflight, {self.attested_by.strip()}): "
                f"training block {'ON' if self.training_block_on else 'off'}, "
                f"fixture {self.fixture or 'none (bare platter)'}")


def _preflight_platter_state(scene, *, attested_by: str) -> _PreflightPlatterState:


    on = any(b[0] == "manpro_training_block" for b in scene.boxes)
    return _PreflightPlatterState(clear=True, training_block_on=on,
                                  attested_by=attested_by)


def _scene_gate(scene) -> "int":


    obstacles = 0 if scene is None else len(scene.boxes) + len(scene.capsules)
    if obstacles == 0:
        raise EmitRefused(
            "clearance",
            "this scene models nothing, so the check cannot fail. If the "
            "platter really is bare, say so with cell_lc.lc_scene(...), which "
            "still carries the platter, the faceplate and the headstock.",
        )
    return obstacles


def _calibration_gate() -> None:


    from . import cell_lc
    reason = cell_lc.calibration_stale_reason()
    if reason:
        raise EmitRefused("calibration", reason)


def _platter_gate(platter, scene, *, preflight: bool = False) -> None:

    if platter is None:
        raise EmitRefused(
            "attestation",
            "no platter attestation. Look at the platter and say what is on it: "
            "PlatterState(clear=True, training_block_on=..., fixture=..., "
            "attested_by='who'). There is deliberately no default.",
        )
    if isinstance(platter, _PreflightPlatterState) and not preflight:
        raise EmitRefused(
            "attestation",
            "this platter state was DERIVED FROM THE SCENE by a preflight, not "
            "from a person who looked at the platter. It is only valid for a "
            "caller that declares preflight=True (waam_pipeline.readiness). "
            "Emit needs a real PlatterState.",
        )
    errs = platter.validation_errors()
    if errs:
        raise EmitRefused("attestation", "; ".join(errs))
    has_block = any(b[0] == "manpro_training_block" for b in scene.boxes)
    if has_block != platter.training_block_on:
        raise EmitRefused(
            "attestation",
            f"you attested the training block is "
            f"{'ON' if platter.training_block_on else 'OFF'} but this job was "
            f"checked against a scene with it "
            f"{'present' if has_block else 'absent'}. Build the scene from the "
            "attestation (lc_scene(training_block=...)) or re-slice with the "
            "platter setting matching what you see -- the check and the "
            "attestation have to be about the same platter.",
        )
    if platter.fixture:
        from . import cell_lc
        try:
            cell_lc.load_fixture(platter.fixture)
        except (ValueError, KeyError) as exc:
            raise EmitRefused(
                "attestation",
                f"fixture {platter.fixture!r} is not registered: {exc}. Record "
                "it with examples/touch_off_calibrate.py NAME --save",
            ) from exc


def platter_from_cli(argv=None, *, default_by: str | None = None) -> PlatterState:


    import argparse
    import getpass
    import sys

    from . import cell_lc

    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--platter-clear", action="store_true")
    ap.add_argument("--block", choices=("on", "off"), default=None)
    ap.add_argument("--fixture", default=None)
    ap.add_argument("--by", default=None)
    ns, _rest = ap.parse_known_args(argv)
    who_default = default_by or _safe_user(getpass)

    if ns.platter_clear:
        block = (ns.block == "on") if ns.block else cell_lc.TRAINING_BLOCK_ON_PLATTER
        return PlatterState(clear=True, training_block_on=block,
                            fixture=ns.fixture or None, attested_by=ns.by or who_default)

    if not sys.stdin.isatty():
        raise EmitRefused(
            "attestation",
            "no platter attestation: pass --platter-clear [--block on|off] "
            "[--fixture NAME] [--by NAME], or run on a terminal and answer the "
            "questions. There is deliberately no default.",
        )

    def ask(q, default=""):


        try:
            a = input(q).strip()
        except EOFError:
            raise EmitRefused(
                "attestation",
                "no platter attestation: stdin reported a terminal but gave no "
                "answer, so nobody attested. Pass --platter-clear "
                "[--block on|off] [--fixture NAME] [--by NAME], or run on a "
                "real terminal. There is deliberately no default.",
            ) from None
        return a if a else default

    print("Look at the platter before answering. This goes into the job.")
    if ask("  Is the platter clear of anything NOT declared below? [y/N] ").lower() != "y":
        raise EmitRefused("attestation", "platter not attested clear")
    dflt = "y" if cell_lc.TRAINING_BLOCK_ON_PLATTER else "n"
    block = ask(f"  Is the ManPro training block on the platter? [y/n, default {dflt}] ",
                dflt).lower() == "y"
    fixture = ask("  Fixture mount on the platter? (registered name, or blank) ") or None
    by = ask(f"  Attested by [{who_default}]: ", who_default)
    return PlatterState(clear=True, training_block_on=block, fixture=fixture, attested_by=by)


def _safe_user(getpass_mod) -> str:
    try:
        return getpass_mod.getuser()
    except Exception:
        return "unknown"


MIN_INTERPASS_S = 1.0


def _interpass_gate(toolpath: Toolpath, interpass_timer_s: float,
                    allow_no_interpass: bool, layers_per_interpass: int = 1) -> None:

    if type(layers_per_interpass) is not int or layers_per_interpass < 1:
        raise EmitRefused("argument", "layers_per_interpass must be a whole number "
                          f">= 1, got {layers_per_interpass!r}")
    layers = len(toolpath.layers())
    if allow_no_interpass or layers < 2:
        return
    moves = toolpath.moves


    lit = next((i for i in range(1, len(moves))
                if moves[i].layer != moves[i - 1].layer
                and moves[i].deposit and moves[i - 1].deposit), None)
    if lit is not None:
        raise EmitRefused(
            "interpass",
            f"layer {moves[lit - 1].layer} runs into layer {moves[lit].layer} with "
            f"the arc lit (move {lit}), so no interpass dwell can be inserted. "
            "Last year's continuous wall failed at layer 4 (Final Report p50). "
            "Add a travel between layers, or pass allow_no_interpass=True if the "
            "part is cooled some other way",
        )
    if interpass_timer_s < MIN_INTERPASS_S or not math.isfinite(interpass_timer_s):
        raise EmitRefused(
            "interpass",
            f"{layers} layers with interpass_timer_s="
            f"{interpass_timer_s:g}. Last year's wall on this cell reached 520 C "
            "by layer 7 and the continuous weld failed at layer 4 (Final Report "
            "p50). Set interpass_timer_s, or pass allow_no_interpass=True if the "
            "part is cooled some other way",
        )
    if interpass_timer_s > MAX_DWELL_S:
        raise EmitRefused(
            "interpass",
            f"interpass_timer_s={interpass_timer_s:g} is over {MAX_DWELL_S:g} s. Longer "
            "dwells are split into TIMERs of at most 655.35 s, but one dwell is capped at an hour",
        )
    if (layers - 1) // layers_per_interpass == 0:
        raise EmitRefused(
            "interpass",
            f"{layers} layers with a dwell every {layers_per_interpass} layers "
            "never pauses. Last year's continuous wall failed at layer 4 (Final "
            f"Report p50). Set Layers between cool-downs to {layers - 1} or fewer",
        )


def _now() -> str:

    return datetime.now().strftime("%Y/%m/%d %H:%M")


_FEED_TOL_MM_MIN = 1e-6

PER_MOVE = "per-move"


def _arc_gate(arc_file, asf_attested: bool, emitted: Toolpath):


    if isinstance(arc_file, Mapping):
        try:
            _check_arc_file(arc_file)
        except ValueError as exc:
            raise EmitRefused("argument", str(exc)) from exc
    arc_file = normalize_arc(narrow_arc(arc_file, emitted))
    if isinstance(arc_file, Mapping) and asf_attested is not True:
        raise EmitRefused(
            "attestation",
            f"this job uses ASF#/AEF# {asf_label(arc_file)}. Confirm each listed "
            "ASF/AEF exists on the pendant (ARC WELDING > ARC START/END COND.) "
            "before exporting; there is deliberately no default",
        )
    return arc_file


def _weave_gate(weave_file, emitted: Toolpath):


    try:
        _check_weave_file(weave_file)
    except ValueError as exc:
        raise EmitRefused("argument", str(exc)) from exc
    weave_file = narrow_arc(weave_file, emitted)
    return None if isinstance(weave_file, Mapping) and not weave_file else weave_file


_WVON = re.compile(r"^WVON WEV#\((\d+)\)\r?$", re.M)


def _weave_numbers(text: str) -> list[int]:

    return sorted({int(n) for n in _WVON.findall(text)})


def _job_passes(text, emitted, weld_v, arc_file, model):
    try:
        return pass_table(emitted, text=text, v_unit_mm_per_min=LC_V_UNIT_MM_PER_MIN,
                          weld_v=weld_v, arc_file=arc_file, model=model)
    except ValueError as exc:
        raise EmitRefused("roundtrip", str(exc)) from exc


def _weld_v(toolpath: Toolpath, weld_v: "str | None",
            unit_mm_per_min: float = LC_V_UNIT_MM_PER_MIN) -> "str | None":


    feeds = [m.feed for m in toolpath.moves if m.deposit]
    known = [f for f in feeds if f is not None]
    if not known:
        return weld_v
    if len(known) != len(feeds):
        raise EmitRefused(
            "speed",
            f"{len(feeds) - len(known)} of {len(feeds)} deposit moves carry no "
            "feed while the rest do, so the toolpath does not say what speed "
            "to weld at. Set F on every deposit move, or on none of them",
        )
    for f in known:
        if isinstance(f, bool) or not isinstance(f, (int, float)) or not math.isfinite(f) or f <= 0:
            raise EmitRefused("speed", f"a deposit move asks for {f!r} mm/min; a weld "
                              "feed must be a finite positive speed")
        try:
            v_token(f, unit_mm_per_min)
        except ValueError as exc:
            raise EmitRefused("speed", str(exc)) from exc
    lo, hi = min(known), max(known)
    if hi - lo > _FEED_TOL_MM_MIN:
        if weld_v is not None:
            raise EmitRefused(
                "speed",
                f"weld_v={weld_v!r} is one speed, but the deposit moves ask for "
                f"{lo:g}..{hi:g} mm/min and each weld move carries its own V=. "
                "Drop weld_v and let the toolpath decide",
            )
        return PER_MOVE
    derived = v_token(lo, unit_mm_per_min)
    if weld_v is None:
        return derived
    try:
        given_mm_min = v_speed_mm_min(weld_v, unit_mm_per_min)
    except ValueError as exc:
        raise EmitRefused("argument", str(exc)) from exc

    if abs(float(weld_v) - float(derived)) > 1e-9:
        raise EmitRefused(
            "speed",
            f"weld_v={weld_v!r} is {given_mm_min:g} mm/min but the toolpath was "
            f"planned at {lo:g} mm/min (V={derived}). The bead depends on both, "
            "so pick one: re-slice at the speed you want to weld, or drop "
            "weld_v and let the toolpath decide",
        )


    return weld_v


def _gate(
    toolpath: Toolpath,
    scene: Scene,
    torch: TorchModel,
    platter: "PlatterState | None",
    *,
    bead_width_mm: float,
    bead_height_mm: float,
    margin_mm: float,
    interpass_timer_s: float,
    allow_no_interpass: bool,
    layers_per_interpass: int = 1,
    preflight: bool = False,
    weld_ctwd_mm: float | None = None,
    clean_first: bool = False,
) -> tuple[Toolpath, list, dict]:


    if not math.isfinite(bead_height_mm) or bead_height_mm <= 0.0:
        raise ValueError(f"bead_height_mm must be finite and > 0, got {bead_height_mm}")
    _calibration_gate()
    _interpass_gate(toolpath, interpass_timer_s, allow_no_interpass, layers_per_interpass)
    _scene_gate(scene)
    _platter_gate(platter, scene, preflight=preflight)
    try:
        weld_ctwd.resolve(weld_ctwd_mm)
        if type(clean_first) is not bool:
            raise ValueError("clean_first must be a bool")
    except ValueError as exc:
        raise EmitRefused("ctwd", str(exc)) from exc
    raised, ctwd, delta, violations, hanging, notes = weld_ctwd.checked(
        toolpath, weld_ctwd_mm, clean_first=clean_first,
        torch=torch, scene=scene, bead_width_mm=bead_width_mm,
        bead_height_mm=bead_height_mm, margin_mm=margin_mm, contact_ok=CONTACT_OK)
    if hanging:
        raise EmitRefused("ctwd", weld_ctwd.hang_refusal(hanging, delta))
    blockers = blocking(violations)
    if blockers:
        worst = min(blockers, key=lambda v: v.clearance_mm)
        raise EmitRefused(
            "clearance",
            f"{worst.obstacle} at move {worst.move_index} "
            f"{tuple(round(float(c), 1) for c in worst.point)}: "
            f"{worst.clearance_mm:.1f} mm",
            **_worded(_path_refusal, worst, raised, margin_mm),
        )
    return raised, violations, {"weld_ctwd_mm": ctwd, "weld_ctwd_delta_mm": delta,
                                "weld_ctwd_notes": notes}


def _ctwd_lines(ctwd: dict) -> tuple[str, ...]:

    return (weld_ctwd.stamp(ctwd["weld_ctwd_mm"]),) if ctwd["weld_ctwd_delta_mm"] else ()


def _clean_first_lines(clean_first: bool) -> tuple[str, ...]:
    return ("CLEAN WIRE BEFORE FIRST WELD",) if clean_first else ()


def _air_speed_mm_s(air_v: str | None) -> float:
    return v_speed_mm_min(air_v or v_token(DEFAULT_AIR_MM_MIN, LC_V_UNIT_MM_PER_MIN),
                          LC_V_UNIT_MM_PER_MIN) / 60


def _motion_chord(previous: Step, current: Step) -> float:
    if previous.xyz is not None and current.xyz is not None:
        return math.dist(previous.xyz, current.xyz)
    if previous.q is not None and current.q is not None:
        from .cell_lc import TOOL_TCP
        from .robots.ar1440 import fk

        start, end = fk(previous.q)["flange"], fk(current.q)["flange"]
        return math.dist(start[:3, :3] @ TOOL_TCP + start[:3, 3],
                         end[:3, :3] @ TOOL_TCP + end[:3, 3])
    return 0.0


def _measure_stops(steps: list[Step], air_v: str | None) -> list[dict]:


    if not any(st.measurement is not None for st in steps):
        return []
    speed = _air_speed_mm_s(air_v)
    found, previous, pending, distance = [], None, None, 0.0
    for st in steps:
        if st.kind == "arc_off":
            distance = 0.0
        if not st.is_motion:
            continue
        if st.measurement is not None:
            pending = st
        if previous is not None:
            if previous.xyz is not None and st.xyz is not None:
                distance += _motion_chord(previous, st)
            elif pending is not None and st.role == "park":
                distance += _motion_chord(previous, st)
        if pending is not None and st.role == "park":
            config = pending.measurement
            entry = {"after_layer": pending.layer, "readings_s": list(config.readings_s),
                     "pause": config.pause, "clean": config.clean,
                     "pre_weld": config.pre_weld and not pending.measurement_final,
                     "park_travel_s_est": float(distance / speed)}
            if pending.measurement_final:
                entry["final"] = True
            found.append(entry)
            pending = None
        previous = st
    return found


def _test_stops(steps: list[Step], air_v: str | None) -> list[dict]:

    if not any(st.role == "test_pause" for st in steps):
        return []
    speed = _air_speed_mm_s(air_v)
    if not math.isfinite(speed) or speed <= 0:
        raise EmitRefused("argument", "Test job air speed must be finite and greater than zero")
    found: list[dict] = []
    previous = None
    distance = 0.0
    park_distance = None
    passes = 0
    tracking = False
    for st in steps:
        if st.kind == "arc_on":
            passes += 1
        if st.kind == "arc_off":
            distance = 0.0
            park_distance = None
            tracking = True
        if st.is_motion:
            if tracking and previous is not None:
                distance += _motion_chord(previous, st)
            if tracking and st.role == "park":
                park_distance = distance
            previous = st
        if st.role == "test_pause":
            found.append({"pass": passes, "layer": st.layer,
                          "park_travel_s_est": float(park_distance / speed)})
            tracking = False
    if found:
        found[-1]["final"] = True
    return found


def emit_job(
    toolpath: Toolpath,
    solve,
    *,
    name: str,
    arc_file: int,
    scene: Scene,
    torch: TorchModel,
    date: str | None = None,
    bead_height_mm: float,
    bead_width_mm: float = 9.0,
    margin_mm: float = DEFAULT_MARGIN_MM,
    weld_v: str | None = None,
    air_v: str | None = None,
    hover_mm: float = 50.0,
    interpass_timer_s: float = 30.0,
    layers_per_interpass: int = 1,
    allow_no_interpass: bool = False,
    comments: tuple[str, ...] = (),
    provenance: tuple[str, ...] = (),
    platter: "PlatterState | None" = None,


    preflight: bool = False,
    layers: tuple[int, int] | None = None,
    folder: str | None = None,
    smooth: bool = False,
    asf_attested: bool = False,
    deposit_model: tuple[float, float] | None = None,
    weld_ctwd_mm: float | None = None,
    temp_check_every: int = 0,
    bead_dwell_s: float = 0.0,
    measure: MeasureStop | None = None,
    clean_first: bool = False,
    test_job: bool = False,
    weave_file: "int | Mapping[int, int] | None" = None,
) -> tuple[str, dict]:


    if type(test_job) is not bool:
        raise EmitRefused("argument", "test_job must be a bool")
    toolpath, violations, ctwd = _gate(
        toolpath, scene, torch, platter,
        bead_width_mm=bead_width_mm, bead_height_mm=bead_height_mm,
        margin_mm=margin_mm, interpass_timer_s=interpass_timer_s,
        allow_no_interpass=allow_no_interpass,
        layers_per_interpass=layers_per_interpass, preflight=preflight,
        weld_ctwd_mm=weld_ctwd_mm, clean_first=clean_first)
    emitted, provenance = _layer_range(toolpath, layers, provenance)
    clean_first = clean_first and any(move.deposit for move in emitted.moves)
    arc_file = _arc_gate(arc_file, asf_attested, emitted)
    weave_file = _weave_gate(weave_file, emitted)
    _interpass_gate(emitted, interpass_timer_s, allow_no_interpass, layers_per_interpass)
    weld_v = _weld_v(emitted, weld_v)
    per_move = weld_v == PER_MOVE
    if per_move:
        weld_v = None
    if isinstance(arc_file, Mapping):
        provenance = tuple(provenance) + ("ASF/AEF list attested",)

    planned_steps: list[Step] = []
    try:
        text = emit_jbi_pulse(
            emitted,
            solve,
            name=name,
            date=date or _now(),
            arc_file=arc_file,
            scene=scene,
            torch=torch,
            margin_mm=margin_mm,
            weld_v=weld_v,
            air_v=air_v,
            hover_mm=hover_mm,
            interpass_timer_s=interpass_timer_s,
            layers_per_interpass=layers_per_interpass,
            comments=comments,
            provenance=(tuple(provenance) + _ctwd_lines(ctwd)
                        + _clean_first_lines(clean_first) + (platter.stamp(),)),
            folder=folder,
            smooth=smooth,
            weld_v_by_feed=per_move,
            temp_check_every=temp_check_every,
            bead_dwell_s=bead_dwell_s,
            measure=measure, clean_first=clean_first, test_job=test_job,
            planned_steps=planned_steps,
            weave_file=weave_file,
        )
    except WireHangError as exc:
        raise EmitRefused("ctwd", str(exc)) from exc
    except ClearanceError as exc:

        if exc.where is None:
            raise EmitRefused("clearance", str(exc)) from exc
        from .layer_sense import SENSE_BASE
        raise EmitRefused(
            "clearance", str(exc),
            **_worded(_clearance_refusal, exc, emitted, margin_mm, base=SENSE_BASE),
        ) from exc
    except ValueError as exc:


        raise EmitRefused("argument", str(exc)) from exc

    summary = _validate(text, name, folder)
    summary["violations"] = len(violations)
    summary["deposit_mm"] = round(float(emitted.deposit_length()), 1)
    summary["platter"] = platter.stamp()
    summary.update(ctwd)
    if layers is not None:
        summary["layers"] = list(layers)
    else:
        deposit_layers = [move.layer for move in emitted.moves if move.deposit]
        summary["layers"] = [min(deposit_layers), max(deposit_layers)] if deposit_layers else []
    summary["asf"] = arc_numbers(arc_file)
    summary["weave"] = _weave_numbers(text)
    summary["pass_table"] = _job_passes(text, emitted, weld_v, arc_file, deposit_model)
    summary["measure_stops"] = _measure_stops(planned_steps, air_v)
    summary["clean_first"] = clean_first
    note = bead_dwell_note(emitted, bead_dwell_s)
    if note:
        summary["notes"] = [note]
    if test_job:
        stops = _test_stops(planned_steps, air_v)
        summary["test_job"] = True
        summary["test_stops"] = stops
        longest = max(stops, key=lambda stop: stop["park_travel_s_est"], default=None)
        summary["test_park_s_max"] = round(
            0.0 if longest is None else longest["park_travel_s_est"], 1)
        if longest is not None and longest["park_travel_s_est"] > TEST_FIRST_READING_S:
            summary.setdefault("notes", []).append(
                f"Test job: the longest arc-off-to-park time is about "
                f"{summary['test_park_s_max']:.1f} s (layer {longest['layer']}, "
                f"pass {longest['pass']}), so the +10 s reading will be late"
            )
    return text, summary


def emit_cycle_job(toolpath: Toolpath, solve, *, name: str, arc_file: int,
                   cycle: int, layers: tuple[int, int], step_mm: float,
                   tail: dict | None, scene: Scene, torch: TorchModel,
                   bead_height_mm: float, date: str | None = None,
                   bead_width_mm: float = 9.0, margin_mm: float = DEFAULT_MARGIN_MM,
                   weld_v: str | None = None, air_v: str | None = None,
                   hover_mm: float = 50.0, interpass_timer_s: float = 30.0,
                   layers_per_interpass: int = 1, comments: tuple[str, ...] = (),
                   provenance: tuple[str, ...] = (), platter: PlatterState | None = None,
                   folder: str | None = None, smooth: bool = False, asf_attested: bool = False,
                   deposit_model: tuple[float, float] | None = None,
                   weld_ctwd_mm: float | None = None,
                   temp_check_every: int = 0, bead_dwell_s: float = 0.0,
                   measure: MeasureStop | None = None,
                   clean_first: bool = False,
                   test_job: bool = False,
                   weave_file: "int | Mapping[int, int] | None" = None) -> tuple[str, dict]:


    if test_job:
        raise EmitRefused(
            "argument",
            'Turn off "Test job" for Auto cycles: each cycle already parks and pauses '
            "for its own temperature readings.",
        )
    from .layer_sense import SENSE_BASE, sense_motions

    single_part(toolpath, "Auto cycle export")

    raised, violations, ctwd = _gate(
        toolpath, scene, torch, platter,
        bead_width_mm=bead_width_mm, bead_height_mm=bead_height_mm,
        margin_mm=margin_mm, interpass_timer_s=interpass_timer_s,
        allow_no_interpass=False, layers_per_interpass=layers_per_interpass,
        weld_ctwd_mm=weld_ctwd_mm, clean_first=clean_first)
    emitted, provenance = _layer_range(raised, layers, provenance)
    arc_file = _arc_gate(arc_file, asf_attested, emitted)
    weave_file = _weave_gate(weave_file, emitted)
    if isinstance(arc_file, Mapping):
        provenance = tuple(provenance) + ("ASF/AEF list attested",)
    first, last = layers
    deposit_layers = [move.layer for move in toolpath.moves if move.deposit]
    if not deposit_layers:
        raise EmitRefused("argument", "An Auto cycle needs weld layers")
    top = max(deposit_layers)
    expected_last = min(first + layers_per_interpass - 1, top)
    if last != expected_last:
        raise EmitRefused("argument", f"Auto cycle layers must end at {expected_last} "
                          f"for {layers_per_interpass} layers per cycle")
    final_cycle = last == top
    if tail is None:
        raise EmitRefused("argument", "Every Auto cycle, including the final cycle, needs its touch tail")
    weld_v = _weld_v(emitted, weld_v)
    per_move = weld_v == PER_MOVE
    if per_move:
        weld_v = None
    planned_steps: list[Step] = []
    try:
        if tail is not None:
            sensed, begin = sense_motions(toolpath, last, tail["plan"], hop_mm=tail["hop_mm"])
            touch_hits = []


            for height, top in ((bead_height_mm, False), (step_mm, True)):
                beads = [move if i >= begin or not move.deposit or (move.layer == last) == top
                         else replace(move, deposit=False) for i, move in enumerate(sensed.moves)]
                touch_hits += [v for v in blocking(check(
                    replace(sensed, moves=beads), torch, scene, bead_width_mm=bead_width_mm,
                    bead_height_mm=height, margin_mm=margin_mm, contact_ok=CONTACT_OK))
                    if v.move_index >= begin]
            if touch_hits:
                worst = min(touch_hits, key=lambda v: v.clearance_mm)
                raise EmitRefused("clearance", f"{worst.obstacle} at touch move {worst.move_index}: "
                                  f"{worst.clearance_mm:.1f} mm",
                                  **_worded(
                                      _touch_refusal, worst, sensed, begin, last=last, plan=tail["plan"],
                                      hop_mm=tail["hop_mm"], margin_mm=margin_mm,
                                      lead=f"Cycle {cycle}'s touch section", cycle=cycle,
                                      base=SENSE_BASE,
                                  ))
        text = emit_cycle_jbi(
            emitted, solve, name=name, date=date or _now(), arc_file=arc_file,
            cycle={"cycle": cycle, "first": first, "last": last, "step_mm": step_mm},
            tail=None if tail is None else dict(tail, interpass_s=interpass_timer_s),
            scene=scene, torch=torch, margin_mm=margin_mm, weld_v=weld_v,
            air_v=air_v, hover_mm=hover_mm, smooth=smooth, comments=comments,
            provenance=(tuple(provenance) + _ctwd_lines(ctwd)
                        + _clean_first_lines(clean_first) + (platter.stamp(),)), folder=folder,
            weld_v_by_feed=per_move,
            temp_check_every=temp_check_every, bead_dwell_s=bead_dwell_s,
            measure=measure, clean_first=clean_first, planned_steps=planned_steps,
            weave_file=weave_file,
        )
    except WireHangError as exc:
        raise EmitRefused("ctwd", str(exc)) from exc
    except ClearanceError as exc:
        if exc.where is None:
            raise EmitRefused("clearance", str(exc)) from exc
        raise EmitRefused(
            "clearance", str(exc),
            **_worded(_clearance_refusal, exc, emitted, margin_mm, base=SENSE_BASE),
        ) from exc
    except ValueError as exc:
        raise EmitRefused("argument", str(exc)) from exc
    summary = _validate(text, name, folder)
    summary.update(violations=len(violations), deposit_mm=round(float(emitted.deposit_length()), 1),
                   platter=platter.stamp(), cycle=cycle, layers=list(layers),
                   probes=len(tail["plan"]), last_cycle=final_cycle,
                   step_mm=step_mm, asf=arc_numbers(arc_file), weave=_weave_numbers(text),
                   pass_table=_job_passes(text, emitted, weld_v, arc_file, deposit_model), **ctwd)
    summary["measure_stops"] = _measure_stops(planned_steps, air_v)
    summary["clean_first"] = clean_first
    note = bead_dwell_note(emitted, bead_dwell_s)
    if note:
        summary["notes"] = [note]
    return text, summary


def emit_ros2(
    toolpath: Toolpath,
    solve,
    *,
    name: str,
    scene: Scene,
    torch: TorchModel,
    arc_io: ArcIo | None = None,
    weld: bool = False,
    provenance: tuple[str, ...] = (),
    bead_height_mm: float,
    bead_width_mm: float = 9.0,
    margin_mm: float = DEFAULT_MARGIN_MM,
    weld_v: str | None = None,
    air_v: str | None = None,
    hover_mm: float = 50.0,
    interpass_timer_s: float = 30.0,
    layers_per_interpass: int = 1,
    hold_axes: tuple[str, ...] = (),
    joint_speed_frac: float = 1.0,
    allow_no_interpass: bool = False,
    point_queue: bool = False,
    allow_weld_splits: bool = False,
    platter: "PlatterState | None" = None,
    layers: tuple[int, int] | None = None,
    weld_ctwd_mm: float | None = None,
    temp_check_every: int = 0,
    bead_dwell_s: float = 0.0,
    measure: MeasureStop | None = None,
    clean_first: bool = False,
    test_job: bool = False,
) -> tuple[Ros2Job, dict]:


    if type(clean_first) is not bool:
        raise EmitRefused("argument", "clean_first must be a bool")
    if type(test_job) is not bool:
        raise EmitRefused("argument", "test_job must be a bool")
    if test_job:
        raise EmitRefused(
            "argument",
            'Turn off "Test job" for ROS 2 export; MotoROS2 cannot show the operator '
            "message or pause at park.",
        )
    if clean_first:
        raise EmitRefused(
            "argument",
            'Turn off "Clean wire (CLEAN_R1) before the first weld" for ROS 2 export; '
            "MotoROS2 cannot CALL the cleaner job.",
        )
    toolpath, violations, ctwd = _gate(
        toolpath, scene, torch, platter,
        bead_width_mm=bead_width_mm, bead_height_mm=bead_height_mm,
        margin_mm=margin_mm, interpass_timer_s=interpass_timer_s,
        allow_no_interpass=allow_no_interpass,
        layers_per_interpass=layers_per_interpass, weld_ctwd_mm=weld_ctwd_mm,
        clean_first=False)
    emitted, provenance = _layer_range(toolpath, layers, provenance)
    _interpass_gate(emitted, interpass_timer_s, allow_no_interpass, layers_per_interpass)
    weld_v = _weld_v(emitted, weld_v)
    per_move = weld_v == PER_MOVE
    planned = emitted
    if per_move:


        weld_v = None
        unit = LC_V_UNIT_MM_PER_MIN
        planned = replace(emitted, moves=[
            replace(m, feed=v_speed_mm_min(v_token(m.feed, unit), unit)) if m.deposit else m
            for m in emitted.moves])

    try:
        job = build_ros2_job(
            planned, solve, name=name, use_ir_feed=per_move,
            guard=point_guard(torch, scene, margin_mm),
            arc_io=arc_io, weld=weld,
            weld_v=weld_v, air_v=air_v, hover_mm=hover_mm,
            interpass_timer_s=interpass_timer_s,
            layers_per_interpass=layers_per_interpass, hold_axes=hold_axes,
            joint_speed_frac=joint_speed_frac,
            point_queue=point_queue, allow_weld_splits=allow_weld_splits,
            temp_check_every=temp_check_every, bead_dwell_s=bead_dwell_s, measure=measure,


            provenance=tuple(provenance) + _ctwd_lines(ctwd) + (platter.stamp(),),
        )
    except WireHangError as exc:
        raise EmitRefused("ctwd", str(exc)) from exc
    except ClearanceError as exc:
        if exc.where is None:
            raise EmitRefused("clearance", str(exc)) from exc
        from .layer_sense import SENSE_BASE
        raise EmitRefused(
            "clearance", str(exc),
            **_worded(_clearance_refusal, exc, planned, margin_mm, base=SENSE_BASE),
        ) from exc
    except Ros2Refused as exc:
        raise EmitRefused(exc.reason, exc.detail) from exc
    except ValueError as exc:
        raise EmitRefused("argument", str(exc)) from exc


    parsed = json.loads(job.to_json())
    n_seg = sum(1 for s in parsed["steps"] if s["kind"] == "trajectory")
    if parsed["name"] != name or n_seg != job.stats["segments"]:
        raise EmitRefused(
            "roundtrip",
            f"name={parsed['name']!r} segments={n_seg} vs {job.stats['segments']}",
        )

    summary = dict(job.stats)
    summary["name"] = name
    summary["welding"] = job.welding
    summary["violations"] = len(violations)
    summary["deposit_mm"] = round(float(emitted.deposit_length()), 1)
    if layers is not None:
        summary["layers"] = list(layers)
    summary["platter"] = platter.stamp()
    try:
        summary["pass_table"] = pass_table(
            emitted, v_unit_mm_per_min=LC_V_UNIT_MM_PER_MIN,
            weld_v=weld_v or v_token(DEFAULT_WELD_MM_MIN, LC_V_UNIT_MM_PER_MIN))
    except ValueError as exc:
        raise EmitRefused("roundtrip", str(exc)) from exc
    summary.update(ctwd)
    return job, summary


def _layer_range(toolpath: Toolpath, layers, provenance):

    if layers is None:
        try:
            toolpath.require_sense_coverage()
        except ValueError as exc:
            raise EmitRefused("measurement", str(exc)) from exc
        return toolpath, tuple(provenance)
    first, last = layers
    if type(first) is not int or type(last) is not int or not 0 <= first <= last:
        raise EmitRefused("argument", f"layers must be whole numbers first <= last, got {layers!r}")
    top = max(m.layer for m in toolpath.moves)
    if last > top:
        raise EmitRefused("argument", f"layer {last} does not exist; the part has layers 0 to {top}")
    try:
        emitted = toolpath.layer_range(first, last)
    except ValueError as exc:
        raise EmitRefused("argument", str(exc)) from exc
    return emitted, tuple(provenance) + (f"layers {first}-{last} of 0-{top}",)


def _validate(text: str, name: str, folder: str | None = None) -> dict:


    import tempfile

    with tempfile.TemporaryDirectory() as td:
        probe = Path(td) / "probe.JBI"
        probe.write_bytes(text.encode("ascii"))
        parsed = read_jbi(probe)
    n_c = sum(1 for k in parsed.positions if k.startswith("C"))
    want_folder = "" if folder in (None, "", "NONE") else folder
    if (parsed.name != name or parsed.groups != ["RB1"] or parsed.npos[0] != n_c
            or parsed.folder != want_folder):
        raise EmitRefused(
            "roundtrip",
            f"name={parsed.name!r} groups={parsed.groups} folder={parsed.folder!r} "
            f"npos={parsed.npos} vs {n_c} C-records",
        )
    return {
        "name": parsed.name,
        "positions": n_c,
        "passes": sum(1 for ln in parsed.instructions if ln.startswith("ARCON")),
    }


def write_job(text: str, path: Path) -> Path:


    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(text.encode("ascii"))
    tmp.replace(path)
    return path
