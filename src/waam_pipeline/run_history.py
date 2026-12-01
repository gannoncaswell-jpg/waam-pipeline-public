from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
from pathlib import Path

from . import cell_arc_log, record_store as records, runs, run_trash
from .job_archive import safe_read

FIELDS = {"source_sha256", "observations", "assets", "deleted", "events", "last_command"}
OBSERVATIONS = {"cycles", "temperatures", "layer_log"}


WIDTH_OBSERVATIONS = {"width_plans", "width_calibrations", "width_observations"}
OPTIONAL_OBSERVATIONS = WIDTH_OBSERVATIONS | {"pass_attributions"}
PLAN_KINDS = {"WELD-JOB", "CYCLE-JOB", "PASSES", "GCODE", "STL", "ROS2-JOB",
              "PLATE-SENSE-JOB", "LAYER-TOUCH-JOB", "REINDEX-TOUCH-JOB"}


def validate(data):
    if type(data) is not dict or set(data) != FIELDS:
        raise ValueError("invalid run history fields")
    records._digest(data["source_sha256"])
    observations = data["observations"]
    if observations is not None:
        if (type(observations) is not dict or not OBSERVATIONS <= set(observations)
                or set(observations) - OBSERVATIONS - OPTIONAL_OBSERVATIONS):
            raise ValueError("invalid recovered observations")
        if any(type(value) is not list for value in observations.values()):
            raise ValueError("invalid recovered observation rows")
        runs.layer_log(observations)
        from .width_records import validate_collections
        validate_collections(observations)
        from . import pass_attribution
        pass_attribution.validate(observations.get("pass_attributions", []))
    if type(data["assets"]) is not list or type(data["events"]) is not list:
        raise ValueError("invalid run history evidence")
    for item in data["assets"]:
        if type(item) is not dict or set(item) != {"file", "asset"}:
            raise ValueError("invalid recovered file")
        file, asset = item["file"], item["asset"]
        if (type(file) is not dict or type(asset) is not dict or file.get("kind") != "ATTACH"
                or file.get("sha256") != asset.get("sha256") or file.get("bytes") != asset.get("byte_length")):
            raise ValueError("recovered file differs from its immutable asset")
    if data["deleted"] is not None and type(data["deleted"]) is not dict:
        raise ValueError("invalid run deletion")
    for event in data["events"]:
        if (type(event) is not dict or set(event) != {"actor", "action", "at", "reason"}
                or event["action"] not in ("delete-empty", "restore", "recover-observations", "record-width")):
            raise ValueError("invalid run history event")
        for key in ("actor", "at", "reason"):
            runs._text(event[key], key, 2000)
    command = data["last_command"]
    if type(command) is not dict or set(command) != {"operation_id", "request_sha256"}:
        raise ValueError("invalid run history command")
    records._uuid(command["operation_id"], "op_")
    records._digest(command["request_sha256"])


def store_for(root, workspace, actor):
    total, personal = records.configured_limits()
    return records.Store(root, total_bytes=total, workspace_bytes=personal,
        authorize=lambda identity, action, ref: identity == actor and ref.workspace == workspace
        and ref.kind == "run-history", validators={"run-history": validate})


def history(root, workspace, run_id, actor="run-history-reader"):
    if run_trash.erased(root, workspace, run_id):
        return None
    ref = records.Ref(workspace, "run-history", run_id)
    folder = Path(root) / workspace / "_run-history" / run_id
    records._no_links(folder)
    if not folder.exists():
        return None
    value = store_for(root, workspace, actor).read_committed(actor, ref)
    if value is not None:
        validate(value.record["data"])
    return value


def workspace_history(root, workspace):
    folder = Path(root) / workspace / "_run-history"
    records._no_links(folder)
    if not folder.exists():
        return {}
    actor = "run-history-catalog"
    store = store_for(root, workspace, actor)
    result = {}
    for path in folder.iterdir():
        if run_trash.erased(root, workspace, path.name):
            continue
        ref = records.Ref(workspace, "run-history", path.name)
        value = store.read_committed(actor, ref)
        if value is not None:
            validate(value.record["data"])
            result[ref.id] = value
    return result


def project(record, revision, amendment):
    if amendment is None:
        return record, revision
    data = amendment.record["data"]
    validate(data)
    if data["source_sha256"] != revision:
        raise records.RecoveryRequired("The original run changed after its amendment. Reconcile its history before use.")
    result = copy.deepcopy(record)
    if data["observations"] is not None:
        from . import pass_attribution
        pass_attribution.original_guard(record, data["observations"].get("pass_attributions", []))
        result.update(copy.deepcopy(data["observations"]))
        for cycle in result.get("cycles", []):
            runs.sync_cycle_entries(result, cycle)
        result["recovery"] = {"revision": amendment.sha256, "original_revision": revision,
                              "events": copy.deepcopy(data["events"])}
    for item in data["assets"]:
        if (not runs.valid_file_name(record["run"], item["file"].get("name"))
                or item["asset"].get("workspace") != record["workspace"]
                or not item["asset"].get("path", "").startswith("_run-history/" + record["run"] + "/assets/")):
            raise records.RecoveryRequired("Recovered file attribution does not match this run.")
    result["files"] = [*result.get("files", []), *[copy.deepcopy(item["file"]) for item in data["assets"]]]
    for key in WIDTH_OBSERVATIONS:
        for row in result.get(key, []):
            source = row["source"]
            matches = [file for file in result["files"] if file.get("name") == source["file"]]
            if len(matches) != 1 or matches[0].get("sha256") != source["sha256"]:
                raise records.RecoveryRequired("Width source is missing from its retained run history.")
    result["audit"] = [*result.get("audit", []), *copy.deepcopy(data["events"])]
    return result, hashlib.sha256((revision + amendment.sha256).encode("ascii")).hexdigest()


def cell_evidence(root, record):
    from . import cell_thermal
    try:
        started = dt.datetime.fromisoformat(record["started_at"].replace("Z", "+00:00"))
        finished = dt.datetime.fromisoformat(record["finished_at"].replace("Z", "+00:00"))
    except (KeyError, AttributeError, TypeError, ValueError):
        raise cell_arc_log.StoreUnavailable("Run timestamps cannot bound the cell evidence check.") from None
    if started.tzinfo is None or finished.tzinfo is None or finished < started:
        raise cell_arc_log.StoreUnavailable("Run timestamps cannot bound the cell evidence check.")
    first = cell_thermal._iso(started - dt.timedelta(minutes=5))
    last = cell_thermal._iso(finished + dt.timedelta(minutes=5))
    with cell_arc_log._database(root, read_only=True) as connection:
        row = connection.execute("SELECT count(*) AS recordings, COALESCE(sum(samples),0) AS samples, "
                                 "COALESCE(sum(arc_on_s),0) AS arc_on_s FROM runs WHERE runlog_run_id = ? "
                                 "OR (runlog_run_id IS NULL AND started_at <= ? "
                                 "AND COALESCE(ended_at,started_at) >= ?)",
                                 (record["run"], last, first)).fetchone()
    return {"recordings": int(row["recordings"]), "samples": int(row["samples"]), "arc_on_s": float(row["arc_on_s"])}


def cell_summaries(root):
    try:
        with cell_arc_log._database(root, read_only=True) as connection:
            rows = connection.execute("SELECT runlog_run_id, count(*) AS recordings, "
                                      "COALESCE(sum(samples),0) AS samples FROM runs "
                                      "WHERE runlog_run_id IS NOT NULL GROUP BY runlog_run_id").fetchall()
        return {row["runlog_run_id"]: {"cell_recordings": int(row["recordings"]), "cell_samples": int(row["samples"])}
                for row in rows}
    except cell_arc_log.StoreUnavailable:
        return None


def collected_summary(record):
    layers = {row["layer"] for row in runs.layer_log(record)}
    surveys = []
    for cycle in record.get("cycles") or []:
        if cycle.get("records") or cycle.get("summary") or cycle.get("growth_raw_mm") is not None:
            surveys.append(cycle)
            if cycle.get("layers"):
                layers.add(cycle["layers"][-1])
    return {"layers": len(layers), "touch_surveys": len(surveys),
            "temperatures": len(record.get("temperatures") or []),
            "collected_files": sum(item.get("kind") not in PLAN_KINDS for item in record.get("files") or [])}


def assessment(root, record):
    reasons = []
    if record.get("status") != "finished":
        reasons.append("Finish the run before deleting it.")
    if runs.layer_log(record):
        reasons.append("Layer measurements or observations are recorded.")
    if record.get("temperatures"):
        reasons.append("Temperature observations are recorded.")
    if any(value is not None for value in (record.get("measurements") or {}).values()):
        reasons.append("Final dimensions are recorded.")
    if any(c.get("records") or c.get("summary") or c.get("growth_raw_mm") is not None
           for c in record.get("cycles", [])):
        reasons.append("Touch-survey results are recorded.")
    files = record.get("files") or []
    if any(item.get("kind") not in PLAN_KINDS for item in files):
        reasons.append("Collected files or attachments are recorded.")
    if (record.get("arc_monitor") or {}).get("files"):
        reasons.append("Arc-monitor data is recorded.")
    if reasons:
        return {"empty": False, "reasons": reasons, "cell": None,
                "layers": len(runs.layer_log(record)), "temperatures": len(record.get("temperatures") or [])}
    cell = None
    try:
        cell = cell_evidence(root, record)
        if cell["samples"] > 0 or cell["arc_on_s"] > 0:
            reasons.append("The cell has recorded samples linked to this run or awaiting attribution in its time window.")
    except cell_arc_log.StoreUnavailable:
        reasons.append("Cell data could not be checked. Try again before deleting.")
    folder = runs._folder(root, record["workspace"], record["run"])
    seal = folder / (record["run"] + "_SEALED.json")
    if record.get("status") == "finished":
        try:
            document = json.loads(safe_read(seal, runs.MAX_FILE_BYTES))
            for item in document["files"]:
                if not runs.valid_file_name(record["run"], item["name"]):
                    raise ValueError("invalid sealed member name")
                body = safe_read(folder / item["name"], runs.MAX_FILE_BYTES)
                if hashlib.sha256(body).hexdigest() != item["sha256"]:
                    raise ValueError("archive hash mismatch")
            listed = {item["name"] for item in document["files"]} | {seal.name}
            if {p.name for p in folder.iterdir()} != listed:
                raise ValueError("archive inventory changed")
        except (OSError, ValueError, KeyError, TypeError):
            reasons.append("The sealed archive needs an integrity check before deletion.")
    return {"empty": not reasons, "reasons": reasons, "cell": cell,
            "layers": len(runs.layer_log(record)), "temperatures": len(record.get("temperatures") or [])}


def lifecycle(root, record, amendment, *, can_manage=False):
    checked = assessment(root, record)
    requested = amendment is not None and amendment.record["data"]["deleted"] is not None
    return {"history_revision": amendment.sha256 if amendment else None,
            "deleted": requested and checked["empty"], "requested_deleted": requested,
            "can_delete": can_manage and checked["empty"] and not requested,
            "can_restore": can_manage and requested,
            "reason": ("Collected data arrived or could not be verified; this run is visible again."
                       if requested and not checked["empty"] else None), **checked}


def decorate(root, detail, actor, *, admin=False):
    from . import run_log_store
    record = detail["record"]
    amendment = history(root, record["workspace"], record["run"], actor)
    projected, _ = project(record, detail["revision"], amendment)
    life = lifecycle(root, projected, amendment, can_manage=detail["can_manage"])
    trash = run_trash.lifecycle(root, projected, admin=admin)
    decision = run_trash.hidden(root, record["workspace"], record["run"])
    if decision is not None:
        life.update(deleted=decision, requested_deleted=decision, can_restore=False,
                    can_delete=False, reason=None)
    return {**detail, "record": projected,
            "derived": run_log_store._derived(projected),
            "collected": collected_summary(projected),
            "lifecycle": {**life, **trash}}


def hidden(root, record, amendment):
    decision = run_trash.hidden(root, record["workspace"], record["run"])
    if decision is not None:
        return decision
    return bool(amendment and amendment.record["data"]["deleted"] is not None
                and assessment(root, record)["empty"])


def excluded(root):
    found = {item["run"] for item in run_trash.entries(root) if item["state"] != "restored"}
    for workspace in Path(root).iterdir() if Path(root).exists() else []:
        if not runs.WORKSPACE_RE.fullmatch(workspace.name):
            continue
        for run_id, amendment in workspace_history(root, workspace.name).items():
            if amendment.record["data"]["deleted"] is None:
                continue
            folder = runs._folder(root, workspace.name, run_id)
            body = safe_read(folder / (run_id + "_run.json"), runs.MAX_FILE_BYTES)
            record, _ = project(json.loads(body), hashlib.sha256(body).hexdigest(), amendment)
            if hidden(root, record, amendment):
                found.add(run_id)
    return found


def recovered_file(root, workspace, run_id, actor, filename):
    amendment = history(root, workspace, run_id, actor)
    if amendment is not None:
        body = safe_read(runs._folder(root, workspace, run_id) / (run_id + "_run.json"), runs.MAX_FILE_BYTES)
        project(json.loads(body), hashlib.sha256(body).hexdigest(), amendment)
        for item in amendment.record["data"]["assets"]:
            if item["file"]["name"] == filename:


                store = store_for(root, workspace, actor)
                owner, target = store._asset_path(item["asset"])
                if owner != amendment.ref:
                    raise records.RecoveryRequired("Recovered image belongs to another run.")
                body = safe_read(target, records.MAX_ASSET_BYTES)
                if len(body) != item["asset"]["byte_length"] or records._sha(body) != item["asset"]["sha256"]:
                    raise records.RecoveryRequired("Recovered image failed its integrity check.")
                return body
    return None


def change(root, actor, run_id, *, revision, history_revision, operation_id, action, reason="", admin=False,
           observations=None, assets=()):
    from . import run_log_store
    actor = run_log_store._actor(actor)
    records._uuid(operation_id, "op_")
    if action not in ("delete-empty", "restore", "recover-observations", "record-width"):
        raise ValueError("invalid run history action")
    reason = runs._text(reason, "reason", 1000).strip()
    if not reason:
        raise ValueError("A reason is required for run history changes.")
    payload = {"run": run_id, "revision": revision, "history_revision": history_revision,
               "action": action, "reason": reason, "observations": observations, "assets": list(assets)}
    request_sha = hashlib.sha256(records._json(payload)).hexdigest()
    with run_log_store._CATALOG_LOCK:


        runs._run_id(run_id)
        candidates = []
        for workspace in Path(root).iterdir() if Path(root).exists() else []:
            if runs.WORKSPACE_RE.fullmatch(workspace.name):
                folder = runs._folder(root, workspace.name, run_id)
                if (folder / (run_id + "_run.json")).exists():
                    candidates.append(workspace.name)
        if not candidates:
            raise FileNotFoundError("Run not found.")
        if len(candidates) != 1:
            raise records.RecoveryRequired("Duplicate run identity in archive.")
        workspace = candidates[0]
        if run_trash.hidden(root, workspace, run_id):
            raise records.Conflict("This run is in Trash. An administrator must restore it before changing it.")
        store = store_for(root, workspace, actor)
        ref = records.Ref(workspace, "run-history", run_id)
        with store._boundary():
            _commit_change(store, ref, actor, revision, history_revision, operation_id, action, reason,
                           observations, assets, request_sha, admin)
        run_log_store._refresh_after_write(root)
    return run_log_store.get_run(root, actor, run_id, admin=admin)


def _commit_change(store, ref, actor, revision, expected, operation_id, action, reason,
                   observations, assets, request_sha, admin):
    from . import run_log_store
    operation = store.root / records.TRANSACTIONS / operation_id
    records._no_links(operation)
    if operation.exists():
        replay = store._results(operation, store._manifest(operation))
        if (len(replay) != 1 or replay[0].ref != ref
                or replay[0].record["data"]["last_command"]["request_sha256"] != request_sha
                or replay[0].record["actor"] != actor):
            raise records.Conflict("Operation ID already used with different input.")
        return
    current = store.read(actor, ref)
    if (current.sha256 if current else None) != expected:
        raise records.Conflict("This run's history changed. Reload before continuing.")
    with runs._lock(ref.workspace, store.root):
        record, actual = run_log_store._read(store.root, ref.workspace, ref.id)
        if not run_log_store._can_manage(record, actor, admin):
            raise run_log_store.ManageRefused("Only the run owner or an administrator can delete, restore or repair it.")
        if actual != revision:
            raise records.Conflict("This run changed. Reload before continuing.")
        if record.get("status") != "finished" or not runs._sealed(store.root, ref.workspace, record):
            raise ValueError("Only finished runs can be deleted or amended.")
        data = copy.deepcopy(current.record["data"]) if current else {
            "source_sha256": actual, "observations": None, "assets": [], "deleted": None,
            "events": [], "last_command": {"operation_id": operation_id, "request_sha256": request_sha}}
        if data["source_sha256"] != actual:
            raise records.RecoveryRequired("Run source changed after its history was recorded.")
        projected, _ = project(record, actual, current)
        if action == "delete-empty":
            checked = assessment(store.root, projected)
            if not checked["empty"]:
                raise ValueError("Cannot delete this run: " + " ".join(checked["reasons"]))
            if data["deleted"] is not None:
                raise records.Conflict("This run is already deleted. Reload its history.")
        elif action == "restore":
            if data["deleted"] is None:
                raise records.Conflict("This run is not deleted.")
        else:
            if (type(observations) is not dict or not OBSERVATIONS <= set(observations)
                    or set(observations) - OBSERVATIONS - OPTIONAL_OBSERVATIONS):
                raise ValueError("Recovered observations are required.")
            data["observations"] = copy.deepcopy(observations)


            for key in OPTIONAL_OBSERVATIONS:
                if key not in observations and key in projected:
                    data["observations"][key] = copy.deepcopy(projected[key])
            if (data["observations"].get("pass_attributions", []) != projected.get("pass_attributions", [])
                    and any(projected.get(name) for name in
                            ("cycles", "layer_log", "temperatures", "cell_selections"))):
                raise ValueError("Existing observations require reconciliation before changing bead attribution")
            from . import pass_attribution
            pass_attribution.validate_sources(store.root, ref.workspace, record,
                                              data["observations"].get("pass_attributions", []))
            data["assets"] = list(assets)


            protected = {row["source"]["file"] for key in WIDTH_OBSERVATIONS
                         for row in data["observations"].get(key, [])}
            for item in current.record["data"]["assets"] if current else []:
                if item["file"]["name"] in protected:
                    matches = [new for new in data["assets"] if new["file"]["name"] == item["file"]["name"]]
                    if not matches:
                        data["assets"].append(copy.deepcopy(item))
                    elif matches != [item]:
                        raise records.Conflict("Retained width evidence cannot be replaced.")
            data["deleted"] = None
        event = {"actor": actor, "action": action, "at": dt.datetime.now(dt.timezone.utc).isoformat(),
                 "reason": reason}
        if action in ("delete-empty", "restore"):
            data["deleted"] = event if action == "delete-empty" else None
        data["events"].append(event)
        data["last_command"] = {"operation_id": operation_id, "request_sha256": request_sha}
        validate(data)
        project(record, actual, records.Revision(ref, "0" * 64, {"data": data}))
        if data["assets"]:
            store.read_assets(actor, [item["asset"] for item in data["assets"]])
        store.commit(actor, operation_id, [records.Change(ref, expected, data)])
