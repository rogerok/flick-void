---
status: accepted
---

# Pure MVU `Void.Submit` core and 4-outcome write classification over `Http.Client`

`Void.Submit` is structured as a pure Model-View-Update state machine (`SubmitModel`, `SubmitMsg`, 3-variant `SubmitEffect`, explicit `Binding`, and read-only `SubmitView` projection) decoupled from Flick UI's `Form` component, and its Conduit HTTP transport (`S3`) is built directly over `Http.Client` (raw HTTP status + typed `HttpClientError`) rather than `HttpApi.call`. Separating pure state transitions from UI widgets keeps `T01`–`T09` deterministic across Flick VM, Go, and JS, while direct `Http.Client` status and error inspection enables sound classification of the 4 write outcomes (`Accepted`, `ConfirmedFailure`, `CommittedWithoutPayload`, `UncertainOutcome`) without conflating a `201` decode failure or a lost response with a confirmed rejection.

## Considered Options

- **Couple `Void.Submit` to Flick UI `Form` and `HttpApi.call`:** ties submission state transitions to the JS-only UI layer (blocking pure VM/Go verification) and hides raw HTTP status behind `HttpApi.call` typed client errors, making it impossible to distinguish a confirmed `201` whose body failed to decode (`CommittedWithoutPayload`) from an unconfirmed transport failure (`UncertainOutcome`).
- **Pure MVU core + explicit `Binding` + `Http.Client` transport (chosen):** keeps `void-submit-contract` and `void-submit-core` 100% pure, `foreign`-free, and portable across VM, Go, and JS; projects read-only `SubmitView` into JS-only `void-submit-ui`; and lets `conduit-transport` classify `201` + decode failure as `CommittedWithoutPayload`, `401`/`403`/`404`/`422` as `ConfirmedFailure`, and `TransportError`/`5xx`/unexpected statuses as `UncertainOutcome`.

## Consequences

- `packages/void-submit-contract` and `packages/void-submit-core` have zero UI, HTTP, JWT, or DB dependencies and can be tested deterministically by controlled event delivery order on VM, Go, and JS.
- `UncertainOutcome` and `CommittedWithoutPayload` always reconcile via `ReloadScope` (`GET`) and explicit user decisions (`ResumeEditingKeepDraft` / `ConfirmAlreadySaved` / `RetryReload`), never via automatic `SendWrite` retries.
- Conduit transport owns explicit URL construction (without doubling `/api`), `Authorization: Token <jwt>` header injection, and raw HTTP status mapping over `Http.Client` rather than relying on `HttpApi.Inject` alone.
