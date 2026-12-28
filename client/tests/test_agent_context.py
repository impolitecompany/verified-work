import json

import pytest

from vw_client.agent_context import PackedContext, pack_context


def packed(history: list[str], budget: int, revision: str = "4", chars: int = 4000) -> PackedContext:
    return pack_context(
        revision=revision,
        expected_revision="4",
        policy="draft only",
        required_state="release on hold",
        current_request="Can we ship?",
        optional_history=history,
        count_tokens=lambda text: len(text.encode()),
        max_tokens=budget,
        max_chars=chars,
    )


def test_drops_only_optional_turns() -> None:
    base = packed([], 4000)
    latest = ["one", "café"]
    wanted = packed(latest, 4000)
    result = packed(["stale"] * 10000 + latest, wanted.tokens)
    assert result.omitted == 10000
    assert result.prompt == wanted.prompt
    assert json.loads(result.prompt)["recent_turns"] == latest
    assert "release on hold" in result.prompt and "release on hold" not in repr(result)
    assert packed(latest, base.tokens).prompt == base.prompt


def test_do_not_silently_drop_required_context() -> None:
    with pytest.raises(ValueError, match="stale"):
        packed([], 4000, "3")
    with pytest.raises(ValueError, match="required context"):
        packed([], 4000, chars=40)
    with pytest.raises(ValueError, match="required context"):
        packed([], 10)
    with pytest.raises(ValueError, match="missing"):
        pack_context(
            revision="a",
            expected_revision="a",
            policy="draft",
            required_state="",
            current_request="hello",
            optional_history=[],
            count_tokens=len,
            max_tokens=100,
            max_chars=100,
        )
