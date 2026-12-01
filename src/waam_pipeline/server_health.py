from __future__ import annotations

import datetime
import os
from pathlib import Path
import shutil
import time
from typing import Any


def _read_kib_field(path: Path, prefix: str) -> int | None:
    try:
        with path.open("r", encoding="ascii", errors="replace") as f:
            for line in f:
                if line.startswith(prefix):
                    parts = line.split()
                    if len(parts) == 3 and parts[1].isdigit() and parts[2] == "kB":
                        return int(parts[1]) * 1024
    except (OSError, ValueError):
        pass
    return None


def snapshot(
    saves: Path,
    *,
    busy_workers: int | None,
    worker_limit: int,
    cell_online: bool | None,
    heartbeat_age_s: float | None,
) -> dict[str, Any]:
    sampled_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    cpu_count = os.cpu_count()

    try:
        load_1m: float | None = float(os.getloadavg()[0])
    except (AttributeError, OSError):
        load_1m = None

    try:
        usage = shutil.disk_usage(saves)
        disk_free_bytes: int | None = usage.free
        disk_total_bytes: int | None = usage.total
    except OSError:
        disk_free_bytes = None
        disk_total_bytes = None

    process_rss_bytes = _read_kib_field(Path("/proc/self/status"), "VmRSS:")
    ram_available_bytes = _read_kib_field(Path("/proc/meminfo"), "MemAvailable:")
    ram_total_bytes = _read_kib_field(Path("/proc/meminfo"), "MemTotal:")

    return {
        "sampled_at": sampled_at,
        "busy_workers": busy_workers,
        "worker_limit": worker_limit,
        "cpu_count": cpu_count,
        "load_1m": load_1m,
        "process_rss_bytes": process_rss_bytes,
        "ram_available_bytes": ram_available_bytes,
        "ram_total_bytes": ram_total_bytes,
        "disk_free_bytes": disk_free_bytes,
        "disk_total_bytes": disk_total_bytes,
        "cell_online": cell_online,
        "heartbeat_age_s": heartbeat_age_s,
        "process_cpu_seconds": time.process_time(),
        "monotonic_seconds": time.monotonic(),
    }
