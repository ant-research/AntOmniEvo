import asyncio
import logging
import os
import time
from collections import Counter
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime

from antomnievo.common.utils.param_utils import extract_params
from antomnievo.interface.candidate_store import CandidateStore
from antomnievo.interface.data_inst import DataInst
from antomnievo.interface.evaluator import Evaluator
from antomnievo.interface.evolution_algorithm import EvolutionAlgorithm
from antomnievo.interface.proposer import Proposer
from antomnievo.interface.system import System
from antomnievo.model.antomnievo_data import (
    SCORE_EPS,
    AcceptedCandidate,
    CandidateAcceptanceContext,
    CandidateDecision,
    ChainNode,
    IterationRecord,
    MaraChain,
    ProposalOutcome,
    ProposalTask,
    RolloutEvalResult,
    build_iteration_record,
)
from antomnievo.model.budget import Budget, BudgetUsage
from antomnievo.model.candidate_data import CandidateMeta, RunRecord
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.metrics import (
    MetricSpec,
    aggregate_rollout_metrics,
)
from antomnievo.model.system_result import SystemResult

logger = logging.getLogger(__name__)


def _normalize_initial_artifacts_dirs(initial_artifacts_dir: "str | list[str] | None") -> list[str]:
    """Coerce the constructor's ``initial_artifacts_dir`` into a list of
    normalized absolute paths (one per root to seed). A bare string keeps the
    legacy single-root behavior (list of one); None means "no artifact
    template" (an empty-artifact root is seeded on a fresh run)."""
    if initial_artifacts_dir is None:
        return []
    if isinstance(initial_artifacts_dir, str):
        initial_artifacts_dir = [initial_artifacts_dir]
    return [os.path.normpath(os.path.abspath(d)) for d in initial_artifacts_dir]


class Optimizer:
    """Evolutionary optimization loop for agent tunable-artifact improvement.

    Uses a candidate-pool / parallel-slot scheduler. Up to ``num_proposals``
    candidates evolve concurrently, each consuming its own (epoch, dataset_index)
    progress slice of ``train_dataset``. Slots are scheduled by a single asyncio
    loop guarded by an ``asyncio.Semaphore(num_proposals)``.

    Lifecycle states (on ``CandidateMeta.state``):
      - 'pending'     — evaluated, in the pool, selectable by the EA.
      - 'evolving'    — currently occupying a slot.
      - 'unavailable' — either a pre-validation child or a retired candidate.

    Supports checkpoint resume: if candidates already exist on disk, baseline
    creation is skipped and any candidate found in 'evolving' state is reset to
    'pending' (its prior slot was lost when the process died).
    """

    def __init__(
        self,
        system: System,
        proposer: Proposer,
        evaluator: Evaluator,
        evolution_algorithm: EvolutionAlgorithm,
        candidate_store: CandidateStore,
        train_dataset: list[DataInst],
        val_dataset: list[DataInst],
        batch_size: int = 3,
        budget: Budget | None = None,
        num_proposals: int = 1,
        max_reflection_iterations: int = 0,
        min_improvement_per_batch: float = 0.0,
        perfect_score_threshold: float = 1.0,
        initial_artifacts_dir: str | None = None,
        metric_specs: dict[str, MetricSpec] | None = None,
    ):
        """
        Args:
            system: The system to optimize. Runs on each data instance and produces outputs.
            proposer: Generates mutated candidate artifacts from existing ones. Uses candidate_store
                internally to resolve candidate IDs to metadata. The proposer's own
                ``concurrency`` should be >= ``num_proposals`` for the parallelism to
                actually take effect — otherwise slots queue on the proposer's semaphore.
            evaluator: Scores system outputs against ground truth labels.
            evolution_algorithm: Selects candidates for mutation and eliminates weak ones
                (e.g. ParetoFrontierEvolutionAlgorithm). Operates only on 'pending'
                candidates — 'evolving' parents are never re-selected or eliminated.
            candidate_store: Filesystem-backed storage for candidate artifacts, run records,
                analysis, changelogs, and summaries. Configure cleanup behavior via
                ``CandidateStore(cleanup_unavailable=...)`` at construction time.
            train_dataset: Data instances used for rollout evaluation during each iteration.
                Each candidate carries its own (epoch, dataset_index) cursor; when selected
                for a slot, it consumes ``batch_size`` items starting at its
                ``dataset_index`` (or the tail-aligned ``train[n - batch_size : n]`` slice
                when the cursor is near the end, after which epoch+1 / index=0).
            val_dataset: Data instances used for validation after a candidate is accepted.
                Scores on this set determine the official avg_score.
            batch_size: Number of training instances per slot occupation.
            budget: Hard caps for the run (:class:`~antomnievo.model.budget.Budget`):
                ``max_iterations`` (slot occupations), ``max_rollouts`` (cumulative
                TRAINING data instances run; val/baseline excluded),
                ``max_system_runs`` (cumulative data instances run across ALL
                splits), ``max_tokens`` (cumulative input+output tokens across all
                phases), ``max_elapsed_seconds`` (wall-clock). Any field left
                ``None`` means unlimited on that axis. The loop opens no new slots
                once ANY set limit is reached; in-flight slots drain. ``None``
                (default) means no global cap — the loop then stops only when the
                evolution algorithm has no selectable candidate.
            num_proposals: Maximum number of candidates evolving concurrently. Each
                in-flight slot occupies one semaphore permit.
            max_reflection_iterations: When > 0, enables reflection iterations. If a proposed
                child does not clear the per-batch improvement threshold (see
                ``min_improvement_per_batch``), the optimizer creates up to this many
                additional reflection-mode children chained off the previous failure.
                The best-scoring reflection child that beats the original parent on the
                batch is then forwarded to validation. 0 disables the feature.
                initial_artifacts_dir: Local artifact dir(s) to seed root candidate(s)
                from (copytree). A str keeps the legacy single-root behavior; a
                list creates ONE ROOT PER DIR, each getting its own val baseline
                at startup (multi-root). None seeds one empty-artifact root on a
                fresh run. Resume is idempotent: requested dirs are matched
                against existing roots by absolute path, so already-seeded dirs
                are never duplicated, and a root whose baseline was interrupted
                by a crash gets it backfilled.
        min_improvement_per_batch: Required absolute batch score improvement
                (``new_sum - old_sum``) to accept a child without entering the mara
                chain. 0.0 keeps the legacy "any positive delta" behavior.
            perfect_score_threshold: Score at or above which a run/candidate counts
                as "perfect" (nothing left to improve). 1.0 (default) keeps the
                legacy exact-perfect behavior; on continuous score scales (e.g.
                e2e), cases almost never reach exact 1.0, so the legacy "perfect"
                shortcuts become dead code — lower this (e.g. 0.9) to make them
                live.
            metric_specs: Optional aggregation overrides for generic candidate
                metrics (``CandidateSummary.metrics``). Built-in ``system.tokens`` /
                ``system.latency`` are collected regardless; pass a spec to change
                mean/sum/max/min/last for a custom key.
        """
        self.system = system
        self.proposer = proposer
        self.evaluator = evaluator
        self.ea = evolution_algorithm
        self.candidate_store = candidate_store
        self.train_dataset = train_dataset
        self.val_dataset = val_dataset
        self.batch_size = batch_size
        self.budget = budget
        self.num_proposals = num_proposals
        self.statistics = candidate_store.get_statistics()
        self.max_reflection_iterations = max_reflection_iterations
        self.min_improvement_per_batch = min_improvement_per_batch
        self.perfect_score_threshold = float(perfect_score_threshold)
        self.initial_artifacts_dir = initial_artifacts_dir
        # Multi-root surface: a list yields one root PER DIR; a bare str keeps
        # the legacy single-root behavior. Normalized to absolute paths so
        # crash-resume matches requested dirs against on-disk roots
        # (CandidateMeta.source_artifacts_dir) by identity, not spelling.
        self._initial_artifacts_dirs = _normalize_initial_artifacts_dirs(initial_artifacts_dir)
        self.metric_specs = dict(metric_specs or {})

        candidate_store.append_parameters({
            "start_time": datetime.now().isoformat(),
            "system": system.name,
            "system_params": extract_params(system),
            "proposer": proposer.name,
            "proposer_params": extract_params(proposer),
            "evaluator": evaluator.name,
            "evaluator_params": extract_params(evaluator),
            "evolution_algorithm": evolution_algorithm.name,
            "evolution_algorithm_params": extract_params(evolution_algorithm),
            "data_inst": train_dataset[0].name,
            "batch_size": batch_size,
            "budget": budget.model_dump() if budget is not None else None,
            "num_proposals": num_proposals,
            "max_reflection_iterations": max_reflection_iterations,
            "min_improvement_per_batch": min_improvement_per_batch,
            "perfect_score_threshold": self.perfect_score_threshold,
            "train_dataset_size": len(train_dataset),
            "val_dataset_size": len(val_dataset),
            "train_inst_ids": [inst.id for inst in train_dataset],
            "val_inst_ids": [inst.id for inst in val_dataset],
            "workspace_dir": candidate_store.workspace_dir,
            "initial_artifacts_dir": initial_artifacts_dir,
            "initial_artifacts_dirs": self._initial_artifacts_dirs,
            "metric_specs": {
                name: spec.model_dump() for name, spec in self.metric_specs.items()
            },
        })

        if candidate_store.cleanup_unavailable:
            candidate_store.delete_unavailable_candidates()
        reset_ids = candidate_store.reset_evolving_to_pending()
        if reset_ids:
            logger.info(f"Reset {len(reset_ids)} evolving candidate(s) to pending on startup: {reset_ids}")
    # ── helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _is_improvement_accepted(
        improvement: float,
        new_scores: list[float],
        threshold: float,
        perfect_threshold: float = 1.0,
    ) -> bool:
        """Whether a child's improvement over its parent is sufficient to accept.

        Accepts if either condition holds:
          - improvement >= threshold AND improvement > 0 (clears the bar)
          - all scores are perfect at ``perfect_threshold`` (nothing left to
            improve, accept immediately)

        The perfect-score branch additionally requires ``improvement > -SCORE_EPS``
        (no-regress guard): with a lowered threshold a "perfect" batch is common,
        and the shortcut must not swallow a child that REGRESSED against its
        parent. Under the legacy threshold (1.0) the guard is a no-op (a
        perfect child's sum cannot be below its parent's).
        """
        if improvement >= threshold and improvement > SCORE_EPS:
            return True
        return (
            all(s >= perfect_threshold - SCORE_EPS for s in new_scores)
            and improvement > -SCORE_EPS
        )

    def _budget_exhausted(self) -> str | None:
        """Return a description of the first exhausted budget limit, or None.

        No budget (``self.budget is None``) → loop stops only on empty select.
        """
        if self.budget is None:
            return None
        stats = self.statistics
        used_tokens = sum(
            u.input_tokens + u.output_tokens
            for u in (stats.proposer_usage, stats.system_usage, stats.eval_usage)
        )
        elapsed_seconds = (datetime.now() - stats.start_time).total_seconds()
        return self.budget.is_exhausted(
            BudgetUsage(
                current_iteration=stats.current_iteration,
                current_rollouts=stats.current_rollouts,
                current_system_runs=stats.current_system_runs,
                used_tokens=used_tokens,
                elapsed_seconds=elapsed_seconds,
            )
        )

    async def _run_and_evaluate_wrapper(
        self, candidate_id: str, data_list: list[DataInst], split: str = "train",
    ) -> RolloutEvalResult:
        """Counting wrapper around :meth:`_run_and_evaluate`.

        Bumps two counters here, BEFORE delegating to :meth:`_run_and_evaluate`:
          - ``statistics.current_system_runs`` += len(data_list)   (every call, all splits)
          - ``statistics.current_rollouts``   += len(data_list)   (only when split == "train")

        ``split`` distinguishes training rollouts (parent/child batches, reflection
        children) from validation rollouts (``_evaluate_first`` baseline, ``_step_validate``
        acceptance check). ``current_rollouts`` is the cumulative count of TRAINING
        data instances run; ``current_system_runs`` is the all-splits total. Callers
        that run the val set MUST pass ``split="val"`` so those instances are excluded
        from ``current_rollouts`` (and thus from ``Budget.max_rollouts``) while still
        counting toward ``Budget.max_system_runs``.

        The main loop and all internal callers go through this wrapper, so both
        counters are applied uniformly regardless of which ``System``/``Evaluator``
        plumbing a subclass uses. Subclasses that forget to route through here would
        silently break ``Budget.max_rollouts`` / ``Budget.max_system_runs``;
        centralizing it here makes that impossible.

        Per-scenario subclasses MUST override :meth:`_run_and_evaluate`, NOT
        this wrapper — ``split`` stays on the wrapper and is NOT forwarded, so
        subclass signatures are unaffected.
        """
        self.statistics.current_system_runs += len(data_list)
        if split == "train":
            self.statistics.current_rollouts += len(data_list)
        rollout = await self._run_and_evaluate(candidate_id, data_list)

        # Latency is the System's job: a System that can time its own runs
        # reports ``system.latency`` in ``SystemResult.metrics`` (see
        # ``AppWorldSystem``); ``extract_run_metrics`` adds a trajectory-span
        # fallback at aggregation time. No batch-average proxy is injected
        # here — a missing metric means "this system cannot report latency",
        # which the metrics pipeline treats as absent, not as zero.

        # Account at the shared boundary so baseline and reflection evaluations
        # are included, even if later work in the slot fails.
        for result in rollout.results:
            self.statistics.system_usage.add(result.usage)
        for evaluation in rollout.evals:
            self.statistics.eval_usage.add(evaluation.usage)
        return rollout

    def _aggregate_rollout_metrics(
        self, rollout: RolloutEvalResult, split: str = "val"
    ) -> dict[str, float]:
        """Turn one rollout into a flat metric map (tokens, latency, custom keys).

        Called twice per slot:
          - with the TRAINING rollout, to build the ``accept_candidate`` context;
          - with the VALIDATION rollout, to persist ``CandidateSummary.metrics``.
        ``split`` is only a call-site label for readability — aggregation itself
        does not filter by split; the caller decides which rollout to pass.
        """
        del split  # kept for call-site readability; aggregation is split-agnostic
        return aggregate_rollout_metrics(rollout, self.metric_specs)

    async def _run_and_evaluate(
        self, candidate_id: str, data_list: list[DataInst],
    ) -> RolloutEvalResult:
        """Run one candidate on a list of data items, then evaluate the outputs.

        Override this in per-scenario subclasses to thread scenario-specific kwargs
        (e.g. ``job_name``/``output_dir`` for batch-subprocess systems, temp dirs
        for containerized systems) through ``System.run_batch`` /
        ``Evaluator.evaluate_batch``. The default implementation is the plain
        in-process path. Callers should go through :meth:`_run_and_evaluate_wrapper`
        so every executed data instance is counted against ``Budget.max_system_runs``.
        """
        meta = self.candidate_store.get_meta(candidate_id)
        results = await self.system.run_batch(meta, data_list)
        evals = await self.evaluator.evaluate_batch(data_list, results)
        return RolloutEvalResult(results=results, evals=evals)

    async def _evaluate_first(
        self, candidate_id: str
    ) -> list[EvaluationResult]:
        rollout = await self._run_and_evaluate_wrapper(candidate_id, self.val_dataset, split="val")
        self._save_run_record_list(candidate_id, self.val_dataset, rollout.results, rollout.evals, split="val")
        self.candidate_store.update_summary_scores(candidate_id, rollout.evals)
        self.candidate_store.update_summary_metrics(
            candidate_id, self._aggregate_rollout_metrics(rollout, "val")
        )
        return rollout.evals

    def _save_run_record_list(
        self, candidate_id: str,
        data_inst_list: list[DataInst],
        system_result_list: list[SystemResult],
        eval_result_list: list[EvaluationResult],
        split: str = "train",
    ) -> None:
        # Check before iterating: strict zip alone can fail after writing a
        # partial batch when a system or evaluator returns the wrong length.
        if not (len(data_inst_list) == len(system_result_list) == len(eval_result_list)):
            raise ValueError(
                f"Run record batch lengths differ for candidate {candidate_id}: "
                f"data_inst_list={len(data_inst_list)}, "
                f"system_result_list={len(system_result_list)}, "
                f"eval_result_list={len(eval_result_list)}"
            )
        for data_inst, system_result, eval_result in zip(data_inst_list, system_result_list, eval_result_list, strict=True):
            record = RunRecord(
                candidate_id=candidate_id,
                timestamp=datetime.now(),
                data_inst=data_inst,
                system_result=system_result,
                evaluation_result=eval_result,
            )
            self.candidate_store.save_run_record(candidate_id, record, split=split)

    def _record_iteration(self, record: IterationRecord) -> None:
        stats = self.statistics

        if record.accepted:
            stats.total_candidates_created += 1
        else:
            stats.rejected_count += 1

        pending = self.candidate_store.get_pool_by_state("pending")
        evolving = self.candidate_store.get_pool_by_state("evolving")
        stats.current_population_size = len(pending) + len(evolving)

        # get_best_candidate() returns None when no alive candidate has been
        # evaluated yet — keep the prior best in that case (see its docstring).
        best = self.candidate_store.get_best_candidate()
        if best is not None:
            _, best_summary = best
            stats.best_candidate_id = best_summary.candidate_id
            stats.best_avg_score = best_summary.avg_score

        # Stamp the current highest score onto the record before persisting it.
        record.current_best_avg_score = stats.best_avg_score

        # Append the detailed iteration record to JSONL (lightweight, no full rewrite).
        self.candidate_store.append_iteration_record(record)

        stats.avg_score_history.append(stats.best_avg_score)

        stats.last_updated_at = datetime.now()
        stats.total_duration_seconds = (datetime.now() - self.statistics.start_time).total_seconds()
        self.candidate_store.save_statistics(stats)

    # ── iteration steps ──────────────────────────────────────────────

    def _step_build_proposal_task(
        self, parent_id: str,
        old_rollout: RolloutEvalResult,
        next_epoch: int,
        next_dataset_index: int,
    ) -> ProposalTask | None:
        """Build a proposal task for this parent, or None if it's already perfect.

        ``next_epoch`` / ``next_dataset_index`` are stamped on the child so it
        resumes at the ADVANCED position if accepted (no extra ``set_progress``
        call needed downstream).
        """
        if all(score >= self.perfect_score_threshold - SCORE_EPS for score in old_rollout.scores):
            logger.info(f"Selected candidate {parent_id} already perfect on batch, skipping")
            return None
        new_meta = self.candidate_store.create_child(
            parent_id, epoch=next_epoch, dataset_index=next_dataset_index,
        )
        return ProposalTask(parent_id=parent_id, new_id=new_meta.candidate_id)

    async def _step_propose(
        self, proposal_task: ProposalTask,
    ) -> ProposalOutcome | None:
        """Run proposer on a single proposal task. Returns None on failure (and retires the new candidate)."""
        proposer_start = datetime.now()
        try:
            result = await self.proposer.propose(proposal_task.parent_id, proposal_task.new_id)
        except Exception as e:
            self.statistics.proposer_usage.add(getattr(e, "usage_stats", None))
            logger.error(f"Proposer failed for {proposal_task.new_id}: {e}")
            self.candidate_store.retire(proposal_task.new_id)
            return None
        duration = (datetime.now() - proposer_start).total_seconds()

        if result.stats:
            self.statistics.proposer_usage.add(result.stats)

        if not result.success:
            logger.warning(f"Proposer failed: {result.error_message}")
            self.candidate_store.retire(proposal_task.new_id)
            return None

        logger.info(f"Proposal completed for {proposal_task.new_id} in {duration:.1f}s")
        return ProposalOutcome(
            parent_id=proposal_task.parent_id,
            new_id=proposal_task.new_id,
            proposer_duration=duration,
        )

    async def _step_challenge_parent(
        self,
        proposal: ProposalOutcome,
        old_rollout: RolloutEvalResult,
        new_rollout: RolloutEvalResult,
        batch: list[DataInst],
    ) -> AcceptedCandidate | None:
        """The child challenges its parent on the batch.

        Decision order:
          1. ``ea.accept_candidate(ctx)`` — the EA may ACCEPT (QD novelty) or
             REJECT (hard budget) before the default rule is consulted.
          2. Otherwise the standard rule: child clears the per-batch improvement
             threshold (or is perfect) -> accept.
          3. Otherwise, when ``max_reflection_iterations > 0``, enter the mara
             chain; with reflection disabled the child is retired.

        Note: this method decides whether the child is worth a VALIDATION run. It
        does not decide archive membership — ``eliminate()`` does that later.
        """
        threshold = self.min_improvement_per_batch
        new_id = proposal.new_id
        new_scores = new_rollout.scores
        old_scores = old_rollout.scores
        new_sum = sum(new_scores) if new_scores else 0
        old_sum = sum(old_scores) if old_scores else 0

        # per-question score breakdown for agent-driven analysis of underperforming children
        old_detail = ", ".join(f"{e.data_id}={e.score:.4f}" for e in old_rollout.evals)
        new_detail = ", ".join(f"{e.data_id}={e.score:.4f}" for e in new_rollout.evals)
        logger.info(f"Parent {proposal.parent_id} scores: [{old_detail}], Child  {new_id} scores: [{new_detail}]")

        improvement = new_sum - old_sum

        # Let the EA override the standard gate. MAP-Elites uses this to accept a
        # lower-scoring child that opens a new cost niche, and to reject children
        # that violate a hard budget before paying for a val rollout.
        decision = self.ea.accept_candidate(
            CandidateAcceptanceContext(
                parent_id=proposal.parent_id,
                child_id=new_id,
                parent_batch_scores=old_scores,
                child_batch_scores=new_scores,
                improvement=improvement,
                threshold=threshold,
                parent_metrics=self._aggregate_rollout_metrics(old_rollout, "train"),
                child_metrics=self._aggregate_rollout_metrics(new_rollout, "train"),
                batch_size=len(batch),
            )
        )

        if decision == CandidateDecision.ACCEPT:
            logger.info(
                f"New candidate {new_id} accepted by EvolutionAlgorithm override "
                f"(new={new_sum:.4f}, old={old_sum:.4f}, delta={improvement:+.4f})"
            )
            return AcceptedCandidate(
                parent_id=proposal.parent_id,
                new_id=new_id,
                old_batch_score_sum=old_sum,
                new_batch_score_sum=new_sum,
                accept_reason="ea_accept",
            )

        if decision == CandidateDecision.REJECT:
            logger.info(
                f"New candidate {new_id} rejected by EvolutionAlgorithm override "
                f"(new={new_sum:.4f}, old={old_sum:.4f}, delta={improvement:+.4f})"
            )
            self.candidate_store.retire(new_id)
            return None

        if self._is_improvement_accepted(improvement, new_scores, threshold, self.perfect_score_threshold):
            is_perfect = all(s >= self.perfect_score_threshold - SCORE_EPS for s in new_scores)
            logger.info(
                f"New candidate {new_id} {'has perfect score' if is_perfect else 'cleared batch threshold'} "
                f"(new={new_sum:.4f} - old={old_sum:.4f} = {improvement:+.4f})"
            )
            return AcceptedCandidate(
                parent_id=proposal.parent_id,
                new_id=new_id,
                old_batch_score_sum=old_sum,
                new_batch_score_sum=new_sum,
                accept_reason="perfect" if is_perfect else "improvement",
            )

        # Below threshold (or regression). Decide between reflection vs reject.
        if self.max_reflection_iterations <= 0:
            logger.info(
                f"New candidate {new_id} not improved enough on batch "
                f"(new={new_sum:.4f}, old={old_sum:.4f}, threshold={threshold:.4f}), rejecting"
            )
            self.candidate_store.retire(new_id)
            return None

        logger.info(
            f"New candidate {new_id} below threshold on batch "
            f"(old_sum={old_sum:.4f}, new_sum={new_sum:.4f}, delta={improvement:+.4f} < threshold={threshold:.4f}), entering reflection loop "
            f"(max_iter={self.max_reflection_iterations})"
        )
        return await self._step_reflect(
            original_parent_id=proposal.parent_id,
            original_parent_rollout=old_rollout,
            failed_child_id=new_id,
            failed_child_rollout=new_rollout,
            batch=batch,
            threshold=threshold,
        )

    async def _step_reflect(
        self,
        original_parent_id: str,
        original_parent_rollout: RolloutEvalResult,
        failed_child_id: str,
        failed_child_rollout: RolloutEvalResult,
        batch: list[DataInst],
        threshold: float,
    ) -> AcceptedCandidate | None:
        """Run up to ``max_reflection_iterations`` reflection children, return the best one that beats the parent.

        Args:
            original_parent_id: Chain root — the candidate that was originally selected
                for mutation this iteration. Every accepted child must improve over this
                one (``new_sum > parent_sum``); the returned ``AcceptedCandidate.parent_id``
                points here regardless of which intermediate chain node actually produced
                the winner.
            original_parent_rollout: The original parent's evaluation on this batch.
                Used as the comparison baseline for ``chain_accepted`` and as the first
                column of the per-data score history table fed to ``proposer.reflect``.
            failed_child_id: The first failed child (v0) — the candidate produced by the
                normal propose path that did NOT clear the batch threshold and triggered
                reflection. Serves three roles inside the loop:
                  (1) the initial ``prev_id`` so v1's tunable artifacts are built on top of it,
                  (2) the initial ``best_id`` / ``best_rollout`` (any reflection child
                      must beat THIS, not the original parent, to become best),
                  (3) the v0 entry in ``chain_evals`` / ``chain_ids`` so the
                      reflection prompt can show its per-data scores.
                Its lifecycle is owned by this method: retired on exit unless it ends
                up being the accepted best (v0 below early-stop threshold but still
                stronger than the original parent and stronger than every v_k).
            failed_child_rollout: v0's evaluation on this batch. Same triple role as
                ``failed_child_id``: best-baseline + first column after root in the
                score history table.
            batch: The training batch all candidates are evaluated against. Each
                reflection child is run on this same batch so its score is directly
                comparable to ``original_parent_rollout`` and ``failed_child_rollout``.
            threshold: ``min_improvement_per_batch`` — the absolute batch-sum delta
                a reflection child needs to clear to trigger early-stop. Acceptance at
                the end of the loop only requires beating ``parent_sum`` by SCORE_EPS,
                NOT clearing this threshold (the threshold is just the "stop trying
                more reflection iterations" signal).

        Each reflection child is created as an independent candidate whose ``parent_id`` is
        the immediately-previous (failed) child in the chain. During the loop, intermediate
        children are created with ``state="unavailable"`` so they never enter selection.

        On exit, every chain candidate (v0 plus every reflection-produced v_k) EXCEPT
        the accepted ``best`` is retired via ``store.retire`` (honors the store's
        ``cleanup_unavailable`` flag). When ``cleanup_unavailable=True`` this leaves
        the accepted best's ``parent_id`` pointing at a deleted intermediate — that is
        treated as normal lineage decay (same as any other eliminated candidate's
        references), not an error to fix.

        Returns the best AcceptedCandidate or None if no chain candidate beats the parent.
        """
        original_parent_sum = sum(original_parent_rollout.scores)
        original_parent_metrics = self._aggregate_rollout_metrics(original_parent_rollout, "train")
        best_id = failed_child_id
        best_rollout = failed_child_rollout
        best_metrics = self._aggregate_rollout_metrics(failed_child_rollout, "train")
        best_depth = 0
        prev_id = failed_child_id
        # Every candidate in the chain whose lifecycle this method owns: v0 plus
        # every reflection-produced v_k. At exit, all of them except the accepted
        # best are retired.
        child_id_list: list[str] = [failed_child_id]
        # Full mara chain passed to proposer.reflect — every node is already
        # evaluated. chain.root=root, chain.last=v_{k-1}. The candidate being
        # produced (v_k) is passed separately as new_candidate_id.
        chain = MaraChain([
            ChainNode.from_eval_list(
                original_parent_id, original_parent_rollout.evals, metrics=original_parent_metrics
            ),
            ChainNode.from_eval_list(failed_child_id, failed_child_rollout.evals, metrics=best_metrics),
        ])

        for depth in range(1, self.max_reflection_iterations + 1):
            new_meta = self.candidate_store.create_child(prev_id, reflection_depth=depth, state="unavailable")
            if new_meta is None:
                logger.warning(
                    f"Reflection iter {depth}: create_child failed for prev={prev_id}, stopping reflection"
                )
                break
            new_id = new_meta.candidate_id
            child_id_list.append(new_id)
            logger.info(
                f"Reflection iter {depth}: created candidate {new_id} (parent={prev_id}, root={original_parent_id})"
            )

            try:
                reflection_result = await self.proposer.reflect(chain, new_id)
            except Exception as e:
                self.statistics.proposer_usage.add(getattr(e, "usage_stats", None))
                logger.error(f"Reflection iter {depth}: proposer.reflect raised: {e}")
                break

            self.statistics.proposer_usage.add(reflection_result.stats)

            if not reflection_result.success:
                logger.warning(
                    f"Reflection iter {depth}: proposer.reflect failed ({reflection_result.error_message}), stopping"
                )
                break

            rollout = await self._run_and_evaluate_wrapper(new_id, batch)
            self._save_run_record_list(new_id, batch, rollout.results, rollout.evals)
            new_sum = sum(rollout.scores)
            reflection_detail = ", ".join(f"{e.data_id}={e.score:.4f}" for e in rollout.evals)
            rollout_metrics = self._aggregate_rollout_metrics(rollout, "train")
            chain.add(ChainNode.from_eval_list(new_id, rollout.evals, metrics=rollout_metrics))
            logger.info(
                f"Reflection iter {depth}: candidate {new_id} batch sum={new_sum:.4f} "
                f"(parent_sum={original_parent_sum:.4f}, threshold={threshold:.4f}), "
                f"scores=[{reflection_detail}], chain=[{chain.format_id_path()}]"
            )

            if new_sum > sum(best_rollout.scores):
                best_id, best_rollout, best_metrics, best_depth = (
                    new_id,
                    rollout,
                    rollout_metrics,
                    depth,
                )

            # Met threshold or perfect score — stop early.
            improvement = new_sum - original_parent_sum
            if self._is_improvement_accepted(improvement, rollout.scores, threshold, self.perfect_score_threshold):
                is_perfect = all(e.score >= self.perfect_score_threshold - SCORE_EPS for e in rollout.evals)
                logger.info(
                    f"Reflection iter {depth}: {'perfect score' if is_perfect else 'cleared threshold'}, "
                    f"stopping reflection loop"
                )
                break

            # v_k joins the chain as a fully-evaluated node for the next iteration.
            prev_id = new_id

        best_sum = sum(best_rollout.scores)
        # try max attempts to find a reflection child that beats the original parent.
        # The EA may veto a score win that leaves the target niche (e.g. a fix that
        # buys score with a large token/latency increase).
        score_improved = best_sum > original_parent_sum + SCORE_EPS
        niche_ok = score_improved and self.ea.is_reflection_result_acceptable(
            original_parent_metrics, best_metrics
        )
        chain_accepted = score_improved and niche_ok

        # Retire every chain candidate (including v0) except the accepted best.
        # When the chain is rejected, the best stays in but is still retired —
        # nothing in the chain survives.
        for cid in child_id_list:
            if chain_accepted and cid == best_id:
                continue
            self.candidate_store.retire(cid)
        if not chain_accepted:
            if score_improved and not niche_ok:
                logger.info(
                    f"Reflection: best descendant {best_id} beats parent on score "
                    f"(best_sum={best_sum:.4f} > parent_sum={original_parent_sum:.4f}) "
                    f"but was vetoed by the EvolutionAlgorithm niche guard, rejecting chain"
                )
            else:
                logger.info(
                    f"Reflection: no descendant beats original parent {original_parent_id} "
                    f"(best_sum={best_sum:.4f} <= parent_sum={original_parent_sum:.4f}, threshold={threshold:.4f}), rejecting chain"
                )
            return None

        logger.info(
            f"Reflection: accepting candidate {best_id} (depth={best_depth}) "
            f"new_sum={best_sum:.4f} vs parent_sum={original_parent_sum:.4f}"
        )
        return AcceptedCandidate(
            parent_id=original_parent_id,
            new_id=best_id,
            old_batch_score_sum=original_parent_sum,
            new_batch_score_sum=best_sum,
            reflection_depth=best_depth,
            accept_reason="reflection",
        )

    async def _step_validate(
        self,
        accepted: AcceptedCandidate,
    ) -> tuple[float, RolloutEvalResult]:
        """Validate one accepted candidate on the val set.

        Writes both halves of ``CandidateSummary``: per-data scores via
        ``update_summary_scores`` and the generic metric registry via
        ``update_summary_metrics`` (tokens, latency, custom keys). The metric
        registry is what MAP-Elites uses for its behavior grid.

        Returns (val_avg_score, rollout_result).
        """
        new_id = accepted.new_id
        val_rollout = await self._run_and_evaluate_wrapper(new_id, self.val_dataset, split="val")
        self._save_run_record_list(new_id, self.val_dataset, val_rollout.results, val_rollout.evals, split="val")
        self.candidate_store.update_summary_scores(new_id, val_rollout.evals)
        self.candidate_store.update_summary_metrics(
            new_id, self._aggregate_rollout_metrics(val_rollout, "val")
        )
        new_avg = sum(val_rollout.scores) / len(val_rollout.scores) if val_rollout.scores else 0
        logger.info(f"New candidate {new_id} avg_score: {new_avg:.4f}")
        return new_avg, val_rollout

    # ── per-evolution hooks (subclass overrides) ──────────────────────

    def _enter_evolution_scope(self, parent_id: str) -> AbstractContextManager:
        """Context manager active for the lifetime of a single evolution slot.

        Subclasses can use this to set up per-evolution scratch state (e.g. a
        ``ContextVar`` collecting tmp file paths) that is naturally torn down
        when the slot exits, without race-prone shared dicts.
        """
        return nullcontext()

    def _on_evolution_finished(self, parent_id: str) -> None:
        """Hook called inside ``_enter_evolution_scope`` after the slot's work is done.

        Subclasses can override to drain artifacts collected via the scope
        (e.g. cleanup tmp directories). Always called — success or failure —
        before the scope's tear-down.
        """
        return

    # ── batch derivation ──────────────────────────────────────────────

    def _derive_batch(self, meta: CandidateMeta) -> tuple[list[DataInst], int, int, int]:
        """Return (batch, next_epoch, next_index, batch_start_index) for this candidate's slot.

        Snapshot semantics: ``batch`` is what should be evaluated NOW;
        ``next_epoch``/``next_index`` is what the candidate's progress should
        advance to AFTER this slot completes (even on failure — see _evolve_one).

        When ``dataset_index + batch_size >= len(train_dataset)`` this slot
        consumes the LAST batch of the epoch: the slice is tail-aligned
        (``train[max(0, n - batch_size) : n]``) and progress wraps to the next
        epoch with index reset to 0. ``>=`` (not ``>``) matters when
        ``len(train_dataset)`` is a multiple of ``batch_size``: with ``>`` the
        cursor lands exactly on ``n`` and the following slot re-runs the tail
        batch a second time before wrapping. ``max(0, ...)`` keeps the slice
        start from going negative when ``batch_size > len(train_dataset)``,
        which would silently drop the first items.
        """
        dataset_size = len(self.train_dataset)
        epoch, index = meta.epoch, meta.dataset_index
        if index + self.batch_size >= dataset_size:
            start = max(0, dataset_size - self.batch_size)
            batch = self.train_dataset[start:dataset_size]
            return batch, epoch + 1, 0, start
        batch = self.train_dataset[index : index + self.batch_size]
        return batch, epoch, index + self.batch_size, index

    # ── main loop ────────────────────────────────────────────────────

    def _root_needs_baseline(self, meta: CandidateMeta) -> bool:
        """A root whose val baseline has not completed yet (crash between
        create_root and the end of _evaluate_first). Detected via
        last_evaluated_at: root candidates only leave 'unavailable' after
        their baseline summary is written."""
        summary = self.candidate_store.get_summary(meta.candidate_id)
        return summary is None or summary.last_evaluated_at is None

    async def _bootstrap_roots(self) -> None:
        """Seed root candidate(s) idempotently, then stamp statistics.

        Multi-root: one root per entry in ``_initial_artifacts_dirs``, each
        with its own val baseline. Disk is the source of truth for resume:

        - Requested dirs are matched against existing roots by
          ``CandidateMeta.source_artifacts_dir`` (absolute path); matched
          roots are never re-seeded, unmatched dirs each create one new root.
        - A root that exists on disk without a completed baseline gets its
          baseline backfilled here instead of being duplicated.
        - Legacy single-root workspaces (root created before
          source_artifacts_dir was stamped) keep their old resume semantics:
          the first existing root is assumed to own ``expected[0]``.
        - Bare fallback: a fresh run with no requested dirs seeds one
          empty-artifact root (pre-change behavior).
        """
        existing_roots = self.candidate_store.get_root_meta_list()
        has_checkpoint = bool(self.statistics and self.statistics.root_candidate_id)
        resume = has_checkpoint or bool(existing_roots)
        if resume:
            logger.info(
                "Resuming from checkpoint"
                + (f" ({len(existing_roots)} existing root(s))" if existing_roots else "")
            )
            # Refresh budget caps on resume too — a workspace started under one
            # budget can be resumed with another, and max_rollouts/max_system_runs
            # may have been added to an old statistics.json that didn't carry them.
        else:
            logger.info(f"Starting from scratch, creating {len(self._initial_artifacts_dirs) or 1} root candidate(s)")
        # max_iterations / max_rollouts / max_system_runs mirror budget.* for stats-file back-compat.
        self.statistics.max_iterations = (self.budget.max_iterations or 0) if self.budget else 0
        self.statistics.max_rollouts = (self.budget.max_rollouts or 0) if self.budget else 0
        self.statistics.max_system_runs = (self.budget.max_system_runs or 0) if self.budget else 0
        if not resume:
            self.statistics.initial_artifacts_dirs = list(self._initial_artifacts_dirs)

        if self.budget and self.budget.max_system_runs and len(self._initial_artifacts_dirs) * len(self.val_dataset) > self.budget.max_system_runs:
            logger.warning(
                f"Root baselines alone need {len(self._initial_artifacts_dirs)} x {len(self.val_dataset)}"
                f" = {len(self._initial_artifacts_dirs) * len(self.val_dataset)} system runs,"
                f" exceeding max_system_runs={self.budget.max_system_runs} — the loop will stop at the first budget check."
            )

        # Which requested dirs still need a NEW root? Consume matches from
        # existing roots (newest roots first is fine — identity, not order,
        # is what matters); the legacy positional rule then lets an
        # un-stamped first root own expected[0] on old workspaces.
        remaining = Counter(self._initial_artifacts_dirs)
        stamped = [m for m in existing_roots if m.source_artifacts_dir]
        for meta in stamped:
            if remaining.get(meta.source_artifacts_dir, 0) > 0:
                remaining[meta.source_artifacts_dir] -= 1
        legacy_unstamped = [m for m in existing_roots if not m.source_artifacts_dir]
        if legacy_unstamped and self._initial_artifacts_dirs and not self.statistics.initial_artifacts_dirs:
            # Pre-multi-root workspace: do not duplicate its root on resume,
            # but extra requested dirs still get seeded.
            first = self._initial_artifacts_dirs[0]
            if remaining.get(first, 0) > 0:
                remaining[first] -= 1
        need_dirs: list[str] = []
        for d, n in remaining.items():
            need_dirs.extend([d] * n)
        seed_bare = not existing_roots and not self._initial_artifacts_dirs

        # 1) Backfill baselines of existing roots that never finished theirs.
        for meta in [m for m in existing_roots if self._root_needs_baseline(m)]:
            logger.info(f"Evaluating root candidate baseline: {meta.candidate_id} (backfill)")
            await self._seed_one_root(meta.candidate_id)

        # 2) Create + evaluate the missing roots, one per still-unclaimed dir.
        for d in need_dirs:
            root_meta = self.candidate_store.create_root(initial_artifacts_dir=d)
            logger.info(f"Evaluating root candidate baseline: {root_meta.candidate_id}")
            await self._seed_one_root(root_meta.candidate_id)
        if seed_bare:
            root_meta = self.candidate_store.create_root(initial_artifacts_dir=None)
            logger.info(f"Evaluating root candidate baseline: {root_meta.candidate_id}")
            await self._seed_one_root(root_meta.candidate_id)

        # 3) Stamp singular aliases + accounts once, from the plural lists.
        if self.statistics.root_candidate_ids and not self.statistics.root_candidate_id:
            self.statistics.root_candidate_id = self.statistics.root_candidate_ids[0]
            self.statistics.baseline_avg_score = self.statistics.baseline_avg_scores[0]
        best_baseline = -1.0
        best_root = ""
        for root_id, baseline in zip(self.statistics.root_candidate_ids, self.statistics.baseline_avg_scores, strict=False):
            if baseline > best_baseline:
                best_baseline, best_root = baseline, root_id
        if best_root and best_baseline > self.statistics.best_avg_score:
            # best_* are live "current best" fields — seed them at the
            # strongest root, not the first (they get overwritten by the
            # acceptance logic every iteration after this).
            self.statistics.best_candidate_id = best_root
            self.statistics.best_avg_score = best_baseline
        if not self.statistics.avg_score_history and self.statistics.baseline_avg_scores:
            # history's semantic is "best avg score after each iteration";
            # seed exactly one entry so 0 iterations == 1 point.
            self.statistics.avg_score_history = [max(self.statistics.baseline_avg_scores)]
        if not resume:
            pool_size = len(self.candidate_store.get_pool_by_state("pending", "evolving"))
            self.statistics.current_population_size = pool_size or 1
        self.statistics.total_candidates_created += len(need_dirs) + int(seed_bare)
        self.statistics.last_updated_at = datetime.now()
        self.candidate_store.save_statistics(self.statistics)

        # Seed roots compete under the same elimination rules as everyone else.
        self.ea.eliminate()

    async def _seed_one_root(self, root_id: str) -> None:
        """Run one root's val baseline and record the result incrementally.

        Statistics are stamped + flushed per root so a crash mid-loop resumes
        from exactly the roots that finished."""
        baseline_eval_list = await self._evaluate_first(root_id)
        baseline_score_list = [eval_result.score for eval_result in baseline_eval_list]
        baseline_avg = sum(baseline_score_list) / len(baseline_score_list) if baseline_score_list else 0.0
        self.candidate_store.update_summary_scores(root_id, baseline_eval_list)
        self.candidate_store.set_state(root_id, "pending")
        if root_id not in self.statistics.root_candidate_ids:
            self.statistics.root_candidate_ids.append(root_id)
            self.statistics.baseline_avg_scores.append(baseline_avg)
        else:
            idx = self.statistics.root_candidate_ids.index(root_id)
            self.statistics.baseline_avg_scores[idx] = baseline_avg
        if not self.statistics.root_candidate_id:
            self.statistics.root_candidate_id = root_id
            self.statistics.baseline_avg_score = baseline_avg
        if not self.statistics.best_candidate_id:
            self.statistics.best_candidate_id = root_id
            self.statistics.best_avg_score = baseline_avg
        self.statistics.last_updated_at = datetime.now()
        self.candidate_store.save_statistics(self.statistics)

    async def optimize(self) -> None:
        """Run the full optimization loop using the candidate-pool scheduler."""
        logger.info("Starting Optimizer")

        await self._bootstrap_roots()

        slot_sem = asyncio.Semaphore(self.num_proposals)
        active_tasks: set[asyncio.Task] = set()

        # TODO(scheduler): merge the three slot_sem.release() call sites in the
        # loop below (budget exhausted / select raised / not picked) into a
        # single release — every new early-exit branch currently has to
        # remember to release, which is error-prone.
        while True:
            exhausted = self._budget_exhausted()
            if exhausted:
                logger.info(f"Budget exhausted ({exhausted}); draining {len(active_tasks)} in-flight slot(s)")
                break

            await slot_sem.acquire()

            # Re-check the budget after acquiring a slot. A running slot can
            # exhaust the budget while this one waits on the semaphore, and the
            # pre-acquire check alone would miss that and open new work anyway.
            # Release the permit before breaking — in-flight slots drain after
            # the loop, and a leaked permit would be pointless at that point.
            exhausted = self._budget_exhausted()
            if exhausted:
                slot_sem.release()
                logger.info(f"Budget exhausted ({exhausted}); draining {len(active_tasks)} in-flight slot(s)")
                break

            try:
                picked = self.ea.select(num=1)
            except Exception:
                slot_sem.release()
                logger.exception("EvolutionAlgorithm.select raised; stopping scheduler")
                break

            if not picked:
                # No selectable candidate right now. Either everything is in flight
                # (wait for any slot to finish, then retry) or we're truly out of
                # candidates and no slots are running (done).
                slot_sem.release()
                if not active_tasks:
                    logger.info("No selectable candidate and no slots in flight; stopping")
                    break
                await asyncio.wait(active_tasks, return_when=asyncio.FIRST_COMPLETED)
                continue

            cid = picked[0]
            # Flip BEFORE spawning so a concurrent select can't pick the same id.
            # (Single-threaded asyncio, but the spawn-then-await pattern leaves a
            # gap if we ever introduce more parallelism around this point.)
            self.candidate_store.set_state(cid, "evolving")
            self.statistics.current_iteration += 1
            slot_iteration = self.statistics.current_iteration

            cid_meta = self.candidate_store.get_meta(cid)
            elapsed = datetime.now() - self.statistics.start_time
            iter_cap = (self.budget.max_iterations if self.budget and self.budget.max_iterations else None) or "?"
            logger.info(
                f"Iteration {slot_iteration}/{iter_cap}: opening for candidate {cid} "
                f"(epoch={cid_meta.epoch}, idx={cid_meta.dataset_index}, elapsed={elapsed})"
            )

            async def _run_slot(parent_id: str, iteration: int) -> None:
                try:
                    await self._evolve_one(parent_id, iteration)
                finally:
                    slot_sem.release()

            task = asyncio.create_task(_run_slot(cid, slot_iteration))
            active_tasks.add(task)
            task.add_done_callback(active_tasks.discard)

        # Drain phase — wait for all in-flight slots to finish.
        if active_tasks:
            logger.info(f"Draining {len(active_tasks)} in-flight slot(s) before exit")
            await asyncio.gather(*active_tasks, return_exceptions=True)

        self.statistics.total_duration_seconds = (datetime.now() - self.statistics.start_time).total_seconds()
        self.statistics.last_updated_at = datetime.now()
        self.candidate_store.save_statistics(self.statistics)

    async def _evolve_one(
        self,
        parent_id: str,
        slot_iteration: int,
    ) -> None:
        """Full evolution path for one candidate. Releases the slot in finally."""
        iter_start = datetime.now()
        parent_meta = self.candidate_store.get_meta(parent_id)
        snapshot_epoch = parent_meta.epoch
        batch, advanced_epoch, advanced_index, batch_start_index = self._derive_batch(parent_meta)
        record = IterationRecord(
            iteration=slot_iteration,
            epoch=snapshot_epoch,
            selected_id=parent_id,
            new_id="",
            old_batch_score_sum=0.0,
            new_batch_score_sum=0.0,
            accepted=False,
            candidate_created=False,
            proposer_duration_seconds=0.0
        )
        try:
            with self._enter_evolution_scope(parent_id):
                try:
                    # Rollout parent candidate. This is the baseline the child must beat to advance.
                    old_rollout = await self._run_and_evaluate_wrapper(parent_id, batch)
                    self._save_run_record_list(parent_id, batch, old_rollout.results, old_rollout.evals)

                    proposal_task = self._step_build_proposal_task(
                        parent_id,
                        old_rollout,
                        next_epoch=advanced_epoch,
                        next_dataset_index=advanced_index,
                    )

                    proposal: ProposalOutcome | None = None
                    new_rollout: RolloutEvalResult | None = None
                    accepted: AcceptedCandidate | None = None
                    val_avg: float | None = None
                    challenge_duration_seconds = 0.0

                    if proposal_task is not None:
                        proposal = await self._step_propose(proposal_task)

                    if proposal is not None:
                        # Proposal succeeded, rollout the child and compare vs parent.
                        new_rollout = await self._run_and_evaluate_wrapper(proposal.new_id, batch)
                        self._save_run_record_list(proposal.new_id, batch, new_rollout.results, new_rollout.evals)
                        challenge_start = time.time()
                        accepted = await self._step_challenge_parent(proposal, old_rollout, new_rollout, batch)
                        challenge_duration_seconds = time.time() - challenge_start

                    if accepted is not None:
                        val_avg, _ = await self._step_validate(accepted)
                        self.candidate_store.set_state(accepted.new_id, "pending")

                    # Parent always advances (it consumed this batch). Accepted children
                    # already carry the ADVANCED position (stamped at create_child time
                    # inside _step_build_proposal_task), so no extra set_progress needed.
                    self.candidate_store.set_progress(parent_id, advanced_epoch, advanced_index)
                    # Flip parent back to pending so it's eligible for selection again if it remains competitive.
                    self.candidate_store.set_state(parent_id, "pending")

                    # Run eliminate every slot (not only when a child was accepted): the
                    # parent just flipped from evolving → pending and is back in the pool
                    # competing for a frontier slot. Eliminate is synchronous and contains
                    # no `await`, so under asyncio's cooperative single-threaded scheduling
                    # it's already atomic across concurrent slots — no lock needed. (If
                    # `eliminate` ever grows an `await`, reintroduce serialization here.)
                    self.ea.eliminate()

                    record = build_iteration_record(
                        parent_id=parent_id,
                        old_rollout=old_rollout,
                        proposal_task=proposal_task,
                        proposal=proposal,
                        new_rollout=new_rollout,
                        accepted=accepted,
                        val_avg_score=val_avg,
                        iter_start=iter_start,
                        iteration=slot_iteration,
                        epoch=snapshot_epoch,
                        challenge_duration_seconds=challenge_duration_seconds,
                        dataset_index=batch_start_index,
                        current_rollouts=self.statistics.current_rollouts,
                        current_system_runs=self.statistics.current_system_runs,
                    )
                finally:
                    try:
                        self._on_evolution_finished(parent_id)
                    except Exception:
                        logger.exception(f"_on_evolution_finished failed for {parent_id}")
        except Exception:
            logger.exception(f"Slot {slot_iteration} (candidate {parent_id}) failed")
            self.candidate_store.set_state(parent_id, "pending")
        finally:
            # _record_iteration is synchronous and contains no `await`, so under
            # asyncio's cooperative single-threaded scheduling it's already atomic
            # across concurrent slots — no lock needed. (If it ever grows an
            # `await`, e.g. switching save_statistics to async IO, reintroduce
            # serialization here.)
            self._record_iteration(record)
