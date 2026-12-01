from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import re

from . import record_store as records

_BUILD_FIELDS = {"name", "status", "draft", "accepted_input_revision", "setup_ref",
                 "installation_ref", "source_assets", "active_log_ref", "cycle_applications"}
_SECRET_FIELDS = {"k", "token", "session", "password", "sessionid", "accountpassword",
                  "accesstoken", "refreshtoken", "idtoken", "authorization", "cookie", "passwordhash"}


def _fields(value, required, optional=()):
    if type(value) is not dict or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise ValueError("invalid record fields")


def _text(value, limit, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise ValueError("invalid record text")


def _no_secrets(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if "".join(c for c in key.casefold() if c.isalnum()) in _SECRET_FIELDS:
                raise ValueError("credentials do not belong in a build record")
            _no_secrets(item)
    elif isinstance(value, list):
        for item in value:
            _no_secrets(item)


def pin(revision: records.Revision):
    return {**revision.ref.as_dict(), "revision": revision.record["revision"], "sha256": revision.sha256}


def _pin(value, kind):
    if value is None:
        return
    _fields(value, {"workspace", "kind", "id", "revision", "sha256"})
    records.Ref(value["workspace"], value["kind"], value["id"])
    if value["kind"] != kind or type(value["revision"]) is not int or value["revision"] < 1:
        raise ValueError("invalid pinned revision")
    records._digest(value["sha256"])


def _assets(value):
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("invalid source asset list")
    for asset in value:
        _fields(asset, {"workspace", "path", "sha256", "byte_length", "media_type", "original_name"})
        records._digest(asset["sha256"])
        _text(asset["path"], 240)
        _text(asset["media_type"], 129)
        _text(asset["original_name"], 160)
        if type(asset["byte_length"]) is not int or not 0 < asset["byte_length"] <= records.MAX_ASSET_BYTES:
            raise ValueError("invalid source asset size")


def validate_build(data):
    _fields(data, _BUILD_FIELDS)
    _text(data["name"], 160)
    if data["status"] not in ("draft", "closed", "archived"):
        raise ValueError("invalid build status")
    draft = data["draft"]
    _fields(draft, {"pending_text", "normalized", "validation"}, {"editor"})
    if type(draft["pending_text"]) is not dict or type(draft["normalized"]) is not dict:
        raise ValueError("invalid build draft")
    if draft["validation"] not in ("incomplete", "unvalidated"):
        raise ValueError("a saved draft cannot claim validation")
    for field, value in draft["pending_text"].items():
        _text(field, 160)
        _text(value, 65536, empty=True)
    if "editor" in draft:
        editor = draft["editor"]
        _fields(editor, {"version", "base", "source", "pendingFile", "fields"})
        if type(editor["version"]) is not int or editor["version"] != 1 or type(editor["pendingFile"]) is not bool:
            raise ValueError("unsupported editor draft")
        _text(editor["base"], 262144, empty=True)
        if type(editor["fields"]) is not dict or len(editor["fields"]) > 256:
            raise ValueError("invalid editor fields")
        for key, value in editor["fields"].items():
            _text(key, 160)
            if type(value) is not bool:
                _text(value, 65536, empty=True)
        source = editor["source"]
        if type(source) is not dict or source.get("kind") not in ("none", "upload", "library"):
            raise ValueError("invalid editor source")
        if source["kind"] == "none":
            _fields(source, {"kind"})
        elif source["kind"] == "upload":
            _fields(source, {"kind", "name", "pending"})
            _text(source["name"], 160)
            if type(source["pending"]) is not bool:
                raise ValueError("invalid pending source")
        else:
            _fields(source, {"kind", "id", "units"})
            _text(source["id"], 160)
            if source["units"] not in ("auto", "mm", "in", "m"):
                raise ValueError("invalid source units")
        if editor["pendingFile"] != (source["kind"] == "upload" and source["pending"]):
            raise ValueError("pending file differs from its source")
    _pin(data["setup_ref"], "setup")
    _pin(data["installation_ref"], "installation")
    _pin(data["accepted_input_revision"], "build")
    _assets(data["source_assets"])
    if data["active_log_ref"] is not None:
        _fields(data["active_log_ref"], {"workspace", "kind", "id"})
        if records.Ref(**data["active_log_ref"]).kind != "log":
            raise ValueError("invalid entry target")
    if not isinstance(data["cycle_applications"], list):
        raise ValueError("invalid cycle application list")
    _no_secrets(data)


def validate_setup(data):
    _fields(data, {"name", "status", "cell_profile", "fixture_assets", "controller_snapshot_assets",
                   "registration_inputs"}, {"inputs", "pending_text", "measurement_assets"})
    _text(data["name"], 160)
    if data["status"] not in ("draft", "archived"):
        raise ValueError("invalid setup status")
    if data["cell_profile"] is not None:
        _text(data["cell_profile"], 80)
    _assets(data["fixture_assets"])
    _assets(data["controller_snapshot_assets"])
    _assets(data.get("measurement_assets", []))
    inputs = data.get("inputs", {})
    _fields(inputs, set(), {"filler", "wire", "fixture", "sub"})
    if "filler" in inputs:
        _text(inputs["filler"], 160)
    for field in ("wire", "sub"):
        if field in inputs and (type(inputs[field]) not in (int, float) or not 0 < inputs[field] <= 100):
            raise ValueError("setup dimensions must use positive millimetres")
    if "fixture" in inputs and inputs["fixture"] not in ("0", "1"):
        raise ValueError("setup fixture must be explicitly installed or removed")
    pending = data.get("pending_text", {})
    if not isinstance(pending, dict):
        raise ValueError("invalid pending setup fields")
    for field, text in pending.items():
        _text(field, 160)
        _text(text, 65536, empty=True)
    if data["registration_inputs"] is not None and not isinstance(data["registration_inputs"], dict):
        raise ValueError("invalid registration inputs")
    _no_secrets(data)


def validate_plate(data):
    _fields(data, {"label", "material", "dimensions_mm"})
    for key in ("label", "material"):
        if data[key] is not None:
            _text(data[key], 160)
    if data["dimensions_mm"] is not None:
        _fields(data["dimensions_mm"], {"length", "width", "thickness"})
        if any(type(v) not in (float, int) or not 0 < v <= 100000 for v in data["dimensions_mm"].values()):
            raise ValueError("invalid plate dimensions")


def validate_installation(data):
    _fields(data, {"plate_ref", "setup_ref", "measurement_assets", "fit_inputs", "continuity", "reason"})
    _pin(data["plate_ref"], "plate")
    _pin(data["setup_ref"], "setup")
    _assets(data["measurement_assets"])
    if data["fit_inputs"] is not None and type(data["fit_inputs"]) is not dict:
        raise ValueError("invalid installation fit inputs")
    if data["continuity"] not in ("unknown", "recorded", "ended"):
        raise ValueError("invalid installation continuity")
    _text(data["reason"], 2000)
    _no_secrets(data)


VALIDATORS = {"build": validate_build, "setup": validate_setup,
              "plate": validate_plate, "installation": validate_installation}


def _inputs(data):
    return {key: data[key] for key in ("draft", "setup_ref", "installation_ref", "source_assets", "cycle_applications")}


@dataclass(frozen=True)
class CheckedBuild:
    revision: records.Revision
    result: object


class Builds:
    def __init__(self, store: records.Store):
        self.store = store

    def create(self, actor, operation_id, ref, name):
        if ref.kind != "build":
            raise ValueError("a build identity is required")
        data = {"name": name, "status": "draft", "draft": {
            "pending_text": {}, "normalized": {}, "validation": "incomplete"},
            "accepted_input_revision": None, "setup_ref": None, "installation_ref": None,
            "source_assets": [], "active_log_ref": None, "cycle_applications": []}
        return self.store.commit(actor, operation_id, [records.Change(ref, None, data)])[0]

    def copy_settings(self, actor, operation_id, ref, source_ref, expected, name):

        if ref.kind != "build" or source_ref.kind != "build" or ref == source_ref:
            raise ValueError("a new build identity is required")
        if ref.workspace != source_ref.workspace:
            raise ValueError("copy settings within the same workspace")
        source = self.store.by_hash(actor, source_ref, expected)
        _text(name, 160)
        data = deepcopy(source.record["data"])
        data.update(name=name, status="draft", accepted_input_revision=None,
                    active_log_ref=None, cycle_applications=[], installation_ref=None)
        draft = data["draft"]
        draft["normalized"].pop("layer_sense", None)
        draft["pending_text"].pop("wbLayerSense", None)
        draft["validation"] = "incomplete" if draft["pending_text"] else "unvalidated"
        if "editor" in draft:
            editor = draft["editor"]
            editor["base"] = ""
            fields = editor["fields"]
            for key in ("wbLayerSense", "wbPrintLayers", "wbLayerSenseName"):
                if key in fields:
                    fields[key] = ""
            if "wbSenseLayer" in fields:
                fields["wbSenseLayer"] = "0"
            for key in ("wbJbiName", "wbJobName"):
                if key in fields:
                    fields[key] = re.sub(r"[^A-Z0-9_-]+", "_", name.upper()).lstrip("_-")[:32]
        validate_build(data)
        self._dependencies(actor, data)
        return self.store.commit(actor, operation_id, [records.Change(ref, None, data)])[0]

    def close(self, actor, ref):

        with self.store._boundary():
            current = self.store.read(actor, ref)
            if current is None:
                raise FileNotFoundError("build not found")
            if current.record["data"]["status"] != "draft":
                return current
            data = deepcopy(current.record["data"])
            data["status"] = "closed"
            return self.store.commit(actor, records.new_id("operation"),
                                     [records.Change(ref, current.sha256, data)])[0]

    def save_context(self, actor, operation_id, ref, expected, data):
        if ref.kind not in ("setup", "installation", "plate"):
            raise ValueError("invalid setup context kind")
        data = deepcopy(data)
        VALIDATORS[ref.kind](data)
        if ref.kind == "setup":
            assets = data["fixture_assets"] + data["controller_snapshot_assets"] + data.get("measurement_assets", [])
        elif ref.kind == "installation":
            self._pinned(actor, data["setup_ref"])
            self._pinned(actor, data["plate_ref"])
            assets = data["measurement_assets"]
        else:
            assets = []
        for asset in assets:
            self.store.asset(actor, asset)
        return self.store.commit(actor, operation_id, [records.Change(ref, expected, data)])[0]

    def check_setup(self, actor, ref, expected):

        from . import substrate

        if ref.kind != "setup":
            raise ValueError("setup identity required")
        setup = self.store.read(actor, ref)
        if setup is None:
            raise FileNotFoundError("setup not found")
        if setup.sha256 != expected:
            raise records.Conflict("setup changed; reload before checking its measurements")
        data = setup.record["data"]
        validate_setup(data)
        for asset in data.get("measurement_assets", []):
            self.store.asset(actor, asset)
        raw = data["registration_inputs"]
        if data.get("pending_text"):
            fit = {"status": "incomplete", "reason": "Complete or correct the pending setup fields."}
        elif raw is None:
            fit = {"status": "unknown", "reason": "No measured surface is saved in this setup."}
        elif data["cell_profile"] != "lc50s":
            fit = {"status": "invalid", "reason": "These registration records require the LC50S cell profile."}
        elif "sub" not in data.get("inputs", {}):
            fit = {"status": "incomplete", "reason": "Enter the substrate thickness before checking its measurements."}
        else:
            try:
                surface = substrate.from_request(json.dumps(raw, allow_nan=False), data["inputs"]["sub"])
                fit = {"status": "fit", "geometry": surface.metadata()}
            except ValueError as exc:
                fit = {"status": "invalid", "reason": str(exc)}
        if self.store.read(actor, ref).sha256 != expected:
            raise records.Conflict("setup changed while checking its measurements")
        return {"setup_ref": pin(setup), "measurement_fit": fit,
                "part_compatibility": {"status": "not_checked", "reason": "Check a selected build against this setup."},
                "installation_current": {"status": "unknown", "reason": "A saved measurement fit does not establish the current physical mounting."}}

    def _build(self, actor, ref, expected=None):
        if ref.kind != "build":
            raise ValueError("a build identity is required")
        build = self.store.read(actor, ref)
        if build is None:
            raise FileNotFoundError("build does not exist")
        if expected is not None and build.sha256 != expected:
            raise records.Conflict("build changed; keep the pending draft and reconcile")
        if build.record["data"]["status"] != "draft":
            raise ValueError("build is closed or archived; copy its settings to a new build")
        return build

    def save_inputs(self, actor, operation_id, ref, expected, *, draft, setup_ref,
                    installation_ref, source_assets):


        if ref.kind != "build":
            raise ValueError("a build identity is required")
        base = self.store.by_hash(actor, ref, expected)
        data = deepcopy(base.record["data"])
        if data["status"] != "draft":
            raise ValueError("build is closed or archived; copy its settings to a new build")
        data.update(draft=deepcopy(draft), setup_ref=setup_ref, installation_ref=installation_ref,
                    source_assets=source_assets)
        validate_build(data)
        from . import layer_history
        layer_history.validate_saved_fields(self.store, actor, ref, data["draft"])
        self._dependencies(actor, data)
        return self.store.commit(actor, operation_id, [records.Change(ref, expected, data)])[0]

    def revert_to_accepted(self, actor, operation_id, ref, expected):


        if ref.kind != "build":
            raise ValueError("a build identity is required")
        build = self.store.by_hash(actor, ref, expected)
        data = deepcopy(build.record["data"])
        if data["status"] != "draft":
            raise ValueError("build is closed or archived; copy its settings to a new build")
        accepted = self._pinned(actor, data["accepted_input_revision"])
        if accepted is None or accepted.ref != ref:
            raise ValueError("This build has no checked version to go back to.")
        before = accepted.record["data"]
        if data["cycle_applications"] != before["cycle_applications"]:
            raise ValueError("Auto cycles were applied after the last check, so only the latest version can be opened.")
        if _inputs(data) == _inputs(before):
            return build
        data.update(draft=deepcopy(before["draft"]), setup_ref=deepcopy(before["setup_ref"]),
                    installation_ref=deepcopy(before["installation_ref"]),
                    source_assets=deepcopy(before["source_assets"]))
        validate_build(data)
        self._dependencies(actor, data)
        return self.store.commit(actor, operation_id, [records.Change(ref, expected, data)])[0]

    def reopen_state(self, actor, build):


        data = build.record["data"]
        try:
            accepted = self._pinned(actor, data["accepted_input_revision"])
        except (ValueError, OSError):
            accepted = None
        if accepted is None or accepted.ref != build.ref:
            return None
        before = accepted.record["data"]
        return {"current": _inputs(data) == _inputs(before),
                "cycles_changed": data["cycle_applications"] != before["cycle_applications"],
                "saved_at": accepted.record.get("updated_at")}

    def _pinned(self, actor, value):
        if value is None:
            return None
        return self.store.revision(actor, records.Ref(value["workspace"], value["kind"], value["id"]),
                                   value["revision"], value["sha256"])

    def _dependencies(self, actor, data):
        setup = self._pinned(actor, data["setup_ref"])
        installation = self._pinned(actor, data["installation_ref"])
        plate = None
        if installation is not None:
            installed = installation.record["data"]
            if installed["setup_ref"] != data["setup_ref"]:
                raise ValueError("installation belongs to a different setup revision")
            plate = self._pinned(actor, installed["plate_ref"])
            for asset in installed["measurement_assets"]:
                self.store.asset(actor, asset)
        if setup is not None:
            setup_data = setup.record["data"]
            for asset in setup_data["fixture_assets"] + setup_data["controller_snapshot_assets"] + setup_data.get("measurement_assets", []):
                self.store.asset(actor, asset)
        sources = [(deepcopy(asset), self.store.asset(actor, asset)) for asset in data["source_assets"]]
        return {"setup": setup, "installation": installation, "plate": plate, "sources": sources}

    def check(self, actor, operation_id, ref, expected, pipeline, *, invariant=None):

        if ref.kind != "build":
            raise ValueError("a build identity is required")
        build = self.store.by_hash(actor, ref, expected)
        data = deepcopy(build.record["data"])
        if data["status"] != "draft":
            raise ValueError("build is closed or archived; copy its settings to a new build")
        dependencies = self._dependencies(actor, data)
        result = pipeline(deepcopy(data["draft"]), dependencies)
        data["accepted_input_revision"] = pin(build)
        accepted = self.store.commit(actor, operation_id, [records.Change(ref, expected, data)], invariant=invariant)[0]
        return CheckedBuild(accepted, result)

    def replay(self, actor, ref, expected, pipeline):
        build = self._build(actor, ref, expected)
        data = build.record["data"]
        if data["accepted_input_revision"] is None:
            raise ValueError("build inputs have not been accepted")
        accepted = self._pinned(actor, data["accepted_input_revision"])
        if accepted.ref != ref or _inputs(accepted.record["data"]) != _inputs(data):
            raise ValueError("draft changed after acceptance; check the current inputs")
        result = pipeline(deepcopy(data["draft"]), self._dependencies(actor, data))
        self._build(actor, ref, expected)
        return CheckedBuild(build, result)
