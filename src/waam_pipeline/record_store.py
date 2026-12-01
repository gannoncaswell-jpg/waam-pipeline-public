from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import threading
from uuid import UUID, uuid4

from .accounts import exclusive_file_lock
from .job_archive import safe_read
from .runs import RUN_RE, WORKSPACE_RE

COLLECTIONS = {
    "plate": ("_plates", "plate_"), "setup": ("_setups", "setup_"),
    "installation": ("_installations", "install_"), "build": ("_builds", "build_"),
    "run-context": ("_run-contexts", None), "log": ("_run-logs", "log_"),
    "program": ("_programs", "artifact_"), "execution": ("_executions", "exec_"),
    "run-history": ("_run-history", None),
}
TRANSACTIONS = "_record-transactions"
SNAPSHOTS = "_record-snapshots"
MAX_REVISION_BYTES = 2 * 1024 * 1024
MAX_TRANSACTION_BYTES = 16 * 1024 * 1024
MAX_CHANGES = 64
MAX_ASSET_BYTES = 128 * 1024 * 1024
_HASH = re.compile(r"[0-9a-f]{64}")


def configured_limits():
    values = [os.environ.get(key, "") for key in ("WAAM_RECORD_TOTAL_BYTES", "WAAM_RECORD_WORKSPACE_BYTES")]
    if not all(value.isascii() and value.isdecimal() and len(value) <= 18 for value in values):
        raise ValueError("Record storage quotas have not been configured.")
    total, workspace = map(int, values)
    if not 0 < workspace <= total:
        raise ValueError("Record storage quotas are invalid.")
    return total, workspace


class Conflict(ValueError):
    pass


class RecoveryRequired(OSError):
    pass


class QuotaExceeded(ValueError):
    pass


class UnsupportedSchema(ValueError):
    pass


def new_id(kind: str) -> str:
    prefix = "op_" if kind == "operation" else COLLECTIONS[kind][1]
    if prefix is None:
        raise ValueError("run contexts use the existing archive run ID")
    return prefix + str(uuid4())


def _uuid(value, prefix):
    if not isinstance(value, str) or not value.startswith(prefix):
        raise ValueError("invalid record identity")
    suffix = value[len(prefix):]
    parsed = UUID(suffix)
    if str(parsed) != suffix or parsed.version != 4:
        raise ValueError("invalid record identity")


def _json(value) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode("utf-8")


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _digest(value):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ValueError("invalid revision hash")


def _valid_head(head):
    if (not isinstance(head, dict) or set(head) != {"revision", "sha256", "operation_id"}
            or type(head["revision"]) is not int or not 1 <= head["revision"] <= 10**12):
        raise RecoveryRequired("invalid record head")
    _digest(head["sha256"])
    _uuid(head["operation_id"], "op_")


def _bounded(value, depth=0):
    if depth > 32:
        raise ValueError("record nesting limit")
    if type(value) is dict:
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 160:
                raise ValueError("invalid record field")
            _bounded(item, depth + 1)
    elif type(value) is list:
        for item in value:
            _bounded(item, depth + 1)
    elif isinstance(value, str) and len(value) > 65536:
        raise ValueError("record text limit")
    elif value is not None and type(value) not in (str, int, float, bool):
        raise ValueError("record values must be JSON")


def _no_links(path: Path):
    for part in (path, *path.parents):
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            raise RecoveryRequired("record path contains a link")


def _sync_dir(path: Path):
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir(path: Path):
    _no_links(path)
    if not path.exists():
        _mkdir(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)
        _no_links(path)
        _sync_dir(path.parent)


def _atomic(path: Path, body: bytes):
    _mkdir(path.parent)
    _no_links(path)
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    pending = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
        os.replace(pending, path)
        _sync_dir(path.parent)
    finally:
        pending.unlink(missing_ok=True)


@dataclass(frozen=True)
class Ref:
    workspace: str
    kind: str
    id: str

    def __post_init__(self):
        if not isinstance(self.workspace, str) or not WORKSPACE_RE.fullmatch(self.workspace):
            raise ValueError("invalid record workspace")
        if self.kind not in COLLECTIONS:
            raise ValueError("unknown record kind")
        prefix = COLLECTIONS[self.kind][1]
        if prefix is None:
            if not isinstance(self.id, str) or not RUN_RE.fullmatch(self.id):
                raise ValueError("invalid run context ID")
            dt.date.fromisoformat(self.id[:10])
        else:
            _uuid(self.id, prefix)

    def as_dict(self):
        return {"workspace": self.workspace, "kind": self.kind, "id": self.id}


@dataclass(frozen=True)
class Change:
    ref: Ref
    expected: str | None
    data: dict


    pins: dict[str, Ref] | None = None


@dataclass(frozen=True)
class Revision:
    ref: Ref
    sha256: str
    record: dict


class Store:
    def __init__(self, root: Path, *, total_bytes: int, workspace_bytes: int,
                 authorize, validators):
        if (type(total_bytes) is not int or type(workspace_bytes) is not int
                or not 0 < workspace_bytes <= total_bytes):
            raise ValueError("explicit positive record quotas are required")
        self.root = Path(root).absolute()
        self.total_bytes = total_bytes
        self.workspace_bytes = workspace_bytes
        self.authorize = authorize
        self.validators = dict(validators)
        self._local = threading.local()

    def _folder(self, ref):
        path = self.root / ref.workspace / COLLECTIONS[ref.kind][0] / ref.id
        _no_links(path)
        return path

    def _permission(self, actor, action, ref):
        if (not isinstance(actor, str) or not actor.strip() or len(actor) > 320
                or self.authorize(actor, action, ref) is not True):
            raise PermissionError("record access refused")

    @contextmanager
    def _boundary(self):


        if getattr(self._local, "inside", False):


            try:
                if self._local.recovery_needed:
                    self._recover()
                    self._local.recovery_needed = False
                yield
            except BaseException:
                self._local.recovery_needed = True
                raise
            return
        _mkdir(self.root / TRANSACTIONS)
        with exclusive_file_lock(self.root / TRANSACTIONS / ".lock", timeout=15):
            self._recover()
            try:
                self._local.inside = True
                self._local.recovery_needed = False
                yield
            finally:
                self._local.inside = False
                self._local.recovery_needed = False

    def _head(self, ref):
        try:
            head = json.loads(safe_read(self._folder(ref) / "current.json", 1024))
        except FileNotFoundError:
            return None
        _valid_head(head)
        return head

    def _revision_path(self, ref, head):
        return self._folder(ref) / "revisions" / f'{head["revision"]:012d}-{head["sha256"]}.json'

    def _decode(self, ref, head, body):
        _valid_head(head)
        if _sha(body) != head["sha256"]:
            raise RecoveryRequired("record revision hash mismatch")
        record = json.loads(body)
        if not isinstance(record, dict):
            raise RecoveryRequired("record revision must be an object")
        if record.get("schema") != f"fred-{ref.kind}/1":
            raise UnsupportedSchema("unsupported record schema; evidence retained")
        if (record.get("id") != ref.id or record.get("workspace") != ref.workspace
                or record.get("revision") != head["revision"]
                or record.get("operation_id") != head["operation_id"]):
            raise RecoveryRequired("record revision identity mismatch")
        return Revision(ref, head["sha256"], record)

    def _read(self, ref):
        head = self._head(ref)
        if head is None:
            history = self._folder(ref) / "revisions"
            _no_links(history)
            if history.exists() and any(history.iterdir()):
                raise RecoveryRequired("record history exists without a current head")
            return None
        return self._decode(ref, head, safe_read(self._revision_path(ref, head), MAX_REVISION_BYTES))

    def read(self, actor: str, ref: Ref) -> Revision | None:
        return self.snapshot(actor, [ref])[0]

    def read_committed(self, actor: str, ref: Ref) -> Revision | None:


        self._permission(actor, "read", ref)
        value = self._read(ref)
        if value is None:
            return None
        operation = self.root / TRANSACTIONS / value.record["operation_id"]
        _no_links(operation)
        manifest = self._manifest(operation)
        try:
            committed = json.loads(safe_read(operation / "committed.json", 1024))
        except FileNotFoundError:
            raise RecoveryRequired("record publication is pending; recover before reading its projection") from None
        prepared = _sha(safe_read(operation / "prepared.json", MAX_TRANSACTION_BYTES))
        if (committed != {"prepared_sha256": prepared}
                or not any(entry["ref"] == ref.as_dict() and entry["new"]["sha256"] == value.sha256
                           for entry in manifest["entries"])):
            raise RecoveryRequired("record projection commit marker mismatch")
        return value

    def snapshot(self, actor: str, refs: list[Ref]) -> list[Revision | None]:
        with self._boundary():
            for ref in refs:
                self._permission(actor, "read", ref)
            return [self._read(ref) for ref in refs]

    def revision(self, actor: str, ref: Ref, number: int, sha256: str) -> Revision:
        _digest(sha256)
        if type(number) is not int or not 1 <= number <= 10**12:
            raise ValueError("invalid revision number")
        with self._boundary():
            self._permission(actor, "read", ref)
            path = self._folder(ref) / "revisions" / f"{number:012d}-{sha256}.json"
            body = safe_read(path, MAX_REVISION_BYTES)
            record = json.loads(body)
            head = {"revision": number, "sha256": sha256, "operation_id": record["operation_id"]}
            return self._decode(ref, head, body)

    def by_hash(self, actor: str, ref: Ref, sha256: str) -> Revision:
        _digest(sha256)
        with self._boundary():
            self._permission(actor, "read", ref)
            candidates = list((self._folder(ref) / "revisions").glob(f"*-{sha256}.json"))
            if len(candidates) != 1:
                raise Conflict("the loaded record revision is unavailable")
            body = safe_read(candidates[0], MAX_REVISION_BYTES)
            record = json.loads(body)
            head = {"revision": int(candidates[0].name.split("-", 1)[0]),
                    "sha256": sha256, "operation_id": record["operation_id"]}
            return self._decode(ref, head, body)

    def list(self, actor: str, workspace: str, kind: str) -> list[Revision]:

        probe = Ref(workspace, kind, "2000-01-01_INDEX_r01" if COLLECTIONS[kind][1] is None else new_id(kind))
        with self._boundary():
            self._permission(actor, "list", probe)
            folder = self._folder(probe).parent
            if not folder.exists():
                return []
            result = []
            for child in sorted(folder.iterdir()):
                ref = Ref(workspace, kind, child.name)
                self._permission(actor, "read", ref)
                record = self._read(ref)
                if record is not None:
                    result.append(record)
            return result

    def preserve_asset(self, actor: str, owner: Ref, body: bytes, *, media_type: str, name: str):
        return self.preserve_assets(actor, owner, [(body, media_type, name)])[0]

    def preserve_assets(self, actor: str, owner: Ref, items):


        prepared = []
        for body, media_type, name in items:
            if not isinstance(body, bytes) or not 0 < len(body) <= MAX_ASSET_BYTES:
                raise ValueError("record asset size limit")
            if (not isinstance(name, str) or not 0 < len(name) <= 160
                    or not isinstance(media_type, str)
                    or not re.fullmatch(r"[A-Za-z0-9.+-]{1,64}/[A-Za-z0-9.+-]{1,64}", media_type)):
                raise ValueError("invalid asset description")
            prepared.append((body, media_type, name, _sha(body)))
        with self._boundary():
            self._permission(actor, "write", owner)
            if self._read(owner) is None:
                raise ValueError("asset owner does not exist")
            from . import record_asset_index
            for body, media_type, _, _ in prepared:
                if media_type == record_asset_index.MEDIA:
                    index = record_asset_index.decode(body)
                    for item in index["files"]:
                        child = item["asset"]
                        child_owner, child_path = self._asset_path(child)
                        if child_owner != owner:
                            raise PermissionError("evidence index members must belong to its owner")
                        raw = safe_read(child_path, MAX_ASSET_BYTES)
                        if len(raw) != child["byte_length"] or _sha(raw) != child["sha256"]:
                            raise RecoveryRequired("evidence index member failed integrity check")
            pending, result = {}, []
            for body, media_type, name, digest in prepared:
                target = self._folder(owner) / "assets" / digest / "content"
                _no_links(target)
                if target.exists():
                    if safe_read(target, MAX_ASSET_BYTES) != body:
                        raise RecoveryRequired("existing asset failed integrity check")
                elif target in pending and pending[target] != body:
                    raise RecoveryRequired("asset digest collision")
                else:
                    pending[target] = body
                result.append({"workspace": owner.workspace, "path": target.relative_to(self.root / owner.workspace).as_posix(),
                    "sha256": digest, "byte_length": len(body), "media_type": media_type, "original_name": name})
            if pending:
                total, own = self._usage()
                needed = sum(map(len, pending.values()))
                reserve = MAX_REVISION_BYTES * 2 + 16384
                if (total + needed + reserve > self.total_bytes
                        or own.get(owner.workspace, 0) + needed + reserve > self.workspace_bytes
                        or shutil.disk_usage(self.root).free < needed + reserve):
                    raise QuotaExceeded("asset storage limit reached; existing evidence retained")
                for target, body in pending.items():
                    _atomic(target, body)
            return result

    def asset(self, actor: str, reference: dict) -> bytes:
        return self.read_assets(actor, [reference])[0]

    def read_assets(self, actor: str, references) -> list[bytes]:

        paths = [(reference, *self._asset_path(reference)) for reference in references]
        with self._boundary():
            owners = set()
            for _, owner, _ in paths:
                if owner not in owners:
                    self._permission(actor, "read", owner)
                    if self._read(owner) is None:
                        raise RecoveryRequired("asset owner is missing")
                    owners.add(owner)
            cache, result = {}, []
            for reference, _, target in paths:
                if target not in cache:
                    body = safe_read(target, MAX_ASSET_BYTES)
                    cache[target] = body, _sha(body)
                body, digest = cache[target]
                if len(body) != reference["byte_length"] or digest != reference["sha256"]:
                    raise RecoveryRequired("asset bytes do not match their reference")
                result.append(body)
            return result

    def _asset_path(self, reference):
        if not isinstance(reference, dict) or set(reference) != {
                "workspace", "path", "sha256", "byte_length", "media_type", "original_name"}:
            raise ValueError("invalid asset reference")
        _digest(reference["sha256"])
        if type(reference["byte_length"]) is not int or not 0 < reference["byte_length"] <= MAX_ASSET_BYTES:
            raise ValueError("invalid asset length")
        path = reference["path"]
        if not isinstance(path, str):
            raise ValueError("invalid asset location")
        parts = path.split("/")
        if len(parts) != 5 or parts[2:] != ["assets", reference["sha256"], "content"]:
            raise ValueError("invalid asset location")
        kinds = {folder: kind for kind, (folder, _) in COLLECTIONS.items()}
        if parts[0] not in kinds:
            raise ValueError("invalid asset owner")
        owner = Ref(reference["workspace"], kinds[parts[0]], parts[1])
        return owner, self._folder(owner) / "assets" / reference["sha256"] / "content"

    def _usage(self):
        total = 0
        workspaces = {}
        roots = [(self.root / name, None) for name in (TRANSACTIONS, SNAPSHOTS, "_record-migrations")]
        for ws in self.root.iterdir():
            if WORKSPACE_RE.fullmatch(ws.name) and ws.is_dir():
                roots.extend((ws / folder, ws.name) for folder, _ in COLLECTIONS.values())
        for root, ws in roots:
            _no_links(root)
            for parent, dirs, files in os.walk(root, followlinks=False):
                file_names = set(files)
                for name in dirs + files:
                    path = Path(parent) / name
                    _no_links(path)
                    info = path.stat()
                    if name in file_names:
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise RecoveryRequired("record store contains a non-regular file")
                        total += info.st_size
                        if ws is not None:
                            workspaces[ws] = workspaces.get(ws, 0) + info.st_size
        return total, workspaces

    def commit(self, actor: str, operation_id: str, changes: list[Change], *, invariant=None):


        _uuid(operation_id, "op_")
        if not 1 <= len(changes) <= MAX_CHANGES or len({c.ref for c in changes}) != len(changes):
            raise ValueError("invalid record change set")
        request = {"actor": actor, "changes": []}
        preceding = set()
        for change in changes:
            if change.expected is not None:
                _digest(change.expected)
            if type(change.data) is not dict:
                raise ValueError("record data must be an object")
            _bounded(change.data)
            item = {"ref": change.ref.as_dict(), "expected": change.expected, "data": change.data}
            if change.pins is not None and type(change.pins) is not dict:
                raise ValueError("invalid transaction pins")
            if change.pins:
                if len(change.pins) > MAX_CHANGES:
                    raise ValueError("invalid transaction pins")
                for field, target in change.pins.items():
                    if (not isinstance(field, str) or field not in change.data or change.data[field] is not None
                            or not isinstance(target, Ref) or target not in preceding):
                        raise ValueError("transaction pins require null fields and earlier changes")
                item["pins"] = {field: target.as_dict() for field, target in change.pins.items()}
            request["changes"].append(item)
            preceding.add(change.ref)
        payload = _json(request)
        if len(payload) > MAX_TRANSACTION_BYTES:
            raise ValueError("record transaction size limit")
        payload_hash = _sha(payload)
        frozen = json.loads(payload)
        changes = [Change(Ref(**item["ref"]), item["expected"], item["data"],
                          {field: Ref(**target) for field, target in item.get("pins", {}).items()})
                   for item in frozen["changes"]]
        with self._boundary():
            for change in changes:
                self._permission(actor, "write", change.ref)
                for target in change.pins.values():
                    self._permission(actor, "read", target)
            operation = self.root / TRANSACTIONS / operation_id
            _no_links(operation)
            if operation.exists():
                manifest = self._manifest(operation)
                if manifest["payload_sha256"] != payload_hash:
                    raise Conflict("operation ID already used with different input")
                return self._results(operation, manifest)
            now = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
            entries, bodies, own_added, prepared_pins = [], [], {}, {}
            for change in changes:
                old = self._head(change.ref)
                if (old["sha256"] if old else None) != change.expected:
                    raise Conflict("record changed; reload and reconcile the saved draft")
                previous = self._read(change.ref)
                validator = self.validators.get(change.ref.kind)
                if validator is None:
                    raise UnsupportedSchema("no writer for this record kind")
                data = dict(change.data)
                for field, target in change.pins.items():
                    data[field] = prepared_pins[target]
                validator(json.loads(_json(data)))
                record = {"schema": f"fred-{change.ref.kind}/1", "id": change.ref.id,
                          "workspace": change.ref.workspace, "revision": old["revision"] + 1 if old else 1,
                          "previous_revision_sha256": change.expected, "operation_id": operation_id,
                          "created_at": previous.record["created_at"] if previous else now,
                          "updated_at": now, "actor": actor, "data": data}
                body = _json(record)
                if len(body) > MAX_REVISION_BYTES:
                    raise ValueError("record revision size limit")
                head = {"revision": record["revision"], "sha256": _sha(body), "operation_id": operation_id}
                prepared_pins[change.ref] = {**change.ref.as_dict(), "revision": head["revision"], "sha256": head["sha256"]}
                entries.append({"ref": change.ref.as_dict(), "old": old, "new": head})
                bodies.append(body)
                ws = change.ref.workspace
                own_added[ws] = own_added.get(ws, 0) + len(body) + 2048
            if invariant is not None:
                invariant(self._read)
            manifest = {"schema": "fred-transaction/1", "operation_id": operation_id,
                        "payload_sha256": payload_hash, "entries": entries}
            manifest_body = _json(manifest)
            total, own = self._usage()
            added = sum(map(len, bodies)) * 2 + len(manifest_body) + 4096 * (len(entries) + 1)
            if (total + added > self.total_bytes
                    or any(own.get(ws, 0) + size > self.workspace_bytes for ws, size in own_added.items())
                    or shutil.disk_usage(self.root).free < added):
                raise QuotaExceeded("record storage limit reached; existing evidence retained")
            staging = Path(tempfile.mkdtemp(prefix=".pending-", dir=operation.parent))
            for index, body in enumerate(bodies):
                _atomic(staging / f"{index}.json", body)
            _atomic(staging / "prepared.json", manifest_body)
            staging.rename(operation)
            _sync_dir(operation.parent)
            self._finish(operation, manifest)
            return self._results(operation, manifest)

    def _manifest(self, operation, *, body=None):
        if body is None:
            body = safe_read(operation / "prepared.json", MAX_TRANSACTION_BYTES)
        manifest = json.loads(body)
        if (manifest.get("schema") != "fred-transaction/1"
                or manifest.get("operation_id") != operation.name
                or not isinstance(manifest.get("entries"), list)
                or not 1 <= len(manifest["entries"]) <= MAX_CHANGES):
            raise RecoveryRequired("invalid prepared record transaction")
        _digest(manifest["payload_sha256"])
        for entry in manifest["entries"]:
            Ref(**entry["ref"])
            _valid_head(entry["new"])
            if entry["old"] is not None:
                _valid_head(entry["old"])
        return manifest

    def _results(self, operation, manifest):
        return [self._decode(Ref(**entry["ref"]), entry["new"],
                             safe_read(operation / f"{i}.json", MAX_REVISION_BYTES))
                for i, entry in enumerate(manifest["entries"])]

    def _finish(self, operation, manifest):
        revisions = self._results(operation, manifest)
        if len({revision.ref for revision in revisions}) != len(revisions):
            raise RecoveryRequired("duplicate record in prepared transaction")
        for entry, revision in zip(manifest["entries"], revisions):
            old, new = entry["old"], entry["new"]
            if (new["operation_id"] != operation.name
                    or new["revision"] != (old["revision"] + 1 if old else 1)
                    or revision.record["previous_revision_sha256"] != (old["sha256"] if old else None)
                    or self._head(revision.ref) not in (old, new)):
                raise RecoveryRequired("unexpected head during record recovery")
            target = self._revision_path(revision.ref, new)
            if target.exists() and _sha(safe_read(target, MAX_REVISION_BYTES)) != new["sha256"]:
                raise RecoveryRequired("existing immutable revision differs")
        for index, (entry, revision) in enumerate(zip(manifest["entries"], revisions)):
            target = self._revision_path(revision.ref, entry["new"])
            if not target.exists():
                _atomic(target, safe_read(operation / f"{index}.json", MAX_REVISION_BYTES))
            _atomic(self._folder(revision.ref) / "current.json", _json(entry["new"]))
        prepared_hash = _sha(safe_read(operation / "prepared.json", MAX_TRANSACTION_BYTES))
        _atomic(operation / "committed.json", _json({"prepared_sha256": prepared_hash}))

    def _recover(self):
        for operation in sorted((self.root / TRANSACTIONS).iterdir()):
            _no_links(operation)
            if operation.name.startswith("."):
                continue
            _uuid(operation.name, "op_")
            prepared = safe_read(operation / "prepared.json", MAX_TRANSACTION_BYTES)
            manifest = self._manifest(operation, body=prepared)
            try:
                committed = json.loads(safe_read(operation / "committed.json", 1024))
            except FileNotFoundError:
                self._finish(operation, manifest)
            else:
                prepared_hash = _sha(prepared)
                if committed != {"prepared_sha256": prepared_hash}:
                    raise RecoveryRequired("record commit marker mismatch")
