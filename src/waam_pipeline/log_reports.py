from __future__ import annotations

from copy import deepcopy
import datetime as dt
import io
import json
from pathlib import PurePosixPath
import zipfile

from . import human_log_compat as compat, log_report_sources as sources, record_store as records, record_asset_index as indexes
from . import run_packets, run_presentation, runs, weld_data_log, weld_log_report as report

INLINE_INDEX_BYTES = 64 * 1024


def _business(data):
    return {key: value for key, value in data.items() if key not in ("report", "issued", "amendment", "last_command")}


def _pin(value):
    return {**value.ref.as_dict(), "revision": value.record["revision"], "sha256": value.sha256}


def _files(store, actor, ref, files):
    names, items = [], []
    for name, body in sorted(files.items()):
        suffix = PurePosixPath(name).suffix
        media = {".pdf": "application/pdf", ".csv": "text/csv", ".json": "application/json", ".txt": "text/plain"}.get(
            suffix, "application/octet-stream")
        names.append(name)
        items.append((body, media, PurePosixPath(name).name))
    return [{"name": name, "asset": asset}
            for name, asset in zip(names, store.preserve_assets(actor, ref, items))]


def _read_files(store, actor, files):
    return {item["name"]: body for item, body in zip(files, store.read_assets(actor, [item["asset"] for item in files]))}


def _pack(store, actor, ref, files, evidence=()):
    value = {"schema": indexes.SCHEMA, "files": files, "sources": list(evidence)}
    body = records._json(value)
    if len(body) <= INLINE_INDEX_BYTES:
        return {"files": files, "sources": list(evidence)}
    indexes.validate_files(files)
    asset = store.preserve_asset(actor, ref, body, media_type=indexes.MEDIA, name="report-file-index.json")
    return {"files": [], "sources": [], "file_index": asset}


def freeze_finish(service, actor, current, data):


    from types import SimpleNamespace
    prospective = SimpleNamespace(ref=current.ref, record={**current.record, "data": data}, sha256=current.sha256)
    record, files, evidence = sources.capture(service, actor, prospective)

    files.pop("raw/log_revision.json")
    units = data["report"]["units"]
    data["report"]["finish_capture"] = {**_pack(service.store, actor, current.ref,
        _files(service.store, actor, current.ref, files), evidence),
        "general": run_packets._general(service.store.root, current.ref.workspace, record, units)}


def enqueue(service, actor, ref, *, units="metric"):

    if units not in ("metric", "imperial"):
        raise ValueError("Invalid report units")
    with service.store._boundary():
        current = service._get(actor, ref)
        data = current.record["data"]
        state = data.get("report") or {}
        if state.get("request"):
            return current
        if state and state["units"] != units:
            raise records.Conflict("This log's report units are already fixed.")
        source = current
        finish_op = state.get("finish_operation")
        if finish_op:
            path = service.store.root / records.TRANSACTIONS / finish_op
            saved = service.store._results(path, service.store._manifest(path))
            source = next(value for value in saved if value.ref == ref)
    capture = (source.record["data"].get("report") or {}).get("finish_capture") if finish_op else None
    if capture:
        record = compat.projection(service, actor, source)
        inventory = indexes.load(service.store, actor, capture)
        files = _read_files(service.store, actor, inventory["files"])
        files["raw/log_revision.json"] = records._json(source.record)
        evidence, general = inventory["sources"], capture["general"]
    else:
        record, files, evidence = sources.capture(service, actor, source)
        general = run_packets._general(service.store.root, ref.workspace, record, units)
    labels = run_presentation.read(service.store.root, record.get("workspace"), record.get("run"))
    record = run_presentation.apply(record, labels)
    if source.record["data"].get("build_sheet"):


        latest = service._get(actor, ref)
        if _business(latest.record["data"]) != _business(source.record["data"]):
            raise records.Conflict("The sheet changed during capture. Retry its report.")
        automatic_record, figures = weld_data_log.gather_log(service.store.root, actor, ref.id)
        automatic_record = run_presentation.apply(automatic_record, labels)
        automatic_record = {key: value for key, value in automatic_record.items()
                            if key not in ("report", "issued", "amendment", "last_command")}
        if _business(service._get(actor, ref).record["data"]) != _business(source.record["data"]):
            raise records.Conflict("The sheet changed while reading its evidence. Retry its report.")
        from . import run_history, run_log_store
        for item in evidence:
            if "metadata_sha256" in item:
                archive = item["archive"]
                with runs._lock(archive["workspace"], service.store.root):
                    _record, digest = run_log_store._read(service.store.root, archive["workspace"], archive["run"])
                if digest != item["metadata_sha256"]:
                    raise records.Conflict("The run changed during sheet capture. Retry its report.")
                if "history_revision" in item:
                    amendment = run_history.history(service.store.root, archive["workspace"], archive["run"], actor)
                    if (amendment.sha256 if amendment else None) != item["history_revision"]:
                        raise records.Conflict("The run history changed during sheet capture. Retry its report.")
        sources._put(files, "raw/automatic_figures.json", records._json(sources._plain(figures)))
        sources._put(files, "raw/automatic_record.json", records._json(sources._plain(automatic_record)))
        sources._put(files, "WeldDataLog-recorded.csv", weld_data_log.build(automatic_record, figures, units=units))
    if labels:
        sources._put(files, "raw/run_presentation.json", records._json(labels))
    business = records._sha(records._json(_business(source.record["data"])))
    fingerprint = records._sha(records._json({"business": business, "units": units,
        "files": {name: records._sha(body) for name, body in files.items() if name != "raw/log_revision.json"}}))
    prior = state.get("draft") or state.get("ready") or {}
    if prior.get("fingerprint") == fingerprint:
        if not state.get("error"):
            return current
        updated = deepcopy(data)
        updated["report"]["error"] = None
        op = compat.operation(actor, ref.id, current.sha256, "report-recovered", {"fingerprint": fingerprint})
        return service.store.commit(actor, op, [records.Change(ref, current.sha256, updated)])[0]
    status = "provisional"
    if source.record["data"]["status"] == "finished":
        status = "finished" if finish_op else "amendment"
    request = {"fingerprint": fingerprint, "business": business, "source": _pin(source),
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(), "units": units,
        "state": status,
        "general": general,
        **_pack(service.store, actor, ref, _files(service.store, actor, ref, files), evidence)}
    updated = deepcopy(data)
    updated["report"] = {"units": units, "request": request, "ready": state.get("ready"),
                         "draft": state.get("draft"), "error": None}
    if finish_op:
        updated["report"]["finish_operation"] = finish_op
        if capture:
            updated["report"]["finish_capture"] = capture
    if data["status"] == "finished" and data["issued"] is not None:
        if "Report sources changed" not in updated["amendment"]:
            updated["amendment"].append("Report sources changed")
    op = compat.operation(actor, ref.id, current.sha256, "report-enqueue", {"fingerprint": fingerprint})
    return service.store.commit(actor, op, [records.Change(ref, current.sha256, updated)])[0]


def generate(service, actor, ref):
    current = service._get(actor, ref)
    request = (current.record["data"].get("report") or {}).get("request")
    if request is None:
        return current

    original = service.store.by_hash(actor, ref, request["source"]["sha256"])
    record = compat.projection(service, actor, original)
    contributions = [link["archive"] for link in original.record["data"]["links"] if link["active"] and link["role"] == "contributes"]
    selected = {key: value for key, value in original.record["data"]["selections"].items() if value["archive"] in contributions}
    entries = report.rows(record, units=request["units"], selections=selected)
    inventory = indexes.load(service.store, actor, request)
    files = _read_files(service.store, actor, inventory["files"])
    if "raw/width_observations.json" in files:
        record = {**record, "width_observations": json.loads(files["raw/width_observations.json"])}
    if "raw/run_presentation.json" in files:
        record = run_presentation.apply(record, json.loads(files["raw/run_presentation.json"]))
    if "raw/automatic_figures.json" in files:
        figures = json.loads(files["raw/automatic_figures.json"])
        entries = report.automatic_rows(figures, units=request["units"])
        automatic_record = json.loads(files["raw/automatic_record.json"])
        qualification = weld_data_log.notes(automatic_record, figures, units=request["units"])
    else:
        qualification = None
    files["WeldDataLog.csv"] = report.csv_bytes(entries, request["units"])
    files["WeldDataLog.pdf"] = report.render(record, entries, units=request["units"], general=request["general"],
        revision=original.sha256, generated_at=request["generated_at"], state=request["state"],
        qualification=qualification)
    files["raw/summary_provenance.json"] = records._json(entries)
    files["README.txt"] = ("Fred Weld Data Log\n\n" + request["state"].upper() + "\nSource log revision: " + original.sha256 +
        "\nGenerated: " + request["generated_at"] + "\nUnits: " + request["units"] +
        "\n\nThis immutable generation retains original files and accepted human measurements. "
        "References do not contribute evidence or totals. Selected machine values fill only empty fields with a verified pass map "
        "and complete coverage. Machine alternatives are in raw/selected_evidence.json; "
        "unresolved physical layer/bead mappings stay blank. Native recorder time is retained; absolute time is "
        "not asserted without alignment evidence. Channel engineering units are populated only with recorded scales. "
        "Raw arc durations are covered adjacent-sample intervals, with coverage qualifications. "
        "Heat input per length stays blank without a matched distance. Blank does not mean zero. "
        "Held means an explicit maintained-temperature observation. Cooling summary fields require arc-off timing. "
        "See raw/manual.csv for all original human values and raw/summary_provenance.json for field sources. "
        "Verify every manifest hash before using a mirrored generation; an incomplete copy is not a published report.\n").encode()
    manifest = {"schema": report.SCHEMA, "form": "WAAM-RL-01", "rev": "D", "layout": report.FORM_LAYOUT,
        "units": request["units"], "generation": request["fingerprint"], "generated_at": request["generated_at"],
        "status": request["state"], "source_log": request["source"], "sources": inventory["sources"],
        "joins": {"run_log_id": "permanent canonical log", "run_id": "archive identity",
                  "execution_id": "recording:<key> or recording:<key>:arc:<first source sequence>",
                  "pass_id": "blank unless explicitly resolved", "physical_layer": "blank unless explicitly resolved"},
        "general": {key: {"value": value, "source": "accepted log setup", "planned": True}
                    for key, value in request["general"].items()},
        "files": [{"path": name, "sha256": records._sha(body), "bytes": len(body)} for name, body in sorted(files.items())]}
    files["manifest.json"] = records._json(manifest)
    published_files = _files(service.store, actor, ref, files)
    published_index = _pack(service.store, actor, ref, published_files)
    with service.store._boundary():
        latest = service._get(actor, ref)
        state = latest.record["data"].get("report") or {}
        if state.get("request") != request:
            if (state.get("ready") or {}).get("fingerprint") == request["fingerprint"]:
                return latest
            raise records.Conflict("The queued report changed during generation.")
        ready = {key: request[key] for key in ("fingerprint", "business", "source", "generated_at", "units", "state")}
        ready.update(published_index)
        updated = deepcopy(latest.record["data"])
        is_draft = request["state"] == "amendment"
        updated["report"] = {"units": request["units"], "request": None,
            "ready": state.get("ready") if is_draft else ready, "draft": ready if is_draft else None, "error": None}
        if state.get("finish_operation") and state["finish_operation"] != original.record["operation_id"]:
            updated["report"]["finish_operation"] = state["finish_operation"]
            if state.get("finish_capture"):
                updated["report"]["finish_capture"] = state["finish_capture"]
        if request["state"] == "finished":
            updated["issued"] = {"kind": "weld-data-log", "source": request["source"],
                                 "generation": request["fingerprint"], "at": request["generated_at"]}
            updated["amendment"] = ([] if records._sha(records._json(_business(updated))) == request["business"]
                                    else ["Entries changed after this report's source revision"])
        op = compat.operation(actor, ref.id, latest.sha256, "report-publish", {"fingerprint": request["fingerprint"]})
        return service.store.commit(actor, op, [records.Change(ref, latest.sha256, updated)])[0]


def failed(service, actor, ref, message):

    with service.store._boundary():
        current = service._get(actor, ref)
        data = deepcopy(current.record["data"])
        data.setdefault("report", {"units": "metric", "request": None, "ready": None, "error": None})
        message = str(message)[:1000]
        if data["report"].get("error") == message:
            return current
        data["report"]["error"] = message
        op = compat.operation(actor, ref.id, current.sha256, "report-failed", {"error": message})
        return service.store.commit(actor, op, [records.Change(ref, current.sha256, data)])[0]


def issue(service, actor, operation_id, ref, expected, generation, *, admin=False):

    request = service._request(actor, operation_id, "issue-amendment", {
        "ref": ref.as_dict(), "expected": expected, "generation": generation})
    with service.store._boundary():
        current = service._get(actor, ref, manage=True, admin=admin)
        replay = service._replay(actor, request)
        if replay:
            return replay[0]
        data = deepcopy(current.record["data"])
        state = data.get("report") or {}
        draft = state.get("draft")
        if (current.sha256 != expected or not draft or draft["fingerprint"] != generation or state.get("request")
                or records._sha(records._json(_business(data))) != draft["business"]):
            raise records.Conflict("The amendment changed. Review the latest draft before issuing it.")


        state.update(ready=draft, draft=None, error=None)
        data["issued"] = {"kind": "weld-data-log", "source": draft["source"], "generation": generation,
                          "at": dt.datetime.now(dt.timezone.utc).isoformat(), "by": actor,
                          "operation_id": operation_id}
        data["amendment"] = []
        data["last_command"] = request
        return service.store.commit(actor, operation_id, [records.Change(ref, expected, data)])[0]


def download(service, actor, ref, name, *, draft=False):
    current = service._get(actor, ref)
    ready = (current.record["data"].get("report") or {}).get("draft" if draft else "ready")
    if not ready:
        raise FileNotFoundError("No report has been published yet")
    inventory = indexes.load(service.store, actor, ready)
    if name == "package.zip":
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path, body in _read_files(service.store, actor, inventory["files"]).items():
                archive.writestr(path, body)
        return out.getvalue(), "application/zip"
    item = next((item for item in inventory["files"] if item["name"] == name), None)
    if item is None:
        raise FileNotFoundError("Report file not found")
    return service.store.asset(actor, item["asset"]), item["asset"]["media_type"]


def validate(state):
    if (not isinstance(state, dict) or not {"units", "request", "ready", "error"} <= set(state)
            or set(state) - {"units", "request", "ready", "draft", "error", "finish_operation", "finish_capture"}):
        raise ValueError("Invalid report state")
    if state.get("finish_operation"):
        records._uuid(state["finish_operation"], "op_")
    if state["units"] not in ("metric", "imperial"):
        raise ValueError("Invalid report units")
    for kind in ("request", "ready", "draft", "finish_capture"):
        item = state.get(kind)
        if item is None:
            continue
        if kind != "finish_capture":
            records._digest(item["fingerprint"])
            records._digest(item["business"])
            records._digest(item["source"]["sha256"])
        indexes.validate_files(item["files"])
        if item.get("file_index"):
            from . import build_records
            build_records._assets([item["file_index"]])
            if item["files"] or item.get("sources") or item["file_index"]["media_type"] != indexes.MEDIA:
                raise ValueError("Invalid report evidence index")


def mirror_entries(store):

    result = []
    with store._boundary():
        for workspace in sorted(store.root.iterdir()):
            if not records.WORKSPACE_RE.fullmatch(workspace.name):
                continue
            for current in store.list("mirror", workspace.name, "log"):
                seen = set()
                for path in sorted((store._folder(current.ref) / "revisions").glob("*.json")):
                    digest = path.stem.split("-", 1)[-1]
                    if not records._HASH.fullmatch(digest):
                        continue
                    value = store.by_hash("mirror", current.ref, digest)
                    ready = (value.record["data"].get("report") or {}).get("ready")
                    if not ready or ready["fingerprint"] in seen:
                        continue
                    seen.add(ready["fingerprint"])
                    inventory = indexes.load(store, "mirror", ready)
                    store.read_assets("mirror", [item["asset"] for item in inventory["files"]])

                    for item in sorted(inventory["files"], key=lambda item: (item["name"] == "manifest.json", item["name"])):
                        asset = item["asset"]
                        result.append({"src": asset["workspace"] + "/" + asset["path"],
                            "dest": "WAAM runs/" + current.ref.id + "/" + ready["fingerprint"] + "/" + item["name"],
                            "sha256": asset["sha256"], "bytes": asset["byte_length"]})
    return result
