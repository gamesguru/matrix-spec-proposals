# MSC00FD: Deterministic External-Join Slot Selection for Decentralized MLS

Concurrent MLS external joiners can select the same blank leaf in the same group
state. This proposal defines a deterministic preference order over currently
available interior blank slots. It can spread slot choices and avoid a fixed
lowest-index preference, but it does not guarantee unique slots or prevent a
participant from deliberately choosing another slot.

In the DMLS Strategy A fork-resolution model, a losing external-commit branch is
orphaned even if its selected slot is blank in the winning base. Therefore,
different slot choices alone do not prevent a joiner from needing to retry. This
rule does not change that outcome or merge an external-commit leaf from a losing
branch. Its immediate effect is limited to the joiner's own external commit's
slot choice; any reduction in retries would require a separate merge rule that
safely admits losing external joiners.

This is a proposed extension for decentralized MLS deployments. It does not
change RFC 9420 behavior for deployments that do not negotiate this extension.

## Proposal

### Slot ranking

When producing an external commit, an implementation supporting this proposal
MUST identify the set of usable interior blank leaf indices in the ratchet tree
it is using as the external-commit base. A usable interior blank is a blank leaf
whose index is less than the base tree's rightmost occupied leaf index plus one.
Blank padding at or beyond that boundary in an RFC 9420 power-of-two tree is
excluded; it is reserved for the normal tree-extension behavior. If no usable
interior blank exists, the implementation MUST use the normal MLS tree-extension
behavior.

For each usable blank leaf index `i`, compute:

```text
rank(i) = Hash(
    "MATRIX-DMLS-EXTERNAL-SLOT-v1" ||
    LP(group_id) ||
    U64(base_epoch) ||
    LP(tree_hash) ||
    U32(leaf_index(i)) ||
    LP(principal_id) ||
    LP(device_id)
)
```

`Hash` is SHA-256. `LP(x)` is a 4-byte big-endian unsigned length followed by
the bytes of `x`; `U64(x)` and `U32(x)` are 8-byte and 4-byte big-endian
unsigned integers. `group_id` and `tree_hash` are their raw byte strings.
`principal_id` and `device_id` are canonical UTF-8 identifiers. In an MSC00FC
room, `principal_id` MUST be the self-certifying principal identifier, not the
mutable display user ID. `tree_hash` is the confirmed tree hash of the
external-commit base. Implementations MUST select the usable blank leaf with the
lexicographically smallest `rank(i)`; ties are broken by the smaller numerical
leaf index.

The slot choice is local input to constructing the external commit. It does not
alter MLS commit encoding, leaf-index validation, or the cryptographic
requirements for an external commit. The selected index is committed through the
resulting MLS tree and commit in the ordinary way.

### Coordination and collisions

This rule is deterministic, not collision-free. Two joiners can still choose the
same slot, especially if they have the same identity inputs, and a participant
can deviate from the preference order. Implementations MUST continue to validate
external commits using MLS rules and MUST NOT treat this ranking as proof of
uniqueness, authorization, fairness, or commit ordering.

If concurrent external commits still conflict, the deployment's DMLS fork
resolution policy applies. A joiner whose external commit is not represented in
the resolved group state MUST discard that commit's single-use key material and
retry with fresh key material against the resolved tree, as specified by the
applicable DMLS profile.

### Why rank each candidate slot

For a fixed candidate set and uniformly random hash outputs, the formula
`Hash(principal_id || device_id || tree_hash) mod blank_leaf_count` and
per-candidate hash ranking have essentially the same one-shot collision
probability. Neither makes distinct joiners choose distinct slots. Ranking each
candidate provides a total preference order, avoids modulo bias, and makes the
choice independent of candidate-list iteration order. Because this proposal
binds the rank to the base epoch and tree hash, a changed base produces a new
ordering; it does not claim cross-epoch subset stability. The group, epoch, and
tree hash bind the choice to the exact tree state being joined.

## Potential issues

The ranking gives honest joiners with distinct inputs a deterministic
state-bound preference, but it does not prevent collisions or guarantee lower
orphan/retry rates under Strategy A. Inputs are public and partly
participant-controlled. A malicious joiner can grind identifiers or ignore the
rule, so the mechanism is not an anti-abuse control.

The slot is meaningful only relative to a particular base tree. If a joiner uses
stale tree state, its selected index may no longer be available. Normal MLS
validation and DMLS missing-state/fork handling remain necessary.

## Alternatives

Using the hash modulo the number of blank leaves is simpler and has a similar
one-shot collision probability, but requires a canonical list order and has
modulo bias. Random selection is not reproducible and does not provide a
uniqueness guarantee. A coordination protocol could allocate unique slots, but
would add round trips and a new availability dependency.

## Security considerations

The ranking is a contention-reduction heuristic only. It MUST NOT be used to
authorize a join, infer identity ownership, determine which concurrent commit
wins, or establish that a slot is reserved. MLS validation remains
authoritative. Because the inputs are public and partly participant-controlled,
this rule does not prevent grinding or targeted slot contention.

## Unstable prefix

An experimental implementation MUST negotiate support for this behavior through
a versioned DMLS profile or extension. It MUST NOT silently assume that other
MLS clients use the same slot-selection rule.

## Dependencies

This proposal depends on RFC 9420 external commits and requires a deployment
profile defining decentralized MLS fork resolution. It is complementary to
MSC00FC: device identity may inform `principal_id` and `device_id`, but MSC00FC
root generation is not used as an MLS leaf generation or as an input to slot
ranking. In MSC00FC rooms, implementations MUST use the canonical
self-certifying principal identifier and MUST NOT substitute the display user
ID.
