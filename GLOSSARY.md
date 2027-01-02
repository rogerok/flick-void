# Void

A type-safe fullstack framework in Flick sharing typed contracts across Go + JS and Flick VM + JS targets.

## Submission & Draft Lifecycle

**Draft**:
The user's current, unsubmitted form input held by one form instance before it becomes a confirmed server record.
_Avoid_: Buffer, form state, raw input

**Draft Revision**:
A monotonically increasing identifier of edits to a draft, used to match field validation errors to the exact snapshot that was submitted and to preserve newer edits during concurrent submission.
_Avoid_: Request version, row version, counter

**Form Instance**:
A mounted lifecycle scope of one form bound to a specific session and target resource; remounting or switching context starts a new instance.
_Avoid_: Screen, widget, session

**Submission Attempt**:
One user-initiated intent to execute a write operation from a specific draft revision; duplicate clicks while an attempt is in flight do not create a new attempt.
_Avoid_: Request, call, auto-retry

**Command Generation**:
A monotonic identifier assigned to each dispatched submission attempt within a form instance so stale responses delivered after a newer attempt or context switch are discarded.
_Avoid_: Version, sequence, draft revision

**Validated Value**:
A domain value that has passed explicit validation and is wrapped in an opaque type boundary so unvalidated drafts cannot reach a wire encoder.
_Avoid_: Clean string, trimmed text, alias

**Edit Policy**:
The rule governing whether a user may modify a draft while a submission attempt is in flight, locking input by default or preserving concurrent edits.
_Avoid_: Readonly flag, disabled state

**Field Error**:
A validation problem bound to a specific field identity and its dependent fields so editing any affected field hides stale errors without discarding unrelated errors.
_Avoid_: String error, form error

**Confirmed Failure**:
A server or transport outcome that reliably proves the write did not take effect (such as validation rejection `422`, `401`, or `404`), allowing the user to fix and submit a new attempt.
_Avoid_: Error, timeout, generic failure

**Uncertain Outcome**:
A write outcome where the server may have committed the mutation but no authoritative response was observed (such as a dropped connection, timeout, or unconfirmed `5xx`); requires read reconciliation and explicit user decision, never an automatic write retry.
_Avoid_: Failed request, network error, retryable write

**Committed Without Payload**:
A write outcome where the server reliably confirmed persistence of the mutation, yet the full resulting entity body is unavailable and must be obtained by reading rather than re-submitting.
_Avoid_: Partial success, uncertain outcome

## Read Model & Collections

**Thread Scope**:
The isolated partition key `(session, article slug)` that owns a comment list snapshot so separate articles or user sessions never share or overwrite each other's comments.
_Avoid_: Global cache, shared store

**Read Version**:
A monotonic marker for a thread scope advanced by confirmed local writes so an older in-flight read snapshot cannot roll back newer confirmed mutations.
_Avoid_: Draft revision, row version, command generation

**Cold Snapshot**:
A thread scope whose initial server list has never been loaded yet, distinct from a warm empty list; confirming a write on a cold snapshot triggers a full read.
_Avoid_: Empty list, null cache

**Warm Snapshot**:
A thread scope holding a previously loaded server list where confirmed writes can be applied locally and coalesced with background reloads.
_Avoid_: Cached array, local copy

**Row Version**:
A server-side optimistic concurrency token on a stored database record used to detect conflicting concurrent writes.
_Avoid_: Read version, draft revision

## Security Boundaries

**Viewer Key**:
A non-secret, opaque identifier representing an authenticated user in session partitions and thread scopes, never containing or derived from raw auth credentials.
_Avoid_: Auth token, JWT, user secret

**Credential Marker**:
A transparent type alias (such as `Credential String`) that documents secret intent in signatures without providing runtime redaction or isolation.
_Avoid_: Encrypted token, protected secret

**Signing Key**:
An opaque, validated non-empty cryptographic key that prevents unvalidated inputs from reaching signing operations, masks the key itself in display and diagnostics, and allows deliberate access to its underlying material only at a cryptographic boundary; anything derived after disclosure remains the caller's responsibility.
_Avoid_: Secret string, raw key bytes, env token

## Authentication

**Auth Attempt**:
The three-state outcome of evaluating one authentication method: credentials absent (allowing fallback to the next method), rejected (stopping resolution immediately), or accepted with a subject and method tag.
_Avoid_: Optional user, nullable token, soft failure

**Identity**:
An opaque verified caller value pairing an authenticated subject with the authentication method that proved it, constructible only by the authentication pipeline.
_Avoid_: Raw user, session payload, unchecked account

**Viewer**:
The typed request caller context distinguishing an anonymous guest from an authenticated identity across optional and required operations.
_Avoid_: Nullable session, current user flag, anonymous struct

**Session Strategy**:
An explicit choice of how issued sessions are represented and revoked — bounded-TTL stateless token, versioned token for mass revocation, or server-stored handle for selective revocation — with no hidden global default.
_Avoid_: Default token, global session mode, auth preset

**Token Version**:
A monotonically increasing per-subject marker embedded in versioned tokens and compared against the subject's current version so advancing it immediately supersedes all previously issued tokens.
_Avoid_: Draft revision, read version, row version

**Session Handle**:
An opaque, redacted bearer credential representing a server-stored session whose raw value never enters logs or persistence layers.
_Avoid_: Session string, raw cookie value, session key

**Session Key**:
The non-secret cryptographic digest of a session handle used to index and selectively revoke stored sessions without persisting replayable credentials.
_Avoid_: Session handle, raw token, secret key

**Auth Scheme**:
An explicit HTTP `Authorization` scheme (such as `Token` or `Bearer`) matched case-insensitively against an application's non-empty allow-list before credential verification.
_Avoid_: Header prefix, raw auth string

**Cookie Policy**:
An opaque, validated browser session-cookie delivery policy that always enforces `HttpOnly`, an explicit transport security profile (`__Host-` host-only HTTPS by default, scoped HTTPS, or explicit local HTTP development opt-out), and an explicit session lifetime.
_Avoid_: Cookie flags, boolean secure toggle, raw Set-Cookie options

**Cookie Credential**:
A syntactically validated, redacted session credential extracted from a unique matching HTTP `Cookie` pair before authentication verification.
_Avoid_: Raw cookie string, parsed cookie map, verified session

**Client Key**:
An opaque, redacted caller-source identifier (such as a normalized IPv4 address, an IPv6 `/64` prefix, or a trusted custom client identifier) used to scope brute-force and spraying contours without trusting spoofable proxy headers.
_Avoid_: Raw IP string, X-Forwarded-For value, host header

**Account Key**:
An opaque, redacted non-PII identifier derived from a normalized account handle so throttling stores and diagnostics never retain raw emails or usernames.
_Avoid_: Raw email, username string, account ID

**Throttle Decision**:
The explicit outcome — allowed, or throttled with a required retry delay — produced by evaluating active rate-limit contours before credential verification.
_Avoid_: Boolean lock flag, sleep delay, HTTP 429

**Throttle Policy**:
An opaque configuration of decaying-window and exponential-backoff contours across client-account pairs, clients, and soft-capped accounts that limits brute-force and spraying attempts without exposing account existence or enabling long lockout denial of service.
_Avoid_: Global retry count, static lockout timer, flat config map

## Authorization

**Policy**:
A pure rule evaluating an authenticated subject and a target resource into an access decision, independent of HTTP or transport layers.
_Avoid_: Guard, middleware check, permission flag

**Access Decision**:
The binary outcome — allow, or deny with a typed reason — produced by evaluating a policy for a subject and a target resource.
_Avoid_: Boolean check, HTTP 403, auth result

**Permit**:
An opaque capability token issued exclusively after a policy grants access, required by protected write operations so unauthorized resources cannot reach them at compile time.
_Avoid_: Authorized flag, checked ID, bypass token

## Browser Write Protection

**Security Decision**:
The binary outcome — allowed, or rejected with a typed reason — produced by evaluating a browser write-protection check on a request.
_Avoid_: Boolean guard, HTTP 403, middleware flag

**Trusted Origin**:
An opaque, normalized web origin (`scheme://host[:port]` without path, query, or fragment) explicitly authorized to submit cross-origin write requests.
_Avoid_: Origin string, host substring, allowed domain

**Origin Policy**:
An opaque rule governing whether an unsafe request's Fetch Metadata (`Sec-Fetch-Site`) and `Origin`/`Host` headers represent an allowed same-origin or explicitly trusted caller.
_Avoid_: CORS config, referrer check, raw origin list

**CSRF Token**:
An opaque, redacted anti-forgery token compared in constant time across a trusted source and a request submission so cross-site requests cannot forge state-changing writes.
_Avoid_: Raw token string, nonce alias, session ID

**Protection Scope**:
An explicit caller-defined rule choosing which incoming requests require browser write protection (such as all unsafe requests, cookie-bearing requests, or a custom predicate), keeping browser security decoupled from authentication.
_Avoid_: Global auth check, implicit cookie guess, hardcoded route list

**Security Headers Policy**:
An opaque, configurable baseline of defensive HTTP response headers attached to server responses without disrupting CORS or application-specific overrides.
_Avoid_: Raw header map, hardcoded headers, CORS policy

## HTTP Correlation, Problems & SSR Bridge

**Request ID**:
An opaque, non-secret correlation identifier propagated or generated per HTTP request and carried through structured logs, trace spans, problem responses, and response headers to link end-to-end diagnostics.
_Avoid_: Trace token, session ID, raw header string

**Problem Code**:
An opaque, stable machine-readable error code distinguishing distinct domain failure causes that share the same HTTP status code without coupling wire contracts to internal type names.
_Avoid_: Error message, exception name, status number

**Problem Document**:
A portable RFC 9457 error payload pairing an HTTP error status, a stable problem code, a human summary, and optional detail, instance reference, request ID, and field issues without exposing internal traces or secrets.
_Avoid_: Raw JSON map, exception dump, RealWorld envelope

**Public Model**:
An opaque compile-time boundary marking a view model explicitly projected for server-side HTML rendering and hydration so raw identities, redacted secrets, or request headers cannot reach rendering functions.
_Avoid_: Raw view struct, server state, session payload

**SSR Cache Policy**:
An explicit HTTP caching rule for server-rendered pages that defaults authenticated responses to private non-cacheable delivery while allowing guest pages to opt into public revalidation.
_Avoid_: Cache flag, CDN header string, static TTL

## Mail

**Email Address**:
An opaque, validated `local@domain` address preserving local-part case and lowercasing the domain while rejecting whitespace, control characters, and bare single-label domains.
_Avoid_: Raw email string, recipient text, address alias

**Mailbox**:
A validated sender or recipient pairing an email address with an optional control-character-free display name.
_Avoid_: From string, raw address pair, formatted header

**Email Body**:
An opaque, non-empty message content payload representing plain text, HTML, or multipart text and HTML, always redacted in diagnostic output.
_Avoid_: Raw HTML string, nullable body fields, body map

**Email Message**:
An opaque, transport-independent outbound email with a validated sender, bounded non-empty recipients, injection-safe subject and custom headers, typed attachments, and an explicit sensitivity classification whose diagnostics always redact message and attachment payloads.
_Avoid_: SMTP payload, MIME buffer, raw email struct

**Message Sensitivity**:
An explicit diagnostic-visibility classification (`Standard` or `Confidential`) controlling whether subject, recipients, and custom headers are masked alongside the always-redacted body and attachment payloads.
_Avoid_: Secret flag, log level, debug toggle

**Mailer**:
A transport-independent outbound mail delivery port returning either a delivery receipt or a typed delivery failure that keeps uncertain deliveries separate from retryable temporary failures.
_Avoid_: SMTP client, send function, retryable email transport

**Uncertain Delivery**:
A mail delivery outcome where the provider may have accepted and queued the message despite a lost response or timeout; distinct from a temporary failure and never eligible for blind automatic retry.
_Avoid_: Network error, temporary failure, retryable timeout

## Notifications

**Notification**:
A recipient-targeted message carrying a validated identity, a validated recipient identifier, an explicit urgency tier, and an application-defined payload independent of any delivery transport.
_Avoid_: Email job, push payload, raw alert

**Local Hour**:
A validated hour of the recipient's local day between 0 and 23 used to evaluate quiet hours deterministically without embedding timezone tables in pure routing logic.
_Avoid_: Raw hour int, UTC offset, server timestamp

**Quiet Window**:
A validated half-open interval of local hours with distinct start and end boundaries — spanning either within a single day or across midnight — during which deferrable notifications are held back.
_Avoid_: Sleep schedule, DND flag, raw hour pair

**Channel Preference**:
A recipient's explicit per-channel delivery setting — enabled, disabled, or deferred during a quiet window — evaluated after destination availability and system policy checks.
_Avoid_: Opt-out boolean, muted flag, raw preference map

**Override Policy**:
An explicit rule governing whether critical notifications may bypass quiet hours or recipient opt-out, defaulting to respecting user preferences unless the caller opts in.
_Avoid_: Force flag, bypass toggle, global override

**Delivery Plan**:
An immutable, deduplicated routing plan produced purely before any side effects occur, classifying each unique candidate channel as deliverable now or skipped for an explicit reason.
_Avoid_: Channel list, send queue, mutable dispatch state

**Dispatch Report**:
The complete, order-preserving record of per-channel outcomes produced after executing a delivery plan — distinguishing delivered, quiet-hours deferred, skipped, confirmed failure, and uncertain delivery without aborting remaining channels or auto-retrying uncertain sends.
_Avoid_: Boolean sent flag, first error, silent partial failure

## Background Jobs

**Queue Name**:
An opaque identifier partitioning background jobs into independent work streams with isolated claiming, deduplication, and expiry handling.
_Avoid_: Topic string, global queue, raw channel name

**Job Id**:
An opaque, unique identifier addressing a single stored background job across enqueue, claim, heartbeat, settlement, and reconciliation operations.
_Avoid_: Raw job string, task key, queue index

**Idempotency Key**:
An opaque caller-supplied deduplication token scoped strictly within one queue so repeated enqueue requests return the existing job without duplicating or mutating it.
_Avoid_: Global dedupe key, job ID, request hash

**Worker Id**:
An opaque identifier naming the worker instance that currently holds a leased background job.
_Avoid_: Process string, hostname, thread ID

**Lease Token**:
A strictly increasing fencing token assigned on every claim or reclaim of a background job so stale workers cannot extend leases or settle work owned by a newer claim.
_Avoid_: Lock flag, lease expiry, attempt counter, row version

**Lease TTL**:
A bounded positive duration specifying how long a claimed job remains leased to a worker before another worker may reclaim it or dead-letter an exhausted job.
_Avoid_: Infinite lock, raw timeout float, sleep duration

**Job State**:
The explicit lifecycle phase of a background job — queued, leased, retry-scheduled, succeeded, dead-lettered, or needs reconciliation — carrying only the fields valid in that phase.
_Avoid_: Status string, nullable timestamp bag, boolean flags

**Job Result**:
The four-way outcome reported when a worker settles a claimed job: completed, retryable failure, permanent failure, or uncertain failure.
_Avoid_: Success boolean, generic error, throw

**Retry Policy**:
An opaque configuration specifying maximum attempts and bounded exponential backoff limits governing automatic rescheduling after retryable failures.
_Avoid_: Unbounded retries, static sleep, retry flag

**Needs Reconciliation**:
The terminal-until-resolved lifecycle phase entered unconditionally after an uncertain job failure, preventing automatic retries until an operator explicitly resolves the job as succeeded or requeues it.
_Avoid_: Retryable failure, pending retry, failed job

## Events & Bus

**Event Envelope**:
An immutable domain message pairing a validated event identity, topic, partition key, finite occurrence timestamp, delivery attempt number, and typed domain payload.
_Avoid_: Raw map, untyped JSON blob, pubsub message

**Topic Name**:
A validated logical stream name grouping related domain events for subscribers.
_Avoid_: Channel string, queue name, raw topic

**Partition Key**:
A broker-agnostic ordering key ensuring strict FIFO delivery for events sharing the same key while allowing independent partitions to progress concurrently.
_Avoid_: Shard string, global sequence, thread scope

**Subscriber Name**:
A validated logical consumer identity scoping idempotent event deduplication across redeliveries.
_Avoid_: Worker ID, callback tag, consumer string

**Outbox Sequence**:
A monotonically increasing exact sequence assigned to each persisted outbox entry to establish deterministic total and per-partition delivery order.
_Avoid_: Draft revision, read version, floating-point counter

**Outbox Entry**:
A persisted domain event together with its delivery state, consumed attempt count, and optimistic concurrency version.
_Avoid_: Pending row, boolean sent flag, job bag

**Outbox Reservation**:
A durable claim on one delivery attempt for a subscriber. It consumes the attempt before the handler runs and never expires automatically. Until resolved, it also holds back duplicate deliveries of the same event to that subscriber, even in another partition or topic.
_Avoid_: Timed lease, completed delivery, acknowledgement

**Delivery Outcome**:
The explicit four-way result reported by an event handler — confirmed acknowledgement, confirmed retryable failure, permanent dead-letter rejection, or uncertain outcome requiring reconciliation without automatic retry.
_Avoid_: Boolean success, thrown exception, auto-retryable error

**Outbox Reconciliation**:
A halted outbox state entered after an uncertain delivery outcome. It blocks subsequent entries in the same partition and retains any reservation on the subscriber and event. An operator can acknowledge the delivery as applied or explicitly requeue it after checking the external outcome.
_Avoid_: Retrying state, failed job, silent skip

**Processed Event Store**:
A consumer-scoped deduplication record tracking already-applied event identities per subscriber so redelivered entries settle idempotently without re-running side effects.
_Avoid_: Global cache, in-memory seen set, outbox table

**Outbox Retry Policy**:
A validated configuration governing maximum delivery attempts and bounded exponential backoff delays before an event dead-letters.
_Avoid_: Infinite retry loop, raw delay float, static timeout

## Realtime Channels & WebSockets

**Upgrade Grant**:
An opaque capability token issued exclusively after a WebSocket request passes pre-upgrade authorization, required by connection attachment so rejected handshakes cannot attach a session at compile time.
_Avoid_: Authenticated socket flag, raw session payload, unchecked upgrade

**Channel Capacity**:
An opaque, validated positive upper bound on buffered outbound frames owned by one realtime subscriber so backpressure stays explicit and bounded per connection.
_Avoid_: Raw buffer int, shared queue limit, unbounded channel

**Max Message Bytes**:
An opaque, validated positive upper bound on the byte size of an inbound WebSocket message so oversized text or binary frames are rejected before entering application handlers.
_Avoid_: Raw byte limit, character count, transport max frame

**Overflow Policy**:
An explicit per-subscriber rule choosing how a full outbound buffer handles excess events — dropping oldest, dropping newest, or disconnecting only the stalled subscriber — without ever stalling publishers or healthy peers.
_Avoid_: Blocking publish, global drop flag, shared PubSub backpressure

**Access Check**:
The explicit mid-session authorization outcome — allowed, session expired, permission revoked, or subscription expired — evaluated per client action and outbound frame to terminate invalidated connections immediately.
_Avoid_: Boolean auth check, silent drop, stale socket session

**Disconnect Reason**:
A typed classification of why a realtime connection entered closing or closed state — orderly client close, peer transport error, invalidated session, exceeded backpressure, oversized message, or server shutdown.
_Avoid_: Raw close code, error string, nullable failure

**Topic Hub**:
A per-resource publish-subscribe coordinator isolating every subscriber behind its own bounded queue and removing empty topics automatically when the last subscriber leaves.
_Avoid_: Global event bus, shared ring buffer, leaky room map

## Observability

**Metric Name**:
An opaque, validated dot-or-underscore identifier naming a counter, gauge, histogram, or skew signal without spaces or control characters.
_Avoid_: Raw metric string, freeform key, display label

**Finite Dimension**:
A closed, bounded mapping from a finite domain of application values to safe wire label text so high-cardinality identifiers such as users, requests, or secrets cannot enter metric series.
_Avoid_: Raw tag map, arbitrary label string, user attribute

**Route Template**:
An opaque, low-cardinality HTTP path pattern using static segments or named parameter placeholders, paired with a single unmatched sentinel for unknown paths so arbitrary URLs cannot multiply metric series.
_Avoid_: Raw request URL, query path, full URI

**Series Cap**:
An opaque positive upper bound on the number of distinct tracked label combinations per metrics collector, enforced independently of caller discipline.
_Avoid_: Unbounded registry, raw int limit, global metric cap

**Cardinality Overflow**:
The explicit handling applied when a new label combination would exceed a collector's series cap — either folding excess recordings into one bounded overflow bucket while counting overflow events, or rejecting the new series explicitly.
_Avoid_: Silent drop, unbounded growth, eviction guess

**Status Class**:
A five-way grouping of HTTP response status codes (`1xx` through `5xx`) used to measure request outcomes without multiplying series across minor or non-standard status numbers.
_Avoid_: Raw status string, boolean ok flag, error code

## Scenarios

**Scenario**:
A typed, deterministic multi-step workflow exercising an application contract through interchangeable in-memory, in-process handler, or live HTTP transports without wall-clock sleeps.
_Avoid_: Smoke script, sleep-based poll, curl wrapper

**Scenario Actor**:
An isolated named participant in a scenario owning independent redacted credentials and its own cookie jar so multi-user authorization checks cannot cross-contaminate sessions.
_Avoid_: Global token, shared headers, raw user string

**Scenario Transport**:
The interchangeable execution boundary delivering scenario requests and capturing full status, headers, and body responses across pure in-memory routers, in-process HTTP handlers, or live ephemeral/external HTTP servers.
_Avoid_: Mock client, HTTP-only harness, raw fetch helper

**Scenario Exchange**:
One completed request and response, identified by its position in the scenario transcript. An assertion about this response always refers to that exchange, even when the actor has since made another request.
_Avoid_: Last response, current step, transcript entry

**Scenario Transcript**:
The ordered diagnostic record of a scenario's exchanges and failures. It identifies the exchange, method, status and failure reason without exposing credentials, paths, headers or message bodies.
_Avoid_: Raw HTTP dump, unredacted log, stack trace

## Extension Points

**Extension Slot**:
A typed, package-owned extension point with a validated identity and an ordered sequence of named stages into which independent packages contribute values without editing a central sum type.
_Avoid_: Global registry, plugin enum, untyped map

**Extension Stage**:
A named phase declared by an extension slot that establishes deterministic coarse ordering across contributed extensions before fine-grained dependency edges are resolved.
_Avoid_: Priority number, load order, numeric weight

**Contribution**:
A typed, uniquely identified value explicitly wired by an application into a target extension slot and stage, optionally declaring explicit ordering edges relative to sibling contributions in the same stage.
_Avoid_: Auto-loaded plugin, implicit hook, global registration

## REST Operations

**Operation**:
A transport-independent domain action pairing an explicit access mode, validated inputs, and typed success or problem outcomes so the same business rule runs uniformly across HTTP, CLI, jobs, and external tools.
_Avoid_: Route handler, controller method, raw endpoint

**Access Mode**:
The explicit, mandatory authorization requirement declared on every operation — public, optional authentication, required authentication, or policy-checked capability — with no silent public default.
_Avoid_: Public default, auth flag, middleware guess

**Reserved Path Segment**:
A static URL segment colliding with a sibling parameterized route segment (such as `feed` alongside `:slug`), derived from the route table so domain validation rejects conflicting identifiers cleanly.
_Avoid_: Hardcoded banlist, declaration-order routing, magic slug

**Problem Encoder**:
An explicit HTTP boundary mapping from a portable problem document to an HTTP response body, defaulting to RFC 9457 while allowing compatibility with external wire conventions.
_Avoid_: Error formatter hack, raw JSON override, global catch-all

## OpenAPI & Contract Publication

**Publication**:
An explicit, opt-in contract entry exposing a specific operation under a stable operation identifier and access profile that may narrow, but never widen, the operation's server-side access mode.
_Avoid_: Auto-exposed route, public flag, hidden endpoint toggle

**Publication Set**:
A named collection of explicitly published operations (such as `public`, `admin`, or `internal`) exported as an independent contract document from one application without altering server-side authorization.
_Avoid_: Tag filter, global spec, hidden route list

**Contract Snapshot**:
A normalized, transport-independent record of a publication set's external paths, methods, access requirements, schemas, statuses, and problem codes used to classify contract changes as compatible, additive, or breaking.
_Avoid_: Raw JSON diff, git patch, schema guess

## Localization (i18n)

**Locale**:
An opaque, canonicalized BCP-47 core language tag (`language[-Script][-REGION][-variant*]`) normalized to RFC 5646 casing that drives deterministic RFC 4647 fallback resolution and CLDR pluralization without host locale dependencies.
_Avoid_: Raw lang string, locale code, POSIX locale

**Quality Weight**:
An opaque, exact integer milli-weight (`0..1000`) representing an RFC 9110 `Accept-Language` preference where `0` explicitly excludes matching tags and `1000` represents maximum preference without floating-point rounding drift.
_Avoid_: Raw q float, priority number, weight double

**Negotiation Outcome**:
The explicit result of matching parsed `Accept-Language` preferences against supported locales — exact match, RFC 4647 fallback match, wildcard selection, or default fallback — keeping exclusion and fallback precedence deterministic.
_Avoid_: Optional locale, raw matched string, header guess

**Plural Category**:
The CLDR grammatical quantity class (`Zero`, `One`, `Two`, `Few`, `Many`, or `Other`) selected for a locale and integer count without signed-minimum overflow.
_Avoid_: Singular flag, plural index, count boolean

**Plural Forms**:
A total mapping from plural categories to localized forms with a mandatory `other` fallback so selecting a category can never fail at runtime.
_Avoid_: Partial plural map, nullable forms array, raw phrase list

**Message Template**:
An opaque, parameter-typed composition of literal text, typed parameter slots, and locale-aware plural branches so mismatched argument types fail at compile time.
_Avoid_: Format string, untyped placeholder map, interpolated text

**Message Catalog**:
An opaque collection pairing a mandatory fallback locale and total fallback renderer with optional per-locale partial overrides so every typed message resolves deterministically via RFC 4647 fallback without missing-key crashes.
_Avoid_: Translation map, string dictionary, resource bundle

## Protocol Buffers (proto)

**Field Number**:
An opaque, validated Protocol Buffers field tag number (`1..536870911`, excluding the implementation-reserved range `19000..19999`) pinned on every schema field and wire codec so raw integers cannot forge wire tags.
_Avoid_: Raw field int, tag index, column number

**Reserved Range**:
An opaque, validated inclusive range of pinned field numbers retired from future use so schema evolution cannot silently reuse old wire tags.
_Avoid_: Raw int pair, deleted range, excluded list

**Field Name**:
An opaque, validated Protocol Buffers identifier (`[A-Za-z][A-Za-z0-9_]*`) used for schema fields and reserved name tombstones.
_Avoid_: Raw field string, JSON key, column alias

**Message Schema**:
An opaque, validated declaration of a message's pinned fields, reserved field-number ranges, and reserved names guaranteeing uniqueness and collision freedom before compatibility checks.
_Avoid_: Raw descriptor record, field list, untyped IDL

**Compatibility Report**:
The structured outcome of comparing a previous and current message schema — distinguishing wire-safe evolution (new fields, safe retirements, lossless widenings) from breaking changes (unreserved removals, reused reservations, renames, or incompatible wire types and cardinalities).
_Avoid_: Boolean compatible flag, diff string, schema warning list

**Decode Limits**:
An opaque, bounded set of maximum message bytes, submessage nesting depth, and wire field count enforced during binary wire decoding to prevent resource exhaustion and integer overflow.
_Avoid_: Unbounded decoder, raw limit struct, recursion counter

**Unknown Field Policy**:
The explicit rule governing unrecognized wire fields during typed message decoding — preserving them in wire order, ignoring them, or rejecting the message.
_Avoid_: Strict boolean flag, silent drop, raw extra map

**Message Codec**:
An opaque, field-number-bound binary encoder and decoder mapping a caller-defined message type to and from proto3-compatible wire bytes under explicit decode limits and unknown-field handling.
_Avoid_: Raw byte serializer, reflection marshaler, untyped wire map

**Decoded Message**:
An opaque parsing result pairing a decoded message payload with any preserved unknown wire fields in wire order so unparsed records cannot bypass binary wire decoding.
_Avoid_: Raw result record, unparsed struct, extra-fields map

## Cache

**Cache Scope**:
The mandatory visibility partition on every cache key — explicitly public, tenant-wide, private to a reader and session generation, or tenant-and-reader private — so personalized data never leaks across users or sessions.
_Avoid_: Global cache key, optional user prefix, boolean public flag

**Session Generation**:
A monotonically increasing per-viewer marker bound to reader-scoped cache keys so logout, role change, or session rotation immediately isolates prior cached views.
_Avoid_: Auth token, session handle, draft revision

**Schema Version**:
A monotonically increasing cache key partition separating incompatible payload formats across deployments without manual flushes or key collisions.
_Avoid_: Row version, read version, draft revision

**Invalidation Watermark**:
A monotonic minimum read or row version floor recorded for a cache key so delayed reads from before a mutation cannot repopulate the cache with stale data.
_Avoid_: Delete flag, TTL override, cache clear

**Cache Store**:
A pluggable, explicit-clock persistence port for scoped, version-fenced cache entries that rejects stale writes and enforces bounded capacity without caching loader failures.
_Avoid_: Ambient memoizer, raw map, unbounded in-memory cache

## Object Storage

**Storage Scope**:
A validated bucket or tenant namespace partitioning stored objects so separate tenants or attachment domains cannot collide or cross boundaries.
_Avoid_: Directory prefix, raw bucket string, global path

**Object Key**:
A validated, path-traversal-safe relative POSIX-style key addressing one stored object inside a storage scope, rejecting dot segments, backslashes, control characters, and query or escape delimiters.
_Avoid_: File path, raw URL path, unchecked filename

**MIME Policy**:
An explicit content-type admission rule — defaulting to a non-empty allow-list that excludes active web content — evaluated before an attachment enters storage.
_Avoid_: File extension check, raw Content-Type string, mime blocklist

**Storage Quota**:
An exact positive aggregate byte ceiling enforced across a storage store before admitting new objects or overwrites so storage usage stays strictly bounded.
_Avoid_: Per-file size limit, floating-point quota, soft warning

**Object Version**:
A monotonically increasing optimistic concurrency marker assigned on every object write so conditional updates reject stale overwrites without data loss.
_Avoid_: Read version, draft revision, ETag string

**Object Store**:
A transport-independent persistence port for storing, fetching, inspecting metadata of, deleting, and prefix-listing objects under MIME, size, quota, and optimistic concurrency guards.
_Avoid_: Disk directory, S3 client, raw byte map

**Signed URL**:
An opaque, short-lived, cryptographically authenticated link scoped to a single authorized object and action, issued only with a Permit and masked in diagnostics so bearer signatures never leak into logs.
_Avoid_: Public link, raw query string, unauthenticated attachment URL

## Server Development

**Package Command**:
An explicitly contributed command that an application selects and exposes alongside commands from other packages.
_Avoid_: Auto-discovered script, shell alias

**Mount Snapshot**:
A local description of the resolved contributions, handlers and access requirements assembled for a server, independent of which operations are published.
_Avoid_: Request dump, public contract, authorization verdict

**Scenario Replay**:
A fresh execution of a selected scenario against a ready server generation, not a resubmission of previously recorded requests.
_Avoid_: Write retry, traffic replay, hot reload

## Server Tables & External Tools

**Admin Table**:
An explicitly published, read-only view of selected columns and rows within an authorized parent scope, with a declared set of filters and sort orders.
_Avoid_: Admin UI, database table, CRUD endpoint

**MCP Tool**:
An operation explicitly offered to a Model Context Protocol client under a unique name and an argument schema. Discovering a tool does not authorize a later call.
_Avoid_: Auto-exported route, permission hint, generic RPC method

**Unary Connect Procedure**:
An explicitly published service method that accepts one request message and returns one response message or a Connect error under the operation's server-side access policy.
_Avoid_: Streaming endpoint, generic RPC handler, REST route alias
