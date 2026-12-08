# MSC00DC: Faster state groups via an augmented HAMT

This proposal describes a non-normative local storage architecture leveraging a
32-way Hash Array Mapped Trie (HAMT) combined with MSC4500's `LtHash16` state
accumulators to accelerate Matrix state resolution. Except where this proposal
restates MSC4500's obligations for the wire-facing `LtHash16` state-group root,
nothing here is wire-facing: the structure is an implementation detail servers
MAY adopt locally, never transmitted over federation, and it requires no change
to MSC4511 canonicalization or any other normative text.

The key words "MUST", "MUST NOT", "SHOULD", "SHOULD NOT", and "MAY" in this
document are to be interpreted as described in
[RFC 2119](https://datatracker.ietf.org/doc/html/rfc2119) and
[RFC 8174](https://datatracker.ietf.org/doc/html/rfc8174) when, and only when,
they appear in all capitals. Because nothing here is wire-facing (except where
this proposal restates MSC4500 obligations), these terms bind an implementation
only to the extent that it claims to implement this structure; an implementation
that does not adopt the HAMT is unaffected.

## Background

Matrix homeservers spend a massive portion of their CPU and I/O budget managing
state resolution and querying historical room states. Existing implementations
suffer from systemic trade-offs:

1. **Delta chains / snapshot cliff:** To avoid rewriting massive $O(S)$ state
   maps on every event, engines like Synapse write $O(1)$ deltas but must
   periodically issue a burst $O(S)$ full-snapshot write to prevent read-latency
   degradation as the chain grows — it doesn't stall the room, but it is a
   large, spiky write that recurs every `MAX_STATE_DELTA_HOPS` events and whose
   cost is unavoidably tied to current room size. Historical point-queries
   require fetching the snapshot and decompressing the delta chain in memory.
2. **Branch obliviousness:** Engines using auto-incrementing integers for local
   State Group IDs cannot detect when two independent forks resolve to the exact
   same state, resulting in redundant storage and redundant state resolution
   math and disk I/O.
3. **Local-only state identity:** Engines that attempt to fix branch
   obliviousness by hashing the state (e.g., Conduit's `shortstatehash`) still
   compute that hash over locally-assigned short IDs. The hash is no more
   portable than the integer it replaces — it can only ever be compared against
   another hash produced by the same server's local ID allocation, so two
   servers that resolve to identical state still can't recognize it without an
   $O(S)$ materialized comparison. (The naive sort-then-hash construction also
   costs $O(S \cdot \log S)$ CPU, but that tax is on the order of a millisecond
   for realistic $S$ and isn't the load-bearing defect — local-only identity
   is.)
4. **Lifecycle bursts and merge views:** Room upgrades create a replacement room
   and re-establish replicated state and membership under a new `room_id`;
   operators also want to present several overlapping rooms as one. Both are
   bursty — an upgrade's re-join wave is thousands of state appends in a short
   window, and a merge either materializes an $O(S)$ union or forces every read
   to fan out. Delta chains make the upgrade burst worse: each new room starts a
   fresh chain and pays the snapshot cliff again. Persistent roots also make a
   local merged view cheap to undo.

[MSC4500](4500-state-accumulators.md) introduces `LtHash16` as a wire-facing
state accumulator. [MSC4511](4511-a-topological-metadata-query-api.md) sketches
Merkleized metadata as future work. This proposal bridges the two by defining a
local indexing structure: an **Augmented HAMT**.

## Proposal

Implementations MAY back their persistent state storage and live resolved state
maps with an immutable, structurally-shared 32-way CHAMP-style (Compressed Hash
Array Mapped Prefix) trie.

### Data structure

The state map `(type, state_key) -> event_id` is stored in the HAMT.

- **Internal nodes:** Contain a 32-bit `datamap` (marking inlined-entry
  children) and a 32-bit `nodemap` (marking internal-node children). CHAMP
  inlines leaf entries directly into the parent node rather than boxing them as
  child nodes, so each internal node also caches a subtree digest used to skip
  unchanged subtrees during delta isolation (below). By default this is a
  256-bit hash keyed with the namespace's `structural_key` (the room's
  `room_id`; see below), computed over the two bitmaps, every inlined
  `(type, state_key, event_id)` tuple marked in `datamap`, and the digests of
  every child marked in `nodemap` (see Security considerations for why this is
  the default, and for the optional stronger variant). This digest is over
  logical content only — the bitmaps and the (key, digest) pairs they index —
  never over physical array layout. A reference layout may pack inlined entries
  from the front of a single backing array and child pointers from the back;
  that packing choice MUST NOT leak into the digest, or independently-written
  implementations produce non-reproducible digests for identical content.
- **Full-depth collisions:** At maximum depth (52 levels; see Routing (profile
  `v1`)), distinct keys can still share all 256 routing bits. `v1` has no
  collision node: an implementation MUST reject such a collision with an
  explicit error at build and mutation time. Because `structural_key` is public
  (`room_id`) and an attacker can choose state keys, forcing full-depth
  exhaustion is a birthday collision search costing about $2^{128}$ hash
  evaluations (see Fast delta isolation), not a $2^{256}$ second-preimage
  attack. Rejecting a collision means the resulting state group cannot be
  persisted locally, wedging the room on that server (a local liveness failure).
  Because $2^{128}$ remains computationally infeasible, this liveness risk is
  accepted as an implementation trade-off.
- **State-group root:** MUST cache the true, unkeyed `LtHash16` lattice for the
  entire state group — this is the wire-facing accumulator MSC4500 defines, and
  it is what makes the root reproducible across servers and safe to use as the
  deterministic State Group ID (below). It is maintained independently of
  whatever digest scheme internal nodes use for subtree skipping. The root MUST
  NOT be derived from structural hashes: a keyed or otherwise server-local value
  would not be comparable to another server's accumulator, which would defeat
  the point of building this structure on top of MSC4500. Implementations SHOULD
  also cache a 32-byte `BLAKE3-256(lattice)` alongside it — the collapse of the
  `msc4500:lthash16:blake3:v1` profile (see Dependencies), so this introduces no
  new primitive beyond that profile — so the common-case root comparison is a
  cheap fixed-width equality check rather than a 2048-byte one, while the full
  lattice is retained for homomorphic incremental updates.

**Canonicality invariant.** Non-canonical shape does not affect the soundness of
the root's lattice-based equality: the lattice is a shape- and order-independent
sum over subtree contents, so equal lattices always imply equal content
regardless of trie shape. But canonical shape is load-bearing everywhere else
this proposal relies on it. Under the default keyed internal-node digest (Data
structure, above), the digest is computed over the bitmaps themselves, so two
equal-content subtrees with different shape — one inlining an entry the other
has boxed into a child — produce different digests outright; non-canonical shape
doesn't just slow subtree skipping down, it defeats it, and every comparison
falls through to deep diff. Canonical shape is also required for
pointer-identity sharing (step 1 of delta isolation below, and deduplication
generally), which only pays off if identical content actually converges to
identical node objects; and for the deep-diff step itself, which pairs
`datamap`/`nodemap` bits positionally between $A'$ and $B'$ and needs a defined
answer when one side has inlined an entry the other has boxed into a child — an
undefined shape under deletion makes that comparison ambiguous, not merely less
efficient. CHAMP gives canonical shape under insertion — shape is determined
purely by hash-prefix and bitmap occupancy, independent of insertion order — but
**not** under deletion unless implementations enforce the standard CHAMP repair
invariant: when a removal leaves a node holding a single entry and no children,
that entry MUST be inlined into the nearest ancestor with other content, rather
than left as a degenerate single-entry node. Skipping this repair reintroduces
insertion-order-dependent shape and breaks subtree skipping, pointer-identity
sharing, and positional deep-diff across otherwise-identical state maps.

### `O(1)` State group ID generation & deduplication

Instead of opaque database integers or $O(S \cdot \log S)$ sort-and-hash
routines, implementations use the `LtHash16` lattice cached at the HAMT root as
the deterministic State Group ID.

Because `LtHash` is homomorphic, the ID for a new state is computed in $O(1)$
time by taking the previous root's lattice, subtracting the removed state event,
and adding the new state event. If two independent network branches resolve to
the exact same state, their root lattices will naturally collide, allowing the
server to instantly deduplicate the state group without $O(S)$ comparisons.

The 2048-byte lattice itself is a poor primary key — 256× the width of an int64
in every index entry, B-tree page, and foreign-key reference that points at a
state group. Implementations SHOULD key the state-group table on
`BLAKE3-256(lattice)` (32 bytes — the `msc4500:lthash16:blake3:v1` collapse) and
store the lattice as the row value, updating it homomorphically in place;
foreign references then carry the 32-byte key, not the full lattice.

### Write-path cost and snapshot-cliff elimination

Each state append (join, profile update, ban, etc.) writes $\log_{32}(S)$ trie
nodes along the path from the changed leaf to the root. For a room with
$S = 50{,}000$ state events, $\lceil \log_{32}(50{,}000) \rceil = 4$ node writes
— that bound holds up to $S \approx 1.05 \times 10^6$, which already covers
every real Matrix room; the largest known rooms sit in the $10^5$–$10^6$ range,
not the $10^8$–$10^9$ scale where the depth would climb to 6. This replaces the
legacy delta-chain append plus periodic $O(S)$ full-snapshot rewrite.
Synapse-lineage engines pay that $O(S)$ snapshot cost only periodically, once
the delta chain exceeds a hop ceiling (`MAX_STATE_DELTA_HOPS`, default 100), so
the honest comparison is against an _amortized_ $O(S / 100)$ per-**state-event**
legacy cost, not against the unamortized $O(S)$ figure — and since that
denominator counts state events specifically, not all room traffic, the true
amortized cost per state event is higher than a per-room-event framing would
suggest.

Counting rows alone favors the HAMT by roughly two orders of magnitude (~4
writes vs. ~500 amortized row-equivalents at the hop ceiling for our 50,000-
event room), but that comparison ignores that every HAMT node now carries a
subtree digest it didn't before (see Data structure). In bytes, using the
default 256-bit keyed-hash digest (32 bytes/node): 4 nodes × (~1KB CHAMP
payload + 32B digest) ≈ 4.1KB, against ~500 rows × ~100B ≈ 50KB — still roughly
a 12× win. Under the optional full-lattice-per-node variant (2048 bytes/node): 4
nodes × (~1KB + 2KB) ≈ 12KB against the same 50KB — closer to 4×. (The ~1KB
CHAMP payload figure is an assumption that swings with node occupancy, not a
fixed constant, and both figures are pre-compaction — see Write amplification in
Trade-offs for the multiplier an LSM-backed store adds on top, which the legacy
side's own snapshot-row storage is not exempt from either.) What survives
regardless of digest variant is that there is no full-$S$ structure ever
rewritten in one step; the mechanism behind that claim follows below.

The byte comparison above measures volume moved, not access pattern, and the
second axis favors the HAMT independently of the first — not because HAMT reads
are non-dependent (Trade-offs below is explicit that they are: point queries
cost $\log_{32} S$ serial, unprefetchable hops, same as any trie), but because
of how many dependent hops each side needs and how likely each hop is to already
be hot. Writing the new root costs $\log_{32}(S)$ dependent reads to descend the
existing trie — ~4 hops at $S = 50{,}000$ — followed by $\log_{32}(S)$
sequential appends of the resulting fresh nodes, since trie nodes are immutable
and nothing existing is ever mutated in place; the append itself is sequential,
the update as a whole is descend-then-append. Crucially, the top few levels of
that descent are shared across every state group in the room, so they stay
resident in cache under any realistic access pattern — effective _uncached_
dependent hops are closer to 1–2, not 4. Reconstructing current state from a
delta chain, by contrast, walks up to the full `MAX_STATE_DELTA_HOPS`
(default 100) predecessor pointers, and each chain is walked once and evicted —
delta rows have no equivalent of the trie's shared, permanently-hot upper
levels. The real comparison is dependent-hop count under realistic caching (~1–2
vs up to 100), not "dependent vs. not." Each of those hops is a serialized round
trip that can't be overlapped with the next, so the gap compounds as _latency_,
not just I/O volume — this holds on NVMe, and holds harder still on
network-attached storage, where per-hop latency runs tens of times higher than
local flash. This dependent-hop asymmetry is also why the win isn't a fixed
constant factor: the legacy side's cost grows with room size ($O(S)$
unamortized, $O(S/100)$ amortized against the hop ceiling), while the HAMT's
grows with $\log_{32}(S)$, so the gap between them widens, without bound, as
rooms grow — this design isn't merely faster today, it's what keeps per-append
cost from growing polynomially with room size at all. The HAMT root is already a
fully materialized, queryable snapshot after every append, so no replay of a
dependent chain is ever needed to produce one — that is what eliminates the
snapshot cliff in Background item 1.

### Bounded write-ahead delta overlay

A local store MAY buffer a bounded number of state deltas over a base CHAMP root
before publishing a new snapshot. This is a single-room write-ahead overlay, not
the multi-room merge view described under Room merging; the two overlays share
the word but not the data structure or the correctness argument.

- Each published snapshot needs a metadata row
  `(state_group_id, base_root_hash, overlay_seq)`, roughly 48–56 bytes, plus
  about 82 bytes per delta entry. At $\Delta < 64$ this is roughly 135 bytes per
  operation.
- That remains more than 20× below an unbuffered spine write — reported at
  3,553 bytes/op for CHAMP and 6,781 bytes/op for a B+tree at
  $n = 32{,}768$ — when $\Delta < 64$.
- If a branching DAG persists a copy-on-write ordered-map overlay per snapshot
  so forks do not force immediate base-tree compaction, each snapshot writes
  roughly 200–400 bytes of overlay nodes, narrowing the gap.
- The overlay MUST compact into CHAMP before the base root's retention or
  point-query latency crosses the chosen bound. The exact crossover is
  workload-dependent.

Before adopting a buffered overlay in production, implementations SHOULD
benchmark bounded delta windows (for example, $\Delta < 64$) with explicit
per-snapshot metadata bytes included against unbuffered CHAMP spine writes.

### Fast delta isolation algorithm

When comparing two state maps (e.g., $A$ and $B$) during a deep rebuild or
network split, the delta $\Delta$ can be extracted without delta chain
decompression in $O(|\Delta| \cdot \log_{32} S)$ time:

1. **Structural sharing:** Recursively walk the HAMT. If the pointer identities
   of node $A'$ and node $B'$ match (same process, same in-memory trie), skip
   the subtree in $O(1)$.
2. **Digest comparison:** Otherwise (e.g., across process boundaries or database
   reloads), compare the cached subtree digests of $A'$ and $B'$ — by default
   the 256-bit `structural_key`-keyed hash, or the full unkeyed `LtHash16`
   sub-lattice under the optional stronger variant (see Security
   considerations). If they match, skip the subtree. The strength of this check
   comes from the digest's width and the underlying hash's collision resistance
   — and, for the keyed variant, from the attacker's inability to target a
   digest computed with a secret they don't have — not from homomorphism, which
   only buys cheap $O(1)$ composition when a digest is updated incrementally.
   The root is a deliberate exception to the default keyed scheme, not an
   oversight: under the default variant every other level compares keyed 256-bit
   hashes, but the root always compares the mandatory unkeyed lattice, because
   the root's comparison MUST be reproducible across servers (it is the State
   Group ID) while internal-node comparisons never leave the local server.
   Applied at the root, this is the $O(1)$ whole-state-map convergence check
   described above, and implementations SHOULD compare the cached
   `BLAKE3-256(lattice)` there rather than the full 2048 bytes, for the same
   reason.
3. **Deep diff:** Only when digests differ, walk the two nodes slot by slot (the
   32 slots indexed by the 5-bit hash fragment at the current depth) and
   classify each slot by what each side holds there: empty, an inlined entry
   (`datamap` bit), or a child subtree (`nodemap` bit). The result is two lists:
   `added` (entries present only in $B$, or whose value in $B$ differs) and
   `removed` (entries present only in $A$, or whose value in $A$ differs). An
   entry whose value changed MUST appear in both lists, with its respective
   value. For each slot:

   <!-- markdownlint-disable MD013 -->

   | $A$ holds | $B$ holds | Action                                                    |
   | --------- | --------- | --------------------------------------------------------- |
   | empty     | empty     | Nothing.                                                  |
   | entry     | empty     | `removed` ← the entry.                                    |
   | empty     | entry     | `added` ← the entry.                                      |
   | entry     | entry     | Equal key and value: nothing. Otherwise compare as below. |
   | subtree   | empty     | `removed` ← every entry reachable under the subtree.      |
   | empty     | subtree   | `added` ← every entry reachable under the subtree.        |
   | subtree   | subtree   | Recurse (steps 1–3) on the pair of children.              |
   | entry     | subtree   | **Cross-kind slot**; see below.                           |
   | subtree   | entry     | **Cross-kind slot**; see below.                           |

   <!-- markdownlint-enable MD013 -->

   For two inlined entries in the same slot with different keys, both are
   reported (the $A$ entry in `removed`, the $B$ entry in `added`). With the
   same key and different values the key appears in both lists.

   **Cross-kind slots.** A slot holds an inlined entry on one side and a child
   subtree on the other whenever an insertion on one side forces an existing
   entry down a level (or a removal on one side collapses a subtree back to an
   entry, per the canonicality invariant above). The two sides cannot be paired
   positionally, because the entry's key may or may not live inside the other
   side's subtree. Implementations MUST NOT treat the slot as "entry removed,
   subtree added" (or the reverse) wholesale: the entry is very often also
   present, unchanged, inside the subtree, and reporting it as both removed and
   added puts an unchanged key in $\Delta$. That is a false delta, not merely an
   inefficiency: downstream consumers (forward repair, rollback, merge undo)
   would treat an untouched state key as modified. Instead, implementations
   MUST:
   1. Visit every entry reachable under the subtree side, resolving non-resident
      children as needed. This states the required result, not a buffering
      requirement: an implementation MAY look up $k$ in the subtree first
      ($O(\log_{32} S)$) and then stream the remaining entries straight into the
      output, as long as the output is the same.
   2. Let $(k, v)$ be the lone entry on the other side. If the subtree contains
      exactly $(k, v)$ (same key **and** same value), the two cancel: emit
      nothing for $(k, v)$.
   3. Otherwise emit $(k, v)$ into the list matching the entry's side (`removed`
      if the entry is in $A$, `added` if it is in $B$).
   4. Emit every other subtree entry into the list matching the subtree's side
      (`added` if the subtree is in $B$, `removed` if it is in $A$). This
      includes an entry with key $k$ but a different value, which is what makes
      a changed value appear in both lists.

   Under the canonicality invariant (no single-entry subtrees), every subtree
   entry other than at most one cancelled entry is itself in $\Delta$, so the
   enumeration is charged to $|\Delta|$. Non-canonical input is a malformed node
   (see Errors below), so the bound is never at risk.

   **Errors.** Delta isolation has three failure modes, and any of them MUST
   abort the whole computation immediately and return an error to the caller; an
   implementation MUST NOT return a partial or unverified delta:
   - _Resolver or integrity failure:_ a non-resident node cannot be fetched, or
     the fetched node fails its integrity check. The resolver MUST recompute the
     node's structural BLAKE3 digest from its canonical contents and reject a
     mismatch with the structural digest requested by the parent. This is not
     the root's `BLAKE3-256(lattice)` collapse: the parent pointer names the
     structural node digest. This check ensures the walk emits entries from the
     node the parent actually references, rather than from different or corrupt
     bytes.
   - _Malformed node:_ the decoded node violates the format or canonicality
     rules, including overlapping `datamap` and `nodemap` bits, bitmap popcounts
     that disagree with packed-array lengths, or a subtree containing fewer than
     two entries where canonicality requires collapse. Treat malformed nodes as
     integrity failures; do not attempt a best-effort diff.
   - _Depth exceeded:_ the walk would descend beyond the 52 routing levels
     supported by a 256-bit hash and 5-bit fragments (the same limit that makes
     insertion fail, below). A well-formed trie cannot reach this; hitting it
     means corrupt input.

### Routing (profile `v1`)

The `structural_key` is the room's `room_id`: public and known to anyone who can
address the room. It gives every server processing the same room the same
namespace without key distribution or rotation. It provides no secrecy against
an attacker targeting that room. Implementations MUST derive routing hashes
locally; they MUST NOT accept a wire-supplied routing hash in place of hashing
the state key locally.

For profile `v1`, the routing hash of a state-map key is:

```text
route_hash = BLAKE3( u64le(len(structural_key)) || structural_key
                   || "rezzy:hamt:route:v1" || 0x00
                   || key_bytes )

key_bytes  = u32le(len(type_utf8)) || type_utf8
          || u32le(len(state_key_utf8)) || state_key_utf8
```

All lengths are byte lengths, and `type` and `state_key` are encoded as UTF-8.
The routing domain string differs from the node-digest domain, so routing and
node-digest inputs cannot be confused. For non-state-map uses, `key_bytes` is
the key's canonical HAMT codec encoding; the state-map encoding above is the
only one `v1` defines.

At depth $d$ (0-based), the slot is bits $5d$ through $5d+4$ of the routing
hash, where bit 0 is the least-significant bit of the first hash byte and the
32-byte BLAKE3 output is interpreted as a 256-bit little-endian integer.
Equivalently, `slot = (route_hash_as_u256_le >> (5 * d)) & 0x1f`. Depths 0
through 50 use five bits each; depth 51 uses the single remaining bit (bit 255),
so its slot is 0 or 1. This yields 52 levels.

With a 256-bit BLAKE3 routing hash and 5-bit fragments, the maximum depth is 52
levels: 51 levels consume 255 bits and the last consumes the remaining bit.
Finding two attacker-chosen keys that collide across all 256 routing bits is a
birthday search of about $2^{128}$ hash evaluations, not a second-preimage
search of $2^{256}$.

A shorter shared prefix has two different costs. Aiming one chosen key at a
fixed existing key's prefix of $k$ full 5-bit levels costs about $2^{5k}$ hash
evaluations; finding _any_ pair that shares such a prefix costs about
$2^{5k/2}$. The latter is the accidental-collision bound; the former applies to
an attacker who controls state keys and targets a chosen honest key. Uniformly
random keys already share prefixes by chance: in a room with $10^6$ state
entries, some pair shares about 8 levels, so an attacker who pays for $k=10$
gains only about two levels over the natural maximum in a large room. A short
collision prefix does not cause a rejection, but it inflates per-key write
amplification, storage, and cross-kind enumeration depth in the affected subtree
only; it does not affect correctness or digests. Rate-limiting, admission
control, and a per-room maximum-depth watchdog mitigate targeted grinding, but
do not remove it. A full-depth collision MUST be rejected with an explicit error
at build and mutation time.

Rejecting a full-depth collision preserves correctness but can prevent that
server from persisting an otherwise federation-accepted state group, wedging
that room locally. This is a liveness failure, accepted at the estimated
$2^{128}$ birthday cost. A deployment may instead derive the structural key with
BLAKE3's derive-key mode, using a fixed context string and
`server_secret || room_id` as key material. This secret removes offline
precomputation: an attacker must submit chosen-key state events for the server
to hash, making the search online and rate-limited; induced tree depth or write
cost may reveal progress. That mode is a separate, server-local profile: it
cannot claim `v1` cross-implementation digest equality. The secret MUST remain
stable across restarts or the persisted HAMT MUST be rebuilt. With the default
public `room_id` key, namespacing alone does not raise the targeted collision
cost. If maximum depth is reached during insertion, the builder MUST return an
error rather than panicking or silently overwriting entries.

**Reference implementation.** `rezzy` implements the core delta walk
(`isolate_delta`/`diff_hamt_nodes` in `hamt/delta.rs`), including the
lattice-then-structural-hash short-circuit in step 2 and recursive bitmap walk
in step 3 (cross-kind slots are handled by `diff_leaf_subtree`, rezzy commit
`8980b7dc`). Its generic traversal propagates resolver failures and
maximum-depth errors. It does not itself recompute the requested structural hash
for a node returned by a resolver, or validate malformed resident-node encoding;
those checks belong to the storage and decoding layer and remain an audit item.
Its doc comment states the same $O(|\Delta| \cdot \log_{32} S)$ bound.
Production callers (`build_hamt`, `persist_mutations`) use
`key_path_hash(structural_key, key)`, which hashes keys in the public `room_id`
namespace and does not use a local secret; custom `key_hash` closures are
test-only. `rezzy` rejects bucket overflow at maximum depth with
`HashCollision`. Implementations targeting this MSC in Rust can use the walk
while implementing the integrity and canonical-format checks required by Errors.

**Producer-tracked deltas dominate isolate_delta, not the reverse.** Delta
isolation exists for the case where two states must be compared with no prior
relationship recorded between them (e.g., a state fork rediscovered after a
network partition, or a deep historical rebuild). It is not the preferred way to
obtain a delta when one is knowable for free at the point a new state is
produced: a single linear state change (one PDU altering one
`(event_type, state_key)`) never needs step 1–3 at all — the change is already
$O(1)$ to name and $O(\log_{32} S)$ to apply via a persistent insert/remove
against the prior root (see Write-path cost, above). Even a multi-way
state-resolution merge already computes its conflicted-key set as part of
resolving conflicts; that set _is_ the delta, at zero additional cost, whenever
the resolver is in a position to report it. `isolate_delta` is the fallback for
the residual case — comparing two already-opaque resolved states with no
recorded provenance between them — not the default path for every state
transition. An implementation that reaches for `isolate_delta` (or, worse, a
full flat-map comparison) on every state change where provenance was actually
available has reintroduced an unnecessary $O(S)$-or-worse step ahead of a change
this MSC's write path already makes $O(\log_{32} S)$ or, at worst,
$O(|\Delta| \cdot \log_{32} S)$.

### Optional: typed roots (per-event-type partitioning)

Implementations MAY additionally partition the flat HAMT described above by
event type, trading a small amount of write-path complexity for cheaper
type-scoped bulk reads (e.g. "all `m.room.member` state," the most common
non-point Matrix state query):

```text
TypedRoot
 ├── structural_hash   local, keyed directory identity (see below)
 ├── state_group_id    the same unkeyed State Group ID as the flat root
 └── directory (sorted by event_type)
       event_type -> subtree_hash   -- one flat HAMT per event type
```

A type-scoped read resolves the directory, then traverses only the matching
subtree, at a cost of $O(\log_{32} S + S_T)$ rather than $O(S)$ for the matching
type's state size $S_T$. This is a read-side optimization only: it does not
create key ordering, and a request that isn't type-scoped (a state-key range, an
arbitrary predicate) gets no benefit from it.

**Normative-in-spirit caution for any implementation adopting this extension:**
the directory itself MAY use a cheap, local, keyed digest as its own structural
identity (parallel to an internal HAMT node's keyed digest in Data structure,
above) — but the typed root's `state_group_id` MUST remain the same unkeyed
`LtHash`-derived identity the flat root would produce for identical logical
content, computed directly from the full set of
`(event_type, state_key, event_id)` entries (`LtHash` addition is commutative
and associative, so summing it per event-type subtree and then combining is
exactly equivalent to summing it once over the flat list — but only when every
entry contributes through the identical encoding exactly once). It MUST NOT be
derived from, or replaced by, a combination of the subtrees' keyed structural
hashes: doing so silently produces a server-local, non-homomorphic value in the
one field this MSC requires to be cross-server comparable, defeating the `O(1)`
deduplication this proposal exists to provide. An implementation adding this
extension can verify the equivalence with a direct test — construct the same
logical state both ways and assert identical `state_group_id` — rather than
assume the composition is correct by inspection.

### Reference node encoding (profile `v1`)

Internal-node digests are local (they are never compared across servers), but
the `v1` profile defines their exact bytes and routing so that independent
implementations produce identical digests for identical logical content. An
implementation that claims the `v1` profile MUST produce exactly these bytes and
MUST route keys as specified in Routing (profile `v1`). The encoding is also
given so tooling can inspect a store written by another implementation. All
integers are little-endian. The optional unkeyed sub-lattice variant is a
different digest profile and cannot claim `v1`.

```text
node_bytes = "MTHN" || 0x01
          || datamap  (u32) || nodemap (u32)
          || leaf_count (u32) || child_count (u32)
          || for each inlined entry, in ascending slot order:
                 enc(key) || enc(value)
          || for each child, in ascending slot order:
                 child_digest (32 bytes)

digest = BLAKE3( u64(len(structural_key)) || structural_key
              || "rezzy:hamt:structural-hash:v1" || 0x00
              || node_bytes )
```

`leaf_count` and `child_count` MUST equal the population counts of `datamap` and
`nodemap`, the two maps MUST NOT overlap, and a decoder MUST reject a node that
violates any of these. `enc` for a byte string or UTF-8 string is a `u32` length
followed by the bytes. The digest covers the child digests, not the child
contents, so a node's digest commits to its whole subtree.

**Test vectors.** For `structural_key = "msc00dc-v1-vector"` and `u32` keys /
`u64` values (both encoded as fixed-width little-endian), the following pin the
framing above:

```text
empty node (all four bitmaps/counts zero):
  bytes  = 4d54484e0100000000000000000000000000000000
  digest = f0cb00d917e34157ac77194aef5f8d5c08e3354cc1e906e9e27aacd694f66f39

one inlined entry, key 7, value 11:
  bytes  = 4d54484e0101000000000000000100000000000000070000
           000b00000000000000
  digest = ed8046385b1f534b200a30bfd03969e6db750985bf0bde30e3a3aed6b44d3ea1

one inlined entry plus one child digest of 0x42 × 32:
  bytes  = 4d54484e0101000000020000000100000001000000070000
           000b00000000000000424242424242424242424242424242
           42424242424242424242424242424242
  digest = 26958d9d40561768e634674135dc1a12f368d1fb2b8e6cac217e6b41ea15804b
```

These vectors cover node encoding and digest framing; conformance case 12 also
exercises routing and slot ordering.

### Bounded forward repair

Where an implementation retroactively repairs descendant state groups after a
merge point or state reset — this is not universal; many Synapse-lineage engines
resolve only at the forward extremities and leave already-persisted descendants
alone, making resets sticky rather than self-healing — the repair walk can be
bounded by distance-to-convergence rather than by full subtree depth: each edge
into a descendant state group halts recomputation the first time the recomputed
root lattice matches the lattice already persisted for that state group. The
bound is per **edge**, not per branch, because branches merge: a descendant
reachable through both a converged parent and an unconverged parent still
requires recomputation via the unconverged edge, and the walk as a whole only
terminates once every live edge has converged. This requires per-state-group
root lattices to be **persisted at write time**, not recomputed on demand — an
implementation that recomputes rather than stores the lattice gets no benefit
from this bound, because reaching the comparison still requires materializing
the state it was meant to avoid materializing. This is a storage-layer
obligation on any engine adopting this proposal.

### Room upgrades: burst cost

Under [MSC1501](1501-room-version-upgrades.md), upgrading a room creates a fresh
room with a new `room_id` and tombstones the predecessor. The server replicates
power levels, join rules, topic and similar state into the successor, and every
member joins again. Two costs follow, and only one of them is a storage cost:

- **The replication and re-join burst** is a sequence of ordinary state appends.
  Each costs $O(\log_{32} S)$ new nodes against a shared upper trie, with no
  `MAX_STATE_DELTA_HOPS` snapshot and no delta-chain replay. For the
  10,000-member, 200-server upgrade quantified in
  [00FC §7](00FC-self-certifying-identities.md), that removes the periodic
  $O(S)$ rewrite underneath the queue. It does not reduce the number of events,
  their authorization cost, or their federation cost — a storage engine cannot
  eliminate a federation backlog caused by event volume.
- **The successor's state is not the predecessor's state.** Replicated entries
  are new events in the new room: their event IDs commit to the new `room_id`,
  and their `auth_events` resolve inside it. Membership entries in particular
  cannot be carried over, because a predecessor join event does not authorize
  anything in the successor. A state map seeded from the predecessor root would
  therefore answer `(type, state_key)` with events that are not in the room, and
  would expose predecessor-only state (aliases, custom events, the old
  `m.room.create`) that the successor never adopted.

For those reasons, **under MSC1501 an upgrade is not a copy-on-write clone of the
predecessor root**, even though both roots are persistent. No leaf is shareable
across the boundary, so no internal node is either. Reusing the predecessor's
`structural_key` does not change this: it can make routing and internal digests
comparable across rooms, but leaves whose `event_id` values differ still produce
different subtrees, and the namespace separation described in Fast delta
isolation is weakened for no storage benefit. Implementations SHOULD keep the
default `room_id` key for upgrades and MUST NOT seed the successor's map with
predecessor entries.

That conclusion is specific to today's wire model. A future room version that
carries the predecessor's state by reference (see the draft
[lineage-scoped room upgrades](00DD-lineage-scoped-room-upgrades.md)) could
retain `(type, state_key) -> $old_event_id` at genesis. Only then would the
successor's leaves be identical to the predecessor's and an $O(1)$ root-pointer
clone become physically real. The local key for that clone is the immediate
predecessor's structural key (`carryover_anchor_id`), not necessarily the
lineage's first room ID: an earlier MSC1501 upgrade may already have changed the
key. This proposal does not define that wire format, and an implementation MUST
NOT assume it when serving MSC1501 rooms.

### Room merging and $O(1)$ reversible undo

Matrix deployments accumulate parallel or historical rooms among the same cohort
(ad-hoc group chats, split migration rooms, topic-adjacent channels) that
operators want to present as one conversation, with the ability to undo the
merge if conflicts or side effects appear. The wire model does not define an
in-place merge of distinct rooms: `room_id` and event IDs are immutable, a state
event is only meaningful in the room named inside it, and MSC1501 lists
server-side merging of old and new rooms as a dismissed solution. A local merged
**view** is still useful, and persistent roots make it cheap and reversible.

Unlike an upgrade, a merge view does not require the member rooms to share event
IDs, so it can avoid materializing a union at all:

- **Overlay root.** A small map of explicit conflict resolutions plus ordered
  references to the member rooms' roots. A read checks the overlay first, then
  each member root in priority order. Only conflicting keys are materialized.
  The view's lattice is the highest-priority member's lattice, plus every
  lower-priority entry whose key is not already present, with overlay winners
  substituted. Walking the smaller member's entries and probing the others to
  build the conflict set costs $O(S_{\text{small}} \cdot \log_{32} S)$. New
  conflicts that arise after the merge default to member priority order unless
  an explicit overlay resolution is added. Each member-room update probes the
  other $m-1$ member roots to detect newly shadowed keys. It subtracts the
  lower-priority contribution and adds the winner (or restores the next priority
  entry on deletion), for $O(m \cdot \log_{32} S)$ work; the overlay need not be
  rebuilt.
- **Materialized union root.** A flat HAMT over the union with a deterministic
  conflict policy (for example, greatest `origin_server_ts`, then lowest event
  ID). This costs one full pass over the union once, then $O(\log_{32} S)$ per
  append. Every leaf must be re-inserted, because member tries are keyed and
  routed in different namespaces and their subtrees are not comparable; there is
  no cross-room subtree sharing to exploit. The union MUST use its own
  merge-group `structural_key`, not any member's `room_id`, so its internal
  digests are local to the view.

The merged view's State Group ID is a local content identifier computed from the
selected entries, not by taking a member's root digest: a two-room union is
$\text{LtHash}(A)$ plus each entry of $B$ whose key is absent from $A$, with
$A$'s contribution subtracted and the winner added for every conflicting key.
Implementations MUST NOT advertise that value as an MSC4500 State Group ID: no
other server can reproduce it without the same member set, priority order and
conflict policy.

**Undo.** Both forms are additive. The member roots are untouched and stay
pinned while the merge exists, so undo is dropping the overlay or union root and
restoring the previous root pointers — an $O(1)$ metadata change, not a data
deletion. This is the same pinning discipline as branch-aware garbage collection
(Trade-offs, below): the merged root and every member root behind it are
retained roots for as long as undo remains possible. An implementation that
rewrites a member root in place, or reclaims the merged root eagerly, cannot
offer undo.

**Limits.** A merged view is a local read convenience: it MUST NOT be used for
event authorization, state resolution, or federation, and it MUST NOT disclose
state from a member room to a user who could not already read that room. A merge
that other servers accept as one room needs a room-version-level change — for
example a multi-`predecessor` create event with cross-room state references —
which is outside this proposal.

## Trade-offs

Replacing legacy delta chains with a persistent HAMT introduces specific costs:

- **Dependent reads:** Point queries require $\log_{32} S$ dependent node
  fetches (e.g., ~4 for a room with 50,000 state events) rather than a single
  hash-table probe. These are serial and unprefetchable — each fetch depends on
  the previous — so they cannot be parallelized the way a single indexed read
  can. How many become cold I/O depends on the store's layout: the upper levels
  are a small bounded set (one root, at most 32 nodes at level 1, at most 1024
  at level 2) that an implementation can keep resident, but only if its node
  keys cluster them; a purely content-derived key scatters them across the
  keyspace, so residency is paid per cache block rather than per node. This is a
  real cost relative to a single-probe index, not a wash relative to delta
  chains: see Write-path cost, above, for why the comparable legacy figure (up
  to `MAX_STATE_DELTA_HOPS`, uncached) is worse on both hop count and cache
  locality, not merely also-dependent.
- **Write amplification:** Each state append writes $\log_{32} S$ nodes instead
  of one delta row (see Write-path cost, above). On an LSM-backed store this is
  compounded further by compaction, which typically rewrites each node an
  additional 10–30× over its lifetime; the write multiplier SHOULD be evaluated
  against the specific storage engine, not assumed away by the $\log_{32} S$
  figure alone.
- **Subtree-digest memory footprint:** Caching a digest at every internal node,
  not just the state-group root, is memory pressure that scales with total
  distinct nodes — structural sharing means this is _not_ state-group-count ×
  nodes-per-group (that double-counts nodes shared across groups); the live
  figure is closer to $S/31$ internal nodes for the first trie (~1,600 nodes at
  $S = 50{,}000$) — a full-occupancy lower bound; sparse occupancy at shallow
  depths pushes the real count higher — plus ~4 new nodes per subsequent state
  group. At the default 32-byte keyed-hash digest this stays modest even at
  Synapse scale. The optional full-lattice-per-node variant (2048 bytes/node) is
  the one that reaches into the gigabytes and is the cost an operator will
  notice first, independent of read/write latency — treat the two digest
  variants (see Security considerations) as distinct memory budgets, not one
  number.
- **Garbage collection:** Because nodes are structurally shared across arbitrary
  live state-group roots, a node MUST NOT be deleted until it is unreachable
  from every retained root. A pairwise old-root/new-root delta is sufficient to
  reclaim nodes only on a strict linear chain where the old root has no other
  live descendants; Matrix forks and unconverged forward extremities violate
  that assumption. Implementations therefore need either multi-root
  mark-and-sweep, or branch-safe reference counting based on live-root pins and
  persisted parent-to-child edges. In the latter model, publishing or retiring a
  root changes its root pin, while deleting a zero-reference node recursively
  releases its child edges. An occasional multi-root reachability audit remains
  useful for detecting bookkeeping or crash-recovery errors, but need not be the
  normal reclamation path. Root pins similarly protect the original room roots
  behind a reversible merge view, which are not referenced by a live DAG edge.
  This is logical reclamation only: compacting sparse pages, tombstones,
  append-only segments, or LSM levels is a separate backing-store
  responsibility.
- **Auth-chain sorting:** While this structure optimizes state resolution delta
  extraction, implementations MUST still fetch the auth-chain to topologically
  sort the isolated $\Delta$; the auth-chain difference is a DAG problem, not a
  trie problem, and is not derivable from a trie diff.

## Potential issues

- **Cross-kind bugs are silent.** A delta algorithm that mishandles an entry
  facing a subtree still produces plausible output: unchanged keys show up as
  removed and re-added, and nothing fails until a consumer acts on the false
  delta. See Conformance tests below; round-trip or self-consistency tests alone
  will not catch this.
- **Shape-dependent code paths.** Any rule that depends on trie shape is only as
  deterministic as the canonicality invariant. Cross-kind slots are expected
  output of correct code, not a sign of corruption.
- **Local-only guarantees.** None of the above is observable on the wire, so a
  non-conforming implementation will not be detected by peers. Conformance is
  the implementer's responsibility.

## Alternatives

- **Raise or eliminate `MAX_STATE_DELTA_HOPS`.** Amortizes the $O(S)$ snapshot
  cost over more events but doesn't remove it, and pushes the other direction: a
  higher ceiling means longer chains, and every point query or state resolution
  pays for the full chain length it lands on, not just the amortized average. It
  also does nothing for branch obliviousness (Background item 2) or local-only
  state identity (item 3) — those require a content-derived,
  cross-server-comparable ID, which a longer delta chain cannot provide by
  construction.
- **Compress snapshots.** Reduces bytes moved per snapshot but not the $O(S)$
  work of assembling one, and does nothing for items 2 or 3 either.
- **Copy-on-write B-tree pages.** Gets structural sharing and immutability,
  which addresses some of the write-amplification and point-in-time-query costs
  above, but a B-tree's node identity is positional (key-range-based), not
  content-derived — two independently constructed trees over identical content
  don't reliably converge to identical page contents the way a HAMT's
  hash-prefix-addressed nodes do, so it doesn't give branch obliviousness or
  cross-server state identity without extra machinery layered on top.
- **Branching factor other than 32.** A 16-way trie roughly doubles depth
  ($\log_{16} S$ vs $\log_{32} S$) for smaller per-node bitmaps (16 bits vs 32
  bits) and a smaller reference layout per node; a 64-way trie roughly halves
  depth for larger nodes. 32 was chosen to align with MSC4500's `LtHash16`
  lattice slot count and existing 32-bit bitmap conventions in comparable HAMT
  implementations, keeping the per-level bitmap machinery (`datamap`/`nodemap`)
  a single machine word; the byte-comparison figures in Write-path cost scale
  with this choice and need to be re-derived for a different branching factor,
  not assumed to hold.
- **Plain HAMT instead of CHAMP.** A plain HAMT boxes every entry as a child
  node regardless of subtree occupancy; CHAMP's compression — inlining leaf
  entries directly into the parent when a subtree holds only leaves — is what
  keeps node density and cache behavior favorable for the shallow, high-fan-out
  tries typical of Matrix room state. That density is the point for this
  workload, not the ordering canonicality CHAMP is more commonly cited for (see
  Canonicality invariant, above, which this proposal needs for a different
  reason: pointer-identity sharing and positional deep-diff, not ordering per
  se).

None of these alternatives address branch obliviousness or local-only state
identity (Background items 2–3) without independently reinventing a
content-derived, homomorphic state identifier — which is what MSC4500's
`LtHash16` already provides, and what this proposal exists to index locally.

## Dependencies

**Accumulator profile.** The lattice and its 32-byte collapse in this proposal
are those of the `msc4500:lthash16:blake3:v1` profile defined by MSC4500:
element expansion to the 2048-byte `LtHash16` lanes uses BLAKE3's
extendable-output function, and the collapse is `BLAKE3-256(lattice)`. This
profile is not byte-compatible with the earlier `SHAKE256` + `BLAKE2b-256`
profile that MSC4500 superseded; an implementation still using that profile
computes a different lattice and State Group ID for the same state. The tag is
versioned so digests from the two profiles cannot be confused.

This proposal has a hard dependency on [MSC4500](4500-state-accumulators.md):
the state-group root's mandatory lattice, the `BLAKE3-256` collapse used for the
cached root digest and state-group table key, and the deterministic State Group
ID scheme in `O(1)` State group ID generation & deduplication (above) all assume
`LtHash16` is available. Without MSC4500, this proposal has no
cross-server-comparable identifier to build the HAMT root around, and reduces to
a purely local delta-chain replacement with no branch-obliviousness or
state-identity benefit.

## Security considerations

The HAMT is a strictly **local indexing aid**. It is never transmitted over
federation, and adopting it requires no change to MSC4511 canonicalization or
any other wire-facing behavior. The wire-facing equality commitment remains the
`LtHash16` digest defined in MSC4500 — which is why the state-group root MUST
cache the true, unkeyed lattice: a keyed or otherwise server-local root digest
could not be compared against another server's accumulator, defeating the point
of building this structure on top of MSC4500.

That locality does not make internal-node digests purely cosmetic, though: the
trie's _contents_ — state keys and event IDs — are adversary-supplied by
federated participants in the room. A cheap, gameable skip test at internal
nodes is a correctness hazard, not just a performance one: a false subtree match
at step 2 of the delta-isolation algorithm causes the server to silently skip a
subtree that actually differs, producing a wrong $\Delta$ and a divergent local
state view. A short non-cryptographic hash (e.g. 64 bits) is grindable in
~$2^{32}$ work by anyone able to mint state events in a shared room, which is
cheap, so that's ruled out.

Two variants close the grinding path at internal nodes, and they are not
interchangeable — the default is a smaller cache _alongside_ the mandatory root
lattice, not a substitute for it:

- **Default: 256-bit hash keyed with the room's `structural_key`.** Cheap (32
  bytes/node), gives a genuine 128-bit collision-security margin rather than the
  ~64-bit birthday bound a 128-bit output would provide, and is the more
  attractive default given the memory analysis in Trade-offs. The default
  `structural_key` is the public `room_id` (see Fast delta isolation, above), so
  the key provides namespace separation, not secrecy: grinding is closed by the
  digest's width and collision resistance, and a shallow-prefix routing
  collision remains the bounded, accepted cost described there. It is not
  homomorphic, so it cannot replace the root lattice for the `O(1)` incremental
  State Group ID updates described above — that still requires the true unkeyed
  lattice at the root, maintained independently.
  - **Local hardening (MAY):** a server that wants the attacker unable to
    precompute collisions for a room it has not yet joined MAY instead derive
    `structural_key = blake3::derive_key(context, secret_and_room)` where
    `context` is `"matrix:msc00dc:structural-key:v1"` and `secret_and_room` is
    `server_secret || room_id`. Here `server_secret` is fixed at exactly 32
    bytes to avoid ambiguous framing. Because these digests are never compared
    across servers, only across reloads of the same server, the secret MUST then
    be persisted and stable across restarts: regenerating or rotating it on boot
    invalidates every cached internal-node digest and routing path on disk,
    forcing a full rebuild before delta isolation can skip anything again. The
    structural key is local to node identity and routing, so this choice is not
    interoperable state; it never affects the root lattice or State Group ID.
- **Optional: full unkeyed `LtHash16` sub-lattice at every internal node.** At
  2048 bytes/node this is not grindable regardless of keying, gives exact,
  key-independent lattice-strength equality at every level (not just the root),
  and composes homomorphically the same way the root does. Implementations that
  want that uniform guarantee, or `O(1)`-updatable digests at every level rather
  than just the root, SHOULD pick this variant and budget the memory cost
  accordingly (see Trade-offs).

Either way, implementations SHOULD cache a 32-byte `BLAKE3-256` of the root
lattice alongside the lattice itself — the `msc4500:lthash16:blake3:v1` collapse
— so the common-case convergence check (step 2 of delta isolation, applied at
the root) is a cheap fixed-width comparison rather than a 2048-byte one, while
the full lattice is retained for homomorphic updates.

## Conformance tests

A delta-isolation implementation claiming to follow this proposal MUST produce
`added` and `removed` sets equal to a direct comparison of the two logical state
maps. A conformance suite materializes both maps as flat
`(type, state_key) -> event_id` maps and compares them with an independent
oracle that does not share the implementation's trie walk. The suite covers:

1. **Disjoint and identical maps.** Empty vs. empty, empty vs. populated,
   identical content at distinct pointer identities.
2. **Single edits.** One insert, one removal, one value change, at depth 0, at
   interior depth, and at maximum depth.
3. **Leaf becomes subtree.** In $A$, $k$ is inlined in slot $s$ at depth $d$. In
   $B$, add $k'$ whose fragment at depth $d$ is also $s$, forcing $k$ into a
   child; their next fragments differ. Expected: `added = {k'}`, `removed = {}`.
   $k$ MUST NOT appear in either list.
4. **Deep push-down.** As case 3, but $k$ and $k'$ share at least two successive
   5-bit fragments before diverging. The generated single-child chain MUST be
   traversed without reporting $k$ as changed.
5. **Subtree becomes leaf.** Remove the specific $k'$ that forced the push-down
   in case 3. Expected: `removed = {k'}`, `added = {}`.
6. **Cross-kind with a changed value.** As case 3, but $B$ also changes $k$'s
   value. Expected: $k$ in both lists (old value in `removed`, new in `added`),
   $k'$ in `added`.
7. **Cross-kind with the entry absent from the subtree.** $A$ holds $(k, v)$ in
   a slot where $B$ holds a subtree that does not contain $k$ at all. Expected:
   $(k, v)$ in `removed`, every subtree entry in `added`.
8. **Nested cross-kind.** A cross-kind slot reached through at least two levels
   of subtree-vs-subtree recursion.
9. **Non-resident children.** Cases 3–8 with relevant subtrees reachable only
   through the resolver. Cover a resolver failure and a resolver that returns
   bytes whose recomputed structural digest does not match the requested hash;
   either error aborts without returning a partial delta.
10. **Malformed nodes.** Reject overlapping bitmaps, bitmap popcounts that do
    not match packed-array lengths, and a non-canonical single-entry subtree.
11. **Full-depth collision.** Test that a full-depth collision is rejected with
    an error at both build and mutation time.
12. **Canonical shape, insertion order, and `v1` agreement.** Build the same
    logical map in multiple insertion orders and by insertion followed by
    removal of the specific key that forced a push-down. The resulting digests
    MUST match the published `v1` vectors and MUST be equal across `v1`
    implementations for the same logical map; the delta between equivalent roots
    MUST be empty.

## Unstable prefix

None required. Nothing described here is wire-facing or introduces a new
endpoint, event field, or federation behavior; it is a local storage
implementation detail servers MAY adopt independently of one another, with no
client- or server-visible API surface to gate behind a feature flag.
