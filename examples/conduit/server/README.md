# Conduit Server (`examples/conduit/server`)

Go-targeted Flick HTTP server implementing the RealWorld Conduit API over PostgreSQL and serving the built Conduit SPA.

## Prerequisites

Run commands below from the **repository root**.

- **Both run paths:** `flick` (`0.5.0`), Go toolchain (`go`), `pnpm`, and locked workspace dependencies installed once:
  ```sh
  pnpm install --frozen-lockfile && just install-locked
  ```
  (Without `just`, run `pnpm install --frozen-lockfile && flick install --locked --project examples/conduit/server`.)
- **Disposable local run (`just conduit-run`):** `just` and Docker (starts a temporary `postgres:17-alpine` container).
- **Direct binary run:** a reachable PostgreSQL database of your choice (`just` is optional if you install and build directly with `pnpm` and `flick`).

## 1. Disposable Local Run (`just conduit-run`)

To build and launch Conduit with an isolated, throwaway PostgreSQL container from the repository root:

```sh
just conduit-run
```

What this recipe does (see [`justfile`](../../../justfile)):

1. Runs `just conduit-build` to compile the Go server binaries and build the SPA into `examples/conduit/app/dist`.
2. Removes any previous `void-conduit-run-db` container and starts a fresh temporary `postgres:17-alpine` container (`--rm`) named `void-conduit-run-db`, published on `127.0.0.1:54329`.
3. Launches `examples/conduit/server/dist/flick-main` with its own disposable local database URL, local development JWT secret, `PORT=8000`, and `STATIC_DIR=examples/conduit/app/dist`.
4. Applies schema migrations automatically and binds HTTP on `http://0.0.0.0:8000` (open `http://127.0.0.1:8000`).

Press `Ctrl-C` to stop. The recipe's `EXIT` trap kills the server process and runs `docker stop void-conduit-run-db`; because the container uses `--rm`, the container and all database data are temporary and discarded on exit.

## 2. Direct Binary Run (Chosen PostgreSQL Database)

### Build

From the repository root, build both Go server binaries and the SPA:

```sh
just conduit-build
```

Or run the two build steps directly without `just`:

```sh
flick build --package server --warnings-as-errors
pnpm --dir examples/conduit/app build
```

Building the `server` package emits the entrypoints declared in [`flick.toml`](flick.toml):

- `examples/conduit/server/dist/flick-main` (`Conduit.Server.Main`) — HTTP server + automatic startup migrations.
- `examples/conduit/server/dist/flick-migrate` (`Conduit.Server.Migrate`) — standalone migration runner.
- `examples/conduit/server/dist/flick-lifecycle` (`Conduit.Server.Lifecycle`) — test-only lifecycle entrypoint sharing `Conduit.Server.Main.run_with` with OS-assigned loopback `port = 0` and explicit `GRACEFUL_SHUTDOWN_MS` in `Http.Server.ServeOptions`.

Building the app emits the SPA bundle into `examples/conduit/app/dist/`.

### Environment Variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `DATABASE_URL` | Yes | — | PostgreSQL connection URL for your target database (e.g. `postgres://<user>:<password>@<host>:<port>/<database>`). |
| `JWT_SECRET` | Yes (`flick-main` only) | — | Non-empty, non-blank secret string used to sign and verify JWTs. |
| `PORT` | No | `8000` | TCP port bound on `0.0.0.0`. |
| `STATIC_DIR` | No | `examples/conduit/app/dist` | Non-empty path to the built SPA directory, resolved relative to the current working directory when not absolute. |

Missing `DATABASE_URL` or missing/blank `JWT_SECRET` causes the process to exit immediately with status `1` and a `configuration:` error on stderr.

### Working Directory & Launch

Run `flick-main` from the **repository root** when leaving `STATIC_DIR` at its default (`examples/conduit/app/dist`):

```sh
DATABASE_URL='postgres://<user>:<password>@127.0.0.1:5432/<database>' \
  JWT_SECRET='<your-local-jwt-secret>' \
  examples/conduit/server/dist/flick-main
```

To override `PORT` or `STATIC_DIR` (overriding `STATIC_DIR` is required when running the binary from another working directory or serving a SPA built elsewhere):

```sh
DATABASE_URL='postgres://<user>:<password>@127.0.0.1:5432/<database>' \
  JWT_SECRET='<your-local-jwt-secret>' \
  PORT=8047 \
  STATIC_DIR=/abs/path/to/examples/conduit/app/dist \
  /abs/path/to/examples/conduit/server/dist/flick-main
```

> [!NOTE]
> If `STATIC_DIR` points to a missing directory or the SPA has not been built yet, `flick-main` still starts and serves `/api/*`, while `GET /` returns `404 Not Found`.

## 3. Migrations & Startup Readiness

### Standalone Migration Command

To apply schema migrations (defined in [`src/Conduit/Server/Schema.fl`](src/Conduit/Server/Schema.fl)) without starting the HTTP server, run `flick-migrate` ([`src/Conduit/Server/Migrate.fl`](src/Conduit/Server/Migrate.fl)) with `DATABASE_URL` only (it does not read `JWT_SECRET`, `PORT`, or `STATIC_DIR`):

```sh
DATABASE_URL='postgres://<user>:<password>@127.0.0.1:5432/<database>' \
  examples/conduit/server/dist/flick-migrate
```

It prints `migrations applied: [1, 2]` when applying migrations to an empty database, or `migrations applied: []` when the database is already up to date, and then exits.

### Automatic Migrations vs HTTP Readiness

`flick-main` always runs `Database.Migrate.run Schema.migrations` automatically during startup **before** binding the HTTP listener (see [`src/Conduit/Server/Main.fl`](src/Conduit/Server/Main.fl)). Startup emits two distinct stdout lines in order:

```text
migrations applied: [1, 2]
Conduit listens on http://0.0.0.0:8000
```

- `migrations applied: [...]` (or `[]` when already migrated) means only that PostgreSQL migrations have completed — the HTTP server is **not** bound yet.
- `Conduit listens on http://0.0.0.0:<port>` means the HTTP listener has bound the port. Confirm actual readiness over HTTP using the checks below.

## 4. Verifying Readiness & Stopping

Replace `<port>` with `8000` (default and `just conduit-run`) or your overridden `PORT`.

1. **Check API + PostgreSQL readiness (`GET /api/tags`):**
   ```sh
   curl --fail --silent --show-error http://127.0.0.1:<port>/api/tags
   ```
   Expect HTTP `200 OK` with JSON `{"tags":[...]}` (`{"tags":[]}` on a fresh database).

2. **Check SPA static file serving (`GET /`):**
   ```sh
   curl --fail --silent --show-error --include http://127.0.0.1:<port>/ | head -n 20
   ```
   Expect HTTP `200 OK` with `Content-Type: text/html; charset=utf-8` and the built `index.html`. A `404 Not Found` while `/api/tags` succeeds indicates that the SPA was not built or `STATIC_DIR` does not match your working directory.

3. **Stopping & temporary vs persistent resources:**
   - **Direct binary run:** stop `flick-main` with `Ctrl-C` (`SIGINT`) or `kill <pid>` (`SIGTERM`). Your chosen PostgreSQL database and its data remain **persistent**.
   - **Disposable local run (`just conduit-run`):** stop with `Ctrl-C`; the recipe's `EXIT` trap stops the server and removes the temporary `void-conduit-run-db` Docker container, discarding all database contents. (The test recipes in [`justfile`](../../../justfile) likewise manage their own temporary containers.)
   - **Build artifacts:** `examples/conduit/server/dist/` and `examples/conduit/app/dist/` are local generated directories (gitignored) and remain on disk until rebuilt or cleaned.

## Scope & Current Limitations

- This document describes the current local and direct behavior of the Conduit example server, not a production deployment profile or operational guarantee.
- Never commit real database credentials or reuse placeholder `JWT_SECRET` values outside local development.
- [`src/Conduit/Server/Main.fl`](src/Conduit/Server/Main.fl) serves with `gracefulShutdownTimeout = None` (Flick's 20-second default); negative startup, concurrent request isolation, PostgreSQL cancellation, explicit-graceful-shutdown draining, and two concurrent isolated runs are verified by `just conduit-server-lifecycle` ([`scripts/conduit/verify_go_lifecycle.py`](../../../scripts/conduit/verify_go_lifecycle.py), [#50](https://github.com/rogerok/flick-void/issues/50)).

## Password Handling & Legacy Account Compatibility

- **Exact password preservation:** `POST /api/users`, `POST /api/users/login`, and `PUT /api/user` check blankness with `String.trim` without modifying non-blank passwords. Leading, trailing, and internal whitespace are preserved verbatim when hashing and verifying passwords. Existing `username` and `email` trimming is unchanged.
- **Validation boundaries:** Empty strings, whitespace-only strings, and explicit JSON `null` on `PUT /api/user` return `422` (`errors.password[0] = "can't be blank"`). Omitting `password` on `PUT /api/user` leaves the persisted `users.password_hash` unchanged. The 8-character minimum length applies to the original untrimmed password on registration and password change only (not on login).
- **Redaction:** Parsed passwords are held inside `opaque` redacted types (`Conduit.Server.Validate.NewPassword` and `LoginPassword`) backed by `Redacted String` so plaintext passwords do not appear in `Show` output, validation errors, or server logs.
- **Compatibility with pre-existing password hashes:** Earlier revisions trimmed leading and trailing whitespace before hashing with PBKDF2-HMAC-SHA256 (`600,000` rounds). Because password hashes are one-way, discarded edge spaces cannot be recovered from existing `users.password_hash` values, and login intentionally does **not** retry verification against a trimmed fallback or change the hashing scheme. Existing hashes therefore verify **only** their previously stored effective (trimmed) value; submitting a padded variant fails with the standard anti-enumeration `401` (`errors.credentials[0] = "invalid"`). Affected accounts can sign in with the previously effective trimmed password and optionally set a new exact password via `PUT /api/user`.

## Checks

```sh
flick test --package server --forbid-only --warnings-as-errors --target go
just conduit-api-regressions
just conduit-api
```
