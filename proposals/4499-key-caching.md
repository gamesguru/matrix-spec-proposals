# MSC4499: Server signing key caching and key ID collision handling

Matrix does not specify what to do when a server publishes two different public
keys under the same key ID. Some homeservers replace the old key; others keep
it. As a result, the same event can verify on one server and fail on another. If
the old key was discarded, historical events may become unverifiable.

This proposal says to keep each authenticated key body that is observed and try
each eligible body when verifying event signatures. It also defines how notaries
return retained history, how receivers handle missing evidence, and how storage
stays bounded. It updates the key caching and query behavior in the
[Server-Server API](https://spec.matrix.org/v1.18/server-server-api/#retrieving-server-keys).

A key ID is only a label; it does not prove that two responses contain the same
key. Reusing an ID for a different key remains a protocol violation. Keeping
both bodies limits the damage it causes, but does not make the reuse valid.

## Proposal

### Scope

These rules apply to remote server signing keys obtained from
`GET /_matrix/key/v2/server` or `POST /_matrix/key/v2/query`. They cover event
signature verification and the caching needed for it. They do not change room
authorization rules or request authentication.

### Caching keys

Homeservers MUST cache authenticated key responses. They MUST persist retained
key bodies and enough origin-signed payload data to serve them after a restart.
A notary MUST keep at least one complete, origin-signed payload for each body it
retains.

A cached response's lifetime MUST be clamped to no more than seven days from
when it was fetched. Homeservers SHOULD refresh before that deadline. For the
same body, receivers keep the greatest clamped `valid_until_ts` they have
observed. If a later response places a body in `old_verify_keys`, the receiver
records its `expired_ts`.

Homeservers MUST use cached keys rather than fetch on every event or request.
They MUST cache fetch failures and apply exponential backoff per remote server.
For a server in backoff, authentication that requires a fetch MAY trigger one
rate-limited attempt during the interval; all other demand in that interval MUST
fail fast against the negative cache. Implementations SHOULD coalesce
overlapping fetches for the same target and source (direct or a particular
notary), so concurrent waiters share the same result. A shared failed attempt
counts once toward backoff. A successful, authenticated fetch SHOULD clear the
backoff.

An unknown key or a failed event signature may trigger a refresh, subject to
those cache and backoff rules. Receivers SHOULD try a direct fetch and then a
notary historical query. If new key evidence arrives, they MUST retry retained
events that were unresolved or failed for that key.

A single payload MUST NOT contain more than 50 active keys in `verify_keys` or
3,000 retired keys in `old_verify_keys`. Receivers MUST reject a payload that
exceeds either limit.

### Accepting key responses

A key response is usable only when all of the following are true:

1. It is valid JSON with no duplicate object member names. Receivers MUST detect
   duplicate names in the raw JSON before ordinary parsing.
2. Its `server_name` matches the server whose keys were requested, its key IDs
   are no longer than 255 UTF-8 bytes, and it contains at least one active key.
3. A key ID does not map to different key bodies within that one payload,
   including across `verify_keys` and `old_verify_keys`.
4. Every entry in `verify_keys` has a valid signature from the origin under that
   key, checked against the listed body. `old_verify_keys` entries are covered
   by the origin-signed payload but cannot prove possession of a lost private
   key.
5. For a direct fetch, federation transport authenticates the endpoint for the
   requested server name. For a notary response, the notary signature is valid
   and the origin-signed payload is preserved unchanged.

A payload that fails validation is not evidence that the origin has no keys.
When a notary response contains several payloads, a malformed payload MUST NOT
prevent valid payloads in the same response from being processed.

Operators may block a specific key body for an origin. A blocked body MUST NOT
be admitted again from a later response. A relayed event, state response, or
bare key supplied by another server does not add key evidence.

### Collisions and retained bodies

A key body is identified by the server name, algorithm, key ID, and decoded
public-key bytes. Different base64 spellings of the same decoded bytes are the
same body. The SHA-256 digest of the decoded bytes is used for indexing,
logging, and operator actions.

When an authenticated payload presents a different body under a key ID already
seen, receivers MUST retain both bodies, subject to the storage limits below.
They MUST NOT choose a winner based on arrival order or whether the response
came directly or through a notary. For each body, receivers track:

- the greatest clamped `valid_until_ts` from payloads listing it in
  `verify_keys`;
- the greatest `expired_ts` from payloads listing it in `old_verify_keys`;
- whether it was seen directly, through a notary, or both; and
- whether it is corroborated by an origin-signed payload listing it as active.

The current payload is the admitted payload with the greatest clamped
`valid_until_ts`; ties go to direct provenance, then the lowest SHA-256 digest
of its canonical JSON with `signatures` and `unsigned` removed. This choice is
only for retention ranking and efficiency. It does not choose which key may
verify an event. A body is direct if it has appeared in a direct fetch, and
notary-only otherwise. If a direct fetch later returns the same body, promote it
to direct. Receivers SHOULD try a direct fetch after learning a body from a
notary, without delaying the current verification.

A body absent from the current payload is treated as retired for storage
ranking. That inference does not set an `expired_ts`, say when the key stopped
being used, or bound event verification. A newer payload that omits a key does
not prove that the key is safe to discard. Notaries and receivers may still
evict it under the storage limits; eviction can remove the only retained copy of
the origin-signed payload, leaving old events unverifiable to peers that never
cached it.

A single payload with conflicting bodies under one key ID is malformed. Separate
origin-signed payloads in a historical notary response may contain different
bodies under that ID. If the same body appears in both `verify_keys` and
`old_verify_keys`, the `expired_ts` applies; its active listing does not remove
the retirement bound.

### Notary queries

Notaries MUST return complete origin-signed payloads without merging or editing
them, apart from adding the notary's own signature. In particular, they MUST NOT
rewrite key maps or invent `expired_ts` values. When a fetch finds a body that
conflicts with one already retained, the notary MUST retain both bodies and at
least one complete signed payload for each, subject to storage limits. This
applies to observations from the time the rule is deployed; it cannot restore
payloads that a notary already discarded.

For an ordinary query, a notary returns at most one payload per requested key
ID. It chooses the payload with the greatest `valid_until_ts`. Payloads for one
server in the same ordinary response MUST NOT disagree about a key ID, since
deployed requesters may merge them in response order. If the requester sets
`minimum_valid_until_ts`, the notary SHOULD fetch a payload that meets it. If
omitted, the notary uses the current time. If it cannot meet the requested time,
it MAY return the best retained payload or omit the server. It MUST NOT alter a
signed payload to meet the requested lifetime. An omitted entry means missing
evidence, not “this server has no keys.”

A requester may ask for retained history by adding
`"tk.nutra.msc4499.include_historical": true` to a key ID's query criteria. A
supporting notary MUST return the ordinary payload and, for each retained body
under that key ID, up to two distinct historical payloads:

- the payload with the greatest `valid_until_ts` that listed the body in
  `verify_keys`; and
- the payload with the greatest `expired_ts` that listed it in
  `old_verify_keys`.

The notary MUST NOT merge these payloads. It returns the ordinary payload first
if it was not already selected, then orders the others by descending
`valid_until_ts` and body digest in bytewise ascending order. Requesters MUST
authenticate each payload independently. An expired response may still prove
that a key was valid for an event's historical timestamp. Older notaries may
ignore the unknown query field. If one explicitly rejects it, the requester MAY
retry once without it, but that retry provides no historical evidence.

If an upstream payload is malformed, the notary MUST still return HTTP 200 for
the query and omit only that payload. It may return other valid payloads in the
same batch. An empty result or missing historical payload is missing evidence,
not proof that the origin has no keys.

### Event and request verification

For an event signed by a server with key ID `algorithm:key_id` at timestamp
`T = origin_server_ts`, receivers MUST try every retained body for that server
and ID that is eligible at `T`. The signature verifies if any eligible body
validates it. Candidate order MUST NOT change the result. Implementations SHOULD
try a body in the current payload first for efficiency and stop after a valid
signature.

A body's eligibility depends on whether it has an observed `expired_ts` and on
the room version:

- If the body has `expired_ts`, it is usable when `T <= expired_ts`. It is
  unusable when `T > expired_ts`. This bound applies to the event timestamp,
  even if verification happens later. `valid_until_ts` does not replace this
  retirement bound.
- For an unretired body in room versions 5 and later, the receiver needs an
  admitted payload listing that exact body in `verify_keys` with
  `valid_until_ts >= T`. If it has no such payload, it MUST refresh before
  accepting the signature. If no covering payload can be obtained, the signer is
  unresolved.
- In room versions 1–4, `valid_until_ts` is not a cutoff for an unretired key.

Both comparisons are inclusive and use integer milliseconds. A surprising
`expired_ts` is still applied as signed; implementations MAY log it but MUST NOT
reject it just because it is unusual or later than `valid_until_ts`. If
authenticated payloads give the same body different `expired_ts` values,
receivers MUST keep the greatest value. Once observed, an `expired_ts` cannot be
cleared by later listing that body as active; rotation must use a new key ID.

Request authentication is separate. An `X-Matrix` request may be authenticated
only by a body listed in `verify_keys` in an admitted payload whose clamped
`valid_until_ts` is greater than or equal to the receiver's current time. Bodies
known only from `old_verify_keys`, or whose active listings have all expired,
MUST NOT authenticate requests. Request authentication does not use event
timestamps or `expired_ts`.

Each event's signature outcome is one of:

- **Invalid:** the signature material is malformed or a required signer has no
  signature. New key evidence cannot change this.
- **Verified:** every required signer has an eligible body that validates its
  signature.
- **Unresolved:** at least one signer has no eligible body, or required
  freshness evidence could not be fetched.
- **Failed:** every signer has candidates, but at least one required signature
  fails against all of them.

If one signer's signature fails but another required signer has no candidates,
the event is Unresolved: the missing key may still validate its signature.

Unresolved and Failed are not final rejection decisions. A receiver MUST NOT
permanently reject an event or its dependants solely for either result. It MUST
re-evaluate retained events when new evidence arrives. A Failed event may be
dropped locally, but MUST be fully checked again if presented later. If an event
named by state, a state response, or an auth chain is absent locally because its
signature is Unresolved or Failed, it MUST be treated as unavailable, not as a
state-resolution failure. Missing auth data for an event already accepted is a
separate local error.

For the same retained payloads, verification MUST give the same result
regardless of arrival order, direct or notary source, and process restart. Apart
from first learning an `expired_ts`, adding a key body may move an event from
Unresolved or Failed to Verified, but not the reverse. Learning an `expired_ts`
may make a body ineligible for events after that time. Already accepted events
are not revoked. These guarantees depend on retaining the same evidence; storage
limits can cause different servers to reach different outcomes. That is a
difference in available evidence, not a difference in verification policy.

### Rotation, loss, and operator recovery

When rotating a key, an origin MUST use a new, unique key ID, publish the old
key in `old_verify_keys` with an appropriate `expired_ts`, and publish the new
key in `verify_keys`. Reusing an ID for a different key body is a protocol
violation. If it happens, the administrator SHOULD switch immediately to a fresh
ID.

Homeserver implementations SHOULD detect at startup when a configured key body
has changed under a previously persisted key ID, and MUST refuse to start in
that case with an error explaining how to restore the old key or choose a new
ID. Implementations SHOULD generate IDs with a collision-resistant random
component or persisted uniqueness state; timestamps alone can repeat after state
loss. A startup check may also query configured notaries.

If a private key is lost, the administrator MUST create a new key with a new ID.
If the old public key is known, it SHOULD be published in `old_verify_keys` with
an estimated `expired_ts`. A payload that lists it only as old is uncorroborated
unless an admitted payload previously listed the same body as active or an
operator verifies it independently. If the public key is lost entirely, events
signed by it cannot be recovered on servers that never cached it. If every peer
and notary that retained a payload later evicts it, a historical query cannot
restore it. This proposal has no separate origin-controlled retention signal;
adding one would need its own update, replay, and compromise rules.

Implementations MUST provide an operator mechanism to evict a retained body by
server name, key ID, and digest. They SHOULD allow the operator to block that
digest from future admission. Eviction and blocking MUST be logged and MUST NOT
be triggered by federation traffic or third-party attestations. Eviction does
not revoke events already accepted.

If no source can provide a body's key material, an operator MAY allowlist a
specific event after independently checking it. The allowlist is local and MUST
NOT be controlled by federation traffic, room state, notaries, or peers. It may
waive only Unresolved or Failed signer checks. The event must still pass
content-hash, reference-hash, and room-version authorization checks; Invalid
events cannot be allowlisted. Implementations MUST log each override and mark it
as locally overridden, not Verified. This mechanism MUST be disabled for room
versions 1 and 2. For later room versions, the implementation must verify that
the event ID pins the redacted event and its content hash. The override trusts
that pinned content, not the event's claimed author. It does not travel to other
servers.

### Storage limits

Implementations MUST bound retained bodies. An evicted body may be fetched again
unless it is blocked.

1. **Per key ID:** retain at least 2 distinct bodies; 8 is RECOMMENDED. If over
   the configured cap, prefer, in order: a body in the current payload, direct
   provenance, corroborated body, earlier first-seen time, then lower digest in
   bytewise order. Discard and log the lowest-ranked body.
2. **Per origin:** keep no more than 50 active bodies in the current payload and
   3,000 retired bodies. Retired means absent from the current payload's
   `verify_keys`; inferred retirement affects storage only. Keep active bodies
   and rank retired bodies by corroboration, then effective retirement time
   descending, key ID in bytewise ascending order, and body digest in bytewise
   ascending order. For an explicitly retired body, use the greatest observed
   `expired_ts`; otherwise use the greatest `valid_until_ts` from a payload
   listing it as active. Log eviction of corroborated bodies.
3. **Global:** implementations MUST set a global ceiling; 200,000 bodies is
   RECOMMENDED. When full, evict the lowest-ranked retired body from the origin
   holding the most retained bodies (ties by server name in bytewise order). Do
   not evict active bodies solely to meet this limit. If no retired body can be
   evicted, reject the new candidate and log that the ceiling was reached.

A body is corroborated if an admitted origin-signed payload listed it in
`verify_keys`, or an operator marks it based on independently verified evidence.
A body seen only in `old_verify_keys` is uncorroborated. Notary evidence counts
only when it carries the unchanged origin-signed payload. Corroboration changes
eviction order, not verification eligibility.

### Security and compatibility

A key response's self-signature proves possession of a private key, not that the
key belongs to the named server. That authority comes from authenticated
federation transport or a configured notary. A compromised endpoint or trusted
notary can introduce a forged body. Retaining multiple bodies does not prevent
that attack; it prevents one observed body from silently replacing another.
Operators need to evict and block a poisoned body manually.

A holder of a retired private key may backdate events within its observed
`expired_ts`. The maximum rule means a later origin-signed payload can extend
that window. This is an explicit tradeoff; the current key holder or an attacker
controlling the origin's authority can already publish a new key ID.

The historical query field is optional and older notaries may ignore it.
Implementations that do not request history keep the legacy response shape. No
room-version change is required. Servers that already rotate to unique key IDs
should see no verification change. Servers that reused IDs remain
non-conformant, but peers retaining both bodies can verify events signed by
either.

An implementation may roll out retention before trial verification, but both
phases must ultimately follow this proposal: first retain and log all admitted
bodies, then try all eligible bodies and request history after verification
failures. This is deployment guidance, not a change to the requirements above.

### Dependencies and open questions

This proposal can be implemented on its own. Its only wire addition is the
optional `tk.nutra.msc4499.include_historical` query criterion. It does not
require other MSCs or a room-version change.

The proposal still needs one decision before finalization: whether key and event
signature verification accepts non-canonical unpadded base64. Implementations
differ, and different decoding rules can produce different results.

Conformance tests SHOULD vary payload arrival order, direct and notary sources,
restarts, backoff, and storage pressure. They SHOULD cover equality at
`valid_until_ts` and `expired_ts`, retries after new evidence arrives, and
multi-signer events where one signature fails while another signer is
unresolved.

## Future work

A future room version could derive key IDs from the public-key bytes rather than
let operators choose arbitrary labels. That would prevent accidental reuse of a
key ID for a different key, but would require a separate room-version change and
would not recover old key material already lost by every notary and peer.
