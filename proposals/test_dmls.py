#!/usr/bin/env python3
"""Conformance checks and vector generation for the DMLS reference models.

Run from any directory with ``python3 proposals/test_dmls.py``. The official
MLS tree-math fixture is vendored beside this file as
``dmls_tree_math_vectors.json``. The generated ``dmls_vectors.json`` contains
the corresponding paths plus DMLS merge-state examples for Rust consumers.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from dmls_merge import (
    Branch,
    DmlsMergeState,
    ExternalJoinStatus,
    ExtremityId,
    IdentityMismatch,
    LeafRecord,
    MemberId,
    MissingBaseState,
    PrincipalDevice,
    external_join_status,
    plan_merge,
    select_base,
    validate_update_other,
)
from dmls_tree import InvalidTree, LeafNode, ParentNode, RatchetTree, Rfc9420Tree

HERE = Path(__file__).resolve().parent
OFFICIAL_TREE_MATH = HERE / "dmls_tree_math_vectors.json"
OUTPUT_VECTORS = HERE / "dmls_vectors.json"


def _lbbt_level(node_index: int) -> int:
    """Return trailing-one count used by draft-11 LBBT tree math."""
    return (~node_index & (node_index + 1)).bit_length() - 1


def _lbbt_root(leaf_count: int) -> int:
    width = 2 * leaf_count - 1
    return (1 << (width.bit_length() - 1)) - 1


def _lbbt_left(node_index: int) -> int:
    level = _lbbt_level(node_index)
    assert level > 0
    return node_index ^ (1 << (level - 1))


def _lbbt_right(node_index: int, leaf_count: int) -> int:
    level = _lbbt_level(node_index)
    assert level > 0
    right = node_index ^ (3 << (level - 1))
    while right >= 2 * leaf_count - 1:
        right = _lbbt_left(right)
    return right


def _mock_principal_of(leaf: LeafNode) -> PrincipalDevice:
    """Decode test-only ``principal:device`` identities."""
    user, device = leaf.identity.decode("utf-8").split(":", maxsplit=1)
    return PrincipalDevice(
        principal=user.encode("utf-8"),
        device_id=device,
        user_epoch_height=1,
        device_root_generation=1,
    )


def _make_branch(
    epoch: int,
    digest_byte: int,
    members: Dict[MemberId, LeafRecord],
    **kwargs,
) -> Branch:
    return Branch(
        extremity=ExtremityId(epoch, bytes([digest_byte]) * 32),
        parent_transcript_hash=b"p" * 32,
        members=members,
        **kwargs,
    )


def test_official_tree_math() -> List[dict]:
    """Check RFC-sized complete trees against the official tree-math vectors."""
    vectors = json.loads(OFFICIAL_TREE_MATH.read_text(encoding="utf-8"))
    generated: List[dict] = []
    for vector in vectors:
        leaf_count = vector["n_leaves"]
        tree = Rfc9420Tree(leaf_count)
        assert tree.leaf_count == leaf_count
        assert len(tree.nodes) == vector["n_nodes"]
        assert tree.root == vector["root"]

        for node_index in range(len(tree.nodes)):
            if vector["left"][node_index] is None:
                assert node_index % 2 == 0
            else:
                assert tree.children(node_index) == (
                    vector["left"][node_index],
                    vector["right"][node_index],
                )
            assert tree.parent(node_index) == vector["parent"][node_index]
            parent_index = tree.parent(node_index)
            sibling = None
            if parent_index is not None:
                left_child, right_child = tree.children(parent_index)
                sibling = right_child if node_index == left_child else left_child
            assert sibling == vector["sibling"][node_index]

        paths = []
        for leaf_index in range(leaf_count):
            direct_path = tree.direct_path(leaf_index)
            copath = tree.copath(leaf_index)
            expected_path: List[int] = []
            current = 2 * leaf_index
            parent_index = vector["parent"][current]
            while parent_index is not None:
                expected_path.append(parent_index)
                current = parent_index
                parent_index = vector["parent"][current]
            expected_copath = (
                []
                if leaf_count == 1
                else [
                    vector["sibling"][node]
                    for node in [2 * leaf_index] + expected_path[:-1]
                ]
            )
            assert direct_path == expected_path
            assert copath == expected_copath
            paths.append(
                {"leaf": leaf_index, "direct_path": direct_path, "copath": copath}
            )

        generated.append(
            {
                "leaf_capacity": leaf_count,
                "node_count": len(tree.nodes),
                "root": tree.root,
                "paths": paths,
            }
        )
    return generated


def test_draft11_tree_math() -> List[dict]:
    """Check exact-size draft-11 LBBT math separately from RFC capacities."""
    generated = []
    for leaf_count in range(1, 129):
        tree = RatchetTree(leaf_count)
        assert tree.root == _lbbt_root(leaf_count)
        parents: Dict[int, Optional[int]] = {
            index: None for index in range(2 * leaf_count - 1)
        }
        siblings: Dict[int, Optional[int]] = {
            index: None for index in range(2 * leaf_count - 1)
        }
        for node_index in range(1, 2 * leaf_count - 1, 2):
            left = _lbbt_left(node_index)
            right = _lbbt_right(node_index, leaf_count)
            assert tree.children(node_index) == (left, right)
            parents[left] = node_index
            parents[right] = node_index
            siblings[left] = right
            siblings[right] = left
        for node_index in range(2 * leaf_count - 1):
            assert tree.parent(node_index) == parents[node_index]
        for leaf_index in range(leaf_count):
            expected_path: List[int] = []
            current = 2 * leaf_index
            while parents[current] is not None:
                parent = parents[current]
                assert parent is not None
                current = parent
                expected_path.append(parent)
            expected_copath = (
                []
                if leaf_count == 1
                else [siblings[node] for node in [2 * leaf_index] + expected_path[:-1]]
            )
            assert tree.direct_path(leaf_index) == expected_path
            assert tree.copath(leaf_index) == expected_copath
        generated.append(
            {
                "leaf_count": leaf_count,
                "root": tree.root,
                "node_count": len(tree.nodes),
            }
        )
    return generated


def test_member_counts_use_padded_capacity() -> List[dict]:
    """Check all requested member counts through 512 against RFC capacity rules."""
    generated = []
    for member_count in range(1, 513):
        tree = Rfc9420Tree(member_count)
        depth = tree.capacity.bit_length() - 1
        assert tree.leaf_count == tree.capacity
        assert all(tree.leaf_depth(i) == depth for i in range(tree.capacity))
        assert tree.blank_leaf_indices() == list(range(member_count, tree.capacity))
        generated.append(
            {
                "member_count": member_count,
                "leaf_capacity": tree.capacity,
                "structural_depth": depth,
                "blank_leaf_indices": tree.blank_leaf_indices(),
            }
        )
    return generated


def test_draft11_depth_distribution() -> dict:
    """Keep historical positional-depth claims separate from RFC tree math."""
    expected: Dict[int, Tuple[int, int, int, float, List[int]]] = {
        2: (1, 1, 1, 1.0, [0, 1]),
        3: (2, 1, 2, 5 / 3, [2]),
        4: (2, 2, 2, 2.0, [0, 1, 2, 3]),
        5: (3, 1, 3, 2.6, [4]),
        6: (3, 2, 3, 8 / 3, [4, 5]),
        9: (4, 1, 4, 11 / 3, [8]),
        16: (4, 4, 4, 4.0, list(range(16))),
    }
    results = {}
    for leaf_count, (height, low, high, mean, shallow) in expected.items():
        tree = RatchetTree(leaf_count)
        depths = [tree.leaf_depth(i) for i in range(leaf_count)]
        assert math.ceil(math.log2(leaf_count)) == height
        assert (min(depths), max(depths)) == (low, high)
        assert math.isclose(sum(depths) / leaf_count, mean, rel_tol=1e-9)
        assert [i for i, value in enumerate(depths) if value == low] == shallow
        results[str(leaf_count)] = depths

    for exponent in range(1, 10):
        leaf_count = (1 << exponent) + 1
        tree = RatchetTree(leaf_count)
        depths = [tree.leaf_depth(i) for i in range(leaf_count)]
        assert depths[-1] == 1
        assert all(value == exponent + 1 for value in depths[:-1])
    return results


def test_resolution_and_wire_cost() -> dict:
    """Check exclusion semantics and the effect of blanking a direct path."""
    tree = RatchetTree(4)
    for leaf_index in range(4):
        tree.set_leaf(
            leaf_index,
            LeafNode(f"u{leaf_index}".encode(), f"k{leaf_index}".encode()),
        )
    tree.set_parent(1, ParentNode(b"p1", unmerged_leaves=(1,)))
    assert tree.resolution(1) == [1, 2]
    assert tree.resolution(1, excluded_leaves={1}) == [1]

    try:
        tree.set_leaf(0, ParentNode(b"wrong type"))  # type: ignore[arg-type]
    except InvalidTree:
        pass
    else:
        raise AssertionError("set_leaf accepted a ParentNode")

    sparse = RatchetTree(9)
    for leaf_index in range(9):
        sparse.set_leaf(
            leaf_index,
            LeafNode(f"u{leaf_index}".encode(), f"k{leaf_index}".encode()),
        )
    for node_index in range(1, len(sparse.nodes), 2):
        sparse.set_parent(node_index, ParentNode(f"p{node_index}".encode()))
    clean_left = sparse.wire_cost(0)
    clean_right = sparse.wire_cost(8)
    assert clean_left == 4
    assert clean_right == 1

    # Updating leaf 0 blanks its full direct path. The right-edge leaf's
    # copath resolution expands through the now-blank left-subtree root.
    for node_index in sparse.direct_path(0):
        sparse.set_parent(node_index, None)
    blanked_right = sparse.wire_cost(8)
    assert blanked_right == 4
    assert sparse.filtered_direct_path(0) == [1, 3, 7, 15]
    return {
        "clean_cost_left": clean_left,
        "clean_cost_right": clean_right,
        "blanked_cost_right": blanked_right,
    }


def test_merge_invariants() -> dict:
    """Check stale generations, equivocation retention, and join outcomes."""
    group_id = b"test-dmls-group"
    alice_old = LeafNode(b"alice:D1", b"a1", generation=1, group_id=group_id)
    alice_new = LeafNode(b"alice:D1", b"a2", generation=2, group_id=group_id)
    bob_old = LeafNode(b"bob:D1", b"b1", generation=1, group_id=group_id)
    bob_new = LeafNode(b"bob:D1", b"b2", generation=2, group_id=group_id)
    bob_newest = LeafNode(b"bob:D1", b"b3", generation=3, group_id=group_id)
    carol_join = LeafNode(
        b"carol:D1", b"c1", source="commit", generation=1, group_id=group_id
    )

    alice_id = _mock_principal_of(alice_old).member_id
    bob_id = _mock_principal_of(bob_old).member_id
    carol_id = _mock_principal_of(carol_join).member_id

    ext_base = ExtremityId(2, b"\x01" * 32)
    ext_stale = ExtremityId(2, b"\x02" * 32)
    ext_newer = ExtremityId(2, b"\x03" * 32)
    base = _make_branch(
        2,
        1,
        {
            alice_id: LeafRecord(alice_new),
            bob_id: LeafRecord(bob_old),
        },
    )
    stale = _make_branch(
        2,
        2,
        {
            alice_id: LeafRecord(alice_old),
            bob_id: LeafRecord(bob_new),
        },
    )
    newer = _make_branch(
        2,
        3,
        {
            alice_id: LeafRecord(alice_new),
            bob_id: LeafRecord(bob_newest),
        },
    )
    # Keep keys explicit so fixture construction errors are caught.
    assert base.extremity == ext_base
    assert stale.extremity == ext_stale
    assert newer.extremity == ext_newer

    state = DmlsMergeState()
    for branch in (base, stale, newer):
        state.observe_branch(branch)
    assert len(state.extremities) == 3  # same epoch does not collapse commits

    plan = plan_merge(
        [ext_newer, ext_stale, ext_base],
        state.held,
        group_id,
        _mock_principal_of,
    )
    reverse_plan = plan_merge(
        [ext_base, ext_stale, ext_newer],
        state.held,
        group_id,
        _mock_principal_of,
    )
    assert plan == reverse_plan
    assert plan.base == ext_base
    assert plan.members[bob_id].leaf == bob_newest
    assert plan.update_other == ((bob_id, bob_newest),)

    # A requested but unheld extremity defers instead of selecting a partial base.
    missing = ExtremityId(3, b"\x04" * 32)
    try:
        select_base([ext_base, missing], state.held)
    except MissingBaseState as error:
        assert error.commit_id == missing.commit_id
    else:
        raise AssertionError("select_base did not defer for missing local state")

    try:
        validate_update_other(
            alice_old,
            bob_new,
            group_id,
            _mock_principal_of,
        )
    except IdentityMismatch:
        pass
    else:
        raise AssertionError("UpdateOther accepted a different device identity")

    # The losing external-commit LeafNode is reported as orphaned, never added.
    ext_join = ExtremityId(3, b"\x05" * 32)
    joined_branch = _make_branch(
        3,
        5,
        {
            alice_id: LeafRecord(alice_new),
            bob_id: LeafRecord(bob_newest),
            carol_id: LeafRecord(carol_join, "external_commit"),
        },
        external_joiners=frozenset({carol_id}),
    )
    ext_other_join = ExtremityId(3, b"\x04" * 32)
    other_join_branch = _make_branch(
        3,
        4,
        {alice_id: LeafRecord(alice_new), bob_id: LeafRecord(bob_newest)},
    )
    merge_plan = plan_merge(
        [ext_other_join, ext_join],
        {ext_other_join: other_join_branch, ext_join: joined_branch},
        group_id,
        _mock_principal_of,
    )
    assert merge_plan.adds == ()
    assert merge_plan.orphaned_external_joiners == (carol_id,)
    assert carol_id not in merge_plan.members

    # An unrelated merge leaves the join branch live and therefore pending.
    join_state = DmlsMergeState()
    join_state.observe_branch(joined_branch)
    unrelated = _make_branch(
        3,
        6,
        {alice_id: LeafRecord(alice_new)},
    )
    join_state.observe_branch(unrelated)
    assert external_join_status(carol_id, ext_join, join_state) == (
        ExternalJoinStatus.PENDING
    )

    unrelated_merge = _make_branch(4, 7, {alice_id: LeafRecord(alice_new)})
    join_state.observe_merge(unrelated_merge, [unrelated.extremity])
    assert external_join_status(carol_id, ext_join, join_state) == (
        ExternalJoinStatus.PENDING
    )

    orphan_merge = _make_branch(5, 8, {alice_id: LeafRecord(alice_new)})
    join_state.observe_merge(orphan_merge, [ext_join, unrelated_merge.extremity])
    assert external_join_status(carol_id, ext_join, join_state) == (
        ExternalJoinStatus.ORPHANED
    )

    return {
        "equivocated_extremities": len(state.extremities),
        "selected_base": plan.base.commit_id.hex(),
        "bob_final_generation": plan.members[bob_id].leaf.generation,
        "losing_external_joiner": "orphaned_without_add",
        "unrelated_merge_status": ExternalJoinStatus.PENDING.value,
        "consuming_merge_status": ExternalJoinStatus.ORPHANED.value,
    }


def write_vectors(vectors: dict) -> None:
    OUTPUT_VECTORS.write_text(
        json.dumps(vectors, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main() -> None:
    result = {
        "version": 1,
        "tree_math_source": "mlswg/mls-implementations tree-math vectors",
        "official_tree_math": test_official_tree_math(),
        "draft11_tree_math": test_draft11_tree_math(),
        "rfc_member_counts": test_member_counts_use_padded_capacity(),
        "draft11_depths": test_draft11_depth_distribution(),
        "resolution_cost": test_resolution_and_wire_cost(),
        "merge_invariants": test_merge_invariants(),
    }
    write_vectors(result)
    print(f"DMLS checks passed; wrote {OUTPUT_VECTORS.name}")


if __name__ == "__main__":
    main()
