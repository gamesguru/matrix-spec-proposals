# MSC00FD: DMLS over Matrix — event mapping and transport

This document defines how a Cygnus room carries RFC 9420 MLS group state. It is
the wire contract between the DMLS models (`dmls-fork-resolution.md`,
`dmls_00fc.py`) and a Matrix client. It fixes event types, identifiers,
authorization, ordering, and the translation from `MergePlan` to room events. It
does not define new homeserver endpoints; everything here uses ordinary room
events, state events, and to-device messages.

Status: design draft. The merge policy is normative in
`dmls-fork-resolution.md`; this document only maps it onto Matrix.

## Scope

- One MLS group per Cygnus room, identified by the room ID (§3).
- Handshake messages (key packages, Commits, GroupInfo, external Commits) are
  room events, so every member sees the same DAG.
- Welcomes are to-device messages, because they are addressed to one device.
- Application data is an `m.room.encrypted` event with a DMLS algorithm.
- MSC00FC still authenticates events and devices; MLS still authenticates group
  state. The two signature layers are independent and both are checked.

Non-goals: MLS proposals as separate room events, a replacement for Matrix room
auth, server-side key storage, and a new room version's redaction rules.

## 1. Conventions

- **Base64url** means unpadded URL-safe base64 (`[A-Za-z0-9_-]`), as in 00FC.
- **Binary hashes** use BLAKE3. Matrix PDU content hashes and reference hashes
  keep SHA-256; nothing here changes `hashes` or `signatures`.
- **Canonical JSON** for content is the same strict canonical writer used by
  `rezzy-json`. Duplicate keys, floats, and integers outside the JSON safe range
  are invalid.
- `sender` is the Cygnus **principal** (`@` plus 43 base64url characters), not a
  Matrix user ID. Every room event in this document is a normal 00FC user event:
  it carries the custodian signature, the device signature, and the top-level
  `device_certificate` defined by 00FC §5.2.1.
- `device_id` is the Matrix device ID named by that certificate.
- A **member** is `(principal, device_id)`, matching the DMLS credential. Matrix
  room membership (`m.room.member`) is transport authorization only. A
  Matrix-joined user without an MLS leaf is not a DMLS member and cannot read
  application messages.

Examples below use readable placeholders such as `@alice:chat.example.org` for
the 43-character principal. On the wire the value is always the canonical
principal from 00FC; the placeholder is never accepted by a parser.

All lengths below are byte lengths after base64url decoding unless stated.

## 2. Identifiers

### 2.1 Event and object IDs

<!-- markdownlint-disable MD013 MD060 -->

| Name             | Definition                                                   |
| ---------------- | ------------------------------------------------------------ |
| `group_id`       | `BLAKE3("cygnus-dmls-group-v1\0" ‖ room_id)`                 |
| `commit_id`      | `BLAKE3("cygnus-dmls-commit-v1\0" ‖ mls_message_bytes)`      |
| `key_package_id` | `BLAKE3("cygnus-dmls-key-package-v1\0" ‖ key_package_bytes)` |
| `welcome_id`     | `BLAKE3("cygnus-dmls-welcome-v1\0" ‖ welcome_bytes)`         |
| `group_info_id`  | `BLAKE3("cygnus-dmls-group-info-v1\0" ‖ group_info_bytes)`   |

<!-- markdownlint-enable MD013 MD060 -->

`room_id` is the UTF-8 Matrix room ID, including the leading `!`. The digest is
32 bytes. Domain separation prevents a Commit from ever being mistaken for a key
package or a 00FC link.

`mls_message_bytes` is the TLS-serialized `MLSMessage` exactly as OpenMLS
`to_bytes()` emits it. The verifier decodes the field and recomputes the digest;
the declared value is never trusted.

### 2.2 Extremity reference

An extremity is `(mls_epoch, commit_id)`, where `mls_epoch` is the epoch of the
**resulting** group state after applying the Commit. A group created at epoch 0
and advanced by its first Commit is at extremity `(1, commit_id)`.

```json
{
  "mls_epoch": 7,
  "commit_id": "<base64url>",
  "event_id": "$..."
}
```

- `mls_epoch` and `commit_id` are the identity. They are compared and sorted
  exactly as `ExtremityId` does.
- `event_id` is required in room events, except for the group's genesis
  reference (§5 rule 3), and optional in to-device messages. It is a DAG hint:
  the verifier MUST locate that event, decode its content, and check that its
  `commit_id` matches. A referenced event that is not found, is not a DMLS
  Commit, or is not an ancestor of the referring event makes the reference
  invalid.
- Duplicate references to the same `(mls_epoch, commit_id)` are collapsed. Two
  Matrix events carrying byte-identical Commit messages are the same extremity;
  the earliest valid event is the canonical hint.

## 3. Room binding and capability

A room uses DMLS when its `m.room.create` content has both:

1. `room_version` starting with `tk.nutra.cygnus.` (currently
   `tk.nutra.cygnus.12`), and
2. a `tk.nutra.cygnus.dmls` object with `"version": 1`.

```json
{
  "room_version": "tk.nutra.cygnus.12",
  "creator_links": { "user": ["<link>"] },
  "tk.nutra.cygnus.dmls": {
    "version": 1,
    "ciphersuite": "MLS_128_DHKEMX25519_AES128GCM_SHA256_Ed25519"
  }
}
```

A Cygnus room **without** this object keeps the legacy Matrix E2EE path
(Megolm/Olm). This is the switch that replaces Megolm for one room without
changing any other room. Unknown DMLS versions are unsupported; a client MUST
NOT fall back to Megolm inside a room that advertises an unknown version.

The `group_id` is derived from the room ID, so all members compute the same
value without an extra event. A reboot (§11) is the only way a room has more
than one group ID.

## 4. Event types

<!-- markdownlint-disable MD013 MD060 -->

| Type                     | Kind      | Purpose                                           |
| ------------------------ | --------- | ------------------------------------------------- |
| `m.dmls.key_package`     | message   | Publish a single-use KeyPackage for one device.   |
| `m.dmls.commit`          | message   | One-parent MLS Commit and its GroupInfo.          |
| `m.dmls.merge`           | message   | MLS Commit that consumes more than one extremity. |
| `m.dmls.external_commit` | message   | Join by external Commit.                          |
| `m.dmls.reboot`          | message   | Start a replacement group after unrecoverable     |
|                          |           | state loss.                                       |
| `m.dmls.welcome`         | to-device | Addressed Welcome for one KeyPackage.             |
| `m.room.device_root`     | state     | MSC00FC device root (already defined by 00FC).    |
| `m.room.encrypted`       | message   | DMLS application ciphertext.                      |

<!-- markdownlint-enable MD013 MD060 -->

`m.dmls.commit` and `m.dmls.merge` share one content schema. A Commit with one
resolved extremity is `m.dmls.commit`; a Commit with two or more is
`m.dmls.merge`. This lets clients filter merges without parsing every Commit and
matches the `m.dmls.merge` nodes in the reference trace.

`m.dmls.*` message events are protocol traffic and SHOULD be hidden from the
timeline. They still participate in the room DAG and must not be redacted (§12).

## 5. Common Commit content

Both Commit types carry:

```json
{
  "group_id": "<base64url>",
  "mls_epoch": 7,
  "commit_id": "<base64url>",
  "base": { "mls_epoch": 6, "commit_id": "<base64url>", "event_id": "$..." },
  "resolves": [
    { "mls_epoch": 6, "commit_id": "<base64url>", "event_id": "$..." }
  ],
  "commit": "<base64url MLSMessage>",
  "group_info": "<base64url MLSMessage GroupInfo>",
  "proposals": ["<base64url MLSMessage Proposal>"],
  "plan": {
    "adds": ["<principal>:<device_id>"],
    "removes": ["<principal>:<device_id>"],
    "required_self_updates": ["<principal>:<device_id>"],
    "orphaned_external_joiners": ["<principal>:<device_id>"]
  }
}
```

Rules:

1. `group_id` MUST equal the room-derived group ID and the `group_id` inside the
   MLS group context. A mismatch is fatal for the event.
2. `commit_id` MUST equal `BLAKE3("cygnus-dmls-commit-v1\0" ‖ decoded(commit))`.
3. `base` is the held extremity the committer applied the Commit to. The
   committer MUST hold that state locally; observers MUST hold it to apply the
   event, or defer (§9). A `base` or `resolves` entry MAY omit `event_id` only
   when it names the group's genesis extremity
   `(0, BLAKE3("cygnus-dmls-genesis-v1\0" ‖ group_id))`; that state has no room
   event and is derivable from the room ID. Every other reference MUST carry
   `event_id`.
4. `resolves` MUST contain `base` and every other extremity the Commit
   supersedes. For `m.dmls.commit` it has exactly one element (the base). For
   `m.dmls.merge` it has at least two. Every element MUST be an ancestor of this
   event in the room DAG, and the referenced event's content MUST carry the same
   `commit_id`.
5. `mls_epoch` MUST equal `base.mls_epoch + 1`. Epochs never skip and never move
   backwards.
6. `group_info` MUST be the GroupInfo for the resulting epoch, exported with the
   ratchet tree (`with_ratchet_tree = true`). This is what lets a later external
   joiner reconstruct the group without an interactive request. It is bound to
   the Commit by the MLS `confirmed_transcript_hash`; the `commit_id` is an
   additional lookup key.
7. `proposals` lists standalone MLS Proposals this Commit commits to. It is
   empty when the Commit carries its proposals inline. Proposals are never sent
   as separate room events; this keeps a fork from applying half a proposal set.
8. `plan` is the audit record from `MergePlan`. Observers with every referenced
   branch MUST recompute the plan and reject an event whose `plan` differs.
   Observers missing a branch MUST defer rather than trust `plan`.
9. `plan.adds` and `plan.removes` name members, not key packages. The actual
   KeyPackage is the one inside the MLS Commit; `plan` is metadata.
10. `plan.required_self_updates` names members that were present in the base
    with a lower-generation leaf on another branch. They must send their own
    Update in a later epoch; the merge does not install their candidate leaf
    (`UpdateOther` is not RFC 9420).

`plan` uses `"<principal>:<device_id>"` because `MemberId` is a pair. The
principal and device are split at the **last** `:`. The principal itself never
contains `:` (00FC principals have no domain), so the split is unambiguous.

### 5.1 `m.dmls.merge` additional fields

A merge adds no fields beyond `resolves` and `plan`; `resolves` is what makes it
a merge. The merge event's sender MUST be a member of the selected base. A
non-member cannot merge.

### 5.2 Example

```json
{
  "type": "m.dmls.merge",
  "sender": "@Cl5rPGgj2s7JHMwFxSEOHfFYM_K0PDpnhXEMYwMgQuo",
  "state_key": null,
  "content": {
    "group_id": "h3M...",
    "mls_epoch": 7,
    "commit_id": "0e67...",
    "base": { "mls_epoch": 6, "commit_id": "d40a...", "event_id": "$abc" },
    "resolves": [
      { "mls_epoch": 6, "commit_id": "d40a...", "event_id": "$abc" },
      { "mls_epoch": 6, "commit_id": "9b80...", "event_id": "$def" }
    ],
    "commit": "AAJ...",
    "group_info": "AAK...",
    "proposals": [],
    "plan": {
      "adds": [],
      "removes": ["@alice:chat.example.org:D1"],
      "required_self_updates": ["@bob:chat.example.org:D2"],
      "orphaned_external_joiners": ["@carol:chat.example.org:D3"]
    }
  }
}
```

## 6. Key packages

A device publishes one or more KeyPackages so another member can add it.

```json
{
  "type": "m.dmls.key_package",
  "sender": "@alice:chat.example.org",
  "content": {
    "principal": "@alice:chat.example.org",
    "device_id": "ALICE1",
    "key_package_id": "<base64url>",
    "key_package": "<base64url KeyPackage>",
    "expires_ts": 1794000000000
  }
}
```

Rules:

1. `principal` MUST equal `sender`; `device_id` MUST equal the sender's
   top-level `device_certificate.device_id` and the device named by the
   KeyPackage credential.
2. The MLS KeyPackage MUST verify under its own signature, use the room's
   ciphersuite, and carry the `(principal, device_id)` credential from §1. The
   00FC event signature and the device certificate are checked before the
   KeyPackage is offered to anyone.
3. `key_package_id` MUST equal the domain-separated BLAKE3 of the decoded
   KeyPackage.
4. `expires_ts` is advisory. The MLS `lifetime` inside the KeyPackage is
   authoritative; `expires_ts` exists so clients can garbage-collect events.
5. A KeyPackage is **single-use**. A member building an Add MUST NOT use a
   `key_package_id` that any Commit in its local DAG already references, and
   MUST record the reference for every Add it sends. Two concurrent Adders can
   still choose the same package; the joiner consumes it at the first Welcome it
   accepts and the other branch's Welcome fails to decrypt. That branch must
   re-add with a fresh package (see Open Question 1).
6. After a device sees its KeyPackage referenced by an Add it accepts, it SHOULD
   publish a replacement. A small pool (for example three unexpired packages)
   reduces the chance that two Adders race on one package.
7. Key packages are not state. Replacing one is a new event, not a state update;
   old events remain as history.

The `m.dmls.key_package` event is public to the room. KeyPackages contain no
long-term secret; the init private key never leaves the device.

## 7. Welcomes

A Welcome is addressed to one device and MUST NOT be a room event.

```json
{
  "type": "m.dmls.welcome",
  "sender": "@alice:chat.example.org",
  "content": {
    "group_id": "<base64url>",
    "commit_event_id": "$...",
    "commit_id": "<base64url>",
    "key_package_id": "<base64url>",
    "welcome_id": "<base64url>",
    "welcome": "<base64url MLSMessage Welcome>"
  }
}
```

This is a to-device event (no `state_key`, no room DAG position). Rules:

1. Send it after the Commit event exists, to the device that owns the consumed
   KeyPackage. `commit_event_id` names that Commit; `key_package_id` names the
   added package.
2. The recipient MUST verify, in order:
   - it owns the private KeyPackage for `key_package_id`;
   - the room event `commit_event_id` exists, verifies under 00FC, is a DMLS
     Commit, and its decoded Commit adds `key_package_id`;
   - that event's `commit_id` equals this message's `commit_id`;
   - the Welcome decrypts and yields the same `group_id` and `mls_epoch`.
3. Only then may the recipient call `join_group` and treat itself as a member. A
   Welcome that fails any check is discarded; it MUST NOT create group state.
4. `welcome_id` is `BLAKE3("cygnus-dmls-welcome-v1\0" ‖ decoded(welcome))` and
   is used to deduplicate retries. Re-delivering the same Welcome to a device
   that already joined is a no-op.
5. To-device messages are not covered by the room DAG. The binding to
   `commit_event_id` is the authentication: the Commit's 00FC and MLS signatures
   authorize the addition, and the Welcome is confidential to the KeyPackage
   owner.
6. On a transient failure the sender MAY resend the identical Welcome. It MUST
   NOT build a new Welcome for the same KeyPackage and Commit.

A Welcome may be sent before the recipient has Matrix-joined the room. The
recipient can still decrypt it; it joins the room separately before sending
anything back.

## 8. External commits

An external Commit joins an MLS group without an Add/Welcome pair. It is
available when the joiner can read the target GroupInfo, normally because the
room is public and history visibility permits it.

```json
{
  "type": "m.dmls.external_commit",
  "sender": "@carol:chat.example.org",
  "content": {
    "group_id": "<base64url>",
    "mls_epoch": 8,
    "commit_id": "<base64url>",
    "commit": "<base64url MLSMessage>",
    "group_info": "<base64url MLSMessage GroupInfo>",
    "target": {
      "mls_epoch": 7,
      "commit_id": "<base64url>",
      "event_id": "$..."
    },
    "joiner": { "principal": "@carol:chat.example.org", "device_id": "CAROL1" }
  }
}
```

Rules:

1. The joiner MUST already be a Matrix member of the room (the event has to be
   sendable), but MUST NOT already have a live leaf.
2. `target` names the extremity whose `group_info` was used. That event MUST be
   an ancestor of this one. `mls_epoch` is `target.mls_epoch + 1`.
3. `joiner` MUST equal the sender and the device certificate. An external Commit
   uses no KeyPackage, so the event carries no `key_package_id`; its `commit_id`
   identifies it, and a Commit is only ever applied once. The receiver MUST
   check that the Commit carries no Add, Update or Remove proposal, that the
   joiner holds no leaf in the `target` state, and that the resulting tree has
   exactly one more leaf, for the joiner. The Remove check matters because an
   MLS external Commit by an identity that already has a leaf resyncs it by
   Removing the old leaf; that is a different operation and is refused here.
4. `group_info` is the resulting epoch's GroupInfo, as in §5.
5. `resolves` is implicit: an external commit resolves `target`. The event has
   no `base` because the joiner did not hold the prior group state.
6. Observers classify the join with `external_join_status` (§9.3). A joiner that
   is classified `ORPHANED` MUST discard the epoch secrets from this Commit, and
   issue a new external Commit against a current tip. It MUST NOT reuse the old
   Commit.

`m.dmls.external_commit` is deliberately a separate type: its sender is not yet
a DMLS member, so the "sender must be in the base" rule in §10 does not apply.

## 9. Processing and fork resolution

### 9.1 Local state

For every extremity the client can act on, it keeps:

- the `Branch` value from `merge.rs` (members, retained removals, external
  joiners, `resolves`);
- the serialized `MlsGroup` state for that extremity (OpenMLS `save`/`load`);
- the mapping `commit_id -> room event` used for DAG checks.

The room DAG is the durable log; these are derived caches. A cache miss is not a
reason to guess. If the client does not hold the state for every requested
extremity, it MUST defer (`MergeError::MissingBaseState`) and MAY schedule
recovery (§11).

### 9.2 Ingesting a Commit

1. Verify the 00FC event (custodian, device, certificate) using the
   `auth_events` at the event, not current room state.
2. Decode `commit`, recompute `commit_id`, and check `group_id` and `mls_epoch`.
3. Resolve `base` and every `resolves` entry to a held state and a room event. A
   missing item defers the event.
4. Verify DAG ancestry: each referenced event is an ancestor of this one.
5. Load the base group state and apply the MLS Commit with OpenMLS. The MLS
   library verifies the Commit signature, epoch, and parent hash.
6. Check the resulting group context matches `group_id` and `mls_epoch`.
7. Recompute the `MergePlan` if this is a merge and all branches are held;
   reject a mismatched `plan`.
8. Derive the new `Branch`:
   - members are the leaves after applying the Commit;
   - `resolves` is the event's `resolves` set;
   - removals retain the evicted `LeafNode`;
   - external joiners are those added by `m.dmls.external_commit`.
9. Store the new state and apply the extremity update:

```text
extremities = (extremities - resolves) union {new_extremity}
```

This is `apply_resolved_set`. It is idempotent: re-processing the same event
leaves the set unchanged.

### 9.3 Merging

When the extremity set has more than one tip, a member that holds all of them
plans a merge:

1. Build `Branch` values keyed by `(principal, device_id)` using
   `DeviceRootRegistry::identity_of` for historical leaves and
   `is_active`/`require_active` for live ones.
2. Call
   `plan_with_device_roots(requested, held, group_id, registry, verify_leaf)`.
   The `verify_leaf` callback must check the `LeafNode` signature at its slot
   and reject a `KeyPackage`-sourced leaf when `for_update` is true.
3. Turn the plan into one MLS Commit:
   - `removes` become Remove proposals;
   - `adds` become Add proposals using the named members' KeyPackages;
   - `required_self_updates` are not applied; they are recorded in `plan` and
     each named member sends its own Update afterwards.
4. The Commit's `resolves` is the requested set; `base` is `plan.base`.
5. Send `m.dmls.merge` (or `m.dmls.commit` if the set had one tip) with the new
   GroupInfo and `plan`.
6. After the merge, each member in `required_self_updates` sends `m.dmls.commit`
   with a self-update. That is a new epoch, not a repair of the merge.

A client MUST NOT invent an `UpdateOther` proposal. If it cannot self-update
(e.g. it lost the device key), recovery is Remove + Add with a fresh KeyPackage
or a reboot.

### 9.4 External join status

`external_join_status` runs against the local extremity set:

- `PENDING` if the join Commit is still a tip, the set is empty, a tip is not
  held, a tip is not provably descended from the join, or tips disagree.
- `ACCEPTED` if every tip is held, descends from the join, and contains the
  joiner.
- `ORPHANED` if every tip is held, descends from the join, and excludes the
  joiner.

An orphaned joiner re-issues against a current tip (§8 rule 6).

## 10. Authorization

<!-- markdownlint-disable MD013 MD060 -->

| Event                    | Who may send                                             |
| ------------------------ | -------------------------------------------------------- |
| `m.dmls.key_package`     | The principal and device named in the content.           |
| `m.dmls.commit`          | An active DMLS member of the Commit's `base`.            |
| `m.dmls.merge`           | An active DMLS member of the selected `base`.            |
| `m.dmls.external_commit` | A Matrix member with no live DMLS leaf, as `joiner`.     |
| `m.room.device_root`     | The principal, per 00FC; `master_signature` is checked.  |
| `m.room.encrypted`       | An active DMLS member of the epoch named in the content. |

<!-- markdownlint-enable MD013 MD060 -->

"Active" means `DeviceRootRegistry::is_active`: the leaf's signature key is
certified for the claimed device, is not revoked, and the certificate chains to
the active `m.room.device_root`. A revoked or stale device cannot send a Commit
even if its Matrix account is still joined.

A Commit from a non-member, a device without a certificate, or a leaf that is
not in `base` is ignored. It does not create an extremity and must not be
retried by the sender as if it were valid.

## 11. Reboot and recovery

`m.dmls.reboot` starts a replacement group when a member cannot reconstruct a
tip:

```json
{
  "type": "m.dmls.reboot",
  "sender": "@alice:chat.example.org",
  "content": {
    "old_group_id": "<base64url>",
    "new_group_id": "<base64url>",
    "reason": "state-loss",
    "members": ["@bob:chat.example.org:BOB1"],
    "base": { "mls_epoch": 9, "commit_id": "<base64url>", "event_id": "$..." }
  }
}
```

The rebooter creates a new MLS group with
`new_group_id = BLAKE3("cygnus-dmls-reboot-v1\0" ‖ old_group_id ‖ base.commit_id)`,
includes itself, and sends each listed member a normal Add + Welcome. The new
group's epoch-0 Commit is an `m.dmls.commit` carrying the new `group_id`; it is
not a member of the old group's extremity set.

Receivers accept a reboot only if the sender is an active member of `base` and
the listed members are a subset of the old membership. A reboot does not merge
old epochs; it abandons them. Old ciphertext remains unreadable to members who
lost the old epoch secrets, which is the point.

Recovery without a reboot:

- A member that holds a stale branch but not the winning tip MAY issue an
  external Commit against a winner's GroupInfo if it still has Matrix access.
- Otherwise an existing member re-adds it with a fresh KeyPackage (`Remove` +
  `Add`), which loses generation continuity by design.

## 12. Serialization, size and redaction

- Every binary MLS object is one unpadded base64url string. There is no line
  wrapping and no padding.
- A single room event is limited by the homeserver's event size (64 KiB is the
  federation default). `group_info` with a ratchet tree grows linearly with the
  group. Implementations MUST enforce a configured maximum group size and refuse
  to create a Commit whose event would exceed the limit.
- If fragmentation is needed, the extension is an `m.dmls.chunk` message with
  `{stream_id, index, count, digest, data}` and a parent Commit that references
  `{stream_id, count, digest}` instead of the inline object. This document does
  not define chunk assembly; until it does, oversized payloads are unsupported.
- DMLS content MUST survive redaction. A redacted `m.dmls.commit` is
  unverifiable, so a room that permits redaction of these keys cannot run DMLS.
  The Cygnus room version's redaction rules must preserve every field in §5, §6,
  §7, §8, and the `m.room.device_root` tuple. This is a room-version-level
  requirement, not a client convention.
- Application ciphertext (`m.room.encrypted`) may be redacted; that destroys the
  message but not group state.

## 13. Application messages

Application data uses the standard encrypted-event shape with a DMLS algorithm:

```json
{
  "type": "m.room.encrypted",
  "sender": "@alice:chat.example.org",
  "content": {
    "algorithm": "tk.nutra.cygnus.dmls.v1",
    "group_id": "<base64url>",
    "mls_epoch": 7,
    "sender_device": "ALICE1",
    "ciphertext": "<base64url MLSMessage PrivateMessage>"
  }
}
```

The plaintext is canonical JSON for the inner event:

```json
{
  "room_id": "!room:example.org",
  "type": "m.room.message",
  "content": { "msgtype": "m.text", "body": "hello" }
}
```

Rules:

1. `room_id` is inside the ciphertext so a ciphertext cannot be replayed into
   another room. `sender` is not inside; it is derived from the MLS leaf.
2. The receiver decrypts with the epoch named in the ciphertext, verifies the
   leaf is an active member of that epoch, and then handles the inner event
   exactly as a Megolm-decrypted event would be handled.
3. `sender_device` is a display hint. The authoritative sender is the MLS leaf.
4. A message for an epoch the client does not hold is buffered until the group
   state is available, or dropped after a configurable window.
5. MLS forward secrecy means old epochs cannot be re-read after the client
   discards their secrets. History backup is out of scope for this document.

## 14. Worked flow

1. Alice creates a room with `tk.nutra.cygnus.dmls.version = 1`. She creates the
   MLS group with `group_id = BLAKE3("cygnus-dmls-group-v1\0" ‖ room_id)` at
   epoch 0. Creation publishes nothing: the epoch-0 state is her local genesis
   extremity `(0, BLAKE3("cygnus-dmls-genesis-v1\0" ‖ group_id))`. Her first
   event is the epoch-1 `m.dmls.commit` (the initial Add) whose `base` and sole
   `resolves` entry is that genesis reference with no `event_id`; it carries
   GroupInfo.
2. Bob publishes `m.dmls.key_package`.
3. Alice sends `m.dmls.commit` at epoch 1 containing an Add for Bob's package,
   then sends `m.dmls.welcome` to Bob's device bound to that event.
4. Bob verifies the Commit, joins, and publishes a replacement KeyPackage.
5. Carol Matrix-joins the public room and sends `m.dmls.external_commit` against
   the epoch-1 GroupInfo. Everyone applies it; Carol's leaf is in epoch 2.
6. Alice and Bob each Commit from epoch 2 while offline from each other. Two
   extremities exist at epoch 3.
7. Carol holds both. She runs `plan_with_device_roots`, sends `m.dmls.merge`
   with `resolves = [alice_tip, bob_tip]`, and the group converges at epoch 4.
8. If the plan required a self-update from Bob, Bob sends it at epoch 5.

## 15. Implementation mapping

<!-- markdownlint-disable MD013 MD060 -->

| Model / API                             | Transport use                                     |
| --------------------------------------- | ------------------------------------------------- |
| `ExtremityId`                           | `(mls_epoch, commit_id)` in §2.2.                 |
| `Branch`                                | Derived from one held group state.                |
| `DmlsMergeState`                        | The client's `held` map plus tip set.             |
| `plan_merge` / `plan_with_device_roots` | Runs on ingest of a merge and on tip change.      |
| `MergePlan`                             | Becomes one Commit plus its `plan` field.         |
| `apply_resolved_set`                    | The §9.2 step-9 update.                           |
| `DeviceRootRegistry`                    | Built from `m.room.device_root` and certificates. |
| `DmlsClient::key_package`               | `m.dmls.key_package` body.                        |
| `DmlsClient::add_member`                | Commit + Welcome pair.                            |
| `DmlsClient::join_group`                | After a verified `m.dmls.welcome`.                |
| `DmlsClient::encrypt` / `receive`       | `m.room.encrypted` ciphertext.                    |

<!-- markdownlint-enable MD013 MD060 -->

## 16. Security considerations

- **Two signature layers.** 00FC proves who sent the event and that the device
  is certified. MLS proves the Commit is valid for the group. Skipping either
  check is a vulnerability: a valid MLS Commit from an uncertified device must
  be rejected, and a valid 00FC event with a malformed Commit must be rejected.
- **`auth_events`, not current state.** Identity and device eligibility for a
  Commit are resolved from the event's `auth_events`, as in 00FC. A later
  rotation cannot retroactively authorize an old sender, and a current root
  cannot be used to bless a historical leaf.
- **Missing state is not a merge input.** A client that lacks a tip must defer,
  not choose the subset it holds. Choosing a subset is how two clients converge
  on different bases.
- **Key package races.** Single-use packages make concurrent Adds racy. The pool
  and replacement rules reduce, but do not eliminate, stranded branches. See
  Open Question 1.
- **Welcome replay.** A Welcome is bound to one Commit and one KeyPackage. A
  replayed Welcome to a device that already joined is ignored; a Welcome bound
  to a different Commit is rejected.
- **Metadata.** Handshake events reveal group membership changes, epochs, and
  device identities to the homeserver and to room members. MLS protects message
  content, not this metadata.
- **Denial of service.** A member can send many valid Commits and force merges.
  Clients SHOULD bound retained extremities and rate-limit merge attempts.
  Matrix power levels and room auth still apply to the events themselves.

## 17. Open questions

1. **Concurrent Adds and KeyPackage selection.** Two Adders can consume the same
   package or add the same member with different packages, producing a
   `MembershipConflict` at the same generation. Options: a deterministic
   per-member KeyPackage choice, a single designated adder, or a rule that
   treats a KeyPackage-sourced Add as generation 1 and lets the higher one win.
   Needs a vectors-backed decision.
2. **GroupInfo size.** Carrying a ratchet tree in every Commit is simple but
   O(n) per epoch. Alternatives: periodic tree publication, on-demand to-device
   tree requests, or a chunked `m.dmls.ratchet_tree` state event.
3. **Chunk assembly.** §12 names the shape but not the ordering, retry, or
   partial-stream expiry rules.
4. **Redaction.** The Cygnus room version must preserve DMLS content. That is a
   server-side room-version change, not something a client can enforce.
5. **Reboot authorization.** §11 accepts a reboot from any active member. A room
   may want a stricter rule (creator, power level, or a quorum) to prevent a
   malicious member from fragmenting the group.
6. **History visibility for external joins.** §8 assumes the joiner can read the
   target GroupInfo. Rooms with restrictive history visibility need a
   state-event mirror or a different discovery path.

## References

- `dmls-fork-resolution.md`: extremity selection, identity-keyed merge planning,
  and the device-root bridge.
- `00FC-self-certifying-identities.md`: principals, device certificates,
  `m.room.device_root`, and event authorization.
- RFC 9420: MLS protocol, especially §7.7 (Add placement), §7.9.2 (parent hash),
  and §12.1.2 (Update scope).
