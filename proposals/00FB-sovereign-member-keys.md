# MSC00FB: Sovereign Member Keys and In-band Revocation

**Status:** Design draft for a future room version. `00FB` is a local draft
identifier. Schemas and agreement rules are provisional.

Users control the keys which authorize their identity and devices. Homeservers
relay signed objects and enforce transport policy. Room members can verify user
actions, enroll devices, and distribute encryption keys without consulting a
homeserver key directory or a notary.

Hash links authenticate declared history. They do not prove that a signer did
not know an omitted event. In particular, a compromised device can sign a new
event with predecessors from before its revocation. Preventing that event from
becoming supposedly historical requires an agreed admission order.

This room version uses certified admission batches as its sole state order. User
signatures prove consent; witness certificates finalize admission and commit to
the resulting room state. Revocation affects subsequent admissions and preserves
the authorization of events already finalized. A flat state hash supports
certified snapshots without an MMR or a Merkle tree.

Devices can prepare delegations and encrypted messages offline. Making a new
delegation, action, or revocation final requires a reachable witness quorum.
This availability cost is part of the design.

## Relationship to existing proposals

[MSC4430: Member Keys](https://github.com/matrix-org/matrix-spec-proposals/pull/4430)
is adjacent work on in-band member verification keys. This draft adds explicit
user ownership, offline delegation, encryption-key distribution, ordered
revocation, and certified snapshots. Exact compatibility with MSC4430 remains a
review item; no equivalence of wire formats or ownership rules is assumed.

Related proposals available in this repository are:

- [MSC1756: Cross-signing](1756-cross-signing.md), for existing account and
  device trust. Using an existing master key for new signing purposes requires
  explicit user consent and domain separation.
- [MSC4499: Key caching](4499-key-caching.md), for legacy server signing keys
  and federation transport. Server keys are outside historical user-event
  verification in this room version.
- [MSC00C3: Quorum-certified governance](00C3-quorum-certified-governance.md),
  for quorum assumptions and durable locks. Here admission covers all authored
  room events, rather than only privileged governance.
- [The creator-majority finality draft](00FA-WIP-dag-finality-majority-creators.md),
  for the related goal of closing old branches. Mutable majority endorsements do
  not supply this draft's Byzantine finality guarantee.
- [MSC4242: State DAGs](4242-state-dags.md), for a different approach to causal
  authorization. This room version replaces DAG state resolution with batch
  execution; it does not run both resolvers.
- [MSC4511C](4511-c-merkleized-room-version-upgrade.md) and
  [MSC4500](4500-state-accumulators.md), for optional proof and synchronization
  techniques. Neither is required for the initial construction.

## Cryptographic objects and encoding

Signing keys select an explicitly registered algorithm; this construction is not
specific to Ed25519. SHA-256 is the identifier and state-digest hash for this
version. Binary values use unpadded base64url. JSON objects use Matrix Canonical
JSON. Counters are nonnegative integers within its safe integer range; overflow
fails validation. Objects reject duplicate keys, unknown mandatory versions, and
unknown algorithms or suites required for validation.

For an object type `T`, define:

```text
H(T, payload) = base64url(SHA-256(
  UTF8("tk.nutra.msc00fb/" + T + "/v1") || 0x00 ||
  canonical_json(payload)
))
```

Every object has a fixed typed `payload`, with signatures outside that payload.
Its identifier is `H(T, payload)`. Signatures cover the UTF-8 domain string,
zero separator, and canonical payload bytes used by that hash. A signature for
one type MUST NOT verify as another. Signature lists contain distinct signer key
IDs; their order does not affect the object's identifier. An algorithm and its
exact public key bytes determine a public key's content-addressed key ID.

The examples show typed payloads and abbreviated public keys and signatures. A
`signatures` field is an envelope field, never part of the signed payload.
Transport metadata is also outside the payload. The final wire specification
must fix the complete set of allowed fields for each object type.

### Generic signing keys and algorithm policy

Signing keys are embedded in the documents that authorize them. Each has
`algorithm` and `public_key` fields, as shown in the device delegation below;
identity roots, recovery keys, and witness keys use the same structure.

The registry fixes each algorithm's raw public-key and signature formats,
validation rules, signing operation, and any revision-dependent parameters. For
example, a key can select `ed25519` or the FN-DSA-512 algorithm defined by
[MSC00E4](00E4-quantum-sigs-minting-server-keys.md) and
[MSC00EA](00EA-quantum-sigs-e2ee.md). For the latter, use the existing unstable
wire token `tk.nutra.msc45xx.fndsa512`; `fndsa512` is its intended stable name.
`fn-dsa-512` is a descriptive spelling, not an additional accepted wire alias.
This wrapper encodes the registered raw bytes as base64url and signs the
domain-separated bytes defined above; it does not import the server-key object's
base64 alphabet, signing projection, or minting context.

A root and its devices need not use the same algorithm. A root's signature on a
delegation is checked using the root's registered algorithm; the device's proof
and subsequent actions use the device key's algorithm. An encryption key
independently selects an encryption `suite`, which must specify the full
encryption or key-agreement construction. A signing algorithm does not select or
imply an encryption suite.

The room version fixes the supported registry and the authenticated room policy
fixes allowed algorithms for each role. Verifiers dispatch by the signed key's
exact algorithm token and MUST NOT retry verification under another algorithm or
silently fall back when a required algorithm is unsupported or invalid. Root and
device bindings, content-addressed key IDs, and witness policies all commit to
the algorithm as well as the public key. An algorithm change is an authorized
key transition, not reinterpretation of an existing key.

The baseline gives each witness one active signing key under its current policy.
Quorum counts distinct witness principals, never the number of algorithms or
signatures a principal supplies. A future hybrid profile must explicitly specify
its required component signatures and verification rule; algorithm agility alone
does not define a hybrid construction.

## Identity and key hierarchy

### Identity genesis and root succession

An identity starts with a genesis document containing a root public key, random
nonce, and recovery policy. Its stable identifier is `H("identity", genesis)`.
An MXID is an address bound to that identity during room enrollment; a server
cannot replace an enrolled identity simply by changing the key it serves.
Self-certification proves key possession, not the real-world identity of an
unknown person. Peers still authenticate the intended identity at first contact.

The root authorizes devices directly:

```text
identity root -> device signing key + initial encryption-key binding
```

There is no mandatory room administration key and devices cannot delegate
account authority onward. The root or a recovery authority explicitly named in
the existing policy signs key-management operations. A device may rotate its own
encryption prekeys under its delegation's permissions; that does not let it
enroll another signing device or revoke its siblings.

Root succession requires signatures by the active root and the successor root.
Recovery requires the previously committed recovery policy. Both become
effective separately in each room when admitted there, preserve the genesis
identity ID, and increment that room's root epoch. The baseline policy retires
all old-root device delegations at this transition; replacement delegations can
be installed atomically with it. A server password reset grants no root
succession authority.

### Direct device delegation

A root signs this `device_delegation` payload:

```json
{
  "version": 1,
  "identity_id": "<genesis digest>",
  "root_epoch": 0,
  "device_id": "<signing key digest>",
  "scope": {
    "room_id": "!room:example.org",
    "enrollment_nonce": "<random enrollment nonce>"
  },
  "signing_key": {
    "algorithm": "<registered signing algorithm>",
    "public_key": "<public key>"
  },
  "encryption_key": {
    "suite": "<registered encryption suite>",
    "public_key": "<initial encryption public key>",
    "prekey_version": 0,
    "usage": "reusable"
  },
  "permissions": ["send", "rotate_own_prekey"]
}
```

Here `signing_key` is an embedded key with a registered algorithm such as
Ed25519 or FN-DSA-512; it is not a separate document. Its `public_key` contains
the algorithm's raw public-key bytes encoded as unpadded base64url.

The root signature authenticates both signing and encryption key bindings.
Admission also requires a device signature proving possession of its signing
key. An encryption suite must define public-key validation, proof of possession
where needed, and its key-usage rules; a signing proof alone does not prove
possession of an encryption private key.

The baseline uses room-specific delegations. A future `room_id: "*"` profile
could reuse a root authorization across rooms, but must still register the
specific delegation in each room before final use. This draft makes no global
revocation or shared enrollment claim. An epoch is a version, not key material.

A user wanting room unlinkability can generate an independent identity root for
each room. Publishing a common genesis ID, root, device key, MXID, or cross-room
certificate still links rooms; independent roots alone do not hide those other
identifiers or network metadata. Secret room keys SHOULD be independently
generated unless a separately specified derivation scheme is used.

## In-band enrollment and offline onboarding

### Local preparation

A new device generates its signing and encryption keys locally. An existing
device with access to the identity root can authenticate it through QR, a
verified cable connection, or an authenticated local handshake, then return a
signed device delegation. No homeserver upload or key-directory query is
required. BLE and LAN discovery alone do not authenticate the peer; the pairing
must bind the exact public keys and challenge transcript to the user's intent.

The new device can receive cached room state, certificates, and identity proofs
through the same channel. It verifies them against its intended room trust
anchor. This establishes a valid delegation document and historical context, not
a claim that the device is already admitted or that the cache is current. In
this two-tier profile a phone holding only an ordinary device key cannot issue
another device delegation; local onboarding needs root access or the explicit
recovery authority.

### Room enrollment

A self-join carries this `member_keys` object in its signed membership content:

```json
{
  "version": 1,
  "identity_id": "<genesis digest>",
  "genesis": {
    "root_key": "<typed key>",
    "nonce": "<nonce>",
    "recovery_policy": "<typed policy>",
    "version": 1
  },
  "identity_chain": [],
  "enrollment_nonce": "<fresh nonce>",
  "membership_generation": 1,
  "device_delegations": ["<signed device delegation envelope>"]
}
```

Abbreviated typed objects above will receive complete schemas before
implementation. The root signs the enrollment, including room ID, MXID,
membership generation, nonce, and the delegation IDs. The initial device also
signs the joining event. The delegation binds the nonce rather than the join's
own event ID, avoiding a hash cycle. Admission establishes the event ID of the
active enrollment.

Invites and third-party kicks require the actor's authority, not the target's
signature. An invite cannot install an identity for its recipient. Rejoining
advances the retained membership generation and uses a fresh nonce. Previously
revoked or retired delegations do not reactivate automatically.

Additional devices enter through root-signed key-management operations, using
the existing enrollment. Their delegation documents can be created offline and
relayed through any accepting peer. Enrollment and key operations are pending
until the ordered admission machine accepts them.

Public identity, delegation, and key-management objects travel through room
replication or directly between peers. A missing proof defers validation; a
notary answer or a server's current device list is not a replacement. The room
version retains verification material across redaction. Current joins can use
snapshots; historical backfill supplies the historical proofs it claims.

## User signatures and transport independence

Every ordinary event signs a fixed `event` payload containing its room ID,
sender identity and address, enrollment ID, delegation ID, per-delegation
`action_nonce`, event type, state key where applicable, content commitment, and
`prev_events`. The identifier is `H("event", payload)`. A later batch
certificate is not part of this payload, avoiding an admission hash cycle.

User signatures bind all authorization-relevant contents and references.
Witnesses and clients both verify them. Signed content commitments permit
redaction of bodies under the adopting room version's fixed redaction rules;
fields needed for authorization and key verification remain available.

Homeservers may sign federation HTTP requests or add ingress receipts for
transport authentication, rate limits, and spam controls. Those signatures are
not conditions of historical event validity. A historical verifier checks the
user signature and witness admission certificate. It needs no server-key
succession chain. A relay holding a witness key acts under the separately
certified witness policy, not under its server transport identity.

Any accepting peer or alternate relay can carry events, key operations, and
certificates. This room version must expose submission independently of the
sender's MXID domain; ordinary Matrix domain-origin checks cannot silently be
reapplied at final admission. Transport independence grants no right to force a
relay to store or forward data.

## Batch order is the state order

Uncertified events form a pool of proposals and may be shown as pending. Their
DAG references express authenticated causal dependencies. They do not choose the
membership, key, or power-level state used to authorize admission. Reply
relationships use their normal content references; a reply is not automatically
an authorization dependency.

For sequence `S`, execute entries against the state after `S-1`, in their listed
order. Each admitted state event replaces the corresponding state value under
ordinary event-type permission rules evaluated against that state. This room
version does not run Matrix DAG state resolution or a second causal-state
authorization pass. A permission at an old branch point does not override the
current ordered state.

All required causal dependencies must be already finalized or appear earlier in
the same batch, with room creation as the bootstrap exception. Missing
dependencies defer the proposal. Dependency membership uses prior admission
proofs; it does not require an unbounded set of event IDs in the active state.

Each ordinary device action consumes exactly its current `next_action_nonce`,
then increments it. Witnesses reject other values. These counters are scoped to
a specific delegation and enrollment. New delegations start at zero; retired
ones cannot return. Root key operations instead consume an exact management
epoch and name its current predecessor. Join generations and key identifiers
prevent replay through leave/rejoin or revoke/re-enroll cycles. Replay-relevant
counters and identity generations survive in snapshots, including necessary
tombstones for inactive identities.

### Key-management transitions

A root-signed `key_change` payload has the following shape:

```json
{
  "version": 1,
  "room_id": "!room:example.org",
  "identity_id": "<genesis digest>",
  "enrollment": "<active enrollment event ID>",
  "previous_change": "<previous key operation or enrollment ID>",
  "management_epoch": 3,
  "operation": "revoke",
  "delegation_ids": ["<compromised delegation digest>"]
}
```

The management epoch must be exactly the current value plus one. Its signature
must satisfy the active root or recovery policy for that operation. Supported
transitions are device enrollment, revocation, atomic replacement, root
succession, policy change, and recovery. The transition rules specify required
fields by operation; an ordinary device signature cannot substitute for root
permission. An authorized whole-enrollment revocation retires all its devices.

A revocation takes effect immediately after its entry in the batch. It cannot
name a past effective timestamp or retroactively invalidate a finalized entry.
Conflicting operations with the same predecessor compete for admission; the
first valid one in batch order consumes that predecessor and the other fails.
Competing pending signatures alone are not proof of malicious equivocation.

```text
batch 41:  [old-device message A]
batch 42:  [revoke old device, new-device message B]
attempt:   old-device C with old timestamp and old DAG predecessors
result:    C cannot be admitted after the revocation
backfill:  A remains valid when delivered after batch 42
```

A root-signed revocation can be relayed even when the compromised device's
server refuses it. Root management admission does not require an active
ordinary-device signature. A revocation is pending until finalized; an action
admitted before it is earlier in protocol order regardless of physical signing
time. Offline-created old-key actions have no exemption from this rule.

## Batch records and certified snapshots

### Record format

A `batch` payload is:

```json
{
  "version": 1,
  "room_id": "!room:example.org",
  "sequence": 42,
  "previous_record": "<batch 41 digest>",
  "policy_epoch": 2,
  "policy_id": "<current witness policy digest>",
  "policy_anchor": "<latest handoff digest or create-event ID>",
  "entries": ["<message A ID>", "<revocation ID>", "<message B ID>"],
  "state_root": "<post-execution state digest>",
  "handoff": null
}
```

The record ID is `H("batch", payload)`. Sequence zero names the authenticated
create event as its predecessor. Each successor increments sequence by one. The
final certificate consists of at least `q` distinct witness precommits for this
record ID at the same sequence, policy, and round. The consensus round is
outside the batch payload so the same batch can be reproposed in later rounds.

Witnesses MUST obtain all entries and required data, validate signatures,
execute every transition, and compute the advertised post-state before voting
for a non-null batch. A batch with an invalid entry is invalid as a whole.
Normal witnesses retain and serve the data they certify under the room's
retention rules; a certificate is not a guarantee of perpetual availability.

### Snapshot contents and verification

Define `state_root = H("state", state)`. The canonical state document contains
all state necessary to authorize the next event: membership and bans, power
levels and join rules, identity and active root bindings, recovery policies,
active device signing and encryption keys, management epochs, action counters,
replay tombstones, and the active witness policy. It includes state event IDs
and their retained authorization fields. It excludes witness private keys,
private consensus locks, message bodies, and unrelated implementation caches.

A fast-joining client authenticates the room's create event and initial witness
policy, verifies the witness-policy handoff chain, verifies a certified batch,
and hashes the supplied full state document. It accepts the snapshot only if its
digest equals that batch's `state_root`. Honest witnesses certify the actual
executed post-state; accepting their state attestation is an explicit use of the
same quorum fault assumption as admission.

This avoids replaying ordinary message batches. It does not provide a compact
proof for one member: without a tree the client downloads and hashes the whole
state document. Snapshot size includes retained replay metadata and can grow
with historical enrollment, not only the number of current members. A client
which independently audits every transition can still replay the full log.

A snapshot is sufficient to authorize future operations, not to reconstruct
arbitrary past authorization. Historical verification needs the event's batch
and the applicable earlier state or a quorum-certified snapshot preceding it,
plus subsequent entries up to that event. The historical user signature and
delegation remain independently checkable. An entries list supplies inclusion by
explicit enumeration; there is no logarithmic inclusion proof.

### Witness-policy handoffs

The authenticated create event fixes the initial witness keys, quorum, and
policy epoch. A change is a special handoff batch, signed under the old policy,
whose payload commits to the complete successor policy and its `state_root`. The
handoff is the last batch allowed under the old policy; the next batch must name
it as predecessor and use the successor policy and epoch. The state transition
is itself authorized under current room policy. Old-policy witnesses MUST reject
a handoff if they have already locked or finalized an incompatible batch for
that sequence.

Each handoff also references the preceding policy anchor. Clients can verify a
sequence of certified handoff payloads starting at the create event, obtain each
successor roster, and authenticate a later snapshot certificate. All batches
under a policy bind that policy's unique anchor. Clients need not fetch
intervening ordinary batches merely to authenticate roster changes; they are
relying on the old quorum's certified handoff and state attestation rather than
proving the skipped execution independently.

An old policy cannot start another successor chain after handing off. Under the
fault assumption, any quorum intersects the handoff quorum in an honest witness
whose durable state forbids that continuation. Conflicting certified handoffs
are a finality failure, not a state-resolution tie.

The fault assumption must cover historical witness keys as well as current ones.
Later compromise of enough retired keys can forge an alternative history for a
fresh client. A pinned recent checkpoint, forward-secure signing, or another
separately specified defense is needed against that long-range threat; a
roster-transition chain alone does not solve it.

### Freshness

A valid snapshot proves state at its sequence, not that it is the newest
snapshot. Clients pin their highest verified checkpoint and reject rollback. An
offline client must synchronize before claiming that a key is currently active.
Live freshness needs a separately specified quorum synchronization barrier; a
nonce signed by a single relay is insufficient. Certificate validity alone
cannot prove absence of a later revocation.

## Witness agreement

### Fault model and messages

The baseline policy has `N = 3f + 1` independent witnesses and `q = 2f + 1`.
More generally safety requires `2q - N > f`, with availability additionally
requiring enough honest reachable witnesses. Several devices controlled by one
adversary do not count as independent fault domains. A quorum can censor; it
cannot forge a required identity signature. Safety is claimed only within the
configured Byzantine bound. Liveness requires eventual timely delivery,
available proposal data, and an honest proposer with enough time to complete a
round.

For a fixed sequence and predecessor, rounds use proposer
`witnesses[(sequence + round) mod N]`, where roster order is committed in the
policy. This is rotating leadership, not a leaderless protocol. A two-phase
round uses the following signed payloads:

```json
{
  "version": 1,
  "room_id": "!room:example.org",
  "policy_id": "<policy digest>",
  "policy_anchor": "<anchor digest>",
  "sequence": 42,
  "previous_record": "<predecessor digest>",
  "round": 3,
  "phase": "prevote",
  "value": "<batch digest or null>",
  "witness_id": "<witness key digest>"
}
```

`vote` signs this payload, with `phase` restricted to `prevote` or `precommit`.
Every quorum proof contains `q` distinct matching signatures under one policy,
anchor, sequence, predecessor, round, phase, and value. Signatures from
different rounds cannot be combined into one certificate. Null votes never
finalize.

A proposer signs a `proposal` payload binding the same context, current round,
batch digest, and `valid_round` (null or an earlier round). A non-null
`valid_round` requires the complete matching prevote quorum proof for that
batch. A proposal carries the batch and all execution data separately.

### Round and lock rules

Witnesses durably maintain their votes, current round, `locked_value` and
`locked_round`, and highest verified non-null prevote proof (`valid_value`,
`valid_round`). Initially values are null and lock rounds are absent. Round
progress alone MUST NOT clear a lock. The following rules are the draft's
agreement requirements, to be implemented with an established, reviewed
round-based agreement engine before deployment:

1. A witness proposes its highest known `valid_value` with its proof when it is
   proposer; otherwise it proposes a new valid batch. It gossips newly obtained
   quorum proofs and advertises them when advancing rounds.
2. A witness prevotes at most once per round. It prevotes a fully validated
   proposer batch if unlocked, if it is the locked value, or if the proposal
   carries a valid prevote proof for that value from a round greater than or
   equal to its locked round and strictly less than the current round. Without
   an acceptable proposal by its proposal deadline, it prevotes null.
3. On seeing a current-round non-null prevote quorum, a witness records the
   proof and, if it has not precommitted in that round, durably locks that value
   at that round and precommits it. It must have validated the batch itself.
   Conflicting batches cannot both have a prevote quorum in one round within the
   fault bound.
4. A witness precommits at most once per round. If its prevote collection
   deadline expires without a suitable quorum, it may precommit null while
   retaining its lock. Learning a proof after a null precommit updates the known
   valid proof for later proposals; it does not authorize a second vote.
5. A quorum of matching non-null precommits finalizes a batch, including when
   learned after the witness advanced to another round. Finalization advances
   the sequence; it is not reversed by timeouts or later proposals.
6. A signed `timeout` binds room, policy, anchor, sequence, predecessor, and
   round under its own object type. Witnesses may sign it after their local
   round deadline. A quorum of timeouts permits advancing to the next round,
   carrying locks and valid proofs forward. Timeout signatures do not assert
   that no quorum or commitment exists. They MUST NOT authorize unlocking.

Deadlines increase across rounds. Witnesses continue processing delayed quorum
proofs and commit certificates and serve finalized records to lagging peers. A
node behind in sequence synchronizes finalized state before voting at the next
sequence. Round catch-up, deadline scheduling, and proof dissemination need
explicit implementation rules; a timeout counter by itself is not a complete
liveness protocol.

### Why timeout-only unlocking is insufficient

A quorum of timeouts does not prove absence of an earlier certificate. Some
witnesses can time out while a certificate or its constituent votes are delayed
or selectively delivered. Clearing locks based on that absence claim removes the
safety argument. Conversely, keeping every precommit lock permanent across all
rounds can stall if only a minority received the prevote proof and locked.

Locks therefore survive timeouts, but may move through verified prevote proofs
and the round rules above. Once a value has a commit quorum, at least `f + 1`
honest witnesses locked it. A first later conflicting prevote quorum would need
one of those witnesses; that witness would need an earlier conflicting prevote
proof to justify its vote. Choosing the first conflicting quorum makes this
impossible. This argument depends on honest lock persistence, fixed quorum
context, and signature non-equivocation; it is not a claim that a short custom
implementation is automatically correct.

After restart, votes and locks must be recovered before signing. Policy
transitions cannot erase outstanding locks or make old signing state reusable.
Consensus state requires model checking and adversarial scheduling tests,
including delayed certificates and changing rosters, before deployment.

## In-band encryption keys and peer channels

The initial device encryption key is root-bound in its delegation and included
in certified state. Peers with that state can authenticate the binding and
prepare ciphertext through a supported asynchronous encryption protocol without
querying a homeserver. A static X25519 public key alone is not an encryption
protocol; the selected suite must define encapsulation or key agreement,
transcript binding, key derivation, authenticated encryption, and validation.

A signed device event may carry `next_encryption_key` with suite, public key,
prekey version, and usage. It must have `rotate_own_prekey` permission and
advance the version by exactly one. Batch execution installs that key for later
entries and snapshots. The signing delegation and enrollment authenticate the
update; no root signature or server key upload is needed for every rotation.
Directly exchanged updates can be used by explicit peer policy while pending,
but they are not finalized room key state until admitted.

The baseline advertises reusable rolling prekeys. Publishing a key to every
member does not make it a one-time key: many senders may use it concurrently.
True one-time consumption needs an explicit claim/reservation protocol or an
encryption protocol designed to tolerate reuse. This document does not silently
replace one-time-prekey semantics with a shared public directory.

Rotating public keys alone does not establish forward secrecy or compromise
recovery. Those require a specified session protocol, fresh secret entropy,
appropriate ratcheting, deletion of old private keys, and explicit assumptions
about delayed ciphertext. Deleting a retired prekey may prevent decrypting late
messages addressed to it; retention policy trades delayed delivery against
exposure after compromise. HPKE, X3DH, Olm, Megolm, and MLS are not
interchangeable wire formats and retain their own security and membership
requirements.

In particular, authenticating a recipient device key does not by itself
authorize access to a room's historical Megolm keys or make an MLS Welcome
consistent with an MLS group epoch. E2EE integrations must define those rules
and bind recipient identity, device, enrollment, room, suite, and key version to
the session transcript or authenticated encryption context.

An offline peer can verify that a key was authorized at a cached certified
sequence and encrypt to it, subject to the session protocol. It cannot know that
no later revocation exists. A newly paired device can prepare encrypted traffic
immediately, but final room admission still needs its delegation and membership
to be accepted by witnesses. Cached state carries no private room secrets;
sharing those during pairing is a separate authorized transfer.

## Security and operational considerations

- **Partitions:** local pairing and document signing work offline. Peer channels
  can work without any homeserver. Final room progress requires quorum
  connectivity, which may be provided by LAN or mesh transports. Events remain
  pending when that quorum is unavailable.
- **Root compromise:** a stolen active root can exercise its powers until an
  authorized recovery transition is admitted. The protocol cannot distinguish
  the legitimate owner from an attacker holding the same key. Retained final
  history remains authorized even after recovery.
- **Cross-room revocation:** every affected room must independently admit its
  change. A root-signed multi-room statement would still have separate effective
  positions. There is no atomic global revocation.
- **Censorship and size:** alternate relays remove one server's exclusive
  control over submission. A blocking witness coalition can still halt progress.
  Bound snapshot size, batch size, proposal bytes, key counts, and dependency
  traversal. Insufficient context defers validation rather than relaxing it.
- **Witness availability:** witness quorum need not be online at every user
  device, but enough independently controlled witnesses must be reachable.
  Changing a lost quorum through an uncertified reset would abandon finality;
  recovery policy must state this risk in advance.
- **Cryptographic migration:** post-quantum or hybrid suites can follow the
  companion drafts, including [MSC00EA](00EA-quantum-sigs-e2ee.md). Suite
  changes must preserve identity succession, type separation, and existing
  certificates.

## Alternatives and scope

Causal-only revocation remains a possible different room profile, with weaker
guarantees: a signed old branch cannot be distinguished from an honest offline
writer merely by inspecting its references. Counters, timestamps, and first
observation do not remove that ambiguity.

Merkle trees and MMRs could make inclusion and partial-state proofs smaller.
They do not determine which conflicting history to finalize. The flat snapshot
and explicit entries lists intentionally trade bandwidth for simpler proof
structures. A state hash certifies integrity through witness attestation; it
does not prove execution without that trust assumption.

This is a substantial new room version, not an advisory extension to existing
Matrix rooms. It replaces causal state resolution, removes domain-origin
signatures from historical admission, and introduces batch finality. Existing
rooms and transports do not acquire these properties automatically.

## Integration work before implementation

The remaining work is to fix complete typed schemas and signing projections,
identity-to-MXID mapping, join and root-recovery authorization, redaction
commitments, and the full deterministic state document. Submission, snapshot,
handoff, historical-proof, and E2EE integration APIs need resource bounds and an
explicit live synchronization protocol.

The agreement section fixes the intended lock boundary but still requires a
reviewed implementation with complete round progression and reconfiguration
rules. Safety and liveness must be exercised under split votes, delayed proofs,
partial precommit delivery, policy changes, witness rollback, and partitions. No
deployment claim follows from the illustrative rules alone.

The initial experiment should use direct root-to-device certificates, plain
individual witness signatures, flat snapshots, and no authenticated trees. It
should demonstrate stale-branch rejection after revocation, historical backfill
without rollback, snapshot joins across witness handoffs, offline pairing, peer
transport, and rolling encryption-key updates with honest E2EE limits.

## Unstable prefix

The development prefix is `tk.nutra.msc00fb`. An experimental room version can
use `tk.nutra.sovereign-member-keys.1` after its wire format, execution rules,
and agreement implementation are specified and reviewed.
