"""Shared HTTP client, PostgreSQL psql, and non-blocking barrier helpers for e2e/api tests.

Named with a leading underscore so `python3 -m unittest discover -s e2e/api -p '*_test.py'`
ignores this module as a test file while sibling `*_test.py` modules import from it.
"""

from __future__ import annotations

import io
import json
import os
import select
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import IO, Any

ApiResponse = tuple[int, dict[str, Any], str]


def require_env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if not value:
        raise RuntimeError(f"required environment variable {name} is not set")
    return value


def try_json(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def safe_response_summary(res: ApiResponse) -> str:
    """Format an HTTP response for test assertions without tokens or raw bodies."""
    status, body, _ = res
    return f"status={status} errors={body.get('errors')!r}"


def _extract_unbuffered_fd(stream: IO[bytes] | int) -> int:
    if isinstance(stream, bool):
        raise TypeError("stream must be an unbuffered binary stream or integer fd")
    if isinstance(stream, int):
        return stream
    if isinstance(stream, (io.TextIOBase, io.BufferedIOBase)):
        raise TypeError(
            "unbuffered binary stream (bufsize=0) or integer file descriptor required"
        )
    return stream.fileno()


def wait_for_marker(
    stream: IO[bytes] | int,
    marker: bytes,
    timeout_s: float,
) -> tuple[bool, bytes, bool]:
    """Read unbuffered bytes from `stream` until a complete line equals `marker`, EOF, or timeout.

    Each complete newline-terminated line (and any trailing non-empty line at EOF) is stripped of
    surrounding ASCII whitespace/CR before comparing to `marker`.
    Returns `(found, accumulated_output, hit_eof)`.
    Bounds total wall-clock elapsed time strictly to `timeout_s` via `select.select` + `os.read`.
    """
    if not marker or b"\n" in marker or b"\r" in marker or marker != marker.strip():
        raise ValueError(
            "marker must be a non-empty single-line bytes value without leading/trailing whitespace"
        )
    if timeout_s < 0:
        raise ValueError("timeout_s must be non-negative")

    fd = _extract_unbuffered_fd(stream)
    buf = bytearray()
    scan_pos = 0
    deadline = time.monotonic() + timeout_s

    while True:
        while True:
            nl = buf.find(b"\n", scan_pos)
            if nl == -1:
                break
            line = bytes(buf[scan_pos:nl]).strip()
            scan_pos = nl + 1
            if line == marker:
                return True, bytes(buf), False

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, bytes(buf), False

        try:
            ready, _, _ = select.select([fd], [], [], remaining)
        except InterruptedError:
            continue

        if not ready:
            return False, bytes(buf), False

        try:
            chunk = os.read(fd, 4096)
        except (InterruptedError, BlockingIOError):
            continue

        if not chunk:
            trailing = bytes(buf[scan_pos:]).strip()
            if trailing == marker:
                return True, bytes(buf), True
            return False, bytes(buf), True

        buf.extend(chunk)


def read_available_bytes(
    stream: IO[bytes] | int | None,
    *,
    timeout_s: float = 0.5,
    max_bytes: int = 16384,
) -> bytes:
    """Drain up to `max_bytes` from an unbuffered stream within `timeout_s` without blocking."""
    if timeout_s < 0:
        raise ValueError("timeout_s must be non-negative")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    if stream is None:
        return b""
    fd = _extract_unbuffered_fd(stream)
    buf = bytearray()
    deadline = time.monotonic() + timeout_s

    while len(buf) < max_bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ready, _, _ = select.select([fd], [], [], remaining)
        except InterruptedError:
            continue
        if not ready:
            break
        try:
            chunk = os.read(fd, min(4096, max_bytes - len(buf)))
        except (InterruptedError, BlockingIOError):
            continue
        except OSError:
            break
        if not chunk:
            break
        buf.extend(chunk)

    return bytes(buf)


@dataclass(frozen=True)
class BarrierHandle:
    _wait_for_waiters: Callable[[int, float], None]
    _release: Callable[[], None]

    def wait_for_waiters(self, expected: int, timeout_s: float = 15.0) -> None:
        self._wait_for_waiters(expected, timeout_s)

    def release(self) -> None:
        self._release()


class ConduitApiClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> ApiResponse:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Token {token}"
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, try_json(raw), raw
        except urllib.error.HTTPError as err:
            with err:
                raw = err.read().decode("utf-8")
            return err.code, try_json(raw), raw

    def register(self, username: str, email: str, password: str) -> ApiResponse:
        return self.request(
            "POST",
            "/api/users",
            {"user": {"username": username, "email": email, "password": password}},
        )

    def login(self, email: str, password: str) -> ApiResponse:
        return self.request(
            "POST",
            "/api/users/login",
            {"user": {"email": email, "password": password}},
        )

    def current_user(self, token: str) -> ApiResponse:
        return self.request("GET", "/api/user", token=token)

    def update_user(self, token: str, user_fields: dict[str, Any]) -> ApiResponse:
        return self.request("PUT", "/api/user", {"user": user_fields}, token=token)

    def create_article(
        self,
        token: str,
        *,
        title: str,
        description: str,
        body: str,
        tag_list: list[str] | None = None,
    ) -> ApiResponse:
        article: dict[str, Any] = {
            "title": title,
            "description": description,
            "body": body,
        }
        if tag_list is not None:
            article["tagList"] = tag_list
        return self.request("POST", "/api/articles", {"article": article}, token=token)

    def get_article(self, slug: str, token: str | None = None) -> ApiResponse:
        return self.request("GET", f"/api/articles/{slug}", token=token)

    def update_article(
        self,
        token: str | None,
        slug: str,
        article_fields: dict[str, Any],
    ) -> ApiResponse:
        return self.request(
            "PUT",
            f"/api/articles/{slug}",
            {"article": article_fields},
            token=token,
        )

    def list_articles(self, query: str = "") -> ApiResponse:
        suffix = f"?{query}" if query else ""
        return self.request("GET", f"/api/articles{suffix}")

    def list_tags(self) -> ApiResponse:
        return self.request("GET", "/api/tags")


class PostgresPsqlHelper:
    def __init__(self, container: str) -> None:
        self.container = container

    def _psql_cmd(self, variables: dict[str, str] | None = None) -> list[str]:
        cmd = [
            "docker",
            "exec",
            "-i",
            self.container,
            "psql",
            "-h",
            "127.0.0.1",
            "-U",
            "postgres",
            "-v",
            "ON_ERROR_STOP=1",
            "-tA",
        ]
        for key, value in (variables or {}).items():
            cmd.extend(["-v", f"{key}={value}"])
        return cmd

    def psql(self, sql: str, variables: dict[str, str] | None = None) -> str:
        proc = subprocess.run(
            self._psql_cmd(variables),
            input=sql + "\n",
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def waiting_advisory_lock_count(self, class_id: int, case_id: int) -> int:
        out = self.psql(
            f"""
            SELECT count(*) FROM pg_locks
            WHERE locktype = 'advisory'
              AND classid = {int(class_id)}
              AND objid = {int(case_id)}
              AND objsubid = 2
              AND NOT granted;
            """
        )
        return int(out)

    @contextmanager
    def advisory_lock_barrier(
        self,
        *,
        class_id: int,
        case_id: int,
        setup_sql: str,
        teardown_sql: str,
        lock_timeout_s: float = 10.0,
        unlock_timeout_s: float = 5.0,
    ) -> Generator[BarrierHandle]:
        """Hold a PostgreSQL session advisory lock in a dedicated unbuffered `psql` child.

        Both `LOCKED` and `UNLOCKED` waits are bounded via `wait_for_marker` (`bufsize=0` +
        `select.select` + `os.read`), and the child process plus trigger SQL are always cleaned
        up in `finally`.
        """
        lock_class = int(class_id)
        lock_obj = int(case_id)
        holder = subprocess.Popen(
            self._psql_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        holder_stdin = holder.stdin
        holder_stdout = holder.stdout
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            unlocked = False
            try:
                if holder_stdin is not None and holder_stdout is not None:
                    holder_stdin.write(
                        (
                            f"SELECT pg_advisory_unlock({lock_class}, {lock_obj});\n"
                            "SELECT 'UNLOCKED';\n"
                        ).encode("utf-8")
                    )
                    holder_stdin.flush()
                    unlocked, _, _ = wait_for_marker(
                        holder_stdout, b"UNLOCKED", timeout_s=unlock_timeout_s
                    )
                    holder_stdin.write(b"\\q\n")
                    holder_stdin.flush()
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
                        holder.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        holder.kill()
                        holder.wait(timeout=5)
                else:
                    if holder.poll() is None:
                        holder.terminate()
                        try:
                            holder.wait(timeout=1.0)
                        except subprocess.TimeoutExpired:
                            holder.kill()
                            holder.wait(timeout=5)
                    else:
                        holder.wait(timeout=5)

        def wait_for_waiters(expected: int, timeout_s: float = 15.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if self.waiting_advisory_lock_count(lock_class, lock_obj) >= expected:
                    return
                time.sleep(0.05)
            observed = self.waiting_advisory_lock_count(lock_class, lock_obj)
            raise AssertionError(
                f"timed out waiting for {expected} backends on barrier "
                f"({lock_class}, {lock_obj}); observed {observed}"
            )

        try:
            if holder_stdin is None or holder_stdout is None:
                raise RuntimeError("psql barrier process missing stdio pipes")

            holder_stdin.write(
                (
                    f"SELECT pg_advisory_lock({lock_class}, {lock_obj});\n"
                    "SELECT 'LOCKED';\n"
                ).encode("utf-8")
            )
            holder_stdin.flush()
            locked, output, hit_eof = wait_for_marker(
                holder_stdout, b"LOCKED", timeout_s=lock_timeout_s
            )
            if hit_eof:
                err = read_available_bytes(holder.stderr).decode(
                    "utf-8", errors="replace"
                )
                raise RuntimeError(f"barrier holder exited early: {err}")
            if not locked:
                seen = output.decode("utf-8", errors="replace").splitlines()
                raise RuntimeError(f"timed out waiting for barrier lock; saw {seen}")

            self.psql(setup_sql)
            yield BarrierHandle(_wait_for_waiters=wait_for_waiters, _release=release)
        finally:
            release()
            self.psql(teardown_sql)
