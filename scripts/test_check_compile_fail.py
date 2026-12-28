#!/usr/bin/env python3
"""Unit tests for `scripts/check-compile-fail.py`."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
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
    def _diag(
        self,
        code: str,
        path: str,
        message: str,
        related: list[dict[str, str]] | None = None,
        diag_range: dict[str, int] | None = None,
    ) -> str:
        payload: dict[str, object] = {
            "type": "diagnostic",
            "code": code,
            "path": path,
            "message": message,
        }
        if related is not None:
            payload["related"] = related
        if diag_range is not None:
            payload["range"] = diag_range
        return json.dumps(payload)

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

    def test_extra_message_and_related_substrings_and_staged_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staged_fixture = Path(tmp) / "src" / "Fixture.fl"
            staged_prod = Path(tmp) / "src" / "Conduit" / "Server" / "Articles.fl"
            staged_fixture.parent.mkdir(parents=True)
            staged_prod.parent.mkdir(parents=True)
            staged_fixture.write_text("", encoding="utf-8")
            staged_prod.write_text("", encoding="utf-8")

            case = runner.CompileFailCase(
                name="overlay-edit-bare-id",
                project_dir="tests/compile-fail/conduit-server-boundaries",
                expected_path="tests/compile-fail/conduit-server-boundaries/src/Fixture.fl",
                expected_code="FLICK-T003",
                expected_message_substring="expected `Permit ",
                extra_message_substrings=(", found `BigInt`",),
                expected_related_substrings=(
                    "`Articles.apply_edit` takes `Permit ",
                    "as its 1st argument",
                ),
                target="go",
                overlay_project_dir="examples/conduit/server",
            )

            # Accepts expanded record formatting without matching field layout.
            self.assertEqual(
                runner.evaluate_diagnostics(
                    case,
                    1,
                    self._diag(
                        "FLICK-T003",
                        str(staged_fixture),
                        "expected `Permit { id : BigInt; title : String }`, found `BigInt`",
                        related=[
                            {
                                "message": "`Articles.apply_edit` takes `Permit { id : BigInt }` as its 1st argument"
                            }
                        ],
                    ),
                    staged_path=staged_fixture,
                ),
                [],
            )

            # Rejects diagnostic originating in a production server file instead of the fixture.
            wrong_file = runner.evaluate_diagnostics(
                case,
                1,
                self._diag(
                    "FLICK-T003",
                    str(staged_prod),
                    "expected `Permit { id : BigInt }`, found `BigInt`",
                    related=[
                        {
                            "message": "`Articles.apply_edit` takes `Permit { id : BigInt }` as its 1st argument"
                        }
                    ],
                ),
                staged_path=staged_fixture,
            )
            self.assertTrue(any("no diagnostic matched" in e for e in wrong_file))

            # Rejects mismatch at the wrong argument position.
            wrong_arg = runner.evaluate_diagnostics(
                case,
                1,
                self._diag(
                    "FLICK-T003",
                    str(staged_fixture),
                    "expected `Permit { id : BigInt }`, found `BigInt`",
                    related=[
                        {
                            "message": "`Articles.apply_edit` takes `Permit { id : BigInt }` as its 2nd argument"
                        }
                    ],
                ),
                staged_path=staged_fixture,
            )
            self.assertTrue(any("no diagnostic matched" in e for e in wrong_arg))

    def test_expected_span_text_pins_exact_diagnostic_location(self) -> None:
        source_bytes = (
            "/// Multi-byte prefix — UTF-8\n"
            "let f raw_body = Validate.ValidatedCommentText raw_body\n"
        ).encode("utf-8")
        ctor_start = source_bytes.index(b"Validate.ValidatedCommentText")
        ctor_end = ctor_start + len(b"Validate.ValidatedCommentText")
        arg_start = source_bytes.rindex(b"raw_body")
        arg_end = arg_start + len(b"raw_body")

        case = runner.CompileFailCase(
            name="private-ctor-span",
            project_dir="tests/compile-fail/conduit-server-boundaries",
            expected_path="tests/compile-fail/conduit-server-boundaries/src/Fixture.fl",
            expected_code="FLICK-T001",
            expected_message_substring="`Validate.ValidatedCommentText` is a type",
            expected_span_text="Validate.ValidatedCommentText",
        )

        # Matches when the diagnostic range covers the constructor expression.
        self.assertEqual(
            runner.evaluate_diagnostics(
                case,
                1,
                self._diag(
                    "FLICK-T001",
                    case.expected_path,
                    "`Validate.ValidatedCommentText` is a type, not a constructor or a service",
                    diag_range={"start": ctor_start, "end": ctor_end},
                ),
                source_bytes=source_bytes,
            ),
            [],
        )

        # Rejects when the diagnostic range points at a different span (e.g. the argument).
        wrong_span = runner.evaluate_diagnostics(
            case,
            1,
            self._diag(
                "FLICK-T001",
                case.expected_path,
                "`Validate.ValidatedCommentText` is a type, not a constructor or a service",
                diag_range={"start": arg_start, "end": arg_end},
            ),
            source_bytes=source_bytes,
        )
        self.assertTrue(any("no diagnostic matched" in e for e in wrong_span))

        # Rejects when range or source bytes are missing.
        missing_range = runner.evaluate_diagnostics(
            case,
            1,
            self._diag(
                "FLICK-T001",
                case.expected_path,
                "`Validate.ValidatedCommentText` is a type, not a constructor or a service",
            ),
            source_bytes=source_bytes,
        )
        self.assertTrue(any("no diagnostic matched" in e for e in missing_range))

        missing_source = runner.evaluate_diagnostics(
            case,
            1,
            self._diag(
                "FLICK-T001",
                case.expected_path,
                "`Validate.ValidatedCommentText` is a type, not a constructor or a service",
                diag_range={"start": ctor_start, "end": ctor_end},
            ),
        )
        self.assertTrue(any("no diagnostic matched" in e for e in missing_source))

    def test_evaluate_positive_control(self) -> None:
        control = runner.PositiveControlCase(
            name="conduit-server-positive",
            source_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerPositiveControls.fl",
            overlay_project_dir="examples/conduit/server",
            target="go",
        )
        self.assertEqual(runner.evaluate_positive_control(control, 0, ""), [])
        self.assertTrue(
            any(
                "expected exit code 0" in e
                for e in runner.evaluate_positive_control(control, 1, "")
            )
        )
        self.assertTrue(
            any(
                "expected zero diagnostics" in e
                for e in runner.evaluate_positive_control(
                    control,
                    0,
                    self._diag("FLICK-W001", "Fixture.fl", "unused"),
                )
            )
        )
        self.assertTrue(
            any(
                "invalid JSON diagnostic output" in e
                for e in runner.evaluate_positive_control(control, 1, "not-json")
            )
        )

    def test_rewrite_manifest_dependency_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            server_dir = root / "examples" / "conduit" / "server"
            contract_dir = root / "examples" / "conduit" / "contract"
            pkg_dir = root / "packages" / "void-policy"
            for d in (server_dir, contract_dir, pkg_dir):
                d.mkdir(parents=True)

            manifest = (
                'schema-version = 1\n\n'
                '[project]\n'
                'kind = "app"\n'
                'source-dir = "src"\n\n'
                '[dependencies]\n'
                'std = "0.5.0"\n'
                'conduit-contract = { path = "../contract" }\n'
                'void-policy = { path = "../../../packages/void-policy" }\n\n'
                '[build]\n'
                'path = "keep-non-dep-relative"\n'
                'target = "go"\n'
            )
            rewritten = runner.rewrite_manifest_dependency_paths(manifest, server_dir)
            self.assertIn(f'path = "{contract_dir.resolve().as_posix()}"', rewritten)
            self.assertIn(f'path = "{pkg_dir.resolve().as_posix()}"', rewritten)
            self.assertIn('path = "keep-non-dep-relative"', rewritten)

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

        controls_for_a09 = runner.select_positive_controls(
            runner.POSITIVE_CONTROLS, selected, ["a09-"]
        )
        self.assertEqual(controls_for_a09, ())

        selected_conduit = runner.select_cases(runner.CASES, ["conduit-server-"])
        self.assertEqual(len(selected_conduit), 18)
        controls_for_conduit = runner.select_positive_controls(
            runner.POSITIVE_CONTROLS, selected_conduit, ["conduit-server-"]
        )
        self.assertEqual(len(controls_for_conduit), 1)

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
        self.assertEqual(len(t003_cases), 35)
        self.assertEqual(len(t001_cases), 15)
        for case in runner.CASES:
            self.assertTrue(
                (repo_root / case.project_dir).is_dir(),
                f"Missing fixture directory for {case.name}: {case.project_dir}",
            )
            self.assertTrue(
                (repo_root / case.expected_path).is_file(),
                f"Missing fixture source file for {case.name}: {case.expected_path}",
            )
            if case.overlay_project_dir is not None:
                self.assertTrue(
                    (repo_root / case.overlay_project_dir / "flick.toml").is_file(),
                    f"Missing overlay manifest for {case.name}: {case.overlay_project_dir}",
                )

        control_names = [control.name for control in runner.POSITIVE_CONTROLS]
        self.assertEqual(
            len(control_names),
            len(set(control_names)),
            "Duplicate positive control names",
        )
        for control in runner.POSITIVE_CONTROLS:
            self.assertTrue(
                (repo_root / control.source_path).is_file(),
                f"Missing positive control source file: {control.source_path}",
            )
            self.assertTrue(
                (repo_root / control.overlay_project_dir / "flick.toml").is_file(),
                f"Missing positive control overlay manifest: {control.overlay_project_dir}",
            )


if __name__ == "__main__":
    unittest.main()
