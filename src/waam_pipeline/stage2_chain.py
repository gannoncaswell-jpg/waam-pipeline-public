from __future__ import annotations

import datetime as dt
import hashlib
import math
import re
import secrets
from pathlib import Path

from . import cell_link, runs, stage2
from .job_archive import safe_read
from .layer_history import MAX_SETS

AGENT_MIN = (2, 1, 1)
MASTER_KIND = "STAGE2-MASTER"
ARM_TTL_S = 600
CLAIM_TTL_S = 120


MAX_CYCLES = MAX_SETS + 1
MANIFEST_HOURS = 12
ARM_STATES = ("pending", "claimed", "written", "refused", "failed", "expired")


GATE_CAMERA_FAULT = "camera preparation fault; operator recovery required"
GATE_CAMERA_REFUSALS = (
    GATE_CAMERA_FAULT,
    "camera preparation timed out; no new NUC will be requested",
    "another camera preparation replaced this cycle's request",
    "camera did not accept the cycle preparation request",
)
GATE_EXPIRED = "manifest expired"
GATE_LAPSED = "attestation lapsed: the box saw an interruption at "
GATE_AMBIGUOUS = "ambiguous: more than one live manifest advances "
GATE_JOB_RELEASED = re.compile(r"job [0-9]+ already released by this master")

ADVANCE_KINDS = ("preparing", "refused", "camera", "ambiguous", "lapsed", "expired", "job_released", "released",
                 "failed")


def advance_kind(state, reason) -> str | None:


    if state in ("preparing", "released", "failed"):
        return state
    if state != "refused" or not isinstance(reason, str):
        return None
    if reason in GATE_CAMERA_REFUSALS:
        return "camera"
    if reason == GATE_EXPIRED:
        return "expired"
    if reason.startswith(GATE_LAPSED):
        return "lapsed"
    if reason.startswith(GATE_AMBIGUOUS):
        return "ambiguous"
    if GATE_JOB_RELEASED.fullmatch(reason):
        return "job_released"
    return "refused"


HEARTBEAT_S = 10.0

REFUSED_STOP_S = 30.0


MAX_CLOCK_OFFSET_S = 30.0


ADVANCE_EXPIRY_S = (ARM_TTL_S + CLAIM_TTL_S + REFUSED_STOP_S + stage2.CAMERA_PREPARE_TIMEOUT_S + stage2.ADVANCE_S
                    + MAX_CLOCK_OFFSET_S)


RETIRE_SEEN_S = stage2.STAGE2_POLL_S + 3 * HEARTBEAT_S
_PLAN_KEYS = {"base", "first", "count", "n", "hold", "fields", "attestation"}
_ATTEST_KEYS = {"clear", "block", "fixture", "by", "at", "box_seen"}


PINNED = ("arc", "arc_schedule", "asf_attest", "weave", "weave_schedule", "interpass", "interpass_every",
          "folder", "smooth", "spacing", "ctwd", "temp_check_every", "bead_dwell", "clean_first",
          "measure_every", "measure_times", "measure_pause", "measure_clean", "measure_pre_weld",
          "max_interpass", "max_unit")


class Refused(ValueError):
    pass


def hold_result(variables, source: str, body: bytes) -> dict:


    from .var_dat import HsesVariables

    flags = [item.value for item in variables.b if item.index == 78] \
        if source == "hses" and isinstance(variables, HsesVariables) else []
    flag = flags[0] if len(flags) == 1 else None
    state = "no_timeout" if flag == 0 else "timed_out" if flag == 1 else "unverified"
    return {"schema": "stage2-hold-result/1", "state": state, "timeout_flag": flag,
            "source": source, "snapshot_sha256": hashlib.sha256(body).hexdigest()}


def hold_refusal(cycle: dict) -> str | None:

    if "stage2" not in cycle or cycle.get("status") not in ("imported", "applied"):
        return None
    result = cycle.get("stage2_hold")
    valid = (isinstance(result, dict) and result.get("schema") == "stage2-hold-result/1"
             and result.get("source") == "hses" and type(result.get("timeout_flag")) is int
             and isinstance(result.get("snapshot_sha256"), str)
             and re.fullmatch(r"[0-9a-f]{64}", result["snapshot_sha256"]) is not None)
    if valid and result.get("state") == "no_timeout" and result["timeout_flag"] == 0:
        return None
    prefix = f"Cycle {cycle.get('cycle')}: "
    if valid and result.get("state") == "timed_out" and result["timeout_flag"] == 1:
        reason = "the camera hold timed out (B078=1)"
    else:
        reason = "the saved import does not confirm the camera hold timeout flag (B078)"
    return (prefix + reason + ". Touch results were preserved. Automatic continuation is blocked; "
            "Resume or another platter check cannot clear this recorded outcome. Review the run before recovery.")


def run_hold_refusal(record: dict) -> str | None:
    return next((why for item in record.get("cycles", []) if (why := hold_refusal(item))), None)


def attestation(platter, *, at: str, box_seen: str) -> dict:


    return {"clear": True, "block": bool(platter.training_block_on), "fixture": platter.fixture,
            "by": platter.attested_by, "at": at, "box_seen": box_seen}


def same_platter(answer: dict, platter) -> bool:
    return (answer["block"] == bool(platter.training_block_on) and answer["fixture"] == platter.fixture
            and answer["by"] == platter.attested_by)


def _valid_plan(value) -> bool:
    if not isinstance(value, dict) or set(value) != _PLAN_KEYS:
        return False
    try:
        stage2.hold_options(value["hold"])
        stage2.cycle_job_name(value["first"], value["count"])
    except (TypeError, ValueError):
        return False
    answer = value["attestation"]
    fields = value["fields"]
    return (isinstance(value["base"], str) and type(value["n"]) is int and value["n"] >= 1
            and isinstance(fields, dict) and set(fields) <= set(PINNED)
            and all(isinstance(item, str) for item in fields.values())
            and isinstance(answer, dict) and set(answer) == _ATTEST_KEYS
            and answer["clear"] is True and isinstance(answer["block"], bool)
            and isinstance(answer["by"], str) and isinstance(answer["at"], str)
            and isinstance(answer["box_seen"], str))


def plan(record: dict | None, *, cycle: int | None = None) -> dict | None:

    cycles = sorted((item for item in (record or {}).get("cycles", []) if isinstance(item, dict)
                     and type(item.get("cycle")) is int), key=lambda item: item["cycle"])
    first = next((item for item in cycles if item["cycle"] == 1), None)
    if first is None or "stage2" not in first:
        return None
    if not _valid_plan(first["stage2"]):
        raise Refused("This run's Stage 2 record is unreadable. Finish the run and start a new one.")
    result = {**first["stage2"]}
    for item in cycles:
        if "stage2" in item and _valid_plan(item["stage2"]):
            result["attestation"] = item["stage2"]["attestation"]
    selected = max((item["cycle"] for item in cycles), default=0) + 1 if cycle is None else cycle
    result["hold"] = dict(result["hold"])
    for change in temperature_changes(record, first["stage2"]):
        if change["effective_cycle"] <= selected:
            result["hold"]["threshold_c"] = change["threshold_c"]
    result["last"] = result["first"] + result["count"] - 1
    return result


TEMPERATURE_CHANGE_MAX_C = 300.0


def temperature_changes(record: dict, first: dict) -> list[dict]:

    changes = record.get("stage2_temperature_changes", [])
    if not isinstance(changes, list) or len(changes) > 10000:
        raise Refused("This run's temperature-change history is unreadable.")
    previous, effective = first["hold"]["threshold_c"], 2
    keys = {"revision", "effective_cycle", "previous_c", "threshold_c", "value", "unit", "by", "at"}
    for revision, item in enumerate(changes, 1):
        if (not isinstance(item, dict) or set(item) != keys or type(item["revision"]) is not int
                or item["revision"] != revision or type(item["effective_cycle"]) is not int
                or not effective <= item["effective_cycle"] <= first["count"]
                or type(item["previous_c"]) not in (int, float) or item["previous_c"] != previous
                or type(item["threshold_c"]) not in (int, float)
                or type(item["value"]) not in (int, float) or not math.isfinite(item["value"])
                or item["unit"] not in ("C", "F") or not isinstance(item["by"], str) or not item["by"].strip()
                or not isinstance(item["at"], str) or _timestamp(item["at"]) is None):
            raise Refused("This run's temperature-change history is unreadable.")
        value = item["value"] if item["unit"] == "C" else (item["value"] - 32) * 5 / 9
        if (not 0 < value <= TEMPERATURE_CHANGE_MAX_C
                or not math.isclose(value, item["threshold_c"], rel_tol=0, abs_tol=1e-9)):
            raise Refused("This run's temperature-change history has an invalid temperature.")
        previous, effective = item["threshold_c"], item["effective_cycle"]
    return changes


def temperature_view(record: dict) -> dict | None:
    current = plan(record)
    if current is None:
        return None
    next_cycle = max((item["cycle"] for item in record.get("cycles", [])), default=0) + 1
    changes = record.get("stage2_temperature_changes", [])
    return {"revision": len(changes), "effective_cycle": next_cycle,
            "threshold_c": current["hold"]["threshold_c"], "changes": changes,
            "editable": record.get("status") == "open" and next_cycle <= current["count"]}


def change_temperature(saves, *, workspace: str, run: str, value, unit, expected_revision, effective_cycle,
                       by: str, now=None) -> dict:

    if (type(value) not in (int, float) or not math.isfinite(value) or unit not in ("C", "F")
            or type(expected_revision) is not int or type(effective_cycle) is not int):
        raise ValueError("Enter a finite temperature, C or F, and the displayed revision and effective cycle.")
    threshold = float(value) if unit == "C" else (value - 32) * 5 / 9
    if not 0 < threshold <= TEMPERATURE_CHANGE_MAX_C:
        raise ValueError(f"A changed release limit must be above 0 and at most {TEMPERATURE_CHANGE_MAX_C:g} C "
                         f"({TEMPERATURE_CHANGE_MAX_C * 9 / 5 + 32:g} F).")
    if not isinstance(by, str) or not by.strip():
        raise ValueError("A temperature change needs a named operator.")
    with runs._lock(workspace, saves):
        record, folder = runs._open(saves, workspace, run)
        view = temperature_view(record)
        if view is None:
            raise Refused("This run is not a Stage 2 run.")
        if view["revision"] != expected_revision or view["effective_cycle"] != effective_cycle:
            raise Refused("The run's temperature setting or next cycle changed. Refresh and review the effective cycle.")
        if not view["editable"]:
            raise Refused("Every cycle has already been exported. Its temperature limits are fixed.")
        if len(view["changes"]) >= 10000:
            raise Refused("This run has reached its temperature-change history limit.")
        if any(item["cycle"] >= effective_cycle for item in arms(saves, workspace, run, now=now)):
            raise Refused("That cycle already has an approval record; its temperature cannot change.")
        if math.isclose(view["threshold_c"], threshold, rel_tol=0, abs_tol=1e-9):
            return view
        entry = {"revision": expected_revision + 1, "effective_cycle": effective_cycle,
                 "previous_c": view["threshold_c"], "threshold_c": threshold, "value": value, "unit": unit,
                 "by": by, "at": cell_link._iso(cell_link._moment(now))}
        record["stage2_temperature_changes"] = [*view["changes"], entry]
        runs._audit(record, by, "stage2-temperature", now=now, detail=entry)
        runs._save(saves, workspace, record, folder)
        return temperature_view(record)


def master_job_name(record: dict) -> str | None:

    current = plan(record)
    if current is None or not any(isinstance(item, dict) and item.get("kind") == MASTER_KIND
                                   for item in record.get("files", [])):
        return None
    return stage2.master_name(current["base"])


def _version(text) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in str(text).split(".")[:3])
    except ValueError:
        return (0,)


def box_ready(saves, *, now=None) -> dict:

    box = cell_link.box(saves, now=now)
    if not box["online"]:
        raise Refused("The cell box is offline, so Stage 2 cannot start or continue.")
    if _version(box["agent_version"]) < AGENT_MIN:
        raise Refused("Stage 2 needs cell agent 2.1.1 or later for verified controller formatting, camera preparation and completed-job cleanup.")
    status = (box["controller"] or {}).get("stage2")
    if not isinstance(status, dict) or status.get("enabled") is not True:
        raise Refused("The box's Stage 2 gates are off. They are enabled by a reviewed, "
                      "root-owned approval on the box (deployment documentation §5).")
    if not isinstance(status.get("hold_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", status["hold_sha256"]):
        raise Refused("The box does not report its reviewed hold-release hash.")
    if status.get("camera_preparation") is not True:
        raise Refused("The box's reviewed advance gate must prepare the camera before every cycle.")
    if status.get("job_retirement") is not True:
        why = status.get("job_retirement_error")
        raise Refused("The cell's reviewed completed-job cleanup must be enabled before starting Stage 2."
                      + (f" The box says: {why}." if isinstance(why, str) and why else ""))
    return status


def box_seen(status: dict) -> str:

    stamp = status.get("interrupted_at")
    if not isinstance(stamp, str) or not stamp:
        raise Refused("The box does not report when the cell was last interrupted, so a platter "
                      "check cannot be bound to it.")
    return stamp


def lapsed(status: dict, answer: dict) -> str | None:


    stamp = status.get("interrupted_at")
    if stamp == answer.get("box_seen"):
        return None
    try:
        local = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone().strftime("%H:%M")
    except ValueError:
        local = "an unknown time"
    return (f"The cell was held, stopped, alarmed or restarted at {local}, after the platter check. "
            "Check the platter again before the next cycle.")


def upload(saves, workspace: str, run: str, name: str, kind: str) -> dict | None:

    for record in reversed(cell_link.jobs(saves, workspace)):
        if record["run"] != run or record["name"] != name:
            continue
        result = record.get("result") or {}
        details = result.get("stage2")
        if details is not None and (not isinstance(details, dict) or details.get("error") is not None):
            return None
        details = details or {}
        identical = (result.get("readback_identical") is True and result.get("readback_sha256") == record["sha256"]
                     and "qualification" not in details)
        if (record.get("stage2") == {"kind": kind} and record["state"] == "uploaded"
                and result.get("listed_after") is True
                and (identical or kind == "cycle" and cell_link.qualified_readback(record))):
            return record
        return None
    return None


def _run_bytes(saves, workspace: str, run: str, name: str) -> bytes:
    body, _info = cell_link.run_job(saves, workspace, run, name)
    return body


def wait_line(text: str) -> int:
    lines = text.replace("\r\n", "\n").split("\n")
    begin = lines.index("NOP")
    return stage2.master_wait_line(lines[begin:])


def _arm_path(root: Path, arm_id: str) -> Path:
    if not isinstance(arm_id, str) or not cell_link.ID_RE.fullmatch(arm_id):
        raise ValueError("invalid arm id")
    return root / "stage2" / f"{arm_id}.json"


def _valid_arm(record, expected=None) -> bool:
    if not isinstance(record, dict) or record.get("v") != 1:
        return False
    if not isinstance(record.get("id"), str) or not cell_link.ID_RE.fullmatch(record["id"]) \
            or (expected and record["id"] != expected):
        return False
    if record.get("state") not in ARM_STATES or type(record.get("seq")) is not int:
        return False
    try:
        runs._workspace(record.get("workspace"))
        runs._run_id(record.get("run"))
    except ValueError:
        return False
    if not isinstance(record.get("hold"), (dict, type(None))) or not isinstance(record.get("advance"), (dict, type(None))):
        return False
    if "retire" in record and (not isinstance(record["retire"], dict) or record.get("hold") is not None
                               or record.get("advance") is not None):
        return False
    if record.get("box_seen") is not None and not isinstance(record["box_seen"], str):
        return False
    if not isinstance(record.get("rearm"), (dict, type(None))) or (record.get("rearm") and record.get("retire")):
        return False
    created = record.get("created_s")
    return not isinstance(created, bool) and isinstance(created, (int, float)) and math.isfinite(created)


def _arms_unlocked(root: Path) -> list[dict]:
    directory = root / "stage2"
    runs._no_links(directory)
    if not directory.exists():
        return []
    records = []
    for path in directory.iterdir():
        if path.suffix != ".json" or not cell_link.ID_RE.fullmatch(path.stem):
            continue
        try:
            record = cell_link.parse_json(safe_read(path, cell_link.MAX_BODY))
        except (OSError, ValueError):
            continue
        if _valid_arm(record, path.stem):
            records.append(record)
    records.sort(key=lambda item: item["seq"])
    return records


def _write_arm(root: Path, record: dict) -> None:
    path = _arm_path(root, record["id"])
    runs._atomic(path, cell_link._json(record))
    cell_link._fsync_directory(path.parent)


def _claimed_s(record) -> float | None:
    try:
        return dt.datetime.fromisoformat(record["claimed_at"]).timestamp()
    except (TypeError, ValueError):
        return None


def _expire(root: Path, records: list[dict], moment: float) -> None:
    for record in records:
        if record["state"] == "pending" and not 0 <= moment - record["created_s"] < ARM_TTL_S:
            record["state"] = "expired"
            record["finished_at"] = cell_link._iso(moment)
            record["detail"] = "not claimed within 10 minutes"
            _write_arm(root, record)
        elif record["state"] == "claimed":
            claimed = _claimed_s(record)
            if claimed is None or not 0 <= moment - claimed < CLAIM_TTL_S:

                record["state"] = "failed"
                record["finished_at"] = cell_link._iso(moment)
                record["detail"] = "the box claimed it but never answered"
                _write_arm(root, record)


def arms(saves, workspace: str, run: str, *, now=None) -> list[dict]:
    root = cell_link._root(saves)
    with cell_link._LOCK:
        records = _arms_unlocked(root)
        _expire(root, records, cell_link._moment(now))
    return [item for item in records if item["workspace"] == workspace and item["run"] == run]


AGENT_REFUSED_BEFORE_WRITE = re.compile(
    r"refused: (?:the Stage 2 claim has the wrong fields|the Stage 2 claim carries no manifest"
    r"|invalid (?:hold|advance) manifest: |the (?:hold|advance) manifest has already expired"
    r"|no verified upload of )")


def _never_received(item: dict) -> bool:

    if item["state"] == "expired" and item.get("claimed_at") is None:
        return True
    return (item["state"] == "refused" and not item.get("written")
            and isinstance(item.get("detail"), str) and AGENT_REFUSED_BEFORE_WRITE.match(item["detail"]) is not None)


def _issued_rearms(records: list[dict], *, workspace: str, run: str, cycle, box_seen) -> list[dict]:


    return [item for item in records if item["workspace"] == workspace and item["run"] == run
            and item.get("cycle") == cycle and item.get("box_seen") == box_seen
            and isinstance(item.get("rearm"), dict) and not _never_received(item)]


def _camera_cause(seen: dict) -> tuple[str, float] | None:


    first, latest = seen.get("camera"), seen.get("camera_last")
    if first is None and latest is None:
        return None
    if latest is None or (first is not None and first[1] > latest[1]):
        latest = first
    return latest[0], latest[1]


def _until(item: dict) -> str:
    moment = _timestamp((item.get("advance") or {}).get("expires_at"))
    return "its expiry" if moment is None else _local(moment)


def spent_text(cycle: int, issued: list[dict], job: str | None = None) -> str:

    last = issued[-1] if issued else None
    name = job or f"of cycle {cycle}"
    head = (f"Cycle {cycle} was already armed again once under this platter check, after the box retired its first "
            "approval. It is not armed a third time.")
    way = ("The way on is an interruption at the pendant (a HOLD, say), which the box records and which retires "
           "every approval, then Resume here with a fresh platter check (deployment documentation section 6, "
           "\"Re-arming\").")
    if last is not None and last.get("state") in ("failed", "refused", "claimed", "pending"):
        return (f"{head} That re-arm is {last['state']}" + (f" ({last['detail']})" if last.get("detail") else "")
                + f". If the box wrote it, it is the only live approval and can still start job {name} until "
                f"{_until(last)}: treat the job as armed until then. If it did not, the job stays unarmed and the "
                f"master keeps waiting at its WAIT (alarm 8816 after an hour). {way}")
    return (f"{head} That approval did not start the job either, so the job stays unarmed and the master keeps "
            f"waiting at its WAIT; it raises alarm 8816 after an hour. {way}")


def _rearm_check(root: Path, records: list[dict], *, workspace: str, run: str, cycle: int, box_seen,
                 rearm: dict | None, moment: float) -> dict | None:


    same = [item for item in records if item["run"] == run and item["workspace"] == workspace
            and item.get("cycle") == cycle and item["state"] == "written" and not item.get("retire")
            and item.get("box_seen") == box_seen]
    if not same:
        return None
    issued = _issued_rearms(records, workspace=workspace, run=run, cycle=cycle, box_seen=box_seen)
    if issued:
        raise cell_link.Conflict(spent_text(cycle, issued, (same[-1].get("advance") or {}).get("job")))
    previous = same[-1]
    if not isinstance(rearm, dict) or rearm.get("previous_arm") != previous["id"]:
        raise cell_link.Conflict(f"Cycle {cycle} is already armed under this platter check.")
    token = (previous.get("advance") or {}).get("token")
    seen = cell_link._advance_seen_unlocked(root).get(token, {}) if isinstance(token, str) else {}
    if any(kind in seen for kind in ("released", "failed", "job_released")):
        raise cell_link.Conflict(f"Cycle {cycle}'s approval was spent on the box (it reported "
                                 f"{'released' if 'released' in seen else 'failed' if 'failed' in seen else 'the job already released'}"
                                 "). A job is released once per master; it is never armed again.")
    if "expired" not in seen:
        raise cell_link.Conflict(f"Cycle {cycle} cannot be armed again yet: Fred has not seen the box retire its "
                                 "earlier approval (\"manifest expired\"), and the gate refuses two live approvals "
                                 "for one job as ambiguous.")
    camera = _camera_cause(seen)
    cause = "camera" if camera else "expired"
    reason, cause_at = camera or seen["expired"]
    given = _timestamp(rearm.get("attested_at"))
    if given is None or given <= cause_at:
        raise cell_link.Conflict(f"Check the platter again before cycle {cycle} is armed again: the earlier platter "
                                 "check is not reused for the new approval.")


    unreleased = camera is not None and camera[0] == GATE_CAMERA_FAULT
    if unreleased and rearm.get("release_confirmed") is not True:
        raise cell_link.Conflict(f"The camera fault is the newest thing Fred saw for cycle {cycle}'s approval, and "
                                 "nothing since shows it released. The operator ends the camera interval at the box "
                                 "(waam_thermal_prepare.py release); Resume then asks to confirm that before the "
                                 "job is armed again.")
    return {"previous_arm": previous["id"], "previous_token": token, "cause": cause, "reason": reason,
            "first_reason": (seen.get("camera") or seen["expired"])[0],
            "cause_seen_at": cell_link._iso(cause_at), "retired_seen_at": cell_link._iso(seen["expired"][1]),
            "attested_at": rearm.get("attested_at"), "attested_by": rearm.get("attested_by"),
            "requested_by": rearm.get("requested_by"),
            "release_confirmed_by": rearm.get("requested_by") if unreleased else None,
            "at": cell_link._iso(moment)}


def queue_arm(saves, *, workspace: str, run: str, cycle: int, hold: dict | None, advance: dict | None,
              by: str, now=None, box_seen: str | None = None, retire: dict | None = None,
              rearm: dict | None = None) -> dict:


    if retire is not None and (hold is not None or advance is not None or rearm is not None):
        raise ValueError("retirement cannot arm a job")
    if hold is None and advance is None and retire is None:
        raise ValueError("an arm request carries a hold or an advance manifest")
    root = cell_link._root(saves)
    with cell_link._LOCK:
        records = _arms_unlocked(root)
        moment = cell_link._moment(now)
        _expire(root, records, moment)
        if any(item["state"] in ("pending", "claimed") and item["run"] == run
               and item["workspace"] == workspace for item in records):
            raise cell_link.Conflict("This run already has a Stage 2 request waiting for the box.")


        stored = None
        if retire is not None:
            if any(item["run"] == run and item["workspace"] == workspace and item.get("cycle") == cycle
                   and item["state"] == "written" and item.get("retire") and item.get("box_seen") == box_seen
                   for item in records):
                raise cell_link.Conflict(f"Cycle {cycle} is already armed under this platter check.")
        else:
            stored = _rearm_check(root, records, workspace=workspace, run=run, cycle=cycle, box_seen=box_seen,
                                  rearm=rearm, moment=moment)
            if stored is None and rearm is not None:
                raise cell_link.Conflict(f"Cycle {cycle} has no standing approval to arm again.")
        record = {"v": 1, "id": secrets.token_hex(16), "seq": 1 + max((item["seq"] for item in records), default=0),
                  "state": "pending", "workspace": workspace, "run": run, "cycle": cycle, "by": by,
                  "hold": hold, "advance": advance, "box_seen": box_seen,
                  **({"retire": retire} if retire is not None else {}),
                  **({"rearm": stored} if stored is not None else {}),
                  "created": cell_link._iso(moment), "created_s": moment,
                  "claimed_at": None, "finished_at": None, "detail": None, "written": None}
        _write_arm(root, record)
        return record


def claim_arm(saves, *, now=None) -> dict | None:
    root = cell_link._root(saves)
    with cell_link._LOCK:
        heartbeat = cell_link._read_heartbeat(root)
        moment = cell_link._moment(now)
        records = _arms_unlocked(root)
        _expire(root, records, moment)
        if heartbeat is None or not 0 <= moment - heartbeat["last_seen"] < cell_link.ONLINE_S:
            return None
        for record in records:
            if record["state"] != "pending":
                continue
            record["state"] = "claimed"
            record["claimed_at"] = cell_link._iso(moment)
            _write_arm(root, record)
            return {"id": record["id"], "hold": record["hold"], "advance": record["advance"],
                    **({"retire": record["retire"]} if record.get("retire") else {})}
        return None


def record_arm(saves, report, *, now=None) -> dict:
    if not isinstance(report, dict):
        raise ValueError("invalid Stage 2 result")
    arm_id, outcome, detail, written = (report.get(key) for key in ("id", "outcome", "detail", "written"))
    _arm_path(Path(), arm_id)
    if outcome not in ("written", "refused") or (detail is not None and not isinstance(detail, str)):
        raise ValueError("invalid Stage 2 result")
    if written is not None and (not isinstance(written, list) or len(written) > 4
                                or any(not isinstance(item, str) or len(item) > 200 for item in written)):
        raise ValueError("invalid Stage 2 result")
    root = cell_link._root(saves)
    with cell_link._LOCK:
        record = next((item for item in _arms_unlocked(root) if item["id"] == arm_id), None)
        if record is None or record["state"] != "claimed":
            raise cell_link.Conflict("Stage 2 request is not claimed")
        record["state"] = outcome
        record["finished_at"] = cell_link._iso(cell_link._moment(now))
        record["detail"] = None if detail is None else detail[:500]
        record["written"] = written
        _write_arm(root, record)
        return record


def public_arm(record: dict) -> dict:
    rearm = record.get("rearm")
    return {key: record.get(key) for key in ("id", "state", "cycle", "created", "finished_at", "detail",
                                             "box_seen")} | {
        "advance": None if record.get("advance") is None else record["advance"]["job"],
        "hold": None if record.get("hold") is None else record["hold"]["job"],
        **({"retire": record["retire"]["job"]} if record.get("retire") else {}),
        **({"rearm": {key: rearm.get(key) for key in ("previous_arm", "cause", "reason", "cause_seen_at",
                                                      "retired_seen_at", "attested_by", "requested_by",
                                                      "release_confirmed_by", "at")}}
           if isinstance(rearm, dict) else {})}


def retirement(saves, workspace, run, cycle, *, now=None):
    return next((a for a in reversed(arms(saves, workspace, run, now=now))
                 if a.get("retire") and a.get("cycle") == cycle), None)


def retire(saves, *, workspace, run, record, cycle, by, now=None):

    if record.get("status") != "open":
        raise Refused("Completed-job cleanup belongs to an open Stage 2 run.")
    current = plan(record)
    if current is None or type(cycle) is not int or not 1 <= cycle <= current["count"]:
        raise Refused("This cycle is not part of a Stage 2 run.")
    item = next((c for c in record.get("cycles", []) if c.get("cycle") == cycle), None)
    if item is None or item.get("status") not in ("applied", "imported") or not item.get("var_file"):
        raise Refused("Preserve the completed cycle's touch results before retiring its controller job.")
    if why := run_hold_refusal(record):
        raise Refused(why)
    if cycle < current["count"] and item["status"] != "applied":
        raise Refused("Apply and check this cycle's touches before retiring its controller job.")
    previous = retirement(saves, workspace, run, cycle, now=now)
    if previous is not None:
        return previous
    status = box_ready(saves, now=now)
    if status.get("job_retirement") is not True:
        raise Refused("The cell's reviewed completed-job cleanup is not enabled.")
    if why := lapsed(status, current["attestation"]):
        raise Refused(why)
    name = stage2.cycle_job_name(current["first"], cycle)
    master = master_job_name(record)
    sent, master_sent = upload(saves, workspace, run, name, "cycle"), upload(saves, workspace, run, master, "master")
    if item.get("job") != name or sent is None or master_sent is None:
        raise Refused("Retirement requires the verified child and master uploads for this run.")
    body = _run_bytes(saves, workspace, run, name)
    master_body = _run_bytes(saves, workspace, run, master)
    if hashlib.sha256(body).hexdigest() != sent["sha256"] or hashlib.sha256(master_body).hexdigest() != master_sent["sha256"]:
        raise Refused("Archived program bytes differ from the verified uploads.")
    inventory = next((f for f in record["files"] if f["name"] == item["var_file"]), None)
    if inventory is None or not runs.valid_file_name(run, item["var_file"]):
        raise Refused("The cycle's touch archive cannot be verified.")
    saved = safe_read(runs._folder(saves, workspace, run) / item["var_file"], runs.MAX_FILE_BYTES)
    if hashlib.sha256(saved).hexdigest() != inventory["sha256"]:
        raise Refused("The cycle's archived touch bytes have changed.")
    armed = next((a for a in reversed(arms(saves, workspace, run, now=now)) if a.get("cycle") == cycle
                  and a.get("advance") and a["state"] == "written"
                  and a["box_seen"] == status["interrupted_at"]), None)
    controller_sha = sent["result"]["readback_sha256"]
    if armed is None or armed["advance"]["job_sha256"] != controller_sha:
        raise Refused("This cycle has no matching issued release manifest.")
    rows = master_body.decode("ascii").replace("\r\n", "\n").splitlines()
    rows = rows[rows.index("NOP"):]
    m = {"schema": "waam-job-retirement/1", "job": name, "job_sha256": controller_sha,
         "master": master, "master_sha256": master_sent["sha256"], "first": current["first"],
         "last": current["last"], "wait_line": wait_line(master_body.decode("ascii")),
         "end_line": len(rows) - 1, "release_token": armed["advance"]["token"],
         "interrupted_at": status["interrupted_at"], "touches_sha256": inventory["sha256"]}
    if (status.get("job") != master or status.get("counter") != int(name) + 1
            or status.get("running") is not (cycle < current["count"])):
        raise Refused("The completed cycle has not returned to the master yet.")
    return queue_arm(saves, workspace=workspace, run=run, cycle=cycle, hold=None, advance=None,
                     retire=m, by=by, now=now, box_seen=status["interrupted_at"])


def _expiry(now=None, seconds: float = MANIFEST_HOURS * 3600) -> str:
    moment = dt.datetime.fromtimestamp(cell_link._moment(now), dt.timezone.utc)
    return (moment + dt.timedelta(seconds=seconds)).isoformat()


def _timestamp(text) -> float | None:
    try:
        value = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value.timestamp() if value.tzinfo is not None else None


def _local(moment: float | None) -> str:
    return "an unknown time" if moment is None else dt.datetime.fromtimestamp(moment).strftime("%H:%M:%S")


def clock_view(saves, *, now=None) -> dict:


    measured = cell_link.box_clock(saves, now=now)
    view = {"offset_s": None, "bound_s": MAX_CLOCK_OFFSET_S, "samples": 0, "at": None, "ok": False,
            "error_s": "+1 s plus the heartbeat's delivery delay (unmeasured), in the direction of the box being "
                       "further ahead", "refusal": None}
    if measured is None:
        view["refusal"] = ("Fred cannot compare its clock with the cell box's: no heartbeat in the last "
                           f"{cell_link.CLOCK_WINDOW_S:g} s. Wait for the box to report, then try again.")
        return view


    low = measured["latest_offset_s"]
    view.update(offset_s=round(low, 1), samples=measured["samples"], at=measured["at"])
    if -MAX_CLOCK_OFFSET_S <= low and low + 1 <= MAX_CLOCK_OFFSET_S:
        view["ok"] = True
        return view
    ahead = low + 1 > MAX_CLOCK_OFFSET_S
    view["refusal"] = (f"The cell box clock is {abs(low) + (1 if ahead else 0):.0f} s or more "
                       f"{'ahead of' if ahead else 'behind'} Fred's (allowed: {MAX_CLOCK_OFFSET_S:g} s). Fix the "
                       "clock on the box or on Fred's server (both should keep network time), then try again: the box "
                       "checks the approval expiry times Fred writes against its own clock, so a box far ahead "
                       "refuses every later cycle's approval, and one far behind makes them outlive Fred's wait.")
    return view


def clock_refusal(saves, *, now=None) -> None:
    view = clock_view(saves, now=now)
    if not view["ok"]:
        raise Refused(view["refusal"])


def rearm_state(saves, records: list[dict], cycle, attestation: dict | None, *, now=None, offset=None,
                box_advance: dict | None = None) -> dict | None:


    if not isinstance(attestation, dict):
        return None
    box_seen = attestation.get("box_seen")
    under = [item for item in records if item.get("cycle") == cycle and not item.get("retire")
             and isinstance(item.get("advance"), dict) and item.get("box_seen") == box_seen]
    written = [item for item in under if item["state"] == "written"]
    if not written:
        return None
    last = written[-1]
    token = last["advance"].get("token")
    seen = cell_link.stage2_advance_seen(saves).get(token, {}) if isinstance(token, str) else {}
    if any(kind in seen for kind in ("released", "failed", "job_released")):
        return None
    issued = [item for item in under if isinstance(item.get("rearm"), dict) and not _never_received(item)]
    camera, expired = _camera_cause(seen), seen.get("expired")
    cause = "camera" if camera else "expired" if expired else None
    reason, cause_at = camera or expired or (None, None)
    moment = cell_link._moment(now)
    expires = _timestamp(last["advance"].get("expires_at"))
    low = -MAX_CLOCK_OFFSET_S if offset is None else offset
    retired_by = None if expires is None else expires - low
    given = _timestamp(attestation.get("at"))
    gate = None
    if isinstance(box_advance, dict) and box_advance.get("token") == token:
        gate = {"state": box_advance.get("state"), "reason": box_advance.get("reason")}
    return {"cycle": cycle, "job": last["advance"].get("job"), "previous_arm": last["id"], "cause": cause,
            "state": ("live" if cause is None else "spent" if issued else "ready" if expired else "waiting"),
            "reason": reason,
            "cause_seen_at": None if cause_at is None else cell_link._iso(cause_at),
            "retired_seen_at": cell_link._iso(expired[1]) if expired else None,
            "preparing_seen": "preparing" in seen and (cause_at is None or seen["preparing"][1] <= cause_at),
            "fault_unreleased": camera is not None and camera[0] == GATE_CAMERA_FAULT,
            "expires_at": last["advance"].get("expires_at"),
            "retire_wait_s": 0 if expired or retired_by is None else max(0, math.ceil(retired_by - moment)),
            "long": expires is None or expires - last["created_s"] > ADVANCE_EXPIRY_S + 1,
            "overdue": not expired and (retired_by is None or moment > retired_by + RETIRE_SEEN_S),
            "needs_check": cause is not None and (given is None or given <= cause_at),
            "rearms_issued": [{"id": item["id"], "state": item["state"], "detail": item.get("detail"),
                               "expires_at": item["advance"].get("expires_at")} for item in issued],
            "gate": gate}


def _master_waits_for(status: dict, master: str, number: int) -> bool:
    return (status.get("job") == master and status.get("running") is True and status.get("counter") == number)


def arm(saves, *, workspace: str, run: str, record: dict, cycle: int, by: str, now=None,
        rearm: str | None = None, release_confirmed: bool = False) -> dict:


    current = plan(record)
    if current is None:
        raise Refused("This run is not a Stage 2 run.")
    if type(cycle) is not int or not 1 <= cycle <= current["count"]:
        raise Refused("That cycle is not in this Stage 2 run.")
    if why := run_hold_refusal(record):
        raise Refused(why)
    if cycle > 1:
        retired = retirement(saves, workspace, run, cycle - 1, now=now)
        if retired is None or retired["state"] != "written":
            raise Refused("Retire the previous completed controller job before arming the next cycle.")
    item = next((entry for entry in record.get("cycles", []) if entry.get("cycle") == cycle), None)
    if item is None or item.get("status") != "exported":
        raise Refused(f"Cycle {cycle} has not been exported, or it has already run.")
    status = box_ready(saves, now=now)
    answer = current["attestation"]
    why = lapsed(status, answer)
    if why:
        raise Refused(why)
    clock_refusal(saves, now=now)
    name = stage2.cycle_job_name(current["first"], cycle)
    if item.get("job") != name:
        raise Refused(f"Cycle {cycle}'s job is not {name}.")
    again = None
    if rearm is not None:
        trouble = rearm_state(saves, arms(saves, workspace, run, now=now), cycle, answer, now=now,
                              offset=clock_view(saves, now=now)["offset_s"])
        if trouble is None or trouble["previous_arm"] != rearm:
            raise Refused(f"Job {name} has no standing approval that this re-arm replaces.")
        if trouble["state"] == "spent":
            raise Refused(spent_text(cycle, _issued_rearms(arms(saves, workspace, run, now=now),
                                                           workspace=workspace, run=run, cycle=cycle,
                                                           box_seen=answer["box_seen"]), name))
        if trouble["state"] != "ready":
            raise Refused(f"Job {name} cannot be armed again yet: the box may still hold its earlier approval "
                          "live, and the gate refuses two live approvals for one job as ambiguous. Fred arms it "
                          "again once it has seen the box retire it (\"manifest expired\"), in about "
                          f"{trouble['retire_wait_s']} s.")
        if trouble["needs_check"]:
            raise Refused(f"Check the platter again before job {name} is armed again: the earlier platter check "
                          "is not reused for the new approval.")
        if trouble["fault_unreleased"] and release_confirmed is not True:
            raise Refused(f"The camera fault is the newest thing Fred saw for job {name}'s approval, and nothing "
                          "since shows it released. The operator ends the camera interval at the box "
                          "(waam_thermal_prepare.py release); Resume then asks to confirm that before the job is "
                          "armed again.")
        again = {"previous_arm": rearm, "attested_at": answer["at"], "attested_by": answer["by"],
                 "requested_by": by, "release_confirmed": release_confirmed is True}
    sent = upload(saves, workspace, run, name, "cycle")
    if sent is None:
        raise Refused(f"{name} has not been uploaded with a verified controller readback yet.")
    text = _run_bytes(saves, workspace, run, name).decode("ascii")
    if hashlib.sha256(text.encode("ascii")).hexdigest() != sent["sha256"]:
        raise Refused(f"{name}'s filed bytes differ from the uploaded ones.")
    if not stage2.has_entry_dwell(text):
        raise Refused(stage2.stale_cycle_refusal(name))
    master = master_job_name(record)
    master_sent = None if master is None else upload(saves, workspace, run, master, "master")
    if master_sent is None:
        raise Refused("The master job has not been uploaded and read back identical.")
    master_text = _run_bytes(saves, workspace, run, master).decode("ascii")
    if hashlib.sha256(master_text.encode("ascii")).hexdigest() != master_sent["sha256"]:
        raise Refused("The master's filed bytes differ from the uploaded ones.")


    seen = dt.datetime.fromisoformat(answer["box_seen"].replace("Z", "+00:00")) + dt.timedelta(microseconds=1)
    fields = {"attested_by": answer["by"], "attested_at": seen.isoformat(), "expires_at": _expiry(now)}
    cycle_plan = item.get("stage2")
    expected_hold = plan(record, cycle=cycle)["hold"]
    if not _valid_plan(cycle_plan) or cycle_plan["hold"] != expected_hold:
        raise Refused("The cycle's filed temperature settings differ from its reviewed history.")
    hold = stage2.hold_manifest(text, cycle_plan["hold"], script_sha256=status["hold_sha256"],
                                token=secrets.token_hex(16), **fields)


    hold["job_sha256"] = sent["result"]["readback_sha256"]


    short = cycle > 1 or (again is not None and _master_waits_for(status, master, int(name)))
    advance = stage2.advance_manifest(
        master={"name": master, "sha256": master_sent["sha256"], "wait_line": wait_line(master_text),
                "first": current["first"], "last": current["last"]},
        job_name=name, job_text=text, token=secrets.token_hex(16),
        **{**fields, "expires_at": _expiry(now, ADVANCE_EXPIRY_S) if short else fields["expires_at"]})
    advance["job_sha256"] = sent["result"]["readback_sha256"]
    try:
        return queue_arm(saves, workspace=workspace, run=run, cycle=cycle, hold=hold, advance=advance,
                         by=by, now=now, box_seen=answer["box_seen"], rearm=again)
    except cell_link.Conflict as exc:
        raise Refused(str(exc)) from None


def status(saves, *, workspace: str, run: str, record: dict, now=None) -> dict:

    current = plan(record)
    box = cell_link.box(saves, now=now)
    controller = (box.get("controller") or {}).get("stage2") if box["online"] else None
    sends = {}
    for item in cell_link.jobs(saves, workspace):
        if item["run"] == run:
            sends[item["name"]] = {"state": item["state"], "identical": (item.get("result") or {}).get(
                "readback_identical"), "id": item["id"], "qualified": cell_link.qualified_readback(item)}
    requests = arms(saves, workspace, run, now=now)
    retired_by_cycle = {a["cycle"]: a for a in requests if a.get("retire")}
    cycles = []
    for item in sorted(record.get("cycles", []), key=lambda entry: entry.get("cycle", 0)):
        job = item.get("job")
        retired = retired_by_cycle.get(item.get("cycle"))
        cycles.append({"cycle": item.get("cycle"), "job": job, "status": item.get("status"), "file": item.get("file"),
                       "stage2_hold": item.get("stage2_hold"), "hold_refusal": hold_refusal(item),
                       "retirement": None if retired is None else public_arm(retired),
                       "last_cycle": item.get("last_cycle"), "touches": item.get("touches"), "send": sends.get(job),
                       "camera": item.get("camera"), "rearms": item.get("stage2_rearms"),
                       "threshold_c": (item.get("stage2") or {}).get("hold", {}).get("threshold_c")})
    master = master_job_name(record)
    master_file = next((item.get("name") for item in reversed(record.get("files", []))
                        if isinstance(item, dict) and item.get("kind") == MASTER_KIND), None)
    answer = None if current is None else current["attestation"]
    clock = clock_view(saves, now=now)
    again = None
    if answer is not None and cycles:
        again = rearm_state(saves, requests, cycles[-1]["cycle"], answer, now=now, offset=clock["offset_s"],
                            box_advance=(controller or {}).get("advance"))
    return {"stage2": current is not None, "plan": current, "master": master, "master_file": master_file,
            "master_send": sends.get(master) if master else None, "cycles": cycles,
            "box": {"online": box["online"], "agent_version": box["agent_version"], "stage2": controller},
            "lapsed": None if controller is None or answer is None else lapsed(controller, answer),
            "arms": [public_arm(item) for item in requests],
            "clock": clock, "rearm": again, "advance_expiry_s": ADVANCE_EXPIRY_S,
            "temperature": temperature_view(record)}


def _blocks_path(root: Path) -> Path:
    return root / "stage2-blocks.json"


def _blocks(root: Path) -> list[dict]:
    try:
        value = cell_link.parse_json(safe_read(_blocks_path(root), runs.MAX_FILE_BYTES))
    except FileNotFoundError:
        return []
    blocks = value.get("blocks") if isinstance(value, dict) else None
    if not isinstance(blocks, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("build"), str)
            or type(item.get("first")) is not int or type(item.get("count")) is not int for item in blocks):
        raise ValueError("the Stage 2 number reservations are unreadable")
    return blocks


def reserve_block(saves, *, build: str, count: int, taken) -> int:


    if not isinstance(build, str) or not build:
        raise ValueError("a Stage 2 block belongs to a saved build")
    root = cell_link._root(saves)
    with cell_link._LOCK:
        blocks = _blocks(root)
        held = {str(name).upper() for name in taken}
        mine = next((item for item in blocks if item["build"] == build), None)
        if mine is not None and mine["count"] == count and not any(
                str(number) in held for number in range(mine["first"], mine["first"] + count)):
            return mine["first"]
        others = {str(number) for item in blocks if item["build"] != build
                  for number in range(item["first"], item["first"] + item["count"])}
        first = stage2.allocate_block(count, held | others)
        blocks = [item for item in blocks if item["build"] != build] + [
            {"build": build, "first": first, "count": count, "at": cell_link._iso(cell_link._moment(None))}]
        runs._atomic(_blocks_path(root), cell_link._json({"v": 1, "blocks": blocks}))
        cell_link._fsync_directory(root)
        return first
