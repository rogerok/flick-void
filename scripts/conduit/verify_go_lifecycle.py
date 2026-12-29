#!/usr/bin/env python3
"""First-party Go server lifecycle, isolation, cancellation, and shutdown verifier.

Verifies the real Go Conduit HTTP server (`flick-main` and `flick-lifecycle`)
against a real disposable PostgreSQL 17 container with zero third-party Python
dependencies:
1. Per-run isolation (unique container name/ID, PG user/password/db,
   `application_name`, ephemeral loopback PG port, OS-assigned HTTP port 0 via
   test `ServeOptions`, and isolated process/container cleanup).
2. Negative startup checks against production `flick-main`:
   - Invalid `PORT` (`0`, `99999`, `notaport`)
   - Empty and whitespace-only `JWT_SECRET`
   - Occupied TCP socket
   Asserting bounded non-zero exit, no readiness output, and no secret leaks.
3. Ephemeral port-0 startup (`flick-lifecycle`) with bounded readiness probes on
   the actual bound port for `/api/tags` and `/` (built SPA).
4. Overlapping concurrent `GET /api/user` isolation across user A (`200`/A),
   user B (`200`/B), guest (`401`), and invalid token (`401`), verifying
   `Void.Security.Headers.default_policy` headers on both `200` and `401`.
5. Observable PostgreSQL cancellation & recovery: hold `ACCESS EXCLUSIVE` lock
   on `tags`, observe this server's blocked read in `pg_locks`, abort the HTTP
   client socket while the lock is held, assert the blocked read disappears
   before unlock, then unlock and assert a fresh `GET /api/tags` returns `200`.
6. Deterministic graceful `SIGTERM` shutdown with explicit grace period:
   admit a `GET /api/tags` request blocked on `tags`, send `SIGTERM`, observe
   listener stop while the admitted request stays alive, release the lock within
   the grace period, assert the admitted request returns `200`, assert bounded
   clean process exit (`143`, never timeout or `SIGKILL`), and BEFORE container
   teardown verify process exit, closed TCP port, and zero application sessions
   in `pg_stat_activity`.
7. Concurrent multi-run mode (`--concurrent-runs N`) executing `N` independent
   runs in parallel and asserting disjoint resources and zero leaked containers.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import math
import os
import re
import secrets
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, IO, TextIO

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import run_with_pg  # noqa: E402
import wait_ready  # noqa: E402

DEFAULT_MAIN_BIN = "examples/conduit/server/dist/flick-main"
DEFAULT_LIFECYCLE_BIN = "examples/conduit/server/dist/flick-lifecycle"
DEFAULT_STATIC_DIR = "examples/conduit/app/dist"
DEFAULT_GRACEFUL_SHUTDOWN_MS = 5000
MIN_GRACEFUL_SHUTDOWN_MS = 1
MAX_GRACEFUL_SHUTDOWN_MS = 60000

DEFAULT_READY_TIMEOUT = 30.0
DEFAULT_PROBE_TIMEOUT = 5.0
DEFAULT_READY_INTERVAL = 0.1
DEFAULT_STARTUP_FAIL_TIMEOUT = 15.0
DEFAULT_LOCK_TIMEOUT = 10.0
DEFAULT_CANCEL_TIMEOUT = 10.0
DEFAULT_HTTP_TIMEOUT = 10.0
DEFAULT_SHUTDOWN_SLACK = 3.0
DEFAULT_SESSION_DRAIN_TIMEOUT = 3.0
DEFAULT_ISOLATION_ROUNDS = 6

# Exact baseline headers emitted by `Void.Security.Headers.default_policy`.
EXPECTED_SECURITY_HEADERS: dict[str, str] = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
}

# Flick Go runtime (`flickrt.conclude`) exits with 128 + SIGTERM (143) when
# `SIGTERM` interrupts `main` cleanly with zero handler failures, defects, or
# supervisor errors.
EXPECTED_SIGTERM_EXIT_CODE = 143

_LISTEN_LINE_RE = re.compile(
    r"^Conduit listens on http://(127\.0\.0\.1|0\.0\.0\.0|\[::1\]):(\d+)$"
)
_READINESS_MARKER = "Conduit listens on"
_TOKEN_HEX_RE = re.compile(r"^[0-9a-f]{8,32}$")
_PIPE_BUFFER_LIMIT = 64 * 1024

CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]
ClockFn = Callable[[], float]
SleepFn = Callable[[float], None]


class LifecycleError(AssertionError):
    """Raised when any lifecycle verification assertion fails."""


class _SignalTermination(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(f"terminated by signal {signum}")
        self.signum = signum


@dataclass(frozen=True)
class LifecycleConfig:
    postgres_image: str
    main_bin: str = DEFAULT_MAIN_BIN
    lifecycle_bin: str = DEFAULT_LIFECYCLE_BIN
    static_dir: str = DEFAULT_STATIC_DIR
    graceful_shutdown_ms: int = DEFAULT_GRACEFUL_SHUTDOWN_MS
    ready_timeout: float = DEFAULT_READY_TIMEOUT
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT
    ready_interval: float = DEFAULT_READY_INTERVAL
    startup_fail_timeout: float = DEFAULT_STARTUP_FAIL_TIMEOUT
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT
    cancel_timeout: float = DEFAULT_CANCEL_TIMEOUT
    http_timeout: float = DEFAULT_HTTP_TIMEOUT
    shutdown_slack: float = DEFAULT_SHUTDOWN_SLACK
    session_drain_timeout: float = DEFAULT_SESSION_DRAIN_TIMEOUT
    isolation_rounds: int = DEFAULT_ISOLATION_ROUNDS


@dataclass(frozen=True)
class RunIdentity:
    run_id: str
    container_name: str
    pg_user: str
    pg_password: str
    pg_db: str
    jwt_secret: str
    app_name_prefix: str
    control_app_name: str
    probe_app_name: str

    def server_app_name(self, suffix: str) -> str:
        return f"{self.app_name_prefix}-{suffix}"

    @property
    def secrets(self) -> tuple[str, str]:
        return (self.pg_password, self.jwt_secret)


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json_object(self) -> dict[str, Any]:
        parsed = json.loads(self.body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise LifecycleError(f"expected JSON object, got {type(parsed).__name__}")
        return parsed


@dataclass
class ManagedServer:
    proc: subprocess.Popen[bytes]
    host: str
    port: int
    app_name: str
    _stdout_chunks: list[bytes]
    _stderr_chunks: list[bytes]
    _threads: list[threading.Thread]
    _lock: threading.Lock

    def stdout_text(self) -> str:
        with self._lock:
            return b"".join(self._stdout_chunks).decode("utf-8", errors="replace")

    def stderr_text(self) -> str:
        with self._lock:
            return b"".join(self._stderr_chunks).decode("utf-8", errors="replace")

    def join_output_readers(self, timeout_s: float = 2.0) -> None:
        deadline = time.monotonic() + timeout_s
        for thread in self._threads:
            rem = max(0.0, deadline - time.monotonic())
            thread.join(timeout=rem)


def _validate_positive_float(value: float, label: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be a finite number > 0")
    return value


def _validate_config(config: LifecycleConfig) -> None:
    if not config.postgres_image.strip():
        raise ValueError("postgres_image must be non-empty")
    if not config.main_bin.strip():
        raise ValueError("main_bin must be non-empty")
    if not config.lifecycle_bin.strip():
        raise ValueError("lifecycle_bin must be non-empty")
    if not config.static_dir.strip():
        raise ValueError("static_dir must be non-empty")
    if (
        isinstance(config.graceful_shutdown_ms, bool)
        or not isinstance(config.graceful_shutdown_ms, int)
        or not (
            MIN_GRACEFUL_SHUTDOWN_MS
            <= config.graceful_shutdown_ms
            <= MAX_GRACEFUL_SHUTDOWN_MS
        )
    ):
        raise ValueError(
            f"graceful_shutdown_ms must be an integer between "
            f"{MIN_GRACEFUL_SHUTDOWN_MS} and {MAX_GRACEFUL_SHUTDOWN_MS}"
        )
    _validate_positive_float(config.ready_timeout, "ready_timeout")
    _validate_positive_float(config.probe_timeout, "probe_timeout")
    if (
        isinstance(config.ready_interval, bool)
        or not math.isfinite(config.ready_interval)
        or config.ready_interval < 0
    ):
        raise ValueError("ready_interval must be a finite number >= 0")
    _validate_positive_float(config.startup_fail_timeout, "startup_fail_timeout")
    _validate_positive_float(config.lock_timeout, "lock_timeout")
    _validate_positive_float(config.cancel_timeout, "cancel_timeout")
    _validate_positive_float(config.http_timeout, "http_timeout")
    _validate_positive_float(config.shutdown_slack, "shutdown_slack")
    _validate_positive_float(config.session_drain_timeout, "session_drain_timeout")
    if (
        isinstance(config.isolation_rounds, bool)
        or not isinstance(config.isolation_rounds, int)
        or config.isolation_rounds < 1
    ):
        raise ValueError("isolation_rounds must be a positive integer")


def generate_run_identity(
    *,
    pid: int | None = None,
    token_hex: str | None = None,
    pg_password: str | None = None,
    jwt_secret: str | None = None,
) -> RunIdentity:
    """Create globally unique per-run Docker, PostgreSQL, and app identities."""
    pid_val = os.getpid() if pid is None else pid
    if isinstance(pid_val, bool) or not isinstance(pid_val, int) or pid_val <= 0:
        raise ValueError("pid must be a positive integer")
    token = secrets.token_hex(6) if token_hex is None else token_hex
    if not _TOKEN_HEX_RE.fullmatch(token):
        raise ValueError("token_hex must be 8..32 lowercase hex characters")
    pw = f"pw_{secrets.token_hex(12)}" if pg_password is None else pg_password
    jwt = f"jwt_{secrets.token_hex(16)}" if jwt_secret is None else jwt_secret
    if not pw.strip() or not jwt.strip():
        raise ValueError("pg_password and jwt_secret must be non-empty")

    run_id = f"{pid_val}-{token}"
    container_name = run_with_pg.generate_container_name(
        "lifecycle", pid=pid_val, token_hex=token
    )
    return RunIdentity(
        run_id=run_id,
        container_name=container_name,
        pg_user=f"void_u_{token}",
        pg_password=pw,
        pg_db=f"void_db_{token}",
        jwt_secret=jwt,
        app_name_prefix=f"void-lifecycle-{run_id}",
        control_app_name=f"void-control-{run_id}",
        probe_app_name=f"void-probe-{run_id}",
    )


def build_database_url_with_app_name(
    *,
    user: str,
    password: str,
    host: str,
    port: int,
    db: str,
    application_name: str,
) -> str:
    """Build a PostgreSQL URL carrying a distinct `application_name` query parameter."""
    if not application_name.strip():
        raise ValueError("application_name must be non-empty")
    base = run_with_pg.build_database_url(user, password, host, port, db)
    encoded_app = urllib.parse.quote(application_name, safe="")
    return f"{base}?application_name={encoded_app}"


def sanitize_output_excerpt(
    text: str,
    secrets_to_redact: Sequence[str],
    *,
    max_chars: int = 400,
) -> str:
    """Return a single-line redacted snippet safe for diagnostic failure messages."""
    redacted = text
    for secret in secrets_to_redact:
        if secret:
            redacted = redacted.replace(secret, "[REDACTED]")
    cleaned = " ".join(redacted.replace("\r", " ").replace("\n", " ").split())
    if max_chars <= 0:
        return ""
    if len(cleaned) > max_chars:
        if max_chars <= 3:
            return cleaned[:max_chars]
        return cleaned[: max_chars - 3] + "..."
    return cleaned


def assert_no_secrets_leaked(
    text: str,
    secrets_to_forbid: Sequence[str],
    *,
    context: str,
) -> None:
    """Fail if any forbidden secret appears verbatim in `text`, without printing it."""
    for idx, secret in enumerate(secrets_to_forbid):
        if secret and secret in text:
            raise LifecycleError(
                f"{context}: sensitive secret #{idx + 1} leaked into process output"
            )


def assert_security_headers(headers: Mapping[str, str], *, context: str) -> None:
    """Verify every baseline header from `Void.Security.Headers.default_policy`."""
    normalized = {k.lower(): v for k, v in headers.items()}
    for name, expected in EXPECTED_SECURITY_HEADERS.items():
        actual = normalized.get(name)
        if actual != expected:
            raise LifecycleError(
                f"{context}: security header {name!r} expected {expected!r}, got {actual!r}"
            )


def _connect_host(host: str) -> str:
    """Strip IPv6 URI brackets (`[::1]` -> `::1`) for socket/HTTPConnection calls."""
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def _append_bounded_tail(buf: bytearray, chunk: bytes, limit: int = _PIPE_BUFFER_LIMIT) -> None:
    """Append `chunk` while keeping retained bytes bounded by `limit`."""
    if not chunk:
        return
    buf.extend(chunk)
    overflow = len(buf) - limit
    if overflow > 0:
        del buf[:overflow]


def parse_listen_address(line: str) -> tuple[str, int] | None:
    """Parse `Conduit listens on http://<host>:<port>` and validate port 1..65535."""
    match = _LISTEN_LINE_RE.fullmatch(line.strip())
    if match is None:
        return None
    host = match.group(1)
    port = int(match.group(2))
    if not (1 <= port <= 65535):
        raise LifecycleError(
            f"server reported invalid listen port {port} in line {line.strip()!r}"
        )
    return host, port


def _drain_stream_into(
    stream: IO[bytes],
    chunks: list[bytes],
    lock: threading.Lock,
    limit: int = _PIPE_BUFFER_LIMIT,
) -> None:
    total = 0
    try:
        while True:
            data = stream.read(4096)
            if not data:
                break
            with lock:
                if total < limit:
                    keep = data[: limit - total]
                    chunks.append(keep)
                    total += len(keep)
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _read_nonblocking_available(stream: IO[bytes] | None, *, timeout_s: float = 0.25) -> bytes:
    if stream is None:
        return b""
    fd = stream.fileno()
    buf = bytearray()
    deadline = time.monotonic() + timeout_s
    while len(buf) < _PIPE_BUFFER_LIMIT:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ready, _, _ = select.select([fd], [], [], remaining)
        except (InterruptedError, ValueError, OSError):
            break
        if not ready:
            break
        try:
            chunk = os.read(fd, 4096)
        except (InterruptedError, BlockingIOError):
            continue
        except OSError:
            break
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def wait_for_listen_address(
    proc: subprocess.Popen[bytes],
    *,
    app_name: str,
    timeout_s: float,
    secrets_to_redact: Sequence[str],
    require_loopback: bool = True,
    clock: ClockFn = time.monotonic,
) -> ManagedServer:
    """Wait bounded for `Conduit listens on ...`, failing immediately on early exit."""
    if proc.stdout is None or proc.stderr is None:
        raise RuntimeError("server process must be spawned with stdout/stderr pipes")

    fd = proc.stdout.fileno()
    buf = bytearray()
    scan_pos = 0
    deadline = clock() + timeout_s

    while True:
        while True:
            nl = buf.find(b"\n", scan_pos)
            if nl == -1:
                break
            line = bytes(buf[scan_pos:nl]).decode("utf-8", errors="replace")
            scan_pos = nl + 1
            parsed = parse_listen_address(line)
            if parsed is not None:
                host, port = parsed
                if require_loopback and host not in ("127.0.0.1", "[::1]"):
                    raise LifecycleError(
                        f"expected loopback listen address, got http://{host}:{port}"
                    )
                if proc.poll() is not None:
                    err_bytes = _read_nonblocking_available(proc.stderr)
                    snippet = sanitize_output_excerpt(
                        err_bytes.decode("utf-8", errors="replace"), secrets_to_redact
                    )
                    raise LifecycleError(
                        f"server exited immediately after binding port {port} "
                        f"(rc={proc.returncode} stderr={snippet!r})"
                    )
                lock = threading.Lock()
                stdout_chunks = [bytes(buf)]
                stderr_chunks: list[bytes] = []
                t_out = threading.Thread(
                    target=_drain_stream_into,
                    args=(proc.stdout, stdout_chunks, lock),
                    daemon=True,
                )
                t_err = threading.Thread(
                    target=_drain_stream_into,
                    args=(proc.stderr, stderr_chunks, lock),
                    daemon=True,
                )
                t_out.start()
                t_err.start()
                return ManagedServer(
                    proc=proc,
                    host=host,
                    port=port,
                    app_name=app_name,
                    _stdout_chunks=stdout_chunks,
                    _stderr_chunks=stderr_chunks,
                    _threads=[t_out, t_err],
                    _lock=lock,
                )

        rc = proc.poll()
        if rc is not None:
            trailing_out = _read_nonblocking_available(proc.stdout, timeout_s=0.1)
            buf.extend(trailing_out)
            err_bytes = _read_nonblocking_available(proc.stderr, timeout_s=0.2)
            out_excerpt = sanitize_output_excerpt(
                bytes(buf).decode("utf-8", errors="replace"), secrets_to_redact
            )
            err_excerpt = sanitize_output_excerpt(
                err_bytes.decode("utf-8", errors="replace"), secrets_to_redact
            )
            raise LifecycleError(
                f"server exited early before listening (rc={rc} "
                f"stdout={out_excerpt!r} stderr={err_excerpt!r})"
            )

        remaining = deadline - clock()
        if remaining <= 0:
            err_bytes = _read_nonblocking_available(proc.stderr, timeout_s=0.1)
            out_excerpt = sanitize_output_excerpt(
                bytes(buf).decode("utf-8", errors="replace"), secrets_to_redact
            )
            err_excerpt = sanitize_output_excerpt(
                err_bytes.decode("utf-8", errors="replace"), secrets_to_redact
            )
            raise LifecycleError(
                f"timed out after {timeout_s:.2f}s waiting for listen address "
                f"(stdout={out_excerpt!r} stderr={err_excerpt!r})"
            )

        try:
            ready, _, _ = select.select([fd], [], [], min(0.1, remaining))
        except InterruptedError:
            continue

        if not ready:
            continue

        try:
            chunk = os.read(fd, 4096)
        except (InterruptedError, BlockingIOError):
            continue

        if not chunk:
            trailing = bytes(buf[scan_pos:]).decode("utf-8", errors="replace")
            parsed = parse_listen_address(trailing)
            if parsed is not None:
                # Re-enter loop cleanly by appending newline so single parse path handles it.
                buf.append(ord("\n"))
                continue
            err_bytes = _read_nonblocking_available(proc.stderr, timeout_s=0.2)
            out_excerpt = sanitize_output_excerpt(
                bytes(buf).decode("utf-8", errors="replace"), secrets_to_redact
            )
            err_excerpt = sanitize_output_excerpt(
                err_bytes.decode("utf-8", errors="replace"), secrets_to_redact
            )
            raise LifecycleError(
                f"server closed stdout before listening (rc={proc.poll()} "
                f"stdout={out_excerpt!r} stderr={err_excerpt!r})"
            )
        if scan_pos > 0 and len(buf) + len(chunk) > _PIPE_BUFFER_LIMIT:
            del buf[:scan_pos]
            scan_pos = 0
        _append_bounded_tail(buf, chunk)


def http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: Mapping[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT,
    clock: ClockFn = time.monotonic,
) -> HttpResponse:
    """Issue a bounded HTTP/1.1 request and return status, lowercase headers, and body."""
    deadline = clock() + timeout_s
    req_headers: dict[str, str] = {"Connection": "close"}
    body_bytes: bytes | None = None
    if json_body is not None:
        body_bytes = json.dumps(json_body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
        req_headers["Accept"] = "application/json"
    if headers:
        req_headers.update(headers)

    conn = http.client.HTTPConnection(_connect_host(host), port, timeout=timeout_s)
    try:
        conn.request(method, path, body=body_bytes, headers=req_headers)
        sock = conn.sock
        rem = deadline - clock()
        if rem <= 0:
            raise LifecycleError(f"HTTP {method} {path} timed out before response headers")
        if sock is not None:
            sock.settimeout(rem)
        resp = conn.getresponse()
        chunks: list[bytes] = []
        while True:
            rem = deadline - clock()
            if rem <= 0:
                raise LifecycleError(f"HTTP {method} {path} timed out while reading body")
            if sock is not None and sock.fileno() != -1:
                sock.settimeout(rem)
            chunk = resp.read(8192)
            if not chunk:
                break
            chunks.append(chunk)
        norm_headers = {k.lower(): v for k, v in resp.getheaders()}
        return HttpResponse(status=resp.status, headers=norm_headers, body=b"".join(chunks))
    except (TimeoutError, socket.timeout) as exc:
        raise LifecycleError(f"HTTP {method} {path} timed out after {timeout_s:.2f}s") from exc
    finally:
        try:
            conn.close()
        except OSError:
            pass


def tcp_port_refuses_connection(host: str, port: int, *, timeout_s: float = 1.0) -> bool:
    """Return True iff connecting to `(host, port)` is actively refused."""
    try:
        with socket.create_connection((_connect_host(host), port), timeout=timeout_s):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def wait_for_marker(
    stream: IO[bytes],
    marker: bytes,
    *,
    timeout_s: float,
    proc: subprocess.Popen[bytes] | None = None,
    clock: ClockFn = time.monotonic,
) -> tuple[bool, bytes, bool]:
    """Read unbuffered bytes from `stream` until line equals `marker`, EOF, exit, or timeout."""
    fd = stream.fileno()
    buf = bytearray()
    scan_pos = 0
    deadline = clock() + timeout_s

    while True:
        while True:
            nl = buf.find(b"\n", scan_pos)
            if nl == -1:
                break
            line = bytes(buf[scan_pos:nl]).strip()
            scan_pos = nl + 1
            if line == marker:
                return True, bytes(buf), False

        if proc is not None and proc.poll() is not None:
            trailing = bytes(buf[scan_pos:]).strip()
            if trailing == marker:
                return True, bytes(buf), True
            return False, bytes(buf), True

        remaining = deadline - clock()
        if remaining <= 0:
            return False, bytes(buf), False

        try:
            ready, _, _ = select.select([fd], [], [], min(0.1, remaining))
        except InterruptedError:
            continue
        if not ready:
            continue

        try:
            chunk = os.read(fd, 4096)
        except (InterruptedError, BlockingIOError):
            continue
        if not chunk:
            trailing = bytes(buf[scan_pos:]).strip()
            if trailing == marker:
                return True, bytes(buf), True
            return False, bytes(buf), True
        if scan_pos > 0 and len(buf) + len(chunk) > _PIPE_BUFFER_LIMIT:
            del buf[:scan_pos]
            scan_pos = 0
        _append_bounded_tail(buf, chunk)


@dataclass
class TagsLockHandle:
    _proc: subprocess.Popen[bytes]
    _release_fn: Callable[[], None]

    def is_alive(self) -> bool:
        return self._proc.poll() is None

    def release(self) -> None:
        self._release_fn()


class PgController:
    """Bounded `docker exec ... psql` controller for locks and `pg_stat_activity`."""

    def __init__(
        self,
        *,
        container_id: str,
        user: str,
        database: str,
        probe_app_name: str,
        runner: CommandRunner = run_with_pg._default_runner,
    ) -> None:
        self.container_id = container_id
        self.user = user
        self.database = database
        self.probe_app_name = probe_app_name
        self.runner = runner

    def _psql_cmd(
        self,
        *,
        app_name: str,
        variables: Mapping[str, str] | None = None,
    ) -> list[str]:
        cmd = [
            "docker",
            "exec",
            "-i",
            "-e",
            f"PGAPPNAME={app_name}",
            self.container_id,
            "psql",
            "-h",
            "127.0.0.1",
            "-U",
            self.user,
            "-d",
            self.database,
            "-v",
            "ON_ERROR_STOP=1",
            "-tA",
        ]
        for key, value in (variables or {}).items():
            cmd.extend(["-v", f"{key}={value}"])
        return cmd

    def query_scalar_int(
        self,
        sql: str,
        *,
        variables: Mapping[str, str] | None = None,
        timeout_s: float = DEFAULT_PROBE_TIMEOUT,
    ) -> int:
        cmd = self._psql_cmd(app_name=self.probe_app_name, variables=variables)
        try:
            proc = subprocess.run(
                cmd,
                input=sql + "\n",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise LifecycleError(f"psql probe timed out after {timeout_s:.2f}s") from exc
        if proc.returncode != 0:
            raise LifecycleError(
                f"psql probe failed (rc={proc.returncode}): {proc.stderr.strip()[:200]}"
            )
        raw = proc.stdout.strip()
        try:
            return int(raw)
        except ValueError as exc:
            raise LifecycleError(f"expected integer psql output, got {raw!r}") from exc

    def count_blocked_tags_reads(
        self, server_app_name: str, *, timeout_s: float = DEFAULT_PROBE_TIMEOUT
    ) -> int:
        return self.query_scalar_int(
            """
            SELECT count(*)
            FROM pg_locks l
            JOIN pg_stat_activity a ON a.pid = l.pid
            WHERE a.datname = current_database()
              AND a.application_name = :'server_app'
              AND l.locktype = 'relation'
              AND l.relation = 'tags'::regclass
              AND NOT l.granted;
            """,
            variables={"server_app": server_app_name},
            timeout_s=timeout_s,
        )

    def count_active_tags_queries(
        self, server_app_name: str, *, timeout_s: float = DEFAULT_PROBE_TIMEOUT
    ) -> int:
        return self.query_scalar_int(
            """
            SELECT count(*)
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND application_name = :'server_app'
              AND state <> 'idle'
              AND query ILIKE '%tags%'
              AND pid <> pg_backend_pid();
            """,
            variables={"server_app": server_app_name},
            timeout_s=timeout_s,
        )

    def count_granted_tags_exclusive_lock(
        self, control_app_name: str, *, timeout_s: float = DEFAULT_PROBE_TIMEOUT
    ) -> int:
        return self.query_scalar_int(
            """
            SELECT count(*)
            FROM pg_locks l
            JOIN pg_stat_activity a ON a.pid = l.pid
            WHERE a.datname = current_database()
              AND a.application_name = :'control_app'
              AND l.locktype = 'relation'
              AND l.relation = 'tags'::regclass
              AND l.mode = 'AccessExclusiveLock'
              AND l.granted;
            """,
            variables={"control_app": control_app_name},
            timeout_s=timeout_s,
        )

    def count_app_sessions(
        self, server_app_name: str, *, timeout_s: float = DEFAULT_PROBE_TIMEOUT
    ) -> int:
        return self.query_scalar_int(
            """
            SELECT count(*)
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND application_name = :'server_app'
              AND pid <> pg_backend_pid();
            """,
            variables={"server_app": server_app_name},
            timeout_s=timeout_s,
        )

    def count_app_sessions_by_prefix(
        self, app_prefix: str, *, timeout_s: float = DEFAULT_PROBE_TIMEOUT
    ) -> int:
        return self.query_scalar_int(
            """
            SELECT count(*)
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND left(application_name, length(:'app_prefix')) = :'app_prefix'
              AND pid <> pg_backend_pid();
            """,
            variables={"app_prefix": app_prefix},
            timeout_s=timeout_s,
        )

    @contextmanager
    def hold_tags_exclusive_lock(
        self,
        *,
        control_app_name: str,
        lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT,
        unlock_timeout_s: float = 5.0,
    ) -> Generator[TagsLockHandle]:
        """Hold `LOCK TABLE tags IN ACCESS EXCLUSIVE MODE` in an unbuffered `psql` child."""
        holder = subprocess.Popen(
            self._psql_cmd(app_name=control_app_name),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            unlocked = False
            try:
                if holder.stdin is not None and holder.stdout is not None and holder.poll() is None:
                    holder.stdin.write(b"ROLLBACK;\nSELECT 'LOCK_RELEASED';\n")
                    holder.stdin.flush()
                    unlocked, _, _ = wait_for_marker(
                        holder.stdout,
                        b"LOCK_RELEASED",
                        timeout_s=unlock_timeout_s,
                        proc=holder,
                    )
                    holder.stdin.write(b"\\q\n")
                    holder.stdin.flush()
            except OSError:
                pass
            finally:
                for stream in (holder.stdin, holder.stdout, holder.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                if unlocked:
                    try:
                        holder.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        holder.kill()
                        holder.wait(timeout=5.0)
                else:
                    if holder.poll() is None:
                        holder.terminate()
                        try:
                            holder.wait(timeout=1.5)
                        except subprocess.TimeoutExpired:
                            holder.kill()
                            holder.wait(timeout=5.0)
                    else:
                        try:
                            holder.wait(timeout=5.0)
                        except subprocess.TimeoutExpired:
                            pass

        try:
            if holder.stdin is None or holder.stdout is None:
                raise RuntimeError("control psql child missing stdio pipes")
            holder.stdin.write(
                b"BEGIN;\nLOCK TABLE tags IN ACCESS EXCLUSIVE MODE;\nSELECT 'LOCK_HELD';\n"
            )
            holder.stdin.flush()
            locked, out_bytes, hit_eof = wait_for_marker(
                holder.stdout, b"LOCK_HELD", timeout_s=lock_timeout_s, proc=holder
            )
            if hit_eof:
                err_text = _read_nonblocking_available(holder.stderr).decode(
                    "utf-8", errors="replace"
                )
                raise LifecycleError(
                    f"control psql exited before acquiring tags lock "
                    f"(rc={holder.poll()} stderr={err_text.strip()[:200]!r})"
                )
            if not locked:
                raise LifecycleError(
                    f"timed out after {lock_timeout_s:.2f}s waiting for control tags lock "
                    f"(stdout={out_bytes.decode('utf-8', errors='replace')[:200]!r})"
                )
            yield TagsLockHandle(_proc=holder, _release_fn=release)
        finally:
            release()


def poll_until(
    predicate: Callable[[], bool],
    *,
    timeout_s: float,
    interval_s: float,
    description: str,
    check_alive: Callable[[], None] | None = None,
    clock: ClockFn = time.monotonic,
    sleep_fn: SleepFn = time.sleep,
) -> float:
    """Poll `predicate` with a strict deadline and optional liveness check per tick."""
    started = clock()
    deadline = started + timeout_s
    while True:
        if check_alive is not None:
            check_alive()
        if predicate():
            return max(0.0, clock() - started)
        remaining = deadline - clock()
        if remaining <= 0:
            raise LifecycleError(f"timed out after {timeout_s:.2f}s waiting for {description}")
        sleep_fn(min(interval_s, remaining))


def assert_negative_start(
    cmd: Sequence[str],
    env: Mapping[str, str],
    *,
    label: str,
    timeout_s: float,
    forbidden_secrets: Sequence[str],
    expected_stderr_substring: str | None = None,
) -> None:
    """Verify a negative startup exits non-zero within `timeout_s` with no readiness or secrets."""
    proc = subprocess.Popen(
        list(cmd),
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5.0)
            raise LifecycleError(
                f"{label}: server failed to exit within {timeout_s:.2f}s (forced kill required)"
            ) from None

        if proc.returncode <= 0:
            raise LifecycleError(
                f"{label}: expected positive non-zero exit code, got {proc.returncode}"
            )
        combined = f"{stdout}\n{stderr}"
        if _READINESS_MARKER in combined:
            raise LifecycleError(f"{label}: emitted readiness signal during failed startup")
        assert_no_secrets_leaked(combined, forbidden_secrets, context=label)
        if expected_stderr_substring is not None:
            if expected_stderr_substring.lower() not in stderr.lower():
                excerpt = sanitize_output_excerpt(stderr, forbidden_secrets)
                raise LifecycleError(
                    f"{label}: expected stderr containing {expected_stderr_substring!r}, "
                    f"got {excerpt!r}"
                )
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass


def verify_negative_startups(
    *,
    config: LifecycleConfig,
    identity: RunIdentity,
    pg_host: str,
    pg_port: int,
    pg: PgController,
) -> None:
    """Verify bad port, empty/blank secret, and occupied socket against `flick-main`."""
    base_env = dict(os.environ)
    base_env["STATIC_DIR"] = config.static_dir
    base_env["JWT_SECRET"] = identity.jwt_secret
    base_env["DATABASE_URL"] = build_database_url_with_app_name(
        user=identity.pg_user,
        password=identity.pg_password,
        host=pg_host,
        port=pg_port,
        db=identity.pg_db,
        application_name=identity.server_app_name("neg-config"),
    )

    for bad_port in ("0", "99999", "notaport"):
        env = dict(base_env)
        env["PORT"] = bad_port
        assert_negative_start(
            [config.main_bin],
            env,
            label=f"negative-startup:bad-port({bad_port})",
            timeout_s=config.startup_fail_timeout,
            forbidden_secrets=identity.secrets,
            expected_stderr_substring="configuration:",
        )

    for label_suffix, bad_secret in (("empty", ""), ("blank", "   ")):
        env = dict(base_env)
        env["JWT_SECRET"] = bad_secret
        env["PORT"] = "8000"
        assert_negative_start(
            [config.main_bin],
            env,
            label=f"negative-startup:{label_suffix}-secret",
            timeout_s=config.startup_fail_timeout,
            forbidden_secrets=(identity.pg_password,),
            expected_stderr_substring="configuration:",
        )

    occupied_app = identity.server_app_name("neg-occupied")
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind(("0.0.0.0", 0))
        blocker.listen(1)
        occupied_port = int(blocker.getsockname()[1])

        env = dict(base_env)
        env["PORT"] = str(occupied_port)
        env["DATABASE_URL"] = build_database_url_with_app_name(
            user=identity.pg_user,
            password=identity.pg_password,
            host=pg_host,
            port=pg_port,
            db=identity.pg_db,
            application_name=occupied_app,
        )
        assert_negative_start(
            [config.main_bin],
            env,
            label=f"negative-startup:occupied-socket({occupied_port})",
            timeout_s=config.startup_fail_timeout,
            forbidden_secrets=identity.secrets,
            expected_stderr_substring="cannot serve:",
        )
    finally:
        blocker.close()

    poll_until(
        lambda: pg.count_app_sessions(occupied_app, timeout_s=config.probe_timeout) == 0,
        timeout_s=config.session_drain_timeout,
        interval_s=0.05,
        description=f"occupied-socket failed server sessions ({occupied_app}) to close",
    )


def verify_readiness_and_spa(
    *,
    server: ManagedServer,
    config: LifecycleConfig,
    identity: RunIdentity,
) -> None:
    """Probe `/api/tags` and `/` (built SPA) on the server's actual bound port."""
    watched = [wait_ready.WatchedProcess(pid=server.proc.pid, name="lifecycle-server")]

    def _alive(pid: int) -> bool:
        if pid == server.proc.pid:
            return server.proc.poll() is None
        return wait_ready.is_pid_alive(pid)

    tags_url = f"http://{server.host}:{server.port}/api/tags"
    res = wait_ready.wait_http_ready(
        phase="lifecycle:api-tags",
        url=tags_url,
        watched=watched,
        timeout=config.ready_timeout,
        probe_timeout=config.probe_timeout,
        interval=config.ready_interval,
        pid_alive_fn=_alive,
    )
    if not res.ok:
        raise LifecycleError(wait_ready.format_failure(res))

    tags_resp = http_request(
        server.host, server.port, "GET", "/api/tags", timeout_s=config.http_timeout
    )
    if tags_resp.status != 200:
        raise LifecycleError(f"/api/tags expected 200, got {tags_resp.status}")
    tags_json = tags_resp.json_object()
    if not isinstance(tags_json.get("tags"), list):
        raise LifecycleError(f"/api/tags missing list 'tags': {tags_json!r}")
    assert_security_headers(tags_resp.headers, context="GET /api/tags")

    spa_resp = http_request(server.host, server.port, "GET", "/", timeout_s=config.http_timeout)
    if spa_resp.status != 200:
        raise LifecycleError(f"GET / (SPA) expected 200, got {spa_resp.status}")
    content_type = spa_resp.headers.get("content-type", "").lower()
    if "text/html" not in content_type:
        raise LifecycleError(f"GET / expected text/html content-type, got {content_type!r}")
    spa_html = spa_resp.text()
    if "<html" not in spa_html.lower() or '<div id="app">' not in spa_html:
        raise LifecycleError("GET / response did not contain built Conduit SPA HTML")
    assert_security_headers(spa_resp.headers, context="GET /")
    assert_no_secrets_leaked(
        server.stdout_text() + "\n" + server.stderr_text(),
        identity.secrets,
        context="lifecycle-startup",
    )


def _register_user(
    host: str,
    port: int,
    *,
    username: str,
    email: str,
    password: str,
    timeout_s: float,
) -> str:
    resp = http_request(
        host,
        port,
        "POST",
        "/api/users",
        json_body={"user": {"username": username, "email": email, "password": password}},
        timeout_s=timeout_s,
    )
    if resp.status not in (200, 201):
        raise LifecycleError(
            f"registering {username} failed with status={resp.status}"
        )
    assert_security_headers(resp.headers, context=f"POST /api/users ({username})")
    data = resp.json_object()
    user = data.get("user")
    if not isinstance(user, dict) or not isinstance(user.get("token"), str) or not user["token"]:
        raise LifecycleError(f"registering {username} did not return a JWT token")
    return user["token"]


def verify_concurrent_request_isolation(
    *,
    server: ManagedServer,
    config: LifecycleConfig,
    identity: RunIdentity,
) -> None:
    """Fire overlapping concurrent `GET /api/user` for A, B, guest, and invalid token."""
    suffix = identity.run_id.replace("-", "")[-8:]
    user_a = (f"alice_{suffix}", f"alice_{suffix}@example.test", "alpha-password-123")
    user_b = (f"bob_{suffix}", f"bob_{suffix}@example.test", "beta-password-456")

    token_a = _register_user(
        server.host,
        server.port,
        username=user_a[0],
        email=user_a[1],
        password=user_a[2],
        timeout_s=config.http_timeout,
    )
    token_b = _register_user(
        server.host,
        server.port,
        username=user_b[0],
        email=user_b[1],
        password=user_b[2],
        timeout_s=config.http_timeout,
    )

    # 12 concurrent requests per round: 4x A, 4x B, 2x guest, 2x invalid token.
    cases: list[tuple[str, str | None, int, tuple[str, str] | None]] = (
        [("user-a", token_a, 200, (user_a[0], user_a[1]))] * 4
        + [("user-b", token_b, 200, (user_b[0], user_b[1]))] * 4
        + [("guest", None, 401, None)] * 2
        + [("invalid-token", "invalid.jwt.payload", 401, None)] * 2
    )

    for round_idx in range(config.isolation_rounds):
        barrier = threading.Barrier(len(cases))

        def _worker(
            case: tuple[str, str | None, int, tuple[str, str] | None],
            round_barrier: threading.Barrier = barrier,
            current_round: int = round_idx,
        ) -> None:
            label, token, expected_status, expected_user = case
            req_headers = {"Accept": "application/json"}
            if token is not None:
                req_headers["Authorization"] = f"Token {token}"
            try:
                round_barrier.wait(timeout=config.http_timeout)
            except threading.BrokenBarrierError as exc:
                raise LifecycleError(
                    f"isolation round={current_round} case={label}: barrier wait failed"
                ) from exc
            resp = http_request(
                server.host,
                server.port,
                "GET",
                "/api/user",
                headers=req_headers,
                timeout_s=config.http_timeout,
            )
            ctx = f"isolation round={current_round} case={label}"
            if resp.status != expected_status:
                raise LifecycleError(
                    f"{ctx}: expected status {expected_status}, got {resp.status}"
                )
            assert_security_headers(resp.headers, context=ctx)
            if expected_user is not None:
                body = resp.json_object()
                actual_user = body.get("user")
                if not isinstance(actual_user, dict):
                    raise LifecycleError(f"{ctx}: missing user object in 200 response")
                if (
                    actual_user.get("username") != expected_user[0]
                    or actual_user.get("email") != expected_user[1]
                ):
                    raise LifecycleError(
                        f"{ctx}: identity mismatch! expected {expected_user!r}, "
                        f"got ({actual_user.get('username')!r}, {actual_user.get('email')!r})"
                    )

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(cases)) as pool:
            futures = [pool.submit(_worker, case) for case in cases]
            for fut in futures:
                try:
                    fut.result(timeout=config.http_timeout + 5.0)
                except concurrent.futures.TimeoutError as exc:
                    raise LifecycleError(
                        f"isolation round={round_idx}: concurrent request future timed out"
                    ) from exc

        if server.proc.poll() is not None:
            raise LifecycleError(
                f"server exited unexpectedly during isolation round {round_idx} "
                f"(rc={server.proc.returncode})"
            )


def verify_pg_cancellation_and_recovery(
    *,
    server: ManagedServer,
    pg: PgController,
    config: LifecycleConfig,
    identity: RunIdentity,
) -> None:
    """Lock `tags`, observe server's blocked read in `pg_locks`, abort HTTP, verify recovery."""
    control_app = f"{identity.control_app_name}-cancel"

    def _assert_server_alive() -> None:
        if server.proc.poll() is not None:
            raise LifecycleError(
                f"server exited early during cancellation check (rc={server.proc.returncode})"
            )

    with pg.hold_tags_exclusive_lock(
        control_app_name=control_app, lock_timeout_s=config.lock_timeout
    ) as lock_handle:

        def _assert_both_alive() -> None:
            _assert_server_alive()
            if not lock_handle.is_alive():
                raise LifecycleError("control psql exited while tags lock should be held")

        sock = socket.create_connection(
            (_connect_host(server.host), server.port), timeout=config.http_timeout
        )
        try:
            raw_req = (
                f"GET /api/tags HTTP/1.1\r\n"
                f"Host: {server.host}:{server.port}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(raw_req)

            poll_until(
                lambda: pg.count_blocked_tags_reads(
                    server.app_name, timeout_s=config.probe_timeout
                )
                >= 1,
                timeout_s=config.lock_timeout,
                interval_s=0.05,
                description=f"blocked tags read for {server.app_name} in pg_locks",
                check_alive=_assert_both_alive,
            )

            # Confirm the HTTP request is still blocked (no premature response bytes).
            readable, _, _ = select.select([sock], [], [], 0.0)
            if readable:
                peek = sock.recv(256)
                raise LifecycleError(
                    f"expected blocked HTTP request, got early response bytes: {peek[:120]!r}"
                )
        finally:
            # Abort the HTTP client connection while the ACCESS EXCLUSIVE lock is still held.
            sock.close()

        # While the control connection STILL holds the lock, assert our server's blocked
        # read disappears from `pg_locks` and `pg_stat_activity`.
        poll_until(
            lambda: (
                pg.count_blocked_tags_reads(server.app_name, timeout_s=config.probe_timeout) == 0
                and pg.count_active_tags_queries(server.app_name, timeout_s=config.probe_timeout)
                == 0
            ),
            timeout_s=config.cancel_timeout,
            interval_s=0.05,
            description=f"cancelled tags read for {server.app_name} to disappear while lock held",
            check_alive=_assert_both_alive,
        )

        # Prove the control connection STILL held the lock when the server read disappeared.
        if (
            pg.count_granted_tags_exclusive_lock(control_app, timeout_s=config.probe_timeout)
            < 1
        ):
            raise LifecycleError(
                "control connection no longer held ACCESS EXCLUSIVE lock on tags after cancel"
            )

        lock_handle.release()

    # Recovery check: a fresh GET /api/tags succeeds after unlock.
    _assert_server_alive()
    recovery = http_request(
        server.host, server.port, "GET", "/api/tags", timeout_s=config.http_timeout
    )
    if recovery.status != 200:
        raise LifecycleError(f"post-cancel recovery /api/tags expected 200, got {recovery.status}")
    tags_json = recovery.json_object()
    if not isinstance(tags_json.get("tags"), list):
        raise LifecycleError(f"post-cancel recovery /api/tags invalid body: {tags_json!r}")
    assert_security_headers(recovery.headers, context="post-cancel GET /api/tags")


def verify_graceful_shutdown(
    *,
    server: ManagedServer,
    pg: PgController,
    config: LifecycleConfig,
    identity: RunIdentity,
) -> None:
    """Verify deterministic graceful `SIGTERM` drain, clean exit, closed port, and zero PG sessions."""
    grace_s = config.graceful_shutdown_ms / 1000.0
    control_app = f"{identity.control_app_name}-shutdown"
    request_timeout = max(config.http_timeout, grace_s + config.shutdown_slack + 5.0)
    outcome: dict[str, Any] = {}

    def _in_flight_request() -> None:
        try:
            outcome["response"] = http_request(
                server.host,
                server.port,
                "GET",
                "/api/tags",
                timeout_s=request_timeout,
            )
        except BaseException as exc:
            outcome["error"] = exc

    def _assert_server_alive() -> None:
        if server.proc.poll() is not None:
            raise LifecycleError(
                f"server exited early during graceful shutdown setup (rc={server.proc.returncode})"
            )

    with pg.hold_tags_exclusive_lock(
        control_app_name=control_app, lock_timeout_s=config.lock_timeout
    ) as lock_handle:

        def _assert_both_alive() -> None:
            _assert_server_alive()
            if not lock_handle.is_alive():
                raise LifecycleError("control psql exited while shutdown lock should be held")

        req_thread = threading.Thread(target=_in_flight_request, daemon=True)
        req_thread.start()

        poll_until(
            lambda: pg.count_blocked_tags_reads(
                server.app_name, timeout_s=config.probe_timeout
            )
            >= 1,
            timeout_s=config.lock_timeout,
            interval_s=0.05,
            description=f"admitted request for {server.app_name} to block on tags",
            check_alive=_assert_both_alive,
        )

        sigterm_sent_at = time.monotonic()
        server.proc.send_signal(signal.SIGTERM)

        # Wait deterministically until Go's `http.Server.Shutdown` closes the listening
        # socket (bounded to a small fraction of the grace period) while verifying the
        # server stays alive and the admitted request remains blocked on `tags`.
        listener_close_wait = min(1.5, max(0.2, grace_s * 0.35))
        poll_until(
            lambda: tcp_port_refuses_connection(server.host, server.port, timeout_s=0.25),
            timeout_s=listener_close_wait,
            interval_s=0.03,
            description=f"server listener on port {server.port} to close after SIGTERM",
            check_alive=_assert_both_alive,
        )
        if server.proc.poll() is not None:
            raise LifecycleError(
                f"server terminated before admitted request completed (rc={server.proc.returncode})"
            )
        if pg.count_blocked_tags_reads(server.app_name, timeout_s=config.probe_timeout) < 1:
            raise LifecycleError(
                "admitted request was prematurely aborted before tags lock was released"
            )

        # Release the lock well inside the configured grace period so the admitted
        # bounded request completes before resources close.
        lock_handle.release()

    req_thread.join(timeout=grace_s + config.shutdown_slack)
    if req_thread.is_alive():
        raise LifecycleError("admitted request thread did not finish within grace period")
    if "error" in outcome:
        raise LifecycleError(
            f"admitted in-flight request failed during graceful shutdown: {outcome['error']!r}"
        )
    resp: HttpResponse = outcome["response"]
    if resp.status != 200:
        raise LifecycleError(
            f"admitted in-flight GET /api/tags expected 200 during graceful shutdown, got {resp.status}"
        )
    tags_json = resp.json_object()
    if not isinstance(tags_json.get("tags"), list):
        raise LifecycleError(f"admitted request returned invalid JSON: {tags_json!r}")
    assert_security_headers(resp.headers, context="graceful-shutdown admitted GET /api/tags")

    # Wait for clean process exit strictly bounded by configured grace period + slack.
    # Timeout or forced kill MUST FAIL the test!
    exit_deadline = sigterm_sent_at + grace_s + config.shutdown_slack
    remaining_exit_wait = exit_deadline - time.monotonic()
    if remaining_exit_wait <= 0:
        if server.proc.poll() is None:
            raise LifecycleError(
                f"server did not exit gracefully within grace period "
                f"({grace_s:.2f}s + {config.shutdown_slack:.2f}s slack)"
            )
        exit_code = server.proc.returncode
    else:
        try:
            exit_code = server.proc.wait(timeout=remaining_exit_wait)
        except subprocess.TimeoutExpired:
            raise LifecycleError(
                f"server did not exit gracefully within grace period "
                f"({grace_s:.2f}s + {config.shutdown_slack:.2f}s slack)"
            ) from None
        if time.monotonic() > exit_deadline:
            raise LifecycleError(
                f"server exceeded graceful shutdown deadline "
                f"({grace_s:.2f}s + {config.shutdown_slack:.2f}s slack)"
            )

    server.join_output_readers(timeout_s=2.0)
    stderr_text = server.stderr_text()
    stdout_text = server.stdout_text()
    assert_no_secrets_leaked(
        stdout_text + "\n" + stderr_text, identity.secrets, context="graceful-shutdown"
    )
    if exit_code != EXPECTED_SIGTERM_EXIT_CODE:
        excerpt = sanitize_output_excerpt(stderr_text, identity.secrets)
        raise LifecycleError(
            f"expected clean SIGTERM exit code {EXPECTED_SIGTERM_EXIT_CODE}, "
            f"got {exit_code} (stderr={excerpt!r})"
        )
    if stderr_text.strip():
        excerpt = sanitize_output_excerpt(stderr_text, identity.secrets)
        raise LifecycleError(
            f"expected clean stderr on graceful shutdown, got: {excerpt!r}"
        )

    # Pre-teardown assertions (ALL THREE run BEFORE PostgreSQL container teardown!):
    # 1. Process has exited cleanly (no forced kill).
    if server.proc.poll() != EXPECTED_SIGTERM_EXIT_CODE:
        raise LifecycleError(f"expected exited server rc={EXPECTED_SIGTERM_EXIT_CODE}")

    # 2. Bound TCP port is closed.
    if not tcp_port_refuses_connection(server.host, server.port, timeout_s=1.0):
        raise LifecycleError(
            f"bound TCP port {server.host}:{server.port} still accepts connections after exit"
        )

    # 3. Zero remaining application sessions in pg_stat_activity (BEFORE container teardown).
    poll_until(
        lambda: pg.count_app_sessions_by_prefix(
            identity.app_name_prefix, timeout_s=config.probe_timeout
        )
        == 0,
        timeout_s=config.session_drain_timeout,
        interval_s=0.05,
        description=(
            f"zero remaining pg_stat_activity sessions for prefix {identity.app_name_prefix!r}"
        ),
    )


def run_single_lifecycle_verification(
    config: LifecycleConfig,
    *,
    identity: RunIdentity | None = None,
    runner: CommandRunner = run_with_pg._default_runner,
    stderr: TextIO = sys.stderr,
) -> dict[str, Any]:
    """Execute one complete isolated Go server lifecycle verification run."""
    _validate_config(config)
    run_id = identity or generate_run_identity()

    docker_run_started = False
    container_id: str | None = None
    tracked_procs: list[tuple[subprocess.Popen[Any], bool]] = []

    on_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigint: Any = None
    prev_sigterm: Any = None

    def _handle_signal(signum: int, _frame: Any) -> None:
        raise _SignalTermination(signum)

    if on_main_thread:
        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        docker_run_cmd = [
            "docker",
            "run",
            "--detach",
            "--rm",
            "--name",
            run_id.container_name,
            "--env",
            f"POSTGRES_USER={run_id.pg_user}",
            "--env",
            f"POSTGRES_PASSWORD={run_id.pg_password}",
            "--env",
            f"POSTGRES_DB={run_id.pg_db}",
            "--publish",
            "127.0.0.1:0:5432",
            config.postgres_image,
        ]
        docker_run_started = True
        run_proc = runner(
            docker_run_cmd,
            max(config.ready_timeout, run_with_pg.DOCKER_RUN_MIN_TIMEOUT),
        )
        if run_proc.returncode != 0:
            detail = sanitize_output_excerpt(run_proc.stderr, run_id.secrets)
            raise LifecycleError(
                f"docker run failed for {run_id.container_name} "
                f"(rc={run_proc.returncode} detail={detail!r})"
            )

        container_id = run_with_pg.parse_container_id(run_proc.stdout)

        port_proc = runner(
            ["docker", "port", container_id, "5432/tcp"],
            run_with_pg.DOCKER_PORT_TIMEOUT,
        )
        if port_proc.returncode != 0:
            detail = sanitize_output_excerpt(port_proc.stderr, run_id.secrets)
            raise LifecycleError(
                f"docker port failed for {container_id} "
                f"(rc={port_proc.returncode} detail={detail!r})"
            )
        pg_host, pg_port = run_with_pg._parse_docker_host_port(
            port_proc.stdout, require_loopback=True
        )

        pg_ready = wait_ready.wait_pg_ready(
            phase="lifecycle:postgres",
            container=container_id,
            user=run_id.pg_user,
            database=run_id.pg_db,
            timeout=config.ready_timeout,
            probe_timeout=config.probe_timeout,
            interval=config.ready_interval,
            runner=runner,
        )
        if not pg_ready.ok:
            raise LifecycleError(wait_ready.format_failure(pg_ready))

        pg = PgController(
            container_id=container_id,
            user=run_id.pg_user,
            database=run_id.pg_db,
            probe_app_name=run_id.probe_app_name,
            runner=runner,
        )

        # 1. Negative startup checks against production `flick-main`.
        verify_negative_startups(
            config=config,
            identity=run_id,
            pg_host=pg_host,
            pg_port=pg_port,
            pg=pg,
        )

        # 2. Launch `flick-lifecycle` with OS-assigned port 0 via ServeOptions & explicit grace.
        server_app = run_id.server_app_name("main")
        lifecycle_env = dict(os.environ)
        lifecycle_env.pop("PORT", None)
        lifecycle_env["DATABASE_URL"] = build_database_url_with_app_name(
            user=run_id.pg_user,
            password=run_id.pg_password,
            host=pg_host,
            port=pg_port,
            db=run_id.pg_db,
            application_name=server_app,
        )
        lifecycle_env["JWT_SECRET"] = run_id.jwt_secret
        lifecycle_env["STATIC_DIR"] = config.static_dir
        lifecycle_env["GRACEFUL_SHUTDOWN_MS"] = str(config.graceful_shutdown_ms)

        server_proc = subprocess.Popen(
            [config.lifecycle_bin],
            env=lifecycle_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        tracked_procs.append((server_proc, False))

        server = wait_for_listen_address(
            server_proc,
            app_name=server_app,
            timeout_s=config.ready_timeout,
            secrets_to_redact=run_id.secrets,
            require_loopback=True,
        )

        # 3. Probe `/api/tags` on actual bound port and `/` for built SPA.
        verify_readiness_and_spa(server=server, config=config, identity=run_id)

        # 4. Overlapping concurrent `GET /api/user` isolation + security headers on 200 & 401.
        verify_concurrent_request_isolation(server=server, config=config, identity=run_id)

        # 5. Observable PostgreSQL cancellation & recovery.
        verify_pg_cancellation_and_recovery(
            server=server, pg=pg, config=config, identity=run_id
        )

        # 6. Deterministic graceful shutdown + pre-teardown verification.
        verify_graceful_shutdown(server=server, pg=pg, config=config, identity=run_id)

        return {
            "ok": True,
            "run_id": run_id.run_id,
            "container_name": run_id.container_name,
            "container_id": container_id,
            "pg_db": run_id.pg_db,
            "pg_port": pg_port,
            "http_port": server.port,
            "app_name_prefix": run_id.app_name_prefix,
            "graceful_shutdown_ms": config.graceful_shutdown_ms,
        }

    except _SignalTermination as exc:
        print(f"lifecycle verifier interrupted by signal {exc.signum}", file=stderr)
        raise

    finally:
        if on_main_thread:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if tracked_procs:
                run_with_pg._stop_process_list(tracked_procs)
            cleanup_target = container_id or (run_id.container_name if docker_run_started else None)
            if cleanup_target is not None:
                run_with_pg._cleanup_container(cleanup_target, runner)
        finally:
            if on_main_thread:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)


def assert_disjoint_concurrent_summaries(summaries: Sequence[Mapping[str, Any]]) -> None:
    """Assert every concurrent run used strictly disjoint resources."""
    n = len(summaries)
    if n < 2:
        raise LifecycleError(f"expected at least 2 concurrent summaries, got {n}")
    for key in (
        "run_id",
        "container_name",
        "container_id",
        "pg_db",
        "pg_port",
        "http_port",
        "app_name_prefix",
    ):
        values = [s.get(key) for s in summaries]
        if any(v is None for v in values):
            raise LifecycleError(f"concurrent summary missing required field {key!r}")
        if len(set(values)) != n:
            raise LifecycleError(
                f"concurrent runs collided on {key!r}: {values!r}"
            )


def _assert_no_leaked_containers(
    container_ids: Sequence[str],
    container_names: Sequence[str],
    *,
    runner: CommandRunner = run_with_pg._default_runner,
) -> None:
    proc = runner(
        ["docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.Names}}"],
        run_with_pg.DOCKER_CLEANUP_TIMEOUT,
    )
    if proc.returncode != 0:
        raise LifecycleError(
            f"docker ps failed while checking for leaked containers (rc={proc.returncode})"
        )
    wanted_ids = set(container_ids)
    wanted_names = set(container_names)
    leaked: list[str] = []
    for raw_line in proc.stdout.splitlines():
        parts = raw_line.strip().split()
        if len(parts) < 2:
            continue
        cid, cname = parts[0], parts[1]
        if cid in wanted_ids or cname in wanted_names:
            leaked.append(f"{cname} ({cid[:12]})")
    if leaked:
        raise LifecycleError(f"leaked Docker container(s) remain after run: {', '.join(leaked)}")


def run_concurrent_verifications(
    config: LifecycleConfig,
    *,
    count: int,
    script_path: Path | None = None,
    runner: CommandRunner = run_with_pg._default_runner,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
    emit_human_summary: bool = True,
) -> list[dict[str, Any]]:
    """Run `count` independent lifecycle verifications simultaneously and verify isolation."""
    _validate_config(config)
    if isinstance(count, bool) or not isinstance(count, int) or count < 2:
        raise ValueError("count must be an integer >= 2")

    target_script = str(script_path or Path(__file__).resolve())
    child_cmd = [
        sys.executable,
        target_script,
        "--concurrent-runs",
        "1",
        "--json-summary",
        "--postgres-image",
        config.postgres_image,
        "--main-bin",
        config.main_bin,
        "--lifecycle-bin",
        config.lifecycle_bin,
        "--static-dir",
        config.static_dir,
        "--graceful-shutdown-ms",
        str(config.graceful_shutdown_ms),
        "--ready-timeout",
        str(config.ready_timeout),
        "--probe-timeout",
        str(config.probe_timeout),
        "--isolation-rounds",
        str(config.isolation_rounds),
    ]

    overall_timeout = max(120.0, config.ready_timeout * 4.0)
    procs: list[subprocess.Popen[str]] = []
    try:
        for _ in range(count):
            procs.append(
                subprocess.Popen(
                    child_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )

        deadline = time.monotonic() + overall_timeout
        outputs: list[tuple[int, str, str]] = []
        for idx, proc in enumerate(procs):
            remaining = max(0.1, deadline - time.monotonic())
            try:
                out, err = proc.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                raise LifecycleError(
                    f"concurrent run #{idx + 1} timed out after {overall_timeout:.1f}s"
                ) from None
            outputs.append((proc.returncode, out, err))

        summaries: list[dict[str, Any]] = []
        failures: list[str] = []
        for idx, (rc, out, err) in enumerate(outputs):
            if rc != 0:
                failures.append(
                    f"run #{idx + 1} failed (rc={rc}): {err.strip() or out.strip()}"
                )
                continue
            lines = [line.strip() for line in out.splitlines() if line.strip()]
            if not lines:
                failures.append(f"run #{idx + 1} produced empty JSON summary")
                continue
            try:
                parsed = json.loads(lines[-1])
            except json.JSONDecodeError as exc:
                failures.append(f"run #{idx + 1} invalid JSON summary: {exc}")
                continue
            summaries.append(parsed)

        if failures:
            raise LifecycleError("; ".join(failures))

        assert_disjoint_concurrent_summaries(summaries)
        _assert_no_leaked_containers(
            [str(s["container_id"]) for s in summaries],
            [str(s["container_name"]) for s in summaries],
            runner=runner,
        )
        if emit_human_summary:
            print(
                f"PASS: {count} concurrent Go lifecycle runs succeeded with disjoint "
                f"containers, PG ports {[s['pg_port'] for s in summaries]}, and "
                f"HTTP ports {[s['http_port'] for s in summaries]}",
                file=stdout,
            )
        return summaries
    finally:
        run_with_pg._stop_process_list([(p, False) for p in procs])


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify Conduit Go server startup, request isolation, cancellation, and shutdown.",
    )
    parser.add_argument(
        "--postgres-image",
        default=None,
        help="PostgreSQL Docker image reference (defaults to POSTGRES_IMAGE env var).",
    )
    parser.add_argument(
        "--main-bin",
        default=DEFAULT_MAIN_BIN,
        help=f"Production Conduit server binary (default: {DEFAULT_MAIN_BIN}).",
    )
    parser.add_argument(
        "--lifecycle-bin",
        default=DEFAULT_LIFECYCLE_BIN,
        help=f"Lifecycle Conduit server binary with port=0 & grace period (default: {DEFAULT_LIFECYCLE_BIN}).",
    )
    parser.add_argument(
        "--static-dir",
        default=DEFAULT_STATIC_DIR,
        help=f"Built SPA directory for STATIC_DIR (default: {DEFAULT_STATIC_DIR}).",
    )
    parser.add_argument(
        "--graceful-shutdown-ms",
        type=int,
        default=DEFAULT_GRACEFUL_SHUTDOWN_MS,
        help=f"Graceful shutdown timeout in ms (default: {DEFAULT_GRACEFUL_SHUTDOWN_MS}).",
    )
    parser.add_argument(
        "--ready-timeout",
        type=float,
        default=DEFAULT_READY_TIMEOUT,
        help=f"Readiness timeout in seconds (default: {DEFAULT_READY_TIMEOUT}).",
    )
    parser.add_argument(
        "--probe-timeout",
        type=float,
        default=DEFAULT_PROBE_TIMEOUT,
        help=f"Per-probe timeout in seconds (default: {DEFAULT_PROBE_TIMEOUT}).",
    )
    parser.add_argument(
        "--isolation-rounds",
        type=int,
        default=DEFAULT_ISOLATION_ROUNDS,
        help=f"Overlapping GET /api/user rounds (default: {DEFAULT_ISOLATION_ROUNDS}).",
    )
    parser.add_argument(
        "--concurrent-runs",
        type=int,
        default=1,
        help="Number of independent concurrent runs to execute in parallel (default: 1).",
    )
    parser.add_argument(
        "--json-summary",
        action="store_true",
        help="Print machine-readable JSON summary line on stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    postgres_image = args.postgres_image or os.environ.get("POSTGRES_IMAGE", "")
    if not postgres_image.strip():
        print(
            "lifecycle verifier configuration error: --postgres-image or POSTGRES_IMAGE is required",
            file=sys.stderr,
        )
        return 2

    try:
        config = LifecycleConfig(
            postgres_image=postgres_image,
            main_bin=args.main_bin,
            lifecycle_bin=args.lifecycle_bin,
            static_dir=args.static_dir,
            graceful_shutdown_ms=args.graceful_shutdown_ms,
            ready_timeout=args.ready_timeout,
            probe_timeout=args.probe_timeout,
            isolation_rounds=args.isolation_rounds,
        )
        _validate_config(config)
        if args.concurrent_runs < 1:
            raise ValueError("--concurrent-runs must be >= 1")
    except ValueError as exc:
        print(f"lifecycle verifier configuration error: {exc}", file=sys.stderr)
        return 2

    try:
        if args.concurrent_runs > 1:
            summaries = run_concurrent_verifications(
                config,
                count=args.concurrent_runs,
                emit_human_summary=not args.json_summary,
            )
            if args.json_summary:
                print(json.dumps(summaries))
            return 0

        summary = run_single_lifecycle_verification(config)
        if args.json_summary:
            print(json.dumps(summary))
        else:
            print(
                f"PASS: Go server lifecycle verified "
                f"(container={summary['container_name']} pg_port={summary['pg_port']} "
                f"http_port={summary['http_port']} grace_ms={summary['graceful_shutdown_ms']})"
            )
        return 0
    except _SignalTermination as exc:
        return 128 + exc.signum
    except LifecycleError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
