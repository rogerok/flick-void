"""First-party HTTP/PostgreSQL regression tests for GET /api/tags semantics (#264).

Verifies:
1. Empty response `{"tags":[]}` with `Content-Type: application/json` when no active
   `article_tags` links exist — including when orphan rows remain in `tags`.
2. Deduplication (a tag linked to multiple articles appears exactly once).
3. Popularity ranking (`COUNT(*) DESC`) and deterministic tie-breaking (`t.name ASC`)
   on a controlled tag set that defeats `t.name ASC`, `t.name DESC`, `COUNT(*) ASC`,
   `COUNT(*) DESC, t.name DESC`, `t.id ASC`, and `t.id DESC`.
4. Disappearance of a tag from `GET /api/tags` once its last article clears
   `tagList: []` via `PUT`, replaces tags via `PUT`, or is deleted via `DELETE`,
   and immediate reappearance when that previously orphaned tag is linked again.
5. Identical `200` JSON responses across absent, valid, invalid, and malformed
   `Authorization` headers.
6. Pure deterministic unit tests proving the assertion oracle rejects broken
   `Articles.all_tags` outputs (orphan leaks, duplicate tags, inverted popularity,
   inverted tie-breaking, alphabetical-only sorting, and `t.id` tie-breakers).

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  PG_CONTAINER=void-conduit-api-reg-db \
  python3 -m unittest discover -s e2e/api -p 'tags_test.py' -v
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import unittest
import urllib.error
import urllib.request
from typing import Any

ApiResponse = tuple[int, dict[str, Any], str, str | None]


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


def _media_type(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def _safe_response_summary(res: ApiResponse) -> str:
    """Format an HTTP response for assertions without leaking tokens or credentials."""
    status, body, _, content_type = res
    tags = body.get("tags")
    tags_preview: Any = None
    if isinstance(tags, list):
        tags_preview = tags[:12]
    return (
        f"status={status} content_type={content_type!r} "
        f"keys={sorted(body.keys())!r} errors={body.get('errors')!r} "
        f"tags={tags_preview!r}"
    )


def assert_tags_response(
    res: ApiResponse,
    expected_tags: list[str],
    *,
    context: str,
    expected_raw: str | None = None,
) -> None:
    """Assert GET /api/tags matches exact HTTP status, Content-Type, envelope, and order."""
    status, body, raw, content_type = res
    if status != 200:
        raise AssertionError(
            f"[{context}] expected HTTP 200: {_safe_response_summary(res)}"
        )
    if _media_type(content_type) != "application/json":
        raise AssertionError(
            f"[{context}] expected Content-Type application/json, got {content_type!r} "
            f"({_safe_response_summary(res)})"
        )
    if sorted(body.keys()) != ["tags"]:
        raise AssertionError(
            f"[{context}] unexpected top-level keys {sorted(body.keys())!r} "
            f"(expected ['tags']): {_safe_response_summary(res)}"
        )
    tags = body["tags"]
    if not isinstance(tags, list):
        raise AssertionError(
            f"[{context}] expected tags list, got {type(tags).__name__}: "
            f"{_safe_response_summary(res)}"
        )
    non_strings = [item for item in tags if type(item) is not str]
    if non_strings:
        raise AssertionError(
            f"[{context}] expected all tag items to be strings, found {non_strings!r}"
        )

    seen: set[str] = set()
    duplicates: list[str] = []
    for item in tags:
        if item in seen and item not in duplicates:
            duplicates.append(item)
        seen.add(item)
    if duplicates:
        raise AssertionError(
            f"[{context}] duplicate tags returned {duplicates!r} "
            f"(possible missing GROUP BY): got {tags!r}"
        )

    if tags != expected_tags:
        expected_set = set(expected_tags)
        actual_set = set(tags)
        unexpected = [t for t in tags if t not in expected_set]
        missing = [t for t in expected_tags if t not in actual_set]
        detail_parts = [f"expected {expected_tags!r}, got {tags!r}"]
        if unexpected:
            detail_parts.append(f"unexpected/orphan tags={unexpected!r}")
        if missing:
            detail_parts.append(f"missing expected tags={missing!r}")
        if not unexpected and not missing:
            detail_parts.append("ranking/tie-break order mismatch")
        raise AssertionError(f"[{context}] tag list mismatch: {'; '.join(detail_parts)}")

    if expected_raw is not None and raw != expected_raw:
        raise AssertionError(
            f"[{context}] raw JSON wire body mismatch: expected {expected_raw!r}, got {raw!r}"
        )


def assert_tags_auth_invariance(
    responses: dict[str, ApiResponse],
    expected_tags: list[str],
    *,
    context: str,
    expected_raw: str | None = None,
) -> None:
    """Assert GET /api/tags returns identical JSON regardless of Authorization header."""
    if not responses:
        raise AssertionError(f"[{context}] expected at least one auth variant response")
    baseline_label: str | None = None
    baseline_raw: str | None = None
    for label, res in responses.items():
        assert_tags_response(
            res,
            expected_tags,
            context=f"{context} (auth={label})",
            expected_raw=expected_raw,
        )
        raw = res[2]
        if baseline_raw is None:
            baseline_label = label
            baseline_raw = raw
        elif raw != baseline_raw:
            raise AssertionError(
                f"[{context}] GET /api/tags raw JSON differed between auth={baseline_label!r} "
                f"and auth={label!r}: {baseline_raw!r} != {raw!r}"
            )


class ConduitTagsClient:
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
                return resp.status, _try_json(raw), raw, resp.headers.get("Content-Type")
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

    def update_article(
        self,
        token: str,
        slug: str,
        article_fields: dict[str, Any],
    ) -> ApiResponse:
        return self.request(
            "PUT",
            f"/api/articles/{slug}",
            {"article": article_fields},
            token=token,
        )

    def delete_article(self, token: str, slug: str) -> ApiResponse:
        return self.request("DELETE", f"/api/articles/{slug}", token=token)

    def list_tags(self, *, auth_header: str | None = None) -> ApiResponse:
        return self.request("GET", "/api/tags", auth_header=auth_header)


class PostgresTagsHelper:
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

    def count_active_article_tag_links(self) -> int:
        return int(self.psql("SELECT count(*) FROM article_tags;"))

    def count_tags_by_name(self, name: str) -> int:
        return int(
            self.psql(
                "SELECT count(*) FROM tags WHERE name = :'name';",
                {"name": name},
            )
        )

    def tag_id_by_name(self, name: str) -> int | None:
        out = self.psql(
            "SELECT id FROM tags WHERE name = :'name';",
            {"name": name},
        )
        return int(out) if out else None

    def count_article_tag_links_by_tag_name(self, tag_name: str) -> int:
        return int(
            self.psql(
                """
                SELECT count(*)
                FROM article_tags at
                JOIN tags t ON t.id = at.tag_id
                WHERE t.name = :'tag_name';
                """,
                {"tag_name": tag_name},
            )
        )

    def insert_orphan_tag(self, name: str) -> int:
        out = self.psql(
            "INSERT INTO tags (name) VALUES (:'name') RETURNING id;",
            {"name": name},
        )
        return int(out)

    @staticmethod
    def _validate_identifier(name: str) -> str:
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
            raise ValueError(f"unsafe SQL identifier: {name!r}")
        return name

    def snapshot_and_clear_article_tags(self, backup_table: str) -> None:
        table = self._validate_identifier(backup_table)
        self.psql(
            f"""
            BEGIN;
            DROP TABLE IF EXISTS {table};
            CREATE TABLE {table} AS
              SELECT article_id, tag_id, position FROM article_tags;
            DELETE FROM article_tags;
            COMMIT;
            """
        )

    def restore_article_tags(self, backup_table: str) -> None:
        table = self._validate_identifier(backup_table)
        self.psql(
            f"""
            BEGIN;
            INSERT INTO article_tags (article_id, tag_id, position)
            SELECT b.article_id, b.tag_id, b.position
            FROM {table} b
            JOIN articles a ON a.id = b.article_id
            JOIN tags t ON t.id = b.tag_id
            ON CONFLICT (article_id, tag_id) DO NOTHING;
            DROP TABLE IF EXISTS {table};
            COMMIT;
            """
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


class TagsOracleSensitivityTest(unittest.TestCase):
    """Pure deterministic unit tests proving the oracle rejects broken Articles.all_tags outputs."""

    def setUp(self) -> None:
        # Simulated tags table rows with deliberate IDs and names:
        # - orphan has lowest id and earliest name, count = 0
        # - top3 has highest count (3) and alphabetically last name
        # - count=2 tie has id(tie2_b) < id(tie2_a) (defeats ORDER BY COUNT(*) DESC, t.id ASC)
        # - count=1 tie has id(tie1_a) < id(tie1_b) (defeats ORDER BY COUNT(*) DESC, t.id DESC)
        self.orphan = "t_00_orphan"
        self.top3 = "t_zz_pop3"
        self.tie2_a = "t_mm_tie2_a"
        self.tie2_b = "t_mm_tie2_b"
        self.tie1_a = "t_aa_tie1_a"
        self.tie1_b = "t_bb_tie1_b"
        self.expected_ranked = [
            self.top3,
            self.tie2_a,
            self.tie2_b,
            self.tie1_a,
            self.tie1_b,
        ]
        # (tag_id, name, active_link_count)
        self.rows = [
            (1, self.orphan, 0),
            (2, self.tie2_b, 2),
            (3, self.tie2_a, 2),
            (4, self.tie1_a, 1),
            (5, self.tie1_b, 1),
            (6, self.top3, 3),
        ]

    @staticmethod
    def _response(
        tags: list[Any],
        *,
        status: int = 200,
        content_type: str | None = "application/json",
        extra_keys: dict[str, Any] | None = None,
    ) -> ApiResponse:
        body: dict[str, Any] = {"tags": tags}
        if extra_keys:
            body.update(extra_keys)
        return status, body, json.dumps(body, separators=(",", ":")), content_type

    def test_accepts_exact_empty_and_ranked_responses(self) -> None:
        empty_res = self._response([])
        assert_tags_response(
            empty_res, [], context="empty", expected_raw='{"tags":[]}'
        )
        ranked_res = self._response(self.expected_ranked)
        assert_tags_response(ranked_res, self.expected_ranked, context="ranked")
        assert_tags_auth_invariance(
            {
                "absent": ranked_res,
                "valid": self._response(self.expected_ranked),
                "invalid": self._response(self.expected_ranked),
            },
            self.expected_ranked,
            context="auth-parity",
        )

    def test_rejects_orphan_tag_leak_when_join_article_tags_omitted(self) -> None:
        # Empty active links, but orphan leaked from `SELECT t.name FROM tags t`
        leaked_empty = self._response([self.orphan])
        with self.assertRaises(AssertionError) as ctx:
            assert_tags_response(
                leaked_empty, [], context="empty-orphan", expected_raw='{"tags":[]}'
            )
        self.assertIn("unexpected/orphan tags=['t_00_orphan']", str(ctx.exception))

        # Populated ranking with LEFT JOIN leaking orphan at the end
        leaked_populated = self._response(self.expected_ranked + [self.orphan])
        with self.assertRaises(AssertionError) as ctx:
            assert_tags_response(
                leaked_populated, self.expected_ranked, context="pop-orphan"
            )
        self.assertIn("unexpected/orphan tags=['t_00_orphan']", str(ctx.exception))

    def test_rejects_duplicate_tags_when_group_by_omitted(self) -> None:
        duplicated = [
            name for _tid, name, count in self.rows if count > 0 for _ in range(count)
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_tags_response(
                self._response(duplicated), self.expected_ranked, context="no-group-by"
            )
        self.assertIn("duplicate tags returned", str(ctx.exception))
        self.assertIn("GROUP BY", str(ctx.exception))

    def test_rejects_inverted_popularity_order(self) -> None:
        # Broken: ORDER BY COUNT(*) ASC, t.name ASC
        inverted_count = [
            name
            for _tid, name, _cnt in sorted(
                (r for r in self.rows if r[2] > 0), key=lambda r: (r[2], r[1])
            )
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_tags_response(
                self._response(inverted_count),
                self.expected_ranked,
                context="count-asc",
            )
        self.assertIn("ranking/tie-break order mismatch", str(ctx.exception))

    def test_rejects_inverted_tie_break_order(self) -> None:
        # Broken: ORDER BY COUNT(*) DESC, t.name DESC
        inverted_tie = [
            self.top3,
            self.tie2_b,
            self.tie2_a,
            self.tie1_b,
            self.tie1_a,
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_tags_response(
                self._response(inverted_tie),
                self.expected_ranked,
                context="name-desc-tie",
            )
        self.assertIn("ranking/tie-break order mismatch", str(ctx.exception))

    def test_rejects_name_only_orders_and_id_tie_breakers(self) -> None:
        active = [r for r in self.rows if r[2] > 0]
        broken_orders = {
            "name_asc": [r[1] for r in sorted(active, key=lambda r: r[1])],
            "name_desc": [r[1] for r in sorted(active, key=lambda r: r[1], reverse=True)],
            "count_desc_id_asc": [
                r[1] for r in sorted(active, key=lambda r: (-r[2], r[0]))
            ],
            "count_desc_id_desc": [
                r[1] for r in sorted(active, key=lambda r: (-r[2], -r[0]))
            ],
        }
        for label, broken in broken_orders.items():
            with self.subTest(order=label):
                with self.assertRaises(AssertionError) as ctx:
                    assert_tags_response(
                        self._response(broken),
                        self.expected_ranked,
                        context=f"broken-{label}",
                    )
                self.assertIn("ranking/tie-break order mismatch", str(ctx.exception))

    def test_rejects_bad_status_content_type_envelope_and_auth_divergence(self) -> None:
        with self.assertRaises(AssertionError):
            assert_tags_response(
                self._response([], status=401), [], context="bad-status"
            )
        with self.assertRaises(AssertionError):
            assert_tags_response(
                self._response([], content_type="text/plain"), [], context="bad-ct"
            )
        with self.assertRaises(AssertionError):
            assert_tags_response(
                self._response([], extra_keys={"extra": 1}), [], context="extra-key"
            )
        with self.assertRaises(AssertionError):
            assert_tags_response(
                self._response([1]), [], context="non-string-item"
            )
        with self.assertRaises(AssertionError):
            assert_tags_auth_invariance(
                {
                    "absent": (200, {"tags": []}, '{"tags":[]}', "application/json"),
                    "valid": (200, {"tags": []}, '{ "tags": [] }', "application/json"),
                },
                [],
                context="raw-mismatch",
            )


class TagsApiRegressionTest(unittest.TestCase):
    client: ConduitTagsClient
    pg: PostgresTagsHelper
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitTagsClient(_env("BASE_URL"))
        cls.pg = PostgresTagsHelper(_env("PG_CONTAINER"))
        cls.run_uid = secrets.token_hex(4)

    def setUp(self) -> None:
        self._case_uid = secrets.token_hex(4)
        self._backup_table = f"void_tags264_saved_{self.run_uid}_{self._case_uid}"
        self._created_usernames: list[str] = []
        self._created_tags: list[str] = []

        # Register restore FIRST so unittest LIFO cleanup deletes this test's
        # users/articles/tags BEFORE restoring pre-existing article_tags rows.
        self.pg.snapshot_and_clear_article_tags(self._backup_table)
        self.addCleanup(self.pg.restore_article_tags, self._backup_table)
        self.addCleanup(self._cleanup_test_rows)

    def _cleanup_test_rows(self) -> None:
        if self._created_usernames:
            self.pg.delete_users_by_usernames(self._created_usernames)
        if self._created_tags:
            self.pg.delete_unreferenced_tags_by_names(self._created_tags)

    def _prefix(self, label: str) -> str:
        return f"t264_{label}_{self.run_uid}_{self._case_uid}"

    def _track_tag(self, name: str) -> str:
        self._created_tags.append(name)
        return name

    def _register(self, label: str) -> tuple[str, str]:
        username = self._prefix(label)
        email = f"{username}@example.com"
        password = f"pw-264-{label}-{self._case_uid}"
        res = self.client.register(username, email, password)
        self.assertEqual(res[0], 201, f"register failed: {_safe_response_summary(res)}")
        self._created_usernames.append(username)
        token = res[1]["user"]["token"]
        self.assertIsInstance(token, str)
        self.assertTrue(token)
        return username, token

    def _create_article(
        self, token: str, label: str, tag_list: list[str]
    ) -> str:
        res = self.client.create_article(
            token,
            title=f"Tags264 {label} {self._case_uid}",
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

    def test_01_empty_response_with_no_active_links_and_orphan_tags(self) -> None:
        p = self._prefix("empty")
        _, token = self._register("owner")

        # 1. Truly empty article_tags table returns exact {"tags":[]}.
        self.assertEqual(self.pg.count_active_article_tag_links(), 0)
        assert_tags_response(
            self.client.list_tags(),
            [],
            context="empty-initial",
            expected_raw='{"tags":[]}',
        )

        # 2. Seed orphan tags both directly in `tags` and via create+delete article.
        direct_orphan = self._track_tag(f"{p}_00_direct_orphan")
        api_orphan = self._track_tag(f"{p}_01_api_orphan")
        self.pg.insert_orphan_tag(direct_orphan)

        slug = self._create_article(token, "ephemeral", [api_orphan])
        assert_tags_response(
            self.client.list_tags(),
            [api_orphan],
            context="single-active-tag-excludes-direct-orphan",
        )
        del_res = self.client.delete_article(token, slug)
        self.assertEqual(
            del_res[0], 204, f"delete_article failed: {_safe_response_summary(del_res)}"
        )

        # Confirm both orphan rows remain in `tags` while zero `article_tags` links exist.
        self.assertEqual(self.pg.count_tags_by_name(direct_orphan), 1)
        self.assertEqual(self.pg.count_tags_by_name(api_orphan), 1)
        self.assertEqual(self.pg.count_active_article_tag_links(), 0)

        # 3. Absent, valid, and invalid Authorization all return exact {"tags":[]}.
        assert_tags_auth_invariance(
            {
                "absent": self.client.list_tags(),
                "valid": self.client.list_tags(auth_header=f"Token {token}"),
                "invalid_token": self.client.list_tags(
                    auth_header="Token invalid.jwt.value"
                ),
                "foreign_scheme": self.client.list_tags(
                    auth_header="Bearer not-a-conduit-token"
                ),
            },
            [],
            context="empty-with-orphans",
            expected_raw='{"tags":[]}',
        )

    def test_02_deduplication_popularity_ranking_tie_breaking_and_auth_invariance(
        self,
    ) -> None:
        p = self._prefix("rank")
        _, token = self._register("rank_author")

        # Carefully chosen names & insertion order so every broken SQL variant fails:
        # - orphan: alphabetically first, lowest id, 0 active links
        # - top3: alphabetically last, count 3
        # - tie2_b inserted before tie2_a (id(tie2_b) < id(tie2_a)), both count 2
        # - tie1_a inserted before tie1_b (id(tie1_a) < id(tie1_b)), both count 1
        orphan = self._track_tag(f"{p}_00_orphan")
        tie1_a = self._track_tag(f"{p}_aa_tie1_a")
        tie1_b = self._track_tag(f"{p}_bb_tie1_b")
        tie2_a = self._track_tag(f"{p}_mm_tie2_a")
        tie2_b = self._track_tag(f"{p}_mm_tie2_b")
        top3 = self._track_tag(f"{p}_zz_pop3")

        # Create and delete an article so `orphan` exists in `tags` with 0 active links.
        orphan_slug = self._create_article(token, "orphan_seed", [orphan])
        del_res = self.client.delete_article(token, orphan_slug)
        self.assertEqual(
            del_res[0], 204, f"delete orphan seed failed: {_safe_response_summary(del_res)}"
        )

        # Create 3 articles in controlled order to establish tag IDs and link counts.
        self._create_article(token, "art1", [tie2_b, tie1_a, top3])
        self._create_article(token, "art2", [tie2_a, tie1_b, top3])
        self._create_article(token, "art3", [tie2_b, tie2_a, top3])

        # Confirm DB preconditions: tag IDs defeat both `t.id ASC` and `t.id DESC` tie-breaks.
        orphan_id = self.pg.tag_id_by_name(orphan)
        tie2_a_id = self.pg.tag_id_by_name(tie2_a)
        tie2_b_id = self.pg.tag_id_by_name(tie2_b)
        tie1_a_id = self.pg.tag_id_by_name(tie1_a)
        tie1_b_id = self.pg.tag_id_by_name(tie1_b)
        self.assertIsNotNone(orphan_id)
        self.assertIsNotNone(tie2_a_id)
        self.assertIsNotNone(tie2_b_id)
        self.assertIsNotNone(tie1_a_id)
        self.assertIsNotNone(tie1_b_id)
        assert (
            orphan_id is not None
            and tie2_a_id is not None
            and tie2_b_id is not None
            and tie1_a_id is not None
            and tie1_b_id is not None
        )
        self.assertLess(tie2_b_id, tie2_a_id)
        self.assertLess(tie1_a_id, tie1_b_id)

        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(orphan), 0)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(top3), 3)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(tie2_a), 2)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(tie2_b), 2)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(tie1_a), 1)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(tie1_b), 1)

        expected = [top3, tie2_a, tie2_b, tie1_a, tie1_b]
        assert_tags_auth_invariance(
            {
                "absent": self.client.list_tags(),
                "valid": self.client.list_tags(auth_header=f"Token {token}"),
                "invalid_token": self.client.list_tags(
                    auth_header="Token invalid.jwt.value"
                ),
                "foreign_scheme": self.client.list_tags(
                    auth_header="Bearer not-a-conduit-token"
                ),
            },
            expected,
            context="ranked-dedup-auth-invariance",
        )

    def test_03_tag_disappearance_on_clear_replace_delete_and_reappearance_on_relink(
        self,
    ) -> None:
        p = self._prefix("life")
        _, token = self._register("life_author")

        tag_clear = self._track_tag(f"{p}_a_clear")
        tag_shared = self._track_tag(f"{p}_b_shared")
        tag_replace = self._track_tag(f"{p}_c_replace")

        slug_a = self._create_article(token, "art_a", [tag_clear, tag_shared])
        slug_b = self._create_article(token, "art_b", [tag_shared])

        # Initial: tag_shared (2) > tag_clear (1).
        assert_tags_response(
            self.client.list_tags(),
            [tag_shared, tag_clear],
            context="lifecycle-initial",
        )

        # 1) Clear tagList: [] on article A -> tag_clear disappears, tag_shared stays (count 1).
        upd_clear = self.client.update_article(token, slug_a, {"tagList": []})
        self.assertEqual(
            upd_clear[0], 200, f"clear tagList failed: {_safe_response_summary(upd_clear)}"
        )
        self.assertEqual(upd_clear[1]["article"]["tagList"], [])
        self.assertEqual(self.pg.count_tags_by_name(tag_clear), 1)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(tag_clear), 0)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(tag_shared), 1)
        assert_tags_response(
            self.client.list_tags(),
            [tag_shared],
            context="after-put-clear-empty",
        )

        # 2) Replace tagList on article B -> tag_shared disappears, tag_replace appears.
        upd_replace = self.client.update_article(
            token, slug_b, {"tagList": [tag_replace]}
        )
        self.assertEqual(
            upd_replace[0],
            200,
            f"replace tagList failed: {_safe_response_summary(upd_replace)}",
        )
        self.assertEqual(upd_replace[1]["article"]["tagList"], [tag_replace])
        self.assertEqual(self.pg.count_tags_by_name(tag_shared), 1)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(tag_shared), 0)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(tag_replace), 1)
        assert_tags_response(
            self.client.list_tags(),
            [tag_replace],
            context="after-put-replace",
        )

        # 3) Delete article B -> tag_replace disappears, GET /api/tags returns {"tags":[]}.
        del_b = self.client.delete_article(token, slug_b)
        self.assertEqual(
            del_b[0], 204, f"delete article B failed: {_safe_response_summary(del_b)}"
        )
        self.assertEqual(self.pg.count_tags_by_name(tag_clear), 1)
        self.assertEqual(self.pg.count_tags_by_name(tag_shared), 1)
        self.assertEqual(self.pg.count_tags_by_name(tag_replace), 1)
        self.assertEqual(self.pg.count_active_article_tag_links(), 0)
        assert_tags_response(
            self.client.list_tags(),
            [],
            context="after-delete-last-article",
            expected_raw='{"tags":[]}',
        )

        # 4) Re-link previously orphaned tags -> immediate reappearance, reusing tag rows.
        clear_id_before = self.pg.tag_id_by_name(tag_clear)
        shared_id_before = self.pg.tag_id_by_name(tag_shared)
        replace_id_before = self.pg.tag_id_by_name(tag_replace)
        self.assertIsNotNone(clear_id_before)
        self.assertIsNotNone(shared_id_before)
        self.assertIsNotNone(replace_id_before)

        self._create_article(token, "art_relink_1", [tag_shared, tag_clear])
        assert_tags_response(
            self.client.list_tags(),
            [tag_clear, tag_shared],
            context="after-relink-orphans-tie-asc",
        )
        self.assertEqual(self.pg.tag_id_by_name(tag_clear), clear_id_before)
        self.assertEqual(self.pg.tag_id_by_name(tag_shared), shared_id_before)

        self._create_article(token, "art_relink_2", [tag_replace, tag_shared])
        assert_tags_response(
            self.client.list_tags(),
            [tag_shared, tag_clear, tag_replace],
            context="after-relink-all-three",
        )
        self.assertEqual(self.pg.tag_id_by_name(tag_replace), replace_id_before)


if __name__ == "__main__":
    unittest.main()
