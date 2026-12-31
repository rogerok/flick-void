# Proposal: reviewing a change

> **Trial only (#585), not an extra gate.** Use the [current workflow](workflow.md), including [Step 4](workflow.md#4-validate-and-run-sych-review). The [design trial](design.md#route-the-decision) describes the classes, not an approval path.

Start with what a caller can no longer do or distinguish. A [Compatibility Report](../../GLOSSARY.md#protocol-buffers-proto) can still say `Incompatible` after losing a finding.

## Who looks at what?

These are responsibilities, not five required workers. The **Coordinator** sets the question and assigns independent work within scope. The **Author** owns the change, self-check and responses. For L and XL the **Designer** develops an independent option [before seeing the solution](design.md#route-the-decision).

**S** keeps the self-check and ordinary review, with no new report. For **M and above**, a **Reviewer** independent of the Author examines the change in two passes. Split the passes between reviewers for consequential L or XL changes. Start with fresh contexts and the contract, callers and diff, not someone else's verdict. Vary models only for a specific blind spot and within existing permissions.

1. **Correctness.** Trace success and refusal. Which reachable input breaks a guarantee? Show expected versus actual results, effects or lost capabilities. A proven defect needs evidence, not a proposed patch.
2. **Design.** Try removing a step or responsibility. For actionable [simplicity advice](simplicity.md), name the cause, a concrete alternative, its benefit, the guarantee it preserves and a check that distinguishes them. Taste alone is not a finding.

For a new abstraction, public surface growth, state coordination, a disputed trade-off or **any XL**, a **Challenger** tries to disprove the choice. A reviewer can do this. Name the strongest counterexample or simpler option tried and why it fails if there is no finding. No quota.

## Resolve and stop

The Author explains each fix, rejection or alternative with evidence. No automatic acceptance or votes. Start with the guarantee, try the counterexample, compare realistic callers and costs, then seek an independent assessment. Keep the current design if the options are equivalent. The Coordinator settles in-scope trade-offs; unresolved questions and changes to guarantees go to the owner.

Review the full change first. After fixes, recheck findings and affected paths for regressions. Use a third round only for material issues. Stop and escalate unresolved work with the evidence; a round limit never waives a defect, required check or review obligation.

## Try the distinction

Give a fresh reviewer three notes about [field comparison](../../packages/void-proto/src/Void/Proto/Compatibility.fl): “I prefer pipelines”; “extract the rename branch into a helper with identical decisions, callers and work”; “the patch returns on a rename, skipping the type check.” Ask which require action and what happens if the last issue survives round three.

The first is taste. With no demonstrated gain, keep the current branch in the second. For the third, [the rename case](../../packages/void-proto/test/Void/Proto/SchemaAndCompatTest.fl) changes field 1 from `count` to `total_count` **and** from `ProtoInt32` to `ProtoSInt32`. Losing `IncompatibleFieldType` while keeping `FieldRenamed` is a defect even though the verdict remains `Incompatible`. Stop and escalate if unresolved. [Retire advice](design.md#when-advice-hurts) that obscures this distinction.
