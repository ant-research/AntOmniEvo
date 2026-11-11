"""Optimizer wiring for the EvolutionAlgorithm.accept_candidate hook."""

from types import SimpleNamespace

import pytest

from antomnievo.evolution_algorithm.features import FeatureSpec
from antomnievo.evolution_algorithm.map_elites import MapElitesEvolutionAlgorithm
from antomnievo.interface.data_inst import DataInst
from antomnievo.model.antomnievo_data import ProposalOutcome, RolloutEvalResult
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.rollout_result import RolloutResult
from antomnievo.model.system_result import SystemResult
from antomnievo.model.trajectory import Trajectory
from antomnievo.model.usage_stats import UsageStats
from antomnievo.optimizer.optimizer import Optimizer
from antomnievo.store.candidate_store import LocalCandidateStore


def _features() -> list[FeatureSpec]:
    return [
        FeatureSpec(name="score", bins=5, value_range=(0.0, 1.0), scale="linear"),
        FeatureSpec(name="system.tokens", bins=3, value_range=(0.0, 12_000.0), scale="linear"),
        FeatureSpec(name="system.latency", bins=3, value_range=(0.0, 10.0), scale="linear"),
    ]


def _rollout(total_tokens: int, score: float = 0.8) -> RolloutEvalResult:
    return RolloutEvalResult(
        results=[
            SystemResult(
                trajectory=Trajectory(),
                output=RolloutResult(content="answer"),
                usage=UsageStats(input_tokens=total_tokens),
                metrics={"latency": 1.0},
            )
        ],
        evals=[
            EvaluationResult(data_id="q", metric_name="correctness", score=score, reason="test")
        ],
    )


def _optimizer(store: LocalCandidateStore, ea: MapElitesEvolutionAlgorithm) -> Optimizer:
    data = [DataInst(id="q", query="question", golden_answer="answer")]
    return Optimizer(
        system=SimpleNamespace(name="fake system"),
        proposer=SimpleNamespace(name="fake proposer"),
        evaluator=SimpleNamespace(name="fake evaluator"),
        evolution_algorithm=ea,
        candidate_store=store,
        train_dataset=data,
        val_dataset=data,
    )


def _seed_parent(store: LocalCandidateStore, tokens: float, score: float = 0.8) -> str:
    meta = store.create_root(state="pending")
    store.update_summary_scores(
        meta.candidate_id,
        [EvaluationResult(data_id="q", metric_name="correctness", score=score, reason="test")],
    )
    store.update_summary_metrics(
        meta.candidate_id, {"system.tokens": tokens, "system.latency": 1.0}
    )
    return meta.candidate_id


@pytest.mark.asyncio
async def test_optimizer_rejects_over_budget_child_without_reflection(tmp_path):
    store = LocalCandidateStore(str(tmp_path), cleanup_unavailable=False)
    parent_id = _seed_parent(store, tokens=100)
    child = store.create_child(parent_id, state="unavailable")
    ea = MapElitesEvolutionAlgorithm(
        store,
        features=_features(),
        constraints={"system.tokens": ("<=", 5_000)},
        seed=1,
    )
    optimizer = _optimizer(store, ea)

    accepted = await optimizer._step_challenge_parent(
        ProposalOutcome(parent_id=parent_id, new_id=child.candidate_id, proposer_duration=0.0),
        old_rollout=_rollout(100),
        new_rollout=_rollout(11_000),
        batch=[DataInst(id="q", query="question", golden_answer="answer")],
    )

    assert accepted is None
    assert store.get_meta(child.candidate_id).state == "unavailable"
