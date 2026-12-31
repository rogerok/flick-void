# Implementation Workflow (`flick-void`)

Use the [repository rules](../../AGENTS.md#start-here) for branch, privacy and publication permissions. A routine edit with a settled contract starts at [Step 1](#1-establish-the-contract-and-scope), even when tracked by an issue.

## 0. Grill the issue before coding (Mandatory for non-trivial tasks)

Before coding, stress-test every non-trivial task and any contract or architecture question with the owner (recommended: `/grill-me`). If such a question arises during the work, stop and return to Step 0 before writing more code.

- Read the [English issue specification](../../AGENTS.md#bilingual-github-issues-mandatory), referenced [Submit](../submit/) or [proposal](../decisions/) sections, [glossary](../../GLOSSARY.md) and [accepted ADRs](../adr/). Respect the [source boundaries](../../AGENTS.md#issues-proposals-adrs-and-glossary).
- For APIs, CLI ergonomics, test harnesses and module design, draw on [prior art](../../AGENTS.md#prior-art--design-references) within the [ecosystem boundary](../adr/0004-backend-and-contract-scope-over-flick-ui.md).
- Audit the pinned Flick `0.5.0` stdlib/runtime (`f3d9be1`) and `flick-ui` first before designing any abstraction so native primitives (`Stream`, `Queue`, `Effect.annotate_*`, `Layer`, `Scope`, `Http.*`) are reused and runtime gaps or upstream bugs are caught upfront.
- Do not wrap Flick primitives solely to rename them (`#53`); add a Void layer only when it enforces a missing domain, security, or isolation invariant while preserving concrete providers and exact `FLICK-E002`/`FLICK-E004` diagnostics.
- Walk through every unresolved design branch one question at a time (public signatures, error boundaries, target differences across JS/Go/VM, host limitations, and non-happy paths).
- Challenge ambiguous or overloaded terms against `GLOSSARY.md`.
- **Stop before implementation while any material decision is open.** Propose contract changes explicitly. A shorter implementation never authorizes changing a public signature, dropping a capability or changing a guarantee. Obtain owner approval; route `Void.Submit` proposals through the S0 integrator. Record decisions in the [bilingual issue](../../AGENTS.md#bilingual-github-issues-mandatory) and, when warranted, an ADR.

### When to record an ADR (`docs/adr/NNNN-slug.md`)

Never renumber [pre-code proposals](../decisions/) (№1–163); take the next free number for clarifications or superseding proposals. [ADRs](../adr/) record **accepted, implemented decisions**. Add a short numbered ADR (1 paragraph + optional `Considered Options` / `Consequences`) only when **all three** hold:

1. **Hard to reverse:** changing it later carries meaningful migration cost.
2. **Surprising without context:** a future reader will ask "why was it built this way?"
3. **Genuine trade-off:** real alternatives were weighed and rejected for concrete reasons.

If any of the three is missing, keep the decision in the issue or PR description instead of creating an ADR.

## 1. Establish the contract and scope

- Confirm the issue's scope and acceptance criteria. Agree on exclusive write paths and contract changes before parallel work, even in separate worktrees. `S1`–`S5` must use one pinned [S0 contract](../submit/S0.md) and edit only assigned paths. Only the `S0`/`S6` integrator edits shared contracts, manifests, lockfiles and app wiring.
- Write down the exact inputs, entry point, current behavior and independently justified expectation. Before coding, use the [author checklist](quality.md) to choose the distinguishing check. For [prose only](quality.md#worked-examples), check the reader's path instead of writing a runtime test.
- Whenever you define a new domain term or clarify an existing one, update `GLOSSARY.md` inline (1–2 sentence definition + `_Avoid_` synonyms, zero implementation details).

## 2. Pin the behavior with tests first

- Add the smallest failing test covering the target behavior (or reproducing a bug) before writing the fix/implementation, and confirm it fails for the intended reason.
- Pair happy paths with boundary and negative cases. Follow the [compile-fail](flick-testing.md#negative-compile-time-tests-proposal-160) and [race testing](flick-testing.md#deterministic-concurrency--race-testing) rules for type boundaries and event order.
- Never weaken tests, hide failures with skips or alter third-party RealWorld specs to pass. Follow the [independent expectations and snapshot rules](validation.md#keep-expectations-independent).

## 3. Implement across the owning layer

Put each rule in its owning layer. Never special-case a fixture or shim a mismatched contract. Follow the [Flick coding rules](flick-testing.md#flick-coding-rules) and [active Sych rules](../../.sych/rules.yaml):

- **VOID-01–03, VOID-06:** keep pure cores isolated from host and app models. Respect the lint, [opaque parsing](../adr/0001-opaque-types-over-refined-types.md) and lifecycle constraints in the coding rules.
- **[VOID-04](../../.sych/contracts/void-invariants.md#4-safe-write-outcomes--credential-isolation-void-04):** never automatically retry a write (`SendWrite` / `POST`) after `UncertainOutcome` or `CommittedWithoutPayload`. Keep auth tokens and other credentials out of model state, public cache/form keys (`SessionId` / `ViewerKey`), diagnostics and logs.
- **VOID-07:** audit `flick-lang/examples` and Flick's `sql.md` against Void's rules before borrowing. No catch-all optional `WHERE` predicates (`is_null $x || …`, `coalesce`), flat `Option` filters mixing `find`/`list`/`feed`, self-table `is_in` subqueries or multiplying `LEFT JOIN` + `GROUP BY` + `count`. The [SQL checker](../../scripts/check-sql-hygiene.py) reserves `packages/void-query/src/` as the only allowed prefix for `Sql.unsafe_query` and `Sql.unsafe_text`. Never add entries or increase counts in `LEGACY_BASELINE` (frozen for #32).
- **[VOID-08](../../.sych/contracts/void-08.md):** trace bounds and precision from text and parsing through arithmetic, DB parameters/columns and wire consumers on each target. Take the specified failure path **before** lossy narrowing, rounding or overflow.
- **[VOID-10](../../.sych/contracts/void-10.md):** preserve omitted fields on partial writes, distinguish explicit clearing and reject stale snapshots and settlements.

### Simplicity pass

After implementation and before validation, read the changed path from the caller through success and refusal, including tests and examples. This author pass is required for every code change. Use [Flick style](flick-style.md) and follow only relevant links:

1. **What can disappear?** Try deletion and reuse. Check [caller coordination](simplicity.md#api--who-has-to-coordinate-the-steps) and [duplicated rules](simplicity.md#rule--what-must-change-together). Don't move complexity into callbacks, tiny helpers, callers or explanations.
2. **Which steps depend on success?** Read the ordinary path in order. Check [branches and fallbacks](simplicity.md#flow--what-decision-does-the-branch-express): which first error stops work, and which effects must never run?
3. **What is exclusive?** Check [possible values](simplicity.md#model--which-values-can-exist). Could two phases coexist? Can callers distinguish absence from failure and parsed values from raw input?
4. **What must be reported together?** Before [skipping or sharing work](simplicity.md#work--what-runs-or-gets-built), check independent findings, required order and multiplicity. A verdict alone can hide a missing finding.
5. **Which input proves the difference?** Reuse the [Step 1 check](quality.md#test-the-observation) against the plausible mistake. Compare types, results, errors, effect order and work performed; see [worked examples](simplicity.md#worked-examples--void).

Make the simplifications now, keeping explicit decisions where clearer or necessary for the guarantee. Validate the final version. No separate report, line-count target or unrelated cleanup.

**Reversible advice (L1).** New tasks may use the merged advice; existing work, including #439/#440, keeps its assignment. The advice changes no approvals, checks or review policy. If following it loses a required refusal, hides an effect or adds a report to a routine edit, keep the guarantee and flag the concrete case in the normal handoff. Repository maintainers can revise or revert the harmful advice alone. Compare `AGENTS.md` and `docs/agents/` at pre-W1 `7567d8f00c1fb490a2ea95f756e7bcdcd91b786c` (same instructions as `63bd22a09f47ba4ef840d50185ba0bf1d3d322fd`).

## 4. Validate and run Sych review

- Before handoff or push, run all issue checks and every matching [validation matrix](validation.md) row by affected behavior, including public `///` examples and all declared targets. Follow the [Flick test command rules](flick-testing.md#running-flick-tests) and, for refactoring batches, the [epic gates](refactoring-epic.md#6-final-gate-and-handoff).
- Inspect the complete diff and run `git diff --check`.
- Before pushing, run local Sych review (`sych review --models cheap_go` or `./scripts/sych-pr-review.py <PR> --dry-run`). A dry run prevents publication, not model calls. Respect [permissions](../../AGENTS.md#start-here).
- Address **every finding and `UNKNOWN`** in the [automated PR review](../../.github/workflows/sych-pr-review.yml) (maintainers can request `/sych`). Fix real defects and verify the updated review after an authorized push. Explain false positives in the PR discussion rather than bending code. Report `coverage: PARTIAL` and other gaps explicitly, never as “no problems”.

Sych 0.3.0 uses [policy](../../.sych/config.yaml), [rules](../../.sych/rules.yaml) and [contracts](../../.sych/contracts/) from `main` (`target_tip`); a PR cannot weaken its own review. [VOID-09 and VOID-11–15](../../tests/sych-eval/q8.md) remain unpromoted, [ci.expected_reports](../../tests/sych-eval/ci.md) stays off and [reasoning_effort: max](../../tests/sych-eval/q10.md) remains NO-GO. The [review script](../../scripts/sych-pr-review.py) supports `--check-catalog` for OpenCode Go alias drift.

## 5. Report or hand off

Give evidence for each affected guarantee or state the exact gap and blocker. Include exact commands and results per target, including applicable JS runtimes, Hurl, Playwright and PostgreSQL. Name skipped or unavailable checks and why. Never mark an unrun or blocked check as passing. Keep the handoff concise:

```text
Task: #<issue> (<short title>)
Changes (files and behavior):
Affected guarantees (contracts, ADRs, glossary):
Checks (exact commands and results per target: JS / Go / VM / CI):
Not checked (reason and required follow-up):
Remaining risks:
```

For parallel handoffs (`S0`–`S6`), also name the branch/worktree, S0 contract version, owned paths, and any pending blockers.
