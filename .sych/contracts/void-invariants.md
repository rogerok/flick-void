# Void Architectural & Code Invariants

This contract summarizes the non-negotiable invariants enforced by Sych across `flick-void` (see `AGENTS.md`, `GLOSSARY.md`, `docs/adr/`, and `docs/submit/acceptance.md`).

## 1. Pure Core Portability & Isolation (`VOID-01`)
- Pure core and shared contract packages (`packages/void-core/**`, `packages/void-auth/**`, `packages/void-i18n/**`, `packages/void-mail/**`, `packages/void-notify/**`, `packages/void-jobs/**`, `packages/void-bus/**`, `packages/void-cache/**`, `packages/void-storage/**`, `packages/void-policy/**`, `packages/void-proto/**`, `packages/void-submit-contract/**`, `packages/void-submit-core/**`, `examples/conduit/contract/**`, `examples/conduit/thread/**`) must contain zero `foreign` declarations.
- Pure cores (`packages/void-core/**`, `packages/void-auth/**`, `packages/void-i18n/**`, `packages/void-mail/**`, `packages/void-notify/**`, `packages/void-jobs/**`, `packages/void-bus/**`, `packages/void-cache/**`, `packages/void-storage/**`, `packages/void-policy/**`, `packages/void-proto/**`, `packages/void-submit-contract/**`, `packages/void-submit-core/**`) must never import Conduit app/binding/transport modules, Flick UI packages, HTTP packages, JWT implementations, or database drivers.
- Conduit pure contract and thread packages (`examples/conduit/contract/**`, `examples/conduit/thread/**`) must never import UI, HTTP, Conduit app/binding/transport, JWT/auth, or DB modules.
- Pure cores must remain deterministic: no network, DOM, DB, or wall-clock timer effects inside state transition functions.

## 2. Unweakened Compiler Lints & Exhaustive Safety (`VOID-02`)
- `flick.toml` files must not suppress warnings (`lint.allow`), relax complexity/length/nesting/parameter thresholds, or set `no-let-assert = false`.
- Never use `let assert` in `.fl` source or test files; handle fallible cases explicitly with `match` or `let ... else`.
- Keep functions within Flick 0.5.0's default lint thresholds (`short-functions = "require"`, `max-function-lines <= 60`, `max-nesting <= 4`, `max-complexity <= 10`, `max-params <= 4`).
- `scripts/check-void-invariants.py` deterministically enforces `VOID-01` (zero `foreign` declarations and forbidden imports across pure core `src/` and `test/` trees) and `VOID-02` (unweakened `[lint]` in every `flick.toml` and zero `let assert` in every `.fl` file) during `just verify`.

## 3. Opaque Domain Boundaries & `refined type` Scope (`VOID-03`, ADR-0001)
- Invariant-bearing form and domain values requiring custom `<DomainError>` channels, multi-field invariants, or compile-time validated/unvalidated separation (such as `T12`) must use `opaque` types hiding their constructors with `Result`-returning `parse` / smart constructors.
- `refined type` is permitted only for single-base primitives where `SchemaError` suffices (verified cross-target in Flick 0.5.0 across JS, Go, and Flick VM).
- Transparent `type alias` definitions must not be used to fake a validated/unvalidated compile-time boundary.

## 4. Safe Write Outcomes & Credential Isolation (`VOID-04`)
- Across `packages/**` and `examples/conduit/**`, handling `UncertainOutcome` or `CommittedWithoutPayload` must never automatically emit `SendWrite` / `POST` commands; only explicit read reconciliation (`ReloadScope`) and user-chosen follow-up actions are permitted.
- Auth tokens and credentials must never be stored in model state, used as public cache/form keys (`SessionId` / `ViewerKey`), or written into diagnostics or logs.

## 5. Ubiquitous Language (`VOID-05`)
- Public module, type, event, error, and function names align with `GLOSSARY.md` and avoid its listed `_Avoid_` synonyms.

## 6. Parse, Don't Validate & Explicit State-Machine ADTs (`VOID-06`)
- Untrusted inputs are parsed once at module boundaries into `opaque` domain types via `Result`-returning parsers rather than passed downstream as raw `String`/`Option` values or transparent `type alias` records.
- Authoritative multi-phase lifecycle, async request, and reconciliation state (such as `SubmitPhase`, `ReloadState`, `ReadState`, `SnapshotState`) must be modeled as explicit sum types (ADTs) that make impossible flag combinations unrepresentable, never as correlated `Option` + `Bool` fields in a flat record.
- State transitions communicate lifecycle outcomes via explicit ADTs (such as `ReadSettlement` or `SubmitEffect`) rather than requiring callers to infer events by comparing before/after boolean flags.
- Pure boolean predicates (e.g. `is_email`), external wire DTO booleans (e.g. `favorited`, `following`), and derived read-only view projections from an authoritative ADT (e.g. `SubmitView.is_input_locked`) are exempt.

## 7. SQL Hygiene & Query Composition (`VOID-07`)
- Never write catch-all / kitchen-sink SQL predicates such as `(is_null $x || col == $x)`, `not (is_not_null $x)`, or `col == coalesce $x col` inside `sql { ... }` `where` clauses (or raw SQL). Branch on `Option` in Flick or compose only active predicates/joins dynamically.
- Keep point `find` lookups (0..1 by unique key), feeds, and filtered `list` queries as separate typed operations rather than packing unrelated optional filters into one flat `Option`-field `Filter` record (№12, №156).
- Never wrap a table in a self-table `is_in` subquery (`WHERE id IN (SELECT ... FROM same_table)`) or stack 2+ `left_join` clauses under a single `group_by` + `count`/`count_all` (Cartesian row multiplication corrupts counts).
- `Sql.unsafe_query` and `Sql.unsafe_text` are strictly encapsulated inside `packages/void-query/src/` and forbidden everywhere else.
- `scripts/check-sql-hygiene.py` enforces `SQL-01`–`SQL-06` in `verify`; its frozen `LEGACY_BASELINE` tracks only pre-existing Conduit server debt under Issue `#32` and must never gain new entries or higher counts.
