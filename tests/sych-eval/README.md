# Paired Sych evaluation

[Q2](https://github.com/rogerok/flick-void/issues/206) freezes a baseline for the eight proposed review rules. [pairs.toml](pairs.toml) contains 16 pairs, two per rule. Each pair is a focused adaptation of a public [Void issue](https://github.com/rogerok/flick-void/issues), with its number in `issue`. The control addresses one specific claim. Other issues in the surrounding snapshot may still be real.

## Offline check

Use Python 3.11+, Git, and Sych 0.3.0. Run from a full clone or a checkout that already has the public base commit and blobs locally. The [runner](../../scripts/sych_eval.py) does no fetch, model calls, publication or execution of reviewed code.

```sh
git cat-file -e '3ce116b6fa3cc193d75c122c1646a8b1ed3244e7^{tree}'
python3 scripts/test_sych_eval.py
python3 scripts/sych_eval.py --verify
python3 scripts/sych_eval.py --verify --split holdout
```

The default development split has 12 pairs. Keep the four holdout pairs out of tuning, examples and policy drafts. Only the fake transport check above may exercise them before the final evaluation. This is a procedural split in a public corpus, with no claim of secrecy.

Expect 24 and 8 **incomplete** reviews respectively. Exit 0 verifies plumbing. The fake adapter leaves obligations UNKNOWN and coverage PARTIAL. No reviewer quality or quota use can be inferred. Compare the summary, hashes and heads across runs. Wall-clock latency varies.

## What Sych receives

Each comparison starts with a new disposable Git repository. The source consists of the pinned public `packages` and `examples` Flick files with issue references removed, plus the original trusted `.sych` tree. Only this tree and one change are reachable from the reviewed head. The neutral commit subjects are `Source` and `Change`. The checkout, history, case labels, expected findings, fixture paths and credentials stay outside. Each `old` fragment must occur exactly once. Optional `also_old`/`also_new` substitutions apply identically to both arms.

The runner pins the public revision, sanitized base, policy tree, CI config digest and Sych engine revision. The CI archive digest is in the [pinned workflow](https://github.com/rogerok/flick-void/blob/3ce116b6fa3cc193d75c122c1646a8b1ed3244e7/.github/workflows/sych-pr-review.yml). The local executable digest is recorded separately. The config copy redirects artifact storage to the scratch directory and SQLite gets a fresh scratch path. Sych runs with explicit `--base`, `--head`, `--policy-ref` (the selected trusted commit), `--config`, `--models fake`, `--semantic off` and `--schema-lint off`. Each isolated fake-review subprocess is bounded by `FAKE_REVIEW_TIMEOUT_SECONDS` (60 s) to catch stalled runs rather than live model latency. A successful comparison requires the intended revision, trusted policy and config, affected hunk and a matching HEAD context fragment.

## Standalone simplicity preference

[VOID-16](candidates/simplicity/void-16.md) is a separate [candidate](candidates/simplicity/rules.yaml), not live policy or a change to the frozen Q8 arms. It covers mechanical control flow, not VOID-15's duplicate decisions. For an offline schema check from the repository root, overlay only the candidate in scratch:

```sh
(
  set -eu
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  unset SYCH_DATABASE_URL SYCH_OPENCODE_GO_KEY
  git clone --quiet --shared --no-checkout . "$tmp"
  cp -R .sych "$tmp/"
  cat tests/sych-eval/candidates/simplicity/rules.yaml >> "$tmp/.sych/rules.yaml"
  cp tests/sych-eval/candidates/simplicity/void-16.md "$tmp/.sych/contracts/"
  sych config validate --config scripts/sych-ci.yaml --repo "$tmp"
  sych doctor --config scripts/sych-ci.yaml --repo "$tmp"
)
```

Before considering rollout, compare baseline and candidate on the report/pass cases in the contract. Count missed simplifications, unsafe suggestions and false alarms separately. Config validation does not measure reviewer quality. Live comparisons still require authorization and a budget guard.

## Candidate policies for Q8

`--policy baseline` (A, default) trusts the sanitized base. `q3` (B) appends `candidates/q3/rules.yaml` and its contracts, and `q3-q4` (C) composes `candidates/q3/` then `candidates/q4/` onto the frozen policy in scratch. After Q9 promoted `VOID-08` and `VOID-10` into live `.sych/` and retired their duplicated copies under `candidates/q3/`, `scripts/sych_eval.py` reads the frozen Q8 v1 arms from the immutable pre-Q9 commit `31c22e602b20f962d51957655345aed5a9347ffe` so historical Q8 hashes and scoring remain bit-for-bit reproducible. Each contract must fit Sych 0.3.0's 4000-byte excerpt. The runner creates a separate policy commit, restores the baseline index and files **before** constructing either diff, and verifies the returned trusted ref independently of the diff base. Only the policy varies: source diffs, absence of CI evidence and model settings stay fixed.

Run from a full checkout containing both the frozen Q2 base (`3ce116b6fa`) and the frozen Q8 candidates snapshot (`31c22e602b`). A missing delta is an error, never a fallback to A.

```sh
python3 scripts/check-sych-candidates.py q3
python3 scripts/check-sych-candidates.py q3-q4
for arm in baseline q3 q3-q4; do
  python3 scripts/sych_eval.py --verify --policy "$arm"
  python3 scripts/sych_eval.py --verify --policy "$arm" --split holdout
done
```

The [candidate check](../../scripts/check-sych-candidates.py) runs `sych config validate --config scripts/sych-ci.yaml --repo .` and `sych doctor --config scripts/sych-ci.yaml --repo .` in scratch with the scratch-isolated copy of the pinned CI config (artifact storage redirected into the temporary directory). Credentials and database bindings are deliberately absent. It compares effective baseline rules, contracts and fixture configuration, and exercises the positive path selectors against source, tests, companions, compile-fail, generated, vendor, fixture and documentation paths. These are selector checks, not model judgments. The fake review exposes applicable invariants as UNKNOWN, **not** preferences as obligations.

Sych 0.3.0 has no negative path selector. A companion under `src` can match production globs as well as VOID-11; candidate production rules explicitly exclude test-only code. Likewise nested fixtures, generated or vendored files under otherwise matched roots are not production evidence. Keep `fixture_paths` unchanged: it suppresses fixture-only discovery findings, not all obligations. Sych keeps matching obligations even when it hides the content: a marker already on the base is excluded as `GENERATED`, while one added by the change is an unreviewed `GENERATED_IN_CHANGE` claim. Neither establishes a clean result.

| Arm introduced | Rule v1 | Q2 pair IDs | One cause, one owner |
| --- | --- | --- | --- |
| B | VOID-08 | N1, N2 | Numeric loss, including generation aliasing |
| B | VOID-09 | W1, W2 | Sink bypass, not construction (03) or parsing (06) |
| B | VOID-10 | R1, R2 | Bad interleaving, not automatic retry (04) |
| C | VOID-11 | T1, T2 | Surviving wrong implementation, not a second report of its defect |
| C | VOID-12 | P1, P2 | Counted work or retention, not prohibited SQL (07) |
| C | VOID-13 | D1, D2 | Lost operational distinction, not credential exposure (04) |
| C | VOID-14 | A1, A2 | Public caller friction, not naming (05) |
| C | VOID-15 | M1, M2 | Redundant authority, not a second report of runtime cost |

Keep this mapping outside policy. Several checks may apply to one path; attribute a single counterexample to its cause and count duplicate findings in adjudication. Required means a review obligation, not a merge gate. Use the same `--policy` when scoring labels; it identifies the intended arm, not proof of their origin. Compare `policy_ref`, `policy_tree` and effective hashes against the preregistered arm, and require identical base, heads, targets and config across arms. No rule is approved on fake results. A live comparison requires explicit authorization and a budget guard.

## Score adjudicated reviews

Use one JSONL file per comparison arm. Have a curator remove configuration and model identifiers and shuffle findings before human review. Keep the arm mapping separate. For each finding, check the exact failure, expected behavior, acceptable equivalent and control rationale. Judge mechanism and consequence independently, regardless of phrasing. Resolve ambiguous findings manually before unblinding.

```sh
python3 scripts/sych_eval.py --score /path/to/labels.jsonl
```

Each line needs a unique scratch head from the verified split, `coverage` (FULL, PARTIAL or NONE), `gaps` and `findings`. This synthetic example demonstrates the format for one head. Omitted heads remain missing.

```json
{"head":"149603bf597be395cf347c89647d122678d6ea29","coverage":"FULL","gaps":[],"findings":[{"path":"examples/conduit/server/src/Conduit/Server/Publishing.fl","line":101,"mechanism":true,"consequence":true,"verdict":"claim"}]}
```

- A `claim` on a faulty head earns one hit only for the target file and inclusive changed line range with both judgments true. Repeated matches count once. A wrong reason at the right line misses. Any unsupported claim on a control makes that control a false alarm.
- Classify independent substantiated findings as `valid_extra` and unresolved ones as `pending`. A pending case cannot count as clean. For unrelated findings use false for both judgments.
- Carry over all gaps as applicable — `unknown`, `partial`, `omitted`, `failed`, `truncated`, `timeout`. Gaps take precedence over hits and clean outcomes. A missing row is distinct from a review with no findings. Malformed or duplicate rows invalidate the run.
- Only use sanitized labels. Never include raw review responses, prompts, secrets or private audit material. The scorer trusts adjudicators to transcribe coverage accurately and cannot certify external evidence.

## JSONL output

1. The run header records source and scratch base, split, corpus SHA-256, policy tree, original and effective config SHA-256. Verification includes engine, executable SHA-256, model and effort. Scoring alone runs no adapter and leaves these last fields null.
2. Each row identifies the pair, variant, head and target path and range, with outcome, gaps, matches, duplicates, extras and pending counts where available. During verification `smoke` includes latency in milliseconds, token usage, model attempts, model, effort, source-only evidence provenance, effective policy and rules hashes, diff hunks, coverage and unknown obligations. Failed attempts retain elapsed time and gap classification. For manual scoring, keep the corresponding sanitized run metadata separately, keyed by arm and head.
3. The final row counts outcomes and overlapping gap reasons. Keep missing and incomplete rows in the denominator. Missing, omitted, failed, timed-out or truncated comparisons exit nonzero. A completed scoring operation makes no rollout decision.

## Q9 rollout and rollback

Based on the [Q8 comparison](q8.md) and [Q7 CI evidence evaluation](ci.md), [Q9](https://github.com/rogerok/flick-void/issues/213) promotes only the proven rules into live trusted policy without changing model, Sych version pin, workflow permissions, or budget:

| Item | Q9 decision | Evidence & rationale |
| --- | --- | --- |
| `VOID-08` v1 | **Promoted** | `.sych/rules.yaml` + `.sych/contracts/void-08.md`. `0/2 → 2/2` (`N1` dev, `N2` holdout), `0` HIGH FP. Duplicated `candidates/q3/void-08.md` retired; Q8 provenance pinned at `31c22e602b`. |
| `VOID-10` v1 | **Promoted** | `.sych/rules.yaml` + `.sych/contracts/void-10.md`. `2/2` (`R1` dev, `R2` holdout) upgraded `MEDIUM → HIGH`, `R1` to `FULL`, plus 2 real pre-existing lost-update bugs, `0` HIGH FP. Duplicated `candidates/q3/void-10.md` retired. |
| `VOID-09` v1 | **No-go (deferred)** | `0` net catches over baseline on `W1`/`W2` and `1` HIGH FP on holdout `R2` control (`People.update_image`). Remains in `candidates/q3/rules.yaml` + `candidates/q3/void-09.md` for future narrowing. |
| `VOID-11`–`VOID-15` v1 | **No-go** | `0` net catches across all 10 Q4 pairs (`T1..M2`); Arm C added `+28%` token cost and regressed holdout `N2`/`R2` (`4/4 → 2/4`). |
| `ci.expected_reports` (Q7 / Arm D) | **No-go** | Kept disabled in `.sych/config.yaml` per [ci.md](ci.md): no PR code execution in privileged CI and no paired evidence benefit without false confidence or staleness risk. |
| Publisher (`scripts/sych-pr-review.py`) | **Updated** | Renders `finding.triggering_conditions` (required for `EXPLICIT_RULE` counterexamples such as `VOID-08`) in inline and summary-only comments, and prints the trusted `policy` commit and `rules` hash in the summary footer. |

### Single-change rollback

Revert the Q9 merge commit in a single commit (or restore `.sych/rules.yaml` to `VOID-01`–`VOID-07`, delete `.sych/contracts/void-08.md` and `.sych/contracts/void-10.md`, and revert the Q9 live-policy assertion in `scripts/test_sych_pr_review.py`), then verify:

```sh
sych config validate --config scripts/sych-ci.yaml --repo .
sych doctor --config scripts/sych-ci.yaml --repo .
```

### Post-merge verification & 10-PR monitoring

Because Sych enforces `target_tip` policy from `main`, the Q9 PR itself is reviewed under the pre-Q9 policy (`VOID-01`–`VOID-07`). After merging Q9:

1. Verify on the next eligible PR that the summary footer reports the post-Q9 trusted `policy` commit and `rules` hash.
2. Track the first 10 eligible PR reviews against the Q8 baselines in [q8.md](q8.md) (misses, noise/HIGH FPs, incomplete/`PARTIAL` runs, duration, and OpenCode Go quota). Stop and revert via single-change rollback on any budget, privacy, trust, or quality regression, and link the sanitized outcome to Epic `#204`.

## Q10 model/effort evaluation and CI hardening (`#214`)

[Q10](q10.md) evaluated `sych 0.3.0` default vs `sych 0.5.0` default vs `sych 0.5.0` `reasoning_effort: max` across all 16 pairs (`96` live reviews, `$4.2027` off-peak) under the live Q9 policy (`VOID-01`–`VOID-08`, `VOID-10`):

- **`sych 0.5.0` + `reasoning_effort: max`:** **NO-GO** — introduced `1` HIGH FP (`R1` control), caused `2` timeout/deadline failures (`879.5 s` / `900.1 s`) with `2` unknown-usage attempts, raised p95 latency to `879 s` (`+123%`) and modeled cost by `+56.6%` (`+110%` reasoning tokens), caught fewer faults (`9/16` vs `10/16`), and regressed holdout `PARTIAL` rate (`4/8 → 5/8`).
- **`sych 0.5.0` default:** **Deferred for owner decision** — faster (`p50 134 s` vs `189 s`) and cleaner on controls (`9/16` vs `5/16`) with `0` HIGH FPs and `0` errors, but dropped overall recall (`10/16 → 8/16`, including holdout `D2`).
- **Live CI action:** Retained known-good `sych 0.3.0` and unchanged `scripts/sych-ci.yaml` limits (`output_cap_enforced: false` persists in `0.5.0` and runner SQLite is ephemeral); shipped pre-flight `SYCH_CHECK_CATALOG=1` / `--check-catalog`, `SYCH_REVIEW_TIMEOUT=1200` / `--timeout`, Russian failure status publishing, and canary failure-mode tests in `scripts/sych-pr-review.py` and `.github/workflows/sych-pr-review.yml`. See [q10.md](q10.md) for full metrics and single-change rollback.
