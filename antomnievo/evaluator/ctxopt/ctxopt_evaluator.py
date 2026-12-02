from __future__ import annotations

import asyncio
import json
import logging
import os
import time

from antomnievo.interface.data_inst import DataInst
from antomnievo.interface.evaluator import Evaluator
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.system_result import SystemResult
from antomnievo.system.ctxopt.ctxopt_system import rollout_workspace

logger = logging.getLogger(__name__)


_CTXOPT_SCORING_CRITERIA = """\
Answer accuracy combined with token cost. Per case (0.0 to 1.0):
inaccurate answers score 0. Accurate answers are scored by their real
monetary cost (input, cache-hit, and output billed at different prices):
spending half the cost budget scores 0.75, the full budget scores 0.5,
and three times the budget or more scores 0. The cheaper the rollout,
the higher the score — cache hits are much cheaper than fresh input.
"""

# Default paths into the external agentbase checkout (same conventions as
# the generate/sync scripts' own CLI defaults).
_DEFAULT_AGENTBASE_ROOT = os.path.expanduser("~/work/agentbase")
_DEFAULT_AGENTBASE_PYTHON = os.path.join(_DEFAULT_AGENTBASE_ROOT, ".venv", "bin", "python")
_DEFAULT_SCRIPTS_DIR = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "evaluation", "antomnievo_context", "examples"
)
_DEFAULT_CASES = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "local", "longbench-demo", "cases.d"
)

# Defaults matching the external evaluate.py.
_DEFAULT_TOKEN_BUDGET = 302752  # GLM-5.1 198k window
_DEFAULT_COST_WEIGHT = 0.5
# Billing prices in yuan per 1M tokens: fresh input / cache-hit input / output.
_PRICE_INPUT = 10.0
_PRICE_CACHE_READ = 1.0
_PRICE_OUTPUT = 50.0


class ContextOptEvaluator(Evaluator):
    """Evaluator that scores rollouts via the external evaluate.py (subprocess).

    Runs the agentbase ``evaluate.py`` on the rollout root inside the
    optimizer's tmp dir (fully offline scoring), then reads back the
    per-case ``evaluation.json`` files to assemble EvaluationResults.
    """

    def __init__(
        self,
        agentbase_python: str = _DEFAULT_AGENTBASE_PYTHON,
        scripts_dir: str = _DEFAULT_SCRIPTS_DIR,
        agentbase_root: str = _DEFAULT_AGENTBASE_ROOT,
        cases: str = _DEFAULT_CASES,
        workers: int = 4,
        token_budget: int = _DEFAULT_TOKEN_BUDGET,
        cost_weight: float = _DEFAULT_COST_WEIGHT,
        over_budget_ratio: float = 3.0,
        price_input: float = _PRICE_INPUT,
        price_cache_read: float = _PRICE_CACHE_READ,
        price_output: float = _PRICE_OUTPUT,
        concurrency: int = 1,
    ):
        super().__init__(concurrency=concurrency)
        self.agentbase_python = agentbase_python
        self.scripts_dir = scripts_dir
        self.agentbase_root = agentbase_root
        self.cases = cases
        self.workers = workers
        self.token_budget = token_budget
        self.cost_weight = cost_weight
        # Token spend (as a multiple of ``token_budget``) at which the cost
        # penalty saturates (score reaches 0 for an accurate answer). 3.0 =
        # spending three times the budget is as bad as it gets; anything
        # beyond adds no further penalty.
        self.over_budget_ratio = over_budget_ratio
        # Billing prices (yuan per 1M tokens). Cost is scored in MONEY, not
        # raw token counts: output is 5x as expensive as fresh input, and a
        # cache hit is 10x cheaper, so the score reflects the real bill.
        self.price_input = price_input
        self.price_cache_read = price_cache_read
        self.price_output = price_output

    def cost_in_yuan(
        self, input_tokens: int | float, output_tokens: int | float,
        cache_read_tokens: int | float,
    ) -> float:
        """Real monetary cost of one rollout, in yuan:
        (input x P_in + cache_hit x P_cache + output x P_out) / 1M."""
        return (
            input_tokens * self.price_input
            + cache_read_tokens * self.price_cache_read
            + output_tokens * self.price_output
        ) / 1_000_000

    @property
    def cost_budget_yuan(self) -> float:
        """Cost anchor in yuan: what the ``token_budget`` would cost if spent
        entirely as fresh input tokens at the input price. The spend ratio
        fed to ``cost_penalty`` is ``cost_in_yuan / cost_budget_yuan``, so
        the existing anchors (0.5 -> 0.75, 1.0 -> 0.5, >=3.0 -> 0) carry
        over to monetary cost directly."""
        return self.token_budget * self.price_input / 1_000_000

    def cost_penalty(self, ratio: float) -> float:
        """Continuous piecewise-linear cost penalty in [0, 1] on the spend
        ratio ``r`` (candidate tokens / token_budget):

            r <= 1 (savings zone):  penalty = cost_weight * r
                                    — every saved token linearly rewards;
                                    zero spend means no penalty at all.
            r = 1  (at budget):     penalty = cost_weight.
            1 < r <= over_budget_ratio: penalty climbs linearly to 1.0.
            r >  over_budget_ratio:     penalty stays 1.0.

        The final score is ``accuracy ? 1 - penalty : 0``, so it always lives
        in [0, 1]: full marks at zero spend, cost_weight at budget parity,
        monotonically lower while overspending, 0 at/after over_budget_ratio.
        Underspending is rewarded and overspending is punished, both without
        cliffs.
        """
        if ratio <= 0:
            return 0.0
        if ratio <= 1.0:
            return self.cost_weight * ratio
        span = self.over_budget_ratio - 1.0
        if span <= 0:
            return 1.0
        overshoot = (ratio - 1.0) / span
        return min(1.0, self.cost_weight + (1.0 - self.cost_weight) * overshoot)

    def scoring_criteria(self) -> str:
        return _CTXOPT_SCORING_CRITERIA

    async def _evaluate(
        self,
        data_inst: DataInst,
        system_result: SystemResult,
    ) -> EvaluationResult:
        """Not used — all evaluation goes through evaluate_batch via subprocess."""
        raise NotImplementedError(
            "ContextOptEvaluator._evaluate is not used; "
            "call evaluate_batch instead, which uses subprocess evaluate.py"
        )

    async def evaluate_batch(
        self,
        data_list: list[DataInst],
        system_results: list[SystemResult],
        **kwargs,
    ) -> list[EvaluationResult]:
        """Score all cases via subprocess calling evaluate.py.

        Keyword args:
            tmp_dir: The optimizer's temporary directory for this cycle; the
                rollout root is ``<tmp_dir>/generate`` (the generate.py
                workspace written by ContextOptSystem).
        """
        if len(data_list) != len(system_results):
            raise ValueError(
                f"data_list length ({len(data_list)}) != "
                f"system_results length ({len(system_results)})"
            )

        tmp_dir = kwargs.get("tmp_dir")
        if not tmp_dir:
            raise ValueError("tmp_dir is required for ContextOptEvaluator.evaluate_batch")

        rollout_root = rollout_workspace(tmp_dir)
        # NOTE: --token-budget/--cost-weight are deliberately NOT forwarded —
        # the script scores with its own official defaults for archival, and
        # _read_evaluation re-derives cost_score/weighted_score from (accuracy,
        # total_tokens) with THIS evaluator's constants. That keeps the two
        # knobs a pure read-time config: changing them re-scores old
        # evaluation.json files without re-running any rollouts.
        cmd = [
            self.agentbase_python,
            os.path.join(self.scripts_dir, "evaluate.py"),
            "--rollout", rollout_root,
            "--cases", self.cases,
            "--workers", str(self.workers),
        ]

        logger.info(
            "Running evaluate.py on %s (token_budget=%d, cost_weight=%.2f)",
            rollout_root, self.token_budget, self.cost_weight,
        )
        t0 = time.monotonic()
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.agentbase_root,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        elapsed = time.monotonic() - t0
        if process.returncode != 0:
            logger.error(
                "evaluate.py failed (exit code %d) in %.1fs:\nstdout: %s\nstderr: %s",
                process.returncode, elapsed,
                stdout.decode("utf-8", errors="replace")[:2000],
                stderr.decode("utf-8", errors="replace")[:2000],
            )
        else:
            logger.info("evaluate.py completed in %.1fs", elapsed)

        # Read back the per-case evaluation.json files written next to each
        # rollout.json and assemble the EvaluationResults.
        results: list[EvaluationResult] = []
        for data_inst in data_list:
            eval_path = os.path.join(rollout_root, data_inst.id, "evaluation.json")
            results.append(self._read_evaluation(eval_path, data_inst.id))

        graded = sum(1 for r in results if r.reason != "evaluation_file_missing")
        avg = sum(r.score for r in results) / len(results) if results else 0.0
        logger.info(
            "Eval results: %d/%d graded, avg weighted_score=%.3f (%.1fs)",
            graded, len(results), avg, elapsed,
        )
        return results

    def _read_evaluation(self, eval_path: str, data_id: str) -> EvaluationResult:
        """Convert one evaluation.json written by evaluate.py into an EvaluationResult."""
        if not os.path.isfile(eval_path):
            logger.warning("evaluation.json not found for %s at %s", data_id, eval_path)
            return EvaluationResult(
                data_id=data_id,
                metric_name="ctxopt_weighted",
                score=0.0,
                reason="evaluation_file_missing",
            )

        with open(eval_path, encoding="utf-8") as f:
            data = json.load(f)

        accuracy = data.get("accuracy")
        total_tokens = data.get("total_tokens") or 0
        # Token split by billing category; fall back to counting everything
        # as input when the script did not archive the split.
        input_tokens = data.get("input_tokens")
        if input_tokens is None:
            input_tokens = total_tokens
        output_tokens = data.get("output_tokens") or 0
        cache_read_tokens = data.get("cache_read_input_tokens") or 0

        metrics: dict[str, float] = {}
        # Keep accuracy visible to consumers (evolution descriptors,
        # proposer analysis) alongside the headline weighted score.
        if accuracy is not None:
            metrics["eval.accuracy"] = float(accuracy)

        # Cost scoring happens HERE, not in evaluate.py: the cost is scored
        # in MONEY — real billing prices weight the three token streams
        # (input / cache-hit / output), then the yuan cost is normalized by
        # ``cost_budget_yuan``. Underspending is linearly rewarded, at
        # budget parity an accurate answer keeps 1 - cost_weight,
        # overspending climbs linearly to 0 at over_budget_ratio and
        # saturates there. Changing prices/constants later re-scores
        # existing evaluation.json files without new rollouts.
        cost_yuan = self.cost_in_yuan(input_tokens, output_tokens, cache_read_tokens)
        cost_ratio = cost_yuan / self.cost_budget_yuan
        metrics["eval.cost_yuan"] = cost_yuan

        # Baseline-relative ratio stays available as a METRIC only: it is the
        # complexity-invariant signal MAP-Elites bins on (task difficulty
        # cancels in the division), but it does not enter the score.
        penalty = self.cost_penalty(cost_ratio)
        weighted = max(0.0, 1.0 - penalty) if accuracy == 1.0 else 0.0
        metrics["eval.cost_penalty"] = penalty
        compaction = data.get("compaction_repaired") or {}
        if compaction.get("compact_calls") is not None:
            metrics["eval.compact_calls"] = float(compaction["compact_calls"])

        # The reason must explain the FULL score, not just accuracy: the
        # script's `reason` only says why the answer was judged right/wrong;
        # append the cost term so a "correct" answer with a low score is never
        # mysterious (and vice versa).
        accuracy_reason = (data.get("reason") or "no_reason").strip()
        if accuracy == 1.0:
            reason = (
                f"{accuracy_reason}; accurate, "
                f"cost ¥{cost_yuan:.2f} = in {input_tokens} x¥{self.price_input:g} "
                f"+ cache_hit {cache_read_tokens} x¥{self.price_cache_read:g} "
                f"+ out {output_tokens} x¥{self.price_output:g} (per 1M), "
                f"x{cost_ratio:.2f} of budget, penalty={penalty:.3f}"
            )
            if cost_ratio > 0 and cost_ratio >= self.over_budget_ratio:
                # Make the zero-score cause explicit: the answer was right
                # but the overspend limit wiped it out.
                reason += f", overspend limit hit (>=x{self.over_budget_ratio:g} budget) -> score 0"
        else:
            reason = f"{accuracy_reason}; inaccurate, cost ignored"

        return EvaluationResult(
            data_id=data_id,
            metric_name="ctxopt_weighted",
            score=weighted,
            reason=reason,
            metrics=metrics,
        )
