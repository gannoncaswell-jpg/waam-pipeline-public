from __future__ import annotations

from copy import deepcopy
import math

from . import build_records, execution_evidence, record_store as records, run_drafts, runs


def field_value(row, field):
    return row.get("readings", {}).get(field[8:]) if field.startswith("reading_") else row.get(field)


def accept(root, actor, data, payload, now=None):
    fields = dict(payload)
    evidence = fields.pop("cell_evidence", None)
    item = runs.layer_item(fields, now)
    if evidence is None:
        return item
    build_records._fields(evidence, {"archive", "run_key", "evidence_sha256", "fields"})
    if not any(link["active"] and link["role"] == "contributes" and link["archive"] == evidence["archive"] for link in data["links"]):
        raise records.Conflict("The selected evidence no longer contributes to this log.")
    matches = [selection["snapshot"] for selection in data["selections"].values()
               if selection["archive"] == evidence["archive"] and selection["layer"] == item["layer"]
               and selection.get("pass") == item.get("pass")]
    snapshot = next((candidate for candidate in matches if candidate["run_key"] == evidence["run_key"]
                     and candidate["evidence_sha256"] == evidence["evidence_sha256"]), None)
    if snapshot is None:
        key = execution_evidence.slot(item["layer"], item.get("pass"))
        candidates = run_drafts.cell_view(root, actor, evidence["archive"]["run"], granular=True)["layer_candidates"].get(key, [])
        snapshot = next((candidate for candidate in candidates if candidate["run_key"] == evidence["run_key"]
                         and candidate["evidence_sha256"] == evidence["evidence_sha256"]), None)
    if snapshot is None:
        raise records.Conflict("The cell evidence changed. Review it again before accepting its values.")
    accepted = evidence["fields"]
    if not isinstance(accepted, dict) or not accepted:
        raise ValueError("Choose which cell values to accept.")
    for field, value in accepted.items():
        if type(value) not in (int, float) or not math.isfinite(value) or field_value(item, field) != value:
            raise ValueError("Accepted cell values must match the saved row.")
        if field in ("current_a", "voltage_v", "arc_time_s"):
            if snapshot.get("coverage", {}).get("status") != "complete":
                raise ValueError("Incomplete arc coverage cannot supply a full-weld value.")
            key, tolerance = {"current_a": ("amps", .5), "voltage_v": ("volts", .05), "arc_time_s": ("arc_s", .5)}[field]
            original = snapshot.get(key)
        elif field in ("reading_0", "reading_10", "reading_30", "reading_60"):
            if item.get("readings_basis") != "arc_off":
                raise ValueError("Cell cooling values use arc-off timing.")
            mark = field[8:]
            thermal = snapshot.get("thermal") or {}
            if (thermal.get("cooling_range", {}).get(mark) is not None
                    or thermal.get("cooling_settling", {}).get(mark) is True):
                raise ValueError("An out-of-range or settling reading cannot fill the summary.")
            original = thermal.get("cooling", {}).get(mark)
            if original is not None and item["unit"] == "F":
                original = original * 9 / 5 + 32


            tolerance = .91 if item["unit"] == "F" else .51
        else:
            raise ValueError("This field has no accepted cell observation.")
        if original is None or abs(value - original) > tolerance + 1e-8:
            raise ValueError("Accepted value differs from its cell evidence.")
    item["cell_evidence"] = {**deepcopy(evidence), "snapshot": deepcopy(snapshot),
                             "accepted_by": actor, "accepted_at": runs._now(now).isoformat()}
    return item
