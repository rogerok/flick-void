# Void.Jobs.Pg

Go only, PostgreSQL 17. Include `Pg.migration version` once in the full ordered
plan passed to `Void.Db.Pg.migrate`. Keep that version and the database schema
stable. Use a trusted search path and the same provided `Database` for all calls.

```flick
import Database exposing (Database)
import Void.Jobs as Jobs
import Void.Jobs.Pg as Pg

lookup : Jobs.JobId ->{Async, Database} Result Pg.Failure (Option (Jobs.JobRecord String))
let lookup id =
  let store = Pg.job_store String.json
  Pg.attempt (fun () -> store.get_job id)
```

`job_store` accepts your `PureCodec Json payload`. Bind derived codecs at module
scope (`let mail_codec = Codec.json Mail.schema`); the store cannot retain
scoped captures. Use a stable codec for all workers reading a queue.
JSON text is stored as data, not SQL. Identifiers are
case-sensitive. Failure reasons are PostgreSQL text; keep them free of secrets.

Wrap a worker operation (including `Jobs.run_next`) in `Pg.attempt` **in the
worker fiber**. A successful lookup can return `None`; a broken database,
malformed row or rejected payload instead returns an outer `Err`. Ordinary
`Jobs.JobError` values stay in the inner result. No driver messages are
returned. `Db.CommitUnknown` means the write may have happened: reconcile it,
never blindly replay. A claim whose payload cannot be decoded rolls back;
repair the row or codec before trying again.

- Enqueue deduplicates by queue and key without changing the existing row.
  A missing ID allocates `job-N`, skipping collisions. Sequences can have gaps.
- Claim uses explicit finite Unix seconds, earliest due time and then insertion
  order among unlocked rows. It skips locked rows, including during the
  queue-local exhausted lease sweep. A skipped row is eligible on a later call.
- Fencing uses one uncached non-cycling PostgreSQL `bigint` sequence, transported
  exactly as Flick `BigInt`. After `9223372036854775807` the operation fails
  with `Db.DatabaseFailure "2200H"`; do not reset or cycle the sequence.
- A heartbeat must precede expiry and cannot shorten the lease. As in
  `Void.Jobs`, settlement checks the active token, not wall time. Reclaim or
  expiry sweep invalidates the old token. Uncertain results stay parked until
  `resolve_as_succeeded` or `requeue_after_reconciliation`.
- Mutations use one transaction, or a savepoint in a caller transaction. Do not
  dispatch handlers until the outer claim commit is confirmed. Fencing protects
  the row, not external side effects. Handlers should be idempotent.

Run `python3 scripts/check-adapters.py --only jobs-pg` from the repository root
for the disposable PostgreSQL integration checks.
