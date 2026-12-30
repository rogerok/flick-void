#!/usr/bin/env python3
"""First-party Go server lifecycle, isolation, cancellation, and shutdown verifier.

Reuses app-agnostic Go + PostgreSQL lifecycle primitives from `scripts/lifecycle/harness.py`
to verify the real Go Conduit HTTP server (`flick-main` and `flick-lifecycle`) against a
disposable PostgreSQL 17 container:
1. Per-run isolation (unique container name/ID, PG user/password/db, `application_name`,
   ephemeral loopback PG port, OS-assigned HTTP port 0 via test `ServeOptions`).
2. Negative startup checks against production `flick-main` (invalid `PORT`, empty/blank
   `JWT_SECRET`, occupied TCP socket).
3. Ephemeral port-0 startup (`flick-lifecycle`) with bounded readiness probes on the
   actual bound port for `/api/tags` and `/` (built SPA).
4. Overlapping concurrent `GET /api/user` isolation across user A (`200`/A), user B
   (`200`/B), guest (`401`), and invalid token (`401`), verifying
   `Void.Security.Headers.default_policy` headers on both `200` and `401`.
5. Observable PostgreSQL cancellation & recovery on `tags` (`pg_locks`).
6. Deterministic graceful `SIGTERM` shutdown with explicit grace period + pre-teardown
   verification of clean exit (`143`), closed TCP port, and zero `pg_stat_activity` rows.
7. Concurrent multi-run mode (`--concurrent-runs N`).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

_SCRIPT_DIR = Path(__file__).resolve().parent
_SCRIPTS_ROOT = _SCRIPT_DIR.parent
for _path in (_SCRIPT_DIR, _SCRIPTS_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import run_with_pg  # noqa: E402
from lifecycle import harness as lh  # noqa: E402

DEFAULT_MAIN_BIN = "examples/conduit/server/dist/flick-main"
DEFAULT_LIFECYCLE_BIN = "examples/conduit/server/dist/flick-lifecycle"
DEFAULT_STATIC_DIR = "examples/conduit/app/dist"
DEFAULT_GRACEFUL_SHUTDOWN_MS = lh.DEFAULT_GRACEFUL_SHUTDOWN_MS
MIN_GRACEFUL_SHUTDOWN_MS = lh.MIN_GRACEFUL_SHUTDOWN_MS
MAX_GRACEFUL_SHUTDOWN_MS = lh.MAX_GRACEFUL_SHUTDOWN_MS

DEFAULT_READY_TIMEOUT = lh.DEFAULT_READY_TIMEOUT
DEFAULT_PROBE_TIMEOUT = lh.DEFAULT_PROBE_TIMEOUT
DEFAULT_READY_INTERVAL = lh.DEFAULT_READY_INTERVAL
DEFAULT_STARTUP_FAIL_TIMEOUT = lh.DEFAULT_STARTUP_FAIL_TIMEOUT
DEFAULT_LOCK_TIMEOUT = lh.DEFAULT_LOCK_TIMEOUT
DEFAULT_CANCEL_TIMEOUT = lh.DEFAULT_CANCEL_TIMEOUT
DEFAULT_HTTP_TIMEOUT = lh.DEFAULT_HTTP_TIMEOUT
DEFAULT_SHUTDOWN_SLACK = lh.DEFAULT_SHUTDOWN_SLACK
DEFAULT_SESSION_DRAIN_TIMEOUT = lh.DEFAULT_SESSION_DRAIN_TIMEOUT
DEFAULT_ISOLATION_ROUNDS = 6

EXPECTED_SECURITY_HEADERS = lh.EXPECTED_SECURITY_HEADERS
EXPECTED_SIGTERM_EXIT_CODE = lh.EXPECTED_SIGTERM_EXIT_CODE

_LISTEN_PREFIX = "Conduit listens on "
_READINESS_MARKER = "Conduit listens on"

CommandRunner = lh.CommandRunner
ClockFn = lh.ClockFn
SleepFn = lh.SleepFn
LifecycleError = lh.LifecycleError
_SignalTermination = lh.SignalTermination
RunIdentity = lh.RunIdentity
HttpResponse = lh.HttpResponse
ManagedServer = lh.ManagedServer
TagsLockHandle = lh.TableLockHandle

build_database_url_with_app_name = lh.build_database_url_with_app_name
sanitize_output_excerpt = lh.sanitize_output_excerpt
assert_no_secrets_leaked = lh.assert_no_secrets_leaked
assert_security_headers = lh.assert_security_headers
_connect_host = lh.connect_host
http_request = lh.http_request
tcp_port_refuses_connection = lh.tcp_port_refuses_connection
wait_for_marker = lh.wait_for_marker
poll_until = lh.poll_until
assert_disjoint_concurrent_summaries = lh.assert_disjoint_concurrent_summaries
_assert_no_leaked_containers = lh.assert_no_leaked_containers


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


def _validate_config(config: LifecycleConfig) -> None:
    if not config.postgres_image.strip():
        raise ValueError("postgres_image must be non-empty")
    if not config.main_bin.strip():
        raise ValueError("main_bin must be non-empty")
    if not config.lifecycle_bin.strip():
        raise ValueError("lifecycle_bin must be non-empty")
    if not config.static_dir.strip():
        raise ValueError("static_dir must be non-empty")
    lh.validate_graceful_shutdown_ms(config.graceful_shutdown_ms)
    lh.validate_positive_float(config.ready_timeout, "ready_timeout")
    lh.validate_positive_float(config.probe_timeout, "probe_timeout")
    lh.validate_non_negative_float(config.ready_interval, "ready_interval")
    lh.validate_positive_float(config.startup_fail_timeout, "startup_fail_timeout")
    lh.validate_positive_float(config.lock_timeout, "lock_timeout")
    lh.validate_positive_float(config.cancel_timeout, "cancel_timeout")
    lh.validate_positive_float(config.http_timeout, "http_timeout")
    lh.validate_positive_float(config.shutdown_slack, "shutdown_slack")
    lh.validate_positive_float(config.session_drain_timeout, "session_drain_timeout")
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
    """Create globally unique per-run Conduit Docker, PostgreSQL, and app identities."""
    return lh.generate_run_identity(
        container_mode="lifecycle",
        container_prefix="void-conduit",
        app_prefix="void-lifecycle",
        pid=pid,
        token_hex=token_hex,
        pg_password=pg_password,
        jwt_secret=jwt_secret,
    )


def parse_listen_address(line: str) -> tuple[str, int] | None:
    """Parse `Conduit listens on http://<host>:<port>` and validate port 1..65535."""
    return lh.parse_listen_address(line, listen_prefix=_LISTEN_PREFIX)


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
    return lh.wait_for_listen_address(
        proc,
        app_name=app_name,
        timeout_s=timeout_s,
        secrets_to_redact=secrets_to_redact,
        listen_prefix=_LISTEN_PREFIX,
        require_loopback=require_loopback,
        clock=clock,
    )


def assert_negative_start(
    cmd: Sequence[str],
    env: Mapping[str, str],
    *,
    label: str,
    timeout_s: float,
    forbidden_secrets: Sequence[str],
    expected_stderr_substring: str | None = None,
) -> None:
    """Verify a negative Conduit startup exits non-zero with no readiness or secret leaks."""
    lh.assert_negative_start(
        cmd,
        env,
        label=label,
        timeout_s=timeout_s,
        forbidden_secrets=forbidden_secrets,
        readiness_marker=_READINESS_MARKER,
        expected_stderr_substring=expected_stderr_substring,
    )


class PgController(lh.PgController):
    """Conduit-specific convenience subclass adding `tags`-table lock helpers."""

    def count_blocked_tags_reads(
        self, server_app_name: str, *, timeout_s: float = DEFAULT_PROBE_TIMEOUT
    ) -> int:
        return self.count_blocked_table_reads(
            server_app_name, table_name="tags", timeout_s=timeout_s
        )

    def count_active_tags_queries(
        self, server_app_name: str, *, timeout_s: float = DEFAULT_PROBE_TIMEOUT
    ) -> int:
        return self.count_active_table_queries(
            server_app_name, table_name="tags", timeout_s=timeout_s
        )

    def count_granted_tags_exclusive_lock(
        self, control_app_name: str, *, timeout_s: float = DEFAULT_PROBE_TIMEOUT
    ) -> int:
        return self.count_granted_table_exclusive_lock(
            control_app_name, table_name="tags", timeout_s=timeout_s
        )

    @contextmanager
    def hold_tags_exclusive_lock(
        self,
        *,
        control_app_name: str,
        lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT,
        unlock_timeout_s: float = 5.0,
    ) -> Generator[TagsLockHandle]:
        with self.hold_table_exclusive_lock(
            table_name="tags",
            control_app_name=control_app_name,
            lock_timeout_s=lock_timeout_s,
            unlock_timeout_s=unlock_timeout_s,
        ) as handle:
            yield handle


def _validate_tags_response(resp: HttpResponse) -> None:
    tags_json = resp.json_object()
    if not isinstance(tags_json.get("tags"), list):
        raise LifecycleError(f"/api/tags missing list 'tags': {tags_json!r}")


def verify_negative_startups(
    *,
    config: LifecycleConfig,
    identity: RunIdentity,
    pg_host: str,
    pg_port: int,
    pg: lh.PgController,
) -> None:
    """Verify bad port, empty/blank secret, and occupied socket against `flick-main`."""
    lh.verify_negative_startups(
        main_bin=config.main_bin,
        identity=identity,
        pg_host=pg_host,
        pg_port=pg_port,
        pg=pg,
        readiness_marker=_READINESS_MARKER,
        extra_env={"STATIC_DIR": config.static_dir},
        startup_fail_timeout=config.startup_fail_timeout,
        probe_timeout=config.probe_timeout,
        session_drain_timeout=config.session_drain_timeout,
    )


def verify_readiness_and_spa(
    *,
    server: ManagedServer,
    config: LifecycleConfig,
    identity: RunIdentity,
) -> None:
    """Probe `/api/tags` and `/` (built SPA) on the server's actual bound port."""
    lh.wait_server_http_ready(
        server=server,
        path="/api/tags",
        phase="lifecycle:api-tags",
        ready_timeout=config.ready_timeout,
        probe_timeout=config.probe_timeout,
        ready_interval=config.ready_interval,
    )

    tags_resp = http_request(
        server.host, server.port, "GET", "/api/tags", timeout_s=config.http_timeout
    )
    if tags_resp.status != 200:
        raise LifecycleError(f"/api/tags expected 200, got {tags_resp.status}")
    _validate_tags_response(tags_resp)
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
        raise LifecycleError(f"registering {username} failed with status={resp.status}")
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
    pg: lh.PgController,
    config: LifecycleConfig,
    identity: RunIdentity,
) -> None:
    """Lock `tags`, observe server's blocked read in `pg_locks`, abort HTTP, verify recovery."""
    lh.verify_pg_cancellation_and_recovery(
        server=server,
        pg=pg,
        identity=identity,
        table_name="tags",
        probe_path="/api/tags",
        validate_response=_validate_tags_response,
        lock_timeout=config.lock_timeout,
        cancel_timeout=config.cancel_timeout,
        probe_timeout=config.probe_timeout,
        http_timeout=config.http_timeout,
    )


def verify_graceful_shutdown(
    *,
    server: ManagedServer,
    pg: Any,
    config: LifecycleConfig,
    identity: RunIdentity,
) -> None:
    """Verify deterministic graceful `SIGTERM` drain, clean exit, closed port, and zero PG sessions."""
    lh.verify_graceful_shutdown(
        server=server,
        pg=pg,
        identity=identity,
        table_name="tags",
        probe_path="/api/tags",
        validate_response=_validate_tags_response,
        graceful_shutdown_ms=config.graceful_shutdown_ms,
        lock_timeout=config.lock_timeout,
        probe_timeout=config.probe_timeout,
        http_timeout=config.http_timeout,
        shutdown_slack=config.shutdown_slack,
        session_drain_timeout=config.session_drain_timeout,
    )


def run_single_lifecycle_verification(
    config: LifecycleConfig,
    *,
    identity: RunIdentity | None = None,
    runner: CommandRunner = run_with_pg._default_runner,
    stderr: TextIO = sys.stderr,
) -> dict[str, Any]:
    """Execute one complete isolated Conduit Go server lifecycle verification run."""
    _validate_config(config)
    run_id = identity or generate_run_identity()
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
        with lh.disposable_postgres(
            postgres_image=config.postgres_image,
            identity=run_id,
            ready_timeout=config.ready_timeout,
            probe_timeout=config.probe_timeout,
            ready_interval=config.ready_interval,
            phase="lifecycle:postgres",
            runner=runner,
        ) as pg_inst:
            # 1. Negative startup checks against production `flick-main`.
            verify_negative_startups(
                config=config,
                identity=run_id,
                pg_host=pg_inst.host,
                pg_port=pg_inst.port,
                pg=pg_inst.pg,
            )

            # 2. Launch `flick-lifecycle` with OS-assigned port 0 & explicit grace period.
            server = lh.spawn_lifecycle_server(
                lifecycle_bin=config.lifecycle_bin,
                identity=run_id,
                app_suffix="main",
                pg_host=pg_inst.host,
                pg_port=pg_inst.port,
                listen_prefix=_LISTEN_PREFIX,
                graceful_shutdown_ms=config.graceful_shutdown_ms,
                ready_timeout=config.ready_timeout,
                extra_env={"STATIC_DIR": config.static_dir},
                tracked_procs=tracked_procs,
            )

            # 3. Probe `/api/tags` on actual bound port and `/` for built SPA.
            verify_readiness_and_spa(server=server, config=config, identity=run_id)

            # 4. Overlapping concurrent `GET /api/user` isolation + security headers.
            verify_concurrent_request_isolation(server=server, config=config, identity=run_id)

            # 5. Observable PostgreSQL cancellation & recovery.
            verify_pg_cancellation_and_recovery(
                server=server, pg=pg_inst.pg, config=config, identity=run_id
            )

            # 6. Deterministic graceful shutdown + pre-teardown verification.
            verify_graceful_shutdown(
                server=server, pg=pg_inst.pg, config=config, identity=run_id
            )

            return {
                "ok": True,
                "run_id": run_id.run_id,
                "container_name": pg_inst.container_name,
                "container_id": pg_inst.container_id,
                "pg_db": run_id.pg_db,
                "pg_port": pg_inst.port,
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
        finally:
            if on_main_thread:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)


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
