from __future__ import annotations

import pytest

from otel_observability import (
    GenAISpan,
    MetricsRegistry,
    SpanBuilder,
    prometheus_exposition,
)


class _Exporter:
    def __init__(self) -> None:
        self.spans: list[GenAISpan] = []

    def export(self, span: GenAISpan) -> bool:
        self.spans.append(span)
        return True


def test_histogram_rejects_reserved_le_label() -> None:
    registry = MetricsRegistry()
    histogram = registry.histogram("latency_ms")
    with pytest.raises(ValueError, match="reserved"):
        histogram.observe(1, {"le": "caller"})


def test_histogram_derived_families_cannot_collide_with_counters() -> None:
    registry = MetricsRegistry()
    registry.counter("latency_ms_count").inc()
    with pytest.raises(ValueError, match="conflict"):
        registry.histogram("latency_ms")

    other = MetricsRegistry()
    other.histogram("latency_ms").observe(1)
    with pytest.raises(ValueError, match="conflict"):
        other.counter("latency_ms_bucket")


def test_counter_rejects_fractional_or_boolean_amounts() -> None:
    registry = MetricsRegistry()
    counter = registry.counter("calls_total")
    with pytest.raises(ValueError, match="non-negative"):
        counter.inc(amount=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-negative"):
        counter.inc(amount=True)


def test_explicit_trace_and_parent_ids_are_validated() -> None:
    exporter = _Exporter()
    with pytest.raises(ValueError):
        SpanBuilder(exporter, trace_id="0" * 32)
    with pytest.raises(ValueError):
        SpanBuilder(exporter, trace_id="not-a-trace")

    builder = SpanBuilder(exporter, trace_id="a" * 32)
    with pytest.raises(ValueError):
        with builder.span("bad-parent", parent="0" * 16):
            pass
    with pytest.raises(ValueError):
        with builder.span("bad-parent", parent="xyz"):
            pass
    with builder.span("child", parent="0123456789abcdef"):
        pass
    assert exporter.spans[-1].parent_span_id == "0123456789abcdef"
    assert exporter.spans[-1].trace_id == "a" * 32
