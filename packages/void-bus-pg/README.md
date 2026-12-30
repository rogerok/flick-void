# Void.Bus.Pg

Go / PostgreSQL 17 adapter for `Void.Bus.Outbox`. Install `migration version` once in the application's ordered `Void.Db.Pg.migrate` plan with a permanent version. Use the same trusted schema/search path for migrations and workers. The schema owns `void_bus_*` objects; append through the port rather than writing rows directly.

`outbox_store codec` accepts a caller's pure `PayloadCodec a` mapping typed values to and from PostgreSQL text (`None` rejects a value). Use a compatible codec for every event on a topic. `processed_event_store` stores the first timestamp for each `(subscriber, event_id)`. Both ports use the provided `Database`; neither creates a pool. For an atomic domain write, return any store error from `Void.Db.Pg.transaction` rather than ignoring it. See [the executable example](../../tests/bus-pg/src/Acceptance/Main.fl) for a generated order ID, append and nested rollback. An inner success is provisional. Never automatically repeat a write after `CommitUnknown` or an ambiguous backend failure.

Append takes a transaction-scoped lock on the topic and partition before allocating the sequence. Hash collisions may serialize unrelated appends, not change their order. When appending to multiple partitions in one transaction, take them in a consistent order. Gaps after rollback are normal. Sequences and versions use positive PostgreSQL `bigint` through 9223372036854775807; exhaustion returns `StoreFull` without wraparound. Clocks are finite Unix seconds (`float8`), not integer milliseconds.

## Competing workers

Build each request with `relay_request subscriber topic policy now`. A non-finite Unix timestamp returns `Err Bus.InvalidTimestamp` before the worker can acquire a lock.

Call `relay_one codec request handler` outside any transaction, using the same logical subscriber for all workers on a topic. This is one delivery stream per outbox entry, not fan-out. Schedule independent calls on multiple workers; do not use the core's serial `relay_batch` for competing workers. `Idle` means no available head, not an empty queue. A locked head, future retry or unresolved dispatch blocks its partition, not unrelated partitions.

Before invoking a handler the worker commits a `NeedsReconciliation` reservation, advances the attempt and reserves the subscriber/event key. Settlement consumes a second version. Acknowledgement and the processed mark are atomic. `UncertainOutcome`, interruption or lost settlement can leave the fence in place indefinitely. No expiry or automatic redelivery. A deduplicated entry is acknowledged without an attempt. Effects outside PostgreSQL are **not exactly once**; use downstream idempotency keys.

To reconcile, first stop or otherwise exclude the old worker and verify downstream state. Read the current snapshot with `list_entries`, then use `Void.Bus.Outbox.mark_reconciled_ack` if applied, or `requeue_reconciled` only if known not applied. The former also records the reserved processed key. A stale snapshot cannot settle the replacement generation. Do not reconcile on age alone: a live handler also has a reservation.

Run `python3 scripts/check-adapters.py --only bus-pg` from the repository root for the independent-connection and competing-process acceptance checks.
