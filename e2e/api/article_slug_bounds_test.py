"""First-party HTTP regression tests for bounded Conduit article slugs (#266).

Verifies that articles created with long ASCII titles (>= 92 chars, >= 120 chars,
and titles with spaces/punctuation right at the truncation boundary) produce
slugs strictly within Http.Router's 100-character parameter limit and remain
routable across every `/api/articles/:slug*` endpoint.

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8046 \
  python3 -m unittest discover -s e2e/api -p 'article_slug_bounds_test.py' -v
"""

from __future__ import annotations

import json
import os
import re
import secrets
import unittest
import urllib.error
import urllib.request
from typing import Any

ApiResponse = tuple[int, dict[str, Any], str]

MAX_SLUG_LENGTH = 100
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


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
    status, body, raw = res
    keys = sorted(body.keys())
    return (
        f"status={status} keys={keys!r} errors={body.get('errors')!r} "
        f"body_bytes={len(raw)}"
    )


class ConduitSlugClient:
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
            {"article": {"title": title, "description": description, "body": body}},
            token=token,
        )

    def get_article(self, slug: str, token: str | None = None) -> ApiResponse:
        return self.request("GET", f"/api/articles/{slug}", token=token)

    def update_article(
        self,
        token: str,
        slug: str,
        *,
        description: str | None = None,
        body: str | None = None,
    ) -> ApiResponse:
        article: dict[str, Any] = {}
        if description is not None:
            article["description"] = description
        if body is not None:
            article["body"] = body
        return self.request(
            "PUT",
            f"/api/articles/{slug}",
            {"article": article},
            token=token,
        )

    def delete_article(self, token: str, slug: str) -> ApiResponse:
        return self.request("DELETE", f"/api/articles/{slug}", token=token)

    def favorite_article(self, token: str, slug: str) -> ApiResponse:
        return self.request("POST", f"/api/articles/{slug}/favorite", token=token)

    def unfavorite_article(self, token: str, slug: str) -> ApiResponse:
        return self.request("DELETE", f"/api/articles/{slug}/favorite", token=token)

    def add_comment(self, token: str, slug: str, body: str) -> ApiResponse:
        return self.request(
            "POST",
            f"/api/articles/{slug}/comments",
            {"comment": {"body": body}},
            token=token,
        )

    def list_comments(self, slug: str, token: str | None = None) -> ApiResponse:
        return self.request("GET", f"/api/articles/{slug}/comments", token=token)

    def delete_comment(self, token: str, slug: str, comment_id: int) -> ApiResponse:
        return self.request(
            "DELETE",
            f"/api/articles/{slug}/comments/{comment_id}",
            token=token,
        )


class ArticleSlugBoundsTest(unittest.TestCase):
    client: ConduitSlugClient
    run_uid: str
    author_token: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitSlugClient(_env("BASE_URL"))
        cls.run_uid = secrets.token_hex(4)
        username = f"slug266_{cls.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-266-{cls.run_uid}"
        res = cls.client.register(username, email, password)
        if res[0] != 201:
            raise AssertionError(
                f"register failed: {_safe_response_summary(res)}"
            )
        token = res[1].get("user", {}).get("token")
        if not isinstance(token, str) or not token:
            raise AssertionError("register response missing non-empty token")
        cls.author_token = token

    def _create_with_cleanup(self, title: str, label: str) -> str:
        res = self.client.create_article(
            self.author_token,
            title=title,
            description=f"desc {label} {self.run_uid}",
            body=f"body {label} {self.run_uid}",
        )
        self.assertEqual(
            res[0], 201, f"create_article ({label}) failed: {_safe_response_summary(res)}"
        )
        article = res[1].get("article")
        self.assertIsInstance(article, dict)
        slug = article["slug"]
        self.assertIsInstance(slug, str)
        self.addCleanup(self._cleanup_article, slug)
        return slug

    def _cleanup_article(self, slug: str) -> None:
        # Best-effort HTTP cleanup for routable slugs only; >100-char regression
        # slugs cannot match `/api/articles/:slug` and return router 404.
        if len(slug) <= MAX_SLUG_LENGTH:
            self.client.delete_article(self.author_token, slug)

    def _assert_bounded_slug_format(self, slug: str, label: str) -> None:
        self.assertLessEqual(
            len(slug),
            MAX_SLUG_LENGTH,
            f"{label}: slug length {len(slug)} exceeds router maxParamLength ({MAX_SLUG_LENGTH}): {slug!r}",
        )
        self.assertNotIn("--", slug, f"{label}: slug must not contain '--': {slug!r}")
        self.assertRegex(
            slug,
            SLUG_PATTERN,
            f"{label}: slug must match lowercase [a-z0-9-]+ without leading/trailing hyphens: {slug!r}",
        )

    def _exercise_all_slug_routes(self, slug: str, expected_title: str, label: str) -> None:
        # GET /api/articles/:slug -> 200
        fetched = self.client.get_article(slug)
        self.assertEqual(
            fetched[0], 200, f"{label}: GET failed: {_safe_response_summary(fetched)}"
        )
        self.assertEqual(fetched[1]["article"]["slug"], slug)
        self.assertEqual(fetched[1]["article"]["title"], expected_title)

        # PUT /api/articles/:slug -> 200
        updated_desc = f"updated desc {label} {self.run_uid}"
        updated = self.client.update_article(
            self.author_token, slug, description=updated_desc
        )
        self.assertEqual(
            updated[0], 200, f"{label}: PUT failed: {_safe_response_summary(updated)}"
        )
        self.assertEqual(updated[1]["article"]["slug"], slug)
        self.assertEqual(updated[1]["article"]["description"], updated_desc)

        # POST /api/articles/:slug/favorite -> 200
        fav = self.client.favorite_article(self.author_token, slug)
        self.assertEqual(
            fav[0], 200, f"{label}: favorite failed: {_safe_response_summary(fav)}"
        )
        self.assertTrue(fav[1]["article"]["favorited"])
        self.assertEqual(fav[1]["article"]["favoritesCount"], 1)

        # DELETE /api/articles/:slug/favorite -> 200
        unfav = self.client.unfavorite_article(self.author_token, slug)
        self.assertEqual(
            unfav[0], 200, f"{label}: unfavorite failed: {_safe_response_summary(unfav)}"
        )
        self.assertFalse(unfav[1]["article"]["favorited"])
        self.assertEqual(unfav[1]["article"]["favoritesCount"], 0)

        # POST /api/articles/:slug/comments -> 201
        comment_body = f"comment on {label} {self.run_uid}"
        added = self.client.add_comment(self.author_token, slug, comment_body)
        self.assertEqual(
            added[0], 201, f"{label}: add comment failed: {_safe_response_summary(added)}"
        )
        comment_id = added[1]["comment"]["id"]
        self.assertIsInstance(comment_id, int)
        self.assertEqual(added[1]["comment"]["body"], comment_body)

        # GET /api/articles/:slug/comments -> 200
        listed = self.client.list_comments(slug)
        self.assertEqual(
            listed[0], 200, f"{label}: list comments failed: {_safe_response_summary(listed)}"
        )
        self.assertEqual(
            [(c["id"], c["body"]) for c in listed[1]["comments"]],
            [(comment_id, comment_body)],
        )

        # DELETE /api/articles/:slug/comments/:id -> 204
        removed_comment = self.client.delete_comment(self.author_token, slug, comment_id)
        self.assertEqual(
            removed_comment[0],
            204,
            f"{label}: delete comment failed: {_safe_response_summary(removed_comment)}",
        )

        # DELETE /api/articles/:slug -> 204
        deleted = self.client.delete_article(self.author_token, slug)
        self.assertEqual(
            deleted[0], 204, f"{label}: DELETE article failed: {_safe_response_summary(deleted)}"
        )

        # Subsequent GET -> RealWorld JSON 404 (routed to handler, not empty router 404)
        after_delete = self.client.get_article(slug)
        self.assertEqual(
            after_delete[0],
            404,
            f"{label}: GET after delete failed: {_safe_response_summary(after_delete)}",
        )
        self.assertEqual(after_delete[1].get("errors"), {"article": ["not found"]})

    def test_long_titles_produce_bounded_routable_slugs(self) -> None:
        cases = [
            ("exact-92-ascii", "a" * 92),
            ("over-120-ascii", "long-title-segment-" * 7 + "ending"),
            ("boundary-space-at-91", "b" * 90 + " trailing word after boundary"),
            ("boundary-punct-at-91", "c" * 90 + " --- !!! trailing"),
        ]
        for label, title in cases:
            with self.subTest(case=label):
                slug = self._create_with_cleanup(title, label)
                self._assert_bounded_slug_format(slug, label)
                self._exercise_all_slug_routes(slug, title, label)

    def test_duplicate_long_titles_remain_unique_and_short_titles_preserved(self) -> None:
        repeated_title = "d" * 130
        slug_first = self._create_with_cleanup(repeated_title, "dup-long-1")
        slug_second = self._create_with_cleanup(repeated_title, "dup-long-2")

        self._assert_bounded_slug_format(slug_first, "dup-long-1")
        self._assert_bounded_slug_format(slug_second, "dup-long-2")
        self.assertNotEqual(slug_first, slug_second)

        for label, slug in [("dup-long-1", slug_first), ("dup-long-2", slug_second)]:
            res = self.client.get_article(slug)
            self.assertEqual(
                res[0], 200, f"{label}: GET failed: {_safe_response_summary(res)}"
            )
            self.assertEqual(res[1]["article"]["slug"], slug)

        short_slug = self._create_with_cleanup(
            "How to train your Dragon?!", "short-title"
        )
        self._assert_bounded_slug_format(short_slug, "short-title")
        self.assertTrue(
            short_slug.startswith("how-to-train-your-dragon-"),
            f"short title prefix changed unexpectedly: {short_slug!r}",
        )
        self.assertEqual(self.client.get_article(short_slug)[0], 200)


if __name__ == "__main__":
    unittest.main()
