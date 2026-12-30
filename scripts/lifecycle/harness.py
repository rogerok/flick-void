#!/usr/bin/env python3
"""App-agnostic Go + PostgreSQL server lifecycle verification primitives.

Shared between first-party Go+PostgreSQL verifiers (such as
`scripts/conduit/verify_go_lifecycle.py` and `scripts/shopping/verify_shopping.py`)
with zero third-party Python dependencies:
- Isolated per-run Docker/PostgreSQL identities and disposable PostgreSQL 17
  container lifecycle (`disposable_postgres`).
- Negative startup assertions (bad `PORT`, empty/blank `JWT_SECRET`, occupied
  TCP socket) without readiness output or secret leaks.
- Ephemeral port-0 server startup parsing (`wait_for_listen_address`) and
  bounded HTTP readiness checks (`wait_http_ready`).
- `Void.Security.Headers.default_policy` response header assertions.
- Parameterized `PgController` for `ACCESS EXCLUSIVE` table locking, `pg_locks`
  observation, and `pg_stat_activity` session counting.
- Observable client-abort cancellation & recovery (`verify_pg_cancellation_and_recovery`).
- Deterministic graceful `SIGTERM` drain (`verify_graceful_shutdown`) and clean
  restart-with-persisted-data shutdown (`stop_server_gracefully`) asserting clean
  exit `143`, closed TCP port, and zero `pg_stat_activity` sessions BEFORE
  container teardown.
- Concurrent multi-run disjointness and leaked-container assertions.
"""

from __future__ import annotations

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
from typing import Any, IO

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
_CONDUIT_DIR = _SCRIPTS_DIR / "conduit"
if str(_CONDUIT_DIR) not in sys.path:
    sys.path.insert(0, str(_CONDUIT_DIR))

import run_with_pg  # noqa: E402
import wait_ready  # noqa: E402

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

_TOKEN_HEX_RE = re.compile(r"^[0-9a-f]{8,32}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SQL_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_HOST_PORT_RE = re.compile(r"http://(127\.0\.0\.1|0\.0\.0\.0|\[::1\]):(\d+)$")
_PIPE_BUFFER_LIMIT = 64 * 1024

CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]
ClockFn = Callable[[], float]
SleepFn = Callable[[float], None]
ResponseValidator = Callable[["HttpResponse"], None]


class LifecycleError(AssertionError):
    """Raised when any lifecycle verification assertion fails."""


class SignalTermination(BaseException):
    """Raised when the verifier itself receives SIGINT/SIGTERM."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"terminated by signal {signum}")
        self.signum = signum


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

    def json_value(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LifecycleError(f"expected valid JSON body, got error: {exc}") from exc

    def json_object(self) -> dict[str, Any]:
        parsed = self.json_value()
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


@dataclass
class TableLockHandle:
    _proc: subprocess.Popen[bytes]
    _release_fn: Callable[[], None]

    def is_alive(self) -> bool:
        return self._proc.poll() is None

    def release(self) -> None:
        self._release_fn()


@dataclass(frozen=True)
class PostgresInstance:
    container_name: str
    container_id: str
    host: str
    port: int
    pg: PgController


def validate_positive_float(value: float, label: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be a finite number > 0")
    return value


def validate_non_negative_float(value: float, label: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be a finite number >= 0")
    return value


def validate_graceful_shutdown_ms(value: int) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not (MIN_GRACEFUL_SHUTDOWN_MS <= value <= MAX_GRACEFUL_SHUTDOWN_MS)
    ):
        raise ValueError(
            f"graceful_shutdown_ms must be an integer between "
            f"{MIN_GRACEFUL_SHUTDOWN_MS} and {MAX_GRACEFUL_SHUTDOWN_MS}"
        )
    return value


def validate_sql_identifier(name: str, label: str = "table_name") -> str:
    if not _SQL_IDENT_RE.fullmatch(name):
        raise ValueError(f"{label} must be a lowercase SQL identifier, got {name!r}")
    return name


def generate_run_identity(
    *,
    container_mode: str = "lifecycle",
    container_prefix: str = "void-conduit",
    app_prefix: str = "void-lifecycle",
    pid: int | None = None,
    token_hex: str | None = None,
    pg_password: str | None = None,
    jwt_secret: str | None = None,
) -> RunIdentity:
    """Create globally unique per-run Docker, PostgreSQL, and app identities."""
    if not _SLUG_RE.fullmatch(container_mode):
        raise ValueError("container_mode must match ^[a-z0-9][a-z0-9-]{0,31}$")
    if not _SLUG_RE.fullmatch(container_prefix):
        raise ValueError("container_prefix must match ^[a-z0-9][a-z0-9-]{0,31}$")
    if not _SLUG_RE.fullmatch(app_prefix):
        raise ValueError("app_prefix must match ^[a-z0-9][a-z0-9-]{0,31}$")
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
    container_name = f"{container_prefix}-{container_mode}-{run_id}"
    return RunIdentity(
        run_id=run_id,
        container_name=container_name,
        pg_user=f"void_u_{token}",
        pg_password=pw,
        pg_db=f"void_db_{token}",
        jwt_secret=jwt,
        app_name_prefix=f"{app_prefix}-{run_id}",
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


def connect_host(host: str) -> str:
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


def parse_listen_address(line: str, *, listen_prefix: str) -> tuple[str, int] | None:
    """Parse `<listen_prefix>http://<host>:<port>` and validate port 1..65535."""
    stripped = line.strip()
    if not stripped.startswith(listen_prefix):
        return None
    remainder = stripped[len(listen_prefix) :]
    match = _HOST_PORT_RE.fullmatch(remainder)
    if match is None:
        return None
    host = match.group(1)
    port = int(match.group(2))
    if not (1 <= port <= 65535):
        raise LifecycleError(
            f"server reported invalid listen port {port} in line {stripped!r}"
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
    listen_prefix: str,
    require_loopback: bool = True,
    clock: ClockFn = time.monotonic,
) -> ManagedServer:
    """Wait bounded for `<listen_prefix>http://<host>:<port>`, failing on early exit."""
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
            parsed = parse_listen_address(line, listen_prefix=listen_prefix)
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
            parsed = parse_listen_address(trailing, listen_prefix=listen_prefix)
            if parsed is not None:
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
    raw_body: bytes | None = None,
    timeout_s: float = DEFAULT_HTTP_TIMEOUT,
    clock: ClockFn = time.monotonic,
) -> HttpResponse:
    """Issue a bounded HTTP/1.1 request and return status, lowercase headers, and body."""
    if json_body is not None and raw_body is not None:
        raise ValueError("pass either json_body or raw_body, not both")
    deadline = clock() + timeout_s
    req_headers: dict[str, str] = {"Connection": "close"}
    body_bytes: bytes | None = raw_body
    if json_body is not None:
        body_bytes = json.dumps(json_body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
        req_headers["Accept"] = "application/json"
    if headers:
        req_headers.update(headers)

    conn = http.client.HTTPConnection(connect_host(host), port, timeout=timeout_s)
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
        with socket.create_connection((connect_host(host), port), timeout=timeout_s):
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


class PgController:
    """Bounded `docker exec ... psql` controller for table locks and `pg_stat_activity`."""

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

    def count_blocked_table_reads(
        self,
        server_app_name: str,
        *,
        table_name: str,
        timeout_s: float = DEFAULT_PROBE_TIMEOUT,
    ) -> int:
        table = validate_sql_identifier(table_name)
        return self.query_scalar_int(
            f"""
            SELECT count(*)
            FROM pg_locks l
            JOIN pg_stat_activity a ON a.pid = l.pid
            WHERE a.datname = current_database()
              AND a.application_name = :'server_app'
              AND l.locktype = 'relation'
              AND l.relation = '{table}'::regclass
              AND NOT l.granted;
            """,
            variables={"server_app": server_app_name},
            timeout_s=timeout_s,
        )

    def count_active_table_queries(
        self,
        server_app_name: str,
        *,
        table_name: str,
        timeout_s: float = DEFAULT_PROBE_TIMEOUT,
    ) -> int:
        table = validate_sql_identifier(table_name)
        return self.query_scalar_int(
            f"""
            SELECT count(*)
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND application_name = :'server_app'
              AND state <> 'idle'
              AND query ILIKE '%{table}%'
              AND pid <> pg_backend_pid();
            """,
            variables={"server_app": server_app_name},
            timeout_s=timeout_s,
        )

    def count_granted_table_exclusive_lock(
        self,
        control_app_name: str,
        *,
        table_name: str,
        timeout_s: float = DEFAULT_PROBE_TIMEOUT,
    ) -> int:
        table = validate_sql_identifier(table_name)
        return self.query_scalar_int(
            f"""
            SELECT count(*)
            FROM pg_locks l
            JOIN pg_stat_activity a ON a.pid = l.pid
            WHERE a.datname = current_database()
              AND a.application_name = :'control_app'
              AND l.locktype = 'relation'
              AND l.relation = '{table}'::regclass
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
    def hold_table_exclusive_lock(
        self,
        *,
        table_name: str,
        control_app_name: str,
        lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT,
        unlock_timeout_s: float = 5.0,
    ) -> Generator[TableLockHandle]:
        """Hold `LOCK TABLE <table_name> IN ACCESS EXCLUSIVE MODE` in an unbuffered `psql` child."""
        table = validate_sql_identifier(table_name)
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
            lock_sql = (
                f"BEGIN;\nLOCK TABLE {table} IN ACCESS EXCLUSIVE MODE;\n"
                "SELECT 'LOCK_HELD';\n"
            ).encode("ascii")
            holder.stdin.write(lock_sql)
            holder.stdin.flush()
            locked, out_bytes, hit_eof = wait_for_marker(
                holder.stdout, b"LOCK_HELD", timeout_s=lock_timeout_s, proc=holder
            )
            if hit_eof:
                err_text = _read_nonblocking_available(holder.stderr).decode(
                    "utf-8", errors="replace"
                )
                raise LifecycleError(
                    f"control psql exited before acquiring {table} lock "
                    f"(rc={holder.poll()} stderr={err_text.strip()[:200]!r})"
                )
            if not locked:
                raise LifecycleError(
                    f"timed out after {lock_timeout_s:.2f}s waiting for control {table} lock "
                    f"(stdout={out_bytes.decode('utf-8', errors='replace')[:200]!r})"
                )
            yield TableLockHandle(_proc=holder, _release_fn=release)
        finally:
            release()


@contextmanager
def disposable_postgres(
    *,
    postgres_image: str,
    identity: RunIdentity,
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    ready_interval: float = DEFAULT_READY_INTERVAL,
    phase: str = "lifecycle:postgres",
    runner: CommandRunner = run_with_pg._default_runner,
) -> Generator[PostgresInstance]:
    """Start an isolated disposable PostgreSQL container and guarantee cleanup."""
    docker_run_started = False
    container_id: str | None = None
    try:
        docker_run_cmd = [
            "docker",
            "run",
            "--detach",
            "--rm",
            "--name",
            identity.container_name,
            "--env",
            f"POSTGRES_USER={identity.pg_user}",
            "--env",
            f"POSTGRES_PASSWORD={identity.pg_password}",
            "--env",
            f"POSTGRES_DB={identity.pg_db}",
            "--publish",
            "127.0.0.1:0:5432",
            postgres_image,
        ]
        docker_run_started = True
        run_proc = runner(
            docker_run_cmd,
            max(ready_timeout, run_with_pg.DOCKER_RUN_MIN_TIMEOUT),
        )
        if run_proc.returncode != 0:
            detail = sanitize_output_excerpt(run_proc.stderr, identity.secrets)
            raise LifecycleError(
                f"docker run failed for {identity.container_name} "
                f"(rc={run_proc.returncode} detail={detail!r})"
            )

        container_id = run_with_pg.parse_container_id(run_proc.stdout)

        port_proc = runner(
            ["docker", "port", container_id, "5432/tcp"],
            run_with_pg.DOCKER_PORT_TIMEOUT,
        )
        if port_proc.returncode != 0:
            detail = sanitize_output_excerpt(port_proc.stderr, identity.secrets)
            raise LifecycleError(
                f"docker port failed for {container_id} "
                f"(rc={port_proc.returncode} detail={detail!r})"
            )
        pg_host, pg_port = run_with_pg._parse_docker_host_port(
            port_proc.stdout, require_loopback=True
        )

        pg_ready = wait_ready.wait_pg_ready(
            phase=phase,
            container=container_id,
            user=identity.pg_user,
            database=identity.pg_db,
            timeout=ready_timeout,
            probe_timeout=probe_timeout,
            interval=ready_interval,
            runner=runner,
        )
        if not pg_ready.ok:
            raise LifecycleError(wait_ready.format_failure(pg_ready))

        pg = PgController(
            container_id=container_id,
            user=identity.pg_user,
            database=identity.pg_db,
            probe_app_name=identity.probe_app_name,
            runner=runner,
        )
        yield PostgresInstance(
            container_name=identity.container_name,
            container_id=container_id,
            host=pg_host,
            port=pg_port,
            pg=pg,
        )
    finally:
        cleanup_target = container_id or (identity.container_name if docker_run_started else None)
        if cleanup_target is not None:
            run_with_pg._cleanup_container(cleanup_target, runner)


def assert_negative_start(
    cmd: Sequence[str],
    env: Mapping[str, str],
    *,
    label: str,
    timeout_s: float,
    forbidden_secrets: Sequence[str],
    readiness_marker: str,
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
        if readiness_marker in combined:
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
    main_bin: str,
    identity: RunIdentity,
    pg_host: str,
    pg_port: int,
    pg: PgController,
    readiness_marker: str,
    extra_env: Mapping[str, str] | None = None,
    startup_fail_timeout: float = DEFAULT_STARTUP_FAIL_TIMEOUT,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    session_drain_timeout: float = DEFAULT_SESSION_DRAIN_TIMEOUT,
    bind_host: str = "0.0.0.0",
) -> None:
    """Verify bad port, empty/blank secret, and occupied socket against a production binary."""
    base_env = dict(os.environ)
    if extra_env:
        base_env.update(extra_env)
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
            [main_bin],
            env,
            label=f"negative-startup:bad-port({bad_port})",
            timeout_s=startup_fail_timeout,
            forbidden_secrets=identity.secrets,
            readiness_marker=readiness_marker,
            expected_stderr_substring="configuration:",
        )

    for label_suffix, bad_secret in (("empty", ""), ("blank", "   ")):
        env = dict(base_env)
        env["JWT_SECRET"] = bad_secret
        env["PORT"] = "8000"
        assert_negative_start(
            [main_bin],
            env,
            label=f"negative-startup:{label_suffix}-secret",
            timeout_s=startup_fail_timeout,
            forbidden_secrets=(identity.pg_password,),
            readiness_marker=readiness_marker,
            expected_stderr_substring="configuration:",
        )

    occupied_app = identity.server_app_name("neg-occupied")
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind((bind_host, 0))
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
            [main_bin],
            env,
            label=f"negative-startup:occupied-socket({occupied_port})",
            timeout_s=startup_fail_timeout,
            forbidden_secrets=identity.secrets,
            readiness_marker=readiness_marker,
            expected_stderr_substring="cannot serve:",
        )
    finally:
        blocker.close()

    poll_until(
        lambda: pg.count_app_sessions(occupied_app, timeout_s=probe_timeout) == 0,
        timeout_s=session_drain_timeout,
        interval_s=0.05,
        description=f"occupied-socket failed server sessions ({occupied_app}) to close",
    )


def spawn_lifecycle_server(
    *,
    lifecycle_bin: str,
    identity: RunIdentity,
    app_suffix: str,
    pg_host: str,
    pg_port: int,
    listen_prefix: str,
    graceful_shutdown_ms: int = DEFAULT_GRACEFUL_SHUTDOWN_MS,
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
    extra_env: Mapping[str, str] | None = None,
    tracked_procs: list[tuple[subprocess.Popen[Any], bool]] | None = None,
) -> ManagedServer:
    """Spawn a `flick-lifecycle` binary on ephemeral loopback port 0 and wait for listen line."""
    server_app = identity.server_app_name(app_suffix)
    lifecycle_env = dict(os.environ)
    lifecycle_env.pop("PORT", None)
    if extra_env:
        lifecycle_env.update(extra_env)
    lifecycle_env["DATABASE_URL"] = build_database_url_with_app_name(
        user=identity.pg_user,
        password=identity.pg_password,
        host=pg_host,
        port=pg_port,
        db=identity.pg_db,
        application_name=server_app,
    )
    lifecycle_env["JWT_SECRET"] = identity.jwt_secret
    lifecycle_env["GRACEFUL_SHUTDOWN_MS"] = str(graceful_shutdown_ms)

    server_proc = subprocess.Popen(
        [lifecycle_bin],
        env=lifecycle_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    if tracked_procs is not None:
        tracked_procs.append((server_proc, False))

    return wait_for_listen_address(
        server_proc,
        app_name=server_app,
        timeout_s=ready_timeout,
        secrets_to_redact=identity.secrets,
        listen_prefix=listen_prefix,
        require_loopback=True,
    )


def wait_server_http_ready(
    *,
    server: ManagedServer,
    path: str,
    phase: str = "lifecycle:http",
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    ready_interval: float = DEFAULT_READY_INTERVAL,
) -> None:
    """Wait bounded until `GET <path>` on `server` returns 2xx while `server.proc` stays alive."""
    watched = [wait_ready.WatchedProcess(pid=server.proc.pid, name="lifecycle-server")]

    def _alive(pid: int) -> bool:
        if pid == server.proc.pid:
            return server.proc.poll() is None
        return wait_ready.is_pid_alive(pid)

    url = f"http://{server.host}:{server.port}{path}"
    res = wait_ready.wait_http_ready(
        phase=phase,
        url=url,
        watched=watched,
        timeout=ready_timeout,
        probe_timeout=probe_timeout,
        interval=ready_interval,
        pid_alive_fn=_alive,
    )
    if not res.ok:
        raise LifecycleError(wait_ready.format_failure(res))


def verify_pg_cancellation_and_recovery(
    *,
    server: ManagedServer,
    pg: PgController,
    identity: RunIdentity,
    table_name: str,
    probe_path: str,
    validate_response: ResponseValidator | None = None,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    cancel_timeout: float = DEFAULT_CANCEL_TIMEOUT,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    http_timeout: float = DEFAULT_HTTP_TIMEOUT,
) -> HttpResponse:
    """Lock `table_name`, observe server's blocked read in `pg_locks`, abort HTTP, verify recovery."""
    table = validate_sql_identifier(table_name)
    control_app = f"{identity.control_app_name}-cancel"

    def _assert_server_alive() -> None:
        if server.proc.poll() is not None:
            raise LifecycleError(
                f"server exited early during cancellation check (rc={server.proc.returncode})"
            )

    with pg.hold_table_exclusive_lock(
        table_name=table,
        control_app_name=control_app,
        lock_timeout_s=lock_timeout,
    ) as lock_handle:

        def _assert_both_alive() -> None:
            _assert_server_alive()
            if not lock_handle.is_alive():
                raise LifecycleError(f"control psql exited while {table} lock should be held")

        sock = socket.create_connection(
            (connect_host(server.host), server.port), timeout=http_timeout
        )
        try:
            raw_req = (
                f"GET {probe_path} HTTP/1.1\r\n"
                f"Host: {server.host}:{server.port}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(raw_req)

            poll_until(
                lambda: pg.count_blocked_table_reads(
                    server.app_name, table_name=table, timeout_s=probe_timeout
                )
                >= 1,
                timeout_s=lock_timeout,
                interval_s=0.05,
                description=f"blocked {table} read for {server.app_name} in pg_locks",
                check_alive=_assert_both_alive,
            )

            readable, _, _ = select.select([sock], [], [], 0.0)
            if readable:
                peek = sock.recv(256)
                raise LifecycleError(
                    f"expected blocked HTTP request, got early response bytes: {peek[:120]!r}"
                )
        finally:
            sock.close()

        poll_until(
            lambda: (
                pg.count_blocked_table_reads(
                    server.app_name, table_name=table, timeout_s=probe_timeout
                )
                == 0
                and pg.count_active_table_queries(
                    server.app_name, table_name=table, timeout_s=probe_timeout
                )
                == 0
            ),
            timeout_s=cancel_timeout,
            interval_s=0.05,
            description=f"cancelled {table} read for {server.app_name} to disappear while lock held",
            check_alive=_assert_both_alive,
        )

        if (
            pg.count_granted_table_exclusive_lock(
                control_app, table_name=table, timeout_s=probe_timeout
            )
            < 1
        ):
            raise LifecycleError(
                f"control connection no longer held ACCESS EXCLUSIVE lock on {table} after cancel"
            )

        lock_handle.release()

    _assert_server_alive()
    recovery = http_request(
        server.host, server.port, "GET", probe_path, timeout_s=http_timeout
    )
    if recovery.status != 200:
        raise LifecycleError(
            f"post-cancel recovery {probe_path} expected 200, got {recovery.status}"
        )
    assert_security_headers(recovery.headers, context=f"post-cancel GET {probe_path}")
    if validate_response is not None:
        validate_response(recovery)
    return recovery


def stop_server_gracefully(
    *,
    server: ManagedServer,
    pg: PgController,
    identity: RunIdentity,
    graceful_shutdown_ms: int = DEFAULT_GRACEFUL_SHUTDOWN_MS,
    shutdown_slack: float = DEFAULT_SHUTDOWN_SLACK,
    session_drain_timeout: float = DEFAULT_SESSION_DRAIN_TIMEOUT,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    check_app_prefix: bool = False,
) -> None:
    """Send `SIGTERM` to an idle server and assert exit `143`, closed port, and 0 PG sessions."""
    grace_s = graceful_shutdown_ms / 1000.0
    sigterm_sent_at = time.monotonic()
    server.proc.send_signal(signal.SIGTERM)
    _await_clean_sigterm_exit(
        server=server,
        pg=pg,
        identity=identity,
        sigterm_sent_at=sigterm_sent_at,
        grace_s=grace_s,
        shutdown_slack=shutdown_slack,
        session_drain_timeout=session_drain_timeout,
        probe_timeout=probe_timeout,
        check_app_prefix=check_app_prefix,
        context="graceful-stop",
    )


def _await_clean_sigterm_exit(
    *,
    server: ManagedServer,
    pg: Any,
    identity: RunIdentity,
    sigterm_sent_at: float,
    grace_s: float,
    shutdown_slack: float,
    session_drain_timeout: float,
    probe_timeout: float,
    check_app_prefix: bool,
    context: str,
) -> None:
    exit_deadline = sigterm_sent_at + grace_s + shutdown_slack
    remaining_exit_wait = exit_deadline - time.monotonic()
    if remaining_exit_wait <= 0:
        if server.proc.poll() is None:
            raise LifecycleError(
                f"server did not exit gracefully within grace period "
                f"({grace_s:.2f}s + {shutdown_slack:.2f}s slack)"
            )
        exit_code = server.proc.returncode
    else:
        try:
            exit_code = server.proc.wait(timeout=remaining_exit_wait)
        except subprocess.TimeoutExpired:
            raise LifecycleError(
                f"server did not exit gracefully within grace period "
                f"({grace_s:.2f}s + {shutdown_slack:.2f}s slack)"
            ) from None
        if time.monotonic() > exit_deadline:
            raise LifecycleError(
                f"server exceeded graceful shutdown deadline "
                f"({grace_s:.2f}s + {shutdown_slack:.2f}s slack)"
            )

    server.join_output_readers(timeout_s=2.0)
    stderr_text = server.stderr_text()
    stdout_text = server.stdout_text()
    assert_no_secrets_leaked(
        stdout_text + "\n" + stderr_text, identity.secrets, context=context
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

    if server.proc.poll() != EXPECTED_SIGTERM_EXIT_CODE:
        raise LifecycleError(f"expected exited server rc={EXPECTED_SIGTERM_EXIT_CODE}")

    if not tcp_port_refuses_connection(server.host, server.port, timeout_s=1.0):
        raise LifecycleError(
            f"bound TCP port {server.host}:{server.port} still accepts connections after exit"
        )

    if check_app_prefix:
        poll_until(
            lambda: pg.count_app_sessions_by_prefix(
                identity.app_name_prefix, timeout_s=probe_timeout
            )
            == 0,
            timeout_s=session_drain_timeout,
            interval_s=0.05,
            description=(
                f"zero remaining pg_stat_activity sessions for prefix {identity.app_name_prefix!r}"
            ),
        )
    else:
        poll_until(
            lambda: pg.count_app_sessions(server.app_name, timeout_s=probe_timeout) == 0,
            timeout_s=session_drain_timeout,
            interval_s=0.05,
            description=f"zero remaining pg_stat_activity sessions for {server.app_name!r}",
        )


def verify_graceful_shutdown(
    *,
    server: ManagedServer,
    pg: Any,
    identity: RunIdentity,
    table_name: str,
    probe_path: str,
    validate_response: ResponseValidator | None = None,
    graceful_shutdown_ms: int = DEFAULT_GRACEFUL_SHUTDOWN_MS,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    http_timeout: float = DEFAULT_HTTP_TIMEOUT,
    shutdown_slack: float = DEFAULT_SHUTDOWN_SLACK,
    session_drain_timeout: float = DEFAULT_SESSION_DRAIN_TIMEOUT,
) -> HttpResponse:
    """Verify deterministic graceful `SIGTERM` drain, clean exit, closed port, and zero PG sessions."""
    table = validate_sql_identifier(table_name)
    grace_s = graceful_shutdown_ms / 1000.0
    control_app = f"{identity.control_app_name}-shutdown"
    request_timeout = max(http_timeout, grace_s + shutdown_slack + 5.0)
    outcome: dict[str, Any] = {}

    def _in_flight_request() -> None:
        try:
            outcome["response"] = http_request(
                server.host,
                server.port,
                "GET",
                probe_path,
                timeout_s=request_timeout,
            )
        except BaseException as exc:
            outcome["error"] = exc

    def _assert_server_alive() -> None:
        if server.proc.poll() is not None:
            raise LifecycleError(
                f"server exited early during graceful shutdown setup (rc={server.proc.returncode})"
            )

    def _count_blocked() -> int:
        if hasattr(pg, "count_blocked_table_reads"):
            return pg.count_blocked_table_reads(
                server.app_name, table_name=table, timeout_s=probe_timeout
            )
        return pg.count_blocked_tags_reads(server.app_name, timeout_s=probe_timeout)

    def _lock_ctx() -> Any:
        if hasattr(pg, "hold_table_exclusive_lock"):
            return pg.hold_table_exclusive_lock(
                table_name=table,
                control_app_name=control_app,
                lock_timeout_s=lock_timeout,
            )
        return pg.hold_tags_exclusive_lock(
            control_app_name=control_app,
            lock_timeout_s=lock_timeout,
        )

    with _lock_ctx() as lock_handle:

        def _assert_both_alive() -> None:
            _assert_server_alive()
            if not lock_handle.is_alive():
                raise LifecycleError("control psql exited while shutdown lock should be held")

        req_thread = threading.Thread(target=_in_flight_request, daemon=True)
        req_thread.start()

        poll_until(
            lambda: _count_blocked() >= 1,
            timeout_s=lock_timeout,
            interval_s=0.05,
            description=f"admitted request for {server.app_name} to block on {table}",
            check_alive=_assert_both_alive,
        )

        sigterm_sent_at = time.monotonic()
        server.proc.send_signal(signal.SIGTERM)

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
        if _count_blocked() < 1:
            raise LifecycleError(
                f"admitted request was prematurely aborted before {table} lock was released"
            )

        lock_handle.release()

    req_thread.join(timeout=grace_s + shutdown_slack)
    if req_thread.is_alive():
        raise LifecycleError("admitted request thread did not finish within grace period")
    if "error" in outcome:
        raise LifecycleError(
            f"admitted in-flight request failed during graceful shutdown: {outcome['error']!r}"
        )
    resp: HttpResponse = outcome["response"]
    if resp.status != 200:
        raise LifecycleError(
            f"admitted in-flight GET {probe_path} expected 200 during graceful shutdown, got {resp.status}"
        )
    assert_security_headers(resp.headers, context=f"graceful-shutdown admitted GET {probe_path}")
    if validate_response is not None:
        validate_response(resp)

    _await_clean_sigterm_exit(
        server=server,
        pg=pg,
        identity=identity,
        sigterm_sent_at=sigterm_sent_at,
        grace_s=grace_s,
        shutdown_slack=shutdown_slack,
        session_drain_timeout=session_drain_timeout,
        probe_timeout=probe_timeout,
        check_app_prefix=True,
        context="graceful-shutdown",
    )
    return resp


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


def assert_no_leaked_containers(
    container_ids: Sequence[str],
    container_names: Sequence[str],
    *,
    runner: CommandRunner = run_with_pg._default_runner,
) -> None:
    """Assert none of `container_ids` or `container_names` remain in `docker ps -a`."""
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
