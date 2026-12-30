# void-auth-pg

Go / PostgreSQL 17 adapter for `Void.Auth.Throttle`. Import `Void.Auth.Throttle.Pg` as `Pg`. Include `Pg.migration version` once in the ordered application plan passed to `Void.Db.Pg.migrate`. Keep the assigned version stable and use a trusted schema/search path. Use PostgreSQL `READ COMMITTED`; a transaction with an older snapshot cannot safely read after waiting for another login.

## Login

Call `Pg.guard_password_login signing_key policy attempt`, or `Pg.guard_login_with signing_key policy verifier attempt` for a custom `Pg.PasswordVerifier`. Both callbacks must be sendable (`^{}`) for the deadline fiber. Use a **dedicated** `Void.Auth.Secret.SigningKey` containing at least 32 random bytes, shared across processes. Rotation starts fresh buckets. Only HMAC-SHA256 digests of canonical bucket keys and numeric snapshots reach the throttle database. Never log inputs, credentials or lookup results. Use the same normalized identifier for account key derivation and lookup, a trusted peer address and trusted Unix seconds (including for cleanup).

An attempt has `keys`, `now`, `password` and `load_candidate`. Use the provided `Database` in the callback; let `Sql.DbError`, `Sql.EncodeError` and `Sql.DecodeError` escape. Return `None` **only** for a confirmed miss. Keep callbacks bounded and read-only; do not start a second pool, nest another login or perform session issuance there. Supply a valid matching-cost `dummy_hash` for custom verifiers.

Only `Ok (SignedIn account)` authorizes a session, and only after the outermost transaction commits. Prefer a top-level login: nested transactions are savepoints and retain locks until outer settlement. Handle the other core outcomes unchanged. Deny login on any `Err`, including `CommitUnknown` and `DeadlineExceeded`; do not automatically replay. Return generic responses without driver details or account-existence hints.

## Operations

The adapter locks all enabled keys, including absent keys, in ordered transaction-scoped advisory locks. It row-locks existing entries against cleanup before loading a fresh snapshot. The core checks, verifies and settles against a private working set; changed rows flush before commit. This holds **one pool connection per in-flight login**, including queued lock waits and password hashing. Size and rate-limit accordingly. Configure finite `Database.PgConfig.acquire_timeout_ms` and `statement_timeout_ms` (for example 2000 and 10000) and limit concurrent hash work. The lock command caps lock waits at three seconds. A 15-second interruption deadline includes pool acquisition; uninterruptible callbacks and a commit already in flight can delay return.

Schedule `Pg.purge_expired` with a validated `Pg.purge_request cutoff batch_size` (1–1000). Each call deletes at most that many expired rows by the expiry index. Locked rows are skipped; a short batch is not evidence that no expired rows remain. Run again on the next maintenance cycle.
