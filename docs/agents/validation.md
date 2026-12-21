# Validation Matrix for Agent-Assisted Changes

Modeled after `bondiano/flick-lang/docs/agents/validation.md` and adapted for `flick-void`.
See [flick-testing.md](flick-testing.md) for Flick test syntax and CLI options, and [docs/submit/acceptance.md](../submit/acceptance.md) for the `T01`–`T12` acceptance scenarios.

## Choose checks by affected behavior, not just paths

1. List every contract and guarantee the change can affect, then apply every matching row below.
2. Run the smallest targeted regression test while iterating, then run all checks for every affected area before handoff.
3. Always pass `--forbid-only` on `flick test` before finishing so no stray `test.only` skips coverage.
4. If a required tool, target runtime, browser, or database service is unavailable, report the **exact check and blocker**. That is **incomplete validation**, never a pass. Do not install unapproved tools, start external services, or use credentials without permission.

| Changed behavior / area | Required checks and coverage |
|---|---|
| **Shared contract & project layout (`S0`, `packages/void-submit-contract/`, `examples/conduit/contract/`, manifests)** | `flick fmt --check`, `flick check --warnings-as-errors`, `flick test --forbid-only --warnings-as-errors` on all declared targets (**JS**, **Go**, **Flick VM**). Verify negative type test **T12** (`flick run test-compile-fail` / `python3 scripts/check-compile-fail.py`) fails with exit code `1`, exact `FLICK-T003`, and zero `FLICK-R*` errors. Confirm contract types do not import `S1`–`S5` implementations. |
| **Pure state machine & thread races (`S1`, `S5`, `packages/void-submit-core/`, `examples/conduit/thread/`)** | `flick test --forbid-only` on **JS, Go, and Flick VM**. Assert both next state and exact emitted commands for deterministic event sequences (no timers): `T01`–`T09` (core), `T03`/`T09`–`T11` (thread), late replies, remounts, cold vs. warm cache, distinct `(session, slug)` keys. |
| **Form binding & codecs (`S2`, `examples/conduit/binding/`)** | `flick test --forbid-only` covering `T01`–`T04` and negative type test `T12`. Compare encoded JSON against an **independent reference JSON** fixture (`{"comment":{"body":...}}`), not round-trip encoding alone. |
| **HTTP command executor (`S3`, `examples/conduit/transport/`)** | `flick test --forbid-only` covering `T02`–`T05`, `T07`–`T09`. Verify actual URL (no double `/api`), request body, auth boundary (token never in model/logs), and raw HTTP status mapping (`201`, `401`, `403`, `404`, `422`, `5xx`, timeout/lost response → `Uncertain`). Note: `HttpApi.Inject` alone does not replace raw HTTP status checks. Document any host guarantee that cannot be observed. |
| **Browser Flick UI (`S4`, `packages/void-submit-ui/`)** | Run JS/browser checks covering `T01`–`T07` and `T09` on the real JS surface — not only the happy path (test validation error, `422` retry, `401`/`404`, `Uncertain` reload failure & recovery, concurrent editing, remount/session switch). State exact JS runtime and browser; do not present isolated view-state checks as app e2e. |
| **Full integration & E2E (`S6`, `examples/conduit/app/`, `e2e/`)** | Run all applicable `T01`–`T12` checks against a build actually wired with `Void.Submit` (legacy submit path deactivated): real PostgreSQL persistence + reload check, independent Hurl API suite (`comments.hurl` / `just conduit-api`), and Playwright browser suite (`just conduit-e2e`). Never alter vendored RealWorld specs to pass. |
| **Sych policy, scripts & GitHub workflows (`.sych/`, `scripts/`, `.github/workflows/`)** | `sych config validate --config scripts/sych-ci.yaml --repo .`, `sych doctor --config scripts/sych-ci.yaml --repo .`, `ruff check` and `ty check` on Python scripts, `actionlint` and `zizmor` on workflow YAML, plus script unit / `--dry-run` checks. |
| **Documentation & agent harness only (`AGENTS.md`, `docs/`)** | Verify all relative links, referenced file paths, and commands exist in this checkout, then run `git diff --check`. Compiler, browser, and database suites are not required for doc-only edits. |

## Keep expectations independent

- **Cross-target agreement is not a spec:** comparing JS, Go, and Flick VM outputs against each other can preserve the same bug on all three. Always assert independently justified expected states, commands, JSON payloads, or HTTP responses.
- **No blind snapshot acceptance:** inspect every snapshot or generated-file diff before accepting it. Never overwrite an expected fixture with observed output without a documented contract reason.
- **Explicit target matrix:** in every handoff, list which targets actually ran (`JS`, `Go`, `VM`, `Hurl`, `Playwright`, `PostgreSQL`) and which did not. A skipped target is **unsupported/unverified**, never green.
