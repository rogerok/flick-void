"""First-party HTTP/PostgreSQL regression tests for article_tags tag lookup index (#263).

Verifies:
1. Schema index presence and migration history (`article_tags_by_tag` on
   `article_tags (tag_id)` recorded as migration 3 without modifying applied
   migrations 1 or 2).
2. Both clean-database migration (`[1, 2, 3]`) and existing-database migration upgrade
   (from migrations 1+2 with pre-existing articles, active `article_tags` links, and
   orphan `tags` rows -> migration 3 applying `[3]`, preserving all rows, creating
   `article_tags_by_tag`, and remaining idempotent on re-run).
3. On a selective dataset (4 scattered rare-tag links interleaved among 4,000+ unrelated
   `article_tags` links plus 500 orphan `tags` rows, after `ANALYZE`), PostgreSQL
   `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` uses an index access path
   (`Index Scan` / `Index Only Scan` / `Bitmap Index Scan`) on `article_tags_by_tag`
   for direct `?tag=` lookups under both custom and generic prepared-statement plans,
   without regressing `Articles.all_tags` into per-tag nested-loop probes across orphans.
4. Functional preservation via the HTTP API: exact tag ranking (`COUNT(*) DESC, t.name`),
   orphan exclusion, empty `{"tags":[]}`, `?tag=` article filtering (rare, popular,
   orphan, missing), and tag clear/replace/delete lifecycle updates.
5. Pure deterministic unit tests proving the EXPLAIN assertion oracles reject `Seq Scan`,
   wrong index names, and nested-loop orphan-probe regressions.

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8049 \
  PG_CONTAINER=void-conduit-263-explain-db \
  python3 -m unittest discover -s e2e/api -p 'tag_index_plan_test.py' -v
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ApiResponse = tuple[int, dict[str, Any], str, str | None]

EXPECTED_INDEX_NAME = "article_tags_by_tag"
INDEX_ACCESS_NODE_TYPES = frozenset(
    {"Index Scan", "Index Only Scan", "Bitmap Index Scan"}
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATE_BIN = REPO_ROOT / "examples" / "conduit" / "server" / "dist" / "flick-migrate"

# Migrations 1 and 2 DDL from Schema.fl plus the flick_migrations tracking rows written
# by Database.Migrate.run after applying migrations 1 and 2 (simulates a pre-#263 database).
MIGRATION_1_AND_2_DDL = """
CREATE TABLE flick_migrations (
  version integer PRIMARY KEY,
  name text NOT NULL,
  applied_at timestamp with time zone NOT NULL DEFAULT now()
);
INSERT INTO flick_migrations (version, name) VALUES
  (1, 'conduit'),
  (2, 'comments_by_article');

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


def _media_type(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def _safe_response_summary(res: ApiResponse) -> str:
    """Format an HTTP response for assertions without leaking tokens or credentials."""
    status, body, _, content_type = res
    tags = body.get("tags")
    tags_preview = tags[:12] if isinstance(tags, list) else None
    articles = body.get("articles")
    slugs_preview = (
        [a.get("slug") for a in articles[:12] if isinstance(a, dict)]
        if isinstance(articles, list)
        else None
    )
    article = body.get("article")
    article_slug = article.get("slug") if isinstance(article, dict) else None
    return (
        f"status={status} content_type={content_type!r} keys={sorted(body.keys())!r} "
        f"errors={body.get('errors')!r} tags={tags_preview!r} "
        f"article_slug={article_slug!r} slugs={slugs_preview!r} "
        f"articlesCount={body.get('articlesCount')!r}"
    )


def parse_applied_migrations(stdout: str) -> list[int]:
    """Parse `migrations applied: [1, 2, 3]` output from `flick-migrate`."""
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


def assert_plan_uses_article_tags_index(
    explain_json: list[dict[str, Any]],
    *,
    expected_index: str = EXPECTED_INDEX_NAME,
    context: str = "query",
) -> dict[str, Any]:
    """Assert that a PostgreSQL EXPLAIN JSON plan scans `article_tags` via `expected_index`."""
    if not explain_json or not isinstance(explain_json[0], dict):
        raise AssertionError(f"[{context}] invalid EXPLAIN JSON payload")
    root = explain_json[0].get("Plan")
    if not isinstance(root, dict):
        raise AssertionError(f"[{context}] missing root Plan node in EXPLAIN JSON")

    nodes = collect_plan_nodes(root)
    seq_scans = [
        n
        for n in nodes
        if n.get("Node Type") == "Seq Scan" and n.get("Relation Name") == "article_tags"
    ]
    if seq_scans:
        raise AssertionError(
            f"[{context}] expected indexed lookup on article_tags via {expected_index!r}, "
            f"but plan performed Seq Scan on article_tags"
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


def assert_all_tags_plan_has_no_orphan_probe_regression(
    explain_json: list[dict[str, Any]],
    *,
    context: str = "all_tags",
) -> dict[str, Any]:
    """Assert `Articles.all_tags` does not probe `article_tags` inside a per-tag Nested Loop."""
    if not explain_json or not isinstance(explain_json[0], dict):
        raise AssertionError(f"[{context}] invalid EXPLAIN JSON payload")
    root = explain_json[0].get("Plan")
    if not isinstance(root, dict):
        raise AssertionError(f"[{context}] missing root Plan node in EXPLAIN JSON")

    at_nodes: list[dict[str, Any]] = []
    nested_loop_probes: list[tuple[Any, Any, Any]] = []

    def walk(node: dict[str, Any], inside_nested_loop: bool) -> None:
        is_at = (
            node.get("Relation Name") == "article_tags"
            or node.get("Index Name") in {EXPECTED_INDEX_NAME, "article_tags_pkey"}
        )
        if is_at:
            at_nodes.append(node)
            if inside_nested_loop and int(node.get("Actual Loops", 0)) > 1:
                nested_loop_probes.append(
                    (
                        node.get("Node Type"),
                        node.get("Index Name"),
                        node.get("Actual Loops"),
                    )
                )
        next_nl = inside_nested_loop or node.get("Node Type") == "Nested Loop"
        for child in node.get("Plans", []):
            if isinstance(child, dict):
                walk(child, next_nl)

    walk(root, False)
    if not at_nodes:
        seen = [
            (n.get("Node Type"), n.get("Relation Name"), n.get("Index Name"))
            for n in collect_plan_nodes(root)
        ]
        raise AssertionError(
            f"[{context}] expected plan to scan article_tags, saw nodes={seen!r}"
        )

    if nested_loop_probes:
        raise AssertionError(
            f"[{context}] orphan-heavy all_tags regressed into repeated Nested Loop "
            f"per-tag probes on article_tags: {nested_loop_probes!r}"
        )

    return at_nodes[0]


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
        self, token: str, slug: str, article_fields: dict[str, Any]
    ) -> ApiResponse:
        return self.request(
            "PUT",
            f"/api/articles/{slug}",
            {"article": article_fields},
            token=token,
        )

    def delete_article(self, token: str, slug: str) -> ApiResponse:
        return self.request("DELETE", f"/api/articles/{slug}", token=token)

    def list_tags(self) -> ApiResponse:
        return self.request("GET", "/api/tags")

    def list_articles_by_tag(self, tag: str) -> ApiResponse:
        encoded = urllib.parse.urlencode({"tag": tag})
        return self.request("GET", f"/api/articles?{encoded}")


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


class TagIndexPlanHelperTest(unittest.TestCase):
    """Pure deterministic unit tests proving the EXPLAIN assertion oracles catch regressions."""

    def test_accepts_index_bitmap_and_index_only_scans_on_article_tags_by_tag(
        self,
    ) -> None:
        for node_type in ("Index Scan", "Index Only Scan", "Bitmap Index Scan"):
            with self.subTest(node_type=node_type):
                plan = [
                    {
                        "Plan": {
                            "Node Type": "Hash Join",
                            "Plans": [
                                {
                                    "Node Type": node_type,
                                    "Relation Name": "article_tags",
                                    "Index Name": "article_tags_by_tag",
                                    "Actual Rows": 4,
                                }
                            ],
                        }
                    }
                ]
                node = assert_plan_uses_article_tags_index(plan, context=node_type)
                self.assertEqual(node["Index Name"], "article_tags_by_tag")

    def test_rejects_seq_scan_on_article_tags(self) -> None:
        plan = [
            {
                "Plan": {
                    "Node Type": "Hash Join",
                    "Plans": [
                        {
                            "Node Type": "Seq Scan",
                            "Relation Name": "article_tags",
                            "Actual Rows": 4254,
                        }
                    ],
                }
            }
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_plan_uses_article_tags_index(plan, context="seq-scan")
        self.assertIn("Seq Scan on article_tags", str(ctx.exception))

    def test_rejects_wrong_index_name(self) -> None:
        plan = [
            {
                "Plan": {
                    "Node Type": "Index Scan",
                    "Relation Name": "article_tags",
                    "Index Name": "article_tags_pkey",
                    "Actual Rows": 4,
                }
            }
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_plan_uses_article_tags_index(plan, context="wrong-index")
        self.assertIn("article_tags_by_tag", str(ctx.exception))

    def test_all_tags_oracle_accepts_single_scan_and_rejects_nested_loop_orphan_probes(
        self,
    ) -> None:
        good_plan = [
            {
                "Plan": {
                    "Node Type": "Sort",
                    "Plans": [
                        {
                            "Node Type": "HashAggregate",
                            "Plans": [
                                {
                                    "Node Type": "Hash Join",
                                    "Plans": [
                                        {
                                            "Node Type": "Seq Scan",
                                            "Relation Name": "article_tags",
                                            "Actual Loops": 1,
                                            "Actual Rows": 4254,
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                }
            }
        ]
        node = assert_all_tags_plan_has_no_orphan_probe_regression(good_plan)
        self.assertEqual(node["Actual Loops"], 1)

        parallel_plan = [
            {
                "Plan": {
                    "Node Type": "Gather",
                    "Plans": [
                        {
                            "Node Type": "Hash Join",
                            "Plans": [
                                {
                                    "Node Type": "Seq Scan",
                                    "Relation Name": "article_tags",
                                    "Actual Loops": 2,
                                    "Actual Rows": 2127,
                                }
                            ],
                        }
                    ],
                }
            }
        ]
        parallel_node = assert_all_tags_plan_has_no_orphan_probe_regression(parallel_plan)
        self.assertEqual(parallel_node["Actual Loops"], 2)

        regressed_plan = [
            {
                "Plan": {
                    "Node Type": "Nested Loop",
                    "Plans": [
                        {
                            "Node Type": "Seq Scan",
                            "Relation Name": "tags",
                            "Actual Loops": 1,
                            "Actual Rows": 552,
                        },
                        {
                            "Node Type": "Index Scan",
                            "Relation Name": "article_tags",
                            "Index Name": "article_tags_by_tag",
                            "Actual Loops": 552,
                            "Actual Rows": 8,
                        },
                    ],
                }
            }
        ]
        with self.assertRaises(AssertionError) as ctx:
            assert_all_tags_plan_has_no_orphan_probe_regression(regressed_plan)
        self.assertIn("repeated Nested Loop per-tag probes", str(ctx.exception))

    def test_parse_applied_migrations(self) -> None:
        self.assertEqual(parse_applied_migrations("migrations applied: [1, 2, 3]"), [1, 2, 3])
        self.assertEqual(parse_applied_migrations("migrations applied: [3]"), [3])
        self.assertEqual(parse_applied_migrations("migrations applied: []"), [])
        with self.assertRaises(AssertionError):
            parse_applied_migrations("unexpected output")


class TagIndexPlanTest(unittest.TestCase):
    client: ConduitApiClient
    pg: PostgresHelper
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitApiClient(_env("BASE_URL"))
        cls.pg = PostgresHelper(_env("PG_CONTAINER"))
        cls.run_uid = secrets.token_hex(4)

    def _register(self, label: str) -> tuple[str, str]:
        username = f"t263_{label}_{self.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-263-{label}-{self.run_uid}"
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

    def _create_article(
        self, token: str, label: str, tag_list: list[str]
    ) -> str:
        res = self.client.create_article(
            token,
            title=f"Tag Index {label} {self.run_uid}",
            description=f"description {label} {self.run_uid}",
            body=f"body {label} {self.run_uid}",
            tag_list=tag_list,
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
            WHERE schemaname = 'public' AND tablename = 'article_tags'
            ORDER BY indexname;
            """
        )
        indexes = dict(
            line.split("|", 1) for line in index_rows.splitlines() if "|" in line
        )
        self.assertIn(EXPECTED_INDEX_NAME, indexes)
        self.assertIn("article_tags_pkey", indexes)
        self.assertIn(
            "USING btree (tag_id)",
            indexes[EXPECTED_INDEX_NAME],
            f"unexpected index definition: {indexes[EXPECTED_INDEX_NAME]!r}",
        )

        mig_rows = self.pg.psql(
            "SELECT version || '|' || name FROM flick_migrations ORDER BY version;"
        ).splitlines()
        self.assertEqual(
            mig_rows[:3],
            ["1|conduit", "2|comments_by_article", "3|article_tags_by_tag"],
        )

    def test_02_clean_and_existing_database_migration_upgrade_from_v2_to_v3(self) -> None:
        clean_db = f"t263_clean_{self.run_uid}"
        upgrade_db = f"t263_upgrade_{self.run_uid}"

        self.addCleanup(
            self.pg.psql,
            f"DROP DATABASE IF EXISTS {clean_db} WITH (FORCE);",
        )
        self.addCleanup(
            self.pg.psql,
            f"DROP DATABASE IF EXISTS {upgrade_db} WITH (FORCE);",
        )

        # 1. Clean database: applies migrations 1, 2, 3 (plus any later migrations)
        #    and creates article_tags_by_tag.
        self.pg.psql(f"CREATE DATABASE {clean_db};")
        clean_applied = parse_applied_migrations(self.pg.run_migrator(clean_db))
        self.assertEqual(clean_applied[:3], [1, 2, 3])

        clean_idx = self.pg.psql(
            """
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'article_tags'
              AND indexname = 'article_tags_by_tag';
            """,
            db=clean_db,
        )
        self.assertIn("USING btree (tag_id)", clean_idx)
        self.assertEqual(parse_applied_migrations(self.pg.run_migrator(clean_db)), [])

        # 2. Existing database at migration 1+2 with pre-existing articles, active tag links,
        #    and orphan tags: applying migrations skips 1 and 2, runs 3, creates the index,
        #    and preserves every row.
        self.pg.psql(f"CREATE DATABASE {upgrade_db};")
        self.pg.psql(MIGRATION_1_AND_2_DDL, db=upgrade_db)
        self.pg.psql(
            """
            INSERT INTO users (username, email, password_hash, bio, image)
            VALUES ('legacy_u', 'legacy_u@example.com', 'hash', 'bio', NULL);

            INSERT INTO articles (slug, title, description, body, author_id, created_at, updated_at)
            VALUES
              ('legacy-a1', 'Legacy 1', 'Desc 1', 'Body 1', 1, '2025-01-01T00:00:00.000Z', '2025-01-01T00:00:00.000Z'),
              ('legacy-a2', 'Legacy 2', 'Desc 2', 'Body 2', 1, '2025-01-01T00:01:00.000Z', '2025-01-01T00:01:00.000Z');

            INSERT INTO tags (name) VALUES ('legacy-active-1'), ('legacy-active-2'), ('legacy-orphan');

            INSERT INTO article_tags (article_id, tag_id, position)
            VALUES
              (1, 1, 0),
              (1, 2, 1),
              (2, 1, 0);
            """,
            db=upgrade_db,
        )

        # Confirm index is absent prior to migration 3.
        before_idx = self.pg.psql(
            """
            SELECT count(*) FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'article_tags'
              AND indexname = 'article_tags_by_tag';
            """,
            db=upgrade_db,
        )
        self.assertEqual(before_idx, "0")

        upgrade_applied = parse_applied_migrations(self.pg.run_migrator(upgrade_db))
        self.assertNotIn(1, upgrade_applied)
        self.assertNotIn(2, upgrade_applied)
        self.assertEqual(upgrade_applied[:1], [3])

        after_idx = self.pg.psql(
            """
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'article_tags'
              AND indexname = 'article_tags_by_tag';
            """,
            db=upgrade_db,
        )
        self.assertIn("USING btree (tag_id)", after_idx)

        preserved_links = self.pg.psql(
            """
            SELECT a.slug || '|' || t.name || '|' || at.position
            FROM article_tags at
            JOIN articles a ON a.id = at.article_id
            JOIN tags t ON t.id = at.tag_id
            ORDER BY a.id, at.position;
            """,
            db=upgrade_db,
        ).splitlines()
        self.assertEqual(
            preserved_links,
            [
                "legacy-a1|legacy-active-1|0",
                "legacy-a1|legacy-active-2|1",
                "legacy-a2|legacy-active-1|0",
            ],
        )

        preserved_tags = self.pg.psql(
            "SELECT name FROM tags ORDER BY id;",
            db=upgrade_db,
        ).splitlines()
        self.assertEqual(
            preserved_tags,
            ["legacy-active-1", "legacy-active-2", "legacy-orphan"],
        )

        versions = self.pg.psql(
            "SELECT version || '|' || name FROM flick_migrations ORDER BY version;",
            db=upgrade_db,
        ).splitlines()
        self.assertEqual(
            versions[:3],
            ["1|conduit", "2|comments_by_article", "3|article_tags_by_tag"],
        )

        # Re-running migrator is a no-op.
        self.assertEqual(
            parse_applied_migrations(self.pg.run_migrator(upgrade_db)), []
        )

    def test_03_selective_tag_lookup_uses_article_tags_by_tag_without_all_tags_regression(
        self,
    ) -> None:
        seed_user = f"t263_plan_seed_{self.run_uid}"
        reader_user = f"t263_plan_reader_{self.run_uid}"
        tag_prefix = f"t263plan_{self.run_uid}_"
        rare_tag = f"{tag_prefix}rare"
        rare_article_row_numbers = (100, 350, 650, 900)
        expected_rare_count = len(rare_article_row_numbers)
        rare_rn_sql = ", ".join(str(rn) for rn in rare_article_row_numbers)

        def cleanup_seeded_data() -> None:
            self.pg.psql(
                """
                DELETE FROM users WHERE username IN (:'seed_user', :'reader_user');
                DELETE FROM tags t
                WHERE starts_with(t.name, :'tag_prefix')
                  AND NOT EXISTS (
                    SELECT 1 FROM article_tags at WHERE at.tag_id = t.id
                  );
                ANALYZE article_tags;
                ANALYZE tags;
                ANALYZE articles;
                """,
                variables={
                    "seed_user": seed_user,
                    "reader_user": reader_user,
                    "tag_prefix": tag_prefix,
                },
            )

        self.addCleanup(cleanup_seeded_data)

        # Seed isolated users, 1,000 articles, 50 active tags, 1 rare tag on 4 widely
        # scattered articles (~0.09% selectivity), 1 popular tag on 250 articles, and
        # 500 orphan tags in `tags` — interleaved in article_id order.
        seed_out = self.pg.psql(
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
                :'art_prefix' || '-' || g,
                'Tag Plan Article ' || g,
                'Desc ' || g,
                'Body ' || g,
                ins_seed.id,
                to_char(
                  timestamp '2025-01-01 00:00:00' + (g || ' minutes')::interval,
                  'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'
                ),
                to_char(
                  timestamp '2025-01-01 00:00:00' + (g || ' minutes')::interval,
                  'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'
                )
              FROM generate_series(1, 1000) AS g, ins_seed
              RETURNING id, slug
            ),
            numbered_articles AS (
              SELECT id, ROW_NUMBER() OVER (ORDER BY id) AS rn
              FROM ins_articles
            ),
            ins_rare AS (
              INSERT INTO tags (name) VALUES (:'rare_tag') RETURNING id
            ),
            ins_pop AS (
              INSERT INTO tags (name) VALUES (:'pop_tag') RETURNING id
            ),
            ins_active_tags AS (
              INSERT INTO tags (name)
              SELECT :'tag_prefix' || 'active_' || lpad(g::text, 3, '0')
              FROM generate_series(1, 50) AS g
              RETURNING id
            ),
            numbered_active AS (
              SELECT id, ROW_NUMBER() OVER (ORDER BY id) - 1 AS idx
              FROM ins_active_tags
            ),
            ins_orphans AS (
              INSERT INTO tags (name)
              SELECT :'tag_prefix' || 'orphan_' || lpad(g::text, 4, '0')
              FROM generate_series(1, 500) AS g
              RETURNING id
            ),
            raw_links AS (
              SELECT
                na.id AS article_id,
                nt.id AS tag_id,
                p AS position
              FROM numbered_articles na
              CROSS JOIN generate_series(0, 3) AS p
              JOIN numbered_active nt ON nt.idx = ((na.rn * 7 + p * 13) % 50)
              UNION ALL
              SELECT na.id, ins_rare.id, 99
              FROM numbered_articles na, ins_rare
              WHERE na.rn IN ("""
            + rare_rn_sql
            + """)
              UNION ALL
              SELECT na.id, ins_pop.id, 98
              FROM numbered_articles na, ins_pop
              WHERE na.rn % 4 = 0
            ),
            ins_links AS (
              INSERT INTO article_tags (article_id, tag_id, position)
              SELECT article_id, tag_id, position
              FROM raw_links
              ORDER BY article_id, position
              ON CONFLICT (article_id, tag_id) DO NOTHING
              RETURNING article_id
            )
            SELECT
              (SELECT id FROM ins_reader)::text
              || '|' || (SELECT count(*) FROM ins_links)::text
              || '|' || (SELECT count(*) FROM ins_orphans)::text;
            """,
            variables={
                "seed_user": seed_user,
                "reader_user": reader_user,
                "art_prefix": f"t263-plan-{self.run_uid}",
                "tag_prefix": tag_prefix,
                "rare_tag": rare_tag,
                "pop_tag": f"{tag_prefix}popular",
            },
        )
        reader_id, inserted_links, inserted_orphans = [
            int(part) for part in seed_out.split("|")
        ]
        self.assertGreaterEqual(inserted_links, 4000)
        self.assertEqual(inserted_orphans, 500)

        self.pg.psql(
            "ANALYZE article_tags; ANALYZE tags; ANALYZE articles; "
            "ANALYZE users; ANALYZE favorites; ANALYZE follows;"
        )

        # 1. Verify direct `?tag=` article list query (coordinating with #32) uses
        #    article_tags_by_tag under both custom and generic prepared-statement plans.
        for cache_mode in ("force_custom_plan", "force_generic_plan"):
            with self.subTest(query="direct_tag_list", plan_cache_mode=cache_mode):
                raw_plan = self.pg.psql(
                    f"""
                    PREPARE t263_direct_tag_list(bigint, text, integer, integer) AS
                    SELECT a.id, a.slug, a.title, a.description, a.created_at, a.updated_at,
                           a.author_id, u.username, u.bio, u.image,
                           count(fav.user_id) AS favorites,
                           count(mine.user_id) AS favorited,
                           count(fol.follower_id) AS following
                    FROM articles a
                    JOIN users u ON u.id = a.author_id
                    LEFT JOIN favorites fav ON fav.article_id = a.id
                    LEFT JOIN favorites mine ON mine.article_id = a.id AND mine.user_id = $1
                    LEFT JOIN follows fol ON fol.followed_id = u.id AND fol.follower_id = $1
                    WHERE a.id IN (
                      SELECT at.article_id
                      FROM article_tags at
                      JOIN tags t ON t.id = at.tag_id
                      WHERE t.name = $2
                    )
                    GROUP BY a.id, a.slug, a.title, a.description, a.created_at, a.updated_at,
                             a.author_id, u.username, u.bio, u.image
                    ORDER BY a.created_at DESC, a.id DESC
                    LIMIT $3 OFFSET $4;

                    SET plan_cache_mode = {cache_mode};
                    EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                    EXECUTE t263_direct_tag_list(:'reader_id'::bigint, :'rare_tag', 20, 0);
                    """,
                    variables={
                        "reader_id": str(reader_id),
                        "rare_tag": rare_tag,
                    },
                )
                parsed = json.loads(raw_plan[raw_plan.find("[") :])
                idx_node = assert_plan_uses_article_tags_index(
                    parsed,
                    expected_index=EXPECTED_INDEX_NAME,
                    context=f"direct-tag-list-{cache_mode}",
                )
                self.assertEqual(parsed[0]["Plan"]["Actual Rows"], expected_rare_count)
                self.assertEqual(idx_node.get("Actual Rows"), expected_rare_count)
                for node in collect_plan_nodes(parsed[0]["Plan"]):
                    if (
                        node.get("Relation Name") == "article_tags"
                        or node.get("Index Name") == EXPECTED_INDEX_NAME
                    ):
                        self.assertEqual(node.get("Rows Removed by Filter", 0), 0)
                        self.assertEqual(node.get("Rows Removed by Index Recheck", 0), 0)

            with self.subTest(query="direct_tag_total", plan_cache_mode=cache_mode):
                raw_plan = self.pg.psql(
                    f"""
                    PREPARE t263_direct_tag_total(text) AS
                    SELECT count(*) AS n
                    FROM articles a
                    WHERE a.id IN (
                      SELECT at.article_id
                      FROM article_tags at
                      JOIN tags t ON t.id = at.tag_id
                      WHERE t.name = $1
                    );

                    SET plan_cache_mode = {cache_mode};
                    EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                    EXECUTE t263_direct_tag_total(:'rare_tag');
                    """,
                    variables={"rare_tag": rare_tag},
                )
                parsed = json.loads(raw_plan[raw_plan.find("[") :])
                idx_node = assert_plan_uses_article_tags_index(
                    parsed,
                    expected_index=EXPECTED_INDEX_NAME,
                    context=f"direct-tag-total-{cache_mode}",
                )
                self.assertEqual(parsed[0]["Plan"]["Actual Rows"], 1)
                self.assertEqual(idx_node.get("Actual Rows"), expected_rare_count)
                for node in collect_plan_nodes(parsed[0]["Plan"]):
                    if (
                        node.get("Relation Name") == "article_tags"
                        or node.get("Index Name") == EXPECTED_INDEX_NAME
                    ):
                        self.assertEqual(node.get("Rows Removed by Filter", 0), 0)
                        self.assertEqual(node.get("Rows Removed by Index Recheck", 0), 0)

        # 2. Verify Articles.all_tags does not regress into repeated per-tag probes
        #    across the 500+ orphan rows in `tags`, and returns only active tags.
        expected_active_tags = int(
            self.pg.psql("SELECT count(DISTINCT tag_id) FROM article_tags;")
        )
        raw_all_tags = self.pg.psql(
            """
            EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
            SELECT t.name
            FROM tags t
            JOIN article_tags at ON at.tag_id = t.id
            GROUP BY t.id, t.name
            ORDER BY count(*) DESC, t.name;
            """
        )
        parsed_all_tags = json.loads(raw_all_tags[raw_all_tags.find("[") :])
        assert_all_tags_plan_has_no_orphan_probe_regression(
            parsed_all_tags, context="all-tags-orphan-heavy"
        )
        self.assertEqual(
            parsed_all_tags[0]["Plan"]["Actual Rows"],
            expected_active_tags,
        )

    def test_04_functional_preservation_tags_ranking_orphans_empty_and_tag_filter(
        self,
    ) -> None:
        case_uid = secrets.token_hex(4)
        backup_table = f"void_tagidx263_saved_{self.run_uid}_{case_uid}"
        created_tags: list[str] = []

        def cleanup_created_tags() -> None:
            for tag_name in created_tags:
                self.pg.psql(
                    """
                    DELETE FROM tags t
                    WHERE t.name = :'tag_name'
                      AND NOT EXISTS (
                        SELECT 1 FROM article_tags at WHERE at.tag_id = t.id
                      );
                    """,
                    variables={"tag_name": tag_name},
                )

        # Snapshot and clear pre-existing article_tags first, registering LIFO cleanup so
        # test users/articles/tags are removed BEFORE restoring pre-existing links.
        self.pg.snapshot_and_clear_article_tags(backup_table)
        self.addCleanup(self.pg.restore_article_tags, backup_table)
        self.addCleanup(cleanup_created_tags)

        _author, token = self._register(f"func_{case_uid}")

        p = f"t263_fn_{self.run_uid}_{case_uid}"
        orphan = f"{p}_00_orphan"
        tie1_a = f"{p}_aa_tie1_a"
        tie1_b = f"{p}_bb_tie1_b"
        tie2_a = f"{p}_mm_tie2_a"
        tie2_b = f"{p}_mm_tie2_b"
        top3 = f"{p}_zz_pop3"
        created_tags.extend([orphan, tie1_a, tie1_b, tie2_a, tie2_b, top3])

        # 1. Seed orphan row directly and verify empty GET /api/tags returns exact {"tags":[]}.
        self.pg.psql(
            "INSERT INTO tags (name) VALUES (:'name');",
            variables={"name": orphan},
        )
        empty_res = self.client.list_tags()
        self.assertEqual(
            empty_res[0], 200, f"empty tags failed: {_safe_response_summary(empty_res)}"
        )
        self.assertEqual(_media_type(empty_res[3]), "application/json")
        self.assertEqual(empty_res[1], {"tags": []})
        self.assertEqual(empty_res[2], '{"tags":[]}')

        # 2. Create 3 articles in order so id(tie2_b) < id(tie2_a) and id(tie1_a) < id(tie1_b),
        #    and verify exact COUNT(*) DESC, t.name ASC ranking with orphan exclusion.
        slug1 = self._create_article(token, f"a1_{case_uid}", [tie2_b, tie1_a, top3])
        slug2 = self._create_article(token, f"a2_{case_uid}", [tie2_a, tie1_b, top3])
        slug3 = self._create_article(token, f"a3_{case_uid}", [tie2_b, tie2_a, top3])

        ranked_res = self.client.list_tags()
        self.assertEqual(
            ranked_res[0],
            200,
            f"ranked tags failed: {_safe_response_summary(ranked_res)}",
        )
        self.assertEqual(
            ranked_res[1],
            {"tags": [top3, tie2_a, tie2_b, tie1_a, tie1_b]},
        )

        # 3. Verify GET /api/articles?tag=... returns exact matching articles and excludes
        #    orphan / unknown tags.
        rare_list = self.client.list_articles_by_tag(tie1_a)
        self.assertEqual(
            rare_list[0], 200, f"rare filter failed: {_safe_response_summary(rare_list)}"
        )
        self.assertEqual(rare_list[1]["articlesCount"], 1)
        self.assertEqual([a["slug"] for a in rare_list[1]["articles"]], [slug1])
        self.assertEqual(
            rare_list[1]["articles"][0]["tagList"], [tie2_b, tie1_a, top3]
        )

        pop_list = self.client.list_articles_by_tag(top3)
        self.assertEqual(
            pop_list[0], 200, f"pop filter failed: {_safe_response_summary(pop_list)}"
        )
        self.assertEqual(pop_list[1]["articlesCount"], 3)
        self.assertEqual(
            {a["slug"] for a in pop_list[1]["articles"]},
            {slug1, slug2, slug3},
        )

        for empty_tag in (orphan, f"{p}_does_not_exist"):
            miss_res = self.client.list_articles_by_tag(empty_tag)
            self.assertEqual(
                miss_res[0],
                200,
                f"empty tag filter failed: {_safe_response_summary(miss_res)}",
            )
            self.assertEqual(miss_res[1], {"articles": [], "articlesCount": 0})

        # 4. Clear tags on slug1 and delete slug2 -> tie1_a and tie1_b become orphans
        #    and disappear from both GET /api/tags and GET /api/articles?tag=...
        clear_res = self.client.update_article(token, slug1, {"tagList": []})
        self.assertEqual(
            clear_res[0],
            200,
            f"clear tagList failed: {_safe_response_summary(clear_res)}",
        )
        del_res = self.client.delete_article(token, slug2)
        self.assertEqual(
            del_res[0],
            204,
            f"delete article failed: {_safe_response_summary(del_res)}",
        )

        after_mut_tags = self.client.list_tags()
        self.assertEqual(after_mut_tags[0], 200)
        self.assertEqual(after_mut_tags[1], {"tags": [tie2_a, tie2_b, top3]})

        for cleared_tag in (tie1_a, tie1_b):
            cleared_list = self.client.list_articles_by_tag(cleared_tag)
            self.assertEqual(cleared_list[0], 200)
            self.assertEqual(cleared_list[1], {"articles": [], "articlesCount": 0})


if __name__ == "__main__":
    unittest.main()
