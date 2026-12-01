from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager

from . import build_records as builds, record_store as records, runs, run_trash
from .job_archive import safe_read


def validate_context(data):
    builds._fields(data, {"build_ref", "job", "state", "initial_record", "allocation_operation_id",
                          "initialize_operation_id", "request"})
    builds._pin(data["build_ref"], "build")
    if data["build_ref"] is None or runs.job_key(data["job"]) != data["job"]:
        raise ValueError("invalid archive build binding")
    if data["state"] not in ("prepared", "initialized"):
        raise ValueError("invalid archive initialization state")
    for field in ("allocation_operation_id", "initialize_operation_id"):
        records._uuid(data[field], "op_")
    initial = data["initial_record"]
    if not isinstance(initial, dict) or initial.get("schema") != "waam-run/1":
        raise ValueError("invalid initial archive")
    runs._run_id(initial.get("run"))
    if (initial.get("workspace") != data["build_ref"]["workspace"]
            or initial.get("job") != data["job"] or initial.get("status") != "open"
            or any(initial.get(key) != [] for key in ("files", "temperatures", "layer_log", "notes", "cycles"))):
        raise ValueError("initial archive does not match its binding")
    builds._fields(data["request"], {"build", "expected", "job", "operator", "commit", "actor"})
    request = data["request"]
    if (request["build"] != {key: data["build_ref"][key] for key in ("workspace", "kind", "id")}
            or request["expected"] != data["build_ref"]["sha256"] or request["job"] != data["job"]
            or request["operator"] != initial.get("operator")):
        raise ValueError("archive allocation request differs from its binding")
    builds._no_secrets(data)


class NoOpenRun(LookupError):
    pass


class RunContexts:
    def __init__(self, store: records.Store):
        self.store = store

    def _initialize(self, actor, context):
        data, ref = context.record["data"], context.ref
        if run_trash.erased(self.store.root, ref.workspace, ref.id):
            raise NoOpenRun("This build's run was permanently deleted. Copy settings to a new build.")
        validate_context(data)
        initial = data["initial_record"]
        if initial["run"] != ref.id or initial["workspace"] != ref.workspace:
            raise records.RecoveryRequired("archive identity differs from its context")
        folder = runs._folder(self.store.root, ref.workspace, ref.id)
        path = folder / f"{ref.id}_run.json"
        if data["state"] == "initialized":


            archive = runs._record(self.store.root, ref.workspace, ref.id)
            if archive.get("job") != data["job"]:
                raise records.RecoveryRequired("archive job differs from its binding")
            return context
        body = runs._json(initial)
        if path.exists():
            if safe_read(path, runs.MAX_FILE_BYTES) != body:
                raise records.RecoveryRequired("prepared archive contains unexpected evidence")
        else:
            if folder.exists() and any(folder.iterdir()):
                raise records.RecoveryRequired("prepared archive contains unexpected files")
            runs._capacity(runs._base(self.store.root, ref.workspace), folder, {path.name: body})

            records._atomic(path, body)
        ready = deepcopy(data)
        ready["state"] = "initialized"
        return self.store.commit(actor, data["initialize_operation_id"],
                                 [records.Change(ref, context.sha256, ready)])[0]

    def _open_candidate(self, actor, build_ref, contexts):

        candidates = []
        for context in contexts:
            data = context.record["data"]
            validate_context(data)
            if data["build_ref"]["id"] != build_ref.id:
                continue
            if run_trash.hidden(self.store.root, context.ref.workspace, context.ref.id):
                continue
            self.store._permission(actor, "write", context.ref)
            context = self._initialize(actor, context)
            archive = runs._record(self.store.root, build_ref.workspace, context.ref.id)
            if archive["status"] == "open" and not runs._sealed(self.store.root, build_ref.workspace, archive):
                candidates.append(context)
        if len(candidates) > 1:
            raise records.RecoveryRequired("build has several open archive chains")
        return candidates[0] if candidates else None

    def open_context(self, actor, build_ref):


        if build_ref.kind != "build":
            raise ValueError("a build identity is required")
        with self.store._boundary():
            self.store._permission(actor, "write", build_ref)
            if self.store.read(actor, build_ref) is None:
                raise FileNotFoundError("build not found")
            contexts = self.store.list(actor, build_ref.workspace, "run-context")
            with runs._lock(build_ref.workspace, self.store.root):
                return self._open_candidate(actor, build_ref, contexts)

    @contextmanager
    def bound(self, actor, build_ref, expected=None, run_id=None, *, allow_archived=False):


        with self.store._boundary():
            context = self.open_context(actor, build_ref)
            if context is None:
                raise NoOpenRun("This build has no open run yet. Export cycle 1 (or a program) to start one.")
            if run_id and run_id != context.ref.id:
                raise records.Conflict("The open run changed. Reopen the Run data sheet.")
            if expected is None:
                expected = self.store.read(actor, build_ref).sha256
            with self.archive(actor, build_ref, expected, context.ref, context.sha256,
                              allow_archived=allow_archived) as opened:
                yield opened


                if runs._record(self.store.root, build_ref.workspace, context.ref.id)["status"] != "open":
                    builds.Builds(self.store).close(actor, build_ref)

    @contextmanager
    def derived_report(self, actor, build_ref, run_id):


        if build_ref.kind != "build":
            raise ValueError("a build identity is required")
        context_ref = records.Ref(build_ref.workspace, "run-context", run_id)
        with self.store._boundary():
            self.store._permission(actor, "write", build_ref)
            if self.store.read(actor, build_ref) is None:
                raise FileNotFoundError("build not found")
            self.store._permission(actor, "write", context_ref)
            context = self.store.read(actor, context_ref)
            if context is None:
                raise NoOpenRun("This run is not one of this build's runs.")
            data = context.record["data"]
            validate_context(data)
            if data["build_ref"]["id"] != build_ref.id or data["build_ref"]["workspace"] != build_ref.workspace:
                raise records.Conflict("archive belongs to a different build")
            if data["state"] != "initialized":
                raise NoOpenRun("This build's run is not ready for a report yet.")
            with runs._lock(build_ref.workspace, self.store.root):
                with runs._bound_adapter(self.store.root, build_ref.workspace, run_id):
                    yield

    def _publish_pending(self, actor, context_ref):


        from . import program_records
        programs = program_records.Programs(self.store)
        for program in self.store.list(actor, context_ref.workspace, "program"):
            data = program.record["data"]
            if data["state"] == "materialized" and data["run_ref"]["id"] == context_ref.id:
                programs.publish(actor, program.ref)

    def ensure(self, actor, operation_id, build_ref, expected, job, *, operator, now=None, commit=None):


        if build_ref.kind != "build":
            raise ValueError("a build identity is required")
        records._uuid(operation_id, "op_")
        records._digest(expected)
        job = runs.job_key(job)
        request = {"build": build_ref.as_dict(), "expected": expected, "job": job, "actor": actor,
                   "operator": operator, "commit": commit}
        with self.store._boundary():
            self.store._permission(actor, "write", build_ref)
            build = self.store.read(actor, build_ref)
            if build is None:
                raise ValueError("build not found")
            contexts = self.store.list(actor, build_ref.workspace, "run-context")
            with runs._lock(build_ref.workspace, self.store.root):
                for context in contexts:
                    if context.record["data"]["allocation_operation_id"] == operation_id:
                        if context.record["data"]["request"] != request:
                            raise records.Conflict("operation ID already used with different input")
                        self.store._permission(actor, "write", context.ref)
                        return self._initialize(actor, context)
                if build.sha256 != expected:
                    raise records.Conflict("build changed; reload before selecting its archive")
                if build.record["data"]["status"] != "draft":
                    raise ValueError("closed or archived builds cannot open a run; copy settings to a new build")
                chosen = self._open_candidate(actor, build_ref, contexts)
                pinned = runs._pinned_record(self.store.root, build_ref.workspace)
                if pinned and (chosen is None or pinned[0]["run"] != chosen.ref.id):
                    raise records.Conflict(f"The workspace pin points to run {pinned[0]['run']}, which is not this "
                                           "build's archive. Unpin it before filing this build.")
                if chosen:
                    if chosen.record["data"]["job"] != job:
                        raise records.Conflict(f"This build is linked to {chosen.ref.id}. Keep its job name, "
                                               "or copy settings to a new build for a different job.")
                    return chosen
                if any(item.record["data"]["build_ref"]["id"] == build_ref.id for item in contexts):
                    raise records.Conflict("This build's run is finished. Copy settings to a new build; "
                                           "a build cannot start a second run.")
                initial = runs._create(self.store.root, build_ref.workspace, operator=operator, name=job,
                                       part_hint=job, now=now, commit=commit, auto_job=job,
                                       point_active=False, prepare_only=True)
                ref = records.Ref(build_ref.workspace, "run-context", initial["run"])
                data = {"build_ref": builds.pin(build), "job": job, "state": "prepared",
                        "initial_record": initial, "allocation_operation_id": operation_id,
                        "initialize_operation_id": records.new_id("operation"), "request": request}
                context = self.store.commit(actor, operation_id, [records.Change(ref, None, data)])[0]
                return self._initialize(actor, context)

    @contextmanager
    def archive(self, actor, build_ref, expected, context_ref, expected_context, *, allow_archived=False):


        if build_ref.kind != "build" or context_ref.kind != "run-context":
            raise ValueError("build and run context identities are required")
        if build_ref.workspace != context_ref.workspace:
            raise records.Conflict("archive belongs to a different workspace")
        with self.store._boundary():
            self.store._permission(actor, "write", build_ref)
            self.store._permission(actor, "write", context_ref)
            if allow_archived:


                build = self.store.read(actor, build_ref)
                if build is None:
                    raise FileNotFoundError("build does not exist")
                if build.sha256 != expected:
                    raise records.Conflict("build changed; keep the pending draft and reconcile")
            else:
                builds.Builds(self.store)._build(actor, build_ref, expected)
            context = self.store.read(actor, context_ref)
            if context is None or context.sha256 != expected_context:
                raise records.Conflict("run context changed; reload before filing")
            binding = context.record["data"]["build_ref"]
            if binding["id"] != build_ref.id or binding["workspace"] != build_ref.workspace:
                raise records.Conflict("archive belongs to a different build")
            with runs._lock(build_ref.workspace, self.store.root):
                context = self._initialize(actor, context)
                self._publish_pending(actor, context_ref)
                with runs._bound_adapter(self.store.root, build_ref.workspace, context_ref.id):
                    record, folder = runs._open(self.store.root, build_ref.workspace, context_ref.id)
                    yield context, record, folder
