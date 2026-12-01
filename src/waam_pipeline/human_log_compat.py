from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
import json
import os
import sqlite3
import uuid
from pathlib import Path

from . import arcmon, human_logs, record_store as records, run_drafts, run_log_store, run_presentation, runs


def enabled():
    return os.environ.get("WAAM_HUMAN_LOGS") == "1"


def service_for(root, actor):
    return human_logs.Logs(human_logs.store_for(root, actor))


def resolve(service, actor, identity):
    if isinstance(identity, str) and identity.startswith("log_"):
        records._uuid(identity, "log_")
        matches = [item for item in service.all(actor) if item.ref.id == identity]
    else:
        runs._run_id(identity)
        matches = [item for item in service.all(actor)
                   if (item.record["data"]["legacy"] or {}).get("source", {}).get("run") == identity]
        if not matches:
            matches = [item for item in service.all(actor) if any(link["active"] and link["role"] == "contributes"
                       and link["archive"]["run"] == identity for link in item.record["data"]["links"])]
    if len(matches) != 1:
        raise FileNotFoundError("Human log not found. Check that migration is complete.")
    return service._get(actor, matches[0].ref)


def projection(service, actor, revision):
    data = revision.record["data"]
    legacy = data["legacy"]
    original = json.loads(service.store.asset(actor, legacy["asset"])) if legacy else {}
    identity = legacy["source"]["run"] if legacy else revision.ref.id
    finish = data["finish"] or {}
    attachments = [{"name": "asset-" + asset["sha256"] + "-" + asset["original_name"],
                    "detail": asset["original_name"], "kind": "ATTACH", "bytes": asset["byte_length"],
                    "sha256": asset["sha256"], "asset": asset, "source": "operator"}
                   for asset in data["sources"] if not legacy or asset != legacy["asset"]]
    return {**original, **deepcopy(data["human"]), "run": identity, "log_id": revision.ref.id,
            "workspace": revision.ref.workspace, "name": data["name"], "operator": data["owner"],
            "collaborators": data["crew"], "part": original.get("part", ""), "status": data["status"],
            "started_at": original.get("started_at", revision.record["created_at"]),
            "finished_at": finish.get("at"), "outcome": finish.get("outcome"),
            "measurements": finish.get("measurements", original.get("measurements")),
            "data_class": finish.get("data_class", original.get("data_class", "preliminary")),
            "files": original.get("files", []) + attachments, "links": deepcopy(data["links"]),
            "amendment": deepcopy(data["amendment"]), "issued": deepcopy(data["issued"]),
            "report": deepcopy(data.get("report")),
            "archive_status": original.get("status"), "human_log": True}


def detail(service, actor, revision, admin=False):
    record = run_presentation.decorate(service.store.root, projection(service, actor, revision), audit=True)
    return run_log_store._detail(record, revision.sha256, actor, admin)


def get(root, actor, identity, *, admin=False):
    service = service_for(root, actor)
    return detail(service, actor, resolve(service, actor, identity), admin)


def listing(root, actor, *, admin=False, search="", status=""):
    if status not in ("", "open", "finished"):
        raise ValueError("Invalid log status")
    service = service_for(root, actor)
    result = []
    for item in service.all(actor):
        record = run_presentation.decorate(root, projection(service, actor, service._get(actor, item.ref)))
        searchable = " ".join(str(record.get(key) or "") for key in
                              ("run", "name", "part", "operator", "owner_display", "description"))
        searchable += " " + " ".join(str(value or "") for value in record["setup"].values())
        if (not status or record["status"] == status) and search.casefold() in searchable.casefold():
            result.append({**record, "can_manage": run_log_store._can_manage(record, actor, admin)})
    return sorted(result, key=lambda item: (item["started_at"], item["run"]), reverse=True)


def operation(actor, identity, revision, action, data):


    digest = records._sha(records._json([actor, identity, revision, action, data]))
    return "op_" + str(uuid.UUID(hex=digest[:32], version=4))


def update(root, actor, identity, *, revision, action, data, admin=False, operation_id=None):
    service = service_for(root, actor)
    current = resolve(service, actor, identity)
    op = operation(actor, identity, revision, action, data)
    if operation_id is not None:
        records._uuid(operation_id, "op_")
        op = operation(actor, identity, operation_id, "entry", {})
        with service.store._boundary():
            path = service.store.root / records.TRANSACTIONS / op
            records._no_links(path)
            if path.exists():
                previous = service.store._results(path, service.store._manifest(path))
                if len(previous) != 1 or previous[0].ref.kind != "log":
                    raise records.Conflict("Operation ID was used for another command")
                current = service._get(actor, previous[0].ref)
                revision = previous[0].record["data"]["last_command"].get(
                    "expected_revision", previous[0].record["previous_revision_sha256"])
    if action == "setup":
        action = "setup-details"
    elif action == "finish":
        run_log_store._fields(data, {"outcome", "notes", "height_mm", "width_mm", "measurements",
                                    "data_class", "arcmon_waiver", "waiver_reason", "waiver"})
        data = {"outcome": data.get("outcome"), "unresolved": data.get("notes", ""),
                "measurements": data.get("measurements", {key: data.get(key) for key in ("height_mm", "width_mm")}),
                "data_class": data.get("data_class", "preliminary"),
                "waiver_reason": data.get("waiver_reason", (data.get("waiver") or {}).get("reason", "")
                    if isinstance(data.get("waiver"), dict) else "")}
    elif action == "cell-selection":
        legacy = current.record["data"]["legacy"]
        archive = data.get("archive")
        if archive is None and not legacy:
            raise ValueError("Select the contributing archive explicitly in this log's sources.")
        if archive is None:
            source = legacy["source"]
            archive = {"workspace": source["workspace"], "run": source["run"]}
        saved = service.select_attempt(actor, op, current.ref, revision,
            archive, data["layer"], data["run_key"], data["evidence_sha256"], pass_number=data.get("pass"))
        return detail(service, actor, saved, admin)
    try:
        saved = service.update(actor, op, current.ref, revision, action, data, admin=admin)
    except records.Conflict as exc:
        raise run_log_store.ConflictError(str(exc)) from None
    except PermissionError as exc:
        raise run_log_store.ManageRefused(str(exc)) from None
    return detail(service, actor, saved, admin)


def create(root, workspace, actor, *, name, setup=None, collaborators=None, operation_id=None, identity=None):
    service = service_for(root, actor)
    value = service.create(actor, operation_id or records.new_id("operation"),
        records.Ref(workspace, "log", identity or records.new_id("log")), name, crew=collaborators or [])
    if setup:
        value = service.update(actor, operation(actor, value.ref.id, value.sha256, "setup", setup),
                               value.ref, value.sha256, "setup", setup)
    return detail(service, actor, value)


def cell(root, actor, identity, *, view=None, steady=False):


    view = view or run_drafts.cell_view
    service = service_for(root, actor)
    revision = resolve(service, actor, identity)
    data = revision.record["data"]
    from . import execution_evidence
    shown, candidates, attempts, steady_map = [], {}, [], {}
    for link in data["links"]:
        if not link["active"]:
            continue
        archive = link["archive"]
        source = view(root, actor, archive["run"], granular=True, **({"steady": True} if steady else {}))
        shown.extend({**item, "archive": archive, "role": link["role"]} for item in source["cell_runs"])
        if link["role"] == "contributes":
            attempts.extend({**item, "archive": archive} for item in source.get("pass_attempts", []))
            steady_map.update(source.get("steady") or {})
            for layer, choices in source["layer_candidates"].items():
                candidates.setdefault(layer, []).extend({**choice, "archive": archive} for choice in choices)
    selected, note = {}, None
    contributions = [link["archive"] for link in data["links"] if link["active"] and link["role"] == "contributes"]
    slots = set(candidates) | {execution_evidence.slot(value["layer"], value.get("pass"))
                              for value in data["selections"].values() if value["archive"] in contributions}
    for layer in sorted(slots):
        choices = candidates.get(layer, [])
        selections = [value for value in data["selections"].values() if execution_evidence.slot(value.get("layer"), value.get("pass")) == layer
                      and value["archive"] in contributions]
        if len(selections) == 1:
            selection = selections[0]
            current = next((choice for choice in choices if choice["archive"] == selection["archive"]
                            and choice["run_key"] == selection["snapshot"]["run_key"]
                            and choice.get("execution_id") == selection["snapshot"].get("execution_id")), None)
            grown = execution_evidence.merged(selection["snapshot"], [choice for choice in choices
                                                                      if choice["archive"] == selection["archive"]])
            if grown is not None:

                selected[layer] = {**grown, "archive": selection["archive"], "selected": True,
                                   "source_unavailable": False, "newer_evidence": False,
                                   "merged_selection": selection["snapshot"].get("execution_id")}
            else:
                selected[layer] = {**selection["snapshot"], "archive": selection["archive"], "selected": True,
                    "source_unavailable": current is None,
                    "newer_evidence": current is not None and current["evidence_sha256"] != selection["snapshot"]["evidence_sha256"]}
        elif not selections and len(choices) == 1:
            selected[layer] = choices[0]
        if layer not in selected:
            note = "Select which contributing attempt belongs to each layer. Reference runs are excluded."
    return {"cell_runs": shown, "layer_candidates": candidates, "layers": selected, "layer_note": note,
            "arc_data": any(item["role"] == "contributes" and item["means"] for item in shown), "pass_attempts": attempts,
            "steady": steady_map}


def source_run(root, actor, identity, run_key):
    matches = {item["archive"]["run"] for item in cell(root, actor, identity)["cell_runs"] if item["run_key"] == run_key}
    if len(matches) != 1:
        raise FileNotFoundError("Choose an unambiguous linked recording")
    return matches.pop()


def attach(root, actor, identity, revision, body, name, kind, *, admin=False):
    service = service_for(root, actor)
    current = resolve(service, actor, identity)
    name = runs._basename(name)
    if kind not in ("ATTACH", "ARCMON") or not isinstance(body, bytes) or len(body) > runs.MAX_FILE_BYTES:
        raise ValueError("Invalid attachment or file larger than 25 MB")
    summary = arcmon.parse(name, body) if kind == "ARCMON" else None
    payload = {"sha256": records._sha(body), "name": name, "kind": kind, "arcmon_summary": summary}
    op = operation(actor, identity, revision, "attachment", payload)
    media = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".pdf": "application/pdf"}.get(
        Path(name).suffix.lower(), "application/octet-stream")
    def compute(data):
        asset = service.store.preserve_asset(actor, current.ref, body, media_type=media, name=name)
        if asset not in data["sources"]:
            data["sources"].append(asset)
        data["human"]["audit"].append({"actor": actor, "action": "attachment-source", "data": payload,
                                         "at": runs._now().isoformat()})
    saved = service.import_entries(actor, op, current.ref, revision, "attachment", payload, compute)
    return detail(service, actor, saved, admin)


def file(root, actor, identity, name, *, admin=False):
    service = service_for(root, actor)
    current = resolve(service, actor, identity)
    entry = next((item for item in projection(service, actor, current)["files"] if item["name"] == name), None)
    if entry is None:
        raise FileNotFoundError("File not found")
    if "asset" in entry:
        asset = entry["asset"]
        return service.store.asset(actor, asset), asset["original_name"], asset["media_type"]
    source = current.record["data"]["legacy"]["source"]
    return run_log_store.read_run_file(root, actor, source["run"], name, admin=admin)


@contextmanager
def report_projection(root, actor):


    service = service_for(root, actor)
    snapshot = service.all(actor)
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(run_log_store._SCHEMA)
        for revision in snapshot:
            if revision.record["data"]["legacy"] and revision.record["data"]["legacy"]["state"] != "ready":
                raise records.RecoveryRequired("Finish the log migration before rebuilding reports.")
            run_log_store._index(connection, projection(service, actor, revision), revision.sha256)
        yield connection
    finally:
        connection.close()


def reporting_rows(root, actor, dataset):
    run_log_store.reporting_fields(dataset)
    with report_projection(root, actor) as connection:
        query = " ".join((run_log_store._REPORT_SELECT, run_log_store._REPORT_QUERIES[dataset], run_log_store._REPORT_ORDER[dataset]))
        return [dict(row) for row in connection.execute(query)]


def sync_rows(root, actor, dataset):
    if dataset not in run_log_store._SYNC_QUERIES:
        raise ValueError("invalid sync dataset")
    with report_projection(root, actor) as connection:
        if dataset == "packets":
            from . import run_packets
            run_packets._refresh(connection, root)
        query = " ".join((run_log_store._SYNC_QUERIES[dataset], run_log_store._SYNC_ORDER[dataset]))
        rows = [dict(row) for row in connection.execute(query)]
        revisions = {row["run_id"]: row["revision"] for row in connection.execute(run_log_store._SYNC_REVISIONS)}
        return rows, revisions
