from __future__ import annotations

import json

import pytest

from vw_auditor.hashing import from_hex
from vw_auditor.receipts import verify
from vw_auditor.vectors import VECTORS_PATH, build, cross_check, find_cast


def saved() -> dict[str, object]:
    return json.loads(VECTORS_PATH.read_text())


def test_saved_vectors_match_this_package() -> None:
    on_disk = saved()
    on_disk.pop("verifiedWith")
    assert on_disk == build()


def test_saved_proofs_verify_against_saved_root() -> None:
    data = saved()
    tree_root = from_hex(data["root"])
    for entry in data["receipts"]:
        assert verify(tree_root, from_hex(entry["leaf"]), [from_hex(p) for p in entry["proof"]])


def test_vectors_match_cast() -> None:
    cast = find_cast()
    if cast is None:
        pytest.skip("Foundry cast is not installed")
    assert cross_check(saved(), cast) == []
