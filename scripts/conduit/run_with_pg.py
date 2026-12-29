#!/usr/bin/env python3
"""Shared isolated PostgreSQL + Conduit server lifecycle runner.

Eliminates duplicated Docker/server/trap boilerplate across Conduit `justfile`
recipes while guaranteeing isolation between concurrent runs:
- Unique per-run Docker container name (`void-conduit-<mode>-<pid>-<rand>`) and
  exact container ID tracking; never runs `docker rm -f` on a shared static name.
- Ephemeral loopback PostgreSQL port (`127.0.0.1:0:5432`) resolved via
  `docker port <cid> 5432/tcp` across IPv4/IPv6 output.
- Ephemeral loopback HTTP port(s) for non-interactive test suites (two distinct
  ports for `submit-e2e`), while preserving overridable fixed `PORT` for
  interactive `conduit-run`.
- Reuses `scripts/conduit/wait_ready.py` bounded readiness waits and pre/post
  child-PID anti-masking checks.
- Guaranteed cleanup of ONLY this run's child process(es), container ID, and
  optional temporary server log file on normal exit, failure, SIGINT, or SIGTERM.
"""

from __future__ import annotations

import argparse
import math
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Sequence, Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import wait_ready  # noqa: E402

DEFAULT_SERVER_BIN = "examples/conduit/server/dist/flick-main"
DOCKER_RUN_MIN_TIMEOUT = 120.0
DOCKER_PORT_TIMEOUT = 15.0
DOCKER_CLEANUP_TIMEOUT = 15.0
DOCKER_REMOVE_WAIT_SECONDS = 2.0
DOCKER_REMOVE_POLL_INTERVAL = 0.05
PROCESS_STOP_TIMEOUT = 5.0

_MODE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_TOKEN_HEX_RE = re.compile(r"^[0-9a-f]{4,32}$")
_CONTAINER_ID_RE = re.compile(r"^[0-9a-fA-F]{12,64}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "[::1]"})

CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]


class _SignalTermination(BaseException):
    """Internal control-flow exception raised when SIGINT/SIGTERM is received."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"terminated by signal {signum}")
        self.signum = signum


@dataclass(frozen=True)
class RunConfig:
    mode: str
    postgres_image: str
    jwt_secret: str
    static_dir: str
    harness_static_dir: str | None = None
    port: int | None = None
    capture_server_log: bool = False
    pg_password: str = "conduit"
    pg_user: str = "postgres"
    pg_db: str = "postgres"
    server_cmd: tuple[str, ...] = (DEFAULT_SERVER_BIN,)
    command: tuple[str, ...] = ()
    ready_timeout: float = wait_ready.DEFAULT_TIMEOUT
    probe_timeout: float = wait_ready.DEFAULT_PROBE_TIMEOUT
    ready_interval: float = wait_ready.DEFAULT_INTERVAL


def _validate_port(port: int, label: str = "port") -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"{label} must be an integer between 1 and 65535")
    return port


def generate_container_name(
    mode: str,
    *,
    pid: int | None = None,
    token_hex: str | None = None,
) -> str:
    """Return a unique per-run Docker container name prefixed with `void-conduit-`."""
    if not _MODE_RE.fullmatch(mode):
        raise ValueError("mode must match ^[a-z0-9][a-z0-9-]{0,31}$")
    pid_val = os.getpid() if pid is None else pid
    if isinstance(pid_val, bool) or not isinstance(pid_val, int) or pid_val <= 0:
        raise ValueError("pid must be a positive integer")
    token = secrets.token_hex(6) if token_hex is None else token_hex
    if not _TOKEN_HEX_RE.fullmatch(token):
        raise ValueError("token_hex must be 4..32 lowercase hex characters")
    prefix = f"void-{mode}" if mode.startswith("conduit-") else f"void-conduit-{mode}"
    return f"{prefix}-{pid_val}-{token}"


def parse_container_id(output: str) -> str:
    """Extract and validate the Docker container ID from `docker run --detach` stdout."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        raise ValueError("docker run produced empty stdout; expected container ID")
    candidate = lines[-1]
    if not _CONTAINER_ID_RE.fullmatch(candidate):
        raise ValueError("docker run did not return a valid hex container ID")
    return candidate


def _parse_host_port_line(line: str) -> tuple[str, int]:
    if line.startswith("["):
        sep_idx = line.find("]:")
        if sep_idx == -1:
            raise ValueError(f"malformed IPv6 host:port mapping: {line!r}")
        host = line[: sep_idx + 1]
        inner = host[1:-1]
        if not inner or ":" not in inner or any(ch.isspace() for ch in inner):
            raise ValueError(f"malformed IPv6 host in mapping: {line!r}")
        port_str = line[sep_idx + 2 :]
    else:
        host, sep, port_str = line.partition(":")
        if not sep or not host or ":" in port_str or any(ch.isspace() for ch in host):
            raise ValueError(f"malformed host:port mapping: {line!r}")
    if not port_str or not port_str.isascii() or not port_str.isdigit():
        raise ValueError(f"invalid numeric port in mapping: {line!r}")
    port = _validate_port(int(port_str), label="published port")
    return host, port


def _parse_docker_host_port(
    output: str, *, require_loopback: bool = True
) -> tuple[str, int]:
    """Return `(host, port)` from `docker port` output, preferring `127.0.0.1`."""
    ipv4_binding: tuple[str, int] | None = None
    first_binding: tuple[str, int] | None = None

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        host, port = _parse_host_port_line(line)
        if require_loopback and host not in _LOOPBACK_HOSTS:
            raise ValueError(f"published port is not loopback-bound: {host}")
        if host == "127.0.0.1" and ipv4_binding is None:
            ipv4_binding = (host, port)
        if first_binding is None:
            first_binding = (host, port)

    if ipv4_binding is not None:
        return ipv4_binding
    if first_binding is not None:
        return first_binding
    raise ValueError("docker port returned no published port for 5432/tcp")


def parse_docker_port(output: str, *, require_loopback: bool = True) -> int:
    """Parse `docker port <cid> 5432/tcp` output across IPv4/IPv6 lines.

    Prefers the IPv4 `127.0.0.1` binding when Docker emits both IPv4 and IPv6
    lines, and rejects wildcard or non-loopback addresses by default.
    """
    _, port = _parse_docker_host_port(output, require_loopback=require_loopback)
    return port


def allocate_ephemeral_ports(
    count: int,
    *,
    host: str = "127.0.0.1",
    exclude: AbstractSet[int] = frozenset(),
    socket_factory: Callable[[], socket.socket] | None = None,
) -> list[int]:
    """Allocate `count` distinct free TCP ports on `host` while holding sockets open."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("count must be a non-negative integer")
    if count == 0:
        return []

    make_socket = socket_factory or (lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM))
    held_sockets: list[socket.socket] = []
    ports: list[int] = []
    seen: set[int] = set(exclude)
    max_attempts = max(count * 8, count + len(exclude) + 16)
    try:
        for _ in range(max_attempts):
            if len(ports) == count:
                break
            sock = make_socket()
            held_sockets.append(sock)
            sock.bind((host, 0))
            port = _validate_port(int(sock.getsockname()[1]), label="ephemeral port")
            if port not in seen:
                seen.add(port)
                ports.append(port)
    finally:
        for sock in held_sockets:
            try:
                sock.close()
            except OSError:
                pass

    if len(ports) != count:
        raise RuntimeError(f"failed to allocate {count} distinct ephemeral ports on {host}")
    return ports


def _default_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )


def _sanitize_error_snippet(text: str, secrets_to_redact: Sequence[str]) -> str:
    first_line = ""
    for line in text.splitlines():
        cleaned = " ".join(line.split())
        if cleaned:
            first_line = cleaned
            break
    for secret in secrets_to_redact:
        if secret:
            first_line = first_line.replace(secret, "[REDACTED]")
    return first_line[:200]


def _is_missing_container_stderr(stderr_text: str) -> bool:
    lower = (stderr_text or "").lower()
    return "no such object" in lower or "no such container" in lower


def _stop_process_list(
    procs: Sequence[tuple[subprocess.Popen[Any], bool]],
    timeout: float = PROCESS_STOP_TIMEOUT,
) -> None:
    """Terminate and reap child processes cleanly without leaking exceptions."""
    live: list[tuple[subprocess.Popen[Any], bool]] = []
    for proc, use_pgid in procs:
        if proc.poll() is not None:
            if use_pgid:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            continue
        live.append((proc, use_pgid))
        try:
            if use_pgid:
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.terminate()
            except OSError:
                pass

    deadline = time.monotonic() + timeout
    for proc, use_pgid in live:
        if proc.poll() is not None:
            continue
        remaining = max(0.0, deadline - time.monotonic())
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            try:
                if use_pgid:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass


def _cleanup_container(target: str, runner: CommandRunner) -> None:
    """Stop and ensure removal of ONLY this run's own Docker container."""
    stop_ok = False
    already_gone = False
    try:
        proc = runner(["docker", "stop", "--time", "5", target], DOCKER_CLEANUP_TIMEOUT)
        if proc.returncode == 0:
            stop_ok = True
        elif _is_missing_container_stderr(proc.stderr):
            already_gone = True
    except (subprocess.TimeoutExpired, OSError):
        pass

    if already_gone:
        return

    if stop_ok:
        # With `docker run --rm`, removal runs asynchronously right after stop;
        # confirm the container disappears so callers see zero leftovers.
        deadline = time.monotonic() + DOCKER_REMOVE_WAIT_SECONDS
        while time.monotonic() < deadline:
            try:
                insp = runner(
                    ["docker", "inspect", "--format", "{{.State.Status}}", target],
                    min(DOCKER_CLEANUP_TIMEOUT, max(0.25, deadline - time.monotonic())),
                )
            except (subprocess.TimeoutExpired, OSError):
                break
            if insp.returncode != 0 and _is_missing_container_stderr(insp.stderr):
                return
            time.sleep(DOCKER_REMOVE_POLL_INTERVAL)

    try:
        runner(["docker", "rm", "-f", target], DOCKER_CLEANUP_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _normalize_exit_code(returncode: int) -> int:
    if returncode < 0:
        return 128 + (-returncode)
    return returncode


def _validate_config(config: RunConfig) -> None:
    if not _MODE_RE.fullmatch(config.mode):
        raise ValueError("mode must match ^[a-z0-9][a-z0-9-]{0,31}$")
    if not config.postgres_image.strip():
        raise ValueError("postgres_image must be non-empty")
    if not config.jwt_secret.strip():
        raise ValueError("jwt_secret must be non-empty")
    if not config.static_dir.strip():
        raise ValueError("static_dir must be non-empty")
    if config.harness_static_dir is not None and not config.harness_static_dir.strip():
        raise ValueError("harness_static_dir must be non-empty when provided")
    if config.port is not None:
        _validate_port(config.port, label="port")
    if not config.server_cmd:
        raise ValueError("server_cmd must be non-empty")
    if not math.isfinite(config.ready_timeout) or config.ready_timeout <= 0:
        raise ValueError("ready_timeout must be a finite number > 0")
    if not math.isfinite(config.probe_timeout) or config.probe_timeout <= 0:
        raise ValueError("probe_timeout must be a finite number > 0")
    if not math.isfinite(config.ready_interval) or config.ready_interval < 0:
        raise ValueError("ready_interval must be a finite number >= 0")


def _allocate_server_ports(
    config: RunConfig, *, exclude: AbstractSet[int] = frozenset()
) -> tuple[int, int | None]:
    if config.port is not None:
        server_port = _validate_port(config.port, label="port")
        if server_port in exclude:
            raise ValueError(f"configured port {server_port} collides with reserved port")
        if config.harness_static_dir is not None:
            harness_port = allocate_ephemeral_ports(1, exclude=set(exclude) | {server_port})[0]
            return server_port, harness_port
        return server_port, None

    if config.harness_static_dir is not None:
        server_port, harness_port = allocate_ephemeral_ports(2, exclude=exclude)
        return server_port, harness_port
    return allocate_ephemeral_ports(1, exclude=exclude)[0], None


def build_database_url(user: str, password: str, host: str, port: int, db: str) -> str:
    """Build a percent-encoded PostgreSQL connection URL."""
    enc_user = urllib.parse.quote(user, safe="")
    enc_pass = urllib.parse.quote(password, safe="")
    enc_db = urllib.parse.quote(db, safe="")
    url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"postgres://{enc_user}:{enc_pass}@{url_host}:{port}/{enc_db}"


def run_with_pg(
    config: RunConfig,
    *,
    runner: CommandRunner = _default_runner,
    stderr: TextIO = sys.stderr,
    log_dir: Path | None = None,
) -> int:
    """Run PostgreSQL + Conduit server(s) with isolated container & ephemeral ports."""
    _validate_config(config)

    container_name = generate_container_name(config.mode)
    redacted_secrets = (config.pg_password, config.jwt_secret)

    docker_run_started = False
    container_id: str | None = None
    server_log_path: Path | None = None
    started_servers: list[tuple[str, subprocess.Popen[Any]]] = []
    test_proc: subprocess.Popen[Any] | None = None
    interactive_ready = False

    on_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigint: Any = None
    prev_sigterm: Any = None
    defer_signals = False
    pending_signal: int | None = None

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal pending_signal
        if defer_signals:
            if pending_signal is None:
                pending_signal = signum
            return
        raise _SignalTermination(signum)

    def _check_pending_signal() -> None:
        if pending_signal is not None:
            raise _SignalTermination(pending_signal)

    def _spawn_server(
        name: str,
        env: dict[str, str],
        log_path: Path | None = None,
    ) -> subprocess.Popen[Any]:
        nonlocal defer_signals
        defer_signals = True
        try:
            if log_path is not None:
                with log_path.open("wb") as log_fh:
                    proc = subprocess.Popen(
                        list(config.server_cmd),
                        env=env,
                        stdout=log_fh,
                        stderr=subprocess.STDOUT,
                    )
            else:
                proc = subprocess.Popen(
                    list(config.server_cmd),
                    env=env,
                )
            started_servers.append((name, proc))
        finally:
            defer_signals = False
        _check_pending_signal()
        return proc

    def _spawn_test_command(env: dict[str, str]) -> subprocess.Popen[Any]:
        nonlocal defer_signals, test_proc
        defer_signals = True
        try:
            proc = subprocess.Popen(
                list(config.command),
                env=env,
                start_new_session=True,
            )
            test_proc = proc
        finally:
            defer_signals = False
        _check_pending_signal()
        return proc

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
            container_name,
            "--env",
            f"POSTGRES_USER={config.pg_user}",
            "--env",
            f"POSTGRES_PASSWORD={config.pg_password}",
            "--env",
            f"POSTGRES_DB={config.pg_db}",
            "--publish",
            "127.0.0.1:0:5432",
            config.postgres_image,
        ]
        docker_run_started = True
        try:
            run_proc = runner(
                docker_run_cmd,
                max(config.ready_timeout, DOCKER_RUN_MIN_TIMEOUT),
            )
        except FileNotFoundError:
            docker_run_started = False
            print(
                f"conduit runner failed: phase={config.mode}:docker-run reason=command_not_found target=docker",
                file=stderr,
            )
            return 1
        except subprocess.TimeoutExpired:
            print(
                f"conduit runner failed: phase={config.mode}:docker-run container={container_name} reason=timeout",
                file=stderr,
            )
            return 1

        if run_proc.returncode != 0:
            detail = _sanitize_error_snippet(run_proc.stderr, redacted_secrets)
            msg = (
                f"conduit runner failed: phase={config.mode}:docker-run "
                f"container={container_name} exit_code={run_proc.returncode}"
            )
            if detail:
                msg = f"{msg} detail={detail}"
            print(msg, file=stderr)
            return 1

        try:
            container_id = parse_container_id(run_proc.stdout)
        except ValueError as exc:
            print(
                f"conduit runner failed: phase={config.mode}:docker-run "
                f"container={container_name} reason={exc}",
                file=stderr,
            )
            return 1

        try:
            port_proc = runner(
                ["docker", "port", container_id, "5432/tcp"],
                DOCKER_PORT_TIMEOUT,
            )
        except FileNotFoundError:
            print(
                f"conduit runner failed: phase={config.mode}:docker-port reason=command_not_found target=docker",
                file=stderr,
            )
            return 1
        except subprocess.TimeoutExpired:
            print(
                f"conduit runner failed: phase={config.mode}:docker-port "
                f"container={container_id} reason=timeout",
                file=stderr,
            )
            return 1

        if port_proc.returncode != 0:
            detail = _sanitize_error_snippet(port_proc.stderr, redacted_secrets)
            msg = (
                f"conduit runner failed: phase={config.mode}:docker-port "
                f"container={container_id} exit_code={port_proc.returncode}"
            )
            if detail:
                msg = f"{msg} detail={detail}"
            print(msg, file=stderr)
            return 1

        try:
            pg_host, pg_port = _parse_docker_host_port(port_proc.stdout, require_loopback=True)
        except ValueError as exc:
            print(
                f"conduit runner failed: phase={config.mode}:docker-port "
                f"container={container_id} reason={exc}",
                file=stderr,
            )
            return 1

        pg_result = wait_ready.wait_pg_ready(
            phase=f"{config.mode}:postgres",
            container=container_id,
            user=config.pg_user,
            database=config.pg_db,
            timeout=config.ready_timeout,
            probe_timeout=config.probe_timeout,
            interval=config.ready_interval,
            runner=runner,
        )
        if not pg_result.ok:
            print(wait_ready.format_failure(pg_result), file=stderr)
            return 1

        database_url = build_database_url(
            config.pg_user, config.pg_password, pg_host, pg_port, config.pg_db
        )
        # Allocate ephemeral HTTP port(s) right before spawning servers to minimize
        # the window between port selection and server bind.
        try:
            server_port, harness_port = _allocate_server_ports(config, exclude={pg_port})
        except ValueError as exc:
            print(
                f"conduit runner failed: phase={config.mode}:port-allocation reason={exc}",
                file=stderr,
            )
            return 1

        if config.capture_server_log:
            fd, raw_path = tempfile.mkstemp(
                prefix=f"void-{config.mode}-",
                suffix=".log",
                dir=str(log_dir) if log_dir is not None else None,
            )
            os.close(fd)
            server_log_path = Path(raw_path)

        base_server_env = dict(os.environ)
        base_server_env["DATABASE_URL"] = database_url
        base_server_env["JWT_SECRET"] = config.jwt_secret

        primary_env = dict(base_server_env)
        primary_env["PORT"] = str(server_port)
        primary_env["STATIC_DIR"] = config.static_dir
        primary_proc = _spawn_server("server", primary_env, log_path=server_log_path)

        if config.harness_static_dir is not None:
            assert harness_port is not None
            harness_env = dict(base_server_env)
            harness_env["PORT"] = str(harness_port)
            harness_env["STATIC_DIR"] = config.harness_static_dir
            _spawn_server("harness_server", harness_env)

        procs_by_pid = {proc.pid: proc for _, proc in started_servers}

        def _child_pid_alive(pid: int) -> bool:
            owned = procs_by_pid.get(pid)
            if owned is not None:
                return owned.poll() is None
            return wait_ready.is_pid_alive(pid)

        watched = [
            wait_ready.WatchedProcess(pid=proc.pid, name=name)
            for name, proc in started_servers
        ]

        if config.harness_static_dir is not None:
            assert harness_port is not None
            http_checks = [
                (f"{config.mode}:http-server", f"http://127.0.0.1:{server_port}/api/tags"),
                (
                    f"{config.mode}:http-harness",
                    f"http://127.0.0.1:{harness_port}/submit-harness.html",
                ),
            ]
        else:
            http_checks = [
                (f"{config.mode}:http", f"http://127.0.0.1:{server_port}/api/tags"),
            ]

        for phase, url in http_checks:
            http_result = wait_ready.wait_http_ready(
                phase=phase,
                url=url,
                watched=watched,
                timeout=config.ready_timeout,
                probe_timeout=config.probe_timeout,
                interval=config.ready_interval,
                pid_alive_fn=_child_pid_alive,
            )
            if not http_result.ok:
                print(wait_ready.format_failure(http_result), file=stderr)
                return 1

        if not config.command:
            interactive_ready = True
            srv_rc = primary_proc.wait()
            if srv_rc in (-signal.SIGINT, -signal.SIGTERM):
                return 0
            return _normalize_exit_code(srv_rc)

        child_env = dict(os.environ)
        base_url = f"http://127.0.0.1:{server_port}"
        child_env["BASE_URL"] = base_url
        child_env["CONDUIT_BASE_URL"] = base_url
        child_env["CONDUIT_API_URL"] = f"{base_url}/api"
        child_env["CONDUIT_PORT"] = str(server_port)
        child_env["PG_CONTAINER"] = container_id
        child_env["PG_PORT"] = str(pg_port)
        child_env["DATABASE_URL"] = database_url
        if harness_port is not None:
            child_env["HARNESS_URL"] = f"http://127.0.0.1:{harness_port}"
            child_env["HARNESS_PORT"] = str(harness_port)
        if server_log_path is not None:
            child_env["SERVER_LOG_FILE"] = str(server_log_path)

        spawned_test = _spawn_test_command(child_env)
        return _normalize_exit_code(spawned_test.wait())

    except _SignalTermination as exc:
        if not config.command and interactive_ready:
            return 0
        return 128 + exc.signum

    finally:
        if on_main_thread:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            to_stop: list[tuple[subprocess.Popen[Any], bool]] = []
            if test_proc is not None:
                to_stop.append((test_proc, True))
            for _, srv_proc in started_servers:
                to_stop.append((srv_proc, False))
            if to_stop:
                _stop_process_list(to_stop)

            cleanup_target = container_id or (container_name if docker_run_started else None)
            if cleanup_target is not None:
                _cleanup_container(cleanup_target, runner)

            if server_log_path is not None:
                try:
                    server_log_path.unlink(missing_ok=True)
                except OSError:
                    pass
        finally:
            if on_main_thread:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)


def _env_positive_float(name: str, default: float) -> float:
    return wait_ready._env_positive_float(name, default)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Conduit with an isolated PostgreSQL container and ephemeral loopback ports.",
    )
    parser.add_argument(
        "--mode",
        required=True,
        help="Recipe mode slug (e.g. conduit-run, conduit-api, submit-e2e).",
    )
    parser.add_argument(
        "--postgres-image",
        default=None,
        help="PostgreSQL Docker image reference (defaults to POSTGRES_IMAGE env var).",
    )
    parser.add_argument("--jwt-secret", required=True, help="JWT_SECRET for the Conduit server.")
    parser.add_argument("--static-dir", required=True, help="STATIC_DIR for the primary server.")
    parser.add_argument(
        "--harness-static-dir",
        default=None,
        help="Optional STATIC_DIR for a second harness server (submit-e2e).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Fixed loopback port for primary server (omit for ephemeral port).",
    )
    parser.add_argument(
        "--capture-server-log",
        action="store_true",
        help="Capture primary server stdout/stderr to a temporary SERVER_LOG_FILE.",
    )
    parser.add_argument(
        "--server-bin",
        default=DEFAULT_SERVER_BIN,
        help=f"Path to Conduit server executable (default: {DEFAULT_SERVER_BIN}).",
    )
    parser.add_argument("--pg-password", default="conduit", help="Disposable Postgres password.")
    parser.add_argument("--pg-user", default="postgres", help="Disposable Postgres user.")
    parser.add_argument("--pg-db", default="postgres", help="Disposable Postgres database.")
    parser.add_argument("--timeout", type=float, default=None, help="Readiness phase timeout (s).")
    parser.add_argument(
        "--probe-timeout", type=float, default=None, help="Per-probe readiness timeout (s)."
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=wait_ready.DEFAULT_INTERVAL,
        help="Readiness poll interval (s).",
    )
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Optional command to run after `--` (omit for interactive wait).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]

    postgres_image = args.postgres_image or os.environ.get("POSTGRES_IMAGE", "")
    try:
        if not postgres_image.strip():
            raise ValueError("--postgres-image or POSTGRES_IMAGE must be set")
        server_bin = Path(args.server_bin)
        if not server_bin.is_file():
            raise ValueError(f"server binary not found: {server_bin}")
        ready_timeout = (
            args.timeout
            if args.timeout is not None
            else _env_positive_float("VOID_READY_TIMEOUT", wait_ready.DEFAULT_TIMEOUT)
        )
        probe_timeout = (
            args.probe_timeout
            if args.probe_timeout is not None
            else _env_positive_float("VOID_READY_PROBE_TIMEOUT", wait_ready.DEFAULT_PROBE_TIMEOUT)
        )
        config = RunConfig(
            mode=args.mode,
            postgres_image=postgres_image,
            jwt_secret=args.jwt_secret,
            static_dir=args.static_dir,
            harness_static_dir=args.harness_static_dir,
            port=args.port,
            capture_server_log=args.capture_server_log,
            pg_password=args.pg_password,
            pg_user=args.pg_user,
            pg_db=args.pg_db,
            server_cmd=(str(server_bin),),
            command=tuple(command),
            ready_timeout=ready_timeout,
            probe_timeout=probe_timeout,
            ready_interval=args.interval,
        )
        _validate_config(config)
    except ValueError as exc:
        print(f"conduit runner configuration error: {exc}", file=sys.stderr)
        return 2

    return run_with_pg(config)


if __name__ == "__main__":
    raise SystemExit(main())
