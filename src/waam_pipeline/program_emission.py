from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import datetime as dt
import hashlib
import json
import re

from . import build_records, controller_files, program_records, record_store as records, run_contexts, runs

EVIDENCE_FIELDS = ("arc", "arc_schedule", "asf_attest", "weave", "weave_schedule", "layers", "interpass",
                   "interpass_every", "folder", "smooth", "spacing", "max_interpass", "max_unit", "ctwd",
                   "temp_check_every", "bead_dwell", "clean_first", "measure_every", "measure_times",
                   "measure_pause", "measure_clean", "measure_pre_weld",
                   "stage2", "s2_threshold", "s2_frames", "s2_fallback", "s2_attest")


class EmissionRefused(ValueError):
    def __init__(self, status, answer):
        self.status, self.answer = status, answer
        super().__init__(answer.get("error", "Program emission refused"))


def evidence(root, kind, body, *, name, query, request, summary, platter, commit, exported_at,
             thermal_keys=(), cycle=None, stations=None):

    summary = deepcopy(summary)
    table = summary.pop("pass_table", None) if summary is not None else None
    fields = {key: query[key][0] for key in (*EVIDENCE_FIELDS, *thermal_keys) if key in query}
    params = deepcopy(request.get("params") or {})
    if (summary or {}).get("test_job") is True:
        params["test_job"] = True
        if "test_job" in query:
            fields["test_job"] = query["test_job"][0]
    if platter is not None:
        fields["platter"] = asdict(platter)
    sidecar = {"kind": kind, "job": name, "exported_at": exported_at, "commit": commit,
               "params": params, "query": fields, "summary": summary,
               "sha256": hashlib.sha256(body).hexdigest(), "measure_stops": (summary or {}).get("measure_stops", []),
               "condition_files": controller_files.job_record(root, body)}
    if table is not None:
        from .passes import digest
        sidecar["passes"] = digest(table)
    if cycle is not None:
        sidecar.update(cycle=cycle, stations=stations)
    return sidecar, table


def _job_date(created_at):

    moment = dt.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    return moment.astimezone().strftime("%Y/%m/%d %H:%M")


def _generation(runtime, ref, expected, generation):
    with runtime._ws_lock(ref.workspace, ref.id):
        state = runtime._state(ref.workspace, ref.id)
        with runtime._LOCK:
            if state.get("gen") != generation or state.get("build_revision_sha256") != expected:
                raise records.Conflict("This saved build needs a fresh check before emitting a program.")
            return dict(state)


def file_jbi(runtime, store, actor, ref, build_ref, expected, operation_id, *, generation, setup_ref, query, who,
             format="jbi"):
    support = {"sense": ("PLATE-SENSE-JOB", "_api_sense_job"),
               "layer-touch": ("LAYER-TOUCH-JOB", "_api_layer_sense_job"),
               "reindex-touch": ("REINDEX-TOUCH-JOB", "_api_reindex_touch_job"),
               "reindex": ("REINDEX-JOB", "_api_reindex_emit"),
               "stage2-master": ("STAGE2-MASTER", "_api_stage2_master")}
    kind = {"jbi": "WELD-JOB", "gcode": "GCODE", "ros2": "ROS2-JOB",
            **{key: value[0] for key, value in support.items()}}.get(format)
    if kind is None:
        raise ValueError("unsupported program format")
    if ref.kind != "program" or build_ref.kind != "build" or ref.workspace != build_ref.workspace:
        raise ValueError("program and build must belong to the same workspace")
    if type(generation) is not int or generation < 1:
        raise ValueError("checked build generation required")
    if type(query) is not dict or any(not isinstance(value, str) for value in query.values()):
        raise ValueError("program inputs must be text values")
    allowed = {*EVIDENCE_FIELDS, *runtime._THERMAL_TRACE_KEYS, "name", "clear", "block", "fixture", "by", "test_job"}
    if format == "stage2-master":
        allowed = {"name", "base_job", "first", "last", "folder"}
    elif format in support:
        allowed |= {"base_job", "payload", "layout", "sub", "inset", "points", "substrate_registration", "layer"}
    else:
        allowed.add("final_export")
    if "final_export" in query and query["final_export"] not in ("0", "1"):
        raise ValueError("final export must be 0 or 1")
    if set(query) - allowed:
        raise ValueError("unsupported program request fields")
    if not runtime._JBI_NAME_RE.fullmatch(query.get("name", "")):
        raise ValueError("enter a valid program name")
    build_records._pin(setup_ref, "setup")
    intent = {"generation": generation, "setup_ref": deepcopy(setup_ref), "query": deepcopy(query)}
    if format != "jbi":
        intent["format"] = format
    programs = program_records.Programs(store)
    existing = store.read(actor, ref)
    if existing is None:


        _accepted(store, actor, build_ref, expected, setup_ref)
        _generation(runtime, build_ref, expected, generation)
        context = run_contexts.RunContexts(store).ensure(actor, records.new_id("operation"), build_ref,
            expected, query.get("base_job", query["name"]), operator=who.get("email") or actor, commit=runtime._git_commit())
    else:
        context_pin = existing.record["data"]["run_ref"]
        context = store.revision(actor, records.Ref(context_pin["workspace"], "run-context", context_pin["id"]),
                                 context_pin["revision"], context_pin["sha256"])
    program = programs.reserve(actor, operation_id, ref, build_ref, expected, context.ref, context.sha256,
        kind=kind, detail=query["name"], operator=who.get("email") or actor, intent=intent)

    def render(data, created_at):
        _accepted(store, actor, build_ref, expected, setup_ref)
        candidate = _generation(runtime, build_ref, expected, generation)

        class Gate(runtime._Handler):
            def __init__(self):
                pass

            def _who(self):
                return who

            def _json(self, status, answer):
                raise EmissionRefused(status, answer)

            def _stale_gen(self, workspace, values, *, build_id=None):
                return runtime._Handler._stale_gen(self, workspace, values, build_id=build_ref.id)

            def _registration_pending(self, workspace):
                return bool(candidate.get("registration_pending"))

        values = {key: [value] for key, value in query.items()}
        values["gen"] = [str(generation)]
        date = _job_date(created_at)
        if candidate.get("registration_pending"):
            raise records.Conflict("Apply substrate registration and check the build before exporting.")
        if format in support:
            if candidate.get("emit", {}).get("cell_profile", "lc50s") != "lc50s":
                from .cell_hc import EXPORT_REASON
                raise EmissionRefused(409, {"ok": False, "reason": "cell_profile", "error": EXPORT_REASON})
            method = getattr(runtime._Handler, support[format][1])
            args = [Gate(), build_ref.workspace, values]
            if format.startswith("reindex"):
                payload = json.loads(query.get("payload", "{}"))
                if type(payload) is not dict or set(payload) - {"profile", "var_dat", "records"}:
                    raise ValueError("invalid reindex inputs")
                args.append(payload)
            result = method(*args, candidate=candidate,
                            reserved_at=dt.datetime.fromisoformat(created_at.replace("Z", "+00:00")))
            lines = result["body"].splitlines(keepends=True)
            index = next((i for i, line in enumerate(lines) if line.strip() == b"NOP"), None)
            if index is None:
                raise records.RecoveryRequired("support program has no instruction start")
            newline = b"\r\n" if lines[index].endswith(b"\r\n") else b"\n"
            lines.insert(index + 1, program_records.token_comment(data["token"]).encode() + newline)
            result["body"] = b"".join(lines)
        elif format == "gcode":
            result = {"body": ("; FRED:" + data["token"] + "\n" + runtime.to_gcode(candidate["toolpath"])).encode(),
                      "name": query["name"], "summary": None, "platter": None}
        elif format == "ros2":
            result = runtime._Handler._api_ros2(Gate(), build_ref.workspace, values, candidate=candidate,
                                                build_id=build_ref.id, program_token=data["token"])
        else:
            result = runtime._Handler._api_jbi(Gate(), build_ref.workspace, values, candidate=candidate,
                                               build_id=build_ref.id, program_token=data["token"], program_date=date)
        sidecar, table = evidence(store.root, kind, result["body"], name=result["name"], query=values,
            request=candidate["request"], summary=result["summary"], platter=result["platter"],
            commit=runtime._git_commit(), exported_at=created_at, thermal_keys=runtime._THERMAL_TRACE_KEYS)
        return {"body": result["body"], "sidecar": sidecar, "passes": table}

    programs.materialize(actor, ref, program.sha256, render,
                         invariant=lambda read: _generation(runtime, build_ref, expected, generation))
    return programs.publish(actor, ref)


def _accepted(store, actor, ref, expected, setup_ref):
    build = build_records.Builds(store)._build(actor, ref, expected)
    data = build.record["data"]
    if data["setup_ref"] != setup_ref:
        raise records.Conflict("The requested setup differs from this build's pinned setup.")
    accepted_pin = data["accepted_input_revision"]
    if accepted_pin is None:
        raise records.Conflict("Check the saved build before emitting a program.")
    accepted = store.by_hash(actor, ref, accepted_pin["sha256"])
    if build_records._inputs(accepted.record["data"]) != build_records._inputs(data):
        raise records.Conflict("Build inputs changed after checking.")
    return build


_CYCLE_BASE = re.compile(r"[A-Z0-9][A-Z0-9_-]{0,27}")


def file_cycle(runtime, store, actor, ref, build_ref, expected, operation_id, *, generation, setup_ref, query, who):


    if ref.kind != "program" or build_ref.kind != "build" or ref.workspace != build_ref.workspace:
        raise ValueError("program and build must belong to the same workspace")
    if type(generation) is not int or generation < 1:
        raise ValueError("checked build generation required")
    if type(query) is not dict or any(not isinstance(value, str) for value in query.values()):
        raise ValueError("program inputs must be text values")
    allowed = {*EVIDENCE_FIELDS, *runtime._THERMAL_TRACE_KEYS, "name", "clear", "block", "fixture", "by", "test_job"}
    if set(query) - allowed:
        raise ValueError("unsupported program request fields")
    base = query.get("name", "").strip().upper()
    if not _CYCLE_BASE.fullmatch(base):
        raise ValueError("Auto job base: 1..28 letters, digits, - or _, starting with a letter or digit")
    build_records._pin(setup_ref, "setup")
    intent = {"generation": generation, "setup_ref": deepcopy(setup_ref), "query": deepcopy(query)}
    programs = program_records.Programs(store)
    service = run_contexts.RunContexts(store)

    class Gate:
        def _who(self):
            return who

        def _json(self, status, answer):
            raise EmissionRefused(status, answer)

        def _stale_gen(self, workspace, values, *, build_id=None):
            return runtime._Handler._stale_gen(self, workspace, values, build_id=build_id)

    def rendered(candidate, record, *, token, date):

        from .emit import EmitRefused

        gate = Gate()
        values = {key: [value] for key, value in query.items()}
        values["gen"] = [str(generation)]
        try:
            built = runtime._Handler._cycle_build(gate, build_ref.workspace, values, build_id=build_ref.id,
                                                  candidate=candidate)
            return values, runtime._Handler._cycle_render(gate, build_ref.workspace, values, built,
                                                          run_lookup=lambda: record, date=date, program_token=token,
                                                          build_id=build_ref.id)
        except EmitRefused as exc:
            raise EmissionRefused(409, runtime._refusal_answer(exc, str(exc))) from exc
        except records.Conflict:
            raise
        except ValueError as exc:
            raise EmissionRefused(409, {"ok": False, "error": str(exc)}) from exc

    existing = store.read(actor, ref)
    if existing is None:
        _accepted(store, actor, build_ref, expected, setup_ref)
        state = _generation(runtime, build_ref, expected, generation)
        if state.get("registration_pending"):
            raise EmissionRefused(409, {"ok": False, "reason": "registration", "error":
                "Substrate registration was not applied. Check the build before exporting."})
        if service.open_context(actor, build_ref) is None:


            rendered(state, None, token="A" * 20, date=None)
        context = service.ensure(actor, records.new_id("operation"), build_ref,
            expected, base, operator=who.get("email") or actor, commit=runtime._git_commit())

        cycles = len(runtime._layer_senses((state.get("request") or {}).get("params", {}).get("layer_sense", ""),
                     workspace=build_ref.workspace, build_id=build_ref.id, email=who.get("email")))

        detail = (f"C{cycles + 1:02d}-{base}_S2" if query.get("stage2") == "1"
                  else f"C{cycles + 1:02d}-{base}_C{cycles + 1:02d}")
    else:
        context_pin = existing.record["data"]["run_ref"]
        context = store.revision(actor, records.Ref(context_pin["workspace"], "run-context", context_pin["id"]),
                                 context_pin["revision"], context_pin["sha256"])
        detail = existing.record["data"]["request"]["detail"]
    program = programs.reserve(actor, operation_id, ref, build_ref, expected, context.ref, context.sha256,
        kind="CYCLE-JOB", detail=detail, operator=who.get("email") or actor, intent=intent)
    chain = {}

    def render(data, created_at):
        _accepted(store, actor, build_ref, expected, setup_ref)
        candidate = _generation(runtime, build_ref, expected, generation)
        record = runs.load(store.root, build_ref.workspace, context.ref.id)
        values, result = rendered(candidate, record, token=data["token"], date=_job_date(created_at))
        if result["detail"] != data["request"]["detail"]:
            raise records.Conflict("This build's next cycle changed since the export was reserved. Start a new export.")
        chain["refusal"] = result["chain_refusal"]
        sidecar, table = evidence(store.root, "CYCLE-JOB", result["body"], name=result["name"], query=values,
            request=candidate["request"], summary=result["summary"], platter=result["platter"],
            commit=runtime._git_commit(), exported_at=created_at, thermal_keys=runtime._THERMAL_TRACE_KEYS,
            cycle=result["cycle_data"], stations=result["stations"])
        return {"body": result["body"], "sidecar": sidecar, "passes": table,
                "cycle": result["cycle_item"](None, created_at)}

    def guard(record):
        refusal = chain["refusal"](record)
        if refusal is not None:
            raise EmissionRefused(409, refusal)

    programs.materialize(actor, ref, program.sha256, render, cycle_guard=guard,
                         invariant=lambda read: _generation(runtime, build_ref, expected, generation))
    return programs.publish(actor, ref)


def cycle_answer(store, actor, program):

    data = program.record["data"]
    filing = data["filing"]
    run = data["run_ref"]["id"]
    planned = json.loads(store.asset(actor, filing["files"][f"{run}_run.json"]))
    item = next((cycle for cycle in planned.get("cycles", []) if cycle.get("file") == filing["filename"]), None)
    if item is None:
        raise records.RecoveryRequired("filed cycle program has no cycle record")
    sidecar_name = filing["filename"][:-len(".JBI")] + ".json"
    summary = json.loads(store.asset(actor, filing["files"][sidecar_name])).get("summary") or {} \
        if sidecar_name in filing["files"] else {}
    return {"cycle": item["cycle"], "layers": item["layers"], "last_cycle": item["last_cycle"],
            "touches": item["touches"], "job": item["job"], "run": run,
            "notes": "; ".join(summary.get("notes", []))}
