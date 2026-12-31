# Working on Void (`flick-void`)

Void is a type-safe backend and shared-contract application framework written in **Flick**, targeting **Go**, **Flick VM**, and **JS** (for portable cores and shared contracts), with thin server-side integration for **`flick-ui`**.
These instructions apply throughout the repository. Read the nearest area doc or `AGENTS.md` (if present) before editing there.

## Start here

- Follow [docs/agents/workflow.md](docs/agents/workflow.md) for every task — including **Step 0: pre-implementation grilling** (`/grill-me`) before coding a non-trivial issue.
- Use the [author checklist](docs/agents/quality.md) before coding to name the guarantee, a plausible wrong implementation and an independent check. At handoff, give the evidence or exact gap.
- Read [Flick style](docs/agents/flick-style.md) and [Flick testing](docs/agents/flick-testing.md) before writing Flick code or tests.
- Use the [validation matrix](docs/agents/validation.md) to select checks by affected behavior, not just edited paths.
- When working on a refactoring epic (currently [Epic #200](https://github.com/rogerok/flick-void/issues/200); [Epic #87](https://github.com/rogerok/flick-void/issues/87) is complete), run `just epic-queue --epic <number>` and follow [docs/agents/refactoring-epic.md](docs/agents/refactoring-epic.md) (pick only `ready-for-agent` issues with zero open native `blocked_by` dependencies; skip `needs-decision`).
- Align public names with [GLOSSARY.md](GLOSSARY.md) and check accepted ADRs in [docs/adr/](docs/adr/).
- First vertical slice **`Void.Submit`** is complete ([docs/submit/README.md](docs/submit/README.md), [docs/submit/acceptance.md](docs/submit/acceptance.md), Epic `#1`, sub-issues `#2`–`#8`, contract `s0-v3`). Its `T01`–`T12` checks remain the regression baseline. The next slice is not chosen yet; see roadmap epics `#9`–`#14`.
- Inspect the current branch and working tree before editing. Treat existing changes and other worktrees as someone else's work; do not overwrite or clean them.
- Local research notes and architectural proposals (`docs/decisions/`) are design context, not proof of what is implemented. Verify claims against this checkout and the pinned Flick 0.5.0 revision (`f3d9be1`). Do not publish private plans or notes.
- **Ecosystem boundary ([ADR-0004](docs/adr/0004-backend-and-contract-scope-over-flick-ui.md)):** `bondiano/flick-lang` (language, stdlib, low-level `http`/`sql`/`rpc`, runtimes) → `bondiano/flick-ui` (shipped as Flick's `ui` package: MVU runtime, `Ui.Node`/`Ui.Html`, DOM/SSR/hydration/native hosts, `Ui.Router`, `Ui.Form`, `Ui.Kit`, `Ui.Store`/`Ui.Query`, `ui-test`, UI devtools) and `rogerok/flick-void` (backend architecture, security, policies, data/SQL, domain operations across REST/OpenAPI/MCP, realtime channels, jobs/bus, lifecycle, backend/fullstack `scenario` testing, safe server-side `flick-ui` SSR integration, and the optional UI-agnostic reliable-mutation core `void-submit-contract`/`void-submit-core`). Do not build competing UI/HTML/HTMX/Datastar renderers, client routers, form widgets, or UI devtools in Void; `packages/void-submit-ui` is a temporary pre-MVU Flick `0.5.0` adapter scheduled for retirement in `#57`.

## Repository map

| Area | Location |
|---|---|
| Domain glossary (ubiquitous language) | `GLOSSARY.md` |
| Accepted Architecture Decision Records (ADRs) | `docs/adr/0001-*.md` … |
| Architectural proposals (№1–163, pre-code context) | `docs/decisions/01-contract-data.md` … `07-repo-tests.md` |
| Module roadmap (originally 38 domains; scoped by ADR-0004) | `docs/modules.md` |
| `Void.Submit` slice plan & acceptance | `docs/submit/README.md`, `S0.md`–`S6.md`, `acceptance.md` |
| Agent workflow, author checklist, Flick testing, validation & refactoring-epic playbook | `docs/agents/` (`workflow.md`, `quality.md`, `flick-testing.md`, `validation.md`, `refactoring-epic.md`) |
| Sych repository review policy & invariant rules | `.sych/config.yaml`, `.sych/rules.yaml`, `.sych/contracts/` |
| PR review, compile-fail & SQL hygiene check automation | `scripts/`, `.github/workflows/` |

## Issues, Proposals, ADRs, and Glossary

- **GitHub Issues** track *what* to implement next and its acceptance criteria. Always **grill** open design branches (`/grill-me`) before starting code on a non-trivial issue.
- **`docs/decisions/`** holds pre-code architectural proposals (№1–163). Never renumber existing proposals; assign the next free number when clarifying or superseding one.
- **`docs/adr/`** records accepted, implemented decisions — create a numbered ADR (`0002-slug.md`, etc.) sparingly, only when a decision is **hard to reverse**, **surprising without context**, and the result of a **genuine trade-off** (e.g. [ADR-0001](docs/adr/0001-opaque-types-over-refined-types.md)).
- **`GLOSSARY.md`** defines canonical domain terms and `_Avoid_` synonyms (zero implementation details). Update it inline whenever a domain term is resolved.

## Prior Art & Design References

Do not reinvent wheels from scratch — freely borrow proven APIs, implementation patterns, module layouts, testing helpers, and developer ergonomics from these reference frameworks, adapting them idiomatically to Flick's type/effect system and Void's invariants:

| Reference | What to borrow |
|---|---|
| **[Loco.rs](https://loco.rs/docs/tutorials/your-first-app/)** | Fullstack Rust DX: `AppContext`, app lifecycle hooks/initializers, controllers & routing ergonomics, background workers, CLI tasks, generators, `doctor`, and in-process request testing harnesses |
| **[Lustre (Gleam)](https://hexdocs.pm/lustre/)** | Pure MVU state-machine patterns (`Model` / `Msg` / `update` / `Effect`) for portable cores such as `Void.Submit.Core` (UI rendering, HTML, and SSR belong to `flick-ui`) |
| **[Phoenix (Elixir)](https://hexdocs.pm/phoenix/)** | Domain contexts, router & plug/middleware pipelines, realtime channels & presence |
| **Ecto / Laravel / [Void (Janet)](https://bondiano.github.io/void-old/)** | Typed changesets & repositories (Ecto), CLI/dev tooling (Laravel), package modularity & extension points (old Void) |

When adopting a pattern from a reference framework, preserve Void's rules (`.sych/rules.yaml`, `GLOSSARY.md`, `ADR-0001`): keep pure cores portable across JS/Go/VM, follow **Parse, don't validate** with `opaque` types, model lifecycles as explicit ADT state machines rather than `Option`/`Bool` flag bags (`VOID-06`), and keep effects explicit.

## Bilingual GitHub Issues (Mandatory)

Every GitHub issue and epic in `rogerok/flick-void` carries **two versions**:

1. **Reading issues:** always read the **English specification** (delimited by `<!-- lang:en:start -->` … `<!-- lang:en:end -->`) as the canonical task specification. Skip the collapsed Russian `<details>` block (`<!-- lang:ru:start -->` … `<!-- lang:ru:end -->`) to avoid wasting context tokens.
2. **Creating or updating issues:** always keep both versions in sync inside the same issue, following [.github/ISSUE_TEMPLATE/task.md](.github/ISSUE_TEMPLATE/task.md):
   - Title: concise English title with a short Russian summary in parentheses, e.g. `[S1] Pure submission core (Чистое ядро отправки)`.
   - Top section: English specification inside `<!-- lang:en:start -->` … `<!-- lang:en:end -->`.
   - Below: Russian mirror for the human owner collapsed inside `<details><summary>По-русски</summary> … </details>` (within `<!-- lang:ru:start -->` … `<!-- lang:ru:end -->`), with blank lines after `</summary>` and before `</details>` so Markdown renders cleanly. Do not add a `"Русская версия"` heading.

## Keep the implementation simple

- Prefer the clearest complete solution, not the fewest lines. Delete unnecessary work first, then reuse an existing domain operation or Flick primitive. Do not copy a verbose pattern just because it is nearby.
- Keep the ordinary path linear. Use `match` for real decisions, not mechanical unpacking and repacking. Do not trade nested matches for nested callbacks or split functions just to satisfy lint.
- Add a helper, type or extension point only for a current responsibility: a rule, a boundary, meaningful reuse or a step the reader can name. Keep opaque types, explicit effects, error distinctions, security checks and checked examples.
- Before validation, run the [simplicity pass](docs/agents/workflow.md#simplicity-pass) on every code change. This is an author requirement, not a line-count gate.

## Preserve the contracts

- **Reproduce first, assert expected behavior:** reproduce a bug and add a regression test before fixing it. Assert the independently justified expected behavior, not merely agreement between JS, Go, and Flick VM — backend agreement alone can preserve the same bug twice.
- **Keep pure Flick portable:** keep core logic in pure Flick without unnecessary foreign JS/Go bindings, and never couple pure cores to UI, JWT, DB, or specific app models.
- **No shortcuts to pass checks:** do not weaken tests, leave `test.only`/`test.skip` in commits, loosen lint thresholds, add compatibility shims around mismatched contracts, or modify third-party RealWorld specs merely to get a green run. Propose contract changes explicitly (through the `S0` integrator for `Void.Submit`).
- **No catch-all SQL or unreviewed upstream copy-paste (`VOID-07`):** never write `(is_null $x || col == $x)`, `coalesce`-based optional `WHERE` predicates, flat `Option`-field filter bags mixing `find`/`list`/`feed`, self-table `is_in` subqueries, multiplying `LEFT JOIN` + `GROUP BY` + `count`, or `Sql.unsafe_query`/`Sql.unsafe_text` outside `packages/void-query/src/`. Never copy patterns from `flick-lang/examples` or Flick `sql.md` into Void without auditing them against `.sych/rules.yaml`, and never add entries to or increase counts in `LEGACY_BASELINE` in `scripts/check-sql-hygiene.py` (frozen exclusively for `#32`).
- **Numeric boundaries & overlapping writes (`VOID-08`, `VOID-10`):** check bounds/precision per supported target **before** narrowing, rounding, or arithmetic overflow (`VOID-08`, `.sych/contracts/void-08.md`), and preserve omitted fields under partial updates while rejecting stale reads/settlements (`VOID-10`, `.sych/contracts/void-10.md`).
- **Respect exclusive write scopes:** for parallel tasks (`S1`–`S5`), edit only your assigned write scope against one pinned `S0` contract version. Only the `S0`/`S6` integrator edits shared contracts, manifests, lockfiles, and app wiring.
- **Inspect generated diffs & proposals:** review snapshot or generated-file changes before accepting them; never replace expected outputs with observed output without a contract reason. Never renumber existing architectural proposals in `docs/decisions/`; assign the next free number when clarifying or superseding one.
- **Git safety:** do not commit, push, publish, or merge unless explicitly requested.

## Commit messages

- Use Conventional Commits for every commit: `<type>[optional scope][!]: <summary>`.
  Examples: `feat(submit): handle uncertain write outcome`, `test(binding): reject whitespace-only comments`.
- Allowed types: `feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`.
- Write a concise English summary in the imperative, without a trailing period.

## PR flow and Sych review

1. Work on a dedicated branch off a fresh `origin/main` (unless explicitly asked otherwise).
2. Before pushing, run the required checks from [docs/agents/validation.md](docs/agents/validation.md), and optionally run a local Sych check (`sych review --models cheap_go` or `./scripts/sych-pr-review.py <PR> --dry-run`).
3. PRs are reviewed automatically by Sych (`0.3.0`) via `.github/workflows/sych-pr-review.yml` (and manually via `/sych` comment from maintainers; `--check-catalog` guards against OpenCode Go alias drift, and `reasoning_effort: max` remains NO-GO per [tests/sych-eval/q10.md](tests/sych-eval/q10.md)). Repository policy lives in `.sych/config.yaml` and `.sych/rules.yaml` (`VOID-01`–`VOID-08`, `VOID-10`; `VOID-09` and `VOID-11`–`VOID-15` remain unpromoted per [tests/sych-eval/q8.md](tests/sych-eval/q8.md); `ci.expected_reports` stays off per [tests/sych-eval/ci.md](tests/sych-eval/ci.md)) on `main` (`target_tip`); PRs cannot weaken their own policy.
4. Address every finding and `UNKNOWN` obligation in the Sych summary:
   - **Real defect:** fix it, push, and verify the updated review.
   - **False positive / noise:** do not bend code to silence the reviewer; explain why in the PR discussion.
   - **Incomplete coverage (`coverage: PARTIAL`) or gaps:** list them explicitly in your report — never present them as "no problems".

## Finish and hand off

Run the checks for every affected area, not just the edited files. In your final handoff report:
- summarize the change and affected guarantees;
- list exact commands and outcomes per target (**JS**, **Go**, **Flick VM**);
- list skipped or unavailable checks with reasons — **never call unrun checks passing**;
- state remaining risks and limitations honestly.
When sharing work between parallel agents, agree on file ownership and contract changes first; a separate worktree does not prevent design conflicts.
