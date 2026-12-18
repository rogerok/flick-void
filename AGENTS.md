# Agent Instructions (`flick-void`)

Void is a type-safe fullstack framework written in **Flick**, targeting **Go + JS** and **Flick VM + JS**.

## Bilingual GitHub Issues (Mandatory)

Every GitHub issue and epic in `rogerok/flick-void` carries **two versions**:

1. **Reading issues:** always read the **English specification** (delimited by `<!-- lang:en:start -->` … `<!-- lang:en:end -->`) as the canonical task specification. Skip the collapsed Russian `<details>` block (`<!-- lang:ru:start -->` … `<!-- lang:ru:end -->`) to avoid wasting context tokens.
2. **Creating or updating issues:** always keep both versions in sync inside the same issue, following `.github/ISSUE_TEMPLATE/task.md`:
   - Title: concise English title with a short Russian summary in parentheses, e.g. `[S1] Pure submission core (Чистое ядро отправки)`.
   - Top section: English specification inside `<!-- lang:en:start -->` … `<!-- lang:en:end -->`.
   - Below: Russian mirror for the human owner collapsed inside `<details><summary>По-русски</summary> … </details>` (within `<!-- lang:ru:start -->` … `<!-- lang:ru:end -->`), with blank lines after `</summary>` and before `</details>` so Markdown renders cleanly. Do not add a `"Русская версия"` heading.

## Development Workflow

- Active first vertical slice: **`Void.Submit`** (`docs/submit/README.md`, `docs/submit/acceptance.md`, Epic `#1`, sub-issues `#2`–`#8`).
- Respect exclusive write scopes for parallel tasks (`S1`–`S5`). Only the `S0`/`S6` integrator edits shared contracts, manifests, lockfiles, and app wiring.
- Architectural proposals live in `docs/decisions/01-contract-data.md` through `07-repo-tests.md`. Never renumber existing proposals; assign the next free number when clarifying or superseding a proposal.
- Test pure core logic deterministically across **JS, Go, and Flick VM** (controlled event ordering, no timers). Never treat a skipped target as supported.

## Code Review with Sych

- PRs are reviewed automatically by Sych (`0.3.0`) via `.github/workflows/sych-pr-review.yml` (and manually via `/sych` comment from maintainers).
- Repository policy lives in `.sych/config.yaml` on `main` (`target_tip`); PRs cannot weaken their own policy.
- Before pushing locally, run `sych review --models cheap_go` (or `./scripts/sych-pr-review.py <PR> --dry-run`):
  - Fix real defects and re-run review.
  - Do not bend code to silence a false positive; explain why in the PR description.
  - Report `coverage: PARTIAL` and open `UNKNOWN` obligations honestly — never summarize them as "no problems".
