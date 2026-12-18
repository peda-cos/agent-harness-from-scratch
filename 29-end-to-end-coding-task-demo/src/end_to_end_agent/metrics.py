"""Counters, latency histograms, and Prometheus text exposition."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping

DEFAULT_LATENCY_BUCKETS = (
    5.0,
    10.0,
    25.0,
    50.0,
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
    10000.0,
)

TOOLS_CALLED_METRIC = "tools_called_total"
TOOL_LATENCY_METRIC = "tool_latency_ms"
GATE_DENIALS_METRIC = "gate_denials_total"
FrozenLabels = tuple[tuple[str, str], ...]
_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _require_valid_metric_name(name: str) -> None:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ValueError(f"invalid metric name: {name!r}")


def _freeze_histogram_labels(labels: Mapping[str, str] | None) -> FrozenLabels:
    frozen = _freeze_labels(labels)
    if any(key == "le" for key, _value in frozen):
        raise ValueError("label name 'le' is reserved for histogram buckets")
    return frozen


def _histogram_family_names(name: str) -> frozenset[str]:
    return frozenset(
        {name, f"{name}_bucket", f"{name}_count", f"{name}_sum"}
    )


def _freeze_labels(labels: Mapping[str, str] | None) -> FrozenLabels:
    if not labels:
        return ()
    pairs: list[tuple[str, str]] = []
    for key, value in labels.items():
        if not isinstance(key, str) or not _NAME_RE.fullmatch(key):
            raise ValueError(f"invalid label name: {key!r}")
        if not isinstance(value, str):
            raise TypeError(f"label value for {key!r} must be a string")
        pairs.append((key, value))
    pairs.sort()
    return tuple(pairs)


class Counter:
    def __init__(self, name: str, help_text: str = "") -> None:
        _require_valid_metric_name(name)
        self.name = name
        self.help_text = help_text
        self._values: dict[FrozenLabels, int] = {}

    def inc(
        self,
        labels: Mapping[str, str] | None = None,
        amount: int = 1,
    ) -> None:
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
            raise ValueError("counter amount must be a non-negative integer")
        key = _freeze_labels(labels)
        self._values[key] = self._values.get(key, 0) + amount

    def value(self, labels: Mapping[str, str] | None = None) -> int:
        return self._values.get(_freeze_labels(labels), 0)

    def label_sets(self) -> tuple[FrozenLabels, ...]:
        return tuple(sorted(self._values))


class Histogram:
    def __init__(
        self,
        name: str,
        help_text: str = "",
        buckets: tuple[float, ...] = DEFAULT_LATENCY_BUCKETS,
    ) -> None:
        _require_valid_metric_name(name)
        bounds: list[float] = []
        previous = -math.inf
        for raw in buckets:
            bound = float(raw)
            if not math.isfinite(bound) or bound < 0:
                raise ValueError("histogram bounds must be finite and non-negative")
            if bound <= previous:
                raise ValueError("histogram bounds must be strictly increasing")
            previous = bound
            bounds.append(bound)
        if not bounds:
            raise ValueError("histogram requires at least one bucket")
        self.name = name
        self.help_text = help_text
        self.buckets = tuple(bounds)
        self._samples: dict[FrozenLabels, list[float]] = {}

    def observe(
        self,
        value_ms: float,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        if isinstance(value_ms, bool) or not isinstance(value_ms, (int, float)):
            raise ValueError("histogram observations must be numbers")
        value = float(value_ms)
        if not math.isfinite(value) or value < 0:
            raise ValueError("histogram observations must be finite and non-negative")
        self._samples.setdefault(
            _freeze_histogram_labels(labels), []
        ).append(value)

    def samples(self, labels: Mapping[str, str] | None = None) -> tuple[float, ...]:
        return tuple(self._samples.get(_freeze_histogram_labels(labels), []))

    def count(self, labels: Mapping[str, str] | None = None) -> int:
        return len(self._samples.get(_freeze_histogram_labels(labels), []))

    def total(self, labels: Mapping[str, str] | None = None) -> float:
        return float(sum(self._samples.get(_freeze_histogram_labels(labels), [])))

    def bucket_counts(
        self,
        labels: Mapping[str, str] | None = None,
    ) -> tuple[int, ...]:
        samples = self._samples.get(_freeze_histogram_labels(labels), [])
        counts = [sum(1 for sample in samples if sample <= bound) for bound in self.buckets]
        counts.append(len(samples))
        return tuple(counts)

    def label_sets(self) -> tuple[FrozenLabels, ...]:
        return tuple(sorted(self._samples))


class MetricsRegistry:
    def __init__(self) -> None:
        self.counters: dict[str, Counter] = {}
        self.histograms: dict[str, Histogram] = {}

    def counter(self, name: str, help_text: str = "") -> Counter:
        if name in self.histograms:
            raise ValueError(f"{name!r} is already registered as a histogram")
        if any(
            name in _histogram_family_names(histogram_name)
            for histogram_name in self.histograms
        ):
            raise ValueError(
                f"{name!r} conflicts with a registered histogram family"
            )
        existing = self.counters.get(name)
        if existing is not None:
            if existing.help_text != help_text:
                raise ValueError(
                    f"{name!r} is already registered with different help text"
                )
            return existing
        counter = Counter(name, help_text)
        self.counters[name] = counter
        return counter

    def histogram(
        self,
        name: str,
        help_text: str = "",
        buckets: tuple[float, ...] = DEFAULT_LATENCY_BUCKETS,
    ) -> Histogram:
        if name in self.counters:
            raise ValueError(f"{name!r} is already registered as a counter")
        existing = self.histograms.get(name)
        if existing is not None:
            if existing.help_text != help_text:
                raise ValueError(
                    f"{name!r} is already registered with different help text"
                )
            if existing.buckets != tuple(float(bound) for bound in buckets):
                raise ValueError(
                    f"{name!r} is already registered with different buckets"
                )
            return existing
        families = _histogram_family_names(name)
        collisions = {
            family
            for family in families
            if family in self.counters
            or any(
                family in _histogram_family_names(other)
                for other in self.histograms
            )
        }
        if collisions:
            raise ValueError(
                f"{name!r} conflicts with registered metric family "
                f"{sorted(collisions)[0]!r}"
            )
        histogram = Histogram(name, help_text, buckets)
        self.histograms[name] = histogram
        return histogram


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _format_bound(bound: float) -> str:
    if bound.is_integer():
        return str(int(bound))
    return format(bound, ".17g")


def _format_prometheus_sample(
    name: str,
    labels: FrozenLabels,
    value: str,
    extra: tuple[str, str] | None = None,
) -> str:
    pairs = list(labels)
    if extra is not None:
        pairs.append(extra)
    if not pairs:
        return f"{name} {value}"
    rendered = ",".join(
        f'{key}="{_escape_label_value(label_value)}"'
        for key, label_value in pairs
    )
    return f"{name}{{{rendered}}} {value}"


def _metric_header(
    name: str, help_text: str, metric_type: str
) -> list[str]:
    lines: list[str] = []
    if help_text:
        lines.append(f"# HELP {name} {_escape_help(help_text)}")
    lines.append(f"# TYPE {name} {metric_type}")
    return lines


def _render_counter_family(name: str, counter: Counter) -> str | None:
    label_sets = counter.label_sets()
    if not label_sets:
        return None
    lines = _metric_header(name, counter.help_text, "counter")
    for labels in label_sets:
        lines.append(
            _format_prometheus_sample(
                name, labels, str(counter.value(dict(labels)))
            )
        )
    return "\n".join(lines)


def _render_histogram_family(
    name: str, histogram: Histogram
) -> str | None:
    label_sets = histogram.label_sets()
    if not label_sets:
        return None
    lines = _metric_header(name, histogram.help_text, "histogram")
    for labels in label_sets:
        values = dict(labels)
        counts = histogram.bucket_counts(values)
        for bound, count in zip(histogram.buckets, counts[:-1]):
            lines.append(
                _format_prometheus_sample(
                    f"{name}_bucket",
                    labels,
                    str(count),
                    ("le", _format_bound(bound)),
                )
            )
        lines.append(
            _format_prometheus_sample(
                f"{name}_bucket",
                labels,
                str(counts[-1]),
                ("le", "+Inf"),
            )
        )
        lines.append(
            _format_prometheus_sample(
                f"{name}_sum",
                labels,
                format(histogram.total(values), ".17g"),
            )
        )
        lines.append(
            _format_prometheus_sample(
                f"{name}_count", labels, str(histogram.count(values))
            )
        )
    return "\n".join(lines)


def prometheus_exposition(registry: MetricsRegistry) -> str:
    families: list[str] = []
    for name in sorted(registry.counters):
        family = _render_counter_family(name, registry.counters[name])
        if family is not None:
            families.append(family)
    for name in sorted(registry.histograms):
        family = _render_histogram_family(name, registry.histograms[name])
        if family is not None:
            families.append(family)
    if not families:
        return ""
    return "\n\n".join(families) + "\n"


__all__ = [
    "Counter",
    "DEFAULT_LATENCY_BUCKETS",
    "FrozenLabels",
    "Histogram",
    "MetricsRegistry",
    "prometheus_exposition",
]
