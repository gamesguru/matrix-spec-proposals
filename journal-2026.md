# Journal / Ideas [2026]

## Tue 01 Dec 2026

- MSC00DD: draft lineage-scoped room upgrades (frozen predecessor state carryover, epoch dominance, re-anchor inclusion
  proofs). 00DC: separate MSC1501 upgrade behaviour from future wire-level event reuse, and note overlay metadata
  accounting.
- MSC00DD prototype: add an epoch-dominance harness for the State Res v2 `-1` mainline floor, native-over-inherited
  conflict ordering, and transitive cross-epoch auth-event validity.
- MSC00DD working codename: **Operation Cradle** (lineage continuity). Its adversarial State Res and proof suite is the
  **Crucible vectors**.

---

## Wed 28 Oct 2026

- MSC00FC: Evaluation of non-linear skip pointers vs linear verification. Retained strictly linear `verify_slice`
  (Appendix D) after confirming single-pointer $s(h) = h \mathbin{\&} (-h)$ ladders are $\Theta(\log^2 t)$ and
  pre-committed skip keys break forward-secure key erasure, equivocation checking, and endpoint security.

---

## Tue 27 Oct 2026

TODO [draft]: `roomId` extensions: domain or abbreviation PREFIX tags and mandatory, cryptographic room version suffixes

---

## Mon 26 Oct 2026

- Mergeable rooms and room-upgrade lifecycle (incorporated into MSC00DC)

---

## Sat 24 Oct 2026

Two ideas:

- Server identities as Merkle roots
- Sovereign member keys
