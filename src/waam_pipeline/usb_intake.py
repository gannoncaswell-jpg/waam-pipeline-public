from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys

from . import arcmon, runs, var_dat

STATE_NAME = ".usb-intake-state.json"
INDEX_NAME = "intake-index.csv"
MARKER_NAME = "WAAM-STICK.json"
INDEX_FIELDS = ("when", "kind", "stick", "original", "new_name", "raw_name", "sha256",
                "rows_before", "rows_after", "summary")
MAX_BYTES = 64 * 1024 * 1024
_ARC_MAGIC = b"//ARC_MONDATA"
_ARC_END = "//ARC_MONDATAEND"
_SKIP_DIRS = {"system volume information", "$recycle.bin"}
_STICK_ID = re.compile(r"[A-Za-z0-9-]{1,32}")


class _Unreadable(Exception):
    pass


def _slug(text: str, limit: int = 24) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:limit].strip("-")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_drive_root(path: Path) -> bool:
    return path == Path(path.anchor)


def volume_label(path: Path) -> str:

    if os.name != "nt":
        return ""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(261)
        if ctypes.windll.kernel32.GetVolumeInformationW(path.anchor, buf, 261, None, None, None, None, 0):
            return buf.value
    except (OSError, AttributeError, ValueError):
        pass
    return ""


def _set_volume_label(path: Path, label: str) -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.SetVolumeLabelW(path.anchor, label))
    except (OSError, AttributeError, ValueError):
        return False


def _stamp(seconds: float) -> str:
    return dt.datetime.fromtimestamp(seconds).strftime("%Y-%m-%d_%H%M%S")


def _ranges(indices) -> str:
    spans: list[list[int]] = []
    for i in sorted(indices):
        if spans and i == spans[-1][1] + 1:
            spans[-1][1] = i
        else:
            spans.append([i, i])
    return ",".join(f"P{a:03d}" + (f"-P{b:03d}" if b > a else "") for a, b in spans)


def _var_summary(body: bytes) -> str:
    text = body.decode("latin-1")
    if "\n" not in text and "\r" not in text:
        return "unparsed: not a text VAR.DAT export"
    try:
        pulses = var_dat.parse_position_pulses(text)
    except ValueError as exc:
        return f"unparsed: {exc}"
    parts = [f"{len(pulses)} PULSE vars {_ranges(pulses) or '-'}"]
    try:
        flags = var_dat._byte_values(text)[var_dat.FLAG_BASE:var_dat.FLAG_BASE + var_dat.MAX_POINTS]
        last = var_dat.FLAG_BASE + var_dat.MAX_POINTS - 1
        parts.append(f"touch flags B{var_dat.FLAG_BASE:03d}-B{last:03d} set {sum(1 for v in flags if v == 1)}")
    except ValueError:
        pass
    return "; ".join(parts)


def clean_arc_csv(body: bytes) -> tuple[bytes, dict]:


    text = body.decode("utf-8-sig", "replace").replace("\x00", "").replace("\x1a", "")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = [line.rstrip("\r") for line in text.split("\n")]
    try:
        data_at = next(i for i, line in enumerate(lines) if line.strip() == "//DATA")
        columns = lines[data_at + 1].strip()
    except (StopIteration, IndexError):
        raise ValueError("no //DATA section") from None
    header = lines[:data_at + 2]
    known = {line.strip() for line in header}
    names = columns.split(",")
    measured = []
    for line in header:
        fields = [f.strip() for f in line.split(",")]
        if re.fullmatch(r"//CH[0-9]+", fields[0]) and len(fields) > 1 and re.fullmatch(r"AIN[0-9]+", fields[1]):
            if fields[0][2:] in names:
                measured.append(names.index(fields[0][2:]))
    if not measured:
        raise ValueError("no measured AIN channel in the header")

    def sample(line: str) -> list[float] | None:
        fields = [f.strip() for f in line.split(",")]
        if len(fields) != len(names) or (any(not f for f in fields) and any(fields)):
            return None
        try:
            return [float(f) if f else 0.0 for f in fields]
        except ValueError:
            return None

    rows: list[tuple[str, list[float]]] = []
    counts = {"repeated": 0, "junk": 0}
    rest = lines[data_at + 2:]
    for at, line in enumerate(rest):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped == _ARC_END:
            tail = [x.strip() for x in rest[at + 1:] if x.strip()]
            recording = [x.strip() for x in lines[:data_at + 3 + at] if x.strip()]
            if _ARC_MAGIC.decode() not in tail:
                counts["junk"] += len(tail)
            elif tail == recording:
                counts["repeated"] += len(tail)
            else:
                raise ValueError("a second, different recording follows //ARC_MONDATAEND")
            break
        if stripped in known:
            counts["repeated"] += 1
        elif stripped.startswith("//DATE") or stripped == _ARC_MAGIC.decode():
            raise ValueError("a second, different header block inside the data")
        elif (values := sample(stripped)) is None:
            counts["junk"] += 1
        else:
            rows.append((stripped, values))
    busy = [i for i, (_, v) in enumerate(rows) if any(v[k] != 0.0 for k in measured)]
    first, last = (busy[0], busy[-1] + 1) if busy else (0, 0)

    kept = [line for line, _ in rows[first:last] if line.replace(",", "").strip()]
    counts["junk"] += last - first - len(kept)
    tag = (f"//WAAM_CLEANED,lead={first},tail={len(rows) - last},"
           f"repeated={counts['repeated']},junk={counts['junk']}")
    out = header[:data_at] + [tag] + header[data_at:] + kept + [_ARC_END]
    cleaned = (newline.join(out) + newline).encode("utf-8")
    arcmon.read_realtime(cleaned)
    return cleaned, {"rows_before": len(rows), "rows_after": len(kept), "lead": first,
                     "tail": len(rows) - last, **counts}


def _arc_header_tags(body: bytes) -> dict:

    tags = {}
    for line in body[:2048].decode("utf-8-sig", "replace").splitlines()[:8]:
        m = re.fullmatch(r"//(WELD|INDEX)(\d+)", line.strip())
        if m:
            tags[m[1].lower()] = m[2]
    return tags


def _head(path: Path) -> bytes:
    try:
        with path.open("rb") as fh:
            return fh.read(32).removeprefix(b"\xef\xbb\xbf")
    except OSError as exc:
        raise _Unreadable(exc.strerror or str(exc)) from None


def _read(path: Path) -> bytes:
    try:
        if path.stat().st_size > MAX_BYTES:
            raise _Unreadable(f"larger than {MAX_BYTES // (1024 * 1024)} MB")
        return path.read_bytes()
    except OSError as exc:
        raise _Unreadable(exc.strerror or str(exc)) from None


def _walk(root: Path, skip: Path | None, problems: list):
    def onerror(exc):
        problems.append((exc.filename or str(root), f"cannot list: {exc.strerror or exc}"))

    for folder, dirs, files in os.walk(root, onerror=onerror):
        here = Path(folder)
        dirs[:] = sorted(d for d in dirs if d.lower() not in _SKIP_DIRS
                         and (skip is None or (here / d).resolve() != skip))
        for name in sorted(files):
            yield here / name


def classify(path: Path, hint: str) -> dict | None:


    upper = path.name.upper()
    head = _head(path)
    if upper == "VAR.DAT" or (upper.endswith(".DAT") and head.split(b"\r\n")[0].split(b"\n")[0] == b"//VAR"):
        body = _read(path)
        sha = _sha(body)
        return {"kind": "var-dat", "sha256": sha, "data": body, "summary": _var_summary(body),
                "stem": f"var-dat/{_stamp(path.stat().st_mtime)}_{hint}_{sha[:8]}", "ext": ".VAR.DAT"}
    if upper == "ARCMON.DAT":
        body = _read(path)
        try:
            blocks = arcmon.parse("ARCMON.DAT", body)["blocks"]
        except ValueError as exc:
            raise _Unreadable(f"ARCMON.DAT but {exc}") from None
        if not blocks:
            return None
        sha = _sha(body)
        return {"kind": "arcmon-dat", "sha256": sha, "data": body,
                "summary": f"{len(blocks)} nonzero monitor file(s): {','.join(str(b['file']) for b in blocks[:20])}",
                "stem": f"arcmon-dat/{_stamp(path.stat().st_mtime)}_{hint}_{sha[:8]}", "ext": ".ARCMON.DAT"}
    if not head.startswith(_ARC_MAGIC):
        return None
    body = _read(path)
    note = ""
    try:
        data, counts = clean_arc_csv(body)
    except ValueError as exc:
        data, counts, note = body, {}, f"; not cleaned: {exc}"
    try:
        summary, meta, rows = arcmon.read_realtime(data)
    except ValueError as exc:
        raise _Unreadable(f"arc-monitor header but {exc}") from None
    when = dt.datetime.strptime(meta["date"], "%Y/%m/%d %H:%M:%S").strftime("%Y-%m-%d_%H%M%S")
    tags = _arc_header_tags(body)
    label = _slug(meta.get("job") or "") or f"weld{tags.get('weld', 'x')}-idx{tags.get('index', 'x')}"
    sha = _sha(body)
    amps = summary["current"]["mean"]
    text = (f"{summary['samples']} rows @ {summary['sampling_s']:g}s, arc-on {summary['arc_on_s']:.1f}s"
            + (f", mean {amps:.0f} A" if amps is not None else "") + note)
    if counts and (counts["repeated"] or counts["junk"]):
        text += f"; dropped {counts['repeated']} repeated header line(s), {counts['junk']} junk line(s)"
    return {"kind": "arc-monitor", "sha256": sha, "data": data, "raw": body, "summary": text,
            "rows_before": counts.get("rows_before", len(rows)), "rows_after": len(rows),
            "stem": f"arc-monitor/{when}_{label}_{sha[:8]}", "ext": ".csv"}


def _load_state(dest: Path) -> dict:
    try:
        state = json.loads((dest / STATE_NAME).read_text(encoding="utf-8"))
        if not isinstance(state.get("seen"), dict):
            state["seen"] = {}
    except FileNotFoundError:
        state = {"seen": {}}
    except (OSError, ValueError, AttributeError) as exc:
        raise SystemExit(f"usb_intake: state file {dest / STATE_NAME} is unreadable ({exc}); "
                         "fix or move it -- refusing to re-import everything") from None
    if not isinstance(state.get("sticks"), dict):
        state["sticks"] = {}
    return state


def _save_state(dest: Path, state: dict) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    tmp = dest / (STATE_NAME + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, dest / STATE_NAME)


def _stick_identity(top: Path, state: dict, *, mark: bool, dry_run: bool, notes: list) -> tuple[str, bool]:

    marker = top / MARKER_NAME
    try:
        found = json.loads(marker.read_text(encoding="utf-8")).get("id")
        if isinstance(found, str) and _STICK_ID.fullmatch(found):
            return found, False
        notes.append(f"{marker}: no usable id; left as is")
        return "", False
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as exc:
        notes.append(f"{marker}: unreadable ({exc}); left as is")
        return "", False
    if not mark:
        return "", False
    n = len(state["sticks"]) + 1
    while f"WAAM-{n:02d}" in state["sticks"]:
        n += 1
    stick = f"WAAM-{n:02d}"
    if dry_run:
        notes.append(f"would mark {top} as {stick}")
        return stick, False
    record = {"id": stick, "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
              "pc": socket.gethostname()}
    try:
        with marker.open("x", encoding="utf-8") as fh:
            json.dump(record, fh, indent=1)
    except OSError as exc:
        notes.append(f"could not write {marker} ({exc.strerror or exc}); named from label/folder instead")
        return "", False
    state["sticks"][stick] = {**record, "root": str(top)}
    notes.append(f"marked {top} as {stick}")
    if _is_drive_root(top) and not volume_label(top):
        if _set_volume_label(top, stick):
            notes.append(f"volume label set to {stick}")
        else:
            notes.append("volume label not set (needs rights?); the marker file is the identity")
    return stick, True


def _target(dest: Path, rec: dict) -> Path | None:

    target, n = dest / (rec["stem"] + rec["ext"]), 2
    want = _sha(rec["data"])
    while target.exists():
        try:
            if _sha(target.read_bytes()) == want:
                return None
        except OSError:
            pass
        target, n = dest / f"{rec['stem']}-{n}{rec['ext']}", n + 1
    return target


def _write(target: Path, data: bytes, mtime: float) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    try:
        partial.write_bytes(data)
        if _sha(partial.read_bytes()) != _sha(data):
            raise _Unreadable("copy did not verify")
        os.utime(partial, (mtime, mtime))
        os.rename(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def scan(root, dest, *, move: bool = False, dry_run: bool = False, label: str | None = None,
         mark: bool | None = None) -> dict:


    root, dest = Path(root), Path(dest)
    result = {"imported": [], "skipped": [], "problems": [], "notes": [], "ignored": 0, "stick": ""}
    if not root.is_dir():
        result["problems"].append((str(root), "scan path is missing or not a folder (stick removed?)"))
        return result
    state = _load_state(dest) if dest.is_dir() else {"seen": {}, "sticks": {}}
    seen = state["seen"]
    top = root.resolve()
    if mark is None:
        mark = _is_drive_root(top)
    stick, minted = _stick_identity(top, state, mark=mark, dry_run=dry_run, notes=result["notes"])
    if minted:
        _save_state(dest, state)
    result["stick"] = stick
    if label is None:
        label = volume_label(top) if _is_drive_root(top) else ""
    fallback = _slug(label) or _slug(top.name) or "usb"
    skip = dest.resolve() if dest.exists() else None
    for path in _walk(root, skip, result["problems"]):
        if path.parent.resolve() == top and path.name == MARKER_NAME:
            continue
        if stick:
            hint = _slug(stick)
        else:
            hint = fallback if path.parent.resolve() == top else (_slug(path.parent.name) or fallback)
        try:
            rec = classify(path, hint)
        except _Unreadable as exc:
            result["problems"].append((str(path), str(exc)))
            continue
        if rec is None:
            result["ignored"] += 1
            continue
        if rec["sha256"] in seen:
            result["skipped"].append((str(path), seen[rec["sha256"]]))
            continue
        target = _target(dest, rec)
        if target is None:
            result["skipped"].append((str(path), "an identical file already in " + rec["stem"].split("/")[0]))
            continue
        raw = target.parent / "raw" / target.name if "raw" in rec else None
        if not dry_run:
            try:
                mtime = path.stat().st_mtime
                if raw is not None:
                    if raw.exists():
                        raise _Unreadable(f"{raw.name} already in raw/")
                    _write(raw, rec["raw"], mtime)
                _write(target, rec["data"], mtime)
            except (OSError, _Unreadable) as exc:
                result["problems"].append((str(path), f"copy failed: {getattr(exc, 'strerror', None) or exc}"))
                continue
            if move:
                try:
                    path.unlink()
                except OSError as exc:
                    result["problems"].append((str(path), f"copied, original kept: {exc.strerror or exc}"))
        new_name = target.relative_to(dest).as_posix()
        seen[rec["sha256"]] = new_name
        row = {"when": dt.datetime.now().isoformat(timespec="seconds"), "kind": rec["kind"], "stick": stick,
               "original": str(path), "new_name": new_name,
               "raw_name": raw.relative_to(dest).as_posix() if raw is not None else "",
               "sha256": rec["sha256"], "rows_before": rec.get("rows_before", ""),
               "rows_after": rec.get("rows_after", ""), "summary": rec["summary"]}
        result["imported"].append(row)
        if not dry_run:
            _append_index(dest, row)
            _save_state(dest, state)
    return result


def _append_index(dest: Path, row: dict) -> None:
    index = dest / INDEX_NAME
    new = not index.exists()
    with index.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=INDEX_FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(row)


def run_log_report(saves) -> list[dict]:


    saves = Path(saves)
    out = []
    for workspace in sorted(saves.iterdir()) if saves.is_dir() else []:
        base = workspace / "_runs"
        if not runs.WORKSPACE_RE.fullmatch(workspace.name) or not base.is_dir():
            continue
        try:
            active = json.loads((base / "active.json").read_text(encoding="utf-8")).get("run")
        except (OSError, ValueError, AttributeError):
            active = None
        for folder in sorted(base.iterdir()):
            if not folder.is_dir() or not runs.RUN_RE.fullmatch(folder.name):
                continue
            row = {"workspace": workspace.name, "run": folder.name, "folder": str(folder),
                   "status": "", "layers": 0, "arc_files": 0, "packets": 0, "files": 0,
                   "sealed": (folder / f"{folder.name}_SEALED.json").exists(), "missing": "", "candidate": False}
            try:
                record = json.loads((folder / f"{folder.name}_run.json").read_bytes())
                if not isinstance(record, dict):
                    raise ValueError("not an object")
            except (OSError, ValueError) as exc:
                row.update(status="unreadable", missing=f"run.json: {exc}")
                out.append(row)
                continue
            arc = record.get("arc_monitor") or {}
            row.update(status=f"{record.get('status')}/{record.get('outcome') or '-'}",
                       layers=len(record.get("layer_log") or []), arc_files=len(arc.get("files") or []),
                       packets=len(record.get("packets") or []), files=len(record.get("files") or []))
            missing = [label for label, count in (("layers", row["layers"]), ("arc data", row["arc_files"]),
                                                  ("packet", row["packets"])) if not count]
            if not row["arc_files"] and arc.get("waiver"):
                missing[missing.index("arc data")] += " (waived)"
            row["missing"] = ", ".join(missing)
            other = any(record.get(key) for key in ("temperatures", "notes", "measurements", "cycles"))
            row["candidate"] = (len(missing) == 3 and not other and not row["files"] and not row["sealed"]
                                and folder.name != active)
            if missing:
                out.append(row)
    return out


def _print_report(rows: list[dict], purge: bool) -> None:
    head = ("workspace", "run", "status", "layers", "arc_files", "packets", "files", "sealed", "missing")
    table = [head] + [tuple(str(r[k]) for k in head) for r in rows]
    widths = [max(len(line[i]) for line in table) for i in range(len(head))]
    for line in table:
        print("  ".join(cell.ljust(w) for cell, w in zip(line, widths)).rstrip())
    candidates = [r for r in rows if r["candidate"]]
    print(f"{len(rows)} run(s) missing layers, arc data or a packet; {len(candidates)} hold no data at all.")
    if purge:
        for r in candidates:
            print(f"WOULD DELETE {r['folder']}")
        print("--purge only prints: nothing was deleted.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m waam_pipeline.usb_intake", description='Copy pendant files off a USB stick under meaningful names, and report empty run logs.')
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("--scan", help="drive root (E:\\) or folder to search, any depth")
    what.add_argument("--report-run-logs", metavar="SAVES", help="list run archives with no layers, arc data or packet")
    ap.add_argument("--dest", help="intake folder; gets var-dat/, arc-monitor/, intake-index.csv")
    ap.add_argument("--move", action="store_true", help="delete each original after its copy verifies")
    ap.add_argument("--dry-run", action="store_true", help="report what would be copied; write nothing")
    ap.add_argument("--label", help="name hint for an unmarked stick (default: the volume label)")
    ap.add_argument("--mark", choices=("auto", "yes", "no"), default="auto",
                    help="write WAAM-STICK.json on an unmarked stick (auto: only when --scan is a drive root)")
    ap.add_argument("--purge", action="store_true", help="with --report-run-logs: print what WOULD be deleted")
    args = ap.parse_args(argv)
    if args.report_run_logs:
        _print_report(run_log_report(args.report_run_logs), args.purge)
        return 0
    if not args.dest:
        ap.error("--scan needs --dest")
    result = scan(args.scan, args.dest, move=args.move, dry_run=args.dry_run, label=args.label,
                  mark={"auto": None, "yes": True, "no": False}[args.mark])
    verb = "would copy" if args.dry_run else ("moved" if args.move else "copied")
    for note in result["notes"]:
        print(note)
    for row in result["imported"]:
        print(f"{verb} {row['original']} -> {row['new_name']}  ({row['summary']})")
    for original, name in result["skipped"]:
        print(f"already have {original} as {name}")
    for original, why in result["problems"]:
        print(f"PROBLEM {original}: {why}", file=sys.stderr)
    print(f"usb_intake: {len(result['imported'])} {verb}, {len(result['skipped'])} already seen, "
          f"{len(result['problems'])} problem(s), {result['ignored']} other file(s) ignored"
          + (f", stick {result['stick']}" if result["stick"] else ""))
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
