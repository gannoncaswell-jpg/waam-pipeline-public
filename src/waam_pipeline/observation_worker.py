from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import threading

from . import cell_arc_log, run_log_postgres, run_log_store, run_observation_recovery, runs
from .accounts import exclusive_file_lock
from .job_archive import safe_read

LOG = logging.getLogger(__name__)
ACTOR = "observation-worker@local.invalid"


def evidence_versions(root):

    if run_log_postgres.DSN_ENV not in os.environ and not (root / "_cell" / ".cell-arc.sqlite3").exists():
        return {}


    with cell_arc_log._LOCK, cell_arc_log._database(root, read_only=True) as connection:
        rows = connection.execute("""
            SELECT r.id, r.runlog_run_id,
              (SELECT COUNT(*) FROM samples s WHERE s.run_id = r.id) AS samples,
              (SELECT COUNT(*) FROM thermal_stats s WHERE s.run_id = r.id) AS stats,
              (SELECT COUNT(*) FROM thermal_cooling s WHERE s.run_id = r.id) AS cooling,
              (SELECT COUNT(*) FROM thermal_settings s WHERE s.run_id = r.id) AS settings,
              (SELECT COUNT(*) FROM thermal_frames s JOIN files f ON f.sha256 = s.frame_sha
                WHERE s.run_id = r.id) AS frames
            FROM runs r WHERE r.runlog_run_id IS NOT NULL ORDER BY r.id
            """).fetchall()
    result = {}
    for row in rows:
        result.setdefault(row["runlog_run_id"], []).append(
            [row[key] for key in ("id", "samples", "stats", "cooling", "settings", "frames")])
    return result


def run_once(root, *, stop=None):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".observation-worker.lock"
    cache = root / ".observation-worker.json"
    runs._no_links(lock)
    runs._no_links(cache)
    results = []
    with exclusive_file_lock(lock, timeout=1):
        versions = evidence_versions(root)
        if not versions:
            return results
        try:
            state = json.loads(safe_read(cache, runs.MAX_FILE_BYTES)) if cache.exists() else {}
        except (ValueError, OSError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        for entry in run_log_store.list_runs(root, ACTOR, admin=True):
            if stop is not None and stop.is_set():
                break
            run_id, workspace = entry["run"], entry["workspace"]
            if run_id not in versions or entry.get("outcome") == "not-run":
                continue
            try:
                with runs._lock(workspace, root):
                    record, revision = run_log_store._read(root, workspace, run_id)
                if not any(c.get("status") in ("imported", "applied") for c in record.get("cycles", [])):
                    continue
                signature = hashlib.sha256(runs._json([revision, versions[run_id]])).hexdigest()
                key = workspace + "/" + run_id
                if state.get(key) == signature:
                    continue
                result = run_observation_recovery.repair(root, workspace, run_id, actor=ACTOR,
                    revision=revision, admin=True, dry_run=False, imported_only=True)
                state[key] = signature
                runs._atomic(cache, runs._json(state))
                results.append(result)
            except (OSError, ValueError, RuntimeError, LookupError) as exc:
                LOG.warning("Observation recovery deferred for %s: %s", run_id, type(exc).__name__)
                results.append({"run": run_id, "changed": False, "error": type(exc).__name__})
    return results


def start(root, *, interval=60):
    stop = threading.Event()
    def work():
        while not stop.is_set():
            try:
                run_once(root, stop=stop)
            except (OSError, ValueError, RuntimeError, LookupError):
                LOG.exception("Observation recovery deferred; archived evidence is retained")
            stop.wait(interval)
    threading.Thread(target=work, name="fred-observations", daemon=True).start()
    return stop
