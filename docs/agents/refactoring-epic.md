# Refactoring Epic Agent Execution Playbook

How autonomous agents pick, batch, verify, and close sub-issues of Void and Conduit refactoring epics (currently [Epic #200](https://github.com/rogerok/flick-void/issues/200) — Part 2 for ongoing `#67` audit findings; [Epic #87](https://github.com/rogerok/flick-void/issues/87) is complete, and the same workflow applies to future numbered parts or other tracking epics via `--epic <number>`).

Read [AGENTS.md](../../AGENTS.md), [workflow.md](workflow.md), [flick-testing.md](flick-testing.md), and [validation.md](validation.md) alongside this playbook.

## 1. Inspect the live queue before starting

Run the queue helper first so you never guess issue readiness or collide with open PRs:

```sh
just epic-queue --epic 200
just epic-queue --epic 200 --only ready
just epic-queue --epic 200 --format json
```

(`just epic-queue` defaults to `--epic 200`; pass `--epic <number>` for any other tracking epic.)

Every open sub-issue of the target epic falls into one mutually exclusive bucket:

| Bucket | Meaning | Agent action |
|---|---|---|
| `READY` | Has `ready-for-agent`, zero open native `blocked_by` dependencies, no open PR claiming it | **Pick and implement** (batched by write scope below) |
| `IN_PR` | Already referenced by an open PR | **Skip** — do not duplicate work |
| `BLOCKED` | Has `ready-for-agent`, waiting on >=1 open native `blocked_by` issue | **Wait** until all listed blockers merge and close |
| `NEEDS_DECISION` | Labeled `needs-decision` (contract, API, observability, or licensing decision required) | **Stop — never implement** until `/grill-me` settles the decision and the owner swaps the label to `ready-for-agent` |
| `UNTRIAGED` | Newly filed by ongoing audit without `ready-for-agent` or `needs-decision` | **Triage first** (Section 5); do not silently implement |

Always read the canonical **English specification** (`<!-- lang:en:start -->` … `<!-- lang:en:end -->`) of every selected issue and skip the collapsed Russian `<details>` mirror.

## 2. Batch by exclusive write scope

To prevent merge conflicts and keep PR reviews coherent, group related `READY` issues that share a file or package into **one PR** that closes all included issues (`Closes #<n1>`, `Closes #<n2>`, …).

| Batch key (from `epic-queue`) | Exclusive write scope | Parallelism rule |
|---|---|---|
| `compile-fail` | `tests/compile-fail/**`, `scripts/check-compile-fail.py` | **Single owner at a time.** Never split `scripts/check-compile-fail.py` edits across parallel PRs. |
| `<pkg>:test` | `packages/<pkg>/test/**` (or `examples/conduit/<pkg>/test/**`) | Safe in parallel across different packages. Land before `<pkg>:src` optimizations when linked via `blocked_by`. |
| `<pkg>:src` | `packages/<pkg>/src/**` (+ matching package tests and `GLOSSARY.md` if scoped) | Safe in parallel across different packages once `<pkg>:test` guards merge. |
| `docs-root` | `README.md`, top-level documentation | Safe in parallel with package batches. |

Within a single batch PR, keep commits small and logical (Conventional Commits, e.g., `test(auth): ...`, `perf(auth-http): ...`) or one clean commit per coherent change. Never expand scope into `NEEDS_DECISION` or `BLOCKED` issues just because they touch the same file.

## 3. Branch, worktree, and privacy hygiene

- Always work in a **clean branch and worktree off fresh `origin/main`** (e.g., `git worktree add -b <type>/<batch-slug> ../flick-void-<slug> origin/main`).
- **Never** edit inside an active audit branch/worktree (such as `docs/audit-quality-restart`), and never touch, stage, or publish files under `docs/audit/<sha>/` or `docs/research/`.
- **Never** close `#67` audit-check issues or the parent tracking epic from sub-issue PRs — `#67` tracks reviews, while refactoring epics (`#200`, future parts) track fixes and improvements.
- **Never** copy private audit notes or unapproved private security details into public issues, PR descriptions, or commit messages.

## 4. Verification checklist by issue category

Use the [author checklist](quality.md) for the affected guarantees. The category checks below and full `just verify` before opening a PR or handing off still apply to refactoring-epic batches.

### `[testing]` — Unit and property tests
- Confirm each added test would **fail** under the exact bug/regression described in the issue (e.g., verify via a temporary unshipped mutation or independent trace assertion).
- Never print secrets/credentials in failure messages or add wall-clock timing thresholds.
- Verify on all declared targets:
  ```sh
  flick test --package <pkg> --forbid-only --warnings-as-errors --target vm
  flick test --package <pkg> --forbid-only --warnings-as-errors --target go
  flick test --package <pkg> --forbid-only --warnings-as-errors --target js
  ```

### `[testing]` — Compile-fail privacy & type-boundary guards
- Add an external fixture under `tests/compile-fail/<case-name>/` and register it in `scripts/check-compile-fail.py` with its exact `expected_code`:
  - `FLICK-T003` for raw-input / opaque type-boundary mismatches;
  - `FLICK-T001` for private-constructor access boundaries (e.g., `Void.Auth`, `Void.Auth.Jwt`, `Conduit.Server` opaque types).
- Fast iteration:
  ```sh
  python3 scripts/check-compile-fail.py --filter <case-name>
  python3 scripts/test_check_compile_fail.py
  ```
- **Mandatory isolated control:** temporarily expose the guarded constructor locally, confirm the new fixture compiles and `check-compile-fail.py` fails on that case, then revert the temporary edit completely (never commit it).
- Never weaken `FORBIDDEN_PREFIXES` (`FLICK-R`, `FLICK-S`, `FLICK-P`) or loosen existing `FLICK-T003` fixtures.

### `[docs]` / `[dx]` — Public docs and checked examples
- Add checked fenced Flick examples in `///` doc comments (keeping credentials redacted and policy explicit).
- Verify examples across all declared targets:
  ```sh
  just doc-check
  ```
  (runs `flick doc --package <pkg> --check-examples --warnings-as-errors` on VM, Go, and JS for portable packages and JS for `void-submit-ui`).
- For `README.md` / `GLOSSARY.md` edits, verify all relative links and commands exist in a clean checkout and run `git diff --check`.

### `[performance]` / `[memory]` / `[refactoring]` — Internal improvements
- Verify all blocking `[testing]` guards (`blocked_by`) are merged before changing production code.
- Gather the exact non-timing evidence required by the issue's DoD (e.g., element-visit counts across JS/Go/VM, warmed Go allocation comparison across sizes, or single schema decode verification) and report commands + numbers in the PR/handoff. Do not commit temporary probes or flaky timing assertions.
- Preserve public signatures, error semantics, wire format, redaction, and `VOID-01`–`VOID-08`, `VOID-10` invariants.

### `[bug]` / `[api]` / `[observability]` / `[packaging]` — Post-grilling changes
- Start only after owner decisions are settled via `/grill-me`, recorded in both EN and RU sections of the issue (and `GLOSSARY.md` / ADR if warranted), and the label is switched from `needs-decision` to `ready-for-agent`.
- Add a failing regression test first (Step 2 of `workflow.md`), migrate all workspace callers (including `examples/conduit/server/` if affected), and run every matching row of [validation.md](validation.md) (including `just conduit-api` if server code changes).

## 5. Triaging new sub-issues from ongoing audits

As audit reviews continue, new sub-issues will appear under the active refactoring epic (currently `#200`, or the next numbered part once it reaches 100 direct children) in the `UNTRIAGED` bucket (`just epic-queue --epic <number> --check-triage` flags them with exit code `1`):

1. Read the English spec (`<!-- lang:en:start -->` … `<!-- lang:en:end -->`).
2. If the change is unambiguous, preserves public contracts/APIs, and has concrete DoD:
   - Add label `ready-for-agent`.
   - Wire native GitHub `blocked_by` links if a test-guard issue should land before a performance/refactor issue.
3. If the issue explicitly asks for owner approval, changes a public signature/ADT/error channel, alters accepted inputs, or decides legal/packaging terms:
   - Add label `needs-decision` (never both `ready-for-agent` and `needs-decision`).

## 6. Final gate and handoff

Before opening a PR or finishing a turn:

1. Run `just verify` (covers `fmt`, `check`, VM/Go/JS/effect unit tests, `doc-check`, `check-compile-fail` + unit tests, `test_epic_queue`, and SQL hygiene).
2. Run `git diff --check` and inspect the full diff for stray probes, `test.only`, or unintended files.
3. Run local Sych review when available (`sych review --models cheap_go`) and address all findings / `UNKNOWN` obligations after PR Sych review.
4. Include `Closes #<n>` for every completed sub-issue in the PR description (never `Closes #67` or `Closes <epic>`), and hand off using the exact report template in [workflow.md](workflow.md).

## Proposal: source-only migrations

> **Trial only (#586). Today:** [Step 0](workflow.md#0-grill-the-issue-before-coding-mandatory-for-non-trivial-tasks), owner approval, [triage](#5-triaging-new-sub-issues-from-ongoing-audits) and [exclusive scope](workflow.md#1-establish-the-contract-and-scope) still govern. This grants no permission, changes no assignment and reopens no frozen contract.

**If adopted**, before API stability the owner could explicitly delegate a bounded source-only choice to the Coordinator under the [design trial](design.md#route-the-decision): renaming, changing signatures, moving modules or packages, or reshaping public ADTs. A rename still breaks source. Honor existing promises; infer no stability tier from a version or lack of local callers.

Show the same caller before and after, including refusal. Have an independent consumer demonstrate the gain, weigh it against migration cost and identify known clients and risks to unknown ones. Check the issue, [accepted ADRs](../adr/), tests and actual consumers: a private helper name may be incidental; a distinct error used for recovery is not. Keep the existing API if the benefit is unproven.

Stop and escalate to the owner for any behavior change, capability loss or material uncertainty. The same applies to changes in wire format, storage, protocol, security, reliability, delivery, idempotency, external dependencies, licensing or [ecosystem ownership](../adr/0004-backend-and-contract-scope-over-flick-ui.md).

One migration owner would coordinate a single cutover across all controlled callers, imports and exports, manifests, examples, docs, fixtures and tests. Secure the whole scope first, respecting integrator-only paths. Remove old paths without shims and [check the migration at the consumer](validation.md#proposal-checking-a-source-only-migration).
