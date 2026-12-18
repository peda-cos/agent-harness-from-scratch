"""Sequential plan executor with cursor replanning and hard budgets."""

from __future__ import annotations

import copy
from dataclasses import replace

from .models import (
    Event,
    PlanDiff,
    SessionReason,
    SessionResult,
    SessionStatus,
    Step,
    diff_plans,
    validate_plan,
)
from .planner import Planner
from .tools import Dispatcher

DEFAULT_MAX_STEPS = 12
DEFAULT_MAX_REPLANS = 5


def _require_non_negative_int(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


class PlanExecuteAgent:
    """Run plans sequentially and replan from the failed cursor within budgets."""

    def __init__(
        self,
        planner: Planner,
        dispatcher: Dispatcher,
        *,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_replans: int = DEFAULT_MAX_REPLANS,
    ) -> None:
        _require_non_negative_int("max_steps", max_steps)
        _require_non_negative_int("max_replans", max_replans)
        self._planner = planner
        self._dispatcher = dispatcher
        self.max_steps = max_steps
        self.max_replans = max_replans

    @staticmethod
    def _build_session_event(
        event: str,
        status: SessionStatus,
        reason: SessionReason,
        steps_used: int,
        replans_used: int,
    ) -> Event:
        return {
            "event": event,
            "status": status,
            "reason": reason,
            "steps_used": steps_used,
            "replans_used": replans_used,
        }

    def _finish(
        self,
        status: SessionStatus,
        reason: SessionReason,
        history: list[Step],
        revisions: list[PlanDiff],
        events: list[Event],
        steps_used: int,
        replans_used: int,
    ) -> SessionResult:
        event_name = (
            "session.completed" if status == "completed" else "session.failed"
        )
        events.append(
            self._build_session_event(
                event_name,
                status,
                reason,
                steps_used,
                replans_used,
            )
        )
        return SessionResult(
            status=status,
            reason=reason,
            history=history,
            revisions=revisions,
            events=events,
        )

    def _execute_step(
        self, step: Step, revision: int, events: list[Event]
    ) -> tuple[Step, str | None]:
        started: Event = {
            "event": "step.started",
            "revision": revision,
            "step_id": step.id,
            "tool_name": step.tool_name,
            "args": copy.deepcopy(step.args),
            "expected_outcome": step.expected_outcome,
        }
        events.append(started)

        try:
            value = self._dispatcher.dispatch(
                step.tool_name, copy.deepcopy(step.args)
            )
        except Exception as exc:
            message = str(exc).strip() or type(exc).__name__
            executed = replace(
                step,
                result=None,
                error=message,
                _executed=True,
            )
            events.append(
                {
                    **started,
                    "event": "step.failed",
                    "error": message,
                }
            )
            return executed, message

        executed = replace(
            step,
            result=value,
            error=None,
            _executed=True,
        )
        events.append(
            {
                **started,
                "event": "step.succeeded",
                "result": value,
            }
        )
        return executed, None

    def _replan(
        self,
        goal: str,
        history: list[Step],
        last_error: str,
        old_remaining: list[Step],
        revision: int,
        events: list[Event],
    ) -> tuple[list[Step], int, PlanDiff]:
        new_plan = list(self._planner(goal, list(history), last_error))
        validate_plan(new_plan)
        next_revision = revision + 1
        diff = diff_plans(old_remaining, new_plan)
        events.append(
            {
                "event": "plan.diff",
                "revision": next_revision,
                "removed": list(diff.removed),
                "added": list(diff.added),
                "revised": list(diff.revised),
                "trigger_error": last_error,
            }
        )
        return new_plan, next_revision, diff

    def run(self, goal: str) -> SessionResult:
        history: list[Step] = []
        revisions: list[PlanDiff] = []
        events: list[Event] = []
        steps_used = 0
        replans_used = 0
        revision = 1

        plan = list(self._planner(goal, [], None))
        validate_plan(plan)

        while True:
            if not plan:
                return self._finish(
                    "failed",
                    "no_plan",
                    history,
                    revisions,
                    events,
                    steps_used,
                    replans_used,
                )

            events.append(
                {
                    "event": "plan.created",
                    "revision": revision,
                    "count": len(plan),
                    "steps": [step.to_dict() for step in plan],
                }
            )

            failed_index: int | None = None
            last_error: str | None = None

            for index, step in enumerate(plan):
                if steps_used >= self.max_steps:
                    return self._finish(
                        "failed",
                        "step_budget",
                        history,
                        revisions,
                        events,
                        steps_used,
                        replans_used,
                    )

                steps_used += 1
                executed, error = self._execute_step(step, revision, events)
                history.append(executed)
                if error is not None:
                    failed_index = index
                    last_error = error
                    break

            if failed_index is None:
                return self._finish(
                    "completed",
                    "goal_met",
                    history,
                    revisions,
                    events,
                    steps_used,
                    replans_used,
                )

            if steps_used >= self.max_steps:
                return self._finish(
                    "failed",
                    "step_budget",
                    history,
                    revisions,
                    events,
                    steps_used,
                    replans_used,
                )

            if replans_used >= self.max_replans:
                return self._finish(
                    "failed",
                    "replan_budget",
                    history,
                    revisions,
                    events,
                    steps_used,
                    replans_used,
                )

            if last_error is None:
                raise RuntimeError("internal failure without an error message")

            old_remaining = plan[failed_index:]
            plan, revision, diff = self._replan(
                goal,
                history,
                last_error,
                old_remaining,
                revision,
                events,
            )
            replans_used += 1
            revisions.append(diff)


__all__ = ["DEFAULT_MAX_REPLANS", "DEFAULT_MAX_STEPS", "PlanExecuteAgent"]
