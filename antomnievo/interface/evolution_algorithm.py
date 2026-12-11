from __future__ import annotations

from abc import ABC, abstractmethod

from antomnievo.interface.candidate_store import CandidateStore
from antomnievo.model.antomnievo_data import CandidateAcceptanceContext, CandidateDecision


class EvolutionAlgorithm(ABC):
    """Evolutionary algorithm for candidate population management.

    Holds a CandidateStore for population state. Other modules may also
    access the same store directly — the store is shared infrastructure,
    not private to the EA.

    Two required methods and two optional gates:

        select(num)                    Who should we mutate next?
        eliminate()                    Who leaves the population after a slot?

        accept_candidate(ctx)          Is the freshly proposed child worth a
                                       validation run? (called BEFORE val)
        is_reflection_result_acceptable May the mara-chain winner replace its
                                       parent? (called AFTER reflection has
                                       already won on score)

    The gates default to "no opinion" so existing EAs keep their behavior.
    """

    def __init__(self, candidate_store: CandidateStore):
        self.candidate_store = candidate_store

    @property
    def name(self) -> str:
        return self.__class__.__name__

    @abstractmethod
    def select(self, num: int = 1) -> list[str]:
        """Select candidate_ids from the current population for improvement.

        Args:
            num: Number of candidates to select.

        Returns:
            List of candidate_ids, length <= num. Empty if no candidate is currently
            eligible — the scheduler treats `[]` as "no work right now, wait for
            in-flight slots".
        """
        ...

    @abstractmethod
    def eliminate(self) -> list[tuple[str, str]]:
        """Eliminate weak candidates from the population.

        Synchronous. Callers are responsible for serializing concurrent invocations
        (e.g. behind an external lock) when running multiple evolution slots in
        parallel — the EA itself does NOT lock.

        Returns:
            List of (candidate_id, reason) for each eliminated candidate.
        """
        ...

    def accept_candidate(self, ctx: CandidateAcceptanceContext) -> CandidateDecision:
        """FIRST gate — is this newly proposed child worth a validation run?

        Called by the optimizer after the child and its parent were rolled out on
        the SAME training batch, and BEFORE the val set is touched. It decides
        whether to spend a val rollout on the child; it does NOT decide archive
        membership (``eliminate`` does that after val scores exist).

        Default: no opinion. The optimizer applies its usual rule — accept if the
        child clears ``min_improvement_per_batch`` (or is perfect), otherwise
        enter the reflection chain / retire.

        When to override
        ----------------
        - Quality-diversity: accept a child that loses a little score but opens a
          new behavior niche (see ``MapElitesEvolutionAlgorithm``).
        - Hard budget: return ``REJECT`` for a child that violates a cost cap the
          parent respected, so it never consumes a val rollout.
        - Any task-specific rule that cannot be expressed as a batch-score delta.

        When NOT to override
        --------------------
        - Plain hill-climbing / Pareto: the default "child must beat parent" rule
          is already correct; return ``DEFAULT``.
        - If you only want to *reorder* candidates, do it in ``select`` / ``eliminate``
          instead of widening the acceptance gate.

        Implementations MUST be synchronous: the optimizer calls this between
        awaits and relies on asyncio's single-threaded scheduling.

        Returns:
            ``DEFAULT`` to fall back to the standard rule, ``ACCEPT`` to accept
            immediately (skipping reflection), or ``REJECT`` to retire immediately
            (also skipping reflection).
        """
        return CandidateDecision.DEFAULT

    def is_reflection_result_acceptable(
        self,
        root_metrics: dict[str, float],
        child_metrics: dict[str, float],
    ) -> bool:
        """SECOND gate — may the mara-chain winner replace its parent?

        Called only after reflection has already found a child that beats the
        original parent on SCORE. Returning False rejects the whole chain even
        though its score is higher; the parent remains pending and the chain
        members are retired.

        This is the place to enforce "improve score without leaving the niche".
        Without it, a reflection fix can buy score with a large token/latency
        increase, which is bad for a quality-diversity archive: within a coarse
        cost bin the cheaper elite is replaced by a more expensive one, and the
        cell's cost advantage silently disappears.

        When to override
        ----------------
        - Quality-diversity / MAP-Elites: veto a score win whose cost leaves the
          target band (see ``MapElitesEvolutionAlgorithm``).
        - Hard budget: veto a score win that exceeds a cost cap.
        - Domain rule: e.g. never trade away a required capability for score.

        When NOT to override
        --------------------
        - Plain hill-climbing / Pareto: a higher score is always acceptable;
          vetoing would silently discard real improvements.
        - If you want reflection to freely explore cost, leave this returning True.

        Args:
            root_metrics: batch-aggregated metrics of the chain root (the original
                parent): ``system.tokens``, ``system.latency``, custom keys.
            child_metrics: batch-aggregated metrics of the chain winner.

        Returns:
            True to accept the score win, False to reject the entire chain.
        """
        return True
