"""First-party HTTP regression tests for cross-article comment deletion scope (#185).

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  python3 -m unittest discover -s e2e/api -p 'comment_scope_test.py' -v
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
    """Format an HTTP response for assertions without leaking tokens or credentials."""
    status, body, _ = res
    keys = sorted(body.keys())
    return f"status={status} keys={keys!r} errors={body.get('errors')!r}"


class ConduitCommentClient:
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

    def delete_comment(
        self, slug: str, comment_id: int, token: str | None = None
    ) -> ApiResponse:
        return self.request(
            "DELETE",
            f"/api/articles/{slug}/comments/{comment_id}",
            token=token,
        )


class CommentScopeTest(unittest.TestCase):
    client: ConduitCommentClient
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitCommentClient(_env("BASE_URL"))
        cls.run_uid = secrets.token_hex(4)

    def _register(self, label: str) -> tuple[str, str]:
        username = f"c185_{label}_{self.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-185-{label}-{self.run_uid}"
        res = self.client.register(username, email, password)
        self.assertEqual(res[0], 201, f"register failed: {_safe_response_summary(res)}")
        token = res[1]["user"]["token"]
        self.assertIsInstance(token, str)
        self.assertTrue(token)
        return username, token

    def _create_article(self, token: str, label: str) -> str:
        res = self.client.create_article(
            token,
            title=f"Comment Scope {label} {self.run_uid}",
            description=f"description {label}",
            body=f"body {label}",
        )
        self.assertEqual(
            res[0], 201, f"create_article failed: {_safe_response_summary(res)}"
        )
        slug = res[1]["article"]["slug"]
        self.assertIsInstance(slug, str)
        self.assertTrue(slug)
        return slug

    def _add_comment(self, token: str, slug: str, body: str) -> int:
        res = self.client.add_comment(token, slug, body)
        self.assertEqual(
            res[0], 201, f"add_comment failed: {_safe_response_summary(res)}"
        )
        comment = res[1]["comment"]
        self.assertEqual(comment["body"], body)
        comment_id = comment["id"]
        self.assertIsInstance(comment_id, int)
        return comment_id

    def _read_comment_summaries(self, slug: str) -> list[tuple[int, str, str]]:
        res = self.client.list_comments(slug)
        self.assertEqual(
            res[0], 200, f"list_comments failed: {_safe_response_summary(res)}"
        )
        return [
            (int(c["id"]), str(c["body"]), str(c["author"]["username"]))
            for c in res[1]["comments"]
        ]

    def test_cross_article_comment_scope_refusals_and_targeted_delete(self) -> None:
        # Four distinct accounts: two article authors and two comment authors.
        _, article_author_a_tok = self._register("art_a")
        _, article_author_b_tok = self._register("art_b")
        commenter_a, commenter_a_tok = self._register("cmt_a")
        commenter_b, commenter_b_tok = self._register("cmt_b")

        slug_a = self._create_article(article_author_a_tok, "alpha")
        slug_b = self._create_article(article_author_b_tok, "beta")

        body_a_target = f"article A target comment {self.run_uid}"
        body_a_keep = f"article A sibling comment {self.run_uid}"
        body_b_only = f"article B comment {self.run_uid}"

        id_a_target = self._add_comment(commenter_a_tok, slug_a, body_a_target)
        id_a_keep = self._add_comment(commenter_b_tok, slug_a, body_a_keep)
        id_b_only = self._add_comment(commenter_b_tok, slug_b, body_b_only)

        self.assertEqual(len({id_a_target, id_a_keep, id_b_only}), 3)

        expected_a = [
            (id_a_target, body_a_target, commenter_a),
            (id_a_keep, body_a_keep, commenter_b),
        ]
        expected_b = [
            (id_b_only, body_b_only, commenter_b),
        ]
        self.assertEqual(self._read_comment_summaries(slug_a), expected_a)
        self.assertEqual(self._read_comment_summaries(slug_b), expected_b)

        # 1) 401 without a session (on valid pair, cross-article pair, and missing article).
        missing_slug = f"missing-article-scope-{self.run_uid}"
        for label, slug, cid in [
            ("valid-pair", slug_a, id_a_target),
            ("cross-article-pair", slug_a, id_b_only),
            ("missing-article", missing_slug, id_a_target),
        ]:
            with self.subTest(unauthenticated=label):
                res = self.client.delete_comment(slug, cid, token=None)
                self.assertEqual(
                    res[0], 401, f"expected 401: {_safe_response_summary(res)}"
                )
                self.assertEqual(
                    res[1].get("errors"),
                    {"token": ["is missing"]},
                    f"unexpected 401 body: {_safe_response_summary(res)}",
                )

        # 2) 404 with `comment` error key when deleting a comment ID that exists only
        # on the other article (even when requested by that comment's own author!).
        for label, slug, cid, tok in [
            ("comment-owner-wrong-article-b-on-a", slug_a, id_b_only, commenter_b_tok),
            ("other-user-wrong-article-b-on-a", slug_a, id_b_only, commenter_a_tok),
            ("article-owner-wrong-article-b-on-a", slug_a, id_b_only, article_author_a_tok),
            ("comment-owner-wrong-article-a-on-b", slug_b, id_a_target, commenter_a_tok),
            (
                "globally-absent-comment-on-a",
                slug_a,
                max(id_a_target, id_a_keep, id_b_only) + 99999,
                commenter_a_tok,
            ),
        ]:
            with self.subTest(comment_not_in_article=label):
                res = self.client.delete_comment(slug, cid, token=tok)
                self.assertEqual(
                    res[0], 404, f"expected 404: {_safe_response_summary(res)}"
                )
                self.assertEqual(
                    res[1].get("errors"),
                    {"comment": ["not found"]},
                    f"unexpected 404 comment body: {_safe_response_summary(res)}",
                )

        # 3) 404 with `article` error key for a missing parent article slug
        # (even with a real comment ID and its author's token).
        for label, tok in [
            ("comment-author", commenter_a_tok),
            ("other-user", commenter_b_tok),
        ]:
            with self.subTest(missing_parent_article=label):
                res = self.client.delete_comment(missing_slug, id_a_target, token=tok)
                self.assertEqual(
                    res[0], 404, f"expected 404: {_safe_response_summary(res)}"
                )
                self.assertEqual(
                    res[1].get("errors"),
                    {"article": ["not found"]},
                    f"unexpected 404 article body: {_safe_response_summary(res)}",
                )

        # 4) 403 for non-authors attempting to delete a comment on the correct article
        # (both the article's own author and another commenter).
        for label, tok in [
            ("article-author-not-comment-author", article_author_a_tok),
            ("unrelated-commenter", commenter_b_tok),
        ]:
            with self.subTest(forbidden_delete=label):
                res = self.client.delete_comment(slug_a, id_a_target, token=tok)
                self.assertEqual(
                    res[0], 403, f"expected 403: {_safe_response_summary(res)}"
                )
                self.assertEqual(
                    res[1].get("errors"),
                    {"comment": ["forbidden"]},
                    f"unexpected 403 body: {_safe_response_summary(res)}",
                )

        # 5) Fresh reads confirm IDs and bodies on BOTH articles are intact after all refusals.
        self.assertEqual(self._read_comment_summaries(slug_a), expected_a)
        self.assertEqual(self._read_comment_summaries(slug_b), expected_b)

        # 6) Comment author succeeds on the correct article and removes ONLY the intended comment.
        ok = self.client.delete_comment(slug_a, id_a_target, token=commenter_a_tok)
        self.assertEqual(ok[0], 204, f"expected 204: {_safe_response_summary(ok)}")

        self.assertEqual(
            self._read_comment_summaries(slug_a),
            [(id_a_keep, body_a_keep, commenter_b)],
        )
        self.assertEqual(self._read_comment_summaries(slug_b), expected_b)

        # Deleting the already-removed comment again returns 404 with `comment` key.
        again = self.client.delete_comment(slug_a, id_a_target, token=commenter_a_tok)
        self.assertEqual(
            again[0], 404, f"expected 404 after delete: {_safe_response_summary(again)}"
        )
        self.assertEqual(
            again[1].get("errors"),
            {"comment": ["not found"]},
            f"unexpected repeat-delete 404: {_safe_response_summary(again)}",
        )


if __name__ == "__main__":
    unittest.main()
