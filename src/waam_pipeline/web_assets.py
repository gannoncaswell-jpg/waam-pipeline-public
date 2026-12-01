from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sys
import threading
import zlib
from functools import lru_cache
from pathlib import Path

_BUILD_LOCK = threading.Lock()


_CACHE_VERSION = "1"
_REPO = Path(__file__).resolve().parents[2]
_RENDERER = ("src/waam_pipeline/studio_renderer.py",)
_ROBOT = ("src/waam_pipeline/cell_lc.py", "src/waam_pipeline/cell_hc.py",
          "src/waam_pipeline/slicer.py", "src/waam_pipeline/robots", "robots/meshes",
          "hardware/cell_models/cell_models.py", "hardware/cell_models/meshes")
_INPUTS = {
    "three": _RENDERER + ("src/waam_pipeline/_vendor/three-r180.cjs",),
    "renderer": _RENDERER + ("src/waam_pipeline/studio-renderer.js",),
    "robot-lc": _ROBOT,
    "robot-hc": _ROBOT,
    "robotbin-lc": _ROBOT,
    "scene-lc": _ROBOT,
}
_cache_dir: Path | None = None


def enable_disk_cache(path) -> None:

    global _cache_dir
    _cache_dir = Path(path) if path else None


def _input_files(entry: str) -> list[Path]:
    path = _REPO / entry
    if path.is_dir():
        return sorted(p for p in path.rglob("*")
                      if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
    return [path]


def _fingerprint(slot: str) -> str:
    import numpy

    digest = hashlib.sha256("\0".join((
        _CACHE_VERSION, slot, sys.version.split()[0], numpy.__version__,
        zlib.ZLIB_RUNTIME_VERSION)).encode())
    for entry in _INPUTS[slot]:
        for path in _input_files(entry):
            digest.update(b"\0" + path.relative_to(_REPO).as_posix().encode() + b"\0")
            digest.update(path.read_bytes() if path.is_file() else b"<missing>")
    return digest.hexdigest()


def _load_cached(root: Path, slot: str, kind: str, ctype: str, inputs: str) -> dict | None:
    try:
        index = json.loads((root / f"{slot}.json").read_text(encoding="utf-8"))
        if index.get("inputs") != inputs:
            return None
        key = index["key"]
        if not re.fullmatch(re.escape(kind) + r"-[a-f0-9]{64}", key):
            return None
        body = (root / f"{key}.body").read_bytes()
        packed = (root / f"{key}.gz").read_bytes()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None

    if key != kind + "-" + hashlib.sha256(body).hexdigest():
        return None
    if hashlib.sha256(packed).hexdigest() != index.get("gzip_sha256"):
        return None
    return {"key": key, "body": body, "gzip": packed, "type": ctype}


def _write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _store_cached(root: Path, slot: str, inputs: str, asset: dict) -> None:
    key = asset["key"]
    try:
        root.mkdir(parents=True, exist_ok=True)
        try:
            old = json.loads((root / f"{slot}.json").read_text(encoding="utf-8")).get("key")
        except (OSError, ValueError, AttributeError):
            old = None
        _write(root / f"{key}.body", asset["body"])
        _write(root / f"{key}.gz", asset["gzip"])

        _write(root / f"{slot}.json", json.dumps({
            "inputs": inputs, "key": key,
            "gzip_sha256": hashlib.sha256(asset["gzip"]).hexdigest()}).encode("utf-8"))
        if isinstance(old, str) and old != key and re.fullmatch(r"[a-z]+-[a-f0-9]{64}", old):
            for suffix in (".body", ".gz"):
                (root / f"{old}{suffix}").unlink(missing_ok=True)
    except OSError as exc:
        print(f"[waam] display asset cache not written ({slot}): {exc}",
              file=sys.stderr, flush=True)


def _built(slot: str, kind: str, ctype: str, build) -> dict:
    root = _cache_dir
    if root is None:
        return _asset(kind, build(), ctype)
    try:
        inputs = _fingerprint(slot)
    except OSError:
        return _asset(kind, build(), ctype)
    cached = _load_cached(root, slot, kind, ctype, inputs)
    if cached is not None:
        return cached
    asset = _asset(kind, build(), ctype)
    _store_cached(root, slot, inputs, asset)
    return asset
_BINARY = "application/octet-stream"


_SCENE_TOLERANCE_MM = 0.1 + 1e-3


def _asset(kind: str, body: bytes, ctype: str) -> dict:
    key = kind + "-" + hashlib.sha256(body).hexdigest()
    return {"key": key, "body": body, "gzip": gzip.compress(body, compresslevel=6, mtime=0),
            "type": ctype}


@lru_cache(maxsize=1)
def _assets() -> dict:
    from .cell_lc import _decimated_link_meshes
    from .studio_renderer import studio_renderer_source, three_source

    script = "text/javascript; charset=utf-8"
    return {
        "three": _built("three", "three", script,
                        lambda: three_source().encode("utf-8")),
        "renderer": _built("renderer", "renderer", script,
                           lambda: studio_renderer_source().encode("utf-8")),
        "robot": _built("robot-lc", "robot", "application/json",
                        lambda: json.dumps(_decimated_link_meshes(),
                                           separators=(",", ":")).encode("utf-8")),
        "robotbin": _built("robotbin-lc", "robotbin", _BINARY,
                           lambda: pack_meshes(_decimated_link_meshes())),
        "scene": _with_meshes(_built("scene-lc", "scene", _BINARY,
                                     lambda: pack_meshes(_lc_furniture()))),
    }


@lru_cache(maxsize=1)
def _hc_robot_asset() -> dict:

    from .cell_hc import _link_meshes

    return _built("robot-hc", "robot", "application/json",
                  lambda: json.dumps(_link_meshes(), separators=(",", ":")).encode("utf-8"))


def pack_meshes(meshes: dict | None) -> bytes:


    import numpy as np

    entries, blocks, at = [], [], 0
    for name, mesh in (meshes or {}).items():
        meta = mesh if isinstance(mesh, dict) else {"tris": mesh}
        tris = np.asarray(meta["tris"], dtype="<f4").reshape(-1)
        if tris.size % 9:
            raise ValueError(f"{name}: not whole triangles")
        entries.append({"name": name, "triangles": tris.size // 9, "byte": at,
                        **{k: v for k, v in meta.items() if k != "tris"}})
        blocks.append(tris.tobytes())
        at += len(blocks[-1])
    header = json.dumps({"meshes": None if meshes is None else entries},
                        separators=(",", ":")).encode("ascii")
    header += b" " * (-len(header) % 4)
    return len(header).to_bytes(4, "little") + header + b"".join(blocks)


def unpack_meshes(body: bytes) -> dict | None:
    import numpy as np

    n = int.from_bytes(body[:4], "little")
    entries = json.loads(body[4:4 + n])["meshes"]
    if entries is None:
        return None
    out = {}
    for entry in entries:
        meta = {k: v for k, v in entry.items() if k not in ("name", "triangles", "byte")}
        meta["tris"] = np.frombuffer(body, "<f4", entry["triangles"] * 9, 4 + n + entry["byte"])
        out[entry["name"]] = meta
    return out


def _lc_furniture() -> dict:
    import numpy as np

    from .cell_lc import lc_scene_meshes


    return lc_scene_meshes(np.zeros(3), training_block=False)


def _with_meshes(asset: dict) -> dict:

    asset["meshes"] = {name: m["tris"] for name, m in unpack_meshes(asset["body"]).items()}
    return asset


def _scene_asset(meshes: dict) -> dict:
    return _with_meshes(_asset("scene", pack_meshes(meshes), _BINARY))


@lru_cache(maxsize=1)
def _hc_binary_assets() -> dict:
    import numpy as np

    from .cell_hc import CLEANERS, _link_meshes, scene_meshes

    out = {"robotbin": _asset("robotbin", pack_meshes(_link_meshes()), _BINARY)}
    for cleaner in CLEANERS:
        out["scene:" + cleaner] = _scene_asset(scene_meshes(np.zeros(3), cleaner=cleaner))
    return out


def assets() -> dict:

    with _BUILD_LOCK:
        return _assets()


def find(key: str) -> dict | None:
    found = next((a for a in assets().values() if a["key"] == key), None)
    if (found is not None or not isinstance(key, str)
            or not re.fullmatch(r"(robot|robotbin|scene)-[a-f0-9]{64}", key)):
        return found


    with _BUILD_LOCK:
        hc = [_hc_robot_asset()] if key.startswith("robot-") else list(_hc_binary_assets().values())
    return next((a for a in hc if a["key"] == key), None)


def _state_model(state: dict) -> str:
    meta = state.get("meta") or {}
    profile = meta.get("cell_profile")
    selected = (meta.get("params") or {}).get("cell_profile")
    if profile is not None:
        if not isinstance(profile, dict) or "id" not in profile:
            raise ValueError("Invalid cell identity for robot display")
        model = profile["id"]
        if selected is not None and selected != model:
            raise ValueError("Conflicting cell identity for robot display")
    else:


        model = "lc50s" if selected is None else selected
    if model not in ("lc50s", "hc10"):
        raise ValueError("Unsupported cell identity for robot display")
    return model


def _state_robot_assets(state: dict) -> tuple[dict, dict]:
    if _state_model(state) == "lc50s":
        return assets()["robot"], assets()["robotbin"]
    with _BUILD_LOCK:
        return _hc_robot_asset(), _hc_binary_assets()["robotbin"]


def _transport_scene(state: dict) -> dict | None:


    import numpy as np

    scene = state.get("scene")
    meshes = scene.get("meshes") if isinstance(scene, dict) else None
    origin = ((state.get("meta") or {}).get("placement") or {}).get("origin")
    if not isinstance(meshes, dict) or not meshes or origin is None:
        return None
    try:
        model = _state_model(state)
    except ValueError:
        return None
    if model == "lc50s":
        candidates = [assets()["scene"]]
    else:
        with _BUILD_LOCK:
            candidates = [a for k, a in _hc_binary_assets().items() if k.startswith("scene:")]
    o = np.asarray(origin, float)
    best, best_size = None, 0
    for asset in candidates:
        names = []
        for name, fixed in asset["meshes"].items():
            inline = meshes.get(name)
            if not isinstance(inline, list) or len(inline) != fixed.size or not fixed.size:
                continue
            drawn = fixed.reshape(-1, 3) - o
            if np.abs(np.asarray(inline, float).reshape(-1, 3) - drawn).max() <= _SCENE_TOLERANCE_MM:
                names.append(name)
        size = sum(asset["meshes"][n].size for n in names)
        if size > best_size:
            best, best_size, best_names = asset, size, names
    if best is None:
        return None
    return {**scene, "meshes": {k: [] if k in best_names else v for k, v in meshes.items()},
            "mesh_asset": best["key"], "origin": o.tolist()}


def transport_state(state: dict) -> dict:
    out = state
    if state.get("robot"):
        robot_json, robot_bin = _state_robot_assets(state)

        out = {**out, "robot": {**state["robot"], "meshes": None,
                                "mesh_asset": robot_json["key"], "mesh_bin": robot_bin["key"]}}
    scene = _transport_scene(state)
    return out if scene is None else {**out, "scene": scene}


def accepts_gzip(value: str) -> bool:

    qualities = {}
    for entry in value.lower().split(","):
        name, *params = entry.strip().split(";")
        q = 1.0
        for param in params:
            if param.strip().startswith("q="):
                try:
                    q = float(param.strip()[2:])
                except ValueError:
                    q = 0.0
        qualities[name.strip()] = q if 0 <= q <= 1 else 0.0
    return qualities.get("gzip", qualities.get("*", 0)) > 0
