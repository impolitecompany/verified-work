"""Chat turns: one reply of a model to a conversation, tool calls included.

A chat turn is not a job. One provider produces it, nobody else answers, and no answer is compared: it is
outside the settlement contract, which pays only for an answer that matches another. A relayer asks a
provider it trusts for the turn (`POST /v1/chat`, see `provider_protocol.py`) and is told what the turn
costs. Whether and how the provider is paid for it is between the two of them.

The request and the reply have the shape of an OpenAI chat completion, because that is what the models'
services and the programs that drive agents both speak. Only the fields named here are passed on.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# What a caller may set besides the messages and the output limit. Anything else is dropped, so that a
# request cannot pick the model, ask for several choices or for a stream the provider does not read.
PASSED_ON = (
    "tools", "tool_choice", "parallel_tool_calls", "temperature", "top_p", "stop", "response_format",
    "presence_penalty", "frequency_penalty", "seed",
)  # fmt: skip
ROLES = ("system", "developer", "user", "assistant", "tool")
DEFAULT_OUTPUT_TOKENS = 2048
NANO_PER_UNIT = 1_000  # a 6-decimal dollar token


class ChatRefused(ValueError):
    """The request is not a chat request this code passes on."""


@dataclass(frozen=True)
class ChatTerms:
    """What a provider offers for chat turns. `margin_bps` is what it adds to its own cost of a turn."""

    tools: bool = True
    max_tokens: int = 4096  # the most output tokens of one turn
    margin_bps: int = 2_000

    def __post_init__(self) -> None:
        if not isinstance(self.tools, bool):
            raise TypeError("chat.tools must be true or false")
        if not 1 <= self.max_tokens <= 65_536 or not 0 <= self.margin_bps <= 100_000:
            raise ValueError("chat.max_tokens must be within 1..65536 and chat.margin_bps within 0..100000")

    def to_json(self) -> dict[str, Any]:
        return {"tools": self.tools, "max_tokens": self.max_tokens, "margin_bps": self.margin_bps}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> ChatTerms:
        return cls(data.get("tools") is True, int(data["max_tokens"]), int(data["margin_bps"]))

    def price(self, cost_nano: int) -> int:
        """What a turn that cost `cost_nano` is charged, in the token's base units: the cost and the margin,
        rounded up, never under one unit."""
        return max(1, -(-max(0, cost_nano) * (10_000 + self.margin_bps) // (10_000 * NANO_PER_UNIT)))

    def most_cost_nano(self, max_price: int) -> int:
        """The most a turn may cost the provider for its price to stay at or under `max_price`."""
        return max(0, max_price) * NANO_PER_UNIT * 10_000 // (10_000 + self.margin_bps)


@dataclass(frozen=True)
class ChatResult:
    """A model's turn as the provider's model access returns it."""

    message: dict[str, Any]  # {"role": "assistant", "content": str | None, "tool_calls"?: [...]}
    finish_reason: str
    tokens_in: int
    tokens_out: int
    cost_nano: int  # what the call cost the provider, in nano-dollars
    upstream: tuple[tuple[str, str], ...] = ()


def checked_messages(request: Mapping[str, Any]) -> list[dict[str, Any]]:
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ChatRefused("messages must be a non-empty list")
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ROLES:
            raise ChatRefused(f"every message needs a role among {', '.join(ROLES)}")
    return messages


def wants_tools(request: Mapping[str, Any]) -> bool:
    return bool(request.get("tools"))


def output_tokens(request: Mapping[str, Any], most: int) -> int:
    """The output limit of a turn: what the request asks (`max_completion_tokens` or `max_tokens`), a default
    when it asks nothing, and never above `most`."""
    asked = request.get("max_completion_tokens", request.get("max_tokens"))
    if asked is None:
        asked = DEFAULT_OUTPUT_TOKENS
    if isinstance(asked, bool) or not isinstance(asked, int) or asked < 1:
        raise ChatRefused("max_tokens must be a positive integer")
    return min(asked, most)


def chat_body(
    request: Mapping[str, Any], *, model: str, max_tokens: int, token_field: str = "max_tokens",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:  # fmt: skip
    """The body sent to the model's service: the provider's own model and extra fields, the caller's messages
    and the fields of `PASSED_ON`, one choice, no stream."""
    body: dict[str, Any] = dict(extra or {})
    body |= {key: request[key] for key in PASSED_ON if request.get(key) is not None}
    if not request.get("tools"):
        for key in ("tools", "tool_choice", "parallel_tool_calls"):
            body.pop(key, None)
    return body | {"model": model, token_field: max_tokens, "messages": checked_messages(request)}


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def read_chat(data: Any) -> tuple[dict[str, Any], str, int, int] | None:
    """(message, finish reason, input tokens, output tokens) of a chat completion, or None when it holds
    neither text nor a tool call. The message is rebuilt from the fields a caller needs and nothing else."""
    try:
        choice = data["choices"][0]
        raw = choice["message"]
    except (KeyError, IndexError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    content = raw.get("content")
    if isinstance(content, list):  # some services answer in parts
        content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    if not isinstance(content, str):
        content = None
    calls = []
    for call in raw.get("tool_calls") or []:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or not isinstance(function.get("name"), str) or not function["name"]:
            continue
        arguments = function.get("arguments")
        if not isinstance(arguments, str):
            arguments = json.dumps({} if arguments is None else arguments, separators=(",", ":"))
        identifier = call.get("id") if isinstance(call.get("id"), str) and call.get("id") else "call_" + secrets.token_hex(12)
        calls.append({"id": identifier, "type": "function", "function": {"name": function["name"], "arguments": arguments}})
    if not calls and not (content or "").strip():
        return None
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    finish = choice.get("finish_reason")
    if not isinstance(finish, str) or not finish:
        finish = "tool_calls" if calls else "stop"
    if calls and finish == "stop":
        finish = "tool_calls"
    raw_usage = data.get("usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    return message, finish, _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))
