# MSC4511C: Verifiable Room State and Event Metadata

This companion to [Part A](4511-a-topological-metadata-query-api.md) sketches
how a future room version could make selected topology metadata independently
provable by committing it into event identity. Part C completes Part A's bounded
query algebra by materializing the **unbounded** ancestor closure
$\mathcal{C}(E)$ (the fixpoint with $b.\text{depth} = \infty$) into
authenticated, persistent data structures. Current room versions should use Part
A as hint-only; archived Part B provides responder-scoped attestations without a
room-version change.

## Unstable prefix

<!-- markdownlint-disable MD013 -->

| Proposed final identifier | Purpose      | Development identifier |
| ------------------------- | ------------ | ---------------------- |
| `room_version`            | room version | `tk.nutra.msc4511.12`  |

<!-- markdownlint-enable MD013 -->

## Proposal

To make selected event metadata independently verifiable, this MSC sketches a
split canonicalization design for future room versions to opt into.

A compatible future room version modifies event hashing to generate an
`event_root` from isolated metadata leaves:

- `prev_events_hash`: canonical hash of the event's `prev_events`;
- `auth_events_hash`: canonical hash of the event's `auth_events`;
- `state_predecessors_hash`: canonical hash of the event's state-predecessor
  edges. In room versions defining State DAGs, this is the canonical hash of
  `prev_state_events`; for a room version that adopts Part C without defining
  State DAGs, Part C uses the canonical hash of `prev_events`. This fallback is
  specific to Part C's event-identity commitment and does not change MSC4500's
  resolution-input accumulator rule, which encodes an empty list when the room
  version does not define `prev_state_events`;
- `event_header_root`: Merkle root over routing and authorship fields:
  `room_id`, `sender_localpart`, `sender_domain`, `type`, `state_key`,
  `redacts`, `depth`, and `origin_server_ts`;
- `redacted_content_hash`: canonical hash of the event body fields that strictly
  survive redaction according to the room version's redaction algorithm;
- `redactable_content_hash`: canonical hash of the event body fields that are
  stripped during redaction;
- `content_hash`: the inner Merkle hash combining `redacted_content_hash` and
  `redactable_content_hash`, computed with the `inner_hash` construction below.
  This is distinct from the legacy event `hashes` field unless a future
  room-version MSC explicitly maps them together;
- `other_signed_fields_hash`: canonical hash of every remaining signed event
  field that is not included in `prev_events_hash`, `auth_events_hash`,
  `event_header_root`, or `content_hash`, strictly excluding the `signatures`
  and `unsigned` dictionaries;
- `event_root`: the root hash committing to the above components.

The event also contains a required signed `causal_set` field, described below.
It is included in `other_signed_fields_hash`, and is therefore committed by
`event_root` and the event ID without changing the partition above.

The future room version MUST define this partition so every signed,
identity-relevant event field is committed to exactly once. Two events which
differ in any signed field that contributes to event identity, including
`redacts`, MUST NOT derive the same `event_root` or event ID.

`sender_localpart` and `sender_domain` MUST be committed as independent header
leaves instead of a combined `sender` leaf, using the first-`:`-boundary split
defined in [Part A](4511-a-topological-metadata-query-api.md). Events with an
unparsable `sender` MUST be rejected before deriving `event_root`. This split
ensures that authorship proofs do not inadvertently leak the full MXID: a prover
can disclose just the `sender_domain` to verify signature entitlement without
exposing the localpart.

The hash algorithm is [BLAKE3][blake3-spec] in its default hash mode with a
32-byte output; `BLAKE3(x)` below means that function applied to the byte string
`x`. Each hash input is domain-separated:

```text
leaf_hash =
  BLAKE3("msc4511:leaf:blake3:v1" || field_name || "\x00" || canonical_value)

inner_hash =
  BLAKE3("msc4511:node:blake3:v1" || left_hash || right_hash)

redacted_content_hash =
  BLAKE3("msc4511:leaf:blake3:v1" || "redacted_content" || "\x00" ||
           canonical_redacted_value)

redactable_content_hash =
  BLAKE3("msc4511:leaf:blake3:v1" || "redactable_content" || "\x00" ||
           canonical_redactable_value)

content_hash =
  BLAKE3("msc4511:node:blake3:v1" || redacted_content_hash || redactable_content_hash)

event_root =
  BLAKE3("msc4511:root:blake3:v1" || prev_events_hash || auth_events_hash ||
           state_predecessors_hash || event_header_root || content_hash ||
           other_signed_fields_hash)
```

All concatenations above are byte concatenations: domain-separation strings and
`field_name` are UTF-8 bytes; `\x00` is a single `0x00` byte; `canonical_value`
is the UTF-8 encoding of the canonical JSON value; and
`left_hash`/`right_hash`/component hashes are the raw 32-byte hash outputs.

The top-level component hashes `prev_events_hash`, `auth_events_hash`,
`state_predecessors_hash`, and `other_signed_fields_hash` are computed with the
leaf-hash construction above. `state_predecessors_hash` hashes the field named
`prev_state_events` when the room version defines State DAGs. For this Part C
commitment, a room version without State DAGs hashes `prev_events`; the adopting
room version takes on MSC4242, so this fallback does not apply to it. This Part
C rule is distinct from MSC4500's resolution-input accumulator, which encodes an
empty list when `prev_state_events` is undefined. `state_predecessors_hash` is
never the leaf hash of a literal `null` for any room version this MSC can adopt
into. `content_hash` is instead the `inner_hash` combination of
`redacted_content_hash` and `redactable_content_hash`, each of which is itself a
leaf hash over the room version's redaction-surviving and redaction-stripped
event body fields respectively, as shown above.

The domain-separation strings use the stable MSC identifier `msc4511` and are
part of the event ID derivation. Implementations MUST NOT use the unstable
endpoint namespace or an implementation-local identifier for these domain
separators, because changing the identifier changes the derived `event_root` and
event ID.

### Header tree construction

The `event_header_root` is constructed as a binary Merkle tree. Header leaves
are ordered bytewise by field name. Missing optional fields, such as `redacts`,
use the canonical JSON value `null`; present fields use their standard Matrix
canonical JSON encoding.

Because the number of header leaves is not guaranteed to be a power of two,
implementations MUST construct `event_header_root` using the Merkle tree
algorithm defined in
[RFC 6962, Section 2.1](https://datatracker.ietf.org/doc/html/rfc6962#section-2.1),
substituting the domain-separated leaf and inner hash constructions defined
above for the RFC's `0x00`- and `0x01`-prefixed hashes. Only the tree shape (the
largest-power-of-two split rule and its recursion) is taken from RFC 6962; no
padding leaves are used.

<!-- RFC 6962 tree shape: dyadic interval decomp over ordered leaves. -->

### Event IDs and signatures

The event ID is derived directly from the root:
`"$" || unpadded_base64url(event_root)`.

The event signature covers the canonical signed envelope containing this root:

```json
{
  "room_id": "!room:example.org",
  "room_version": "<room_version>",
  "event_root": "unpadded_base64url_blake3_hash"
}
```

An individual proof is self-contained only when it carries this complete
envelope together with the signature and the signing server identity. The
verifier MUST canonicalize the envelope with Matrix Canonical JSON, using the
exact `room_id`, `room_version`, and `event_root` values shown, remove no
additional fields, and verify the signature over the resulting UTF-8 bytes.
Implementations MUST NOT infer `room_id` or `room_version` from an outer query
or accept a proof that omits an envelope member; a deployment that uses trusted
request context instead MUST specify that context as part of its room-version
profile.

For room versions adopting this format, a future room-version MSC MUST specify
how the root signature interacts with, or replaces, existing event authorization
and verification rules; see "Signature migration" under "Adopting room version
sketch" below for a concrete answer under the illustrative room version used
throughout this document.

### Causal sparse Merkle sum trie

Every event `E` MUST commit to the set of event IDs in its strict causal past.
For a room version with State DAGs, `prev_state_events` edges are additional
state-predecessor relations and are included in the same set-union recurrence:

$$
C(E) = \bigcup_{E_P \in \operatorname{causalPrevs}(E)}
       \left(C(E_P) \cup \{E_P\}\right),
\quad \text{where} \qquad
\operatorname{causalPrevs}(E) :=
  \operatorname{prevEvents}(E) \cup \operatorname{prevStateEvents}(E)
$$

The current event is excluded to avoid self-reference, allowing its event ID to
safely commit to the root of `C(E)`. At a merge, the population is the strict
set union of the predecessor populations (not a concatenation or arithmetic
addition), ensuring events reachable through multiple paths only occur once.

`C(E)` is represented as a persistent 256-level sparse Merkle trie. The search
key is the 32-byte digest encoded by a room-version event ID, interpreted from
most-significant bit to least-significant bit. A key's bit at depth `d` selects
the left (`0`) or right (`1`) child. This makes the structure a Merkle search
tree without imposing chronological order on the Matrix DAG.

Each node also commits to its exact subtree cardinality, making the structure a
Merkle sum trie. Counts are unsigned 64-bit integers. An implementation MUST
reject construction if an addition overflows; it MUST NOT wrap or saturate. The
hashes are:

```text
causal_leaf(key) =
  BLAKE3("msc4511:causal-leaf:blake3:v1" || key)

causal_node(depth, left_hash, left_count, right_hash, right_count) =
  BLAKE3("msc4511:causal-node:blake3:v1" || u16be(depth) ||
           left_hash || u64be(left_count) ||
           right_hash || u64be(right_count))
```

`depth` ranges from 0 at the root to 255 above the leaves. Empty hashes are
defined recursively from a distinguished empty leaf:

```text
empty[256] = BLAKE3("msc4511:causal-empty-leaf:blake3:v1")
empty[d] = causal_node(d, empty[d+1], 0, empty[d+1], 0)
```

An occupied leaf has count 1. An internal node's count is exactly
`left_count + right_count`. The empty set has root `empty[0]` and count 0.
Implementations MAY omit empty children physically and share unchanged nodes
between event roots; these storage choices do not alter the canonical root.

The event carries:

```json
"causal_set": {
  "algorithm": "msc4511.sparse_merkle_sum_v1",
  "root": "unpadded_base64url_blake3_hash",
  "count": 1234
}
```

The declared `count` MUST equal the count committed at the root. It is redundant
for integrity but allows population sizing without opening the root node.

The counts in this structure have deliberately narrow meanings. The root and
every internal node count the distinct event IDs in the causal-set population;
they do not count edges, paths, or predecessor references. `depth` remains the
event's scalar topological metadata and is committed in `event_header_root`; it
is not a population count. The cardinalities of `prev_events`, `auth_events`,
and, where applicable, `prev_state_events` are already bound by hashing their
canonical JSON arrays, whose lengths are part of the encoded values. Separate
cardinality fields for those lists would be redundant. An LtHash or other
commutative digest of the causal set is also not included: the sparse Merkle
root already supplies equality, search, proofs, and recursive diff, while the
sum counts supply authenticated cardinality. A future optimization MAY add a
domain-separated commutative digest, but it would be an auxiliary equality hint,
not a replacement for the root or its proof rules.

#### Room-version validity

Committing an arbitrary root does not prove that it represents the event's
causal past. A room version adopting this structure MUST make the recurrence for
`C(E)` an event-validity rule:

- an event with no `prev_events` commits the empty root and count zero;
- an event with one predecessor commits that predecessor's causal set after
  inserting the predecessor event ID;
- an event with multiple predecessors commits the exact set union of every
  predecessor causal set and every predecessor event ID.

A receiver MUST recompute this transition from locally held trie nodes or verify
an authenticated transition/union witness against every predecessor root. A
signature over `event_root` does not replace this check. If required predecessor
roots or witness nodes are unavailable, validation is deferred while they are
fetched, just as event processing already waits for required event and auth
data; the receiver MUST NOT accept an unchecked `causal_set` root as valid.

For a linear transition, the witness is a standard sparse-trie update path for
inserting the predecessor ID. For a merge, a witness recursively supplies nodes
where predecessor roots differ and permits equal roots to short-circuit. Every
opened branch is rehashed to each predecessor root and to the claimed union
root. The witness MUST demonstrate set union and duplicate elimination; merely
listing predecessor roots proves neither.

#### Search and proof operations

A future proof extension for the Part A query surface MAY request proofs
relative to a named anchor event `E`. A responder can provide:

- **inclusion:** the event ID is a leaf in $\mathcal{C}(E)$;
- **non-inclusion:** the key-directed path terminates in a canonical empty
  subtree;
- **prefix range:** a subtree root and count at a requested key-prefix;
- **recursive diff:** two holders compare corresponding subtree hashes and
  descend only where they differ;
- **multiproof:** shared siblings for several inclusion, non-inclusion, or
  prefix queries are transmitted once.

The causal relation committed here is precisely the `prev_events` and, where
defined, `prev_state_events` recurrence above — the `state_predecessors` scope.
It is not a commitment to every navigable Part A edge relation, such as
`auth_events`, `relates_to`, or `redacts`.

A future wire extension for a room version adopting Part C MAY request a
membership proof for a named anchor $E$ and candidate $X$. Inclusion proves
$X \in \mathcal{C}(E)$ and non-inclusion proves the converse across the entire
committed history. Such a response MUST identify the anchor, carry a verified
anchor event root and signature, include the causal-trie proof, and set
`proven: true`. It MUST NOT label an ordinary bounded traversal result as
`proven`.

The causal trie authenticates set membership, not graph reachability between
members. It can efficiently obtain the candidate population for a future common
ancestor operation, but it does not itself establish the required maximal
antichain. In particular, Part A's closure includes its seed whereas
$\mathcal{C}(a)$ excludes $a$; any such extension must use
$(\mathcal{C}(a) \cup \{a\}) \cap (\mathcal{C}(b) \cup \{b\})$, specify the
causal edge relation, and authenticate or fetch enough predecessor edges to
prove maximality. A future common-ancestor operation is therefore not a
cryptographically complete consequence of trie intersection.

Every proof MUST identify the anchor event, algorithm, expected root, and root
count. A proof is an ordered, leaf-to-root list of sibling entries: entry `i` is
combined at internal-node depth $T - 1 - i$, where $T$ is the proof's terminal
depth (256 for inclusion; the non-inclusion terminal's depth otherwise), so its
sibling subtree is rooted one level deeper, at depth $T - i$. Explicit sibling
entries carry both hash and count; a verifier recomputes every internal hash and
count to the anchor's committed root, deriving each entry's side from the
candidate key's bit at depth $T - 1 - i$. An encoding MAY omit this redundant
side; if it carries a side, the verifier MUST reject it unless it equals the
key-derived side.

Runs of consecutive canonical-empty siblings — hash `empty[d]` at their sibling
depth `d`, count 0 — MAY be compressed as `(start_depth, length)`, where
`start_depth` is the sibling depth `T - i` of the _first_ empty entry in the
run. Decompression MUST expand the run in proof order, walking toward the root:
`empty[start_depth]`, `empty[start_depth - 1]`, …,
`empty[start_depth - length + 1]`, each with count 0 and a side derived from the
candidate key the same way as an explicit entry (at the corresponding parent
depth `start_depth - 1`, `start_depth - 2`, …). `start_depth` MUST lie in
`1..=256` and `length` MUST NOT place any expanded sibling below depth 1, since
depth 0 is the root and has no parent to be a sibling of. A responder MUST NOT
claim completeness from a truncated proof. A verifier MUST reject a terminal
depth outside `0..=256`, a zero-length run, a run whose `start_depth` is not the
sibling depth expected at its current path position, or an encoding whose
expansion does not contain exactly `terminal_depth` entries.

An uncompressed inclusion proof is a fixed 256 entries (the leaf depth is
independent of population). Empty-run compression reduces this to explicit
siblings at prefix-divergence levels plus one `EmptyRun` per contiguous empty
stretch—$O(\log n)$ entries in expectation for $n$ independently-derived keys,
though adversarial prefix collisions can force the 256-entry ceiling.
Non-inclusion proofs are typically shorter even uncompressed, since descent
stops at the first empty subtree. Concrete byte counts depend on the future wire
encoding.

The sum does not replace search or hashing. It provides authenticated subtree
cardinality—useful for sizing reconciliation work and rejecting malformed proofs
where child counts fail to sum to the parent. Equal counts do not imply equal
populations; proving equality still requires the root hash.

Of the operations above, inclusion and non-inclusion proof generation and
verification are implemented in both reference implementations (see "Draft
causal sparse Merkle sum trie vectors" below). The empty-run compression scheme
is additionally implemented in `rezzy`
(`merkle::causal::{compress_causal_path, decompress_causal_path}`), matching the
`(start_depth, length)` semantics specified above, but not yet in
`gomatrixcrypto`. Prefix range, recursive diff, and multiproof are specified
here but not yet implemented in either reference implementation; neither is any
wire transport (an HTTP endpoint serving these proof objects) — both
implementations are libraries computing and verifying the hashes and paths
locally, not servers.

#### Construction and merge cost

Adding one causal predecessor to an existing linear history path-copies at most
256 trie nodes, independent of population size. A multi-predecessor event must
compute the exact set union of its predecessor tries before inserting the
predecessor IDs. Equal subtree roots short-circuit; work is proportional to the
unequal structure visited, not necessarily to the number of predecessors or to
the symmetric difference in adversarially shaped cases. Implementations MUST NOT
derive a merge root by hashing predecessor roots together, because that would
commit to history shape and multiplicity rather than the causal event set.

The root authenticates a population; it does not guarantee that a server still
stores every witness node or PDU needed to answer a proof. A server unable to
materialize a requested proof returns the ordinary Part A limited/unavailable
result. Authorization and history-visibility checks still apply before revealing
event IDs or proof paths.

Requiring this root changes room-creation and federation availability. A server
cannot create or fully validate a merge event while lacking the predecessor trie
material needed to establish the union. Implementations should retain trie nodes
or compressed union witnesses alongside events for at least as long as they
expect to serve the corresponding history. This is a deliberate room-version
trade-off, not a backwards-compatible optimization for existing rooms.

#### Scope and limitations

The causal trie commits to **set membership**: it proves that a set of event IDs
is the strict causal past of some anchor event $E$. It does not commit to
**graph structural properties** such as depth, edge completeness, or
reachability. This distinction is fundamental and cannot be resolved by changing
the trie's data layout.

**What the trie proves (set membership).** A causal-set inclusion proof for
event $X$ against anchor $E$ proves $X \in \mathcal{C}(E)$: the event exists in
$E$'s strict causal past. The trie root, committed by $E$'s `event_root`,
authenticates this set. The sender signs `event_root`, so the set membership
claim is cryptographically bound to the sender's identity.

**What the trie cannot prove (graph structure).** The depth of an event, the
completeness of its `prev_events`, and the reachability between two events are
properties of the **graph**, not the **set**. The trie commits to which events
exist, not how they connect to each other. Specifically:

- **Depth** is defined as `max(parent_depths) + 1`, a function of the graph
  structure, but it is not freely forgeable: because `prev_events` entries are
  content hashes, a claimed depth of $N$ is structurally sound — objectively
  backed by an actual unbroken, hash-linked chain of $N$ distinct real ancestors
  terminating at `m.room.create` — the moment such a chain exists and is
  broadcast, independent of whether any given server has accepted it. This is
  the same soundness argument as commit depth in a Merkle DAG (git, a
  blockchain): you cannot fake having walked a chain you did not walk, because
  each link is a hash you cannot invert. This is a narrower claim than "the
  event passes auth": the single-hop rule `depth == max(parent_depths) + 1` is
  only one of several auth checks (sender authorization, power levels,
  membership, and so on), and an event can be structurally depth-sound yet still
  be rejected for unrelated auth reasons — or, on the flip side, no server's
  rejection of an event for unrelated reasons retroactively makes its depth
  chain fake. Given that narrower depth check specifically, enforcement is sound
  by induction — an honest party need only check the single hop against parents
  it has already verified once, not recurse to genesis on every event. The trie
  can additionally carry depth as a leaf field (see "Depth-enriched leaves"
  below), making depth proofs a byproduct of membership proofs for receivers who
  lack local parent data. The residual gap is not forgeability but **enforcement
  correctness**: a server that fails to perform the single-hop check (e.g. the
  historical $2^{53} - 1$ overflow clamping in some implementations, which
  silently repeats the same depth forever once hit) breaks the induction for
  everything downstream. That is an implementation defect, not a cryptographic
  limitation, and is out of scope for this trie.

- **Graph completeness** ("I have the real `prev_events`, not a fabricated
  subgraph") cannot be proven by any local commitment — and framing the threat
  as a "fabricated" subgraph is itself imprecise: because `prev_events` entries
  are content hashes (see the depth bullet above), an event's ancestors cannot
  be forged out of nothing. Every event a sender presents, once validly signed
  and accepted by the auth rules, _is_ real history — there is no ground truth
  above the DAG for it to be dishonest relative to. The actual residual risk is
  **divergence and selective disclosure**, not forgery: a sender can construct
  two different valid extensions of history and show each to different peers (a
  fork neither peer can locally detect), or withhold real events it holds from a
  specific requester (censorship by omission that leaves no local trace). Every
  individual event passes every check available to its recipient; only comparing
  independently-obtained views exposes the gap. This is the **DAG honesty
  problem**, and it requires protocol-level mechanisms that compare views across
  servers — divergence detection ([MSC4500](4500-state-accumulators.md)) and set
  reconciliation ([MSC4521](4521-algebraic-set-reconciliation.md)) — not
  cryptographic commitments on a single event or a single server's trie.

- **Reachability** (can event $A$ reach event $B$ via `prev_events` edges?) is a
  graph-traversal property. The trie can prove both $A$ and $B$ are in
  $\mathcal{C}(E)$, but it cannot prove there is a path between them. Proving
  reachability would require committing to the edge structure, not just the
  vertex set — a fundamentally different data structure.

- **Single-field facts about a referenced-but-unfetched event** (cross-room
  `prev_events`, mismatched `auth_events`, a `redacts` target, and similar) are
  not addressed by the causal trie, but they do not need to be:
  [Part A](4511-a-topological-metadata-query-api.md)'s per-field proofs already
  solve this class of check for any event ID a receiver holds, without fetching
  the full referenced event. Any `event_header_root` leaf — `room_id`, `type`,
  `state_key`, `sender_domain`, and so on — is provable this way: the five
  sibling top-level component hashes (opaque digests, not the underlying data),
  a Merkle path within `event_header_root` to the leaf in question, and the
  signature over the `{room_id, room_version, event_root}` envelope — not the
  event's `content`, `prev_events`, or `auth_events` values. This generalizes
  past the `room_id` case:
  - a receiver checking whether a `prev_events` or `redacts` target belongs to
    their room requests a `room_id` proof;
  - a receiver shape-validating an `auth_events` set before running the
    expensive resolved-state check requests `type`/`state_key` proofs to confirm
    a referenced ID is plausibly _a_ power-levels event, join-rules event, or
    the right member event, without fetching its content;
  - a receiver making a federation trust decision requests a `sender_domain`
    proof for a referenced event without pulling the whole thing.

  If the referenced event is unresolvable, that is indistinguishable from
  non-existence under content-addressing (see the depth bullet above): no proof,
  thin or full, can be produced for an event nobody holds. This mechanism proves
  the referenced hash structure is what it claims to be and is signed; it does
  not prove the referenced event was validly accepted into any room by that
  room's auth rules, and it does not prove an `auth_events` set is the _correct_
  one per state resolution — only that its members have the claimed shape.
  Auth-events correctness is a resolved-state property, out of scope for the
  same reason the "State DAG interaction" section keeps `state_root` a local,
  unauthoritative primitive.

**Why this constraint is unavoidable.** Cryptographic proofs require the prover
to possess the data being proven. This cuts two different ways depending on what
is being claimed. For structural claims about _which_ ancestors exist and at
what depth, content-addressing already provides the bound (see the depth bullet
above): you cannot reference an ancestor without either possessing it or being
able to produce a preimage for its hash, so those claims are sound the moment a
real chain exists. What remains genuinely unbindable is _content_ and _view_ —
the parent's actual field values beyond its ID/hash, and which parts of the
graph the sender chooses to disclose to a given receiver. No scheme that has the
child merely restate or reference parent data (a copied `event_root`, a
self-supplied Merkle proof, a copied signature) adds anything: the child already
commits to the parent's ID, which is already the parent's content hash, so
nothing new is bound, and none of it addresses selective disclosure, which is
about what the sender chooses to _send_, not what the child _commits to_. A
receiver seeking a full cryptographic guarantee of the entire ancestor chain's
authorization (not just its depth) would need to fetch each parent, check its
signature, and validate its auth rules recursively up to the room creation
event. In practice, servers trust cached and previously-validated parent state
and do not perform full recursive re-verification on every event — which is
sound by the same induction argument as the depth check, provided that trust was
earned by an honest check the first time each parent was accepted.

**Depth-enriched leaves (narrow-audience optimization).** A future revision of
this trie MAY include depth as a leaf field: each leaf commits to
`event_id || le64(depth)` instead of `event_id` alone. For any event
$X \in \mathcal{C}(E)$, since $\mathcal{C}(E)$ is transitively closed, every
member of `X.prev_events` is also in $\mathcal{C}(E)$; a verifier can then check
`X.depth == max(depth_p for p in X.prev_events) + 1` using one $O(\log n)$ trie
inclusion proof per parent against the single signed root, instead of
downloading and signature-validating the ancestor chain back to a trusted point.

This benefit is real but has a narrow audience, and this MUST NOT be read as a
general speedup. **A server that already maintains full local room state gets no
benefit at all.** Such a server validates each event's depth once, at ingestion,
against parents it already has locally — an $O(1)$ cached-field read, cheaper
than constructing or checking an $O(\log n)$ trie proof — and caches the result
permanently by the trust-on-first-use induction argument above. This is what
every current homeserver implementation already does; the trie adds nothing to
it.

The saving is concentrated in exactly one case: a verifier with **no local
ancestor data** — a light client, a server performing a partial or sparse-state
join, or a peer checking a claim without pulling full history. For such a
verifier, the alternative to the trie proof is not an $O(1)$ lookup but an
$O(\text{depth})$ walk: fetching and signature-validating every ancestor back to
a point they already trust, which can mean thousands to millions of events in a
long-lived room. Against that alternative, the trie proof — a handful of hashes,
$O(\log n)$ in the size of the causal set — is the real win. This is the same
class of consumer targeted by
[Part A](4511-a-topological-metadata-query-api.md)'s hint-only queries and Part
B's responder-scoped attestations, not a benefit to full participating
homeservers.

The max of subtree depths can provide an authenticated upper bound on the depth
range in the causal past, useful for sizing reconciliation work.

**This is not automatically enforced.** Depth-enriched leaves make the
recurrence check cheap; they do not make anyone perform it. Nothing in this
proposal currently obligates a verifier to check the recurrence, lazily or
exhaustively, before trusting a `causal_set` as valid — the same gap that lets
implementation bugs (the historical $2^{53} - 1$ clamping) go unnoticed today. A
room version that wants this to be an enforced invariant, not merely a cheaper
available check, needs to say so explicitly: a verifier MUST hold or obtain trie
inclusion proofs for the immediate `prev_events` of any event whose depth it
relies on, and MUST reject `causal_set` as invalid if the recurrence fails at
any checked leaf. Even with that requirement, a verifier who checks only one hop
is still trusting that its parents' depths were validated by whoever accepted
them first — the same induction assumption as today, just cheaper to discharge
at each step, and still broken by a single non-compliant implementation anywhere
upstream.

**Cross-checking via root comparison.** An honest server that independently
holds the real parent events can recompute the causal trie root from those
events and compare it to the sender's claimed root. Divergence proves the
sender's trie does not match the honest graph. This is the mechanism that
[MSC4500](4500-state-accumulators.md) exploits: accumulator or root comparison
across servers detects divergence without requiring either party to walk the
full graph. [MSC4521](4521-algebraic-set-reconciliation.md) then provides the
set-reconciliation protocol to identify and repair the specific differing
events. The causal trie makes this comparison cheap (one hash comparison) but
does not make it automatic — servers must actually perform the comparison, which
is a protocol-level obligation, not a cryptographic guarantee.

### Draft test vectors

The following vectors are non-normative implementation regression vectors,
regenerated by `rezzy` for the BLAKE3 instantiation (the causal empty and
single-key roots were also checked against an independent Python BLAKE3
computation), and are not yet cross-checked by a second implementation. They are
included to make the causal sparse Merkle sum trie construction and the
redacted/redactable content split easy to cross-check while this MSC is still
unstable. They do not cover `event_root`'s top-level component ordering or
`causal_set` absorption into `other_signed_fields_hash`; a header-tree vector
exercising those remains to be produced.

#### Draft causal sparse Merkle sum trie vectors

The sample inputs use three arbitrary 32-byte digests standing in for event-ID
keys `A`, `B`, and `C` (`0xa1`, `0xb2`, and `0xc3` repeated to fill 32 bytes,
respectively), and a fourth digest `D` (`0xd4` repeated) that is never inserted:

```text
[msc4511-causal-vectors]
empty_root_hex = a4a2cf91c7dede71285caa606c9092d81ea43cd80c5369c635f12fecef0d31bb
empty_count = 0
single_predecessor_root_hex = 511a7dbc364bbfb055c02abd16ab71bc92e5fcad4f448b940d7bf75bdf22e2fe
single_predecessor_count = 1
merge_union_root_hex = 047052b9dc247ec9ca69572ccc229451ac10a808b5877eabeabbdb460b81e338
merge_union_count = 3
inclusion_query_key_hex = b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2
inclusion_result = true
non_inclusion_query_key_hex = d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4d4
non_inclusion_result = false
```

- **Empty:** an event with no `prev_events` commits `empty_root_hex`
  (`empty[0]`) and count zero.
- **Single-predecessor:** an event with one predecessor `A` commits the causal
  set produced by inserting `A` into the empty set.
- **Merge-union:** two divergent single-predecessor branches, one having
  inserted `A` then `B`, the other `A` then `C`, are merged. The merge event's
  `causal_set` is their exact set union: `{A, B, C}`, count 3, not 4 — the
  shared key `A` is not double-counted, and the union root is identical to
  inserting `A`, `B`, and `C` into the empty set directly in any order.
- **Inclusion:** `B` is a member of the merged set; a responder proves inclusion
  with the key-directed path to `causal_leaf(B)`.
- **Non-inclusion:** `D` was never inserted into either branch or the merge; a
  responder proves non-inclusion by exhibiting a key-directed path that
  terminates in a canonical empty subtree.

Reference implementations of the causal trie, its inclusion/non-inclusion proof
generation, and verification ship in `gomatrixcrypto` (`merkle.CausalSet`,
`InclusionProof`/`NonInclusionProof`,
`VerifyCausalInclusion`/`VerifyCausalNonInclusion`) and `rezzy`
(`merkle::causal::CausalSet`). The header tree's own `leaf_paths` sibling
extraction and verification (used in the vector below) ship as
`gomatrixcrypto`'s `merkle.LeafPath`/`VerifyLeafPath` and `rezzy`'s
`merkle::leaf_path`/`merkle::verify_leaf_path`.

#### End-to-end redacted event vector

The following worked example, originally generated by
`cmd/redacted-event-vectors` in `gomatrixcrypto`, computes one `m.room.member`
event's `event_root` and event ID both before and after redaction, and confirms
they are identical: the server retains only the 32-byte
`redactable_content_hash` after dropping the censored
`third_party_invite.display_name`, and reconstructs the same `content_hash` from
that retained hash plus the still-held `redacted_content`. It also proves the
header's `sender_domain` leaf and one `causal_set` inclusion, tying together
every primitive in this document over a single concrete event. All values are
for the BLAKE3 instantiation, and `rezzy`'s `msc_redacted_event_vector` test
reproduces them independently:

```text
[msc4511-redacted-event-vector]
event_type = m.room.member
redacted_content = {"membership":"invite","third_party_invite":{"signed":{"mxid":"@bob:example.org","token":"abc"}}}
redactable_content_before_redaction = {"third_party_invite":{"display_name":"Bob"}}
redacted_content_hash_hex = e5c45ea413cedfc8dde49a1933b1f85035d67882f2f4c9f512d1b4185f5dcc3f
redactable_content_hash_hex = 7560317e5b9d5e1e871750fef2fbf082726f3ff9fffdf94e2f597cc55d014fab
content_hash_hex = 2c6011803c36ea9d86e83a57e869def7d35aa3ab3992ea495aa8e7d6fe1ac6bc
event_root_before_redaction_hex = e2bdfb4fbe6b58c0ac58487c88f3cc73a9782e3c924ba2cac341d6e152eae798
event_id_before_redaction = $4r37T75rWMCsWEh8iPPMc6l4LjySS6LKw0HW4VLq55g
event_root_after_redaction_hex = e2bdfb4fbe6b58c0ac58487c88f3cc73a9782e3c924ba2cac341d6e152eae798
event_id_after_redaction = $4r37T75rWMCsWEh8iPPMc6l4LjySS6LKw0HW4VLq55g
event_id_unchanged_by_redaction = true
sender_domain_leaf_path_matches_header_root = true
sender_domain_leaf_path_steps = 3
causal_inclusion_proof_ok = true
causal_inclusion_proof_verifies = true
```

`event_id_before_redaction` and `event_id_after_redaction` are identical,
demonstrating the redacted/redactable `content_hash` split's purpose: a verifier
who only ever sees the post-redaction event can still confirm this is the same
event, without ever learning `display_name`.

### Cryptographic proof responses

When `proofs` is named in the Part A `include` array and the queried room
version supports split canonicalization, a server SHOULD include proof material
for provable requested dense fields inside the `proofs` sidecar object keyed by
the corresponding `event_id`. A room version adopting this format enables
cryptographic proof generation for committed components via two distinct
mechanisms: header tree leaves (such as `state_key`, `redacts`, `sender_domain`,
`origin_server_ts`, and `depth`) are proven via RFC 6962 Merkle inclusion paths
against `event_header_root`, while top-level component hashes (such as
`prev_events_hash`, `auth_events_hash`, and `state_predecessors_hash`) are
proven by revealing the component hash and recomputing the flat concatenation
that produces `event_root` — no tree structure at that layer, just a fixed set
of opaque siblings. Both mechanisms prove authenticity against `event_root`
without requiring full event fetching.

Each `proofs` entry explicitly maps the proven fields to their Merkle paths,
provides any required top-level component hashes needed to reconstruct
`event_root`, and includes the event signature:

```json
"proofs": {
  "$missing_event_A": {
    "leaf_paths": {
      "prev_events": [],
      "sender_domain": [
        { "side": "right", "hash": "base64url_blake3_hash" },
        { "side": "right", "hash": "base64url_blake3_hash" },
        { "side": "left", "hash": "base64url_blake3_hash" }
      ],
      "origin_server_ts": [
        { "side": "left", "hash": "base64url_blake3_hash" },
        { "side": "right", "hash": "base64url_blake3_hash" },
        { "side": "right", "hash": "base64url_blake3_hash" }
      ]
    },
    "top_level_hashes": {
      "auth_events_hash": "base64url_blake3_hash",
      "content_hash": "base64url_blake3_hash",
      "other_signed_fields_hash": "base64url_blake3_hash"
    },
    "signatures": {
      "example.org": {
        "ed25519:key": "signature_base64"
      }
    }
  }
}
```

The example above discloses `sender_domain` but not `sender_localpart`;
`sender_localpart`'s hash is simply absorbed into one of the sibling hashes in
`sender_domain`'s `leaf_paths` entry, the same way any other undisclosed header
leaf would be. This is the selective-disclosure case this split exists for: a
verifier can confirm which server sent the event, and check signature
entitlement, without ever learning or requesting the sender's localpart.

To verify the authenticity of a field all the way to the root, the requester
performs the following steps:

1. Canonicalize each returned field and compute its domain-separated leaf hash.
2. Apply each step in `leaf_paths`, computing the parent inner hash using the
   provided left or right sibling, to reconstruct `event_header_root` or the
   relevant top-level component hash. For top-level components (`prev_events`,
   `auth_events`, content, and other signed fields), the path list is empty and
   the leaf hash is used directly.
3. Combine the reconstructed component with the remaining hashes in
   `top_level_hashes` to compute the master `event_root`. `top_level_hashes`
   MUST contain every component hash not reconstructed from a proof in the same
   response.
4. Verify that the event ID matches `"$" || unpadded_base64url(event_root)`.
5. If the proof is being used as authorship evidence, verify that the
   `sender_domain` leaf is disclosed or otherwise proven, then verify that the
   event signature is from that server name according to the room version's
   signing rules. `sender_domain` alone is sufficient for this check;
   `sender_localpart` does not need to be disclosed or proven to establish
   signature entitlement.

If a required hash is missing or any hash check fails, verification fails. By
chaining hashes upward, the server only needs to send missing neighbor hashes in
the proof, and the verifier recomputes the root locally.

A proof which omits `sender_domain` can authenticate disclosed data against a
known event ID, but does not by itself prove that the signing server is the
server entitled to sign for the event's sender. This distinction matters for
proof consumers outside the backwards-DAG walk, where the event ID may not have
been learned from a previously verified event.

The `signatures` object is not committed to `event_root`; like existing Matrix
signed JSON, signatures are excluded from the signed hash input. Intermediaries
can therefore strip signatures or append additional signatures without changing
the event ID. The signature map keys identify which server keys to try for
verification, but entitlement still comes from the expected server name given by
a proven or disclosed `sender_domain` field, not from `sender_localpart`.

The following side-by-side example DAG shows the metadata-query opportunity. The
left side illustrates the legacy fetch-and-verify path over the chain. The right
side shows the same DAG shape when Merkle proofs let the verifier check topology
metadata before deciding which full PDUs to fetch:

```text
Legacy: fetch-and-verify each hop         Merkleized: prove metadata first

    [known anchor]                                [known anchor]
          |                                             |
         e1                                            e1
        /  \                                          /  \
      e2    e3                                      e2    e3
        \   /                                        \    /
         e4                                            e4
          |                                             |
         e6 tip                                        e6 tip
          |                                             |
          v                                             v
  fetch full PDU / event                  fetch sparse metadata + Merkle proof
  verify Ed25519 signature                recompute root locally from sibling hashes
  verify hashes + auth rules              if root matches, choose next fetches
  repeat for every ancestor               fetch full PDUs before acceptance
```

If you prefer Mermaid, the same comparison can be rendered as two separate
subgraphs, but the ASCII layout above is the least ambiguous when the goal is a
literal left-right comparison.

Redaction execution semantics are defined by whichever room version adopts split
canonicalization: that room version MUST define exactly which event body fields
are `redacted_content` versus `redactable_content` under its redaction
algorithm; see "Redacted/redactable content partition" under "Adopting room
version sketch" below for a concrete answer under the illustrative room version
used throughout this document. The commitment shape itself is not deferred:
`content_hash` is always the combination of `redacted_content_hash` and
`redactable_content_hash` defined above, so that a server executing a redaction
can drop the redactable plaintext while retaining the 32-byte
`redactable_content_hash` value, and `event_root`/the event ID remain verifiable
from the surviving `redacted_content` plus the retained
`redactable_content_hash` after redaction. This topology proof format only
proves the selected metadata leaves and their inclusion in `event_root`; it does
not by itself authorize disclosure of redacted content or change which fields
Matrix redaction rules strip.

A server serving a proof for a redacted event includes the retained
`redactable_content_hash` in `top_level_hashes` (or a dedicated `content_proofs`
entry) instead of the stripped plaintext, so a verifier can still reconstruct
`content_hash` and `event_root` without ever seeing the censored fields. An
event with no redaction-protected fields, such as an ordinary `m.room.message`,
MAY define `redactable_content` as canonical `null`; `redacted_content_hash` and
`redactable_content_hash` are computed the same way regardless of whether either
side is empty.

### Marginal value for gap repair

Merkleized topology proofs verify the committed metadata they disclose, but they
are not required for Part A's current gap-repair workflow. A requester must
still fetch the full PDU before accepting an event, because it needs `content`,
`auth_events`, event hashes, signatures, auth rules, and state-resolution
inputs. A proof of `prev_events` therefore adds proof bytes and verification
work without removing the eventual full-event fetch. The remaining
malicious-peer case is early abandonment of a fabricated branch, which this MSC
handles with request work budgets, `limited`, `edge_errors`, and local
hint-reputation heuristics.

The stronger motivation for this sketch is selective disclosure: proving one
field to a party who is not entitled to the whole event, proving topology
without revealing `content`, proving which server sent an event without
revealing the sender's localpart (see `sender_localpart` / `sender_domain`
above), or proving absence for fixed header leaves where a missing optional
field is committed as canonical `null` at a known leaf position. This
construction does not prove absence for arbitrary fields folded into
`other_signed_fields_hash` without revealing the corresponding signed-field set.
Those use cases need their own room-version work before they can become
normative.

---

## Adopting room version sketch

The previous sections defer three decisions to "a future room-version MSC": the
redacted/redactable content partition, signature migration, and State DAG
interaction. This section pins down a concrete answer for each, under the
illustrative unstable identifier `tk.nutra.msc4511.12` from the table above. The
adopting room version inherits room version 12 (event format, auth rules, room
ID derivation, and state resolution) except where this section overrides it.

### Redacted/redactable content partition

The adopting room version reuses room version 12's existing redaction algorithm
(the v11-redactions content-key-preservation rules, since v12 inherits them
verbatim) as the partition, rather than defining a new one:

- `redacted_content` is exactly what that algorithm's key-preservation step
  produces for the event's `type`: the full `content` for `m.room.create`, the
  listed preserved keys (including the `third_party_invite.signed` nested path)
  for `m.room.member`/`m.room.power_levels`/`m.room.join_rules`/
  `m.room.history_visibility`/`m.room.redaction`, and an empty object for every
  other event type, including `m.room.message`.
- `redactable_content` is every remaining `content` key: the complement needed
  to recover `content` in full from `redacted_content` plus
  `redactable_content`.
- When an event type has no redaction-protected fields (an ordinary
  `m.room.message`, for example), `redacted_content` is `{}` and
  `redactable_content` is the entire `content` object; the reverse holds for
  `m.room.create`.

This reuses room version 12's redaction key tables unchanged instead of
introducing a second, competing definition of what a redaction preserves; a room
version adopting this sketch MUST keep the two in sync if it later changes its
redaction algorithm. Reference implementations of this split ship in
`gomatrixcrypto` (`merkle.SplitRedactionContent`) and `rezzy`
(`split_redaction_content`).

### Signature migration

The legacy per-event `hashes` and `signatures` blocks over the full event JSON
are replaced entirely by the envelope signature over
`{room_id, room_version, event_root}` defined under "Event IDs and signatures"
above. Concretely:

- Room version 12's `hashes` field is removed; `content_hash` (see above) is its
  replacement for content integrity, already covered by `event_root`. This is a
  removal, not a soft deprecation, for three reasons. First, the backward-
  compatibility case for keeping it is weaker than it looks: adopting this room
  version is already a hard compatibility break — an implementation that doesn't
  understand `event_root`-derived event IDs can't meaningfully participate in
  the room at all, `hashes` or not, so keeping the field unlocks no interop that
  isn't already gone. Second, keeping both would be a live hazard, not mere
  redundancy: `hashes.sha256` and the
  `redacted_content_hash`/`redactable_content_hash` split are two independent
  computations over "what survives redaction," and any future drift between them
  — beyond the redaction-key-table synchronization this sketch already requires
  above — is exactly the shape of dual-verification-path bug that gets exploited
  by a lenient reader trusting whichever field is wrong. Third, `content_hash`
  is strictly more capable, not just a rename: it is split into independently
  provable redacted/redactable leaves, which `hashes.sha256` never was, so
  nothing is lost by removing the legacy field.
- Existing auth rules that reference an event by ID are unchanged in substance:
  they now receive `"$" || unpadded_base64url(event_root)` instead of the legacy
  SHA-256 event ID, and auth-rule signature checks verify the envelope signature
  instead of the legacy full-event signature.
- A server MUST reject an event whose envelope signature does not verify for the
  sending server's current key, using the same key-fetch and validity rules room
  version 12 already uses for event signatures; no new key distribution
  mechanism is introduced.
- `signatures` remains excluded from the signed hash input (see "Cryptographic
  proof responses" above), so intermediaries can still add or strip signatures
  without changing the event ID, exactly as in room version 12.

### State DAG interaction

The adopting room version also adopts
[MSC4242: State DAGs](https://github.com/matrix-org/matrix-spec-proposals/pull/4242),
so `state_predecessors_hash` (already scaffolded in the `event_root` partition
above) is populated rather than fixed to the hash of `null`, and
`prev_state_events` edges are included in the causal-set recurrence exactly as
already specified under "Causal sparse Merkle sum trie": a state-DAG edge is an
additional causal predecessor, not a new kind of leaf. No additional
`event_header_root` leaf is added for state-DAG edges; `state_predecessors_hash`
already commits them at the top level. State resolution otherwise runs MSC4242's
v2.2 algorithm unchanged, operating on `event_root`-derived event IDs instead of
legacy ones; this sketch does not alter which state wins, only how the events
participating in resolution are identified and proven.

The causal-set trie commits to **DAG membership** ($X \in \mathcal{C}(E)$), not
**resolved state**. A causal-set inclusion proof for a state event proves it is
in `E`'s causal past—nothing about whether it won state resolution at any point
$\le E$. Committing to the `(type, state_key) → event_id` map would require a
separate sparse Merkle map keyed by `(type, state_key)`, recomputed after each
resolution run—out of scope here and unimplemented in both reference
implementations, deliberately: a locally-computed `state_root` is easy, but an
event-committed one changes event identity, and that requires federation-wide
agreement this sketch does not yet define. Unlike `causal_set`, whose scope (the
closure of `prev_events`, excluding the event itself) is unambiguous, a
resolved-state commitment has no obvious canonical boundary—does an event commit
state as of just before it, or as of just after (if the event is itself a state
event)? Two correct homeservers reaching that decision differently, or holding
different available inputs when they compute it, would derive different roots
for the same event and split the federation. Making `state_root` authoritative
would additionally require room-version-level agreement on the exact
resolved-state snapshot boundary, the state-resolution algorithm version,
canonical `(type, state_key, event_id)` encoding, validation behavior when
required inputs are missing, and backfill/activation behavior—the same category
of room-version consensus rule `causal_set`'s construction recurrence already
is, but for a structure whose boundary is not yet pinned down. This sketch and
its reference implementations therefore keep the resolved-state trie a local,
unauthoritative primitive—useful for developing proofs, benchmarks, and
vectors—until a dedicated future MSC specifies and tests that consensus rule.

#### `depth_state`: a state-predecessor depth analogue

`depth` counts hops along `prev_events` edges back to `m.room.create`. A room
version with State DAGs MAY define an analogous global scalar, `depth_state`,
that counts hops along `prev_state_events` edges alone — the same recursion as
`depth`, restricted to the state-predecessor edge set rather than the full DAG
edge set:

```text
depth_state(X) = 1
  if X.prev_state_events is empty
depth_state(X) = max(depth_state(p) for p in X.prev_state_events) + 1
  otherwise
```

`prev_state_events(E)` here is the same edge set already used in the
`causal_set` recurrence under "Causal sparse Merkle sum trie" above — it is not
restricted to a single `(type, state_key)`; a state event's `prev_state_events`
may reference the current frontier across multiple keys, just as `prev_events`
references the current DAG frontier. `depth_state` is therefore a single
room-wide scalar with one base case, `m.room.create` (depth 1, mirroring
`depth`'s base case) — not a per-key edit count. It measures how many state-DAG
generations deep an event is in the _aggregate_ state history, independent of
ordinary DAG depth: an event can be many hops deep in `depth` (lots of non-state
traffic in between) while shallow in `depth_state` (little state churn), or the
reverse.

The same soundness argument as `depth` applies unchanged: `prev_state_events`
entries are content hashes (the same argument as `prev_events` — see the depth
bullet in "Scope and limitations"), so a claimed `depth_state` is structurally
sound the moment a real hash-linked state-predecessor chain exists, by induction
from the single `m.room.create` base case.

The same cost analysis from "Depth-enriched leaves" applies without
modification: a server maintaining full local room state already has
`depth_state` (or can derive it) at `O(1)` from its own state-predecessor index
and gains nothing from a trie proof; the benefit is concentrated in verifiers
with no local state-predecessor history (light clients, partial/sparse joins)
who would otherwise need an `O(depth_state(X))` walk of the state-DAG history to
establish it. As with `depth`, this MUST NOT be read as automatically enforced —
a room version adopting a `depth_state` leaf needs the same explicit MUST
obligating verifiers to check the recurrence before trusting a claimed value.

The concrete motivation is the same shape as `depth`'s but for the state
subgraph specifically: giving [MSC4521](4521-algebraic-set-reconciliation.md) a
cheap way to estimate reconciliation cost for the state-DAG portion of a
divergence without walking it, or letting a server cheaply gauge overall state
churn without resolving state at every point. A narrower,
per-`(type, state_key)` variant — counting edits to one specific piece of state
rather than the aggregate — is a straightforward further restriction of the same
recursion, useful specifically for detecting state-churn griefing on a single
key, but is a distinct quantity from the room-wide `depth_state` defined here
and would need its own leaf if wanted. Like the resolved-state trie above,
`depth_state` is a local, non-normative primitive sketched here for future use,
not a room-version consensus rule this MSC adopts.

## Future extensions

Future room versions may extend the proof fields or add more independently
provable metadata fields. Any extension MUST keep the event-root partition
unambiguous: every signed, identity-relevant event field must be committed to
exactly once, and verifiers must be able to determine which leaf position proves
or withholds each independently provable field.

## Relationship to other proposals

This room-version sketch is the native-verifiability counterpart to Part A's
sparse query endpoint. It defines event-intrinsic field proofs and a causal-set
search root, but not push gossip, session state, or bulk event repair.

Archived [Part B](archive/4511-part-b-merkle-overlay-backwards-compat.md)'s
signed overlay is the deployable, responder-scoped alternative for current room
versions. This Part C sketch is stronger but requires a future room version
because the metadata commitment must participate in event identity.

**Running the causal-set/state-inclusion trie construction over a room that
never adopted this sketch downgrades it to a Part B guarantee, not a Part C one,
and implementers reusing the code MUST NOT present the result as the latter.**
The trie code itself — build a set of `event_id`s, root it, produce and verify
inclusion/non-inclusion proofs — has no room-version dependency and runs
unchanged over any event-ID set, including one pulled from a legacy room that
predates this proposal. What changes is what the output means. A Part C proof is
verifiable because `causal_set` is a leaf folded into `other_signed_fields_hash`
and thus into `event_root` (see "Header tree construction"): the anchor event's
own sender signs the root, so "$X$ is/isn't an ancestor of $E$" is a claim the
anchor's sender is bound to. `state_root` has no such binding even in a room
that _has_ adopted this sketch — it is deliberately kept a local,
unauthoritative primitive for the reasons given in "State DAG interaction",
precisely because no event's signature commits to it. A `causal_set` computed
over a legacy, pre-adoption room lands in that same unbound category, but for a
different reason: not because the doc withholds the binding by design, as with
`state_root`, but because the binding mechanism (`causal_set` folded into
`event_root`) exists and would apply, except no legacy event ever signed a
`causal_set` field to begin with. Either way, the trie root computed after the
fact over such a room is a locally-computed, unauthoritative primitive — a proof
only in the sense that whoever computed it can sign the root themselves and
stand behind it as a responder, Part B's trust model, not that any room
participant committed to it as part of event identity. Implementers building
tooling against pre-adoption rooms (e.g. verifying ancestry in an
already-downloaded DAG) get the same $O(\log n)$ proof mechanics either way;
they do not get Part C's sender-committed guarantee unless the room actually
adopted this room version and the events being proven over actually signed the
relevant root.

[MSC4242: State DAGs](https://github.com/matrix-org/matrix-spec-proposals/pull/4242)
changes the room model by adding state-DAG edges and authorization semantics in
a new room version; see "State DAG interaction" under "Adopting room version
sketch" above for how a room version adopting both this sketch and MSC4242
commits and proves those edges.

The room-version naming format used for illustration here follows the
lexicographic room-version convention defined elsewhere in the proposals set;
the exact unstable identifier is a placeholder only.

## Security considerations

The major risks are incorrect field partitioning, metadata leaks through
selective disclosure, large repeated proof requests, and buggy proof validation
causing incorrect repair attempts. These are mitigated by hard local limits,
normal federation authorization, rate-limiting, explicit field partitioning, and
event-ID verification against `event_root`. Even with independently provable
metadata, a server should still fetch and verify full events before accepting
them, repairing state, or considering a gap resolved unless a later room-version
MSC defines a narrower operation that requires only the proven metadata.

### Bandwidth consumption

The bandwidth surface of the topology query endpoint and its mitigations are
covered in
[Part A, Security considerations](4511-a-topological-metadata-query-api.md#security-considerations);
the response-size limits, per-origin rate limits, and conservative defaults
described there apply unchanged. This proof profile's specific cost is the
sibling-hash material in `proofs`, which scales with the number of proven fields
and proven events.

### Hint validation and reputation

The hint-reputation heuristics defined in
[Part A, Security considerations](4511-a-topological-metadata-query-api.md#security-considerations)
apply unchanged. Two proof-specific notes apply:

- Fields such as `sender`, `type`, `depth`, `prev_events`, `auth_events`, and
  `prev_state_events` are directly verifiable against `event_root` in room
  versions that adopt this sketch, so contradicted metadata is provably false
  rather than merely suspicious.
- `candidate_servers` is not event-intrinsic and is not part of this native
  proof model; a poor candidate may simply be stale or unavailable rather than
  provably false.

Reputation decay and the rule that such data MUST NOT cause rejection of a valid
event still apply exactly as in Part A.

## References

- [Polkadot Fellowship RFC-0078: Merkleized Metadata][polkadot-rfc-0078] as
  prior art for committing to metadata with a root hash while revealing only the
  pieces needed by the verifier.
- [Crosby and Wallach, Efficient Data Structures for Tamper-Evident
  Logging][crosby-wallach] as foundational work on the security model and proof
  semantics for tamper-evident logs, including logarithmic membership and
  consistency proofs and authenticated query results over logged event
  attributes.
- [RFC 6962, Section 2.1](https://datatracker.ietf.org/doc/html/rfc6962#section-2.1)
  for the Merkle tree construction used by `event_header_root`.
- [Laurie and Kasper, Revocation Transparency][laurie-kasper] for the sparse
  Merkle tree: a fixed-depth tree over the full key space whose empty subtrees
  have precomputable default hashes, the basis of the causal trie.
- [Dahlberg, Pulls, and Peeters, Efficient Sparse Merkle Trees: Caching
  Strategies and Secure (Non-)Membership Proofs][dahlberg-smt] for caching
  sparse-tree nodes and for the security of non-membership proofs, which the
  causal trie's non-inclusion proofs rely on.
- [Ramabaja and Avdullahu, Compact Merkle Multiproofs][ramabaja-multiproof] and
  [McDonald, Understanding Sparse Merkle Multiproofs][mcdonald-multiproof] as
  prior art for the multiproof operation: sending shared siblings once and
  deriving node positions from the queried leaves rather than per-hash indices.
- [Wuille, `CPartialMerkleTree`][wuille-pmt] (Bitcoin) for a depth-first
  partial-tree proof encoding with a hard size bound, and [Champine, multi-range
  proofs][champine-multirange] (NebulousLabs `merkletree`) for decomposing key
  ranges into aligned subtrees, relevant to the prefix-range operation.
- [BLAKE3: one function, fast everywhere][blake3-spec] (O'Connor, Aumasson,
  Neves, Wilcox-O'Hearn) for the hash function used by every MSC4511
  construction, in its default hash mode with a 32-byte output.

[polkadot-rfc-0078]:
  https://polkadot-fellows.github.io/RFCs/approved/0078-merkleized-metadata.html
[crosby-wallach]:
  https://static.usenix.org/event/sec09/tech/full_papers/crosby.pdf
[laurie-kasper]: https://www.links.org/files/RevocationTransparency.pdf
[dahlberg-smt]: https://eprint.iacr.org/2016/683
[ramabaja-multiproof]: https://arxiv.org/abs/2002.07648
[mcdonald-multiproof]:
  https://www.wealdtech.com/articles/understanding-sparse-merkle-multiproofs/
[wuille-pmt]:
  https://github.com/bitcoin/bitcoin/commit/4bedfa9223d38bbc322d19e28ca03417c216700b
[champine-multirange]:
  https://gitlab.com/NebulousLabs/merkletree/-/commit/bae5b547495f9dddbd4ddeecfdcb00cb89d99d76
[blake3-spec]:
  https://github.com/BLAKE3-team/BLAKE3-specs/blob/master/blake3.pdf
