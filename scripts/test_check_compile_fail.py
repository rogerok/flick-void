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

    def test_decoy_type_error_fails_span_and_line_matching(self) -> None:
        cases_by_name = {case.name: case for case in runner.CASES}

        # 1. t12-unvalidated-comment (Probe B3): genuine call passes; decoy fails.
        t12_case = cases_by_name["t12-unvalidated-comment"]
        genuine_src = (
            "module T12UnvalidatedComment exposing (reject_unvalidated_comment)\n"
            "let reject_unvalidated_comment draft = encode_comment draft\n"
        ).encode("utf-8")
        genuine_start = genuine_src.rindex(b"draft")
        genuine_end = genuine_start + len(b"draft")
        self.assertEqual(
            runner.evaluate_diagnostics(
                t12_case,
                1,
                self._diag(
                    "FLICK-T003",
                    t12_case.expected_path,
                    "expected `ValidatedComment`, found `CommentDraft`",
                    related=[
                        {
                            "message": "`encode_comment` takes `ValidatedComment` as its 1st argument"
                        }
                    ],
                    diag_range={"start": genuine_start, "end": genuine_end},
                ),
                source_bytes=genuine_src,
            ),
            [],
        )

        # Decoy with a different identifier on another line fails span, line, and related.
        decoy_diff_src = (
            "module T12UnvalidatedComment exposing (reject_unvalidated_comment)\n"
            "let decoy (v : ValidatedComment) : String = \"\"\n"
            "let trigger_decoy raw_draft = decoy raw_draft\n"
            "let reject_unvalidated_comment draft = valid_encode draft\n"
        ).encode("utf-8")
        decoy_diff_start = decoy_diff_src.rindex(b"raw_draft")
        decoy_diff_end = decoy_diff_start + len(b"raw_draft")
        decoy_diff_errors = runner.evaluate_diagnostics(
            t12_case,
            1,
            self._diag(
                "FLICK-T003",
                t12_case.expected_path,
                "expected `ValidatedComment`, found `CommentDraft`",
                related=[
                    {
                        "message": "the 1st argument of `decoy` is declared as `ValidatedComment` here"
                    }
                ],
                diag_range={"start": decoy_diff_start, "end": decoy_diff_end},
            ),
            source_bytes=decoy_diff_src,
        )
        self.assertTrue(any("no diagnostic matched" in e for e in decoy_diff_errors))

        # Even a decoy reusing the exact same identifier `draft` fails related + line checks.
        decoy_same_var_src = (
            "module T12UnvalidatedComment exposing (reject_unvalidated_comment)\n"
            "let decoy (v : ValidatedComment) : String = \"\"\n"
            "let trigger_decoy draft = decoy draft\n"
            "let reject_unvalidated_comment draft = valid_encode draft\n"
        ).encode("utf-8")
        decoy_same_start = decoy_same_var_src.index(b"= decoy draft") + len(b"= decoy ")
        decoy_same_end = decoy_same_start + len(b"draft")
        self.assertEqual(decoy_same_var_src[decoy_same_start:decoy_same_end], b"draft")
        decoy_same_errors = runner.evaluate_diagnostics(
            t12_case,
            1,
            self._diag(
                "FLICK-T003",
                t12_case.expected_path,
                "expected `ValidatedComment`, found `CommentDraft`",
                related=[
                    {
                        "message": "the 1st argument of `decoy` is declared as `ValidatedComment` here"
                    }
                ],
                diag_range={"start": decoy_same_start, "end": decoy_same_end},
            ),
            source_bytes=decoy_same_var_src,
        )
        self.assertTrue(any("no diagnostic matched" in e for e in decoy_same_errors))

        # 2. t12-binding-encode: generic related message + same span `draft` still fails line check.
        binding_case = cases_by_name["t12-binding-encode"]
        binding_decoy_src = (
            "module T12BindingEncode exposing (reject_unvalidated_draft)\n"
            "let trigger_decoy draft = decoy_binding.encode draft\n"
            "let reject_unvalidated_draft draft = valid_call draft\n"
        ).encode("utf-8")
        binding_start = binding_decoy_src.index(b"decoy_binding.encode draft") + len(
            b"decoy_binding.encode "
        )
        binding_end = binding_start + len(b"draft")
        binding_errors = runner.evaluate_diagnostics(
            binding_case,
            1,
            self._diag(
                "FLICK-T003",
                binding_case.expected_path,
                "expected `CheckedDraft`, found `CommentDraft`",
                related=[
                    {
                        "message": "this function takes `CheckedDraft` as its 1st argument"
                    }
                ],
                diag_range={"start": binding_start, "end": binding_end},
            ),
            source_bytes=binding_decoy_src,
        )
        self.assertTrue(any("no diagnostic matched" in e for e in binding_errors))

        # 3. sec07-raw-string-trusted-origin: no related message + same span `raw_origin` fails line check.
        origin_case = cases_by_name["sec07-raw-string-trusted-origin"]
        self.assertEqual(origin_case.expected_related_substrings, ())
        origin_decoy_src = (
            "module Sec07RawStringTrustedOrigin exposing (reject_raw_origin)\n"
            "let trigger_decoy raw_origin = decoy [raw_origin]\n"
            "let reject_raw_origin raw_origin = Origin.default_policy\n"
        ).encode("utf-8")
        origin_start = origin_decoy_src.index(b"[raw_origin]") + 1
        origin_end = origin_start + len(b"raw_origin")
        origin_errors = runner.evaluate_diagnostics(
            origin_case,
            1,
            self._diag(
                "FLICK-T003",
                origin_case.expected_path,
                "expected `TrustedOrigin`, found `String`",
                related=[],
                diag_range={"start": origin_start, "end": origin_end},
            ),
            source_bytes=origin_decoy_src,
        )
        self.assertTrue(any("no diagnostic matched" in e for e in origin_errors))

    def test_validate_fixture_registry_rejects_unregistered_dirs_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Minimal valid standalone fixture + overlay fixture + positive control + README.md.
            standalone_src = root / "tests/compile-fail/a01-sample/src/Sample.fl"
            standalone_src.parent.mkdir(parents=True)
            standalone_src.write_text("let f x = g x\n", encoding="utf-8")
            (root / "tests/compile-fail/a01-sample/flick.toml").write_text(
                "[project]\nkind = 'lib'\n", encoding="utf-8"
            )

            overlay_neg = root / "tests/compile-fail/overlay-group/src/Neg.fl"
            overlay_pos = root / "tests/compile-fail/overlay-group/src/Pos.fl"
            overlay_neg.parent.mkdir(parents=True)
            overlay_neg.write_text("let f x = h x\n", encoding="utf-8")
            overlay_pos.write_text("let ok = 1\n", encoding="utf-8")
            (root / "examples/app/flick.toml").parent.mkdir(parents=True)
            (root / "examples/app/flick.toml").write_text(
                "[project]\nkind = 'app'\n", encoding="utf-8"
            )
            (root / "tests/compile-fail/README.md").write_text(
                "# Fixtures\n", encoding="utf-8"
            )

            cases = (
                runner.CompileFailCase(
                    name="a01-sample",
                    project_dir="tests/compile-fail/a01-sample",
                    expected_path="tests/compile-fail/a01-sample/src/Sample.fl",
                    expected_code="FLICK-T003",
                    expected_message_substring="expected",
                    expected_span_text="x",
                    expected_line_substring="g x",
                ),
                runner.CompileFailCase(
                    name="overlay-neg",
                    project_dir="tests/compile-fail/overlay-group",
                    expected_path="tests/compile-fail/overlay-group/src/Neg.fl",
                    expected_code="FLICK-T003",
                    expected_message_substring="expected",
                    expected_span_text="x",
                    expected_line_substring="h x",
                    target="go",
                    overlay_project_dir="examples/app",
                ),
            )
            controls = (
                runner.PositiveControlCase(
                    name="overlay-pos",
                    source_path="tests/compile-fail/overlay-group/src/Pos.fl",
                    overlay_project_dir="examples/app",
                    target="go",
                ),
            )

            self.assertEqual(
                runner.validate_fixture_registry(root, cases, controls),
                [],
            )

            # 1. Empty orphan directory under tests/compile-fail/ must fail.
            orphan_dir = root / "tests/compile-fail/z99-unregistered"
            orphan_dir.mkdir()
            dir_errors = runner.validate_fixture_registry(root, cases, controls)
            self.assertTrue(
                any(
                    "Unregistered compile-fail fixture directory: tests/compile-fail/z99-unregistered"
                    in e
                    for e in dir_errors
                ),
                f"Expected orphan dir failure, got {dir_errors}",
            )
            orphan_dir.rmdir()

            # 2. Orphan .fl file inside a registered directory must fail.
            orphan_overlay_fl = root / "tests/compile-fail/overlay-group/src/Unregistered.fl"
            orphan_overlay_fl.write_text("let bad = 1\n", encoding="utf-8")
            fl_errors = runner.validate_fixture_registry(root, cases, controls)
            self.assertTrue(
                any(
                    "Unregistered compile-fail source file: tests/compile-fail/overlay-group/src/Unregistered.fl"
                    in e
                    for e in fl_errors
                ),
                f"Expected orphan .fl failure, got {fl_errors}",
            )
            orphan_overlay_fl.unlink()

            # 3. Orphan .fl file directly under tests/compile-fail/ must fail.
            orphan_root_fl = root / "tests/compile-fail/Orphan.fl"
            orphan_root_fl.write_text("let bad = 1\n", encoding="utf-8")
            root_fl_errors = runner.validate_fixture_registry(root, cases, controls)
            self.assertTrue(
                any(
                    "Unregistered compile-fail source file: tests/compile-fail/Orphan.fl"
                    in e
                    for e in root_fl_errors
                ),
                f"Expected orphan root .fl failure, got {root_fl_errors}",
            )
            orphan_root_fl.unlink()

            # 4. Orphan flick.toml inside an overlay directory must fail.
            orphan_manifest = root / "tests/compile-fail/overlay-group/flick.toml"
            orphan_manifest.write_text("[project]\nkind = 'lib'\n", encoding="utf-8")
            manifest_errors = runner.validate_fixture_registry(root, cases, controls)
            self.assertTrue(
                any(
                    "Unregistered compile-fail manifest: tests/compile-fail/overlay-group/flick.toml"
                    in e
                    for e in manifest_errors
                ),
                f"Expected orphan manifest failure, got {manifest_errors}",
            )
            orphan_manifest.unlink()

            # 5. Missing expected_span_text or expected_line_substring must fail.
            unpinned_cases = (
                runner.CompileFailCase(
                    name="a01-sample",
                    project_dir="tests/compile-fail/a01-sample",
                    expected_path="tests/compile-fail/a01-sample/src/Sample.fl",
                    expected_code="FLICK-T003",
                    expected_message_substring="expected",
                ),
                cases[1],
            )
            unpinned_errors = runner.validate_fixture_registry(root, unpinned_cases, controls)
            self.assertTrue(
                any("expected_span_text must be non-empty" in e for e in unpinned_errors)
            )
            self.assertTrue(
                any("expected_line_substring must be non-empty" in e for e in unpinned_errors)
            )

    def test_main_rejects_unregistered_fixture_even_with_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            # Materialize lightweight stubs for all registered fixtures/manifests so the
            # only registry failure is the injected orphan directory.
            for case in runner.CASES:
                src = tmp_root / case.expected_path
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_text("", encoding="utf-8")
                if case.overlay_project_dir is not None:
                    manifest = tmp_root / case.overlay_project_dir / "flick.toml"
                else:
                    manifest = tmp_root / case.project_dir / "flick.toml"
                manifest.parent.mkdir(parents=True, exist_ok=True)
                manifest.write_text("", encoding="utf-8")
            for control in runner.POSITIVE_CONTROLS:
                src = tmp_root / control.source_path
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_text("", encoding="utf-8")
                manifest = tmp_root / control.overlay_project_dir / "flick.toml"
                manifest.parent.mkdir(parents=True, exist_ok=True)
                manifest.write_text("", encoding="utf-8")

            # Clean copy passes validate_fixture_registry.
            self.assertEqual(runner.validate_fixture_registry(tmp_root), [])

            # Inject an orphan directory and verify main() exits 1 both unfiltered and filtered.
            (tmp_root / "tests/compile-fail/z99-unregistered").mkdir(parents=True)

            out_unfiltered = io.StringIO()
            with contextlib.redirect_stdout(out_unfiltered):
                rc_unfiltered = runner.main([], repo_root=tmp_root)
            self.assertEqual(rc_unfiltered, 1)
            self.assertIn("FAIL registry completeness", out_unfiltered.getvalue())
            self.assertIn("z99-unregistered", out_unfiltered.getvalue())

            out_filtered = io.StringIO()
            with contextlib.redirect_stdout(out_filtered):
                rc_filtered = runner.main(
                    ["--filter", "t12-unvalidated-comment"],
                    repo_root=tmp_root,
                )
            self.assertEqual(rc_filtered, 1)
            self.assertIn("FAIL registry completeness", out_filtered.getvalue())
            self.assertIn("z99-unregistered", out_filtered.getvalue())

    def test_all_registered_cases_pin_span_and_line(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        for case in runner.CASES:
            self.assertTrue(
                bool(case.expected_span_text and case.expected_span_text.strip()),
                f"{case.name} must pin non-empty expected_span_text",
            )
            self.assertTrue(
                bool(case.expected_line_substring and case.expected_line_substring.strip()),
                f"{case.name} must pin non-empty expected_line_substring",
            )
            source_text = (repo_root / case.expected_path).read_text(encoding="utf-8")
            assert case.expected_span_text is not None
            assert case.expected_line_substring is not None
            self.assertIn(
                case.expected_span_text,
                case.expected_line_substring,
                f"{case.name}: expected_span_text must appear inside expected_line_substring",
            )
            self.assertTrue(
                any(
                    case.expected_line_substring in line
                    for line in source_text.splitlines()
                ),
                f"{case.name}: expected_line_substring not found on any line of {case.expected_path}",
            )

    def test_all_registered_fixture_directories_exist(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self.assertEqual(runner.validate_fixture_registry(repo_root), [])
        names = [case.name for case in runner.CASES]
        self.assertEqual(len(names), len(set(names)), "Duplicate compile-fail case names")
        adapters = {c.name: c.expected_code for c in runner.CASES if c.name.startswith("adapters-")}
        self.assertEqual(adapters["adapters-raw-settlement"], "FLICK-T003")
        self.assertEqual(adapters["adapters-bus-raw-subscriber"], "FLICK-T003")
        self.assertEqual(adapters["adapters-bus-private-relay"], "FLICK-T001")
        self.assertEqual(adapters["adapters-jobs-raw-lease"], "FLICK-T003")
        self.assertEqual(adapters["adapters-raw-bucket"], "FLICK-T003")
        self.assertEqual(adapters["adapters-private-bucket"], "FLICK-T001")
        self.assertEqual(adapters["adapters-auth-raw-purge"], "FLICK-T003")
        self.assertEqual(adapters["adapters-auth-private-purge"], "FLICK-T001")
        for field in ("key", "timeout"):
            self.assertEqual(adapters[f"adapters-mail-raw-{field}"], "FLICK-T003")
            self.assertEqual(adapters[f"adapters-mail-private-{field}"], "FLICK-T001")
        devex = {
            c.name: c.expected_code for c in runner.CASES
            if c.name.startswith(("cli-", "dash-", "dev-"))
        }
        self.assertEqual(len(devex), 7)
        self.assertEqual(devex["cli-raw-operation-id"], "FLICK-T003")
        for prefix, boundary in (("cli", "url"), ("dash", "snapshot"), ("dev", "start")):
            self.assertEqual(devex[f"{prefix}-raw-{boundary}"], "FLICK-T003")
            self.assertEqual(devex[f"{prefix}-private-{boundary}-ctor"], "FLICK-T001")
        existing = [c for c in runner.CASES if c.name not in adapters and c.name not in devex]
        t003_cases = [c for c in existing if c.expected_code == "FLICK-T003"]
        t001_cases = [c for c in existing if c.expected_code == "FLICK-T001"]
        e002_cases = [c for c in existing if c.expected_code == "FLICK-E002"]
        g001_cases = [c for c in existing if c.expected_code == "FLICK-G001"]
        self.assertEqual(len(t003_cases), 139)
        self.assertEqual(len(t001_cases), 111)
        self.assertEqual(len(e002_cases), 2)
        self.assertEqual(len(g001_cases), 1)


if __name__ == "__main__":
    unittest.main()
