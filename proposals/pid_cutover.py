#!/usr/bin/env python3
"""Prototype of the causal cutover rule in Open Problem 2.

This is not room-version N authorization. It models only the graph predicates
the proposal would need:

  - a self-signed epoch advance at height h seals the height it leaves;
  - an event signed by that signer at height < h contributes only if it is an
    ancestor of the seal;
  - a relayed advance does not seal;
  - a self-signed seal-only event at the already reached height is allowed;
  - a master-signed generation bump rejects certificates below it.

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
        epoch_height: int,
        seal: bool = False,
    ) -> None:
        self.eid = eid
        self.prev = prev
        self.signer = signer
        self.signer_height = signer_height
        self.epoch_height = epoch_height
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


def latest_seal(signer: str, events: Iterable[Event]) -> Optional[Event]:
    seals = [ev for ev in events if ev.signer == signer and ev.seal]
    if not seals:
        return None
    return max(seals, key=lambda ev: ev.epoch_height)


def cutover_allows(ev: Event, seal: Optional[Event], events: Dict[str, Event]) -> bool:
    """Whether `ev` may contribute once `seal` is accepted in the room."""
    if seal is None:
        return True
    if ev.signer != seal.signer:
        return True
    if ev.signer_height >= seal.epoch_height:
        return True
    return is_ancestor(ev.eid, seal, events)


def height_allows(current_height: int, ev: Event) -> bool:
    """A normal advance raises the height; a seal-only event may repeat it."""
    if ev.epoch_height == current_height + 1:
        return True
    return ev.epoch_height == current_height and ev.seal


def cert_allows(
    cert_generation: int,
    cert_ssk: str,
    epoch_generation: int,
    epoch_ssk: str,
) -> bool:
    """A certificate is valid only at the epoch that committed its key."""
    return cert_generation == epoch_generation and cert_ssk == epoch_ssk


def generation_bump(previous: int, new: int) -> bool:
    return new == previous + 1


def run() -> int:
    e0 = Event("$e0", (), "S", 0, 0)
    m0 = Event("$m0", ("$e0",), "S", 0, 0)
    seal = Event("$seal", ("$m0",), "S", 1, 1, seal=True)
    evil = Event("$evil", ("$e0",), "S", 0, 0)
    other = Event("$other", ("$e0",), "T", 0, 0)
    relay = Event("$relay", ("$e0",), "R", 0, 1)
    self_seal = Event("$selfseal", ("$relay", "$m0"), "S", 1, 1, seal=True)
    same_height = Event("$same", ("$m0",), "S", 1, 1)
    events = {ev.eid: ev for ev in (e0, m0, seal, evil, other, relay, self_seal)}

    checks = [
        (
            "sealed rotation rejects an old-height sibling",
            not cutover_allows(evil, seal, events),
        ),
        (
            "honest old-height ancestor survives",
            cutover_allows(m0, seal, events),
        ),
        (
            "other signers are not filtered by this seal",
            cutover_allows(other, seal, events),
        ),
        (
            "a relayed advance does not seal",
            cutover_allows(evil, relay, events),
        ),
        (
            "a self-seal at the relayed height is allowed",
            height_allows(1, self_seal),
        ),
        (
            "a same-height event without a seal is not an advance",
            not height_allows(1, same_height),
        ),
        (
            "the seal rejects the same old-height sibling after a relay",
            not cutover_allows(evil, self_seal, events),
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
