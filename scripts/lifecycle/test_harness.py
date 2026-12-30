#!/usr/bin/env python3
"""Offline unit tests for shared lifecycle harness (`scripts/lifecycle/harness.py`)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from lifecycle import harness  # noqa: E402

_FAKE_SERVER_CODE = """
import http.server
import os
import signal
import sys
import threading
import time

mode = os.environ["FAKE_MODE"]
prefix = os.environ["LISTEN_PREFIX"]
probe_path = os.environ["PROBE_PATH"]
gate_path = os.environ.get("GATE_PATH", "")
blocked_path = os.environ.get("BLOCKED_PATH", "")
exit_code = int(os.environ.get("FAKE_EXIT_CODE", "143"))

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == probe_path:
            active_done.clear()
            try:
                if blocked_path:
                    with open(blocked_path, "w", encoding="utf-8") as fh:
                        fh.write("blocked\\n")
                if gate_path:
                    deadline = time.monotonic() + 10.0
                    while not os.path.exists(gate_path) and time.monotonic() < deadline:
                        time.sleep(0.02)
                if mode == "drop_on_shutdown":
                    self.connection.close()
                    return
                body = b'{"items":[]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                active_done.set()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        return

class EphemeralServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = False

active_done = threading.Event()
active_done.set()
srv = EphemeralServer(("127.0.0.1", 0), Handler)
actual_port = srv.server_address[1]

def _on_sigterm(_signum, _frame):
    if mode == "ignore_sigterm":
        return
    threading.Thread(target=srv.shutdown, daemon=True).start()

signal.signal(signal.SIGTERM, _on_sigterm)
print(f"{prefix}http://127.0.0.1:{actual_port}", flush=True)

srv.serve_forever(poll_interval=0.02)
srv.server_close()
active_done.wait(timeout=10.0)

if mode == "hang_after_close":
    time.sleep(30.0)
sys.exit(exit_code)
"""


class FakeTablePgController:
    def __init__(self, *, blocked_path: Path | None = None, gate_path: Path | None = None, leaked_sessions: int = 0) -> None:
        self.blocked_path = blocked_path
        self.gate_path = gate_path
        self.leaked_sessions = leaked_sessions
        self.lock_released = False
        self.locked_table: str | None = None
        self.checked_app_sessions = False
        self.checked_prefix_sessions = False

    def count_blocked_table_reads(
        self, server_app_name: str, *, table_name: str, timeout_s: float = 5.0
    ) -> int:
        if self.lock_released or self.blocked_path is None:
            return 0
        return 1 if self.blocked_path.exists() else 0

    def count_app_sessions(self, server_app_name: str, *, timeout_s: float = 5.0) -> int:
        self.checked_app_sessions = True
        return self.leaked_sessions

    def count_app_sessions_by_prefix(self, app_prefix: str, *, timeout_s: float = 5.0) -> int:
        self.checked_prefix_sessions = True
        return self.leaked_sessions

    @contextmanager
    def hold_table_exclusive_lock(
        self,
        *,
        table_name: str,
        control_app_name: str,
        lock_timeout_s: float = 5.0,
        unlock_timeout_s: float = 5.0,
    ):
        self.locked_table = table_name
        controller = self

        class _Handle:
            def is_alive(self) -> bool:
                return not controller.lock_released

            def release(self) -> None:
                if controller.lock_released:
                    return
                controller.lock_released = True
                if controller.gate_path is not None:
                    controller.gate_path.write_text("go\n", encoding="utf-8")

        handle = _Handle()
        try:
            yield handle
        finally:
            handle.release()


class SharedLifecycleHarnessTests(unittest.TestCase):
    def test_validate_sql_identifier(self) -> None:
        self.assertEqual(harness.validate_sql_identifier("shopping_items"), "shopping_items")
        self.assertEqual(harness.validate_sql_identifier("tags"), "tags")
        for bad in ("", "ShoppingItems", "1abc", "tags; DROP TABLE users", "a-b", "a b"):
            with self.assertRaises(ValueError):
                harness.validate_sql_identifier(bad)

    def test_generate_run_identity_supports_custom_prefixes(self) -> None:
        ident = harness.generate_run_identity(
            container_mode="acceptance",
            container_prefix="void-shopping",
            app_prefix="void-shopping",
            pid=42,
            token_hex="0123456789ab",
        )
        self.assertEqual(ident.container_name, "void-shopping-acceptance-42-0123456789ab")
        self.assertEqual(ident.app_name_prefix, "void-shopping-42-0123456789ab")
        self.assertEqual(ident.server_app_name("run1"), "void-shopping-42-0123456789ab-run1")

    def test_parse_listen_address_with_custom_prefix(self) -> None:
        self.assertEqual(
            harness.parse_listen_address(
                "Shopping listens on http://127.0.0.1:44444\n",
                listen_prefix="Shopping listens on ",
            ),
            ("127.0.0.1", 44444),
        )
        self.assertIsNone(
            harness.parse_listen_address(
                "Conduit listens on http://127.0.0.1:44444",
                listen_prefix="Shopping listens on ",
            )
        )
        with self.assertRaises(harness.LifecycleError):
            harness.parse_listen_address(
                "Shopping listens on http://127.0.0.1:0",
                listen_prefix="Shopping listens on ",
            )

    def test_security_headers_and_secret_detection(self) -> None:
        harness.assert_security_headers(
            {
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "strict-origin-when-cross-origin",
            },
            context="ok",
        )
        with self.assertRaises(harness.LifecycleError):
            harness.assert_security_headers({"X-Frame-Options": "DENY"}, context="missing")

        with self.assertRaises(harness.LifecycleError) as ctx:
            harness.assert_no_secrets_leaked("leaked=top-secret-xyz", ("top-secret-xyz",), context="t")
        self.assertNotIn("top-secret-xyz", str(ctx.exception))

    def _spawn_fake(
        self,
        tmpdir: Path,
        *,
        mode: str,
        with_lock_gate: bool,
        exit_code: int = 143,
    ) -> tuple[harness.ManagedServer, FakeTablePgController]:
        blocked_path = tmpdir / "blocked" if with_lock_gate else None
        gate_path = tmpdir / "gate" if with_lock_gate else None
        env = dict(os.environ)
        env["FAKE_MODE"] = mode
        env["LISTEN_PREFIX"] = "Shopping listens on "
        env["PROBE_PATH"] = "/api/items"
        if blocked_path is not None:
            env["BLOCKED_PATH"] = str(blocked_path)
        if gate_path is not None:
            env["GATE_PATH"] = str(gate_path)
        env["FAKE_EXIT_CODE"] = str(exit_code)
        proc = subprocess.Popen(
            [sys.executable, "-c", _FAKE_SERVER_CODE],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        try:
            server = harness.wait_for_listen_address(
                proc,
                app_name="void-shopping-fake-run1",
                timeout_s=5.0,
                secrets_to_redact=(),
                listen_prefix="Shopping listens on ",
                require_loopback=True,
            )
        except BaseException:
            if proc.poll() is None:
                proc.kill()
            for s in (proc.stdout, proc.stderr):
                if s is not None:
                    s.close()
            proc.wait(timeout=5.0)
            raise
        return server, FakeTablePgController(blocked_path=blocked_path, gate_path=gate_path)

    def test_verify_graceful_shutdown_generic_table_and_validator(self) -> None:
        identity = harness.generate_run_identity(
            container_mode="acceptance",
            container_prefix="void-shopping",
            app_prefix="void-shopping",
            pid=123,
            token_hex="deadbeef0001",
        )
        validated = False

        def _validate(resp: harness.HttpResponse) -> None:
            nonlocal validated
            body = resp.json_object()
            self.assertEqual(body.get("items"), [])
            validated = True

        with tempfile.TemporaryDirectory() as raw_tmp:
            server, pg = self._spawn_fake(Path(raw_tmp), mode="graceful", with_lock_gate=True)
            try:
                harness.verify_graceful_shutdown(
                    server=server,
                    pg=pg,
                    identity=identity,
                    table_name="shopping_items",
                    probe_path="/api/items",
                    validate_response=_validate,
                    graceful_shutdown_ms=2000,
                    lock_timeout=5.0,
                    http_timeout=5.0,
                    shutdown_slack=2.0,
                    session_drain_timeout=1.0,
                )
                self.assertEqual(pg.locked_table, "shopping_items")
                self.assertTrue(pg.checked_prefix_sessions)
                self.assertTrue(validated)
            finally:
                if server.proc.poll() is None:
                    server.proc.kill()
                    server.proc.wait(timeout=5.0)

    def test_stop_server_gracefully_for_restart_flow(self) -> None:
        identity = harness.generate_run_identity(
            container_mode="acceptance",
            container_prefix="void-shopping",
            app_prefix="void-shopping",
            pid=123,
            token_hex="deadbeef0002",
        )
        with tempfile.TemporaryDirectory() as raw_tmp:
            server, pg = self._spawn_fake(Path(raw_tmp), mode="graceful", with_lock_gate=False)
            try:
                harness.stop_server_gracefully(
                    server=server,
                    pg=pg,
                    identity=identity,
                    graceful_shutdown_ms=2000,
                    shutdown_slack=2.0,
                    session_drain_timeout=1.0,
                )
                self.assertTrue(pg.checked_app_sessions)
                self.assertEqual(server.proc.poll(), 143)
            finally:
                if server.proc.poll() is None:
                    server.proc.kill()
                    server.proc.wait(timeout=5.0)

    def test_assert_no_leaked_containers(self) -> None:
        def _clean(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout="111111111111 other\n", stderr="")

        harness.assert_no_leaked_containers(["222222222222"], ["void-shopping-1"], runner=_clean)

        def _leaked(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="222222222222 void-shopping-1\n", stderr=""
            )

        with self.assertRaises(harness.LifecycleError):
            harness.assert_no_leaked_containers(
                ["222222222222"], ["void-shopping-1"], runner=_leaked
            )


if __name__ == "__main__":
    unittest.main()
