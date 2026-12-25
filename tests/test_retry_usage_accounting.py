"""Proposer usage includes every attempt, using a fake Claude subprocess."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.common.utils.errors import MAX_RETRY_ATTEMPTS, AgentTimeoutError
from antomnievo.evolution_algorithm.pareto_frontier import ParetoFrontierEvolutionAlgorithm
from antomnievo.interface.data_inst import DataInst
from antomnievo.model.antomnievo_data import ProposalResult, RolloutEvalResult
from antomnievo.model.budget import Budget
from antomnievo.model.evaluation_result import EvaluationResult
from antomnievo.model.rollout_result import RolloutResult
from antomnievo.model.system_result import SystemResult
from antomnievo.model.trajectory import Trajectory
from antomnievo.model.usage_stats import UsageStats
from antomnievo.optimizer.optimizer import Optimizer
from antomnievo.proposer.claude_code_proposer import ClaudeCodeProposer
from antomnievo.proposer.utils import claude_code_utils
from antomnievo.store.candidate_store import LocalCandidateStore


def _stream(text, usage=None, *, error=False):
    result = {
        "type": "result",
        "subtype": "error_during_execution" if error else "success",
        "is_error": error,
        "result": text,
    }
    if usage is not None:
        result["usage"] = usage.model_dump()
    events = [result] if error else [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}},
        result,
    ]
    return "\n".join(json.dumps(event) for event in events).encode()


@pytest.fixture
def fake_cli(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(claude_code_utils, "_verify_hook_preflight", AsyncMock(), raising=False)

    def install(responses):
        responses = iter(responses)

        async def spawn(*args, stdout, stderr, **kwargs):
            code, out, err = next(responses)
            os.write(stdout, out)
            os.write(stderr, err)
            if code is None:
                return Mock(
                    returncode=1, pid=123,
                    communicate=AsyncMock(side_effect=[asyncio.TimeoutError(), (None, None)]),
                )
            return Mock(returncode=code, communicate=AsyncMock(return_value=(None, None)))

        cli = AsyncMock(side_effect=spawn)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", cli)
        return cli

    return install


def _proposer():
    return ClaudeCodeProposer(Mock(), Mock(), Mock())


RETRY_USAGE = UsageStats(input_tokens=9, output_tokens=2, cache_creation_input_tokens=11, cache_read_input_tokens=13)
SUCCESS_USAGE = UsageStats(input_tokens=17, output_tokens=3, cache_creation_input_tokens=19, cache_read_input_tokens=23)
PARTIAL_USAGE = UsageStats(input_tokens=5000, output_tokens=23, cache_creation_input_tokens=7, cache_read_input_tokens=4000)


def _assistant_message(message_id, usage, text="attempt"):
    return {
        "type": "assistant",
        "message": {
            "id": message_id, "usage": usage.model_dump(),
            "content": [{"type": "text", "text": text}],
        },
    }


def _events(*events):
    return ("\n".join(json.dumps(event) for event in events) + "\n").encode()


def _partial_stream():
    # Repeated same-ID events are a cumulative snapshot, not another model call.
    return _events(
        _assistant_message("msg_partial", PARTIAL_USAGE),
        _assistant_message("msg_partial", PARTIAL_USAGE),
    )


@pytest.mark.asyncio
async def test_assistant_usage_survives_nonzero_exit_without_terminal_result(fake_cli, tmp_path):
    success = UsageStats(input_tokens=17, output_tokens=3)
    cli = fake_cli([
        (1, _partial_stream(), b"429 rate limit"),
        (0, _stream("done", success), b""),
    ])
    trajectory, stats = await _proposer().invoke_agent("test", str(tmp_path))
    assert not trajectory.errors
    assert cli.await_count == 2
    assert stats == UsageStats(input_tokens=5017, output_tokens=26, cache_creation_input_tokens=7, cache_read_input_tokens=4000)


@pytest.mark.asyncio
async def test_assistant_usage_survives_timeout_without_terminal_result(fake_cli, tmp_path):
    cli = fake_cli([(None, _partial_stream(), b"")])
    with pytest.raises(AgentTimeoutError) as exc:
        await _proposer().invoke_agent("test", str(tmp_path))
    assert cli.await_count == 1
    assert exc.value.usage_stats == PARTIAL_USAGE


@pytest.mark.asyncio
async def test_partial_usage_accumulates_across_exhausted_attempts(fake_cli, tmp_path):
    cli = fake_cli([(1, _partial_stream(), b"429 rate limit")] * MAX_RETRY_ATTEMPTS)
    with pytest.raises(RuntimeError) as exc:
        await _proposer().invoke_agent("test", str(tmp_path))
    assert cli.await_count == MAX_RETRY_ATTEMPTS
    assert exc.value.usage_stats == UsageStats(**{
        field: value * MAX_RETRY_ATTEMPTS for field, value in PARTIAL_USAGE.model_dump().items()
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [False, True])
async def test_message_snapshot_deduplication_and_terminal_precedence(fake_cli, tmp_path, terminal):
    later = UsageStats(input_tokens=5000, output_tokens=24, cache_creation_input_tokens=7, cache_read_input_tokens=4000)
    second = UsageStats(input_tokens=20, output_tokens=5, cache_read_input_tokens=10)
    observed = _events(
        _assistant_message("msg_partial", PARTIAL_USAGE),
        _assistant_message("msg_partial", later),
        _assistant_message("msg_partial", PARTIAL_USAGE),
        _assistant_message("msg_other", second),
        _assistant_message("msg_other", second),
    )
    if terminal:
        # Terminal totals represent the entire same invocation, not a third call.
        observed += _stream("done", SUCCESS_USAGE)
    else:
        observed += _stream("done")
    cli = fake_cli([(0, observed, b"")])
    _, stats = await _proposer().invoke_agent("test", str(tmp_path))
    assert cli.await_count == 1
    assert stats == (SUCCESS_USAGE if terminal else UsageStats(
        input_tokens=5020, output_tokens=29, cache_creation_input_tokens=7, cache_read_input_tokens=4010,
    ))


@pytest.mark.asyncio
async def test_partial_assistant_usage_reaches_optimizer_budget(fake_cli, tmp_path):
    cwd = tmp_path / "fake-agent"
    cwd.mkdir()
    cli = fake_cli([
        (1, _partial_stream(), b"429 rate limit"),
        (0, _stream("done", UsageStats(input_tokens=17, output_tokens=3)), b""),
    ])
    real_proposer = _proposer()

    async def propose(parent_id, new_id):
        _, stats = await real_proposer.invoke_agent("test", str(cwd))
        return ProposalResult(success=False, stats=stats)

    store = LocalCandidateStore(str(tmp_path / "candidates"))
    data = [DataInst(id="q", query="question", golden_answer="answer")]
    proposer = SimpleNamespace(name="fake proposer", propose=AsyncMock(side_effect=propose))
    opt = Optimizer(
        system=SimpleNamespace(name="fake system"), proposer=proposer,
        evaluator=SimpleNamespace(name="fake evaluator"),
        evolution_algorithm=ParetoFrontierEvolutionAlgorithm(store), candidate_store=store,
        train_dataset=data, val_dataset=data, budget=Budget(max_tokens=5000, max_iterations=3),
    )
    opt._run_and_evaluate = AsyncMock(return_value=RolloutEvalResult(
        results=[SystemResult(trajectory=Trajectory(), output=RolloutResult(content="answer"))],
        evals=[EvaluationResult(data_id="q", metric_name="correctness", score=0.4, reason="test")],
    ))
    await opt.optimize()

    proposer.propose.assert_awaited_once()
    assert cli.await_count == 2
    assert opt.statistics.current_iteration == 1
    assert opt.statistics.proposer_usage == UsageStats(
        input_tokens=5017, output_tokens=26, cache_creation_input_tokens=7, cache_read_input_tokens=4000,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("first_exit", [0, 1])
async def test_retry_accounts_first_attempt_and_success(fake_cli, tmp_path, first_exit):
    cli = fake_cli([
        (first_exit, _stream("HTTP 429 Too Many Requests", RETRY_USAGE, error=True), b"429"),
        (0, _stream("done", SUCCESS_USAGE), b""),
    ])
    trajectory, stats = await _proposer().invoke_agent("test", str(tmp_path))
    assert not trajectory.errors
    assert cli.await_count == 2
    assert stats == UsageStats(input_tokens=26, output_tokens=5, cache_creation_input_tokens=30, cache_read_input_tokens=36)


@pytest.mark.asyncio
async def test_terminal_exception_carries_all_known_usage(fake_cli, tmp_path):
    cli = fake_cli([
        (1, _stream("HTTP 429 Too Many Requests", RETRY_USAGE, error=True), b"429"),
        (1, _stream("HTTP 401 Unauthorized", SUCCESS_USAGE, error=True), b"401"),
    ])
    with pytest.raises(RuntimeError) as exc:
        await _proposer().invoke_agent("test", str(tmp_path))
    assert cli.await_count == 2
    assert exc.value.usage_stats == UsageStats(input_tokens=26, output_tokens=5, cache_creation_input_tokens=30, cache_read_input_tokens=36)


@pytest.mark.asyncio
async def test_exhausted_retries_keep_all_available_usage(fake_cli, tmp_path):
    cli = fake_cli([(0, _stream("HTTP 429 Too Many Requests", RETRY_USAGE, error=True), b"")] * MAX_RETRY_ATTEMPTS)
    with pytest.raises(RuntimeError) as exc:
        await _proposer().invoke_agent("test", str(tmp_path))
    assert cli.await_count == MAX_RETRY_ATTEMPTS
    assert exc.value.usage_stats == UsageStats(**{
        field: value * MAX_RETRY_ATTEMPTS for field, value in RETRY_USAGE.model_dump().items()
    })


@pytest.mark.asyncio
async def test_missing_attempt_usage_not_invented(fake_cli, tmp_path):
    cli = fake_cli([(1, b"", b"429 rate limit"), (0, _stream("done", SUCCESS_USAGE), b"")])
    _, stats = await _proposer().invoke_agent("test", str(tmp_path))
    assert cli.await_count == 2
    assert stats == SUCCESS_USAGE


@pytest.mark.asyncio
@pytest.mark.parametrize("save_fails", [False, True])
async def test_analysis_failure_and_save_failure_preserve_known_usage(save_fails):
    proposer = _proposer()
    proposer.candidate_store.find_unanalyzed_runs.return_value = {"a": ["r"], "b": ["r"]}
    error = RuntimeError("exhausted")
    error.usage_stats = RETRY_USAGE
    error.trajectory = Trajectory(errors=["exhausted"])
    proposer._analyze_single_data_id = AsyncMock(side_effect=[error, (Trajectory(), SUCCESS_USAGE)])
    if save_fails:
        proposer.candidate_store.save_analysis_trajectory.side_effect = OSError("disk full")

    result = await proposer._run_analysis_pipeline("parent", "child", lambda *_: "test", "Analysis")

    assert not result.success
    assert ("disk full" if save_fails else "exhausted") in result.error_message
    assert result.stats == UsageStats(input_tokens=26, output_tokens=5, cache_creation_input_tokens=30, cache_read_input_tokens=36)
    proposer.candidate_store.save_analysis_trajectory.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 1, None])
async def test_oversize_never_retries_and_recovers_early_usage(fake_cli, tmp_path, monkeypatch, exit_code):
    monkeypatch.setattr(claude_code_utils, "_MAX_STDOUT_BYTES", 2048)
    monkeypatch.setattr(claude_code_utils, "_RESULT_TAIL_BYTES", 1024)
    output = _partial_stream() + b"x" * 5000 + b"\n"
    cli = fake_cli([(exit_code, output, b"HTTP 429"), (0, _stream("done"), b"")])
    expected = AgentTimeoutError if exit_code is None else claude_code_utils.AgentOutputBudgetExceededError
    with pytest.raises(expected) as exc:
        await _proposer().invoke_agent("test", str(tmp_path))
    cli.assert_awaited_once()
    assert exc.value.trajectory.metadata["claude_output_truncated"]
    assert exc.value.usage_stats == PARTIAL_USAGE


@pytest.mark.asyncio
async def test_oversize_terminal_usage_overrides_head_even_on_gateway_failure(fake_cli, tmp_path, monkeypatch):
    monkeypatch.setattr(claude_code_utils, "_MAX_STDOUT_BYTES", 2048)
    monkeypatch.setattr(claude_code_utils, "_RESULT_TAIL_BYTES", 1024)
    output = _partial_stream() + b"x" * 5000 + b"\n" + _stream("HTTP 429", RETRY_USAGE, error=True)
    cli = fake_cli([(1, output, b"HTTP 429")])
    with pytest.raises(claude_code_utils.AgentOutputBudgetExceededError) as exc:
        await _proposer().invoke_agent("test", str(tmp_path))
    cli.assert_awaited_once()
    assert exc.value.usage_stats == RETRY_USAGE
