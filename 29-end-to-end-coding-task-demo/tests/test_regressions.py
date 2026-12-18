from __future__ import annotations

from pathlib import Path

import pytest

from end_to_end_agent import (
    CodingAgentPolicy,
    GateContext,
    MetricsRegistry,
    ObservationLedger,
    PathGate,
    Repo,
    RunLimits,
    Sandbox,
    ToolCall,
    TRUNCATION_MARKER,
    AgentRun,
)

MODULE_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = MODULE_ROOT / "fixture_repo"
BUGGY_SOURCE = (FIXTURE_ROOT / "src" / "fizz.py").read_text(encoding="utf-8")
EXPECTED_SOURCE = (FIXTURE_ROOT / "expected" / "src" / "fizz.py").read_text(
    encoding="utf-8"
)


def _drive_to_inspect(policy: CodingAgentPolicy) -> ToolCall:
    survey = policy.next_call(1)
    assert survey is not None
    policy.observe(survey, "src/fizz.py\n", 0)
    run_tests = policy.next_call(2)
    assert run_tests is not None
    policy.observe(
        run_tests,
        "fizzbuzz(15) must end with 'FizzBuzz'",
        1,
    )
    inspect = policy.next_call(3)
    assert inspect is not None
    return inspect


def test_write_encoding_failure_preserves_existing_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    target = root / "src" / "fizz.py"
    target.write_bytes(b"original\n")
    sandbox = Sandbox(root, RunLimits())
    result = sandbox.execute(
        ToolCall(1, "write_file", {"path": "src/fizz.py", "content": "\ud800"})
    )
    assert result.exit_code != 0
    assert target.read_bytes() == b"original\n"


def test_read_output_is_capped_by_utf8_bytes(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src" / "big.txt").write_text("😀" * 20_000, encoding="utf-8")
    sandbox = Sandbox(root, RunLimits(max_output_bytes=4096))
    result = sandbox.execute(ToolCall(1, "read_file", {"path": "src/big.txt"}))
    assert result.exit_code == 0
    assert len(result.output.encode("utf-8")) <= 4096
    assert TRUNCATION_MARKER in result.output


def test_run_tests_capture_is_bounded(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_noisy.py").write_text(
        "import unittest\n"
        "class Noisy(unittest.TestCase):\n"
        "    def test_noise(self):\n"
        "        print('x' * 2_000_000)\n",
        encoding="utf-8",
    )
    sandbox = Sandbox(root, RunLimits(max_output_bytes=1024))
    result = sandbox.execute(ToolCall(1, "run_tests", {}))
    assert result.exit_code == 0
    assert len(result.output.encode("utf-8")) <= 1024
    assert TRUNCATION_MARKER in result.output


def test_policy_refuses_truncated_source_before_write() -> None:
    for observation in (
        BUGGY_SOURCE + TRUNCATION_MARKER,
        BUGGY_SOURCE[:20],
    ):
        policy = CodingAgentPolicy()
        call = _drive_to_inspect(policy)
        policy.observe(call, observation, 0)
        assert policy.state == "FAILURE"
        assert policy.failure_reason is not None
        assert "truncated" in policy.failure_reason
        assert policy.next_call(4) is None


def test_exact_step_budget_is_accepted_by_evaluation(tmp_path: Path) -> None:
    with Repo(FIXTURE_ROOT) as repo:
        report = AgentRun(
            repo,
            limits=RunLimits(max_steps=5),
            trace_path=tmp_path / "trace.jsonl",
        ).run()
    assert report.policy_success
    assert report.success
    assert report.eval_report is not None
    assert report.eval_report.passed


class _ThreeStepPolicy:
    def __init__(self, expected: str) -> None:
        self._expected = expected
        self._state = "READ"
        self._failure_reason: str | None = None

    @property
    def state(self) -> str:
        return self._state

    @property
    def done(self) -> bool:
        return self._state in {"SUCCESS", "FAILURE"}

    @property
    def failure_reason(self) -> str | None:
        return self._failure_reason

    def next_call(self, step: int) -> ToolCall | None:
        if self.done:
            return None
        if self._state == "READ":
            return ToolCall(step, "read_file", {"path": "src/fizz.py"})
        if self._state == "WRITE":
            return ToolCall(
                step,
                "write_file",
                {"path": "src/fizz.py", "content": self._expected},
            )
        if self._state == "TEST":
            return ToolCall(step, "run_tests", {})
        return None

    def observe(
        self, call: ToolCall, observation: str, exit_code: int | None
    ) -> None:
        if self._state == "READ" and exit_code == 0:
            self._state = "WRITE"
        elif self._state == "WRITE" and exit_code == 0:
            self._state = "TEST"
        elif self._state == "TEST":
            if exit_code == 0:
                self._state = "SUCCESS"
            else:
                self._state = "FAILURE"
                self._failure_reason = "tests failed"


def test_alternative_policy_is_not_bound_to_default_metric_counts(
    tmp_path: Path,
) -> None:
    with Repo(FIXTURE_ROOT) as repo:
        policy = _ThreeStepPolicy(EXPECTED_SOURCE)
        report = AgentRun(
            repo,
            policy=policy,
            limits=RunLimits(),
            trace_path=tmp_path / "trace.jsonl",
        ).run()
    assert report.policy_success
    assert report.success
    assert report.step_count == 3


def test_path_gate_rejects_extra_run_tests_arguments(tmp_path: Path) -> None:
    gate = PathGate(str(tmp_path))
    decision = gate.evaluate(
        ToolCall(1, "run_tests", {"command": "echo nope"}),
        GateContext(ObservationLedger(), RunLimits()),
    )
    assert decision.allow is False
    assert decision.gate_name == "path"


class _BadArgumentPolicy:
    @property
    def state(self) -> str:
        return "SURVEY"

    @property
    def done(self) -> bool:
        return False

    @property
    def failure_reason(self) -> str | None:
        return None

    def next_call(self, step: int) -> ToolCall:
        return ToolCall(step, "run_tests", {"command": "echo nope"})

    def observe(
        self, call: ToolCall, observation: str, exit_code: int | None
    ) -> None:
        raise AssertionError("denied call must not be observed")


def test_agent_run_counts_extra_arguments_as_gate_denial(
    tmp_path: Path,
) -> None:
    with Repo(FIXTURE_ROOT) as repo:
        report = AgentRun(
            repo,
            policy=_BadArgumentPolicy(),
            trace_path=tmp_path / "trace.jsonl",
        ).run()
    assert report.gate_denials == 1
    assert report.steps[0].status == "gate_denied"
    assert report.steps[0].decision.gate_name == "path"
    assert report.metrics.counters["gate_denials_total"].value(
        {"gate": "path"}
    ) == 1


def test_histogram_rejects_reserved_le_label() -> None:
    registry = MetricsRegistry()
    histogram = registry.histogram("latency_ms")
    with pytest.raises(ValueError, match="reserved"):
        histogram.observe(1, {"le": "caller"})


def test_histogram_family_collisions_are_rejected() -> None:
    registry = MetricsRegistry()
    registry.counter("latency_ms_count").inc()
    with pytest.raises(ValueError, match="conflict"):
        registry.histogram("latency_ms")

    other = MetricsRegistry()
    other.histogram("latency_ms").observe(1)
    with pytest.raises(ValueError, match="conflict"):
        other.counter("latency_ms_bucket")
