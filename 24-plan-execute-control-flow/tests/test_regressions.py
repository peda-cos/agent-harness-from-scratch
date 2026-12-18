from __future__ import annotations

import pytest

from plan_execute import (
    PlanExecuteAgent,
    SessionResult,
    Step,
    Toolbox,
    ToolError,
    validate_plan,
)


class _Dispatcher:
    def __init__(self, handler):  # type: ignore[no-untyped-def]
        self._handler = handler

    def dispatch(self, tool_name: str, args: dict[str, object]) -> object:
        return self._handler(tool_name, args)


def test_executed_step_with_none_result_is_rejected() -> None:
    calls: list[str] = []

    def handler(tool_name: str, args: dict[str, object]) -> object:
        calls.append(tool_name)
        if tool_name == "first":
            return None
        raise ToolError("boom")

    def planner(
        goal: str, history: list[Step], last_error: str | None
    ) -> list[Step]:
        if last_error is None:
            return [
                Step(1, "first", {}, "first done"),
                Step(2, "boom", {}, "second done"),
            ]
        return [history[0]]

    agent = PlanExecuteAgent(planner, _Dispatcher(handler))
    with pytest.raises(ValueError, match="executed step"):
        agent.run("goal")
    assert calls == ["first", "boom"]


def test_nested_args_mutation_does_not_corrupt_plan_or_events() -> None:
    def handler(tool_name: str, args: dict[str, object]) -> object:
        if tool_name == "mutate":
            nested = args["opts"]
            assert isinstance(nested, dict)
            nested["mode"] = "changed"
            return {"ok": True}
        raise ToolError("boom")

    def planner(
        goal: str, history: list[Step], last_error: str | None
    ) -> list[Step]:
        if last_error is None:
            return [
                Step(1, "mutate", {"opts": {"mode": "safe"}}, "first"),
                Step(2, "fail", {}, "second"),
            ]
        return []

    result = PlanExecuteAgent(planner, _Dispatcher(handler)).run("goal")
    assert isinstance(result, SessionResult)
    created = next(
        event for event in result.events if event["event"] == "plan.created"
    )
    steps = created["steps"]
    assert isinstance(steps, list)
    assert steps[0]["args"]["opts"]["mode"] == "safe"  # type: ignore[index]
    assert result.history[0].args["opts"]["mode"] == "safe"  # type: ignore[index]


def test_failure_on_last_step_does_not_replan() -> None:
    planner_calls = 0

    def handler(tool_name: str, args: dict[str, object]) -> object:
        if tool_name == "fail":
            raise ToolError("boom")
        return {"ok": True}

    def planner(
        goal: str, history: list[Step], last_error: str | None
    ) -> list[Step]:
        nonlocal planner_calls
        planner_calls += 1
        if last_error is None:
            return [
                Step(1, "ok", {}, "first"),
                Step(2, "fail", {}, "second"),
            ]
        return [Step(1, "ok", {}, "replanned")]

    result = PlanExecuteAgent(
        planner, _Dispatcher(handler), max_steps=2, max_replans=3
    ).run("goal")
    assert result.status == "failed"
    assert result.reason == "step_budget"
    assert planner_calls == 1
    assert result.revisions == []
    assert not any(event["event"] == "plan.diff" for event in result.events)


def test_session_result_events_are_independent_copies() -> None:
    toolbox = Toolbox()
    toolbox.register("noop", lambda **kwargs: None)
    agent = PlanExecuteAgent(
        lambda goal, history, error: (
            [] if error is not None else [Step(1, "noop", {}, "done")]
        ),
        toolbox,
    )
    result = agent.run("goal")
    assert result.status == "completed"
    payload = result.to_dict()
    events = payload["events"]
    assert isinstance(events, list)
    events[0]["event"] = "edited"  # type: ignore[index]
    assert result.events[0]["event"] != "edited"
