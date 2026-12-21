---
status: accepted
---

# Use opaque types with `parse` for domain and form boundaries

All invariant-bearing form and domain boundaries in `flick-void` that require a custom `<DomainError>` channel, multi-field invariants, or compile-time separation between unvalidated and validated values (such as `T12`) are encoded as `opaque` types (hiding constructors, typically `opaque unboxed type` for single-field wrappers) paired with explicit `parse` / smart constructors returning `Result <DomainError> T` — never transparent `type alias` definitions. Flick 0.4.0 compiles `refined type` across Go, Flick VM, and JS, so `refined type` is permitted for simple single-base primitive invariants where `SchemaError` suffices, while `opaque` remains mandatory whenever domain-specific error types or cross-field rules are required.

## Considered Options

- **Require `opaque` everywhere and forbid `refined type`:** unnecessary once Flick 0.4.0 supports `refined type` across Go, VM, and JS, and forces boilerplate for simple schema-level primitive constraints.
- **Use `refined type` for form validation boundaries:** collapses validation failures into `SchemaError` instead of typed `<DomainError>` / `FieldError field` channels and cannot naturally express cross-field invariants or custom form policies.
- **Use `opaque` for custom-error/multi-field boundaries and allow `refined type` for single-base primitives (chosen):** preserves strict compile-time boundaries (`T12`) and rich typed error channels without rejecting idiomatic Flick 0.4.0 primitives where `SchemaError` is enough.

## Consequences

- Every validated form or domain input crossing into a wire encoder (or needing custom `<DomainError>` / multi-field invariants, such as `T12`) uses an `opaque` type hiding its constructors and exposes a `Result`-returning smart constructor with domain-specific errors.
- Simple single-base primitives outside custom-error form boundaries — where `SchemaError` alone suffices (such as non-empty schema strings or bounded integers on wire DTOs) — may use `refined type` across Go, Flick VM, and JS.
- Transparent `type alias` records remain allowed only for plain read-only projections (e.g. `SubmitView`), wire DTOs, or option records — never as unchecked domain-invariant inputs.
