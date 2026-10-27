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
- A higher-generation leaf is eligible for `UpdateOther` only after its identity
  and group continuity are validated. The merge plan records the operation at
  the base member's slot. The model does not itself blank paths or mutate a
  ratchet tree.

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

- If the base has a stale leaf and another branch has an active re-certified
  leaf for the same member at a higher MLS generation, preserve the active leaf
  via `UpdateOther`; do not remove the member.
- If any requested branch has an active leaf but the resolved winning leaf is
  inactive, abort with `UncertifiedDevice`, regardless of base-selection order.
- If the resolved leaf is inactive and no requested branch has an active leaf
  for that member, drop it from the resulting membership and pending
  `UpdateOther`/`Add` operations. Emit `Remove` only if the member existed in
  the selected base; an inactive non-base `Add` is simply discarded.

The model's tests cover these rules, including stale non-base additions and
remove/update conflicts in both base-selection orderings. They do not define
room-event ordering for revocation propagation, cryptographic commit hashing, or
the wire-level encoding of DMLS extensions.

## Visual trace

`test_dmls.py --emit-jsonl PATH` writes `dmls-fork-resolution.jsonl`, a graph
trace of the verified scenarios: the three-way epoch fork, base selection,
`UpdateOther`, external-join orphaning, device-root freeze and re-anchor, and
the resulting stale-device `Remove`. The trace uses daggraph's `event_id` /
`prev_events` / `depth` schema plus DMLS metadata and a short `alias` for each
node. It is visualization data, not serialized MLS commits or room events.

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
