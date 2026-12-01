from __future__ import annotations

from collections import deque
import csv
import datetime as dt
import hashlib
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
import time

MAX_ROWS = 43_200
MAX_CAPTURE_BYTES = 64 * 1024**2
MAX_TOTAL_BYTES = 1024**3
RESERVE_BYTES = 1024**3
MAX_CAPTURES = 128
_LOCK = threading.RLock()
_LATEST = None
_RECENT = deque(maxlen=600)
FIELDS = (
    "cell_time_utc",
    "thermocouple_time_utc",
    "camera_time_utc",
    "t4_c",
    "camera_c",
    "delta_camera_minus_t4_c",
    "time_offset_s",
    "reference_quality",
    "uncertainty_c",
    "acquisition_counter",
    "response_counter",
    "sample_id",
    "generation",
    "logger_serial",
    "logger_mac",
    "conversion",
    "raw_sha256",
    "calibration_sha256",
    "camera_serial",
    "camera_seq",
    "settings_hash",
    "pixels_sha256",
    "camera_valid",
    "nuc",
    "settling",
    "emissivity",
    "reflected_c",
    "atmospheric_c",
    "distance_m",
    "humidity",
    "controller_connected",
    "job",
    "line",
    "running",
    "hold",
    "arc_on",
    "assessment",
    "exclusion_reason",
)


def _now(now=None):
    return time.time() if now is None else float(now)


def _stamp(value):
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat(
        timespec="microseconds"
    )


def _epoch(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Invalid cell timestamp")
    result = dt.datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("Cell timestamps require an offset")
    return result.timestamp()


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def validate_envelope(obj):
    if not isinstance(obj, dict) or set(obj) != {
        "time",
        "observation",
        "camera",
        "devices",
    }:
        raise ValueError("Invalid instrument observation")
    _epoch(obj["time"])
    devices = obj["devices"]
    if not isinstance(devices, list) or len(devices) > 3:
        raise ValueError("Invalid connected devices")
    roles = set()
    for device in devices:
        if not isinstance(device, dict) or set(device) != {
            "role",
            "state",
            "interface",
            "address",
            "detail",
        }:
            raise ValueError("Invalid device status")
        role = device["role"]
        if role not in ("camera", "thermocouple", "controller") or role in roles:
            raise ValueError("Invalid or duplicate device role")
        roles.add(role)
        if device["state"] not in (
            "waiting",
            "connected",
            "disconnected",
            "conflict",
            "blocked",
        ):
            raise ValueError("Invalid connection state")
        if device["interface"] is not None and (
            not isinstance(device["interface"], str)
            or re.fullmatch(r"[A-Za-z0-9_.:-]{1,32}", device["interface"]) is None
        ):
            raise ValueError("Invalid interface")
        if device["address"] is not None:
            if not isinstance(device["address"], str):
                raise ValueError("Invalid instrument address")
            ipaddress.IPv4Address(device["address"])
        if not isinstance(device["detail"], str) or len(device["detail"]) > 240:
            raise ValueError("Invalid connection detail")
    camera = obj["camera"]
    expected = {
        "time",
        "seq",
        "centre_mean_c",
        "valid",
        "nuc",
        "settling",
        "frame_age_s",
        "serial",
        "settings_hash",
        "pixels_sha256",
        "case",
        "emissivity",
        "reflected_c",
        "atmospheric_c",
        "distance_m",
        "humidity",
        "controller_connected",
        "job",
        "line",
        "running",
        "hold",
        "arc_on",
    }
    if camera is not None:
        if not isinstance(camera, dict) or set(camera) != expected:
            raise ValueError("Invalid camera observation")
        lag = _epoch(obj["time"]) - _epoch(camera["time"])
        if not -1 <= lag <= 86400:
            raise ValueError("Invalid camera sample age")
        if (
            type(camera["seq"]) is not int
            or camera["seq"] < 0
            or type(camera["case"]) is not int
            or not 0 <= camera["case"] <= 10
        ):
            raise ValueError("Invalid camera sequence or case")
        if (
            type(camera["valid"]) is not bool
            or type(camera["settling"]) is not bool
            or (camera["nuc"] is not None and type(camera["nuc"]) is not bool)
        ):
            raise ValueError("Invalid camera validity flags")
        if camera["centre_mean_c"] is not None and not (
            _finite(camera["centre_mean_c"]) and -300 <= camera["centre_mean_c"] <= 2500
        ):
            raise ValueError("Invalid camera temperature")
        if (
            not _finite(camera["frame_age_s"])
            or not 0 <= camera["frame_age_s"] <= 86400
        ):
            raise ValueError("Invalid camera age")
        if (
            not isinstance(camera["serial"], str)
            or re.fullmatch(r"[A-Za-z0-9-]{1,64}", camera["serial"]) is None
        ):
            raise ValueError("Invalid camera serial")
        for key, length in (("settings_hash", 16), ("pixels_sha256", 64)):
            if (
                not isinstance(camera[key], str)
                or re.fullmatch("[0-9a-f]{" + str(length) + "}", camera[key]) is None
            ):
                raise ValueError("Invalid camera provenance")
        for key, low, high in (
            ("emissivity", 0.05, 1),
            ("reflected_c", -40, 100),
            ("atmospheric_c", -40, 100),
            ("distance_m", 0.1, 100),
            ("humidity", 0, 1),
        ):
            if not _finite(camera[key]) or not low <= camera[key] <= high:
                raise ValueError("Invalid camera settings")
        if camera["valid"] and (
            camera["nuc"] is not False
            or camera["settling"]
            or camera["frame_age_s"] > 3
            or camera["centre_mean_c"] is None
            or lag > 3
        ):
            raise ValueError("Invalid frame cannot be called valid")
        for field in ("controller_connected", "running", "hold", "arc_on"):
            if camera[field] is not None and type(camera[field]) is not bool:
                raise ValueError("Invalid existing controller status")
        if camera["job"] is not None and (
            not isinstance(camera["job"], str)
            or len(camera["job"]) > 64
            or not camera["job"].isprintable()
        ):
            raise ValueError("Invalid existing job name")
        if camera["line"] is not None and (
            type(camera["line"]) is not int or not 0 <= camera["line"] < 2**31
        ):
            raise ValueError("Invalid existing job line")
    observation = obj["observation"]
    if observation is not None and (
        not isinstance(observation, dict) or "time" in observation
    ):
        raise ValueError("Invalid thermocouple observation")
    return obj


def _root(saves):
    root = Path(saves) / "_cell" / "reference-captures"
    for path in (Path(saves), Path(saves) / "_cell", root):
        if path.is_symlink():
            raise OSError("Reference capture path is not a directory")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _read(path, default=None):
    if path.is_symlink():
        raise OSError("Reference capture file is a link")
    try:
        if path.stat().st_size > 64 * 1024:
            raise OSError("Reference capture metadata is too large")
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write(path, value):
    if path.is_symlink():
        raise OSError("Reference capture file is a link")
    pending = path.with_suffix(".tmp")
    descriptor = os.open(
        pending,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)


def _capture_path(root, identifier):
    if (
        not isinstance(identifier, str)
        or re.fullmatch(r"[0-9a-f]{32}", identifier) is None
    ):
        raise ValueError("Invalid capture identifier")
    path = root / identifier
    if path.is_symlink():
        raise OSError("Reference capture directory is a link")
    return path


def _active(root, now):
    control = _read(root / "control.json", {})
    identifier = control.get("active")
    if identifier is None:
        return None
    path = _capture_path(root, identifier)
    meta = _read(path / "capture.json")
    if meta is None:
        raise OSError("Active capture metadata is unavailable")
    if meta["state"] == "recording" and now >= _epoch(meta["stop_at_utc"]):
        meta.update(
            state="complete", finished_utc=_stamp(now), reason="duration_complete"
        )
        _write(path / "capture.json", meta)
        _write(root / "control.json", {"active": None})
    return meta if meta["state"] == "recording" else None


def control(saves, actor, obj, now=None):
    moment = _now(now)
    if (
        not isinstance(actor, str)
        or not actor
        or len(actor) > 254
        or not isinstance(obj, dict)
    ):
        raise ValueError("Invalid capture request")
    with _LOCK:
        root = _root(saves)
        active = _active(root, moment)
        if set(obj) == {"action", "label", "hours"} and obj["action"] == "start":
            if active:
                raise ValueError("A capture is already recording")
            if (
                not isinstance(obj["label"], str)
                or not obj["label"].strip()
                or len(obj["label"]) > 100
            ):
                raise ValueError("Name the capture with at most 100 characters")
            if not _finite(obj["hours"]) or not 0 < obj["hours"] <= 12:
                raise ValueError("Choose a capture duration up to 12 hours")
            directories = list(root.glob("[0-9a-f]" * 32))
            if (
                len(directories) >= MAX_CAPTURES
                or sum(p.stat().st_size for p in root.glob("*/observations.csv"))
                >= MAX_TOTAL_BYTES
                or shutil.disk_usage(root).free < RESERVE_BYTES
            ):
                raise OSError(
                    "Capture storage limit reached; preserve/export existing recordings first"
                )
            identifier = secrets.token_hex(16)
            path = _capture_path(root, identifier)
            path.mkdir(mode=0o700)
            meta = {
                "id": identifier,
                "label": obj["label"].strip(),
                "state": "recording",
                "by": actor,
                "started_utc": _stamp(moment),
                "stop_at_utc": _stamp(moment + obj["hours"] * 3600),
                "rows": 0,
                "reason": None,
                "assessment": "observations_only_no_calibration_acceptance",
            }
            _write(path / "capture.json", meta)
            _write(root / "control.json", {"active": identifier})
            return meta
        if set(obj) == {"action", "id"} and obj["action"] == "stop":
            path = _capture_path(root, obj["id"])
            meta = _read(path / "capture.json")
            if meta is None:
                raise ValueError("Capture not found")
            if meta["state"] == "recording":
                meta.update(
                    state="complete",
                    finished_utc=_stamp(moment),
                    stopped_by=actor,
                    reason="operator_stopped",
                )
                _write(path / "capture.json", meta)
            if active and active["id"] == meta["id"]:
                _write(root / "control.json", {"active": None})
            return meta
        raise ValueError("Invalid capture action")


def observe(saves, cell_time, camera, devices, reference, now=None):
    global _LATEST
    moment = _now(now)
    row = dict.fromkeys(FIELDS, None)
    row.update(
        cell_time_utc=cell_time,
        assessment="observation_only_no_tolerance_verdict",
        reference_quality="missing",
    )
    reasons = []
    if reference is not None:
        row.update(
            thermocouple_time_utc=reference["sample_time"],
            t4_c=reference["temperature_c"],
            reference_quality=reference["quality"],
            uncertainty_c=reference["uncertainty_c"],
            sample_id=reference["id"],
        )
        for key in (
            "generation",
            "acquisition_counter",
            "response_counter",
            "conversion",
            "raw_sha256",
            "calibration_sha256",
        ):
            row[key] = reference[key]
        row.update(
            logger_serial=reference["device"]["serial"],
            logger_mac=reference["device"]["mac"],
        )
        if not reference["recordable"]:
            reasons.append("reference_unavailable_or_not_advancing")
        if reference["quality"] not in ("ok", "provisional"):
            reasons.append("reference_" + reference["quality"])
    else:
        reasons.append("reference_missing")
    if camera is not None:
        row.update(
            camera_time_utc=camera["time"],
            camera_c=camera["centre_mean_c"],
            camera_serial=camera["serial"],
            camera_seq=camera["seq"],
            camera_valid=camera["valid"],
        )
        for key in (
            "settings_hash",
            "pixels_sha256",
            "nuc",
            "settling",
            "emissivity",
            "reflected_c",
            "atmospheric_c",
            "distance_m",
            "humidity",
            "controller_connected",
            "job",
            "line",
            "running",
            "hold",
            "arc_on",
        ):
            row[key] = camera[key]
        if not camera["valid"]:
            reasons.append("camera_invalid")
        if reference is not None:
            skew = _epoch(camera["time"]) - _epoch(reference["sample_time"])
            row["time_offset_s"] = round(skew, 6)
            if abs(skew) > 1.5:
                reasons.append("camera_time_gap")
    else:
        reasons.append("camera_missing")
    if not reasons and _finite(row["camera_c"]) and _finite(row["t4_c"]):
        row["delta_camera_minus_t4_c"] = round(row["camera_c"] - row["t4_c"], 4)
    row["exclusion_reason"] = ";".join(reasons)
    with _LOCK:
        if (
            _LATEST is not None
            and camera is not None
            and _LATEST["row"]["cell_time_utc"] != cell_time
            and _LATEST["row"]["camera_seq"] == row["camera_seq"]
            and _LATEST["row"]["camera_time_utc"] == row["camera_time_utc"]
        ):
            row["delta_camera_minus_t4_c"] = None
            row["exclusion_reason"] = ";".join(
                filter(None, (row["exclusion_reason"], "camera_not_advancing"))
            )
        _LATEST = {"row": row, "devices": devices, "received_at": moment}
        _RECENT.append(row)
        root = _root(saves)
        active = _active(root, moment)
        if active is None:
            return None
        path = _capture_path(root, active["id"])
        destination = path / "observations.csv"
        if destination.is_symlink():
            raise OSError("Capture file is a link")
        size = destination.stat().st_size if destination.exists() else 0
        if (
            active["rows"] >= MAX_ROWS
            or size >= MAX_CAPTURE_BYTES
            or shutil.disk_usage(root).free < RESERVE_BYTES
        ):
            active.update(
                state="storage_full",
                finished_utc=_stamp(moment),
                reason="capture_storage_limit",
            )
            _write(path / "capture.json", active)
            _write(root / "control.json", {"active": None})
            return None
        key = hashlib.sha256(
            json.dumps(row, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        if key != active.get("last_row_hash"):
            descriptor = os.open(
                destination,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(descriptor, "a", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=FIELDS)
                if size == 0:
                    writer.writeheader()
                writer.writerow(row)
                stream.flush()
                os.fsync(stream.fileno())
            active.update(
                rows=active["rows"] + 1, last_row_hash=key, last_cell_time_utc=cell_time
            )
            _write(path / "capture.json", active)
        return {
            **{key: active[key] for key in ("id", "stop_at_utc")},
            "remaining_s": max(0, _epoch(active["stop_at_utc"]) - moment),
        }


def view(saves, now=None):
    moment = _now(now)
    with _LOCK:
        root = _root(saves)
        active = _active(root, moment)
        captures = []
        for path in list(root.glob("[0-9a-f]" * 32))[:MAX_CAPTURES]:
            meta = _read(_capture_path(root, path.name) / "capture.json")
            if meta:
                captures.append(meta)
        captures.sort(key=lambda m: m["started_utc"], reverse=True)
        latest = (
            None
            if _LATEST is None
            else {key: value for key, value in _LATEST.items() if key != "received_at"}
        )
        return {
            "active": active,
            "captures": captures,
            "latest": latest,
            "recent": list(_RECENT),
            "stale": _LATEST is None or moment - _LATEST["received_at"] >= 3,
        }


def csv_data(saves, identifier):
    with _LOCK:
        path = _capture_path(_root(saves), identifier)
        if _read(path / "capture.json") is None:
            raise ValueError("Capture not found")
        source = path / "observations.csv"
        if source.is_symlink():
            raise OSError("Capture file is a link")
        if not source.exists():
            output = io.StringIO()
            csv.writer(output).writerow(FIELDS)
            return output.getvalue().encode()
        if source.stat().st_size > MAX_CAPTURE_BYTES + 32 * 1024:
            raise OSError("Capture exceeds export limit")
        return source.read_bytes()
