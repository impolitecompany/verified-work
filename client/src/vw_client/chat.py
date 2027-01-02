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
MIN_OUTPUT_TOKENS = 16
MAX_TOOLS = 128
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


def _number(value: Any, low: float, high: float) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and low <= value <= high


def _text(content: Any) -> bool:
    """Text only: a string, or parts that are all text. A picture or a file would be charged by the model's
    service at a rate nobody here has agreed to."""
    if content is None or isinstance(content, str):
        return True
    return isinstance(content, list) and all(
        isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str) for part in content
    )


def _call(call: Any) -> dict[str, Any]:
    function = call.get("function") if isinstance(call, dict) else None
    if (
        not isinstance(function, dict) or not isinstance(call.get("id"), str) or not isinstance(function.get("name"), str)
        or not function["name"] or not isinstance(function.get("arguments", ""), str)
    ):  # fmt: skip
        raise ChatRefused("a tool call must be {id, type: 'function', function: {name, arguments}} with string arguments")
    return {"id": call["id"], "type": "function", "function": {"name": function["name"], "arguments": function.get("arguments", "")}}


def checked_messages(request: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The conversation, rebuilt: of each message only the fields named here, in the forms named here. What a
    caller adds beside them never reaches a model's service, so nothing can ride along unchecked."""
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ChatRefused("messages must be a non-empty list")
    rebuilt = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ROLES:
            raise ChatRefused(f"every message needs a role among {', '.join(ROLES)}")
        content = message.get("content")
        if not _text(content):
            raise ChatRefused("message content must be text: a string, or parts of type 'text'")
        out: dict[str, Any] = {"role": message["role"]}
        out["content"] = [{"type": "text", "text": part["text"]} for part in content] if isinstance(content, list) else content
        for name in ("name", "tool_call_id"):
            if message.get(name) is not None:
                if not isinstance(message[name], str) or len(message[name]) > 200:
                    raise ChatRefused(f"{name} must be a string of at most 200 characters")
                out[name] = message[name]
        calls = message.get("tool_calls")
        if calls is not None:
            if not isinstance(calls, list) or message["role"] != "assistant":
                raise ChatRefused("tool_calls must be a list on an assistant message")
            if calls:
                out["tool_calls"] = [_call(call) for call in calls]
        rebuilt.append(out)
    return rebuilt


def checked_options(request: Mapping[str, Any]) -> dict[str, Any]:
    """The passed-on fields, rebuilt in the same way. Refuses a value that a model's service would answer with
    an error, which it may do after it was paid."""
    out: dict[str, Any] = {}
    tools = request.get("tools")
    if tools is not None:
        if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
            raise ChatRefused(f"tools must be a list of at most {MAX_TOOLS}")
        out["tools"] = []
        for tool in tools:
            function = tool.get("function") if isinstance(tool, dict) and tool.get("type") == "function" else None
            if not isinstance(function, dict) or not isinstance(function.get("name"), str) or not 0 < len(function["name"]) <= 64:
                raise ChatRefused("every tool must be {type: 'function', function: {name, description, parameters}}")
            if not isinstance(function.get("parameters", {}), dict) or not isinstance(function.get("description", ""), str):
                raise ChatRefused("a tool's parameters must be an object and its description a string")
            if function.get("strict") is not None and not isinstance(function["strict"], bool):
                raise ChatRefused("a tool's strict must be true or false")
            kept = {key: function[key] for key in ("name", "description", "parameters", "strict") if function.get(key) is not None}
            out["tools"].append({"type": "function", "function": kept})
    choice = request.get("tool_choice")
    if choice is not None:
        if choice in ("auto", "none", "required"):
            out["tool_choice"] = choice
        else:
            function = choice.get("function") if isinstance(choice, dict) and choice.get("type") == "function" else None
            if not isinstance(function, dict) or not isinstance(function.get("name"), str):
                raise ChatRefused("tool_choice must be auto, none, required or {type: 'function', function: {name}}")
            out["tool_choice"] = {"type": "function", "function": {"name": function["name"]}}
    for name, low, high in (("temperature", 0, 2), ("top_p", 0, 1), ("presence_penalty", -2, 2), ("frequency_penalty", -2, 2)):
        if request.get(name) is not None:
            if not _number(request[name], low, high):
                raise ChatRefused(f"{name} must be a number within {low}..{high}")
            out[name] = request[name]
    stop = request.get("stop")
    listed = isinstance(stop, list) and len(stop) <= 4 and all(isinstance(item, str) for item in stop)
    if stop is not None:
        if not isinstance(stop, str) and not listed:
            raise ChatRefused("stop must be a string or up to four strings")
        out["stop"] = stop
    seed = request.get("seed")
    if seed is not None:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ChatRefused("seed must be an integer")
        out["seed"] = seed
    parallel = request.get("parallel_tool_calls")
    if parallel is not None:
        if not isinstance(parallel, bool):
            raise ChatRefused("parallel_tool_calls must be true or false")
        out["parallel_tool_calls"] = parallel
    form = request.get("response_format")
    if form is not None:
        kind = form.get("type") if isinstance(form, dict) else None
        if kind in ("text", "json_object"):
            out["response_format"] = {"type": kind}
        else:
            schema = form.get("json_schema") if kind == "json_schema" else None
            if not isinstance(schema, dict) or not isinstance(schema.get("name"), str) or not isinstance(schema.get("schema"), dict):
                raise ChatRefused("response_format must be {type: 'text' | 'json_object'} or a json_schema with a name and a schema")
            if schema.get("strict") is not None and not isinstance(schema["strict"], bool):
                raise ChatRefused("a json_schema's strict must be true or false")
            kept = {key: schema[key] for key in ("name", "description", "schema", "strict") if schema.get(key) is not None}
            out["response_format"] = {"type": "json_schema", "json_schema": kept}
    return out


def wants_tools(request: Mapping[str, Any]) -> bool:
    return bool(request.get("tools"))


def output_tokens(request: Mapping[str, Any], most: int) -> int:
    """The output limit of a turn: what the request asks (`max_completion_tokens` or `max_tokens`), a default
    when it asks nothing, and never above `most`. Under `MIN_OUTPUT_TOKENS` a model is paid and can say nothing."""
    asked = request.get("max_completion_tokens", request.get("max_tokens"))
    if asked is None:
        asked = DEFAULT_OUTPUT_TOKENS
    if isinstance(asked, bool) or not isinstance(asked, int) or asked < MIN_OUTPUT_TOKENS:
        raise ChatRefused(f"max_tokens must be an integer of at least {MIN_OUTPUT_TOKENS}")
    return min(asked, most)


def chat_body(
    request: Mapping[str, Any], *, model: str, max_tokens: int, token_field: str = "max_tokens",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:  # fmt: skip
    """The body sent to the model's service: the provider's own model and extra fields, the caller's messages
    and the fields of `PASSED_ON`, one choice, no stream. Raises `ChatRefused` for a request it does not pass on."""
    messages = checked_messages(request)
    options = checked_options(request)
    if not options.get("tools"):
        for key in ("tools", "tool_choice", "parallel_tool_calls"):
            options.pop(key, None)
    return dict(extra or {}) | options | {"model": model, token_field: max_tokens, "messages": messages}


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
