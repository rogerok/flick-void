---
status: accepted
---

# Operation-first REST and opt-in OpenAPI over typed `void-core` extension slots

Void separates package extensibility (`void-core`), transport-independent REST operations (`void-rest`), and explicit contract publication/export (`void-openapi`) as three composable packages built around pure `std`-only cores and thin `@when "go || js"` `Http.Router.Route` adapters, rather than wrapping Flick `0.5.0`'s `Layer.merge`, `Http.Router.router`, or `HttpApi` (`#53`). Packages contribute typed values into another package's nominal `Slot tag item` with named stages and explicit `Before`/`After` constraints resolved deterministically at the app assembly boundary (`void-core`); domain operations declare a mandatory `AccessMode`, enforce `Void.Policy.Permit`, parse strict queries without silent duplicate-scalar overwrites, and project uniform `Void.Http.Problem` payloads while mounting directly into `Http.Router.router` (`void-rest`); and OpenAPI 3.1 documents plus compatibility diffs export strictly from explicitly constructed `Publication` entries collected into named `PublicationSet`s via a `void-core` slot (`void-openapi`).

## Considered Options

- **Wrap `Layer.merge` / `service` for package extensions:** Flick `0.5.0` enforces single-provider ownership on services (`FLICK-E004`), and polymorphic wrappers over `Layer.merge` silently break `FLICK-E004` (`#53`).
- **Build `void-rest` and `void-openapi` solely as wrappers over `HttpApi` and `HttpApi.openapi`:** violates `#53`, fails Flick `0.5.0` VM lowering (`FLICK-P012`) and JS `rt` `Codec.transform_as` OpenAPI export, inherits `httpapi_server.go`'s silent overwrite of duplicate scalar query keys (№108) and hardcoded non-RFC-9457 `400`/`401` JSON shapes, and lacks opt-in publication sets (№111, №116), undocumented custom-rule strict checks (№118), and compatibility diffing (№129).
- **Use an open boolean flag (`published : Bool`) on routes and heterogeneous string-keyed extension maps:** violates `VOID-06`, invites accidental exposure of internal routes, and sacrifices compile-time `FLICK-T003` guarantees between slots and between unpublished operations and OpenAPI export.
- **Pure `void-core` nominal slots + operation-first `void-rest` + opt-in `void-openapi` with plain `Http.Router.Route` adapters (chosen):** preserves `FLICK-E002`/`FLICK-E004`, keeps all pure cores 100% portable across VM, Go, JS `rt`, and JS `effect`, enforces `FLICK-T003`/`FLICK-T001` at extension, `Permit`, `NoContent`, and publication boundaries, and composes cleanly alongside native `HttpApi`, `Void.Http.Ssr`, and `Void.Ws.Server` on one listener.

## Consequences

- `packages/void-core` stays strictly `std`-only with no `void-auth` or `void-policy` dependency and, per `VOID-01`, imports no Conduit, UI, HTTP, JWT, or DB packages; `packages/void-rest` and `packages/void-openapi` keep their domain cores `std`-only across all four targets and isolate `http = "0.5.0"` bindings under `@when "go || js"`.
- Mounted REST operations remain unpublished by default; passing an unpublished operation into `void-openapi` export fails compilation with `FLICK-T003`, and attempting to publish a protected operation under a weaker access level fails explicitly (`AccessWideningNotAllowed`).
- Applications continue to call Flick's `Layer.merge`, `provide`, `scope`, `Http.Router.router`, `Http.Server.serve`, and native `HttpApi` directly at the composition root without wrapper layers.
