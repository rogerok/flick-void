# Readable Flick in Void

Write the ordinary path in execution order. Make decisions visible and plumbing quiet. Use the same standard in production code, tests and checked examples. These are choices about meaning, not limits on the number of `match` expressions.

## Choose the form that describes the operation

| Intent | Prefer |
| --- | --- |
| Return the same `Result` or `Option` | Return it directly. Don't rebuild `Ok`, `Err`, `Some` or `None`. |
| Change only success or only failure | `Result.map`, `Option.map` or `Result.map_err`. |
| Continue only on success with another fallible operation | `Result.bind` with the same error type, or `Option.bind`. Use a pipeline when it reads left to right. |
| Name several intermediate values, each with a simple refusal | `let pattern = value else fallback` in a block. |
| Choose a policy, distinguish errors, or handle several meaningful variants | An explicit `match`, exhaustive when new variants need a decision. |

### Remove mechanical branches

Before, from the JWT adapter:

```flick
match Session.parse_token_version raw_ver with
| Err _ -> Err Malformed
| Ok version ->
  match Session.versioned_claims sub exp version with
  | Err _ -> Err Malformed
  | Ok claims -> Ok claims
```

The adapter treats both invalid inputs as `Malformed`. The success path needs a parsed version, not two levels of indentation:

```flick
let Ok version = Session.parse_token_version raw_ver else Err Malformed
Session.versioned_claims sub exp version |> Result.map_err (fun _ -> Malformed)
```

`else` completes the **current block**, not the whole function. Inside a nested initializer its fallback becomes the initializer's value. Don't discard an error you need to propagate. For example, when the error channel already matches:

```flick
verify_claims_hs256 key token |> Result.bind (check_claims_expiry now)
```

### Keep the decision

In [Void.Auth.Jwt](../../packages/void-auth-jwt/src/Void/Auth/Jwt.fl), `match wire.ver` selects stateless or versioned claims. Absence is valid; a present but invalid version must fail. Converting that failure to `None` and defaulting to stateless changes the contract. Likewise, don't evaluate signature and payload checks as a tuple: payload decoding must wait for successful verification. See the [refusal cases](../../packages/void-auth-jwt/test/Void/Auth/JwtTest.fl).

## Keep the right boundaries

- Use a direct call before adding a pass-through helper. Extract a named step when it owns a decision, hides a representation or removes repeated work. One caller can be enough. Don't split a linear operation just to meet lint or hide the same nesting in lambdas.
- Reuse the operation that owns the rule. Don't introduce a general combinator for two similar expressions. Keep [opaque constructors](../adr/0001-opaque-types-over-refined-types.md), redaction, explicit effects and distinct failure paths intact.
- Show the ordinary public call first. Keep setup explicit and share it across related examples when that clarifies the difference. Explain policy and surprising behavior; don't narrate every binding. Keep examples [compiler-checked](flick-testing.md).

Finish with the [simplicity pass](workflow.md#simplicity-pass).

## Inactive proposal: decide before choosing syntax

Pending separate integration in #583. The guidance above stays in force, including for #439/#440.

**Portable Flick.** Compare complete calls, including refusals. A shorter expression is not an improvement if it shifts a decision to every caller.

1. **Delete, then reuse.** Borrow Ponytail's consumer inventory: trace callers, tests, examples and external promises before removing a step. Even if its result is unused, preserve required effects and refusals. Lack of local callers does not authorize dropping a public capability. Try the owning domain operation, then a standard primitive. If neither fits, name the missing behavior before building around it.
2. **Model what can coexist.** Put mutually exclusive phases and their data in variants; keep independent properties in a record when all combinations are valid. Use `Option` for ordinary absence, `Result` for a failure the caller must distinguish. When later code needs proof of validation, pass the parsed value behind a hidden constructor, not the original input plus a flag.
3. **Choose the algorithm.** Does one answer settle the question? `Result.bind` can skip a dependent step. `Result.all` selects the first error from *already computed* results; it neither prevents later calls nor collects all errors. For independent findings, retain each outcome in the promised order. Combining two effectful passes changes `check A, check B, send A, send B` to `check A, send A, check B, send B`: refusal at B can now come too late. Compare visits and intermediate values; fewer passes alone do not prove a speedup.
4. **Read the caller.** Can it request the outcome without knowing the representation or coordinating steps? Keep a named operation for a rule, an invariant, hidden complexity or variation in use today. Then [choose the form](#choose-the-form-that-describes-the-operation): return unchanged, transform with `map`, chain with `bind`, use `let … else` for a local exit or an exhaustive `match` for a decision. A pipeline need not hide a branch.

Transfer the *intent* of Elm state models, OCaml pattern matching and Gleam or F# pipelines, not their syntax or library contracts. For example, Rust's lazy `Option::or_else` is not Flick's `Option.or_else`. In Flick 0.5.0 (`f3d9be1`) the latter takes a fallback **value**; a lookup passed there runs even on `Some`. Put it in the `None` arm instead. `Result.or_else` takes a **function** called only on `Err`. Likewise `List.dedupe_with` keeps first occurrences in order, not every occurrence: it changes a report that owes one result per input.

**In Void.** Keep [validated boundaries](../adr/0001-opaque-types-over-refined-types.md) and [lifecycle rules](../../.sych/rules.yaml) distinct from general Flick idioms. [Authentication](../../GLOSSARY.md#authentication) tries another method only after absence. By contrast, the [notification tests](../../packages/void-notify/test/Void/NotifyTest.fl) keep the first candidate per channel **before** dispatch, then account for every planned channel. A failed Email and an uncertain Push both remain visible, InApp still runs, and skipped or deferred channels get results without calls.
