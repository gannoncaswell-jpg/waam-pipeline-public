from __future__ import annotations

import json
import argparse
from pathlib import Path
import re
import shutil
import tempfile

from . import record_store as records
from .job_archive import filesystem_path, safe_read

SCHEMA = "fred-record-snapshot/1"
TRASH_SCHEMA = "fred-record-snapshot/2"
_REVISION = re.compile(r"([0-9]{12})-([0-9a-f]{64})\.json")


def _add(store, path, files, limit):
    body = safe_read(path, limit)
    files.append({"src": path.relative_to(store.root).as_posix(), "sha256": records._sha(body), "bytes": len(body)})
    return body


def _references(store, value, files, heads, indexes=None, owner=None):

    if indexes is None:
        indexes = set()
    if isinstance(value, list):
        for item in value:
            _references(store, item, files, heads, indexes, owner)
    elif isinstance(value, dict):
        if set(value) == {"workspace", "path", "sha256", "byte_length", "media_type", "original_name"}:
            owner, path = store._asset_path(value)
            found = files.get(path.relative_to(store.root).as_posix())
            if owner not in heads or found is None or (found["sha256"], found["bytes"]) != (value["sha256"], value["byte_length"]):
                raise records.RecoveryRequired("snapshot is missing referenced source evidence")
            from . import record_asset_index
            if value["media_type"] == record_asset_index.MEDIA and path not in indexes:
                indexes.add(path)
                index = record_asset_index.decode(safe_read(path, records.MAX_ASSET_BYTES))
                _references(store, index["files"], files, heads, indexes, owner)
        elif set(value) == {"workspace", "kind", "id"}:
            if records.Ref(**value) not in heads:
                raise records.RecoveryRequired("snapshot is missing a referenced record identity")
        elif set(value) == {"workspace", "kind", "id", "revision", "sha256"}:
            ref = records.Ref(value["workspace"], value["kind"], value["id"])
            records._digest(value["sha256"])
            if type(value["revision"]) is not int or value["revision"] < 1:
                raise records.RecoveryRequired("invalid pinned snapshot revision")
            path = store._folder(ref) / "revisions" / f'{value["revision"]:012d}-{value["sha256"]}.json'
            found = files.get(path.relative_to(store.root).as_posix())
            if ref not in heads or found is None or found["sha256"] != value["sha256"]:
                raise records.RecoveryRequired("snapshot is missing a pinned record revision")
        else:
            for key, item in value.items():
                if owner is not None and owner.kind == "build" and key in ("layer_sense", "wbLayerSense"):
                    from . import layer_history
                    if layer_history.is_reference(item):
                        try:
                            reference = layer_history.reference(item, owner)
                        except (ValueError, TypeError, PermissionError) as exc:
                            raise records.RecoveryRequired("invalid saved touch-history reference") from exc
                        _references(store, reference["asset"], files, heads, indexes, owner)
                _references(store, item, files, heads, indexes, owner)


def capture(store: records.Store) -> list[dict]:

    from . import run_trash
    with store._boundary():
        files, heads, data = [], [], []
        required_operations, found_operations = set(), set()
        for workspace in sorted(store.root.iterdir()):
            if not records.WORKSPACE_RE.fullmatch(workspace.name):
                continue
            for kind, (collection, _) in records.COLLECTIONS.items():
                base = workspace / collection
                records._no_links(base)
                if not base.exists():
                    continue
                for folder in sorted(base.iterdir()):
                    ref = records.Ref(workspace.name, kind, folder.name)
                    current = store._read(ref)
                    if current is None:
                        continue
                    head = store._head(ref)
                    heads.append({"ref": ref.as_dict(), "head": head})
                    previous = None
                    revisions = sorted((folder / "revisions").iterdir())
                    revisions = [p for p in revisions if _REVISION.fullmatch(p.name)]
                    for number, path in enumerate(revisions, 1):
                        match = _REVISION.fullmatch(path.name)
                        body = _add(store, path, files, records.MAX_REVISION_BYTES)
                        record = json.loads(body)
                        data.append((ref, record["data"]))
                        required_operations.add(record["operation_id"])
                        if (int(match[1]) != number or records._sha(body) != match[2]
                                or record["previous_revision_sha256"] != previous):
                            raise records.RecoveryRequired("record history is incomplete or inconsistent")
                        store._decode(ref, {"revision": number, "sha256": match[2], "operation_id": record["operation_id"]}, body)
                        previous = match[2]
                    if len(revisions) != head["revision"] or previous != current.sha256:
                        raise records.RecoveryRequired("record head does not match its history")
                    assets = folder / "assets"
                    records._no_links(assets)
                    if assets.exists():
                        for asset in sorted(assets.iterdir()):
                            records._digest(asset.name)
                            body = _add(store, asset / "content", files, records.MAX_ASSET_BYTES)
                            if records._sha(body) != asset.name:
                                raise records.RecoveryRequired("record asset hash mismatch")
        for operation in sorted((store.root / records.TRANSACTIONS).iterdir()):
            if operation.name.startswith("."):
                continue
            manifest = store._manifest(operation)
            store._results(operation, manifest)
            found_operations.add(operation.name)
            head_map = {records.Ref(**item["ref"]): item["head"] for item in heads}
            for entry in manifest["entries"]:
                head = head_map.get(records.Ref(**entry["ref"]))
                if head is None or head["revision"] < entry["new"]["revision"]:
                    raise records.RecoveryRequired("committed transaction is missing its record head")
            for name in ("prepared.json", "committed.json", *(f"{i}.json" for i in range(len(manifest["entries"])))):
                _add(store, operation / name, files, records.MAX_TRANSACTION_BYTES)
        if required_operations - found_operations:
            raise records.RecoveryRequired("record history is missing committed operation evidence")
        inventory = {item["src"]: item for item in files}
        identities = {records.Ref(**item["ref"]) for item in heads}
        indexes = set()
        for owner, value in data:
            _references(store, value, inventory, identities, indexes, owner)
        trash = list(run_trash.entries(store.root))
        if not heads and not trash:
            return []
        files.sort(key=lambda item: item["src"])
        manifest = {"schema": SCHEMA, "heads": heads, "files": files}
        if trash:


            manifest.update(schema=TRASH_SCHEMA, trash=trash)
        manifest_body = records._json(manifest)
        if len(manifest_body) > records.MAX_TRANSACTION_BYTES:
            raise records.QuotaExceeded("record snapshot manifest size limit")
        path = store.root / records.SNAPSHOTS / (records._sha(manifest_body) + ".json")
        records._no_links(path)
        if path.exists():
            if safe_read(path, records.MAX_TRANSACTION_BYTES) != manifest_body:
                raise records.RecoveryRequired("existing snapshot differs")
        else:
            total, _ = store._usage()
            if total + len(manifest_body) + 4096 > store.total_bytes:
                raise records.QuotaExceeded("record snapshot storage limit reached")
            records._atomic(path, manifest_body)
        _add(store, path, files, records.MAX_TRANSACTION_BYTES)
        return [{**item, "dest": "Fred records/" + item["src"]} for item in files]


def _allowed(path: str):
    if not isinstance(path, str) or "\\" in path:
        raise ValueError("invalid snapshot path")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid snapshot path")
    if len(parts) == 3 and parts[0] == records.TRANSACTIONS:
        records._uuid(parts[1], "op_")
        if parts[2] not in ("prepared.json", "committed.json") and not re.fullmatch(r"[0-9]{1,2}\.json", parts[2]):
            raise ValueError("invalid snapshot transaction file")
    elif len(parts) in (5, 6):
        kinds = {folder: kind for kind, (folder, _) in records.COLLECTIONS.items()}
        if parts[1] not in kinds:
            raise ValueError("invalid snapshot collection")
        records.Ref(parts[0], kinds[parts[1]], parts[2])
        if len(parts) == 5 and parts[3] == "revisions" and _REVISION.fullmatch(parts[4]):
            return
        if len(parts) == 6 and parts[3] == "assets" and parts[5] == "content":
            records._digest(parts[4])
            return
        raise ValueError("invalid snapshot record file")
    else:
        raise ValueError("invalid snapshot file")


def restore(source: Path, snapshot: str, destination: Path, *, total_bytes: int, workspace_bytes: int):

    from . import run_trash
    records._digest(snapshot)
    source, destination = filesystem_path(source), filesystem_path(destination)
    records._no_links(source)
    records._no_links(destination)
    if destination.exists():
        raise ValueError("restore requires a new destination directory")
    body = safe_read(source / records.SNAPSHOTS / (snapshot + ".json"), records.MAX_TRANSACTION_BYTES)
    if records._sha(body) != snapshot:
        raise records.RecoveryRequired("snapshot hash mismatch")
    manifest = json.loads(body)
    fields = {"schema", "heads", "files"}
    if manifest.get("schema") == TRASH_SCHEMA:
        fields.add("trash")
    if set(manifest) != fields or manifest["schema"] not in (SCHEMA, TRASH_SCHEMA):
        raise ValueError("unsupported snapshot manifest")
    trash = manifest.get("trash", [])
    if not isinstance(trash, list):
        raise ValueError("invalid snapshot Trash decisions")
    decisions = set()
    for item in trash:
        run_trash.validate(item, item["workspace"], item["run"])
        identity = (item["workspace"], item["run"])
        if identity in decisions:
            raise records.RecoveryRequired("duplicate snapshot Trash decision")
        decisions.add(identity)
    sources = set()
    for item in manifest["files"]:
        _allowed(item["src"])
        if item["src"] in sources:
            raise records.RecoveryRequired("duplicate snapshot source")
        sources.add(item["src"])
        raw = safe_read(source / item["src"], records.MAX_ASSET_BYTES)
        if len(raw) != item["bytes"] or records._sha(raw) != item["sha256"]:
            raise records.RecoveryRequired("snapshot source failed integrity verification")
    refs = set()
    for entry in manifest["heads"]:
        ref = records.Ref(**entry["ref"])
        records._valid_head(entry["head"])
        if ref in refs:
            raise records.RecoveryRequired("duplicate snapshot head")
        refs.add(ref)
    records._mkdir(destination.parent)
    staging = Path(tempfile.mkdtemp(prefix=".fred-restore-", dir=destination.parent))
    try:
        restored = records.Store(staging, total_bytes=total_bytes, workspace_bytes=workspace_bytes,
                                 authorize=lambda *args: True, validators={})
        for item in manifest["files"]:
            raw = safe_read(source / item["src"], records.MAX_ASSET_BYTES)
            if len(raw) != item["bytes"] or records._sha(raw) != item["sha256"]:
                raise records.RecoveryRequired("snapshot source changed during restore")
            records._atomic(staging / item["src"], raw)
        for entry in manifest["heads"]:
            records._atomic(restored._folder(records.Ref(**entry["ref"])) / "current.json", records._json(entry["head"]))
        for item in trash:
            run_trash._write(staging, item)
        total, own = restored._usage()
        if total + len(body) + 4096 > total_bytes or any(size > workspace_bytes for size in own.values()):
            raise records.QuotaExceeded("restored records exceed configured capacity")
        verified = capture(restored)
        if not any(item["src"] == f"{records.SNAPSHOTS}/{snapshot}.json" for item in verified):
            raise records.RecoveryRequired("restored snapshot does not reproduce its original boundary")
        staging.rename(destination)
        records._sync_dir(destination.parent)
    finally:
        if staging.exists() and staging.parent == destination.parent and staging.name.startswith(".fred-restore-"):
            shutil.rmtree(staging)
    return {"records": len(refs), "files": len(manifest["files"]), "snapshot": snapshot}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Immutable, verified record-store snapshots for mirror and clean restore.\n\nMutable current pointers are captured in a content-addressed manifest. Mirror\nfetches only immutable bytes, so copying later cannot mix different head states.\nLegacy archives and telemetry still require their existing companion backups.\n')
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot_parser = commands.add_parser("capture")
    snapshot_parser.add_argument("root", type=Path)
    restore_parser = commands.add_parser("restore")
    restore_parser.add_argument("source", type=Path)
    restore_parser.add_argument("snapshot", help="SHA-256 name of the snapshot manifest")
    restore_parser.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    total, workspace = records.configured_limits()
    if args.command == "capture":
        store = records.Store(args.root, total_bytes=total, workspace_bytes=workspace,
                              authorize=lambda *unused: True, validators={})
        result = {"files": capture(store)}
    else:
        result = restore(args.source, args.snapshot, args.destination, total_bytes=total, workspace_bytes=workspace)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
