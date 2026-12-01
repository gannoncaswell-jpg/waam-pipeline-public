from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import threading
import zlib

from .accounts import exclusive_file_lock
from . import thermal_calibration as tc

_LOCK = threading.RLock()
MAX_BYTES = 32 * 1024 * 1024
MAX_SWITCHES = 256


def _bytes(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def _key(serial, emissivity) -> str:
    if not isinstance(serial, str) or not serial or len(serial) > 128:
        raise ValueError("camera serial is required")
    return hashlib.sha256(_bytes([serial, tc.emissivity_key(emissivity)])).hexdigest()


def _root(saves: Path, *, create=False) -> Path:
    parent = Path(saves).absolute() / "_cell"
    root = parent / "thermal-range-history"
    if parent.is_symlink() or root.is_symlink():
        raise ValueError("calibration storage cannot be a symbolic link")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def _read(path: Path) -> bytes:
    from .job_archive import safe_read
    return safe_read(path, MAX_BYTES)


def _atomic(path: Path, body: bytes, *, immutable=False) -> None:
    if len(body) > MAX_BYTES or path.is_symlink():
        raise ValueError("invalid or oversized calibration file")
    if immutable and path.exists():
        if _read(path) != body:
            raise ValueError("calibration history identity differs")
        return
    temporary = path.with_name("." + path.name + "." + secrets.token_hex(8))
    try:
        with open(temporary, "xb") as stream:
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _manifest(saves: Path) -> dict:
    path = _root(saves).parent / "thermal-range-calibration.json"
    if not path.exists():
        return {"schema": tc.SCHEMA, "kind": "index", "current": {}, "candidates": {},
                "records": [], "switches": {}, "diagnostics": []}
    result = json.loads(_read(path))
    if result.get("schema") != tc.SCHEMA or result.get("kind") != "index":
        raise ValueError("unknown range calibration store schema")
    return result


@contextmanager
def _locked(saves: Path):
    with _LOCK:
        root = _root(saves, create=True)
        with exclusive_file_lock(root / ".lock", timeout=30):
            yield root, _manifest(saves)


def _save(saves, manifest):
    _atomic(_root(saves).parent / "thermal-range-calibration.json", _bytes(manifest))


def record(saves: Path, identifier: str) -> dict:
    if not isinstance(identifier, str) or re.fullmatch(r"[0-9a-f]{64}", identifier) is None:
        raise ValueError("invalid calibration record id")
    result = json.loads(_read(_root(saves) / (identifier + ".json")))
    body = {k: v for k, v in result.items() if k != "id"}
    if result.get("id") != identifier or hashlib.sha256(_bytes(body)).hexdigest() != identifier:
        raise ValueError("calibration record hash differs")
    return result


def _publish(root, manifest, value):
    identifier = hashlib.sha256(_bytes(value)).hexdigest()
    result = {**value, "id": identifier}
    _atomic(root / (identifier + ".json"), _bytes(result), immutable=True)
    if identifier not in manifest["records"]:
        if len(manifest["records"]) >= 2048:
            raise ValueError("calibration history is full; preserve it before archiving")
        manifest["records"].append(identifier)
    return result


def current(saves: Path, serial: str, emissivity: float) -> dict | None:
    identifier = _manifest(saves)["current"].get(_key(serial, emissivity))
    if identifier is None:
        return None
    result = record(saves, identifier)
    if (not result.get("accepted_by") or not result.get("accepted_at")
            or result.get("serial") != serial
            or tc.emissivity_key(result.get("emissivity")) != tc.emissivity_key(emissivity)):
        raise ValueError("current calibration is not accepted for this camera")
    return result


def for_recording(saves: Path, run_key: str, emissivity: float) -> dict | None:

    if not isinstance(run_key, str) or re.fullmatch(r"[0-9a-f]{32}", run_key) is None:
        return None
    if not tc.finite(emissivity) or not 0 < emissivity <= 1:
        return None
    found = []
    for identifier in _manifest(saves)["current"].values():
        value = record(saves, identifier)
        if not value.get("accepted_by") or not value.get("accepted_at"):
            continue
        if any(b["run_key"] == run_key and tc.emissivity_key(b["emissivity"]) == tc.emissivity_key(emissivity)
               and b["serial"] == value["serial"] for b in value.get("recording_identities", [])):
            found.append(value)
    return found[0] if len(found) == 1 else None


def _sample_document(pairs):
    first = pairs[0]
    hashes = sorted({sha for p in pairs for sha in p.cooling_frames})
    positions = {sha: i for i, sha in enumerate(hashes)}
    return {"evidence": first.evidence, "before_at": first.before_at, "after_at": first.after_at,
            "cooling_hashes": hashes,
            "pixels": [[p.pixel, p.reported_c, p.case1_c, p.correction_c, p.estimate_c,
                        [positions[sha] for sha in p.cooling_frames]]
                       for p in pairs if tc.finite(p.estimate_c) and tc.finite(p.correction_c)]}


def _samples(root, switch):
    body = _read(root / (switch["samples_sha"] + ".z"))
    if hashlib.sha256(body).hexdigest() != switch["samples_sha"]:
        raise ValueError("calibration pixel evidence hash differs")
    decoder = zlib.decompressobj()
    raw = decoder.decompress(body, MAX_BYTES + 1)
    if len(raw) > MAX_BYTES or not decoder.eof or decoder.unused_data:
        raise ValueError("invalid calibration pixel evidence")
    value = json.loads(raw)
    return [tc.PixelPair(p[0], p[1], p[2], value["before_at"], value["after_at"], value["evidence"],
                         p[3], p[4], tuple(value["cooling_hashes"][i] for i in p[5])) for p in value["pixels"]]


def _refit(root, manifest, key, commit):
    selected = [s for s in manifest["switches"].values()
                if s["key"] == key and s["decision"] in ("eligible", "accepted")]
    if not selected:
        return None
    fingerprint = hashlib.sha256(_bytes(sorted(s["samples_sha"] for s in selected))).hexdigest()
    previous = manifest["candidates"].get(key)
    if previous:
        prior = json.loads(_read(root / (previous + ".json")))
        if prior.get("input_sha") == fingerprint:
            return prior
    pairs = [p for s in selected for p in _samples(root, s)]
    fitted = tc.fit(pairs)
    value = {**fitted, "fit_at": _now(), "fred_commit": commit, "input_sha": fingerprint,
             "accepted_by": None, "accepted_at": None}
    result = _publish(root, manifest, value)
    manifest["candidates"][key] = result["id"]
    return result


def extend(saves: Path, pairs: list[tc.PixelPair], *, commit: str = "unknown") -> dict:

    fitted = tc.fit(pairs)
    if len(fitted["switches"]) != 1:
        raise ValueError("extend accepts one switch at a time")
    summary = fitted["switches"][0]
    key = _key(fitted["serial"], fitted["emissivity"])
    data = zlib.compress(_bytes(_sample_document(pairs)), level=6)
    digest = hashlib.sha256(data).hexdigest()
    with _locked(saves) as (root, manifest):
        previous = manifest["switches"].get(summary["id"])
        if previous:
            if previous["samples_sha"] != digest:
                raise ValueError("existing switch differs; retain original evidence and review the source")
            return {"switch": previous, "candidate": manifest["candidates"].get(key)}
        if len(manifest["switches"]) >= MAX_SWITCHES:
            raise ValueError("calibration switch history is full")
        baseline_id = manifest["current"].get(key) or manifest["candidates"].get(key)
        baseline = record(saves, baseline_id) if baseline_id else None
        conflicts = []
        if baseline:
            for row in fitted["bins"]:
                reference = tc.apply(baseline, row["reported_c"])
                if row["count"] >= tc.MIN_PIXELS and reference and abs(row["estimate_c"] - reference[0]) > 2 * reference[1]:
                    conflicts.append(row["low_c"])
        switch = {**summary, "key": key, "samples_sha": digest, "conflicting_bins": conflicts,
                  "decision": "flagged" if conflicts else "eligible", "review_by": None, "review_at": None}
        _atomic(root / (digest + ".z"), data, immutable=True)
        manifest["switches"][summary["id"]] = switch
        candidate = _refit(root, manifest, key, commit)
        _save(saves, manifest)
        return {"switch": switch, "candidate": candidate["id"] if candidate else None}


def _actor(by):
    if not isinstance(by, str) or not by.strip() or len(by) > 200 or not by.isprintable():
        raise ValueError("a human reviewer name is required")
    return by.strip()


def accept(saves: Path, identifier: str, *, by: str) -> dict:
    by = _actor(by)
    with _locked(saves) as (root, manifest):
        value = record(saves, identifier)
        key = _key(value["serial"], value["emissivity"])
        if manifest["candidates"].get(key) != identifier:
            raise ValueError("candidate changed; reload and review the latest curve")
        prior_id = manifest["current"].get(key)
        if prior_id:
            prior = record(saves, prior_id)
            if prior.get("candidate_id") == identifier:
                return prior
        if not any(b["count"] >= tc.MIN_PIXELS for b in value["bins"]):
            raise ValueError("no calibrated coverage to accept")
        accepted = _publish(root, manifest, {**{k: v for k, v in value.items() if k != "id"},
                            "candidate_id": identifier, "accepted_by": by, "accepted_at": _now()})
        manifest["current"][key] = accepted["id"]
        _save(saves, manifest)
        return accepted


def review_switch(saves: Path, identifier: str, decision: str, *, by: str, commit="unknown"):
    by = _actor(by)
    if decision not in ("accepted", "rejected"):
        raise ValueError("invalid switch review")
    with _locked(saves) as (root, manifest):
        switch = manifest["switches"].get(identifier)
        if switch is None or switch["decision"] != "flagged":
            raise ValueError("switch is not awaiting review")
        switch.update(decision=decision, review_by=by, review_at=_now())
        _refit(root, manifest, switch["key"], commit)
        _save(saves, manifest)
    return switch


def view(saves: Path) -> dict:
    manifest = _manifest(saves)
    return {"current": [record(saves, i) for i in manifest["current"].values()],
            "candidates": [record(saves, i) for i in manifest["candidates"].values()],
            "switches": list(manifest["switches"].values()), "diagnostics": manifest["diagnostics"]}


def diagnostics(saves, rows):
    with _locked(saves) as (_root_path, manifest):
        manifest["diagnostics"] = rows[-100:]
        _save(saves, manifest)


def cli(argv=None):
    from .thermal_calibration_ingest import fit_runs
    parser = argparse.ArgumentParser(description='Atomic, auditable range calibration history. Fitting never accepts a curve.')
    parser.add_argument("action", choices=["fit", "compare"])
    parser.add_argument("--runs", nargs="+", default=[])
    parser.add_argument("--saves", type=Path, default=Path("saves"))
    parser.add_argument("--accept", action="store_true")
    parser.add_argument("--by")
    parser.add_argument("--source-dir", type=Path, help="explicit historical Mono16 recording directory")
    parser.add_argument("--scope", help="verified build identity for historical originals")
    parser.add_argument("--legacy-curve", action="store_true", help="comparison only; never stores estimates")
    parser.add_argument("--reported", type=float, nargs="+")
    args = parser.parse_args(argv)
    if args.action == "compare":
        if not args.legacy_curve or not args.reported or args.accept:
            parser.error("compare requires --legacy-curve --reported and cannot accept a curve")
        from .interpass_camera import estimate_below_floor_c
        print(json.dumps([{"reported_c": c, "unvalidated_legacy_estimate_c": estimate_below_floor_c(c)}
                          for c in args.reported], allow_nan=False))
        return 0
    if args.legacy_curve or not args.runs:
        parser.error("fit requires --runs and refuses --legacy-curve")
    if args.accept and not args.by:
        parser.error("--accept requires --by naming the human reviewer")
    if args.source_dir:
        from .thermal_calibration_ingest import fit_originals
        if not args.scope:
            parser.error("--source-dir requires --scope naming the verified build")
        result = fit_originals(args.saves, args.source_dir, args.runs, scope=args.scope)
    else:
        result = fit_runs(args.saves, args.runs)
    if args.accept:
        from .thermal_calibration_refresh import refresh
        accepted = [accept(args.saves, i, by=args.by) for i in result["candidates"]]
        result["accepted"] = [r["id"] for r in accepted]
        result["refresh"] = [refresh(args.saves, r, actor=args.by) for r in accepted]
    print(json.dumps(result))
    return 0
