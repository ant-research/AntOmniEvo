"""AppWorldLatencyPenaltyEvaluator: score rescoring and prompt criteria."""

import asyncio
from datetime import datetime, timedelta

import pytest

from antomnievo.evaluator.appworld.appworld_evaluator import AppWorldEvaluator
from antomnievo.evaluator.appworld.appworld_latency_evaluator import (
    AppWorldLatencyPenaltyEvaluator,
)
from antomnievo.interface.data_inst import DataInst
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.rollout_result import RolloutResult
from antomnievo.model.system_result import SystemResult
from antomnievo.model.trajectory import Span, Trajectory


def _evaluator(**kwargs) -> AppWorldLatencyPenaltyEvaluator:
    return AppWorldLatencyPenaltyEvaluator(
        appworld_python="python",
        appworld_root="/tmp/appworld",
        concurrency=1,
        **kwargs,
    )


def _result(task_id: str, latency_seconds: float | None) -> SystemResult:
    if latency_seconds is None:
        trajectory = Trajectory()
    else:
        start = datetime(2026, 1, 1, 12, 0, 0)
        trajectory = Trajectory(
            root_span_list=[
                Span(
                    name="step",
                    span_type="model",
                    start_time=start,
                    end_time=start + timedelta(seconds=latency_seconds),
                )
            ]
        )
    return SystemResult(trajectory=trajectory, output=RolloutResult(content="answer"))


_TIERS = ((1.0, 0.0), (2.0, 0.10), (4.0, 0.35), (8.0, 1.0))


def test_tiered_penalty_curve():
    """Convex tiered penalty: comfortable tier free, steeper tiers later,
    zero beyond the last tier, never negative."""
    evaluator = _evaluator(latency_budget_seconds=100.0, penalty_tiers=_TIERS)

    # Comfortable tier: exactly free at and below the budget.
    assert evaluator._penalized_score(1.0, 0.0)[0] == 1.0
    assert evaluator._penalized_score(1.0, 50.0)[0] == 1.0
    assert evaluator._penalized_score(1.0, 100.0)[0] == 1.0

    # Tier 2 (100-200s): linear 1.0 -> 0.90.
    assert evaluator._penalized_score(1.0, 150.0)[0] == pytest.approx(0.95)

    # Tier 3 (200-400s): linear 0.90 -> 0.65.
    assert evaluator._penalized_score(1.0, 300.0)[0] == pytest.approx(0.775)

    # Tier 4 (400-800s): linear 0.65 -> 0.00 — the last tier ends AT zero.
    assert evaluator._penalized_score(1.0, 600.0)[0] == pytest.approx(0.325)

    # Beyond the last tier (800s): zero, never negative; ratio unclamped.
    final, penalty, ratio = evaluator._penalized_score(1.0, 1000.0)
    assert final == 0.0
    assert penalty == 1.0
    assert ratio == pytest.approx(10.0)  # diagnostic only

    # Convexity: losing the same 100s hurts more in later tiers.
    drop_tier2 = evaluator._penalized_score(1.0, 100.0)[0] - evaluator._penalized_score(1.0, 200.0)[0]
    drop_tier3 = evaluator._penalized_score(1.0, 200.0)[0] - evaluator._penalized_score(1.0, 300.0)[0]
    assert drop_tier3 > drop_tier2

    assert evaluator._penalized_score(1.0, None) == (1.0, 0.0, 0.0)


def test_failed_tasks_stay_zero_regardless_of_latency():
    evaluator = _evaluator(latency_budget_seconds=100.0, penalty_tiers=_TIERS)

    failed_score, failed_penalty, failed_ratio = evaluator._penalized_score(0.0, 10.0)
    assert failed_score == 0.0
    assert failed_penalty == 0.0
    assert failed_ratio == pytest.approx(0.1)  # still reported for diagnostics


def test_evaluate_batch_rescores_with_latency(monkeypatch):
    async def fake_base_evaluate(self, data_list, system_results, **kwargs):
        return [
            EvaluationResult(
                data_id=inst.id,
                metric_name="AppWorldGoalCompletion",
                score=1.0 if inst.id == "t1" else 0.0,
                reason="base",
            )
            for inst in data_list
        ]

    monkeypatch.setattr(AppWorldEvaluator, "evaluate_batch", fake_base_evaluate)
    evaluator = _evaluator(latency_budget_seconds=100.0, penalty_tiers=_TIERS)

    data_list = [
        DataInst(id="t1", query="q1", golden_answer="a1"),
        DataInst(id="t2", query="q2", golden_answer="a2"),
    ]
    # t1: 150s -> tier 2, penalty 0.05. t2: failed and slow.
    system_results = [_result("t1", 150.0), _result("t2", 300.0)]

    results = asyncio.run(evaluator.evaluate_batch(data_list, system_results))

    assert results[0].score == pytest.approx(0.95)
    assert results[1].score == 0.0
    # system.latency is the System channel's job, not the evaluator's —
    # writing it here would surface as the confusing "eval.system.latency".
    assert "system.latency" not in results[0].metrics
    assert results[0].metrics["eval.accuracy"] == 1.0
    assert results[0].metrics["eval.latency_penalty"] == pytest.approx(0.05)
    assert results[0].metrics["eval.latency_ratio"] == pytest.approx(1.5)
    assert "final=0.950" in results[0].reason

    # Failed task: zero score and zero penalty even though it was slow.
    assert results[1].metrics["eval.latency_penalty"] == 0.0
    assert results[1].metrics["eval.latency_ratio"] == pytest.approx(3.0)  # unclamped
    assert "penalty=0.000" in results[1].reason


def test_missing_latency_has_no_penalty(monkeypatch):
    async def fake_base_evaluate(self, data_list, system_results, **kwargs):
        return [
            EvaluationResult(
                data_id=inst.id,
                metric_name="AppWorldGoalCompletion",
                score=1.0,
                reason="base",
            )
            for inst in data_list
        ]

    monkeypatch.setattr(AppWorldEvaluator, "evaluate_batch", fake_base_evaluate)
    evaluator = _evaluator(latency_budget_seconds=100.0, penalty_tiers=_TIERS)

    data_list = [DataInst(id="t1", query="q", golden_answer="a")]
    results = asyncio.run(
        evaluator.evaluate_batch(data_list, [_result("t1", None)])
    )

    assert results[0].score == 1.0
    assert "system.latency" not in results[0].metrics
    assert results[0].metrics["eval.latency_penalty"] == 0.0


def test_scoring_criteria_includes_penalty_formula():
    criteria = _evaluator(
        latency_budget_seconds=120.0, penalty_tiers=_TIERS
    ).scoring_criteria()

    assert "Latency Penalty" in criteria
    assert "penalty(latency)" in criteria
    # Absolute-second tier boundaries are rendered for the proposer.
    assert "120s" in criteria
    assert "960s" in criteria
    assert "comfortable tier" in criteria


def test_invalid_config_is_rejected():
    with pytest.raises(ValueError):
        _evaluator(latency_budget_seconds=0.0)
    # Tiers must start with a zero-penalty comfortable tier.
    with pytest.raises(ValueError):
        _evaluator(penalty_tiers=((1.0, 0.1), (2.0, 0.2)))
    # Multiples and penalties must be strictly increasing.
    with pytest.raises(ValueError):
        _evaluator(penalty_tiers=((1.0, 0.0), (1.0, 0.2)))
    with pytest.raises(ValueError):
        _evaluator(penalty_tiers=((1.0, 0.0), (2.0, 0.2), (4.0, 0.1)))
    # Last penalty must be exactly 1.0 (the continuous zero point).
    with pytest.raises(ValueError):
        _evaluator(penalty_tiers=((1.0, 0.0), (2.0, 0.7)))
    with pytest.raises(ValueError):
        _evaluator(penalty_tiers=((1.0, 0.0),))
