# MSC00FB: Sovereign Member Keys and In-band Revocation

**Status:** Design draft for a future room version. `00FB` is a local draft
identifier. Wire formats below are provisional.

Users control the keys which authorize their identity and their devices. A
homeserver transports events and co-signs them; it cannot originate an action as
a user without a signature from a key that user authorized. Each room carries
the public keys and delegation records needed to verify its members' actions.
Key changes and revocations are distributed through room events.

Revocation is prospective. It must not make a previously finalized action
unauthorized, and an attacker must not be able to manufacture a supposedly
earlier action by choosing an old timestamp or old DAG predecessors.

This proposal separates two guarantees that need different mechanisms:

- **Causal authorization:** verify a signature and its delegation against the
  authenticated history of an event. This needs signatures and hash links.
- **Final authorization:** establish an irreversible ordering between an action
  and a revocation, including actions which omit the revocation from their
  declared history. This needs an agreed admission order.

The recommended profile supplies both guarantees through a certified chain of
admission batches. It requires neither a Merkle mountain range (MMR) nor an
authenticated tree over room history. Its cost is quorum availability for final
admission. A causal-only profile can remain available during partitions, but
cannot offer the same protection against retrospective branch creation.

## Relationship to existing proposals

[MSC4430: Member Keys](https://github.com/matrix-org/matrix-spec-proposals/pull/4430)
is the adjacent proposal for bringing member verification keys into room
verification. This draft develops the additional ownership, delegation,
revocation, and finality requirements. Exact wire compatibility with MSC4430
remains a review item; this draft does not assume that its field names or key
ownership rules match those of MSC4430.

Relevant proposals present in this repository include:

- [MSC1756: Cross-signing](1756-cross-signing.md), for the existing master,
  self-signing, and device-key hierarchy. Cross-signing trust alone does not
  make a key an authorizer of room PDUs.
- [MSC4499: Key caching](4499-key-caching.md), for hardening existing server
  keys. It remains relevant to legacy rooms and federation transport.
- [MSC4242: State DAGs](4242-state-dags.md), for deriving authorization context
  from authenticated state history.
- [MSC00C3: Quorum-certified governance](00C3-quorum-certified-governance.md),
  for durable signing locks and explicit quorum assumptions. Final admission
  here covers user actions as well as key-management operations.
- [The creator-majority finality draft](00FA-WIP-dag-finality-majority-creators.md),
  for the related goal of closing historical branches. A majority of mutable
  endorsements is not sufficient for this draft's Byzantine finality claim.
- [MSC4511C](4511-c-merkleized-room-version-upgrade.md) and
  [MSC4500](4500-state-accumulators.md), for optional proof and synchronization
  optimizations. Neither is required for the initial construction.

## Identity and key hierarchy

### Account root

An account has a signing root controlled by its owner. Its initial identity
identifier is a content address of its genesis document:

```text
identity_id = base64url(SHA-256(
  "tk.nutra.msc00fb.identity.v1\0" || canonical_json(genesis)
))
```

The genesis document contains a version, root public key and algorithm, random
nonce, and explicit recovery policy. It excludes signatures and `identity_id`
from its own hash input. Every public key identifier similarly commits to its
algorithm and exact public key bytes; operator-selected key labels are hints.
Encodings use unpadded base64url and Matrix Canonical JSON.

An MXID is a discoverable account address. Binding an MXID to this identity is
recorded at enrollment and remains distinct from proof of control of the
identity. A homeserver cannot replace an enrolled root by serving a new key
under the same MXID. First contact still needs a trust decision: an in-band
self-signature proves possession, not that a stranger is the intended person.

Root rotation preserves `identity_id` through a verified succession chain from
genesis. The active root signs its successor and the successor proves possession
of its private key. If the old root is unavailable, only the recovery policy
already committed in the identity chain can authorize continuity. An unrelated
replacement root constitutes a new identity.

### Delegation

The usual authority path is:

```text
account root -> room administration key -> room device signing keys
```

The root may authorize a room administration key to enroll and revoke device
keys, while keeping root succession and recovery under separate authority.
Devices generate and retain their own private keys. A device can itself have a
local root and rotate operational keys beneath it; its authority to act as the
account still comes from the account's delegation.

Each signed delegation names the identity, exact room ID, membership enrollment,
parent delegation, public key, permitted operations, and whether further
delegation is permitted. Descendants MUST only narrow scope and permissions.
Room bindings use the immutable room ID, not an alias or name.

Room keys SHOULD be generated independently. A public counter is a version
number, not a secret and not a cryptographic key. Deriving room secrets from a
master secret is optional and requires a separately specified derivation scheme
which does not expose the master when a room key is compromised.

## In-band enrollment

A self-join membership event carries the following conceptual extension:

```json
{
  "tk.nutra.msc00fb.member_keys": {
    "version": 1,
    "identity_id": "<genesis digest>",
    "enrollment_nonce": "<random nonce>",
    "genesis": "<genesis document>",
    "identity_chain": [],
    "room_delegation": "<signed delegation with public key>",
    "device_delegations": ["<signed device delegation with public key>"],
    "initial_key_epoch": 0
  }
}
```

The example abbreviates embedded documents as strings; a wire specification will
define them as typed objects. The account signs the join's authorization payload
and the room key proves possession. That payload includes room ID, sender,
identity ID, enrollment nonce, membership content, and state references. The
membership event ID then identifies the enrollment for subsequent events. The
nonce lets the join's delegations bind this enrollment without referring to the
join's own event ID and creating a hash cycle.

Invites and third-party kicks do not require the target's signature. They
require the acting member's signature and ordinary room authorization. An
invitation does not enroll a root on behalf of its recipient.

Rejoining starts a new enrollment. Old delegations do not silently reactivate.
The room verifies both ordinary membership authorization and the identity
binding; possession of an identity key alone does not grant room access.

All public keys, signatures, succession records, and enrollment proofs necessary
for verification MUST be available through room replication. Hash references are
permitted when the referenced objects are retrievable as room proof material.
Missing objects make validation incomplete; a verifier MUST NOT substitute a
notary answer or the homeserver's current device list.

Key-management records MUST survive redaction in the adopting room version.
Backfill and join responses MUST include the relevant enrollment, key changes,
and admission proofs, including records which are no longer current state.
Retention policy cannot remove these proofs while retaining claims of
independent verification for the affected events.

## Signing user actions

Every authored event references its enrollment event, device delegation, and key
epoch. Its user signature binds those references and all authorization- relevant
event fields, including its body, sender, room, and causal references. Both user
and server signatures are excluded from the signing projection. The room version
fixes that projection and domain separation; an implementation MUST NOT let the
sender choose which fields the user signature covers.

The server adds its co-signature using the same fixed event projection. Server
verification keys used for room co-signatures must also have an authenticated
in-band binding and prospective lifecycle. A transport TLS identity or a notary
lookup cannot substitute for that binding. The room-version integration must
specify this binding, including the room creator's bootstrap key.

User authorization and server co-signature validation are independent checks. A
server signature cannot repair a missing user signature, extend a delegation, or
reset an identity. Conversely, a user signature does not bypass membership,
power levels, bans, or the room's admission policy.

Client signatures are verified by clients as well as servers. A compromised
homeserver may withhold an event or refuse to co-sign it; it cannot change its
signed contents or forge another action as the user.

## Key changes and revocations

An identity's room key state advances through an explicit chain:

```json
{
  "type": "tk.nutra.msc00fb.key_change",
  "state_key": "<identity_id>",
  "content": {
    "enrollment": "$join_event",
    "previous": "$previous_key_change_or_join",
    "epoch": 3,
    "operation": "revoke",
    "delegation_ids": ["<compromised device delegation digest>"]
  }
}
```

A change MUST increment the previous epoch by exactly one and must be signed by
a key authorized to perform that specific change. Revoking a delegation also
revokes all authority derived through it. A device does not acquire the right to
revoke its parent or siblings merely by signing ordinary messages.

Supported operations are enroll, revoke, replace, root succession, and identity
recovery under the precommitted recovery policy. Replacement is atomic: its
single transition retires the old authorization and installs the new one.
Whole-enrollment revocation disables all of its device delegations.

Neither the signed timestamp nor a claimed `effective_from` date determines
effectiveness. An integer epoch prevents accidental rollback along a verified
chain; it does not select between two signed successors of the same parent.
Conflicting successors are equivocation evidence and require the admission
mechanism below. Implementations MUST NOT select the highest advertised epoch
without verifying its predecessor chain and admission.

A key change may be relayed by any server or member. The lifecycle operation's
authority comes from the identity signature; its carrier does not gain the right
to change its contents. The adopting room version must provide a deduplicated
submission path for revocation records so that the compromised device's
homeserver is not their sole delivery route. Rate limits and object size bounds
still apply.

## Causal revocation and its limit

In a causal-only profile, an event whose authenticated authorization context
includes a revocation cannot use the revoked delegation. An earlier event
remains verifiable against its own context. Concurrent events may still use the
delegation under the room version's explicit concurrency policy.

This rule cannot distinguish an event created during an honest partition from
one created after revocation with deliberately stale predecessors. A key thief
can copy an old epoch and sign a new event on an old branch. Hash links prove
the references that were included; they do not prove what the signer omitted.
First-seen policies make this decision receiver-dependent.

Consequently, causal-only rooms MUST NOT claim irreversible revocation or
protection against retrospective admission. State DAGs improve the integrity of
declared context but do not remove this limit. An MMR or another Merkle
structure would not establish the missing agreement either.

## Recommended profile: certified admission batches

### Witnesses and bootstrap

The room create event fixes a witness policy and initial witness public keys.
Witnesses are independently controlled signing principals; room members can
delegate this role to their devices or explicitly chosen services. Counting
several devices controlled by one adversary as independent witnesses does not
provide the assumed fault tolerance. Homeservers remain carriers and co-signers,
and acquire no account authority from hosting a witness.

For `N` witnesses, threshold `q`, and at most `f` Byzantine witnesses, safety
requires `2q - N > f`. The familiar choice is `N = 3f + 1`, `q = 2f + 1`. An
ordinary majority has a weaker fault assumption and MUST NOT be presented as
satisfying this Byzantine bound.

The create event and witness policy form the initial trust anchor. They require
an explicit creator identity signature and include its public verification
material. As with any room join, authenticating the intended room is a separate
trust decision. This document's authority model does not bootstrap identity from
an unauthenticated server assertion.

### Ordered records

A certified record contains:

```json
{
  "version": 1,
  "room_id": "!room:example.org",
  "previous_record": "<previous record digest>",
  "sequence": 42,
  "witness_policy": "<active policy digest>",
  "entries": ["$message_A", "$device_revocation", "$message_B"]
}
```

Its identifier is SHA-256 over a domain-separated canonical payload, excluding
its identifier and signatures. The certificate consists initially of distinct
witness signatures over that digest. No aggregate signature scheme is needed.
The genesis record names the create event as its predecessor and has sequence
zero. Later records increment sequence by exactly one.

These records are separate from the room PDUs they admit. A PDU is signed and
hashed before admission, so its event ID MUST NOT depend on the certificate
which will later list that ID. A certificate can be disseminated through a room
proof object or later carrier event. Verification uses the record payload and
certificate, not the carrier's arrival time or DAG position.

Witnesses check the complete batch in its listed order against the preceding
certified state. A referenced PDU's required causal and authorization
dependencies must be admitted in earlier records or earlier entries of the same
batch, with the create event as the bootstrap exception. Dependencies which
affect authorization cannot be hidden in an unadmitted old branch.

Each entry must pass its user and server signature checks, its causal room
authorization, and authorization against the certified state at that entry. A
key change updates that state for subsequent entries. Admission is unique: an
event ID already admitted cannot be reintroduced at a different position.
Invalid or incomplete entries prevent certification of the proposed batch.

The profile covers **all authored room events**, including membership and other
authorization-changing state. Certifying only revocations while allowing
uncertified old-key messages to become final would leave the retrospective
admission problem unsolved. Batched admission avoids a consensus round per
message, although it does not eliminate the coordination cost.

### Agreement and durable locks

Honest witnesses MUST NOT finalize conflicting records for the same predecessor
and MUST persist protocol locks before issuing signatures. A threshold
certificate has finality only under the configured fault assumption and the
agreement protocol's locking rules.

A minimal experiment may lock one proposal per predecessor permanently. That has
a simple safety argument but can stall if honest signatures split among
proposals. A production profile needs a specified Byzantine agreement protocol
with rounds, proposal selection, lock transfer, and view changes; it MUST NOT
unlock merely on timeout. Defining and implementing that protocol is an open
item for this draft, not a guarantee supplied by an array of signatures.

Witness policy changes require an ordered transition certified by the old
policy. The successor policy applies only after that transition. A new policy
cannot rewrite earlier records or certify an alternative successor to an old
record. Restarts must restore durable locks; rollback of witness signing state
can violate the fault assumption.

### Effect of revocation

Final authorization is determined by certified admission position:

```text
record 41:  [old-device message A]
record 42:  [revoke old device, new-device message B]
attempt:    old-device message C with timestamp and DAG refs from record 40
result:     C cannot obtain valid admission after the revocation
history:    A retains its authorization and signature proof
```

If message A is delivered after record 42 but proves admission in record 41, it
is valid historical replication. If message C has no prior admission proof, an
old timestamp, old key epoch, or old predecessor list cannot make it historical.
Adding a later branch does not change the ordered entries in a certified record.

A revocation submitted to one node is pending until admitted. If a competing
action is admitted before it, that action precedes the effective revocation.
This is protocol order, not a claim about physical creation time. After the
revocation is final, the old delegation cannot authorize another final event.
Already admitted events remain authorized; moderation can still redact their
content without changing that historical authorization result.

### Verification, offline devices, and freshness

A verifier receives genesis, identity and delegation chains, relevant PDUs, and
the admission-record chain from its trusted anchor. It checks hashes,
certificates, witness-policy transitions, ordered state changes, and event
signatures. Public verification material travels with room history.

Without an authenticated tree, a verifier must process the intervening ordered
entries to reconstruct state. Locally trusted snapshots may accelerate restarts;
a fresh verifier cannot accept an arbitrary snapshot merely because a server
labels it current. Succinct state or history proofs are future work.

A valid old prefix proves historical authorization. It does not prove that no
later revocation exists. Clients persist their highest verified record and
reject rollback below it; a new or long-offline client must synchronize before
claiming current authorization. A fresh challenge answered by a quorum can
provide a synchronization barrier, but requires an explicit protocol and live
witnesses. Offline proofs alone cannot prove current absence of revocation.

During a partition, events may be displayed as **pending** subject to client
policy. They are not final until admitted. An offline device synchronizes key
state before submission; an event made with a subsequently revoked delegation
may be refused even if its author says it was written earlier. Preserving final
history therefore costs availability for disconnected writers.

## Security and operational considerations

- **Master compromise:** an attacker holding the active root can exercise its
  permissions until a permitted recovery transition is admitted. Revocation
  preserves prior final history; it cannot identify which past signatures were
  made by the legitimate person.
- **Recovery:** loss of every authorized recovery key means loss of continuity.
  Server password resets cannot silently create a replacement cryptographic
  identity. Recovery policy weakening is itself an authorized, ordered change.
- **Cross-room propagation:** each room has its own effective revocation point.
  One root-signed statement may target multiple explicit enrollments, but every
  affected room must independently admit it. This draft promises no atomic
  global revocation across rooms.
- **Censorship:** alternate relays reduce dependence on one homeserver. A
  blocking witness coalition can still halt admission; signatures cannot force a
  service to participate. Witnesses cannot forge user consent, but can deny
  availability.
- **Privacy:** publishing a common account root or identity ID across rooms
  links those memberships. Independently generated room keys do not hide that
  linkage if the public delegation exposes the common root. Unlinkable
  delegation would need a separate credential design.
- **Resource limits:** bound delegation depth, key counts, batch size, proof
  bytes, and history traversal work. Missing proofs defer validation; resource
  limits cannot justify accepting an unverified key or certificate.
- **Cryptographic suites:** an initial profile can use Ed25519 signatures and
  SHA-256 identifiers. Post-quantum or hybrid suites may be specified using the
  companion drafts, including [MSC00EA](00EA-quantum-sigs-e2ee.md). A suite
  transition must preserve identity succession and admitted history.

## Alternatives

### Only commit the latest device list in room state

This makes keys discoverable in-band but does not by itself establish the
authority of the publisher, retain old proofs, or order revocation against an
event deliberately created on stale state. Explicit delegations and historical
admission proofs address those separate requirements.

### Counters, wall-clock expiry, or first observation

Counters help detect rollback within a chain but allow conflicting chains.
Timestamps and expiry require additional clock assumptions and do not prove
creation time. First observation can be useful local policy, but different
receivers observe different orders. None supplies shared final authorization.

### Merkle trees or MMRs

These structures can compress inclusion or append-only consistency proofs. They
do not determine who can choose a root, which conflicting root wins, or whether
a revocation was withheld. The first implementation uses explicit hash-linked
batches and accepts linear catch-up work. Proof compression can be added after
the authority and agreement rules are fixed.

### Certify only privileged operations

The narrower scope in MSC00C3 may be sufficient for governance. This draft's
stronger claim about every old-key action requires ordering every final action
relative to revocation, either through the proposed admission batches or an
equivalent admission mechanism. A room choosing the narrower scope must also
state the weaker guarantee for ordinary messages.

## Room-version integration and open questions

This draft requires a new room version: it changes event authorship checks,
key-management authorization, redaction retention, and final admission. Legacy
rooms cannot acquire these properties by treating the extension as advisory.

Before implementation, the adopting specification must settle:

1. Exact signing projections, typed delegation and recovery objects, signature
   encodings, key identifiers, and content hashes.
2. Mapping between MXIDs, stable cryptographic identity, membership state keys,
   and migration from existing cross-signing roots. Existing roots require
   explicit consent for their new room-signing role.
3. In-band server co-signature key bootstrap, rotation, and revocation, without
   requiring a notary for historical event verification.
4. A complete agreement protocol and durable witness-state requirements,
   including policy transitions and recovery after witness loss.
5. The enrollment and revocation submission APIs, proof replication, join and
   backfill formats, and practical resource bounds.
6. How certified authorization and causal state resolution compose for each
   state event type; neither can silently override a failed check in the other.
7. A client-visible distinction between pending and final events, and the
   synchronization protocol required to claim a key is currently active.

The initial implementation should exercise a small room with independently
controlled member witnesses, plain individual signatures, explicit admission
lists, and no tree commitments. Its core scenarios are a revoked device creating
a stale branch, delayed delivery of already admitted history, conflicting key
successors, witness restarts, and loss of quorum during a partition. These
scenarios must preserve final authorization while exposing the expected loss of
admission availability.

## Unstable prefix

The development prefix is `tk.nutra.msc00fb`. Event names and fields in this
draft use that prefix. An experimental room version can use
`tk.nutra.sovereign-member-keys.1` once its wire format and agreement protocol
are specified. Deployment is premature while the integration items above remain
unresolved.
