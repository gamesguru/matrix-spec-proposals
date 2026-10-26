#!/usr/bin/env python3
"""Prototype of the causal cutover predicates in Open Problem 2.

This is not room-version N authorization. It models only the graph predicates
the proposal would need with a separate m.room.server_seal state event:

  - only the server may send a seal, signed under an epoch at least as high;
  - a seal names the exact last unambiguous seal in `previous_seal`, and that
    event must be in its ancestry;
  - a seal may not name or merge a rejected same-height sibling;
  - an event signed by that server below the seal's sealed_height contributes
    only if it is in the seal's causal past;
  - a relay advancement neither seals nor erases an existing seal;
  - Pass 0 walks upward and resolves the last unambiguous seal;
  - a separate device root advances by exactly one generation within a user
    epoch height; a conflict freezes it until a higher user epoch re-anchors
    it at generation 1.

Running the file checks those predicates. It does not model event auth, state
resolution, or signatures.
"""

from typing import Dict, Iterable, List, Optional, Set, Tuple


class Event:
    def __init__(
        self,
        eid: str,
        prev: Tuple[str, ...],
        signer: str,
        signer_height: int,
        sealed_height: Optional[int] = None,
        seal: bool = False,
        previous_seal: Optional[str] = None,
        user_epoch_height: Optional[int] = None,
        generation: Optional[int] = None,
        previous_root: Optional[str] = None,
        signatures: Optional[Iterable[str]] = None,
    ) -> None:
        self.eid = eid
        self.prev = prev
        self.signer = signer
        self.signer_height = signer_height
        self.sealed_height = sealed_height
        self.seal = seal
        self.previous_seal = previous_seal
        self.user_epoch_height = user_epoch_height
        self.generation = generation
        self.previous_root = previous_root
        self.signatures = (
            frozenset(signatures) if signatures is not None else frozenset({signer})
        )


def ancestors(eid: str, events: Dict[str, Event]) -> Set[str]:
    seen: Set[str] = set()
    stack: List[str] = [eid]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        ev = events.get(cur)
        if ev is not None:
            stack.extend(ev.prev)
    return seen


def is_ancestor(ancestor: str, event: Event, events: Dict[str, Event]) -> bool:
    return ancestor in ancestors(event.eid, events)


def seal_auth_ok(
    seal: Event,
    current: Optional[Event],
    rejected: Set[str],
    events: Dict[str, Event],
) -> bool:
    """Signed at or above its height, naming the exact last unambiguous seal."""
    if not seal.seal or seal.sealed_height is None:
        return False
    if seal.signer_height < seal.sealed_height:
        return False
    anc = ancestors(seal.eid, events)
    if anc & rejected:
        return False
    if current is None:
        return seal.previous_seal is None and seal.sealed_height == 1
    if current.sealed_height is None or seal.sealed_height <= current.sealed_height:
        return False
    return seal.previous_seal == current.eid and current.eid in anc


def resolve_seal(seals: Iterable[Event], events: Dict[str, Event]) -> Optional[Event]:
    """Walk upward; a same-height pair is equivocation and does not advance."""
    by_height: Dict[int, Dict[str, Event]] = {}
    for ev in seals:
        if ev.seal and ev.sealed_height is not None:
            by_height.setdefault(ev.sealed_height, {})[ev.eid] = ev
    current: Optional[Event] = None
    rejected: Set[str] = set()
    for height in sorted(by_height):
        valid = [
            ev
            for ev in by_height[height].values()
            if seal_auth_ok(ev, current, rejected, events)
        ]
        if len(valid) == 1:
            current = valid[0]
        elif len(valid) > 1:
            if current is None:
                common = set.intersection(*(ancestors(ev.eid, events) for ev in valid))
            else:
                common = ancestors(current.eid, events)
            for ev in valid:
                branch_only = ancestors(ev.eid, events) - common
                rejected |= {
                    aid
                    for aid in branch_only
                    if aid == ev.eid
                    or (aid in events and ev.signer in events[aid].signatures)
                }
    return current


def resolve_root(
    roots: Iterable[Event],
    events: Dict[str, Event],
    max_user_epoch_height: int,
) -> Optional[Event]:
    """Generation advances by one; a conflict freezes until a user-epoch advance."""
    by_epoch: Dict[int, Dict[int, Dict[str, Event]]] = {}
    for ev in roots:
        if (
            ev.user_epoch_height is not None
            and ev.generation is not None
            and ev.user_epoch_height <= max_user_epoch_height
        ):
            by_epoch.setdefault(ev.user_epoch_height, {}).setdefault(ev.generation, {})[
                ev.eid
            ] = ev
    current: Optional[Event] = None
    current_height = 0
    rejected: Set[str] = set()
    for epoch_height in sorted(by_epoch):
        for generation in sorted(by_epoch[epoch_height]):
            valid: List[Event] = []
            for ev in by_epoch[epoch_height][generation].values():
                if ancestors(ev.eid, events) & rejected:
                    continue
                if ev.previous_root is None:
                    if current is None and epoch_height >= 0 and generation == 1:
                        valid.append(ev)
                    continue
                if current is None or ev.previous_root != current.eid:
                    continue
                expected = (
                    1
                    if epoch_height > current_height
                    else (current.generation or 0) + 1
                )
                if generation != expected:
                    continue
                if not is_ancestor(current.eid, ev, events):
                    continue
                valid.append(ev)
            if len(valid) == 1:
                current = valid[0]
                current_height = epoch_height
            elif len(valid) > 1:
                common = (
                    ancestors(current.eid, events) if current is not None else set()
                )
                for ev in valid:
                    branch_only = ancestors(ev.eid, events) - common
                    rejected |= {
                        aid
                        for aid in branch_only
                        if aid == ev.eid
                        or (aid in events and ev.signer in events[aid].signatures)
                    }
    return current


def cutover_allows(ev: Event, seal: Optional[Event], events: Dict[str, Event]) -> bool:
    """Whether `ev` may contribute once `seal` is accepted in the room."""
    if seal is None or seal.sealed_height is None:
        return True
    if ev.signer != seal.signer:
        return True
    if ev.signer_height >= seal.sealed_height:
        return True
    return is_ancestor(ev.eid, seal, events)


def cert_allows(
    cert_generation: int,
    cert_ssk: str,
    epoch_generation: int,
    epoch_ssk: str,
) -> bool:
    """A certificate is valid only at the device root that committed its key."""
    return cert_generation == epoch_generation and cert_ssk == epoch_ssk


def generation_bump(previous: int, new: int) -> bool:
    return new == previous + 1


def run() -> int:
    e0 = Event("$e0", (), "S", 0)
    m0 = Event("$m0", ("$e0",), "S", 0)
    seal1 = Event(
        "$seal1", ("$m0",), "S", 1, sealed_height=1, seal=True, previous_seal=None
    )
    evil = Event("$evil", ("$e0",), "S", 0)
    other = Event("$other", ("$e0",), "T", 0)
    relay1 = Event("$relay1", ("$e0",), "R", 1)
    relay2 = Event("$relay2", ("$relay1",), "R", 2)
    seal2 = Event(
        "$seal2",
        ("$seal1",),
        "S",
        2,
        sealed_height=2,
        seal=True,
        previous_seal="$seal1",
    )
    branch2b = Event("$b2b", ("$e0",), "S", 1)
    otherpost = Event("$otherpost", ("$e0",), "T", 0)
    alice_msg = Event("$alicemsg", ("$e0",), "U", 0, signatures=("U", "S"))
    seal2b = Event(
        "$seal2b",
        ("$seal1", "$b2b", "$otherpost", "$alicemsg"),
        "S",
        2,
        sealed_height=2,
        seal=True,
        previous_seal="$seal1",
    )
    seal3_bad = Event(
        "$seal3bad",
        ("$seal2b",),
        "S",
        3,
        sealed_height=3,
        seal=True,
        previous_seal="$seal2b",
    )
    seal3_smuggle = Event(
        "$seal3smuggle",
        ("$seal1", "$seal2b"),
        "S",
        3,
        sealed_height=3,
        seal=True,
        previous_seal="$seal1",
    )
    seal3_branch = Event(
        "$seal3branch",
        ("$seal1", "$b2b"),
        "S",
        3,
        sealed_height=3,
        seal=True,
        previous_seal="$seal1",
    )
    m1_clean = Event("$m1clean", ("$seal1",), "S", 1)
    seal3_clean = Event(
        "$seal3clean",
        ("$m1clean", "$otherpost"),
        "S",
        3,
        sealed_height=3,
        seal=True,
        previous_seal="$seal1",
    )
    seal2_sameheight = Event(
        "$seal2same",
        ("$seal2",),
        "S",
        2,
        sealed_height=2,
        seal=True,
        previous_seal="$seal2",
    )
    seal3_alice = Event(
        "$seal3alice",
        ("$m1clean", "$alicemsg"),
        "S",
        3,
        sealed_height=3,
        seal=True,
        previous_seal="$seal1",
    )
    root1 = Event(
        "$root1",
        ("$m0",),
        "U",
        0,
        user_epoch_height=1,
        generation=1,
    )
    root0 = Event("$root0", ("$m0",), "U", 0, user_epoch_height=0, generation=1)
    root0a = Event("$root0a", ("$m0",), "U", 0, user_epoch_height=0, generation=1)
    root0b = Event(
        "$root0b", ("$m0", "$otherpost"), "U", 0, user_epoch_height=0, generation=1
    )
    root1_after_initial_conflict = Event(
        "$root1afterconflict", ("$m0",), "U", 0, user_epoch_height=1, generation=1
    )
    root1_bad_reanchor = Event(
        "$root1bad", ("$root0a",), "U", 0, user_epoch_height=1, generation=1
    )
    root2_initial = Event(
        "$root2initial", ("$m0",), "U", 0, user_epoch_height=2, generation=1
    )
    root2a = Event(
        "$root2a",
        ("$root1",),
        "U",
        0,
        user_epoch_height=1,
        generation=2,
        previous_root="$root1",
    )
    root2b = Event(
        "$root2b",
        ("$root1", "$otherpost"),
        "U",
        0,
        user_epoch_height=1,
        generation=2,
        previous_root="$root1",
    )
    root3skip = Event(
        "$root3skip",
        ("$root1",),
        "U",
        0,
        user_epoch_height=1,
        generation=3,
        previous_root="$root1",
    )
    root2at2 = Event(
        "$root2at2",
        ("$root1", "$otherpost"),
        "U",
        0,
        user_epoch_height=2,
        generation=1,
        previous_root="$root1",
    )
    root2at2b = Event(
        "$root2at2b",
        ("$root1",),
        "U",
        0,
        user_epoch_height=2,
        generation=1,
        previous_root="$root1",
    )
    seal_low = Event(
        "$seallow", ("$m0",), "S", 0, sealed_height=1, seal=True, previous_seal=None
    )
    events = {
        ev.eid: ev
        for ev in (
            e0,
            m0,
            seal1,
            evil,
            other,
            relay1,
            relay2,
            seal2,
            branch2b,
            otherpost,
            alice_msg,
            seal2b,
            seal2_sameheight,
            seal3_bad,
            seal3_smuggle,
            seal3_branch,
            m1_clean,
            seal3_clean,
            seal3_alice,
            seal_low,
            root1,
            root0,
            root0a,
            root0b,
            root1_after_initial_conflict,
            root1_bad_reanchor,
            root2_initial,
            root2a,
            root2b,
            root3skip,
            root2at2,
            root2at2b,
        )
    }
    newest = resolve_seal((seal1, seal2), events)
    conflict_a = resolve_seal((seal1, seal2, seal2b), events)
    conflict_b = resolve_seal((seal2b, seal2, seal1), events)
    recovered = resolve_seal(
        (seal1, seal2, seal2b, seal3_bad, seal3_smuggle, seal3_branch, seal3_clean),
        events,
    )

    checks = [
        (
            "sealed rotation rejects an old-height sibling",
            not cutover_allows(evil, seal1, events),
        ),
        (
            "honest old-height ancestor survives",
            cutover_allows(m0, seal1, events),
        ),
        (
            "other signers are not filtered by this seal",
            cutover_allows(other, seal1, events),
        ),
        (
            "a relay advancement does not seal",
            cutover_allows(evil, relay1, events),
        ),
        (
            "a later relay does not erase the seal",
            resolve_seal((seal1,), events) is seal1
            and not cutover_allows(evil, seal1, events),
        ),
        (
            "a new seal names and descends from the previous seal",
            seal2.previous_seal == seal1.eid and is_ancestor(seal1.eid, seal2, events),
        ),
        (
            "a later seal at the same height is rejected",
            resolve_seal((seal1, seal2, seal2_sameheight), events) is seal2
            and not seal_auth_ok(seal2_sameheight, seal2, set(), events),
        ),
        (
            "the highest unambiguous seal wins",
            newest is not None and newest.eid == "$seal2",
        ),
        (
            "a seal under a lower epoch is rejected",
            not seal_auth_ok(seal_low, None, set(), events),
        ),
        (
            "a same-height conflict retains the previous seal",
            conflict_a is seal1,
        ),
        (
            "conflict resolution is order-independent",
            conflict_a is conflict_b,
        ),
        (
            "duplicate seal event IDs are idempotent",
            resolve_seal((seal1, seal2, seal2), events) is seal2,
        ),
        (
            "a later seal may advance from the last unambiguous seal",
            resolve_seal((seal1, seal2, seal2b, seal3_clean), events) is seal3_clean,
        ),
        (
            "a seal naming a rejected predecessor is rejected",
            resolve_seal((seal1, seal2, seal2b, seal3_bad), events) is seal1,
        ),
        (
            "a seal merging a rejected branch is rejected",
            resolve_seal((seal1, seal2, seal2b, seal3_smuggle), events) is seal1,
        ),
        (
            "a seal merging only a rejected branch event is rejected",
            resolve_seal((seal1, seal2, seal2b, seal3_branch), events) is seal1,
        ),
        (
            "a higher seal extending the last unambiguous seal recovers cleanly",
            recovered is seal3_clean
            and cutover_allows(m1_clean, recovered, events)
            and not cutover_allows(branch2b, recovered, events),
        ),
        (
            "innocent third-party events do not poison recovery",
            resolve_seal((seal1, seal2, seal2b, seal3_clean), events) is seal3_clean,
        ),
        (
            "a countersigned user event is tainted by the server signature",
            resolve_seal((seal1, seal2, seal2b, seal3_alice), events) is seal1,
        ),
        (
            "an initial device root is valid at genesis height zero",
            resolve_root((root0,), events, 0) is root0,
        ),
        (
            "an initial device root may first appear at a later resolved epoch",
            resolve_root((root2_initial,), events, 2) is root2_initial,
        ),
        (
            "an initial-root conflict can re-anchor without merging rejected branches",
            resolve_root((root0a, root0b, root1_after_initial_conflict), events, 1)
            is root1_after_initial_conflict,
        ),
        (
            "an initial root cannot re-anchor through a rejected branch",
            resolve_root((root0a, root0b, root1_bad_reanchor), events, 1) is None,
        ),
        (
            "a same-generation root conflict freezes at the previous root",
            resolve_root((root1, root2a, root2b), events, 2) is root1,
        ),
        (
            "a root cannot skip a frozen generation at the same epoch height",
            resolve_root((root1, root2a, root2b, root3skip), events, 2) is root1,
        ),
        (
            "a user-epoch advance re-anchors a frozen root",
            resolve_root((root1, root2a, root2b, root2at2), events, 2) is root2at2,
        ),
        (
            "a device root cannot claim an epoch above resolved room state",
            resolve_root((root1, root2at2), events, 1) is root1,
        ),
        (
            "a master-key thief can freeze the re-anchored epoch too",
            resolve_root((root1, root2a, root2b, root2at2, root2at2b), events, 2)
            is root1,
        ),
        (
            "an old certificate is rejected at the new generation",
            not cert_allows(1, "ssk1", 2, "ssk2"),
        ),
        (
            "the current certificate is accepted",
            cert_allows(2, "ssk2", 2, "ssk2"),
        ),
        (
            "a generation bump advances by exactly one",
            generation_bump(1, 2)
            and not generation_bump(2, 2)
            and not generation_bump(1, 3),
        ),
    ]
    failed = 0
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
        if not ok:
            failed += 1
    print(f"\n{len(checks) - failed}/{len(checks)} cutover prototype checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(run())
