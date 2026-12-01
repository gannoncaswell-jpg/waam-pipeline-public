from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
from decimal import Decimal
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import run_log_store, run_ocr_worker, run_packet_layout as spec, run_packets, runs
from .accounts import exclusive_file_lock
from .job_archive import safe_read

REGISTRY = "_run-ocr"
LOCK_FILE = ".lock"
READERS = "readers.json"
SCHEMA = "waam-run-ocr-draft/1"
DRAFT_RE = re.compile(r"[0-9a-f]{32}")
CROP_RE = re.compile(r"p([0-9]{1,2})-(?:r([0-9]{2})-([a-z0-9_]{1,20})|notes|page)\.png")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_PAGES = 20
MAX_PIXELS = 60_000_000
MAX_OPEN_DRAFTS = 10
MAX_UPLOADS_PER_HOUR = 30
MAX_CPU_SECONDS_PER_HOUR = 300
MAX_REGISTRY_BYTES = 2 * 1024 ** 3
MAX_ACCOUNT_BYTES = MAX_REGISTRY_BYTES // 5
MAX_DRAFT_BYTES = 8 * 1024 * 1024
MAX_RESULT_BYTES = 8 * 1024 * 1024
MAX_CROP_BYTES = 2 * 1024 * 1024
KEEP = dt.timedelta(days=14)
LOCK_TIMEOUT_S = 15.0

WALL_SECONDS = 300.0
CPU_SECONDS = 240
OCR_SECONDS = 60.0
PAGE_SECONDS = 10


MEMORY_BYTES = 1024 ** 3
TESSERACT_MEMORY_BYTES = 256 * 1024 ** 2
FILE_BYTES = 64 * 1024 * 1024


MAX_WORK_BYTES = 256 * 1024 ** 2
MAX_WORK_ENTRIES = 10_000
WORK_CHECK_SECONDS = 0.25
CONCURRENT_READS = 1
MAX_QUEUED = 6
PER_ACCOUNT_JOBS = 2
CONFIDENT = 95.0
MISSING = ("Reading scanned packets is not installed on this server: it needs the 'ocr' extra "
           "(pip install 'opencv-python-headless>=4.8.1.78' 'pypdfium2>=5.14' 'Pillow>=12.3') and Tesseract "
           "(apt install tesseract-ocr). Nothing was uploaded.")
SANDBOX = ("Reading scanned packets is off on this server: the scan reader cannot be confined ({}). "
           "Nothing was uploaded; ask an administrator.")
INTERRUPTED = {"code": "interrupted", "message": "Reading was interrupted (the server restarted). Upload again."}
HEIC = ("This photo is HEIC/HEIF, which the server does not read. Convert it to JPEG (on an iPhone: Settings > "
        "Camera > Formats > Most Compatible, or share the photo as JPEG) and upload again.")
_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1", b"avif", b"avis"}
_SRC = Path(__file__).resolve().parents[1]
_BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); from waam_pipeline.run_ocr_worker import main; "
         "raise SystemExit(main(sys.argv[2:]))")
_TEMPERATURE = {"°C": (0.0, 1100.0), "°F": (32.0, 2000.0)}

PLAUSIBLE = {"pre_weld": _TEMPERATURE, "t_end": _TEMPERATURE, "t10": _TEMPERATURE, "t20": _TEMPERATURE,
             "t30": _TEMPERATURE, "t40": _TEMPERATURE, "t60": _TEMPERATURE,
             "height": {"mm": (0.1, 1000.0), "in": (0.004, 39.37)},
             "width": {"mm": (0.5, 250.0), "in": (0.02, 9.999)},
             "current": {"A": (20.0, 500.0)}, "voltage": {"V": (5.0, 50.0)},
             "arc_time": {"s": (1.0, 3600.0)}}

_STORE_LIMITS = {"pre_weld": (-50, 2000), "readings": (-50, 2000), "height_mm": (0, runs.MAX_PART_MM),
                 "width_mm": (0, runs.MAX_PART_MM), "current_a": (0, 2000), "voltage_v": (0, 200),
                 "arc_time_s": (0, 3600)}
FLAGS = ("unread", "several", "low-confidence", "faint", "alignment", "implausible", "out-of-range", "cooling",
         "marked")
_LOCK = threading.RLock()
_HELD = [0]


_JOBS: dict[str, str] = {}
_RUNNING: set[str] = set()
_WAITING: list[tuple[str, tuple]] = []
_JOBS_LOCK = threading.Lock()
_RECENT: dict[str, list[float]] = {}
_CPU: dict[str, list[tuple[float, float]]] = {}
_SEEN: dict[tuple[str, str, bool], float] = {}


class OcrError(ValueError):
    pass


class OcrBusy(OcrError):
    pass


class OcrUnavailable(RuntimeError):
    pass


class ReadFailed(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class WorkTooLarge(Exception):

    cpu: float | None = None


def tesseract_binary() -> str | None:
    configured = os.environ.get("WAAM_TESSERACT")
    if configured:
        return configured if os.path.isabs(configured) and os.path.isfile(configured) else None
    return shutil.which("tesseract")


def unavailable(tesseract: str | None = None) -> str | None:

    missing = [name for name in ("cv2", "PIL", "pypdfium2") if importlib.util.find_spec(name) is None]
    if missing or not (tesseract or tesseract_binary()):
        return MISSING
    reason = run_ocr_worker.unconfined_reason()
    return SANDBOX.format(reason) if reason else None


def _require(tesseract: str | None) -> str:
    binary = tesseract or tesseract_binary()
    if unavailable(binary) is not None:
        raise OcrUnavailable(MISSING)
    return binary


def sniff(body, name) -> tuple[str, str]:

    if not isinstance(body, bytes) or not body:
        raise OcrError("Choose a scan or photo to upload.")
    if len(body) > MAX_UPLOAD_BYTES:
        raise OcrError(f"Upload limit: {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    if body.startswith(b"%PDF-"):
        return "pdf", ".pdf"
    if body.startswith(b"\xff\xd8\xff"):
        return "jpeg", ".jpg"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", ".png"
    lowered = str(name or "").lower()
    if body[4:8] == b"ftyp" and body[8:12] in _HEIF_BRANDS or lowered.endswith((".heic", ".heif", ".avif")):
        raise OcrError(HEIC)
    raise OcrError("Upload a PDF, JPEG or PNG scan or photo of an issued packet page.")


def _display_name(name) -> str:
    text = Path(str(name or "upload")).name
    text = "".join(ch for ch in text if ch.isprintable())[:120].strip()
    return text or "upload"


def _environment(work: Path) -> dict:

    environment = {"HOME": str(work), "TMPDIR": str(work), "TEMP": str(work), "TMP": str(work),
                   "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "OMP_THREAD_LIMIT": "1", "OMP_NUM_THREADS": "1",
                   "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
    environment["PATH"] = "/usr/bin:/bin" if os.name == "posix" else os.environ.get("PATH", "")
    names = ("TESSDATA_PREFIX",) if os.name == "posix" else ("TESSDATA_PREFIX", "SYSTEMROOT", "WINDIR")
    for name in names:
        if os.environ.get(name):
            environment[name] = os.environ[name]
    return environment


def _command(work: Path, options: dict) -> list[str]:
    return [sys.executable, "-I", "-c", _BOOT, str(_SRC), str(work), json.dumps(options)]


def _kill(process: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError):
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _work_usage(folder: Path) -> tuple[int, int]:

    total, entries, stack = 0, 0, [str(folder)]
    while stack and total <= MAX_WORK_BYTES and entries <= MAX_WORK_ENTRIES:
        try:
            with os.scandir(stack.pop()) as listing:
                for entry in listing:
                    entries += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue

                    total += info.st_blocks * 512 if hasattr(info, "st_blocks") else info.st_size
                    if stat.S_ISDIR(info.st_mode):
                        stack.append(entry.path)
                    if total > MAX_WORK_BYTES or entries > MAX_WORK_ENTRIES:
                        break
        except OSError:
            continue
    return total, entries


def _wait(process: subprocess.Popen, seconds: float, work: Path | None = None) -> float | None:


    posix = os.name == "posix"
    deadline, check, outcome = time.monotonic() + seconds, 0.0, None

    while (os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None if posix
           else process.poll() is None):
        now = time.monotonic()
        if now >= deadline:
            outcome = TimeoutError()
            break
        if work is not None and now >= check:
            total, entries = _work_usage(work)
            if total > MAX_WORK_BYTES or entries > MAX_WORK_ENTRIES:
                outcome = WorkTooLarge(f"{total} bytes, {entries} entries")
                break
            check = now + WORK_CHECK_SECONDS
        time.sleep(0.05)
    if not posix:
        if outcome is not None:
            _kill(process)
            raise outcome
        return None
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
    cpu = usage.ru_utime + usage.ru_stime
    if outcome is not None:
        outcome.cpu = cpu
        raise outcome
    return cpu


def _excerpt(errors) -> str:

    try:
        size = os.fstat(errors.fileno()).st_size
        errors.seek(max(0, size - 4000))
        text = errors.read(4000).decode("utf-8", "replace")
    except (OSError, ValueError):
        return ""
    text = re.sub(r"\s+", " ", "".join(ch if ch.isprintable() else " " for ch in text)).strip()
    return text[-600:]


def _note(track, work: Path, pid: int | None) -> None:

    if track is None:
        return
    try:
        track(work, pid)
    except Exception as exc:
        _log(f"reader not recorded for recovery: {type(exc).__name__}: {exc}")


def _discard_failed_work(work: Path) -> None:


    for attempt in range(20):
        try:
            shutil.rmtree(work)
            return
        except OSError as exc:
            if os.name != "nt" or getattr(exc, "winerror", None) != 32 or attempt == 19:
                return
            time.sleep(.05)


def _sandbox(source: Path, kind: str, tesseract: str, usage: dict | None = None,
             track=None) -> tuple[dict, Path]:


    work = Path(tempfile.mkdtemp(prefix="waam-ocr-"))
    try:
        upload = work / f"upload{source.suffix}"
        shutil.copyfile(source, upload)
        os.chmod(upload, 0o600)
        options = {"file": upload.name, "kind": kind, "max_pages": MAX_PAGES, "max_pixels": MAX_PIXELS,
                   "tesseract": tesseract, "ocr_seconds": OCR_SECONDS, "memory_bytes": MEMORY_BYTES,
                   "tesseract_memory_bytes": TESSERACT_MEMORY_BYTES, "cpu_seconds": CPU_SECONDS,
                   "file_bytes": FILE_BYTES, "page_seconds": PAGE_SECONDS,
                   "unconfined_ok": os.environ.get(run_ocr_worker.UNCONFINED_ENV) == "1"}
        started, cpu = time.monotonic(), None
        _note(track, work, None)

        with open(work / "stderr.txt", "w+b") as errors:
            process = subprocess.Popen(
                _command(work, options), cwd=work, env=_environment(work), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=errors, start_new_session=os.name == "posix")
            _note(track, work, process.pid)
            try:
                cpu = _wait(process, WALL_SECONDS, work)
            except TimeoutError:
                cpu = WALL_SECONDS
                raise ReadFailed("timeout", f"Reading this file took longer than the server allows "
                                            f"({WALL_SECONDS:.0f} s). Upload fewer pages at a time.") from None
            except WorkTooLarge as exc:
                cpu = exc.cpu
                _log(f"reader killed: its work dir outgrew the server's limit ({exc})")
                raise ReadFailed("space", "Reading this file needed more working space than the server allows. "
                                          "Upload fewer pages at a time.") from None
            finally:
                if usage is not None:
                    usage["cpu_seconds"] = cpu if cpu is not None else time.monotonic() - started
            try:
                result = json.loads(safe_read(work / "result.json", MAX_RESULT_BYTES))
            except (OSError, ValueError):
                result = None
            failed = process.returncode != 0 or not isinstance(result, dict)
            if failed or result.get("error") in ("failed", "sandbox", "unavailable"):
                _log(f"reader exited {process.returncode}"
                     f"{'' if failed else ' with ' + str(result.get('error'))}: {_excerpt(errors) or 'no output'}")
        if failed:
            raise ReadFailed("limits", "The file could not be read within the server's limits (memory, time or "
                                       "size). Upload a smaller scan or photo.")
        return result, work
    except BaseException:
        _discard_failed_work(work)
        raise


def _canonical(comb: spec.Comb, text: str) -> str:

    whole, _, fraction = text.partition(".")
    whole = whole.lstrip("0") or "0"
    return whole + ("." + fraction if fraction and comb.decimals else "")


def _same(one: str, other: str) -> bool:
    if not one or not other:
        return one == other
    return Decimal(one) == Decimal(other)


def entered(comb: spec.Comb, value) -> str:

    if not isinstance(value, str) or len(value) > 12:
        raise OcrError(f"{comb.label}: enter digits only.")
    text = value.strip()
    if not text:
        return ""
    if comb.decimals:
        pattern = rf"[0-9]{{0,{comb.decimal_after}}}(?:\.[0-9]{{0,{comb.decimals}}})?"
        shape = f"up to {comb.decimal_after} digits, then up to {comb.decimals} after the point"
    else:
        pattern, shape = rf"[0-9]{{1,{len(comb.boxes)}}}", f"a whole number of up to {len(comb.boxes)} digits"
    if not re.fullmatch(pattern, text) or not re.search(r"[0-9]", text):
        raise OcrError(f"{comb.label} ({comb.unit}): {shape}, as the printed boxes hold.")
    return _canonical(comb, text)


def _stored(comb: spec.Comb, text: str) -> float:
    value = float(text)
    return round(value * 25.4, 4) if comb.unit == "in" else value


def _limits_flags(comb: spec.Comb, text: str, flags: set) -> None:
    value = float(text)
    low, high = PLAUSIBLE[comb.field][comb.unit]
    if not low <= value <= high:
        flags.add("implausible")
    target = "readings" if comb.target.startswith("readings.") else comb.target
    low, high = _STORE_LIMITS[target]
    if not low <= _stored(comb, text) <= high:
        flags.add("out-of-range")


def assemble(comb: spec.Comb, boxes: list[dict]) -> tuple[str, list[str]]:


    flags = {"faint"} if any(box["state"] in ("faint", "light") for box in boxes) else set()
    inked = [index for index, box in enumerate(boxes) if box["state"] in ("ink", "light")]
    if not inked:
        return "", sorted(flags)
    digits = {}
    for index in inked:
        box = boxes[index]
        if not box["text"]:
            flags.add("unread")
        elif len(box["text"]) > 1:
            flags.add("several")
        else:
            digits[index] = box["text"]
            if box["how"] != "read" or box["conf"] is None or box["conf"] < CONFIDENT:
                flags.add("low-confidence")
    if flags & {"unread", "several"}:
        return "", sorted(flags)
    split = comb.decimal_after if comb.decimals else len(comb.boxes)
    whole = [index for index in inked if index < split]
    fraction = [index for index in inked if index >= split]
    if (whole and (whole != list(range(whole[0], split)))) or (fraction and fraction != list(
            range(split, split + len(fraction)))):
        flags.add("alignment")
    text = "".join(digits[index] for index in whole) or "0"
    if fraction:
        text += "." + "".join(digits[index] for index in fraction)
    text = _canonical(comb, text)
    _limits_flags(comb, text, flags)
    return text, sorted(flags)


def _cooling(fields: dict, row: spec.Row) -> None:

    previous = None
    combs = sorted((comb for comb in row.combs if comb.target.startswith("readings.")),
                   key=lambda comb: int(comb.target.split(".", 1)[1]))
    for comb in combs:
        value = fields[comb.field]["value"]
        if value:
            if previous is not None and float(value) > previous:
                fields[comb.field]["flags"] = sorted({*fields[comb.field]["flags"], "cooling"})
            previous = float(value)


def _registry(root: Path) -> Path:
    path = Path(root).absolute() / REGISTRY
    runs._no_links(path)
    return path


@contextmanager
def _lock(root: Path):
    with _LOCK:
        if _HELD[0]:
            _HELD[0] += 1
            try:
                yield
            finally:
                _HELD[0] -= 1
            return
        registry = _registry(root)
        registry.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive_file_lock(registry / LOCK_FILE, timeout=LOCK_TIMEOUT_S):
            _HELD[0] = 1
            try:
                yield
            finally:
                _HELD[0] = 0


def _folder(root: Path, draft_id) -> Path:
    if not isinstance(draft_id, str) or not DRAFT_RE.fullmatch(draft_id):
        raise FileNotFoundError("Draft not found.")
    path = _registry(root) / draft_id
    runs._no_links(path)
    return path


def _read(root: Path, draft_id: str, moment: dt.datetime | None = None) -> dict:

    try:
        draft = json.loads(safe_read(_folder(root, draft_id) / "draft.json", MAX_DRAFT_BYTES))
    except FileNotFoundError:
        raise FileNotFoundError("Draft not found.") from None
    if not isinstance(draft, dict) or draft.get("schema") != SCHEMA or draft.get("id") != draft_id:
        raise ValueError("invalid scanned-packet draft")
    if moment is not None:
        try:
            expired = moment >= dt.datetime.fromisoformat(draft["expires_at"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("invalid scanned-packet draft") from None
        if expired:
            raise FileNotFoundError("Draft not found.")
    return draft


def _write(root: Path, draft: dict) -> None:
    runs._atomic(_folder(root, draft["id"]) / "draft.json", runs._json(draft))


def _size(folder: Path) -> int:
    total = 0
    for parent, _, files in os.walk(folder, followlinks=False):
        for name in files:
            info = os.lstat(Path(parent) / name)
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _remove(root: Path, draft_id: str) -> None:
    folder = _folder(root, draft_id)
    if folder.exists():
        shutil.rmtree(folder)


def _drafts(root: Path, moment: dt.datetime) -> list[tuple[dict, int]]:

    registry = _registry(root)
    found = []
    if not registry.exists():
        return found
    for folder in sorted(registry.iterdir()):
        if not DRAFT_RE.fullmatch(folder.name) or not folder.is_dir() or folder.is_symlink():
            continue
        try:
            draft = _read(root, folder.name)
            expired = moment >= dt.datetime.fromisoformat(draft["expires_at"])
        except (OSError, ValueError, KeyError, TypeError):

            age = time.time() - folder.stat().st_mtime
            if age > 86400:
                shutil.rmtree(folder, ignore_errors=True)
            continue
        if expired:
            shutil.rmtree(folder, ignore_errors=True)
            continue
        found.append((draft, _size(folder)))
    return found


def _belongs(root: Path, draft: dict) -> str | None:

    if not draft.get("packet"):
        return None
    try:
        record = run_packets._registered(root, draft["packet"])
    except run_packets.QrRefused:
        return None
    return run_packets._belongs(record)


def _access(root: Path, actor: str, draft: dict, admin: bool, cache: dict | None = None) -> bool:

    if admin or draft["uploaded_by"] == actor:
        return True
    run = _belongs(root, draft)
    if run is None:
        return False
    cache = {} if cache is None else cache
    if run not in cache:
        cache[run] = run_packets._run_manager(root, actor, run, admin)[1]
    return cache[run]


def _visible(root: Path, actor: str, draft_id, admin: bool, moment: dt.datetime) -> dict:
    with _lock(root):
        draft = _read(root, draft_id, moment)
    if not _access(root, actor, draft, admin):
        raise PermissionError("This draft is not visible to your account.")
    return draft


def _valid_box(box) -> bool:
    return (isinstance(box, dict) and box.get("state") in ("blank", "faint", "light", "ink")
            and isinstance(box.get("text"), str) and re.fullmatch(r"[0-9]{0,6}", box["text"]) is not None
            and (box.get("conf") is None or (isinstance(box["conf"], (int, float)) and -1 <= box["conf"] <= 100))
            and box.get("how") in (None, "read", "retry", "shape"))


def _png(path: Path) -> bytes | None:

    try:
        body = safe_read(path, MAX_CROP_BYTES)
    except (OSError, ValueError):
        return None
    if not body.startswith(b"\x89PNG\r\n\x1a\n") or body[12:16] != b"IHDR":
        return None
    width, height = int.from_bytes(body[16:20], "big"), int.from_bytes(body[20:24], "big")
    return body if 0 < width <= 4000 and 0 < height <= 4000 else None


def _refused(index: int, code: str, message: str) -> dict:
    return {"index": index, "status": "refused", "error": {"code": code, "message": message}}


def _page_entry(root: Path, result: dict, keyring, seen: dict) -> dict:

    index = result.get("index")
    if type(index) is not int or not 0 <= index < MAX_PAGES:
        raise ReadFailed("result", "The reader returned a damaged result.")
    if "error" in result:
        return _refused(index, str(result.get("error"))[:40], str(result.get("message") or "")[:300])
    try:
        page, record = run_packets.verify_page(root, result.get("qr"), keyring)
    except run_packets.QrRefused as exc:
        return _refused(index, f"qr-{exc.code}", str(exc))
    layout = spec.layout(page.units, page.layout)
    if seen.setdefault("packet", page.serial) != page.serial:
        return _refused(index, "one-packet", f"This page belongs to packet {page.serial}; upload each packet's "
                                             f"pages separately (this upload holds {seen['packet']}).")
    if page.page in seen.setdefault("pages", set()):
        return _refused(index, "duplicate", f"Page {page.page} of {page.serial} appears twice in this upload.")
    seen["pages"].add(page.page)
    slots = result.get("slots")
    if not isinstance(slots, list) or len(slots) != len(layout.rows):
        raise ReadFailed("result", "The reader returned a damaged result.")
    rows = []
    first = (page.page - 1) * layout.rows_per_page
    for row, slot in zip(layout.rows, slots):
        if first + row.slot >= len(record["rows"]):
            break
        if not isinstance(slot, dict) or slot.get("slot") != row.slot or not isinstance(slot.get("fields"), dict):
            raise ReadFailed("result", "The reader returned a damaged result.")
        layer, pass_number = record["rows"][first + row.slot]
        fields = {}
        for comb in row.combs:
            boxes = slot["fields"].get(comb.field)
            if not isinstance(boxes, list) or len(boxes) != len(comb.boxes) or not all(map(_valid_box, boxes)):
                raise ReadFailed("result", "The reader returned a damaged result.")
            value, flags = assemble(comb, boxes)
            fields[comb.field] = {"value": value, "flags": flags,
                                  "boxes": [{"state": box["state"], "digit": box["text"], "conf": box["conf"]}
                                            for box in boxes],
                                  "crop": f"p{index}-r{row.slot:02d}-{comb.field}.png"}
        marks = slot.get("marks")
        for mark in row.marks:
            state = marks.get(mark.field) if isinstance(marks, dict) else None
            if state not in ("blank", "faint", "light", "ink"):
                raise ReadFailed("result", "The reader returned a damaged result.")
            value = "" if state == "blank" else "1"
            flags = [] if state == "blank" else (["marked"] if state == "ink" else ["faint", "marked"])
            fields[mark.field] = {"value": value, "flags": flags,
                                  "boxes": [{"state": state, "digit": "", "conf": None}],
                                  "crop": f"p{index}-r{row.slot:02d}-{mark.field}.png", "kind": "mark"}
        _cooling(fields, row)
        if row.initials is None:
            initials, initials_crop = None, None
        else:
            initials = slot.get("initials") if slot.get("initials") in ("blank", "faint", "ink") else "blank"
            initials_crop = f"p{index}-r{row.slot:02d}-initials.png"
        rows.append({"slot": row.slot, "layer": layer, "pass": pass_number, "fields": fields,
                     "initials": initials, "initials_crop": initials_crop})
    return {"index": index, "status": "pending", "error": None, "qr": result["qr"].strip(), "serial": page.serial,
            "nonce": page.nonce, "page": page.page, "pages": page.pages, "units": page.units, "layout": page.layout,
            "rows": rows, "notes_crop": f"p{index}-notes.png", "preview": f"p{index}-page.png",
            "alignment": {"qr_error_mm": result.get("qr_error_mm"), "hollow": bool(result.get("hollow")),
                          "angle": result.get("angle")},
            "seconds": result.get("seconds") if isinstance(result.get("seconds"), dict) else {}, "confirmed": None}


def _crops(page: dict) -> list[str]:
    if page["status"] == "refused":
        return []
    names = [page["notes_crop"], page["preview"]]
    for row in page["rows"]:
        names += [field["crop"] for field in row["fields"].values()]
        if row["initials_crop"] is not None:
            names.append(row["initials_crop"])
    return names


def _pages(root: Path, result: dict, work: Path, destination: Path | None, keyring) -> list[dict]:
    if not result.get("ok"):
        code = str(result.get("error") or "failed")[:40]
        if code == "unavailable":
            raise OcrUnavailable(MISSING)
        if code == "sandbox":
            raise OcrUnavailable(SANDBOX.format(str(result.get("message") or "")[:200]))
        raise ReadFailed(code, str(result.get("message") or "The file could not be read.")[:300])
    pages = result.get("pages")
    if not isinstance(pages, list) or not pages or len(pages) > MAX_PAGES:
        raise ReadFailed("result", "The reader returned a damaged result.")
    seen: dict = {}
    entries = [_page_entry(root, item if isinstance(item, dict) else {}, keyring, seen) for item in pages]
    for entry in entries:
        for name in _crops(entry):
            body = _png(work / "crops" / name) if CROP_RE.fullmatch(name) else None
            if body is None:
                raise ReadFailed("result", "The reader returned a damaged crop.")
            if destination is not None:
                (destination / name).write_bytes(body)
    return entries


def _summary(draft: dict) -> dict:
    pages = draft.get("pages") or []
    counts = {status: sum(1 for page in pages if page["status"] == status)
              for status in ("pending", "refused", "confirmed")}
    return {"id": draft["id"], "status": draft["status"], "uploaded_by": draft["uploaded_by"],
            "uploaded_at": draft["uploaded_at"], "expires_at": draft["expires_at"],
            "source": {key: draft["source"][key] for key in ("name", "kind", "bytes", "sha256")},
            "packet": draft.get("packet"), "error": draft.get("error"), "pages": len(pages), **counts}


def _status(draft: dict, moment: dt.datetime) -> dict:

    if draft["status"] == "reading":
        with _JOBS_LOCK:
            running = draft["id"] in _JOBS
        started = dt.datetime.fromisoformat(draft["uploaded_at"])
        if not running and moment - started > dt.timedelta(seconds=WALL_SECONDS + 120):
            return {**draft, "status": "failed", "error": dict(INTERRUPTED)}
    return draft


def _fields(units: str, version: int) -> list[dict]:
    row = spec.layout(units, version).rows[0]
    fields = [{"name": comb.field, "label": comb.label, "unit": comb.unit, "boxes": len(comb.boxes),
               "decimals": comb.decimals} for comb in row.combs]
    fields += [{"name": mark.field, "label": mark.label, "unit": "", "boxes": 1, "decimals": 0,
                "kind": "mark"} for mark in row.marks]
    return fields


def _page_view(root: Path, actor: str, page: dict, admin: bool, runs_seen: dict) -> dict:
    view = {key: page.get(key) for key in ("index", "status", "error")}
    if page["status"] == "refused":
        return view
    view.update({key: page[key] for key in ("serial", "page", "pages", "units", "layout", "rows", "notes_crop",
                                            "preview", "alignment", "seconds")})
    view["notes_label"] = ("Notes area of this page (not read automatically):" if page["layout"] == 1 else
                           "Name, date, weld #, general and weave data, and notes (not read automatically):")
    view["fields"] = _fields(page["units"], page["layout"])
    view["confirmed"] = None if page["confirmed"] is None else {
        key: page["confirmed"][key] for key in ("by", "at", "rows")}
    try:
        record = run_packets._registered(root, page["serial"])
    except run_packets.QrRefused:
        record = None
    belongs = None if record is None else run_packets._belongs(record)
    view.update(spare=bool(record and record["reserved"]), reserved=record and record["reserved"],
                void=bool(record and record["status"] == "void"), run=None, run_hidden=False, conflict=None)
    if belongs:
        if belongs not in runs_seen:
            try:
                from . import human_log_compat
                read = human_log_compat.get if human_log_compat.enabled() else run_log_store.get_run
                runs_seen[belongs] = read(root, actor, belongs, admin=admin)
            except FileNotFoundError:
                runs_seen[belongs] = None
        detail = runs_seen[belongs]
        if detail is None:
            view["run_hidden"] = True
        else:
            view["run"] = belongs
            earlier = [entry for entry in detail["record"].get("packet_pages") or []
                       if (entry.get("serial"), entry.get("page")) == (page["serial"], page["page"])]
            if earlier:
                view["conflict"] = {"confirmed_at": earlier[-1].get("confirmed_at"),
                                    "confirmed_by": earlier[-1].get("confirmed_by")}
    return view


def view(root: Path, actor: str, draft_id, *, admin=False, now=None) -> dict:

    actor = run_log_store._actor(actor)
    moment = runs._now(now)
    draft = _status(_visible(root, actor, draft_id, admin, moment), moment)
    result = _summary(draft)
    runs_seen: dict = {}
    result["pages_detail"] = [_page_view(root, actor, page, admin, runs_seen) for page in draft.get("pages") or []]
    result["can_discard"] = True
    return result


def list_drafts(root: Path, actor: str, *, admin=False, now=None) -> dict:
    actor = run_log_store._actor(actor)
    moment = runs._now(now)
    with _lock(root):
        drafts = _drafts(root, moment)
    cache: dict = {}
    shown = [_summary(_status(draft, moment)) for draft, _ in drafts if _access(root, actor, draft, admin, cache)]
    shown.sort(key=lambda item: item["uploaded_at"], reverse=True)
    return {"drafts": shown, "unavailable": unavailable(), "max_upload_bytes": MAX_UPLOAD_BYTES,
            "max_pages": MAX_PAGES, "keep_days": KEEP.days}


def crop(root: Path, actor: str, draft_id, name, *, admin=False, now=None) -> bytes:
    actor = run_log_store._actor(actor)
    today = runs._now(now)


    key, moment = (actor, str(draft_id), bool(admin)), time.monotonic()
    with _JOBS_LOCK:
        known = _SEEN.get(key, 0.0) > moment
    if known:
        with _lock(root):
            draft = _read(root, draft_id, today)
    else:
        draft = _visible(root, actor, draft_id, admin, today)
        with _JOBS_LOCK:
            if len(_SEEN) > 1000:
                _SEEN.clear()
            _SEEN[key] = moment + 60.0
    if not isinstance(name, str) or not CROP_RE.fullmatch(name) or not any(
            name in _crops(page) for page in draft.get("pages") or []):
        raise FileNotFoundError("Crop not found.")
    with _lock(root):
        return safe_read(_folder(root, draft_id) / "crops" / name, MAX_CROP_BYTES)


def discard(root: Path, actor: str, draft_id, *, admin=False, now=None) -> dict:
    actor = run_log_store._actor(actor)
    _visible(root, actor, draft_id, admin, runs._now(now))
    with _lock(root):
        _remove(root, draft_id)
    return {"discarded": draft_id}


def _reserve(draft_id: str, actor: str) -> None:
    with _JOBS_LOCK:
        _admit_job(actor)
        _JOBS[draft_id] = actor


def _admit_job(actor: str) -> None:

    if len(_JOBS) >= MAX_QUEUED:
        raise OcrBusy("The server is reading other scans. Try again in a minute.")
    if sum(1 for owner in _JOBS.values() if owner == actor) >= PER_ACCOUNT_JOBS:
        raise OcrBusy("One of your scans is being read and another is waiting. Upload this one when they are done.")


def _release(draft_id: str) -> None:
    with _JOBS_LOCK:
        _JOBS.pop(draft_id, None)
        _RUNNING.discard(draft_id)
    _dispatch()


def _enqueue(draft_id: str, arguments: tuple) -> None:
    with _JOBS_LOCK:
        _WAITING.append((draft_id, arguments))
    _dispatch()


def _dispatch() -> None:

    with _JOBS_LOCK:
        reading = {_JOBS.get(draft_id) for draft_id in _RUNNING}
        started = []
        for item in list(_WAITING):
            if len(_RUNNING) >= CONCURRENT_READS:
                break
            draft_id, arguments = item
            if _JOBS.get(draft_id) in reading:
                continue
            _WAITING.remove(item)
            _RUNNING.add(draft_id)
            reading.add(_JOBS.get(draft_id))
            started.append(arguments)
    for arguments in started:
        threading.Thread(target=_job, args=arguments, name="waam-ocr", daemon=True).start()


def _rate(actor: str, *, charge: bool = True) -> None:

    now = time.monotonic()
    with _JOBS_LOCK:
        recent = [moment for moment in _RECENT.get(actor, []) if now - moment < 3600]
        if len(recent) >= MAX_UPLOADS_PER_HOUR:
            raise OcrBusy(f"Upload limit: {MAX_UPLOADS_PER_HOUR} scans an hour for one account. Try again later.")
        spent = [(moment, seconds) for moment, seconds in _CPU.get(actor, []) if now - moment < 3600]
        _CPU[actor] = spent
        if sum(seconds for _, seconds in spent) >= MAX_CPU_SECONDS_PER_HOUR:
            raise OcrBusy(f"Your scans have used this hour's share of the reader ({MAX_CPU_SECONDS_PER_HOUR // 60} "
                          f"CPU minutes). Try again later.")
        if charge:
            _RECENT[actor] = recent + [now]


def _charge(actor: str, seconds: float) -> None:
    with _JOBS_LOCK:
        _CPU.setdefault(actor, []).append((time.monotonic(), max(0.0, float(seconds))))


def _quota(drafts: list[tuple[dict, int]], actor: str, size: int) -> None:
    mine = [(draft, bytes_) for draft, bytes_ in drafts if draft["uploaded_by"] == actor]
    if sum(1 for draft, _ in mine if draft["status"] != "failed") >= MAX_OPEN_DRAFTS:
        raise OcrBusy(f"You have {MAX_OPEN_DRAFTS} scans waiting for review. Confirm or discard one first.")
    if sum(bytes_ for _, bytes_ in mine) + size > MAX_ACCOUNT_BYTES:
        raise OcrBusy("Your scans fill your share of the draft store. Confirm or discard some first.")
    if sum(bytes_ for _, bytes_ in drafts) + size > MAX_REGISTRY_BYTES:
        raise OcrError("The scan store is full; ask an administrator.")


def admit(root: Path, actor: str, *, key_path: Path, now=None) -> None:


    actor = run_log_store._actor(actor)
    _require(None)
    run_packets.load_keyring(key_path)
    with _JOBS_LOCK:
        _admit_job(actor)
    _rate(actor, charge=False)
    with _lock(root):
        _quota(_drafts(root, runs._now(now)), actor, 0)


def upload(root: Path, actor: str, body, name, *, key_path: Path, admin=False, now=None, wait=False,
           tesseract: str | None = None) -> dict:

    actor = run_log_store._actor(actor)
    kind, extension = sniff(body, name)
    binary = _require(tesseract)
    run_packets.load_keyring(key_path)
    moment = runs._now(now)
    draft_id = secrets.token_hex(16)
    _reserve(draft_id, actor)
    try:
        _rate(actor)
        with _lock(root):
            _quota(_drafts(root, moment), actor, len(body))
            folder = _folder(root, draft_id)
            folder.mkdir(mode=0o700)
            (folder / "crops").mkdir(mode=0o700)
            runs._atomic(folder / f"source{extension}", body)
            draft = {"schema": SCHEMA, "id": draft_id, "status": "reading", "uploaded_by": actor,
                     "uploaded_at": moment.isoformat(), "expires_at": (moment + KEEP).isoformat(),
                     "source": {"name": _display_name(name), "kind": kind, "file": f"source{extension}",
                                "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)},
                     "error": None, "packet": None, "pages": [], "attachments": {}, "read_at": None}
            _write(root, draft)
            _track(root, draft_id)
        if wait:
            with _JOBS_LOCK:
                _RUNNING.add(draft_id)
            _job(root, draft_id, key_path, binary)
        else:
            _enqueue(draft_id, (root, draft_id, key_path, binary))
    except BaseException:
        _forget(root, draft_id)
        _release(draft_id)
        raise
    return view(root, actor, draft_id, admin=admin, now=now)


def _job(root: Path, draft_id: str, key_path: Path, binary: str) -> None:
    try:
        process(root, draft_id, key_path=key_path, tesseract=binary)
    except Exception as exc:
        _log(f"read failed: {type(exc).__name__}: {exc}")
    finally:
        _forget(root, draft_id)
        _release(draft_id)


def _log(message: str) -> None:
    print(f"[waam] run-log scan {message}", file=sys.stderr, flush=True)


def _readers(root: Path) -> dict:

    try:
        value = json.loads(safe_read(_registry(root) / READERS, MAX_DRAFT_BYTES))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        _log("readers.json is damaged; its reads cannot be recovered")
        return {}
    return value if isinstance(value, dict) else {}


def _track(root: Path, draft_id: str, **fields) -> None:
    with _lock(root):
        readers = _readers(root)
        entry = readers.setdefault(draft_id, {"server": os.getpid(), "work": None, "pgid": None, "start": None})
        entry.update(fields)
        runs._atomic(_registry(root) / READERS, runs._json(readers))


def _forget(root: Path, draft_id: str) -> None:
    try:
        with _lock(root):
            readers = _readers(root)
            if readers.pop(draft_id, None) is not None:
                runs._atomic(_registry(root) / READERS, runs._json(readers))
    except Exception as exc:
        _log(f"reader record not removed: {type(exc).__name__}: {exc}")


def _start_ticks(pid: int) -> int | None:

    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def _other_server(pid) -> bool:

    if os.name != "posix" or type(pid) is not int or pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    if not sys.platform.startswith("linux"):
        return True
    try:
        return b"waam_pipeline.server" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def _reader_groups(work: str, pgid: int | None, start: int | None) -> list[int]:


    if not sys.platform.startswith("linux"):
        return []
    marker, mine = os.fsencode(work), [str(os.getuid())] * 3
    groups: dict[int, list] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            fields = Path(f"/proc/{name}/stat").read_text().rsplit(")", 1)[1].split()
            status = Path(f"/proc/{name}/status").read_text()
            argv = Path(f"/proc/{name}/cmdline").read_bytes().split(b"\0")
            group, ticks = int(fields[2]), int(fields[19])
        except (OSError, IndexError, ValueError):
            continue
        uids = next((line.split()[1:4] for line in status.splitlines() if line.startswith("Uid:")), None)
        groups.setdefault(group, []).append((int(name), uids, argv, ticks))
    found = []
    for group, members in groups.items():
        if group <= 1 or group == os.getpgrp() or (pgid is not None and group != pgid):
            continue
        leader = any(pid == group and ticks == start for pid, _, _, ticks in members) if start is not None else False
        named = any(arg == marker or arg.startswith(marker + b"/") for _, _, argv, _ in members for arg in argv)
        if not (leader or named):
            continue
        if all(uids == mine for _, uids, _, _ in members):
            found.append(group)
        else:
            _log(f"process group {group} names a scan reader but is not this user's; left alone")
    return found


def _reap(pid: int) -> None:

    deadline = time.monotonic() + 2.0
    while True:
        try:
            done, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return
        if done or time.monotonic() > deadline:
            return
        time.sleep(0.02)


def _end_reader(entry: dict) -> int:

    work = entry.get("work")
    if not isinstance(work, str) or not os.path.isabs(work):
        return 0
    pgid = entry.get("pgid") if type(entry.get("pgid")) is int else None
    start = entry.get("start") if type(entry.get("start")) is int else None
    groups = _reader_groups(work, pgid, start) if os.name == "posix" else []
    for group in groups:
        try:
            os.killpg(group, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            continue
        _reap(group)
    path = Path(work)
    if (path.name.startswith("waam-ocr-") and not path.is_symlink() and path.is_dir()
            and path.parent.resolve() == Path(tempfile.gettempdir()).resolve()):
        shutil.rmtree(path, ignore_errors=True)
    return len(groups)


def recover(root: Path) -> list[str]:


    if not (Path(root).absolute() / REGISTRY / READERS).exists():
        return []
    ended = []
    with _lock(root):
        readers = _readers(root)
        for draft_id, entry in list(readers.items()):
            if isinstance(entry, dict) and _other_server(entry.get("server")):
                continue
            killed = _end_reader(entry) if isinstance(entry, dict) else 0
            readers.pop(draft_id)
            try:
                draft = _read(root, draft_id)
            except (OSError, ValueError):
                continue
            if draft["status"] == "reading":
                draft.update(status="failed", error=dict(INTERRUPTED))
                _write(root, draft)
            ended.append(draft_id)
            _log(f"read {draft_id} interrupted by a restart; {killed} orphaned reader group(s) killed")
        runs._atomic(_registry(root) / READERS, runs._json(readers))
    return ended


def process(root: Path, draft_id: str, *, key_path: Path, tesseract: str) -> None:

    with _lock(root):
        draft = _read(root, draft_id)
        source = _folder(root, draft_id) / draft["source"]["file"]
    started = time.monotonic()
    work = None
    pages, error, usage = [], None, {}
    def track(work: Path, pid: int | None) -> None:
        _track(root, draft_id, work=str(work), pgid=pid, start=None if pid is None else _start_ticks(pid))
    try:
        keyring = run_packets.load_keyring(key_path)
        result, work = _sandbox(source, draft["source"]["kind"], tesseract, usage=usage, track=track)
        with _lock(root):
            folder = _folder(root, draft_id)
            if folder.exists():
                pages = _pages(root, result, work, folder / "crops", keyring)
    except ReadFailed as exc:
        error = {"code": exc.code, "message": str(exc)}
    except OcrUnavailable as exc:
        _log(f"read failed: OcrUnavailable: {exc}")
        error = {"code": "unavailable", "message": str(exc)}
    except run_packets.KeyUnavailable as exc:
        _log(f"read failed: KeyUnavailable: {exc}")
        error = {"code": "key", "message": str(exc)}
    except Exception as exc:
        _log(f"read failed: {type(exc).__name__}: {exc}")
        error = {"code": "failed", "message": "The scan could not be read. Upload it again."}
        pages = []
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
        _charge(draft["uploaded_by"], usage.get("cpu_seconds", 0.0))
    with _lock(root):
        try:
            draft = _read(root, draft_id)
        except FileNotFoundError:
            return
        packet = next((page["serial"] for page in pages if page["status"] == "pending"), None)
        if error is None and not any(page["status"] == "pending" for page in pages):
            error = {"code": "no-page", "message": "No page of this upload could be used; see each page's reason."}
        draft.update(status="failed" if error and not pages else "ready", error=error, pages=pages, packet=packet,
                     read_at=runs._now().isoformat(), read_seconds=round(time.monotonic() - started, 1))
        _write(root, draft)


def read_upload(body, name, *, root: Path, key_path: Path, tesseract: str | None = None) -> dict:

    kind, extension = sniff(body, name)
    binary = _require(tesseract)
    keyring = run_packets.load_keyring(key_path)
    with tempfile.TemporaryDirectory(prefix="waam-ocr-upload-") as store:
        source = Path(store) / f"upload{extension}"
        source.write_bytes(body)
        result, work = _sandbox(source, kind, binary)
        try:
            pages = _pages(root, result, work, None, keyring)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return {"pages": pages}


def _key(layer, pass_number) -> str:
    return f"{layer}:{'' if pass_number is None else pass_number}"


def _reviewed(page: dict, values, acknowledged, actor: str, moment: str) -> list[tuple[dict, dict, dict]]:

    layout = spec.layout(page["units"], page["layout"])
    combs = {comb.field: comb for comb in layout.rows[0].combs}
    marks = {mark.field: mark for mark in layout.rows[0].marks}
    has_arc_time = any(comb.target == "arc_time_s" for comb in combs.values())
    if not isinstance(values, dict) or set(values) != {str(row["slot"]) for row in page["rows"]}:
        raise OcrError("Send a value (or blank) for every field of every row on this page.")
    if not isinstance(acknowledged, list) or not all(isinstance(item, str) for item in acknowledged):
        raise OcrError("acknowledged must be a list of 'slot:field' names.")
    acknowledged = set(acknowledged)
    unchecked, result = [], []
    unit = "C" if page["units"] == "metric" else "F"
    for row in page["rows"]:
        given = values[str(row["slot"])]
        if not isinstance(given, dict) or set(given) != set(combs) | set(marks):
            raise OcrError("Send a value (or blank) for every field of every row on this page.")
        layer_row = {"layer": row["layer"], "pass": row["pass"], "pass_base": 1, "unit": unit, "readings": {},
                     "pre_weld": None, "height_mm": None, "width_mm": None, "height_source": None,
                     "current_a": None, "voltage_v": None}
        if has_arc_time:
            layer_row["arc_time_s"] = None
        if page["layout"] >= 3:
            layer_row["readings_basis"] = "arc_off"
            for mark in marks.values():
                layer_row[mark.target] = False
        entries, read, edited, flags, ticked = {}, {}, [], {}, []
        for field, item in (*combs.items(), *marks.items()):
            if field in combs:
                text = entered(item, given[field])
            else:
                if not isinstance(given[field], str) or given[field].strip() not in ("", "1"):
                    raise OcrError(f"{item.label}: send 1 when the box is marked, blank when it is not.")
                text = given[field].strip()
            proposed, flagged = row["fields"][field]["value"], row["fields"][field]["flags"]
            if flagged:
                flags[field] = list(flagged)
            if not _same(text, proposed):
                edited.append(field)
                read[field] = proposed
            elif flagged and f"{row['slot']}:{field}" in acknowledged:
                ticked.append(field)
            elif flagged:
                unchecked.append(f"layer {row['layer']} pass {row['pass']} {item.label}")
            if not text:
                continue
            entries[field] = {"value": text, "unit": item.unit if field in combs else ""}
            if field in marks:
                layer_row[item.target] = True
            else:
                value = _stored(item, text)
                if item.target.startswith("readings."):
                    layer_row["readings"][item.target.split(".", 1)[1]] = value
                else:
                    layer_row[item.target] = value
        if layer_row["height_mm"] is not None:
            layer_row["height_source"] = "manual"
        if entries:

            provenance = {"source": "ocr", "packet": page["serial"], "page": page["page"], "nonce": page["nonce"],
                          "slot": row["slot"], "units": page["units"], "entered": entries, "edited": edited,
                          "read": read, "flags": flags, "acknowledged": ticked, "reviewed_by": actor,
                          "reviewed_at": moment}
            result.append((layer_row, provenance, row))
    if unchecked:
        raise OcrError("Check every highlighted value before confirming: " + "; ".join(unchecked[:8])
                       + (" …" if len(unchecked) > 8 else "") + ".")
    if not result:
        raise OcrError("Every row on this page is blank; discard the draft instead of confirming it.")
    return result


def _foreign(pages: list[dict]) -> list[dict]:

    return [page for page in pages if page["status"] == "refused" and (page.get("error") or {}).get("code") != "duplicate"]


def confirm(root: Path, actor: str, draft_id, index, *, run, revision, values, acknowledged, replace=False,
            replace_rows=(), note="", admin=False, key_path: Path, now=None) -> dict:


    actor = run_log_store._actor(actor)
    moment = runs._now(now)
    draft = _visible(root, actor, draft_id, admin, moment)
    pages = draft.get("pages") or []
    if type(index) is not int or not 0 <= index < len(pages) or draft["status"] != "ready":
        raise OcrError("Choose a page of a draft that has been read.")
    page = pages[index]
    if page["status"] == "confirmed":
        raise run_log_store.ConflictError("This page of the draft was already confirmed.")
    if page["status"] != "pending":
        raise OcrError("This page could not be read, so there is nothing to confirm.")
    foreign = _foreign(pages)
    if foreign:
        raise OcrError("This upload also holds pages that are not readable pages of this packet (page "
                       + ", ".join(str(item["index"] + 1) for item in foreign[:6]) + " of the upload). The scan "
                       "is attached to the run whole, so upload only this packet's readable pages, then confirm "
                       "that upload.")
    if type(replace) is not bool or not isinstance(replace_rows, (list, tuple)) or not all(
            isinstance(item, str) for item in replace_rows):
        raise OcrError("replace must be true or false and replace_rows a list of 'layer:pass' names.")
    prefix = f"Paper packet {page['serial']} page {page['page']}: "
    if not isinstance(note, str) or len(prefix) + len(note.strip()) > 2000 or "\x00" in note:
        raise OcrError(f"The page note is limited to {2000 - len(prefix)} characters, without NUL characters.")
    text = prefix + note.strip() if note.strip() else ""
    reviewed = _reviewed(page, values, acknowledged, actor, moment.isoformat())
    for layer_row, _, _ in reviewed:
        runs.layer_item(layer_row, moment)
    keyring = run_packets.load_keyring(key_path)
    packet_page, packet = run_packets.verify_page(root, page["qr"], keyring)
    belongs = run_packets._belongs(packet)
    if belongs is not None and run not in (None, belongs):
        from . import human_log_compat
        same = False
        if human_log_compat.enabled():
            service = human_log_compat.service_for(root, actor)
            same = human_log_compat.resolve(service, actor, belongs).ref == human_log_compat.resolve(service, actor, run).ref
        if not same:
            raise OcrError("This page belongs to its packet's own run; confirm it there.")
    target = belongs or run
    if target is None:
        raise OcrError("Choose the run this spare packet was used for.")
    run_packets._entry_identity(target)
    folder = _folder(root, draft_id)
    with _lock(root):
        scan = safe_read(folder / draft["source"]["file"], MAX_UPLOAD_BYTES)
    if hashlib.sha256(scan).hexdigest() != draft["source"]["sha256"]:
        raise OcrError("The stored scan changed after it was read; upload it again.")
    extension = Path(draft["source"]["file"]).suffix
    from . import human_log_compat, human_log_ingest
    if human_log_compat.enabled():
        result, attached = human_log_ingest.scan(root, actor, target, revision, draft, page, packet_page,
            reviewed, scan, extension, values=values, acknowledged=acknowledged, replace=replace,
            replace_rows=replace_rows, note=text, admin=admin, key_path=key_path, moment=moment)
    else:
        with run_log_store._CATALOG_LOCK:
            workspace = run_log_store._locate(root, target)
            with runs._lock(workspace, root):
                record, current = run_log_store._read(root, workspace, target)
                detail = run_log_store._detail(record, current, actor, admin)
                if not isinstance(revision, str) or revision != current:
                    raise run_log_store.ConflictError("This run changed since you opened the review. Reload it, "
                                                      "check the saved rows, then confirm again.")
                if record["status"] != "open" or runs._sealed(root, workspace, record):
                    raise OcrError(runs.FINISHED)
                if not runs.takes_entries(root, workspace, target):
                    raise run_log_store.ConflictError("This run no longer accepts entries. Reload the run list.")
                earlier = [entry for entry in record.get("packet_pages") or []
                           if (entry.get("serial"), entry.get("page")) == (page["serial"], page["page"])]
                if earlier and not replace:
                    raise run_log_store.ConflictError(
                        f"Page {page['page']} of {page['serial']} was already confirmed on {earlier[-1]['confirmed_at']} "
                        f"by {earlier[-1]['confirmed_by']}. Replace it to overwrite those rows.")
                if earlier and not detail["can_manage"]:
                    raise run_log_store.ManageRefused(
                        "Only the run's owner or an administrator can replace a confirmed page.")
                saved = {_key(row["layer"], row.get("pass")): row for row in runs.layer_log(record)}

                ours = {key for key, row in saved.items() if runs._from_page(row, page)}
                clashes = [_key(row["layer"], row["pass"]) for row, _, _ in reviewed
                           if _key(row["layer"], row["pass"]) in set(saved) - ours - set(replace_rows)]
                if clashes:
                    raise run_log_store.ConflictError(
                        "These rows already have saved measurements: "
                        + ", ".join(f"layer {key.split(':')[0]} pass {key.split(':')[1] or 'all'}" for key in clashes)
                        + ". Choose to replace them, or clear them on this page.")
                for layer_row, _, _ in reviewed:

                    previous = saved.get(_key(layer_row["layer"], layer_row["pass"])) or {}
                    layer_row["note"] = previous.get("note") or ""
                    layer_row["park_travel_s_est"] = previous.get("park_travel_s_est")

                def write(attached: str) -> tuple[list, dict]:
                    rows = [(layer_row, {**provenance, "scan_sha256": draft["source"]["sha256"], "scan_file": attached,
                                         "draft": draft_id}) for layer_row, provenance, _ in reviewed]
                    entry = {"serial": page["serial"], "page": page["page"], "nonce": page["nonce"],
                             "scan_sha256": draft["source"]["sha256"], "scan_file": attached, "draft": draft_id,
                             "rows": [[row["layer"], row["pass"]] for row, _, _ in reviewed], "confirmed_by": actor,
                             "confirmed_at": moment.isoformat()}
                    return rows, entry

                rows, entry = write(f"{target}_{'9' * 6}_ATTACH_{page['serial']}-scan{extension}")
                runs.check_scanned_page(target, rows=rows, page=entry, note=text, now=now, audit_actor=actor)
                run_packets.bind(root, actor, packet_page, target, key_path=key_path, admin=admin, now=now)
                current, _ = run_log_store._read(root, workspace, target)
                attached = next((item["name"] for item in current["files"]
                                 if item["kind"] == "ATTACH" and item["sha256"] == draft["source"]["sha256"]), None)
                if attached is None:
                    attached = runs.add_file(root, workspace, kind="ATTACH", body=scan, detail=f"{page['serial']}-scan",
                                             ext=extension, source="operator", now=now, audit_actor=actor, run=target)
                rows, entry = write(attached)
                runs.add_scanned_page(root, workspace, target, rows=rows, page=entry, note=text, now=now,
                                      audit_actor=actor)
                result = run_log_store._detail(*run_log_store._read(root, workspace, target), actor, admin)

    with _lock(root):
        try:
            current_draft = _read(root, draft_id)
        except FileNotFoundError:
            current_draft = None
        if current_draft is not None:
            current_draft["pages"][index].update(status="confirmed", confirmed={
                "by": actor, "at": moment.isoformat(), "run": target, "rows": len(reviewed)})
            current_draft["attachments"][target] = attached
            if any(item["status"] == "pending" for item in current_draft["pages"]):
                _write(root, current_draft)
            else:
                _remove(root, draft_id)
                current_draft = None
    if not human_log_compat.enabled():
        run_log_store._refresh_after_write(root)
    return {"run": result, "draft": None if current_draft is None else view(root, actor, draft_id, admin=admin,
                                                                             now=now)}
