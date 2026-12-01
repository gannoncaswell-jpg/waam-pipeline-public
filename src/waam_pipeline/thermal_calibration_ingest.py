from __future__ import annotations

from array import array
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import sys
import zlib

from . import cell_arc_log, cell_thermal, thermal_calibration as tc
from . import thermal_calibration_store as store
from .job_archive import safe_read


def moment(value, zone=None):
    parsed = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        if zone is None:
            raise ValueError("capture time has no recorded timezone")
        parsed = parsed.replace(tzinfo=zone)
    return parsed.timestamp()


def serial(settings):
    value = settings.get("serial")
    if isinstance(value, str) and value.strip():
        return value.strip()
    camera = settings.get("camera")
    match = re.search(r"\bs/n\s+([A-Za-z0-9-]+)", camera) if isinstance(camera, str) else None
    return match.group(1) if match else ""


def configuration(settings):
    return hashlib.sha256(store._bytes({key: settings.get(key) for key in
        ("emissivity", "reflected_k", "atmospheric_k", "distance_m", "humidity", "ir_format")})).hexdigest()


def _still_since(samples, before, after):
    earlier = [(t, on) for t, on in samples if before - 90 <= t <= after]
    if not earlier or earlier[-1][0] < after - 2 or earlier[-1][1] is not False:
        return None
    start, previous = None, None
    for t, on in earlier:


        if (previous is not None and t - previous > 5
                and not (before <= previous <= t <= after and t - previous <= 15)):
            start = None
        if on is not False:
            start = None
        elif start is None:
            start = t
        previous = t


    return start if start is not None and before - start >= 60 else None


def _correct(frames):
    before = [f for f in frames if f.at < f.switch_at]
    after = [f for f in frames if f.at >= f.switch_at]
    pairs = tc.pairs_at_switch(before, after)
    if not pairs:
        raise ValueError("no valid still-scene pair within 15 seconds after seven-second exclusion")
    later = []
    for frame in sorted(after, key=lambda f: f.at):
        if (frame.at > pairs[0].after_at and frame.case == 1
                and (not later or frame.at - later[-1].at >= 3)
                and frame.at <= pairs[0].after_at + 30):
            later.append(frame)
    return tc.correct_pairs(pairs, later)


def _db_frames(connection, run, switch):
    from .interpass_camera import _decode_raw16_png
    scope = run["runlog_run_id"] or "recording:" + run["run_key"]
    if run["runlog_run_id"]:
        linked = connection.execute("SELECT id FROM runs WHERE runlog_run_id = ?",
                                    (run["runlog_run_id"],)).fetchall()
        ids = [r["id"] for r in linked]
    else:
        ids = [run["id"]]
    if len(ids) > 500:
        raise ValueError("too many recordings in calibration scope")
    placeholders = ",".join("?" for _ in ids)
    when = moment(switch["t"])
    low = cell_thermal._iso(dt.datetime.fromtimestamp(when - 90, dt.timezone.utc))
    high = cell_thermal._iso(dt.datetime.fromtimestamp(when + 50, dt.timezone.utc))
    samples = [(moment(r["at"]), None if r["arc_on"] is None else bool(r["arc_on"])) for r in connection.execute(
        "SELECT at, arc_on FROM samples WHERE run_id IN (" + placeholders + ") "
        "AND at >= ? AND at <= ? ORDER BY at LIMIT 5000", (*ids, low, high))]
    frame_low = cell_thermal._iso(dt.datetime.fromtimestamp(when - 15, dt.timezone.utc))
    rows = connection.execute(
        "SELECT f.*, b.content, s.range_case, s.settling, p.settings AS settings_record "
        "FROM thermal_frames f JOIN files b ON b.sha256=f.frame_sha "
        "JOIN thermal_stats s ON s.run_id=f.run_id AND s.t=f.captured_at "
        "AND s.settings=f.settings AND s.roi='frame' "
        "JOIN thermal_settings p ON p.run_id=f.run_id AND p.hash=f.settings "
        "WHERE f.run_id IN (" + placeholders + ") AND f.captured_at >= ? "
        "AND f.captured_at <= ? ORDER BY f.captured_at LIMIT 1024", (*ids, frame_low, high)).fetchall()
    frames = []
    for row in rows:
        at = moment(row["captured_at"])
        if not when - 15 <= at <= when + 50:
            continue
        settings = cell_thermal._json_value(row["settings_record"])
        if settings.get("ir_format") != "TemperatureLinear100mK" or not serial(settings):
            continue
        body = bytes(row["content"])
        if hashlib.sha256(body).hexdigest() != row["frame_sha"]:
            raise ValueError("stored raw PNG hash differs")
        width, height, pixels = _decode_raw16_png(body)
        counts = array("H", (p for line in pixels for p in line))
        if sys.byteorder != "little":
            counts.byteswap()
        raw = counts.tobytes()
        still = _still_since(samples, min(at, when - .001), max(at, when))
        frames.append(tc.Frame(at, row["range_case"], raw, hashlib.sha256(raw).hexdigest(),
            serial(settings), settings["emissivity"], row["settings"], configuration(settings),
            str(row["run_id"]), scope, when, switch["reason"], bool(row["settling"]), still,
            width=width, height=height))

    before = [f for f in frames if f.at < when]
    after = [f for f in frames if f.at >= when + tc.SETTLE_S]
    if before and after:
        from dataclasses import replace
        since = _still_since(samples, max(f.at for f in before), min(f.at for f in after))
        frames = [replace(f, still_since=since if _still_since(samples,
                  max(b.at for b in before), max(f.at, when)) == since else None) for f in frames]
    return frames


def _commit():
    from .backends.jbi import _git_sha
    return _git_sha() or "unknown"


def fit_runs(saves: Path, run_ids) -> dict:
    if not isinstance(run_ids, (list, tuple)) or not 1 <= len(run_ids) <= 500:
        raise ValueError("select 1-500 recording IDs or build IDs")
    candidates, issues = set(), []
    existing = {row["id"] for row in store.view(saves)["switches"]}
    with cell_arc_log._LOCK, cell_arc_log._database(saves, read_only=True) as connection:
        selected = {}
        for identifier in run_ids:
            text = str(identifier)
            column = "id" if text.isdigit() else "run_key" if re.fullmatch(r"[0-9a-f]{32}", text) else "runlog_run_id"
            for run in connection.execute("SELECT * FROM runs WHERE " + column + " = ?",
                                          (int(text) if column == "id" else text,)):
                selected[run["id"]] = dict(run)
        if not selected:
            raise ValueError("no matching recordings")
        for run in selected.values():
            for switch in connection.execute(
                "SELECT * FROM thermal_ranges WHERE run_id = ? AND range_case=1 "
                "AND reason IN ('cooled','under 320') ORDER BY t", (run["id"],)):
                try:
                    pairs = _correct(_db_frames(connection, run, switch))
                    if pairs and pairs[0].evidence["id"] in existing:
                        continue
                    result = store.extend(saves, pairs, commit=_commit())
                    if result["candidate"]:
                        candidates.add(result["candidate"])
                except (ValueError, OSError) as exc:
                    issues.append({"run_id": run["id"], "switch_at": str(switch["t"]), "reason": str(exc)})
    if candidates or issues:
        store.diagnostics(saves, issues)
    live = {r["id"] for r in store.view(saves)["candidates"]}
    return {"candidates": sorted(candidates & live), "diagnostics": issues}


def fit_originals(saves: Path, source: Path, names, *, scope: str):


    if not isinstance(scope, str) or not scope.strip() or len(scope) > 200:
        raise ValueError("historical import requires an explicit build scope")
    rows, switches, samples, bindings = [], [], [], []
    for name in names:
        if not isinstance(name, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,150}", name) is None:
            raise ValueError("invalid source recording name")
        folder = Path(source) / name
        source_settings = safe_read(folder / "settings.json", 65536)
        settings = json.loads(source_settings)
        zone = dt.datetime.fromisoformat(settings["run"]["started"]).tzinfo
        camera = settings["camera"]
        identity = serial(camera)
        if not identity or camera.get("IRFormat") != "TemperatureLinear100mK" or zone is None:
            raise ValueError("original recording lacks serial, units, or timezone")
        optics = {"serial": identity, "emissivity": camera["ObjectEmissivity"],
                  "reflected_k": camera["ReflectedTemperature"], "atmospheric_k": camera["AtmosphericTemperature"],
                  "distance_m": camera["ObjectDistance"], "humidity": camera["RelativeHumidity"],
                  "ir_format": camera["IRFormat"]}
        key = settings["run"].get("run_key")
        if not isinstance(key, str) or re.fullmatch(r"[0-9a-f]{32}", key) is None:
            raise ValueError("original recording lacks a valid run key")
        bindings.append({"run_key": key, "serial": identity, "emissivity": optics["emissivity"],
                         "recording": name, "settings_sha256": hashlib.sha256(source_settings).hexdigest()})
        for line in safe_read(folder / "index.jsonl", store.MAX_BYTES).splitlines():
            row = json.loads(line)
            at = moment(row["t"], zone)
            samples.append((at, row.get("arc_on")))
            rows.append((at, folder, row, optics))
        ranges = folder / "range.jsonl"
        if ranges.exists():
            switches.extend((moment(r["t"], zone), r["reason"]) for r in
                (json.loads(line) for line in safe_read(ranges, 1024 * 1024).splitlines())
                if r.get("case") == 1 and r.get("reason") in ("cooled", "under 320"))
    samples.sort(key=lambda row: row[0])
    candidates, issues = set(), []
    for when, reason in sorted(set(switches)):
        selected = [row for row in rows if when - 15 <= row[0] <= when + 50]
        before = [r[0] for r in selected if r[0] < when and r[2].get("case") == 2]
        after = [r[0] for r in selected if r[0] >= when + tc.SETTLE_S and r[2].get("case") == 1]
        if not before or not after:
            issues.append({"switch_at": when, "reason": "missing source frame coverage"})
            continue
        since = _still_since(samples, max(before), min(after))
        frames, missing = [], 0
        for at, folder, row, optics in selected:
            filename = row.get("file", "")
            if not re.fullmatch(r"[0-9]+\.u16\.z", filename):
                continue
            try:
                packed = safe_read(folder / "frames" / filename, 512 * 1024)
            except FileNotFoundError:
                missing += 1
                continue
            decoder = zlib.decompressobj()
            raw = decoder.decompress(packed, 153601)
            if len(raw) != 153600 or not decoder.eof or decoder.unused_data:
                raise ValueError("original Mono16 frame is invalid")
            settings_hash = hashlib.sha256(store._bytes({**optics, "case": row["case"]})).hexdigest()[:16]
            frames.append(tc.Frame(at, row["case"], raw, hashlib.sha256(raw).hexdigest(), optics["serial"],
                optics["emissivity"], settings_hash, configuration(optics), folder.name, scope, when, reason,
                bool(row.get("settling")), since if (row.get("arc_on") is False
                    and _still_since(samples, max(before), max(at, min(after))) == since) else None,
                recording_identities=tuple(bindings)))
        if missing:
            issues.append({"switch_at": when, "reason": f"{missing} original frames unavailable"})
        try:
            result = store.extend(saves, _correct(frames), commit=_commit())
            if result["candidate"]:
                candidates.add(result["candidate"])
        except ValueError as exc:
            issues.append({"switch_at": when, "reason": str(exc)})
    store.diagnostics(saves, issues)

    live = {r["id"] for r in store.view(saves)["candidates"]}
    return {"candidates": sorted(candidates & live), "diagnostics": issues}
