#!/usr/bin/env python3
"""Unit tests for `scripts/check-sql-hygiene.py` (`VOID-07`)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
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

    def test_catches_coalesce_bypass_in_where_on_and_having_but_allows_in_select(
        self,
    ) -> None:
        source = """
module App.Bypass exposing (..)
import Sql exposing (Pg)

let bad slug = sql {
  from a in Articles
  where a.slug == coalesce $slug a.slug
  select a.id
}

let bad_lhs slug = sql {
  from a in Articles
  where coalesce $slug a.slug == a.slug
  select a.id
}

let bad_neq slug = sql {
  from a in Articles
  where a.slug != coalesce $slug a.slug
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

let bad_join_on author = sql {
  from a in Articles
  join u in Users on u.id == a.author_id && coalesce $author u.username == u.username
  select a.id
}

let bad_left_join_on_rhs author = sql {
  from a in Articles
  left_join u in Users on u.id == a.author_id && u.username != coalesce $author u.username
  select a.id
}

let bad_having slug = sql {
  from a in Articles
  group_by a.id, a.slug
  having coalesce $slug a.slug == a.slug
  select a.id
}

let good_select fallback = sql {
  from u in Users
  select { bio = coalesce u.bio $fallback }
}

let good_select_param_first fallback = sql {
  from u in Users
  select { bio = coalesce $fallback u.username }
}

let good_where_columns_only = sql {
  from u in Users
  where coalesce u.bio u.username == "anon"
  select u.id
}
"""
        violations = checker.analyze_flick_source("examples/app/src/Bypass.fl", source)
        sql02 = [v for v in violations if v.rule == "SQL-02"]
        self.assertEqual(len(sql02), 8)
        self.assertEqual(
            [v.enclosing_let for v in sql02],
            [
                "bad",
                "bad_lhs",
                "bad_neq",
                "bad_param",
                "bad_after_keyword_capture",
                "bad_join_on",
                "bad_left_join_on_rhs",
                "bad_having",
            ],
        )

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

    def test_catches_local_indented_let_self_table_is_in_with_scope_isolation(self) -> None:
        source = """
module App.LocalIn exposing (..)
import Sql exposing (Pg)

let local_value_bypass slug =
  let matching = sql {
    from a2 in Articles
    where a2.slug == $slug
    select a2.id
  }
  sql {
    from a in Articles
    where is_in a.id $matching
    select a.id
  }

let local_fn_bypass slug =
  let matching s =
    let normalized = s
    sql {
      from a2 in Articles
      where a2.slug == $normalized
      select a2.id
    }
  sql {
    from a in Articles
    where is_in a.id $(matching slug)
    select a.id
  }

// Scope isolation: `matching` from previous functions must NOT leak into this function.
let isolated_param matching = sql {
  from a in Articles
  where is_in a.id $matching
  select a.id
}

// Module-level self-table helper to verify local shadowing below.
let shadowed_helper slug = sql {
  from a in Articles
  where a.slug == $slug
  select a.id
}

// Local non-self-table binding must NOT trigger SQL-03 even when shadowing a module-level helper.
let local_cross_table tag =
  let shadowed_helper = sql {
    from at in ArticleTags
    where at.tag == $tag
    select at.article_id
  }
  sql {
    from a in Articles
    where is_in a.id $shadowed_helper
    select a.id
  }
"""
        violations = checker.analyze_flick_source("examples/app/src/LocalIn.fl", source)
        sql03 = [v for v in violations if v.rule == "SQL-03"]
        self.assertEqual(
            [v.enclosing_let for v in sql03],
            ["local_value_bypass", "local_fn_bypass"],
        )

    def test_catches_top_level_and_local_alias_to_module_sql_helper(self) -> None:
        source = """
module App.AliasIn exposing (..)
import Sql exposing (Pg)

let base_ids slug = sql {
  from a in Articles
  where a.slug == $slug
  select a.id
}

let top_alias = base_ids

let via_top_alias slug = sql {
  from a in Articles
  where is_in a.id $(top_alias slug)
  select a.id
}

let via_local_alias slug =
  let local_alias = base_ids
  sql {
    from a in Articles
    where is_in a.id $(local_alias slug)
    select a.id
  }

// Parameter shadowing `base_ids` must prevent aliasing the module helper.
let ok_param_shadow base_ids slug =
  let local_alias = base_ids
  sql {
    from a in Articles
    where is_in a.id $(local_alias slug)
    select a.id
  }
"""
        violations = checker.analyze_flick_source("examples/app/src/AliasIn.fl", source)
        sql03 = [v for v in violations if v.rule == "SQL-03"]
        self.assertEqual(
            [v.enclosing_let for v in sql03],
            ["via_top_alias", "via_local_alias"],
        )

    def test_local_let_does_not_leak_across_match_arms(self) -> None:
        source = """
module App.MatchScope exposing (..)
import Sql exposing (Pg)

let by_opt opt external_ids =
  match opt with
  | Some s ->
    let ids = sql {
      from a2 in Articles
      where a2.slug == $s
      select a2.id
    }
    sql {
      from a in Articles
      where is_in a.id $ids
      select a.id
    }
  | None ->
    sql {
      from a in Articles
      where is_in a.id $ids && is_in a.id $external_ids
      select a.id
    }
"""
        violations = checker.analyze_flick_source("examples/app/src/MatchScope.fl", source)
        sql03 = [v for v in violations if v.rule == "SQL-03"]
        self.assertEqual(len(sql03), 1)
        self.assertEqual(sql03[0].enclosing_let, "by_opt")

    def test_catches_cross_module_self_table_is_in_and_allows_cross_table(self) -> None:
        helper_src = """
module App.SqlHelper exposing (ids, tag_ids)
import Sql exposing (Pg)

let ids slug = sql {
  from a in Articles
  where a.slug == $slug
  select a.id
}

let tag_ids tag = sql {
  from at in ArticleTags
  where at.tag == $tag
  select at.article_id
}
"""
        caller_src = """
module App.Articles exposing (..)
import App.SqlHelper as H
import App.SqlHelper exposing (ids, tag_ids)
import Sql exposing (Pg)

let via_alias slug = sql {
  from a in Articles
  where is_in a.id $(H.ids slug)
  select a.id
}

let via_qualified slug = sql {
  from a in Articles
  where is_in a.id $(App.SqlHelper.ids slug)
  select a.id
}

let via_exposed slug = sql {
  from a in Articles
  where is_in a.id $(ids slug)
  select a.id
}

let ok_cross_table_alias tag = sql {
  from a in Articles
  where is_in a.id $(H.tag_ids tag)
  select a.id
}

let ok_cross_table_exposed tag = sql {
  from a in Articles
  where is_in a.id $(tag_ids tag)
  select a.id
}

let ok_local_shadow_cross_table tag =
  let ids t = sql {
    from at in ArticleTags
    where at.tag == $t
    select at.article_id
  }
  sql {
    from a in Articles
    where is_in a.id $(ids tag)
    select a.id
  }
"""
        sources = [
            ("examples/app/src/SqlHelper.fl", helper_src),
            ("examples/app/src/Articles.fl", caller_src),
        ]
        workspace_helpers = checker.collect_workspace_helper_tables(sources)
        violations = checker.analyze_flick_source(
            "examples/app/src/Articles.fl",
            caller_src,
            workspace_helper_tables=workspace_helpers,
        )
        sql03 = [v for v in violations if v.rule == "SQL-03"]
        self.assertEqual(
            [v.enclosing_let for v in sql03],
            ["via_alias", "via_qualified", "via_exposed"],
        )

    def test_catches_cross_module_wildcard_and_returned_local_helper_via_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg_src = root / "examples" / "app" / "src"
            pkg_src.mkdir(parents=True)
            (pkg_src / "SqlHelper.fl").write_text(
                """
module App.SqlHelper exposing (..)
import Sql exposing (Pg)

let ids slug =
  let q = sql {
    from a in Articles
    where a.slug == $slug
    select a.id
  }
  q
""",
                encoding="utf-8",
            )
            (pkg_src / "Caller.fl").write_text(
                """
module App.Caller exposing (..)
import App.SqlHelper exposing (..)
import Sql exposing (Pg)

let via_wildcard slug = sql {
  from a in Articles
  where is_in a.id $(ids slug)
  select a.id
}
""",
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = checker.main(["--repo", str(root), "--no-generated", "--strict"])
            output = buf.getvalue()
            self.assertEqual(rc, 1)
            self.assertIn("SQL-03 examples/app/src/Caller.fl:", output)
            self.assertIn("`ids` over `Articles`", output)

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

    def test_catches_multiplying_left_joins_without_group_by(self) -> None:
        # Ungrouped query with 2+ `left_join`s + `count` / `count_all` must also trigger SQL-05.
        ungrouped_count = """
module App.UngroupedStats exposing (..)
import Sql exposing (Pg)

let bad_count reader = sql {
  from a in Articles
  left_join fav in Favorites on fav.article_id == a.id
  left_join fol in Follows on fol.followed_id == a.author_id && fol.follower_id == $reader
  select { favs = count fav.user_id }
}

let bad_count_all reader = sql {
  from a in Articles
  left_join fav in Favorites on fav.article_id == a.id
  left_join fol in Follows on fol.followed_id == a.author_id && fol.follower_id == $reader
  select { total = count_all }
}

// 1:1 `join` + single `left_join` remains allowed (matches Comments.fl / Articles.find_for_reader).
let ok_join_plus_one_left_join reader = sql {
  from c in Comments
  join u in Users on u.id == c.author_id
  left_join fol in Follows on fol.followed_id == u.id && fol.follower_id == $reader
  select { total = count_all }
}
"""
        v_ungrouped = checker.analyze_flick_source(
            "examples/app/src/UngroupedStats.fl", ungrouped_count
        )
        self.assertEqual(
            [(v.enclosing_let, v.rule) for v in v_ungrouped],
            [("bad_count", "SQL-05"), ("bad_count_all", "SQL-05")],
        )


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

        generated_coalesce_bypasses = r'''
func F_App_Bypass__lhs_where() {
  var a = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE (COALESCE("
  var b = "$1"
  var c = ", \"a\".\"slug\") = \"a\".\"slug\")"
}
func F_App_Bypass__neq_where() {
  var a = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE (\"a\".\"slug\" != COALESCE($1, \"a\".\"slug\"))"
}
func F_App_Bypass__lt_where() {
  var a = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE (\"a\".\"slug\" < COALESCE("
  var b = "$1"
  var c = ", \"a\".\"slug\"))"
}
func F_App_Bypass__distinct_where() {
  var a = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE (\"a\".\"slug\" IS DISTINCT FROM COALESCE($1, \"a\".\"slug\"))"
}
func F_App_Bypass__join_on_lhs() {
  var a = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" JOIN \"users\" AS \"u\" ON ((\"u\".\"id\" = \"a\".\"author_id\") AND (COALESCE("
  var b = "$1"
  var c = ", \"u\".\"username\") = \"u\".\"username\"))"
}
func F_App_Bypass__having_lhs() {
  var a = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" GROUP BY \"a\".\"id\", \"a\".\"slug\" HAVING (COALESCE("
  var b = "$1"
  var c = ", \"a\".\"slug\") <> \"a\".\"slug\")"
}
func F_App_Bypass__after_param_lhs() {
  var a = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE ((\"a\".\"author_id\" = "
  var b = "$1"
  var c = ") AND (COALESCE("
  var d = "$2"
  var e = ", \"a\".\"slug\") = \"a\".\"slug\"))"
}
func F_App_Bypass__after_param_col_first() {
  var a = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE ((\"a\".\"author_id\" = "
  var b = "$1"
  var c = ") AND (COALESCE(\"a\".\"slug\", "
  var d = "$2"
  var e = ") >= \"a\".\"slug\"))"
}
'''
        v_coalesce = checker.analyze_generated_output(
            "examples/app/src/Bypass.fl", generated_coalesce_bypasses
        )
        self.assertEqual(
            [(v.enclosing_let, v.rule) for v in v_coalesce],
            [
                ("lhs_where", "SQL-06"),
                ("neq_where", "SQL-06"),
                ("lt_where", "SQL-06"),
                ("distinct_where", "SQL-06"),
                ("join_on_lhs", "SQL-06"),
                ("having_lhs", "SQL-06"),
                ("after_param_lhs", "SQL-06"),
                ("after_param_col_first", "SQL-06"),
            ],
        )

        generated_ok = r'''
var ok1 = "SELECT \"u\".\"id\" FROM \"users\" AS \"u\" WHERE (\"u\".\"deleted_at\" IS NULL)"
var ok2 = "SELECT COALESCE(\"u\".\"bio\", $1) AS \"bio\" FROM \"users\" AS \"u\""
var ok3 = "SELECT COALESCE($1, 'anon') AS \"label\" FROM \"users\" AS \"u\""
var ok4 = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE (\"a\".\"slug\" = $1)"
var ok5 = "SELECT COALESCE(\"u\".\"bio\", "
var ok5p = "$2"
var ok5t = ") AS \"bio\" FROM \"users\" AS \"u\" WHERE (\"u\".\"username\" = "
var ok5p2 = "$1"
var ok5e = ")"
var ok6 = "SELECT COALESCE("
var ok6p = "$2"
var ok6t = ", \"u\".\"username\") AS \"bio\" FROM \"users\" AS \"u\" WHERE (\"u\".\"username\" = "
var ok6p2 = "$1"
var ok6e = ")"
var ok7 = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE COALESCE(\"a\".\"title\", \"a\".\"slug\") = 'hello'"
'''
        violations_ok = checker.analyze_generated_output("examples/app/src/B.fl", generated_ok)
        self.assertEqual(violations_ok, [])

    def test_generated_tracks_js_and_go_init_enclosing_lets_and_bare_fragments(self) -> None:
        js_code = r'''
export const lhs_neq = (slug) => {
  const $t0 = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE (COALESCE(" + "$1" + ", \"a\".\"slug\") <> \"a\".\"slug\")";
  return $t0;
};
export const ok_proj = (fb) => {
  const $t1 = "SELECT COALESCE(" + "$1" + ", \"u\".\"username\") AS \"bio\" FROM \"users\" AS \"u\"";
  return $t1;
};
'''
        v_js = checker.analyze_generated_output("examples/app/src/JsMod.fl", js_code)
        self.assertEqual([(v.enclosing_let, v.rule) for v in v_js], [("lhs_neq", "SQL-06")])

        go_init_code = r'''
func init_Probe() {
  {
    V_Probe__val_query = "SELECT \"a\".\"id\" FROM \"articles\" AS \"a\" WHERE (($1 IS NULL) OR (\"a\".\"slug\" = $1))"
  }
}
'''
        v_go_init = checker.analyze_generated_output("examples/app/src/Probe.fl", go_init_code)
        self.assertEqual(
            [(v.enclosing_let, v.rule) for v in v_go_init],
            [("val_query", "SQL-06")],
        )

        bare_fragments = r'''
var f1 = "COALESCE($1, a.slug) != a.slug"
var f2 = "a.slug IS NOT DISTINCT FROM COALESCE($1, a.slug)"
var f3 = "COALESCE($1, a.slug) IS DISTINCT FROM a.slug"
var f4 = "SELECT (SELECT count(*) FROM favs f WHERE COALESCE($1, f.slug) = f.slug) FROM articles a"
var f5 = "select a.id from articles a where coalesce($1, a.slug) = a.slug"
var f6 = "select a.id from articles a join users u on u.id = a.author_id and coalesce($1, u.username) != u.username"
'''
        v_bare = checker.analyze_generated_output("examples/app/src/Bare.fl", bare_fragments)
        self.assertEqual(
            [v.rule for v in v_bare],
            ["SQL-06", "SQL-06", "SQL-06", "SQL-06", "SQL-06", "SQL-06"],
        )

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
        baseline = {("a.fl", "matching", "SQL-01"): 2}
        two = [
            checker.Violation("a.fl", 10, "SQL-01", "x", "matching"),
            checker.Violation("a.fl", 11, "SQL-01", "y", "matching"),
        ]
        fails, info = checker.evaluate_baseline(
            two, baseline, strict=False, include_generated=True
        )
        self.assertEqual(fails, [])
        self.assertEqual(len(info), 1)

        # Adding a 3rd violation in the same binding fails immediately.
        three = two + [checker.Violation("a.fl", 12, "SQL-01", "z", "matching")]
        fails_more, _ = checker.evaluate_baseline(
            three, baseline, strict=False, include_generated=True
        )
        self.assertTrue(any("REGRESSION" in f for f in fails_more))

        # New file fails immediately.
        new_file = two + [checker.Violation("b.fl", 5, "SQL-01", "new", "other")]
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
        with_gen = two + [checker.Violation("a.fl", 0, "SQL-06", "gen", "matching")]
        gen_baseline = {
            ("a.fl", "matching", "SQL-01"): 2,
            ("a.fl", "matching", "SQL-06"): 1,
        }
        fails_no_gen, _ = checker.evaluate_baseline(
            with_gen, gen_baseline, strict=False, include_generated=False
        )
        self.assertEqual(fails_no_gen, [])

    def test_ratchet_blocks_same_file_count_swap_between_let_bindings(self) -> None:
        baseline = {
            ("Articles.fl", "matching", "SQL-01"): 2,
            ("Articles.fl", "matching", "SQL-06"): 2,
        }
        # Remove 1 legacy violation from `matching` and sneak 1 new violation into `other_query`:
        # file-level count is unchanged (2), but binding-scoped baseline MUST fail loudly!
        swapped = [
            checker.Violation("Articles.fl", 10, "SQL-01", "legacy", "matching"),
            checker.Violation("Articles.fl", 80, "SQL-01", "new bypass", "other_query"),
            checker.Violation("Articles.fl", 0, "SQL-06", "legacy gen", "matching"),
            checker.Violation("Articles.fl", 0, "SQL-06", "new gen", "other_query"),
        ]
        fails, _ = checker.evaluate_baseline(
            swapped, baseline, strict=False, include_generated=True
        )
        self.assertTrue(any("NEW SQL-01" in f and "other_query" in f for f in fails))
        self.assertTrue(any("NEW SQL-06" in f and "other_query" in f for f in fails))
        self.assertTrue(
            any("STALE LEGACY BASELINE" in f and "matching" in f and "SQL-01" in f for f in fails)
        )
        self.assertTrue(
            any("STALE LEGACY BASELINE" in f and "matching" in f and "SQL-06" in f for f in fails)
        )

    def test_source_parsed_count_swap_fails_and_frozen_baseline_total_unchanged(self) -> None:
        # Verify LEGACY_BASELINE is keyed by (path, enclosing_let, rule) with exact frozen #32 slots.
        self.assertTrue(
            all(isinstance(k, tuple) and len(k) == 3 for k in checker.LEGACY_BASELINE)
        )
        self.assertEqual(len(checker.LEGACY_BASELINE), 7)
        self.assertEqual(sum(checker.LEGACY_BASELINE.values()), 17)
        by_file_rule: dict[tuple[str, str], int] = {}
        for (path, _, rule), count in checker.LEGACY_BASELINE.items():
            by_file_rule[(path, rule)] = by_file_rule.get((path, rule), 0) + count
        self.assertEqual(
            by_file_rule,
            {
                ("examples/conduit/server/src/Conduit/Server/Articles.fl", "SQL-01"): 5,
                ("examples/conduit/server/src/Conduit/Server/Articles.fl", "SQL-03"): 2,
                ("examples/conduit/server/src/Conduit/Server/Articles.fl", "SQL-05"): 1,
                ("examples/conduit/server/src/Conduit/Server/Articles.fl", "SQL-06"): 5,
                ("examples/conduit/server/src/Conduit/Server/Comments.fl", "SQL-01"): 2,
                ("examples/conduit/server/src/Conduit/Server/Comments.fl", "SQL-06"): 2,
            },
        )

        # End-to-end source parsing count-swap: 1 legacy hit removed from `matching`,
        # 1 brand-new hit added to `extra_filter` in the same file.
        source = """
module App.Articles exposing (..)
import Sql exposing (Pg)

let matching slug = sql {
  from a in Articles
  where is_null $slug || a.slug == $slug
  select a.id
}

let extra_filter tag = sql {
  from a in Articles
  where is_null $tag || a.slug == $tag
  select a.id
}
"""
        violations = checker.analyze_flick_source("Articles.fl", source)
        baseline = {("Articles.fl", "matching", "SQL-01"): 2}
        fails, _ = checker.evaluate_baseline(
            violations, baseline, strict=False, include_generated=False
        )
        self.assertTrue(any("NEW SQL-01" in f and "extra_filter" in f for f in fails))
        self.assertTrue(any("STALE LEGACY BASELINE" in f and "matching" in f for f in fails))


if __name__ == "__main__":
    unittest.main()
