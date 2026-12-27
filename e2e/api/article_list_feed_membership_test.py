"""First-party HTTP regression tests for exact article filter membership and feed paging (#192).

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  python3 -m unittest discover -s e2e/api -p 'article_list_feed_membership_test.py' -v
"""

from __future__ import annotations

import json
import os
import secrets
import unittest
import urllib.error
import urllib.parse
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
    articles = body.get("articles")
    slugs = (
        [a.get("slug") for a in articles if isinstance(a, dict)]
        if isinstance(articles, list)
        else None
    )
    return (
        f"status={status} errors={body.get('errors')!r} "
        f"articlesCount={body.get('articlesCount')!r} slugs={slugs!r}"
    )


class ConduitArticlesClient:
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

    def favorite(self, token: str, slug: str) -> ApiResponse:
        return self.request("POST", f"/api/articles/{slug}/favorite", token=token)

    def list_articles(
        self,
        params: dict[str, str | int],
        *,
        token: str | None = None,
    ) -> ApiResponse:
        qs = urllib.parse.urlencode(params)
        suffix = f"?{qs}" if qs else ""
        return self.request("GET", f"/api/articles{suffix}", token=token)

    def feed(
        self,
        params: dict[str, str | int] | None = None,
        *,
        token: str | None = None,
    ) -> ApiResponse:
        qs = urllib.parse.urlencode(params or {})
        suffix = f"?{qs}" if qs else ""
        return self.request("GET", f"/api/articles/feed{suffix}", token=token)


class ArticleListAndFeedMembershipTest(unittest.TestCase):
    client: ConduitArticlesClient
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitArticlesClient(_env("BASE_URL"))
        cls.run_uid = secrets.token_hex(4)

    def _register(self, label: str) -> tuple[str, str]:
        username = f"m192_{label}_{self.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-192-{label}-{self.run_uid}"
        res = self.client.register(username, email, password)
        self.assertEqual(res[0], 201, f"register failed: {_safe_response_summary(res)}")
        token = res[1]["user"]["token"]
        self.assertIsInstance(token, str)
        self.assertTrue(token)
        return username, token

    def _create_article(
        self, token: str, label: str, tag_list: list[str]
    ) -> str:
        res = self.client.create_article(
            token,
            title=f"Membership {label} {self.run_uid}",
            description=f"desc {label}",
            body=f"body {label}",
            tag_list=tag_list,
        )
        self.assertEqual(
            res[0], 201, f"create_article failed: {_safe_response_summary(res)}"
        )
        slug = res[1]["article"]["slug"]
        self.assertIsInstance(slug, str)
        self.assertTrue(slug)
        return slug

    def _assert_articles_response(
        self,
        res: ApiResponse,
        *,
        expected_slugs: list[str],
        expected_count: int,
    ) -> list[dict[str, Any]]:
        self.assertEqual(
            res[0], 200, f"expected 200: {_safe_response_summary(res)}"
        )
        body = res[1]
        articles = body["articles"]
        self.assertEqual(
            [a["slug"] for a in articles],
            expected_slugs,
            f"wrong ordered slugs: {_safe_response_summary(res)}",
        )
        self.assertEqual(
            body["articlesCount"],
            expected_count,
            f"wrong articlesCount: {_safe_response_summary(res)}",
        )
        return articles

    def test_exact_filter_membership_feed_windows_and_reader_flags(self) -> None:
        # Four distinct accounts:
        # - followed_writer: followed by reader; publishes two articles
        # - other_writer: NOT followed by reader; shares tag and fan with followed_writer
        # - fan: favorites one article from each writer; distinct from reader
        # - reader: follows followed_writer and favorites only followed_writer's newer article
        followed_writer, followed_tok = self._register("followed")
        other_writer, other_tok = self._register("other")
        fan, fan_tok = self._register("fan")
        reader, reader_tok = self._register("reader")

        shared_tag = f"tag192_shared_{self.run_uid}"
        older_only_tag = f"tag192_older_{self.run_uid}"
        newer_only_tag = f"tag192_newer_{self.run_uid}"

        follow_res = self.client.follow(reader_tok, followed_writer)
        self.assertEqual(
            follow_res[0], 200, f"follow failed: {_safe_response_summary(follow_res)}"
        )

        # Create in deterministic sequence; server orders by `created_at DESC, id DESC`,
        # so strictly increasing IDs break any same-timestamp ties with zero sleeps.
        slug_older = self._create_article(
            followed_tok, "older-followed", [shared_tag, older_only_tag]
        )
        slug_newer = self._create_article(
            followed_tok, "newer-followed", [shared_tag, newer_only_tag]
        )
        slug_other = self._create_article(
            other_tok, "other-writer", [shared_tag]
        )

        # Fan favorites slug_older and slug_other; reader favorites ONLY slug_newer.
        for tok, slug in [
            (fan_tok, slug_older),
            (fan_tok, slug_other),
            (reader_tok, slug_newer),
        ]:
            fav = self.client.favorite(tok, slug)
            self.assertEqual(
                fav[0], 200, f"favorite failed: {_safe_response_summary(fav)}"
            )

        # --- GET /api/articles: individual and combined filters ---

        # Tag filter alone returns all three in exact newest-first order.
        tag_items = self._assert_articles_response(
            self.client.list_articles({"tag": shared_tag}, token=reader_tok),
            expected_slugs=[slug_other, slug_newer, slug_older],
            expected_count=3,
        )
        self.assertEqual(
            [
                (a["slug"], a["favorited"], a["favoritesCount"], a["author"]["following"])
                for a in tag_items
            ],
            [
                (slug_other, False, 1, False),
                (slug_newer, True, 1, True),
                (slug_older, False, 1, True),
            ],
        )

        # Same tag filter unauthenticated clears all viewer-scoped flags.
        anon_tag_items = self._assert_articles_response(
            self.client.list_articles({"tag": shared_tag}),
            expected_slugs=[slug_other, slug_newer, slug_older],
            expected_count=3,
        )
        self.assertEqual(
            [
                (a["slug"], a["favorited"], a["favoritesCount"], a["author"]["following"])
                for a in anon_tag_items
            ],
            [
                (slug_other, False, 1, False),
                (slug_newer, False, 1, False),
                (slug_older, False, 1, False),
            ],
        )

        # Author + tag excludes other_writer's article (dropping author when tag is set fails).
        self._assert_articles_response(
            self.client.list_articles(
                {"author": followed_writer, "tag": shared_tag}, token=reader_tok
            ),
            expected_slugs=[slug_newer, slug_older],
            expected_count=2,
        )

        # Tag + favorited=fan returns other_writer and followed_writer's older article.
        # Reader flags remain scoped to reader (neither is favorited by reader; only
        # followed_writer has following=True).
        fan_tag_as_reader = self._assert_articles_response(
            self.client.list_articles(
                {"tag": shared_tag, "favorited": fan}, token=reader_tok
            ),
            expected_slugs=[slug_other, slug_older],
            expected_count=2,
        )
        self.assertEqual(
            [
                (a["slug"], a["favorited"], a["favoritesCount"], a["author"]["following"])
                for a in fan_tag_as_reader
            ],
            [
                (slug_other, False, 1, False),
                (slug_older, False, 1, True),
            ],
        )

        # Combined triple filter: author + tag + favorited.
        # Dropping `author` returns [slug_other, slug_older] (count 2);
        # dropping `favorited` returns [slug_newer, slug_older] (count 2).
        triple_as_reader = self._assert_articles_response(
            self.client.list_articles(
                {
                    "author": followed_writer,
                    "tag": shared_tag,
                    "favorited": fan,
                },
                token=reader_tok,
            ),
            expected_slugs=[slug_older],
            expected_count=1,
        )
        # Reader is distinct from fan: favorited is False for reader, following is True.
        self.assertFalse(triple_as_reader[0]["favorited"])
        self.assertEqual(triple_as_reader[0]["favoritesCount"], 1)
        self.assertTrue(triple_as_reader[0]["author"]["following"])
        self.assertEqual(triple_as_reader[0]["author"]["username"], followed_writer)

        # Same triple filter viewed as fan flips viewer-scoped flags without changing membership.
        triple_as_fan = self._assert_articles_response(
            self.client.list_articles(
                {
                    "author": followed_writer,
                    "tag": shared_tag,
                    "favorited": fan,
                },
                token=fan_tok,
            ),
            expected_slugs=[slug_older],
            expected_count=1,
        )
        self.assertTrue(triple_as_fan[0]["favorited"])
        self.assertEqual(triple_as_fan[0]["favoritesCount"], 1)
        self.assertFalse(triple_as_fan[0]["author"]["following"])

        # Dropping `tag` from triple filter would leak slug_older instead of returning empty.
        self._assert_articles_response(
            self.client.list_articles(
                {
                    "author": followed_writer,
                    "tag": newer_only_tag,
                    "favorited": fan,
                },
                token=reader_tok,
            ),
            expected_slugs=[],
            expected_count=0,
        )

        # Triple filter matching other_writer confirms reader sees following=False, favorited=False.
        other_triple = self._assert_articles_response(
            self.client.list_articles(
                {
                    "author": other_writer,
                    "tag": shared_tag,
                    "favorited": fan,
                },
                token=reader_tok,
            ),
            expected_slugs=[slug_other],
            expected_count=1,
        )
        self.assertFalse(other_triple[0]["favorited"])
        self.assertFalse(other_triple[0]["author"]["following"])
        self.assertEqual(other_triple[0]["author"]["username"], other_writer)

        # List route one-item pagination windows + empty window beyond the end.
        self._assert_articles_response(
            self.client.list_articles(
                {"tag": shared_tag, "limit": 1, "offset": 0}, token=reader_tok
            ),
            expected_slugs=[slug_other],
            expected_count=3,
        )
        self._assert_articles_response(
            self.client.list_articles(
                {"tag": shared_tag, "limit": 1, "offset": 1}, token=reader_tok
            ),
            expected_slugs=[slug_newer],
            expected_count=3,
        )
        self._assert_articles_response(
            self.client.list_articles(
                {"tag": shared_tag, "limit": 1, "offset": 2}, token=reader_tok
            ),
            expected_slugs=[slug_older],
            expected_count=3,
        )
        self._assert_articles_response(
            self.client.list_articles(
                {"tag": shared_tag, "limit": 1, "offset": 3}, token=reader_tok
            ),
            expected_slugs=[],
            expected_count=3,
        )

        # --- GET /api/articles/feed: exact order, one-item windows, empty tail, reader flags ---

        # Full feed for reader contains only followed_writer's two articles, newest first.
        full_feed = self._assert_articles_response(
            self.client.feed(token=reader_tok),
            expected_slugs=[slug_newer, slug_older],
            expected_count=2,
        )
        self.assertEqual(
            [
                (a["slug"], a["favorited"], a["favoritesCount"], a["author"]["following"])
                for a in full_feed
            ],
            [
                (slug_newer, True, 1, True),
                (slug_older, False, 1, True),
            ],
        )

        # First one-item feed window: must return slug_newer with total 2.
        feed_page_0 = self._assert_articles_response(
            self.client.feed({"limit": 1, "offset": 0}, token=reader_tok),
            expected_slugs=[slug_newer],
            expected_count=2,
        )
        self.assertTrue(feed_page_0[0]["favorited"])
        self.assertEqual(feed_page_0[0]["favoritesCount"], 1)
        self.assertTrue(feed_page_0[0]["author"]["following"])

        # Second one-item feed window: must advance to slug_older (repeating slug_newer fails).
        feed_page_1 = self._assert_articles_response(
            self.client.feed({"limit": 1, "offset": 1}, token=reader_tok),
            expected_slugs=[slug_older],
            expected_count=2,
        )
        self.assertFalse(feed_page_1[0]["favorited"])
        self.assertEqual(feed_page_1[0]["favoritesCount"], 1)
        self.assertTrue(feed_page_1[0]["author"]["following"])

        # Empty window beyond the end of the feed preserves articlesCount == 2.
        self._assert_articles_response(
            self.client.feed({"limit": 1, "offset": 2}, token=reader_tok),
            expected_slugs=[],
            expected_count=2,
        )

        # Account following nobody receives an empty feed.
        self._assert_articles_response(
            self.client.feed(token=fan_tok),
            expected_slugs=[],
            expected_count=0,
        )

        # Unauthenticated feed request is rejected with 401.
        anon_feed = self.client.feed()
        self.assertEqual(
            anon_feed[0], 401, f"expected 401 on anon feed: {_safe_response_summary(anon_feed)}"
        )
        self.assertEqual(
            anon_feed[1].get("errors"),
            {"token": ["is missing"]},
            f"unexpected 401 body: {_safe_response_summary(anon_feed)}",
        )

    def test_pagination_offset_bounds_prevent_wrapping_on_list_and_feed(self) -> None:
        writer, writer_tok = self._register("off_writer")
        _reader, reader_tok = self._register("off_reader")
        tag = f"tag189_{self.run_uid}"

        follow_res = self.client.follow(reader_tok, writer)
        self.assertEqual(
            follow_res[0], 200, f"follow failed: {_safe_response_summary(follow_res)}"
        )

        slug_first = self._create_article(writer_tok, "offset-first", [tag])
        slug_second = self._create_article(writer_tok, "offset-second", [tag])

        # Non-empty first page control + negative normalization + fractional truncation.
        self._assert_articles_response(
            self.client.list_articles({"tag": tag, "offset": 0}, token=reader_tok),
            expected_slugs=[slug_second, slug_first],
            expected_count=2,
        )
        self._assert_articles_response(
            self.client.list_articles({"tag": tag, "offset": -5}, token=reader_tok),
            expected_slugs=[slug_second, slug_first],
            expected_count=2,
        )
        self._assert_articles_response(
            self.client.list_articles({"tag": tag, "offset": "1.9"}, token=reader_tok),
            expected_slugs=[slug_first],
            expected_count=2,
        )
        self._assert_articles_response(
            self.client.feed({"offset": 0}, token=reader_tok),
            expected_slugs=[slug_second, slug_first],
            expected_count=2,
        )
        self._assert_articles_response(
            self.client.feed({"offset": -5}, token=reader_tok),
            expected_slugs=[slug_second, slug_first],
            expected_count=2,
        )
        self._assert_articles_response(
            self.client.feed({"offset": "1.9"}, token=reader_tok),
            expected_slugs=[slug_first],
            expected_count=2,
        )

        # Max signed 32-bit Int offset (2147483647) is accepted on both routes with
        # an empty slice and exact articlesCount (never negative SQL offset or page 1 replay).
        self._assert_articles_response(
            self.client.list_articles({"tag": tag, "offset": 2147483647}, token=reader_tok),
            expected_slugs=[],
            expected_count=2,
        )
        self._assert_articles_response(
            self.client.feed({"offset": 2147483647}, token=reader_tok),
            expected_slugs=[],
            expected_count=2,
        )

        # Offsets >= 2147483648 are rejected with 400 mentioning "offset" on both routes.
        for bad_offset in ("2147483648", "4294967296", "1e20"):
            list_res = self.client.list_articles(
                {"tag": tag, "offset": bad_offset}, token=reader_tok
            )
            self.assertEqual(
                list_res[0],
                400,
                f"expected 400 for list offset={bad_offset}: {_safe_response_summary(list_res)} raw={list_res[2]!r}",
            )
            self.assertIn(
                "offset",
                list_res[2].lower(),
                f"expected 'offset' in list 400 body for {bad_offset}: {list_res[2]!r}",
            )

            feed_res = self.client.feed({"offset": bad_offset}, token=reader_tok)
            self.assertEqual(
                feed_res[0],
                400,
                f"expected 400 for feed offset={bad_offset}: {_safe_response_summary(feed_res)} raw={feed_res[2]!r}",
            )
            self.assertIn(
                "offset",
                feed_res[2].lower(),
                f"expected 'offset' in feed 400 body for {bad_offset}: {feed_res[2]!r}",
            )


if __name__ == "__main__":
    unittest.main()
