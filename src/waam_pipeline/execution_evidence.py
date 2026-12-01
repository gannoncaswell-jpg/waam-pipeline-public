from __future__ import annotations

from bisect import bisect_right
import copy
import hashlib
import json
import math
import re

from . import weld_evidence


def slot(layer, pass_number=None):
    return str(layer) if pass_number is None else f"{layer}:p{pass_number}"


SPLIT_RULE_VERSION = 2
DROPOUT_MERGE_S = 1.0
DROPOUT_MAX_FRACTION = 0.25
DROPOUT_MAX_COUNT_PER_MIN = 30.0


_OWN_REASON = re.compile(r"^(\d+ (recording gaps?|arc-detect (blips?|dropouts?))\b|Excessive gaps:)")


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'s' if count != 1 else ''}"


def dropout_reason(gaps: int, blips: int, *, period=None, other: int = 0) -> str:


    kinds = []
    if gaps:
        kinds.append(_plural(gaps, "recording gap") + " (no sample read arc-off: a missing sample or a cadence step)")
    if blips:
        kinds.append(_plural(blips, "arc-detect blip") + " (samples read arc-off)")
    if other:
        kinds.append(_plural(other, "arc-detect dropout"))
    period = weld_evidence.cadence(period)
    basis = (f"the recorder's stamped sample period, {period:g} s" if period is not None
             else "no verified sample period")
    return (f"{' and '.join(kinds)} folded in: each a break of at most {DROPOUT_MERGE_S:g} s in the same pass, "
            f"line run going forward, read as the same attempt, not a re-strike ({basis}). "
            "Arc time counts recorded sample intervals only, not the breaks.")


def excessive_reason() -> str:
    return (f"Excessive gaps: the folded breaks exceed {DROPOUT_MAX_FRACTION:.0%} of the attempt's span or "
            f"{DROPOUT_MAX_COUNT_PER_MIN:g} per minute, so much of this attempt was not recorded as arc-on; "
            "its figures are a rough estimate.")


def with_dropouts(coverage: dict, gaps: int = 0, blips: int = 0, *, excessive: bool = False, other: int = 0) -> dict:


    count = gaps + blips + other
    reasons = [reason for reason in coverage.get("reasons") or [] if not _OWN_REASON.match(str(reason))]
    if not count:
        return {**coverage, "reasons": reasons}
    reasons.append(dropout_reason(gaps, blips, period=coverage.get("sample_period_s"), other=other))
    if excessive:
        reasons.append(excessive_reason())
    result = {**coverage, "dropouts": count, "dropout_gaps": gaps, "dropout_blips": blips, "reasons": reasons}
    result.pop("excessive_gaps", None)
    if excessive:
        result["excessive_gaps"] = True
    if result.get("status") == "complete":
        result["status"] = "partial"
    return result


def fold_counts(items) -> dict:


    total = {"gaps": 0, "blips": 0, "other": 0, "excessive": False}
    for item in items:
        if not isinstance(item, dict):
            continue
        if "status" in item:
            gaps, blips = item.get("dropout_gaps"), item.get("dropout_blips")
        else:
            gaps, blips = item.get("gaps"), item.get("blips")
        count = item.get("dropouts")
        gaps = gaps if type(gaps) is int and gaps > 0 else 0
        blips = blips if type(blips) is int and blips > 0 else 0
        count = count if type(count) is int and count > 0 else 0
        total["gaps"] += gaps
        total["blips"] += blips
        total["other"] += max(0, count - gaps - blips)
        total["excessive"] = total["excessive"] or bool(item.get("excessive") or item.get("excessive_gaps"))
    return total


def apply_fold(coverage, items):

    fold = fold_counts(items)
    if not isinstance(coverage, dict) or not (fold["gaps"] or fold["blips"] or fold["other"]):
        return coverage
    return with_dropouts(coverage, fold["gaps"], fold["blips"], excessive=fold["excessive"], other=fold["other"])


def split(samples, sequences, *, job, blocks, period) -> list[dict]:


    starts = [block["line_from"] for block in blocks]
    period = weld_evidence.cadence(period)
    wanted = str(job).upper()

    def mapped(sample):
        if not sample[3] or str(sample[1]).upper() != wanted or sample[2] is None:
            return None
        index = bisect_right(starts, sample[2]) - 1
        return index if index >= 0 and sample[2] <= blocks[index]["line_to"] else None
    groups = []
    active = None
    foreign = False
    clock = high = None
    off = 0
    for index, sample in enumerate(samples):
        mapped_pass = mapped(sample)
        if mapped_pass is None:
            if active is not None:
                delta = sample[0] - clock
                if sample[3] or not math.isfinite(delta) or delta <= 0:
                    foreign = True
                elif str(sample[1]).upper() != wanted:
                    foreign = True
                else:
                    off += 1
                    if sample[2] is not None:
                        if sample[2] < high:
                            foreign = True
                        high = max(high, sample[2])
                if math.isfinite(sample[0]):
                    clock = max(clock, sample[0])
            continue
        boundary, kind = active is None, None
        if active is not None:
            at = active["indices"][-1]
            last = samples[at]
            delta = sample[0] - last[0]
            if (foreign or active["pass"] != mapped_pass or sample[2] < high
                    or not math.isfinite(delta) or not sample[0] > clock):
                boundary = True
            else:
                broken = (index != at + 1 or sequences[index] != sequences[at] + 1
                          or (period is not None and delta > 2 * period + 1e-9))
                if broken and delta > DROPOUT_MERGE_S + 1e-9:
                    boundary = True
                elif broken:
                    kind = "blips" if off else "gaps"
        if boundary:
            active = {"pass": mapped_pass, "indices": [], "dropouts": 0, "gaps": 0, "blips": 0, "breaks": [],
                      "gap_s": 0.0, "excessive": False}
            groups.append(active)
        elif kind is not None:
            active[kind] += 1
            active["dropouts"] += 1
            active["breaks"].append((sequences[active["indices"][-1]], sequences[index]))
            active["gap_s"] += sample[0] - samples[active["indices"][-1]][0]
        active["indices"].append(index)
        foreign, off, clock, high = False, 0, sample[0], sample[2]
    for group in groups:
        if group["dropouts"]:
            span = samples[group["indices"][-1]][0] - samples[group["indices"][0]][0]
            group["excessive"] = (group["gap_s"] > DROPOUT_MAX_FRACTION * span + 1e-9
                                  or group["dropouts"] * 60.0 > DROPOUT_MAX_COUNT_PER_MIN * span + 1e-9)
    return groups


def attempts(samples, sequences, *, job, blocks, rows, run_key, artifact, scales, period, complete):


    period = weld_evidence.cadence(period)
    groups = split(samples, sequences, job=job, blocks=blocks, period=period)
    known_scales = [scales.get(name) for name in ("volts", "amps", "wfs")] if isinstance(scales, dict) else [None] * 3
    valid_scales = [type(value) in (int, float) and math.isfinite(value) and 0 < value < 1e6 for value in known_scales]
    result = []
    for group in groups:
        indices = group["indices"]
        first, last = indices[0], indices[-1]
        members = {id(samples[index]) for index in indices}
        window = samples[max(0, first - 1):last + 2]
        figures = weld_evidence.summarize(window, lambda sample, members=members: "pass" if id(sample) in members else None,
            [value if valid else 1 for value, valid in zip(known_scales, valid_scales)],
            period=period, complete=complete)["pass"]
        if not all(valid_scales):
            for key in ("volts", "amps", "wfs", "wfs_mm_min", "energy_j", "covered_energy_j"):
                figures[key] = None
            figures["coverage"]["reasons"].append("Channel scales are not recorded; engineering values are unavailable.")
        if group["dropouts"]:
            figures["coverage"] = with_dropouts(figures["coverage"], group["gaps"], group["blips"],
                                                excessive=group["excessive"])
            figures["arc_s"] = figures["energy_j"] = None
        row = rows[group["pass"]]
        physical, bead = row.get("physical_layer"), row.get("bead_label")
        label = f"layer {physical}" if physical is not None else f"IR layer {row['layer']} (physical mapping unknown)"
        if bead is not None:
            label += f" · bead {bead}"
        entry = {**{key: value for key, value in figures.items() if not key.startswith("_")},
            "execution_id": f"recording:{run_key}:arc:{sequences[first]}", "artifact_id": artifact,
            "pass_id": f"{artifact}:pass:{row['pass']}", "pass": row["pass"], "ir_layer_index": row["layer"],
            "physical_layer": physical, "bead_label": bead, "label": label + f" · pass {row['pass']}",
            "run_key": run_key, "seq_from": sequences[first], "seq_to": sequences[last],
            "elapsed_start_s": samples[first][0], "elapsed_end_s": samples[last][0],
            "thermal": {}, "planned_length_mm": row.get("length_mm"), "heat_input_kj_mm": None}
        if group["dropouts"]:
            entry.update(dropouts=group["dropouts"], gaps=group["gaps"], blips=group["blips"],
                         breaks=[list(pair) for pair in group["breaks"]])
        if row.get("report_attribution"):
            entry["report_attribution"] = copy.deepcopy(row["report_attribution"])
        entry["evidence_sha256"] = fingerprint(entry)
        result.append(entry)
    return result


RUN_SNAPSHOT = "run-snapshot"
CONTROLLER_WATCH = "controller-watch"
STAGE2_UPLOAD = "stage2-upload"
CAPTURE_SOURCES = (RUN_SNAPSHOT, CONTROLLER_WATCH, STAGE2_UPLOAD)
STAGE2_UPLOAD_QUALIFICATION = (
    "Stage 2 cycle job cut from the master's recording by executing job. Its bytes are proven by the "
    "upload: the job Fred filed for this cycle is the one uploaded, and the box read it back from the "
    "controller identical, or identical apart from the controller's own re-save formatting (both "
    "hashes kept). Fred never overwrites a job on the controller.")


def stage2_capture(send: dict, filed_sha: str) -> dict:

    result = send.get("result") or {}
    return {"source": STAGE2_UPLOAD, "path": "JOB/" + str(send.get("name", "")).upper() + ".JBI",
            "sha256": filed_sha, "readback_sha256": result.get("readback_sha256"), "send": send.get("id"),
            "uploaded_at": send.get("finished_at"), "qualification": STAGE2_UPLOAD_QUALIFICATION}


def stage2_segment(run_key: str, job: str) -> str:


    return f"recording:{run_key}:job:{job}"


NAME_ONLY_CAVEAT = ("Matched by job name only: the cell kept no copy of the job that ran, so these figures "
                    "assume it was the export Fred filed under that name before the run. A change made at the "
                    "pendant would not show here.")


def fingerprint(entry):
    return hashlib.sha256(json.dumps({key: value for key, value in entry.items() if key != "evidence_sha256"},
                                    sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def containing(snapshot, choices):


    if not isinstance(snapshot, dict):
        return None
    low, high = snapshot.get("seq_from"), snapshot.get("seq_to")
    if type(low) is not int or type(high) is not int:
        return None
    return next((choice for choice in choices if choice.get("run_key") == snapshot.get("run_key")
                 and choice.get("pass") == snapshot.get("pass") and type(choice.get("seq_from")) is int
                 and type(choice.get("seq_to")) is int and choice["seq_from"] <= low and high <= choice["seq_to"]),
                None)


def stamped(snapshot):


    return {**snapshot, "split_rule": SPLIT_RULE_VERSION}


def split_rule(snapshot):


    if not isinstance(snapshot, dict) or "split_rule" not in snapshot:
        return 1
    value = snapshot["split_rule"]
    return value if type(value) is int else None


def merged(snapshot, choices):


    if split_rule(snapshot) != 1:
        return None
    found = containing(snapshot, choices)
    if found is None or (found["seq_from"], found["seq_to"]) == (snapshot["seq_from"], snapshot["seq_to"]):
        return None
    count, breaks = found.get("dropouts"), found.get("breaks")
    if type(count) is not int or count <= 0 or not isinstance(breaks, list):
        return None
    pairs = [pair for pair in breaks if isinstance(pair, (list, tuple)) and len(pair) == 2]
    if not any(snapshot["seq_to"] == before or snapshot["seq_from"] == after for before, after in pairs):
        return None
    return found


def choices(attempts, rows):

    result = {}
    for item in attempts:
        layer = item["ir_layer_index"]
        result.setdefault(slot(layer, item["pass"]), []).append(item)
        if sum(row["layer"] == layer for row in rows) == 1:
            result.setdefault(slot(layer), []).append(item)
    return result
