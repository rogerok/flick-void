# Writing Flick Code and Tests in Void

Concise reference adapted from `bondiano/flick-lang` (`reference/testing.md`, `CONTRIBUTING.md`, `examples/conduit/README.md`) for agents writing Flick code and tests in `flick-void`.

## Flick coding rules

Follow [Flick style](flick-style.md) for control flow, helper boundaries and examples. The lint limits below are ceilings, not readability targets.

- **Formatting & warnings:** format every `.fl` file with `flick fmt` (checked via `flick fmt --check`) and keep `flick check --warnings-as-errors` clean.
- **Keep default `[lint]` thresholds unweakened:** do not add `lint.allow`, `no-let-assert = false`, or relaxed thresholds in `flick.toml`, and never use `let assert` in `.fl` code or tests (rejected by default in Flick 0.5.0 with `FLICK-T027`; handle fallible paths explicitly with `match` or `let ... else`). Stay within Flick 0.5.0's default limits (`max-function-lines <= 60`, `max-nesting <= 4`, `max-complexity <= 10`, `max-params <= 4`).
- **Explicit official dependencies & imports (Flick 0.5.0):** declare `std = "0.5.0"` and any official packages used (`http = "0.5.0"`, `ui = "0.5.0"`, etc.) in `[dependencies]` (`FLICK-R021`), explicitly `import` non-prelude modules (`FLICK-R022`; only compiler kernel modules and `Std.Prelude` qualifiers `List`, `String`, `Option`, `Result`, `Int`, `Float`, `Seq` are implicitly visible), and import `Ui` syntax plugins (`import Ui exposing (Ui, plugin ui, plugin component)`) where `ui {}` or `component` blocks are used.
- **Target portability:** keep shared contracts and pure cores portable across **JS**, **Go**, and **Flick VM**. No `foreign` declarations or UI, app, transport, HTTP, DB or JWT dependencies there. Only host adapters own interop.
- **No reliance on storage identity or record field order:** never depend on reference identity of pure Flick data (ADTs, unboxed/untagged types, structural records, tuples) or written field order of structural records. Only explicit mutable cells (`Ref`, `RcRef`, `ScopedRef`, `Atom`) and foreign handles have identity.
- **`opaque type` boundaries and `refined type` scope ([ADR-0001](../adr/0001-opaque-types-over-refined-types.md)):** encode form and domain boundaries requiring custom `<DomainError>` channels, multi-field invariants, or compile-time validated/unvalidated separation (such as `T12`) as `opaque` types hiding their constructors with `parse -> Result <DomainError> T` — never transparent `type alias` of `String`. `refined type` is permitted only for single-base primitives where `SchemaError` suffices (verified across Go, VM, and JS in Flick 0.5.0). Reserve transparent `type alias` records for read-only projections, wire DTOs, or option records. Remember that a transparent alias such as `token : Credential String` is only a marker and does not prevent accidental logging or serialization; never store secrets/tokens in model state or diagnostic output.
- **Checkable doc examples:** document public modules, types, and functions with `///` comments and verify fenced examples with `flick doc --check-examples`.
- **Shipped Flick UI only:** verify current `Form`, `component`, and `ui {}` APIs against the pinned Flick 0.5.0 revision (`f3d9be1`) before writing UI code. Do not invent legacy `screen` DSL or unshipped syntax.
- **Lifecycle and transitions ([VOID-06](../../.sych/rules.yaml)):** parse untrusted inputs once at the boundary. Pass opaque domain values downstream, not raw strings or unchecked aliases. Model lifecycle, async and reconciliation phases as explicit sum types, never correlated `Option`/`Bool` flags or before/after flag comparisons. Read-only projections are fine. Keep transitions pure (`update` returns next state + effect descriptions/commands). Never perform network, DOM, DB or timer effects inside a transition.

## Writing Flick tests

Flick's `std` plugin provides `suite` and `test` blocks automatically (no special import needed for the blocks themselves). A module with blocks automatically exports `tests : List Test.Test` — **never** also declare `let tests = ...` by hand in the same module (`FLICK-R008`).

### Basic structure and matchers

```flick
module Void.Submit.CoreTest

import Test exposing (expect, to)

suite "submit core" {
  test "rejects whitespace-only draft" {
    let trimmed = String.trim "   "
    expect trimmed |> to.equal ""
  }

  test "typed failure check" {
    expect (task { find "missing" }) |> to.fail_with (NotFound "missing")
  }
}
```

Available `to` matchers (`import Test exposing (expect, to)`):

| Matcher | Passes when |
|---|---|
| `to.equal expected` | value equals `expected` (`Eq`, `Show`; prints line diff for long/multiline values) |
| `to.be_true` | `Bool` is `true` |
| `to.be_greater_than bound` | value `> bound` (`Ord`, `Show`) |
| `to.contain item` | `List` contains `item` |
| `to.fail_with error` | task fails with typed `error` |

- `Test.check assertion` checks a hand-built `Assertion` (e.g. `Test.equal expected actual`, `Test.is_true "msg" cond`).
- `assert` is a reserved keyword — do not use it as a function name.

### Companion tests (private internals)

To test private helpers or unexported constructors without widening a module's public `exposing` list, create a companion file beside the module. For example, in `packages/void-submit-core`:

- Create `src/Void/Submit/Core.test.fl` next to [Core.fl](../../packages/void-submit-core/src/Void/Submit/Core.fl).
- Start the companion with the **same** `module Void.Submit.Core` header, **without** `exposing`.
- The companion sees all private top-level bindings, types, and constructors without importing the module.
- `flick build`, published `.iface`/`.d.ts`, and `flick pack` exclude companions automatically; only `flick test` and `flick fmt` load them.

### Table-driven tests (`test.each`)

Use `test.each` for pure parameterized case matrices (the row list must be a pure value, built once):

```flick
suite "transitions" {
  test.each [(1, 2), (2, 3)] "advances {0} to {1}" (a, b) {
    expect (a + 1) |> to.equal b
  }
}
```

### Hooks, fixtures, and cleanup

- **Hooks** run outer-to-inner for setup (`before_all`, `before_each`) and inner-to-outer for cleanup (`after_each`, `after_all`), even on failure, timeout, or interruption.
- **Fixtures** are lazy per-case (`fixture name = expr`) or per-suite (`fixture shared name = expr`), read via `await name`. They cannot form dependency cycles (`std/T003`).
- Use `|> Fixture.cleanup release` or `Resource.own` (`Close` instance with `close_exit`) for deterministic resource release / transaction rollback on failure.
- Suites with a shared fixture run sequentially by default; `suite parallel "name"` requires `fixture shared concurrent` (`std/T004`).
- Add `timeout <millis>` after a suite or test name when bounding async/IO checks.

### Negative compile-time tests (Proposal №160)

For type-safety guarantees like `T12` (passing an unvalidated draft or wrong validation result type to an encoder):
- verify the **specific diagnostic code, source span/location, and cause**;
- never accept an arbitrary compile failure (such as a broken import or missing package) as a passing negative test.

### Deterministic concurrency & race testing

- Reproduce network/ordering races (`T07`, `T09`, `T10`, `T11`) via **explicit, controlled event-delivery order**, never with `sleep`/wall-clock timers.
- Assert **both** the resulting state and the exact list of emitted commands/effects.

## Simplify setup without losing evidence

Use the [observation check](quality.md#test-the-observation) to decide what must stay visible. Share inputs, not mutable history or expected answers computed by the implementation.

- **Reduce setup, not the call chain.** In [AuthTest](../../packages/void-auth/test/Void/AuthTest.fl) (#88, A02), the middle rejection case could build the three labelled methods once per fresh trace from a common definition. Keep both real resolvers, the absent token, bad key and valid cookie. Expect `Err BadApiKey` from optional and `Err (RejectedCredentials BadApiKey)` from required, each with `[1, 2]`. Removing the cookie method or checking only the error misses a discarded third call. A further control would change just the key to absent and expect cookie acceptance and `[1, 2, 3]` from each resolver on fresh traces.
- **Keep the positive control.** In [OutboxTest](../../packages/void-bus/test/Void/Bus/OutboxTest.fl) (#473, `RetryScheduled`), start with fresh stores and keep them across the three `relay_batch` calls. At `100.0` the first A event schedules a retry while both B events advance. Clear only the trace between batches. At `105.0` expect one FIFO block and no handler calls. At `110.0` the same `record_ack` must record exactly `[("pA-1", 2), ("pA-2", 1)]`. A handler that just returns `Ack` could pass the earlier empty check but fails here. Keep the full reports and final stored statuses too.

**Examples.** Show the public call with just the setup needed to see the difference. `just doc-check` checks the [Submit example](../../packages/void-submit-core/src/Void/Submit/Core.fl) under “Avoiding silent rejections” for type correctness; it does not assert the result. [CoreExamplesTest](../../packages/void-submit-core/test/Void/Submit/CoreExamplesTest.fl) exercises the pattern: a blank draft has a field error, an unmapped server refusal has an operation error, and both retain the draft and emit no commands. Compilation and cross-target agreement cannot replace those assertions, reviewed snapshots or [target coverage](validation.md).

## Running Flick tests

```sh
flick fmt --check
flick check --warnings-as-errors
flick test --forbid-only --target vm        # Flick VM target
flick test --forbid-only --target go        # Go target
flick test --forbid-only --target js        # JS target (--runtime rt by default; --runtime effect when applicable)
flick doc --check-examples --out-dir .flick/doc-check --target vm
```

Useful `flick test` flags and patterns:
- `--filter <text>` — run only cases whose full name (`Module > suite > case`) contains `<text>`.
- `--list` — print selected case names without running them.
- Always pass `--forbid-only` to `flick test`, including in CI and before handoff. Never commit `test.only` / `suite.only`; this flag rejects them with exit code `1`.
- `Test.property` with `Gen` generators — use alongside unit tests for algebraic/state-machine invariants (`--seed <n>` reproduces failures).
- `--jobs <n>`, `--seed <n>`, `--timeout <duration>`, `--reporter human|json`, `--watch`.
- Never commit `test.skip` or hide failures with `suite.skip`. If a target lacks a capability, report the exact skipped target and reason explicitly.
