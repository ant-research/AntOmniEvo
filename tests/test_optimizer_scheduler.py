"""Scheduler must re-check the token budget after waiting on the slot semaphore.

The budget check sits *after* ``slot_sem.acquire()`` on purpose: with
``num_proposals > 1`` a loop iteration can wait on the semaphore while a
running slot exhausts the budget, and a pre-acquire check would miss that
and open new work anyway. These tests pin that behavior so the check cannot
silently move back above the acquire.
"""

import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from antomnievo.evolution_algorithm.pareto_frontier import ParetoFrontierEvolutionAlgorithm
from antomnievo.interface.data_inst import DataInst
from antomnievo.model.antomnievo_data import ProposalResult, RolloutEvalResult
from antomnievo.model.budget import Budget
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.rollout_result import RolloutResult
from antomnievo.model.system_result import SystemResult
from antomnievo.model.trajectory import Trajectory
from antomnievo.model.usage_stats import UsageStats
from antomnievo.optimizer.optimizer import Optimizer
from antomnievo.store.candidate_store import LocalCandidateStore


def _rollout(system_tokens: int, scores=(0.5, 0.5)) -> RolloutEvalResult:
    return RolloutEvalResult(
        results=[SystemResult(
            trajectory=Trajectory(), output=RolloutResult(content="answer"),
            usage=UsageStats(input_tokens=system_tokens),
        ) for _ in scores],
        evals=[EvaluationResult(data_id=q, metric_name="correctness", score=s, reason="test")
               for q, s in zip(_QUESTIONS, scores, strict=True)],
    )


_QUESTIONS = ["q1", "q2"]


def _optimizer(store: LocalCandidateStore, budget: Budget, **kwargs) -> Optimizer:
    data = [DataInst(id=q, query="question", golden_answer="answer") for q in _QUESTIONS]
    proposer = SimpleNamespace(
        name="fake proposer",
        propose=AsyncMock(return_value=ProposalResult(success=True)),
        reflect=AsyncMock(return_value=ProposalResult()),
    )
    return Optimizer(
        system=SimpleNamespace(name="fake system"), proposer=proposer,
        evaluator=SimpleNamespace(name="fake evaluator"),
        evolution_algorithm=ParetoFrontierEvolutionAlgorithm(store), candidate_store=store,
        train_dataset=data, val_dataset=data, budget=budget, **kwargs,
    )


def _seed_scored_candidates(store: LocalCandidateStore, score_vectors: list[list[float]]) -> None:
    """Create scored pending candidates from per-question score vectors.

    The vectors must be mutually non-dominating AND not dominated by the root
    baseline — eliminate() runs at bootstrap now, so a dominated or tied seed
    is retired before the scheduler ever gets to pick it.
    """
    for scores in score_vectors:
        meta = store.create_root(state="pending")
        store.update_summary_scores(meta.candidate_id, [
            EvaluationResult(data_id=q, metric_name="correctness", score=s, reason="test")
            for q, s in zip(_QUESTIONS, scores, strict=True)
        ])


@pytest.mark.asyncio
async def test_waiting_slot_rechecks_budget_after_acquire():
    # 3 selectable candidates (root baseline [0.5,0.5] + seeds [0.9,0.1] and
    # [0.1,0.9]), 2 permits: iteration 3 blocks on the semaphore while slots A
    # and B run. Each slot accumulates its rollouts' usage (>= 2 x 60 = 120 >=
    # max_tokens) at slot end, so whichever finishes first exhausts the budget;
    # iteration 3 must then abort instead of opening a third slot. Propose
    # count == 2 proves no third slot opened.
    tmp = tempfile.mkdtemp()
    store = LocalCandidateStore(tmp)
    opt = _optimizer(store, Budget(max_tokens=100, max_iterations=10), num_proposals=2)
    opt._run_and_evaluate = AsyncMock(return_value=_rollout(system_tokens=60))
    _seed_scored_candidates(store, [[0.9, 0.1], [0.1, 0.9]])

    await opt.optimize()

    assert opt.proposer.propose.await_count == 2
    assert opt.statistics.current_iteration == 2


# ── multi-root bootstrap ─────────────────────────────────────────────────────
# _bootstrap_roots is exercised directly: the loop itself is root-count
# agnostic (MAP-Elites / Pareto select over the pending pool), so these tests
# pin the seeding, matching, and crash-resume semantics without waiting on
# scheduler plumbing.

def _seed_dir(base: str, name: str) -> str:
    d = os.path.join(base, f"seed-{name}")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "artifact.txt"), "w") as f:
        f.write(name)
    return d


def _multi_root_optimizer(store, budget, dirs, **kwargs) -> Optimizer:
    return _optimizer(store, budget, initial_artifacts_dir=dirs, **kwargs)


def _scored_rollout(scores: list[float]) -> RolloutEvalResult:
    return _rollout(1, scores)


@pytest.mark.asyncio
async def test_fresh_multi_dir_run_creates_one_root_per_dir():
    tmp = tempfile.mkdtemp()
    store = LocalCandidateStore(tmp)
    dir_a = _seed_dir(tmp, "a")
    dir_b = _seed_dir(tmp, "b")
    opt = _multi_root_optimizer(store, Budget(max_iterations=1), [dir_a, dir_b])
    # baseline order == dir order; the two vectors are mutually NON-dominating
    # so both roots survive the bootstrap eliminate() (roots compete under the
    # same elimination rules as everyone else).
    opt._run_and_evaluate = AsyncMock(side_effect=[_scored_rollout([0.4, 0.9]), _scored_rollout([0.8, 0.3])])

    await opt._bootstrap_roots()

    roots = store.get_root_meta_list()
    assert len(roots) == 2
    assert [m.source_artifacts_dir for m in roots] == [dir_a, dir_b]
    assert all(m.state == "pending" for m in roots)
    s = opt.statistics
    assert len(s.root_candidate_ids) == 2 and len(s.baseline_avg_scores) == 2
    # singular alias points at the FIRST root; best seeds at the STRONGEST root
    assert s.root_candidate_id == s.root_candidate_ids[0]
    assert s.baseline_avg_scores == [pytest.approx(0.65), pytest.approx(0.55)]
    assert s.best_candidate_id == roots[0].candidate_id
    assert s.best_avg_score == pytest.approx(0.65)
    # history keeps its per-iteration semantic: one entry, the max baseline
    assert s.avg_score_history == [pytest.approx(0.65)]
    assert s.total_candidates_created == 2
    assert s.current_population_size == 2
    assert s.initial_artifacts_dirs == [dir_a, dir_b]


@pytest.mark.asyncio
async def test_bootstrap_elimination_retires_dominated_root():
    # A root that just lost on every question must not sit selectable in the
    # pool until the FIRST evolution slot closes — the bootstrap eliminate()
    # retires it up front, under the same rules as every other candidate.
    tmp = tempfile.mkdtemp()
    store = LocalCandidateStore(tmp)
    dir_a = _seed_dir(tmp, "a")
    dir_b = _seed_dir(tmp, "b")
    opt = _multi_root_optimizer(store, Budget(max_iterations=1), [dir_a, dir_b])
    # root B [0.9, 0.9] strictly dominates root A [0.1, 0.05]
    opt._run_and_evaluate = AsyncMock(side_effect=[_scored_rollout([0.1, 0.05]), _scored_rollout([0.9, 0.9])])

    await opt._bootstrap_roots()

    # both baselines were measured and recorded...
    s = opt.statistics
    assert s.baseline_avg_scores == [pytest.approx(0.075), pytest.approx(0.9)]
    assert s.best_candidate_id == s.root_candidate_ids[1]
    # ...but only the non-dominated root stays alive as a selectable elite
    pending = store.get_pool_by_state("pending")
    assert [m.source_artifacts_dir for m in pending] == [dir_b]


@pytest.mark.asyncio
async def test_resume_matches_seeded_dirs_and_only_creates_missing():
    tmp = tempfile.mkdtemp()
    store = LocalCandidateStore(tmp, cleanup_unavailable=False)
    dir_a = _seed_dir(tmp, "a")
    dir_b = _seed_dir(tmp, "b")
    # dir A already has a fully-evaluated pending root from a previous session
    root_a = store.create_root(state="pending", initial_artifacts_dir=dir_a)
    store.update_summary_scores(root_a.candidate_id, [
        EvaluationResult(data_id=q, metric_name="correctness", score=0.9, reason="test")
        for q in _QUESTIONS
    ])

    opt = _multi_root_optimizer(store, Budget(max_iterations=1), [dir_a, dir_b])
    opt._run_and_evaluate = AsyncMock(return_value=_scored_rollout([0.4, 0.4]))

    await opt._bootstrap_roots()

    roots = store.get_root_meta_list()
    assert len(roots) == 2  # A + the new B, no duplicate of A
    assert opt._run_and_evaluate.await_count == 1  # A's baseline NOT re-run
    assert root_a.candidate_id in {m.candidate_id for m in store.get_pool_by_state("pending")}
    # A's score untouched
    assert store.get_summary(root_a.candidate_id).avg_score == pytest.approx(0.9)
    # B lost to A on every question, so the bootstrap eliminate() retired it
    assert store.get_pool_by_state("pending") == [
        m for m in store.get_pool_by_state("pending") if m.candidate_id == root_a.candidate_id
    ]


@pytest.mark.asyncio
async def test_resume_backfills_crashed_root_baseline_without_duplicating():
    tmp = tempfile.mkdtemp()
    store = LocalCandidateStore(tmp, cleanup_unavailable=False)
    dir_a = _seed_dir(tmp, "a")
    # crash between create_root and the end of the baseline: root exists,
    # is unavailable, has no val scores
    root_a = store.create_root(state="unavailable", initial_artifacts_dir=dir_a)

    opt = _multi_root_optimizer(store, Budget(max_iterations=1), [dir_a])
    opt._run_and_evaluate = AsyncMock(return_value=_scored_rollout([0.5, 0.5]))

    await opt._bootstrap_roots()

    roots = store.get_root_meta_list()
    assert len(roots) == 1  # same root, no duplicate
    assert root_a.candidate_id == roots[0].candidate_id
    # baseline backfilled: scored, back to pending
    assert roots[0].state == "pending"
    assert store.get_summary(root_a.candidate_id).avg_score == pytest.approx(0.5)
    assert opt._run_and_evaluate.await_count == 1
