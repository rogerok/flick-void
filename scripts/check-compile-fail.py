#!/usr/bin/env python3
"""Verify T12 negative compile-fail fixtures against Flick 0.4.0 JSON diagnostics.

Each fixture must:
- exit with code 1 from `flick check --diagnostics json --project <dir>`;
- emit zero resolution (`FLICK-R*`), syntax (`FLICK-S*`), or project (`FLICK-P*`) errors;
- emit the exact expected diagnostic code (`FLICK-T003`) at the expected source file
  and message substring.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CompileFailCase:
    name: str
    project_dir: str
    expected_path: str
    expected_code: str
    expected_message_substring: str


CASES: tuple[CompileFailCase, ...] = (
    CompileFailCase(
        name="t12-binding-encode",
        project_dir="tests/compile-fail/t12-binding-encode",
        expected_path="tests/compile-fail/t12-binding-encode/src/T12BindingEncode.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CheckedDraft`, found `CommentDraft`",
    ),
    CompileFailCase(
        name="t12-unvalidated-comment",
        project_dir="tests/compile-fail/t12-unvalidated-comment",
        expected_path="tests/compile-fail/t12-unvalidated-comment/src/T12UnvalidatedComment.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ValidatedComment`, found `CommentDraft`",
    ),
)

FORBIDDEN_PREFIXES: tuple[str, ...] = ("FLICK-R", "FLICK-S", "FLICK-P")


def parse_diagnostics(output: str) -> list[dict[str, object]]:
    diagnostics: list[dict[str, object]] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict) and parsed.get("type") == "diagnostic":
            diagnostics.append(parsed)
    return diagnostics


def check_case(repo_root: Path, case: CompileFailCase) -> list[str]:
    errors: list[str] = []
    project_path = repo_root / case.project_dir
    if not project_path.is_dir():
        return [f"{case.name}: missing fixture directory {case.project_dir}"]

    proc = subprocess.run(
        [
            "flick",
            "check",
            "--diagnostics",
            "json",
            "--project",
            case.project_dir,
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )

    if proc.returncode != 1:
        errors.append(
            f"{case.name}: expected exit code 1, got {proc.returncode}"
        )

    combined = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
    try:
        diagnostics = parse_diagnostics(combined)
    except json.JSONDecodeError as exc:
        errors.append(f"{case.name}: invalid JSON diagnostic output: {exc}")
        return errors

    if not diagnostics:
        errors.append(f"{case.name}: expected diagnostics, got none")
        return errors

    codes = [str(d.get("code", "")) for d in diagnostics]
    forbidden = [
        code for code in codes if code.startswith(FORBIDDEN_PREFIXES)
    ]
    if forbidden:
        errors.append(
            f"{case.name}: unexpected resolution/syntax/project diagnostics: {forbidden}"
        )

    if codes != [case.expected_code]:
        errors.append(
            f"{case.name}: expected exact codes [{case.expected_code}], got {codes}"
        )

    matching = [
        d
        for d in diagnostics
        if d.get("code") == case.expected_code
        and str(d.get("path", "")).replace("\\", "/") == case.expected_path
        and case.expected_message_substring in str(d.get("message", ""))
    ]
    if not matching:
        errors.append(
            f"{case.name}: no diagnostic matched code={case.expected_code}, "
            f"path={case.expected_path}, message~={case.expected_message_substring!r}; "
            f"actual={diagnostics}"
        )

    return errors


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    all_errors: list[str] = []

    for case in CASES:
        case_errors = check_case(repo_root, case)
        if case_errors:
            all_errors.extend(case_errors)
            print(f"FAIL {case.name}")
            for err in case_errors:
                print(f"  - {err}")
        else:
            print(
                f"PASS {case.name}: exit=1, exact {case.expected_code} at {case.expected_path}"
            )

    if all_errors:
        return 1

    print(f"All {len(CASES)} T12 compile-fail checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
