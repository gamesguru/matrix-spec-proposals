# MSC4499: Server signing key caching and key ID collision handling

Reusing a signing key ID for a different public key breaks federation: Synapse uses last-write-wins, while Conduits keep
the first body seen. Servers therefore disagree about the same event and room state. Some have used `ed25519:auto` or
`ed25519:0`; a wiped database can also reset whatever counter the generator depended on. And when a new operator takes
over a domain, they may not even know there was an old deployment or prior keys associated with their domain.

This proposal says to keep each authenticated key body that is observed and try each eligible body when verifying event
signatures. It also defines how notaries return retained history, how receivers handle missing evidence, and the order
to evict keys when storage exceeds agreed bounds. It updates key caching and request syntax in the
[Server-Server API](https://spec.matrix.org/v1.19/server-server-api/#retrieving-server-keys).

A key ID is only a label; it does not prove identity. Reusing an ID for a different key body is a protocol violation.
Keeping all keys allows verification despite that violation, but does not make reuse prudent.

## Proposal

### Scope

These rules apply to remote server signing keys obtained from `GET /_matrix/key/v2/server` or
`POST /_matrix/key/v2/query`. They cover event signature verification and the caching needed for it. They do not change
room authorization rules. They also specify which keys may authenticate an `X-Matrix` request; that
request-authentication rule is below. When a previously excluded event becomes `Verified` and passes the room's
authorization rules, receivers also recalculate affected state using the room version's existing authorization and state
resolution rules, unchanged. This MSC adds no requirements for `m.federate: false` rooms.

### Caching keys

Homeservers MUST cache authenticated key responses. They MUST persist each retained body, its provenance (direct, via a
notary, or both), its clamped `valid_until_ts`, and the greatest observed `expired_ts`. A retained body MUST be indexed
by server name, key ID, and the SHA-256 digest of its decoded public-key bytes. A cache that can hold only one body per
key ID is not conformant, because a key ID may map to several retained bodies.

For each retained payload, homeservers MUST persist its `verify_keys` and `old_verify_keys` maps, including each
`old_verify_keys` entry's `expired_ts`, its clamped `valid_until_ts`, canonical payload digest as defined below,
provenance, and most recent direct-fetch timestamp (if any). Implementations SHOULD persist the binding between each
payload and the bodies it lists, including whether the listing is in `verify_keys` or `old_verify_keys`. Notaries MUST
persist the complete origin-signed payloads required by [Notary queries](#notary-queries) for each body they retain.
Non-notaries MAY persist complete admitted payloads instead of separate payload-selection metadata, but MUST persist
each payload's clamped `valid_until_ts` and most recent direct-fetch timestamp alongside it.

A cached response's lifetime MUST be clamped to no more than seven days from when it was fetched. Homeservers SHOULD
refresh before that clamped deadline, for example halfway through its remaining validity window. For the same body,
receivers keep the greatest clamped `valid_until_ts` observed. If a later response places a body in `old_verify_keys`,
the receiver records its `expired_ts`.

Homeservers MUST use cached keys rather than fetch on every event or request. They MUST cache fetch failures (in-memory
is sufficient) and apply exponential backoff per remote server. Authentication demand MUST NOT trigger a retry before
the current backoff delay elapses. Once it elapses, inbound demand MAY trigger one probe. While that probe is in flight,
concurrent arrivals MAY coalesce onto it or fail fast, but MUST NOT start another outbound request. If the probe fails,
the next backoff interval begins. Implementations SHOULD coalesce overlapping fetches. If they do, they MUST key the
coalescing by both the target server and the route (direct or a specific notary). A notary batch may cover several
targets, so target-only coalescing is insufficient. All waiters MUST observe the same terminal result, and one shared
failure counts once toward backoff. A successful, authenticated fetch SHOULD clear backoff.

If an event signature fails against every retained candidate, or no retained body is eligible at the event timestamp,
the receiver MUST seek more evidence. The second case includes a known key ID with no active body; it is `Unresolved`,
not a signature failure. The receiver MUST try a direct fetch. If that does not make the signature verify, it MUST send
a [historical query](#notary-queries) to at least one configured notary, if it has one. It MUST follow `next_batch`
until the signature verifies, no pages remain, or a configured local bound is reached. These requests are subject to the
negative-cache, backoff, and coalescing rules; a request delayed by backoff is deferred, not skipped. Until evidence
arrives, the event keeps its `Unresolved` or `Failed` outcome. While the receiver retains such an event, it MUST retry
on a backoff schedule, even without new inbound demand, for a bounded and configurable period. Failed `X-Matrix` request
authentication MUST also trigger a fetch under the same negative-cache and backoff rules. When new evidence arrives,
receivers MUST retry retained events that were `Unresolved` or `Failed` for that key.

Implementations SHOULD let tests shorten the minimum backoff interval so they can exercise retries without waiting for
the production delay. A production backoff might start at one minute and grow to an hour.

A single payload MUST NOT contain more than 50 active keys in `verify_keys` or 3,000 retired keys in `old_verify_keys`.
Receivers MUST reject a payload that exceeds either limit.

### Accepting key responses

A key response is usable only when all of the following are true:

1. Valid JSON, with no duplicate member names within any JSON object. Receivers MUST detect duplicates in the raw JSON
   before ordinary parsing.
2. `server_name` matches the requested server; key IDs at most 255 UTF-8 bytes; it contains at least one active key.
3. A key ID maps to at most one key body within the payload (across both `verify_keys` and `old_verify_keys`).
4. Every entry in `verify_keys` has a valid origin self-signature, checked against that key's listed body.
   `old_verify_keys` entries are covered by the origin-signed payload but do not prove private key possession.
5. For a direct fetch, federation transport authenticates the endpoint for the requested server name. For a notary
   response, the notary signature is valid and the origin-signed payload is preserved unchanged.

Values in `verify_keys`, `old_verify_keys`, and event `signatures` use standard base64 (`+` and `/`). Receivers MUST
accept both padded and unpadded input, decode to bytes before comparing bodies or verifying signatures, and treat the
decoded bytes as authoritative. Padding and non-zero trailing bits do not create a distinct body or signature; input
that decodes to the same bytes is equivalent. Receivers MUST reject input that does not decode to the required length
(32 bytes for an Ed25519 key body, 64 for an Ed25519 signature) and MUST NOT accept the URL-safe alphabet for those
fields. Shared test vectors MUST cover padded, unpadded, and non-canonical spellings.

A payload that fails validation is not evidence that the origin has no key. When a notary response contains several
payloads, a malformed payload MUST NOT prevent valid payloads in the same response from being processed.

Operators may block a specific key body for an origin. Receivers MUST omit a blocked body from the admitted set; other
valid bodies in the same payload remain admissible. A blocked body MUST NOT be admitted again from a later response. A
relayed event, state response, or bare key supplied by another server does not add key evidence.

### Collisions and retained bodies

A key body is identified by the server name, algorithm, key ID, and decoded public-key bytes. Different base64 spellings
of the same decoded bytes, including padding and non-zero trailing bits, are the same body. The SHA-256 digest of the
decoded bytes is the body's storage identity: a key ID is a label that may map to several bodies, and implementations
MUST index bodies by `(server_name, key_id, body_digest)`. The digest is also used for logging and operator actions.

When an authenticated payload presents a different body under a key ID already seen, receivers MUST retain both bodies,
subject to the storage limits below. They MUST NOT choose a winner based on arrival order or whether the response came
directly or through a notary. For each body, receivers track:

- the greatest clamped `valid_until_ts` from payloads listing it in `verify_keys`;
- the greatest `expired_ts` from payloads listing it in `old_verify_keys`;
- whether it was seen directly, through a notary, or both; and
- whether it is event-backed by retained validated history.

Implementations SHOULD log a collision with the server name, key ID, and both body digests. If a body outside the
current payload verifies an event, they SHOULD log the event ID, room ID, and verifying digest.

The canonical payload digest is the SHA-256 digest of canonical JSON with `signatures` and `unsigned` removed. It is the
identity of a retained payload: deduplication, pagination cursors, and payload tie-breaking use this 32-byte raw digest
(ordered bytewise ascending), not the key ID. The current payload is the admitted payload with the greatest clamped
`valid_until_ts`; ties go to direct provenance, then the lowest canonical payload digest. This choice is only for
retention ranking and efficiency. It does not choose which key may verify an event. A body is direct if it has appeared
in a direct fetch, and notary-only otherwise. If a direct fetch later returns the same body, promote it to direct.
Receivers SHOULD try a direct fetch after learning a body from a notary, without delaying the current verification.

A body absent from the current payload is treated as retired for storage ranking. That inference does not set an
`expired_ts`, say when the key stopped being used, or bound event verification. A newer payload that omits a key does
not prove that the key is safe to discard. Notaries and receivers may still evict it under the storage limits; eviction
can remove the only retained copy of the origin-signed payload, leaving old events unverifiable to peers that never
cached it.

A single payload with conflicting bodies under one key ID is malformed. Separate origin-signed payloads in a historical
notary response may contain different bodies under that ID. If the same body appears in both `verify_keys` and
`old_verify_keys`, the `expired_ts` applies; its active listing does not remove the retirement bound.

### Notary queries

Notaries MUST return complete origin-signed payloads without merging or editing them, apart from adding the notary's own
signature. In particular, they MUST NOT rewrite key maps or invent `expired_ts` values. When a fetch finds a body that
conflicts with one already retained, the notary MUST retain both bodies and at least one complete signed payload for
each, subject to storage limits. This applies to observations from the time the rule is deployed; it cannot restore
payloads that a notary already discarded.

For an ordinary query that names key IDs, a notary returns at most one payload per requested ID. It chooses among
retained payloads that list a retained body for that ID, preferring the qualifying payload with the greatest
`valid_until_ts`, then the lowest canonical payload digest. An empty criteria object for a named key ID (`{}`) does not
change this selection. If the server's key-ID map is empty (no IDs were requested), the notary returns its
`current_payload`; if none is retained with `valid_until_ts` at or after the current time, it SHOULD fetch a fresh
payload. If selections for different IDs produce payloads that disagree about a shared key ID, the notary processes
distinct payloads by descending `valid_until_ts`, then the canonical payload digest defined in
[Collisions and retained bodies](#collisions-and-retained-bodies) in bytewise ascending order, and omits any payload
that conflicts with one already selected. If the requester sets `minimum_valid_until_ts`, the notary SHOULD fetch a
payload that meets it. If omitted, the notary uses the current time. If it cannot meet the requested time, it MAY return
the best retained payload that meets the key-ID criteria or omit the server. It MUST NOT alter a signed payload to meet
the requested lifetime. An omitted entry means missing evidence, not “this server has no keys.”

A requester may ask for retained history by adding either `"tk.nutra.msc4499.include_historical"` (the unstable name) or
`"include_historical"` (the stable name) to a key ID's query criteria. A request MAY include both names only when their
Boolean values agree; a notary MUST reject conflicting values with HTTP 400 and `M_INVALID_PARAM`. For each retained
body under a historically queried key ID, a supporting notary MUST include the ordinary payload (if any) and each of the
following retained anchor payloads when available:

- the retained payload with the greatest `valid_until_ts` that listed the body in `verify_keys` (if any); and
- the retained payload with the greatest `expired_ts` that listed it in `old_verify_keys` (if any).

These selections are a minimum coverage requirement (one or two distinct payloads per body depending on whether both
listings exist and differ), not a per-body maximum: a notary MAY return additional distinct retained payloads for that
key ID. It MUST NOT merge or edit payloads, and MUST deduplicate by canonical payload digest. For each server (ordered
by `server_name` bytewise ascending), it orders the ordinary payload first, then any remaining anchor payloads above,
and finally any additional historical payloads, breaking ties within the anchor and additional groups by descending
`valid_until_ts`, then raw 32-byte canonical payload digest in bytewise ascending order.

A historical response MUST be bounded by one limit across all servers and key IDs in the response, rather than by a
fixed count per body. The default and RECOMMENDED maximum is 50 payloads. A requester MAY set `historical_limit` (or
`"tk.nutra.msc4499.historical_limit"`) on criteria with `include_historical: true`. A notary MUST reject
`historical_limit` or `historical_from` when `include_historical` is not `true`, and MUST reject a non-integer, Boolean,
or non-positive `historical_limit` (or one exceeding $2^{53} - 1$) with HTTP 400 and `M_INVALID_PARAM`; it MAY cap a
larger value at its own maximum. When several criteria across the request specify `historical_limit`, the smallest
requested value applies to the response. If qualifying payloads remain unreturned for one or more servers after filling
a page, the notary MUST include a top-level `next_batch` object (or `"tk.nutra.msc4499.next_batch"` when unstable
request fields were used) mapping only each incomplete server name to a non-empty opaque string cursor, and MUST omit
`next_batch` when no payloads remain. A requester resumes by setting `historical_from` (or
`"tk.nutra.msc4499.historical_from"`) to that cursor on every historical criterion for that server; a notary MUST reject
non-string, empty, conflicting, stale, or unknown cursors (or a cursor omitted on another historical criterion for that
server) with HTTP 400 and `M_INVALID_PARAM`. Across all pages, the notary MUST return every available anchor payload for
every retained body selected by the request. Requesters MUST authenticate each payload independently. An expired
response may still prove that a key was valid for an event's historical timestamp. Older notaries may ignore the unknown
query fields; if one explicitly rejects them, the requester MAY retry once without them, though that retry provides no
historical evidence.

If an upstream payload is malformed, the notary MUST still return HTTP 200 for the query and omit only that payload. It
may return other valid payloads in the same batch. An empty result or missing historical payload is missing evidence,
not proof that the origin has no keys. Requesters MUST negative-cache that failure and apply backoff; HTTP 200 does not
make an empty result a successful key resolution.

### Event and request verification

For an event signed by a server with key ID `algorithm:key_id` at timestamp `T = origin_server_ts`, receivers MUST try
every retained body for that server and ID that is eligible at `T`. The signature verifies if any eligible body
validates it. Candidate order MUST NOT change the result. Implementations SHOULD try a body in the current payload first
for efficiency and stop after a valid signature.

A body's eligibility depends on whether it has an observed `expired_ts` and on the room version:

- If the body has `expired_ts`, it is usable when `T <= expired_ts`. It is unusable when `T > expired_ts`. This bound
  applies to the event timestamp, even if verification happens later. `valid_until_ts` does not replace this retirement
  bound.
- For an unretired body in room versions 5 and later, the receiver needs an admitted payload listing that exact body in
  `verify_keys` with `valid_until_ts >= T`. If it has no such payload, it MUST refresh before accepting the signature.
  If no covering payload can be obtained, the signer is `Unresolved`.
- In room versions 1-4, `valid_until_ts` is not a cutoff for an unretired key.

Both comparisons are inclusive and use integer milliseconds. A surprising `expired_ts` is still applied as signed;
implementations MAY log it but MUST NOT reject it just because it is unusual or later than `valid_until_ts`. If
authenticated payloads give the same body different `expired_ts` values, receivers MUST keep the greatest value. Once
observed, an `expired_ts` cannot be cleared by later listing that body as active; rotation must use a new key ID.

Request authentication is separate. An `X-Matrix` request is authenticated at receipt against the origin's live keyset,
not by trying historical bodies. Among admitted payloads for that origin whose clamped `valid_until_ts` is greater than
or equal to the receiver's current time, select the live payload as follows: if any were fetched directly from the
origin, choose the one most recently fetched directly (breaking ties by greatest clamped `valid_until_ts`, then lowest
canonical payload digest defined above); otherwise choose the unexpired notary-admitted payload with the greatest
clamped `valid_until_ts` (breaking ties by that digest). Only the body mapped to the request's `key_id` in the live
payload's `verify_keys` may authenticate the request, and only if any observed `expired_ts` for that body has not passed
(`now <= expired_ts`). Bodies from superseded payloads and bodies known only from `old_verify_keys` MUST NOT
authenticate requests. If there is no live payload, the `key_id` is absent from its `verify_keys`, or the signature
fails, the receiver MUST refresh keys under the negative-cache, backoff, and coalescing rules: try a direct fetch first,
and if that fails while no unexpired direct payload is held, query a configured notary without `include_historical`,
then re-evaluate against the resulting live payload.

The required event signers depend on the room version: the origin, the event-ID domain in room versions 1 and 2, and any
restricted-join authorizer.

Each event's signature outcome is one of:

- **Invalid:** a required signature is missing or malformed. There is no usable signature for key evidence to verify.
- **Verified:** every required signer has an eligible body that validates its signature.
- **Unresolved:** at least one signer has no eligible body, or required freshness evidence could not be fetched.
- **Failed:** every signer has candidates, but at least one required signature fails against all of them.

If one signer's signature fails but another required signer has no candidates, the event is `Unresolved`: the missing
key may still validate its signature.

`Unresolved` and `Failed` are not final rejection decisions. A receiver MUST NOT permanently reject an event or its
dependants solely for either result. It MUST re-evaluate retained events when new evidence arrives. A `Failed` event MAY
be dropped locally, but MUST be fully checked again if presented later.

A state set, state response, auth chain, or later event that names an unverified event (`Invalid`, `Unresolved`, or
`Failed`) is not evidence that the event is valid and MUST NOT cause the receiver to accept it. Such a reference MUST
NOT, by itself, abort state resolution, backfill, or ancestor-closure and state-difference computation: treat the
unverified event as absent for that computation, contributing no auth ancestors or state value, and synthesizing no auth
edge, key binding, or substitute state event. Implementations SHOULD log the room ID, event ID, and reason at warning
level, rate-limited per `(room_id, event_id)` pair.

A later event whose authorization requires the unverified event MUST NOT be accepted until that auth event is available,
`Verified`, and passes the room's auth rules. If the auth event is `Unresolved` or `Failed`, the later event MUST NOT be
permanently rejected solely for that reason: any retained copy MUST be retried when new evidence arrives, and a dropped
event MUST be fully checked again if presented later. Missing auth data for an event already accepted is a separate
local error.

Implementations that cache permanent rejections by event ID MUST exempt `Failed` events, so new evidence or a later
presentation can trigger a fresh verification.

### State after a verdict changes

When the outcome of a retained event, or of an event presented again, changes to `Verified`, the receiver MUST apply the
room's authorization rules to it. If it passes, the receiver MUST recalculate any retained state that was computed with
the event treated as absent, including state derived from that result and the room's current state. Implementations
SHOULD retain enough dependency information to identify the affected state. If they cannot identify it, they MUST
recalculate the room's current state without reusing any saved state that might have been computed with the event
treated as absent, rebuilding that state from retained events. If the retained data is insufficient to do so, the
receiver MAY be unable to repair current or historical state, and SHOULD log a warning. Recalculation MAY be
asynchronous. It uses the room version's existing authorization and state resolution rules. Recalculation does not merge
events or add a new tie-break; it applies the room's existing state resolution, so exactly one value prevails for each
state key. The result SHOULD match what the receiver would have computed had the event been `Verified` from the start,
given otherwise identical inputs. It can differ where the receiver made other acceptance decisions in the meantime.
Recalculation can change which event supplies a value in room state. It does not revoke the acceptance of any event.

Given the same complete set of retained payloads, signature verification MUST produce the same result regardless of
payload arrival order, direct or notary source, or process restart. Adding a key body may move an event from
`Unresolved` or `Failed` to `Verified`, but not the reverse. The exception is when a receiver accepts an event before
later learning an `expired_ts` that makes its signing body ineligible: the receiver MUST NOT revoke that acceptance,
while a receiver that learned the `expired_ts` first MUST treat the body as ineligible. Thus the same final evidence can
still leave different acceptance histories. Learning an `expired_ts` may make a body ineligible for events after that
time. These guarantees depend on retaining the same evidence; storage limits can cause different servers to reach
different outcomes. That is a difference in available evidence, not a difference in verification policy.

Given the same accepted event set, admitted key evidence, event inputs, and local operator overrides, servers SHOULD
derive the same room state after the recalculation above, using the room version's existing authorization and state
resolution rules. This proposal does not guarantee that servers obtain or retain the same key evidence, or that they
reach the same room state. Servers can still differ because of late-learned `expired_ts` values and the resulting
acceptance histories, missing events, local overrides, or differences in authorization or state resolution.

For an offline archive or a database tool, a network call may not be possible. If a room version requires
`valid_until_ts` and no cached payload covers `T`, the verifier SHOULD still check the signature against the retained
body. A valid signature may be recorded as `verified_without_fresh_validity_response`; that result is tentative (not
full protocol verification) and does not make the body event-backed. A failed signature in a stale-cache case remains
**unverified**. This exception does NOT change the `expired_ts` cutoff: a retired body is still unusable whenever
`T > expired_ts`.

Boundary examples for a retired body:

| Event timestamp                             | Result if the signature is otherwise valid               |
| ------------------------------------------- | -------------------------------------------------------- |
| `T < valid_until_ts` and `T <= expired_ts`  | `Verified`                                               |
| `T == valid_until_ts` and `T <= expired_ts` | `Verified` (freshness is inclusive)                      |
| `valid_until_ts < T <= expired_ts`          | `Verified` (offline stale-cache rule applies on failure) |
| `T == expired_ts`                           | `Verified` (retirement is inclusive)                     |
| `T > expired_ts`                            | Body is unusable                                         |

The implementation survey that informed this draft found Synapse and Continuwuity accept `T == expired_ts`; the surveyed
Tuwunel version did not apply `expired_ts` during event verification. The latter is a compatibility bug, not the
convention specified here.

### Rotation, loss, and operator recovery

When rotating a key, an origin MUST use a new, unique key ID, publish the old key in `old_verify_keys` with an
appropriate `expired_ts`, and publish the new key in `verify_keys`. Reusing an ID for a different key body is a protocol
violation. If it happens, the administrator SHOULD switch immediately to a fresh ID.

Homeserver implementations SHOULD detect at startup when a configured key body has changed under a previously persisted
key ID, and MUST refuse to start in that case with an error explaining how to restore the old key or choose a new ID.
Implementations SHOULD generate IDs from a digest of the public key, a collision-resistant random component, or
persisted uniqueness state. A timestamp alone is not enough: a database restore or wipe can also reset the clock or its
stored state, causing the same deterministic ID to be generated again. This is how predictable IDs such as
`ed25519:auto` or `ed25519:1` used by some Conduit deployments can be reused after key loss. A startup check may also
query configured notaries. It cannot catch a collision after a total database wipe, which is why ID generation needs a
public-key digest or independent randomness (persisted uniqueness alone does not survive total state loss).

If a private key is lost, the administrator MUST create a new key with a new ID. If the old public key is known, it
SHOULD be published in `old_verify_keys` with an estimated `expired_ts`. A body listed only in `old_verify_keys` starts
unpinned under the retired-body cap, and becomes event-backed once it verifies an event retained in validated history.
If the public key is lost entirely, events signed by it cannot be recovered on servers that never cached it. If every
peer and notary that retained a payload later evicts it, a historical query cannot restore it. This proposal has no
separate origin-controlled retention signal; adding one would need its own update, replay, and compromise rules.

Implementations MUST provide an operator mechanism to evict a retained body by server name, key ID, and digest. They
SHOULD allow the operator to block that digest from future admission. Eviction and blocking MUST be logged and MUST NOT
be triggered by federation traffic or third-party attestations. Eviction does not revoke events already accepted. The
log MUST identify the server, key ID, and digest.

If missing or overwritten key material breaks event verification, an operator MAY allowlist that event ID after
independently checking it. The allowlist is local and MUST be a manual decision, not controlled by federation traffic,
room state, notaries, or peers. It may waive only `Unresolved` or `Failed` signer checks. The event MUST still pass
content-hash, reference-hash, and room auth checks; `Invalid` events MUST NOT be allowlisted. If the content hash does
not match, the event MUST be rejected, not redacted. Implementations MUST log each override at warning level, including
the event ID, room ID, and each signer and key ID waived, and MUST record the event as locally overridden rather than
`Verified`. This override MUST NOT apply to room versions 1 and 2. For version 3+, implementations MUST verify the event
ID pins the redacted event and its content hash. The override trusts that pinned content, not the event's claimed
author. The unchanged event may still be relayed over federation as usual, but the override does not travel—receivers
apply their own verification rules, and any local override metadata MUST be stripped before federating. Any
Client-Server representation of local overrides is out of scope.

### Storage limits

Implementations MUST bound retained storage across origins. An evicted body MAY be re-fetched and re-admitted if
permitted. At capacity, implementations MUST NOT evict a body needed to verify an accepted event they still retain; they
MAY decline to admit new key evidence or new events instead. Event-backed bodies are exempt from the per-key and
per-origin retired-body caps below.

1. **Per key ID:** retain at least 2 distinct unpinned bodies; 8 is RECOMMENDED. If over the configured cap, prefer, in
   order: a body in the current payload, direct provenance, earlier first-seen time, then lower digest in bytewise
   order. Discard and log the lowest-ranked body, including the server name, key ID, and digest.

2. **Per origin:** keep no more than 50 active bodies in the current payload and 3,000 retired bodies, in addition to
   bodies needed to verify accepted events the server still retains. Retired means absent from the current payload's
   `verify_keys`; inferred retirement affects storage only. Keep active bodies. Rank other retired bodies by retirement
   time descending, then key ID in bytewise ascending order, and finally body digest in bytewise ascending order. For
   explicitly retired bodies, use the greatest observed `expired_ts`; otherwise use the greatest `valid_until_ts` from
   an admitted payload listing it as active. Log evictions with the server name, key ID, and body digest.

An event-backed body is one that verifies a signature on an event retained as validated history: the event passed
signature verification and event-state authorization. This includes a soft-failed event while the server retains it as
validated history or uses it as authorization context. An ordinary outlier that has not passed both checks is not
event-backed. Servers that answer `/_matrix/key/v2/query` MUST retain that body and at least one complete origin-signed
payload containing it for as long as the event remains in validated history. Other implementations SHOULD retain a
complete payload containing the body. Such bodies do not count toward the per-key or per-origin retired-body limits.
Listing a body in `verify_keys` alone does not make it event-backed. This priority preserves evidence that is actually
needed to reverify retained history; it does not make a key eligible outside its normal timestamp and signature rules.

Pin references MUST be owned by the event and identify the exact key body. Reprocessing or promoting the same event MUST
update its references idempotently. Implementations MUST release its references if the event is later rejected or
removed from validated history and is no longer usable as authorization context. Removing an event from the timeline
alone MUST NOT release its references while it remains validated history or usable authorization context. A shared body
remains event-backed while any retained validated event still depends on it.

### Conformance tests

Conformance tests SHOULD vary payload arrival order, direct and notary sources, restarts, backoff, and storage pressure.
They SHOULD cover equality at `valid_until_ts` and `expired_ts`, retries after new evidence arrives, and multi-signer
events where one signature fails while another signer is `Unresolved`. Historical-query tests SHOULD cover a response
larger than one page, verify that paging returns every available anchor payload per body without duplicates, and check
that a small `historical_limit` does not turn into a per-body clamp.

Tests SHOULD also give two servers the same events and key payloads in different orders, with restarts and delayed key
evidence, then compare both signature outcomes and resolved room state. In particular, an event first omitted from state
and later `Verified` SHOULD cause affected state to be recalculated. Late discovery of an `expired_ts` SHOULD be tested
in both orders, with the resulting difference treated as expected. Evidence-seeking tests SHOULD cover a failed direct
fetch, a receiver with no configured notary, and a request deferred by backoff.

## Potential issues

- A peer that never saw the signing body cannot verify the event unless a notary retained its origin-signed payload. If
  every copy is evicted, history is gone. The allowlist is a local operator decision, not protocol recovery.
- An attacker who can get a forged payload accepted can introduce a poisoned body. It remains usable until an operator
  evicts and blocks it. This does not create a new authority: the same attacker can publish a fresh key ID.
- Trying multiple bodies adds cognitive and computational complexity; verification stops at first valid signature.

## Alternatives

- **First-seen wins:** peers observing different bodies split; legitimate replacement bodies may be rejected.
- **Last-write-wins:** the old body is discarded, and peers that refresh at different times can disagree.
- **Preferred binding:** serving one body leaves event verification vague and requires notary/direct promotion rules.
- **First-observed `expired_ts`:** results depend on observation order. Taking the maximum gives order-independent
  bounds, with a deliberate bias toward historical verifiability.
- **Notary consensus:** majority voting adds third-party trust assumptions; notaries can have wrong caches.

## Security considerations

A key response's self-signature proves possession of a private key, not that the key belongs to the named server. That
authority comes from authenticated federation transport or a configured notary. A compromised endpoint or trusted notary
can introduce a forged body. Retaining multiple bodies does not prevent that attack; it prevents one observed body from
silently replacing another. Operators need to evict and block a poisoned body manually.

A holder of a retired private key may backdate events within its observed `expired_ts`. The maximum rule means a later
origin-signed payload can extend that window. This is an explicit tradeoff; the current key holder or an attacker
controlling the origin's authority can already publish a new key ID.

A taken-over origin can also claim an `expired_ts` earlier than when the key actually stopped signing, making historical
events after that claimed time unverifiable to peers that never retained a later honest retirement bound. This includes
a key previously observed only in `verify_keys` when the origin moves it directly to a backdated `old_verify_keys`
entry, or when no notary retained an honest retirement payload. In either case, no receiver has an authenticated later
retirement bound for `max(expired_ts)` to preserve. Receivers MUST NOT clamp the claim to local observation time,
because that would make verification depend on fetch order. Keeping the greatest authenticated `expired_ts`, never
revoking accepted events, and treating unverified state references as absent bounds the damage without asserting an
expiry time the origin never signed.

**Notary flooding.** A rogue notary could try to fill a cache with competing bodies and evict a legitimate one. The
retention order puts direct observations above notary-only observations, and the per-key, per-origin, and total storage
bounds still apply.

**X-Matrix request auth is separate.** Retired keys verify past events in their `expired_ts` bound, not API requests.

## Backwards compatibility

The historical query field is optional and older notaries may ignore it. Implementations that do not request history
keep the legacy response shape. No room-version change is required. Servers that already rotate to unique key IDs should
see no verification change. Servers that reused IDs remain non-conformant, but peers retaining both bodies can verify
events signed by either. A `Failed` event MUST NOT remain in a permanent rejection cache.

An implementation may roll out retention before trial verification, but both phases must ultimately follow this
proposal: first retain and log all admitted bodies, then try all eligible bodies and request history after verification
failures. This is deployment guidance, not a change to the requirements above.

## Unstable prefix

While unstable, requesters use `tk.nutra.msc4499.include_historical`, `tk.nutra.msc4499.historical_limit`, and
`tk.nutra.msc4499.historical_from`, and notaries return `tk.nutra.msc4499.next_batch` when pagination continues (or
`next_batch` once stable, matching the request namespace; if a request mixes stable and unstable names, `next_batch` is
used). Stable/accepted IDs: `include_historical`, `historical_limit`, `historical_from`, and `next_batch`. If both names
for a request field are present with conflicting values, notaries reject the request with HTTP 400 and
`M_INVALID_PARAM`.

## Dependencies

This proposal is independent. It only adds the optional historical query to the wire. It does not require other MSCs or
a new room version. It complements MSC4029 and MSC3383, which clarify federation request auth. It also complements
discovery and transport work in MSC1711, MSC1708, MSC1831, and MSC4045, but it has no dependency on them.

## Open questions

How should moderation tools treat events that remain `Unresolved` because no source can provide a signing body: as a
temporary outage, or as something to surface to operators?

## Future considerations

A future room version can use content-addressed key IDs (from public-key bytes rather than operator-assigned labels).
This prevents reuse of a key ID, but requires a new room version and does not recover previously clobbered material.
MSC4291 did this for room IDs.

Appendix A specifies an optional DNSSEC-anchored signing-key rotation history with pre-rotated master keys. Where a
DNSSEC master binding is active, it constrains live `X-Matrix` request authentication and establishes signed ordering
and fork detection for retained history, without altering event verification, recovering lost key material, preventing
split-view equivocation, or proving continuity across a cold-start domain takeover. Independent witnesses or a
transparency log remain future work.

Related proposals are below; none replaces the cache behavior needed today.

- MSC4430 on member keys,
- MSC4428 and MSC4345 on stable server identity,
- MSC4100 on scoped signing keys,
- MSC2961 on external signatures, and
- MSC4556 for notary request limits.

## Appendix A: Authenticated signing-key rotation history

This appendix specifies an optional DNSSEC-anchored continuity layer for signing keys published by
`GET /_matrix/key/v2/server` and relayed through `POST /_matrix/key/v2/query`. An opting-in server publishes a
DNSSEC-authenticated **master key** and **next-master commitment** in DNS, and carries a signed, hash-chained rotation
history in its key response.

Where a DNSSEC master binding is active, rotation history constrains live `X-Matrix` request authentication against
compromised online keys, extension stripping, and stale-payload replay, and exposes forks and unchained DNS swaps. It
NEVER alters MSC4499 event signature verification, `expired_ts` bounds, room authorization, or state resolution.
However, differences in which requests are accepted can delay or prevent event delivery, so legacy and supporting
homeservers are not guaranteed to reach the same room state.

### A.1 Terms and scope

<!-- markdownlint-disable MD013 -->

| Term                         | Meaning                                                                                                                                         |
| ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| Master key $M_g$             | Offline Ed25519 public key for generation $g$, kept separate from online signing keys.                                                          |
| Next-master commitment $C_g$ | Pre-rotation commitment $\text{SHA-256}(\texttt{"matrix-key-master-commit-v1\textbackslash 0"} \parallel M_{g+1})$ published with $M_g$.        |
| Master binding $B_g$         | Validated tuple `(server_name, master_generation, status, master_key, next_master_commit)`.                                                     |
| Master transition $T$        | Signed statement advancing generation $g$ to $g + 1$ (`rotate` or `recover`) or ending the chain (`retire`).                                    |
| Rotation record $R_{g,s}$    | Canonical, $M_g$-signed statement at generation $g$, sequence $s$ (`authorize`, `cutoff`, or `revoke`).                                         |
| Record digest $D(R_{g,s})$   | Domain-separated SHA-256 digest of `record_body`, excluding `signature`.                                                                        |
| Canonical key body           | Canonical JSON object `{algorithm, key_id, public_key, server_name}` whose digest is `key_digest`.                                              |
| Record fork                  | Two distinct valid records at the same `(server_name, master_generation, sequence)`, either both at sequence `0` or sharing a validated prefix. |
| Transition fork              | Two distinct valid transitions from the same `(server_name, from_generation)`.                                                                  |
| Binding state                | Per-origin receiver state: `absent`, `active`, `forked`, `discontinuous`, or `retired`.                                                         |

<!-- markdownlint-enable MD013 -->

A rotation record supplements MSC4499 payload authentication and retention; it never replaces the origin self-signature
required on every active `verify_keys` entry. A malformed or absent extension MUST NOT invalidate an otherwise valid
MSC4499 key payload for event verification.

### A.2 Cryptography, encodings, and domain separation

All digests use SHA-256 (32 bytes). All Ed25519 signatures MUST be verified under
[ZIP-215](https://zips.z.cash/zip-0215) rules (`[8][S]B == [8]R + [8][k]A` with canonical scalar $0 \le S < L$).

Every JSON object defined in this appendix MUST reject duplicate member names in the raw JSON before ordinary parsing
(matching [Accepting key responses](#accepting-key-responses)), non-integer numbers (floats, exponents, booleans where
integers are required), unknown member names, missing members, and integers outside the interoperable safe range $0$
through $2^{53} - 1$ (9,007,199,254,740,991), inclusive. Hashed and signed JSON uses Matrix Canonical JSON.

All binary values in Appendix A JSON objects and DNS records use **canonical unpadded base64url** (RFC 4648 §5, alphabet
`[A-Za-z0-9_-]`, no `=` padding) and MUST round-trip to the identical string when decoded and re-encoded:

- 32-byte digests, commitments, and Ed25519 public keys: 43 characters.
- 64-byte Ed25519 signatures: 86 characters.

When matching an Appendix A key against MSC4499 `verify_keys` or `old_verify_keys` (which use standard base64),
receivers compare the **decoded 32-byte public key**.

Every hash and signature prepends a distinct ASCII domain tag terminated by a single NUL byte (`0x00`):

<!-- markdownlint-disable MD013 -->

| Purpose                                               | Domain-separated input bytes                                                   |
| ----------------------------------------------------- | ------------------------------------------------------------------------------ |
| Next-master commitment (`next_master_commit`)         | `matrix-key-master-commit-v1\0` $\parallel$ 32-byte raw next master public key |
| Canonical key body digest (`key_digest`)              | `matrix-key-body-v1\0` $\parallel$ `canonical_json(canonical_key_body)`        |
| Rotation record signature (`signature`)               | `matrix-key-rotation-v1\0` $\parallel$ `canonical_json(record_body)`           |
| Rotation record digest (`record_digest`)              | `matrix-key-rotation-rec-v1\0` $\parallel$ `canonical_json(record_body)`       |
| Master transition old-key signature (`old_signature`) | `matrix-key-master-tx-old-v1\0` $\parallel$ `canonical_json(transition_body)`  |
| Master transition new-key signature (`new_signature`) | `matrix-key-master-tx-new-v1\0` $\parallel$ `canonical_json(transition_body)`  |
| Master transition digest (`transition_digest`)        | `matrix-key-master-tx-rec-v1\0` $\parallel$ `canonical_json(transition_body)`  |

<!-- markdownlint-enable MD013 -->

`server_name` MUST be normalized Matrix form: lowercase ASCII host (IDNs as RFC 5891 A-labels) with optional `:port`
(`1..65535`, no leading zeros). For a Matrix `key_id` of the form `<algorithm>:<version>` (split on the first `:`, total
length 1–255 UTF-8 bytes, `<algorithm>` equal to `"ed25519"` and non-empty `<version>`), `canonical_key_body` has
exactly four members:

```json
{
  "algorithm": "ed25519",
  "key_id": "ed25519:0",
  "public_key": "<43-char canonical base64url of the 32 decoded key bytes>",
  "server_name": "example.org"
}
```

`key_digest` supplements `key_id` by committing to the complete key-body tuple; it does not replace `key_id`.

### A.3 DNS master binding

An opting-in operator publishes a DNSSEC-signed `TXT` RRset at `_matrix-key.<host>.` when `server_name` has no explicit
port, and `_<port>._matrix-key.<host>.` when it does. Including the port label prevents distinct Matrix server names on
one host from colliding. IP-literal server names cannot use this DNS mechanism. Matrix server discovery is unchanged.

Each `TXT` RDATA (concatenating character-strings per RFC 1035 §3.3.14) uses semicolon-delimited `tag=value` pairs with
optional ASCII spaces or tabs around `;` and `=`:

```text
v=matrix-key-v1; gen=0; status=active; key=<43-char base64url M_0>; next=<43-char base64url C_0>
v=matrix-key-v1; gen=3; status=retired
```

1. `v` MUST be the first tag; TXT records without `v=matrix-key-v1` are ignored. Within `v=matrix-key-v1`, duplicate
   tags or invalid known-tag values invalidate the record; unknown tags MUST be ignored.
2. `gen` is REQUIRED (canonical decimal integer in $0 \dots 2^{53} - 1$). `status` is OPTIONAL and defaults to `active`
   (`active` or `retired`).
3. When `status=active`, `key` and `next` are REQUIRED (43-char base64url). When `status=retired`, `key` and `next` MUST
   be absent.
4. An RRset MAY carry adjacent generations (e.g., `gen=g` and `gen=g+1` during rollover), up to 8 `v=matrix-key-v1`
   records, evaluated in ascending `gen` order. Conflicting records with the same `gen` or any malformed
   `v=matrix-key-v1` record invalidate the RRset (treated like `Bogus`).

Receivers MUST obtain DNSSEC status from a trusted validating resolver or validate locally, clamping cached TTLs to
`[60s, 86400s]`, and MUST distinguish four outcomes:

<!-- markdownlint-disable MD013 -->

| DNSSEC outcome                                                                   | State `absent` (no prior binding)                                                                           | Cached `active`, `forked`, `discontinuous`, or `retired` binding         |
| -------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| **Secure** (valid `v=matrix-key-v1` RRset)                                       | Bootstrap highest `gen` (`active`, or `retired` if `status=retired`); mark continuity `< gen` as `unknown`. | Evaluate against cached binding per §A.4 and §A.7.                       |
| **Secure NODATA / NXDOMAIN** (or Secure RRset with no `v=matrix-key-v1` records) | Remain `absent`.                                                                                            | If already `retired`, remain `retired`; otherwise enter `discontinuous`. |
| **Insecure** (unsigned zone / broken DS chain)                                   | Remain `absent` (never trust unsigned DNS).                                                                 | DNSSEC downgrade: retain cached history and enter `discontinuous`.       |
| **Bogus / Indeterminate** (bad RRSIG, `SERVFAIL`, timeout, malformed RRset)      | Remain `absent`; negative-cache with backoff.                                                               | Preserve cached binding and state unchanged; apply backoff.              |

<!-- markdownlint-enable MD013 -->

DNS is a bootstrap and corroboration source, not the history store. DNS changes never erase cached history.

### A.4 Master-key transitions

A transition body is a canonical JSON object with **exact** 10 members:

```json
{
  "version": 1,
  "server_name": "example.org",
  "action": "rotate",
  "from_generation": 0,
  "to_generation": 1,
  "from_master_key": "<43-char base64url M_0>",
  "to_master_key": "<43-char base64url M_1>",
  "to_next_master_commit": "<43-char base64url C_1>",
  "final_sequence": 7,
  "final_record_digest": "<43-char base64url D(R_{0,7}), or null>"
}
```

The signed transition adds **exact** two members: `old_signature` (86-char base64url or `null`) and `new_signature`
(86-char base64url). Given cached binding $B_g = (\text{server\_name}, g, \texttt{active}, M_g, C_g)$,
`verify_transition(T, B_g)` holds iff the object parses under §A.2 with `version == 1`,
`T.server_name == B_g.server_name`, `T.from_generation == g`, `T.from_master_key == M_g`, `T.to_master_key != M_g`,
`T.to_master_key` opens $C_g$
($\text{SHA-256}(\texttt{"matrix-key-master-commit-v1\textbackslash 0"} \parallel
\text{decode}(\texttt{to\_master\_key})) = C_g$),
`new_signature` verifies under `to_master_key`, and one action rule holds:

1. **`action == "rotate"`:** `to_generation == g + 1` ($\le 2^{53} - 1$), `to_next_master_commit` is 43-char base64url,
   `final_sequence` and `final_record_digest` are either both `null` or an integer in `0..255` and 43-char base64url
   digest, and `old_signature` MUST be non-null and verify under $M_g$. While in `active` or `forked`, a valid `rotate`
   MAY be accepted before DNS TTL expiry.
2. **`action == "recover"`:** `to_generation == g + 1` ($\le 2^{53} - 1$), `to_next_master_commit` is 43-char base64url,
   and `old_signature`, `final_sequence`, and `final_record_digest` MUST all be `null` (superseding generation $g$
   wholesale, including when $g$ is `forked`). `recover` proves authority of pre-committed $M_{g+1}$, not why $M_g$ was
   abandoned. Any transition chain containing a `recover` step, or exiting `discontinuous`, MUST be corroborated at its
   terminal generation $g'$ by a DNSSEC `Secure` active record matching `(gen=g', key=M_{g'}, next=C_{g'})`.
3. **`action == "retire"`:** `to_generation` and `to_next_master_commit` MUST be `null`; `final_sequence` and
   `final_record_digest` are either both `null` or an integer in `0..255` and 43-char base64url digest; and
   `to_master_key` reveals $M_{g+1}$ opening $C_g$ to verify `new_signature`. `old_signature` MUST be `null` or, if
   present, verify under $M_g$. `retire` MUST be corroborated by a DNSSEC `Secure` record with `gen=g` and
   `status=retired`; `NODATA`/`NXDOMAIN` alone MUST NOT authorize retirement from `active`, `forked`, or
   `discontinuous`.

Two distinct valid transitions out of the same `(server_name, from_generation)` are a **transition fork**: retain both
and enter `discontinuous`. If both $M_g$ and $M_{g+1}$ are lost, publishing an unchained DNSSEC key puts cached
receivers in `discontinuous`, while cold receivers bootstrap at the new generation with prior continuity `unknown`. On
`rotate` or `retire`, `(final_sequence, final_record_digest)` is an audit pin for generation $g$: validated records in
generation $g$ outside that digest's ancestor chain SHOULD be logged as anomalies, but MUST NOT block the
$M_{g+1}$-signed transition. Operators opting in MUST deploy `rotation_history` on `GET /_matrix/key/v2/server` before
publishing `_matrix-key` in DNS so peers never observe an `active` binding with missing history.

### A.5 Rotation records

A rotation record body is a canonical JSON object with **exact** 12 members:

```json
{
  "version": 1,
  "server_name": "example.org",
  "master_generation": 0,
  "sequence": 0,
  "previous": null,
  "previous_transition": null,
  "action": "authorize",
  "min_active_sequence": 0,
  "target_sequence": null,
  "key_id": "ed25519:0",
  "public_key": "<43-char canonical base64url public key>",
  "key_digest": "<43-char canonical base64url key_digest>"
}
```

The signed record adds **exact** one member: `signature` (86-char base64url signature by $M_g$). Given validated binding
$B_g$, optional validated incoming transition $T_g$, and validated prefix $C = [R_{g,0}, \dots, R_{g,s-1}]$ (empty iff
`s == 0`, with parent $P = R_{g,s-1}$ when `s > 0`), `verify_record(R, C, B_g, T_g)` holds iff `R` parses under §A.2
with `version == 1`, `R.server_name == B_g.server_name`, `R.master_generation == g`, `R.signature` verifies under $M_g$,
and:

1. **Linkage:**
   - At `sequence == 0`: `C` is empty, `previous` MUST be `null`, `action` MUST be `"authorize"`, and
     `min_active_sequence` MUST be `0`. `previous_transition` MUST be `null` iff `g == 0`, and MUST be a canonical
     43-char base64url digest for every `g > 0`. If $T_g$ is held, `previous_transition` MUST equal $D(T_g)$; on cold
     bootstrap at `g > 0` without $T_g$, retain the digest as unverified and check it if $T_g$ is later observed.
   - At `sequence > 0`: `P` is present with `R.sequence == P.sequence + 1`, `R.previous == D(P)`, and
     `R.previous_transition` MUST be `null`.

2. **Action rules:**
   - **`"authorize"`:** `target_sequence` MUST be `null`; `key_id`, `public_key`, and `key_digest` MUST be valid
     non-null strings with `key_digest` matching §A.2; and
     `P.min_active_sequence <= R.min_active_sequence <= R.sequence` (at `s == 0`, `0`). Within `C`, `key_id` MUST NOT
     already have been authorized and decoded `public_key` bytes MUST NOT already have been revoked. Across
     transition-linked prior generations, `key_id` MAY reappear only with identical decoded `public_key` bytes.
   - **`"cutoff"`:** `s > 0`; `target_sequence`, `key_id`, `public_key`, and `key_digest` MUST all be `null`; and
     `P.min_active_sequence < R.min_active_sequence <= R.sequence`.
   - **`"revoke"`:** `s > 0`; `key_id` and `public_key` MUST be `null`;
     `R.min_active_sequence == P.min_active_sequence`; `target_sequence` MUST be an integer `0 <= target_sequence < s`
     naming an `"authorize"` record on `C`; and `key_digest` MUST equal that target record's `key_digest`.

Revocation is permanent for those decoded `public_key` bytes within generation `g`, never alters `min_active_sequence`
or `expired_ts`, and never revokes accepted events. For any validated chain slice $J = [R_{g,0}, \dots, R_{g,k}]$, its
derived active key set is all `(key_id, decoded_public_key)` pairs from `"authorize"` records in $J$ at sequence
$i \in [R_{g,k}.\texttt{min\_active\_sequence}, k]$ whose decoded `public_key` bytes were not revoked in $J$ (not
necessarily a contiguous suffix). Operators SHOULD NOT publish a `cutoff` or `revoke` that empties the active set unless
intentionally failing closed during an incident.

### A.6 Payload carriage and notaries

Key responses MAY include top-level `rotation_history` (or unstable `tk.nutra.msc4499.rotation_history`; if both are
present, they MUST be canonically identical or the extension is ignored as malformed). The object contains exact members
`version` (`1`), `master_transitions` (up to 32 signed transitions ordered by `from_generation`), and `records` (up to
256 signed records ordered by `(master_generation, sequence)`), with total serialized UTF-8 size at most 131,072 bytes
(128 KiB).

Each generation establishes its own active key set starting at `(g, 0)`. An opting-in origin MUST include the complete
chain `0..H` for its active generation (covering its active `verify_keys`, including re-authorizing any carried-over
online keys at `(g, 0)` on a master rotation) plus recent `master_transitions` bridging prior generations. Notaries MUST
preserve `rotation_history` verbatim inside retained origin-signed payloads and MUST NOT synthesize, edit, strip, merge,
or renumber entries.

### A.7 Receiver state machine and X-Matrix enforcement

Receivers separate **validated records** (whose full chain from `(g, 0)` passes `verify_record`, capped at 2 conflicting
validated digests per `(g, s)`) from **orphan records** (statelessly valid `s > 0` records whose `previous` is not yet
validated, capped at 64 per origin). Any record whose `previous` is already validated and that fails `verify_record`
MUST be discarded immediately so invalid or unchained records cannot squat on validated slots. On cold bootstrap at
`g > 0`, if a later payload supplies an incoming transition into `g` verified under $M_g$, receivers check `(g, 0)`'s
`previous_transition` against it; on mismatch, `(g, 0)` and its descendants are invalidated and the origin enters
`discontinuous`.

Within active generation $g$, let $\mathcal{M}$ be the set of maximal validated chains starting from `(g, 0)`
reconstructed from retained records:

- **No genesis yet ($\mathcal{M} = \emptyset$):** Authorized active set is empty; refresh DNS and direct key endpoint
  under MSC4499 backoff rules, and reject `X-Matrix` if still empty. Stripping `rotation_history` therefore cannot fall
  back to unrecorded keys.
- **Linear ($|\mathcal{M}| = 1$):** State is `active`; authorized active set is derived from the unique chain $J$.
- **Forked ($|\mathcal{M}| \ge 2$):** State enters `forked`; log `(server_name, g, d, digest_a, digest_b)` and trigger a
  bounded refresh. Let $d \ge 0$ be the lowest sequence where two chains in $\mathcal{M}$ differ and
  $J = [R_{g,0}, \dots, R_{g,d-1}]$ be their longest common prefix (an 00FC-style common-ancestor freeze analogy, not a
  claim of cross-MSC normative parity):
  - If $d > 0$: freeze live `X-Matrix` authorization at $J$'s derived active set; records at $\ge d$ on all branches are
    excluded.
  - If $d == 0$: $J$ is empty; **fail closed** (authorized active set is empty) until a valid `rotate` or `recover`
    advances to $g + 1$. Never fall back to generation $g - 1$'s keys as current, as that could undo a retirement or
    revocation.

An `X-Matrix` request for an origin in `active` or `forked` is accepted iff it satisfies MSC4499's
[Event and request verification](#event-and-request-verification) live-payload rule **AND** its
`(key_id, decoded_public_key)` is in the history-authorized active set above. In `absent` or `retired`, MSC4499's
ordinary live-payload rule applies. In `discontinuous`, retain cached history and fail closed for `X-Matrix`. A
DNS-induced discontinuity clears when the expected DNSSEC binding returns or a DNSSEC-corroborated transition chain
bridges to the current DNSSEC generation; a cryptographic discontinuity (a transition fork or a `(g, 0)`
`previous_transition` mismatch) clears only via an un-forked DNSSEC-corroborated transition to a higher generation (when
no transition fork exists) or an explicit local operator reset. Event verification ALWAYS follows MSC4499 regardless of
Appendix A state.

### A.8 Filters and compact summaries

Probabilistic membership filters (Bloom, Cuckoo, XOR, Binary Fuse, Ribbon) MUST NOT authorize current keys or replace
signed rotation records. Their one-way guarantee holds only relative to the exact set built into the snapshot: inserted
members do not produce false negatives, while non-members can produce false positives, and the filter itself proves
neither completeness, freshness, nor non-stripping. Grinding candidate keys against an allowlist filter's false-positive
rate would bypass authorization if hits were trusted, or cause lookup amplification if hits trigger exact checks.

Appendix A already assigns dense sequence numbers alongside small exact records; an exact bitset over sequence slots can
summarize slot status locally but still depends on the signed records to map slots to key bodies. Advisory static
filters MAY be explored separately as notary historical-archive routing hints (where a negative answer reflects only
that notary's advertised snapshot); exact set reconciliation belongs in MSC4521.

### A.9 Storage bounds and operator actions

Receivers MUST bound Appendix A storage per origin: retain at least 32 master generations/transitions (always keeping
the active generation, unresolved fork/discontinuity proofs, and generations referenced by retained key bodies), up to
256 validated sequence slots and at most 2 conflicting digests per `(g, s)`, and at most 64 orphan records (evicting
lowest `(g, s)`, then highest digest, logging overflow, and never advancing the validated tip from orphans). Operators
MUST have local-only controls (never triggered by federation traffic) to inspect binding state, active/revoked keys, and
fork proofs, and to explicitly reset a `discontinuous` binding after out-of-band verification (logged at warning level).

### A.10 Conformance scenarios and known gaps

`4499_rot_ref.py` exercises `H1`–`H28` with real ZIP-215 Ed25519 signatures, strict JSON/base64url validation, and
arrival-order permutations:

<!-- markdownlint-disable MD013 -->

| #       | Scenario                                                                                                                                                                                                                                              | Expected outcome                                                                                                                                                                                                                                                                            |
| ------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| H1–H2   | `absent` / `Insecure` DNS vs. `Secure` `gen=0` bootstrap                                                                                                                                                                                              | Legacy behavior when `absent`; history-enforced `active` when `Secure`.                                                                                                                                                                                                                     |
| H3–H5   | Rolling overlap, `cutoff`, and immediate `authorize` cutoff                                                                                                                                                                                           | Overlap keeps `[m, H]` live; cutoff drops `< m` for `X-Matrix` without touching events.                                                                                                                                                                                                     |
| H6–H8   | Unrecorded key injection, stripped `rotation_history`, stale payload replay                                                                                                                                                                           | All rejected for `X-Matrix` when `active`; MSC4499 event verification unaffected.                                                                                                                                                                                                           |
| H9–H12  | Planned `rotate`, DNSSEC-corroborated `recover`, uncorroborated `recover`, bad $C_0$                                                                                                                                                                  | Valid `rotate`/`recover` advance to `g+1`; uncorroborated `recover` and bad $C_0$ fail.                                                                                                                                                                                                     |
| H13a–b  | Fork at `s > 0` (`authorize`/`cutoff`/`revoke`) vs. fork at `s == 0`                                                                                                                                                                                  | `s > 0` freezes `request_allowed` at prefix `< s`; `s == 0` fails closed.                                                                                                                                                                                                                   |
| H14–H16 | Corroborated `retire` (+ post-retire `NODATA`), unannounced `NODATA`/`Insecure`, `Bogus`                                                                                                                                                              | `retire` resumes MSC4499 rule; unannounced `NODATA`/`Insecure` -> `discontinuous`; `Bogus` keeps state.                                                                                                                                                                                     |
| H17–H18 | Port-scoped DNS owner names, dual-TXT rollover, malformed JSON/base64url/bounds                                                                                                                                                                       | Ports isolated; rollover advances cleanly; malformed inputs rejected without breaking events.                                                                                                                                                                                               |
| H19–H22 | Mid-overlap `revoke` + re-auth block, 24-permutation orphan/fork orderings, cold `g > 0` + multi-hop bridge, ZIP-215 torsion/non-canonical-$y$/$S \ge L$                                                                                              | Only target revoked permanently; all permutations identical; ZIP-215 edge cases exact.                                                                                                                                                                                                      |
| H23–H28 | Exiting `discontinuous` without DNSSEC, orphan/invalid slot squatting, cold-bootstrap transition mismatch, stable/unstable wire conflict, DNS refresh over cryptographic discontinuity, same-payload transition forks, cross-generation key isolation | Exit requires fresh `Secure` DNS; genuine records get validated slots; mismatches enter `discontinuous`; conflicting extension is ignored without dropping events; crypto discontinuities survive DNS refresh; transition forks are order-independent; operator reset isolates key history. |

<!-- markdownlint-enable MD013 -->

**Known gaps:** Without independent witnesses or a transparency log, a compromised $M_g$ can serve disjoint valid
branches to peers that never compare history (**KG1**); cached DNS answers can lag up to the clamped 24h TTL (**KG2**);
cold receivers cannot distinguish total key loss from domain takeover (**KG3**); simultaneous compromise of $M_g$ and
$M_{g+1}$, or of $M_{g+1}$ and DNSSEC, defeats pre-rotation (**KG4**); and sequence ordering never establishes
wall-clock compromise time for historical events within MSC4499's `expired_ts` window (**KG5**).
