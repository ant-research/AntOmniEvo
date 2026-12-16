#!/usr/bin/env python
"""Context-strategy Auto-Optimizer entry point using MAP-Elites (quality-diversity).

Same System / Evaluator / Optimizer as ``ctxopt.py``. One difference:
``MapElitesEvolutionAlgorithm`` keeps elites per ABSOLUTE token-spend niche —
the descriptor and the fitness share the same absolute cost scale:

    behavior descriptor (grid):
      eval.cost_yuan <- the PRICE formula's output — the model's monetary cost
                        of the rollout: (input x 10 + output x 50) / 1M
                        yuan. CACHE TOKENS ARE EXCLUDED: cache state is run
                        luck (server restarts wipe it; identical policies
                        measure differently), never a policy property, so it
                        never prices into the descriptor or the fitness.
                        Bins are spend bands in yuan, directly readable as
                        "what this rollout costs". Linear bins: spend
                        values sit in a narrow O(yuan 1-3) band, equal-width
                        price bands.
    fitness (within-cell ranking):
      avg_score = weighted_score = accuracy x (1 - cost_penalty(cost_yuan))

Cheap niches keep low-spend strategies alive even when a higher-scoring
expensive strategy dominates, preserving diversity along the accuracy-vs-cost
trade-off. Using the price makes the billing rates part of the descriptor
itself — a lower-volume (well-compressed) rollout lands in a cheaper band
than a forwarding-heavy one, and which band a policy lands in depends only
on the policy, not on the run's cache luck.

Run:
    pythonRun:
    python -m antomnievo.example.ctxopt.ctxopt_map_elites
"""
import asyncio
import json
import logging
import os

import yaml

from antomnievo.common.config.config import setup_logging
from antomnievo.common.config.ctxopt_overrides import apply_ctxopt_env_overrides
from antomnievo.dataset.ctxopt.ctxopt_dataset_loader import load_ctxopt_split
from antomnievo.evaluator.ctxopt.ctxopt_evaluator import ContextOptEvaluator
from antomnievo.evolution_algorithm.features import FeatureSpec, feature_specs_from_config
from antomnievo.evolution_algorithm.map_elites import MapElitesEvolutionAlgorithm
from antomnievo.model.budget import Budget
from antomnievo.model.candidate_data_schema import CANDIDATE_DATA_SCHEMA
from antomnievo.model.tunable_artifact_defs.ctxopt_tunable_artifact_def import CTXOPT_TUNABLE_ARTIFACT_SCHEMA
from antomnievo.optimizer.ctxopt.ctxopt_optimizer import ContextOptOptimizer
from antomnievo.proposer.pi_coding_agent_proposer import PiCodingAgentProposer
from antomnievo.store.candidate_store import LocalCandidateStore
from antomnievo.system.ctxopt.ctxopt_system import ContextOptSystem

# antchat creds (api_keys + base_url) live in <repo>/config-local/config.yaml
# (gitignored). Platform identity for the external scripts (api key file,
# agent code, user id, event log, cases dataset) lives in those scripts'
# own CLI defaults — nothing to configure here for that.
_CONFIG_FILE = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "config-local", "config.yaml")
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

# Multi-root surface: ctxopt.initial_artifacts_dirs (config.yaml) lists one
# artifact dir PER ROOT (e.g. a thr=0.4 policy and a thr=0.9 policy); each
# root gets its own val baseline at startup and enters the MAP-Elites archive
# as an independent elite lineage. A bare string is wrapped into a one-entry
# list; no key falls back to the default single root above. Resume is
# idempotent — already-seeded dirs are matched by absolute path and skipped.
def _resolve_initial_artifacts_dirs(cfg: dict) -> list[str] | str:
    dirs = cfg.get("initial_artifacts_dirs")
    if isinstance(dirs, str):
        return [dirs]
    if dirs:
        return list(dirs)
    return INITIAL_ARTIFACTS_DIR


INITIAL_ARTIFACTS_DIRS = _resolve_initial_artifacts_dirs(CTXOPT_CFG)


def _seed_threshold(d: str) -> float:
    try:
        with open(os.path.join(d, "policy.json"), encoding="utf-8") as f:
            return float(json.load(f).get("compress_threshold", 0.0))
    except (OSError, ValueError):
        return 0.0


# Seed roots in descending compress-threshold order whatever the config order,
# so baselines measure the most-lightly-compacted policy first.
if isinstance(INITIAL_ARTIFACTS_DIRS, list) and len(INITIAL_ARTIFACTS_DIRS) > 1:
    INITIAL_ARTIFACTS_DIRS = sorted(INITIAL_ARTIFACTS_DIRS, key=_seed_threshold, reverse=True)


async def main():
    """Main function."""
    setup_logging()
    logger.info("Starting Context-Strategy Auto-Optimizer (MAP-Elites)")

    # ── Dataset ──────────────────────────────────────────────────────────
    # ctxopt.splits_dir picks the split flavor: "random" mixes difficulty
    # within every train batch so policy differences show in-chain; sorted
    # (the loader default) orders batches by difficulty band.
    splits_dir = CTXOPT_CFG.get("splits_dir")
    train_dataset, val_dataset = load_ctxopt_split(
        splits_dir=splits_dir,
        compact_smoke=bool(CTXOPT_CFG.get("compact_smoke", False)),
    )
    logger.info(f"Dataset: train={len(train_dataset)}, val={len(val_dataset)}")
    train_dataset = train_dataset[: int(CTXOPT_CFG.get("train_limit", 8))]
    val_dataset = val_dataset[: int(CTXOPT_CFG.get("val_limit", 4))]

    # ── Workspace ────────────────────────────────────────────────────────
    # CTXOPT_WORKSPACE reuses an existing run's workspace: the candidate
    # store + statistics.json checkpoint drive optimizer resume ("Resuming
    # from checkpoint"), so an interrupted run continues from the last
    # completed iteration instead of re-evaluating the root.
    workspace_dir = os.environ.get("CTXOPT_WORKSPACE") or os.path.join(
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
    # (system.latency axis REMOVED: wall time is dominated by harness
    # floor and run-day upstream drift rather than by policy — measured
    # 1.11x vs 1.46x baseline for the IDENTICAL policy across runs. The
    # time signal lives in the evaluator's scoring penalty, not here.)
    # Feature specs are config-driven via ctxopt.features (each entry accepts
    # every FeatureSpec field): setting that dimension's value_range pins it to
    # FIXED bounds; omitting value_range keeps the ADAPTIVE range that tracks
    # the observed population. Without a ctxopt.features section the built-in
    # default below applies.
    features = feature_specs_from_config(
        CTXOPT_CFG.get("features"),
        default=[
            FeatureSpec(name="eval.cost_yuan", bins=3, scale="linear", higher_is_better=False),
            FeatureSpec(name="eval.accuracy", higher_is_better=True, grid=False),
        ],
    )
    evolution_algorithm = MapElitesEvolutionAlgorithm(
        candidate_store=candidate_store,
        features=features,
        max_candidate_num=6,
        elite_per_cell=2,
        pareto_filter_elites=True,
        seed=42,
    )

    # Single source for the time guard: config.yaml's time_* keys feed BOTH
    # the scorer (time_start/time_zero penalty) and the system's per-case
    # watchdog (case_hard_timeout) — no duplicated 1800 literals.
    time_start = float(CTXOPT_CFG.get("time_start_seconds", 900))
    time_zero = float(CTXOPT_CFG.get("time_zero_seconds", 1800))

    system = ContextOptSystem(
        concurrency=int(CTXOPT_CFG.get("generate_concurrency", 1)),
        # runtime kill line mirrors the scorer's zero-score line
        case_hard_timeout=int(time_zero),
    )

    evaluator = ContextOptEvaluator(
        workers=int(CTXOPT_CFG.get("eval_workers", 4)),
        time_start_seconds=time_start,
        time_zero_seconds=time_zero,
        # "absolute": one uniform yuan line for every case; the line itself
        #             is ctxopt.cost_over_line_yuan (default ¥120, at/after
        #             which the accurate answer scores 0, linear below).
        # "relative": per-case over-line vs that case's official baseline.
        cost_baseline_mode=str(CTXOPT_CFG.get("cost_baseline_mode", "absolute")),
        absolute_over_line_yuan=float(CTXOPT_CFG.get("cost_over_line_yuan", 120.0)),
        # per-case baseline metadata follows the same split dir the runtime
        # draws cases from (records are keyed by case_id, order irrelevant);
        # unset keeps the evaluator's own default.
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
            max_elapsed_seconds=int(CTXOPT_CFG.get("max_elapsed_seconds", 60 * 3600)),
        ),
        num_proposals=2,
        max_reflection_iterations=1,
        min_improvement_per_batch=1.0,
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
