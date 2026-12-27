#!/usr/bin/env python3
"""Unit tests for `scripts/check-compile-fail.py`."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from types import ModuleType


def _load_runner() -> ModuleType:
    script_path = Path(__file__).resolve().parent / "check-compile-fail.py"
    spec = importlib.util.spec_from_file_location("check_compile_fail", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_compile_fail"] = module
    spec.loader.exec_module(module)
    return module


runner = _load_runner()


class CompileFailRunnerTests(unittest.TestCase):
    def _diag(self, code: str, path: str, message: str) -> str:
        return json.dumps(
            {
                "type": "diagnostic",
                "code": code,
                "path": path,
                "message": message,
            }
        )

    def test_accepts_exact_t003_and_t001_matches(self) -> None:
        t003_case = runner.CompileFailCase(
            name="raw-input",
            project_dir="tests/compile-fail/raw-input",
            expected_path="tests/compile-fail/raw-input/src/Raw.fl",
            expected_code="FLICK-T003",
            expected_message_substring="expected `SigningKey`, found `String`",
        )
        t001_case = runner.CompileFailCase(
            name="private-ctor",
            project_dir="tests/compile-fail/private-ctor",
            expected_path="tests/compile-fail/private-ctor/src/Private.fl",
            expected_code="FLICK-T001",
            expected_message_substring="SigningKey",
        )

        self.assertEqual(
            runner.evaluate_diagnostics(
                t003_case,
                1,
                self._diag(
                    "FLICK-T003",
                    "tests/compile-fail/raw-input/src/Raw.fl",
                    "type mismatch: expected `SigningKey`, found `String`",
                ),
            ),
            [],
        )
        self.assertEqual(
            runner.evaluate_diagnostics(
                t001_case,
                1,
                self._diag(
                    "FLICK-T001",
                    "tests/compile-fail/private-ctor/src/Private.fl",
                    "unbound constructor `SigningKey`",
                ),
            ),
            [],
        )

    def test_rejects_forbidden_resolution_syntax_and_project_errors(self) -> None:
        case = runner.CompileFailCase(
            name="private-ctor",
            project_dir="tests/compile-fail/private-ctor",
            expected_path="tests/compile-fail/private-ctor/src/Private.fl",
            expected_code="FLICK-T001",
            expected_message_substring="SigningKey",
        )
        for bad_code in ("FLICK-R001", "FLICK-S002", "FLICK-P012"):
            errors = runner.evaluate_diagnostics(
                case,
                1,
                self._diag(bad_code, case.expected_path, "SigningKey"),
            )
            self.assertTrue(
                any("unexpected resolution/syntax/project diagnostics" in e for e in errors),
                f"Expected forbidden diagnostic rejection for {bad_code}, got {errors}",
            )

    def test_rejects_wrong_exit_code_and_mismatched_code(self) -> None:
        case = runner.CompileFailCase(
            name="a09-raw",
            project_dir="tests/compile-fail/a09-raw",
            expected_path="tests/compile-fail/a09-raw/src/A09.fl",
            expected_code="FLICK-T003",
            expected_message_substring="expected `Identity`",
        )
        errors_exit = runner.evaluate_diagnostics(
            case,
            0,
            self._diag("FLICK-T003", case.expected_path, "expected `Identity`"),
        )
        self.assertTrue(any("expected exit code 1" in e for e in errors_exit))

        errors_code = runner.evaluate_diagnostics(
            case,
            1,
            self._diag("FLICK-T001", case.expected_path, "expected `Identity`"),
        )
        self.assertTrue(any("expected exact codes" in e for e in errors_code))

    def test_select_cases_filters_and_detects_empty_match(self) -> None:
        selected = runner.select_cases(runner.CASES, ["a09-"])
        self.assertEqual(len(selected), 5)
        self.assertTrue(all(c.name.startswith("a09-") for c in selected))
        self.assertEqual(runner.select_cases(runner.CASES, ["does-not-exist"]), ())

    def test_main_list_and_unmatched_filter_exit_codes(self) -> None:
        stdout_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf):
            rc_list = runner.main(["--list", "--filter", "a09-"])
        self.assertEqual(rc_list, 0)
        lines = [line for line in stdout_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 5)
        self.assertTrue(all("a09-" in line for line in lines))

        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            rc_empty = runner.main(["--filter", "does-not-exist-xyz"])
        self.assertEqual(rc_empty, 2)
        self.assertIn("No compile-fail fixtures matched", stderr_buf.getvalue())

    def test_all_registered_fixture_directories_exist(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        names = [case.name for case in runner.CASES]
        self.assertEqual(len(names), len(set(names)), "Duplicate compile-fail case names")
        t003_cases = [c for c in runner.CASES if c.expected_code == "FLICK-T003"]
        t001_cases = [c for c in runner.CASES if c.expected_code == "FLICK-T001"]
        self.assertEqual(len(t003_cases), 18)
        self.assertEqual(len(t001_cases), 14)
        for case in runner.CASES:
            self.assertTrue(
                (repo_root / case.project_dir).is_dir(),
                f"Missing fixture directory for {case.name}: {case.project_dir}",
            )
            self.assertTrue(
                (repo_root / case.expected_path).is_file(),
                f"Missing fixture source file for {case.name}: {case.expected_path}",
            )


if __name__ == "__main__":
    unittest.main()
