#!/usr/bin/env python3
"""Offline unit tests for `scripts/conduit/verify_go_lifecycle.py`."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPT_PATH = SCRIPT_DIR / "verify_go_lifecycle.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("conduit_verify_go_lifecycle", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["conduit_verify_go_lifecycle"] = module
    spec.loader.exec_module(module)
    return module


_FAKE_GRACEFUL_SERVER_CODE = """
import http.server
import os
import signal
import socket
import sys
import threading
import time

mode = os.environ["FAKE_MODE"]
gate_path = os.environ["GATE_PATH"]
blocked_path = os.environ["BLOCKED_PATH"]
exit_code = int(os.environ.get("FAKE_EXIT_CODE", "143"))

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/tags":
            active_done.clear()
            try:
                with open(blocked_path, "w", encoding="utf-8") as fh:
                    fh.write("blocked\\n")
                deadline = time.monotonic() + 10.0
                while not os.path.exists(gate_path) and time.monotonic() < deadline:
                    time.sleep(0.02)
                if mode == "drop_on_shutdown":
                    self.connection.close()
                    return
                body = b'{"tags":[]}'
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
print("migrations applied: [1, 2, 3, 4]", flush=True)
print(f"Conduit listens on http://127.0.0.1:{actual_port}", flush=True)

srv.serve_forever(poll_interval=0.02)
srv.server_close()
active_done.wait(timeout=10.0)

if mode == "hang_after_close":
    time.sleep(30.0)
sys.exit(exit_code)
"""


class FakePgController:
    """In-memory stand-in for `PgController` driving deterministic lock/session state."""

    def __init__(self, *, blocked_path: Path, gate_path: Path, leaked_sessions: int = 0) -> None:
        self.blocked_path = blocked_path
        self.gate_path = gate_path
        self.leaked_sessions = leaked_sessions
        self.lock_released = False
        self.checked_sessions = False

    def count_blocked_tags_reads(self, server_app_name: str, *, timeout_s: float = 5.0) -> int:
        if self.lock_released:
            return 0
        return 1 if self.blocked_path.exists() else 0

    def count_app_sessions_by_prefix(self, app_prefix: str, *, timeout_s: float = 5.0) -> int:
        self.checked_sessions = True
        return self.leaked_sessions

    @contextmanager
    def hold_tags_exclusive_lock(
        self, *, control_app_name: str, lock_timeout_s: float = 5.0, unlock_timeout_s: float = 5.0
    ):
        controller = self

        class _Handle:
            def is_alive(self) -> bool:
                return not controller.lock_released

            def release(self) -> None:
                if controller.lock_released:
                    return
                controller.lock_released = True
                controller.gate_path.write_text("go\n", encoding="utf-8")

        handle = _Handle()
        try:
            yield handle
        finally:
            handle.release()


class VerifyGoLifecycleUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module()

    def test_generate_run_identity_is_unique_and_scoped(self) -> None:
        id1 = self.mod.generate_run_identity()
        id2 = self.mod.generate_run_identity()
        self.assertNotEqual(id1.run_id, id2.run_id)
        self.assertNotEqual(id1.container_name, id2.container_name)
        self.assertNotEqual(id1.pg_db, id2.pg_db)
        self.assertNotEqual(id1.pg_user, id2.pg_user)
        self.assertNotEqual(id1.pg_password, id2.pg_password)
        self.assertNotEqual(id1.jwt_secret, id2.jwt_secret)
        self.assertNotEqual(id1.app_name_prefix, id2.app_name_prefix)
        self.assertTrue(id1.container_name.startswith("void-conduit-lifecycle-"))

    def test_generate_run_identity_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(ValueError):
            self.mod.generate_run_identity(pid=0)
        with self.assertRaises(ValueError):
            self.mod.generate_run_identity(token_hex="bad!")
        with self.assertRaises(ValueError):
            self.mod.generate_run_identity(pg_password="   ")
        with self.assertRaises(ValueError):
            self.mod.generate_run_identity(jwt_secret="")

    def test_build_database_url_with_app_name(self) -> None:
        url = self.mod.build_database_url_with_app_name(
            user="void_u",
            password="p@ss/word?",
            host="127.0.0.1",
            port=54321,
            db="void_db",
            application_name="void-lifecycle-123-main",
        )
        self.assertEqual(
            url,
            "postgres://void_u:p%40ss%2Fword%3F@127.0.0.1:54321/void_db"
            "?application_name=void-lifecycle-123-main",
        )
        with self.assertRaises(ValueError):
            self.mod.build_database_url_with_app_name(
                user="u",
                password="p",
                host="127.0.0.1",
                port=5432,
                db="d",
                application_name="   ",
            )

    def test_parse_listen_address(self) -> None:
        self.assertIsNone(self.mod.parse_listen_address("migrations applied: [1, 2, 3, 4]"))
        self.assertEqual(
            self.mod.parse_listen_address("Conduit listens on http://127.0.0.1:43210\n"),
            ("127.0.0.1", 43210),
        )
        self.assertEqual(
            self.mod.parse_listen_address("Conduit listens on http://0.0.0.0:8000"),
            ("0.0.0.0", 8000),
        )
        self.assertEqual(
            self.mod.parse_listen_address("Conduit listens on http://[::1]:55555"),
            ("[::1]", 55555),
        )
        self.assertEqual(self.mod._connect_host("[::1]"), "::1")
        self.assertEqual(self.mod._connect_host("127.0.0.1"), "127.0.0.1")
        with self.assertRaises(self.mod.LifecycleError):
            self.mod.parse_listen_address("Conduit listens on http://127.0.0.1:0")
        with self.assertRaises(self.mod.LifecycleError):
            self.mod.parse_listen_address("Conduit listens on http://127.0.0.1:70000")

    def test_secret_redaction_and_leak_detection(self) -> None:
        secret = "super-secret-jwt-value-999"
        db_pw = "super-secret-db-pass-888"
        text = f"boom jwt={secret} db={db_pw}"
        redacted = self.mod.sanitize_output_excerpt(text, (secret, db_pw))
        self.assertNotIn(secret, redacted)
        self.assertNotIn(db_pw, redacted)
        self.assertIn("[REDACTED]", redacted)

        with self.assertRaises(self.mod.LifecycleError) as ctx:
            self.mod.assert_no_secrets_leaked(text, (secret, db_pw), context="unit-test")
        # Error message itself must never echo the leaked secret.
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn(db_pw, str(ctx.exception))

        self.mod.assert_no_secrets_leaked("clean error output", (secret, db_pw), context="clean")

    def test_assert_security_headers(self) -> None:
        valid = {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
        }
        self.mod.assert_security_headers(valid, context="ok")

        missing = dict(valid)
        del missing["X-Frame-Options"]
        with self.assertRaises(self.mod.LifecycleError):
            self.mod.assert_security_headers(missing, context="missing-header")

        wrong = dict(valid)
        wrong["Referrer-Policy"] = "unsafe-url"
        with self.assertRaises(self.mod.LifecycleError):
            self.mod.assert_security_headers(wrong, context="wrong-header")

    def test_wait_for_listen_address_detects_early_exit(self) -> None:
        secret = "secret-never-shown"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"import sys; sys.stderr.write('boom {secret}\\n'); sys.exit(1)",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        start = time.monotonic()
        try:
            with self.assertRaises(self.mod.LifecycleError) as ctx:
                self.mod.wait_for_listen_address(
                    proc,
                    app_name="test-app",
                    timeout_s=10.0,
                    secrets_to_redact=(secret,),
                )
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            proc.wait(timeout=5.0)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 3.0, "early exit should fail immediately without waiting for timeout")
        self.assertNotIn(secret, str(ctx.exception))

    def test_wait_for_listen_address_rejects_non_loopback_when_required(self) -> None:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import time; print('Conduit listens on http://0.0.0.0:8123', flush=True); time.sleep(5)",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        try:
            with self.assertRaises(self.mod.LifecycleError):
                self.mod.wait_for_listen_address(
                    proc,
                    app_name="test-app",
                    timeout_s=5.0,
                    secrets_to_redact=(),
                    require_loopback=True,
                )
        finally:
            proc.terminate()
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            proc.wait(timeout=5.0)

    def test_assert_negative_start_accepts_clean_failure_and_rejects_bad_cases(self) -> None:
        secret = "jwt-top-secret-123"
        # Clean bounded failure.
        self.mod.assert_negative_start(
            [sys.executable, "-c", "import sys; sys.stderr.write('configuration: bad PORT\\n'); sys.exit(1)"],
            os.environ,
            label="clean-fail",
            timeout_s=5.0,
            forbidden_secrets=(secret,),
            expected_stderr_substring="configuration:",
        )

        # Rejects exit code 0.
        with self.assertRaises(self.mod.LifecycleError):
            self.mod.assert_negative_start(
                [sys.executable, "-c", "import sys; sys.exit(0)"],
                os.environ,
                label="zero-exit",
                timeout_s=5.0,
                forbidden_secrets=(secret,),
            )

        # Rejects readiness signal during failed startup.
        with self.assertRaises(self.mod.LifecycleError):
            self.mod.assert_negative_start(
                [
                    sys.executable,
                    "-c",
                    "import sys; print('Conduit listens on http://0.0.0.0:8000', flush=True); sys.exit(1)",
                ],
                os.environ,
                label="leaked-ready",
                timeout_s=5.0,
                forbidden_secrets=(secret,),
            )

        # Rejects secret output.
        with self.assertRaises(self.mod.LifecycleError) as ctx:
            self.mod.assert_negative_start(
                [sys.executable, "-c", f"import sys; sys.stderr.write('err {secret}\\n'); sys.exit(1)"],
                os.environ,
                label="leaked-secret",
                timeout_s=5.0,
                forbidden_secrets=(secret,),
            )
        self.assertNotIn(secret, str(ctx.exception))

        # Rejects hanging process (forced kill MUST fail).
        with self.assertRaises(self.mod.LifecycleError):
            self.mod.assert_negative_start(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                os.environ,
                label="hang-timeout",
                timeout_s=0.3,
                forbidden_secrets=(secret,),
            )

    def _spawn_fake_server(
        self, tmpdir: Path, *, mode: str, exit_code: int = 143
    ) -> tuple[Any, FakePgController]:
        blocked_path = tmpdir / "blocked"
        gate_path = tmpdir / "gate"
        env = dict(os.environ)
        env["FAKE_MODE"] = mode
        env["BLOCKED_PATH"] = str(blocked_path)
        env["GATE_PATH"] = str(gate_path)
        env["FAKE_EXIT_CODE"] = str(exit_code)
        proc = subprocess.Popen(
            [sys.executable, "-c", _FAKE_GRACEFUL_SERVER_CODE],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        try:
            server = self.mod.wait_for_listen_address(
                proc,
                app_name="void-lifecycle-fake-main",
                timeout_s=5.0,
                secrets_to_redact=(),
                require_loopback=True,
            )
        except BaseException:
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            proc.wait(timeout=5.0)
            raise
        return server, FakePgController(blocked_path=blocked_path, gate_path=gate_path)

    def test_verify_graceful_shutdown_succeeds_on_clean_drain(self) -> None:
        identity = self.mod.generate_run_identity(pid=9999, token_hex="abcdef012345")
        cfg = self.mod.LifecycleConfig(
            postgres_image="postgres:17-alpine",
            graceful_shutdown_ms=2000,
            lock_timeout=5.0,
            http_timeout=5.0,
            shutdown_slack=2.0,
            session_drain_timeout=1.0,
        )
        with tempfile.TemporaryDirectory() as raw_tmp:
            server, pg = self._spawn_fake_server(Path(raw_tmp), mode="graceful", exit_code=143)
            try:
                self.mod.verify_graceful_shutdown(
                    server=server, pg=pg, config=cfg, identity=identity
                )
                self.assertTrue(pg.checked_sessions)
                self.assertEqual(server.proc.poll(), 143)
            finally:
                if server.proc.poll() is None:
                    server.proc.kill()
                    server.proc.wait(timeout=5.0)

    def test_verify_graceful_shutdown_fails_on_timeout_never_passes_forced_kill(self) -> None:
        identity = self.mod.generate_run_identity(pid=9999, token_hex="abcdef012346")
        cfg = self.mod.LifecycleConfig(
            postgres_image="postgres:17-alpine",
            graceful_shutdown_ms=300,
            lock_timeout=5.0,
            http_timeout=5.0,
            shutdown_slack=0.3,
            session_drain_timeout=0.5,
        )
        with tempfile.TemporaryDirectory() as raw_tmp:
            server, pg = self._spawn_fake_server(Path(raw_tmp), mode="hang_after_close", exit_code=143)
            try:
                with self.assertRaises(self.mod.LifecycleError) as ctx:
                    self.mod.verify_graceful_shutdown(
                        server=server, pg=pg, config=cfg, identity=identity
                    )
                self.assertIn("did not exit gracefully", str(ctx.exception))
            finally:
                if server.proc.poll() is None:
                    server.proc.kill()
                    server.proc.wait(timeout=5.0)

    def test_verify_graceful_shutdown_fails_on_wrong_exit_code(self) -> None:
        identity = self.mod.generate_run_identity(pid=9999, token_hex="abcdef012347")
        cfg = self.mod.LifecycleConfig(
            postgres_image="postgres:17-alpine",
            graceful_shutdown_ms=2000,
            lock_timeout=5.0,
            http_timeout=5.0,
            shutdown_slack=2.0,
            session_drain_timeout=1.0,
        )
        with tempfile.TemporaryDirectory() as raw_tmp:
            server, pg = self._spawn_fake_server(Path(raw_tmp), mode="graceful", exit_code=1)
            try:
                with self.assertRaises(self.mod.LifecycleError) as ctx:
                    self.mod.verify_graceful_shutdown(
                        server=server, pg=pg, config=cfg, identity=identity
                    )
                self.assertIn("expected clean SIGTERM exit code 143, got 1", str(ctx.exception))
            finally:
                if server.proc.poll() is None:
                    server.proc.kill()
                    server.proc.wait(timeout=5.0)

    def test_verify_graceful_shutdown_fails_when_pg_sessions_remain(self) -> None:
        identity = self.mod.generate_run_identity(pid=9999, token_hex="abcdef012348")
        cfg = self.mod.LifecycleConfig(
            postgres_image="postgres:17-alpine",
            graceful_shutdown_ms=2000,
            lock_timeout=5.0,
            http_timeout=5.0,
            shutdown_slack=2.0,
            session_drain_timeout=0.3,
        )
        with tempfile.TemporaryDirectory() as raw_tmp:
            server, pg = self._spawn_fake_server(Path(raw_tmp), mode="graceful", exit_code=143)
            pg.leaked_sessions = 2
            try:
                with self.assertRaises(self.mod.LifecycleError) as ctx:
                    self.mod.verify_graceful_shutdown(
                        server=server, pg=pg, config=cfg, identity=identity
                    )
                self.assertIn("pg_stat_activity", str(ctx.exception))
            finally:
                if server.proc.poll() is None:
                    server.proc.kill()
                    server.proc.wait(timeout=5.0)

    def test_verify_graceful_shutdown_fails_when_admitted_request_is_dropped(self) -> None:
        identity = self.mod.generate_run_identity(pid=9999, token_hex="abcdef012349")
        cfg = self.mod.LifecycleConfig(
            postgres_image="postgres:17-alpine",
            graceful_shutdown_ms=2000,
            lock_timeout=5.0,
            http_timeout=5.0,
            shutdown_slack=2.0,
            session_drain_timeout=1.0,
        )
        with tempfile.TemporaryDirectory() as raw_tmp:
            server, pg = self._spawn_fake_server(
                Path(raw_tmp), mode="drop_on_shutdown", exit_code=143
            )
            try:
                with self.assertRaises(self.mod.LifecycleError) as ctx:
                    self.mod.verify_graceful_shutdown(
                        server=server, pg=pg, config=cfg, identity=identity
                    )
                self.assertIn("admitted in-flight request failed", str(ctx.exception))
            finally:
                if server.proc.poll() is None:
                    server.proc.kill()
                    server.proc.wait(timeout=5.0)

    def test_verify_graceful_shutdown_fails_when_sigterm_is_ignored(self) -> None:
        identity = self.mod.generate_run_identity(pid=9999, token_hex="abcdef01234a")
        cfg = self.mod.LifecycleConfig(
            postgres_image="postgres:17-alpine",
            graceful_shutdown_ms=600,
            lock_timeout=5.0,
            http_timeout=5.0,
            shutdown_slack=0.3,
            session_drain_timeout=0.5,
        )
        with tempfile.TemporaryDirectory() as raw_tmp:
            server, pg = self._spawn_fake_server(
                Path(raw_tmp), mode="ignore_sigterm", exit_code=143
            )
            try:
                with self.assertRaises(self.mod.LifecycleError) as ctx:
                    self.mod.verify_graceful_shutdown(
                        server=server, pg=pg, config=cfg, identity=identity
                    )
                self.assertIn("server listener on port", str(ctx.exception))
            finally:
                if server.proc.poll() is None:
                    server.proc.kill()
                    server.proc.wait(timeout=5.0)

    def test_assert_disjoint_concurrent_summaries(self) -> None:
        s1 = {
            "run_id": "100-aaaa1111bbbb",
            "container_name": "void-conduit-lifecycle-100-aaaa1111bbbb",
            "container_id": "a" * 64,
            "pg_db": "void_db_aaaa",
            "pg_port": 30001,
            "http_port": 40001,
            "app_name_prefix": "void-lifecycle-100-aaaa",
        }
        s2 = {
            "run_id": "101-cccc2222dddd",
            "container_name": "void-conduit-lifecycle-101-cccc2222dddd",
            "container_id": "b" * 64,
            "pg_db": "void_db_cccc",
            "pg_port": 30002,
            "http_port": 40002,
            "app_name_prefix": "void-lifecycle-101-cccc",
        }
        self.mod.assert_disjoint_concurrent_summaries([s1, s2])

        colliding = dict(s2)
        colliding["http_port"] = s1["http_port"]
        with self.assertRaises(self.mod.LifecycleError) as ctx:
            self.mod.assert_disjoint_concurrent_summaries([s1, colliding])
        self.assertIn("http_port", str(ctx.exception))

    def test_run_concurrent_verifications_checks_disjointness_and_leaked_containers(self) -> None:
        fake_child = """
import json, os, secrets, socket, sys, time
tok = secrets.token_hex(6)
time.sleep(0.05)
with socket.socket() as s1, socket.socket() as s2:
    s1.bind(("127.0.0.1", 0))
    s2.bind(("127.0.0.1", 0))
    pg_port = s1.getsockname()[1]
    http_port = s2.getsockname()[1]
print(json.dumps({
    "ok": True,
    "run_id": f"{os.getpid()}-{tok}",
    "container_name": f"void-conduit-lifecycle-{os.getpid()}-{tok}",
    "container_id": secrets.token_hex(32),
    "pg_db": f"void_db_{tok}",
    "pg_port": pg_port,
    "http_port": http_port,
    "app_name_prefix": f"void-lifecycle-{os.getpid()}-{tok}",
    "graceful_shutdown_ms": 5000,
}))
"""
        cfg = self.mod.LifecycleConfig(postgres_image="postgres:17-alpine")
        with tempfile.TemporaryDirectory() as raw_tmp:
            child_script = Path(raw_tmp) / "fake_child.py"
            child_script.write_text(fake_child, encoding="utf-8")

            def _clean_docker_ps(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            stdout_buf = io.StringIO()
            summaries = self.mod.run_concurrent_verifications(
                cfg,
                count=2,
                script_path=child_script,
                runner=_clean_docker_ps,
                stdout=stdout_buf,
                emit_human_summary=False,
            )
            self.assertEqual(len(summaries), 2)
            self.assertEqual(stdout_buf.getvalue(), "")
            self.assertEqual(len(json.loads(json.dumps(summaries))), 2)

            # Now simulate a leaked container remaining in `docker ps -a`.
            leaked_name = summaries[0]["container_name"]
            leaked_id = summaries[0]["container_id"]

            def _leaked_docker_ps(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"{leaked_id} {leaked_name}\n", stderr=""
                )

            with self.assertRaises(self.mod.LifecycleError) as ctx:
                self.mod._assert_no_leaked_containers(
                    [leaked_id], [leaked_name], runner=_leaked_docker_ps
                )
            self.assertIn("leaked Docker container", str(ctx.exception))

    def test_cli_validation_rejects_bad_config(self) -> None:
        prev_pg_image = os.environ.pop("POSTGRES_IMAGE", None)
        try:
            self.assertEqual(self.mod.main(["--postgres-image", ""]), 2)
        finally:
            if prev_pg_image is not None:
                os.environ["POSTGRES_IMAGE"] = prev_pg_image
        self.assertEqual(
            self.mod.main(["--postgres-image", "postgres:17-alpine", "--graceful-shutdown-ms", "0"]),
            2,
        )
        self.assertEqual(
            self.mod.main(["--postgres-image", "postgres:17-alpine", "--concurrent-runs", "0"]),
            2,
        )


if __name__ == "__main__":
    unittest.main()
