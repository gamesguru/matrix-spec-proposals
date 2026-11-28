# MSC4499: Server signing key caching and key ID collision handling

The specification does not say what a server should do when it sees two
different public key bodies published under the same key ID for one remote
server. Without explicit guidance, each implementation has picked its own rule:
keep the most recently observed body (last-wins), keep the first one
(first-wins), or keep several and try each.

Existing implementations disagree about which body wins when a new observation
conflicts with an existing one. Synapse's storage layer resolves such conflicts
by last-write-wins (an upsert keyed on `(server_name, key_id)`), while other
implementations retain the first body they saw. The protocol itself does not say
which is correct, and the two choices produce different event-verification
outcomes for the same signed event.

This ambiguity allows key collisions to cause room state divergence between
servers, and leaves historical events unverifiable when an origin reuses a key
ID and no notary retained the earlier body.

This MSC standardizes signing key caching requirements and defines how a
receiver handles more than one public key body for a single key ID. It requires
servers to **retain every authenticated body they observe** for a key ID and to
**try each one (trial verification)** when checking an event signature. It also
defines a local, operator-only **allowlist** for events whose signing body is
unavailable.

Earlier drafts required a strict 1:1 key-body binding and First Seen Wins. That
rule is withdrawn. It gave each receiver a local winner, not a shared protocol
fact, so peers that observed different bodies first split permanently. It also
added no security: anyone able to get a forged key response accepted can publish
the same key under a fresh key ID, which is already enough to forge events.
Per-ID rejection cannot stop that attacker, so this proposal chooses the rule
that converges (see Security considerations).

## Proposal

### Relationship to existing specification

This MSC strengthens the existing key caching guidance in the Matrix
specification (specifically the
[Server-Server API § Retrieving server keys](https://spec.matrix.org/v1.18/server-server-api/#retrieving-server-keys)
and the notary query endpoint). It upgrades the existing `SHOULD` caching
guidance to `MUST`, formalizes the `valid_until_ts` 7-day validity clamp as a
cache constraint, and replaces unspecified collision handling with multi-body
retention and trial verification.

### Scope

This MSC governs the caching and verification of _remote_ server signing keys
obtained through federation — `/_matrix/key/v2/server` responses and notary
(`/_matrix/key/v2/query`) responses used to verify PDUs signed by other servers.
It does not impose new requirements on rooms created with `m.federate: false`:
such rooms never exchange PDUs with other servers, so no peer ever needs to
fetch or cache a signing key on their account. A room whose `m.federate: false`
restriction is not honored (for example, its events leak to peers) is subject to
this MSC from that point onward like any other federated room.

### Key caching requirements

Servers MUST cache federated server signing keys procured from
`/_matrix/key/v2/server` responses and `/_matrix/key/v2/query` notary responses.
The following requirements apply to all signing algorithm types (`ed25519`, and
any potential future signing algorithms defined by later proposals).

<!-- Read marker. -->

**Cache refresh lifetime.** Servers MUST cache key responses and SHOULD
proactively refresh cached keys before their clamped `valid_until_ts` expiry
(restricted to _at most_ 7 days from fetch) to avoid verification failures
during key rotation windows.

**Refresh on identical body.** When a server re-fetches a key and receives the
exact same key body it already has, this is a normal refresh; the server MUST
simply update the cached `valid_until_ts` for that body.

**Recording `expired_ts`.** A re-fetch is also the ordinary way a key body moves
from `verify_keys` to `old_verify_keys` and carries an `expired_ts` for the
first time. Record that value against the body. If authenticated observations
carry different values for the same body, use their maximum; see
[Merging retirement timestamps](#merging-retirement-timestamps).

**Rely on cache.** Servers MUST rely on their cache. They MUST NOT fetch origin
keys for every inbound message or request if a valid key is already cached
locally. The one exception is failure-driven refresh, limited to one per remote
server per backoff interval, as specified under
[Key ID collisions and multiple bodies](#key-id-collisions-and-multiple-bodies).

**Negative caching and backoff.** Servers MUST cache fetch failures. A dead or
unreachable remote server can cause fetch storms if every inbound event or
reference triggers a fresh network request. Servers MUST implement exponential
backoff (e.g., starting at 1 minute, capping at 1 hour) per remote server for
failed key fetches. Inbound federation demand whose authentication _requires_ a
key fetch for a backoff-listed server SHOULD permit at most one immediate
(rate-limited) fetch attempt per remote server per backoff interval, where the
rate limit MUST NOT be looser than the current backoff interval itself (i.e.
this escape valve MUST NOT be used to reconstruct a fetch frequency above what
the backoff schedule already allows); all further demand arriving within that
interval MUST fail fast against the negative cache rather than triggering its
own probe. Without this per-interval limit, an attacker can relay junk
purportedly signed by a dead server's name to induce one outbound probe per
inbound request, defeating the backoff entirely.

<!-- synapse-derived: complement coverage currently exercises this behavior
against Synapse in TestMSC4499Key/FetchCoalescing -->

**Fetch coalescing.** When multiple local codepaths concurrently need key
material for the same remote server, implementations SHOULD coalesce them into a
single active fetch attempt for that server: at any given time, there SHOULD be
at most one in-flight outbound key-fetch HTTP transaction per remote
`server_name`, and all concurrent waiters for that same fetch SHOULD observe the
same terminal result (success, malformed response rejection, or transport/notary
failure) rather than each spawning its own retry sequence. Once that shared
attempt completes, any later fetch is governed normally by the resulting cache
state and backoff state; coalescing is only a duplicate-suppression rule for
overlapping local demand, not a bypass around the negative-cache policy above.

<!-- /synapse-derived -->

The coalescing key above is per target `server_name`, but that does not compose
cleanly with notary batching: a single `/_matrix/key/v2/query` transaction can
cover many target server names at once, so "one in-flight fetch per
`server_name`" and "one in-flight notary transaction" are different units when a
notary is involved. Implementations that coalesce MUST key on the pair (target
`server_name`, whether resolution is proceeding via direct fetch or via a
specific notary), so that a single outstanding notary batch transaction
satisfies the coalescing rule for every server name it covers, rather than being
bypassed by concurrent per-name coalescing keyed on direct fetch alone.

When a shared coalesced attempt fails, that failure MUST count as exactly one
increment toward the exponential backoff state for that remote server,
regardless of how many local waiters were coalesced onto it. Naively applying
the backoff increment once per waiter turns coalescing into a backoff bypass — N
waiters coalesced onto one failed fetch would otherwise advance the backoff
state as if N separate fetch attempts had failed.

If that fetch succeeds and the request authenticates, servers SHOULD clear the
backoff state.

This direct-over-notary retention priority complements earlier federation
transport and discovery work such as:

- [MSC1711: X.509 certificate verification for federation connections](https://github.com/matrix-org/matrix-spec-proposals/pull/1711)
- [MSC1708: `.well-known` support for server name resolution](https://github.com/matrix-org/matrix-spec-proposals/pull/1708)
- [MSC1831: SRV lookups after `.well-known`](https://github.com/matrix-org/matrix-spec-proposals/pull/1831)

Those proposals aim to make direct origin-domain verification over TLS more
robust and deployable. This MSC does not require them to merge, but it
intentionally gives a direct origin fetch more weight than a relayed notary
response when ranking bodies for retention (see
[Storage considerations](#storage-considerations)).

Implementations SHOULD allow the minimum backoff floor to be shortened or
otherwise overridden (e.g. via a test-only configuration hook) in test
configurations, so conformance tests do not need to sleep for a full minute in
order to observe backoff being enforced and later cleared.

**Cache persistence.** Retained key bodies, with their provenance,
`valid_until_ts` and `expired_ts`, MUST be persisted to durable storage (e.g., a
database) or an equivalent crash-recovery journal. Retry state and other
cache-management fields may be stored separately, but a server restart MUST NOT
discard retained bodies. A server that answers `/_matrix/key/v2/query` MUST also
persist at least one complete origin-signed payload carrying each retained body,
so it can serve that payload later; other servers SHOULD do the same.

**Active key ceiling.** A single server-key response MUST NOT contain more than
50 active keys in `verify_keys`. Such a payload MUST be rejected as malformed.
Large historical key sets belong in `old_verify_keys`.

**Retired key ceiling (per response).** A single server-key response MUST NOT
contain more than 3,000 entries in `old_verify_keys`. Such a payload MUST be
rejected as malformed. This mirrors the 3,000-entry storage ceiling defined
under [Storage considerations](#storage-considerations) so that a conformant
origin can always publish its full retainable retired-key set in one response,
and so that a receiving server can bound parsing and hashing cost before
allocating any database records, independent of the storage-layer eviction rule.

### Notary behavior

Notaries MUST serve complete key-response payloads that the origin itself
signed, unmodified apart from appending the notary's signature. They MUST NOT
combine entries from different responses, rewrite `verify_keys` or
`old_verify_keys`, or invent `expired_ts` values: these changes invalidate the
origin's signature. When a fetch yields a body that conflicts with one already
held, the notary retains both bodies and at least one complete origin-signed
payload carrying each, subject to the storage ceilings below.

**Ordinary queries.** For a request without the historical flag, a notary
returns at most one payload per requested key ID, choosing the one with the
greatest `valid_until_ts` (and fetching a fresh payload if required by
`minimum_valid_until_ts`). Entries for one server in an ordinary response MUST
NOT disagree about a key ID, because deployed requesters merge entries by key ID
and may select whichever body they process last.

`minimum_valid_until_ts` is a freshness request, not authority to rewrite or
extend a signed payload. If the notary cannot obtain a payload meeting the
requested value, it MAY return the best retained payload even though it falls
short, or omit that server's entry. It MUST NOT substitute another body merely
to satisfy the requested timestamp or change `valid_until_ts`. The requester
MUST check the returned value itself and MUST treat an omitted entry as missing
evidence, not as proof that the server has no keys.

**Historical queries.** A requester MAY ask for retained historical payloads by
adding the criterion `"tk.nutra.msc4499.include_historical": true` to a key ID's
criteria object in a `POST /_matrix/key/v2/query` request. A supporting notary
MUST return the ordinary payload and the historical payloads selected below.
Each is a separate `server_keys` entry; the notary MUST NOT merge them. For
every retained body for the requested key ID, the notary returns up to two
historical origin-signed payloads, omitting duplicate payloads: the payload with
the greatest `valid_until_ts` among those listing that body in `verify_keys`,
and the payload with the greatest `expired_ts` among those listing it in
`old_verify_keys`. The first carries the body's own signature, needed for
freshness in room versions 5 and later and for corroboration; the second carries
the widest retirement bound. The notary MUST also include the ordinary payload
first if it is not already among these selections; thus a body may have one
ordinary payload plus up to two historical payloads in the response. Order the
remaining payloads by descending `valid_until_ts`, then body digest in bytewise
ascending order. The requester MUST authenticate each entry independently and
treat it as a separate observation. A historical payload whose `valid_until_ts`
has passed can still provide evidence for an event timestamp covered by that
payload. Historical queries replay evidence the origin signed and add no trust
in the notary; they reduce but cannot eliminate allowlist cases. A notary that
does not implement this MSC ignores the unknown field and answers with the
legacy response. If an older notary explicitly rejects the field as unsupported,
the requester MAY retry that query once without the field; this fallback yields
no historical evidence and MUST NOT be mistaken for a successful historical
query.

If a notary rejects one upstream payload as malformed, it MUST still return HTTP
200 for the enclosing query and omit only that payload; other valid entries in
the batch MAY still be returned. An empty `server_keys` array or a missing
historical entry is a failed resolution, not an assertion that the origin has no
keys. Requesters MUST apply negative caching and backoff to that failure, but
MUST NOT treat it as a negative key binding.

### Provenance

A direct fetch authenticates the responding endpoint under federation transport
rules, while the origin signature authenticates the key payload. A notary
signature authenticates the notary's relay response. Neither source changes the
rule that every admitted body's signature can be tried for event verification.

Each retained body MUST record provenance: direct if it has ever appeared in a
payload fetched directly from the origin, otherwise notary. A notary-observed
body becomes direct when a direct fetch returns the same body. Provenance
affects only retention priority and MUST NOT affect whether a body may verify a
signature. Servers SHOULD attempt a direct fetch after learning a body via a
notary, without delaying the current verification path.

### Key ID collisions and multiple bodies

A key ID (`algorithm:key_id`) is an operator-chosen label, not a commitment to
one key body. An origin can publish different bodies under the same ID.
Receivers MUST retain each distinct authenticated body, subject to the storage
bounds, and MUST try every eligible body when verifying an event signature.

**Body identity.** A retained body is identified by
`(server_name, algorithm, key_id, decoded_public_key_bytes)`. Bodies MUST be
compared after decoding, not by their base64 spelling or JSON formatting. The
SHA-256 digest of the decoded bytes is used for indexing, logging, and
administrative eviction. Whether non-canonical base64 is accepted remains an
open question; if accepted, values that decode to the same bytes are one body.

**Admitted payloads.** A payload's keys may be retained only after it is
authenticated. It MUST be rejected if malformed, if its `server_name` is not the
requested server, or if it exceeds the key-count or key-ID-length limits.
Duplicate JSON object member names MUST be rejected from the raw response bytes,
before ordinary parsing. For every entry in `verify_keys`, the payload MUST
carry a valid signature by the origin under that key ID, verifiable against that
entry's body. This proves that the publisher held each active private key.
Entries in `old_verify_keys` are admitted on the authority of the origin-signed
payload; they cannot self-sign after key loss. For direct fetches, the transport
endpoint MUST be validated for the requested server name. For notary responses,
the notary signature MUST also validate and the origin-signed payload MUST be
preserved. Transport authenticates the endpoint; signatures authenticate the
payload. Neither alone substitutes for the other.

A body blocked by an operator MUST NOT be admitted from a later payload.

**Retain and try every body.** When an admitted payload presents a body B for a
key ID already associated with body A, the receiver MUST retain both unless a
storage ceiling requires eviction (see Storage considerations). It MUST NOT
replace one with the other due to observation order, source, or response order.
The receiver MUST merge each body's validity metadata across admitted payloads:
`valid_until_ts` is the greatest clamped value from payloads listing the body in
`verify_keys`; `expired_ts` is the greatest value from payloads listing it in
`old_verify_keys` (see
[Merging retirement timestamps](#merging-retirement-timestamps)).

For an event signature by a server under a key ID, the receiver MUST try every
retained body for that server and ID that is active at the event's
`origin_server_ts`. If any candidate verifies, the signature verifies. Candidate
iteration order MUST NOT affect the result. Implementations SHOULD try a body in
the current payload first for efficiency, then stop at the first valid
signature. A collision SHOULD be logged with the server name, key ID, and both
body digests. When a body outside the current payload verifies an event, the
receiver SHOULD log the event ID, room ID, and verifying body digest.

<!-- synapse-derived: complement coverage exercises ordinary event verification
in TestMSC4499Key/TrialVerificationEventPath -->

<!-- /synapse-derived -->

**Current payload.** For each origin, the current payload is the admitted
payload with the greatest clamped `valid_until_ts`; ties are broken by
preferring direct provenance, then by the lowest digest of the payload's
canonical JSON with signatures and unsigned removed. The current payload is used
only for retention priority, efficiency, and logging. It is not a verification
input. Bodies in its `verify_keys` are currently active. Bodies absent from that
map are retired for retention purposes, explicitly if an admitted payload lists
them in `old_verify_keys` and otherwise by inference. Inferred retirement never
bounds signature verification and MUST NOT be treated as evidence of when the
body stopped being used or whether it was compromised. In particular, a newer
payload that omits a previously observed body does not establish an `expired_ts`
for it. Receivers and notaries MAY eventually evict omitted bodies under the
bounded-retention rules, but doing so can remove the only retained copy of the
origin-signed payload and make historical events signed by that body
unverifiable to peers that did not already retain it.

**Failure-driven refresh.** If an event signature fails against all retained
bodies, or none is active at its timestamp, the origin may have published a body
not yet observed. The receiver SHOULD try a direct fetch and then a notary
historical query for that key ID. These attempts MUST obey the existing negative
cache, backoff, and coalescing rules: at most one failure-driven refresh per
server per backoff interval, however many events trigger it. This adds no more
fetch demand than an unknown key ID already causes. When a refresh admits a new
body, the receiver MUST re-evaluate held events that failed or were unresolved
under that key ID.

**Request authentication.** An `X-Matrix` request names one key ID. To
authenticate it, the receiver MUST try bodies for that `(origin, key_id)` listed
in `verify_keys` by at least one admitted payload whose clamped `valid_until_ts`
is at or after the receiver's current time. Bodies known only from
`old_verify_keys`, and bodies whose every active listing has expired, MUST NOT
authenticate requests. If no candidate verifies, fetch keys as for an unknown
key under the same backoff rules. Request authentication does not use event
timestamps or `expired_ts`.

**Single-payload collisions.** A single origin-signed payload MUST NOT list
different bodies under the same key ID, including across `verify_keys` and
`old_verify_keys`; that payload is malformed. In a notary response, reject only
the malformed entry and process other entries normally. Different `server_keys`
entries may carry different bodies for one key ID when they are separate
origin-signed payloads returned for a historical query. The same decoded body
may appear in both `verify_keys` and `old_verify_keys`; the `old_verify_keys`
`expired_ts` applies and the active entry does not extend its retirement bound.

<!-- synapse-derived: complement coverage currently exercises this behavior
against Synapse in TestMSC4499Key/IdenticalCrossMapIsLegal -->

<!-- /synapse-derived -->

**Local impact.** An origin that reuses an ID no longer splits peers that have
observed different bodies: each verifies events signed by any retained body. A
peer that lacks the signing body remains Unresolved or Failed, not permanently
rejected, and refreshes or queries notaries for additional evidence. The
operator allowlist is the last resort when no source can provide the body.

### Response authentication

A payload is **admitted**, and its bodies become verification candidates, only
if all of the following hold:

1. It is well-formed: within the active-key and retired-key ceilings, free of
   single-payload collisions, and with no key ID longer than 255 UTF-8 bytes.
   Duplicate JSON object member names, at any depth, MUST be detected on the raw
   received bytes before ordinary parsing, since RFC 8259 leaves their handling
   to the parser and common parsers silently keep one.
2. Its `server_name` is the server whose keys were requested.
3. It has at least one `verify_keys` entry, and for every key ID in
   `verify_keys` it carries a valid signature by `server_name` under that key
   ID, verified against the body that entry lists. This proves the publisher
   held each active private key. Bodies in `old_verify_keys` carry no such proof
   and are admitted on the authority of the payload.
4. It arrived through an authenticated channel: a direct fetch over federation
   transport authenticated for `server_name` under the name-resolution rules, or
   an entry in a `/_matrix/key/v2/query` response from a configured notary,
   carrying a valid notary signature and the unchanged origin-signed payload.
5. Bodies the operator has blocked for that origin are dropped from the admitted
   payload; its other bodies are admitted normally.

Transport authenticates the endpoint and signatures authenticate the payload;
neither substitutes for the other.

<!-- synapse-derived: complement coverage exercises raw duplicate JSON key
rejection in TestMSC4499Key/DuplicateJSONKeyRejection -->

<!-- /synapse-derived -->

<!-- synapse-derived: complement coverage exercises the state-response case in
TestMSC4499Key/AlternateBodyStateEvent -->

A peer relaying an event or state response, or supplying a bare key, does not
add key evidence, however that event or response is otherwise authenticated.

<!-- /synapse-derived -->

### Key rotation procedure

<!-- synapse-derived: complement coverage currently exercises this behavior
against Synapse in TestMSC4499Key/Rotation -->

When a server rotates its signing key, the administrator MUST:

1. **Generate a new key with a new, unique key ID.** For example, rotating from
   `ed25519:1` to `ed25519:2`, or from `ed25519:1` to `ed25519:a7B_93k`.
2. **Retire the old key.** The old key MUST appear in the `old_verify_keys`
   section of the `/_matrix/key/v2/server` response with an appropriate
   `expired_ts` timestamp.
3. **Publish the new key.** The new key appears in `verify_keys` with the new
   key ID.

<!-- /synapse-derived -->

The point of these examples is uniqueness against every previously used ID for
that server, not any particular ID format.

Reusing a key ID with a different key body is a **protocol violation**. This
most commonly occurs when an administrator wipes a server's database,
regenerates signing keys, but leaves the server configuration set to the same
key ID (e.g., the default `ed25519:auto`). This is not a hypothetical: Synapse
defaulted every new installation to the literal key ID `auto` until a 2016 fix
introduced a randomized suffix, and any deployment whose signing key file was
generated before then, or was later restored from a backup or template predating
the fix, still carries it today — a real, non-trivial population of servers in
current federation, not merely an illustrative example.

If this happens, administrators must rotate to a fresh key ID immediately. They
should further take efforts to correct membership or state drifts that occurred
during the period when an invalid, duplicated key was used to sign PDUs. This
MSC makes the resulting historical events verifiable for peers that observed the
old body; it does not make the reuse itself conformant.

### Admin startup guardrails

Homeserver implementations SHOULD detect key ID reuse at startup. If the
server's configured signing key has a different key body than what was
previously persisted for that key ID, the server MUST refuse to start and emit a
clear error message instructing the administrator to either restore the original
key or assign a new key ID. This prevents the misconfiguration from propagating
to the federation in the first place. Implementations MAY also check configured
notaries for pre-existing keys under that ID at startup.

Because local startup guardrails cannot detect collisions if the server's
database has been entirely wiped (the most common cause of key ID reuse),
homeserver implementations SHOULD ensure that default key ID generation
incorporates a collision-resistant random component or a persisted uniqueness
mechanism alongside any timestamp (e.g., `ed25519:a7B_93k` rather than the
default `ed25519:auto` or `ed25519:1`). A timestamp alone is deterministic, not
probabilistic, and that is exactly the problem: it fails in a specific,
reproducible way rather than merely with low probability. A machine whose
persisted state was wiped typically also has its clock reset (e.g., to the
epoch, or to whatever a fresh install or restored snapshot sets it to), so key
regeneration after state loss is precisely the scenario most likely to reproduce
the same timestamp-derived key ID it used before. A random component protects
here because it does not depend on state that state loss also erases; a
structurally guaranteed fresh key ID requires persisted uniqueness state, or
randomness of sufficient width, in addition to any time component. This protects
against an administrator regenerating keys after a total state loss, and against
a new server owner unwittingly re-registering under a domain which formerly ran
a Conduit server.

This is the most effective mitigation because it eliminates the root cause: it
all but certainly stops the bad key from ever being published and sidesteps the
federation-wide collision handling entirely.

### Recovery from key loss

If a remote server has irrecoverably lost its private signing key (e.g.,
unrecoverable database failure without backup):

1. **The administrator MUST generate a new key with a new key ID.**
2. **If the public key material is still known** (e.g., from backups, logs, or
   cached by peers), the lost key SHOULD be published in `old_verify_keys` with
   `expired_ts` set to the approximate time of loss. Peers that never
   independently observed this key as active will treat the entry as
   **uncorroborated** (see [Storage considerations](#storage-considerations)):
   it is still retained for historical PDU verification, but sits below
   corroborated bodies in the eviction order. It is corroborated only if an
   admitted payload listed this exact body in `verify_keys` (and therefore
   carried its signature), or an operator marks it based on independently
   verified evidence. A historical payload from a notary counts because it
   replays an origin-signed payload; a notary's unsupported assertion does not.
   <!-- synapse-derived: complement coverage currently exercises this
   behavior against Synapse in
   TestMSC4499Key/LostKeyPublicationHistoricalVerification/
   FullyLostKeyRemainsUnverifiableToColdPeers -->
   <!-- /synapse-derived -->
3. **If the public key material is completely lost**, the administrator must
   accept that historical events signed by the lost key may fail verification on
   servers that never cached it. By design there is no protocol-level recovery
   for this scenario.

This MSC does not provide an automated recovery mechanism for a body no peer or
notary retained. A collision is not itself fatal: retained bodies keep working,
and historical queries recover any body a notary kept. If no source can provide
the signing body, an operator MAY allowlist that specific event after
independently checking its content; see
[Operator allowlist for unverifiable events](#operator-allowlist-for-unverifiable-events).

**Manual eviction.** A body admitted under TOFU can be poisoned, and a retained
poisoned body can verify forged events attributed to the origin. To allow
recovery, homeserver implementations MUST provide an administrative mechanism
(e.g., an admin API or CLI interface) to evict a specific retained key body
(identified by `server_name`, key ID and body digest). Implementations SHOULD
also let the operator block that digest for the origin, so the next fetch cannot
reintroduce it. Eviction does not revoke events already accepted.

Manual eviction MUST be logged loudly by the homeserver, including the server
name and the fingerprints of the evicted body. It is an intentionally manual,
operator-gated ability. It must not be automated or triggered via
inbound/outbound federation traffic; room ACLs and other federation-visible
mechanisms MUST NOT be able to force eviction. This includes any third-party
forensic or attestation evidence about a key body, however cryptographically
strong. Such evidence may inform the human operator who decides whether to
invoke this manual mechanism; it must never invoke it by itself.

### Convergence guarantees and non-goals

This MSC governs evidence retention and verification, not key authority. Policy
server signatures are checked separately under room policy rules and do not
affect the outcomes below.

For a fixed event and a fixed set of admitted, retained payloads (each recorded
with the clamped `valid_until_ts` it was admitted with), the signature outcome
MUST be independent of payload arrival order, whether evidence arrived directly
or through a notary, and process restarts. Retained bodies form a set: receivers
try every eligible body, and `valid_until_ts` and `expired_ts` merge by maximum.
Provenance and the current payload affect retention and efficiency, never
whether a signature is valid.

Gaining an additional body can move an event from Unresolved or Failed to
Verified, never from Verified to Failed. Invalid depends only on the event and
never changes. The initial observation of an `expired_ts` is the limited
exception: before retirement is known, an unretired body can verify without that
upper bound; the first authenticated retirement claim may exclude events
timestamped after the retirement. This reflects the origin's own statement that
it stopped using the key. Once accepted, an event is not revoked because
retirement evidence later arrives. Events still held as Unresolved or Failed
MUST be re-evaluated when new evidence arrives.

The guarantee is conditional on retained evidence. A receiver that never
obtained a body, or later evicted it under a resource ceiling, may be unable to
verify the same event as another receiver. This is missing evidence, not a
different verification policy.

**Deferred verification.** Neither Unresolved (missing usable evidence) nor
Failed (no currently held candidate verifies) is proof of forgery. A server MUST
NOT permanently reject an event, or reject dependent events, solely for either
outcome. An Unresolved or Failed event that is retained MUST be scheduled for
re-evaluation when evidence arrives. A server MAY drop a Failed event, but MUST
re-verify it in full if presented again. Neither outcome participates in room
state or grants authority until the event is Verified. Retry queues MAY be
bounded; discarding an event is a local convergence limitation, not a verdict.
This is distinct from soft failure, which is an authorization decision against
current room state.

**Events named by state but not accepted.** A state set, state response, or auth
chain may name an event that this server has not accepted because its signature
is Unresolved or Failed. State resolution or backfill MUST NOT fail solely
because that event is absent from the local event store. Treat it as
unavailable, as an event not yet fetched, and SHOULD log the condition. This
does not apply to an event the receiver accepted whose own auth data is missing
or inconsistent; that is local corruption and SHOULD be reported as an error.

**Testing.** Tests SHOULD vary payload arrival order, direct/notary source,
temporary outages, restarts, and retention pressure. For collisions they SHOULD
verify every retained body, check that an unseen signing body yields Unresolved
or Failed and later becomes Verified when fetched, and show that conflicting
`expired_ts` values merge to the same maximum in every order. Notary tests
SHOULD check that ordinary queries return one body per key ID and historical
queries return up to two origin-signed payloads per distinct retained body.
Boundary tests SHOULD cover equality at `valid_until_ts` and `expired_ts` and
signatures with several required signers, including that a bad signature
alongside a signer with no candidates is Unresolved, not Failed or Invalid.

### Historical event verification

Retained key bodies, including those published in `old_verify_keys`, MUST be
kept for historical PDU verification. A required signature is the value at
`event.signatures[signer]["algorithm:key_id"]` for that signer and key ID. An
event signed by `algorithm:key_id` at time `T` (the event's `origin_server_ts`)
is valid if **any** retained body for that signer and key ID satisfies both: (1)
it was active at `T`, and (2) the event signature cryptographically validates
against it.

A body is active at `T` as follows:

- **Retired body** (it has an `expired_ts`): the body is active for event time
  `T` if and only if `T <= expired_ts`. It may verify a historical event after
  the present day has passed `expired_ts`; the bound is against the event's
  timestamp, not the time the receiver performs verification. `valid_until_ts`
  MUST NOT be used as a retirement bound. Despite its name, `expired_ts` is
  inclusive for compatibility with Synapse and Continuwuity: a body is unusable
  only when `T > expired_ts`. This aligns the expiry equality convention, not
  every cache policy: Continuwuity also requires its key response's
  `valid_until_ts` to cover `T`, while this proposal does not impose that extra
  bound on retired bodies.
- **Unretired body, room version 5 or later**: an online verifier MUST hold an
  admitted payload that lists _this body_ in `verify_keys` with
  `valid_until_ts >= T`. A payload covering `T` for a different body under the
  same key ID does not count. If none covers `T`, the verifier MUST refresh,
  directly or via a notary, before treating the signature as verified, and the
  signer is Unresolved if no covering payload can be obtained.
- **Unretired body, room versions 1–4**: `valid_until_ts` MUST NOT be used as a
  cutoff.

A future room version that changes these signing rules governs itself.

`valid_until_ts` is a cache-refresh deadline. It is not evidence that the body
stopped signing at that time. The 7-day cache validity clamp limits cache
freshness; it does not, by itself, establish a body's signing lifetime. A body
without `expired_ts` has no recorded retirement bound; the freshness requirement
above still applies to online verification in room versions 5 and later.

**Non-normative note:** A tool that verifies a historical archive offline, such
as a database migration, cannot refresh key responses. For an unretired body in
a room version that uses `valid_until_ts`, when the cached response does not
cover `T`, it SHOULD still check the signature against the retained body and
record a successful result as `verified_without_fresh_validity_response`. That
result does not corroborate the key and is not a full protocol verification. A
body with an `expired_ts` is instead bounded by that observed retirement
timestamp: a successful signature at or before `expired_ts` is normal
verification and MAY corroborate the key.

If the signature fails in this offline stale-cache situation, it is not by
itself proof of forgery; the tool SHOULD record the event as unverified rather
than rejecting it solely on that basis. This window covers an unretired body
with `valid_until_ts < T` and a retired body with
`valid_until_ts < T <= expired_ts`. A successful signature from a retired body
with `T <= expired_ts` is normal verification and may corroborate; only the
failure outcome is softened. For a retired body with `T <= valid_until_ts`, the
normal in-window failure rules apply. This offline exception does not apply to
room versions 1–4, which do not use `valid_until_ts` as a cutoff, or to a body
after its `expired_ts`, which is unusable.

**Boundary conventions.** All of `origin_server_ts`, `valid_until_ts` and
`expired_ts` are compared as integer milliseconds. A response covers `T` when
`valid_until_ts >= T`, so equality is fresh, not stale. A retired body is usable
for `T <= expired_ts`, so equality at `expired_ts` is usable. Implementations
MUST apply these inclusive boundaries exactly, without rounding or a grace
period. For a retired body, the boundary conformance vectors are:

<!-- markdownlint-disable MD013 -->

| Event timestamp                             | Expected result for an otherwise valid signature                              |
| ------------------------------------------- | ----------------------------------------------------------------------------- |
| `T < valid_until_ts` and `T <= expired_ts`  | Verified                                                                      |
| `T == valid_until_ts` and `T <= expired_ts` | Verified; equality is fresh                                                   |
| `valid_until_ts < T <= expired_ts`          | Verified; offline stale-cache failure handling applies if the signature fails |
| `T == expired_ts`                           | Verified; equality is usable                                                  |
| `T > expired_ts`                            | Body unusable, regardless of `valid_until_ts`                                 |

<!-- markdownlint-enable MD013 -->

Compatibility note: Synapse and current Continuwuity treat `T == expired_ts` as
usable. Tuwunel at the time of writing does not apply `expired_ts` to event
verification at all; that is a laxness bug, not the convention, and it SHOULD
enforce the inclusive bound.

**Verification outcomes.** An event has exactly one of four signature outcomes.
For each signer required by the room version (including the origin, the event-ID
domain in room versions 1 and 2, and any restricted-join authorizer), call
retained bodies active at `T` the signer's candidates. Evaluate in this order:

1. **Invalid:** the event's signature material is malformed or a required signer
   has no signature. This depends only on the event, so key evidence cannot
   change it.
2. **Verified:** every required signer has a candidate that validates its
   signature, with a payload covering `T` where required.
3. **Unresolved:** at least one required signer has no candidates or needs
   freshness evidence that cannot be fetched. Even if another required signature
   fails, the event is Unresolved because missing evidence may still validate
   it.
4. **Failed:** every required signer has candidates, but at least one required
   signature fails against every candidate for that signer.

`Failed` is relative to the evidence currently held, not a final rejection. It
MUST be rechecked if new key evidence arrives and MUST NOT permanently reject
dependent events. A malformed fetched key payload is missing evidence, not a
malformed event, and yields Unresolved unless other evidence verifies the event.
Signature evaluation and corroboration MUST NOT depend on candidate iteration
order. Corroboration is tracked per signer body, not per event. The treatment of
non-canonical base64 remains an open question because it can change verdicts.

`expired_ts` is not required to be less than or equal to the `valid_until_ts` in
the same response. These timestamps have independent meanings, and a response
MUST NOT be rejected solely because `expired_ts` is later.

<!-- synapse-derived: complement coverage keeps the outer `X-Matrix` request on
a currently valid key while separately exercising historical PDU verification
on old/expired keys in testMSC4499KeyHistoricalEventVerification and
testMSC4499KeyLostKeyPublicationHistoricalVerification -->

<!-- /synapse-derived -->

`expired_ts` is part of the origin-signed key response. Implementations MUST use
the published integer value as the body's retirement bound and MUST NOT reject
or reclassify it based on local-clock plausibility: two servers near a
clock-skew boundary could otherwise disagree about the same signed response. A
local implementation MAY log an implausible value, but MUST still apply the
signed value. Structural problems (a missing or non-integer field, or a
malformed response) follow the ordinary malformed-response rules; an integer
that is merely surprising is not malformed.

#### Merging retirement timestamps

A body first observed in `verify_keys` has no retirement bound. When later
published in `old_verify_keys`, the receiver records its `expired_ts`. If later
authenticated responses publish a different value for the same body, the
receiver MUST retain the greatest value observed. This is independent of
response order and makes receivers that observe the same signed responses
converge on the same bound. A receiver SHOULD log a changed bound. Once a body
has an observed `expired_ts`, later publication in `verify_keys` MUST NOT clear
that retirement bound or make the body usable after it; reuse requires a new key
ID.

The maximum rule is intentionally lenient. A larger later value can make an
event that previously failed the retirement-time check eligible for
verification. A held Failed or Unresolved event MUST be re-evaluated after new
authenticated retirement evidence arrives. The signature must still validate
against the body and all room-version requirements still apply; a larger bound
alone cannot make a bad signature valid. An already accepted event is not
revoked or reprocessed merely because retirement evidence arrives later.

`expired_ts` is an origin-signed claim, not a local-clock estimate.
Implementations MUST apply the signed integer value even if it appears unusual
relative to local time or `valid_until_ts`; they MAY log surprising values.
These timestamps have different meanings and MUST NOT be compared to reject a
response. There is no early-revocation mechanism in this rule: a smaller later
value does not shorten the bound. Responding to a compromised retired body
requires out-of-band operator action, such as evicting that body. This is the
explicit security tradeoff for order-independent convergence.

**Per-receiver divergence.** Because the retained set is local, a peer that
never observed a body that signed an event reaches `Unresolved` or `Failed`
while a peer that did reaches `Verified`. This is missing evidence, not a policy
disagreement. Historical queries close this gap when a notary retained the
payload; the operator allowlist addresses cases where no source can provide it.
If every notary and peer that retained the origin-signed payload later evicts
it, a historical query cannot recover the key. This MSC does not define a
separate origin-controlled retention signal or treat omission from a current
payload as proof that an old key is safe to discard; such a mechanism would
require its own rules for authenticated updates, replay protection, and
compromise recovery.

### Operator allowlist for unverifiable events

A receiver can be left holding an event whose signing body no source will ever
produce. Trial verification cannot manufacture the body, and rejecting the event
silently leaves the room's state incomplete. This MSC therefore permits a local,
operator-controlled override:

- The receiver MAY accept an event with `Unresolved` or `Failed` signature
  outcome only if its `event_id` appears in a local configuration list. The list
  MUST NOT be settable by federation traffic, room state, notaries, or any peer.
  This is an override, not signature verification.
- Acceptance waives the signature checks of the required signers whose outcome
  is Unresolved or Failed, and only those. Required signers that verify are
  unaffected, and the event MUST still pass content hash, reference hash, and
  room-version authorization checks. If the content hash does not match, the
  event MUST be rejected, not redacted. An `Invalid` event cannot be
  allowlisted.
- The receiver MUST log acceptance at warning level, including the event ID, the
  room ID and each signer and key ID whose check was waived.
- The mechanism MUST be disabled for room versions 1 and 2, whose event IDs do
  not pin event contents. For later room versions, the event ID pins the
  redacted event including its content hash; the implementation MUST verify that
  relationship so relabelled or altered contents cannot inherit the override.
- Allowlisted events MUST be recorded as locally overridden, not Verified, so
  the override stays visible and can be revoked locally. Listing an event trusts
  its pinned content, not its claimed author. Peers that receive the event apply
  their own verification rules; the override does not travel.

This is deliberately narrower than accepting any event with an unresolvable
signature: it is per-event, per-deployment, and requires a human action.

## Potential issues

- **Unverifiable events remain possible.** A peer that never observed the body
  that signed an event cannot verify it, and no amount of local retention
  changes that. This is a real limitation, inherited from out-of-band key
  resolution. The operator allowlist is a local containment measure, not a
  convergence mechanism.

- **A poisoned body stays usable until evicted.** An attacker who can get a
  forged payload admitted through a hijacked origin endpoint or a compromised
  notary can introduce a body that verifies forged events until an operator
  evicts and blocks it. This is not a new capability: the attacker can publish
  the key under a fresh ID today, and First Seen Wins does not stop that. The
  change here is that the poisoned body cannot lock the legitimate body out.
  Stronger origin authority requires separate work, such as a Global Settings
  Lock or content-addressed key IDs.

- **CPU cost is proportional to retained bodies.** Trial verification tries at
  most the per-key-ID cap below, stopping at the first success. The cap, not the
  number of observations ever made, bounds the work per signature.

- **Bounded storage.** Retaining bodies indefinitely would let a hostile origin
  grow the store without limit. The ceilings under
  [Storage considerations](#storage-considerations) bound it per key ID, per
  origin and globally, with deterministic eviction.

- **No automated recovery for a lost body.** Unlike some protocols that provide
  key-reset ceremonies or trusted-third-party recovery, Matrix provides no
  automated mechanism, since it conflicts with the zero-trust federation model.

## Alternatives

- **Strict First Seen Wins (the earlier draft of this MSC).** Explicitly
  withdrawn. It gives every receiver a deterministic single winner, but the
  winner is a local observation, not a protocol fact: peers that cached the
  original miss events signed by the replacement body, and there is no recovery
  unless an operator intervenes. It also rejects the replacement body even when
  it is the one an origin is actually using now. Retaining and trying both
  bodies keeps the historical events and the current traffic verifiable.

- **A preferred binding (an intermediate draft).** Withdrawn. It selected one
  cached body for serving and required special notary-to-direct promotion. A
  server does not serve remote keys through its own key endpoint, and notaries
  can return multiple origin-signed payloads when asked. No verification rule
  needs one chosen body; direct provenance now affects retention priority only.

- **First-observed `expired_ts`.** Withdrawn in favour of the maximum because it
  made outcomes depend on observation order without adding security.

- **Last-write-wins.** Rejected for the mirror-image reason: replacing the
  previous body makes events signed under it permanently unverifiable, and the
  choice depends on observation order, so different peers disagree.

- **Key ID collision resolution via notary consensus.** Peers could query
  multiple notary servers and accept the body attested by a majority. This
  introduces a trusted-third-party assumption that Matrix's federation model
  explicitly avoids. Notary servers may themselves have stale caches,
  complicating efforts at gossip or consensus.

- **Pure Trust-On-First-Use (MSC3834).** Keep the existing TOFU model and accept
  first-contact poisoning as an explicit trade-off. This is simpler than adding
  retention layers, but it leaves the first observed binding unprotected against
  DNS or routing attacks and says nothing about events signed by a later body.

- **Scoped signing keys (MSC4100).** This is a narrower protocol-hardening
  measure than the caching rules in this MSC, but it is still a relevant prior
  art because it constrains which keys can be used for which federation
  purposes.

- **Bind federation more tightly to WebPKI-validated origin domains.** This is
  directionally attractive, and has prior art in
  [MSC1711](https://github.com/matrix-org/matrix-spec-proposals/pull/1711),
  [MSC1708](https://github.com/matrix-org/matrix-spec-proposals/pull/1708),
  [MSC1831](https://github.com/matrix-org/matrix-spec-proposals/pull/1831), and
  [MSC4045](https://github.com/matrix-org/matrix-spec-proposals/pull/4045).
  However, this MSC is intentionally narrower: it standardizes cache semantics
  and collision handling for the protocol as deployed today, without making
  X.509 trust or room-version-gated server-name restrictions a precondition for
  safer key handling.

## Security considerations

- **Transport authority and TOFU.** A key response's self-signature proves
  possession of the listed private key; it does not prove that the key belongs
  to the named server. Authority over the server name comes from the
  authenticated federation transport or the configured notary's signature on its
  response. An attacker able to satisfy either trust path can therefore
  introduce a forged body. First Seen Wins does not stop this attacker: it can
  publish the same key under a fresh key ID, which is enough to forge events.
  Retaining and trying every authenticated body adds no new attacker capability
  against that threat, and avoids splitting peers over a reused ID. A poisoned
  body remains usable until manually evicted and blocked.

- **Notary flooding.** A malicious notary could supply many bodies under one key
  ID and try to evict a legitimate body. Retention ranks direct observations
  above notary-only observations, so a notary body cannot evict a direct body.
  All caps below remain necessary.

- **Retired-key compromise.** A holder of a retired private key can backdate
  events to timestamps within the body's retirement bound. The maximum
  `expired_ts` rule can widen that bound when a later origin-signed payload says
  so. This does not grant a holder of only the retired private key the ability
  to change the bound: key payloads must be admitted and signed by every active
  key listed in `verify_keys`. An attacker controlling transport, a trusted
  notary, or the origin's current signing key can already publish a fresh key ID
  and sign events, so per-key-ID collision policy does not mitigate that
  authority compromise.

- **Request authentication is separate.** Retired bodies are usable only for
  historical event signatures whose timestamps fall within the body's window.
  `X-Matrix` request authentication uses currently valid active-key payloads and
  never uses `expired_ts` or retired-only bodies.

- **Bounded work and storage.** Trial verification is bounded by the per-key-ID
  cap and stops at a valid signature. Per-key, per-origin, and global bounds
  limit retained material. Reaching a cap can make an event Unresolved or Failed
  until its body is fetched again; it never revokes an event already accepted.

- **Eviction is operator-controlled.** Removing a body can restore trust after
  compromise, but a later fetch could reintroduce it. Implementations SHOULD
  support blocking a specific digest as well as evicting it. Federation traffic
  or third-party attestations MUST NOT trigger either operation automatically.

### Storage considerations

Implementations MUST bound retained key material. Apply these limits whenever an
authenticated payload is admitted. A body that is evicted is no longer available
for verification; it may be fetched again unless locally blocked.

1. **Per key ID.** Retain every distinct body for a (`server_name`, `key_id`) up
   to a fixed cap of at least 2, RECOMMENDED 8. If the cap is exceeded, rank
   bodies in this order: body in the current payload first; direct provenance
   before notary-only provenance; corroborated before uncorroborated; earlier
   local first-seen before later; digest in bytewise ascending order. Discard
   the lowest-ranked body and log the server name, key ID, and digest. A
   notary-only body therefore cannot evict a directly observed body.

2. **Per origin.** Keep at most 50 active bodies from the current payload and
   3,000 retired bodies per server name. Retired means absent from the current
   payload's `verify_keys`, whether explicitly listed in `old_verify_keys` or
   inferred from older observations. Inferred retirement is for storage ranking
   only and never limits signature validity. Keep all currently active bodies;
   select retired bodies in this order: corroborated before uncorroborated,
   effective retirement timestamp descending, `algorithm:key_id` bytewise
   ascending, then body digest ascending. For an explicit retirement, the
   effective timestamp is the merged `expired_ts`. Otherwise it is the greatest
   `valid_until_ts` of an admitted payload that listed the body. When a new body
   arrives at the cap, recompute over retained bodies and the new candidate;
   retain the highest-ranked 3,000. Log any eviction of a corroborated body.

3. **Global.** Implementations MUST bound retained bodies across all origins at
   a fixed ceiling, RECOMMENDED 200,000. When full, evict a retired body from
   the origin holding the most retained bodies (ties by server name, bytewise),
   choosing that origin's lowest-ranked retired body under rule 2. Never evict
   an active body solely to meet this ceiling. If no retired body can be
   evicted, discard the newly admitted candidate and log it. Log reaching the
   ceiling.

Corroboration is per body, not per key ID. A body is corroborated if it appears
in `verify_keys` in an admitted payload, which requires a signature made by that
body, or if an operator marks it corroborated based on independently verified
historical evidence. A body seen only in `old_verify_keys` is uncorroborated.
Corroboration affects eviction order only; uncorroborated bodies are still
retained and tried while capacity permits. A notary returning a historical
payload replays origin-signed evidence and can corroborate that exact body; a
notary's unsupported assertion about retirement cannot.

Resource limits can cause different servers to retain different bodies. The
convergence guarantee is therefore conditional on retaining the same evidence.
Eviction never changes an already accepted event's recorded status.

### Other considerations

- **Eviction loses verification material but cannot revoke an accepted event.**
  Historical events that need an evicted body become Unresolved or Failed until
  a historical query restores it. Eviction never changes an event already
  accepted.

- **A retained poisoned body is evictable, not permanent.** Operators can evict
  and block a specific body by digest; both actions are logged.

## Implementation and rollout notes

Because retaining multiple bodies and verifying against each changes
verification behavior, implementations SHOULD ship in two phases:

1. **Retention phase:** store every admitted body with provenance and merged
   timestamps, and log collisions, but continue existing verification behavior.
2. **Trial phase:** verify against every retained body and begin historical
   notary queries after signature failures.

A configuration flag (e.g., `tk.nutra.msc4499_trial_verification`) can gate the
second phase. Notaries can answer historical queries as soon as they retain the
required payloads. The operator allowlist should be available from the start for
bodies no source retained. This is rollout guidance only; the normative rules
above are unchanged by it.

## Unstable prefix

The only new protocol identifier is the optional
`tk.nutra.msc4499.include_historical` field in `/_matrix/key/v2/query` criteria.
Until this MSC is accepted, send it as `tk.nutra.msc4499.include_historical`;
once stable, it becomes `include_historical`. Other behavior changes are
receiver requirements.

## Dependencies

- This MSC is intentionally deployable on its own. Apart from one optional,
  ignorable query field, it requires no room-version change or acceptance of
  other MSCs.

- This MSC complements
  [MSC4029: Fixing `X-Matrix` request authentication](https://github.com/matrix-org/matrix-spec-proposals/pull/4029),
  which clarifies current practice around direct key retrieval for federation
  request verification, and
  [MSC3383: Include destination in `X-Matrix` Auth Header](https://github.com/matrix-org/matrix-spec-proposals/pull/3383),
  which makes the intended destination server name explicit during federation
  authentication. Those proposals strengthen the broader "verify the named
  origin directly when possible" posture which this MSC relies upon, but are not
  prerequisites for the cache and collision rules here.

- This MSC also aligns with earlier federation discovery and transport work:
  [MSC1711](https://github.com/matrix-org/matrix-spec-proposals/pull/1711),
  [MSC1708](https://github.com/matrix-org/matrix-spec-proposals/pull/1708),
  [MSC1831](https://github.com/matrix-org/matrix-spec-proposals/pull/1831), and
  [MSC4045](https://github.com/matrix-org/matrix-spec-proposals/pull/4045).
  Those proposals make federation discovery and transport — server name
  resolution, `.well-known`, SRV, and TLS certificate verification — more robust
  and deployable; this MSC complements that line by defining how key
  observations should be cached and how conflicts should be handled once
  observed.

- It applies to `ed25519` keys today. It will apply equally to future
  server-signing algorithms if accepted into the spec and if this document is
  not superseded by a refined or more encompassing MSC.

## Open questions

- How should moderation tooling (community ban lists, Draupnir) treat a server
  whose events are Unresolved or Failed because a signing body was never
  observed — as a temporary outage, or as a signal worth surfacing to operators?
- Should signature and key-body decoding accept non-canonical unpadded base64
  (non-zero trailing bits)? Implementations differ, so the choice changes
  verdicts for the same event. The proposal needs one answer, either lenient to
  match deployed servers or strict with a documented incompatibility.

## Backwards compatibility

This proposal adds one optional query field and receiver-side behavior that
differs from deployed implementations:

- **One optional wire addition.** The `include_historical` criterion in
  `/_matrix/key/v2/query`. Older notaries ignore it; requesters that do not send
  it continue to receive the legacy response shape.
- **More permissive receiver-side verification.** An event signed by any
  retained eligible body verifies. Pre-MSC4499 receivers that implemented
  last-write-wins would reject some of these events; receivers that implemented
  first-seen would reject others.
- **Fewer permanent rejections.** A bad signature is Failed, not a permanent
  rejection, unless the event's signature material is malformed. Implementations
  that remember rejections by event ID MUST exempt Failed events so they are
  re-verified when presented again.
- **Stricter payload validation.** The active-key ceiling, retired-key ceiling,
  raw-byte duplicate-key rejection, and every-active-key signature check mean a
  malformed payload is rejected wholesale; no conformant, well-behaved origin
  produces such a payload today.
- **No room version changes.** No changes in auth or state resolution rules.
- **Existing well-configured servers are unaffected.** Servers that already use
  unique key IDs on rotation experience no verification change.
- **Misconfigured servers stop being isolated by policy.** Servers that reuse
  key IDs with different bodies remain non-conformant, but peers that observed
  the earlier body keep verifying their history instead of splitting. Peers that
  did not can recover it from a notary that retained its origin-signed payload.

## Future considerations

### Content-addressed key IDs (stricter protocol requirements)

The root cause of key ID collisions is that the `key_id` is currently an
arbitrary, administrator-defined string (e.g., `ed25519:auto`). A future room
version could eliminate this entire class of vulnerabilities by mandating that
the `key_id` must be deterministically derived from the public key body
itself—for example, `ed25519:<base64(SHA256(KeyBody))[:16]>`.

Under this paradigm, a key ID collision becomes exceedingly difficult. If an
administrator regenerates their keys, the new key body structurally enforces a
novel key ID. This entirely mitigates the TOFU poisoning vulnerability (an
attacker cannot assert a new key under an old ID without conducting a
computationally intractable search). It would eliminate the need for multi-body
retention and operator allowlists, enabling enforcement of strict key uniqueness
directly within room version auth rules.

Because this requires changing how PDU signatures are verified and supplants
legacy key formats thoroughly entrenched in the wild, it requires a new room
version and is deferred to a future MSC. Until then, protection must remain
strictly at the local server caching layer as outlined in this proposal.

[MSC4291: Room IDs as hashes of the create event](https://github.com/matrix-org/matrix-spec-proposals/pull/4291)
applies the identical technique to a different identifier: it derives `room_id`
from a hash of the create event to make room-ID collision and forgery
computationally intractable, for the same reason this section proposes deriving
`key_id` from a hash of the key body. If MSC4291 lands first, it would be a
concrete existing precedent for this kind of content-addressed identifier inside
a room version's auth rules.

This is also the closest MSC in the room-version namespace that shows the same
mechanical move this proposal would need for key IDs: derive the identifier from
the content being committed, not from an operator-chosen label.

This is one of several adjacent proposal lines which address the deeper problem
that Matrix currently uses mutable, domain-scoped server signing keys as both a
transport identity and an input to room-event verification.

### Adjacent work

Several other proposals address the deeper problem that Matrix currently uses
mutable, domain-scoped server signing keys as both a transport identity and an
input to room-event verification, but none replaces this MSC in current room
versions:

- [MSC4430: Member Keys](https://github.com/matrix-org/matrix-spec-proposals/pull/4430)
  caps the key body in-band to a future room version, reducing today's
  out-of-band notary model and freeing notary capacity for other functions.
- [MSC4428: Stable identifiers](https://github.com/matrix-org/matrix-spec-proposals/pull/4428)
  and
  [MSC4345: Server key identity and room membership](https://github.com/matrix-org/matrix-spec-proposals/pull/4345)
  weaken the protocol's dependence on domain-scoped identifiers as the only
  stable identity primitive.
- [MSC4100: Scoped signing keys](https://github.com/matrix-org/matrix-spec-proposals/pull/4100)
  narrows which server keys may sign events versus federation requests —
  valuable defense-in-depth, but it does not itself bind a signing key to an
  origin domain.
- [MSC2961: External Signatures](https://github.com/matrix-org/matrix-spec-proposals/pull/2961)
  provides a generic mechanism for attaching non-Matrix signature material,
  which could carry external attestations but does not by itself solve
  federation-domain binding.
