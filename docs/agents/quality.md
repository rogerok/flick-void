# Choosing evidence for a change

Before coding, name the guarantee, a plausible way to break it and an independent check (the test oracle). Derive expectations from the issue, [glossary](../../GLOSSARY.md), [ADRs](../adr/) or caller's contract. All backends can share a bug.

Pick only relevant questions. In the [test-first workflow](workflow.md), start with the cheapest check that exposes the error. Keep all [matrix](validation.md) and issue checks. At handoff, cite the evidence or exact gap and blocker. No ten-item report is needed.

| Question and trigger | Failure example | Smallest useful check | Skip when… |
|---|---|---|---|
| 1. **What bug would still pass?** Tests or observable effects | Right error after an extra call. Right page size with repeated items. | Assert result and exact trace (count, order, forbidden calls), or exact members and any promised order. Isolate identity dimensions, e.g. vary only Command Generation at fixed Form Instance and Draft Revision. | Only wording changes. |
| 2. **Where does the typed guarantee end?** Parsing or authorization | A demo requires a [Permit](../../GLOSSARY.md#authorization) but the writer accepts a raw row. | Trace the typed input to the real writer or encoder. Pair a valid call with a compile-fail case there. Separate type mismatch (`FLICK-T003`) from private constructor access (`FLICK-T001`). | No boundary changes. |
| 3. **Which range is narrowest?** Conversion or arithmetic | A large offset wraps to page one. | Trace bounds and precision through storage and encoding. Assert the specified outcome at the last exact value and first overflow or precision loss. Resolve unspecified exhaustion behavior in Step 0. | No numeric behavior changes. |
| 4. **Which order breaks the invariant?** Overlapping events or writes | A stale full-row write undoes a rename. | Control delivery or pause at a barrier. Inspect fresh state and emitted effects without sleeps. | Operations are independent. |
| 5. **What work can we skip or share?** Large inputs or repeated work | A preview loads and discards full article bodies. | Check the query omits bodies and preserves preview fields. Count repeated decodes on fixed input. | Work and data volume are unaffected. |
| 6. **Who releases each resource?** Acquisition or ownership transfer | Cleanup leaves completed services registered. | Identify the owner. Count acquisitions, releases and remaining entries on success, error and cancellation. | Lifetimes are unchanged. |
| 7. **Can operators distinguish failures?** Error mapping | A failed lookup looks like a miss, or logs expose credentials. | Inject each outcome. Check distinct bounded internal signals, unchanged safe client responses and absence of secrets. | Errors and diagnostics are unaffected. |
| 8. **Can another app use this API?** Public surface or examples | A sample depends on Conduit internals. | Check a small example with public imports and caller-owned types. No second app required. | Only internals change. |
| 9. **What can one source define?** Repeated logic or defaults | Two conflict handlers drift on field names. | Derive the field from one mapping. Exercise both paths, preserving distinct failure semantics. | Similar code implements independent rules. |
| 10. **What was measured?** Cost claims | A smaller query result is cited as proof of lower latency. | Report projection, visit count or allocation delta with input, target and method. Label estimates. Avoid timing thresholds. No routine benchmark required. | No cost claim or measurement requirement applies. |

Before validation, do the [simplicity pass](workflow.md#simplicity-pass) even when none of the risk-specific questions apply. Use the same distinguishing check for the simpler implementation.

## Worked examples

- **Test only** ([#88](https://github.com/rogerok/flick-void/issues/88)). Rejection stops authentication. In [AuthTest](../../packages/void-auth/test/Void/AuthTest.fl), trace each resolver separately for absent, rejected, then would-accept. Expect calls `[1, 2]`, optional `Err r` and required `Err (RejectedCredentials r)`. Even a discarded third result must fail the test. Run package tests on VM, Go and JS.
- **Persistence** ([#194](https://github.com/rogerok/flick-void/issues/194)). Preserve omitted fields. Check [Articles.apply_edit](../../examples/conduit/server/src/Conduit/Server/Articles.fl) takes a Permit and validated edit. Pause a body-only update after its read, commit a rename, then resume. Two 200s can hide data loss. A fresh GET must show both edits. Repeat with ordered tags and cover same-field writes separately. Include Go, PostgreSQL regressions and SQL hygiene.
- **Public API** (adapted from [#125](https://github.com/rogerok/flick-void/issues/125)). When changing an owner policy API, verify a caller can use it without Conduit. An unannotated binding can leave the key type ambiguous. Give the [booking example](../../packages/void-policy/src/Void/Policy.fl) a concrete policy type and run `just doc-check`. Separately assert only a grant reaches the operation and denial, missing parent and missing booking remain distinct.
- **Prose only.** A moved guide can leave a broken link. Verify relative links, paths and commands in the checkout and run `git diff --check`. No runtime suite is needed. Checked Flick examples still follow the [Flick testing guide](flick-testing.md).

Active Sych rules are defined exclusively in [.sych/rules.yaml](../../.sych/rules.yaml). The candidate rules proposed in [Epic #204](https://github.com/rogerok/flick-void/issues/204) are not active yet, and this guide adds no CI gate. Design and cost trade-offs remain advisory unless a contract or issue requires specific evidence.

## Inactive proposal: test the observation

Pending separate integration in #583. The checklist above stays in force, including for #439/#440.

Apply **guarantee → plausible mistake → independent check** at the consumer. Hold the returned value fixed and change one promised effect. Would the check fail? For the #88 refusal above, a call trace distinguishes a discarded result from a call never made. Derive the permitted prefix from the [Auth Attempt](../../GLOSSARY.md#authentication), not from the resolver under test.

Now break the observer instead. An empty trace can mean either “no call” or “the recorder stopped working.” Pair it with a case where the **same recorder** must see a known call. If silence would still pass both cases, the absence claim is unproven. See the [resolver and outbox examples](flick-testing.md#inactive-proposal-simplify-setup-without-losing-evidence).
