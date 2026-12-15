"""Batched-lane receipts and the Merkle tree over them, SPEC section 3.

Tree rules (OpenZeppelin MerkleProof compatible):
- leaves stay in batch order (they are NOT sorted);
- parent = keccak256(min(a, b) ++ max(a, b)), comparing the 32-byte values as big-endian numbers;
- a level with an odd number of nodes promotes its last node unchanged to the next level.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .hashing import address_bytes, bytes32, keccak256, uint256_bytes


@dataclass(frozen=True)
class Receipt:
    job_id: int
    task_class: bytes  # bytes32
    caller: str  # 0x address
    provider: str  # 0x address
    answer_hash: bytes  # bytes32
    price: int  # 6-decimal token units
    paid: bool


def encode(receipt: Receipt) -> bytes:
    """abi.encode of the seven static fields in SPEC order: 7 words, 224 bytes."""
    return b"".join(
        (
            uint256_bytes(receipt.job_id),
            bytes32(receipt.task_class),
            address_bytes(receipt.caller).rjust(32, b"\x00"),
            address_bytes(receipt.provider).rjust(32, b"\x00"),
            bytes32(receipt.answer_hash),
            uint256_bytes(receipt.price),
            uint256_bytes(1 if receipt.paid else 0),
        )
    )


def leaf(receipt: Receipt) -> bytes:
    return keccak256(encode(receipt))


def hash_pair(a: bytes, b: bytes) -> bytes:
    return keccak256(a + b if a <= b else b + a)


def _next_level(level: Sequence[bytes]) -> list[bytes]:
    parents = [hash_pair(level[i], level[i + 1]) for i in range(0, len(level) - 1, 2)]
    if len(level) % 2 == 1:
        parents.append(level[-1])
    return parents


def root(leaves: Sequence[bytes]) -> bytes:
    if not leaves:
        raise ValueError("cannot build a Merkle tree with no leaves")
    level = list(leaves)
    while len(level) > 1:
        level = _next_level(level)
    return level[0]


def proof(leaves: Sequence[bytes], index: int) -> list[bytes]:
    """Sibling hashes from leaf level upward. A promoted node contributes no sibling."""
    if not 0 <= index < len(leaves):
        raise IndexError(f"leaf index {index} out of range for {len(leaves)} leaves")
    level = list(leaves)
    siblings: list[bytes] = []
    while len(level) > 1:
        sibling = index ^ 1
        if sibling < len(level):
            siblings.append(level[sibling])
        level = _next_level(level)
        index //= 2
    return siblings


def verify(root_: bytes, leaf_: bytes, proof_: Sequence[bytes]) -> bool:
    """Same computation as OpenZeppelin MerkleProof.verify."""
    computed = leaf_
    for sibling in proof_:
        computed = hash_pair(computed, sibling)
    return computed == root_
