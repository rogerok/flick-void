#!/usr/bin/env python3
"""Unit tests for scripts/check-void-invariants.py (VOID-01 & VOID-02)."""

from __future__ import annotations

import importlib.util
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "check-void-invariants.py"


def _load_checker():
    spec = importlib.util.spec_from_file_location("check_void_invariants", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


checker = _load_checker()

VALID_PACKAGE_TOML = """\
schema-version = 1

[package]
name = "void-sample"
version = "0.1.0"

[lint]
no-let-assert = true
short-functions = "require"
max-function-lines = 60
max-nesting = 4
max-complexity = 10
max-params = 4
"""

MINIMAL_RULES_YAML = """\
schema_version: 1
rules:
  - id: VOID-01
    applies_to:
      paths:
        - "packages/void-sample/src/**/*.fl"
        - "examples/conduit/contract/src/**/*.fl"
"""


class CommentAndStringStripTests(unittest.TestCase):
    def test_preserves_line_numbers_and_strips_comments_and_strings(self) -> None:
        src = (
            '/// Doc mentioning let assert and foreign\n'
            'let s = "let assert x = 1"\n'
            'let multi = """\n'
            'let assert y = 2\n'
            'foreign pure foo\n'
            '"""\n'
            "let c = '\"'\n"
            "let x' = 1\n"
            "/* block let assert z = 3\n"
            "   /* nested foreign */ */\n"
            "let ok = x'\n"
        )
        stripped = checker.strip_flick_comments_and_strings(src)
        self.assertEqual(stripped.count("\n"), src.count("\n"))
        self.assertNotIn("let assert", stripped)
        self.assertNotIn("foreign", stripped)
        self.assertIn("let ok = x'", stripped)


class FlickTomlLintTests(unittest.TestCase):
    def _check_toml(self, content: str) -> list:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = root / "packages" / "demo" / "flick.toml"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(content, encoding="utf-8")
            return checker.check_flick_toml_lint(manifest, root)

    def test_accepts_default_strict_package_manifest(self) -> None:
        self.assertEqual(self._check_toml(VALID_PACKAGE_TOML), [])

    def test_accepts_minimal_no_let_assert_manifest_relying_on_defaults(self) -> None:
        minimal = '[package]\nname = "fix"\n[lint]\nno-let-assert = true\n'
        self.assertEqual(self._check_toml(minimal), [])

    def test_rejects_missing_lint_table_on_package_manifest(self) -> None:
        no_lint = '[package]\nname = "demo"\n'
        vs = self._check_toml(no_lint)
        self.assertEqual(len(vs), 1)
        self.assertEqual(vs[0].rule, "VOID-02")

    def test_rejects_allow_suppressions(self) -> None:
        bad = VALID_PACKAGE_TOML + 'allow = ["short-functions"]\n'
        vs = self._check_toml(bad)
        self.assertTrue(any("lint.allow" in v.message for v in vs))

    def test_rejects_no_let_assert_false(self) -> None:
        bad = VALID_PACKAGE_TOML.replace("no-let-assert = true", "no-let-assert = false")
        vs = self._check_toml(bad)
        self.assertTrue(any("no-let-assert" in v.message for v in vs))

    def test_rejects_relaxed_short_functions_and_numeric_thresholds(self) -> None:
        for old, new, needle in (
            ('short-functions = "require"', 'short-functions = "warn"', "short-functions"),
            ('short-functions = "require"', 'short-functions = "off"', "short-functions"),
            ("max-function-lines = 60", "max-function-lines = 61", "max-function-lines"),
            ("max-nesting = 4", "max-nesting = 5", "max-nesting"),
            ("max-complexity = 10", "max-complexity = 11", "max-complexity"),
            ("max-params = 4", "max-params = 5", "max-params"),
            ("max-params = 4", "max-params = true", "max-params"),
            ("max-params = 4", "max-params = 0", "max-params"),
        ):
            vs = self._check_toml(VALID_PACKAGE_TOML.replace(old, new))
            self.assertTrue(any(needle in v.message for v in vs), f"expected failure for {new}")


class SourceInvariantTests(unittest.TestCase):
    def _make_repo(self, fl_files: dict[str, str]) -> Path:
        td = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, td, True)
        (td / ".sych").mkdir()
        (td / ".sych" / "rules.yaml").write_text(MINIMAL_RULES_YAML, encoding="utf-8")
        (td / "packages" / "void-sample").mkdir(parents=True)
        (td / "packages" / "void-sample" / "flick.toml").write_text(VALID_PACKAGE_TOML, encoding="utf-8")
        (td / "examples" / "conduit" / "contract").mkdir(parents=True)
        (td / "examples" / "conduit" / "contract" / "flick.toml").write_text(VALID_PACKAGE_TOML, encoding="utf-8")
        for rel, body in fl_files.items():
            p = td / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        return td

    def test_detects_let_assert_repo_wide_and_ignores_comments_and_strings(self) -> None:
        repo = self._make_repo(
            {
                "packages/void-sample/src/Void/Sample.fl": (
                    '/// Never write let assert in code.\n'
                    'let msg = "let assert Ok x = y"\n'
                ),
                "packages/void-sample/test/Void/SampleTest.fl": (
                    "let helper r =\n"
                    "  let assert Ok v = r\n"
                    "  v\n"
                ),
                "e2e/ExtraHelper.fl": (
                    "module ExtraHelper\n"
                    "\n"
                    "let bad r =\n"
                    "  let assert Some v = r\n"
                    "  v\n"
                ),
            }
        )
        violations, _ = checker.run_checks(repo)
        self.assertEqual(len(violations), 2)
        by_path = {v.path: v for v in violations}
        self.assertEqual(by_path["packages/void-sample/test/Void/SampleTest.fl"].rule, "VOID-02")
        self.assertEqual(by_path["packages/void-sample/test/Void/SampleTest.fl"].line, 2)
        self.assertEqual(by_path["e2e/ExtraHelper.fl"].rule, "VOID-02")
        self.assertEqual(by_path["e2e/ExtraHelper.fl"].line, 4)

    def test_detects_foreign_and_adapter_imports_with_exact_line_numbers_after_blank_lines(self) -> None:
        repo = self._make_repo(
            {
                "packages/void-sample/src/Void/Sample.fl": (
                    "module Void.Sample\n"
                    "\n"
                    "import Http.ServerRequest\n"
                    "import Conduit.Model\n"
                    "import Void.Mail.Http\n"
                    "import Void.Obs.Http.Middleware\n"
                    "import Void.Bus.Pg\n"
                    "import Void.Jobs.Pg.Schema\n"
                    "import Void.Auth.Throttle.Pg\n"
                    "import Void.Db.Pg\n"
                    "\n"
                    'foreign pure cheat from inline "() => 1"\n'
                ),
                "packages/void-sample/test/Void/SampleTest.fl": (
                    "module Void.SampleTest\n"
                    "\n"
                    "import Void.Auth.Jwt\n"
                    "\n"
                    'foreign module inline ""\n'
                ),
                "examples/conduit/contract/src/Conduit/Contract.fl": (
                    "module Conduit.Contract\n"
                    "\n"
                    "import Conduit.Model\n"
                    "import Conduit.Server.Routes\n"
                    "import Conduit.Api\n"
                ),
            }
        )
        violations, _ = checker.run_checks(repo)
        self.assertTrue(all(v.rule == "VOID-01" for v in violations))
        self.assertEqual(len(violations), 13)

        by_key = {(v.path, v.line): v.message for v in violations}
        self.assertIn("Http.ServerRequest", by_key[("packages/void-sample/src/Void/Sample.fl", 3)])
        self.assertIn("Conduit.Model", by_key[("packages/void-sample/src/Void/Sample.fl", 4)])
        self.assertIn("Void.Mail.Http", by_key[("packages/void-sample/src/Void/Sample.fl", 5)])
        self.assertIn("Void.Obs.Http.Middleware", by_key[("packages/void-sample/src/Void/Sample.fl", 6)])
        self.assertIn("Void.Bus.Pg", by_key[("packages/void-sample/src/Void/Sample.fl", 7)])
        self.assertIn("Void.Jobs.Pg.Schema", by_key[("packages/void-sample/src/Void/Sample.fl", 8)])
        self.assertIn("Void.Auth.Throttle.Pg", by_key[("packages/void-sample/src/Void/Sample.fl", 9)])
        self.assertIn("Void.Db.Pg", by_key[("packages/void-sample/src/Void/Sample.fl", 10)])
        self.assertIn("`foreign`", by_key[("packages/void-sample/src/Void/Sample.fl", 12)])
        self.assertIn("Void.Auth.Jwt", by_key[("packages/void-sample/test/Void/SampleTest.fl", 3)])
        self.assertIn("`foreign`", by_key[("packages/void-sample/test/Void/SampleTest.fl", 5)])
        self.assertIn("Conduit.Server.Routes", by_key[("examples/conduit/contract/src/Conduit/Contract.fl", 4)])
        self.assertIn("Conduit.Api", by_key[("examples/conduit/contract/src/Conduit/Contract.fl", 5)])

    def test_real_repository_passes_with_zero_violations(self) -> None:
        violations, stats = checker.run_checks(ROOT)
        self.assertEqual(violations, [])
        expected_fl = sum(
            1
            for p in ROOT.rglob("*.fl")
            if not checker._is_excluded(p.relative_to(ROOT))
        )
        expected_manifests = sum(
            1
            for p in ROOT.rglob("flick.toml")
            if not checker._is_excluded(p.relative_to(ROOT))
        )
        self.assertEqual(stats["fl_files"], expected_fl)
        self.assertEqual(stats["manifests"], expected_manifests)
        self.assertGreaterEqual(stats["pure_core_packages"], 15)


if __name__ == "__main__":
    unittest.main()
