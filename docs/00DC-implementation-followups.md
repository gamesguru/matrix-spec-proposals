# MSC00DC implementation follow-ups

Status as of 2026-10-16, after aligning `proposals/00DC-hamt-optimization.md`
with rezzy and MSC4500 (BLAKE2b-256 → BLAKE3-256; default `structural_key` is
the public `room_id`, with `HMAC-SHA256(server_secret, room_id)` as an optional
local hardening).

## rezzy — no changes needed

Already BLAKE3 throughout (`hamt/hash.rs`), keys nodes by caller-supplied
`structural_key` bytes (so both the `room_id` default and an HMAC-derived key
work unchanged), and documents the public-key threat model. No stale BLAKE2
references remain outside a historical note in `incremental/lthash/mod.rs`.

## congruent

1. **Decide the structural key.** `state_hamt/mod.rs::room_structural_key`
   derives `HMAC-SHA256(server_secret, room_id)`; rezzy and sithnapse use raw
   `room_id` bytes. The proposal now permits this as local hardening, so it is
   spec-conformant, but it is the only implementation that does so. Trade-off:
   it blocks pre-join collision grinding but makes the structural key (and every
   node hash) depend on `server_secret`. Consequences to handle if kept:
   - `server_secret` must never rotate without a full HAMT rebuild (node hashes
     and routing paths all change). Document this next to the config option and
     refuse/warn on rotation.
   - HAMT roots cannot be exchanged or compared with other rezzy-based tooling
     (e.g. `rezzy-cli` run on an exported room) without the secret. Keep the
     `room_id` mode available as a config switch for debugging and fixtures.
   - If hardening is not wanted, switch to `room_id.as_bytes()` and migrate;
     that matches the other two implementations and the proposal default.
2. **Stale doc comment.** `state_hamt/store.rs:471` says `state_group_id` is
   `BLAKE2b-256(lattice)`; it is BLAKE3-256 (rezzy `LtHash::checksum`). Also
   update the "(rezzy's `LtHash::checksum`)" line accordingly.
3. **GC.** `orphan_scan.rs` is a dry-run mark-style scan. The proposal requires
   a node never be deleted while reachable from any retained root; before
   enabling deletion, make sure the retained-root set includes every state group
   still referenced by forward extremities and unconverged forks, not only the
   latest root per room. Do not use rezzy's `unstable-refcount-gc`
   (`LinearRootChain`); it is unsound for branching histories.
4. **Typed roots.** Not present in `state_hamt/`. Optional per the proposal;
   adopt only if type-scoped reads (`m.room.member`) show up in profiles. If
   adopted, follow sithnapse's `TypedRoot` and add the "same logical state both
   ways yields identical `state_group_id`" test.

## sithnapse

1. **Misleading comments.** `rust/src/state_hamt.rs`:
   - The `TypedRoot.structural_hash` doc says "derived from the public room ID
     via HMAC-SHA256"; `room_typed_key` is actually `SHA256(room_id)` and its
     doc says "uses HMAC-SHA256 as its private subtree namespace". Fix the
     comments (or, if an HMAC was intended, fix the code; since the key is the
     public `room_id` either way, plain SHA-256 is fine and the comments are the
     bug).
2. **Stale BLAKE2b references** in
   `docs/development-gg/persistent-typed-hamt-architecture.md` lines ~90 and
   ~108 (`BLAKE2b-256(unkeyed LtHash)` / `BLAKE2b-256(lattice)`) → BLAKE3-256.
3. **Finish typed-root migration.** The architecture doc still lists the
   typed-root identity primitives and flat-to-typed migration as in progress.
   Complete them and add the direct equivalence test the proposal requires:
   build the same logical state flat and typed, assert identical
   `state_group_id`, and that the id is never derived from the keyed subtree
   hashes.
4. **Two namespaces.** The flat HAMT is keyed by raw `room_id` while the typed
   directory is keyed by `SHA256(room_id)`. That is intentional and local, but
   state it in the architecture doc so nobody "fixes" one to match the other and
   invalidates every persisted directory hash.
5. **GC/retention.** Same constraint as congruent item 3: only multi-root
   reachability (or branch-safe refcounts with persisted edges) is sound.

## Sync with rezzy `8980b7dc` (leaf/sub-tree delta fix)

Status as of 2026-10-29. rezzy fixed `diff_nodes` so a slot holding an inlined
entry on one side and a child subtree on the other no longer reports the
unchanged entry as removed and added (`diff_leaf_subtree`). The proposal's Fast
delta isolation step 3 now specifies the full slot table and the cross-kind rule
normatively, and a Conformance tests section lists the required oracle cases.

- **rezzy:** the `8980b7dc` fix is confirmed. Its added
  `test_isolate_delta_leaf_subtree_transition` compares both directions against
  an independent flat-map oracle and covers an unchanged key, a changed value,
  and an absent key. That test does not establish the full conformance suite.
  Existing tests separately exercise lazy resolution, resolver errors,
  maximum-depth rejection, and full-depth collision rejection; a case-by-case
  audit against all cases in the revised proposal is still needed before marking
  the suite complete. The benchmark's `reference_delta` is a consistency check
  only, not an oracle.
- **congruent, sithnapse:** audit their delta walks for the same cross-kind slot
  bug and cover proposal cases 3–8: one-level and deep push-down, reverse
  collapse, changed-value and absent-key cross-kind cases, and nested cross-kind
  traversal. Also cover cases 9–12 as applicable to each implementation's
  resolver, node validation, collision policy, and canonical shape.
