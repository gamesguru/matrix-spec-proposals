# Decentralized MLS Fork Resolution and MSC00FC Bridge

This document records the proposed protocol rules modeled by `dmls_merge.py` and
`dmls_00fc.py`. It is a design document, not an assigned MSC. The Python model
checks merge planning and identity decisions; it does not create MLS commits,
apply ratchet-tree mutations, or implement UpdatePath cryptography.

## Extremities and base selection

An MLS extremity is identified by `(mls_epoch, commit_id)`. The epoch is a
non-negative integer. `commit_id` is a 32-byte identifier derived from the MLS
commit message; the reference model checks its length but treats it as opaque
and does not verify its hash construction.

A resolver MUST hold the validated local group state for every extremity in the
requested resolution set. If any state is missing, it MUST defer and report a
recoverable missing-state error. It MUST NOT choose a base from only the subset
it happens to hold.

For a fully held set, choose the minimum key `(-mls_epoch, commit_id)`: the
highest MLS epoch wins, with the lexicographically smallest commit identifier
breaking ties. This rule provides deterministic convergence for observers
resolving the same set. The digest tie-break is grindable by a commit author; it
does not establish fairness, causality, or chronological order.

## Identity-keyed merge planning

Merge planning retains the selected base branch's leaf-slot layout and
reconciles members by certified `(principal, device_id)`, not by leaf index. The
model represents a leaf's group-scoped generation and `group_id` as fields; a
wire encoding for those values is outside this model. This generation is
independent of MSC00FC's user-epoch and device-root generation.

Each branch MUST map its member keys to the identities certified by their
leaves. A branch MUST NOT contain duplicate member identities, or identify one
member as both present and removed. Removed entries retain the evicted
`LeafNode` so the resolver can compare its identity, group, and generation to
copies on other branches.

### Updates

For a member present in the base and a non-base branch:

- A different leaf with a lower generation is a stale view. The resolver
  verifies identity and group continuity and keeps the newer leaf.
- A different leaf at the same generation as the current winning leaf is a
  `MembershipConflict`; an identical leaf is a no-op.
- A higher-generation leaf is validated as evidence that the member must
  self-update. The merge plan retains the base leaf and records the member in
  `required_self_updates`; it never installs the candidate leaf. After
  processing the merge Commit, that member must send its own Update in a
  subsequent epoch. The model does not create that Commit or mutate a ratchet
  tree.

#### RFC 9420 conformance of `UpdateOther`

`UpdateOther` is not an RFC 9420 Update. RFC 9420 §12.1.2 defines an Update
proposal as replacing the _sender's_ own `LeafNode`, so a committer cannot
install another member's leaf. A deployment can therefore choose among:

- a new, explicitly negotiated proposal type (an extension, not RFC 9420);
- a Remove plus Add of the member from a fresh `key_package` leaf, which loses
  generation continuity; or
- a requirement that the member first apply the base branch's Commit and then
  send its own Update, which produces a further epoch; a member cannot update in
  a past epoch.

This model uses the self-update option. The requirement is advisory state in the
merge plan; enforcing completion and handling a member that never returns are
outside the model.

A copied `commit`-source leaf also carries a `parent_hash` bound to the parent
node of the tree it was created in. RFC 9420 §7.9.2 accepts it only if its
parent hash and the parent-hash chain to the root match the destination tree
(encryption keys, unmerged leaves and sibling-subtree hashes). It normally fails
when the base branch changed any node on that path. A conformance argument for
this proposal must name the source and destination trees and the first differing
parent node; this is not a requirement on implementations. An openmls test
(`test_dmls_merge.rs` in `uhoreg-openmls`) shows the transplant rejected with
`ParentHashMismatch`, and Bob's own self-update on the base branch accepted. The
model's `tree_hash` excludes the leaf signature and cannot detect this class of
failure.

RFC 9420 §14 requires applications to avoid or resolve conflicting Commits and
to minimise how long forked or previous group states are retained. It does not
say whether a member on a non-canonical branch can recover. Recovery is
unspecified here: which epoch secrets the losing member retains, and how it
obtains the winning epoch (an external commit needs a GroupInfo and fresh key
material). The model does not show recovery for every losing-branch member.

### Removals

For every member removed on any requested branch, including the selected base,
compare the removed leaf against every other requested branch that still has
that member, except copies introduced by an external commit. Identity and group
continuity MUST match for ordinary member copies. If another branch has a
different ordinary leaf with generation greater than or equal to the removed
leaf's generation, resolution MUST abort with `MembershipConflict`. Otherwise
the removal wins over unchanged or older copies. An external-commit join is
discarded rather than treated as a competing `UpdateOther`; if the removal
leaves that joiner absent from the result, the joiner is listed in
`orphaned_external_joiners` and must retry against the post-merge state.

If the member is present in the selected base, the merge plan emits a `Remove`
and omits the member from its resulting membership. If the selected base already
omits the member, it remains absent and MUST NOT be resurrected as an `Add` or
receive a redundant `Remove`.

### Additions

An ordinary non-base `Add` for a member absent from the base is included in the
plan. If multiple branches add the same member with different leaves, the higher
leaf generation wins; different leaves at the same generation produce
`MembershipConflict`. A member evicted by a removal is not re-added from another
branch in the same resolution.

## External-commit joiners and orphan status

A member present only because of an external commit on a non-base branch MUST
NOT be copied into the merge as an `Add`; it is listed in
`orphaned_external_joiners`. The joiner must discard that commit's single-use
key material and create a fresh external commit if its join is classified as
orphaned. The new commit uses fresh key material and the next valid group-scoped
leaf generation.

A merge advertises the extremities it consumed in `resolves`. An observer
updates its local set idempotently as:

```text
extremities = (extremities - merge.resolves) union {merge}
```

`external_join_status` is a classification against the observer's local
extremity set and held ancestry records, not proof of global room state:

- `PENDING` applies if the join commit is still an extremity, the local set is
  empty, any current tip is unavailable or not provably descended from the join
  commit, or descendant tips disagree about membership.
- `ACCEPTED` requires every current tip to be held, provably descended from the
  join commit, and to include the joiner.
- `ORPHANED` requires every current tip to be held, provably descended from the
  join commit, and to exclude the joiner.

## Slot placement, truncation and leaf signatures

These rules are modelled by `dmls_tree.py` and `dmls_merge.py`.

### Add placement and concurrent joins

A joiner does not choose its leaf. An Add, including the Add inside an external
commit, is placed at the leftmost blank leaf, or the tree is extended when none
exists (RFC 9420 §7.7). `first_blank_or_extend()` returns that index, or
`leaf_count` when the tree must grow. Every member derives the same slot, so a
non-RFC placement rule would split the group.

Two branches may place different new members at the same leaf. Planning is
identity-keyed, so both survive: the base occupant keeps its slot and the other
branch's joiner is emitted as an `Add` whose `LeafRecord.leaf_index` is cleared,
leaving the applier to place it. Existing members never move between branches; a
differing `leaf_index` for a member present in both is a `MembershipConflict`.

### Remove and truncation

`remove_leaf()` blanks the leaf and its direct path.
`truncate_trailing_blanks()` only drops array slots. In the RFC 9420 tree this
drops the old root and the empty right half and leaves the surviving left
subtree untouched. In the draft-11 tree, a nonblank parent over a dropped leaf
means Remove was skipped, and truncation raises `InvalidTree` instead of
blanking it.

### Leaf signatures

A `LeafNode` carries `signature` over `leaf_tbs`, modelled on RFC 9420 §7.2.
Leaves with source `key_package` omit `group_id` and `leaf_index`; `update` and
`commit` leaves bind both, so a validly signed leaf cannot be replanted at
another position or group. `generation` is a u64 and out-of-range values are
rejected, so the strict-increase check cannot wrap.

Planning takes an injected `verify_leaf(leaf, leaf_index, for_update)` callback.
When it is supplied, an other-branch update candidate MUST pass it at its slot,
else `SignatureError`. The verifier owns leaf validity: for `for_update` it MUST
also reject a `key_package`-sourced leaf. Identity is still
`(principal, device_id)`, so another certified device of the same user cannot
trigger a self-update for a sibling's leaf. The callback is optional in the
model; a real deployment MUST supply it. Only the device itself can inflate its
own generation, so the check stays `generation > old` rather than `old + 1`.

Non-goals: this does not define the wire encoding of the signed payload.

Known divergence: RFC 9420's tree hash covers the whole `LeafNode`, signature
included. The model's `tree_hash` does not, so a re-signed but otherwise
identical leaf changes the real tree hash and not the model's. This is harmless
for merge planning, but model hashes MUST NOT be compared with an MLS
implementation's.

### Resync at a new slot

An RFC 9420 external-commit resync can move a member to a new leaf while the old
leaf is removed. When the selected base holds such a leaf, a copy of that member
at the old slot on another branch is stale and ignored, unless it is at least as
new; then planning aborts with `MembershipConflict` because a signed update
cannot be moved to another slot and the member must re-issue it. Without a
resync, a member at a different slot on two branches is a `MembershipConflict`,
even when the leaf contents are identical.

## MSC00FC device-root bridge

MSC00FC resolves principal identity and device authorization; DMLS resolves
group membership and ratchet state. The bridge is the MLS leaf's `signature_key`
and certified `(principal, device_id)` identity. The device root registry
consumes an already-resolved room root; it is not a room-DAG consensus engine.

Certificate-chain verification and live-leaf authorization have different
requirements. Historical device certificates may be retained after rotation or
revocation so an old leaf can still be mapped to its member identity for merge
cleanup. A live leaf is active only when its signature key is certified for its
claimed device, is not locally revoked, and the certificate's self-signing key
matches the active resolved device root.

During merge planning:

- If the base has an active leaf and another branch has a valid
  higher-generation leaf for the same member, retain the base leaf and require
  that member to self-update after the merge.
- If any requested branch has an active leaf but the resolved winning leaf is
  inactive, abort with `UncertifiedDevice`, regardless of base-selection order.
- If the resolved leaf is inactive and no requested branch has an active leaf
  for that member, drop it from the resulting membership and pending
  self-update/`Add` operations. Emit `Remove` only if the member existed in the
  selected base; an inactive non-base `Add` is simply discarded.

The model's tests cover these rules, including stale non-base additions and
remove/update conflicts in both base-selection orderings. They do not define
room-event ordering for revocation propagation, cryptographic commit hashing, or
the wire-level encoding of DMLS extensions.

## Visual trace

`test_dmls.py --emit-jsonl PATH` writes `dmls-fork-resolution.jsonl`, a graph
trace of the verified scenarios: the three-way epoch fork, base selection,
required self-updates, external-join orphaning, device-root freeze and
re-anchor, and the resulting stale-device `Remove`. The trace uses daggraph's
`event_id` / `prev_events` / `depth` schema plus DMLS metadata and a short
`alias` for each node. It is visualization data, not serialized MLS commits or
room events.

Regenerate the committed JSONL, DOT, and SVG after changing the trace:

```sh
python3 proposals/test_dmls.py \
  --emit-jsonl proposals/dmls-fork-resolution.jsonl
python3 ../dag-toolkit/viz/daggraph.py proposals/dmls-fork-resolution.jsonl \
  -o proposals/dmls-fork-resolution.dot
dot -Tsvg proposals/dmls-fork-resolution.dot \
  -o proposals/dmls-fork-resolution.svg
```

The JSONL schema is the stable interface; the daggraph path is outside this
repository. Generating the trace does not change the default `dmls_vectors.json`
output.

## References

These works provide background for MLS and decentralized group key agreement.
They do not prove the security of this document's fork policy, base-selection
rule, or the DMLS self-update requirement. The reference model checks structural
merge decisions; it does not implement MLS commit cryptography or establish
forward secrecy or post-compromise security for the merged result.

The structural tree and credential responsibilities draw on MLS RFCs 9420 and
9750 [^ref-rfc9420] [^ref-rfc9750]. Decentralized group key agreement is related
work [^ref-dcgka]. These works use different constructions and do not specify or
prove this document's merge policy.

[^ref-rfc9420]:
    **Barnes, R., Beurdouche, B., Robert, R., Millican, J., Omara, E., &
    Cohn-Gordon, K. (2023).** _The Messaging Layer Security (MLS) Protocol._
    RFC 9420. The base protocol and ratchet-tree behavior used as the structural
    reference here; this document's fork-resolution extensions are not part of
    RFC 9420. [RFC 9420](https://www.rfc-editor.org/rfc/rfc9420.html).

[^ref-rfc9750]:
    **Beurdouche, B., Rescorla, E., Omara, E., Inguva, S., & Duric, A. (2025).**
    _The Messaging Layer Security (MLS) Architecture._ RFC 9750. Architecture
    and application responsibilities around MLS deployments.
    [RFC 9750](https://www.rfc-editor.org/rfc/rfc9750.html).

[^ref-dcgka]:
    **Weidner, M., Kleppmann, M., Hugenroth, D., & Beresford, A. R. (2021).**
    _Key Agreement for Decentralized Secure Group Messaging with Strong Security
    Guarantees._ Proceedings of the 2021 ACM SIGSAC Conference on Computer and
    Communications Security (CCS '21).
    [doi:10.1145/3460120.3484562](https://doi.org/10.1145/3460120.3484562).
    DCGKA is related work on decentralized group key agreement; it uses a
    distinct construction and does not specify this document's MLS-tree merge
    algorithm.
