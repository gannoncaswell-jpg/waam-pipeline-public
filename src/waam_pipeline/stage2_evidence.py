from __future__ import annotations

import collections
import contextlib
import datetime as dt
import hashlib
import json
import logging
import math
import re
import os
import sqlite3
import threading
from pathlib import Path

from . import cell_link, runs
from .job_archive import safe_read

LOG = logging.getLogger(__name__)

ROUTE = "/api/cell/agent/stage2-evidence"
SCHEMA = "waam-agent-stage2-evidence/1"
MAX_BODY = 512 * 1024
LINE_MAX_BYTES = 64 * 1024
MAX_LINES = 1024
MAX_WAITS = 64
FILED_V = 1
GATES = ("hold", "advance")
STATES = ("ok", "absent", "unreadable", "error")
DROPPED_KEYS = ("skips", "bytes", "oversize", "rotations", "truncations", "waits")
FILE_NAME = "stage2-evidence.sqlite3"
RECENT_ARM_S = 7 * 86400


HOLD_RELEASED = "B060 write acknowledged"
ADVANCE_RELEASED = "B079 write acknowledged"
CONSUMED_PREFIX = "token consumed; no retry: "
HOLD_TIMEOUT_REASON = "too near timeout or outside WAIT window"
COLLECTING = ("collecting frames", "repeated frame", "cool")

ADVANCE_PREPARING = "waiting for protected camera frames"
CAMERA_TIMEOUT = "camera preparation timed out; no new NUC will be requested"


CAMERA_REASONS = (
    "fresh fixed-case-1 camera with cycle preparation support required",
    "camera preparation fault; operator recovery required",
    "camera frame stale, settling, NUC or without settings/ROI identity",
    "a valid interpass measurement region is required before the next cycle",
    "camera preparation is not protected and ready",
    "another camera preparation is in progress",
    "camera preparation manifest changed",
    CAMERA_TIMEOUT,
    "camera settings or interpass region changed during preparation",
    "another camera preparation replaced this cycle's request",
    "camera did not accept the cycle preparation request",
    "camera protection changed during advance preflight",
)
_PREPARATION = re.compile(r"[0-9a-f]{32}")

_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_QUIET_TOKEN = re.compile(r"invalid:[A-Za-z0-9_-]{1,32}")
_SHA = re.compile(r"[0-9a-f]{64}")
_SETTINGS = re.compile(r"[0-9a-f]{16}")
_LOCK = threading.RLock()


class Invalid(ValueError):
    pass


def _finite(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _epoch(value, what):

    if not _finite(value) or not 1e9 <= value <= 1e10:
        raise Invalid(f"{what} is not a box timestamp")
    return float(value)


def _text(value, what, limit, pattern=None, *, none=False):
    if value is None and none:
        return None
    if not isinstance(value, str) or not value or len(value) > limit or (pattern and not pattern.fullmatch(value)):
        raise Invalid(f"invalid {what}")
    return value


def _iso(value, what, *, none=False):
    _text(value, what, 64, none=none)
    if value is None:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        raise Invalid(f"invalid {what}") from None
    if parsed.utcoffset() is None:
        raise Invalid(f"{what} has no timezone")
    return value


def _unique(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise Invalid("duplicate key")
        out[key] = value
    return out


def _no_constant(_value):
    raise Invalid("non-finite number")


def _decode(text: str) -> dict:
    if not isinstance(text, str) or not text:
        raise Invalid("empty line")
    if len(text.encode("utf-8", "surrogatepass")) > LINE_MAX_BYTES:
        raise Invalid("line too long")
    try:
        value = json.loads(text, object_pairs_hook=_unique, parse_constant=_no_constant)
    except Invalid:
        raise
    except (ValueError, RecursionError):
        raise Invalid("not JSON") from None
    if not isinstance(value, dict):
        raise Invalid("not a JSON object")
    try:
        canonical = json.dumps(value, sort_keys=True, allow_nan=False)
    except (ValueError, RecursionError):
        raise Invalid("not JSON") from None

    if canonical != text:
        raise Invalid("not the gate's serialisation")
    return value


def _frames(value) -> list[dict]:
    if not isinstance(value, list) or len(value) > 30:
        raise Invalid("invalid frames")
    out = []
    for frame in value:
        if not isinstance(frame, dict):
            raise Invalid("invalid frame")
        seq, max_c = frame.get("seq"), frame.get("max_c")
        if type(seq) is not int or seq < 0 or not _finite(max_c) or not 0 <= max_c < 350:
            raise Invalid("invalid frame")
        out.append({"seq": seq, "at_s": _epoch(frame.get("at"), "frame time"), "max_c": float(max_c),
                    "pixels_sha256": _text(frame.get("pixels_sha256"), "frame pixel hash", 64, _SHA),
                    "settings_hash": _text(frame.get("settings_hash"), "frame settings hash", 16, _SETTINGS),
                    "roi_hash": _text(frame.get("roi_hash"), "frame ROI hash", 64, _SHA)})
    return out


def _pin(value) -> dict | None:

    if value is None:
        return None
    if not isinstance(value, dict):
        raise Invalid("invalid camera pin")
    pin = {"job": _text(value.get("job"), "pin job", 32, _NAME),
           "job_since_lower_s": _epoch(value.get("job_since_lower"), "pin job entry"),
           "at_s": _epoch(value.get("at"), "pin time"), "error": None,
           "preparation_id": None, "settings_hash": None, "roi_hash": None}
    if "error" in value:
        pin["error"] = _text(value["error"], "pin error", 300)
    else:
        pin.update(preparation_id=_text(value.get("preparation_id"), "preparation id", 64),
                   settings_hash=_text(value.get("settings_hash"), "pin settings hash", 16, _SETTINGS),
                   roi_hash=_text(value.get("roi_hash"), "pin ROI hash", 64, _SHA))
    return pin


def _hold_line(value: dict) -> dict:
    time_s = _epoch(value.get("time"), "time")
    if value.get("event") == "camera pin":
        pin = _pin({key: value.get(key) for key in value if key not in ("time", "event")})
        return {"kind": "pin", "time": time_s, "token": None, "job": pin["job"], "pin": pin}
    if "event" in value:
        raise Invalid("unknown hold event")
    ready, reason = value.get("ready"), _text(value.get("reason"), "reason", 400)
    if not isinstance(ready, bool):
        raise Invalid("invalid ready flag")
    if "token" not in value:

        if ready:
            raise Invalid("a hold line without a token cannot be ready")
        return {"kind": "error", "time": time_s, "token": None, "job": None, "reason": reason}
    token = value["token"]
    if not isinstance(token, str) or not (_TOKEN.fullmatch(token) or _QUIET_TOKEN.fullmatch(token)):
        raise Invalid("invalid token")
    job = _text(value.get("job"), "job", 32, _NAME)
    record = {"time": time_s, "token": token, "job": job, "reason": reason, "ready": ready}
    if "job_sha256" not in value:

        if ready:
            raise Invalid("a quiet hold line cannot be ready")
        return {"kind": "refusal", **record}
    record.update(job_sha256=_text(value.get("job_sha256"), "job hash", 64, _SHA),
                  script_sha256=_text(value.get("script_sha256"), "script hash", 64, _SHA),
                  attested_by=_text(value.get("attested_by"), "attested_by", 128),
                  attested_at=_iso(value.get("attested_at"), "attested_at"),
                  pin=_pin(value.get("pin")))
    count = value.get("count")
    if count is not None and (type(count) is not int or not 0 <= count <= 30):
        raise Invalid("invalid frame count")
    record["count"] = count
    record["frames"] = _frames(value["frames"]) if "frames" in value else None
    if ready and reason == HOLD_RELEASED:
        if not record["frames"]:
            raise Invalid("a release names no frames")
        return {"kind": "release", **record}
    if not ready and reason.startswith(CONSUMED_PREFIX):
        return {"kind": "failed", **record}
    if ready and reason != "cool":
        raise Invalid("unknown ready hold line")
    return {"kind": "evaluation", **record}


def _camera(value) -> dict | None:

    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"preparation_id", "settings_hash", "roi_hash"}:
        raise Invalid("invalid camera pin")
    return {"preparation_id": _text(value["preparation_id"], "preparation id", 32, _PREPARATION),
            "settings_hash": _text(value["settings_hash"], "camera settings hash", 16, _SETTINGS),
            "roi_hash": _text(value["roi_hash"], "camera ROI hash", 64, _SHA)}


def _advance_line(value: dict) -> dict:
    time_s = _epoch(value.get("time"), "time")
    state, reason = value.get("state"), _text(value.get("reason"), "reason", 400)
    if state not in ("refused", "released", "failed", "preparing"):
        raise Invalid("invalid advance state")
    if "file" in value:

        if state != "refused":
            raise Invalid("a dead advance manifest is only refused")
        return {"kind": "dead", "time": time_s, "token": _text(value.get("token"), "token", 128, _TOKEN, none=True),
                "file": _text(value["file"], "file", 160), "reason": reason, "next": None, "master": None,
                "job": None}
    nxt = value.get("next")
    if type(nxt) is not int or not 1000 <= nxt <= 9999:
        raise Invalid("invalid next job")
    record = {"time": time_s, "token": _text(value.get("token"), "token", 128, _TOKEN),
              "master": _text(value.get("master"), "master", 32, _NAME), "next": nxt, "job": str(nxt),
              "master_sha256": _text(value.get("master_sha256"), "master hash", 64, _SHA),
              "job_sha256": _text(value.get("job_sha256"), "job hash", 64, _SHA),
              "script_sha256": _text(value.get("script_sha256"), "script hash", 64, _SHA),
              "attested_by": _text(value.get("attested_by"), "attested_by", 128),
              "attested_at": _iso(value.get("attested_at"), "attested_at"), "reason": reason,
              "camera": _camera(value.get("camera"))}
    if state == "preparing" and (reason != ADVANCE_PREPARING or record["camera"] is not None):
        raise Invalid("a preparing line with another reason")
    if state == "released" and record["camera"] is None and "camera" in value:
        raise Invalid("invalid camera pin")
    if state == "released" and reason != ADVANCE_RELEASED:
        raise Invalid("a release with another reason")
    if state == "failed" and not reason.startswith(CONSUMED_PREFIX):
        raise Invalid("a failure that consumed no token")
    return {"kind": state, **record}


def validate_line(gate: str, text: str) -> dict:

    value = _decode(text)
    if gate == "hold":
        return _hold_line(value)
    if gate == "advance":
        return _advance_line(value)
    raise Invalid("unknown gate")


def identity(gate: str, text: str) -> str:

    return hashlib.sha256(gate.encode("ascii") + b"\n" + text.encode("utf-8", "surrogatepass")).hexdigest()


def _counter(value, what):
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid {what}")
    return value


def parse_report(report) -> dict:

    if not isinstance(report, dict) or report.get("schema") != SCHEMA:
        raise ValueError("invalid Stage 2 evidence report")
    version, box_time, state, detail = (report.get(key) for key in ("agent_version", "box_time", "state", "detail"))
    if not isinstance(version, str) or len(version) > 32 or not _finite(box_time) or state not in STATES:
        raise ValueError("invalid Stage 2 evidence report")
    if detail is not None and (not isinstance(detail, str) or len(detail) > 400):
        raise ValueError("invalid Stage 2 evidence report")
    dropped = report.get("dropped")
    if not isinstance(dropped, dict) or set(dropped) != set(DROPPED_KEYS):
        raise ValueError("invalid Stage 2 evidence report")
    gates = report.get("gates")
    if not isinstance(gates, dict) or set(gates) != set(GATES):
        raise ValueError("invalid Stage 2 evidence report")
    out_gates = {}
    for gate in GATES:
        item = gates[gate]
        if not isinstance(item, dict) or item.get("state") not in STATES or not isinstance(item.get("caught_up"), bool):
            raise ValueError("invalid Stage 2 evidence report")
        offset, nxt, size, lines = (item.get(key) for key in ("offset", "next_offset", "size", "lines"))
        _counter(offset, "offset")
        _counter(nxt, "offset")
        if nxt < offset or (size is not None and (_counter(size, "size") < nxt)):
            raise ValueError("invalid Stage 2 evidence offsets")
        if not isinstance(lines, list) or len(lines) > MAX_LINES:
            raise ValueError("invalid Stage 2 evidence lines")
        out_gates[gate] = {"state": item["state"], "offset": offset, "next_offset": nxt, "size": size,
                           "caught_up": item["caught_up"], "lines": lines}
    waits = report.get("waits")
    if not isinstance(waits, list) or len(waits) > MAX_WAITS:
        raise ValueError("invalid Stage 2 evidence waits")

    read_after = report.get("read_after")
    if read_after is not None and not _finite(read_after):
        raise ValueError("invalid Stage 2 evidence read_after")
    return {"agent_version": version, "box_time": float(box_time), "state": state, "read_after": read_after,
            "detail": None if detail is None else detail[:400],
            "dropped": {key: _counter(dropped[key], key) for key in DROPPED_KEYS}, "gates": out_gates, "waits": waits}


def _wait(value) -> dict:
    if not isinstance(value, dict):
        raise Invalid("invalid WAIT observation")
    job = _text(value.get("job"), "WAIT job", 32, _NAME)
    since, seen = _iso(value.get("wait_since"), "wait_since"), _iso(value.get("seen_at"), "seen_at")
    return {"job": job, "wait_since": since, "seen_at": seen,
            "wait_since_s": _parse_iso(since), "seen_at_s": _parse_iso(seen)}


def _parse_iso(value) -> float | None:
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.utcoffset() is not None else None


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
  identity TEXT PRIMARY KEY, gate TEXT NOT NULL, kind TEXT NOT NULL, time REAL NOT NULL,
  token TEXT, job TEXT, next INTEGER, master TEXT, reason TEXT, record TEXT NOT NULL, raw TEXT,
  received_s REAL NOT NULL);
CREATE INDEX IF NOT EXISTS events_token ON events (gate, token);
CREATE INDEX IF NOT EXISTS events_job ON events (gate, job);
CREATE TABLE IF NOT EXISTS waits (
  identity TEXT PRIMARY KEY, job TEXT NOT NULL, wait_since TEXT NOT NULL, wait_since_s REAL,
  seen_at TEXT NOT NULL, seen_at_s REAL, received_s REAL NOT NULL);
CREATE TABLE IF NOT EXISTS status (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS arms (
  arm TEXT PRIMARY KEY, workspace TEXT NOT NULL, run TEXT NOT NULL, cycle INTEGER, created_s REAL NOT NULL,
  record TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS arms_cycle ON arms (workspace, run, cycle);
CREATE INDEX IF NOT EXISTS arms_created ON arms (created_s);
CREATE TABLE IF NOT EXISTS arm_tokens (
  gate TEXT NOT NULL, token TEXT NOT NULL, arm TEXT NOT NULL, PRIMARY KEY (gate, token, arm));
CREATE TABLE IF NOT EXISTS arm_skips (arm TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS aggs (gate TEXT NOT NULL, token TEXT NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY (gate, token));
CREATE TABLE IF NOT EXISTS dirty (workspace TEXT NOT NULL, run TEXT NOT NULL, cycle INTEGER NOT NULL,
  PRIMARY KEY (workspace, run, cycle));
CREATE TABLE IF NOT EXISTS cursors (
  workspace TEXT NOT NULL, run TEXT NOT NULL, cycle INTEGER NOT NULL, seen INTEGER NOT NULL, state TEXT NOT NULL,
  finished_s REAL, PRIMARY KEY (workspace, run, cycle));
"""

_RAW_KINDS = ("pin", "release", "failed", "released", "dead")


def _path(saves) -> Path:
    root = cell_link._root(saves)
    root.mkdir(parents=True, exist_ok=True)
    runs._no_links(root / FILE_NAME)
    return root / FILE_NAME


@contextlib.contextmanager
def _db(saves, *, write=False):
    path = _path(saves)
    if not write and not path.exists():
        yield None
        return
    connection = sqlite3.connect(path, timeout=10)
    try:
        connection.row_factory = sqlite3.Row
        if write:
            connection.execute("PRAGMA synchronous = FULL")
            connection.executescript(_SCHEMA_SQL)
        yield connection
        if write:
            connection.commit()
    finally:
        connection.close()


def _status_get(connection, key, default=None):
    row = connection.execute("SELECT v FROM status WHERE k = ?", (key,)).fetchone()
    return default if row is None else json.loads(row["v"])


def _status_put(connection, key, value) -> None:
    connection.execute("INSERT OR REPLACE INTO status (k, v) VALUES (?, ?)", (key, json.dumps(value)))


def _gaps(previous: dict | None, parsed: dict, rejected_lines: int, ok_offsets: dict | None = None) -> list[str]:

    reasons = []
    if rejected_lines:
        reasons.append(f"Fred rejected {rejected_lines} line(s) of this report")
    before = (previous or {}).get("dropped") if isinstance(previous, dict) else None
    grown = [key for key in DROPPED_KEYS if key != "waits"
             and parsed["dropped"][key] > ((before or {}).get(key, 0) if isinstance(before, dict) else 0)]
    if grown:
        reasons.append("the agent dropped gate-log lines (" + ", ".join(grown) + ")")
    for gate in GATES:
        item = parsed["gates"][gate]
        if item["state"] != "ok":
            continue


        last = (ok_offsets or {}).get(gate)
        if type(last) is int:
            if item["offset"] > last:
                reasons.append(f"{gate} log bytes {last}-{item['offset']} never reached Fred")
        elif item["offset"] > 0:

            reasons.append(f"{gate} log bytes 0-{item['offset']} are not in this evidence store")
    return reasons


def receive(saves, report, *, now=None) -> dict:


    parsed = parse_report(report)
    accepted, duplicates = collections.Counter(), collections.Counter()
    rejected: dict[str, collections.Counter] = {gate: collections.Counter() for gate in (*GATES, "waits")}
    rows, wait_rows = [], []
    for gate in GATES:
        for text in parsed["gates"][gate]["lines"]:
            try:
                if not isinstance(text, str):
                    raise Invalid("not a line")
                record = validate_line(gate, text)
            except Invalid as exc:
                rejected[gate][str(exc)] += 1
                continue
            rows.append((identity(gate, text), gate, record, text))
    for value in parsed["waits"]:
        try:
            wait = _wait(value)
        except Invalid as exc:
            rejected["waits"][str(exc)] += 1
            continue
        key = hashlib.sha256(json.dumps([wait["job"], wait["wait_since"], wait["seen_at"]]).encode()).hexdigest()
        wait_rows.append((key, wait))
    with _LOCK, _db(saves, write=True) as connection:
        moment = cell_link._moment(now)
        aggs: dict[tuple[str, str], dict | None] = {}
        for key, gate, record, text in rows:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO events (identity, gate, kind, time, token, job, next, master, reason, record, "
                "raw, received_s) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (key, gate, record["kind"], record["time"], record.get("token"), record.get("job"),
                 record.get("next"), record.get("master"), record.get("reason"),
                 json.dumps(record, sort_keys=True, allow_nan=False),
                 text if record["kind"] in _RAW_KINDS else None, moment))
            if cursor.rowcount != 1:
                duplicates[gate] += 1
                continue
            accepted[gate] += 1
            token = record.get("token")
            if not isinstance(token, str):
                continue
            slot = (gate, token)
            if slot not in aggs:
                stored = _agg_load(connection, gate, token, build=False)
                if stored is None:


                    aggs[slot] = _agg_build(connection, gate, token)
                else:
                    aggs[slot] = stored
                    if not _agg_add(stored, gate, record):
                        aggs[slot] = None
            elif aggs[slot] is not None and not _agg_add(aggs[slot], gate, record):
                aggs[slot] = None
            connection.execute(
                "INSERT OR IGNORE INTO dirty (workspace, run, cycle) SELECT a.workspace, a.run, a.cycle "
                "FROM arm_tokens t JOIN arms a ON a.arm = t.arm WHERE t.gate = ? AND t.token = ? "
                "AND a.cycle IS NOT NULL", (gate, token))
        for (gate, token), agg in aggs.items():
            if agg is None:
                connection.execute("DELETE FROM aggs WHERE gate = ? AND token = ?", (gate, token))
            else:
                connection.execute("INSERT OR REPLACE INTO aggs (gate, token, data) VALUES (?, ?, ?)",
                                   (gate, token, json.dumps(agg, sort_keys=True, allow_nan=False)))
        for key, wait in wait_rows:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO waits (identity, job, wait_since, wait_since_s, seen_at, seen_at_s, received_s) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (key, wait["job"], wait["wait_since"], wait["wait_since_s"], wait["seen_at"], wait["seen_at_s"],
                 moment))
            (accepted if cursor.rowcount == 1 else duplicates)["waits"] += 1
        previous = _status_get(connection, "agent")
        issued = _status_get(connection, "last_received_s")
        ok_offsets = _status_get(connection, "ok_offsets", {})
        gaps = _gaps(previous, parsed, sum(sum(rejected[gate].values()) for gate in GATES), ok_offsets)

        _status_put(connection, "ok_offsets", {**ok_offsets, **{
            gate: parsed["gates"][gate]["next_offset"] for gate in GATES if parsed["gates"][gate]["state"] == "ok"}})
        if gaps:
            recorded = _status_get(connection, "gaps", [])
            recorded.append({"at_s": moment, "reasons": gaps})
            _status_put(connection, "gaps", recorded[-1000:])
        caught_up = parsed["state"] in ("ok", "absent") and all(
            item["caught_up"] or item["state"] == "absent" for item in parsed["gates"].values())
        read_after = parsed["read_after"]
        if (caught_up and not gaps and _finite(read_after) and _finite(issued) and read_after <= issued
                and read_after > (_status_get(connection, "caught_up_read_after_s") or 0)):
            _status_put(connection, "caught_up_read_after_s", read_after)
        _status_put(connection, "last_received_s", moment)
        rejected_total = _status_get(connection, "rejected_total", 0) + sum(
            sum(counter.values()) for counter in rejected.values())
        _status_put(connection, "rejected_total", rejected_total)
        _status_put(connection, "agent", {
            "received_at": cell_link._iso(moment), "agent_version": parsed["agent_version"],
            "box_time": parsed["box_time"], "state": parsed["state"], "detail": parsed["detail"],
            "dropped": parsed["dropped"], "rejected_total": rejected_total,
            "gates": {gate: {key: parsed["gates"][gate][key] for key in ("state", "offset", "next_offset", "size",
                                                                          "caught_up")} for gate in GATES}})
    return {"ok": True, "received_s": moment, "accepted": {key: accepted[key] for key in (*GATES, "waits")},
            "duplicates": {key: duplicates[key] for key in (*GATES, "waits")},
            "rejected": {key: dict(counter) for key, counter in rejected.items() if counter},
            "gaps": gaps}


def receive_and_file(saves, report, *, now=None) -> dict:


    answer = receive(saves, report, now=now)
    try:
        answer["filed"] = sum(len(cycles) for cycles in file_pending(saves, now=now).values())
    except Exception:
        LOG.exception("filing Stage 2 evidence failed")
        answer["filed"] = 0
    return answer


def agent_status(saves) -> dict | None:

    with _LOCK, _db(saves) as connection:
        if connection is None:
            return None
        return _status_get(connection, "agent")


def parse_heartbeat_block(value) -> dict | None:


    if not isinstance(value, dict):
        return None
    state = value.get("state")
    if state not in ("off", "starting", *STATES):
        return None
    dropped = value.get("dropped")
    if not isinstance(dropped, dict) or any(type(dropped.get(key)) is not int or dropped[key] < 0
                                            for key in DROPPED_KEYS):
        return None
    backlog = value.get("backlog_bytes")
    if backlog is not None and (type(backlog) is not int or backlog < 0):
        return None
    out = {"state": state, "backlog_bytes": backlog, "dropped": {key: dropped[key] for key in DROPPED_KEYS}}
    for key in ("detail", "last_sent_at", "last_error"):
        item = value.get(key)
        out[key] = item[:300] if isinstance(item, str) else None
    return out


def _box_iso(seconds) -> str | None:
    if not _finite(seconds):
        return None
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).isoformat(timespec="milliseconds")


def _all_arms(saves) -> list[dict]:

    from . import stage2_chain
    with cell_link._LOCK:
        return stage2_chain._arms_unlocked(cell_link._root(saves))


REFUSAL_KEYS = 64
OTHER_REASONS = "other reasons"


def _agg_new(gate: str) -> dict:
    agg = {"n": 0, "first": None, "last": None, "last_reason": None, "judged": 0, "refusals": {}}
    if gate == "hold":
        agg.update(timeout=False, release=None, failed=None, pin=None, last_script=None)
    else:
        agg.update(released=None, failed=None, dead=[], preparing=0, preparing_first=None, ready=None,
                   camera=0, camera_last=None, camera_timeout=False, last_script=None,
                   run={"reason": None, "first": None, "last": None, "count": 0})
    return agg


def _count(agg: dict, reason) -> None:
    if not reason:
        return
    tally = agg["refusals"]
    if reason not in tally and len(tally) >= REFUSAL_KEYS:
        reason = OTHER_REASONS
    tally[reason] = tally.get(reason, 0) + 1


def _agg_add(agg: dict, gate: str, record: dict) -> bool:

    time_s, kind, reason = record["time"], record["kind"], record.get("reason")
    if agg["n"] and time_s < agg["last"]:
        return False
    agg["n"] += 1
    agg["first"] = time_s if agg["first"] is None else agg["first"]
    agg["last"], agg["last_reason"] = time_s, reason
    if gate == "hold":
        if kind in ("evaluation", "release", "failed"):
            agg["judged"] += 1
            agg["last_script"] = record.get("script_sha256")
            if record.get("pin"):
                agg["pin"] = record["pin"]
        if kind not in ("release", "released", "pin") and reason not in COLLECTING:
            _count(agg, reason)
        if reason == HOLD_TIMEOUT_REASON:
            agg["timeout"] = True
        for key in ("release", "failed"):
            if kind == key and agg[key] is None:
                agg[key] = record
        return True
    if kind == "dead":
        agg["judged"] += 1
        _count(agg, reason)
        if len(agg["dead"]) < 16:
            agg["dead"].append({"time": time_s, "reason": reason})
        return True
    if kind == "preparing":
        agg["preparing"] += 1
        agg["preparing_first"] = time_s if agg["preparing_first"] is None else agg["preparing_first"]
        return True
    agg["judged"] += 1
    agg["last_script"] = record.get("script_sha256")
    if kind != "released":
        _count(agg, reason)
    for key in ("released", "failed"):
        if kind == key and agg[key] is None:
            agg[key] = record
    if record.get("camera") and agg["ready"] is None:
        agg["ready"] = {"time": time_s, "camera": record["camera"]}
    if kind == "refused" and reason in CAMERA_REASONS:
        agg["camera"] += 1
        agg["camera_last"] = reason
        agg["camera_timeout"] = agg["camera_timeout"] or reason == CAMERA_TIMEOUT
        run = agg["run"]
        if run["reason"] == reason:
            run.update(last=time_s, count=run["count"] + 1)
        else:
            agg["run"] = {"reason": reason, "first": time_s, "last": time_s, "count": 1}
    else:
        agg["run"] = {"reason": None, "first": None, "last": None, "count": 0}
    return True


def _agg_build(connection, gate: str, token: str) -> dict | None:
    agg, found = _agg_new(gate), False
    for row in connection.execute("SELECT record FROM events WHERE gate = ? AND token = ? ORDER BY time, rowid",
                                  (gate, token)):
        found = True
        _agg_add(agg, gate, json.loads(row[0]))
    return agg if found else None


def _agg_load(connection, gate: str, token: str, *, build: bool = True) -> dict | None:

    if connection is None:
        return None
    row = connection.execute("SELECT data FROM aggs WHERE gate = ? AND token = ?", (gate, token)).fetchone()
    if row is not None:
        return json.loads(row[0])
    return _agg_build(connection, gate, token) if build else None


def _top(tallies) -> dict:
    total = collections.Counter()
    for tally in tallies:
        total.update(tally)
    return dict(total.most_common(20))


def _attempts(connection, gate: str, job: str, arms: list[dict]) -> list[tuple[dict, dict | None]]:

    out, seen = [], set()
    for arm in sorted(arms, key=lambda item: (item.get("created_s") or 0, item.get("id") or "")):
        manifest = arm.get(gate)
        if (not isinstance(manifest, dict) or manifest.get("job") != job
                or not isinstance(manifest.get("token"), str) or manifest["token"] in seen):
            continue
        seen.add(manifest["token"])
        out.append((manifest, _agg_load(connection, gate, manifest["token"])))
    return out


def _current(attempts):


    logged = [item for item in attempts if item[1] is not None]
    return (logged or attempts)[-1]


def _hold_ended(agg: dict | None) -> str:
    if not agg:
        return "unknown"
    if agg["release"]:
        return "release"
    if agg["failed"]:
        return "unknown"
    return "timeout" if agg["timeout"] else "unknown"


def _hold(connection, job: str, arms: list[dict]) -> dict | None:
    attempts = _attempts(connection, "hold", job, arms)
    if not attempts:
        return None
    manifest, agg = _current(attempts)
    token = manifest["token"]
    release, failed = (agg or {}).get("release"), (agg or {}).get("failed")
    decisive = release or failed
    pin = (decisive or {}).get("pin") or (agg or {}).get("pin")
    frames = (release or {}).get("frames") or (failed or {}).get("frames") or []
    wait_lower = None
    if agg and connection is not None:
        row = connection.execute(
            "SELECT wait_since, wait_since_s FROM waits WHERE job = ? AND seen_at_s BETWEEN ? AND ? "
            "ORDER BY wait_since_s LIMIT 1", (job, agg["first"] - 5.0, agg["last"] + 5.0)).fetchone()
        wait_lower = None if row is None else row["wait_since"]
    warnings = []
    script = (decisive or {}).get("script_sha256") or (agg or {}).get("last_script")
    if script and manifest.get("script_sha256") and script != manifest["script_sha256"]:
        warnings.append("The hold gate that ran reports a different script hash from the one its manifest named.")
    if pin and pin.get("error"):
        warnings.append(f"The camera was not pinned at job entry: {pin['error']}")
    if failed:
        warnings.append("The B060 write's token was spent but its acknowledgement was not received "
                        "(never retried): " + failed["reason"][len(CONSUMED_PREFIX):][:160])
    history = [{"manifest_token": item["token"], "ended_by": _hold_ended(found),
                "released_at": _box_iso(((found or {}).get("release") or {}).get("time")),
                "reason": (found or {}).get("last_reason"),
                "first_at": _box_iso((found or {}).get("first")), "last_at": _box_iso((found or {}).get("last"))}
               for item, found in attempts if item is not manifest and found is not None]
    return {

        "job": job, "manifest_token": token, "manifest_tokens": [item["token"] for item, _ in attempts],
        "ended_by": _hold_ended(agg), "write": "released" if release else "failed" if failed else None,
        "reason": (decisive or {}).get("reason") or (agg or {}).get("last_reason"),
        "released_at": _box_iso((release or {}).get("time")), "released_at_s": (release or {}).get("time"),
        "wait_entry_lower": wait_lower,
        "wait_entry_source": "arc.json stage2.hold.wait_since, observed by the agent" if wait_lower else None,
        "job_entry_lower": _box_iso((pin or {}).get("job_since_lower_s")),
        "frames": [{"seq": item["seq"], "at": _box_iso(item["at_s"]), "max_c": item["max_c"],
                    "pixels_sha256": item["pixels_sha256"]} for item in frames],
        "frame_count": len(frames), "release_max_c": frames[-1]["max_c"] if frames else None,
        "threshold_c": manifest.get("threshold_c"), "n_frames": manifest.get("n_frames"),
        "fallback_s": manifest.get("fallback_s"), "wait_line": manifest.get("wait_line"),
        "camera": None if pin is None else {key: pin.get(key) for key in
                                            ("preparation_id", "settings_hash", "roi_hash", "error")},
        "script_sha256": script, "manifest_script_sha256": manifest.get("script_sha256"),
        "evaluations": sum(found["judged"] for _, found in attempts if found),
        "refusals": _top(found["refusals"] for _, found in attempts if found),
        "first_at": _box_iso((agg or {}).get("first")), "last_at": _box_iso((agg or {}).get("last")),
        "attempts": history,
        "warnings": warnings,
        "_decisive": decisive is not None,
        "_received": agg is not None,
    }


def _preparation(agg: dict | None) -> dict | None:


    if not agg or (not agg["preparing"] and agg["ready"] is None and not agg["camera"]):
        return None
    ready = agg["ready"]
    if ready is not None:
        outcome = "ready"
    elif agg["camera_timeout"]:
        outcome = "timed out"
    elif agg["camera"]:
        outcome = "refused"
    else:
        outcome = "preparing"
    last = agg["camera_last"] if agg["camera"] and ready is None else None
    run = agg["run"]
    repeated = ({"first_at": _box_iso(run["first"]), "last_at": _box_iso(run["last"]), "count": run["count"]}
                if last is not None and run["reason"] == last else {"first_at": None, "last_at": None, "count": 0})
    return {"preparation_id": ready["camera"]["preparation_id"] if ready else None,
            "settings_hash": ready["camera"]["settings_hash"] if ready else None,
            "roi_hash": ready["camera"]["roi_hash"] if ready else None,


            "requested_at": _box_iso(agg["preparing_first"]),
            "ready_at": _box_iso(ready["time"]) if ready else None,
            "outcome": outcome, "reason": last,
            "waiting_evaluations": agg["preparing"], "refusal_run": repeated}


def _advance(connection, job: str, arms: list[dict]) -> dict | None:
    attempts = _attempts(connection, "advance", job, arms)
    if not attempts:
        return None
    manifest, agg = _current(attempts)
    token = manifest["token"]
    released, failed = (agg or {}).get("released"), (agg or {}).get("failed")
    decisive = released or failed
    warnings = []
    if failed:
        warnings.append("The B079 write's token was spent but its acknowledgement was not received "
                        "(never retried): " + failed["reason"][len(CONSUMED_PREFIX):][:160])
    preparation = _preparation(agg)
    if preparation is not None and preparation["outcome"] in ("timed out", "refused"):
        warnings.append("The camera was not prepared for this cycle: " + (preparation["reason"] or "")[:160])


    retired = [{"manifest_token": item["token"], "reason": dead["reason"], "at": _box_iso(dead["time"])}
               for item, found in attempts if found for dead in found["dead"]]
    tokens = [item["token"] for item, _ in attempts]
    return {"job": job, "next": int(job), "master": manifest.get("master"), "manifest_token": token,
            "manifest_tokens": tokens, "retired": retired[:16],
            "superseded": [item for item in tokens if item != token] if decisive else [],
            "write": "released" if released else "failed" if failed else None,
            "at": _box_iso((decisive or {}).get("time")), "at_s": (decisive or {}).get("time"),
            "reason": (decisive or {}).get("reason") or (agg or {}).get("last_reason"),
            "script_sha256": (decisive or {}).get("script_sha256") or (agg or {}).get("last_script"),
            "camera": preparation,
            "evaluations": sum(found["judged"] for _, found in attempts if found),
            "refusals": _top(found["refusals"] for _, found in attempts if found), "warnings": warnings,
            "_decisive": decisive is not None}


def _finished_s(cycle: dict) -> float | None:


    if cycle.get("status") not in ("imported", "applied") and not isinstance(cycle.get("stage2_hold"), dict):
        return None
    return _parse_iso(cycle.get("imported_at"))


def run_evidence(saves, workspace: str, run: str, record: dict, *, arms=None, only=None,
                 connection=None) -> dict[int, dict]:


    from . import stage2, stage2_chain
    try:
        current = stage2_chain.plan(record)
    except stage2_chain.Refused:
        return {}
    if current is None:
        return {}
    arms = [item for item in (_all_arms(saves) if arms is None else arms)
            if item.get("workspace") == workspace and item.get("run") == run]
    cycles = {item["cycle"]: item for item in record.get("cycles", [])
              if isinstance(item, dict) and type(item.get("cycle")) is int}
    out = {}
    with contextlib.ExitStack() as stack:
        if connection is None:
            stack.enter_context(_LOCK)
            connection = stack.enter_context(_db(saves))
        caught = None if connection is None else _status_get(connection, "caught_up_read_after_s")
        gaps = [] if connection is None else _status_get(connection, "gaps", [])
        for number in range(1, current["count"] + 1):
            if only is not None and number not in only:
                continue
            job = stage2.cycle_job_name(current["first"], number)
            mine = [item for item in arms if item.get("cycle") == number]
            hold, advance = _hold(connection, job, mine), _advance(connection, job, mine)
            if hold is None and advance is None:
                continue
            finished = _finished_s(cycles.get(number) or {})
            past = finished is not None and _finite(caught) and caught >= finished
            hold_decisive = bool(hold and hold["_decisive"])
            advance_decisive = bool(advance and advance["_decisive"])
            armed = min((item["created_s"] for item in mine if _finite(item.get("created_s"))), default=None)
            lost = [reason for gap in gaps if armed is not None and _finite(gap.get("at_s"))
                    and gap["at_s"] >= armed for reason in gap.get("reasons") or ()]
            evidence = {"v": FILED_V, "cycle": number, "job": job, "hold": hold, "advance": advance}
            if lost and not (hold_decisive and advance_decisive):
                evidence["complete"] = past
                evidence["incomplete"] = list(dict.fromkeys(lost))[:8]
                if hold is not None and not hold_decisive:
                    hold = evidence["hold"] = {**hold, "ended_by": "incomplete", "warnings": [
                        *hold["warnings"], "Lines from the box's gate log may be missing for this cycle ("
                        + "; ".join(evidence["incomplete"]) + "), so how its hold ended is not inferred."]}
            else:
                evidence["complete"] = bool((hold_decisive or (hold is not None and past)) and advance_decisive)
            out[number] = evidence
    return out


def filed(evidence: dict, *, now=None) -> dict:

    def clean(part):
        return None if part is None else {key: value for key, value in part.items() if not key.startswith("_")}
    hold, advance = clean(evidence.get("hold")), clean(evidence.get("advance"))
    return {"v": FILED_V, "source": "box gate logs: <state_dir>/hold/events.jsonl and advance/events.jsonl "
                                    "(cell agent upload)",
            "filed_at": cell_link._iso(cell_link._moment(now)), "job": evidence.get("job"),
            "hold": hold, "advance": advance, "incomplete": list(evidence.get("incomplete") or []),
            "warnings": [*((hold or {}).get("warnings") or []), *((advance or {}).get("warnings") or [])]}


def _actor(arms: list[dict]) -> str:
    named = [item.get("by") for item in arms if isinstance(item.get("by"), str) and item["by"]]
    return named[-1] if named else "cell-agent"


AUDIT_ACTOR = "cell-agent"
AUDIT_ACTION = "stage2-evidence"


def _frozen_runs(saves) -> set[str] | None:


    from . import stage2_lock
    try:
        return stage2_lock.released_runs(saves)
    except stage2_lock.Unreadable:
        return None


def _write(saves, workspace: str, run: str, evidence: dict[int, dict], arms: list[dict], *, now=None) -> list[int]:


    from . import stage2_lock
    todo = set(evidence)
    done: list[int] = []

    def write():
        with runs._lock(workspace, saves):
            current = runs.load(saves, workspace, run)
            if current.get("status") != "open":
                return
            for item in current.get("cycles", []):
                number = item.get("cycle")
                if number in todo and "stage2_evidence" not in item:
                    block = filed(evidence[number], now=now)
                    runs.set_cycle(saves, workspace, {**item, "stage2_evidence": block}, run=run,
                                   audit_actor=AUDIT_ACTOR, audit_action=AUDIT_ACTION,
                                   audit_detail={"hold": (block["hold"] or {}).get("ended_by"),
                                                 "advance": (block["advance"] or {}).get("write")})
                    done.append(number)


    with stage2_lock.guard(saves) as lock_path:
        try:
            if run in {entry["run"] for entry in stage2_lock._read_unlocked(lock_path)["released"]}:
                return []
        except stage2_lock.Unreadable:
            return []
        if runs._bound(saves, workspace, run):
            from . import build_routes, record_store, run_contexts
            actor = _actor(arms)
            build_id = (build_routes.run_builds(saves, workspace, actor) or {}).get(run)
            if build_id is None:
                return []
            store = build_routes.store_for(saves, workspace, actor)
            with run_contexts.RunContexts(store).bound(actor, record_store.Ref(workspace, "build", build_id),
                                                       run_id=run, allow_archived=True):
                write()
        else:
            write()
    return done


def file_run(saves, workspace: str, run: str, *, arms=None, now=None) -> list[int]:


    arms = [item for item in (_all_arms(saves) if arms is None else arms)
            if item.get("workspace") == workspace and item.get("run") == run]
    frozen = _frozen_runs(saves)
    if frozen is None or run in frozen:
        return []
    try:
        record = runs.load(saves, workspace, run)
    except (OSError, ValueError):
        return []
    if record.get("status") != "open":
        return []
    evidence = run_evidence(saves, workspace, run, record, arms=arms)
    have = {item.get("cycle") for item in record.get("cycles", []) if "stage2_evidence" in item}
    todo = {number: item for number, item in evidence.items() if item["complete"] and number not in have}
    return _write(saves, workspace, run, todo, arms, now=now) if todo else []


CURSOR_FILED = "filed"
CURSOR_PENDING = "pending"
CURSOR_AWAIT = "await"
CURSOR_CLOSED = "closed"
CURSOR_FROZEN = "frozen"
HEAL_S = 60.0


def _index_arms(connection, saves) -> int:

    from . import stage2_chain
    directory = cell_link._root(saves) / "stage2"
    runs._no_links(directory)
    try:
        names = [name[:-5] for name in os.listdir(directory)
                 if name.endswith(".json") and cell_link.ID_RE.fullmatch(name[:-5])]
    except FileNotFoundError:
        return 0
    known = {row[0] for row in connection.execute("SELECT arm FROM arms")}
    skipped = {row[0]: (row[1], row[2]) for row in connection.execute("SELECT arm, size, mtime_ns FROM arm_skips")}
    added = 0
    for arm_id in sorted(set(names) - known):
        path = directory / (arm_id + ".json")
        try:
            info = path.lstat()
            if skipped.get(arm_id) == (info.st_size, info.st_mtime_ns):
                continue
            record = cell_link.parse_json(safe_read(path, cell_link.MAX_BODY))
        except (OSError, ValueError):
            record = None
        if record is None or not stage2_chain._valid_arm(record, arm_id):

            try:
                info = path.lstat()
                connection.execute("INSERT OR REPLACE INTO arm_skips (arm, size, mtime_ns) VALUES (?, ?, ?)",
                                   (arm_id, info.st_size, info.st_mtime_ns))
            except OSError:
                pass
            continue
        kept = {key: record.get(key) for key in ("id", "workspace", "run", "cycle", "by", "hold", "advance",
                                                 "created_s")}
        cycle = record.get("cycle") if type(record.get("cycle")) is int else None
        connection.execute("INSERT OR IGNORE INTO arms (arm, workspace, run, cycle, created_s, record) "
                           "VALUES (?, ?, ?, ?, ?, ?)", (arm_id, record["workspace"], record["run"], cycle,
                                                         float(record["created_s"]), json.dumps(kept, sort_keys=True)))
        if cycle is not None:
            connection.execute("INSERT OR IGNORE INTO dirty (workspace, run, cycle) VALUES (?, ?, ?)",
                               (record["workspace"], record["run"], cycle))
        for gate in GATES:
            manifest = record.get(gate)
            if isinstance(manifest, dict) and isinstance(manifest.get("token"), str):
                connection.execute("INSERT OR IGNORE INTO arm_tokens (gate, token, arm) VALUES (?, ?, ?)",
                                   (gate, manifest["token"], arm_id))
        added += 1
    return added


def _indexed_arms(connection, workspace: str, run: str, cycles) -> list[dict]:
    out = []
    for cycle in sorted(cycles):
        for row in connection.execute("SELECT record FROM arms WHERE workspace = ? AND run = ? AND cycle = ? "
                                      "ORDER BY created_s, arm", (workspace, run, cycle)):
            out.append(json.loads(row[0]))
    return out


def _recent(connection, key, since: float) -> bool:
    row = connection.execute("SELECT max(created_s) FROM arms WHERE workspace = ? AND run = ? AND cycle = ?",
                             key).fetchone()
    return row is not None and row[0] is not None and row[0] >= since


def _set_cursor(connection, key, state: str, finished_s=None) -> None:
    connection.execute("INSERT OR REPLACE INTO cursors (workspace, run, cycle, seen, state, finished_s) "
                       "VALUES (?, ?, ?, 0, ?, ?)", (*key, state, finished_s))


def _heal(connection, saves, since: float) -> set:


    found = set()
    by_run: dict[tuple[str, str], list[int]] = {}
    for workspace, run, cycle in connection.execute(
            "SELECT c.workspace, c.run, c.cycle FROM cursors c WHERE c.state = ?", (CURSOR_FILED,)).fetchall():
        if _recent(connection, (workspace, run, cycle), since):
            by_run.setdefault((workspace, run), []).append(cycle)
    for (workspace, run), cycles in by_run.items():
        try:
            record = runs.load(saves, workspace, run)
        except (OSError, ValueError, LookupError):
            continue
        if record.get("status") != "open":
            continue
        have = {item.get("cycle") for item in record.get("cycles", [])
                if isinstance(item, dict) and "stage2_evidence" in item}
        for cycle in cycles:
            if cycle not in have:
                _set_cursor(connection, (workspace, run, cycle), CURSOR_PENDING)
                found.add((workspace, run, cycle))
    return found


def file_pending(saves, *, now=None) -> dict[tuple[str, str], list[int]]:


    moment = cell_link._moment(now)
    since = moment - RECENT_ARM_S
    frozen = _frozen_runs(saves)
    out: dict[tuple[str, str], list[int]] = {}
    with _LOCK, _db(saves, write=True) as connection:
        _index_arms(connection, saves)
        caught = _status_get(connection, "caught_up_read_after_s")
        keys = {tuple(row) for row in connection.execute("SELECT workspace, run, cycle FROM dirty").fetchall()}
        for workspace, run, cycle, finished_s in connection.execute(
                "SELECT workspace, run, cycle, finished_s FROM cursors WHERE state = ?", (CURSOR_AWAIT,)).fetchall():
            if _finite(caught) and (finished_s is None or caught >= finished_s):
                keys.add((workspace, run, cycle))
        if frozen is not None:
            for workspace, run, cycle in connection.execute(
                    "SELECT workspace, run, cycle FROM cursors WHERE state = ?", (CURSOR_FROZEN,)).fetchall():
                if run not in frozen:
                    keys.add((workspace, run, cycle))
        healed_at = _status_get(connection, "healed_at")
        if not _finite(healed_at) or not 0 <= moment - healed_at < HEAL_S:
            keys |= _heal(connection, saves, since)
            _status_put(connection, "healed_at", moment)
        filed_keys = {tuple(row) for row in connection.execute(
            "SELECT workspace, run, cycle FROM cursors WHERE state = ?", (CURSOR_FILED,)).fetchall()}
        dirty: dict[tuple[str, str], list[int]] = {}
        for key in keys:
            if key in filed_keys or not _recent(connection, key, since):
                connection.execute("DELETE FROM dirty WHERE workspace = ? AND run = ? AND cycle = ?", key)
                continue
            dirty.setdefault(key[:2], []).append(key[2])
        connection.commit()
        for (workspace, run), cycles in sorted(dirty.items()):
            try:
                done = _file_cycles(connection, saves, workspace, run, cycles, frozen=frozen, now=now)
            except Exception:
                LOG.exception("filing Stage 2 evidence for %s/%s failed", workspace, run)
                continue
            for cycle in cycles:
                connection.execute("DELETE FROM dirty WHERE workspace = ? AND run = ? AND cycle = ?",
                                   (workspace, run, cycle))
            connection.commit()
            if done:
                out[(workspace, run)] = done
    return out


def _file_cycles(connection, saves, workspace: str, run: str, cycles: list[int], *, frozen, now=None) -> list[int]:
    try:
        record = runs.load(saves, workspace, run)
    except (OSError, ValueError, LookupError):
        record = None
    if record is None or record.get("status") != "open":
        for number in cycles:
            _set_cursor(connection, (workspace, run, number), CURSOR_CLOSED)
        return []
    have = {item.get("cycle"): item for item in record.get("cycles", []) if isinstance(item, dict)}
    arms = _indexed_arms(connection, workspace, run, cycles)
    evidence = run_evidence(saves, workspace, run, record, arms=arms, only=set(cycles), connection=connection)
    complete, states = {}, {}
    for number in cycles:
        cycle = have.get(number) or {}
        found = evidence.get(number)
        if "stage2_evidence" in cycle:
            states[number] = (CURSOR_FILED, None)
        elif found is not None and found["complete"]:
            if frozen is None or run in frozen:
                states[number] = (CURSOR_FROZEN, None)
            else:
                complete[number] = found
        elif found is not None and found.get("hold") is not None and (
                (found.get("advance") or {}).get("_decisive") or found.get("incomplete")):
            states[number] = (CURSOR_AWAIT, _finished_s(cycle))
        else:
            states[number] = (CURSOR_PENDING, None)
    done = _write(saves, workspace, run, complete, arms, now=now) if complete else []
    for number in complete:


        states[number] = (CURSOR_FILED, None) if number in done else (CURSOR_FROZEN, None)
    for number, (state, finished_s) in states.items():
        _set_cursor(connection, (workspace, run, number), state, finished_s)
    return done


def project(saves, workspace: str, record: dict) -> dict:


    from . import stage2_chain
    try:
        plan = stage2_chain.plan(record)
    except stage2_chain.Refused:
        return record
    if plan is None or not isinstance(record.get("run"), str):
        return record
    missing = {item["cycle"] for item in record.get("cycles", []) if isinstance(item, dict)
               and type(item.get("cycle")) is int and "stage2_evidence" not in item}
    if not missing:
        return record
    try:
        with _LOCK, _db(saves) as connection:
            if connection is None:
                return record
            arms = _indexed_arms(connection, workspace, record["run"], missing)
            if not arms:
                return record
            evidence = run_evidence(saves, workspace, record["run"], record, arms=arms, only=missing,
                                    connection=connection)
    except (OSError, ValueError, sqlite3.Error):
        return record
    shown = {number: {**filed(item), "filed": False, "filed_at": None}
             for number, item in evidence.items() if item["complete"]}
    if not shown:
        return record
    return {**record, "cycles": [{**item, "stage2_evidence": shown[item["cycle"]]}
                                 if isinstance(item, dict) and item.get("cycle") in shown else item
                                 for item in record.get("cycles", [])]}


HOLD_ENDED = {"release": "released by the camera", "timeout": "timed out", "unknown": "release or timeout unknown",
              "incomplete": "not recorded: lines from the box's gate log may be missing"}


def compact(block) -> dict | None:

    if not isinstance(block, dict) or block.get("v") != FILED_V:
        return None
    hold, advance = block.get("hold") or {}, block.get("advance") or {}
    script = hold.get("script_sha256")
    return {"ended_by": hold.get("ended_by"), "hold_write": hold.get("write"),
            "released_at": hold.get("released_at"), "release_max_c": hold.get("release_max_c"),
            "frames": hold.get("frame_count"), "n_frames": hold.get("n_frames"),
            "threshold_c": hold.get("threshold_c"), "wait_entry_lower": hold.get("wait_entry_lower"),
            "script_short": script[:12] if isinstance(script, str) else None,
            "advance_at": advance.get("at"), "advance_write": advance.get("write"),
            "camera_prepared": (advance.get("camera") or {}).get("outcome"),
            "camera_requested_at": (advance.get("camera") or {}).get("requested_at"),
            "camera_ready_at": (advance.get("camera") or {}).get("ready_at"),
            "refusals": sum((hold.get("refusals") or {}).values()) + sum((advance.get("refusals") or {}).values()),
            "incomplete": list(block.get("incomplete") or []),

            "filed": block.get("filed") is not False,
            "warnings": list(block.get("warnings") or [])}


def touch_read_ended(cycle: dict) -> str | None:


    result = cycle.get("stage2_hold") if isinstance(cycle, dict) else None
    if not isinstance(result, dict) or result.get("schema") != "stage2-hold-result/1" or result.get("source") != "hses":
        return None
    flag, state = result.get("timeout_flag"), result.get("state")
    if type(flag) is int and flag == 1 and state == "timed_out":
        return "timeout"
    if type(flag) is int and flag == 0 and state == "no_timeout":
        return "no_timeout"
    return None


AGREES = {"release": "no_timeout", "timeout": "timeout"}


def disagreement(cycle: dict) -> list[str]:


    block = cycle.get("stage2_evidence") if isinstance(cycle, dict) else None
    box = ((block or {}).get("hold") or {}).get("ended_by") if isinstance(block, dict) else None
    if box not in AGREES:
        return []
    main = touch_read_ended(cycle)
    if main is None or main == AGREES[box]:
        return []
    flag = 1 if main == "timeout" else 0
    said = "timed out" if main == "timeout" else "did not time out"
    return [f"The box's hold gate log says the hold {HOLD_ENDED[box]}, but the touch read's B078 = {flag} says it "
            f"{said}. Both are kept; the chain follows the touch read. Check the pendant and the box."]


CSV_FIELDS = ("s2_hold_ended_by", "s2_hold_release_at", "s2_hold_release_c", "s2_hold_frames",
              "s2_hold_threshold_c", "s2_hold_script_sha", "s2_advance_at")


def csv_row(cycle: dict) -> dict:
    block = cycle.get("stage2_evidence") if isinstance(cycle, dict) else None
    if not isinstance(block, dict) or block.get("v") != FILED_V:
        return {key: None for key in CSV_FIELDS}
    hold, advance = block.get("hold") or {}, block.get("advance") or {}
    script = hold.get("script_sha256")
    return {"s2_hold_ended_by": hold.get("ended_by"), "s2_hold_release_at": hold.get("released_at"),
            "s2_hold_release_c": hold.get("release_max_c"), "s2_hold_frames": hold.get("frame_count"),
            "s2_hold_threshold_c": hold.get("threshold_c"),
            "s2_hold_script_sha": script[:12] if isinstance(script, str) else None,
            "s2_advance_at": advance.get("at")}
