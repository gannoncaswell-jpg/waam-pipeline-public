from __future__ import annotations

import json
from pathlib import PurePosixPath

from . import build_records, record_store as records

MEDIA = "application/vnd.fred.asset-index+json"
SCHEMA = "fred-asset-index/1"


def validate_files(files):
    if not isinstance(files, list):
        raise ValueError("Invalid evidence file list")
    names = set()
    for item in files:
        if not isinstance(item, dict) or set(item) != {"name", "asset"} or not isinstance(item["name"], str):
            raise ValueError("Invalid evidence file entry")
        path = PurePosixPath(item["name"])
        if (not item["name"] or path.is_absolute() or ".." in path.parts or "\\" in item["name"]
                or ":" in item["name"] or item["name"] in names):
            raise ValueError("Invalid evidence file name")
        names.add(item["name"])
        build_records._assets([item["asset"]])
        if item["asset"]["media_type"] == MEDIA:
            raise ValueError("Nested evidence indexes are not supported")


def decode(body):
    value = json.loads(body)
    if (not isinstance(value, dict) or set(value) != {"schema", "files", "sources"}
            or value["schema"] != SCHEMA or not isinstance(value["sources"], list)):
        raise records.RecoveryRequired("Invalid evidence index")
    validate_files(value["files"])
    return value


def load(store, actor, item):
    reference = item.get("file_index")
    if reference is not None:
        if item.get("files") or item.get("sources") or reference.get("media_type") != MEDIA:
            raise records.RecoveryRequired("Conflicting evidence index")
        return decode(store.asset(actor, reference))
    validate_files(item["files"])
    return {"schema": SCHEMA, "files": item["files"], "sources": item.get("sources", [])}
