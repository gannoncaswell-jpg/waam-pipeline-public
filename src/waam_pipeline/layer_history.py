from __future__ import annotations

import json
import math
import re

from . import record_asset_index, record_store as records


SCHEMA = "fred-layer-history/1"
MEDIA = "application/vnd.fred.layer-history+json"
MAX_SETS = 1000
MAX_BYTES = 8 * 1024 * 1024
CHUNK_SETS = 32
MAX_INDEX_BYTES = 64 * 1024
MAX_REFERENCE_BYTES = 2048
MAX_POINTS = 80
LEGACY_POINTS = 21
INDEX_NAME = "layer-touch-history-index.json"
_FIELDS = {"layer", "spacing", "points", "step", "base", "hits", "flag_base"}
_ASSET_FIELDS = {"workspace", "path", "sha256", "byte_length", "media_type", "original_name"}


def _json(value) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate layer history JSON field")
        value[key] = item
    return value


def _constant(_value):
    raise ValueError("Non-finite layer history JSON number")


def _decode(raw, limit):
    if not isinstance(raw, (str, bytes)):
        raise ValueError("Layer history must be JSON text")
    try:
        body = raw.encode("utf-8") if isinstance(raw, str) else raw
        if not 0 < len(body) <= limit:
            raise ValueError("Layer history JSON size limit")
        return json.loads(body, object_pairs_hook=_pairs, parse_constant=_constant)
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("Invalid layer history JSON") from exc


def _int32(value):
    return type(value) is int and -(2 ** 31) <= value < 2 ** 31


def _validate(data, *, max_sets=MAX_SETS):
    if not isinstance(data, list) or not 1 <= len(data) <= max_sets:
        raise ValueError(f"Layer history must contain 1 to {max_sets} raw sets")
    for index, entry in enumerate(data, 1):
        error = f"Layer touch set {index}: "
        if not isinstance(entry, dict) or set(entry) - _FIELDS or not {"layer", "points"} <= set(entry):
            raise ValueError(error + "expected raw layer-touch fields only")
        if not _int32(entry["layer"]):
            raise ValueError(error + "layer must be a bounded integer")
        spacing = entry.get("spacing", 20)
        if not (_int32(spacing) or type(spacing) is float and math.isfinite(spacing)):
            raise ValueError(error + "spacing must be finite")
        if type(entry.get("step", False)) is not bool:
            raise ValueError(error + "step must be true or false")
        for name in ("base", "flag_base"):
            if name in entry and not (name == "flag_base" and entry[name] is None) and not _int32(entry[name]):
                raise ValueError(error + f"{name} must be a bounded integer")
        points, hits = entry["points"], entry.get("hits")
        maximum = LEGACY_POINTS if hits is None else MAX_POINTS
        if not isinstance(points, list) or not 1 <= len(points) <= maximum:
            raise ValueError(error + f"expected 1 to {maximum} raw positions")
        if hits is not None and (not isinstance(hits, list) or len(hits) != len(points)
                                or any(type(flag) is not int or flag not in (0, 1) for flag in hits)):
            raise ValueError(error + "expected one 0/1 flag per raw position")
        for number, position in enumerate(points):
            if position is None and hits is not None and hits[number] == 0:
                continue
            if not isinstance(position, list) or len(position) != 6 or not all(_int32(v) for v in position):
                raise ValueError(error + "positions must contain six signed 32-bit pulse integers")
    return data


def _owner(owner):
    if not isinstance(owner, records.Ref) or owner.kind != "build":
        raise ValueError("Layer history requires an explicit build owner")


def _asset(reference, owner, *, media, name, limit):
    if not isinstance(reference, dict) or set(reference) != _ASSET_FIELDS:
        raise ValueError("Invalid layer history asset reference")
    sha = reference["sha256"]
    if not isinstance(sha, str) or re.fullmatch(r"[0-9a-f]{64}", sha) is None:
        raise ValueError("Invalid layer history asset digest")
    path = f"{records.COLLECTIONS['build'][0]}/{owner.id}/assets/{sha}/content"
    if reference["workspace"] != owner.workspace or reference["path"] != path:
        raise PermissionError("Layer history belongs to a different workspace or build")
    if reference["media_type"] != media or reference["original_name"] != name:
        raise ValueError("Wrong layer history asset type or name")
    if type(reference["byte_length"]) is not int or not 0 < reference["byte_length"] <= limit:
        raise ValueError("Layer history asset size limit")
    return reference


def is_reference(raw) -> bool:


    return isinstance(raw, str) and raw.lstrip().startswith("{")


def reference(raw: str, owner: records.Ref) -> dict:


    _owner(owner)
    value = _decode(raw, MAX_REFERENCE_BYTES)
    if (not isinstance(value, dict) or set(value) != {"schema", "count", "asset"}
            or value["schema"] != SCHEMA or type(value["count"]) is not int
            or not 1 <= value["count"] <= MAX_SETS):
        raise ValueError("Invalid or unsupported layer history reference")
    _asset(value["asset"], owner, media=record_asset_index.MEDIA,
           name=INDEX_NAME, limit=MAX_INDEX_BYTES)
    return value


def pack(store: records.Store, actor: str, owner: records.Ref, raw) -> str:


    _owner(owner)
    data = _validate(_decode(raw, MAX_BYTES) if isinstance(raw, (str, bytes)) else raw)
    if len(_json(data)) > MAX_BYTES:
        raise ValueError("Layer history payload exceeds 8 MiB")
    chunks = [_json(data[start:start + CHUNK_SETS]) for start in range(0, len(data), CHUNK_SETS)]
    if sum(map(len, chunks)) > MAX_BYTES:
        raise ValueError("Layer history chunks exceed 8 MiB")
    names = [f"chunk-{number:04d}.json" for number in range(len(chunks))]
    assets = store.preserve_assets(actor, owner, list(zip(chunks, [MEDIA] * len(chunks), names)))
    index = {"schema": record_asset_index.SCHEMA, "sources": [],
             "files": [{"name": name, "asset": asset} for name, asset in zip(names, assets)]}
    index_body = _json(index)
    if len(index_body) > MAX_INDEX_BYTES:
        raise ValueError("Layer history index exceeds its size limit")
    reference = store.preserve_asset(actor, owner, index_body, media_type=record_asset_index.MEDIA, name=INDEX_NAME)
    return _json({"schema": SCHEMA, "count": len(data), "asset": reference}).decode("utf-8")


def resolve(store: records.Store, actor: str, owner: records.Ref, raw: str) -> list[dict]:


    _owner(owner)
    if not isinstance(raw, str):
        raise ValueError("Layer history must be JSON text")
    if not is_reference(raw):
        if store.read(actor, owner) is None:
            raise records.RecoveryRequired("Layer history build owner is missing")
        return [] if raw == "" else _validate(_decode(raw, MAX_BYTES))
    value = reference(raw, owner)
    index_ref = value["asset"]
    body = store.asset(actor, index_ref)
    _decode(body, MAX_INDEX_BYTES)
    index = record_asset_index.decode(body)
    count = value["count"]
    expected_chunks = (count + CHUNK_SETS - 1) // CHUNK_SETS
    if index["sources"] or len(index["files"]) != expected_chunks:
        raise ValueError("Layer history index count or source list differs")
    references = []
    for number, item in enumerate(index["files"]):
        name = f"chunk-{number:04d}.json"
        if item["name"] != name:
            raise ValueError("Layer history chunks are not in exact sequence")
        references.append(_asset(item["asset"], owner, media=MEDIA, name=name, limit=MAX_BYTES))
    if sum(item["byte_length"] for item in references) > MAX_BYTES:
        raise ValueError("Layer history chunks exceed 8 MiB")

    bodies = store.read_assets(actor, references)
    result = []
    for number, chunk in enumerate(bodies):
        data = _validate(_decode(chunk, MAX_BYTES), max_sets=CHUNK_SETS)
        expected = min(CHUNK_SETS, count - number * CHUNK_SETS)
        if len(data) != expected:
            raise ValueError("Layer history chunk count differs from its reference")
        result.extend(data)
    if len(result) != count:
        raise ValueError("Layer history set count differs from its reference")
    return result


def validate_saved_fields(store: records.Store, actor: str, owner: records.Ref, value) -> None:


    checked = set()

    def visit(item):
        if isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, dict):
            for key, child in item.items():
                if key in ("layer_sense", "wbLayerSense") and is_reference(child) and child not in checked:
                    resolve(store, actor, owner, child)
                    checked.add(child)
                visit(child)

    visit(value)
