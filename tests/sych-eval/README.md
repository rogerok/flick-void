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

Each comparison starts with a new disposable Git repository. The source consists of the pinned public `packages` and `examples` Flick files with issue references removed, plus the original trusted `.sych` tree. Only this tree and one change are reachable. The neutral commit subjects are `Source` and `Change`. The checkout, history, case labels, expected findings, fixture paths and credentials stay outside. Each `old` fragment must occur exactly once. Optional `also_old`/`also_new` substitutions apply identically to both arms.

The runner pins the public revision, sanitized base, policy tree, CI config digest and Sych engine revision. The CI archive digest is in the [pinned workflow](https://github.com/rogerok/flick-void/blob/3ce116b6fa3cc193d75c122c1646a8b1ed3244e7/.github/workflows/sych-pr-review.yml). The local executable digest is recorded separately. The config copy redirects artifact storage to the scratch directory and SQLite gets a fresh scratch path. Sych runs with explicit `--base`, `--head`, `--policy-ref` (the sanitized base), `--config`, `--models fake`, `--semantic off` and `--schema-lint off`. Each isolated fake-review subprocess is bounded by `FAKE_REVIEW_TIMEOUT_SECONDS` (60 s) to catch stalled runs rather than live model latency. A successful comparison requires the intended revision, trusted policy and config, affected hunk and a matching HEAD context fragment.

For Q3/Q4, create a separate trusted policy ref in scratch containing the proposed rules and contracts. Keep source base and head IDs fixed and verify provenance against the selected policy ref. Q2 accepts only the baseline. A future live comparison requires explicit authorization and a budget guard.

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
