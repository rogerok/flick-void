"""First-party HTTP/PostgreSQL regression tests for concurrent account write conflicts (#45).

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  PG_CONTAINER=void-conduit-api-reg-db \
  SERVER_LOG_FILE=/tmp/conduit-server.log \
  python3 -m unittest discover -s e2e/api -p '*_test.py' -v
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import secrets
import select
import subprocess
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import IO, Any

BARRIER_CLASS_ID = 4545

ApiResponse = tuple[int, dict[str, Any], str]


def _safe_response_summary(res: ApiResponse) -> str:
    """Format an HTTP response for test assertions without tokens or raw bodies."""
    status, body, _ = res
    return f"status={status} errors={body.get('errors')!r}"


def _wait_for_marker(
    stream: IO[bytes],
    marker: bytes,
    timeout_s: float,
) -> tuple[bool, bytes, bool]:
    """Read unbuffered bytes from `stream` until a line equals `marker`, EOF, or timeout.

    Returns `(found, accumulated_output, hit_eof)`.
    """
    fd = stream.fileno()
    buf = bytearray()
    deadline = time.monotonic() + timeout_s
    while True:
        lines = [line.strip() for line in buf.splitlines()]
        if marker in lines:
            return True, bytes(buf), False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, bytes(buf), False
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            return False, bytes(buf), False
        chunk = os.read(fd, 4096)
        if not chunk:
            return False, bytes(buf), True
        buf.extend(chunk)


@dataclass(frozen=True)
class BarrierHandle:
    wait_for_waiters: Callable[[int], None]
    release: Callable[[], None]


@dataclass(frozen=True, kw_only=True)
class UsernameUpdateAttempt:
    orig_username: str
    email: str
    orig_pw: str = field(repr=False)
    new_pw: str = field(repr=False)
    orig_bio: str
    orig_image: str
    new_bio: str
    new_image: str
    token: str = field(repr=False)
    res: ApiResponse = field(repr=False)


@dataclass(frozen=True, kw_only=True)
class EmailUpdateAttempt:
    orig_username: str
    orig_email: str
    new_username: str
    new_bio: str
    res: ApiResponse = field(repr=False)


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if not value:
        raise RuntimeError(f"required environment variable {name} is not set")
    return value


class ConduitApiClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> tuple[int, dict[str, Any], str]:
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
                body = _try_json(raw)
                return resp.status, body, raw
        except urllib.error.HTTPError as err:
            with err:
                raw = err.read().decode("utf-8")
            return err.code, _try_json(raw), raw

    def register(
        self, username: str, email: str, password: str
    ) -> tuple[int, dict[str, Any], str]:
        return self.request(
            "POST",
            "/api/users",
            {"user": {"username": username, "email": email, "password": password}},
        )

    def login(self, email: str, password: str) -> tuple[int, dict[str, Any], str]:
        return self.request(
            "POST",
            "/api/users/login",
            {"user": {"email": email, "password": password}},
        )

    def current_user(self, token: str) -> tuple[int, dict[str, Any], str]:
        return self.request("GET", "/api/user", token=token)

    def update_user(
        self, token: str, user_fields: dict[str, Any]
    ) -> tuple[int, dict[str, Any], str]:
        return self.request("PUT", "/api/user", {"user": user_fields}, token=token)


def _try_json(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


class PostgresRaceHelper:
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

    def unique_constraints_on_users(self) -> dict[str, str]:
        out = self.psql(
            """
            SELECT c.conname, a.attname
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(c.conkey)
            WHERE t.relname = 'users' AND c.contype = 'u'
            ORDER BY c.conname;
            """
        )
        mapping: dict[str, str] = {}
        for line in out.splitlines():
            if "|" in line:
                name, col = line.split("|", 1)
                mapping[col] = name
        return mapping

    def count_users_by_username(self, username: str) -> int:
        return int(
            self.psql(
                "SELECT count(*) FROM users WHERE username = :'username';",
                {"username": username},
            )
        )

    def count_users_by_email(self, email: str) -> int:
        return int(
            self.psql(
                "SELECT count(*) FROM users WHERE email = :'email';",
                {"email": email},
            )
        )

    def user_row_by_email(self, email: str) -> dict[str, str] | None:
        out = self.psql(
            """
            SELECT username, email, coalesce(bio, '<NULL>'), coalesce(image, '<NULL>')
            FROM users
            WHERE email = :'email';
            """,
            {"email": email},
        )
        if not out:
            return None
        username, row_email, bio, image = out.split("|", 3)
        return {"username": username, "email": row_email, "bio": bio, "image": image}

    def waiting_advisory_lock_count(self, case_id: int) -> int:
        out = self.psql(
            f"""
            SELECT count(*) FROM pg_locks
            WHERE locktype = 'advisory'
              AND classid = {BARRIER_CLASS_ID}
              AND objid = {case_id}
              AND objsubid = 2
              AND NOT granted;
            """
        )
        return int(out)

    @contextmanager
    def write_barrier(
        self,
        *,
        event: str,
        case_id: int,
        match_prefix: str,
    ) -> Generator[BarrierHandle]:
        """Hold a PostgreSQL advisory lock so two concurrent writes pause in a trigger
        after passing preliminary SELECT checks and before either commits."""
        if event not in ("INSERT", "UPDATE"):
            raise ValueError(f"unsupported trigger event: {event}")
        trigger_name = f"void_race45_barrier_{case_id}"
        func_name = f"void_race45_barrier_fn_{case_id}"

        holder = subprocess.Popen(
            self._psql_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        holder_stdin = holder.stdin
        holder_stdout = holder.stdout
        if holder_stdin is None or holder_stdout is None:
            raise RuntimeError("psql barrier process missing stdio pipes")
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            try:
                holder_stdin.write(
                    (
                        f"SELECT pg_advisory_unlock({BARRIER_CLASS_ID}, {case_id});\n"
                        "SELECT 'UNLOCKED';\n"
                    ).encode()
                )
                holder_stdin.flush()
                _wait_for_marker(holder_stdout, b"UNLOCKED", timeout_s=5.0)
                holder_stdin.write(b"\\q\n")
                holder_stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                for stream in (holder.stdin, holder.stdout, holder.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                try:
                    holder.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    holder.wait(timeout=5)

        def wait_for_waiters(expected: int, timeout_s: float = 15.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if self.waiting_advisory_lock_count(case_id) >= expected:
                    return
                time.sleep(0.05)
            observed = self.waiting_advisory_lock_count(case_id)
            raise AssertionError(
                f"timed out waiting for {expected} backends on barrier {case_id}; "
                f"observed {observed}"
            )

        try:
            holder_stdin.write(
                (
                    f"SELECT pg_advisory_lock({BARRIER_CLASS_ID}, {case_id});\n"
                    "SELECT 'LOCKED';\n"
                ).encode()
            )
            holder_stdin.flush()
            locked, output, hit_eof = _wait_for_marker(
                holder_stdout, b"LOCKED", timeout_s=10.0
            )
            if not locked:
                if hit_eof:
                    err = (
                        holder.stderr.read().decode("utf-8", errors="replace")
                        if holder.stderr
                        else ""
                    )
                    raise RuntimeError(f"barrier holder exited early: {err}")
                seen = output.decode("utf-8", errors="replace").splitlines()
                raise RuntimeError(f"timed out waiting for barrier lock; saw {seen}")

            escaped_prefix = match_prefix.replace("'", "''")
            self.psql(
                f"""
                CREATE OR REPLACE FUNCTION {func_name}() RETURNS trigger AS $$
                BEGIN
                  IF NEW.username LIKE '{escaped_prefix}%'
                     OR NEW.email LIKE '{escaped_prefix}%' THEN
                    PERFORM pg_advisory_xact_lock({BARRIER_CLASS_ID}, {case_id});
                  END IF;
                  RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
                DROP TRIGGER IF EXISTS {trigger_name} ON users;
                CREATE TRIGGER {trigger_name}
                  BEFORE {event} ON users
                  FOR EACH ROW
                  EXECUTE FUNCTION {func_name}();
                """
            )
            yield BarrierHandle(wait_for_waiters=wait_for_waiters, release=release)
        finally:
            release()
            self.psql(
                f"""
                DROP TRIGGER IF EXISTS {trigger_name} ON users;
                DROP FUNCTION IF EXISTS {func_name}();
                """
            )

    @contextmanager
    def fault_trigger(
        self,
        *,
        event: str,
        case_id: int,
        match_prefix: str,
        sqlstate: str,
        constraint: str | None,
        detail_marker: str,
    ) -> Generator[None]:
        """Inject a specific PostgreSQL SQLSTATE/constraint error on matching user writes."""
        if event not in ("INSERT", "UPDATE"):
            raise ValueError(f"unsupported trigger event: {event}")
        trigger_name = f"void_fault45_{case_id}"
        func_name = f"void_fault45_fn_{case_id}"
        escaped_prefix = match_prefix.replace("'", "''")
        escaped_marker = detail_marker.replace("'", "''")
        escaped_state = sqlstate.replace("'", "''")
        constraint_clause = ""
        if constraint is not None:
            escaped_constraint = constraint.replace("'", "''")
            constraint_clause = f", CONSTRAINT = '{escaped_constraint}'"

        try:
            self.psql(
                f"""
                CREATE OR REPLACE FUNCTION {func_name}() RETURNS trigger AS $$
                BEGIN
                  IF NEW.username LIKE '{escaped_prefix}%'
                     OR NEW.email LIKE '{escaped_prefix}%' THEN
                    RAISE EXCEPTION 'injected fault {escaped_marker}'
                      USING ERRCODE = '{escaped_state}'{constraint_clause};
                  END IF;
                  RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
                DROP TRIGGER IF EXISTS {trigger_name} ON users;
                CREATE TRIGGER {trigger_name}
                  BEFORE {event} ON users
                  FOR EACH ROW
                  EXECUTE FUNCTION {func_name}();
                """
            )
            yield
        finally:
            self.psql(
                f"""
                DROP TRIGGER IF EXISTS {trigger_name} ON users;
                DROP FUNCTION IF EXISTS {func_name}();
                """
            )


class ConcurrentAccountConflictTest(unittest.TestCase):
    client: ConduitApiClient
    pg: PostgresRaceHelper
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitApiClient(_env("BASE_URL"))
        cls.pg = PostgresRaceHelper(_env("PG_CONTAINER"))
        cls.run_uid = secrets.token_hex(4)

    def _prefix(self, tag: str) -> str:
        return f"c45_{tag}_{self.run_uid}"

    def _assert_no_sql_diagnostics(self, raw: str) -> None:
        lowered = raw.lower()
        for leak in [
            "23505",
            "23514",
            "users_username_key",
            "users_email_key",
            "duplicate key",
            "sqlstate",
            "pg_advisory",
            "violates unique constraint",
        ]:
            self.assertNotIn(leak, lowered, f"SQL diagnostic {leak!r} leaked in response")

    def test_01_users_table_has_expected_unique_constraints(self) -> None:
        constraints = self.pg.unique_constraints_on_users()
        self.assertEqual(constraints.get("username"), "users_username_key")
        self.assertEqual(constraints.get("email"), "users_email_key")

    def test_02_concurrent_register_same_username_different_emails(self) -> None:
        prefix = self._prefix("reg_u")
        shared_username = f"{prefix}_shared"
        email_a = f"{prefix}_a@example.com"
        email_b = f"{prefix}_b@example.com"

        with (
            self.pg.write_barrier(
                event="INSERT", case_id=1, match_prefix=prefix
            ) as barrier,
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            fut_a = pool.submit(
                self.client.register, shared_username, email_a, "password-a-1"
            )
            fut_b = pool.submit(
                self.client.register, shared_username, email_b, "password-b-1"
            )
            barrier.wait_for_waiters(2)
            barrier.release()
            res_a = fut_a.result(timeout=20)
            res_b = fut_b.result(timeout=20)

        results = [("a", email_a, "password-a-1", res_a), ("b", email_b, "password-b-1", res_b)]
        statuses = sorted(r[3][0] for r in results)
        summaries = [(r[0], _safe_response_summary(r[3])) for r in results]
        self.assertEqual(statuses, [201, 409], f"unexpected statuses: {summaries}")

        winner = next(r for r in results if r[3][0] == 201)
        loser = next(r for r in results if r[3][0] == 409)

        _, win_email, _, (_, win_body, _) = winner
        _, lose_email, lose_pw, (_, lose_body, lose_raw) = loser

        self.assertEqual(
            lose_body.get("errors", {}).get("username"),
            ["has already been taken"],
            f"unexpected 409 body: {_safe_response_summary(loser[3])}",
        )
        self.assertNotIn("email", lose_body.get("errors", {}))
        self.assertNotIn("user", lose_body)
        self._assert_no_sql_diagnostics(lose_raw)

        self.assertEqual(self.pg.count_users_by_username(shared_username), 1)
        self.assertEqual(self.pg.count_users_by_email(win_email), 1)
        self.assertEqual(self.pg.count_users_by_email(lose_email), 0)

        # Winner's issued session is valid; loser cannot log in.
        me_res = self.client.current_user(win_body["user"]["token"])
        st, me_body, _ = me_res
        self.assertEqual(st, 200, f"winner session invalid: {_safe_response_summary(me_res)}")
        self.assertEqual(me_body["user"]["email"], win_email)
        st, _, _ = self.client.login(lose_email, lose_pw)
        self.assertEqual(st, 401)

    def test_03_concurrent_register_same_email_different_usernames(self) -> None:
        prefix = self._prefix("reg_e")
        shared_email = f"{prefix}_shared@example.com"
        user_a = f"{prefix}_a"
        user_b = f"{prefix}_b"

        with (
            self.pg.write_barrier(
                event="INSERT", case_id=2, match_prefix=prefix
            ) as barrier,
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            fut_a = pool.submit(
                self.client.register, user_a, shared_email, "password-a-2"
            )
            fut_b = pool.submit(
                self.client.register, user_b, shared_email, "password-b-2"
            )
            barrier.wait_for_waiters(2)
            barrier.release()
            res_a = fut_a.result(timeout=20)
            res_b = fut_b.result(timeout=20)

        results = [("a", user_a, res_a), ("b", user_b, res_b)]
        statuses = sorted(r[2][0] for r in results)
        summaries = [(r[0], _safe_response_summary(r[2])) for r in results]
        self.assertEqual(statuses, [201, 409], f"unexpected statuses: {summaries}")

        winner = next(r for r in results if r[2][0] == 201)
        loser = next(r for r in results if r[2][0] == 409)

        _, win_user, (_, win_body, _) = winner
        _, lose_user, (_, lose_body, lose_raw) = loser

        self.assertEqual(
            lose_body.get("errors", {}).get("email"),
            ["has already been taken"],
            f"unexpected 409 body: {_safe_response_summary(loser[2])}",
        )
        self.assertNotIn("username", lose_body.get("errors", {}))
        self.assertNotIn("user", lose_body)
        self._assert_no_sql_diagnostics(lose_raw)

        self.assertEqual(self.pg.count_users_by_email(shared_email), 1)
        self.assertEqual(self.pg.count_users_by_username(win_user), 1)
        self.assertEqual(self.pg.count_users_by_username(lose_user), 0)

        me_res = self.client.current_user(win_body["user"]["token"])
        st, me_body, _ = me_res
        self.assertEqual(st, 200, f"winner session invalid: {_safe_response_summary(me_res)}")
        self.assertEqual(me_body["user"]["username"], win_user)

    def test_04_concurrent_update_same_username_no_partial_update(self) -> None:
        prefix = self._prefix("upd_u")
        target_username = f"{prefix}_target"

        u1, e1, pw1 = f"{prefix}_u1", f"{prefix}_u1@example.com", "orig-pw-u1"
        u2, e2, pw2 = f"{prefix}_u2", f"{prefix}_u2@example.com", "orig-pw-u2"
        reg1 = self.client.register(u1, e1, pw1)
        reg2 = self.client.register(u2, e2, pw2)
        self.assertEqual(reg1[0], 201, _safe_response_summary(reg1))
        self.assertEqual(reg2[0], 201, _safe_response_summary(reg2))
        tok1, tok2 = reg1[1]["user"]["token"], reg2[1]["user"]["token"]

        # Seed distinct original bio/image so partial update detection is unmistakable.
        seed1 = self.client.update_user(
            tok1, {"bio": "orig-bio-1", "image": "https://example.com/orig1.png"}
        )
        self.assertEqual(seed1[0], 200, _safe_response_summary(seed1))
        seed2 = self.client.update_user(
            tok2, {"bio": "orig-bio-2", "image": "https://example.com/orig2.png"}
        )
        self.assertEqual(seed2[0], 200, _safe_response_summary(seed2))

        payload1 = {
            "username": target_username,
            "bio": "new-bio-1",
            "image": "https://example.com/new1.png",
            "password": "changed-pw-u1",
        }
        payload2 = {
            "username": target_username,
            "bio": "new-bio-2",
            "image": "https://example.com/new2.png",
            "password": "changed-pw-u2",
        }

        with (
            self.pg.write_barrier(
                event="UPDATE", case_id=3, match_prefix=prefix
            ) as barrier,
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            fut_1 = pool.submit(self.client.update_user, tok1, payload1)
            fut_2 = pool.submit(self.client.update_user, tok2, payload2)
            barrier.wait_for_waiters(2)
            barrier.release()
            res_1 = fut_1.result(timeout=20)
            res_2 = fut_2.result(timeout=20)

        accounts = [
            UsernameUpdateAttempt(
                orig_username=u1,
                email=e1,
                orig_pw=pw1,
                new_pw="changed-pw-u1",
                orig_bio="orig-bio-1",
                orig_image="https://example.com/orig1.png",
                new_bio="new-bio-1",
                new_image="https://example.com/new1.png",
                token=tok1,
                res=res_1,
            ),
            UsernameUpdateAttempt(
                orig_username=u2,
                email=e2,
                orig_pw=pw2,
                new_pw="changed-pw-u2",
                orig_bio="orig-bio-2",
                orig_image="https://example.com/orig2.png",
                new_bio="new-bio-2",
                new_image="https://example.com/new2.png",
                token=tok2,
                res=res_2,
            ),
        ]
        statuses = sorted(a.res[0] for a in accounts)
        summaries = [(a.orig_username, _safe_response_summary(a.res)) for a in accounts]
        self.assertEqual(statuses, [200, 409], f"unexpected statuses: {summaries}")

        winner = next(a for a in accounts if a.res[0] == 200)
        loser = next(a for a in accounts if a.res[0] == 409)

        _, lose_body, lose_raw = loser.res
        self.assertEqual(
            lose_body.get("errors", {}).get("username"),
            ["has already been taken"],
            f"unexpected 409 body: {_safe_response_summary(loser.res)}",
        )
        self.assertNotIn("email", lose_body.get("errors", {}))
        self._assert_no_sql_diagnostics(lose_raw)

        # Winner persisted all updated fields.
        win_row = self.pg.user_row_by_email(winner.email)
        self.assertEqual(
            win_row,
            {
                "username": target_username,
                "email": winner.email,
                "bio": winner.new_bio,
                "image": winner.new_image,
            },
        )
        # Loser has zero partial updates (DB row, GET /api/user, and password all unchanged).
        lose_row = self.pg.user_row_by_email(loser.email)
        self.assertEqual(
            lose_row,
            {
                "username": loser.orig_username,
                "email": loser.email,
                "bio": loser.orig_bio,
                "image": loser.orig_image,
            },
        )
        st, me_body, _ = self.client.current_user(loser.token)
        self.assertEqual(st, 200)
        self.assertEqual(me_body["user"]["username"], loser.orig_username)
        self.assertEqual(me_body["user"]["bio"], loser.orig_bio)
        self.assertEqual(me_body["user"]["image"], loser.orig_image)

        st, _, _ = self.client.login(loser.email, loser.orig_pw)
        self.assertEqual(st, 200)
        st, _, _ = self.client.login(loser.email, loser.new_pw)
        self.assertEqual(st, 401)

    def test_05_concurrent_update_same_email_no_partial_update(self) -> None:
        prefix = self._prefix("upd_e")
        target_email = f"{prefix}_target@example.com"

        u1, e1, pw1 = f"{prefix}_e1", f"{prefix}_e1@example.com", "orig-pw-e1"
        u2, e2, pw2 = f"{prefix}_e2", f"{prefix}_e2@example.com", "orig-pw-e2"
        reg1 = self.client.register(u1, e1, pw1)
        reg2 = self.client.register(u2, e2, pw2)
        self.assertEqual(reg1[0], 201, _safe_response_summary(reg1))
        self.assertEqual(reg2[0], 201, _safe_response_summary(reg2))
        tok1, tok2 = reg1[1]["user"]["token"], reg2[1]["user"]["token"]

        payload1 = {
            "email": target_email,
            "username": f"{prefix}_renamed1",
            "bio": "email-race-bio-1",
        }
        payload2 = {
            "email": target_email,
            "username": f"{prefix}_renamed2",
            "bio": "email-race-bio-2",
        }

        with (
            self.pg.write_barrier(
                event="UPDATE", case_id=4, match_prefix=prefix
            ) as barrier,
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            fut_1 = pool.submit(self.client.update_user, tok1, payload1)
            fut_2 = pool.submit(self.client.update_user, tok2, payload2)
            barrier.wait_for_waiters(2)
            barrier.release()
            res_1 = fut_1.result(timeout=20)
            res_2 = fut_2.result(timeout=20)

        accounts = [
            EmailUpdateAttempt(
                orig_username=u1,
                orig_email=e1,
                new_username=f"{prefix}_renamed1",
                new_bio="email-race-bio-1",
                res=res_1,
            ),
            EmailUpdateAttempt(
                orig_username=u2,
                orig_email=e2,
                new_username=f"{prefix}_renamed2",
                new_bio="email-race-bio-2",
                res=res_2,
            ),
        ]
        statuses = sorted(a.res[0] for a in accounts)
        summaries = [(a.orig_username, _safe_response_summary(a.res)) for a in accounts]
        self.assertEqual(statuses, [200, 409], f"unexpected statuses: {summaries}")

        winner = next(a for a in accounts if a.res[0] == 200)
        loser = next(a for a in accounts if a.res[0] == 409)

        _, lose_body, lose_raw = loser.res
        self.assertEqual(
            lose_body.get("errors", {}).get("email"),
            ["has already been taken"],
            f"unexpected 409 body: {_safe_response_summary(loser.res)}",
        )
        self.assertNotIn("username", lose_body.get("errors", {}))
        self._assert_no_sql_diagnostics(lose_raw)

        self.assertEqual(self.pg.count_users_by_email(target_email), 1)
        win_row = self.pg.user_row_by_email(target_email)
        self.assertEqual(
            win_row,
            {
                "username": winner.new_username,
                "email": target_email,
                "bio": winner.new_bio,
                "image": "<NULL>",
            },
        )
        lose_row = self.pg.user_row_by_email(loser.orig_email)
        self.assertEqual(
            lose_row,
            {
                "username": loser.orig_username,
                "email": loser.orig_email,
                "bio": "<NULL>",
                "image": "<NULL>",
            },
        )

    def test_06_unmapped_constraints_missing_metadata_and_non_unique_errors_are_not_409_or_success(
        self,
    ) -> None:
        cases = [
            (10, "unknown_constraint", "23505", "users_custom_unmapped_key"),
            (11, "missing_constraint", "23505", None),
            (12, "non_unique_with_email_constraint", "23514", "users_email_key"),
        ]
        for case_id, label, sqlstate, constraint in cases:
            with self.subTest(case=label):
                prefix = self._prefix(f"flt_{case_id}")
                marker = f"void_secret_sql_{label}_{self.run_uid}"

                # Register path
                reg_user = f"{prefix}_reg"
                reg_email = f"{prefix}_reg@example.com"
                with self.pg.fault_trigger(
                    event="INSERT",
                    case_id=case_id * 10 + 1,
                    match_prefix=prefix,
                    sqlstate=sqlstate,
                    constraint=constraint,
                    detail_marker=marker,
                ):
                    reg_res = self.client.register(reg_user, reg_email, "password123")
                st, _, raw = reg_res
                self.assertGreaterEqual(
                    st, 500, f"register {label}: {_safe_response_summary(reg_res)}"
                )
                self.assertNotEqual(st, 409)
                self.assertEqual(self.pg.count_users_by_username(reg_user), 0)
                self.assertNotIn(marker, raw)
                self._assert_no_sql_diagnostics(raw)

                # Update path
                upd_user = f"{prefix}_upd"
                upd_email = f"{prefix}_upd@example.com"
                seed_res = self.client.register(upd_user, upd_email, "password123")
                self.assertEqual(seed_res[0], 201, _safe_response_summary(seed_res))
                token = seed_res[1]["user"]["token"]
                with self.pg.fault_trigger(
                    event="UPDATE",
                    case_id=case_id * 10 + 2,
                    match_prefix=prefix,
                    sqlstate=sqlstate,
                    constraint=constraint,
                    detail_marker=marker,
                ):
                    upd_res = self.client.update_user(
                        token, {"username": f"{prefix}_upd_next", "bio": "should-not-stick"}
                    )
                st, _, raw = upd_res
                self.assertGreaterEqual(
                    st, 500, f"update {label}: {_safe_response_summary(upd_res)}"
                )
                self.assertNotEqual(st, 409)
                self.assertEqual(
                    self.pg.user_row_by_email(upd_email),
                    {
                        "username": upd_user,
                        "email": upd_email,
                        "bio": "<NULL>",
                        "image": "<NULL>",
                    },
                )
                self.assertNotIn(marker, raw)
                self._assert_no_sql_diagnostics(raw)

    def test_07_distinct_concurrent_writes_and_sequential_conflict_ordering_preserved(
        self,
    ) -> None:
        prefix = self._prefix("ok")
        u1, e1 = f"{prefix}_d1", f"{prefix}_d1@example.com"
        u2, e2 = f"{prefix}_d2", f"{prefix}_d2@example.com"

        with (
            self.pg.write_barrier(
                event="INSERT", case_id=5, match_prefix=prefix
            ) as barrier,
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            fut_1 = pool.submit(self.client.register, u1, e1, "password123")
            fut_2 = pool.submit(self.client.register, u2, e2, "password123")
            barrier.wait_for_waiters(2)
            barrier.release()
            reg1 = fut_1.result(timeout=20)
            reg2 = fut_2.result(timeout=20)
        self.assertEqual(
            (reg1[0], reg2[0]),
            (201, 201),
            f"distinct registers failed: {_safe_response_summary(reg1)} / {_safe_response_summary(reg2)}",
        )

        tok1, tok2 = reg1[1]["user"]["token"], reg2[1]["user"]["token"]
        with (
            self.pg.write_barrier(
                event="UPDATE", case_id=6, match_prefix=prefix
            ) as barrier,
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            fut_1 = pool.submit(
                self.client.update_user, tok1, {"username": f"{prefix}_d1_next"}
            )
            fut_2 = pool.submit(
                self.client.update_user, tok2, {"username": f"{prefix}_d2_next"}
            )
            barrier.wait_for_waiters(2)
            barrier.release()
            upd1 = fut_1.result(timeout=20)
            upd2 = fut_2.result(timeout=20)
        self.assertEqual(
            (upd1[0], upd2[0]),
            (200, 200),
            f"distinct updates failed: {_safe_response_summary(upd1)} / {_safe_response_summary(upd2)}",
        )

        # Sequential conflict still reports both username and email when both are taken,
        # and validation (422) still runs before conflict checks.
        dup_res = self.client.register(f"{prefix}_d1_next", e1, "password123")
        self.assertEqual(dup_res[0], 409, _safe_response_summary(dup_res))
        self.assertEqual(dup_res[1]["errors"]["username"], ["has already been taken"])
        self.assertEqual(dup_res[1]["errors"]["email"], ["has already been taken"])

        inv_res = self.client.register(f"{prefix}_d1_next", e1, "short")
        self.assertEqual(inv_res[0], 422, _safe_response_summary(inv_res))
        self.assertIn("password", inv_res[1]["errors"])


if __name__ == "__main__":
    unittest.main()
