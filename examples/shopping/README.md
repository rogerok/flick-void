# Standalone Shopping List Example (`examples/shopping/`)

A standalone Go + PostgreSQL application consuming Void packages **outside the root workspace** (Issue `#51`).
It contains two independent Flick packages with zero Conduit imports and zero relative paths into `packages/`:

- `examples/shopping/contract/` (`shopping-contract`): pure portable Flick (VM, Go, JS) defining opaque `ItemName`, opaque 64-bit `ItemId`, wire DTOs, structured `422` field errors, and a `Void.Submit.Contract.Binding` ready for `#52`.
- `examples/shopping/server/` (`shopping-server`): Go HTTP + PostgreSQL server assembling concrete Flick layers directly over installed `void-auth`, `void-auth-jwt`, `void-auth-http`, `void-policy`, and `void-security`.

## Automated External Acceptance

Run the full isolated external install, multi-target tests (contract VM/Go/JS + server Go), offline locked reinstall, PostgreSQL 17 HTTP contract, restart-with-persisted-data check, `pg_locks` cancellation check, and graceful `SIGTERM` drain check with:

```sh
just shopping-acceptance
```

## Manual Reproducible Walkthrough (Outside the Workspace)

### 1. Export Void packages to a temporary local Git tag and instantiate `examples/shopping`

```sh
WORK="$(mktemp -d)"
mkdir -p "$WORK/void-source"
git archive HEAD -- packages LICENSE | tar -x -C "$WORK/void-source"
(
  cd "$WORK/void-source"
  git init -q && git add -A && git commit -q -m "Void snapshot" && git tag v0.1.0-test
)

cp -R examples/shopping "$WORK/shopping"
VOID_URL="file://$WORK/void-source"
for pkg in contract server; do
  sed -e "s|__VOID_GIT_URL__|$VOID_URL|g" -e "s|__VOID_GIT_TAG__|v0.1.0-test|g" \
    "$WORK/shopping/$pkg/flick.toml.template" > "$WORK/shopping/$pkg/flick.toml"
done

export FLICK_STORE="$WORK/flick-store"
flick install --project "$WORK/shopping/contract"
flick install --project "$WORK/shopping/server"
flick test --project "$WORK/shopping/contract" --forbid-only --warnings-as-errors --target vm
flick test --project "$WORK/shopping/contract" --forbid-only --warnings-as-errors --target go
flick test --project "$WORK/shopping/contract" --forbid-only --warnings-as-errors --target js
flick test --project "$WORK/shopping/server" --forbid-only --warnings-as-errors --target go
flick build --project "$WORK/shopping/server" --target go --warnings-as-errors
```

### 2. Start PostgreSQL 17, run migrations/seeding, and mint real HS256 JWTs

```sh
POSTGRES_IMAGE="$(just --evaluate POSTGRES_IMAGE)"
CID="$(docker run --detach --rm \
  -e POSTGRES_USER=shopping -e POSTGRES_PASSWORD=shopping_pw -e POSTGRES_DB=shopping \
  -p 127.0.0.1:0:5432 "$POSTGRES_IMAGE")"
PG_PORT="$(docker port "$CID" 5432/tcp | awk -F: 'NR==1 {print $NF}')"
export DATABASE_URL="postgres://shopping:shopping_pw@127.0.0.1:${PG_PORT}/shopping"
export JWT_SECRET="replace-with-local-dev-secret"

# Idempotently migrates schema, seeds alice (1) and bob (2), and prints JSON tokens (never prints JWT_SECRET).
TOKENS_JSON="$("$WORK/shopping/server/dist/flick-setup")"
ALICE_TOKEN="$(printf '%s' "$TOKENS_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["alice"]["token"])')"
BOB_TOKEN="$(printf '%s' "$TOKENS_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["bob"]["token"])')"
EXPIRED_TOKEN="$(printf '%s' "$TOKENS_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["expiredToken"])')"
```

### 3. Start the server, exercise HTTP endpoints, restart with persisted data, and stop cleanly

```sh
PORT=8081 "$WORK/shopping/server/dist/flick-main" &
SERVER_PID=$!

# Guest read -> 200; guest write / expired token -> 401; blank name -> 422
curl -i http://127.0.0.1:8081/api/items
curl -i -X POST -H 'Content-Type: application/json' -d '{"name":"Milk"}' http://127.0.0.1:8081/api/items
curl -i -X POST -H "Authorization: Bearer $EXPIRED_TOKEN" -H 'Content-Type: application/json' -d '{"name":"Milk"}' http://127.0.0.1:8081/api/items
curl -i -X POST -H "Authorization: Bearer $ALICE_TOKEN" -H 'Content-Type: application/json' -d '{"name":"   "}' http://127.0.0.1:8081/api/items

# Alice adds (201) -> Bob reads (200) -> Bob cannot delete (403) -> Alice deletes (204) -> repeat (404)
ITEM_ID="$(curl -sS -X POST -H "Authorization: Bearer $ALICE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Oat Milk","author":"bob"}' http://127.0.0.1:8081/api/items \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["item"]["id"])')"
curl -i -H "Authorization: Bearer $BOB_TOKEN" http://127.0.0.1:8081/api/items
curl -i -X DELETE -H "Authorization: Bearer $BOB_TOKEN" "http://127.0.0.1:8081/api/items/$ITEM_ID"
curl -i -X DELETE -H "Authorization: Bearer $ALICE_TOKEN" "http://127.0.0.1:8081/api/items/$ITEM_ID"
curl -i -X DELETE -H "Authorization: Bearer $ALICE_TOKEN" "http://127.0.0.1:8081/api/items/$ITEM_ID"

# Bob persists an item, gracefully stop server (SIGTERM), restart against same DB, confirm item survives
BOB_ITEM_ID="$(curl -sS -X POST -H "Authorization: Bearer $BOB_TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"Coffee Beans"}' http://127.0.0.1:8081/api/items \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["item"]["id"])')"
kill -TERM "$SERVER_PID" && wait "$SERVER_PID" || true

PORT=8081 "$WORK/shopping/server/dist/flick-main" &
SERVER_PID=$!
curl -sS http://127.0.0.1:8081/api/items
curl -i -X DELETE -H "Authorization: Bearer $BOB_TOKEN" "http://127.0.0.1:8081/api/items/$BOB_ITEM_ID"

# Graceful stop and cleanup
kill -TERM "$SERVER_PID" && wait "$SERVER_PID" || true
docker stop "$CID"
rm -rf "$WORK"
```

## Repeated Startup Steps (Comparison for `#53`)

Building a second independent Go + PostgreSQL Void application (`examples/shopping/server`) alongside `examples/conduit/server` exposed the exact startup and lifecycle boilerplate that every Void server currently repeats verbatim. This inventory feeds `#53` so future framework extraction targets only genuine duplication without hiding Flick layers behind a fake wrapper framework:

| Startup / lifecycle concern | Conduit call site | Shopping call site | Repeated code / observation |
|---|---|---|---|
| **Env config & `SigningKey` boundary** | `Conduit.Server.Main.load_run_config`, `parse_signing_key` | `Shopping.Server.Main.load_run_config`, `parse_signing_key` | Identical `DATABASE_URL` (`non_empty_string`), `PORT` (`Config.port` with default `8000`), `JWT_SECRET` -> `Redacted.make` -> `Void.Auth.Secret.from_redacted_string` -> `opaque RunConfig` validation and `ConfigError` formatting (`configuration: ...`). |
| **Test-only ephemeral port-0 + `GracePeriod` entrypoint** | `Conduit.Server.Lifecycle` (`GracePeriod`, `parse_grace_period`, `lifecycle_serve_options`) | `Shopping.Server.Lifecycle` (`GracePeriod`, `parse_grace_period`, `lifecycle_serve_options`) | Nearly byte-identical 80-line module parsing `GRACEFUL_SHUTDOWN_MS` (`1..60000`, default `5000`) into `ServeOptions { host = "127.0.0.1"; port = 0.0; gracefulShutdownTimeout = Some ... }`. |
| **Database migrations at startup** | `Conduit.Server.Main.serve` (`Database.Migrate.run Schema.migrations`) | `Shopping.Server.Main.serve` & `Setup.run_setup` (`Database.Migrate.run Schema.migrations`) | Same `Effect.or_die (Database.Migrate.run Schema.migrations)` + stdout logging line before listener bind. |
| **Concrete layer assembly** | `Conduit.Server.Main.run_with` (`Database.pg`, `keys`, `Crypto.system`, `Http.Server.layer_services`, `FileSystem.node`, `Diagnostics.stderr_layer`) | `Shopping.Server.Main.run_with` (`Database.pg`, `keys`, `Crypto.system`, `Http.Server.layer_services`) | Core server stack (`Database.pg`, `Keys`, `Crypto.system`, `Http.Server.layer_services`) repeats verbatim; optional layers (`FileSystem.node`, `Diagnostics`) vary per app. |
| **Router + security headers wiring** | `Conduit.Server.App.router` (`HttpApi.route` + `Http.Router.router` + `SecurityHeadersMiddleware.security_headers`) | `Shopping.Server.App.router` (`HttpApi.route` + `Http.Router.router` + `SecurityHeadersMiddleware.security_headers`) | Same `HttpApi.Mount.under "/api"` + `HttpApi.route "/api/*"` + `SecurityHeadersMiddleware.security_headers SecurityHeaders.default_policy` pipeline; Conduit adds CORS + SPA `StaticServer`. |
| **Listener binding, URL formatting & readiness line** | `Conduit.Server.Main.serve`, `format_listen_url` (`"Conduit listens on ..."`) | `Shopping.Server.Main.serve`, `format_listen_url` (`"Shopping listens on ..."`) | Identical `scope { let server = Http.Server.serve ...; format_listen_url ...; Platform.stdout_line ...; Effect.never () }` and IPv6 bracket formatting. |
| **Session & DB query helper boilerplate** | `Conduit.Server.Session` + `Conduit.Server.Db` | `Shopping.Server.Session` + `Shopping.Server.Db` | Both wrap `Void.Auth.Session.stateless` + `Void.Auth.Jwt.hs256` + `Void.Auth.Http.with_session_header` + DB user existence check + opaque `401` collapse (`SESS08`), and both write the same `Db.rows`/`first`/`insert_row`/`execute`/`run_once` wrappers around `Sql.bind`/`Database.query`/`Database.execute`. |
| **Cancellation, drain & cleanup verification** | `scripts/conduit/verify_go_lifecycle.py` | `scripts/shopping/verify_shopping.py` | Successfully extracted into shared `scripts/lifecycle/harness.py` (PostgreSQL container lifecycle, negative startups, port-0 readiness, `pg_locks` cancellation, deterministic `SIGTERM` drain, exit `143`, closed port, and `0` `pg_stat_activity` sessions). |
