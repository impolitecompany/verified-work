"""Cross-check against the client's vectors file. Read-only; no client code is imported."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vw_auditor.hashing import answer_hash, canonical, commitment, from_hex, to_hex

CLIENT_VECTORS = Path(__file__).resolve().parents[2] / "client" / "vectors.json"
V01_FIELDS = {"chainId", "evaluator", "jobId", "provider", "answer", "answerHash", "salt", "commitment"}


def as_int(value: object) -> int:
    return value if isinstance(value, int) else int(str(value), 0)


def v01_commitments() -> list[dict[str, object]]:
    if not CLIENT_VECTORS.exists():
        pytest.skip("client/vectors.json does not exist")
    try:
        data = json.loads(CLIENT_VECTORS.read_text())
    except json.JSONDecodeError:
        pytest.skip("client/vectors.json is not valid JSON (possibly mid-write)")
    entries = data.get("commitments") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        pytest.skip("client/vectors.json has no commitments list")
    if not all(isinstance(e, dict) and V01_FIELDS <= e.keys() for e in entries):
        pytest.skip("client/vectors.json commitments are not v0.1 (no chainId/evaluator)")
    return entries


def test_client_commitment_vectors_reproduce() -> None:
    for entry in v01_commitments():
        answer = str(entry["answer"])
        if "canonical" in entry:
            assert canonical(answer).decode() == entry["canonical"]
        assert to_hex(answer_hash(answer)) == str(entry["answerHash"]).lower()
        ours = commitment(
            as_int(entry["chainId"]),
            str(entry["evaluator"]),
            as_int(entry["jobId"]),
            str(entry["provider"]),
            from_hex(str(entry["answerHash"])),
            from_hex(str(entry["salt"])),
        )
        assert to_hex(ours) == str(entry["commitment"]).lower()
