# Simplicity diagnostics (inactive proposal)

Pending separate integration in #583. No change to current work, including #439/#440. These are review leads, not automatic findings, quotas or a score. A defect needs a reachable violation of a guarantee; otherwise compare alternatives or drop the lead. Entries are portable Flick advice unless marked **Void**, where the linked [existing rules](../../.sych/rules.yaml) govern.

Choose the cause that removes the symptom. If two callers reconstruct retry eligibility because the interface exposes only timestamps, start with **API-01**, not also **RULE-01**. After moving the decision, would changing the cutoff still require two independent edits? Only that surviving counterexample warrants a second finding. Retire a diagnostic when its test no longer distinguishes the cases; merge entries that lead to the same decision. Never reuse an ID.

## MODEL — which values can exist?

**MODEL-01 · Contradictory phases (Void, VOID-06).** If independent flags allow a queued job with an active lease, put lease data only in the leased variant, as in [Job State](../../GLOSSARY.md#background-jobs). Keep independent preferences and read-only projections.

- **State owner:** trace claim and expiry; a queued job must expose no active lease. Retire the lead when construction rules exclude the combination.

**MODEL-02 · Lost distinction.** A lookup maps both failure and absence to `None`, so a caller cannot choose recovery. Keep absence inside a successful result and preserve the error. A search over an available list may genuinely have only hit and miss.

- **Lookup owner:** inject failure beside a miss; only the miss may trigger creation. Retire when callers can distinguish both or the contract has no failure path.

**MODEL-03 · Missing proof (Void, VOID-03).** A writer accepts raw input alongside a validation flag. Require the [opaque parsed value](../adr/0001-opaque-types-over-refined-types.md) instead. A transparent incoming wire record is not a validated value.

- **Boundary owner:** at the real writer, a parsed value must typecheck and raw input must fail with `FLICK-T003`, not a broken import. Retire once that boundary excludes the bypass.

## API — who has to coordinate the steps?

**API-01 · Incomplete operation.** Callers reconstruct when a retry is due because the module exposes data but not the decision. Offer the decision with an explicit clock input. Keep caller choice when schedules intentionally differ.

- **Interface owner:** try a second consumer just before and at the deadline; both must agree without copying the comparison. Retire when callers supply inputs, not the algorithm.

**API-02 · Forwarding layer.** A helper renames a primitive but leaves every argument, decision and dependency with the caller. Compare a direct call. Keep a boundary that hides representation, narrows authority or redacts failures.

- **Module owner:** trace success and refusal through both paths, including exposed types and effects. Withdraw if removing the layer leaks a dependency or loses a guarantee.

## RULE — what must change together?

**RULE-01 · Duplicate policy.** Two implementations independently encode one cutoff despite having the inputs they need. Derive both decisions from one rule. Equal numbers alone do not tie a session lifetime to a retry delay.

- **Policy owner:** vary the cutoff once and check both paths on either side, retaining different error presentations. Retire when one edit governs both or the policies can change independently.

## WORK — what runs or gets built?

**WORK-01 · Repeated search.** Each request key rescans the same rows. Compare a scoped index preserving the first match and request order. Keep a single bounded lookup when building the index costs more.

- **Query owner:** count row visits, index construction and probes on hits and misses; repeat a key against conflicting rows. Withdraw if the full workload shows no saving or changes which row wins.

**WORK-02 · Repeated construction.** Two projections of one response each decode the same immutable payload. Share the parsed value within that request. Keep independent reads when freshness or authority changes.

- **Decoder owner:** count decodes on valid and malformed input; preserve the first error and zero work on a bypass. Withdraw if sharing moves work before a guard or across scopes.

**WORK-03 · Unneeded tail.** A full filter supplies only its head. For a pure first-match question consider `List.find`. Keep the traversal for a report that owes every finding.

- **Algorithm owner:** compare visits with an early hit, a second hit and no hit; verify the first answer and any required effects. Retire when the tail has a consumer or is already skipped.

## FLOW — what decision does the branch express?

**FLOW-01 · Mechanical reconstruction.** A match unwraps and rebuilds the same result. Return it directly. Identical bodies need not be mechanical: [outbox classification](../../packages/void-bus/src/Void/Bus/Outbox.fl) blocks both `BlockNotDue` and `BlockReconciliation` explicitly. A wildcard would decide how to treat a future case by accident.

- **Branch owner:** compare payloads and errors, then consider a new variant. Withdraw if that addition must force a fresh decision.

**FLOW-02 · Eager alternative.** A fallback lookup passed as a value runs even on a hit. Move it into the missing case. Keep eager evaluation when both independent results are promised.

- **Caller:** trace the lookup on hit and miss; expect zero calls then one, not merely the right value. Retire when the unused path does no work or both calls are required.
