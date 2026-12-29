"""Fast offline unit tests for shared select-bounded barrier helpers (#314).

Runs completely offline (no Docker, PostgreSQL, or live HTTP server required) both
directly and as part of `python3 -m unittest discover -s e2e/api -p '*_test.py'`.
"""

from __future__ import annotations

import io
import os
import select
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

if __package__:
    from ._support import PostgresPsqlHelper, read_available_bytes, wait_for_marker
else:
    from _support import PostgresPsqlHelper, read_available_bytes, wait_for_marker


class _FakePsqlHelper(PostgresPsqlHelper):
    """Offline subclass overriding `_psql_cmd` and `psql` to test `advisory_lock_barrier`."""

    def __init__(self, python_script: str) -> None:
        super().__init__("unused-offline-container")
        self._python_script = python_script
        self.executed_sql: list[str] = []

    def _psql_cmd(self, variables: dict[str, str] | None = None) -> list[str]:
        return [sys.executable, "-u", "-c", self._python_script]

    def psql(self, sql: str, variables: dict[str, str] | None = None) -> str:
        self.executed_sql.append(sql.strip())
        return ""


class WaitForMarkerUnitTest(unittest.TestCase):
    def test_times_out_promptly_on_silent_open_pipe(self) -> None:
        r_fd, w_fd = os.pipe()
        try:
            with os.fdopen(r_fd, "rb", buffering=0) as reader:
                r_fd = -1
                start = time.monotonic()
                found, output, hit_eof = wait_for_marker(
                    reader, b"LOCKED", timeout_s=0.1
                )
                elapsed = time.monotonic() - start
            self.assertFalse(found)
            self.assertEqual(output, b"")
            self.assertFalse(hit_eof)
            self.assertGreaterEqual(elapsed, 0.08)
            self.assertLess(elapsed, 0.5)
        finally:
            if r_fd >= 0:
                os.close(r_fd)
            os.close(w_fd)

    def test_returns_cleanly_on_fragmented_writes(self) -> None:
        r_fd, w_fd = os.pipe()

        def writer() -> None:
            try:
                for chunk in (b"noise", b" line\n", b"LO", b"CK", b"ED\r\n"):
                    os.write(w_fd, chunk)
                    time.sleep(0.01)
            finally:
                os.close(w_fd)

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        try:
            with os.fdopen(r_fd, "rb", buffering=0) as reader:
                found, output, hit_eof = wait_for_marker(
                    reader, b"LOCKED", timeout_s=2.0
                )
            self.assertTrue(found)
            self.assertFalse(hit_eof)
            self.assertEqual(output, b"noise line\nLOCKED\r\n")
        finally:
            thread.join(timeout=2.0)

    def test_does_not_false_match_partial_line_prefix(self) -> None:
        r_fd, w_fd = os.pipe()
        first_chunk_read = threading.Event()
        real_read = os.read
        chunks_seen: list[bytes] = []

        def tracked_read(fd: int, n: int) -> bytes:
            chunk = real_read(fd, n)
            chunks_seen.append(chunk)
            if len(chunks_seen) == 1:
                first_chunk_read.set()
            return chunk

        def writer() -> None:
            try:
                # Write only the partial prefix first, wait until wait_for_marker reads it,
                # then complete the line as "LOCKED\n" followed by the real "LOCK\n" line.
                os.write(w_fd, b"LOCK")
                first_chunk_read.wait(timeout=2.0)
                os.write(w_fd, b"ED\nLOCK\n")
            finally:
                os.close(w_fd)

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        try:
            with (
                os.fdopen(r_fd, "rb", buffering=0) as reader,
                mock.patch.object(os, "read", side_effect=tracked_read),
            ):
                found, output, hit_eof = wait_for_marker(
                    reader, b"LOCK", timeout_s=2.0
                )
            self.assertTrue(found)
            self.assertFalse(hit_eof)
            self.assertEqual(chunks_seen[0], b"LOCK")
            self.assertEqual(output, b"LOCKED\nLOCK\n")
        finally:
            thread.join(timeout=2.0)

    def test_fails_promptly_on_eof_before_marker(self) -> None:
        r_fd, w_fd = os.pipe()
        os.write(w_fd, b"t\npartial_without_marker\n")
        os.close(w_fd)

        with os.fdopen(r_fd, "rb", buffering=0) as reader:
            start = time.monotonic()
            found, output, hit_eof = wait_for_marker(reader, b"LOCKED", timeout_s=5.0)
            elapsed = time.monotonic() - start

        self.assertFalse(found)
        self.assertTrue(hit_eof)
        self.assertEqual(output, b"t\npartial_without_marker\n")
        self.assertLess(elapsed, 0.5)

    def test_matches_marker_at_eof_without_trailing_newline(self) -> None:
        r_fd, w_fd = os.pipe()
        os.write(w_fd, b"LOCKED")
        os.close(w_fd)

        with os.fdopen(r_fd, "rb", buffering=0) as reader:
            found, output, hit_eof = wait_for_marker(reader, b"LOCKED", timeout_s=2.0)

        self.assertTrue(found)
        self.assertTrue(hit_eof)
        self.assertEqual(output, b"LOCKED")

    def test_handles_non_utf8_bytes_safely(self) -> None:
        r_fd, w_fd = os.pipe()
        os.write(w_fd, b"\xff\xfe\x80invalid-utf8\n  UNLOCKED  \n")
        os.close(w_fd)

        with os.fdopen(r_fd, "rb", buffering=0) as reader:
            found, output, hit_eof = wait_for_marker(
                reader, b"UNLOCKED", timeout_s=2.0
            )

        self.assertTrue(found)
        self.assertFalse(hit_eof)
        self.assertEqual(output, b"\xff\xfe\x80invalid-utf8\n  UNLOCKED  \n")

    def test_bounds_total_wall_clock_time_under_continuous_non_marker_trickle(
        self,
    ) -> None:
        r_fd, w_fd = os.pipe()
        stop = threading.Event()

        def trickler() -> None:
            try:
                while not stop.is_set():
                    try:
                        os.write(w_fd, b"still-waiting\n")
                    except OSError:
                        break
                    time.sleep(0.02)
            finally:
                os.close(w_fd)

        thread = threading.Thread(target=trickler, daemon=True)
        thread.start()
        try:
            with os.fdopen(r_fd, "rb", buffering=0) as reader:
                start = time.monotonic()
                found, output, hit_eof = wait_for_marker(
                    reader, b"LOCKED", timeout_s=0.15
                )
                elapsed = time.monotonic() - start
            self.assertFalse(found)
            self.assertFalse(hit_eof)
            self.assertIn(b"still-waiting\n", output)
            self.assertLess(elapsed, 0.5)
        finally:
            stop.set()
            thread.join(timeout=2.0)

    def test_recovers_from_eintr_in_select_and_read(self) -> None:
        r_fd, w_fd = os.pipe()
        os.write(w_fd, b"LOCKED\n")
        os.close(w_fd)

        real_select = select.select
        real_read = os.read
        select_calls = 0
        read_calls = 0

        def flaky_select(*args: object, **kwargs: object) -> object:
            nonlocal select_calls
            select_calls += 1
            if select_calls == 1:
                raise InterruptedError("simulated EINTR in select")
            return real_select(*args, **kwargs)  # type: ignore[arg-type]

        def flaky_read(fd: int, n: int) -> bytes:
            nonlocal read_calls
            read_calls += 1
            if read_calls == 1:
                raise InterruptedError("simulated EINTR in read")
            return real_read(fd, n)

        with (
            os.fdopen(r_fd, "rb", buffering=0) as reader,
            mock.patch.object(select, "select", side_effect=flaky_select),
            mock.patch.object(os, "read", side_effect=flaky_read),
        ):
            found, output, hit_eof = wait_for_marker(reader, b"LOCKED", timeout_s=2.0)

        self.assertTrue(found)
        self.assertFalse(hit_eof)
        self.assertEqual(output, b"LOCKED\n")
        self.assertGreaterEqual(select_calls, 2)
        self.assertGreaterEqual(read_calls, 2)

    def test_rejects_buffered_or_text_streams_and_invalid_arguments(self) -> None:
        r_fd, w_fd = os.pipe()
        os.close(w_fd)
        with os.fdopen(r_fd, "r", encoding="utf-8") as text_reader:
            with self.assertRaises(TypeError):
                wait_for_marker(text_reader, b"LOCKED", timeout_s=0.1)  # type: ignore[arg-type]

        r_fd2, w_fd2 = os.pipe()
        os.close(w_fd2)
        with os.fdopen(r_fd2, "rb", buffering=1024) as buffered_reader:
            with self.assertRaises(TypeError):
                wait_for_marker(buffered_reader, b"LOCKED", timeout_s=0.1)

        with self.assertRaises(ValueError):
            wait_for_marker(io.BytesIO(), b"", timeout_s=0.1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            wait_for_marker(io.BytesIO(), b" LOCKED ", timeout_s=0.1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            wait_for_marker(io.BytesIO(), b"LOCK\nED", timeout_s=0.1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            wait_for_marker(io.BytesIO(), b"LOCKED", timeout_s=-1.0)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            read_available_bytes(None, timeout_s=-0.1)
        with self.assertRaises(ValueError):
            read_available_bytes(None, max_bytes=0)

    def test_read_available_bytes_bounds_wait_and_drains_open_pipe(self) -> None:
        r_fd, w_fd = os.pipe()
        try:
            with os.fdopen(r_fd, "rb", buffering=0) as reader:
                r_fd = -1
                start = time.monotonic()
                data = read_available_bytes(reader, timeout_s=0.08)
                elapsed = time.monotonic() - start
                self.assertEqual(data, b"")
                self.assertGreaterEqual(elapsed, 0.06)
                self.assertLess(elapsed, 0.5)

                os.write(w_fd, b"stderr-detail")
                start2 = time.monotonic()
                drained = read_available_bytes(reader, timeout_s=0.08)
                elapsed2 = time.monotonic() - start2
                self.assertEqual(drained, b"stderr-detail")
                self.assertLess(elapsed2, 0.5)
        finally:
            if r_fd >= 0:
                os.close(r_fd)
            os.close(w_fd)


class AdvisoryLockBarrierOfflineTest(unittest.TestCase):
    def _track_popen(self) -> tuple[list[subprocess.Popen[bytes]], mock._patch]:
        spawned: list[subprocess.Popen[bytes]] = []
        real_popen = subprocess.Popen

        def tracking_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
            proc = real_popen(*args, **kwargs)  # type: ignore[call-overload]
            spawned.append(proc)
            return proc

        return spawned, mock.patch.object(subprocess, "Popen", side_effect=tracking_popen)

    def test_barrier_times_out_promptly_when_holder_stalls_before_locked(self) -> None:
        pg = _FakePsqlHelper("import time; time.sleep(30)")
        spawned, patcher = self._track_popen()
        with patcher:
            start = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "timed out waiting for barrier lock"):
                with pg.advisory_lock_barrier(
                    class_id=4646,
                    case_id=1,
                    setup_sql="SETUP",
                    teardown_sql="TEARDOWN",
                    lock_timeout_s=0.15,
                    unlock_timeout_s=0.15,
                ):
                    self.fail("barrier should not enter body when LOCKED times out")
            elapsed = time.monotonic() - start
        self.assertLess(elapsed, 2.0)
        self.assertEqual(pg.executed_sql, ["TEARDOWN"])
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll(), "stalled holder child must be terminated and reaped")

    def test_barrier_bounds_release_when_holder_stalls_before_unlocked(self) -> None:
        script = (
            "import sys, time\n"
            "sys.stdin.readline()\n"
            "sys.stdin.readline()\n"
            "sys.stdout.write('LOCKED\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(30)\n"
        )
        pg = _FakePsqlHelper(script)
        spawned, patcher = self._track_popen()
        with patcher:
            with pg.advisory_lock_barrier(
                class_id=4646,
                case_id=2,
                setup_sql="CREATE_TRIGGER",
                teardown_sql="DROP_TRIGGER",
                lock_timeout_s=2.0,
                unlock_timeout_s=0.15,
            ) as barrier:
                self.assertEqual(pg.executed_sql, ["CREATE_TRIGGER"])
                start = time.monotonic()
                barrier.release()
                release_elapsed = time.monotonic() - start
                self.assertLess(release_elapsed, 2.0)
        self.assertEqual(pg.executed_sql, ["CREATE_TRIGGER", "DROP_TRIGGER"])
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll(), "stalled holder child must be terminated and reaped")

    def test_barrier_reports_early_exit_with_stderr_and_runs_teardown(self) -> None:
        script = (
            "import sys\n"
            "sys.stderr.write('simulated psql connection error\\n')\n"
            "sys.stderr.flush()\n"
            "sys.exit(2)\n"
        )
        pg = _FakePsqlHelper(script)
        spawned, patcher = self._track_popen()
        with patcher:
            start = time.monotonic()
            with self.assertRaisesRegex(
                RuntimeError, "barrier holder exited early: simulated psql connection error"
            ):
                with pg.advisory_lock_barrier(
                    class_id=4646,
                    case_id=3,
                    setup_sql="SETUP",
                    teardown_sql="TEARDOWN",
                    lock_timeout_s=5.0,
                ):
                    self.fail("barrier should not enter body when holder exits early")
            self.assertLess(time.monotonic() - start, 2.0)
        self.assertEqual(pg.executed_sql, ["TEARDOWN"])
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())

    def test_barrier_rejects_holder_that_prints_locked_at_eof_and_exits(self) -> None:
        script = (
            "import sys\n"
            "sys.stdout.write('LOCKED')\n"
            "sys.stdout.flush()\n"
            "sys.stderr.write('connection closed right after LOCKED\\n')\n"
            "sys.stderr.flush()\n"
        )
        pg = _FakePsqlHelper(script)
        spawned, patcher = self._track_popen()
        with patcher:
            with self.assertRaisesRegex(
                RuntimeError,
                "barrier holder exited early: connection closed right after LOCKED",
            ):
                with pg.advisory_lock_barrier(
                    class_id=4646,
                    case_id=6,
                    setup_sql="SETUP",
                    teardown_sql="TEARDOWN",
                    lock_timeout_s=2.0,
                ):
                    self.fail("barrier must not proceed when holder exited at EOF")
        self.assertEqual(pg.executed_sql, ["TEARDOWN"])
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())

    def test_barrier_cleans_up_child_and_runs_teardown_if_setup_sql_fails(self) -> None:
        script = (
            "import sys\n"
            "for line in sys.stdin:\n"
            "    if \"'LOCKED'\" in line:\n"
            "        sys.stdout.write('LOCKED\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif \"'UNLOCKED'\" in line:\n"
            "        sys.stdout.write('t\\nUNLOCKED\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif line.strip() == '\\\\q':\n"
            "        break\n"
        )

        class _FailingSetupHelper(_FakePsqlHelper):
            def psql(self, sql: str, variables: dict[str, str] | None = None) -> str:
                self.executed_sql.append(sql.strip())
                if sql.strip() == "SETUP_FAIL":
                    raise RuntimeError("boom during setup")
                return ""

        pg = _FailingSetupHelper(script)
        spawned, patcher = self._track_popen()
        with patcher:
            with self.assertRaisesRegex(RuntimeError, "boom during setup"):
                with pg.advisory_lock_barrier(
                    class_id=4646,
                    case_id=5,
                    setup_sql="SETUP_FAIL",
                    teardown_sql="TEARDOWN_AFTER_FAIL",
                    lock_timeout_s=2.0,
                    unlock_timeout_s=2.0,
                ):
                    self.fail("barrier should not enter body when setup_sql fails")
        self.assertEqual(pg.executed_sql, ["SETUP_FAIL", "TEARDOWN_AFTER_FAIL"])
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())

    def test_barrier_normal_lock_unlock_lifecycle_runs_setup_and_teardown(self) -> None:
        script = (
            "import sys\n"
            "for line in sys.stdin:\n"
            "    if \"'LOCKED'\" in line:\n"
            "        sys.stdout.write('LOCKED\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif \"'UNLOCKED'\" in line:\n"
            "        sys.stdout.write('t\\nUNLOCKED\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif line.strip() == '\\\\q':\n"
            "        break\n"
        )
        pg = _FakePsqlHelper(script)
        spawned, patcher = self._track_popen()
        with patcher:
            with pg.advisory_lock_barrier(
                class_id=4646,
                case_id=4,
                setup_sql="SETUP_SQL",
                teardown_sql="TEARDOWN_SQL",
                lock_timeout_s=2.0,
                unlock_timeout_s=2.0,
            ) as barrier:
                self.assertEqual(pg.executed_sql, ["SETUP_SQL"])
                barrier.release()
                # Calling release a second time must be idempotent.
                barrier.release()
        self.assertEqual(pg.executed_sql, ["SETUP_SQL", "TEARDOWN_SQL"])
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0].poll(), 0)


if __name__ == "__main__":
    unittest.main()
