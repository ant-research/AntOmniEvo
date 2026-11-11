"""AppWorld evaluator that folds per-task latency into the score.

Reuses ``AppWorldEvaluator`` for the expensive part (running
``appworld-eval-batch`` as a subprocess). Only two things are overridden:

- ``scoring_criteria()``: appends the latency-penalty formula, so the proposer
  (analysis prompt) sees latency as part of the objective.
- ``evaluate_batch()``: after the base pass/fail results are produced, applies a
  bounded multiplicative latency penalty to each task's score and records the
  breakdown in ``EvaluationResult.metrics`` / ``reason``.

Formula — piecewise-convex tiered penalty (tier table below)::

    final = max(0, accuracy * (1 - penalty(latency / budget)))

- ``accuracy`` is 1.0 only when all test requirements pass, else 0.0.
- The penalty applies ONLY when accuracy = 1.0 (the task is correct).
  A failed task scores 0.0 and is not penalized further — its reported
  ``eval.latency_penalty`` is 0.
- The comfortable tier (latency <= budget) has ZERO penalty.
- Each later tier removes a larger fraction than the previous one
  (convex, ever-steeper). Within a tier the penalty interpolates linearly,
  so the curve is continuous — no score jumps at tier boundaries.
- Beyond the last tier the score is 0 and never goes negative.
- At equal accuracy, lower latency is strictly better.

This keeps the score in ``[0, 1]`` (so existing ``min_improvement_per_batch``
and MAP-Elites score bins still work) while making "fast but correct" strictly
better than "slow but correct".
"""

from __future__ import annotations

import itertools
import logging

from antomnievo.evaluator.appworld.appworld_evaluator import AppWorldEvaluator
from antomnievo.interface.data_inst import DataInst
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.metrics import trajectory_duration
from antomnievo.model.system_result import SystemResult

logger = logging.getLogger(__name__)

_DEFAULT_LATENCY_BUDGET_SECONDS = 120.0
# (multiple_of_budget, penalty_fraction) breakpoints of the piecewise-linear
# convex penalty. Tier 1 is the comfortable tier (zero penalty); each later
# tier steeper than the previous; the last breakpoint MUST have penalty 1.0 —
# it is the zero point (and everything slower scores 0).
_DEFAULT_PENALTY_TIERS: tuple[tuple[float, float], ...] = (
    (1.0, 0.0),
    (2.0, 0.10),
    (4.0, 0.35),
    (8.0, 1.0),
)


class AppWorldLatencyPenaltyEvaluator(AppWorldEvaluator):
    """AppWorld evaluator with a tiered convex latency penalty on the score."""

    def __init__(
        self,
        *args,
        latency_budget_seconds: float = _DEFAULT_LATENCY_BUDGET_SECONDS,
        penalty_tiers: tuple[tuple[float, float], ...] | list[tuple[float, float]] = _DEFAULT_PENALTY_TIERS,
        **kwargs,
    ):
        """
        Args:
            *args: Forwarded to ``AppWorldEvaluator`` (appworld_python, etc.).
            latency_budget_seconds: Per-task latency of the comfortable tier's
                upper bound — at or below it a correct task loses nothing.
                Must be > 0.
            penalty_tiers: Breakpoints ``(multiple_of_budget, penalty)``
                of the piecewise-linear convex penalty, e.g.
                ``((1.0, 0.0), (2.0, 0.10), (4.0, 0.35), (8.0, 1.0))``
                with a 120s budget means: <=120s free; 120-240s loses up to
                0.10; 240-480s up to 0.35; 480-960s up to 1.0 (score 0);
                >960s scores 0. Must start with penalty 0.0, be strictly
                increasing in both columns, and END with penalty exactly 1.0
                (the zero point).
            **kwargs: Forwarded to ``AppWorldEvaluator``.
        """
        if latency_budget_seconds <= 0:
            raise ValueError("latency_budget_seconds must be > 0")
        self._validate_tiers(penalty_tiers)
        super().__init__(*args, **kwargs)
        self.latency_budget_seconds = latency_budget_seconds
        self.penalty_tiers: tuple[tuple[float, float], ...] = tuple(
            (float(m), float(p)) for m, p in penalty_tiers
        )

    @staticmethod
    def _validate_tiers(tiers) -> None:
        if len(tiers) < 2:
            raise ValueError("penalty_tiers needs at least (comfortable, zero) breakpoints")
        if tiers[0][1] != 0.0:
            raise ValueError("penalty_tiers must start with penalty 0.0 (comfortable tier)")
        prev_m, prev_p = tiers[0]
        for m, p in tiers[1:]:
            if not (m > prev_m and 0.0 < p <= 1.0 and p > prev_p):
                raise ValueError(
                    "penalty_tiers must be strictly increasing in multiples and penalties"
                )
            prev_m, prev_p = m, p
        if prev_p != 1.0:
            raise ValueError("penalty_tiers must end with penalty exactly 1.0 (the zero point)")

    @property
    def _zero_latency_seconds(self) -> float:
        """Latency at which a passed task's score reaches exactly 0."""
        return self.latency_budget_seconds * self.penalty_tiers[-1][0]

    def _penalty_fraction(self, latency: float) -> float:
        """Convex piecewise-linear penalty in [0, 1] for a concrete latency."""
        ratio = latency / self.latency_budget_seconds
        tiers = self.penalty_tiers
        if ratio <= tiers[0][0]:
            return 0.0
        if ratio >= tiers[-1][0]:
            return 1.0
        for (m0, p0), (m1, p1) in itertools.pairwise(tiers):
            if ratio <= m1:
                return p0 + (p1 - p0) * (ratio - m0) / (m1 - m0)
        return 1.0  # unreachable, defensive

    def _tier_table_lines(self) -> list[str]:
        """Human-readable tier table in absolute seconds for prompts."""
        lines = ["latency -> score fraction kept (correct tasks only):"]
        budget = self.latency_budget_seconds
        rows = [(m * budget, 1.0 - p) for m, p in self.penalty_tiers]
        lines.append(f"  <= {rows[0][0]:.0f}s : full score (comfortable tier, no penalty)")
        for (s0, f0), (s1, f1) in itertools.pairwise(rows):
            lines.append(f"  {s0:.0f}s - {s1:.0f}s : {f0:.2f} -> {f1:.2f} of the score")
        lines.append(f"  > {self._zero_latency_seconds:.0f}s : score 0")
        return lines

    def scoring_criteria(self) -> str:
        """Base AppWorld criteria + the exact tiered latency-penalty table."""
        tiers_text = "\n".join(self._tier_table_lines())
        return (
            super().scoring_criteria()
            + f"""
## Latency Penalty (final score)

final_score = max(0, accuracy * (1 - penalty(latency)))

- accuracy = 1.0 only when ALL test requirements pass, else 0.0.
- latency = end-to-end task wall time in seconds (trajectory span bounds).
- The penalty is applied ONLY when accuracy = 1.0 (the task is correct).
  A failed task scores 0.0 and its latency is NOT penalized further.
{tiers_text}
- The penalty grows ever steeper tier by tier; the table values are
  exact (linear within each tier, continuous at the boundaries).
- At equal accuracy, lower latency is strictly better.
- Do NOT trade accuracy away for speed.
"""
        )

    async def evaluate_batch(
        self,
        data_list: list[DataInst],
        system_results: list[SystemResult],
        **kwargs,
    ) -> list[EvaluationResult]:
        """Run the base evaluator, then rescore each task with the latency penalty.

        The base evaluator returns results in ``data_list`` order; we still look
        latency up by ``data_id`` so the override is order-independent.
        """
        base_results = await super().evaluate_batch(data_list, system_results, **kwargs)

        latency_by_id: dict[str, float | None] = {}
        for data_inst, system_result in zip(data_list, system_results, strict=False):
            latency_by_id[data_inst.id] = self._task_latency(system_result)

        adjusted: list[EvaluationResult] = []
        for result in base_results:
            latency = latency_by_id.get(result.data_id)
            accuracy = result.score
            final, penalty, ratio = self._penalized_score(accuracy, latency)
            adjusted.append(
                result.model_copy(
                    update={
                        "score": final,
                        "reason": self._format_reason(
                            result.reason, accuracy, latency, penalty, ratio, final
                        ),
                        "metrics": {
                            **result.metrics,
                            "eval.accuracy": accuracy,
                            "eval.latency_penalty": penalty,
                            "eval.latency_ratio": ratio,
                        },
                    }
                )
            )

        if adjusted:
            avg = sum(r.score for r in adjusted) / len(adjusted)
            logger.info(
                "Latency-penalized scores: %d tasks, avg=%.4f "
                "(budget=%.1fs, tiers=%s)",
                len(adjusted),
                avg,
                self.latency_budget_seconds,
                self.penalty_tiers,
            )
        return adjusted

    @staticmethod
    def _task_latency(system_result: SystemResult) -> float | None:
        """Per-task latency: trajectory span bounds, then an explicit metric."""
        latency = trajectory_duration(system_result.trajectory)
        if latency is None:
            latency = system_result.metrics.get("system.latency")
        return None if latency is None else max(0.0, float(latency))

    def _penalized_score(
        self,
        accuracy: float,
        latency: float | None,
    ) -> tuple[float, float, float]:
        """Return ``(final_score, penalty_fraction, latency_ratio)``.

        The penalty is applied ONLY to correct tasks (accuracy > 0). A failed
        task scores 0.0 and reports penalty 0.0 — latency cannot make a wrong
        answer even worse. ``latency_ratio = latency / budget`` is reported
        unclamped for diagnostics.

        The penalty follows the tiered convex curve (comfortable tier free,
        ever-steeper tiers after), floored so the final score never goes
        negative.

        Missing latency -> no penalty (ratio/penalty 0, score = accuracy).
        """
        if latency is None:
            return accuracy, 0.0, 0.0
        ratio = latency / self.latency_budget_seconds
        if accuracy <= 0.0:
            return 0.0, 0.0, ratio
        penalty = self._penalty_fraction(latency)
        final = max(0.0, accuracy * (1.0 - penalty))
        return final, penalty, ratio

    def _format_reason(
        self,
        base_reason: str,
        accuracy: float,
        latency: float | None,
        penalty: float,
        ratio: float,
        final: float,
    ) -> str:
        """Append a machine-readable score breakdown to the base reason."""
        latency_text = "n/a" if latency is None else f"{latency:.1f}s"
        return (
            f"{base_reason}; accuracy={accuracy:.3f}; latency={latency_text}; "
            f"budget={self.latency_budget_seconds:.1f}s; latency_ratio={ratio:.3f}; "
            f"penalty={penalty:.3f}; final={final:.3f}"
        )
