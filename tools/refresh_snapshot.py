from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sys

_REQUIRED_FILES = (
    "pyproject.toml",
    "src/waam_pipeline/__init__.py",
    "src/waam_pipeline/server.py",
)

_HEX_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON", "PRN", "AUX", "NUL",
        "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
        "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
    }
)


class SyncSecurityError(Exception):
    pass


@dataclass(frozen=True)
class SyncPlan:
    commit: str
    files_to_write: dict[str, bytes]
    stale_files: list[Path]
    missing_files: list[str]
    mismatched_files: list[str]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Refresh public waam-pipeline repository from a sanitized export."
    )
    parser.add_argument(
        "--source",
        required=True,
        type=Path,
        help="Path to sanitized export directory containing snapshot-manifest.json",
    )
    parser.add_argument(
        "--destination",
        required=True,
        type=Path,
        help="Path to public repository root",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check synchronization status without mutating destination",
    )
    return parser.parse_args(argv)


def _is_symlink_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc) and is_junc():
        return True
    return False


def _verify_no_symlinks_in_ancestors(path: Path) -> None:
    current = path.absolute()
    while True:
        if _is_symlink_or_junction(current):
            raise SyncSecurityError(
                f"Symlink or junction rejected in path or ancestor: {current}"
            )
        parent = current.parent
        if parent == current:
            break
        current = parent


def _validate_hex(value: str, regex: re.Pattern[str], label: str) -> None:
    if not isinstance(value, str) or not regex.fullmatch(value):
        raise SyncSecurityError(f"Invalid {label} (expected exact hex string): {value!r}")


def _validate_rel_path(rel_str: str) -> None:
    if not isinstance(rel_str, str) or not rel_str:
        raise SyncSecurityError(f"Relative path must be a non-empty string: {rel_str!r}")
    if "\\" in rel_str or rel_str.startswith("/"):
        raise SyncSecurityError(f"Illegal path separators or leading slash: {rel_str!r}")

    parts = rel_str.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise SyncSecurityError(f"Empty or dot traversal component in path: {rel_str!r}")
        if ":" in part:
            raise SyncSecurityError(f"Colon forbidden in path component (drive/ADS): {part!r}")
        if part.endswith(" ") or part.endswith("."):
            raise SyncSecurityError(
                f"Trailing space or dot forbidden in path component: {part!r}"
            )
        stem = part.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED_NAMES:
            raise SyncSecurityError(f"Windows reserved device name forbidden: {part!r}")

    if rel_str == "pyproject.toml":
        return
    if rel_str.startswith("src/waam_pipeline/") and len(rel_str) > len("src/waam_pipeline/"):
        return
    raise SyncSecurityError(f"Path outside allowed public source set: {rel_str!r}")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _scan_no_symlinks_or_special(root: Path, resolved_root: Path) -> None:
    if not root.exists():
        return
    for item in root.rglob("*"):
        if _is_symlink_or_junction(item):
            raise SyncSecurityError(f"Symlink or junction detected: {item}")
        try:
            res_item = item.resolve()
            res_item.relative_to(resolved_root)
        except (ValueError, OSError) as exc:
            raise SyncSecurityError(f"Resolved path escaped intended root: {item}") from exc
        if not item.is_file() and not item.is_dir():
            raise SyncSecurityError(f"Non-regular filesystem object detected: {item}")


def build_sync_plan(raw_src: Path, raw_dst: Path) -> SyncPlan:

    _verify_no_symlinks_in_ancestors(raw_src)
    _verify_no_symlinks_in_ancestors(raw_dst)

    resolved_src = raw_src.resolve()
    resolved_dst = raw_dst.resolve()

    if not resolved_src.is_dir():
        raise SyncSecurityError(f"Source directory does not exist or is not a dir: {raw_src}")
    if not resolved_dst.is_dir():
        raise SyncSecurityError(f"Destination directory does not exist or is not a dir: {raw_dst}")

    if (
        resolved_src == resolved_dst
        or resolved_src in resolved_dst.parents
        or resolved_dst in resolved_src.parents
    ):
        raise SyncSecurityError(
            f"Source ({resolved_src}) and destination ({resolved_dst}) must be distinct and non-overlapping."
        )


    if not (resolved_dst / "README.md").is_file() or not (resolved_dst / "LICENSE").is_file():
        raise SyncSecurityError("Destination root missing required public README.md or LICENSE.")


    manifest_path = raw_src / "snapshot-manifest.json"
    if not manifest_path.is_file() or _is_symlink_or_junction(manifest_path):
        raise SyncSecurityError(f"Manifest not found or is a symlink: {manifest_path}")

    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception as exc:
        raise SyncSecurityError(f"Failed to read or parse manifest: {exc}") from exc

    if not isinstance(manifest, dict):
        raise SyncSecurityError("Manifest root must be a JSON object.")

    commit = manifest.get("commit")
    _validate_hex(commit, _HEX_40_RE, "commit hash")

    files_map = manifest.get("files")
    if not isinstance(files_map, dict):
        raise SyncSecurityError("Manifest 'files' property must be a JSON object.")


    seen_lower: dict[str, str] = {}
    normalized_files: dict[str, str] = {}
    for rel_path, expected_hash in files_map.items():
        _validate_rel_path(rel_path)
        lower_key = rel_path.lower()
        if lower_key in seen_lower:
            raise SyncSecurityError(
                f"Case-insensitive duplicate path collision: {rel_path!r} and {seen_lower[lower_key]!r}"
            )
        seen_lower[lower_key] = rel_path

        _validate_hex(expected_hash, _HEX_64_RE, f"sha256 hash for {rel_path}")
        normalized_files[rel_path] = expected_hash.lower()

    for req in _REQUIRED_FILES:
        if req not in normalized_files:
            raise SyncSecurityError(f"Manifest missing required component: {req}")


    sorted_paths = sorted(normalized_files.keys())
    for i, p1 in enumerate(sorted_paths):
        prefix = p1 + "/"
        for p2 in sorted_paths[i + 1:]:
            if p2.startswith(prefix):
                raise SyncSecurityError(
                    f"Prefix file/directory collision between {p1!r} and {p2!r}"
                )


    _scan_no_symlinks_or_special(raw_src, resolved_src)
    expected_source_rel = set(normalized_files.keys())
    for item in raw_src.rglob("*"):
        if item.is_file():
            rel = item.relative_to(raw_src).as_posix()
            if rel == "snapshot-manifest.json":
                continue
            if rel not in expected_source_rel:
                raise SyncSecurityError(f"Unexpected file in source directory: {rel}")


    files_to_write: dict[str, bytes] = {}
    for rel_path, expected_hash in normalized_files.items():
        src_file = raw_src / rel_path
        if _is_symlink_or_junction(src_file) or not src_file.is_file():
            raise SyncSecurityError(f"Source file missing or non-regular: {rel_path}")
        data = src_file.read_bytes()
        actual_hash = _sha256_bytes(data)
        if actual_hash != expected_hash:
            raise SyncSecurityError(
                f"Source hash mismatch for {rel_path}: expected {expected_hash}, got {actual_hash}"
            )
        files_to_write[rel_path] = data


    dst_src_pkg = raw_dst / "src" / "waam_pipeline"
    dst_src_dir = raw_dst / "src"
    _scan_no_symlinks_or_special(dst_src_dir, resolved_dst / "src")

    _verify_no_symlinks_in_ancestors(dst_src_dir)
    dst_pyproject = raw_dst / "pyproject.toml"
    _verify_no_symlinks_in_ancestors(dst_pyproject)
    if dst_pyproject.exists():
        if _is_symlink_or_junction(dst_pyproject) or not dst_pyproject.is_file():
            raise SyncSecurityError(f"Destination pyproject.toml is not a regular file: {dst_pyproject}")


    stale_files: list[Path] = []
    if dst_src_pkg.is_dir():
        for item in dst_src_pkg.rglob("*"):
            if item.is_file():
                rel = item.relative_to(raw_dst).as_posix()
                if rel not in expected_source_rel:
                    stale_files.append(item)


    for rel_path in sorted_paths:
        target_path = raw_dst / rel_path
        _verify_no_symlinks_in_ancestors(target_path)
        try:
            res_target = target_path.resolve()
            res_target.relative_to(resolved_dst)
        except (ValueError, OSError) as exc:
            raise SyncSecurityError(f"Destination path escapes root: {rel_path}") from exc

        if target_path.exists() and not target_path.is_file():
            raise SyncSecurityError(f"Destination target is not a regular file: {rel_path}")


        curr = target_path.parent
        while curr != raw_dst and curr not in raw_dst.parents:
            if curr.exists():
                if _is_symlink_or_junction(curr):
                    raise SyncSecurityError(f"Intermediate destination is symlink/junction: {curr}")
                if not curr.is_dir():
                    raise SyncSecurityError(f"Intermediate destination path conflict: {curr}")
            curr = curr.parent


    missing_files: list[str] = []
    mismatched_files: list[str] = []
    for rel_path, expected_hash in normalized_files.items():
        dst_file = raw_dst / rel_path
        if not dst_file.exists():
            missing_files.append(rel_path)
        elif not dst_file.is_file() or _is_symlink_or_junction(dst_file):
            mismatched_files.append(rel_path)
        else:
            if _sha256_file(dst_file) != expected_hash:
                mismatched_files.append(rel_path)

    return SyncPlan(
        commit=commit,
        files_to_write=files_to_write,
        stale_files=stale_files,
        missing_files=missing_files,
        mismatched_files=mismatched_files,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        plan = build_sync_plan(args.source, args.destination)
    except (SyncSecurityError, OSError) as exc:
        print(f"Security/validation error: {exc}", file=sys.stderr)
        return 1

    clean = not plan.missing_files and not plan.mismatched_files and not plan.stale_files

    if args.check:
        if clean:
            print(
                f"Destination matches snapshot at commit {plan.commit} "
                f"({len(plan.files_to_write)} files verified)."
            )
            return 0

        print(
            f"Check mismatch summary: {len(plan.missing_files)} missing, "
            f"{len(plan.mismatched_files)} mismatched, {len(plan.stale_files)} stale.",
            file=sys.stderr,
        )
        for p in plan.missing_files:
            print(f"  Missing: {p}", file=sys.stderr)
        for p in plan.mismatched_files:
            print(f"  Mismatched: {p}", file=sys.stderr)
        for f in plan.stale_files:
            rel = f.relative_to(args.destination).as_posix()
            print(f"  Stale: {rel}", file=sys.stderr)
        return 2


    for stale in plan.stale_files:
        stale.unlink()


    dst_src_pkg = args.destination / "src" / "waam_pipeline"
    if dst_src_pkg.is_dir():
        for dirpath in sorted(dst_src_pkg.glob("**/*"), key=lambda p: len(p.parts), reverse=True):
            if dirpath.is_dir() and not _is_symlink_or_junction(dirpath):
                try:
                    dirpath.rmdir()
                except OSError:
                    pass


    for rel_path, data in plan.files_to_write.items():
        dst_file = args.destination / rel_path
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        dst_file.write_bytes(data)

    print(
        f"Synchronized public snapshot to commit {plan.commit}: "
        f"{len(plan.files_to_write)} files synced, {len(plan.stale_files)} stale files removed."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
