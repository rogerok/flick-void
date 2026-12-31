# Implementation Workflow (`flick-void`)

Modeled after `bondiano/flick-lang/docs/agents/compiler-workflow.md` and adapted for `flick-void`, combining pre-implementation grilling, domain modeling (`GLOSSARY.md` + `docs/adr/`), test-first implementation, and Sych PR review.

## 0. Grill the issue before coding (Mandatory for non-trivial tasks)

Before writing code for a GitHub issue (especially `S0`–`S6` or any contract/architecture task), stress-test the task with the owner (recommended: `/grill-me`):

- Read the issue's **English specification** (`<!-- lang:en:start -->` … `<!-- lang:en:end -->`), the referenced `docs/submit/` or `docs/decisions/` sections, [GLOSSARY.md](../../GLOSSARY.md), and existing ADRs in [docs/adr/](../adr/).
- When designing APIs, CLI ergonomics, test harnesses, or module shapes, actively draw on our prior-art references in `AGENTS.md` (**Loco.rs**, **Lustre (Gleam)**, **Phoenix**, **Ecto**, **Laravel**, old **Void**) rather than inventing unfamiliar abstractions from scratch.
- Audit the pinned Flick `0.5.0` stdlib/runtime (`f3d9be1`) and `flick-ui` first before designing any abstraction so native primitives (`Stream`, `Queue`, `Effect.annotate_*`, `Layer`, `Scope`, `Http.*`) are reused and runtime gaps or upstream bugs are caught upfront.
- Do not wrap Flick primitives solely to rename them (`#53`); add a Void layer only when it enforces a missing domain, security, or isolation invariant while preserving concrete providers and exact `FLICK-E002`/`FLICK-E004` diagnostics.
- Walk through every unresolved design branch one question at a time (public signatures, error boundaries, target differences across JS/Go/VM, host limitations, and non-happy paths).
- Challenge ambiguous or overloaded terms against `GLOSSARY.md`.
- **Do not write implementation code while material design branches remain open.** Record settled decisions back into the issue (keeping both EN and collapsed RU sections in sync) and, if warranted, into a new ADR.

### When to record an ADR (`docs/adr/NNNN-slug.md`)

`docs/decisions/` holds pre-code architectural proposals (№1–163). `docs/adr/` records **accepted, implemented decisions**. Add a short numbered ADR (1 paragraph + optional `Considered Options` / `Consequences`) only when **all three** hold:

1. **Hard to reverse:** changing it later carries meaningful migration cost.
2. **Surprising without context:** a future reader will ask "why was it built this way?"
3. **Genuine trade-off:** real alternatives were weighed and rejected for concrete reasons.

If any of the three is missing, keep the decision in the issue or PR description instead of creating an ADR.

## 1. Establish the contract and scope

- Inspect the branch, working tree, and existing worktrees; never overwrite or clean someone else's changes.
- Confirm your exclusive write scope (for `S1`–`S5`, stay strictly inside the S0-assigned paths; never edit shared contracts, manifests, or lockfiles unless you are the `S0`/`S6` integrator).
- Write down the exact inputs, entry point, current behavior, and independently justified expected behavior.
- Before coding, use the [author checklist](quality.md) to name the guarantee, a plausible wrong implementation and an independent test oracle.
- If a new domain term is resolved, update `GLOSSARY.md` inline (1–2 sentence definition + `_Avoid_` synonyms, zero implementation details).

## 2. Pin the behavior with tests first

- Add the smallest failing test covering the target behavior (or reproducing a bug) before writing the fix/implementation, and confirm it fails for the intended reason.
- Pair happy-path cases with boundary and negative cases (including negative compile-time tests for type boundaries like `T12`, asserting the exact diagnostic code/cause).
- Reproduce concurrency/ordering races (`T07`, `T09`, `T10`, `T11`) via controlled event delivery order, never timers.

## 3. Implement across the owning layer

- Put the logic in the layer that owns the rule; never special-case a test fixture or add a compatibility shim around a mismatched contract.
- Follow [docs/agents/flick-testing.md](flick-testing.md) and the Sych invariants in [.sych/rules.yaml](../../.sych/rules.yaml):
  - `opaque type` + `parse -> Result` for form/domain boundaries requiring custom errors or multi-field invariants, with `refined type` reserved for single-base primitives where `SchemaError` suffices ([ADR-0001](../adr/0001-opaque-types-over-refined-types.md));
  - **Parse, don't validate & explicit ADT state machines (`VOID-06`):** parse untrusted inputs once into `opaque` domain types (not transparent `type alias` or bare `String`) and model multi-phase lifecycle/async/reconciliation state as sum types (`type ... = ... | ...`) instead of correlated `Option`/`Bool` flags or before/after boolean diffing;
  - **SQL hygiene & query separation (`VOID-07`):** never write catch-all `is_null $x || ...` or `coalesce` optional `WHERE` predicates, flat `Option`-field filter bags mixing `find`/`list`/`feed`, self-table `is_in` subqueries, multiplying `LEFT JOIN`×`GROUP BY`+`count`, or `Sql.unsafe_query`/`Sql.unsafe_text` outside `packages/void-query/src/`; never expand `LEGACY_BASELINE` in `scripts/check-sql-hygiene.py`, and always audit patterns borrowed from `flick-lang/examples` against Void's invariants;
  - **Numeric boundaries (`VOID-08`):** trace external text, parsers, intermediate arithmetic, DB parameter/column widths, and wire consumers per target (**JS**, **Go**, **Flick VM**) and take the contracted failure path **before** any lossy conversion or wraparound (`.sych/contracts/void-08.md`);
  - **Overlapping partial writes & stale settlements (`VOID-10`):** preserve omitted fields on partial updates, distinguish omission from explicit clearing, and guard against stale snapshots or replies overwriting newer confirmed state without automatic write retries (`.sych/contracts/void-10.md`);
  - no `let assert` and no weakened `[lint]` thresholds in `flick.toml`;
  - keep functions within default Flick 0.5.0 lint limits (`<= 60` lines, nesting `<= 4`, complexity `<= 10`, `<= 4` params);
  - no `foreign` declarations or UI/DB/JWT imports in pure core packages;
  - no automatic write retry on `Uncertain` outcomes and no tokens in state/logs.

### Simplicity pass

Required after implementation and before validation. Read the changed path from the caller through success and refusal, including tests and examples. Apply [Flick style](flick-style.md) to the code you touched:

1. What can disappear? Remove unused flexibility, forwarding steps and repeated decisions. Prefer a direct call or a standard operation where it expresses the same rule.
2. Can a reader follow the ordinary case in order? Flatten mechanical branches. Keep meaningful alternatives visible. Check that complexity did not just move into callbacks, tiny helpers, the caller or a long explanation.
3. What would the shorter version lose? Recheck the Step 1 guarantee and the distinguishing case: types, first error, short-circuiting, effect order and work performed. Keep the explicit version when it makes the decision clearer or protects the guarantee.

Make the simplifications now, then validate the final version. No separate report or unrelated cleanup.

## 4. Validate and run Sych review

- Run every matching row of [docs/agents/validation.md](validation.md) across all declared targets (**JS**, **Go**, **Flick VM**), always passing `--forbid-only` to `flick test`.
- Check doc examples (`flick doc --check-examples`) when public modules ship `///` examples.
- Review the complete diff and run `git diff --check`.
- Run local Sych review before pushing (`sych review --models cheap_go` or `./scripts/sych-pr-review.py <PR> --dry-run`), then address every finding and `UNKNOWN` in the PR's automated Sych review.
- Do not commit, push, publish, or merge unless explicitly requested.

## 5. Report or hand off

Give evidence for each affected guarantee or state the exact gap and blocker. Keep the final report concise and factual. Never mark an unrun or blocked check as passing.

```text
Task: #<issue> (<short title>)
Changes (files and behavior):
Affected guarantees (contracts, ADRs, glossary):
Checks (exact commands and results per target: JS / Go / VM / CI):
Not checked (reason and required follow-up):
Remaining risks:
```

For parallel handoffs (`S0`–`S6`), also name the branch/worktree, S0 contract version, owned paths, and any pending blockers.
