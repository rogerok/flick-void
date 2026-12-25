"""First-party HTTP/PostgreSQL regression tests for atomic article/tag writes (#46).

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  PG_CONTAINER=void-conduit-api-reg-db \
  SERVER_LOG_FILE=/tmp/conduit-server.log \
  python3 -m unittest discover -s e2e/api -p '*_test.py' -v
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import secrets
import subprocess
import time
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

BARRIER_CLASS_ID = 4646

ApiResponse = tuple[int, dict[str, Any], str]


@dataclass(frozen=True)
class BarrierHandle:
    wait_for_waiters: Callable[[int], None]
    release: Callable[[], None]


@dataclass(frozen=True)
class ArticleSnapshot:
    article_id: int
    slug: str
    title: str
    description: str
    body: str
    created_at: str
    updated_at: str
    xmin: str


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

    def create_article(
        self,
        token: str,
        *,
        title: str,
        description: str,
        body: str,
        tag_list: list[str] | None = None,
    ) -> ApiResponse:
        article: dict[str, Any] = {
            "title": title,
            "description": description,
            "body": body,
        }
        if tag_list is not None:
            article["tagList"] = tag_list
        return self.request("POST", "/api/articles", {"article": article}, token=token)

    def get_article(self, slug: str, token: str | None = None) -> ApiResponse:
        return self.request("GET", f"/api/articles/{slug}", token=token)

    def update_article(
        self,
        token: str | None,
        slug: str,
        article_fields: dict[str, Any],
    ) -> ApiResponse:
        return self.request(
            "PUT",
            f"/api/articles/{slug}",
            {"article": article_fields},
            token=token,
        )

    def list_articles(self, query: str = "") -> ApiResponse:
        suffix = f"?{query}" if query else ""
        return self.request("GET", f"/api/articles{suffix}")

    def list_tags(self) -> ApiResponse:
        return self.request("GET", "/api/tags")


class PostgresArticleHelper:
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

    def count_articles_by_title(self, title: str) -> int:
        return int(
            self.psql(
                "SELECT count(*) FROM articles WHERE title = :'title';",
                {"title": title},
            )
        )

    def count_tags_by_name(self, name: str) -> int:
        return int(
            self.psql(
                "SELECT count(*) FROM tags WHERE name = :'name';",
                {"name": name},
            )
        )

    def article_by_slug(self, slug: str) -> ArticleSnapshot | None:
        out = self.psql(
            """
            SELECT json_build_object(
              'article_id', id,
              'slug', slug,
              'title', title,
              'description', description,
              'body', body,
              'created_at', created_at,
              'updated_at', updated_at,
              'xmin', xmin::text
            )::text
            FROM articles
            WHERE slug = :'slug';
            """,
            {"slug": slug},
        )
        if not out:
            return None
        row = json.loads(out)
        return ArticleSnapshot(
            article_id=int(row["article_id"]),
            slug=str(row["slug"]),
            title=str(row["title"]),
            description=str(row["description"]),
            body=str(row["body"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            xmin=str(row["xmin"]),
        )

    def article_tags_ordered(self, article_id: int) -> list[tuple[int, str]]:
        out = self.psql(
            f"""
            SELECT json_build_array(at.position, t.name)::text
            FROM article_tags at
            JOIN tags t ON t.id = at.tag_id
            WHERE at.article_id = {article_id}
            ORDER BY at.position;
            """
        )
        rows: list[tuple[int, str]] = []
        for line in out.splitlines():
            if line:
                pos, name = json.loads(line)
                rows.append((int(pos), str(name)))
        return rows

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

    def unique_constraint_on_tags(self) -> str | None:
        out = self.psql(
            """
            SELECT c.conname
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(c.conkey)
            WHERE t.relname = 'tags' AND c.contype = 'u' AND a.attname = 'name'
            ORDER BY c.conname;
            """
        )
        return out or None

    @contextmanager
    def fail_later_article_tag_link(
        self,
        *,
        case_id: int,
        fail_tag_name: str,
        target_article_id: int | None = None,
    ) -> Generator[None]:
        """Inject a PostgreSQL failure in BEFORE INSERT ON article_tags on `fail_tag_name`
        strictly after at least one earlier link for the same article already succeeded."""
        trigger_name = f"void_fault46_link_{case_id}"
        func_name = f"void_fault46_link_fn_{case_id}"
        escaped_tag = fail_tag_name.replace("'", "''")
        article_filter = (
            ""
            if target_article_id is None
            else f"AND NEW.article_id = {target_article_id}"
        )

        try:
            self.psql(
                f"""
                CREATE OR REPLACE FUNCTION {func_name}() RETURNS trigger AS $$
                DECLARE
                  tag_name text;
                BEGIN
                  SELECT name INTO tag_name FROM tags WHERE id = NEW.tag_id;
                  IF tag_name = '{escaped_tag}' {article_filter}
                     AND NEW.position > 0
                     AND EXISTS (
                       SELECT 1 FROM article_tags WHERE article_id = NEW.article_id
                     ) THEN
                    RAISE EXCEPTION 'injected fault 46 on later tag link %', tag_name
                      USING ERRCODE = 'P0001';
                  END IF;
                  RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
                DROP TRIGGER IF EXISTS {trigger_name} ON article_tags;
                CREATE TRIGGER {trigger_name}
                  BEFORE INSERT ON article_tags
                  FOR EACH ROW
                  EXECUTE FUNCTION {func_name}();
                """
            )
            yield
        finally:
            self.psql(
                f"""
                DROP TRIGGER IF EXISTS {trigger_name} ON article_tags;
                DROP FUNCTION IF EXISTS {func_name}();
                """
            )

    @contextmanager
    def track_article_updates(
        self, *, case_id: int, article_id: int
    ) -> Generator[Callable[[], int]]:
        """Count SQL UPDATE statements hitting `articles` for `article_id`."""
        trigger_name = f"void_audit46_upd_{case_id}"
        func_name = f"void_audit46_upd_fn_{case_id}"
        table_name = f"void_audit46_log_{case_id}"

        def read_count() -> int:
            return int(self.psql(f"SELECT count(*) FROM {table_name};"))

        try:
            self.psql(
                f"""
                DROP TABLE IF EXISTS {table_name};
                CREATE TABLE {table_name} (
                  id bigint generated always as identity primary key,
                  article_id bigint not null
                );
                CREATE OR REPLACE FUNCTION {func_name}() RETURNS trigger AS $$
                BEGIN
                  IF NEW.id = {article_id} THEN
                    INSERT INTO {table_name} (article_id) VALUES (NEW.id);
                  END IF;
                  RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
                DROP TRIGGER IF EXISTS {trigger_name} ON articles;
                CREATE TRIGGER {trigger_name}
                  BEFORE UPDATE ON articles
                  FOR EACH ROW
                  EXECUTE FUNCTION {func_name}();
                """
            )
            yield read_count
        finally:
            self.psql(
                f"""
                DROP TRIGGER IF EXISTS {trigger_name} ON articles;
                DROP FUNCTION IF EXISTS {func_name}();
                DROP TABLE IF EXISTS {table_name};
                """
            )

    def _waiting_advisory_lock_count(self, case_id: int) -> int:
        out = self.psql(
            f"""
            SELECT count(*) FROM pg_locks
            WHERE locktype = 'advisory'
              AND classid = {BARRIER_CLASS_ID}
              AND objid = {case_id}
              AND objsubid = 2
              AND NOT granted;
            """
        )
        return int(out)

    @contextmanager
    def tag_insert_barrier(
        self, *, case_id: int, tag_name: str
    ) -> Generator[BarrierHandle]:
        """Hold an advisory lock so concurrent INSERT INTO tags for `tag_name` overlap."""
        trigger_name = f"void_race46_tag_{case_id}"
        func_name = f"void_race46_tag_fn_{case_id}"

        holder = subprocess.Popen(
            self._psql_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        holder_stdin = holder.stdin
        holder_stdout = holder.stdout
        if holder_stdin is None or holder_stdout is None:
            raise RuntimeError("psql barrier process missing stdio pipes")
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            try:
                holder_stdin.write(
                    f"SELECT pg_advisory_unlock({BARRIER_CLASS_ID}, {case_id});\n"
                    "SELECT 'UNLOCKED';\n"
                )
                holder_stdin.flush()
                holder_stdout.readline()
                holder_stdin.write("\\q\n")
                holder_stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                for stream in (holder.stdin, holder.stdout, holder.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                try:
                    holder.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    holder.wait(timeout=5)

        def wait_for_waiters(expected: int, timeout_s: float = 15.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if self._waiting_advisory_lock_count(case_id) >= expected:
                    return
                time.sleep(0.05)
            observed = self._waiting_advisory_lock_count(case_id)
            raise AssertionError(
                f"timed out waiting for {expected} backends on barrier {case_id}; "
                f"observed {observed}"
            )

        try:
            holder_stdin.write(
                f"SELECT pg_advisory_lock({BARRIER_CLASS_ID}, {case_id});\n"
                "SELECT 'LOCKED';\n"
            )
            holder_stdin.flush()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                line = holder_stdout.readline()
                if not line:
                    err = holder.stderr.read() if holder.stderr else ""
                    raise RuntimeError(f"barrier holder exited early: {err}")
                if line.strip() == "LOCKED":
                    break
            else:
                raise RuntimeError("barrier lock did not confirm")

            escaped_tag = tag_name.replace("'", "''")
            self.psql(
                f"""
                CREATE OR REPLACE FUNCTION {func_name}() RETURNS trigger AS $$
                BEGIN
                  IF NEW.name = '{escaped_tag}' THEN
                    PERFORM pg_advisory_xact_lock({BARRIER_CLASS_ID}, {case_id});
                  END IF;
                  RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
                DROP TRIGGER IF EXISTS {trigger_name} ON tags;
                CREATE TRIGGER {trigger_name}
                  BEFORE INSERT ON tags
                  FOR EACH ROW
                  EXECUTE FUNCTION {func_name}();
                """
            )
            yield BarrierHandle(wait_for_waiters=wait_for_waiters, release=release)
        finally:
            release()
            self.psql(
                f"""
                DROP TRIGGER IF EXISTS {trigger_name} ON tags;
                DROP FUNCTION IF EXISTS {func_name}();
                """
            )


class AtomicArticleTagsTest(unittest.TestCase):
    client: ConduitApiClient
    pg: PostgresArticleHelper
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitApiClient(_env("BASE_URL"))
        cls.pg = PostgresArticleHelper(_env("PG_CONTAINER"))
        cls.run_uid = secrets.token_hex(4)

    def _prefix(self, label: str) -> str:
        return f"a46_{label}_{self.run_uid}"

    def _register(self, label: str) -> tuple[str, str]:
        username = self._prefix(label)
        email = f"{username}@example.com"
        st, body, raw = self.client.register(username, email, "password123")
        self.assertEqual(st, 201, f"register failed: {st} {raw}")
        return username, body["user"]["token"]

    def test_01_tags_table_has_expected_unique_constraint(self) -> None:
        self.assertEqual(self.pg.unique_constraint_on_tags(), "tags_name_key")

    def test_02_failed_create_rolls_back_article_new_tags_and_links(self) -> None:
        prefix = self._prefix("create_fail")
        author, token = self._register("create_author")
        shared_tag = f"{prefix}_shared"
        first_new_tag = f"{prefix}_first_new"
        fail_tag = f"{prefix}_fail_second"
        baseline_title = f"{prefix}_baseline"
        failed_title = f"{prefix}_aborted_article"

        # Seed baseline article that owns `shared_tag`.
        st, b_base, r_base = self.client.create_article(
            token,
            title=baseline_title,
            description="baseline desc",
            body="baseline body",
            tag_list=[shared_tag],
        )
        self.assertEqual(st, 201, r_base)
        base_slug = b_base["article"]["slug"]
        base_row = self.pg.article_by_slug(base_slug)
        assert base_row is not None

        # Fail the third link after shared_tag (pos 0) and first_new_tag (pos 1) succeed.
        with self.pg.fail_later_article_tag_link(case_id=1, fail_tag_name=fail_tag):
            st, _, raw = self.client.create_article(
                token,
                title=failed_title,
                description="should roll back",
                body="should roll back body",
                tag_list=[shared_tag, first_new_tag, fail_tag],
            )
        self.assertGreaterEqual(st, 500, f"expected 500 on trigger failure, got {st}: {raw}")

        # Verify from a separate PostgreSQL connection: no article, no new tags, no extra links.
        self.assertEqual(self.pg.count_articles_by_title(failed_title), 0)
        self.assertEqual(self.pg.count_tags_by_name(first_new_tag), 0)
        self.assertEqual(self.pg.count_tags_by_name(fail_tag), 0)
        self.assertEqual(self.pg.count_tags_by_name(shared_tag), 1)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(shared_tag), 1)
        self.assertEqual(self.pg.article_tags_ordered(base_row.article_id), [(0, shared_tag)])

        # Fresh API reads see only baseline article and shared tag.
        st, listed, raw_list = self.client.list_articles(f"author={author}")
        self.assertEqual(st, 200, raw_list)
        self.assertEqual([a["title"] for a in listed["articles"]], [baseline_title])
        st, tags_body, raw_tags = self.client.list_tags()
        self.assertEqual(st, 200, raw_tags)
        self.assertIn(shared_tag, tags_body["tags"])
        self.assertNotIn(first_new_tag, tags_body["tags"])
        self.assertNotIn(fail_tag, tags_body["tags"])

    def test_03_failed_update_preserves_old_fields_timestamp_links_and_shared_tags(
        self,
    ) -> None:
        prefix = self._prefix("update_fail")
        _, alice_token = self._register("upd_alice")
        _, bob_token = self._register("upd_bob")

        shared_tag = f"{prefix}_shared"
        old_t1 = f"{prefix}_old_1"
        old_t2 = f"{prefix}_old_2"
        new_t1 = f"{prefix}_new_1"
        new_t2 = f"{prefix}_new_2"
        fail_tag = f"{prefix}_fail_tag"

        # Bob holds an independent article referencing `shared_tag`.
        st, bob_art, bob_raw = self.client.create_article(
            bob_token,
            title=f"{prefix}_bob_title",
            description="bob desc",
            body="bob body",
            tag_list=[shared_tag],
        )
        self.assertEqual(st, 201, bob_raw)
        bob_row = self.pg.article_by_slug(bob_art["article"]["slug"])
        assert bob_row is not None

        # Alice creates target article with 3 ordered tags including `shared_tag`.
        old_title = f"{prefix}_old_title"
        old_desc = "old description"
        old_body = "old body"
        st, created, raw_create = self.client.create_article(
            alice_token,
            title=old_title,
            description=old_desc,
            body=old_body,
            tag_list=[old_t1, shared_tag, old_t2],
        )
        self.assertEqual(st, 201, raw_create)
        slug = created["article"]["slug"]
        before = self.pg.article_by_slug(slug)
        assert before is not None
        self.assertEqual(
            self.pg.article_tags_ordered(before.article_id),
            [(0, old_t1), (1, shared_tag), (2, old_t2)],
        )

        # Fail the second link (`fail_tag`) after deleting old links and inserting `new_t1`.
        with self.pg.fail_later_article_tag_link(
            case_id=2,
            fail_tag_name=fail_tag,
            target_article_id=before.article_id,
        ):
            st, _, raw_upd = self.client.update_article(
                alice_token,
                slug,
                {
                    "title": f"{prefix}_failed_new_title",
                    "description": "failed new desc",
                    "body": "failed new body",
                    "tagList": [new_t1, fail_tag],
                },
            )
        self.assertGreaterEqual(
            st, 500, f"expected 500 on update trigger failure, got {st}: {raw_upd}"
        )

        # Separate PostgreSQL connection verifies complete rollback.
        after_fail = self.pg.article_by_slug(slug)
        assert after_fail is not None
        self.assertEqual(after_fail.title, old_title)
        self.assertEqual(after_fail.description, old_desc)
        self.assertEqual(after_fail.body, old_body)
        self.assertEqual(after_fail.updated_at, before.updated_at)
        self.assertEqual(
            self.pg.article_tags_ordered(before.article_id),
            [(0, old_t1), (1, shared_tag), (2, old_t2)],
        )
        self.assertEqual(self.pg.count_tags_by_name(new_t1), 0)
        self.assertEqual(self.pg.count_tags_by_name(fail_tag), 0)
        self.assertEqual(self.pg.article_tags_ordered(bob_row.article_id), [(0, shared_tag)])

        # Tag-only update failure also rolls back updatedAt and preserves old ordered links.
        with self.pg.fail_later_article_tag_link(
            case_id=20,
            fail_tag_name=fail_tag,
            target_article_id=before.article_id,
        ):
            st, _, raw_tag_upd = self.client.update_article(
                alice_token,
                slug,
                {"tagList": [new_t1, fail_tag]},
            )
        self.assertGreaterEqual(
            st,
            500,
            f"expected 500 on tag-only update trigger failure, got {st}: {raw_tag_upd}",
        )
        after_tag_fail = self.pg.article_by_slug(slug)
        assert after_tag_fail is not None
        self.assertEqual(after_tag_fail.updated_at, before.updated_at)
        self.assertEqual(
            self.pg.article_tags_ordered(before.article_id),
            [(0, old_t1), (1, shared_tag), (2, old_t2)],
        )
        self.assertEqual(self.pg.count_tags_by_name(new_t1), 0)
        self.assertEqual(self.pg.count_tags_by_name(fail_tag), 0)

        # Fresh GET confirms persisted state matches old article.
        st, got, raw_got = self.client.get_article(slug)
        self.assertEqual(st, 200, raw_got)
        self.assertEqual(got["article"]["title"], old_title)
        self.assertEqual(got["article"]["description"], old_desc)
        self.assertEqual(got["article"]["body"], old_body)
        self.assertEqual(got["article"]["updatedAt"], before.updated_at)
        self.assertEqual(got["article"]["tagList"], [old_t1, shared_tag, old_t2])

        # Once trigger is gone, a valid update commits cleanly and is visible on fresh read.
        time.sleep(0.01)
        new_title = f"{prefix}_committed_title"
        st, upd_ok, raw_ok = self.client.update_article(
            alice_token,
            slug,
            {
                "title": new_title,
                "description": "committed desc",
                "body": "committed body",
                "tagList": [new_t1, shared_tag, new_t2],
            },
        )
        self.assertEqual(st, 200, raw_ok)
        self.assertEqual(upd_ok["article"]["title"], new_title)
        self.assertEqual(upd_ok["article"]["tagList"], [new_t1, shared_tag, new_t2])
        self.assertNotEqual(upd_ok["article"]["updatedAt"], before.updated_at)

        st, fresh, raw_fresh = self.client.get_article(slug)
        self.assertEqual(st, 200, raw_fresh)
        self.assertEqual(fresh["article"]["title"], new_title)
        self.assertEqual(fresh["article"]["description"], "committed desc")
        self.assertEqual(fresh["article"]["body"], "committed body")
        self.assertEqual(fresh["article"]["tagList"], [new_t1, shared_tag, new_t2])
        self.assertEqual(
            self.pg.article_tags_ordered(before.article_id),
            [(0, new_t1), (1, shared_tag), (2, new_t2)],
        )
        self.assertEqual(self.pg.article_tags_ordered(bob_row.article_id), [(0, shared_tag)])

    def test_04_taglist_omission_empty_clear_null_422_and_dedup_order(self) -> None:
        prefix = self._prefix("tags")
        _, token = self._register("tag_owner")
        _, other_token = self._register("tag_other")

        t1, t2, t3 = f"{prefix}_alpha", f"{prefix}_beta", f"{prefix}_gamma"
        # Shared tag on another article must remain intact when first article clears tags.
        st, _, raw_other = self.client.create_article(
            other_token,
            title=f"{prefix}_other",
            description="other",
            body="other",
            tag_list=[t1],
        )
        self.assertEqual(st, 201, raw_other)

        # Create with whitespace, blank items, and duplicates -> preserves first occurrence order.
        st, created, raw_create = self.client.create_article(
            token,
            title=f"{prefix}_main",
            description="desc",
            body="body",
            tag_list=[f"  {t1} ", "", t2, t1, "   ", t3, f"{t2}  "],
        )
        self.assertEqual(st, 201, raw_create)
        slug = created["article"]["slug"]
        self.assertEqual(created["article"]["tagList"], [t1, t2, t3])

        snap0 = self.pg.article_by_slug(slug)
        assert snap0 is not None
        self.assertEqual(
            self.pg.article_tags_ordered(snap0.article_id),
            [(0, t1), (1, t2), (2, t3)],
        )

        # 1) Omitted tagList preserves existing ordered tags and updates body + updatedAt.
        time.sleep(0.01)
        st, upd1, raw1 = self.client.update_article(
            token, slug, {"body": "body v2"}
        )
        self.assertEqual(st, 200, raw1)
        self.assertEqual(upd1["article"]["body"], "body v2")
        self.assertEqual(upd1["article"]["tagList"], [t1, t2, t3])
        self.assertNotEqual(upd1["article"]["updatedAt"], snap0.updated_at)

        snap1 = self.pg.article_by_slug(slug)
        assert snap1 is not None
        self.assertEqual(
            self.pg.article_tags_ordered(snap1.article_id),
            [(0, t1), (1, t2), (2, t3)],
        )

        # 2) tagList: null -> 422 and preserves everything.
        st, err_null, raw_null = self.client.update_article(
            token, slug, {"tagList": None}
        )
        self.assertEqual(st, 422, raw_null)
        self.assertEqual(err_null["errors"]["tagList"], ["can't be null"])
        snap_after_null = self.pg.article_by_slug(slug)
        assert snap_after_null is not None
        self.assertEqual(snap_after_null.updated_at, snap1.updated_at)
        self.assertEqual(
            self.pg.article_tags_ordered(snap1.article_id),
            [(0, t1), (1, t2), (2, t3)],
        )

        # 3) tagList-only non-empty update normalizes, deduplicates, mutates updatedAt.
        time.sleep(0.01)
        st, upd2, raw2 = self.client.update_article(
            token,
            slug,
            {"tagList": [f" {t3}", t1, "", t3, f" {t2} "]},
        )
        self.assertEqual(st, 200, raw2)
        self.assertEqual(upd2["article"]["tagList"], [t3, t1, t2])
        self.assertNotEqual(upd2["article"]["updatedAt"], snap1.updated_at)
        snap2 = self.pg.article_by_slug(slug)
        assert snap2 is not None
        self.assertEqual(snap2.updated_at, upd2["article"]["updatedAt"])
        self.assertEqual(
            self.pg.article_tags_ordered(snap2.article_id),
            [(0, t3), (1, t1), (2, t2)],
        )

        # 4) tagList: [] clears all tags on this article and updates updatedAt, leaving `t1` in tags.
        time.sleep(0.01)
        st, upd3, raw3 = self.client.update_article(token, slug, {"tagList": []})
        self.assertEqual(st, 200, raw3)
        self.assertEqual(upd3["article"]["tagList"], [])
        self.assertNotEqual(upd3["article"]["updatedAt"], snap2.updated_at)

        st, fresh, raw_fresh = self.client.get_article(slug)
        self.assertEqual(st, 200, raw_fresh)
        self.assertEqual(fresh["article"]["tagList"], [])
        self.assertEqual(self.pg.article_tags_ordered(snap2.article_id), [])
        self.assertEqual(self.pg.count_tags_by_name(t1), 1)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(t1), 1)

        # 5) Whitespace-only tagList clears tags and advances updatedAt.
        st, _, raw_seed = self.client.update_article(token, slug, {"tagList": [t2]})
        self.assertEqual(st, 200, raw_seed)
        snap_seeded = self.pg.article_by_slug(slug)
        assert snap_seeded is not None
        time.sleep(0.01)
        st, upd4, raw4 = self.client.update_article(
            token, slug, {"tagList": ["   ", "\t"]}
        )
        self.assertEqual(st, 200, raw4)
        self.assertEqual(upd4["article"]["tagList"], [])
        self.assertNotEqual(upd4["article"]["updatedAt"], snap_seeded.updated_at)
        self.assertEqual(self.pg.article_tags_ordered(snap_seeded.article_id), [])

    def test_05_empty_edit_is_strict_noop_after_auth_and_validation(self) -> None:
        prefix = self._prefix("noop")
        _, owner_token = self._register("noop_owner")
        _, other_token = self._register("noop_other")
        t1, t2 = f"{prefix}_t1", f"{prefix}_t2"

        st, created, raw_create = self.client.create_article(
            owner_token,
            title=f"{prefix}_title",
            description="noop desc",
            body="noop body",
            tag_list=[t1, t2],
        )
        self.assertEqual(st, 201, raw_create)
        slug = created["article"]["slug"]
        before = self.pg.article_by_slug(slug)
        assert before is not None

        with self.pg.track_article_updates(
            case_id=1, article_id=before.article_id
        ) as update_count:
            time.sleep(0.01)

            # Authorized `{}` returns 200 with zero SQL UPDATEs and identical xmin/updatedAt.
            st, body_ok, raw_ok = self.client.update_article(owner_token, slug, {})
            self.assertEqual(st, 200, raw_ok)
            self.assertEqual(body_ok["article"]["title"], before.title)
            self.assertEqual(body_ok["article"]["description"], before.description)
            self.assertEqual(body_ok["article"]["body"], before.body)
            self.assertEqual(body_ok["article"]["updatedAt"], before.updated_at)
            self.assertEqual(body_ok["article"]["tagList"], [t1, t2])
            self.assertEqual(update_count(), 0)

            after_noop = self.pg.article_by_slug(slug)
            assert after_noop is not None
            self.assertEqual(after_noop.updated_at, before.updated_at)
            self.assertEqual(after_noop.xmin, before.xmin)
            self.assertEqual(
                self.pg.article_tags_ordered(before.article_id),
                [(0, t1), (1, t2)],
            )

            # Unauthorized / non-owner / missing / invalid payloads are still rejected.
            st, _, raw_unauth = self.client.update_article(None, slug, {})
            self.assertEqual(st, 401, raw_unauth)

            st, _, raw_bad_tok = self.client.update_article("invalid.jwt.token", slug, {})
            self.assertEqual(st, 401, raw_bad_tok)

            st, _, raw_forbid = self.client.update_article(other_token, slug, {})
            self.assertEqual(st, 403, raw_forbid)

            st, _, raw_missing = self.client.update_article(
                owner_token, f"{prefix}-missing-slug", {}
            )
            self.assertEqual(st, 404, raw_missing)

            st, err_null, raw_null = self.client.update_article(
                owner_token, slug, {"tagList": None}
            )
            self.assertEqual(st, 422, raw_null)
            self.assertEqual(err_null["errors"]["tagList"], ["can't be null"])

            st, err_blank, raw_blank = self.client.update_article(
                owner_token, slug, {"title": "   "}
            )
            self.assertEqual(st, 422, raw_blank)
            self.assertEqual(err_blank["errors"]["title"], ["can't be blank"])

            # Authorization must precede payload validation (401/403 even with invalid payload).
            st, _, raw_unauth_bad = self.client.update_article(
                None, slug, {"tagList": None}
            )
            self.assertEqual(st, 401, raw_unauth_bad)

            st, _, raw_forbid_bad = self.client.update_article(
                other_token, slug, {"tagList": None}
            )
            self.assertEqual(st, 403, raw_forbid_bad)

            self.assertEqual(update_count(), 0)
            after_rejected = self.pg.article_by_slug(slug)
            assert after_rejected is not None
            self.assertEqual(after_rejected.xmin, before.xmin)
            self.assertEqual(after_rejected.updated_at, before.updated_at)

    def test_06_concurrent_create_with_same_new_tag_succeeds_atomically(self) -> None:
        prefix = self._prefix("tag_race")
        _, tok1 = self._register("race_1")
        _, tok2 = self._register("race_2")
        shared_new_tag = f"{prefix}_brand_new"

        with (
            self.pg.tag_insert_barrier(case_id=1, tag_name=shared_new_tag) as barrier,
            concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
        ):
            fut_1 = pool.submit(
                self.client.create_article,
                tok1,
                title=f"{prefix}_art_1",
                description="desc 1",
                body="body 1",
                tag_list=[shared_new_tag],
            )
            fut_2 = pool.submit(
                self.client.create_article,
                tok2,
                title=f"{prefix}_art_2",
                description="desc 2",
                body="body 2",
                tag_list=[shared_new_tag],
            )
            barrier.wait_for_waiters(2)
            barrier.release()
            res_1 = fut_1.result(timeout=20)
            res_2 = fut_2.result(timeout=20)

        self.assertEqual(res_1[0], 201, res_1[2])
        self.assertEqual(res_2[0], 201, res_2[2])
        self.assertEqual(self.pg.count_tags_by_name(shared_new_tag), 1)
        self.assertEqual(self.pg.count_article_tag_links_by_tag_name(shared_new_tag), 2)

        for _, body, raw in (res_1, res_2):
            slug = body["article"]["slug"]
            st, fresh, raw_fresh = self.client.get_article(slug)
            self.assertEqual(st, 200, raw_fresh)
            self.assertEqual(fresh["article"]["tagList"], [shared_new_tag])


if __name__ == "__main__":
    unittest.main()
