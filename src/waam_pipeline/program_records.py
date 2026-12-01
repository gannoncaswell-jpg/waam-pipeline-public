from __future__ import annotations

from copy import deepcopy
import datetime as dt
import json
import re
import secrets

from . import build_records as builds, record_store as records, run_contexts, runs
from .backends.jbi import _comment
from .job_archive import safe_read

_TOKEN = re.compile(r"[A-Z2-7]{20}")
_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


EXTENSIONS = {**{kind: ".JBI" for kind in runs._JBI_KINDS}, "GCODE": ".gcode", "ROS2-JOB": ".json"}
_KINDS = frozenset(EXTENSIONS)


def new_token():
    bits = secrets.randbits(100)
    return "".join(_ALPHABET[(bits >> shift) & 31] for shift in range(95, -1, -5))


def token_comment(token):
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ValueError("invalid program token")
    line = _comment("FRED:" + token)
    if line != "' FRED:" + token:
        raise ValueError("program token must not be clipped")
    return line


def controller_name(body):

    names = re.findall(rb"^//NAME ([A-Z0-9][A-Z0-9_-]{0,31})\r?$", body, re.MULTILINE)
    if len(names) != 1:
        raise records.RecoveryRequired("filed program has no unique controller job name")
    return names[0].decode("ascii")


def validate_program(data):
    builds._fields(data, {"token", "build_ref", "run_ref", "request", "state", "allocation_operation_id",
                          "materialize_operation_id", "file_operation_id", "filing"})
    token_comment(data["token"])
    builds._pin(data["build_ref"], "build")
    builds._pin(data["run_ref"], "run-context")
    if data["build_ref"] is None or data["run_ref"] is None:
        raise ValueError("program needs its build and archive context")
    if data["build_ref"]["workspace"] != data["run_ref"]["workspace"]:
        raise ValueError("program contexts must share a workspace")
    for key in ("allocation_operation_id", "materialize_operation_id", "file_operation_id"):
        records._uuid(data[key], "op_")
    request = data["request"]
    builds._fields(request, {"actor", "kind", "detail", "operator", "intent"})
    if request["kind"] not in _KINDS:
        raise ValueError("unsupported program archive kind")
    builds._text(request["actor"], 320)
    builds._text(request["operator"], 320)
    if runs._detail(request["detail"], cycle_job=request["kind"] == "CYCLE-JOB") != request["detail"]:
        raise ValueError("invalid program detail")
    if not isinstance(request["intent"], dict):
        raise ValueError("program intent must be an object")
    if data["state"] not in ("reserved", "materialized", "filed"):
        raise ValueError("invalid program state")
    filing = data["filing"]
    if data["state"] == "reserved":
        if filing is not None:
            raise ValueError("reserved programs have no downloadable bytes")
    else:
        builds._fields(filing, {"filename", "previous_sha256", "files"}, {"final_export"})
        if "final_export" in filing and type(filing["final_export"]) is not bool:
            raise ValueError("invalid final export marker")
        records._digest(filing["previous_sha256"])
        run = data["run_ref"]["id"]
        if not runs.valid_file_name(run, filing["filename"]) or not filing["filename"].endswith(EXTENSIONS[request["kind"]]):
            raise ValueError("invalid program archive filename")
        files = filing["files"]
        if (type(files) is not dict or not 2 <= len(files) <= 8
                or filing["filename"] not in files or f"{run}_run.json" not in files):
            raise ValueError("invalid program filing inventory")
        for name, asset in files.items():
            if name != f"{run}_run.json" and not runs.valid_file_name(run, name):
                raise ValueError("invalid program companion filename")
            builds._assets([asset])
    builds._no_secrets({key: value for key, value in data.items() if key != "token"})


class Programs:
    def __init__(self, store: records.Store):
        self.store = store

    def _all(self):

        found = []
        for workspace in self.store.root.iterdir():
            if not runs.WORKSPACE_RE.fullmatch(workspace.name):
                continue
            folder = workspace / "_programs"
            records._no_links(folder)
            if not folder.exists():
                continue
            for child in folder.iterdir():
                ref = records.Ref(workspace.name, "program", child.name)
                program = self.store._read(ref)
                if program is not None:
                    validate_program(program.record["data"])
                    found.append(program)
        return found

    def reserve(self, actor, operation_id, ref, build_ref, expected, run_ref, expected_run, *,
                kind, detail, operator, intent):
        if ref.kind != "program" or build_ref.kind != "build" or run_ref.kind != "run-context":
            raise ValueError("program, build and archive identities are required")
        if len({ref.workspace, build_ref.workspace, run_ref.workspace}) != 1:
            raise records.Conflict("program contexts belong to different workspaces")
        records._uuid(operation_id, "op_")
        detail = runs._detail(detail, cycle_job=kind == "CYCLE-JOB")
        request = {"actor": actor, "kind": kind, "detail": detail, "operator": operator, "intent": deepcopy(intent)}
        with self.store._boundary():
            for target in (ref, build_ref, run_ref):
                self.store._permission(actor, "write", target)
            existing = self.store.read(actor, ref)
            if existing is not None:
                data = existing.record["data"]
                if (data["allocation_operation_id"] != operation_id or data["request"] != request
                        or data["build_ref"]["sha256"] != expected or data["build_ref"]["id"] != build_ref.id
                        or data["run_ref"]["sha256"] != expected_run or data["run_ref"]["id"] != run_ref.id):
                    raise records.Conflict("program identity already reserved for another request")
                return existing
            service = run_contexts.RunContexts(self.store)
            with service.archive(actor, build_ref, expected, run_ref, expected_run) as (context, _, unused):
                build = self.store.read(actor, build_ref)
                taken = {item.record["data"]["token"] for item in self._all()}
                token = new_token()
                for _ in range(16):
                    if token not in taken:
                        break
                    token = new_token()
                else:
                    raise records.Conflict("program token allocation collided; retry with a new operation")
                data = {"token": token, "build_ref": builds.pin(build), "run_ref": builds.pin(context),
                        "request": request, "state": "reserved", "filing": None,
                        "allocation_operation_id": operation_id,
                        "materialize_operation_id": records.new_id("operation"),
                        "file_operation_id": records.new_id("operation")}
                return self.store.commit(actor, operation_id, [records.Change(ref, None, data)])[0]

    def _program(self, actor, ref, action="write"):
        if ref.kind != "program":
            raise ValueError("program identity required")
        self.store._permission(actor, action, ref)
        program = self.store.read(actor, ref)
        if program is None:
            raise FileNotFoundError("program not found")
        validate_program(program.record["data"])
        if program.record["data"]["build_ref"]["workspace"] != ref.workspace:
            raise records.RecoveryRequired("program belongs to a different workspace")
        return program

    def materialize(self, actor, ref, expected, renderer, *, invariant=None, cycle_guard=None):


        program = self._program(actor, ref)
        if program.sha256 != expected:
            raise records.Conflict("program changed; reload its recorded state")
        data = program.record["data"]
        if data["state"] != "reserved":
            return program
        rendered = renderer(deepcopy(data), program.record["created_at"])
        cycle_job = data["request"]["kind"] == "CYCLE-JOB"
        if cycle_job and (not isinstance(rendered.get("cycle"), dict) or cycle_guard is None):
            raise ValueError("a cycle job is filed only with its cycle record and chain check")
        builds._fields(rendered, {"body", "sidecar", "passes", *(("cycle",) if cycle_job else ())})
        body = rendered["body"]
        kind = data["request"]["kind"]
        if not isinstance(body, bytes):
            raise ValueError("program bytes required")
        if kind == "ROS2-JOB":
            identity_present = "FRED:" + data["token"] in json.loads(body).get("provenance", [])
        else:
            marker = ("; FRED:" + data["token"] if kind == "GCODE" else token_comment(data["token"]))
            identity_present = marker.encode("ascii") in body.splitlines()
        if not identity_present:
            raise ValueError("emitted program is missing its complete identity comment")
        with self.store._boundary():
            current = self._program(actor, ref)
            if current.sha256 != expected:
                raise records.Conflict("another request materialized this program")
            build_ref = records.Ref(**{key: data["build_ref"][key] for key in ("workspace", "kind", "id")})
            run_ref = records.Ref(**{key: data["run_ref"][key] for key in ("workspace", "kind", "id")})


            with run_contexts.RunContexts(self.store).archive(
                    actor, build_ref, data["build_ref"]["sha256"], run_ref, data["run_ref"]["sha256"]) as (_c, opened, _f):
                if cycle_job:
                    cycle_guard(opened)
                request = data["request"]
                saved = self.store.read(actor, build_ref).record["data"]
                sidecar = deepcopy(rendered["sidecar"] or {})


                sidecar["fred"] = {"artifact_id": ref.id, "program_token": data["token"],
                    "build_ref": data["build_ref"], "run_ref": data["run_ref"], "setup_ref": saved["setup_ref"],
                    "installation_ref": saved["installation_ref"], "source_assets": saved["source_assets"]}
                moment = dt.datetime.fromisoformat(program.record["created_at"].replace("Z", "+00:00"))
                plan = runs.add_file(self.store.root, ref.workspace, kind=request["kind"], body=body,
                                     detail=request["detail"], ext=EXTENSIONS[request["kind"]], source="workbench",
                                     sidecar=sidecar, passes=rendered["passes"],
                                     operator=request["operator"], now=moment, run=run_ref.id, _plan_only=True,
                                     cycle=rendered["cycle"] if cycle_job else None)
                assets = dict(zip(plan["files"], self.store.preserve_assets(actor, ref,
                    [(content, "application/octet-stream", name) for name, content in plan["files"].items()])))
                next_data = deepcopy(data)
                next_data.update(state="materialized", filing={**plan, "files": assets})
                final = (cycle_job and rendered["cycle"].get("last_cycle") is True) or (
                    kind in ("WELD-JOB", "GCODE", "ROS2-JOB")
                    and request["intent"].get("query", {}).get("final_export") == "1")


                next_data["filing"]["final_export"] = final
                return self.store.commit(actor, data["materialize_operation_id"],
                                         [records.Change(ref, expected, next_data)], invariant=invariant)[0]

    def publish(self, actor, ref):


        with self.store._boundary():
            program = self._program(actor, ref)
            data = program.record["data"]
            if data["state"] == "reserved":
                raise ValueError("program has not been materialized")
            run_ref = records.Ref(**{key: data["run_ref"][key] for key in ("workspace", "kind", "id")})
            self.store._permission(actor, "write", run_ref)
            context = self.store.read(actor, run_ref)
            if context is None or context.record["data"]["build_ref"]["id"] != data["build_ref"]["id"]:
                raise records.RecoveryRequired("program archive binding is unavailable")
            filing = data["filing"]
            files = dict(zip(filing["files"], self.store.read_assets(actor, filing["files"].values())))
            folder = runs._folder(self.store.root, ref.workspace, run_ref.id)
            metadata = f"{run_ref.id}_run.json"
            planned = json.loads(files[metadata])
            if (planned.get("schema") != "waam-run/1" or planned.get("run") != run_ref.id
                    or planned.get("workspace") != ref.workspace or planned.get("status") != "open"):
                raise records.RecoveryRequired("program intent has an invalid archive identity")
            inventory = {item["name"]: item for item in planned["files"]}
            for name, content in files.items():
                if name != metadata and (inventory.get(name, {}).get("sha256") != records._sha(content)
                                         or inventory.get(name, {}).get("bytes") != len(content)):
                    raise records.RecoveryRequired("program intent differs from its archive inventory")
            with runs._lock(ref.workspace, self.store.root):
                if data["state"] == "filed":
                    for name, content in files.items():
                        if name != metadata and safe_read(folder / name, runs.MAX_FILE_BYTES) != content:
                            raise records.RecoveryRequired("filed program evidence changed")
                    return program
                with runs._bound_adapter(self.store.root, ref.workspace, run_ref.id):
                    runs._open(self.store.root, ref.workspace, run_ref.id)
                    current = safe_read(folder / metadata, runs.MAX_FILE_BYTES)
                    if records._sha(current) not in (filing["previous_sha256"], records._sha(files[metadata])):
                        raise records.RecoveryRequired("archive changed during program filing")
                    runs._capacity(runs._base(self.store.root, ref.workspace), folder, files)
                    for name, content in files.items():
                        if name == metadata:
                            continue
                        path = folder / name
                        if path.exists() and safe_read(path, runs.MAX_FILE_BYTES) != content:
                            raise records.RecoveryRequired("program destination contains different bytes")
                    for name, content in files.items():
                        if name != metadata:
                            records._atomic(folder / name, content)
                    records._atomic(folder / metadata, files[metadata])
                next_data = deepcopy(data)
                next_data["state"] = "filed"
                return self.store.commit(actor, data["file_operation_id"],
                                         [records.Change(ref, program.sha256, next_data)])[0]

    def download(self, actor, ref):

        with self.store._boundary():
            program = self._program(actor, ref, "read")
            if program.record["data"]["state"] != "filed":
                raise records.Conflict("program is not yet filed")
            data = program.record["data"]
            name = data["filing"]["filename"]
            body = self.store.asset(actor, data["filing"]["files"][name])
            folder = runs._folder(self.store.root, ref.workspace, data["run_ref"]["id"])
            with runs._lock(ref.workspace, self.store.root):
                if safe_read(folder / name, runs.MAX_FILE_BYTES) != body:
                    raise records.RecoveryRequired("filed program evidence changed")
            return name, body
