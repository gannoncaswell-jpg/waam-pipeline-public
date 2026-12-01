from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path

from . import interpass_camera, run_camera_backfill as camera, runs
from .job_archive import safe_read


def plan(record, extracted, now=None):

    extracted = copy.deepcopy(extracted)
    voided = {item["frame_sha"] for item in record.get("temperatures", [])
              if item.get("voided") and item.get("frame_sha")}
    for value in extracted.values():
        for key in ("t_before", "t_after"):
            if ((value.get(key) or {}).get("source") != "camera"
                    or (value.get(key) or {}).get("frame_sha") in voided):
                value[key] = None
        for key in ("timed", "cooling"):
            value[key] = {second: reading for second, reading in value.get(key, {}).items()
                          if reading.get("source") == "camera" and reading.get("frame_sha") not in voided}
        if value.get("hold"):
            value["hold"] = {**value["hold"], **{
                key: None for key in ("entry", "exit") if (value["hold"].get(key) or {}).get("source") != "camera"
                or value["hold"][key].get("frame_sha") in voided}}
    blank = copy.deepcopy(record)
    blank.update(temperatures=[], layer_log=[])
    for cycle in blank.get("cycles", []):
        cycle.pop("t_before", None)
        cycle.pop("t_after", None)
    generated, _ = camera._plan(blank, extracted, runs._now(now))
    result = copy.deepcopy(record)
    counts = {"temperatures": 0, "cycle_readings": 0, "layer_rows": 0, "camera_evidence": 0}
    temperatures = result.setdefault("temperatures", [])
    def retained(item):
        matching = [old for old in temperatures if old.get("cycle") == item.get("cycle")
                    and old.get("stage") == item.get("stage")]
        return (any(not old.get("voided") for old in matching)
                or any(old.get("frame_sha") and old.get("frame_sha") == item.get("frame_sha") for old in matching))
    cycles = {cycle["cycle"]: cycle for cycle in result.get("cycles", [])}
    for source in generated.get("cycles", []):
        cycle = cycles[source["cycle"]]
        for key in ("camera_cooling", "camera_timed"):
            for mark, reading in source.get(key, {}).items():
                if mark not in cycle.get(key, {}):
                    cycle.setdefault(key, {})[mark] = copy.deepcopy(reading)
                    counts["camera_evidence"] += 1
        hold = source.get("camera_hold")
        if hold is not None:

            filed = cycle.get("camera_hold")
            if not isinstance(filed, dict):
                cycle["camera_hold"] = copy.deepcopy(hold)
                counts["camera_evidence"] += 1
            else:
                for key in ("entry", "exit"):
                    if filed.get(key) is None and hold.get(key) is not None:
                        filed[key] = copy.deepcopy(hold[key])
                        counts["camera_evidence"] += 1
        for key in ("t_before", "t_after"):
            reading = source.get(key)
            if cycle.get(key) is None and reading is not None and not retained(reading):
                cycle[key] = copy.deepcopy(reading)
                counts["cycle_readings"] += 1
    for item in generated.get("temperatures", []):

        if retained(item):
            continue
        temperatures.append(copy.deepcopy(item))
        counts["temperatures"] += 1
    rows = result.setdefault("layer_log", [])
    for source in generated.get("layer_log", []):
        candidates = [row for row in rows if row.get("layer") == source["layer"]
                      and row.get("pass") in (None, source.get("pass"))]
        if len(candidates) > 1:
            continue
        if not candidates:
            rows.append(copy.deepcopy(source)); counts["layer_rows"] += 1
            continue
        row = candidates[0]
        before = copy.deepcopy(row)
        def display(value, unit=row.get("unit")):
            return value * 9 / 5 + 32 if unit == "F" else value
        if row.get("pre_weld") is None and source.get("pre_weld") is not None:
            row["pre_weld"] = display(source["pre_weld"])
            for key in ("pre_weld_source", "pre_weld_at", "pre_weld_provenance", "pre_weld_image"):
                if key in source:
                    row[key] = copy.deepcopy(source[key])
            if row.get("pre_weld_provenance"):
                row["pre_weld_provenance"]["unit"] = row.get("unit", "C")

        if not row.get("readings") or row.get("readings_basis") == source.get("readings_basis"):
            for second, value in source.get("readings", {}).items():
                if second in row.setdefault("readings", {}):
                    continue
                row["readings"][second] = display(value)
                row["readings_basis"] = source["readings_basis"]
                for key in ("reading_provenance", "reading_images"):
                    if second in source.get(key, {}):
                        row.setdefault(key, {})[second] = copy.deepcopy(source[key][second])
                        if key == "reading_provenance":
                            row[key][second]["unit"] = row.get("unit", "C")

            if before.get("readings_source") not in (None, "camera"):
                row.pop("readings_source", None)
        if row != before:
            counts["layer_rows"] += 1
    return {key: result.get(key, []) for key in ("cycles", "temperatures", "layer_log")}, counts


def collect(root, workspace, record, *, frames=None, cooling=None, now=None, imported_only=False):

    extracted, diagnostics = {}, {}
    for cycle in record.get("cycles", []):
        number = cycle["cycle"]
        if imported_only and cycle.get("status") not in ("imported", "applied"):
            extracted[number] = {"t_before": None, "t_after": None, "timed": {}, "cooling": {}}
            continue
        value = interpass_camera.extract_cycle_camera_readings(root, workspace, record, cycle,
            frames=frames, cooling=cooling, attach_images=False, read_only=True, allow_estimate=False, now=now)
        extracted[number] = value
        diagnostics[str(number)] = value.get("diagnostics") or {}
    observations, counts = plan(record, extracted, now)
    return {"observations": observations, "counts": counts, "diagnostics": diagnostics}, extracted


def repair(root, workspace, run_id, *, actor, revision=None, admin=False, dry_run=True, now=None,
           imported_only=False):


    from . import record_store as records, run_history, run_log_store, run_transactions
    root = Path(root)
    actor = run_log_store._actor(actor)
    with runs._lock(workspace, root):
        original, source_sha = run_log_store._read(root, workspace, run_id)
        source_body = safe_read(runs._folder(root, workspace, run_id) / (run_id + "_run.json"), runs.MAX_FILE_BYTES)
        if hashlib.sha256(source_body).hexdigest() != source_sha:
            raise records.Conflict("Run changed during its recovery read; audit it again.")
    if not run_log_store._can_manage(original, actor, admin):
        raise run_log_store.ManageRefused("Only the run owner or an administrator can recover observations.")
    if revision is not None and source_sha != revision:
        raise records.Conflict("Run changed since its recovery audit; audit it again.")
    amendment = run_history.history(root, workspace, run_id, actor)
    record, _ = run_history.project(original, source_sha, amendment)
    report, extracted = collect(root, workspace, record, now=now, imported_only=imported_only)
    result = {"run": run_id, "source_sha256": source_sha, "dry_run": dry_run, "changed": False,
              "counts": report["counts"], "diagnostics": report["diagnostics"]}
    if dry_run or not any(report["counts"].values()):
        return result
    moment = runs._now(now)
    pending = []
    for cycle in record.get("cycles", []):
        number, layer = interpass_camera._cycle_numbers(cycle)
        for reading, which in interpass_camera.cycle_image_targets(extracted[number]):
            camera._prepare_reading(root, workspace, record, reading, number, layer, which)
            reason, raw, annotated = interpass_camera.prepare_reading_images(reading, cycle=number, layer=layer, which=which)
            if reason:
                continue
            for key, body in (("raw_image", raw), ("image", annotated)):
                if reading.get(key):
                    continue
                digest = hashlib.sha256(body).hexdigest()
                filename = run_id + "_999_ATTACH_recovered-" + digest[:24] + ".png"
                reading[key] = filename
                pending.append((filename, body))
    prepared, _ = plan(record, extracted, moment)
    def referenced(value):
        if isinstance(value, dict):
            return set().union(*(referenced(item) for item in value.values()))
        if isinstance(value, list):
            return set().union(*(referenced(item) for item in value))
        return {value} if isinstance(value, str) else set()
    used = referenced(prepared)
    pending = list(dict(pending).items())
    pending = [(filename, body) for filename, body in pending if filename in used]
    if record["status"] == "finished":

        if amendment is None:
            detail = run_history.change(root, actor, run_id, revision=source_sha, history_revision=None,
                operation_id=records.new_id("operation"), action="recover-observations", admin=admin,
                observations={key: record.get(key, []) for key in run_history.OBSERVATIONS},
                reason="Prepared missing-only recovery; original sealed bytes retained.")
            history_sha = detail["lifecycle"]["history_revision"]
        else:
            history_sha = amendment.sha256
        store = run_history.store_for(root, workspace, actor)
        ref = records.Ref(workspace, "run-history", run_id)
        assets = store.preserve_assets(actor, ref, [(body, "image/png", filename) for filename, body in pending])
        attachments = list(amendment.record["data"]["assets"]) if amendment else []
        names = {item["file"]["name"] for item in attachments}
        for (filename, body), asset in zip(pending, assets):
            if filename not in names:
                attachments.append({"file": {"name": filename, "kind": "ATTACH", "bytes": len(body),
                    "sha256": asset["sha256"], "added_at": moment.isoformat(), "source": "workbench"}, "asset": asset})
                names.add(filename)
        observations, _ = plan(record, extracted, moment)
        detail = run_history.change(root, actor, run_id, revision=source_sha, history_revision=history_sha,
            operation_id=records.new_id("operation"), action="recover-observations", admin=admin,
            observations=observations, assets=attachments,
            reason="Filled missing observations from actual archived camera captures; retained every original value.")
        result["history_revision"] = detail["lifecycle"]["history_revision"]
    else:
        def compute(staged):
            folder = runs._folder(staged, workspace, run_id)
            backup = runs.add_file(staged, workspace, kind="ATTACH", body=source_body,
                detail="pre-missing-observation-recovery", ext="json", source="workbench", run=run_id, now=moment)
            if not backup:
                raise RuntimeError("Recovery requires its original-record backup.")
            for filename, body in pending:

                filed = runs.add_file(staged, workspace, kind="ATTACH", body=body,
                    detail="recovered-" + hashlib.sha256(body).hexdigest()[:24], ext="png",
                    source="workbench", run=run_id, now=moment)
                if not filed:
                    raise RuntimeError("Recovery requires its captured image attachment.")
                for value in extracted.values():
                    for reading, _which in interpass_camera.cycle_image_targets(value):
                        for key in ("image", "raw_image"):
                            if reading.get(key) == filename:
                                reading[key] = filed
            observations, _ = plan(record, extracted, moment)
            latest, _ = runs._open(staged, workspace, run_id)
            latest.update(observations)
            for cycle in latest.get("cycles", []):
                runs.sync_cycle_entries(latest, cycle)
            runs._audit(latest, actor, "recover-observations", moment,
                {"source_sha256": source_sha, "counts": report["counts"], "backup": backup})
            runs._save(staged, workspace, latest, folder)

        with run_log_store._CATALOG_LOCK:
            with run_log_store._entry_scope(root, workspace, actor, run_id):
                run_log_store._editable_revision(root, workspace, run_id, actor, admin, source_sha, "setup")
                run_transactions.apply(root, workspace, run_id, compute)
            run_log_store._refresh_after_write(root)
    result["changed"] = True
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Missing-only recovery from the selected cycle's recorded camera evidence.\n\nNo manual value, voided observation, existing cooling time basis or sealed file\nis rewritten. The planner is pure; collection reads only archived jobs and the\ncell store. An absent capture stays absent (estimates are never requested).\n")
    parser.add_argument("workspace")
    parser.add_argument("run")
    parser.add_argument("--saves", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--revision", help="Require the original-record SHA from the audit")
    parser.add_argument("--apply", action="store_true", help="Apply the audited additions (default: dry run)")
    args = parser.parse_args(argv)
    result = repair(args.saves, args.workspace, args.run, actor=args.actor,
                    revision=args.revision, dry_run=not args.apply)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
