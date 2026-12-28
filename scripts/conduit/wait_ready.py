#!/usr/bin/env python3
"""Bounded PostgreSQL and HTTP readiness waits for Conduit recipes and runners.

Provides two bounded readiness gates with zero third-party dependencies:
- `pg`: bounds both each `docker exec ... psql` probe and the whole phase, and
  fails immediately if the Docker container stops or disappears.
- `http`: bounds both each HTTP probe (connect, response headers, and body
  drain) and the whole phase, and monitors one or more expected child PIDs
  before and after every probe (including zombie detection via `/proc`) so a
  crashed child fails immediately and can never be masked by a stale listener.

Diagnostics on failure are single-line stderr summaries naming only phase,
sanitized target, elapsed time, bounded failure reason, and optional safe
context (`pid`/`name`, `timeout`, or controlled `last_error` token) — never
environment variables, credentials, or raw logs.
"""

from __future__ import annotations

import argparse
import errno
import http.client
import math
import os
import socket
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

DEFAULT_TIMEOUT = 60.0
DEFAULT_PROBE_TIMEOUT = 5.0
DEFAULT_INTERVAL = 0.25
PID_SLEEP_SLICE = 0.05

ALIVE_CONTAINER_STATUSES = frozenset({"running", "created"})
ZOMBIE_OR_DEAD_PROC_STATES = frozenset({"Z", "X", "x"})


@dataclass(frozen=True)
class WatchedProcess:
    pid: int
    name: str | None = None


@dataclass(frozen=True)
class WaitResult:
    ok: bool
    phase: str
    target: str
    elapsed: float
    attempts: int
    reason: str
    timeout: float
    last_error: str | None = None
    exited_process: WatchedProcess | None = None


CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]
PidAliveFn = Callable[[int], bool]
ClockFn = Callable[[], float]
SleepFn = Callable[[float], None]


def _clean_token(value: str) -> str:
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


def sanitize_url(url: str) -> str:
    """Return scheme://host[:port]/path with any userinfo, query, or fragment stripped."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("URL must use http or https with a valid hostname")
    port = parsed.port  # Validates port range (raises ValueError on invalid port).
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    path = parsed.path or "/"
    return f"{parsed.scheme}://{netloc}{path}"


def parse_watched_process(spec: str) -> WatchedProcess:
    """Parse `<pid>` or `<name>=<pid>` into a validated `WatchedProcess`."""
    name: str | None = None
    raw_pid = spec
    if "=" in spec:
        raw_name, raw_pid = spec.split("=", 1)
        cleaned_name = _clean_token(raw_name)
        if not cleaned_name:
            raise ValueError("process name before '=' must be non-empty")
        name = cleaned_name
    try:
        pid = int(raw_pid)
    except ValueError as exc:
        raise ValueError("PID must be a positive integer") from exc
    if pid <= 0:
        raise ValueError("PID must be a positive integer")
    return WatchedProcess(pid=pid, name=name)


def _validate_positive_float(value: float, label: str) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be a finite number > 0")
    return value


def _validate_non_negative_float(value: float, label: str) -> float:
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be a finite number >= 0")
    return value


def is_pid_alive(pid: int, *, ps_timeout: float = 0.25) -> bool:
    """Return True iff `pid` exists and is not a zombie/dead process."""
    if pid <= 0:
        return False
    if Path("/proc").is_dir():
        stat_path = Path(f"/proc/{pid}/stat")
        try:
            stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, ProcessLookupError):
            return False
        except PermissionError:
            pass
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ESRCH):
                return False
            pass
        else:
            close_paren = stat_text.rfind(")")
            if close_paren != -1:
                fields = stat_text[close_paren + 1 :].split()
                if fields and fields[0] in ZOMBIE_OR_DEAD_PROC_STATES:
                    return False
            return True

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False

    bounded_ps_timeout = max(0.01, min(ps_timeout, 1.0))
    try:
        proc = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=bounded_ps_timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return True
    if proc.returncode != 0:
        return False
    state = proc.stdout.strip()
    if not state or any(ch in ZOMBIE_OR_DEAD_PROC_STATES for ch in state):
        return False
    return True


def _find_exited_process(
    watched: Sequence[WatchedProcess],
    pid_alive_fn: PidAliveFn,
) -> WatchedProcess | None:
    for proc in watched:
        if not pid_alive_fn(proc.pid):
            return proc
    return None


def _sleep_with_pid_check(
    duration: float,
    deadline: float,
    watched: Sequence[WatchedProcess],
    pid_alive_fn: PidAliveFn,
    clock: ClockFn,
    sleep_fn: SleepFn,
) -> WatchedProcess | None:
    remaining_sleep = duration
    fast_proc_checks = Path("/proc").is_dir() or pid_alive_fn is not is_pid_alive
    while remaining_sleep > 0:
        exited = _find_exited_process(watched, pid_alive_fn)
        if exited is not None:
            return exited
        rem_phase = deadline - clock()
        if rem_phase <= 0:
            return None
        slice_cap = PID_SLEEP_SLICE if (watched and fast_proc_checks) else remaining_sleep
        step = min(remaining_sleep, slice_cap, rem_phase)
        if step <= 0:
            return None
        sleep_fn(step)
        remaining_sleep -= step
    return _find_exited_process(watched, pid_alive_fn)


def _probe_http_once(
    scheme: str,
    host: str,
    port: int,
    request_target: str,
    probe_timeout: float,
    clock: ClockFn,
) -> tuple[bool, str | None]:
    probe_deadline = clock() + probe_timeout
    conn_cls = (
        http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    )
    conn = conn_cls(host, port, timeout=probe_timeout)
    try:
        conn.request("GET", request_target, headers={"Connection": "close"})
        # Preserve the underlying socket handle because HTTPConnection detaches
        # `conn.sock` to `resp.fp` during `getresponse()` when `Connection: close`.
        sock = conn.sock
        rem = probe_deadline - clock()
        if rem <= 0:
            return False, "probe_timeout"
        if sock is not None:
            sock.settimeout(rem)
        resp = conn.getresponse()
        if not (200 <= resp.status < 300):
            return False, f"http_status_{resp.status}"
        # Drain response body bounded by the same per-probe deadline so a server
        # that sends 200 headers and stalls or trickles the body cannot hang or pass.
        while True:
            rem = probe_deadline - clock()
            if rem <= 0:
                return False, "probe_timeout"
            if sock is not None and sock.fileno() != -1:
                sock.settimeout(rem)
            chunk = resp.read(8192)
            if not chunk:
                break
        return True, None
    except ConnectionRefusedError:
        return False, "connection_refused"
    except (TimeoutError, socket.timeout):
        return False, "probe_timeout"
    except (
        http.client.RemoteDisconnected,
        ConnectionResetError,
        BrokenPipeError,
        EOFError,
    ):
        return False, "connection_closed"
    except http.client.HTTPException:
        return False, "http_error"
    except OSError:
        return False, "network_error"
    finally:
        try:
            conn.close()
        except OSError:
            pass


def wait_http_ready(
    *,
    phase: str,
    url: str,
    watched: Sequence[WatchedProcess] = (),
    timeout: float = DEFAULT_TIMEOUT,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    interval: float = DEFAULT_INTERVAL,
    pid_alive_fn: PidAliveFn = is_pid_alive,
    clock: ClockFn = time.monotonic,
    sleep_fn: SleepFn = time.sleep,
) -> WaitResult:
    """Wait until `url` returns a complete 2xx HTTP response while all `watched` PIDs stay alive."""
    _validate_positive_float(timeout, "timeout")
    _validate_positive_float(probe_timeout, "probe_timeout")
    _validate_non_negative_float(interval, "interval")
    clean_phase = _clean_token(phase)
    target = sanitize_url(url)

    parsed = urllib.parse.urlsplit(url)
    assert parsed.hostname is not None
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    request_target = parsed.path or "/"
    if parsed.query:
        request_target = f"{request_target}?{parsed.query}"

    started = clock()
    deadline = started + timeout
    attempts = 0
    last_error: str | None = None

    while True:
        # Check child liveness BEFORE sending any HTTP probe (anti-masking).
        exited = _find_exited_process(watched, pid_alive_fn)
        if exited is not None:
            return WaitResult(
                ok=False,
                phase=clean_phase,
                target=target,
                elapsed=max(0.0, clock() - started),
                attempts=attempts,
                reason="child_exited",
                timeout=timeout,
                exited_process=exited,
            )

        remaining = deadline - clock()
        if remaining <= 0:
            return WaitResult(
                ok=False,
                phase=clean_phase,
                target=target,
                elapsed=max(0.0, clock() - started),
                attempts=attempts,
                reason="deadline_exceeded",
                timeout=timeout,
                last_error=last_error,
            )

        attempts += 1
        effective_timeout = min(probe_timeout, remaining)
        ready, err = _probe_http_once(
            parsed.scheme,
            parsed.hostname,
            port,
            request_target,
            effective_timeout,
            clock,
        )

        # Check child liveness AFTER every probe (especially after HTTP 2xx) so a
        # stale listener on the same port can never mask a crashed child.
        exited = _find_exited_process(watched, pid_alive_fn)
        if exited is not None:
            return WaitResult(
                ok=False,
                phase=clean_phase,
                target=target,
                elapsed=max(0.0, clock() - started),
                attempts=attempts,
                reason="child_exited",
                timeout=timeout,
                exited_process=exited,
            )

        if ready:
            return WaitResult(
                ok=True,
                phase=clean_phase,
                target=target,
                elapsed=max(0.0, clock() - started),
                attempts=attempts,
                reason="ready",
                timeout=timeout,
            )

        last_error = err
        remaining = deadline - clock()
        if remaining <= 0:
            return WaitResult(
                ok=False,
                phase=clean_phase,
                target=target,
                elapsed=max(0.0, clock() - started),
                attempts=attempts,
                reason="deadline_exceeded",
                timeout=timeout,
                last_error=last_error,
            )

        exited = _sleep_with_pid_check(
            min(interval, remaining),
            deadline,
            watched,
            pid_alive_fn,
            clock,
            sleep_fn,
        )
        if exited is not None:
            return WaitResult(
                ok=False,
                phase=clean_phase,
                target=target,
                elapsed=max(0.0, clock() - started),
                attempts=attempts,
                reason="child_exited",
                timeout=timeout,
                exited_process=exited,
            )


def _default_command_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )


def _check_container_status(
    container: str,
    timeout: float,
    runner: CommandRunner,
    allowed_statuses: frozenset[str],
) -> tuple[str, str | None]:
    """Return `(state, detail)` where `state` is `'ok'`, `'transient'`, or a fatal reason."""
    try:
        proc = runner(
            ["docker", "inspect", "--format", "{{.State.Status}}", container],
            timeout,
        )
    except FileNotFoundError:
        return "command_not_found", "docker"
    except subprocess.TimeoutExpired:
        return "transient", "inspect_timeout"
    except OSError:
        return "transient", "inspect_error"

    if proc.returncode != 0:
        stderr_lower = (proc.stderr or "").lower()
        if "no such object" in stderr_lower or "no such container" in stderr_lower:
            return "container_missing", None
        return "transient", "inspect_error"
    status = _clean_token(proc.stdout).lower()
    if status in allowed_statuses:
        return "ok", status
    return "container_stopped", f"status={status or 'unknown'}"


def wait_pg_ready(
    *,
    phase: str,
    container: str,
    host: str = "127.0.0.1",
    user: str = "postgres",
    database: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    interval: float = DEFAULT_INTERVAL,
    runner: CommandRunner = _default_command_runner,
    clock: ClockFn = time.monotonic,
    sleep_fn: SleepFn = time.sleep,
) -> WaitResult:
    """Wait until PostgreSQL inside `container` answers `select 1` while the container stays live."""
    _validate_positive_float(timeout, "timeout")
    _validate_positive_float(probe_timeout, "probe_timeout")
    _validate_non_negative_float(interval, "interval")
    clean_phase = _clean_token(phase)
    clean_container = _clean_token(container)
    if not clean_container or " " in clean_container:
        raise ValueError("container name must be a non-empty token without whitespace")

    psql_cmd = [
        "docker",
        "exec",
        clean_container,
        "psql",
        "-h",
        host,
        "-U",
        user,
    ]
    if database:
        psql_cmd.extend(["-d", database])
    psql_cmd.extend(["-c", "select 1"])

    started = clock()
    deadline = started + timeout
    attempts = 0
    last_error: str | None = None

    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            return WaitResult(
                ok=False,
                phase=clean_phase,
                target=clean_container,
                elapsed=max(0.0, clock() - started),
                attempts=attempts,
                reason="deadline_exceeded",
                timeout=timeout,
                last_error=last_error,
            )

        inspect_timeout = min(probe_timeout, remaining)
        state, detail = _check_container_status(
            clean_container,
            inspect_timeout,
            runner,
            ALIVE_CONTAINER_STATUSES,
        )
        if state not in ("ok", "transient"):
            return WaitResult(
                ok=False,
                phase=clean_phase,
                target=clean_container,
                elapsed=max(0.0, clock() - started),
                attempts=attempts,
                reason=state,
                timeout=timeout,
                last_error=detail,
            )

        if state == "transient":
            last_error = detail
        else:
            remaining = deadline - clock()
            if remaining <= 0:
                return WaitResult(
                    ok=False,
                    phase=clean_phase,
                    target=clean_container,
                    elapsed=max(0.0, clock() - started),
                    attempts=attempts,
                    reason="deadline_exceeded",
                    timeout=timeout,
                    last_error=last_error,
                )

            attempts += 1
            effective_timeout = min(probe_timeout, remaining)
            try:
                proc = runner(psql_cmd, effective_timeout)
            except FileNotFoundError:
                return WaitResult(
                    ok=False,
                    phase=clean_phase,
                    target=clean_container,
                    elapsed=max(0.0, clock() - started),
                    attempts=attempts,
                    reason="command_not_found",
                    timeout=timeout,
                    last_error="docker",
                )
            except subprocess.TimeoutExpired:
                last_error = "probe_timeout"
            except OSError:
                last_error = "exec_error"
            else:
                if proc.returncode == 0:
                    post_remaining = min(probe_timeout, deadline - clock())
                    if post_remaining <= 0:
                        return WaitResult(
                            ok=False,
                            phase=clean_phase,
                            target=clean_container,
                            elapsed=max(0.0, clock() - started),
                            attempts=attempts,
                            reason="deadline_exceeded",
                            timeout=timeout,
                            last_error=None,
                        )
                    post_state, post_detail = _check_container_status(
                        clean_container,
                        post_remaining,
                        runner,
                        frozenset({"running"}),
                    )
                    if post_state == "ok":
                        if deadline - clock() <= 0:
                            return WaitResult(
                                ok=False,
                                phase=clean_phase,
                                target=clean_container,
                                elapsed=max(0.0, clock() - started),
                                attempts=attempts,
                                reason="deadline_exceeded",
                                timeout=timeout,
                                last_error=None,
                            )
                        return WaitResult(
                            ok=True,
                            phase=clean_phase,
                            target=clean_container,
                            elapsed=max(0.0, clock() - started),
                            attempts=attempts,
                            reason="ready",
                            timeout=timeout,
                        )
                    if post_state != "transient":
                        return WaitResult(
                            ok=False,
                            phase=clean_phase,
                            target=clean_container,
                            elapsed=max(0.0, clock() - started),
                            attempts=attempts,
                            reason=post_state,
                            timeout=timeout,
                            last_error=post_detail,
                        )
                    last_error = post_detail
                else:
                    last_error = f"psql_exit_{proc.returncode}"

        remaining = deadline - clock()
        if remaining <= 0:
            return WaitResult(
                ok=False,
                phase=clean_phase,
                target=clean_container,
                elapsed=max(0.0, clock() - started),
                attempts=attempts,
                reason="deadline_exceeded",
                timeout=timeout,
                last_error=last_error,
            )

        sleep_fn(min(interval, remaining))


def format_failure(result: WaitResult) -> str:
    """Format a safe single-line diagnostic naming only phase, target, elapsed, and reason."""
    parts = [
        f"readiness failed: phase={_clean_token(result.phase)}",
        f"target={_clean_token(result.target)}",
        f"elapsed={result.elapsed:.2f}s",
        f"reason={_clean_token(result.reason)}",
    ]
    if result.exited_process is not None:
        pid_part = f"pid={result.exited_process.pid}"
        if result.exited_process.name:
            pid_part = f"{pid_part} ({_clean_token(result.exited_process.name)})"
        parts.append(pid_part)
    if result.reason == "deadline_exceeded":
        parts.append(f"timeout={result.timeout:.2f}s")
    if result.last_error:
        parts.append(f"last_error={_clean_token(result.last_error)}")
    return " ".join(parts)


def _env_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"environment variable {name} must be a positive number") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"environment variable {name} must be a finite number > 0")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bounded PostgreSQL and HTTP readiness checks for Conduit recipes.",
    )
    sub = parser.add_subparsers(dest="mode", required=True)

    pg_parser = sub.add_parser("pg", help="Wait for PostgreSQL inside a Docker container.")
    pg_parser.add_argument("--phase", default="postgres", help="Phase name for diagnostics.")
    pg_parser.add_argument("--container", required=True, help="Docker container name.")
    pg_parser.add_argument("--host", default="127.0.0.1", help="PostgreSQL host inside container.")
    pg_parser.add_argument("--user", default="postgres", help="PostgreSQL user.")
    pg_parser.add_argument("--database", default=None, help="Optional PostgreSQL database name.")
    pg_parser.add_argument("--timeout", type=float, default=None, help="Whole-phase deadline (s).")
    pg_parser.add_argument(
        "--probe-timeout", type=float, default=None, help="Per-probe timeout (s)."
    )
    pg_parser.add_argument(
        "--interval", type=float, default=DEFAULT_INTERVAL, help="Poll interval (s)."
    )

    http_parser = sub.add_parser("http", help="Wait for an HTTP 2xx endpoint while PIDs stay live.")
    http_parser.add_argument("--phase", default="http", help="Phase name for diagnostics.")
    http_parser.add_argument("--url", required=True, help="HTTP(S) URL to probe.")
    http_parser.add_argument(
        "--pid",
        action="append",
        default=[],
        help="Expected child PID (or name=PID) that must remain alive. Repeatable.",
    )
    http_parser.add_argument(
        "--timeout", type=float, default=None, help="Whole-phase deadline (s)."
    )
    http_parser.add_argument(
        "--probe-timeout", type=float, default=None, help="Per-probe timeout (s)."
    )
    http_parser.add_argument(
        "--interval", type=float, default=DEFAULT_INTERVAL, help="Poll interval (s)."
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        timeout = (
            args.timeout
            if args.timeout is not None
            else _env_positive_float("VOID_READY_TIMEOUT", DEFAULT_TIMEOUT)
        )
        probe_timeout = (
            args.probe_timeout
            if args.probe_timeout is not None
            else _env_positive_float("VOID_READY_PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT)
        )
        if args.mode == "pg":
            result = wait_pg_ready(
                phase=args.phase,
                container=args.container,
                host=args.host,
                user=args.user,
                database=args.database,
                timeout=timeout,
                probe_timeout=probe_timeout,
                interval=args.interval,
            )
        else:
            watched = [parse_watched_process(spec) for spec in args.pid]
            result = wait_http_ready(
                phase=args.phase,
                url=args.url,
                watched=watched,
                timeout=timeout,
                probe_timeout=probe_timeout,
                interval=args.interval,
            )
    except ValueError as exc:
        print(f"readiness configuration error: {exc}", file=sys.stderr)
        return 2

    if result.ok:
        return 0
    print(format_failure(result), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
