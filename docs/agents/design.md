# Proposal: choosing a design

> **Trial only (#584).** The [workflow](workflow.md), including [Step 0](workflow.md#0-grill-the-issue-before-coding-mandatory-for-non-trivial-tasks) and [exclusive scope](workflow.md#1-establish-the-contract-and-scope), governs today. Neither this proposal nor the linked [review](review.md) and [migration](refactoring-epic.md#proposal-source-only-migrations) trials change approvals, checks or existing assignments.

Start with a caller and a refusal. In [SchemaAndCompatTest](../../packages/void-proto/test/Void/Proto/SchemaAndCompatTest.fl), a caller can retire `legacy` by reserving both its number and its name. Reserve just one and the caller must see `RemovedFieldWithoutReserve`. Which decision could lose that distinction?

## Route the decision

Use the highest consequence, not the file count. If the decision grows, stop **before** crossing the boundary. Raise the class with the Coordinator, revisit Step 0 and renegotiate exclusive paths and ownership before resuming.

- **S — local edit.** No new algorithm, interface or guarantee. No design report.
- **M — algorithm.** From M up, the Author briefly compares two materially different approaches. Try deletion first: what disappears, or which required result prevents it? Two spellings of one algorithm count once.
- **L — public interface or architecture.** Add an independent design and retain the alternative and rationale for the choice.
- **XL — changed guarantee.** Stop for the owner's decision before code. Keep the L comparison; an ADR is only for an accepted, implemented decision meeting the [ADR criteria](workflow.md#when-to-record-an-adr-docsadrnnnn-slugmd).

For **L and XL**, give a fresh Designer the requirements, constraints and public consumers, not the Author's solution. Capture their design before revealing the proposal or patch. Note what they saw and when; if already exposed, use a fresh Designer or leave the independent comparison open. Only then inspect internals and assess migration.

For an ambiguous interface, ask a fresh consumer to sketch the edit from public types and docs alone. Try a realistic next change that still compiles when wrong: for a rollback from v2 to v1, which type goes first? The [direction check](validation.md#proposal-checking-a-source-only-migration) should catch anyone treating v1 as the starting point.

For M and above, the Coordinator selects or combines options within approved scope before implementation. Compare leverage (decisions removed from callers), locality (where the next rule changes), effects including forbidden calls, and work including setup. Sketches and a [distinguishing check](quality.md#test-the-observation) can settle this without building both designs.

## Try four cases

Give another Designer just these changes to the [compatibility checker](../../packages/void-proto/src/Void/Proto/Compatibility.fl). Ask where to stop, who decides and what comparison would count.

1. Clarify a local binding in a test without changing its assertions.
2. Replace repeated [field scans](../../packages/void-proto/src/Void/Proto/Schema.fl) with an index. The two options offered are a direct index lookup and the same call in a pipeline.
3. While clarifying local names, decide to replace the public predicate's positional inputs with a named record.
4. Change the retirement check from “both reservations” to “either” in one line.

**Compare routes:** 1 stays S. For 2 (M), reject the syntax pair; compare deleting the index and scanning directly with building it once, counting construction and lookups on small and wide schemas while retaining all findings. In 3, stop at S → L before touching the signature; reopen scope and seek the independent design. In 4, even an unchanged signature hides a protocol change: number alone would now suffice. Stop at XL for the owner.

## When advice hurts

If a trial hides a refusal, moves coordination to callers or adds paperwork to S, stop using that advice. Give the Coordinator the counterexample in the ordinary handoff. Maintainers can narrow or retire the offending advice and its links without changing the workflow or reopening assigned work.
