# MSC00DD: Lineage-scoped room upgrades

> **Status:** draft design document. This is not yet an MSC and does not claim consensus. It consolidates a 2026-10-27
> design discussion and a later security review. It deliberately records rejected variants so that the reasons for the
> current shape are visible.

## Summary of verdicts

<!-- markdownlint-disable MD013 -->

| Idea                                                  | Verdict                                                                                                              |
| ----------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| Replace `room_id` with `lineage_id` in event identity | **Unsafe.** Breaks epoch isolation and enables intra-lineage replay.                                                 |
| Keep `room_id` and add a signed `lineage_id`          | **Necessary, not sufficient.** Bounds replay to the epoch; still needs upgrade authorization.                        |
| Frozen predecessor state carryover                    | **Best path for upgrades.** Requires a portable state commitment and an epoch-dominance rule in State Resolution v2. |
| Domain batch membership attestation                   | **Not recommended.** Redundant with state carryover and incompatible with MSC00FC's per-device guarantees.           |
| Re-anchor envelopes for merges                        | **Viable only with an inclusion proof.** A bare `proof_of_predecessor` allows historical cherry-picking.             |
| 00DC storage changes                                  | **Ship first.** Real I/O and rollback win; no wire-level event reduction.                                            |

<!-- markdownlint-enable MD013 -->

## Introduction

A Matrix room upgrade is currently a migration to a _new room_, not the next epoch of the same conversation. The
successor gets a new `room_id`, a new `m.room.create`, and new copies of the predecessor's state. Every member must join
again. For a large room this is a burst proportional to room size: state events, membership events, federation traffic,
and — with cryptographic identity proposals such as [MSC00FC](00FC-self-certifying-identities.md) — device
co-signatures.

This draft explores a **lineage-scoped** upgrade model. An upgrade preserves a stable cryptographic identity for the
conversation, carries the predecessor's resolved state across the boundary under a portable commitment, and lets the
successor begin from that state instead of replaying it. The same primitives could later support deliberate room merges.

The central claim is deliberately narrow:

- Storage-level changes can make each event cheap, but they **cannot** remove the requirement to create new events in a
  new room.
- Wire-level changes can make the upgrade itself cheap, but only in a new room version, and only if the successor's
  initial state is verifiable rather than merely asserted by one server.

## Background

### The current upgrade lifecycle

[MSC1501](1501-room-version-upgrades.md) defines the upgrade model:

1. An administrator calls `POST /_matrix/client/v3/rooms/{roomId}/upgrade`.
2. The server creates a new room with a new `room_id`.
3. The new room's `m.room.create` contains a `predecessor` field pointing to the old room.
4. The old room receives an `m.room.tombstone` pointing to the new room.
5. The server replicates selected state (power levels, join rules, topic, and so on) into the new room.
6. Every member joins the new room again.

The important property is that the predecessor's state is **re-created as new events** in the successor. It is not
referenced. A predecessor join event does not authorize anything in the successor.

### The three locks that prevent event reuse

The cost is not caused by `origin_server_ts` or `depth`. Both are cheap metadata in isolation. The real locks are:

1. **The replay lock (`room_id`).** `room_id` is part of every event's signed canonical JSON and therefore part of its
   event ID. Without that binding, an event signed in one room could be replayed into another. In room versions that
   derive `room_id` from the create event, the room identity is also cryptographically bound to the create event.
2. **The signature lock.** An old event cannot be rewritten with a new `room_id`: changing a single byte invalidates the
   sender's signature. A server cannot re-sign on behalf of a user whose key it does not hold.
3. **The auth-DAG lock.** Every event names its `auth_events`. In a new room, those event IDs do not exist unless the
   new room explicitly acknowledges the predecessor's auth graph.

A design that reuses events must change protocol rules so that old events become _legally meaningful_ in the successor.
It cannot forge or mutate the old events.

### The cost today

For a room with $S$ members and $H$ homeservers, a full upgrade produces roughly:

- one new state event per replicated state key;
- one membership event per member (or more, with device co-signing);
- a federation backlog proportional to the number of events, not to the number of servers;
- on delta-chain storage engines, repeated full-state snapshot rewrites during the re-join wave.

[00DC](00DC-hamt-optimization.md) removes the snapshot cliff and makes each append cheap. It does **not** reduce the
event count, the authorization work, or the federation burst.

## Design goals and non-goals

### Goals

- Make an upgrade transition cost $O(1)$ or $O(\Delta)$ in state size rather than $O(S)$.
- Avoid re-issuing membership events for members whose membership has not changed.
- Preserve authorization, bans, power levels, moderation state, and room metadata across the boundary.
- Make the transition verifiable: a server should not have to trust a single homeserver's assertion about the
  predecessor's final state.
- Allow an operator to roll back a failed upgrade without replaying the room.
- Keep the door open for explicit, consented room merges.

### Non-goals

- Changing the behaviour of existing rooms or existing room versions.
- Hiding the upgrade from clients or servers that do not understand the new room version.
- Automatic or silent merging of arbitrary rooms.
- Removing `room_id`. The per-epoch routing identifier remains necessary for replay separation, federation routing, and
  event identity.
- Carrying the predecessor's timeline into the successor's DAG. State carryover and timeline stitching are separate
  problems.

## Design space

### Storage-level relief: MSC00DC

[MSC00DC](00DC-hamt-optimization.md) replaces delta chains with a persistent 32-way HAMT. Each state append writes
$O(\log_{32} S)$ nodes instead of amortized full snapshots. Because roots are immutable and persistent, the predecessor
root can remain pinned for rollback.

This is already documented and is the correct first step. It is storage-only:

- It flattens the disk-write spike.
- It makes rollback a root-pointer swap.
- It does **not** reduce the number of wire events.
- It does **not** make the successor's state the predecessor's state. Replicated entries are still new events with new
  event IDs.

#### The contradiction to avoid

It is tempting to write that an upgrade "seeds the successor from the predecessor's HAMT root" and then also write that
every successor event is new. Both cannot be true at once under MSC1501.

- **Under MSC1501 today:** the successor starts nearly empty. Seeding its state map with predecessor event IDs would
  inject events from another room into the new room's auth graph. A carryover-anchor-scoped `structural_key` also shares
  no nodes, because every leaf value is a new event ID. The real 00DC wins are burst smoothing and abort-by-root-pin.
- **Under a future event-reuse room version:** the successor's state map may retain `(type, state_key) -> $old_event_id`
  at genesis. Only then does an $O(1)$ copy-on-write root pointer and a carryover-anchor-scoped `structural_key` become
  physically real, because the leaves are now identical.

The rest of this document is about the second case. 00DC should state the split explicitly whenever it discusses
upgrades.

### Stable lineage identity

The first wire-level primitive is a stable `lineage_id` that survives upgrades.

- The **anchor room** is the first room in the lineage.
- `lineage_id` is the anchor room's `room_id`, or a hash committed by the anchor create event.
- Every event in a lineage-aware epoch carries both:
  - `room_id`: the current epoch's routing identifier; and
  - `lineage_id`: the stable family identifier.
- `room_id` remains part of the signed event and event ID. This preserves cross-room replay separation. `lineage_id` is
  an additional, signed binding that lets the successor recognize events from earlier epochs.
- The successor's `m.room.create` records the immediate predecessor, the lineage, and an epoch counter.

#### The unsafe variant

Do **not** simply replace `room_id` with `lineage_id` in event identity. That breaks epoch isolation:

- Rooms often upgrade precisely to escape broken power levels, compromised admins, or old rules.
- If Alice signed a `join` or `m.room.power_levels` PDU over `lineage_id` in epoch 1 and later left or was demoted, an
  attacker could try to replay that old PDU in epoch 2.
- Her signed `auth_events` still name epoch-1 event IDs, so the replay is not free, but a design that treats old PDUs as
  ordinary timeline events makes the attack surface much larger than it needs to be.

Keeping both identifiers is safer: old events remain bound to their original epoch, and the lineage is what grants
continuity. An old PDU is legal in the successor only as **frozen initial state** committed by the successor's create
event, never as a new timeline event.

`lineage_id` alone is not authorization. A malicious server can copy a `lineage_id` into a fake successor. The upgrade
must be authorized by the predecessor's power levels, and the chain must be verifiable.

### Frozen predecessor state carryover

Instead of replaying membership and state as new events, the successor can begin from a commitment to the predecessor's
resolved state.

Sketch:

```json
{
  "type": "m.room.create",
  "sender": "@ops-admin:example.org",
  "state_key": "",
  "content": {
    "room_version": "tk.nutra.molt.12",
    "lineage_id": "!genesis:example.org",
    "predecessor": {
      "room_id": "!old:example.org",
      "event_id": "$upgrade_event",
      "state_lthash": "base64:...",
      "state_lthash_profile": "lthash16-blake3-v1",
      "state_digest": "blake3:...",
      "state_digest_key": "!old:example.org",
      "state_digest_profile": "mthn-blake3:v1",
      "epoch": 1
    },
    "creators": ["@alice:example.org"]
  }
}
```

`tk.nutra.molt.12` is an unstable placeholder room version, not a registered Matrix room version. It uses Room v12
authorization semantics plus the MSC00DD lineage rules.

`state_lthash` and `state_digest` are different commitments. `state_lthash` is the homomorphic LtHash16 digest used for
whole-map verification. `state_lthash_profile` selects the accumulator algorithm and is `lthash16-blake3-v1`, the
[MSC4500](./4500-state-accumulators.md) primary `lthash16-blake3-v1` profile. `state_digest` is the canonical
BLAKE3-keyed `MTHN\x01` CHAMP Merkle root selected by `state_digest_profile` (`mthn-blake3:v1`), used for per-key
inclusion and non-inclusion proofs. Each profile describes only its own commitment: `state_lthash_profile` does not
describe the Merkle root, and `state_digest_profile` does not describe the LtHash lattice. They can therefore change
independently. An unknown profile is a hard checkpoint-verification failure; unlike MSC4500's advisory transaction
digests, a lineage commitment MUST NOT skip verification merely because a verifier does not recognize the profile.

`content.creators` is the complete, canonically sorted creator set for the successor. The create `sender` is not
implicitly a creator: in this example `@ops-admin:example.org` is an authorized administrator executing the upgrade,
while `@alice:example.org` is the sole creator. If the sender is also a creator, their MXID MUST appear in the list. The
sender does not choose the set; it MUST equal the predecessor's authorized creator set (see below).

The new room begins with the predecessor's resolved state. A server that needs to know whether `@alice:example.org` was
joined can verify an inclusion proof against the state commitment instead of replaying a join event.

The commitment covers $S_{\text{pre}}$, the predecessor's resolved state at the checkpoint, excluding
`(m.room.create, "")`, `(m.room.tombstone, "")`, and `(m.room.upgrade, "")`. The successor's post-create state is

$$
S_{\text{pre}} \cup \left\{(\texttt{m.room.create}, \texttt{""}) \mapsto \$\texttt{create\_new\_event\_id}\right\}.
$$

The create event cannot commit to a state map that contains its own event ID. The checkpoint is taken before
`$upgrade_event`, so excluding the upgrade state entry is defense-in-depth against an earlier or aborted upgrade, not a
way to remove the current upgrade event from its own checkpoint.

The lineage room uses `content.creators` as the complete set of users with MSC4289 creator privilege. This deliberately
differs from Room v12's $\left\{\texttt{create.sender}\right\} \cup \texttt{content.additional\_creators}$: an upgrade
executor may send the successor create event without becoming a creator, and the set may be empty. Bob's ordinary
membership, if any, is independently carried in $S_{\text{pre}}$; membership alone does not make Bob a creator.

The `m.room.upgrade` event MUST commit to the complete successor creator set, and the successor create event MUST carry
exactly that set in `content.creators`. The set is determined by the predecessor's authorized set, not negotiated by the
upgrade sender. For a Room v12 predecessor, the predecessor set is its create sender together with
`content.additional_creators`; the successor set MUST equal it exactly. A creator or power-level administrator MUST NOT
add or remove anyone during an upgrade. Creators may change only under a separate protocol defining co-authorization.

A fresh epoch-0 anchor has no predecessor and MUST specify its creator set explicitly (which MAY be empty). A lineage
room created by upgrading a pre-v12 room also has a predecessor, but that room version has no MSC4289 creator set, so
there is no authoritative predecessor set to carry forward. The initial `content.creators` list MUST NOT be accepted
from the upgrade sender under ordinary upgrade authority: a sender could name accounts they control and mint `+∞`
creators, which is a Sybil self-grant. Initializing the set therefore requires a defined rule, such as starting from
empty and leaving legacy administrators with their carried-over power levels, or authorizing entries under a separate
co-authorization protocol. This is an open governance question (§ Open questions). Until it is settled, implementations
SHOULD initialize the set to empty (or refuse the upgrade) rather than infer it from the sender.

The upgrade event MUST still meet at least the predecessor's configured `m.room.tombstone` power level, but that
threshold authorizes the upgrade only, not the minting of new `+∞` creators. Resolve the threshold from
`events["m.room.tombstone"]` when present and otherwise `state_default`; it is not a fixed 100 or 150. The create sender
does not gain creator privilege merely by authoring the event.

This is the best path for upgrades, but it has two hard requirements, both specified in
[State Resolution and event fields](#state-resolution-and-event-fields):

- a portable state commitment (`state_lthash` plus a canonical Merkle/Prolly/CHAMP digest); and
- an epoch-dominance rule that keeps inherited state from outranking native events.

The full mechanics are not repeated here. Trap A covers `origin_server_ts`, Trap B covers inherited `auth_events`, and
Trap C covers the portable commitment versus the local HAMT root.

### Domain batch membership attestation

For a room with $S$ members across $H$ homeservers, most re-join events are generated by a small number of servers. A
new room version could allow a server to attest to the membership of its own users in one event:

```json
{
  "type": "m.room.batch_membership",
  "state_key": "matrix.org",
  "content": {
    "membership": "join",
    "members": ["@alice:matrix.org", "@bob:matrix.org"],
    "predecessor": "!old:example.org",
    "predecessor_state_digest": "blake3:..."
  }
}
```

Auth rules would require the sender's domain to equal `state_key`, every listed member's domain to equal `state_key`,
and each member to have been joined at the predecessor checkpoint.

**Verdict: not part of the recommended path.** The review identified two problems:

- **It violates MSC00FC's zero-trust custodianship.** 00FC exists so homeservers cannot mint memberships without a live
  user device key. A server-signed batch makes the predecessor state proof do the real security work while the batch PDU
  still mints a new event ID and destroys HAMT leaf sharing.
- **It is redundant with frozen-state carryover.** If the successor already inherits the predecessor's state map,
  unchanged members need no membership event at all. Batch attestation only helps if state carryover is unavailable.

It may still be worth specifying later for rooms that cannot adopt state carryover, but only after reconciliation with
00FC's device co-signing rules.

### Re-anchoring and multi-predecessor merges

Merging two existing rooms is harder than upgrading one because there is no single `m.room.create` that both rooms
already recognize.

Two models:

- **Survivor plus re-anchor envelopes.** Room A survives. Room B is tombstoned into A. Events from B are wrapped in an
  `m.room.reanchor` event in A:

  ```json
  {
    "type": "m.room.reanchor",
    "content": {
      "source_room": "!room_b:server",
      "source_event_id": "$...",
      "inner_event": { "...": "original unmodified event" },
      "source_state_digest": "blake3:...",
      "inclusion_proof": ["..."],
      "merge_authorisation": "$merge_event_id"
    }
  }
  ```

  The inner event keeps its original signature. Auth checks verify that the inner event is valid in the source room,
  that it is included in the source room's terminal state commitment, and that the source room is linked to the target.
  The outer event establishes causal placement in A; the inner event's timestamp is preserved for display.

- **Multi-predecessor create.** A new room M is created with an `m.room.create` that references both A and B, including
  their final state commitments. Both old rooms are tombstoned. State conflicts are resolved by an explicit priority
  order or a deterministic policy.

#### The cherry-picking attack

A bare `proof_of_predecessor: $tombstone` is not enough. A malicious admin can wrap a _superseded_ event from years ago
— before Eve was demoted or Charlie left — and claim it is part of the merge. The proof only shows that Room B was
tombstoned into A; it does not show that the wrapped event is part of B's terminal state.

The fix is a Merkle inclusion proof against the source room's terminal state commitment, plus a merge authorization
signed by both rooms' administrators. The inclusion proof must cover the `(type, state_key, event_id)` entry, not just
the event body.

Multi-predecessor is cleaner on the wire but requires every participating server to understand the new room version.
Re-anchoring is more incremental but introduces a wrapper event and a second validation path. Both need explicit merge
authorization.

## Proposed composition

This draft is best read as a phased programme, not a single all-or-nothing change.

### Phase 0: storage-only

Ship 00DC's persistent HAMT and root pinning. No protocol change. This gives:

- flat write cost during the re-join wave;
- cheap rollback to the predecessor root;
- a foundation for a wire-verifiable state commitment later.

### Phase 1: lineage rooms

A new room version adds:

- `lineage_id` and `epoch` to event identity, while keeping `room_id`;
- `predecessor.state_lthash` / `predecessor.state_lthash_profile`, `predecessor.state_digest`, and the public
  `predecessor.state_digest_key` / `predecessor.state_digest_profile` in `m.room.create`;
- a three-event upgrade handshake (`m.room.upgrade` in the predecessor, the successor `m.room.create`, and a separate
  publication `m.room.tombstone` in the predecessor);
- frozen-state carryover for membership and replicated state;
- an epoch-dominance rule in State Resolution v2.

The predecessor's timeline remains in the predecessor. The successor starts with state, not history. Clients continue to
stitch timelines across the `predecessor` link.

### Phase 2: merge extensions

Add re-anchor envelopes or multi-predecessor create, with explicit merge authorization, inclusion proofs, and a conflict
policy. This is likely a separate MSC because the authorization and state-resolution questions are distinct from
upgrade.

## Upgrade handshake

A safe upgrade needs both sides of the boundary to agree.

1. **Freeze.** An administrator requests an upgrade. The predecessor is frozen at a checkpoint: a specific event ID and
   resolved state commitment.
2. **Attest.** Participating servers attest to the checkpoint, or the room's existing finality mechanism produces a
   checkpoint. Single-server rooms may use the server's own signed checkpoint. Before attesting, a server MUST verify
   that the checkpoint covers every predecessor forward extremity it knows, or that the checkpoint was finalized by
   quorum or another specified mechanism. When it holds the predecessor DAG, it MUST also verify that deterministic
   State Res over `DAG(checkpoint_event_id)` produces the committed `state_lthash`. A server holding an unmerged join,
   invite, or other conflicting tip MUST refuse to attest and force a fresh checkpoint after the branch is merged.

   A matching hash or inclusion proof only shows that a snapshot equals the commitment. The attestation step is what
   establishes that the commitment represents the correct resolved predecessor state.

3. **Authorize.** An `m.room.upgrade` state event (`state_key: ""`) is sent in the predecessor directly on top of the
   checkpoint state. No state-mutating events may occur between the checkpoint event (Step 1) and `$upgrade_event`;
   `$upgrade_event`'s state-before MUST equal the checkpoint state. The sender MUST pass the predecessor's auth rules,
   and the required power level MUST be at least the configured `m.room.tombstone` threshold. The event contains:
   - the new room version;
   - `lineage_id`;
   - `epoch`;
   - the checkpoint event ID and state commitment;
   - the explicit complete successor creator set.

   It MUST NOT contain the successor room ID. Under MSC4291 the successor room ID is the hash of the successor's
   `m.room.create`, and `$upgrade_event` is the hash of this event. Including both IDs would be a circular hash
   dependency.

4. **Create.** The successor `m.room.create` references the predecessor, `$upgrade_event`, the lineage, the state
   commitment, and the creator set. Hashing this event yields the successor room ID.
5. **Publish.** The predecessor receives an `m.room.tombstone` with `replacement_room` set to the successor room ID and
   `upgrade_event_id` set to `$upgrade_event`. The tombstone MUST be a separate event from `m.room.upgrade`, because it
   publishes the successor room ID that did not exist when the upgrade event was signed.
6. **Verify.** Clients and servers verify the chain: predecessor power levels authorized the upgrade, the checkpoint
   passed both checks from Step 2, the state commitment matches the checkpoint, and the lineage is unbroken. Any
   mismatch means the server rejects `$upgrade_event` and refuses to follow the tombstone into the successor.
7. **Run and seal.** New events are authorized against the carried-over state. Members do not re-join individually
   unless they choose to or their membership changed. Once the tombstone is published, the predecessor is read-only: it
   rejects new non-handshake events, including membership and profile updates, and clients route those updates to the
   successor. See [Predecessor read-only seal](#predecessor-read-only-seal).
8. **Abort.** Before the successor is published to remote servers, a local dry-run abort is an $O(1)$ root-pointer swap
   to the pinned predecessor root. After federation, a local pointer swap is not a rollback: remote servers may already
   have accepted messages in the successor. A post-federation abort needs a protocol-level abort or supersede PDU before
   the successor unfreezes, or a fresh upgrade back to a new room. Otherwise messages sent during the window are
   orphaned.

### Predecessor read-only seal

`m.room.tombstone` closes the predecessor epoch. Passing the tombstone is a state transition, not a hint: the old room
stops being a writable conversation. After a server accepts the tombstone:

- The predecessor MUST reject new non-handshake events, including `m.room.member` joins, leaves, invites, profile
  changes, and renames. The only legal post-tombstone predecessor events are retries or duplicates of `$upgrade_event`
  and the tombstone itself, plus events already in the checkpoint's causal past.
- A carried member's membership and profile updates MUST be sent to the successor identified by
  `tombstone.content.replacement_room`, never to the predecessor. A client that has not yet followed the tombstone MUST
  stop sending updates to the predecessor and retry against the successor after verifying the lineage.
- A server MUST NOT apply a predecessor profile or membership update to successor state. Successor state changes are
  native events authorized in the successor epoch; inherited entries remain frozen in $S_{\text{pre}}$.

This rule is what prevents post-upgrade membership churn, including repeated display-name and avatar updates, from
accumulating in the tombstoned room. It also prevents a late predecessor membership event from reopening a branch that
the checkpoint already closed.

A pre-v12 predecessor cannot enforce the seal itself because it does not understand the lineage rules. On the
[direct first hop from a legacy room](#direct-first-hop-from-a-legacy-room), the seal is a client and receiving-server
rule: clients switch at the tombstone, and lineage-aware servers MUST reject predecessor membership updates when
applying or forwarding successor state. The legacy room may still accept events it does not know to reject; this is a
known limitation of upgrading an old room version, not a property the new room version can impose retroactively.

Events sent before the tombstone but delivered after it are a race. The seal rejects them in the predecessor; clients
that need delivery guarantees must retry against the successor, and servers SHOULD surface the upgrade to clients before
processing the tombstone.

## Event identity and authorization

### `lineage_id`

- Present in every lineage-aware event as a signed top-level field.
- Equal to the anchor room's `room_id` (or a hash committed by the anchor).
- Included in the event ID derivation, alongside `room_id`.
- Old events from a legacy predecessor do not carry `lineage_id`. They remain valid in the predecessor under its room
  version. The successor's state commitment covers their event IDs, so they can be referenced without rewriting them.

### `epoch`

- A monotonic integer incremented on each upgrade.
- Included in `m.room.create` and the upgrade event.
- Two successors of the same predecessor at the same epoch are equivocation evidence.
- An event from epoch $n$ is not a valid `prev_event` for an event in epoch $n+1$. Cross-epoch references go through the
  state commitment, not the timeline.
- An inherited event keeps the epoch of the room that signed it. For conflict ordering, implementations MAY collapse all
  inherited epochs into one `inherited` rank, because a single-predecessor upgrade carries at most one winning event per
  `(type, state_key)`.

### Authorization

- New events are authorized under the new room version's rules.
- The initial state for authorization is the carried-over state commitment.
- A state entry in the commitment may point to a predecessor event ID. The validator must either:
  - fetch and validate that event under the predecessor's room version; or
  - trust the commitment's value if the commitment is checkpoint-attested.
- The lineage room's authoritative creator set is `m.room.create.content.creators`, authorized by `m.room.upgrade` for a
  successor. Unlike Room v12, `m.room.create.sender` does not implicitly belong to this set; a non-creator admin can
  execute an upgrade while preserving the existing creators, and the set MAY be empty.
- For a Room v12 predecessor, its effective creator set is
  $\{create.sender\} \cup \texttt{create.content.additional\_creators}$. The successor `content.creators` MUST equal
  this set exactly. For a pre-v12 predecessor there is no MSC4289 creator set, so the initial set is an unresolved
  governance question: it MUST NOT be taken from the upgrade sender, and an upgrader-chosen list would grant `+∞` and
  enable a Sybil self-grant. Until a separate rule is defined, the conservative default is an empty set (or refusal to
  upgrade). The upgrade itself still requires at least the configured `m.room.tombstone` power level.
- A fresh epoch-0 anchor MUST specify `content.creators` explicitly. Across upgrades from lineage rooms, the creator set
  MUST remain unchanged. Creator-set changes require a separate protocol defining co-authorization; neither one creator
  nor a power-level administrator may unilaterally add or remove creators through an upgrade.
- Following MSC4289 / room version 12, native successor events are authorized against the successor's `$create_new` and
  MUST NOT list either `$create_new` or `$create_old` in `auth_events`.
- `m.room.upgrade` MUST commit to the successor creator set. For lineage predecessors and Room v12 predecessors this set
  is immutable across the upgrade; for a pre-v12 predecessor the initial set remains an open question and MUST NOT be
  inferred from the sender. An upgrade executor does not gain creator power merely by being the sender of the new create
  event or by naming itself in `content.creators`.
- Bans, kicks, power levels, join rules, and moderation state must be carried over explicitly. An upgrade must not
  become a moderation reset.

### Direct first hop from a legacy room

A Room v11 or v12 predecessor MAY upgrade directly into a lineage room; an intermediate MSC1501 hop is not required. The
legacy room keeps its own room version for the handshake: `m.room.upgrade` and `m.room.tombstone` are ordinary state
events there, and inherited PDUs keep their original event IDs and `room_id`. The predecessor commitment's
`state_digest_key` identifies the structural key used for its state digest. Locally, an `00DC` server calls this key the
`carryover_anchor_id`; it can clone the predecessor's CHAMP root and remove at most the create, tombstone, and upgrade
entries.

The cost is that the legacy room version cannot enforce the checkpoint freeze. On this first hop, checkpoint finality
relies on server-side quorum or attestation, or on single-server control. Once the room is in a lineage version, later
$n \to n+1$ upgrades have full protocol-enforced handshake rules on both sides. Servers and clients that do not
understand the lineage room version cannot join the successor and MUST fail closed, as with any other room-version bump.

## State Resolution and event fields

The original discussion claimed that only signatures and `room_id` matter when reusing events. That is too loose. Once
the successor inherits a predecessor state map, the fields below matter as follows.

<!-- markdownlint-disable MD013 -->

| Field              | Role after carryover                            | Handling                                                                                                                                     |
| ------------------ | ----------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `origin_server_ts` | State Res v2 tie-breaker                        | Not free metadata. Epoch dominance must be applied before timestamp comparison.                                                              |
| `depth`            | DAG ordering hint and tie-breaker in some paths | Keep the original value for inherited events, but do not let inherited depth outrank native epoch events. Recompute for new events as usual. |
| `content`          | Actual state or message payload                 | Reusable byte-for-byte. Redaction and auth rules still apply.                                                                                |
| `sender`           | Author identity                                 | Stable across upgrades. A legacy event keeps its original sender.                                                                            |
| `signatures`       | Cryptographic authorship                        | Must be preserved exactly. No rewriting.                                                                                                     |
| `room_id`          | Epoch and replay separation                     | Old PDUs remain bound to the old room. They are legal in the successor only as frozen state, never as timeline events.                       |
| `lineage_id`       | Stable family identity                          | New field, signed and included in event ID derivation.                                                                                       |
| `auth_events`      | Authorization graph                             | Outbound old chains are not walked per event; inbound references follow the cross-epoch rule below.                                          |

<!-- markdownlint-enable MD013 -->

### Trap A: `origin_server_ts` is a State Res v2 tie-breaker

If the successor inherits `$bob_join_old` and a fork later introduces `$bob_ban_new`, both enter the conflicted set. A
future-skewed timestamp on the inherited join can make it beat the new ban at the same mainline position.

The epoch-dominance rule fixes this: sort by `(is_native_to_current_room, ...)` before `origin_server_ts`. Any valid
event signed for the current `room_id` dominates an inherited baseline event unless it conflicts with another native
event. An inherited event keeps its origin epoch, or a single collapsed `inherited` rank. In a single-predecessor
upgrade there is at most one inherited winner per `(type, state_key)`, so inherited-versus-inherited timestamp
comparison cannot occur; timestamps are compared between inherited events only in a multi-predecessor merge.

#### Mainline floor

State Res v2 builds the mainline from the resolved `m.room.power_levels` event. In a successor, the inherited `$pl_old`
— or `$create_new` when there is no inherited power-level event — is the terminal floor of the mainline at index 0:

- Every inherited baseline state event is assigned virtual mainline position `-1` (strictly prior to index `0`).
- A native event whose closest mainline event is `$pl_old` maps to mainline position `0`; subsequent native power-level
  events occupy positions `1, 2, ...`.
- Do not walk past `$pl_old` into older predecessor auth chains when constructing the mainline.

Without that `-1` virtual baseline, refusing to walk an inherited event's outbound `auth_events` clamps it to position
`0` while a native ban referencing `$pl_old` also maps to position `0` whenever no native power-level event has been
sent yet. Note that State Res v2 only uses mainline position to order conflicted auth events; non-auth conflicted state
still relies on the `(is_native_to_current_room, origin_server_ts, event_id)` tie-breaker above.

#### Iterative auth checks

During State Res v2's iterative auth phase, conflicted events are re-authenticated against the partially built state
map. An inherited state entry `(K -> $e_old)` is axiomatically authorized at genesis: its PDU signature and
`auth_events` chain were verified once at the upgrade boundary and MUST NOT be re-executed during state resolution.

It loses to any valid native event on `K`. If two inherited entries for `K` are compared during a multi-predecessor
merge, the merge priority or epoch ordering decides. This prevents a baseline event from vanishing when it is fed into
current-epoch auth rules without its predecessor chain, and prevents a bypassed baseline event from overriding an
earlier native kick in a multi-way fork.

### Trap B: `auth_events` pointing into inherited state

There are two directions to handle without rewriting bytes.

**Outbound** — an old event's `auth_events` point into the predecessor. Do not walk that internal chain during successor
state resolution. Inclusion in the successor create's state commitment is an axiomatic genesis anchor, verified once at
the upgrade boundary.

**Inbound** — a new successor PDU references an old event as an auth event. Add one clean auth rule:

```text
An auth_event E with E.room_id != current_room_id is valid iff:
  1. E.type is not m.room.create, m.room.tombstone, or m.room.upgrade, AND
  2. (E.type, E.state_key) -> E.event_id is committed in S_pre.
```

Native events are still authorized against `$create_new`; this rule only governs which non-create inherited events may
appear in `auth_events`. It mirrors room v12, where `m.room.create` is not listed in `auth_events` and auth rules
consult the create event directly.

Do not require `E.room_id == create.content.predecessor.room_id`. That condition breaks transitive upgrades:

- Alice joins in epoch 0: `$alice_join.room_id == "!room_0"`.
- The room upgrades to epoch 1. Alice's unchanged membership still points to `$alice_join`.
- Epoch 1 upgrades to epoch 2. Alice's membership is still `$alice_join`, now two epochs back.

Requiring the event's room to equal the immediate predecessor would lock Alice out of epoch 2 until she re-joins.
Condition 2 is sufficient across arbitrary epochs because each epoch's `S_pre` carries the winning event ID forward. The
origin epoch is retained for ordering, not for auth matching.

This is why replay is bounded. An incoming timeline PDU must still have `"room_id": "!new_room"`. Nobody can inject an
older, superseded `"room_id": "!old_room"` join into the successor's timeline. Old PDUs are only legal as frozen initial
state.

### Trap C: portable commitment vs local HAMT root

`00DC` separates portable state-group identity from local storage routing:

- `LtHash16` is homomorphic and supports $O(1)$ whole-map verification, but it is not a Merkle tree and cannot produce
  an $O(\log S)$ single-key proof alone.
- The CHAMP root hash depends on node encoding and `structural_key`, so it is local.

The wire commitment can carry both `state_lthash` (with its `state_lthash_profile`) and a canonical Merkle/Prolly/CHAMP
digest. Federation can then transfer the predecessor snapshot once at join time and verify it against `state_lthash`,
while later single-key proofs use the canonical digest.

For the local root clone, set `structural_key` to the wire `predecessor.state_digest_key` (the local
`carryover_anchor_id`), where the carryover anchor is the immediate predecessor's structural key. Do not use the
lineage's original room ID (`room_id_0`). An existing room may already have been upgraded through MSC1501:

- Room X is created as `!v11_id`.
- MSC1501 upgrades it to `!v12_id`; its 00DC HAMT is keyed by `!v12_id`, not `!v11_id`.
- A later lineage upgrade from `!v12_id` can clone the predecessor root only if it adopts `!v12_id` as its structural
  key.

Naming the key `carryover_anchor_id` makes that dependency explicit. With it, a local store can keep 00DC's CHAMP
layout, clone the predecessor root pointer in $O(1)$, overwrite `(m.room.create, "")`, remove the predecessor-only
tombstone and upgrade entries, and start the successor with zero re-join PDUs and zero offline-device wakeups under
00FC.

If the wire format does not commit to the local node encoding, the local store must rebuild its root from the verified
snapshot or keep a translation layer. The doc should not claim $O(1)$ root cloning until that encoding is fixed.

## Merging rooms

The create event is the deepest structural obstacle to merging. Every Matrix event's auth chain is rooted in
`(m.room.create, "")`. If two rooms have different create events, their historical events cannot both be natively valid
in one DAG.

The available models are:

<!-- markdownlint-disable MD013 -->

| Model                    | Wire or local             | Create handling                                              | Trade-off                                                                  |
| ------------------------ | ------------------------- | ------------------------------------------------------------ | -------------------------------------------------------------------------- |
| Overlay view (00DC)      | Local only                | One room is the base; the other is overlaid                  | Cheap and reversible; not valid for auth or federation                     |
| Survivor plus tombstone  | Wire, no new room version | Survivor keeps its create; the other room tombstones into it | Simple; absorbed room's events are not native in the survivor              |
| Multi-predecessor create | Wire, new room version    | New create references both rooms and their state commitments | Clean semantics; requires a room-version bump and migration handshake      |
| Re-anchor envelopes      | Wire, new room version    | Survivor keeps its create; absorbed events are wrapped       | Preserves original signatures; needs inclusion proofs and extra validation |

<!-- markdownlint-enable MD013 -->

A local merge view remains useful regardless. It is an overlay of member roots with explicit conflict resolutions. It
must not be used for event authorization, state resolution, or federation, and it must not disclose state from a room
the viewer could not already read.

## Security considerations

### Replay

- **Cross-lineage replay.** `lineage_id` must be part of the signed event and event ID. An event from one lineage must
  never authorize in another.
- **Intra-lineage replay.** Keeping `room_id` in the event identity bounds an old event to its original epoch. A valid
  old event can be referenced as predecessor state, but it cannot be re-anchored as a new event in the successor's
  timeline without changing `prev_events`, which invalidates its signature.
- **State-commitment replay.** A state commitment is meaningful only with its checkpoint event ID and lineage. It must
  not be accepted in a different lineage or at a different epoch.

### Forged successors

A `lineage_id` is not proof of succession. An attacker can create a room with the same lineage and a different create
event. The upgrade must be authorized by the predecessor's power levels, and the successor create must reference the
predecessor's upgrade event. Clients should treat two successors of the same checkpoint as equivocation evidence.

### State-root equivocation

If the predecessor's servers disagree about the final state, the successor's initial state is subjective. This is the
hardest open problem. Mitigations:

- a checkpoint signed by a quorum of the predecessor's servers;
- an existing finality mechanism ([MSC00FA](00FA-WIP-dag-finality-majority-creators.md));
- a trust-on-first-use model for single-server rooms;
- refusing state carryover when the predecessor is not finalized.

### Re-anchor cherry-picking

A bare `proof_of_predecessor` lets an administrator wrap a superseded event. Re-anchoring must require an inclusion
proof against the source room's terminal state commitment, plus a merge authorization signed by both rooms'
administrators. The proof must cover the state entry, not just the event body.

### Batch attestation forgery

If batch membership is ever specified, a server may only attest for users in its own domain. The auth rule must bind
`state_key` and every member's domain to the server name. Prior membership must be proven against the predecessor
commitment. Under 00FC, the server-signed batch must not substitute for the user's device co-signature.

### Moderation and consent

- Bans, kicks, ACLs, and power levels must be carried over. An upgrade must not let a user escape a ban by moving to the
  successor.
- Auto-joining unchanged members is a convenience, not a consent bypass. Users who left must not be re-added. Users must
  retain the ability to leave the new room.
- A server attesting to its own users' membership is already within its authority for those users, but the protocol
  should make the claim auditable.

### End-to-end encryption

A new `room_id` breaks Megolm session continuity. A lineage-aware design could treat the lineage as the encryption
context and rotate keys per epoch, but reusing keys across epochs is risky. The conservative option is to rotate keys at
the upgrade and keep old messages decryptable in the old room. This needs a separate design.

### Old clients and servers

Servers that do not understand the new room version will see the predecessor's tombstone and the successor as an
ordinary room. They may be unable to validate the successor's state commitment or lineage. The upgrade must fail closed
rather than silently downgrade. Clients should not join a lineage room they cannot verify.

### Denial of service

- Large state commitments and inclusion proofs add bandwidth and validation cost.
- Batch membership events, if used, concentrate many users in one event; limits and pagination are needed.
- Malicious upgrade chains can create long lineage histories; epoch and predecessor lookups must be bounded.

## Potential issues

- **No incremental deployment.** This requires a new room version. Existing rooms cannot opt in without a normal
  upgrade.
- **State commitment standardization.** There is no accepted portable wire-verifiable state commitment today. 00DC is
  local; MSC4500 is an accumulator; MSC4511C is future work.
- **Finality.** State carryover is only as trustworthy as the checkpoint. Without finality, it is a single-server
  optimization.
- **State Res v2 extension.** Epoch dominance changes conflict ordering. It needs a normative room-version rule and
  careful test vectors.
- **Timeline stitching.** State carryover does not merge history. Clients still need to stitch the predecessor's
  timeline across the tombstone.
- **Encryption.** Key continuity is unresolved.
- **Device co-signing.** Batch membership is incompatible with MSC00FC unless separately reconciled.
- **Rollback semantics.** Before publication, a local abort is an $O(1)$ root-pointer swap. After federation, a local
  pointer swap is not a rollback: remote servers may already have accepted successor messages. A post-federation abort
  needs a protocol-level abort or supersede PDU before the successor unfreezes, or a fresh upgrade back.
- **Creator continuity.** The explicit `content.creators` set permits a non-creator administrator to execute an upgrade
  without gaining infinite creator power, preserves creatorless rooms, and prevents unilateral creator eviction by
  requiring exact set continuity across lineage upgrades.
- **Room ID commitment.** If `room_id` is derived from the create event and the create event includes the state
  commitment, the room ID commits to that commitment. The upgrade must be atomic: the checkpoint, create event, and
  tombstone must not be observable in a partially applied state.
- **Handshake ordering.** The predecessor's `m.room.upgrade` cannot contain the successor room ID, and the successor
  create cannot contain the tombstone. The three-event order (upgrade, create, tombstone) must be enforced.
- **Predecessor seal race.** Events sent before the tombstone but delivered after it are rejected by the read-only seal,
  so clients may need to retry them against the successor. The seal cannot be enforced by a pre-v12 predecessor; there
  it depends on clients and lineage-aware receiving servers.

## Alternatives

- **MSC1501 as-is plus 00DC.** Keep the current wire model; use 00DC for flat writes and rollback. This is the
  lowest-risk path and should ship first.
- **MSC1501 in-place split DAG.** The dismissed counter-proposal in MSC1501 divides the DAG into versioned segments and
  tracks the room version in state. It avoids a new `room_id`, but old servers see only part of the DAG and the auth
  rules become version-segmented.
- **Minor versions without a full upgrade.** [MSC00B1](00B1-mandatory-lexicographic-production-room-semver-format.md)
  allows backward-compatible minor-version features without a new DAG. It does not solve state or membership migration.
- **Server-side migration improvements.** [MSC3385](https://github.com/matrix-org/matrix-spec-proposals/pull/3385) and
  [MSC4467](https://github.com/matrix-org/matrix-spec-proposals/pull/4467) improve what a server copies and let clients
  control it. They reduce surprise, not the event count.
- **Client-signed migration (MSC00FC).** Cryptographically strong, but the per-user device co-signature cost remains a
  hard floor.
- **Batch membership attestation.** Useful only where state carryover is unavailable and only after reconciling with
  00FC.
- **Local merge views (00DC).** Cheap and reversible, but not a federated room merge.

## Open questions

1. Is `lineage_id` the anchor room's `room_id`, or a separate random value committed by the anchor create event?
2. Exactly where does `lineage_id` live in canonical JSON, and how does it enter event ID derivation without breaking
   existing room versions?
3. How is the predecessor's final state finalized? Quorum, MSC00FA, or single-server trust?
4. Which state commitment is normative: a dual `state_lthash` plus canonical Merkle/Prolly/CHAMP digest, or a checkpoint
   event with per-server roots?
5. Does the canonical commitment include the local CHAMP node encoding? If not, where is the translation layer?
6. How are legacy predecessor events referenced without `lineage_id`?
7. `S_pre` now defines the carried state set. Which special membership states still need explicit treatment: invites,
   knocks, restricted join rules, and spaces?
8. What test vectors are needed for epoch dominance, the `-1` mainline floor, and multi-predecessor inherited-event
   tie-breaking?
9. How does end-to-end encryption key continuity work across epochs?
10. Can batch membership coexist with per-device co-signing, and is it worth specifying at all?
11. Should merges be wire-level (multi-predecessor create) or a local view plus re-anchor envelopes?
12. What is the abort/rollback procedure, and for how long is the predecessor root pinned?
13. How do aliases, room directory entries, spaces, and `m.room.create` fields migrate?
14. How is the initial creator set for a pre-v12 predecessor authorized? There is no MSC4289 set to carry forward, and
    accepting a sender-chosen list would grant `+∞` and enable a Sybil self-grant. Options include starting from empty,
    requiring a separate co-authorization protocol, or anchoring to another authoritative predecessor fact.

## Dependencies

- [MSC1501](1501-room-version-upgrades.md): current room upgrade lifecycle.
- [MSC4291](https://github.com/matrix-org/matrix-spec-proposals/pull/4291): room IDs as hashes of the create event.
- [MSC4500](4500-state-accumulators.md): state accumulators.
- [MSC00DC](00DC-hamt-optimization.md): persistent state storage and rollback.
- [MSC00FC](00FC-self-certifying-identities.md): device co-signing and identity continuity.
- [MSC4511C](4511-c-merkleized-room-version-upgrade.md): Merkleized event identity and metadata.
- [MSC3818](3818-copy-room-type-on-upgrade.md): copying room type on upgrade.
- [MSC4289](4289-privilege-creators.md): creator privileges across upgrades.

## Appendix A: comparison

<!-- markdownlint-disable MD013 -->

| Approach                     | Layer                  | State migration                                  | Membership                       | Event count                | I/O profile                       | Rollback             |
| ---------------------------- | ---------------------- | ------------------------------------------------ | -------------------------------- | -------------------------- | --------------------------------- | -------------------- |
| MSC1501 baseline             | Wire + storage         | Re-create state events                           | Every member re-joins            | $O(S)$                     | Snapshot spikes on delta chains   | Manual               |
| 00DC Augmented HAMT          | Storage only           | Re-create events, cheap appends                  | Every member re-joins            | $O(S)$                     | Flat, $O(\log_{32} S)$ per append | Root pin             |
| 00FC client-signed migration | Wire                   | New signed envelopes per user/device             | Users bring devices online       | $O(S)$, higher constant    | Cryptographic burst               | Depends on design    |
| Frozen-state carryover       | Wire, new room version | Carry resolved state under a portable commitment | No re-join for unchanged members | $O(\Delta)$ state          | Low, plus proof verification      | Predecessor root pin |
| Multi-predecessor merge      | Wire, new room version | Merge state commitments                          | Reconcile both rooms             | Depends on conflict policy | Depends on state size             | Explicit merge undo  |

<!-- markdownlint-enable MD013 -->

## Appendix B: idea inventory and outcome

The original discussion proposed four ways to avoid re-issuing events:

1. **Lineage identifiers.** Sign a stable lineage instead of only the ephemeral `room_id`. Outcome: keep both; never
   replace `room_id`.
2. **State-root carryover.** Have the successor's create commit to the predecessor's final state, so membership is
   pre-populated and proven by inclusion proofs rather than replay. Outcome: best path, with portable commitment and
   epoch dominance.
3. **Domain batch attestation.** Let each homeserver attest to its own users' membership in one event. Outcome: not
   recommended; redundant with state carryover and incompatible with 00FC.
4. **Re-anchor envelopes.** Wrap unmodified events from another room in an outer event that proves lineage. Outcome:
   viable for merges only with an inclusion proof against the source's terminal state commitment.

The discussion also considered storage-level copy-on-write cloning. That does not work under MSC1501: new events have
new event IDs, so leaves and internal nodes cannot be shared across the upgrade boundary. It becomes physically real
only under a wire-level event-reuse room version.

## Appendix C: provenance

This draft consolidates a design discussion held on 2026-10-27 in the `proposals` workspace and a follow-up security
review. The raw transcript is kept outside this repository. The document intentionally records rejected or partially
correct ideas (for example, copy-on-write state cloning and lineage-only event identity) so that later readers can see
why the design moved away from them.
