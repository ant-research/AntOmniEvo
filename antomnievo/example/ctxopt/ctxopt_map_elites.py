#!/usr/bin/env python
"""Context-strategy Auto-Optimizer entry point using MAP-Elites (quality-diversity).

Same System / Evaluator / Optimizer as ``ctxopt.py``. One difference:
``MapElitesEvolutionAlgorithm`` keeps elites per ABSOLUTE token-spend niche —
the descriptor and the fitness share the same absolute cost scale:

    behavior descriptor (grid):
      eval.cost_yuan <- the PRICE formula's output — the real monetary cost
                        of the rollout: (input x 10 + cache_hit x 1 +
                        output x 50) / 1M yuan. Bins are spend bands in
                        yuan, directly readable as "what this rollout
                        costs". Linear bins: spend values sit in a narrow
                        O(yuan 1-3) band, equal-width price bands.
    fitness (within-cell ranking):
      avg_score = weighted_score = accuracy x (1 - cost_penalty(cost_yuan))

Cheap niches keep low-spend strategies alive even when a higher-scoring
expensive strategy dominates, preserving diversity along the accuracy-vs-cost
trade-off. Using the price (not raw tokens or the penalty) makes the billing
prices part of the descriptor itself — a cache-heavy rollout lands in a
cheaper band than an input-heavy one with the same token count.

Run:
    pythonRun:
    python -m antomnievo.example.ctxopt.ctxopt_map_elites
"""
import asyncio
import logging
import os

import yaml

from antomnievo.common.config.config import setup_logging
from antomnievo.common.config.ctxopt_overrides import apply_ctxopt_env_overrides
from antomnievo.dataset.ctxopt.ctxopt_dataset_loader import load_ctxopt_split
from antomnievo.evaluator.ctxopt.ctxopt_evaluator import ContextOptEvaluator
from antomnievo.evolution_algorithm.features import FeatureSpec
from antomnievo.evolution_algorithm.map_elites import MapElitesEvolutionAlgorithm
from antomnievo.model.budget import Budget
from antomnievo.model.candidate_data_schema import CANDIDATE_DATA_SCHEMA
from antomnievo.model.tunable_artifact_defs.ctxopt_tunable_artifact_def import CTXOPT_TUNABLE_ARTIFACT_SCHEMA
from antomnievo.optimizer.ctxopt.ctxopt_optimizer import ContextOptOptimizer
from antomnievo.proposer.pi_coding_agent_proposer import PiCodingAgentProposer
from antomnievo.store.candidate_store import LocalCandidateStore
from antomnievo.system.ctxopt.ctxopt_system import ContextOptSystem

# antchat creds (api_keys + base_url) live in <repo>/config/config.yaml
# (gitignored). Platform identity for the external scripts (api key file,
# agent code, user id, event log, cases dataset) lives in those scripts'
# own CLI defaults — nothing to configure here for that.
_CONFIG_FILE = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "config", "config.yaml")
)
with open(_CONFIG_FILE, encoding="utf-8") as _f:
    _cfg = apply_ctxopt_env_overrides(yaml.safe_load(_f))
ANTCHAT_API_KEYS = _cfg["api_keys"]
ANTCHAT_BASE_URL = _cfg["base_url"]
CTXOPT_CFG = _cfg.get("ctxopt") or {}

logger = logging.getLogger(__name__)

INITIAL_ARTIFACTS_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "tasks", "ctxopt-base")
)


async def main():
    """Main function."""
    setup_logging()
    logger.info("Starting Context-Strategy Auto-Optimizer (MAP-Elites)")

    # ── Dataset ──────────────────────────────────────────────────────────
    train_dataset, val_dataset = load_ctxopt_split(
        compact_smoke=bool(CTXOPT_CFG.get("compact_smoke", False)),
    )
    logger.info(f"Dataset: train={len(train_dataset)}, val={len(val_dataset)}")
    train_dataset = train_dataset[: int(CTXOPT_CFG.get("train_limit", 8))]
    val_dataset = val_dataset[: int(CTXOPT_CFG.get("val_limit", 4))]

    # ── Workspace ────────────────────────────────────────────────────────
    workspace_dir = os.path.join(
        os.path.dirname(__file__), "workspace",
        "ctxopt_map_elites-"
        + __import__("datetime").datetime.now().strftime("%Y%m%d_%H%M%S"),
    )
    os.makedirs(workspace_dir, exist_ok=True)
    logger.info(f"Workspace: {workspace_dir}")

    # ── Components ───────────────────────────────────────────────────────
    candidate_store = LocalCandidateStore(workspace_dir, cleanup_unavailable=False)

    # cost_yuan bins the grid; higher_is_better is declared rather than
    # inferred (the name heuristic only knows build-in cost metrics — a
    # wrong direction would make the Pareto filter prefer EXPENSIVE
    # elites). accuracy is grid=False: it joins the PARETO comparison
    # only, higher-is-better — same spend, more accurate => dominates.
    features = [
        FeatureSpec(name="eval.cost_yuan", bins=4, scale="linear", higher_is_better=False),
        FeatureSpec(name="eval.accuracy", higher_is_better=True, grid=False),
    ]
    evolution_algorithm = MapElitesEvolutionAlgorithm(
        candidate_store=candidate_store,
        features=features,
        max_candidate_num=4,
        elite_per_cell=1,
        pareto_filter_elites=True,
        seed=42,
    )

    system = ContextOptSystem(
        concurrency=int(CTXOPT_CFG.get("generate_concurrency", 1)),
    )

    evaluator = ContextOptEvaluator(
        workers=int(CTXOPT_CFG.get("eval_workers", 4)),
    )

    proposer = PiCodingAgentProposer(
        api_key=ANTCHAT_API_KEYS[0],
        base_url=ANTCHAT_BASE_URL,
        tunable_artifact_schema=CTXOPT_TUNABLE_ARTIFACT_SCHEMA,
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
    optimizer = ContextOptOptimizer(
        system=system,
        proposer=proposer,
        evaluator=evaluator,
        evolution_algorithm=evolution_algorithm,
        candidate_store=candidate_store,
        train_dataset=train_dataset,
        val_dataset=val_dataset,
        batch_size=int(CTXOPT_CFG.get("batch_size", 5)),
        budget=Budget(
            max_iterations=int(CTXOPT_CFG.get("max_iterations", 1000)),
            max_elapsed_seconds=int(CTXOPT_CFG.get("max_elapsed_seconds", 20 * 3600)),
        ),
        num_proposals=2,
        max_reflection_iterations=2,
        min_improvement_per_batch=2.0,
        initial_artifacts_dir=INITIAL_ARTIFACTS_DIR,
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
