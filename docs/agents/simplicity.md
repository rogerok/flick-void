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

## Worked examples — Void (inactive)

These public cases are excluded from blind evaluation. The shortcuts below are hypothetical, not findings against the linked code.

**Reproduce from the workspace root** with Flick 0.5.0 (`f3d9be1`):

`flick test --offline --package void-auth-jwt --forbid-only --warnings-as-errors --target vm --filter 'SESS04'`

Substitute each package and filter below, one filter per run. Repeat with `--target go`, `--target js` (default `rt`) and `--target js --runtime effect` in place of `--target vm`. Check that the named cases ran. [The workspace](../../flick.toml) runs the unfiltered tests and doc checks in `just verify`. `just doc-check` alone typechecks the public examples on VM, Go and JS; it does **not** assert their results.

### JWT · MODEL-02 — absent is not malformed

**Wrong:** discard version parsing errors and default to stateless claims. **Instead:** [Conduit's `verify_token_id`](../../examples/conduit/server/src/Conduit/Server/Session.fl) uses a stateless strategy. In [Jwt](../../packages/void-auth-jwt/src/Void/Auth/Jwt.fl), verify the signature before decoding the payload. Only an omitted `ver` selects stateless claims; a present integer must parse as a Token Version. The public `compare_checks` example shows why inspecting claims alone cannot replace a versioned strategy.

**`void-auth-jwt` · `SESS04`** — [JwtTest](../../packages/void-auth-jwt/test/Void/Auth/JwtTest.fl), `#121` and `composes with Session.stateless`:

- At `1700000000`, signed claims for `"42"` expiring at `1700000300` without `ver` yield stateless claims. With explicit `ver: null`, both strategies return `Err Malformed`. Even after expiry, `verify_hs256` reports `Malformed` for that signed payload; corrupt its signature at the original time and expect `Tampered`. The `zero ver` case also rejects a present but invalid integer.
- With the same unexpired versioned token and clock, advancing the account version changes `Ok 11` to `Err Superseded`. These checks distinguish refusals, not how many times the payload was decoded.

### Proto · WORK-03 — one field can break two rules

**Wrong:** stop at the first mismatch per field. **Instead:** the [OrderItem example](../../packages/void-proto/src/Void/Proto.fl) needs only a compatibility verdict, but callers inspecting the [report](../../packages/void-proto/src/Void/Proto/Compatibility.fl) need independent name, type and cardinality findings. Project a verdict *after* collecting them.

**`void-proto` · `Void.Proto.Compatibility`** — [SchemaAndCompatTest](../../packages/void-proto/test/Void/Proto/SchemaAndCompatTest.fl):

- `safe additive evolution`: field 1 keeps `id` and widens `ProtoInt32` to `ProtoInt64`. Expect `Compatible` and a `CompatibleTypeChange` for 1.
- `rejects field rename`: field 1 changes from `count` to `total_count` **and** from `ProtoInt32` to `ProtoSInt32`. Expect `Incompatible` containing both `FieldRenamed` and `IncompatibleFieldType` for 1. Other fields change too; a failing verdict alone proves neither finding. Membership assertions do not establish order or uniqueness.

### Outbox · FLOW-01 — a plan is not a stored transition

**Wrong:** count an `Ack` as soon as the handler returns and move to the next row. **Instead:** in [relay_batch](../../packages/void-bus/src/Void/Bus/Outbox.fl), keep the decision in `commit_planned_delivery`. Count the planned outcome only when the store accepts the transition. A stale transition blocks that partition, not the whole batch. The public `run_sample_relay` shows the call with empty stores; use populated stores to observe delivery.

**`void-bus`** — [OutboxTest](../../packages/void-bus/test/Void/Bus/OutboxTest.fl), two filters:

- `UncertainOutcome halts partition`: let `pay-1` return `UncertainOutcome`. Expect calls `["pay-1", "pay-3"]`, then `[]` even at `99999.0`. Read back `NeedsReconciliation` for `pay-1`. Explicit `mark_reconciled_ack` returns an `Acknowledged` entry; repeating it with the old snapshot returns `Err StaleTransition`. The next batch calls only `pay-2`.
- `concurrent stale transition`: during `race-1` the handler attempts a competing retry transition, then returns `Ack`. Expect `["race-1", "race-3"]`, one stale conflict, one FIFO block and only one acknowledgement. This checks handler order and the report, **not** the winning row's stored status or every internal store call. Neither in-memory test proves database durability.

### Submit · MODEL-02 — the same draft can have two attempts

**Wrong:** settle against the model captured at dispatch or match just the form and revision. **Instead:** [Conduit's `on_submit_msg`](../../examples/conduit/app/src/Conduit/App/Coordinator.fl) passes the current model to [Core.update](../../packages/void-submit-core/src/Void/Submit/Core.fl). Match the full active `AttemptRef`, including Command Generation.

**`void-submit-core`**, two filters:

- [`T09: resubmitting unchanged draft`](../../packages/void-submit-core/test/Void/Submit/CoreTest.fl): after a confirmed refusal, resubmit `same-draft` without editing. Deliver generation 1's `Accepted` while generation 2 is submitting: identical model, `[]`. Deliver generation 2's `Accepted`: `Editing`, empty draft and exactly one `ApplyCommitted` with `out:fresh-gen-2`.
- [`deferred SendWrite`](../../packages/void-submit-core/test/Void/Submit/CoreExamplesTest.fl) exercises the public deferred delivery pattern. `hello` produces `ApplyCommitted` with `saved:hello`; after `ContextReset` and a new edit, the old reply leaves `fresh-note` and the entire model unchanged with `[]`. These are emitted commands, not executed writes. Retried reads reuse the write attempt and need [separate read correlation](../adr/0003-non-interrupting-mvu-runner-and-read-reconciliation.md).

### Minimal test · FLOW-02 — observe the verifier

**Wrong:** check only the returned attempt. A second verification with its result discarded would pass. **Instead:** keep the [public `with_method` call](../../packages/void-auth/src/Void/Auth.fl), replace password processing with a recording verifier and use a fresh trace per input.

**`void-auth` · [`with_method skips verifier`](../../packages/void-auth/test/Void/AuthTest.fl)** — `None` gives `Absent` and `[]`; `Some AcceptInput` gives `Accepted SessionCookie alice` and `[AcceptInput]`; `Some RejectInput` gives `Rejected BadApiKey` and `[RejectInput]`. The nonempty traces catch a silent recorder. This tests one method, not [fallback across methods](flick-testing.md#inactive-proposal-simplify-setup-without-losing-evidence).
