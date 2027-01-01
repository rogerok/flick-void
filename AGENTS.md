# Working on Void (`flick-void`)

Void is a Flick backend and shared-contract framework targeting Go, Flick VM and JS. These instructions apply throughout the repository. Read the nearest area guide or `AGENTS.md` before editing there.

## Start here

Follow the [implementation workflow](docs/agents/workflow.md) for every task. For issues, read the [English specification](#bilingual-github-issues-mandatory) first.

- **Routine change:** start with [scope](docs/agents/workflow.md#1-establish-the-contract-and-scope) and the [author checklist](docs/agents/quality.md). For code, [test first](docs/agents/workflow.md#2-pin-the-behavior-with-tests-first).
- **Non-trivial issue or contract question:** stop at [Step 0](docs/agents/workflow.md#0-grill-the-issue-before-coding-mandatory-for-non-trivial-tasks) (`/grill-me`) before coding. Resolve open decisions with the owner.
- **Refactoring epic:** first run `just epic-queue --epic <number>` and follow the [playbook](docs/agents/refactoring-epic.md) for eligibility, exclusive batches, privacy and extra checks.

Before editing, inspect the branch, working tree and other worktrees. Use a dedicated branch off fresh `origin/main` unless explicitly directed otherwise. Never overwrite or clean someone else's work. **Do not commit, push, publish or merge unless explicitly requested.** Never publish private plans, notes or unapproved security details.

## Repository map

- [ADR-0004](docs/adr/0004-backend-and-contract-scope-over-flick-ui.md) defines ownership. `flick-lang` owns the language, runtimes, stdlib and low-level HTTP/SQL/RPC. `flick-ui` owns UI, rendering, routing, forms, widgets and UI tools. Do not build competing UI, HTML, HTMX or Datastar layers here. Void owns backend architecture, shared contracts, thin server-side SSR integration and the optional UI-agnostic reliable-write core. `packages/void-submit-ui` is temporary until #57.
- [Void.Submit](docs/submit/README.md) is complete (#1–8); [T01–T12](docs/submit/acceptance.md) remain the regression baseline for [s0-v4](docs/submit/S0.md). See the [module roadmap](docs/modules.md) and epics #9–14 for future slices.

## Issues, Proposals, ADRs, and Glossary

GitHub issues define scope and acceptance. Align public names with the [glossary](GLOSSARY.md) and check [accepted ADRs](docs/adr/). Treat [proposals](docs/decisions/) and research notes as context, not proof. Verify claims against this checkout and Flick 0.5.0 (`f3d9be1`). Follow the [numbering and ADR criteria](docs/agents/workflow.md#when-to-record-an-adr-docsadrnnnn-slugmd).

## Prior Art & Design References

Draw on [Loco.rs](https://loco.rs/docs/tutorials/your-first-app/) for lifecycle, routing, workers, CLI and request tests; [Lustre](https://hexdocs.pm/lustre/) for pure MVU; [Phoenix](https://hexdocs.pm/phoenix/) for contexts, middleware and realtime; Ecto for changesets and repositories; Laravel for tooling; and [old Void](https://bondiano.github.io/void-old/) for modularity. Adapt patterns to Flick's types and effects and Void's [invariants](.sych/rules.yaml).

## Bilingual GitHub Issues (Mandatory)

Read only the canonical English specification (`<!-- lang:en:start -->` … `<!-- lang:en:end -->`). Skip the collapsed Russian mirror.

When creating or updating any issue or epic, keep both versions in sync in the same issue using the [template](.github/ISSUE_TEMPLATE/task.md). Use a concise English title with a short Russian summary in parentheses. After the English section, put the translation between `<!-- lang:ru:start -->` and `<!-- lang:ru:end -->` in `<details>` with `<summary>По-русски</summary>`, blank lines after the summary and before `</details>`, and no “Русская версия” heading.

## Keep the implementation simple

Before writing Flick code or tests, read [Flick style](docs/agents/flick-style.md) and [Flick testing](docs/agents/flick-testing.md). Use the [simplicity pass](docs/agents/workflow.md#simplicity-pass) before validation.

## Preserve the contracts

Follow [ownership](docs/agents/workflow.md#1-establish-the-contract-and-scope) and [implementation rules](docs/agents/workflow.md#3-implement-across-the-owning-layer), including SQL, numeric and overlapping-write guarantees.

## Commit messages

- Use Conventional Commits for every commit: `<type>[optional scope][!]: <summary>`.
  Examples: `feat(submit): handle uncertain write outcome`, `test(binding): reject whitespace-only comments`.
- Allowed types: `feat`, `fix`, `docs`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`.
- Write a concise English summary in the imperative, without a trailing period.

## PR flow and Sych review

Follow [Step 4](docs/agents/workflow.md#4-validate-and-run-sych-review) and the [validation matrix](docs/agents/validation.md) for checks, review and unresolved findings.

## Finish and hand off

Use [Step 5](docs/agents/workflow.md#5-report-or-hand-off) for evidence, gaps and risks by target.
