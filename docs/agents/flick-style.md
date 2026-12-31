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
