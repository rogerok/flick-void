#!/usr/bin/env python3
"""Focused unit and lifecycle tests for `scripts/conduit/run_with_pg.py`."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from types import ModuleType
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SCRIPT_PATH = SCRIPT_DIR / "run_with_pg.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("conduit_run_with_pg", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["conduit_run_with_pg"] = module
    spec.loader.exec_module(module)
    return module


_TINY_HTTP_SERVER_CODE = """
import http.server
import os
import signal
import sys

port = int(os.environ["PORT"])
static_dir = os.environ.get("STATIC_DIR", "")
jwt_secret = os.environ.get("JWT_SECRET", "")
db_url = os.environ.get("DATABASE_URL", "")

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/tags":
            body = b'{"tags":[]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/submit-harness.html":
            body = b"<html>harness</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        return

class ReusableServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True

srv = ReusableServer(("127.0.0.1", port), Handler)

def _stop(_signum, _frame):
    raise SystemExit(0)

signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)
print(f"ready port={port} static={static_dir}", flush=True)
try:
    srv.serve_forever(poll_interval=0.05)
except SystemExit:
    pass
finally:
    srv.server_close()
"""


class FakeDockerRunner:
    """In-memory fake for docker CLI commands used by `run_with_pg` and `wait_ready`."""

    def __init__(
        self,
        *,
        container_id: str = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90",
        port_output: str = "127.0.0.1:49153\n",
        fail_docker_run: bool = False,
        fail_docker_port: bool = False,
        docker_stop_fails: bool = False,
        other_containers: set[str] | None = None,
    ) -> None:
        self.container_id = container_id
        self.port_output = port_output
        self.fail_docker_run = fail_docker_run
        self.fail_docker_port = fail_docker_port
        self.docker_stop_fails = docker_stop_fails
        self.calls: list[list[str]] = []
        self.running_containers: set[str] = set(other_containers or ())
        self.container_name_to_id: dict[str, str] = {}
        self.stopped_targets: list[str] = []
        self.removed_targets: list[str] = []

    def __call__(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(cmd))
        assert cmd[0] == "docker", f"unexpected command: {cmd}"
        sub = cmd[1]

        if sub == "run":
            if self.fail_docker_run:
                return subprocess.CompletedProcess(
                    cmd, 125, stdout="", stderr="docker: daemon error"
                )
            name = cmd[cmd.index("--name") + 1]
            self.container_name_to_id[name] = self.container_id
            self.running_containers.add(self.container_id)
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{self.container_id}\n", stderr="")

        if sub == "port":
            if self.fail_docker_port:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="Error: No public port '5432/tcp' published"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=self.port_output, stderr="")

        if sub == "inspect":
            target = cmd[-1]
            cid = self.container_name_to_id.get(target, target)
            if cid in self.running_containers:
                return subprocess.CompletedProcess(cmd, 0, stdout="running\n", stderr="")
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=f"Error: No such object: {target}"
            )

        if sub == "exec":
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")

        if sub == "stop":
            target = cmd[-1]
            self.stopped_targets.append(target)
            if self.docker_stop_fails:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="stop failed")
            cid = self.container_name_to_id.get(target, target)
            self.running_containers.discard(cid)
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{target}\n", stderr="")

        if sub == "rm":
            target = cmd[-1]
            self.removed_targets.append(target)
            cid = self.container_name_to_id.get(target, target)
            self.running_containers.discard(cid)
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{target}\n", stderr="")

        raise AssertionError(f"unexpected docker subcommand: {cmd}")


class ParseDockerPortTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module()

    def test_single_ipv4_loopback_line(self) -> None:
        self.assertEqual(self.mod.parse_docker_port("127.0.0.1:49153\n"), 49153)

    def test_single_ipv6_loopback_line(self) -> None:
        self.assertEqual(self.mod.parse_docker_port("[::1]:51234\n"), 51234)

    def test_multiline_ipv4_and_ipv6_prefers_ipv4_regardless_of_order(self) -> None:
        self.assertEqual(
            self.mod.parse_docker_port("127.0.0.1:49153\n[::1]:49154\n"),
            49153,
        )
        self.assertEqual(
            self.mod.parse_docker_port("[::1]:49154\n127.0.0.1:49153\n"),
            49153,
        )

    def test_ignores_blank_lines_and_whitespace(self) -> None:
        self.assertEqual(self.mod.parse_docker_port("\n  127.0.0.1:54399  \n\n"), 54399)

    def test_rejects_wildcard_or_non_loopback_when_loopback_required(self) -> None:
        with self.assertRaises(ValueError):
            self.mod.parse_docker_port("0.0.0.0:54329\n")
        with self.assertRaises(ValueError):
            self.mod.parse_docker_port("[::]:54329\n")
        with self.assertRaises(ValueError):
            self.mod.parse_docker_port("192.168.1.10:54329\n")

    def test_rejects_empty_malformed_or_out_of_range_ports(self) -> None:
        for bad in (
            "",
            "   \n",
            "127.0.0.1",
            "127.0.0.1:0",
            "127.0.0.1:65536",
            "127.0.0.1:-1",
            "127.0.0.1:abc",
            "::1:54329",
            "[::1]",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.mod.parse_docker_port(bad)


class ContainerNameAndIdTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module()

    def test_container_names_are_unique_and_share_void_conduit_prefix(self) -> None:
        names = {self.mod.generate_container_name("conduit-api") for _ in range(32)}
        self.assertEqual(len(names), 32)
        for name in names:
            self.assertTrue(name.startswith("void-conduit-api-"), name)

    def test_submit_e2e_container_name_also_matches_void_conduit_filter(self) -> None:
        name = self.mod.generate_container_name("submit-e2e", pid=1234, token_hex="abcdef012345")
        self.assertEqual(name, "void-conduit-submit-e2e-1234-abcdef012345")

    def test_rejects_invalid_mode_slugs(self) -> None:
        for bad in ("", "   ", "conduit api", "../escape", "UPPER"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.mod.generate_container_name(bad)

    def test_parse_container_id_extracts_last_hex_line(self) -> None:
        cid = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90"
        self.assertEqual(self.mod.parse_container_id(f"{cid}\n"), cid)
        self.assertEqual(self.mod.parse_container_id(f"Status: pulled\n{cid}\n"), cid)
        with self.assertRaises(ValueError):
            self.mod.parse_container_id("")
        with self.assertRaises(ValueError):
            self.mod.parse_container_id("not-a-container-id\n")


class EphemeralPortAllocationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module()

    def test_allocates_distinct_free_loopback_ports(self) -> None:
        ports = self.mod.allocate_ephemeral_ports(5)
        self.assertEqual(len(ports), 5)
        self.assertEqual(len(set(ports)), 5)
        for port in ports:
            self.assertGreaterEqual(port, 1)
            self.assertLessEqual(port, 65535)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", port))

    def test_respects_excluded_ports(self) -> None:
        # Deterministic check: fake socket hands out the excluded port first, then two distinct ports.
        sequence = iter([41000, 41001, 41000, 41002])
        closed_count = 0

        class _FakeSocket:
            def __init__(self) -> None:
                self._port = 0

            def bind(self, addr: tuple[str, int]) -> None:
                assert addr == ("127.0.0.1", 0)
                self._port = next(sequence)

            def getsockname(self) -> tuple[str, int]:
                return ("127.0.0.1", self._port)

            def close(self) -> None:
                nonlocal closed_count
                closed_count += 1

        ports = self.mod.allocate_ephemeral_ports(
            2, exclude={41000}, socket_factory=_FakeSocket
        )
        self.assertEqual(ports, [41001, 41002])
        self.assertEqual(closed_count, 4)

    def test_build_database_url_percent_encodes_credentials_and_db(self) -> None:
        url = self.mod.build_database_url("u:ser", "p@ss/word#1", "127.0.0.1", 54321, "my/db")
        self.assertEqual(url, "postgres://u%3Aser:p%40ss%2Fword%231@127.0.0.1:54321/my%2Fdb")
        ipv6_url = self.mod.build_database_url("postgres", "conduit", "::1", 54321, "postgres")
        self.assertEqual(ipv6_url, "postgres://postgres:conduit@[::1]:54321/postgres")
        bracketed_url = self.mod.build_database_url(
            "postgres", "conduit", "[::1]", 54321, "postgres"
        )
        self.assertEqual(bracketed_url, "postgres://postgres:conduit@[::1]:54321/postgres")

    def test_zero_count_returns_empty_and_negative_raises(self) -> None:
        self.assertEqual(self.mod.allocate_ephemeral_ports(0), [])
        with self.assertRaises(ValueError):
            self.mod.allocate_ephemeral_ports(-1)


class RunWithPgLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module()

    def test_single_server_publishes_ephemeral_loopback_pg_and_cleans_only_own_container(
        self,
    ) -> None:
        other_cid = "ffffffffffff0000000000000000000000000000000000000000000000000000"
        own_cid = "1111111111112222222222223333333333334444444444445555555555556666"
        docker = FakeDockerRunner(
            container_id=own_cid,
            port_output="127.0.0.1:51234\n",
            other_containers={other_cid},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            env_dump = Path(tmpdir) / "env.json"
            child_script = (
                "import json, os, pathlib; "
                f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps({{"
                "'BASE_URL': os.environ.get('BASE_URL'), "
                "'CONDUIT_BASE_URL': os.environ.get('CONDUIT_BASE_URL'), "
                "'CONDUIT_API_URL': os.environ.get('CONDUIT_API_URL'), "
                "'CONDUIT_PORT': os.environ.get('CONDUIT_PORT'), "
                "'PG_CONTAINER': os.environ.get('PG_CONTAINER'), "
                "'PG_PORT': os.environ.get('PG_PORT'), "
                "'DATABASE_URL': os.environ.get('DATABASE_URL'), "
                "'SERVER_LOG_FILE': os.environ.get('SERVER_LOG_FILE'), "
                "'JWT_SECRET': os.environ.get('JWT_SECRET'), "
                "'log_exists': pathlib.Path(os.environ['SERVER_LOG_FILE']).is_file()"
                "}))"
            )
            config = self.mod.RunConfig(
                mode="conduit-api",
                postgres_image="postgres:17-alpine",
                jwt_secret="test-secret-not-for-child",
                static_dir="examples/conduit/app/dist",
                capture_server_log=True,
                server_cmd=(sys.executable, "-c", _TINY_HTTP_SERVER_CODE),
                command=(sys.executable, "-c", child_script),
                ready_timeout=10.0,
                probe_timeout=2.0,
                ready_interval=0.05,
            )
            rc = self.mod.run_with_pg(config, runner=docker)
            self.assertEqual(rc, 0)

            observed = json.loads(env_dump.read_text(encoding="utf-8"))
            port = int(observed["CONDUIT_PORT"])
            self.assertEqual(observed["BASE_URL"], f"http://127.0.0.1:{port}")
            self.assertEqual(observed["CONDUIT_BASE_URL"], f"http://127.0.0.1:{port}")
            self.assertEqual(observed["CONDUIT_API_URL"], f"http://127.0.0.1:{port}/api")
            self.assertEqual(observed["PG_CONTAINER"], own_cid)
            self.assertEqual(observed["PG_PORT"], "51234")
            self.assertEqual(
                observed["DATABASE_URL"],
                "postgres://postgres:conduit@127.0.0.1:51234/postgres",
            )
            self.assertTrue(observed["log_exists"])
            self.assertIsNone(observed["JWT_SECRET"])
            # Temp server log file MUST be deleted in finally.
            self.assertFalse(Path(observed["SERVER_LOG_FILE"]).exists())

        # First docker call must be `docker run` — never `docker rm -f <static>`.
        self.assertEqual(docker.calls[0][:4], ["docker", "run", "--detach", "--rm"])
        self.assertEqual(docker.calls[0][-1], "postgres:17-alpine")
        assigned_name = docker.calls[0][docker.calls[0].index("--name") + 1]
        self.assertTrue(assigned_name.startswith("void-conduit-api-"), assigned_name)
        self.assertNotEqual(assigned_name, "void-conduit-api-db")
        self.assertIn("POSTGRES_USER=postgres", docker.calls[0])
        self.assertIn("POSTGRES_PASSWORD=conduit", docker.calls[0])
        self.assertIn("POSTGRES_DB=postgres", docker.calls[0])
        self.assertIn("127.0.0.1:0:5432", docker.calls[0])
        self.assertNotIn("0.0.0.0:0:5432", docker.calls[0])
        self.assertIn(["docker", "port", own_cid, "5432/tcp"], docker.calls)
        # Cleanup must target ONLY own_cid with zero `docker rm` calls on happy stop.
        self.assertEqual(docker.stopped_targets, [own_cid])
        self.assertEqual(docker.removed_targets, [])
        self.assertEqual(docker.running_containers, {other_cid})

    def test_dual_server_allocates_two_distinct_ports_and_exports_harness_env(self) -> None:
        docker = FakeDockerRunner(port_output="[::1]:52001\n127.0.0.1:52002\n")
        with tempfile.TemporaryDirectory() as tmpdir:
            env_dump = Path(tmpdir) / "dual.json"
            child_script = (
                "import json, os, pathlib; "
                f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps({{"
                "'BASE_URL': os.environ.get('BASE_URL'), "
                "'HARNESS_URL': os.environ.get('HARNESS_URL'), "
                "'CONDUIT_PORT': os.environ.get('CONDUIT_PORT'), "
                "'HARNESS_PORT': os.environ.get('HARNESS_PORT'), "
                "'PG_PORT': os.environ.get('PG_PORT')"
                "}))"
            )
            config = self.mod.RunConfig(
                mode="submit-e2e",
                postgres_image="postgres:17-alpine",
                jwt_secret="void-submit-e2e",
                static_dir="examples/conduit/app/dist",
                harness_static_dir="examples/conduit/app/dist-harness",
                server_cmd=(sys.executable, "-c", _TINY_HTTP_SERVER_CODE),
                command=(sys.executable, "-c", child_script),
                ready_timeout=10.0,
                probe_timeout=2.0,
                ready_interval=0.05,
            )
            rc = self.mod.run_with_pg(config, runner=docker)
            self.assertEqual(rc, 0)

            observed = json.loads(env_dump.read_text(encoding="utf-8"))
            self.assertNotEqual(observed["CONDUIT_PORT"], observed["HARNESS_PORT"])
            self.assertEqual(observed["BASE_URL"], f"http://127.0.0.1:{observed['CONDUIT_PORT']}")
            self.assertEqual(
                observed["HARNESS_URL"], f"http://127.0.0.1:{observed['HARNESS_PORT']}"
            )
            self.assertEqual(observed["PG_PORT"], "52002")

        self.assertEqual(docker.stopped_targets, [docker.container_id])
        self.assertEqual(docker.running_containers, set())

    def test_early_child_server_exit_fails_fast_and_cleans_up_container_and_log(self) -> None:
        docker = FakeDockerRunner()
        stderr_lines: list[str] = []

        class _Buf:
            def write(self, text: str) -> int:
                stderr_lines.append(text)
                return len(text)

            def flush(self) -> None:
                return

        with tempfile.TemporaryDirectory() as log_dir:
            config = self.mod.RunConfig(
                mode="conduit-api-regressions",
                postgres_image="postgres:17-alpine",
                jwt_secret="super-secret-jwt-should-not-leak",
                pg_password="super-secret-pg-password",
                static_dir="examples/conduit/app/public",
                capture_server_log=True,
                server_cmd=(sys.executable, "-c", "import time, sys; time.sleep(0.05); sys.exit(1)"),
                command=(sys.executable, "-c", "import sys; sys.exit(0)"),
                ready_timeout=10.0,
                probe_timeout=1.0,
                ready_interval=0.05,
            )
            started = time.monotonic()
            rc = self.mod.run_with_pg(
                config, runner=docker, stderr=_Buf(), log_dir=Path(log_dir)
            )
            elapsed = time.monotonic() - started
            # Temporary server log must be removed even on early child failure.
            self.assertEqual(list(Path(log_dir).iterdir()), [])

        self.assertEqual(rc, 1)
        self.assertLess(elapsed, 2.0)
        joined_err = "".join(stderr_lines)
        self.assertIn("phase=conduit-api-regressions:http", joined_err)
        self.assertIn("reason=child_exited", joined_err)
        self.assertNotIn("super-secret-jwt-should-not-leak", joined_err)
        self.assertNotIn("super-secret-pg-password", joined_err)
        self.assertEqual(docker.stopped_targets, [docker.container_id])
        self.assertEqual(docker.running_containers, set())

    def test_child_command_nonzero_exit_propagates_and_cleans_up(self) -> None:
        docker = FakeDockerRunner()
        config = self.mod.RunConfig(
            mode="conduit-e2e",
            postgres_image="postgres:17-alpine",
            jwt_secret="void-conduit-e2e",
            static_dir="examples/conduit/app/dist",
            server_cmd=(sys.executable, "-c", _TINY_HTTP_SERVER_CODE),
            command=(sys.executable, "-c", "import sys; sys.exit(42)"),
            ready_timeout=10.0,
            probe_timeout=2.0,
            ready_interval=0.05,
        )
        rc = self.mod.run_with_pg(config, runner=docker)
        self.assertEqual(rc, 42)
        self.assertEqual(docker.stopped_targets, [docker.container_id])
        self.assertEqual(docker.running_containers, set())

    def test_fallback_docker_rm_runs_when_docker_stop_fails(self) -> None:
        docker = FakeDockerRunner(docker_stop_fails=True)
        config = self.mod.RunConfig(
            mode="conduit-api",
            postgres_image="postgres:17-alpine",
            jwt_secret="void-conduit-api",
            static_dir="examples/conduit/app/dist",
            server_cmd=(sys.executable, "-c", _TINY_HTTP_SERVER_CODE),
            command=(sys.executable, "-c", "import sys; sys.exit(0)"),
            ready_timeout=10.0,
            probe_timeout=2.0,
            ready_interval=0.05,
        )
        rc = self.mod.run_with_pg(config, runner=docker)
        self.assertEqual(rc, 0)
        self.assertEqual(docker.stopped_targets, [docker.container_id])
        self.assertEqual(docker.removed_targets, [docker.container_id])
        self.assertEqual(docker.running_containers, set())

    def test_docker_port_failure_cleans_up_started_container(self) -> None:
        docker = FakeDockerRunner(fail_docker_port=True)
        config = self.mod.RunConfig(
            mode="conduit-api",
            postgres_image="postgres:17-alpine",
            jwt_secret="void-conduit-api",
            static_dir="examples/conduit/app/dist",
            server_cmd=(sys.executable, "-c", _TINY_HTTP_SERVER_CODE),
            command=(sys.executable, "-c", "import sys; sys.exit(0)"),
            ready_timeout=5.0,
            probe_timeout=1.0,
            ready_interval=0.05,
        )
        rc = self.mod.run_with_pg(config, runner=docker)
        self.assertNotEqual(rc, 0)
        self.assertEqual(docker.stopped_targets, [docker.container_id])
        self.assertEqual(docker.running_containers, set())

    def test_interactive_mode_respects_fixed_port_and_exits_cleanly_on_sigterm(self) -> None:
        """Interactive `conduit-run` mode binds requested PORT and exits 0 + cleans up on SIGTERM."""
        fixed_port = self.mod.allocate_ephemeral_ports(1)[0]
        docker = FakeDockerRunner()
        result_holder: list[int] = []

        def send_sigterm_once_ready() -> None:
            deadline = time.monotonic() + 8.0
            try:
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(
                            f"http://127.0.0.1:{fixed_port}/api/tags", timeout=0.5
                        ) as resp:
                            if resp.status == 200:
                                time.sleep(0.1)
                                return
                    except OSError:
                        time.sleep(0.05)
            finally:
                # Always send SIGTERM even on timeout so the test can never hang.
                os.kill(os.getpid(), signal.SIGTERM)

        stopper = threading.Thread(target=send_sigterm_once_ready, daemon=True)
        stopper.start()
        try:
            config = self.mod.RunConfig(
                mode="conduit-run",
                postgres_image="postgres:17-alpine",
                jwt_secret="void-conduit-dev",
                static_dir="examples/conduit/app/dist",
                port=fixed_port,
                server_cmd=(sys.executable, "-c", _TINY_HTTP_SERVER_CODE),
                command=(),
                ready_timeout=10.0,
                probe_timeout=2.0,
                ready_interval=0.05,
            )
            result_holder.append(self.mod.run_with_pg(config, runner=docker))
        finally:
            stopper.join(timeout=2.0)

        self.assertEqual(result_holder, [0])
        self.assertEqual(docker.stopped_targets, [docker.container_id])
        self.assertEqual(docker.running_containers, set())

    def test_dual_server_harness_crash_stops_primary_server_and_container(self) -> None:
        docker = FakeDockerRunner()
        stderr_lines: list[str] = []

        class _Buf:
            def write(self, text: str) -> int:
                stderr_lines.append(text)
                return len(text)

            def flush(self) -> None:
                return

        with tempfile.TemporaryDirectory() as tmpdir:
            primary_pid_file = Path(tmpdir) / "primary.pid"
            crash_harness_code = (
                "import os, pathlib, sys, time\n"
                "if os.environ.get('STATIC_DIR') == 'examples/conduit/app/dist-harness':\n"
                "    time.sleep(0.05)\n"
                "    sys.exit(1)\n"
                f"pathlib.Path({str(primary_pid_file)!r}).write_text(str(os.getpid()))\n"
                + _TINY_HTTP_SERVER_CODE
            )
            config = self.mod.RunConfig(
                mode="submit-e2e",
                postgres_image="postgres:17-alpine",
                jwt_secret="void-submit-e2e",
                static_dir="examples/conduit/app/dist",
                harness_static_dir="examples/conduit/app/dist-harness",
                server_cmd=(sys.executable, "-c", crash_harness_code),
                command=(sys.executable, "-c", "import sys; sys.exit(0)"),
                ready_timeout=10.0,
                probe_timeout=1.0,
                ready_interval=0.05,
            )
            started = time.monotonic()
            rc = self.mod.run_with_pg(config, runner=docker, stderr=_Buf())
            elapsed = time.monotonic() - started

            self.assertEqual(rc, 1)
            self.assertLess(elapsed, 2.5)
            joined_err = "".join(stderr_lines)
            self.assertIn("reason=child_exited", joined_err)
            self.assertIn("(harness_server)", joined_err)
            self.assertEqual(docker.stopped_targets, [docker.container_id])
            self.assertEqual(docker.running_containers, set())
            if primary_pid_file.is_file():
                primary_pid = int(primary_pid_file.read_text(encoding="utf-8").strip())
                self.assertFalse(self.mod.wait_ready.is_pid_alive(primary_pid))

    def test_docker_run_failure_returns_nonzero_without_spawning_server(self) -> None:
        docker = FakeDockerRunner(fail_docker_run=True)
        stderr_lines: list[str] = []

        class _Buf:
            def write(self, text: str) -> int:
                stderr_lines.append(text)
                return len(text)

            def flush(self) -> None:
                return

        config = self.mod.RunConfig(
            mode="conduit-api",
            postgres_image="postgres:17-alpine",
            jwt_secret="void-conduit-api",
            static_dir="examples/conduit/app/dist",
            server_cmd=(sys.executable, "-c", "raise AssertionError('must not spawn')"),
            command=(sys.executable, "-c", "import sys; sys.exit(0)"),
            ready_timeout=5.0,
            probe_timeout=1.0,
            ready_interval=0.05,
        )
        rc = self.mod.run_with_pg(config, runner=docker, stderr=_Buf())
        self.assertEqual(rc, 1)
        joined = "".join(stderr_lines)
        self.assertIn("phase=conduit-api:docker-run", joined)
        self.assertIn("exit_code=125", joined)

    def test_fixed_port_colliding_with_pg_port_fails_cleanly_and_cleans_container(self) -> None:
        docker = FakeDockerRunner(port_output="127.0.0.1:49153\n")
        stderr_lines: list[str] = []

        class _Buf:
            def write(self, text: str) -> int:
                stderr_lines.append(text)
                return len(text)

            def flush(self) -> None:
                return

        config = self.mod.RunConfig(
            mode="conduit-run",
            postgres_image="postgres:17-alpine",
            jwt_secret="void-conduit-dev",
            static_dir="examples/conduit/app/dist",
            port=49153,
            server_cmd=(sys.executable, "-c", "raise AssertionError('must not spawn')"),
            command=(),
            ready_timeout=5.0,
            probe_timeout=1.0,
            ready_interval=0.05,
        )
        rc = self.mod.run_with_pg(config, runner=docker, stderr=_Buf())
        self.assertEqual(rc, 1)
        self.assertIn("collides with reserved port", "".join(stderr_lines))
        self.assertEqual(docker.stopped_targets, [docker.container_id])
        self.assertEqual(docker.running_containers, set())

    def test_noninteractive_sigterm_returns_signal_exit_code_and_cleans_up(self) -> None:
        docker = FakeDockerRunner()
        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "started"
            child_script = (
                f"import pathlib, time; pathlib.Path({str(marker)!r}).write_text('ok'); "
                "time.sleep(30)"
            )

            def send_sigterm_once_running() -> None:
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    if marker.is_file():
                        os.kill(os.getpid(), signal.SIGTERM)
                        return
                    time.sleep(0.02)

            stopper = threading.Thread(target=send_sigterm_once_running, daemon=True)
            stopper.start()
            try:
                config = self.mod.RunConfig(
                    mode="conduit-api",
                    postgres_image="postgres:17-alpine",
                    jwt_secret="void-conduit-api",
                    static_dir="examples/conduit/app/dist",
                    capture_server_log=True,
                    server_cmd=(sys.executable, "-c", _TINY_HTTP_SERVER_CODE),
                    command=(sys.executable, "-c", child_script),
                    ready_timeout=10.0,
                    probe_timeout=2.0,
                    ready_interval=0.05,
                )
                rc = self.mod.run_with_pg(config, runner=docker)
            finally:
                stopper.join(timeout=2.0)

        self.assertEqual(rc, 128 + signal.SIGTERM)
        self.assertEqual(docker.stopped_targets, [docker.container_id])
        self.assertEqual(docker.running_containers, set())

    def test_cli_rejects_missing_postgres_image_and_bad_port_before_docker(self) -> None:
        env = dict(os.environ)
        env.pop("POSTGRES_IMAGE", None)
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--mode",
                "conduit-run",
                "--jwt-secret",
                "dev",
                "--static-dir",
                "examples/conduit/app/dist",
                "--server-bin",
                sys.executable,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("POSTGRES_IMAGE", proc.stderr)

        bad_port = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--mode",
                "conduit-run",
                "--postgres-image",
                "postgres:17-alpine",
                "--jwt-secret",
                "dev",
                "--static-dir",
                "examples/conduit/app/dist",
                "--server-bin",
                sys.executable,
                "--port",
                "70000",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(bad_port.returncode, 2)
        self.assertIn("port", bad_port.stderr)

        bad_timeout = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                "--mode",
                "conduit-run",
                "--postgres-image",
                "postgres:17-alpine",
                "--jwt-secret",
                "dev",
                "--static-dir",
                "examples/conduit/app/dist",
                "--server-bin",
                sys.executable,
                "--timeout",
                "-1",
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        self.assertEqual(bad_timeout.returncode, 2)
        self.assertIn("ready_timeout", bad_timeout.stderr)

    def test_normalize_exit_code_converts_negative_signal_to_posix_status(self) -> None:
        self.assertEqual(self.mod._normalize_exit_code(0), 0)
        self.assertEqual(self.mod._normalize_exit_code(42), 42)
        self.assertEqual(self.mod._normalize_exit_code(-signal.SIGTERM), 128 + signal.SIGTERM)
        self.assertEqual(self.mod._normalize_exit_code(-signal.SIGKILL), 128 + signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
