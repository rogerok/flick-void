#!/usr/bin/env python3
"""Focused unit and CLI tests for `scripts/conduit/wait_ready.py`."""

from __future__ import annotations

import errno
import http.server
import importlib.util
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any

SCRIPT_PATH = Path(__file__).resolve().parent / "wait_ready.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("conduit_wait_ready", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["conduit_wait_ready"] = module
    spec.loader.exec_module(module)
    return module


def _unused_ephemeral_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _OkHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b'{"tags":[]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class _StatusHandlerFactory:
    @staticmethod
    def make(status_code: int) -> type[http.server.BaseHTTPRequestHandler]:
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = b"status"
                self.send_response(status_code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        return _Handler


class _StalledTcpServer:
    """Accepts TCP connections and deliberately never sends any bytes."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.05)
        self.port = int(self._sock.getsockname()[1])
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._accepted = 0
        self._thread = threading.Thread(target=self._run, daemon=True)

    @property
    def accepted_count(self) -> int:
        return self._accepted

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self._accepted += 1
            self._conns.append(conn)

    def __enter__(self) -> _StalledTcpServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        for conn in self._conns:
            try:
                conn.close()
            except OSError:
                pass
        try:
            self._sock.close()
        except OSError:
            pass


class _HeadersThenStallServer:
    """Sends HTTP 200 headers with Content-Length > 0 and stalls without sending body."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self._sock.settimeout(0.05)
        self.port = int(self._sock.getsockname()[1])
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self._conns.append(conn)
            try:
                conn.settimeout(0.2)
                conn.recv(4096)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 64\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                pass

    def __enter__(self) -> _HeadersThenStallServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        for conn in self._conns:
            try:
                conn.close()
            except OSError:
                pass
        try:
            self._sock.close()
        except OSError:
            pass


def _start_http_server(
    port: int = 0,
    handler: type[http.server.BaseHTTPRequestHandler] = _OkHandler,
) -> tuple[http.server.ThreadingHTTPServer, threading.Thread]:
    class _ReusableServer(http.server.ThreadingHTTPServer):
        allow_reuse_address = True

    server = _ReusableServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _wait_until_zombie_or_gone(pid: int, timeout: float = 2.0) -> None:
    """Wait until a child process has terminated (either zombie or gone)."""
    deadline = time.monotonic() + timeout
    has_proc = Path("/proc").is_dir()
    stat_path = Path(f"/proc/{pid}/stat")
    while time.monotonic() < deadline:
        if has_proc:
            try:
                text = stat_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ESRCH):
                    return
                raise
            close_paren = text.rfind(")")
            if close_paren != -1:
                fields = text[close_paren + 1 :].split()
                if fields and fields[0] in {"Z", "X", "x"}:
                    return
        else:
            try:
                proc = subprocess.run(
                    ["ps", "-o", "stat=", "-p", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=1.0,
                    check=False,
                )
            except FileNotFoundError as exc:
                raise unittest.SkipTest(
                    "neither /proc nor ps is available to observe zombie state"
                ) from exc
            if proc.returncode != 0:
                return
            state = proc.stdout.strip()
            if not state or "Z" in state or "X" in state:
                return
        time.sleep(0.01)
    raise AssertionError(f"process {pid} did not exit within {timeout}s")


class WaitReadyHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.wr = _load_module()

    def test_permanent_refusal_hits_bounded_deadline_without_secret_leaks(self) -> None:
        port = _unused_ephemeral_port()
        secret_jwt = "super-secret-jwt-value-999"
        secret_db_password = "topsecretpw"
        secret_db = f"postgres://postgres:{secret_db_password}@127.0.0.1:54329/postgres"
        env = dict(os.environ)
        env["JWT_SECRET"] = secret_jwt
        env["DATABASE_URL"] = secret_db

        started = time.monotonic()
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "http",
                "--phase",
                "conduit-api:http",
                "--url",
                f"http://127.0.0.1:{port}/api/tags?token={secret_jwt}",
                "--timeout",
                "0.35",
                "--probe-timeout",
                "0.15",
                "--interval",
                "0.05",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        elapsed = time.monotonic() - started

        self.assertNotEqual(proc.returncode, 0)
        self.assertLess(elapsed, 2.0)
        self.assertEqual(proc.stdout, "")
        lines = [line for line in proc.stderr.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"expected single-line diagnostic, got: {proc.stderr!r}")
        diag = lines[0]
        self.assertIn("phase=conduit-api:http", diag)
        self.assertIn("reason=deadline_exceeded", diag)
        self.assertIn("last_error=connection_refused", diag)
        self.assertIn(f"http://127.0.0.1:{port}/api/tags", diag)
        self.assertNotIn(secret_jwt, diag)
        self.assertNotIn(secret_db, diag)
        self.assertNotIn(secret_db_password, diag)
        self.assertNotIn("JWT_SECRET", diag)
        self.assertNotIn("DATABASE_URL", diag)

    def test_stalled_probe_is_bounded_by_per_probe_and_phase_deadlines(self) -> None:
        with _StalledTcpServer() as stalled:
            started = time.monotonic()
            result = self.wr.wait_http_ready(
                phase="conduit-e2e:http",
                url=f"http://127.0.0.1:{stalled.port}/api/tags",
                timeout=0.45,
                probe_timeout=0.15,
                interval=0.05,
            )
            elapsed = time.monotonic() - started

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "deadline_exceeded")
        self.assertEqual(result.last_error, "probe_timeout")
        # Must attempt more than one probe (proving per-probe timeout fired) and
        # remain tightly bounded by the phase deadline.
        self.assertGreaterEqual(stalled.accepted_count, 2)
        self.assertLess(elapsed, 1.5)

    def test_stalled_body_after_200_headers_is_bounded(self) -> None:
        with _HeadersThenStallServer() as stalled:
            started = time.monotonic()
            result = self.wr.wait_http_ready(
                phase="conduit-e2e:http",
                url=f"http://127.0.0.1:{stalled.port}/api/tags",
                timeout=0.35,
                probe_timeout=0.12,
                interval=0.04,
            )
            elapsed = time.monotonic() - started

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "deadline_exceeded")
        self.assertEqual(result.last_error, "probe_timeout")
        self.assertLess(elapsed, 1.5)

    def test_early_child_exit_stops_immediately_before_deadline(self) -> None:
        port = _unused_ephemeral_port()
        child = subprocess.Popen(
            [sys.executable, "-c", "import time, sys; time.sleep(0.12); sys.exit(1)"]
        )
        try:
            started = time.monotonic()
            result = self.wr.wait_http_ready(
                phase="conduit-api:http",
                url=f"http://127.0.0.1:{port}/api/tags",
                watched=[self.wr.WatchedProcess(pid=child.pid, name="server")],
                timeout=10.0,
                probe_timeout=1.0,
                interval=0.05,
            )
            elapsed = time.monotonic() - started
        finally:
            child.wait(timeout=2.0)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "child_exited")
        self.assertEqual(result.exited_process, self.wr.WatchedProcess(pid=child.pid, name="server"))
        self.assertLess(elapsed, 1.5)
        diag = self.wr.format_failure(result)
        self.assertIn("phase=conduit-api:http", diag)
        self.assertIn("reason=child_exited", diag)
        self.assertIn(f"pid={child.pid}", diag)
        self.assertIn("(server)", diag)

    def test_stale_http_200_does_not_mask_reaped_exited_child(self) -> None:
        server, thread = _start_http_server()
        try:
            port = server.server_address[1]
            dead_child = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(1)"])
            dead_pid = dead_child.pid
            dead_child.wait(timeout=2.0)

            result = self.wr.wait_http_ready(
                phase="conduit-api:http",
                url=f"http://127.0.0.1:{port}/api/tags",
                watched=[self.wr.WatchedProcess(pid=dead_pid, name="server")],
                timeout=5.0,
                probe_timeout=1.0,
                interval=0.05,
            )
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "child_exited")
            self.assertEqual(result.exited_process.pid, dead_pid)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_stale_http_200_does_not_mask_unreaped_zombie_child(self) -> None:
        """Simulates bash `cmd &` where a crashed server stays a zombie until bash reaps it."""
        server, thread = _start_http_server()
        zombie_child = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(1)"])
        try:
            port = server.server_address[1]
            _wait_until_zombie_or_gone(zombie_child.pid)

            result = self.wr.wait_http_ready(
                phase="conduit-api:http",
                url=f"http://127.0.0.1:{port}/api/tags",
                watched=[self.wr.WatchedProcess(pid=zombie_child.pid, name="server")],
                timeout=5.0,
                probe_timeout=1.0,
                interval=0.05,
            )
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "child_exited")
            self.assertEqual(result.exited_process.pid, zombie_child.pid)
        finally:
            zombie_child.wait(timeout=2.0)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_child_dying_during_http_probe_is_caught_by_post_probe_check(self) -> None:
        """Even if child was alive before the HTTP 200 probe, exiting during the probe fails."""
        server, thread = _start_http_server()
        try:
            port = server.server_address[1]
            checks = [True, False]

            def fake_alive(_pid: int) -> bool:
                return checks.pop(0) if checks else False

            result = self.wr.wait_http_ready(
                phase="conduit-api:http",
                url=f"http://127.0.0.1:{port}/api/tags",
                watched=[self.wr.WatchedProcess(pid=424242, name="server")],
                timeout=5.0,
                probe_timeout=1.0,
                interval=0.05,
                pid_alive_fn=fake_alive,
            )
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "child_exited")
            self.assertEqual(result.exited_process.pid, 424242)
            self.assertEqual(checks, [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_temporary_refusal_followed_by_success(self) -> None:
        port = _unused_ephemeral_port()
        alive_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        holder: list[tuple[http.server.ThreadingHTTPServer, threading.Thread]] = []
        start_error: list[BaseException] = []

        def delayed_start() -> None:
            time.sleep(0.20)
            try:
                holder.append(_start_http_server(port=port))
            except BaseException as exc:  # pragma: no cover
                start_error.append(exc)

        starter = threading.Thread(target=delayed_start, daemon=True)
        starter.start()
        try:
            result = self.wr.wait_http_ready(
                phase="conduit-run:http",
                url=f"http://127.0.0.1:{port}/api/tags",
                watched=[self.wr.WatchedProcess(pid=alive_child.pid, name="server")],
                timeout=5.0,
                probe_timeout=0.5,
                interval=0.05,
            )
        finally:
            starter.join(timeout=2.0)
            alive_child.terminate()
            alive_child.wait(timeout=2.0)
            for srv, th in holder:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2.0)

        self.assertEqual(start_error, [])
        self.assertTrue(result.ok)
        self.assertGreaterEqual(result.attempts, 2)

    def test_non_2xx_http_status_is_not_ready(self) -> None:
        server, thread = _start_http_server(handler=_StatusHandlerFactory.make(503))
        try:
            port = server.server_address[1]
            result = self.wr.wait_http_ready(
                phase="conduit-api:http",
                url=f"http://127.0.0.1:{port}/api/tags",
                timeout=0.25,
                probe_timeout=0.1,
                interval=0.04,
            )
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "deadline_exceeded")
            self.assertEqual(result.last_error, "http_status_503")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_multi_pid_stops_immediately_when_second_submit_child_exits(self) -> None:
        port = _unused_ephemeral_port()
        server_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        harness_child = subprocess.Popen(
            [sys.executable, "-c", "import time, sys; time.sleep(0.10); sys.exit(1)"]
        )
        try:
            started = time.monotonic()
            result = self.wr.wait_http_ready(
                phase="submit-e2e:http-server",
                url=f"http://127.0.0.1:{port}/api/tags",
                watched=[
                    self.wr.WatchedProcess(pid=server_child.pid, name="server"),
                    self.wr.WatchedProcess(pid=harness_child.pid, name="harness_server"),
                ],
                timeout=10.0,
                probe_timeout=1.0,
                interval=0.05,
            )
            elapsed = time.monotonic() - started
        finally:
            server_child.terminate()
            server_child.wait(timeout=2.0)
            harness_child.wait(timeout=2.0)

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "child_exited")
        self.assertEqual(
            result.exited_process,
            self.wr.WatchedProcess(pid=harness_child.pid, name="harness_server"),
        )
        self.assertLess(elapsed, 1.5)


class WaitReadyPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.wr = _load_module()

    def test_pg_temporary_failure_followed_by_success(self) -> None:
        calls: list[list[str]] = []
        psql_attempts = 0

        def fake_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            nonlocal psql_attempts
            calls.append(cmd)
            self.assertGreater(timeout, 0)
            if cmd[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="running\n", stderr="")
            psql_attempts += 1
            rc = 2 if psql_attempts < 3 else 0
            return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

        now = [0.0]

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(dt: float) -> None:
            now[0] += dt

        result = self.wr.wait_pg_ready(
            phase="conduit-api:postgres",
            container="void-conduit-api-db",
            timeout=10.0,
            probe_timeout=2.0,
            interval=0.25,
            runner=fake_runner,
            clock=fake_clock,
            sleep_fn=fake_sleep,
        )

        self.assertTrue(result.ok)
        self.assertEqual(psql_attempts, 3)
        self.assertGreaterEqual(len(calls), 6)

    def test_pg_stopped_container_fails_immediately(self) -> None:
        psql_called = False

        def fake_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            nonlocal psql_called
            if cmd[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="exited\n", stderr="")
            psql_called = True
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        result = self.wr.wait_pg_ready(
            phase="conduit-api:postgres",
            container="void-conduit-api-db",
            timeout=30.0,
            probe_timeout=2.0,
            interval=0.25,
            runner=fake_runner,
        )

        self.assertFalse(result.ok)
        self.assertFalse(psql_called)
        self.assertEqual(result.reason, "container_stopped")
        self.assertEqual(result.last_error, "status=exited")
        diag = self.wr.format_failure(result)
        self.assertIn("phase=conduit-api:postgres", diag)
        self.assertIn("target=void-conduit-api-db", diag)
        self.assertIn("reason=container_stopped", diag)

    def test_pg_removed_container_fails_immediately(self) -> None:
        """With `docker run --rm`, a crashed container vanishes and `docker inspect` exits 1."""

        def fake_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="Error: No such object: void-conduit-api-db"
                )
            raise AssertionError("psql should not run when container is missing")

        result = self.wr.wait_pg_ready(
            phase="conduit-api:postgres",
            container="void-conduit-api-db",
            timeout=30.0,
            probe_timeout=2.0,
            interval=0.25,
            runner=fake_runner,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "container_missing")

    def test_pg_stalled_probe_respects_probe_timeout_and_phase_deadline(self) -> None:
        observed_timeouts: list[float] = []
        now = [0.0]

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(dt: float) -> None:
            now[0] += dt

        def fake_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="running\n", stderr="")
            observed_timeouts.append(timeout)
            now[0] += timeout
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        result = self.wr.wait_pg_ready(
            phase="conduit-e2e:postgres",
            container="void-conduit-e2e-db",
            timeout=5.0,
            probe_timeout=2.0,
            interval=0.5,
            runner=fake_runner,
            clock=fake_clock,
            sleep_fn=fake_sleep,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "deadline_exceeded")
        self.assertEqual(result.last_error, "probe_timeout")
        # Both stalled probes use the full 2.0s per-probe cap within the 5.0s phase budget.
        self.assertEqual(observed_timeouts, [2.0, 2.0])
        self.assertLessEqual(now[0], 5.0)

    def test_pg_probe_timeout_is_clamped_to_remaining_phase_budget(self) -> None:
        observed_timeouts: list[float] = []
        now = [0.0]

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(dt: float) -> None:
            now[0] += dt

        def fake_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="running\n", stderr="")
            observed_timeouts.append(timeout)
            now[0] += timeout
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        result = self.wr.wait_pg_ready(
            phase="conduit-e2e:postgres",
            container="void-conduit-e2e-db",
            timeout=3.5,
            probe_timeout=2.0,
            interval=0.5,
            runner=fake_runner,
            clock=fake_clock,
            sleep_fn=fake_sleep,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "deadline_exceeded")
        self.assertEqual(observed_timeouts, [2.0, 1.0])
        self.assertLessEqual(now[0], 3.5)

    def test_pg_container_dying_after_psql_success_is_rejected(self) -> None:
        inspect_states = ["running\n", "exited\n"]

        def fake_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            if cmd[:2] == ["docker", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=inspect_states.pop(0), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")

        result = self.wr.wait_pg_ready(
            phase="conduit-run:postgres",
            container="void-conduit-run-db",
            timeout=10.0,
            probe_timeout=2.0,
            interval=0.1,
            runner=fake_runner,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "container_stopped")

    def test_pg_deadline_exhausted_at_psql_completion_fails_instead_of_overrunning(self) -> None:
        now = [0.0]
        inspect_calls = 0

        def fake_clock() -> float:
            return now[0]

        def fake_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            nonlocal inspect_calls
            if cmd[:2] == ["docker", "inspect"]:
                inspect_calls += 1
                return subprocess.CompletedProcess(cmd, 0, stdout="running\n", stderr="")
            now[0] = 5.0
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")

        result = self.wr.wait_pg_ready(
            phase="conduit-run:postgres",
            container="void-conduit-run-db",
            timeout=5.0,
            probe_timeout=2.0,
            interval=0.1,
            runner=fake_runner,
            clock=fake_clock,
        )

        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "deadline_exceeded")
        self.assertEqual(inspect_calls, 1)

    def test_pg_transient_inspect_error_retries_until_ready(self) -> None:
        inspect_calls = 0

        def fake_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            nonlocal inspect_calls
            if cmd[:2] == ["docker", "inspect"]:
                inspect_calls += 1
                if inspect_calls == 1:
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="", stderr="Error response from daemon: temporary error"
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="running\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")

        now = [0.0]

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(dt: float) -> None:
            now[0] += dt

        result = self.wr.wait_pg_ready(
            phase="conduit-api:postgres",
            container="void-conduit-api-db",
            timeout=5.0,
            probe_timeout=1.0,
            interval=0.1,
            runner=fake_runner,
            clock=fake_clock,
            sleep_fn=fake_sleep,
        )

        self.assertTrue(result.ok)
        self.assertEqual(inspect_calls, 3)

    def test_pg_empty_or_socket_no_such_stderr_is_transient_not_container_missing(self) -> None:
        inspect_calls = 0

        def fake_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            nonlocal inspect_calls
            if cmd[:2] == ["docker", "inspect"]:
                inspect_calls += 1
                if inspect_calls == 1:
                    return subprocess.CompletedProcess(cmd, -15, stdout="", stderr="")
                if inspect_calls == 2:
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="",
                        stderr="Cannot connect to the Docker daemon: no such file or directory",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="running\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")

        now = [0.0]

        def fake_clock() -> float:
            return now[0]

        def fake_sleep(dt: float) -> None:
            now[0] += dt

        result = self.wr.wait_pg_ready(
            phase="conduit-api:postgres",
            container="void-conduit-api-db",
            timeout=5.0,
            probe_timeout=1.0,
            interval=0.1,
            runner=fake_runner,
            clock=fake_clock,
            sleep_fn=fake_sleep,
        )

        self.assertTrue(result.ok)
        self.assertEqual(inspect_calls, 4)


class WaitReadyValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.wr = _load_module()

    def test_sanitize_url_strips_userinfo_query_and_fragment(self) -> None:
        sanitized = self.wr.sanitize_url(
            "http://user:secret@127.0.0.1:8037/api/tags?token=abc#frag"
        )
        self.assertEqual(sanitized, "http://127.0.0.1:8037/api/tags")

    def test_parse_watched_process_accepts_bare_and_named_pids(self) -> None:
        self.assertEqual(
            self.wr.parse_watched_process("1234"),
            self.wr.WatchedProcess(pid=1234, name=None),
        )
        self.assertEqual(
            self.wr.parse_watched_process("harness_server=5678"),
            self.wr.WatchedProcess(pid=5678, name="harness_server"),
        )
        with self.assertRaises(ValueError):
            self.wr.parse_watched_process("0")
        with self.assertRaises(ValueError):
            self.wr.parse_watched_process("-5")
        with self.assertRaises(ValueError):
            self.wr.parse_watched_process("server=notanint")

    def test_bash_background_crashed_child_not_masked_by_stale_http_server(self) -> None:
        server, thread = _start_http_server()
        try:
            port = server.server_address[1]
            bash_cmd = (
                f"{sys.executable} -c 'import sys; sys.exit(1)' &\n"
                "server=$!\n"
                "sleep 0.05\n"
                f"{sys.executable} {SCRIPT_PATH} http "
                "--phase conduit-api:http "
                f"--url http://127.0.0.1:{port}/api/tags "
                '--pid "server=$server" '
                "--timeout 5 --probe-timeout 1 --interval 0.05\n"
            )
            proc = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", bash_cmd],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("phase=conduit-api:http", proc.stderr)
            self.assertIn("reason=child_exited", proc.stderr)
            self.assertIn("(server)", proc.stderr)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_invalid_timeout_env_does_not_echo_value(self) -> None:
        env = dict(os.environ)
        env["VOID_READY_TIMEOUT"] = "secret-bad-timeout-value"
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "http",
                "--phase",
                "conduit-api:http",
                "--url",
                "http://127.0.0.1:8037/api/tags",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("VOID_READY_TIMEOUT", proc.stderr)
        self.assertNotIn("secret-bad-timeout-value", proc.stderr)

    def test_cli_accepts_multiple_pid_flags_like_submit_e2e(self) -> None:
        port = _unused_ephemeral_port()
        bash_cmd = (
            f"{sys.executable} -c 'import time; time.sleep(10)' &\n"
            "server=$!\n"
            f"{sys.executable} -c 'import time, sys; time.sleep(0.08); sys.exit(1)' &\n"
            "harness_server=$!\n"
            "trap 'kill \"$server\" \"$harness_server\" 2>/dev/null || true' EXIT\n"
            f"{sys.executable} {SCRIPT_PATH} http "
            "--phase submit-e2e:http-server "
            f"--url http://127.0.0.1:{port}/api/tags "
            '--pid "server=$server" '
            '--pid "harness_server=$harness_server" '
            "--timeout 10 --probe-timeout 1 --interval 0.05\n"
        )
        started = time.monotonic()
        proc = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", bash_cmd],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        elapsed = time.monotonic() - started
        self.assertNotEqual(proc.returncode, 0)
        self.assertLess(elapsed, 2.0)
        self.assertIn("phase=submit-e2e:http-server", proc.stderr)
        self.assertIn("reason=child_exited", proc.stderr)
        self.assertIn("(harness_server)", proc.stderr)


if __name__ == "__main__":
    unittest.main()
