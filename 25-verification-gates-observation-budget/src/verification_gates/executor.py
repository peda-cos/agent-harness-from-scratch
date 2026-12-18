"""Budget-aware dispatch: gate, run, clip, record, and count refusals."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, TypeAlias

from .chain import ChainResult, GateChain
from .gates import GateContext, ObservationBudgetGate
from .ledger import ObservationLedger
from .models import GateDecision, Observation, ToolCall
from .tokens import clip_text, estimate_tokens

Dispatcher: TypeAlias = Callable[[ToolCall], object]
ExecutionStatus: TypeAlias = Literal["allowed", "truncated", "denied"]


@dataclass(frozen=True, slots=True)
class Execution:
    """One tool-call attempt and its structured, content-free outcome."""

    call: ToolCall
    decision: GateDecision
    evaluations: tuple[GateDecision, ...]
    output: str | None
    observation: Observation | None
    original_tokens: int
    refusal_count: int
    closed: bool

    @property
    def status(self) -> ExecutionStatus:
        if not self.decision.allow:
            return "denied"
        if self.observation is not None and self.observation.truncated:
            return "truncated"
        return "allowed"

    @property
    def refusal_message(self) -> str | None:
        if self.decision.allow:
            return None
        return (
            f"tool call '{self.call.name}' denied by "
            f"{self.decision.gate_name}: {self.decision.reason}"
        )

    @property
    def omitted_tokens(self) -> int:
        if self.observation is None:
            return self.original_tokens
        return self.original_tokens - self.observation.tokens

    def to_dict(self) -> dict[str, object]:
        omitted = self.omitted_tokens
        return {
            "tool": self.call.name,
            "turn": self.call.turn,
            "status": self.status,
            "decision": self.decision.to_dict(),
            "evaluations": [
                decision.to_dict() for decision in self.evaluations
            ],
            "observation": (
                self.observation.to_dict()
                if self.observation is not None
                else None
            ),
            "original_tokens": self.original_tokens,
            "omitted_tokens": omitted,
            "refusal_count": self.refusal_count,
            "closed": self.closed,
        }


class GatedToolExecutor:
    """The harness seam: evaluate the chain, dispatch on allow, record on success."""

    def __init__(
        self,
        chain: GateChain,
        dispatcher: Dispatcher,
        *,
        refusal_limit: int = 3,
        ledger: ObservationLedger | None = None,
    ) -> None:
        if isinstance(refusal_limit, bool) or not isinstance(refusal_limit, int):
            raise ValueError("refusal_limit must be an integer")
        if refusal_limit < 1:
            raise ValueError("refusal_limit must be at least 1")
        if not callable(dispatcher):
            raise TypeError("dispatcher must be callable")

        budget_gates = [
            gate
            for gate in chain.gates
            if isinstance(gate, ObservationBudgetGate)
        ]
        if len(budget_gates) != 1:
            raise ValueError(
                "executor requires exactly one BudgetGate in the chain"
            )

        self._chain = chain
        self._dispatcher = dispatcher
        self._budget_gate: ObservationBudgetGate = budget_gates[0]
        self._refusal_limit = refusal_limit
        self._ledger = ledger if ledger is not None else ObservationLedger()
        self._refusal_count = 0
        self._original_tokens = 0
        self._last_turn: int | None = None

    @property
    def ledger(self) -> ObservationLedger:
        return self._ledger

    @property
    def max_observation_tokens(self) -> int:
        return self._budget_gate.limit

    @property
    def refusal_count(self) -> int:
        return self._refusal_count

    @property
    def closed(self) -> bool:
        return self._refusal_count >= self._refusal_limit

    @property
    def original_tokens(self) -> int:
        return self._original_tokens

    @property
    def omitted_tokens(self) -> int:
        return self._original_tokens - self._ledger.cumulative()

    def execute(self, call: ToolCall) -> Execution:
        if self.closed:
            decision = GateDecision.deny(
                "harness",
                (
                    f"refusal limit reached: {self._refusal_count}/"
                    f"{self._refusal_limit}"
                ),
            )
            return self._build_execution(
                call,
                decision,
                (),
                output=None,
                observation=None,
                original_tokens=0,
            )

        self._validate_and_record_turn(call.turn)
        result = self._chain.review(call, GateContext(self._ledger))
        if not result.decision.allow:
            return self._denied_execution(call, result)
        return self._run_allowed(call, result)

    def _validate_and_record_turn(self, turn: int) -> None:
        if self._last_turn is not None and turn < self._last_turn:
            raise ValueError(
                "call turn cannot precede the latest executed turn"
            )
        self._last_turn = turn
        last_turn = self._ledger.last_turn
        if last_turn is not None and turn < last_turn:
            raise ValueError(
                "call turn cannot precede the latest observation"
            )

    def _denied_execution(
        self, call: ToolCall, result: ChainResult
    ) -> Execution:
        self._refusal_count += 1
        return self._build_execution(
            call,
            result.decision,
            result.evaluations,
            output=None,
            observation=None,
            original_tokens=0,
        )

    def _run_allowed(self, call: ToolCall, result: ChainResult) -> Execution:
        raw = self._dispatcher(call)
        text = _serialize_output(raw)
        original = estimate_tokens(text)
        remaining = self._budget_gate.limit - self._ledger.cumulative()
        clipped, truncated = clip_text(text, remaining)
        observed = estimate_tokens(clipped)
        observation = self._ledger.record(
            call.turn,
            call.name,
            observed,
            truncated=truncated,
        )
        self._original_tokens += original
        return self._build_execution(
            call,
            result.decision,
            result.evaluations,
            output=clipped,
            observation=observation,
            original_tokens=original,
        )

    def _build_execution(
        self,
        call: ToolCall,
        decision: GateDecision,
        evaluations: tuple[GateDecision, ...],
        *,
        output: str | None,
        observation: Observation | None,
        original_tokens: int,
    ) -> Execution:
        return Execution(
            call=call,
            decision=decision,
            evaluations=evaluations,
            output=output,
            observation=observation,
            original_tokens=original_tokens,
            refusal_count=self._refusal_count,
            closed=self.closed,
        )


def _serialize_output(value: object) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise TypeError(
            "tool results must be strings or JSON-serializable values"
        ) from exc


__all__ = ["Dispatcher", "Execution", "GatedToolExecutor"]
