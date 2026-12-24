#!/usr/bin/env python3
"""Unit tests for `scripts/check-sql-hygiene.py` (`VOID-07`)."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType


def _load_checker() -> ModuleType:
    script_path = Path(__file__).resolve().parent / "check-sql-hygiene.py"
    spec = importlib.util.spec_from_file_location("check_sql_hygiene", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_sql_hygiene"] = module
    spec.loader.exec_module(module)
    return module


checker = _load_checker()


class SqlHygieneSourceTests(unittest.TestCase):
    def test_catches_is_null_capture_variants(self) -> None:
        source = """
module App.Articles exposing (..)
import Sql exposing (Pg)

let matching f = sql {
  from a in Articles
  where (is_null $(f.slug) || a.slug == $(f.slug))
    && (is_null $author || a.author == $author)
    && (is_null $f.tag || a.tag == $f.tag)
    && not (is_not_null ($(f.feed)))
  select a.id
}
"""
        violations = checker.analyze_flick_source("examples/app/src/Articles.fl", source)
        sql01 = [v for v in violations if v.rule == "SQL-01"]
        self.assertEqual(len(sql01), 4)

    def test_catches_is_null_on_named_query_param_including_subquery(self) -> None:
        source = """
module App.Articles exposing (..)
import Sql exposing (Pg)

let search = sql params {
  from a in Articles
  where (is_null params.slug || a.slug == params.slug)
    && is_in a.id (sql {
      from at in ArticleTags
      where is_null params.tag || at.name == params.tag
      select at.article_id
    })
  select a.id
}
"""
        violations = checker.analyze_flick_source("examples/app/src/Articles.fl", source)
        sql01 = [v for v in violations if v.rule == "SQL-01"]
        self.assertEqual(len(sql01), 2)

    def test_allows_is_null_on_table_column(self) -> None:
        source = """
module App.Users exposing (..)
import Sql exposing (Pg)

let active_users = sql {
  from u in Users
  where is_null u.deleted_at && is_not_null u.confirmed_at
  select u.id
}
"""
        violations = checker.analyze_flick_source("examples/app/src/Users.fl", source)
        self.assertEqual(violations, [])

    def test_ignores_comments_and_strings(self) -> None:
        source = """
module App.Docs exposing (..)
import Sql exposing (Pg)

// Never write: sql { from a in Articles; where is_null $x || a.slug == $x; select a.id }
/* Nested /* sql { from a in Articles; where is_null $y; select a.id } */ comment */
let note = "sql { from a in Articles; where is_null $z; select a.id }"
let raw_note = r#"Sql.unsafe_query [Sql.unsafe_text "SELECT 1"]"#

let clean slug = sql {
  from a in Articles
  where a.slug == $slug
  select a.id
}
"""
        violations = checker.analyze_flick_source("examples/app/src/Docs.fl", source)
        self.assertEqual(violations, [])

    def test_catches_coalesce_bypass_in_where_but_allows_in_select(self) -> None:
        source = """
module App.Bypass exposing (..)
import Sql exposing (Pg)

let bad slug = sql {
  from a in Articles
  where a.slug == coalesce $slug a.slug
  select a.id
}

let bad_param = sql p {
  from a in Articles
  where a.slug == coalesce p.slug a.slug
  select a.id
}

let bad_after_keyword_capture from slug = sql {
  from a in Articles
  where a.created_at >= $from && a.slug == coalesce $slug a.slug
  select a.id
}

let good_select fallback = sql {
  from u in Users
  select { bio = coalesce u.bio $fallback }
}
"""
        violations = checker.analyze_flick_source("examples/app/src/Bypass.fl", source)
        sql02 = [v for v in violations if v.rule == "SQL-02"]
        self.assertEqual(len(sql02), 3)

    def test_catches_self_table_in_subquery_inline_and_spliced(self) -> None:
        source = """
module App.Articles exposing (..)
import Sql exposing (Pg)

let matching slug =
  let normalized = slug
  sql {
    from a in Articles
    where a.slug == $normalized
    select a.id
  }

let via_spliced slug = sql {
  from a in Articles
  where is_in a.id $(matching slug)
  select a.id
}

let via_inline slug = sql {
  from a in Articles
  where is_in a.id (sql {
    from a2 in Articles
    where a2.slug == $slug
    select a2.id
  })
  select a.id
}

let cross_table_is_ok tag = sql {
  from a in Articles
  where is_in a.id (sql {
    from at in ArticleTags
    where at.tag == $tag
    select at.article_id
  })
  select a.id
}

let dotted_capture_is_not_helper matching = sql {
  from a in Articles
  where is_in a.id $matching.tag_articles
  select a.id
}
"""
        violations = checker.analyze_flick_source("examples/app/src/Articles.fl", source)
        sql03 = [v for v in violations if v.rule == "SQL-03"]
        self.assertEqual(len(sql03), 2)

    def test_catches_raw_sql_outside_void_query_including_alias_and_unqualified(self) -> None:
        qualified = """
module App.Bad1 exposing (..)
import Sql as S

let q () = S.unsafe_query [S.unsafe_text "select 1"] decoder
"""
        v1 = checker.analyze_flick_source("examples/app/src/Bad1.fl", qualified)
        self.assertEqual([v.rule for v in v1], ["SQL-04", "SQL-04"])

        unqualified = """
module App.Bad2 exposing (..)
import Sql exposing (unsafe_query, unsafe_text)

let q () = unsafe_query [unsafe_text "select 1"] decoder
"""
        v2 = checker.analyze_flick_source("examples/app/src/Bad2.fl", unqualified)
        self.assertEqual([v.rule for v in v2], ["SQL-04", "SQL-04"])

        wildcard = """
module App.Bad3 exposing (..)
import Sql exposing (..)

let q () = unsafe_query [unsafe_text "select 1"] decoder
"""
        v_wild = checker.analyze_flick_source("examples/app/src/Bad3.fl", wildcard)
        self.assertEqual([v.rule for v in v_wild], ["SQL-04", "SQL-04"])

        # Field labels, type annotations, and local shadowing definitions must not false-positive.
        benign_record_and_local = """
module App.OkRawNames exposing (..)
import Sql exposing (..)

type alias Note = { unsafe_text : String; unsafe_query : String }

let make_note s = { unsafe_text = s; unsafe_query = s }
let unsafe_text s = s
let use_local s = unsafe_text s
"""
        v_benign = checker.analyze_flick_source(
            "examples/app/src/OkRawNames.fl", benign_record_and_local
        )
        self.assertEqual(v_benign, [])

        allowed = """
module Void.Query.Pg exposing (..)
import Sql

let q () = Sql.unsafe_query [Sql.unsafe_text "select 1"] decoder
"""
        v3 = checker.analyze_flick_source("packages/void-query/src/Void/Query/Pg.fl", allowed)
        self.assertEqual(v3, [])

    def test_file_contains_sql_skips_database_only_modules(self) -> None:
        db_only = """
module App.Handler exposing (..)
import Database exposing (Database)

let ping () = ()
"""
        self.assertFalse(checker._file_contains_sql(db_only))
        with_sql_block = """
module App.People exposing (..)
import Database exposing (Database)

let by_id id =
  let q = sql {
    from u in Users
    where u.id == $id
    select u
  }
  q
"""
        self.assertTrue(checker._file_contains_sql(with_sql_block))

    def test_catches_multiplying_left_joins_with_group_by_and_count(self) -> None:
        bad = """
module App.Stats exposing (..)
import Sql exposing (Pg)

let q reader = sql {
  from a in Articles
  left_join fav in Favorites on fav.article_id == a.id
  left_join fol in Follows on fol.followed_id == a.author_id && fol.follower_id == $reader
  group_by a.id
  select { id = a.id; favs = count fav.user_id; following = count fol.follower_id }
}
"""
        v_bad = checker.analyze_flick_source("examples/app/src/Stats.fl", bad)
        self.assertEqual([v.rule for v in v_bad], ["SQL-05"])

        single_left_join = """
module App.Comments exposing (..)
import Sql exposing (Pg)

let q reader article = sql {
  from c in Comments
  left_join fol in Follows on fol.followed_id == c.author_id && fol.follower_id == $reader
  where c.article_id == $article
  group_by c.id
  select { id = c.id; following = count fol.follower_id }
}
"""
        v_ok = checker.analyze_flick_source("examples/app/src/Comments.fl", single_left_join)
        self.assertEqual(v_ok, [])

        # Record label named `count` in `select { count = a.id }` is NOT a `count` aggregate.
        label_named_count = """
module App.Labels exposing (..)
import Sql exposing (Pg)

let q reader = sql {
  from a in Articles
  left_join fav in Favorites on fav.article_id == a.id
  left_join fol in Follows on fol.followed_id == a.author_id && fol.follower_id == $reader
  group_by a.id, a.slug
  select { id = a.id; count = a.slug }
}
"""
        v_label = checker.analyze_flick_source("examples/app/src/Labels.fl", label_named_count)
        self.assertEqual(v_label, [])

        # Record label named `count` WITH a real `count` aggregate on RHS still triggers SQL-05.
        label_and_agg = """
module App.LabelAndAgg exposing (..)
import Sql exposing (Pg)

let q reader = sql {
  from a in Articles
  left_join fav in Favorites on fav.article_id == a.id
  left_join fol in Follows on fol.followed_id == a.author_id && fol.follower_id == $reader
  group_by a.id
  select { id = a.id; count = count fav.user_id }
}
"""
        v_both = checker.analyze_flick_source("examples/app/src/LabelAndAgg.fl", label_and_agg)
        self.assertEqual([v.rule for v in v_both], ["SQL-05"])


class SqlHygieneGeneratedTests(unittest.TestCase):
    def test_catches_generated_catch_all_sql_and_allows_column_null_check(self) -> None:
        generated_bad = r'''
var s1 = " IS NULL) OR (\"a\".\"slug\" = "
var s2 = "SELECT id FROM articles WHERE ($1 IS NULL OR slug = $1)"
var s3 = "SELECT id FROM articles WHERE slug = COALESCE($1, slug)"
var s4 = "SELECT id FROM articles WHERE slug = COALESCE("
'''
        violations = checker.analyze_generated_output("examples/app/src/A.fl", generated_bad)
        self.assertEqual([v.rule for v in violations], ["SQL-06", "SQL-06", "SQL-06", "SQL-06"])

        generated_ok = r'''
var ok1 = "SELECT \"u\".\"id\" FROM \"users\" AS \"u\" WHERE (\"u\".\"deleted_at\" IS NULL)"
var ok2 = "SELECT COALESCE(\"u\".\"bio\", $1) AS \"bio\" FROM \"users\" AS \"u\""
var ok3 = "SELECT COALESCE($1, 'anon') AS \"label\" FROM \"users\" AS \"u\""
var ok4 = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE (\"a\".\"slug\" = $1)"
'''
        violations_ok = checker.analyze_generated_output("examples/app/src/B.fl", generated_ok)
        self.assertEqual(violations_ok, [])

    def test_decode_quoted_literals_preserves_utf8(self) -> None:
        code = r'var s = "Привет, \"мир\" — проверка UTF-8"'
        decoded = checker._decode_quoted_literals(code)
        self.assertEqual(decoded, ['Привет, "мир" — проверка UTF-8'])

    def test_discover_sql_modules_skips_excluded_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "flick.toml").write_text(
                '[workspace]\nmembers = ["pkg"]\n', encoding="utf-8"
            )
            (root / "pkg").mkdir()
            (root / "pkg" / "flick.toml").write_text(
                '[project]\nsource-dir = "."\n[build]\ntarget = "go"\n',
                encoding="utf-8",
            )
            good_src = "module Pkg.Good exposing (..)\nimport Sql\n"
            bad_src = "module Pkg.Generated exposing (..)\nimport Sql\n"
            (root / "pkg" / "Good.fl").write_text(good_src, encoding="utf-8")
            for excluded in (".flick", "dist", "vendor"):
                d = root / "pkg" / excluded
                d.mkdir()
                (d / "Generated.fl").write_text(bad_src, encoding="utf-8")

            mods = checker.discover_sql_modules(root)
            self.assertEqual(mods, [("pkg", "go", "Pkg.Good", "pkg/Good.fl")])


class SqlHygieneRatchetTests(unittest.TestCase):
    def test_ratchet_passes_exact_baseline_and_fails_new_or_stale(self) -> None:
        baseline = {("a.fl", "SQL-01"): 2}
        two = [
            checker.Violation("a.fl", 10, "SQL-01", "x"),
            checker.Violation("a.fl", 11, "SQL-01", "y"),
        ]
        fails, info = checker.evaluate_baseline(
            two, baseline, strict=False, include_generated=True
        )
        self.assertEqual(fails, [])
        self.assertEqual(len(info), 1)

        # Adding a 3rd violation fails immediately.
        three = two + [checker.Violation("a.fl", 12, "SQL-01", "z")]
        fails_more, _ = checker.evaluate_baseline(
            three, baseline, strict=False, include_generated=True
        )
        self.assertTrue(any("REGRESSION" in f for f in fails_more))

        # New file fails immediately.
        new_file = two + [checker.Violation("b.fl", 5, "SQL-01", "new")]
        fails_new, _ = checker.evaluate_baseline(
            new_file, baseline, strict=False, include_generated=True
        )
        self.assertTrue(any("NEW SQL-01" in f for f in fails_new))

        # Fixing one legacy violation without shrinking baseline fails ratchet.
        one = two[:1]
        fails_stale, _ = checker.evaluate_baseline(
            one, baseline, strict=False, include_generated=True
        )
        self.assertTrue(any("STALE LEGACY BASELINE" in f for f in fails_stale))

        # Strict mode ignores baseline and fails on legacy debt.
        fails_strict, _ = checker.evaluate_baseline(
            two, baseline, strict=True, include_generated=True
        )
        self.assertEqual(len(fails_strict), 2)

        # include_generated=False ignores SQL-06 in both baseline and counts.
        with_gen = two + [checker.Violation("a.fl", 0, "SQL-06", "gen")]
        gen_baseline = {("a.fl", "SQL-01"): 2, ("a.fl", "SQL-06"): 1}
        fails_no_gen, _ = checker.evaluate_baseline(
            with_gen, gen_baseline, strict=False, include_generated=False
        )
        self.assertEqual(fails_no_gen, [])


if __name__ == "__main__":
    unittest.main()
