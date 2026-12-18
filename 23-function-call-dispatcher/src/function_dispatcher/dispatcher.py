"""The dispatch seam: validation, timeouts, retries, and error mapping."""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from .budget import Budget
from .errors import JSONRPC_CODES, DispatchError, ErrorKind, TransientError
from .registry import Registry, ToolNotFoundError, ToolRecord

FailureKind = Literal["timeout", "transient"]


async def _default_sleep(delay: float) -> None:
    await asyncio.sleep(delay)


def _default_jitter() -> float:
    return random.random()


@dataclass(frozen=True, slots=True)
class Ok:
    """A successful handler result."""

    value: object


DispatchOutcome: TypeAlias = Ok | DispatchError


@dataclass(frozen=True, slots=True)
class Call:
    """One entry in a bounded fan-out."""

    name: str
    args: Mapping[str, object] = field(default_factory=dict)
    idempotency_key: str | None = None
    timeout_ms: int | None = None
    budget: Budget | None = None


@dataclass(frozen=True, slots=True)
class _AttemptFailure:
    kind: FailureKind
    message: str


_AttemptResult: TypeAlias = Ok | _AttemptFailure | DispatchError
_CacheEntry: TypeAlias = tuple[float, Ok]


def _validate_positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _validate_non_negative_number(value: object, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{label} must be a non-negative number")
    return float(value)


def _copy_arguments(args: Mapping[str, object] | None) -> dict[str, object]:
    if args is None:
        return {}
    if not isinstance(args, Mapping):
        raise TypeError("args must be a mapping")
    return dict(args)


def _resolve_timeout_ms(timeout_ms: int | None) -> int | None:
    if timeout_ms is None:
        return None
    return _validate_positive_int(timeout_ms, "timeout_ms")


def _validate_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    if not isinstance(key, str) or not key:
        raise ValueError("idempotency_key must be a non-empty string")
    return key


def _best_effort_exception_text(exc: BaseException) -> str:
    try:
        return str(exc).strip()
    except Exception:  # exception __str__ may itself fail
        return ""


def internal_message(name: str, exc: Exception) -> str:
    detail = _best_effort_exception_text(exc)
    message = f"tool '{name}' raised {type(exc).__name__}"
    if detail:
        message += f": {detail[:200]}"
    return message


class Dispatcher:
    """Run tool handlers behind one typed, bounded dispatch contract."""

    def __init__(
        self,
        registry: Registry,
        *,
        max_concurrency: int = 8,
        max_attempts: int = 3,
        base_delay: float = 0.1,
        cache_ttl: float = 60.0,
        max_cache_entries: int = 1024,
        sleep: Callable[[float], Awaitable[None]] = _default_sleep,
        jitter: Callable[[], float] = _default_jitter,
        clock: Callable[[], float] = time.monotonic,
        on_event: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        self._registry = registry
        self._max_concurrency = _validate_positive_int(
            max_concurrency, "max_concurrency"
        )
        self._max_attempts = _validate_positive_int(max_attempts, "max_attempts")
        self._base_delay = _validate_non_negative_number(base_delay, "base_delay")
        self._cache_ttl = _validate_non_negative_number(cache_ttl, "cache_ttl")
        self._max_cache_entries = _validate_positive_int(
            max_cache_entries, "max_cache_entries"
        )
        self._sleep = sleep
        self._jitter = jitter
        self._clock = clock
        self._on_event = on_event
        self._semaphore = asyncio.Semaphore(self._max_concurrency)
        self._pending: dict[str, asyncio.Task[DispatchOutcome]] = {}
        self._completed: dict[str, _CacheEntry] = {}

    async def dispatch(
        self,
        name: str,
        args: Mapping[str, object] | None = None,
        *,
        idempotency_key: str | None = None,
        timeout_ms: int | None = None,
        budget: Budget | None = None,
    ) -> DispatchOutcome:
        params = _copy_arguments(args)
        override = _resolve_timeout_ms(timeout_ms)
        key = _validate_idempotency_key(idempotency_key)

        try:
            record = self._registry.get(name)
        except ToolNotFoundError:
            return self._make_dispatch_error(
                "not_found", f"unknown tool '{name}'", 0
            )

        issues = self._registry.validate(name, params)
        if issues:
            detail = "; ".join(str(issue) for issue in issues)
            return self._make_dispatch_error(
                "schema", f"invalid arguments for tool '{name}': {detail}", 0
            )

        effective_timeout = record.timeout_ms if override is None else override
        if key is not None:
            return await self._dispatch_keyed(
                record, params, effective_timeout, budget, key
            )
        return await self._run_with_retries(
            record, params, effective_timeout, budget, None
        )

    async def gather_bounded(self, calls: Sequence[Call]) -> list[DispatchOutcome]:
        """Dispatch a fan-out in input order under the shared concurrency cap."""
        coroutines = [
            self.dispatch(
                call.name,
                call.args,
                idempotency_key=call.idempotency_key,
                timeout_ms=call.timeout_ms,
                budget=call.budget,
            )
            for call in calls
        ]
        return list(await asyncio.gather(*coroutines))

    async def _dispatch_keyed(
        self,
        record: ToolRecord,
        args: Mapping[str, object],
        timeout_ms: int,
        budget: Budget | None,
        key: str,
    ) -> DispatchOutcome:
        self._purge_expired_cache_entries(self._clock())

        pending = self._pending.get(key)
        if pending is not None:
            outcome: DispatchOutcome = await asyncio.shield(pending)
            return outcome

        cached = self._cached_outcome(key, self._clock())
        if cached is not None:
            return cached

        task = asyncio.create_task(
            self._run_with_retries(record, args, timeout_ms, budget, key)
        )
        self._pending[key] = task
        task.add_done_callback(
            lambda finished: self._finalize_keyed_dispatch(key, finished)
        )
        result: DispatchOutcome = await asyncio.shield(task)
        return result

    def _cached_outcome(self, key: str, now: float) -> Ok | None:
        completed = self._completed.get(key)
        if completed is None:
            return None
        expires_at, outcome = completed
        if expires_at > now:
            return outcome
        del self._completed[key]
        return None

    def _finalize_keyed_dispatch(
        self, key: str, task: asyncio.Task[DispatchOutcome]
    ) -> None:
        self._pending.pop(key, None)
        if task.cancelled():
            return
        if task.exception() is not None:
            return
        outcome = task.result()
        if isinstance(outcome, Ok) and self._cache_ttl > 0:
            self._store_cache_entry(key, outcome)

    def _store_cache_entry(self, key: str, outcome: Ok) -> None:
        now = self._clock()
        self._purge_expired_cache_entries(now)
        self._completed[key] = (now + self._cache_ttl, outcome)
        while len(self._completed) > self._max_cache_entries:
            oldest = next(iter(self._completed))
            del self._completed[oldest]

    def _purge_expired_cache_entries(self, now: float) -> None:
        expired = [
            key
            for key, (expires_at, _outcome) in self._completed.items()
            if expires_at <= now
        ]
        for key in expired:
            del self._completed[key]

    async def _run_with_retries(
        self,
        record: ToolRecord,
        args: Mapping[str, object],
        timeout_ms: int,
        budget: Budget | None,
        idempotency_key: str | None,
    ) -> DispatchOutcome:
        attempts = 0
        while True:
            async with self._semaphore:
                if budget is not None and not budget.try_consume():
                    return self._make_dispatch_error(
                        "budget_exceeded",
                        f"tool call budget exhausted before invoking '{record.name}'",
                        attempts,
                    )

                attempts += 1
                self._emit_event(
                    {
                        "event": "dispatch.attempt",
                        "tool": record.name,
                        "attempt": attempts,
                        "max_attempts": self._max_attempts,
                        "timeout_ms": timeout_ms,
                        "idempotency_key": idempotency_key,
                    }
                )
                attempt = await self._invoke_attempt(
                    record, args, timeout_ms, attempts
                )
                if isinstance(attempt, Ok):
                    return attempt
                if isinstance(attempt, DispatchError):
                    return attempt
                failure = attempt

            if not self._should_retry(record, failure, attempts):
                return self._make_dispatch_error(
                    failure.kind, failure.message, attempts
                )

            delay = self._retry_delay(attempts)
            self._emit_event(
                {
                    "event": "dispatch.retry",
                    "tool": record.name,
                    "attempt": attempts,
                    "next_attempt": attempts + 1,
                    "delay_s": delay,
                    "kind": failure.kind,
                }
            )
            await self._sleep(delay)

    async def _invoke_attempt(
        self,
        record: ToolRecord,
        args: Mapping[str, object],
        timeout_ms: int,
        attempts: int,
    ) -> _AttemptResult:
        try:
            result = await asyncio.wait_for(
                record.handler(**args), timeout_ms / 1000.0
            )
        except TimeoutError:
            return _AttemptFailure(
                "timeout",
                f"tool '{record.name}' timed out after {timeout_ms} ms",
            )
        except TransientError as exc:
            detail = _best_effort_exception_text(exc)[:200]
            message = f"tool '{record.name}' failed transiently"
            if detail:
                message += f": {detail}"
            return _AttemptFailure("transient", message)
        except Exception as exc:
            return self._make_dispatch_error(
                "internal", internal_message(record.name, exc), attempts
            )
        return Ok(result)

    def _should_retry(
        self, record: ToolRecord, failure: _AttemptFailure, attempts: int
    ) -> bool:
        if failure.kind == "timeout" and not record.idempotent:
            return False
        return attempts < self._max_attempts

    def _retry_delay(self, attempts: int) -> float:
        growth = float(4 ** (attempts - 1))
        return self._base_delay * growth * (1 + 0.5 * self._jitter())

    def _emit_event(self, event: dict[str, object]) -> None:
        if self._on_event is not None:
            self._on_event(event)

    @staticmethod
    def _make_dispatch_error(
        kind: ErrorKind, message: str, attempts: int
    ) -> DispatchError:
        return DispatchError(kind, message, attempts, JSONRPC_CODES[kind])


__all__ = [
    "Call",
    "Dispatcher",
    "DispatchOutcome",
    "Ok",
    "internal_message",
]
