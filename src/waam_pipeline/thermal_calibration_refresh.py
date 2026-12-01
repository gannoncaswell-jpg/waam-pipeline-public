from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from . import build_routes, record_store, run_contexts, runs, run_camera_backfill
from . import thermal_calibration as tc, thermal_calibration_store


def _matches(saves, item, calibration):
    if (item.get("source") != "estimate" or item.get("voided")
            or not tc.finite(item.get("emissivity")) or not 0 < item["emissivity"] <= 1
            or tc.emissivity_key(item["emissivity"]) != tc.emissivity_key(calibration["emissivity"])):
        return False
    if item.get("serial"):
        return item["serial"] == calibration["serial"]
    bound = thermal_calibration_store.for_recording(saves, item.get("run_key"), item.get("emissivity"))
    return bound is not None and bound["id"] == calibration["id"]


def refresh(saves: Path, calibration: dict, *, actor: str) -> dict:


    if not calibration.get("accepted_by") or not calibration.get("accepted_at"):
        raise ValueError("refresh requires a human-accepted calibration")
    results, errors = [], []
    for path in sorted(Path(saves).glob("*/_runs/*/*_run.json")):
        workspace, run_id = path.parents[2].name, path.parent.name
        try:
            runs._no_links(path)
            record = runs._record(saves, workspace, run_id)
            if record.get("status") != "open" or runs._sealed(saves, workspace, record):
                continue
            observations = [*record.get("temperatures", [])]
            for row in record.get("layer_log", []):
                observations.extend((row.get("reading_provenance") or {}).values())
                observations.append(row.get("pre_weld_provenance") or {})
            if not any(_matches(saves, item, calibration) for item in observations):
                continue
            boundary = nullcontext()
            if runs._bound(saves, workspace, run_id):
                store = build_routes.store_for(saves, workspace, actor)
                context = store.read(actor, record_store.Ref(workspace, "run-context", run_id))
                if context is None:
                    raise ValueError("missing build context")
                binding = context.record["data"]["build_ref"]
                ref = record_store.Ref(binding["workspace"], "build", binding["id"])
                boundary = run_contexts.RunContexts(store).bound(actor, ref, run_id=run_id, allow_archived=True)
            with boundary:
                result = run_camera_backfill.backfill_run(saves, workspace, run_id, actor=actor,
                                                         allow_estimate=True, estimates_only=True)
            results.append({"workspace": workspace, "run": run_id, "changed": result["changed"],
                            "diagnostics": result["diagnostics"]})
        except (OSError, ValueError, RuntimeError, LookupError) as exc:
            errors.append({"workspace": workspace, "run": run_id, "error": str(exc)})
    return {"runs": results, "errors": errors}
