"""Providers: anything that turns a task prompt into an answer string."""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

ANSWER_MARKER = "ANSWER:"


@dataclass(frozen=True)
class ProviderAnswer:
    """An answer together with what producing it cost. A provider may return this instead of a bare string."""

    text: str
    cost_nano: int = 0  # real cost of the call in nano-dollars (1 USD = 1_000_000_000); 0 when unknown


class Provider(Protocol):
    def solve(self, task_prompt: str) -> str | ProviderAnswer: ...


def extract_answer(text: str, marker: str = ANSWER_MARKER, require_marker: bool = False) -> str:
    """SPEC v0.1 answer format, applied by provider adapters before canonicalising.

    If `text` contains `marker`, return the rest of that line after the last marker. Otherwise the
    output is taken to be the bare answer and returned unchanged, unless `require_marker` is set,
    in which case it is "" (no answer): use that when the model was told to end with the marker,
    so a truncated chain of thought is not mistaken for an answer.
    """
    index = text.rfind(marker)
    if index < 0:
        return "" if require_marker else text
    lines = text[index + len(marker) :].splitlines()
    return lines[0].strip() if lines else ""


class ScriptedProvider:
    """Canned answers keyed by task prompt, for tests and replays."""

    def __init__(self, answers: Mapping[str, str] | None = None, default: str = "") -> None:
        self.answers = dict(answers or {})
        self.default = default
        self.calls: list[str] = []

    def solve(self, task_prompt: str) -> str:
        self.calls.append(task_prompt)
        return self.answers.get(task_prompt, self.default)


class OpenAICompatProvider:
    """Calls an OpenAI-compatible `/chat/completions` endpoint with stdlib urllib.

    The API key is passed in by the caller; this class never reads the environment or any file.
    The reply goes through `extract_answer(reply, answer_marker, require_marker)`; with
    `answer_marker=None` the whole reply is used. An empty result is a missing answer to run_job.
    """

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        *,
        system_prompt: str | None = None,
        answer_marker: str | None = ANSWER_MARKER,
        require_marker: bool = False,
        timeout: float = 60.0,
    ) -> None:
        if not base_url.startswith(("https://", "http://")):
            raise ValueError("base_url must be an http(s) URL")
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self._api_key = api_key
        self.system_prompt = system_prompt
        self.answer_marker = answer_marker
        self.require_marker = require_marker
        self.timeout = timeout

    def solve(self, task_prompt: str) -> str:
        messages: list[dict[str, str]] = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.append({"role": "user", "content": task_prompt})
        request = urllib.request.Request(
            self.url,
            data=json.dumps({"model": self.model, "messages": messages}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self._api_key}"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
        content = body["choices"][0]["message"]["content"] or ""
        if self.answer_marker is None:
            return str(content)
        return extract_answer(str(content), self.answer_marker, self.require_marker)
