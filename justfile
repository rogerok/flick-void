# Void (`flick-void`) reproducible build, test, and acceptance commands.

set shell := ["bash", "-euo", "pipefail", "-c"]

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

# Start local PostgreSQL + Conduit server serving the Void.Submit SPA on http://127.0.0.1:8000.
conduit-run: conduit-build
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'kill "${server:-}" 2>/dev/null || true; docker stop void-conduit-run-db >/dev/null 2>&1 || true' EXIT
    docker rm -f void-conduit-run-db >/dev/null 2>&1 || true
    docker run --detach --rm --name void-conduit-run-db --env POSTGRES_PASSWORD=conduit --publish 127.0.0.1:54329:5432 postgres:17-alpine >/dev/null
    python3 scripts/conduit/wait_ready.py pg --phase conduit-run:postgres --container void-conduit-run-db
    DATABASE_URL=postgres://postgres:conduit@127.0.0.1:54329/postgres \
      JWT_SECRET=void-conduit-dev \
      PORT=8000 \
      STATIC_DIR=examples/conduit/app/dist \
      examples/conduit/server/dist/flick-main &
    server=$!
    python3 scripts/conduit/wait_ready.py http --phase conduit-run:http --url http://127.0.0.1:8000/api/tags --pid "server=$server"
    wait "$server"

# Run the unmodified RealWorld Hurl API suite plus first-party API/PostgreSQL regressions against a fresh PostgreSQL + Go Conduit server.
conduit-api: conduit-build
    #!/usr/bin/env bash
    set -euo pipefail
    server_log="$(mktemp)"
    trap 'kill "${server:-}" 2>/dev/null || true; docker stop void-conduit-api-db >/dev/null 2>&1 || true; rm -f "${server_log:-}"' EXIT
    docker rm -f void-conduit-api-db >/dev/null 2>&1 || true
    docker run --detach --rm --name void-conduit-api-db --env POSTGRES_PASSWORD=conduit --publish 127.0.0.1:54330:5432 postgres:17-alpine >/dev/null
    python3 scripts/conduit/wait_ready.py pg --phase conduit-api:postgres --container void-conduit-api-db
    DATABASE_URL=postgres://postgres:conduit@127.0.0.1:54330/postgres \
      JWT_SECRET=void-conduit-api \
      PORT=8037 \
      STATIC_DIR=examples/conduit/app/dist \
      examples/conduit/server/dist/flick-main >"$server_log" 2>&1 &
    server=$!
    python3 scripts/conduit/wait_ready.py http --phase conduit-api:http --url http://127.0.0.1:8037/api/tags --pid "server=$server"
    bash scripts/run-hurl.sh --test --jobs 1 --variable host=http://127.0.0.1:8037 --variable uid=void e2e/vendor/realworld/specs/api/hurl/*.hurl
    BASE_URL=http://127.0.0.1:8037 \
      PG_CONTAINER=void-conduit-api-db \
      SERVER_LOG_FILE="$server_log" \
      python3 -m unittest discover -s e2e/api -p '*_test.py' -v

# Run first-party Conduit HTTP/PostgreSQL API regressions only (fast server-only loop).
conduit-api-regressions:
    #!/usr/bin/env bash
    set -euo pipefail
    flick build --package server --warnings-as-errors
    server_log="$(mktemp)"
    trap 'kill "${server:-}" 2>/dev/null || true; docker stop void-conduit-api-reg-db >/dev/null 2>&1 || true; rm -f "${server_log:-}"' EXIT
    docker rm -f void-conduit-api-reg-db >/dev/null 2>&1 || true
    docker run --detach --rm --name void-conduit-api-reg-db --env POSTGRES_PASSWORD=conduit --publish 127.0.0.1:54333:5432 postgres:17-alpine >/dev/null
    python3 scripts/conduit/wait_ready.py pg --phase conduit-api-regressions:postgres --container void-conduit-api-reg-db
    DATABASE_URL=postgres://postgres:conduit@127.0.0.1:54333/postgres \
      JWT_SECRET=void-conduit-api-reg \
      PORT=8041 \
      STATIC_DIR=examples/conduit/app/public \
      examples/conduit/server/dist/flick-main >"$server_log" 2>&1 &
    server=$!
    python3 scripts/conduit/wait_ready.py http --phase conduit-api-regressions:http --url http://127.0.0.1:8041/api/tags --pid "server=$server"
    BASE_URL=http://127.0.0.1:8041 \
      PG_CONTAINER=void-conduit-api-reg-db \
      SERVER_LOG_FILE="$server_log" \
      python3 -m unittest discover -s e2e/api -p '*_test.py' -v

# Run the unmodified RealWorld Playwright E2E suite (fullstack mode) against Void.Submit Conduit.
conduit-e2e: conduit-build
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'kill "${server:-}" 2>/dev/null || true; docker stop void-conduit-e2e-db >/dev/null 2>&1 || true' EXIT
    docker rm -f void-conduit-e2e-db >/dev/null 2>&1 || true
    docker run --detach --rm --name void-conduit-e2e-db --env POSTGRES_PASSWORD=conduit --publish 127.0.0.1:54331:5432 postgres:17-alpine >/dev/null
    python3 scripts/conduit/wait_ready.py pg --phase conduit-e2e:postgres --container void-conduit-e2e-db
    DATABASE_URL=postgres://postgres:conduit@127.0.0.1:54331/postgres \
      JWT_SECRET=void-conduit-e2e \
      PORT=8038 \
      STATIC_DIR=examples/conduit/app/dist \
      examples/conduit/server/dist/flick-main &
    server=$!
    python3 scripts/conduit/wait_ready.py http --phase conduit-e2e:http --url http://127.0.0.1:8038/api/tags --pid "server=$server"
    BASE_URL=http://127.0.0.1:8038 TEST_MODE=fullstack pnpm exec playwright test --config e2e/playwright.realworld.config.ts

# Run the Void.Submit T01-T11 browser E2E suite against real PostgreSQL, production SPA, and T06 harness.
submit-e2e: conduit-build conduit-build-harness
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'kill "${server:-}" "${harness_server:-}" 2>/dev/null || true; docker stop void-submit-e2e-db >/dev/null 2>&1 || true' EXIT
    docker rm -f void-submit-e2e-db >/dev/null 2>&1 || true
    docker run --detach --rm --name void-submit-e2e-db --env POSTGRES_PASSWORD=conduit --publish 127.0.0.1:54332:5432 postgres:17-alpine >/dev/null
    python3 scripts/conduit/wait_ready.py pg --phase submit-e2e:postgres --container void-submit-e2e-db
    DATABASE_URL=postgres://postgres:conduit@127.0.0.1:54332/postgres \
      JWT_SECRET=void-submit-e2e \
      PORT=8039 \
      STATIC_DIR=examples/conduit/app/dist \
      examples/conduit/server/dist/flick-main &
    server=$!
    DATABASE_URL=postgres://postgres:conduit@127.0.0.1:54332/postgres \
      JWT_SECRET=void-submit-e2e \
      PORT=8040 \
      STATIC_DIR=examples/conduit/app/dist-harness \
      examples/conduit/server/dist/flick-main &
    harness_server=$!
    python3 scripts/conduit/wait_ready.py http --phase submit-e2e:http-server --url http://127.0.0.1:8039/api/tags --pid "server=$server" --pid "harness_server=$harness_server"
    python3 scripts/conduit/wait_ready.py http --phase submit-e2e:http-harness --url http://127.0.0.1:8040/submit-harness.html --pid "server=$server" --pid "harness_server=$harness_server"
    BASE_URL=http://127.0.0.1:8039 HARNESS_URL=http://127.0.0.1:8040 pnpm exec playwright test --config e2e/playwright.submit.config.ts

# Run the full local verification and acceptance matrix.
ci: install-locked verify conduit-api conduit-e2e submit-e2e
