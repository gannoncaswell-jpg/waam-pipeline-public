from __future__ import annotations

import copy
import hashlib
import json
import re

from . import runs
from .job_archive import safe_read

FIELDS = {"artifact_sha256", "table_sha256", "pass", "native_layer", "native_bead",
          "layer", "physical_layer", "bead_label", "reason"}


def validate(values):
    if not isinstance(values, list) or len(values) > 128:
        raise ValueError("Invalid retrospective pass attributions")
    sources, destinations = set(), set()
    for value in values:
        if not isinstance(value, dict) or set(value) != FIELDS:
            raise ValueError("Invalid retrospective pass attribution fields")
        for name in ("artifact_sha256", "table_sha256"):
            if not isinstance(value[name], str) or not re.fullmatch(r"[0-9a-f]{64}", value[name]):
                raise ValueError("Pass attribution requires original file hashes")
        for name, minimum in (("pass", 1), ("native_layer", 0), ("native_bead", 1),
                              ("layer", 0), ("physical_layer", 1)):
            if type(value[name]) is not int or not minimum <= value[name] <= runs.MAX_LOG_INDEX:
                raise ValueError("Invalid pass attribution index")
        for name, maximum in (("bead_label", 80), ("reason", 1000)):
            text = value[name]
            if (not isinstance(text, str) or not text.strip() or len(text) > maximum
                    or any(ord(char) < 32 or ord(char) == 127 for char in text)):
                raise ValueError("Pass attribution requires a bounded label and reason")
        source = value["artifact_sha256"], value["pass"]
        destination = value["artifact_sha256"], value["layer"]
        if source in sources or destination in destinations:
            raise ValueError("Duplicate pass attribution source or artifact destination")
        sources.add(source)
        destinations.add(destination)


def original_guard(original, values):
    validate(values)
    if not values:
        return
    if any(original.get(name) for name in ("cycles", "layer_log", "temperatures", "cell_selections")):
        raise ValueError("Pass attribution requires a manual archive without prior observation slots")
    for value in values:
        _files(original, value)


def _files(record, value):
    jobs = [item for item in record.get("files", [])
            if item.get("sha256") == value["artifact_sha256"]
            and item.get("kind") == "WELD-JOB"
            and str(item.get("name", "")).endswith(".JBI")]
    if len(jobs) != 1:
        raise ValueError("Pass attribution does not identify one original filed job")
    job = jobs[0]
    name = job["name"][:-4] + ".passes.json"
    tables = [item for item in record.get("files", []) if item.get("name") == name
              and item.get("kind") == "PASSES" and item.get("sha256") == value["table_sha256"]]
    if len(tables) != 1 or not all(runs.valid_file_name(record["run"], item["name"])
                                 for item in (job, *tables)):
        raise ValueError("Pass attribution does not identify its original pass table")
    return job, tables[0]


def _table(root, workspace, record, value):

    folder = runs._folder(root, workspace, record["run"])
    job, table = _files(record, value)
    for item in (job, table):
        body = safe_read(folder / item["name"], runs.MAX_FILE_BYTES)
        if hashlib.sha256(body).hexdigest() != item["sha256"]:
            raise ValueError("Pass attribution source failed its original checksum")
    document = json.loads(body)
    rows = document.get("passes") if isinstance(document, dict) else None
    matches = [row for row in rows if isinstance(row, dict) and row.get("pass") == value["pass"]] \
        if isinstance(rows, list) else []
    if (len(matches) != 1 or matches[0].get("layer") != value["native_layer"]
            or matches[0].get("bead") != value["native_bead"]):
        raise ValueError("Pass attribution native identity differs from its original table")
    return matches[0], rows


def _source(root, workspace, record, value):
    return _table(root, workspace, record, value)[0]


def _check_slots(rows, selected):


    mapped = {value["pass"]: value["layer"] for value in selected}
    rank, slots = {}, {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        layer = mapped.get(row.get("pass"), row.get("layer"))
        rank[layer] = rank.get(layer, 0) + 1
        bead = row.get("bead")
        slot = layer, bead if type(bead) is int and bead > 0 else rank[layer]
        slots.setdefault(slot, []).append(row.get("pass") in mapped)
    if any(len(found) > 1 and any(found) for found in slots.values()):
        raise ValueError("Pass attribution lands on another pass of the same job")


def validate_sources(root, workspace, original, values):
    original_guard(original, values)
    for value in values:
        rows = _table(root, workspace, original, value)[1]
        _check_slots(rows, [item for item in values if item["artifact_sha256"] == value["artifact_sha256"]])


def validate_files(root, workspace, record):
    values = record.get("pass_attributions", [])
    validate(values)
    for value in values:
        _source(root, workspace, record, value)


def project(root, workspace, record, artifact, rows):
    values = record.get("pass_attributions", [])
    validate(values)
    if not values:
        return rows
    if not record.get("recovery", {}).get("original_revision"):
        raise ValueError("Pass attribution requires a source-bound history amendment")
    selected = [value for value in values if value["artifact_sha256"] == artifact]
    _check_slots(rows, selected)
    result = copy.deepcopy(rows)
    for value in selected:
        native = _source(root, workspace, record, value)
        matches = [row for row in result if isinstance(row, dict) and row.get("pass") == value["pass"]]
        if len(matches) != 1 or any(matches[0].get(key) != native.get(key) for key in native):
            raise ValueError("Pass attribution input differs from its original table")
        row = matches[0]
        row["report_attribution"] = {**copy.deepcopy(value),
            "native_physical_layer": native.get("physical_layer"),
            "native_bead_label": native.get("bead_label"),
            "original_revision": record["recovery"]["original_revision"]}
        row.update(layer=value["layer"], physical_layer=value["physical_layer"],
                   bead_label=value["bead_label"], region=value["bead_label"])
    return result
