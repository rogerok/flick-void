# Void Architectural & Code Invariants

This contract summarizes the non-negotiable invariants enforced by Sych across `flick-void` (see `AGENTS.md`, `GLOSSARY.md`, `docs/adr/`, and `docs/submit/acceptance.md`).

## 1. Pure Core Portability & Isolation (`VOID-01`)
- Pure core and shared contract packages (`packages/void-submit-contract/**`, `packages/void-submit-core/**`, `examples/conduit/contract/**`, `examples/conduit/thread/**`) must contain zero `foreign` declarations.
- Pure cores (`packages/void-submit-contract/**`, `packages/void-submit-core/**`) must never import Conduit app/binding/transport modules, Flick UI packages, HTTP packages, JWT/auth implementations, or database drivers.
- Conduit pure contract and thread packages (`examples/conduit/contract/**`, `examples/conduit/thread/**`) must never import UI, HTTP, Conduit app/binding/transport, JWT/auth, or DB modules.
- Pure cores must remain deterministic: no network, DOM, DB, or wall-clock timer effects inside state transition functions.

## 2. Unweakened Compiler Lints & Exhaustive Safety (`VOID-02`)
- `flick.toml` files must not suppress warnings (`lint.allow`), relax complexity/length/nesting/parameter thresholds, or set `no-let-assert = false`.
- Never use `let assert` in `.fl` source or test files; handle fallible cases explicitly with `match` or `let ... else`.
- Keep functions within Flick 0.4.0's default lint thresholds (`short-functions = "require"`, `max-function-lines <= 60`, `max-nesting <= 4`, `max-complexity <= 10`, `max-params <= 4`).

## 3. Opaque Domain Boundaries & `refined type` Scope (`VOID-03`, ADR-0001)
- Invariant-bearing form and domain values requiring custom `<DomainError>` channels, multi-field invariants, or compile-time validated/unvalidated separation (such as `T12`) must use `opaque` types hiding their constructors with `Result`-returning `parse` / smart constructors.
- `refined type` is permitted only for single-base primitives where `SchemaError` suffices (verified cross-target in Flick 0.4.0 across JS, Go, and Flick VM).
- Transparent `type alias` definitions must not be used to fake a validated/unvalidated compile-time boundary.

## 4. Safe Write Outcomes & Credential Isolation (`VOID-04`)
- Across `packages/**` and `examples/conduit/**`, handling `UncertainOutcome` or `CommittedWithoutPayload` must never automatically emit `SendWrite` / `POST` commands; only explicit read reconciliation (`ReloadScope`) and user-chosen follow-up actions are permitted.
- Auth tokens and credentials must never be stored in model state, used as public cache/form keys (`SessionId` / `ViewerKey`), or written into diagnostics or logs.

## 5. Ubiquitous Language (`VOID-05`)
- Public module, type, event, error, and function names align with `GLOSSARY.md` and avoid its listed `_Avoid_` synonyms.
