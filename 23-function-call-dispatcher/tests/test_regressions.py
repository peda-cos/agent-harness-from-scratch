from __future__ import annotations

import asyncio

import pytest

from function_dispatcher import (
    DispatchError,
    Dispatcher,
    ToolCallBudget,
    ToolRegistry,
    TransientError,
)


def _dispatcher(handler: object, **kwargs: object) -> Dispatcher:  # type: ignore[arg-type]
    registry = ToolRegistry()
    registry.register("demo.tool", {"type": "object"}, handler)  # type: ignore[arg-type]
    return Dispatcher(registry, **kwargs)  # type: ignore[arg-type]


def test_schema_snapshot_is_deeply_read_only() -> None:
    registry = ToolRegistry()

    async def echo(**kwargs: object) -> object:
        return kwargs

    record = registry.register(
        "weather.forecast",
        {
            "type": "object",
            "required": ["city"],
            "properties": {"city": {"type": "string"}},
        },
        echo,
    )
    with pytest.raises(TypeError):
        record.schema["type"] = "array"  # type: ignore[index]
    with pytest.raises(TypeError):
        record.schema["properties"]["city"]["type"] = "integer"  # type: ignore[index]
    with pytest.raises(TypeError):
        record.schema["required"][0] = "other"  # type: ignore[index]
    assert registry.validate("weather.forecast", {"city": "Oslo"}) == ()
    assert registry.validate("weather.forecast", {})[0].path == "/city"


def test_cancelled_waiter_does_not_spend_budget_or_attempt() -> None:
    async def scenario() -> None:
        registry = ToolRegistry()
        started = asyncio.Event()
        release = asyncio.Event()
        events: list[dict[str, object]] = []

        async def blocker(**kwargs: object) -> object:
            started.set()
            await release.wait()
            return "blocked"

        async def second(**kwargs: object) -> object:
            return "second"

        registry.register("blocker", {"type": "object"}, blocker)
        registry.register("second", {"type": "object"}, second)
        dispatcher = Dispatcher(
            registry,
            max_concurrency=1,
            on_event=events.append,
        )
        first = asyncio.create_task(dispatcher.dispatch("blocker"))
        await started.wait()
        budget = ToolCallBudget(1)
        waiter = asyncio.create_task(
            dispatcher.dispatch("second", budget=budget)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert budget.used == 0
        assert not any(
            event.get("event") == "dispatch.attempt"
            and event.get("tool") == "second"
            for event in events
        )
        release.set()
        await first

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_delay": float("nan")},
        {"base_delay": float("inf")},
        {"cache_ttl": float("nan")},
    ],
)
def test_non_finite_numeric_config_is_rejected(kwargs: dict[str, object]) -> None:
    async def handler(**kwargs: object) -> object:
        return None

    registry = ToolRegistry()
    registry.register("demo.tool", {"type": "object"}, handler)
    with pytest.raises(ValueError):
        Dispatcher(registry, **kwargs)  # type: ignore[arg-type]


def test_broken_exception_str_is_mapped_to_dispatch_error() -> None:
    class BrokenTransient(TransientError):
        def __str__(self) -> str:
            raise RuntimeError("cannot format")

    async def handler(**kwargs: object) -> object:
        raise BrokenTransient("ignored")

    dispatcher = _dispatcher(handler, max_attempts=1)
    outcome = asyncio.run(dispatcher.dispatch("demo.tool"))
    assert isinstance(outcome, DispatchError)
    assert outcome.kind == "transient"
    assert outcome.attempts == 1


def test_unformattable_exception_returns_internal_error() -> None:
    class BrokenError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("cannot format")

    async def handler(**kwargs: object) -> object:
        raise BrokenError()

    dispatcher = _dispatcher(handler)
    outcome = asyncio.run(dispatcher.dispatch("demo.tool"))
    assert isinstance(outcome, DispatchError)
    assert outcome.kind == "internal"
    assert outcome.attempts == 1
