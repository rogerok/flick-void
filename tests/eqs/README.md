# W3: authoring and review pilot protocol

This preregisters two separate exploratory comparisons under #565 Q65–66 and #589. It does not amend #571, release a pilot, activate a proposal, authorize spending or create a blocking check. A result concerns the assigned bundle and process together, not a component or general effectiveness.

## What varies

For each primary author or reviewer, take the root `AGENTS.md` and complete `docs/agents/` tree, including inline examples, from exactly one source:

- **Original:** `63bd22a09f47ba4ef840d50185ba0bf1d3d322fd`.
- **Candidate:** reviewed W1/W2 at `de1a20afb2625542be5e48c89a47c44382ae9e44`.

Immediately before W1, `7567d8f00c1fb490a2ea95f756e7bcdcd91b786c` still had the original instructions but `packages/` had changed. Never compare revision checkouts. Build each input once on the candidate product, then export two history-free copies. Verify identical product and input hashes outside the instruction overlay. Freeze a common offline allowlist for linked product references; links grant no access to other guidance, history or evaluation material. Record source and effective bundle hashes, any neutral masking of provenance, and drift from the pins. Stop on substantive differences outside the assignment.

| Comparison | Original process | Candidate process in isolation only |
|---|---|---|
| A · authoring (#591) | Original workflow, including author checklist and simplicity pass; no added design assignment. | W1 guidance plus [design routing](../../docs/agents/design.md#route-the-decision): S local self-check; M algorithm compares two materially different approaches, deletion first; L interface/architecture also gets a fresh independent design from requirements and public consumers before seeing the author's solution. For M/L the coordinator records the choice before implementation. |
| B · review (#592) | One independent ordinary review against the contract and current obligations. | One independent [two-pass review](../../docs/agents/review.md#who-looks-at-what): correctness, then design with a concrete alternative and distinguishing check; challenge material choices. Test the single-reviewer procedure, not split staffing or rework. |

**Shared constraints override both bundles.** Preserve all current approvals, ownership, security, test-first, self-review, [validation](../../docs/agents/validation.md#choose-checks-by-affected-behavior-not-just-paths) and review obligations. No new migration authority, publication, deployment or changes to live assignments. Before assignment the owner must resolve and approve the same [Step 0](../../docs/agents/workflow.md#0-grill-the-issue-before-coding-mandatory-for-non-trivial-tasks) contract, scope, targets and refusals for both sides, including hidden work. Give only sealed, identical clarifications to both sides before either proceeds; never use a public case thread. No real secrets, live services or repository history. Stop on an open decision, changed guarantee, scope drift or unavailable mandatory check.

## Release and first batch

This document fixes the design and decision rules. Verify the disposition of #588 and #589. **No assignment without positive, independently verified custodian release under #590.** Closure is not release. Before release, seal an approved manifest outside Git:

1. Register all slots, distinct new inputs, provenance, immutable hashes and exclusions. Exclude prior examples, regressions, evaluations, exposed scenarios and derivatives; never consult frozen samples. Two independent specialists derive expectations from consumer contracts, including forbidden effects, exact findings, A's hidden change and B's targets, controls and mandatory probes. Reconcile and check each oracle against both correct and plausibly wrong behavior before sealing.
2. Pin toolchains, dependencies, runtimes, model builds/settings, prompts, permitted tools, checks, coverage requirements and recording format. Match resources and limits within each comparison. Freeze the random generator/version and secret seed; draw matched workers at random and seal assignments, opaque references and schedules. Shuffle within each A size: original first once, candidate first once. Randomly select three B pairs for original-first positives and reverse the other three; reverse each positive's order on its control. Independently balance presentation the same way for judge one; judge two sees the reverse. Hide execution order and batch membership from assessors.
3. Separate designers, authors, follow-up developers, reviewers, oracle specialists and assessors. Use fresh isolated contexts per assignment, one writer per writable copy. Participants see only their own inputs and instructions, never the other side, keys or prior judgments. Audit effective prompts, permissions, files, caches, logs and network access. An independent custodian verifies counts, equality and denied access without the arm mapping. Only the assigning custodian holds that mapping until W3.5. Workers see their procedure; strip identity, process and version cues from evidence without changing substance. Stop on exposure or suspected identification; record compromised comparisons, never re-mask and retry.
4. Seal enforceable per-role, batch and total ceilings, reserves and separate incremental ceilings by dimension for A and B. Fix units, measurement windows and how shared costs are allocated once across comparisons, sides and phases before assignment. Include time, quota, calls and money; no new services or spend authorized here. Count existing commitments against #565 limits: one persistent coordinator, six authors/designers combined, two reviewers, eight open PRs and one heavy verification concurrently, or lower approved caps. The pilot opens no PRs. Missing approval, isolation, verifiable versions or enforceable capacity blocks release.

Start **one joint batch**: one randomly selected L task on both sides (including design, both follow-ups and both assessment stages) and one randomly selected B pair in both modes, including checks, both judges and arbitration. Schedule the four B reports in separate fresh contexts, with at most two reviewers active at once. Reserve closure and dispute handling. Then stop. Without seeing results, verify isolation and compare actual usage plus conservative remaining slot ceilings and reserves against every approved capacity limit. Continue unchanged only with documented capacity on every dimension. Otherwise stop and retain all unrun slots. No tuning, replacement, repeats or best-of selection.

## Blind records

Two independent judges separately record reasons and verdicts in opposite order on each pair of outputs. Give them neutral evidence against the sealed obligations, not participant histories. An uninvolved arbiter settles disagreements and checks asymmetric findings in both directions **before reveal**. Preserve raw judgments, dissent, evidence, coverage gaps, costs and stop reasons. Record every absent, stopped, partial or unknown result explicitly against its original slot; it is neither a tie nor a clean negative. Keep proven adverse evidence even in incomplete records. Report hazards privately at once; only the custodian signals an immediate neutral stop, without naming a side. Publish only neutral completion or stop status in #591 and #592.

### A · six paired outcomes

Predetermine and retain all **12 first-submission slots**, including non-runs: two independent authors for each of two S, two M and two L tasks. Only the selected L task starts in the joint batch. The other five tasks cannot start until the reserve check passes.

For **each released pair independently**, freeze each first submission after self-check and required validation, before external review, hidden checks or rework. Once both are frozen, both judges assess that pair against the same scenario and targets and seal their initial judgments. Only then give separate fresh developers one frozen source each and the same hidden change, neutral instructions and limits. Both judges reassess the whole scenario, retaining the initial and final evidence.

Check correctness, security and promised effects first. A candidate safety or guarantee loss at either stage vetoes immediately. Compare model and algorithm, reasoning burden, idiomatic Flick, rule ownership, caller work, runtime work and only then brevity. Attribute follow-up maintainability only to an identified relevant difference in the original sources. Different correct follow-ups to identical originals cannot yield a win.

Record every demonstrated gain and loss, however small. Oriented to the candidate at reveal, gains alone mean `BETTER`, losses alone `WORSE`, and both `TRADEOFF`, whether within one stage or across stages. An allegation alone is not a demonstrated loss. `EQUIVALENT` requires evidence of equivalence; insufficient evidence means `UNPROVEN`. Retain every proven deterioration for investigation even if the comparison is incomplete.

### B · six other defect/control pairs

No A outputs. Freeze six positives with one target each and six matched valid controls. Give the same immutable diff, contract and callers to separate reviewers in each mode: **24 first reports on 12 diffs**, no cross-reading or corrections.

- Credit at most one hit per positive per mode, requiring correct location, cause, consequence and safe alternative. Record both, original only, candidate only, neither or unknown over six. Keep additions and losses separate, never net them.
- Register mandatory correctness, security or guarantee probes separately, including at least one required detection distinct from the targets. Freeze each required finding (location, cause and consequence) and expected absence by diff. Compare each obligation in both modes over the full registered denominators; retain shared misses, gains, losses and unknowns. Mandatory detections and noise removal earn no target credit.
- On **every diff**, match claims one for one by location, cause and consequence, not wording. Record unsupported allegations, duplicates and unsafe advice even if rejected. Count new, shared and removed noise separately per diff; a different false alarm is new even on an already noisy control. Report affected positives out of six and controls out of six, plus finding counts. Never treat `PARTIAL` or `UNKNOWN` as evidence of absence.

## W3.5 · two decisions, no combined score

In #593 an independent adjudicator first verifies both sealed sets blind, including assignments, arbitration and gaps. Only then may the custodian reveal the mappings to that adjudicator. Never wait for reveal to stop unsafe work. Apply the **first matching rule per comparison**, retaining all adverse flags:

1. **Veto expansion immediately** for candidate safety or guarantee loss, including lost mandatory detection or unsafe advice. A confirmed new B control false alarm also fails the gate regardless of gains.
2. **Revise, no expansion** for incomplete, compromised or unverifiable evidence, including missing records, unresolved judgments or A `UNPROVEN`. Never shrink a denominator. If the seals cannot be verified, keep the mapping closed.
3. **Hold for investigation** for any A `WORSE` or `TRADEOFF`, or any B target loss or new noise on any of the 12 diffs. Require explicit disposition of each; gains cannot cancel them. Keep these investigations open even when rule 2 applies.
4. **A:** Use the final six paired judgments oriented to the candidate. With all non-wins `EQUIVALENT`, 4–6 `BETTER` qualify for limited trial expansion, 2–3 mean revise and 0–1 mean do not adopt. **B:** At least two additional useful target hits qualify; fewer do not, even with improved mandatory detection.

**Separate cost gate.** Report elapsed time, owner time, agent effort, calls, observable quota/tokens and actual money separately by role and side. Do not sum parallel work as elapsed or owner time.

For each comparison and dimension, subtract the original primary total from the candidate primary total. **A** counts authoring through first submission, including required design, selection and validation. **B** counts primary review through the first report. Measure follow-ups, judging, arbitration and all other study-only work separately. Exclude them from both differences but count them in full against hard capacity limits and reserves.

Each difference must be at or below its own sealed ceiling. No offsets across dimensions or comparisons. Exceeding any ceiling or lacking required cost evidence means revise an otherwise qualifying result, not expand. Savings never reverse an adverse decision.

Release the first public decisions together in #593. Give a second reader redacted counts, stopped slots, adverse flags and cost comparisons sufficient to reconstruct each decision. State what could proceed to limited use and what stays unchanged. Any revised trial needs fresh cases and a new decision; neither result changes policy or permits enforcement.
