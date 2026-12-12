#!/usr/bin/env python
"""AppWorld Auto-Optimizer entry point using MAP-Elites (quality-diversity).

Same System / Proposer / Optimizer as ``appworld.py``. Two differences:

1. ``AppWorldLatencyPenaltyEvaluator`` (subclass of ``AppWorldEvaluator``)
   folds per-task latency into the score with a tiered convex penalty
   (comfortable tier free, ever-steeper tiers, 0 beyond the last tier):

       <=120s        : full score
       120s - 240s   : 0.90 -> 1.00 of the score
       240s - 480s   : 0.65 -> 0.90
       480s - 960s   : 0.00 -> 0.65
       >960s         : score 0

   the curve is linear within each tier and continuous at the boundaries,
   so small latency gains always help; a correct task is never negative.

   so the proposer (via ``scoring_criteria()``) and the score gate both see
   latency as part of the objective.

2. ``MapElitesEvolutionAlgorithm`` keeps one elite per (accuracy, latency) niche:

       ParetoFrontierEvolutionAlgorithm  -> globally non-dominated only
       MapElitesEvolutionAlgorithm       -> one elite per niche

The grid dimensions are the two RAW behavior descriptors —
``eval.accuracy`` (task correctness, written by the evaluator) and
``system.latency`` — while fitness (cell ranking, pool fill, global best,
the optimizer's score gate) stays ``avg_score``, which is the
latency-penalized fusion::

    avg_score = mean(accuracy * (1 - tiered_penalty(latency)))  # free <=120s, 0 >960s

So the fused score decides WHO wins inside a niche; the raw descriptors
decide WHERE a candidate lands. This avoids the collinearity of putting
the latency-penalized score itself on the grid (it already decreases with
latency).

MAP-Elites still protects a low-latency niche even when another niche has a
higher score, which is what prevents "fast but decent" strategies from being
eliminated by the highest-scoring one.

Grid (3 x 3):
    eval.accuracy    : linear, adaptive range (raw task correctness — batch
                       averages cluster in the 0.6-0.9 band, so adaptive
                       bounds keep all 3 bins meaningful)
    system.latency   : log1p, adaptive range (seconds per task)

Latency comes from the trajectory spans written by AppWorld
(``min(start_time)`` to ``max(end_time)`` per task); when a task has no
trajectory timing, the optimizer falls back to batch wall time / task count.
Swap in ``system.tokens`` (or add it as a third dimension) if you care about
token cost instead:

    features=[
        FeatureSpec(name="eval.accuracy", bins=3, scale="linear"),
        FeatureSpec(name="system.latency", bins=3, scale="log"),
    ]

Run:
    python antomnievo/example/appworld/appworld_map_elites.py
"""
import asyncio
import logging
import os

import yaml

from antomnievo.common.config.config import setup_logging
from antomnievo.dataset.appworld.appworld_dataset_loader import load_appworld_split
from antomnievo.evaluator.appworld.appworld_latency_evaluator import (
    AppWorldLatencyPenaltyEvaluator,
)
from antomnievo.evolution_algorithm.features import FeatureSpec
from antomnievo.evolution_algorithm.map_elites import MapElitesEvolutionAlgorithm
from antomnievo.model.budget import Budget
from antomnievo.model.candidate_data_schema import CANDIDATE_DATA_SCHEMA
from antomnievo.model.tunable_artifact_defs.appworld_tunable_artifact_def import (
    APPWORLD_SKILL_TUNABLE_ARTIFACT_SCHEMA,
)
from antomnievo.optimizer.appworld.appworld_optimizer import AppWorldOptimizer
from antomnievo.proposer.pi_coding_agent_proposer import PiCodingAgentProposer
from antomnievo.store.candidate_store import LocalCandidateStore
from antomnievo.system.appworld.appworld_system import AppWorldSystem

# antchat creds (api_keys + base_url) live in <repo>/config-local/config.yaml (gitignored).
_CONFIG_FILE = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "config-local", "config.yaml")
)
with open(_CONFIG_FILE, encoding="utf-8") as _f:
    _antchat_cfg = yaml.safe_load(_f)
ANTCHAT_API_KEYS = _antchat_cfg["api_keys"]
ANTCHAT_BASE_URL = _antchat_cfg["base_url"]

logger = logging.getLogger(__name__)

# ── Paths ─────────────────────────────────────────────────────────────────────
APPWORLD_ROOT = os.path.expanduser("~/work/appworld")
APPWORLD_PYTHON = os.path.join(APPWORLD_ROOT, ".venv", "bin", "python")
APPWORLD_DATA_DIR = os.path.join(APPWORLD_ROOT, "data")
SPLIT_FILE = os.path.join(APPWORLD_ROOT, "experiments", "data_splits", "train_val_split.json")
INITIAL_ARTIFACTS_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "tasks", "appworld-base")
)


async def main():
    """Main function."""
    setup_logging()
    logger.info("Starting AppWorld Auto-Optimizer (MAP-Elites)")

    # ── Dataset ──────────────────────────────────────────────────────────
    train_dataset, val_dataset = await load_appworld_split(
        split_file=SPLIT_FILE,
        appworld_python=APPWORLD_PYTHON,
        appworld_root=APPWORLD_ROOT,
    )
    logger.info(f"Dataset: train={len(train_dataset)}, val={len(val_dataset)}")

    # ── Workspace ────────────────────────────────────────────────────────
    workspace_dir = os.path.join(
        os.path.dirname(__file__),
        "workspace",
        "appworld_map_elites-"
        + __import__("datetime").datetime.now().strftime("%Y%m%d_%H%M%S"),
    )
    os.makedirs(workspace_dir, exist_ok=True)
    logger.info(f"Workspace: {workspace_dir}")

    # ── Components ───────────────────────────────────────────────────────
    candidate_store = LocalCandidateStore(workspace_dir, cleanup_unavailable=False)

    # eval.accuracy x system.latency, 3 x 3 = 9 niches.
    #
    # Roles are split on purpose:
    #   behavior descriptors (grid dimensions):
    #     eval.accuracy    <- raw task correctness per task, written by
    #                         AppWorldLatencyPenaltyEvaluator into metrics
    #     system.latency   <- trajectory span duration per task; falls back to
    #                         batch wall time / task count when spans lack end times
    #   fitness (cell ranking / pool fill / global best / score gate):
    #     avg_score = accuracy * (1 - tiered_penalty(latency))
    #               <- the latency-penalized fusion, i.e. EvaluationResult.score;
    #                  free <= 120s, ever-steeper tiers, 0 beyond 960s
    #
    # Population = archive: only cell elites survive eliminate(). Slots wait
    # when every elite is busy — idling is the price of archive purity.
    # - elite_per_cell=2: each niche keeps its top-2, so select() can start
    #   from a sub-optimal-but-different variant (archive-native diversity).
    # - max_candidate_num=6: archive capacity across all cells.
    # - pareto_filter_elites=True: drop cell elites dominated on
    #   (avg_score, accuracy, latency) — e.g. the "high latency + low accuracy"
    #   corner — so they do not consume a slot.
    # Adaptive ranges track the live population (shrink toward observed
    # min/max + 10% margin, expand on new extremes) so dead outliers cannot
    # pin the bounds and collapse the grid into one cell.
    # QD comes from the archive, not from accepting score-losing children.
    # `constraints` is the only acceptance override: over-budget children are
    # rejected before paying for a val rollout.
    evolution_algorithm = MapElitesEvolutionAlgorithm(
        candidate_store=candidate_store,
        features=[
            # name= is required: FeatureSpec is a pydantic model (keyword-only).
            FeatureSpec(name="eval.accuracy", bins=3, scale="linear"),
            FeatureSpec(name="system.latency", bins=3, scale="log"),
        ],
        max_candidate_num=6,
        elite_per_cell=2,
        pareto_filter_elites=True,
        # constraints={"system.latency": ("<=", 600.0)},  # seconds per task
        seed=42,
    )

    system = AppWorldSystem(
        appworld_python=APPWORLD_PYTHON,
        appworld_root=APPWORLD_ROOT,
        model="glm-5.2",
        max_steps=50,
        concurrency=25,
        api_key=ANTCHAT_API_KEYS[1],
        base_url=ANTCHAT_BASE_URL,
    )

    # Latency policy is baked into the evaluator: comfortable tier <=120s
    # (free), tiered convex penalty (2x,0.10)/(4x,0.35)/(8x,1.0) after that,
    # score 0 beyond 960s. Tune the constants in the evaluator if needed.
    evaluator = AppWorldLatencyPenaltyEvaluator(
        appworld_python=APPWORLD_PYTHON,
        appworld_root=APPWORLD_ROOT,
        concurrency=20,
    )

    proposer = PiCodingAgentProposer(
        api_key=ANTCHAT_API_KEYS[1],
        tunable_artifact_schema=APPWORLD_SKILL_TUNABLE_ARTIFACT_SCHEMA,
        candidate_store=candidate_store,
        evaluator=evaluator,
        data_schema=CANDIDATE_DATA_SCHEMA,
        model="glm-5.2",
        max_turns=200,
        timeout=3600,
        concurrency=10,
        system=system,
        skip_perfect_score_runs=False,
        last_n_analysis=10,
    )

    # ── Optimizer ────────────────────────────────────────────────────────
    optimizer = AppWorldOptimizer(
        system=system,
        proposer=proposer,
        evaluator=evaluator,
        evolution_algorithm=evolution_algorithm,
        candidate_store=candidate_store,
        train_dataset=train_dataset,
        val_dataset=val_dataset,
        batch_size=4,
        budget=Budget(max_iterations=1000, max_elapsed_seconds=24 * 3600),
        # With one proposal per slot, MAP-Elites still fills niches over time;
        # raise this to 2-3 once the grid has a few occupied cells.
        num_proposals=2,
        max_reflection_iterations=2,
        min_improvement_per_batch=3.0,
        initial_artifacts_dir=INITIAL_ARTIFACTS_DIR,
        appworld_data_dir=APPWORLD_DATA_DIR,
    )

    # ── Run ──────────────────────────────────────────────────────────────
    await optimizer.optimize()


if __name__ == "__main__":
    try:
        asyncio.run(main())
        logger.info("Optimizer finished!")
    except KeyboardInterrupt:
        logger.info("User interrupted")
    except Exception as e:
        logger.error(f"Optimizer failed: {e}")
        import traceback

        traceback.print_exc()
