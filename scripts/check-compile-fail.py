#!/usr/bin/env python3
"""Verify negative compile-fail fixtures (T12, P05, A09, SESS07, SEC07, Conduit AuthToken,
Conduit Server Go-target boundaries, and private-constructor guards) against Flick 0.5.0
JSON diagnostics.

Each negative fixture must:
- exit with code 1 from `flick check --diagnostics json [--target <target>] --project <dir>`;
- emit zero resolution (`FLICK-R*`), syntax (`FLICK-S*`), or project (`FLICK-P*`) errors;
- emit the exact per-case expected diagnostic code (e.g. `FLICK-T003` for raw-input type
  mismatches, `FLICK-T001` for private-constructor access boundaries) at the expected
  source file and message substrings.

App-overlay fixtures stage an isolated temporary copy of the target app project (such as
`examples/conduit/server`) without modifying any file in the checkout, and pair with
positive controls that must compile cleanly with exit code 0 and zero diagnostics.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CompileFailCase:
    name: str
    project_dir: str
    expected_path: str
    expected_code: str
    expected_message_substring: str
    extra_message_substrings: tuple[str, ...] = ()
    expected_related_substrings: tuple[str, ...] = ()
    expected_span_text: str | None = None
    expected_line_substring: str | None = None
    target: str | None = None
    overlay_project_dir: str | None = None


@dataclass(frozen=True)
class PositiveControlCase:
    name: str
    source_path: str
    overlay_project_dir: str
    target: str = "go"


CASES: tuple[CompileFailCase, ...] = (
    CompileFailCase(
        name="t12-binding-encode",
        project_dir="tests/compile-fail/t12-binding-encode",
        expected_path="tests/compile-fail/t12-binding-encode/src/T12BindingEncode.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CheckedDraft`, found `CommentDraft`",
        expected_related_substrings=(
            "this function takes `CheckedDraft` as its 1st argument",
        ),
        expected_span_text="draft",
        expected_line_substring="sample_binding.encode draft",
    ),
    CompileFailCase(
        name="t12-unvalidated-comment",
        project_dir="tests/compile-fail/t12-unvalidated-comment",
        expected_path="tests/compile-fail/t12-unvalidated-comment/src/T12UnvalidatedComment.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ValidatedComment`, found `CommentDraft`",
        expected_related_substrings=(
            "`encode_comment` takes `ValidatedComment` as its 1st argument",
        ),
        expected_span_text="draft",
        expected_line_substring="encode_comment draft",
    ),
    CompileFailCase(
        name="t12-raw-record-field-error",
        project_dir="tests/compile-fail/t12-raw-record-field-error",
        expected_path="tests/compile-fail/t12-raw-record-field-error/src/T12RawRecordFieldError.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `FieldError SampleField`, found `{",
        expected_span_text='{ field = Body; message = "forged"; depends_on = [Title] }',
        expected_line_substring=(
            'let reject_raw_field_error () = { field = Body; message = "forged"; depends_on = [Title] }'
        ),
    ),
    CompileFailCase(
        name="t12-private-field-error-ctor",
        project_dir="tests/compile-fail/t12-private-field-error-ctor",
        expected_path="tests/compile-fail/t12-private-field-error-ctor/src/T12PrivateFieldErrorCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Contract` does not export constructor `FieldError`",
        expected_span_text="Contract.FieldError",
        expected_line_substring="| Contract.FieldError _ -> true",
    ),
    CompileFailCase(
        name="t12-private-viewer-key-ctor",
        project_dir="tests/compile-fail/t12-private-viewer-key-ctor",
        expected_path="tests/compile-fail/t12-private-viewer-key-ctor/src/T12PrivateViewerKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Identity` does not export constructor `ViewerKey`",
        expected_span_text="Identity.ViewerKey",
        expected_line_substring="| Identity.ViewerKey _ -> true",
    ),
    CompileFailCase(
        name="t12-private-form-instance-id-ctor",
        project_dir="tests/compile-fail/t12-private-form-instance-id-ctor",
        expected_path="tests/compile-fail/t12-private-form-instance-id-ctor/src/T12PrivateFormInstanceIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Identity` does not export constructor `FormInstanceId`",
        expected_span_text="Identity.FormInstanceId",
        expected_line_substring="| Identity.FormInstanceId _ -> true",
    ),
    CompileFailCase(
        name="t12-private-draft-revision-ctor",
        project_dir="tests/compile-fail/t12-private-draft-revision-ctor",
        expected_path="tests/compile-fail/t12-private-draft-revision-ctor/src/T12PrivateDraftRevisionCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Identity` does not export constructor `DraftRevision`",
        expected_span_text="Identity.DraftRevision",
        expected_line_substring="| Identity.DraftRevision _ -> true",
    ),
    CompileFailCase(
        name="t12-private-command-generation-ctor",
        project_dir="tests/compile-fail/t12-private-command-generation-ctor",
        expected_path="tests/compile-fail/t12-private-command-generation-ctor/src/T12PrivateCommandGenerationCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Identity` does not export constructor `CommandGeneration`",
        expected_span_text="Identity.CommandGeneration",
        expected_line_substring="| Identity.CommandGeneration _ -> true",
    ),
    CompileFailCase(
        name="p05-unpermitted-write",
        project_dir="tests/compile-fail/p05-unpermitted-write",
        expected_path="tests/compile-fail/p05-unpermitted-write/src/P05UnpermittedWrite.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit CommentRecord`, found `CommentRecord`",
        expected_related_substrings=(
            "the 1st argument of `delete_comment` is declared as `Permit CommentRecord` here",
        ),
        expected_span_text="comment",
        expected_line_substring="delete_comment comment",
    ),
    CompileFailCase(
        name="p05-bare-id-write",
        project_dir="tests/compile-fail/p05-bare-id-write",
        expected_path="tests/compile-fail/p05-bare-id-write/src/P05BareIdWrite.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit CommentRecord`, found `BigInt`",
        expected_related_substrings=(
            "the 1st argument of `delete_comment` is declared as `Permit CommentRecord` here",
        ),
        expected_span_text="comment_id",
        expected_line_substring="delete_comment comment_id",
    ),
    CompileFailCase(
        name="p05-private-permit-ctor",
        project_dir="tests/compile-fail/p05-private-permit-ctor",
        expected_path="tests/compile-fail/p05-private-permit-ctor/src/P05PrivatePermitCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Policy.Permit` is a type, not a constructor or a service",
        expected_span_text="Policy.Permit",
        expected_line_substring="Policy.Permit 7",
    ),
    CompileFailCase(
        name="a09-raw-string-signing-key",
        project_dir="tests/compile-fail/a09-raw-string-signing-key",
        expected_path="tests/compile-fail/a09-raw-string-signing-key/src/A09RawStringSigningKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `SigningKey`, found `String`",
        expected_related_substrings=(
            "the 1st argument of `key_length` is declared as `SigningKey` here",
        ),
        expected_span_text="raw_secret",
        expected_line_substring="key_length raw_secret",
    ),
    CompileFailCase(
        name="a09-raw-bytes-signing-key",
        project_dir="tests/compile-fail/a09-raw-bytes-signing-key",
        expected_path="tests/compile-fail/a09-raw-bytes-signing-key/src/A09RawBytesSigningKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `SigningKey`, found `List Int`",
        expected_related_substrings=(
            "the 1st argument of `key_length` is declared as `SigningKey` here",
        ),
        expected_span_text="raw_bytes",
        expected_line_substring="key_length raw_bytes",
    ),
    CompileFailCase(
        name="a09-unverified-subject-identity",
        project_dir="tests/compile-fail/a09-unverified-subject-identity",
        expected_path="tests/compile-fail/a09-unverified-subject-identity/src/A09UnverifiedSubjectIdentity.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Identity AuthMethod Account`, found `Account`",
        expected_related_substrings=(
            "the 1st argument of `account_id` is declared as `Identity AuthMethod Account` here",
        ),
        expected_span_text="account",
        expected_line_substring="account_id account",
    ),
    CompileFailCase(
        name="a09-private-identity-ctor",
        project_dir="tests/compile-fail/a09-private-identity-ctor",
        expected_path="tests/compile-fail/a09-private-identity-ctor/src/A09PrivateIdentityCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Auth.Identity` is a type, not a constructor or a service",
        expected_span_text="Auth.Identity",
        expected_line_substring="Auth.Identity { method = auth_method; subject = account }",
    ),
    CompileFailCase(
        name="a09-private-signing-key-ctor",
        project_dir="tests/compile-fail/a09-private-signing-key-ctor",
        expected_path="tests/compile-fail/a09-private-signing-key-ctor/src/A09PrivateSigningKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Secret.SigningKey` is a type, not a constructor or a service",
        expected_span_text="Secret.SigningKey",
        expected_line_substring="Secret.SigningKey (Redacted.make [])",
    ),
    CompileFailCase(
        name="auth4-raw-string-client-key",
        project_dir="tests/compile-fail/auth4-raw-string-client-key",
        expected_path="tests/compile-fail/auth4-raw-string-client-key/src/Auth4RawStringClientKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ClientKey`, found `String`",
        expected_related_substrings=(
            "`Throttle.client_bucket_key` takes `ClientKey` as its 1st argument",
        ),
        expected_span_text="raw_ip",
        expected_line_substring="Throttle.client_bucket_key raw_ip",
    ),
    CompileFailCase(
        name="auth4-raw-string-account-key",
        project_dir="tests/compile-fail/auth4-raw-string-account-key",
        expected_path="tests/compile-fail/auth4-raw-string-account-key/src/Auth4RawStringAccountKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `AccountKey`, found `String`",
        expected_related_substrings=(
            "`Throttle.account_bucket_key` takes `AccountKey` as its 1st argument",
        ),
        expected_span_text="raw_email",
        expected_line_substring="Throttle.account_bucket_key raw_email",
    ),
    CompileFailCase(
        name="auth4-raw-record-bucket-policy",
        project_dir="tests/compile-fail/auth4-raw-record-bucket-policy",
        expected_path="tests/compile-fail/auth4-raw-record-bucket-policy/src/Auth4RawRecordBucketPolicy.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `BucketPolicy`, found `BucketPolicyConfig`",
        expected_related_substrings=(
            "`Throttle.throttle_policy` takes `BucketPolicy` as its 1st argument",
        ),
        expected_span_text="raw_cfg",
        expected_line_substring="Throttle.throttle_policy raw_cfg",
    ),
    CompileFailCase(
        name="auth4-raw-record-throttle-policy",
        project_dir="tests/compile-fail/auth4-raw-record-throttle-policy",
        expected_path="tests/compile-fail/auth4-raw-record-throttle-policy/src/Auth4RawRecordThrottlePolicy.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ThrottlePolicy`, found `BucketPolicy`",
        expected_related_substrings=(
            "`Throttle.check` takes `ThrottlePolicy` as its 1st argument",
        ),
        expected_span_text="raw_policy",
        expected_line_substring="Throttle.check raw_policy store keys now",
    ),
    CompileFailCase(
        name="auth4-raw-int-max-entries",
        project_dir="tests/compile-fail/auth4-raw-int-max-entries",
        expected_path="tests/compile-fail/auth4-raw-int-max-entries/src/Auth4RawIntMaxEntries.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `MaxEntries`, found `Int`",
        expected_related_substrings=(
            "`Throttle.in_memory_store` takes `MaxEntries` as its 1st argument",
        ),
        expected_span_text="raw_limit",
        expected_line_substring="Throttle.in_memory_store raw_limit",
    ),
    CompileFailCase(
        name="auth4-private-client-key-ctor",
        project_dir="tests/compile-fail/auth4-private-client-key-ctor",
        expected_path="tests/compile-fail/auth4-private-client-key-ctor/src/Auth4PrivateClientKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Throttle.ClientKey` is a type, not a constructor or a service",
        expected_span_text="Throttle.ClientKey",
        expected_line_substring='Throttle.ClientKey "ip4:192.0.2.1"',
    ),
    CompileFailCase(
        name="auth4-private-account-key-ctor",
        project_dir="tests/compile-fail/auth4-private-account-key-ctor",
        expected_path="tests/compile-fail/auth4-private-account-key-ctor/src/Auth4PrivateAccountKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Throttle.AccountKey` is a type, not a constructor or a service",
        expected_span_text="Throttle.AccountKey",
        expected_line_substring='Throttle.AccountKey "raw@example.com"',
    ),
    CompileFailCase(
        name="auth4-private-bucket-policy-ctor",
        project_dir="tests/compile-fail/auth4-private-bucket-policy-ctor",
        expected_path="tests/compile-fail/auth4-private-bucket-policy-ctor/src/Auth4PrivateBucketPolicyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Throttle.BucketPolicy` is a type, not a constructor or a service",
        expected_span_text="Throttle.BucketPolicy",
        expected_line_substring="Throttle.BucketPolicy {",
    ),
    CompileFailCase(
        name="auth4-private-throttle-policy-ctor",
        project_dir="tests/compile-fail/auth4-private-throttle-policy-ctor",
        expected_path="tests/compile-fail/auth4-private-throttle-policy-ctor/src/Auth4PrivateThrottlePolicyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Throttle.ThrottlePolicy` is a type, not a constructor or a service",
        expected_span_text="Throttle.ThrottlePolicy",
        expected_line_substring="Throttle.ThrottlePolicy {",
    ),
    CompileFailCase(
        name="auth4-private-max-entries-ctor",
        project_dir="tests/compile-fail/auth4-private-max-entries-ctor",
        expected_path="tests/compile-fail/auth4-private-max-entries-ctor/src/Auth4PrivateMaxEntriesCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Throttle.MaxEntries` is a type, not a constructor or a service",
        expected_span_text="Throttle.MaxEntries",
        expected_line_substring="Throttle.MaxEntries 0",
    ),
    CompileFailCase(
        name="sess07-raw-string-session-handle",
        project_dir="tests/compile-fail/sess07-raw-string-session-handle",
        expected_path="tests/compile-fail/sess07-raw-string-session-handle/src/Sess07RawStringSessionHandle.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `SessionHandle`, found `String`",
        expected_related_substrings=(
            "the 1st argument of `expose_redacted` is declared as `SessionHandle` here",
        ),
        expected_span_text="raw",
        expected_line_substring="expose_redacted raw",
    ),
    CompileFailCase(
        name="sess07-raw-int-token-version",
        project_dir="tests/compile-fail/sess07-raw-int-token-version",
        expected_path="tests/compile-fail/sess07-raw-int-token-version/src/Sess07RawIntTokenVersion.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `TokenVersion`, found `Int`",
        expected_related_substrings=(
            "the 1st argument of `advance_version` is declared as `TokenVersion` here",
        ),
        expected_span_text="raw",
        expected_line_substring="advance_version raw",
    ),
    CompileFailCase(
        name="sess07-raw-float-ttl",
        project_dir="tests/compile-fail/sess07-raw-float-ttl",
        expected_path="tests/compile-fail/sess07-raw-float-ttl/src/Sess07RawFloatTtl.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Ttl`, found `Float`",
        expected_related_substrings=(
            "the 1st argument of `read_ttl` is declared as `Ttl` here",
        ),
        expected_span_text="raw",
        expected_line_substring="read_ttl raw",
    ),
    CompileFailCase(
        name="sess07-raw-int-ttl",
        project_dir="tests/compile-fail/sess07-raw-int-ttl",
        expected_path="tests/compile-fail/sess07-raw-int-ttl/src/Sess07RawIntTtl.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Ttl`, found `Int`",
        expected_related_substrings=(
            "the 1st argument of `read_ttl` is declared as `Ttl` here",
        ),
        expected_span_text="raw",
        expected_line_substring="read_ttl raw",
    ),
    CompileFailCase(
        name="sess07-raw-float-expires-at",
        project_dir="tests/compile-fail/sess07-raw-float-expires-at",
        expected_path="tests/compile-fail/sess07-raw-float-expires-at/src/Sess07RawFloatExpiresAt.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ExpiresAt`, found `Float`",
        expected_related_substrings=(
            "the 1st argument of `read_expiry` is declared as `ExpiresAt` here",
        ),
        expected_span_text="raw",
        expected_line_substring="read_expiry raw",
    ),
    CompileFailCase(
        name="sess07-raw-record-token-claims",
        project_dir="tests/compile-fail/sess07-raw-record-token-claims",
        expected_path="tests/compile-fail/sess07-raw-record-token-claims/src/Sess07RawRecordTokenClaims.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `TokenClaims`, found `RawClaims`",
        expected_related_substrings=(
            "`AuthJwt.sign_hs256` takes `TokenClaims` as its 2nd argument",
        ),
        expected_span_text="raw",
        expected_line_substring="AuthJwt.sign_hs256 key raw",
    ),
    CompileFailCase(
        name="sess07-private-accepted-schemes-ctor",
        project_dir="tests/compile-fail/sess07-private-accepted-schemes-ctor",
        expected_path="tests/compile-fail/sess07-private-accepted-schemes-ctor/src/Sess07PrivateAcceptedSchemesCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`AuthHttp.AcceptedSchemes` is a type, not a constructor or a service",
        expected_span_text="AuthHttp.AcceptedSchemes",
        expected_line_substring="AuthHttp.AcceptedSchemes []",
    ),
    CompileFailCase(
        name="sess07-private-header-credential-ctor",
        project_dir="tests/compile-fail/sess07-private-header-credential-ctor",
        expected_path="tests/compile-fail/sess07-private-header-credential-ctor/src/Sess07PrivateHeaderCredentialCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`AuthHttp.HeaderCredential` is a type, not a constructor or a service",
        expected_span_text="AuthHttp.HeaderCredential",
        expected_line_substring=(
            'AuthHttp.HeaderCredential { scheme = Bearer; token = Redacted.make "forged.token" }'
        ),
    ),
    CompileFailCase(
        name="sess07-private-stateless-claims-ctor",
        project_dir="tests/compile-fail/sess07-private-stateless-claims-ctor",
        expected_path="tests/compile-fail/sess07-private-stateless-claims-ctor/src/Sess07PrivateStatelessClaimsCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="cannot find constructor `StatelessClaims`",
        expected_span_text="StatelessClaims",
        expected_line_substring='StatelessClaims { sub = "user-1"; exp }',
    ),
    CompileFailCase(
        name="sess07-private-versioned-claims-ctor",
        project_dir="tests/compile-fail/sess07-private-versioned-claims-ctor",
        expected_path="tests/compile-fail/sess07-private-versioned-claims-ctor/src/Sess07PrivateVersionedClaimsCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="cannot find constructor `VersionedClaims`",
        expected_span_text="VersionedClaims",
        expected_line_substring='VersionedClaims { sub = "user-1"; exp; ver }',
    ),
    CompileFailCase(
        name="sessc-raw-string-cookie-name",
        project_dir="tests/compile-fail/sessc-raw-string-cookie-name",
        expected_path="tests/compile-fail/sessc-raw-string-cookie-name/src/SesscRawStringCookieName.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CookieName`, found `String`",
        expected_related_substrings=(
            "`Cookie.host_only_secure` takes `CookieName` as its 1st argument",
        ),
        expected_span_text="raw_name",
        expected_line_substring="Cookie.host_only_secure raw_name BrowserSession",
    ),
    CompileFailCase(
        name="sessc-raw-record-cookie-policy",
        project_dir="tests/compile-fail/sessc-raw-record-cookie-policy",
        expected_path="tests/compile-fail/sessc-raw-record-cookie-policy/src/SesscRawRecordCookiePolicy.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CookiePolicy`, found `RawPolicy`",
        expected_related_substrings=(
            "`Cookie.extract_cookie` takes `CookiePolicy` as its 1st argument",
        ),
        expected_span_text="raw_policy",
        expected_line_substring="Cookie.extract_cookie raw_policy header",
    ),
    CompileFailCase(
        name="sessc-raw-string-cookie-credential",
        project_dir="tests/compile-fail/sessc-raw-string-cookie-credential",
        expected_path="tests/compile-fail/sessc-raw-string-cookie-credential/src/SesscRawStringCookieCredential.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CookieCredential`, found `String`",
        expected_related_substrings=(
            "`Cookie.cookie_credential_value` takes `CookieCredential` as its 1st argument",
        ),
        expected_span_text="raw_value",
        expected_line_substring="Cookie.cookie_credential_value raw_value",
    ),
    CompileFailCase(
        name="sessc-private-cookie-name-ctor",
        project_dir="tests/compile-fail/sessc-private-cookie-name-ctor",
        expected_path="tests/compile-fail/sessc-private-cookie-name-ctor/src/SesscPrivateCookieNameCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Cookie.CookieName` is a type, not a constructor or a service",
        expected_span_text="Cookie.CookieName",
        expected_line_substring='Cookie.CookieName "__Host-forged"',
    ),
    CompileFailCase(
        name="sessc-private-cookie-policy-ctor",
        project_dir="tests/compile-fail/sessc-private-cookie-policy-ctor",
        expected_path="tests/compile-fail/sessc-private-cookie-policy-ctor/src/SesscPrivateCookiePolicyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Cookie` does not export constructor `CookiePolicy`",
        expected_span_text="Cookie.CookiePolicy",
        expected_line_substring="| Cookie.CookiePolicy _ -> true",
    ),
    CompileFailCase(
        name="sessc-private-cookie-credential-ctor",
        project_dir="tests/compile-fail/sessc-private-cookie-credential-ctor",
        expected_path="tests/compile-fail/sessc-private-cookie-credential-ctor/src/SesscPrivateCookieCredentialCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Cookie.CookieCredential` is a type, not a constructor or a service",
        expected_span_text="Cookie.CookieCredential",
        expected_line_substring='Cookie.CookieCredential { name; value = Redacted.make "forged.val" }',
    ),
    CompileFailCase(
        name="sec07-raw-string-csrf-token",
        project_dir="tests/compile-fail/sec07-raw-string-csrf-token",
        expected_path="tests/compile-fail/sec07-raw-string-csrf-token/src/Sec07RawStringCsrfToken.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CsrfToken`, found `String`",
        expected_related_substrings=(
            "the 1st argument of `check_csrf` is declared as `CsrfToken` here",
        ),
        expected_span_text="raw_token",
        expected_line_substring="check_csrf raw_token",
    ),
    CompileFailCase(
        name="sec07-raw-string-trusted-origin",
        project_dir="tests/compile-fail/sec07-raw-string-trusted-origin",
        expected_path="tests/compile-fail/sec07-raw-string-trusted-origin/src/Sec07RawStringTrustedOrigin.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `TrustedOrigin`, found `String`",
        expected_span_text="raw_origin",
        expected_line_substring="Origin.with_trusted_origins [raw_origin]",
    ),
    CompileFailCase(
        name="sec07-private-csrf-token-ctor",
        project_dir="tests/compile-fail/sec07-private-csrf-token-ctor",
        expected_path="tests/compile-fail/sec07-private-csrf-token-ctor/src/Sec07PrivateCsrfTokenCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Csrf` does not export constructor `CsrfToken`",
        expected_span_text="Csrf.CsrfToken",
        expected_line_substring="| Csrf.CsrfToken _ -> true",
    ),
    CompileFailCase(
        name="sec07-private-trusted-origin-ctor",
        project_dir="tests/compile-fail/sec07-private-trusted-origin-ctor",
        expected_path="tests/compile-fail/sec07-private-trusted-origin-ctor/src/Sec07PrivateTrustedOriginCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Origin` does not export constructor `TrustedOrigin`",
        expected_span_text="Origin.TrustedOrigin",
        expected_line_substring="| Origin.TrustedOrigin _ -> true",
    ),
    CompileFailCase(
        name="http-raw-string-request-id",
        project_dir="tests/compile-fail/http-raw-string-request-id",
        expected_path="tests/compile-fail/http-raw-string-request-id/src/HttpRawStringRequestId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `RequestId`, found `String`",
        expected_related_substrings=(
            "`Problem.with_request_id` takes `RequestId` as its 1st argument",
        ),
        expected_span_text="raw_id",
        expected_line_substring='Problem.with_request_id raw_id (Problem.not_found "Not Found")',
    ),
    CompileFailCase(
        name="http-raw-string-request-id-header",
        project_dir="tests/compile-fail/http-raw-string-request-id-header",
        expected_path="tests/compile-fail/http-raw-string-request-id-header/src/HttpRawStringRequestIdHeader.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `RequestIdHeader`, found `String`",
        expected_related_substrings=(
            "`RequestId.header_name` takes `RequestIdHeader` as its 1st argument",
        ),
        expected_span_text="raw_header",
        expected_line_substring="RequestId.header_name raw_header",
    ),
    CompileFailCase(
        name="http-raw-string-problem-code",
        project_dir="tests/compile-fail/http-raw-string-problem-code",
        expected_path="tests/compile-fail/http-raw-string-problem-code/src/HttpRawStringProblemCode.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ProblemCode`, found `String`",
        expected_related_substrings=(
            "`Problem.with_code` takes `ProblemCode` as its 1st argument",
        ),
        expected_span_text="raw_code",
        expected_line_substring='Problem.with_code raw_code (Problem.conflict "Conflict")',
    ),
    CompileFailCase(
        name="http-raw-int-error-status",
        project_dir="tests/compile-fail/http-raw-int-error-status",
        expected_path="tests/compile-fail/http-raw-int-error-status/src/HttpRawIntErrorStatus.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ErrorStatus`, found `Int`",
        expected_related_substrings=(
            "`Problem.make` takes `ErrorStatus` as its 1st argument",
        ),
        expected_span_text="raw_status",
        expected_line_substring='Problem.make raw_status code "Bad"',
    ),
    CompileFailCase(
        name="http-raw-identity-public-model",
        project_dir="tests/compile-fail/http-raw-identity-public-model",
        expected_path="tests/compile-fail/http-raw-identity-public-model/src/HttpRawIdentityPublicModel.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `PublicModel PublicView`, found `Identity AuthMethod Account`",
        expected_related_substrings=(
            "the 1st argument of `render_view` is declared as `PublicModel PublicView` here",
        ),
        expected_span_text="identity",
        expected_line_substring="render_view identity",
    ),
    CompileFailCase(
        name="http-raw-redacted-public-model",
        project_dir="tests/compile-fail/http-raw-redacted-public-model",
        expected_path="tests/compile-fail/http-raw-redacted-public-model/src/HttpRawRedactedPublicModel.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `PublicModel PublicView`, found `Redacted String`",
        expected_related_substrings=(
            "the 1st argument of `render_view` is declared as `PublicModel PublicView` here",
        ),
        expected_span_text="secret",
        expected_line_substring="render_view secret",
    ),
    CompileFailCase(
        name="http-private-request-id-ctor",
        project_dir="tests/compile-fail/http-private-request-id-ctor",
        expected_path="tests/compile-fail/http-private-request-id-ctor/src/HttpPrivateRequestIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`RequestId.RequestId` is a type, not a constructor or a service",
        expected_span_text="RequestId.RequestId",
        expected_line_substring="RequestId.RequestId raw",
    ),
    CompileFailCase(
        name="http-private-request-id-header-ctor",
        project_dir="tests/compile-fail/http-private-request-id-header-ctor",
        expected_path="tests/compile-fail/http-private-request-id-header-ctor/src/HttpPrivateRequestIdHeaderCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`RequestId.RequestIdHeader` is a type, not a constructor or a service",
        expected_span_text="RequestId.RequestIdHeader",
        expected_line_substring="RequestId.RequestIdHeader raw",
    ),
    CompileFailCase(
        name="http-private-problem-code-ctor",
        project_dir="tests/compile-fail/http-private-problem-code-ctor",
        expected_path="tests/compile-fail/http-private-problem-code-ctor/src/HttpPrivateProblemCodeCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Problem.ProblemCode` is a type, not a constructor or a service",
        expected_span_text="Problem.ProblemCode",
        expected_line_substring="Problem.ProblemCode raw",
    ),
    CompileFailCase(
        name="http-private-error-status-ctor",
        project_dir="tests/compile-fail/http-private-error-status-ctor",
        expected_path="tests/compile-fail/http-private-error-status-ctor/src/HttpPrivateErrorStatusCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Problem.ErrorStatus` is a type, not a constructor or a service",
        expected_span_text="Problem.ErrorStatus",
        expected_line_substring="Problem.ErrorStatus raw",
    ),
    CompileFailCase(
        name="http-private-public-model-ctor",
        project_dir="tests/compile-fail/http-private-public-model-ctor",
        expected_path="tests/compile-fail/http-private-public-model-ctor/src/HttpPrivatePublicModelCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`SsrModel.PublicModel` is a type, not a constructor or a service",
        expected_span_text="SsrModel.PublicModel",
        expected_line_substring="SsrModel.PublicModel raw",
    ),
    CompileFailCase(
        name="http-raw-string-cache-directive",
        project_dir="tests/compile-fail/http-raw-string-cache-directive",
        expected_path="tests/compile-fail/http-raw-string-cache-directive/src/HttpRawStringCacheDirective.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CacheDirective`, found `String`",
        expected_related_substrings=(
            "`PublicRevalidate` takes `CacheDirective` as its 1st argument",
        ),
        expected_span_text="raw_directive",
        expected_line_substring="PublicRevalidate raw_directive",
    ),
    CompileFailCase(
        name="http-private-cache-directive-ctor",
        project_dir="tests/compile-fail/http-private-cache-directive-ctor",
        expected_path="tests/compile-fail/http-private-cache-directive-ctor/src/HttpPrivateCacheDirectiveCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`SsrModel.CacheDirective` is a type, not a constructor or a service",
        expected_span_text="SsrModel.CacheDirective",
        expected_line_substring="SsrModel.CacheDirective raw",
    ),
    CompileFailCase(
        name="http-raw-string-instance-uri",
        project_dir="tests/compile-fail/http-raw-string-instance-uri",
        expected_path="tests/compile-fail/http-raw-string-instance-uri/src/HttpRawStringInstanceUri.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `InstanceUri`, found `String`",
        expected_related_substrings=(
            "`Problem.with_instance` takes `InstanceUri` as its 1st argument",
        ),
        expected_span_text="raw_uri",
        expected_line_substring='Problem.with_instance raw_uri (Problem.not_found "Not Found")',
    ),
    CompileFailCase(
        name="http-private-instance-uri-ctor",
        project_dir="tests/compile-fail/http-private-instance-uri-ctor",
        expected_path="tests/compile-fail/http-private-instance-uri-ctor/src/HttpPrivateInstanceUriCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Problem.InstanceUri` is a type, not a constructor or a service",
        expected_span_text="Problem.InstanceUri",
        expected_line_substring="Problem.InstanceUri raw",
    ),
    CompileFailCase(
        name="http-missing-request-id-service",
        project_dir="tests/compile-fail/http-missing-request-id-service",
        expected_path="tests/compile-fail/http-missing-request-id-service/src/HttpMissingRequestIdService.fl",
        expected_code="FLICK-E002",
        expected_message_substring="does not allow service `CurrentRequestId`",
        expected_span_text="needs_request_id req",
        expected_line_substring="let unwrapped_app req = needs_request_id req",
    ),
    CompileFailCase(
        name="adapters-auth-raw-purge",
        project_dir="tests/compile-fail/adapters-auth",
        expected_path="tests/compile-fail/adapters-auth/src/RawPurge.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `PurgeRequest`, found `Int`",
        expected_related_substrings=("`Pg.purge_expired` takes `PurgeRequest` as its 1st argument",),
        expected_span_text="raw",
        expected_line_substring="Pg.purge_expired raw",
        target="go",
        overlay_project_dir="tests/auth-pg",
    ),
    CompileFailCase(
        name="adapters-auth-private-purge",
        project_dir="tests/compile-fail/adapters-auth",
        expected_path="tests/compile-fail/adapters-auth/src/PrivatePurge.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Pg.PurgeRequest` is a type, not a constructor or a service",
        expected_span_text="Pg.PurgeRequest",
        expected_line_substring="Pg.PurgeRequest 0.0 1001",
        target="go",
        overlay_project_dir="tests/auth-pg",
    ),
    CompileFailCase(
        name="adapters-bus-private-relay",
        project_dir="tests/compile-fail/adapters-bus",
        expected_path="tests/compile-fail/adapters-bus/src/PrivateRelay.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Pg.RelayRequest` is a type, not a constructor or a service",
        expected_span_text="Pg.RelayRequest",
        expected_line_substring="Pg.RelayRequest { subscriber; topic;",
        target="go",
        overlay_project_dir="tests/bus-pg",
    ),
    CompileFailCase(
        name="adapters-bus-raw-subscriber",
        project_dir="tests/compile-fail/adapters-bus",
        expected_path="tests/compile-fail/adapters-bus/src/RawSubscriber.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `SubscriberName`, found `String`",
        expected_span_text="raw",
        expected_line_substring="store.has_processed raw id",
        target="go",
        overlay_project_dir="tests/bus-pg",
    ),
    CompileFailCase(
        name="adapters-jobs-raw-lease",
        project_dir="tests/compile-fail/adapters-jobs",
        expected_path="tests/compile-fail/adapters-jobs/src/RawLease.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `LeaseToken`, found `BigInt`",
        expected_span_text="raw",
        expected_line_substring="store.heartbeat id raw ttl 100.0",
        target="go",
        overlay_project_dir="tests/jobs-pg",
    ),
    CompileFailCase(
        name="adapters-mail-raw-key",
        project_dir="tests/compile-fail/adapters-mail",
        expected_path="tests/compile-fail/adapters-mail/src/ResendRawKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ApiKey`, found `Redacted String`",
        expected_related_substrings=("`Http.resend` takes `ApiKey` as its 1st argument",),
        expected_span_text="secret",
        expected_line_substring="Http.resend secret timeout",
        target="go",
        overlay_project_dir="tests/mail-http",
    ),
    CompileFailCase(
        name="adapters-mail-raw-timeout",
        project_dir="tests/compile-fail/adapters-mail",
        expected_path="tests/compile-fail/adapters-mail/src/ResendRawTimeout.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Timeout`, found `Int`",
        expected_related_substrings=("`Http.resend` takes `Timeout` as its 2nd argument",),
        expected_span_text="milliseconds",
        expected_line_substring="Http.resend key milliseconds",
        target="go",
        overlay_project_dir="tests/mail-http",
    ),
    CompileFailCase(
        name="adapters-mail-private-key",
        project_dir="tests/compile-fail/adapters-mail",
        expected_path="tests/compile-fail/adapters-mail/src/ResendPrivateKey.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Http.ApiKey` is a type, not a constructor or a service",
        expected_span_text="Http.ApiKey",
        expected_line_substring="Http.ApiKey secret",
        target="go",
        overlay_project_dir="tests/mail-http",
    ),
    CompileFailCase(
        name="adapters-mail-private-timeout",
        project_dir="tests/compile-fail/adapters-mail",
        expected_path="tests/compile-fail/adapters-mail/src/ResendPrivateTimeout.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Http.Timeout` is a type, not a constructor or a service",
        expected_span_text="Http.Timeout",
        expected_line_substring="Http.Timeout 0",
        target="go",
        overlay_project_dir="tests/mail-http",
    ),
    CompileFailCase(
        name="mail1-raw-string-email-address",
        project_dir="tests/compile-fail/mail1-raw-string-email-address",
        expected_path="tests/compile-fail/mail1-raw-string-email-address/src/Mail1RawStringEmailAddress.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `EmailAddress`, found `String`",
        expected_related_substrings=(
            "`Address.mailbox` takes `EmailAddress` as its 1st argument",
        ),
        expected_span_text="raw_email",
        expected_line_substring="Address.mailbox raw_email",
    ),
    CompileFailCase(
        name="mail1-raw-string-subject",
        project_dir="tests/compile-fail/mail1-raw-string-subject",
        expected_path="tests/compile-fail/mail1-raw-string-subject/src/Mail1RawStringSubject.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Subject`, found `String`",
        expected_related_substrings=(
            "`Header.subject_text` takes `Subject` as its 1st argument",
        ),
        expected_span_text="raw_subject",
        expected_line_substring="Header.subject_text raw_subject",
    ),
    CompileFailCase(
        name="mail1-raw-string-header-name",
        project_dir="tests/compile-fail/mail1-raw-string-header-name",
        expected_path="tests/compile-fail/mail1-raw-string-header-name/src/Mail1RawStringHeaderName.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `HeaderName`, found `String`",
        expected_related_substrings=(
            "`Header.email_header` takes `HeaderName` as its 1st argument",
        ),
        expected_span_text="raw_name",
        expected_line_substring="Header.email_header raw_name val_",
    ),
    CompileFailCase(
        name="mail1-raw-record-email-message",
        project_dir="tests/compile-fail/mail1-raw-record-email-message",
        expected_path="tests/compile-fail/mail1-raw-record-email-message/src/Mail1RawRecordEmailMessage.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `EmailMessage`, found `EmailMessageSpec`",
        expected_related_substrings=(
            "this function takes `EmailMessage` as its 1st argument",
        ),
        expected_span_text="raw_spec",
        expected_line_substring="mailer.send raw_spec",
    ),
    CompileFailCase(
        name="mail1-raw-string-filename",
        project_dir="tests/compile-fail/mail1-raw-string-filename",
        expected_path="tests/compile-fail/mail1-raw-string-filename/src/Mail1RawStringFilename.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Filename`, found `String`",
        expected_related_substrings=(
            "`Attachment.attachment` takes `Filename` as its 1st argument",
        ),
        expected_span_text="raw_name",
        expected_line_substring="Attachment.attachment raw_name ct payload",
    ),
    CompileFailCase(
        name="mail1-private-email-address-ctor",
        project_dir="tests/compile-fail/mail1-private-email-address-ctor",
        expected_path="tests/compile-fail/mail1-private-email-address-ctor/src/Mail1PrivateEmailAddressCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Address` does not export constructor `EmailAddress`",
        expected_span_text="Address.EmailAddress",
        expected_line_substring="| Address.EmailAddress _ -> true",
    ),
    CompileFailCase(
        name="mail1-private-subject-ctor",
        project_dir="tests/compile-fail/mail1-private-subject-ctor",
        expected_path="tests/compile-fail/mail1-private-subject-ctor/src/Mail1PrivateSubjectCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Header.Subject` is a type, not a constructor or a service",
        expected_span_text="Header.Subject",
        expected_line_substring='Header.Subject "forged\\r\\nBcc: evil@evil.example"',
    ),
    CompileFailCase(
        name="mail1-private-header-name-ctor",
        project_dir="tests/compile-fail/mail1-private-header-name-ctor",
        expected_path="tests/compile-fail/mail1-private-header-name-ctor/src/Mail1PrivateHeaderNameCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Header` does not export constructor `HeaderName`",
        expected_span_text="Header.HeaderName",
        expected_line_substring="| Header.HeaderName _ -> true",
    ),
    CompileFailCase(
        name="mail1-private-email-message-ctor",
        project_dir="tests/compile-fail/mail1-private-email-message-ctor",
        expected_path="tests/compile-fail/mail1-private-email-message-ctor/src/Mail1PrivateEmailMessageCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Message` does not export constructor `EmailMessage`",
        expected_span_text="Message.EmailMessage",
        expected_line_substring="| Message.EmailMessage _ -> true",
    ),
    CompileFailCase(
        name="mail1-private-filename-ctor",
        project_dir="tests/compile-fail/mail1-private-filename-ctor",
        expected_path="tests/compile-fail/mail1-private-filename-ctor/src/Mail1PrivateFilenameCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Attachment.Filename` is a type, not a constructor or a service",
        expected_span_text="Attachment.Filename",
        expected_line_substring='Attachment.Filename "../etc/passwd"',
    ),
    CompileFailCase(
        name="notify1-raw-string-notification-id",
        project_dir="tests/compile-fail/notify1-raw-string-notification-id",
        expected_path="tests/compile-fail/notify1-raw-string-notification-id/src/Notify1RawStringNotificationId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `NotificationId`, found `String`",
        expected_related_substrings=(
            "`Notify.notification_id_text` takes `NotificationId` as its 1st argument",
        ),
        expected_span_text="raw_id",
        expected_line_substring="Notify.notification_id_text raw_id",
    ),
    CompileFailCase(
        name="notify1-raw-string-recipient-id",
        project_dir="tests/compile-fail/notify1-raw-string-recipient-id",
        expected_path="tests/compile-fail/notify1-raw-string-recipient-id/src/Notify1RawStringRecipientId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `RecipientId`, found `String`",
        expected_related_substrings=(
            "`Notify.recipient_id_text` takes `RecipientId` as its 1st argument",
        ),
        expected_span_text="raw_recipient",
        expected_line_substring="Notify.recipient_id_text raw_recipient",
    ),
    CompileFailCase(
        name="notify1-raw-int-local-hour",
        project_dir="tests/compile-fail/notify1-raw-int-local-hour",
        expected_path="tests/compile-fail/notify1-raw-int-local-hour/src/Notify1RawIntLocalHour.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `LocalHour`, found `Int`",
        expected_related_substrings=(
            "`Notify.quiet_window` takes `LocalHour` as its 1st argument",
        ),
        expected_span_text="raw_start",
        expected_line_substring="Notify.quiet_window raw_start end_hour",
    ),
    CompileFailCase(
        name="notify1-raw-record-quiet-window",
        project_dir="tests/compile-fail/notify1-raw-record-quiet-window",
        expected_path="tests/compile-fail/notify1-raw-record-quiet-window/src/Notify1RawRecordQuietWindow.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `QuietWindow`, found `RawWindow`",
        expected_related_substrings=(
            "`Notify.is_quiet` takes `QuietWindow` as its 1st argument",
        ),
        expected_span_text="raw_window",
        expected_line_substring="Notify.is_quiet raw_window hour",
    ),
    CompileFailCase(
        name="notify1-raw-record-delivery-plan",
        project_dir="tests/compile-fail/notify1-raw-record-delivery-plan",
        expected_path="tests/compile-fail/notify1-raw-record-delivery-plan/src/Notify1RawRecordDeliveryPlan.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `DeliveryPlan channel payload`, found `RawPlan channel payload`",
        expected_related_substrings=(
            "`Notify.dispatch_plan` takes `DeliveryPlan channel payload` as its 2nd argument",
        ),
        expected_span_text="raw_plan",
        expected_line_substring="Notify.dispatch_plan sender raw_plan",
    ),
    CompileFailCase(
        name="notify1-private-notification-id-ctor",
        project_dir="tests/compile-fail/notify1-private-notification-id-ctor",
        expected_path="tests/compile-fail/notify1-private-notification-id-ctor/src/Notify1PrivateNotificationIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Notify.NotificationId` is a type, not a constructor or a service",
        expected_span_text="Notify.NotificationId",
        expected_line_substring='Notify.NotificationId "forged"',
    ),
    CompileFailCase(
        name="notify1-private-recipient-id-ctor",
        project_dir="tests/compile-fail/notify1-private-recipient-id-ctor",
        expected_path="tests/compile-fail/notify1-private-recipient-id-ctor/src/Notify1PrivateRecipientIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Notify.RecipientId` is a type, not a constructor or a service",
        expected_span_text="Notify.RecipientId",
        expected_line_substring='Notify.RecipientId "forged"',
    ),
    CompileFailCase(
        name="notify1-private-local-hour-ctor",
        project_dir="tests/compile-fail/notify1-private-local-hour-ctor",
        expected_path="tests/compile-fail/notify1-private-local-hour-ctor/src/Notify1PrivateLocalHourCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Notify.LocalHour` is a type, not a constructor or a service",
        expected_span_text="Notify.LocalHour",
        expected_line_substring="Notify.LocalHour 99",
    ),
    CompileFailCase(
        name="notify1-private-quiet-window-ctor",
        project_dir="tests/compile-fail/notify1-private-quiet-window-ctor",
        expected_path="tests/compile-fail/notify1-private-quiet-window-ctor/src/Notify1PrivateQuietWindowCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Notify.QuietWindow` is a type, not a constructor or a service",
        expected_span_text="Notify.QuietWindow",
        expected_line_substring="Notify.QuietWindow { start_hour; end_hour }",
    ),
    CompileFailCase(
        name="notify1-private-delivery-plan-ctor",
        project_dir="tests/compile-fail/notify1-private-delivery-plan-ctor",
        expected_path="tests/compile-fail/notify1-private-delivery-plan-ctor/src/Notify1PrivateDeliveryPlanCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Notify.DeliveryPlan` is a type, not a constructor or a service",
        expected_span_text="Notify.DeliveryPlan",
        expected_line_substring="Notify.DeliveryPlan { notification; decisions = [] }",
    ),
    CompileFailCase(
        name="ws-raw-session-upgrade-grant",
        project_dir="tests/compile-fail/ws-raw-session-upgrade-grant",
        expected_path="tests/compile-fail/ws-raw-session-upgrade-grant/src/WsRawSessionUpgradeGrant.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `UpgradeGrant _`, found `String`",
        expected_related_substrings=(
            "`WsCore.grant_session` takes `UpgradeGrant _` as its 1st argument",
        ),
        expected_span_text="raw_session",
        expected_line_substring="WsCore.grant_session raw_session",
    ),
    CompileFailCase(
        name="ws-private-upgrade-grant-ctor",
        project_dir="tests/compile-fail/ws-private-upgrade-grant-ctor",
        expected_path="tests/compile-fail/ws-private-upgrade-grant-ctor/src/WsPrivateUpgradeGrantCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`WsCore.UpgradeGrant` is a type, not a constructor or a service",
        expected_span_text="WsCore.UpgradeGrant",
        expected_line_substring="WsCore.UpgradeGrant raw_session",
    ),
    CompileFailCase(
        name="ws-raw-int-channel-capacity",
        project_dir="tests/compile-fail/ws-raw-int-channel-capacity",
        expected_path="tests/compile-fail/ws-raw-int-channel-capacity/src/WsRawIntChannelCapacity.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ChannelCapacity`, found `Int`",
        expected_related_substrings=(
            "`WsCore.channel_capacity_int` takes `ChannelCapacity` as its 1st argument",
        ),
        expected_span_text="raw_cap",
        expected_line_substring="WsCore.channel_capacity_int raw_cap",
    ),
    CompileFailCase(
        name="ws-private-channel-capacity-ctor",
        project_dir="tests/compile-fail/ws-private-channel-capacity-ctor",
        expected_path="tests/compile-fail/ws-private-channel-capacity-ctor/src/WsPrivateChannelCapacityCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`WsCore.ChannelCapacity` is a type, not a constructor or a service",
        expected_span_text="WsCore.ChannelCapacity",
        expected_line_substring="WsCore.ChannelCapacity raw_cap",
    ),
    CompileFailCase(
        name="ws-raw-int-max-message-bytes",
        project_dir="tests/compile-fail/ws-raw-int-max-message-bytes",
        expected_path="tests/compile-fail/ws-raw-int-max-message-bytes/src/WsRawIntMaxMessageBytes.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `MaxMessageBytes`, found `Int`",
        expected_related_substrings=(
            "`WsCore.check_payload_size` takes `MaxMessageBytes` as its 1st argument",
        ),
        expected_span_text="raw_limit",
        expected_line_substring="WsCore.check_payload_size raw_limit 12",
    ),
    CompileFailCase(
        name="ws-private-max-message-bytes-ctor",
        project_dir="tests/compile-fail/ws-private-max-message-bytes-ctor",
        expected_path="tests/compile-fail/ws-private-max-message-bytes-ctor/src/WsPrivateMaxMessageBytesCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`WsCore.MaxMessageBytes` is a type, not a constructor or a service",
        expected_span_text="WsCore.MaxMessageBytes",
        expected_line_substring="WsCore.MaxMessageBytes raw_limit",
    ),
    CompileFailCase(
        name="conduit-raw-redacted-auth-token",
        project_dir="tests/compile-fail/conduit-raw-redacted-auth-token",
        expected_path="tests/compile-fail/conduit-raw-redacted-auth-token/src/ConduitRawRedactedAuthToken.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Option AuthToken`, found `Option (Redacted String)`",
        expected_related_substrings=(
            "`build_list_comments_request` takes `Option AuthToken` as its 3rd argument",
        ),
        expected_span_text="Some raw_secret",
        expected_line_substring=(
            'build_list_comments_request "http://localhost:8037" slug (Some raw_secret)'
        ),
    ),
    CompileFailCase(
        name="conduit-raw-string-auth-token",
        project_dir="tests/compile-fail/conduit-raw-string-auth-token",
        expected_path="tests/compile-fail/conduit-raw-string-auth-token/src/ConduitRawStringAuthToken.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Option AuthToken`, found `Option String`",
        expected_related_substrings=(
            "`build_list_comments_request` takes `Option AuthToken` as its 3rd argument",
        ),
        expected_span_text="Some raw_token",
        expected_line_substring=(
            'build_list_comments_request "http://localhost:8037" slug (Some raw_token)'
        ),
    ),
    # Conduit Server Go-target type-boundary checks (#166, #171, #179, #184, #197, #248)
    CompileFailCase(
        name="conduit-server-people-insert-registration-fields",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerPeopleInsertRegistrationFields.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Registration`, found `RegistrationFields`",
        expected_related_substrings=(
            "`People.insert` takes `Registration` as its 1st argument",
        ),
        expected_span_text="fields",
        expected_line_substring="People.insert fields password_hash",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-people-save-raw-account",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerPeopleSaveRawAccount.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Change`, found `Account`",
        expected_related_substrings=(
            "`People.save` takes `Change` as its 3rd argument",
        ),
        expected_span_text="raw_account",
        expected_line_substring="People.save hash_password current raw_account",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-people-save-change-fields",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerPeopleSaveChangeFields.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Change`, found `ChangeFields`",
        expected_related_substrings=(
            "`People.save` takes `Change` as its 3rd argument",
        ),
        expected_span_text="fields",
        expected_line_substring="People.save hash_password current fields",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-accounts-hash-login-password",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerAccountsHashLoginPassword.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `NewPassword`, found `LoginPassword`",
        expected_related_substrings=(
            "`Accounts.hash` takes `NewPassword` as its 1st argument",
        ),
        expected_span_text="password",
        expected_line_substring="Accounts.hash password",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-articles-edit-bare-id",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerArticlesEditBareId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit ",
        extra_message_substrings=(", found `BigInt`",),
        expected_related_substrings=(
            "`Articles.apply_edit` takes `Permit ",
            "as its 1st argument",
        ),
        expected_span_text="article_id",
        expected_line_substring="Articles.apply_edit article_id edit now",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-articles-edit-unpermitted-row",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerArticlesEditUnpermittedRow.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit ",
        extra_message_substrings=(", found `Row`",),
        expected_related_substrings=(
            "`Articles.apply_edit` takes `Permit ",
            "as its 1st argument",
        ),
        expected_span_text="row",
        expected_line_substring="Articles.apply_edit row edit now",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-articles-edit-comment-permit",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerArticlesEditCommentPermit.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit ",
        extra_message_substrings=(", found `Permit DeleteTarget`",),
        expected_related_substrings=(
            "`Articles.apply_edit` takes `Permit ",
            "as its 1st argument",
        ),
        expected_span_text="permit",
        expected_line_substring="Articles.apply_edit permit edit now",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-articles-edit-delete-permit",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerArticlesEditDeletePermit.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit ",
        extra_message_substrings=(", found `Permit DeleteTarget`",),
        expected_related_substrings=(
            "`Articles.apply_edit` takes `Permit ",
            "as its 1st argument",
        ),
        expected_span_text="permit",
        expected_line_substring="Articles.apply_edit permit edit now",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-articles-delete-bare-id",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerArticlesDeleteBareId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit DeleteTarget`, found `BigInt`",
        expected_related_substrings=(
            "`Articles.delete` takes `Permit DeleteTarget` as its 1st argument",
        ),
        expected_span_text="article_id",
        expected_line_substring="Articles.delete article_id",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-articles-delete-unpermitted-target",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerArticlesDeleteUnpermittedTarget.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit DeleteTarget`, found `DeleteTarget`",
        expected_related_substrings=(
            "`Articles.delete` takes `Permit DeleteTarget` as its 1st argument",
        ),
        expected_span_text="target",
        expected_line_substring="Articles.delete target",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-articles-delete-comment-permit",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerArticlesDeleteCommentPermit.fl",
        expected_code="FLICK-T003",
        expected_message_substring=(
            "expected `Void.Policy.Permit Conduit.Server.Articles.DeleteTarget`, "
            "found `Void.Policy.Permit Conduit.Server.Comments.DeleteTarget`"
        ),
        expected_span_text="permit",
        expected_line_substring="Articles.delete permit",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-comments-delete-bare-id",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerCommentsDeleteBareId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit DeleteTarget`, found `BigInt`",
        expected_related_substrings=(
            "`Comments.delete` takes `Permit DeleteTarget` as its 1st argument",
        ),
        expected_span_text="comment_id",
        expected_line_substring="Comments.delete comment_id",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-comments-delete-unpermitted-target",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerCommentsDeleteUnpermittedTarget.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit DeleteTarget`, found `DeleteTarget`",
        expected_related_substrings=(
            "`Comments.delete` takes `Permit DeleteTarget` as its 1st argument",
        ),
        expected_span_text="target",
        expected_line_substring="Comments.delete target",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-comments-delete-article-permit",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerCommentsDeleteArticlePermit.fl",
        expected_code="FLICK-T003",
        expected_message_substring=(
            "expected `Void.Policy.Permit Conduit.Server.Comments.DeleteTarget`, "
            "found `Void.Policy.Permit Conduit.Server.Articles.DeleteTarget`"
        ),
        expected_span_text="permit",
        expected_line_substring="Comments.delete permit",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-articles-create-draft-fields",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerArticlesCreateDraftFields.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Draft`, found `DraftFields`",
        expected_related_substrings=(
            "`Articles.create` takes `Draft` as its 3rd argument",
        ),
        expected_span_text="fields",
        expected_line_substring="Articles.create author slug fields now",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-articles-apply-edit-view",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerArticlesApplyEditView.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Edit`, found `EditView`",
        expected_related_substrings=(
            "`Articles.apply_edit` takes `Edit` as its 2nd argument",
        ),
        expected_span_text="Validate.view_edit parsed",
        expected_line_substring="Articles.apply_edit permit (Validate.view_edit parsed) now",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-comments-insert-raw-string",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerCommentsInsertRawString.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ValidatedCommentText`, found `String`",
        expected_related_substrings=(
            "`Comments.insert` takes `ValidatedCommentText` as its 3rd argument",
        ),
        expected_span_text='"unvalidated comment"',
        expected_line_substring='Comments.insert article author "unvalidated comment" now',
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    CompileFailCase(
        name="conduit-server-comments-insert-private-text-ctor",
        project_dir="tests/compile-fail/conduit-server-boundaries",
        expected_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerCommentsInsertPrivateTextCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring=(
            "`Validate.ValidatedCommentText` is a type, not a constructor or a service"
        ),
        expected_span_text="Validate.ValidatedCommentText",
        expected_line_substring="Validate.ValidatedCommentText raw_body",
        target="go",
        overlay_project_dir="examples/conduit/server",
    ),
    # Jobs-1 opaque boundary checks (#389)
    CompileFailCase(
        name="jobs1-raw-string-job-id",
        project_dir="tests/compile-fail/jobs1-raw-string-job-id",
        expected_path="tests/compile-fail/jobs1-raw-string-job-id/src/Jobs1RawStringJobId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `JobId`, found `String`",
        expected_related_substrings=(
            "`Jobs.job_id_text` takes `JobId` as its 1st argument",
        ),
        expected_span_text="raw_id",
        expected_line_substring="Jobs.job_id_text raw_id",
    ),
    CompileFailCase(
        name="jobs1-raw-string-queue-name",
        project_dir="tests/compile-fail/jobs1-raw-string-queue-name",
        expected_path="tests/compile-fail/jobs1-raw-string-queue-name/src/Jobs1RawStringQueueName.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `QueueName`, found `String`",
        expected_related_substrings=(
            "`Jobs.queue_name_text` takes `QueueName` as its 1st argument",
        ),
        expected_span_text="raw_queue",
        expected_line_substring="Jobs.queue_name_text raw_queue",
    ),
    CompileFailCase(
        name="jobs1-raw-string-idempotency-key",
        project_dir="tests/compile-fail/jobs1-raw-string-idempotency-key",
        expected_path="tests/compile-fail/jobs1-raw-string-idempotency-key/src/Jobs1RawStringIdempotencyKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `IdempotencyKey`, found `String`",
        expected_related_substrings=(
            "`Jobs.idempotency_key_text` takes `IdempotencyKey` as its 1st argument",
        ),
        expected_span_text="raw_key",
        expected_line_substring="Jobs.idempotency_key_text raw_key",
    ),
    CompileFailCase(
        name="jobs1-raw-string-worker-id",
        project_dir="tests/compile-fail/jobs1-raw-string-worker-id",
        expected_path="tests/compile-fail/jobs1-raw-string-worker-id/src/Jobs1RawStringWorkerId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `WorkerId`, found `String`",
        expected_related_substrings=(
            "`Jobs.worker_id_text` takes `WorkerId` as its 1st argument",
        ),
        expected_span_text="raw_worker",
        expected_line_substring="Jobs.worker_id_text raw_worker",
    ),
    CompileFailCase(
        name="adapters-raw-settlement",
        project_dir="tests/compile-fail/adapters-raw-settlement",
        expected_path="tests/compile-fail/adapters-raw-settlement/src/RawSettlement.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `LeaseToken`, found `BigInt`",
        expected_related_substrings=("this function takes `LeaseToken` as its 2nd argument",),
        expected_span_text="raw_token",
        expected_line_substring="store.settle id raw_token Completed",
        target="go",
    ),
    CompileFailCase(
        name="adapters-raw-bucket",
        project_dir="tests/compile-fail/adapters-raw-bucket",
        expected_path="tests/compile-fail/adapters-raw-bucket/src/RawBucket.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `BucketState`, found `BucketStateSnapshot`",
        expected_related_substrings=("this function takes `BucketState` as its 2nd argument",),
        expected_span_text="snapshot",
        expected_line_substring="store.put key snapshot",
        target="go",
    ),
    CompileFailCase(
        name="adapters-private-bucket",
        project_dir="tests/compile-fail/adapters-private-bucket",
        expected_path="tests/compile-fail/adapters-private-bucket/src/PrivateBucket.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Throttle.BucketState` is a type, not a constructor or a service",
        expected_span_text="Throttle.BucketState",
        expected_line_substring="Throttle.BucketState snapshot",
        target="go",
    ),
    CompileFailCase(
        name="jobs1-raw-bigint-lease-token",
        project_dir="tests/compile-fail/jobs1-raw-bigint-lease-token",
        expected_path="tests/compile-fail/jobs1-raw-bigint-lease-token/src/Jobs1RawBigIntLeaseToken.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `LeaseToken`, found `BigInt`",
        expected_related_substrings=(
            "`Jobs.next_lease_token` takes `LeaseToken` as its 1st argument",
        ),
        expected_span_text="raw_token",
        expected_line_substring="Jobs.next_lease_token raw_token",
    ),
    CompileFailCase(
        name="jobs1-raw-float-lease-ttl",
        project_dir="tests/compile-fail/jobs1-raw-float-lease-ttl",
        expected_path="tests/compile-fail/jobs1-raw-float-lease-ttl/src/Jobs1RawFloatLeaseTtl.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `LeaseTtl`, found `Float`",
        expected_related_substrings=(
            "`Jobs.lease_ttl_value` takes `LeaseTtl` as its 1st argument",
        ),
        expected_span_text="raw_ttl",
        expected_line_substring="Jobs.lease_ttl_value raw_ttl",
    ),
    CompileFailCase(
        name="jobs1-raw-int-max-jobs",
        project_dir="tests/compile-fail/jobs1-raw-int-max-jobs",
        expected_path="tests/compile-fail/jobs1-raw-int-max-jobs/src/Jobs1RawIntMaxJobs.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `MaxJobs`, found `Int`",
        expected_related_substrings=(
            "`Jobs.in_memory_job_store` takes `MaxJobs` as its 1st argument",
        ),
        expected_span_text="raw_limit",
        expected_line_substring="Jobs.in_memory_job_store raw_limit",
    ),
    CompileFailCase(
        name="jobs1-raw-record-retry-policy",
        project_dir="tests/compile-fail/jobs1-raw-record-retry-policy",
        expected_path="tests/compile-fail/jobs1-raw-record-retry-policy/src/Jobs1RawRecordRetryPolicy.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `RetryPolicy`, found `RetryPolicyConfig`",
        expected_related_substrings=(
            "`Jobs.compute_backoff_seconds` takes `RetryPolicy` as its 1st argument",
        ),
        expected_span_text="raw_cfg",
        expected_line_substring="Jobs.compute_backoff_seconds raw_cfg 1",
    ),
    CompileFailCase(
        name="jobs1-private-job-id-ctor",
        project_dir="tests/compile-fail/jobs1-private-job-id-ctor",
        expected_path="tests/compile-fail/jobs1-private-job-id-ctor/src/Jobs1PrivateJobIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Jobs.JobId` is a type, not a constructor or a service",
        expected_span_text="Jobs.JobId",
        expected_line_substring='Jobs.JobId "forged-job-id"',
    ),
    CompileFailCase(
        name="jobs1-private-queue-name-ctor",
        project_dir="tests/compile-fail/jobs1-private-queue-name-ctor",
        expected_path="tests/compile-fail/jobs1-private-queue-name-ctor/src/Jobs1PrivateQueueNameCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Jobs.QueueName` is a type, not a constructor or a service",
        expected_span_text="Jobs.QueueName",
        expected_line_substring='Jobs.QueueName "forged-queue"',
    ),
    CompileFailCase(
        name="jobs1-private-idempotency-key-ctor",
        project_dir="tests/compile-fail/jobs1-private-idempotency-key-ctor",
        expected_path="tests/compile-fail/jobs1-private-idempotency-key-ctor/src/Jobs1PrivateIdempotencyKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Jobs.IdempotencyKey` is a type, not a constructor or a service",
        expected_span_text="Jobs.IdempotencyKey",
        expected_line_substring='Jobs.IdempotencyKey "forged-key"',
    ),
    CompileFailCase(
        name="jobs1-private-worker-id-ctor",
        project_dir="tests/compile-fail/jobs1-private-worker-id-ctor",
        expected_path="tests/compile-fail/jobs1-private-worker-id-ctor/src/Jobs1PrivateWorkerIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Jobs.WorkerId` is a type, not a constructor or a service",
        expected_span_text="Jobs.WorkerId",
        expected_line_substring='Jobs.WorkerId "forged-worker"',
    ),
    CompileFailCase(
        name="jobs1-private-lease-token-ctor",
        project_dir="tests/compile-fail/jobs1-private-lease-token-ctor",
        expected_path="tests/compile-fail/jobs1-private-lease-token-ctor/src/Jobs1PrivateLeaseTokenCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Jobs.LeaseToken` is a type, not a constructor or a service",
        expected_span_text="Jobs.LeaseToken",
        expected_line_substring="Jobs.LeaseToken 0n",
    ),
    CompileFailCase(
        name="jobs1-private-lease-ttl-ctor",
        project_dir="tests/compile-fail/jobs1-private-lease-ttl-ctor",
        expected_path="tests/compile-fail/jobs1-private-lease-ttl-ctor/src/Jobs1PrivateLeaseTtlCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Jobs.LeaseTtl` is a type, not a constructor or a service",
        expected_span_text="Jobs.LeaseTtl",
        expected_line_substring="Jobs.LeaseTtl (-1.0)",
    ),
    CompileFailCase(
        name="jobs1-private-max-jobs-ctor",
        project_dir="tests/compile-fail/jobs1-private-max-jobs-ctor",
        expected_path="tests/compile-fail/jobs1-private-max-jobs-ctor/src/Jobs1PrivateMaxJobsCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Jobs.MaxJobs` is a type, not a constructor or a service",
        expected_span_text="Jobs.MaxJobs",
        expected_line_substring="Jobs.MaxJobs 0",
    ),
    CompileFailCase(
        name="jobs1-private-retry-policy-ctor",
        project_dir="tests/compile-fail/jobs1-private-retry-policy-ctor",
        expected_path="tests/compile-fail/jobs1-private-retry-policy-ctor/src/Jobs1PrivateRetryPolicyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Jobs.RetryPolicy` is a type, not a constructor or a service",
        expected_span_text="Jobs.RetryPolicy",
        expected_line_substring="Jobs.RetryPolicy {",
    ),
    # Events-1 (`packages/void-bus`) opaque boundary checks (#388)
    CompileFailCase(
        name="bus1-raw-string-event-id",
        project_dir="tests/compile-fail/bus1-raw-string-event-id",
        expected_path="tests/compile-fail/bus1-raw-string-event-id/src/Bus1RawStringEventId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `EventId`, found `String`",
        expected_related_substrings=(
            "`Bus.event_id_text` takes `EventId` as its 1st argument",
        ),
        expected_span_text="raw_id",
        expected_line_substring="Bus.event_id_text raw_id",
    ),
    CompileFailCase(
        name="bus1-raw-string-partition-key",
        project_dir="tests/compile-fail/bus1-raw-string-partition-key",
        expected_path="tests/compile-fail/bus1-raw-string-partition-key/src/Bus1RawStringPartitionKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `PartitionKey`, found `String`",
        expected_related_substrings=(
            "`Bus.partition_key_text` takes `PartitionKey` as its 1st argument",
        ),
        expected_span_text="raw_key",
        expected_line_substring="Bus.partition_key_text raw_key",
    ),
    CompileFailCase(
        name="bus1-raw-record-retry-policy",
        project_dir="tests/compile-fail/bus1-raw-record-retry-policy",
        expected_path="tests/compile-fail/bus1-raw-record-retry-policy/src/Bus1RawRecordRetryPolicy.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `RetryPolicy`, found `RetryPolicyConfig`",
        expected_related_substrings=(
            "`Bus.retry_max_attempts` takes `RetryPolicy` as its 1st argument",
        ),
        expected_span_text="raw_cfg",
        expected_line_substring="Bus.retry_max_attempts raw_cfg",
    ),
    CompileFailCase(
        name="bus1-raw-int-max-entries",
        project_dir="tests/compile-fail/bus1-raw-int-max-entries",
        expected_path="tests/compile-fail/bus1-raw-int-max-entries/src/Bus1RawIntMaxEntries.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `MaxEntries`, found `Int`",
        expected_related_substrings=(
            "`Outbox.in_memory_outbox_store` takes `MaxEntries` as its 1st argument",
        ),
        expected_span_text="raw_limit",
        expected_line_substring="Outbox.in_memory_outbox_store raw_limit",
    ),
    CompileFailCase(
        name="bus1-raw-bigint-outbox-seq",
        project_dir="tests/compile-fail/bus1-raw-bigint-outbox-seq",
        expected_path="tests/compile-fail/bus1-raw-bigint-outbox-seq/src/Bus1RawBigIntOutboxSeq.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `OutboxSeq`, found `BigInt`",
        expected_related_substrings=(
            "`Bus.next_outbox_seq` takes `OutboxSeq` as its 1st argument",
        ),
        expected_span_text="raw_seq",
        expected_line_substring="Bus.next_outbox_seq raw_seq",
    ),
    CompileFailCase(
        name="bus1-private-event-id-ctor",
        project_dir="tests/compile-fail/bus1-private-event-id-ctor",
        expected_path="tests/compile-fail/bus1-private-event-id-ctor/src/Bus1PrivateEventIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Bus.EventId` is a type, not a constructor or a service",
        expected_span_text="Bus.EventId",
        expected_line_substring='Bus.EventId "forged-evt"',
    ),
    CompileFailCase(
        name="bus1-private-partition-key-ctor",
        project_dir="tests/compile-fail/bus1-private-partition-key-ctor",
        expected_path="tests/compile-fail/bus1-private-partition-key-ctor/src/Bus1PrivatePartitionKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Bus.PartitionKey` is a type, not a constructor or a service",
        expected_span_text="Bus.PartitionKey",
        expected_line_substring='Bus.PartitionKey "forged-partition"',
    ),
    CompileFailCase(
        name="bus1-private-retry-policy-ctor",
        project_dir="tests/compile-fail/bus1-private-retry-policy-ctor",
        expected_path="tests/compile-fail/bus1-private-retry-policy-ctor/src/Bus1PrivateRetryPolicyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Bus.RetryPolicy` is a type, not a constructor or a service",
        expected_span_text="Bus.RetryPolicy",
        expected_line_substring="Bus.RetryPolicy {",
    ),
    CompileFailCase(
        name="bus1-private-max-entries-ctor",
        project_dir="tests/compile-fail/bus1-private-max-entries-ctor",
        expected_path="tests/compile-fail/bus1-private-max-entries-ctor/src/Bus1PrivateMaxEntriesCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Bus.MaxEntries` is a type, not a constructor or a service",
        expected_span_text="Bus.MaxEntries",
        expected_line_substring="Bus.MaxEntries 0",
    ),
    CompileFailCase(
        name="bus1-private-outbox-seq-ctor",
        project_dir="tests/compile-fail/bus1-private-outbox-seq-ctor",
        expected_path="tests/compile-fail/bus1-private-outbox-seq-ctor/src/Bus1PrivateOutboxSeqCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Bus.OutboxSeq` is a type, not a constructor or a service",
        expected_span_text="Bus.OutboxSeq",
        expected_line_substring="Bus.OutboxSeq 0n",
    ),
    CompileFailCase(
        name="bus1-raw-record-planned-transition",
        project_dir="tests/compile-fail/bus1-raw-record-planned-transition",
        expected_path="tests/compile-fail/bus1-raw-record-planned-transition/src/Bus1RawRecordPlannedTransition.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `PlannedTransition`, found `ForgedPlan`",
        expected_related_substrings=(
            "`Bus.planned_next_status` takes `PlannedTransition` as its 1st argument",
        ),
        expected_span_text="raw_plan",
        expected_line_substring="Bus.planned_next_status raw_plan",
    ),
    CompileFailCase(
        name="bus1-private-planned-transition-ctor",
        project_dir="tests/compile-fail/bus1-private-planned-transition-ctor",
        expected_path="tests/compile-fail/bus1-private-planned-transition-ctor/src/Bus1PrivatePlannedTransitionCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Bus.PlannedTransition` is a type, not a constructor or a service",
        expected_span_text="Bus.PlannedTransition",
        expected_line_substring="Bus.PlannedTransition {",
    ),
    CompileFailCase(
        name="bus1-delivery-plan-as-reconcile-plan",
        project_dir="tests/compile-fail/bus1-delivery-plan-as-reconcile-plan",
        expected_path="tests/compile-fail/bus1-delivery-plan-as-reconcile-plan/src/Bus1DeliveryPlanAsReconcilePlan.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ReconcilePlan`, found `PlannedTransition`",
        expected_related_substrings=(
            "this function takes `ReconcilePlan` as its 1st argument",
        ),
        expected_span_text="delivery_plan",
        expected_line_substring="store.reconcile_ack delivery_plan",
    ),
    CompileFailCase(
        name="bus1-raw-record-reconcile-plan",
        project_dir="tests/compile-fail/bus1-raw-record-reconcile-plan",
        expected_path="tests/compile-fail/bus1-raw-record-reconcile-plan/src/Bus1RawRecordReconcilePlan.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ReconcilePlan`, found `ForgedReconcilePlan`",
        expected_related_substrings=(
            "`Bus.reconcile_next_status` takes `ReconcilePlan` as its 1st argument",
        ),
        expected_span_text="raw_plan",
        expected_line_substring="Bus.reconcile_next_status raw_plan",
    ),
    CompileFailCase(
        name="bus1-private-reconcile-plan-ctor",
        project_dir="tests/compile-fail/bus1-private-reconcile-plan-ctor",
        expected_path="tests/compile-fail/bus1-private-reconcile-plan-ctor/src/Bus1PrivateReconcilePlanCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Bus.ReconcilePlan` is a type, not a constructor or a service",
        expected_span_text="Bus.ReconcilePlan",
        expected_line_substring="Bus.ReconcilePlan {",
    ),
    # Observability (`packages/void-obs`, `packages/void-obs-http`) cardinality & service boundaries (#405)
    CompileFailCase(
        name="obs-raw-string-label",
        project_dir="tests/compile-fail/obs-raw-string-label",
        expected_path="tests/compile-fail/obs-raw-string-label/src/ObsRawStringLabel.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `BoundLabel`, found `String`",
        expected_span_text="raw_label",
        expected_line_substring="let reject_raw_string_label raw_label = Labels.label_set [raw_label]",
    ),
    CompileFailCase(
        name="obs-redacted-label",
        project_dir="tests/compile-fail/obs-redacted-label",
        expected_path="tests/compile-fail/obs-redacted-label/src/ObsRedactedLabel.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `BoundLabel`, found `Redacted String`",
        expected_span_text="secret",
        expected_line_substring="let reject_redacted_label secret = Labels.label_set [secret]",
    ),
    CompileFailCase(
        name="obs-raw-string-route",
        project_dir="tests/compile-fail/obs-raw-string-route",
        expected_path="tests/compile-fail/obs-raw-string-route/src/ObsRawStringRoute.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `RouteTemplate`, found `String`",
        expected_related_substrings=(
            "`Route.route_template_text` takes `RouteTemplate` as its 1st argument",
        ),
        expected_span_text="raw_route",
        expected_line_substring="let reject_raw_string_route raw_route = Route.route_template_text raw_route",
    ),
    CompileFailCase(
        name="obs-private-metric-name-ctor",
        project_dir="tests/compile-fail/obs-private-metric-name-ctor",
        expected_path="tests/compile-fail/obs-private-metric-name-ctor/src/ObsPrivateMetricNameCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Labels.MetricName` is a type, not a constructor or a service",
        expected_span_text="Labels.MetricName",
        expected_line_substring="let forge_metric_name raw = Labels.MetricName raw",
    ),
    CompileFailCase(
        name="obs-private-label-key-ctor",
        project_dir="tests/compile-fail/obs-private-label-key-ctor",
        expected_path="tests/compile-fail/obs-private-label-key-ctor/src/ObsPrivateLabelKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Labels.LabelKey` is a type, not a constructor or a service",
        expected_span_text="Labels.LabelKey",
        expected_line_substring="let forge_label_key raw = Labels.LabelKey raw",
    ),
    CompileFailCase(
        name="obs-private-bound-label-ctor",
        project_dir="tests/compile-fail/obs-private-bound-label-ctor",
        expected_path="tests/compile-fail/obs-private-bound-label-ctor/src/ObsPrivateBoundLabelCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Labels.BoundLabel` is a type, not a constructor or a service",
        expected_span_text="Labels.BoundLabel",
        expected_line_substring="let forge_bound_label key value = Labels.BoundLabel { key; value }",
    ),
    CompileFailCase(
        name="obs-private-max-series-ctor",
        project_dir="tests/compile-fail/obs-private-max-series-ctor",
        expected_path="tests/compile-fail/obs-private-max-series-ctor/src/ObsPrivateMaxSeriesCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Metrics.MaxSeries` is a type, not a constructor or a service",
        expected_span_text="Metrics.MaxSeries",
        expected_line_substring="let forge_max_series raw = Metrics.MaxSeries raw",
    ),
    CompileFailCase(
        name="obs-private-elapsed-ctor",
        project_dir="tests/compile-fail/obs-private-elapsed-ctor",
        expected_path="tests/compile-fail/obs-private-elapsed-ctor/src/ObsPrivateElapsedCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Timing.ElapsedNanos` is a type, not a constructor or a service",
        expected_span_text="Timing.ElapsedNanos",
        expected_line_substring="let forge_elapsed raw = Timing.ElapsedNanos raw",
    ),
    CompileFailCase(
        name="obs-private-route-template-ctor",
        project_dir="tests/compile-fail/obs-private-route-template-ctor",
        expected_path="tests/compile-fail/obs-private-route-template-ctor/src/ObsPrivateRouteTemplateCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Route.RouteTemplate` is a type, not a constructor or a service",
        expected_span_text="Route.RouteTemplate",
        expected_line_substring="let forge_route_template raw = Route.RouteTemplate raw",
    ),
    CompileFailCase(
        name="obs-http-missing-metrics-service",
        project_dir="tests/compile-fail/obs-http-missing-metrics-service",
        expected_path="tests/compile-fail/obs-http-missing-metrics-service/src/ObsHttpMissingMetricsService.fl",
        expected_code="FLICK-E002",
        expected_message_substring="the signature of `unprovided_app` does not allow service `Metrics`, which its body needs",
        expected_span_text="wrapped req",
        expected_line_substring="wrapped req",
        target="go",
    ),
    CompileFailCase(
        name="obs-http-reject-request-id",
        project_dir="tests/compile-fail/obs-http-reject-request-id",
        expected_path="tests/compile-fail/obs-http-reject-request-id/src/ObsHttpRejectRequestId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `BoundLabel`, found `RequestId`",
        expected_span_text="rid",
        expected_line_substring="let reject_request_id_label rid = Labels.label_set [rid]",
    ),
    # Scenario runner (`packages/void-scenario`) opaque & credential boundaries (#406)
    CompileFailCase(
        name="scenario-private-actor-id-ctor",
        project_dir="tests/compile-fail/scenario-private-actor-id-ctor",
        expected_path="tests/compile-fail/scenario-private-actor-id-ctor/src/ScenarioPrivateActorIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Types.ActorId` is a type, not a constructor or a service",
        expected_span_text="Types.ActorId",
        expected_line_substring="let forge_actor_id raw = Types.ActorId raw",
    ),
    CompileFailCase(
        name="scenario-private-step-name-ctor",
        project_dir="tests/compile-fail/scenario-private-step-name-ctor",
        expected_path="tests/compile-fail/scenario-private-step-name-ctor/src/ScenarioPrivateStepNameCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Types.StepName` is a type, not a constructor or a service",
        expected_span_text="Types.StepName",
        expected_line_substring="let forge_step_name raw = Types.StepName raw",
    ),
    CompileFailCase(
        name="scenario-private-base-url-ctor",
        project_dir="tests/compile-fail/scenario-private-base-url-ctor",
        expected_path="tests/compile-fail/scenario-private-base-url-ctor/src/ScenarioPrivateBaseUrlCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Types.BaseUrl` is a type, not a constructor or a service",
        expected_span_text="Types.BaseUrl",
        expected_line_substring="let forge_base_url raw = Types.BaseUrl raw",
    ),
    CompileFailCase(
        name="scenario-raw-string-actor-id",
        project_dir="tests/compile-fail/scenario-raw-string-actor-id",
        expected_path="tests/compile-fail/scenario-raw-string-actor-id/src/ScenarioRawStringActorId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ActorId`, found `String`",
        expected_related_substrings=(
            "`Actor.guest` takes `ActorId` as its 1st argument",
        ),
        expected_span_text="raw_id",
        expected_line_substring="let reject_raw_actor_id raw_id = Actor.guest raw_id",
    ),
    CompileFailCase(
        name="scenario-raw-string-step-name",
        project_dir="tests/compile-fail/scenario-raw-string-step-name",
        expected_path="tests/compile-fail/scenario-raw-string-step-name/src/ScenarioRawStringStepName.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `StepName`, found `String`",
        expected_related_substrings=(
            "`Scenario.step` takes `StepName` as its 2nd argument",
        ),
        expected_span_text="raw_step",
        expected_line_substring="let reject_raw_step_name sc raw_step actor = Scenario.step sc raw_step actor",
    ),
    CompileFailCase(
        name="scenario-raw-string-base-url",
        project_dir="tests/compile-fail/scenario-raw-string-base-url",
        expected_path="tests/compile-fail/scenario-raw-string-base-url/src/ScenarioRawStringBaseUrl.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `BaseUrl`, found `String`",
        expected_related_substrings=(
            "`Types.join_base_url` takes `BaseUrl` as its 1st argument",
        ),
        expected_span_text="raw_url",
        expected_line_substring='let reject_raw_base_url raw_url = Types.join_base_url raw_url "/health"',
    ),
    CompileFailCase(
        name="scenario-raw-string-bearer",
        project_dir="tests/compile-fail/scenario-raw-string-bearer",
        expected_path="tests/compile-fail/scenario-raw-string-bearer/src/ScenarioRawStringBearer.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Redacted String`, found `String`",
        expected_related_substrings=(
            "`Actor.with_bearer` takes `Redacted String` as its 2nd argument",
        ),
        expected_span_text="raw_token",
        expected_line_substring="let reject_raw_bearer actor_id raw_token = Actor.with_bearer actor_id raw_token",
    ),
    # Only a successfully built, origin-relative URL can reach the renderer (#418).
    CompileFailCase(
        name="cli-raw-operation-id",
        project_dir="tests/compile-fail/cli-raw-operation-id",
        expected_path="tests/compile-fail/cli-raw-operation-id/src/CliRawOperationId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `OperationId`, found `String`",
        expected_span_text="raw",
        expected_line_substring="Routes.url catalog raw [] []",
    ),
    CompileFailCase(
        name="cli-raw-url",
        project_dir="tests/compile-fail/cli-raw-url",
        expected_path="tests/compile-fail/cli-raw-url/src/CliRawUrl.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `RelativeUrl`, found `String`",
        expected_span_text='"//other.example"',
        expected_line_substring='Routes.url_to_string "//other.example"',
    ),
    CompileFailCase(
        name="cli-private-url-ctor",
        project_dir="tests/compile-fail/cli-private-url-ctor",
        expected_path="tests/compile-fail/cli-private-url-ctor/src/CliPrivateUrlCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Routes.RelativeUrl` is a type, not a constructor or a service",
        expected_span_text="Routes.RelativeUrl",
        expected_line_substring='Routes.RelativeUrl "//other.example"',
    ),
    # Only an approved mount snapshot can be rendered (#419).
    CompileFailCase(
        name="dash-raw-snapshot",
        project_dir="tests/compile-fail/dash-raw-snapshot",
        expected_path="tests/compile-fail/dash-raw-snapshot/src/DashRawSnapshot.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Snapshot`, found `String`",
        expected_span_text="raw",
        expected_line_substring="Dash.render raw",
    ),
    CompileFailCase(
        name="dash-private-snapshot-ctor",
        project_dir="tests/compile-fail/dash-private-snapshot-ctor",
        expected_path="tests/compile-fail/dash-private-snapshot-ctor/src/DashPrivateSnapshotCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Dash.Snapshot` is a type, not a constructor or a service",
        expected_span_text="Dash.Snapshot",
        expected_line_substring="Dash.Snapshot []",
    ),
    # Scenario replay: only a scoped start can claim a ready notification (#420).
    CompileFailCase(
        name="dev-raw-start",
        project_dir="tests/compile-fail/dev-raw-start",
        expected_path="tests/compile-fail/dev-raw-start/src/DevRawStart.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Start`, found `BigInt`",
        expected_related_substrings=("`Dev.ready` takes `Start` as its 1st argument",),
        expected_span_text="raw",
        expected_line_substring="Dev.ready raw transport",
    ),
    CompileFailCase(
        name="dev-private-start-ctor",
        project_dir="tests/compile-fail/dev-private-start-ctor",
        expected_path="tests/compile-fail/dev-private-start-ctor/src/DevPrivateStartCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Dev.Start` is a type, not a constructor or a service",
        expected_span_text="Dev.Start",
        expected_line_substring="Dev.Start replay generation",
    ),
    # Core, REST, and OpenAPI boundaries (#402, #403, #404)
    CompileFailCase(
        name="core-slot-tag-mismatch",
        project_dir="tests/compile-fail/core-slot-tag-mismatch",
        expected_path="tests/compile-fail/core-slot-tag-mismatch/src/CoreSlotTagMismatch.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Contribution TagB String`, found `Contribution TagA String`",
        expected_span_text="foreign_contrib",
        expected_line_substring="let reject_wrong_tag target_slot foreign_contrib = Core.resolve target_slot [foreign_contrib]",
    ),
    CompileFailCase(
        name="core-raw-slot-id",
        project_dir="tests/compile-fail/core-raw-slot-id",
        expected_path="tests/compile-fail/core-raw-slot-id/src/CoreRawSlotId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `SlotId`, found `String`",
        expected_related_substrings=(
            "`Core.slot` takes `SlotId` as its 1st argument",
        ),
        expected_span_text="raw_id",
        expected_line_substring="let reject_raw_slot_id raw_id stages = Core.slot raw_id stages",
    ),
    CompileFailCase(
        name="core-raw-stage-id",
        project_dir="tests/compile-fail/core-raw-stage-id",
        expected_path="tests/compile-fail/core-raw-stage-id/src/CoreRawStageId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `StageId`, found `String`",
        expected_related_substrings=(
            "`Core.stage_items` takes `StageId` as its 1st argument",
        ),
        expected_span_text="raw_stage",
        expected_line_substring="let reject_raw_stage_id raw_stage resolved = Core.stage_items raw_stage resolved",
    ),
    CompileFailCase(
        name="core-raw-contribution-id",
        project_dir="tests/compile-fail/core-raw-contribution-id",
        expected_path="tests/compile-fail/core-raw-contribution-id/src/CoreRawContributionId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ContributionId`, found `String`",
        expected_related_substrings=(
            "`Core.Before` takes `ContributionId` as its 1st argument",
        ),
        expected_span_text="raw_id",
        expected_line_substring="let reject_raw_contribution_id raw_id = Core.Before raw_id",
    ),
    CompileFailCase(
        name="core-private-slot-ctor",
        project_dir="tests/compile-fail/core-private-slot-ctor",
        expected_path="tests/compile-fail/core-private-slot-ctor/src/CorePrivateSlotCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Core.Slot` is a type, not a constructor or a service",
        expected_span_text="Core.Slot",
        expected_line_substring="let forge_slot id stages = Core.Slot { id; stages }",
    ),
    CompileFailCase(
        name="core-private-contribution-ctor",
        project_dir="tests/compile-fail/core-private-contribution-ctor",
        expected_path="tests/compile-fail/core-private-contribution-ctor/src/CorePrivateContributionCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Core` does not export constructor `Contribution`",
        expected_span_text="Core.Contribution",
        expected_line_substring="| Core.Contribution _ -> true",
    ),
    CompileFailCase(
        name="core-private-resolved-ctor",
        project_dir="tests/compile-fail/core-private-resolved-ctor",
        expected_path="tests/compile-fail/core-private-resolved-ctor/src/CorePrivateResolvedCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Core.Resolved` is a type, not a constructor or a service",
        expected_span_text="Core.Resolved",
        expected_line_substring="let forge_resolved slot_id = Core.Resolved { slot_id; entries = [] }",
    ),
    CompileFailCase(
        name="rest-nocontent-with-body",
        project_dir="tests/compile-fail/rest-nocontent-with-body",
        expected_path="tests/compile-fail/rest-nocontent-with-body/src/RestNocontentWithBody.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `{ body : Unit; headers : List ResponseHeader }`, found `{ body : String; headers : List ResponseHeader }`",
        expected_related_substrings=(
            "`Operation.encode_success` takes `{ body : Unit; headers : List ResponseHeader }` as its 2nd argument",
        ),
        expected_span_text='Operation.reply "unexpected body" []',
        expected_line_substring='Operation.encode_success NoContentSuccess (Operation.reply "unexpected body" [])',
    ),
    CompileFailCase(
        name="rest-raw-path-template",
        project_dir="tests/compile-fail/rest-raw-path-template",
        expected_path="tests/compile-fail/rest-raw-path-template/src/RestRawPathTemplate.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `PathTemplate`, found `String`",
        expected_related_substrings=(
            "`Operation.declare` takes `PathTemplate` as its 2nd argument",
        ),
        expected_span_text='"/articles/:slug"',
        expected_line_substring='Operation.declare Get "/articles/:slug" Operation.Open',
    ),
    CompileFailCase(
        name="rest-private-spec-ctor",
        project_dir="tests/compile-fail/rest-private-spec-ctor",
        expected_path="tests/compile-fail/rest-private-spec-ctor/src/RestPrivateSpecCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Op.OperationSpec` is a type, not a constructor or a service",
        expected_span_text="Op.OperationSpec",
        expected_line_substring="let reject metadata = Op.OperationSpec metadata",
    ),
    CompileFailCase(
        name="rest-private-declaration-ctor",
        project_dir="tests/compile-fail/rest-private-declaration-ctor",
        expected_path="tests/compile-fail/rest-private-declaration-ctor/src/RestPrivateDeclarationCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Op.Declaration` is a type, not a constructor or a service",
        expected_span_text="Op.Declaration",
        expected_line_substring="Op.Declaration { request = Op.NoBody; success = Op.NoContentSuccess; metadata }",
    ),
    CompileFailCase(
        name="rest-private-bound-ctor",
        project_dir="tests/compile-fail/rest-private-bound-ctor",
        expected_path="tests/compile-fail/rest-private-bound-ctor/src/RestPrivateBoundCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Op.Bound` is a type, not a constructor or a service",
        expected_span_text="Op.Bound",
        expected_line_substring="Op.Bound { metadata; request = Op.NoBody; success = Op.NoContentSuccess; run = Op.ok }",
    ),
    CompileFailCase(
        name="rest-raw-spec",
        project_dir="tests/compile-fail/rest-raw-spec",
        expected_path="tests/compile-fail/rest-raw-spec/src/RestRawSpec.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `SealedSpec { access : AccessMode; declared_errors : List",
        extra_message_substrings=("`, found `{ access : AccessMode; declared_errors : List", "success_status : Int; unknown_query_policy : UnknownFieldPolicy"),
        expected_related_substrings=("`Publish.publish` takes `SealedSpec { access : AccessMode;", "as its 1st argument"),
        expected_span_text="forged",
        expected_line_substring="Publish.publish forged options",
    ),
    CompileFailCase(
        name="rest-wrong-response",
        project_dir="tests/compile-fail/rest-wrong-response",
        expected_path="tests/compile-fail/rest-wrong-response/src/RestWrongResponse.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `_ ->{_; _} Result Problem { body : String; headers : List ResponseHeader }`, found `_ -> Result Problem { body : Int; headers : List ResponseHeader }`",
        expected_related_substrings=("`Op.bind_public` takes `_ ->{_; _} Result Problem { body : String; headers : List ResponseHeader }` as its 2nd argument",),
        expected_span_text="wrong",
        expected_line_substring="Op.bind_public declaration wrong",
    ),
    CompileFailCase(
        name="rest-wrong-payload",
        project_dir="tests/compile-fail/rest-wrong-payload",
        expected_path="tests/compile-fail/rest-wrong-payload/src/RestWrongPayload.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Bound {Async, CurrentRequestId} none (Codec none none Json String) { path_params : List (ParamName, String); payload : String; query : ParsedQuery; request : ServerRequest } _`, found `Bound {Async, CurrentRequestId} none (PureCodec Json String) (RouteInput Int) Unit`",
        expected_related_substrings=("`Server.mount_json` takes `Bound {Async, CurrentRequestId}",),
        expected_span_text="action",
        expected_line_substring="Server.mount_json action",
        target="go",
    ),
    CompileFailCase(
        name="rest-wrong-access",
        project_dir="tests/compile-fail/rest-wrong-access",
        expected_path="tests/compile-fail/rest-wrong-access/src/RestWrongAccess.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Declaration Unit String PublicMode`, found `Declaration Unit String PolicyMode`",
        expected_related_substrings=("`Op.bind_public` takes `Declaration Unit String PublicMode` as its 1st argument",),
        expected_span_text="protected",
        expected_line_substring="Op.bind_public protected Op.ok",
    ),
    CompileFailCase(
        name="rest-wrong-scoped-policy",
        project_dir="tests/compile-fail/rest-wrong-scoped-policy",
        expected_path="tests/compile-fail/rest-wrong-scoped-policy/src/RestWrongScopedPolicy.fl",
        expected_code="FLICK-T003",
        expected_message_substring="load : Identity Unit Int -> String ->{_; _} ScopedLookup Int",
        extra_message_substrings=("found `PolicyOperation none none Unit Int Int String String String`",),
        expected_related_substrings=("`Op.bind_scoped_policy` takes `{ execute : Identity Unit Int -> Permit Int",),
        expected_span_text="unscoped",
        expected_line_substring="Op.bind_scoped_policy declaration resolve unscoped",
    ),
    CompileFailCase(
        name="rest-raw-resource-to-permit-op",
        project_dir="tests/compile-fail/rest-raw-resource-to-permit-op",
        expected_path="tests/compile-fail/rest-raw-resource-to-permit-op/src/RestRawResourceToPermitOp.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit Article`, found `Article`",
        expected_related_substrings=(
            "the 2nd argument of `delete_article` is declared as `Permit Article` here",
        ),
        expected_span_text="article",
        expected_line_substring="let reject_raw_resource id article = delete_article id article ()",
    ),
    CompileFailCase(
        name="rest-private-path-ctor",
        project_dir="tests/compile-fail/rest-private-path-ctor",
        expected_path="tests/compile-fail/rest-private-path-ctor/src/RestPrivatePathCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Path.PathTemplate` is a type, not a constructor or a service",
        expected_span_text="Path.PathTemplate",
        expected_line_substring="let forge_path_template () = Path.PathTemplate []",
    ),
    CompileFailCase(
        name="rest-private-param-ctor",
        project_dir="tests/compile-fail/rest-private-param-ctor",
        expected_path="tests/compile-fail/rest-private-param-ctor/src/RestPrivateParamCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Path.ParamName` is a type, not a constructor or a service",
        expected_span_text="Path.ParamName",
        expected_line_substring="let forge_param_name raw = Path.ParamName raw",
    ),
    CompileFailCase(
        name="rest-private-header-ctor",
        project_dir="tests/compile-fail/rest-private-header-ctor",
        expected_path="tests/compile-fail/rest-private-header-ctor/src/RestPrivateHeaderCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Operation.ResponseHeader` is a type, not a constructor or a service",
        expected_span_text="Operation.ResponseHeader",
        expected_line_substring="let forge_response_header name value = Operation.ResponseHeader { name; value }",
    ),
    CompileFailCase(
        name="openapi-unpublished-operation",
        project_dir="tests/compile-fail/openapi-unpublished-operation",
        expected_path="tests/compile-fail/openapi-unpublished-operation/src/OpenApiUnpublishedOperation.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Publication`, found `OperationSpec`",
        expected_span_text="spec",
        expected_line_substring="Export.export_document sample_config Publish.public_set [spec]",
    ),
    CompileFailCase(
        name="openapi-raw-set-name",
        project_dir="tests/compile-fail/openapi-raw-set-name",
        expected_path="tests/compile-fail/openapi-raw-set-name/src/OpenApiRawSetName.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `PublicationSet`, found `String`",
        expected_related_substrings=(
            "`Export.export_document` takes `PublicationSet` as its 2nd argument",
        ),
        expected_span_text='"public"',
        expected_line_substring='let reject_raw_set_name () = Export.export_document sample_config "public" []',
    ),
    CompileFailCase(
        name="openapi-raw-opid",
        project_dir="tests/compile-fail/openapi-raw-opid",
        expected_path="tests/compile-fail/openapi-raw-opid/src/OpenApiRawOpId.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `OperationId`, found `String`",
        expected_related_substrings=(
            "`Publish.operation_id_to_string` takes `OperationId` as its 1st argument",
        ),
        expected_span_text='"articles.list"',
        expected_line_substring='let reject_raw_opid () = Publish.operation_id_to_string "articles.list"',
    ),
    CompileFailCase(
        name="openapi-private-publication-ctor",
        project_dir="tests/compile-fail/openapi-private-publication-ctor",
        expected_path="tests/compile-fail/openapi-private-publication-ctor/src/OpenApiPrivatePublicationCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Publish.Publication` is a type, not a constructor or a service",
        expected_span_text="Publish.Publication",
        expected_line_substring="Publish.Publication {",
    ),
    CompileFailCase(
        name="openapi-private-set-ctor",
        project_dir="tests/compile-fail/openapi-private-set-ctor",
        expected_path="tests/compile-fail/openapi-private-set-ctor/src/OpenApiPrivateSetCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Publish.PublicationSet` is a type, not a constructor or a service",
        expected_span_text="Publish.PublicationSet",
        expected_line_substring='let forge_set () = Publish.PublicationSet "forged"',
    ),
    CompileFailCase(
        name="openapi-private-opid-ctor",
        project_dir="tests/compile-fail/openapi-private-opid-ctor",
        expected_path="tests/compile-fail/openapi-private-opid-ctor/src/OpenApiPrivateOpIdCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Publish.OperationId` is a type, not a constructor or a service",
        expected_span_text="Publish.OperationId",
        expected_line_substring='let forge_opid () = Publish.OperationId "forged"',
    ),
    CompileFailCase(
        name="openapi-private-snapshot-ctor",
        project_dir="tests/compile-fail/openapi-private-snapshot-ctor",
        expected_path="tests/compile-fail/openapi-private-snapshot-ctor/src/OpenApiPrivateSnapshotCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Compat.ContractSnapshot` is a type, not a constructor or a service",
        expected_span_text="Compat.ContractSnapshot",
        expected_line_substring="let forge_snapshot () = Compat.ContractSnapshot { set = Publish.public_set; operations = [] }",
    ),
    CompileFailCase(
        name="openapi-raw-json-number",
        project_dir="tests/compile-fail/openapi-raw-json-number",
        expected_path="tests/compile-fail/openapi-raw-json-number/src/OpenApiRawJsonNumber.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `JsonNumber`, found `String`",
        expected_related_substrings=(
            "`JNumber` takes `JsonNumber` as its 1st argument",
        ),
        expected_span_text='"not-a-number"',
        expected_line_substring='let reject_raw_json_number () = JNumber "not-a-number"',
    ),
    CompileFailCase(
        name="openapi-private-json-number-ctor",
        project_dir="tests/compile-fail/openapi-private-json-number-ctor",
        expected_path="tests/compile-fail/openapi-private-json-number-ctor/src/OpenApiPrivateJsonNumberCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`JsonDoc.JsonNumber` is a type, not a constructor or a service",
        expected_span_text="JsonDoc.JsonNumber",
        expected_line_substring='let forge_json_number () = JsonDoc.JsonNumber "not-a-number"',
    ),
    # Localization (`packages/void-i18n`) opaque & type-safe translation boundaries (#411)
    CompileFailCase(
        name="i18n-raw-string-locale",
        project_dir="tests/compile-fail/i18n-raw-string-locale",
        expected_path="tests/compile-fail/i18n-raw-string-locale/src/I18nRawStringLocale.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Locale`, found `String`",
        expected_related_substrings=(
            "`Locale.locale_tag` takes `Locale` as its 1st argument",
        ),
        expected_span_text="raw_locale",
        expected_line_substring="let reject_raw_locale raw_locale = Locale.locale_tag raw_locale",
    ),
    CompileFailCase(
        name="i18n-wrong-message-type",
        project_dir="tests/compile-fail/i18n-wrong-message-type",
        expected_path="tests/compile-fail/i18n-wrong-message-type/src/I18nWrongMessageType.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `BillingMsg`, found `OtherMsg`",
        expected_related_substrings=(
            "`Catalog.translate` takes `BillingMsg` as its 3rd argument",
        ),
        expected_span_text="wrong_msg",
        expected_line_substring="let reject_wrong_message catalog locale wrong_msg = Catalog.translate catalog locale wrong_msg",
    ),
    CompileFailCase(
        name="i18n-wrong-template-param",
        project_dir="tests/compile-fail/i18n-wrong-template-param",
        expected_path="tests/compile-fail/i18n-wrong-template-param/src/I18nWrongTemplateParam.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `{ count : Int }`, found `String`",
        expected_related_substrings=(
            "`Template.render_template` takes `{ count : Int }` as its 3rd argument",
        ),
        expected_span_text="wrong_param",
        expected_line_substring="Template.render_template locale count_template wrong_param",
    ),
    CompileFailCase(
        name="i18n-private-locale-ctor",
        project_dir="tests/compile-fail/i18n-private-locale-ctor",
        expected_path="tests/compile-fail/i18n-private-locale-ctor/src/I18nPrivateLocaleCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Locale` does not export constructor `Locale`",
        expected_span_text="Locale.Locale",
        expected_line_substring="| Locale.Locale _ -> true",
    ),
    CompileFailCase(
        name="i18n-private-catalog-ctor",
        project_dir="tests/compile-fail/i18n-private-catalog-ctor",
        expected_path="tests/compile-fail/i18n-private-catalog-ctor/src/I18nPrivateCatalogCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Catalog` does not export constructor `Catalog`",
        expected_span_text="Catalog.Catalog",
        expected_line_substring="| Catalog.Catalog _ -> true",
    ),
    CompileFailCase(
        name="i18n-private-template-ctor",
        project_dir="tests/compile-fail/i18n-private-template-ctor",
        expected_path="tests/compile-fail/i18n-private-template-ctor/src/I18nPrivateTemplateCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Template` does not export constructor `Template`",
        expected_span_text="Template.Template",
        expected_line_substring="| Template.Template _ -> true",
    ),
    CompileFailCase(
        name="i18n-private-quality-weight-ctor",
        project_dir="tests/compile-fail/i18n-private-quality-weight-ctor",
        expected_path="tests/compile-fail/i18n-private-quality-weight-ctor/src/I18nPrivateQualityWeightCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Negotiate.QualityWeight` is a type, not a constructor or a service",
        expected_span_text="Negotiate.QualityWeight",
        expected_line_substring="let forge_quality_weight () = Negotiate.QualityWeight 1500",
    ),
    CompileFailCase(
        name="proto-raw-int-field-number",
        project_dir="tests/compile-fail/proto-raw-int-field-number",
        expected_path="tests/compile-fail/proto-raw-int-field-number/src/ProtoRawIntFieldNumber.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `FieldNumber`, found `Int`",
        expected_related_substrings=(
            "`Wire.encode_tag` takes `FieldNumber` as its 1st argument",
        ),
        expected_span_text="raw_num",
        expected_line_substring="let reject_raw_field_number raw_num = Wire.encode_tag raw_num Varint",
    ),
    CompileFailCase(
        name="proto-raw-string-field-name",
        project_dir="tests/compile-fail/proto-raw-string-field-name",
        expected_path="tests/compile-fail/proto-raw-string-field-name/src/ProtoRawStringFieldName.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `FieldName`, found `String`",
        expected_related_substrings=(
            "`Field.field_name_text` takes `FieldName` as its 1st argument",
        ),
        expected_span_text="raw_name",
        expected_line_substring="let reject_raw_field_name raw_name = Field.field_name_text raw_name",
    ),
    CompileFailCase(
        name="proto-raw-record-decode-limits",
        project_dir="tests/compile-fail/proto-raw-record-decode-limits",
        expected_path="tests/compile-fail/proto-raw-record-decode-limits/src/ProtoRawRecordDecodeLimits.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `DecodeLimits`, found `LimitsSpec`",
        expected_related_substrings=(
            "`Wire.decode_fields` takes `DecodeLimits` as its 1st argument",
        ),
        expected_span_text="raw_limits",
        expected_line_substring="let reject_raw_decode_limits raw_limits data = Wire.decode_fields raw_limits data",
    ),
    CompileFailCase(
        name="proto-private-field-number-ctor",
        project_dir="tests/compile-fail/proto-private-field-number-ctor",
        expected_path="tests/compile-fail/proto-private-field-number-ctor/src/ProtoPrivateFieldNumberCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Field.FieldNumber` is a type, not a constructor or a service",
        expected_span_text="Field.FieldNumber",
        expected_line_substring="let invalid = Field.FieldNumber 19000",
    ),
    CompileFailCase(
        name="proto-private-reserved-range-ctor",
        project_dir="tests/compile-fail/proto-private-reserved-range-ctor",
        expected_path="tests/compile-fail/proto-private-reserved-range-ctor/src/ProtoPrivateReservedRangeCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Field` does not export constructor `ReservedRange`",
        expected_span_text="Field.ReservedRange",
        expected_line_substring="| Field.ReservedRange _ -> true",
    ),
    CompileFailCase(
        name="proto-private-field-name-ctor",
        project_dir="tests/compile-fail/proto-private-field-name-ctor",
        expected_path="tests/compile-fail/proto-private-field-name-ctor/src/ProtoPrivateFieldNameCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Field.FieldName` is a type, not a constructor or a service",
        expected_span_text="Field.FieldName",
        expected_line_substring='let invalid = Field.FieldName "123-bad"',
    ),
    CompileFailCase(
        name="proto-private-message-schema-ctor",
        project_dir="tests/compile-fail/proto-private-message-schema-ctor",
        expected_path="tests/compile-fail/proto-private-message-schema-ctor/src/ProtoPrivateMessageSchemaCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Schema` does not export constructor `MessageSchema`",
        expected_span_text="Schema.MessageSchema",
        expected_line_substring="| Schema.MessageSchema _ -> true",
    ),
    CompileFailCase(
        name="proto-private-decode-limits-ctor",
        project_dir="tests/compile-fail/proto-private-decode-limits-ctor",
        expected_path="tests/compile-fail/proto-private-decode-limits-ctor/src/ProtoPrivateDecodeLimitsCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Wire.DecodeLimits` is a type, not a constructor or a service",
        expected_span_text="Wire.DecodeLimits",
        expected_line_substring="let invalid = Wire.DecodeLimits { max_message_bytes = 0; max_depth = 0; max_fields = 0 }",
    ),
    CompileFailCase(
        name="proto-raw-record-decoded-message",
        project_dir="tests/compile-fail/proto-raw-record-decoded-message",
        expected_path="tests/compile-fail/proto-raw-record-decoded-message/src/ProtoRawRecordDecodedMessage.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `DecodedMessage _`, found `ForgedDecoded`",
        expected_related_substrings=(
            "`Codec.decoded_value` takes `DecodedMessage _` as its 1st argument",
        ),
        expected_span_text="forged",
        expected_line_substring="let reject_raw_decoded_message forged = Codec.decoded_value forged",
    ),
    CompileFailCase(
        name="proto-private-decoded-message-ctor",
        project_dir="tests/compile-fail/proto-private-decoded-message-ctor",
        expected_path="tests/compile-fail/proto-private-decoded-message-ctor/src/ProtoPrivateDecodedMessageCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Codec.DecodedMessage` is a type, not a constructor or a service",
        expected_span_text="Codec.DecodedMessage",
        expected_line_substring="Codec.DecodedMessage { value = 0; unknowns = []; codec = Codec.message_codec 0 [] }",
    ),
    CompileFailCase(
        name="proto-scoped-decoded-escape",
        project_dir="tests/compile-fail/proto-scoped-decoded-escape",
        expected_path="tests/compile-fail/proto-scoped-decoded-escape/src/ProtoScopedDecodedEscape.fl",
        expected_code="FLICK-G001",
        expected_message_substring="this value holds `s`, but the expected type `DecodedMessage Int` holds no captures",
        expected_span_text="Proto.decode_message Proto.default_limits Proto.PreserveUnknown codec data",
        expected_line_substring="Proto.decode_message Proto.default_limits Proto.PreserveUnknown codec data",
    ),
    # Reader-scoped versioned cache (`packages/void-cache`) boundaries (#413)
    CompileFailCase(
        name="cache1-draft-as-read-version",
        project_dir="tests/compile-fail/cache1-draft-as-read-version",
        expected_path="tests/compile-fail/cache1-draft-as-read-version/src/Cache1DraftAsReadVersion.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ReadVersion`, found `DraftRevision`",
        expected_related_substrings=(
            "`ByReadVersion` takes `ReadVersion` as its 1st argument",
        ),
        expected_span_text="draft_rev",
        expected_line_substring="let reject_draft_as_read_version draft_rev = ByReadVersion draft_rev",
    ),
    CompileFailCase(
        name="cache1-read-as-row-version",
        project_dir="tests/compile-fail/cache1-read-as-row-version",
        expected_path="tests/compile-fail/cache1-read-as-row-version/src/Cache1ReadAsRowVersion.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `RowVersion`, found `ReadVersion`",
        expected_related_substrings=(
            "`ByRowVersion` takes `RowVersion` as its 1st argument",
        ),
        expected_span_text="read_ver",
        expected_line_substring="let reject_read_as_row_version read_ver = ByRowVersion read_ver",
    ),
    CompileFailCase(
        name="cache1-raw-string-viewer-key",
        project_dir="tests/compile-fail/cache1-raw-string-viewer-key",
        expected_path="tests/compile-fail/cache1-raw-string-viewer-key/src/Cache1RawStringViewerKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ViewerKey`, found `String`",
        expected_span_text="raw_viewer",
        expected_line_substring="PrivateReader { viewer = raw_viewer; generation = Cache.initial_session_generation }",
    ),
    CompileFailCase(
        name="cache1-raw-string-cache-key",
        project_dir="tests/compile-fail/cache1-raw-string-cache-key",
        expected_path="tests/compile-fail/cache1-raw-string-cache-key/src/Cache1RawStringCacheKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CacheKey`, found `String`",
        expected_related_substrings=(
            "this function takes `CacheKey` as its 1st argument",
        ),
        expected_span_text="raw_key",
        expected_line_substring="let reject_raw_cache_key store raw_key = store.get raw_key 100.0",
    ),
    CompileFailCase(
        name="cache1-raw-float-cache-ttl",
        project_dir="tests/compile-fail/cache1-raw-float-cache-ttl",
        expected_path="tests/compile-fail/cache1-raw-float-cache-ttl/src/Cache1RawFloatCacheTtl.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `CacheTtl`, found `Float`",
        expected_related_substrings=(
            "`Cache.compute_expires_at` takes `CacheTtl` as its 2nd argument",
        ),
        expected_span_text="raw_ttl",
        expected_line_substring="let reject_raw_cache_ttl raw_ttl = Cache.compute_expires_at 100.0 raw_ttl",
    ),
    CompileFailCase(
        name="cache1-raw-int-max-entries",
        project_dir="tests/compile-fail/cache1-raw-int-max-entries",
        expected_path="tests/compile-fail/cache1-raw-int-max-entries/src/Cache1RawIntMaxEntries.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `MaxEntries`, found `Int`",
        expected_related_substrings=(
            "`Store.in_memory_cache_store` takes `MaxEntries` as its 1st argument",
        ),
        expected_span_text="raw_limit",
        expected_line_substring="let reject_raw_max_entries raw_limit = Store.in_memory_cache_store raw_limit",
    ),
    CompileFailCase(
        name="cache1-private-cache-key-ctor",
        project_dir="tests/compile-fail/cache1-private-cache-key-ctor",
        expected_path="tests/compile-fail/cache1-private-cache-key-ctor/src/Cache1PrivateCacheKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Cache.CacheKey` is a type, not a constructor or a service",
        expected_span_text="Cache.CacheKey",
        expected_line_substring="Cache.CacheKey {",
    ),
    CompileFailCase(
        name="cache1-private-viewer-key-ctor",
        project_dir="tests/compile-fail/cache1-private-viewer-key-ctor",
        expected_path="tests/compile-fail/cache1-private-viewer-key-ctor/src/Cache1PrivateViewerKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Cache.ViewerKey` is a type, not a constructor or a service",
        expected_span_text="Cache.ViewerKey",
        expected_line_substring='let invalid = Cache.ViewerKey "forged-viewer"',
    ),
    CompileFailCase(
        name="cache1-private-read-version-ctor",
        project_dir="tests/compile-fail/cache1-private-read-version-ctor",
        expected_path="tests/compile-fail/cache1-private-read-version-ctor/src/Cache1PrivateReadVersionCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Cache.ReadVersion` is a type, not a constructor or a service",
        expected_span_text="Cache.ReadVersion",
        expected_line_substring="let invalid = Cache.ReadVersion 1n",
    ),
    CompileFailCase(
        name="cache1-private-row-version-ctor",
        project_dir="tests/compile-fail/cache1-private-row-version-ctor",
        expected_path="tests/compile-fail/cache1-private-row-version-ctor/src/Cache1PrivateRowVersionCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Cache.RowVersion` is a type, not a constructor or a service",
        expected_span_text="Cache.RowVersion",
        expected_line_substring="let invalid = Cache.RowVersion 1n",
    ),
    CompileFailCase(
        name="storage1-private-object-key-ctor",
        project_dir="tests/compile-fail/storage1-private-object-key-ctor",
        expected_path="tests/compile-fail/storage1-private-object-key-ctor/src/Storage1PrivateObjectKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Storage.ObjectKey` is a type, not a constructor or a service",
        expected_span_text="Storage.ObjectKey",
        expected_line_substring='let invalid = Storage.ObjectKey "../escape"',
    ),
    CompileFailCase(
        name="storage1-private-signed-url-ctor",
        project_dir="tests/compile-fail/storage1-private-signed-url-ctor",
        expected_path="tests/compile-fail/storage1-private-signed-url-ctor/src/Storage1PrivateSignedUrlCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`SignedUrl` does not export constructor `SignedUrl`",
        expected_span_text="SignedUrl.SignedUrl",
        expected_line_substring="| SignedUrl.SignedUrl _ -> true",
    ),
    CompileFailCase(
        name="storage1-private-signing-key-ctor",
        project_dir="tests/compile-fail/storage1-private-signing-key-ctor",
        expected_path="tests/compile-fail/storage1-private-signing-key-ctor/src/Storage1PrivateSigningKeyCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`SignedUrl.UrlSigningKey` is a type, not a constructor or a service",
        expected_span_text="SignedUrl.UrlSigningKey",
        expected_line_substring="let invalid = SignedUrl.UrlSigningKey (Redacted.make [1, 2, 3])",
    ),
    CompileFailCase(
        name="storage1-private-storage-quota-ctor",
        project_dir="tests/compile-fail/storage1-private-storage-quota-ctor",
        expected_path="tests/compile-fail/storage1-private-storage-quota-ctor/src/Storage1PrivateStorageQuotaCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Storage.StorageQuota` is a type, not a constructor or a service",
        expected_span_text="Storage.StorageQuota",
        expected_line_substring="let invalid = Storage.StorageQuota (-1n)",
    ),
    CompileFailCase(
        name="storage1-raw-int-max-object-bytes",
        project_dir="tests/compile-fail/storage1-raw-int-max-object-bytes",
        expected_path="tests/compile-fail/storage1-raw-int-max-object-bytes/src/Storage1RawIntMaxObjectBytes.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `MaxObjectBytes`, found `Int`",
        expected_related_substrings=(
            "`Storage.max_object_bytes_value` takes `MaxObjectBytes` as its 1st argument",
        ),
        expected_span_text="raw_limit",
        expected_line_substring="let reject_raw_max_object_bytes raw_limit = Storage.max_object_bytes_value raw_limit",
    ),
    CompileFailCase(
        name="storage1-raw-string-content-type",
        project_dir="tests/compile-fail/storage1-raw-string-content-type",
        expected_path="tests/compile-fail/storage1-raw-string-content-type/src/Storage1RawStringContentType.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ContentType`, found `String`",
        expected_related_substrings=(
            "`Storage.content_type_text` takes `ContentType` as its 1st argument",
        ),
        expected_span_text="raw_ct",
        expected_line_substring="let reject_raw_content_type raw_ct = Storage.content_type_text raw_ct",
    ),
    CompileFailCase(
        name="storage1-raw-string-object-key",
        project_dir="tests/compile-fail/storage1-raw-string-object-key",
        expected_path="tests/compile-fail/storage1-raw-string-object-key/src/Storage1RawStringObjectKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ObjectKey`, found `String`",
        expected_related_substrings=(
            "`Storage.object_key_text` takes `ObjectKey` as its 1st argument",
        ),
        expected_span_text="raw_key",
        expected_line_substring="let reject_raw_object_key raw_key = Storage.object_key_text raw_key",
    ),
    CompileFailCase(
        name="storage1-raw-string-signing-key",
        project_dir="tests/compile-fail/storage1-raw-string-signing-key",
        expected_path="tests/compile-fail/storage1-raw-string-signing-key/src/Storage1RawStringSigningKey.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `UrlSigningKey`, found `String`",
        expected_span_text="raw_secret",
        expected_line_substring="SignedUrl.signed_url_config { base_url; signing_key = raw_secret; max_ttl }",
    ),
    CompileFailCase(
        name="storage1-raw-string-storage-scope",
        project_dir="tests/compile-fail/storage1-raw-string-storage-scope",
        expected_path="tests/compile-fail/storage1-raw-string-storage-scope/src/Storage1RawStringStorageScope.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `StorageScope`, found `String`",
        expected_related_substrings=(
            "`Storage.storage_scope_text` takes `StorageScope` as its 1st argument",
        ),
        expected_span_text="raw_scope",
        expected_line_substring="let reject_raw_storage_scope raw_scope = Storage.storage_scope_text raw_scope",
    ),
    CompileFailCase(
        name="storage1-raw-target-without-permit",
        project_dir="tests/compile-fail/storage1-raw-target-without-permit",
        expected_path="tests/compile-fail/storage1-raw-target-without-permit/src/Storage1RawTargetWithoutPermit.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit { action : SignedAction; audience : Option AudienceId; key : ObjectKey; storage_scope : StorageScope }`, found `SignedTarget`",
        expected_related_substrings=(
            "this function takes `Permit { action : SignedAction; audience : Option AudienceId; key : ObjectKey; storage_scope : StorageScope }` as its 1st argument",
        ),
        expected_span_text="target",
        expected_line_substring="let reject_unpermitted_target signer target ttl now = signer.issue target ttl now",
    ),
    CompileFailCase(
        name="admin-private-name-ctor",
        project_dir="tests/compile-fail/admin-private-name-ctor",
        expected_path="tests/compile-fail/admin-private-name-ctor/src/AdminPrivateNameCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Admin.TableName` is a type, not a constructor or a service",
        expected_span_text="Admin.TableName",
        expected_line_substring="let reject id = Admin.TableName id",
    ),
    CompileFailCase(
        name="admin-private-page-ctor",
        project_dir="tests/compile-fail/admin-private-page-ctor",
        expected_path="tests/compile-fail/admin-private-page-ctor/src/AdminPrivatePageCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Query.Page` is a type, not a constructor or a service",
        expected_span_text="Query.Page",
        expected_line_substring="let reject () = Query.Page { limit = 500; offset = -1 }",
    ),
    CompileFailCase(
        name="admin-private-publication-ctor",
        project_dir="tests/compile-fail/admin-private-publication-ctor",
        expected_path="tests/compile-fail/admin-private-publication-ctor/src/AdminPrivatePublicationCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Admin.Publication` is a type, not a constructor or a service",
        expected_span_text="Admin.Publication",
        expected_line_substring="let reject name = Admin.Publication { name; read = fun _ _ -> Ok [42] }",
    ),
    CompileFailCase(
        name="admin-private-schema-ctor",
        project_dir="tests/compile-fail/admin-private-schema-ctor",
        expected_path="tests/compile-fail/admin-private-schema-ctor/src/AdminPrivateSchemaCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Query.QuerySchema` is a type, not a constructor or a service",
        expected_span_text="Query.QuerySchema",
        expected_line_substring="let reject () = Query.QuerySchema { specs = []; filters = []; sorts = [] }",
    ),
    CompileFailCase(
        name="admin-private-tables-ctor",
        project_dir="tests/compile-fail/admin-private-tables-ctor",
        expected_path="tests/compile-fail/admin-private-tables-ctor/src/AdminPrivateTablesCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Admin.Tables` is a type, not a constructor or a service",
        expected_span_text="Admin.Tables",
        expected_line_substring="let reject index = Admin.Tables { names = []; index }",
    ),
    CompileFailCase(
        name="admin-raw-name",
        project_dir="tests/compile-fail/admin-raw-name",
        expected_path="tests/compile-fail/admin-raw-name/src/AdminRawName.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `TableName`, found `String`",
        expected_span_text="\"comments\"",
        expected_line_substring="let reject tables = Admin.dispatch tables \"comments\" Guest { scope_key = \"news\"; query = \"\" }",
    ),
    CompileFailCase(
        name="admin-raw-page",
        project_dir="tests/compile-fail/admin-raw-page",
        expected_path="tests/compile-fail/admin-raw-page/src/AdminRawPage.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Page`, found `{ limit : Int; offset : Int }`",
        expected_span_text="{ limit = 500; offset = -1 }",
        expected_line_substring="let reject () = Query.limit { limit = 500; offset = -1 }",
    ),
    CompileFailCase(
        name="admin-raw-selection",
        project_dir="tests/compile-fail/admin-raw-selection",
        expected_path="tests/compile-fail/admin-raw-selection/src/AdminRawSelection.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Selection String String`",
        expected_span_text='{ filters = ["internal"]; sort = Some "private"; page }',
        expected_line_substring='let reject page = { filters = ["internal"]; sort = Some "private"; page }',
    ),
    CompileFailCase(
        name="admin-raw-resource",
        project_dir="tests/compile-fail/admin-raw-resource",
        expected_path="tests/compile-fail/admin-raw-resource/src/AdminRawResource.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Permit Article`, found `Article`",
        expected_span_text="article",
        expected_line_substring="operation.execute viewer article input",
    ),
    CompileFailCase(
        name="admin-unchecked-handler",
        project_dir="tests/compile-fail/admin-unchecked-handler",
        expected_path="tests/compile-fail/admin-unchecked-handler/src/AdminUncheckedHandler.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `{ execute : Identity _ _ -> Permit String",
        extra_message_substrings=("found `Input String Unit Unit -> OperationOutcome (List Int)`",),
        expected_span_text="handler",
        expected_line_substring="Admin.publish table handler",
    ),
    CompileFailCase(
        name="admin-unpublished-operation",
        project_dir="tests/compile-fail/admin-unpublished-operation",
        expected_path="tests/compile-fail/admin-unpublished-operation/src/AdminUnpublishedOperation.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `{ execute : Identity _ _ -> Permit String",
        extra_message_substrings=("found `OperationSpec`",),
        expected_span_text="spec",
        expected_line_substring="Admin.publish table spec",
    ),
    CompileFailCase(
        name="admin-wrong-columns",
        project_dir="tests/compile-fail/admin-wrong-columns",
        expected_path="tests/compile-fail/admin-wrong-columns/src/AdminWrongColumns.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Result ReadError (List Storage)`, found `Result ReadError (List { text : String })`",
        expected_span_text="Admin.dispatch tables name viewer { scope_key = \"news\"; query = \"\" }",
        expected_line_substring="let reject tables name viewer = Admin.dispatch tables name viewer { scope_key = \"news\"; query = \"\" }",
    ),
    CompileFailCase(
        name="admin-wrong-slot",
        project_dir="tests/compile-fail/admin-wrong-slot",
        expected_path="tests/compile-fail/admin-wrong-slot/src/AdminWrongSlot.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Contribution TableSlotTag",
        extra_message_substrings=("found `Contribution OtherSlot Entry`",),
        expected_span_text="entry",
        expected_line_substring="Admin.assemble [entry]",
    ),
    CompileFailCase(
        name="mcp-private-name-ctor",
        project_dir="tests/compile-fail/mcp-private-name-ctor",
        expected_path="tests/compile-fail/mcp-private-name-ctor/src/McpPrivateNameCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Mcp.ToolName` is a type, not a constructor or a service",
        expected_span_text="Mcp.ToolName",
        expected_line_substring="let reject raw = Mcp.ToolName raw",
    ),
    CompileFailCase(
        name="mcp-private-publication-ctor",
        project_dir="tests/compile-fail/mcp-private-publication-ctor",
        expected_path="tests/compile-fail/mcp-private-publication-ctor/src/McpPrivatePublicationCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Mcp.Publication` is a type, not a constructor or a service",
        expected_span_text="Mcp.Publication",
        expected_line_substring="let reject raw = Mcp.Publication raw",
    ),
    CompileFailCase(
        name="mcp-private-registry-ctor",
        project_dir="tests/compile-fail/mcp-private-registry-ctor",
        expected_path="tests/compile-fail/mcp-private-registry-ctor/src/McpPrivateRegistryCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Mcp.Registry` is a type, not a constructor or a service",
        expected_span_text="Mcp.Registry",
        expected_line_substring="let reject tools = Mcp.Registry tools",
    ),
    CompileFailCase(
        name="mcp-private-session-ctor",
        project_dir="tests/compile-fail/mcp-private-session-ctor",
        expected_path="tests/compile-fail/mcp-private-session-ctor/src/McpPrivateSessionCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Mcp.Session` is a type, not a constructor or a service",
        expected_span_text="Mcp.Session",
        expected_line_substring="let reject raw = Mcp.Session raw",
    ),
    CompileFailCase(
        name="mcp-raw-name",
        project_dir="tests/compile-fail/mcp-raw-name",
        expected_path="tests/compile-fail/mcp-raw-name/src/McpRawName.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `ToolName`, found `String`",
        expected_span_text="\"raw\"",
        expected_line_substring="{ name = \"raw\"; description = \"Read\"; access = RequirePolicy; input; output = String.json }",
    ),
    CompileFailCase(
        name="mcp-unchecked-handler",
        project_dir="tests/compile-fail/mcp-unchecked-handler",
        expected_path="tests/compile-fail/mcp-unchecked-handler/src/McpUncheckedHandler.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `{ execute : Identity _ _ -> Permit _",
        extra_message_substrings=("found `input -> OperationOutcome body`",),
        expected_span_text="handler",
        expected_line_substring="Mcp.publish_scoped spec def handler",
    ),
    CompileFailCase(
        name="mcp-unpublished-operation",
        project_dir="tests/compile-fail/mcp-unpublished-operation",
        expected_path="tests/compile-fail/mcp-unpublished-operation/src/McpUnpublishedOperation.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Publication _ _ _ _`, found `OperationSpec`",
        expected_span_text="spec",
        expected_line_substring="value = spec",
    ),
    CompileFailCase(
        name="mcp-wrong-input",
        project_dir="tests/compile-fail/mcp-wrong-input",
        expected_path="tests/compile-fail/mcp-wrong-input/src/McpWrongInput.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `{ execute : Identity m s -> Permit a -> Int",
        extra_message_substrings=("found `ScopedPolicyOperation r e m s a b String String`",),
        expected_span_text="op",
        expected_line_substring="Mcp.publish_scoped spec def op",
    ),
    CompileFailCase(
        name="mcp-wrong-slot",
        project_dir="tests/compile-fail/mcp-wrong-slot",
        expected_path="tests/compile-fail/mcp-wrong-slot/src/McpWrongSlot.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Contribution ToolSlot",
        extra_message_substrings=("found `Contribution Other (Publication r e m s)`",),
        expected_span_text="contribution",
        expected_line_substring="Mcp.resolve [contribution]",
    ),
    CompileFailCase(
        name="grpc-private-call-ctor",
        project_dir="tests/compile-fail/grpc-private-call-ctor",
        expected_path="tests/compile-fail/grpc-private-call-ctor/src/GrpcPrivateCallCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Grpc.Call` is a type, not a constructor or a service",
        expected_span_text="Grpc.Call",
        expected_line_substring="let reject pub = Grpc.Call pub",
    ),
    CompileFailCase(
        name="grpc-private-publication-ctor",
        project_dir="tests/compile-fail/grpc-private-publication-ctor",
        expected_path="tests/compile-fail/grpc-private-publication-ctor/src/GrpcPrivatePublicationCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Grpc.Publication` is a type, not a constructor or a service",
        expected_span_text="Grpc.Publication",
        expected_line_substring="let reject binding = Grpc.Publication binding",
    ),
    CompileFailCase(
        name="grpc-private-registry-ctor",
        project_dir="tests/compile-fail/grpc-private-registry-ctor",
        expected_path="tests/compile-fail/grpc-private-registry-ctor/src/GrpcPrivateRegistryCtor.fl",
        expected_code="FLICK-T001",
        expected_message_substring="`Grpc.Registry` is a type, not a constructor or a service",
        expected_span_text="Grpc.Registry",
        expected_line_substring="Grpc.Registry { services = []; procedures }",
    ),
    CompileFailCase(
        name="grpc-codec-mismatch",
        project_dir="tests/compile-fail/grpc-codec-mismatch",
        expected_path="tests/compile-fail/grpc-codec-mismatch/src/GrpcCodecMismatch.fl",
        expected_code="FLICK-T003",
        expected_message_substring="body : String; headers : List ResponseHeader",
        extra_message_substrings=("found `PolicyOperation none none String Int Int String Int Int`",),
        expected_span_text="op",
        expected_line_substring="Grpc.publish_policy { ...opts; response = wrong } op",
    ),
    CompileFailCase(
        name="grpc-unchecked-handler",
        project_dir="tests/compile-fail/grpc-unchecked-handler",
        expected_path="tests/compile-fail/grpc-unchecked-handler/src/GrpcUncheckedHandler.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Identity String Int -> Permit _ -> Int",
        extra_message_substrings=("found `Identity String Int -> Int -> Int -> OperationOutcome Int`",),
        expected_span_text="unchecked",
        expected_line_substring="Grpc.publish_policy opts { ...op; execute = unchecked }",
    ),
    CompileFailCase(
        name="grpc-unpublished-operation",
        project_dir="tests/compile-fail/grpc-unpublished-operation",
        expected_path="tests/compile-fail/grpc-unpublished-operation/src/GrpcUnpublishedOperation.fl",
        expected_code="FLICK-T003",
        expected_message_substring="expected `Publication _ _ _ _`, found `OperationSpec`",
        expected_span_text="spec",
        expected_line_substring="Grpc.contribute id [] spec",
    ),
)

POSITIVE_CONTROLS: tuple[PositiveControlCase, ...] = (
    PositiveControlCase(
        name="conduit-server-positive-controls",
        source_path="tests/compile-fail/conduit-server-boundaries/src/ConduitServerPositiveControls.fl",
        overlay_project_dir="examples/conduit/server",
        target="go",
    ),
)

FORBIDDEN_PREFIXES: tuple[str, ...] = ("FLICK-R", "FLICK-S", "FLICK-P")
FIXTURES_ROOT: str = "tests/compile-fail"
ALLOWED_ROOT_FILES: frozenset[str] = frozenset({"README.md"})
_SECTION_HEADER_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_DEP_PATH_RE = re.compile(r'(\bpath\s*=\s*)"([^"]+)"')


def _normalize_rel_path(raw: str) -> str:
    return raw.replace("\\", "/").strip("/")


def validate_fixture_registry(
    repo_root: Path,
    cases: tuple[CompileFailCase, ...] = CASES,
    controls: tuple[PositiveControlCase, ...] = POSITIVE_CONTROLS,
    fixtures_root: str = FIXTURES_ROOT,
) -> list[str]:
    """Validate bidirectional completeness between `tests/compile-fail/` on disk and the registry."""
    errors: list[str] = []
    norm_root = _normalize_rel_path(fixtures_root)
    root_prefix = f"{norm_root}/"

    seen_case_names: set[str] = set()
    seen_case_paths: set[str] = set()
    registered_project_dirs: set[str] = set()
    standalone_project_dirs: set[str] = set()
    registered_fl_files: set[str] = set()

    for case in cases:
        if case.name in seen_case_names:
            errors.append(f"Duplicate compile-fail case name: {case.name}")
        seen_case_names.add(case.name)

        norm_project_dir = _normalize_rel_path(case.project_dir)
        norm_expected_path = _normalize_rel_path(case.expected_path)

        if norm_expected_path in seen_case_paths:
            errors.append(
                f"Duplicate compile-fail expected_path for {case.name}: {norm_expected_path}"
            )
        seen_case_paths.add(norm_expected_path)

        if not case.expected_span_text or not case.expected_span_text.strip():
            errors.append(f"{case.name}: expected_span_text must be non-empty")
        if not case.expected_line_substring or not case.expected_line_substring.strip():
            errors.append(f"{case.name}: expected_line_substring must be non-empty")

        project_dir_path = repo_root / norm_project_dir
        expected_file_path = repo_root / norm_expected_path

        if not project_dir_path.is_dir():
            errors.append(f"{case.name}: missing fixture directory {norm_project_dir}")
        if not expected_file_path.is_file():
            errors.append(f"{case.name}: missing fixture source file {norm_expected_path}")
        if not norm_expected_path.startswith(f"{norm_project_dir}/"):
            errors.append(
                f"{case.name}: expected_path {norm_expected_path} is outside project_dir {norm_project_dir}"
            )

        if case.overlay_project_dir is not None:
            overlay_manifest = repo_root / _normalize_rel_path(case.overlay_project_dir) / "flick.toml"
            if not overlay_manifest.is_file():
                errors.append(
                    f"{case.name}: missing overlay manifest {case.overlay_project_dir}/flick.toml"
                )
        else:
            standalone_manifest = project_dir_path / "flick.toml"
            if not standalone_manifest.is_file():
                errors.append(
                    f"{case.name}: missing standalone manifest {norm_project_dir}/flick.toml"
                )
            standalone_project_dirs.add(norm_project_dir)

        registered_project_dirs.add(norm_project_dir)
        registered_fl_files.add(norm_expected_path)

    seen_control_names: set[str] = set()
    seen_control_paths: set[str] = set()

    for control in controls:
        if control.name in seen_control_names:
            errors.append(f"Duplicate positive control name: {control.name}")
        seen_control_names.add(control.name)

        norm_source_path = _normalize_rel_path(control.source_path)
        if norm_source_path in seen_control_paths:
            errors.append(
                f"Duplicate positive control source_path for {control.name}: {norm_source_path}"
            )
        seen_control_paths.add(norm_source_path)

        if norm_source_path in seen_case_paths:
            errors.append(
                f"Positive control {control.name} collides with negative fixture path: {norm_source_path}"
            )

        if not (repo_root / norm_source_path).is_file():
            errors.append(
                f"{control.name}: missing positive control source file {norm_source_path}"
            )
        overlay_manifest = repo_root / _normalize_rel_path(control.overlay_project_dir) / "flick.toml"
        if not overlay_manifest.is_file():
            errors.append(
                f"{control.name}: missing positive control overlay manifest {control.overlay_project_dir}/flick.toml"
            )

        registered_fl_files.add(norm_source_path)
        if norm_source_path.startswith(root_prefix):
            tail = norm_source_path[len(root_prefix) :]
            if "/" in tail:
                top_dir = tail.split("/", 1)[0]
                registered_project_dirs.add(f"{norm_root}/{top_dir}")

    fixtures_dir = repo_root / norm_root
    if not fixtures_dir.is_dir():
        errors.append(f"Missing compile-fail fixtures root directory: {norm_root}")
        return errors

    for entry in sorted(fixtures_dir.iterdir(), key=lambda p: p.name):
        rel = entry.relative_to(repo_root).as_posix()
        if entry.is_dir():
            if rel not in registered_project_dirs:
                errors.append(f"Unregistered compile-fail fixture directory: {rel}")
        elif entry.is_file():
            if entry.suffix != ".fl" and entry.name != "flick.toml" and entry.name not in ALLOWED_ROOT_FILES:
                errors.append(f"Unregistered file under {norm_root}: {rel}")

    for fl_file in sorted(fixtures_dir.rglob("*.fl")):
        rel = fl_file.relative_to(repo_root).as_posix()
        if rel not in registered_fl_files:
            errors.append(f"Unregistered compile-fail source file: {rel}")

    for manifest in sorted(fixtures_dir.rglob("flick.toml")):
        parent_rel = manifest.parent.relative_to(repo_root).as_posix()
        if parent_rel not in standalone_project_dirs:
            rel = manifest.relative_to(repo_root).as_posix()
            errors.append(f"Unregistered compile-fail manifest: {rel}")

    return errors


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


def _matches_expected_path(
    diag_path: str,
    expected_path: str,
    staged_path: Path | None,
) -> bool:
    if staged_path is not None:
        if not diag_path:
            return False
        return Path(diag_path).resolve() == staged_path.resolve()
    return diag_path.replace("\\", "/") == expected_path


def _extract_range_bounds(
    diag: dict[str, object],
    source_bytes: bytes | None,
) -> tuple[int, int] | None:
    """Validate and return Flick's half-open UTF-8 byte range `[start, end)`."""
    if source_bytes is None:
        return None
    raw_range = diag.get("range")
    if not isinstance(raw_range, dict):
        return None
    start = raw_range.get("start")
    end = raw_range.get("end")
    if (
        isinstance(start, bool)
        or isinstance(end, bool)
        or not isinstance(start, int)
        or not isinstance(end, int)
    ):
        return None
    if start < 0 or end < start or end > len(source_bytes):
        return None
    return start, end


def _matches_expected_span(
    diag: dict[str, object],
    expected_span_text: str | None,
    source_bytes: bytes | None,
) -> bool:
    """Match Flick's half-open UTF-8 byte range `[start, end)` against `expected_span_text`."""
    if expected_span_text is None:
        return True
    bounds = _extract_range_bounds(diag, source_bytes)
    if bounds is None or source_bytes is None:
        return False
    start, end = bounds
    return source_bytes[start:end].decode("utf-8", errors="replace") == expected_span_text


def _matches_expected_line(
    diag: dict[str, object],
    expected_line_substring: str | None,
    source_bytes: bytes | None,
) -> bool:
    """Match the source line(s) covering `[start, end)` against `expected_line_substring`."""
    if expected_line_substring is None:
        return True
    bounds = _extract_range_bounds(diag, source_bytes)
    if bounds is None or source_bytes is None:
        return False
    start, end = bounds
    line_start = source_bytes.rfind(b"\n", 0, start) + 1
    line_end_search = (
        end - 1 if end > start and source_bytes[end - 1 : end] == b"\n" else end
    )
    line_end = source_bytes.find(b"\n", line_end_search)
    if line_end == -1:
        line_end = len(source_bytes)
    line_text = (
        source_bytes[line_start:line_end]
        .decode("utf-8", errors="replace")
        .replace("\r", "")
    )
    return expected_line_substring in line_text


def _matches_diagnostic_details(
    diag: dict[str, object],
    case: CompileFailCase,
    source_bytes: bytes | None = None,
) -> bool:
    message = str(diag.get("message", ""))
    required_message_parts = (
        case.expected_message_substring,
        *case.extra_message_substrings,
    )
    if not all(part in message for part in required_message_parts):
        return False

    if not _matches_expected_span(diag, case.expected_span_text, source_bytes):
        return False

    if not _matches_expected_line(diag, case.expected_line_substring, source_bytes):
        return False

    if not case.expected_related_substrings:
        return True

    raw_related = diag.get("related", [])
    if not isinstance(raw_related, list):
        return False
    related_messages = [
        str(entry.get("message", ""))
        for entry in raw_related
        if isinstance(entry, dict)
    ]
    return any(
        all(part in rel_msg for part in case.expected_related_substrings)
        for rel_msg in related_messages
    )


def evaluate_diagnostics(
    case: CompileFailCase,
    returncode: int,
    combined_output: str,
    *,
    staged_path: Path | None = None,
    source_bytes: bytes | None = None,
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
        and _matches_expected_path(
            str(d.get("path", "")),
            case.expected_path,
            staged_path,
        )
        and _matches_diagnostic_details(d, case, source_bytes=source_bytes)
    ]
    if not matching:
        errors.append(
            f"{case.name}: no diagnostic matched code={case.expected_code}, "
            f"path={case.expected_path}, message~={case.expected_message_substring!r}, "
            f"extra={case.extra_message_substrings!r}, "
            f"related={case.expected_related_substrings!r}, "
            f"span={case.expected_span_text!r}, "
            f"line~={case.expected_line_substring!r}; "
            f"actual={diagnostics}"
        )

    return errors


def evaluate_positive_control(
    control: PositiveControlCase,
    returncode: int,
    combined_output: str,
) -> list[str]:
    """Validate that a positive control compiles cleanly with zero diagnostics."""
    errors: list[str] = []
    if returncode != 0:
        errors.append(f"{control.name}: expected exit code 0, got {returncode}")

    try:
        diagnostics = parse_diagnostics(combined_output)
    except json.JSONDecodeError as exc:
        errors.append(f"{control.name}: invalid JSON diagnostic output: {exc}")
        return errors

    if diagnostics:
        errors.append(f"{control.name}: expected zero diagnostics, got {diagnostics}")

    return errors


def rewrite_manifest_dependency_paths(manifest_text: str, source_project_dir: Path) -> str:
    """Resolve relative `{ path = "..." }` entries in `[dependencies]` to absolute POSIX paths."""
    in_dependencies = False
    rewritten_lines: list[str] = []

    def _resolve_match(match: re.Match[str]) -> str:
        prefix, raw_path = match.group(1), match.group(2)
        candidate = Path(raw_path)
        if candidate.is_absolute():
            return match.group(0)
        resolved = (source_project_dir / candidate).resolve().as_posix()
        return f'{prefix}"{resolved}"'

    for line in manifest_text.splitlines(keepends=True):
        header = _SECTION_HEADER_RE.match(line.strip())
        if header is not None:
            section = header.group(1).strip()
            in_dependencies = section == "dependencies" or section.startswith("dependencies.")
            rewritten_lines.append(line)
            continue

        if in_dependencies:
            rewritten_lines.append(_DEP_PATH_RE.sub(_resolve_match, line))
        else:
            rewritten_lines.append(line)

    return "".join(rewritten_lines)


def stage_overlay_project(
    repo_root: Path,
    overlay_project_dir: str,
    stage_parent: Path,
) -> tuple[Path, Path]:
    """Create an isolated staged copy of an app project for external compile-fail checks."""
    source_project = repo_root / overlay_project_dir
    manifest_path = source_project / "flick.toml"
    manifest_text = manifest_path.read_text(encoding="utf-8")
    parsed_manifest = tomllib.loads(manifest_text)
    project_cfg = parsed_manifest.get("project", {})
    source_dir_name = (
        project_cfg.get("source-dir", "src")
        if isinstance(project_cfg, dict)
        else "src"
    )
    if not isinstance(source_dir_name, str) or not source_dir_name:
        source_dir_name = "src"

    stage_slug = overlay_project_dir.replace("/", "_").replace("\\", "_")
    stage_dir = stage_parent / stage_slug
    stage_dir.mkdir(parents=True, exist_ok=True)

    rewritten_manifest = rewrite_manifest_dependency_paths(manifest_text, source_project)
    (stage_dir / "flick.toml").write_text(rewritten_manifest, encoding="utf-8")

    lock_path = source_project / "flick.lock"
    if lock_path.is_file():
        shutil.copy2(lock_path, stage_dir / "flick.lock")

    staged_src = stage_dir / source_dir_name
    shutil.copytree(source_project / source_dir_name, staged_src)
    return stage_dir, staged_src


def _run_flick_check(
    repo_root: Path,
    project_arg: str,
    *,
    target: str | None = None,
    file_arg: str | None = None,
    warnings_as_errors: bool = False,
) -> tuple[int, str]:
    cmd = ["flick", "check", "--diagnostics", "json"]
    if warnings_as_errors:
        cmd.append("--warnings-as-errors")
    if target is not None:
        cmd.extend(["--target", target])
    cmd.extend(["--project", project_arg])
    if file_arg is not None:
        cmd.append(file_arg)

    proc = subprocess.run(
        cmd,
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
    return proc.returncode, combined


def check_positive_control(
    repo_root: Path,
    control: PositiveControlCase,
    overlay_stages: dict[str, tuple[Path, Path]],
) -> list[str]:
    source_file = repo_root / control.source_path
    if not source_file.is_file():
        return [f"{control.name}: missing positive control file {control.source_path}"]

    stage_dir, staged_src = overlay_stages[control.overlay_project_dir]
    staged_file = staged_src / source_file.name
    shutil.copy2(source_file, staged_file)
    try:
        returncode, combined = _run_flick_check(
            repo_root,
            str(stage_dir),
            target=control.target,
            file_arg=str(staged_file),
            warnings_as_errors=True,
        )
    finally:
        staged_file.unlink(missing_ok=True)

    return evaluate_positive_control(control, returncode, combined)


def check_case(
    repo_root: Path,
    case: CompileFailCase,
    overlay_stages: dict[str, tuple[Path, Path]] | None = None,
) -> list[str]:
    project_path = repo_root / case.project_dir
    if not project_path.is_dir():
        return [f"{case.name}: missing fixture directory {case.project_dir}"]

    source_file = repo_root / case.expected_path
    source_bytes = source_file.read_bytes() if source_file.is_file() else None

    if case.overlay_project_dir is not None:
        if source_bytes is None:
            return [f"{case.name}: missing fixture source file {case.expected_path}"]

        with contextlib.ExitStack() as stack:
            if overlay_stages is not None and case.overlay_project_dir in overlay_stages:
                stage_dir, staged_src = overlay_stages[case.overlay_project_dir]
            else:
                tmp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                stage_dir, staged_src = stage_overlay_project(
                    repo_root, case.overlay_project_dir, tmp_dir
                )

            staged_file = staged_src / source_file.name
            shutil.copy2(source_file, staged_file)
            try:
                returncode, combined = _run_flick_check(
                    repo_root,
                    str(stage_dir),
                    target=case.target,
                    file_arg=str(staged_file),
                )
            finally:
                staged_file.unlink(missing_ok=True)

        return evaluate_diagnostics(
            case,
            returncode,
            combined,
            staged_path=staged_file,
            source_bytes=source_bytes,
        )

    returncode, combined = _run_flick_check(
        repo_root,
        case.project_dir,
        target=case.target,
    )
    return evaluate_diagnostics(case, returncode, combined, source_bytes=source_bytes)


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


def select_positive_controls(
    controls: tuple[PositiveControlCase, ...],
    selected_cases: tuple[CompileFailCase, ...],
    filters: list[str],
) -> tuple[PositiveControlCase, ...]:
    if not filters:
        return controls
    active_overlays = {
        case.overlay_project_dir
        for case in selected_cases
        if case.overlay_project_dir is not None
    }
    return tuple(
        control for control in controls if control.overlay_project_dir in active_overlays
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


def main(argv: list[str] | None = None, *, repo_root: Path | None = None) -> int:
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

    resolved_root = Path(__file__).resolve().parent.parent if repo_root is None else repo_root
    registry_errors = validate_fixture_registry(resolved_root, CASES, POSITIVE_CONTROLS)
    if registry_errors:
        print("FAIL registry completeness")
        for err in registry_errors:
            print(f"  - {err}")
        return 1

    selected_controls = select_positive_controls(POSITIVE_CONTROLS, selected, args.filter)
    all_errors: list[str] = []

    overlay_dirs = sorted(
        {
            *(
                case.overlay_project_dir
                for case in selected
                if case.overlay_project_dir is not None
            ),
            *(control.overlay_project_dir for control in selected_controls),
        }
    )

    with tempfile.TemporaryDirectory(prefix="void-compile-fail-") as tmp_root:
        overlay_stages = {
            overlay_dir: stage_overlay_project(resolved_root, overlay_dir, Path(tmp_root))
            for overlay_dir in overlay_dirs
        }

        for control in selected_controls:
            control_errors = check_positive_control(resolved_root, control, overlay_stages)
            if control_errors:
                all_errors.extend(control_errors)
                print(f"FAIL {control.name} (positive control)")
                for err in control_errors:
                    print(f"  - {err}")
            else:
                print(
                    f"PASS {control.name} (positive control): "
                    f"exit=0 (--target {control.target}) at {control.source_path}"
                )

        for case in selected:
            case_errors = check_case(resolved_root, case, overlay_stages=overlay_stages)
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

    if selected_controls:
        print(
            f"All {len(selected)} compile-fail checks and "
            f"{len(selected_controls)} positive control(s) passed."
        )
    else:
        print(f"All {len(selected)} compile-fail checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
