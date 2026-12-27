#!/usr/bin/env python3
"""Unit tests for `scripts/epic-queue.py`."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType


def _load_module() -> ModuleType:
    script_path = Path(__file__).resolve().parent / "epic-queue.py"
    spec = importlib.util.spec_from_file_location("epic_queue", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["epic_queue"] = module
    spec.loader.exec_module(module)
    return module


eq = _load_module()


def _issue(
    number: int,
    title: str,
    body: str,
    labels: list[str],
    state: str = "open",
) -> dict[str, object]:
    return {
        "number": number,
        "state": state,
        "title": title,
        "html_url": f"https://github.com/rogerok/flick-void/issues/{number}",
        "labels": [{"name": lbl} for lbl in labels],
        "body": f"<!-- lang:en:start -->\n{body}\n<!-- lang:en:end -->\n<!-- lang:ru:start -->\nignore\n<!-- lang:ru:end -->",
    }


class EpicQueueTests(unittest.TestCase):
    def test_extract_english_body_skips_russian_block(self) -> None:
        raw = "<!-- lang:en:start -->\nHello EN\n<!-- lang:en:end -->\n<!-- lang:ru:start -->\nПривет\n<!-- lang:ru:end -->"
        self.assertEqual(eq.extract_english_body(raw), "Hello EN")

    def test_infer_write_scope_groups_compile_fail_tests_and_src(self) -> None:
        batch, _ = eq.infer_write_scope(
            "- **Write scope:** `tests/compile-fail/` and `scripts/check-compile-fail.py`.",
            "[testing] Guard Identity constructor privacy",
        )
        self.assertEqual(batch, "compile-fail")

        batch_test, _ = eq.infer_write_scope(
            "- **Write scope:** `packages/void-auth/test/Void/AuthTest.fl` only.",
            "[testing] Observe auth method calls",
        )
        self.assertEqual(batch_test, "void-auth:test")

        batch_src, _ = eq.infer_write_scope(
            "- **Write scope:** `packages/void-auth/src/Void/Auth.fl` and `packages/void-auth/test/Void/AuthTest.fl`.",
            "[performance] Stop auth chain traversal",
        )
        self.assertEqual(batch_src, "void-auth:src")

        batch_readme, _ = eq.infer_write_scope(
            "### Tasks\n- [ ] `README.md`: Separate available code from design proposals.\n### Definition of Done\n- [ ] A reader can locate Void.Auth.",
            "[docs] Correct README",
        )
        self.assertEqual(batch_readme, "docs-root")

        batch_packaging, _ = eq.infer_write_scope(
            "### Context\nvoid-auth 0.1.0 is published without a license file.\n### Tasks\n- [ ] Add root `LICENSE`, `packages/void-*/LICENSE`, and link in `README.md`.",
            "[packaging] Add repository license file",
        )
        self.assertEqual(batch_packaging, "packaging")

    def test_infer_write_scope_handles_inline_scope_md_links_and_module_refs(self) -> None:
        # Inline Scope: mid-line (#96, #97)
        batch_96, _ = eq.infer_write_scope(
            "- R1-void-auth-TEST-008 · Scope: `packages/void-auth/test/Void/Auth/SecretTest.fl`.",
            "[testing] Detect repeated with_bytes callbacks",
        )
        self.assertEqual(batch_96, "void-auth:test")

        batch_97, _ = eq.infer_write_scope(
            "- R1-void-auth-DOC-001 · Scope: Signing Key in `GLOSSARY.md` and public comments in `packages/void-auth/src/Void/Auth/Secret.fl`.",
            "[docs] Clarify with_bytes",
        )
        self.assertEqual(batch_97, "void-auth:src")

        # Markdown link in Write scope (#98)
        batch_98, _ = eq.infer_write_scope(
            "- **Write scope:** [SecretTest.fl](https://github.com/rogerok/flick-void/blob/main/packages/void-auth/test/Void/Auth/SecretTest.fl#L31-L43) only.",
            "[testing] Cover early differences in Secret.equivalent",
        )
        self.assertEqual(batch_98, "void-auth:test")

        # Module + Test in Tasks (#107, #110)
        batch_107, _ = eq.infer_write_scope(
            "### Tasks\n- [ ] `Void.Auth.Session.parse_session_handle`, `SessionTest`: Reject impossible lengths.",
            "[performance] Check stored handle length",
        )
        self.assertEqual(batch_107, "void-auth:src")

        # Context-only module reference (#119) and bare package name (#121)
        batch_119, _ = eq.infer_write_scope(
            "### Context\nThe generated Void.Auth.Jwt reference describes expiry.\n### Tasks\n- [ ] In the adapter API docs show the strategy call.",
            "[dx] Show session strategy versus JWT verification",
        )
        self.assertEqual(batch_119, "void-auth-jwt:src")

        batch_121, _ = eq.infer_write_scope(
            "### Tasks\n- [ ] In void-auth-jwt evaluate one strict private DTO.",
            "[performance] Decode versioned JWT claims",
        )
        self.assertEqual(batch_121, "void-auth-jwt:src")

    def test_classify_issues_separates_all_five_buckets_and_ignores_closed(self) -> None:
        issues = [
            _issue(88, "[testing] Auth calls (Тест)", "- **Write scope:** `packages/void-auth/test/Void/AuthTest.fl`", ["enhancement", "ready-for-agent"]),
            _issue(93, "[performance] Chain exit (Обход)", "- **Write scope:** `packages/void-auth/src/Void/Auth.fl`", ["enhancement", "ready-for-agent"]),
            _issue(101, "[auth] TokenVersion limit (Лимит)", "- [ ] `Void.Auth.Session`: agree with owner", ["bug", "needs-decision"]),
            _issue(111, "[testing] ASCII bounds (Границы)", "- **Write scope:** `packages/void-auth-http/test/Void/Auth/HttpTest.fl`", ["enhancement", "ready-for-agent"]),
            _issue(122, "[testing] New R2 finding (Новое)", "- **Write scope:** `packages/void-policy/test/Void/PolicyTest.fl`", ["enhancement"]),
            _issue(80, "[testing] Closed item (Закрыто)", "- **Write scope:** `README.md`", ["enhancement", "ready-for-agent"], state="closed"),
        ]
        claimed = eq.extract_claimed_issues(
            [
                {
                    "number": 200,
                    "title": "test(auth-http): cover ASCII bounds (#111)",
                    "headRefName": "test/void-auth-http-batch",
                    "body": "Closes #111",
                    "isDraft": False,
                    "url": "https://github.com/rogerok/flick-void/pull/200",
                }
            ]
        )
        items = eq.classify_issues(issues, {93: [88]}, claimed)
        by_num = {i.number: i for i in items}

        self.assertNotIn(80, by_num)
        self.assertEqual(by_num[88].status, "READY")
        self.assertEqual(by_num[93].status, "BLOCKED")
        self.assertEqual(by_num[93].open_blockers, (88,))
        self.assertEqual(by_num[101].status, "NEEDS_DECISION")
        self.assertEqual(by_num[111].status, "IN_PR")
        self.assertEqual(by_num[111].claimed_prs[0].number, 200)
        self.assertEqual(by_num[122].status, "UNTRIAGED")

    def test_detects_conflicting_ready_and_needs_decision_labels(self) -> None:
        issues = [
            _issue(
                104,
                "[api] Float TTL (Округление)",
                "- [ ] `Void.Auth.Session`",
                ["enhancement", "ready-for-agent", "needs-decision"],
            )
        ]
        items = eq.classify_issues(issues, {}, {})
        self.assertEqual(items[0].status, "NEEDS_DECISION")
        self.assertIsNotNone(items[0].conflict_warning)

    def test_group_ready_batches_collects_same_scope_issues(self) -> None:
        issues = [
            _issue(91, "[testing] Identity (Закрытость)", "- **Write scope:** `tests/compile-fail/`, `scripts/check-compile-fail.py`", ["ready-for-agent"]),
            _issue(95, "[testing] SigningKey (Закрытость)", "- Scope: `tests/compile-fail/`, `scripts/check-compile-fail.py`", ["ready-for-agent"]),
            _issue(108, "[docs] README (Статус)", "- [ ] `README.md`: update", ["ready-for-agent"]),
        ]
        items = eq.classify_issues(issues, {}, {})
        batches = eq.group_ready_batches(items)
        self.assertEqual(list(batches.keys()), ["compile-fail", "docs-root"])
        self.assertEqual([i.number for i in batches["compile-fail"]], [91, 95])

    def test_branch_issue_numbers_without_hash_and_dod_exclusion_and_multi_pkg(self) -> None:
        claimed = eq.extract_claimed_issues(
            [
                {
                    "number": 201,
                    "title": "fix(auth): check handle length",
                    "headRefName": "feat/fix-107-and-batch-88-90",
                    "body": "No hash ref yet",
                    "isDraft": True,
                    "url": "https://github.com/rogerok/flick-void/pull/201",
                }
            ]
        )
        self.assertIn(107, claimed)
        self.assertIn(88, claimed)
        self.assertIn(90, claimed)

        # Fallback without Scope:/Tasks must still exclude ### Definition of Done
        batch_dod, _ = eq.infer_write_scope(
            "### Context\nGeneral repository housekeeping.\n### Definition of Done\nVerify Void.Auth stays clean.",
            "[docs] Housekeeping",
        )
        self.assertEqual(batch_dod, "general")

        # Multi-package issues name all constituent packages and warn in rendered text
        batch_multi, _ = eq.infer_write_scope(
            "### Tasks\n- [ ] Update `Void.Auth.Session` and `JwtTest`.",
            "[auth] Keep TokenVersion positive",
        )
        self.assertEqual(batch_multi, "multi-pkg:void-auth+void-auth-jwt")
        rendered = eq.render_text(
            "rogerok/flick-void",
            87,
            eq.classify_issues(
                [
                    _issue(
                        101,
                        "[auth] Keep TokenVersion positive (Лимит)",
                        "### Tasks\n- [ ] Update `Void.Auth.Session` and `JwtTest`.",
                        ["ready-for-agent"],
                    )
                ],
                {},
                {},
            ),
        )
        self.assertIn("[multi-pkg:void-auth+void-auth-jwt]", rendered)
        self.assertIn("overlaps constituent packages", rendered)

    def test_parse_args_default_and_override_epic(self) -> None:
        default_args = eq.parse_args([])
        self.assertEqual(default_args.epic, eq.DEFAULT_EPIC)
        self.assertEqual(default_args.epic, 200)
        override_args = eq.parse_args(["--epic", "204", "--only", "ready"])
        self.assertEqual(override_args.epic, 204)
        self.assertEqual(override_args.only, "ready")


if __name__ == "__main__":
    unittest.main()
