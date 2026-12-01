from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile

from . import runs
from .job_archive import safe_read

DIRECTORY = ".archive-transactions"


def _sha(body):
    return hashlib.sha256(body).hexdigest()


def _identity(workspace, run_id):
    return _sha((workspace + "/" + run_id).encode())


def _sync(path):
    from .record_store import _sync_dir
    _sync_dir(path)


def _publish(root, intent):
    runs._no_links(intent)
    manifest = json.loads(safe_read(intent / "prepared.json", runs.MAX_FILE_BYTES))
    if set(manifest) != {"schema", "workspace", "run", "previous_sha256", "files"} or manifest["schema"] != 1:
        raise ValueError("invalid archive transaction")
    ws, run_id = manifest["workspace"], manifest["run"]
    runs._workspace(ws)
    runs._run_id(run_id)
    if intent.name != _identity(ws, run_id):
        raise ValueError("archive transaction identity mismatch")
    files = manifest["files"]
    metadata = f"{run_id}_run.json"
    if not isinstance(files, dict) or metadata not in files or len(files) > runs.MAX_FILES:
        raise ValueError("invalid archive transaction file list")
    bodies = {}
    for name, expected in files.items():
        if not runs.valid_file_name(run_id, name):
            raise ValueError("invalid archive transaction filename")
        body = safe_read(intent / "files" / name, runs.MAX_FILE_BYTES)
        if _sha(body) != expected:
            raise ValueError("archive transaction evidence hash mismatch")
        bodies[name] = body
    folder = runs._folder(root, ws, run_id)
    current = _sha(safe_read(folder / metadata, runs.MAX_FILE_BYTES))
    if current not in (manifest["previous_sha256"], files[metadata]):
        raise ValueError("archive changed during a pending update; recovery is required")
    planned = json.loads(bodies[metadata])
    if (planned.get("workspace"), planned.get("run"), planned.get("status")) != (ws, run_id, "open"):
        raise ValueError("invalid archive transaction result")
    if (folder / f"{run_id}_SEALED.json").exists():
        raise ValueError("cannot publish a transaction into a sealed archive")
    for name, body in bodies.items():
        if name == metadata:
            continue
        path = folder / name
        if path.exists():
            if safe_read(path, runs.MAX_FILE_BYTES) != body:
                raise ValueError("archive transaction would overwrite evidence")
        else:
            runs._atomic(path, body)
    _sync(folder)
    if current != files[metadata]:
        runs._atomic(folder / metadata, bodies[metadata])
    _sync(folder)

    shutil.rmtree(intent)
    _sync(intent.parent)


def recover(root):
    base = Path(root) / DIRECTORY
    runs._no_links(base)
    if not base.exists():
        return
    for intent in sorted(base.iterdir()):
        runs._no_links(intent)
        if not intent.name.startswith("."):
            _publish(root, intent)


def apply(root, workspace, run_id, compute):

    with runs._lock(workspace, root):
        original, folder = runs._open(root, workspace, run_id)
        metadata = f"{run_id}_run.json"
        before = safe_read(folder / metadata, runs.MAX_FILE_BYTES)
        before_sha = _sha(before)
        base = Path(root) / DIRECTORY
        runs._no_links(base)
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=base) as temporary:
            stage = Path(temporary)
            staged_root = stage / "saves"
            staged_folder = runs._folder(staged_root, workspace, run_id)


            originals = {metadata: before_sha}
            runs._atomic(staged_folder / metadata, before)
            del before
            for item in original["files"]:
                name = item["name"]
                if not runs.valid_file_name(run_id, name):
                    raise ValueError("invalid archived filename")
                body = safe_read(folder / name, runs.MAX_FILE_BYTES)
                if _sha(body) != item["sha256"]:
                    raise ValueError("archived evidence hash mismatch")
                originals[name] = item["sha256"]
                runs._atomic(staged_folder / name, body)
                del body
            result = compute(staged_root)
            changes = {}
            for path in staged_folder.iterdir():
                body = safe_read(path, runs.MAX_FILE_BYTES)
                if originals.get(path.name) != _sha(body):
                    if path.name != metadata and path.name in originals:
                        raise ValueError("archive update cannot rewrite original evidence")
                    changes[path.name] = body
                del body
            if metadata not in changes:
                raise ValueError("archive update did not commit metadata")
            runs._capacity(runs._base(root, workspace), folder, changes)
            prepared = stage / "intent"
            for name, body in changes.items():
                runs._atomic(prepared / "files" / name, body)
            runs._atomic(prepared / "prepared.json", runs._json({"schema": 1, "workspace": workspace,
                "run": run_id, "previous_sha256": before_sha, "files": {name: _sha(body) for name, body in changes.items()}}))
            _sync(prepared / "files")
            _sync(prepared)
            intent = base / _identity(workspace, run_id)
            os.replace(prepared, intent)
            _sync(base)
            _publish(root, intent)
            return result
