"""Local prompt packing for an app-owned agent state. No storage or network."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field


@dataclass(frozen=True)
class PackedContext:
    prompt: str = field(repr=False)
    tokens: int
    omitted: int


def pack_context(
    *,
    revision: str,
    expected_revision: str,
    policy: str,
    required_state: str,
    current_request: str,
    optional_history: Sequence[str],
    count_tokens: Callable[[str], int],
    max_tokens: int,
    max_chars: int,
) -> PackedContext:
    """Keep current request and every required fact, then a suffix of whole optional turns.

    Supply only approved text for the chosen reader, with no credentials or action grants.
    Count the exact model input including wrappers. The app must verify the revision again
    at dispatch and validate the result. Missing mandatory information must pause the job.
    """
    if not revision or revision != expected_revision:
        raise ValueError("stale application state")
    if not all(isinstance(x, str) and x.strip() for x in (policy, required_state, current_request)):
        raise ValueError("missing required context")
    if type(max_chars) is not int or type(max_tokens) is not int or min(max_chars, max_tokens) <= 0:
        raise ValueError("invalid prompt limits")
    if isinstance(optional_history, (str, bytes)):
        raise TypeError("expected whole turns")

    def render(history: list[str]) -> PackedContext | None:
        prompt = json.dumps(
            {
                "revision": revision,
                "policy": policy,
                "state": required_state,
                "recent_turns": history,
                "request": current_request,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if len(prompt) > max_chars:
            return None
        size = count_tokens(prompt)
        if type(size) is not int or size <= 0:
            raise ValueError("invalid token count")
        if size > max_tokens:
            return None
        return PackedContext(prompt, size, len(optional_history) - len(history))

    recent: list[str] = []
    result = render(recent)
    if result is None:
        raise ValueError("required context exceeds budget")
    for item in reversed(optional_history):
        if not isinstance(item, str) or not item:
            raise ValueError("invalid optional turn")
        if len(item) > max_chars:
            break
        recent.insert(0, item)
        candidate = render(recent)
        if candidate is None:
            break
        result = candidate
    return result
