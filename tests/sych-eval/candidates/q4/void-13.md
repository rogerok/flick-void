# VOID-13 v1 — Can operators choose the right response?

Maintainers · advisory. Inspect changed production error mappings in Void and Conduit, including pure return values and adapter diagnostics. Exclude tests and companions, generated files, vendor code and fixtures. Own lost operational distinctions, not an incorrect business decision or credential disclosure (VOID-04). Never report the same cause twice.

Cite the affected mapping line. Follow two reachable failures through their typed results and existing signals to the observer. Show which distinct actions can no longer be chosen. A shared client status or the absence of a log line is insufficient. Prefer retaining an existing bounded reason over adding instrumentation.

**Report:** a stored-session key derivation failure skips lookup. A completed lookup can instead find no record. If both become `Revoked` with no other signal, operators counting revocations cannot separate a service incident from an ordinary missing session. Preserve `CryptoUnavailable` for the first path and `Revoked` for the second; both still reject. Similarly, an entropy source returning the wrong byte count calls for checking that source, not treating every issuance failure as a key service failure.

**Pass:** the same safe rejection reaches both clients while the application can distinguish typed causes or an existing adapter already records distinct stages. Keep the application outcome, fail-closed behavior and public response intact. If a signal is needed, suggest a finite stage/outcome pair at the effect boundary. Never add logging to a pure core, replace typed errors with strings, or propose raw errors, payloads, credentials, personal data or per-user/request labels.
