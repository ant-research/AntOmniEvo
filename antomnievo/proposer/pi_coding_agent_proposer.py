from antomnievo.common.utils.trajectory_parser import parse_pi_json_output
from antomnievo.interface.candidate_store import CandidateStore
from antomnievo.interface.evaluator import Evaluator
from antomnievo.interface.system import System
from antomnievo.model.candidate_data_schema import CANDIDATE_DATA_SCHEMA
from antomnievo.model.trajectory import Trajectory
from antomnievo.model.tunable_artifact_schema import TunableArtifactSchema
from antomnievo.model.usage_stats import UsageStats
from antomnievo.proposer.base_proposer import BaseProposer
from antomnievo.proposer.utils.pi_coding_agent_utils import (
    PROVIDER_ANTHROPIC,
    PiCodingAgentConfig,
    PiThinkingLevel,
    Provider,
    invoke_pi_coding_agent,
)


class PiCodingAgentProposer(BaseProposer):
    """Proposer that uses the Pi Coding Agent CLI in two phases:

    Phase 1 (Analysis): Identifies unanalyzed runs, groups by data_id, and
    invokes Pi for each group. Pi reads existing analysis, reads run files,
    writes analysis result, and validates it.

    Phase 2 (Propose): Invokes Pi with a propose-specific prompt to read
    analysis results and propose targeted tunable-artifact modifications.

    The two-phase architecture is the same as ClaudeCodeProposer — see its
    docstring for the rationale.
    """

    def __init__(
        self,
        tunable_artifact_schema: TunableArtifactSchema,
        candidate_store: CandidateStore,
        evaluator: Evaluator,
        *,
        thinking: PiThinkingLevel | None = None,
        system: System | None = None,
        data_schema: TunableArtifactSchema = CANDIDATE_DATA_SCHEMA,
        pi_path: str = "pi",
        model: str = "kimi-k2.5",
        provider: Provider = PROVIDER_ANTHROPIC,
        max_turns: int = 150,
        timeout: int = 3600,
        api_key: str | None = None,
        base_url: str | None = None,
        concurrency: int = 2,
        skip_perfect_score_runs: bool = False,
        last_n_analysis: int | None = None,
        perfect_score_threshold: float = 1.0,
        max_analyses_per_cycle: int | None = None,
    ):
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
        self._config = PiCodingAgentConfig(
            pi_path=pi_path,
            model=model,
            provider=provider,
            max_turns=max_turns,
            timeout=timeout,
            api_key=api_key,
            base_url=base_url,
            thinking=thinking,
        )

    async def invoke_agent(self, prompt: str, cwd: str) -> tuple[Trajectory, UsageStats]:
        """Invoke Pi with the shared proposer retry and trajectory checks."""
        return await self._invoke_agent_with_retry(
            "Pi",
            lambda: invoke_pi_coding_agent(prompt, cwd, self._config, parse_fn=parse_pi_json_output),
        )
