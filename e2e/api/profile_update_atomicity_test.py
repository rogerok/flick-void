"""First-party HTTP regression tests for mixed profile update atomicity on 422 (#180).

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  python3 -m unittest discover -s e2e/api -p 'profile_update_atomicity_test.py' -v
"""

from __future__ import annotations

import json
import os
import secrets
import unittest
import urllib.error
import urllib.request
from typing import Any

ApiResponse = tuple[int, dict[str, Any], str]


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if not value:
        raise RuntimeError(f"required environment variable {name} is not set")
    return value


def _try_json(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _safe_response_summary(res: ApiResponse) -> str:
    """Format an HTTP response for assertions without leaking tokens or passwords."""
    status, body, _ = res
    user = body.get("user")
    user_summary = None
    if isinstance(user, dict):
        user_summary = {
            "username": user.get("username"),
            "email": user.get("email"),
            "bio": user.get("bio"),
            "image": user.get("image"),
        }
    return f"status={status} errors={body.get('errors')!r} user={user_summary!r}"


class ConduitProfileClient:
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
                return resp.status, _try_json(raw), raw
        except urllib.error.HTTPError as err:
            with err:
                raw = err.read().decode("utf-8")
            return err.code, _try_json(raw), raw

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

    def update_user(
        self, token: str, user_fields: dict[str, Any]
    ) -> ApiResponse:
        return self.request("PUT", "/api/user", {"user": user_fields}, token=token)

    def get_profile(self, username: str, token: str | None = None) -> ApiResponse:
        return self.request("GET", f"/api/profiles/{username}", token=token)


class ProfileUpdateAtomicityTest(unittest.TestCase):
    client: ConduitProfileClient
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitProfileClient(_env("BASE_URL"))
        cls.run_uid = secrets.token_hex(4)

    def _seed_nonempty_account(
        self, tag: str
    ) -> tuple[str, str, str, str, str, str]:
        username = f"p180_{tag}_{self.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-180-{tag}-{self.run_uid}"
        orig_bio = f"initial bio for {tag}"
        orig_image = f"https://example.com/{username}/avatar.png"

        reg = self.client.register(username, email, password)
        self.assertEqual(reg[0], 201, f"register failed: {_safe_response_summary(reg)}")
        token = reg[1]["user"]["token"]
        self.assertIsInstance(token, str)
        self.assertTrue(token)

        seed = self.client.update_user(
            token,
            {"bio": orig_bio, "image": orig_image},
        )
        self.assertEqual(seed[0], 200, f"seed profile failed: {_safe_response_summary(seed)}")

        self._assert_persisted_profile(
            token=token,
            username=username,
            email=email,
            bio=orig_bio,
            image=orig_image,
        )
        return username, email, password, orig_bio, orig_image, token

    def _assert_persisted_profile(
        self,
        *,
        token: str,
        username: str,
        email: str,
        bio: str | None,
        image: str | None,
    ) -> None:
        me = self.client.current_user(token)
        self.assertEqual(me[0], 200, f"GET /api/user failed: {_safe_response_summary(me)}")
        user = me[1]["user"]
        self.assertEqual(user["username"], username)
        self.assertEqual(user["email"], email)
        self.assertEqual(user["bio"], bio)
        self.assertEqual(user["image"], image)

        prof = self.client.get_profile(username)
        self.assertEqual(
            prof[0], 200, f"GET /api/profiles/{username} failed: {_safe_response_summary(prof)}"
        )
        profile = prof[1]["profile"]
        self.assertEqual(profile["username"], username)
        self.assertEqual(profile["bio"], bio)
        self.assertEqual(profile["image"], image)

    def test_mixed_valid_bio_and_invalid_identity_fields_leaves_profile_unchanged(
        self,
    ) -> None:
        username, email, password, orig_bio, orig_image, token = (
            self._seed_nonempty_account("mixed_bio")
        )

        # Valid new bio and image alongside blank username and malformed email -> 422.
        rejected = self.client.update_user(
            token,
            {
                "bio": "should not persist on 422",
                "image": "https://example.com/rejected-avatar.png",
                "username": "   ",
                "email": "not-an-email",
            },
        )
        self.assertEqual(
            rejected[0], 422, f"expected 422: {_safe_response_summary(rejected)}"
        )
        self.assertEqual(
            rejected[1].get("errors"),
            {
                "username": ["can't be blank"],
                "email": ["is invalid"],
            },
            f"unexpected 422 errors: {_safe_response_summary(rejected)}",
        )
        self.assertNotIn("user", rejected[1])

        # Independent reads confirm zero partial edits were applied.
        self._assert_persisted_profile(
            token=token,
            username=username,
            email=email,
            bio=orig_bio,
            image=orig_image,
        )
        login_res = self.client.login(email, password)
        self.assertEqual(
            login_res[0], 200, f"login after 422 failed: {_safe_response_summary(login_res)}"
        )

        # Positive control on the same account: a valid edit alone DOES persist.
        updated_bio = "persisted bio after control edit"
        updated_image = f"https://example.com/{username}/updated.png"
        ok = self.client.update_user(
            token,
            {"bio": updated_bio, "image": updated_image},
        )
        self.assertEqual(ok[0], 200, f"valid control edit failed: {_safe_response_summary(ok)}")
        self._assert_persisted_profile(
            token=token,
            username=username,
            email=email,
            bio=updated_bio,
            image=updated_image,
        )

    def test_mixed_explicit_clears_and_invalid_fields_leaves_profile_unchanged(
        self,
    ) -> None:
        username, email, password, orig_bio, orig_image, token = (
            self._seed_nonempty_account("mixed_clear")
        )

        # Explicit null bio clear and empty-string image clear alongside blank username
        # and malformed email -> 422 with zero applied clears.
        rejected_clear = self.client.update_user(
            token,
            {
                "bio": None,
                "image": "",
                "username": "",
                "email": "bad@nodot",
            },
        )
        self.assertEqual(
            rejected_clear[0],
            422,
            f"expected 422 on explicit clear mix: {_safe_response_summary(rejected_clear)}",
        )
        self.assertEqual(
            rejected_clear[1].get("errors"),
            {
                "username": ["can't be blank"],
                "email": ["is invalid"],
            },
            f"unexpected 422 errors: {_safe_response_summary(rejected_clear)}",
        )
        self.assertNotIn("user", rejected_clear[1])

        self._assert_persisted_profile(
            token=token,
            username=username,
            email=email,
            bio=orig_bio,
            image=orig_image,
        )

        # Also check valid new bio + explicit null image clear + invalid identity fields -> 422.
        rejected_combo = self.client.update_user(
            token,
            {
                "bio": "valid bio paired with null image",
                "image": None,
                "username": "  \t  ",
                "email": "missing-at-sign.example.com",
            },
        )
        self.assertEqual(
            rejected_combo[0],
            422,
            f"expected 422 on combo mix: {_safe_response_summary(rejected_combo)}",
        )
        self.assertEqual(
            rejected_combo[1].get("errors"),
            {
                "username": ["can't be blank"],
                "email": ["is invalid"],
            },
            f"unexpected 422 errors: {_safe_response_summary(rejected_combo)}",
        )

        self._assert_persisted_profile(
            token=token,
            username=username,
            email=email,
            bio=orig_bio,
            image=orig_image,
        )
        login_res = self.client.login(email, password)
        self.assertEqual(
            login_res[0], 200, f"login after 422 failed: {_safe_response_summary(login_res)}"
        )

        # Positive control on the same account: valid bio update + explicit clear persist.
        control_bio = "persisted bio while image cleared"
        ok = self.client.update_user(
            token,
            {"bio": control_bio, "image": None},
        )
        self.assertEqual(
            ok[0], 200, f"valid clear control failed: {_safe_response_summary(ok)}"
        )
        self._assert_persisted_profile(
            token=token,
            username=username,
            email=email,
            bio=control_bio,
            image=None,
        )


if __name__ == "__main__":
    unittest.main()
