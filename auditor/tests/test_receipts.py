from __future__ import annotations

import dataclasses

import pytest

from vw_auditor.hashing import keccak256
from vw_auditor.receipts import encode, hash_pair, leaf, proof, root, verify

from .conftest import make_receipts


def test_encode_is_seven_padded_words() -> None:
    r = make_receipts(1)[0]
    data = encode(r)
    assert len(data) == 7 * 32
    assert int.from_bytes(data[:32], "big") == r.job_id
    assert data[64:76] == bytes(12) and data[76:96] == bytes.fromhex(r.caller[2:])
    assert data[-32:] == (1).to_bytes(32, "big")
    assert leaf(r) == keccak256(data)


def test_leaf_changes_with_every_field() -> None:
    r = make_receipts(1)[0]
    variants = [
        dataclasses.replace(r, job_id=99),
        dataclasses.replace(r, task_class=keccak256(b"other")),
        dataclasses.replace(r, caller=r.provider),
        dataclasses.replace(r, provider=r.caller),
        dataclasses.replace(r, answer_hash=keccak256(b"other")),
        dataclasses.replace(r, price=r.price + 1),
        dataclasses.replace(r, paid=False),
    ]
    assert len({leaf(v) for v in variants} | {leaf(r)}) == 8


def test_address_case_does_not_change_leaf() -> None:
    r = make_receipts(1)[0]
    mixed = dataclasses.replace(r, provider="0x" + "aB" * 20)
    assert leaf(mixed) == leaf(dataclasses.replace(r, provider="0x" + "ab" * 20))


def test_hash_pair_is_order_independent() -> None:
    a, b = keccak256(b"a"), keccak256(b"b")
    assert hash_pair(a, b) == hash_pair(b, a) == keccak256(min(a, b) + max(a, b))


def test_small_tree_shapes() -> None:
    a, b, c = (keccak256(x) for x in (b"a", b"b", b"c"))
    assert root([a]) == a
    assert root([a, b]) == hash_pair(a, b)
    assert root([a, b, c]) == hash_pair(hash_pair(a, b), c)  # odd node promoted unchanged
    assert proof([a, b, c], 2) == [hash_pair(a, b)]


@pytest.mark.parametrize("size", range(1, 18))
def test_proofs_verify_for_every_index(size: int) -> None:
    leaves = [leaf(r) for r in make_receipts(size)]
    tree_root = root(leaves)
    for index in range(size):
        path = proof(leaves, index)
        assert verify(tree_root, leaves[index], path)
        tampered = leaf(dataclasses.replace(make_receipts(size)[index], price=7))
        assert not verify(tree_root, tampered, path)


def test_proof_for_wrong_index_fails() -> None:
    leaves = [leaf(r) for r in make_receipts(8)]
    assert not verify(root(leaves), leaves[0], proof(leaves, 3))


def test_empty_tree_and_bad_index_raise() -> None:
    with pytest.raises(ValueError):
        root([])
    with pytest.raises(IndexError):
        proof([keccak256(b"a")], 1)
