from __future__ import annotations

import http.client
import ipaddress
import math
import os
from pathlib import Path
import re
import socket
import stat
import threading
from urllib.parse import urlsplit

from . import thermal_gpu_protocol as protocol


class ThermalRemoteError(RuntimeError):
    pass


def _endpoint(url):
    if not isinstance(url, str) or any(ord(c) < 33 or ord(c) > 126 for c in url):
        raise ValueError("GPU worker URL must be an ASCII loopback HTTP URL")
    try:
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
        address = ipaddress.ip_address(host or "")
    except ValueError as exc:
        raise ValueError("GPU worker URL needs a literal loopback address and port") from exc
    if (parsed.scheme != "http" or not address.is_loopback or "%" in (host or "")
            or port is None or not 1 <= port <= 65535 or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment):
        raise ValueError("GPU worker URL must be http://<literal-loopback>:<port> with no credentials or path")
    return host, port


def _read_token(token_file):
    path = Path(token_file)
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("GPU token file must be a regular file, not a link")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            current = os.fstat(stream.fileno())
            if (not stat.S_ISREG(current.st_mode) or (before.st_dev, before.st_ino)
                    != (current.st_dev, current.st_ino)):
                raise ValueError("GPU token file changed while opening")
            if os.name == "posix" and (current.st_uid != os.geteuid() or stat.S_IMODE(current.st_mode) & 0o077):
                raise ValueError("GPU token file must belong to this user with no group or other permissions")
            if current.st_size > 4096:
                raise ValueError("GPU token file is too large")
            raw = stream.read(4097)
    except OSError as exc:
        raise ValueError("GPU token file cannot be opened privately") from exc
    try:
        token = raw.decode("ascii").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise ValueError("GPU token must contain only URL-safe ASCII characters") from exc
    if len(raw) > 4096 or re.fullmatch(r"[A-Za-z0-9_-]{32,256}", token) is None:
        raise ValueError("GPU token must contain 32-256 URL-safe characters")
    return token


class ThermalRemoteClient:


    def __init__(self, url, token_file, *, timeout_s=600,
                 max_response_bytes=protocol.MAX_RESPONSE_BYTES):
        self.host, self.port = _endpoint(url)
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s) or not 0.1 <= timeout_s <= 3600):
            raise ValueError("GPU request timeout must be between 0.1 and 3600 seconds")
        if (type(max_response_bytes) is not int
                or not 1 <= max_response_bytes <= protocol.MAX_RESPONSE_BYTES):
            raise ValueError("GPU response limit exceeds the protocol budget")
        self.timeout_s = float(timeout_s)
        self.max_response_bytes = max_response_bytes
        self._token = _read_token(token_file)

    def _request(self, method, path, body=None):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout_s)
        expired = threading.Event()
        sockets = []
        response = None

        def stop_request():


            expired.set()
            for opened in sockets:
                try:
                    opened.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                opened.close()
            connection.close()

        timer = threading.Timer(self.timeout_s, stop_request)
        timer.daemon = True
        timer.start()
        try:
            connection.connect()


            connection.auto_open = False
            sockets.append(connection.sock)
            if expired.is_set():
                raise TimeoutError("GPU request deadline expired")
            headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json",
                       "Connection": "close"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            lengths = response.headers.get_all("Content-Length", [])
            if len(lengths) > 1:
                raise ThermalRemoteError("GPU worker returned ambiguous response length")
            if lengths:
                try:
                    length = int(lengths[0])
                except ValueError as exc:
                    raise ThermalRemoteError("GPU worker returned invalid response length") from exc
                if not 0 <= length <= self.max_response_bytes:
                    raise ThermalRemoteError("GPU worker response exceeds its byte budget")
            if response.status != 200:


                raise ThermalRemoteError(f"GPU worker refused the request (HTTP {response.status})")
            if response.headers.get_content_type() != "application/json":
                raise ThermalRemoteError("GPU worker returned a non-JSON response")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ThermalRemoteError("GPU worker response encoding is unsupported")
            chunks, size = [], 0
            while True:
                block = response.read1(min(65536, self.max_response_bytes + 1 - size))
                if not block:
                    break
                chunks.append(block)
                size += len(block)
                if size > self.max_response_bytes:
                    raise ThermalRemoteError("GPU worker response exceeds its byte budget")
            if expired.is_set():
                raise TimeoutError("GPU request deadline expired")
            if lengths and size != length:
                raise ThermalRemoteError("GPU worker response was truncated")
            try:
                return protocol.loads_json(b"".join(chunks), limit=self.max_response_bytes)
            except ValueError as exc:
                raise ThermalRemoteError("GPU worker returned invalid strict JSON") from exc
        except (OSError, http.client.HTTPException) as exc:
            message = "GPU worker request timed out" if expired.is_set() or isinstance(exc, TimeoutError) else "GPU worker connection failed"
            raise ThermalRemoteError(message) from exc
        finally:
            timer.cancel()
            if response is not None:
                response.close()
            connection.close()
            for opened in sockets:
                opened.close()

    def health(self):
        health = self._request("GET", "/health")
        expected = {"schema", "source_fingerprint", "backend", "device", "wait_mode", "busy"}
        if (not isinstance(health, dict) or set(health) != expected
                or health["schema"] != "waam-thermal-gpu-health/1"
                or health["source_fingerprint"] != protocol.source_fingerprint()
                or health["backend"] != "opencl_fp64" or type(health["busy"]) is not bool
                or health["wait_mode"] not in ("cooperative", "blocking")
                or not isinstance(health["device"], dict)
                or health["device"].get("is_gpu") is not True or health["device"].get("fp64") is not True):
            raise ThermalRemoteError("GPU worker health/version/source/device check failed")
        return health

    def submit(self, job):
        try:
            protocol.parse_job(job)
            body = protocol.dumps_json(job, limit=protocol.MAX_JOB_BYTES)
        except ValueError as exc:
            raise ThermalRemoteError("GPU job failed local protocol validation") from exc
        response = self._request("POST", "/jobs", body)
        try:
            protocol.validate_response(response, job)
        except ValueError as exc:
            raise ThermalRemoteError("GPU worker returned an invalid or mismatched report") from exc
        return response


def simulate_remote(toolpath, profile, *, client, policy="adaptive", substrate_z_mm=0.0):

    job = protocol.make_job(toolpath, profile, policy=policy, substrate_z_mm=substrate_z_mm)
    return client.submit(job)["report"]


def simulate_configured(toolpath, profile, *, policy="adaptive", substrate_z_mm=0.0):


    from .interpass import simulate

    url = os.environ.get("WAAM_THERMAL_GPU_URL", "")
    token_file = os.environ.get("WAAM_THERMAL_GPU_TOKEN_FILE", "")
    if profile.heat_model != "goldak" or not (url.strip() or token_file.strip()):
        return simulate(toolpath, profile, policy=policy, substrate_z_mm=substrate_z_mm)
    if not url.strip() or not token_file.strip():
        raise ValueError("Goldak GPU planning requires both WAAM_THERMAL_GPU_URL and WAAM_THERMAL_GPU_TOKEN_FILE")
    try:
        client = ThermalRemoteClient(url, token_file)
        return simulate_remote(toolpath, profile, client=client, policy=policy, substrate_z_mm=substrate_z_mm)
    except (ThermalRemoteError, ValueError, OSError) as exc:
        raise ValueError(f"GPU thermal planning unavailable: {exc}") from exc
