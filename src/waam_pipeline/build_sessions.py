from __future__ import annotations

from . import build_records, record_store as records, step_gates
from .clearance import TorchModel
from .studio import build_state, render_studio
from .toolpath import Toolpath


def page(runtime, store, actor, ref, *, email=None, view=None, working=None):
    build = store.read(actor, ref)
    if build is None:
        raise FileNotFoundError("build not found")
    data = build.record["data"]
    state = build_state(Toolpath([]), empty_draft=True, title=data["name"], workbench=True, workspace=ref.workspace,
                        email=email, request_params={}, violations=None, shape="wall",
                        ornl_status=runtime.ornl.availability(), fill_status=runtime.native_fill.availability())
    setup = None
    if data["setup_ref"] is not None:
        pin = data["setup_ref"]
        setup = store.revision(actor, records.Ref(pin["workspace"], "setup", pin["id"]), pin["revision"], pin["sha256"])
    state["meta"].update(build_id=ref.id, build_revision_sha256=build.sha256, gen=0,
        clearance_checked=False, viewer_owner=actor,
        registration_ctwd_mm=TorchModel.yaskawa_accufast_45().stackup.ctwd_mm,
        build_view=view, saved_build={"sha256": build.sha256, "record": build.record},
        build_reopen=build_records.Builds(store).reopen_state(actor, build),

        working_copy=working if working is not None and working.get("base_sha256") == build.sha256 else None,
        pinned_setup=None if setup is None else {"sha256": setup.sha256, "record": setup.record})


    build_records.validate_build(data)
    step_gates.embed(state)
    return render_studio(state, hosted=runtime._HOSTED_ASSETS)
