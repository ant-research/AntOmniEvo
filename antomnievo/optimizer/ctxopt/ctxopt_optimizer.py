from __future__ import annotations

import logging
import os
import tempfile
import time

from antomnievo.interface.data_inst import DataInst
from antomnievo.model.antomnievo_data import RolloutEvalResult
from antomnievo.optimizer.optimizer import Optimizer

logger = logging.getLogger(__name__)


class ContextOptOptimizer(Optimizer):
    """Optimizer for the low-code agent context-strategy experiment.

    Each ``_run_and_evaluate`` call creates a temporary directory that holds
    every intermediate artifact of the cycle:

    - ``sync/<candidate>/`` — sync_compress_config.py workspace (source DSL,
      draft.yaml, sync.json) produced while materializing the candidate
      policy into a fresh ``ws_draft_<id>``.
    - ``generate/<case_id>/`` — generate.py rollout workspaces (rollout.json,
      budget.db, evidence/) that ContextOptSystem reads back into SystemResults.
    - ``generate/<case_id>/evaluation.json`` — evaluate.py scores read back by
      ContextOptEvaluator.

    The temp directory is cleaned up automatically once the rollout+evaluation
    results have been assembled in memory.
    """

    async def _run_and_evaluate(
        self, candidate_id: str, data_list: list[DataInst],
    ) -> RolloutEvalResult:
        """Run the system on a batch of cases, then evaluate the outputs."""
        logger.info(
            "Rolling out candidate %s and evaluating %d cases...",
            candidate_id, len(data_list),
        )
        meta = self.candidate_store.get_meta(candidate_id)

        # Unique draft/sync identifier per cycle to prevent collisions.
        short_id = candidate_id[:8]
        ts = int(time.monotonic() * 1000) % (10**8)
        experiment_name = f"ctxopt_{short_id}_{ts}"

        t_start = time.monotonic()
        with tempfile.TemporaryDirectory(prefix=f"ctxopt_{short_id}_") as tmp_dir:
            logger.info(
                "Cycle %s: tmp_dir=%s, candidate=%s", experiment_name, tmp_dir, candidate_id,
            )

            t0 = time.monotonic()
            results = await self.system.run_batch(
                meta,
                data_list,
                experiment_name=experiment_name,
                tmp_dir=tmp_dir,
            )
            t1 = time.monotonic()
            logger.info(
                "System run_batch completed in %.1fs for candidate %s (%d cases)",
                t1 - t0, candidate_id, len(data_list),
            )

            evals = await self.evaluator.evaluate_batch(
                data_list,
                results,
                experiment_name=experiment_name,
                tmp_dir=tmp_dir,
            )
            t2 = time.monotonic()
            passed = sum(1 for e in evals if e.score > 0)
            avg_score = sum(e.score for e in evals) / len(evals) if evals else 0.0
            logger.info(
                "Rollout+evaluate total %.1fs: %d/%d scored>0, avg_score=%.3f "
                "(candidate=%s, experiment=%s)",
                t2 - t_start, passed, len(data_list), avg_score,
                candidate_id, experiment_name,
            )

            return RolloutEvalResult(results=results, evals=evals)
