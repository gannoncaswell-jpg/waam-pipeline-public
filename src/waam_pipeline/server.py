from __future__ import annotations

import argparse
import datetime as _dt
import gzip
import copy
import hashlib
import hmac
import html as _html
import ipaddress
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import select
import socket
import struct
import sys
import threading
import time
import traceback
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlsplit

_RELOAD_REQUESTED = threading.Event()


def _arm_reload() -> None:

    if not hasattr(signal, "SIGHUP"):
        return
    signal.signal(signal.SIGHUP, lambda *_: _RELOAD_REQUESTED.set())
    if hasattr(signal, "pthread_sigmask"):
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGHUP})


if __name__ == "__main__":
    _arm_reload()

from . import accounts, arcmon, arcparams, bead_predict, bead_presets, branding, build_routes, cell_arc_log, cell_hc, cell_link, cell_thermal, demos, desktop_release, mailer, oidc, job_archive, passkeys, record_store, run_drafts, runs, stl_library, ui_preferences, web_assets
from . import event_hub, stage2, stage2_chain, stage2_evidence, stage2_lock, step_gates, weld_ctwd
from . import server_health
from .clearance import CONTACT_OK, Scene, TorchModel, _shutdown_for_exec, blocking, check
from .correction import (footprint, placement_candidates, placement_limits,
                         repair_travels, rotate_part)
from .schedule import Schedule
from .orientation import place_on_face
from .plan import MeasureStop
from .slicer import (BEAD_ORDERS, MAX_LAYERS, interleave, multi_bead_wall, parse_stl, scale_stl_to_mm,
                     slice_mesh, to_gcode, transform)
from . import fill as native_fill, ornl, pathopt, print_time
from .studio import NUMERIC_LIMITS, build_state, render_studio
from .cell_thermal_page import render_admin_thermal
from .run_sheet import render_run_sheet
from .run_logs import page_for_path, render_run_logs
from . import run_log_routes, run_log_excel_auth, run_ocr
from . import cell_cnd, controller_file_routes, human_log_routes


ROBOT_SHADOW_MAX_MOVES = 700


_STATES: dict[str | tuple[str, str], dict] = {}
_LOCK = threading.Lock()


_WS_LOCKS: dict[str | tuple[str, str], threading.RLock] = {}


def _state_key(workspace: str, build_id: str | None = None):
    if build_id is None:
        return workspace
    record_store.Ref(workspace, "build", build_id)
    return workspace, build_id


def _ws_lock(workspace: str, build_id: str | None = None) -> threading.RLock:
    key = _state_key(workspace, build_id)
    with _LOCK:
        lock = _WS_LOCKS.get(key)
        if lock is None:
            lock = _WS_LOCKS[key] = threading.RLock()
        return lock


def _state(workspace: str, build_id: str | None = None) -> dict:
    key = _state_key(workspace, build_id)
    with _LOCK:
        st = _STATES.get(key)
        if st is None:
            st = _STATES[key] = {"html": None, "toolpath": None,
                                       "request": None, "emit": None, "gen": 0}
        return st


def _forget_workspace(name: str) -> None:


    with _LOCK:
        for key in set(_STATES) | set(_WS_LOCKS):
            if key == name or isinstance(key, tuple) and key[0] == name:
                _STATES.pop(key, None)
                _WS_LOCKS.pop(key, None)


def _bump_gen(workspace: str, build_id: str | None = None) -> int:


    st = _state(workspace, build_id)
    with _LOCK:
        st["gen"] = int(st.get("gen") or 0) + 1
        return st["gen"]


_current: dict = _state("local")

_TOKENS: dict[str, str] = {}


_TOKEN_GATE = False
_TOKEN_EXPLICIT: str | None = None
_TOKENS_STAMP: tuple | None = None
_TOKENS_LOCK = threading.Lock()
_SHOW_CELL = True
_HOSTED_ASSETS = False
_DEFAULT_CELL_PROFILE = "lc50s"

BEAD_PRESETS_PATH: Path = bead_presets.PRESETS_PATH
_BEAD_PRESETS: list[dict] | None = None


def _bead_presets() -> list[dict]:

    global _BEAD_PRESETS
    if _BEAD_PRESETS is None:
        try:
            _BEAD_PRESETS = bead_presets.ui_rows(bead_presets.load_presets(BEAD_PRESETS_PATH))
        except Exception as exc:
            print(f"[waam] bead presets unavailable: {exc}", file=sys.stderr, flush=True)
            _BEAD_PRESETS = []
    return _BEAD_PRESETS


_BEAD_PRESET_RECORDS: list | None = None
_SOLVED_WFS = "the feed solved for the Bead width and height (no Wire feed entered)"
FILL_SPACING = "Built-in fill bead spacing"


def _bead_preset_records() -> list:

    global _BEAD_PRESET_RECORDS
    if _BEAD_PRESET_RECORDS is None:
        try:
            _BEAD_PRESET_RECORDS = bead_presets.load_presets(BEAD_PRESETS_PATH)
        except Exception:
            _BEAD_PRESET_RECORDS = []
    return _BEAD_PRESET_RECORDS


def _query_number(query, key: str, *, required: bool = False, limits=None):
    raw = query.get(key, [""])[0].strip()
    low, high, message = limits or NUMERIC_LIMITS[key][1:]
    if not raw:
        if required:
            raise ValueError(message.split(":")[0] + " is required")
        return None
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(message) from None
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(message)
    return value


def bead_predict_reply(query) -> tuple[int, dict]:


    try:
        records = _bead_preset_records()
        preset_id = query.get("preset", [""])[0].strip()
        preset = next((p for p in records if p.id == preset_id), None)
        process = query.get("process", [""])[0].strip() or None
        filler = query.get("filler", [""])[0].strip() or None
        wire = _query_number(query, "wire", required=True)
        travel = _query_number(query, "travel", required=True)
        bead, lh = _query_number(query, "bead"), _query_number(query, "lh")
        layout = bead_predict.Layout()
        if bead is not None and lh is not None:
            layout = bead_predict.layout_for(bead, lh, wall_thickness_mm=_query_number(query, "wall_thickness") or 0.0,
                                             ornl_stepover_pct=_query_number(query, "stepover"),
                                             spacing_label=FILL_SPACING if query.get("fill", [""])[0] == "on"
                                             else "ORNL bead spacing")
        wfs, wfs_basis = _query_number(query, "wfs"), "the entered Wire feed speed"
        if wfs is None:
            if bead is None or lh is None:
                raise ValueError("enter a Wire feed speed, or a Bead width and Bead height (layer pitch) to solve one")

            fill = layout.thickness_mm / layout.beads_across if layout.thickness_mm else bead
            wfs = arcparams.wfs_for_layer_height(lh, fill, travel, wire) * 1000.0 / arcparams.INCH
            wfs_basis = _SOLVED_WFS
        target = [_query_number(query, key, limits=(0.1, 100, f"Target {name}: enter 0.1 to 100 mm"))
                  for key, name in (("target_width", "width"), ("target_height", "height"))]
        settings = bead_predict.BeadSettings(
            wire, wfs, travel, process=process, filler=filler, preset=preset, layout=layout,
            ctwd_mm=_query_number(query, "ctwd", limits=(1, 100, "Tip-to-part distance while welding (CTWD): enter 1 to 100 mm")),
            interpass_c=_query_number(query, "interpass", limits=(-50, 2000, "Part temperature before welding: enter -50 to 2000 C")),
            field_width_mm=bead, field_height_mm=lh)
        prediction = dict(bead_predict.predict(settings).to_dict(), wfs_basis=wfs_basis)
    except ValueError as exc:
        return 400, {"ok": False, "error": f"Bead prediction: {exc}"}
    reply = {"ok": True, "prediction": prediction, "suggestions": [], "suggest_error": None}
    if any(v is not None for v in target):
        try:
            found = bead_predict.suggest(bead_predict.Target(*target), bead_predict.Constraints(
                wire, process=process, filler=filler, current_wfs_ipm=wfs, current_travel_mm_min=travel,
                preset=preset, presets=tuple(records)))
            reply["suggestions"] = [x.to_dict() for x in found]
        except ValueError as exc:
            reply["suggest_error"] = str(exc)
    return 200, reply


def _slice_bead_prediction(*, wire, wfs, wfs_basis, travel, filler, ctwd, bead, lh,
                           wall_thickness, stepover, thermal, layout=None) -> dict | None:

    if wfs is None:
        return None
    try:
        preset = bead_predict.match_preset(_bead_preset_records(), wire_dia_mm=wire, wfs_ipm=wfs,
                                           travel_mm_min=travel, filler=filler)

        temps = [r["peak_interpass_c"] for r in (thermal or {}).get("passes") or []
                 if isinstance(r.get("peak_interpass_c"), (int, float))]
        out = bead_predict.predict(bead_predict.BeadSettings(
            wire, wfs, travel, process=preset.process if preset else None, ctwd_mm=ctwd,
            interpass_c=max(temps) if temps else None, preset=preset, filler=filler,
            layout=layout or bead_predict.layout_for(bead, lh, wall_thickness_mm=wall_thickness,
                                                     ornl_stepover_pct=stepover),
            field_width_mm=bead, field_height_mm=lh)).to_dict()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    out["wfs_basis"] = wfs_basis
    return out


_AUTH: oidc.AuthConfig | None = None
_AUTH_STAMP: tuple[int, int] | None = None
_AUTH_LOCK = threading.Lock()


SAVES_DIR: Path = Path(__file__).resolve().parents[2] / "saves"
EXCEL_CREDENTIALS: Path = Path(__file__).resolve().parents[2] / ".waam-run-log-excel.json"


EXCEL_SYNC_CREDENTIALS: Path = Path(__file__).resolve().parents[2] / run_log_excel_auth.SYNC_FILE_NAME
EXCEL_SYNC_PREFIX = "/api/run-logs/excel/sync/"


RUN_PACKET_KEY: Path = Path(__file__).resolve().parents[2] / ".waam-run-packet-key"

CELL_KEY: Path = Path(__file__).resolve().parents[2] / cell_link.KEY_FILE
CELL_AGENT_PREFIX = "/api/cell/agent/"


CELL_SEND_BODY_BYTES = 4096
CELL_CANCEL_BODY_BYTES = 1024
STAGE2_BODY_BYTES = 4096
STAGE2_LOCK_BODY_BYTES = 1024

_ARC_BODY_SLOTS = threading.BoundedSemaphore(2)

_THERMAL_BODY_SLOTS = threading.BoundedSemaphore(2)


def _archived_run_ids() -> frozenset[str]:
    try:
        return run_drafts.archived_runs(SAVES_DIR)
    except (OSError, ValueError):
        return frozenset()


def _record_camera_cooling(root: Path, workspace: str, run_id: str, layer: int, selected: dict,
                           *, scalar_readings=(), recording_keys=(), actor=None) -> bool:

    with runs._lock(workspace, root):
        record, folder = runs._open(root, workspace, run_id)
        previous = runs.camera_layer_row(record, layer) or {}
        retired = runs.superseded_camera_marks(previous, selected, scalar_readings=scalar_readings,
                                               recording_keys=recording_keys)
        selected = runs.writable_camera_marks(previous, selected)
        if not selected and not retired:
            return False

        def celsius(value):
            return ((value - 32) * 5 / 9 if previous.get("unit") == "F" else value
                    ) if value is not None else None

        same_basis = not selected or previous.get("readings_basis") == "arc_off"
        readings = ({key: celsius(value) if selected else value
                     for key, value in (previous.get("readings") or {}).items()} if same_basis else {})
        images = dict(previous.get("reading_images") or {}) if same_basis else {}
        provenance = ({key: {**value, **({"unit": "C"} if selected else {})}
                       for key, value in (previous.get("reading_provenance") or {}).items()}
                      if same_basis else {})
        for second in retired:
            readings.pop(second, None)
            images.pop(second, None)
            provenance.pop(second, None)
        for second, reading in selected.items():
            second = str(second)
            readings[second] = reading["value_c"]
            if reading.get("image"):
                images[second] = reading["image"]
            else:
                images.pop(second, None)
            provenance[second] = {
                "at": reading["at"], "unit": "C",
                **{key: reading[key] for key in
                   ("source", "frame_sha", "settings_hash", "ir_format", "case", "range_case",
                    "emissivity", "serial", "image_status", "image_note", "arc_off_at", "run_key",
                    "plus_minus_c", "calibration", "raw_max_c")
                   if reading.get(key) is not None},
                **({"cell_run_id": reading["run_id"]} if reading.get("run_id") is not None else {}),
            }
        row = {key: value for key, value in previous.items() if key not in ("at", "provenance")}
        row.update(layer=layer, unit="C" if selected else previous.get("unit", "C"),
                   pre_weld=celsius(previous.get("pre_weld")) if selected else previous.get("pre_weld"),
                   readings=readings, reading_images=images, reading_provenance=provenance)
        if selected and previous.get("pre_weld_provenance") is not None:
            row["pre_weld_provenance"] = {**previous["pre_weld_provenance"], "unit": "C"}
        if selected:
            row["readings_basis"] = "arc_off"
        sources = {provenance[key].get("source") for key in readings if key in provenance}
        if readings and len(provenance) == len(readings) and len(sources) == 1 and None not in sources:
            row["readings_source"] = next(iter(sources))
        else:
            row.pop("readings_source", None)
        item = runs.layer_item(row)
        old_values = {key: value for key, value in previous.items() if key not in ("at", "provenance")}
        if old_values == {key: value for key, value in item.items() if key != "at"}:
            return False
        if previous:
            record["layer_log"][record["layer_log"].index(previous)] = item
        else:
            record.setdefault("layer_log", []).append(item)
        record["layer_log"].sort(key=lambda value: (value["layer"], value.get("pass") or 0))
        detail = None
        if previous:
            detail = {"replaced_rows": [previous], "retired_readings": sorted(retired, key=float),
                      "readings_basis_before": previous.get("readings_basis") or "after_park",
                      "readings_basis_after": item.get("readings_basis") or "after_park"}
        runs._audit(record, actor, "layer-row", detail=detail)
        runs._save(root, workspace, record, folder)
        return True


ACCESS_LOG: Path = Path(os.environ.get("WAAM_ACCESS_LOG")
                        or Path(__file__).resolve().parents[2] / ".waam-access.log")
_LOG_LOCK = threading.Lock()


ACTIVITY_LOG: Path = Path(os.environ.get("WAAM_ACTIVITY_LOG")
                          or Path(__file__).resolve().parents[2] / ".waam-activity.log")
ACTIVITY_LOG_MAX_BYTES = 25 * 1024 * 1024
_ACT_LOCK = threading.Lock()


_ACTIVITY_EXPORT_PATHS = frozenset({
    "/api/jbi", "/api/ros2", "/api/gcode", "/api/cycle-job", "/api/sense-job",
    "/api/layer-sense-job", "/api/reindex/touch-job", "/api/reindex/emit", "/api/programs/cycle",
})
_ACTIVITY_IMPORT_PATHS = frozenset({
    "/api/var-dat", "/api/cycle-import", "/api/run/cycle-applied", "/api/reindex/setup",
    "/api/reindex/source", "/api/reindex/touches", "/api/reindex/preview", "/api/cell/fetch",
    "/api/controller-files/fetch",
})
_ACTIVITY_SEND_PATHS = frozenset({"/api/cell/send", "/api/controller-files/send",
                                  "/api/controller-files/send/withdraw"})
_ACTIVITY_REFUSAL_PATHS = (
    _ACTIVITY_EXPORT_PATHS | _ACTIVITY_IMPORT_PATHS | _ACTIVITY_SEND_PATHS
)
_ACTIVITY_UPLOAD_PATHS = frozenset({
    "/api/var-dat", "/api/cycle-import", "/api/reindex/setup", "/api/reindex/source",
    "/api/reindex/touches", "/api/reindex/preview", "/api/reindex/touch-job", "/api/reindex/emit",
})
_ACTIVITY_QUOTED_SPAN = re.compile(
    r"(?<![A-Za-z0-9])(?:b)?'(?:\\.|[^'\\])*'"
    r'|(?<![A-Za-z0-9])(?:b)?"(?:\\.|[^"\\])*"'
)
_ACTIVITY_BODY_ECHO = re.compile(
    r"^(Unsupported (?:position record|motion|search, variable, frame, or shifted motion): "
    r"|CALL/JUMP JOB: target must be a plain static name: "
    r"|Motion references a missing C/EC record: "
    r"|Every motion must carry EC exactly when ST1 is in the groups: "
    r"|S1 moves during a weld at ).*", re.DOTALL,
)


MAX_UPLOAD_BYTES = 64 * 1024 * 1024


MAX_UPLOAD_BYTES_GUEST = 8 * 1024 * 1024


UNREAD_BODY_MAX_BYTES = MAX_UPLOAD_BYTES
UNREAD_BODY_SECONDS = 30.0


MAX_CONCURRENT_SLICES = 3
_SLICE_SEM = threading.BoundedSemaphore(MAX_CONCURRENT_SLICES)


_JOB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,39}$")


_JBI_NAME_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,31}$")


_PAGE_HINTS = {"interpass": " (On this page: Program › Dwells & stops › Interpass dwell and "
                            "Layers per interpass. allow_no_interpass is command-line only.)"}
_CELL_OFF = ("cell layer is off - the clearance check ran against an empty scene. Re-slice with "
             "the cell on before emitting. (The server's --no-cell option or an API slice with "
             "cell=0 turns the cell layer off; the page has no control for it.)")


def _emit_refusal(exc) -> str:
    return f"refused to emit - {exc}" + _PAGE_HINTS.get(exc.reason, "")


def _refusal_answer(exc, legacy: str) -> dict:
    answer = {"ok": False, "reason": exc.reason, "error": exc.plain or legacy}
    if exc.reason == "clearance" or exc.facts:
        answer["detail"] = {**exc.facts, "technical": legacy}
    return answer


_HEADER_STRIP = {13: None, 10: None}


_REQUEST_KEYS = (
    "kind", "shape", "lh", "tilt", "seam", "bead", "margin",
    "filler", "wire", "travel", "ox", "oy", "oz", "sub", "name", "cell",
    "units", "yaw", "rotX", "rotY", "lay_flat", "fixture", "repair", "thermal", "cooling", "thermal_profile",
    "slicer", "contours", "stepover", "infill", "infill_angle", "infill_rotation", "travel_lift", "pass_order",
    "fill",
    "library", "cell_profile", "hc_cleaner", "substrate_registration", "substrate_margin", "bead_length",
    "layer_sense", "bead_count", "bead_pitch", "wall_length", "wall_layers", "wall_thickness",
    "overhang_length", "overhang_layers", "overhang_base", "overhang_angle",
    "overhang_follow_growth", "overhang_step_cap",
    "overhang_diameter", "overhang_direction", "overhang_schedule",
    "copies", "copy_spacing", "wfs",
    "ctwd", "bop_layout",
    "travel_order", "copy_order", "reseam", "stop_stagger", "stagger_period", "start_offset",
    "crater_length", "crater_speed", "bead_order", "stepover_target",
)


PATH_DEFAULTS = {"travel_order": "slicer", "copy_order": "fixed", "reseam": 0.0, "stop_stagger": 0.0,
                 "stagger_period": 3, "start_offset": 0.0, "crater_length": 0.0, "crater_speed": 60.0,
                 "bead_order": "serpentine", "stepover_target": None}
_PATH_CHOICES = {"travel_order": ("Contour order", ("slicer", "2opt")),
                 "copy_order": ("Copy order", ("fixed", "travel")),
                 "bead_order": ("Bead order", BEAD_ORDERS)}


TWO_OPT_BUDGET = 100_000


def _path_options(params, number, count, *, stl: bool, copies: int, thick_wall: bool) -> dict:


    def choice(key):
        label, allowed = _PATH_CHOICES[key]
        value = str(params.get(key, PATH_DEFAULTS[key]))
        if value not in allowed:
            raise ValueError(f"{label}: choose {' or '.join(allowed)}")
        return value

    opts = dict(PATH_DEFAULTS)
    if stl:
        opts["travel_order"] = choice("travel_order")
    if copies > 1:
        opts["copy_order"] = choice("copy_order")
    if thick_wall:
        opts["bead_order"] = choice("bead_order")
        if str(params.get("stepover_target") or "").strip():
            opts["stepover_target"] = number("stepover_target", 0)
    for key in ("reseam", "stop_stagger", "start_offset", "crater_length"):
        opts[key] = number(key, PATH_DEFAULTS[key])
    if opts["stop_stagger"]:
        opts["stagger_period"] = count("stagger_period", PATH_DEFAULTS["stagger_period"])
    if opts["crater_length"]:
        opts["crater_speed"] = number("crater_speed", PATH_DEFAULTS["crater_speed"])
    return opts


def _solid_options(params, number) -> dict:

    contours = number("contours", 2)
    if not contours.is_integer():
        raise ValueError(NUMERIC_LIMITS["contours"][3])
    return dict(contours=int(contours), stepover_percent=number("stepover", 75),
                pattern=str(params.get("infill", "lines")),
                angle_deg=number("infill_angle", 0), angle_rotation_deg=number("infill_rotation", 90),
                travel_lift_mm=number("travel_lift", 5), pass_order=str(params.get("pass_order", "nearest")))


def _path_in_force(opts: dict) -> dict:
    return {key: value for key, value in opts.items() if value != PATH_DEFAULTS[key]}


def _least_travel_slice(tri, plain, **slice_args):

    from collections import Counter

    contours = Counter(plain.moves[i].layer for kind, i in plain.arc_events() if kind == "ARCON")
    if sum(n ** 3 for n in contours.values() if n >= 3) > TWO_OPT_BUDGET:
        raise ValueError(f"Contour order: Least travel would take too long for this part ({max(contours.values())} "
                         f"contours in one layer, {sum(contours.values())} in all). Use As sliced")
    return slice_mesh(tri, optimize_travel=True, travel_two_opt=True, **slice_args)


def _apply_path_options(toolpath, opts: dict):

    steps = (
        ("reseam", "Seam shift", lambda tp: pathopt.reseam_closed(tp, opts["reseam"])),
        ("stop_stagger", "Stop stagger", lambda tp: pathopt.stagger_stops(
            tp, pathopt.stagger_pattern(opts["stop_stagger"], opts["stagger_period"]))),
        ("start_offset", "Start offset", lambda tp: pathopt.stagger_starts(tp, [opts["start_offset"]])),
        ("crater_length", "Slow down at the end", lambda tp: pathopt.crater_slowdown(
            tp, opts["crater_length"], opts["crater_speed"] / 100.0)),
    )
    for key, label, step in steps:
        if opts[key]:
            try:
                toolpath = step(toolpath)
            except ValueError as exc:
                raise ValueError(f"{label}: {exc}") from None
    return toolpath


def _travel_estimate(toolpath, prepare=None) -> dict:
    try:
        report = pathopt.travel_report(prepare(toolpath) if prepare else toolpath)
    except Exception as exc:
        return {"error": str(exc)}
    return {key: round(value, 3) for key, value in report.items()}


def _path_report(opts: dict, meta: dict, wall_report: dict | None, travel: dict | None) -> dict | None:


    report = {}
    if wall_report and wall_report["count"] > 1:

        report["wall_beads"] = dict(wall_report, orders=wall_report["orders"][:2])
    in_force = _path_in_force(opts)
    if not in_force:
        return report or None
    report["settings"] = in_force
    if "copy_order" in meta:
        report["copy_order"] = meta["copy_order"]
    if "reseam" in meta:
        report["reseam"] = meta["reseam"]
    if "stop_stagger" in meta:
        report["stop_stagger"] = {"offsets_mm": meta["stop_stagger"]["offsets_mm"],
                                  "passes": len(meta["stop_stagger"]["applied"])}
    if "start_stagger" in meta:
        report["start_stagger"] = {"offset_mm": meta["start_stagger"]["offsets_mm"][0],
                                   "passes": len(meta["start_stagger"]["applied"])}
    if "crater" in meta:
        report["crater"] = {"length_mm": meta["crater"]["length_mm"], "feed_scale": meta["crater"]["feed_scale"],
                            "moves": len(meta["crater"]["moves"])}
    report["travel"] = travel
    return report


class _SenseSet(NamedTuple):


    layer: int
    spacing: float
    points: list
    step: bool
    base: int
    hits: list | None
    flag_base: int | None


def _layer_senses(raw, *, workspace=None, build_id=None, email=None, _large_input=False) -> list[_SenseSet]:


    from .layer_sense import FLAG_BASE, LEGACY_BASE, SENSE_BASE
    from . import layer_history

    if not raw:
        return []
    referenced = layer_history.is_reference(raw)
    if referenced:
        if workspace is None or build_id is None:
            raise ValueError("Saved touch history needs its original build. Reopen that build.")
        from . import build_routes, record_store
        actor = email or "workspace:" + workspace
        owner = record_store.Ref(workspace, "build", build_id)
        data = layer_history.resolve(build_routes.store_for(SAVES_DIR, workspace, actor), actor, owner, raw)
    else:
        limit = layer_history.MAX_BYTES if _large_input else 32768
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > limit:
            raise ValueError("Layer touch sets exceed the input size limit; save longer histories inside a build")
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            raise ValueError("Layer touch sets are not valid JSON") from None
    maximum = layer_history.MAX_SETS if referenced or _large_input else 50
    if not isinstance(data, list) or not 1 <= len(data) <= maximum:
        raise ValueError(f"Layer touch sets must be a list of 1 to {maximum} sets")
    _, low, high, message = NUMERIC_LIMITS["layer_spacing"]
    out, last = [], -1
    for i, entry in enumerate(data, 1):
        if not isinstance(entry, dict) or set(entry) - {"layer", "spacing", "points", "step", "base", "hits", "flag_base"}:
            raise ValueError(f"Layer touch set {i}: expected layer, spacing, points and optional step, base, flag_base and hits only")
        base, hits, flag_base = entry.get("base", LEGACY_BASE), entry.get("hits"), entry.get("flag_base")
        if not ((base == LEGACY_BASE and hits is None and flag_base is None) or
                (base == SENSE_BASE and flag_base == FLAG_BASE and type(base) is int
                 and type(flag_base) is int and isinstance(hits, list)
                 and all(type(v) is int and v in (0, 1) for v in hits))):
            raise ValueError(f"Layer touch set {i}: base P{LEGACY_BASE:03d} without hit flags, or "
                             f"P{SENSE_BASE:03d}/B{FLAG_BASE:03d} with a 0/1 hit flag per point")
        step = entry.get("step", False)
        if type(step) is not bool:
            raise ValueError(f"Layer touch set {i}: step must be true or false")
        layer, spacing = entry.get("layer"), entry.get("spacing", 20)
        if type(layer) is not int or layer <= last:
            raise ValueError(f"Layer touch set {i}: layers must be whole numbers in increasing order")
        if type(spacing) not in (int, float) or not low <= spacing <= high:
            raise ValueError(f"Layer touch set {i}: {message}")
        out.append(_SenseSet(layer, float(spacing), entry.get("points"), step, base, hits, flag_base))
        last = layer
    if len({entry[3] for entry in out}) > 1:
        raise ValueError("Auto cycles re-step every later layer; remove the manual layer touch sets first, or stay in Manual")
    return out


def _sense_cap(base):
    from .layer_sense import LEGACY_BASE, LEGACY_MAX_POINTS, MAX_POINTS

    return LEGACY_MAX_POINTS if base == LEGACY_BASE else MAX_POINTS


def _edge_rule(fit, meta) -> dict:


    rule = {}
    if fit and "welds_above_band" in fit:
        rule.update(edge_band_mm=float(fit["edge_band_mm"]), welds_above_band=int(fit["welds_above_band"]))
    if meta.get("surface_held_points"):
        rule.update(held_points=int(meta["surface_held_points"]),
                    held_max_mm=float(meta.get("surface_held_max_mm", 0.0)))
    return rule


def _replay_layer_senses(toolpath, sets, *, origin, bead_height_mm):
    from .layer_sense import apply_auto, apply_manual, auto_plan, fit_layer_top, layer_sense_plan

    layers = sorted({move.layer for move in toolpath.moves if move.deposit})
    first = layers[0] if layers else 0
    step, metadata, done = bead_height_mm, [], 0
    for layer, spacing, points, auto, base, hits, _flag_base in sets:
        cap = _sense_cap(base)
        if auto:
            plan, _hop = auto_plan(toolpath, first, layer, step_mm=step, spacing_mm=spacing, max_points=cap)
        else:
            plan = layer_sense_plan(toolpath, layer, bead_height_mm=bead_height_mm, spacing_mm=spacing,
                                    max_points=cap)
        top = fit_layer_top(toolpath, layer, plan, points, origin=origin, bead_height_mm=step,
                            base=base, hits=hits)
        if auto:
            toolpath, info = apply_auto(toolpath, top, first=first, last=layer,
                                        step_mm=step, bead_height_mm=bead_height_mm)
            done += 1
            info.update(cycle=done, spacing_mm=spacing, step=True)
            step, first = info["growth_mm"], layer + 1
        else:
            toolpath, info = apply_manual(toolpath, top)
        metadata.append(info)
    return toolpath, metadata, {"cycles_done": done, "next_first": first,
                                "step_mm": step, "top_layer": layers[-1] if layers else -1}


def _sha256_file(path) -> str:
    return hashlib.sha256(job_archive.safe_read(path, runs.MAX_FILE_BYTES)).hexdigest()


def _cycle_stations(plan):
    return [{"pass_index": p.pass_index, "arc_mm": float(p.arc_mm),
             "expected": [float(v) for v in p.expected]} for p in plan]


def _cycle_temperature(raw, unit):
    if unit not in ("F", "C"):
        raise ValueError("Temperature unit must be F or C")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Enter both cycle temperatures as finite numbers") from None
    if not math.isfinite(value) or not -40 <= value <= (2500 if unit == "F" else 1400):
        raise ValueError("temperature limit: -40..2500 F or -40..1400 C")
    return value, (value - 32) * 5 / 9 if unit == "F" else value


def _arc_schedule_from_query(query, toolpath):

    from .passes import parse_arc_schedule, resolve_arc_schedule

    raw = query.get("arc_schedule", [""])[0].strip()
    if not raw:
        return None, None
    if query.get("arc", [""])[0].strip():
        return None, "Give either one ASF# or an arc schedule, not both"
    try:
        return resolve_arc_schedule(parse_arc_schedule(raw), toolpath), None
    except ValueError as exc:
        return None, str(exc)


def _weave_from_query(query, toolpath):


    from .passes import parse_weave_schedule, resolve_weave_schedule

    raw = query.get("weave", [""])[0].strip()
    schedule = query.get("weave_schedule", [""])[0].strip()
    if raw and schedule:
        return None, "Give either one WEV# or a weave schedule, not both"
    if schedule:
        try:
            return resolve_weave_schedule(parse_weave_schedule(schedule), toolpath), None
        except ValueError as exc:
            return None, str(exc)
    if not raw:
        return None, None
    _, low, high, message = NUMERIC_LIMITS["weave"]
    if not re.fullmatch(r"[0-9]{1,3}", raw) or not low <= int(raw) <= high:
        return None, message
    return int(raw), None


def _weave_in_query(query) -> bool:
    return any(query.get(key, [""])[0].strip() for key in ("weave", "weave_schedule"))


def _pass_headers(summary: dict) -> dict:

    from .passes import digest

    d = digest(summary.get("pass_table") or [])
    asf = d["asf"][:20]
    out = {"X-Waam-Pass-Count": str(d["count"]),
           "X-Waam-Asf": ",".join(map(str, asf)) + (",..." if len(d["asf"]) > 20 else "")}
    if d["travel_mm_min"]:
        out["X-Waam-Travel"] = "{:g}-{:g}".format(*d["travel_mm_min"])
    weave = summary.get("weave") or []
    if weave:
        out["X-Waam-Weave"] = ",".join(map(str, weave[:20])) + (",..." if len(weave) > 20 else "")
    return out


def _asf_check_comment(arc_file) -> str:
    if isinstance(arc_file, dict) and len(set(arc_file.values())) > 1:
        return "check ASF list + dry run"
    number = next(iter(arc_file.values())) if isinstance(arc_file, dict) else arc_file
    return f"check ASF#{number} + dry run"


def _substrate_provenance(em: dict) -> tuple[str, ...]:


    fit = em.get("substrate_fit")
    if not fit or fit.get("model") != "bilinear":
        return ()
    return (f"plate t{fit['tilt_deg']:.1f} r{fit['max_residual_mm']:.2f}"
            f"/{fit['band_mm']:.1f} s{fit['split_moves']}",)


def _deposit_model(st: dict):
    arc = (st.get("state") or {}).get("arc") or {}
    wire, wfs = arc.get("wire_mm"), arc.get("wfs_m_min")
    return (float(wire), float(wfs)) if wire and wfs else None


def _layers_from_query(query) -> tuple[tuple[int, int] | None, str | None]:

    raw = query.get("layers", [""])[0].strip()
    if not raw:
        return None, None
    match = re.fullmatch(r"(\d{1,4})(?:\s*-\s*(\d{1,4}))?", raw)
    if not match:
        return None, "Layers to print: enter a range such as 0-3, or leave it blank for every layer"
    first = int(match.group(1))
    last = int(match.group(2)) if match.group(2) else first
    if last < first:
        return None, "Layers to print: the first layer must not be above the last"
    return (first, last), None


def _interpass_from_query(query) -> tuple[tuple[float, int] | None, str | None]:

    values = []
    for key, default in (("interpass", 30.0), ("interpass_every", 1)):
        raw = query.get(key, [""])[0].strip()
        if not raw:
            values.append(default)
            continue
        _, low, high, message = NUMERIC_LIMITS[key]
        try:
            value = float(raw)
        except ValueError:
            return None, message
        if (value != value or not low <= value <= high
                or (key == "interpass_every" and not value.is_integer())):
            return None, message
        values.append(int(value) if key == "interpass_every" else value)
    return (values[0], values[1]), None


def _arc_bead_summary(arc, *, bead, lh, beads, thickness, wire, travel, entered_wfs, ornl, engine="ORNL"):


    from .bead_geometry import free_bead_report

    area = arc.bead_area_mm2
    rows = {"beads_across": beads, "fill_width_mm": arc.fill_width_mm, "bead_area_mm2": area}
    notes = []
    if beads > 1:
        lone = arcparams.solve(layer_height_mm=lh, bead_width_mm=bead, travel_mm_min=travel,
                               wire_dia_mm=wire, filler=arc.filler)
        rows["lone_bead_wfs_ipm"] = lone.wfs_ipm
        notes.append(f"Wire feed is per bead: {beads} beads across {thickness:g} mm at the {lh:g} mm "
                     f"Bead height each fill {area:.2f} mm² (thickness x pitch / beads), so "
                     f"{arc.wfs_ipm:.0f} ipm, not the {lone.wfs_ipm:.0f} ipm of a lone {bead:g} mm bead.")
    spacing = ornl.spacing_mm if ornl is not None and ornl.spacing_mm < bead else None
    if ornl is not None:
        notes.append(arcparams.ornl_spacing_note(bead, lh, ornl.stepover_percent, engine=engine))
    if spacing is not None:
        inner = arcparams.solve(layer_height_mm=lh, bead_width_mm=bead, fill_width_mm=spacing,
                                travel_mm_min=travel, wire_dia_mm=wire, filler=arc.filler)
        notes.append(f"{engine[:1].upper() + engine[1:]} overlaps beads {spacing:.2f} mm apart: a bead with "
                     f"neighbours on both sides fills {inner.bead_area_mm2:.2f} mm² ({inner.wfs_ipm:.0f} ipm). The feed "
                     "above is for a lone bead, so overlapped regions build taller than the Bead height.")
    if entered_wfs is not None:
        area = arcparams.deposited_area_mm2(wire, entered_wfs * arcparams.INCH / 1000.0, travel)

        pitch = (area / spacing if spacing is not None
                 else arcparams.predicted_layer_pitch_mm(area, thickness, beads))
        rows.update(entered_wfs_ipm=entered_wfs, entered_area_mm2=area, predicted_pitch_mm=pitch,
                    predicted_pitch_basis=("ORNL infill" if engine == "ORNL" else "Built-in fill") + ", area / spacing"
                    if spacing is not None
                    else "thickness x pitch / beads")
        note = arcparams.pitch_note(pitch, lh)
        if note:
            notes.append(note)
    try:
        free = free_bead_report(area_mm2=area, width_mm=bead, wire_dia_mm=wire)
        rows.update(free_crown_mm=free["crown_mm"], free_pitch_mm=free["pitch_mm"])
    except ValueError:
        notes.append(f"No nominal bead shape for {wire:g} mm wire; section a test bead to predict its crown.")
    return rows, notes


def _dwell_extras_from_query(query) -> tuple[dict | None, str | None]:

    out = {}
    for key, name in (("temp_check_every", "temp_check_every"), ("bead_dwell", "bead_dwell_s")):
        raw = query.get(key, [""])[0].strip()
        _, low, high, message = NUMERIC_LIMITS[key]
        try:
            value = float(raw) if raw else 0.0
        except ValueError:
            return None, message
        if (value != value or not low <= value <= high
                or (key == "temp_check_every" and not value.is_integer())
                or (key == "bead_dwell" and 0 < value < 0.01)):
            return None, message
        out[name] = int(value) if key == "temp_check_every" else value
    return out, None


def _measure_from_query(query) -> tuple[MeasureStop | None, str | None]:

    raw = query.get("measure_every", [""])[0].strip()
    _, low, high, message = NUMERIC_LIMITS["measure_every"]
    try:
        every = float(raw) if raw else 0.0
    except ValueError:
        return None, message
    if not math.isfinite(every) or not low <= every <= high or not every.is_integer():
        return None, message
    raw = query.get("measure_times", ["20, 40, 60"])[0].strip()
    message = ("Reading times after weld: enter up to 10 strictly increasing times from 1 to 3600 s, "
               "separated by commas or spaces, or leave blank")
    try:
        times = tuple(float(value) for value in re.split(r"[,\s]+", raw)) if raw else ()
    except ValueError:
        return None, message
    if (len(times) > 10 or any(not math.isfinite(value) or not 1 <= value <= 3600 for value in times)
            or any(a >= b for a, b in zip(times, times[1:]))):
        return None, message
    flags = {}
    for key, name, default, label in (
            ("measure_pause", "pause", "1", "Pause to measure the bead"),
            ("measure_clean", "clean", "0", "Clean wire at each stop"),
            ("measure_pre_weld", "pre_weld", "1", "Pause for pre-weld temperature")):
        value = query.get(key, [default])[0].strip()
        if value not in ("0", "1"):
            return None, f"{label}: enter 1 (on) or 0 (off)"
        flags[name] = value == "1"
    try:
        return (MeasureStop(every=int(every), readings_s=times, **flags) if every else None), None
    except ValueError as exc:
        return None, str(exc)


TOUCH_ENABLE_RESET_FILE = ".touch-enable-reset.json"


TOUCH_ENABLE_RESET_DEFAULT = {"every": 7, "off_s": 1.0, "settle_s": 0.5}


def _touch_enable_reset(workspace: str) -> dict:


    from .backends.jbi import enable_reset_options
    path = SAVES_DIR / workspace / TOUCH_ENABLE_RESET_FILE
    if not path.is_file():
        return dict(TOUCH_ENABLE_RESET_DEFAULT)
    try:
        if path.stat().st_size > 4096:
            raise ValueError("too large")
        value = json.loads(path.read_text(encoding="utf-8"))
        enable_reset_options(value)
    except (OSError, ValueError) as exc:
        raise ValueError(f"The touch enable reset setting is not usable ({exc}). "
                         "Fix or remove it before exporting a touch job.") from None
    return value


def _clean_first_from_query(query) -> tuple[bool | None, str | None]:
    value = query.get("clean_first", ["0"])[0].strip()
    if value not in ("0", "1"):
        return None, 'Clean wire before the first weld: enter 1 (on) or 0 (off)'
    return value == "1", None


def _test_job_from_query(query) -> tuple[bool | None, str | None]:
    value = query.get("test_job", ["0"])[0].strip()
    if value not in ("0", "1"):
        return None, 'Test job: enter 1 (on) or 0 (off)'
    return value == "1", None


def _cooling_proposal(run: dict | None, query) -> dict:

    from .interpass import cooling_pairs, fit_cooling, fit_decay, propose_dwell

    unit = query.get("unit", ["C"])[0]
    raw_setpoint = query.get("setpoint", [""])[0].strip()
    if not raw_setpoint:
        raise ValueError("Enter a max interpass temperature (the setpoint) to get a dwell proposal")
    try:
        _, setpoint_c = _cycle_temperature(raw_setpoint, unit)
    except ValueError as exc:
        raise ValueError(f"Hottest before the next layer: {exc}") from None
    raw_ambient = query.get("ambient", [""])[0].strip()
    ambient_c = _cycle_temperature(raw_ambient, unit)[1] if raw_ambient else 25.0
    pairs = cooling_pairs(run or {})
    fit_rows = runs.layer_log(run or {})
    try:
        fit = fit_decay(fit_rows, ambient_c=ambient_c)
    except ValueError:
        fit = fit_cooling(pairs, ambient_c=ambient_c)
        fit["basis"] = "cooling_pairs"
        last = pairs[-1]
        start_c, after_c = last["before_c"], last["after_c"]
        basis_note = "Based on Auto before/after interpass temperature pairs."
    else:
        if pairs:
            last = pairs[-1]
            start_c, after_c = last["before_c"], last["after_c"]
        else:
            last = fit["rows"][-1]
            start_c, after_c = last["t0_c"], last["last_c"]
        basis_note = "Based on the pooled median decay tau from the Run data sheet."
    proposal = propose_dwell(fit, start_c=start_c, setpoint_c=setpoint_c, after_c=after_c)
    proposal["notes"].append(basis_note)
    return {"fit": fit, "proposal": proposal, "basis": fit["basis"]}


def _thermal_value(query, key: str, label: str, *, required: bool = False,
                   default: float | None = None) -> float | None:
    raw = query.get(key, [""])[0].strip()
    if not raw:
        if required:
            raise ValueError(f"{label}: enter a finite number")
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label}: enter a finite number") from exc
    if not math.isfinite(value):
        raise ValueError(f"{label}: enter a finite number")
    return value


def _thermal_celsius(query, key: str, label: str, unit: str, *,
                     required: bool = False, default_c: float | None = None) -> float | None:
    value = _thermal_value(query, key, label, required=required)
    if value is None:
        return default_c
    try:
        return _cycle_temperature(value, unit)[1]
    except ValueError as exc:
        raise ValueError(f"{label}: {exc}") from None


def _thermal_run_exports(workspace: str, run: dict) -> tuple[list[dict], list[str]]:
    folder = runs._folder(SAVES_DIR, workspace, run["run"])
    known = {item.get("name") for item in run.get("files", [])}
    exports, notes = [], []
    for item in run.get("files", []):
        name = item.get("name")
        if item.get("kind") not in ("WELD-JOB", "CYCLE-JOB") \
                or not isinstance(name, str) or not name.endswith(".JBI"):
            continue
        sidecar_name = str(Path(name).with_suffix(".json"))
        if sidecar_name not in known or not runs.valid_file_name(run["run"], sidecar_name):
            notes.append(f"Run export {name} has no archived timing sidecar.")
            continue
        try:
            sidecar = runs._read(folder / sidecar_name)
        except (OSError, ValueError, TypeError):
            notes.append(f"Run export {name} has an unreadable timing sidecar.")
            continue
        if isinstance(sidecar, dict):
            exports.append(sidecar)
    return exports, notes


def _thermal_export_number(query: dict, key: str, default: float, *, whole=False) -> float | int:
    raw = query.get(key, default)
    if isinstance(raw, list):
        raw = raw[0] if raw else default
    if raw in (None, ""):
        raw = default
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"archived {key} is not numeric") from exc
    if not math.isfinite(value) or value < 0 or (whole and value != int(value)):
        raise ValueError(f"archived {key} is invalid")
    return int(value) if whole else value


def _thermal_export_bounds(sidecar: dict, available: tuple[int, int]) -> tuple[int, int]:
    summary = sidecar.get("summary") or {}
    bounds = summary.get("layers") if isinstance(summary, dict) else None
    if (isinstance(bounds, list) and len(bounds) == 2
            and all(type(value) is int for value in bounds)):
        return bounds[0], bounds[1]
    cycle = sidecar.get("cycle") or {}
    if isinstance(cycle, dict) and all(type(cycle.get(key)) is int
                                       for key in ("first", "last")):
        return cycle["first"], cycle["last"]
    query = sidecar.get("query") or {}
    raw = query.get("layers", "") if isinstance(query, dict) else ""
    if isinstance(raw, list):
        raw = raw[0] if raw else ""
    match = re.fullmatch(r"(\d{1,4})(?:\s*-\s*(\d{1,4}))?", str(raw).strip())
    if match:
        return int(match.group(1)), int(match.group(2) or match.group(1))
    return available


def _thermal_layer_timing(logged: dict, exports: list[dict],
                          available: tuple[int, int]) -> dict:
    layer = logged.get("layer")
    logged_at = logged.get("at")
    for sidecar in reversed(exports):
        first, last = _thermal_export_bounds(sidecar, available)
        if not first <= layer <= last:
            continue
        exported_at = sidecar.get("exported_at")
        if isinstance(logged_at, str) and isinstance(exported_at, str) \
                and exported_at > logged_at:
            continue
        try:
            query = sidecar.get("query") or {}
            if not isinstance(query, dict):
                raise ValueError("archived query is missing")
            bead = _thermal_export_number(query, "bead_dwell", 0.0)
            interpass = _thermal_export_number(query, "interpass", 30.0)
            every = _thermal_export_number(query, "interpass_every", 1, whole=True)
            measure_every = _thermal_export_number(query, "measure_every", 0, whole=True)
            if every < 1:
                raise ValueError("archived interpass cadence is invalid")
            stops = sidecar.get("measure_stops")
            if stops is None and isinstance(sidecar.get("summary"), dict):
                stops = sidecar["summary"].get("measure_stops", [])
            if not isinstance(stops, list):
                raise ValueError("archived measurement stops are invalid")
            stop = next((entry for entry in stops if isinstance(entry, dict)
                         and entry.get("after_layer") == layer), None)
            park = logged.get("park_travel_s_est")
            if stop is not None:
                park = stop.get("park_travel_s_est")
            elif measure_every:
                raise ValueError("the programmed measurement stop is missing")
            if isinstance(park, bool) or not isinstance(park, (int, float)) \
                    or not math.isfinite(park) or park < 0:
                raise ValueError("arc-off-to-reading travel time is missing")
            return {"bead_dwell_s": float(bead), "interpass_s": float(interpass),
                    "interpass_every": every, "park_travel_s_est": float(park)}
        except ValueError as exc:
            raise ValueError(str(exc)) from None
    raise ValueError("no archived export covers this layer")


def _thermal_timed_log(run: dict, exports: list[dict], passes: list[dict]
                       ) -> tuple[list[dict], dict, list[str]]:
    layers = [row["layer"] for row in passes]
    available = min(layers), max(layers)
    rows, timing, notes = [], {}, []
    for logged in runs.layer_log(run):
        key = logged.get("layer"), logged.get("pass")
        if key[0] not in layers:
            notes.append(f"Layer {key[0]} was left out of the run thermal fit: "
                         "it is not in this slice.")
            continue
        try:
            details = _thermal_layer_timing(logged, exports, available)
        except (TypeError, ValueError) as exc:
            notes.append(f"Layer {key[0]} was left out of the run thermal fit: "
                         f"its exported timing could not be reconstructed ({exc}).")
            continue
        rows.append({**logged, "park_travel_s_est": details["park_travel_s_est"]})
        timing[key] = details
    return rows, timing, notes


def _thermal_observations(run: dict, passes: list[dict], decay: dict,
                          timing: dict) -> list[dict]:
    source = {(row.get("layer"), row.get("pass")): row
              for row in run.get("layer_log", [])}
    pass_rows = {row["layer"]: row["passes"] for row in passes}
    observations = []
    for fitted in decay.get("used", []):
        key = fitted.get("layer"), fitted.get("pass")
        logged = source.get(key)
        layer_passes_ = pass_rows.get(key[0])
        programmed = timing.get(key)
        if (logged is None or logged.get("pre_weld") is None or not layer_passes_
                or programmed is None):
            continue
        selected = layer_passes_
        if key[1] is not None:
            if type(key[1]) is not int or not 1 <= key[1] <= len(layer_passes_):
                continue
            selected = [layer_passes_[key[1] - 1]]
        unit = logged.get("unit")
        start = float(logged["pre_weld"])
        if unit == "F":
            start = (start - 32.0) * 5.0 / 9.0
        elif unit != "C":
            continue
        arc_s = math.fsum(row["arc_s"] for row in selected)
        between = selected[:-1]
        wall_s = arc_s + math.fsum(row["gap_s"] for row in between)
        wall_s += programmed["bead_dwell_s"] * sum(row["bead_dwell"]
                                                    for row in between)
        observations.append({"layer": key[0], "start_c": start,
                             "pass": key[1], "end_c": fitted["t0_c"], "arc_s": arc_s,
                             "wall_s": wall_s})
    return observations


def _thermal_heating_observations(run: dict, passes: list[dict], timing: dict,
                                  ambient_c: float) -> list[dict]:
    fitted, cooling = [], {}
    for logged in run.get("layer_log", []):
        key = logged.get("layer"), logged.get("pass")
        programmed = timing.get(key)
        readings = logged.get("readings")
        if (programmed is None or logged.get("pre_weld") is None or not isinstance(readings, dict)
                or logged.get("interpass_held") is True):
            continue
        samples = []
        for raw_seconds, raw_value in readings.items():
            try:
                seconds, value = float(raw_seconds), float(raw_value)
            except (TypeError, ValueError, OverflowError):
                continue
            if (not math.isfinite(seconds) or seconds < 0 or not math.isfinite(value)
                    or isinstance(raw_value, bool)):
                continue
            if logged.get("unit") == "F":
                value = (value - 32.0) * 5.0 / 9.0
            elif logged.get("unit") != "C":
                continue
            if value > ambient_c:
                samples.append((seconds, value))
        if not samples:
            continue
        seconds, end_c = min(samples)
        fitted.append({"layer": key[0], "pass": key[1], "t0_c": end_c})
        offset = 0.0 if logged.get("readings_basis") == "arc_off" else programmed["park_travel_s_est"]
        cooling[key] = offset + seconds
    observations = _thermal_observations(run, passes, {"used": fitted}, timing)
    for row in observations:
        row["cooling_s"] = cooling[(row["layer"], row["pass"])]
    return observations


def _thermal_plan(st: dict, query: dict, run: dict | None = None, *,
                  run_exports: list[dict] | None = None,
                  run_export_notes: list[str] | None = None) -> dict:
    from .interpass import fit_decay
    from .thermal_plan import DEFAULT, ThermalModel, fit_lumped, layer_passes, schedule

    unit = query.get("unit", ["C"])[0].strip().upper()
    if unit not in ("C", "F"):
        raise ValueError("Temperature unit must be F or C")
    target = _thermal_celsius(query, "target_preweld", "Temperature to start each layer at", unit,
                              required=True)
    peak = _thermal_celsius(query, "max_peak", "Hottest allowed", unit)
    ambient = _thermal_celsius(query, "ambient", "Ambient", unit, default_c=30.0)
    power = _thermal_value(query, "power_w", "Power", default=DEFAULT.power_w)
    if power is None or power <= 0:
        raise ValueError("Power must be a positive finite number")
    requested = query.get("model", ["default"])[0].strip().lower()
    if requested not in ("default", "run"):
        raise ValueError("Model must be default or run")

    toolpath = st.get("toolpath")
    params = (st.get("request") or {}).get("params") or {}
    try:
        travel = float(params.get("travel", 175.0))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("The sliced travel speed is invalid; slice the part again") from exc
    passes = layer_passes(toolpath, travel_mm_min=travel)
    pass_layers = passes["layers"] if isinstance(passes, dict) else passes
    copies = passes.get("copies", 1) if isinstance(passes, dict) else 1
    model_notes = list(run_export_notes or [])
    effective_model = "default"
    fit_valid = True
    fit_reasons = []
    model = ThermalModel(DEFAULT.C_j_per_k, DEFAULT.tau_s, ambient, power, DEFAULT.source)
    if requested == "run":
        try:
            if not run:
                raise ValueError("no run is open")
            if copies > 1:
                raise ValueError("run fits do not identify which interleaved copy was measured")
            timed_rows, timing, timing_notes = _thermal_timed_log(
                run, run_exports or [], pass_layers
            )
            model_notes.extend(timing_notes)
            timed_run = {**run, "layer_log": timed_rows}
            try:
                decay = fit_decay(timed_rows, ambient_c=ambient)
            except ValueError as exc:
                if not str(exc).startswith("Decay fit needs at least 1 usable row"):
                    raise
                observations = _thermal_heating_observations(
                    timed_run, pass_layers, timing, ambient
                )
                if len(observations) < 2:
                    raise ValueError(f"{exc}; fewer than 2 usable layer heating observations") from None
                fitted = fit_lumped({"layers": observations}, power_w=power, ambient_c=ambient)
                model_notes.append("fitted from layer heating only (no timed decay readings)")
            else:
                observations = _thermal_observations(timed_run, pass_layers, decay, timing)
                if not observations:
                    raise ValueError("no fitted decay row has a pre-weld reading that matches this slice")
                fitted = fit_lumped({"layers": observations, "decay": decay},
                                    power_w=power, ambient_c=ambient)
            fit_valid = bool(fitted.get("valid", True))
            if not fit_valid:
                fit_reasons.extend(fitted.get("reasons") or fitted.get("notes", []))
            source = (f"Active run {run.get('run', 'unknown')} fit from "
                      f"{fitted['count']} layer observation(s)")
            model = ThermalModel(fitted["C_j_per_k"], fitted["tau_s"],
                                 ambient, power, source)
            effective_model = "run"
            model_notes.append("Run-fit heating time uses the archived export's bead dwell, "
                               "interpass cadence, and measurement travel timing.")
            model_notes.extend(fitted.get("notes", []))
        except (TypeError, ValueError) as exc:
            fit_valid = True
            fit_reasons = []
            model_notes.append(f"Fit this run could not be used ({exc}); using DEFAULT.")

    planned = schedule(model, passes, start_c=ambient, target_preweld_c=target,
                       max_peak_c=peak)
    valid = fit_valid and bool(planned.get("valid", True))
    reasons = list(fit_reasons)
    if not planned.get("valid", True):
        reasons.extend(planned.get("reasons") or planned.get("notes", []))
    row_keys = (("layer", "copy", "start_c", "peak_c", "end_c", "next_preweld_c")
                if copies > 1 else
                ("layer", "start_c", "peak_c", "end_c", "next_preweld_c"))
    rows = [{key: row[key] for key in row_keys} for row in planned["rows"]]
    answer = {
        "model": {"key": effective_model, "C": model.C_j_per_k, "tau": model.tau_s,
                  "ambient": model.ambient_c, "power": model.power_w,
                  "source": model.source, "notes": model_notes},
        "layer_dwell_s": planned["layer_dwell_s"],
        "bead_dwell_s": planned["bead_dwell_s"],
        "rows": rows,
        "max_peak_c": planned["max_peak_c"],
        "added_time_s": planned["total_added_s"],
        "notes": planned["notes"],
        "valid": valid,
        "reasons": list(dict.fromkeys(reasons)),
    }
    if copies > 1:
        answer["copies"] = copies
    return answer


_THERMAL_TRACE_KEYS = ("thermal_target", "thermal_peak", "thermal_model",
                       "thermal_c", "thermal_tau")


def _thermal_trace_from_query(query) -> tuple[dict | None, str | None]:
    present = [key for key in _THERMAL_TRACE_KEYS if key in query]
    if not present:
        return None, None
    if len(present) != len(_THERMAL_TRACE_KEYS):
        return None, "Thermal plan trace must include target, peak, model, C and tau"
    model = query["thermal_model"][0].strip().lower()
    if model not in ("default", "run"):
        return None, "Thermal plan model must be default or run"
    values = {}
    for key in ("thermal_target", "thermal_peak", "thermal_c", "thermal_tau"):
        try:
            value = float(query[key][0])
        except (TypeError, ValueError, OverflowError):
            return None, f"{key} must be a finite number"
        if not math.isfinite(value):
            return None, f"{key} must be a finite number"
        values[key] = value
    if not -273.15 < values["thermal_target"] <= 2500 \
            or not -273.15 < values["thermal_peak"] <= 2500:
        return None, "Thermal plan temperatures must be above absolute zero and at most 2500 C"
    if values["thermal_c"] <= 0 or values["thermal_tau"] <= 0:
        return None, "Thermal plan C and tau must be positive"
    target = f"{values['thermal_target']:.4g}"
    peak = f"{values['thermal_peak']:.4g}"
    comment = f"THERMAL PRE {target}C PEAK {peak}C"
    if len(comment) + 2 > 32:
        comment = (f"THERMAL PRE {values['thermal_target']:.0f}C "
                   f"PEAK {values['thermal_peak']:.0f}C")
    if len(comment) + 2 > 32:
        return None, "Thermal plan temperatures are too long for the job comment"
    return {**values, "thermal_model": model, "comment": comment}, None


RUN_SHEET_IN_BUILD = ("This run belongs to a saved build. Open that build from Builds in the workbench "
                      "and use its Run data sheet.")

RUN_SHEET_FINISHED = ("This build's run is finished, so its Run data sheet takes no more entries. "
                      "Its measurements are in Run logs: {link}. To weld again, open the build and use "
                      "Copy settings to new build in 1 Setup › Build session.")
BUILD_UNREADABLE = "This saved build's record could not be read. Its files are kept; ask the owner to recover it."


def _run_sheet_data(workspace: str, record: dict | None) -> tuple[list[dict], list[str]]:
    record = record or {}
    rows = {}
    times = set()

    def blank(layer, park=None):
        return {"layer": layer, "pass": None, "unit": "C", "pre_weld": None,
                "readings": {}, "park_travel_s_est": park, "height_mm": None,
                "height_source": None, "width_mm": None, "note": ""}

    files = record.get("files", [])
    export = next((item for item in reversed(files)
                   if item["kind"] in ("WELD-JOB", "CYCLE-JOB") and item["name"].endswith(".JBI")), None)
    if export:
        name = str(Path(export["name"]).with_suffix(".json"))
        if name in {item["name"] for item in files} and runs.valid_file_name(record["run"], name):
            sidecar = runs._read(runs._folder(SAVES_DIR, workspace, record["run"]) / name)
            summary = sidecar.get("summary") or {}
            stops = sidecar.get("measure_stops", summary.get("measure_stops", []))
            bounds = summary.get("layers") or []
            last = bounds[-1] if bounds else (sidecar.get("cycle") or {}).get("last")
            if type(last) is not int or last < 0:
                last = max((stop["after_layer"] for stop in stops
                            if type(stop.get("after_layer")) is int), default=-1)
            for layer in range(last + 1):
                rows[layer, None] = blank(layer)
            for stop in stops:
                layer = stop.get("after_layer")
                if type(layer) is not int or not 0 <= layer <= last:
                    continue
                rows[layer, None] = blank(layer, stop.get("park_travel_s_est"))
                times.update(float(t) for t in stop.get("readings_s", []))
    growth = {}
    for cycle in record.get("cycles", []):
        info = {**(cycle.get("summary") or {}), **cycle}
        layers = info.get("layers", [])
        value = info.get("growth_mm")
        if (len(layers) == 2 and type(value) in (int, float) and math.isfinite(value)
                and 0 <= value <= 200):
            growth[layers[1]] = value
    for saved in runs.layer_log(record):
        rows[saved["layer"], saved.get("pass")] = dict(saved)
        times.update(float(t) for t in saved.get("readings", {}))
    for row in rows.values():
        if row["height_mm"] is None and row["layer"] in growth:
            row.update(height_mm=growth[row["layer"]], height_source="sense",
                       height_unsaved=True)
    ordered = sorted(rows.values(), key=lambda row: (row["layer"], -1 if row["pass"] is None else row["pass"]))
    return ordered, [str(int(t)) if t.is_integer() else str(t) for t in sorted(times)]


def run_slice(params: dict, stl_bytes: bytes | None, workspace: str = "local",
              email: str | None = None, *, prepared: dict | None = None,
              registration_action: str | None = None, build_id: str | None = None) -> dict:


    with _ws_lock(workspace, build_id):
        st = _state(workspace, build_id)


        st["registration_pending"] = bool(params.get("substrate_registration")) and not _plate_registers(params)
        try:
            return _run_slice(params, stl_bytes, workspace, email, prepared=prepared, build_id=build_id)
        except Exception:

            pending = bool(st.get("registration_pending"))
            if st.get("state") and bool(st["state"]["meta"].get("registration_pending")) != pending:
                state = dict(st["state"], meta=dict(st["state"]["meta"], registration_pending=pending))
                step_gates.embed(state)
                st["state"] = state
                st["html"] = render_studio(state, hosted=_HOSTED_ASSETS)
            raise


def _run_slice(params: dict, stl_bytes: bytes | None, workspace: str = "local",
               email: str | None = None, *, prepared: dict | None = None, build_id: str | None = None,
               candidate: dict | None = None, fit_only: bool = False) -> dict:


    import numpy as np

    def number(key, default):
        _, low, high, message = NUMERIC_LIMITS[key]
        try:
            value = float(params.get(key, default))
        except (ValueError, TypeError, OverflowError):
            raise ValueError(message) from None
        if not np.isfinite(value) or not low <= value <= high:
            raise ValueError(message)
        return value

    def count(key, default):
        value = number(key, default)
        if not value.is_integer():
            raise ValueError(NUMERIC_LIMITS[key][3])
        return int(value)

    slicer_engine = str(params.get("slicer", "builtin"))
    if slicer_engine not in ("builtin", "ornl"):
        raise ValueError("Slicer: choose builtin or ornl")
    lh = number("lh", 2.9)
    tilt = number("tilt", 0.0)
    seam = number("seam", 25.0) if slicer_engine == "builtin" else 25.0
    bead = number("bead", 8.6)
    margin = number("margin", 5.0)
    name = str(params.get("name", "workbench part"))
    want_cell = _SHOW_CELL and params.get("cell", "1") != "0"
    selected_cell = str(params.get("cell_profile", _DEFAULT_CELL_PROFILE))
    if selected_cell not in ("lc50s", "hc10"):
        raise ValueError("Cell profile: choose lc50s or hc10")
    if selected_cell == "hc10" and not want_cell:
        raise ValueError("AW-HC preview requires the cell layer; enable cell geometry")
    hc_cleaner = str(params.get("hc_cleaner", cell_hc.DEFAULT_CLEANER))
    if hc_cleaner not in ("none", "yaskawa", "tregaskiss", "binzel"):
        raise ValueError("HC cleaner: choose none, yaskawa, tregaskiss or binzel")
    hc_preview = want_cell and selected_cell == "hc10"
    if hc_preview and params.get("correct") == "1":
        raise ValueError("AW-HC clearance is not calibrated; adjust its nominal placement manually")
    ox = number("ox", 0.0)
    oy = number("oy", 0.0)
    gap = number("oz", 0.0)
    substrate = number("sub", 6.35)

    demo_shape = None if params.get("kind") == "stl" else str(params.get("shape", demos.DEFAULT_DEMO))
    bead_length = number("bead_length", 101.6) if demo_shape == "bead" else 101.6
    bead_count = count("bead_count", 1) if demo_shape == "bead" else 1
    bead_pitch = number("bead_pitch", 25.0) if demo_shape == "bead" else 25.0
    wall_length = number("wall_length", 150.0) if demo_shape == "wall" else 150.0
    wall_layers = count("wall_layers", 6) if demo_shape == "wall" else 6
    wall_thickness = number("wall_thickness", 0.0) if demo_shape == "wall" else 0.0
    overhang_options = None
    if demo_shape in demos.OVERHANG_SHAPES:
        from .slicer import parse_angle_schedule


        overhang_options = dict(length_mm=number("overhang_length", 80.0)) if demo_shape == "overhang" else dict(
            diameter_mm=number("overhang_diameter", 100.0),
            direction=str(params.get("overhang_direction", "inward")), bead_width_mm=bead,
            seam_deg_per_layer=seam)
        overhang_options.update(layers=count("overhang_layers", 15),
                                base_layers=count("overhang_base", 3),
                                angle_deg=number("overhang_angle", 45.0))

        schedule = parse_angle_schedule(str(params.get("overhang_schedule") or ""))
        if schedule:
            overhang_options["schedule"] = schedule
        if str(params.get("overhang_follow_growth", "0")) == "1":
            overhang_options["follow_growth"] = True
            overhang_options["max_step_mm"] = number("overhang_step_cap", 1.0)
    copies = count("copies", 1) if demo_shape in ("wall", "bead") else 1
    fill_on = False
    if slicer_engine == "builtin" and params.get("kind") == "stl":
        if str(params.get("fill", "off")) not in ("off", "on"):
            raise ValueError("Solid fill: choose off or on")
        fill_on = params.get("fill") == "on"
    path_opts = _path_options(params, number, count, copies=copies,
                              stl=params.get("kind") == "stl" and slicer_engine == "builtin" and not fill_on,
                              thick_wall=demo_shape == "wall" and wall_thickness > 0)
    stepover_target = None if path_opts["stepover_target"] is None else path_opts["stepover_target"] / 100.0
    bop = None
    if demo_shape == "bop":
        from . import bop_layout

        raw_layout = params.get("bop_layout") or ""
        bop = bop_layout.from_json(raw_layout) if raw_layout else bop_layout.default_layout()
    bead_set = (demo_shape == "bead" and bead_count > 1) or (
        bop is not None and len(bop_layout.welded(bop)) > 1)
    substrate_margin = number("substrate_margin", 5.0)
    registered = None
    sensed_plate = False
    layer_senses = _layer_senses(params.get("layer_sense", ""), workspace=workspace,
                                 build_id=build_id, email=email)
    if layer_senses and (not want_cell or selected_cell != "lc50s"):
        raise ValueError("Layer touch sets need the LC50S cell")
    if layer_senses and copies > 1:
        raise ValueError("Layer touch does not support interleaved copies yet; station planning assumes one part")
    if layer_senses and bead_set:
        raise ValueError("A bead set's beads sit side by side, not on each other, so a layer touch "
                         "cannot re-seat the next bead. Touch the plate with Sense the surface instead")
    if layer_senses and params.get("correct") == "1":
        raise ValueError("The part is already printed where it is; automatic placement correction cannot move it")
    registration_raw = params.get("substrate_registration", "")
    if registration_raw:
        from .sensed import SensedPlate
        from .substrate import from_request


        try:
            version = json.loads(registration_raw).get("version")
        except (ValueError, TypeError, AttributeError):
            version = None
        sensed_plate = version == 3


        single_bead = demo_shape == "bead" and bead_count == 1 and copies == 1
        if not want_cell or selected_cell != "lc50s":
            raise ValueError("Sensed substrate placement requires the LC50S cell" if sensed_plate
                             else "Four-corner registration requires the LC50S cell")
        if version == 1 and not single_bead:
            raise ValueError("A ruler-gap (version 1) registration locates one bead only. "
                             "Re-register the corners with the TOOL 0 tip distance to seat this part")
        if params.get("correct") == "1":
            if sensed_plate:
                raise ValueError("Use the substrate offsets to move this part within its measured corners")
            raise ValueError("Use the substrate offsets to move this bead within its measured corners")
        if not sensed_plate and single_bead and params.get("thermal", "off") != "off":
            raise ValueError("Turn interpass simulation off for the registered single-bead test")
        registered = from_request(registration_raw, substrate)
        sensed_plate = isinstance(registered, SensedPlate)
        if candidate is not None:

            candidate["registration_ok"] = True
    filler = str(params.get("filler", arcparams.DEFAULT_FILLER))
    wire = number("wire", arcparams.DEFAULT_WIRE_DIA_MM)
    travel = number("travel", 175.0)
    entered_wfs = number("wfs", 0) if str(params.get("wfs", "")).strip() else None

    weld_ctwd_mm = number("ctwd", 0) if str(params.get("ctwd") or "").strip() else None
    ctwd_value, ctwd_delta, ctwd_notes = weld_ctwd.resolve(weld_ctwd_mm)
    yaw = number("yaw", 0.0)
    rot_x, rot_y = number("rotX", 0.0), number("rotY", 0.0)
    lay_flat = str(params.get("lay_flat", "0"))
    if lay_flat not in ("0", "1"):
        raise ValueError("lay_flat must be 0 or 1")
    if params.get("kind") != "stl" and (rot_x or rot_y or lay_flat == "1"):
        raise ValueError("Place on face requires an STL mesh; demo paths have no solid faces")
    orient_part = params.get("kind") == "stl" and bool(rot_x or rot_y or tilt or lay_flat == "1")
    orientation_key = (rot_x, rot_y, tilt, lay_flat)
    if orient_part:
        gap = 0.0
    if prepared is not None and prepared.get("orientation_key") != orientation_key:
        prepared = None
    shape_settings = (bead_length, travel, bead_count, bead_pitch, wall_length, wall_layers, wall_thickness,
                      bop and bop_layout.to_json(bop), path_opts["travel_order"], path_opts["bead_order"],
                      stepover_target, overhang_options)
    if prepared is not None and prepared.get("shape_settings") != shape_settings:
        prepared = None
    ornl_options = fill_options = None
    if slicer_engine == "ornl":
        if params.get("kind") != "stl":
            raise ValueError("Upload a closed solid STL to slice with ORNL")
        ornl_options = ornl.Options(layer_height_mm=lh, bead_width_mm=bead, feed_mm_min=travel,
                                    **_solid_options(params, number))
    elif fill_on:
        fill_options = native_fill.FillOptions(bead_width_mm=bead, **_solid_options(params, number))
        native_fill.require()
    solid = ornl_options or fill_options
    if filler not in arcparams.FILLERS:
        raise ValueError("Wire metal: choose one from the list")
    if want_cell:
        margin = max(margin, 5.0)
    fixture = params.get("fixture")
    if fixture not in (None, "0", "1"):
        raise ValueError("fixture must be 0 (removed) or 1 (installed)")
    if params.get("repair", "1") not in ("0", "1"):
        raise ValueError("repair must be 0 or 1")


    thermal_mode = params.get("thermal", "off")
    cooling_policy = params.get("cooling", "adaptive")
    if thermal_mode not in ("off", "illustrative", "profile"):
        raise ValueError("Thermal scenario must be off, illustrative or profile")
    if cooling_policy not in ("adaptive", "continuous"):
        raise ValueError("Cooling plan must be adaptive or continuous")
    if thermal_mode != "off" and bead_set:
        raise ValueError("The interpass simulation models a stacked wall; turn it off for a set of beads")
    wall_beads = arcparams.wall_beads(wall_thickness, bead, lh,
                                      stepover_fraction=stepover_target) if wall_thickness else None
    copy_spacing = None
    copy_lift = 5.0
    if demo_shape in ("wall", "bead"):
        if demo_shape == "bead":
            copy_width = bead + (bead_count - 1) * bead_pitch
        else:
            copy_width = max(bead, wall_thickness)
        copy_spacing = number("copy_spacing", copy_width + 30.0)
        if copies > 1 and copy_spacing < copy_width + 10.0 - 1e-9:
            raise ValueError(f"Space between copies: enter at least {copy_width + 10.0:g} mm "
                             "to leave 10 mm between part footprints")
        if copies > 1:
            copy_lift = number("travel_lift", 5.0)
    if thermal_mode != "off" and copies > 1:
        raise ValueError("The illustrative interpass simulation does not support interleaved copies; "
                         "turn it off and use the Thermal plan after slicing")
    if thermal_mode != "off" and wall_beads and wall_beads.count > 1:
        raise ValueError(f"The interpass simulation cannot model {wall_beads.count} beads per layer: its "
                         "bead response and support check have no side-by-side overlap or remelting, so "
                         "the second bead's height and support would be wrong. Turn it off for a thicker wall "
                         "(deployment documentation)")
    thermal_profile = None
    if thermal_mode != "off":
        from .interpass import Profile, illustrative_profile

        if thermal_mode == "illustrative":
            thermal_profile = illustrative_profile(bead, lh, travel, filler=filler,
                                                   wire_mm=wire, substrate_mm=substrate)
        else:
            raw = params.get("thermal_profile", "")
            if not isinstance(raw, str) or not raw or len(raw.encode("utf-8")) > 12000:
                raise ValueError("Upload a thermal response profile (JSON, at most 12000 bytes)")
            try:
                thermal_profile = Profile.from_dict(json.loads(raw))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Thermal profile: {exc}") from exc
            for field, value in dict(bead_width_mm=bead, layer_height_mm=lh,
                                      deposition_mm_min=travel, wire_dia_mm=wire,
                                      substrate_mm=substrate).items():
                if not np.isclose(getattr(thermal_profile, field), value, rtol=0, atol=1e-6):
                    raise ValueError(f"Thermal profile {field} does not match the current build")
            if thermal_profile.filler != filler:
                raise ValueError("Thermal profile filler does not match the current build")

    part_mesh = None
    stl_info = None
    slicing = {"engine": "builtin", "label": "Thin-wall contours"}
    plain = None
    if prepared is not None:
        toolpath = prepared["toolpath"]
        plain = prepared.get("plain")
        part_mesh = prepared["mesh"]
        stl_info = prepared["stl_info"]
        slicing = prepared.get("slicing", slicing)
    elif params.get("kind") == "stl":


        try:
            tri = parse_stl(stl_bytes or b"")
            if not len(tri) or not np.isfinite(tri).all():
                raise ValueError("empty or non-finite mesh")
        except (ValueError, TypeError, struct.error, OverflowError):
            raise ValueError(
                "Choose a binary or ASCII STL file."
            ) from None
        try:


            with np.errstate(over="raise", invalid="raise", divide="raise"):
                tri, resolved_units, unit_scale = scale_stl_to_mm(
                    tri, str(params.get("units", "auto"))
                )
                if not np.isfinite(tri).all():
                    raise FloatingPointError


                orientation = None
                if orient_part:
                    tri, orientation = place_on_face(tri, rot_x, rot_y, legacy_tilt=tilt)
                else:
                    tri = transform(tri, rotate_deg=tilt, axis="y")
                if not np.isfinite(tri).all():
                    raise FloatingPointError
                part_mesh = tri
                if ornl_options is not None:
                    toolpath, slicing = ornl.slice_mesh(tri, ornl_options)
                else:
                    n_layers = round(float(tri[:, :, 2].max()) / lh)
                    if n_layers > MAX_LAYERS:


                        raise ValueError(
                            f"This part needs {n_layers} layers at {lh:g} mm; the limit "
                            f"is {MAX_LAYERS}. Increase the bead height, or check "
                            "the units of the 3D file if the part is larger than expected."
                        )
                    try:
                        toolpath = slice_mesh(tri, layer_height_mm=lh, feed_mm_min=travel,
                                              seam_rotation_deg_per_layer=seam, fill=fill_options)
                    except native_fill.FillError:
                        raise
                    except ValueError as exc:


                        raise ValueError(
                            f"No layers came out of this STL at {lh:g} mm per layer. It may be drawn in metres or "
                            "inches: set STL units to match it (or Auto detect), check that the mesh is closed, or lower the bead height. "
                            f"Details: {exc}"
                        ) from exc
                    if fill_options is not None:
                        slicing = {"engine": "builtin", "label": "Contours and infill", **toolpath.meta["fill"]}
                    if path_opts["travel_order"] == "2opt":
                        plain, toolpath = toolpath, _least_travel_slice(
                            tri, toolpath, layer_height_mm=lh, feed_mm_min=travel,
                            seam_rotation_deg_per_layer=seam)
                size = tri.max(axis=(0, 1)) - tri.min(axis=(0, 1))
        except ArithmeticError:
            raise ValueError(
                "STL geometry is outside the supported range. "
                "Check the units and export a binary or ASCII STL from your CAD"
            ) from None
        stl_info = {
            "requested_units": str(params.get("units", "auto")),
            "resolved_units": resolved_units,
            "scale_to_mm": unit_scale,
            "size_mm": [round(float(v), 3) for v in size],
        }
        if orientation is not None:
            stl_info["orientation"] = orientation
    else:
        shape = str(params.get("shape", demos.DEFAULT_DEMO))
        if shape == "bead":
            if bead_count > 1 and bead_pitch < bead + 1.0:
                raise ValueError(f"Bead pitch: {bead_pitch:g} mm leaves no gap between "
                                 f"{bead:g} mm wide beads; enter at least {bead + 1.0:g} mm")
            toolpath = demos.demo_bead(length_mm=bead_length, layer_height_mm=lh, feed_mm_min=travel,
                                       count=bead_count, pitch_mm=bead_pitch)
        elif shape == "bop":
            presets = {row["id"]: row for row in _bead_presets()}
            rows = bop_layout.schedule(bop, bead_width_mm=bead, feed_mm_min=travel, presets=presets)
            toolpath = demos.build_bop(bop, layer_height_mm=lh, feed_mm_min=travel, presets=presets,
                                       bead_width_mm=bead)
            slicing = {"engine": "builtin", "label": "Bead-on-plate layout", "bop": {
                "beads": [{k: r[k] for k in ("label", "layer", "length_mm", "preset", "asf", "travel_mm_min",
                                             "width_mm", "start", "end")} for r in rows],
                "pivot": list(bop_layout.pivot(bop))}}
        elif shape in demos.OVERHANG_SHAPES:
            toolpath = demos.build(shape, layer_height_mm=lh, feed_mm_min=travel, **overhang_options)
            slicing = {"engine": "builtin",
                       "label": "Fixed-table overhang test" if shape == "overhang" else "Fixed-table overhang ring",
                       "overhang": dict(toolpath.meta["overhang"])}
        else:
            if shape == "wall" and wall_thickness:

                toolpath = multi_bead_wall(wall_length, wall_layers, lh, thickness_mm=wall_thickness,
                                           bead_width_mm=bead, bead_order=path_opts["bead_order"],
                                           stepover_fraction=stepover_target)
                if path_opts["bead_order"] != "serpentine" or stepover_target is not None:
                    plain = demos.with_feed(multi_bead_wall(wall_length, wall_layers, lh, thickness_mm=wall_thickness,
                                                            bead_width_mm=bead), travel)
            else:
                options = dict(length_mm=wall_length, layers=wall_layers, thickness_mm=wall_thickness,
                               bead_width_mm=bead) if shape == "wall" else {}


                toolpath = demos.build(shape, layer_height_mm=lh, **options)

            toolpath = demos.with_feed(toolpath, travel)
            if shape == "wall" and wall_beads and (wall_beads.count > 1 or wall_beads.note):
                slicing = {"engine": "builtin", "label": "Side-by-side wall beads",
                           "wall": {"beads": wall_beads.count, "spacing_mm": wall_beads.spacing_mm,
                                    "fraction": wall_beads.fraction, "optimum": wall_beads.optimum,
                                    "thickness_mm": wall_thickness, "note": wall_beads.note}}

    if not any(m.deposit for m in toolpath.moves):
        detail = ""
        if stl_info is not None:
            dims = " x ".join(f"{v:g}" for v in stl_info["size_mm"])
            detail = f" (interpreted size {dims} mm)"
        raise ValueError(
            "No layers came out of this STL at "
            f"{lh:g} mm per layer{detail}. It may be drawn in metres or inches: set STL units to match it "
            "(or Auto detect), check that the mesh is closed, or lower the bead height"
        )

    if bop is not None:
        corners = None
        if registered is not None:

            corners = (registered.corners + np.array(slicing["bop"]["pivot"]) - [ox, oy]).tolist()
        slicing = dict(slicing, bop=dict(slicing["bop"], warnings=bop_layout.check(
            bop, slicing["bop"]["beads"], corners=corners)))
    prepared = {"toolpath": toolpath, "mesh": part_mesh, "stl_info": stl_info, "slicing": slicing,
                "orientation_key": orientation_key, "shape_settings": shape_settings, "plain": plain}
    wall_report = toolpath.meta.get("wall_beads")

    before = (plain or toolpath) if _path_in_force(path_opts) else None
    if copies > 1:
        middle = (copies - 1) / 2.0
        offsets = [(0.0, (index - middle) * copy_spacing) for index in range(copies)]
        toolpath = interleave([toolpath] * copies, offsets, lift_mm=copy_lift,
                              bead_height_mm=lh, copy_order=path_opts["copy_order"])
        if before is not None:
            before = interleave([before] * copies, offsets, lift_mm=copy_lift, bead_height_mm=lh)
    toolpath, part_mesh = rotate_part(toolpath, part_mesh, yaw)
    if before is not None:
        before, _ = rotate_part(before, None, yaw)


    toolpath = _apply_path_options(toolpath, path_opts)
    path_meta = toolpath.meta
    bounds = footprint(toolpath, part_mesh, bead)


    bottom = min(p[2] for p in toolpath.deposit_points())
    if part_mesh is not None:
        part_mesh = part_mesh + np.array([0.0, 0.0, bottom - float(part_mesh[:, :, 2].min())])


    scene = Scene()
    robot = scene_meshes = None
    origin = None
    cell_note = "cell layer off"
    profile_meta = None
    if registered is not None:
        from . import cell_lc

        if version == 1 and (len(toolpath.moves) != 2 or toolpath.moves[0].deposit or not toolpath.moves[1].deposit):
            raise ValueError("Registered substrate placement supports one deposited bead segment only")
        origin = registered.origin.copy()
        if part_mesh is not None:
            points = np.asarray(toolpath.deposit_points())
            mesh_pivot = (points[:, :2].min(0) + points[:, :2].max(0)) / 2
            part_mesh = part_mesh.copy()
            part_mesh[:, :, :2] = (part_mesh[:, :, :2] - mesh_pivot + [ox, oy]) @ registered.basis[:2, :2].T
            part_mesh[:, :, 2] += float(registered.datum(*origin[:2])) - origin[2] - bottom + gap
        fit_report = registered.fit_report(toolpath, ox=ox, oy=oy, bead_width=bead, edge_margin=substrate_margin,
                                           bottom=bottom, gap=gap)
        toolpath = registered.place(toolpath, ox=ox, oy=oy, bottom=bottom, gap=gap,
                                   bead_width=bead, edge_margin=substrate_margin)

        surface_fit = None if sensed_plate else {
            **registered.surface_record(),
            "split_moves": int(toolpath.meta.get("surface_split_moves", 0)),
            "chord_lift_mm": float(toolpath.meta.get("surface_chord_lift_mm", 0.0))}
        bottom = 0.0
        fixture_present = cell_lc.TRAINING_BLOCK_ON_PLATTER if fixture is None else fixture == "1"
        scene = cell_lc.lc_scene(origin, training_block=fixture_present)
        scene.substrates.append(registered.shifted(origin))
        scene.part_fixed = (*cell_lc.LC_PART_FIXED, registered.name)
    elif want_cell and not hc_preview:
        from . import cell_lc


        origin = np.array(cell_lc.DEFAULT_PART_ORIGIN, dtype=float)
        origin[1] += 120.0


        origin[0] += ox
        origin[1] += oy
        low, high = placement_limits(bounds)

        origin[:2] = np.clip(origin[:2], low, high)
        origin = cell_lc.snap_origin_to_platter(
            float(origin[0]), float(origin[1]), substrate_mm=substrate,
            first_deposit_z_mm=bottom, gap_mm=gap)
        fixture_present = cell_lc.TRAINING_BLOCK_ON_PLATTER if fixture is None else fixture == "1"
        scene = cell_lc.lc_scene(origin, training_block=fixture_present)
    elif hc_preview:

        profile_meta = cell_hc.profile(hc_cleaner)
        origin = cell_hc.place_origin(bounds, ox=ox, oy=oy, bottom=bottom,
                                     substrate=substrate, gap=gap)
        fixture_present = False

    if fit_only:


        return {"ok": True, "fit": fit_report if registered is not None else None,
                "plate": registered is not None, "layers": len(toolpath.layers()), "_prepared": prepared}

    toolpath, layer_meta, auto_meta = _replay_layer_senses(
        toolpath, layer_senses, origin=origin, bead_height_mm=lh)


    torch = TorchModel() if hc_preview else TorchModel.yaskawa_accufast_45()


    repair_options = dict(bead_width_mm=bead, bead_height_mm=lh,
                          margin_mm=margin, enabled=params.get("repair", "1") == "1")
    if hc_preview:


        violations, correction = None, None
    else:
        corrected = repair_travels(toolpath, torch, scene, **repair_options)
        initial_origin = None if origin is None else origin.copy()
        searched = 0

        static_hits = [v for v in blocking(corrected.violations) if not v.obstacle.startswith("bead(")]
        if want_cell and params.get("correct") == "1" and static_hits:
            for xy in placement_candidates(bounds, origin):
                candidate_origin = np.array([*xy, origin[2]])
                candidate_scene = cell_lc.lc_scene(candidate_origin, training_block=fixture_present)
                trial = repair_travels(toolpath, torch, candidate_scene, **repair_options)
                searched += 1
                if not blocking(trial.violations):
                    trial.before = corrected.before
                    corrected, origin, scene = trial, candidate_origin, candidate_scene
                    break
        toolpath, violations = corrected.toolpath, corrected.violations
        correction = corrected.summary()
        correction["placements_checked"] = searched
        correction["relocated"] = bool(want_cell and not np.allclose(origin, initial_origin))
        correction["obstacles"] = sorted({v.obstacle for v in blocking(violations)})
        if ctwd_delta:

            _, ctwd_value, ctwd_delta, violations, hanging, ctwd_notes = weld_ctwd.checked(
                toolpath, weld_ctwd_mm, torch=torch, scene=scene, **{
                    k: v for k, v in repair_options.items() if k != "enabled"}, contact_ok=CONTACT_OK)
            correction["obstacles"] = sorted({v.obstacle for v in blocking(violations)})
            if hanging:
                ctwd_notes = [*ctwd_notes, "Export will refuse: " + weld_ctwd.hang_refusal(hanging, ctwd_delta)]
    toolpath.copies = copies

    def served_like(tp):

        if registered is not None:
            tp = registered.place(tp, ox=ox, oy=oy, bottom=min(p[2] for p in tp.deposit_points()), gap=gap,
                                  bead_width=bead, edge_margin=substrate_margin)
        if hc_preview or not repair_options["enabled"]:
            return tp
        return repair_travels(tp, torch, scene, **repair_options).toolpath

    path_report = _path_report(path_opts, path_meta, wall_report, None if before is None else {
        "before": _travel_estimate(before, served_like), "after": _travel_estimate(toolpath)})

    print_estimate = print_time.slice_estimate(toolpath)
    placement = None
    effective_params = {k: str(params[k]) for k in _REQUEST_KEYS if params.get(k) is not None}
    if weld_ctwd_mm is None:
        effective_params.pop("ctwd", None)

    for key in ("rotX", "rotY", "lay_flat"):
        effective_params.pop(key, None)
    if orient_part:
        effective_params.update(rotX=str(rot_x), rotY=str(rot_y), lay_flat=lay_flat, oz="0.0")


    for key, value in dict(kind=params.get("kind", "wall"),
                           shape=params.get("shape", demos.DEFAULT_DEMO),
                           lh=lh, bead=bead, sub=substrate, oz=gap, yaw=yaw,
                           tilt=tilt, seam=seam, filler=filler, wire=wire,
                           travel=travel, repair=params.get("repair", "1"),
                           thermal=thermal_mode, cooling=cooling_policy, slicer=slicer_engine,
                           cell_profile=selected_cell, hc_cleaner=hc_cleaner).items():
        effective_params.setdefault(key, str(value))
    for key in ("bead_length", "bead_count", "bead_pitch", "wall_length", "wall_layers", "wall_thickness",
                "overhang_length", "overhang_layers", "overhang_base", "overhang_angle",
                "overhang_follow_growth", "overhang_step_cap",
                "overhang_diameter", "overhang_direction", "overhang_schedule",
                "copies", "copy_spacing", "bop_layout", *PATH_DEFAULTS):
        effective_params.pop(key, None)
    effective_params.update({key: str(value) for key, value in _path_in_force(path_opts).items()})
    if bop is not None:

        effective_params.update(bop_layout=bop_layout.to_json(bop), bop_beads=json.dumps(
            [{k: b[k] for k in ("label", "layer", "length_mm", "asf", "preset", "travel_mm_min")}
             for b in slicing["bop"]["beads"]], separators=(",", ":")))
    if demo_shape == "bead":
        effective_params.update(bead_length=str(bead_length), substrate_margin=str(substrate_margin),
                                bead_count=str(bead_count), bead_pitch=str(bead_pitch))
    elif demo_shape == "wall":
        effective_params.update(wall_length=str(wall_length), wall_layers=str(wall_layers),
                                wall_thickness=str(wall_thickness))
    elif demo_shape in demos.OVERHANG_SHAPES:
        effective_params.update({"overhang_" + key: str(overhang_options[name]) for key, name in
                                 (("length", "length_mm"), ("diameter", "diameter_mm"), ("direction", "direction"),
                                  ("layers", "layers"), ("base", "base_layers"), ("angle", "angle_deg"))
                                 if name in overhang_options})
        if overhang_options.get("schedule"):
            from .slicer import format_angle_schedule


            effective_params["overhang_schedule"] = format_angle_schedule(overhang_options["schedule"])
        if overhang_options.get("follow_growth"):
            effective_params.update(overhang_follow_growth="1", overhang_step_cap=str(overhang_options["max_step_mm"]))
    if copies > 1:
        effective_params.update(copies=str(copies), copy_spacing=str(copy_spacing))
        effective_params["travel_lift"] = str(copy_lift)
    if solid is not None:
        effective_params.update(contours=str(solid.contours), stepover=str(solid.stepover_percent),
                                infill=solid.pattern, infill_angle=str(solid.angle_deg),
                                infill_rotation=str(solid.angle_rotation_deg),
                                travel_lift=str(solid.travel_lift_mm), pass_order=solid.pass_order)
    if fill_options is not None:
        effective_params["fill"] = "on"
    else:
        effective_params.pop("fill", None)
    effective_params["margin"] = str(margin)
    if want_cell:

        deposit_points = np.asarray(prepared["toolpath"].deposit_points())
        pivot = (deposit_points[:, :2].min(axis=0) + deposit_points[:, :2].max(axis=0)) / 2
    if hc_preview:
        effective_params.update(ox=str(origin[0] - cell_hc.DEFAULT_PART_ORIGIN[0]),
                                oy=str(origin[1] - cell_hc.DEFAULT_PART_ORIGIN[1]), fixture="0")
        center_offsets = (cell_hc.TABLE_XY_MIN + cell_hc.TABLE_XY_MAX - bounds[0] - bounds[1]) / 2 - cell_hc.DEFAULT_PART_ORIGIN[:2]
        placement = {"origin": origin.tolist(), "bottom_z": bottom,
                     "pivot": pivot.tolist(), "center_offsets": center_offsets.tolist(),
                     "footprint": [bounds[0].tolist(), bounds[1].tolist()],
                     "fixture": False, "surface": "AW-HC nominal table", "planning_only": True}
        scene_meshes = cell_hc.scene_meshes(origin, cleaner=hc_cleaner)
        if len(toolpath.moves) <= ROBOT_SHADOW_MAX_MOVES:
            robot = cell_hc.hc_robot_shadow(toolpath, origin, include_meshes=not _HOSTED_ASSETS)
            miss = robot.get("unreachable", 0)
            cell_note = (f"AW-HC preview: {len(toolpath.moves)} poses, {miss} unreachable. "
                         "Nominal cell geometry; clearance not evaluated.")
        else:
            cell_note = (f"AW-HC vendor layout; arm hidden ({len(toolpath.moves)} moves > "
                        f"{ROBOT_SHADOW_MAX_MOVES}); clearance not evaluated")
    elif want_cell:
        effective_params.update(ox=str(ox if registered is not None else origin[0] - cell_lc.DEFAULT_PART_ORIGIN[0]),
                                oy=str(oy if registered is not None else origin[1] - cell_lc.DEFAULT_PART_ORIGIN[1] - 120.0),
                                fixture="1" if fixture_present else "0")
        if registered is not None:
            center_offsets = np.zeros(2)
        else:
            center_limits = placement_limits(bounds)
            center_offsets = (center_limits[0] + center_limits[1]) / 2 - np.array(
                [cell_lc.DEFAULT_PART_ORIGIN[0], cell_lc.DEFAULT_PART_ORIGIN[1] + 120.0])
        placement = {"origin": origin.tolist(), "bottom_z": bottom,
                     "pivot": pivot.tolist(), "center_offsets": center_offsets.tolist(),
                     "footprint": [bounds[0].tolist(), bounds[1].tolist()],
                     "fixture": fixture_present}
        scene_meshes = cell_lc.lc_scene_meshes(origin, training_block=fixture_present)
        if registered is not None:
            scene_meshes = dict(scene_meshes)
            scene_meshes[registered.name] = registered.shifted(origin).mesh().reshape(-1).tolist()
            placement.update(surface="Registered substrate", plane_basis=registered.basis.T.tolist(),
                             display_pivot=(registered.basis[:, :2] @ [ox, oy] + [0, 0, gap]).tolist())
            if sensed_plate:
                xy = registered.basis[:2, :2] @ [ox, oy]
                placement["display_pivot"] = [*xy.tolist(), float(registered.shifted(origin).datum(*xy)) + gap]
        if len(toolpath.moves) <= ROBOT_SHADOW_MAX_MOVES:
            robot = cell_lc.robot_shadow(toolpath, origin, include_meshes=not _HOSTED_ASSETS)
            miss = robot.get("unreachable", 0)
            cell_note = f"cell + robot ({len(toolpath.moves)} poses, {miss} unreachable)"
        else:
            cell_note = f"cell shown, arm hidden ({len(toolpath.moves)} moves > {ROBOT_SHADOW_MAX_MOVES})"
    stop = blocking(violations or [])
    if placement is not None:
        requested_xy = {"ox": ox, "oy": oy}
        accepted_xy = {key: float(effective_params[key]) for key in requested_xy}
        placement["requested_offsets"] = requested_xy
        placement["accepted_offsets"] = accepted_xy
        if any(abs(requested_xy[key] - accepted_xy[key]) > 1e-7 for key in requested_xy):
            reason = ("Clearance correction moved the part" if correction and correction.get("relocated") else
                      "The footprint was kept inside the platter" if not hc_preview else
                      "The footprint was kept inside the nominal table")
            placement["adjustment"] = (
                f"{reason}: requested X {ox:.3f}, Y {oy:.3f} mm; "
                f"accepted X {accepted_xy['ox']:.3f}, Y {accepted_xy['oy']:.3f} mm. "
                "Review the accepted position in Place before continuing.")


    arc = None
    arc_warnings: list[str] = []
    schedule = None
    beads_across = wall_beads.count if wall_beads else 1
    filled = wall_thickness if beads_across > 1 else bead
    bead_rows: dict = {}
    try:
        arc = arcparams.solve(
            layer_height_mm=lh, bead_width_mm=bead, fill_width_mm=filled / beads_across,
            travel_mm_min=travel, wire_dia_mm=wire, filler=filler,
        )
        arc_warnings = arcparams.warnings(arc)
        bead_rows, bead_notes = _arc_bead_summary(
            arc, bead=bead, lh=lh, beads=beads_across, thickness=filled, wire=wire, travel=travel,
            entered_wfs=entered_wfs, ornl=solid, engine="ORNL" if fill_options is None else "the built-in fill")
        arc_warnings = bead_notes + arc_warnings
        schedule = Schedule.ramp(
            0, max(0, len(toolpath.layers()) - 1),
            wfs=arc.wfs_ipm, volts=arc.volts_suggested,
        )
    except ValueError as exc:
        arc_warnings = [str(exc)]

    arc_payload = None if arc is None else {
        "key": arc.filler,
        "filler": arc.filler_label,
        "wire_mm": arc.wire_dia_mm,
        "wfs_m_min": arc.wfs_m_min,
        "wfs_ipm": arc.wfs_ipm,
        "deposition_kg_h": arc.deposition_kg_h,
        "amps_est": arc.current_estimate_a,
        "volts_est": arc.volts_suggested,
        "heat_kj_mm": arc.heat_input_kj_mm(),
        **bead_rows,
    }
    thermal = {"status": "not_configured", "planning_only": True}
    if thermal_profile is not None:
        from .thermal_remote import simulate_configured

        try:
            thermal_toolpath, thermal_bottom = toolpath, bottom
            if registered is not None:
                from dataclasses import replace


                thermal_toolpath = replace(toolpath, moves=[replace(move, z=move.z - move.seat)
                                                           for move in toolpath.moves])
                thermal_bottom = cell_lc.lowest_weld_z(thermal_toolpath)


            thermal = simulate_configured(thermal_toolpath, thermal_profile, policy=cooling_policy,
                               substrate_z_mm=thermal_bottom - lh - (gap if want_cell else 0.0))
        except ValueError as exc:


            thermal = {"status": "unavailable", "planning_only": True, "error": str(exc)}
    display_toolpath, display_violations = toolpath, violations
    physical_shift_z = float(registered.physical_shift_robot[2]) if registered is not None else 0.0
    if physical_shift_z:
        from dataclasses import replace

        display_toolpath = replace(toolpath, moves=[replace(move, z=move.z + physical_shift_z) for move in toolpath.moves])
        display_violations = [replace(v, point=(v.point[0], v.point[1], v.point[2] + physical_shift_z)) for v in violations]
        placement["bottom_z"] += physical_shift_z
        placement["display_pivot"][2] += physical_shift_z
        if part_mesh is not None:
            part_mesh = part_mesh + [0, 0, physical_shift_z]
    from .slicer import mesh_is_closed, process_notes, shape_notes


    side_by_side = (solid.stepover_percent if solid is not None and (solid.contours > 1 or solid.pattern != "none")
                    else 100.0 * wall_beads.fraction if wall_beads and wall_beads.count > 1 else None)
    notes_path = toolpath if toolpath.meta.get("overhang", {}).get("follow_growth") else prepared["toolpath"]
    if notes_path.meta.get("overhang", {}).get("follow_growth"):
        slicing = dict(slicing, overhang=dict(notes_path.meta["overhang"]))

    shape = (shape_notes(notes_path, bead_height_mm=lh, bead_width_mm=bead,
                         outline_only=fill_options is None and mesh_is_closed(part_mesh))
             if params.get("kind") == "stl" and ornl_options is None and part_mesh is not None
             and not notes_path.meta.get("overhang") else [])
    slice_notes = shape + process_notes(notes_path, bead_height_mm=lh, stepover_percent=side_by_side,
                                        unfilled_strip=slicing.get("unfilled_strip"), bead_width_mm=bead,
                                        **({} if fill_options is None else
                                           {"engine": "The built-in fill", "narrow_sections": slicing.get("narrow_sections")}))
    if slice_notes:
        slicing = dict(slicing, process_notes=slice_notes)
    if shape:
        slicing = dict(slicing, shape_notes=shape)
    state = build_state(
        display_toolpath,
        schedule=schedule,
        arc=arc_payload,
        arc_warnings=arc_warnings,
        thermal=thermal,
        shape=None if params.get("kind") == "stl" else str(params.get("shape", demos.DEFAULT_DEMO)),
        title=name,
        violations=display_violations,
        scene=scene,
        torch=torch,
        tooling_available=not hc_preview,
        cell_profile=profile_meta,
        cell_name=cell_hc.LABEL if hc_preview else ("ArcWorld LC50S" if want_cell else "workbench"),
        robot=robot,
        scene_meshes=scene_meshes,
        scene_reference_boxes=cell_hc.reference_boxes(origin, cleaner=hc_cleaner) if hc_preview else None,
        part_mesh=part_mesh,
        workbench=True,
        workspace=workspace,
        email=email,
        stl_info=stl_info,
        placement=placement,
        correction=correction,
        request_params=effective_params,
        slicing=slicing,
        ornl_status=ornl.availability(),
        fill_status=native_fill.availability(),
    )
    state["meta"]["gen"] = candidate["gen"] if candidate is not None else _bump_gen(workspace, build_id)
    if build_id is not None:
        state["meta"]["build_id"] = build_id
    state["meta"]["registration_pending"] = False


    state["meta"]["cell_available"] = bool(_SHOW_CELL)
    state["meta"]["substrate"] = registered.metadata() if registered is not None else None
    if registered is not None and surface_fit is not None:
        state["meta"]["substrate"]["surface_fit"] = surface_fit
    edge_rule = _edge_rule(fit_report, toolpath.meta) if registered is not None else {}
    if edge_rule:


        state["meta"]["substrate"]["edge_rule"] = edge_rule
        if surface_fit is not None:
            surface_fit.update(edge_rule)
    state["meta"]["layer_sense"] = layer_meta


    from . import layer_history
    if layer_history.is_reference(params.get("layer_sense", "")):
        state["meta"]["layer_sense_inputs"] = [entry._asdict() for entry in layer_senses]
    state["meta"]["auto"] = auto_meta
    if registered is not None:
        state["meta"]["substrate"]["surface_setup"] = registered.setup_metadata(
            cell_lc.PLATTER_FACE_Z,
            (cell_lc.FACEPLATE_X, cell_lc.FACEPLATE_Y + cell_lc.PLATTER_DIMENSIONS[0] / 2),
        )
    state["meta"]["registration_ctwd_mm"] = TorchModel.yaskawa_accufast_45().stackup.ctwd_mm
    state["meta"]["weld_ctwd"] = {"mm": ctwd_value, "default_mm": weld_ctwd.default_mm(),
                                  "delta_mm": ctwd_delta, "notes": ctwd_notes}
    state["meta"]["bead_predict"] = _slice_bead_prediction(
        wire=wire, wfs=entered_wfs if entered_wfs is not None else (arc.wfs_ipm if arc else None),
        wfs_basis="the entered Wire feed speed" if entered_wfs is not None else _SOLVED_WFS,
        travel=travel, filler=filler, ctwd=ctwd_value, bead=bead, lh=lh,
        wall_thickness=wall_thickness if wall_beads else 0.0,
        stepover=ornl_options.stepover_percent if ornl_options else None, thermal=thermal,
        layout=bead_predict.Layout(wall_beads.spacing_mm, wall_beads.count, wall_thickness,
                                   f"{wall_beads.count} beads across the {wall_thickness:g} mm wall at the "
                                   f"{path_opts['stepover_target']:g}% stepover target")
        if stepover_target is not None and wall_beads.count > 1 else
        bead_predict.layout_for(bead, lh, ornl_stepover_pct=fill_options.stepover_percent, spacing_label=FILL_SPACING)
        if fill_options is not None else None)
    if path_report:
        state["meta"]["toolpath_opt"] = path_report
    state["meta"]["print_time"] = print_estimate
    if registered is not None:
        state["torch"]["command_from_physical_z_mm"] = -physical_shift_z

    gates = step_gates.embed(state)
    if _HOSTED_ASSETS:
        state = web_assets.transport_state(state)
    page = render_studio(state, hosted=_HOSTED_ASSETS)
    st = _state(workspace, build_id) if candidate is None else candidate
    with _LOCK:
        st["toolpath"] = toolpath
        st["prepared"] = prepared
        st["html"] = page
        st["state"] = state
        st["registration_pending"] = False


        st["request"] = {
            "params": effective_params,
            "stl": stl_bytes if params.get("kind") == "stl" else None,
        }


        st["emit"] = {
            "cell_profile": selected_cell,


            "fixture": bool(want_cell and fixture_present),
            "origin": origin,
            "scene": scene if want_cell else None,
            "torch": torch,
            "bead": bead,
            "bead_height": lh,
            "margin": margin,
            "part": name,
            "substrate_registration": registration_raw,

            "substrate_fit": surface_fit if registered is not None else None,
            "bead_set": bead_set,
            "copies": copies,
            "weld_ctwd_mm": weld_ctwd_mm,
        }
    return {
        "ok": True,
        "state": state,
        "moves": len(toolpath.moves),
        "layers": len(toolpath.layers()),
        "violations": None if hc_preview else len(violations),
        "blocking": None if hc_preview else len(stop),
        "clearance_checked": not hc_preview,
        "cell": cell_note,
        "origin": None if origin is None else [round(float(v), 1) for v in origin],
        "arc": None if arc is None else {
            "filler": arc.filler_label,
            "wire_mm": arc.wire_dia_mm,
            "wfs_m_min": round(arc.wfs_m_min, 2),
            "wfs_ipm": round(arc.wfs_ipm, 0),
            "deposition_kg_h": round(arc.deposition_kg_h, 2),
            "amps_est": round(arc.current_estimate_a, 0),
            "volts_est": round(arc.volts_suggested, 1),
            "heat_kj_mm": round(arc.heat_input_kj_mm(), 3),
            "travel_mm_min": arc.travel_mm_min,
        },
        "arc_warnings": arc_warnings,
        "thermal": thermal,
        "slicing": slicing,
        "unreachable": (robot or {}).get("unreachable", 0),
        "stl": stl_info,
        "placement": placement,
        "correction": correction,
        "toolpath_opt": path_report,
        "print_time": print_estimate,
        "step_gates": gates,
    }


def plate_preview(params: dict) -> dict:


    import numpy as np

    raw = params.get("substrate_registration") or ""
    if not isinstance(raw, str) or not raw:
        raise ValueError("Enter the four corners, then Calculate & apply surface.")
    try:
        version = json.loads(raw).get("version")
    except (ValueError, TypeError, AttributeError):
        version = None
    want_cell = _SHOW_CELL and params.get("cell", "1") != "0"
    if not want_cell or str(params.get("cell_profile", _DEFAULT_CELL_PROFILE)) != "lc50s":
        raise ValueError("Sensed substrate placement requires the LC50S cell" if version == 3
                         else "Four-corner registration requires the LC50S cell")
    _, low, high, message = NUMERIC_LIMITS["sub"]
    try:
        thickness = float(params.get("sub", 6.35))
    except (ValueError, TypeError, OverflowError):
        raise ValueError(message) from None
    if not np.isfinite(thickness) or not low <= thickness <= high:
        raise ValueError(message)
    from . import cell_lc
    from .substrate import from_request

    registered = from_request(raw, thickness)
    data = registered.metadata()
    data["surface_setup"] = registered.setup_metadata(
        cell_lc.PLATTER_FACE_Z, (cell_lc.FACEPLATE_X, cell_lc.FACEPLATE_Y + cell_lc.PLATTER_DIMENSIONS[0] / 2))
    return {"ok": True, "substrate": json.loads(json.dumps(data, default=float)),
            "registration_ctwd_mm": TorchModel.yaskawa_accufast_45().stackup.ctwd_mm}


def _plate_registers(params: dict) -> bool:

    if not params.get("substrate_registration"):
        return False
    try:
        plate_preview(params)
    except ValueError:
        return False
    return True


def run_placement(params: dict, workspace="local", email=None, *, build_id=None):

    params = dict(params)
    action = params.pop("registration_action", None)
    if action not in (None, "apply", "clear"):
        raise ValueError("Choose apply or clear for the substrate registration action")
    if action is not None and ("substrate_registration" not in params or
                               bool(params["substrate_registration"]) != (action == "apply")):
        raise ValueError("The substrate registration action must match its corner record")
    allowed = {"ox", "oy", "oz", "yaw", "rotX", "rotY", "lay_flat", "tilt",
               "sub", "fixture", "repair", "correct", "substrate_registration", "substrate_margin", "bead_length",
               "bead_count", "bead_pitch", "copies", "copy_spacing", "layer_sense"}
    if set(params) - allowed:
        raise ValueError("Placement accepts only position, rotation, substrate, fixture and correction settings")


    with _ws_lock(workspace, build_id):
        with _LOCK:
            st = _STATES.get(_state_key(workspace, build_id)) or {}
            source, request = st.get("prepared"), st.get("request")
        if not source or not request:
            raise ValueError("Slice a part before moving it")
        merged = dict(request["params"], **params)
        return run_slice(merged, request["stl"], workspace, email, prepared=source,
                         registration_action=action, build_id=build_id)


def _default_page(workspace: str, email: str | None = None) -> str:
    st = _state(workspace)
    if st["html"] is None:
        run_slice({"kind": "wall", "name": "Demo wall"}, None,
                  workspace, email)
    return st["html"]


ACCOUNTS = accounts.Store()


WEBAUTHN = passkeys.WebAuthnStore()

UI_PREFERENCES = ui_preferences.Store()

SESSION_COOKIE = "waam_sid"

VERIFY_COOKIE = "waam_verify"
LOGIN_COOKIE = "waam_login"


SIGN_IN_PATH = "/signin"

GUEST_COOKIE = "waam_guest"


GUEST_TTL_S = 6 * 3600
MAX_GUESTS = 64


GUEST_ALLOWED = frozenset({"/", "/api/slice", "/api/place", "/api/whoami", "/api/bead-presets",
                           "/api/bead-predict", "/api/reload-notice"})
_GUESTS: dict[str, float] = {}
_GUEST_LOCK = threading.Lock()


_NOTIFIED_PENDING: set[str] = set()
_NOTIFIED_LOCK = threading.Lock()


def _new_guest() -> str:
    gid = secrets.token_urlsafe(9)
    now = time.time()
    with _GUEST_LOCK:
        for old in [g for g, t in _GUESTS.items() if now - t > GUEST_TTL_S]:
            _GUESTS.pop(old, None)
            _forget_workspace(_guest_workspace(old))
        while len(_GUESTS) >= MAX_GUESTS:
            oldest = min(_GUESTS, key=_GUESTS.get)
            _GUESTS.pop(oldest, None)
            _forget_workspace(_guest_workspace(oldest))
        _GUESTS[gid] = now
    return gid


def _guest_workspace(gid: str) -> str:


    return "guest-" + _sanitize_workspace(gid)[:12]


def _live_guest(gid: str | None) -> bool:
    if not gid:
        return False
    with _GUEST_LOCK:
        created = _GUESTS.get(gid)
        if created is None:
            return False
        if time.time() - created > GUEST_TTL_S:


            _GUESTS.pop(gid, None)
            _forget_workspace(_guest_workspace(gid))
            return False
    return True


def forget_guests() -> None:

    with _GUEST_LOCK:
        for gid in list(_GUESTS):
            _forget_workspace(_guest_workspace(gid))
        _GUESTS.clear()
SIGN_IN_ALIASES = ("/signin", "/sign-in", "/login")


def _refresh_auth() -> oidc.AuthConfig | None:


    global _AUTH, _AUTH_STAMP
    try:
        st = oidc._auth_config_file().stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    with _AUTH_LOCK:
        if stamp == _AUTH_STAMP:
            oidc.set_session_authority(_AUTH)
            return _AUTH
        if stamp is None:
            _AUTH, _AUTH_STAMP = None, None
            oidc.set_session_authority(None)
            return None
        cfg = oidc.load_auth_config()
        _AUTH_STAMP = stamp
        if cfg is None and _AUTH is not None:
            print("  .waam-auth.json is unusable - keeping the last good sign-in config",
                  flush=True)
            oidc.set_session_authority(_AUTH)
            return _AUTH
        _AUTH = cfg
        oidc.set_session_authority(cfg)
        return _AUTH


def _stamp(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _refresh_tokens() -> dict[str, str]:


    global _TOKENS, _TOKENS_STAMP
    stamp = (_stamp(_tokens_file()), _stamp(_token_file()))
    with _TOKENS_LOCK:
        if stamp == _TOKENS_STAMP:
            return _TOKENS
        fresh: dict[str, str] = {}
        f = _tokens_file()
        torn = False
        if f.exists():
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
                for tok, info in (raw.get("tokens") or {}).items():
                    if tok and isinstance(tok, str):
                        name = info.get("name", "") if isinstance(info, dict) else ""
                        fresh[tok] = _sanitize_workspace(str(name))
            except (OSError, ValueError):
                torn = True
        if torn:
            print("  .waam-tokens.json is unreadable - keeping the last good "
                  "roster", flush=True)
            _TOKENS_STAMP = stamp
            return _TOKENS

        for tok in (_TOKEN_EXPLICIT, _read_shared_token()):
            if tok and tok not in fresh:
                fresh[tok] = "default"
        _TOKENS, _TOKENS_STAMP = fresh, stamp
        return _TOKENS


def _read_shared_token() -> str | None:
    f = _token_file()
    if not f.exists():
        return None
    try:
        return f.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _speed_fix_note(saved: dict, params: dict) -> str | None:


    if saved.get("v_unit") == "mm/s" or params.get("cell_profile") != "lc50s":
        return None
    try:
        ran = 6.0 * float(params.get("travel", 175.0))
    except ValueError:
        return None
    entered = params.get("travel", "175")
    params["travel"] = f"{ran:g}"
    return (f"Saved before the travel-speed fix: its Travel of {entered} mm/min ran at "
            f"{ran:g} mm/min on the LC, so it loads as {ran:g}. Save it again to keep that.")


def _workspace_for_email(email: str) -> str:


    local, _, domain = email.partition("@")
    stem = _sanitize_workspace(f"{local}_at_{domain}")[:33].rstrip("_") or "user"
    return f"{stem}_{hashlib.sha256(email.encode('utf-8')).hexdigest()[:6]}"


def _workspace_owners() -> dict[str, set[str]]:


    cfg = _refresh_auth()
    emails = set()
    try:
        emails.update(ACCOUNTS.emails())
    except accounts.AccountError:
        pass
    if cfg is not None:
        emails |= set(cfg.users) | set(cfg.approved) | set(cfg.admins)
    owners: dict[str, set[str]] = {}
    for email in emails:
        e = str(email).strip().lower()
        if "@" not in e:
            continue
        chosen = str(((cfg.users.get(e) if cfg is not None else None) or {}).get("name") or "").strip()
        owners.setdefault(_sanitize_workspace(chosen) if chosen else _workspace_for_email(e), set()).add(e)
    return owners


def _approval(cfg: oidc.AuthConfig, email: str, workspace: str,
              known: bool, why: str) -> tuple[str | None, bool, str]:


    if cfg.approval_required and email not in cfg.approved:
        return None, False, "pending"
    return workspace, known, why


def _sso_decision(cfg: oidc.AuthConfig, email: str,
                  verified: bool) -> tuple[str | None, bool, str]:


    e = (email or "").strip().lower()
    if not e or "@" not in e:
        return None, False, "no-email"
    domain = e.rsplit("@", 1)[1]


    if e in cfg.blocked or domain in cfg.blocked:
        return None, False, "blocked"
    entry = cfg.users.get(e)
    if entry is not None:
        chosen = str(entry.get("name") or "").strip()
        return (_sanitize_workspace(chosen) if chosen else _workspace_for_email(e)), True, "roster"
    if domain in cfg.allow_domains and verified:
        return _approval(cfg, e, _workspace_for_email(e), True, "domain")
    if domain in cfg.allow_domains and not cfg.open_signin:
        return None, False, "unverified"
    if cfg.open_signin:
        return _approval(cfg, e, _workspace_for_email(e), False, "open")
    return None, False, "unknown"


def _may_register(cfg: oidc.AuthConfig, email: str) -> bool:


    e = (email or "").strip().lower()
    if "@" not in e:
        return False
    if e in cfg.blocked or e.rsplit("@", 1)[1] in cfg.blocked:
        return False
    if cfg.users.get(e) is not None:
        return True
    return cfg.verify_email and e.rsplit("@", 1)[1] in cfg.allow_domains


def _cookie_value(handler: BaseHTTPRequestHandler, name: str) -> str | None:
    raw = handler.headers.get("Cookie")
    if not raw:
        return None
    try:
        jar = SimpleCookie(raw)
    except Exception:
        return None
    return jar[name].value if name in jar else None


def _auth(handler: BaseHTTPRequestHandler, query: dict) -> tuple[str, str | None] | None:


    handler.waam_who = {"outcome": "ok", "email": None, "known": None}
    cfg = _refresh_auth()
    if cfg is not None:
        sid = _cookie_value(handler, SESSION_COOKIE)
        sess = oidc.session_for(sid)
        if sess is not None:
            valid = secrets.compare_digest(sess.get("authority", ""), oidc.session_authority(cfg))
            if valid and cfg.local:
                try:
                    account = ACCOUNTS.get(sess["email"])
                except accounts.AccountError:
                    raise oidc.SessionStoreError() from None
                valid = account is not None and secrets.compare_digest(
                    sess.get("credential", ""), accounts.credential_revision(account))
            if not valid:
                oidc.drop_session(sid)
                handler.waam_who = {"outcome": "REFUSED-session", "email": None, "known": False}
                return None
            workspace, known, why = _sso_decision(cfg, sess["email"], sess["verified"])
            if workspace is None:


                oidc.drop_session(sid)
                handler.waam_who = {"outcome": f"REFUSED-{why}",
                                    "email": sess["email"], "known": False}
                return None
            else:
                handler.waam_who = {"outcome": "ok-sso", "email": sess["email"],
                                    "known": known}
                return (workspace, None)


    if cfg is not None:
        gid = _cookie_value(handler, GUEST_COOKIE)
        if _live_guest(gid):
            handler.waam_who = {"outcome": "ok-guest", "email": None,
                                "known": False, "guest": True}
            return (_guest_workspace(gid), None)


    tokens = _refresh_tokens() if _TOKEN_GATE else _TOKENS
    if not tokens and not _TOKEN_GATE:
        return ("local", None)


    candidates = []
    qk = query.get("k", [None])[0]
    if qk:
        candidates.append(qk)
    hk = handler.headers.get("X-Waam-Token")
    if hk:
        candidates.append(hk)
    cookie_tok = _cookie_value(handler, "waam")
    if cookie_tok:
        candidates.append(cookie_tok)
    for cand in candidates:
        cb = cand.encode("utf-8", "surrogatepass")
        for tok, workspace in tokens.items():
            if hmac.compare_digest(cb, tok.encode("utf-8")):
                handler.waam_who = {"outcome": "ok-token", "email": None,
                                    "known": None}
                return (workspace, tok)
    if handler.waam_who["outcome"] == "ok":
        handler.waam_who["outcome"] = "REFUSED"
    return None


def _same_token(a: str | None, b: str | None) -> bool:

    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8"))


def _excel_scope(email: str) -> str | None:

    cfg = _refresh_auth()
    if cfg is None or urlparse(cfg.public_url).scheme != "https":
        return None
    credential = ""
    verified = True
    if cfg.local:
        account = ACCOUNTS.get(email)
        if account is None:
            return None
        credential = accounts.credential_revision(account)
        verified = account.verified
    workspace, _, _ = _sso_decision(cfg, email, verified)
    if workspace is None or workspace.startswith("guest-"):
        return None
    return hashlib.sha256((oidc.session_authority(cfg) + ":" + credential).encode()).hexdigest()


def _workbook_server() -> str | None:

    cfg = _refresh_auth()
    return cfg.public_url if cfg is not None and urlparse(cfg.public_url).scheme == "https" else None


def _is_admin(handler: BaseHTTPRequestHandler, cfg: oidc.AuthConfig | None) -> bool:


    if cfg is None or not cfg.admins:
        return False
    who = getattr(handler, "waam_who", None) or {}
    if who.get("outcome") != "ok-sso":
        return False
    email = (who.get("email") or "").strip().lower()
    return bool(email) and email in cfg.admins


def _admin_state(cfg: oidc.AuthConfig) -> dict:


    from . import approve

    blocked = set(cfg.blocked)
    roster = set(cfg.users)
    approved = set(cfg.approved)
    admins = set(cfg.admins)

    seen: dict[str, float] = {}
    verified: dict[str, bool] = {}
    store_emails: list[str] = []
    try:
        store_emails = ACCOUNTS.emails()
        for e in store_emails:
            acct = ACCOUNTS.get(e)
            if acct is not None:
                seen[e] = acct.last_seen
                verified[e] = acct.verified
    except accounts.AccountError:


        store_emails = []

    active = []
    for e in sorted(set(store_emails) | roster | approved | admins):
        if e in blocked:
            state = "blocked"
        elif e in roster:
            state = "roster"
        elif e in approved:
            state = "approved"
        elif cfg.approval_required:
            state = "pending"
        else:
            state = "open"
        ls = seen.get(e)
        active.append({
            "email": e,
            "state": state,
            "admin": e in admins,
            "verified": verified.get(e),
            "last_seen": (_dt.datetime.fromtimestamp(ls, _dt.timezone.utc)
                          .isoformat(timespec="seconds") if ls else None),
        })

    pending = [{"email": e} for e in approve.pending_requests()
               if e not in approved and e not in roster and e not in blocked]
    return {"ok": True, "active": active, "pending": pending}


def _client(handler: BaseHTTPRequestHandler) -> tuple[str, str | None]:


    peer = handler.client_address[0] if handler.client_address else "?"
    xff = handler.headers.get("X-Forwarded-For")
    if xff and _is_loopback(peer):


        hops = [h.strip() for h in xff.split(",") if h.strip()]
        if hops:
            return hops[-1], peer
    return peer, None


def _log_trace(context: str) -> None:


    try:
        print(f"[waam] {context} failed:", file=sys.stderr)
        traceback.print_exc()
    except Exception:
        pass


def _log_access(handler: BaseHTTPRequestHandler, path: str, workspace: str | None,
                outcome: str, email: str | None = None,
                known: bool | None = None, version: str | None = None) -> None:


    try:
        who, via = _client(handler)
        row = {
            "t": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            "ip": who,
            "via": via,
            "workspace": workspace,
            "outcome": outcome[:200],
            "path": path[:512],
            "agent": (handler.headers.get("User-Agent") or "")[:200],
        }
        if email:
            row["email"] = email
        if known is not None:
            row["known"] = bool(known)
        if version is not None:
            row["version"] = version
        with _LOG_LOCK:
            with ACCESS_LOG.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
    except Exception:
        pass


def _log_auth(handler: BaseHTTPRequestHandler, path: str,
              workspace: str | None) -> None:

    who = getattr(handler, "waam_who", None) or {}
    _log_access(handler, path, workspace, who.get("outcome", "ok"),
                who.get("email"), who.get("known"))


def _activity_path(value: object) -> object:
    if not isinstance(value, str):
        return value
    parsed = urlparse(value)
    if not parsed.query:
        return value

    def sensitive(key: str) -> bool:
        normalized = key.casefold().replace("-", "_")
        return (normalized == "k" or normalized in {
                    "authorization", "code", "credential", "jwt", "nonce",
                    "password", "sid", "state", "ticket",
                }
                or normalized.endswith("_sid")
                or "token" in normalized or "session" in normalized
                or "secret" in normalized)

    query = [(key, "[redacted]" if sensitive(key) else item)
             for key, item in parse_qsl(parsed.query, keep_blank_values=True)]
    return parsed._replace(query=urlencode(query)).geturl()


def _activity_refusal_fields(path: str, status: int, answer: dict) -> dict | None:
    if path not in _ACTIVITY_REFUSAL_PATHS or not 400 <= status <= 599:
        return None

    def safe(value) -> str:
        text = "" if value is None else str(value)
        if path in _ACTIVITY_UPLOAD_PATHS:

            text = _ACTIVITY_BODY_ECHO.sub(r"\1[redacted]", text)
            text = _ACTIVITY_QUOTED_SPAN.sub("'…'", text)
        return text[:300]

    fields = {
        "reason": safe(answer.get("reason") or ("refused" if status < 500 else "error")),
        "error": safe(answer.get("error")),
    }
    detail = answer.get("detail")
    if isinstance(detail, dict) and "technical" in detail:
        fields["technical"] = safe(detail["technical"])
    return fields


def _job_dir(workspace: str, job: str) -> Path | None:


    if not isinstance(job, str) or not _JOB_RE.fullmatch(job):
        return None
    ws_root = (SAVES_DIR / workspace).resolve()
    path = (ws_root / job.replace(" ", "_")).resolve()
    if path.parent != ws_root or path == ws_root:
        return None
    return path


def _write_job_dir(target: Path, files: dict[str, str | bytes]) -> None:


    target.parent.mkdir(parents=True, exist_ok=True)
    tag = secrets.token_hex(6)
    pending = target.with_name(f".pending-{target.name}-{tag}")
    old = None
    pending.mkdir()
    try:
        for name, data in files.items():
            text = isinstance(data, str)
            with open(pending / name, "w" if text else "wb",
                      encoding="utf-8" if text else None) as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
        if target.exists():
            old = target.with_name(f".replaced-{target.name}-{tag}")
            target.rename(old)
        try:
            pending.rename(target)
        except OSError:
            if old is not None:
                old.rename(target)
                old = None
            raise
    finally:
        shutil.rmtree(pending, ignore_errors=True)
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)


def _reindex_profile_path(workspace: str, name: str) -> Path | None:
    if not isinstance(name, str) or not _JOB_RE.fullmatch(name):
        return None
    ws_root = (SAVES_DIR / workspace).resolve()
    folder = (ws_root / "_reindex").resolve()
    path = (folder / f"{name}.json").resolve()
    if folder.parent != ws_root or path.parent != folder:
        return None
    return path


def _git_commit() -> str | None:

    try:
        from .backends.jbi import _git_sha

        sha = _git_sha()
        return None if sha == "unknown" else sha
    except Exception:
        return None


_PAGE = ("""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
%%FAVICON%%
%%TYPOGRAPHY%%
<title>%%TITLE%% | Fred</title>
<style>
  :root { --bg:#161b21; --panel:#1b2229; --line:#35404c; --ink:#dde3ec;
          --dim:#a4b1bd; --accent:#a4c9e9; --bad:#ff5d52; }
  * { box-sizing:border-box; margin:0; }
  body { background:var(--bg); color:var(--ink); min-height:100vh;
         display:flex; align-items:center; justify-content:center; padding:24px;
         font:13px/1.55 var(--ui-font); }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:var(--ui-radius);
          padding:26px 28px; max-width:430px; width:100%; }
  .logo { display:flex; align-items:center; gap:10px; }
  .logo .brand-logo { height:28px; width:auto; display:block; flex:none; }
  .brand-name { font-weight:700; letter-spacing:.06em; color:var(--accent); font-size:12px; }
  h1 { font-size:17px; font-weight:600; margin:10px 0 12px; }
  p { color:var(--dim); margin-bottom:12px; }
  .who { color:var(--ink); font-family:var(--ui-font);
         background:#0c0f14; border:1px solid var(--line); border-radius:var(--ui-radius);
         padding:6px 9px; display:inline-block; word-break:break-all; }
  a.btn { display:block; text-align:center; text-decoration:none; margin-top:16px;
          background:var(--accent); color:#06121f; font-weight:600;
          border-radius:var(--ui-radius); padding:10px; }
  a.plain { color:var(--dim); }
  .bad { color:var(--bad); margin-bottom:12px; }

  .tabs { display:flex; gap:6px; margin:16px 0 14px; }
  .tab { flex:1; text-align:center; text-decoration:none; color:var(--dim);
         border:1px solid var(--line); border-radius:var(--ui-radius); padding:7px 6px; }
  .tab.on { color:var(--ink); border-color:var(--accent); background:#0c0f14; }
  label { display:block; color:var(--dim); font-size:12px; margin:10px 0 4px; }
  input { width:100%; background:#0c0f14; color:var(--ink);
          border:1px solid var(--line); border-radius:var(--ui-radius); padding:9px 10px;
          font:inherit; }
  input:focus { outline:2px solid var(--accent); border-color:var(--accent); }
  .hint { font-size:11px; margin:6px 0 0; }
  a.btn.ghost, button.btn.ghost { background:transparent; color:var(--ink);
                                  border:1px solid var(--line); }
  .rule { display:flex; align-items:center; gap:10px; margin:18px 0 4px;
          color:var(--dim); font-size:11px; }
  .rule::before, .rule::after { content:""; flex:1; height:1px;
                                background:var(--line); }
  button.btn { display:block; width:100%; margin-top:16px; cursor:pointer;
               background:var(--accent); color:#06121f; font-weight:600;
               border:0; border-radius:var(--ui-radius); padding:10px; font:inherit;
               font-weight:600; }
  :focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
</style></head>
<body><div class="card">
<div class="logo">%%LOGO_DARK%%<span class="brand-name">Fred</span></div>
%%BODY%%
</div></body></html>
""".replace("%%FAVICON%%", branding.favicon_link())
    .replace("%%TYPOGRAPHY%%", branding.typography_style())
    .replace("%%LOGO_DARK%%", branding.logo_img("dark", height=28)))


def _page(title: str, body: str) -> str:
    return _PAGE.replace("%%TITLE%%", _html.escape(title)).replace("%%BODY%%", body)


def _signin_page(cfg: oidc.AuthConfig, who: dict | None = None,
                 error: str = "", mode: str = "choose", email: str = "") -> str:


    note = ""
    outcome = (who or {}).get("outcome") or ""
    if outcome.startswith("REFUSED-") and (who or {}).get("email"):
        note = (f'<p class="bad">The account <span class="who">'
                f'{_html.escape(who["email"])}</span> no longer has access here, '
                f'and it has been signed out.</p>')
    if error and (mode == "choose" or not cfg.local):
        err_p = f'<p class="bad">{_html.escape(error)}</p>'
        note = f"{note}{err_p}" if note else err_p
    if mode == "choose":
        return _choice_page(cfg, note)
    if cfg.local:
        return _local_signin_page(cfg, note, error, mode, email)
    return _page("Sign in", f"""
<h1>Fred</h1>
{note}
<p>Prepare parts, review toolpaths and export robot programs.
Sign in to access your saved builds and part library.</p>
<a class="btn" href="/auth/login">Sign in with {_html.escape(cfg.label)}</a>
<p style="margin-top:16px;font-size:12px;color:var(--dim,#888)">
Contact the administrator if you cannot sign in. If you received a workspace
link, you can open it directly.</p>
""")


def _choice_page(cfg: oidc.AuthConfig, note: str = "") -> str:


    if cfg.local:
        make = ('<a class="btn ghost" href="/auth/login?new=1">'
                'Create an account</a>')
        first = '<a class="btn" href="/auth/login?do=in">Sign in</a>'
    else:
        make = ""
        first = (f'<a class="btn" href="/auth/login">Sign in with '
                 f'{_html.escape(cfg.label)}</a>')
    access = ("New accounts require administrator approval." if cfg.approval_required else
              "Create an account to save builds and export files.")
    return _page("Sign in", f"""
<h1>Fred</h1>
{note}
<p>Prepare parts, review toolpaths and export robot programs.
Sign in to access your saved builds and part library.</p>
{first}
{make}
<div class="rule"><span>or</span></div>
<form method="POST" action="/auth/guest">
  <button class="btn ghost" type="submit">Continue as a guest</button>
</form>
<p class="hint">Guest access supports slicing and preview. <strong>Sign in to save or export.</strong>
{access}</p>
""")


def _local_signin_page(cfg: oidc.AuthConfig, note: str = "", error: str = "",
                       mode: str = "in", email: str = "") -> str:


    bad = (f'<p class="bad">{_html.escape(error)}</p>' if error else "")
    making = mode == "up"
    rule = ("New accounts require administrator approval." if cfg.approval_required else
            "Create an account to save builds and upload parts.")
    if not cfg.open_signin:
        where = (" or an address at " + ", ".join(cfg.allow_domains)
                 if cfg.verify_email and cfg.allow_domains else "")
        rule += f" Registration is limited to approved users{where}."
    advice = (f'<p class="hint">At least {accounts.MIN_PASSWORD_LEN} characters. '
              'Use a unique password for this account.</p>' if making else "")
    help_text = ("Do not reuse your organization password. Contact the administrator if you need help registering." if making else
                 '<a class="plain" href="/auth/forgot">Forgot password?</a>'
                 ' &nbsp;·&nbsp; No account yet? '
                 '<a class="plain" href="/auth/login?new=1">Create an account</a>')


    passkey_block = ("" if making or not passkeys.available() else r"""
<div class="rule"><span>or</span></div>
<button class="btn ghost" type="button" id="passkeyBtn">Sign in with a passkey</button>
<p class="bad" id="passkeyMsg" hidden></p>
<p class="hint">To add a passkey, sign in with your password and choose &ldquo;Add a passkey&rdquo; in the workbench.</p>
<script>
(function(){
  function u2b(s){s=s.replace(/-/g,'+').replace(/_/g,'/');s+='='.repeat((4-s.length%4)%4);var b=atob(s),a=new Uint8Array(b.length);for(var i=0;i<b.length;i++)a[i]=b.charCodeAt(i);return a.buffer;}
  function b2u(buf){var a=new Uint8Array(buf),s='';for(var i=0;i<a.length;i++)s+=String.fromCharCode(a[i]);return btoa(s).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');}
  var btn=document.getElementById('passkeyBtn'),msg=document.getElementById('passkeyMsg');
  function fail(t){msg.textContent=t;msg.hidden=false;btn.disabled=false;}
  if(!window.PublicKeyCredential){btn.disabled=true;btn.title='This browser has no passkey support.';return;}
  btn.onclick=async function(){
    msg.hidden=true;btn.disabled=true;
    try{
      var r=await fetch('/auth/passkey/login/options',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
      var j=await r.json(); if(!j.ok){return fail(j.error||'Passkeys are unavailable.');}
      var o=j.options; o.challenge=u2b(o.challenge);
      if(o.allowCredentials){o.allowCredentials.forEach(function(c){c.id=u2b(c.id);});}
      var a; try{a=await navigator.credentials.get({publicKey:o});}catch(e){return fail('Passkey cancelled or unavailable.');}
      var cred={id:a.id,rawId:b2u(a.rawId),type:a.type,response:{authenticatorData:b2u(a.response.authenticatorData),clientDataJSON:b2u(a.response.clientDataJSON),signature:b2u(a.response.signature),userHandle:a.response.userHandle?b2u(a.response.userHandle):null},clientExtensionResults:{}};
      r=await fetch('/auth/passkey/login/verify',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({handle:j.handle,credential:cred})});
      j=await r.json();
      if(j.ok){location.href=j.redirect||'/';}else{fail(j.error||'Passkey sign-in failed.');}
    }catch(e){fail('Passkey sign-in failed. Use your password instead.');}
  };
})();
</script>""")
    return _page("Sign in", f"""
<h1>Fred</h1>
{note}{bad}
<p>Sign in to access your saved builds and part library.</p>

<div class="tabs">
  <a class="tab{'' if making else ' on'}" href="/auth/login?do=in">Sign in</a>
  <a class="tab{' on' if making else ''}" href="/auth/login?new=1">Create an account</a>
</div>
{'<p class="hint">' + _html.escape(rule) + '</p>' if making else ''}

<form method="POST" action="{'/auth/register' if making else '/auth/signin'}">
  <label for="email">Email address</label>
  <input id="email" name="email" type="email" autocomplete="username"
         autocapitalize="none" spellcheck="false" required
         placeholder="you@example.invalid" value="{_html.escape(email)}">
  <label for="password">Password</label>
  <input id="password" name="password" type="password" required
         autocomplete="{'new-password' if making else 'current-password'}"
         {'minlength="' + str(accounts.MIN_PASSWORD_LEN) + '"' if making else ''}>
  {advice}
  <button class="btn" type="submit">
    {('Request access' if cfg.approval_required else 'Create account') if making else 'Sign in'}</button>
</form>
{passkey_block}
<p style="margin-top:16px;font-size:12px;color:var(--dim,#888)">
{help_text}
</p>
<p style="font-size:12px"><a class="plain" href="/signin">&larr; Back to sign in</a></p>
""")


def _verify_page(email: str, error: str = "", sent: bool = True) -> str:


    bad = (f'<p class="bad">{_html.escape(error)}</p>' if error else "")
    lead = ("We sent a 6-digit code to" if sent else "Enter the 6-digit code for")
    return _page("Enter your code", f"""
<h1>Check your email</h1>
{bad}
<p>{lead} <span class="who">{_html.escape(email)}</span>.
The code expires in 15 minutes.</p>
<form method="POST" action="/auth/verify">
  <input type="hidden" name="email" value="{_html.escape(email)}">
  <label for="code">6-digit code</label>
  <input id="code" name="code" inputmode="numeric" autocomplete="one-time-code"
         pattern="[0-9 ]*" maxlength="12" required autofocus
         placeholder="123456" style="letter-spacing:.35em; font-size:18px;
         font-family:var(--ui-font)">
  <button class="btn" type="submit">Continue</button>
</form>
<form method="POST" action="/auth/resend" style="margin-top:10px">
  <input type="hidden" name="email" value="{_html.escape(email)}">
  <button class="btn ghost" type="submit">Send another code</button>
</form>
<p class="hint">Check your spam folder. If the address is incorrect,
<a class="plain" href="/auth/login?new=1">enter a different address</a>.</p>
""")


def _forgot_page(error: str = "") -> str:

    bad = (f'<p class="bad">{_html.escape(error)}</p>' if error else "")
    return _page("Reset password", f"""
<h1>Reset password</h1>
{bad}
<p>Enter your email address. If an account exists, we will send a password reset code.</p>
<form method="POST" action="/auth/forgot">
  <label for="email">Email address</label>
  <input id="email" name="email" type="email" autocomplete="username"
         autocapitalize="none" spellcheck="false" required autofocus
         placeholder="you@example.invalid">
  <button class="btn" type="submit">Send reset code</button>
</form>
<p class="hint"><a class="plain" href="/auth/login?do=in">&larr; Back to sign in</a></p>
""")


def _reset_page(email: str, error: str = "") -> str:


    bad = (f'<p class="bad">{_html.escape(error)}</p>' if error else "")
    return _page("Set a new password", f"""
<h1>Set a new password</h1>
{bad}
<p>If an account exists for <span class="who">{_html.escape(email)}</span>,
a reset code has been sent. The code expires in 15 minutes.</p>
<form method="POST" action="/auth/reset">
  <input type="hidden" name="email" value="{_html.escape(email)}">
  <label for="code">6-digit code</label>
  <input id="code" name="code" inputmode="numeric" autocomplete="one-time-code"
         pattern="[0-9 ]*" maxlength="12" required autofocus placeholder="123456"
         style="letter-spacing:.35em; font-size:18px;
         font-family:var(--ui-font)">
  <label for="password">New password</label>
  <input id="password" name="password" type="password" required
         autocomplete="new-password" minlength="{accounts.MIN_PASSWORD_LEN}">
  <p class="hint">At least {accounts.MIN_PASSWORD_LEN} characters, and not
  your organization password.</p>
  <button class="btn" type="submit">Reset password and sign in</button>
</form>
<p class="hint">Check your spam folder or
<a class="plain" href="/auth/forgot">try a different address</a>.</p>
""")


def _message_page(title: str, detail: str, retry: bool = False, *, back: str = "/") -> str:
    again = ('<a class="btn" href="/auth/login">Try again</a>' if retry else
             f'<a class="btn" href="{_html.escape(back)}">Back to the workbench</a>')
    return _page(title, f"""
<h1>{_html.escape(title)}</h1>
<p>{detail}</p>
{again}
""")


def _denied_page(cfg: oidc.AuthConfig, email: str, why: str) -> str:


    shown = _html.escape(email) if email else "Email address unavailable"
    if why == "pending":


        return _page("Request received", f"""
<h1>Access request received</h1>
<p>Email verified: <span class="who">{shown}</span>.</p>
<p>Your account is awaiting administrator approval. The administrator has been notified.</p>
<p>After approval, <a class="plain" href="/signin">sign in</a> with the same account. Your saved work is kept.</p>
""")
    if why == "blocked":
        reason = "Access to this account has been revoked."
    elif why == "unverified":
        reason = ("The sign-in provider did not verify your email address.")
    else:
        reason = "This account has not been granted access."
    return _page("Access unavailable", f"""
<h1 class="bad">Access unavailable</h1>
<p>You signed in as <span class="who">{shown}</span>.</p>
<p>{reason}</p>
<p>Contact the administrator to request access for this email address.</p>
<p><a class="plain" href="/auth/logout">Sign out</a> to use another account.</p>
""")


def _admin_denied_page() -> str:


    return _page("Not authorized", """
<h1 class="bad">Not authorized</h1>
<p>Administrator access is required. Contact the administrator if you need access.</p>
<p><a class="plain" href="/">Back to the workbench</a></p>
""")


def _busy_page() -> str:

    return _page("Busy", """
<h1>Workbench busy</h1>
<p>The workbench is busy. Reload this page in a moment.</p>
""")


_ADMIN_PAGE = ("""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
%%FAVICON%%
%%TYPOGRAPHY%%
<title>Access | Fred</title>
<style>
  :root { --bg:#161b21; --panel:#1b2229; --panel2:#0c0f14; --line:#35404c;
          --ink:#dde3ec; --dim:#a4b1bd; --accent:#a4c9e9; --bad:#ff5d52;
          --ok:#4bd08b; --warn:#e0b23c; }
  * { box-sizing:border-box; margin:0; }
  body { background:var(--bg); color:var(--ink); min-height:100vh; padding:20px;
         font:13px/1.5 var(--ui-font); }
  .wrap { max-width:900px; margin:0 auto; }
  header { display:flex; align-items:center; gap:12px; margin-bottom:8px; }
  .logo { display:inline-flex; align-items:center; gap:8px; }
  .logo .brand-logo { height:24px; width:auto; display:block; flex:none; }
  .brand-name { font-weight:700; letter-spacing:.06em; color:var(--accent); font-size:12px; }
  h1 { font-size:17px; font-weight:600; }
  header a.plain { margin-left:auto; color:var(--dim); text-decoration:none; }
  .lede { color:var(--dim); margin-bottom:14px; max-width:70ch; }
  .lede a { color:var(--accent); }
  .note { min-height:18px; margin:6px 0 14px; font-size:12px; }
  .note.ok { color:var(--ok); }
  .note.bad { color:var(--bad); }
  section { background:var(--panel); border:1px solid var(--line);
            border-radius:var(--ui-radius); padding:14px 16px; margin-bottom:16px; }
  h2 { font-size:14px; font-weight:600; margin-bottom:10px; }
  .count { color:var(--dim); font-weight:400; font-size:12px; margin-left:6px; }
  table { width:100%; border-collapse:collapse; }
  th { text-align:left; color:var(--dim); font-weight:500; font-size:11px;
       letter-spacing:.04em; padding:4px 8px; border-bottom:1px solid var(--line); }
  td { padding:7px 8px; border-bottom:1px solid var(--panel2); vertical-align:middle; }
  tr:last-child td { border-bottom:0; }
  tr.selected { background:var(--panel2); outline:2px solid var(--accent); }
  .mono { font-family:var(--ui-font); word-break:break-all; }
  .dim { color:var(--dim); }
  td.act { text-align:right; white-space:nowrap; }
  .empty { color:var(--dim); font-size:12px; }
  button { cursor:pointer; font:inherit; font-weight:600; border-radius:var(--ui-radius);
           border:1px solid var(--line); padding:5px 12px; background:var(--panel2);
           color:var(--ink); }
  button.ok { background:var(--accent); color:#06121f; border-color:var(--accent); }
  button.bad { background:transparent; color:var(--bad); border-color:var(--bad); }
  button:disabled { opacity:.5; cursor:default; }
  .tag { display:inline-block; font-size:11px; padding:1px 7px; border-radius:var(--ui-radius);
         border:1px solid var(--line); color:var(--dim); }
  .tag.roster { color:var(--ok); border-color:var(--ok); }
  .tag.approved { color:var(--accent); border-color:var(--accent); }
  .tag.pending { color:var(--warn); border-color:var(--warn); }
  .tag.blocked { color:var(--bad); border-color:var(--bad); }
  .tag.admin { color:var(--warn); border-color:var(--warn); margin-left:6px; }
  :focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
</style></head>
<body><div class="wrap">
<header>
  <span class="logo">%%LOGO_DARK%%<span class="brand-name">Fred</span></span><h1>Access</h1>
  <a class="plain" href="/">Back to the workbench</a>
</header>
<p class="lede">Manage access requests and accounts. Revoking access signs the user out and
blocks further requests. <a href="/admin/thermal">Thermal camera calibration</a></p>
<div class="note" id="msg" role="status" aria-live="polite"></div>
<div id="board"></div>
</div>
<script>
(function(){
  "use strict";
  var board = document.getElementById("board");
  var msg = document.getElementById("msg");
  var pendingEmail = (new URLSearchParams(window.location.search)
                      .get("pending") || "").trim().toLowerCase();
  var selectedRow = null;
  function fmtSeen(iso){
    if(!iso) return "Not available";
    try{ return new Date(iso).toLocaleString(); }catch(e){ return iso; }
  }
  function note(text, bad){
    msg.textContent = text;
    msg.className = "note " + (bad ? "bad" : "ok");
  }
  function post(path, email){
    var body = new URLSearchParams(); body.set("email", email);
    return fetch(path, {method:"POST",
        headers:{"Content-Type":"application/x-www-form-urlencoded"},
        body: body.toString()}).then(function(r){
      return r.json().catch(function(){ return {}; }).then(function(j){
        return {status:r.status, j:j};
      });
    });
  }
  function act(path, email, verb){
    note((verb === "approve" ? "Approving " : "Revoking access for ") + email + "\\u2026", false);
    return post(path, email).then(function(res){
      if(res.status === 200 && res.j && res.j.ok){
        note(res.j.message || (verb === "approve" ? "Access approved for " : "Access revoked for ") + email + ".", false);
        load();
      }else{
        note((res.j && res.j.error) ? res.j.error
             : ("Could not update access (" + res.status + "). Retry the request."), true);
      }
    }).catch(function(){ note("Could not reach the server.", true); });
  }
  function approve(email){ return act("/api/admin/approve", email, "approve"); }
  function revoke(email){
    if(!window.confirm("Revoke access for " + email +
        "?\\nThis signs them out and blocks further requests.")) return;
    return act("/api/admin/revoke", email, "revoke");
  }
  function actionButton(label, cls, email, fn){
    var b = document.createElement("button");
    b.textContent = label; b.className = cls;
    b.addEventListener("click", function(){ fn(email); });
    return b;
  }
  function tag(text){
    var s = document.createElement("span");
    s.className = "tag " + text; s.textContent = text.charAt(0).toUpperCase() + text.slice(1); return s;
  }
  function pendingSection(rows){
    var sec = document.createElement("section");
    var h = document.createElement("h2");
    h.textContent = "Pending access requests";
    var c = document.createElement("span"); c.className = "count";
    c.textContent = rows.length; h.appendChild(c); sec.appendChild(h);
    if(!rows.length){
      var p = document.createElement("p"); p.className = "empty";
      p.textContent = "No pending access requests."; sec.appendChild(p); return sec;
    }
    var tbl = document.createElement("table");
    tbl.innerHTML = "<thead><tr><th>Address</th><th></th></tr></thead>";
    var tb = document.createElement("tbody");
    rows.forEach(function(row){
      var tr = document.createElement("tr");
      if(row.email === pendingEmail){
        tr.className = "selected"; tr.tabIndex = -1; selectedRow = tr;
      }
      var e = document.createElement("td"); e.className = "mono";
      e.textContent = row.email; tr.appendChild(e);
      var a = document.createElement("td"); a.className = "act";
      a.appendChild(actionButton("Approve", "ok", row.email, approve));
      tr.appendChild(a); tb.appendChild(tr);
    });
    tbl.appendChild(tb); sec.appendChild(tbl); return sec;
  }
  function activeSection(rows){
    var sec = document.createElement("section");
    var h = document.createElement("h2");
    h.textContent = "Accounts";
    var c = document.createElement("span"); c.className = "count";
    c.textContent = rows.length; h.appendChild(c); sec.appendChild(h);
    if(!rows.length){
      var p = document.createElement("p"); p.className = "empty";
      p.textContent = "No accounts yet."; sec.appendChild(p); return sec;
    }
    var tbl = document.createElement("table");
    tbl.innerHTML = "<thead><tr><th>Address</th><th>State</th>" +
                    "<th>Last seen</th><th></th></tr></thead>";
    var tb = document.createElement("tbody");
    rows.forEach(function(row){
      var tr = document.createElement("tr");
      var e = document.createElement("td"); e.className = "mono";
      e.textContent = row.email;
      if(row.admin) e.appendChild(tag("admin"));
      tr.appendChild(e);
      var st = document.createElement("td");
      st.appendChild(tag(row.state)); tr.appendChild(st);
      var ls = document.createElement("td"); ls.className = "dim";
      ls.textContent = fmtSeen(row.last_seen); tr.appendChild(ls);
      var a = document.createElement("td"); a.className = "act";
      if(row.state === "blocked"){
        var s = document.createElement("span"); s.className = "dim";
        s.textContent = "Revoked"; a.appendChild(s);
      }else if(row.admin){




        var d = document.createElement("span"); d.className = "dim";
        d.textContent = "Administrator"; a.appendChild(d);
      }else{
        a.appendChild(actionButton("Revoke", "bad", row.email, revoke));
      }
      tr.appendChild(a); tb.appendChild(tr);
    });
    tbl.appendChild(tb); sec.appendChild(tbl); return sec;
  }
  function render(state){
    selectedRow = null;
    board.innerHTML = "";
    board.appendChild(pendingSection(state.pending || []));
    board.appendChild(activeSection(state.active || []));
    if(selectedRow){
      selectedRow.scrollIntoView({block:"center"});
      selectedRow.focus({preventScroll:true});
    }
  }
  function load(){
    return fetch("/api/admin/state").then(function(r){
      if(r.status !== 200){ note("Access unavailable (" + r.status + "). Sign in with an administrator account.", true); return; }
      return r.json().then(function(j){
        if(j && j.ok){ render(j); }
        else{ note((j && j.error) || "Could not load accounts. Refresh the page to retry.", true); }
      });
    }).catch(function(){ note("Could not reach the server.", true); });
  }
  load();
})();
</script>
</body></html>
""".replace("%%FAVICON%%", branding.favicon_link())
    .replace("%%TYPOGRAPHY%%", branding.typography_style())
    .replace("%%LOGO_DARK%%", branding.logo_img("dark", height=24)))


def _admin_page(cfg: oidc.AuthConfig) -> str:


    return _ADMIN_PAGE


def _platter_from_query(query: dict, em: dict, workspace: str, email: str | None = None):


    from .emit import PlatterState

    def flag(k):
        v = query.get(k, [None])[0]
        return None if v is None else v.strip().lower() in ("1", "true", "yes", "on")

    clear, block = flag("clear"), flag("block")
    fixture = (query.get("fixture", [""])[0] or "").strip() or None

    by = (query.get("by", [""])[0] or "").strip() or email or workspace
    if clear is None or block is None:
        return None, ("Platter check required. Confirm the physical setup in the "
                      "export dialog.")
    if not clear:
        return None, "Inspect the physical platter and confirm it is clear before exporting."
    sliced_with = bool(em.get("fixture"))
    if block != sliced_with:
        return None, (f"The training block was declared {'present' if block else 'absent'}, "
                      f"but this slice was checked with it "
                      f"{'present' if sliced_with else 'absent'}. Set the platter "
                      "setting to match the physical setup, then check and export again.")
    return PlatterState(clear=True, training_block_on=block, fixture=fixture,
                        attested_by=by), None


def _new_signin_session(cfg: oidc.AuthConfig, email: str, verified: bool,
                       account: accounts.Account | None = None) -> str:
    if cfg.local and account is None:
        raise oidc.SessionStoreError()
    return oidc.new_session(email, verified, authority=oidc.session_authority(cfg),
                            credential=accounts.credential_revision(account) if account else "")


def _behind_tls(handler: BaseHTTPRequestHandler) -> bool:


    headers = getattr(handler, "headers", None)
    proto = (headers.get("X-Forwarded-Proto") if headers else None) or ""
    return proto.split(",")[0].strip().lower() == "https"


def _controller_job_refusal(name: str) -> dict:
    return {"ok": False, "reason": "job_name", "error":
            f"{name} is already a job on the LC controller. Loading this "
            "file would overwrite it; choose a new job name."}


class _Stage2Refusal(Exception):


    def __init__(self, original):
        super().__init__(str(original))
        self.original = original


def _stage2_cycle_plan(handler, query, s2_plan, platter, *, base, cycle, first_layer, top, interpass, build_id,
                       estimate):


    from .backends.jbi import controller_job_names

    seconds, n = interpass
    camera = None

    def refuse(status, error):
        try:
            handler._json(status, {"ok": False, "reason": "stage2", "error": error})
        except ValueError as exc:
            raise _Stage2Refusal(exc) from None
        return None

    mode = query.get("s2_attest", [""])[0]
    with cell_link._LOCK:
        taken = (set(controller_job_names()) | set(cell_link.live_job_names(SAVES_DIR))
                 | set(cell_link.queued_names(SAVES_DIR)))
    try:
        if s2_plan is None:
            if mode != "new":
                return refuse(400, "A Stage 2 run starts with a fresh platter check.")
            if not build_id:
                return refuse(409, "Stage 2 runs inside a saved build. Open the build from Builds.")
            status = stage2_chain.box_ready(SAVES_DIR)
            stage2_chain.clock_refusal(SAVES_DIR)
            hold = stage2.hold_options({"threshold_c": float(query.get("s2_threshold", [""])[0]),
                                        "n_frames": int(query.get("s2_frames", [""])[0]),
                                        "fallback_s": float(query.get("s2_fallback", [""])[0])})
            count = math.ceil((top - first_layer + 1) / n)
            if count > stage2_chain.MAX_CYCLES:
                return refuse(409, f"This build needs {count} cycles; Stage 2 runs at most "
                                   f"{stage2_chain.MAX_CYCLES}. Print more layers per cycle.")
            words, camera = _stage2_budget(lambda: stage2.start_budget(
                [estimate(k, min(k + n - 1, top), hold) for k in range(first_layer, top + 1, n)], n=n))
            if words:
                return refuse(409, words)
            master = stage2.master_name(base)
            if master in taken:
                return refuse(409, f"The master job name {master} is already used on the cell. "
                                   "Choose another job name.")


            first_number = stage2.CYCLE_FIRST_NUMBER
            try:
                stage2.check_master_forms(stage2.master_lines(base=base, first=first_number, last=first_number+count-1),
                                          stage2.master_template_text())
            except ValueError as exc:
                return refuse(409, str(exc))
            plan = {"base": base, "count": count, "n": n, "hold": hold,
                    "first": stage2_chain.reserve_block(SAVES_DIR, build=build_id, count=count, taken=taken),
                    "fields": {key: query[key][0] for key in stage2_chain.PINNED if key in query}}
            answer = stage2_chain.attestation(platter, at=_dt.datetime.now(_dt.timezone.utc).isoformat(),
                                              box_seen=stage2_chain.box_seen(status))
        else:
            plan = {key: s2_plan[key] for key in ("base", "first", "count", "n", "hold", "fields")}
            if mode != "run":
                return refuse(400, "A later Stage 2 cycle uses the run's platter check. "
                                   "To check the platter again, use Resume.")
            if base != plan["base"]:
                return refuse(409, f"This Stage 2 run's job base is {plan['base']}.")
            if n != plan["n"]:
                return refuse(409, f"This Stage 2 run prints {plan['n']} layer(s) per cycle; keep that cadence.")
            answer = s2_plan["attestation"]
            if not stage2_chain.same_platter(answer, platter):
                return refuse(409, "The platter answer differs from the run's. Check the platter again.")
    except stage2_chain.Refused as exc:
        return refuse(409, str(exc))
    except _Stage2Refusal:
        raise
    except (TypeError, ValueError) as exc:
        return refuse(400, f"Stage 2 hold settings: {exc}")
    if cycle > plan["count"]:
        return refuse(409, "Every planned Stage 2 cycle has been exported.")
    if abs(seconds - plan["hold"]["fallback_s"]) > 1e-9:
        return refuse(400, f"In Stage 2 the interpass wait is the camera hold's fallback, "
                           f"{plan['hold']['fallback_s']:g} s.")
    name = stage2.cycle_job_name(plan["first"], cycle)
    if name in taken:

        return refuse(409, f"Job {name} was already sent to the cell; cycle {cycle} cannot be exported again.")
    if s2_plan is not None:
        words, camera = _stage2_budget(lambda: stage2.cycle_budget(
            estimate(first_layer, min(first_layer + n - 1, top), plan["hold"]), cycle=cycle, n=n))
        if words:
            return refuse(409, words)
    return {**plan, "attestation": answer, "_camera": camera}


def _stage2_budget(check) -> tuple[str | None, dict | None]:

    try:
        return check()
    except ValueError as exc:
        return f"Fred could not time this Stage 2 cycle for the camera's protected interval: {exc}", None


def _controller_job_taken(handler, name: str) -> bool:


    from .backends.jbi import controller_job_names

    if name not in controller_job_names():
        return False
    handler._json(409, _controller_job_refusal(name))
    return True


def _free_job_name(handler, base: str, *, first_suffix=2) -> tuple[str, dict] | None:


    from .backends.jbi import controller_job_names

    who = handler._who()
    account = bool(who.get("email")) and not who.get("guest")
    try:
        name, where = cell_link.free_job_name(SAVES_DIR, base, controller_job_names(), cell=account,
                                              first_suffix=first_suffix)
    except cell_link.Conflict as exc:
        handler._json(409, {"ok": False, "reason": "job_name", "error": f"{exc}. Choose another job name."})
        return None
    except (OSError, ValueError):
        handler._json(503, {"ok": False, "error": "cell link storage unavailable, so no free job name can be chosen"})
        return None
    return name, {"X-Waam-Job": name, **({"X-Waam-Job-Note": f"{base} {where}"} if where else {})}


def _ctwd_from_query(query: dict, em: dict) -> tuple[float | None, str | None]:

    checked = em.get("weld_ctwd_mm")
    if "ctwd" not in query:
        return checked, None
    raw = query["ctwd"][0].strip()
    try:
        asked = weld_ctwd.resolve(raw or None)[0]
    except ValueError as exc:
        return None, str(exc)
    if abs(asked - weld_ctwd.resolve(checked)[0]) > 1e-9:
        return None, "The tip-to-part distance while welding (CTWD) changed since this part was checked. Slice & check again before exporting"
    return checked, None


def _folder_from_query(query) -> tuple[str | None, str | None]:

    from .backends.jbi import _folder_lines

    raw = query.get("folder", [""])[0].strip()
    if not raw:
        return None, None
    try:
        _folder_lines(raw)
    except ValueError:
        return None, ("Folder on the robot controller: up to 32 letters, digits, - or _, "
                      "exactly as the pendant's JOB FOLDER LIST shows it")
    return raw, None


FIXED_ASSET_CACHE = "private, max-age=31536000, immutable"


class _BodyReader:


    def __init__(self, stream):
        self.stream = stream
        self.taken = 0

    def _count(self, data: bytes) -> bytes:
        self.taken += len(data)
        return data

    def read(self, size=-1):
        return self._count(self.stream.read(size))

    def read1(self, size=-1):
        return self._count(self.stream.read1(size))

    def readline(self, size=-1):
        return self._count(self.stream.readline(size))

    def __getattr__(self, name):
        return getattr(self.stream, name)


_UNBUILT = object()

REQUEST_DEADLINE_S = 60
MIN_UPLOAD_BYTES_PER_S = 64 * 1024


class _DeadlineReader:


    def __init__(self, raw, sock, idle_timeout):
        self._raw = raw
        self._sock = sock
        self._idle_timeout = idle_timeout
        self._deadline = None
        self._budget = REQUEST_DEADLINE_S
        self._started = None

    def begin(self) -> None:
        self._started = None
        self._deadline = None
        self._budget = REQUEST_DEADLINE_S

    def allow(self, seconds: float) -> None:
        self._budget = seconds
        if self._started is not None:
            self._deadline = self._started + seconds

    def _arm_timeout(self) -> None:
        if self._started is not None:
            left = self._deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("request deadline exceeded")
            timeout = left if self._idle_timeout is None else min(self._idle_timeout, left)
            self._sock.settimeout(timeout)
        else:
            self._sock.settimeout(self._idle_timeout)

    def _mark_started(self) -> None:
        if self._started is None:
            self._started = time.monotonic()
            self._deadline = self._started + self._budget

    def read(self, n=-1):
        if n is None or n < 0:
            self._arm_timeout()
            try:
                chunk = self._raw.read() if n is None else self._raw.read(n)
            finally:
                self._sock.settimeout(self._idle_timeout)
            if chunk:
                self._mark_started()
            return chunk

        if n == 0:
            return b""

        buf = bytearray()
        while len(buf) < n:
            self._arm_timeout()
            try:
                chunk = self._raw.read1(n - len(buf))
            finally:
                self._sock.settimeout(self._idle_timeout)
            if not chunk:
                break
            self._mark_started()
            buf.extend(chunk)
        return bytes(buf)

    def readline(self, limit=-1):
        if limit is not None and limit == 0:
            return b""
        buf = bytearray()
        while True:
            if limit is not None and limit >= 0 and len(buf) >= limit:
                break
            self._arm_timeout()
            try:
                chunk = self._raw.peek(1)
            finally:
                self._sock.settimeout(self._idle_timeout)
            if not chunk:
                break
            self._mark_started()
            nl = chunk.find(b"\n")
            k = nl + 1 if nl != -1 else len(chunk)
            if limit is not None and limit >= 0:
                k = min(k, limit - len(buf))
            consumed = self._raw.read(k)
            buf.extend(consumed)
            if consumed.endswith(b"\n") or (limit is not None and limit >= 0 and len(buf) >= limit):
                break
        return bytes(buf)

    def readinto(self, b):
        self._arm_timeout()
        try:
            n = self._raw.readinto(b)
        finally:
            self._sock.settimeout(self._idle_timeout)
        if n:
            self._mark_started()
        return n

    def close(self):
        return self._raw.close()

    @property
    def closed(self):
        return self._raw.closed

    def __getattr__(self, name):
        return getattr(self._raw, name)


class _Handler(BaseHTTPRequestHandler):
    server_version = "waam-workbench"

    sys_version = ""


    timeout = 30

    def setup(self) -> None:
        super().setup()
        self.rfile = _DeadlineReader(self.rfile, self.connection, self.timeout)

    def handle_one_request(self) -> None:
        self.rfile = getattr(self.rfile, "stream", self.rfile)
        self.rfile.begin()
        self._t0 = time.monotonic()
        try:
            super().handle_one_request()
        except oidc.SessionStoreError as exc:


            self.close_connection = True
            self._send(503, json.dumps({"ok": False, "error": str(exc)}).encode(),
                       "application/json", extra={"Retry-After": "5"})
        self._drop_unread_body()

    def parse_request(self) -> bool:
        self._activity_log_fields = None
        ok = super().parse_request()
        if ok:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0

            length = min(max(length, 0), MAX_UPLOAD_BYTES)
            self.rfile.allow(REQUEST_DEADLINE_S + length / MIN_UPLOAD_BYTES_PER_S)
            self.rfile = _BodyReader(getattr(self.rfile, "stream", self.rfile))
        return ok

    def _drop_unread_body(self) -> None:


        body = self.rfile
        if not isinstance(body, _BodyReader):
            return
        length = self._content_length(-1)
        if length > UNREAD_BODY_MAX_BYTES:
            return
        left = length - body.taken
        deadline = time.monotonic() + UNREAD_BODY_SECONDS
        try:
            while left > 0:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    return
                self.connection.settimeout(wait)

                chunk = body.read1(min(left, 64 * 1024))
                if not chunk:
                    return
                left -= len(chunk)
        except OSError:
            return
        finally:
            self.connection.settimeout(self.timeout)

    def log_request(self, code="-", size="-"):


        fields = getattr(self, "_activity_log_fields", None)
        self._activity_log_fields = None
        try:
            ip, _via = _client(self)
            who = self._who()
            try:
                status = int(code)
            except (TypeError, ValueError):
                status = str(code)
            if fields is None and isinstance(status, int):
                path = urlsplit(getattr(self, "path", "")).path
                fields = _activity_refusal_fields(path, status, {
                    "error": self.responses.get(status, ("Request refused",))[0],
                })
            row = {"t": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                   "ip": ip, "method": getattr(self, "command", None),
                   "path": _activity_path(getattr(self, "path", None)), "status": status,
                   "ms": round((time.monotonic() - getattr(self, "_t0", time.monotonic())) * 1000, 1)}
            if who.get("email"):
                row["email"] = who["email"]
            if fields:
                row.update(fields)
            with _ACT_LOCK:
                try:
                    if ACTIVITY_LOG.stat().st_size > ACTIVITY_LOG_MAX_BYTES:
                        ACTIVITY_LOG.replace(ACTIVITY_LOG.with_name(ACTIVITY_LOG.name + ".1"))
                except FileNotFoundError:
                    pass
                with ACTIVITY_LOG.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
        except Exception:
            pass

    def end_headers(self) -> None:


        policy = getattr(self, "_cache_policy", None) or "no-store, no-cache, must-revalidate"
        self._cache_policy = None
        self.send_header("Cache-Control", policy)
        if policy.startswith("no-store"):
            self.send_header("Pragma", "no-cache")


        self.send_header("Content-Security-Policy",
                         "frame-ancestors 'none'; object-src 'none'; base-uri 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        if _behind_tls(self):
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        super().end_headers()

    def _send(self, code: int, body: bytes, ctype: str, cookie: str | None = None,
              extra: dict[str, str] | None = None) -> None:
        try:
            path = urlsplit(getattr(self, "path", "")).path
            self._activity_log_fields = None
            if path in _ACTIVITY_REFUSAL_PATHS and 400 <= code <= 599:
                answer = (json.loads(body) if ctype == "application/json"
                          else {"error": body.decode("utf-8", "replace")})
                self._activity_log_fields = _activity_refusal_fields(path, code, answer)
        except Exception:
            self._activity_log_fields = None
        pending = getattr(self, "_stage2_gate_pending", None)
        if pending:


            self._stage2_gate_pending = None
            self._stage2_lock_settle(pending, code == 200)
        extra = dict(extra or {})


        if (len(body) >= 1024 and not self.path.startswith(("/auth/", "/signin", "/sign-in", "/login"))
                and "Content-Encoding" not in extra and "Content-Disposition" not in extra):
            extra["Vary"] = "Accept-Encoding"
            if web_assets.accepts_gzip(self.headers.get("Accept-Encoding", "")):
                body = gzip.compress(body, compresslevel=1, mtime=0)
                extra["Content-Encoding"] = "gzip"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        for k, v in (extra or {}).items():


            self.send_header(k, str(v).translate(_HEADER_STRIP))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict, cookie: str | None = None) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json", cookie)

    def _desktop_download(self, opened: desktop_release.OpenRelease, workspace: str,
                          cookie: str | None = None, path: str = "/download/desktop") -> None:
        with opened:
            release = opened.manifest
            source = opened.source
            try:
                self.send_response(200)
                ctype = ("application/x-apple-diskimage"
                         if Path(release["file"]).suffix.lower() == ".dmg"
                         else "application/octet-stream")
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(release["size"]))
                self.send_header("Content-Disposition", f'attachment; filename="{release["file"]}"')
                if cookie:
                    self.send_header("Set-Cookie", cookie)
                self.end_headers()
                who = self._who()
                _log_access(self, path, workspace, "desktop-download",
                            who.get("email"), who.get("known"), release["version"])
                for block in iter(lambda: source.read(64 * 1024), b""):
                    self.wfile.write(block)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

    def _wrong_workspace(self, claimed: str, actual: str) -> bool:


        if not claimed or claimed == actual:
            return False
        self._json(409, {"ok": False, "error":
                         f"this tab belongs to '{claimed}' but the browser is "
                         f"now signed in as '{actual}' - another link was "
                         f"opened here. Reopen your own link to continue."})
        return True

    def _redirect(self, location: str, cookie: str | None = None) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def _build_page(self, workspace: str, query: dict, cookie: str | None, tok) -> None:


        asked = query.get("ws", [""])[0]
        if asked and asked != workspace:
            page, code = None, "account"
        else:
            page, code = build_routes.open_page(SAVES_DIR, workspace, self._who(),
                                                query["build"][0], sys.modules[__name__])
        if page is not None:
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8", cookie)
            return
        back = {"build_notice": code}
        if _same_token(query.get("k", [None])[0], tok):
            back["k"] = query["k"][0]
        self._redirect("/?" + urlencode(back), cookie)

    def _deny(self, path: str) -> None:


        cfg = _refresh_auth()
        if cfg is not None and not path.startswith("/api/"):
            who = self._who()
            self._send(401, _signin_page(cfg, who).encode("utf-8"),
                       "text/html; charset=utf-8")
            return
        self._send(401, b"waam workbench: append ?k=<token> (printed by the server)\n",
                   "text/plain; charset=utf-8")

    def _guest_gate(self, path: str) -> bool:


        if self._who().get("guest") \
                and path not in GUEST_ALLOWED:
            _log_access(self, path, None, "guest-denied")
            self._json(403, {"ok": False, "error":
                             "Guest access supports slicing and preview. Sign in to "
                             "save builds and export files."})
            return True
        return False

    def _account_access(self, path: str, query: dict) -> tuple[str, str | None] | None:

        auth = _auth(self, query)
        if auth is None:
            _log_auth(self, path, None)
            self._deny(path)
            return None
        workspace, _tok = auth
        _log_auth(self, path, workspace)
        if self._guest_gate(path):
            return None
        return auth

    def _admin_gate(self, path: str, workspace: str | None) -> bool:


        if path.startswith("/api/admin/") and not _is_admin(self, _refresh_auth()):
            self._deny_admin(path, workspace)
            return True
        return False

    def _deny_admin(self, path: str, workspace: str | None) -> None:


        email = self._who().get("email")
        _log_access(self, path, workspace, "admin-denied", email)
        self._json(403, {"ok": False, "error": "administrators only"})


    def _stage2_lock_gate(self, path: str, method: str, workspace: str, query: dict):


        self._stage2_gate_pending = None
        self._stage2_chain_only = None
        if not stage2_lock.governed(path, method):
            return None
        kind = stage2_lock.ROUTES.get(path)
        if kind is None:
            _log_access(self, path, workspace, "stage2-lock-undeclared")
            self._json(403, {"ok": False, "reason": "stage2_lock", "error":
                             "This route is not declared to the cell's Stage 2 lock, so it is refused."})
            return False
        if kind in stage2_lock.NEVER_REFUSED or method != "POST":
            return None
        who = self._who()
        email = who.get("email") if isinstance(who.get("email"), str) and who.get("email") else None
        guest = bool(who.get("guest")) or workspace.startswith("guest-")
        if (guest or email is None) and kind in stage2_lock.ACCOUNT_ROUTE_KINDS:


            return None
        try:


            spec = stage2_lock.TARGETS.get(path, "")
            if kind in ("write", "cancel", "pin") and stage2_lock.free_now(
                    SAVES_DIR, None if spec.startswith("run:") else workspace):
                return None
            target = self._stage2_lock_target(path, kind, workspace, query, actor=email or "workspace:" + workspace)
            if target is None:
                _log_access(self, path, workspace, "stage2-lock-unreadable-body", email)
                too_big = self._content_length(-1) > self._stage2_body_limit(path, kind)
                if getattr(self, "_stage2_replay", None) is None:

                    self.close_connection = True
                    self._drain_pending = not too_big
                self._json(413 if too_big else 400, {"ok": False, "reason": "stage2_lock", "error": (
                    "This request's body is larger than this route accepts, so the cell's Stage 2 lock cannot "
                    "decide it, and it is refused." if too_big else
                    "This request's body is not one JSON object, so the cell's Stage 2 lock cannot decide it, and "
                    "it is refused.")})
                return False
            result = stage2_lock.check(SAVES_DIR, kind=kind, actor=email, guest=guest,
                                       driver=query.get("s2d", [""])[0] or None, workspace=workspace,
                                       admin=_is_admin(self, _refresh_auth()),
                                       pendant_checked=query.get("s2_pendant", [""])[0] == "1", **target)
        except stage2_lock.Refused as exc:
            _log_access(self, path, workspace, f"stage2-lock-refused-{exc.reason}", email)
            self._json(exc.status, {"ok": False, "reason": exc.reason, "error": str(exc)})
            return False
        except stage2_lock.Unreadable as exc:
            _log_access(self, path, workspace, f"stage2-lock-unreadable-{exc.what}", email)
            self._json(503, {"ok": False, "reason": "stage2_lock", "error": exc.text()})
            return False
        except OSError:
            self._json(503, {"ok": False, "reason": "stage2_lock", "error":
                             "The cell's Stage 2 lock cannot be read or written right now. Retry shortly."})
            return False
        if result and result.get("chain_only"):

            self._stage2_chain_only = result["chain_only"]
            return None
        follow = {"workspace": workspace, "actor": email, **target, **(result or {})}
        if result or target.get("finish"):
            self._stage2_gate_pending = follow
            return follow
        return None

    @staticmethod
    def _stage2_body_limit(path: str, kind: str) -> int:


        if kind == "export":
            return record_store.MAX_REVISION_BYTES
        if kind == "stage2":
            return STAGE2_BODY_BYTES
        if kind == "cancel":
            return CELL_CANCEL_BODY_BYTES
        if kind == "pin":
            return 65536
        if path == "/api/cell/send":
            return CELL_SEND_BODY_BYTES
        if kind == "write":
            if path == "/api/builds/layer-history":
                from . import layer_history
                return 2 * layer_history.MAX_BYTES + 4096

            return record_store.MAX_REVISION_BYTES
        raise KeyError(f"no body cap declared for governed route {path}")

    def _stage2_lock_target(self, path: str, kind: str, workspace: str, query: dict, *, actor: str) -> dict | None:


        if kind == "build":
            run = query.get("run", [None])[0] or None
            return {"build_id": query.get("build_id", [None])[0] or None,
                    "run": run if isinstance(run, str) and runs.RUN_RE.fullmatch(run) else None,
                    "finish": path == "/api/run/finish"}
        if kind == "cell":
            return {"what": stage2_lock.CELL_TEXT.get(path)}
        if kind == "write":
            return self._stage2_write_target(path, kind, workspace, query, actor)
        if kind == "pin":
            if stage2_lock.PIN_ROUTES.get(path) == "always":
                return {"pin": True}
            obj = self._peek_json(self._stage2_body_limit(path, kind))
            return None if not isinstance(obj, dict) else {"pin": obj.get("pin") is True}
        obj = self._peek_json(self._stage2_body_limit(path, kind))
        if not isinstance(obj, dict):
            return None
        if kind == "cancel":

            job_id = obj.get("id")
            try:
                job = next((item for item in cell_link.jobs(SAVES_DIR) if item.get("id") == job_id), None)
            except (OSError, ValueError):
                return {"unknown": True}
            if job is None:
                return {}
            return {"run": job.get("run"), "target_workspace": job.get("workspace")}
        if kind == "export":
            values = obj.get("query") if isinstance(obj.get("query"), dict) else {}
            master = path == "/api/programs/stage2-master"
            stage2_on = master or values.get("stage2") == "1"
            return {"build_id": obj.get("build_id") if isinstance(obj.get("build_id"), str) else None,
                    "stage2": stage2_on, "start": not master and stage2_on and values.get("s2_attest") == "new"}
        if kind == "stage2":
            run = obj.get("run")
            return {"run": run if isinstance(run, str) and runs.RUN_RE.fullmatch(run) else None,
                    "build_id": obj.get("build_id") if isinstance(obj.get("build_id"), str) else None}

        run = obj.get("run")
        prefix = runs.RUN_RE.match(run) if isinstance(run, str) else None
        run = prefix.group(0) if prefix else None
        stage2_on = False
        if run is not None:
            try:
                stage2_on = stage2_chain.plan(runs.load(SAVES_DIR, workspace, run)) is not None
            except (OSError, ValueError, LookupError):
                stage2_on = False
        return {"run": run, "stage2": stage2_on}

    def _stage2_write_target(self, path: str, kind: str, workspace: str, query: dict, actor: str) -> dict | None:

        spec = stage2_lock.TARGETS.get(path)
        if spec is None:
            return {}

        def text(value):
            return value if isinstance(value, str) and value else None

        source, field = spec.split(":", 1)
        if source == "query":
            if field == "kind-id":

                return ({"build_id": text(query.get("id", [None])[0])}
                        if query.get("kind", [""])[0] == "build" else {})
            return {"build_id": text(query.get(field, [None])[0])}
        if source == "run" and field == "query":
            return self._stage2_run_target(text(query.get("run", [None])[0]))
        obj = self._peek_json(self._stage2_body_limit(path, kind))
        if not isinstance(obj, dict):
            return None
        if source == "body":
            return {"build_id": text(obj.get(field))}
        if source == "run":
            return self._stage2_run_target(text(obj.get("run")))

        program = text(obj.get(field))
        if program is None:
            return {}
        try:
            store = build_routes.store_for(SAVES_DIR, workspace, actor)
            revision = store.read(actor, record_store.Ref(workspace, "program", program))
        except (OSError, ValueError, LookupError, PermissionError, record_store.RecoveryRequired):
            return {"unknown": True}
        if revision is None:
            return {}
        return {"build_id": text(revision.record["data"]["build_ref"]["id"])}

    @staticmethod
    def _stage2_run_target(run: str | None) -> dict:


        from . import run_log_store

        if run is None or not runs.RUN_RE.fullmatch(run) or run not in stage2_lock.governed_runs(SAVES_DIR):
            return {}
        try:
            return {"run": run, "target_workspace": run_log_store.run_workspace(SAVES_DIR, run)}
        except (OSError, ValueError):
            return {"run": run, "target_workspace": None}

    def _peek_json(self, limit: int):


        replay = getattr(self, "_stage2_replay", None)
        if replay is not None:
            return replay[1]
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get_all("Transfer-Encoding") is not None or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,10}", lengths[0]) or not 0 < int(lengths[0]) <= limit):
            return None
        length = int(lengths[0])
        try:
            body = self.rfile.read(length)
        except OSError:
            body = b""
        self._stage2_real_rfile = self.rfile
        self.rfile = _Replay(body, self.rfile)
        value = None
        if len(body) == length:
            try:
                value = json.loads(body, object_pairs_hook=cell_link._unique_object)
            except (ValueError, UnicodeDecodeError, RecursionError):
                value = None
        self._stage2_replay = (body, value)
        return value

    def _stage2_lock_after(self) -> None:


        real = getattr(self, "_stage2_real_rfile", None)
        if real is not None:
            self.rfile = real
            self._stage2_real_rfile = None
        self._stage2_replay = None
        self._stage2_chain_only = None
        pending = getattr(self, "_stage2_gate_pending", None)
        self._stage2_gate_pending = None
        if pending:
            self._stage2_lock_settle(pending, False)

    def _stage2_lock_settle(self, gate, ok: bool) -> None:


        cleared = gate.get("cleared_finish") if gate.get("finish") and ok else None
        if cleared:


            try:
                stage2_lock.note_cleared_finish(SAVES_DIR, workspace=cleared["workspace"], run=cleared["run"],
                                                actor=gate["actor"], box=cleared["box"],
                                                pendant_checked=cleared["pendant_checked"], via="build")
            except (OSError, ValueError, LookupError, stage2_lock.Unreadable) as exc:
                print(f"[waam] Stage 2 lock audit of a cleared Finish failed: {exc!r}", file=sys.stderr, flush=True)
        try:
            if gate.get("claimed") and not ok:
                stage2_lock.rollback(SAVES_DIR, gate["claimed"])
            elif gate.get("claimed") and gate.get("build_id"):
                self._stage2_lock_bind(gate)
            if gate.get("finish") and ok:
                stage2_lock.finished(SAVES_DIR, workspace=gate["workspace"], actor=gate["actor"],
                                     run=gate.get("run"), build_id=gate.get("build_id"))
        except (OSError, ValueError, LookupError, stage2_lock.Unreadable) as exc:
            print(f"[waam] Stage 2 lock follow-up failed: {exc!r}", file=sys.stderr, flush=True)

    @staticmethod
    def _stage2_lock_bind(gate) -> None:
        run = stage2_lock.build_open_run(SAVES_DIR, gate["workspace"], gate["actor"], gate["build_id"])
        if run is None:
            return
        try:
            plan = stage2_chain.plan(runs.load(SAVES_DIR, gate["workspace"], run))
        except (OSError, ValueError, LookupError):
            plan = None
        if plan is not None:
            stage2_lock.bind_run(SAVES_DIR, gate["claimed"], run=run, master=stage2.master_name(plan["base"]),
                                 first=plan["first"], last=plan["last"])

    @staticmethod
    def _stage2_lock_event(lock: dict, event: dict) -> None:

        stage2_lock.write_run_event(SAVES_DIR, lock, event)

    def _stage2_lock_view(self, email: str, workspace: str, query: dict) -> dict:


        run = query.get("run", [""])[0] or None
        try:
            return {"lock": stage2_lock.view(SAVES_DIR, actor=email, driver=query.get("s2d", [""])[0] or None,
                                             workspace=workspace, admin=_is_admin(self, _refresh_auth()),
                                             run=run if isinstance(run, str) and runs.RUN_RE.fullmatch(run) else None)}
        except OSError:
            return {}

    def _api_stage2_lock(self, workspace: str, method: str, query: dict) -> None:


        from . import run_contexts

        path = "/api/stage2/lock"
        email = self._cell_account(path, workspace)
        if email is None:
            return
        who = self._who()
        driver = query.get("s2d", [""])[0] or None
        if method == "GET":
            self._json(200, {"ok": True, **self._stage2_lock_view(email, workspace, query)})
            return
        obj = self._cell_json(STAGE2_LOCK_BODY_BYTES)
        if obj is None:
            return
        action = obj.get("action")
        run = obj.get("run")
        target_ws = obj.get("workspace")
        if (action not in ("takeover", "release", "force-free", "force-clear")
                or set(obj) - {"action", "confirm_holder", "pendant_checked", "run", "reason", "changes_seen",
                               "workspace"}
                or (run is not None and (not isinstance(run, str) or not runs.RUN_RE.fullmatch(run)))
                or (target_ws is not None and (action != "force-clear" or not isinstance(target_ws, str)))):
            self._json(400, {"ok": False, "error": "Choose takeover, release, force-free or force-clear."})
            return
        admin = _is_admin(self, _refresh_auth())
        try:
            if action == "takeover":
                event = stage2_lock.takeover(SAVES_DIR, actor=email, guest=bool(who.get("guest")), driver=driver,
                                             workspace=workspace, admin=admin, run=run,
                                             changes_seen=obj.get("changes_seen"),
                                             confirm_holder=obj.get("confirm_holder"),
                                             pendant_checked=obj.get("pendant_checked"),
                                             record_event=self._stage2_lock_event)
            elif action == "release":
                event = stage2_lock.release(SAVES_DIR, actor=email, guest=bool(who.get("guest")),
                                            workspace=workspace, admin=admin,
                                            pendant_checked=obj.get("pendant_checked"),
                                            record_event=self._stage2_lock_event)
            elif action == "force-free":
                event = stage2_lock.force_free(SAVES_DIR, actor=email, admin=admin, reason=obj.get("reason"),
                                               pendant_checked=obj.get("pendant_checked"),
                                               record_event=self._stage2_lock_event)
            else:
                event = stage2_lock.force_clear(SAVES_DIR, actor=email, admin=admin, run=run, workspace=target_ws,
                                                reason=obj.get("reason"), pendant_checked=obj.get("pendant_checked"),
                                                record_event=self._stage2_lock_event)
        except stage2_lock.Refused as exc:
            _log_access(self, path, workspace, f"stage2-lock-{action}-refused-{exc.reason}", email)
            self._json(exc.status, {**exc.extra, "ok": False, "reason": exc.reason, "error": str(exc)})
            return
        except stage2_lock.Unreadable as exc:
            self._json(503, {"ok": False, "reason": "stage2_lock", "error": exc.text()})
            return
        except (run_contexts.NoOpenRun, record_store.Conflict, record_store.RecoveryRequired, PermissionError,
                ValueError) as exc:
            self._json(409, {"ok": False, "reason": "stage2_lock", "error":
                             "The takeover or release could not be written into the run's record, so the cell's "
                             f"lock did not change: {str(exc)[:200]}"})
            return
        except OSError:
            self._json(503, {"ok": False, "reason": "stage2_lock", "error":
                             "The cell's Stage 2 lock or the run's record cannot be written right now, so the "
                             "lock did not change. Retry shortly."})
            return
        _log_access(self, path, workspace, f"stage2-lock-{event['event']}", email)
        self._json(200, {"ok": True, "event": {key: event.get(key) for key in
                                               ("event", "by", "from", "at", "run", "run_record")},
                         **self._stage2_lock_view(email, workspace, query)})

    def do_GET(self):
        url = urlparse(self.path)
        if url.path.startswith(EXCEL_SYNC_PREFIX):
            self._excel_sync(url.path, "GET", parse_qs(url.query))
            return
        if url.path.startswith("/api/run-logs/excel/"):
            self._excel_feed(url.path)
            return
        query = parse_qs(url.query, keep_blank_values=url.path in ("/api/sense-job", "/api/cycle-job"))
        with_blanks = parse_qs(url.query, keep_blank_values=True)
        for key in ("ctwd", "measure_every", "measure_times", "measure_pause", "measure_clean", "measure_pre_weld", "test_job"):
            if key not in query and key in with_blanks:
                query[key] = [""]
        if url.path.startswith("/auth/"):
            self._auth_route(url.path, query)
            return


        if url.path == "/favicon.ico":
            self._send(200, branding.favicon_ico(), "image/x-icon")
            return
        if url.path.rstrip("/").lower() in SIGN_IN_ALIASES:


            cfg = _refresh_auth()
            _log_access(self, url.path, None,
                        "signin-door" if cfg else "signin-door-off")
            self._redirect("/auth/login" if cfg else "/")
            return
        auth = self._account_access(url.path, query)
        if auth is None:
            return
        workspace, tok = auth
        if url.path == "/api/reload-notice":
            from .reload_notice import active_notice
            notice = active_notice(SAVES_DIR)
            if notice:
                notice["guest"] = bool(self._who().get("guest"))
            self._json(200, notice)
            return
        if ("build_id" in query and url.path not in build_routes.GET_PATHS
                and url.path not in build_routes.RUN_READ_PATHS and url.path not in build_routes.RUN_PAGE_PATHS
                and url.path not in build_routes.BUILD_SCOPED_GET_PATHS):
            self._json(409, {"ok": False, "error": build_routes.RUN_NOT_LINKED
                             if url.path.startswith("/api/run") else
                             "This route does not yet accept a saved build context."})
            return
        if self._admin_gate(url.path, workspace):
            return
        if self._stage2_lock_gate(url.path, "GET", workspace, query) is False:
            return
        if url.path in ("/api/jbi", "/api/cycle-job", "/api/sense-job", "/api/layer-sense-job", "/api/ros2", "/api/gcode"):


            if self._cross_site_post():
                return
            if not self._valid_run_name(query):
                return
        if url.path in ("/api/jbi", "/api/cycle-job", "/api/sense-job", "/api/layer-sense-job", "/api/ros2",
                        "/api/gcode", "/api/run", "/api/run/cooling", "/api/run/decay", "/api/thermal-plan",
                        "/run-sheet"):
            if not self._valid_run_job(query):
                return
        cookie = None
        qk = query.get("k", [None])[0]
        if _same_token(qk, tok):


            cookie = f"waam={tok}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=86400"
        email = self._who().get("email")
        if url.path == "/" and "visual" in query:


            asset = web_assets.find(query["visual"][0])
            if asset is None:
                self._send(404, b"unknown visual", "text/plain")
                return
            compressed = web_assets.accepts_gzip(self.headers.get("Accept-Encoding", ""))
            headers = {"Vary": "Accept-Encoding"}
            if compressed:
                headers["Content-Encoding"] = "gzip"


            self._cache_policy = FIXED_ASSET_CACHE
            self._send(200, asset["gzip"] if compressed else asset["body"], asset["type"], None, headers)
        elif url.path == "/" and "build" in query:
            self._build_page(workspace, query, cookie, tok)
        elif url.path == "/":
            if _state(workspace).get("html") is None:
                if not _SLICE_SEM.acquire(blocking=False):
                    self._send(503, _busy_page().encode("utf-8"),
                               "text/html; charset=utf-8", cookie,
                               {"Retry-After": "5"})
                    return
                lock = _ws_lock(workspace)
                if not lock.acquire(blocking=False):
                    _SLICE_SEM.release()
                    self._send(503, _busy_page().encode("utf-8"),
                               "text/html; charset=utf-8", cookie,
                               {"Retry-After": "5"})
                    return
                try:
                    body = _default_page(workspace, email).encode("utf-8")
                finally:
                    lock.release()
                    _SLICE_SEM.release()
                self._send(200, body, "text/html; charset=utf-8", cookie)
            else:
                self._send(200, _default_page(workspace, email).encode("utf-8"),
                           "text/html; charset=utf-8", cookie)
        elif url.path == "/run-logs" or url.path.startswith("/run-logs/"):
            if not email or self._who().get("guest") or workspace.startswith("guest-"):
                self._json(403, {"ok": False, "error": "Sign in to use run logs."})
                return
            if url.path == "/run-logs/":
                self._redirect("/run-logs", cookie)
                return
            page = page_for_path(url.path)
            if page is None:
                self._send(404, b"not found", "text/plain", cookie)
                return
            self._send(200, render_run_logs(page).encode("utf-8"), "text/html; charset=utf-8", cookie)
        elif url.path in human_log_routes.GET_PATHS:
            human_log_routes.dispatch(self, SAVES_DIR, workspace, url.path, "GET", query,
                                      admin=_is_admin(self, _refresh_auth()))
        elif url.path in build_routes.GET_PATHS:
            if not self._wrong_workspace(query.get("ws", [""])[0], workspace):
                build_routes.dispatch(self, SAVES_DIR, workspace, url.path, "GET", query, runtime=sys.modules[__name__])
        elif url.path == "/api/cell/status":
            self._api_cell_status(workspace)
        elif url.path == "/api/stage2/status":
            self._api_stage2(workspace, url.path, query)
        elif url.path == "/api/stage2/health":
            if self._cell_account(url.path, workspace) is None:
                return
            try:
                heartbeat = cell_link.box(SAVES_DIR)
            except (OSError, ValueError):
                heartbeat = {}
            metrics = server_health.snapshot(
                SAVES_DIR, busy_workers=getattr(self.server, "busy_workers", None),
                worker_limit=MAX_HANDLER_THREADS, cell_online=heartbeat.get("online"),
                heartbeat_age_s=heartbeat.get("last_seen_age_s"))
            self._json(200, {"ok": True, **metrics})
        elif url.path == "/api/stage2/lock":
            self._api_stage2_lock(workspace, "GET", query)
        elif url.path == "/api/cell/live":
            self._api_cell_live(workspace, query)
        elif url.path == "/api/events":
            if not self._wrong_workspace(query.get("ws", [""])[0], workspace):
                self._api_events(workspace)
        elif url.path == "/api/cell/thermal":
            self._api_cell_thermal(workspace)
        elif url.path == "/api/cell/thermal/range-calibration":
            self._api_range_calibration(workspace)
        elif url.path == "/api/cell/thermal/image":
            self._api_cell_thermal_image(workspace, query)
        elif url.path == "/api/cell/thermal/preview":
            self._api_cell_thermal(workspace, preview=True)
        elif url.path == "/api/cell/var-fresh":
            self._api_cell_var_fresh(workspace)
        elif url.path == "/api/cell/fetch":
            self._api_cell_fetch_get(workspace, query)
        elif url.path == "/api/run-logs/excel-access":
            if not self._wrong_workspace(query.get("ws", [""])[0], workspace):
                self._api_excel_access(workspace)
        elif url.path in ("/api/run-logs", "/api/run-logs/detail", "/api/run-logs/export", "/api/run-logs/pinned",
                          "/api/run-logs/packets", "/api/run-logs/packets/pdf", "/api/run-logs/scans",
                          "/api/run-logs/scans/detail", "/api/run-logs/scans/crop", "/api/run-logs/workbook",
                          "/api/run-logs/workbooks", "/api/run-logs/workbooks/syncs", "/api/run-logs/drafts",
                          "/api/run-logs/cell", "/api/run-logs/cell-series", "/api/run-logs/cell/csv",
                          "/api/run-logs/cell/file", "/api/run-logs/file", "/api/run-logs/record",
                          "/api/run-logs/build-runs", "/api/run-logs/weld-data-log", "/api/run-logs/width-file"):
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return

            if (url.path == "/api/run-logs/weld-data-log" and query.get("file", [""])[0] == "1"
                    and self._cross_site_post()):
                return

            if url.path == "/api/run-logs/workbook" and self._cross_site_post():
                return
            action = {"/api/run-logs": "list", "/api/run-logs/packets": "packets",
                      "/api/run-logs/packets/pdf": "packet-pdf", "/api/run-logs/scans": "scans",
                      "/api/run-logs/scans/detail": "scan",
                      "/api/run-logs/scans/crop": "scan-crop", "/api/run-logs/workbook": "workbook",
                      "/api/run-logs/workbooks": "workbooks",
                      "/api/run-logs/workbooks/syncs": "workbook-syncs",
                      "/api/run-logs/cell-series": "cell-series",
                      "/api/run-logs/cell/csv": "cell-csv",
                      "/api/run-logs/cell/file": "cell-file"}.get(url.path) or url.path.rsplit("/", 1)[1]
            run_log_routes.dispatch(self, SAVES_DIR, workspace, action, query,
                                    admin=_is_admin(self, _refresh_auth()), packet_key=RUN_PACKET_KEY,
                                    workbook_server=_workbook_server(), owners=_workspace_owners)
        elif url.path == "/run-sheet":
            if not email or workspace.startswith("guest-"):
                self._json(403, {"ok": False, "error": "Sign in to keep a run log."})
                return
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return
            if "build_id" in query:
                self._build_run_sheet(workspace, query, cookie)
                return
            try:
                with _ws_lock(workspace):
                    requested = query.get("run", [""])[0].strip()
                    raw_job = query.get("run_job", [""])[0]
                    if requested:
                        try:
                            accepts = runs.takes_entries(SAVES_DIR, workspace, requested)
                            bound = runs._bound(SAVES_DIR, workspace, requested)
                        except ValueError:
                            accepts = bound = False
                        if bound:

                            self._run_sheet_in_build(cookie)
                            return
                        if not accepts:
                            self._json(409, {"ok": False, "error":
                                             "The open run changed. Reopen the Run data sheet."})
                            return
                        record = runs.summary(SAVES_DIR, workspace, run=requested)["active"]
                    elif raw_job.strip():
                        try:
                            record = runs.summary(SAVES_DIR, workspace, job=runs.job_key(raw_job),
                                                  skip=_archived_run_ids)["active"]
                        except ValueError:

                            record = runs.pinned(SAVES_DIR, workspace)
                            if not (record and runs._bound(SAVES_DIR, workspace, record["run"])):
                                raise
                    else:
                        record = runs.summary(SAVES_DIR, workspace)["active"]
                    if record is not None and not requested and runs._bound(SAVES_DIR, workspace, record["run"]):
                        self._run_sheet_in_build(cookie)
                        return
                    rows, times = _run_sheet_data(workspace, record)
                self._send(200, render_run_sheet(record, rows, times, workspace=workspace).encode("utf-8"),
                           "text/html; charset=utf-8", cookie)
            except (ValueError, OSError):
                self._json(500, {"ok": False, "error": "The run sheet could not be read. Please retry."})
        elif url.path == "/admin":


            cfg = _refresh_auth()
            if not _is_admin(self, cfg):
                _log_access(self, url.path, workspace, "admin-denied", email)
                self._send(403, _admin_denied_page().encode("utf-8"),
                           "text/html; charset=utf-8")
                return
            self._send(200, _admin_page(cfg).encode("utf-8"),
                       "text/html; charset=utf-8", cookie)
        elif url.path == "/admin/thermal/monitor":
            if not _is_admin(self,_refresh_auth()):
                self._deny_admin(url.path,workspace)
                return
            from .reference_monitor_page import render_reference_monitor
            self._send(200,render_reference_monitor().encode(),"text/html; charset=utf-8",cookie)
        elif url.path == "/api/admin/thermal/monitor":
            self._api_reference_monitor(workspace)
        elif url.path == "/api/admin/thermal/procedure":
            self._api_thermal_procedure(workspace, identifier=query.get("id", [None])[0])
        elif url.path == "/api/admin/thermal/monitor/csv":
            self._api_reference_monitor(workspace,capture_id=query.get("id",[""])[0])
        elif url.path == "/admin/thermal/range-calibration":
            if self._cell_account(url.path, workspace) is None:
                return
            from .thermal_calibration_page import render_range_calibration
            self._send(200, render_range_calibration(admin=_is_admin(self, _refresh_auth())).encode(),
                       "text/html; charset=utf-8", cookie)
        elif url.path == "/admin/thermal":
            cfg = _refresh_auth()
            if not _is_admin(self, cfg):
                if self._cell_account(url.path, workspace) is None:
                    return
                from .thermal_calibration_page import render_range_calibration
                self._send(200, render_range_calibration(admin=False).encode(),
                           "text/html; charset=utf-8", cookie)
                return
            self._send(200, render_admin_thermal().encode("utf-8"),
                       "text/html; charset=utf-8", cookie)
        elif url.path == "/api/admin/state":
            cfg = _refresh_auth()
            if not _is_admin(self, cfg):
                self._deny_admin(url.path, workspace)
                return
            self._json(200, _admin_state(cfg))
        elif url.path == "/api/admin/thermal":
            self._api_admin_thermal(workspace)
        elif url.path == "/api/desktop-release":
            releases = [
                {"id": key,
                 **{field: release[field] for field in (
                     "version", "size", "sha256", "platform", "signed",
                     "notarized", "published_at", "notes",
                 )},
                 "url": "/download/desktop/" + key,
                 **({"signature": release["signature"]} if "signature" in release else {})}
                for key, release in desktop_release.load_all().items()
            ]
            self._json(200, {"available": bool(releases), "releases": releases})
        elif url.path == "/download/desktop" or url.path.startswith("/download/desktop/"):

            key = (desktop_release.DEFAULT_PLATFORM if url.path == "/download/desktop"
                   else url.path[len("/download/desktop/"):])
            opened = (desktop_release.open_release(platform=key)
                      if key in desktop_release.PLATFORMS else None)
            if opened is None:
                self._send(404, b"No desktop build has been published on this server yet.\n",
                           "text/plain; charset=utf-8")
            else:
                self._desktop_download(opened, workspace, cookie, url.path)
        elif url.path == "/api/gcode":
            with _ws_lock(workspace):
                if self._registration_pending(workspace):
                    return
                with _LOCK:
                    st = _STATES.get(workspace) or {}
                    tp = st.get("toolpath")
                    part = (st.get("emit") or {}).get("part", "part")
                if tp is None:
                    self._send(404, b"No sliced build is available.", "text/plain")
                elif self._stale_gen(workspace, query):


                    return
                else:


                    name = re.sub(r"\.stl$", "", str(part), flags=re.I)
                    name = re.sub(r"[^A-Za-z0-9 _.-]", "_", name).strip(" .")[:100] or "part"
                    try:
                        body = to_gcode(tp).encode("utf-8")
                    except ValueError as exc:
                        self._json(409, {"ok": False, "reason": "measurement", "error": str(exc)})
                        return
                    archive = self._archive(workspace, "gcode", body, name=name)
                    filed = self._file_run(workspace, "GCODE", body, name=name, ext=".gcode", query=query)
                    self._send(200, body,
                               "text/plain; charset=utf-8", cookie, extra={
                                   "Content-Disposition": f'attachment; filename="{name}.gcode"',
                                   "X-Waam-Archive": archive,
                                   "X-Waam-Run": filed,
                               })
        elif url.path in ("/api/run", "/api/run/cooling", "/api/run/decay"):
            if not self._wrong_workspace(query.get("ws", [""])[0], workspace):
                self._api_run(workspace, "summary" if url.path == "/api/run" else url.path.rsplit("/", 1)[1], query)
        elif url.path == "/api/thermal-plan":
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return
            if "build_id" in query:

                self._api_thermal_plan(workspace, query, build_id=query["build_id"][0])
            else:
                with _ws_lock(workspace):
                    self._api_thermal_plan(workspace, query)
        elif url.path == "/api/whoami":


            who = self._who()
            cfg = _refresh_auth()
            self._json(200, {"ok": True, "workspace": workspace,
                             "gen": _state(workspace).get("gen"),
                             "email": who.get("email"),
                             "known": who.get("known"),
                             "sso": who.get("outcome") == "ok-sso",
                             "guest": bool(who.get("guest")),


                             "admin": _is_admin(self, cfg),
                             "library_owner": (stl_library.owner_id(who["email"])
                                               if who.get("outcome") == "ok-sso" else None),


                             "sign_in_url": SIGN_IN_PATH if cfg else None,
                             "sign_in_label": cfg.label if cfg else None})
        elif url.path == "/api/bead-presets":
            self._json(200, {"ok": True, "presets": _bead_presets()})
        elif url.path == "/api/bead-predict":
            try:
                self._json(*bead_predict_reply(query))
            except Exception as exc:
                print(f"[waam] bead prediction failed: {exc}", file=sys.stderr, flush=True)
                self._json(200, {"ok": False, "error": "Bead prediction unavailable"})
        elif url.path == "/api/preferences":
            self._api_preferences(query)
        elif url.path in ("/api/jbi", "/api/cycle-job"):
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return
            with _ws_lock(workspace):
                if not self._registration_pending(workspace):
                    if url.path == "/api/cycle-job":
                        self._api_cycle_job(workspace, query)
                    else:
                        self._api_jbi(workspace, query)
        elif url.path == "/api/sense-job":
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return
            with _ws_lock(workspace):
                self._api_sense_job(workspace, query)
        elif url.path in ("/api/reindex/profile", "/api/reindex/profiles"):
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return
            with _ws_lock(workspace):
                if url.path == "/api/reindex/profile":
                    self._api_reindex_profile(workspace, query)
                else:
                    self._api_reindex_profiles(workspace)
        elif url.path == "/api/layer-sense-job":
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return
            with _ws_lock(workspace):
                if not self._registration_pending(workspace):
                    self._api_layer_sense_job(workspace, query)
        elif url.path == "/api/ros2":
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return
            with _ws_lock(workspace):
                if not self._registration_pending(workspace):
                    self._api_ros2(workspace, query)
        elif url.path == "/api/fixtures":
            from . import cell_lc
            fx = cell_lc.CALIBRATION.get("fixtures") or {}
            self._json(200, {"ok": True, "fixtures": sorted(fx),
                             "active": cell_lc.CALIBRATION.get("active_fixture")})
        elif url.path in ("/api/library", "/api/library/file", "/api/admin/library"):
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return
            self._api_library_get(workspace, url.path, query)
        elif url.path == "/api/jobs":
            if self._wrong_workspace(query.get("ws", [""])[0], workspace):
                return
            self._api_jobs(workspace)
        elif url.path == "/api/passkey/list":
            self._api_passkey(url.path, workspace)
        elif url.path in controller_file_routes.GET_PATHS:
            self._controller_files(url.path, "GET", query, workspace)
        else:
            self._send(404, b"not found", "text/plain")

    def _api_preferences(self, query: dict) -> None:

        who = self._who()
        email = who.get("email")
        if who.get("outcome") != "ok-sso" or not email or who.get("guest"):
            self._json(403, {"ok": False, "error": "Sign in to save personal display preferences."})
            return
        identity = ui_preferences.owner_id(email)
        expected = query.get("owner", [""])[0]

        if (self.command == "POST" or "owner" in query) and not _same_token(expected, identity):
            self._json(409, {"ok": False, "error":
                            "The signed-in account changed. Reopen Settings before saving preferences."})
            return
        try:
            if self.command == "POST":
                if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                    self._json(415, {"ok": False, "error": "Send UI preferences as application/json."})
                    return
                length = self._content_length(0)
                if length <= 0 or length > ui_preferences.MAX_BYTES:
                    self._json(413 if length > ui_preferences.MAX_BYTES else 400,
                               {"ok": False, "error": "Send a complete UI preferences object (at most 4 KB)."})
                    return
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ui_preferences.InvalidPreferences("The preferences request was incomplete. Retry.")
                preferences = UI_PREFERENCES.save(email, ui_preferences.decode(body))
            else:
                preferences = UI_PREFERENCES.get(email)
        except ui_preferences.InvalidPreferences as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        except ui_preferences.PreferencesUnavailable as exc:
            self._json(503, {"ok": False, "error": str(exc)})
            return
        self._json(200, {"ok": True, "owner_id": identity, "preferences": preferences})


    def _auth_route(self, path: str, query: dict) -> None:


        cfg = _refresh_auth()
        if cfg is None or path not in ("/auth/login", "/auth/callback",
                                       "/auth/logout", "/auth/signin",
                                       "/auth/register", "/auth/guest",
                                       "/auth/verify", "/auth/resend",
                                       "/auth/forgot", "/auth/reset",
                                       "/auth/passkey/login/options",
                                       "/auth/passkey/login/verify"):


            self._send(404, b"not found", "text/plain")
            return
        if path.startswith("/auth/passkey/login/"):
            self._auth_passkey_login(cfg, path)
            return
        if path == "/auth/logout":
            sid = _cookie_value(self, SESSION_COOKIE)
            had = oidc.drop_session(sid)
            _log_access(self, path, None, "logout" if had else "logout-none")
            self._redirect("/", f"{SESSION_COOKIE}=; Path=/; HttpOnly; Secure; "
                                "SameSite=Lax; Max-Age=0")
            return
        if path == "/auth/login":
            want = query.get("do", [""])[0] or (
                "up" if query.get("new", [""])[0] else "")
            if cfg.local or want == "choose":


                mode = {"in": "in", "up": "up"}.get(want, "choose")
                _log_access(self, path, None, f"signin-{mode}")
                self._send(200, _signin_page(cfg, mode=mode).encode("utf-8"),
                           "text/html; charset=utf-8")
                return
            _log_access(self, path, None, "signin-start")
            target, binding = oidc.begin_login(cfg)


            self._redirect(target, f"{LOGIN_COOKIE}={binding}; Path=/auth/; "
                                   f"HttpOnly; Secure; SameSite=Lax; "
                                   f"Max-Age={oidc.PENDING_TTL_S}")
            return
        if path == "/auth/guest":
            if self.command != "POST":
                self._redirect(SIGN_IN_PATH)
                return
            client, _via = _client(self)
            budget = accounts.guest_allowed(client)
            if budget:
                _log_access(self, path, None, "REFUSED-ratelimit")
                self._send(429, _signin_page(cfg, error=budget).encode("utf-8"),
                           "text/html; charset=utf-8")
                return
            gid = _new_guest()
            accounts.record_guest(client)
            _log_access(self, path, _guest_workspace(gid), "guest-start")


            self._redirect("/", f"{GUEST_COOKIE}={gid}; Path=/; HttpOnly; "
                                "Secure; SameSite=Lax")
            return
        if path == "/auth/forgot":
            if not cfg.local:


                self._redirect(SIGN_IN_PATH)
                return
            if self.command != "POST":
                self._send(200, _forgot_page().encode("utf-8"),
                           "text/html; charset=utf-8")
                return
            self._auth_forgot(cfg)
            return
        if path == "/auth/reset":
            if self.command != "POST" or not cfg.local:
                self._redirect(SIGN_IN_PATH)
                return
            self._auth_reset(cfg)
            return
        if path in ("/auth/verify", "/auth/resend"):
            if self.command != "POST":
                self._redirect(SIGN_IN_PATH)
                return
            self._auth_verify(cfg, path)
            return
        if path in ("/auth/signin", "/auth/register"):


            if self.command != "POST":
                self._redirect("/auth/login")
                return
            self._auth_local(cfg, path)
            return
        self._auth_callback(cfg, query)

    def _who(self) -> dict:
        return getattr(self, "waam_who", None) or {}

    def _content_length(self, bad: int) -> int:

        try:
            return int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return bad

    def _read_form(self, limit: int = 4096) -> dict:


        length = self._content_length(0)
        if length <= 0 or length > limit:
            return {}
        raw = self.rfile.read(length).decode("utf-8", "replace")
        return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

    def _read_json(self, limit: int = 16384) -> dict:


        length = self._content_length(0)
        if length <= 0 or length > limit:
            return {}
        try:
            obj = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
        except ValueError:
            return {}
        return obj if isinstance(obj, dict) else {}

    def _auth_passkey_login(self, cfg: oidc.AuthConfig, path: str) -> None:


        if not passkeys.available():
            self._json(501, {"ok": False, "error": "Passkeys are not enabled on this server."})
            return
        if self.command != "POST":
            self._redirect(SIGN_IN_PATH)
            return
        client, _via = _client(self)
        if path.endswith("/options"):
            handle, options = passkeys.authentication_options(cfg.public_url)
            _log_access(self, path, None, "passkey-challenge")
            self._json(200, {"ok": True, "handle": handle, "options": json.loads(options)})
            return

        body = self._read_json()
        credential = json.dumps(body.get("credential"))
        try:
            cid = passkeys.credential_id_from(credential)
        except passkeys.WebAuthnError:
            self._json(400, {"ok": False, "error": "Malformed passkey response."})
            return
        found = WEBAUTHN.find(cid)
        if found is None:
            _log_access(self, path, None, "REFUSED-passkey", None, False)
            self._json(400, {"ok": False, "error": "That passkey is not recognized. Sign in with your password."})
            return
        email, cred = found
        locked = accounts.locked_out(email, client)
        if locked:
            _log_access(self, path, None, "REFUSED-ratelimit", email, False)
            self._json(429, {"ok": False, "error": locked})
            return
        try:


            new_count = passkeys.verify_authentication(
                cfg.public_url, body.get("handle", ""), credential, cred,
                require_uv=(email or "").strip().lower() in cfg.admins)
        except passkeys.WebAuthnError:
            accounts.record_failure(email, client)
            _log_access(self, path, None, "REFUSED-passkey", email, False)


            self._json(400, {"ok": False, "error":
                             "Passkey sign-in failed. If your passkey asks for a PIN, "
                             "fingerprint or face, complete it and try again -- or use "
                             "your password."})
            return
        try:
            WEBAUTHN.record_use(email, cid, new_count)
        except passkeys.WebAuthnError:
            pass
        acct = ACCOUNTS.get(email)
        verified = acct.verified if acct else False
        workspace, known, why = _sso_decision(cfg, email, verified)
        if why == "pending":
            self._handle_pending(cfg, email, path)
            return
        if workspace is None:
            _log_access(self, path, None, f"REFUSED-{why}", email, False)
            self._json(403, {"ok": False, "error": "This account no longer has access here."})
            return
        accounts.clear_failures(email, client)
        sid = _new_signin_session(cfg, email, verified, acct)
        _log_access(self, path, workspace, "passkey-signin-ok", email, known)
        self._json(200, {"ok": True, "redirect": "/"},
                   cookie=f"{SESSION_COOKIE}={sid}; Path=/; HttpOnly; Secure; "
                          f"SameSite=Lax; Max-Age={oidc.SESSION_TTL_S}")

    def _api_passkey(self, path: str, workspace: str) -> None:


        cfg = _refresh_auth()
        if cfg is None or not passkeys.available():
            self._json(501, {"ok": False, "error": "Passkeys are not enabled on this server."})
            return
        who = self._who()
        email = who.get("email")
        if not email or who.get("outcome") != "ok-sso":
            self._json(403, {"ok": False, "error": "Sign in with an account to manage passkeys."})
            return
        if path == "/api/passkey/list":
            self._json(200, {"ok": True, "passkeys": [
                {"id": c.id, "label": c.label, "created": c.created, "last_used": c.last_used}
                for c in WEBAUTHN.list_for(email)]})
            return
        require_uv = (email or "").strip().lower() in cfg.admins
        if path == "/api/passkey/register/options":
            handle, options = passkeys.registration_options(
                cfg.public_url, email, WEBAUTHN.list_for(email), require_uv=require_uv)
            self._json(200, {"ok": True, "handle": handle, "options": json.loads(options)})
            return
        if path == "/api/passkey/register/verify":
            body = self._read_json()
            try:
                handle_email, cred = passkeys.verify_registration(
                    cfg.public_url, body.get("handle", ""),
                    json.dumps(body.get("credential")), str(body.get("label", "passkey")),
                    require_uv=require_uv)
                if handle_email != email:
                    raise passkeys.WebAuthnError("This passkey request was not issued for your account.")
                WEBAUTHN.add(email, cred)
            except passkeys.WebAuthnError as exc:
                self._json(400, {"ok": False, "error": str(exc)})
                return
            _log_access(self, path, workspace, "passkey-registered", email, True)
            self._json(200, {"ok": True, "label": cred.label, "count": len(WEBAUTHN.list_for(email))})
            return
        if path == "/api/passkey/remove":
            body = self._read_json()
            removed = WEBAUTHN.remove(email, str(body.get("id", "")))
            _log_access(self, path, workspace, "passkey-removed" if removed else "passkey-remove-none", email, True)
            self._json(200, {"ok": True, "removed": removed})
            return
        self._json(404, {"ok": False, "error": "unknown passkey route"})

    def _auth_local(self, cfg: oidc.AuthConfig, path: str) -> None:


        form = self._read_form()
        email = (form.get("email") or "").strip()
        password = form.get("password") or ""
        making = path == "/auth/register"
        mode = "up" if making else "in"
        client, _via = _client(self)

        def refuse(message: str, code: int = 400, outcome: str = "REFUSED") -> None:
            _log_access(self, path, None, outcome, email or None, False)
            self._send(code, _signin_page(cfg, error=message,
                                          mode=mode, email=email).encode("utf-8"),
                       "text/html; charset=utf-8")


        locked = accounts.locked_out(email, client)
        if locked:
            refuse(locked, 429, "REFUSED-ratelimit")
            return


        if making:
            budget = accounts.registration_allowed(client)
            if budget:
                refuse(budget, 429, "REFUSED-ratelimit")
                return

        try:
            if making:
                if not cfg.open_signin and not _may_register(cfg, email):


                    where = (" or an address at "
                             + ", ".join(cfg.allow_domains)
                             if cfg.verify_email and cfg.allow_domains else "")
                    raise accounts.AccountError(
                        f"{email}: registration is limited to approved users{where}. "
                        "Contact the administrator to request access.")


                acct = ACCOUNTS.register(email, password, limit=cfg.max_accounts)
                accounts.record_registration(client)
                if cfg.verify_email:


                    self._send_code(cfg, acct.email, path, first=True)
                    return
            else:
                acct = ACCOUNTS.authenticate(email, password)
                if cfg.verify_email and not acct.verified:


                    self._send_code(cfg, acct.email, path, first=False)
                    return
        except accounts.AccountError as exc:


            accounts.record_failure(email, client)
            refuse(str(exc))
            return


        workspace, known, why = _sso_decision(cfg, acct.email, acct.verified)


        if why == "pending":
            self._handle_pending(cfg, acct.email, path)
            return
        if workspace is None:
            _log_access(self, path, None, f"REFUSED-{why}", acct.email, False)
            self._send(403, _denied_page(cfg, acct.email, why).encode("utf-8"),
                       "text/html; charset=utf-8")
            return

        accounts.clear_failures(email, client)
        sid = _new_signin_session(cfg, acct.email, acct.verified, acct)
        _log_access(self, path, workspace,
                    "register-ok" if making else "signin-ok", acct.email, known)
        self._redirect("/", f"{SESSION_COOKIE}={sid}; Path=/; HttpOnly; Secure; "
                            f"SameSite=Lax; Max-Age={oidc.SESSION_TTL_S}")

    def _send_code(self, cfg: oidc.AuthConfig, email: str, path: str,
                   *, first: bool, handle: str | None = None) -> None:


        if not cfg.verify_email:
            _log_access(self, path, None, "REFUSED-nomailer", email, False)
            self._send(503, _verify_page(
                email, "Email verification is unavailable. Contact the administrator.",
                sent=False).encode("utf-8"), "text/html; charset=utf-8")
            return

        client, _via = _client(self)
        locked = accounts.locked_out(email, client)
        if locked:
            _log_access(self, path, None, "REFUSED-ratelimit", email, False)
            self._send(429, _verify_page(email, locked, sent=False).encode("utf-8"),
                       "text/html; charset=utf-8")
            return

        wait = accounts.resend_wait(email, accounts.PURPOSE_VERIFY)
        if wait and not first:
            self._send(429, _verify_page(
                email, f"A code was sent recently. Wait {wait} seconds before "
                       "requesting another.", sent=False).encode("utf-8"),
                "text/html; charset=utf-8")
            return

        handle = handle or secrets.token_urlsafe(32)
        try:
            code = accounts.new_code(email, accounts.PURPOSE_VERIFY, handle=handle)
        except accounts.CodeBudgetError as exc:
            _log_access(self, path, None, "REFUSED-codebudget", email, False)
            self._send(429, _verify_page(email, str(exc), sent=False).encode("utf-8"),
                       "text/html; charset=utf-8")
            return

        cookie = (f"{VERIFY_COOKIE}={handle}; Path=/auth; HttpOnly; Secure; "
                  f"SameSite=Strict; Max-Age={accounts.CODE_TTL_S}")
        try:
            mailer.send_code(cfg.mail, email, code,
                             url=cfg.public_url.rstrip("/") + SIGN_IN_PATH)
        except mailer.MailError:
            _log_access(self, path, None, "REFUSED-mail", email, False)
            self._send(502, _verify_page(
                email, "Could not send the verification email. Contact the administrator, then request a new code.",
                sent=False).encode("utf-8"), "text/html; charset=utf-8", cookie=cookie)
            return
        _log_access(self, path, None, "code-sent", email, False)
        self._send(200, _verify_page(email).encode("utf-8"),
                   "text/html; charset=utf-8", cookie=cookie)

    def _auth_forgot(self, cfg: oidc.AuthConfig) -> None:


        form = self._read_form()
        email = (form.get("email") or "").strip().lower()
        client, _via = _client(self)

        if not accounts.EMAIL_RE.fullmatch(email):
            self._send(400, _forgot_page("Enter a valid email address.").encode("utf-8"),
                       "text/html; charset=utf-8")
            return
        if not cfg.verify_email:


            self._send(503, _forgot_page(
                "Email reset is unavailable. Contact the administrator "
                "to reset your password.").encode("utf-8"),
                "text/html; charset=utf-8")
            return

        locked = accounts.locked_out(email, client)
        if locked:
            _log_access(self, "/auth/forgot", None, "REFUSED-ratelimit",
                        email, False)
            self._send(429, _forgot_page(locked).encode("utf-8"),
                       "text/html; charset=utf-8")
            return

        try:
            acct = ACCOUNTS.get(email)
        except accounts.AccountError:
            acct = None
        if acct is not None and not accounts.resend_wait(email, accounts.PURPOSE_RESET):
            try:
                code = accounts.new_code(email, accounts.PURPOSE_RESET)
            except accounts.CodeBudgetError:
                _log_access(self, "/auth/forgot", None, "reset-noop", email, False)
            else:
                try:
                    mailer.send_reset_code(
                        cfg.mail, email, code,
                        url=cfg.public_url.rstrip("/") + SIGN_IN_PATH)
                    _log_access(self, "/auth/forgot", None, "reset-sent", email, False)
                except mailer.MailError:


                    _log_access(self, "/auth/forgot", None, "REFUSED-mail",
                                email, False)
        else:
            _log_access(self, "/auth/forgot", None, "reset-noop", email, False)
        self._send(200, _reset_page(email).encode("utf-8"),
                   "text/html; charset=utf-8")

    def _auth_reset(self, cfg: oidc.AuthConfig) -> None:

        form = self._read_form()
        email = (form.get("email") or "").strip().lower()
        password = form.get("password") or ""
        client, _via = _client(self)

        problems = accounts.password_problems(password)
        if problems:


            self._send(400, _reset_page(email, problems[0]).encode("utf-8"),
                       "text/html; charset=utf-8")
            return

        locked = accounts.locked_out(email, client)
        if locked:
            _log_access(self, "/auth/reset", None, "REFUSED-ratelimit",
                        email, False)
            self._send(429, _reset_page(email, locked).encode("utf-8"),
                       "text/html; charset=utf-8")
            return
        try:
            def check_new_password():
                if accounts.verify_password(ACCOUNTS.get(email), password):
                    raise accounts.AccountError(
                        "Choose a password different from your current password.")

            accounts.check_code(email, form.get("code") or "",
                                accounts.PURPOSE_RESET,
                                before_consume=check_new_password)


            acct = ACCOUNTS.reset_password(email, password, verified=True)
        except accounts.AccountError as exc:
            accounts.record_failure(email, client)
            _log_access(self, "/auth/reset", None, "REFUSED-code", email, False)
            self._send(400, _reset_page(email, str(exc)).encode("utf-8"),
                       "text/html; charset=utf-8")
            return


        ended = oidc.drop_sessions_for(email)
        workspace, known, why = _sso_decision(cfg, acct.email, acct.verified)


        if why == "pending":
            self._handle_pending(cfg, acct.email, "/auth/reset")
            return
        if workspace is None:
            _log_access(self, "/auth/reset", None, f"REFUSED-{why}",
                        acct.email, False)
            self._send(403, _denied_page(cfg, acct.email, why).encode("utf-8"),
                       "text/html; charset=utf-8")
            return
        accounts.clear_failures(email, client)
        sid = _new_signin_session(cfg, acct.email, acct.verified, acct)
        _log_access(self, "/auth/reset", workspace,
                    f"reset-ok-{ended}-ended", acct.email, known)
        self._redirect("/", f"{SESSION_COOKIE}={sid}; Path=/; HttpOnly; Secure; "
                            f"SameSite=Lax; Max-Age={oidc.SESSION_TTL_S}")

    def _notify_pending(self, cfg: oidc.AuthConfig, email: str,
                        path: str) -> None:


        if not (cfg.mail and cfg.approval_notify):
            return
        with _NOTIFIED_LOCK:
            if email in _NOTIFIED_PENDING:
                return
            _NOTIFIED_PENDING.add(email)
        try:
            url = (cfg.public_url.rstrip("/") + "/admin?"
                   + urlencode({"pending": email}))
            mailer.send(cfg.mail, cfg.approval_notify,
                        "Fred: access requested",
                        f"{email} is waiting for approval to use the "
                        f"workbench.\n\n"
                        f"Review and approve in Fred:\n{url}\n\n"
                        f"Or on the server: waam-approve {shlex.quote(email)}\n\n"
                        f"Until approved they cannot emit a robot job or save.")
        except mailer.MailError:


            with _NOTIFIED_LOCK:
                _NOTIFIED_PENDING.discard(email)
            _log_access(self, path, None, "REFUSED-mail", email, False)

    def _handle_pending(self, cfg: oidc.AuthConfig, email: str, path: str) -> None:


        self._notify_pending(cfg, email, path)
        _log_access(self, path, None, "pending", email, False)
        self._send(200, _denied_page(cfg, email, "pending").encode("utf-8"),
                   "text/html; charset=utf-8")

    def _auth_verify(self, cfg: oidc.AuthConfig, path: str) -> None:


        form = self._read_form()
        email = (form.get("email") or "").strip().lower()
        client, _via = _client(self)
        handle = _cookie_value(self, VERIFY_COOKIE)

        locked = accounts.locked_out(email, client)
        if locked:
            _log_access(self, path, None, "REFUSED-ratelimit", email, False)
            self._send(429, _verify_page(email, locked, sent=False)
                       .encode("utf-8"), "text/html; charset=utf-8")
            return

        def neutral() -> None:
            accounts.record_client_failure(client)
            _log_access(self, path, None, "REFUSED-verify", email or None, False)
            self._redirect(SIGN_IN_PATH)

        acct = None
        if accounts.EMAIL_RE.fullmatch(email):
            try:
                acct = ACCOUNTS.get(email)
            except accounts.AccountError:
                acct = None

        if (acct is None
                or acct.verified
                or not accounts.code_handle_ok(email, handle, accounts.PURPOSE_VERIFY)):
            neutral()
            return

        if path == "/auth/resend":
            self._send_code(cfg, email, path, first=False, handle=handle)
            return

        try:
            accounts.check_code(email, form.get("code") or "",
                                accounts.PURPOSE_VERIFY, handle=handle)
        except accounts.AccountError as exc:
            accounts.record_failure(email, client)
            _log_access(self, path, None, "REFUSED-code", email, False)
            self._send(400, _verify_page(email, str(exc), sent=False)
                       .encode("utf-8"), "text/html; charset=utf-8")
            return

        acct = ACCOUNTS.mark_verified(email)


        workspace, known, why = _sso_decision(cfg, acct.email, True)
        if why == "pending":


            self._handle_pending(cfg, acct.email, path)
            return
        if workspace is None:
            _log_access(self, path, None, f"REFUSED-{why}", acct.email, False)
            self._send(403, _denied_page(cfg, acct.email, why).encode("utf-8"),
                       "text/html; charset=utf-8")
            return
        accounts.clear_failures(email, client)
        sid = _new_signin_session(cfg, acct.email, True, acct)
        _log_access(self, path, workspace, "verify-ok", acct.email, known)
        self._redirect("/", f"{SESSION_COOKIE}={sid}; Path=/; HttpOnly; Secure; "
                            f"SameSite=Lax; Max-Age={oidc.SESSION_TTL_S}")

    def _auth_callback(self, cfg: oidc.AuthConfig, query: dict) -> None:
        err = query.get("error", [""])[0]
        if err:


            desc = query.get("error_description", [""])[0]
            _log_access(self, "/auth/callback", None, "REFUSED-provider")
            self._send(400, _message_page(
                f"{cfg.label} did not complete the sign-in",
                _html.escape(desc or err), retry=True).encode("utf-8"),
                "text/html; charset=utf-8")
            return


        pending = oidc.take_pending(query.get("state", [""])[0])
        if pending is None or not query.get("code", [""])[0]:
            _log_access(self, "/auth/callback", None, "REFUSED-state")
            self._send(400, _message_page(
                "That sign-in link has expired",
                "Sign-ins have to be finished within 10 minutes, and each one "
                "works only once. Start again.", retry=True).encode("utf-8"),
                "text/html; charset=utf-8")
            return


        if not oidc.binding_ok(pending, _cookie_value(self, LOGIN_COOKIE)):
            _log_access(self, "/auth/callback", None, "REFUSED-binding")
            self._send(400, _message_page(
                "Sign-in session mismatch",
                "Start a new sign-in from the workbench in this browser.",
                retry=True).encode("utf-8"), "text/html; charset=utf-8")
            return

        try:
            id_token = oidc.exchange_code(cfg, query["code"][0], pending["verifier"])
            claims = oidc.id_token_claims(id_token)
            oidc.validate_claims(cfg, claims, pending["nonce"])
        except oidc.AuthError as exc:
            _log_access(self, "/auth/callback", None, "REFUSED-claims")
            self._send(400, _message_page(
                "That sign-in could not be verified",
                _html.escape(str(exc)), retry=True).encode("utf-8"),
                "text/html; charset=utf-8")
            return
        del id_token

        email, verified = oidc.email_of(cfg, claims)
        workspace, known, why = _sso_decision(cfg, email, verified)
        if why == "pending":


            self._handle_pending(cfg, email, "/auth/callback")
            return
        if workspace is None:
            _log_access(self, "/auth/callback", None, f"REFUSED-{why}",
                        email or None, False)
            self._send(403, _denied_page(cfg, email, why).encode("utf-8"),
                       "text/html; charset=utf-8")
            return

        sid = _new_signin_session(cfg, email, verified)
        _log_access(self, "/auth/callback", workspace, "signin-ok", email, known)


        self._redirect("/", f"{SESSION_COOKIE}={sid}; Path=/; HttpOnly; Secure; "
                            f"SameSite=Lax; Max-Age={oidc.SESSION_TTL_S}")

    def _own_origins(self) -> set[str]:


        allowed = set()
        cfg = _refresh_auth()
        if cfg is not None and cfg.public_url:
            parsed = urlparse(cfg.public_url)
            scheme = (parsed.scheme or "").lower()
            if scheme and parsed.hostname:


                port = parsed.port
                suffix = "" if port in (None, {"http": 80, "https": 443}.get(scheme)) else f":{port}"
                allowed.add(f"{scheme}://{parsed.hostname.lower()}{suffix}")
        names = [self.headers.get("Host")]
        if _is_loopback(self.client_address[0] if self.client_address else "?"):
            names.append((self.headers.get("X-Forwarded-Host") or "").split(",")[-1])
        for name in names:
            host = (name or "").strip().lower()
            if host:
                allowed.update({f"https://{host}", f"http://{host}"})
        return allowed

    def _cross_site_post(self) -> bool:


        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip().rstrip("/").lower()
        refused = site == "cross-site" or (bool(origin) and origin not in self._own_origins())
        if refused:
            _log_access(self, urlparse(self.path).path, None, "REFUSED-cross-site")
            self._send(403, b"cross-site request refused", "text/plain")
        return refused

    def do_POST(self):
        url = urlparse(self.path)

        query = parse_qs(url.query, keep_blank_values=True)
        if self._cross_site_post():
            return
        if url.path.startswith(EXCEL_SYNC_PREFIX):

            self._excel_sync(url.path, "POST", query)
            return
        if url.path.startswith(CELL_AGENT_PREFIX):
            self._cell_agent(urlsplit(self.path, allow_fragments=False).path)
            return
        if url.path.startswith("/auth/"):


            self._auth_route(url.path, query)
            return
        auth = _auth(self, query)
        if auth is None:
            _log_auth(self, url.path, None)
            self._deny(url.path)
            return
        workspace, _tok = auth
        _log_auth(self, url.path, workspace)
        if self._guest_gate(url.path):
            return
        if self._admin_gate(url.path, workspace):
            return
        if self._wrong_workspace(query.get("ws", [""])[0], workspace):
            return
        if ("build_id" in query and url.path not in build_routes.POST_PATHS
                and url.path not in build_routes.RUN_WRITE_PATHS
                and url.path not in build_routes.RUN_HISTORY_PATHS):
            self._json(409, {"ok": False, "error": build_routes.RUN_NOT_LINKED
                             if url.path.startswith("/api/run") else
                             "This route does not yet accept a saved build context."})
            return


        try:
            if self._stage2_lock_gate(url.path, "POST", workspace, query) is not False:
                self._post_routes(url, query, workspace)
        finally:


            self._stage2_lock_after()

    def _post_routes(self, url, query: dict, workspace: str) -> None:

        if url.path in ("/api/cycle-import", "/api/run/cycle-applied", "/api/run/add",
                        "/api/run/temperature", "/api/run/layer-row", "/api/run/note", "/api/run/finish"):
            if not self._valid_run_job(query):
                return
        if url.path in human_log_routes.POST_PATHS:
            human_log_routes.dispatch(self, SAVES_DIR, workspace, url.path, "POST", query,
                                      admin=_is_admin(self, _refresh_auth()))
        elif url.path in build_routes.POST_PATHS:
            build_routes.dispatch(self, SAVES_DIR, workspace, url.path, "POST", query, runtime=sys.modules[__name__])
        elif url.path == "/api/slice":
            lock = self._slice_slot_locked(workspace)
            if lock is None:
                return
            try:
                if "gen" not in query or not self._stale_gen(workspace, query):
                    self._api_slice(workspace, query)
            finally:
                _SLICE_SEM.release()
                lock.release()
        elif url.path in ("/api/library/upload", "/api/library/units", "/api/admin/library/import"):
            self._api_library_post(workspace, url.path, query)
        elif url.path == "/api/place":
            lock = self._slice_slot_locked(workspace)
            if lock is None:
                return
            params = {k: v[0] for k, v in query.items() if k not in ("k", "ws", "gen")}
            email = self._who().get("email")
            try:
                if "gen" in query and self._stale_gen(workspace, query):
                    return
                result = run_placement(params, workspace, email)
            except (ValueError, TypeError) as exc:
                result = {"ok": False, "error": str(exc)}
            finally:
                _SLICE_SEM.release()
                lock.release()
            self._json(200, result)
        elif url.path == "/api/substrate/plate":

            params = {k: v[0] for k, v in query.items() if k in ("substrate_registration", "sub", "cell_profile", "cell")}
            try:
                self._json(200, plate_preview(params))
            except (ValueError, TypeError) as exc:
                self._json(400, {"ok": False, "error": str(exc)})
        elif url.path == "/api/preferences":
            self._api_preferences(query)
        elif url.path == "/api/save":
            with _ws_lock(workspace):
                if not self._registration_pending(workspace):
                    self._api_save(workspace, query)
        elif url.path == "/api/load":


            lock = self._slice_slot_locked(workspace)
            if lock is None:
                return
            try:
                self._api_load(workspace, query)
            finally:
                _SLICE_SEM.release()
                lock.release()
        elif url.path == "/api/admin/approve":
            self._api_admin(workspace, "approve")
        elif url.path == "/api/admin/revoke":
            self._api_admin(workspace, "revoke")
        elif url.path == "/api/admin/thermal/monitor":
            self._api_reference_monitor(workspace,mutate=True)
        elif url.path == "/api/admin/thermal/calibrate":
            self._api_admin_thermal(workspace, "calibrate")
        elif url.path == "/api/admin/thermal/procedure":
            self._api_thermal_procedure(workspace, mutate=True)
        elif url.path == "/api/admin/thermal/range-calibration":
            self._api_range_calibration(workspace, mutate=True)
        elif url.path == "/api/admin/thermal/units":
            self._api_admin_thermal(workspace, "units")
        elif url.path == "/api/admin/thermal/reference":
            self._api_admin_thermal(workspace, "reference")
        elif url.path == "/api/admin/thermal/cancel":
            self._api_admin_thermal(workspace, "cancel")
        elif url.path in ("/api/passkey/register/options",
                          "/api/passkey/register/verify", "/api/passkey/remove"):
            self._api_passkey(url.path, workspace)
        elif url.path == "/api/var-dat":
            if "build_id" in query:
                self._api_var_dat(query, workspace, build_id=query["build_id"][0])
            else:
                with _ws_lock(workspace):
                    self._api_var_dat(query, workspace)
        elif url.path == "/api/cell/send":
            self._api_cell_send(workspace)
        elif url.path == "/api/cell/fetch":
            self._api_cell_fetch_post(workspace)
        elif url.path in ("/api/stage2/arm", "/api/stage2/attest", "/api/stage2/retire", "/api/stage2/temperature"):
            self._api_stage2(workspace, url.path, query)
        elif url.path == "/api/stage2/lock":
            self._api_stage2_lock(workspace, "POST", query)
        elif url.path == "/api/cell/cancel":
            self._api_cell_cancel(workspace)
        elif url.path == "/api/cell/thermal/control":
            self._api_cell_thermal_control(workspace)
        elif url.path in ("/api/cycle-import", "/api/run/cycle-applied"):
            if "build_id" in query:

                build_id = query["build_id"][0]
                try:
                    _state_key(workspace, build_id)
                except ValueError:
                    self._json(400, {"ok": False, "error": "Invalid build."})
                    return


                self._api_cycle_import(workspace, query, applied=url.path.endswith("cycle-applied"),
                                       build_id=build_id)
            else:
                with _ws_lock(workspace):
                    if not self._registration_pending(workspace):
                        self._api_cycle_import(workspace, query, applied=url.path.endswith("cycle-applied"))
        elif url.path == "/api/run-logs/excel-access":
            self._api_excel_access(workspace, write=True)
        elif url.path in ("/api/run-logs/start", "/api/run-logs/update", "/api/run-logs/add",
                          "/api/run-logs/pin", "/api/run-logs/unpin", "/api/run-logs/delete-empty",
                          "/api/run-logs/trash", "/api/run-logs/restore-trash",
                          "/api/run-logs/width-record", "/api/run-logs/width-void",
                          "/api/run-logs/restore"):
            run_log_routes.dispatch(
                self, SAVES_DIR, workspace, url.path.rsplit("/", 1)[1], query,
                admin=_is_admin(self, _refresh_auth()),
                commit=_git_commit() if url.path.endswith("/start") else None, owners=_workspace_owners)
        elif url.path in ("/api/run-logs/drafts/dismiss", "/api/run-logs/drafts/restore",
                          "/api/run-logs/drafts/file", "/api/run-logs/drafts/start"):
            run_log_routes.dispatch(self, SAVES_DIR, workspace, "draft-" + url.path.rsplit("/", 1)[1], query,
                                    admin=_is_admin(self, _refresh_auth()), owners=_workspace_owners)
        elif url.path in ("/api/run-logs/packets", "/api/run-logs/packets/void"):
            run_log_routes.dispatch(
                self, SAVES_DIR, workspace, "packet-issue" if url.path.endswith("/packets") else "packet-void",
                query, admin=_is_admin(self, _refresh_auth()), packet_key=RUN_PACKET_KEY)
        elif url.path == "/api/run-logs/workbooks/retire":
            run_log_routes.dispatch(self, SAVES_DIR, workspace, "workbook-retire", query,
                                    admin=_is_admin(self, _refresh_auth()))
        elif url.path in ("/api/run-logs/scans", "/api/run-logs/scans/confirm", "/api/run-logs/scans/discard"):
            action = {"/api/run-logs/scans": "scan-upload", "/api/run-logs/scans/confirm": "scan-confirm",
                      "/api/run-logs/scans/discard": "scan-discard"}[url.path]
            run_log_routes.dispatch(self, SAVES_DIR, workspace, action, query,
                                    admin=_is_admin(self, _refresh_auth()), packet_key=RUN_PACKET_KEY)
        elif url.path in ("/api/run/add", "/api/run/temperature", "/api/run/layer-row", "/api/run/note", "/api/run/finish"):
            with _ws_lock(workspace):
                self._api_run(workspace, url.path.rsplit("/", 1)[1], query)
        elif url.path in ("/api/reindex/profile", "/api/reindex/touch-job", "/api/reindex/emit"):
            with _ws_lock(workspace):
                self._api_reindex(workspace, url.path.rsplit("/", 1)[1], query)
        elif url.path in ("/api/reindex/setup", "/api/reindex/source",
                          "/api/reindex/touches", "/api/reindex/preview"):
            self._api_reindex(workspace, url.path.rsplit("/", 1)[1], query)
        elif url.path in controller_file_routes.POST_PATHS:
            self._controller_files(url.path, "POST", query, workspace)
        else:
            self._send(404, b"not found", "text/plain")

    def _api_excel_access(self, workspace: str, *, write=False):
        who = self._who()
        email = who.get("email")
        if not email or who.get("outcome") != "ok-sso" or who.get("guest") or workspace.startswith("guest-"):
            self._json(403, {"ok": False, "error": "Sign in with your account to manage Excel access."})
            return
        try:
            scope = _excel_scope(email)
            if scope is None:
                self._json(403, {"ok": False, "error": "Excel access requires an approved account and an HTTPS server address."})
                return
            kind, result = "feeds", None
            if write:
                obj = json.loads(self._read_run_body(4096))
                if (not isinstance(obj, dict) or not {"action"} <= set(obj) <= {"action", "kind"}
                        or obj["action"] not in ("create", "revoke") or obj.get("kind", "feeds") not in ("feeds", "sync")):
                    raise ValueError("Choose create or revoke, for the Excel feeds or the workbook sync password.")
                kind = obj.get("kind", "feeds")
                store = EXCEL_SYNC_CREDENTIALS if kind == "sync" else EXCEL_CREDENTIALS
                if obj["action"] == "create":
                    cfg = _refresh_auth()
                    if not cfg.local:
                        session = oidc.session_for(_cookie_value(self, SESSION_COOKIE))
                        if session is None or not session.get("verified"):
                            self._json(403, {"ok": False, "error": "Verify your sign-in email before creating Excel access."})
                            return
                    result = run_log_excel_auth.create(store, email, scope=scope)
                else:
                    result = run_log_excel_auth.revoke(store, email)


            statuses = {}
            for name, path in (("feeds", EXCEL_CREDENTIALS), ("sync", EXCEL_SYNC_CREDENTIALS)):
                try:
                    statuses[name] = result if name == kind and result is not None else \
                        run_log_excel_auth.status(path, email, scope=scope)
                except run_log_excel_auth.CredentialError:
                    statuses[name] = None
            if result is None and not any(statuses.values()):
                raise run_log_excel_auth.CredentialError("Excel credential storage is unavailable.")
            feeds = {name: "/api/run-logs/excel/" + name + ".csv"
                     for name in ("runs", "layers", "cooling", "temperatures")}
            body = {"ok": True, **(statuses["feeds"] or {"enabled": None, "created_at": None}),
                    "sync": statuses["sync"], "username": email, "feeds": feeds, "sync_api": EXCEL_SYNC_PREFIX}
            for name, label in (("feeds", "Excel feed"), ("sync", "Workbook sync")):
                if statuses[name] is None:
                    body[f"{name}_error"] = f"{label} password status could not be read. Refresh before changing it."
            self._json(200, body)
        except (ValueError, TypeError) as error:
            self._json(400, {"ok": False, "error": str(error)})
        except (OSError, accounts.AccountError, oidc.SessionStoreError):
            self._json(503, {"ok": False, "error": "Excel access could not be updated or read. Refresh its status before retrying."})

    def _excel_sync(self, path: str, method: str, query: dict):


        action = path[len(EXCEL_SYNC_PREFIX):]
        if action not in run_log_routes.SYNC_METHODS:
            self._json(404, {"ok": False, "error": "Unknown workbook sync request."})
            return
        try:

            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._json(403, {"ok": False, "error": "Use the configured HTTPS server address."})
                return
            email = run_log_excel_auth.authenticate(
                EXCEL_SYNC_CREDENTIALS, self.headers.get("Authorization"), scope_for_email=_excel_scope)
        except (OSError, ValueError, accounts.AccountError, oidc.SessionStoreError):
            self._json(503, {"ok": False, "error": "Workbook sync is temporarily unavailable."})
            return
        if email is None:
            _log_access(self, path, None, "REFUSED-excel-sync")
            self._json(401, {"ok": False, "error": "An active workbook sync password is required."})
            return
        status = run_log_routes.excel_sync(self, SAVES_DIR, email, action, method, query, packet_key=RUN_PACKET_KEY)
        _log_access(self, path, None, f"excel-sync-{run_log_routes.SYNC_ACTIONS[action]}-{status}", email)

    def _cell_body(self, limit: int, *, check_headers=None) -> bytes | None:
        lengths = self.headers.get_all("Content-Length", [])
        status, error = 400, "invalid request"
        if self.headers.get_all("Transfer-Encoding") is None and len(lengths) == 1 \
                and re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            length = int(lengths[0])
            if length > limit:
                status, error = 413, "request body too large"
            else:
                if check_headers is not None and not check_headers():
                    self.close_connection = True
                    self._drain_pending = True
                    return None
                try:
                    body = self.rfile.read(length)
                except OSError:
                    body = None
                if body is not None and len(body) == length:
                    return body
        self.close_connection = True
        self._json(status, {"ok": False, "error": error})
        self._drain_pending = status != 413
        return None

    DRAIN_SECONDS = 0.75
    DRAIN_BYTES = 16 * 1024

    def finish(self):

        try:
            if getattr(self, "_drain_pending", False):
                self._drain_refused_body()
        finally:
            super().finish()

    def _drain_refused_body(self) -> None:


        sock = getattr(self, "connection", None)
        if sock is None:
            return
        deadline = time.monotonic() + self.DRAIN_SECONDS
        remaining = self.DRAIN_BYTES
        try:
            sock.shutdown(socket.SHUT_WR)
            while remaining > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                sock.settimeout(max(left, 0.01))
                chunk = sock.recv(min(remaining, 4096))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def _cell_json(self, limit: int) -> dict | None:
        body = self._cell_body(limit)
        if body is None:
            return None
        try:
            return cell_link.parse_json(body)
        except ValueError:
            self._json(400, {"ok": False, "error": "invalid request"})
            return None

    def _cell_agent(self, path: str) -> None:
        action = path[len(CELL_AGENT_PREFIX):]
        arc_actions = ("arc-file", "arc-run-complete", "arc-events", "arc-live", "controller-versions")
        thermal_actions = ("thermal-run", "thermal-live", "thermocouple-live")
        cnd_actions = ("cnd-claim", "cnd-result")
        actions = ("heartbeat", "claim", "result", "fetch-claim", "fetched", "stage2-claim", "stage2-result",
                   "stage2-evidence", *arc_actions, *thermal_actions, *cnd_actions)
        log_action = action if action in actions else "unknown"

        def refuse(status: int, error: str, **detail) -> None:
            _log_access(self, path, None, f"cell-agent-{log_action}-{status}")
            self._json(status, {"ok": False, "error": error, **detail})

        if action not in actions:
            refuse(404, "unknown cell agent request")
            return
        try:
            loopback = ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            refuse(403, "Use the configured HTTPS server address.")
            return
        try:
            key = cell_link.load_key(CELL_KEY)
        except cell_link.NotConfigured:
            refuse(503, "cell link not configured")
            return
        except cell_link.KeyUnavailable:
            refuse(503, "cell link unavailable")
            return

        def refuse_auth() -> None:
            _log_access(self, path, None, "REFUSED-cell-agent")
            self._json(401, {"ok": False, "error": "unauthorized"})

        def check_headers() -> bool:
            if cell_link._auth_headers(self.headers) is not None:
                return True
            self.close_connection = True
            refuse_auth()
            return False

        if action in arc_actions:
            self._cell_agent_arc(path, action, key, check_headers, refuse, refuse_auth)
            return
        if action in thermal_actions:
            self._cell_agent_thermal(path, action, key, check_headers, refuse, refuse_auth)
            return
        if action in cnd_actions:
            self._cell_agent_cnd(path, action, key, check_headers, refuse, refuse_auth)
            return
        limit = (cell_link.MAX_FETCHED_BODY if action == "fetched" else
                 stage2_evidence.MAX_BODY if action == "stage2-evidence" else cell_link.MAX_BODY)
        body = self._cell_body(limit, check_headers=check_headers)
        if body is None:
            return
        if not self._cell_verify(key, path, body):
            return
        try:
            obj = cell_link.parse_json(body)
        except ValueError:
            refuse(400, "invalid request")
            return
        try:
            if action == "heartbeat":
                cell_link.record_heartbeat(SAVES_DIR, obj)
                self._json(200, {"ok": True, "server_time": int(cell_link._clock())})
                event_hub.publish("cell-status")
                return
            if action == "claim":
                if body != b"{}" or obj != {}:
                    refuse(400, "invalid request")
                    return
                job = cell_link.claim(SAVES_DIR)
                if job is not None:
                    _log_access(self, path, None, f"cell-agent-claim-{job['id']}")
                self._json(200, {"ok": True, "job": job})
                if job is not None:
                    event_hub.publish("cell-status")
                return
            if action == "fetch-claim":
                if body != b"{}" or obj != {}:
                    refuse(400, "invalid request")
                    return
                fetch = cell_link.claim_fetch(SAVES_DIR)
                if fetch is not None:
                    _log_access(self, path, None, f"cell-agent-fetch-claim-{fetch['id']}")
                self._json(200, {"ok": True, "fetch": fetch})
                if fetch is not None:
                    event_hub.publish("cell-status")
                return
            if action == "stage2-claim":
                if body != b"{}" or obj != {}:
                    refuse(400, "invalid request")
                    return
                item = stage2_chain.claim_arm(SAVES_DIR)
                if item is not None:
                    _log_access(self, path, None, f"cell-agent-stage2-claim-{item['id']}")
                self._json(200, {"ok": True, "stage2": item})
                if item is not None:
                    event_hub.publish("cell-status")
                return
            if action == "stage2-evidence":

                answer = stage2_evidence.receive_and_file(SAVES_DIR, obj)
                _log_access(self, path, None, "cell-agent-stage2-evidence-" + "-".join(
                    str(answer["accepted"][gate]) for gate in stage2_evidence.GATES))
                self._json(200, answer)
                return
            if action == "stage2-result":
                record = stage2_chain.record_arm(SAVES_DIR, obj)
                _log_access(self, path, None, f"cell-agent-stage2-{record['state']}-{record['id']}")
                self._json(200, {"ok": True})
                event_hub.publish("cell-status")
                return
            if action == "fetched":
                record = cell_link.record_fetched(SAVES_DIR, obj)
                _log_access(self, path, None, f"cell-agent-fetched-{record['state']}-{record['id']}")
                self._json(200, {"ok": True})
                event_hub.publish("cell-status")
                return
            record = cell_link.record_result(SAVES_DIR, obj)
        except cell_link.Conflict:
            refuse(409, "fetch is not claimed" if action == "fetched" else
                   "Stage 2 request is not claimed" if action == "stage2-result" else "job is not claimed")
            return
        except ValueError:
            refuse(400, "invalid request")
            return
        except OSError:
            refuse(503, "cell link storage unavailable")
            return
        outcome = record["result"]["outcome"]
        _log_access(self, path, None, f"cell-agent-result-{outcome}-{record['id']}")
        self._json(200, {"ok": True})
        event_hub.publish("cell-status")

    def _cell_verify(self, key, path: str, body: bytes) -> bool:
        nonces = cell_link.NonceCache(path=SAVES_DIR / cell_link.DIRNAME / "nonces.json")
        try:
            if cell_link.verify(key, self.command, path, self.headers, body, nonces=nonces):
                return True
        except cell_link.NonceCapacityUnavailable:
            _log_access(self, path, None, "cell-agent-auth-capacity")
            self._json(503, {"ok": False, "error": "cell authentication capacity unavailable; retry later"})
            return False
        _log_access(self, path, None, "REFUSED-cell-agent")
        self._json(401, {"ok": False, "error": "unauthorized"})
        return False

    def _cell_agent_cnd(self, path: str, action: str, key, check_headers, refuse, refuse_auth) -> None:


        slots = _ARC_BODY_SLOTS if action == "cnd-result" else None
        if slots is not None and not slots.acquire(blocking=False):
            self.close_connection = True
            refuse(503, "busy, retry later")
            return
        try:
            limit = cell_cnd.MAX_RESULT_BODY if action == "cnd-result" else cell_link.MAX_BODY
            body = self._cell_body(limit, check_headers=check_headers)
            if body is None:
                return
            if not self._cell_verify(key, path, body):
                return
            try:
                obj = cell_link.parse_json(body)
            except ValueError:
                refuse(400, "invalid request")
                return
            raw = body if action == "cnd-claim" else None
            del body
            try:
                if action == "cnd-claim":
                    if raw != b"{}" or obj != {}:
                        refuse(400, "invalid request")
                        return
                    item = cell_cnd.claim(SAVES_DIR)
                    if item is not None:
                        _log_access(self, path, None, f"cell-agent-cnd-claim-{item['op']}-{item['id']}")
                    self._json(200, {"ok": True, "cnd": item})
                    return
                record = cell_cnd.record_result(SAVES_DIR, obj)
            except cell_link.Conflict:
                refuse(409, "controller-file request is not claimed")
                return
            except ValueError:
                refuse(400, "invalid request")
                return
            except OSError:
                refuse(503, "cell link storage unavailable")
                return
            _log_access(self, path, None, f"cell-agent-cnd-{record['op']}-{record['state']}-{record['id']}")
            self._json(200, {"ok": True})
        finally:
            if slots is not None:
                slots.release()

    def _cell_agent_arc(self, path: str, action: str, key, check_headers, refuse, refuse_auth) -> None:


        slots = _ARC_BODY_SLOTS
        if not slots.acquire(blocking=False):
            self.close_connection = True
            refuse(503, "busy, retry later")
            return
        try:
            limit = cell_arc_log.LIVE_MAX_BODY if action == "arc-live" else cell_arc_log.MAX_BODY
            body = self._cell_body(limit, check_headers=check_headers)
            if body is None:
                return
            if not self._cell_verify(key, path, body):
                return
            try:
                obj = cell_arc_log.parse_json(body)
            except ValueError:
                refuse(400, "invalid request")
                return
            del body
            self._cell_agent_arc_action(path, action, obj, refuse)
        finally:
            slots.release()

    def _cell_agent_arc_action(self, path: str, action: str, obj, refuse) -> None:
        try:
            if action == "arc-file":
                result = cell_arc_log.store_file(SAVES_DIR, obj)
                outcome = "stored" if result["stored"] else "kept"
                _log_access(self, path, None, f"cell-agent-arc-file-{outcome}")
                self._json(200, {"ok": True, "stored": result["stored"]})
                return
            if action == "arc-run-complete":
                run_id = cell_arc_log.complete_run(SAVES_DIR, obj)
                _log_access(self, path, None, f"cell-agent-arc-run-{run_id}")
                self._json(200, {"ok": True, "run_id": run_id})
                event_hub.publish("cell-live", data={"ended": True})
                return
            if action == "arc-live":

                stored = cell_arc_log.store_live(SAVES_DIR, obj)
                self._json(200, {"ok": True, **stored})


                event_hub.publish("cell-live", data={"run": obj.get("run_key") if isinstance(obj, dict) else None,
                                                     "final": stored["final"],
                                                     "ended": isinstance(obj, dict) and obj.get("ended") is True})
                return
            if action == "controller-versions":
                result = cell_arc_log.store_versions(SAVES_DIR, obj)
                if result["stored"]:
                    _log_access(self, path, None, f"cell-agent-versions-{result['stored']}")
                self._json(200, {"ok": True, **result})
                return
            result = cell_arc_log.store_events(SAVES_DIR, obj)
            _log_access(self, path, None, f"cell-agent-arc-events-{result['offset']}")
            self._json(200, {"ok": True, "offset": result["offset"]})
        except cell_arc_log.TooLarge:
            refuse(413, "request body too large")
        except cell_arc_log.InvalidRequest as exc:
            refuse(400, str(exc))
        except cell_arc_log.ParseError as exc:
            refuse(422, str(exc))
        except cell_arc_log.Conflict as exc:
            refuse(409, str(exc), **exc.detail)
        except cell_arc_log.ArchiveUnavailable:
            refuse(503, "cell arc archive unavailable")
        except cell_arc_log.StoreUnavailable:
            refuse(503, "cell arc store unavailable")
        except ValueError:
            refuse(400, "invalid request")
        except OSError:
            _log_trace(f"cell agent {action} storage")
            refuse(503, "cell link storage unavailable")

    def _cell_agent_thermal(self, path: str, action: str, key, check_headers, refuse, refuse_auth) -> None:
        slots = _THERMAL_BODY_SLOTS
        if not slots.acquire(blocking=False):
            self.close_connection = True
            refuse(503, "busy, retry later")
            return
        try:
            limit = (4096 if action == "thermocouple-live" else
                     cell_thermal.LIVE_MAX_BODY if action == "thermal-live" else cell_thermal.RUN_MAX_BODY)
            body = self._cell_body(limit, check_headers=check_headers)
            if body is None:
                return
            if not self._cell_verify(key, path, body):
                return
            try:
                obj = cell_arc_log.parse_json(
                    body, max_tokens=2_000_000 if action == "thermal-run" else 100_000,
                )
            except ValueError:
                refuse(400, "invalid request")
                return
            del body
            try:
                if action == "thermocouple-live":
                    from . import thermocouple_reference
                    if isinstance(obj,dict) and "observation" in obj:
                        from . import reference_monitor
                        reference_monitor.validate_envelope(obj)
                        observation = obj["observation"]
                        if observation is not None:
                            stored = thermocouple_reference.store_live({**observation,"time":obj["time"]})
                            reference = thermocouple_reference.view()
                            if stored.get("accepted") is not True:
                                reference = {**reference,"recordable":False}
                        else:
                            thermocouple_reference.mark_unavailable()
                            reference = None
                        capture = reference_monitor.observe(SAVES_DIR,obj["time"],obj["camera"],obj["devices"],reference)
                        self._json(200,{"ok":True,"capture":capture})
                        return
                    self._json(200, thermocouple_reference.store_live(obj))
                    return
                if action == "thermal-live":
                    self._json(200, cell_thermal.store_live(obj, saves=SAVES_DIR))
                    return
                result = cell_thermal.store_run_chunk(SAVES_DIR, obj)
                _log_access(self, path, None, f"cell-agent-thermal-run-{result['run_id']}")
                self._json(200, result)
            except cell_thermal.TooFrequent:
                self._json(429, {"ok": False, "error": "too frequent"})
            except cell_thermal.TooLarge:
                refuse(413, "request body too large")
            except cell_thermal.InvalidRequest as exc:
                refuse(400, str(exc))
            except cell_thermal.Conflict as exc:
                refuse(409, str(exc), **exc.detail)
            except cell_thermal.StoreUnavailable:
                refuse(503, "cell thermal store unavailable")
            except ValueError:
                refuse(400, "invalid request")
            except OSError:
                refuse(503, "cell thermal store unavailable")
        finally:
            slots.release()

    def _cell_account(self, path: str, workspace: str) -> str | None:
        who = self._who()
        email = who.get("email")
        if not isinstance(email, str) or not email or who.get("guest") or workspace.startswith("guest-"):
            _log_access(self, path, workspace, "cell-denied")
            self._json(403, {"ok": False, "error": "Sign in to use the cell link."})
            return None
        return email

    def _controller_files(self, path: str, method: str, query: dict, workspace: str) -> None:
        def live_running() -> bool:

            return cell_arc_log.live_view()["state"] in ("running", "quiet")

        def run(build_id=None) -> dict | None:
            return cell_cnd.resolve_run(SAVES_DIR, workspace, (self._who() or {}).get("email"), build_id)

        def log(outcome: str) -> None:
            _log_access(self, path, workspace, outcome, (self._who() or {}).get("email"))

        controller_file_routes.dispatch(self, SAVES_DIR, path, method, query, workspace=workspace,
                                        cell_key=CELL_KEY, live_running=live_running, log=log, run=run)

    def _api_cell_send(self, workspace: str) -> None:
        from .backends.jbi import controller_job_names

        path = "/api/cell/send"
        email = self._cell_account(path, workspace)
        if email is None:
            return

        def refuse(status: int, reason: str, error: str, *, expose_reason=False) -> None:
            _log_access(self, path, workspace, f"cell-send-refused-{reason}", email)
            answer = {"ok": False, "error": error}
            if expose_reason:
                answer["reason"] = reason
            self._json(status, answer)

        obj = self._cell_json(CELL_SEND_BODY_BYTES)
        if obj is None:
            return
        try:
            warning = cell_cnd.blocking_warning(SAVES_DIR)
        except (OSError, ValueError):
            warning = "The controller-file send record cannot be read; Fetch from cell before running any job"
        if warning:
            refuse(409, "controller_files", warning + ".", expose_reason=True)
            return
        run = obj.get("run")
        name = obj.get("name")
        name = name.strip().upper() if isinstance(name, str) else None


        filed = None
        if isinstance(run, str) and not runs.RUN_RE.fullmatch(run):
            prefix = runs.RUN_RE.match(run)
            if prefix and runs.valid_file_name(prefix.group(0), run):
                run, filed = prefix.group(0), run
        if not isinstance(run, str) or not runs.RUN_RE.fullmatch(run) \
                or not isinstance(name, str) or not _JBI_NAME_RE.fullmatch(name):
            refuse(400, "request", "invalid run or job name")
            return
        try:
            cell_link.load_key(CELL_KEY)
        except cell_link.NotConfigured:
            refuse(503, "not_configured", "cell link not configured")
            return
        except cell_link.KeyUnavailable:
            refuse(503, "unavailable", "cell link unavailable")
            return
        try:
            body, info = cell_link.run_job(SAVES_DIR, workspace, run, name, filed)
        except cell_link.NotFound:
            refuse(404, "not_found", "No job of that name in that run of this workspace.")
            return
        except ValueError:
            refuse(409, "run_file", "The job bytes no longer match the run record.", expose_reason=True)
            return
        except OSError:
            refuse(503, "storage", "cell link storage unavailable")
            return
        try:
            stage2_upload = self._stage2_upload_kind(workspace, run, name, info["run_file"])
        except stage2_chain.Refused as exc:
            refuse(409, "stage2", str(exc), expose_reason=True)
            return
        if (stage2_upload is not None and stage2_upload.get("kind") == "cycle"
                and not stage2.has_entry_dwell(body.decode("ascii", "replace"))):

            refuse(409, "stage2", stage2.stale_cycle_refusal(name), expose_reason=True)
            return
        held = getattr(self, "_stage2_chain_only", None)
        if held is not None and stage2_upload is None:


            refuse(409, "stage2_lock", f"The cell is held for Stage 2 run {held}: while it is open only that run's "
                   f"chain jobs (its master and its numbered cycle jobs) go to the cell, and {name} is not one of "
                   "them. Finish or release the run first.", expose_reason=True)
            return
        refusal = None
        try:
            with cell_link._LOCK:

                if name in controller_job_names():
                    refusal = "job_name"
                elif name in cell_link.live_job_names(SAVES_DIR):
                    refusal = "live_job_name"
                else:
                    record = cell_link.queue(
                        SAVES_DIR, workspace=workspace, run=run, run_file=info["run_file"], name=name,
                        body=body, sha256=info["sha256"], by=email, stage2=stage2_upload,
                    )
        except cell_link.Conflict:
            refuse(409, "queued", f"{name} is already reserved in the cell queue.",
                   expose_reason=True)
            return
        except (OSError, ValueError):
            refuse(503, "storage", "cell link storage unavailable")
            return
        if refusal == "job_name":
            _log_access(self, path, workspace, "cell-send-refused-job_name", email)
            self._json(409, _controller_job_refusal(name))
            return
        if refusal == "live_job_name":
            refuse(409, "live_job_name", f"{name} is already present on the cell controller.",
                   expose_reason=True)
            return
        _log_access(self, path, workspace, f"cell-send-{record['id']}", email)
        self._json(200, {"ok": True, "job": cell_link.public_job(record)})

    def _stage2_upload_kind(self, workspace: str, run: str, name: str, run_file: str) -> dict | None:

        try:
            record = runs.load(SAVES_DIR, workspace, run)
        except (FileNotFoundError, OSError, ValueError):
            return None
        plan = stage2_chain.plan(record)
        kind = next((item.get("kind") for item in record.get("files", [])
                     if isinstance(item, dict) and item.get("name") == run_file), None)
        if kind == stage2_chain.MASTER_KIND:
            if plan is None or name != stage2.master_name(plan["base"]):
                raise stage2_chain.Refused("This master job does not belong to the run's Stage 2 plan.")
            stage2_chain.box_ready(SAVES_DIR)
            return {"kind": "master"}
        if kind != "CYCLE-JOB" or plan is None or not any(
                item.get("job") == name and item.get("file") == run_file and "stage2" in item
                for item in record.get("cycles", [])):
            return None
        stage2_chain.box_ready(SAVES_DIR)
        return {"kind": "cycle"}

    def _stage2_file_rearm(self, workspace: str, run: str, build_id: str, cycle: int, item: dict,
                           email: str) -> str:


        from . import run_contexts

        again = item["rearm"]
        entry = {"arm": item["id"], **{key: again.get(key) for key in (
            "previous_arm", "previous_token", "cause", "reason", "cause_seen_at", "retired_seen_at",
            "attested_by", "attested_at", "requested_by", "release_confirmed_by", "first_reason", "at")}}
        try:
            build_ref = record_store.Ref(workspace, "build", build_id)
            with run_contexts.RunContexts(self._build_store(workspace, self._who())).bound(
                    email, build_ref, run_id=run) as (_context, current, _folder):
                found = next((value for value in current.get("cycles", []) if value.get("cycle") == cycle), None)
                if found is None:
                    return "not written: the run has no such cycle"
                done = [value for value in found.get("stage2_rearms") or [] if isinstance(value, dict)]
                if not any(value.get("arm") == item["id"] for value in done):
                    runs.set_cycle(SAVES_DIR, workspace, {**found, "stage2_rearms": [*done, entry]}, run=run,
                                   audit_actor=email, audit_action="stage2-rearm",
                                   audit_detail={key: entry[key] for key in (
                                       "arm", "previous_arm", "previous_token", "cause", "reason",
                                       "retired_seen_at")})
            return "written"
        except Exception as exc:
            print(f"[waam] Stage 2 re-arm not filed in the run: {exc!r}", file=sys.stderr, flush=True)
            return f"not written: {type(exc).__name__}"

    def _api_stage2(self, workspace: str, path: str, query: dict) -> None:

        from . import run_contexts

        email = self._cell_account(path, workspace)
        if email is None:
            return
        if path == "/api/stage2/status":
            run = query.get("run", [""])[0]
            obj = None
        else:
            obj = self._cell_json(STAGE2_BODY_BYTES)
            if obj is None:
                return
            run = obj.get("run")
        if not isinstance(run, str) or not runs.RUN_RE.fullmatch(run):
            self._json(400, {"ok": False, "error": "invalid run"})
            return
        try:
            with runs._lock(workspace, SAVES_DIR):
                record = runs.load(SAVES_DIR, workspace, run)
            if path == "/api/stage2/status":
                self._json(200, {"ok": True, **stage2_chain.status(SAVES_DIR, workspace=workspace, run=run,
                                                                    record=record),
                                 **self._stage2_lock_view(email, workspace, query)})
                return
            if path == "/api/stage2/temperature":
                if (set(obj) != {"run", "build_id", "value", "unit", "expected_revision", "effective_cycle"}
                        or not isinstance(obj.get("build_id"), str)):
                    raise ValueError("A temperature change needs the build, run, value, unit, revision and effective cycle.")
                build_ref = record_store.Ref(workspace, "build", obj["build_id"])
                with run_contexts.RunContexts(self._build_store(workspace, self._who())).bound(
                        email, build_ref, run_id=run):
                    result = stage2_chain.change_temperature(
                        SAVES_DIR, workspace=workspace, run=run, value=obj["value"], unit=obj["unit"],
                        expected_revision=obj["expected_revision"], effective_cycle=obj["effective_cycle"], by=email)
                _log_access(self, path, workspace, "stage2-temperature", email)
                self._json(200, {"ok": True, "temperature": result})
                return
            if path in ("/api/stage2/arm", "/api/stage2/retire"):
                cycle = obj.get("cycle")


                again = obj.get("rearm")
                fields = {"run", "cycle"} | ({"rearm", "build_id"} if path.endswith("/arm") and "rearm" in obj
                                             else set())
                if "release_confirmed" in obj and "rearm" in obj:
                    fields.add("release_confirmed")
                if set(obj) != fields or type(cycle) is not int or (
                        "rearm" in obj and (not isinstance(again, str) or not isinstance(obj.get("build_id"), str)
                                            or not obj["build_id"]
                                            or not isinstance(obj.get("release_confirmed", False), bool))):
                    raise ValueError("arm needs run and cycle (a re-arm: rearm and build_id too)")
                if "rearm" in obj:


                    try:
                        context = run_contexts.RunContexts(self._build_store(workspace, self._who())).open_context(
                            email, record_store.Ref(workspace, "build", obj["build_id"]))
                    except (OSError, KeyError, ValueError, record_store.Conflict):
                        context = None
                    if context is None or context.ref.id != run:
                        raise stage2_chain.Refused("That build does not own this Stage 2 run, so a re-arm cannot "
                                                   "be recorded in it. Reopen the run's build.")
                if path.endswith("/retire"):
                    item = stage2_chain.retire(SAVES_DIR, workspace=workspace, run=run, record=record,
                                               cycle=cycle, by=email)
                else:
                    item = stage2_chain.arm(SAVES_DIR, workspace=workspace, run=run, record=record,
                                            cycle=cycle, by=email, rearm=again,
                                            release_confirmed=obj.get("release_confirmed") is True)
                _log_access(self, path, workspace, f"stage2-arm-{item['id']}", email)
                filed = None
                if item.get("rearm"):
                    _log_access(self, path, workspace,
                                f"stage2-rearm-{item['id']}-after-{item['rearm']['previous_arm']}", email)
                    filed = self._stage2_file_rearm(workspace, run, obj["build_id"], cycle, item, email)
                self._json(200, {"ok": True, "arm": stage2_chain.public_arm(item),
                                 **({} if filed is None else {"rearm_filed": filed})})
                return

            if set(obj) - {"run", "build_id", "clear", "block", "fixture", "by"}:
                raise ValueError("unsupported attestation fields")
            by = obj.get("by") if isinstance(obj.get("by"), str) and obj["by"].strip() else email
            fixture = obj.get("fixture") or None
            if obj.get("clear") is not True:
                raise stage2_chain.Refused("Inspect the physical platter and confirm it is clear.")
            build_id = obj.get("build_id")
            if not isinstance(build_id, str):
                raise ValueError("a Stage 2 run belongs to a saved build: name it")
            build_ref = record_store.Ref(workspace, "build", build_id)

            with run_contexts.RunContexts(self._build_store(workspace, self._who())).bound(
                    email, build_ref, run_id=run) as (_context, current, _folder):
                plan = stage2_chain.plan(current)
                if plan is None:
                    raise stage2_chain.Refused("This run is not a Stage 2 run.")
                old = plan["attestation"]
                if obj.get("block") is not old["block"] or fixture != old["fixture"]:
                    raise stage2_chain.Refused("The platter answer differs from the one this run was checked "
                                               "against. Finish the run and re-slice to change it.")
                latest = max((item for item in current.get("cycles", []) if "stage2" in item),
                             key=lambda item: item["cycle"])
                status = stage2_chain.box_ready(SAVES_DIR)


                answer = {**old, "by": by.strip()[:128],
                          "at": _dt.datetime.fromtimestamp(cell_link._moment(None), _dt.timezone.utc).isoformat(),
                          "box_seen": stage2_chain.box_seen(status)}
                runs.set_cycle(SAVES_DIR, workspace,
                               {**latest, "stage2": {**latest["stage2"], "attestation": answer}}, run=run,
                               audit_actor=email, audit_action="stage2-attest")
            _log_access(self, path, workspace, "stage2-attest", email)
            self._json(200, {"ok": True, "attestation": answer})
        except stage2_chain.Refused as exc:
            self._json(409, {"ok": False, "reason": "stage2", "error": str(exc)})
        except (run_contexts.NoOpenRun, record_store.Conflict, record_store.RecoveryRequired, PermissionError) as exc:
            self._build_bound_refusal(exc)
        except (FileNotFoundError, KeyError):
            self._json(404, {"ok": False, "error": "No such run in this workspace."})
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)[:300]})
        except OSError:
            self._json(503, {"ok": False, "error": "cell link storage unavailable"})

    def _api_cell_fetch_post(self, workspace: str) -> None:
        path = "/api/cell/fetch"
        email = self._cell_account(path, workspace)
        if email is None:
            return

        def refuse(status: int, reason: str, error: str) -> None:
            _log_access(self, path, workspace, f"cell-fetch-refused-{reason}", email)
            self._json(status, {"ok": False, "error": error})

        obj = self._cell_json(1024)
        if obj is None:
            return
        file = obj.get("file")
        if not isinstance(file, str) or file not in cell_link.FETCH_FILES:
            refuse(400, "request", "invalid fetch file")
            return
        hses_only = obj.get("hses_only", False)
        touch_count = obj.get("touch_count")
        if (type(hses_only) is not bool or set(obj) - {"file", "hses_only", "touch_count"}
                or ("touch_count" in obj and (not hses_only or not cell_link.valid_touch_count(touch_count)))):
            refuse(400, "request", "invalid fetch request")
            return
        if hses_only:
            minimum = (2, 0, 2) if touch_count is not None else (2, 0, 0)
            if stage2_chain._version(cell_link.box(SAVES_DIR)["agent_version"]) < minimum:
                version = ".".join(map(str, minimum))
                refuse(409, "agent", f"An HSES-only fetch needs cell agent {version} or later on the cell box.")
                return
        try:
            cell_link.load_key(CELL_KEY)
        except cell_link.NotConfigured:
            refuse(503, "not_configured", "cell link not configured")
            return
        except cell_link.KeyUnavailable:
            refuse(503, "unavailable", "cell link unavailable")
            return
        try:
            record = cell_link.request_fetch(
                SAVES_DIR, workspace=workspace, file=file, by=email, hses_only=hses_only, touch_count=touch_count,
            )
        except cell_link.Conflict as exc:
            detail = str(exc)
            if detail.startswith("The controller's file link is stuck:"):
                refuse(409, "controller_link", detail)
            else:
                refuse(409, "waiting", "A fetch is already waiting for this workspace.")
            return
        except (OSError, ValueError):
            refuse(503, "storage", "cell link storage unavailable")
            return
        _log_access(self, path, workspace, f"cell-fetch-{record['id']}", email)
        fetch = {key: record[key] for key in ("id", "file", "state")}
        self._json(200, {"ok": True, "fetch": fetch})

    def _api_cell_fetch_get(self, workspace: str, query: dict) -> None:
        path = "/api/cell/fetch"
        if self._cell_account(path, workspace) is None:
            return
        identifiers = query.get("id")
        fetch_id = identifiers[0] if isinstance(identifiers, list) and len(identifiers) == 1 else None
        if not isinstance(fetch_id, str) or not cell_link.ID_RE.fullmatch(fetch_id):
            self._json(400, {"ok": False, "error": "invalid fetch id"})
            return
        try:
            record, body = cell_link.get_fetch(SAVES_DIR, fetch_id, workspace)
        except cell_link.NotFound:
            self._json(404, {"ok": False, "error": "fetch not found"})
            return
        except (OSError, ValueError):
            self._json(503, {"ok": False, "error": "cell link storage unavailable"})
            return
        self._json(200, {"ok": True, "fetch": cell_link.public_fetch(record, body)})

    def _api_cell_cancel(self, workspace: str) -> None:
        path = "/api/cell/cancel"
        email = self._cell_account(path, workspace)
        if email is None:
            return
        obj = self._cell_json(CELL_CANCEL_BODY_BYTES)
        if obj is None:
            return
        job_id = obj.get("id")
        try:
            record = cell_link.cancel(SAVES_DIR, job_id, workspace, by=email)
        except ValueError:
            self._json(400, {"ok": False, "error": "invalid job id"})
            return
        except cell_link.NotFound:
            self._json(404, {"ok": False, "error": "job not found"})
            return
        except cell_link.Conflict:
            self._json(409, {"ok": False, "error": "only a pending job can be cancelled"})
            return
        except OSError:
            self._json(503, {"ok": False, "error": "cell link storage unavailable"})
            return
        _log_access(self, path, workspace, f"cell-cancel-{record['id']}", email)
        self._json(200, {"ok": True, "job": cell_link.public_job(record)})

    def _api_cell_live(self, workspace: str, query: dict) -> None:

        path = "/api/cell/live"
        if self._cell_account(path, workspace) is None:
            return
        values = query.get("after", ["-1"])
        after = values[0] if isinstance(values, list) and len(values) == 1 else None
        if not isinstance(after, str) or re.fullmatch(r"-1|[0-9]{1,15}", after) is None:
            self._json(400, {"ok": False, "error": "invalid live position"})
            return
        try:
            box = cell_link.box(SAVES_DIR)
        except (OSError, ValueError):
            box = {"online": False, "disk": None, "watch": None}
        view = cell_arc_log.live_view(int(after))
        view["box"] = {key: box.get(key) for key in ("online", "disk", "watch")}
        self._json(200, {"ok": True, **view})

    def _api_events(self, workspace: str) -> None:


        path = "/api/events"
        who = self._who()
        email = who.get("email")
        if not isinstance(email, str) or not email or who.get("guest") or workspace.startswith("guest-"):
            self._json(403, {"ok": False, "error": "Sign in for live updates."})
            return
        try:
            stream = event_hub.open_stream(email, workspace)
        except event_hub.Busy:
            _log_access(self, path, workspace, "events-busy", email)
            self._json(503, {"ok": False, "reason": "busy",
                             "error": "Too many pages are open with live updates; this one checks for changes instead."})
            return
        _log_access(self, path, workspace, "events-open", email)
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            self.wfile.write(b"retry: 5000\n\nevent: hello\ndata: {}\n\n")
            self.wfile.flush()
            started = time.monotonic()
            deadline, keepalive = started + event_hub.STREAM_LIFETIME_S, started + event_hub.KEEPALIVE_S
            while True:
                now = time.monotonic()


                notices = (event_hub.wait(stream, min(1.0, deadline - now, max(0.0, keepalive - now)))
                           if now < deadline else None)
                if notices is None:
                    self.wfile.write(b"event: bye\ndata: {}\n\n")
                    self.wfile.flush()
                    return
                chunk = b"".join(
                    b"event: " + notice["topic"].encode("ascii") + b"\ndata: "
                    + json.dumps(notice["data"], separators=(",", ":")).encode("utf-8") + b"\n\n"
                    for notice in notices)
                if not chunk and time.monotonic() >= keepalive:
                    chunk = b": keepalive\n\n"
                if chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    keepalive = time.monotonic() + event_hub.KEEPALIVE_S
                if self._peer_gone():
                    return
        except OSError:
            return
        finally:
            event_hub.close_stream(stream)

    def _peer_gone(self) -> bool:


        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _api_cell_thermal(self, workspace: str, *, preview: bool = False) -> None:
        path = "/api/cell/thermal/preview" if preview else "/api/cell/thermal"
        if self._cell_account(path, workspace) is None:
            return
        cell_thermal.mark_watched()
        try:
            self._json(200, {"ok": True, **cell_thermal.view(saves=SAVES_DIR, preview=preview)})
        except cell_thermal.StoreUnavailable as exc:
            self._json(503, {"ok": False, "error": str(exc)})

    def _api_cell_thermal_control(self, workspace: str) -> None:
        path = "/api/cell/thermal/control"
        email = self._cell_account(path, workspace)
        if email is None:
            return
        obj = self._cell_json(1024)
        if obj is None:
            return
        try:
            control = cell_thermal.request_control(SAVES_DIR, email, obj)
        except cell_thermal.InvalidRequest as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        except cell_thermal.Conflict as exc:
            self._json(409, {"ok": False, "error": str(exc)})
            return
        except cell_thermal.StoreUnavailable as exc:
            self._json(503, {"ok": False, "error": str(exc)})
            return
        _log_access(self, path, workspace, "camera-control-" + control["id"], email)
        self._json(200, {"ok": True, "control": control})

    def _api_cell_thermal_image(self, workspace: str, query: dict) -> None:
        path = "/api/cell/thermal/image"
        if self._cell_account(path, workspace) is None:
            return
        values = query.get("seq")
        value = values[0] if isinstance(values, list) and len(values) == 1 else None
        if not isinstance(value, str) or re.fullmatch(r"[0-9]{1,18}", value) is None:
            self._json(400, {"ok": False, "error": "invalid thermal image sequence"})
            return
        body = cell_thermal.image(int(value))
        if body is None:
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        self._send(200, body, "image/png")

    def _api_range_calibration(self, workspace: str, *, mutate=False) -> None:
        from . import thermal_calibration_store as calibration_store
        from .thermal_calibration_ingest import fit_runs
        path = "/api/admin/thermal/range-calibration" if mutate else "/api/cell/thermal/range-calibration"
        if mutate:
            if not _is_admin(self, _refresh_auth()):
                self._deny_admin(path, workspace)
                return
        elif self._cell_account(path, workspace) is None:
            return
        try:
            if not mutate:
                self._json(200, {"ok": True, **calibration_store.view(SAVES_DIR)})
                return
            by = self._who().get("email")
            obj = self._cell_json(16384)
            if obj is None:
                return
            if obj.get("action") == "refit" and set(obj) == {"action", "runs"}:
                result = fit_runs(SAVES_DIR, obj["runs"])
            elif obj.get("action") == "accept" and set(obj) == {"action", "id"}:
                from .thermal_calibration_refresh import refresh
                accepted = calibration_store.accept(SAVES_DIR, obj["id"], by=by)
                result = {"record": accepted, "refresh": refresh(SAVES_DIR, accepted, actor=by)}
            elif obj.get("action") == "switch" and set(obj) == {"action", "id", "decision"}:
                result = {"switch": calibration_store.review_switch(SAVES_DIR, obj["id"],
                    obj["decision"], by=by, commit=_git_commit() or "unknown")}
            else:
                raise ValueError("invalid range calibration request")
            self._json(200, {"ok": True, **result})
        except (ValueError, KeyError) as exc:
            self._json(400 if mutate else 503, {"ok": False, "error": str(exc)})
        except OSError:
            self._json(503, {"ok": False, "error": "Range calibration storage is unavailable"})

    def _api_reference_monitor(self,workspace,*,mutate=False,capture_id=None):
        path = "/api/admin/thermal/monitor"
        if not _is_admin(self,_refresh_auth()):
            self._deny_admin(path,workspace)
            return
        who = self._who();actor = who.get("email")
        if not isinstance(actor,str) or not actor:
            self._deny_admin(path,workspace)
            return
        from . import reference_monitor
        try:
            if capture_id is not None:
                body = reference_monitor.csv_data(SAVES_DIR,capture_id)
                self._send(200,body,"text/csv; charset=utf-8",extra={"Content-Disposition":"attachment; filename=camera-t4-"+capture_id+".csv"})
                return
            if mutate:
                obj = self._cell_json(4096)
                if obj is None:
                    return
                result = reference_monitor.control(SAVES_DIR,actor,obj)
                self._json(200,{"ok":True,"capture":result})
                return
            cell_thermal.mark_watched()
            camera=cell_thermal.view(saves=SAVES_DIR,preview=True)
            preview={"seq":camera.get("seq"),"stale":camera.get("stale",True),"available":camera.get("image") is not None}
            self._json(200,{"ok":True,**reference_monitor.view(SAVES_DIR),"camera_preview":preview})
        except ValueError as exc:
            self._json(400,{"ok":False,"error":str(exc)})
        except OSError:
            self._json(503,{"ok":False,"error":"Reference recording storage is unavailable"})

    def _api_thermal_procedure(self, workspace, *, mutate=False, identifier=None):
        path = "/api/admin/thermal/procedure"
        if not _is_admin(self, _refresh_auth()):
            self._deny_admin(path, workspace)
            return
        email = self._who().get("email")
        if not isinstance(email, str) or not email:
            self._deny_admin(path, workspace)
            return
        from . import thermal_procedure
        try:
            if mutate:
                obj = self._cell_json(4096)
                if obj is None:
                    return
                value = {"plan": thermal_procedure.create(SAVES_DIR, email, obj)}
            else:
                value = thermal_procedure.view(SAVES_DIR, identifier)
            self._json(200, {"ok": True, **value})
        except cell_thermal.InvalidRequest as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except cell_thermal.Conflict as exc:
            self._json(409, {"ok": False, "error": str(exc)})
        except cell_thermal.StoreUnavailable as exc:
            self._json(503, {"ok": False, "error": str(exc)})

    def _api_admin_thermal(self, workspace: str, action: str | None = None) -> None:
        path = "/api/admin/thermal" + ("/" + action if action else "")
        if not _is_admin(self, _refresh_auth()):
            self._deny_admin(path, workspace)
            return
        who = self._who()
        email = who.get("email")
        if not isinstance(email, str) or not email:
            self._deny_admin(path, workspace)
            return
        try:
            if action is None:
                cell_thermal.mark_watched()
                self._json(200, {"ok": True, **cell_thermal.admin_view(SAVES_DIR)})
                return
            obj = self._cell_json(4096)
            if obj is None:
                return
            if action == "calibrate":
                result = {"pending": cell_thermal.request_calibration(SAVES_DIR, email, obj)}
            elif action == "units":
                result = {"record": cell_thermal.units_check(SAVES_DIR, email, obj)}
            elif action == "reference":
                result = {"record": cell_thermal.reference_point(SAVES_DIR, email, obj)}
            elif action == "cancel" and set(obj) == {"id"}:
                result = {"record": cell_thermal.cancel(SAVES_DIR, email, obj["id"])}
            else:
                raise cell_thermal.InvalidRequest("invalid thermal admin request")
            self._json(200, {"ok": True, **result})
        except cell_thermal.InvalidRequest as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except cell_thermal.Conflict as exc:
            self._json(409, {"ok": False, "error": str(exc), **exc.detail})
        except cell_thermal.StoreUnavailable as exc:
            self._json(503, {"ok": False, "error": str(exc)})

    def _api_cell_status(self, workspace: str) -> None:
        path = "/api/cell/status"
        actor = self._cell_account(path, workspace)
        if actor is None:
            return
        try:
            cell_link.load_key(CELL_KEY)
            configured = True
        except (cell_link.NotConfigured, cell_link.KeyUnavailable):
            configured = False
        try:
            box = cell_link.box(SAVES_DIR)
            records = cell_link.jobs(SAVES_DIR, workspace)
            warning = cell_cnd.blocking_warning(SAVES_DIR)
        except (OSError, ValueError):
            self._json(503, {"ok": False, "error": "cell link storage unavailable"})
            return


        builds = build_routes.job_builds(SAVES_DIR, workspace, actor, {record["run"] for record in records})
        jobs = [cell_link.public_job(record) for record in reversed(records)]
        if builds is not None:
            jobs = [dict(job, build=builds[job["run"]]) for job in jobs]
        self._json(200, {
            "ok": True,
            "configured": configured,
            "box": box,
            "controller_files_warning": warning,
            "jobs": jobs,
        })

    def _api_cell_var_fresh(self, workspace: str) -> None:
        from . import var_fresh

        path = "/api/cell/var-fresh"
        if self._cell_account(path, workspace) is None:
            return
        try:
            ranges = var_fresh.freshness(SAVES_DIR, workspace)
        except Exception:
            _log_trace("var-fresh")
            self._json(503, {"ok": False, "error": "Cell run records are unavailable."})
            return
        self._json(200, {"ok": True, "ranges": ranges})

    def _excel_feed(self, path: str):

        datasets = {"/api/run-logs/excel/" + name + ".csv": name
                    for name in ("runs", "layers", "cooling", "temperatures")}
        if path not in datasets:
            self._send(404, b"Unknown Excel feed.\n", "text/plain; charset=utf-8")
            return
        try:


            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                self._send(403, b"Use the configured HTTPS server address.\n", "text/plain; charset=utf-8")
                return
            email = run_log_excel_auth.authenticate(
                EXCEL_CREDENTIALS, self.headers.get("Authorization"), scope_for_email=_excel_scope)
            if email is None:
                self._send(401, b"An active personal Excel credential is required.\n", "text/plain; charset=utf-8",
                           extra={"WWW-Authenticate": 'Basic realm="WAAM Run Logs", charset="UTF-8"'})
                return
            body = run_log_routes.reporting_csv(SAVES_DIR, email, datasets[path])
            _log_access(self, path, None, "excel-read", email)
            self._send(200, body, "text/csv; charset=utf-8",
                       extra={"Content-Disposition": 'attachment; filename="' + datasets[path] + '.csv"'})
        except (OSError, ValueError, accounts.AccountError, oidc.SessionStoreError):
            self._send(503, b"Run-log reporting is temporarily unavailable.\n", "text/plain; charset=utf-8")

    def _slice_slot(self) -> bool:


        if _SLICE_SEM.acquire(blocking=False):
            return True
        self._send(429, json.dumps({"ok": False, "error":
                                    "The workbench is busy. Try again in a moment."}
                                   ).encode("utf-8"),
                   "application/json", extra={"Retry-After": "5"})
        return False

    def _slice_slot_locked(self, workspace: str) -> threading.RLock | None:


        if not self._slice_slot():
            return None
        lock = _ws_lock(workspace)
        if lock.acquire(blocking=False):
            return lock
        _SLICE_SEM.release()
        lock.acquire()
        if self._slice_slot():
            return lock
        lock.release()
        return None

    def _registration_pending(self, workspace: str) -> bool:
        if not _state(workspace).get("registration_pending"):
            return False
        self._json(409, {"ok": False, "reason": "registration", "error":
                         "Substrate registration was not applied. Register the corners "
                         "successfully or clear registration and check the build before "
                         "saving or exporting. The previous preview is retained."})
        return True

    def _stale_gen(self, workspace: str, query: dict, *, build_id=None) -> bool:


        st = _state(workspace, build_id)
        with _LOCK:
            current = st.get("gen")
        claimed = query.get("gen", [""])[0].strip()

        if claimed.isascii() and claimed.isdecimal() and current and int(claimed) == current:
            return False
        self._json(409, {"ok": False, "reason": "stale", "error":
                         "This page is not showing the current build -- someone "
                         "else re-sliced this workspace. Reload and check the "
                         "part before exporting."})
        return True

    def _library_identity(self, query: dict, *, admin: bool = False) -> str | None:

        who = self._who()
        if who.get("outcome") != "ok-sso" or not who.get("email") or who.get("guest"):
            self._json(403, {"ok": False, "error": "Sign in to use your STL library."})
            return None
        if admin and not _is_admin(self, _refresh_auth()):
            self._deny_admin(urlparse(self.path).path, None)
            return None
        expected = query.get("owner", [""])[0]
        actual = stl_library.owner_id(who["email"])
        if not _same_token(expected, actual):
            self._json(409, {"ok": False, "error":
                             "The signed-in account changed. Refresh this page before using the STL library."})
            return None
        return who["email"]

    def _read_stl_body(self) -> bytes | None:
        guest = bool(self._who().get("guest"))
        limit = MAX_UPLOAD_BYTES_GUEST if guest else MAX_UPLOAD_BYTES
        length = self._content_length(-1)
        if length < 0:
            self._json(400, {"ok": False, "error": "bad Content-Length"})
            return None
        if length > limit:
            self._json(413, {"ok": False, "error":
                             f"STL too large; limit is {limit // (1024 * 1024)} MB"
                             + (". Sign in to slice a bigger part." if guest else "")})
            return None
        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            self._json(400, {"ok": False, "error": "The STL upload was incomplete. Please retry."})
            return None
        return body

    def _api_library_get(self, workspace: str, path: str, query: dict) -> None:
        email = self._library_identity(query, admin=path.startswith("/api/admin/"))
        if email is None:
            return
        try:
            if path == "/api/library/file":
                body, entry = stl_library.read(SAVES_DIR, stl_library.workspace_for(email),
                                                query.get("id", [""])[0], email=email)
                name = re.sub(r"[^A-Za-z0-9 _.-]", "_", entry["name"]).strip(" .")[:140] or "part.stl"
                self._send(200, body, "model/stl", extra={
                    "Content-Disposition": f'attachment; filename="{name}"'})
                return
            result = stl_library.listing(SAVES_DIR, email, all_users=path == "/api/admin/library")
            self._json(200, {"ok": True, **result})
        except (OSError, ValueError, TypeError):
            self._json(400, {"ok": False, "error": "The STL library could not be read or verified. Retry or re-upload your original."})

    def _api_library_post(self, workspace: str, path: str, query: dict) -> None:
        email = self._library_identity(query, admin=path.startswith("/api/admin/"))
        if email is None:
            return
        try:
            if path == "/api/library/upload":
                body = self._read_stl_body()
                if body is None:
                    return
                entry = stl_library.preserve(SAVES_DIR, email, body,
                                             name=query.get("name", [""])[0],
                                             units=query.get("units", ["auto"])[0])
            elif path == "/api/library/units":
                entry = stl_library.set_units(SAVES_DIR, email, query.get("id", [""])[0],
                                               query.get("units", ["auto"])[0])
            else:
                entry = stl_library.copy_into(SAVES_DIR, email, query.get("source_owner", [""])[0],
                                               query.get("id", [""])[0])
            self._json(200, {"ok": True, "entry": entry, "owner_id": stl_library.owner_id(email)})
        except (OSError, ValueError, TypeError) as exc:


            message = str(exc) if isinstance(exc, ValueError) else "The STL could not be saved or verified. Keep your original and retry."
            self._json(400, {"ok": False, "error": message})

    def _record_var_import(self, workspace: str, range_name: str, *, base: int, records) -> None:
        if workspace.startswith("guest-"):
            return
        try:
            from . import var_fresh
            var_fresh.record_import(SAVES_DIR, workspace, range_name, base=base, records=records)
        except Exception:
            self.log_error("VAR.DAT import record failed (%s)", range_name)

    def _variable_import_source(self, body: bytes):

        from . import var_dat

        if body.lstrip()[:1] == b"{":
            try:
                obj = cell_link.parse_json(body)
            except ValueError:
                raise ValueError(
                    "HSES variables must be valid JSON with no duplicate keys or non-finite numbers"
                ) from None
            return var_dat.from_hses(obj), "hses"
        text = body.decode("latin-1")
        if "\n" not in text and "\r" not in text:
            text += "\n"
        return text, "var_dat"

    def _api_var_dat(self, query: dict, workspace: str = "local", *, build_id=None) -> None:


        from . import pvar_map, var_dat

        if build_id is not None and not self._who().get("email"):
            self._json(403, {"ok": False, "error": "Sign in to import evidence into a saved build."})
            return

        purpose = query.get("purpose", ["none"])[0]
        kinds = {"plate-corners": "PLATE-CORNERS-VAR", "plate-sense": "PLATE-SENSE-VAR",
                 "layer-touch": "LAYER-TOUCH-VAR"}
        ranges = {"plate-corners": ("plate_corners", "Plate corners"),
                  "none": ("plate_corners", "Plate corners"),
                  "plate-sense": ("plate_sense", "Plate sense"),
                  "layer-touch": ("layer_sense", "Layer touch"),
                  "reindex-setup": ("reindex_setup", "Re-index setup")}
        if purpose not in (*ranges, "none"):
            self._json(400, {"ok": False, "error":
                             "purpose must be plate-corners, plate-sense, layer-touch, reindex-setup or none"})
            return
        if purpose in kinds and (not self._valid_run_name(query) or not self._valid_run_job(query)):
            return
        length = self._content_length(-1)
        if not 0 < length <= 262144:
            self._json(400, {"ok": False, "error":
                             "Upload a VAR.DAT export or HSES variable JSON (it was empty or too large)."})
            return
        body = self.rfile.read(length)
        if len(body) != length:
            self._json(400, {"ok": False, "error": "The upload was incomplete. Please retry."})
            return
        want_flags = purpose == "layer-touch"
        try:
            count = int(query.get("count", ["4"])[0])
            if purpose in ranges:
                range_name, title = ranges[purpose]
                base = pvar_map.base(range_name)
                if "base" in query:
                    supplied_base = int(query["base"][0])
                    if supplied_base != base:
                        self._json(400, {"ok": False, "error":
                                         f"{title} reads {pvar_map.label(range_name)}; do not send another base."})
                        return
                if not 1 <= count <= pvar_map.size(range_name):
                    self._json(400, {"ok": False, "error":
                                     f"Count for {title.lower()} must be from 1 to {pvar_map.size(range_name)}."})
                    return
                flag_base = None
                if purpose == "layer-touch":
                    flag_base = int(query.get("flag_base", [""])[0])
                    expected_flag_base = pvar_map.base("layer_sense_flags")
                    if flag_base != expected_flag_base:
                        self._json(400, {"ok": False, "error":
                                         f"Layer touch flags are {pvar_map.label('layer_sense_flags')}; "
                                         "do not send another flag base."})
                        return
        except (ValueError, IndexError):
            fields = "Base, flag base and count" if want_flags else "Base and count"
            self._json(400, {"ok": False, "error": f"{fields} must be whole numbers."})
            return
        flags = None
        note = None
        try:
            variables, import_source = self._variable_import_source(body)
            if purpose == "layer-touch":
                records, flags = var_dat.probe_hits(variables, base, count, flag_base=flag_base)
            else:
                records, note = var_dat.read_range(variables, ranges[purpose][0], count)
                if note:
                    old_range = pvar_map.get(ranges[purpose][0]).old
                    if old_range is not None:
                        base = old_range.first
        except (ValueError, TypeError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        filed = "none"
        if purpose in kinds:
            if build_id is not None:
                from . import run_contexts
                try:
                    who = self._who()
                    store = self._build_store(workspace, who)
                    ref = record_store.Ref(workspace, "build", build_id)
                    contexts = run_contexts.RunContexts(store)
                    with store._boundary():


                        if purpose == "plate-corners" and contexts.open_context(who["email"], ref) is None:
                            build = store.read(who["email"], ref)
                            job = query.get("run_job", [""])[0].strip()
                            if not job:
                                raise ValueError("Enter a job name before importing this build's plate corners.")
                            contexts.ensure(who["email"], record_store.new_id("operation"), ref,
                                            build.sha256, job, operator=who["email"], commit=_git_commit())
                        with contexts.bound(who["email"], ref) as (_context, record, _folder):
                            digest = hashlib.sha256(body).hexdigest()
                            filed = next((item["name"] for item in record["files"]
                                          if item["kind"] == kinds[purpose] and item["sha256"] == digest), None)
                            if filed is None:
                                from . import run_transactions
                                filed = run_transactions.apply(SAVES_DIR, workspace, record["run"],
                                    lambda root: runs.add_file(root, workspace, kind=kinds[purpose], body=body,
                                        detail="VARS" if import_source == "hses" else "VAR",
                                        ext=".json" if import_source == "hses" else ".DAT", source="robot", run=record["run"]))
                except (run_contexts.NoOpenRun, record_store.Conflict, record_store.RecoveryRequired,
                        FileNotFoundError, PermissionError) as exc:
                    self._build_bound_refusal(exc)
                    return
                except ValueError as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                    return
            else:
                filed = self._file_run(
                    workspace, kinds[purpose], body,
                    name="VARS" if import_source == "hses" else "VAR",
                    ext=".json" if import_source == "hses" else ".DAT",
                    query=query, start_if_none=True, source="robot",
                )
        archive_kind = "vars" if import_source == "hses" else "vardat"
        archive_name = purpose if purpose != "none" else "import"
        self._archive(workspace, archive_kind, body, name=archive_name)
        self._record_var_import(workspace, ranges[purpose][0], base=base, records=records)
        reply = {"ok": True, "records": records, "base": base, "source": import_source,
                 **({} if flags is None else {"hits": flags, "flag_base": flag_base}),
                 **({} if note is None else {"note": note})}
        self._send(200, json.dumps(reply).encode("utf-8"),
                   "application/json", extra={"X-Waam-Run": filed})

    def _api_slice(self, workspace: str, query: dict) -> None:
        params = {k: v[0] for k, v in query.items() if k not in ("k", "ws", "owner", "gen")}
        source_id = params.get("library")
        inspect_only = params.pop("inspect", "0") == "1"
        who = self._who()
        email = who.get("email")
        if source_id or ("owner" in query and who.get("outcome") == "ok-sso"):
            email = self._library_identity(query)
            if email is None:
                return
        raw = self._read_stl_body()
        if raw is None:
            return
        body = raw or None
        if source_id and body is not None:
            self._json(400, {"ok": False, "error": "Choose one STL source: a library part or a new upload."})
            return
        archive = "not-requested"
        entry = None
        try:
            if source_id:
                if source_id.startswith("sample:"):
                    shape = source_id.partition(":")[2]
                    if shape not in demos.DEMOS:
                        raise ValueError("Unknown library sample")
                    params.update(kind="wall", shape=shape, name=demos.DEMOS[shape].label)
                else:
                    body, entry = stl_library.read(SAVES_DIR, stl_library.workspace_for(email), source_id, email=email)
                    params.update(kind="stl", name=entry["name"])
                    params.setdefault("units", entry["units"])
                    entry = stl_library.set_units(SAVES_DIR, email, source_id, params["units"], body=body)
            reuse = params.pop("reuse", "0") == "1"
            if reuse and params.get("kind") == "stl" and body is None:
                with _LOCK:
                    previous = (_STATES.get(workspace) or {}).get("request") or {}
                    body = previous.get("stl")
                if body is None:
                    raise ValueError("The previous upload is no longer in this session. Select it from your library or upload the STL again.")
            if raw and params.get("kind") == "stl" and email and not who.get("guest"):
                try:
                    name = params.get("name", "part.stl")
                    if not name.lower().endswith(".stl"):
                        name += ".stl"
                    entry = stl_library.preserve(SAVES_DIR, email, raw, name=name, units=params.get("units", "auto"))
                    params["library"] = entry["id"]
                    archive = "saved"
                except (OSError, ValueError):
                    archive = "failed"
            if inspect_only:
                if params.get("kind") != "stl":
                    raise ValueError("Choose an STL to inspect its units")
                result = {"ok": True, "stl": stl_library.inspect(body or b"", params.get("units", "auto"))}
            else:
                result = run_slice(params, body, workspace, email)
        except FileNotFoundError:
            result = {"ok": False, "error": "That STL is no longer available. Select another library part or upload the original again."}
        except OSError:
            result = {"ok": False, "error": "The STL could not be read or processed. Retry or re-upload your original."}
        except ValueError as exc:


            result = {"ok": False, "error": str(exc)}
        except Exception:
            _log_trace("slice")
            result = {"ok": False, "error":
                      "The slice failed unexpectedly. The server logged the details; "
                      "retry, and tell the administrator if it happens again."}
        if entry is not None:
            result["library_entry"] = entry
        if archive != "not-requested":
            result["archive"] = archive
        if archive == "failed":
            result["archive_warning"] = "The VM could not preserve this upload. Keep your original file and retry later."
        self._json(200, result)

    def _archive(self, workspace: str, kind: str, body: bytes, *, name: str = "") -> str:


        who = self._who()
        if not who.get("email") or who.get("guest") or workspace.startswith("guest-"):
            return "not-requested"
        try:
            if kind == "stl":
                stl_library.preserve(SAVES_DIR, who["email"], body,
                                     name=name if name.lower().endswith(".stl") else (name or "part") + ".stl")
            else:
                job_archive.preserve(SAVES_DIR, workspace, kind, body, name=name)
        except (OSError, ValueError):
            self.log_error("automatic file archive failed (%s)", kind)
            return "failed"
        return "saved"

    def _valid_run_name(self, query: dict) -> bool:
        name = query.get("run_name", [""])[0]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9 _-]{0,40}", name):
            self._json(400, {"ok": False, "error":
                             "Run name: up to 40 letters, digits, spaces, _ and - only."})
            return False
        return True

    def _valid_run_job(self, query: dict) -> bool:
        value = query.get("run_job", [""])[0]
        if isinstance(value, str) and not value.strip():
            return True
        try:
            runs.job_key(value)
        except ValueError:
            self._json(400, {"ok": False, "error":
                             "Run job: 1-32 letters, digits, _ or -, starting with a letter or digit."})
            return False
        return True

    @staticmethod
    def _filing_key(kind: str, name: str, query: dict) -> str:
        sent = query.get("run_job", [""])[0]
        if kind in {"WELD-JOB", "ROS2-JOB"}:
            return runs.job_key(name)
        if kind == "CYCLE-JOB":
            return runs.job_key(runs.cycle_base(name))
        if sent.strip():
            return runs.job_key(sent)
        if kind == "GCODE":
            try:
                return runs.job_key(name.upper())
            except ValueError:
                return "PART"
        return runs.job_key(runs.cycle_base(name) if kind == "CYCLE-VAR" else name)

    def _file_run(self, workspace: str, kind: str, body: bytes, *, name: str,
                  ext: str, query: dict, start_if_none: bool = False,
                  source: str = "workbench", summary: dict | None = None, platter=None,
                  detail: str | None = None, cycle: dict | None = None,
                  stations: list | None = None, run: str | None = None) -> str:
        who = self._who()
        if not who.get("email") or who.get("guest") or workspace.startswith("guest-"):
            return "none"
        try:
            key = self._filing_key(kind, name, query)
            with _LOCK:
                request = dict((_STATES.get(workspace) or {}).get("request") or {})
            commit = _git_commit()
            sidecar = None
            table = (summary or {}).get("pass_table")
            if kind.endswith("-JOB") and ext == ".JBI":
                from .program_emission import evidence
                sidecar, table = evidence(SAVES_DIR, kind, body, name=name, query=query, request=request,
                    summary=summary, platter=platter, commit=commit,
                    exported_at=_dt.datetime.now(_dt.timezone.utc).isoformat(),
                    thermal_keys=_THERMAL_TRACE_KEYS, cycle=cycle, stations=stations)
            stored = runs.add_file(
                SAVES_DIR, workspace, kind=kind, body=body, detail=name if detail is None else detail, ext=ext,
                source=source, sidecar=sidecar, operator=who["email"], part_hint=name,
                name=query.get("run_name", [""])[0] or None, commit=commit,
                start_if_none=start_if_none, passes=table, skip=_archived_run_ids,
                **({"run": run} if run is not None else {"job": key}))
            if stored is not None and source == "workbench" and request.get("stl"):
                match = runs.RUN_RE.match(stored)
                if match is None:
                    raise ValueError("invalid stored run file name")
                runs.add_file(SAVES_DIR, workspace, kind="PART", body=request["stl"], detail="",
                              ext=".stl", source="workbench", operator=who["email"],
                              part_hint=name, start_if_none=False, run=match.group())
            return stored or "none"
        except (OSError, ValueError):
            self.log_error("run filing failed (%s)", kind)
            return "failed"

    def _read_run_body(self, limit: int) -> bytes:
        length = self._content_length(-1)
        if not 0 < length <= limit:
            raise ValueError(f"Request body limit: 1..{limit} bytes")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("The upload was incomplete. Please retry.")
        return body

    def _api_run(self, workspace: str, action: str, query: dict) -> None:
        from . import human_log_compat
        who = self._who()
        if not who.get("email") or who.get("guest") or workspace.startswith("guest-"):
            self._json(403, {"ok": False, "error": "Sign in to keep a run log."})
            return
        if "build_id" in query:
            self._api_build_run(workspace, action, query, who)
            return
        try:
            requested = query.get("run", [""])[0].strip()
            raw_job = query.get("run_job", [""])[0]
            key = runs.job_key(raw_job) if raw_job.strip() else None
            if requested:
                try:
                    accepts = runs.takes_entries(SAVES_DIR, workspace, requested)
                except ValueError:
                    accepts = False
                if not accepts:
                    self._json(409, {"ok": False, "error":
                                     "The open run changed. Reopen the Run data sheet."})
                    return
                with runs._lock(workspace, SAVES_DIR):
                    record, _ = runs._open(SAVES_DIR, workspace, requested)
            elif key is not None:
                record = runs.filing_target(SAVES_DIR, workspace, key, skip=_archived_run_ids)
            else:
                record = runs.summary(SAVES_DIR, workspace)["active"]
            mutating = action in ("add", "temperature", "layer-row", "note", "finish")
            if mutating and key is not None and record is None:
                self._json(400, {"ok": False, "error":
                                 f"No run for {key} yet. Its first export starts one."})
                return
            target = (record or {}).get("run")

            def selected_summary():
                return runs.summary(SAVES_DIR, workspace, job=key, run=requested or None,
                                    skip=_archived_run_ids)

            if action == "summary":
                log = None
                if human_log_compat.enabled() and target:
                    try:
                        human = human_log_compat.get(SAVES_DIR, who["email"], target)["record"]
                        log = {"id": human["log_id"], "name": human["name"]}
                    except FileNotFoundError:
                        pass
                self._json(200, {"ok": True, **selected_summary(), "human_logs": human_log_compat.enabled(), "active_log": log})
                return
            if action == "cooling":
                self._json(200, {"ok": True, **_cooling_proposal(record, query)})
                return
            if action == "decay":
                from .interpass import fit_decay
                self._json(200, {"ok": True, "fit": fit_decay(
                    runs.layer_log(record or {}))})
                return
            if human_log_compat.enabled() and action in ("note", "layer-row"):
                try:
                    current = human_log_compat.get(SAVES_DIR, who["email"], target)
                    expected_log = query.get("log_id", [None])[0]
                    if expected_log is not None and expected_log != current["record"]["log_id"]:
                        raise record_store.Conflict("This run's entry log changed. Reload before saving.")
                    saved = human_log_compat.update(SAVES_DIR, who["email"], target,
                        revision=current["revision"], action=action, data=self._run_payload(action),
                        operation_id=query.get("operation_id", [None])[0])
                    extra = {"log_id": saved["record"]["log_id"], "log_revision": saved["revision"]}
                except (record_store.Conflict, FileNotFoundError) as exc:
                    self._json(409, {"ok": False, "error": str(exc)})
                    return
            else:
                extra = self._run_write(workspace, action, query, self._run_payload(action), target, who)
            self._json(200, {"ok": True, **extra, **selected_summary()})
        except (ValueError, TypeError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except OSError:
            self.log_error("run archive operation failed (%s)", action)
            self._json(500, {"ok": False, "error": "The run log could not be saved or read. Please retry."})

    def _run_payload(self, action: str):
        if action == "add":
            return self._read_run_body(25 * 1024 * 1024)
        obj = json.loads(self._read_run_body(16384))
        if not isinstance(obj, dict):
            raise ValueError("Send a JSON object")
        return obj

    def _finish_derived(self, workspace: str, target, payload, who):


        from . import weld_data_log
        try:
            if not target:
                active = runs.active(SAVES_DIR, workspace)
                target = active["run"] if active else None
            current, basis = runs.load_revision(SAVES_DIR, workspace, target) if target else (None, None)
        except (OSError, ValueError):
            return None, None
        if not current or current.get("status") != "open":
            return None, None
        measurements = {"height_mm": payload.get("height_mm"), "width_mm": payload.get("width_mm")} \
            if isinstance(payload, dict) else None
        return weld_data_log.finish_files(SAVES_DIR, workspace, current, actor=who["email"],
                                          measurements=measurements), basis

    def _run_write(self, workspace: str, action: str, query: dict, payload, target, who, *,
                   derived=_UNBUILT) -> dict:


        if action == "add":
            kind = query.get("kind", [""])[0]
            name = query.get("name", [""])[0]
            if kind not in ("attachment", "arcmon"):
                raise ValueError("kind must be attachment or arcmon")
            if not name or Path(name).name != name:
                raise ValueError("invalid file name")
            parsed = arcmon.parse(name, payload) if kind == "arcmon" else None
            stored = runs.add_file(
                SAVES_DIR, workspace, kind="ARCMON" if kind == "arcmon" else "ATTACH",
                body=payload, detail=Path(name).stem, ext=Path(name).suffix,
                source="robot" if kind == "arcmon" else "operator",
                operator=who["email"], part_hint="PART", start_if_none=False,
                arcmon_summary=parsed, run=target)
            if stored is None:
                raise ValueError("No run is open. A run starts with the plate's first VAR.DAT "
                                 "or the first robot job you export.")
            return {"name": stored}
        obj = payload
        if action == "temperature":
            runs.add_temperature(SAVES_DIR, workspace, value=obj.get("value"), unit=obj.get("unit"),
                                 stage=obj.get("stage"), note=obj.get("note", ""), run=target)
        elif action == "layer-row":
            pass_number = obj.get("pass")
            if pass_number is not None and (type(pass_number) is not int or pass_number < 1):
                raise ValueError("Pass must be a whole number >= 1, or blank for the whole layer")
            if pass_number is None:
                obj.pop("pass_base", None)
            else:
                obj["pass_base"] = 1
            runs.set_layer_row(SAVES_DIR, workspace, obj, run=target)
        elif action == "note":
            runs.add_note(SAVES_DIR, workspace, text=obj.get("text"), run=target)
        elif action == "finish":
            waived = obj.get("arcmon_waiver", False)
            if not isinstance(waived, bool):
                raise ValueError("arcmon_waiver must be true or false")
            reason = obj.get("waiver_reason", "")
            if not isinstance(reason, str) or len(reason) > 2000:
                raise ValueError("Waiver reason limit: 2000 characters")
            if derived is _UNBUILT:

                derived = self._finish_derived(workspace, target, obj, who)
            derived, basis = derived
            runs.finish(SAVES_DIR, workspace, outcome=obj.get("outcome"),
                        data_class=obj.get("data_class", "preliminary"),
                        measurements={"height_mm": obj.get("height_mm"), "width_mm": obj.get("width_mm")},
                        notes=obj.get("notes", ""),
                        waiver={"reason": reason or "Arc monitor export not set up yet"} if waived else None,
                        by=who["email"], run=target, derived=derived, derived_basis=basis)
        return {}

    def _run_actor(self, workspace: str) -> str:

        email = (self._who() or {}).get("email")
        return email if isinstance(email, str) and email else "workspace:" + workspace

    def _build_store(self, workspace, who):
        return build_routes.store_for(SAVES_DIR, workspace, who["email"])

    def _build_bound_answer(self, exc) -> tuple[int, dict]:

        from .run_contexts import NoOpenRun
        if isinstance(exc, NoOpenRun):
            return 409, {"ok": False, "reason": "no-run", "error": str(exc)}
        if isinstance(exc, record_store.Conflict):
            return 409, {"ok": False, "reason": "revision", "error": str(exc)}
        if isinstance(exc, record_store.RecoveryRequired):
            self.log_error("build run needs recovery: %s", exc)
            return 409, {"ok": False, "reason": "recovery", "error":
                         "This build's run needs recovery before it can take entries. Reload and retry."}
        if isinstance(exc, (FileNotFoundError, PermissionError)):
            return 404, {"ok": False, "error": "The requested record or source evidence is unavailable."}
        raise exc

    def _build_bound_refusal(self, exc) -> None:

        self._json(*self._build_bound_answer(exc))

    def _readable_build(self, workspace: str, build_id: str, refuse=None) -> bool:

        refuse = refuse or self._json
        who = self._who()
        if not who.get("email") or who.get("guest") or workspace.startswith("guest-"):
            refuse(403, {"ok": False, "error": "Sign in to use a saved build."})
            return False
        try:
            ref = record_store.Ref(workspace, "build", build_id)
        except ValueError:
            refuse(*self._build_bound_answer(FileNotFoundError()))
            return False
        try:
            store = self._build_store(workspace, who)
        except ValueError as exc:
            refuse(503, {"ok": False, "error": str(exc)})
            return False
        try:
            if store.read(who["email"], ref) is None:
                raise FileNotFoundError("Build not found")
        except (FileNotFoundError, PermissionError, record_store.RecoveryRequired) as exc:
            refuse(*self._build_bound_answer(exc))
            return False
        except ValueError as exc:

            self.log_error("saved build unreadable: %s", exc)
            refuse(409, {"ok": False, "reason": "unreadable", "error": BUILD_UNREADABLE})
            return False
        return True

    def _run_sheet_in_build(self, cookie) -> None:
        self._send(409, _message_page("Open this run in its build", RUN_SHEET_IN_BUILD).encode("utf-8"),
                   "text/html; charset=utf-8", cookie)

    def _build_run_sheet(self, workspace: str, query: dict, cookie) -> None:

        build_id = query["build_id"][0]


        def refuse(status, body, back="/"):
            page = _message_page("Run data sheet unavailable", _html.escape(body["error"]), back=back)
            self._send(status, page.encode("utf-8"), "text/html; charset=utf-8", cookie)

        if not self._readable_build(workspace, build_id, refuse):
            return
        workbench = "/?" + urlencode({"build": build_id})
        requested = query.get("run", [""])[0].strip()
        try:
            ids = build_routes.build_run_ids(SAVES_DIR, workspace, self._who()["email"], build_id)
            if requested and requested not in ids:
                refuse(409, {"error": "The open run changed. Reopen the Run data sheet."}, workbench)
                return
            record = runs.summary(SAVES_DIR, workspace, run=requested or None, skip=_archived_run_ids,
                                  only=ids)["active"]
            if record is None and ids:
                finished = requested or max(ids)
            else:
                finished = None
                rows, times = _run_sheet_data(workspace, record)
        except (ValueError, OSError):
            refuse(500, {"error": "The run sheet could not be read. Please retry."}, workbench)
            return
        if finished:
            href = "/run-logs/run?" + urlencode({"run": finished, "build_id": build_id})
            link = f'<a class="plain" href="{_html.escape(href)}">see the run</a>'
            page = _message_page("This build's run is finished", RUN_SHEET_FINISHED.format(link=link), back=workbench)
            self._send(409, page.encode("utf-8"), "text/html; charset=utf-8", cookie)
            return

        page = render_run_sheet(record, rows, times, workspace=workspace, build_id=build_id)
        self._send(200, page.encode("utf-8"), "text/html; charset=utf-8", cookie)

    def _api_build_run(self, workspace: str, action: str, query: dict, who: dict) -> None:

        from . import human_log_compat, human_logs, run_contexts
        try:
            ids = build_routes.build_run_ids(SAVES_DIR, workspace, who["email"], query["build_id"][0])
            requested = query.get("run", [""])[0].strip()
            if requested and requested not in ids:
                self._json(409, {"ok": False, "error": "The open run changed. Reopen the Run data sheet."})
                return
            if action in ("summary", "cooling", "decay"):
                found = runs.summary(SAVES_DIR, workspace, run=requested or None, skip=_archived_run_ids, only=ids)
                if action == "summary":
                    log = None
                    if human_log_compat.enabled():
                        log_store = human_log_routes.store_for(SAVES_DIR, workspace, who["email"])
                        build = log_store.read(who["email"], record_store.Ref(workspace, "build", query["build_id"][0]))
                        target = build.record["data"]["active_log_ref"] if build else None
                        if target:
                            value = human_logs.Logs(log_store)._get(who["email"], record_store.Ref(**target))
                            log = {"id": value.ref.id, "name": value.record["data"]["name"]}
                    self._json(200, {"ok": True, **found, "build_scoped": True,
                                     "human_logs": human_log_compat.enabled(), "active_log": log})
                elif action == "cooling":
                    self._json(200, {"ok": True, **_cooling_proposal(found["active"], query), "build_scoped": True})
                else:
                    from .interpass import fit_decay
                    self._json(200, {"ok": True, "fit": fit_decay(runs.layer_log(found["active"] or {})),
                                     "build_scoped": True})
                return
            payload = self._run_payload(action)


            if human_log_compat.enabled() and action in ("note", "layer-row"):
                log_store = human_log_routes.store_for(SAVES_DIR, workspace, who["email"])
                try:
                    value = human_logs.Logs(log_store).build_entry(who["email"], query.get("operation_id", [""])[0],
                        record_store.Ref(workspace, "build", query["build_id"][0]), action, payload,
                        expected_log=query.get("log_id", [None])[0])
                except (record_store.Conflict, record_store.RecoveryRequired, FileNotFoundError, PermissionError) as exc:
                    self._build_bound_refusal(exc)
                    return
                found = runs.summary(SAVES_DIR, workspace, run=requested or None, skip=_archived_run_ids, only=ids)
                self._json(200, {"ok": True, **found, "build_scoped": True, "log_id": value.ref.id,
                                 "log_revision": value.sha256})
                return
            try:
                store = self._build_store(workspace, who)
            except ValueError as exc:
                self._json(503, {"ok": False, "error": str(exc)})
                return
            build_ref = record_store.Ref(workspace, "build", query["build_id"][0])
            prepared = {}
            if action == "finish":


                planned = requested or next((run_id for run_id in sorted(ids)
                                             if runs.takes_entries(SAVES_DIR, workspace, run_id)), None)
                if planned:
                    prepared = {"run": planned, "derived": self._finish_derived(workspace, planned, payload, who)}
            try:
                with run_contexts.RunContexts(store).bound(who["email"], build_ref, run_id=requested or None,
                                                           allow_archived=True) as (context, _record, _folder):
                    target = context.ref.id
                    if action == "finish":

                        derived = prepared.get("derived") if prepared.get("run") == target else (None, None)
                        extra = self._run_write(workspace, action, query, payload, target, who, derived=derived)
                    else:
                        extra = self._run_write(workspace, action, query, payload, target, who)
            except (run_contexts.NoOpenRun, record_store.Conflict, record_store.RecoveryRequired,
                    FileNotFoundError, PermissionError) as exc:
                self._build_bound_refusal(exc)
                return
            found = runs.summary(SAVES_DIR, workspace, run=target, skip=_archived_run_ids, only=ids | {target})
            self._json(200, {"ok": True, **extra, **found, "build_scoped": True})
        except (ValueError, TypeError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except OSError:
            self.log_error("build run archive operation failed (%s)", action)
            self._json(500, {"ok": False, "error": "The run log could not be saved or read. Please retry."})

    def _api_thermal_plan(self, workspace: str, query: dict, *, build_id=None) -> None:
        who = self._who()
        if not who.get("email") or who.get("guest") or workspace.startswith("guest-"):
            self._json(403, {"ok": False, "error": "Sign in to compute a thermal plan."})
            return
        if build_id is None:
            self._thermal_plan_reply(workspace, query)
            return
        if not self._readable_build(workspace, build_id):
            return
        run = None
        if query.get("model", ["default"])[0].strip().lower() == "run":

            run_id = query.get("run", [""])[0].strip()
            try:
                ids = build_routes.build_run_ids(SAVES_DIR, workspace, who["email"], build_id)
                if run_id and run_id not in ids:
                    self._json(409, {"ok": False, "error": "The open run changed. Reopen the Run data sheet."})
                    return
                run = runs.summary(SAVES_DIR, workspace, run=run_id or None, skip=_archived_run_ids,
                                   only=ids)["active"]
            except (TypeError, ValueError) as exc:
                self._json(400, {"ok": False, "error": str(exc)})
                return
            except OSError:
                self._json(500, {"ok": False, "error": "The active run could not be read. Please retry."})
                return

        with _ws_lock(workspace, build_id):
            self._thermal_plan_reply(workspace, query, build_id=build_id, build_run=run)

    def _thermal_plan_reply(self, workspace: str, query: dict, *, build_id=None, build_run=None) -> None:

        with _LOCK:
            st = _STATES.get(_state_key(workspace, build_id)) or {}
            has_slice = st.get("toolpath") is not None
            gen = st.get("gen")
        if not has_slice:
            self._json(409, {"ok": False, "error":
                             "No build is ready. Slice and check a part before computing dwells."})
            return
        if self._stale_gen(workspace, query, build_id=build_id):
            return

        if not self._slice_slot():
            return
        try:
            requested = query.get("model", ["default"])[0].strip().lower()
            run = build_run
            if requested == "run" and build_id is None:
                run_id = query.get("run", [""])[0].strip()
                raw_job = query.get("run_job", [""])[0]
                if run_id:
                    try:
                        accepts = runs.takes_entries(SAVES_DIR, workspace, run_id)
                    except ValueError:
                        accepts = False
                    if not accepts:
                        self._json(409, {"ok": False, "error":
                                         "The open run changed. Reopen the Run data sheet."})
                        return
                    with runs._lock(workspace, SAVES_DIR):
                        run, _ = runs._open(SAVES_DIR, workspace, run_id)
                elif raw_job.strip():
                    run = runs.filing_target(SAVES_DIR, workspace, runs.job_key(raw_job),
                                             skip=_archived_run_ids)
                else:
                    run = runs.summary(SAVES_DIR, workspace)["active"]
            exports, export_notes = _thermal_run_exports(workspace, run) if run else ([], [])
            self._json(200, {"ok": True, "gen": gen, **_thermal_plan(
                st, query, run, run_exports=exports, run_export_notes=export_notes
            )})
        except (TypeError, ValueError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except OSError:
            self._json(500, {"ok": False, "error":
                             "The active run could not be read. Please retry."})
        finally:
            _SLICE_SEM.release()

    def _api_save(self, workspace: str, query: dict) -> None:


        if self._who().get("guest"):
            self._json(403, {"ok": False, "error":
                             "Sign in to save builds."})
            return
        job = query.get("name", [""])[0]
        d = _job_dir(workspace, job)
        if d is None:
            self._json(400, {"ok": False, "error":
                             "bad job name: start with a letter/digit; letters, "
                             "digits, space, _ and - only; max 40 chars"})
            return
        with _LOCK:
            st = _STATES.get(workspace) or {}
            req = st.get("request")
            tp = st.get("toolpath")
            slicing = (st.get("prepared") or {}).get("slicing")
        if not req or tp is None:
            self._json(400, {"ok": False, "error": "No build is ready. Slice and check a part first."})
            return
        if self._stale_gen(workspace, query):
            return
        payload = {
            "job": job,
            "saved_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
            "commit": _git_commit(),
            "v_unit": "mm/s",
            "params": req["params"],
            "stl": "part.stl" if req.get("stl") else None,
            "slicing": slicing,
        }
        files = {"request.json": json.dumps(payload, indent=2)}
        if req.get("stl"):
            files["part.stl"] = req["stl"]
        note = None
        try:
            files["part.gcode"] = to_gcode(tp)
        except ValueError as exc:


            note = str(exc)
            files["MEASUREMENT-PENDING.txt"] = note + "\nBuild settings and touch measurements are saved.\n"
        try:
            _write_job_dir(d, files)
        except OSError:

            _log_trace("save")
            self._json(503, {"ok": False, "error":
                             "The server could not write the save; check the data disk."})
            return
        self._json(200, {"ok": True, "job": d.name, **({"note": note} if note else {})})

    def _api_admin(self, workspace: str, action: str) -> None:


        from . import approve
        path = "/api/admin/" + action
        cfg = _refresh_auth()
        if not _is_admin(self, cfg):
            self._deny_admin(path, workspace)
            return
        email = (self._read_form().get("email") or "").strip().lower()
        if not oidc._EMAIL_RE.fullmatch(email):
            self._json(400, {"ok": False,
                             "error": "that is not an email address"})
            return
        if action == "approve":
            changed, reason = approve.approve_email(email)
        else:
            changed, reason = approve.block_email(email)
            if changed:


                oidc.drop_sessions_for(email)


        _log_access(self, path, workspace, "admin-" + action, email)
        self._json(200, {"ok": True, "changed": changed, "message": reason,
                         "email": email})

    def _read_reindex_json(self) -> dict:
        length = self._content_length(0)
        if not 0 < length <= 600000:
            raise ValueError("Send a JSON object of at most 600000 bytes")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("The upload was incomplete. Please retry.")
        try:
            obj = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ValueError("The request is not valid JSON") from None
        if not isinstance(obj, dict):
            raise ValueError("The request must be a JSON object")
        return obj

    def _api_reindex_profile(self, workspace: str, query: dict) -> None:
        path = _reindex_profile_path(workspace, query.get("name", [""])[0])
        if path is None:
            self._json(400, {"ok": False, "error": "bad profile name"})
            return
        try:
            profile = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._json(404, {"ok": False, "error": "Profile not found"})
            return
        except (OSError, ValueError):
            _log_trace("read reindex profile")
            self._json(500, {"ok": False, "error": "The profile could not be read."})
            return
        self._json(200, {"ok": True, "profile": profile})

    def _api_reindex_profiles(self, workspace: str) -> None:
        from . import reindex

        path = _reindex_profile_path(workspace, "profile")
        if path is None:
            self._json(400, {"ok": False, "error": "bad profile folder"})
            return
        profiles = []
        for file in sorted(path.parent.glob("*.json"), key=lambda p: p.stem):
            resolved = _reindex_profile_path(workspace, file.stem)
            if resolved is None:
                continue
            try:
                profile = reindex.validate_profile(json.loads(resolved.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
            source = profile["source_job"]
            profiles.append({"name": file.stem, "saved_at": profile.get("saved_at"),
                             "has_reference": profile["reference"] is not None,
                             "source": source["name"] if source is not None else None})
        self._json(200, {"ok": True, "profiles": profiles})

    def _api_reindex_save(self, workspace: str, query: dict, obj: dict) -> None:
        import tempfile

        from . import reindex

        if self._who().get("guest"):
            self._json(403, {"ok": False, "error": "Sign in to save profiles."})
            return
        name = query.get("name", [""])[0]
        path = _reindex_profile_path(workspace, name)
        if path is None:
            self._json(400, {"ok": False, "error": "bad profile name"})
            return
        try:
            profile = reindex.validate_profile(obj.get("profile"))
            reindex.plan_from_profile(profile)
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        profile["saved_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=".profile-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(profile, stream, indent=2)
            os.replace(temporary, path)
        except OSError:
            _log_trace("save reindex profile")
            self._json(500, {"ok": False, "error": "The profile could not be saved."})
            return
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self._json(200, {"ok": True, "name": name, "saved_at": profile["saved_at"]})

    @staticmethod
    def _reindex_records(obj: dict) -> tuple[list, str | None]:
        from . import var_dat

        text = obj.get("var_dat")
        if not isinstance(text, str):
            raise ValueError("var_dat must be text from a VAR.DAT export")
        if "\n" not in text and "\r" not in text:
            text += "\n"
        return var_dat.read_range(text, "reindex_reference", 8)

    @staticmethod
    def _reindex_default_name(profile: dict) -> str:
        from . import reindex

        if profile["reference"] is None or profile["source_job"] is None:
            raise ValueError("Re-indexing requires both reference touches and a source_job in the profile")
        source = reindex.source_summary(profile["source_job"]["text"])
        return (source["name"][:29] + "_RX").upper()

    def _api_reindex(self, workspace: str, action: str, query: dict) -> None:
        from . import reindex

        if "build_id" in query:
            if not self._who().get("email"):
                self._json(403, {"ok": False, "error": "Sign in to use a saved build."})
                return
            try:
                store = self._build_store(workspace, self._who())
                if store.read(self._who()["email"], record_store.Ref(workspace, "build", query["build_id"][0])) is None:
                    raise FileNotFoundError("Build not found")
            except (ValueError, FileNotFoundError, PermissionError) as exc:
                self._build_bound_refusal(exc)
                return

        try:
            obj = self._read_reindex_json()
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        if action == "profile":
            self._api_reindex_save(workspace, query, obj)
            return
        if action == "touch-job":
            self._api_reindex_touch_job(workspace, query, obj)
            return
        if action == "emit":
            self._api_reindex_emit(workspace, query, obj)
            return
        try:
            if action == "setup":
                datum, plan = reindex.plan_from_profile(obj.get("profile"))
                result = {"summary": reindex.setup_summary(datum, plan)}
            elif action == "source":
                result = {"summary": reindex.source_summary(obj.get("text"))}
            elif action == "touches":
                from . import pvar_map

                _, plan = reindex.plan_from_profile(obj.get("profile"))
                records, note = self._reindex_records(obj)
                reindex.check_touches(plan, records)
                self._archive(workspace, "vardat", obj["var_dat"].encode("latin-1", "replace"),
                              name="reindex-touches")
                item = pvar_map.get("reindex_reference")
                base = item.old.first if note is not None else item.first
                self._record_var_import(workspace, item.name, base=base, records=records)
                result = {"records": records, **({} if note is None else {"note": note})}
            else:
                profile = reindex.validate_profile(obj.get("profile"))
                name = self._reindex_default_name(profile)
                records, note = self._reindex_records(obj)
                _, report = reindex.reindex_from_profile(
                    profile, records, name=name,
                    date=_dt.datetime.now().strftime("%Y/%m/%d %H:%M"))
                result = {"report": report, **({} if note is None else {"note": note})}
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _log_trace(f"reindex {action}")
            self._json(500, {"ok": False, "error": "The re-index check failed; the server logged the details."})
            return
        self._json(200, {"ok": True, **result})

    def _api_reindex_touch_job(self, workspace: str, query: dict, obj: dict, *, candidate=None, reserved_at=None):
        import numpy as np

        from . import cell_lc, pvar_map, reindex
        from .backends.jbi import emit_search_jbi
        from .clearance import ClearanceError

        typed = query.get("name", [""])[0].strip().upper()
        if typed and not _JBI_NAME_RE.fullmatch(typed):
            self._json(400, {"ok": False, "error":
                             "bad job name: A-Z, 0-9, - and _ only, starting "
                             "alphanumeric, max 32 chars"})
            return
        if not self._valid_run_name(query) or not self._valid_run_job(query):
            return
        folder, ferr = _folder_from_query(query)
        if ferr:
            self._json(400, {"ok": False, "error": ferr})
            return
        now = runs._now(reserved_at)
        chosen = _free_job_name(self, typed or f"RT_{now:%H%M}")
        if chosen is None:
            return
        name, job_headers = chosen
        try:
            _, plan = reindex.plan_from_profile(obj.get("profile"))
            origin = np.zeros(3)
            scene = cell_lc.lc_scene(origin, training_block=False)
            torch = TorchModel.yaskawa_accufast_45()
            text = emit_search_jbi(
                plan, cell_lc.pulse_solver(origin), name=name,
                date=now.strftime("%Y/%m/%d %H:%M"), scene=scene, torch=torch,
                purpose="reindex_reference", rin=3, overtravel_mm=reindex.OVERTRAVEL_MM,
                hop_mm=None, clean_job="CLEAN_R1", folder=folder,
                provenance=cell_lc.calibration_summary() + (
                    f"manpro reindex 8 pts {pvar_map.label('reindex_reference')}",
                    "block = measured datum faces",
                    f"workspace {workspace[:20]}"),
            )
            body = text.encode("ascii")
        except ClearanceError as exc:
            self._json(409, {"ok": False, "error": f"A touch motion fouls the cell: {exc}"})
            return
        except ValueError as exc:
            self._json(409, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _log_trace("reindex touch job")
            self._json(500, {"ok": False, "error":
                             "The touch job could not be generated. Nothing was "
                             "emitted; the server logged the details."})
            return
        if candidate is not None:
            return {"body": body, "name": name, "summary": {"probes": 8, "base": reindex.TOUCH_BASE}, "platter": None}
        archive = self._archive(workspace, "jbi", body, name=name)
        filed = self._file_run(workspace, "REINDEX-TOUCH-JOB", body, name=name, ext=".JBI",
                               query=query, start_if_none=True,
                               summary={"probes": 8, "base": reindex.TOUCH_BASE})
        self._send(200, body, "text/plain; charset=us-ascii", None, extra={
            "X-Waam-Archive": archive,
            "X-Waam-Run": filed,
            "Content-Disposition": f'attachment; filename="{name}.JBI"',
            "X-Waam-Probes": "8", "X-Waam-Base": str(reindex.TOUCH_BASE),
            **job_headers,
        })

    def _api_stage2_master(self, workspace: str, query: dict, *, candidate=None, reserved_at=None):


        try:
            first, last = int(query["first"][0]), int(query["last"][0])
            base = query["base_job"][0]
            folder, error = _folder_from_query(query)
            if error:
                raise ValueError(error)
            moment = reserved_at or _dt.datetime.now(_dt.timezone.utc)
            job = stage2.master_job(base=base, first=first, last=last, folder=folder,
                                    date=moment.astimezone().strftime("%Y/%m/%d %H:%M"))
        except (KeyError, ValueError) as exc:
            self._json(409, {"ok": False, "reason": "stage2", "error": str(exc)})
            return None
        if job["name"] != query["name"][0]:
            self._json(409, {"ok": False, "reason": "stage2", "error": "The master's name differs from its plan."})
            return None
        return {"body": job["text"].encode("ascii"), "name": job["name"], "platter": None,
                "summary": {"stage2_master": {"first": first, "last": last}}}

    def _api_reindex_emit(self, workspace: str, query: dict, obj: dict, *, candidate=None, reserved_at=None):
        import numpy as np

        from . import reindex

        try:
            profile = reindex.validate_profile(obj.get("profile"))
            default_name = self._reindex_default_name(profile)
        except ValueError as exc:
            self._json(409, {"ok": False, "error": str(exc)})
            return
        name = (query.get("name", [""])[0] or default_name).strip().upper()
        if not _JBI_NAME_RE.fullmatch(name):
            self._json(400, {"ok": False, "error":
                             "bad job name: A-Z, 0-9, - and _ only, starting "
                             "alphanumeric, max 32 chars"})
            return
        if (_controller_job_taken(self, name) or not self._valid_run_name(query)
                or not self._valid_run_job(query)):
            return
        folder, ferr = _folder_from_query(query)
        if ferr:
            self._json(400, {"ok": False, "error": ferr})
            return
        try:
            records, note = self._reindex_records(obj)
            text, report = reindex.reindex_from_profile(
                profile, records, name=name,
                date=(reserved_at or _dt.datetime.now()).strftime("%Y/%m/%d %H:%M"), folder=folder)
            body = text.encode("ascii")
        except ValueError as exc:
            self._json(409, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _log_trace("reindex emit")
            self._json(500, {"ok": False, "error":
                             "The re-indexed job could not be generated. Nothing was "
                             "emitted; the server logged the details."})
            return
        shift = float(np.linalg.norm(report["shift"]["center_shift_mm"]))
        rotation = float(np.linalg.norm(report["shift"]["rotation_deg"]))
        if candidate is not None:
            return {"body": body, "name": name, "summary": {"source": report["source"], "shift_mm": round(float(np.linalg.norm(report["shift"]["center_shift_mm"])), 3), "rotation_deg": round(float(np.linalg.norm(report["shift"]["rotation_deg"])), 4)}, "platter": None}
        archive = self._archive(workspace, "jbi", body, name=name)
        filed = self._file_run(workspace, "REINDEX-JOB", body, name=name, ext=".JBI",
                               query=query, start_if_none=True,
                               summary={"source": report["source"], "shift_mm": round(shift, 3),
                                        "rotation_deg": round(rotation, 4)})
        self._send(200, body, "text/plain; charset=us-ascii", None, extra={
            "X-Waam-Archive": archive,
            "X-Waam-Run": filed,
            "X-Waam-Job": name,
            "Content-Disposition": f'attachment; filename="{name}.JBI"',
            "X-Waam-Reindex-Shift-Mm": f"{shift:.2f}",
            "X-Waam-Reindex-Rotation-Deg": f"{rotation:.3f}",
            **({} if note is None else {"X-Waam-Notes": note}),
        })

    def _api_sense_job(self, workspace: str, query: dict, *, candidate=None, reserved_at=None):
        import numpy as np

        from . import cell_lc, pvar_map
        from .backends.jbi import emit_search_jbi
        from .clearance import ClearanceError
        from .sensed import _touch_quadratic, sense_plan, sense_plan_along
        from .substrate import from_request
        from .touch import SEARCH_OVERTRAVEL_MM

        layout = query.get("layout", ["grid"])[0]
        if layout not in ("grid", "path"):
            self._json(400, {"ok": False, "error": "Sense layout: choose grid or path"})
            return
        if layout == "path":
            if self._registration_pending(workspace):
                return
            st = candidate if candidate is not None else _state(workspace)
            with _LOCK:
                tp = st.get("toolpath")
                em = st.get("emit")
            if tp is None or em is None:
                self._json(409, {"ok": False, "error": "No build is ready. Slice and check a part first."})
                return
            if em.get("cell_profile", "lc50s") != "lc50s":
                self._json(409, {"ok": False, "reason": "cell_profile", "error":
                                 "Along-path surface sensing requires the LC50S cell."})
                return
            if em["scene"] is None or em["origin"] is None:
                self._json(409, {"ok": False, "error":
                                 "cell layer is off - re-slice with the cell on before sensing along the part."})
                return
            if self._stale_gen(workspace, query):
                return
            if not any(move.deposit for move in tp.moves):
                self._json(409, {"ok": False, "error": "The current build has no weld moves to sense along."})
                return

        def number(key, default, low, high, message):
            try:
                value = float(query.get(key, [default])[0])
            except (ValueError, TypeError, OverflowError):
                raise ValueError(message) from None
            if not np.isfinite(value) or not low <= value <= high:
                raise ValueError(message)
            return value

        typed = query.get("name", [""])[0].strip().upper()
        if typed and not _JBI_NAME_RE.fullmatch(typed):
            self._json(400, {"ok": False, "error":
                             "bad job name: A-Z, 0-9, - and _ only, starting "
                             "alphanumeric, max 32 chars"})
            return
        folder, ferr = _folder_from_query(query)
        if ferr:
            self._json(400, {"ok": False, "error": ferr})
            return
        try:
            _, low, high, message = NUMERIC_LIMITS["sub"]
            thickness = number("sub", 6.35, low, high, message)
            spacing = number("spacing", 20 if layout == "path" else 40, *NUMERIC_LIMITS["sense_spacing"][1:])
            inset = number("inset", 10, *NUMERIC_LIMITS["sense_inset"][1:])
            points = number("points", 21, *NUMERIC_LIMITS["sense_points"][1:])
            if not points.is_integer():
                raise ValueError(NUMERIC_LIMITS["sense_points"][3])
            fixture = query.get("fixture", [None])[0]
            if fixture not in (None, "0", "1"):
                raise ValueError("fixture must be 0 (removed) or 1 (installed)")
            raw = query.get("substrate_registration", [""])[0]
            try:
                record = json.loads(raw)
            except (ValueError, TypeError):
                raise ValueError("Substrate registration is not valid JSON") from None
            if isinstance(record, dict) and record.get("version") == 3:
                raise ValueError("Send the four-corner (version 2) record; sensed touches are replaced by a new sense run")
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return
        now = runs._now(reserved_at)
        chosen = _free_job_name(self, typed or f"SP_{now:%H%M}")
        if chosen is None:
            return
        name, job_headers = chosen

        try:
            plate = from_request(raw, thickness)
            if layout == "path":
                plan = sense_plan_along(plate, tp, em["origin"], spacing_mm=spacing,
                                        inset_mm=inset, max_points=int(points),
                                        approach_mm=25.0, overtravel_mm=SEARCH_OVERTRAVEL_MM)
            else:
                plan = sense_plan(plate, spacing_mm=spacing, inset_mm=inset, max_points=int(points),
                                  approach_mm=25.0, overtravel_mm=SEARCH_OVERTRAVEL_MM)


            _touch_quadratic(np.asarray([probe.expected[:2] for probe in plan]))
            origin = np.zeros(3)
            solve = cell_lc.pulse_solver(origin)
            fixture_present = cell_lc.TRAINING_BLOCK_ON_PLATTER if fixture is None else fixture == "1"
            scene = cell_lc.lc_scene(origin, training_block=fixture_present)
            scene.substrates.append(plate)
            torch = TorchModel.yaskawa_accufast_45()
            n = len(plan)
            text = emit_search_jbi(
                plan, solve, name=name, date=now.strftime("%Y/%m/%d %H:%M"),
                purpose="plate_sense", scene=scene, torch=torch, rin=3,
                overtravel_mm=SEARCH_OVERTRAVEL_MM, hop_mm=5.0,
                folder=folder, enable_reset=_touch_enable_reset(workspace),
                clean_job="CLEAN_R1", provenance=cell_lc.calibration_summary() + (
                    f"sense {n} pts {pvar_map.label('plate_sense', n)}",
                    f"workspace {workspace[:20]}"),
            )
            body = text.encode("ascii")
        except ClearanceError as exc:
            self._json(409, {"ok": False, "error": f"An approach point fouls the cell: {exc}"})
            return
        except ValueError as exc:
            self._json(409, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _log_trace("sense job")
            self._json(500, {"ok": False, "error":
                             "The sense job could not be generated. Nothing was "
                             "emitted; the server logged the details."})
            return

        if candidate is not None:
            return {"body": body, "name": name, "summary": {"probes": n, "base": pvar_map.base("plate_sense")}, "platter": None}
        archive = self._archive(workspace, "jbi", body, name=name)
        sense_base = pvar_map.base("plate_sense")
        filed = self._file_run(workspace, "PLATE-SENSE-JOB", body, name=name, ext=".JBI",
                               query=query, start_if_none=True,
                               summary={"probes": n, "base": sense_base})
        self._send(200, body, "text/plain; charset=us-ascii", None, extra={
            "X-Waam-Archive": archive,
            "X-Waam-Run": filed,
            "Content-Disposition": f'attachment; filename="{name}.JBI"',
            "X-Waam-Probes": str(n),
            "X-Waam-Base": str(sense_base),
            **job_headers,
        })

    def _api_layer_sense_job(self, workspace: str, query: dict, *, candidate=None, reserved_at=None, build_id=None):


        import numpy as np

        from . import cell_lc
        from .backends.jbi import emit_search_jbi
        from .clearance import ClearanceError
        from .emit import _touch_refusal, _worded
        from .layer_sense import (FLAG_BASE, HOP_MM, SENSE_BASE, SPACING_MM,
                                  layer_sense_plan, mode_provenance, sense_motions)

        st = candidate if candidate is not None else _state(workspace)
        with _LOCK:
            tp = st.get("toolpath")
            em = st.get("emit")
        if tp is None or em is None:
            self._json(409, {"ok": False, "error": "No build is ready. Slice and check a part first."})
            return
        if em.get("cell_profile", "lc50s") != "lc50s":
            from .cell_hc import EXPORT_REASON
            self._json(409, {"ok": False, "reason": "cell_profile", "error": EXPORT_REASON})
            return
        if em["scene"] is None or em["origin"] is None:
            self._json(409, {"ok": False, "error":
                             "cell layer is off - re-slice with the cell on before touching a layer."})
            return
        if self._stale_gen(workspace, query, build_id=build_id):
            return
        if em.get("copies", 1) > 1:
            self._json(409, {"ok": False, "error":
                             "Layer touch does not support interleaved copies yet; station planning assumes one part."})
            return
        if em.get("bead_set"):
            self._json(409, {"ok": False, "error": "A bead set's beads sit side by side, not on each other, so a layer touch "
                             "cannot re-seat the next bead. Touch the plate with Sense the surface instead"})
            return
        typed = query.get("name", [""])[0].strip().upper()
        if typed and not _JBI_NAME_RE.fullmatch(typed):
            self._json(400, {"ok": False, "error":
                             "bad job name: A-Z, 0-9, - and _ only, starting "
                             "alphanumeric, max 32 chars"})
            return
        folder, ferr = _folder_from_query(query)
        if ferr:
            self._json(400, {"ok": False, "error": ferr})
            return
        try:
            _, low, high, message = NUMERIC_LIMITS["sense_layer"]
            layer = float(query.get("layer", [""])[0])
            if not np.isfinite(layer) or not layer.is_integer() or not low <= layer <= high:
                raise ValueError(message)
            _, low, high, message = NUMERIC_LIMITS["layer_spacing"]
            spacing = float(query.get("spacing", [str(SPACING_MM)])[0])
            if not np.isfinite(spacing) or not low <= spacing <= high:
                raise ValueError(message)
        except (ValueError, TypeError) as exc:
            text = str(exc) if str(exc) in (NUMERIC_LIMITS["sense_layer"][3], NUMERIC_LIMITS["layer_spacing"][3]) \
                else "Layer touch: enter a whole layer number and a spacing in mm"
            self._json(400, {"ok": False, "error": text})
            return
        worded = None
        try:
            plan = layer_sense_plan(tp, int(layer), bead_height_mm=em["bead_height"], spacing_mm=spacing)
            if query.get("plan", [""])[0] == "1":

                self._json(200, {"ok": True, "count": len(plan), "base": SENSE_BASE,
                                 "flag_base": FLAG_BASE, "layer": int(layer)})
                return
            motions, begin = sense_motions(tp, int(layer), plan, hop_mm=HOP_MM)
            hits = [v for v in blocking(check(motions, em["torch"], em["scene"], bead_width_mm=em["bead"],
                                              bead_height_mm=em["bead_height"],
                                              margin_mm=max(em["margin"], 5.0), contact_ok=CONTACT_OK))
                    if v.move_index >= begin]
            if hits:
                worst = min(hits, key=lambda v: v.clearance_mm)
                worded = _worded(
                    _touch_refusal, worst, motions, begin, last=int(layer), plan=plan, hop_mm=HOP_MM,
                    margin_mm=max(em["margin"], 5.0), lead=f"The layer {int(layer)} touch job",
                    base=SENSE_BASE,
                )
                raise ClearanceError(f"{worst.obstacle} at {tuple(round(c, 1) for c in worst.point)}: "
                                     f"{worst.clearance_mm:.1f} mm")
            now = runs._now(reserved_at)
            chosen = _free_job_name(self, typed or f"LT_L{int(layer):02d}")
            if chosen is None:
                return
            name, job_headers = chosen
            n = len(plan)
            text = emit_search_jbi(
                plan, cell_lc.pulse_solver(em["origin"]), name=name,
                date=now.strftime("%Y/%m/%d %H:%M"),
                purpose="layer_sense", scene=em["scene"], torch=em["torch"], rin=3,
                flag_base=FLAG_BASE,
                overtravel_mm=float(plan[0].expected[2] - plan[0].target[2]), clean_job="CLEAN_R1",
                hop_mm=HOP_MM, folder=folder, tolerant=True,
                enable_reset=_touch_enable_reset(workspace),
                provenance=cell_lc.calibration_summary() + (
                    f"layer {int(layer)} top, {n} pts P{SENSE_BASE:03d}-P{SENSE_BASE + n - 1:03d}",
                    f"workspace {workspace[:20]}") + mode_provenance(),
            )
            body = text.encode("ascii")
        except ClearanceError as exc:
            legacy = f"A touch motion fouls the part or cell: {exc}"
            if not worded:
                self._json(409, {"ok": False, "error": legacy})
            else:
                self._json(409, {"ok": False, "reason": "clearance", "error": worded["plain"],
                                 "detail": {**worded["facts"], "technical": legacy}})
            return
        except ValueError as exc:
            self._json(409, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _log_trace("layer sense job")
            self._json(500, {"ok": False, "error":
                             "The layer touch job could not be generated. Nothing was "
                             "emitted; the server logged the details."})
            return
        if candidate is not None:
            return {"body": body, "name": name, "summary": {"probes": n, "base": SENSE_BASE, "flag_base": FLAG_BASE, "flags": True, "layer": int(layer)}, "platter": None}
        archive = self._archive(workspace, "jbi", body, name=name)
        filed = self._file_run(workspace, "LAYER-TOUCH-JOB", body, name=name, ext=".JBI",
                                query=query, start_if_none=True,
                                summary={"probes": n, "base": SENSE_BASE, "flag_base": FLAG_BASE,
                                         "flags": True, "layer": int(layer)})
        self._send(200, body, "text/plain; charset=us-ascii", None, extra={
            "X-Waam-Archive": archive,
            "X-Waam-Run": filed,
            "Content-Disposition": f'attachment; filename="{name}.JBI"',
            "X-Waam-Probes": str(n),
            "X-Waam-Base": str(SENSE_BASE),
            "X-Waam-Flag-Base": str(FLAG_BASE),
            "X-Waam-Layer": str(int(layer)),
            **job_headers,
        })

    def _cycle_build(self, workspace, query, *, build_id=None, candidate=None):
        who = self._who()
        if not who.get("email") or who.get("guest") or workspace.startswith("guest-"):
            self._json(403, {"ok": False, "error": "Sign in to use Auto cycles."})
            return None
        st = (_state(workspace) if build_id is None else _state(workspace, build_id)) if candidate is None else candidate
        tp, em = st.get("toolpath"), st.get("emit")
        error = None
        if tp is None or em is None:
            error = "No build is ready. Slice and check a part first."
        elif em.get("cell_profile", "lc50s") != "lc50s":
            error = "Auto cycles need the LC50S cell; HC builds are planning-only."
        elif em["scene"] is None or em["origin"] is None:
            error = "cell layer is off - re-slice with the cell on before emitting."
        elif em.get("copies", 1) > 1:
            error = "Auto cycles do not support interleaved copies yet; station planning assumes one part."
        elif em.get("bead_set"):
            error = "Auto cycles cannot print a bead set; its beads sit side by side."
        if error:
            self._json(409, {"ok": False, "error": error})
            return None
        if (self._stale_gen(workspace, query) if build_id is None else
                self._stale_gen(workspace, query, build_id=build_id)):
            return None
        sets = _layer_senses((st.get("request") or {}).get("params", {}).get("layer_sense", ""),
                            workspace=workspace, build_id=build_id, email=who.get("email"))
        if any(not entry[3] for entry in sets):
            self._json(409, {"ok": False, "error": "Auto cycles re-step every later layer; remove the manual layer touch sets first, or stay in Manual"})
            return None
        meta = (st.get("state") or {}).get("meta", {})
        auto = meta.get("auto")
        if auto is None:
            layers = sorted({m.layer for m in tp.moves if m.deposit})
            auto = {"cycles_done": 0, "next_first": layers[0] if layers else 0,
                    "top_layer": layers[-1] if layers else -1, "step_mm": em["bead_height"]}
        return st, tp, em, sets, auto

    def _cycle_render(self, workspace, query, build, *, run_lookup, date=None, program_token=None, build_id=None):


        from . import cell_lc
        from .emit import emit_cycle_job
        from .layer_sense import FLAG_BASE, SENSE_BASE, SPACING_MM, auto_plan, mode_provenance

        st, tp, em, sets, auto = build
        c, first, top = len(sets) + 1, auto["next_first"], auto["top_layer"]
        if first > top:
            self._json(409, {"ok": False, "error": "The part is complete. Finish the run."})
            return None
        stage2_on = query.get("stage2", ["0"])[0] == "1"
        run = s2_plan = None
        if stage2_on:


            run = run_lookup()
            try:
                s2_plan = stage2_chain.plan(run, cycle=c)
            except stage2_chain.Refused as exc:
                self._json(409, {"ok": False, "error": str(exc)})
                return None
        if stage2_on and s2_plan is not None and c == 1:
            if run.get("stage2_temperature_changes"):
                self._json(409, {"ok": False, "reason": "stage2", "error":
                                 "Cycle 1 anchors this run's temperature history and cannot be re-exported. "
                                 "Continue this run or copy its settings into a new build."})
                return None
            s2_plan = None
        if stage2_on and s2_plan is not None:

            for key in stage2_chain.PINNED:
                if key in s2_plan["fields"]:
                    query[key] = [s2_plan["fields"][key]]
                else:
                    query.pop(key, None)
        arc_file, aerr = _arc_schedule_from_query(query, tp)
        raw = query.get("arc", [""])[0].strip()
        if aerr:
            self._json(400, {"ok": False, "error": aerr})
            return None
        if arc_file is None and not raw:
            self._json(400, {"ok": False, "error": "Arc schedule file (ASF#): enter the number shown on the controller pendant."})
            return None
        try:
            if arc_file is None:
                arc_file = int(raw)
                if not NUMERIC_LIMITS["arc"][1] <= arc_file <= NUMERIC_LIMITS["arc"][2]:
                    raise ValueError
        except ValueError:
            self._json(400, {"ok": False, "error": NUMERIC_LIMITS["arc"][3]})
            return None
        weave_file, werr = _weave_from_query(query, tp)
        if werr:
            self._json(400, {"ok": False, "error": werr})
            return None
        base = query.get("name", ["WAAMJOB"])[0].strip().upper()
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{0,27}", base):
            self._json(400, {"ok": False, "error": "Auto job base: 1..28 letters, digits, - or _, starting with a letter or digit"})
            return None
        if not stage2_on:

            run = run_lookup()
            try:
                s2_plan = stage2_chain.plan(run)
            except stage2_chain.Refused as exc:
                self._json(409, {"ok": False, "error": str(exc)})
                return None
        if s2_plan is not None and not stage2_on:
            self._json(409, {"ok": False, "reason": "stage2", "error":
                             "This run is a Stage 2 run: its cycles are exported by the Stage 2 chain."})
            return None
        if stage2_on and s2_plan is None and c > 1:
            self._json(409, {"ok": False, "reason": "stage2", "error":
                             "Stage 2 starts at cycle 1 of a new run. Finish this run first."})
            return None
        name = f"{base}_C{c:02d}"
        folder, error = _folder_from_query(query)
        interpass, ierr = _interpass_from_query(query)
        extras, xerr = _dwell_extras_from_query(query)
        measure, merr = _measure_from_query(query)
        clean_first, clerr = _clean_first_from_query(query)
        test_job, tjerr = _test_job_from_query(query)
        platter, perr = _platter_from_query(query, em, workspace,
                                            self._who().get("email"))
        weld_ctwd_mm, cerr = _ctwd_from_query(query, em)
        if error or ierr or xerr or merr or clerr or tjerr or perr or cerr:
            self._json(400, {"ok": False,
                             "error": error or ierr or xerr or merr or clerr or tjerr or perr or cerr,
                             **({"reason": "ctwd"}
                                if cerr and not (error or ierr or xerr or merr or clerr or tjerr or perr) else {})})
            return None
        if not stage2_on:
            total_cycles = c - 1 + math.ceil((top - first + 1) / interpass[1])
            maximum_base = 32 - len(f"_C{total_cycles:02d}")
            if len(base) > maximum_base:
                self._json(400, {"ok": False, "error":
                    f"This build needs {total_cycles} cycles. Use a job base of at most {maximum_base} "
                    "characters so every cycle name fits on the controller."})
                return None
            if _controller_job_taken(self, name):
                return None
        try:
            spacing = float(query.get("spacing", [str(SPACING_MM)])[0])
            _, low, high, message = NUMERIC_LIMITS["layer_spacing"]
            if not math.isfinite(spacing) or not low <= spacing <= high:
                raise ValueError(message)
            maximum = query.get("max_interpass", [""])[0].strip()
            max_unit = query.get("max_unit", ["F"])[0]
            max_value, max_c = _cycle_temperature(maximum, max_unit) if maximum else (None, None)
        except ValueError as exc:
            self._json(400, {"ok": False, "error": str(exc)})
            return None
        s2 = camera = None
        if stage2_on:
            try:
                s2 = _stage2_cycle_plan(self, query, s2_plan, platter, base=base, cycle=c, first_layer=first,
                                        top=top, interpass=interpass, build_id=build_id,
                                        estimate=lambda low, high, hold: stage2.cycle_estimate(
                                            tp, low, high, fallback_s=hold["fallback_s"], n_frames=hold["n_frames"],
                                            measure=measure, clean_first=clean_first,
                                            smooth=query.get("smooth", ["0"])[0] == "1", weave=weave_file, **extras))
            except _Stage2Refusal as exc:
                raise exc.original from None
            if s2 is None:
                return None
            camera = s2.pop("_camera", None)
            name = stage2.cycle_job_name(s2["first"], c)
            if _controller_job_taken(self, name):
                return None

        def chain_refusal(target):
            cycles = (target or {}).get("cycles", [])
            if s2 is not None and c == 1 and (target or {}).get("stage2_temperature_changes"):
                return {"ok": False, "reason": "stage2", "error":
                        "Cycle 1 anchors this run's temperature history and cannot be re-exported."}
            if s2 is not None and s2_plan is not None:
                try:
                    current = stage2_chain.plan(target, cycle=c)
                except stage2_chain.Refused as exc:
                    return {"ok": False, "reason": "stage2", "error": str(exc)}
                if current is None or current["hold"] != s2["hold"]:
                    return {"ok": False, "reason": "stage2", "error":
                            "The run's temperature limit changed during export. Refresh and export this cycle again."}
            for previous in cycles:
                number = previous["cycle"]
                if s2 is not None and (why := stage2_chain.hold_refusal(previous)):
                    return {"ok": False, "reason": "stage2", "error": why}
                if number < c:
                    if (number > len(sets) or previous.get("records") != sets[number - 1].points
                            or previous.get("hits") != sets[number - 1].hits
                            or previous.get("flag_base") != sets[number - 1].flag_base
                            or previous["layers"][1] != sets[number - 1].layer):
                        return {"ok": False, "error":
                                "Apply the previous exported cycle's touches to this build before exporting the next cycle."}
                elif number > c or previous.get("status") in ("imported", "applied"):
                    return {"ok": False, "error":
                            "Apply the previous exported cycle's touches to this build before exporting the next cycle."}
            if c > 1 and not any(item["cycle"] == c - 1 for item in cycles):
                return {"ok": False, "error":
                        "The previous Auto cycle is not in the open run. Restore its run and build before exporting."}
            return None

        refusal = chain_refusal(run)
        if refusal is not None:
            self._json(409, refusal)
            return None
        seconds, n = interpass
        last = min(first + n - 1, top)
        step = auto["step_mm"]
        plan, hop = auto_plan(tp, first, last, step_mm=step, spacing_mm=spacing)
        try:
            enable_reset = _touch_enable_reset(workspace)
        except ValueError as exc:
            self._json(409, {"ok": False, "error": str(exc)})
            return None
        comments = ("waam-pipeline workbench", f"part {str(em['part'])[:24]}", _asf_check_comment(arc_file))
        if s2 is not None:
            if not plan:
                self._json(409, {"ok": False, "reason": "stage2", "error":
                                 "Every Stage 2 cycle needs its touches: the camera hold sits in the touch tail."})
                return None
            comments += (f"{base} C{c:02d} OF {s2['count']}",)
        if program_token:
            comments += ("FRED:" + program_token,)
        text, summary = emit_cycle_job(
            tp, cell_lc.pulse_solver(em["origin"]), name=name, arc_file=arc_file,
            cycle=c, layers=(first, last), step_mm=step,
            tail={"plan": plan, "hop_mm": hop, "flag_base": FLAG_BASE,
                  "enable_reset": enable_reset,
                  **({} if s2 is None else {"hold": dict(s2["hold"])})} if plan else None,
            platter=platter, folder=folder, scene=em["scene"], torch=em["torch"],
            bead_width_mm=em["bead"], bead_height_mm=em["bead_height"],
            margin_mm=max(em["margin"], 5.0), interpass_timer_s=seconds,
            layers_per_interpass=n, smooth=query.get("smooth", ["0"])[0] == "1",
            weld_ctwd_mm=weld_ctwd_mm, measure=measure, clean_first=clean_first, test_job=test_job,
            weave_file=weave_file, **extras, comments=comments,
            provenance=cell_lc.calibration_summary() + (f"workspace {workspace[:20]}",) + mode_provenance()
            + _substrate_provenance(em),
            asf_attested=query.get("asf_attest", [""])[0] == "1", deposit_model=_deposit_model(st),
            **({"date": date} if date is not None else {}))
        if em.get("substrate_fit"):
            summary["substrate"] = dict(em["substrate_fit"])
        if c == 1 and (note := stage2.budget_note(camera)):
            summary.setdefault("notes", []).append(note)
        if maximum and c > 1 and s2 is None:
            temperatures = [
                item for item in (run or {}).get("temperatures", [])
                if not item.get("voided")
            ]
            reading = temperatures[-1] if temperatures else None
            if reading is None:
                summary.setdefault("notes", []).append(
                    f"Interpass: no reading is recorded for the {max_value:g} °{max_unit} maximum."
                )
            elif reading["value_c"] > max_c + 1e-9:
                when = ""
                if reading.get("at"):
                    try:
                        when = " at " + _dt.datetime.fromisoformat(reading["at"]).strftime("%H:%M")
                    except ValueError:
                        when = ""
                src = reading.get("source")
                src_label = f"{src}, " if src in ("camera", "manual", "estimate") else ""
                summary.setdefault("notes", []).append(
                    f"Interpass: the newest reading ({src_label}{reading['value']:g} °{reading['unit']}{when}) "
                    f"is above the {max_value:g} °{max_unit} maximum."
                )
        body = text.encode("ascii")
        cycle_data = {"cycle": c, "first": first, "last": last, "step_mm": step, "hop": hop,
                      "spacing": spacing, "interpass": seconds, "n": n, "sense_base": SENSE_BASE,
                      "flag_base": FLAG_BASE,
                      "origin": [float(v) for v in em["origin"]]}
        params = (st.get("request") or {}).get("params", {})
        arc = (st.get("state") or {}).get("arc") or {}

        def cycle_item(filed, exported_at):
            return {
                "cycle": c, "layers": [first, last], "n": last - first + 1, "last_cycle": last == top,
                "measurement_only": last == top,
                "step_mm": step, "job": name, "file": filed, "touches": len(plan),
                "sense_base": SENSE_BASE, "flag_base": FLAG_BASE,
                "spacing_mm": spacing, "interpass_s": seconds,
                "measure_stops": summary.get("measure_stops", []),
                "exported_at": exported_at, "status": "exported",
                "build_settings": {"bead_height_mm": em["bead_height"], "bead_width_mm": em["bead"],
                                   "travel_mm_min": params.get("travel", 175),
                                   "wire_feed_m_min": arc.get("wfs_m_min"),
                                   "weld_ctwd_mm": summary["weld_ctwd_mm"],
                                   "clean_first": summary.get("clean_first", False)},
                **({} if s2 is None else {"stage2": s2}), **({} if camera is None else {"camera": camera})}

        return {"body": body, "summary": summary, "platter": platter, "name": name, "base": base,
                "detail": f"C{c:02d}-{base}_S2" if s2 is not None else f"C{c:02d}-{name}", "stage2": s2,
                "cycle": c, "first": first, "last": last, "top": top, "plan": plan,
                "cycle_data": cycle_data, "stations": _cycle_stations(plan),
                "cycle_item": cycle_item, "chain_refusal": chain_refusal, "run": run}

    def _api_cycle_job(self, workspace, query):
        from .emit import EmitRefused
        from .layer_sense import FLAG_BASE, SENSE_BASE

        if query.get("stage2", ["0"])[0] == "1":
            self._json(409, {"ok": False, "reason": "stage2", "error":
                             "Stage 2 runs inside a saved build. Open the build from Builds."})
            return
        build = self._cycle_build(workspace, query)
        if build is None:
            return
        base = query.get("name", ["WAAMJOB"])[0].strip().upper()
        try:
            rendered = self._cycle_render(
                workspace, query, build,
                run_lookup=lambda: runs.filing_target(SAVES_DIR, workspace, base, skip=_archived_run_ids))
            if rendered is None:
                return
            body, summary, name, platter = rendered["body"], rendered["summary"], rendered["name"], rendered["platter"]
            c, first, last, top, plan = (rendered[key] for key in ("cycle", "first", "last", "top", "plan"))
            chain_refusal = rendered["chain_refusal"]
            who = self._who()
            run = rendered["run"]


            with runs._lock(workspace, SAVES_DIR):
                if run is None and who.get("email") and not who.get("guest") and not workspace.startswith("guest-"):
                    run = runs.find_or_create_auto(
                        SAVES_DIR, workspace, base, operator=who["email"],
                        commit=_git_commit(), skip=_archived_run_ids)
                if run is not None:
                    run, _ = runs._open(SAVES_DIR, workspace, run["run"])
                refusal = chain_refusal(run)
                if refusal is None:
                    filed = self._file_run(workspace, "CYCLE-JOB", body, name=name, detail=f"C{c:02d}-{name}",
                                           ext=".JBI", query=query, start_if_none=True, summary=summary,
                                           platter=platter, cycle=rendered["cycle_data"],
                                           stations=rendered["stations"],
                                           run=run["run"] if run else None)
                    if filed in ("none", "failed"):
                        raise OSError("Cycle job filing failed")
                    match = runs.RUN_RE.match(filed)
                    if match is None:
                        raise OSError("Cycle job filing returned an invalid name")
                    runs.set_cycle(SAVES_DIR, workspace, rendered["cycle_item"](
                        filed, _dt.datetime.now(_dt.timezone.utc).isoformat()), run=match.group(),
                        audit_actor=self._run_actor(workspace), audit_action="cycle-export")
            if refusal is not None:
                self._json(409, refusal)
                return
        except EmitRefused as exc:
            self._json(409, _refusal_answer(exc, str(exc)))
            return
        except ValueError as exc:
            self._json(409, {"ok": False, "error": str(exc)})
            return
        except OSError:
            self._json(500, {"ok": False, "error": "The cycle could not be saved in the run. Retry before running it."})
            return
        except Exception:
            _log_trace("cycle job")
            self._json(500, {"ok": False, "error": "The cycle job could not be generated. Nothing was emitted."})
            return
        archive = self._archive(workspace, "jbi", body, name=name)
        self._send(200, body, "text/plain; charset=us-ascii", extra={
            "Content-Disposition": f'attachment; filename="{name}.JBI"',
            "X-Waam-Cycle": str(c), "X-Waam-Layers": f"{first}-{last}",
            "X-Waam-Last": str(int(last == top)), "X-Waam-Probes": str(len(plan)),
            "X-Waam-Base": str(SENSE_BASE), "X-Waam-Flag-Base": str(FLAG_BASE),
            "X-Waam-Layer": str(last), "X-Waam-Job": name,
            "X-Waam-Archive": archive, "X-Waam-Run": filed, **_pass_headers(summary),
            "X-Waam-Notes": "; ".join(summary.get("notes", []))})

    def _api_cycle_import(self, workspace, query, *, applied=False, build_id=None):
        build = self._cycle_build(workspace, query, build_id=build_id)
        if build is None:
            return
        try:
            c = int(query.get("cycle", [""])[0])
        except ValueError:
            self._json(400, {"ok": False, "error": "Cycle must be a whole number"})
            return
        if build_id is not None:
            self._cycle_import_in_build(workspace, query, build, c, applied, build_id)
            return
        try:
            requested = query.get("run", [""])[0].strip()
            raw_job = query.get("run_job", [""])[0]
            if requested:
                runs._run_id(requested)
                try:
                    with runs._lock(workspace, SAVES_DIR):
                        run, _ = runs._open(SAVES_DIR, workspace, requested)
                except ValueError:
                    self._json(409, {"ok": False, "error":
                                     "The run this cycle was exported into is no longer open. Reload the workbench."})
                    return
            elif raw_job.strip():
                run = runs.filing_target(SAVES_DIR, workspace, runs.job_key(raw_job),
                                         skip=_archived_run_ids)
            else:
                run = runs.summary(SAVES_DIR, workspace)["active"]
            self._cycle_import_run(workspace, query, build, c, applied, run)
        except (ValueError, TypeError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except OSError:
            self._json(500, {"ok": False, "error": "The cycle record could not be saved or read. Please retry."})

    def _cycle_import_in_build(self, workspace, query, build, c, applied, build_id):


        from . import run_contexts
        st = build[0]
        if st.get("registration_pending"):
            self._json(409, {"ok": False, "reason": "registration", "error":
                             "Substrate registration was not applied. Check the build before importing."})
            return
        with _LOCK:
            gen, expected = st.get("gen"), st.get("build_revision_sha256")
        if str(gen) != query.get("gen", [""])[0].strip():
            self._stale_gen(workspace, {"gen": [""]}, build_id=build_id)
            return
        who = self._who()
        try:
            store = self._build_store(workspace, who)
        except ValueError as exc:
            self._json(503, {"ok": False, "error": str(exc)})
            return
        build_ref = record_store.Ref(workspace, "build", build_id)
        requested = query.get("run", [""])[0].strip()
        service = run_contexts.RunContexts(store)

        def pinned():

            if st.get("gen") != gen or st.get("build_revision_sha256") != expected:
                raise record_store.Conflict("This build was checked again meanwhile. Reload before importing.")

        try:
            try:
                prepared = None
                if not applied:
                    body = self._read_run_body(262144)


                    with service.bound(who["email"], build_ref, expected=expected,
                                       run_id=requested or None) as (_context, record, _folder):
                        current = copy.deepcopy(record)
                    prepared = self._cycle_import_prepare(workspace, query, build, c, current, body, images=True)
                    if prepared is None:
                        return
                entered = False
                try:
                    with service.bound(who["email"], build_ref, expected=expected,
                                       run_id=requested or None) as (_context, record, _folder):
                        entered = True
                        with _ws_lock(workspace, build_id), _LOCK:
                            pinned()
                        with _ws_lock(workspace, build_id):
                            if applied:
                                self._cycle_apply(workspace, build, c, record)
                            elif self._cycle_import_unchanged(workspace, prepared, record):
                                self._cycle_import_commit(workspace, query, prepared, record)
                except run_contexts.NoOpenRun:
                    if entered or prepared is None:
                        raise

                    raise run_contexts.NoOpenRun("The run was finished during the import; "
                                                 "copy settings to a new build for another run.") from None
            except (run_contexts.NoOpenRun, record_store.Conflict, record_store.RecoveryRequired,
                    FileNotFoundError, PermissionError) as exc:
                self._build_bound_refusal(exc)
        except (ValueError, TypeError) as exc:
            self._json(400, {"ok": False, "error": str(exc)})
        except OSError:
            self._json(500, {"ok": False, "error": "The cycle record could not be saved or read. Please retry."})

    @staticmethod
    def _latest_cycle(run):
        cycles = (run or {}).get("cycles", [])
        return max(cycles, key=lambda item: item["cycle"]) if cycles else None

    def _cycle_import_run(self, workspace, query, build, c, applied, run):

        if applied:
            self._cycle_apply(workspace, build, c, run)
            return
        prepared = self._cycle_import_prepare(workspace, query, build, c, run, None)
        if prepared is not None:
            self._cycle_import_commit(workspace, query, prepared, run)

    def _cycle_apply(self, workspace, build, c, run):
        st, tp, em, sets, auto = build
        run_id = (run or {}).get("run")
        record = self._latest_cycle(run)
        if (record is None or record["cycle"] != c or record["last_cycle"]
                or record["status"] != "imported"):
            self._json(409, {"ok": False, "error": "Only the latest exported, non-last, not-yet-imported cycle can be imported or applied."})
            return
        if why := stage2_chain.run_hold_refusal(run):
            self._json(409, {"ok": False, "reason": "stage2", "error": why})
            return
        meta = (st.get("state") or {}).get("meta", {}).get("layer_sense", [])
        if (len(sets) != c or len(meta) != c or sets[-1].layer != record["layers"][1]
                or sets[-1].spacing != record["spacing_mm"] or sets[-1].points != record.get("records")
                or sets[-1].hits != record.get("hits")
                or sets[-1].flag_base != record.get("flag_base")
                or meta[-1].get("cycle") != c or meta[-1].get("layers") != record["layers"]
                or meta[-1].get("step_mm") != record["step_mm"]):
            self._json(409, {"ok": False, "error": "Re-slice with this cycle's imported touches before marking it applied."})
            return
        record.update(meta[-1])
        record.update(status="applied", summary=meta[-1],
                      applied_at=_dt.datetime.now(_dt.timezone.utc).isoformat())
        runs.set_cycle(SAVES_DIR, workspace, record, run=run_id, audit_actor=self._run_actor(workspace),
                       audit_action="cycle-applied")


        stops = (record.get("import_result") or {}).get("stage2_stops")
        self._json(200, {"ok": True, "summary": meta[-1],
                         **({"stage2_stops": stops} if "stage2" in record and isinstance(stops, list) else {})})

    def _cycle_import_prepare(self, workspace, query, build, c, run, body, *, images=False):


        from . import interpass_camera, pvar_map
        from .layer_sense import (FLAG_BASE, LEGACY_BASE, SENSE_BASE, apply_auto, auto_plan,
                                 final_measurement, fit_layer_top)
        from .var_dat import probe_hits, probe_records

        st, tp, em, sets, auto = build
        record = self._latest_cycle(run)
        if (record is None or record["cycle"] != c
                or (record["last_cycle"] and not record.get("measurement_only"))
                or record["status"] not in ("exported", "imported", "applied")):
            self._json(409, {"ok": False, "error": "Import only the latest exported cycle with a recorded touch plan, or retry its accepted import."})
            return None
        raw_before = query.get("t_before", [None])[0]
        raw_after = query.get("t_after", [None])[0]
        has_before = raw_before is not None and str(raw_before).strip() != ""
        has_after = raw_after is not None and str(raw_after).strip() != ""
        unit = query.get("unit", ["C" if not has_before and not has_after else ""])[0]
        if (has_before or has_after) and unit not in ("F", "C"):
            raise ValueError("Temperature unit must be F or C")
        before = _cycle_temperature(raw_before, unit)[0] if has_before else None
        after = _cycle_temperature(raw_after, unit)[0] if has_after else None
        if body is None:
            body = self._read_run_body(262144)
        request_sha = hashlib.sha256(runs._json({"body_sha256": hashlib.sha256(body).hexdigest(),
            "cycle": c, "file": record["file"], "before": before, "after": after, "unit": unit})).hexdigest()
        if record["status"] != "exported":
            if record.get("import_request_sha256") == request_sha:
                self._json(200, record["import_result"])
            else:
                self._json(409, {"ok": False, "error": "This cycle already accepted a different import. Its evidence was kept."})
            return None
        first, last = record["layers"]
        changed = f"the build changed since cycle {c} was exported: restore its settings, or re-export the cycle"
        if len(sets) != c - 1 or auto["next_first"] != first or abs(auto["step_mm"] - record["step_mm"]) > 1e-9:
            self._json(409, {"ok": False, "error": changed})
            return None
        folder = runs._folder(SAVES_DIR, workspace, run["run"])
        if not runs.valid_file_name(run["run"], record["file"]):
            raise ValueError("Invalid cycle job record")
        sidecar = runs._read((folder / record["file"]).with_suffix(".json"))

        has_base, has_flag_base = "sense_base" in record, "flag_base" in record
        if not has_base and not has_flag_base:
            base, flag_base = LEGACY_BASE, None
        elif has_base and has_flag_base:
            base, flag_base = record["sense_base"], record.get("flag_base")
            if base != SENSE_BASE or flag_base != FLAG_BASE:
                raise ValueError("Invalid flagged cycle job record: sense_base and flag_base are required")
        else:
            raise ValueError("Invalid flagged cycle job record: sense_base and flag_base are required")
        try:
            plan, _hop = auto_plan(tp, first, last, step_mm=auto["step_mm"], spacing_mm=record["spacing_mm"],
                                   max_points=_sense_cap(base))
        except ValueError:
            self._json(409, {"ok": False, "error": changed})
            return None
        stored, current = sidecar.get("stations", []), _cycle_stations(plan)
        different = len(stored) != len(current)
        for old, new in zip(stored, current):
            different |= (old["pass_index"] != new["pass_index"] or abs(old["arc_mm"] - new["arc_mm"]) > 0.01
                          or math.dist(old["expected"], new["expected"]) > 0.01)
        different |= math.dist(sidecar["cycle"]["origin"], em["origin"]) > 0.01
        if flag_base is not None:
            different |= sidecar["cycle"].get("flag_base") != flag_base
        if different:
            self._json(409, {"ok": False, "error": changed})
            return None
        variables, import_source = self._variable_import_source(body)
        stage2_hold = stage2_chain.hold_result(variables, import_source, body) if "stage2" in record else None
        note = None
        if base == LEGACY_BASE:
            records, hits = probe_records(variables, base, len(plan)), None
            note = (f"These touches are in the old layout (P{base:03d}-P{base + len(plan) - 1:03d}). "
                    f"Imported anyway; new jobs use {pvar_map.label('layer_sense')}.")
        else:
            records, hits = probe_hits(variables, base, len(plan), flag_base=flag_base)
        top = fit_layer_top(tp, last, plan, records, origin=em["origin"], bead_height_mm=auto["step_mm"],
                            base=base, hits=hits)
        if record.get("measurement_only"):
            summary = final_measurement(top, first=first, last=last, step_mm=auto["step_mm"], toolpath=tp)
        else:
            _corrected, summary = apply_auto(tp, top, first=first, last=last,
                                             step_mm=auto["step_mm"], bead_height_mm=em["bead_height"])
        summary.update(cycle=c, spacing_mm=record["spacing_mm"], step=not record.get("measurement_only", False))
        from . import touch_height
        summary["touch_height"] = touch_height.derive(sidecar, {
            **record, "status": "imported", "records": records, "hits": hits, "summary": summary})
        if note:
            summary.setdefault("notes", []).append(note)
        snapshot = copy.deepcopy(record)


        ext = interpass_camera.extract_cycle_camera_readings(
            SAVES_DIR, workspace, run, record, attach_images=False
        ) if images else None
        return {"c": c, "record": record, "snapshot": snapshot, "request_sha": request_sha, "sidecar_sha": _sha256_file(
                    (folder / record["file"]).with_suffix(".json")),
                "body": body, "import_source": import_source, "base": base, "flag_base": flag_base,
                "stage2_hold": stage2_hold,
                "records": records, "hits": hits, "summary": summary, "note": note, "last": last,
                "before": before, "after": after, "unit": unit, "ext": ext,
                "images": interpass_camera.prepare_cycle_images(ext, record) if images else None}

    def _cycle_import_unchanged(self, workspace, prepared, run):

        record = self._latest_cycle(run)
        folder = runs._folder(SAVES_DIR, workspace, run["run"])
        if (record != prepared["snapshot"]
                or _sha256_file((folder / record["file"]).with_suffix(".json")) != prepared["sidecar_sha"]):
            self._json(409, {"ok": False, "error":
                             f"Cycle {prepared['c']} changed in the run while importing. Retry the import."})
            return False
        return True

    def _cycle_import_commit(self, workspace, query, prepared, run):
        from . import interpass_camera, run_transactions


        if prepared["ext"] is None:
            prepared["ext"] = interpass_camera.extract_cycle_camera_readings(
                SAVES_DIR, workspace, run, prepared["record"], attach_images=False)
            prepared["images"] = interpass_camera.prepare_cycle_images(prepared["ext"], prepared["record"])
        def compute(root):
            return self._cycle_import_write(root, workspace, query, copy.deepcopy(prepared), run)
        with runs._lock(workspace, SAVES_DIR):
            current, _folder = runs._open(SAVES_DIR, workspace, run["run"])
            if not self._cycle_import_unchanged(workspace, prepared, current):
                return
            result = run_transactions.apply(SAVES_DIR, workspace, run["run"], compute)
        self._archive(workspace, "vars" if prepared["import_source"] == "hses" else "vardat",
                      prepared["body"], name=f"cycle-C{prepared['c']:02d}")
        self._record_var_import(workspace, "layer_sense", base=prepared["base"], records=prepared["records"])
        self._json(200, result)

    def _cycle_import_write(self, root, workspace, query, prepared, run):

        from . import interpass_camera

        c, record, body, import_source = prepared["c"], prepared["record"], prepared["body"], prepared["import_source"]
        base, flag_base, records, hits = prepared["base"], prepared["flag_base"], prepared["records"], prepared["hits"]
        summary, note, last, ext = prepared["summary"], prepared["note"], prepared["last"], prepared["ext"]
        before, after, unit = prepared["before"], prepared["after"], prepared["unit"]
        run_id = run["run"]


        fit_warnings = len(summary.get("warnings", []))
        filed = runs.add_file(
            root, workspace, kind="CYCLE-VAR", body=body,
            detail=f"C{c:02d}-VARS" if import_source == "hses" else f"C{c:02d}",
            ext=".json" if import_source == "hses" else ".DAT", source="robot", run=run_id,
        )
        if ext is None:
            ext = interpass_camera.extract_cycle_camera_readings(
                root, workspace, run, record, attach_images=True
            )
        else:
            interpass_camera.attach_cycle_images(root, workspace, ext, record, run=run_id,
                                                 prepared=prepared["images"])
        chosen_before = None
        chosen_after = None
        if ext["t_before"] is not None:
            cam_b = ext["t_before"]
            measured = runs.add_temperature(
                root, workspace, value=cam_b["value"], unit="C", stage="before-interpass",
                note=cam_b.get("note") or f"FLIR A325sc max at line {cam_b.get('line')}",
                cycle=c, now=cam_b.get("at"), source=cam_b.get("source") or "camera",
                case=cam_b.get("case"), range_case=cam_b.get("range_case"),
                emissivity=cam_b.get("emissivity"), serial=cam_b.get("serial"),
                image=cam_b.get("image"), raw_image=cam_b.get("raw_image"), run=run_id,
                run_key=cam_b.get("run_key"), cell_run_id=cam_b.get("run_id"),
                **{key: cam_b.get(key) for key in
                   ("frame_sha", "settings_hash", "ir_format", "image_status", "image_note", "plus_minus_c", "calibration", "raw_max_c")},
            )
            chosen_before = measured["temperatures"][-1]
        if before is not None:
            measured = runs.add_temperature(
                root, workspace, value=before, unit=unit, stage="before-interpass",
                cycle=c, source="manual", run=run_id,
            )
            if chosen_before is None:
                chosen_before = measured["temperatures"][-1]
        if ext["t_after"] is not None:
            cam_a = ext["t_after"]
            measured = runs.add_temperature(
                root, workspace, value=cam_a["value"], unit="C", stage="after-interpass",
                note=cam_a.get("note") or f"FLIR A325sc max at line {cam_a.get('line')}",
                cycle=c, now=cam_a.get("at"), source=cam_a.get("source") or "camera",
                case=cam_a.get("case"), range_case=cam_a.get("range_case"),
                emissivity=cam_a.get("emissivity"), serial=cam_a.get("serial"),
                image=cam_a.get("image"), raw_image=cam_a.get("raw_image"), run=run_id,
                run_key=cam_a.get("run_key"), cell_run_id=cam_a.get("run_id"),
                **{key: cam_a.get(key) for key in
                   ("frame_sha", "settings_hash", "ir_format", "image_status", "image_note", "plus_minus_c", "calibration", "raw_max_c")},
            )
            chosen_after = measured["temperatures"][-1]
        if after is not None:
            measured = runs.add_temperature(
                root, workspace, value=after, unit=unit, stage="after-interpass",
                cycle=c, source="manual", run=run_id,
            )
            if chosen_after is None:
                chosen_after = measured["temperatures"][-1]
        if chosen_before is None or chosen_after is None:
            missing_parts = []
            if chosen_before is None:
                why_b = ext["diagnostics"].get("t_before") or "no camera or typed reading"
                missing_parts.append(f"T-before missing ({why_b})")
            if chosen_after is None:
                why_a = ext["diagnostics"].get("t_after") or "no camera or typed reading"
                missing_parts.append(f"T-after missing ({why_a})")
            warn_msg = f"Cycle {c} interpass temperature incomplete: " + "; ".join(missing_parts) + "."


            if "stage2" not in record:
                summary.setdefault("warnings", []).append(warn_msg)
            summary.setdefault("notes", []).append(warn_msg)


        combined_cooling = ext.get("cooling", {})
        image_readings = [("the reading before cooling", ext["t_before"]),
                          ("the reading after cooling", ext["t_after"])]
        image_readings.extend((f"the {seconds} s cooling reading", reading)
                              for seconds, reading in combined_cooling.items())
        for label, reading in image_readings:
            if reading and reading.get("image_status") == "unavailable":
                reason = str(reading.get("image_note") or "").strip()
                reason = re.sub(r"^Image unavailable:\s*", "", reason, flags=re.IGNORECASE)[:200]
                message = f"Cycle {c}: Image unavailable for {label}."
                if reason:
                    message += " " + reason
                summary.setdefault("warnings", []).append(message)
                summary.setdefault("notes", []).append(message)
        _record_camera_cooling(
            root, workspace, run_id, last, combined_cooling,
            scalar_readings=(ext["t_before"], ext["t_after"]), recording_keys=ext.get("recording_keys", ()),
            actor=self._who().get("email"),
        )
        record.update(status="imported", imported_at=_dt.datetime.now(_dt.timezone.utc).isoformat(),
                      records=records, hits=hits, summary=summary, var_file=filed,
                      t_before=chosen_before, t_after=chosen_after,
                      camera_cooling=interpass_camera.compact_readings(combined_cooling),
                      camera_timed=interpass_camera.compact_readings(ext.get("timed", {})))
        if prepared["stage2_hold"] is not None:
            record["stage2_hold"] = prepared["stage2_hold"]
            if why := stage2_chain.hold_refusal(record):
                summary.setdefault("warnings", []).append(why)
        result = {"ok": True, "records": records, "hits": hits, "base": base,
                "measurement_only": record.get("measurement_only", False),
                "flag_base": flag_base, "summary": summary, "source": import_source,
                **({} if note is None else {"note": note}),
                **({"stage2_stops": summary.get("warnings", [])[fit_warnings:]} if "stage2" in record else {})}
        record.update(import_request_sha256=prepared["request_sha"], import_result=result)
        runs.set_cycle(root, workspace, record, run=run_id, audit_actor=self._run_actor(workspace),
                       audit_action="cycle-import")
        return result

    def _api_jbi(self, workspace: str, query: dict, *, candidate=None,
                 build_id=None, program_token=None, program_date=None):


        st = _state(workspace) if candidate is None else candidate
        with _LOCK:
            tp = st.get("toolpath")
            em = st.get("emit")
        if tp is None or em is None:
            self._json(409, {"ok": False, "error":
                             "No build is ready. Slice and check a part first."})
            return

        if em.get("cell_profile", "lc50s") != "lc50s":
            from .cell_hc import EXPORT_REASON
            self._json(409, {"ok": False, "reason": "cell_profile", "error": EXPORT_REASON})
            return


        arc_file, aerr = _arc_schedule_from_query(query, tp)
        if aerr:
            self._json(400, {"ok": False, "error": aerr})
            return
        raw = query.get("arc", [""])[0].strip()
        if arc_file is None and not raw:
            self._json(400, {"ok": False, "error":
                             "Arc schedule file (ASF#): enter the number shown on the controller pendant."})
            return
        if arc_file is None:
            try:
                arc_file = int(raw)
            except ValueError:
                self._json(400, {"ok": False, "error": NUMERIC_LIMITS["arc"][3]})
                return
            if not NUMERIC_LIMITS["arc"][1] <= arc_file <= NUMERIC_LIMITS["arc"][2]:
                self._json(409, {"ok": False, "reason": "argument",
                                 "error": NUMERIC_LIMITS["arc"][3]})
                return
        weave_file, werr = _weave_from_query(query, tp)
        if werr:
            self._json(400, {"ok": False, "error": werr})
            return

        name = (query.get("name", [""])[0] or "WAAMJOB").strip().upper()
        if not _JBI_NAME_RE.fullmatch(name):
            self._json(400, {"ok": False, "error":
                             "bad job name: A-Z, 0-9, - and _ only, starting "
                             "alphanumeric, max 32 chars"})
            return
        chosen = _free_job_name(self, name, first_suffix=0)
        if chosen is None:
            return
        name, name_headers = chosen
        layers, lerr = _layers_from_query(query)
        if lerr:
            self._json(400, {"ok": False, "error": lerr})
            return
        folder, ferr = _folder_from_query(query)
        if ferr:
            self._json(400, {"ok": False, "error": ferr})
            return
        interpass, ierr = _interpass_from_query(query)
        extras, xerr = _dwell_extras_from_query(query)
        measure, merr = _measure_from_query(query)
        clean_first, clerr = _clean_first_from_query(query)
        test_job, tjerr = _test_job_from_query(query)
        thermal, terr = _thermal_trace_from_query(query)
        if ierr or xerr or merr or clerr or tjerr or terr:
            self._json(400, {"ok": False, "error": ierr or xerr or merr or clerr or tjerr or terr})
            return
        weld_ctwd_mm, cerr = _ctwd_from_query(query, em)
        if cerr:
            self._json(400, {"ok": False, "reason": "ctwd", "error": cerr})
            return


        if em["scene"] is None or em["origin"] is None:
            self._json(409, {"ok": False, "error": _CELL_OFF})
            return
        if (self._stale_gen(workspace, query) if build_id is None else
                self._stale_gen(workspace, query, build_id=build_id)):
            return

        platter, perr = _platter_from_query(query, em, workspace,
                                            self._who().get("email"))
        if perr:
            self._json(400, {"ok": False, "reason": "attestation", "error": perr})
            return

        from . import cell_lc
        from .emit import EmitRefused, emit_job

        try:
            text, summary = emit_job(
                tp,
                cell_lc.pulse_solver(em["origin"]),
                name=name,
                date=program_date,
                platter=platter,
                arc_file=arc_file,
                layers=layers,
                folder=folder,
                scene=em["scene"],
                torch=em["torch"],
                bead_width_mm=em["bead"],
                bead_height_mm=em["bead_height"],
                margin_mm=max(em["margin"], 5.0),
                interpass_timer_s=interpass[0],
                layers_per_interpass=interpass[1],
                weld_ctwd_mm=weld_ctwd_mm,
                measure=measure,
                clean_first=clean_first,
                test_job=test_job,
                weave_file=weave_file,
                smooth=query.get("smooth", ["0"])[0] == "1",
                **extras,
                comments=(
                    "waam-pipeline workbench",
                    f"part {str(em['part'])[:24]}",
                    _asf_check_comment(arc_file),
                ) + ((thermal["comment"],) if thermal else ()) + (("FRED:" + program_token,) if program_token else ()),
                provenance=cell_lc.calibration_summary() + (
                    f"origin {em['origin'][0]:.0f},{em['origin'][1]:.0f}",
                    f"workspace {workspace[:20]}",
                ) + _substrate_provenance(em),
                asf_attested=query.get("asf_attest", [""])[0] == "1",
                deposit_model=_deposit_model(st),
            )
            if em.get("substrate_fit"):
                summary["substrate"] = dict(em["substrate_fit"])
        except EmitRefused as exc:

            self._json(409, _refusal_answer(exc, _emit_refusal(exc)))
            return
        except Exception:
            _log_trace("emit")
            self._json(500, {"ok": False, "error":
                             "The robot job could not be generated. Nothing was "
                             "emitted; the server logged the details."})
            return

        body = text.encode("ascii")
        if candidate is not None:


            return {"body": body, "summary": summary, "platter": platter, "name": name}
        circular = [line for line in text.splitlines() if line.startswith("MOVC ")]
        arcs = (len(circular) + sum(line.endswith(" FPT") for line in circular)) // 3
        pl = sum(line.startswith("MOVL ") and line.endswith(" PL=1") for line in text.splitlines())
        archive = self._archive(workspace, "jbi", body, name=name)
        filed = self._file_run(workspace, "WELD-JOB", body, name=name, ext=".JBI",
                               query=query, start_if_none=True, summary=summary, platter=platter)
        self._send(200, body, "text/plain; charset=us-ascii", None, extra={
            **name_headers,
            "X-Waam-Archive": archive,
            "X-Waam-Run": filed,
            "Content-Disposition": f'attachment; filename="{name}.JBI"',
            "X-Waam-Positions": str(summary["positions"]),
            "X-Waam-Passes": str(summary["passes"]),
            "X-Waam-Smooth": f"{arcs},{pl}",
            **_pass_headers(summary),
            "X-Waam-Notes": "; ".join(summary.get("notes", [])),
            **({"X-Waam-Test-Park-S": f"{summary['test_park_s_max']:.1f}"}
               if summary.get("test_job") is True else {}),
        })

    def _api_ros2(self, workspace: str, query: dict, *, candidate=None, build_id=None, program_token=None):


        st = candidate if candidate is not None else _state(workspace, build_id)
        with _LOCK:
            tp = st.get("toolpath")
            em = st.get("emit")
        if tp is None or em is None:
            self._json(409, {"ok": False, "error":
                             "No build is ready. Slice and check a part first."})
            return

        if em.get("cell_profile", "lc50s") != "lc50s":
            from .cell_hc import EXPORT_REASON
            self._json(409, {"ok": False, "reason": "cell_profile", "error": EXPORT_REASON})
            return

        name = (query.get("name", [""])[0] or "WAAMJOB").strip().upper()
        if not _JBI_NAME_RE.fullmatch(name):
            self._json(400, {"ok": False, "error":
                             "bad job name: A-Z, 0-9, - and _ only, starting "
                             "alphanumeric, max 32 chars"})
            return
        if _weave_in_query(query):
            self._json(400, {"ok": False, "error": "weave is only written into JBI jobs"})
            return
        if em["scene"] is None or em["origin"] is None:
            self._json(409, {"ok": False, "error": _CELL_OFF})
            return
        if self._stale_gen(workspace, query, build_id=build_id):
            return

        platter, perr = _platter_from_query(query, em, workspace,
                                            self._who().get("email"))
        if perr:
            self._json(400, {"ok": False, "reason": "attestation", "error": perr})
            return

        layers, lerr = _layers_from_query(query)
        if lerr:
            self._json(400, {"ok": False, "error": lerr})
            return
        interpass, ierr = _interpass_from_query(query)
        extras, xerr = _dwell_extras_from_query(query)
        measure, merr = _measure_from_query(query)
        clean_first, clerr = _clean_first_from_query(query)
        test_job, tjerr = _test_job_from_query(query)
        if ierr or xerr or merr or clerr or tjerr:
            self._json(400, {"ok": False, "error": ierr or xerr or merr or clerr or tjerr})
            return
        weld_ctwd_mm, cerr = _ctwd_from_query(query, em)
        if cerr:
            self._json(400, {"ok": False, "reason": "ctwd", "error": cerr})
            return

        from . import cell_lc
        from .emit import EmitRefused, emit_ros2

        try:
            job, summary = emit_ros2(
                tp,
                cell_lc.pulse_solver(em["origin"]),
                name=name,
                platter=platter,
                layers=layers,
                scene=em["scene"],
                torch=em["torch"],
                bead_width_mm=em["bead"],
                bead_height_mm=em["bead_height"],
                margin_mm=max(em["margin"], 5.0),
                interpass_timer_s=interpass[0],
                layers_per_interpass=interpass[1],
                weld_ctwd_mm=weld_ctwd_mm,
                measure=measure,
                clean_first=clean_first,
                test_job=test_job,
                provenance=_substrate_provenance(em),
                **extras,
            )
            if em.get("substrate_fit"):
                summary["substrate"] = dict(em["substrate_fit"])
        except EmitRefused as exc:
            self._json(409, _refusal_answer(exc, _emit_refusal(exc)))
            return
        except Exception:
            _log_trace("emit")
            self._json(500, {"ok": False, "error":
                             "The robot job could not be generated. Nothing was "
                             "emitted; the server logged the details."})
            return

        if program_token is not None:
            from dataclasses import replace
            job = replace(job, provenance=(*job.provenance, "FRED:" + program_token))
        body = job.to_json().encode("utf-8")
        if candidate is not None:
            return {"body": body, "name": name, "summary": summary, "platter": platter}
        archive = self._archive(workspace, "ros2", body, name=name)
        filed = self._file_run(workspace, "ROS2-JOB", body, name=name, ext=".json", query=query,
                               summary=summary)
        self._send(200, body, "application/json; charset=utf-8", None, extra={
            "X-Waam-Archive": archive,
            "X-Waam-Run": filed,
            "Content-Disposition": f'attachment; filename="{name}.ros2.json"',
            "X-Waam-Segments": str(summary["segments"]),
            "X-Waam-Points": str(summary["points"]),
            **_pass_headers(summary),
        })

    def _api_jobs(self, workspace: str) -> None:
        jobs = []
        root = SAVES_DIR / workspace
        if root.is_dir():
            for child in root.iterdir():
                if not child.is_dir() or not _JOB_RE.fullmatch(child.name):
                    continue
                rq = child / "request.json"
                if not rq.exists():
                    continue
                saved_at = None
                try:
                    saved_at = json.loads(rq.read_text(encoding="utf-8")).get("saved_at")
                except (OSError, ValueError):
                    pass
                jobs.append({"name": child.name, "saved_at": saved_at})
        jobs.sort(key=lambda j: j.get("saved_at") or "", reverse=True)
        self._json(200, {"ok": True, "jobs": jobs})

    def _api_load(self, workspace: str, query: dict) -> None:
        job = query.get("name", [""])[0]
        d = _job_dir(workspace, job)
        if d is None:
            self._json(400, {"ok": False, "error": "bad job name"})
            return
        rq = d / "request.json"
        if not rq.exists():
            self._json(404, {"ok": False, "error": f"no saved job named {job!r}"})
            return


        try:
            saved = json.loads(rq.read_text(encoding="utf-8"))
            params = {k: str(v) for k, v in (saved.get("params") or {}).items()
                      if k in _REQUEST_KEYS}


            params.setdefault("cell_profile", "lc50s")
            note = _speed_fix_note(saved, params)
            stl = None
            stl_file = d / "part.stl"
            if params.get("kind") == "stl" and stl_file.exists():
                stl = stl_file.read_bytes()
            run_slice(params, stl, workspace,
                      self._who().get("email"),
                      registration_action="replace")
        except ValueError as exc:
            self._json(200, {"ok": False, "error": str(exc)})
            return
        except Exception:
            _log_trace("load")
            self._json(200, {"ok": False, "error":
                             "That saved build could not be replayed. The server "
                             "logged the details."})
            return


        self._json(200, {"ok": True, "params": params, **({"note": note} if note else {})})

    def log_message(self, fmt, *args):
        pass


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host in ("localhost",)


def _token_file() -> Path:
    return Path(__file__).resolve().parents[2] / ".waam-token"


def _shareable_host() -> str:


    import socket

    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        addrs = [i[4][0] for i in infos]
    except OSError:
        addrs = []
    for a in addrs:
        if a.startswith("100.") and 64 <= int(a.split(".")[1]) <= 127:
            return a
    for a in addrs:
        if not a.startswith("127."):
            return a
    return "127.0.0.1"


def _tokens_file() -> Path:
    return Path(__file__).resolve().parents[2] / ".waam-tokens.json"


def _sanitize_workspace(name: str) -> str:

    clean = re.sub(r"[^A-Za-z0-9_-]+", "_", (name or "").strip()).strip("_")
    return clean[:40] or "user"


def load_tokens(explicit: str | None = None) -> dict[str, str]:


    tokens: dict[str, str] = {}
    f = _tokens_file()
    if f.exists():
        try:
            raw = json.loads(f.read_text(encoding="utf-8"))
            for tok, info in (raw.get("tokens") or {}).items():
                if tok and isinstance(tok, str):
                    name = info.get("name", "") if isinstance(info, dict) else ""
                    tokens[tok] = _sanitize_workspace(str(name))
        except (OSError, ValueError):
            tokens = {}
            print("  .waam-tokens.json unreadable - falling back to the single shared token")
    if tokens:
        already_issued = [explicit]
        tf = _token_file()
        if tf.exists():
            try:
                already_issued.append(tf.read_text(encoding="utf-8").strip())
            except OSError:
                pass
        for tok in already_issued:
            if tok and tok not in tokens:
                tokens[tok] = "default"
        return tokens
    return {resolve_token(explicit): "default"}


def _link_lines(shown: str, port: int, tokens: dict[str, str], reveal: bool,
                explicit: str | None) -> list[str]:


    if reveal:
        return [f"  {ws}: http://{shown}:{port}/?k={tok}" for tok, ws in tokens.items()]
    shared = _read_shared_token()
    lines = []
    for tok, ws in tokens.items():
        if explicit and tok == explicit:
            where = "the --token argument"
        elif tok == os.environ.get("WAAM_TOKEN"):
            where = "$WAAM_TOKEN"
        elif tok == shared:
            where = str(_token_file())
        else:
            where = str(_tokens_file())
        lines.append(f"  {ws}: token in {where} (--print-token shows the link)")
    return lines


def resolve_token(explicit: str | None = None, persist: bool = True) -> str:


    if explicit:
        return explicit
    env = os.environ.get("WAAM_TOKEN")
    if env:
        return env
    f = _token_file()
    if f.exists():
        saved = f.read_text(encoding="utf-8").strip()
        if saved:
            return saved
    fresh = secrets.token_urlsafe(12)
    if persist:
        try:
            f.write_text(fresh + "\n", encoding="utf-8")
        except OSError:
            pass
    return fresh


_LISTEN_FD_ENV = "WAAM_LISTEN_FD"
_RELOAD_GRACE_DEFAULT = 30.0


class _Replay:


    def __init__(self, body: bytes, stream):
        import io

        self._head = io.BytesIO(body)
        self._stream = stream

    def read(self, size=-1):
        data = self._head.read(size)
        if size is None or size < 0:
            return data + self._stream.read()
        if len(data) < size:
            data += self._stream.read(size - len(data))
        return data

    def readline(self, size=-1):
        line = self._head.readline(size)
        if line.endswith(b"\n") or (size is not None and 0 <= size <= len(line)):
            return line
        return line + self._stream.readline(-1 if size is None or size < 0 else size - len(line))

    def __getattr__(self, name):
        return getattr(self._stream, name)


MAX_HANDLER_THREADS = 200


class _WorkbenchServer(ThreadingHTTPServer):


    request_queue_size = 64

    def __init__(self, *args, **kwargs):
        self._busy = 0
        self._idle = threading.Condition()
        self._slots = threading.BoundedSemaphore(MAX_HANDLER_THREADS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.settimeout(2)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 5\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return


        with self._idle:
            self._busy += 1
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._done()
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._done()
            self._slots.release()

    def _done(self) -> None:
        with self._idle:
            self._busy -= 1
            self._idle.notify_all()

    def drain(self, timeout: float) -> int:

        with self._idle:
            self._idle.wait_for(lambda: self._busy <= 0, max(0.0, timeout))
            return self._busy

    @property
    def busy_workers(self) -> int:
        with self._idle:
            return self._busy


def _make_server(host: str, port: int) -> ThreadingHTTPServer:


    inherited = os.environ.pop(_LISTEN_FD_ENV, None)
    if inherited is None:
        return _WorkbenchServer((host, port), _Handler)
    sock = socket.socket(ThreadingHTTPServer.address_family,
                         socket.SOCK_STREAM, fileno=int(inherited))
    httpd = _WorkbenchServer((host, port), _Handler, bind_and_activate=False)
    httpd.socket.close()
    httpd.socket = sock
    httpd.server_address = sock.getsockname()

    sock.listen(httpd.request_queue_size)
    return httpd


def _reload_grace() -> float:
    try:
        grace = float(os.environ.get("WAAM_RELOAD_GRACE", _RELOAD_GRACE_DEFAULT))
    except ValueError:
        return _RELOAD_GRACE_DEFAULT
    return grace if math.isfinite(grace) and grace >= 0 else _RELOAD_GRACE_DEFAULT


def _reload(httpd: _WorkbenchServer) -> None:


    print("SIGHUP: graceful reload (re-exec)", flush=True)
    httpd.shutdown()


    event_hub.close_all()
    grace = _reload_grace()
    busy = httpd.drain(0)
    if busy:
        print(f"SIGHUP: waiting up to {grace:g} s for {busy} in-flight request(s)", flush=True)
        busy = httpd.drain(grace)
    if busy:
        print(f"SIGHUP: re-exec cuts {busy} request(s) still running after {grace:g} s",
              flush=True)
    sock = httpd.socket
    sock.set_inheritable(True)
    os.environ[_LISTEN_FD_ENV] = str(sock.fileno())
    try:
        _shutdown_for_exec()
    except Exception as exc:
        print(f"SIGHUP: clearance pool shutdown failed: {exc!r}", flush=True)
    if hasattr(signal, "pthread_sigmask"):

        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP})
    os.execv(sys.executable,
             [sys.executable, "-m", "waam_pipeline.server", *sys.argv[1:]])


def _serve(httpd: ThreadingHTTPServer, enable_reload: bool) -> None:


    if not (enable_reload and hasattr(signal, "SIGHUP")):
        httpd.serve_forever()
        return
    threading.Thread(target=httpd.serve_forever, name="waam-serve",
                     daemon=True).start()
    try:
        while not _RELOAD_REQUESTED.wait(1.0):
            pass
    except KeyboardInterrupt:
        httpd.shutdown()
        return
    _reload(httpd)


def serve(
    port: int = 8017,
    host: str = "127.0.0.1",
    show_cell: bool = True,
    token: str | None = None,
    require_token: bool = False,
    cell_profile: str = "lc50s",
    enable_reload: bool = False,
    print_token: bool = False,
) -> None:


    global _TOKENS, _SHOW_CELL, _TOKEN_GATE, _TOKEN_EXPLICIT, _TOKENS_STAMP, _HOSTED_ASSETS, _DEFAULT_CELL_PROFILE
    if enable_reload:
        _arm_reload()
    if cell_profile not in ("lc50s", "hc10"):
        raise ValueError("Cell profile: choose lc50s or hc10")
    _DEFAULT_CELL_PROFILE = cell_profile
    _SHOW_CELL = show_cell
    _HOSTED_ASSETS = True
    web_assets.enable_disk_cache(os.environ.get(
        "WAAM_ASSET_CACHE", str(Path(__file__).resolve().parents[2] / ".waam-asset-cache")))
    started = time.monotonic()
    web_assets.assets()
    print(f"[waam] display assets ready in {time.monotonic() - started:.1f} s", flush=True)
    _bead_presets()
    _TOKENS = {}
    _TOKEN_GATE = bool(token or require_token or not _is_loopback(host))
    _TOKEN_EXPLICIT = token
    _TOKENS_STAMP = None
    if _TOKEN_GATE:


        _TOKENS = load_tokens(token)
        _TOKEN_EXPLICIT = token or _read_shared_token()
        _TOKENS_STAMP = (_stamp(_tokens_file()), _stamp(_token_file()))
    oidc.enable_session_persistence(oidc._auth_config_file().with_name(".waam-sessions.sqlite3"))
    cfg = _refresh_auth()

    try:
        run_ocr.recover(SAVES_DIR)
    except Exception as exc:
        print(f"[waam] run-log scan recovery failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    httpd = _make_server(host, port)
    port = httpd.server_address[1]


    shown = _shareable_host() if host == "0.0.0.0" else host


    if not _TOKENS:
        print(f"Fred workbench: http://{shown}:{port}/", flush=True)
    else:
        print(f"Fred workbench on http://{shown}:{port} - one link per person:",
              flush=True)
        reveal = print_token or getattr(sys.stdout, "isatty", lambda: False)()
        for line in _link_lines(shown, port, _TOKENS, reveal, token):
            print(line, flush=True)
        print(f"  bound on {host} - each link is its own workspace; "
              "the token gates every route.", flush=True)
        print("  pipeline checks stay on this machine; browsers render the preview locally.",
              flush=True)
    if cfg is not None:
        if cfg.open_signin:
            posture = ("ANY account gets its own workspace and is flagged "
                       "unrecognised in the log")
        elif cfg.verify_email and cfg.allow_domains:
            posture = ("closed - a VERIFIED address at "
                       + ", ".join(cfg.allow_domains)
                       + " admits itself; nobody else can register")
        else:
            posture = "closed - only the listed users may register"


        print("", flush=True)
        print("  GIVE PEOPLE THIS ONE LINK:", flush=True)
        print(f"      {cfg.public_url.rstrip('/')}{SIGN_IN_PATH}", flush=True)
        if cfg.local:
            doors = "sign in / create an account / continue as a guest"
            print(f"      -> {doors}", flush=True)
            proof = ("email VERIFIED by a 6-digit code" if cfg.verify_email
                     else "NO email verification - addresses are self-asserted")
            print(f"  sign-in: accounts kept here, {proof} "
                  f"({len(cfg.users)} named, {len(cfg.blocked)} blocked)",
                  flush=True)
        else:
            print(f"      -> a page with one button: 'Sign in with {cfg.label}'",
                  flush=True)
            print(f"  sign-in: {cfg.label} ({len(cfg.users)} named, "
                  f"{len(cfg.blocked)} blocked)", flush=True)
        print(f"  posture: {posture}. Review with "
              "`python -m waam_pipeline.whos_on`.", flush=True)
    else:


        print("  sign-in: off (no .waam-auth.json). /auth/login does not "
              "exist; links are the only credential.", flush=True)
        print("  to add it: `python -m waam_pipeline.authcheck --setup` "
              "prints the registration steps", flush=True)
        print("             with this cell's redirect URI already filled in.",
              flush=True)
    from . import human_log_compat, log_report_worker, observation_worker, run_trash
    reports_stop = log_report_worker.start(SAVES_DIR, key_path=RUN_PACKET_KEY) if human_log_compat.enabled() else None
    observations_stop = observation_worker.start(SAVES_DIR)
    trash_stop = run_trash.start(SAVES_DIR)
    try:
        _serve(httpd, enable_reload)
    finally:
        observations_stop.set()
        trash_stop.set()
        if reports_stop is not None:
            reports_stop.set()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(prog="waam_pipeline.server")
    ap.add_argument("--port", type=int, default=8017)
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address; 0.0.0.0 exposes it (a token is then required)")
    ap.add_argument("--no-cell", action="store_true",
                    help="skip the cell + arm layer (faster, empty-space checks)")
    ap.add_argument("--cell-profile", choices=("lc50s", "hc10"), default="lc50s",
                    help="initial cell; hc10 is the AW-HC geometry reference")
    ap.add_argument("--token", default=None,
                    help="shared token (default: $WAAM_TOKEN, else persisted .waam-token; "
                         "a .waam-tokens.json roster adds per-person links)")
    ap.add_argument("--require-token", action="store_true",
                    help="enforce the token even on a loopback bind (use behind a tunnel)")
    ap.add_argument("--print-token", action="store_true",
                    help="print the ?k= links even when stdout is not a terminal (e.g. the journal)")
    a = ap.parse_args()
    serve(a.port, a.host, show_cell=not a.no_cell,
          token=a.token, require_token=a.require_token, cell_profile=a.cell_profile,
          enable_reload=True, print_token=a.print_token)
