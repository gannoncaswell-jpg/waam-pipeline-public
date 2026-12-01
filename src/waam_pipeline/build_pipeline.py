from __future__ import annotations

import json

from . import build_records, record_store as records


class PipelineInputError(ValueError):


    def __init__(self, message, *, registration_ok=False):
        super().__init__(message)
        self.registration_ok = registration_ok


_SETUP_LABELS = {"sub": "plate thickness", "wire": "wire diameter", "filler": "filler metal",
                 "fixture": "training block answer"}


def inputs(draft, dependencies, allowed):
    if draft["validation"] != "unvalidated" or draft["pending_text"]:
        raise PipelineInputError("Complete or correct the pending fields before checking this build.")
    params = dict(draft["normalized"])
    if set(params) - (set(allowed) - {"library"}):
        raise PipelineInputError("This build contains unsupported calculation inputs.")
    if any(type(value) not in (str, int, float) for value in params.values()):
        raise PipelineInputError("Calculation inputs must use the saved scalar unit boundaries.")
    if params.get("kind") not in ("wall", "stl"):
        raise PipelineInputError("Choose a practice part or upload a 3D part file (STL).")
    editor = draft.get("editor")
    if editor is not None:
        source = editor["source"]
        if editor["pendingFile"]:
            raise PipelineInputError("Reselect and save the pending STL before checking this build.")
        is_stl = source["kind"] == "upload" or (source["kind"] == "library" and not source["id"].startswith("sample:"))
        if is_stl != (params["kind"] == "stl"):
            raise PipelineInputError("The saved editor source differs from the calculation source. Save the selected source again.")
    params = _context(params, dependencies)
    sources = [body for asset, body in dependencies["sources"] if asset["media_type"] == "model/stl"]
    if params["kind"] == "stl" and len(sources) != 1:
        raise PipelineInputError("Choose exactly one preserved original STL source for this build.")
    return params, sources[0] if params["kind"] == "stl" else None


_PLATE_FIELDS = ("wbSub", "wbCellProfile", "wbSubstrateRegistration")


def plate_inputs(draft, dependencies, allowed):


    pending = [field for field in _PLATE_FIELDS if field in draft["pending_text"]]
    if pending:
        raise PipelineInputError("Complete or correct the plate thickness and cell before registering the plate.")
    params = {key: value for key, value in draft["normalized"].items()
              if key in allowed and type(value) in (str, int, float)}
    return _context(params, dependencies, setup_keys=("sub",))


def _context(params, dependencies, *, setup_keys=None):


    params = dict(params)
    setup, installation = dependencies["setup"], dependencies["installation"]
    registration = None
    pinned = "the setup this build uses"
    if setup is not None:
        data = setup.record["data"]
        pinned = f"setup \u201c{data['name'] or 'unnamed'}\u201d (revision {setup.record['revision']}), which this build uses"
        if data.get("pending_text"):
            raise PipelineInputError("Complete or correct the pending fields in this build's pinned setup.")
        for key, value in data.get("inputs", {}).items():
            if setup_keys is not None and key not in setup_keys:
                continue
            if key in params:
                same = float(params[key]) == value if key in ("wire", "sub") else params[key] == value
                if not same:
                    label = _SETUP_LABELS.get(key, key)
                    raise PipelineInputError(f"The build's {label} differs from {pinned}. Load the setup again, or "
                                             "save the setup to keep the new value as a new revision.")
            params[key] = value
        if data["fixture_assets"] and setup_keys is None:
            raise PipelineInputError("This setup's custom fixture geometry needs a supported geometry adapter before checking.")
        profile = data["cell_profile"]
        if profile is not None:
            if params.get("cell_profile", profile) != profile:
                raise PipelineInputError(f"The build cell profile differs from {pinned}. Load the setup again, or "
                                         "save the setup to keep the new cell as a new revision.")
            params["cell_profile"] = profile
        registration = data["registration_inputs"]
    if installation is not None:
        data = installation.record["data"]
        if data["continuity"] == "ended":
            raise PipelineInputError("This installation has ended. Select the current installation before checking.")
        if data["fit_inputs"] is not None:
            if not data["measurement_assets"]:
                raise PipelineInputError("Installation registration needs its original measurement evidence.")
            registration = data["fit_inputs"]
    plate = dependencies.get("plate")
    if plate is not None and plate.record["data"]["dimensions_mm"] is not None:
        thickness = plate.record["data"]["dimensions_mm"]["thickness"]
        if "sub" in params and float(params["sub"]) != thickness:
            raise PipelineInputError(f"The build's plate thickness differs from its plate record ({thickness:g} mm). Enter that thickness.")
        params["sub"] = thickness
    if registration is not None:
        raw = params.get("substrate_registration")
        if raw and json.loads(raw) != registration:
            if installation is not None and installation.record["data"]["fit_inputs"] is not None:

                raise PipelineInputError("The measured surface differs from the one in this build's installation "
                                         "record, which the page cannot change yet. Clear the registration to use it.")
            raise PipelineInputError(f"The measured surface differs from the one saved in {pinned}. Calculate & apply the "
                                     "saved corners unchanged, or save the setup to keep the new measurements as a new revision.")
        params["substrate_registration"] = json.dumps(registration, sort_keys=True)
    return params


def check(runtime, store, actor, ref, expected, *, operation_id=None, email=None):

    service = build_records.Builds(store)
    candidate = {}

    def calculate(draft, dependencies):
        params, source = inputs(draft, dependencies, runtime._REQUEST_KEYS)


        with runtime._ws_lock(ref.workspace, ref.id):
            candidate["gen"] = runtime._bump_gen(ref.workspace, ref.id)

            cached = runtime._state(ref.workspace, ref.id).pop("fit_prepared", None)
        prepared = cached[1] if cached is not None and cached[0] == expected else None
        try:
            return runtime._run_slice(params, source, ref.workspace, email,
                                      build_id=ref.id, candidate=candidate, prepared=prepared)
        except ValueError as exc:
            raise PipelineInputError(str(exc), registration_ok=bool(candidate.get("registration_ok"))) from exc

    def generation_current(unused=None):
        with runtime._ws_lock(ref.workspace, ref.id):
            if runtime._state(ref.workspace, ref.id)["gen"] != candidate["gen"]:
                raise records.Conflict("A newer check started for this build. Keep its latest result.")

    if operation_id is None:


        with runtime._ws_lock(ref.workspace, ref.id):
            st = runtime._state(ref.workspace, ref.id)
            live = st.get("state") if st.get("build_revision_sha256") == expected else None
        if live is not None:
            return service.replay(actor, ref, expected, lambda draft, dependencies: {"state": live})
        checked = service.replay(actor, ref, expected, calculate)
    else:
        checked = service.check(actor, operation_id, ref, expected, calculate, invariant=generation_current)
    candidate["build_revision_sha256"] = checked.revision.sha256
    candidate["state"]["meta"]["build_revision_sha256"] = checked.revision.sha256
    candidate["state"]["meta"]["viewer_owner"] = actor
    candidate["html"] = runtime.render_studio(candidate["state"], hosted=runtime._HOSTED_ASSETS)
    with store._boundary():
        store._permission(actor, "read", ref)
        current = store._read(ref)
        if current is None or current.sha256 != checked.revision.sha256:
            raise records.Conflict("The saved build changed while checking. Reload before using this result.")
        with runtime._ws_lock(ref.workspace, ref.id):
            generation_current()
            with runtime._LOCK:
                runtime._STATES[runtime._state_key(ref.workspace, ref.id)].update(candidate)
    return checked


def plate(runtime, store, actor, ref, expected):


    service = build_records.Builds(store)
    build = service._build(actor, ref, expected)
    params = plate_inputs(build.record["data"]["draft"], service._dependencies(actor, build.record["data"]),
                          runtime._REQUEST_KEYS)


    raw = params.get("substrate_registration") or ""
    if not raw:
        return {"ok": True, "substrate": None, "registration": ""}
    try:
        return {**runtime.plate_preview(params), "registration": raw}
    except ValueError as exc:
        raise PipelineInputError(str(exc)) from exc


def fit(runtime, store, actor, ref, expected, *, email=None):


    service = build_records.Builds(store)
    build = service._build(actor, ref, expected)
    params, source = inputs(build.record["data"]["draft"], service._dependencies(actor, build.record["data"]),
                            runtime._REQUEST_KEYS)
    candidate = {}
    try:
        result = runtime._run_slice(params, source, ref.workspace, email, build_id=ref.id, candidate=candidate,
                                    fit_only=True)
    except ValueError as exc:
        raise PipelineInputError(str(exc), registration_ok=bool(candidate.get("registration_ok"))) from exc

    with runtime._ws_lock(ref.workspace, ref.id):
        runtime._state(ref.workspace, ref.id)["fit_prepared"] = (expected, result.pop("_prepared"))
    return result


def correct_placement(runtime, store, actor, ref, expected, *, email=None):


    service = build_records.Builds(store)
    build = service._build(actor, ref, expected)
    params, source = inputs(build.record["data"]["draft"],
                            service._dependencies(actor, build.record["data"]), runtime._REQUEST_KEYS)
    candidate = {}
    with runtime._ws_lock(ref.workspace, ref.id):


        candidate["gen"] = runtime._state(ref.workspace, ref.id)["gen"]
    try:
        runtime._run_slice({**params, "correct": "1"}, source, ref.workspace, email,
                            build_id=ref.id, candidate=candidate)
    except ValueError as exc:
        raise PipelineInputError(str(exc)) from exc
    with store._boundary():
        service._build(actor, ref, expected)
        with runtime._ws_lock(ref.workspace, ref.id):
            if runtime._state(ref.workspace, ref.id)["gen"] != candidate["gen"]:
                raise records.Conflict("A newer calculation started. Keep its latest placement.")
    effective = candidate["request"]["params"]
    if not candidate["state"]["meta"].get("placement") or not all(key in effective for key in ("ox", "oy")):
        raise PipelineInputError("Enable the LC cell model before searching for a clear placement.")
    return {"expected": expected, "offsets": {key: effective[key] for key in ("ox", "oy")},
            "correction": candidate["state"]["meta"].get("correction")}
