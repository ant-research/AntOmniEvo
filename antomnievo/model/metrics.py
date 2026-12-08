"""Generic per-candidate metric extraction and aggregation.

Metrics are a free-form numeric channel, not tied to any evolution algorithm:

- ``System`` implementations may report ``SystemResult.metrics`` (e.g. tool calls,
  custom cost counters).
- ``Evaluator`` implementations may report ``EvaluationResult.metrics`` (e.g. f1,
  rubric scores).
- The optimizer always derives two built-in system metrics from what every run
  already carries: ``system.tokens`` (from ``UsageStats``) and
  ``system.latency`` (from ``SystemResult.metrics`` when provided, otherwise from
  the trajectory span timestamps).

The optimizer aggregates these into ``CandidateSummary.metrics``; consumers
(``EvolutionAlgorithm``, the visualizer, analysis tooling) read that flat map.

Key convention: ``<source>.<name>``. System-reported keys are qualified with
``system.``, evaluator-reported keys with ``eval.``, unless the producer already
used the prefix.

NAMING MAP — the call chain is one rollout at a time:

    extract_run_metrics(result)            ONE run -> flat metric dict
    aggregate_metric_values(per_run, ...)  N run dicts -> one candidate dict
    aggregate_rollout_metrics(rollout)     sugar: pairs results+evals, then
                                           calls the two functions above

``MetricSpec`` only chooses the combiner per key (mean/sum/max/min/last). It is
metadata, not a filter: `split` documents which run set the value summarizes.
"""

from __future__ import annotations

import logging
from typing import Literal

from pydantic import BaseModel, Field

from antomnievo.model.antomnievo_data import RolloutEvalResult
from antomnievo.model.system_result import SystemResult
from antomnievo.model.trajectory import Span, Trajectory

logger = logging.getLogger(__name__)

MetricAggregation = Literal["mean", "sum", "max", "min", "last"]


class MetricSpec(BaseModel):
    """How one metric is aggregated across a candidate's runs.

    ``split`` is documentation for producers/readers (which run set the value is
    meant to summarize); the aggregation function itself is split-agnostic and is
    called with whichever rollout the caller passes in.
    """

    name: str = Field(description="Final metric key, e.g. 'system.tokens'.")
    aggregation: MetricAggregation = Field(
        default="mean",
        description="How to combine per-run values: mean / sum / max / min / last.",
    )
    split: Literal["train", "val"] = Field(
        default="val",
        description="Which run split this metric is intended to summarize.",
    )
    unit: str | None = Field(default=None, description="Optional display unit, e.g. 'token' or 's'.")
    description: str | None = Field(default=None, description="Optional human-readable description.")


DEFAULT_METRIC_SPECS: dict[str, MetricSpec] = {
    "system.tokens": MetricSpec(
        name="system.tokens",
        aggregation="mean",
        split="val",
        unit="token",
        description="Mean input+output tokens per run (matches Budget token accounting).",
    ),
    "system.total_tokens": MetricSpec(
        name="system.total_tokens",
        aggregation="mean",
        split="val",
        unit="token",
        description="Mean total tokens per run, including cache creation/read tokens.",
    ),
    "system.latency": MetricSpec(
        name="system.latency",
        aggregation="mean",
        split="val",
        unit="s",
        description="Mean wall-clock seconds per run.",
    ),
}


def _qualify(prefix: str, key: str) -> str:
    """Namespace a producer key (``tokens`` -> ``system.tokens``) exactly once."""
    if key.startswith(f"{prefix}."):
        return key
    return f"{prefix}.{key}"


def trajectory_duration(trajectory: Trajectory) -> float | None:
    """Wall-clock duration of a trajectory: max(end) - min(start) across spans.

    Returns None when no span carries an end time. This is a fallback for systems
    that do not report ``system.latency`` explicitly.
    """
    starts: list = []
    ends: list = []

    def walk(span: Span) -> None:
        starts.append(span.start_time)
        if span.end_time is not None:
            ends.append(span.end_time)
        for child in span.children:
            walk(child)

    for root in trajectory.root_span_list:
        walk(root)
    if not starts or not ends:
        return None
    return max(0.0, (max(ends) - min(starts)).total_seconds())


def extract_run_metrics(result: SystemResult) -> dict[str, float]:
    """One run -> flat metric dict.

    Sources, in order:
      1. producer-reported ``SystemResult.metrics`` (keys qualified ``system.``)
      2. ``system.tokens`` / ``system.total_tokens`` from ``UsageStats``
      3. ``system.latency`` from an explicit metric, else trajectory span bounds

    Missing values are omitted, never defaulted to 0 — the optimizer's latency
    fallback (batch wall time / item count) fills latency when the system cannot
    report it.
    """
    metrics: dict[str, float] = {}
    for key, value in (result.metrics or {}).items():
        try:
            metrics[_qualify("system", key)] = float(value)
        except (TypeError, ValueError):
            logger.warning("Ignoring non-numeric system metric %s=%r", key, value)

    usage = result.usage
    if usage is not None:
        metrics.setdefault("system.tokens", float(usage.input_tokens + usage.output_tokens))
        metrics.setdefault(
            "system.total_tokens",
            float(
                usage.input_tokens
                + usage.output_tokens
                + usage.cache_creation_input_tokens
                + usage.cache_read_input_tokens
            ),
        )

    if "system.latency" not in metrics:
        duration = trajectory_duration(result.trajectory)
        if duration is not None:
            metrics["system.latency"] = duration
    return metrics


def _aggregate(values: list[float], aggregation: MetricAggregation) -> float:
    """Apply one MetricSpec combiner; empty input returns 0.0."""
    if not values:
        return 0.0
    if aggregation == "sum":
        return float(sum(values))
    if aggregation == "max":
        return float(max(values))
    if aggregation == "min":
        return float(min(values))
    if aggregation == "last":
        return float(values[-1])
    return float(sum(values) / len(values))


def aggregate_metric_values(
    per_run: list[dict[str, float]],
    specs: dict[str, MetricSpec] | None = None,
) -> dict[str, float]:
    """Combine per-run metric maps into one candidate-level map.

    Every key seen in any run is kept. Keys without an explicit spec use
    ``mean``. Keys absent from a given run simply contribute no value (they do
    not count as zero), so a metric recorded by only some runs still aggregates
    over the runs that have it.
    """
    merged_specs = {**DEFAULT_METRIC_SPECS, **(specs or {})}
    values: dict[str, list[float]] = {}
    for run_metrics in per_run:
        for key, value in run_metrics.items():
            values.setdefault(key, []).append(value)

    aggregated: dict[str, float] = {}
    for key, vals in values.items():
        spec = merged_specs.get(key)
        aggregated[key] = _aggregate(vals, spec.aggregation if spec else "mean")
    return aggregated


def aggregate_rollout_metrics(
    rollout: RolloutEvalResult,
    specs: dict[str, MetricSpec] | None = None,
) -> dict[str, float]:
    """Aggregate one rollout's system + evaluator metrics into a candidate map.

    This is the function the Optimizer calls — both for a training batch (in
    ``accept_candidate``) and for the validation set (before writing
    ``CandidateSummary.metrics``). ``rollout.results`` and ``rollout.evals`` are
    parallel lists; evaluator metrics are paired by index.
    """
    per_run: list[dict[str, float]] = []
    for idx, result in enumerate(rollout.results):
        run_metrics = extract_run_metrics(result)
        if idx < len(rollout.evals):
            for key, value in (rollout.evals[idx].metrics or {}).items():
                try:
                    run_metrics[_qualify("eval", key)] = float(value)
                except (TypeError, ValueError):
                    logger.warning("Ignoring non-numeric evaluator metric %s=%r", key, value)
        per_run.append(run_metrics)
    return aggregate_metric_values(per_run, specs)
