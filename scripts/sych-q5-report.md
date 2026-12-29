# Q5 · DeepSeek V4.1 Flash 1214 `max` Verification Report (`#209`)

**Decision:** **READY FOR `#214` (`[Q10]`)** to upgrade the pinned CI runner from
`bondiano/sych v0.3.0` to `bondiano/sych v0.5.0` and adopt `reasoning_effort: max`
on `cheap_go` (`deepseek-v4.1-flash`, ordinary route).

**Scope boundary:** Live production remains unchanged on `sych v0.3.0` in
[`.github/workflows/sych-pr-review.yml`](../.github/workflows/sych-pr-review.yml),
[`scripts/sych-ci.yaml`](sych-ci.yaml), and [`.sych/`](../.sych/config.yaml). Only
`#214` (`[Q10]`) changes the production pin.

Candidate assets in this repository:
- Candidate server config: [`scripts/sych-q5-candidate.yaml`](sych-q5-candidate.yaml)
- Verification & probe harness: [`scripts/sych_q5_probe.py`](sych_q5_probe.py)
- Offline & loopback unit tests: [`scripts/test_sych_q5_probe.py`](test_sych_q5_probe.py)

---

## 1. Verified `bondiano/sych v0.5.0` Release Artifact

Checked against GitHub Release [`bondiano/sych v0.5.0`](https://github.com/bondiano/sych/releases/tag/v0.5.0)
(published `2026-12-28T23:26:01Z`):

- **Tag:** `v0.5.0` (annotated tag object `c6ea51ea5842681baf2b4a783714c03539efd4c4`)
- **Release commit:** `5deccb64a8589566c3b0a0f9b4b68e677462124b`
- **Relevant upstream PR:** [`bondiano/sych#380`](https://github.com/bondiano/sych/pull/380)
  (`feat(opencode-go): forward profile reasoning effort and support max`, merged at
  `ecf3547e441587abd8f044a802ea66e5306aa83e`)
- **Cryptographically verified CI binary archive (`x86_64-unknown-linux-gnu`):**
  - Archive: `sych-0.5.0-x86_64-unknown-linux-gnu.tar.gz`
  - SHA256 (matched both GitHub release metadata, `.sha256` asset, and local download):
    `89a280537ddb110cad609005b5df8a21c47b9091765b142a0ab9580c9e879a8f`
  - Extracted binary version: `sych 0.5.0` (tested from a temporary directory outside the
    repo; `~/.cargo/bin/sych` was not modified and temp files were removed afterward)
- **Other official `v0.5.0` release archive digests (from GitHub release metadata):**
  - `sych-0.5.0-aarch64-unknown-linux-gnu.tar.gz`:
    `58eb154981563a431c71db79baea99def480d71372f1304c7081f93550f12434`
  - `sych-0.5.0-aarch64-apple-darwin.tar.gz`:
    `0059960bb755d25b477a44be752cac916acd4054726255e08d93784b23b3707f`

---

## 2. Live OpenCode Go Catalog & Metadata Check (`2026-12-29`)

Verified directly against [`https://opencode.ai/inference/go/v1/models`](https://opencode.ai/inference/go/v1/models)
and [`https://opencode.ai/docs/go/`](https://opencode.ai/docs/go/) (redacted public metadata only):

| Field | Ordinary route (`deepseek-v4.1-flash`, candidate) | Fast route (`deepseek-v4.1-flash-fast`, NOT used) | Optional comparison (`glm-5.3`, non-production) |
| --- | --- | --- | --- |
| Catalog `id` | `deepseek-v4.1-flash` | `deepseek-v4.1-flash-fast` | `glm-5.3` |
| `canonical_id` | `deepseek/deepseek-v4.1-flash-1214` | `deepseek/deepseek-v4.1-flash-1214` | `zhipuai/glm-5.3` |
| `release_date` / `last_updated` | `2026-12-14` / `2026-12-14` | `2026-12-15` / `2026-12-15` | `2026-08-14` / `2026-08-14` |
| `capabilities.reasoning.effort` | `["low", "high", "max"]` | `["low", "high", "max"]` | `["low", "high", "max"]` |
| `capabilities.structured_output` | `true` | `true` | `true` |
| `compatibility.reasoning_field` | `reasoning_content` | `reasoning_content` | `reasoning_content` |
| `api.chat-completions.base_url` | `https://opencode.ai/inference/go/openai/v1` | `https://opencode.ai/inference/go/openai/v1` | `https://opencode.ai/inference/go/openai/v1` |
| Context / output limit | `1,000,000` / `384,000` | `1,000,000` / `384,000` | `1,000,000` / `131,072` |
| Prices (input / cached read / output per 1M USD) | `$0.15 / $0.003 / $0.60` | `$0.30 / $0.006 / $1.20` | `$1.40 / $0.26 / $4.40` |
| Peak multiplier | `2x` Mon–Fri `01:00–04:00` & `06:00–10:00` UTC | `2x` same windows | None listed |
| Go monthly model-equivalent (`go` / `go-plus` / `go-teams`) | `$100` / `$200` / `$105` | `$20` / `$80` / `$25` | `$200` / `$400` / `$205` |
| `go.zdr` / `go.training` / `go.limited_regions` | `true` / `false` / `false` | `true` / `false` / `false` | `true` / `false` / `false` |
| Docs privacy / region note | `0 days*` retention; requires workspace `Regions: Global` | Same model family, lower Go allowance (`$20`) | `0 days` retention |

**Alias-drift protection:** `scripts/sych_q5_probe.py` (`verify_deepseek_catalog`) fails loudly
before any authenticated request if `deepseek-v4.1-flash` ever stops mapping to
`deepseek/deepseek-v4.1-flash-1214` (`2026-12-14`), loses `"max"` or `structured_output`,
changes endpoint, enables training or disables ZDR, or shifts onto Fast-route pricing/allowance.

**Optional GLM-5.3 note:** Public catalog metadata confirms `glm-5.3` supports
`["low", "high", "max"]` and `structured_output: true` on the same OpenCode Go endpoint with
`zdr: true`, `training: false`, and `$200` Go monthly model-equivalent. A scratch
`--models roles` config varying only `verifier` and `risk_auditor` to `glm-5.3` (with
`reasoning_effort: max` and empty `fallback.chains`) validates cleanly under `sych 0.5.0`.
No live GLM probe was executed; the default Q5 candidate remains `deepseek-v4.1-flash` (`max`)
across all roles.

---

## 3. Isolated Loopback Wire-Level Proof (All 5 Roles)

Executed with the verified `sych 0.5.0` binary against the isolated `127.0.0.1` loopback
receiver in `scripts/sych_q5_probe.py --loopback-suite` using synthetic repo content, dummy
credentials (`SYCH_OPENCODE_GO_KEY=dummy-q5-loopback-key`), and zero external network traffic.
Only redacted structural fields were retained.

### 3.1 Candidate Config Validation & Doctor

- `sych config validate --config scripts/sych-q5-candidate.yaml --repo .` passed (`exit 0`):
  - `config_hash`: `sha256:9a9e8f49de14fbc7a365f8d0606b41d4e85c7df1e2bfc155b2abba67c33443c9`
  - `rules_hash`: `sha256:a17a92342a6929e68d43cd61487482e227b6867c1c76e26180ec9ac145077605`
  - `models.profiles.cheap_go`: `model: deepseek-v4.1-flash`, `reasoning_effort: max`,
    `billing_kind: subscription_quota`, `enforcement: subscription_observable`
  - `models.roles`: all 5 roles (`reviewer`, `verifier`, `risk_auditor`, `explainer`, `followup`)
    assigned to `cheap_go`
  - `models.fallback`: empty `chains` (`profiles: {}`, `roles: {}`, `providers: {}`),
    `wait_for_usage_reset: false`
- `sych doctor --config scripts/sych-q5-candidate.yaml --repo .` passed (`exit 0`).

### 3.2 All Five Roles Traced to Emitted Chat Completions JSON

Using a multi-profile loopback config assigning distinct per-role endpoints
(`/reviewer`, `/verifier`, `/risk_auditor`, `/explainer`, `/followup`), every observed request
contained:
- `"model": "deepseek-v4.1-flash"`
- `"reasoning_effort": "max"` (literal top-level JSON field)
- `"stream": true`, `"stream_options": {"include_usage": true}`
- `"response_format"` omitted and `"max_tokens"` omitted (per Sych `opencode_go` adapter contract)
- `User-Agent: sych/0.5.0`, `x-opencode-session` present, `Authorization: Bearer ...` present

| Role | `doctor --probe-model prof_<role>` (live `0.5.0` binary) | Live workflow invocation under `--models roles` (live `0.5.0` binary) | Observed wire path | Literal `"reasoning_effort": "max"` |
| --- | --- | --- | --- | --- |
| `reviewer` | Verified (`MAX_SUCCESS`) | `sych review --models roles` (discovery / assessment) | `/reviewer/chat/completions` | Confirmed |
| `verifier` | Verified (`MAX_SUCCESS`) | `sych review --models roles` (candidate verification) | `/verifier/chat/completions` | Confirmed |
| `risk_auditor` | Verified (`MAX_SUCCESS`) | `sych review --models roles` (high-risk obligation audit) | `/risk_auditor/chat/completions` | Confirmed |
| `explainer` | Verified (`MAX_SUCCESS`) | `sych review --project --models roles` (`project_synthesis`) | `/explainer/chat/completions` | Confirmed |
| `followup` | Verified (`MAX_SUCCESS`) | Validated in `models.roles.followup`; see Sych `0.5.0` routing note below | `/followup/chat/completions` (probe); `/reviewer/chat/completions` (`sych ask`) | Confirmed |

**Verified `sych v0.5.0` role-routing detail (inspected in `v0.5.0` source and confirmed on loopback):**
- `sych review` plans `REVIEW_ROLES = [Reviewer, Verifier, RiskAuditor]` and invokes each of
  those three roles (`analysis/passes.rs:327`, `analysis/verify.rs:267`).
- `sych review --project` plans `PROJECT_REVIEW_ROLES = [Reviewer, Verifier, Explainer]` and
  invokes `Role::Explainer` for `project_synthesis` (`review/project.rs:545`).
- `sych tour` (`tour.rs:172`) and `sych ask` (`followup.rs:53,62`) plan `REVIEW_ROLES` and
  dispatch their primary prompt to `Role::Reviewer` (plus `Role::Verifier` for follow-up
  hypotheses) rather than `Role::Explainer` or `Role::Followup`. On loopback, both `sych tour
  --models roles` and `sych ask --models roles` sent `"reasoning_effort": "max"` to
  `/reviewer/chat/completions`, and `prof_followup` resolved cleanly via `doctor --probe-model`
  to `/followup/chat/completions` with `"reasoning_effort": "max"`.

### 3.3 `--models cheap_go` vs `--models roles` & Zero Fallback

- `--models cheap_go`: routed every review call strictly to `/cheap_go/chat/completions` with
  `"reasoning_effort": "max"` (`2` calls, zero leakage to role-specific profiles).
- Zero automatic fallback: with `fallback.chains` empty and HTTP `429` injected on `cheap_go`,
  `sych 0.5.0` made exactly `1` attempt on `/cheap_go/chat/completions`, failed cleanly (`exit 3`),
  and never switched profiles or waited for quota reset.

---

## 4. Authorized Minimal Live OpenCode Go Probe (`2026-12-29`)

Executed **once** via `python3 scripts/sych_q5_probe.py --live-probe --sych-bin <verified-0.5.0>`
after live catalog & alias-drift verification succeeded, using `SYCH_OPENCODE_GO_KEY` from the
environment and `scripts/sych-q5-candidate.yaml` against `https://opencode.ai/inference/go/openai/v1`.
No credentials, raw prompts/responses, private account tier metadata, or reasoning text were
printed or retained.

| Dimension | Requested (proven on wire via loopback on same `0.5.0` binary + config) | Independently confirmed from live OpenCode Go response |
| --- | --- | --- |
| Endpoint & adapter | `opencode_go` → `https://opencode.ai/inference/go/openai/v1/chat/completions` | HTTP `200` accepted (`attempts_count: 1`, `0` repairs) |
| Model | `deepseek-v4.1-flash` (catalog verified → `deepseek/deepseek-v4.1-flash-1214`) | `resolved_model: "deepseek-v4.1-flash"` (echoes catalog alias; see Limitations) |
| Reasoning effort | Literal `"reasoning_effort": "max"` | Accepted without error; provider does not echo effort in response body |
| Structured output | Sych `probe@1` JSON contract (`{"echo": "owl-probe"}`) | `structured_json_valid: true`, `echo_matches: true` |
| Usage accounting | `stream: true`, `stream_options.include_usage: true` | `input_tokens: 207`, `output_tokens: 9`, `reasoning_tokens: 0`, `generation_id_present: true` |
| Billing & overage | `subscription_quota` / `subscription_observable`, `overage_disabled: true` | Matched `SUBSCRIPTION_SOURCES`, zero marginal balance charge, single-request allowance debit `88` micro-USD (~`$0.000088`) |

---

## 5. Negative Controls (Never Reported as `max` Success)

Every required negative control is verified both in offline unit tests
(`scripts/test_sych_q5_probe.py`) and against the real `sych 0.5.0` binary on isolated loopback:

| Negative control | Mechanism tested | Observed result |
| --- | --- | --- |
| 1. Unsupported effort enum | `reasoning_effort: extreme` & `reasoning_effort: max` on `openrouter` | Rejected by `sych 0.5.0 config validate` (`exit != 0`) and `evaluate_wire_request` |
| 2. Ignored / omitted effort on wire | Profile with `reasoning_effort` unset (or downgraded to `high`) | Loopback receiver detects absence/mismatch → `WIRE_EFFORT_MISMATCH` (`ok: false`) |
| 3. Alias drift | Mutated `canonical_id`, `release_date`, `effort`, `endpoint`, Fast-route prices/quota, `zdr`, `training`, `limited_regions` | `verify_deepseek_catalog` raises `Q5VerificationError` before any live call |
| 4. Denied region / auth | HTTP `401` and HTTP `403` (`region not permitted`) on loopback | `sych 0.5.0` exits `4` / `3`; classified `DENIED_AUTH_OR_REGION` (`ok: false`) |
| 5. Quota / rate limit | HTTP `429` (`rate limit exceeded`) and HTTP `402` on loopback | `sych 0.5.0` exits `3` after 1 attempt (zero fallback); classified `QUOTA_OR_RATE_LIMITED` (`ok: false`) |
| 6. Invalid / malformed structured JSON & truncation | Non-JSON reply (`not valid json {{{`) and `finish_reason: "length"` on loopback | `sych 0.5.0` exits `3` (2 attempts max: initial + 1 repair); classified `INVALID_STRUCTURED_REPLY` (`ok: false`) |

---

## 6. `v0.3.0 -> v0.5.0` Compatibility Findings for `#214` (`[Q10]`)

1. **Config migration (`scripts/sych-ci.yaml`):** The existing `scripts/sych-ci.yaml` and
   `.sych/` policy validate cleanly under both `sych 0.3.0` and `sych 0.5.0` with **identical**
   `config_hash` (`sha256:3997d6f8cd49c2a9e3ab11b889e6da3197969480a8b99eba360b79f64ac728d3`) and
   `rules_hash` (`sha256:a17a92342a6929e68d43cd61487482e227b6867c1c76e26180ec9ac145077605`).
   Adding `reasoning_effort: max` (as in `scripts/sych-q5-candidate.yaml`) is **not** backwards-compatible
   with `sych 0.3.0`; `#214` must bump the workflow binary pin and `scripts/sych-ci.yaml` together.
2. **Launcher & publisher compatibility (`scripts/sych-pr-review.py`):** Verified against a real
   `sych 0.5.0` `review.json` bundle (including a confirmed finding). `sych-pr-review.py --from-json ... --dry-run`
   exited `0`, preserved summary/inline placement, and rendered `0.5.0` in the provenance footer.
   `sych 0.5.0` preserves all `0.3.0` `Report` keys and adds only optional/defaulted fields
   (`ci_checks`, `db_schema_facts`, `error_contract_facts`, `deploy_context_facts`,
   `invariant_facts`, `runtime_comparisons`, `runtime_decisions`).
3. **Database migrations:** `sych 0.5.0` applies 27 SQLite migrations. CI creates a fresh temp
   SQLite database per run and already executes `sych db migrate --config scripts/sych-ci.yaml`,
   so no CI database migration risk exists. Local developers upgrading `0.3.0 -> 0.5.0` must run
   `sych db migrate` once.
4. **Evaluation harness note (`scripts/sych_eval.py`):** `sych_eval.py` pins `ENGINE` to `0.3.0`
   for Q8's baseline corpus; future post-`Q10` evaluations will need an explicit baseline update.
5. **Output caps & Q6 budget posture unchanged:** `opencode_go` in `sych 0.5.0` keeps
   `output_cap_enforced: false` (does not send `max_tokens` or `response_format`), and higher
   reasoning effort (`max`) can increase latency and token consumption under the shared OpenCode
   Go quota pool (see [`scripts/sych-budget.md`](sych-budget.md)).

---

## 7. Explicit Limitations

- **No provider echo of `reasoning_effort`:** OpenCode Go does not echo the executed reasoning
  effort in Chat Completions responses. Wire delivery of `"reasoning_effort": "max"` is proven
  via the isolated loopback receiver on the exact same `sych 0.5.0` binary and candidate config,
  while the live probe proves provider acceptance, structured output validity, and usage
  accounting.
- **Response `model` echoes alias:** The live OpenCode Go response returned
  `resolved_model: "deepseek-v4.1-flash"` (not the dated `canonical_id`). Operators and `#214`
  must keep running `scripts/sych_q5_probe.py --check-catalog` to detect alias drift against
  `/inference/go/v1/models`.
- **Trivial probe reasoning tokens (`0`):** The minimal `owl-probe` echo request produced
  `reasoning_tokens: 0`; measuring actual `max`-effort reasoning token growth and review quality
  delta on real PR diffs belongs to post-upgrade evaluation (`#214` / future Q8 arm), not Q5.
- **`sych ask` / `sych tour` role mapping in `0.5.0`:** In `v0.5.0`, both commands route through
  `Role::Reviewer` (and `Role::Verifier` for follow-up hypotheses) rather than `models.roles.followup`
  or `models.roles.explainer`. Under `--models cheap_go` (the CI selector) or the candidate config
  where all roles map to `cheap_go`, all five roles still execute with `reasoning_effort: max`.

---

## 8. Reproduction Commands

Offline unit tests (no network, no API keys, no `sych 0.5.0` required):

```sh
python3 -m py_compile scripts/sych_q5_probe.py scripts/test_sych_q5_probe.py
python3 -m unittest discover -s scripts -p 'test_sych_*.py' -v
```

Full `sych 0.5.0` archive digest + loopback wire proof across all 5 roles (isolated, no API key):

```sh
# Download official v0.5.0 archive to a temp dir outside the repo, then:
python3 scripts/sych_q5_probe.py \
  --verify-archive /tmp/sych-0.5.0-x86_64-unknown-linux-gnu.tar.gz \
  --loopback-suite \
  --sych-bin /tmp/sych-0.5.0-x86_64-unknown-linux-gnu/sych

SYCH_050_BIN=/tmp/sych-0.5.0-x86_64-unknown-linux-gnu/sych \
  python3 -m unittest discover -s scripts -p 'test_sych_q5_probe.py' -v
```

Live public catalog & alias-drift check (read-only, no API key):

```sh
python3 scripts/sych_q5_probe.py --check-catalog
```

Opt-in authorized minimal live probe (requires `SYCH_OPENCODE_GO_KEY`):

```sh
python3 scripts/sych_q5_probe.py \
  --live-probe \
  --sych-bin /tmp/sych-0.5.0-x86_64-unknown-linux-gnu/sych
```
