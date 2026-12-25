# Conduit Server (`examples/conduit/server`)

Go-targeted Flick HTTP server implementing the RealWorld Conduit API over PostgreSQL.

## Password Handling & Legacy Account Compatibility

- **Exact password preservation:** `POST /api/users`, `POST /api/users/login`, and `PUT /api/user` check blankness with `String.trim` without modifying non-blank passwords. Leading, trailing, and internal whitespace are preserved verbatim when hashing and verifying passwords. Existing `username` and `email` trimming is unchanged.
- **Validation boundaries:** Empty strings, whitespace-only strings, and explicit JSON `null` on `PUT /api/user` return `422` (`errors.password[0] = "can't be blank"`). Omitting `password` on `PUT /api/user` leaves the persisted `users.password_hash` unchanged. The 8-character minimum length applies to the original untrimmed password on registration and password change only (not on login).
- **Redaction:** Parsed passwords are held inside `opaque` redacted types (`Conduit.Server.Validate.NewPassword` and `LoginPassword`) backed by `Redacted String` so plaintext passwords do not appear in `Show` output, validation errors, or server logs.
- **Compatibility with pre-existing password hashes:** Earlier revisions trimmed leading and trailing whitespace before hashing with PBKDF2-HMAC-SHA256 (`600,000` rounds). Because password hashes are one-way, discarded edge spaces cannot be recovered from existing `users.password_hash` values, and login intentionally does **not** retry verification against a trimmed fallback or change the hashing scheme. Existing hashes therefore verify **only** their previously stored effective (trimmed) value; submitting a padded variant fails with the standard anti-enumeration `401` (`errors.credentials[0] = "invalid"`). Affected accounts can sign in with the previously effective trimmed password and optionally set a new exact password via `PUT /api/user`.

## Checks

```sh
flick test --package server --forbid-only --warnings-as-errors --target go
just conduit-api-regressions
just conduit-api
```
