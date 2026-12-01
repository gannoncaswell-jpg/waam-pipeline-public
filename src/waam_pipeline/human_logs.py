from __future__ import annotations

from copy import deepcopy
import datetime as dt

from . import build_records, record_store as records, run_log_store, runs
from .job_archive import safe_read

FIELDS = {"name", "owner", "crew", "status", "human", "links", "selections", "sources",
          "legacy", "issued", "amendment", "last_command", "finish"}
HUMAN_FIELDS = {"setup", "layer_log", "temperatures", "notes", "audit", "packets", "packet_pages"}


def validate_log(data):
    build_records._fields(data, FIELDS, {"report", "build_sheet"})
    if "build_sheet" in data:
        from . import build_sheets
        build_sheets.validate(data["build_sheet"])
    if "report" in data:
        from . import log_reports
        log_reports.validate(data["report"])
    build_records._text(data["name"], 160)
    run_log_store._actor(data["owner"])
    run_log_store._collaborators(data["crew"])
    if data["status"] not in ("open", "finished") or type(data["amendment"]) is not list:
        raise ValueError("invalid human log state")
    build_records._fields(data["human"], HUMAN_FIELDS - {"packets", "packet_pages"}, {"packets", "packet_pages"})
    run_log_store.validate_setup(data["human"]["setup"])
    for key in data["human"].keys() - {"setup"}:
        if not isinstance(data["human"][key], list):
            raise ValueError("invalid human log entries")
    if type(data["selections"]) is not dict or type(data["sources"]) is not list or type(data["links"]) is not list:
        raise ValueError("invalid human log evidence")
    build_records._assets(data["sources"])
    if data["legacy"] is not None:
        legacy = data["legacy"]
        build_records._fields(legacy, {"source", "sha256", "state", "asset", "complete_operation_id"})
        build_records._fields(legacy["source"], {"kind", "workspace", "run"})
        if legacy["source"]["kind"] != "legacy-run" or legacy["state"] not in ("allocated", "ready"):
            raise ValueError("invalid legacy log mapping")
        runs._workspace(legacy["source"]["workspace"])
        runs._run_id(legacy["source"]["run"])
        records._digest(legacy["sha256"])
        records._uuid(legacy["complete_operation_id"], "op_")
        if legacy["state"] == "ready":
            build_records._assets([legacy["asset"]])
            if legacy["asset"]["sha256"] != legacy["sha256"]:
                raise ValueError("legacy source evidence differs from its mapping")
    seen = set()
    for link in data["links"]:
        build_records._fields(link, {"id", "archive", "role", "active", "actor", "operation_id", "at", "reason"})
        records._uuid(link["id"], "link_")
        records._uuid(link["operation_id"], "op_")
        build_records._fields(link["archive"], {"workspace", "run"})
        runs._workspace(link["archive"]["workspace"])
        runs._run_id(link["archive"]["run"])
        if link["id"] in seen or link["role"] not in ("contributes", "references") or type(link["active"]) is not bool:
            raise ValueError("invalid human log link")
        seen.add(link["id"])
        build_records._text(link["actor"], 320)
        build_records._text(link["at"], 64)
        build_records._text(link["reason"], 2000)
    build_records._no_secrets(data)


def store_for(root, actor):
    total, personal = records.configured_limits()
    return records.Store(root, total_bytes=total, workspace_bytes=personal,
        authorize=lambda identity, action, ref: identity == actor and ref.kind == "log",
        validators={"log": validate_log})


class Logs:
    def __init__(self, store):
        self.store = store

    def _get(self, actor, ref, *, manage=False, admin=False):
        if ref.kind != "log":
            raise ValueError("human log identity required")
        value = self.store.read(actor, ref)
        if value is None:
            raise FileNotFoundError("Human log not found")
        validate_log(value.record["data"])
        if value.record["data"]["legacy"] is not None and value.record["data"]["legacy"]["state"] != "ready":
            raise records.RecoveryRequired("This legacy log migration must be completed before use.")
        if manage and not (admin or value.record["data"]["owner"] == run_log_store._actor(actor)):
            raise PermissionError("Only the log owner or an administrator may manage this log.")
        return value

    def all(self, actor):
        answer = []
        with self.store._boundary():
            for ws in sorted(self.store.root.iterdir()):
                if runs.WORKSPACE_RE.fullmatch(ws.name):
                    answer.extend(self.store.list(actor, ws.name, "log"))
        identities = set()
        for value in answer:
            validate_log(value.record["data"])
            if value.ref.id in identities:
                raise records.RecoveryRequired("Human log identity is duplicated across workspaces.")
            identities.add(value.ref.id)
        contributions = set()
        for value in answer:
            for link in value.record["data"]["links"]:
                key = (link["archive"]["workspace"], link["archive"]["run"])
                if link["active"] and link["role"] == "contributes":
                    if key in contributions:
                        raise records.RecoveryRequired("More than one log contributes an archive run.")
                    contributions.add(key)
        return answer

    @staticmethod
    def _request(actor, operation_id, action, payload):
        records._uuid(operation_id, "op_")
        return {"operation_id": operation_id, "actor": actor,
                "sha256": records._sha(records._json({"action": action, "payload": payload})),
                **({"expected_revision": payload["expected"]} if "expected" in payload else {})}

    def _matches_expected(self, actor, current, expected):
        if current.sha256 == expected:
            return True
        loaded = self.store.by_hash(actor, current.ref, expected)


        return ({key: value for key, value in loaded.record["data"].items() if key != "report"}
                == {key: value for key, value in current.record["data"].items() if key != "report"})

    def _replay(self, actor, request):
        path = self.store.root / records.TRANSACTIONS / request["operation_id"]
        records._no_links(path)
        if not path.exists():
            return None
        result = self.store._results(path, self.store._manifest(path))
        for value in result:
            self._get(actor, value.ref)
            prior = value.record["data"].get("last_command")
            compared = request if prior and "expected_revision" in prior else {
                key: item for key, item in request.items() if key != "expected_revision"}
            if prior != compared:
                raise records.Conflict("Operation ID already used for different input")
        return result

    def create(self, actor, operation_id, ref, name, *, crew=()):
        actor = run_log_store._actor(actor)
        if ref.kind != "log":
            raise ValueError("human log identity required")
        request = self._request(actor, operation_id, "create", {"ref": ref.as_dict(), "name": name, "crew": list(crew)})
        with self.store._boundary():
            replay = self._replay(actor, request)
            if replay:
                return replay[0]
            if any(value.ref.id == ref.id for value in self.all(actor)):
                raise records.Conflict("This human log identity already exists.")
            data = {"name": name, "owner": actor, "crew": run_log_store._collaborators(list(crew)), "status": "open",
                    "human": {key: {} if key == "setup" else [] for key in HUMAN_FIELDS},
                    "links": [], "selections": {}, "sources": [], "legacy": None, "issued": None,
                    "amendment": [], "last_command": request, "finish": None}
            return self.store.commit(actor, operation_id, [records.Change(ref, None, data)])[0]

    @staticmethod
    def _amend(data, reason):
        if data["status"] == "finished" and data["issued"] is not None and reason not in data["amendment"]:
            data["amendment"].append(reason)

    def update(self, actor, operation_id, ref, expected, action, payload, *, admin=False):
        actor = run_log_store._actor(actor)
        if action not in ("setup", "setup-details", "metadata", "layer-row", "temperature", "note", "finish"):
            raise ValueError("invalid human log action")
        request = self._request(actor, operation_id, action,
                                {"ref": ref.as_dict(), "expected": expected, "data": payload})
        with self.store._boundary():
            current = self._get(actor, ref, manage=action in ("setup", "setup-details", "metadata", "finish"), admin=admin)
            replay = self._replay(actor, request)
            if replay:
                return replay[0]
            if not self._matches_expected(actor, current, expected):
                raise records.Conflict("The log changed. Reload it before saving.")
            data = deepcopy(current.record["data"])
            human = data["human"]
            now = dt.datetime.now(dt.timezone.utc)
            if action == "setup":
                human["setup"].update(run_log_store.validate_setup(payload))
            elif action == "setup-details":
                build_records._fields(payload, (), {"setup", "collaborators"})
                if "setup" in payload:
                    human["setup"].update(run_log_store.validate_setup(payload["setup"]))
                if "collaborators" in payload:
                    data["crew"] = run_log_store._collaborators(payload["collaborators"])
            elif action == "metadata":
                build_records._fields(payload, (), {"name", "crew"})
                for key, value in payload.items():
                    data[key] = value
            elif action == "layer-row":
                from . import human_cell_entries
                runs._upsert_layer(human["layer_log"], human_cell_entries.accept(self.store.root, actor, data, payload, now))
            elif action == "temperature":
                run_log_store._fields(payload, {"value", "unit", "stage", "note", "cycle"})
                human["temperatures"].append(runs.temperature_item(**payload, source="manual", now=now))
            elif action == "note":
                build_records._fields(payload, {"text"})
                build_records._text(payload["text"], 4000)
                human["notes"].append({"text": payload["text"], "at": now.isoformat(), "by": actor})
            else:
                build_records._fields(payload, {"outcome", "unresolved"}, {"measurements", "data_class", "waiver_reason"})
                if payload["outcome"] not in ("completed", "stopped", "not-run"):
                    raise ValueError("invalid log outcome")
                build_records._text(payload["unresolved"], 4000, empty=True)
                measurements = payload.get("measurements")
                if measurements is not None:
                    build_records._fields(measurements, (), {"height_mm", "width_mm"})
                    if any(value is not None and (not runs._finite(value) or value < 0) for value in measurements.values()):
                        raise ValueError("measurements must be finite nonnegative millimetres")
                if payload.get("data_class", "preliminary") not in ("preliminary", "controlled"):
                    raise ValueError("invalid data class")
                build_records._text(payload.get("waiver_reason", ""), 2000, empty=True)
                data["status"] = "finished"
                data["finish"] = {**deepcopy(payload), "at": now.isoformat(), "by": actor}
                report_state = data.setdefault("report", {"units": "metric", "request": None, "ready": None, "error": None})
                report_state["finish_operation"] = operation_id
            human["audit"].append({"actor": actor, "action": action, "at": now.isoformat(),
                                   "operation_id": operation_id, "data": deepcopy(payload)})
            self._amend(data, "Entries or log details changed")
            data["last_command"] = request
            if action == "finish":
                from . import log_reports
                log_reports.freeze_finish(self, actor, current, data)
            return self.store.commit(actor, operation_id, [records.Change(ref, current.sha256, data)])[0]

    def link(self, actor, operation_id, ref, expected, archive, role, reason, *, previous=None, admin=False):

        actor = run_log_store._actor(actor)
        build_records._fields(archive, {"workspace", "run"})
        if role not in ("contributes", "references"):
            raise ValueError("invalid link role")
        build_records._text(reason, 2000)
        request = self._request(actor, operation_id, "link", {"ref": ref.as_dict(), "expected": expected,
            "archive": archive, "role": role, "reason": reason, "previous": previous})
        with self.store._boundary():
            target = self._get(actor, ref, manage=True, admin=admin)
            with runs._lock(archive["workspace"], self.store.root):
                source, _ = run_log_store._read(self.store.root, archive["workspace"], archive["run"])
                if role == "contributes" and not run_log_store._can_manage(source, actor, admin):
                    raise PermissionError("Managing this archive run is required to change its contribution.")
                replay = self._replay(actor, request)
                if replay:
                    for value in replay:
                        self._get(actor, value.ref, manage=True, admin=admin)
                    return replay
                if not self._matches_expected(actor, target, expected):
                    raise records.Conflict("The destination log changed. Reload it.")
                holders = [(value, link) for value in self.all(actor) for link in value.record["data"]["links"]
                           if link["active"] and link["role"] == "contributes" and link["archive"] == archive]
                if len(holders) > 1:
                    raise records.RecoveryRequired("More than one log contributes this archive run.")
                changes = []
                if role == "contributes" and holders:
                    old, old_link = holders[0]
                    self._get(actor, old.ref, manage=True, admin=admin)
                    if old.ref == ref:
                        raise records.Conflict("This run already contributes to this log.")
                    if (not isinstance(previous, dict) or set(previous) != {"ref", "expected"}
                            or previous["ref"] != old.ref.as_dict()
                            or not self._matches_expected(actor, old, previous["expected"])):
                        raise records.Conflict("Confirm the current contributing log and its revision before transferring.")
                    prior = deepcopy(old.record["data"])
                    next(link for link in prior["links"] if link["id"] == old_link["id"]).update(
                        active=False, actor=actor, operation_id=operation_id, reason=reason,
                        at=dt.datetime.now(dt.timezone.utc).isoformat())
                    self._amend(prior, reason)
                    prior["last_command"] = request
                    changes.append(records.Change(old.ref, old.sha256, prior))
                elif previous is not None:
                    raise records.Conflict("The previous contribution changed. Reload both logs.")
                data = deepcopy(target.record["data"])
                if any(link["active"] and link["archive"] == archive and link["role"] == role for link in data["links"]):
                    raise records.Conflict("This link already exists.")
                data["links"].append({"id": "link_" + operation_id[3:], "archive": deepcopy(archive), "role": role,
                    "active": True, "actor": actor, "operation_id": operation_id,
                    "at": dt.datetime.now(dt.timezone.utc).isoformat(), "reason": reason})
                self._amend(data, reason)
                data["last_command"] = request
                changes.append(records.Change(ref, target.sha256, data))
                return self.store.commit(actor, operation_id, changes)

    def migrate(self, actor, workspace, run_id, *, owner=None, admin=False):


        actor = run_log_store._actor(actor)
        source_key = {"kind": "legacy-run", "workspace": workspace, "run": run_id}
        with self.store._boundary(), runs._lock(workspace, self.store.root):
            original, digest = run_log_store._read(self.store.root, workspace, run_id)
            if not run_log_store._can_manage(original, actor, admin):
                raise PermissionError("Only the archive owner or administrator may migrate it.")
            chosen_owner = owner if owner is not None else original["operator"]
            try:
                chosen_owner = run_log_store._collaborators([chosen_owner])[0]
            except ValueError:
                raise ValueError("This legacy run needs an explicit account owner before migration.") from None
            all_logs = self.all(actor)
            matches = [log for log in all_logs if (log.record["data"]["legacy"] or {}).get("source") == source_key]
            if len(matches) > 1:
                raise records.RecoveryRequired("Legacy source has more than one permanent mapping.")
            if matches:
                reserved = matches[0]
                data = reserved.record["data"]
                if data["legacy"]["sha256"] != digest or data["owner"] != chosen_owner:
                    raise records.Conflict("Legacy source or owner changed since migration was reserved.")
                if data["legacy"]["state"] == "ready":
                    return reserved
            else:
                archive = {"workspace": workspace, "run": run_id}
                if any(link["active"] and link["role"] == "contributes" and link["archive"] == archive
                       for log in all_logs for link in log.record["data"]["links"]):
                    raise records.Conflict("This archive already contributes to a human log. Reconcile its migration explicitly.")
                ref = records.Ref(workspace, "log", records.new_id("log"))
                operation_id = records.new_id("operation")
                request = self._request(actor, operation_id, "migrate", {"source": source_key, "sha256": digest})
                data = {"name": original.get("name") or run_id, "owner": chosen_owner,
                    "crew": run_log_store._collaborators(original.get("collaborators", [])), "status": original["status"],
                    "human": {key: deepcopy(original.get(key) or ({} if key == "setup" else [])) for key in HUMAN_FIELDS},
                    "links": [{"id": "link_" + operation_id[3:], "archive": archive, "role": "contributes", "active": True,
                        "actor": actor, "operation_id": operation_id, "at": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "reason": "Preserved legacy combined run attribution"}],
                    "selections": {run_id + ":" + layer: {**deepcopy(value), "archive": archive,
                        "layer": int(layer)} for layer, value in original.get("cell_selections", {}).items()}, "sources": [],
                    "legacy": {"source": source_key, "sha256": digest, "state": "allocated", "asset": None,
                               "complete_operation_id": records.new_id("operation")},
                    "issued": None, "amendment": [], "last_command": request,
                    "finish": None if original["status"] == "open" else {
                        "outcome": original.get("outcome"), "unresolved": "Migrated history; evidence coverage was not requalified.",
                        "at": original.get("finished_at"), "by": original["operator"]}}
                reserved = self.store.commit(actor, operation_id, [records.Change(ref, None, data)])[0]
            folder = runs._folder(self.store.root, workspace, run_id)
            body = safe_read(folder / f"{run_id}_run.json", runs.MAX_FILE_BYTES)
            if records._sha(body) != digest:
                raise records.Conflict("Legacy source changed during migration.")
            asset = self.store.preserve_asset(actor, reserved.ref, body,
                media_type="application/json", name=f"{run_id}_run.json")
            data = deepcopy(reserved.record["data"])
            data["legacy"].update(state="ready", asset=asset)
            data["sources"].append(asset)
            if data["status"] == "finished":
                data["issued"] = {"kind": "migrated-history", "source_sha256": digest, "asset": asset}
            return self.store.commit(actor, data["legacy"]["complete_operation_id"],
                                      [records.Change(reserved.ref, reserved.sha256, data)])[0]

    def resolve_legacy(self, actor, workspace, run_id):
        source = {"kind": "legacy-run", "workspace": workspace, "run": run_id}
        found = [log for log in self.all(actor) if (log.record["data"]["legacy"] or {}).get("source") == source]
        if len(found) > 1:
            raise records.RecoveryRequired("Ambiguous legacy log mapping")
        return self._get(actor, found[0].ref) if found else None

    def import_entries(self, actor, operation_id, ref, expected, source, payload, compute, *, admin=False):


        actor = run_log_store._actor(actor)
        request = self._request(actor, operation_id, source,
                                {"ref": ref.as_dict(), "expected": expected, "data": payload})
        with self.store._boundary():
            current = self._get(actor, ref)
            replay = self._replay(actor, request)
            if replay:
                return replay[0]
            if not self._matches_expected(actor, current, expected):
                raise records.Conflict("The log changed. Reload it before confirming these entries.")
            data = deepcopy(current.record["data"])
            compute(data)
            data["human"]["audit"].append({"actor": actor, "action": source,
                "at": dt.datetime.now(dt.timezone.utc).isoformat(), "operation_id": operation_id})
            self._amend(data, "Reviewed source entries changed")
            data["last_command"] = request
            return self.store.commit(actor, operation_id, [records.Change(ref, current.sha256, data)])[0]

    def unlink(self, actor, operation_id, ref, expected, link_id, reason, *, admin=False):
        actor = run_log_store._actor(actor)
        build_records._text(reason, 2000)
        request = self._request(actor, operation_id, "unlink", {"ref": ref.as_dict(), "expected": expected,
                                                               "link_id": link_id, "reason": reason})
        with self.store._boundary():
            current = self._get(actor, ref, manage=True, admin=admin)
            link = next((link for link in current.record["data"]["links"] if link["id"] == link_id), None)
            if link is None:
                raise FileNotFoundError("Log link not found")
            archive = link["archive"]
            with runs._lock(archive["workspace"], self.store.root):
                source, _ = run_log_store._read(self.store.root, archive["workspace"], archive["run"])
                if link["role"] == "contributes" and not run_log_store._can_manage(source, actor, admin):
                    raise PermissionError("Managing the archive is required to remove its contribution.")
                replay = self._replay(actor, request)
                if replay:
                    return replay[0]
                if not self._matches_expected(actor, current, expected) or not link["active"]:
                    raise records.Conflict("The log link changed. Reload it.")
                data = deepcopy(current.record["data"])
                next(item for item in data["links"] if item["id"] == link_id).update(active=False, actor=actor,
                    operation_id=operation_id, at=dt.datetime.now(dt.timezone.utc).isoformat(), reason=reason)
                self._amend(data, reason)
                data["last_command"] = request
                return self.store.commit(actor, operation_id, [records.Change(ref, current.sha256, data)])[0]

    def select_attempt(self, actor, operation_id, ref, expected, archive, layer, run_key, evidence_sha256, *, pass_number=None):
        from . import run_drafts, execution_evidence
        actor = run_log_store._actor(actor)
        if type(layer) is not int or not 0 <= layer <= runs.MAX_LOG_INDEX:
            raise ValueError("invalid layer")
        if pass_number is not None and (type(pass_number) is not int or not 1 <= pass_number <= runs.MAX_LOG_INDEX):
            raise ValueError("invalid pass")
        request = self._request(actor, operation_id, "select-attempt", {"ref": ref.as_dict(), "expected": expected,
            "archive": archive, "layer": layer, "pass": pass_number, "run_key": run_key, "evidence_sha256": evidence_sha256})
        with self.store._boundary():
            current = self._get(actor, ref)
            replay = self._replay(actor, request)
            if replay:
                return replay[0]
            if not self._matches_expected(actor, current, expected):
                raise records.Conflict("The log changed. Reload it.")
            if not any(link["active"] and link["role"] == "contributes" and link["archive"] == archive
                       for link in current.record["data"]["links"]):
                raise records.Conflict("Only a contributing run may supply the selected evidence.")
            slot = execution_evidence.slot(layer, pass_number)
            candidates = run_drafts.cell_view(self.store.root, actor, archive["run"], granular=True)["layer_candidates"].get(slot, [])
            snapshot = next((item for item in candidates if item["run_key"] == run_key
                             and item["evidence_sha256"] == evidence_sha256), None)
            if snapshot is None:
                raise records.Conflict("The source evidence changed. Reload before selecting it.")
            data = deepcopy(current.record["data"])
            key = archive["run"] + ":" + slot
            data["selections"] = {name: value for name, value in data["selections"].items()
                                  if value.get("layer") != layer or (value.get("pass") is not None
                                     and pass_number is not None and value["pass"] != pass_number)}
            data["selections"][key] = {"archive": deepcopy(archive), "layer": layer, "pass": pass_number,
                                       "snapshot": execution_evidence.stamped(snapshot), "selected_by": actor, "operation_id": operation_id}
            self._amend(data, "Selected recording changed")
            data["last_command"] = request
            return self.store.commit(actor, operation_id, [records.Change(ref, current.sha256, data)])[0]

    def set_build_target(self, actor, operation_id, build_ref, expected, log_ref):

        with self.store._boundary():
            self._get(actor, log_ref)
            if build_ref.kind != "build":
                raise ValueError("build identity required")
            self.store._permission(actor, "write", build_ref)
            build = self.store.read(actor, build_ref)
            if build is None:
                raise FileNotFoundError("Build not found")


            original = self.store.by_hash(actor, build_ref, expected)
            data = deepcopy(original.record["data"])
            data["active_log_ref"] = log_ref.as_dict()
            return self.store.commit(actor, operation_id, [records.Change(build_ref, expected, data)])[0]

    def build_entry(self, actor, operation_id, build_ref, action, payload, *, expected_log=None):

        actor = run_log_store._actor(actor)
        records._uuid(operation_id, "op_")
        if action not in ("layer-row", "temperature", "note") or build_ref.kind != "build":
            raise ValueError("invalid build log entry")
        with self.store._boundary():
            self.store._permission(actor, "write", build_ref)
            build = self.store.read(actor, build_ref)
            if build is None:
                raise FileNotFoundError("Build not found")
            command = {"build": build_ref.as_dict(), "action": action, "data": payload, "expected_log": expected_log}
            path = self.store.root / records.TRANSACTIONS / operation_id
            records._no_links(path)
            if path.exists():
                previous = self.store._results(path, self.store._manifest(path))
                if len(previous) != 1 or previous[0].ref.kind != "log":
                    raise records.Conflict("Operation ID already used for another command")
                ref, expected = previous[0].ref, previous[0].record["previous_revision_sha256"]
            else:
                target = build.record["data"]["active_log_ref"]
                if target is None:
                    raise records.Conflict("Choose this build's human log in the log's Sources section before entering measurements.")
                ref = records.Ref(**target)
                if expected_log is not None and ref.id != expected_log:
                    raise records.Conflict("This build's entry log changed. Reload before saving.")
                expected = self._get(actor, ref).sha256
            def compute(data):
                human = data["human"]
                if action == "layer-row":
                    runs._upsert_layer(human["layer_log"], runs.layer_item(payload))
                elif action == "temperature":
                    run_log_store._fields(payload, {"value", "unit", "stage", "note", "cycle"})
                    human["temperatures"].append(runs.temperature_item(**payload, source="manual"))
                else:
                    build_records._fields(payload, {"text"})
                    build_records._text(payload["text"], 4000)
                    human["notes"].append({"text": payload["text"], "by": actor, "at": runs._now().isoformat()})
            return self.import_entries(actor, operation_id, ref, expected, "build-entry", command, compute)
