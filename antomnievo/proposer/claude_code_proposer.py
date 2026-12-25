import asyncio
import os
import tempfile
from dataclasses import replace
from functools import partial
from pathlib import Path

from antomnievo.common.utils.errors import AgentClassifiedError
from antomnievo.common.utils.trajectory_parser import parse_stream_json
from antomnievo.interface.candidate_store import CandidateStore
from antomnievo.interface.evaluator import Evaluator
from antomnievo.interface.system import System
from antomnievo.model.candidate_data import CandidateMeta
from antomnievo.model.candidate_data_schema import CANDIDATE_DATA_SCHEMA
from antomnievo.model.trajectory import Trajectory
from antomnievo.model.tunable_artifact_schema import TunableArtifactSchema
from antomnievo.model.usage_stats import UsageStats
from antomnievo.proposer.base_proposer import BaseProposer
from antomnievo.proposer.utils.claude_attempt_workspace import (
    ClaudeAttemptWorkspace,
    PublicationGuard,
    file_state,
    live_tree_state,
)
from antomnievo.proposer.utils.claude_code_utils import (
    ClaudeCodeConfig,
    invoke_claude_code,
)
from antomnievo.proposer.utils.trajectory_utils import find_degenerate_ending

_parse_completion = partial(parse_stream_json, require_result=True)


class ClaudeCodeProposer(BaseProposer):
    """Proposer that uses Claude Code CLI in two phases:

    Phase 1 (Analysis): Identifies unanalyzed runs, groups by data_id, and
    invokes Claude Code for each group. Claude Code reads existing analysis,
    reads run files, writes analysis result, and validates it — all within
    the agent session.

    Phase 2 (Propose): Invokes Claude Code with a propose-specific prompt to
    read analysis results and propose targeted tunable-artifact modifications.

    Why a separate analysis phase?
        As runs accumulate, reading all run records in the propose phase becomes
        impractical: the total data volume grows unboundedly, causing the agent
        to skip long files, lose coherence across chunks, or trigger context
        compression that introduces non-deterministic truncation. The analysis
        phase avoids this by incrementally processing only new runs and
        re-summarizing into compact per-data_id result files — the propose
        phase then reads these summaries instead of the raw run data, keeping
        its context small and stable regardless of how many runs exist.
    """

    def __init__(
        self,
        tunable_artifact_schema: TunableArtifactSchema,
        candidate_store: CandidateStore,
        evaluator: Evaluator,
        system: System | None = None,
        data_schema: TunableArtifactSchema = CANDIDATE_DATA_SCHEMA,
        claude_code_path: str = "claude",
        model: str = "kimi-k2.5",
        max_turns: int = 150,
        timeout: int = 3600,
        api_key: str | None = None,
        base_url: str = 'https://api.anthropic.com',
        concurrency: int = 2,
        max_context_tokens: int | None = None,
        autocompact_pct: int | None = None,
        config_dir: str | None = None,
        skip_perfect_score_runs: bool = False,
        last_n_analysis: int | None = None,
        perfect_score_threshold: float = 1.0,
        max_analyses_per_cycle: int | None = None,
    ):
        """
        Args:
            tunable_artifact_schema: Schema describing the tunable-artifact directory structure to optimize.
            candidate_store: Store for reading/writing candidate data and metadata.
            evaluator: Evaluator whose scoring criteria will be injected into the analysis prompt.
            system: System whose description will be injected into the analysis prompt.
            data_schema: Schema describing the data directory structure (run records, analysis).
            claude_code_path: Path to the Claude Code CLI binary.
            model: Model identifier passed to Claude Code via --model.
            max_turns: Maximum agent turns per Claude Code invocation.
            timeout: Maximum seconds to wait for a single Claude Code invocation.
            api_key: Anthropic API key (ANTHROPIC_API_KEY).
                See https://code.claude.com/docs/en/env-vars
            base_url: Base URL for the Anthropic API (ANTHROPIC_BASE_URL).
                See https://code.claude.com/docs/en/env-vars
            concurrency: Maximum number of concurrent Claude Code invocations
                across all phases (analyze and mutate).
            max_context_tokens: Context capacity in tokens for auto-compaction
                (CLAUDE_CODE_AUTO_COMPACT_WINDOW). When set, autocompact_pct is
                applied as a percentage of this value, creating a soft cap that
                triggers compaction before the inference server's token limit.
                See https://code.claude.com/docs/en/env-vars
            autocompact_pct: Percentage of context window at which auto-compaction
                triggers (CLAUDE_AUTOCOMPACT_PCT_OVERRIDE). Applied as a percentage
                of max_context_tokens. Default ~93.5%; set lower (e.g. 80) to
                compact earlier. See https://code.claude.com/docs/en/env-vars
            config_dir: Directory for Claude Code configuration (CLAUDE_CONFIG_DIR).
                See https://code.claude.com/docs/en/env-vars
            skip_perfect_score_runs: If True, skip runs with score >= perfect_score_threshold
                from analysis, regardless of total run count. Prevents the analysis
                agent from proposing unnecessary changes to already-perfect cases.
            last_n_analysis: Limit the analyses supplied to the mutator.
            perfect_score_threshold: Score at or above which a run is considered perfect.
            max_analyses_per_cycle: Optional analysis cap (see BaseProposer).
        """
        super().__init__(
            tunable_artifact_schema=tunable_artifact_schema,
            candidate_store=candidate_store,
            evaluator=evaluator,
            system=system,
            data_schema=data_schema,
            concurrency=concurrency,
            skip_perfect_score_runs=skip_perfect_score_runs,
            last_n_analysis=last_n_analysis,
            perfect_score_threshold=perfect_score_threshold,
            max_analyses_per_cycle=max_analyses_per_cycle,
        )
        self._config = ClaudeCodeConfig(
            claude_code_path=claude_code_path,
            model=model,
            max_turns=max_turns,
            timeout=timeout,
            api_key=api_key,
            base_url=base_url,
            max_context_tokens=max_context_tokens,
            autocompact_pct=autocompact_pct,
            config_dir=config_dir,
        )

    async def invoke_agent(self, prompt: str, cwd: str) -> tuple[Trajectory, UsageStats]:
        """Low-level invocation; never retry a dirty unscoped working directory.

        The optimization entry points supply a phase scope instead and fully
        isolate their expected writable outputs.
        """
        async def invoke_once():
            before = live_tree_state(Path(cwd))

            def changed():
                try:
                    return live_tree_state(Path(cwd)) != before
                except (OSError, ValueError):
                    return True

            try:
                trajectory, stats = await invoke_claude_code(prompt, cwd, self._config, parse_fn=_parse_completion)
            except Exception as exc:
                if changed():
                    raise AgentClassifiedError(
                        "Claude Code failed after editing its working directory; not retrying unscoped writes",
                        "unknown", trajectory=getattr(exc, "trajectory", None),
                        usage_stats=getattr(exc, "usage_stats", None),
                    ) from exc
                raise
            if (trajectory.errors or find_degenerate_ending(trajectory)) and changed():
                raise AgentClassifiedError(
                    "Claude Code failed after editing its working directory; not retrying unscoped writes",
                    "unknown", trajectory=trajectory, usage_stats=stats,
                )
            return trajectory, stats

        return await self._invoke_agent_with_retry("Claude Code", invoke_once)

    async def _invoke_analysis_agent(
        self, prompt: str, parent_meta: CandidateMeta, result_path: str, *, data_id: str, run_files: list[str],
    ) -> tuple[Trajectory, UsageStats]:
        return await self._invoke_staged(prompt, parent_meta, result_path=result_path, data_id=data_id, run_files=run_files)

    async def _invoke_mutation_agent(
        self, prompt: str, new_meta: CandidateMeta,
    ) -> tuple[Trajectory, UsageStats]:
        return await self._invoke_staged(prompt, new_meta)

    async def _invoke_staged(
        self, prompt: str, meta: CandidateMeta, *, result_path: str | None = None,
        data_id: str | None = None, run_files: list[str] | None = None,
    ) -> tuple[Trajectory, UsageStats]:
        changelog = self.candidate_store.changelog_path(meta.candidate_id)
        inputs = run_files or []
        files = [changelog, *inputs]
        if result_path is not None:
            files.append(result_path)
        guard = PublicationGuard(meta.artifact_dir, files)

        async def invoke_once():
            if guard.changed():
                raise AgentClassifiedError("Live candidate changed before Claude attempt", "unknown")
            return await self._staged_attempt(prompt, meta, result_path, data_id, inputs, changelog, guard)

        return await self._invoke_agent_with_retry("Claude Code", invoke_once)

    async def _staged_attempt(
        self, prompt: str, meta: CandidateMeta, result_path: str | None, data_id: str | None,
        run_files: list[str], changelog: str, guard: PublicationGuard,
    ) -> tuple[Trajectory, UsageStats]:
        # Keep the staging root on the publication filesystem. Each attempt
        # starts from the unchanged real candidate. Concurrent analysis calls
        # publish only their own data_id's result, never the copied data tree.
        root = Path(meta.data_dir if result_path is not None else meta.artifact_dir).absolute().parent
        with tempfile.TemporaryDirectory(prefix=".claude-attempt-", dir=root, ignore_cleanup_errors=True) as temp:
            try:
                staging = asyncio.create_task(asyncio.to_thread(
                    ClaudeAttemptWorkspace, meta.artifact_dir, meta.data_dir, temp,
                    changelog_path=changelog, result_path=result_path, run_files=run_files, guard=guard,
                ))
                try:
                    attempt = await asyncio.shield(staging)
                except asyncio.CancelledError:
                    # A worker thread cannot be cancelled. Join it before removing its directory.
                    await asyncio.gather(staging, return_exceptions=True)
                    raise
                if guard.changed():
                    raise ValueError("Live candidate changed while copying attempt inputs")
                cwd = attempt.staged_data if result_path is not None else attempt.staged_artifact
                before = file_state(attempt.analysis_output(result_path)) if result_path is not None else None
                # A staged cwd must not accidentally change which configured
                # user settings (or a path-qualified executable) are used.
                original_cwd = Path(meta.data_dir if result_path is not None else meta.artifact_dir)
                config = self._config
                config_dir = config.config_dir or os.environ.get("CLAUDE_CONFIG_DIR")
                if config_dir and not Path(config_dir).is_absolute():
                    config = replace(config, config_dir=str((original_cwd / config_dir).absolute()))
                executable = config.claude_code_path
                if not Path(executable).is_absolute() and any(sep and sep in executable for sep in (os.sep, os.altsep)):
                    config = replace(config, claude_code_path=str((original_cwd / executable).absolute()))

            except (OSError, ValueError) as exc:
                raise AgentClassifiedError(f"Could not stage Claude Code attempt: {exc}", "unknown") from exc

            try:
                trajectory, stats = await invoke_claude_code(
                    attempt.prompt(prompt), str(cwd), config, parse_fn=_parse_completion
                )
            except Exception as exc:
                if guard.changed():
                    raise AgentClassifiedError(
                        "Claude Code modified live candidate outputs outside its staged attempt; not retrying",
                        "unknown", trajectory=getattr(exc, "trajectory", None),
                        usage_stats=getattr(exc, "usage_stats", None),
                    ) from exc
                raise
            if guard.changed():
                raise AgentClassifiedError(
                    "Claude Code modified live candidate outputs outside its staged attempt; not publishing",
                    "unknown", trajectory=trajectory, usage_stats=stats,
                )
            # Match the shared retry helper's health check. No result from a
            # transient, fatal, degenerate, timed-out or cancelled invocation
            # is published. The retry helper still sees the original result.
            if not trajectory.errors and not find_degenerate_ending(trajectory):
                try:
                    if result_path is not None:
                        assert data_id is not None
                        attempt.publish_analysis(result_path, before, data_id)
                    else:
                        attempt.publish_mutation(changelog)
                except (OSError, ValueError) as exc:
                    raise AgentClassifiedError(
                        f"Could not publish Claude Code attempt: {exc}", "unknown",
                        trajectory=trajectory, usage_stats=stats,
                    ) from exc
            return trajectory, stats
