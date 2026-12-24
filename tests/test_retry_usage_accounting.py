"""Proposer usage includes every attempt, using a fake Claude subprocess."""

import asyncio
import json
import os
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.common.utils.errors import MAX_RETRY_ATTEMPTS
from antomnievo.model.trajectory import Trajectory
from antomnievo.model.usage_stats import UsageStats
from antomnievo.proposer.claude_code_proposer import ClaudeCodeProposer
from antomnievo.proposer.utils import claude_code_utils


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
            return Mock(returncode=code, communicate=AsyncMock(return_value=(None, None)))

        cli = AsyncMock(side_effect=spawn)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", cli)
        return cli

    return install


def _proposer():
    return ClaudeCodeProposer(Mock(), Mock(), Mock())


RETRY_USAGE = UsageStats(input_tokens=9, output_tokens=2, cache_creation_input_tokens=11, cache_read_input_tokens=13)
SUCCESS_USAGE = UsageStats(input_tokens=17, output_tokens=3, cache_creation_input_tokens=19, cache_read_input_tokens=23)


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
