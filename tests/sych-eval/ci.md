# Q7: CI reports — no-go for Q9

Keep `ci.expected_reports` **off**. The [PR workflow](../../.github/workflows/sych-pr-review.yml) runs [the publisher](../../scripts/sych-pr-review.py) with `sych review OWNER/REPO#N`, not a Sych server worker. It imports no test artifacts. Its uploaded review bundle is output, not CI input. Local imports can be tied to a commit but cannot authenticate their origin. No live wait, permissions, workflow, policy or publication change is proposed.

## Producer and consumer map

[CI](../../.github/workflows/ci.yml) runs `just verify` → `flick run verify` ([scripts](../../flick.toml)), then `acceptance` needs `verify` ([recipes](../../justfile)). The default PR checkout tests the merge result, **not necessarily the reviewed head**. Pushes to main and manual runs are not PR evidence. The following reflects the configured jobs, not their last conclusions.

| Producer | Output and actual consumer | Structured option and boundary |
| --- | --- | --- |
| `verify` / `test-vm` | Flick 0.5.0 default engine, 12 package invocations; human output and exit status | `--reporter json` works; prototype below for `void-policy` only. VM does not run Go/JS-only HTTP tests. |
| `verify` / `test-go` | 13 invocations including `server`, Go 1.27.x; same consumer | Flick JSON, **not** `go test -json`. |
| `verify` / `test-js` | 14 invocations including UI/app, default `rt`, Node 24; same consumer | Flick JSON, not browser execution. |
| `verify` / `test-js-effect` | `void-security` only, explicit `--runtime effect` | Flick JSON; neither runtime establishes the other. |
| `verify` / `test-compile-fail` | [Checker](../../scripts/check-compile-fail.py) consumes `flick check --diagnostics json` JSONL, validates exits, codes, locations, causes and positive controls | Internal diagnostics, not a results artifact. An expected compiler failure is not a failing test. Checker and Python unit tests emit text/exit status. |
| `verify` / `check-sql-hygiene` | [Checker](../../scripts/check-sql-hygiene.py) scans source and compiled SQL against the baseline; Python tests plus text/exit status | No structured results flag. Passing the ratchet does not assert zero legacy violations. |
| `acceptance` / `conduit-api` | [Hurl wrapper](../../scripts/run-hurl.sh) runs `--test --jobs 1`, then separate Python HTTP/PostgreSQL regressions | Native Hurl or Docker `:latest` is **unpinned**. No report flag or upload; no verified producer format to consume. |
| `acceptance` / `conduit-e2e`, `submit-e2e` | Playwright 1.64.1, Chromium, [fullstack](../../e2e/playwright.realworld.config.ts) and [Submit](../../e2e/playwright.submit.config.ts), `list` reporter | `playwright test --help` offers `json`/`junit`; neither requested. `playwright-test-results` is a failure-only `test-results/` archive, possibly absent. Not a complete suite report. Never import traces/screenshots. |

No row currently supplies Sych a bound results artifact. A job conclusion is not an assertion outcome. Preserve explicit **passed**, **failed** and **skipped** rows separately. A skipped job/test did not execute; absent, late, cancelled, incomplete or invalid data is **missing/unknown**. An unsupported target or format is **unsupported**, not passed. No coverage percentages or clean verdict follow.

## Repeat offline

From the trusted checkout with the [Q2 prerequisites](README.md) and Flick 0.5.0:

```sh
python3 scripts/test_sych_ci.py
python3 scripts/sych_ci_eval.py --dry-run
```

[The experiment](../../scripts/sych_ci_eval.py) reconstructs only development pair A1. It checks both frozen scratch heads before running the VM on the public `void-policy` source and unchanged tests, with the package manifest and lock from Q2's pinned base. Only the documentation example differs. No PR checkout, credentials, real models, downloads or GitHub calls. Each head gets two isolated Sych 0.3.0 `--models fake` reviews, first without input, then with the actual report. It calls the publisher's `render_summary` directly; the live publisher's own `--dry-run` still needs GitHub reads. Nonzero exit means the experiment did not verify both imports or a comparison failed, not a reason to block a PR review.

The producer runs `flick test --forbid-only --warnings-as-errors --target vm --vm-tier engine --offline --reporter json --seed 211` inside the isolated package. Additional **format smokes**, not a CI matrix or evidence for A1, from a checkout with the locked dependencies already installed:

```sh
export GOPROXY=off GOSUMDB=off GOTOOLCHAIN=local
for target in vm go js; do
  flick test --package void-policy --forbid-only --warnings-as-errors --offline --target "$target" --reporter json --seed 211
done
flick test --package void-security --forbid-only --warnings-as-errors --offline --target js --runtime effect --filter 'SEC01: classifies' --reporter json --seed 211
```

Observed seven passed rows per `void-policy` target and one for the filtered effect invocation. In A1, **both** fault `9c85a69a88` and control `ad22e8a616` passed all seven VM unit tests. That suite does not compile the changed documentation example. All four reviews remained `PARTIAL` with `UNKNOWN` obligations, no findings and no model attempts. The report arms alone contained the seven normalized test rows, `origin: null`, `VALID` head binding and `AUTHOR_CLAIM`. Identical result bytes on distinct heads illustrate why a digest alone cannot bind a checkout. This checks transport and rendering, not reviewer quality.

## Trust boundary

- [The selector](../../scripts/sych_ci.py) takes an independent current selection and an out-of-band producer receipt, never identity fields from test JSON. The local controller simulates the repository, PR event, workflow path and pinned content SHA-256, `verify`, local run/attempt, source head, toolchain, package, target/runtime, flags, completion time and artifact name/digest. These are **not GitHub attestations**. It compares the tested SHA and re-read head, rejects merge results, superseded or mismatched identities, future timestamps and reports older than five minutes. It never waits for a job. Missing input keeps the source review and an explicit gap.
- The consumer reads at most 16 KiB plus one overflow byte; only UTF-8 JSON with a conservative 64-container opening-character budget, unique keys, fixed seed, seven distinct allowlisted names, known row shapes, matching totals and exit status is accepted. No archive handling, code execution or raw diagnostic text in summaries/imports. Unknown shapes lose evidence rather than becoming passes.
- Pinned Sych [format detection](https://github.com/bondiano/sych/blob/6a735b2ed0cfcc4d6301bc4186d8f05992abfb16/crates/sych-adapters/src/ci/mod.rs) and [outcome schema](https://github.com/bondiano/sych/blob/6a735b2ed0cfcc4d6301bc4186d8f05992abfb16/crates/sych-adapters/src/ci/outcomes.rs) allow a `sych_manifest` with `commands: []` and the observed test statuses. Native Flick JSON is not a Sych format. The separate [local](https://github.com/bondiano/sych/blob/6a735b2ed0cfcc4d6301bc4186d8f05992abfb16/docs/LOCAL_REVIEW.md) `--ci-manifest` supplies job, tested OID, toolchain, target and features. No invented commands, JUnit, source locations or assertions. `VALID` is not `AUTHENTICATED_CI`.
- Reconsider only with an independently trusted producer and [server-side binding](https://github.com/bondiano/sych/blob/6a735b2ed0cfcc4d6301bc4186d8f05992abfb16/docs/SERVER.md) or an equivalent verified channel. Require immutable workflow identity, latest exact PR/run/attempt/job, checked-out SHA and merge parents if applicable, artifact ID/digest, freshness and a final live head check. Never trust a PR's workflow, scripts, manifest or policy to authenticate itself. Keep read-only collection separate from trusted publication. Retain the non-draft same-repo automatic gate, authorized manual `/sych` gate, per-PR cancellation, least privilege and default-branch policy. The 25-minute review must not depend on 30-minute verification or 40-minute acceptance, or vice versa.
