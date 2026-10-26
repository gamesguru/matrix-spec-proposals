#!/usr/bin/env python3
"""Prototype of the causal cutover predicates in Open Problem 2.

This is not room-version N authorization. It models only the graph predicates
the proposal would need with a separate m.room.server_seal state event:

  - only the server may send a seal, signed under an epoch at least as high;
  - each seal descends from the previous seal;
  - an event signed by that server below the seal's sealed_height contributes
    only if it is in the seal's causal past;
  - a relay advancement neither seals nor erases an existing seal;
  - Pass 0 resolves seals by the highest unambiguous sealed_height;
  - a separate device root's generation bump invalidates old certificates.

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
    ) -> None:
        self.eid = eid
        self.prev = prev
        self.signer = signer
        self.signer_height = signer_height
        self.sealed_height = sealed_height
        self.seal = seal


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


def seal_auth_ok(seal: Event) -> bool:
    """A seal must be signed under an epoch at least as high as it seals."""
    return (
        seal.seal
        and seal.sealed_height is not None
        and seal.signer_height >= seal.sealed_height
    )


def resolve_seal(seals: Iterable[Event]) -> Optional[Event]:
    """Highest unambiguous seal; a tie at that height falls back one level."""
    by_height: Dict[int, List[Event]] = {}
    for ev in seals:
        if ev.seal and ev.sealed_height is not None:
            by_height.setdefault(ev.sealed_height, []).append(ev)
    for height in sorted(by_height, reverse=True):
        candidates = by_height[height]
        if len(candidates) == 1:
            return candidates[0]
    return None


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
    seal1 = Event("$seal1", ("$m0",), "S", 1, sealed_height=1, seal=True)
    evil = Event("$evil", ("$e0",), "S", 0)
    other = Event("$other", ("$e0",), "T", 0)
    relay1 = Event("$relay1", ("$e0",), "R", 1)
    relay2 = Event("$relay2", ("$relay1",), "R", 2)
    seal2 = Event("$seal2", ("$seal1",), "S", 2, sealed_height=2, seal=True)
    seal2b = Event("$seal2b", ("$seal1",), "S", 2, sealed_height=2, seal=True)
    seal_low = Event("$seallow", ("$m0",), "S", 0, sealed_height=1, seal=True)
    events = {
        ev.eid: ev for ev in (e0, m0, seal1, evil, other, relay1, relay2, seal2, seal2b)
    }
    newest = resolve_seal((seal1, seal2))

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
            newest is not None
            and newest.eid == "$seal2"
            and not cutover_allows(evil, newest, events),
        ),
        (
            "a new seal descends from the previous seal",
            is_ancestor(seal1.eid, seal2, events),
        ),
        (
            "the highest unambiguous seal wins",
            newest is not None and newest.eid == "$seal2",
        ),
        (
            "a seal under a lower epoch is rejected",
            not seal_auth_ok(seal_low),
        ),
        (
            "a same-height conflict retains the previous seal",
            resolve_seal((seal1, seal2, seal2b)) is seal1,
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
