"""First-party HTTP/PostgreSQL regression tests for single-query profile reads (#241).

Verifies:
1. Exact profile fields (`username`, `bio`, `image`, `following`) across two distinct
   signed-in readers, reverse follow, self-profile (with and without self-follow),
   no link, guest, `404` missing target, and `401` invalid credentials.
2. Coordinated PostgreSQL transactions mutating BOTH `users.bio` and `follows`
   (both insert and delete) while concurrent signed-in `GET /api/profiles/:username`
   requests execute: every HTTP 200 response observes either the complete before-state
   or the complete after-state, never a mixed `(old_bio, new_following)` or
   `(new_bio, old_following)` snapshot.

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  PG_CONTAINER=void-conduit-api-reg-db \
  python3 -m unittest discover -s e2e/api -p 'profile_read_snapshot_test.py' -v
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import secrets
import subprocess
import threading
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
    """Format an HTTP response for assertions without leaking tokens or credentials."""
    status, body, _ = res
    profile = body.get("profile")
    profile_summary = None
    if isinstance(profile, dict):
        profile_summary = {
            "username": profile.get("username"),
            "bio": profile.get("bio"),
            "image": profile.get("image"),
            "following": profile.get("following"),
        }
    return f"status={status} errors={body.get('errors')!r} profile={profile_summary!r}"


class ConduitProfileReadClient:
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

    def update_user(self, token: str, user_fields: dict[str, Any]) -> ApiResponse:
        return self.request("PUT", "/api/user", {"user": user_fields}, token=token)

    def get_profile(self, username: str, token: str | None = None) -> ApiResponse:
        return self.request("GET", f"/api/profiles/{username}", token=token)

    def follow(self, token: str, username: str) -> ApiResponse:
        return self.request("POST", f"/api/profiles/{username}/follow", token=token)

    def unfollow(self, token: str, username: str) -> ApiResponse:
        return self.request("DELETE", f"/api/profiles/{username}/follow", token=token)


class PostgresProfileHelper:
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

    def user_id(self, username: str) -> int:
        out = self.psql(
            "SELECT id FROM users WHERE username = :'username';",
            {"username": username},
        )
        if not out:
            raise RuntimeError(f"user {username!r} not found in PostgreSQL")
        return int(out)

    def delete_user(self, username: str) -> None:
        self.psql(
            "DELETE FROM users WHERE username = :'username';",
            {"username": username},
        )

    def set_bio_and_follow_edge(
        self,
        *,
        target_id: int,
        follower_id: int,
        bio: str,
        following: bool,
    ) -> None:
        if following:
            edge_sql = (
                "INSERT INTO follows (follower_id, followed_id) "
                "VALUES (:'follower_id'::bigint, :'target_id'::bigint) "
                "ON CONFLICT (follower_id, followed_id) DO NOTHING;"
            )
        else:
            edge_sql = (
                "DELETE FROM follows "
                "WHERE follower_id = :'follower_id'::bigint "
                "AND followed_id = :'target_id'::bigint;"
            )
        self.psql(
            f"""
            BEGIN;
            UPDATE users SET bio = :'bio' WHERE id = :'target_id'::bigint;
            {edge_sql}
            COMMIT;
            """,
            {
                "bio": bio,
                "target_id": str(target_id),
                "follower_id": str(follower_id),
            },
        )

    def commit_bio_and_insert_follow(
        self,
        *,
        target_id: int,
        follower_id: int,
        new_bio: str,
    ) -> None:
        self.psql(
            """
            BEGIN;
            UPDATE users SET bio = :'bio' WHERE id = :'target_id'::bigint;
            INSERT INTO follows (follower_id, followed_id)
            VALUES (:'follower_id'::bigint, :'target_id'::bigint);
            COMMIT;
            """,
            {
                "bio": new_bio,
                "target_id": str(target_id),
                "follower_id": str(follower_id),
            },
        )

    def commit_bio_and_delete_follow(
        self,
        *,
        target_id: int,
        follower_id: int,
        new_bio: str,
    ) -> None:
        self.psql(
            """
            BEGIN;
            UPDATE users SET bio = :'bio' WHERE id = :'target_id'::bigint;
            DELETE FROM follows
            WHERE follower_id = :'follower_id'::bigint
              AND followed_id = :'target_id'::bigint;
            COMMIT;
            """,
            {
                "bio": new_bio,
                "target_id": str(target_id),
                "follower_id": str(follower_id),
            },
        )


class ProfileReadSnapshotTest(unittest.TestCase):
    client: ConduitProfileReadClient
    pg: PostgresProfileHelper
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitProfileReadClient(_env("BASE_URL"))
        cls.pg = PostgresProfileHelper(_env("PG_CONTAINER"))
        cls.run_uid = secrets.token_hex(4)

    def _register(
        self,
        label: str,
        *,
        bio: str | None = None,
        image: str | None = None,
    ) -> tuple[str, str]:
        username = f"p241_{label}_{self.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-241-{label}-{self.run_uid}"
        res = self.client.register(username, email, password)
        self.assertEqual(res[0], 201, f"register failed: {_safe_response_summary(res)}")
        token = res[1]["user"]["token"]
        self.assertIsInstance(token, str)
        self.assertTrue(token)
        if bio is not None or image is not None:
            patch: dict[str, Any] = {}
            if bio is not None:
                patch["bio"] = bio
            if image is not None:
                patch["image"] = image
            upd = self.client.update_user(token, patch)
            self.assertEqual(upd[0], 200, f"seed profile failed: {_safe_response_summary(upd)}")
        return username, token

    def _assert_profile_exact(
        self,
        res: ApiResponse,
        *,
        username: str,
        bio: str | None,
        image: str | None,
        following: bool,
    ) -> None:
        self.assertEqual(res[0], 200, f"expected 200: {_safe_response_summary(res)}")
        self.assertEqual(
            res[1],
            {
                "profile": {
                    "username": username,
                    "bio": bio,
                    "image": image,
                    "following": following,
                }
            },
            f"profile mismatch: {_safe_response_summary(res)}",
        )
        self.assertNotIn("email", res[1]["profile"])
        self.assertNotIn("password_hash", res[1]["profile"])

    def test_profile_read_exact_fields_across_readers_links_guest_404_and_401(
        self,
    ) -> None:
        target_bio = f"target bio {self.run_uid}"
        target_image = f"https://example.com/p241/{self.run_uid}/target.png"
        target, target_tok = self._register("target", bio=target_bio, image=target_image)
        minimal, _minimal_tok = self._register("minimal")
        follower, follower_tok = self._register("follower")
        reverse_only, reverse_tok = self._register(
            "reverse",
            bio=f"reverse bio {self.run_uid}",
            image=f"https://example.com/p241/{self.run_uid}/reverse.png",
        )
        stranger, stranger_tok = self._register("stranger")
        revoked, revoked_tok = self._register("revoked")

        # follower -> target (directed edge)
        f_res = self.client.follow(follower_tok, target)
        self._assert_profile_exact(
            f_res,
            username=target,
            bio=target_bio,
            image=target_image,
            following=True,
        )

        # target -> reverse_only (reverse direction only; reverse_only does NOT follow target)
        rev_follow = self.client.follow(target_tok, reverse_only)
        self._assert_profile_exact(
            rev_follow,
            username=reverse_only,
            bio=f"reverse bio {self.run_uid}",
            image=f"https://example.com/p241/{self.run_uid}/reverse.png",
            following=True,
        )

        # 1. Two distinct signed-in readers observe distinct following flags on the same target.
        self._assert_profile_exact(
            self.client.get_profile(target, token=follower_tok),
            username=target,
            bio=target_bio,
            image=target_image,
            following=True,
        )
        self._assert_profile_exact(
            self.client.get_profile(target, token=stranger_tok),
            username=target,
            bio=target_bio,
            image=target_image,
            following=False,
        )

        # 2. Reverse follow: target follows reverse_only, so reverse_only sees following=False.
        self._assert_profile_exact(
            self.client.get_profile(target, token=reverse_tok),
            username=target,
            bio=target_bio,
            image=target_image,
            following=False,
        )
        # Positive check that the reverse edge itself is visible from target's perspective.
        self._assert_profile_exact(
            self.client.get_profile(reverse_only, token=target_tok),
            username=reverse_only,
            bio=f"reverse bio {self.run_uid}",
            image=f"https://example.com/p241/{self.run_uid}/reverse.png",
            following=True,
        )

        # 3. Self-profile: without self-follow -> False; with self-follow -> True; after unfollow -> False.
        self._assert_profile_exact(
            self.client.get_profile(target, token=target_tok),
            username=target,
            bio=target_bio,
            image=target_image,
            following=False,
        )
        self._assert_profile_exact(
            self.client.follow(target_tok, target),
            username=target,
            bio=target_bio,
            image=target_image,
            following=True,
        )
        self._assert_profile_exact(
            self.client.get_profile(target, token=target_tok),
            username=target,
            bio=target_bio,
            image=target_image,
            following=True,
        )
        self._assert_profile_exact(
            self.client.unfollow(target_tok, target),
            username=target,
            bio=target_bio,
            image=target_image,
            following=False,
        )
        self._assert_profile_exact(
            self.client.get_profile(target, token=target_tok),
            username=target,
            bio=target_bio,
            image=target_image,
            following=False,
        )

        # 4. Guest reads target and null-field minimal account -> following=False.
        self._assert_profile_exact(
            self.client.get_profile(target),
            username=target,
            bio=target_bio,
            image=target_image,
            following=False,
        )
        self._assert_profile_exact(
            self.client.get_profile(minimal),
            username=minimal,
            bio=None,
            image=None,
            following=False,
        )
        self._assert_profile_exact(
            self.client.get_profile(minimal, token=follower_tok),
            username=minimal,
            bio=None,
            image=None,
            following=False,
        )

        # 5. Missing target -> 404 for both guest and signed-in viewers.
        missing = f"p241_missing_{self.run_uid}"
        for viewer_tok in (None, follower_tok):
            res_404 = self.client.get_profile(missing, token=viewer_tok)
            self.assertEqual(
                res_404[0], 404, f"expected 404: {_safe_response_summary(res_404)}"
            )
            self.assertEqual(
                res_404[1],
                {"errors": {"profile": ["not found"]}},
                f"unexpected 404 body: {_safe_response_summary(res_404)}",
            )

        # 6. Invalid credentials -> 401 (malformed, tampered JWT, and deleted-user JWT).
        self.pg.delete_user(revoked)
        header, payload, signature = follower_tok.split(".")
        mid = len(signature) // 2
        flipped = "A" if signature[mid] != "A" else "B"
        tampered_tok = f"{header}.{payload}.{signature[:mid]}{flipped}{signature[mid + 1:]}"
        for bad_token in ("not-a-valid-jwt", tampered_tok, revoked_tok):
            res_401 = self.client.get_profile(target, token=bad_token)
            self.assertEqual(
                res_401[0], 401, f"expected 401: {_safe_response_summary(res_401)}"
            )
            self.assertEqual(
                res_401[1],
                {"errors": {"token": ["is invalid"]}},
                f"unexpected 401 body: {_safe_response_summary(res_401)}",
            )

    def _run_coordinated_transition_rounds(
        self,
        *,
        label: str,
        start_following: bool,
        rounds: int = 6,
        reader_count: int = 6,
    ) -> None:
        target_image = f"https://example.com/p241/{self.run_uid}/{label}.png"
        target, _target_tok = self._register(
            f"{label}_target",
            bio=f"{label}-init",
            image=target_image,
        )
        viewer, viewer_tok = self._register(f"{label}_viewer")
        target_id = self.pg.user_id(target)
        viewer_id = self.pg.user_id(viewer)

        end_following = not start_following

        for round_idx in range(rounds):
            before_bio = f"{label}-r{round_idx}-before-{self.run_uid}"
            after_bio = f"{label}-r{round_idx}-after-{self.run_uid}"
            self.pg.set_bio_and_follow_edge(
                target_id=target_id,
                follower_id=viewer_id,
                bio=before_bio,
                following=start_following,
            )

            # Confirm exact before-state through the HTTP endpoint before starting readers.
            self._assert_profile_exact(
                self.client.get_profile(target, token=viewer_tok),
                username=target,
                bio=before_bio,
                image=target_image,
                following=start_following,
            )

            stop = threading.Event()
            lock = threading.Lock()
            seen_before = 0
            seen_after = 0
            before_ready = threading.Event()
            after_ready = threading.Event()
            observations: list[tuple[int, str | None, str | None, bool | None]] = []
            errors: list[str] = []

            def reader_worker() -> None:
                nonlocal seen_before, seen_after
                while not stop.is_set():
                    res = self.client.get_profile(target, token=viewer_tok)
                    status, body, _ = res
                    prof = body.get("profile") if isinstance(body, dict) else None
                    if status != 200 or not isinstance(prof, dict):
                        with lock:
                            errors.append(
                                f"round {round_idx}: unexpected response {_safe_response_summary(res)}"
                            )
                        stop.set()
                        before_ready.set()
                        after_ready.set()
                        return
                    obs = (
                        status,
                        prof.get("bio"),
                        prof.get("image"),
                        prof.get("following"),
                    )
                    with lock:
                        observations.append(obs)
                        if prof.get("bio") == before_bio and prof.get("following") is start_following:
                            seen_before += 1
                            if seen_before >= 2:
                                before_ready.set()
                        elif prof.get("bio") == after_bio and prof.get("following") is end_following:
                            seen_after += 1
                            if seen_after >= 2:
                                after_ready.set()

            with concurrent.futures.ThreadPoolExecutor(max_workers=reader_count) as pool:
                futures = [pool.submit(reader_worker) for _ in range(reader_count)]
                try:
                    self.assertTrue(
                        before_ready.wait(timeout=10.0),
                        f"round {round_idx}: concurrent readers never observed before-state (errors={errors!r})",
                    )
                    self.assertEqual(errors, [], f"round {round_idx} reader errors before commit: {errors!r}")
                    if end_following:
                        self.pg.commit_bio_and_insert_follow(
                            target_id=target_id,
                            follower_id=viewer_id,
                            new_bio=after_bio,
                        )
                    else:
                        self.pg.commit_bio_and_delete_follow(
                            target_id=target_id,
                            follower_id=viewer_id,
                            new_bio=after_bio,
                        )
                    self.assertTrue(
                        after_ready.wait(timeout=10.0),
                        f"round {round_idx}: concurrent readers never observed after-state (errors={errors!r})",
                    )
                finally:
                    stop.set()
                    for fut in futures:
                        fut.result()

            self.assertEqual(errors, [], f"round {round_idx} reader errors: {errors!r}")
            allowed = {
                (200, before_bio, target_image, start_following),
                (200, after_bio, target_image, end_following),
            }
            mixed = [obs for obs in observations if obs not in allowed]
            self.assertEqual(
                mixed,
                [],
                f"round {round_idx} observed mixed/torn profile snapshots: {mixed!r}",
            )
            self.assertGreaterEqual(seen_before, 2)
            self.assertGreaterEqual(seen_after, 2)

            # Confirm persisted after-state after readers settle.
            self._assert_profile_exact(
                self.client.get_profile(target, token=viewer_tok),
                username=target,
                bio=after_bio,
                image=target_image,
                following=end_following,
            )

    def test_coordinated_profile_and_follow_insert_never_exposes_mixed_state(
        self,
    ) -> None:
        self._run_coordinated_transition_rounds(
            label="ins",
            start_following=False,
        )

    def test_coordinated_profile_and_follow_delete_never_exposes_mixed_state(
        self,
    ) -> None:
        self._run_coordinated_transition_rounds(
            label="del",
            start_following=True,
        )


if __name__ == "__main__":
    unittest.main()
