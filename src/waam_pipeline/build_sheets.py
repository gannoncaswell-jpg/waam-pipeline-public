from __future__ import annotations

from copy import deepcopy

from . import build_records, human_log_compat as compat, human_logs, record_store as records
from . import run_contexts, run_log_store, run_packets, runs


def validate(value):
    build_records._fields(value, {"build", "layers", "units", "packet"})
    ref = records.Ref(**value["build"])
    if ref.kind != "build":
        raise ValueError("A sheet needs a build identity")
    run_packets._whole(value["layers"], "Layers", 1, run_packets.MAX_LAYERS)
    if value["units"] not in ("metric", "imperial"):
        raise ValueError("Invalid sheet units")
    if value["packet"] is not None:
        run_packets._serial(value["packet"])


def store_for(root, workspace, actor):
    total, personal = records.configured_limits()
    return records.Store(root, total_bytes=total, workspace_bytes=personal,
        authorize=lambda identity, action, ref: identity == actor and (ref.kind == "log" or ref.workspace == workspace),
        validators={**build_records.VALIDATORS, "log": human_logs.validate_log,
                    "run-context": run_contexts.validate_context})


def request(root, workspace, actor, operation_id, build_id, expected, layers, units):
    if not compat.enabled():
        raise ValueError("Paper sheets require the human-log service to be enabled.")
    actor = run_log_store._actor(actor)
    ref = records.Ref(workspace, "build", build_id)
    sheet = {"build": ref.as_dict(), "layers": layers, "units": units, "packet": None}
    validate(sheet)
    records._digest(expected)
    command = human_logs.Logs._request(actor, operation_id, "build-sheet", {
        "build": ref.as_dict(), "expected": expected, "layers": layers, "units": units})
    store = store_for(root, workspace, actor)
    with store._boundary():
        current = store.read(actor, ref)
        if current is None:
            raise FileNotFoundError("Build not found")
        path = root / records.TRANSACTIONS / operation_id
        records._no_links(path)
        if path.exists():
            prior = store._results(path, store._manifest(path))
            if (len(prior) != 2 or prior[0].ref != ref or prior[1].ref.kind != "log"
                    or prior[1].record["data"]["last_command"] != command):
                raise records.Conflict("Operation ID already used for another request")
            return prior[0]
        if current.sha256 != expected:
            raise records.Conflict("The build changed. Reload before adding its sheet.")
        if current.record["data"]["status"] != "draft":
            raise ValueError("This build is closed. Open its existing record or copy settings for another build.")
        if current.record["data"]["active_log_ref"] is not None:
            raise records.Conflict("This build already has a record. Open that record to print its sheet.")
        log_ref = records.Ref(workspace, "log", records.new_id("log"))
        data = deepcopy(current.record["data"])
        data["active_log_ref"] = log_ref.as_dict()
        log = {"name": data["name"], "owner": actor, "crew": [], "status": "open",
            "human": {key: {} if key == "setup" else [] for key in human_logs.HUMAN_FIELDS},
            "links": [], "selections": {}, "sources": [], "legacy": None, "issued": None,
            "amendment": [], "last_command": command, "finish": None, "build_sheet": sheet,
            "report": {"units": units, "request": None, "ready": None, "error": None}}
        return store.commit(actor, operation_id, [records.Change(ref, expected, data),
                                                  records.Change(log_ref, None, log)])[0]


def prepare(service, actor, value, *, key_path):


    sheet = value.record["data"].get("build_sheet")
    if sheet is None:
        return
    validate(sheet)
    root = service.store.root
    build_ref = records.Ref(**sheet["build"])
    store = store_for(root, build_ref.workspace, actor)


    service = human_logs.Logs(store)
    with store._boundary():
        build = store.read(actor, build_ref)
        if build is None or build.record["data"]["active_log_ref"] != value.ref.as_dict():
            raise records.Conflict("The sheet's build link changed; review its record before continuing.")
        contexts = [item for item in store.list(actor, build_ref.workspace, "run-context")
            if item.record["data"]["build_ref"]["id"] == build_ref.id]
        current = service._get(actor, value.ref)
        links = [link["archive"] for link in current.record["data"]["links"]
                 if link["active"] and link["role"] == "contributes"]
        ready_archives = [{"workspace": build_ref.workspace, "run": item.ref.id} for item in contexts
                          if item.record["data"]["state"] == "initialized"]
        if links and (len(links) != 1 or links[0] not in ready_archives):
            raise records.Conflict("This sheet has a different or unready source run; review its record.")
        if len(contexts) > 1:
            selected = [item for item in contexts if links == [{"workspace": build_ref.workspace, "run": item.ref.id}]]
            if len(selected) != 1:
                raise records.Conflict("This older build has multiple runs; select one of its runs in the record's Sources section.")
            contexts = selected
        if contexts and contexts[0].record["data"]["state"] == "initialized":
            archive = {"workspace": build_ref.workspace, "run": contexts[0].ref.id}
            if links and links != [archive]:
                raise records.Conflict("This sheet already has a different source run; review its record.")
            if not links:
                op = compat.operation(actor, value.ref.id, current.sha256, "build-sheet-source", archive)
                current = service.link(actor, op, value.ref, current.sha256, archive, "contributes",
                                       "Build setup sheet: this build's own run")[0]
    if current.record["data"]["build_sheet"]["packet"] is not None:
        return
    if key_path is None:
        raise ValueError("Paper signing key is not configured; the sheet request is retained.")


    with run_packets._registry_lock(root):
        packets = [record for record, _digest in run_packets._scan(root).records
                   if run_packets._belongs(record) == value.ref.id]
    if packets:
        matching = [record for record in packets if record["units"] == sheet["units"]
                    and record["layers"] == sheet["layers"] and record["first_layer"] == 0]
        if len(matching) != 1 or matching[0]["status"] == "void":
            raise records.Conflict("Paper packets already exist for this record; review them before issuing another.")
        serial = matching[0]["serial"]
    else:
        from . import human_log_packets
        packet = human_log_packets.issue(root, actor, value.ref.id, layers=sheet["layers"],
            units=sheet["units"], first_layer=0, admin=False, key_path=key_path, now=None)
        serial = packet["serial"]

    with run_packets._registry_lock(root):
        packet = run_packets._registered(root, serial)
    with service.store._boundary():
        latest = service._get(actor, value.ref)
        data = deepcopy(latest.record["data"])
        if data["build_sheet"]["packet"] is not None:
            return
        data["build_sheet"]["packet"] = serial
        data["human"]["packets"].append({"serial": serial, "nonce": packet["nonce"],
            "reserved": packet["reserved"], "form": packet["form"], "rev": packet["rev"],
            "layout": packet["layout"], "units": packet["units"], "pages": packet["pages"],
            "pdf_sha256": packet["pdf"]["sha256"], "bound_at": runs._now().isoformat(), "bound_by": actor})
        op = compat.operation(actor, value.ref.id, latest.sha256, "build-sheet-issued", {"serial": serial})
        service.store.commit(actor, op, [records.Change(value.ref, latest.sha256, data)])
