# VOID-08 v1 · Numeric boundaries

Review changed production behavior and its reachable callers only. Exclude test-only companions, intentional negative fixtures, generated and vendored code. Where evidence is missing, name the unresolved step (UNKNOWN), not a defect.

For each reachable Go, Flick VM or JS runtime, identify the parser's accepted domain, signedness and exact representable range at each conversion. Include intermediate additions and pagination products, Float rounding, counter exhaustion, DB parameter and column widths and the receiving client's decoder. Do not infer the host representation from a Flick type name or from another target.

Probe min−1, min, min+1, max−1, max, max+1, zero and negative values where meaningful. Include a large value that aliases another valid value. Inspect the check **before** the first loss. Distinguish invalid text, representable but out-of-domain input, and valid input that cannot cross the next boundary.

- Report: an exact identifier `9007199254740993` sent to a binary64-only integer consumer becomes `9007199254740992`, another allowed key. Cite the producer and decoder. Preserve exact encoding per contract or use its specified rejection before conversion.
- Report: for a proven unsigned 32-bit wrapping product, `65536 × 65537` becomes `65536`. A nonnegative check after multiplication cannot protect the offset. Check operands against the destination bound before multiplying.
- Accept: the maximum page index and size provably fit in the intermediate and destination, or an exact wider product is range-checked before binding. For a signed 64-bit column the endpoints are −9223372036854775808 and 9223372036854775807; neither adjacent outside value fits.

Do not invent a status, clamp, rollover or retry. Report one numeric cause even if a stale generation later matches; use VOID-10 for an independent ordering failure.
