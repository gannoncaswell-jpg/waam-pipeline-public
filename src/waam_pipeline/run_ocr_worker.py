from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import platform
import stat
import struct
import sys
import traceback

UNCONFINED_ENV = "WAAM_OCR_UNCONFINED"


_LANDLOCK_CREATE, _LANDLOCK_ADD, _LANDLOCK_RESTRICT = 444, 445, 446
_EXECUTE, _WRITE_FILE, _READ_FILE, _READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
_REMOVE_DIR, _REMOVE_FILE, _MAKE_DIR, _MAKE_REG = 1 << 4, 1 << 5, 1 << 7, 1 << 8
_REFER, _TRUNCATE, _IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
_FILE_RIGHTS = _EXECUTE | _WRITE_FILE | _READ_FILE | _TRUNCATE | _IOCTL_DEV
_READ = _READ_FILE | _READ_DIR


_WORK = (_WRITE_FILE | _READ_FILE | _READ_DIR | _REMOVE_DIR | _REMOVE_FILE | _MAKE_DIR | _MAKE_REG | _REFER
         | _TRUNCATE)
_PR_SET_NO_NEW_PRIVS, _PR_SET_SECCOMP, _SECCOMP_MODE_FILTER = 38, 22, 2


_SECCOMP = {
    "x86_64": {"arch": 0xC000003E, "fcntl": 72, "prlimit64": 302, "clone": 56,
               "refuse": {"socket": 41, "socketpair": 53, "setpgid": 109, "setsid": 112, "pidfd_send_signal": 424,
                          "setpriority": 141, "sched_setparam": 142, "sched_setscheduler": 144,
                          "sched_setattr": 314, "ioprio_set": 251},
               "signal": {"kill": (62, 1), "tkill": (200, 1), "tgkill": (234, 2), "rt_sigqueueinfo": (129, 1),
                          "rt_tgsigqueueinfo": (297, 2)}},
    "aarch64": {"arch": 0xC00000B7, "fcntl": 25, "prlimit64": 261, "clone": 220,
                "refuse": {"socket": 198, "socketpair": 199, "setpgid": 154, "setsid": 157, "pidfd_send_signal": 424,
                           "setpriority": 140, "sched_setparam": 118, "sched_setscheduler": 119,
                           "sched_setattr": 274, "ioprio_set": 30},
                "signal": {"kill": (129, 1), "tkill": (130, 1), "tgkill": (131, 2), "rt_sigqueueinfo": (138, 1),
                           "rt_tgsigqueueinfo": (240, 2)}}}
_IO_URING = (425, 426, 427)
_CLONE3 = 435
_STOP_SIGNALS = (19, 22)
_F_SETSIG, _CLONE_PARENT = 10, 0x8000
_EPERM, _ENOSYS = 1, 38


class Unconfined(RuntimeError):
    pass


def _libc():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    libc.prctl.restype = ctypes.c_int
    return libc


def _machine() -> str:
    machine = platform.machine().lower()
    return {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)


def landlock_abi() -> int:

    if not sys.platform.startswith("linux") or _machine() not in _SECCOMP:
        return 0
    libc = _libc()
    version = libc.syscall(ctypes.c_long(_LANDLOCK_CREATE), ctypes.c_void_p(None), ctypes.c_size_t(0),
                           ctypes.c_uint32(1))
    return max(0, int(version))


def unconfined_reason() -> str | None:

    if not sys.platform.startswith("linux") or os.environ.get(UNCONFINED_ENV) == "1":
        return None
    if _machine() not in _SECCOMP:
        return f"the scan reader's seccomp filter does not know this machine ({platform.machine()})"
    if landlock_abi() < 1:
        return "the kernel has no Landlock (Linux 5.13 or later with landlock in the lsm= list)"
    return None


def _handled(abi: int) -> int:
    rights = (1 << 13) - 1
    rights |= _REFER if abi >= 2 else 0
    rights |= _TRUNCATE if abi >= 3 else 0
    rights |= _IOCTL_DEV if abi >= 5 else 0
    return rights


def _readable(options: dict) -> list[tuple[str, int]]:

    paths = [(path, _READ | _EXECUTE) for path in ("/usr", "/lib", "/lib64", "/lib32", "/libx32", "/bin")]
    paths += [(path, _READ_FILE) for path in ("/etc/ld.so.cache", "/etc/ld.so.conf")]
    paths += [("/etc/ld.so.conf.d", _READ)]
    for path in {sys.prefix, sys.base_prefix, sys.exec_prefix, str(Path(__file__).resolve().parents[1]),
                 *[entry for entry in sys.path if entry]}:
        paths.append((path, _READ))
    if os.environ.get("TESSDATA_PREFIX"):
        paths.append((os.environ["TESSDATA_PREFIX"], _READ))
    binary = options.get("tesseract")
    if isinstance(binary, str) and os.path.isabs(binary):
        paths.append((os.path.realpath(binary), _READ_FILE | _EXECUTE))
    paths.append(("/dev/null", _READ_FILE | _WRITE_FILE | _TRUNCATE | _IOCTL_DEV))
    return paths


def _landlock(work: Path, options: dict, abi: int) -> None:
    libc = _libc()
    handled = _handled(abi)
    attr = struct.pack("=Q", handled)
    if abi >= 4:
        attr += struct.pack("=Q", 0b11)
    if abi >= 6:
        attr += struct.pack("=Q", 0b11)
    buffer = ctypes.create_string_buffer(attr, len(attr))
    ruleset = libc.syscall(ctypes.c_long(_LANDLOCK_CREATE), buffer, ctypes.c_size_t(len(attr)), ctypes.c_uint32(0))
    if ruleset < 0:
        raise Unconfined(f"landlock_create_ruleset: {os.strerror(ctypes.get_errno())}")
    try:
        checkout = Path(__file__).resolve().parents[2]
        for path, rights in [*_readable(options), (str(work), _WORK)]:
            if checkout == Path(path).resolve() or Path(path).resolve() in checkout.parents:
                raise Unconfined(f"{path} holds the checkout and its state files; the reader may not read it")
            try:
                descriptor = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                directory = stat.S_ISDIR(os.fstat(descriptor).st_mode)
                allowed = (rights if directory else rights & _FILE_RIGHTS) & handled
                if not allowed:
                    continue
                rule = ctypes.create_string_buffer(struct.pack("=Qi", allowed, descriptor), 12)
                if libc.syscall(ctypes.c_long(_LANDLOCK_ADD), ctypes.c_int(ruleset), ctypes.c_int(1), rule,
                                ctypes.c_uint32(0)) < 0:
                    raise Unconfined(f"landlock_add_rule {path}: {os.strerror(ctypes.get_errno())}")
            finally:
                os.close(descriptor)
        if libc.syscall(ctypes.c_long(_LANDLOCK_RESTRICT), ctypes.c_int(ruleset), ctypes.c_uint32(0)) < 0:
            raise Unconfined(f"landlock_restrict_self: {os.strerror(ctypes.get_errno())}")
    finally:
        os.close(ruleset)


def _filter(machine: str) -> list[bytes]:

    table = _SECCOMP[machine]
    load, ret = 0x20, 0x06
    jeq, jgt, jge, jset = 0x15, 0x25, 0x35, 0x45

    def op(code, jt, jf, k):
        return struct.pack("=HBBI", code, jt, jf, k)

    def arg(index):
        return op(load, 0, 0, 16 + 8 * index)
    kill, allow = 0x80000000, 0x7FFF0000
    refuse, missing = 0x00050000 | _EPERM, 0x00050000 | _ENOSYS
    program = [op(load, 0, 0, 4), op(jeq, 1, 0, table["arch"]), op(ret, 0, 0, kill), op(load, 0, 0, 0)]
    if machine == "x86_64":
        program += [op(jge, 0, 1, 0x40000000), op(ret, 0, 0, kill)]
    for number in [*table["refuse"].values(), *_IO_URING]:
        program += [op(jeq, 0, 1, number), op(ret, 0, 0, refuse)]
    program += [op(jeq, 0, 1, _CLONE3), op(ret, 0, 0, missing)]

    low, high = _STOP_SIGNALS
    for number, index in table["signal"].values():
        program += [op(jeq, 0, 5, number), arg(index), op(jge, 0, 2, low), op(jgt, 1, 0, high),
                    op(ret, 0, 0, refuse), op(ret, 0, 0, allow)]
    program += [op(jeq, 0, 4, table["fcntl"]), arg(1), op(jeq, 0, 1, _F_SETSIG), op(ret, 0, 0, refuse),
                op(ret, 0, 0, allow)]
    program += [op(jeq, 0, 4, table["prlimit64"]), arg(0), op(jeq, 1, 0, 0), op(ret, 0, 0, refuse),
                op(ret, 0, 0, allow)]
    program += [op(jeq, 0, 4, table["clone"]), arg(0), op(jset, 0, 1, _CLONE_PARENT), op(ret, 0, 0, refuse),
                op(ret, 0, 0, allow)]
    program.append(op(ret, 0, 0, allow))
    return program


def _seccomp() -> None:
    program = _filter(_machine())
    filters = ctypes.create_string_buffer(b"".join(program), 8 * len(program))

    class Program(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]
    fprog = Program(len(program), ctypes.cast(filters, ctypes.c_void_p))
    if _libc().prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(fprog), 0, 0) != 0:
        raise Unconfined(f"seccomp: {os.strerror(ctypes.get_errno())}")


def confine(work: Path, options: dict) -> bool:

    if not sys.platform.startswith("linux"):
        return False
    try:
        abi = landlock_abi()
        if abi < 1 or _machine() not in _SECCOMP:
            raise Unconfined("Landlock or seccomp is not available on this kernel")
        if _libc().prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise Unconfined(f"no_new_privs: {os.strerror(ctypes.get_errno())}")
        _landlock(work, options, abi)
        _seccomp()
        return True
    except Unconfined:
        if options.get("unconfined_ok"):
            return False
        raise


def limit(options: dict, work: Path | None = None) -> bool:

    if os.name != "posix":
        return False
    import resource
    for name, value in (("RLIMIT_AS", options["memory_bytes"]), ("RLIMIT_CPU", options["cpu_seconds"]),
                        ("RLIMIT_FSIZE", options["file_bytes"]), ("RLIMIT_NOFILE", 256), ("RLIMIT_CORE", 0)):
        kind = getattr(resource, name, None)
        if kind is not None:
            hard = value + 5 if name == "RLIMIT_CPU" else value
            resource.setrlimit(kind, (value, hard))
    os.nice(19)
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/oom_score_adj", "w", encoding="ascii") as score:
                score.write("1000")
        except OSError:
            pass
    return False if work is None else confine(work, options)


def _write(work: Path, result: dict) -> None:
    temporary = work / "result.json.pending"
    temporary.write_text(json.dumps(result, allow_nan=False), encoding="utf-8")
    os.replace(temporary, work / "result.json")


def main(argv: list[str]) -> int:
    work, options = Path(argv[0]), json.loads(argv[1])
    try:
        confined = limit(options, work)
    except Unconfined as exc:
        _write(work, {"ok": False, "error": "sandbox", "message": str(exc)[:300]})
        return 0
    os.chdir(work)
    crops = work / "crops"
    crops.mkdir(mode=0o700)
    environment = {"PATH": os.environ.get("PATH", os.defpath), "OMP_THREAD_LIMIT": "1", "LANG": "C"}
    if os.environ.get("TESSDATA_PREFIX"):
        environment["TESSDATA_PREFIX"] = os.environ["TESSDATA_PREFIX"]
    try:
        from waam_pipeline import run_ocr_read as reader
    except ImportError as exc:
        _write(work, {"ok": False, "error": "unavailable", "message": f"{type(exc).__name__}: {exc}"[:300]})
        return 0
    pages = []
    try:
        for index, gray in enumerate(reader.load_pages(work / options["file"], options["kind"],
                                                       max_pages=options["max_pages"],
                                                       max_pixels=options["max_pixels"],
                                                       page_seconds=options.get("page_seconds"))):
            if isinstance(gray, reader.Refused):
                pages.append({"index": index, "error": gray.code, "message": str(gray)})
                continue
            try:
                pages.append(reader.read_page(gray, index, crops, binary=options["tesseract"],
                                              timeout=options["ocr_seconds"], environment=environment,
                                              memory_bytes=options.get("tesseract_memory_bytes")))
            except reader.Refused as exc:
                if exc.code in ("timeout", "tesseract"):
                    raise
                pages.append({"index": index, "error": exc.code, "message": str(exc)})
        _write(work, {"ok": True, "pages": pages, "confined": confined})
    except reader.Refused as exc:
        _write(work, {"ok": False, "error": exc.code, "message": str(exc)})
    except MemoryError:
        _write(work, {"ok": False, "error": "memory", "message": "The file needs more memory to read than the "
                                                                 "server allows."})
    except ImportError as exc:
        _write(work, {"ok": False, "error": "unavailable", "message": f"{type(exc).__name__}: {exc}"[:300]})
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        _write(work, {"ok": False, "error": "failed", "message": f"The file could not be read ({type(exc).__name__})."})
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
