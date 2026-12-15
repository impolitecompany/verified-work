from __future__ import annotations

import io
import json
import urllib.request
from typing import Any

import pytest

from vw_client.provider import OpenAICompatProvider, ScriptedProvider, extract_answer


def test_extract_answer() -> None:
    assert extract_answer("work...\nANSWER: 95095") == "95095"
    assert extract_answer("ANSWER: 1\nmore\nANSWER:  two words \ntrailing") == "two words"
    assert extract_answer("**ANSWER: 6997**") == "6997**"  # canonical() strips the wrapper afterwards
    assert extract_answer("ANSWER:") == ""
    assert extract_answer("ANSWER:\n42") == ""  # the answer must be on the marker's own line
    assert extract_answer("42") == "42"  # SPEC v0.1: no marker means the output is the bare answer
    assert extract_answer("no marker here", require_marker=True) == ""
    assert extract_answer("Final Answer: 7", require_marker=True) == ""  # the marker is case sensitive


def test_scripted_provider() -> None:
    provider = ScriptedProvider({"q1": "a1"}, default="fallback")
    assert provider.solve("q1") == "a1" and provider.solve("q2") == "fallback"
    assert provider.calls == ["q1", "q2"]
    assert ScriptedProvider().solve("anything") == ""


def test_openai_compat_provider_with_mocked_http(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        seen["url"] = request.full_url
        seen["method"] = request.get_method()
        seen["auth"] = request.get_header("Authorization")
        seen["body"] = json.loads(request.data.decode("utf-8"))  # type: ignore[union-attr]
        seen["timeout"] = timeout
        reply = {"choices": [{"message": {"role": "assistant", "content": "thinking\nANSWER: 42 "}}]}
        return io.BytesIO(json.dumps(reply).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = OpenAICompatProvider(
        "https://llm.invalid/v1/", "some-model", "test-key", system_prompt="End with ANSWER: <x>", timeout=5
    )
    assert provider.solve("6 * 7?") == "42"
    assert seen["url"] == "https://llm.invalid/v1/chat/completions" and seen["method"] == "POST"
    assert seen["auth"] == "Bearer test-key" and seen["timeout"] == 5
    assert seen["body"] == {
        "model": "some-model",
        "messages": [
            {"role": "system", "content": "End with ANSWER: <x>"},
            {"role": "user", "content": "6 * 7?"},
        ],
    }
    raw = OpenAICompatProvider("https://llm.invalid/v1", "some-model", "test-key", answer_marker=None)
    assert raw.solve("6 * 7?") == "thinking\nANSWER: 42 "
    other = OpenAICompatProvider("https://llm.invalid/v1", "some-model", "test-key", answer_marker="RESULT:")
    assert other.solve("6 * 7?") == "thinking\nANSWER: 42 "  # marker absent: bare answer
    strict = OpenAICompatProvider(
        "https://llm.invalid/v1", "some-model", "test-key", answer_marker="RESULT:", require_marker=True
    )
    assert strict.solve("6 * 7?") == ""


def test_openai_compat_provider_rejects_non_http_urls() -> None:
    with pytest.raises(ValueError):
        OpenAICompatProvider("file:///etc/passwd", "m", "k")
