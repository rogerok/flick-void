#!/usr/bin/env python3
"""Verify negative compile-fail fixtures (T12, P05, A09, SESS07, SEC07, Conduit AuthToken,
and private-constructor guards) against Flick 0.5.0 JSON diagnostics.

Each fixture must:
- exit with code 1 from `flick check --diagnostics json --project <dir>`;
- emit zero resolution (`FLICK-R*`), syntax (`FLICK-S*`), or project (`FLICK-P*`) errors;
- emit the exact per-case expected diagnostic code (e.g. `FLICK-T003` for raw-input type
  mismatches, `FLICK-T001` for private-constructor access boundaries) at the expected
  source file and message substring.
"""

from __future__ import annotations

import argparse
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
    CompileFailCase(
        name="t12-raw-record-field-error",
        project_dir="tests/compile-fail/t12-raw-record-field-error",
        expected_path="tests/compile-fail/t12-raw-record-field-error/src/T12RawRecordFieldError.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `FieldError SampleField`, found `{",
    ),
    CompileFailCase(
        name="t12-private-field-error-ctor",
        project_dir="tests/compile-fail/t12-private-field-error-ctor",
        expected_path="tests/compile-fail/t12-private-field-error-ctor/src/T12PrivateFieldErrorCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Contract` does not export constructor `FieldError`",
    ),
    CompileFailCase(
        name="t12-private-viewer-key-ctor",
        project_dir="tests/compile-fail/t12-private-viewer-key-ctor",
        expected_path="tests/compile-fail/t12-private-viewer-key-ctor/src/T12PrivateViewerKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Identity` does not export constructor `ViewerKey`",
    ),
    CompileFailCase(
        name="t12-private-form-instance-id-ctor",
        project_dir="tests/compile-fail/t12-private-form-instance-id-ctor",
        expected_path="tests/compile-fail/t12-private-form-instance-id-ctor/src/T12PrivateFormInstanceIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Identity` does not export constructor `FormInstanceId`",
    ),
    CompileFailCase(
        name="t12-private-draft-revision-ctor",
        project_dir="tests/compile-fail/t12-private-draft-revision-ctor",
        expected_path="tests/compile-fail/t12-private-draft-revision-ctor/src/T12PrivateDraftRevisionCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Identity` does not export constructor `DraftRevision`",
    ),
    CompileFailCase(
        name="t12-private-command-generation-ctor",
        project_dir="tests/compile-fail/t12-private-command-generation-ctor",
        expected_path="tests/compile-fail/t12-private-command-generation-ctor/src/T12PrivateCommandGenerationCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Identity` does not export constructor `CommandGeneration`",
    ),
    CompileFailCase(
        name="p05-unpermitted-write",
        project_dir="tests/compile-fail/p05-unpermitted-write",
        expected_path="tests/compile-fail/p05-unpermitted-write/src/P05UnpermittedWrite.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit CommentRecord`, found `CommentRecord`",
    ),
    CompileFailCase(
        name="p05-bare-id-write",
        project_dir="tests/compile-fail/p05-bare-id-write",
        expected_path="tests/compile-fail/p05-bare-id-write/src/P05BareIdWrite.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit CommentRecord`, found `BigInt`",
    ),
    CompileFailCase(
        name="p05-private-permit-ctor",
        project_dir="tests/compile-fail/p05-private-permit-ctor",
        expected_path="tests/compile-fail/p05-private-permit-ctor/src/P05PrivatePermitCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Policy.Permit` is a type, not a constructor or a service",
    ),
    CompileFailCase(
        name="a09-raw-string-signing-key",
        project_dir="tests/compile-fail/a09-raw-string-signing-key",
        expected_path="tests/compile-fail/a09-raw-string-signing-key/src/A09RawStringSigningKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `SigningKey`, found `String`",
    ),
    CompileFailCase(
        name="a09-raw-bytes-signing-key",
        project_dir="tests/compile-fail/a09-raw-bytes-signing-key",
        expected_path="tests/compile-fail/a09-raw-bytes-signing-key/src/A09RawBytesSigningKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `SigningKey`, found `List Int`",
    ),
    CompileFailCase(
        name="a09-unverified-subject-identity",
        project_dir="tests/compile-fail/a09-unverified-subject-identity",
        expected_path="tests/compile-fail/a09-unverified-subject-identity/src/A09UnverifiedSubjectIdentity.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Identity AuthMethod Account`, found `Account`",
    ),
    CompileFailCase(
        name="a09-private-identity-ctor",
        project_dir="tests/compile-fail/a09-private-identity-ctor",
        expected_path="tests/compile-fail/a09-private-identity-ctor/src/A09PrivateIdentityCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Auth.Identity` is a type, not a constructor or a service",
    ),
    CompileFailCase(
        name="a09-private-signing-key-ctor",
        project_dir="tests/compile-fail/a09-private-signing-key-ctor",
        expected_path="tests/compile-fail/a09-private-signing-key-ctor/src/A09PrivateSigningKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Secret.SigningKey` is a type, not a constructor or a service",
    ),
    CompileFailCase(
        name="sess07-raw-string-session-handle",
        project_dir="tests/compile-fail/sess07-raw-string-session-handle",
        expected_path="tests/compile-fail/sess07-raw-string-session-handle/src/Sess07RawStringSessionHandle.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `SessionHandle`, found `String`",
    ),
    CompileFailCase(
        name="sess07-raw-int-token-version",
        project_dir="tests/compile-fail/sess07-raw-int-token-version",
        expected_path="tests/compile-fail/sess07-raw-int-token-version/src/Sess07RawIntTokenVersion.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `TokenVersion`, found `Int`",
    ),
    CompileFailCase(
        name="sess07-raw-float-ttl",
        project_dir="tests/compile-fail/sess07-raw-float-ttl",
        expected_path="tests/compile-fail/sess07-raw-float-ttl/src/Sess07RawFloatTtl.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Ttl`, found `Float`",
    ),
    CompileFailCase(
        name="sess07-raw-int-ttl",
        project_dir="tests/compile-fail/sess07-raw-int-ttl",
        expected_path="tests/compile-fail/sess07-raw-int-ttl/src/Sess07RawIntTtl.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Ttl`, found `Int`",
    ),
    CompileFailCase(
        name="sess07-raw-float-expires-at",
        project_dir="tests/compile-fail/sess07-raw-float-expires-at",
        expected_path="tests/compile-fail/sess07-raw-float-expires-at/src/Sess07RawFloatExpiresAt.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ExpiresAt`, found `Float`",
    ),
    CompileFailCase(
        name="sess07-raw-record-token-claims",
        project_dir="tests/compile-fail/sess07-raw-record-token-claims",
        expected_path="tests/compile-fail/sess07-raw-record-token-claims/src/Sess07RawRecordTokenClaims.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `TokenClaims`, found `RawClaims`",
    ),
    CompileFailCase(
        name="sess07-private-accepted-schemes-ctor",
        project_dir="tests/compile-fail/sess07-private-accepted-schemes-ctor",
        expected_path="tests/compile-fail/sess07-private-accepted-schemes-ctor/src/Sess07PrivateAcceptedSchemesCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`AuthHttp.AcceptedSchemes` is a type, not a constructor or a service",
    ),
    CompileFailCase(
        name="sess07-private-header-credential-ctor",
        project_dir="tests/compile-fail/sess07-private-header-credential-ctor",
        expected_path="tests/compile-fail/sess07-private-header-credential-ctor/src/Sess07PrivateHeaderCredentialCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`AuthHttp.HeaderCredential` is a type, not a constructor or a service",
    ),
    CompileFailCase(
        name="sess07-private-stateless-claims-ctor",
        project_dir="tests/compile-fail/sess07-private-stateless-claims-ctor",
        expected_path="tests/compile-fail/sess07-private-stateless-claims-ctor/src/Sess07PrivateStatelessClaimsCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="cannot find constructor `StatelessClaims`",
    ),
    CompileFailCase(
        name="sess07-private-versioned-claims-ctor",
        project_dir="tests/compile-fail/sess07-private-versioned-claims-ctor",
        expected_path="tests/compile-fail/sess07-private-versioned-claims-ctor/src/Sess07PrivateVersionedClaimsCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="cannot find constructor `VersionedClaims`",
    ),
    CompileFailCase(
        name="sec07-raw-string-csrf-token",
        project_dir="tests/compile-fail/sec07-raw-string-csrf-token",
        expected_path="tests/compile-fail/sec07-raw-string-csrf-token/src/Sec07RawStringCsrfToken.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CsrfToken`, found `String`",
    ),
    CompileFailCase(
        name="sec07-raw-string-trusted-origin",
        project_dir="tests/compile-fail/sec07-raw-string-trusted-origin",
        expected_path="tests/compile-fail/sec07-raw-string-trusted-origin/src/Sec07RawStringTrustedOrigin.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `TrustedOrigin`, found `String`",
    ),
    CompileFailCase(
        name="sec07-private-csrf-token-ctor",
        project_dir="tests/compile-fail/sec07-private-csrf-token-ctor",
        expected_path="tests/compile-fail/sec07-private-csrf-token-ctor/src/Sec07PrivateCsrfTokenCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Csrf` does not export constructor `CsrfToken`",
    ),
    CompileFailCase(
        name="sec07-private-trusted-origin-ctor",
        project_dir="tests/compile-fail/sec07-private-trusted-origin-ctor",
        expected_path="tests/compile-fail/sec07-private-trusted-origin-ctor/src/Sec07PrivateTrustedOriginCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Origin` does not export constructor `TrustedOrigin`",
    ),
    CompileFailCase(
        name="conduit-raw-redacted-auth-token",
        project_dir="tests/compile-fail/conduit-raw-redacted-auth-token",
        expected_path="tests/compile-fail/conduit-raw-redacted-auth-token/src/ConduitRawRedactedAuthToken.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Option AuthToken`, found `Option (Redacted String)`",
    ),
    CompileFailCase(
        name="conduit-raw-string-auth-token",
        project_dir="tests/compile-fail/conduit-raw-string-auth-token",
        expected_path="tests/compile-fail/conduit-raw-string-auth-token/src/ConduitRawStringAuthToken.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Option AuthToken`, found `Option String`",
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


def evaluate_diagnostics(
    case: CompileFailCase,
    returncode: int,
    combined_output: str,
) -> list[str]:
    """Validate process exit code and JSONL diagnostics against a fixture contract."""
    errors: list[str] = []
    if returncode != 1:
        errors.append(f"{case.name}: expected exit code 1, got {returncode}")

    try:
        diagnostics = parse_diagnostics(combined_output)
    except json.JSONDecodeError as exc:
        errors.append(f"{case.name}: invalid JSON diagnostic output: {exc}")
        return errors

    if not diagnostics:
        errors.append(f"{case.name}: expected diagnostics, got none")
        return errors

    codes = [str(d.get("code", "")) for d in diagnostics]
    forbidden = [code for code in codes if code.startswith(FORBIDDEN_PREFIXES)]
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


def check_case(repo_root: Path, case: CompileFailCase) -> list[str]:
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

    combined = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
    return evaluate_diagnostics(case, proc.returncode, combined)


def select_cases(
    cases: tuple[CompileFailCase, ...],
    filters: list[str],
) -> tuple[CompileFailCase, ...]:
    if not filters:
        return cases
    lowered = [flt.lower() for flt in filters]
    return tuple(
        case
        for case in cases
        if any(
            flt in case.name.lower() or flt in case.project_dir.lower()
            for flt in lowered
        )
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Verify Flick negative compile-fail fixtures against exact JSON diagnostics."
    )
    parser.add_argument(
        "--filter",
        action="append",
        default=[],
        help="Run only fixtures whose name or directory contains this substring (repeatable).",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List selected compile-fail fixtures and their expected diagnostic codes.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    selected = select_cases(CASES, args.filter)
    if not selected:
        sys.stderr.write(
            f"No compile-fail fixtures matched filter(s): {', '.join(args.filter)}\n"
        )
        return 2

    if args.list:
        for case in selected:
            print(f"{case.name} ({case.expected_code}) -> {case.expected_path}")
        return 0

    repo_root = Path(__file__).resolve().parent.parent
    all_errors: list[str] = []

    for case in selected:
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

    print(f"All {len(selected)} compile-fail checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
