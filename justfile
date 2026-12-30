# Void (`flick-void`) reproducible build, test, and acceptance commands.

set shell := ["bash", "-euo", "pipefail", "-c"]

# Single-sourced PostgreSQL image for all Conduit Docker recipes and CI (17.12-alpine3.25 multi-arch OCI index digest).
POSTGRES_IMAGE := env("POSTGRES_IMAGE", "postgres:17-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325")

# Fetch pinned Flick packages and backends into the local store and verify all workspace flick.lock files.
# Members with their own package.json (examples/conduit/api, examples/conduit/app) are staged
# without package.json so `flick install --locked` verifies their Flick pins without invoking pnpm
# (JS dependencies come from the root pnpm workspace via `pnpm install --frozen-lockfile`).
install-locked:
    python3 scripts/check-flick-locks.py

# Run workspace formatting, typecheck, VM/Go/JS unit tests, doc-example checks, compile-fail checks, and SQL hygiene checks.
verify:
    flick run verify

# Verify that Void packages install, lock, build, and execute cleanly in an isolated external consumer outside the workspace.
check-external-consumer:
    python3 scripts/test_check_external_consumer.py
    python3 scripts/check-external-consumer.py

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

_require-conduit-artifacts:
    @test -x examples/conduit/server/dist/flick-main || { echo "missing examples/conduit/server/dist/flick-main; run 'just conduit-build' first" >&2; exit 1; }
    @test -f examples/conduit/app/dist/index.html || { echo "missing examples/conduit/app/dist/index.html; run 'just conduit-build' first" >&2; exit 1; }

_require-conduit-lifecycle-artifacts: _require-conduit-artifacts
    @test -x examples/conduit/server/dist/flick-lifecycle || { echo "missing examples/conduit/server/dist/flick-lifecycle; run 'just conduit-build' first" >&2; exit 1; }

_require-harness-artifacts:
    @test -f examples/conduit/app/dist-harness/submit-harness.html || { echo "missing examples/conduit/app/dist-harness/submit-harness.html; run 'just conduit-build-harness' first" >&2; exit 1; }

# Verify Go Conduit server startup, request isolation, PostgreSQL cancellation, graceful shutdown, and two concurrent isolated runs against prebuilt artifacts.
conduit-server-lifecycle-run: _require-conduit-lifecycle-artifacts
    exec python3 scripts/conduit/verify_go_lifecycle.py \
      --postgres-image "{{POSTGRES_IMAGE}}" \
      --main-bin examples/conduit/server/dist/flick-main \
      --lifecycle-bin examples/conduit/server/dist/flick-lifecycle \
      --static-dir examples/conduit/app/dist \
      --concurrent-runs 2

# Build Conduit and verify Go server startup, request isolation, PostgreSQL cancellation, graceful shutdown, and concurrent isolation.
conduit-server-lifecycle: conduit-build conduit-server-lifecycle-run

# Run the unmodified RealWorld Hurl API suite plus first-party API/PostgreSQL regressions against prebuilt Conduit artifacts.
conduit-api-run: _require-conduit-artifacts
    exec python3 scripts/conduit/run_with_pg.py \
      --mode conduit-api \
      --postgres-image "{{POSTGRES_IMAGE}}" \
      --jwt-secret void-conduit-api \
      --static-dir examples/conduit/app/dist \
      --capture-server-log \
      -- bash -euo pipefail -c 'bash scripts/run-hurl.sh --test --jobs 1 --variable host="$BASE_URL" --variable uid=void e2e/vendor/realworld/specs/api/hurl/*.hurl && python3 -m unittest discover -s e2e/api -p "*_test.py" -v'

# Build Conduit and run the unmodified RealWorld Hurl API suite plus first-party API/PostgreSQL regressions against a fresh PostgreSQL + Go Conduit server.
conduit-api: conduit-build conduit-api-run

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

# Run the unmodified RealWorld Playwright E2E suite (fullstack mode) against prebuilt Conduit artifacts.
conduit-e2e-run: _require-conduit-artifacts
    exec python3 scripts/conduit/run_with_pg.py \
      --mode conduit-e2e \
      --postgres-image "{{POSTGRES_IMAGE}}" \
      --jwt-secret void-conduit-e2e \
      --static-dir examples/conduit/app/dist \
      -- env TEST_MODE=fullstack pnpm exec playwright test --config e2e/playwright.realworld.config.ts

# Build Conduit and run the unmodified RealWorld Playwright E2E suite (fullstack mode) against Void.Submit Conduit.
conduit-e2e: conduit-build conduit-e2e-run

# Run the Void.Submit T01-T11 browser E2E suite against prebuilt production SPA and T06 harness artifacts.
submit-e2e-run: _require-conduit-artifacts _require-harness-artifacts
    exec python3 scripts/conduit/run_with_pg.py \
      --mode submit-e2e \
      --postgres-image "{{POSTGRES_IMAGE}}" \
      --jwt-secret void-submit-e2e \
      --static-dir examples/conduit/app/dist \
      --harness-static-dir examples/conduit/app/dist-harness \
      -- pnpm exec playwright test --config e2e/playwright.submit.config.ts

# Build Conduit + T06 harness and run the Void.Submit T01-T11 browser E2E suite against real PostgreSQL, production SPA, and T06 harness.
submit-e2e: conduit-build conduit-build-harness submit-e2e-run

# Exercise each Go adapter with a fresh PostgreSQL 17 database or a local HTTP peer.
check-adapters *args:
    POSTGRES_IMAGE="{{POSTGRES_IMAGE}}" python3 scripts/check-adapters.py {{args}}

# Run the standalone shopping list external acceptance script against PostgreSQL 17.
shopping-acceptance-run:
    exec python3 scripts/shopping/verify_shopping.py \
      --postgres-image "{{POSTGRES_IMAGE}}"

# Verify the standalone shopping list example outside the root workspace (offline script unit tests + external install, VM/Go/JS tests, offline locked reinstall, PostgreSQL 17 HTTP contract, restart persistence, pg_locks cancellation, and graceful SIGTERM drain).
shopping-acceptance:
    python3 -m unittest discover -s scripts/lifecycle -t scripts/lifecycle -p 'test_*.py' -v
    python3 -m unittest discover -s scripts/shopping -t scripts/shopping -p 'test_*.py' -v
    just shopping-acceptance-run

# Build and verify the standalone Go HTTP+SSR+WS perimeter fixture (#384) end-to-end.
http-ws-perimeter:
    python3 -m unittest discover -s scripts/http_ws -t scripts/http_ws -p 'test_*.py' -v
    flick fmt --check --project tests/http-ws-integration
    flick install --locked --offline --quiet --project tests/http-ws-integration
    flick build --offline --project tests/http-ws-integration --warnings-as-errors
    python3 scripts/http_ws/verify_perimeter.py

# Run the full local verification and acceptance matrix (building Conduit and the T06 harness once).
ci: install-locked verify check-adapters http-ws-perimeter conduit-build conduit-build-harness conduit-server-lifecycle-run conduit-api-run conduit-e2e-run submit-e2e-run shopping-acceptance-run
