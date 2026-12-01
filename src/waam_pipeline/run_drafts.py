from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import contextmanager
import datetime as dt
import difflib
import hashlib
import json
import math
from pathlib import Path
import re
import threading

from . import (cell_arc_log, cell_link, cell_thermal, execution_evidence, job_archive, run_log_store, runs,
               stage2_attribution, weld_evidence)
from . import passes as pass_tables
from .accounts import exclusive_file_lock
from .job_archive import safe_read

REGISTRY = "_run-drafts"
LOCK_FILE = ".lock"
SCHEMA = "waam-run-draft/1"
WINDOW_DAYS = 60

CLOCK_SLACK = dt.timedelta(minutes=5)
MAX_RECORD_BYTES = 1024 * 1024
MAX_HISTORY = 500
MAX_CSV_BYTES = 256 * 1024 * 1024
REASONS = {"dry-run": "Dry run", "test": "Test", "sense-only": "Sense only", "mistake": "Mistake", "other": "Other"}
LABELS = {
    "same-file": "Same file Fred exported",
    "same-job": "Same job (re-saved by the controller)",
    "changed": "Changed at the pendant since it was exported",
    "name-only": "Same job name as a Fred export (the cell kept no copy to compare)",
    "pendant": "Pendant job, not from Fred",
    "multiple-jobs": "Several jobs were observed; choose the run by hand",
    "unresolved-job": "The recording does not identify one job",
    "stage2": "Stage 2 master run: each cycle job's bytes proven by its identical upload readback",
    "stage2-unproven": "Stage 2 master run whose job bytes could not be proven, so it is not linked automatically",
}
DRAFT_RE = re.compile(rf"c-[0-9a-f]{{32}}|x-[0-9a-f]{{64}}|r-(?:{runs.RUN_RE.pattern})")
_EXPORT_LABELS = {
    "WELD-JOB": "Weld job", "CYCLE-JOB": "Cycle job", "STAGE2-MASTER": "Stage 2 master job", "PLATE-SENSE-JOB": "Plate sense job",
    "LAYER-TOUCH-JOB": "Layer touch job", "REINDEX-TOUCH-JOB": "Re-index touch job",
    "REINDEX-JOB": "Re-index job", "ROS2-JOB": "ROS 2 job", "GCODE": "G-code",
    "PLATE-CORNERS-VAR": "Plate corners import (VAR.DAT)",
    "PLATE-SENSE-VAR": "Plate sense import (VAR.DAT)",
    "LAYER-TOUCH-VAR": "Layer touch import (VAR.DAT)", "CYCLE-VAR": "Touch import (VAR.DAT)",
    "CONTROLLER-CND": "Condition file sent to the controller",
    "ATTACH": "Robot job",
}
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_RUN_KEY_RE = re.compile(r"[0-9a-f]{32}")
_MOVES = frozenset(("MOVJ", "MOVL", "MOVC", "MOVS", "SMOVL", "SMOVC", "IMOV"))
_DEFAULT_SCALES = {"volts": 0.1, "amps": 1.0, "wfs": 1.0}
_CHUNK = 500
_CACHE_MAX = 4096
_LOCK = threading.RLock()
_CACHE_LOCK = threading.Lock()

_DIGESTS: dict[str, str] = {}
_NAMES: dict[str, str] = {}
_DIFFS: dict[tuple[str, str], int] = {}

_SELECT_RUNS = ("SELECT id, run_key, job, main_job, coalesce(job_seen, job) AS job_seen, started_at, "
                "ended_at, end_reason, samples, arc_on_s, scales, summary, "
                "runlog_run_id, link_source FROM runs WHERE ")
_LINK_MANUAL = "UPDATE runs SET runlog_run_id = ?, link_source = 'manual' WHERE id = ?"
_LINK_AUTO = ("UPDATE runs SET runlog_run_id = ?, link_source = 'auto' "
              "WHERE id = ? AND (link_source IS NULL OR link_source = 'auto')")

_SELECT_RUN_FILES = ("SELECT run_id, phase, kind, path, sha256 FROM run_files "
                     "WHERE kind IN ('snapshot', 'manifest', 'csv') AND ")
_SELECT_FILES = "SELECT sha256, content FROM files WHERE "
_SELECT_MEANS = ("SELECT run_id, count(*) AS n, avg(fb_volts) AS volts, avg(fb_amps) AS amps, avg(fb_wfs) AS wfs "
                 "FROM samples WHERE arc_on = 1 AND ")
_SELECT_SAMPLES = "SELECT run_id, seq, t_s, job, line, arc_on, fb_volts, fb_amps, fb_wfs FROM samples WHERE "
_ARC_DATA = ("SELECT r.id, r.run_key, r.job, r.main_job, r.started_at, r.arc_on_s, "
             "count(*) AS arc_samples FROM runs AS r "
             "JOIN samples AS s ON s.run_id = r.id WHERE r.runlog_run_id = ? AND s.arc_on = 1 "
             "GROUP BY r.id, r.run_key, r.main_job, r.job, r.started_at, r.arc_on_s "
             "ORDER BY r.started_at, r.id")


class NotFound(FileNotFoundError):
    pass


class ActRefused(run_log_store.ManageRefused):
    pass


def _moment(value) -> dt.datetime | None:
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, dt.datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(dt.timezone.utc)


def _iso(value: dt.datetime | None) -> str | None:
    return None if value is None else value.isoformat(timespec="seconds")


def _remember(cache: dict, key, value):
    with _CACHE_LOCK:
        if len(cache) >= _CACHE_MAX:
            cache.clear()
        cache[key] = value
    return value


def _chunks(values: list) -> list[list]:
    return [values[index:index + _CHUNK] for index in range(0, len(values), _CHUNK)]


def _in(column_sql: str, count: int) -> str:
    return column_sql + " IN (" + ", ".join("?" * count) + ")"


def _json_value(value):

    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


NAME_ONLY_CAVEAT = execution_evidence.NAME_ONLY_CAVEAT
NAME_ONLY_MAX_OUTSIDE = 0.25


def _scale(scales, name: str) -> float:
    value = scales.get(name) if isinstance(scales, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1e6:
        return _DEFAULT_SCALES[name]
    return float(value)


_POSITION_VARIABLE = re.compile(r"(?:P|BP|EX)\d{5}=")
_NPOS = re.compile(r"(///NPOS \d+,\d+,\d+),\d+,\d+,\d+")
_DIS = re.compile(r"\bDIS=(\d+(?:\.\d+)?)\b")


def _normalized(body: bytes) -> list[str]:


    text = body.decode("latin-1").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in text.split("\n"):
        line = line.rstrip(" \t")
        if line.startswith("///DATE") or _POSITION_VARIABLE.match(line):
            continue
        npos = _NPOS.fullmatch(line)
        if npos:
            line = npos.group(1)
        lines.append(_DIS.sub(lambda found: f"DIS={float(found.group(1)):.1f}", line))
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _normal_digest(sha: str, body: bytes) -> str:
    cached = _DIGESTS.get(sha)
    if cached is None:
        cached = _remember(_DIGESTS, sha, hashlib.sha256("\n".join(_normalized(body)).encode("latin-1")).hexdigest())
    return cached


def _lines_differ(left: bytes, right: bytes) -> int:
    a, b = _normalized(left), _normalized(right)
    if len(a) + len(b) <= 4000:
        matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
        return sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal")

    left_count, right_count = Counter(a), Counter(b)
    return max(sum((left_count - right_count).values()), sum((right_count - left_count).values()))


def _job_name(body: bytes) -> str:
    for line in body[:4096].decode("latin-1").splitlines()[:16]:
        if line.startswith("//NAME "):
            return line[7:].strip().upper()
    return ""


def _name_key(job: str) -> str:

    return re.sub(r"[^A-Za-z0-9.-]+", "-", job)[:40].upper()


def pass_lines(body: bytes) -> list[dict]:


    lines = body.decode("latin-1").splitlines()
    first = next((index for index, line in enumerate(lines) if line.strip() == "NOP"), None)
    if first is None:
        return []
    blocks, step, current = [], 0, None
    for number, raw in enumerate(lines[first:]):
        word = raw.strip().split(" ", 1)[0]
        if word in _MOVES:
            step += 1
            if current is not None:
                current["steps"].append(step)
        elif word == "ARCON":
            current = {"line_from": number, "steps": []}
        elif word == "ARCOF" and current is not None:
            blocks.append({"line_from": current["line_from"], "line_to": number,
                           "first_step": current["steps"][0] if current["steps"] else None,
                           "last_step": current["steps"][-1] if current["steps"] else None})
            current = None
        elif word == "END":
            break
    return blocks


def _records(root: Path) -> list[dict]:

    with run_log_store._CATALOG_LOCK, run_log_store._database(root) as connection:
        run_log_store._refresh(connection, root)
        rows = connection.execute("SELECT source_json FROM runs").fetchall()
    return [json.loads(row["source_json"]) for row in rows]


def _workspaces(root: Path) -> list[str]:
    root = Path(root).absolute()
    runs._no_links(root)
    if not root.is_dir():
        return []
    return sorted(path.name for path in root.iterdir() if runs.WORKSPACE_RE.fullmatch(path.name)
                  and not path.name.startswith(("guest-", "library-")) and path.is_dir())


def _archived(root: Path) -> list[dict]:
    found = []
    for workspace in _workspaces(root):
        base = Path(root).absolute() / workspace / ".artifacts" / "jbi"
        try:
            runs._no_links(base)
            bundles = sorted(base.iterdir()) if base.is_dir() else []
        except (OSError, ValueError):
            continue
        for bundle in bundles:
            if not _SHA_RE.fullmatch(bundle.name):
                continue
            try:
                meta = json.loads(safe_read(bundle / "metadata.json", 16384))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict) or meta.get("kind") != "jbi" or meta.get("sha256") != bundle.name:
                continue
            at = _moment(meta.get("created_at"))
            if at is None:
                continue
            name = meta.get("name") if isinstance(meta.get("name"), str) else ""
            name = name.strip().upper()
            found.append({"sha256": bundle.name, "workspace": workspace, "at": at,
                          "name": (name[:-4] if name.endswith(".JBI") else name)[:64],
                          "path": bundle / "job.JBI"})
    return found


def _filed(records: list[dict]) -> list[dict]:

    found = []
    for record in records:
        run_id, files = record.get("run"), record.get("files")
        if not isinstance(run_id, str) or not isinstance(files, list):
            continue
        names = {item.get("name") for item in files if isinstance(item, dict)}
        for item in files:
            if not isinstance(item, dict):
                continue
            name, kind, sha = item.get("name"), item.get("kind"), item.get("sha256")
            if not (isinstance(name, str) and isinstance(kind, str) and isinstance(sha, str)
                    and name.upper().endswith(".JBI") and _SHA_RE.fullmatch(sha)
                    and (kind == "ATTACH" or kind.endswith("-JOB"))):
                continue
            at = _moment(item.get("added_at"))
            if at is None:
                continue
            stem = name[:-4]
            parts = stem[len(run_id) + 1:].split("_", 2) if stem.startswith(run_id + "_") else []
            found.append({"sha256": sha, "workspace": record.get("workspace"), "run": run_id, "file": name,
                          "kind": kind, "at": at, "key": parts[2].upper() if len(parts) == 3 else "",
                          "passes": f"{stem}.passes.json" if f"{stem}.passes.json" in names else None,
                          "operator": str(record.get("operator") or "").strip().casefold()})
    return found


def _sends(root: Path) -> list[dict]:
    try:
        jobs = cell_link.jobs(root)
    except (OSError, ValueError):
        return []
    found = []
    for job in jobs:
        at = _moment(job.get("created"))
        if at is not None:
            found.append({"sha256": job["sha256"], "name": job["name"].upper(), "at": at, "state": job["state"],
                          "by": job["by"].strip().casefold(), "workspace": job["workspace"], "run": job["run"]})
    return found


def _owner_map(owners, records: list[dict], sends: list[dict]) -> dict[str, set[str]]:


    result: dict[str, set[str]] = {}
    for workspace, emails in (owners or {}).items():
        result.setdefault(workspace, set()).update(
            email.strip().casefold() for email in emails if isinstance(email, str) and email.strip())
    for record in records:
        if isinstance(record.get("workspace"), str) and isinstance(record.get("operator"), str):
            result.setdefault(record["workspace"], set()).add(record["operator"].strip().casefold())
    for send in sends:
        result.setdefault(send["workspace"], set()).add(send["by"])
    return result


def _export_body(root: Path, export: dict) -> bytes | None:

    paths = [(item["path"], job_archive.MAX_FILE_BYTES) for item in export["archived"]]
    for item in export["filed"]:
        try:
            paths.append((runs._folder(root, item["workspace"], item["run"]) / item["file"], runs.MAX_FILE_BYTES))
        except ValueError:
            continue
    for path, limit in paths:
        try:
            body = safe_read(path, limit)
        except (OSError, ValueError):
            continue
        if hashlib.sha256(body).hexdigest() == export["sha256"]:
            return body
    return None


def _export_digest(root: Path, export: dict) -> str | None:
    cached = _DIGESTS.get(export["sha256"])
    if cached is not None:
        return cached
    body = _export_body(root, export)
    return None if body is None else _normal_digest(export["sha256"], body)


def _filed_name(root: Path, export: dict) -> str:
    cached = _NAMES.get(export["sha256"])
    if cached is None:
        body = _export_body(root, export)
        if body is None:
            return ""
        cached = _remember(_NAMES, export["sha256"], _job_name(body))
    return cached


def _registry(root: Path) -> Path:
    path = Path(root).absolute() / REGISTRY
    runs._no_links(path)
    return path


@contextmanager
def _registry_lock(root: Path):

    with _LOCK:
        registry = _registry(root)
        registry.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive_file_lock(registry / LOCK_FILE, timeout=15.0):
            yield registry


def _draft_id(value) -> str:
    if not isinstance(value, str) or not DRAFT_RE.fullmatch(value):
        raise ValueError("Choose a draft from the Drafts page.")
    if value.startswith("r-"):
        runs._run_id(value[2:])
    return value


def _load(path: Path, draft_id: str) -> dict:
    try:
        value = json.loads(safe_read(path, MAX_RECORD_BYTES))
    except ValueError:
        value = None
    if (not isinstance(value, dict) or value.get("schema") != SCHEMA or value.get("draft") != draft_id
            or not isinstance(value.get("history"), list)
            or any(value.get(key) is not None and not isinstance(value[key], dict) for key in ("dismissed", "filed"))):
        raise ValueError(f"draft record {draft_id} is unreadable; it was left as it is")
    return value


def _registry_records(root: Path) -> dict[str, dict]:
    registry = _registry(root)
    if not registry.is_dir():
        return {}
    found = {}
    for path in registry.iterdir():
        if path.suffix == ".json" and DRAFT_RE.fullmatch(path.stem):
            try:
                _draft_id(path.stem)
                found[path.stem] = _load(path, path.stem)
            except (OSError, ValueError):
                continue
    return found


def archived_runs(root: Path) -> frozenset[str]:

    return frozenset(draft_id[2:] for draft_id, record in _registry_records(root).items()
                     if draft_id.startswith("r-") and record.get("dismissed"))


def _decide(root: Path, draft_id: str, change: dict, **fields) -> dict:

    with _registry_lock(root) as registry:
        path = registry / f"{_draft_id(draft_id)}.json"
        record = (_load(path, draft_id) if path.exists() else
                  {"schema": SCHEMA, "draft": draft_id, "dismissed": None, "filed": None, "history": []})
        if len(record["history"]) >= MAX_HISTORY:
            raise ValueError("This draft has too many recorded changes to add another.")
        record.update(fields)
        record["history"].append(change)
        body = runs._json(record)
        if len(body) > MAX_RECORD_BYTES:
            raise ValueError("This draft's record is full.")
        runs._atomic(path, body)
        return record


def _cell_run(row) -> dict:
    start_job = str(row["job"])
    job = str(cell_arc_log.effective_job(start_job, row["main_job"]))
    summary = _json_value(row["summary"]) or {}
    return {"id": row["id"], "run_key": row["run_key"], "job": job, "start_job": start_job,
            "sample_period_s": weld_evidence.cadence(summary.get("sample_period_s")),
            "csv_complete": summary.get("csv_incomplete") is False,
            "started": _moment(row["started_at"]),
            "ended": _moment(row["ended_at"]), "end_reason": row["end_reason"], "samples": row["samples"],
            "arc_on_s": float(row["arc_on_s"]), "scales": _json_value(row["scales"]),
            "runlog_run_id": row["runlog_run_id"], "link_source": row["link_source"],
            "job_seen": str(row["job_seen"]), "main_job": row["main_job"],
            "snapshots": {"start": {}, "end": {}}, "manifests": set(), "csv": []}


def _load_cell(connection, *, since: dt.datetime, keys: list[str], linked_to=()) -> dict[str, dict]:
    rows = list(connection.execute(_SELECT_RUNS + "started_at >= ?", (since.isoformat(timespec="milliseconds"),)))
    linked = [linked_to] if isinstance(linked_to, str) else list(linked_to or ())
    for chunk in _chunks(sorted(set(linked))):
        rows += connection.execute(_SELECT_RUNS + _in("runlog_run_id", len(chunk)), tuple(chunk)).fetchall()
    for chunk in _chunks(keys):
        rows += connection.execute(_SELECT_RUNS + _in("run_key", len(chunk)), tuple(chunk)).fetchall()
    cell = {}
    for row in rows:
        run = _cell_run(row)
        if run["started"] is not None:
            cell[run["run_key"]] = run
    by_id = {run["id"]: run for run in cell.values()}
    for chunk in _chunks(sorted(by_id)):
        for row in connection.execute(_SELECT_RUN_FILES + _in("run_id", len(chunk)), tuple(chunk)):
            run = by_id[row["run_id"]]
            if row["kind"] == "snapshot" and row["phase"] in ("start", "end"):
                run["snapshots"][row["phase"]][row["path"]] = row["sha256"]
            elif row["kind"] == "manifest":
                run["manifests"].add(row["phase"])
            elif row["kind"] == "csv":
                run["csv"].append(row["path"])
    observed = cell_arc_log.recording_job_observations(connection, by_id)
    for run in cell.values():
        run["observed_jobs"] = observed.get(run["id"], [])
        run.update(cell_arc_log.resolve_recording_job(
            run["start_job"], run["main_job"], observed.get(run["id"], [])))
        wanted = "JOB/" + run["job"].upper() + ".JBI"
        run["job_snapshot_phases"] = [phase for phase in ("start", "end")
                                      if any(path.upper() == wanted for path in run["snapshots"][phase])]

        phases = ("start", "end") if run["job"].upper() != run["start_job"].upper() else ("start",)
        run["job_sha"] = next(
            (sha for phase in phases for path, sha in run["snapshots"][phase].items()
             if path.upper() == wanted),
            None,
        )
        run["job_capture"] = ({"source": "run-snapshot", "path": wanted, "sha256": run["job_sha"],
                               "phases": run["job_snapshot_phases"]} if run["job_sha"] else None)
    watched = cell_arc_log.controller_job_captures(
        connection, [run for run in cell.values() if not run["job_snapshot_phases"]])
    for row_id, evidence in watched.items():
        run = by_id[row_id]
        run["job_capture"] = evidence["capture"]
        run["job_sha"] = evidence["capture"]["sha256"]
        run["_job_capture_body"] = evidence["body"]
    summaries = cell_thermal.run_summaries(connection, by_id)
    for run in cell.values():
        run["thermal"] = summaries.get(run["id"])
    return cell


def _stage2(root: Path, connection, cell: dict, archived=frozenset(), deleted=frozenset()) -> None:


    if not any(name.endswith(stage2_attribution.MASTER_SUFFIX) for run in cell.values()
               for name in stage2_attribution.observed_names(run.get("observed_jobs"))):
        return
    sends = masters = None
    for run in cell.values():
        names = stage2_attribution.observed_names(run.get("observed_jobs"))
        if run["runlog_run_id"] in deleted or not any(name.endswith(stage2_attribution.MASTER_SUFFIX)
                                                       for name in names):
            continue
        proof = stage2_attribution.load_proof(root, run.get("run_key"))


        proven = (proof is not None and proof["job_identity"].get("run") not in deleted
                  and not (set(names) - {str(proof["job_identity"].get("master") or "").upper()}
                           - stage2_attribution.proven_jobs(proof)))
        if not proven:

            if sends is None:
                try:
                    sends = cell_link.jobs(root)
                except (OSError, ValueError):
                    sends = []
                masters = stage2_attribution.master_sends(sends)
            if not set(names) & set(masters):
                continue
        wanted = {path: sha for phase in ("start", "end") for path, sha in run["snapshots"][phase].items()
                  if path.upper().startswith("JOB/")}
        bodies = _contents(connection, list(wanted.values()))
        snapshots: dict[str, list[bytes]] = {}
        for path, sha in wanted.items():
            if sha in bodies:
                snapshots.setdefault(path.upper(), []).append(bodies[sha])
        found = stage2_attribution.resolve(root, run["observed_jobs"], started=run["started"], sends=sends,
                                           snapshots=snapshots, archived=archived, deleted=deleted,
                                           key=run.get("run_key"))
        if found is None:
            continue
        run["job"], run["job_identity"] = found["job"], found["job_identity"]
        run["_stage2_segments"] = found["segments"]
        if found["job_identity"]["kind"] == stage2_attribution.KIND:


            run["job_sha"] = None
            run["job_snapshot_phases"] = []
            run["job_capture"] = {"source": execution_evidence.STAGE2_UPLOAD,
                                  "jobs": [item["job"] for item in found["job_identity"]["cycles"]]}
            run.pop("_job_capture_body", None)


def _contents(connection, shas) -> dict[str, bytes]:
    found = {}
    for chunk in _chunks(sorted(set(shas))):
        for row in connection.execute(_SELECT_FILES + _in("sha256", len(chunk)), tuple(chunk)):
            found[row["sha256"]] = bytes(row["content"])
    return found


def _changed(run: dict) -> list[str]:


    if not {"start", "end"} <= run["manifests"]:
        return []
    start, end = run["snapshots"]["start"], run["snapshots"]["end"]
    return sorted(path for path in set(start) & set(end) if start[path] != end[path])


def _latest(candidates: list[tuple], before: dt.datetime) -> tuple:
    earlier = [item for item in candidates if item[0] <= before]
    return max(earlier or candidates)


def _names(root: Path, cell: dict, exports: dict) -> dict[str, list[tuple[dt.datetime, str]]]:

    jobs = {run["job"].upper() for run in cell.values() if run["job_sha"] not in exports}
    found: dict[str, list] = {}
    if not jobs:
        return found
    keys = {_name_key(job): job for job in jobs}
    for sha, export in exports.items():
        for item in export["archived"]:
            if item["name"] in jobs:
                found.setdefault(item["name"], []).append((item["at"], sha))
        for item in export["sends"]:
            if item["name"] in jobs:
                found.setdefault(item["name"], []).append((item["at"], sha))

        if any(key in item["key"] for item in export["filed"] for key in keys):
            name = _filed_name(root, export)
            if name in jobs:
                found.setdefault(name, []).extend((item["at"], sha) for item in export["filed"])
    return found


def _match(root: Path, run: dict, exports: dict, names: dict, contents: dict) -> dict:
    if run["job_identity"]["kind"] == stage2_attribution.KIND:
        rule = "stage2" if run["job_identity"]["automatic"] else "stage2-unproven"
        return {"rule": rule, "sha256": None, "lines_differ": None}
    if not run["job_identity"]["automatic"]:
        rule = "multiple-jobs" if run["job_identity"]["kind"] == "multiple" else "unresolved-job"
        return {"rule": rule, "sha256": None, "lines_differ": None}
    job_sha = run["job_sha"]
    if job_sha and job_sha in exports:
        run["matching_export_shas"] = [job_sha]
        return {"rule": "same-file", "sha256": job_sha, "lines_differ": None}
    candidates = names.get(run["job"].upper(), [])
    body = contents.get(job_sha) if job_sha else None
    if body is not None and candidates:
        digest = _normal_digest(job_sha, body)
        same = [item for item in candidates if _export_digest(root, exports[item[1]]) == digest]
        if same:
            run["matching_export_shas"] = sorted({sha for _at, sha in same})
            return {"rule": "same-job", "sha256": _latest(same, run["started"])[1], "lines_differ": None}
    earlier = [item for item in candidates if item[0] <= run["started"]]
    if not earlier:
        return {"rule": "pendant", "sha256": None, "lines_differ": None}
    run["matching_export_shas"] = sorted({sha for _at, sha in earlier})
    sha = max(earlier)[1]
    if body is None:
        return {"rule": "name-only", "sha256": sha, "lines_differ": None}
    differ = _DIFFS.get((job_sha, sha))
    if differ is None:
        other = _export_body(root, exports[sha])
        differ = None if other is None else _remember(_DIFFS, (job_sha, sha), _lines_differ(other, body))
    return {"rule": "changed", "sha256": sha, "lines_differ": differ}


def _auto_target(run: dict, exports: dict, records: dict[str, dict], archived=frozenset(),
                 deleted=frozenset()) -> str | None:


    if not run["job_identity"]["automatic"]:
        return None
    if run["job_identity"]["kind"] == stage2_attribution.KIND:


        target = run["job_identity"]["run"]
        return target if target not in archived and target not in deleted else None
    sha = run["match"]["sha256"]
    started = run["started"]
    candidates = []
    filings = [item for candidate in run.get("matching_export_shas", [sha]) if candidate
               for item in exports[candidate]["filed"]]
    for item in filings:

        if item["run"] in archived or item["run"] in deleted:
            continue
        record = records.get(item["run"]) or {}
        opened = _moment(record.get("started_at"))
        finished = _moment(record.get("finished_at"))
        if (record.get("workspace") != item["workspace"] or opened is None or opened > started + CLOCK_SLACK
                or (record.get("finished_at") is not None and finished is None)):
            continue
        if item["at"] <= started + CLOCK_SLACK and (finished is None or finished >= started - CLOCK_SLACK):
            candidates.append(item)


    targets = {(item["workspace"], item["run"]) for item in candidates}
    return next(iter(targets))[1] if len(targets) == 1 else None


def _sync(connection, cell: dict, exports: dict, manual: dict[str, str], records: dict[str, dict],
          archived=frozenset(), dismissed=frozenset(), deleted=frozenset()) -> None:


    changes = []
    for run in cell.values():


        if run["runlog_run_id"] in deleted:
            continue
        target = manual.get(run["run_key"])
        if target:
            if (run["runlog_run_id"], run["link_source"]) != (target, "manual"):
                changes.append(("manual", target, run))
            continue
        if run["link_source"] == "manual":
            continue
        if run["run_key"] in dismissed:
            continue
        target = _auto_target(run, exports, records, archived, deleted)
        if target and target != run["runlog_run_id"]:
            changes.append(("auto", target, run))
    if not changes:
        return
    with connection:
        for source, target, run in changes:
            connection.execute(_LINK_MANUAL if source == "manual" else _LINK_AUTO, (target, run["id"]))
    for source, target, run in changes:
        run.update(runlog_run_id=target, link_source=source)


def _state(root: Path, owners=None, now=None, *, linked_to: str | None = None) -> dict:

    from . import run_trash
    deleted = {item["run"] for item in run_trash.entries(root) if item["state"] != "restored"}
    moment = runs._now(now).astimezone(dt.timezone.utc)
    since = moment - dt.timedelta(days=WINDOW_DAYS)
    records = _records(root)
    sends = _sends(root)
    exports: dict[str, dict] = {}
    for kind, items in (("archived", _archived(root)), ("filed", _filed(records)), ("sends", sends)):
        for item in items:
            exports.setdefault(item["sha256"], {"sha256": item["sha256"], "archived": [], "filed": [],
                                                "sends": []})[kind].append(item)
    registry = _registry_records(root)
    archived = {draft_id[2:] for draft_id, entry in registry.items()
                if draft_id.startswith("r-") and entry.get("dismissed")}
    dismissed = {draft_id[2:] for draft_id, entry in registry.items()
                 if draft_id.startswith("c-") and entry.get("dismissed")}
    manual = {}
    for entry in registry.values():
        filed = entry.get("filed") or {}
        if isinstance(filed.get("run_key"), str) and isinstance(filed.get("run"), str):
            manual[filed["run_key"]] = filed["run"]
    by_run = {record["run"]: record for record in records if isinstance(record.get("run"), str)}
    linked_runs = [record["run"] for record in records if _open_auto(root, record)]
    if linked_to:
        linked_runs.append(linked_to)
    with cell_arc_log._database(root) as connection:
        cell = _load_cell(connection, since=since, keys=sorted(manual), linked_to=linked_runs)
        _stage2(root, connection, cell, archived, deleted)
        names = _names(root, cell, exports)
        contents = _contents(connection, [run["job_sha"] for run in cell.values()
                                          if run["job_sha"] and run["job_sha"] not in exports
                                          and "_job_capture_body" not in run])
        contents.update({run["job_sha"]: run["_job_capture_body"] for run in cell.values()
                         if "_job_capture_body" in run})
        for run in cell.values():
            run["match"] = _match(root, run, exports, names, contents)
        _sync(connection, cell, exports, manual, by_run, archived, dismissed, deleted)
    return {"root": Path(root), "now": moment, "since": since, "exports": exports, "cell": cell, "registry": registry,
            "records": by_run, "owners": _owner_map(owners, records, sends)}


def _open_auto(root: Path, record: dict) -> bool:
    if record.get("auto") is not True or record.get("status") != "open":
        return False
    try:
        runs._workspace(record.get("workspace"))
        runs._run_id(record.get("run"))
        return not runs._sealed(root, record["workspace"], record)
    except (OSError, ValueError):
        return False


def _export_label(kind: str) -> str:
    if kind in _EXPORT_LABELS:
        return _EXPORT_LABELS[kind]
    if kind.endswith("-JOB"):
        return kind[:-4].replace("-", " ").title() + " job"
    return kind[:-4].replace("-", " ").title() + " import (VAR.DAT)"


def _run_exports(record: dict) -> list[dict]:
    found = []
    for item in record.get("files") or []:
        if not isinstance(item, dict):
            continue
        kind, name, at = item.get("kind"), item.get("name"), _moment(item.get("added_at"))
        upper = name.upper() if isinstance(name, str) else ""
        relevant = (isinstance(kind, str) and
                    ((kind.endswith("-JOB") and upper.endswith(".JBI"))
                     or (kind == "ROS2-JOB" and upper.endswith(".JSON"))
                     or (kind.endswith("-VAR") and upper.endswith((".DAT", ".JSON")))
                     or (kind == "GCODE" and upper.endswith(".GCODE"))
                     or (kind == "ATTACH" and upper.endswith(".JBI"))))
        if relevant and isinstance(name, str) and at is not None:
            found.append({"name": name, "kind": kind, "label": _export_label(kind), "at": _iso(at), "_at": at})
    found.sort(key=lambda item: (item["_at"], item["name"]))
    for item in found:
        item.pop("_at")
    return found


def _run_cell(run: dict) -> dict:
    rule = (run.get("match") or {}).get("rule")
    return {"run_key": run["run_key"], "job": run["job"], "start_job": run["start_job"],
            "job_identity": run["job_identity"], "job_capture": run["job_capture"],
            "started_at": _iso(run["started"]),
            "ended_at": _iso(run["ended"]), "end_reason": run["end_reason"], "arc_on_s": run["arc_on_s"],
            "samples": run["samples"], "link": run["link_source"], "match": LABELS.get(rule, rule),
            "arc_data": run["arc_on_s"] > 0 and run["samples"] > 0,
            "thermal": ({key: run["thermal"].get(key) for key in ("peak_c", "peak_range", "cooling")}
                        if run.get("thermal") is not None else None)}


def _run_draft(state: dict, record: dict) -> dict:
    from . import run_presentation
    record = run_presentation.decorate(state["root"], record)
    linked = sorted((run for run in state["cell"].values() if run["runlog_run_id"] == record["run"]),
                    key=lambda run: (run["started"], run["run_key"]))
    exports = _run_exports(record)
    moments = [_moment(record.get("started_at"))]
    moments.extend(_moment(item.get("added_at")) for item in record.get("files") or [] if isinstance(item, dict))
    for key in ("audit", "temperatures", "layer_log", "notes"):
        moments.extend(_moment(item.get("at")) for item in record.get(key) or [] if isinstance(item, dict))
    moments.extend(value for run in linked for value in (run["started"], run["ended"]))
    moments = [value for value in moments if value is not None]
    operator = str(record.get("operator") or "").strip().casefold()
    return {
        "id": "r-" + record["run"], "kind": "run", "job": record.get("job") or record.get("name") or record["run"],
        "run_key": None, "export_sha256": None, "exported": None, "sent": None, "ran": None, "match": None,
        "changed_during": [], "at": _iso(max(moments)) if moments else None,
        "run": {key: record.get(key) for key in
                ("run", "name", "job", "workspace", "operator", "owner_display", "description", "started_at")},
        "exports": exports, "cell_runs": [_run_cell(run) for run in linked], "exported_by": record.get("operator"),
        "_exporters": {operator} if operator else set(), "_owner_label": run_presentation.owner(record),
        "_export": None, "_run": None, "_record": record,
    }


def _exporters(export: dict, owners: dict[str, set[str]]) -> tuple[set[str], str | None]:

    emails, shown = set(), None
    for item in sorted(export["archived"], key=lambda entry: entry["at"]):
        names = sorted(owners.get(item["workspace"], ()))
        emails.update(names)
        shown = shown or (names[0] if names else None)
    for item in sorted(export["filed"], key=lambda entry: entry["at"]):
        names = sorted(owners.get(item["workspace"], ()))
        emails.update(names)
        shown = shown or (names[0] if names else None)
    emails.update(send["by"] for send in export["sends"])
    return emails, shown


def _first_export(export: dict) -> dt.datetime:
    return min(item["at"] for item in export["archived"] + export["filed"] + export["sends"])


def _draft(state: dict, draft_id: str, export: dict | None, run: dict | None) -> dict:
    owners = state["owners"]
    emails, shown = _exporters(export, owners) if export else (set(), None)
    job = run["job"] if run else (export["archived"][0]["name"] if export["archived"] else "")
    sends = sorted((item for item in (export["sends"] if export else [])
                    if run is None or item["at"] <= run["started"]), key=lambda item: item["at"])
    exported = None
    if export and (export["archived"] or export["filed"]):
        exported = {"at": _iso(min(item["at"] for item in export["archived"] + export["filed"])), "by": shown}
    match = None
    if run:
        rule = run["match"]["rule"]
        match = {"rule": rule, "label": LABELS[rule], "lines_differ": run["match"]["lines_differ"]}
        if run["job_identity"].get("reason"):
            match["reason"] = run["job_identity"]["reason"]
    result = {
        "id": draft_id, "kind": "cell" if run else "export", "job": job,
        "start_job": run["start_job"] if run else None,
        "job_identity": run["job_identity"] if run else None,
        "job_capture": run["job_capture"] if run else None,
        "job_seen": run["job_seen"] if run else None, "run_key": run["run_key"] if run else None,
        "export_sha256": export["sha256"] if export else None,
        "exported": exported,
        "sent": {"at": _iso(sends[-1]["at"]), "by": sends[-1]["by"], "state": sends[-1]["state"]} if sends else None,
        "ran": {"started_at": _iso(run["started"]), "ended_at": _iso(run["ended"]), "end_reason": run["end_reason"],
                "arc_on_s": run["arc_on_s"], "samples": run["samples"]} if run else None,
        "thermal": ({"peak_c": run["thermal"]["peak_c"], "peak_range": run["thermal"]["peak_range"],
                     "cooling": run["thermal"]["cooling"]}
                    if run and run.get("thermal") is not None else None),
        "match": match, "changed_during": _changed(run) if run else [],
        "at": _iso(run["started"] if run else _first_export(export)),
        "_exporters": emails, "_owner_label": shown, "_export": export, "_run": run,
    }
    if (run is not None and export is None and run["job_identity"]["automatic"]
            and run["job_identity"]["kind"] != stage2_attribution.KIND):
        try:
            result["start_run"] = {"name": runs.job_key(run["job"])}
        except ValueError:
            pass
    return result


def _drafts(state: dict) -> dict[str, dict]:


    drafts, matched = {}, set()
    for record in state["records"].values():


        if _open_auto(state["root"], record) and not runs._bound(state["root"], record["workspace"], record["run"]):
            drafts["r-" + record["run"]] = _run_draft(state, record)
    for run in state["cell"].values():
        sha = run["match"]["sha256"]
        if sha:
            matched.add(sha)
        if run["started"] >= state["since"] and run["runlog_run_id"] is None:
            drafts["c-" + run["run_key"]] = _draft(state, "c-" + run["run_key"],
                                                   state["exports"][sha] if sha else None, run)
    for sha, export in state["exports"].items():
        if export["filed"] or not export["archived"] or sha in matched:
            continue
        if min(item["at"] for item in export["archived"]) >= state["since"]:
            drafts["x-" + sha] = _draft(state, "x-" + sha, export, None)
    return drafts


def _may_act(draft: dict, actor: str, admin: bool) -> bool:
    if draft["kind"] == "run":
        return admin or actor in draft["_exporters"]

    return draft["_export"] is None or admin or actor in draft["_exporters"]


def _public(draft: dict, actor: str, admin: bool, registry: dict) -> dict:
    result = {key: value for key, value in draft.items() if not key.startswith("_")}
    label = draft["_owner_label"]
    result["can_act"] = _may_act(draft, actor, admin)
    result["who_can_act"] = ((f"the run owner ({label}) or an admin" if label else "an admin")
                             if draft["kind"] == "run" else
                             "anyone signed in" if draft["_export"] is None else
                             f"the exporter ({label}) or an admin" if label else "an admin")
    result["mine"] = actor in draft["_exporters"]
    dismissed = (registry.get(draft["id"]) or {}).get("dismissed")
    result["dismissed"] = None if not dismissed else {
        "reason": dismissed.get("reason"), "label": REASONS.get(dismissed.get("reason"), "Other"),
        "text": dismissed.get("text") or "", "by": dismissed.get("by"), "at": dismissed.get("at")}
    return result


def _with_actor(owners, workspace: str | None, actor: str) -> dict:
    merged = {key: set(value) for key, value in (owners or {}).items()}
    if workspace:
        merged.setdefault(workspace, set()).add(actor)
    return merged


def list_drafts(root: Path, actor: str, *, admin=False, owners=None, workspace=None, now=None) -> dict:

    actor = run_log_store._actor(actor)
    state = _state(root, _with_actor(owners, workspace, actor), now)
    shown = [_public(draft, actor, admin, state["registry"]) for draft in _drafts(state).values()]
    shown.sort(key=lambda draft: (draft["at"] or "", draft["id"]), reverse=True)
    open_drafts = [draft for draft in shown if draft["dismissed"] is None]
    return {"drafts": open_drafts, "dismissed": [draft for draft in shown if draft["dismissed"] is not None],
            "count": len(open_drafts), "window_days": WINDOW_DAYS}


def _find(state: dict, draft_id: str) -> dict:
    draft = _drafts(state).get(_draft_id(draft_id))
    if draft is None:
        raise NotFound("draft not found")
    return draft


def get_draft(root: Path, actor: str, draft_id: str, *, admin=False, owners=None, workspace=None, now=None) -> dict:
    actor = run_log_store._actor(actor)
    _draft_id(draft_id)
    state = _state(root, _with_actor(owners, workspace, actor), now)
    return _public(_find(state, draft_id), actor, admin, state["registry"])


def _require(draft: dict, actor: str, admin: bool) -> None:
    if not _may_act(draft, actor, admin):
        label = draft["_owner_label"]
        if draft["kind"] == "run":
            raise ActRefused(f"Only the run owner ({label}) or an admin can act on this run." if label
                             else "Only an admin can act on this run: its owner is unknown.")
        raise ActRefused(f"Only the exporter ({label}) or an admin can file or dismiss this draft." if label
                         else "Only an admin can file or dismiss this draft: its exporter is unknown.")


@contextmanager
def _decision_lock(root: Path, draft: dict):
    if draft["kind"] == "run":
        with runs._lock(draft["_record"]["workspace"], root):
            yield
    else:
        yield


def _text(value) -> str:
    if value is None:
        return ""
    value = runs._text(value, "reason text", 200).strip()
    if any(ord(character) < 32 for character in value):
        raise ValueError("Write the reason on one line.")
    return value


def dismiss(root: Path, actor: str, draft_id: str, *, reason, text=None, admin=False, owners=None, workspace=None,
            now=None) -> dict:

    actor = run_log_store._actor(actor)
    _draft_id(draft_id)
    if reason not in REASONS:
        raise ValueError("Choose why it isn't a real run.")
    text = _text(text)
    if reason == "other" and not text:
        raise ValueError("Say why it isn't a real run.")
    with run_log_store._CATALOG_LOCK:
        state = _state(root, _with_actor(owners, workspace, actor), now)
        draft = _find(state, draft_id)
        _require(draft, actor, admin)
        if (state["registry"].get(draft_id) or {}).get("dismissed"):
            raise run_log_store.ConflictError("This draft is already marked not a real run.")
        decision = {"reason": reason, "text": text, "by": actor, "at": _iso(runs._now(now))}
        with _decision_lock(root, draft):
            state["registry"][draft_id] = _decide(
                root, draft_id, {"action": "dismiss", **decision}, dismissed=decision)
    return _public(draft, actor, admin, state["registry"])


def restore(root: Path, actor: str, draft_id: str, *, admin=False, owners=None, workspace=None, now=None) -> dict:
    actor = run_log_store._actor(actor)
    _draft_id(draft_id)
    with run_log_store._CATALOG_LOCK:
        state = _state(root, _with_actor(owners, workspace, actor), now)
        draft = _find(state, draft_id)
        _require(draft, actor, admin)
        if not (state["registry"].get(draft_id) or {}).get("dismissed"):
            raise run_log_store.ConflictError("This draft isn't dismissed.")
        with _decision_lock(root, draft):
            state["registry"][draft_id] = _decide(
                root, draft_id, {"action": "restore", "by": actor,
                                 "at": _iso(runs._now(now))}, dismissed=None)
    return _public(draft, actor, admin, state["registry"])


def _file(root: Path, state: dict, draft: dict, actor: str, run_id: str, *, admin: bool, now=None) -> dict:


    if (state["registry"].get(draft["id"]) or {}).get("dismissed"):
        raise ValueError("This draft is marked not a real run. Restore it before filing it.")
    try:
        workspace = run_log_store._locate(root, run_id)
    except FileNotFoundError:
        raise ValueError("That run wasn't found. Reload the list and choose another.") from None
    export, run = draft["_export"], draft["_run"]
    with runs._lock(workspace, root):
        record, _ = run_log_store._read(root, workspace, run_id)
        if record["status"] != "open" or runs._sealed(root, workspace, record):
            raise ValueError("That run is finished. Choose an open run.")
        if not runs.takes_entries(root, workspace, run_id):
            raise run_log_store.ConflictError("That run is no longer open for entries. Reload the list.")
        stored = None
        if export is not None and not export["filed"]:
            body = _export_body(root, export)
            if body is None:
                raise ValueError("The exported job is missing from the job archive, so it can't be filed.")

            stored = runs.add_file(root, workspace, kind="ATTACH", body=body, ext=".JBI", source="workbench",
                                   detail=re.sub(r"[^A-Za-z0-9._-]+", "-", draft["job"]).strip("-.") or "JOB",
                                   audit_actor=actor, run=run_id)
        filed = {"run": run_id, "by": actor, "at": _iso(runs._now(now)),
                 "export_sha256": export["sha256"] if export else None, "file": stored,
                 "run_key": run["run_key"] if run else None}
        state["registry"][draft["id"]] = _decide(root, draft["id"], {"action": "file", **filed}, filed=filed)
        if run is not None:
            with cell_arc_log._database(root) as connection, connection:
                connection.execute(_LINK_MANUAL, (run_id, run["id"]))
        return run_log_store._detail(*run_log_store._read(root, workspace, run_id), actor, admin)


def file_draft(root: Path, actor: str, draft_id: str, run_id: str, *, admin=False, owners=None, workspace=None,
               now=None) -> dict:

    actor = run_log_store._actor(actor)
    _draft_id(draft_id)
    runs._run_id(run_id)
    with run_log_store._CATALOG_LOCK:
        state = _state(root, _with_actor(owners, workspace, actor), now)
        draft = _find(state, draft_id)
        _require(draft, actor, admin)
        if draft["kind"] == "run":
            raise ValueError("This is already a run. Finish it, open it, or mark it not a real run.")
        result = _file(root, state, draft, actor, run_id, admin=admin, now=now)
    run_log_store._refresh_after_write(root)
    return result


def start_from_draft(root: Path, workspace: str, actor: str, draft_id: str, *, name, setup=None,
                     collaborators=None, commit=None, admin=False, owners=None, now=None) -> dict:

    actor = run_log_store._actor(actor)
    _draft_id(draft_id)
    with run_log_store._CATALOG_LOCK:
        state = _state(root, _with_actor(owners, workspace, actor), now)
        draft = _find(state, draft_id)
        _require(draft, actor, admin)
        if draft["kind"] == "run":
            raise ValueError("This is already a run. Finish it, open it, or mark it not a real run.")
        if (state["registry"].get(draft_id) or {}).get("dismissed"):
            raise ValueError("This draft is marked not a real run. Restore it before filing it.")
        created = run_log_store._create_run(root, workspace, actor, name=name, setup=setup,
                                            collaborators=collaborators, commit=commit)
        result = _file(root, state, draft, actor, created["record"]["run"], admin=admin, now=now)
    run_log_store._refresh_after_write(root)
    return result


def start_run_from_draft(root: Path, workspace: str, actor: str, draft_id: str, *, commit=None,
                         admin=False, owners=None, now=None) -> dict:

    actor = run_log_store._actor(actor)
    _draft_id(draft_id)
    with run_log_store._CATALOG_LOCK:
        state = _state(root, _with_actor(owners, workspace, actor), now)
        draft = _find(state, draft_id)
        _require(draft, actor, admin)
        if (state["registry"].get(draft_id) or {}).get("dismissed"):
            raise ValueError("This draft is marked not a real run. Restore it before starting a run.")
        if draft["kind"] != "cell" or draft["_export"] is not None:
            raise ValueError("This draft has an export. Make a run log or add it to an open run.")
        if not draft["job_identity"]["automatic"]:
            raise ValueError("This recording does not identify one job. Add it to the correct run by hand.")
        key = runs.job_key(draft["job"])
        created = runs.find_or_create_auto(root, workspace, key, operator=actor, now=now, commit=commit,
                                           skip=lambda: archived_runs(root))
        result = _file(root, state, draft, actor, created["run"], admin=admin, now=now)
    run_log_store._refresh_after_write(root)
    return result


def _pass_rows(root: Path, state: dict, run: dict, run_id: str) -> list | None:


    sha = run["match"]["sha256"]
    if not sha:
        return None
    filed = [item for item in state["exports"][sha]["filed"] if item["run"] == run_id and item["passes"]]
    if not filed:
        return None
    item = max(filed, key=lambda entry: entry["at"])
    from . import pass_attribution
    pass_attribution.validate_files(root, item["workspace"], state["records"][run_id])
    try:
        table = json.loads(safe_read(runs._folder(root, item["workspace"], run_id) / item["passes"],
                                     runs.MAX_FILE_BYTES))
    except (OSError, ValueError):
        return None
    rows = table.get("passes") if isinstance(table, dict) else None
    if not isinstance(rows, list):
        return None
    return pass_attribution.project(root, item["workspace"], state["records"][run_id], sha, rows)


def _outside_weld_passes(samples: list, job: str, blocks: list[dict]) -> float | None:


    starts = [block["line_from"] for block in blocks]
    inside = outside = 0
    for sample in samples:
        _elapsed, sample_job, line, arc_on, *_values = sample
        if not arc_on or line is None or str(sample_job).upper() != job.upper():
            continue
        index = bisect_right(starts, line) - 1
        if index >= 0 and line <= blocks[index]["line_to"]:
            inside += 1
        else:
            outside += 1
    return None if inside + outside == 0 else outside / (inside + outside)


def _check_blocks(blocks: list[dict], rows: list) -> bool:
    if not blocks or len(blocks) != len(rows):
        return False
    for number, (block, row) in enumerate(zip(blocks, rows), 1):
        if (not isinstance(row, dict) or row.get("pass") != number or type(row.get("layer")) is not int
                or row["layer"] < 0):
            return False
        for key in ("first_step", "last_step"):
            if row.get(key) is not None and row.get(key) != block[key]:
                return False
    return True


def _layer_figures(samples, sequences, job: str, blocks: list[dict], rows: list[dict], scales, *, period=None,
                   complete=False) -> dict[int, dict]:


    from . import execution_evidence
    starts = [block["line_from"] for block in blocks]
    def key_for(sample):
        _elapsed, sample_job, line, _arc_on, *_values = sample
        if line is None or str(sample_job).upper() != job.upper():
            return None
        index = bisect_right(starts, line) - 1
        if index < 0 or line > blocks[index]["line_to"]:
            return None
        return rows[index]["layer"]
    figures = weld_evidence.summarize(samples, key_for, [_scale(scales, name) for name in ("volts", "amps", "wfs")],
                                      period=period, complete=complete)
    groups = execution_evidence.split(samples, sequences, job=job, blocks=blocks, period=period)
    for layer, item in figures.items():
        folded = [group for group in groups if rows[group["pass"]]["layer"] == layer]
        coverage = execution_evidence.apply_fold(item["coverage"], folded)
        if coverage is not item["coverage"]:
            item["coverage"] = coverage
            item["arc_s"] = item["energy_j"] = None
    return figures


def _cooling_layers(job: str, blocks: list[dict], rows: list[dict], cooling: list[dict]) -> dict[int, dict]:
    starts = [block["line_from"] for block in blocks]
    found = {}
    for event in cooling:
        line = event["line"]
        if line is None or not isinstance(event["job"], str) or event["job"].upper() != job.upper():
            continue
        index = bisect_right(starts, line) - 1
        if index < 0 or line > blocks[index]["line_to"]:
            continue
        layer = rows[index]["layer"]
        if layer not in found or event["arc_off_at"] > found[layer]["arc_off_at"]:
            found[layer] = event
    return found


def _thermal_layers(connection, run_id: int, started: dt.datetime,
                    arc: dict[int, dict], cooling: dict[int, dict]) -> dict:
    empty_marks = {str(mark): None for mark in (0, 10, 30, 60)}
    ordered = sorted(arc, key=lambda layer: arc[layer]["_first_s"])
    next_start = {layer: arc[ordered[index + 1]]["_first_s"] if index + 1 < len(ordered) else None
                  for index, layer in enumerate(ordered)}
    answer = {}
    for layer in set(arc) | set(cooling):
        peak = (None, None)
        interpass = (None, None)
        if layer in arc and arc[layer]["coverage"]["time_basis_valid"]:
            first = started + dt.timedelta(seconds=arc[layer]["_first_s"])
            last = started + dt.timedelta(seconds=arc[layer]["_last_s"])
            peak = cell_thermal.frame_window(connection, run_id, first, last)
            following = next_start[layer]
            if following is not None:
                until = started + dt.timedelta(seconds=following)
                since = until - dt.timedelta(seconds=5)
                interpass = cell_thermal.spot_window(connection, run_id, since, until)
        values = dict(empty_marks)
        ranges = dict(empty_marks)
        settling = {str(mark): False for mark in (0, 10, 30, 60)}
        event = cooling.get(layer)
        if event is not None:
            for mark in (0, 10, 30, 60):
                reading = event["marks"][str(mark)]
                if reading is not None:
                    values[str(mark)] = reading["max_c"]
                    ranges[str(mark)] = reading["range"]
                    settling[str(mark)] = reading["settling"]
        answer[layer] = {
            "peak_c": peak[0], "peak_range": peak[1],
            "interpass_next_c": interpass[0], "interpass_next_range": interpass[1],
            "cooling": values, "cooling_range": ranges, "cooling_settling": settling,
        }
    return answer


def _physical(sample, scales) -> tuple:

    return (sample[0], bool(sample[3]), sample[4] * _scale(scales, "volts"), sample[5] * _scale(scales, "amps"),
            sample[6] * _scale(scales, "wfs"))


def _scales_recorded(scales) -> bool:
    return isinstance(scales, dict) and all(
        type(scales.get(name)) in (int, float) and math.isfinite(scales[name]) and 0 < scales[name] < 1e6
        for name in ("volts", "amps", "wfs"))


def _layer_steady(samples, sequences, job: str, blocks: list[dict], rows: list[dict], scales, arc: dict,
                  period=None) -> dict:


    from . import execution_evidence, run_log_figures
    struck: dict[int, list[list]] = {}
    groups: dict[int, list[dict]] = {}
    for group in execution_evidence.split(samples, sequences, job=job, blocks=blocks, period=period):
        struck.setdefault(group["pass"], []).append(group["indices"])
        groups.setdefault(group["pass"], []).append(group)

    def with_dropouts(coverage, folded):

        return execution_evidence.apply_fold(coverage, folded)
    starts = [block["line_from"] for block in blocks]
    by_layer: dict[int, dict[int, list]] = {}
    for sample in samples:
        _elapsed, sample_job, line, _arc_on, *_values = sample
        if line is None or str(sample_job).upper() != job.upper():
            continue
        index = bisect_right(starts, line) - 1
        if index < 0 or line > blocks[index]["line_to"]:
            continue
        by_layer.setdefault(rows[index]["layer"], {}).setdefault(index, []).append(_physical(sample, scales))
    answer = {}
    for layer, passes in by_layer.items():
        coverage = (arc.get(layer) or {}).get("coverage")
        if not any(len(struck.get(index, [])) > 1 for index in passes):
            folded = [group for index in passes for group in groups.get(index, [])]
            answer[layer] = run_log_figures.steady_figures(
                passes, {index: rows[index].get("travel_mm_min") for index in passes},
                coverage=with_dropouts(coverage, folded))
            continue
        windows = [run_log_figures.steady_figures(
                       {index: [_physical(samples[at], scales)
                                for at in range(indices[0], indices[-1] + 1)]}, rows[index].get("travel_mm_min"),
                       coverage=with_dropouts(coverage, [group]))
                   for index in sorted(passes) for indices, group in zip(struck.get(index, []), groups.get(index, []))]
        answer[layer] = {"definition": run_log_figures.STEADY_DEFINITION, "competing": True,
                         "attempts": len(windows), "windows": windows, "coverage": coverage,
                         "notes": [f"{len(windows)} competing attempts: a pass was struck more than once in this "
                                   "recording. Their figures are not combined; choose one on the record page."]}
    return answer


def _attempt_steady(samples, sequences, item: dict, run: dict, rows: list[dict]) -> dict:
    from . import run_log_figures
    first = bisect_left(sequences, item["seq_from"])
    last = bisect_right(sequences, item["seq_to"])
    travel = next((row.get("travel_mm_min") for row in rows if row.get("pass") == item["pass"]), None)
    if not _scales_recorded(run["scales"]):
        figures = run_log_figures.steady_figures({}, None, coverage=item.get("coverage"))
        figures["notes"].append("Channel scales are not recorded; engineering values are unavailable.")
        return figures
    return run_log_figures.steady_figures(
        {item["pass"]: [_physical(sample, run["scales"]) for sample in samples[first:last]]}, travel,
        coverage=item.get("coverage"))


def cell_view(root: Path, actor: str, run_id: str, *, owners=None, now=None, granular=False,
              steady=False) -> dict:


    detail = run_log_store.get_run(root, actor, run_id)
    state = _state(root, owners, now, linked_to=run_id)
    linked = sorted((run for run in state["cell"].values() if run["runlog_run_id"] == run_id),
                    key=lambda run: (run["started"], run["id"]))
    ids = [run["id"] for run in linked]
    units = _units(linked, run_id)
    means, samples, sequences = {}, {}, {}
    attempts, steady, steady_wanted = [], {}, steady
    cooling, cooling_truncated, layer_data = {}, set(), {}
    plans, note, availability = {}, None, {}
    for run in units:
        rows = _pass_rows(root, state, run, run_id)
        identity = run["job_identity"]
        if run.get("segment") is None and identity["kind"] == stage2_attribution.KIND:
            rows = None
            if not identity["automatic"]:
                reason = identity.get("reason")
            elif identity.get("run") != run_id:
                reason = ("This Stage 2 master recording is linked to a run other than the Stage 2 run that "
                          "filed its jobs, so its cycles are not assigned.")
            else:
                reason = "This Stage 2 master recording holds no cycle job, so it has no layer figures."
        elif identity["kind"] == "multiple":
            reason = "Several jobs were observed, so layer figures are not assigned to one job."
        elif run["match"]["rule"] == "name-only":
            reason = None if rows is not None else (
                "The cell did not capture a usable copy of this job for its execution, and no pass table "
                "is filed with the export of that name, so layer figures cannot be matched.")
        elif granular and run["match"]["rule"] not in ("same-file", "same-job"):
            rows = None
            reason = "The captured job differs from the exported artifact; its pass mapping needs reconciliation."
        elif rows is None:
            reason = "No matching captured job and pass table are available for this recording."
        else:
            reason = None
        phases = run["job_snapshot_phases"]
        availability[run["unit"]] = {"available": False, "reason": reason,
                                     "job_snapshot": bool(run["job_snapshot_phases"]),
                                     "job_snapshot_phases": phases,
                                     "missing_start_job_snapshot": "start" not in phases,
                                     "missing_end_job_snapshot": "end" not in phases}
        if rows is not None:
            plans[run["unit"]] = rows
    with cell_arc_log._database(root) as connection:
        for chunk in _chunks(ids):
            for row in connection.execute(_SELECT_MEANS + _in("run_id", len(chunk)) + " GROUP BY run_id",
                                          tuple(chunk)):
                means[row["run_id"]] = row
        wanted_shas = []
        for run in units:
            if run["unit"] not in plans:
                continue
            wanted = "JOB/" + run["job"].upper() + ".JBI"
            wanted_shas.extend(sha for phase in ("start", "end")
                               for path, sha in run["snapshots"][phase].items() if path.upper() == wanted)
        contents = _contents(connection, wanted_shas)
        contents.update({run["job_sha"]: run["_job_capture_body"] for run in units
                         if run["unit"] in plans and "_job_capture_body" in run})
        texts = {}
        for run in units:
            if run["unit"] not in plans:
                continue
            wanted = "JOB/" + run["job"].upper() + ".JBI"
            captures = [sha for phase in ("start", "end")
                        for path, sha in run["snapshots"][phase].items() if path.upper() == wanted]
            versions = {_normal_digest(sha, contents[sha]) for sha in captures if sha in contents}
            if len(versions) > 1:
                note = "The captured job changed during this recording, so layer figures cannot be assigned safely."
                availability[run["unit"]]["reason"] = note
                continue
            text = contents.get(run["job_sha"]) if run["job_sha"] else None
            if text is None and run["match"]["rule"] in ("same-file", "same-job", "name-only"):
                text = _export_body(root, state["exports"][run["match"]["sha256"]])
            blocks = pass_lines(text) if text is not None else []
            if _check_blocks(blocks, plans[run["unit"]]):
                texts[run["unit"]] = blocks
                availability[run["unit"]].update(available=True, reason=None)
                if run["match"]["rule"] == "name-only":
                    availability[run["unit"]].update(basis="name-only", caveat=NAME_ONLY_CAVEAT)
            else:
                note = "The job that ran doesn't match its pass table, so some layers have no cell figures."
                availability[run["unit"]]["reason"] = note
        wanted = sorted(ids)
        for chunk in _chunks(wanted):
            for row in connection.execute(_SELECT_SAMPLES + _in("run_id", len(chunk)) + " ORDER BY run_id, seq",
                                          tuple(chunk)):
                sequences.setdefault(row["run_id"], []).append(row["seq"])
                samples.setdefault(row["run_id"], []).append(
                    (float(row["t_s"]), row["job"], row["line"], row["arc_on"], row["fb_volts"], row["fb_amps"],
                     row["fb_wfs"]))
        cooling, cooling_truncated = cell_thermal.cooling_runs(connection, ids)
        for run in units:
            if run["unit"] in texts and run["match"]["rule"] == "name-only":
                outside = _outside_weld_passes(samples.get(run["id"], []), run["job"], texts[run["unit"]])
                if outside is None:


                    del texts[run["unit"]]
                    availability[run["unit"]].update(
                        available=False, basis=None, caveat=None,
                        reason="Matched by job name only, and no arc-on samples fall in that export's weld "
                               "passes; no layer figures.")
                elif outside > NAME_ONLY_MAX_OUTSIDE:
                    del texts[run["unit"]]
                    note = ("Matched by job name only, but the arc was on outside that export's weld passes, "
                            "so it is not the job that ran; no layer figures.")
                    availability[run["unit"]].update(available=False, reason=note, basis=None, caveat=None)
        for run in units:
            if run["unit"] not in texts:
                continue
            if granular:
                from . import execution_evidence
                found = execution_evidence.attempts(samples.get(run["id"], []), sequences.get(run["id"], []),
                    job=run["job"], blocks=texts[run["unit"]], rows=plans[run["unit"]], run_key=run["run_key"],
                    artifact=run["match"]["sha256"], scales=run["scales"], period=run["sample_period_s"],
                    complete=run["csv_complete"] and len(samples.get(run["id"], [])) == run["samples"])
                for item in found:
                    item["started_at"] = _iso(run["started"])
                    if run["match"]["rule"] == "name-only":


                        item["basis"] = "name-only"
                    if run.get("segment") is not None:

                        item.update(basis=execution_evidence.STAGE2_UPLOAD, job=run["job"],
                                    execution_segment=execution_evidence.stage2_segment(run["run_key"], run["job"]))
                    item["evidence_sha256"] = execution_evidence.fingerprint(item)

                    if steady_wanted:
                        steady[item["execution_id"]] = _attempt_steady(
                            samples.get(run["id"], []), sequences.get(run["id"], []), item, run, plans[run["unit"]])
                attempts.extend(found)
                layer_data[run["unit"]] = execution_evidence.choices(found, plans[run["unit"]])
                continue
            arc = _layer_figures(samples.get(run["id"], []), sequences.get(run["id"], []), run["job"],
                                 texts[run["unit"]], plans[run["unit"]], run["scales"], period=run["sample_period_s"],
                                 complete=run["csv_complete"] and len(samples.get(run["id"], [])) == run["samples"])
            if steady_wanted:
                for layer, figures in _layer_steady(samples.get(run["id"], []), sequences.get(run["id"], []),
                                                    run["job"], texts[run["unit"]], plans[run["unit"]], run["scales"],
                                                    arc, period=run["sample_period_s"]).items():
                    steady[f"{run['run_key']}:{layer}"] = figures
            mapped = _cooling_layers(
                run["job"], texts[run["unit"]], plans[run["unit"]], cooling.get(run["id"], []),
            )
            layer_data[run["unit"]] = (
                arc, _thermal_layers(connection, run["id"], run["started"], arc, mapped),
            )
    layers, candidates = {}, {}
    for run in units:
        if run["unit"] not in layer_data:
            continue
        if granular:
            for key, choices in layer_data[run["unit"]].items():
                candidates.setdefault(key, []).extend(choices)
            continue
        arc, thermal = layer_data[run["unit"]]
        plan = plans[run["unit"]]
        for layer in set(arc) | set(thermal):
            figures = {key: value for key, value in arc.get(layer, {}).items() if not key.startswith("_")}


            first = next((row for row in plan if row.get("layer") == layer), None)
            label = pass_tables.pass_label(first, plan) if first is not None else str(layer)
            candidate = {**figures, "label": label, "run_key": run["run_key"],
                         "started_at": _iso(run["started"]), "thermal": thermal[layer]}
            if run["match"]["rule"] == "name-only":
                candidate["basis"] = "name-only"
            if run.get("segment") is not None:
                candidate.update(basis=execution_evidence.STAGE2_UPLOAD, job=run["job"])
            candidate["evidence_sha256"] = hashlib.sha256(json.dumps(
                candidate, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()
            candidates.setdefault(str(layer), []).append(candidate)
    selections = detail["record"].get("cell_selections", {})
    for layer, choices in candidates.items():
        selected = selections.get(layer)
        if selected is not None:
            from . import execution_evidence
            grown = execution_evidence.merged(selected["snapshot"], choices) if granular else None


            wanted = selected["snapshot"].get("execution_id")
            recorded = [row for row in choices if row["run_key"] == selected["snapshot"]["run_key"]]
            current = next((row for row in recorded if wanted is None or row.get("execution_id") == wanted), None)
            if grown is not None:

                layers[layer] = {**grown, "selected": True, "newer_evidence": False,
                                 "merged_selection": selected["snapshot"].get("execution_id")}
            elif current is not None:
                layers[layer] = {**selected["snapshot"], "selected": True,
                                 "newer_evidence": current["evidence_sha256"] != selected["snapshot"]["evidence_sha256"]}
            elif recorded:


                layers[layer] = {**selected["snapshot"], "selected": True, "newer_evidence": False,
                                 "source_unavailable": True}
        elif len(choices) == 1:
            layers[layer] = choices[0]
    if any(len(choices) > 1 and layer not in layers for layer, choices in candidates.items()):
        note = "More than one recording covers a layer. Choose the attempt to use; no latest-attempt default is applied."
    shown = []
    for run in linked:
        row = means.get(run["id"])
        count = int(row["n"]) if row else 0
        aggregate = weld_evidence.summarize(samples.get(run["id"], []), lambda sample: "arc",
            [_scale(run["scales"], name) for name in ("volts", "amps", "wfs")], period=run["sample_period_s"],
            complete=run["csv_complete"] and len(samples.get(run["id"], [])) == run["samples"]).get("arc")
        figures = None if not count or aggregate is None else {
            key: value for key, value in aggregate.items() if not key.startswith("_")}
        if granular and figures and (not isinstance(run["scales"], dict) or any(
                type(run["scales"].get(name)) not in (int, float) or not 0 < run["scales"][name] < 1e6
                for name in ("volts", "amps", "wfs"))):
            for key in ("volts", "amps", "wfs", "wfs_mm_min", "energy_j", "covered_energy_j"):
                figures[key] = None
            figures["coverage"]["reasons"].append("Channel scaling is not recorded; engineering values are unavailable.")
        rule = run["match"]["rule"]
        shown.append({
            "run_key": run["run_key"], "job": run["job"], "start_job": run["start_job"],
            "job_identity": run["job_identity"],
            "layer_availability": _recording_availability(run, units, availability),
            "job_capture": run["job_capture"],
            "job_seen": run["job_seen"],
            "started_at": _iso(run["started"]),
            "ended_at": _iso(run["ended"]), "end_reason": run["end_reason"],
            "arc_on_s": aggregate["arc_s"] if aggregate else None, "recorder_arc_on_s": run["arc_on_s"],
            "samples": run["samples"], "link": run["link_source"],
            "match": {"rule": rule, "label": LABELS[rule], "lines_differ": run["match"]["lines_differ"]},
            "means": figures, "changed_during": _changed(run), "has_csv": bool(run["csv"]),
            "cooling": cooling.get(run["id"], []),
            "cooling_truncated": run["id"] in cooling_truncated,
            "thermal": run.get("thermal") or {
                "peak_c": None, "peak_range": None, "cooling": 0, "revision": 0, "settings": None,
            },
            "files": [{"phase": phase, "path": path} for phase in ("start", "end")
                      for path in sorted(run["snapshots"][phase])]})
    return {"cell_runs": shown, "layers": layers, "layer_candidates": candidates, "layer_note": note,
            "arc_data": any(item["means"] for item in shown), "pass_attempts": attempts, "steady": steady}


def _units(linked: list[dict], run_id: str) -> list[dict]:


    units = []
    for run in linked:
        identity = run["job_identity"]
        if (identity["kind"] != stage2_attribution.KIND or not identity["automatic"]
                or identity.get("run") != run_id):
            units.append({**run, "unit": run["id"]})
            continue
        for segment in run.get("_stage2_segments") or []:
            public = {key: segment[key] for key in ("job", "cycle", "sha256")}
            units.append({**run, "unit": f"{run['id']}:{segment['job']}", "job": segment["job"],
                          "segment": public, "job_sha": segment["sha256"], "_job_capture_body": segment["body"],
                          "job_capture": segment["capture"], "matching_export_shas": [segment["sha256"]],
                          "match": {"rule": "same-file", "sha256": segment["sha256"], "lines_differ": None}})
        if not run.get("_stage2_segments"):
            units.append({**run, "unit": run["id"]})
    return units


def _recording_availability(run: dict, units: list[dict], availability: dict) -> dict:


    mine = [unit for unit in units if unit["id"] == run["id"] and unit.get("segment") is not None]
    if not mine:
        return availability[run["id"]]
    segments = [{**unit["segment"], "available": availability[unit["unit"]]["available"],
                 "reason": availability[unit["unit"]]["reason"]} for unit in mine]
    reasons = [f"job {item['job']}: {item['reason']}" for item in segments if item["reason"]]
    return {"available": any(item["available"] for item in segments),
            "reason": " ".join(reasons) or None, "basis": execution_evidence.STAGE2_UPLOAD,
            "caveat": execution_evidence.STAGE2_UPLOAD_QUALIFICATION, "segments": segments,
            "job_snapshot": False, "job_snapshot_phases": [], "missing_start_job_snapshot": True,
            "missing_end_job_snapshot": True}


def cell_fingerprint(root: Path, run_id: str) -> tuple:


    columns = ("id", "run_key", "samples", "ended_at", "arc_on_s", "job", "main_job")
    with cell_arc_log._database(root) as connection:
        rows = [tuple(str(row[name]) for name in columns) for row in connection.execute(
            "SELECT id, run_key, samples, ended_at, arc_on_s, job, main_job FROM runs WHERE runlog_run_id = ? "
            "ORDER BY id", (run_id,))]
        ids = [int(row[0]) for row in rows]
        extra = []
        for chunk in _chunks(ids):
            marks = _in("run_id", len(chunk))
            for statement in ("SELECT run_id, count(*) AS a, max(sha256) AS b FROM run_files WHERE " + marks
                              + " GROUP BY run_id",
                              "SELECT run_id, count(*) AS a, max(t) AS b FROM thermal_stats WHERE " + marks
                              + " GROUP BY run_id"):
                extra.append(tuple(sorted((str(row["run_id"]), str(row["a"]), str(row["b"]))
                                          for row in connection.execute(statement, tuple(chunk)))))


            cooling = connection.execute(
                "SELECT run_id, count(*) AS a, max(arc_off_at) AS latest, max(captured_at) AS captured, "
                "sum(max_c) AS max_sum, sum(mean_c) AS mean_sum, "
                "sum(CASE WHEN settling THEN 1 ELSE 0 END) AS settled "
                "FROM thermal_cooling WHERE " + marks + " GROUP BY run_id", tuple(chunk))
            extra.append(tuple(sorted(
                (str(row["run_id"]), str(row["a"]),
                 "|".join((str(row["latest"]), str(row["captured"] or ""), _digest_number(row["max_sum"]),
                           _digest_number(row["mean_sum"]), str(int(row["settled"] or 0)))))
                for row in cooling)))
    return tuple(rows), tuple(extra)


def _digest_number(value) -> str:


    return "0" if value is None else repr(round(float(value), 6))


_SELECT_ATTEMPT = ("SELECT seq, t_s, arc_on, cmd_volts, cmd_amps, cmd_wfs, fb_volts, fb_amps, fb_wfs, "
                   "line, fb_motor_amps, at "
                   "FROM samples WHERE run_id = ? AND seq >= ? AND seq <= ? ORDER BY seq LIMIT ?")
ATTEMPT_SAMPLES_MAX = 100_000
TRACE_FRAMES_MAX = 20_000


def attempt_samples(root: Path, run_id: str, run_key, seq_from, seq_to, *, detail=False) -> dict:


    if type(seq_from) is not int or type(seq_to) is not int or seq_from > seq_to:
        raise ValueError("invalid sample range")
    with cell_arc_log._database(root) as connection:
        row = _linked(connection, run_id, run_key)
        scales = _json_value(row["scales"])
        motor = scales.get("motor_amps") if isinstance(scales, dict) else None
        motor = float(motor) if type(motor) in (int, float) and math.isfinite(motor) and 0 < motor < 1e6 else 1.0
        found = []
        for item in connection.execute(_SELECT_ATTEMPT, (row["id"], seq_from, seq_to, ATTEMPT_SAMPLES_MAX)):
            sample = (float(item["t_s"]), bool(item["arc_on"]),
                      item["cmd_volts"] * _scale(scales, "volts"), item["cmd_amps"] * _scale(scales, "amps"),
                      item["cmd_wfs"] * _scale(scales, "wfs"), item["fb_volts"] * _scale(scales, "volts"),
                      item["fb_amps"] * _scale(scales, "amps"), item["fb_wfs"] * _scale(scales, "wfs"))
            if detail:
                sample += (item["line"], item["fb_motor_amps"] * motor, item["at"], item["seq"])
            found.append(sample)
    return {"samples": found, "scales_recorded": _scales_recorded(scales), "started_at": row["started_at"]}


def start_snapshot_sha(root: Path, run_id: str, run_key, path: str) -> str | None:


    with cell_arc_log._database(root) as connection:
        row = _linked(connection, run_id, run_key)
        found = connection.execute(
            "SELECT sha256 FROM run_files WHERE run_id = ? AND phase = 'start' AND upper(path) = ? "
            "ORDER BY sha256 LIMIT 1", (row["id"], path.upper())).fetchone()
    return found["sha256"] if found else None


def frame_trace(root: Path, run_id: str, run_key, from_s, to_s) -> list[tuple]:


    if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in (from_s, to_s)):
        raise ValueError("invalid window")
    with cell_arc_log._database(root) as connection:
        row = _linked(connection, run_id, run_key)
        started = _moment(row["started_at"])
        if started is None:
            return []
        rows = connection.execute(
            "SELECT t, max_c, range_flag FROM thermal_stats WHERE run_id = ? AND roi = 'frame' AND NOT settling "
            "AND t >= ? AND t <= ? ORDER BY t LIMIT ?",
            (row["id"], cell_thermal._iso(started + dt.timedelta(seconds=from_s)),
             cell_thermal._iso(started + dt.timedelta(seconds=to_s)), TRACE_FRAMES_MAX))
        answer = []
        for item in rows:
            moment = _moment(item["t"])
            if moment is not None and item["max_c"] is not None:
                answer.append(((moment - started).total_seconds(), float(item["max_c"]), item["range_flag"]))
    return answer


def thermal_windows(root: Path, run_id: str, windows: dict) -> dict:


    answer = {}
    with cell_arc_log._database(root) as connection:
        resolved = {}
        for run_key in sorted({window["run_key"] for window in windows.values()}):
            try:
                row = _linked(connection, run_id, run_key)
            except (NotFound, ValueError):
                continue
            started = _moment(row["started_at"])
            if started is not None:
                cooling, _truncated = cell_thermal.cooling_runs(connection, [row["id"]])
                resolved[run_key] = (row["id"], started, cooling.get(row["id"], []))
        for key, window in windows.items():
            if window["run_key"] not in resolved:
                continue
            row_id, started, cooling = resolved[window["run_key"]]
            first = started + dt.timedelta(seconds=window["from_s"])
            count = connection.execute(
                "SELECT count(*) AS n FROM thermal_stats WHERE run_id = ? AND roi = 'frame' AND NOT settling "
                "AND t >= ? AND t <= ?",
                (row_id, cell_thermal._iso(first), cell_thermal._iso(started + dt.timedelta(seconds=window["to_s"]))),
            ).fetchone()["n"]
            near = [(abs((moment - first).total_seconds()), event) for event in cooling
                    for moment in [_moment(event["arc_off_at"])] if moment is not None
                    and -1.0 <= (moment - first).total_seconds() <= 3.0]
            event = min(near, key=lambda pair: pair[0])[1] if near else None
            answer[key] = {"frames": int(count), "marks": event["marks"] if event else None,
                           "arc_off_at": event["arc_off_at"] if event else None}
    return answer


def _linked(connection, run_id: str, run_key) -> dict:
    if not isinstance(run_key, str) or not _RUN_KEY_RE.fullmatch(run_key):
        raise ValueError("invalid cell run")
    row = connection.execute(
        "SELECT id, job, main_job, summary, started_at, scales, runlog_run_id "
        "FROM runs WHERE run_key = ?",
        (run_key,)).fetchone()
    if row is None or row["runlog_run_id"] != run_id:
        raise NotFound("cell run not linked to this run")
    result = dict(row)
    result["start_job"] = row["job"]
    observed = cell_arc_log.recording_job_observations(connection, [row["id"]]).get(row["id"], [])
    result.update(cell_arc_log.resolve_recording_job(row["job"], row["main_job"], observed))
    return result


def _download_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._")[:80] or "file"


def cell_csv(root: Path, actor: str, run_id: str, run_key) -> tuple[bytes, str]:

    run_log_store.get_run(root, actor, run_id)
    with cell_arc_log._database(root) as connection:
        row = _linked(connection, run_id, run_key)
        parts = {item["path"]: bytes(item["content"]) for item in connection.execute(
            "SELECT f.path, c.content FROM run_files AS f JOIN files AS c ON c.sha256 = f.sha256 "
            "WHERE f.run_id = ? AND f.kind = 'csv'", (row["id"],))}
    summary = _json_value(row["summary"])
    listed = summary.get("csv_files") if isinstance(summary, dict) else None
    order = [re.split(r"[/\\]", name)[-1] for name in listed if isinstance(name, str)] if isinstance(listed, list) else []
    order = [name for name in dict.fromkeys(order) if name in parts] + sorted(set(parts) - set(order))
    output = bytearray()
    for index, name in enumerate(order):
        body = parts[name]
        if index:
            body = body.split(b"\n", 1)[1] if b"\n" in body else b""
        if output and not output.endswith(b"\n"):
            output += b"\n"
        output += body
        if len(output) > MAX_CSV_BYTES:
            raise ValueError("This cell run's data is too large to download here.")
    return bytes(output), _download_name(f"{row['job']}-{run_key[:8]}") + ".csv"


_SERIES_LIMIT = 2000
_SERIES_PAGE = 20_000


def _series_arc(connection, run_id: int, scales) -> dict:
    answer = {"t": [], "volts": [], "amps": [], "wfs": [], "arc_on": []}
    total = int(connection.execute(
        "SELECT count(*) AS n FROM samples WHERE run_id = ?", (run_id,),
    ).fetchone()["n"])
    width = max(1, (total + _SERIES_LIMIT - 1) // _SERIES_LIMIT)
    count = 0
    t_sum = volts = amps = wfs = 0.0
    arc_on = False

    def emit() -> None:
        nonlocal count, t_sum, volts, amps, wfs, arc_on
        if not count:
            return
        answer["t"].append(round(t_sum / count, 6))
        for value, name in ((volts, "volts"), (amps, "amps"), (wfs, "wfs")):
            answer[name].append(round(value / count * _scale(scales, name), 1))
        answer["arc_on"].append(arc_on)
        count = 0
        t_sum = volts = amps = wfs = 0.0
        arc_on = False

    last_seq = -1
    while True:
        page = list(connection.execute(
            "SELECT seq, t_s, arc_on, fb_volts, fb_amps, fb_wfs FROM samples "
            "WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (run_id, last_seq, _SERIES_PAGE),
        ))
        if not page:
            break
        for row in page:
            count += 1
            t_sum += float(row["t_s"])
            volts += float(row["fb_volts"])
            amps += float(row["fb_amps"])
            wfs += float(row["fb_wfs"])
            arc_on = arc_on or bool(row["arc_on"])
            if count == width:
                emit()
        last_seq = int(page[-1]["seq"])
    emit()
    return answer


def _series_thermal(connection, run_id: int, started: dt.datetime) -> dict:
    spot_roi = "frame"
    if connection.execute(
            "SELECT roi FROM thermal_stats WHERE run_id = ? AND roi = 'interpass' "
            "AND NOT settling LIMIT 1", (run_id,),
    ).fetchone() is not None:
        spot_roi = "interpass"
    elif connection.execute(
            "SELECT roi FROM thermal_stats WHERE run_id = ? AND roi = 'centre20' "
            "AND NOT settling LIMIT 1", (run_id,),
    ).fetchone() is not None:
        spot_roi = "centre20"
    spot_field = "mean_c" if spot_roi == "centre20" else "max_c"
    total = int(connection.execute(
        "SELECT count(DISTINCT t) AS n FROM thermal_stats "
        "WHERE run_id = ? AND roi IN (?, ?) AND NOT settling",
        (run_id, "frame", spot_roi),
    ).fetchone()["n"])
    width = max(1, (total + _SERIES_LIMIT - 1) // _SERIES_LIMIT)
    answer = {"t": [], "frame_max": [], "frame_above": [], "spot": [], "spot_label": "frame max"}
    count = 0
    t_sum = 0.0
    frame_max = spot_max = None
    frame_above = False

    def emit() -> None:
        nonlocal count, t_sum, frame_max, spot_max, frame_above
        if not count:
            return
        answer["t"].append(round(t_sum / count, 6))
        answer["frame_max"].append(frame_max)
        answer["spot"].append(spot_max)
        if frame_above:
            answer["frame_above"].append(len(answer["t"]) - 1)
        count = 0
        t_sum = 0.0
        frame_max = spot_max = None
        frame_above = False

    last = None
    while True:
        after = "" if last is None else "AND t > ? "
        statement = (
            "SELECT t, max(CASE WHEN roi = 'frame' THEN max_c END) AS frame_max, "
            "max(CASE WHEN roi = 'frame' AND range_flag = 'above' THEN 1 ELSE 0 END) AS frame_above, "
            f"max(CASE WHEN roi = ? THEN {spot_field} END) AS spot "
            "FROM thermal_stats WHERE run_id = ? AND roi IN (?, ?) AND NOT settling " + after
            + "GROUP BY t ORDER BY t LIMIT ?"
        )
        parameters = [spot_roi, run_id, "frame", spot_roi]
        if last is not None:
            parameters.append(last)
        parameters.append(_SERIES_PAGE)
        page = list(connection.execute(statement, tuple(parameters)))
        if not page:
            break
        for row in page:
            count += 1
            t_sum += (_moment(row["t"]) - started).total_seconds()
            if row["frame_max"] is not None:
                value = float(row["frame_max"])
                frame_max = value if frame_max is None else max(frame_max, value)
            if row["spot"] is not None:
                value = float(row["spot"])
                spot_max = value if spot_max is None else max(spot_max, value)
            frame_above = frame_above or bool(row["frame_above"])
            if count == width:
                emit()
        last = page[-1]["t"]
    emit()
    if spot_roi == "interpass":
        answer["spot_label"] = "interpass max"
    elif spot_roi == "centre20":
        answer["spot_label"] = "centre20 mean"
    return answer


def cell_series(root: Path, actor: str, run_id: str, run_key) -> dict:

    run_log_store.get_run(root, actor, run_id)
    with cell_arc_log._database(root) as connection:
        row = _linked(connection, run_id, run_key)
        started = _moment(row["started_at"])
        if started is None:
            raise ValueError("invalid cell run start")
        arc = _series_arc(connection, row["id"], _json_value(row["scales"]))
        thermal = _series_thermal(connection, row["id"], started)
        cooling_by_id, truncated = cell_thermal.cooling_runs(connection, [row["id"]])
        cooling = cooling_by_id.get(row["id"], [])
        ranges = cell_thermal.range_events(connection, row["id"], started)
        summary = cell_thermal.run_summaries(connection, [row["id"]]).get(row["id"])
    cooling_series = []
    for event in cooling:
        cooling_series.append({
            "arc_off_s": round((_moment(event["arc_off_at"]) - started).total_seconds(), 6),
            "marks": {str(mark): (None if event["marks"][str(mark)] is None
                                  else event["marks"][str(mark)]["max_c"])
                      for mark in (0, 10, 30, 60)},
        })
    range_value = None
    if summary is not None and summary["settings"] is not None:
        latest = summary["settings"]
        range_value = {"low_c": round(float(latest["case_low_k"]) - 273.15, 2),
                       "high_c": round(float(latest["case_high_k"]) - 273.15, 2)}
    return {
        "ok": True, "started_at": _iso(started), "arc": arc, "thermal": thermal,
        "cooling": cooling_series, "cooling_truncated": row["id"] in truncated,
        "ranges": ranges, "range": range_value,
    }


def cell_file(root: Path, actor: str, run_id: str, run_key, phase, path) -> tuple[bytes, str]:

    if phase not in ("start", "end") or not isinstance(path, str) or not 0 < len(path) <= 300:
        raise ValueError("invalid snapshot file")
    run_log_store.get_run(root, actor, run_id)
    with cell_arc_log._database(root) as connection:
        row = _linked(connection, run_id, run_key)
        found = connection.execute(
            "SELECT c.content FROM run_files AS f JOIN files AS c ON c.sha256 = f.sha256 "
            "WHERE f.run_id = ? AND f.phase = ? AND f.path = ? AND f.kind = 'snapshot'",
            (row["id"], phase, path)).fetchone()
    if found is None:
        raise NotFound("snapshot file not found")
    return bytes(found["content"]), f"{phase}-" + _download_name(path.rsplit("/", 1)[-1])


def _arc_rows(root: Path, run_id: str) -> list[dict]:
    with cell_arc_log._database(root) as connection:
        rows = connection.execute(_ARC_DATA, (run_id,)).fetchall()
        observed = cell_arc_log.recording_job_observations(connection, [row["id"] for row in rows])
    return [{"run_key": row["run_key"],
             "job": cell_arc_log.resolve_recording_job(row["job"], row["main_job"], observed.get(row["id"], []))["job"],
             "started_at": _iso(_moment(row["started_at"])),
             "arc_on_s": float(row["arc_on_s"]), "arc_samples": int(row["arc_samples"])} for row in rows]


def finish_arc_data(root: Path, run_id: str) -> list[dict]:

    found = _arc_rows(root, run_id)
    if not found:
        _state(root)
        found = _arc_rows(root, run_id)
    return found
