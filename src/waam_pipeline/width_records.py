from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path

from . import record_store as records, run_history, run_log_store, runs, width_evidence as evidence
from . import width_measurement

COLLECTIONS = ("width_plans", "width_calibrations", "width_observations")


def _json(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def validate_collections(record):

    for key in COLLECTIONS:
        rows = record.get(key, [])
        if type(rows) is not list or len(rows) > runs.MAX_FILES:
            raise ValueError("Invalid width record collection")
        seen = set()
        for row in rows:
            if type(row) is not dict:
                raise ValueError("Invalid width record")
            evidence._sha(row.get("id"))
            if row["id"] in seen:
                raise ValueError("Duplicate width record identity")
            seen.add(row["id"])
            source = row.get("source")
            if type(source) is not dict or set(source) != {"file", "sha256"}:
                raise ValueError("Width record needs its retained source")
            evidence._sha(source["sha256"])
            evidence._text(source["file"], "source filename")
            if key != "width_calibrations":
                if type(row.get("cycle")) is not int or row["cycle"] < 1:
                    raise ValueError("Invalid width cycle")
                if type(row.get("layer")) is not int or row["layer"] < 0:
                    raise ValueError("Invalid width layer")
                evidence._sha(row.get("plan_sha256"))
                evidence._text(row.get("job_name"), "job name")
                evidence._when(row.get("recorded_at"))
                evidence._text(row.get("recorded_by"), "recorder")
            if key == "width_observations":
                if row.get("review_only") is not True or row.get("physically_qualified") is not False:
                    raise ValueError("Wire width remains experimental until physical qualification")
                evidence._text(row.get("execution_id"), "execution identity")
                if type(row.get("readings")) is not list or not 1 <= len(row["readings"]) <= width_measurement.MAX_PAIRS:
                    raise ValueError("Invalid width station readings")
                if row.get("voided") is not None:
                    voided = row["voided"]
                    if type(voided) is not dict or set(voided) != {"at", "by", "reason"}:
                        raise ValueError("Invalid width void record")
                    evidence._when(voided["at"])
                    evidence._text(voided["by"], "voiding operator")
                    runs._text(voided["reason"], "void reason", 1000)
            elif key == "width_calibrations":
                evidence._when(row.get("accepted_at"))
                evidence._text(row.get("accepted_by"), "calibration acceptance")


def _load(root, actor, run_id, *, revision, history_revision, admin):
    actor = run_log_store._actor(actor)
    workspace = run_log_store._locate(root, run_id)
    with runs._lock(workspace, root):
        original, actual = run_log_store._read(root, workspace, run_id)
    if not run_log_store._can_manage(original, actor, admin):
        raise run_log_store.ManageRefused("Only the run owner or an administrator can record wire width.")
    amendment = run_history.history(root, workspace, run_id, actor)
    projected, _ = run_history.project(original, actual, amendment)
    if run_history.hidden(root, projected, amendment):
        raise records.Conflict("Restore this run before recording width evidence.")
    if actual != revision or (amendment.sha256 if amendment else None) != history_revision:
        raise records.Conflict("This run or its history changed. Reload before recording width.")
    validate_collections(projected)
    return workspace, projected, amendment


def _source_bytes(root, actor, record, descriptor):
    source = descriptor["source"]
    files = [item for item in record.get("files", []) if item.get("name") == source["file"]]
    if len(files) != 1 or files[0].get("sha256") != source["sha256"]:
        raise records.RecoveryRequired("Width source is not uniquely retained by this run.")
    body, _, _ = run_log_store.read_run_file(root, actor, record["run"], source["file"])
    if evidence.digest(body) != source["sha256"] or len(body) != files[0]["bytes"]:
        raise records.RecoveryRequired("Width source failed its integrity check.")
    return body


def _source(root, actor, record, descriptor):
    return json.loads(_source_bytes(root, actor, record, descriptor))


def read_file(root, actor, run_id, filename):

    actor = run_log_store._actor(actor)
    workspace = run_log_store._locate(root, run_id)
    with runs._lock(workspace, root):
        original, revision = run_log_store._read(root, workspace, run_id)
    amendment = run_history.history(root, workspace, run_id, actor)
    record, _ = run_history.project(original, revision, amendment)
    if run_history.hidden(root, record, amendment):
        raise FileNotFoundError("Restore this run to read its width evidence.")
    descriptors = [row for key in COLLECTIONS for row in record.get(key, []) if row["source"]["file"] == filename]
    if not descriptors:
        raise FileNotFoundError("Retained width source not found.")
    return _source_bytes(root, actor, record, descriptors[0])


def _find(record, collection, identity):
    matches = [row for row in record.get(collection, []) if row["id"] == identity]
    if len(matches) != 1:
        raise ValueError("Select a retained width record belonging to this run.")
    return matches[0]


def _cycle(record, plan):
    if plan["run_id"] != record["run"]:
        raise ValueError("Width plan belongs to another run.")
    found = [row for row in record.get("cycles", []) if row.get("cycle") == plan["cycle"]]
    layers = found[0].get("layers") if len(found) == 1 else None
    if (not isinstance(layers, list) or len(layers) != 2
            or any(type(n) is not int for n in layers) or layers[0] > layers[1]
            or any(station["layer"] != layers[1] for station in plan["stations"])):
        raise ValueError("Width plan must survey the last deposited layer of an existing cycle.")
    return layers[1]


def _save(root, actor, record, amendment, *, revision, collection, row, body, admin, reason, now):

    from . import run_transactions
    workspace, run_id = record["workspace"], record["run"]
    updated = copy.deepcopy(record)
    rows = updated.setdefault(collection, [])
    existing = next((old for old in rows if old["id"] == row["id"]), None)
    if existing is not None:
        if body is not None:
            if existing["source"]["sha256"] != evidence.digest(body):
                raise records.Conflict("Width identity already has different evidence.")
            return run_log_store.get_run(root, actor, run_id, admin=admin)
        rows[rows.index(existing)] = copy.deepcopy(row)
    else:
        rows.append(copy.deepcopy(row))
    if len(rows) > runs.MAX_FILES:
        raise ValueError("Width record count exceeds this run's limit.")
    target = next(item for item in rows if item["id"] == row["id"])
    moment = runs._now(now)
    if body is not None and len(body) > runs.MAX_FILE_BYTES:
        raise ValueError("Width evidence exceeds the per-file limit.")
    if record["status"] == "finished":
        if body is not None:
            archive_bytes, archive_count = runs._usage(runs._folder(root, workspace, run_id))
            retained = amendment.record["data"]["assets"] if amendment else []
            if (archive_count + len(retained) + 1 > runs.MAX_FILES
                    or archive_bytes + sum(item["file"]["bytes"] for item in retained) + len(body) > runs.MAX_RUN_BYTES):
                raise ValueError("Width evidence exceeds this run's file or byte limit.")
        history_sha = amendment.sha256 if amendment else None
        if amendment is None:
            detail = run_history.change(root, actor, run_id, revision=revision, history_revision=None,
                operation_id=records.new_id("operation"), action="record-width", admin=admin,
                observations={key: copy.deepcopy(record.get(key, [])) for key in run_history.OBSERVATIONS},
                reason="Prepared a separate width amendment; retained the sealed original.")
            history_sha = detail["lifecycle"]["history_revision"]
        attachments = copy.deepcopy(amendment.record["data"]["assets"]) if amendment else []
        if body is not None:
            name = run_id + "_999_ATTACH_width-" + evidence.digest(body)[:32] + ".json"
            store = run_history.store_for(root, workspace, actor)
            asset = store.preserve_assets(actor, records.Ref(workspace, "run-history", run_id),
                [(body, "application/json", name)])[0]
            target["source"] = {"file": name, "sha256": evidence.digest(body)}
            if not any(item["file"]["name"] == name for item in attachments):
                attachments.append({"file": {"name": name, "kind": "ATTACH", "bytes": len(body),
                    "sha256": evidence.digest(body), "added_at": moment.isoformat(), "source": "workbench"},
                    "asset": asset})
        validate_collections(updated)
        observations = {key: copy.deepcopy(updated.get(key, []))
                        for key in run_history.OBSERVATIONS | set(COLLECTIONS)}
        return run_history.change(root, actor, run_id, revision=revision, history_revision=history_sha,
            operation_id=records.new_id("operation"), action="record-width", admin=admin,
            observations=observations, assets=attachments, reason=reason)

    def compute(staged):
        if body is not None:
            name = runs.add_file(staged, workspace, kind="ATTACH", body=body, ext="json", source="workbench",
                detail="width-" + evidence.digest(body)[:24], run=run_id, now=moment)
            if not name:
                raise RuntimeError("Width evidence was not retained.")
            target["source"] = {"file": name, "sha256": evidence.digest(body)}
        validate_collections(updated)
        latest, folder = runs._open(staged, workspace, run_id)
        latest[collection] = updated[collection]
        runs._audit(latest, actor, "record-width", moment, {"id": row["id"], "reason": reason})
        runs._save(staged, workspace, latest, folder)

    with run_log_store._entry_scope(root, workspace, actor, run_id):
        run_log_store._editable_revision(root, workspace, run_id, actor, admin, revision, "setup")
        run_transactions.apply(root, workspace, run_id, compute)
    run_log_store._refresh_after_write(root)
    return run_log_store.get_run(root, actor, run_id, admin=admin)


def file_plan(root, actor, run_id, manifest, job, *, revision, history_revision=None, admin=False, now=None):

    actor = run_log_store._actor(actor)
    with run_log_store._CATALOG_LOCK:
        _, record, amendment = _load(root, actor, run_id, revision=revision, history_revision=history_revision, admin=admin)
        checked = evidence.bind_job(manifest.get("plan"), job)
        if evidence.digest(checked) != evidence.digest(manifest):
            raise ValueError("Width plan and emitted job do not match.")
        plan = checked["plan"]
        layer = _cycle(record, plan)
        bundle = {"schema": "wire-width-plan-bundle/1", "manifest": checked, "job": job.decode("ascii")}
        body = _json(bundle)
        row = {"id": evidence.digest(body), "cycle": plan["cycle"], "layer": layer,
               "job_name": plan["job_name"], "plan_sha256": checked["plan_sha256"],
               "job_sha256": checked["job_sha256"], "recorded_at": runs._now(now).isoformat(),
               "recorded_by": actor}
        return _save(root, actor, record, amendment, revision=revision, collection="width_plans", row=row,
                     body=body, admin=admin, reason="Filed an experimental width plan; no execution approval.", now=now)


def accept_calibration(root, actor, run_id, samples, *, calibration_id, wire_diameter_mm, exposed_wire_mm,
                       depth_mm, revision, history_revision=None, admin=False, now=None):

    actor = run_log_store._actor(actor)
    with run_log_store._CATALOG_LOCK:
        _, record, amendment = _load(root, actor, run_id, revision=revision, history_revision=history_revision, admin=admin)
        moment = runs._now(now).isoformat()
        evidence._text(calibration_id, "calibration name")
        for old in record.get("width_calibrations", []):
            if old.get("calibration_id") == calibration_id:
                retained = _source(root, actor, record, old)
                proposed = width_measurement.calibrate(samples, calibration_id=calibration_id,
                    accepted_by=actor, accepted_at=old["accepted_at"], wire_diameter_mm=wire_diameter_mm,
                    exposed_wire_mm=exposed_wire_mm, depth_mm=depth_mm)
                if evidence.digest(retained) != evidence.digest(proposed):
                    raise records.Conflict("That calibration name is already retained. Use a new name for new comparisons.")
                return run_log_store.get_run(root, actor, run_id, admin=admin)
        calibration = width_measurement.calibrate(samples, calibration_id=calibration_id, accepted_by=actor,
            accepted_at=moment, wire_diameter_mm=wire_diameter_mm, exposed_wire_mm=exposed_wire_mm, depth_mm=depth_mm)
        evidence._calibration(calibration)
        body = _json(calibration)
        row = {"id": evidence.digest(body), "accepted_by": actor, "accepted_at": moment,
               "calibration_id": calibration_id, "wire_diameter_mm": wire_diameter_mm,
               "exposed_wire_mm": exposed_wire_mm, "depth_mm": depth_mm}
        return _save(root, actor, record, amendment, revision=revision, collection="width_calibrations", row=row,
                     body=body, admin=admin, reason="Accepted retained coupon comparisons for experimental width.", now=now)


def record_capture(root, actor, run_id, *, plan_id, cell_run_key, revision, history_revision=None,
                   calibration_id=None, admin=False, now=None):

    actor = run_log_store._actor(actor)
    from . import width_record_sources
    with run_log_store._CATALOG_LOCK:
        _, record, amendment = _load(root, actor, run_id, revision=revision, history_revision=history_revision, admin=admin)
        plan_row = _find(record, "width_plans", plan_id)
        bundle = _source(root, actor, record, plan_row)
        if bundle.get("schema") != "wire-width-plan-bundle/1":
            raise ValueError("Unsupported retained width plan.")
        manifest, job = bundle["manifest"], bundle["job"].encode("ascii")
        layer = _cycle(record, manifest["plan"])
        calibration = None
        if calibration_id is not None:
            accepted = _find(record, "width_calibrations", calibration_id)
            calibration = _source(root, actor, record, accepted)
            evidence._calibration(calibration)
            if (calibration["accepted_by"] != accepted["accepted_by"]
                    or calibration["accepted_at"] != accepted["accepted_at"]):
                raise records.RecoveryRequired("Width calibration acceptance changed.")
        collected = width_record_sources.collect(root, cell_run_key=cell_run_key, manifest=manifest,
            source_job=job, run_id=run_id, cycle=plan_row["cycle"], layer=layer, calibration=calibration)
        body = collected["bundle"]
        summary = collected["summary"]
        identity = {key: summary[key] for key in ("execution_id", "plan_sha256", "calibration_sha256")}
        row = {**copy.deepcopy(summary), "id": evidence.digest(identity),
               "recorded_at": runs._now(now).isoformat(), "recorded_by": actor, "voided": None}
        if any(old.get("voided") and old["execution_id"] == row["execution_id"] and old["id"] != row["id"]
               for old in record.get("width_observations", [])):
            raise records.Conflict("This width execution was voided. A different calibration cannot revive it.")
        return _save(root, actor, record, amendment, revision=revision, collection="width_observations", row=row,
                     body=body, admin=admin, reason="Recorded verified experimental wire-width capture.", now=now)


def void(root, actor, run_id, *, observation_id, reason, revision, history_revision=None, admin=False, now=None):

    actor = run_log_store._actor(actor)
    reason = runs._text(reason, "void reason", 1000).strip()
    if not reason:
        raise ValueError("Give a reason for voiding this width observation.")
    with run_log_store._CATALOG_LOCK:
        _, record, amendment = _load(root, actor, run_id, revision=revision, history_revision=history_revision, admin=admin)
        row = copy.deepcopy(_find(record, "width_observations", observation_id))
        if row.get("voided"):
            return run_log_store.get_run(root, actor, run_id, admin=admin)
        row["voided"] = {"by": actor, "at": runs._now(now).isoformat(), "reason": reason}
        return _save(root, actor, record, amendment, revision=revision, collection="width_observations", row=row,
                     body=None, admin=admin, reason="Voided experimental width: " + reason, now=now)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Append-only experimental wire-width records; no controller or motion IO.\n\nPlans and coupon comparisons are retained before import. Only the archived\nexecution adapter can turn a cell capture into an observation. Manual layer\nwidths and height compensation are never written by this module.\n')
    parser.add_argument("--saves", type=Path, required=True)
    parser.add_argument("--actor", required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--history-revision")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("file-plan")
    plan.add_argument("manifest", type=Path)
    plan.add_argument("job", type=Path)
    calibration = commands.add_parser("accept-calibration")
    calibration.add_argument("samples", type=Path, help="JSON array of [raw span, caliper width] pairs in mm")
    calibration.add_argument("--id", required=True)
    for key in ("wire-diameter-mm", "exposed-wire-mm", "depth-mm"):
        calibration.add_argument("--" + key, type=float, required=True)
    capture = commands.add_parser("record")
    capture.add_argument("--plan-id", required=True)
    capture.add_argument("--cell-run-key", required=True)
    capture.add_argument("--calibration-id")
    removed = commands.add_parser("void")
    removed.add_argument("--observation-id", required=True)
    removed.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    common = dict(revision=args.revision, history_revision=args.history_revision)
    positional = (args.saves, args.actor, args.run)
    if args.command == "file-plan":
        result = file_plan(*positional, json.loads(args.manifest.read_bytes()), args.job.read_bytes(), **common)
    elif args.command == "accept-calibration":
        result = accept_calibration(*positional, json.loads(args.samples.read_bytes()), calibration_id=args.id,
            wire_diameter_mm=args.wire_diameter_mm, exposed_wire_mm=args.exposed_wire_mm, depth_mm=args.depth_mm, **common)
    elif args.command == "record":
        result = record_capture(*positional, plan_id=args.plan_id, cell_run_key=args.cell_run_key,
                                calibration_id=args.calibration_id, **common)
    else:
        result = void(*positional, observation_id=args.observation_id, reason=args.reason, **common)
    print(json.dumps({"run": result["record"]["run"], "revision": result["revision"],
                      "history_revision": result["lifecycle"]["history_revision"],
                      **{key: result["record"].get(key, []) for key in COLLECTIONS}}, indent=2))


if __name__ == "__main__":
    main()
