# VOID-16 v1 — Mechanical branches in Flick

Maintainers · advisory. Review changed production control flow only. Identify the operation hidden by the branches and give a local equivalent. A preference for pipelines is not evidence. Do not report the same cause as duplicate policy or a correctness defect.

**Report — JWT version parsing.** `parse_token_version` and `versioned_claims` return different error types. Two nested matches turn both failures into `Err Malformed` and rebuild `Ok claims`. The second decision is only error translation. Bind the version with `let Ok version = Session.parse_token_version raw_ver else Err Malformed`, then use `Session.versioned_claims sub exp version |> Result.map_err (fun _ -> Malformed)`. The second call still runs only on success. A bare `Result.bind` across those two error types is not equivalent.

**Report — expiry.** After the finite-clock guard, a match forwards `Err err` and applies `check_claims_expiry now` only to `Ok claims`. `verify_claims_hs256 key token |> Result.bind (check_claims_expiry now)` expresses that sequence without unpacking the error.

**Pass — wire format.** `match wire.ver` distinguishes an absent version from a supplied version that must parse. Defaulting an invalid version to absence would admit malformed tokens. Keep this decision; a guard in the versioned branch is fine.

**Pass — ordered refusal.** A signature failure must survive unchanged and prevent payload decoding. Do not suggest a tuple of eager calls, a guard replacing every failure with `Malformed`, or a chain of nested callbacks. A case split that distinguishes a provider outage from tampering owns a real decision.
