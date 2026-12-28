"""First-party HTTP/PostgreSQL regression tests for comment article lookup index (#244).

Verifies:
1. Schema index presence and migration history (`comments_by_article` on `comments (article_id)`
   recorded as migration 2 without modifying applied migration 1).
2. Both clean-database migration (`[1, 2]`) and existing-database migration upgrade
   (from migration 1 with pre-existing rows -> migration 2 applying `[2]`, preserving
   all rows, creating `comments_by_article`, and remaining idempotent on re-run).
3. On a selective dataset (4 target comments + 4,000 unrelated comments across 40 other
   articles, after `ANALYZE comments`), PostgreSQL `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`
   for the direct article-scoped comment list query uses an index access path
   (`Index Scan` / `Index Only Scan` / `Bitmap Index Scan`) on `comments_by_article`
   under both custom and generic prepared-statement plans. Tiny-table plans are never assumed.
4. Functional preservation via the HTTP API: empty threads, exact IDs, tied `created_at`
   chronological order (`created_at ASC, id ASC`), author fields and reader-specific
   `following` flags, scoped point reads/deletes, and `ON DELETE CASCADE` when deleting
   an article (removing all comments for the deleted article while leaving sibling threads intact).
5. Pure deterministic unit tests proving the plan-inspection helper fails on `Seq Scan`
   or wrong index names.

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  PG_CONTAINER=void-conduit-api-reg-db \
  python3 -m unittest discover -s e2e/api -p 'comment_index_plan_test.py' -v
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
from pathlib import Path
from typing import Any

ApiResponse = tuple[int, dict[str, Any], str]

EXPECTED_INDEX_NAME = "comments_by_article"
INDEX_ACCESS_NODE_TYPES = frozenset(
    {"Index Scan", "Index Only Scan", "Bitmap Index Scan"}
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATE_BIN = REPO_ROOT / "examples" / "conduit" / "server" / "dist" / "flick-migrate"

# Migration 1 DDL from Schema.fl plus the flick_migrations tracking row written by
# Database.Migrate.run after applying migration 1 (simulates a pre-#244 database).
MIGRATION_1_DDL = """
CREATE TABLE flick_migrations (
  version integer PRIMARY KEY,
  name text NOT NULL,
  applied_at timestamp with time zone NOT NULL DEFAULT now()
);
INSERT INTO flick_migrations (version, name) VALUES (1, 'conduit');

CREATE TABLE users (
  id bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
  username text NOT NULL UNIQUE,
  email text NOT NULL UNIQUE,
  password_hash text NOT NULL,
  bio text,
  image text
);
CREATE TABLE follows (
  follower_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
  followed_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
  PRIMARY KEY (follower_id, followed_id)
);
CREATE TABLE articles (
  id bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
  slug text NOT NULL UNIQUE,
  title text NOT NULL,
  description text NOT NULL,
  body text NOT NULL,
  author_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
  created_at text NOT NULL,
  updated_at text NOT NULL
);
CREATE INDEX articles_by_date ON articles (created_at DESC, id DESC);
CREATE TABLE tags (
  id bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
  name text NOT NULL UNIQUE
);
CREATE TABLE article_tags (
  article_id bigint NOT NULL REFERENCES articles ON DELETE CASCADE,
  tag_id bigint NOT NULL REFERENCES tags,
  position integer NOT NULL,
  PRIMARY KEY (article_id, tag_id)
);
CREATE TABLE favorites (
  user_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
  article_id bigint NOT NULL REFERENCES articles ON DELETE CASCADE,
  PRIMARY KEY (user_id, article_id)
);
CREATE TABLE comments (
  id bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
  body text NOT NULL,
  article_id bigint NOT NULL REFERENCES articles ON DELETE CASCADE,
  author_id bigint NOT NULL REFERENCES users ON DELETE CASCADE,
  created_at text NOT NULL,
  updated_at text NOT NULL
);
"""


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
    comment_id = comment.get("id") if isinstance(comment, dict) else None
    comments = body.get("comments")
    comment_ids = (
        [c.get("id") for c in comments if isinstance(c, dict)]
        if isinstance(comments, list)
        else None
    )
    return (
        f"status={status} keys={sorted(body.keys())!r} errors={body.get('errors')!r} "
        f"comment_id={comment_id!r} comment_ids={comment_ids!r}"
    )


def parse_applied_migrations(stdout: str) -> list[int]:
    """Parse `migrations applied: [1, 2]` output from `flick-migrate`."""
    match = re.search(r"migrations applied:\s*\[([^\]]*)\]", stdout)
    if not match:
        raise AssertionError(f"unexpected flick-migrate output: {stdout!r}")
    inner = match.group(1).strip()
    if not inner:
        return []
    return [int(part.strip()) for part in inner.split(",")]


def collect_plan_nodes(plan_root: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten a PostgreSQL EXPLAIN JSON Plan tree in pre-order."""
    nodes: list[dict[str, Any]] = []

    def walk(node: dict[str, Any]) -> None:
        nodes.append(node)
        for child in node.get("Plans", []):
            if isinstance(child, dict):
                walk(child)

    walk(plan_root)
    return nodes


def assert_plan_uses_comments_index(
    explain_json: list[dict[str, Any]],
    *,
    expected_index: str = EXPECTED_INDEX_NAME,
    context: str = "query",
) -> dict[str, Any]:
    """Assert that a PostgreSQL EXPLAIN JSON plan scans `comments` via `expected_index`."""
    if not explain_json or not isinstance(explain_json[0], dict):
        raise AssertionError(f"[{context}] invalid EXPLAIN JSON payload")
    root = explain_json[0].get("Plan")
    if not isinstance(root, dict):
        raise AssertionError(f"[{context}] missing root Plan node in EXPLAIN JSON")

    nodes = collect_plan_nodes(root)
    seq_scans_on_comments = [
        n
        for n in nodes
        if n.get("Node Type") == "Seq Scan" and n.get("Relation Name") == "comments"
    ]
    if seq_scans_on_comments:
        raise AssertionError(
            f"[{context}] expected indexed lookup on comments via {expected_index!r}, "
            f"but plan performed Seq Scan on comments"
        )

    matching_index_nodes = [
        n
        for n in nodes
        if n.get("Node Type") in INDEX_ACCESS_NODE_TYPES
        and n.get("Index Name") == expected_index
    ]
    if not matching_index_nodes:
        seen = [
            (n.get("Node Type"), n.get("Relation Name"), n.get("Index Name"))
            for n in nodes
        ]
        raise AssertionError(
            f"[{context}] expected one of {sorted(INDEX_ACCESS_NODE_TYPES)!r} "
            f"using index {expected_index!r}, but saw nodes={seen!r}"
        )

    return matching_index_nodes[0]


class ConduitApiClient:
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
            {"article": {"title": title, "description": description, "body": body}},
            token=token,
        )

    def delete_article(self, token: str, slug: str) -> ApiResponse:
        return self.request("DELETE", f"/api/articles/{slug}", token=token)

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
        self, token: str, slug: str, comment_id: int
    ) -> ApiResponse:
        return self.request(
            "DELETE",
            f"/api/articles/{slug}/comments/{comment_id}",
            token=token,
        )


class PostgresHelper:
    def __init__(self, container: str) -> None:
        self.container = container

    def psql(
        self,
        sql: str,
        *,
        db: str = "postgres",
        variables: dict[str, str] | None = None,
    ) -> str:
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
            "-d",
            db,
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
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

    def host_port(self) -> str:
        proc = subprocess.run(
            ["docker", "port", self.container, "5432/tcp"],
            check=True,
            capture_output=True,
            text=True,
        )
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line:
                return line
        raise RuntimeError(f"could not determine published 5432 port for {self.container}")

    def run_migrator(self, db_name: str) -> str:
        if not re.fullmatch(r"[a-z0-9_]+", db_name):
            raise ValueError(f"invalid temp database name: {db_name!r}")
        if not MIGRATE_BIN.is_file():
            raise RuntimeError(f"migrator binary not found at {MIGRATE_BIN}")
        host_port = self.host_port()
        env = dict(os.environ)
        env["DATABASE_URL"] = f"postgres://postgres:conduit@{host_port}/{db_name}"
        proc = subprocess.run(
            [str(MIGRATE_BIN)],
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"flick-migrate failed on db={db_name} with code={proc.returncode}: "
                f"stdout={proc.stdout.strip()!r} stderr={proc.stderr.strip()!r}"
            )
        return proc.stdout.strip()


class CommentIndexPlanHelperTest(unittest.TestCase):
    """Pure deterministic unit tests proving the EXPLAIN assertion oracle catches regressions."""

    def test_accepts_index_scan_on_comments_by_article(self) -> None:
        plan = [
            {
                "Plan": {
                    "Node Type": "Sort",
                    "Plans": [
                        {
                            "Node Type": "Index Scan",
                            "Relation Name": "comments",
                            "Index Name": "comments_by_article",
                            "Actual Rows": 4,
                        }
                    ],
                }
            }
        ]
        node = assert_plan_uses_comments_index(plan, context="index-scan")
        self.assertEqual(node["Index Name"], "comments_by_article")

    def test_accepts_bitmap_index_scan_on_comments_by_article(self) -> None:
        plan = [
            {
                "Plan": {
                    "Node Type": "Sort",
                    "Plans": [
                        {
                            "Node Type": "Bitmap Heap Scan",
                            "Relation Name": "comments",
                            "Plans": [
                                {
                                    "Node Type": "Bitmap Index Scan",
                                    "Index Name": "comments_by_article",
                                    "Actual Rows": 4,
                                }
                            ],
                        }
                    ],
                }
            }
        ]
        node = assert_plan_uses_comments_index(plan, context="bitmap-scan")
        self.assertEqual(node["Node Type"], "Bitmap Index Scan")

    def test_rejects_seq_scan_on_comments(self) -> None:
        plan = [
            {
                "Plan": {
                    "Node Type": "Sort",
                    "Plans": [
                        {
                            "Node Type": "Seq Scan",
                            "Relation Name": "comments",
                            "Actual Rows": 4,
                        }
                    ],
                }
            }
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_plan_uses_comments_index(plan, context="seq-scan")
        self.assertIn("Seq Scan on comments", str(ctx.exception))

    def test_rejects_wrong_index_name(self) -> None:
        plan = [
            {
                "Plan": {
                    "Node Type": "Index Scan",
                    "Relation Name": "comments",
                    "Index Name": "comments_pkey",
                    "Actual Rows": 4,
                }
            }
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_plan_uses_comments_index(plan, context="wrong-index")
        self.assertIn("comments_by_article", str(ctx.exception))


class CommentIndexPlanTest(unittest.TestCase):
    client: ConduitApiClient
    pg: PostgresHelper
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitApiClient(_env("BASE_URL"))
        cls.pg = PostgresHelper(_env("PG_CONTAINER"))
        cls.run_uid = secrets.token_hex(4)

    def _register(
        self,
        label: str,
        *,
        bio: str | None = None,
        image: str | None = None,
    ) -> tuple[str, str]:
        username = f"c244_{label}_{self.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-244-{label}-{self.run_uid}"
        res = self.client.register(username, email, password)
        self.assertEqual(res[0], 201, f"register failed: {_safe_response_summary(res)}")
        token = res[1]["user"]["token"]
        self.assertIsInstance(token, str)
        self.assertTrue(token)
        self.addCleanup(
            self.pg.psql,
            "DELETE FROM users WHERE username = :'username';",
            variables={"username": username},
        )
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
        return username, token

    def _create_article(self, token: str, label: str) -> str:
        res = self.client.create_article(
            token,
            title=f"Comment Index {label} {self.run_uid}",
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

    def test_index_exists_and_migration_history_recorded(self) -> None:
        index_rows = self.pg.psql(
            """
            SELECT indexname || '|' || indexdef
            FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'comments'
            ORDER BY indexname;
            """
        )
        indexes = dict(
            line.split("|", 1) for line in index_rows.splitlines() if "|" in line
        )
        self.assertIn(EXPECTED_INDEX_NAME, indexes)
        self.assertIn("comments_pkey", indexes)
        self.assertIn(
            "USING btree (article_id)",
            indexes[EXPECTED_INDEX_NAME],
            f"unexpected index definition: {indexes[EXPECTED_INDEX_NAME]!r}",
        )

        mig_rows = self.pg.psql(
            "SELECT version || '|' || name FROM flick_migrations ORDER BY version;"
        ).splitlines()
        self.assertEqual(mig_rows[:2], ["1|conduit", "2|comments_by_article"])

    def test_clean_and_existing_database_migration_upgrade_from_v1_to_v2(self) -> None:
        clean_db = f"c244_clean_{self.run_uid}"
        upgrade_db = f"c244_upgrade_{self.run_uid}"

        self.addCleanup(
            self.pg.psql,
            f"DROP DATABASE IF EXISTS {clean_db} WITH (FORCE);",
        )
        self.addCleanup(
            self.pg.psql,
            f"DROP DATABASE IF EXISTS {upgrade_db} WITH (FORCE);",
        )

        # 1. Clean database: applies migration 1 and migration 2 (plus any later migrations)
        #    and creates comments_by_article.
        self.pg.psql(f"CREATE DATABASE {clean_db};")
        clean_applied = parse_applied_migrations(self.pg.run_migrator(clean_db))
        self.assertEqual(clean_applied[:2], [1, 2])

        clean_idx = self.pg.psql(
            """
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'comments'
              AND indexname = 'comments_by_article';
            """,
            db=clean_db,
        )
        self.assertIn("USING btree (article_id)", clean_idx)
        self.assertEqual(
            parse_applied_migrations(self.pg.run_migrator(clean_db)), []
        )

        # 2. Existing database at migration 1 with pre-existing rows:
        #    applying migrations skips migration 1, runs migration 2, creates the index,
        #    and preserves all rows.
        self.pg.psql(f"CREATE DATABASE {upgrade_db};")
        self.pg.psql(MIGRATION_1_DDL, db=upgrade_db)
        self.pg.psql(
            """
            INSERT INTO users (username, email, password_hash, bio, image)
            VALUES ('legacy_u', 'legacy_u@example.com', 'hash', 'bio', NULL);

            INSERT INTO articles (slug, title, description, body, author_id, created_at, updated_at)
            VALUES (
              'legacy-article', 'Legacy', 'Desc', 'Body', 1,
              '2025-01-01T00:00:00.000Z', '2025-01-01T00:00:00.000Z'
            );

            INSERT INTO comments (body, article_id, author_id, created_at, updated_at)
            VALUES
              ('legacy comment 1', 1, 1, '2025-01-01T00:01:00.000Z', '2025-01-01T00:01:00.000Z'),
              ('legacy comment 2', 1, 1, '2025-01-01T00:02:00.000Z', '2025-01-01T00:02:00.000Z'),
              ('legacy comment 3', 1, 1, '2025-01-01T00:02:00.000Z', '2025-01-01T00:02:00.000Z');
            """,
            db=upgrade_db,
        )

        # Confirm index is absent prior to migration 2.
        before_idx = self.pg.psql(
            """
            SELECT count(*) FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'comments'
              AND indexname = 'comments_by_article';
            """,
            db=upgrade_db,
        )
        self.assertEqual(before_idx, "0")

        upgrade_applied = parse_applied_migrations(self.pg.run_migrator(upgrade_db))
        self.assertNotIn(1, upgrade_applied)
        self.assertEqual(upgrade_applied[:1], [2])

        after_idx = self.pg.psql(
            """
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'comments'
              AND indexname = 'comments_by_article';
            """,
            db=upgrade_db,
        )
        self.assertIn("USING btree (article_id)", after_idx)

        preserved = self.pg.psql(
            """
            SELECT id || '|' || body || '|' || created_at
            FROM comments
            ORDER BY created_at, id;
            """,
            db=upgrade_db,
        ).splitlines()
        self.assertEqual(
            preserved,
            [
                "1|legacy comment 1|2025-01-01T00:01:00.000Z",
                "2|legacy comment 2|2025-01-01T00:02:00.000Z",
                "3|legacy comment 3|2025-01-01T00:02:00.000Z",
            ],
        )

        versions = self.pg.psql(
            "SELECT version || '|' || name FROM flick_migrations ORDER BY version;",
            db=upgrade_db,
        ).splitlines()
        self.assertEqual(versions[:2], ["1|conduit", "2|comments_by_article"])

        # Re-running migrator is a no-op.
        self.assertEqual(
            parse_applied_migrations(self.pg.run_migrator(upgrade_db)), []
        )

    def test_selective_article_comment_query_uses_comments_by_article_index(self) -> None:
        seed_user = f"c244_plan_seed_{self.run_uid}"
        reader_user = f"c244_plan_reader_{self.run_uid}"

        def cleanup_seeded_data() -> None:
            self.pg.psql(
                """
                DELETE FROM users WHERE username IN (:'seed_user', :'reader_user');
                ANALYZE comments;
                """,
                variables={"seed_user": seed_user, "reader_user": reader_user},
            )

        self.addCleanup(cleanup_seeded_data)

        # Seed isolated users, 1 target article + 40 distractor articles, and 4 target comments
        # interleaved among 4,000 unrelated comments so selectivity is ~0.1%.
        ids_out = self.pg.psql(
            """
            WITH ins_seed AS (
              INSERT INTO users (username, email, password_hash, bio, image)
              VALUES (:'seed_user', :'seed_user' || '@example.com', 'hash', 'seed bio', NULL)
              RETURNING id
            ),
            ins_reader AS (
              INSERT INTO users (username, email, password_hash, bio, image)
              VALUES (:'reader_user', :'reader_user' || '@example.com', 'hash', NULL, NULL)
              RETURNING id
            ),
            ins_follow AS (
              INSERT INTO follows (follower_id, followed_id)
              SELECT ins_reader.id, ins_seed.id FROM ins_reader, ins_seed
            ),
            ins_articles AS (
              INSERT INTO articles (slug, title, description, body, author_id, created_at, updated_at)
              SELECT
                :'prefix' || '-' || g,
                'Plan Article ' || g,
                'Desc ' || g,
                'Body ' || g,
                ins_seed.id,
                '2025-01-01T00:00:00.000Z',
                '2025-01-01T00:00:00.000Z'
              FROM generate_series(0, 40) AS g, ins_seed
              RETURNING id, slug
            ),
            numbered_articles AS (
              SELECT id, slug, ROW_NUMBER() OVER (ORDER BY id) AS rn
              FROM ins_articles
            ),
            target_art AS (
              SELECT id FROM numbered_articles WHERE slug = :'prefix' || '-0'
            ),
            other_arts AS (
              SELECT id, ROW_NUMBER() OVER (ORDER BY id) - 1 AS idx
              FROM numbered_articles
              WHERE slug <> :'prefix' || '-0'
            ),
            ins_comments AS (
              INSERT INTO comments (body, article_id, author_id, created_at, updated_at)
              SELECT
                'Seeded comment #' || g,
                CASE
                  WHEN g IN (500, 1500, 2500, 3500) THEN (SELECT id FROM target_art)
                  ELSE (SELECT id FROM other_arts WHERE idx = (g % 40))
                END,
                ins_seed.id,
                to_char(
                  timestamp '2025-01-01 00:00:00' + (g || ' seconds')::interval,
                  'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'
                ),
                to_char(
                  timestamp '2025-01-01 00:00:00' + (g || ' seconds')::interval,
                  'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'
                )
              FROM generate_series(1, 4004) AS g, ins_seed
              RETURNING id
            )
            SELECT
              (SELECT id FROM target_art)::text
              || '|' || (SELECT id FROM ins_reader)::text
              || '|' || (SELECT count(*) FROM ins_comments)::text;
            """,
            variables={
                "seed_user": seed_user,
                "reader_user": reader_user,
                "prefix": f"c244-plan-{self.run_uid}",
            },
        )
        target_article_id, reader_id, inserted_count = [
            int(part) for part in ids_out.split("|")
        ]
        self.assertEqual(inserted_count, 4004)

        self.pg.psql("ANALYZE comments; ANALYZE articles; ANALYZE users; ANALYZE follows;")

        # Verify direct article-scoped list query (coordinating with #32 Q04 / #249;
        # Comments.fl itself is intentionally unchanged in #244) uses comments_by_article
        # under both custom and generic prepared-statement plans without post-scan filtering.
        for cache_mode in ("force_custom_plan", "force_generic_plan"):
            with self.subTest(plan_cache_mode=cache_mode):
                raw_plan = self.pg.psql(
                    f"""
                    PREPARE c244_direct_list(bigint, bigint) AS
                    SELECT c.id, c.body, c.created_at, c.updated_at, c.author_id,
                           u.username, u.bio, u.image,
                           (fol.follower_id IS NOT NULL) AS following
                    FROM comments c
                    JOIN users u ON u.id = c.author_id
                    LEFT JOIN follows fol
                      ON fol.followed_id = u.id AND fol.follower_id = $1
                    WHERE c.article_id = $2
                    ORDER BY c.created_at, c.id;

                    SET plan_cache_mode = {cache_mode};
                    EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                    EXECUTE c244_direct_list(:'reader_id'::bigint, :'article_id'::bigint);
                    """,
                    variables={
                        "reader_id": str(reader_id),
                        "article_id": str(target_article_id),
                    },
                )
                parsed = json.loads(raw_plan[raw_plan.find("[") :])
                idx_node = assert_plan_uses_comments_index(
                    parsed,
                    expected_index=EXPECTED_INDEX_NAME,
                    context=f"direct-list-{cache_mode}",
                )
                self.assertEqual(parsed[0]["Plan"]["Actual Rows"], 4)
                self.assertEqual(idx_node.get("Actual Rows"), 4)
                comments_nodes = [
                    n
                    for n in collect_plan_nodes(parsed[0]["Plan"])
                    if n.get("Relation Name") == "comments"
                    or n.get("Index Name") == EXPECTED_INDEX_NAME
                ]
                for node in comments_nodes:
                    self.assertEqual(node.get("Rows Removed by Filter", 0), 0)
                    self.assertEqual(node.get("Rows Removed by Index Recheck", 0), 0)

    def test_functional_preservation_order_flags_empty_scoped_reads_and_fk_cascade(
        self,
    ) -> None:
        _owner, owner_tok = self._register("owner")
        author_one, author_one_tok = self._register(
            "a1",
            bio=f"author one bio {self.run_uid}",
            image=f"https://example.com/c244/{self.run_uid}/a1.png",
        )
        author_two, author_two_tok = self._register(
            "a2",
            bio=f"author two bio {self.run_uid}",
            image=f"https://example.com/c244/{self.run_uid}/a2.png",
        )
        viewer, viewer_tok = self._register("viewer")

        # viewer follows ONLY author_one; author_two follows viewer (reverse distractor).
        self.assertEqual(self.client.follow(viewer_tok, author_one)[0], 200)
        self.assertEqual(self.client.follow(author_two_tok, viewer)[0], 200)

        target_slug = self._create_article(owner_tok, "target")
        sibling_slug = self._create_article(owner_tok, "sibling")
        empty_slug = self._create_article(owner_tok, "empty")

        # 1. Empty thread returns [] for both guest and signed-in viewer.
        for label, tok in (("guest", None), ("viewer", viewer_tok)):
            empty_res = self.client.list_comments(empty_slug, token=tok)
            self.assertEqual(
                empty_res[0],
                200,
                f"[{label}] empty thread expected 200: {_safe_response_summary(empty_res)}",
            )
            self.assertEqual(empty_res[1], {"comments": []})

        # 2. Post a < b < c on target and one comment on sibling; check POST response payloads.
        post_a = self.client.add_comment(author_one_tok, target_slug, f"A {self.run_uid}")
        post_b = self.client.add_comment(author_two_tok, target_slug, f"B {self.run_uid}")
        post_c = self.client.add_comment(author_one_tok, target_slug, f"C {self.run_uid}")
        post_sib = self.client.add_comment(
            author_one_tok, sibling_slug, f"SIB {self.run_uid}"
        )
        for label, res in (
            ("a", post_a),
            ("b", post_b),
            ("c", post_c),
            ("sib", post_sib),
        ):
            self.assertEqual(
                res[0], 201, f"post {label} failed: {_safe_response_summary(res)}"
            )

        id_a = post_a[1]["comment"]["id"]
        id_b = post_b[1]["comment"]["id"]
        id_c = post_c[1]["comment"]["id"]
        id_sib = post_sib[1]["comment"]["id"]
        self.assertLess(id_a, id_b)
        self.assertLess(id_b, id_c)

        # Controlled tied timestamps: t(b) == t(c) < t(a) -> expected order [b, c, a].
        t_tie = "2025-02-01T10:00:00.000Z"
        t_later = "2025-02-01T10:00:05.000Z"
        self.pg.psql(
            """
            UPDATE comments SET created_at = :'t_later' WHERE id = :'id_a'::bigint;
            UPDATE comments SET created_at = :'t_tie' WHERE id IN (:'id_b'::bigint, :'id_c'::bigint);
            """,
            variables={
                "t_tie": t_tie,
                "t_later": t_later,
                "id_a": str(id_a),
                "id_b": str(id_b),
                "id_c": str(id_c),
            },
        )

        # Verify exact IDs, order, authors, and reader-specific following flags.
        for viewer_label, tok, a1_following in (
            ("guest", None, False),
            ("viewer", viewer_tok, True),
        ):
            list_res = self.client.list_comments(target_slug, token=tok)
            self.assertEqual(
                list_res[0],
                200,
                f"[{viewer_label}] list failed: {_safe_response_summary(list_res)}",
            )
            comments = list_res[1]["comments"]
            self.assertEqual(
                [c["id"] for c in comments],
                [id_b, id_c, id_a],
                f"[{viewer_label}] unexpected order",
            )
            self.assertEqual(
                [c["createdAt"] for c in comments],
                [t_tie, t_tie, t_later],
            )
            self.assertEqual(
                [(c["author"]["username"], c["author"]["following"]) for c in comments],
                [
                    (author_two, False),
                    (author_one, a1_following),
                    (author_one, a1_following),
                ],
            )
            self.assertEqual(comments[0]["author"]["bio"], f"author two bio {self.run_uid}")
            self.assertEqual(comments[1]["author"]["bio"], f"author one bio {self.run_uid}")

        # 3. Scoped point read / delete: wrong article rejects 404; right article deletes only target.
        wrong_scope = self.client.delete_comment(author_one_tok, sibling_slug, id_a)
        self.assertEqual(wrong_scope[0], 404)
        self.assertEqual(wrong_scope[1], {"errors": {"comment": ["not found"]}})

        del_b = self.client.delete_comment(author_two_tok, target_slug, id_b)
        self.assertEqual(del_b[0], 204)

        after_del_b = self.client.list_comments(target_slug, token=viewer_tok)
        self.assertEqual(after_del_b[0], 200)
        self.assertEqual([c["id"] for c in after_del_b[1]["comments"]], [id_c, id_a])

        # 4. FK ON DELETE CASCADE: deleting target article removes its remaining comments
        #    while preserving sibling article's comment.
        target_article_id = self.pg.psql(
            "SELECT id FROM articles WHERE slug = :'slug';",
            variables={"slug": target_slug},
        )
        self.assertTrue(target_article_id)

        del_art = self.client.delete_article(owner_tok, target_slug)
        self.assertEqual(del_art[0], 204)

        remaining_for_target = self.pg.psql(
            "SELECT count(*) FROM comments WHERE article_id = :'aid'::bigint;",
            variables={"aid": target_article_id},
        )
        self.assertEqual(remaining_for_target, "0")

        missing_thread = self.client.list_comments(target_slug)
        self.assertEqual(missing_thread[0], 404)
        self.assertEqual(missing_thread[1], {"errors": {"article": ["not found"]}})

        sibling_thread = self.client.list_comments(sibling_slug, token=viewer_tok)
        self.assertEqual(sibling_thread[0], 200)
        self.assertEqual([c["id"] for c in sibling_thread[1]["comments"]], [id_sib])
        self.assertIs(sibling_thread[1]["comments"][0]["author"]["following"], True)


if __name__ == "__main__":
    unittest.main()
