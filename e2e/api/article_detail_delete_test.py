"""First-party HTTP/PostgreSQL regression tests for GET /api/articles/:slug reader
flags, auth boundaries, and full DELETE /api/articles/:slug cascades (#271).

Verifies:
1. Part A — `GET /api/articles/:slug` across guest, article author (before and after
   self-favorite), follower+favoriter, non-follower+favoriter (with reverse follow
   distractor), and follower+non-favoriter readers: exact `favorited`, exact
   `favoritesCount`, exact `author.following`, `author.bio`/`author.image` both
   populated and `null` independently, `tagList` position order and empty `[]`, plus
   `401` on invalid and revoked `Authorization` headers on both existing and
   non-existent slugs (before `404`).
2. Part B — `DELETE /api/articles/:slug` on an article that simultaneously has active
   `favorites` from multiple users, unique + shared `article_tags`, and `comments`
   from multiple users alongside a sibling article: `204` with empty body, direct
   PostgreSQL verification of cascade removal of `articles`/`article_tags`/`favorites`/
   `comments` and preservation of `tags`/`follows`/`users` and sibling rows, HTTP
   exclusion from `GET /api/articles/:slug` (`404`), `GET /api/articles/:slug/comments`
   (`404`), `GET /api/articles?favorited=...`, `GET /api/articles/feed`, and
   `GET /api/tags` (unique tag hidden, shared tag preserved), plus repeat `DELETE` -> `404`.
3. Pure deterministic unit tests proving the assertion oracles reject hardcoded
   `author.following = False` on `GET /api/articles/:slug`, auth-after-404 bugs,
   non-empty `204` delete bodies, and surviving `favorites`/`article_tags`/`comments`/
   `articles` rows or damaged sibling/shared rows after deletion.

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  PG_CONTAINER=void-conduit-api-reg-db \
  python3 -m unittest discover -s e2e/api -p 'article_detail_delete_test.py' -v
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import unittest
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from typing import Any

ApiResponse = tuple[int, dict[str, Any], str, str | None]

EXPECTED_ARTICLE_KEYS = frozenset(
    {
        "slug",
        "title",
        "description",
        "body",
        "tagList",
        "createdAt",
        "updatedAt",
        "favorited",
        "favoritesCount",
        "author",
    }
)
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
    status, body, raw, content_type = res
    article = body.get("article")
    article_summary = None
    if isinstance(article, dict):
        author = article.get("author")
        article_summary = {
            "slug": article.get("slug"),
            "tagList": article.get("tagList"),
            "favorited": article.get("favorited"),
            "favoritesCount": article.get("favoritesCount"),
            "author": (
                {
                    "username": author.get("username"),
                    "bio": author.get("bio"),
                    "image": author.get("image"),
                    "following": author.get("following"),
                }
                if isinstance(author, dict)
                else None
            ),
        }
    return (
        f"status={status} content_type={content_type!r} raw_len={len(raw)} "
        f"keys={sorted(body.keys())!r} errors={body.get('errors')!r} "
        f"article={article_summary!r}"
    )


@dataclass(frozen=True)
class ExpectedAuthorProfile:
    username: str
    bio: str | None
    image: str | None


@dataclass(frozen=True)
class ExpectedArticleDetail:
    slug: str
    title: str
    description: str
    body: str
    tag_list: list[str]
    created_at: str
    updated_at: str
    favorited: bool
    favorites_count: int
    author: ExpectedAuthorProfile
    following: bool

    def to_wire(self) -> dict[str, Any]:
        return {
            "article": {
                "slug": self.slug,
                "title": self.title,
                "description": self.description,
                "body": self.body,
                "tagList": list(self.tag_list),
                "createdAt": self.created_at,
                "updatedAt": self.updated_at,
                "favorited": self.favorited,
                "favoritesCount": self.favorites_count,
                "author": {
                    "username": self.author.username,
                    "bio": self.author.bio,
                    "image": self.author.image,
                    "following": self.following,
                },
            }
        }


@dataclass(frozen=True)
class DeleteCascadeSnapshot:
    target_articles: int
    target_article_tags: int
    target_favorites: int
    target_comments: int
    sibling_articles: int
    sibling_article_tags: int
    sibling_favorites: int
    sibling_comments: int
    preserved_tags: int
    preserved_follows: int
    preserved_users: int


def assert_article_detail_response(
    res: ApiResponse,
    expected: ExpectedArticleDetail,
    *,
    context: str,
) -> None:
    """Assert GET /api/articles/:slug matches independent contract expectations."""
    status, body, _, _ = res
    if status != 200:
        raise AssertionError(
            f"[{context}] expected HTTP 200: {_safe_response_summary(res)}"
        )
    if sorted(body.keys()) != ["article"]:
        raise AssertionError(
            f"[{context}] unexpected top-level keys {sorted(body.keys())!r} "
            f"(expected ['article']): {_safe_response_summary(res)}"
        )

    article = body["article"]
    if not isinstance(article, dict):
        raise AssertionError(
            f"[{context}] expected article dict, got {type(article).__name__}"
        )
    actual_keys = frozenset(article.keys())
    if actual_keys != EXPECTED_ARTICLE_KEYS:
        raise AssertionError(
            f"[{context}] unexpected article keys {sorted(actual_keys)!r} "
            f"(expected {sorted(EXPECTED_ARTICLE_KEYS)!r})"
        )

    for key, expected_val in (
        ("slug", expected.slug),
        ("title", expected.title),
        ("description", expected.description),
        ("body", expected.body),
        ("createdAt", expected.created_at),
        ("updatedAt", expected.updated_at),
    ):
        if article[key] != expected_val:
            raise AssertionError(
                f"[{context}] article.{key} mismatch: expected {expected_val!r}, "
                f"got {article[key]!r}"
            )

    actual_tags = article["tagList"]
    if not isinstance(actual_tags, list) or actual_tags != expected.tag_list:
        raise AssertionError(
            f"[{context}] article.tagList mismatch: expected {expected.tag_list!r}, "
            f"got {actual_tags!r}"
        )

    actual_favorited = article["favorited"]
    if type(actual_favorited) is not bool or actual_favorited is not expected.favorited:
        raise AssertionError(
            f"[{context}] article.favorited mismatch: expected {expected.favorited!r}, "
            f"got {actual_favorited!r}"
        )

    actual_count = article["favoritesCount"]
    if type(actual_count) is not int or actual_count != expected.favorites_count:
        raise AssertionError(
            f"[{context}] article.favoritesCount mismatch: expected "
            f"{expected.favorites_count!r}, got {actual_count!r}"
        )

    author = article["author"]
    if not isinstance(author, dict):
        raise AssertionError(
            f"[{context}] expected author dict, got {type(author).__name__}"
        )
    actual_author_keys = frozenset(author.keys())
    if actual_author_keys != EXPECTED_AUTHOR_KEYS:
        raise AssertionError(
            f"[{context}] unexpected author keys {sorted(actual_author_keys)!r} "
            f"(expected {sorted(EXPECTED_AUTHOR_KEYS)!r})"
        )
    if author["username"] != expected.author.username:
        raise AssertionError(
            f"[{context}] author.username mismatch: expected "
            f"{expected.author.username!r}, got {author['username']!r}"
        )
    if author["bio"] != expected.author.bio or (
        expected.author.bio is None and author["bio"] is not None
    ):
        raise AssertionError(
            f"[{context}] author.bio mismatch: expected {expected.author.bio!r}, "
            f"got {author['bio']!r}"
        )
    if author["image"] != expected.author.image or (
        expected.author.image is None and author["image"] is not None
    ):
        raise AssertionError(
            f"[{context}] author.image mismatch: expected {expected.author.image!r}, "
            f"got {author['image']!r}"
        )
    actual_following = author["following"]
    if type(actual_following) is not bool or actual_following is not expected.following:
        raise AssertionError(
            f"[{context}] author.following mismatch for {expected.author.username!r}: "
            f"expected {expected.following!r}, got {actual_following!r}"
        )


def assert_unauthorized_401(res: ApiResponse, *, context: str) -> None:
    """Assert invalid or revoked Authorization fails with 401 before 404."""
    status, body, _, _ = res
    if status != 401:
        raise AssertionError(
            f"[{context}] expected HTTP 401 before 404, got {_safe_response_summary(res)}"
        )
    expected_body = {"errors": {"token": ["is invalid"]}}
    if body != expected_body:
        raise AssertionError(
            f"[{context}] unexpected 401 payload: expected {expected_body!r}, "
            f"got {body!r}"
        )


def assert_article_not_found_404(res: ApiResponse, *, context: str) -> None:
    """Assert missing or deleted article returns 404 with standard RealWorld error."""
    status, body, _, _ = res
    if status != 404:
        raise AssertionError(
            f"[{context}] expected HTTP 404, got {_safe_response_summary(res)}"
        )
    expected_body = {"errors": {"article": ["not found"]}}
    if body != expected_body:
        raise AssertionError(
            f"[{context}] unexpected 404 payload: expected {expected_body!r}, "
            f"got {body!r}"
        )


def assert_delete_204_empty(res: ApiResponse, *, context: str) -> None:
    """Assert DELETE returns HTTP 204 with a strictly empty wire body."""
    status, _, raw, _ = res
    if status != 204:
        raise AssertionError(
            f"[{context}] expected HTTP 204, got {_safe_response_summary(res)}"
        )
    if raw != "":
        raise AssertionError(
            f"[{context}] expected empty 204 response body, got {len(raw)} bytes"
        )


def assert_delete_cascade_db_snapshot(
    actual: DeleteCascadeSnapshot,
    *,
    expected_sibling_tags: int,
    expected_sibling_favorites: int,
    expected_sibling_comments: int,
    expected_preserved_tags: int,
    expected_preserved_follows: int,
    expected_preserved_users: int,
    context: str,
) -> None:
    """Assert PostgreSQL cascade removed all target rows and preserved unrelated rows."""
    failures: list[str] = []
    if actual.target_articles != 0:
        failures.append(f"target articles row survived: {actual.target_articles}")
    if actual.target_article_tags != 0:
        failures.append(
            f"target article_tags rows survived cascade: {actual.target_article_tags}"
        )
    if actual.target_favorites != 0:
        failures.append(
            f"target favorites rows survived cascade: {actual.target_favorites}"
        )
    if actual.target_comments != 0:
        failures.append(
            f"target comments rows survived cascade: {actual.target_comments}"
        )
    if actual.sibling_articles != 1:
        failures.append(
            f"sibling article row count changed: expected 1, got {actual.sibling_articles}"
        )
    if actual.sibling_article_tags != expected_sibling_tags:
        failures.append(
            f"sibling article_tags count changed: expected {expected_sibling_tags}, "
            f"got {actual.sibling_article_tags}"
        )
    if actual.sibling_favorites != expected_sibling_favorites:
        failures.append(
            f"sibling favorites count changed: expected {expected_sibling_favorites}, "
            f"got {actual.sibling_favorites}"
        )
    if actual.sibling_comments != expected_sibling_comments:
        failures.append(
            f"sibling comments count changed: expected {expected_sibling_comments}, "
            f"got {actual.sibling_comments}"
        )
    if actual.preserved_tags != expected_preserved_tags:
        failures.append(
            f"tags table rows not preserved: expected {expected_preserved_tags}, "
            f"got {actual.preserved_tags}"
        )
    if actual.preserved_follows != expected_preserved_follows:
        failures.append(
            f"follows rows not preserved: expected {expected_preserved_follows}, "
            f"got {actual.preserved_follows}"
        )
    if actual.preserved_users != expected_preserved_users:
        failures.append(
            f"users rows not preserved: expected {expected_preserved_users}, "
            f"got {actual.preserved_users}"
        )
    if failures:
        raise AssertionError(
            f"[{context}] post-delete PostgreSQL state mismatch: {'; '.join(failures)}"
        )


class ConduitDetailDeleteClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        token: str | None = None,
        auth_header: str | None = None,
    ) -> ApiResponse:
        if token is not None and auth_header is not None:
            raise ValueError("specify at most one of token or auth_header")
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Token {token}"
        elif auth_header is not None:
            headers["Authorization"] = auth_header
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return (
                    resp.status,
                    _try_json(raw),
                    raw,
                    resp.headers.get("Content-Type"),
                )
        except urllib.error.HTTPError as err:
            with err:
                raw = err.read().decode("utf-8")
                content_type = err.headers.get("Content-Type") if err.headers else None
            return err.code, _try_json(raw), raw, content_type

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
        tag_list: list[str],
    ) -> ApiResponse:
        return self.request(
            "POST",
            "/api/articles",
            {
                "article": {
                    "title": title,
                    "description": description,
                    "body": body,
                    "tagList": tag_list,
                }
            },
            token=token,
        )

    def get_article(
        self,
        slug: str,
        *,
        token: str | None = None,
        auth_header: str | None = None,
    ) -> ApiResponse:
        return self.request(
            "GET", f"/api/articles/{slug}", token=token, auth_header=auth_header
        )

    def delete_article(self, token: str, slug: str) -> ApiResponse:
        return self.request("DELETE", f"/api/articles/{slug}", token=token)

    def favorite(self, token: str, slug: str) -> ApiResponse:
        return self.request("POST", f"/api/articles/{slug}/favorite", token=token)

    def unfavorite(self, token: str, slug: str) -> ApiResponse:
        return self.request("DELETE", f"/api/articles/{slug}/favorite", token=token)

    def add_comment(self, token: str, slug: str, body: str) -> ApiResponse:
        return self.request(
            "POST",
            f"/api/articles/{slug}/comments",
            {"comment": {"body": body}},
            token=token,
        )

    def list_comments(self, slug: str, *, token: str | None = None) -> ApiResponse:
        return self.request("GET", f"/api/articles/{slug}/comments", token=token)

    def list_articles(
        self, params: dict[str, str | int], *, token: str | None = None
    ) -> ApiResponse:
        qs = urllib.parse.urlencode(params)
        suffix = f"?{qs}" if qs else ""
        return self.request("GET", f"/api/articles{suffix}", token=token)

    def feed(
        self, params: dict[str, str | int] | None = None, *, token: str | None = None
    ) -> ApiResponse:
        qs = urllib.parse.urlencode(params or {})
        suffix = f"?{qs}" if qs else ""
        return self.request("GET", f"/api/articles/feed{suffix}", token=token)

    def list_tags(self) -> ApiResponse:
        return self.request("GET", "/api/tags")


class PostgresDetailDeleteHelper:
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

    def article_id(self, slug: str) -> int:
        out = self.psql(
            "SELECT id FROM articles WHERE slug = :'slug';",
            {"slug": slug},
        )
        if not out:
            raise RuntimeError(f"article {slug!r} not found in PostgreSQL")
        return int(out)

    def user_id(self, username: str) -> int:
        out = self.psql(
            "SELECT id FROM users WHERE username = :'username';",
            {"username": username},
        )
        if not out:
            raise RuntimeError(f"user {username!r} not found in PostgreSQL")
        return int(out)

    def count_article_rows(self, article_id: int) -> int:
        return int(
            self.psql(
                "SELECT count(*) FROM articles WHERE id = :'id'::bigint;",
                {"id": str(article_id)},
            )
        )

    def count_article_tags_for(self, article_id: int) -> int:
        return int(
            self.psql(
                "SELECT count(*) FROM article_tags WHERE article_id = :'id'::bigint;",
                {"id": str(article_id)},
            )
        )

    def count_favorites_for(self, article_id: int) -> int:
        return int(
            self.psql(
                "SELECT count(*) FROM favorites WHERE article_id = :'id'::bigint;",
                {"id": str(article_id)},
            )
        )

    def count_comments_for(self, article_id: int) -> int:
        return int(
            self.psql(
                "SELECT count(*) FROM comments WHERE article_id = :'id'::bigint;",
                {"id": str(article_id)},
            )
        )

    def count_tags_by_names(self, names: list[str]) -> int:
        total = 0
        for name in dict.fromkeys(names):
            total += int(
                self.psql(
                    "SELECT count(*) FROM tags WHERE name = :'name';",
                    {"name": name},
                )
            )
        return total

    def count_follows_for_followed(self, followed_id: int, follower_ids: list[int]) -> int:
        total = 0
        for follower_id in follower_ids:
            total += int(
                self.psql(
                    """
                    SELECT count(*)
                    FROM follows
                    WHERE follower_id = :'follower_id'::bigint
                      AND followed_id = :'followed_id'::bigint;
                    """,
                    {
                        "follower_id": str(follower_id),
                        "followed_id": str(followed_id),
                    },
                )
            )
        return total

    def count_users_by_usernames(self, usernames: list[str]) -> int:
        total = 0
        for username in usernames:
            total += int(
                self.psql(
                    "SELECT count(*) FROM users WHERE username = :'username';",
                    {"username": username},
                )
            )
        return total

    def snapshot_delete_state(
        self,
        *,
        target_article_id: int,
        sibling_article_id: int,
        tag_names: list[str],
        followed_author_id: int,
        follower_ids: list[int],
        usernames: list[str],
    ) -> DeleteCascadeSnapshot:
        return DeleteCascadeSnapshot(
            target_articles=self.count_article_rows(target_article_id),
            target_article_tags=self.count_article_tags_for(target_article_id),
            target_favorites=self.count_favorites_for(target_article_id),
            target_comments=self.count_comments_for(target_article_id),
            sibling_articles=self.count_article_rows(sibling_article_id),
            sibling_article_tags=self.count_article_tags_for(sibling_article_id),
            sibling_favorites=self.count_favorites_for(sibling_article_id),
            sibling_comments=self.count_comments_for(sibling_article_id),
            preserved_tags=self.count_tags_by_names(tag_names),
            preserved_follows=self.count_follows_for_followed(
                followed_author_id, follower_ids
            ),
            preserved_users=self.count_users_by_usernames(usernames),
        )

    def delete_users_by_usernames(self, usernames: list[str]) -> None:
        for username in usernames:
            self.psql(
                "DELETE FROM users WHERE username = :'username';",
                {"username": username},
            )

    def delete_unreferenced_tags_by_names(self, tag_names: list[str]) -> None:
        for tag_name in tag_names:
            self.psql(
                """
                DELETE FROM tags t
                WHERE t.name = :'tag_name'
                  AND NOT EXISTS (
                    SELECT 1 FROM article_tags at WHERE at.tag_id = t.id
                  );
                """,
                {"tag_name": tag_name},
            )


class ArticleDetailDeleteOracleSensitivityTest(unittest.TestCase):
    """Pure deterministic unit tests proving the oracles catch #271 regressions."""

    def setUp(self) -> None:
        self.author = ExpectedAuthorProfile(
            username="alice_unit",
            bio="Unit bio",
            image="https://example.com/unit/alice.png",
        )
        self.expected_follower_fav = ExpectedArticleDetail(
            slug="unit-article-slug",
            title="Unit Article",
            description="Unit Description",
            body="Unit Body",
            tag_list=["zeta", "alpha", "mid"],
            created_at="2026-04-18T10:00:00.000Z",
            updated_at="2026-04-18T10:00:00.000Z",
            favorited=True,
            favorites_count=2,
            author=self.author,
            following=True,
        )
        self.clean_post_delete = DeleteCascadeSnapshot(
            target_articles=0,
            target_article_tags=0,
            target_favorites=0,
            target_comments=0,
            sibling_articles=1,
            sibling_article_tags=2,
            sibling_favorites=2,
            sibling_comments=2,
            preserved_tags=3,
            preserved_follows=2,
            preserved_users=3,
        )

    @staticmethod
    def _json_response(
        body: dict[str, Any], *, status: int = 200
    ) -> ApiResponse:
        return status, body, json.dumps(body, separators=(",", ":")), "application/json"

    def test_accepts_exact_detail_auth_and_clean_cascade_snapshot(self) -> None:
        assert_article_detail_response(
            self._json_response(self.expected_follower_fav.to_wire()),
            self.expected_follower_fav,
            context="valid-follower-fav",
        )
        assert_unauthorized_401(
            self._json_response({"errors": {"token": ["is invalid"]}}, status=401),
            context="valid-401",
        )
        assert_delete_204_empty((204, {}, "", None), context="valid-204")
        assert_delete_cascade_db_snapshot(
            self.clean_post_delete,
            expected_sibling_tags=2,
            expected_sibling_favorites=2,
            expected_sibling_comments=2,
            expected_preserved_tags=3,
            expected_preserved_follows=2,
            expected_preserved_users=3,
            context="clean-cascade",
        )

    def test_rejects_hardcoded_following_false_on_article_detail(self) -> None:
        mutated = self.expected_follower_fav.to_wire()
        mutated["article"]["author"]["following"] = False
        with self.assertRaises(AssertionError) as ctx:
            assert_article_detail_response(
                self._json_response(mutated),
                self.expected_follower_fav,
                context="hardcoded-following-false",
            )
        msg = str(ctx.exception)
        self.assertIn("author.following mismatch", msg)
        self.assertIn("expected True, got False", msg)

    def test_rejects_reordered_taglist_wrong_null_profile_and_wrong_favorite_state(
        self,
    ) -> None:
        reordered = self.expected_follower_fav.to_wire()
        reordered["article"]["tagList"] = ["alpha", "mid", "zeta"]
        with self.assertRaises(AssertionError) as ctx:
            assert_article_detail_response(
                self._json_response(reordered),
                self.expected_follower_fav,
                context="reordered-tags",
            )
        self.assertIn("article.tagList mismatch", str(ctx.exception))

        null_expected = ExpectedArticleDetail(
            slug="null-profile-slug",
            title="Null Profile",
            description="Desc",
            body="Body",
            tag_list=[],
            created_at="2026-04-18T10:00:00.000Z",
            updated_at="2026-04-18T10:00:00.000Z",
            favorited=False,
            favorites_count=0,
            author=ExpectedAuthorProfile(username="null_u", bio=None, image=None),
            following=False,
        )
        bad_bio = null_expected.to_wire()
        bad_bio["article"]["author"]["bio"] = ""
        with self.assertRaises(AssertionError) as ctx:
            assert_article_detail_response(
                self._json_response(bad_bio),
                null_expected,
                context="empty-string-instead-of-null-bio",
            )
        self.assertIn("author.bio mismatch", str(ctx.exception))

        bad_image = null_expected.to_wire()
        bad_image["article"]["author"]["image"] = ""
        with self.assertRaises(AssertionError) as ctx:
            assert_article_detail_response(
                self._json_response(bad_image),
                null_expected,
                context="empty-string-instead-of-null-image",
            )
        self.assertIn("author.image mismatch", str(ctx.exception))

        bad_favorited = self.expected_follower_fav.to_wire()
        bad_favorited["article"]["favorited"] = False
        with self.assertRaises(AssertionError) as ctx:
            assert_article_detail_response(
                self._json_response(bad_favorited),
                self.expected_follower_fav,
                context="wrong-favorited-flag",
            )
        self.assertIn("article.favorited mismatch", str(ctx.exception))

        bad_count = self.expected_follower_fav.to_wire()
        bad_count["article"]["favoritesCount"] = 1
        with self.assertRaises(AssertionError) as ctx:
            assert_article_detail_response(
                self._json_response(bad_count),
                self.expected_follower_fav,
                context="wrong-favorites-count",
            )
        self.assertIn("article.favoritesCount mismatch", str(ctx.exception))

    def test_rejects_404_instead_of_401_and_non_empty_204_delete_body(self) -> None:
        with self.assertRaises(AssertionError) as ctx:
            assert_unauthorized_401(
                self._json_response({"errors": {"article": ["not found"]}}, status=404),
                context="auth-after-404",
            )
        self.assertIn("expected HTTP 401 before 404", str(ctx.exception))

        with self.assertRaises(AssertionError) as ctx:
            assert_delete_204_empty(
                (204, {}, "{}", "application/json"), context="non-empty-204"
            )
        self.assertIn("expected empty 204 response body", str(ctx.exception))

    def test_rejects_surviving_favorites_or_article_tags_after_delete(self) -> None:
        surviving_cases = [
            (
                "surviving_favorites",
                replace(self.clean_post_delete, target_favorites=1),
                "target favorites rows survived cascade",
            ),
            (
                "surviving_article_tags",
                replace(self.clean_post_delete, target_article_tags=1),
                "target article_tags rows survived cascade",
            ),
            (
                "surviving_comments",
                replace(self.clean_post_delete, target_comments=1),
                "target comments rows survived cascade",
            ),
            (
                "surviving_article",
                replace(self.clean_post_delete, target_articles=1),
                "target articles row survived",
            ),
            (
                "deleted_tags_table_row",
                replace(self.clean_post_delete, preserved_tags=2),
                "tags table rows not preserved",
            ),
            (
                "deleted_sibling_favorites",
                replace(self.clean_post_delete, sibling_favorites=1),
                "sibling favorites count changed",
            ),
        ]
        for label, bad_snapshot, expected_fragment in surviving_cases:
            with self.subTest(case=label):
                with self.assertRaises(AssertionError) as ctx:
                    assert_delete_cascade_db_snapshot(
                        bad_snapshot,
                        expected_sibling_tags=2,
                        expected_sibling_favorites=2,
                        expected_sibling_comments=2,
                        expected_preserved_tags=3,
                        expected_preserved_follows=2,
                        expected_preserved_users=3,
                        context=label,
                    )
                self.assertIn(expected_fragment, str(ctx.exception))


class ArticleDetailAndDeleteRegressionTest(unittest.TestCase):
    client: ConduitDetailDeleteClient
    pg: PostgresDetailDeleteHelper
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitDetailDeleteClient(_env("BASE_URL"))
        cls.pg = PostgresDetailDeleteHelper(_env("PG_CONTAINER"))
        cls.run_uid = secrets.token_hex(4)

    def setUp(self) -> None:
        self._case_uid = secrets.token_hex(4)
        self._created_usernames: list[str] = []
        self._created_tags: list[str] = []
        self.addCleanup(self._cleanup_test_rows)

    def _cleanup_test_rows(self) -> None:
        if self._created_usernames:
            self.pg.delete_users_by_usernames(self._created_usernames)
        if self._created_tags:
            self.pg.delete_unreferenced_tags_by_names(self._created_tags)

    def _prefix(self, label: str) -> str:
        return f"d271_{label}_{self.run_uid}_{self._case_uid}"

    def _track_tag(self, name: str) -> str:
        if name not in self._created_tags:
            self._created_tags.append(name)
        return name

    def _register(
        self,
        label: str,
        *,
        bio: str | None = None,
        image: str | None = None,
    ) -> tuple[ExpectedAuthorProfile, str]:
        username = self._prefix(label)
        email = f"{username}@example.com"
        password = f"pw-271-{label}-{self._case_uid}"
        res = self.client.register(username, email, password)
        self.assertEqual(res[0], 201, f"register failed: {_safe_response_summary(res)}")
        self._created_usernames.append(username)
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
        return ExpectedAuthorProfile(username=username, bio=bio, image=image), token

    def _create_article(
        self,
        token: str,
        *,
        label: str,
        tag_list: list[str],
    ) -> dict[str, Any]:
        res = self.client.create_article(
            token,
            title=f"Detail271 {label} {self._case_uid}",
            description=f"desc {label} {self._case_uid}",
            body=f"body {label} {self._case_uid}",
            tag_list=tag_list,
        )
        self.assertEqual(
            res[0], 201, f"create_article failed: {_safe_response_summary(res)}"
        )
        article = res[1]["article"]
        self.assertIsInstance(article, dict)
        return article

    def test_01_article_detail_multi_viewer_flags_profile_nulls_tag_order_and_auth_401(
        self,
    ) -> None:
        p = self._prefix("view")
        author, author_tok = self._register(
            "author",
            bio=f"Populated bio {self._case_uid}",
            image=f"https://example.com/d271/{self._case_uid}/author.png",
        )
        _follower_fav, follower_fav_tok = self._register("follower_fav")
        non_follower_fav, non_follower_fav_tok = self._register("non_follower_fav")
        _follower_only, follower_only_tok = self._register("follower_only")
        revoked_profile, revoked_tok = self._register("revoked")

        # Non-alphabetical tag order proves `article_tags.position` order is preserved.
        ordered_tags = [
            self._track_tag(f"{p}_zz_first"),
            self._track_tag(f"{p}_aa_second"),
            self._track_tag(f"{p}_mm_third"),
        ]
        created = self._create_article(
            author_tok, label="populated", tag_list=ordered_tags
        )
        slug = created["slug"]

        # Follow edges:
        # - follower_fav -> author
        # - follower_only -> author
        # - author -> non_follower_fav (reverse edge distractor; must NOT flip non_follower_fav)
        for tok, target_user in (
            (follower_fav_tok, author.username),
            (follower_only_tok, author.username),
            (author_tok, non_follower_fav.username),
        ):
            follow_res = self.client.follow(tok, target_user)
            self.assertEqual(
                follow_res[0],
                200,
                f"follow failed: {_safe_response_summary(follow_res)}",
            )

        # Favorites: follower_fav and non_follower_fav (exact favoritesCount = 2).
        for tok in (follower_fav_tok, non_follower_fav_tok):
            fav_res = self.client.favorite(tok, slug)
            self.assertEqual(
                fav_res[0], 200, f"favorite failed: {_safe_response_summary(fav_res)}"
            )

        def expected_for(
            *, favorited: bool, favorites_count: int, following: bool
        ) -> ExpectedArticleDetail:
            return ExpectedArticleDetail(
                slug=slug,
                title=created["title"],
                description=created["description"],
                body=created["body"],
                tag_list=ordered_tags,
                created_at=created["createdAt"],
                updated_at=created["updatedAt"],
                favorited=favorited,
                favorites_count=favorites_count,
                author=author,
                following=following,
            )

        # 1. Guest reader
        assert_article_detail_response(
            self.client.get_article(slug),
            expected_for(favorited=False, favorites_count=2, following=False),
            context="guest-populated",
        )

        # 2. Follower + favoriter reader
        assert_article_detail_response(
            self.client.get_article(slug, token=follower_fav_tok),
            expected_for(favorited=True, favorites_count=2, following=True),
            context="follower-favoriter",
        )

        # 3. Non-follower + favoriter reader (with reverse follow distractor)
        assert_article_detail_response(
            self.client.get_article(slug, token=non_follower_fav_tok),
            expected_for(favorited=True, favorites_count=2, following=False),
            context="non-follower-favoriter",
        )

        # 4. Follower + non-favoriter reader
        assert_article_detail_response(
            self.client.get_article(slug, token=follower_only_tok),
            expected_for(favorited=False, favorites_count=2, following=True),
            context="follower-non-favoriter",
        )

        # 5. Article author: favorited dynamically reflects author's own favorite state
        assert_article_detail_response(
            self.client.get_article(slug, token=author_tok),
            expected_for(favorited=False, favorites_count=2, following=False),
            context="author-not-favorited",
        )
        self.assertEqual(self.client.favorite(author_tok, slug)[0], 200)
        assert_article_detail_response(
            self.client.get_article(slug, token=author_tok),
            expected_for(favorited=True, favorites_count=3, following=False),
            context="author-favorited",
        )
        self.assertEqual(self.client.unfavorite(author_tok, slug)[0], 200)
        assert_article_detail_response(
            self.client.get_article(slug, token=author_tok),
            expected_for(favorited=False, favorites_count=2, following=False),
            context="author-unfavorited",
        )

        # 6. Independent null bio/image and empty tagList: []
        null_author, null_author_tok = self._register("null_author")
        empty_created = self._create_article(
            null_author_tok, label="empty_tags", tag_list=[]
        )
        empty_slug = empty_created["slug"]
        self.assertEqual(
            self.client.follow(follower_only_tok, null_author.username)[0], 200
        )

        def check_null_author_article(
            *,
            expected_bio: str | None,
            expected_image: str | None,
            context_prefix: str,
        ) -> None:
            prof = ExpectedAuthorProfile(
                username=null_author.username,
                bio=expected_bio,
                image=expected_image,
            )
            for label, tok, following in (
                ("guest", None, False),
                ("follower", follower_only_tok, True),
            ):
                assert_article_detail_response(
                    self.client.get_article(empty_slug, token=tok),
                    ExpectedArticleDetail(
                        slug=empty_slug,
                        title=empty_created["title"],
                        description=empty_created["description"],
                        body=empty_created["body"],
                        tag_list=[],
                        created_at=empty_created["createdAt"],
                        updated_at=empty_created["updatedAt"],
                        favorited=False,
                        favorites_count=0,
                        author=prof,
                        following=following,
                    ),
                    context=f"{context_prefix}-{label}",
                )

        # Both bio=null and image=null
        check_null_author_article(
            expected_bio=None,
            expected_image=None,
            context_prefix="both-null-empty-tags",
        )
        # Only bio populated, image still null
        bio_only = f"Bio only {self._case_uid}"
        self.assertEqual(
            self.client.update_user(null_author_tok, {"bio": bio_only})[0], 200
        )
        check_null_author_article(
            expected_bio=bio_only,
            expected_image=None,
            context_prefix="bio-only-image-null",
        )
        # Clear bio to null, populate only image
        img_only = f"https://example.com/d271/{self._case_uid}/img-only.png"
        self.assertEqual(
            self.client.update_user(
                null_author_tok, {"bio": None, "image": img_only}
            )[0],
            200,
        )
        check_null_author_article(
            expected_bio=None,
            expected_image=img_only,
            context_prefix="bio-null-image-only",
        )

        # 7. Invalid and revoked Authorization -> 401 on BOTH existing and missing slugs
        # Control: revoked user's token works before account deletion.
        assert_article_detail_response(
            self.client.get_article(slug, token=revoked_tok),
            expected_for(favorited=False, favorites_count=2, following=False),
            context="before-revocation",
        )
        self.pg.delete_users_by_usernames([revoked_profile.username])

        missing_slug = f"missing-article-{self._case_uid}"
        # Control: guest and valid user get 404 on missing slug.
        assert_article_not_found_404(
            self.client.get_article(missing_slug), context="guest-missing-404"
        )
        assert_article_not_found_404(
            self.client.get_article(missing_slug, token=author_tok),
            context="authed-missing-404",
        )

        for target_label, target_slug in (
            ("existing", slug),
            ("missing", missing_slug),
        ):
            for auth_label, header in (
                ("invalid-jwt", "Token invalid.jwt.value"),
                ("foreign-scheme", "Bearer not-a-conduit-token"),
                ("empty-token", "Token "),
                ("revoked-account", f"Token {revoked_tok}"),
            ):
                assert_unauthorized_401(
                    self.client.get_article(target_slug, auth_header=header),
                    context=f"get-{target_label}-{auth_label}",
                )

    def test_02_full_article_delete_cascade_isolation_and_repeat_404(self) -> None:
        p = self._prefix("del")
        author, author_tok = self._register(
            "del_author",
            bio=f"Delete author bio {self._case_uid}",
            image=f"https://example.com/d271/{self._case_uid}/del-author.png",
        )
        reader_a, reader_a_tok = self._register("del_reader_a")
        reader_b, reader_b_tok = self._register("del_reader_b")

        # Both readers follow author (must survive article deletion).
        self.assertEqual(self.client.follow(reader_a_tok, author.username)[0], 200)
        self.assertEqual(self.client.follow(reader_b_tok, author.username)[0], 200)

        unique_tag = self._track_tag(f"{p}_unique")
        shared_tag = self._track_tag(f"{p}_shared")
        sibling_tag = self._track_tag(f"{p}_sibling")

        target = self._create_article(
            author_tok, label="target", tag_list=[unique_tag, shared_tag]
        )
        sibling = self._create_article(
            author_tok, label="sibling", tag_list=[shared_tag, sibling_tag]
        )
        target_slug = target["slug"]
        sibling_slug = sibling["slug"]

        # Seed active favorites from multiple users on BOTH target and sibling.
        for tok in (author_tok, reader_a_tok, reader_b_tok):
            self.assertEqual(self.client.favorite(tok, target_slug)[0], 200)
        for tok in (reader_a_tok, reader_b_tok):
            self.assertEqual(self.client.favorite(tok, sibling_slug)[0], 200)

        # Seed active comments from multiple users on BOTH target and sibling.
        for tok, text in (
            (author_tok, f"target comment author {self._case_uid}"),
            (reader_a_tok, f"target comment reader_a {self._case_uid}"),
            (reader_b_tok, f"target comment reader_b {self._case_uid}"),
        ):
            self.assertEqual(self.client.add_comment(tok, target_slug, text)[0], 201)

        sibling_comment_ids: list[int] = []
        for tok, text in (
            (author_tok, f"sibling comment author {self._case_uid}"),
            (reader_a_tok, f"sibling comment reader_a {self._case_uid}"),
        ):
            c_res = self.client.add_comment(tok, sibling_slug, text)
            self.assertEqual(c_res[0], 201)
            sibling_comment_ids.append(c_res[1]["comment"]["id"])

        target_id = self.pg.article_id(target_slug)
        sibling_id = self.pg.article_id(sibling_slug)
        author_id = self.pg.user_id(author.username)
        reader_a_id = self.pg.user_id(reader_a.username)
        reader_b_id = self.pg.user_id(reader_b.username)
        all_tags = [unique_tag, shared_tag, sibling_tag]
        all_users = [author.username, reader_a.username, reader_b.username]

        # Pre-delete PostgreSQL verification: all target & sibling rows are active simultaneously.
        before = self.pg.snapshot_delete_state(
            target_article_id=target_id,
            sibling_article_id=sibling_id,
            tag_names=all_tags,
            followed_author_id=author_id,
            follower_ids=[reader_a_id, reader_b_id],
            usernames=all_users,
        )
        self.assertEqual(
            before,
            DeleteCascadeSnapshot(
                target_articles=1,
                target_article_tags=2,
                target_favorites=3,
                target_comments=3,
                sibling_articles=1,
                sibling_article_tags=2,
                sibling_favorites=2,
                sibling_comments=2,
                preserved_tags=3,
                preserved_follows=2,
                preserved_users=3,
            ),
        )

        # Pre-delete GET /api/tags includes all three tags.
        tags_before = self.client.list_tags()
        self.assertEqual(tags_before[0], 200)
        for tag in all_tags:
            self.assertIn(tag, tags_before[1]["tags"])

        # Execute DELETE /api/articles/:slug as author -> 204 with strictly empty body.
        del_res = self.client.delete_article(author_tok, target_slug)
        assert_delete_204_empty(del_res, context="delete-target-article")

        # Direct PostgreSQL verification: full cascade on target + complete preservation elsewhere.
        after = self.pg.snapshot_delete_state(
            target_article_id=target_id,
            sibling_article_id=sibling_id,
            tag_names=all_tags,
            followed_author_id=author_id,
            follower_ids=[reader_a_id, reader_b_id],
            usernames=all_users,
        )
        assert_delete_cascade_db_snapshot(
            after,
            expected_sibling_tags=2,
            expected_sibling_favorites=2,
            expected_sibling_comments=2,
            expected_preserved_tags=3,
            expected_preserved_follows=2,
            expected_preserved_users=3,
            context="post-delete-target-article",
        )

        # HTTP exclusion checks on deleted article
        assert_article_not_found_404(
            self.client.get_article(target_slug), context="deleted-get-guest"
        )
        assert_article_not_found_404(
            self.client.get_article(target_slug, token=reader_a_tok),
            context="deleted-get-reader",
        )
        assert_article_not_found_404(
            self.client.list_comments(target_slug),
            context="deleted-comments-guest",
        )
        assert_article_not_found_404(
            self.client.list_comments(target_slug, token=reader_a_tok),
            context="deleted-comments-reader",
        )

        # Excluded from GET /api/articles?favorited=...
        fav_reader_a = self.client.list_articles(
            {"favorited": reader_a.username}, token=reader_a_tok
        )
        self.assertEqual(fav_reader_a[0], 200)
        self.assertEqual(
            [a["slug"] for a in fav_reader_a[1]["articles"]], [sibling_slug]
        )
        self.assertEqual(fav_reader_a[1]["articlesCount"], 1)

        fav_author = self.client.list_articles(
            {"favorited": author.username}, token=author_tok
        )
        self.assertEqual(fav_author[0], 200)
        self.assertEqual(fav_author[1]["articles"], [])
        self.assertEqual(fav_author[1]["articlesCount"], 0)

        # Excluded from GET /api/articles/feed
        feed_res = self.client.feed(token=reader_a_tok)
        self.assertEqual(feed_res[0], 200)
        self.assertEqual(
            [a["slug"] for a in feed_res[1]["articles"]], [sibling_slug]
        )
        self.assertEqual(feed_res[1]["articlesCount"], 1)

        # GET /api/tags hides unique_tag while preserving shared_tag and sibling_tag
        tags_after = self.client.list_tags()
        self.assertEqual(tags_after[0], 200)
        self.assertNotIn(unique_tag, tags_after[1]["tags"])
        self.assertIn(shared_tag, tags_after[1]["tags"])
        self.assertIn(sibling_tag, tags_after[1]["tags"])

        # Sibling article & its comments remain completely intact over HTTP
        assert_article_detail_response(
            self.client.get_article(sibling_slug, token=reader_a_tok),
            ExpectedArticleDetail(
                slug=sibling_slug,
                title=sibling["title"],
                description=sibling["description"],
                body=sibling["body"],
                tag_list=[shared_tag, sibling_tag],
                created_at=sibling["createdAt"],
                updated_at=sibling["updatedAt"],
                favorited=True,
                favorites_count=2,
                author=author,
                following=True,
            ),
            context="sibling-intact-after-target-delete",
        )
        sib_comments = self.client.list_comments(sibling_slug, token=reader_a_tok)
        self.assertEqual(sib_comments[0], 200)
        self.assertEqual(
            [c["id"] for c in sib_comments[1]["comments"]], sibling_comment_ids
        )

        # Repeat DELETE /api/articles/:slug -> 404
        repeat_del = self.client.delete_article(author_tok, target_slug)
        assert_article_not_found_404(repeat_del, context="repeat-delete-404")


if __name__ == "__main__":
    unittest.main()
