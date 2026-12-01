from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import re
import secrets
import threading

from .job_archive import safe_read
from .accounts import FileLockTimeout
from . import build_pipeline, build_records, build_sessions, event_hub, program_emission, program_records, record_store, run_contexts, runs, stl_library

GET_PATHS = ("/api/builds", "/api/builds/detail", "/api/setups", "/api/plates", "/api/installations",
             "/api/programs", "/api/programs/detail", "/api/programs/download", "/api/builds/open", "/api/builds/status")


RUN_READ_PATHS = ("/api/run", "/api/run-logs", "/api/run-logs/detail", "/api/run-logs/pinned",
                  "/api/run/cooling", "/api/run/decay", "/api/run-logs/record",
                  "/api/run-logs/weld-data-log", "/api/run-logs/build-runs", "/api/run-logs/width-file")


RUN_PAGE_PATHS = ("/run-logs/record", "/run-logs/runs", "/run-logs/run")


BUILD_SCOPED_GET_PATHS = ("/run-sheet", "/api/thermal-plan")


RUN_WRITE_PATHS = ("/api/cycle-import", "/api/run/cycle-applied", "/api/run/temperature", "/api/run/note",
                   "/api/run/layer-row", "/api/run/add", "/api/run/finish", "/api/var-dat",
                   "/api/reindex/setup", "/api/reindex/source", "/api/reindex/touches", "/api/reindex/preview")
RUN_NOT_LINKED = "Run entries for a saved build aren't available here yet; close the build (\u2039 Builds) to use this."


RUN_HISTORY_PATHS = ("/api/run-logs/delete-empty", "/api/run-logs/restore",
                     "/api/run-logs/width-record", "/api/run-logs/width-void")


def store_for(root, workspace, actor):

    total, personal = record_store.configured_limits()
    return record_store.Store(root, total_bytes=total, workspace_bytes=personal,
                              authorize=lambda identity, action, ref: identity == actor and ref.workspace == workspace,
                              validators={**build_records.VALIDATORS, "program": program_records.validate_program,
                                          "run-context": run_contexts.validate_context})


def build_run_ids(root, workspace, actor, build_id):

    try:
        store = store_for(root, workspace, actor)
        build_ref = record_store.Ref(workspace, "build", build_id)
    except ValueError:
        return frozenset()
    return frozenset(item.ref.id for item in store.list(actor, workspace, "run-context")
                     if item.record["data"]["build_ref"]["id"] == build_ref.id)
def run_builds(root, workspace, actor) -> dict[str, str] | None:


    try:
        store = store_for(root, workspace, actor)
        return {item.ref.id: item.record["data"]["build_ref"]["id"]
                for item in store.list(actor, workspace, "run-context")}
    except (ValueError, OSError):
        return None


_RUN_BUILDS: dict[tuple, dict[str, str | None]] = {}
_RUN_BUILDS_LOCK = threading.Lock()
_RUN_BUILDS_KEPT = 2048


def job_builds(root, workspace, actor, run_ids) -> dict[str, str | None] | None:

    key = (str(root), workspace, actor)
    with _RUN_BUILDS_LOCK:
        known = dict(_RUN_BUILDS.get(key, {}))
    missing = {run for run in run_ids if run not in known}
    if missing:
        found = run_builds(root, workspace, actor)
        if found is None:
            return None
        known.update({run: found.get(run) for run in missing})
        with _RUN_BUILDS_LOCK:
            cached = _RUN_BUILDS.setdefault(key, {})
            cached.update({run: known[run] for run in missing})
            if len(cached) > _RUN_BUILDS_KEPT:
                _RUN_BUILDS[key] = {run: known[run] for run in run_ids}
    return {run: known[run] for run in run_ids}


POST_PATHS = ("/api/builds/create", "/api/builds/save", "/api/builds/source", "/api/records/save",
              "/api/builds/copy", "/api/builds/sheet",
              "/api/builds/check", "/api/builds/replay", "/api/builds/revert", "/api/setups/check", "/api/records/source", "/api/programs/emit",
              "/api/builds/library-source", "/api/records/asset", "/api/programs/recover", "/api/builds/correct",
              "/api/builds/touch", "/api/builds/working", "/api/builds/working/discard", "/api/programs/cycle", "/api/programs/gcode", "/api/programs/ros2",
              "/api/programs/sense", "/api/programs/layer-touch", "/api/programs/reindex-touch", "/api/programs/reindex",
              "/api/programs/stage2-master", "/api/builds/layer-plan", "/api/builds/plate", "/api/builds/fit",
              "/api/builds/layer-history")
_KINDS = {"/api/builds": "build", "/api/setups": "setup", "/api/plates": "plate",
          "/api/installations": "installation"}


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("duplicate request field")
        result[key] = value
    return result


def _body(handler, fields):
    body = handler._read_run_body(record_store.MAX_REVISION_BYTES)
    value = json.loads(body, object_pairs_hook=_pairs)
    if type(value) is not dict or set(value) != set(fields):
        raise ValueError("invalid record command fields")
    return value


def _public(revision):
    return {"sha256": revision.sha256, "record": revision.record}


def _announce(workspace, result):


    record = result.get("record") if isinstance(result, dict) else None
    if (isinstance(record, dict) and record.get("schema") == "fred-build/1" and isinstance(record.get("id"), str)
            and isinstance(result.get("sha256"), str)):
        event_hub.publish("build", workspace=workspace, key=record["id"],
                          data={"id": record["id"], "sha256": result["sha256"]})


def dispatch(handler, root, workspace, path, method, query, *, runtime=None):


    who = getattr(handler, "waam_who", None) or {}
    if who.get("outcome") not in ("ok", "ok-sso", "ok-token") or who.get("guest") or workspace.startswith("guest-"):
        handler._json(403, {"ok": False, "error": "Workspace access is required."})
        return
    if query.get("ws", [None]) != [workspace]:
        handler._json(409, {"ok": False, "error": "Workspace changed. Reload before saving this draft."})
        return
    try:
        record_store.configured_limits()
    except ValueError as exc:
        handler._json(503, {"ok": False, "error": str(exc)})
        return
    actor = who.get("email") or "workspace:" + workspace
    try:
        store = store_for(root, workspace, actor)
        service = build_records.Builds(store)
        if method == "GET":
            if path in ("/api/builds/open", "/api/builds/status"):
                ref = record_store.Ref(workspace, "build", query.get("id", [""])[0])
                if runtime is None:
                    raise ValueError("session runtime unavailable")
                revision = store.read(actor, ref)
                if revision is None:
                    raise FileNotFoundError
                if path == "/api/builds/open":
                    page = build_sessions.page(runtime, store, actor, ref, email=who.get("email"),
                                               working=read_working(root, ref, revision.sha256))
                    handler._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
                    return
                with runtime._LOCK:
                    cached = runtime._STATES.get(runtime._state_key(workspace, ref.id)) or {}
                    result = {**_public(revision), "generation": cached.get("gen", 0),
                              "checked_revision": cached.get("build_revision_sha256")}
            elif path in _KINDS:
                result = {"records": [_row(root, revision, path) for revision in store.list(actor, workspace, _KINDS[path])]}
            elif path in ("/api/builds/detail", "/api/programs/detail"):
                ref = record_store.Ref(workspace, "program" if path.startswith("/api/programs") else "build",
                                       query.get("id", [""])[0])
                revision = store.read(actor, ref)
                if revision is None:
                    raise FileNotFoundError
                result = _public(revision)
            elif path == "/api/programs":
                ref = record_store.Ref(workspace, "build", query.get("build_id", [""])[0])
                if store.read(actor, ref) is None:
                    raise FileNotFoundError
                result = {"records": [_public(item) for item in store.list(actor, workspace, "program")
                                      if item.record["data"]["build_ref"]["id"] == ref.id]}
            elif path == "/api/programs/download":
                ref = record_store.Ref(workspace, "program", query.get("id", [""])[0])
                filename, body = program_records.Programs(store).download(actor, ref)
                program = store.read(actor, ref).record["data"]
                kind = program["request"]["kind"]
                job = program_records.controller_name(body) if kind in runs._JBI_KINDS else program["request"]["intent"]["query"]["name"]
                extension = {"GCODE": ".gcode", "ROS2-JOB": ".ros2.json"}.get(kind, ".JBI")
                media = "application/json" if kind == "ROS2-JOB" else "text/plain"
                handler._send(200, body, media + "; charset=utf-8", None, extra={
                    "Content-Disposition": f'attachment; filename="{job}{extension}"', "X-Waam-Job": job,
                    "X-Waam-Extension": extension,
                    "X-Waam-Artifact": ref.id, "X-Waam-Program-Token": program["token"],
                    "X-Waam-Run": filename})
                return
            else:
                raise ValueError("unknown record route")
        elif path == "/api/records/asset":
            obj = _body(handler, {"asset"})
            body = store.asset(actor, obj["asset"])
            handler._send(200, body, "application/octet-stream")
            return
        elif path == "/api/builds/layer-history":
            from . import layer_history


            obj = json.loads(handler._read_run_body(2 * layer_history.MAX_BYTES + 4096), object_pairs_hook=_pairs)
            if type(obj) is not dict or set(obj) != {"id", "expected", "generation", "raw"}:
                raise ValueError("invalid touch history command")
            ref = record_store.Ref(workspace, "build", obj["id"])
            service._build(actor, ref, obj["expected"])
            if runtime is None:
                raise ValueError("session runtime unavailable")
            program_emission._generation(runtime, ref, obj["expected"], obj["generation"])
            if not isinstance(obj["raw"], str) or layer_history.is_reference(obj["raw"]):
                raise ValueError("supply the raw touch sets to preserve")
            runtime._layer_senses(obj["raw"], _large_input=True)
            reference = layer_history.pack(store, actor, ref, obj["raw"])

            service._build(actor, ref, obj["expected"])
            program_emission._generation(runtime, ref, obj["expected"], obj["generation"])
            result = {"reference": reference}
        elif path == "/api/builds/library-source":
            obj = _body(handler, {"id", "library_id", "owner"})
            if who.get("outcome") != "ok-sso" or not who.get("email"):
                raise PermissionError("account-owned library source required")
            if obj["owner"] != stl_library.owner_id(who["email"]):
                raise PermissionError("library owner changed")
            ref = record_store.Ref(workspace, "build", obj["id"])
            if store.read(actor, ref) is None:
                raise FileNotFoundError
            body, entry = stl_library.read(root, stl_library.workspace_for(who["email"]), obj["library_id"], email=who["email"])
            result = {"asset": store.preserve_asset(actor, ref, body, media_type="model/stl", name=entry["name"])}
        elif path == WORKING_PATH:
            obj = _body(handler, {"id", "base_sha256", "replaces", "at", "client", "previous", "started", "draft"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            current = store.read(actor, ref)
            if current is None:
                raise FileNotFoundError
            if current.record["data"]["status"] != "draft":
                handler._json(409, {"ok": False, "reason": "closed",
                                    "error": "This build is closed. Copy its settings to a new build."})
                return
            if obj["base_sha256"] != current.sha256:
                handler._json(409, {"ok": False, "reason": "moved", "sha256": current.sha256,
                                    "error": "This build was saved in another window. Reload to see it; "
                                             "your edits stay in this page until you do."})
                return
            try:
                result = {"working": write_working(root, ref, actor, obj)}
            except WorkingConflict:
                handler._json(409, {"ok": False, "reason": "taken",
                                    "error": "This build is being edited in another window, so autosave is paused "
                                             "here. Save draft keeps this window's changes; reloading shows the other "
                                             "window's instead."})
                return
        elif path == WORKING_DISCARD_PATH:
            obj = _body(handler, {"id", "base_sha256", "replaces", "client", "previous", "started"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            if store.read(actor, ref) is None:
                raise FileNotFoundError
            try:
                result = {"discarded": discard_working(root, ref, obj)}
            except WorkingConflict:
                handler._json(409, {"ok": False, "reason": "taken",
                                    "error": "This build is being edited in another window. Reload to see those edits "
                                             "before discarding them."})
                return
        elif path == TOUCH_PATH:
            obj = _body(handler, {"id", "last_step"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            if store.read(actor, ref) is None:
                raise FileNotFoundError
            result = {"view": write_view(root, ref, obj["last_step"])}
        elif path == "/api/builds/create":
            obj = _body(handler, {"operation_id", "id", "name"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            result = _public(service.create(actor, obj["operation_id"], ref, obj["name"]))
        elif path == "/api/builds/copy":
            obj = _body(handler, {"operation_id", "id", "source_id", "expected", "name"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            source = record_store.Ref(workspace, "build", obj["source_id"])
            result = _public(service.copy_settings(actor, obj["operation_id"], ref, source, obj["expected"], obj["name"]))
        elif path == "/api/builds/sheet":
            from . import build_sheets
            obj = _body(handler, {"operation_id", "id", "expected", "layers", "units"})
            result = _public(build_sheets.request(root, workspace, actor, obj["operation_id"],
                obj["id"], obj["expected"], obj["layers"], obj["units"]))
        elif path == "/api/builds/save":
            obj = _body(handler, {"operation_id", "id", "expected", "draft", "setup_ref", "installation_ref", "source_assets"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            result = _public(service.save_inputs(actor, obj["operation_id"], ref, obj["expected"],
                             draft=obj["draft"], setup_ref=obj["setup_ref"], installation_ref=obj["installation_ref"],
                             source_assets=obj["source_assets"]))
        elif path == "/api/builds/revert":
            obj = _body(handler, {"operation_id", "id", "expected"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            result = _public(service.revert_to_accepted(actor, obj["operation_id"], ref, obj["expected"]))
        elif path in ("/api/builds/check", "/api/builds/replay", "/api/builds/correct"):
            fields = {"id", "expected"}
            if path.endswith("/check"):
                fields.add("operation_id")
            obj = _body(handler, fields)
            ref = record_store.Ref(workspace, "build", obj["id"])
            if runtime is None or not runtime._SLICE_SEM.acquire(blocking=False):
                handler._json(429, {"ok": False, "error": "All calculation slots are busy. Retry shortly."})
                return
            try:
                if path.endswith("/correct"):
                    result = build_pipeline.correct_placement(runtime, store, actor, ref, obj["expected"], email=who.get("email"))
                else:
                    checked = build_pipeline.check(runtime, store, actor, ref, obj["expected"],
                                                    operation_id=obj.get("operation_id"), email=who.get("email"))
                    result = {**_public(checked.revision), "calculation": checked.result}
            finally:
                runtime._SLICE_SEM.release()
        elif path == "/api/builds/plate":

            obj = _body(handler, {"id", "expected"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            if runtime is None:
                raise OSError("calculation runtime unavailable")
            result = build_pipeline.plate(runtime, store, actor, ref, obj["expected"])
        elif path == "/api/builds/fit":
            obj = _body(handler, {"id", "expected"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            if runtime is None or not runtime._SLICE_SEM.acquire(blocking=False):
                handler._json(429, {"ok": False, "error": "All calculation slots are busy. Retry shortly."})
                return
            try:
                result = build_pipeline.fit(runtime, store, actor, ref, obj["expected"], email=who.get("email"))
            finally:
                runtime._SLICE_SEM.release()
        elif path == "/api/programs/recover":
            obj = _body(handler, {"id"})
            ref = record_store.Ref(workspace, "program", obj["id"])
            revision = store.read(actor, ref)
            if revision is None:
                raise FileNotFoundError
            if revision.record["data"]["state"] == "reserved":
                handler._json(409, {"ok": False, "reason": "reserved", **_public(revision),
                    "error": "This program has no filed bytes yet. Retry with the same checked build, or start a separate program."})
                return
            result = _public(program_records.Programs(store).publish(actor, ref))
        elif path == "/api/builds/layer-plan":
            obj = _body(handler, {"id", "expected", "generation", "layer", "spacing"})
            ref = record_store.Ref(workspace, "build", obj["id"])
            current = service._build(actor, ref, obj["expected"])
            program_emission._accepted(store, actor, ref, obj["expected"], current.record["data"]["setup_ref"])
            candidate = program_emission._generation(runtime, ref, obj["expected"], obj["generation"])
            runtime._Handler._api_layer_sense_job(handler, workspace,
                {"plan": ["1"], "gen": [str(obj["generation"])], "layer": [str(obj["layer"])], "spacing": [str(obj["spacing"])]},
                candidate=candidate, build_id=ref.id)
            return
        elif path in ("/api/programs/emit", "/api/programs/cycle", "/api/programs/gcode", "/api/programs/ros2",
                       "/api/programs/sense", "/api/programs/layer-touch", "/api/programs/reindex-touch", "/api/programs/reindex",
                       "/api/programs/stage2-master"):
            obj = _body(handler, {"id", "build_id", "expected", "operation_id", "generation", "setup_ref", "query"})
            ref = record_store.Ref(workspace, "program", obj["id"])
            build_ref = record_store.Ref(workspace, "build", obj["build_id"])
            if path == "/api/programs/stage2-master":
                obj["query"] = _stage2_master_query(store, actor, build_ref, obj["query"])
            if runtime is None or not runtime._SLICE_SEM.acquire(blocking=False):
                handler._json(429, {"ok": False, "error": "All calculation slots are busy. Retry shortly."})
                return
            try:
                if path == "/api/programs/cycle":


                    filed = program_emission.file_cycle(runtime, store, actor, ref, build_ref,
                        obj["expected"], obj["operation_id"], generation=obj["generation"],
                        setup_ref=obj["setup_ref"], query=obj["query"], who=who)
                    result = {**_public(filed), "cycle": program_emission.cycle_answer(store, actor, filed)}
                else:
                    filed = program_emission.file_jbi(runtime, store, actor, ref, build_ref,
                        obj["expected"], obj["operation_id"], generation=obj["generation"],
                        setup_ref=obj["setup_ref"], query=obj["query"], who=who,
                        format="jbi" if path.endswith("/emit") else path.rsplit("/", 1)[1])
                    result = _public(filed)
                    if path.rsplit("/", 1)[1] in ("sense", "layer-touch", "reindex-touch", "reindex"):
                        data = filed.record["data"]
                        filename, body = program_records.Programs(store).download(actor, ref)
                        sidecar = json.loads(store.asset(actor, data["filing"]["files"][filename[:-4] + ".json"]))
                        summary = sidecar["summary"] or {}
                        result["support"] = {**summary, "count": summary.get("probes"), "job": program_records.controller_name(body),
                            "archive": "saved", "run": filename, "runId": data["run_ref"]["id"],
                            "shift": summary.get("shift_mm"), "rotation": summary.get("rotation_deg")}
            finally:
                runtime._SLICE_SEM.release()
        elif path == "/api/setups/check":
            obj = _body(handler, {"id", "expected"})
            ref = record_store.Ref(workspace, "setup", obj["id"])
            result = service.check_setup(actor, ref, obj["expected"])
        elif path in ("/api/builds/source", "/api/records/source"):
            kind = "build" if path == "/api/builds/source" else query.get("kind", [""])[0]
            if kind not in ("build", "setup", "installation", "plate"):
                raise ValueError("invalid source owner kind")
            ref = record_store.Ref(workspace, kind, query.get("id", [""])[0])
            source = handler._read_run_body(record_store.MAX_ASSET_BYTES)
            asset = store.preserve_asset(actor, ref, source, media_type=query.get("media_type", [""])[0],
                                         name=query.get("name", [""])[0])
            result = {"asset": asset}
        elif path == "/api/records/save":
            obj = _body(handler, {"operation_id", "kind", "id", "expected", "data"})
            if obj["kind"] not in ("plate", "setup", "installation"):
                raise ValueError("use the build or log command for this record")
            ref = record_store.Ref(workspace, obj["kind"], obj["id"])
            result = _public(service.save_context(actor, obj["operation_id"], ref, obj["expected"], obj["data"]))
        else:
            raise ValueError("unknown record route")
        handler._json(200, {"ok": True, **result})
        if method == "POST":
            _announce(workspace, result)
    except PermissionError:
        handler._json(403, {"ok": False, "error": "This record is outside your workspace authority."})
    except record_store.QuotaExceeded as exc:
        handler._json(507, {"ok": False, "error": str(exc)})
    except record_store.Conflict as exc:
        handler._json(409, {"ok": False, "reason": "revision", "error": str(exc)})
    except record_store.UnsupportedSchema as exc:
        handler._json(409, {"ok": False, "reason": "schema", "error": str(exc)})
    except build_pipeline.PipelineInputError as exc:
        handler._json(400, {"ok": False, "reason": "inputs", "error": str(exc),
                            **({"registration_ok": True} if exc.registration_ok else {})})
    except program_emission.EmissionRefused as exc:
        handler._json(exc.status, exc.answer)
    except FileNotFoundError:
        handler._json(404, {"ok": False, "error": "The requested record or source evidence is unavailable."})
    except (RecursionError, KeyError, TypeError, ValueError):
        handler._json(400, {"ok": False, "error": "The record command contains invalid or unsupported fields."})
    except FileLockTimeout:
        handler._json(503, {"ok": False, "reason": "storage_busy",
            "error": "Fred is busy saving another request. Keep this build open and retry shortly."})
    except OSError:
        handler._json(503, {"ok": False, "error": "Record storage needs recovery. Keep this draft and retry after repair."})


MASTER_SENT_STATES = ("pending", "claimed", "uploaded", "failed")


def _stage2_master_query(store, actor, build_ref, query):


    from . import stage2, stage2_chain

    if type(query) is not dict or set(query) - {"folder"}:
        raise ValueError("unsupported Stage 2 master fields")
    context = run_contexts.RunContexts(store).open_context(actor, build_ref)
    record = None if context is None else runs.load(store.root, build_ref.workspace, context.ref.id)
    try:
        plan = stage2_chain.plan(record)
    except stage2_chain.Refused as exc:
        raise program_emission.EmissionRefused(409, {"ok": False, "reason": "stage2", "error": str(exc)}) from None
    if plan is None:
        raise program_emission.EmissionRefused(409, {"ok": False, "reason": "stage2", "error":
            "Export Stage 2 cycle 1 first: the master is built from its plan."})


    from . import cell_link

    name = stage2.master_name(plan["base"])
    try:
        sent = [item for item in cell_link.jobs(store.root, build_ref.workspace)
                if item.get("run") == context.ref.id and item.get("name") == name
                and item.get("state") in MASTER_SENT_STATES]
    except (OSError, ValueError):
        raise program_emission.EmissionRefused(503, {"ok": False, "error":
            "The cell send records cannot be read, so Fred cannot tell whether this run's master was sent."}) from None
    if sent:
        raise program_emission.EmissionRefused(409, {"ok": False, "reason": "stage2", "error":
            f"This run's master {name} was already sent to the cell ({sent[-1]['created'][:16]}, "
            f"{sent[-1]['state']}). Fred keeps that master for the whole run: every cycle is armed against its "
            "bytes and every recording is attributed to them. To change it, finish this run and start a new one."})
    return {**query, "name": name, "base_job": plan["base"],
            "first": str(plan["first"]), "last": str(plan["last"])}


TOUCH_PATH = "/api/builds/touch"
VIEW_FOLDER = "_build-views"
VIEW_STEPS = ("setup", "prepare", "place", "review", "export")
_VIEW_LIMIT = 2048


def _view_file(root, ref):
    return Path(root).absolute() / ref.workspace / VIEW_FOLDER / (ref.id + ".json")


def read_view(root, ref):

    try:
        value = json.loads(safe_read(_view_file(root, ref), _VIEW_LIMIT))
    except (OSError, ValueError, record_store.RecoveryRequired):
        return None
    if type(value) is dict and value.get("last_step") in VIEW_STEPS:
        return {"last_step": value["last_step"]}
    return None


def write_view(root, ref, last_step):
    if last_step not in VIEW_STEPS:
        raise ValueError("invalid step")
    view = {"last_step": last_step}
    record_store._atomic(_view_file(root, ref), json.dumps(view).encode("ascii"))
    return view


WORKING_PATH = "/api/builds/working"
WORKING_DISCARD_PATH = "/api/builds/working/discard"
WORKING_FOLDER = "_build-drafts"
_WORKING_LIMIT = 2 * 1024 * 1024
_CLIENT_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TOKEN_RE = re.compile(r"[0-9a-f]{24}")
_WORKING_LOCK = threading.Lock()


class WorkingConflict(Exception):
    pass


def _working_file(root, ref):
    return Path(root).absolute() / ref.workspace / WORKING_FOLDER / (ref.id + ".json")


def _valid_working_draft(draft):
    if type(draft) is not dict or draft.get("version") != 1:
        return False
    fields, source = draft.get("fields"), draft.get("source")
    if type(fields) is not dict or not fields or len(fields) > 400:
        return False
    if any(type(key) is not str or type(value) not in (str, bool) for key, value in fields.items()):
        return False
    return type(source) is dict and type(draft.get("pendingFile")) is bool


def read_working(root, ref, base_sha256):


    try:
        value = json.loads(safe_read(_working_file(root, ref), _WORKING_LIMIT))
    except (OSError, ValueError, record_store.RecoveryRequired):
        return None
    if (type(value) is not dict or value.get("version") != 1 or value.get("base_sha256") != base_sha256
            or not isinstance(value.get("token"), str) or not _valid_working_draft(value.get("draft"))):
        return None
    return {key: value.get(key) for key in ("base_sha256", "token", "at", "saved_at", "by", "client", "draft")}


def _time(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < 10 ** 14:
        raise ValueError("invalid autosave " + what)
    return value


def _writer(obj):

    client, previous, replaces = obj["client"], obj["previous"], obj["replaces"]
    started = _time(obj["started"], "start")
    if not isinstance(client, str) or not _CLIENT_RE.fullmatch(client):
        raise ValueError("invalid autosave client")
    if previous is not None and (not isinstance(previous, str) or not _CLIENT_RE.fullmatch(previous)):
        raise ValueError("invalid autosave client")
    if replaces is not None and (not isinstance(replaces, str) or not _TOKEN_RE.fullmatch(replaces)):
        raise ValueError("invalid autosave token")
    return client, previous, started, replaces


def _may_replace(existing, client, previous, started, replaces):


    if existing is None or existing["token"] == replaces or existing["client"] == client:
        return True
    at = existing["at"]
    return (previous is not None and existing["client"] == previous
            and isinstance(at, (int, float)) and not isinstance(at, bool) and at <= started)


def write_working(root, ref, actor, obj):
    at, draft = _time(obj["at"], "time"), obj["draft"]
    client, previous, started, replaces = _writer(obj)
    if not _valid_working_draft(draft):
        raise ValueError("invalid autosave draft")
    with _WORKING_LOCK:
        existing = read_working(root, ref, obj["base_sha256"])
        if not _may_replace(existing, client, previous, started, replaces):
            raise WorkingConflict

        if existing is not None and existing["client"] == client and isinstance(existing["at"], (int, float)) \
                and at < existing["at"]:
            return {key: existing[key] for key in ("base_sha256", "token", "at", "saved_at")}
        token = secrets.token_hex(12)
        saved_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        value = {"version": 1, "base_sha256": obj["base_sha256"], "token": token, "at": at, "client": client,
                 "by": actor, "saved_at": saved_at, "draft": draft}
        body = json.dumps(value, separators=(",", ":")).encode("utf-8")
        if len(body) > _WORKING_LIMIT:
            raise ValueError("autosave draft too large")
        record_store._atomic(_working_file(root, ref), body)
    return {"base_sha256": obj["base_sha256"], "token": token, "at": at, "saved_at": saved_at}


def discard_working(root, ref, obj):

    client, previous, started, replaces = _writer(obj)
    if not isinstance(obj["base_sha256"], str):
        raise ValueError("invalid revision")
    with _WORKING_LOCK:
        existing = read_working(root, ref, obj["base_sha256"])
        if existing is None:
            return False
        if not _may_replace(existing, client, previous, started, replaces):
            raise WorkingConflict
        _working_file(root, ref).unlink(missing_ok=True)
    return True


def _row(root, revision, path):
    row = _public(revision)
    if path == "/api/builds":
        view = read_view(root, revision.ref)
        if view:
            row["view"] = view
    return row


def open_page(root, workspace, who, build_id, runtime):


    if who.get("guest") or workspace.startswith("guest-"):
        return None, "guest"
    if who.get("outcome") not in ("ok", "ok-sso", "ok-token"):
        return None, "account"
    try:
        ref = record_store.Ref(workspace, "build", build_id)
    except ValueError:
        return None, "invalid"
    actor = who.get("email") or "workspace:" + workspace
    try:
        store = store_for(root, workspace, actor)
        current = store.read(actor, ref)
        if current is None:
            return None, "missing"
        return build_sessions.page(runtime, store, actor, ref, email=who.get("email"),
                                   view=read_view(root, ref), working=read_working(root, ref, current.sha256)), None
    except FileNotFoundError:
        return None, "missing"
    except PermissionError:
        return None, "missing"
    except (ValueError, OSError, KeyError, TypeError):
        return None, "unavailable"
