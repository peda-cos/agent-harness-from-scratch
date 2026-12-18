from __future__ import annotations

import pytest

from agent_harness import (
    BudgetExtension,
    BudgetLimits,
    BudgetNotExtended,
    HarnessLoop,
    HookSignal,
    HookTopic,
    Outcome,
    ProtocolError,
    PullKind,
    PullRequest,
    ResumeDecision,
    SessionResult,
    State,
    ToolResult,
)

from conftest import FakeClock, drain


def test_budget_rejects_nonfinite_and_fractional_integer_limits() -> None:
    for kwargs in (
        {"max_turns": float("nan")},
        {"max_turns": float("inf")},
        {"max_turns": 1.5},
        {"max_turns": True},
        {"max_tool_calls": float("nan")},
        {"max_tool_calls": 1.5},
    ):
        with pytest.raises(ValueError):
            BudgetLimits(**kwargs)  # type: ignore[arg-type]

    for kwargs in (
        {"turns": float("nan")},
        {"turns": 1.5},
        {"tool_calls": float("inf")},
        {"tool_calls": True},
        {"wall_clock_s": float("nan")},
    ):
        with pytest.raises(ValueError):
            BudgetExtension(**kwargs)  # type: ignore[arg-type]


def test_invalid_extension_keeps_session_paused() -> None:
    clock = FakeClock()
    loop = HarnessLoop(
        clock=clock,
        limits=BudgetLimits(
            max_turns=1,
            max_tool_calls=4,
            max_wall_clock_s=1e308,
        ),
    )
    first = loop.run("budget")
    assert isinstance(first, PullRequest)
    assert first.call is not None
    pause = loop.resume(ToolResult(first.call.call_id))
    assert isinstance(pause, PullRequest)
    assert pause.kind is PullKind.PAUSE

    with pytest.raises(BudgetNotExtended):
        loop.resume(
            ResumeDecision(
                BudgetExtension(turns=1, wall_clock_s=1e308)
            )
        )
    assert loop.state is State.IDLE
    assert loop.last_pull is pause

    resumed = loop.resume(ResumeDecision(BudgetExtension(turns=1)))
    assert isinstance(resumed, PullRequest)


def test_wrong_extension_type_on_hook_pause_is_protocol_error() -> None:
    loop = HarnessLoop(clock=FakeClock())
    loop.hooks.subscribe(
        HookTopic.BEFORE_STEP,
        "review",
        lambda ctx: HookSignal.PAUSE,
    )
    pause = loop.run("review")
    assert isinstance(pause, PullRequest)
    assert pause.kind is PullKind.PAUSE

    with pytest.raises(ProtocolError):
        loop.resume(ResumeDecision(extension="bad"))  # type: ignore[arg-type]
    assert loop.state is State.IDLE
    assert loop.last_pull is pause
    resumed = loop.resume(ResumeDecision())
    assert isinstance(resumed, PullRequest)


class _BoomPlanner:
    def plan(self, goal: str) -> list[object]:
        raise RuntimeError("provider down")


class _MalformedPlanner:
    def plan(self, goal: str) -> list[object]:
        return [object()]


@pytest.mark.parametrize("planner", [_BoomPlanner(), _MalformedPlanner()])
def test_planner_failure_finishes_aborted(planner: object) -> None:
    loop = HarnessLoop(planner=planner)  # type: ignore[arg-type]
    errors: list[object] = []
    loop.hooks.subscribe(
        HookTopic.ON_ERROR,
        "capture",
        lambda ctx: errors.append(ctx.payload["failure"]),
    )
    result = loop.run("goal")
    assert isinstance(result, SessionResult)
    assert result.outcome is Outcome.ABORTED
    assert loop.state is State.DONE
    assert loop.result is result
    assert errors


def test_skip_signal_on_planning_hook_aborts() -> None:
    loop = HarnessLoop(clock=FakeClock())
    loop.hooks.subscribe(
        HookTopic.AFTER_PLAN,
        "skip-plan",
        lambda ctx: HookSignal.SKIP_STEP,
    )
    result = loop.run("goal")
    assert isinstance(result, SessionResult)
    assert result.outcome is Outcome.ABORTED
    assert any(
        failure.topic is HookTopic.AFTER_PLAN
        and "not supported" in failure.message
        for failure in loop.hooks.failures
    )


def test_skip_signal_on_tool_hook_is_a_failure_not_ignored() -> None:
    loop = HarnessLoop(clock=FakeClock())
    loop.hooks.subscribe(
        HookTopic.BEFORE_TOOL_CALL,
        "skip-tool",
        lambda ctx: HookSignal.SKIP_STEP,
    )
    result = drain(loop, loop.run("goal"))
    assert result.outcome is Outcome.INCOMPLETE
    assert any(
        failure.topic is HookTopic.BEFORE_TOOL_CALL
        and "not supported" in failure.message
        for failure in loop.hooks.failures
    )
    statuses = [
        event.data["status"]
        for event in loop.events.events
        if event.type.value == "step.end"
    ]
    assert statuses[0] == "failed"


def test_incomplete_session_transition_trigger_is_labelled() -> None:
    loop = HarnessLoop(clock=FakeClock())
    first = loop.run("fail")
    assert isinstance(first, PullRequest)
    assert first.call is not None
    second = loop.resume(
        ToolResult(first.call.call_id, ok=False, error="nope")
    )
    assert isinstance(second, PullRequest)
    assert second.call is not None
    result = loop.resume(ToolResult(second.call.call_id))
    assert isinstance(result, SessionResult)
    assert result.outcome is Outcome.INCOMPLETE
    assert loop.transitions[-1].trigger == "incomplete"
