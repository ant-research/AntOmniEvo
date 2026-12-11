"""Generic metric extraction and aggregation."""

from datetime import datetime, timedelta

from antomnievo.model.antomnievo_data import RolloutEvalResult
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.metrics import (
    MetricSpec,
    aggregate_rollout_metrics,
    trajectory_duration,
)
from antomnievo.model.rollout_result import RolloutResult
from antomnievo.model.system_result import SystemResult
from antomnievo.model.trajectory import Span, Trajectory
from antomnievo.model.usage_stats import UsageStats


def _result(
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    latency: float | None = None,
    metrics: dict[str, float] | None = None,
) -> SystemResult:
    return SystemResult(
        trajectory=Trajectory(),
        output=RolloutResult(content="x"),
        usage=UsageStats(input_tokens=input_tokens, output_tokens=output_tokens),
        metrics=({} if latency is None else {"latency": latency}) | (metrics or {}),
    )


def test_extracts_tokens_and_eval_metrics():
    rollout = RolloutEvalResult(
        results=[_result(input_tokens=10, output_tokens=5, latency=2.0)],
        evals=[
            EvaluationResult(
                data_id="d1",
                metric_name="score",
                score=0.5,
                reason="",
                metrics={"f1": 0.4},
            )
        ],
    )

    metrics = aggregate_rollout_metrics(rollout)

    assert metrics["system.tokens"] == 15.0
    assert metrics["system.total_tokens"] == 15.0
    assert metrics["system.latency"] == 2.0
    assert metrics["eval.f1"] == 0.4


def test_custom_aggregation_strategy():
    rollout = RolloutEvalResult(
        results=[
            _result(latency=1.0),
            _result(latency=5.0),
        ],
        evals=[],
    )

    metrics = aggregate_rollout_metrics(
        rollout,
        {"system.latency": MetricSpec(name="system.latency", aggregation="max")},
    )

    assert metrics["system.latency"] == 5.0


def test_missing_metrics_are_omitted():
    rollout = RolloutEvalResult(results=[_result()], evals=[])

    metrics = aggregate_rollout_metrics(rollout)

    assert "system.latency" not in metrics
    assert metrics["system.tokens"] == 0.0


def test_trajectory_duration_uses_span_bounds():
    start = datetime(2026, 1, 1, 12, 0, 0)
    trajectory = Trajectory(
        root_span_list=[
            Span(name="root", span_type="span", start_time=start, end_time=start + timedelta(seconds=2)),
            Span(
                name="child",
                span_type="tool_call",
                start_time=start + timedelta(seconds=1),
                end_time=start + timedelta(seconds=4),
            ),
        ]
    )

    assert trajectory_duration(trajectory) == 4.0
