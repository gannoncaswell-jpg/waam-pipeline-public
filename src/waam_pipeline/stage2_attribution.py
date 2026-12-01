from __future__ import annotations

import datetime as dt
import hashlib
import json
import threading

from . import cell_link, execution_evidence, runs, stage2, stage2_chain
from .accounts import exclusive_file_lock
from .job_archive import safe_read

KIND = "stage2"
UTILITY_JOBS = frozenset({"CLEAN_R1"})
CLOCK_SLACK = dt.timedelta(minutes=5)
MASTER_KIND = stage2_chain.MASTER_KIND
MASTER_SUFFIX = "_M"


def _moment(value) -> dt.datetime | None:
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, dt.datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(dt.timezone.utc)


def observed_names(observed) -> dict[str, dict]:


    names: dict[str, dict] = {}
    for row in observed or ():
        if not isinstance(row, dict) or not isinstance(row.get("job"), str) or not row.get("samples"):
            continue
        name = row["job"].upper()
        if name in UTILITY_JOBS:
            continue
        entry = names.setdefault(name, {"samples": 0, "arc_samples": 0, "first_at": None})
        entry["samples"] += int(row["samples"])
        entry["arc_samples"] += int(row.get("arc_samples") or 0)
        first = _moment(row.get("first_at"))
        if first is not None and (entry["first_at"] is None or first < entry["first_at"]):
            entry["first_at"] = first
    return names


def master_sends(sends) -> dict[str, list[dict]]:

    found: dict[str, list[dict]] = {}
    for send in sends or ():
        if isinstance(send, dict) and send.get("stage2") == {"kind": "master"} and isinstance(send.get("name"), str):
            found.setdefault(send["name"].upper(), []).append(send)
    return found


def _current_send(sends, workspace: str, run: str, name: str, started) -> tuple[dict | None, str | None]:


    mine = [send for send in sends if send.get("workspace") == workspace and send.get("run") == run
            and str(send.get("name", "")).upper() == name.upper()]
    if not mine:
        return None, (f"job {name}: Fred keeps no cell-link upload record for it, so its bytes on the "
                      "controller cannot be proven")
    good = [send for send in mine if send.get("state") == "uploaded"
            and ((send.get("result") or {}).get("readback_identical") is True
                 or cell_link.qualified_readback(send))]
    if started is not None and good:
        never = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
        timed = [send for send in good if (_moment(send.get("finished_at")) or never) <= started + CLOCK_SLACK]
        if not timed:
            return None, (f"job {name}: its verified upload finished after the job started in this "
                          "recording, so it cannot be the bytes that ran")
        good = timed
    return max(good or mine, key=lambda item: item.get("seq") or 0), None


def _send_proof(sends, workspace: str, run: str, name: str, kind: str, filed_sha: str,
                started=None) -> tuple[dict | None, str | None]:


    send, why = _current_send(sends, workspace, run, name, started)
    if why:
        return None, why
    result = send.get("result") or {}
    if send.get("stage2") != {"kind": kind}:
        return None, f"job {name}: it was not sent as a Stage 2 {kind} upload"


    qualified = kind == "cycle" and cell_link.qualified_readback(send)
    if (send.get("state") != "uploaded" or result.get("listed_after") is not True
            or not (result.get("readback_identical") is True or qualified)
            or not isinstance(result.get("readback_sha256"), str)):
        return None, (f"job {name}: its upload did not finish with an identical readback "
                      f"(state {send.get('state')}), so its bytes cannot be proven")
    if send.get("sha256") != filed_sha or (not qualified and result["readback_sha256"] != filed_sha):
        return None, (f"job {name}: Fred's filed copy (sha256 {filed_sha[:12]}) differs from the "
                      f"uploaded and read-back bytes (sha256 {str(result['readback_sha256'])[:12]})")
    return execution_evidence.stage2_capture(send, filed_sha), None


_BODIES: dict[tuple, tuple[str, bytes]] = {}
_BODIES_LOCK = threading.Lock()
_BODIES_KEPT = 256


def _read_hashed(path) -> tuple[str, bytes]:
    info = path.stat()
    key = (str(path), info.st_size, info.st_mtime_ns)
    with _BODIES_LOCK:
        cached = _BODIES.get(key)
    if cached is not None:
        return cached
    body = safe_read(path, runs.MAX_FILE_BYTES)
    value = (hashlib.sha256(body).hexdigest(), body)
    with _BODIES_LOCK:
        if len(_BODIES) >= _BODIES_KEPT:
            _BODIES.clear()
        _BODIES[key] = value
    return value


def _filed(saves, workspace: str, record: dict, name: str,
           sha256: str | None = None) -> tuple[bytes | None, str | None]:


    item = next((entry for entry in reversed(record.get("files") or []) if isinstance(entry, dict)
                 and entry.get("name") == name), None)
    if item is None or not isinstance(item.get("sha256"), str):
        return None, f"{name} is not in the run's file list"
    try:
        digest, body = _read_hashed(runs._folder(saves, workspace, record["run"]) / name)
    except (OSError, ValueError):
        return None, f"{name} could not be read from the run"
    if digest != item["sha256"] or (sha256 is not None and digest != sha256):
        return None, f"{name} no longer matches the sha256 the run recorded for it"
    return body, None


PROOF_DIR = "stage2-proofs"
SEGMENT_KEYS = ("job", "cycle", "sha256", "capture", "file")


def _proof_path(saves, key: str):
    return cell_link._root(saves) / PROOF_DIR / (hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:32] + ".json")


def load_proof(saves, key) -> dict | None:
    if not isinstance(key, str) or not key:
        return None
    try:
        value = json.loads(safe_read(_proof_path(saves, key), 1 << 20))
    except (OSError, ValueError):
        return None
    if (not isinstance(value, dict) or value.get("v") != 1 or value.get("key") != key
            or not isinstance(value.get("job_identity"), dict) or not isinstance(value.get("segments"), list)
            or not all(isinstance(item, dict) and all(name in item for name in SEGMENT_KEYS)
                       for item in value["segments"])):
        return None
    return value


def proven_jobs(proof: dict | None) -> frozenset:

    return frozenset(str(item["job"]).upper() for item in (proof or {}).get("segments") or ())


def save_proof(saves, key, answer: dict) -> None:


    if not isinstance(key, str) or not key or not answer["job_identity"].get("automatic"):
        return
    path = _proof_path(saves, key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(path.parent / ".proofs.lock"):
            existing = load_proof(saves, key)
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            if existing is None:
                if path.exists():
                    return
                value = {"v": 1, "key": key, "job": answer["job"], "job_identity": answer["job_identity"],
                         "segments": [{**{name: item[name] for name in SEGMENT_KEYS}, "proved_at": now}
                                      for item in answer["segments"]],
                         "proved_at": now}
            else:
                identity = existing["job_identity"]
                if any(identity.get(name) != answer["job_identity"].get(name)
                       for name in ("kind", "run", "workspace", "master")):
                    return
                have = proven_jobs(existing)
                added = [{**{name: item[name] for name in SEGMENT_KEYS}, "proved_at": now}
                         for item in answer["segments"] if str(item["job"]).upper() not in have]
                if not added:
                    return
                segments = existing["segments"] + added
                cycles = list(identity.get("cycles") or []) + [
                    {name: item[name] for name in ("job", "cycle", "sha256", "capture")} for item in added]
                jobs = sorted(set(identity.get("jobs") or []) | set(answer["job_identity"].get("jobs") or []),
                              key=lambda job: (job != identity.get("master"), job))
                value = {**existing, "job_identity": {**identity, "cycles": cycles, "jobs": jobs},
                         "segments": segments}
            runs._atomic(path, json.dumps(value, sort_keys=True).encode("utf-8"))
    except (OSError, ValueError, TimeoutError):
        pass


def _from_proof(saves, proof: dict, read_run) -> dict:

    identity = proof["job_identity"]
    try:
        record = read_run(identity["workspace"], identity["run"])
    except (OSError, ValueError, LookupError):
        record = None
    segments, reasons = [], []
    for item in proof["segments"]:
        body, why = (None, "the run cannot be read") if record is None else _filed(
            saves, identity["workspace"], record, item["file"], item["sha256"])
        if why:
            reasons.append(f"job {item['job']}: {why}")
            continue
        segments.append({**{name: item[name] for name in SEGMENT_KEYS}, "body": body})
    if reasons:

        return {"job": proof["job"], "segments": segments, "job_identity": {
            **identity, "reason": "Proven when linked, but now: " + "; ".join(reasons) + "."}}
    return {"job": proof["job"], "segments": segments, "job_identity": dict(identity)}


def _grow(saves, proof: dict, names: dict, pending, *, started, sends, read_run, snapshots, key) -> dict:


    answer = _from_proof(saves, proof, read_run)
    identity = answer["job_identity"]
    stale = identity.pop("reason", None)
    reasons = []
    try:
        record = read_run(identity["workspace"], identity["run"])
        plan = stage2_chain.plan(record)
    except (OSError, ValueError, LookupError):
        record = plan = None
    added = []
    if record is None or plan is None:
        reasons.append("jobs " + ", ".join(pending) + " cannot be proven: the run or its Stage 2 plan "
                       "cannot be read")
    else:
        if sends is None:
            try:
                sends = cell_link.jobs(saves)
            except (OSError, ValueError):
                sends = []
        planned = {stage2.cycle_job_name(plan["first"], number): number
                   for number in range(1, plan["count"] + 1)}
        by_job = _cycles_by_job(record)
        for job in sorted(pending, key=lambda value: (value not in planned, planned.get(value, 0), value)):
            if job not in planned:
                reasons.append(f"job {job} also ran in this recording, but it is not one of the run's planned "
                               "cycle jobs")
                continue
            found, why = _prove_cycle(saves, sends, identity["workspace"], identity["run"], record, by_job,
                                      job, planned[job], names[job].get("first_at") or started, snapshots)
            if why:
                reasons.append(why)
                continue
            added.append(found)
    if added:
        save_proof(saves, key, {"job": answer["job"], "segments": added, "job_identity": {
            **identity, "jobs": sorted(set(identity.get("jobs") or []) | set(names),
                                       key=lambda job: (job != identity.get("master"), job))}})
        grown = load_proof(saves, key)
        if grown is not None and proven_jobs(grown) >= {item["job"] for item in added}:
            answer = _from_proof(saves, grown, read_run)
            identity = answer["job_identity"]
            stale = identity.pop("reason", None)
        else:

            answer["segments"] += added
            identity["cycles"] = list(identity.get("cycles") or []) + [
                {name: item[name] for name in ("job", "cycle", "sha256", "capture")} for item in added]
    notes = [stale.rstrip(".")] if stale else []
    if reasons:
        notes.append("Not attributed from this recording: " + "; ".join(reasons))
    if notes:
        identity["reason"] = "; ".join(notes) + "."
    return answer


def _normalized(body: bytes) -> list[str]:
    from . import run_drafts
    return run_drafts._normalized(body)


def _in_time(record: dict, started: dt.datetime | None) -> bool:
    opened = _moment(record.get("started_at"))
    finished = _moment(record.get("finished_at"))
    if opened is None or started is None or (record.get("finished_at") is not None and finished is None):
        return False
    return opened <= started + CLOCK_SLACK and (finished is None or finished >= started - CLOCK_SLACK)


def _unlinked(names: dict, masters: dict, master: str, reason: str) -> dict:

    arc = any(entry["arc_samples"] for entry in names.values())
    jobs = sorted(names, key=lambda job: (job not in masters, job))
    return {"job": master, "segments": [], "job_identity": {
        "kind": KIND, "jobs": jobs, "source": "arc_samples" if arc else "samples", "automatic": False,
        "run": None, "workspace": None, "master": master, "cycles": [], "reason": reason}}


def resolve(saves, observed, *, started, sends=None, read_run=None, snapshots=None,
            archived=frozenset(), deleted=frozenset(), key=None) -> dict | None:


    names = observed_names(observed)

    if not any(name.endswith(MASTER_SUFFIX) for name in names):
        return None
    if read_run is None:
        from . import run_log_store

        def read_run(workspace, run):
            return run_log_store._read(saves, workspace, run)[0]
    proof = load_proof(saves, key)
    if proof is not None and proof["job_identity"].get("run") not in deleted:
        master = str(proof["job_identity"].get("master") or "").upper()
        pending = sorted(set(names) - {master} - proven_jobs(proof))
        if not pending:
            return _from_proof(saves, proof, read_run)
        return _grow(saves, proof, names, pending, started=_moment(started), sends=sends, read_run=read_run,
                     snapshots=snapshots, key=key)
    found = _resolve(saves, names, started=_moment(started), sends=sends, read_run=read_run,
                     snapshots=snapshots, archived=archived, deleted=deleted)
    if found is not None and found["job_identity"].get("kind") == KIND:
        save_proof(saves, key, found)
    return found


def _resolve(saves, names, *, started, sends, read_run, snapshots, archived, deleted) -> dict | None:
    if sends is None:
        try:
            sends = cell_link.jobs(saves)
        except (OSError, ValueError):
            sends = []
    masters = master_sends(sends)
    candidates, trashed = [], []
    for name in sorted(set(names) & set(masters)):
        for workspace, run in sorted({(send["workspace"], send["run"]) for send in masters[name]}):
            if run in deleted:

                trashed.append((name, run))
                continue
            try:
                record = read_run(workspace, run)
                plan = stage2_chain.plan(record)
                if plan is None or stage2.master_name(plan["base"]).upper() != name:
                    continue
            except (OSError, ValueError, LookupError):
                continue
            candidates.append((name, workspace, run, record, plan))
    if not candidates:
        if trashed:
            master, run = trashed[0]
            return _unlinked(names, masters, master, (
                f"{master} is the Stage 2 master of run {run}, which is in Trash or permanently deleted, "
                "so the recording is not linked to it"))
        return None
    timed = [item for item in candidates if _in_time(item[3], started) and item[2] not in archived]
    arc = any(entry["arc_samples"] for entry in names.values())
    source = "arc_samples" if arc else "samples"
    jobs = sorted(names, key=lambda job: (job not in masters, job))

    def answer(automatic, *, run=None, workspace=None, master=None, cycles=(), reason=None, segments=()):
        return {"job": master or jobs[0], "segments": list(segments), "job_identity": {
            "kind": KIND, "jobs": jobs, "source": source, "automatic": automatic, "run": run,
            "workspace": workspace, "master": master, "cycles": [dict(item) for item in cycles], "reason": reason}}

    fitting = []
    for name, workspace, run, record, plan in timed:
        planned = {stage2.cycle_job_name(plan["first"], number): number for number in range(1, plan["count"] + 1)}
        if set(names) - {name} <= set(planned):
            fitting.append((name, workspace, run, record, plan, planned))
    if not fitting:
        if not timed:
            master = candidates[0][0]
            return answer(False, master=master, reason=(
                f"{master} is a Stage 2 master, but no Stage 2 run that names it was open when this "
                "recording started"))

        return {"job": "Multiple jobs", "segments": [], "job_identity": {
            "kind": "multiple", "jobs": jobs, "source": source, "automatic": False,
            "stage2_master": timed[0][0]}}
    if len(fitting) > 1:
        return answer(False, master=fitting[0][0], reason=(
            "more than one open Stage 2 run names this master and these cycle numbers, so the recording "
            "is not assigned to either"))
    name, workspace, run, record, plan, planned = fitting[0]
    reasons, cycles, segments = [], [], []


    masters_filed = [entry for entry in record.get("files") or [] if isinstance(entry, dict)
                     and entry.get("kind") == MASTER_KIND and str(entry.get("name", "")).upper().endswith(".JBI")]
    current, why = _current_send(sends, workspace, run, name, started)
    master_file = None
    if current is not None:
        master_file = next((entry["name"] for entry in reversed(masters_filed)
                            if entry.get("sha256") == current.get("sha256")), None)
    if master_file is None and masters_filed:
        master_file = masters_filed[-1]["name"]
    if not masters_filed:
        reasons.append(f"job {name}: the run has no filed Stage 2 master")
    elif why:
        reasons.append(why)
    else:
        body, why = _filed(saves, workspace, record, master_file)
        if why is None:
            _capture, why = _send_proof(sends, workspace, run, name, "master",
                                        hashlib.sha256(body).hexdigest(), started)
        if why is None and any(_normalized(copy) != _normalized(body)
                               for copy in (snapshots or {}).get(f"JOB/{name}.JBI", ())):
            why = f"job {name}: the recording's own copy of it differs from the bytes Fred filed"
        if why:
            reasons.append(why)
    by_job = _cycles_by_job(record)
    for job in sorted(set(names) - {name}, key=lambda value: planned[value]):
        found, why = _prove_cycle(saves, sends, workspace, run, record, by_job, job, planned[job],
                                  names[job].get("first_at") or started, snapshots)
        if why:
            reasons.append(why)
            continue
        cycles.append({key: found[key] for key in ("job", "cycle", "sha256", "capture")})
        segments.append(found)
    if reasons:
        return answer(False, run=run, workspace=workspace, master=name, cycles=cycles,
                      reason="This Stage 2 master recording is not linked: " + "; ".join(reasons) + ".")
    return answer(True, run=run, workspace=workspace, master=name, cycles=cycles, segments=segments)


def _cycles_by_job(record: dict) -> dict:
    return {str(item.get("job") or "").upper(): item for item in record.get("cycles") or []
            if isinstance(item, dict) and type(item.get("cycle")) is int}


def _prove_cycle(saves, sends, workspace: str, run: str, record: dict, by_job: dict, job: str, number: int,
                 began, snapshots) -> tuple[dict | None, str | None]:


    cycle = by_job.get(job)
    if cycle is None or cycle.get("cycle") != number or not isinstance(cycle.get("file"), str):
        return None, f"job {job} ran, but the run has no filed cycle {number} for it"
    body, why = _filed(saves, workspace, record, cycle["file"])
    if why:
        return None, f"job {job}: {why}"
    digest = hashlib.sha256(body).hexdigest()
    capture, why = _send_proof(sends, workspace, run, job, "cycle", digest, began)
    if why:
        return None, why
    own = [copy for copy in (snapshots or {}).get(f"JOB/{job}.JBI", ()) if copy is not None]
    if any(_normalized(copy) != _normalized(body) for copy in own):
        return None, f"job {job}: the recording's own copy of it differs from the bytes Fred filed"
    return {"job": job, "cycle": number, "sha256": digest, "capture": capture, "file": cycle["file"],
            "body": body}, None


def public(identity: dict) -> dict:

    return {key: value for key, value in identity.items() if key != "segments"}
