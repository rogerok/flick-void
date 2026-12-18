# Void Architectural & Code Invariants

This contract summarizes the non-negotiable invariants enforced by Sych across `flick-void` (see `AGENTS.md`, `GLOSSARY.md`, `docs/adr/`, and `docs/submit/acceptance.md`).

## 1. Pure Core Portability & Isolation (`VOID-01`)
- Pure core and shared contract packages (`shared/**`, `submit/core/**`, `conduit/thread/**`) must contain zero `foreign` declarations.
- Pure cores (`submit/core/**`) must never import Conduit app/binding/transport modules, Flick UI packages, JWT/auth implementations, or database drivers.
- Pure cores must remain deterministic: no network, DOM, DB, or wall-clock timer effects inside state transition functions.

## 2. Unweakened Compiler Lints & Exhaustive Safety (`VOID-02`)
- `flick.toml` files must not suppress warnings (`lint.allow`), relax complexity/length/nesting/parameter thresholds, or set `no-let-assert = false`.
- Never use `let assert` in `.fl` source or test files; handle fallible cases explicitly with `match` or `let ... else`.
- Keep functions within Flick's default lint thresholds (`max-function-lines <= 60`, `max-nesting <= 4`, `max-complexity <= 10`, `max-params <= 5`).

## 3. Opaque Domain Boundaries Instead of `refined type` (`VOID-03`, ADR-0001)
- Invariant-bearing domain values (such as validated form drafts required by `T12`) must use `opaque` types hiding their constructors with `Result`-returning `parse` / smart constructors.
- Never use `refined type` on cross-target types (rejected on Go with `FLICK-P012`).
- Transparent `type alias` definitions must not be used to fake a validated/unvalidated compile-time boundary.

## 4. Safe Write Outcomes & Credential Isolation (`VOID-04`)
- On `Uncertain` write outcomes (timeout, lost response, unconfirmed `5xx`), code must never automatically retry `POST`/write commands; only explicit read reconciliation and user-chosen follow-up actions are permitted.
- Auth tokens and credentials must never be stored in model state, used as public cache/form keys, or written into diagnostics or logs.

## 5. Ubiquitous Language (`VOID-05`)
- Public module, type, event, error, and function names align with `GLOSSARY.md` and avoid its listed `_Avoid_` synonyms.
