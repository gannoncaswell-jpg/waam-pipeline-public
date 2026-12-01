from __future__ import annotations

import math


def cadence(value):
    return float(value) if type(value) in (int, float) and math.isfinite(value) and 0 < value <= 60 else None


def summarize(samples, key_for, scales, *, period=None, complete=False):

    period = cadence(period)
    groups = {}
    previous = None
    previous_key = None
    clock_valid = True
    for sample in samples:
        key = key_for(sample) if sample[3] else None
        if key is not None:
            item = groups.setdefault(key, {"samples": 0, "seconds": 0.0, "integrals": [0.0] * 3,
                "energy": 0.0, "gaps": 0, "intervals": 0, "leading": False, "trailing": False,
                "first": sample[0], "last": sample[0]})
            item["samples"] += 1
            item["last"] = sample[0]
            item["trailing"] = False
        if previous is not None:
            delta = sample[0] - previous[0]
            if not math.isfinite(delta) or delta <= 0:
                clock_valid = False
            values = [*previous[4:7], *sample[4:7]]
            valid = (period is not None and 0 < delta <= 2 * period + 1e-9
                     and all(type(v) in (int, float) and math.isfinite(v) for v in values))
            if not valid:
                for affected in {key, previous_key} - {None}:
                    groups[affected]["gaps"] += 1
            elif key != previous_key:
                if key is not None:
                    if previous_key is not None or not previous[3]:
                        groups[key]["leading"] = True
                    else:
                        groups[key]["gaps"] += 1
                if previous_key is not None:
                    if key is not None or not sample[3]:
                        groups[previous_key]["trailing"] = True
                    else:
                        groups[previous_key]["gaps"] += 1
            elif key is not None:
                item = groups[key]
                item["seconds"] += delta
                item["intervals"] += 1
                for index, scale in enumerate(scales):
                    item["integrals"][index] += (previous[4 + index] + sample[4 + index]) * scale * delta / 2
                item["energy"] += ((previous[4] * scales[0]) * (previous[5] * scales[1])
                                   + (sample[4] * scales[0]) * (sample[5] * scales[1])) * delta / 2
        previous, previous_key = sample, key
    result = {}
    for key, item in groups.items():
        reasons = []
        if period is None:
            reasons.append("Recording has no verified sample period.")
        if item["gaps"]:
            reasons.append("Missing, invalid or non-advancing sample intervals.")
        if not clock_valid:
            reasons.append("The recording clock is not consistently advancing.")
        if not item["leading"] or not item["trailing"]:
            reasons.append("The start or end of this weld is not bracketed by samples.")
        if not complete:
            reasons.append("Complete recording coverage is not established.")
        if not item["intervals"]:
            reasons.append("No valid adjacent arc-on sample interval.")
        status = "unknown" if period is None else "partial" if reasons else "complete"
        seconds = item["seconds"]
        means = [value / seconds if seconds else None for value in item["integrals"]]
        rounded = lambda value: None if value is None else round(value, 6)
        result[key] = {"samples": item["samples"], "volts": rounded(means[0]), "amps": rounded(means[1]),
            "wfs": rounded(means[2]), "wfs_mm_min": rounded(None if means[2] is None else means[2] * 25.4),
            "arc_s": rounded(seconds) if status == "complete" else None,
            "energy_j": rounded(item["energy"]) if status == "complete" else None,
            "covered_arc_s": rounded(seconds), "covered_energy_j": rounded(item["energy"]),
            "coverage": {"status": status, "sample_period_s": period, "intervals": item["intervals"],
                         "gaps": item["gaps"], "boundary_uncertainty_s": None if period is None else 2 * period,
                         "time_basis_valid": clock_valid,
                         "algorithm": "arc-adjacent-v1", "reasons": reasons},
            "_first_s": item["first"], "_last_s": item["last"]}
    return result
