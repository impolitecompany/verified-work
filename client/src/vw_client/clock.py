"""Injectable time source for backends."""

from __future__ import annotations

from typing import Protocol


class Clock(Protocol):
    def now(self) -> int: ...
    def wait_until(self, timestamp: int) -> None: ...


class ManualClock:
    """Test clock: time only moves when told to."""

    def __init__(self, start: int = 1_000_000) -> None:
        self._now = start

    def now(self) -> int:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now += seconds

    def wait_until(self, timestamp: int) -> None:
        self._now = max(self._now, timestamp)
