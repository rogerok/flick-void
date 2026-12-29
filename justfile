# Void (`flick-void`) reproducible build, test, and acceptance commands.

set shell := ["bash", "-euo", "pipefail", "-c"]

# Single-sourced PostgreSQL image for all Conduit Docker recipes (digest pin tracked in #319).
POSTGRES_IMAGE := env("POSTGRES_IMAGE", "postgres:17-alpine")

# Fetch pinned Flick packages and backends into the local store from the committed flick.lock files.
# Members with their own package.json (examples/conduit/api, examples/conduit/app) are skipped:
# `flick install` would run pnpm there, while JS dependencies come from the root pnpm workspace
# (`pnpm install --frozen-lockfile`). Their Flick packages are a subset of the other members' pins.
install-locked:
    #!/usr/bin/env bash
    set -euo pipefail
    for manifest in packages/*/flick.toml examples/conduit/*/flick.toml; do
      dir="$(dirname "$manifest")"
      if [ -f "$dir/package.json" ]; then
        echo "skip $dir (JS dependencies come from the root pnpm workspace)"
        continue
      fi
      flick install --locked --quiet --project "$dir"
    done

# Run workspace formatting, typecheck, VM/Go/JS unit tests, doc-example checks, compile-fail checks, and SQL hygiene checks.
verify:
    flick run verify

# Check public `///` fenced Flick examples across Void packages on VM, Go, and JS.
doc-check:
    flick run doc-check

# Inspect the live agent queue for a refactoring/tracking epic (default: #200; pass e.g. `--epic <number>`, `--only ready`, `--format json`, `--check-triage`).
epic-queue *args:
    python3 scripts/epic-queue.py {{args}}

# Build the Go Conduit server binary and the production Void.Submit-powered SPA.
conduit-build:
    flick build --package server --warnings-as-errors
    pnpm --dir examples/conduit/app build

# Build the non-production T06 AllowEditDuringSubmit browser test harness.
conduit-build-harness:
    pnpm --dir examples/conduit/app build:harness

# Start local PostgreSQL + Conduit server serving the Void.Submit SPA on http://127.0.0.1:8000 (override via PORT).
conduit-run: conduit-build
    exec python3 scripts/conduit/run_with_pg.py \
      --mode conduit-run \
      --postgres-image "{{POSTGRES_IMAGE}}" \
      --jwt-secret void-conduit-dev \
      --static-dir examples/conduit/app/dist \
      --port "${PORT:-8000}"

# Run the unmodified RealWorld Hurl API suite plus first-party API/PostgreSQL regressions against a fresh PostgreSQL + Go Conduit server.
conduit-api: conduit-build
    exec python3 scripts/conduit/run_with_pg.py \
      --mode conduit-api \
      --postgres-image "{{POSTGRES_IMAGE}}" \
      --jwt-secret void-conduit-api \
      --static-dir examples/conduit/app/dist \
      --capture-server-log \
      -- bash -euo pipefail -c 'bash scripts/run-hurl.sh --test --jobs 1 --variable host="$BASE_URL" --variable uid=void e2e/vendor/realworld/specs/api/hurl/*.hurl && python3 -m unittest discover -s e2e/api -p "*_test.py" -v'

# Run first-party Conduit HTTP/PostgreSQL API regressions only (fast server-only loop).
conduit-api-regressions:
    flick build --package server --warnings-as-errors
    exec python3 scripts/conduit/run_with_pg.py \
      --mode conduit-api-regressions \
      --postgres-image "{{POSTGRES_IMAGE}}" \
      --jwt-secret void-conduit-api-reg \
      --static-dir examples/conduit/app/public \
      --capture-server-log \
      -- python3 -m unittest discover -s e2e/api -p '*_test.py' -v

# Run the unmodified RealWorld Playwright E2E suite (fullstack mode) against Void.Submit Conduit.
conduit-e2e: conduit-build
    exec python3 scripts/conduit/run_with_pg.py \
      --mode conduit-e2e \
      --postgres-image "{{POSTGRES_IMAGE}}" \
      --jwt-secret void-conduit-e2e \
      --static-dir examples/conduit/app/dist \
      -- env TEST_MODE=fullstack pnpm exec playwright test --config e2e/playwright.realworld.config.ts

# Run the Void.Submit T01-T11 browser E2E suite against real PostgreSQL, production SPA, and T06 harness.
submit-e2e: conduit-build conduit-build-harness
    exec python3 scripts/conduit/run_with_pg.py \
      --mode submit-e2e \
      --postgres-image "{{POSTGRES_IMAGE}}" \
      --jwt-secret void-submit-e2e \
      --static-dir examples/conduit/app/dist \
      --harness-static-dir examples/conduit/app/dist-harness \
      -- pnpm exec playwright test --config e2e/playwright.submit.config.ts

# Run the full local verification and acceptance matrix.
ci: install-locked verify conduit-api conduit-e2e submit-e2e
