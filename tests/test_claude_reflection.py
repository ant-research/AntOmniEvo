"""Reflection through real candidate-store and proposer pipelines, no provider calls."""

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.interface.data_inst import DataInst
from antomnievo.model.antomnievo_data import ChainNode, MaraChain
from antomnievo.model.candidate_data import ArtifactAction, RunAnalysis, RunRecord
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.rollout_result import RolloutResult
from antomnievo.model.system_result import SystemResult
from antomnievo.model.trajectory import Trajectory
from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema
from antomnievo.proposer.claude_code_proposer import ClaudeCodeProposer
from antomnievo.store.candidate_store import LocalCandidateStore


@pytest.fixture(autouse=True)
def mock_hook_preflight(monkeypatch):
    from antomnievo.proposer.utils import claude_code_utils

    monkeypatch.setattr(claude_code_utils, "_verify_hook_preflight", AsyncMock())


@pytest.mark.parametrize("fatal", [False, True])
def test_reflection_analysis_retry_and_mutation(monkeypatch, tmp_path, fatal, record_change):
    store = LocalCandidateStore(str(tmp_path))
    root = store.create_root()
    Path(root.artifact_dir, "SKILL.md").write_text("old", encoding="utf-8")
    failed = store.create_child(root.candidate_id)
    child = store.create_child(failed.candidate_id)
    evaluation_results = []
    for candidate, score in [(root, 0.8), (failed, 0.4)]:
        evaluation = EvaluationResult(data_id="q1", metric_name="m", score=score, reason="test")
        evaluation_results.append(evaluation)
        store.save_run_record(candidate.candidate_id, RunRecord(
            candidate_id=candidate.candidate_id, timestamp=datetime.now(),
            data_inst=DataInst(id="q1", query="q", golden_answer="a"),
            system_result=SystemResult(trajectory=Trajectory(root_span_list=[]),
                                       output=RolloutResult(content="out")),
            evaluation_result=evaluation,
        ))
    chain = MaraChain([
        ChainNode.from_eval_list(candidate.candidate_id, [evaluation])
        for candidate, evaluation in zip([root, failed], evaluation_results, strict=True)
    ])
    evaluator = Mock()
    evaluator.scoring_criteria.return_value = "test criteria"
    proposer = ClaudeCodeProposer(
        FolderSchema(name="artifact", description="fixture", files=[
            FileSchema(name="SKILL.md", description="instructions"),
        ]),
        store, evaluator,
    )
    analysis = RunAnalysis(
        data_id="q1", trajectory_analysis=["fixture observation"],
        actions=[ArtifactAction(file="SKILL.md", operation="add",
                                artifact_issue="missing instruction", change="new rule", resolves=[0])],
    )
    calls = []

    async def spawn(*cmd, cwd, stdout, stderr, **kwargs):
        prompt = cmd[-1]
        calls.append((prompt, cwd))
        n = len(calls)
        if n == 1:
            events = [{"type": "result", "subtype": "error_during_execution",
                       "is_error": True, "errors": ["401 unauthorized" if fatal else "429 rate limit"]}]
        else:
            if n == 2:
                path = Path(cwd, "proposer_run", "analysis", "result", "q1.json")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(analysis.model_dump_json(), encoding="utf-8")
            else:
                Path(cwd, "SKILL.md").write_text("new rule", encoding="utf-8")
                record_change(failed.artifact_dir, cwd)
            events = [
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
                {"type": "result", "subtype": "success", "result": "done",
                 "usage": {"input_tokens": n, "output_tokens": 1}},
            ]
        os.write(stdout, "\n".join(json.dumps(event) for event in events).encode())
        return Mock(returncode=0, communicate=AsyncMock(return_value=(None, None)))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    outcome = asyncio.run(proposer.reflect(chain, child.candidate_id))
    assert "Reflection context: iteration 1" in calls[0][0]
    assert root.candidate_id in calls[0][0] and failed.candidate_id in calls[0][0]
    assert "0.8000" in calls[0][0] and "0.4000" in calls[0][0]
    assert Path(calls[0][1]).name == "data" and calls[0][1] != failed.data_dir
    analysis_path = Path(store.analysis_trajectory_dir(failed.candidate_id), f"{child.candidate_id}.json")
    mutation_path = Path(store.mutation_trajectory_dir(failed.candidate_id), f"{child.candidate_id}.json")
    assert analysis_path.is_file()
    if fatal:
        assert not outcome.success and "401" in outcome.error_message
        assert len(calls) == 1 and not mutation_path.exists()
        assert "401" in analysis_path.read_text()
        sleep.assert_not_awaited()
    else:
        assert outcome.success, outcome.error_message
        assert len(calls) == 3 and calls[0][1] != calls[1][1]
        assert Path(calls[2][1]).name == "artifact" and calls[2][1] != child.artifact_dir and "new rule" in calls[2][0]
        assert outcome.stats.input_tokens == 5 and outcome.stats.output_tokens == 2
        assert mutation_path.is_file()
        assert Path(child.artifact_dir, "SKILL.md").read_text() == "new rule"
        assert Path(failed.artifact_dir, "SKILL.md").read_text() == "old"
        sleep.assert_awaited_once()
