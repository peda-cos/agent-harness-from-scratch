from __future__ import annotations

import pytest

from verification_gates import (
    BudgetGate,
    GateChain,
    GatedToolExecutor,
    WhitelistGate,
)
from verification_gates.models import ToolCall


def test_tool_call_arguments_are_isolated_snapshots() -> None:
    original = {"nested": {"items": [1, 2]}}
    call = ToolCall(1, "demo", original)
    original["nested"]["items"].append(3)  # type: ignore[index]
    assert call.arguments == {"nested": {"items": [1, 2]}}

    returned = call.arguments
    returned["nested"]["items"].append(4)  # type: ignore[index]
    assert call.arguments == {"nested": {"items": [1, 2]}}

    serialized = call.to_dict()
    serialized["arguments"]["nested"]["items"].append(5)  # type: ignore[index]
    assert call.to_dict()["arguments"] == {"nested": {"items": [1, 2]}}


def test_denied_call_still_advances_monotonic_turn() -> None:
    calls: list[ToolCall] = []

    def dispatch(call: ToolCall) -> object:
        calls.append(call)
        return "ok"

    executor = GatedToolExecutor(
        GateChain([WhitelistGate(("read_file",)), BudgetGate(100)]),
        dispatch,
        refusal_limit=5,
    )
    executor.execute(ToolCall(1, "read_file", {}))
    denied = executor.execute(ToolCall(4, "write_file", {}))
    assert denied.status == "denied"

    with pytest.raises(ValueError, match="precede"):
        executor.execute(ToolCall(2, "read_file", {}))
    assert [call.turn for call in calls] == [1]
