from __future__ import annotations

import argparse
from functools import partial
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
import threading
import time

from . import thermal_gpu_protocol as protocol

_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}\Z")
_BOOT = ("import json,sys; sys.path[:0]=json.loads(sys.argv[1]); "
         "from waam_pipeline.thermal_gpu_worker import child_main; "
         "raise SystemExit(child_main(sys.argv[2:]))")


def _windows_private_acl(path):

    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    pointer = ctypes.c_void_p
    adv.GetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
                                         ctypes.POINTER(pointer), pointer, ctypes.POINTER(pointer), pointer,
                                         ctypes.POINTER(pointer)]
    adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, pointer, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    adv.GetAclInformation.argtypes = [pointer, pointer, wintypes.DWORD, wintypes.DWORD]
    adv.GetAce.argtypes = [pointer, wintypes.DWORD, ctypes.POINTER(pointer)]
    adv.EqualSid.argtypes = [pointer, pointer]
    adv.IsWellKnownSid.argtypes = [pointer, wintypes.DWORD]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [pointer]
    descriptor, dacl, owner = pointer(), pointer(), pointer()
    token = wintypes.HANDLE()
    error = "The worker token file needs a private Windows ACL"
    if adv.GetNamedSecurityInfoW(str(path), 1, 5, ctypes.byref(owner), None,
                                ctypes.byref(dacl), None, ctypes.byref(descriptor)):
        raise ValueError(error)
    try:
        if not dacl or not adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
            raise ValueError(error)
        size = wintypes.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if size.value == 0:
            raise ValueError(error)
        user = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, 1, user, size.value, ctypes.byref(size)):
            raise ValueError(error)
        user_sid = ctypes.cast(user, ctypes.POINTER(pointer))[0]
        acl_info = (wintypes.DWORD * 3)()
        if not adv.GetAclInformation(dacl, acl_info, ctypes.sizeof(acl_info), 2):
            raise ValueError(error)
        for index in range(acl_info[0]):
            ace = pointer()
            if not adv.GetAce(dacl, index, ctypes.byref(ace)):
                raise ValueError(error)
            kind = ctypes.c_ubyte.from_address(ace.value).value
            if kind == 1:
                continue
            if kind != 0:
                raise ValueError(error)
            sid = pointer(ace.value + 8)
            if not (adv.EqualSid(sid, user_sid) or adv.IsWellKnownSid(sid, 22)
                    or adv.IsWellKnownSid(sid, 26)):
                raise ValueError(error)
    finally:
        if token:
            kernel.CloseHandle(token)
        kernel.LocalFree(descriptor)


def read_token(path):

    path = Path(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or path.is_symlink():
        raise ValueError("The worker token must be a regular file, not a symlink")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("The worker token file changed while opening")
        if os.name == "posix":
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError("The worker token file must be owned by this user and mode 0600")
        elif os.name == "nt":
            _windows_private_acl(path)
        raw = os.read(descriptor, 512)
    finally:
        os.close(descriptor)
    try:
        token = raw.decode("ascii").rstrip("\r\n")
    except UnicodeError as exc:
        raise ValueError("The worker token must be ASCII") from exc
    if not _TOKEN.fullmatch(token):
        raise ValueError("The worker token must contain 32-256 URL-safe characters")
    return token


def _stop(process):
    if process.poll() is None:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
    process.wait(timeout=10)


def run_child(job, *, timeout_s=600, device_match=None):

    if not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool) or not 0 < timeout_s <= 600:
        raise ValueError("Worker timeout must be positive and at most 600 seconds")
    protocol.parse_job(job)
    body = protocol.dumps_json(job)
    paths = [str(Path(__file__).resolve().parents[1])]
    paths.extend(str(Path(entry).resolve()) for entry in sys.path if entry and Path(entry).is_dir())


    interpreter = str(Path(getattr(sys, "_base_executable", sys.executable)).resolve())
    command = [interpreter, "-I", "-u", "-c", _BOOT, json.dumps(list(dict.fromkeys(paths)))]
    if device_match is not None:
        command.extend(["--device-match", device_match])
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "USERPROFILE",
               "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "HOME",
               "LANG", "LC_ALL", "LD_LIBRARY_PATH", "PYOPENCL_NO_CACHE", "PYOPENCL_BUILD_OPTIONS"}
    environment = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    environment.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    environment.setdefault("PYOPENCL_NO_CACHE", "1")
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=environment, **options)
    output, problems = {}, []

    def read(name, pipe, limit):
        data = bytearray()
        try:
            while chunk := pipe.read(65536):
                if len(data) + len(chunk) > limit:
                    problems.append("GPU child output exceeded its byte limit")
                    process.kill()
                    break
                data.extend(chunk)
            output[name] = bytes(data)
        except OSError:
            problems.append("GPU child pipe failed")
        finally:
            pipe.close()

    def write():
        try:
            process.stdin.write(body)
            process.stdin.close()
        except (OSError, BrokenPipeError):
            problems.append("GPU child stopped reading its request")

    readers = [threading.Thread(target=read, args=("stdout", process.stdout, protocol.MAX_RESPONSE_BYTES), daemon=True),
               threading.Thread(target=read, args=("stderr", process.stderr, 65536), daemon=True),
               threading.Thread(target=write, daemon=True)]
    for thread in readers:
        thread.start()
    try:
        try:
            process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("The GPU job exceeded its wall-time limit") from exc
    finally:
        _stop(process)
        for thread in readers:
            thread.join(timeout=10)
    if any(thread.is_alive() for thread in readers) or problems:
        raise RuntimeError(problems[0] if problems else "GPU child pipes did not close")
    if process.returncode:
        raise RuntimeError("The GPU child refused or failed the thermal job")
    response = protocol.loads_json(output.get("stdout", b""), limit=protocol.MAX_RESPONSE_BYTES)
    protocol.validate_response(response, job)
    return response


def child_main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--device-match")
    args = parser.parse_args(argv)
    try:
        job = protocol.loads_json(sys.stdin.buffer.read(protocol.MAX_JOB_BYTES + 1))
        values = protocol.parse_job(job)
        from .interpass import simulate
        from .thermal_opencl import OpenCLGoldakHistory, OpenCLRuntime
        started = time.monotonic()
        runtime = OpenCLRuntime(device_match=args.device_match, wait_mode="cooperative")
        report = simulate(**values, viz=False, history_factory=partial(OpenCLGoldakHistory, runtime=runtime))
        runtime.finish()
        response = protocol.make_response(job, report, metadata={
            "backend": "opencl_fp64", "device": runtime.device_info, "wait_mode": runtime.wait_mode,
            "elapsed_s": time.monotonic() - started})
        sys.stdout.buffer.write(protocol.dumps_json(response, limit=protocol.MAX_RESPONSE_BYTES))
        sys.stdout.buffer.flush()
        return 0
    except Exception:


        sys.stdout.buffer.write(b'{"error":"GPU thermal job failed"}')
        sys.stdout.buffer.flush()
        return 1


class WorkerServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, address, token, *, device, timeout_s=600, device_match=None, execute=None):
        if address[0] != "127.0.0.1":
            raise ValueError("The GPU worker must bind literal 127.0.0.1")
        if not _TOKEN.fullmatch(token):
            raise ValueError("Invalid worker token")
        if not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool) or not 0 < timeout_s <= 600:
            raise ValueError("Worker timeout must be positive and at most 600 seconds")
        self.token, self.device, self.timeout_s = token, device, timeout_s
        self.ingestion_timeout_s = 15.0
        self.job_lock = threading.Lock()
        self.connections = threading.BoundedSemaphore(8)
        self.execute = execute if execute is not None else partial(run_child, timeout_s=timeout_s,
                                                                  device_match=device_match)
        super().__init__(address, _Handler)

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


class _Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()


        self._ingestion_deadline = time.monotonic() + self.server.ingestion_timeout_s
        self._ingestion_timer = threading.Timer(self.server.ingestion_timeout_s, self._expire_ingestion)
        self._ingestion_timer.daemon = True
        self._ingestion_timer.start()

    def _expire_ingestion(self):
        try:
            self.request.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def finish(self):
        self._ingestion_timer.cancel()
        try:
            super().finish()
        except OSError:
            pass

    def _read_body(self, length):
        chunks, remaining_bytes = [], length
        while remaining_bytes:
            remaining_time = self._ingestion_deadline - time.monotonic()
            if remaining_time <= 0:
                raise ValueError("Thermal request ingestion deadline expired")
            self.request.settimeout(remaining_time)
            try:


                chunk = self.rfile.read1(min(65536, remaining_bytes))
            except OSError as exc:
                raise ValueError("Thermal request ingestion expired or was incomplete") from exc
            if not chunk:
                raise ValueError("Incomplete thermal request")
            chunks.append(chunk)
            remaining_bytes -= len(chunk)
        return b"".join(chunks)

    def log_message(self, *args):
        pass

    def _json(self, code, value):
        body = protocol.dumps_json(value, limit=protocol.MAX_RESPONSE_BYTES)
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass
        self.close_connection = True

    def _authorized(self):
        values = self.headers.get_all("Authorization") or []
        if len(values) == 1:
            try:
                if hmac.compare_digest(values[0].encode("ascii"), ("Bearer " + self.server.token).encode("ascii")):
                    return True
            except UnicodeError:
                pass
        self._json(401, {"error": "Authentication required"})
        return False

    def do_GET(self):
        self._ingestion_timer.cancel()
        if not self._authorized():
            return
        if self.path != "/health":
            self._json(404, {"error": "Unknown worker route"})
            return
        self._json(200, {"schema": protocol.HEALTH_SCHEMA, "source_fingerprint": protocol.source_fingerprint(),
                         "backend": "opencl_fp64", "device": self.server.device,
                         "wait_mode": "cooperative", "busy": self.server.job_lock.locked()})

    def do_POST(self):
        if not self._authorized():
            return
        if self.path != "/jobs":
            self._json(404, {"error": "Unknown worker route"})
            return
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1 or not lengths[0].isdigit():
            self._json(400, {"error": "A single bounded Content-Length is required"})
            return
        length = int(lengths[0])
        if not 1 <= length <= protocol.MAX_JOB_BYTES:
            self._json(413, {"error": "Thermal request exceeds its byte limit"})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "The thermal request must be application/json"})
            return
        if not self.server.job_lock.acquire(blocking=False):
            self._json(503, {"error": "The GPU worker is processing another job"})
            return

        try:
            body = self._read_body(length)
            self._ingestion_timer.cancel()
            job = protocol.loads_json(body)
            protocol.parse_job(job)
            response = self.server.execute(job)
            try:
                protocol.validate_response(response, job)
            except ValueError as exc:
                raise RuntimeError("GPU child returned an invalid result") from exc
            status, answer = 200, response
        except ValueError as exc:
            status, answer = 400, {"error": str(exc)[:500]}
        except TimeoutError:
            status, answer = 504, {"error": "The GPU job exceeded its wall-time limit"}
        except Exception:
            status, answer = 502, {"error": "The GPU thermal worker failed; no CPU fallback was run"}
        finally:
            self.server.job_lock.release()
        self._json(status, answer)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Private loopback host worker for authenticated whole-job Goldak offload.')
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--timeout-seconds", type=float, default=600)
    parser.add_argument("--device-match")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port must be 1-65535")
    from .thermal_opencl import available_devices
    choices = [device for device in available_devices() if device["usable"] and (args.device_match is None
               or args.device_match.casefold() in " ".join(str(device[key]) for key in
                                                          ("name", "platform", "vendor")).casefold())]
    if len(choices) != 1:
        parser.error("Select exactly one available FP64 GPU")
    server = WorkerServer(("127.0.0.1", args.port), read_token(args.token_file), device=choices[0],
                          timeout_s=args.timeout_seconds, device_match=args.device_match)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
