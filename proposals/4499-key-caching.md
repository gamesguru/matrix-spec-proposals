# MSC4499: Server signing key caching and key ID collision handling

Because the specification lacks a strict caching contract, new homeserver
implementations often attempt to be "helpful." Without explicit guidance,
developers may design flexible caches that store multiple key bodies for a
single key ID and perform verification either with the most recently observed
key (last-wins) or the first one which works (trial verification).

Existing implementations disagree about which body wins when a new observation
conflicts with an existing one. Synapse's storage layer resolves such conflicts
by last-write-wins (an upsert keyed on `(server_name, key_id)`), while other
implementations retain the first body they saw. The protocol itself does not say
which is correct, and the two choices produce different event-verification
outcomes for the same signed event.

This ambiguity allows key collisions to cause room state divergence between
servers, and leaves historical events unverifiable when an origin reuses a key
ID and does not publish the earlier body.

This MSC standardizes signing key caching requirements and defines how a
receiver handles more than one public key body for a single key ID. It requires
servers to **retain every authenticated body they observe** for a key ID and to
**try each one (trial verification)** when checking an event signature, while
keeping a **preferred binding** for the cases where only one body can be served.
It also defines a local, operator-only **allowlist** for events whose signing
body is unavailable.

Earlier drafts of this MSC required a strict 1:1 key-body binding and a First
Seen Wins rejection rule. That rule is withdrawn: it guarantees a deterministic
local winner, but it cannot recover events signed by a body the receiver never
observed, and it turns an origin's key-ID reuse into an unrecoverable split
between peers. Retaining and trying every body keeps those events verifiable
wherever any peer or notary observed the body, and leaves an explicit operator
decision for the cases where none did.

## Proposal

### Relationship to existing specification

This MSC strengthens the existing key caching guidance in the Matrix
specification (specifically the
[Server-Server API § Retrieving server keys](https://spec.matrix.org/v1.18/server-server-api/#retrieving-server-keys)
and the notary query endpoint). It upgrades the existing `SHOULD` caching
guidance to `MUST`, formalizes the `valid_until_ts` 7-day validity clamp as a
cache constraint, and replaces unspecified collision handling with multi-body
retention, trial verification and a preferred binding.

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

**First `expired_ts` assignment.** A re-fetch is also the ordinary way a key
body moves from `verify_keys` to `old_verify_keys` and thereby carries an
`expired_ts` for the first time: that first-ever `expired_ts` for that body MUST
be recorded, since a body with no recorded retirement has no upper bound for
historical verification. What servers MUST NOT do is replace an `expired_ts`
that a prior observation already assigned to that body — a second, different
`expired_ts` value arriving later MUST be rejected, not the first one. See
[Historical event verification](#historical-event-verification) for the full
first-assignment rule.

**Rely on cache.** Servers MUST rely on their cache. They MUST NOT fetch origin
keys for every inbound message or request if a valid key is already cached
locally.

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

This direct-over-notary preference complements earlier federation transport and
discovery work such as
[MSC1711: X.509 certificate verification for federation connections](https://github.com/matrix-org/matrix-spec-proposals/pull/1711),
[MSC1708: `.well-known` support for server name resolution](https://github.com/matrix-org/matrix-spec-proposals/pull/1708),
and
[MSC1831: SRV lookups after `.well-known`](https://github.com/matrix-org/matrix-spec-proposals/pull/1831).
Those proposals aim to make direct origin-domain verification over TLS more
robust and deployable. This MSC does not require them to merge, but it
intentionally gives a direct origin fetch more weight than a relayed notary
response when assigning the preferred binding (see below).

Implementations SHOULD allow the minimum backoff floor to be shortened or
otherwise overridden (e.g. via a test-only configuration hook) in test
configurations, so conformance tests do not need to sleep for a full minute in
order to observe backoff being enforced and later cleared.

**Cache persistence.** Retained key bodies MUST be persisted to durable storage
(e.g., a database) or an equivalent crash-recovery journal. Freshness metadata
such as `valid_until_ts`, retry state, and other cache-management fields may be
stored separately, but a server restart MUST NOT discard retained bodies and
therefore MUST NOT require re-fetching every remote server's keys from the
network before it can verify an event whose body was already observed.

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

**Notary behavior.** Notary servers act as aggregation points for federation
keys. A notary MUST serve only payloads that the origin itself signed, byte for
byte. It MUST NOT locally patch a response to substitute a different body for a
key ID: mutating `verify_keys` or `old_verify_keys` invalidates the origin's
`signatures` entry for that payload, so a patched response fails verification
for any downstream client checking the origin's own signature, regardless of any
additional signature the notary appends. When a fetch yields a body that
conflicts with one the notary already holds, the notary retains both internally
(subject to the storage ceilings below) and continues serving the preferred
binding in its cached response, or omits the entry for that key ID from a
`server_keys` array if it has no self-signed payload to serve. Indexing bodies
by their full SHA-256 digest also accommodates wider or post-quantum key formats
where raw key bodies are significantly larger than traditional public key
fields.

A notary MAY expose retained historical bodies only through a mechanism that
returns them inside a payload the origin actually signed. This MSC does not
define such an endpoint: the `/_matrix/key/v2/server` and
`/_matrix/key/v2/query` response shapes carry at most one active and one retired
body per key ID, so a peer that never observed an earlier body may be unable to
obtain it. That limitation is what the operator allowlist in
[Historical event verification](#historical-event-verification) exists for.

**Notary fallback (preferred-binding promotion).** When a required signing key
is not present in the local cache, servers typically query a configured notary
server (`/_matrix/key/v2/query`). Because a notary is a relay, a direct fetch
over validated TLS to the actual server name (`/_matrix/key/v2/server`) provides
strictly stronger cryptographic proof of ownership.

A preferred binding first observed via a notary is **provisional**. It is used
normally for serving and for choosing a default body. If a subsequent _direct_
fetch from the origin yields a different body for that key ID, the direct fetch
MUST become the preferred binding, unless the provisional body has already
expired or been retired. The server updates its preferred binding and MUST log
the change loudly. A preferred binding observed directly from the origin server
is **permanent**: a later direct fetch presenting a different body does not
displace it, and the different body is retained as a candidate only.

This rule selects which body is served and which body is used when only one can
be named. It MUST NOT suppress retention or trial verification: every body,
provisional or direct, remains a retained candidate for signature checks. A
notary response returned to satisfy `minimum_valid_until_ts` is still an
ordinary preference observation and confers no verification authority beyond the
bodies it carries.

<!-- synapse-derived: complement coverage currently exercises the core
promotion path against Synapse in TestMSC4499Key/BindingPromotion; the
remaining edge cases below this sentence aren't separately covered by that
test -->

**Binding promotion.** A provisional (notary-observed) preferred binding becomes
permanent the first time a direct fetch from the origin confirms the same key
body.

<!-- /synapse-derived -->

Servers SHOULD attempt a direct fetch after learning any binding via a notary,
to promote the binding and close the provisional window. This MSC does not
require a specific latency budget or that the current request path block on that
fetch: implementations MAY start it immediately, enqueue it on a short retry
queue, or otherwise trigger it soon after the notary-backed verification
succeeds.

### Key ID collisions and multiple bodies

A key ID (`algorithm:key_id`) is an operator-chosen label, not a commitment to a
key body. Nothing in the protocol prevents an origin from publishing a different
body under an ID it used before. A receiver therefore treats a second body for
an ID as an observation to retain, not as a reason to reject the response.

**Retain every distinct body.** When a receiver observes a key response (whether
fetched directly via `/_matrix/key/v2/server` or via a `/_matrix/key/v2/query`
notary) that presents a body `B` for a key ID already associated with body `A`,
it MUST retain both bodies unless a storage ceiling requires eviction (see
[Storage considerations](#storage-considerations)). It MUST NOT discard `B`
merely because `A` was observed first, and it MUST NOT discard `A`. The
receiver:

1. **MUST record the observation.** Each retained body carries its own validity
   window: `valid_until_ts` while it is published in `verify_keys`, or
   `expired_ts` once it is retired in `old_verify_keys`. A body's window is
   updated only by a later observation of the same body.
2. **SHOULD log the collision.** Servers SHOULD log, at warning level, the
   remote server name, the key ID, and the SHA-256 fingerprints of both the
   preferred and the newly observed body, so an operator can see an origin
   reusing an ID.
3. **MUST keep a preferred binding.** One retained body is designated the
   **preferred binding** for the tuple. It MUST be used whenever the protocol
   can name only one body, including the served `/_matrix/key/v2/server`
   response and a notary's cached entry. The preferred binding MUST be the first
   body observed, except that a direct fetch MAY displace a provisional notary
   binding as described above. A later observation of a _different_ body MUST
   NOT change the preferred binding by itself.
4. **MUST try every retained body (trial verification).** For an event
   signature, the receiver MUST attempt verification with each retained body for
   that key ID whose validity window covers the event's `origin_server_ts` (see
   [Historical event verification](#historical-event-verification)). If any body
   verifies the signature, the signature is **Verified**. The receiver MUST NOT
   reject an event merely because the verifying body is not the preferred
   binding.
5. **SHOULD warn when this matters.** When a body other than the preferred
   binding verifies an event, the receiver SHOULD log the event ID, the room ID
   and the fingerprint of the body that verified, so the collision is visible in
   operations rather than silent.

<!-- synapse-derived: complement coverage currently exercises this behavior
against Synapse in TestMSC4499Key/DuplicateJSONKeyRejection -->

**Intra-payload rejection.** A single key response payload MUST NOT contain
multiple different public key bodies for the same key ID (e.g., across
`verify_keys` and `old_verify_keys`, or duplicated within the same dictionary).

<!-- /synapse-derived -->
<!-- synapse-derived: complement coverage currently exercises this behavior
against Synapse in TestMSC4499Key/IdenticalCrossMapIsLegal -->

The same key body appearing under one key ID in both `verify_keys` and
`old_verify_keys` is legal. When this occurs, the `old_verify_keys` entry's
`expired_ts` MUST be applied to that body: its presence in `verify_keys` MUST
NOT override or reset the retirement timestamp. For historical event
verification, the body MUST be treated as retired at `expired_ts`; the duplicate
active entry does not extend the period for which events signed by that body are
valid. The key body remains the same in both maps, so this is not a key ID
collision.

<!-- /synapse-derived -->

If a receiving server detects a key ID collision within a single HTTP response,
the entire response MUST be rejected as malformed.

If a notary rejects an upstream key response as malformed, it MUST still return
HTTP 200 for the enclosing `/_matrix/key/v2/query` response, omit that response
from the `server_keys` array, and MAY continue serving other valid entries in
the batch. Consequently, an empty `server_keys` array in an otherwise-successful
`200` response is not authoritative absence: it does not mean the queried server
has no keys, only that the notary has nothing valid to serve for it right now. A
requester MUST cache this outcome and feed it into the negative-caching and
backoff rule above the same as any other failed resolution, since a notary with
nothing to serve for an origin is itself a failed resolution and otherwise the
fetch-storm protection above has a hole in it. A requester MUST NOT cache or
treat the same outcome as a **negative binding assertion** — i.e. it MUST NOT be
recorded as, or treated as equivalent to, a definitive statement that the server
has no signing keys, since that absence claim is never authoritative from a
notary. Furthermore, implementations MUST reject key response payloads
containing duplicate keys within a single JSON object, at any depth, anywhere in
the response document (not only within `verify_keys` or `old_verify_keys`). This
rejection applies to the raw received bytes before any canonicalization: the
Matrix specification's Canonical JSON appendix defines canonical form for JSON a
server itself produces, but per RFC 8259, JSON documents received over the wire
may legally contain duplicate object members with implementation-defined (and
commonly silently-deduplicating) parser behavior. A duplicate key ID across
`verify_keys` and `old_verify_keys` — or duplicated within the same dictionary —
is exactly this ambiguity, which is why it must be checked against the raw
response rather than assumed already illegal by the wire format.

<!-- synapse-derived: complement coverage exercises ordinary event verification
and the state-response case in TestMSC4499Key/TrialVerificationEventPath and
AlternateBodyStateEvent -->

**Verifying the preferred binding's own response.** A key response is
self-signed by the origin. When a receiver validates the response itself, it
MUST accept it if any body in the payload that is active at the response's own
validity covers the response signature. Response validation is independent of
which body is preferred.

**Trial verification is not trust transfer.** Trying a body does not make its
source authoritative. A body is usable only because it arrived in a response
that was itself authenticated: either the origin signed the response, or a
trusted notary's signature over the response validated and the origin's
signature was checked where present. A peer relaying a persisted event, or a
third party supplying a bare key body, does not thereby add that body to the
retained set.

**Local impact.** Because verification no longer depends on a single cached
body, an origin that reuses an ID no longer splits peers that observed different
bodies: a peer that retained both verifies events signed by either. Divergence
remains only where a peer never observed the body that signed an event. That
event is _unresolved_ on that peer, not rejected by policy, and is retried when
the body arrives. If no source can produce the body, the operator allowlist
below is the explicit local escape hatch.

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
   it is still retained for historical PDU verification, but sits at the bottom
   of the retention order under the eviction ceiling. A peer's record becomes
   corroborated only through that peer's own prior observation of the key as
   active (for example, if its own notary fallback happened to relay this key
   while it was still genuinely active elsewhere, before the loss), or through
   an explicit local operator action grounded in independently verified evidence
   — never by asking a notary to vouch for the retirement after the fact, which
   no implementation may treat as corroboration.
   <!-- synapse-derived: complement coverage currently exercises this
   behavior against Synapse in
   TestMSC4499Key/LostKeyPublicationHistoricalVerification/
   FullyLostKeyRemainsUnverifiableToColdPeers -->
   <!-- /synapse-derived -->
3. **If the public key material is completely lost**, the administrator must
   accept that historical events signed by the lost key may fail verification on
   servers that never cached it. By design there is no protocol-level recovery
   for this scenario.

This MSC does not provide an automated recovery mechanism for a body that no
peer or notary retained. Unlike a strict first-seen rule, a key-ID collision is
not itself fatal: retained bodies keep working. An event whose only signing body
is unavailable remains unresolved, and an operator MAY accept the specific event
with the local allowlist described under
[Historical event verification](#historical-event-verification), after
independent verification of its content.

**Manual eviction.** A body admitted under TOFU can be poisoned, and a retained
poisoned body can verify forged events attributed to the origin. To allow
recovery, homeserver implementations MUST provide an administrative mechanism
(e.g., an admin API or CLI interface) to evict a specific retained key body
(identified by `server_name`, key ID and body digest) for a specific remote
server name. If the evicted body is the preferred binding, the implementation
MUST select a new preferred binding from the remaining retained bodies or
re-fetch, and MUST log the change.

Manual eviction MUST be logged loudly by the homeserver, including the server
name and the fingerprints of the evicted body. It is an intentionally manual,
operator-gated ability. It must not be automated or triggered via
inbound/outbound federation traffic; room ACLs and other federation-visible
mechanisms MUST NOT be able to force eviction. This includes any third-party
forensic or attestation evidence about a key body, however cryptographically
strong. Such evidence may inform the human operator who decides whether to
invoke this manual mechanism; it must never invoke it by itself.

### Convergence guarantees and non-goals

This MSC is a cache-policy and evidence-retention proposal, not a key-authority
protocol. Policy-server signatures are not required event signatures under this
MSC. They are checked separately under the room's policy rules, using the policy
key from room state; they do not use server-key `valid_until_ts` freshness and
do not contribute to these verification outcomes or server-key corroboration.
Implementations MAY log, alert on, or report missing or invalid policy-server
signatures according to those room-policy rules; this MSC does not require such
diagnostics. The convergence guarantee below is conditional:

> Servers that have observed the same set of authenticated key bodies reach the
> same verification outcomes once the required evidence is available,
> independent of delivery order, cache refresh time, restart or eviction.

Cache freshness determines whether verification can complete, but cache history
MUST NOT change the final verdict once sufficient evidence is available. A
server that retained a body reaches the same verdict whether it observed that
body first, second, from the origin or from a notary. The guarantee does **not**
cover servers that never observed the signing body, missing evidence that never
arrives, or state already finalized from an earlier verdict. The preferred
binding is a local presentation and serving choice, not a verification input;
two servers may serve different preferred bindings while agreeing on every
verified event.

**Deferred verification.** Missing evidence is not an invalid signature and MUST
NOT become a permanent rejection or cascade into rejecting dependent events. A
server that retains the event MUST record it as _unresolved_, retain the
reference to the evidence it needs, and MUST schedule it and the events that
depend on it for re-evaluation through the normal admission path when that
evidence arrives. An unresolved event MUST NOT participate in room state or
grant authority until it is resolved; implementations that accept unresolved
events anyway (for example during a database migration) do so as a local policy,
not a federation rule. This is distinct from soft failure, which is an
authorization decision against current room state. Retry queues and rates MAY be
bounded; a bound is a resource limit, not a verdict, and a server that discards
an unresolved event has accepted a convergence limitation. Reversing events
already accepted or definitively rejected is out of scope.

**Testing.** For non-conflicting evidence, tests SHOULD show that delivery
order, temporary outages, restarts and cache eviction converge to the same
verdicts and resolved state. For a key ID observed with multiple bodies, tests
SHOULD assert that an event signed by any retained body verifies, that the
preferred binding remains stable for serving, and that an event signed by a body
never observed stays unresolved rather than invalid. Boundary tests SHOULD cover
equality at `valid_until_ts` and `expired_ts`, and signature sets with several
keys in every order. They SHOULD also assert that a bad signature alongside a
missing or malformed key is unresolved, not invalid.

Arrival-order-independent key authorization and retirement evidence require new
room-version or member-key design; see
[Future considerations](#future-considerations).

### Historical event verification

Retained key bodies, including those published in `old_verify_keys`, MUST be
kept for historical PDU verification. An event signed by `algorithm:key_id` at
time `T` (the event's `origin_server_ts`) is valid if **any** retained body for
that key ID satisfies both: (1) it was active at `T`, and (2) the event
signature cryptographically validates against it.

A body is active at `T` as follows:

- **Retired body** (it has an `expired_ts`): the body is active if and only if
  `T <= expired_ts`. `valid_until_ts` MUST NOT be used as a retirement bound.
  Despite its name, `expired_ts` is inclusive for compatibility with Synapse and
  Continuwuity: a body is unusable only when `T > expired_ts`. This aligns the
  expiry equality convention, not every cache policy: Continuwuity also requires
  its key response's `valid_until_ts` to cover `T`, while this proposal does not
  impose that extra bound on retired bodies.
- **Unretired body, room version 5 or later**: an online verifier MUST hold a
  key response whose `valid_until_ts >= T`. If its cached response does not
  cover `T`, it MUST refresh the response, directly or via a notary, before
  treating the event as verified. A server that cannot obtain a response
  covering `T` MUST NOT treat the event as fully verified against a
  current-validity response.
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

**Verification outcomes and precedence.** An event has exactly one of three
signature outcomes, and servers MUST derive it the same way regardless of the
order in which signatures or bodies are examined:

- **Verified**: every signer required by the room version's signature rules
  validates against a retained body that was active at `T` under the rules
  above, with a response covering `T` where one is required. This includes the
  origin signer, any event-ID-domain signature required by v1/v2 room versions,
  and any restricted-join authorizer required by the room version; evaluating
  only one origin signature is not sufficient. Verified in-window outranks every
  other result for the same event.
- **Invalid**: every required signer has usable evidence, and none validates
  against any retained body; or the event's signature material is malformed. A
  malformed fetched key response is missing evidence, not proof that the event
  is invalid.
- **Unresolved**: the verifier lacks usable evidence for at least one required
  signer, for example no retained body for the key ID, a malformed fetched key
  response, or only stale cached responses that cannot be refreshed. A failure
  alongside an unresolved required signer is unresolved, not invalid, because
  the unavailable body may still validate.

A late success (against a stale response that could not be refreshed) outranks a
late failure. Only a failure where every required signer has usable evidence is
`Invalid`. Which corroboration a signature earns follows from its outcome and
MUST NOT depend on iteration order. Corroboration is tracked per signer key, not
per event: a validated origin signature can corroborate the origin key even when
a different required signer's key is stale and the event is therefore
`Unresolved`. The treatment of non-canonical base64 (for example non-zero
trailing bits) is a verdict-affecting decoding choice that implementations
differ on; see [Open questions](#open-questions).

`expired_ts` is not required to be less than or equal to the `valid_until_ts` in
the same response. These timestamps have independent meanings, and a response
MUST NOT be rejected solely because `expired_ts` is later.

<!-- synapse-derived: complement coverage keeps the outer X-Matrix request on a
currently valid key while separately exercising historical PDU verification on
old/expired keys in testMSC4499KeyHistoricalEventVerification and
testMSC4499KeyLostKeyPublicationHistoricalVerification -->

`expired_ts` is part of the origin-signed key response. Implementations MUST use
the published integer value as the body's retirement bound and MUST NOT reject
or reclassify it based on local-clock plausibility: two servers near a
clock-skew boundary could otherwise disagree about the same signed response. A
local implementation MAY log an implausible value, but MUST still apply the
signed value. Structural problems (a missing or non-integer field, or a
malformed response) follow the ordinary malformed-response rules; an integer
that is merely surprising is not malformed.

**`expired_ts` is first-assignment-wins, per body.** A body observed active with
no `expired_ts` yet, later republished in `old_verify_keys` with its first
`expired_ts`, is ordinary retirement — this is the expected lifecycle (see
[Cache refresh lifetime](#key-caching-requirements)) and MUST be applied
prospectively without comment. The rule applies only once an `expired_ts` has
actually been observed: that first-observed value is then that body's retirement
timestamp. A later observation asserting a _different_ `expired_ts` for the same
body — earlier **or** later — MUST be logged as suspicious and MUST NOT replace
the first-observed value, for eviction ordering or for any future verification.
Because bodies are tracked separately, a different body under the same key ID
has its own `expired_ts`; the first-assignment rule never applies across bodies.

**Why both directions are rejected.** Earlier values would retroactively fail
already-accepted PDUs, forcing a state reset over pure metadata with no dispute
about the event or the key's ownership; later values would widen the window a
holder of that compromised retired key can backdate forgeries into (see the
discussion under [Security considerations](#security-considerations)), so
neither direction is benign.

**No early revocation.** A deliberate consequence of this rule is that there is
no early-revocation path for `expired_ts`: an origin cannot shorten a retired
body's validity window after the fact, even to respond to a compromise
discovered after the first `expired_ts` was recorded. That gap is intentional,
not an oversight — widening the window is the more dangerous failure mode of the
two — and the only recourse for a compromised retired body is out-of-band manual
operator action on each affected peer; this MSC does not specify a
protocol-level peer-side cache-eviction mechanism, and `expired_ts` updates are
not one.

**Distinct from preferred-binding promotion.** This is distinct from the
preferred-binding promotion above, where a direct fetch replacing a _conflicting
body_ MAY prompt re-verification of recent events — that path corrects which
body is served; this rule instead governs metadata churn on a body that was
never in question, and requires no per-PDU reliance bookkeeping beyond simply
never re-verifying an already-accepted PDU against a later-observed
`expired_ts`.

**Per-receiver divergence.** Because the retained set is local, a peer that
never observed a body that signed an event reaches `Unresolved` while a peer
that did reaches `Verified`. This is missing evidence, not a policy
disagreement, and it is the residual case the operator allowlist addresses.

### Operator allowlist for unverifiable events

A receiver can be left holding an event whose signing body no source will ever
produce: the origin rotated away from it, its notaries serve only the newer
body, and the receiver itself never observed the earlier one. Trial verification
cannot manufacture the body, and rejecting the event silently leaves the room's
state permanently incomplete. This MSC therefore permits a local,
operator-configured escape hatch:

- The receiver MUST accept such an event only if its `event_id` appears in a
  local configuration list. The list MUST NOT be settable by federation traffic,
  room state, notaries, or any peer.
- The receiver MUST still verify the event's content hash, room-version
  authorization and reference checks. Acceptance waives only the origin
  signature check for that event.
- The receiver MUST log acceptance at warning level, including the event ID, the
  room ID and the key ID whose body was unavailable.
- The mechanism MUST be ignored for room versions whose event IDs are not
  content hashes, since a listed ID would not pin the event's contents.
- Listing an event is a statement that an operator has decided to trust those
  exact contents. It is not evidence about who wrote them.

This is deliberately narrower than accepting any event with an unresolvable
signature: it is per-event, per-deployment, and requires a human action.

## Potential issues

- **Unverifiable events remain possible.** A peer that never observed the body
  that signed an event cannot verify it, and no amount of local retention
  changes that. This is a real limitation, inherited from out-of-band key
  resolution. The operator allowlist is a local containment measure, not a
  convergence mechanism.

- **Retaining a poisoned body extends its usefulness to an attacker.** Under
  Matrix's Trust-On-First-Use model, an attacker who can serve a
  `/_matrix/key/v2/server` response (IP hijack, DNS spoofing) can add a body for
  a victim's key ID with a valid self-signature. Trial verification means that
  body continues to verify attacker-forged events until it is evicted. This is a
  deliberate trade: the alternative loses legitimate events signed under an
  earlier body. Mitigations are the bounded retention ceilings, warning logs,
  the preferred binding for serving, and operator eviction. Security limitations
  here hint at the need for follow-up work (e.g., a Global Settings Lock).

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

- **Last-write-wins.** Rejected for the mirror-image reason: replacing the
  previous body makes events signed under it permanently unverifiable, and the
  choice depends on observation order, so different peers disagree.

- **Trial verification without retention bounds.** Rejected as a CPU and storage
  exhaustion vector. This MSC keeps trial verification but caps the number of
  bodies per key ID and evicts deterministically.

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

- **CPU-exhaustion.** Trial verification is bounded by the per-key-ID retained
  body cap (below) and stops at the first body that verifies. An attacker cannot
  force unbounded verification work by publishing many bodies for one ID.

- **TOFU cache poisoning, and what retention changes.** Under Matrix's
  Trust-On-First-Use model, a `/_matrix/key/v2/server` response is self-signed
  by the private key associated with the payload. An attacker who briefly
  hijacks a server's IP (DNS spoofing, BGP hijacking) can generate a new keypair
  and re-publish it under the target's key ID — with valid self-signature.
  Strict first-seen rules contain this by making the first body permanent, at
  the cost of losing the legitimate key's later events. This MSC contains the
  _impact_ of a poisoned first body differently: the legitimate body is still
  accepted when it arrives, so poisoning cannot lock the origin out, but the
  poisoned body remains usable until evicted. Operators therefore need the
  manual eviction mechanism, and implementations SHOULD consider requiring a
  body to be corroborated by a direct fetch before permitting it to verify _new_
  events, while still allowing uncorroborated bodies for historical ones.

- **Bounded key revocation lag (inherited limitation).** Matrix key resolution
  is strictly pull-based; an origin server cannot push a rotation or an
  emergency revocation to the federation. Because this MSC requires servers to
  rely on their local cache and not probe the network while a cached body
  remains within its `valid_until_ts`, worst-case revocation propagation is
  bounded only by the 7-day ceiling inherited from the base Server-Server
  specification (see [Cache refresh lifetime](#key-caching-requirements)), not
  by how quickly the origin publishes the fix. A peer that fetched an origin's
  keys shortly before a compromise will continue to trust the compromised body
  for up to 7 days from that peer's own last fetch — counted from when _that
  peer_ last checked, not from when the origin rotated or discovery occurred —
  before its cache naturally expires and forces a re-fetch. This MSC accepts
  that ceiling as a deliberate trade-off rather than tightening it: mandating
  faster mandatory refreshes would trade this lag for federation-wide fetch
  storms, and this MSC's own negative-caching and backoff requirements exist
  precisely to bound that opposite failure mode (see
  [Negative caching and backoff](#key-caching-requirements)). An operator who
  learns of a compromise out-of-band before the 7-day window naturally lapses
  can use the manual eviction mechanism in
  [Recovery from key loss](#recovery-from-key-loss) to clear the stale body
  immediately. The next signature check against that `key_id` then triggers a
  fresh fetch; the operator action itself does not contact the origin.

- **Origin spoofing.** Allowing a direct fetch to override a provisional notary
  preferred binding exposes the server to DNS/BGP spoofing on direct
  connections. This is an acceptable TOFU trade-off because (1) direct
  connections use WebPKI TLS certificate validation (leveraging standard WebPKI
  validation), (2) the impact is a change of which body is _served_, since both
  bodies remain candidates for verification, and (3) future MSCs such as a
  Global Settings Lock would effectively mitigate this concern.

- **DAG integrity.** Because every retained body is tried, a valid signature is
  never rejected for lack of a matching preferred binding. The verifier can
  determine _that_ an event was signed by the origin, though with several bodies
  for one ID it cannot always say which historical key was intended; auditors
  MUST rely on the signature check, not on the preferred binding, to decide
  authenticity.

- **Compromise monitoring.** Key ID collisions are a potential indicator of
  server compromise (an attacker generating a new key and attempting to publish
  it under an existing ID). Retaining the body plus warning logs provides an
  early warning mechanism, and the operator can evict a suspicious body without
  discarding legitimate history.

- **Stolen retired keys and backdated forgeries.** Enforcing `expired_ts` stops
  an attacker with a compromised retired key from signing current events. It
  does not prevent them from backdating `origin_server_ts` to forge historical
  events, though the reach of such events is limited by `prev_events` and depth.
  Retaining several bodies does not widen this: each body's own `expired_ts`
  still bounds the timestamps it can sign.

- **Cache expiration is not body expiration.** The `valid_until_ts` field
  governs when to _refresh_ the key endpoint, not when to _forget_ the body.
  Servers that purge bodies on `valid_until_ts` expiry lose the ability to
  verify historical events and to try an earlier body at all. This MSC
  explicitly requires durable retention, bounded only by the ceilings below.

### Storage considerations

Mandating durable retention of key bodies introduces a storage exhaustion vector
if an attacker forces a server to fetch and store millions of unique key IDs.
Homeservers MUST bound retention at three levels:

1. **Per key ID.** A receiver MUST retain every distinct body it observes, up to
   a fixed positive cap. The cap MUST be at least 2 and is RECOMMENDED to be 8.
   When the cap is reached, implementations MUST retain the preferred binding,
   then bodies currently published in the origin's `verify_keys`, then bodies in
   descending order of first-observation time; ties are broken by bytewise
   lexicographic comparison of the body digest. A body learned beyond the cap
   MUST be discarded, and the event MUST be logged. This same per-key-ID cap
   includes retired and active bodies alike.

2. **Per origin, cumulative.** Homeservers MUST enforce a cumulative maximum of
   3,000 retired bindings per remote server name — both explicitly-published
   `old_verify_keys` entries and keys inferred as retired (a body previously
   observed active that later disappears from the origin's responses without
   ever appearing in `old_verify_keys`) count toward this same ceiling. This is
   a retained-storage ceiling, distinct from the per-response validation ceiling
   above; current `verify_keys` (bounded separately at 50) are active keys and
   are exempt from and not counted against this retired-key ceiling. If a remote
   server reaches this quota, receiving servers MUST NOT ignore new key IDs
   permanently; instead, they MUST evict retired bodies according to the
   deterministic ordering below — never by recency or least-recently-used
   heuristics, which would make eviction implementation-dependent. Bodies
   currently published in the `verify_keys` section of a direct fetch MUST
   always be prioritized and exempt from eviction.

   Independently, implementations MUST bound the total number of retained body
   records per origin (active and retired) at a fixed ceiling, RECOMMENDED at
   24,000, and the total across all origins at a fixed ceiling, RECOMMENDED at
   200,000. Eviction at these ceilings is oldest-first-seen, then key ID, then
   body digest, and MUST NOT evict a preferred binding while any other body for
   the same key ID remains. Reaching either ceiling MUST be logged at warning
   level: it is itself the anomaly signal.

3. **Digest record per observed key ID.** Implementations SHOULD retain a
   minimal record (key ID, body digest, first-seen timestamp, provenance) for
   each key ID ever observed, even after its bodies are evicted. The record is
   for operator forensics and for deterministic eviction; this MSC's
   verification rules do not read it. It MUST be bounded by a fixed cap rather
   than by eviction, RECOMMENDED at 30,000 per `(origin, source category)` where
   source category is direct-fetch or notary-observed. A key ID first observed
   after a bucket is full MUST be logged and its body MUST NOT be used for
   verification, since there is no record to distinguish it later; other key IDs
   in the same response remain usable. Cap accounting MUST be segregated by
   source so a malicious notary cannot exhaust a victim origin's direct-fetch
   budget. Implementations MUST reject a key ID longer than 255 UTF-8 bytes
   before allocating a record.

**Corroboration tier.** `old_verify_keys` entries are plain claims inside a
self-signed response — the origin asserts "this body used to be active," but
nothing separately signed by the retired body backs that claim, making
retired-body claims cheaper to fabricate in bulk than current `verify_keys`
entries. Corroboration does not decide which body is correct — retention keeps
every body — it only decides which retained retired bodies get evicted first if
the 3,000-entry ceiling is reached. Before applying the eviction ordering,
implementations MUST sort retired bodies into two tiers:

- **Corroborated:** the receiver itself independently observed that
  `(server_name, algorithm, key_id)` as a currently-published `verify_keys`
  entry in some prior response (via a direct fetch, or a notary relaying the
  origin's genuinely-active state at that earlier time), or a local operator
  marked it corroborated from independently verified historical evidence.
- **Uncorroborated:** everything else — a retired-body entry that arrives
  already-retired, with no independent record anywhere that the body was ever
  genuinely active.

Corroboration MUST be grounded only in the receiver's own accumulated
observation history or explicit operator action, never in a live attestation
solicited at retirement time — otherwise one compromised or colluding notary
could vouch on demand for any key on any domain, turning it into a universal
corroboration-forging oracle and defeating the tier's purpose.

Uncorroborated bodies MUST still be accepted and retained for historical PDU
verification — rejecting them outright would break first-contact backfill and
the lost-key recovery case in [Recovery from key loss](#recovery-from-key-loss)
— but they sort below corroborated bodies for eviction. Corroboration changes
exactly one thing — eviction order under the ceiling — and nothing else.

The retirement source and the ceiling accounting are separate questions and
implementations MUST treat them separately:

- **Explicit retirement:** if a body is present in `old_verify_keys`, it is a
  retired body with an effective retirement timestamp equal to its `expired_ts`
  (subject to the malformed-future check).
- **Inferred retirement:** if a body was previously observed active but later
  disappears from the origin's responses without ever appearing in
  `old_verify_keys`, the receiver still treats it as retired verification
  material with an effective retirement timestamp equal to the receiver's last
  observation time at which the body was still present.
- **Ceiling accounting:** both categories count against the same local
  3,000-entry retired-body ceiling; current `verify_keys` do not count toward
  it.

Implementations MUST apply this ceiling deterministically: always retain all
current `verify_keys`; then retain corroborated retired bodies in descending
order of an _effective retirement timestamp_; then, in whatever slots remain,
retain uncorroborated retired bodies under the same ordering. Ties in the
effective retirement timestamp are broken by bytewise lexicographic comparison
of the full `algorithm:key_id` string as UTF-8, ascending. When a new valid
retired body is learned while the local retired-body set is already at the
3,000-entry ceiling, implementations MUST recompute the retained set by applying
this ordering across the union of the previously retained retired bodies and the
newly learned candidate: if the new candidate sorts above the retention floor it
MUST be stored and whichever existing body now falls below the floor MUST be
evicted; if it sorts below the floor, the implementation MUST discard it.
Hitting the storage ceiling MUST therefore degrade into this deterministic
prune-and-retain behavior, not into fetch failure, not into dropping all newly
learned historical bodies unconditionally, and not into eviction of
currently-active `verify_keys`. Uncorroborated bodies are therefore always
evicted before any corroborated body, regardless of their respective
`expired_ts` values. For a body published in `old_verify_keys`, the effective
retirement timestamp is its `expired_ts`; for a body previously observed active
but since dropped by a lazy or misbehaving origin without an `expired_ts`, it is
the local timestamp of the last observation in which the body was still present.
This makes every retained-or-evictable body sortable. Equivalent pseudocode:

```text
retain all current verify_keys
(and every other retained body, up to the per-ID cap)

retired_candidates :=
  all retired bodies already retained locally
  union all newly learned retired bodies from this fetch

sort retired_candidates by:
  1. corroborated before uncorroborated
  2. effective retirement timestamp descending
  3. full algorithm:key_id lexicographically ascending

retain the first 3000 retired_candidates
evict every retired candidate below that cut line
```

Eviction of a _corroborated_ body SHOULD be logged at warning level: reaching
the ceiling deeply enough to displace corroborated history is itself the flood
signal, and costs nothing beyond the logging this MSC already requires. Because
corroboration and effective retirement timestamps are local determinations
rather than origin-asserted values, this ordering is local to each
implementation; this is consistent with the cross-server convergence limits
described above. When new valid historical key material is learned, notaries and
receiving servers MAY re-evaluate the retained retired-body set — including
re-evaluating corroboration as new observations arrive — but such re-evaluation
MUST apply the same deterministic pruning rule over the full locally known
candidate set. Implementations MUST rely on existing federation rate-limiting to
discard junk traffic before allocating database records. Legitimate servers
publish single-digit numbers of active keys at any given time; a server claiming
tens of thousands of key IDs is unambiguously hostile. A future Proof-of-Work
gated proposal may mitigate the spurious bulk generation of keys behind Equihash
or Cuckoo Cycle.

### Other considerations

- **Eviction loses verification material but cannot corrupt a verdict.** Retired
  bodies may be evicted at the cumulative cap. The cost is that historical
  events requiring an evicted body become `Unresolved`; the benefit is a bounded
  store. Evicting a body never converts a previously `Verified` event into
  `Invalid`, because the event was already verified when the body was present.

- **A retained poisoned body is evictable, not permanent.** The manual eviction
  mechanism removes a specific body by digest. Removing the preferred binding
  requires selecting another retained body or re-fetching, so the operation is
  logged and deliberate.

## Implementation and rollout notes

Because retaining multiple bodies and verifying against each changes
verification behavior, implementations SHOULD ship in two phases:

1. **Retention phase:** store every observed body and the preferred binding, log
   collisions, but continue verifying only against the preferred body. This
   gathers real-world collision data without changing verdicts.
2. **Trial phase:** verify against every retained body, logging when a
   non-preferred body succeeds.

A configuration flag (e.g., `org.matrix.msc4499_trial_verification`) is the
obvious gate. The operator allowlist should be available from the start, since
it is the only remedy for events whose body was never observed. This is rollout
guidance only; the normative rules above are unchanged by it.

## Unstable prefix

This MSC does not introduce new protocol identifiers and does not require an
unstable prefix. The behavior changes (mandatory caching, multi-body retention,
trial verification, preferred-binding serving) are implementation requirements
that can be readily adopted. No API endpoints substantially change.

## Dependencies

- This MSC is intentionally deployable on its own. It does not require wire
  changes, room-version changes, or the acceptance of other MSCs in order to
  improve safety for current federation key handling.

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

- How should moderation tooling (community ban lists, Draunir) treat a server
  whose events are unresolved because a signing body was never observed — as a
  temporary outage, or as a signal worth surfacing to operators?
- Should signature and key-body decoding accept non-canonical unpadded base64
  (non-zero trailing bits)? Implementations differ, so the choice changes
  verdicts for the same event. The proposal needs one answer, either lenient to
  match deployed servers or strict with a documented incompatibility.
- Should implementations require a body to be corroborated by a direct fetch
  before it can verify _new_ events, while still allowing uncorroborated bodies
  for historical ones? This MSC permits but does not require that split.

## Backwards compatibility

This proposal introduces no wire-format changes, but does add receiver-side
behavior that differs from deployed implementations:

- **No protocol wire changes.** No new fields, endpoints, or response formats.
- **More permissive receiver-side verification.** An event signed by a body the
  receiver retained verifies even when that body is not the preferred one.
  Pre-MSC4499 receivers that implemented last-write-wins would reject some of
  these events; receivers that implemented first-seen would reject others.
- **Stricter payload validation.** The active-key ceiling, retired-key ceiling,
  and raw-byte duplicate-key rejection still mean a malformed payload is
  rejected wholesale; no conformant, well-behaved origin produces such a payload
  today.
- **No room version changes.** No changes in auth or state resolution rules.
- **Existing well-configured servers are unaffected.** Servers that already use
  unique key IDs on rotation experience no verification change.
- **Misconfigured servers stop being isolated by policy.** Servers that reuse
  key IDs with different bodies remain non-conformant, but peers that observed
  the earlier body keep verifying their history instead of splitting. Peers that
  did not observe it report the affected events as unresolved.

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
