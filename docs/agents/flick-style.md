# Readable Flick in Void

Compare the whole call, including refusals, in production code, tests and checked examples. Prefer a simpler model and algorithm, fewer decisions for the reader and caller, idiomatic Flick and less avoidable work before brevity. A count of `match` expressions tells you none of that.

## Decide before choosing syntax

**Portable Flick.** Write the ordinary path in execution order. Keep decisions visible.

1. **Delete, then reuse.** Borrow Ponytail's consumer inventory: trace callers, tests, examples and external promises before removing a step. An unused result can still carry a required effect or refusal. Lack of local callers does not authorize dropping a public capability. Try the owning domain operation, then a standard primitive. Name the missing behavior before building around it.
2. **Model what can coexist.** Put mutually exclusive phases and their data in variants. Keep independent properties in a record when all combinations are valid. Use `Option` for ordinary absence, `Result` for a failure the caller must distinguish. When later code needs proof, pass the parsed value behind a hidden constructor, not the original input plus a flag.
3. **Choose the algorithm.** `Result.bind` can skip a dependent step. `Result.all` selects the first error from *already computed* results; it neither prevents later calls nor collects all errors. Retain independent findings in the promised order. Combining two effectful passes changes `check A, check B, send A, send B` to `check A, send A, check B, send B`: refusal at B can now come too late. Compare visits and intermediate values; fewer passes alone do not prove a speedup.
4. **Read the caller.** Can it request the outcome without knowing the representation or coordinating steps? Check the [operation boundary](#keep-the-right-boundaries) before choosing syntax. A pipeline need not hide a branch.

Transfer the *intent* of Elm state models, OCaml pattern matching and Gleam or F# pipelines, not their syntax or library contracts. Rust's lazy `Option::or_else` is not Flick's `Option.or_else`. In Flick 0.5.0 (`f3d9be1`) the latter takes a fallback **value**; a lookup passed there runs even on `Some`. Put it in the `None` arm instead. `Result.or_else` takes a **function** called only on `Err`. Likewise `List.dedupe_with` keeps first occurrences in order, not every occurrence: it changes a report that owes one result per input.

**In Void.** Follow the [boundary and lifecycle rules](flick-testing.md#flick-coding-rules). [Authentication](../../GLOSSARY.md#authentication) tries another method only after absence. By contrast, the [notification tests](../../packages/void-notify/test/Void/NotifyTest.fl) keep the first candidate per channel **before** dispatch, then account for every planned channel. A failed Email and an uncertain Push both remain visible, InApp still runs, and skipped or deferred channels get results without calls.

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

In [Void.Auth.Jwt](../../packages/void-auth-jwt/src/Void/Auth/Jwt.fl), `match wire.ver` selects stateless or versioned claims. Converting a parsing failure to `None` changes that decision. Don't evaluate signature and payload checks as a tuple: decoding must wait for successful verification. See the [distinguishing JWT inputs](simplicity.md#jwt--model-02--absent-is-not-malformed).

## Keep the right boundaries

- Prefer a direct call to a pass-through helper. Add a helper, type or extension point only for a current responsibility: a rule, an invariant, hidden complexity or representation, repeated work or real variation. One caller can be enough.
- Don't copy a verbose pattern just because it is nearby, split a linear operation to meet lint or hide the same nesting in lambdas. Don't invent a general combinator for two similar expressions. Keep [opaque constructors](../adr/0001-opaque-types-over-refined-types.md), security checks, redaction, explicit effects and distinct failure paths intact.
- Show the ordinary public call first. Keep setup explicit and share it across related examples when that clarifies the difference. Explain policy and surprising behavior; don't narrate every binding. Keep examples [compiler-checked](flick-testing.md).

Finish with the [simplicity pass](workflow.md#simplicity-pass).
