# Q6 · Sych review budget

**Q8 live evaluation allowance is zero runs ($0).** Keep the current CI settings.
The pinned route ignores both proposed output controls, and there is no verified
cross-run guard. These calculations grant no billing or deployment permission.
Q8 can prepare comparisons offline. Defer the live token experiment until the
controls actually change requests and admission, even if a model upgrade lands.

## Reproduce offline

Use Python 3.11+ and the pinned Sych 0.3.0 at the repository root.
The renderer checks the exact [baseline](sych-ci.yaml) before emitting YAML.
Only the two output fields vary. The files are scratch inputs for validation.

```sh
set -e
python3 scripts/test_sych_budget.py
python3 scripts/sych_budget.py
scratch=$(mktemp -d)
for k in 24 48 96; do
  python3 scripts/sych_budget.py --config "$k" > "$scratch/$k.yaml"
  sych config validate --config "$scratch/$k.yaml" --repo . >/dev/null
done
```

[Policy](../.sych/config.yaml), launcher, workflow and server config are unchanged
between the epic baseline `3ce116b6` and this check at `b55b5067`.

## Observed workload

[Review workflow](../.github/workflows/sych-pr-review.yml), 2026-12-19 through
2026-12-26 inclusive, UTC, sampled on Dec 27. Use this read-only query to
recheck run counts. Artifacts expire after 14 days.

```sh
gh api --paginate 'repos/rogerok/flick-void/actions/workflows/sych-pr-review.yml/runs?created=2026-12-19..2026-12-26&per_page=100' \
  --jq '.workflow_runs[] | [.id,.event,.created_at,.run_attempt,.conclusion,.run_started_at,.updated_at,.head_branch,.head_sha] | @tsv'
```

* 88 workflow runs include 26 skipped comment triggers and 62 PR events on 38
  branches. The 61 successful runs yielded reports for 38 distinct PRs. One run
  was cancelled. There were 62 distinct branch/head pairs, so we count 24
  further heads as a proxy for synchronize events. The run list lacks the exact
  action subtype. Sum `run_attempt` across PR events to include 3 extra reruns,
  giving 65 potential review jobs, including cancelled work.
* Daily PR events were 2, 0, 4, 7, 13, 6, 9 and 21. The busiest five consecutive
  hours contained 13 events. The Monday–Saturday portion had 60 events plus
  two extra attempts by creation date. Reruns may actually execute later.
  Workflow elapsed time from `run_started_at` to `updated_at` for the latest
  successful attempts (n=61) was 684 s p50, 933 s p95, 938 s max.
* The 61 final reports had 908 model attempts, 52 with unknown usage. Recorded
  sums were 16,469,776 input and 6,791,404 output tokens including 6,206,970
  reasoning. Reports showed $6.677897 reference usage and zero known extra
  charges. Unknown costs on 52 attempts, prior reruns, cancelled work and
  other clients preclude a billing total.
* Output exceeded 24k on 56 reports, 48k on 48 and 96k on 33. On 54 reports
  output exceeded 4k times attempts. 43 reports were PARTIAL. 131 of 382
  obligations were UNKNOWN, affecting 601 unit references across 1,116 scope
  units. A referenced unit may still have other checks. 21 reports mentioned
  a deadline in unresolved questions. The reports lack a reliable per-attempt
  breakdown of truncated or invalid replies, repairs and quota denials.
  Sych's `quota_attempts` counts a settlement category, not denials.
  Do not convert missing counts to zero or attribute partial coverage to output.

To reconstruct the aggregates while retained, page through
`GET /repos/rogerok/flick-void/actions/artifacts` and join
`workflow_run.id` to the PR run IDs above. Select `sych-review-pr-*`, count
distinct artifact names for PRs and expect exactly one bundle per successful
run. Read only the ZIP member `review.json` in memory from
`GET /repos/rogerok/flick-void/actions/artifacts/{id}/zip`. Never execute,
extract or publish artifact contents. If data has expired or changed, give the
available denominator. Use `review_result` fields as follows.

* Sum `usage_summary` counters once per run, including `cost.known`,
  `cost.reference_estimate` in micro-USD and `cost.unknown_cost_attempts`.
  Ignore `by_rule` and count all coverage values. For each token column sort
  and select ranks 16, 31 and 58 of 61. The p25/p50/p95 input, output and
  reasoning counts appear in [the calculator](sych_budget.py). Model attempts
  were 9/12/31 at those ranks.
* Count `coverage == PARTIAL` and per-report obligations with `status == UNKNOWN`.
  Union their `review_unit_ids` **within** each report before summing. The
  scope denominator sums lengths of `scope_manifest.units`. Count a deadline
  mention once if any `unresolved_questions` item contains “deadline” ignoring case.

## Planning assumptions

Prices and model IDs come from the [Go catalog](https://opencode.ai/inference/go/v1/models)
on Dec 27. The [Go windows and usage API](https://opencode.ai/docs/console/go/#usage-limits)
apply to one shared pool. The configured subscription fee is $10/month.
Verify actual entitlements and Use balance disabled independently before any
live experiment. All figures below are **model-equivalent USD**, separate
from the fixed fee and any actual extra charges. GLM is comparison only.

| Model | Input / cached read / output per 1M | Go / Plus monthly equivalent |
| --- | --- | --- |
| DeepSeek V4.1 Flash 1214, ordinary route | $0.15 / $0.003 / $0.60 | $100 / $200 |
| GLM-5.3 | $1.40 / $0.26 / $4.40 | $200 / $400 |

Bill cached reads once and reasoning inside output. The calculator rounds each
modeled run up to micro-USD before applying a factor. DeepSeek costs double on
weekdays 01:00–04:00 and 06:00–10:00 UTC, end exclusive. Use peak rates for
reservations that could overlap. No peak factor is listed for GLM.

| Scenario | Runs per 30 days | DeepSeek per run, base | DeepSeek total, base to peak | GLM total |
| --- | ---: | ---: | ---: | ---: |
| Low, p25 tokens, assume 50% cached input | 60 | $0.038753 | $2.33–4.65 | $19.06 |
| Typical, p50, cold input | 244 | $0.093829 | $22.89–45.79 | $182.67 |
| Burst, p95, cold input | 630 | $0.239963 | $151.18–302.35 | $1,234.60 |

Use 2 jobs/day, ceil(65 × 30 / 8), or 21/day respectively. These are independent
marginal percentiles, not observed joint costs or upper bounds. Cached reads
were absent from the aggregate data. Attempts inside a report already contribute
tokens. One additional full rerun doubles that review's projection. Twenty
hypothetical pilot reviews (two pairs × five arms) add $1.88–3.75 at typical
DeepSeek rates. Add all repeats separately. No pilot has been authorized.

## Candidate settings and effective behavior

| Analysis output / request | DeepSeek per run with 2M cold input, base | At 244 runs, base to peak |
| --- | ---: | ---: |
| 24k / 4k | $0.3144 | $76.71–153.43 |
| 48k / 8k | $0.3288 | $80.23–160.45 |
| 96k / 16k | $0.3576 | $87.25–174.51 |

These nominal totals **cannot bound current usage**. The pinned
[Go adapter](https://github.com/bondiano/sych/blob/v0.3.0/crates/sych-adapters/src/opencode_go.rs)
declares no enforced output cap. A synthetic loopback `doctor --probe-model cheap_go`
with dummy credentials and a local streaming stub exposed only `model`,
`messages`, `stream` and `stream_options` for each pair and a 1/1 negative
control. All accepted the stub's eight output tokens. This probes serialization
only. No real provider acceptance or quality improvement follows.

The [gateway](https://github.com/bondiano/sych/blob/v0.3.0/crates/sych-core/src/model/gateway.rs)
reserves zero marginal money and no output tokens for this profile.
[Admission](https://github.com/bondiano/sych/blob/v0.3.0/crates/sych-core/src/model/budget.rs)
therefore skips the output check. The $0.60/run, $3/day and $60/month
accounting settings do not enforce model-equivalent limits across fresh SQLite
runners. Attempts (40) and input reservations (2M, estimated using message bytes
plus overhead) still limit admission. Even a stress estimate of 40 × 384k
catalog output plus 2M cold input costs $19.032 at peak, more than the proposed
$18 five-hour Go envelope before any other load. Catalog maxima alone cannot
prove how much a provider will debit.

[Review scheduling](https://github.com/bondiano/sych/blob/v0.3.0/crates/sych-app/src/review/outcome.rs)
uses two parallel calls and the 900 s analysis deadline. Admission and dispatch
check the deadline. The [HTTP client](https://github.com/bondiano/sych/blob/v0.3.0/crates/sych-adapters/src/chat.rs)
has a 300 s timeout, so leave the 600 s difference to the 25 min job for setup,
in-flight work, publication and uploads. The adapter treats a length finish as
truncation. This route cannot retry with reasoning disabled. Invalid structured
output can cost one extra repair attempt carrying the previous reply, increasing
input as well as time. Keep `max_units_per_call` and `max_shown_tokens_per_call`
unchanged until Q8 can measure coverage, repair rate, failures and latency on
identical changes. Record unmeasurable arms explicitly.

## Admission contract for a future trusted runner

1. Prefer verified provider hard enforcement with overage disabled. Require an
   independently enforced $200 review ceiling per billing month too. Each dollar
   of DeepSeek or GLM consumes respectively 1/100 or 1/200 of Go's shared pool.
   Only verified Plus doubles those denominators. Apply **both** the remaining
   dollar ceiling and available pool fraction across all clients and evaluations.
2. Five hours start on first use (20% of monthly), weeks reset Monday 00:00 UTC
   (50%), months follow the billing cycle (100%). Use verified reset timestamps.
   Keep a proposed 10% of **each** window unused. At burst peak, 13 jobs cost
   $6.24 and 62 cost $29.76 against $18 and $45 on otherwise idle Go. A monthly
   projection can fail even when shorter windows fit.
3. Require a current plan and a trusted upper bound on used percentages for all
   three windows. Reject a missing, rate-limited, stale (>60 s in the example),
   future or pre-reset reading. Whole-number percentages may be rounded.
   Include rounding uncertainty and bound concurrent external usage, or stop.
   A meter alone cannot serialize other clients. Reprice pending work if the plan
   shrinks. Reject unverified model revisions, prices, routes or billing sources.
4. If provider limits are insufficient, reserve the worst enforceable amount
   **before** dispatch in one durable serializable transaction across all jobs.
   Use a trusted service outside PR control. Key by repository, workflow run,
   run attempt and evaluation arm/case. Redelivery cannot authorize a second
   call. New attempts need their own reservation. Include retries and jobs
   crossing peak or reset boundaries. Decline any job lacking a safe bound.
5. Reconcile once using confirmed charges attributable to the reserved windows.
   Release a cancelled job at zero only on proof of no dispatch. Keep holds
   through crashes and reset boundaries until resolved. A lost response or
   ambiguous late receipt freezes admission. Conflicts or excess require manual
   reconciliation. Never retry until exhaustion or switch models automatically.

`Guard` in [the calculator](sych_budget.py) simulates this accounting under a
process lock with synthetic timestamps. It conservatively adds local receipts
to meter use even when the meter already includes them. It has no durable
storage, trusted meter or dispatch path. Keep live increases blocked until the
guard, opt-in allowance and provider settings are verified. Abort Q8 on a
failed admission, missing usage, unknown billing, model drift or quota risk.
