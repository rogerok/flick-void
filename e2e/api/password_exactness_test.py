"""First-party HTTP/PostgreSQL regression tests for exact password preservation (#43).

Run against a live Conduit server backed by PostgreSQL with server stdout/stderr
captured to SERVER_LOG_FILE:
  BASE_URL=http://127.0.0.1:8037 \
  PG_CONTAINER=void-conduit-api-db \
  SERVER_LOG_FILE=/tmp/conduit-server.log \
  python3 -m unittest discover -s e2e/api -p '*_test.py' -v
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import subprocess
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if not value:
        raise RuntimeError(f"required environment variable {name} is not set")
    return value


def _b64url_nopad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _pbkdf2_sha256_hash(password: str, iterations: int = 600_000) -> str:
    """Produce a hash matching Flick's `Crypto.hash_password` format."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
        dklen=32,
    )
    return f"$pbkdf2-sha256$i={iterations}${_b64url_nopad(salt)}${_b64url_nopad(dk)}"


class ConduitApiClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.observed_bodies: list[str] = []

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
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                self.observed_bodies.append(raw)
                return resp.status, json.loads(raw) if raw else {}, raw
        except urllib.error.HTTPError as err:
            with err:
                raw = err.read().decode("utf-8")
            self.observed_bodies.append(raw)
            body = json.loads(raw) if raw else {}
            return err.code, body, raw

    def register(
        self, username: str, email: str, password: Any
    ) -> tuple[int, dict[str, Any], str]:
        return self.request(
            "POST",
            "/api/users",
            {"user": {"username": username, "email": email, "password": password}},
        )

    def login(self, email: str, password: Any) -> tuple[int, dict[str, Any], str]:
        return self.request(
            "POST",
            "/api/users/login",
            {"user": {"email": email, "password": password}},
        )

    def update_user(
        self, token: str, user_fields: dict[str, Any]
    ) -> tuple[int, dict[str, Any], str]:
        return self.request("PUT", "/api/user", {"user": user_fields}, token=token)


class PostgresHelper:
    def __init__(self, container: str) -> None:
        self.container = container

    def _psql(self, sql: str, variables: dict[str, str] | None = None) -> str:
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
        proc = subprocess.run(
            cmd,
            input=sql + "\n",
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def password_hash_by_email(self, email: str) -> str:
        return self._psql(
            "SELECT password_hash FROM users WHERE email = :'email';",
            {"email": email},
        )

    def all_password_hashes(self) -> list[str]:
        out = self._psql("SELECT password_hash FROM users;")
        return [line for line in out.splitlines() if line]

    def insert_legacy_user(
        self, username: str, email: str, password_hash: str
    ) -> None:
        self._psql(
            (
                "INSERT INTO users (username, email, password_hash) "
                "VALUES (:'username', :'email', :'password_hash');"
            ),
            {
                "username": username,
                "email": email,
                "password_hash": password_hash,
            },
        )


class ExactPasswordRegressionTest(unittest.TestCase):
    client: ConduitApiClient
    pg: PostgresHelper
    server_log_path: Path
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitApiClient(_env("BASE_URL"))
        cls.pg = PostgresHelper(_env("PG_CONTAINER"))
        cls.server_log_path = Path(_env("SERVER_LOG_FILE"))
        cls.run_uid = secrets.token_hex(4)

    def _account(self, tag: str) -> tuple[str, str]:
        username = f"pw43_{tag}_{self.run_uid}"
        return username, f"{username}@example.com"

    def _assert_invalid_credentials(
        self, status: int, body: dict[str, Any], raw: str, baseline_raw: str | None = None
    ) -> None:
        self.assertEqual(status, 401, f"expected 401, got {status}: {raw}")
        self.assertEqual(body, {"errors": {"credentials": ["invalid"]}})
        if baseline_raw is not None:
            self.assertEqual(raw, baseline_raw)

    def test_01_register_and_login_preserve_leading_and_trailing_spaces(self) -> None:
        username, email = self._account("exact")
        exact = " abcdefgh "

        status, body, raw = self.client.register(username, email, exact)
        self.assertEqual(status, 201, f"register failed: {status} {raw}")
        self.assertEqual(body["user"]["username"], username)
        self.assertEqual(body["user"]["email"], email)
        self.assertNotIn("password", body["user"])

        # Exact password logs in.
        status, _, raw = self.client.login(email, exact)
        self.assertEqual(status, 200, f"exact login failed: {status} {raw}")

        # Unknown account defines the canonical anti-enumeration 401 response.
        unknown_status, unknown_body, unknown_raw = self.client.login(
            f"unknown_{self.run_uid}@example.com", exact
        )
        self._assert_invalid_credentials(unknown_status, unknown_body, unknown_raw)

        # Left-trimmed, right-trimmed, and fully trimmed variants all fail identically.
        for label, variant in [
            ("left-trimmed", "abcdefgh "),
            ("right-trimmed", " abcdefgh"),
            ("fully-trimmed", "abcdefgh"),
        ]:
            with self.subTest(variant=label):
                st, b, r = self.client.login(email, variant)
                self._assert_invalid_credentials(st, b, r, baseline_raw=unknown_raw)

    def test_02_change_password_and_omitted_password_keeps_hash(self) -> None:
        username, email = self._account("change")
        initial = " abcdefgh "
        updated = "  newpass9  "

        status, body, raw = self.client.register(username, email, initial)
        self.assertEqual(status, 201, f"register failed: {status} {raw}")
        token = body["user"]["token"]
        hash_before = self.pg.password_hash_by_email(email)
        self.assertTrue(hash_before.startswith("$pbkdf2-sha256$"))

        # Updating another field while omitting password leaves password_hash unchanged.
        status, _, raw = self.client.update_user(token, {"bio": "keep hash"})
        self.assertEqual(status, 200, f"bio update failed: {status} {raw}")
        hash_after_bio = self.pg.password_hash_by_email(email)
        self.assertEqual(hash_after_bio, hash_before)
        st, _, _ = self.client.login(email, initial)
        self.assertEqual(st, 200)

        # Changing password replaces the hash; only the new exact password works.
        status, _, raw = self.client.update_user(token, {"password": updated})
        self.assertEqual(status, 200, f"password change failed: {status} {raw}")
        hash_after_change = self.pg.password_hash_by_email(email)
        self.assertTrue(hash_after_change.startswith("$pbkdf2-sha256$"))
        self.assertNotEqual(hash_after_change, hash_before)

        st, _, raw = self.client.login(email, updated)
        self.assertEqual(st, 200, f"new exact password login failed: {st} {raw}")

        for label, rejected in [
            ("previous-exact", initial),
            ("left-trimmed-new", "newpass9  "),
            ("right-trimmed-new", "  newpass9"),
            ("fully-trimmed-new", "newpass9"),
        ]:
            with self.subTest(variant=label):
                st, b, r = self.client.login(email, rejected)
                self._assert_invalid_credentials(st, b, r)

    def test_03_empty_whitespace_only_and_explicit_null_rejected_422(self) -> None:
        username, email = self._account("blank")
        exact = " keepme99 "
        status, body, raw = self.client.register(username, email, exact)
        self.assertEqual(status, 201, f"register failed: {status} {raw}")
        token = body["user"]["token"]
        hash_before = self.pg.password_hash_by_email(email)

        for label, bad in [
            ("empty", ""),
            ("spaces", "   "),
            ("8-spaces", "        "),
            ("tabs-and-newlines", "\t \n \r"),
        ]:
            with self.subTest(endpoint="register", value=label):
                u, e = self._account(f"blank_reg_{label}")
                st, b, r = self.client.register(u, e, bad)
                self.assertEqual(st, 422, f"expected 422, got {st}: {r}")
                self.assertEqual(b["errors"]["password"][0], "can't be blank")

            with self.subTest(endpoint="login", value=label):
                st, b, r = self.client.login(email, bad)
                self.assertEqual(st, 422, f"expected 422, got {st}: {r}")
                self.assertEqual(b["errors"]["password"][0], "can't be blank")

            with self.subTest(endpoint="change", value=label):
                st, b, r = self.client.update_user(token, {"password": bad})
                self.assertEqual(st, 422, f"expected 422, got {st}: {r}")
                self.assertEqual(b["errors"]["password"][0], "can't be blank")

        # Explicit JSON null on change -> 422 and hash remains untouched.
        st, b, r = self.client.update_user(token, {"password": None})
        self.assertEqual(st, 422, f"expected 422 for null password, got {st}: {r}")
        self.assertEqual(b["errors"]["password"][0], "can't be blank")
        self.assertEqual(self.pg.password_hash_by_email(email), hash_before)
        st, _, _ = self.client.login(email, exact)
        self.assertEqual(st, 200)

    def test_04_length_boundaries_7_8_64_including_edge_spaces(self) -> None:
        # 7 characters (plain and with edge space) -> 422 on register.
        for label, short_pw in [("7-plain", "1234567"), ("7-edge-space", " 123456")]:
            with self.subTest(endpoint="register", case=label):
                u, e = self._account(f"len_{label}")
                st, b, r = self.client.register(u, e, short_pw)
                self.assertEqual(st, 422, f"expected 422, got {st}: {r}")
                self.assertEqual(
                    b["errors"]["password"][0],
                    "is too short (minimum is 8 characters)",
                )

        # 8 characters with leading edge space (trimmed length 7) -> 201 on register.
        u8_lead, e8_lead = self._account("len8_lead")
        pw8_lead = " abcdefg"
        st, b, r = self.client.register(u8_lead, e8_lead, pw8_lead)
        self.assertEqual(st, 201, f"8-char edge-space register failed: {st} {r}")
        token = b["user"]["token"]
        st, _, _ = self.client.login(e8_lead, pw8_lead)
        self.assertEqual(st, 200)
        # Trimmed 7-char login must NOT return 422; it returns 401 invalid credentials.
        st, b_err, r_err = self.client.login(e8_lead, "abcdefg")
        self._assert_invalid_credentials(st, b_err, r_err)

        # 8 characters with trailing edge space -> 201 on register.
        u8_trail, e8_trail = self._account("len8_trail")
        pw8_trail = "abcdefg "
        st, _, r = self.client.register(u8_trail, e8_trail, pw8_trail)
        self.assertEqual(st, 201, f"8-char trailing-space register failed: {st} {r}")
        st, _, _ = self.client.login(e8_trail, pw8_trail)
        self.assertEqual(st, 200)
        st, b_err, r_err = self.client.login(e8_trail, "abcdefg")
        self._assert_invalid_credentials(st, b_err, r_err)

        # 64 characters with leading and trailing spaces -> 201 on register.
        u64, e64 = self._account("len64")
        pw64 = " " + ("b" * 62) + " "
        self.assertEqual(len(pw64), 64)
        st, _, r = self.client.register(u64, e64, pw64)
        self.assertEqual(st, 201, f"64-char register failed: {st} {r}")
        st, _, _ = self.client.login(e64, pw64)
        self.assertEqual(st, 200)
        st, b_err, r_err = self.client.login(e64, "b" * 62)
        self._assert_invalid_credentials(st, b_err, r_err)

        # Change boundaries: 7 -> 422, 8 with edge space -> 200, 64 with edge spaces -> 200.
        st, b, r = self.client.update_user(token, {"password": " 123456"})
        self.assertEqual(st, 422, f"expected 422 for 7-char change, got {st}: {r}")
        self.assertEqual(
            b["errors"]["password"][0],
            "is too short (minimum is 8 characters)",
        )

        pw8_change = " 7654321"
        st, _, r = self.client.update_user(token, {"password": pw8_change})
        self.assertEqual(st, 200, f"8-char edge-space change failed: {st} {r}")
        st, _, _ = self.client.login(e8_lead, pw8_change)
        self.assertEqual(st, 200)
        st, b_err, r_err = self.client.login(e8_lead, "7654321")
        self._assert_invalid_credentials(st, b_err, r_err)

        pw64_change = " " + ("q" * 62) + " "
        self.assertEqual(len(pw64_change), 64)
        st, _, r = self.client.update_user(token, {"password": pw64_change})
        self.assertEqual(st, 200, f"64-char change failed: {st} {r}")
        st, _, _ = self.client.login(e8_lead, pw64_change)
        self.assertEqual(st, 200)
        st, b_err, r_err = self.client.login(e8_lead, "q" * 62)
        self._assert_invalid_credentials(st, b_err, r_err)

    def test_05_email_and_username_normalization_preserved(self) -> None:
        username, email = self._account("norm")
        pw = " exactpw1 "

        st, b, r = self.client.register(f"  {username}  ", f"  {email}  ", pw)
        self.assertEqual(st, 201, f"register failed: {st} {r}")
        self.assertEqual(b["user"]["username"], username)
        self.assertEqual(b["user"]["email"], email)
        token = b["user"]["token"]

        st, _, r = self.client.login(f"  {email}  ", pw)
        self.assertEqual(st, 200, f"trimmed-email login failed: {st} {r}")
        st, b_err, r_err = self.client.login(f"  {email}  ", "exactpw1")
        self._assert_invalid_credentials(st, b_err, r_err)

        new_username = f"{username}_2"
        new_email = f"{new_username}@example.com"
        st, b, r = self.client.update_user(
            token, {"username": f"  {new_username}  ", "email": f"  {new_email}  "}
        )
        self.assertEqual(st, 200, f"update failed: {st} {r}")
        self.assertEqual(b["user"]["username"], new_username)
        self.assertEqual(b["user"]["email"], new_email)

        st, _, _ = self.client.login(new_email, pw)
        self.assertEqual(st, 200)

    def test_06_old_hash_accepts_original_effective_input_only(self) -> None:
        # Simulate pre-fix hashes where leading/trailing spaces were discarded before hashing.
        for tag, effective in [("legacy8", "legacy88"), ("legacy6", "oldpw6")]:
            with self.subTest(legacy=tag):
                username, email = self._account(tag)
                self.pg.insert_legacy_user(
                    username, email, _pbkdf2_sha256_hash(effective)
                )

                # Previously stored effective input still succeeds (even when < 8 chars on login).
                st, _, r = self.client.login(email, effective)
                self.assertEqual(st, 200, f"legacy effective login failed: {st} {r}")

                # Padded variants must be rejected with identical 401 invalid credentials.
                for padded in [f" {effective} ", f" {effective}", f"{effective} "]:
                    st, b, r = self.client.login(email, padded)
                    self._assert_invalid_credentials(st, b, r)

    def test_07_secret_markers_never_leak_to_responses_db_or_logs(self) -> None:
        markers = [
            " void-secret-reg-43 ",
            " void-secret-upd-43 ",
            " void-secret-bad-43 ",
            " void-secret-409-43 ",
            " void-secret-422email-43 ",
            " s43mk ",  # 7-char marker for 422 too-short path
        ]
        u, e = self._account("secret")

        # 422 sibling-field error while password holds a valid marker
        st, _, _ = self.client.register(u, "not-an-email", markers[4])
        self.assertEqual(st, 422)

        # 201 register
        st, b, r = self.client.register(u, e, markers[0])
        self.assertEqual(st, 201, f"register failed: {st} {r}")
        token = b["user"]["token"]

        # 409 duplicate register
        st, _, _ = self.client.register(u, e, markers[3])
        self.assertEqual(st, 409)

        # 401 bad login
        st, _, _ = self.client.login(e, markers[2])
        self.assertEqual(st, 401)

        # 422 short password on change
        st, _, _ = self.client.update_user(token, {"password": markers[5]})
        self.assertEqual(st, 422)

        # 200 password change
        st, _, r = self.client.update_user(token, {"password": markers[1]})
        self.assertEqual(st, 200, f"change failed: {st} {r}")

        # 200 login with updated marker
        st, _, r = self.client.login(e, markers[1])
        self.assertEqual(st, 200, f"login with updated marker failed: {st} {r}")

        needles = {m for m in markers} | {m.strip() for m in markers}
        server_logs = self.server_log_path.read_text(encoding="utf-8", errors="replace")
        db_hashes = "\n".join(self.pg.all_password_hashes())
        responses = "\n".join(self.client.observed_bodies)

        for needle in needles:
            self.assertNotIn(needle, responses, f"secret marker leaked in HTTP response: {needle!r}")
            self.assertNotIn(needle, db_hashes, f"secret marker leaked in users.password_hash: {needle!r}")
            self.assertNotIn(needle, server_logs, f"secret marker leaked in server logs: {needle!r}")


if __name__ == "__main__":
    unittest.main()
