"""First-party HTTP/PostgreSQL regression tests for comment chronology and reader flags (#247).

Verifies:
1. Before altering timestamps, successful `POST /api/articles/:slug/comments` responses
   match a fresh `GET /api/articles/:slug/comments` for exact IDs, bodies, timestamps,
   authors, and reader-specific `following` flags.
2. With controlled PostgreSQL timestamps (`a < b < c` and `t(a) > t(b) = t(c)` — zero
   sleeps), `GET /api/articles/:slug/comments` returns strictly `[b, c, a]` (oldest
   `created_at` first, ties broken deterministically by `id` ascending) with independent
   expected fields (`id`, `body`, `createdAt`, `updatedAt`, `author.username`,
   `author.bio`, `author.image`, `author.following`) for guest and signed-in viewers,
   excluding comments from a separate control article.
3. Pure deterministic unit tests prove the exact assertion helper fails with clear
   diagnostics when comments are ordered only by `id`, when tied timestamps are reversed,
   when the signed-in viewer is dropped, or when unrelated comments leak into the list.

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  PG_CONTAINER=void-conduit-api-reg-db \
  python3 -m unittest discover -s e2e/api -p 'comment_chronology_test.py' -v
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import unittest
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

ApiResponse = tuple[int, dict[str, Any], str]

EXPECTED_COMMENT_KEYS = frozenset({"id", "body", "createdAt", "updatedAt", "author"})
EXPECTED_AUTHOR_KEYS = frozenset({"username", "bio", "image", "following"})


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
    comment = body.get("comment")
    single_summary = None
    if isinstance(comment, dict):
        author = comment.get("author")
        single_summary = {
            "id": comment.get("id"),
            "createdAt": comment.get("createdAt"),
            "author": author.get("username") if isinstance(author, dict) else None,
            "following": author.get("following") if isinstance(author, dict) else None,
        }
    comments = body.get("comments")
    list_summary = None
    if isinstance(comments, list):
        list_summary = [
            {
                "id": item.get("id"),
                "createdAt": item.get("createdAt"),
                "author": (
                    item.get("author", {}).get("username")
                    if isinstance(item.get("author"), dict)
                    else None
                ),
                "following": (
                    item.get("author", {}).get("following")
                    if isinstance(item.get("author"), dict)
                    else None
                ),
            }
            for item in comments
            if isinstance(item, dict)
        ]
    return (
        f"status={status} keys={sorted(body.keys())!r} errors={body.get('errors')!r} "
        f"comment={single_summary!r} comments={list_summary!r}"
    )


@dataclass(frozen=True)
class ExpectedAuthor:
    username: str
    bio: str | None
    image: str | None


@dataclass(frozen=True)
class ExpectedComment:
    comment_id: int
    body: str
    created_at: str
    updated_at: str
    author: ExpectedAuthor
    following: bool

    def to_wire(self) -> dict[str, Any]:
        return {
            "id": self.comment_id,
            "body": self.body,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "author": {
                "username": self.author.username,
                "bio": self.author.bio,
                "image": self.author.image,
                "following": self.following,
            },
        }


def assert_single_comment_matches(
    actual: Any,
    expected: ExpectedComment,
    *,
    context: str,
) -> None:
    """Assert one comment wire payload matches exact independent expectations."""
    if not isinstance(actual, dict):
        raise AssertionError(
            f"{context}: expected comment dict, got {type(actual).__name__}"
        )
    actual_keys = frozenset(actual.keys())
    if actual_keys != EXPECTED_COMMENT_KEYS:
        raise AssertionError(
            f"{context}: unexpected comment keys {sorted(actual_keys)!r} "
            f"(expected {sorted(EXPECTED_COMMENT_KEYS)!r})"
        )

    actual_id = actual["id"]
    if type(actual_id) is not int or actual_id != expected.comment_id:
        raise AssertionError(
            f"{context}: comment id mismatch: expected {expected.comment_id!r}, "
            f"got {actual_id!r}"
        )
    if actual["body"] != expected.body:
        raise AssertionError(
            f"{context}: comment {expected.comment_id} body mismatch: "
            f"expected {expected.body!r}, got {actual['body']!r}"
        )
    if actual["createdAt"] != expected.created_at:
        raise AssertionError(
            f"{context}: comment {expected.comment_id} createdAt mismatch: "
            f"expected {expected.created_at!r}, got {actual['createdAt']!r}"
        )
    if actual["updatedAt"] != expected.updated_at:
        raise AssertionError(
            f"{context}: comment {expected.comment_id} updatedAt mismatch: "
            f"expected {expected.updated_at!r}, got {actual['updatedAt']!r}"
        )

    actual_author = actual["author"]
    if not isinstance(actual_author, dict):
        raise AssertionError(
            f"{context}: comment {expected.comment_id} expected author dict, "
            f"got {type(actual_author).__name__}"
        )
    actual_author_keys = frozenset(actual_author.keys())
    if actual_author_keys != EXPECTED_AUTHOR_KEYS:
        raise AssertionError(
            f"{context}: comment {expected.comment_id} unexpected author keys "
            f"{sorted(actual_author_keys)!r} (expected {sorted(EXPECTED_AUTHOR_KEYS)!r})"
        )
    if actual_author["username"] != expected.author.username:
        raise AssertionError(
            f"{context}: comment {expected.comment_id} author.username mismatch: "
            f"expected {expected.author.username!r}, got {actual_author['username']!r}"
        )
    if actual_author["bio"] != expected.author.bio:
        raise AssertionError(
            f"{context}: comment {expected.comment_id} author.bio mismatch: "
            f"expected {expected.author.bio!r}, got {actual_author['bio']!r}"
        )
    if actual_author["image"] != expected.author.image:
        raise AssertionError(
            f"{context}: comment {expected.comment_id} author.image mismatch: "
            f"expected {expected.author.image!r}, got {actual_author['image']!r}"
        )
    actual_following = actual_author["following"]
    if type(actual_following) is not bool or actual_following is not expected.following:
        raise AssertionError(
            f"{context}: comment {expected.comment_id} author {expected.author.username!r} "
            f"following mismatch: expected {expected.following!r}, got {actual_following!r}"
        )


def assert_comment_list_matches(
    res: ApiResponse,
    expected: list[ExpectedComment],
    *,
    viewer_label: str,
) -> None:
    """Assert GET /api/articles/:slug/comments matches exact order, scope, and fields."""
    status, body, _ = res
    if status != 200:
        raise AssertionError(
            f"[{viewer_label}] expected HTTP 200: {_safe_response_summary(res)}"
        )
    if sorted(body.keys()) != ["comments"]:
        raise AssertionError(
            f"[{viewer_label}] unexpected top-level keys: {_safe_response_summary(res)}"
        )
    comments = body["comments"]
    if not isinstance(comments, list):
        raise AssertionError(
            f"[{viewer_label}] expected comments list, got {type(comments).__name__}"
        )

    expected_ids = [item.comment_id for item in expected]
    actual_ids = [
        item.get("id") if isinstance(item, dict) else None for item in comments
    ]
    if actual_ids != expected_ids:
        extra_ids = [cid for cid in actual_ids if cid not in expected_ids]
        missing_ids = [cid for cid in expected_ids if cid not in actual_ids]
        detail_parts = [f"expected ordered ids {expected_ids!r}, got {actual_ids!r}"]
        if extra_ids:
            detail_parts.append(f"unexpected leaked ids={extra_ids!r}")
        if missing_ids:
            detail_parts.append(f"missing expected ids={missing_ids!r}")
        raise AssertionError(
            f"[{viewer_label}] comment list order/membership mismatch: "
            f"{'; '.join(detail_parts)} ({_safe_response_summary(res)})"
        )

    for idx, (actual_item, expected_item) in enumerate(
        zip(comments, expected, strict=True)
    ):
        assert_single_comment_matches(
            actual_item,
            expected_item,
            context=f"[{viewer_label}] comments[{idx}]",
        )


class ConduitCommentChronologyClient:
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

    def follow(self, token: str, username: str) -> ApiResponse:
        return self.request("POST", f"/api/profiles/{username}/follow", token=token)

    def create_article(
        self,
        token: str,
        *,
        title: str,
        description: str,
        body: str,
    ) -> ApiResponse:
        return self.request(
            "POST",
            "/api/articles",
            {
                "article": {
                    "title": title,
                    "description": description,
                    "body": body,
                }
            },
            token=token,
        )

    def add_comment(self, token: str, slug: str, body: str) -> ApiResponse:
        return self.request(
            "POST",
            f"/api/articles/{slug}/comments",
            {"comment": {"body": body}},
            token=token,
        )

    def list_comments(self, slug: str, token: str | None = None) -> ApiResponse:
        return self.request("GET", f"/api/articles/{slug}/comments", token=token)


class PostgresCommentHelper:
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
            "-q",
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

    def set_comment_created_at(self, *, comment_id: int, created_at: str) -> None:
        if type(comment_id) is not int or comment_id <= 0:
            raise ValueError(f"comment_id must be a positive int, got {comment_id!r}")
        updated_id = self.psql(
            """
            UPDATE comments
            SET created_at = :'created_at'
            WHERE id = :'comment_id'::bigint
            RETURNING id;
            """,
            {
                "comment_id": str(comment_id),
                "created_at": created_at,
            },
        )
        if updated_id != str(comment_id):
            raise RuntimeError(
                f"expected to update 1 comment row for id={comment_id}, got {updated_id!r}"
            )


class CommentChronologyAssertionSensitivityTest(unittest.TestCase):
    """Pure deterministic unit tests proving the assertion oracle catches key regressions."""

    def setUp(self) -> None:
        self.author_one = ExpectedAuthor(
            username="author_one_unit",
            bio="Author one unit bio",
            image="https://example.com/unit/author-one.png",
        )
        self.author_two = ExpectedAuthor(
            username="author_two_unit",
            bio="Author two unit bio",
            image="https://example.com/unit/author-two.png",
        )
        self.t_tie = "2025-01-15T12:00:00.000Z"
        self.t_later = "2025-01-15T12:00:05.000Z"
        self.t_control = "2025-01-15T11:59:59.000Z"

        # IDs satisfy a(101) < b(102) < c(103), with timestamps t(a) > t(b) = t(c).
        self.expected_viewer_b = ExpectedComment(
            comment_id=102,
            body="comment B tied first",
            created_at=self.t_tie,
            updated_at="2026-01-01T00:00:02.000Z",
            author=self.author_two,
            following=False,
        )
        self.expected_viewer_c = ExpectedComment(
            comment_id=103,
            body="comment C tied second",
            created_at=self.t_tie,
            updated_at="2026-01-01T00:00:03.000Z",
            author=self.author_one,
            following=True,
        )
        self.expected_viewer_a = ExpectedComment(
            comment_id=101,
            body="comment A later timestamp",
            created_at=self.t_later,
            updated_at="2026-01-01T00:00:01.000Z",
            author=self.author_one,
            following=True,
        )
        self.expected_viewer = [
            self.expected_viewer_b,
            self.expected_viewer_c,
            self.expected_viewer_a,
        ]
        self.expected_guest = [
            ExpectedComment(
                comment_id=item.comment_id,
                body=item.body,
                created_at=item.created_at,
                updated_at=item.updated_at,
                author=item.author,
                following=False,
            )
            for item in self.expected_viewer
        ]
        self.control_comment_wire = ExpectedComment(
            comment_id=104,
            body="control article comment",
            created_at=self.t_control,
            updated_at="2026-01-01T00:00:04.000Z",
            author=self.author_one,
            following=True,
        ).to_wire()

    @staticmethod
    def _response(comments: list[dict[str, Any]]) -> ApiResponse:
        body = {"comments": comments}
        return 200, body, json.dumps(body)

    def test_accepts_exact_chronology_tie_order_and_viewer_flags(self) -> None:
        viewer_res = self._response([item.to_wire() for item in self.expected_viewer])
        assert_comment_list_matches(
            viewer_res, self.expected_viewer, viewer_label="viewer"
        )

        guest_res = self._response([item.to_wire() for item in self.expected_guest])
        assert_comment_list_matches(
            guest_res, self.expected_guest, viewer_label="guest"
        )

    def test_detects_ordering_only_by_id(self) -> None:
        id_ordered_res = self._response(
            [
                self.expected_viewer_a.to_wire(),
                self.expected_viewer_b.to_wire(),
                self.expected_viewer_c.to_wire(),
            ]
        )
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                id_ordered_res, self.expected_viewer, viewer_label="viewer"
            )
        msg = str(ctx.exception)
        self.assertIn("expected ordered ids [102, 103, 101], got [101, 102, 103]", msg)

    def test_detects_reversed_tie_order(self) -> None:
        reversed_tie_res = self._response(
            [
                self.expected_viewer_c.to_wire(),
                self.expected_viewer_b.to_wire(),
                self.expected_viewer_a.to_wire(),
            ]
        )
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                reversed_tie_res, self.expected_viewer, viewer_label="viewer"
            )
        msg = str(ctx.exception)
        self.assertIn("expected ordered ids [102, 103, 101], got [103, 102, 101]", msg)

    def test_detects_dropped_viewer(self) -> None:
        dropped_viewer_res = self._response(
            [item.to_wire() for item in self.expected_guest]
        )
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                dropped_viewer_res, self.expected_viewer, viewer_label="viewer"
            )
        msg = str(ctx.exception)
        self.assertIn("following mismatch", msg)
        self.assertIn("author_one_unit", msg)
        self.assertIn("expected True, got False", msg)

    def test_detects_leaked_control_article_comment(self) -> None:
        leaked_res = self._response(
            [self.control_comment_wire]
            + [item.to_wire() for item in self.expected_viewer]
        )
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                leaked_res, self.expected_viewer, viewer_label="viewer"
            )
        msg = str(ctx.exception)
        self.assertIn("unexpected leaked ids=[104]", msg)

    def test_detects_mutated_timestamp_or_author_fields(self) -> None:
        mutated_body = [item.to_wire() for item in self.expected_viewer]
        mutated_body[0]["body"] = "wrong body"
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                self._response(mutated_body),
                self.expected_viewer,
                viewer_label="viewer",
            )
        self.assertIn("body mismatch", str(ctx.exception))

        mutated_time = [item.to_wire() for item in self.expected_viewer]
        mutated_time[0]["createdAt"] = "2025-01-15T12:00:01.000Z"
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                self._response(mutated_time),
                self.expected_viewer,
                viewer_label="viewer",
            )
        self.assertIn("createdAt mismatch", str(ctx.exception))

        mutated_updated = [item.to_wire() for item in self.expected_viewer]
        mutated_updated[0]["updatedAt"] = "2025-01-15T12:00:00.000Z"
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                self._response(mutated_updated),
                self.expected_viewer,
                viewer_label="viewer",
            )
        self.assertIn("updatedAt mismatch", str(ctx.exception))

        mutated_username = [item.to_wire() for item in self.expected_viewer]
        mutated_username[0]["author"]["username"] = "wrong_author"
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                self._response(mutated_username),
                self.expected_viewer,
                viewer_label="viewer",
            )
        self.assertIn("author.username mismatch", str(ctx.exception))

        mutated_bio = [item.to_wire() for item in self.expected_viewer]
        mutated_bio[0]["author"]["bio"] = "wrong bio"
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                self._response(mutated_bio),
                self.expected_viewer,
                viewer_label="viewer",
            )
        self.assertIn("author.bio mismatch", str(ctx.exception))

        mutated_image = [item.to_wire() for item in self.expected_viewer]
        mutated_image[0]["author"]["image"] = "https://example.com/unit/wrong.png"
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                self._response(mutated_image),
                self.expected_viewer,
                viewer_label="viewer",
            )
        self.assertIn("author.image mismatch", str(ctx.exception))

        mutated_guest_follow = [item.to_wire() for item in self.expected_guest]
        mutated_guest_follow[1]["author"]["following"] = True
        with self.assertRaises(AssertionError) as ctx:
            assert_comment_list_matches(
                self._response(mutated_guest_follow),
                self.expected_guest,
                viewer_label="guest",
            )
        self.assertIn("following mismatch", str(ctx.exception))


class CommentChronologyTest(unittest.TestCase):
    client: ConduitCommentChronologyClient
    pg: PostgresCommentHelper
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitCommentChronologyClient(_env("BASE_URL"))
        cls.pg = PostgresCommentHelper(_env("PG_CONTAINER"))
        cls.run_uid = secrets.token_hex(4)

    def _register(
        self,
        label: str,
        *,
        bio: str | None = None,
        image: str | None = None,
    ) -> tuple[ExpectedAuthor, str]:
        username = f"c247_{label}_{self.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-247-{label}-{self.run_uid}"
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
            self.assertEqual(
                upd[0], 200, f"update_user failed: {_safe_response_summary(upd)}"
            )
        return ExpectedAuthor(username=username, bio=bio, image=image), token

    def _create_article(self, token: str, label: str) -> str:
        res = self.client.create_article(
            token,
            title=f"Comment Chronology {label} {self.run_uid}",
            description=f"description {label} {self.run_uid}",
            body=f"body {label} {self.run_uid}",
        )
        self.assertEqual(
            res[0], 201, f"create_article failed: {_safe_response_summary(res)}"
        )
        slug = res[1]["article"]["slug"]
        self.assertIsInstance(slug, str)
        self.assertTrue(slug)
        return slug

    def _post_comment(
        self,
        token: str,
        slug: str,
        *,
        body: str,
        author: ExpectedAuthor,
        expected_following: bool,
    ) -> ExpectedComment:
        res = self.client.add_comment(token, slug, body)
        self.assertEqual(
            res[0], 201, f"add_comment failed: {_safe_response_summary(res)}"
        )
        self.assertEqual(
            sorted(res[1].keys()),
            ["comment"],
            f"unexpected POST comment keys: {_safe_response_summary(res)}",
        )
        comment = res[1]["comment"]
        self.assertIsInstance(comment, dict)
        comment_id = comment.get("id")
        created_at = comment.get("createdAt")
        updated_at = comment.get("updatedAt")
        self.assertIs(type(comment_id), int)
        self.assertIsInstance(created_at, str)
        self.assertTrue(created_at)
        self.assertIsInstance(updated_at, str)
        self.assertEqual(
            created_at,
            updated_at,
            f"freshly created comment should have createdAt == updatedAt: {_safe_response_summary(res)}",
        )
        expected = ExpectedComment(
            comment_id=comment_id,
            body=body,
            created_at=created_at,
            updated_at=updated_at,
            author=author,
            following=expected_following,
        )
        assert_single_comment_matches(
            comment,
            expected,
            context=f"POST /api/articles/{slug}/comments",
        )
        return expected

    @staticmethod
    def _with_viewer(
        comment: ExpectedComment,
        *,
        created_at: str | None = None,
        following: bool,
    ) -> ExpectedComment:
        return ExpectedComment(
            comment_id=comment.comment_id,
            body=comment.body,
            created_at=comment.created_at if created_at is None else created_at,
            updated_at=comment.updated_at,
            author=comment.author,
            following=following,
        )

    def test_comment_chronology_tie_breaking_isolation_and_reader_flags(self) -> None:
        # Isolated accounts:
        # - article_owner: owns target and control articles; follows author_two (distractor edge
        #   so ignoring `fol.follower_id == $reader` falsely marks author_two as followed).
        # - author_one: distinct populated bio/image; followed ONLY by viewer.
        # - author_two: distinct populated bio/image; NOT followed by viewer (follows viewer
        #   in reverse so swapped follower_id/followed_id columns are also caught).
        # - viewer: follows ONLY author_one.
        _article_owner, article_owner_tok = self._register("owner")
        author_one, author_one_tok = self._register(
            "author_one",
            bio=f"Author one bio {self.run_uid}",
            image=f"https://example.com/c247/{self.run_uid}/author-one.png",
        )
        author_two, author_two_tok = self._register(
            "author_two",
            bio=f"Author two bio {self.run_uid}",
            image=f"https://example.com/c247/{self.run_uid}/author-two.png",
        )
        viewer, viewer_tok = self._register("viewer")

        # viewer -> author_one (only edge visible to viewer)
        follow_one = self.client.follow(viewer_tok, author_one.username)
        self.assertEqual(
            follow_one[0], 200, f"viewer follow failed: {_safe_response_summary(follow_one)}"
        )
        self.assertIs(follow_one[1]["profile"]["following"], True)

        # Reverse edge: author_two -> viewer (must NOT make viewer follow author_two)
        reverse_follow = self.client.follow(author_two_tok, viewer.username)
        self.assertEqual(
            reverse_follow[0],
            200,
            f"reverse follow failed: {_safe_response_summary(reverse_follow)}",
        )
        self.assertIs(reverse_follow[1]["profile"]["following"], True)

        # Unrelated reader edge: article_owner -> author_two (must NOT leak to guest or viewer)
        owner_follow = self.client.follow(article_owner_tok, author_two.username)
        self.assertEqual(
            owner_follow[0],
            200,
            f"owner follow failed: {_safe_response_summary(owner_follow)}",
        )
        self.assertIs(owner_follow[1]["profile"]["following"], True)

        target_slug = self._create_article(article_owner_tok, "target")
        control_slug = self._create_article(article_owner_tok, "control")

        body_a = f"c247 comment A (smallest id, later created_at) {self.run_uid}"
        body_b = f"c247 comment B (middle id, tied created_at) {self.run_uid}"
        body_c = f"c247 comment C (largest id, tied created_at) {self.run_uid}"
        body_ctrl = f"c247 control article comment {self.run_uid}"

        # Insert a < b < c on target_slug (representing both authors across the tie and tail)
        # plus one comment on control_slug. Neither author follows themselves, so POST
        # responses must return following=False.
        posted_a = self._post_comment(
            author_one_tok,
            target_slug,
            body=body_a,
            author=author_one,
            expected_following=False,
        )
        posted_b = self._post_comment(
            author_two_tok,
            target_slug,
            body=body_b,
            author=author_two,
            expected_following=False,
        )
        posted_c = self._post_comment(
            author_one_tok,
            target_slug,
            body=body_c,
            author=author_one,
            expected_following=False,
        )
        posted_ctrl = self._post_comment(
            author_one_tok,
            control_slug,
            body=body_ctrl,
            author=author_one,
            expected_following=False,
        )

        # Confirm strict ID order a < b < c and distinct control comment ID.
        self.assertLess(posted_a.comment_id, posted_b.comment_id)
        self.assertLess(posted_b.comment_id, posted_c.comment_id)
        self.assertNotIn(
            posted_ctrl.comment_id,
            {posted_a.comment_id, posted_b.comment_id, posted_c.comment_id},
        )
        self.assertLessEqual(posted_a.created_at, posted_b.created_at)
        self.assertLessEqual(posted_b.created_at, posted_c.created_at)

        # 1) Before changing timestamps: verify successful POST responses against a fresh GET
        #    for guest, signed-in viewer, and article_owner, plus control article isolation.
        pre_target_guest = [
            self._with_viewer(posted_a, following=False),
            self._with_viewer(posted_b, following=False),
            self._with_viewer(posted_c, following=False),
        ]
        pre_target_viewer = [
            self._with_viewer(posted_a, following=True),
            self._with_viewer(posted_b, following=False),
            self._with_viewer(posted_c, following=True),
        ]
        assert_comment_list_matches(
            self.client.list_comments(target_slug),
            pre_target_guest,
            viewer_label="pre-mutation-target-guest",
        )
        assert_comment_list_matches(
            self.client.list_comments(target_slug, token=viewer_tok),
            pre_target_viewer,
            viewer_label="pre-mutation-target-viewer",
        )
        assert_comment_list_matches(
            self.client.list_comments(control_slug),
            [self._with_viewer(posted_ctrl, following=False)],
            viewer_label="pre-mutation-control-guest",
        )
        assert_comment_list_matches(
            self.client.list_comments(control_slug, token=viewer_tok),
            [self._with_viewer(posted_ctrl, following=True)],
            viewer_label="pre-mutation-control-viewer",
        )

        # 2) Set controlled timestamps directly in PostgreSQL (zero sleeps):
        #    a < b < c with t(a) > t(b) = t(c).
        #    Keep updated_at untouched so created_at vs updated_at sorting and field
        #    projection remain distinguishable. Give control comment an earlier timestamp
        #    so any missing article_id filter would immediately surface it at index 0.
        t_control = "2025-01-15T11:59:59.000Z"
        t_tie = "2025-01-15T12:00:00.000Z"
        t_later = "2025-01-15T12:00:05.000Z"
        self.assertNotEqual(posted_a.updated_at, t_later)
        self.assertNotEqual(posted_b.updated_at, t_tie)
        self.assertNotEqual(posted_c.updated_at, t_tie)

        self.pg.set_comment_created_at(
            comment_id=posted_a.comment_id, created_at=t_later
        )
        self.pg.set_comment_created_at(
            comment_id=posted_b.comment_id, created_at=t_tie
        )
        self.pg.set_comment_created_at(
            comment_id=posted_c.comment_id, created_at=t_tie
        )
        self.pg.set_comment_created_at(
            comment_id=posted_ctrl.comment_id, created_at=t_control
        )

        # 3) After timestamp update: expect strictly [b, c, a] with independent fields
        #    and exact reader-specific following flags, excluding control article rows.
        post_target_guest = [
            self._with_viewer(posted_b, created_at=t_tie, following=False),
            self._with_viewer(posted_c, created_at=t_tie, following=False),
            self._with_viewer(posted_a, created_at=t_later, following=False),
        ]
        post_target_viewer = [
            self._with_viewer(posted_b, created_at=t_tie, following=False),
            self._with_viewer(posted_c, created_at=t_tie, following=True),
            self._with_viewer(posted_a, created_at=t_later, following=True),
        ]
        post_target_owner = [
            self._with_viewer(posted_b, created_at=t_tie, following=True),
            self._with_viewer(posted_c, created_at=t_tie, following=False),
            self._with_viewer(posted_a, created_at=t_later, following=False),
        ]

        assert_comment_list_matches(
            self.client.list_comments(target_slug),
            post_target_guest,
            viewer_label="post-mutation-target-guest",
        )
        assert_comment_list_matches(
            self.client.list_comments(target_slug, token=viewer_tok),
            post_target_viewer,
            viewer_label="post-mutation-target-viewer",
        )
        assert_comment_list_matches(
            self.client.list_comments(target_slug, token=article_owner_tok),
            post_target_owner,
            viewer_label="post-mutation-target-owner",
        )

        # Control article still returns only its own comment with updated createdAt.
        assert_comment_list_matches(
            self.client.list_comments(control_slug),
            [self._with_viewer(posted_ctrl, created_at=t_control, following=False)],
            viewer_label="post-mutation-control-guest",
        )
        assert_comment_list_matches(
            self.client.list_comments(control_slug, token=viewer_tok),
            [self._with_viewer(posted_ctrl, created_at=t_control, following=True)],
            viewer_label="post-mutation-control-viewer",
        )


if __name__ == "__main__":
    unittest.main()
