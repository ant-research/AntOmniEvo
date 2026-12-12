#!/usr/bin/env python
"""
Context-strategy Auto-Optimizer entry point.

Optimizes the low-code agent's context-compression policy (the two tunables in
policy.json: ``compress_threshold`` and ``compress_instruction``) against
LongBench context cases.

Mirrors appworld.py: PiCodingAgentProposer mutates the candidate policy.json
(schema CTXOPT_TUNABLE_ARTIFACT_SCHEMA), ContextOptSystem materializes
it into a fresh platform draft via sync_compress_config.py and runs generate.py
against the local AgentBase SSE server, and ContextOptEvaluator scores the
rollouts via evaluate.py. All subprocesses use the agentbase venv Python with
per-cycle temp directories.
"""
import asyncio
import logging
import os

import yaml

from antomnievo.common.config.config import setup_logging
from antomnievo.common.config.ctxopt_overrides import apply_ctxopt_env_overrides
from antomnievo.dataset.ctxopt.ctxopt_dataset_loader import load_ctxopt_split
from antomnievo.evaluator.ctxopt.ctxopt_evaluator import ContextOptEvaluator
from antomnievo.evolution_algorithm.pareto_frontier import ParetoFrontierEvolutionAlgorithm
from antomnievo.model.budget import Budget
from antomnievo.model.candidate_data_schema import CANDIDATE_DATA_SCHEMA
from antomnievo.model.tunable_artifact_defs.ctxopt_tunable_artifact_def import CTXOPT_TUNABLE_ARTIFACT_SCHEMA
from antomnievo.optimizer.ctxopt.ctxopt_optimizer import ContextOptOptimizer
from antomnievo.proposer.pi_coding_agent_proposer import PiCodingAgentProposer
from antomnievo.store.candidate_store import LocalCandidateStore
from antomnievo.system.ctxopt.ctxopt_system import ContextOptSystem

# antchat creds (api_keys + base_url) live in <repo>/config-local/config.yaml
# (gitignored); the ctxopt section only carries traffic knobs (train_limit,
# val_limit, batch_size, generate_concurrency, eval_workers). Platform
# identity lives in the external scripts' own CLI defaults.
_CONFIG_FILE = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "config-local", "config.yaml")
)
with open(_CONFIG_FILE, encoding="utf-8") as _f:
    _cfg = apply_ctxopt_env_overrides(yaml.safe_load(_f))
ANTCHAT_API_KEYS = _cfg["api_keys"]
ANTCHAT_BASE_URL = _cfg["base_url"]
CTXOPT_CFG = _cfg.get("ctxopt") or {}

logger = logging.getLogger(__name__)

# ── Paths ─────────────────────────────────────────────────────────────────────
INITIAL_ARTIFACTS_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "tasks", "ctxopt-base")
)

# Multi-root surface (same semantics as ctxopt_map_elites.py): a list in
# ctxopt.initial_artifacts_dirs yields one root PER DIR; absent key / bare
# string falls back to the single default root above.
INITIAL_ARTIFACTS_DIRS = (
    [CTXOPT_CFG["initial_artifacts_dirs"]]
    if isinstance(CTXOPT_CFG.get("initial_artifacts_dirs"), str)
    else list(CTXOPT_CFG.get("initial_artifacts_dirs") or []) or INITIAL_ARTIFACTS_DIR
)


async def main():
    """Main function."""
    setup_logging()
    logger.info("Starting Context-Strategy Auto-Optimizer")

    # ── Dataset ──────────────────────────────────────────────────────────
    # ctxopt.splits_dir picks the split flavor (same semantics as
    # ctxopt_map_elites.py): "random" mixes difficulty within every train
    # batch; the loader default is sorted.
    splits_dir = CTXOPT_CFG.get("splits_dir")
    train_dataset, val_dataset = load_ctxopt_split(
        splits_dir=splits_dir,
        compact_smoke=bool(CTXOPT_CFG.get("compact_smoke", False)),
    )
    logger.info(f"Dataset: train={len(train_dataset)}, val={len(val_dataset)}")
    train_limit = int(CTXOPT_CFG.get("train_limit", 8))
    val_limit = int(CTXOPT_CFG.get("val_limit", 4))
    train_dataset = train_dataset[:train_limit]
    val_dataset = val_dataset[:val_limit]

    # ── Workspace ────────────────────────────────────────────────────────
    workspace_dir = os.path.join(
        os.path.dirname(__file__), "workspace",
        "ctxopt-" + __import__("datetime").datetime.now().strftime("%Y%m%d_%H%M%S"),
    )
    os.makedirs(workspace_dir, exist_ok=True)
    logger.info(f"Workspace: {workspace_dir}")

    # ── Components ───────────────────────────────────────────────────────
    candidate_store = LocalCandidateStore(workspace_dir, cleanup_unavailable=False)

    evolution_algorithm = ParetoFrontierEvolutionAlgorithm(
        candidate_store=candidate_store,
        max_candidate_num=3,
    )

    # Single source for the time guard (see ctxopt_map_elites.py): config
    # feeds BOTH the scorer's penalty line and the runtime watchdog.
    time_start = float(CTXOPT_CFG.get("time_start_seconds", 900))
    time_zero = float(CTXOPT_CFG.get("time_zero_seconds", 1800))

    system = ContextOptSystem(
        concurrency=int(CTXOPT_CFG.get("generate_concurrency", 10)),
        case_hard_timeout=int(time_zero),
    )

    evaluator = ContextOptEvaluator(
        workers=int(CTXOPT_CFG.get("eval_workers", 10)),
        time_start_seconds=time_start,
        time_zero_seconds=time_zero,
        # "absolute": one uniform yuan line for every case; the line itself
        #             is ctxopt.cost_over_line_yuan (default ¥120).
        # "relative": per-case over-line vs that case's official baseline.
        cost_baseline_mode=str(CTXOPT_CFG.get("cost_baseline_mode", "absolute")),
        absolute_over_line_yuan=float(CTXOPT_CFG.get("cost_over_line_yuan", 120.0)),
        # per-case baseline metadata follows the same split dir the runtime
        # draws cases from; unset keeps the evaluator's own default.
        **({"splits_dir": splits_dir} if splits_dir else {}),
    )

    proposer = PiCodingAgentProposer(
        api_key=ANTCHAT_API_KEYS[1],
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
        min_improvement_per_batch=3.0,
        initial_artifacts_dir=INITIAL_ARTIFACTS_DIRS,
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
