# Void.Bus.Pg

Go / PostgreSQL 17 adapter for `Void.Bus.Outbox`. For a new installation include `migration 1` followed by `reservation_migration 2` in the application's ordered `Void.Db.Pg.migrate` plan, choosing permanent free versions. On upgrade, stop workers, keep all existing steps and versions unchanged, and append `reservation_migration` at the next free version before restarting with the new adapter. Existing `uncertain` entries stay uncertain. Use the same trusted schema/search path for migrations and workers. The schema owns `void_bus_*` objects; append through the port rather than writing rows directly.

`outbox_store codec` accepts a caller's pure `PayloadCodec a` mapping typed values to and from PostgreSQL text (`None` rejects a value). Use a compatible codec for every event on a topic. `processed_event_store` stores the first timestamp for each `(subscriber, event_id)`. Both ports use the provided `Database`; neither creates a pool. For an atomic domain write, return any store error from `Void.Db.Pg.transaction` rather than ignoring it. See [the executable example](../../tests/bus-pg/src/Acceptance/Main.fl) for a generated order ID, append and nested rollback. An inner success is provisional. Never automatically repeat a write after `CommitUnknown` or an ambiguous backend failure.

Append takes a transaction-scoped lock on the topic and partition before allocating the sequence. Hash collisions may serialize unrelated appends, not change their order. When appending to multiple partitions in one transaction, take them in a consistent order. Gaps after rollback are normal. Sequences and versions use positive PostgreSQL `bigint` through 9223372036854775807; exhaustion returns `StoreFull` without wraparound. Clocks are finite Unix seconds (`float8`), not integer milliseconds.

## Recovering a serial batch

Call `Void.Bus.Outbox.relay_batch` outside any transaction, using PostgreSQL's default **READ COMMITTED** isolation. A fixed snapshot can miss a newly committed acknowledgement even after the consumer lock becomes available. Batch admission refuses other isolation levels with `StoreBackendError "unsupported_isolation"` before dispatch.

Reservation and deduplication both use `OutboxStore.admit`; `transition` accepts only settlement or recovery of an existing reservation. A failed or unconfirmed reservation never authorizes a handler. After interruption or a lost response, inspect `list_entries` rather than replaying the write. A `Reserved` entry blocks its partition even if the handler never started. It does not expire.

When a separate consumer ledger confirms a duplicate, the adapter records the local processed mark and the acknowledgement in one transaction. Other topics and `relay_one` then see the mark without access to that ledger. Its timestamp is the first local observation, not the original external delivery time.

A reservation also holds `(subscriber, event_id)` across **all** topics in the same store. While the owner is `Reserved` or awaiting reconciliation, another row with that key blocks its own partition, even if a processed mark was saved. The duplicate itself consumes no attempt, batch slot or report count; later eligible rows in its partition count as FIFO blocks. Other partitions and other subscribers can progress. A busy key is not a stale generation or a database failure.

First stop or otherwise exclude the old worker. Pass the current `Reserved` entry to `Void.Bus.Outbox.recover_reservation` to move it to `NeedsReconciliation` without releasing its key. Then check the external outcome: call `mark_reconciled_ack` if applied, `requeue_reconciled` only if definitely not applied, or leave it halted if unknown. Operator ACK records the subscriber's processed mark atomically with settlement, so subsequent duplicates settle without dispatch. Requeue releases the reservation but does not erase any processed mark. A stale snapshot cannot settle a new attempt. The handler's processed mark and batch settlement are separate writes; external effects are not exactly once.

## Competing workers

Build each request with `relay_request subscriber topic policy now`. A non-finite Unix timestamp returns `Err Bus.InvalidTimestamp` before the worker can acquire a lock.

Call `relay_one codec request handler` outside any transaction, using the same logical subscriber for all workers on a topic. This is one delivery stream per outbox entry, not fan-out. Schedule independent calls on multiple workers; do not use the core's serial `relay_batch` for competing workers. `Idle` means no available head, not an empty queue. A locked head, future retry or unresolved dispatch blocks its partition, not unrelated partitions.

Before invoking a handler the worker commits a `NeedsReconciliation` reservation, advances the attempt and reserves the subscriber/event key. Settlement consumes a second version. Acknowledgement and the processed mark are atomic. `UncertainOutcome`, interruption or lost settlement can leave the fence in place indefinitely. No expiry or automatic redelivery. A deduplicated entry is acknowledged without an attempt. Effects outside PostgreSQL are **not exactly once**; use downstream idempotency keys.

To reconcile, first stop or otherwise exclude the old worker and verify downstream state. Read the current snapshot with `list_entries`, then use `Void.Bus.Outbox.mark_reconciled_ack` if applied, or `requeue_reconciled` only if known not applied. The former also records the reserved processed key. A stale snapshot cannot settle the replacement generation. Do not reconcile on age alone: a live handler also has a reservation.

Run `python3 scripts/check-adapters.py --only bus-pg` from the repository root for the independent-connection and competing-process acceptance checks.
