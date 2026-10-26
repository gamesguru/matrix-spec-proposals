#!/usr/bin/env python3
"""Prototype of the causal cutover predicates in Open Problem 2.

This is not room-version N authorization. It models only the graph predicates
the proposal would need with a separate m.room.server_seal state event:

  - only the server may send a seal, signed under an epoch at least as high;
  - Pass 0 resolves the highest unambiguous seal height first; a same-height
    conflict falls back without tainting event ancestry;
  - an event signed by that server below the seal's sealed_height contributes
    only if it is in the seal's causal past;
  - a relay advancement neither seals nor erases an existing seal;
  - device roots are eligible only at the resolved user-epoch height and the
    highest unambiguous generation wins; a conflict retains its named parent.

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
    seal: Event, previous: Optional[Event], events: Dict[str, Event]
) -> bool:
    """A seal is signed at/above its height and descends from a lower seal."""
    if (
        not seal.seal
        or seal.sealed_height is None
        or seal.sealed_height < 1
        or seal.signer_height < seal.sealed_height
    ):
        return False
    if seal.previous_seal is None:
        return previous is None
    if (
        previous is None
        or not previous.seal
        or previous.signer != seal.signer
        or previous.sealed_height is None
        or previous.sealed_height >= seal.sealed_height
        or seal.previous_seal != previous.eid
    ):
        return False
    return is_ancestor(previous.eid, seal, events)


def resolve_seal(seals: Iterable[Event], events: Dict[str, Event]) -> Optional[Event]:
    """Choose the highest unambiguous valid height; conflicts taint no history."""
    by_id = {ev.eid: ev for ev in seals if ev.seal and ev.sealed_height is not None}
    by_height: Dict[int, Dict[str, Event]] = {}
    valid_cache: Dict[str, bool] = {}

    def valid(ev: Event, visiting: Set[str]) -> bool:
        if ev.eid in valid_cache:
            return valid_cache[ev.eid]
        if ev.eid in visiting:
            return False
        if ev.previous_seal is None:
            ok = seal_auth_ok(ev, None, events)
        else:
            previous = by_id.get(ev.previous_seal)
            ok = (
                previous is not None
                and seal_auth_ok(ev, previous, events)
                and valid(previous, visiting | {ev.eid})
            )
        valid_cache[ev.eid] = ok
        return ok

    for ev in by_id.values():
        if ev.sealed_height is not None and valid(ev, set()):
            by_height.setdefault(ev.sealed_height, {})[ev.eid] = ev
    for height in sorted(by_height, reverse=True):
        candidates = list(by_height[height].values())
        if len(candidates) == 1:
            return candidates[0]
        # Multiple distinct seals at this height are equivocation. Ignore this
        # slot and continue to the next lower unambiguous height.
    return None


def resolve_root(
    roots: Iterable[Event],
    events: Dict[str, Event],
    resolved_user_epoch_height: int,
) -> Optional[Event]:
    """Resolve current-epoch roots highest-first, without tainting room events."""
    roots_by_id = {ev.eid: ev for ev in roots}
    roots_by_slot: Dict[Tuple[int, int], Dict[str, Event]] = {}
    current_epoch: Dict[int, Dict[str, Event]] = {}
    for ev in roots_by_id.values():
        if ev.user_epoch_height is None or ev.generation is None:
            continue
        roots_by_slot.setdefault((ev.user_epoch_height, ev.generation), {})[ev.eid] = ev
        if ev.user_epoch_height == resolved_user_epoch_height:
            current_epoch.setdefault(ev.generation, {})[ev.eid] = ev

    def parent_is_unambiguous(root_id: str, visiting: Set[str]) -> bool:
        root = roots_by_id.get(root_id)
        if root is None or root.user_epoch_height is None or root.generation is None:
            return False
        slot = roots_by_slot.get((root.user_epoch_height, root.generation), {})
        if len(slot) != 1 or root_id in visiting:
            return False
        if root.previous_root is None:
            return root.generation == 1
        parent = roots_by_id.get(root.previous_root)
        if (
            parent is None
            or parent.user_epoch_height is None
            or parent.generation is None
            or not is_ancestor(parent.eid, root, events)
        ):
            return False
        if root.generation == 1:
            relation_ok = parent.user_epoch_height < root.user_epoch_height
        else:
            relation_ok = (
                parent.user_epoch_height == root.user_epoch_height
                and parent.generation == root.generation - 1
            )
        return relation_ok and parent_is_unambiguous(parent.eid, visiting | {root_id})

    # A generation-1 re-anchor may retain the previous root if competing
    # statements at this epoch's first generation conflict.
    first_generation = current_epoch.get(1, {})
    parent_ids = {ev.previous_root for ev in first_generation.values()}
    fallback: Optional[Event] = None
    if len(parent_ids) == 1:
        parent_id = next(iter(parent_ids))
        if parent_id is not None and parent_is_unambiguous(parent_id, set()):
            fallback = roots_by_id[parent_id]

    current = fallback
    for generation in sorted(current_epoch):
        valid: List[Event] = []
        for ev in current_epoch[generation].values():
            if generation == 1:
                if ev.previous_root is None:
                    if fallback is None and parent_is_unambiguous(ev.eid, set()):
                        valid.append(ev)
                elif (
                    fallback is not None
                    and ev.previous_root == fallback.eid
                    and is_ancestor(fallback.eid, ev, events)
                    and parent_is_unambiguous(fallback.eid, set())
                ):
                    valid.append(ev)
                continue
            if (
                current is None
                or current.user_epoch_height != resolved_user_epoch_height
            ):
                continue
            if (
                ev.generation == (current.generation or 0) + 1
                and ev.previous_root == current.eid
                and is_ancestor(current.eid, ev, events)
            ):
                valid.append(ev)
        if len(valid) == 1:
            current = valid[0]
        # A conflict retains `current`, the last unambiguous parent.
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
    m1_clean = Event("$m1clean", ("$seal1",), "S", 1)
    evil = Event("$evil", ("$e0",), "S", 0)
    other = Event("$other", ("$e0",), "T", 0)
    relay1 = Event("$relay1", ("$e0",), "R", 1)
    relay2 = Event("$relay2", ("$relay1",), "R", 2)
    seal2 = Event(
        "$seal2",
        ("$m1clean",),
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
        ("$m1clean", "$b2b", "$otherpost", "$alicemsg"),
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
    seal1_late = Event("$seal1late", ("$e0",), "S", 1, sealed_height=1, seal=True)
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
    root1gen2late = Event(
        "$root1gen2late",
        ("$root1",),
        "U",
        0,
        user_epoch_height=1,
        generation=2,
        previous_root="$root1",
    )
    root3at3 = Event(
        "$root3at3",
        ("$root1",),
        "U",
        0,
        user_epoch_height=3,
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
            m1_clean,
            evil,
            other,
            relay1,
            relay2,
            seal2,
            seal1_late,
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
            root1gen2late,
            root3at3,
        )
    }
    newest = resolve_seal((seal1, seal2), events)
    conflict_a = resolve_seal((seal1, seal2, seal2b), events)
    conflict_b = resolve_seal((seal2b, seal2, seal1), events)
    recovered = resolve_seal(
        (seal1, seal2, seal2b, seal3_clean),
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
            "a higher seal names and descends from a lower seal",
            seal2.previous_seal == seal1.eid and is_ancestor(seal1.eid, seal2, events),
        ),
        (
            "a seal cannot advance at the same height as its predecessor",
            resolve_seal((seal1, seal2, seal2_sameheight), events) is seal2
            and not seal_auth_ok(seal2_sameheight, seal2, events),
        ),
        (
            "the highest unambiguous seal wins",
            newest is not None and newest.eid == "$seal2",
        ),
        (
            "a seal under a lower epoch is rejected",
            not seal_auth_ok(seal_low, None, events),
        ),
        (
            "a same-height conflict retains the previous seal",
            conflict_a is seal1,
        ),
        (
            "same-height siblings preserve their shared honest signed tip",
            conflict_a is seal1 and cutover_allows(m1_clean, conflict_a, events),
        ),
        (
            "a late retired-key seal cannot override a higher seal",
            resolve_seal((seal1, seal2, seal1_late), events) is seal2,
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
            "a higher-key seal wins over a lower-height conflict",
            resolve_seal((seal1, seal2, seal2b, seal3_bad), events) is seal3_bad,
        ),
        (
            "a higher seal may explicitly select one conflicted branch",
            resolve_seal((seal1, seal2, seal2b, seal3_smuggle), events)
            is seal3_smuggle,
        ),
        (
            "a higher seal's ancestry determines which old events survive",
            resolve_seal((seal1, seal2, seal2b, seal3_branch), events) is seal3_branch
            and not cutover_allows(branch2b, seal3_branch, events),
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
            "a higher seal may retain a countersigned user event in its ancestry",
            resolve_seal((seal1, seal2, seal2b, seal3_alice), events) is seal3_alice
            and cutover_allows(alice_msg, seal3_alice, events),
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
            "an initial-root conflict can re-anchor at a higher user epoch",
            resolve_root((root0a, root0b, root1_after_initial_conflict), events, 1)
            is root1_after_initial_conflict,
        ),
        (
            "a root cannot name an ambiguous root as its predecessor",
            resolve_root((root0a, root0b, root1_bad_reanchor), events, 1) is None,
        ),
        (
            "a same-generation root conflict freezes at the previous root",
            resolve_root((root1, root2a, root2b), events, 1) is root1,
        ),
        (
            "a root cannot skip a frozen generation at the same epoch height",
            resolve_root((root1, root2a, root2b, root3skip), events, 1) is root1,
        ),
        (
            "a user-epoch advance re-anchors a frozen root",
            resolve_root((root1, root2a, root2b, root2at2), events, 2) is root2at2,
        ),
        (
            "a late old-epoch root cannot invalidate a higher-epoch re-anchor",
            resolve_root((root1, root1gen2late, root3at3), events, 3) is root3at3,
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
