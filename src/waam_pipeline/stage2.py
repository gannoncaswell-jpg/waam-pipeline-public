from __future__ import annotations

import hashlib
import math
from itertools import islice
import re

def hold_options(value: dict) -> dict:

    if not isinstance(value, dict) or set(value) != {"threshold_c", "n_frames", "fallback_s"}:
        raise ValueError("hold requires threshold_c, n_frames and fallback_s")
    threshold, count, seconds = (value[key] for key in ("threshold_c", "n_frames", "fallback_s"))
    if type(threshold) not in (int, float) or not math.isfinite(threshold) or not 0 < threshold < 350:
        raise ValueError("hold threshold_c must be above 0 and below 350 C")
    if type(count) is not int or not 3 <= count <= 30:
        raise ValueError("hold n_frames must be 3-30 distinct frames")
    if (type(seconds) not in (int, float) or not math.isfinite(seconds)
            or not 10 <= seconds <= 655.35 or abs(seconds * 100 - round(seconds * 100)) > 1e-7):
        raise ValueError("hold fallback_s must be 10-655.35 seconds in 0.01 s steps")
    minimum = (count + 1) * STAGE2_POLL_S + HOLD_WRITE_MARGIN_S
    if seconds < minimum:
        raise ValueError(f"hold fallback_s must be at least {minimum:g} seconds for {count} frames "
                         f"({STAGE2_POLL_S:g} s polls, one extra poll and {HOLD_WRITE_MARGIN_S:g} s write margin)")
    return dict(threshold_c=float(threshold), n_frames=count, fallback_s=float(seconds))


ENTRY_DWELL_S = 3.0


def entry_lines() -> list[str]:

    return ["SET B060 0", "SET B078 0", f"TIMER T={ENTRY_DWELL_S:.2f}"]


def _check_entry(instructions: list[str]) -> None:

    if instructions[1:3] != ["SET B060 0", "SET B078 0"]:
        raise ValueError("job must clear B060 and B078 immediately after NOP")
    if instructions[1:4] != entry_lines():
        raise ValueError(
            f"This cycle job has no entry dwell (TIMER T={ENTRY_DWELL_S:.2f} right after the two SET lines), "
            "so the camera could miss the job's start and never release the hold.")


def has_entry_dwell(text: str) -> bool:

    from .backends.jbi_read import read_jbi

    try:
        return read_jbi(text).instructions[1:4] == entry_lines()
    except ValueError:
        return False


def stale_cycle_refusal(name: str) -> str:

    return (f"Job {name} was exported before Fred added the {ENTRY_DWELL_S:.0f} s entry dwell "
            f"(TIMER T={ENTRY_DWELL_S:.2f}), so the camera could miss its start and never release its hold. "
            "It cannot be replaced inside this run: finish this Stage 2 run and start a new one.")


def hold_lines(value: dict) -> list[str]:
    options = hold_options(value)
    seconds = options["fallback_s"]
    return ["' INTERPASS CAMERA HOLD", 'MSG "INTERPASS CAMERA HOLD"',
            f"WAIT B060=1 T={seconds:.2f}", 'MSG ""',
            "IFTHENEXP B060=0", "\t SET B078 1", "ENDIF"]


def hold_sidecar(text: str, options: dict, *, script_sha256: str,
                 settings_hash: str, roi_hash: str) -> dict:

    from .backends.jbi_read import read_jbi

    options = hold_options(options)
    for key, digest, length in (("script_sha256", script_sha256, 64),
                                ("settings_hash", settings_hash, 16), ("roi_hash", roi_hash, 64)):
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{%d}" % length, digest):
            raise ValueError(f"invalid {key}")
    job = read_jbi(text)
    wanted = f"WAIT B060=1 T={options['fallback_s']:.2f}"
    waits = [i for i, line in enumerate(job.instructions) if line.startswith("WAIT B060")]
    if len(waits) != 1 or job.instructions[waits[0]] != wanted:
        raise ValueError("job must contain exactly the configured B060 WAIT")


    if job.instructions[1:3] != ["SET B060 0", "SET B078 0"]:
        raise ValueError("job must clear B060 and B078 immediately after NOP")
    return {"schema": "waam-hold/1", "job": job.name,
            "job_sha256": hashlib.sha256(text.encode("ascii")).hexdigest(),
            "wait_line": waits[0], "roi": "interpass", "case": 1,
            "script_sha256": script_sha256, "settings_hash": settings_hash,
            "roi_hash": roi_hash, **options}


CAMERA_PROTECTED_S = 900.0
CAMERA_PREPARE_TIMEOUT_S = 40.0
CAMERA_SETTLE_S = 7.0
STAGE2_POLL_S = 1.0
ADVANCE_PREFLIGHT_S = 1.5
JOB_READ_S = 0.5
HOLD_WRITE_MARGIN_S = 5.0
CAMERA_READY_S = CAMERA_PREPARE_TIMEOUT_S
CAMERA_READY_MIN_S = CAMERA_SETTLE_S + 1.0
ADVANCE_S = STAGE2_POLL_S + ADVANCE_PREFLIGHT_S + 2 * JOB_READ_S


CLEAN_R1_S = 30.0
MOVJ_S = 5.0
ARC_EVENT_S = 1.0


STOPPED_MOVE_S = 0.5


WEAVE_TIME_FACTOR = 2.0
BUDGET_MARGIN_S = 30.0
BUDGET_MARGIN_FRACTION = 0.10


def _round(value: float) -> float:
    return round(float(value), 1)


def _arc_length(a, b, c) -> float | None:


    import numpy as np

    a, b, c = (np.asarray(point, float) for point in (a, b, c))
    ab, ac = b - a, c - a
    normal = np.cross(ab, ac)
    area = float(np.dot(normal, normal))
    if area < 1e-12:
        return None
    center = a + (np.dot(ac, ac) * np.cross(normal, ab) + np.dot(ab, ab) * np.cross(ac, normal)) / (2 * area)
    radius = float(np.linalg.norm(a - center))
    u, v = a - center, b - center
    angle = float(np.arctan2(np.linalg.norm(np.cross(u, v)), np.dot(u, v)))
    return radius * angle


def cycle_estimate(toolpath, first: int, last: int, *, fallback_s: float, n_frames: int = 3,
                   hover_mm: float = 50.0, bead_dwell_s: float = 0.0, temp_check_every: int = 0,
                   measure=None, clean_first: bool = False, air_mm_min: float | None = None,
                   smooth: bool = False, weave=None) -> dict:


    import dataclasses

    options = hold_options({"threshold_c": 100.0, "n_frames": n_frames, "fallback_s": fallback_s})
    part = dataclasses.replace(toolpath, sense_qualified_through=None).layer_range(first, last)
    t = plan_times(part, hover_mm=hover_mm, bead_dwell_s=bead_dwell_s, temp_check_every=temp_check_every,
                   measure=measure, clean_first=clean_first, air_mm_min=air_mm_min, smooth=smooth, weave=weave)
    weld, travel, dwell, woven_s = t["weld_s"], t["travel_s"], t["dwell_s"], t["weave_hold_s"]
    calls, joints, arcs, pauses, stops = (t[key] for key in (
        "clean_calls", "joint_moves", "arc_events", "pauses", "stopped_moves"))
    to_hold = (ENTRY_DWELL_S + weld + travel + dwell + calls * CLEAN_R1_S + joints * MOVJ_S
               + arcs * ARC_EVENT_S + stops * STOPPED_MOVE_S + woven_s)
    margin = BUDGET_MARGIN_S + BUDGET_MARGIN_FRACTION * to_hold
    before = CAMERA_READY_S + ADVANCE_S + to_hold + margin
    left = CAMERA_PROTECTED_S - before
    release = options["n_frames"] * STAGE2_POLL_S + STAGE2_POLL_S + HOLD_WRITE_MARGIN_S
    fits = pauses == 0 and left >= release

    certain = CAMERA_READY_MIN_S + ADVANCE_S + to_hold + release > CAMERA_PROTECTED_S
    return {"layers": [first, last], "to_hold_s": _round(to_hold), "weld_s": _round(weld),
            "weld_mm": _round(t["weld_mm"]), "travel_s": _round(travel), "travel_mm": _round(t["travel_mm"]),
            "dwell_s": _round(dwell), "entry_dwell_s": ENTRY_DWELL_S, "clean_calls": calls,
            "clean_s": _round(calls * CLEAN_R1_S), "joint_moves": joints, "arc_events": arcs,
            "stopped_moves": stops, "stop_s": _round(stops * STOPPED_MOVE_S), "weave_hold_s": _round(woven_s),
            "pauses": pauses, "ready_s": CAMERA_READY_S, "advance_s": ADVANCE_S, "margin_s": _round(margin),
            "n_frames": options["n_frames"], "release_min_s": release, "needed_s": _round(before + release),
            "protection_left_s": _round(left), "fallback_s": options["fallback_s"],
            "limit_s": CAMERA_PROTECTED_S, "fits": fits, "certain": not fits and certain,
            "warns": fits and options["fallback_s"] - HOLD_WRITE_MARGIN_S > left}


def plan_times(toolpath, *, hover_mm: float = 50.0, interpass_timer_s: float = 0.0, bead_dwell_s: float = 0.0,
               temp_check_every: int = 0, measure=None, clean_first: bool = False,
               air_mm_min: float | None = None, smooth: bool = False, weave=None) -> dict:


    import math as _math

    from .backends.jbi import DEFAULT_AIR_MM_MIN, DEFAULT_WELD_MM_MIN
    from .plan import build_plan

    steps = build_plan(toolpath, lambda xyz: (0.0,) * 6, hover_mm=hover_mm, interpass_timer_s=interpass_timer_s,
                       temp_check_every=temp_check_every, bead_dwell_s=bead_dwell_s, measure=measure,
                       clean_first=clean_first, smooth=smooth)
    air = (DEFAULT_AIR_MM_MIN if air_mm_min is None else float(air_mm_min)) / 60.0
    weld = travel = dwell = woven_s = 0.0
    weld_mm = travel_mm = 0.0
    calls = joints = arcs = pauses = stops = hovers = 0
    where, lit, previous_point = None, False, None

    def wev(layer):
        return weave.get(layer) if isinstance(weave, dict) else weave

    for index, st in enumerate(steps):
        if st.kind == "linear" and st.interp == "drop":
            continue
        if st.kind == "arc_on":
            lit = wev(st.layer) is not None
        elif st.kind == "arc_off":
            lit = False
        if st.kind == "dwell":
            dwell += float(st.seconds or 0.0)
        elif st.kind == "pause":
            pauses += 1
        elif st.kind == "call":
            calls += 1
        elif st.kind in ("arc_on", "arc_off"):
            arcs += 1
        elif st.kind == "joint":
            joints += 1
        elif st.kind == "linear" and where is not None and st.xyz is not None:
            distance = _math.dist(where, st.xyz)
            if st.interp == "circular":

                following = next((item for item in islice(steps, index + 1, None)
                                  if not (item.kind == "linear" and item.interp == "drop")), None)
                after = (following.xyz if following is not None and following.kind == "linear"
                         and following.interp == "circular" else None)
                arc = _arc_length(where, st.xyz, after) if after is not None else None
                if arc is None and previous_point is not None:

                    arc = _arc_length(where, st.xyz, previous_point)
                distance = max(distance, arc or distance)
            if lit or st.pl == 0:
                stops += 1
            if st.role == "hover":
                hovers += 1
            if st.role == "weld":
                weld_mm += distance
                seconds = distance / ((st.feed_mm_min or DEFAULT_WELD_MM_MIN) / 60.0)
                weld += seconds
                if lit:
                    woven_s += seconds * (WEAVE_TIME_FACTOR - 1.0)
            else:
                travel_mm += distance
                travel += distance / air
        if st.xyz is not None:
            previous_point, where = where, st.xyz
    return {"weld_s": weld, "weld_mm": weld_mm, "travel_s": travel, "travel_mm": travel_mm, "dwell_s": dwell,
            "weave_hold_s": woven_s, "clean_calls": calls, "joint_moves": joints, "arc_events": arcs,
            "stopped_moves": stops, "pauses": pauses, "hovers": hovers}


def budget_lines(estimate: dict) -> list[str]:

    return [f"camera readiness, from the gate's request (its limit): {estimate['ready_s']:g} s",
            f"the advance to the cycle's start: {estimate['advance_s']:g} s",
            f"the cycle from its start to its interpass hold ({estimate['entry_dwell_s']:g} s entry dwell "
            f"included): {estimate['to_hold_s']:g} s",
            f"margin: {estimate['margin_s']:g} s",
            f"the shortest release: {estimate['n_frames']} frames at the {STAGE2_POLL_S:g} s poll, one more poll "
            f"and the {HOLD_WRITE_MARGIN_S:g} s write margin: {estimate['release_min_s']:g} s"]


def protection_left(estimate: dict) -> int:

    return max(0, math.floor(estimate["protection_left_s"]))


def _late_words(estimate: dict) -> str | None:

    if not estimate["warns"]:
        return None
    return (f"A part still above the threshold after about {protection_left(estimate)} s may not be released "
            "(worst case: full camera readiness and the whole margin); the hold would then time out at the "
            f"{estimate['fallback_s']:g} s fallback and stop the chain.")


def budget_refusal(estimate: dict, *, cycle: int, run_start: bool, n: int) -> str | None:

    if estimate["pauses"]:
        count = estimate["pauses"]
        return (f"Cycle {cycle} stops {count} time{'s' if count != 1 else ''} for the operator before its "
                "interpass hold (temperature checks or measure-stop pauses). The camera's protected interval "
                "cannot be budgeted across a pause, so the hold could not be released. For Stage 2 turn off "
                "Temperature check, and at measurement stops turn off Pause to measure the bead and Pause for "
                "pre-weld temperature.")
    if estimate["fits"]:
        return None
    head = (f"This run could not finish: cycle {cycle}" if run_start else f"Cycle {cycle}") + (
        f" needs up to {estimate['needed_s']:g} s from its camera preparation to its first possible release, and "
        f"the camera stays protected for {estimate['limit_s']:g} s:")
    if estimate["certain"]:
        why = (f"The box releases a hold only while the camera is protected. Even with the shortest camera "
               f"readiness ({CAMERA_READY_MIN_S:g} s) and no margin there is no room for the shortest release, so "
               "by Fred's estimate this hold could never be released: it would time out at its fallback and stop "
               "the chain.")
    else:
        why = ("The box releases a hold only while the camera is protected. It is refused because the worst case "
               "(full camera readiness and the whole margin) leaves no room for the shortest release: the hold "
               "would likely time out at its fallback and stop the chain.")
    change = (f"fewer layers per cycle (now {n}) or a shorter weld (a shorter path or a higher travel speed). "
              "A shorter hold fallback does not help: it only ends the hold sooner.")
    lever = ("Use " + change if run_start else
             "The chain stops before sending it. Finish this run, then start a new one with " + change)
    return "\n".join([head, *budget_lines(estimate), why, lever])


def run_budget(estimates: list[dict], *, n: int) -> tuple[str | None, int | None]:


    for number, item in enumerate(estimates, start=1):
        if item["pauses"]:
            return budget_refusal(item, cycle=number, run_start=True, n=n), number - 1
    if not estimates:
        return None, None
    worst = min(range(len(estimates)), key=lambda i: estimates[i]["protection_left_s"])
    return budget_refusal(estimates[worst], cycle=worst + 1, run_start=True, n=n), worst


def budget_record(estimate: dict, *, cycle: int, shortest: dict | None = None,
                  shortest_cycle: int | None = None) -> dict:


    worst, number = (estimate, cycle) if shortest is None else (shortest, shortest_cycle)
    return {"protection_left_s": protection_left(estimate), "fallback_s": estimate["fallback_s"],
            "shortest_s": protection_left(worst), "shortest_cycle": number, "warning": _late_words(worst)}


def budget_note(record: dict | None) -> str | None:

    if not record or not record.get("warning"):
        return None
    return (f"Cycle {record['shortest_cycle']}: protection left at the hold: {record['shortest_s']} s. "
            + record["warning"])


def start_budget(estimates: list[dict], *, n: int) -> tuple[str | None, dict | None]:

    words, worst = run_budget(estimates, n=n)
    if words or worst is None:
        return words, None
    return None, budget_record(estimates[0], cycle=1, shortest=estimates[worst], shortest_cycle=worst + 1)


def cycle_budget(estimate: dict, *, cycle: int, n: int) -> tuple[str | None, dict | None]:

    words = budget_refusal(estimate, cycle=cycle, run_start=False, n=n)
    return words, None if words else budget_record(estimate, cycle=cycle)


CYCLE_FIRST_NUMBER, CYCLE_LAST_NUMBER = 1000, 9999
MASTER_WAIT_S = 600.0
MASTER_WAIT_LIMIT = 6
MASTER_ALARM = 8816
MASTER_ALARM_TEXT = "FRED SENT NO NEXT CYCLE"
MASTER_TEMPLATE = "docs/cell-data/jobs/MASTERTEST.JBI"
ADVANCE_SCHEMA = "waam-advance/1"
HOLD_SCHEMA = "waam-hold/2"
_NUMBER_NAME = re.compile(r"[1-9][0-9]{3}")


def _vars() -> tuple[int, int, int]:
    from . import pvar_map

    return (pvar_map.base("cycle_counter"), pvar_map.base("master_waits"),
            pvar_map.base("cycle_advance"))


def cycle_job_name(first: int, cycle: int) -> str:

    if type(first) is not int or type(cycle) is not int or cycle < 1:
        raise ValueError("a Stage 2 cycle needs a whole first number and cycle >= 1")
    number = first + cycle - 1
    if not CYCLE_FIRST_NUMBER <= first <= number <= CYCLE_LAST_NUMBER:
        raise ValueError(f"Stage 2 cycle jobs are numbered {CYCLE_FIRST_NUMBER}-{CYCLE_LAST_NUMBER}")
    return str(number)


def is_cycle_number(name) -> bool:
    return isinstance(name, str) and _NUMBER_NAME.fullmatch(name) is not None


def allocate_block(count: int, taken) -> int:

    if type(count) is not int or not 1 <= count <= CYCLE_LAST_NUMBER - CYCLE_FIRST_NUMBER + 1:
        raise ValueError("a Stage 2 run needs 1 or more cycles")
    held = {str(name).upper() for name in taken}
    first = CYCLE_FIRST_NUMBER
    while first + count - 1 <= CYCLE_LAST_NUMBER:
        clash = next((n for n in range(first, first + count) if str(n) in held), None)
        if clash is None:
            return first
        first = clash + 1
    raise ValueError(f"no {count} consecutive free job numbers between "
                     f"{CYCLE_FIRST_NUMBER} and {CYCLE_LAST_NUMBER}")


def master_name(base: str) -> str:
    from .backends.jbi import _check_job_name

    _check_job_name(base, what="Stage 2 base name")
    if len(base) > 30:
        raise ValueError("Stage 2 base name: use 1-30 characters so the _M suffix fits")
    return base + "_M"


def master_lines(*, base: str, first: int, last: int) -> list[str]:

    from .backends.jbi import _comment, _message

    if type(first) is not int or type(last) is not int or not (
            CYCLE_FIRST_NUMBER <= first <= last <= CYCLE_LAST_NUMBER):
        raise ValueError(f"Stage 2 cycle numbers must run {CYCLE_FIRST_NUMBER}-{CYCLE_LAST_NUMBER}, "
                         "first <= last")
    counter, waits, flag = _vars()


    return [
        "NOP",
        _comment("FRED STAGE 2 MASTER"),
        _comment(f"{base} JOBS {first}-{last}"),
        f"SET B{flag:03d} 0",
        f"SET I{counter:03d} {first}",
        "*CYCLE",
        f"SET I{waits:03d} 0",
        _message("WAITING FOR NEXT CYCLE"),
        f"WHILEEXP B{flag:03d}=0",
        f"\t WAIT B{flag:03d}=1 T={MASTER_WAIT_S:.2f}",
        f"\t INC I{waits:03d}",
        f"\t IFTHENEXP I{waits:03d}>={MASTER_WAIT_LIMIT}",
        f'\t\t SETUALM {MASTER_ALARM} "{MASTER_ALARM_TEXT}" 1 SMODE=0',
        "\t ENDIF",
        "ENDWHILE",
        _message(""),
        f"SET B{flag:03d} 0",
        f"CALL I{counter:03d}",
        f"INC I{counter:03d}",
        f"JUMP *DONE IFEXPRESS I{counter:03d}>{last}",
        "JUMP *CYCLE",
        "*DONE",
        _comment("ALL CYCLES DONE"),
        "END",
    ]


def master_wait_line(lines: list[str]) -> int:

    _counter, _waits, flag = _vars()
    hits = [i for i, line in enumerate(lines) if line.strip().startswith(f"WAIT B{flag:03d}=1 ")]
    if len(hits) != 1 or lines[0] != "NOP":
        raise ValueError("a master job has exactly one advance WAIT after NOP")
    return hits[0]


_SHAPE_STRING = re.compile(r'"[^"\r\n]*"')
_SHAPE_LABEL = re.compile(r"\*[A-Za-z0-9_-]+")
_SHAPE_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def line_shape(line: str) -> str:


    stripped = line.rstrip("\r\n")
    indent = stripped[:len(stripped) - len(stripped.lstrip("\t "))]
    body = stripped[len(indent):]
    if body.startswith("'"):
        return indent + "'"
    body = _SHAPE_STRING.sub('"S"', body)
    body = _SHAPE_LABEL.sub("*L", body)
    return indent + _SHAPE_NUMBER.sub("#", body)


def taught_shapes(text: str) -> set[str]:

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    try:
        begin = next(i for i, line in enumerate(lines) if line.strip() == "NOP")
        end = max(i for i, line in enumerate(lines) if line.strip() == "END")
    except (StopIteration, ValueError):
        raise ValueError("the taught capture has no NOP..END block") from None
    if end <= begin:
        raise ValueError("the taught capture has no NOP..END block")
    return {line_shape(line) for line in lines[begin:end + 1]}


def _repo_root():
    from pathlib import Path

    return Path(__file__).resolve().parents[2]


def master_template_text(path=None) -> str:

    target = _repo_root() / MASTER_TEMPLATE if path is None else path
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        raise ValueError(
            "Restore the controller-verified MASTERTEST capture at "
            "docs/cell-data/jobs/MASTERTEST.JBI (deployment documentation). "
            "The approved syntax-check upload and identical readback establish its forms; "
            "Fred will not emit a master without that evidence.") from None
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("the MASTERTEST capture is not ASCII") from None


def check_master_forms(lines: list[str], template: str) -> None:

    taught = taught_shapes(template)

    missing = [line for line in lines if not line.lstrip().startswith("'") and line_shape(line) not in taught]
    if missing:
        listed = "; ".join(repr(line.strip()) for line in missing[:4])
        raise ValueError(f"the controller-verified MASTERTEST capture lacks the form of {len(missing)} "
                         f"master line(s): {listed}. Obtain owner review and controller verification "
                         "before extending the capture.")


def master_job(*, base: str, first: int, last: int, date: str, folder: str | None = None,
               template: str | None = None) -> dict:


    from .backends.jbi import _folder_lines, _inform_date

    name = master_name(base)
    lines = master_lines(base=base, first=first, last=last)
    check_master_forms(lines, master_template_text() if template is None else template)
    from . import pvar_map

    owned = {f"{kind}{pvar_map.base(range_name):03d}"
             for kind, range_name in (("I", "cycle_counter"), ("I", "master_waits"), ("B", "cycle_advance"))}
    used = set(re.findall(r"(?<![A-Z$#(])((?:I|B|P|D|R|S)[0-9]{3})\b", "\n".join(
        line for line in lines if not line.lstrip().startswith("'"))))
    if used - owned:
        raise ValueError(f"master job references variables it does not own: {sorted(used - owned)}")
    header = ["/JOB", f"//NAME {name}", *_folder_lines(folder), "//POS",
              "///NPOS 0,0,0,0,0,0", "//INST", f"///DATE {_inform_date(date)}", "///ATTR SC,RW"]
    text = "\r\n".join(header + lines) + "\r\n"
    return {"name": name, "text": text, "wait_line": master_wait_line(lines),
            "sha256": hashlib.sha256(text.encode("ascii")).hexdigest(),
            "first": first, "last": last}


_SHA = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")


def _iso_tz(value, label: str) -> str:
    import datetime as dt

    try:
        moment = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{label} must be an ISO time") from None
    if moment.tzinfo is None:
        raise ValueError(f"{label} needs a timezone")
    return moment.isoformat()


def _attestation_fields(attested_by, attested_at, expires_at, token) -> dict:
    if not isinstance(attested_by, str) or not attested_by.strip() or len(attested_by) > 128:
        raise ValueError("a Stage 2 manifest needs the name of who attested the platter")
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ValueError("invalid manifest token")
    return {"token": token, "attested_by": attested_by.strip(),
            "attested_at": _iso_tz(attested_at, "attested_at"),
            "expires_at": _iso_tz(expires_at, "expires_at")}


def advance_manifest(*, master: dict, job_name: str, job_text: str, attested_by: str,
                     attested_at: str, expires_at: str, token: str) -> dict:

    if not is_cycle_number(job_name):
        raise ValueError("a Stage 2 cycle job is named by a number 1000-9999")
    number = int(job_name)
    if not master["first"] <= number <= master["last"]:
        raise ValueError("that job is not in this master's block")
    if not isinstance(master.get("sha256"), str) or not _SHA.fullmatch(master["sha256"]):
        raise ValueError("the master job's uploaded sha256 is required")
    counter, _waits, _flag = _vars()
    return {"schema": ADVANCE_SCHEMA, "master": master["name"], "master_sha256": master["sha256"],
            "wait_line": master["wait_line"], "counter": counter, "next": number,
            "job": job_name, "job_sha256": hashlib.sha256(job_text.encode("ascii")).hexdigest(),
            **_attestation_fields(attested_by, attested_at, expires_at, token)}


def hold_manifest(text: str, options: dict, *, script_sha256: str, attested_by: str,
                  attested_at: str, expires_at: str, token: str) -> dict:

    from .backends.jbi_read import read_jbi

    options = hold_options(options)
    if not isinstance(script_sha256, str) or not _SHA.fullmatch(script_sha256):
        raise ValueError("invalid script_sha256")
    job = read_jbi(text)
    wanted = f"WAIT B060=1 T={options['fallback_s']:.2f}"
    waits = [i for i, line in enumerate(job.instructions) if line.strip().startswith("WAIT B060")]
    if len(waits) != 1 or job.instructions[waits[0]].strip() != wanted:
        raise ValueError("job must contain exactly the configured B060 WAIT")
    _check_entry(job.instructions)
    return {"schema": HOLD_SCHEMA, "job": job.name,
            "job_sha256": hashlib.sha256(text.encode("ascii")).hexdigest(),
            "wait_line": waits[0], "roi": "interpass", "case": 1, **options,
            "script_sha256": script_sha256,
            **_attestation_fields(attested_by, attested_at, expires_at, token)}
