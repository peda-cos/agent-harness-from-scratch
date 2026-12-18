"""Per-call tool budget contract and a small local implementation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class Budget(Protocol):
    """A caller-owned allowance checked before every handler attempt."""

    def try_consume(self) -> bool:
        """Consume one unit, returning False when the allowance is exhausted."""
        ...


def _require_non_negative_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


@dataclass(slots=True)
class ToolCallBudget:
    """A fixed number of tool-call attempts."""

    limit: int
    used: int = 0

    def __post_init__(self) -> None:
        self.limit = _require_non_negative_int("limit", self.limit)
        self.used = _require_non_negative_int("used", self.used)
        if self.used > self.limit:
            raise ValueError("used must not exceed limit")

    def try_consume(self) -> bool:
        if self.used >= self.limit:
            return False
        self.used += 1
        return True

    @property
    def remaining(self) -> int:
        return self.limit - self.used


__all__ = ["Budget", "ToolCallBudget"]
