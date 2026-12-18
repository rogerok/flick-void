# Writing Flick Code and Tests in Void

Concise reference adapted from `bondiano/flick-lang` (`reference/testing.md`, `CONTRIBUTING.md`, `examples/conduit/README.md`) for agents writing Flick code and tests in `flick-void`.

## Flick coding rules

- **Formatting & warnings:** format every `.fl` file with `flick fmt` (checked via `flick fmt --check`) and keep `flick check --warnings-as-errors` clean.
- **Target portability:** keep shared contracts and pure state machines portable across **JS**, **Go**, and **Flick VM**. Avoid foreign JS/Go bindings unless an adapter explicitly owns host interop.
- **No reliance on storage identity or record field order:** never depend on reference identity of pure Flick data (ADTs, unboxed/untagged types, structural records, tuples) or written field order of structural records. Only explicit mutable cells (`Ref`, `RcRef`, `ScopedRef`, `Atom`) and foreign handles have identity.
- **Real type boundaries for safety:** when a rule forbids passing unvalidated data to an encoder (e.g. `T12`), enforce it with a distinct nominal/opaque type boundary — not two transparent aliases of `String`. Remember that a transparent alias such as `token : Credential String` is only a marker and does not prevent accidental logging or serialization; never store secrets/tokens in model state or diagnostic output.
- **Shipped Flick UI only:** verify current `Form`, `component`, and `ui {}` APIs against the pinned Flick revision (`1595f62`) before writing UI code. Do not invent legacy `screen` DSL or unshipped syntax.
- **Deterministic transitions:** keep state transitions pure (`update` returns next state + effect descriptions/commands). Never perform network, DOM, DB, or timer effects inside a transition function.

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

To test private helpers or unexported constructors without widening a module's public `exposing` list, create a companion file beside the module:

- `src/Void/Submit/Core.test.fl` next to `src/Void/Submit/Core.fl`.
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

## Running Flick tests

```sh
flick fmt --check
flick check --warnings-as-errors
flick test --forbid-only                    # default JS runtime (--runtime rt)
flick test --forbid-only --runtime effect   # JS Effect adapter (when applicable)
flick test --forbid-only --target go        # Go target
```

Useful `flick test` flags:
- `--filter <text>` — run only cases whose full name (`Module > suite > case`) contains `<text>`.
- `--list` — print selected case names without running them.
- `--forbid-only` — **mandatory in CI** and before handoff; fails with exit code `1` if any `test.only` / `suite.only` was left behind.
- `--jobs <n>`, `--seed <n>`, `--timeout <duration>`, `--reporter human|json`, `--watch`.
- Never leave `test.skip` / `suite.skip` to hide broken behavior; if a target lacks a capability, report the exact skipped target and reason explicitly.
