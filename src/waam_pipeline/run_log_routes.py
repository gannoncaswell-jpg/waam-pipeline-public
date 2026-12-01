from __future__ import annotations

import csv
import io
import json
import sys

from . import (cell_arc_log, human_log_compat, record_store, run_drafts, run_log_figures, run_log_postgres, run_log_store,
               run_ocr, run_packets, run_workbook_sync, run_workbooks, runs, stage2_lock)
from .run_packet_pdf import RendererUnavailable

_READS = ("list", "detail", "export", "pinned", "packets", "packet-pdf", "scans", "scan", "scan-crop", "workbooks",
          "workbook-syncs", "drafts", "cell", "cell-series", "cell-csv", "cell-file", "file", "record",
          "build-runs", "weld-data-log", "width-file")
_DRAFT_WRITES = ("draft-dismiss", "draft-restore", "draft-file", "draft-start")
_WORKBOOKS = ("workbook", "workbooks", "workbook-retire", "workbook-syncs")

SYNC_METHODS = {"pull": "GET", "verify": "POST", "push": "POST", "packets": "POST", "packets/pdf": "GET"}
SYNC_ACTIONS = {"pull": "pull", "verify": "verify", "push": "push", "packets": "packet-issue",
                "packets/pdf": "packet-pdf"}
SYNC_BODY_LIMITS = {"verify": 1024 * 1024, "push": 256 * 1024, "packets": 4096}
_SCANS = ("scans", "scan", "scan-crop", "scan-upload", "scan-confirm", "scan-discard")


def log_failure(action: str, exc: BaseException) -> None:


    causes = []
    while exc is not None and len(causes) < 5:
        causes.append(f"{type(exc).__name__}: {exc}")
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    print(f"[waam] run-log {action} failed: {run_log_postgres.redact(' <- '.join(causes))}",
          file=sys.stderr, flush=True)


def _spreadsheet_value(value):

    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def export_csv(record: dict) -> bytes:

    setup = record.get("setup") or {}
    identity = {key: record.get(key) for key in
                ("run", "name", "operator", "started_at", "finished_at", "status", "outcome", "data_class")}
    setup_keys = ("specimen_id", "substrate_id", "material", "wire_material", "wire_diameter_mm",
                  "shielding_gas", "gas_flow_l_min", "travel_mm_min", "wire_feed_m_min", "voltage_v",
                  "ctwd_mm", "arc_file")
    setup_fields = {"setup_" + key: setup.get(key) for key in setup_keys}
    layers = record.get("layer_log") or [{}]
    layer_keys = ("layer", "pass", "unit", "pre_weld", "readings", "park_travel_s_est",
                  "height_mm", "height_source", "width_mm", "current_a", "voltage_v")
    if any("arc_time_s" in layer for layer in layers):
        layer_keys += ("arc_time_s",)
    if any("readings_basis" in layer for layer in layers):
        layer_keys += ("readings_basis",)
    if any("interpass_held" in layer for layer in layers):
        layer_keys += ("interpass_held",)
    layer_keys += ("note", "at")
    fields = [*identity, *setup_fields, *layer_keys]
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    for layer in layers:
        row = {**identity, **setup_fields, **{key: layer.get(key) for key in layer_keys}}
        row["readings"] = json.dumps(layer.get("readings") or {}, sort_keys=True)
        if "interpass_held" in layer:
            row["interpass_held"] = "true" if layer["interpass_held"] else "false"
        writer.writerow({key: _spreadsheet_value(value) for key, value in row.items()})
    return output.getvalue().encode("utf-8-sig")


def _stage2_cleared_finish(root, run_id, obj: dict) -> tuple[str, dict] | None:


    try:
        workspace = run_log_store._locate(root, run_id)
        record = runs.load(root, workspace, run_id)
    except (OSError, ValueError, LookupError):
        return None
    if record.get("status") != "open":
        return None
    box = stage2_lock.cleared_finish_rule(root, workspace, record, pendant_checked=obj.get("pendant_checked") is True)
    return None if box is None else (workspace, box)


def reporting_csv(root, actor: str, dataset: str) -> bytes:

    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=run_log_store.reporting_fields(dataset))
    writer.writeheader()
    try:
        rows = run_log_store.reporting_rows(root, actor, dataset)
    except run_log_store.CatalogError as exc:

        log_failure(f"excel {dataset}", exc)
        raise
    for row in rows:
        writer.writerow({key: _spreadsheet_value(value) for key, value in row.items()})
    return output.getvalue().encode("utf-8-sig")


def _packet_request(handler) -> dict:
    obj = json.loads(handler._read_run_body(4096))
    if not isinstance(obj, dict):
        raise ValueError("Send a JSON object.")
    return obj


def issue_packet(root, actor: str, obj: dict, *, admin: bool, key_path) -> dict:

    if set(obj) - {"run", "layers", "units", "first_layer"}:
        raise ValueError("A packet takes run, layers, units and first_layer only.")
    return run_packets.issue(root, actor, run=obj.get("run"), layers=obj.get("layers"), units=obj.get("units"),
                             first_layer=obj.get("first_layer", 0), admin=admin, key_path=key_path)


def _packets(handler, root, actor: str, action: str, query: dict, *, admin: bool, key_path):
    if action == "packets":
        return run_packets.list_packets(root, actor, run=query.get("run", [""])[0] or None, admin=admin,
                                        every=query.get("all", [""])[0] == "1")
    if action == "packet-pdf":
        body, name = run_packets.packet_pdf(root, actor, query.get("serial", [""])[0], admin=admin,
                                            key_path=key_path)
        handler._send(200, body, "application/pdf",
                      extra={"Content-Disposition": f'attachment; filename="{name}"'})
        return None
    obj = _packet_request(handler)
    if action == "packet-issue":
        return {"packet": issue_packet(root, actor, obj, admin=admin, key_path=key_path)}
    if set(obj) != {"serial", "reason"}:
        raise ValueError("Voiding takes the packet serial and a reason.")
    return {"packet": run_packets.void(root, actor, obj["serial"], reason=obj["reason"], admin=admin)}


def _scans(handler, root, actor: str, action: str, query: dict, *, admin: bool, key_path):

    draft = query.get("id", [""])[0]
    if action == "scans":
        return run_ocr.list_drafts(root, actor, admin=admin)
    if action == "scan":
        return {"draft": run_ocr.view(root, actor, draft, admin=admin)}
    if action == "scan-crop":
        body = run_ocr.crop(root, actor, draft, query.get("name", [""])[0], admin=admin)
        handler._send(200, body, "image/png", extra={"Content-Disposition": "inline"})
        return None
    if action == "scan-upload":
        run_ocr.admit(root, actor, key_path=key_path)
        body = handler._read_run_body(run_ocr.MAX_UPLOAD_BYTES)
        return {"draft": run_ocr.upload(root, actor, body, query.get("name", [""])[0], key_path=key_path,
                                        admin=admin)}
    obj = json.loads(handler._read_run_body(262144))
    if not isinstance(obj, dict):
        raise ValueError("Send a JSON object.")
    if action == "scan-discard":
        if set(obj) != {"id"}:
            raise ValueError("Discarding takes the draft id only.")
        return run_ocr.discard(root, actor, obj["id"], admin=admin)
    allowed = {"id", "page", "run", "revision", "values", "acknowledged", "replace", "replace_rows", "note"}
    if set(obj) - allowed or not {"id", "page", "revision", "values", "acknowledged"} <= set(obj):
        raise ValueError("Confirming takes id, page, run, revision, values, acknowledged, replace, replace_rows "
                         "and note.")
    return run_ocr.confirm(root, actor, obj["id"], obj["page"], run=obj.get("run"), revision=obj["revision"],
                           values=obj["values"], acknowledged=obj["acknowledged"], replace=obj.get("replace", False),
                           replace_rows=obj.get("replace_rows", []), note=obj.get("note", ""), admin=admin,
                           key_path=key_path)


def refresh_workbooks_quietly(root, action: str) -> None:


    try:
        run_workbooks.refresh_projection(root)
    except (OSError, ValueError) as exc:
        log_failure(f"{action} projection", exc)


def _workbooks(handler, root, actor: str, action: str, query: dict, *, admin: bool, server):
    if action == "workbook":
        body, name, _ = run_workbooks.issue_copy(root, actor, server=server)
        refresh_workbooks_quietly(root, action)
        handler._send(200, body, run_workbooks.XLSM_TYPE,
                      extra={"Content-Disposition": f'attachment; filename="{name}"'})
        return None
    if action == "workbooks":
        return run_workbooks.list_copies(root, actor, admin=admin, every=query.get("all", [""])[0] == "1")
    if action == "workbook-syncs":
        if not admin:
            handler._json(403, {"ok": False, "error": "administrators only"})
            return None
        limit = query.get("limit", ["100"])[0] or "100"
        if not limit.isdigit() or len(limit) > 3:
            raise ValueError("Choose a limit from 1 to 500.")
        return {"syncs": run_workbooks.syncs(root, workbook=query.get("workbook", [""])[0], limit=int(limit))}
    obj = _packet_request(handler)
    if set(obj) != {"workbook_id", "reason"}:
        raise ValueError("Retiring takes the workbook copy id and a reason.")
    result = {"workbook": run_workbooks.retire_copy(root, actor, obj["workbook_id"], reason=obj["reason"],
                                                    admin=admin)}
    refresh_workbooks_quietly(root, action)
    return result


def _drafts(handler, root, workspace: str, actor: str, action: str, query: dict, *, admin: bool, owners):

    known = {"admin": admin, "owners": owners() if callable(owners) else owners, "workspace": workspace}
    if action == "drafts":
        draft = query.get("draft", [""])[0]
        if draft:
            return {"draft": run_drafts.get_draft(root, actor, draft, **known)}
        listing = run_drafts.list_drafts(root, actor, **known)
        return {"count": listing["count"]} if query.get("summary", [""])[0] == "1" else listing
    obj = _packet_request(handler)
    if action == "draft-dismiss":
        if set(obj) - {"draft", "reason", "text"} or "draft" not in obj:
            raise ValueError("Dismissing takes the draft, a reason and optional text.")
        return {"draft": run_drafts.dismiss(root, actor, obj["draft"], reason=obj.get("reason"),
                                            text=obj.get("text"), **known)}
    if action == "draft-restore":
        if set(obj) != {"draft"}:
            raise ValueError("Restoring takes the draft only.")
        return {"draft": run_drafts.restore(root, actor, obj["draft"], **known)}
    if action == "draft-start":
        if set(obj) != {"draft"}:
            raise ValueError("Starting a run takes the draft only.")
        return run_drafts.start_run_from_draft(root, workspace, actor, obj["draft"], admin=admin,
                                               owners=known["owners"])
    if set(obj) != {"draft", "run"}:
        raise ValueError("Adding to a run takes the draft and the run.")
    return run_drafts.file_draft(root, actor, obj["draft"], obj["run"], **known)


def _cell(handler, root, actor: str, action: str, query: dict, *, owners) -> dict | None:

    run_id = query.get("run", [""])[0]
    if human_log_compat.enabled():
        if action == "cell":
            return human_log_compat.cell(root, actor, run_id, steady=True)
        key = query.get("run_key" if action == "cell-series" else "key", [""])[0]
        run_id = human_log_compat.source_run(root, actor, run_id, key)
    if action == "cell":
        return run_drafts.cell_view(root, actor, run_id, owners=owners() if callable(owners) else owners, steady=True)
    if action == "cell-series":
        return run_drafts.cell_series(root, actor, run_id, query.get("run_key", [""])[0])
    key = query.get("key", [""])[0]
    if action == "cell-csv":
        body, name = run_drafts.cell_csv(root, actor, run_id, key)
        kind = "text/csv; charset=utf-8"
    else:
        body, name = run_drafts.cell_file(root, actor, run_id, key, query.get("phase", [""])[0],
                                          query.get("path", [""])[0])
        kind = "application/octet-stream"
    handler._send(200, body, kind, extra={"Content-Disposition": f'attachment; filename="{name}"'})
    return None


_NOT_FILED = {"finished": "not filed: the run is finished; Finish filed its copy",
              "build": "not filed: this run belongs to a saved build; download it from the build's runs",
              "failed": "not filed: the run archive could not take the copy",
              "manage": "not filed: only the run owner, a collaborator or an administrator files a copy",
              "human": "not filed: a log keeps no copy in an archive folder; download it",
              "oversize": "not filed: larger than the run archive's single-file limit"}


def _may_file(record: dict, actor: str, admin: bool) -> bool:


    if run_log_store._can_manage(record, actor, admin):
        return True
    return actor.strip().casefold() in {str(email).strip().casefold() for email in record.get("collaborators") or []}


def _file_weld_data_log(root, actor: str, record: dict, body: bytes, query: dict, *, admin=False) -> str:


    from . import build_routes, record_store, run_contexts, weld_data_log
    workspace = record["workspace"]
    if record.get("status") != "open":
        return _NOT_FILED["finished"]
    if len(body) > runs.MAX_FILE_BYTES:
        return _NOT_FILED["oversize"]
    try:
        if runs._bound(root, workspace, record["run"]):
            if "build_id" not in query:
                return _NOT_FILED["build"]
            store = build_routes.store_for(root, workspace, actor)
            build_ref = record_store.Ref(workspace, "build", query["build_id"][0])
            with run_contexts.RunContexts(store).derived_report(actor, build_ref, record["run"]):
                return weld_data_log.file_copy(root, workspace, record, body)
        if not _may_file(record, actor, admin):
            return _NOT_FILED["manage"]
        return weld_data_log.file_copy(root, workspace, record, body)
    except (run_contexts.NoOpenRun, record_store.Conflict, record_store.RecoveryRequired,
            PermissionError, FileNotFoundError, ValueError, OSError) as exc:
        log_failure("weld data log filing", exc)
        return _NOT_FILED["failed"]


_PDF_MAX_IMAGES = 80
_PDF_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_PDF_MAX_TOTAL_IMAGE_BYTES = 32 * 1024 * 1024


def _pdf_images(root, actor, record, units, *, admin=False):
    from . import interpass, weld_data_log

    admitted = {item["name"]: item for item in record.get("files", [])
                if isinstance(item, dict) and isinstance(item.get("name"), str)}
    references = []
    for cycle in record.get("cycles") or []:

        hold = isinstance(cycle.get("stage2"), dict)
        for field, stage, label in (("t_before", "before-interpass", "Stage 2 hold entry" if hold else "READ TEMP 1"),
                                     ("t_after", "after-interpass", "Stage 2 hold exit" if hold else "READ TEMP 2")):
            reading = interpass._pick_cycle_reading(record, cycle, field, stage)
            if reading:
                references.append((reading, f"Cycle {cycle.get('cycle', '')} / {label}"))
    for reading in record.get("temperatures") or []:
        if isinstance(reading, dict) and not reading.get("voided"):
            label = reading.get("stage") or "Temperature observation"
            if reading.get("cycle") is not None:
                label = f"Cycle {reading['cycle']} / {label}"
            references.append((reading, label))
    read = human_log_compat.file if human_log_compat.enabled() else run_log_store.read_run_file
    images, seen, skipped, total = [], set(), 0, 0
    imperial = units == "imperial"
    for reading, label in references:
        name = reading.get("image")
        if (reading.get("voided") or not isinstance(name, str) or name in seen
                or name not in admitted or not name.lower().endswith((".png", ".jpg", ".jpeg"))
                or "raw16" in name.lower()):
            continue
        seen.add(name)
        declared = admitted[name].get("bytes", admitted[name].get("size"))
        if (len(images) >= _PDF_MAX_IMAGES - 1
                or (isinstance(declared, int) and declared > _PDF_MAX_IMAGE_BYTES)
                or total >= _PDF_MAX_TOTAL_IMAGE_BYTES):
            skipped += 1
            continue
        try:
            body, _name, _media = read(root, actor, record["run"], name, admin=admin)
        except PermissionError:
            raise
        except OSError:
            skipped += 1
            continue
        if len(body) > _PDF_MAX_IMAGE_BYTES or total + len(body) > _PDF_MAX_TOTAL_IMAGE_BYTES:
            skipped += 1
            continue
        total += len(body)
        caption = str(label)
        value = reading.get("value_c")
        if weld_data_log._finite(value):
            converted = value * 9 / 5 + 32 if imperial else value
            caption += f" / {converted:.1f} " + ("deg F" if imperial else "deg C")
        estimated = reading.get("source") == "estimate" or reading.get("basis") == "estimate"
        caption += " / estimate" if estimated else " / recorded"
        uncertainty = reading.get("plus_minus_c")
        if weld_data_log._finite(uncertainty):
            converted = uncertainty * 9 / 5 if imperial else uncertainty
            caption += f" +/- {converted:g} " + ("deg F" if imperial else "deg C")
        if reading.get("at"):
            caption += " / " + str(reading["at"])
        if reading.get("calibration"):
            caption += " / calibration " + str(reading["calibration"])
        images.append({"body": body, "caption": caption,
                       "metadata": {"name": name, **{key: reading.get(key) for key in
                                    ("cycle", "stage", "at", "source", "value_c", "plus_minus_c", "calibration")}}})
    if skipped:
        images.insert(0, {"body": b"", "caption": f"{skipped} referenced thermal image(s) unavailable or omitted by report limits.",
                          "metadata": {"omitted_images": skipped}})
    return images


def _weld_data_log(handler, root, actor: str, query: dict, *, admin: bool, scoped_ids) -> None:

    from . import weld_data_log
    run_id = query.get("run", [""])[0]
    units = query.get("units", ["imperial"])[0] or "imperial"
    output_format = query.get("format", ["csv"])[0] or "csv"
    if output_format not in ("csv", "pdf", "zip"):
        raise ValueError("The Weld Data Log downloads as CSV, PDF or ZIP.")
    if output_format != "csv" and query.get("file", [""])[0] == "1":
        raise ValueError(f"{output_format.upper()} reports are downloads only; omit file=1.")
    if units not in weld_data_log.UNITS:
        raise ValueError("units must be imperial or metric")
    if scoped_ids is not None and run_id not in scoped_ids:
        raise FileNotFoundError(run_id)
    human = human_log_compat.enabled()
    try:
        if human:


            record, figures = weld_data_log.gather_log(root, actor, run_id, admin=admin, include_record_source=True)
        else:
            from . import stage2_evidence
            detail = run_log_store.get_run(root, actor, run_id, admin=admin)
            record = detail["record"]

            record = stage2_evidence.project(root, record["workspace"], record)
            figures = weld_data_log.gather(root, record["workspace"], record, actor=actor)
            figures["record_source"] = weld_data_log.record_source(detail)
    except weld_data_log.Unavailable as exc:
        raise cell_arc_log.StoreUnavailable(str(exc)) from exc
    if output_format == "zip":
        extra = {"Content-Disposition": f'attachment; filename="{record["run"]}_reading_tables.zip"'}
        if scoped_ids is not None:
            extra["X-Waam-Build-Scoped"] = "1"
        handler._send(200, weld_data_log.tables_zip(record, figures), "application/zip", extra=extra)
        return
    if output_format == "pdf":
        from . import weld_run_report
        try:
            body = weld_run_report.render(record, figures, units=units,
                                          reading_tables=weld_data_log.tables_zip(record, figures),
                                          images=_pdf_images(root, actor, record, units, admin=admin))
        except weld_run_report.RendererUnavailable as exc:
            raise RendererUnavailable("PDF reports are temporarily unavailable on this server.") from exc
        extra = {"Content-Disposition": f'attachment; filename="{record["run"]}_weld_report_{units}.pdf"'}
        if scoped_ids is not None:
            extra["X-Waam-Build-Scoped"] = "1"
        handler._send(200, body, "application/pdf", extra=extra)
        return
    body = weld_data_log.build(record, figures, units=units)
    extra = {"Content-Disposition": f'attachment; filename="{weld_data_log.download_name(record["run"], units)}"'}
    if scoped_ids is not None:
        extra["X-Waam-Build-Scoped"] = "1"
    if query.get("file", [""])[0] == "1":
        if human:
            extra["X-Waam-Filed"] = _NOT_FILED["human"]
        else:

            filed = body if units == "imperial" else weld_data_log.build(record, figures)
            extra["X-Waam-Filed"] = _file_weld_data_log(root, actor, record, filed, query, admin=admin)
    handler._send(200, body, "text/csv; charset=utf-8", extra=extra)


def _build_ids(root, workspace, actor, query):
    from . import build_routes
    ids = build_routes.build_run_ids(root, workspace, actor, query["build_id"][0])
    if not human_log_compat.enabled():
        return ids
    from . import record_store
    store = build_routes.store_for(root, workspace, actor)
    build = store.read(actor, record_store.Ref(workspace, "build", query["build_id"][0]))
    if build is None:
        raise FileNotFoundError("Build not found")
    target = build.record["data"]["active_log_ref"]
    service = human_log_compat.service_for(root, actor)
    result = set(ids)
    for value in service.all(actor):
        if (value.ref.as_dict() == target or any(link["active"] and link["archive"]["run"] in ids
                for link in value.record["data"]["links"])):
            result.add(value.ref.id)
            result.add(human_log_compat.projection(service, actor, value)["run"])
    return frozenset(result)


def build_run_counts(root, workspace, actor) -> dict[str, int]:


    from . import build_routes, run_history
    try:
        store = build_routes.store_for(root, workspace, actor)
    except ValueError:
        return {}
    counts: dict[str, int] = {}
    deleted = run_history.excluded(root)
    for item in store.list(actor, workspace, "run-context"):
        if item.record["data"].get("state") == "prepared":
            continue
        if item.ref.id in deleted:
            continue
        build = item.record["data"]["build_ref"]["id"]
        counts[build] = counts.get(build, 0) + 1
    return counts


def dispatch(handler, root, workspace: str, action: str, query: dict, *, admin=False, commit=None,
             packet_key=None, workbook_server=None, owners=None):


    who = getattr(handler, "waam_who", None) or {}
    actor = who.get("email")
    if not actor or who.get("guest") or workspace.startswith("guest-"):
        handler._json(403, {"ok": False, "error": "Sign in to use run logs."})
        return
    try:
        run_id = query.get("run", [""])[0]
        if action in ("drafts", *_DRAFT_WRITES):
            result = _drafts(handler, root, workspace, actor, action, query, admin=admin, owners=owners)
        elif action in ("cell", "cell-series", "cell-csv", "cell-file"):
            result = _cell(handler, root, actor, action, query, owners=owners)
            if result is None:
                return
        elif action == "record":
            if "build_id" in query and run_id not in _build_ids(root, workspace, actor, query):
                raise FileNotFoundError(run_id)
            result = run_log_figures.record_view(root, actor, run_id, query, admin=admin,
                                                 owners=owners() if callable(owners) else owners)
            if "build_id" in query:
                result["build_scoped"] = True
        elif action == "build-runs":
            result = {"counts": build_run_counts(root, workspace, actor)}
        elif action == "pinned":
            result = {"pinned": runs.pinned(root, workspace)}
            if "build_id" in query:
                if result["pinned"] and result["pinned"]["run"] not in _build_ids(root, workspace, actor, query):
                    result["pinned"] = None
                result["build_scoped"] = True
        elif action == "list":
            deleted = query.get("deleted", ["0"])[0]
            if deleted not in ("0", "1"):
                raise ValueError("invalid deleted-run filter")
            if human_log_compat.enabled() and deleted == "1":
                raise ValueError("Deleted archives are managed in the archive run list.")
            listing = human_log_compat.listing if human_log_compat.enabled() else run_log_store.list_runs
            result = {"runs": listing(
                root, actor, admin=admin, search=query.get("search", [""])[0],
                status=query.get("status", [""])[0], **({"deleted": deleted == "1"} if not human_log_compat.enabled() else {}))}
            if "build_id" in query:
                ids = _build_ids(root, workspace, actor, query)
                result["runs"] = [row for row in result["runs"] if row["run"] in ids]
                result["build_scoped"] = True
        elif action in ("detail", "export"):
            if "build_id" in query and run_id not in _build_ids(root, workspace, actor, query):
                raise FileNotFoundError(run_id)
            read = human_log_compat.get if human_log_compat.enabled() else run_log_store.get_run
            result = read(root, actor, run_id, admin=admin)
            if "build_id" in query:
                result["build_scoped"] = True
            if action == "export":
                handler._send(200, export_csv(result["record"]), "text/csv; charset=utf-8",
                              extra={"Content-Disposition": f'attachment; filename="{run_id}_measurements.csv"'})
                return
        elif action == "weld-data-log":
            _weld_data_log(handler, root, actor, query, admin=admin,
                           scoped_ids=_build_ids(root, workspace, actor, query) if "build_id" in query else None)
            return
        elif action == "file":
            fname = query.get("file", [""])[0] or query.get("name", [""])[0]
            read_file = human_log_compat.file if human_log_compat.enabled() else run_log_store.read_run_file
            body, name, media = read_file(root, actor, run_id, fname, admin=admin)
            disp = "inline" if media == "image/png" else "attachment"
            handler._send(200, body, media, extra={"Content-Disposition": f'{disp}; filename="{name}"'})
            return
        elif action == "add":

            read = human_log_compat.get if human_log_compat.enabled() else run_log_store.get_run
            read(root, actor, run_id, admin=admin)
            kind = query.get("kind", [""])[0]
            if kind not in ("attachment", "arcmon"):
                raise ValueError("Choose attachment or arcmon for the upload.")
            attachment = {"body": handler._read_run_body(25 * 1024 * 1024), "name": query.get("name", [""])[0],
                          "kind": "ARCMON" if kind == "arcmon" else "ATTACH"}
            if human_log_compat.enabled():
                result = human_log_compat.attach(root, actor, run_id, query.get("revision", [""])[0], **attachment, admin=admin)
            else:
                result = run_log_store.update_run(root, actor, run_id, admin=admin,
                    revision=query.get("revision", [""])[0], action="add", data=attachment)
        elif action in ("packets", "packet-pdf", "packet-issue", "packet-void"):
            result = _packets(handler, root, actor, action, query, admin=admin, key_path=packet_key)
            if result is None:
                return
        elif action in _SCANS:
            result = _scans(handler, root, actor, action, query, admin=admin, key_path=packet_key)
            if result is None:
                return
        elif action in _WORKBOOKS:
            result = _workbooks(handler, root, actor, action, query, admin=admin, server=workbook_server)
            if result is None:
                return
        elif action in ("pin", "unpin"):
            obj = json.loads(handler._read_run_body(4096))
            if not isinstance(obj, dict) or set(obj) - {"run"}:
                raise ValueError("Send a JSON object with only run.")
            selected = obj.get("run")
            if action == "pin":
                runs._run_id(selected)
                found = run_log_store.run_workspace(root, selected)
                if found is None:
                    raise FileNotFoundError("Run not found.")
                if found != workspace:
                    raise ValueError("You can only pin a run from your own workspace.")
                runs.pin(root, workspace, selected, by=actor)
            else:
                if selected is not None:
                    runs._run_id(selected)
                runs.unpin(root, workspace, selected)
            result = {"pinned": runs.pinned(root, workspace)}
        elif action == "width-file":
            from . import width_records
            if "build_id" in query and run_id not in _build_ids(root, workspace, actor, query):
                raise FileNotFoundError(run_id)
            filename = query.get("file", [""])[0]
            body = width_records.read_file(root, actor, run_id, filename)
            handler._send(200, body, "application/json", extra={"Content-Disposition": f'attachment; filename="{filename}"'})
            return
        elif action in ("width-record", "width-void"):
            from . import width_records
            obj = json.loads(handler._read_run_body(8192))
            required = {"run", "revision", "history_revision"}
            required |= {"plan_id", "cell_run_key"} if action == "width-record" else {"observation_id", "reason"}
            optional = {"calibration_id"} if action == "width-record" else set()
            if type(obj) is not dict or not required <= set(obj) or set(obj) - required - optional:
                raise ValueError("Send the run revisions and retained width source identities only.")
            run_id = obj.pop("run")
            if "build_id" in query and run_id not in _build_ids(root, workspace, actor, query):
                raise FileNotFoundError(run_id)
            command = width_records.record_capture if action == "width-record" else width_records.void
            result = command(root, actor, run_id, admin=admin, **obj)
        elif action in ("trash", "restore-trash"):
            from . import run_trash
            if not admin:
                raise run_log_store.ManageRefused("Only an administrator can manage Run Trash.")
            if human_log_compat.enabled():
                raise ValueError("Run Trash applies to archive runs, not independent human logs.")
            if "build_id" in query and run_id not in _build_ids(root, workspace, actor, query):
                raise FileNotFoundError(run_id)
            obj = json.loads(handler._read_run_body(8192))
            required = {"revision", "history_revision", "trash_revision", "operation_id", "reason", "confirmation"}
            if type(obj) is not dict or set(obj) != required:
                raise ValueError("Send the current revisions, operation ID, reason and run ID confirmation.")
            result = run_trash.change(root, actor, run_id, action=action, admin=admin, **obj)
        elif action in ("delete-empty", "restore"):
            from . import run_history
            if human_log_compat.enabled():
                raise ValueError("These controls apply to archive runs.")
            if "build_id" in query and run_id not in _build_ids(root, workspace, actor, query):
                raise FileNotFoundError(run_id)
            obj = json.loads(handler._read_run_body(4096))
            required = {"revision", "history_revision", "operation_id", "reason"}
            if type(obj) is not dict or set(obj) != required:
                raise ValueError("Send the current run/history revisions, operation ID and reason.")
            result = run_history.change(root, actor, run_id, action=action, admin=admin, **obj)
        elif action in ("start", "update"):
            obj = json.loads(handler._read_run_body(65536))
            if not isinstance(obj, dict):
                raise ValueError("Send a JSON object.")
            pin_started = obj.get("pin", False)
            if action == "start" and type(pin_started) is not bool:
                raise ValueError("pin must be true or false.")
            if human_log_compat.enabled():
                if action == "start":
                    if pin_started or obj.get("draft") is not None:
                        raise ValueError("Create the log, then link the archive in its sources. Log creation does not file exports.")
                    result = human_log_compat.create(root, workspace, actor, name=obj.get("name"),
                        setup=obj.get("setup"), collaborators=obj.get("collaborators"),
                        operation_id=obj.get("operation_id"), identity=obj.get("id"))
                else:
                    result = human_log_compat.update(root, actor, run_id, admin=admin, revision=obj.get("revision"),
                                                     action=obj.get("action"), data=obj.get("data"))
            elif action == "start" and obj.get("draft") is not None:
                result = run_drafts.start_from_draft(
                    root, workspace, actor, obj["draft"], name=obj.get("name"), setup=obj.get("setup"),
                    collaborators=obj.get("collaborators"), commit=commit, admin=admin,
                    owners=owners() if callable(owners) else owners)
            elif action == "start":
                result = run_log_store.create_run(
                    root, workspace, actor, name=obj.get("name"), setup=obj.get("setup"),
                    collaborators=obj.get("collaborators"), commit=commit)
            else:
                cleared = _stage2_cleared_finish(root, run_id, obj) if obj.get("action") == "finish" else None
                result = run_log_store.update_run(
                    root, actor, run_id, admin=admin, revision=obj.get("revision"),
                    action=obj.get("action"), data=obj.get("data"), stage2_cleared=cleared is not None)
                if cleared is not None:

                    stage2_lock.note_cleared_finish(root, workspace=cleared[0], run=run_id, actor=actor,
                                                    box=cleared[1], pendant_checked=obj.get("pendant_checked") is True,
                                                    via="run-logs")
            if action == "start" and pin_started:
                runs.pin(root, workspace, result["record"]["run"], by=actor)
        else:
            handler._json(404, {"ok": False, "error": "Unknown run-log action."})
            return
        handler._json(200, {"ok": True, **result})
    except (BrokenPipeError, ConnectionResetError):
        return
    except stage2_lock.Refused as exc:
        handler._json(exc.status, {**exc.extra, "ok": False, "reason": exc.reason, "error": str(exc)})
    except (run_log_store.ConflictError, record_store.Conflict) as exc:
        handler._json(409, {"ok": False, "error": str(exc)})
    except run_log_store.ManageRefused as exc:
        handler._json(403, {"ok": False, "error": str(exc)})
    except (run_packets.LimitError, run_ocr.OcrBusy, run_workbooks.LimitError) as exc:
        handler._json(429, {"ok": False, "error": str(exc)})
    except (run_packets.KeyUnavailable, run_ocr.OcrUnavailable, run_workbooks.Unavailable) as exc:

        log_failure(action, exc)
        handler._json(503, {"ok": False, "error": str(exc)})
    except cell_arc_log.StoreUnavailable as exc:
        log_failure(action, exc)
        handler._json(503, {"ok": False, "error": "The cell's arc data can't be read right now. Nothing was "
                            "changed. Try again in a moment."})
    except (PermissionError, FileNotFoundError) as exc:
        if action.startswith("cell"):
            error = "Run or cell run not found."
        elif action.startswith("draft") or isinstance(exc, run_drafts.NotFound):
            error = "Draft not found. It may already be filed, linked or older than 60 days."
        elif action.startswith("scan"):
            error = "Scan draft or run not found or not visible to your account."
        elif action.startswith("packet"):
            error = "Run or packet not found or not visible to your account."
        elif action.startswith("workbook"):
            error = "Workbook copy not found or not visible to your account."
        else:
            error = "Run not found."
        handler._json(404, {"ok": False, "error": error})
    except RendererUnavailable as exc:
        log_failure(action, exc)
        handler._json(503, {"ok": False, "error": str(exc)})
    except (ValueError, TypeError) as exc:
        handler._json(400, {"ok": False, "error": str(exc)})
    except run_log_store.CatalogError as exc:
        log_failure(action, exc)
        if action in _READS:
            handler._json(503, {"ok": False, "error": "Run logs are unavailable: the SQL catalog could not be "
                                "read. Nothing was changed. Try again in a moment."})
        else:
            handler._json(500, {"ok": False, "save_uncertain": True, "error":
                               "The SQL catalog could not be refreshed. A save may already be recorded "
                               "in the archive. Reload and check the run before retrying."})
    except OSError as exc:
        log_failure(action, exc)
        handler._json(500, {"ok": False, "error": "Run logs could not be saved or read. Reload the run before retrying."})


def _sync_body(handler, limit: int) -> dict:
    kind = (handler.headers.get("Content-Type") or "").split(";", 1)[0].strip().casefold()
    if kind != "application/json":
        raise run_workbooks.SyncRefused(415, "Send the request as Content-Type: application/json.")
    obj = json.loads(handler._read_run_body(limit))
    if not isinstance(obj, dict):
        raise ValueError("Send a JSON object.")
    return obj


def _sync_context(action: str, query: dict, obj, result) -> dict:

    context = {"dataset": None, "run": None, "push_id": None, "rows": None}
    obj = obj if isinstance(obj, dict) else {}
    dataset = query.get("dataset", [""])[0] if action == "pull" else obj.get("dataset")
    if isinstance(dataset, str) and dataset in run_workbook_sync.FIELDS:
        context["dataset"] = dataset
    if action in ("packets", "packets/pdf"):
        context["dataset"] = "packets"
        packet = result.get("packet") if isinstance(result, dict) else None
        run = packet["run"] if packet else obj.get("run")
        if isinstance(run, str) and runs.RUN_RE.fullmatch(run):
            context["run"] = run
        if packet:
            context["rows"] = packet["row_count"]
    elif action == "push":
        if isinstance(obj.get("run"), str) and runs.RUN_RE.fullmatch(obj["run"]):
            context["run"] = obj["run"]
        if isinstance(obj.get("push_id"), str) and run_workbooks.PUSH_ID_RE.fullmatch(obj["push_id"]):
            context["push_id"] = obj["push_id"]
        context["rows"] = sum(len(obj[name]) for name in ("layers", "temperatures") if isinstance(obj.get(name), list))
    elif action == "verify" and isinstance(obj.get("rows"), list):
        context["rows"] = len(obj["rows"])
    elif action == "pull" and isinstance(result, dict):
        context["rows"] = len(result.get("rows") or [])
    return context


def _sync_detail(action: str, result) -> str:
    if action == "packets":
        packet = result["packet"]
        return f"ok {packet['serial']}, {packet['pages']} page{'s' if packet['pages'] != 1 else ''}"
    if action == "packets/pdf":
        return f"ok {result['serial']}"
    return "replayed" if result.get("replayed") else "ok"


def excel_sync(handler, root, account: str, action: str, method: str, query: dict, *, packet_key=None) -> int:


    name = SYNC_ACTIONS[action]
    writes = action in ("push", "packets")
    copy, obj, result, pdf = None, None, None, None
    headers = [handler.headers.get(header) for header in ("X-WAAM-Workbook", "X-WAAM-Release", "X-WAAM-Code-SHA256")]
    try:
        if method != SYNC_METHODS[action]:
            raise run_workbooks.SyncRefused(405, f"Use {SYNC_METHODS[action]} for a workbook {name}.")
        copy = run_workbooks.sync_copy(root, account, *headers)
        if action == "pull":
            result = run_workbook_sync.pull(root, account, query.get("dataset", [""])[0])
        elif action == "packets/pdf":
            pdf = run_packets.packet_pdf(root, account, query.get("serial", [""])[0], key_path=packet_key)
            result = {"serial": pdf[1].removesuffix(".pdf")}
        else:
            obj = _sync_body(handler, SYNC_BODY_LIMITS[action])
            if action == "verify":
                result = run_workbook_sync.verify(root, account, obj)
            elif action == "push":
                result = run_workbook_sync.push(root, account, copy, obj)
            else:
                result = {"packet": issue_packet(root, account, obj, admin=False, key_path=packet_key)}
        status, body = 200, {"ok": True, **result}
    except run_workbooks.SyncRefused as exc:
        status, body = exc.status, {"ok": False, "error": str(exc)}
    except run_packets.LimitError as exc:
        status, body = 429, {"ok": False, "error": str(exc)}
    except (run_packets.KeyUnavailable, RendererUnavailable) as exc:

        log_failure(f"excel-sync {name}", exc)
        status, body = 503, {"ok": False, "error": str(exc)}
    except run_workbook_sync.Unconfirmed as exc:
        log_failure(f"excel-sync {name}", exc)
        status, body = 500, {"ok": False, "save_uncertain": True, "error":
                             "The push reached the run archive but could not be confirmed. It may already be "
                             "recorded; pull before pushing again."}
    except run_log_store.CatalogError as exc:
        log_failure(f"excel-sync {name}", exc)
        if action == "packets":

            status, body = 500, {"ok": False, "save_uncertain": True, "error":
                                 "The packet may already be issued: the run catalog could not be refreshed. "
                                 "Check the packet list before issuing again."}
        else:

            status, body = 503, {"ok": False, "error": "Run logs are unavailable: the run catalog could not be "
                                 "read. Nothing was changed. Try again in a moment."}
    except run_log_store.ConflictError as exc:
        status, body = 409, {"ok": False, "error": str(exc)}
    except (PermissionError, FileNotFoundError):
        error = ("Run or packet not found or not visible to your account."
                 if action.startswith("packets") else "Run not found.")
        status, body = 404, {"ok": False, "error": error}
    except (ValueError, TypeError) as exc:
        status, body = 400, {"ok": False, "error": str(exc)}
    except RecursionError:
        status, body = 400, {"ok": False, "error": "The request nests too deeply."}
    except OSError as exc:
        log_failure(f"excel-sync {name}", exc)
        if writes:
            status, body = 500, {"ok": False, "save_uncertain": True,
                                 "error": f"The {'push' if action == 'push' else 'packet'} could not be confirmed; "
                                          f"{'pull' if action == 'push' else 'check the packet list'} before "
                                          "trying again."}
        else:
            status, body = 503, {"ok": False, "error": "Workbook sync is temporarily unavailable. Nothing was changed."}
    detail = _sync_detail(action, result) if status == 200 else body["error"]
    workbook, release, code = headers
    claimed = copy or {}
    try:
        run_workbooks.log_sync(
            root, account=account, action=name, status=status, detail=detail,
            workbook=workbook if isinstance(workbook, str) and run_workbooks.WORKBOOK_ID_RE.fullmatch(workbook) else None,
            release=claimed.get("release") or (
                release if isinstance(release, str) and run_workbooks.VERSION_RE.fullmatch(release) else None),
            code_sha256=claimed.get("code_sha256") or (
                code if isinstance(code, str) and run_workbooks.SHA256_RE.fullmatch(code) else None),
            **_sync_context(action, query, obj, result))
    except (OSError, ValueError) as exc:
        log_failure(f"excel-sync {name} audit", exc)

        if status == 200 and not writes:
            status, body, pdf = 503, {"ok": False, "error": "Workbook sync could not be recorded. Nothing was changed."}, None
    else:
        refresh_workbooks_quietly(root, f"excel-sync {name}")
    if pdf is not None:
        handler._send(200, pdf[0], "application/pdf", extra={"Content-Disposition": f'attachment; filename="{pdf[1]}"'})
    else:
        handler._json(status, body)
    return status
