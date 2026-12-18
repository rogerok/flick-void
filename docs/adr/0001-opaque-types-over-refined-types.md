---
status: accepted
---

# Use opaque types with `parse` instead of `refined type`

All invariant-bearing domain types in `flick-void` (such as validated form inputs required by `T12`) are encoded as `opaque` types (hiding constructors) paired with explicit `parse` / smart constructors returning `Result <DomainError> T`, rather than Flick's `refined type` or transparent `type alias`. Flick 0.3's Go backend rejects `refined type` with `FLICK-P012`, whereas `opaque` ADTs compile identically across `js`, `vm`, and `go` while preserving a strict compile-time type boundary that transparent aliases cannot enforce.

## Consequences

- Every validated domain type exposes a uniform, explicit `Result` error channel describing *why* validation failed instead of collapsing failures into booleans or untyped strings.
- Compile-time checking of constant literals provided by `refined type` is deferred until the Go backend supports it (or an optional plugin is explicitly adopted).
- Transparent `type alias` records remain allowed only for plain read-only projections, wire DTOs, or option records — never as unchecked domain-invariant inputs.
