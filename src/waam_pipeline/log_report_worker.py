from __future__ import annotations

import logging
import threading

from . import build_sheets, human_log_compat as compat, log_reports, record_store as records
from .accounts import exclusive_file_lock

LOG = logging.getLogger(__name__)


def run_once(root, *, key_path=None):


    root.mkdir(parents=True, exist_ok=True)
    records._no_links(root / ".log-report-worker.lock")
    results = []
    with exclusive_file_lock(root / ".log-report-worker.lock", timeout=1):
        inventory = compat.service_for(root, "report-worker@local.invalid")
        for value in inventory.all("report-worker@local.invalid"):
            legacy = value.record["data"]["legacy"]
            if legacy and legacy["state"] != "ready":
                continue
            actor = value.record["data"]["owner"]
            service = compat.service_for(root, actor)
            try:
                build_sheets.prepare(service, actor, value, key_path=key_path)
                state = value.record["data"].get("report") or {}
                log_reports.enqueue(service, actor, value.ref, units=state.get("units", "metric"))
                result = log_reports.generate(service, actor, value.ref)
                results.append({"id": value.ref.id, "revision": result.sha256, "ok": True})
            except (OSError, ValueError, RuntimeError) as exc:
                try:
                    log_reports.failed(service, actor, value.ref, str(exc))
                except (OSError, ValueError, RuntimeError):
                    LOG.warning("Could not save report failure for %s; continuing with other logs", value.ref.id)
                LOG.warning("Report generation deferred for %s: %s", value.ref.id, type(exc).__name__)
                results.append({"id": value.ref.id, "ok": False, "error": type(exc).__name__})
    return results


def start(root, *, interval=60, key_path=None):
    stop = threading.Event()
    def work():
        while not stop.is_set():
            try:
                run_once(root, key_path=key_path)
            except (OSError, ValueError, RuntimeError):
                LOG.exception("Report worker deferred; canonical source records are retained")
            stop.wait(interval)
    worker = threading.Thread(target=work, name="fred-log-reports", daemon=True)
    worker.start()
    return stop
