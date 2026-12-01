from __future__ import annotations

import math


COOLING_ALLOWANCE_FRACTION = 0.5


def _number(value, name: str, *, whole: bool = False, low: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < low:
        raise ValueError(f"{name} must be a finite number >= {low:g}")
    if whole and int(value) != value:
        raise ValueError(f"{name} must be a whole number")
    return int(value) if whole else float(value)


def cooling_range(counts: dict, *, interpass_s: float | None, interpass_every: int = 1,
                  bead_dwell_s: float = 0.0, fit_s: float | None = None) -> dict:


    every = _number(interpass_every, "interpass_every", whole=True, low=1)
    bead = _number(bead_dwell_s, "bead_dwell_s")

    if interpass_s is None and not (counts["bead_breaks"] and bead):
        return {"included": False, "low_s": 0.0, "high_s": 0.0, "interpass_count": 0,
                "bead_dwell_count": counts["bead_breaks"]}
    seconds = 0.0 if interpass_s is None else _number(interpass_s, "interpass_s")
    dwells = counts["hovers"] // every if interpass_s is not None else 0
    low = dwells * seconds + counts["bead_breaks"] * bead
    high = low * (1.0 + COOLING_ALLOWANCE_FRACTION)
    if fit_s is not None:
        high = max(low, _number(fit_s, "fit_s"))
    return {"included": True, "low_s": low, "high_s": high, "interpass_count": dwells,
            "bead_dwell_count": counts["bead_breaks"]}


def estimate(toolpath, *, interpass_s: float | None = None, interpass_every: int = 1, bead_dwell_s: float = 0.0,
             temp_check_every: int = 0, clean_first: bool = False, smooth: bool = False,
             air_mm_min: float | None = None, hover_mm: float = 50.0, fit_s: float | None = None) -> dict:

    from . import stage2
    from .backends.jbi import DEFAULT_AIR_MM_MIN
    from .plan import bead_gaps

    t = stage2.plan_times(toolpath, hover_mm=hover_mm, temp_check_every=temp_check_every,
                          clean_first=clean_first, air_mm_min=air_mm_min, smooth=smooth)
    arc = t["weld_s"]
    stops_s = t["stopped_moves"] * stage2.STOPPED_MOVE_S
    overhead = (t["dwell_s"] + t["clean_calls"] * stage2.CLEAN_R1_S + t["joint_moves"] * stage2.MOVJ_S
                + t["arc_events"] * stage2.ARC_EVENT_S + stops_s)
    motion = t["travel_s"] + overhead
    moves = toolpath.moves
    counts = {"hovers": t["hovers"], "bead_breaks": len(bead_gaps(toolpath)[0]),
              "layer_changes": sum(1 for a, b in zip(moves, moves[1:]) if a.layer != b.layer)}
    cooling = cooling_range(counts, interpass_s=interpass_s, interpass_every=interpass_every,
                            bead_dwell_s=bead_dwell_s, fit_s=fit_s)
    air = DEFAULT_AIR_MM_MIN if air_mm_min is None else float(air_mm_min)
    assumptions = [
        "Weld time is weld length over each move's travel speed; travel is distance at the "
        f"{air:g} mm/min air speed. No acceleration is timed.",
        f"Allowances, not measured: {stage2.MOVJ_S:g} s a joint move, {stage2.ARC_EVENT_S:g} s an arc start "
        f"or end, {stage2.STOPPED_MOVE_S:g} s "
        + ("at each stop left after smoothing (smooth motion on)" if smooth
           else "a stop at each point (smooth motion off)")
        + (f", {stage2.CLEAN_R1_S:g} s a wire clean" if t["clean_calls"] else "") + ".",
        "Weave holds, measurement stops, test-job stops and a pendant speed override below 100% are not included.",
    ]
    if cooling["included"]:
        cooling_note = (f"Cooling low end: the programmed dwells. High end: "
                        + ("the thermal fit's total." if fit_s is not None else
                           f"plus {COOLING_ALLOWANCE_FRACTION:.0%} for waits beyond them (a guess)."))
    else:
        cooling_note = "Cooling not included: no interpass dwell entered."
    low = arc + motion + cooling["low_s"]
    high = arc + motion + cooling["high_s"]

    if not all(math.isfinite(v) and v >= 0 for v in (arc, t["travel_s"], overhead, low, high, t["weld_mm"], air)):
        raise ValueError("the toolpath's speeds do not give a finite, non-negative time")
    return {"arc_s": round(arc, 1), "weld_mm": round(t["weld_mm"], 1), "travel_s": round(t["travel_s"], 1),
            "overhead_s": round(overhead, 1), "stops_s": round(stops_s, 1), "motion_s": round(motion, 1),
            "cooling": {k: round(v, 1) if isinstance(v, float) else v for k, v in cooling.items()},
            "pauses": t["pauses"], "counts": counts, "air_mm_min": air,
            "total_low_s": round(low, 1), "total_high_s": round(high, 1),
            "assumptions": assumptions, "cooling_note": cooling_note,
            "allowance_fraction": COOLING_ALLOWANCE_FRACTION}


def slice_estimate(toolpath) -> dict:


    result = safe_estimate(toolpath)
    if "error" not in result:
        result["smooth"] = safe_estimate(toolpath, smooth=True)
    return result


def safe_estimate(toolpath, **kwargs) -> dict:

    try:
        return estimate(toolpath, **kwargs)
    except Exception as exc:
        return {"error": str(exc) or type(exc).__name__}
