from __future__ import annotations

import csv
import datetime as dt
from decimal import Decimal
import io
import json
import math
from pathlib import PurePosixPath

from . import cell_arc_log, human_log_compat as compat, record_store as records, run_log_store, run_packets, runs, weld_evidence
from . import run_history, weld_data_log
from .job_archive import safe_read

IDENTITY = ("run_log_id", "run_id", "artifact_id", "execution_id", "pass_id", "physical_layer", "bead_label")
MAX_CAPTURE_BYTES = 256 * 1024 * 1024
MAX_CAPTURE_SAMPLES = 250000
TABLES = {"thermal_stats": "thermal_frames", "thermal_cooling": "thermal_cooling",
          "thermal_frames": "thermal_frame_files", "thermal_ranges": "thermal_ranges",
          "thermal_runs": "thermal_runs", "thermal_settings": "thermal_settings", "var_changes": "var_positions"}


def _plain(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def tabular(rows, columns=()):
    fields = list(dict.fromkeys([*columns, *(key for row in rows for key in row)]))
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=fields)
    writer.writeheader()
    for row in map(_plain, rows):
        writer.writerow({key: json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
                         if isinstance(value, (dict, list)) else value for key, value in row.items()})
    return out.getvalue().encode("utf-8-sig")


def _put(files, name, body, expected=None):
    if not body:
        return
    if expected is not None and records._sha(body) != expected:
        raise records.RecoveryRequired("Report source failed its stored checksum: " + name)
    if name in files and files[name] != body:
        raise records.RecoveryRequired("Report source names collide")
    if len(body) > records.MAX_ASSET_BYTES:
        raise records.QuotaExceeded("A report source exceeds the individual file limit; original evidence is retained.")
    if sum(map(len, files.values())) - len(files.get(name, b"")) + len(body) > MAX_CAPTURE_BYTES:
        raise records.QuotaExceeded("This report exceeds the bounded capture size; original evidence and the prior report are retained.")
    files[name] = body


def _prefix(log, archive, execution=None):
    return {"run_log_id": log, "run_id": archive, "artifact_id": None, "execution_id": execution,
            "pass_id": None, "physical_layer": None, "bead_label": None}


def _scale(scales, channel):
    value = scales.get(channel) if isinstance(scales, dict) else None
    return value if type(value) in (int, float) and math.isfinite(value) and 0 < value < 1e6 else None


def _width_sources(root, actor, archive, amendment, files):

    folder = runs._folder(root, archive["workspace"], archive["run"])
    retained = {item["file"]["name"]: item["asset"] for item in amendment.record["data"]["assets"]} if amendment else {}
    for collection in ("width_plans", "width_calibrations", "width_observations"):
        for entry in archive.get(collection) or []:
            source = entry["source"]
            name = source["file"]
            matches = [item for item in archive["files"] if item["name"] == name]
            item = matches[0] if len(matches) == 1 else None
            if (not runs.valid_file_name(archive["run"], name) or not item or item["kind"] != "ATTACH"
                    or item["sha256"] != source["sha256"]):
                raise records.RecoveryRequired("Width evidence does not match this run's retained attachment.")
            if name in retained:
                store = run_history.store_for(root, archive["workspace"], actor)
                owner, path = store._asset_path(retained[name])
                if owner != amendment.ref:
                    raise records.RecoveryRequired("Width evidence belongs to a different run.")
                body = safe_read(path, records.MAX_ASSET_BYTES)
                if len(body) != retained[name]["byte_length"] or records._sha(body) != retained[name]["sha256"]:
                    raise records.RecoveryRequired("Width evidence failed its immutable asset check.")
            else:
                body = safe_read(folder / name, runs.MAX_FILE_BYTES)
            if len(body) != item["bytes"]:
                raise records.RecoveryRequired("Width evidence differs from its stored size.")
            _put(files, "originals/archives/" + archive["run"] + "/" + name, body, source["sha256"])


def capture(service, actor, value):


    root, log_id = service.store.root, value.ref.id
    record = compat.projection(service, actor, value)
    files, sources, datasets = {}, [], {name: [] for name in (
        "passes", "cell_samples", "arc_segments", "camera_temps", "events", "cycles", "manual", *TABLES.values())}
    _put(files, "raw/log_revision.json", records._json(value.record))
    _put(files, "raw/selected_evidence.json", records._json(value.record["data"]["selections"]))
    for asset in value.record["data"]["sources"]:
        suffix = PurePosixPath(asset["original_name"]).suffix.lower()
        suffix = suffix if suffix in (".pdf", ".png", ".jpg", ".jpeg", ".json", ".csv", ".dat", ".txt") else ".bin"
        name = "originals/assets/" + asset["sha256"] + "/content" + suffix
        _put(files, name,
             service.store.asset(actor, asset), asset["sha256"])
        sources.append({"original_name": asset["original_name"], "package_path": name, "sha256": asset["sha256"]})
    datasets["manual"] = [{**_prefix(log_id, None), **row} for row in record["layer_log"]]
    archives, widths = [], []
    for link in value.record["data"]["links"]:
        if not link["active"]:
            continue
        source = link["archive"]
        sources.append({"link_id": link["id"], "archive": source, "role": link["role"]})
        if link["role"] != "contributes":
            continue
        amendment = run_history.history(root, source["workspace"], source["run"], actor)
        sources[-1]["history_revision"] = amendment.sha256 if amendment else None
        with runs._lock(source["workspace"], root):
            archive, digest = run_log_store._read(root, source["workspace"], source["run"])
            width_archive, _ = run_history.project(archive, digest, amendment)
            widths.extend(weld_data_log.width_observations(width_archive))
            _width_sources(root, actor, width_archive, amendment, files)
            if amendment:
                _put(files, "originals/archives/" + source["run"] + "/run-history.json", records._json(amendment.record))
            sources[-1]["metadata_sha256"] = digest
            folder = runs._folder(root, source["workspace"], source["run"])
            prefix = _prefix(log_id, source["run"])
            metadata = safe_read(folder / (source["run"] + "_run.json"), runs.MAX_FILE_BYTES)
            _put(files, "originals/archives/" + source["run"] + "/run.json", metadata, digest)
            expected = {item["name"]: item["sha256"] for item in archive["files"]}
            for path in sorted(folder.iterdir()):
                name = path.name
                if not runs.valid_file_name(source["run"], name):
                    continue
                body = safe_read(path, runs.MAX_FILE_BYTES)
                _put(files, "originals/archives/" + source["run"] + "/" + name, body, expected.get(name))
                if name.endswith(".passes.json"):
                    table = json.loads(body)
                    rows = table.get("passes", table.get("rows", [])) if isinstance(table, dict) else table
                    datasets["passes"].extend({**prefix, "source_file": name, **row} for row in rows)
            datasets["cycles"].extend({**prefix, **cycle} for cycle in archive.get("cycles", []))
            datasets["camera_temps"].extend({**prefix, **entry} for entry in archive.get("temperatures", []))
            archives.append(source["run"])
    serials = {entry["serial"] for entry in record.get("packets", [])}
    with run_packets._registry_lock(root):
        for serial in sorted(serials):
            packet = run_packets._registered(root, serial)
            body = safe_read(run_packets._path(root, serial, ".pdf"), run_packets.MAX_PDF_BYTES)
            _put(files, "originals/packets/" + serial + ".pdf", body, packet["pdf"]["sha256"])
            _put(files, "originals/packets/" + serial + ".json", runs._json(packet))
    if archives:
        _cell(root, log_id, archives, files, datasets, sources)
    selected = [item["snapshot"] for item in value.record["data"]["selections"].values()
                if item["archive"]["run"] in archives]
    _put(files, "raw/attempt_totals.json", records._json({
        "all_contributing_attempts": totals(datasets["arc_segments"]),
        "selected_attempts": totals(selected),
        "qualification": "Populations differ: all includes aborted and unselected work; selected uses frozen observations. "
                         "Covered intervals are not full-weld duration. No distance or thermal efficiency is assumed."}))
    for name in TABLES.values():
        datasets[name].sort(key=lambda row: records._json(row))
    for name, rows in datasets.items():
        _put(files, "raw/" + name + ".csv", tabular(rows, IDENTITY))
    _put(files, "raw/width_observations.json", records._json(widths))


    width_rows = [{key: weld_data_log._cell(value) if isinstance(value, str) else value for key, value in row.items()}
                  for row in weld_data_log.width_rows(widths)]
    _put(files, "raw/width_stations.csv", tabular(width_rows))
    record = {**record, "width_observations": widths}
    _put(files, "raw/human_temperatures.csv", tabular(record["temperatures"], ("at", "value", "unit", "stage")))
    _put(files, "raw/human_notes.json", records._json(record["notes"]))
    for source in sources:
        if "history_revision" in source:
            archive = source["archive"]
            latest = run_history.history(root, archive["workspace"], archive["run"], actor)
            if (latest.sha256 if latest else None) != source["history_revision"]:
                raise records.Conflict("The run's evidence amendment changed during capture. Retry its report.")
    return record, files, sources


def _cell(root, log_id, archives, files, datasets, sources):

    with cell_arc_log._database(root) as connection:
        if hasattr(connection, "_raw"):
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        else:
            connection.execute("BEGIN")
        for archive in archives:
            for recording in connection.execute("SELECT * FROM runs WHERE runlog_run_id = ? ORDER BY id", (archive,)):
                recording = _plain(dict(recording))
                key, identity = recording["run_key"], recording["id"]
                prefix = _prefix(log_id, archive, "recording:" + key)
                sources.append({"archive_run": archive, "recording_key": key,
                                "recording_sha256": records._sha(records._json(recording))})
                _put(files, "raw/recordings/" + key + ".json", records._json(recording))
                scales = json.loads(recording["scales"]) if isinstance(recording.get("scales"), str) else recording.get("scales")
                samples = []
                for sample in connection.execute("SELECT * FROM samples WHERE run_id = ? ORDER BY seq", (identity,)):
                    if len(datasets["cell_samples"]) >= MAX_CAPTURE_SAMPLES:
                        raise records.QuotaExceeded("This report exceeds the bounded sample capture; original evidence is retained.")
                    sample = _plain(dict(sample))
                    sample.pop("run_id")
                    samples.append(sample)
                    normalized = {**prefix, **sample, "native_at": sample["at"], "absolute_at": None,
                                  "clock_basis": "recorder; alignment not qualified by this export"}
                    for column, channel, output in (("fb_volts", "volts", "voltage_v"), ("fb_amps", "amps", "current_a"),
                                                    ("fb_wfs", "wfs", "wire_feed_in_min")):
                        scale = _scale(scales, channel)
                        normalized[output] = sample[column] * scale if scale is not None else None
                        normalized[output + "_scale"] = scale
                    normalized["wire_feed_mm_min"] = (normalized["wire_feed_in_min"] * 25.4
                                                       if normalized["wire_feed_in_min"] is not None else None)
                    datasets["cell_samples"].append(normalized)
                datasets["arc_segments"].extend(segments(prefix, recording, samples, scales))
                for table, target in TABLES.items():

                    for row in connection.execute("SELECT * FROM " + table + " WHERE run_id = ?", (identity,)):
                        row = _plain(dict(row))
                        row.pop("run_id")
                        if table == "thermal_frames":
                            row["package_path"] = "originals/cell-files/" + row["frame_sha"]
                        datasets[target].append({**prefix, **row})
                for row in connection.execute("SELECT * FROM events WHERE run_key = ? ORDER BY id", (key,)):
                    datasets["events"].append({**prefix, **_plain(dict(row))})
                for item in connection.execute("SELECT f.phase, f.path, f.sha256, c.content FROM run_files f "
                        "JOIN files c ON c.sha256=f.sha256 WHERE f.run_id = ? ORDER BY f.phase, f.path", (identity,)):

                    name = "originals/cell-files/" + item["sha256"]
                    _put(files, name, bytes(item["content"]), item["sha256"])
                    sources.append({"recording_key": key, "phase": item["phase"], "original_path": item["path"],
                                    "package_path": name, "sha256": item["sha256"]})
                frames = connection.execute("SELECT DISTINCT frame_sha FROM thermal_frames WHERE run_id = ?", (identity,))
                for item in frames:
                    frame = connection.execute("SELECT content FROM files WHERE sha256 = ?", (item["frame_sha"],)).fetchone()
                    if frame is None:
                        raise records.RecoveryRequired("Thermal source frame is missing")
                    _put(files, "originals/cell-files/" + item["frame_sha"], bytes(frame["content"]), item["frame_sha"])


def segments(prefix, recording, samples, scales):

    summary = json.loads(recording["summary"]) if isinstance(recording.get("summary"), str) else recording.get("summary") or {}
    period = weld_evidence.cadence(summary.get("sample_period_s"))
    groups, active = [], None
    for index, row in enumerate(samples):
        if not row["arc_on"]:
            active = None
            continue
        previous = samples[index - 1] if index else None
        delta = row["t_s"] - previous["t_s"] if previous else None
        if (active is None or row["job"] != previous["job"] or row["seq"] != previous["seq"] + 1
                or not math.isfinite(delta) or delta <= 0 or (period is not None and delta > 2 * period + 1e-9)
                or (row["line"] is not None and previous["line"] is not None and row["line"] < previous["line"])):
            active = []
            groups.append(active)
        active.append(index)
    converted = [(row["t_s"], row["job"], row["line"], row["arc_on"], row["fb_volts"], row["fb_amps"], row["fb_wfs"])
                 for row in samples]
    channel_scales = [_scale(scales, channel) for channel in ("volts", "amps", "wfs")]
    result = []
    for group in groups:
        first, last = group[0], group[-1]
        window = converted[max(0, first - 1):last + 2]

        wanted = samples[first]["job"]
        members = {id(converted[index]) for index in group}
        qualified = weld_evidence.summarize(window, lambda row, members=members: "arc" if id(row) in members else None,
            [scale if scale is not None else 1 for scale in channel_scales], period=period,
            complete=summary.get("csv_incomplete") is False and len(samples) == recording["samples"])["arc"]
        for key in ("_first_s", "_last_s"):
            qualified.pop(key, None)
        if any(scale is None for scale in channel_scales):
            for key in ("volts", "amps", "wfs", "wfs_mm_min", "energy_j", "covered_energy_j"):
                qualified[key] = None
            qualified["coverage"]["reasons"].append("Channel scaling is not recorded; engineering values are blank.")
        result.append({**prefix, "execution_id": prefix["execution_id"] + ":arc:" + str(samples[first]["seq"]),
            "job": wanted, "seq_from": samples[first]["seq"], "seq_to": samples[last]["seq"],
            "elapsed_start_s": samples[first]["t_s"], "elapsed_end_s": samples[last]["t_s"],
            "line_from": samples[first]["line"], "line_to": samples[last]["line"],
            "heat_input_kj_mm": None, "mapping_status": "physical layer/bead/artifact mapping unresolved", **qualified})
    return result


def totals(attempts):
    unique = {item["execution_id"]: item for item in attempts if item.get("execution_id")}
    result = {"attempts": len(unique), "execution_ids": sorted(unique)}
    for name in ("arc_s", "covered_arc_s", "energy_j", "covered_energy_j"):
        values = [item.get(name) for item in unique.values()]
        result[name] = round(sum(values), 6) if values and all(value is not None for value in values) else None
    return result
