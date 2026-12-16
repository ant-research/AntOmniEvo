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
Answer accuracy, linear money budget, and a wall-time over-line guard. Per case
(0.0 to 1.0): inaccurate answers score 0. For accurate answers the
cost penalty rises LINEARLY from zero with money spent — the SAME
absolute schedule on every case: the over-line is ¥120
(absolute_over_line_yuan; 3x the ¥40 per-case baseline anchor), and the
penalty is cost_weight(0.5) x cost/¥120 — a ¥40 case keeps 1 - 0.5x(40/120)
~= 5/6 score, at or above ¥120 the answer keeps nothing. There is no
per-case allowance: a heavy case must stay cheap in absolute yuan,
exactly like a light one.
Wall time is an ABSOLUTE guard, not a gradient: free below 900s,
punishing linearly to a zero score at 1800s — a policy
cannot trade runtime for other metrics past half an hour per case. The score asks: cheaper, at least as
accurate, and free of pathological runtime.

BILLING NOTE (mandated cost model — use these numbers, not intuitions):
Input is billed per token at ¥10/1M and output at ¥50/1M. CACHE TOKENS ARE
EXCLUDED FROM THE MODEL: every prompt token counts at the flat ¥10 input
rate regardless of whether the provider served it from cache. Cache hit
ratio is run-environment luck (server restarts wipe it; identical policies
measure differently across runs — measured 1.11x vs 1.46x baseline for the
IDENTICAL policy), so it is not an optimization signal: it never enters
the score, the cost, or a feature axis. eval.cache_hit_ratio remains in
the metrics map as a pure POST-HOC diagnostic.
- What the money measures is deterministic given the policy: the total
  prompt volume the policy forwards each turn. A compaction firing costs
  the summary tokens it emits (x¥50 as output) plus the re-sent kept
  material, and saves every later turn's full-price re-send of the spans
  it dropped — push tokens out of the prompt or pay ¥10/M forwarding them.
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

# Defaults matching the external evaluate.py. Fallback cost anchor window:
# GLM-5.2 configured context window (matches the server-side should_compact
# context_window_source=configured value the baselines actually ran with).
_DEFAULT_TOKEN_BUDGET = 202752  # GLM-5.2 202752-token window
_DEFAULT_COST_WEIGHT = 0.5
_DEFAULT_TIME_WEIGHT = 0.25
# Billing prices in yuan per 1M tokens: input (cache-inclusive; cache is NOT
# priced separately — see the module BILLING NOTE) / output.
_PRICE_INPUT = 10.0
_PRICE_OUTPUT = 50.0
# Splits metadata carrying the official baseline per-case wall time: the
# time anchor is complexity-invariant by construction (each case is
# compared to ITS OWN deployment-baseline runtime), so heavy cases are not
# structurally over-penalized the way a flat per-case budget would.
_DEFAULT_SPLITS_DIR = os.path.join(
    _DEFAULT_AGENTBASE_ROOT, "local", "docs", "longbench-splits-sorted"
)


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
        over_ratio: float = 3.0,
        # Cost-base regime: "relative" anchors each case's over-line at
        # over_ratio x THAT case's official-baseline spend (difficulty-
        # invariant, but embeds the official policy's behavior in the
        # anchor); "absolute" gives EVERY case the SAME over-line,
        # configured directly in yuan via ``absolute_over_line_yuan``.
        cost_baseline_mode: str = "absolute",
        # Absolute-mode zero line: at/after this spend the accurate answer
        # scores 0; below it the cost penalty rises linearly from zero.
        absolute_over_line_yuan: float = 120.0,
        time_start_seconds: float = 900.0,   # absolute time guard: below this
        # everything is free (measured normal-policy spread: 12-615s across
        # all 57 val cases); at/after time_zero_seconds the answer zeroes.
        time_zero_seconds: float = 1800.0,
        price_input: float = _PRICE_INPUT,
        price_output: float = _PRICE_OUTPUT,
        time_weight: float = _DEFAULT_TIME_WEIGHT,
        splits_dir: str = _DEFAULT_SPLITS_DIR,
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
        # Saturation multiple for BOTH budget axes: 3x the case's official
        # baseline (cost or runtime) is the hard over-line — at/after it
        # the accurate answer's score is still 0.
        self.over_ratio = over_ratio
        self.cost_baseline_mode = cost_baseline_mode
        self.absolute_over_line_yuan = float(absolute_over_line_yuan)
        self.time_start_seconds = time_start_seconds
        self.time_zero_seconds = time_zero_seconds
        # Billing prices (yuan per 1M tokens). Cost is scored in MONEY, not
        # raw token counts: output is 5x as expensive as input. Cache tokens
        # carry NO separate price — every prompt token bills at price_input
        # (see the module BILLING NOTE for why cache is excluded).
        self.price_input = price_input
        self.price_output = price_output
        # TIME term: same through-zero linear shape as cost, anchored at
        # THIS case's official baseline wall time from the split metadata.
        # NOT redundant with cost — frequent compaction cuts forwarded
        # history (spend) while multiplying summarizer calls (runtime).
        self.time_weight = time_weight
        self.splits_dir = splits_dir
        self._baseline_elapsed: dict[str, float] | None = None

    def baseline_elapsed(self, case_id: str) -> float | None:
        """Official deployment-baseline wall time (seconds) for one case.

        Union of train/val/test split records; None when the case is absent
        (stray/manual cases simply skip the time term) or the split files
        are unavailable.
        """
        return self._baseline_record(case_id).get("elapsed")

    def baseline_cost_yuan(self, case_id: str) -> float | None:
        """Official deployment-baseline MONEY spent on one case (yuan), from
        the split metadata's recorded token streams at the same billing
        prices used to score the candidate. This is the per-case COST anchor
        — the exact symmetric twin of ``baseline_elapsed``: heavy cases get
        heavy anchors, so the spend ratio is difficulty-invariant and the
        score asks "cheaper than the CURRENT deployment on THIS case?",
        not "cheaper than a fixed window budget?".
        """
        return self._baseline_record(case_id).get("cost_yuan")

    def _baseline_record(self, case_id: str) -> dict:
        """Lazily build {case_id: {elapsed, cost_yuan}} from the split files."""
        if self._baseline_elapsed is None:
            table: dict[str, dict] = {}
            for split in ("train.json", "val.json", "test.json"):
                path = os.path.join(self.splits_dir, split)
                try:
                    with open(path, encoding="utf-8") as f:
                        recs = json.load(f)
                except (OSError, ValueError):
                    continue
                for rec in recs:
                    cid = rec.get("case_id")
                    if not cid:
                        continue
                    entry = {}
                    if rec.get("elapsed_seconds"):
                        entry["elapsed"] = float(rec["elapsed_seconds"])
                    try:
                        entry["cost_yuan"] = self.cost_in_yuan(
                            rec.get("input_tokens") or 0,
                            rec.get("output_tokens") or 0,
                            rec.get("cached_tokens") or 0,
                        )
                        if entry["cost_yuan"] <= 0:
                            entry.pop("cost_yuan")
                    except (TypeError, ValueError):
                        pass
                    if entry:
                        table[cid] = entry
            if not table:
                logger.warning(
                    "No baseline metadata found under %s; per-case anchors off", self.splits_dir)
            self._baseline_elapsed = table
        return self._baseline_elapsed.get(case_id) or {}

    def cost_in_yuan(
        self, input_tokens: int | float, output_tokens: int | float,
        cache_read_tokens: int | float,
    ) -> float:
        """Monetary cost of one rollout, in yuan:
        (input x P_in + output x P_out) / 1M.

        Cache tokens are EXCLUDED from the model by design: the cache hit
        ratio is run-environment luck (server restarts wipe it; the SAME
        policy measures differently across runs), not a property of the
        policy, so rewarding it would make the fitness and the MAP-Elites
        cost band track cache state instead of strategy quality. Every
        prompt token bills flat at P_in — the money is deterministic given
        the policy: it measures only how much prompt volume the policy
        forwards and how much it emits. ``cache_read_tokens`` is accepted
        (callers' usage records carry it) and ignored; the
        eval.cache_hit_ratio diagnostic is reported separately and never
        enters this formula."""
        return (input_tokens * self.price_input + output_tokens * self.price_output) / 1_000_000

    @property
    def cost_budget_yuan(self) -> float:
        """FALLBACK cost anchor in yuan: what the ``token_budget`` would cost
        if spent entirely as fresh input tokens at the input price. Used
        only in the relative regime, for cases without official-baseline
        metadata. The absolute regime does not use this anchor — its line
        is ``absolute_over_line_yuan``."""
        return self.token_budget * self.price_input / 1_000_000

    def _through_zero_penalty(self, value: float, baseline: float, weight: float, axis: str = "cost") -> float:
        """The scoring shape for BOTH budget axes (cost and wall time):

            over-line = over_ratio * baseline            (default 3x the
                                                          case's official
                                                          deployment number)
            value >= over-line :  penalty = 1.0          — answer discounted
                                                          to zero; "超支线".
            otherwise        :  penalty = weight * value / over-line

        Linear FROM ZERO — every yuan/second saved is the same absolute
        credit, spending the full baseline pays weight/over_ratio, and at
        the line the term saturates. At baseline parity (value=baseline) the
        penalty is weight/3: e.g. cost 0.5/3≈0.167 + time 0.25/3≈0.083 → a
        deployment-replica scores ~0.75 for an accurate answer.
        """
        if baseline <= 0 or weight <= 0 or value <= 0:
            return 0.0
        over_line = (self.time_over_ratio if axis == "time" else self.over_ratio) * baseline
        if value >= over_line:
            return 1.0
        return weight * value / over_line

    def cost_penalty(self, cost_yuan: float, baseline_yuan: float) -> float:
        """Cost term: linear through zero against THIS case's baseline
        spend, saturating (score 0) at 3x the baseline."""
        return self._through_zero_penalty(cost_yuan, baseline_yuan, self.cost_weight, axis="cost")

    def time_penalty(self, elapsed_seconds: float) -> float:
        """ABSOLUTE wall-time guard — no baseline, no ratios, no metadata.

        A single pair of absolute constants chosen from measured
        distributions: normal policies span 12-615s across every val case
        (headroom: start line 900s = ~1.5x the slowest normal case), while
        pathological-slow policies (hyper-frequent compaction, measured
        p90=2122s / max=3079s) blow through it. Dead zone below
        time_start_seconds; linear climb from time_weight to a full 1.0
        (zero score) at time_zero_seconds. Trades away per-case
        sensitivity for zero data dependencies and zero noise coupling —
        the cost axis remains the fine-grained gradient; this fuse only
        stops "buy other metrics with runtime" extremes."""
        if elapsed_seconds <= 0 or self.time_weight <= 0:
            return 0.0
        start, full = self.time_start_seconds, self.time_zero_seconds
        if elapsed_seconds <= start:
            return 0.0
        if elapsed_seconds >= full or full <= start:
            return 1.0 if full > start else 0.0
        ramp = (elapsed_seconds - start) / (full - start)
        return self.time_weight + (1.0 - self.time_weight) * ramp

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

    def _failure_charge(self, eval_path: str, data_id: str) -> tuple[float, str]:
        """Money to bill a case that produced no gradeable result.

        Failure must not be free on the cost axis — the score side already
        zeroes it, but skipping the money would make a crash-prone policy look
        ARTIFICIALLY cheap (and in MAP-Elites, cheap survives). Bill:

          1. actual partial usage from the sibling rollout.json when the SSE
             stream carried at least one end frame (mid-mortem crash), else
          2. the SAME per-case anchor the penalty path uses for this case
             (official baseline in relative mode, the absolute line's
             base in absolute mode) — a floor for never-metered spend,
             never less than what the deployment baseline would burn.
        """
        rollout_path = os.path.join(os.path.dirname(eval_path), "rollout.json")
        try:
            with open(rollout_path, encoding="utf-8") as f:
                rollout = json.load(f) or {}
            if rollout.get("input_tokens"):
                charge = self.cost_in_yuan(
                    rollout["input_tokens"],
                    rollout.get("output_tokens") or 0,
                    rollout.get("cache_read_input_tokens") or 0,
                )
                return charge, "billed metered usage from partial rollout"
        except (OSError, ValueError):
            pass
        if self.cost_baseline_mode == "relative":
            charge = self.baseline_cost_yuan(data_id) or self.cost_budget_yuan
            return charge, "no metered usage; billed the official baseline anchor"
        return (
            self.absolute_over_line_yuan / max(self.over_ratio, 1e-9),
            "no metered usage; billed the absolute over-line anchor",
        )

    def _read_evaluation(self, eval_path: str, data_id: str) -> EvaluationResult:
        """Convert one evaluation.json written by evaluate.py into an EvaluationResult."""
        if not os.path.isfile(eval_path):
            logger.warning("evaluation.json not found for %s at %s", data_id, eval_path)
            charge, note = self._failure_charge(eval_path, data_id)
            return EvaluationResult(
                data_id=data_id,
                metric_name="ctxopt_weighted",
                score=0.0,
                reason=f"evaluation_file_missing; {note} (¥{charge:.2f})",
                # accuracy 0 keeps the FULL case set as the denominator for
                # eval.accuracy (a missing case is wrong, not absent) and
                # cost_yuan keeps the money in the aggregates.
                metrics={"eval.accuracy": 0.0, "eval.cost_yuan": float(charge)},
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

        # Scoring happens HERE, not in evaluate.py. Both budget axes use the
        # same shape: LINEAR THROUGH ZERO against THIS case's official
        # deployment baseline, with a hard over-line at over_ratio (3x)
        # where the accurate answer's score drops to 0. Every yuan/second
        # saved is the same absolute credit; spending the full baseline
        # pays weight/over_ratio on that axis. Cases without baseline
        # metadata: cost falls back to the static window budget anchor,
        # time simply drops its term. Changing prices/constants later
        # re-scores existing evaluation.json files without new rollouts.
        cost_yuan = self.cost_in_yuan(input_tokens, output_tokens, cache_read_tokens)
        if self.cost_baseline_mode == "relative":
            cost_baseline = self.baseline_cost_yuan(data_id) or self.cost_budget_yuan
        else:
            # Absolute regime: one uniform yuan line for every case,
            # configured directly (¥30 by default). _through_zero_penalty
            # computes over_line = over_ratio x baseline, so hand it the
            # anchor that reproduces the configured line exactly.
            cost_baseline = self.absolute_over_line_yuan / max(self.over_ratio, 1e-9)
        cost_ratio = cost_yuan / max(cost_baseline, 1e-9)
        metrics["eval.cost_yuan"] = cost_yuan

        penalty = self.cost_penalty(cost_yuan, cost_baseline)
        # TIME term: elapsed is read from the sibling rollout.json. It is
        # NOT redundant with cost — aggressive compaction can keep spend
        # flat while exploding wall time (measured 0.96x baseline cost at
        # 9.29x runtime), and only this term catches that tradeoff.
        elapsed_seconds = None
        rollout_errors: list = []
        rollout_path = os.path.join(os.path.dirname(eval_path), "rollout.json")
        try:
            with open(rollout_path, encoding="utf-8") as f:
                rollout = json.load(f) or {}
            elapsed_seconds = rollout.get("elapsed_seconds")
            rollout_errors = list(rollout.get("errors") or [])
        except (OSError, ValueError):
            pass
        case_timeout = next((e for e in rollout_errors if str(e).startswith("case_timeout_")), None)
        if case_timeout:
            # Killed by generate.py's case watchdog (mirrors time_zero_seconds):
            # the record is complete and deliberately zero-scored with an
            # explicit timeout reason — distinguishes "hanged/zombie case"
            # from "answered wrong". The burned money still rides along
            # (cost was metered before the kill) and accuracy joins the
            # full-denominator convention: timed out means wrong.
            reason = f"{case_timeout}: case wall-clock exceeded the hard cap, terminated by watchdog, scored 0"
            return EvaluationResult(
                data_id=data_id,
                metric_name="ctxopt_weighted",
                score=0.0,
                reason=reason,
                metrics={"eval.case_timeout": 1.0,
                         "eval.accuracy": 0.0,
                         "eval.cost_yuan": cost_yuan,
                         **({"eval.elapsed_seconds": float(elapsed_seconds)} if elapsed_seconds else {})},
            )
        time_pen = 0.0
        if elapsed_seconds:
            time_pen = self.time_penalty(float(elapsed_seconds))
            metrics["eval.elapsed_seconds"] = float(elapsed_seconds)
            metrics["eval.time_penalty"] = time_pen
        total_pen = min(1.0, penalty + time_pen)
        weighted = max(0.0, 1.0 - total_pen) if accuracy == 1.0 else 0.0
        metrics["eval.cost_penalty"] = penalty
        metrics["eval.cost_ratio"] = cost_ratio
        compaction = data.get("compaction_repaired") or {}
        compact_calls = compaction.get("compact_calls")
        if compact_calls is not None:
            metrics["eval.compact_calls"] = float(compact_calls)
        # Cache hit ratio is a POST-HOC diagnostic ONLY: it never enters the
        # score, the cost, or a feature axis (see the module BILLING NOTE —
        # cache state is run luck, not policy property).
        cache_ratio = (cache_read_tokens / input_tokens) if input_tokens else None
        if cache_ratio is not None:
            metrics["eval.cache_hit_ratio"] = cache_ratio

        # The reason must explain the FULL score, not just accuracy: the
        # script's `reason` only says why the answer was judged right/wrong;
        # append the cost term so a "correct" answer with a low score is never
        # mysterious (and vice versa). The bill rides on BOTH verdicts —
        # wrong-answer analyses also propose cost actions, so hiding the
        # money from them starves exactly the proposals that need it.
        bill_note = (
            f"cost ¥{cost_yuan:.2f} = in {input_tokens} x¥{self.price_input:g} "
            f"+ out {output_tokens} x¥{self.price_output:g} (per 1M, cache excluded), "
            f"x{cost_ratio:.2f} of ¥{cost_baseline:.4g} baseline, penalty={penalty:.3f}"
        )
        accuracy_reason = (data.get("reason") or "no_reason").strip()
        if accuracy == 1.0:
            reason = f"{accuracy_reason}; accurate, {bill_note}"
            if elapsed_seconds:
                reason += (
                    f", {elapsed_seconds:.0f}s wall ({'guard-free' if time_pen == 0 else f'time_penalty={time_pen:.3f}'}), "
                    f"total_penalty={total_pen:.3f}")
                if time_pen == 1.0:
                    reason += f", time guard saturated (>={self.time_zero_seconds:g}s) -> score 0"
            if cost_ratio >= self.over_ratio:
                # Make the zero-score cause explicit: the answer was right
                # but the overspend limit wiped it out.
                reason += f", cost over-line hit (>=x{self.over_ratio:g} baseline) -> score 0"
        else:
            reason = f"{accuracy_reason}; inaccurate, {bill_note} (ignored for this case's score)"

        return EvaluationResult(
            data_id=data_id,
            metric_name="ctxopt_weighted",
            score=weighted,
            reason=reason,
            metrics=metrics,
        )
