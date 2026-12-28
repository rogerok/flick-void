"""First-party HTTP/PostgreSQL regression tests for favorites article lookup index (#270).

Verifies:
1. Schema index presence and migration history (`favorites_by_article` on
   `favorites (article_id)` recorded as migration 4 without modifying applied
   migrations 1, 2, or 3).
2. Both clean-database migration (`[1, 2, 3, 4]`) and existing-database migration
   upgrade (from migrations 1-3 with pre-existing users, articles, tags, comments,
   and `favorites` rows -> migration 4 applying `[4]`, preserving all rows, creating
   `favorites_by_article`, and remaining idempotent on re-run).
3. On a selective dataset (8 target favorites interleaved among 4,000+ unrelated
   `favorites` rows across 512 articles, after `ANALYZE`), PostgreSQL
   `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` uses an index access path
   (`Index Scan` / `Index Only Scan` / `Bitmap Index Scan`) on `favorites_by_article`
   with zero `Seq Scan` on `favorites` for:
   - `Articles.find_for_guest` (`GET /api/articles/:slug` as guest),
   - `Articles.find_for_reader` (`GET /api/articles/:slug` as signed-in reader),
   - `DELETE FROM ONLY public.favorites WHERE article_id = $1` (FK `ON DELETE CASCADE`),
   under both custom and generic prepared-statement plans.
4. Functional preservation via the HTTP API: exact `favoritesCount`, exact
   `favorited` flags for guest and signed-in readers, favorite/unfavorite toggle,
   and `DELETE /api/articles/:slug` cascade removing all `favorites` rows for the
   deleted article without touching sibling articles.
5. Pure deterministic unit tests proving the EXPLAIN assertion oracle rejects
   `Seq Scan`, mixed `Seq Scan` + `favorites_pkey` plans, and wrong index names.

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  PG_CONTAINER=void-conduit-api-reg-db \
  python3 -m unittest discover -s e2e/api -p 'favorite_index_plan_test.py' -v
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

ApiResponse = tuple[int, dict[str, Any], str, str | None]

EXPECTED_INDEX_NAME = "favorites_by_article"
INDEX_ACCESS_NODE_TYPES = frozenset(
    {"Index Scan", "Index Only Scan", "Bitmap Index Scan"}
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATE_BIN = REPO_ROOT / "examples" / "conduit" / "server" / "dist" / "flick-migrate"

# Migrations 1-3 DDL from Schema.fl plus the flick_migrations tracking rows written
# by Database.Migrate.run after applying migrations 1, 2, and 3 (simulates a pre-#270 DB).
MIGRATION_1_TO_3_DDL = """
CREATE TABLE flick_migrations (
  version integer PRIMARY KEY,
  name text NOT NULL,
  applied_at timestamp with time zone NOT NULL DEFAULT now()
);
INSERT INTO flick_migrations (version, name) VALUES
  (1, 'conduit'),
  (2, 'comments_by_article'),
  (3, 'article_tags_by_tag');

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
CREATE INDEX article_tags_by_tag ON article_tags (tag_id);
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
CREATE INDEX comments_by_article ON comments (article_id);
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
    status, body, raw, content_type = res
    article = body.get("article")
    article_summary = None
    if isinstance(article, dict):
        article_summary = {
            "slug": article.get("slug"),
            "favorited": article.get("favorited"),
            "favoritesCount": article.get("favoritesCount"),
        }
    return (
        f"status={status} content_type={content_type!r} raw_len={len(raw)} "
        f"keys={sorted(body.keys())!r} errors={body.get('errors')!r} "
        f"article={article_summary!r}"
    )


def parse_applied_migrations(stdout: str) -> list[int]:
    """Parse `migrations applied: [1, 2, 3, 4]` output from `flick-migrate`."""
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


def assert_plan_uses_favorites_index(
    explain_json: list[dict[str, Any]],
    *,
    expected_index: str = EXPECTED_INDEX_NAME,
    context: str = "query",
) -> dict[str, Any]:
    """Assert that a PostgreSQL EXPLAIN JSON plan scans `favorites` via `expected_index`
    and never falls back to a `Seq Scan` on `favorites`."""
    if not explain_json or not isinstance(explain_json[0], dict):
        raise AssertionError(f"[{context}] invalid EXPLAIN JSON payload")
    root = explain_json[0].get("Plan")
    if not isinstance(root, dict):
        raise AssertionError(f"[{context}] missing root Plan node in EXPLAIN JSON")

    nodes = collect_plan_nodes(root)
    seq_scans = [
        n
        for n in nodes
        if n.get("Node Type") == "Seq Scan" and n.get("Relation Name") == "favorites"
    ]
    if seq_scans:
        raise AssertionError(
            f"[{context}] expected indexed lookup on favorites via {expected_index!r}, "
            f"but plan performed Seq Scan on favorites"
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
    ) -> ApiResponse:
        return self.request(
            "POST",
            "/api/articles",
            {"article": {"title": title, "description": description, "body": body}},
            token=token,
        )

    def get_article(self, slug: str, token: str | None = None) -> ApiResponse:
        return self.request("GET", f"/api/articles/{slug}", token=token)

    def favorite(self, token: str, slug: str) -> ApiResponse:
        return self.request("POST", f"/api/articles/{slug}/favorite", token=token)

    def unfavorite(self, token: str, slug: str) -> ApiResponse:
        return self.request("DELETE", f"/api/articles/{slug}/favorite", token=token)

    def delete_article(self, token: str, slug: str) -> ApiResponse:
        return self.request("DELETE", f"/api/articles/{slug}", token=token)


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


class FavoriteIndexPlanHelperTest(unittest.TestCase):
    """Pure deterministic unit tests proving the EXPLAIN assertion oracle catches regressions."""

    def test_accepts_index_bitmap_and_index_only_scans_on_favorites_by_article(
        self,
    ) -> None:
        for node_type in ("Index Scan", "Index Only Scan", "Bitmap Index Scan"):
            with self.subTest(node_type=node_type):
                plan = [
                    {
                        "Plan": {
                            "Node Type": "Nested Loop",
                            "Plans": [
                                {
                                    "Node Type": node_type,
                                    "Relation Name": "favorites",
                                    "Index Name": "favorites_by_article",
                                    "Actual Rows": 8,
                                }
                            ],
                        }
                    }
                ]
                node = assert_plan_uses_favorites_index(plan, context=node_type)
                self.assertEqual(node["Index Name"], "favorites_by_article")

    def test_rejects_seq_scan_on_favorites(self) -> None:
        plan = [
            {
                "Plan": {
                    "Node Type": "Hash Right Join",
                    "Plans": [
                        {
                            "Node Type": "Seq Scan",
                            "Relation Name": "favorites",
                            "Alias": "fav",
                            "Actual Rows": 4096,
                        }
                    ],
                }
            }
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_plan_uses_favorites_index(plan, context="seq-scan")
        self.assertIn("Seq Scan on favorites", str(ctx.exception))

    def test_rejects_mixed_seq_scan_with_pkey_scan_on_find_for_reader(self) -> None:
        plan = [
            {
                "Plan": {
                    "Node Type": "Aggregate",
                    "Plans": [
                        {
                            "Node Type": "Seq Scan",
                            "Relation Name": "favorites",
                            "Alias": "fav",
                            "Actual Rows": 4096,
                        },
                        {
                            "Node Type": "Index Only Scan",
                            "Relation Name": "favorites",
                            "Alias": "mine",
                            "Index Name": "favorites_pkey",
                            "Actual Rows": 1,
                        },
                    ],
                }
            }
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_plan_uses_favorites_index(plan, context="reader-seq-scan")
        self.assertIn("Seq Scan on favorites", str(ctx.exception))

    def test_rejects_wrong_index_name(self) -> None:
        plan = [
            {
                "Plan": {
                    "Node Type": "Index Only Scan",
                    "Relation Name": "favorites",
                    "Index Name": "favorites_pkey",
                    "Actual Rows": 8,
                }
            }
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_plan_uses_favorites_index(plan, context="wrong-index")
        self.assertIn("favorites_by_article", str(ctx.exception))

    def test_parse_applied_migrations(self) -> None:
        self.assertEqual(
            parse_applied_migrations("migrations applied: [1, 2, 3, 4]"), [1, 2, 3, 4]
        )
        self.assertEqual(parse_applied_migrations("migrations applied: [4]"), [4])
        self.assertEqual(parse_applied_migrations("migrations applied: []"), [])
        with self.assertRaises(AssertionError):
            parse_applied_migrations("unexpected output")


class FavoriteIndexPlanTest(unittest.TestCase):
    client: ConduitApiClient
    pg: PostgresHelper
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitApiClient(_env("BASE_URL"))
        cls.pg = PostgresHelper(_env("PG_CONTAINER"))
        cls.run_uid = secrets.token_hex(4)

    def _register(self, label: str) -> tuple[str, str]:
        username = f"f270_{label}_{self.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-270-{label}-{self.run_uid}"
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
        return username, token

    def _create_article(self, token: str, label: str) -> str:
        res = self.client.create_article(
            token,
            title=f"Fav Index {label} {self.run_uid}",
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

    def test_01_index_exists_and_migration_history_recorded(self) -> None:
        index_rows = self.pg.psql(
            """
            SELECT indexname || '|' || indexdef
            FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'favorites'
            ORDER BY indexname;
            """
        )
        indexes = dict(
            line.split("|", 1) for line in index_rows.splitlines() if "|" in line
        )
        self.assertIn(EXPECTED_INDEX_NAME, indexes)
        self.assertIn("favorites_pkey", indexes)
        self.assertIn(
            "USING btree (article_id)",
            indexes[EXPECTED_INDEX_NAME],
            f"unexpected index definition: {indexes[EXPECTED_INDEX_NAME]!r}",
        )

        mig_rows = self.pg.psql(
            "SELECT version || '|' || name FROM flick_migrations ORDER BY version;"
        ).splitlines()
        self.assertEqual(
            mig_rows[:4],
            [
                "1|conduit",
                "2|comments_by_article",
                "3|article_tags_by_tag",
                "4|favorites_by_article",
            ],
        )

    def test_02_clean_and_existing_database_migration_upgrade_from_v3_to_v4(
        self,
    ) -> None:
        clean_db = f"f270_clean_{self.run_uid}"
        upgrade_db = f"f270_upgrade_{self.run_uid}"

        self.addCleanup(
            self.pg.psql,
            f"DROP DATABASE IF EXISTS {clean_db} WITH (FORCE);",
        )
        self.addCleanup(
            self.pg.psql,
            f"DROP DATABASE IF EXISTS {upgrade_db} WITH (FORCE);",
        )

        # 1. Clean database: applies migrations 1-4 (plus any later migrations),
        #    creates favorites_by_article, and is idempotent on re-run.
        self.pg.psql(f"CREATE DATABASE {clean_db};")
        clean_applied = parse_applied_migrations(self.pg.run_migrator(clean_db))
        self.assertEqual(clean_applied[:4], [1, 2, 3, 4])

        clean_idx = self.pg.psql(
            """
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'favorites'
              AND indexname = 'favorites_by_article';
            """,
            db=clean_db,
        )
        self.assertIn("USING btree (article_id)", clean_idx)
        self.assertEqual(parse_applied_migrations(self.pg.run_migrator(clean_db)), [])

        # 2. Existing database at migrations 1-3 with pre-existing favorites rows:
        #    migrator skips 1-3, applies 4, creates favorites_by_article, preserves
        #    every row, and is idempotent on re-run.
        self.pg.psql(f"CREATE DATABASE {upgrade_db};")
        self.pg.psql(MIGRATION_1_TO_3_DDL, db=upgrade_db)
        self.pg.psql(
            """
            INSERT INTO users (username, email, password_hash, bio, image)
            VALUES
              ('legacy_author', 'legacy_author@example.com', 'hash', 'bio', NULL),
              ('legacy_fan_1', 'legacy_fan_1@example.com', 'hash', NULL, NULL),
              ('legacy_fan_2', 'legacy_fan_2@example.com', 'hash', NULL, NULL);

            INSERT INTO articles (slug, title, description, body, author_id, created_at, updated_at)
            VALUES
              ('legacy-fav-a1', 'Legacy 1', 'Desc 1', 'Body 1', 1, '2025-01-01T00:00:00.000Z', '2025-01-01T00:00:00.000Z'),
              ('legacy-fav-a2', 'Legacy 2', 'Desc 2', 'Body 2', 1, '2025-01-01T00:01:00.000Z', '2025-01-01T00:01:00.000Z');

            INSERT INTO favorites (user_id, article_id)
            VALUES
              (2, 1),
              (3, 1),
              (2, 2);
            """,
            db=upgrade_db,
        )

        # Confirm index is absent prior to migration 4.
        before_idx = self.pg.psql(
            """
            SELECT count(*) FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'favorites'
              AND indexname = 'favorites_by_article';
            """,
            db=upgrade_db,
        )
        self.assertEqual(before_idx, "0")

        upgrade_applied = parse_applied_migrations(self.pg.run_migrator(upgrade_db))
        self.assertNotIn(1, upgrade_applied)
        self.assertNotIn(2, upgrade_applied)
        self.assertNotIn(3, upgrade_applied)
        self.assertEqual(upgrade_applied[:1], [4])

        after_idx = self.pg.psql(
            """
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'favorites'
              AND indexname = 'favorites_by_article';
            """,
            db=upgrade_db,
        )
        self.assertIn("USING btree (article_id)", after_idx)

        preserved_favs = self.pg.psql(
            """
            SELECT u.username || '|' || a.slug
            FROM favorites f
            JOIN users u ON u.id = f.user_id
            JOIN articles a ON a.id = f.article_id
            ORDER BY a.id, u.id;
            """,
            db=upgrade_db,
        ).splitlines()
        self.assertEqual(
            preserved_favs,
            [
                "legacy_fan_1|legacy-fav-a1",
                "legacy_fan_2|legacy-fav-a1",
                "legacy_fan_1|legacy-fav-a2",
            ],
        )

        versions = self.pg.psql(
            "SELECT version || '|' || name FROM flick_migrations ORDER BY version;",
            db=upgrade_db,
        ).splitlines()
        self.assertEqual(
            versions[:4],
            [
                "1|conduit",
                "2|comments_by_article",
                "3|article_tags_by_tag",
                "4|favorites_by_article",
            ],
        )

        # Re-running migrator is a no-op.
        self.assertEqual(
            parse_applied_migrations(self.pg.run_migrator(upgrade_db)), []
        )

    def test_03_selective_favorite_lookups_and_fk_cascade_use_favorites_by_article(
        self,
    ) -> None:
        user_prefix = f"f270_plan_{self.run_uid}_"
        art_prefix = f"f270-plan-{self.run_uid}-"

        def cleanup_seeded_data() -> None:
            self.pg.psql(
                """
                DELETE FROM users WHERE starts_with(username, :'user_prefix');
                ANALYZE favorites;
                ANALYZE articles;
                ANALYZE users;
                ANALYZE follows;
                """,
                variables={"user_prefix": user_prefix},
            )

        self.addCleanup(cleanup_seeded_data)

        # Seed isolated author + 32 fan users, 512 articles, and 4,096 interleaved
        # favorites (8 favorites per article -> ~0.2% selectivity, scattered across
        # heap pages in slot-major order).
        seed_out = self.pg.psql(
            """
            WITH ins_author AS (
              INSERT INTO users (username, email, password_hash, bio, image)
              VALUES (:'user_prefix' || 'author', :'user_prefix' || 'author@example.com', 'hash', 'seed bio', NULL)
              RETURNING id
            ),
            ins_fans AS (
              INSERT INTO users (username, email, password_hash, bio, image)
              SELECT
                :'user_prefix' || 'fan_' || lpad(g::text, 3, '0'),
                :'user_prefix' || 'fan_' || lpad(g::text, 3, '0') || '@example.com',
                'hash',
                NULL,
                NULL
              FROM generate_series(1, 32) AS g
              RETURNING id
            ),
            numbered_fans AS (
              SELECT id, ROW_NUMBER() OVER (ORDER BY id) - 1 AS idx
              FROM ins_fans
            ),
            ins_follow AS (
              INSERT INTO follows (follower_id, followed_id)
              SELECT (SELECT id FROM numbered_fans WHERE idx = 0), ins_author.id
              FROM ins_author
            ),
            ins_articles AS (
              INSERT INTO articles (slug, title, description, body, author_id, created_at, updated_at)
              SELECT
                :'art_prefix' || g,
                'Fav Plan Article ' || g,
                'Desc ' || g,
                'Body ' || g,
                ins_author.id,
                to_char(
                  timestamp '2025-01-01 00:00:00' + (g || ' minutes')::interval,
                  'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'
                ),
                to_char(
                  timestamp '2025-01-01 00:00:00' + (g || ' minutes')::interval,
                  'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'
                )
              FROM generate_series(1, 512) AS g, ins_author
              RETURNING id, slug
            ),
            numbered_articles AS (
              SELECT id, slug, ROW_NUMBER() OVER (ORDER BY id) AS rn
              FROM ins_articles
            ),
            ins_favs AS (
              INSERT INTO favorites (user_id, article_id)
              SELECT
                nf.id,
                na.id
              FROM generate_series(0, 7) AS slot
              CROSS JOIN numbered_articles na
              JOIN numbered_fans nf ON nf.idx = ((na.rn * 5 + slot * 3) % 32)
              ON CONFLICT (user_id, article_id) DO NOTHING
              RETURNING article_id
            ),
            target_art AS (
              SELECT id, slug FROM numbered_articles WHERE rn = 256
            )
            SELECT
              (SELECT id FROM target_art)::text
              || '|' || (SELECT slug FROM target_art)
              || '|' || (SELECT id FROM numbered_fans WHERE idx = 0)::text
              || '|' || (SELECT count(*) FROM ins_favs)::text
              || '|' || (
                SELECT count(*) FROM ins_favs
                WHERE article_id = (SELECT id FROM target_art)
              )::text;
            """,
            variables={
                "user_prefix": user_prefix,
                "art_prefix": art_prefix,
            },
        )
        parts = seed_out.split("|")
        target_article_id = int(parts[0])
        target_slug = parts[1]
        reader_id = int(parts[2])
        total_favs = int(parts[3])
        target_favs = int(parts[4])
        self.assertGreaterEqual(total_favs, 4096)
        self.assertEqual(target_favs, 8)

        self.pg.psql(
            "ANALYZE favorites; ANALYZE articles; ANALYZE users; ANALYZE follows;"
        )

        # 1. Articles.find_for_guest & Articles.find_for_reader + FK cascade lookup
        #    under both custom and generic prepared-statement plans.
        for cache_mode in ("force_custom_plan", "force_generic_plan"):
            with self.subTest(query="find_for_guest", plan_cache_mode=cache_mode):
                raw_plan = self.pg.psql(
                    f"""
                    PREPARE f270_find_guest(text) AS
                    SELECT a.id, a.slug, a.title, a.description, a.body,
                           a.created_at, a.updated_at, a.author_id,
                           u.username, u.bio, u.image,
                           count(fav.user_id) AS favorites,
                           false AS favorited,
                           false AS following
                    FROM articles a
                    JOIN users u ON u.id = a.author_id
                    LEFT JOIN favorites fav ON fav.article_id = a.id
                    WHERE a.slug = $1
                    GROUP BY a.id, a.slug, a.title, a.description, a.body,
                             a.created_at, a.updated_at, a.author_id,
                             u.username, u.bio, u.image;

                    SET plan_cache_mode = {cache_mode};
                    EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                    EXECUTE f270_find_guest(:'slug');
                    """,
                    variables={"slug": target_slug},
                )
                parsed = json.loads(raw_plan[raw_plan.find("[") :])
                idx_node = assert_plan_uses_favorites_index(
                    parsed,
                    expected_index=EXPECTED_INDEX_NAME,
                    context=f"find-for-guest-{cache_mode}",
                )
                self.assertEqual(parsed[0]["Plan"]["Actual Rows"], 1)
                self.assertEqual(idx_node.get("Actual Rows"), target_favs)
                for node in collect_plan_nodes(parsed[0]["Plan"]):
                    if (
                        node.get("Relation Name") == "favorites"
                        or node.get("Index Name") == EXPECTED_INDEX_NAME
                    ):
                        self.assertEqual(node.get("Rows Removed by Filter", 0), 0)
                        self.assertEqual(node.get("Rows Removed by Index Recheck", 0), 0)

            with self.subTest(query="find_for_reader", plan_cache_mode=cache_mode):
                raw_plan = self.pg.psql(
                    f"""
                    PREPARE f270_find_reader(bigint, text) AS
                    SELECT a.id, a.slug, a.title, a.description, a.body,
                           a.created_at, a.updated_at, a.author_id,
                           u.username, u.bio, u.image,
                           count(fav.user_id) AS favorites,
                           EXISTS (
                             SELECT mine.user_id
                             FROM favorites mine
                             WHERE mine.article_id = a.id AND mine.user_id = $1
                           ) AS favorited,
                           EXISTS (
                             SELECT fol.follower_id
                             FROM follows fol
                             WHERE fol.followed_id = a.author_id AND fol.follower_id = $1
                           ) AS following
                    FROM articles a
                    JOIN users u ON u.id = a.author_id
                    LEFT JOIN favorites fav ON fav.article_id = a.id
                    WHERE a.slug = $2
                    GROUP BY a.id, a.slug, a.title, a.description, a.body,
                             a.created_at, a.updated_at, a.author_id,
                             u.username, u.bio, u.image;

                    SET plan_cache_mode = {cache_mode};
                    EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                    EXECUTE f270_find_reader(:'reader_id'::bigint, :'slug');
                    """,
                    variables={
                        "reader_id": str(reader_id),
                        "slug": target_slug,
                    },
                )
                parsed = json.loads(raw_plan[raw_plan.find("[") :])
                idx_node = assert_plan_uses_favorites_index(
                    parsed,
                    expected_index=EXPECTED_INDEX_NAME,
                    context=f"find-for-reader-{cache_mode}",
                )
                self.assertEqual(parsed[0]["Plan"]["Actual Rows"], 1)
                self.assertEqual(idx_node.get("Actual Rows"), target_favs)
                for node in collect_plan_nodes(parsed[0]["Plan"]):
                    if (
                        node.get("Alias") == "fav"
                        or node.get("Index Name") == EXPECTED_INDEX_NAME
                    ):
                        self.assertEqual(node.get("Rows Removed by Filter", 0), 0)
                        self.assertEqual(node.get("Rows Removed by Index Recheck", 0), 0)

            with self.subTest(query="fk_cascade_delete", plan_cache_mode=cache_mode):
                raw_plan = self.pg.psql(
                    f"""
                    PREPARE f270_fk_cascade(bigint) AS
                    DELETE FROM ONLY public.favorites WHERE article_id = $1;

                    SET plan_cache_mode = {cache_mode};
                    BEGIN;
                    EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                    EXECUTE f270_fk_cascade(:'article_id'::bigint);
                    ROLLBACK;
                    """,
                    variables={"article_id": str(target_article_id)},
                )
                parsed = json.loads(raw_plan[raw_plan.find("[") : raw_plan.rfind("]") + 1])
                idx_node = assert_plan_uses_favorites_index(
                    parsed,
                    expected_index=EXPECTED_INDEX_NAME,
                    context=f"fk-cascade-{cache_mode}",
                )
                self.assertEqual(idx_node.get("Actual Rows"), target_favs)
                for node in collect_plan_nodes(parsed[0]["Plan"]):
                    if (
                        node.get("Relation Name") == "favorites"
                        or node.get("Index Name") == EXPECTED_INDEX_NAME
                    ):
                        self.assertEqual(node.get("Rows Removed by Filter", 0), 0)
                        self.assertEqual(node.get("Rows Removed by Index Recheck", 0), 0)

        # Confirm rolled-back EXPLAIN DELETE left all target favorites intact.
        remaining = int(
            self.pg.psql(
                "SELECT count(*) FROM favorites WHERE article_id = :'id'::bigint;",
                variables={"id": str(target_article_id)},
            )
        )
        self.assertEqual(remaining, target_favs)

    def test_04_functional_preservation_counts_flags_toggle_and_delete_cascade(
        self,
    ) -> None:
        _author, author_tok = self._register("author")
        _fan1, fan1_tok = self._register("fan1")
        _fan2, fan2_tok = self._register("fan2")
        _viewer, viewer_tok = self._register("viewer")

        target_slug = self._create_article(author_tok, "target")
        sibling_slug = self._create_article(author_tok, "sibling")

        target_id = int(
            self.pg.psql(
                "SELECT id FROM articles WHERE slug = :'slug';",
                variables={"slug": target_slug},
            )
        )
        sibling_id = int(
            self.pg.psql(
                "SELECT id FROM articles WHERE slug = :'slug';",
                variables={"slug": sibling_slug},
            )
        )

        # 1. Initial unfavorited state for guest and signed-in readers.
        for label, tok in (("guest", None), ("fan1", fan1_tok), ("viewer", viewer_tok)):
            res = self.client.get_article(target_slug, token=tok)
            self.assertEqual(
                res[0], 200, f"initial get ({label}) failed: {_safe_response_summary(res)}"
            )
            self.assertEqual(res[1]["article"]["favoritesCount"], 0)
            self.assertIs(res[1]["article"]["favorited"], False)

        # 2. Favorite target (fan1, fan2) and sibling (fan1, viewer).
        for tok, slug, expected_count in (
            (fan1_tok, target_slug, 1),
            (fan2_tok, target_slug, 2),
            (fan1_tok, sibling_slug, 1),
            (viewer_tok, sibling_slug, 2),
        ):
            fav_res = self.client.favorite(tok, slug)
            self.assertEqual(
                fav_res[0], 200, f"favorite failed: {_safe_response_summary(fav_res)}"
            )
            self.assertEqual(fav_res[1]["article"]["favoritesCount"], expected_count)
            self.assertIs(fav_res[1]["article"]["favorited"], True)

        # 3. Verify exact favoritesCount and favorited flags per reader on target.
        for label, tok, expected_fav in (
            ("guest", None, False),
            ("fan1", fan1_tok, True),
            ("fan2", fan2_tok, True),
            ("viewer", viewer_tok, False),
        ):
            res = self.client.get_article(target_slug, token=tok)
            self.assertEqual(
                res[0], 200, f"get ({label}) failed: {_safe_response_summary(res)}"
            )
            self.assertEqual(res[1]["article"]["favoritesCount"], 2)
            self.assertIs(res[1]["article"]["favorited"], expected_fav)

        # 4. Toggle unfavorite -> re-favorite on target.
        unfav_res = self.client.unfavorite(fan2_tok, target_slug)
        self.assertEqual(
            unfav_res[0], 200, f"unfavorite failed: {_safe_response_summary(unfav_res)}"
        )
        self.assertEqual(unfav_res[1]["article"]["favoritesCount"], 1)
        self.assertIs(unfav_res[1]["article"]["favorited"], False)

        for label, tok, expected_fav in (
            ("guest", None, False),
            ("fan1", fan1_tok, True),
            ("fan2", fan2_tok, False),
        ):
            res = self.client.get_article(target_slug, token=tok)
            self.assertEqual(
                res[0],
                200,
                f"post-unfav get ({label}) failed: {_safe_response_summary(res)}",
            )
            self.assertEqual(res[1]["article"]["favoritesCount"], 1)
            self.assertIs(res[1]["article"]["favorited"], expected_fav)

        refav_res = self.client.favorite(fan2_tok, target_slug)
        self.assertEqual(
            refav_res[0], 200, f"re-favorite failed: {_safe_response_summary(refav_res)}"
        )
        self.assertEqual(refav_res[1]["article"]["favoritesCount"], 2)
        self.assertIs(refav_res[1]["article"]["favorited"], True)

        # 5. DELETE /api/articles/:slug cascades target favorites without touching sibling.
        self.assertEqual(
            int(
                self.pg.psql(
                    "SELECT count(*) FROM favorites WHERE article_id = :'id'::bigint;",
                    variables={"id": str(target_id)},
                )
            ),
            2,
        )
        self.assertEqual(
            int(
                self.pg.psql(
                    "SELECT count(*) FROM favorites WHERE article_id = :'id'::bigint;",
                    variables={"id": str(sibling_id)},
                )
            ),
            2,
        )

        del_res = self.client.delete_article(author_tok, target_slug)
        self.assertEqual(
            del_res[0], 204, f"delete_article failed: {_safe_response_summary(del_res)}"
        )
        self.assertEqual(del_res[2], "")

        self.assertEqual(
            int(
                self.pg.psql(
                    "SELECT count(*) FROM favorites WHERE article_id = :'id'::bigint;",
                    variables={"id": str(target_id)},
                )
            ),
            0,
        )
        self.assertEqual(
            int(
                self.pg.psql(
                    "SELECT count(*) FROM favorites WHERE article_id = :'id'::bigint;",
                    variables={"id": str(sibling_id)},
                )
            ),
            2,
        )

        # Deleted article returns 404; sibling retains exact favoritesCount and per-reader flags.
        gone_res = self.client.get_article(target_slug)
        self.assertEqual(gone_res[0], 404)

        for label, tok, expected_fav in (
            ("guest", None, False),
            ("fan1", fan1_tok, True),
            ("viewer", viewer_tok, True),
            ("fan2", fan2_tok, False),
        ):
            sib_res = self.client.get_article(sibling_slug, token=tok)
            self.assertEqual(
                sib_res[0],
                200,
                f"sibling get ({label}) failed: {_safe_response_summary(sib_res)}",
            )
            self.assertEqual(sib_res[1]["article"]["favoritesCount"], 2)
            self.assertIs(sib_res[1]["article"]["favorited"], expected_fav)


if __name__ == "__main__":
    unittest.main()
