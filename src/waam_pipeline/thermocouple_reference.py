from __future__ import annotations

from collections import deque
import datetime as dt
import hashlib
import json
import math
import re
import threading
import time

MAX_BODY = 4096
_KEYS = frozenset({"time", "sample_time", "generation", "device", "channel", "tc_type", "units",
                   "temperature_c", "uncertainty_c", "quality", "detail", "acquisition_counter",
                   "response_counter", "raw_sha256", "calibration_sha256", "conversion"})
_QUALITY = frozenset({"ok", "provisional", "startup_queue", "invalid_clipped", "invalid_sensor", "invalid_clock"})
_LOCK = threading.RLock()
_RING: deque[dict] = deque(maxlen=180)
_LATEST: dict | None = None


def _moment(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("invalid thermocouple timestamp")
    try:
        result = dt.datetime.fromisoformat(value)
        if result.utcoffset() is None:
            raise ValueError
        return result.astimezone(dt.timezone.utc)
    except ValueError:
        raise ValueError("invalid thermocouple timestamp") from None


def _text(value, maximum):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError("invalid thermocouple description")
    return value.strip()


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise ValueError("invalid thermocouple number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError("invalid thermocouple number") from None
    if not math.isfinite(number) or not low <= number <= high:
        raise ValueError("invalid thermocouple number")
    return number


def validate(obj):
    if not isinstance(obj, dict) or set(obj) != _KEYS:
        raise ValueError("invalid thermocouple fields")
    result = dict(obj)
    for field in ("time", "sample_time"):
        result[field] = _moment(obj[field]).isoformat(timespec="microseconds")
    lag = (_moment(result["time"]) - _moment(result["sample_time"])).total_seconds()
    if not 0 <= lag <= 10:
        raise ValueError("thermocouple sample time is outside its cell push window")
    if obj["channel"] != "T4" or obj["tc_type"] != "K" or obj["units"] != "C":
        raise ValueError("SAP reference requires T4, Type K and Celsius")
    if not isinstance(obj["quality"], str) or obj["quality"] not in _QUALITY:
        raise ValueError("invalid thermocouple quality")
    for field, length in (("generation", 32), ("raw_sha256", 64), ("calibration_sha256", 64)):
        if not isinstance(obj[field], str) or re.fullmatch("[0-9a-f]{" + str(length) + "}", obj[field]) is None:
            raise ValueError("invalid thermocouple provenance")
    device = obj["device"]
    if not isinstance(device, dict) or set(device) != {"model", "serial", "mac", "firmware"}:
        raise ValueError("invalid thermocouple device")
    result["device"] = {key: _text(device[key], 80) for key in device}
    if re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", device["mac"]) is None:
        raise ValueError("invalid thermocouple MAC")
    for field in ("acquisition_counter", "response_counter"):
        if type(obj[field]) is not int or not 0 <= obj[field] < 2 ** 32:
            raise ValueError("invalid thermocouple counter")
    result["temperature_c"] = (None if obj["temperature_c"] is None and obj["quality"].startswith("invalid_")
                               else _number(obj["temperature_c"], -270, 2500))
    result["uncertainty_c"] = None if obj["uncertainty_c"] is None else _number(obj["uncertainty_c"], 0, 100)
    result["conversion"] = _text(obj["conversion"], 120)
    result["detail"] = _text(obj["detail"], 500)
    return result


def _seconds(now):
    return time.time() if now is None else (now.timestamp() if isinstance(now, dt.datetime) else float(now))


def _age(sample, now):
    lag = (_moment(sample["time"]) - _moment(sample["sample_time"])).total_seconds()
    return max(0.0, _seconds(now) - sample["received_at"] + lag)


def store_live(obj, now=None):
    global _LATEST
    sample = validate(obj)
    digest = {key: value for key, value in sample.items() if key != "time"}
    sample["id"] = hashlib.sha256(json.dumps(digest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with _LOCK:
        previous = _LATEST
        same_source = previous is not None and all(sample[key] == previous[key] for key in ("generation", "device"))

        if same_source and (sample["acquisition_counter"] <= previous["acquisition_counter"]
                            or _moment(sample["sample_time"]) <= _moment(previous["sample_time"])):
            if sample["quality"].startswith("invalid_"):
                sample.update(received_at=previous["received_at"], advancing=False)
                _LATEST = sample
                _RING.append(sample)
                return {"ok": True, "accepted": True, "sample_id": sample["id"]}
            return {"ok": True, "accepted": False, "reason": "nonadvancing thermocouple capture"}
        sample["advancing"] = same_source
        sample["received_at"] = _seconds(now)
        _LATEST = sample
        _RING.append(sample)
    return {"ok": True, "accepted": True, "sample_id": sample["id"]}


def snapshot(identifier, now=None):
    with _LOCK:
        if (_LATEST is None or _age(_LATEST, now) >= 3 or not _LATEST["advancing"]
                or _LATEST["quality"] not in ("ok", "provisional")):
            return None
        sample = next((row for row in _RING if row["id"] == identifier), None)
        if sample is None or _age(sample, now) >= 3 or not sample["advancing"]:
            return None
        if any(sample[key] != _LATEST[key] for key in ("generation", "device")):
            return None
        if sample["quality"] not in ("ok", "provisional"):
            return None
        return {key: value for key, value in sample.items() if key != "received_at"}


def view(now=None):
    with _LOCK:
        if _LATEST is None:
            return {"available": False, "stale": True, "recordable": False, "age_s": None}
        sample = {key: value for key, value in _LATEST.items() if key != "received_at"}
        age = _age(_LATEST, now)
        sample.update(available=True, age_s=round(age, 3), stale=age >= 3,
                      recordable=age < 3 and sample["advancing"] and sample["quality"] in ("ok", "provisional"))
        return sample


def mark_unavailable(detail="Logger disconnected"):

    global _LATEST
    with _LOCK:
        if _LATEST is not None:
            _LATEST = {**_LATEST,"quality":"invalid_sensor","advancing":False,"detail":detail[:500]}
