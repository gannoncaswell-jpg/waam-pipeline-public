from __future__ import annotations

import argparse
import copy
import hashlib
from pathlib import Path
import sys
import json

from . import interpass_camera, runs
from .job_archive import safe_read

DEFAULT_VOID_REASON = "Typed observation voided during camera backfill; original retained"
BACKUP_DETAIL = "pre-camera-backfill-run"
_SUPERSEDED = "Superseded by the selected camera capture; original retained"
_CAMERA_FIELDS = ("case", "range_case", "emissivity", "serial", "image", "raw_image",
                  "frame_sha", "settings_hash", "ir_format", "image_status", "image_note", "run_key", "arc_off_at",
                  "plus_minus_c", "calibration", "raw_max_c")

_NOT_PROVENANCE = ("image", "raw_image")
_IDENTITY = ("at", "value_c", "source", "frame_sha", "settings_hash", "ir_format",
             "run_key", "cell_run_id", "case", "range_case", "emissivity", "serial", "arc_off_at", "plus_minus_c",
             "calibration", "raw_max_c")


def _has_camera_temp(temperatures: list[dict], cycle: int, stage: str) -> dict | None:
    return next((item for item in reversed(temperatures)
                 if item.get("cycle") == cycle and item.get("stage") == stage
                 and item.get("source") in ("camera", "estimate") and not item.get("voided")), None)


def _provenance(reading: dict) -> dict:
    if interpass_camera._moment(reading.get("at")) is None:
        raise ValueError("camera reading requires its actual timezone-aware capture time")
    item = {"at": reading["at"], "unit": "C",
            **{key: reading[key] for key in _CAMERA_FIELDS if key not in _NOT_PROVENANCE
               and reading.get(key) is not None},
            "source": reading.get("source") or "camera"}
    cell_run_id = reading.get("cell_run_id", reading.get("run_id"))
    if cell_run_id is not None:
        item["cell_run_id"] = cell_run_id
    return runs._reading_provenance(item)


def _temperature(reading: dict, cycle: int, stage: str) -> dict:
    metadata = _provenance(reading)
    metadata.pop("at")
    metadata.pop("unit")
    metadata.pop("plus_minus_c", None)
    return runs.temperature_item(
        value=reading["value_c"], unit="C", stage=stage, cycle=cycle, now=reading["at"],
        note=reading.get("note") or (f"FLIR A325sc max at line {reading['line']}"
                                     if reading.get("line") is not None else "FLIR A325sc max"),
        image=reading.get("image"), raw_image=reading.get("raw_image"),
        plus_minus_c=reading.get("plus_minus_c"), **metadata,
    )


def _prepare_reading(saves: Path, workspace: str, record: dict, reading: dict,
                     cycle: int, layer: int, which: str) -> None:

    _provenance(reading)
    reading.pop("image", None)
    reading.pop("raw_image", None)
    if reading.get("raw16_png") is None and reading.get("frame_sha"):

        for item in record.get("files", []):
            if item.get("sha256") != reading["frame_sha"]:
                continue
            try:
                body = safe_read(runs._folder(saves, workspace, record["run"]) / item["name"], runs.MAX_FILE_BYTES)
            except (OSError, ValueError):
                continue
            if hashlib.sha256(body).hexdigest() == reading["frame_sha"]:
                reading["raw16_png"] = body
                break
    reason = interpass_camera.image_availability(reading)
    reading["image_status"] = "unavailable" if reason else "available"
    if reason:
        reading["image_note"] = reason[:200]
        return
    reading.pop("image_note", None)
    raw, annotated = interpass_camera.render_reading_images(reading, cycle=cycle, layer=layer, which=which)
    source = "estimate" if reading.get("source") == "estimate" else "camera"
    for key, tail, body in (("raw_image", "raw16", raw), ("image", "thermal", annotated)):
        detail = f"C{cycle:02d}-L{layer}-{which}-{source}-{tail}"
        name = interpass_camera._matching_attachment(saves, workspace, record, detail, body)
        if name:
            reading[key] = name


def _convert_row(row: dict) -> dict:
    result = copy.deepcopy(row)
    result.pop("provenance", None)
    if result.get("unit") == "F":
        if result.get("pre_weld") is not None:
            result["pre_weld"] = (result["pre_weld"] - 32) * 5 / 9
        result["readings"] = {key: (value - 32) * 5 / 9 for key, value in result.get("readings", {}).items()}
    result["unit"] = "C"
    for metadata in (result.get("pre_weld_provenance"), *(result.get("reading_provenance") or {}).values()):
        if metadata is not None:
            metadata["unit"] = "C"
    return result


def _plan(record: dict, extracted: dict[int, dict], now, *, estimates_only=False) -> tuple[dict, dict]:

    planned = copy.deepcopy(record)
    temperatures = planned.setdefault("temperatures", [])
    counts = {"voided": 0, "added": 0, "layer_rows": 0}
    replaced_rows = []
    for item in temperatures:
        if not estimates_only and item.get("source") not in ("camera", "estimate") and not item.get("voided"):
            item.update(voided=True, void_reason=DEFAULT_VOID_REASON)
            counts["voided"] += 1
    previous_after = None
    for cycle in sorted(planned.get("cycles", []), key=lambda row: row["cycle"]):
        number = int(cycle["cycle"])
        ext = extracted[number]
        last_layer = int((cycle.get("layers") or [number - 1])[-1])
        have_selected = bool(ext.get("t_before") or ext.get("t_after") or ext.get("timed") or ext.get("cooling"))
        selected_after = None
        for key, stage in (("t_before", "before-interpass"), ("t_after", "after-interpass")):
            reading = ext.get(key)
            if estimates_only:
                existing_stage = [t for t in temperatures if t.get("cycle") == number
                                  and t.get("stage") == stage and not t.get("voided")]
                if (any(t.get("source") != "estimate" for t in existing_stage)
                        or cycle.get(key) and cycle[key].get("source") != "estimate"):
                    continue
                if reading and reading.get("source") != "estimate":
                    reading = None
            active = [item for item in temperatures if item.get("cycle") == number and item.get("stage") == stage
                      and item.get("source") in ("camera", "estimate") and not item.get("voided")]
            new = _temperature(reading, number, stage) if reading else None
            same = next((item for item in active if new is not None
                         and all(item.get(field) == new.get(field) for field in _IDENTITY)), None)
            for old in active:
                if old is not same and (new is not None or have_selected or estimates_only):
                    old.update(voided=True, void_reason=_SUPERSEDED if new else "No calibrated reading; original estimate retained")
                    counts["voided"] += 1
            if new is not None:
                if same is None:
                    temperatures.append(new)
                    counts["added"] += 1
                    chosen = new
                else:

                    for field in (*_CAMERA_FIELDS, "cell_run_id", "voided", "void_reason"):
                        same.pop(field, None)
                    same.update(new)
                    chosen = same
                cycle[key] = chosen
            else:
                chosen = _has_camera_temp(temperatures, number, stage)
                if chosen is not None:
                    cycle[key] = chosen
                elif cycle.get(key) is not None:
                    cycle[key] = None
            if key == "t_after":
                selected_after = chosen
        combined = ext.get("cooling", {})
        if not estimates_only:
            cycle["camera_cooling"] = interpass_camera.compact_readings(combined)
            cycle["camera_timed"] = interpass_camera.compact_readings(ext.get("timed", {}))
            hold = interpass_camera.compact_hold(ext.get("hold"))
            if hold is not None:

                cycle["camera_hold"] = hold
        existing = runs.camera_layer_row(planned, last_layer)
        if estimates_only:
            prior_sources = (existing or {}).get("reading_provenance") or {}
            combined = {second: r for second, r in combined.items() if r.get("source") == "estimate"
                        and ((existing or {}).get("readings", {}).get(second) is None
                             or prior_sources.get(second, {}).get("source",
                                 (existing or {}).get("readings_source")) == "estimate")}
            if existing and existing.get("readings_basis") != "arc_off":
                combined = {}
        retired = runs.superseded_camera_marks(
            existing or {}, combined, scalar_readings=(ext.get("t_before"), ext.get("t_after")),
            recording_keys=ext.get("recording_keys", ()))
        combined = runs.writable_camera_marks(existing or {}, combined)
        if estimates_only:
            retired = frozenset(second for second in (existing or {}).get("readings", {})
                if second not in combined and prior_sources.get(second, {}).get("source",
                    (existing or {}).get("readings_source")) == "estimate")
        update_pre = previous_after is not None and (existing is None or existing.get("pre_weld") is None
                                                     or existing.get("pre_weld_source") in ("camera", "estimate"))
        if estimates_only and existing and existing.get("pre_weld_source") != "estimate":
            update_pre = False
        retire_pre = estimates_only and existing and existing.get("pre_weld_source") == "estimate" and not previous_after
        if combined or retired or update_pre or retire_pre:
            base = existing or {"layer": last_layer, "pass": 1, "pass_base": 1,
                                "unit": "C", "pre_weld": None, "readings": {}, "note": ""}
            row = copy.deepcopy(base) if estimates_only else _convert_row(base)
            def display_value(reading, unit=row.get("unit")):
                value = reading["value_c"]
                return value * 9 / 5 + 32 if unit == "F" else value
            if retire_pre:
                row["pre_weld"] = None
                for field in ("pre_weld_source", "pre_weld_provenance", "pre_weld_image"):
                    row.pop(field, None)
            if combined or retired:
                if combined and not estimates_only and (not existing or existing.get("readings_basis") != "arc_off"):
                    row["readings"] = {}
                    row.pop("reading_images", None)
                    row.pop("reading_provenance", None)
                    row.pop("readings_source", None)
                if combined:
                    row["readings_basis"] = "arc_off"
                images = dict(row.get("reading_images") or {})
                provenance = dict(row.get("reading_provenance") or {})
                for second in retired:
                    row["readings"].pop(second, None)
                    images.pop(second, None)
                    provenance.pop(second, None)
                for second, reading in combined.items():
                    second = str(second)
                    row["readings"][second] = display_value(reading)
                    provenance[second] = _provenance(reading)
                    if reading.get("image"):
                        images[second] = reading["image"]
                    else:
                        images.pop(second, None)
                row["reading_images"], row["reading_provenance"] = images, provenance
                sources = {provenance[key].get("source") for key in row["readings"] if key in provenance}
                if len(provenance) == len(row["readings"]) and len(sources) == 1:
                    row["readings_source"] = next(iter(sources))
                else:
                    row.pop("readings_source", None)
            if update_pre:
                row.update(pre_weld=display_value(previous_after), pre_weld_source=previous_after.get("source") or "camera",
                           pre_weld_at=previous_after["at"], pre_weld_provenance=_provenance(previous_after))
                if previous_after.get("image"):
                    row["pre_weld_image"] = previous_after["image"]
                else:
                    row.pop("pre_weld_image", None)
            item = runs.layer_item(row, now=now)
            old_values = {key: value for key, value in (existing or {}).items() if key not in ("at", "provenance")}
            new_values = {key: value for key, value in item.items() if key != "at"}
            if old_values != new_values:
                if existing is not None:
                    replaced_rows.append(copy.deepcopy(existing))
                runs._upsert_layer(planned.setdefault("layer_log", []), item)
                counts["layer_rows"] += 1
        previous_after = selected_after
    counts["replaced_rows"] = replaced_rows
    return planned, counts


def _changed(original: dict, planned: dict) -> bool:
    return any(original.get(key, []) != planned.get(key, []) for key in ("temperatures", "cycles", "layer_log"))


def backfill_run(saves: Path, workspace: str, run_id: str, *, frames: list[dict] | None = None,
                 cooling: list[dict] | None = None, actor: str = "workbench", allow_estimate: bool = False,
                 dry_run: bool = False, now=None, estimates_only=False) -> dict:

    runs._workspace(workspace)
    runs._run_id(run_id)
    runs._text(actor, "audit actor", 320)
    with runs._lock(workspace, saves):
        record, folder = runs._open(saves, workspace, run_id)
        path = folder / f"{run_id}_run.json"
        original = safe_read(path, runs.MAX_FILE_BYTES)
        moment = runs._now(now)
        extracted, attachments, diagnostics = {}, [], {}
        for cycle in record.get("cycles", []):
            number = int(cycle["cycle"])
            layer = int((cycle.get("layers") or [number - 1])[-1])
            ext = interpass_camera.extract_cycle_camera_readings(
                saves, workspace, record, cycle, frames=frames, cooling=cooling,
                attach_images=False, allow_estimate=allow_estimate, read_only=True, now=moment)
            extracted[number] = ext
            diagnostics[str(number)] = dict(ext.get("diagnostics") or {})
            for reading, which in interpass_camera.cycle_image_targets(ext):
                if reading is None or estimates_only and reading.get("source") != "estimate":
                    continue
                _prepare_reading(saves, workspace, record, reading, number, layer, which)
                attachments.append((reading, number, layer, which))
                if reading.get("image_status") == "unavailable":
                    diagnostics[str(number)][which + "_image"] = reading["image_note"]
        planned, counts = _plan(record, extracted, moment, estimates_only=estimates_only)
        would_change = _changed(record, planned)
        result = {"run": run_id, "changed": False, "dry_run": dry_run, "would_change": would_change,
                  "backup": None, "backup_file": None, "voided": 0, "added": 0,
                  "planned": {key: value for key, value in counts.items() if key != "replaced_rows"},
                  "diagnostics": diagnostics}
        if dry_run or not would_change:
            return result

        backup = runs.add_file(saves, workspace, kind="ATTACH", body=original, detail=BACKUP_DETAIL,
                               ext="json", source="workbench", now=moment, run=run_id)
        if not backup:
            raise RuntimeError("Camera backfill refused: the required backup could not be saved")
        for reading, number, layer, which in attachments:
            raw, annotated = interpass_camera.attach_reading_images(
                saves, workspace, reading, cycle=number, layer=layer, which=which, now=moment, run=run_id)
            if reading.get("image_status") == "available" and (not raw or not annotated):
                raise RuntimeError("Camera backfill refused: a required camera attachment could not be saved")
        planned, counts = _plan(record, extracted, moment, estimates_only=estimates_only)
        latest, _folder = runs._open(saves, workspace, run_id)
        if _changed(record, latest):
            raise RuntimeError("Camera backfill refused: run observations changed while evidence was staged; retry")
        for key in ("temperatures", "cycles", "layer_log"):
            latest[key] = planned.get(key, [])
        runs._audit(latest, actor, "temperatures-from-camera", moment,
                    {**counts, "backup": backup, "diagnostics": diagnostics})
        runs._save(saves, workspace, latest, folder)
        result.update(changed=True, backup=str(folder / backup), backup_file=backup,
                      voided=counts["voided"], added=counts["added"])
        return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Backfill an open run's temperatures from actual FLIR camera evidence.")
    parser.add_argument("workspace", help="Workspace folder name")
    parser.add_argument("run", help="Run ID (YYYY-MM-DD_PART_rNN)")
    parser.add_argument("--saves", type=Path, default=Path(__file__).resolve().parents[2] / "saves")
    parser.add_argument("--actor", default="workbench", help="Audit actor identity")
    parser.add_argument("--allow-estimate", action="store_true")
    parser.add_argument("--calibrated-only", action="store_true",
                        help="refresh estimates using accepted calibration; preserve measured/manual values")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing files or catalogs")
    args = parser.parse_args(argv)
    try:
        result = backfill_run(args.saves, args.workspace, args.run, actor=args.actor,
                              allow_estimate=args.allow_estimate or args.calibrated_only,
                              estimates_only=args.calibrated_only, dry_run=args.dry_run)
        print(json.dumps(result, allow_nan=False))
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
