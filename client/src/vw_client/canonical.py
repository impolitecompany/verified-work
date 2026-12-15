"""Canonical answers and hashes, SPEC section 1. Every component must agree byte for byte."""

from __future__ import annotations

import re
import unicodedata

from Crypto.Hash import keccak as _keccak

_WHITESPACE = re.compile(r"\s+")
UINT256_MAX = 2**256 - 1
WRAPPERS = "*_`\"' "


def keccak256(data: bytes) -> bytes:
    """Ethereum keccak256 (not NIST SHA3-256, which pads differently)."""
    return bytes(_keccak.new(digest_bits=256, data=data).digest())


def canonical(answer: str) -> bytes:
    """SPEC v0.1: NFC; every whitespace run becomes one ASCII space; then the wrapper characters
    * _ ` " ' and space are removed from both ends until neither end has one. UTF-8.

    Case is preserved and nothing inside the answer changes. Whitespace is str.isspace(), which is
    what `\\s` means for a Python str pattern.
    """
    text = unicodedata.normalize("NFC", answer)
    return _WHITESPACE.sub(" ", text).strip(WRAPPERS).encode("utf-8")


def answer_hash(answer: str) -> bytes:
    return keccak256(canonical(answer))


def to_address(value: bytes | str) -> bytes:
    """Accept 20 raw bytes or a 0x-prefixed hex string (any case) and return 20 bytes."""
    raw = bytes.fromhex(value.removeprefix("0x")) if isinstance(value, str) else bytes(value)
    if len(raw) != 20:
        raise ValueError(f"address must be 20 bytes, got {len(raw)}")
    return raw


def _bytes32(name: str, value: bytes) -> bytes:
    if len(value) != 32:
        raise ValueError(f"{name} must be 32 bytes, got {len(value)}")
    return bytes(value)


def _uint256(name: str, value: int) -> bytes:
    if not 0 <= value <= UINT256_MAX:
        raise ValueError(f"{name} out of uint256 range")
    return value.to_bytes(32, "big")


def commitment_preimage(
    chain_id: int,
    evaluator: bytes | str,
    job_id: int,
    provider_address: bytes | str,
    answer_hash: bytes,
    salt: bytes,
) -> bytes:
    """abi.encodePacked(uint256 chainId, address evaluator, uint256 jobId, address provider,
    bytes32 answerHash, bytes32 salt): 32 + 20 + 32 + 20 + 32 + 32 = 168 bytes."""
    return (
        _uint256("chain_id", chain_id)
        + to_address(evaluator)
        + _uint256("job_id", job_id)
        + to_address(provider_address)
        + _bytes32("answer_hash", answer_hash)
        + _bytes32("salt", salt)
    )


def commitment(
    chain_id: int,
    evaluator: bytes | str,
    job_id: int,
    provider_address: bytes | str,
    answer_hash: bytes,
    salt: bytes,
) -> bytes:
    return keccak256(commitment_preimage(chain_id, evaluator, job_id, provider_address, answer_hash, salt))


def task_class_id(name: str) -> bytes:
    """Client convention (not in SPEC): a task class bytes32 is keccak256 of its UTF-8 name."""
    return keccak256(name.encode("utf-8"))
