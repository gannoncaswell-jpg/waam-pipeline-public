from __future__ import annotations

import math
from typing import Any


def _is_num(val: Any) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(val)
    )


def _to_float(val: Any) -> float | None:
    return float(val) if _is_num(val) else None


def _to_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, float) and math.isfinite(val) and val.is_integer():
        return int(val)
    return None


def _valid_pulse(vec: Any) -> list[int] | None:
    if not isinstance(vec, (list, tuple)) or len(vec) != 6:
        return None
    res = []
    for x in vec:
        iv = _to_int(x)
        if iv is None:
            return None
        res.append(iv)
    return res


def _valid_xyz(vec: Any) -> list[float] | None:
    if not isinstance(vec, (list, tuple)) or len(vec) != 3:
        return None
    res = []
    for x in vec:
        fv = _to_float(x)
        if fv is None:
            return None
        res.append(fv)
    return res


def _valid_xy(vec: Any) -> list[float] | None:
    if not isinstance(vec, (list, tuple)) or len(vec) != 2:
        return None
    res = []
    for x in vec:
        fv = _to_float(x)
        if fv is None:
            return None
        res.append(fv)
    return res


def _match_job(c_cyc: int | None, c_file: str | None, c_job: str | None, jobs: list[dict[str, Any]]):
    matched = []
    for j in jobs:
        if not isinstance(j, dict):
            continue
        sc = j.get("sidecar")
        sc_cyc_dict = sc.get("cycle") if isinstance(sc, dict) and isinstance(sc.get("cycle"), dict) else {}
        sc_cyc = _to_int(sc_cyc_dict.get("cycle"))
        if c_file is not None:
            if j.get("name") == c_file:
                if sc_cyc is None or c_cyc is None or sc_cyc == c_cyc:
                    matched.append(j)
        elif c_job is not None:
            if j.get("job_name") == c_job:
                if sc_cyc is not None and c_cyc is not None and sc_cyc == c_cyc:
                    matched.append(j)
    return matched[0] if len(matched) == 1 else None


def build(record: dict[str, Any] | None, figures: dict[str, Any] | None) -> dict[str, Any]:
    notes: list[str] = []
    rows: list[dict[str, Any]] = []

    if not isinstance(record, dict) or not isinstance(record.get("cycles"), list):
        return {"cycles": rows, "final": {}, "notes": notes}

    jobs = figures.get("jobs") if isinstance(figures, dict) and isinstance(figures.get("jobs"), list) else []

    for c in record["cycles"]:
        if not isinstance(c, dict):
            notes.append("Skipped invalid cycle entry: not a dict")
            continue

        cyc_num = c.get("cycle")
        if type(cyc_num) is not int or cyc_num < 1:
            notes.append("Skipped invalid cycle number")
            continue
        status = str(c.get("status") or "")
        job_name = c.get("job")
        file_name = c.get("file")
        summ = c.get("summary") if isinstance(c.get("summary"), dict) else {}
        def field(key, summary=summ, cycle=c):
            return summary[key] if key in summary else cycle.get(key)

        layers = c.get("layers")
        c_first, c_last = None, None
        if isinstance(layers, (list, tuple)) and len(layers) == 2:
            c_first, c_last = _to_int(layers[0]), _to_int(layers[1])

        n_present = "n" in summ or "n" in c
        c_n = _to_int(field("n"))
        n_conflicted = n_present and (c_n is None or c_n < 1)
        if c_first is not None and c_last is not None and c_last >= c_first:
            computed_n = c_last - c_first + 1
            if not n_present:
                c_n = computed_n
            elif c_n != computed_n:
                n_conflicted = True
                notes.append(f"Cycle {cyc_num}: layer range {layers} conflicts with n={c_n}")

        job_match = _match_job(cyc_num, file_name, job_name, jobs)
        sc = job_match.get("sidecar") if isinstance(job_match, dict) and isinstance(job_match.get("sidecar"), dict) else {}
        sc_cyc = sc.get("cycle") if isinstance(sc.get("cycle"), dict) else {}
        sc_stations = sc.get("stations") if isinstance(sc.get("stations"), list) else []

        suppress_geom = False
        if not job_match:
            suppress_geom = True
            notes.append(f"Cycle {cyc_num}: no unique matching sidecar job "
                         f"(file: {file_name or 'not recorded'}, job: {job_name or 'not recorded'})")
        else:
            sc_first = _to_int(sc_cyc.get("first"))
            sc_last = _to_int(sc_cyc.get("last"))
            if (sc_first is not None and c_first is not None and sc_first != c_first) or \
               (sc_last is not None and c_last is not None and sc_last != c_last):
                suppress_geom = True
                notes.append(f"Cycle {cyc_num}: sidecar layer range [{sc_first}, {sc_last}] conflicts with cycle {layers}")

        base_val = _to_int(c.get("sense_base"))
        if base_val is None and not suppress_geom:
            base_val = _to_int(sc_cyc.get("sense_base"))

        step_val = _to_float(field("step_mm"))
        if "step_mm" not in summ and "step_mm" not in c and not suppress_geom:
            step_val = _to_float(sc_cyc.get("step_mm"))

        is_measured = status in ("imported", "applied") and not c.get("voided")
        raw_growth = _to_float(field("growth_raw_mm")) if is_measured else None
        applied_growth = _to_float(field("growth_mm")) if is_measured else None
        clamped = field("clamped") if is_measured and type(field("clamped")) is bool else None

        records = c.get("records") if isinstance(c.get("records"), list) else []
        hits_list = c.get("hits") if isinstance(c.get("hits"), list) else []
        touches_val = _to_int(c.get("touches"))
        num_touches = touches_val if touches_val is not None and touches_val >= 0 else 0
        if num_touches > max(80, len(records), len(hits_list), len(sc_stations)):
            notes.append(f"Cycle {cyc_num}: unsupported declared touch count; using archived rows")
            num_touches = 0
        total_slots = max(len(records), len(hits_list), len(sc_stations) if not suppress_geom else 0, num_touches)

        s_labels = field("labels") if isinstance(field("labels"), list) else []
        s_errors = field("errors_mm") if isinstance(field("errors_mm"), list) else []
        s_top_z = field("top_z_mm") if isinstance(field("top_z_mm"), list) else []
        s_station_xy = field("station_xy_mm") if isinstance(field("station_xy_mm"), list) else []

        duplicates = {str(k) for k in s_labels if s_labels.count(k) > 1}
        if duplicates:
            notes.append(f"Cycle {cyc_num}: duplicate contact labels; ambiguous values suppressed")
        if s_labels and len(s_errors) not in (0, len(s_labels)):
            notes.append(f"Cycle {cyc_num}: raw error array length differs from contact labels")
        total_slots = max(total_slots, len(s_labels))
        label_to_err = {str(k): _to_float(v) for k, v in zip(s_labels, s_errors) if _is_num(v) and str(k) not in duplicates}
        label_to_z = {str(k): _to_float(v) for k, v in zip(s_labels, s_top_z) if _is_num(v) and str(k) not in duplicates}
        label_to_xy = {str(k): _valid_xy(v) for k, v in zip(s_labels, s_station_xy) if _valid_xy(v) is not None and str(k) not in duplicates}

        station_rows = []

        for idx in range(total_slots):
            p_label = f"P{base_val + idx:03d}" if base_val is not None else None
            if p_label is None and idx < len(s_labels) and total_slots == len(s_labels):
                p_label = str(s_labels[idx])
            disp_label = p_label if p_label is not None else f"Station {idx + 1}"

            hit = None
            if idx < len(hits_list):
                h_val = hits_list[idx]
                if h_val in (0, False, "0"):
                    hit = False
                elif h_val in (1, True, "1"):
                    hit = True
            elif p_label is not None and p_label in s_labels and p_label not in duplicates:
                hit = True

            if hit is False and p_label is not None and p_label in label_to_err:
                notes.append(f"Cycle {cyc_num} station {disp_label}: hit is 0 but present in summary; suppressing measurement")

            if not is_measured:
                hit = None

            raw_p = _valid_pulse(records[idx]) if idx < len(records) else None

            sc_st = sc_stations[idx] if (not suppress_geom and idx < len(sc_stations) and isinstance(sc_stations[idx], dict)) else {}
            exp_xyz = _valid_xyz(sc_st.get("expected"))
            pass_idx = _to_int(sc_st.get("pass_index"))
            arc_mm = _to_float(sc_st.get("arc_mm"))

            st_xy = label_to_xy.get(p_label) if p_label else None
            raw_err, meas_z, basis = None, None, None

            if is_measured and hit is True:
                raw_err = label_to_err.get(p_label)
                if p_label in label_to_z:
                    meas_z = label_to_z[p_label]
                    basis = "recorded survey"
                elif exp_xyz is not None and raw_err is not None:
                    meas_z = exp_xyz[2] + raw_err
                    basis = "expected Z + archived raw error"

            station_rows.append({
                "index": idx,
                "label": disp_label,
                "hit": hit,
                "pass_index": pass_idx,
                "arc_mm": arc_mm,
                "expected_xyz_mm": exp_xyz,
                "station_xy_mm": st_xy,
                "measured_top_z_mm": meas_z,
                "raw_error_mm": raw_err,
                "raw_pulses": raw_p,
                "basis": basis,
            })

        hit_count = sum(1 for st in station_rows if st["hit"] is True)
        valid_errs = [st["raw_error_mm"] for st in station_rows if st["raw_error_mm"] is not None]
        mean_raw_error = sum(valid_errs) / len(valid_errs) if valid_errs else None

        pair_exp_z, pair_meas_z = [], []
        for st in station_rows:
            if st["measured_top_z_mm"] is not None and st["expected_xyz_mm"] is not None:
                pair_exp_z.append(st["expected_xyz_mm"][2])
                pair_meas_z.append(st["measured_top_z_mm"])

        matched_contact_count = len(pair_exp_z)
        mean_exp_top_z = sum(pair_exp_z) / matched_contact_count if matched_contact_count > 0 else None
        mean_meas_top_z = sum(pair_meas_z) / matched_contact_count if matched_contact_count > 0 else None

        exp_growth = c_n * step_val if (c_n is not None and step_val is not None and not n_conflicted) else None
        meas_growth = c_n * raw_growth if (c_n is not None and raw_growth is not None and not n_conflicted) else None
        delta_growth = (meas_growth - exp_growth) if (meas_growth is not None and exp_growth is not None) else None

        rows.append({
            "cycle": cyc_num,
            "status": status,
            "job": job_name,
            "layers": [c_first, c_last] if (c_first is not None and c_last is not None) else None,
            "n": c_n if not n_conflicted else None,
            "expected_step_mm": step_val,
            "raw_growth_mm": raw_growth,
            "applied_growth_mm": applied_growth,
            "clamped": clamped,
            "expected_growth_mm": exp_growth,
            "measured_growth_mm": meas_growth,
            "delta_growth_mm": delta_growth,
            "mean_raw_error_mm": mean_raw_error,
            "hit_count": hit_count,
            "planned_count": total_slots,
            "matched_contact_count": matched_contact_count,
            "mean_expected_top_z_mm": mean_exp_top_z,
            "mean_measured_top_z_mm": mean_meas_top_z,
            "stations": station_rows,
            "notes": [],
        })

    rows.sort(key=lambda row: row["cycle"])
    return {"cycles": rows, "final": _final(record, figures, rows), "notes": notes}


def _mean(values):
    return sum(values) / len(values) if values else None


def _final(record, figures, rows):
    if not rows:
        return {}
    number = max(row["cycle"] for row in rows)
    sources = [c for c in record.get("cycles", []) if isinstance(c, dict) and c.get("cycle") == number]
    manual = record.get("measurements") if isinstance(record.get("measurements"), dict) else {}
    measured = [r["cycle"] for r in rows if any(st["measured_top_z_mm"] is not None for st in r["stations"])]
    result = dict(cycle=number, status="", measurement_available=False, height_reference=None,
                  height_mean_mm=None, height_min_mm=None, height_max_mm=None, height_count=0,
                  expected_height_mean_mm=None, delta_height_mm=None, top_reference=None,
                  mean_top_z_mm=None, min_top_z_mm=None, max_top_z_mm=None,
                  latest_measured_cycle=max(measured) if measured else None,
                  manual_height_mm=_to_float(manual.get("height_mm")),
                  manual_width_mm=_to_float(manual.get("width_mm")), nominal_design_height_mm=None,
                  nominal_design_source=None, manual_height_delta_mm=None, notes=[])
    if len(sources) != 1:
        result["notes"].append("Final cycle is ambiguous; automatic final height unavailable.")
        return result
    source = sources[0]
    summary = source.get("summary") if isinstance(source.get("summary"), dict) else {}
    def field(key):
        return summary[key] if key in summary else source.get(key)
    row = next(r for r in rows if r["cycle"] == number)
    result["status"] = row["status"]
    available = row["status"] in ("imported", "applied") and not source.get("voided")
    is_survey = field("measurement_only") is True
    result["measurement_available"] = available and is_survey
    jobs = figures.get("jobs", []) if isinstance(figures, dict) and isinstance(figures.get("jobs"), list) else []
    first_number = min(r["cycle"] for r in rows)
    first = [c for c in record.get("cycles", []) if isinstance(c, dict) and c.get("cycle") == first_number]
    if len(first) == 1:
        c = first[0]
        job = _match_job(first_number, c.get("file"), c.get("job"), jobs)
        sc = job.get("sidecar") if isinstance(job, dict) else {}
        params = sc.get("params") if isinstance(sc, dict) and isinstance(sc.get("params"), dict) else {}
        if params.get("kind") == "wall" or params.get("shape") == "wall":
            try:
                layers = float(params.get("wall_layers"))
                pitch = float(params.get("lh"))
            except (TypeError, ValueError, OverflowError):
                layers, pitch = 0., 0.
            if (not isinstance(params.get("wall_layers"), bool) and not isinstance(params.get("lh"), bool)
                    and math.isfinite(layers) and layers.is_integer() and layers > 0
                    and math.isfinite(pitch) and pitch > 0 and math.isfinite(layers * pitch)):
                result["nominal_design_height_mm"] = layers * pitch
                result["nominal_design_source"] = "Original archived wall layer count x nominal bead height"
    if result["manual_height_mm"] is not None and result["nominal_design_height_mm"] is not None:
        result["manual_height_delta_mm"] = result["manual_height_mm"] - result["nominal_design_height_mm"]
    if not result["measurement_available"]:
        result["notes"].append(f"Final cycle C{number}: no imported final touch survey; automatic final height not recorded.")
        return result
    result["height_reference"] = field("height_reference")
    result["top_reference"] = field("top_reference")
    contacts = [st for st in row["stations"] if st["hit"] is True]
    zs = [st["measured_top_z_mm"] for st in contacts if st["measured_top_z_mm"] is not None]
    if result["top_reference"] == "part_frame" and zs:
        result.update(mean_top_z_mm=_mean(zs), min_top_z_mm=min(zs), max_top_z_mm=max(zs))
    elif result["top_reference"] == "part_frame":
        for k in ("mean_top_z_mm", "min_top_z_mm", "max_top_z_mm"):
            result[k] = _to_float(field(k))
    labels, heights = field("labels"), field("heights_mm")
    if result["height_reference"] == "first_layer_weld_surface" and isinstance(labels, list) and isinstance(heights, list):
        good = {st["label"]: st for st in contacts}
        unique = {str(label) for label in labels if labels.count(label) == 1}
        pairs = [(good[str(label)], _to_float(height)) for label, height in zip(labels, heights)
                 if str(label) in good and str(label) in unique and _is_num(height)]
        values = [value for _, value in pairs]
        if values:
            result.update(height_mean_mm=_mean(values), height_min_mm=min(values), height_max_mm=max(values),
                          height_count=len(values))
        if values and all(st["raw_error_mm"] is not None for st, _ in pairs):
            expected = _mean([value - st["raw_error_mm"] for st, value in pairs])
            result.update(expected_height_mean_mm=expected, delta_height_mm=_mean(values) - expected)
        elif values:
            result["notes"].append("Expected final height unavailable: raw errors missing for matched height stations.")
    elif result["height_reference"] == "first_layer_weld_surface":
        for k in ("height_mean_mm", "height_min_mm", "height_max_mm"):
            result[k] = _to_float(field(k))
        result["height_count"] = _to_int(field("height_count")) or 0
        result["notes"].append("Final height summary recorded without station arrays; expected comparison unavailable.")
    else:
        result["notes"].append("Automatic height datum unavailable; raw part-frame top Z is not height above the plate.")
    return result
