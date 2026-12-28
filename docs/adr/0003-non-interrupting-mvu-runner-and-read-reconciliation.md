---
status: accepted
---

# Non-interrupting browser MVU effect runner and `ReadVersion`-correlated reconciliation

Browser adapters for `Void.Submit` dispatch `SubmitMsg` events through an `{Async, Atom.Write}` callback (`SubmitFormProps.on_msg`) that atomically updates `SubmitModel` and enqueues emitted `SubmitEffect` values onto an unbounded `Queue` drained by a `FiberSet` owned by `Ui.on_mount`, rather than executing HTTP work inside `Ui.watch` or `Atom.query`. All list reads — including `ReloadScope` emitted after `UncertainOutcome` (`T07`) or `CommittedWithoutPayload` (`T08`) — route through `Conduit.Thread.request_fresh_snapshot`, correlating pending `AttemptRef` reconciliations with the bumped `ReadVersion` so a pre-write in-flight `GET` can never falsely settle a post-write reconciliation.

## Considered Options

- **Execute `SubmitEffect` / `ThreadEffect` inside `Ui.watch`:** in Flick `0.4.0`, `Ui.watch` interrupts the previous task whenever any watched atom changes; mutating the draft during `AllowEditDuringSubmit` (`T06`) or queuing a second effect during a read/write race (`T10`) would cancel an in-flight `POST` or `GET`.
- **Back comment lists with `Atom.query` and bypass `ThreadStore` for `ReloadScope`:** loses explicit `Cold` vs. `Warm []` semantics (`T10`), keyed `append`/`replace`/`upsert`/`remove` mutations (`T11`), and `ReadVersion` ordering between a pre-write `GET` and an `UncertainOutcome`/`CommittedWithoutPayload` reload.
- **Non-interrupting `Queue` + `FiberSet` in `Ui.on_mount` and `ReadVersion`-correlated `ThreadStore` reconciliation (chosen):** keeps `SubmitModel` and `ThreadStore` transitions synchronous and pure, executes concurrent HTTP commands without interrupting in-flight writes, cleans up automatically on unmount when the `Ui.on_mount` `scope` closes, and enforces `T06`–`T11` uniformly.

## Consequences

- `Void.Submit.Ui.SubmitFormProps.on_msg` carries `{Async, Atom.Write}` so callers can offer into an unbounded `Queue` synchronously from `Action.queue` / `Action.exhaust` without blocking input or submit handlers.
- `ReloadCompleted { attempt, outcome }` is delivered to `Void.Submit.Core` only when a `FetchThread` carrying `read_version >= target_read_version` completes (succeeds or fails), guaranteeing stale pre-write reads never satisfy `UncertainOutcome` or `CommittedWithoutPayload` reconciliation.
- Unmounting the form or switching `(SessionId, ArticleSlug)` closes the component scope or resets `FormInstanceId` and evicts the prior session's `ThreadStore` entries, preventing late replies from mutating newer drafts or foreign sessions (`T05`, `T09`).

> [!NOTE]
> **Amendment ([ADR-0004](0004-backend-and-contract-scope-over-flick-ui.md)):** The `Ui.on_mount` `Queue` + `FiberSet` + `Atom.Write` browser runner workaround applies only while Void is pinned to pre-MVU Flick `0.5.0` (`f3d9be1`). Once Void upgrades past `bondiano/flick-lang#2754` (`#57`), `packages/void-submit-ui` is retired and browser command execution moves to `flick-ui`'s native MVU runtime (`Ui.Core`/`Ui.Command`). The `ReadVersion`-correlated reconciliation guarantees (`T07`, `T08`, `T10`, `T11`) remain in effect.
