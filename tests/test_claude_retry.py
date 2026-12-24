"""Exercise Claude's shared retry policy without any provider calls."""

import asyncio
import json
import os
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.common.utils.errors import (
    MAX_RETRY_ATTEMPTS,
    AgentEmptyResponseError,
    AgentOutputBudgetExceededError,
    AgentTimeoutError,
)
from antomnievo.proposer.claude_code_proposer import ClaudeCodeProposer
from antomnievo.proposer.utils.claude_code_utils import ClaudeCodeConfig


@pytest.fixture(autouse=True)
def mock_hook_preflight(monkeypatch):
    from antomnievo.proposer.utils import claude_code_utils

    monkeypatch.setattr(claude_code_utils, "_verify_hook_preflight", AsyncMock())


def make_proposer():
    return ClaudeCodeProposer(
        tunable_artifact_schema=Mock(), candidate_store=Mock(),
        evaluator=Mock(), concurrency=1,
    )


def stream(*events):
    return "\n".join(json.dumps(event) for event in events).encode()


def assistant(*content):
    return {"type": "assistant", "message": {"content": list(content)}}


def result(text, error=False, tokens=0):
    return {
        "type": "result", "subtype": "error_during_execution" if error else "success",
        "is_error": error, "result": text, "usage": {"input_tokens": tokens, "output_tokens": 3},
    }


HEALTHY = stream(assistant({"type": "text", "text": "done"}), result("done", tokens=17))
DEGENERATE = stream(
    assistant({"type": "tool_use", "name": "Read", "id": "t", "input": {}}),
    assistant(), assistant(), assistant(), result(""),
)


def fake_cli(monkeypatch, responses):
    """Run the real Claude wrapper and parser over artificial subprocess output."""
    responses = iter(responses)

    async def spawn(*args, stdout, stderr, **kwargs):
        code, out, err = next(responses)
        os.write(stdout, out)
        os.write(stderr, err)
        return Mock(returncode=code, communicate=AsyncMock(return_value=(None, None)))

    mock = AsyncMock(side_effect=spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", mock)
    return mock


@pytest.fixture
def no_wait(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    return sleep


@pytest.mark.parametrize("message", ["HTTP 500 Internal Server Error", "HTTP 429 Too Many Requests"])
@pytest.mark.parametrize("exit_code", [0, 1])
def test_transient_then_success(monkeypatch, tmp_path, no_wait, message, exit_code):
    bad = (exit_code, stream(result(message, error=True, tokens=99)), message.encode())
    cli = fake_cli(monkeypatch, [bad, (0, HEALTHY, b"")])
    traj, stats = asyncio.run(make_proposer().invoke_agent("p", str(tmp_path)))
    assert not traj.errors
    assert (stats.input_tokens, stats.output_tokens) == (116, 6)
    assert cli.await_count == 2
    assert no_wait.await_count == 1


@pytest.mark.parametrize("other", ["401 Unauthorized", "missing executable"])
def test_mixed_trajectory_errors_not_retried(monkeypatch, tmp_path, no_wait, other):
    raw = stream(result("429 rate limit", error=True), result(other, error=True))
    cli = fake_cli(monkeypatch, [(0, raw, b"")])
    traj, _ = asyncio.run(make_proposer().invoke_agent("p", str(tmp_path)))
    assert len(traj.errors) == 2
    assert other in traj.errors[1]
    assert cli.await_count == 1
    no_wait.assert_not_awaited()


@pytest.mark.parametrize("error", ["401 Unauthorized; HTTP 429", "missing executable", "file 500 missing"])
def test_nonretryable_exit(monkeypatch, tmp_path, no_wait, error):
    cli = fake_cli(monkeypatch, [(1, b"", error.encode())])
    with pytest.raises(RuntimeError, match=error):
        asyncio.run(make_proposer().invoke_agent("p", str(tmp_path)))
    assert cli.await_count == 1
    no_wait.assert_not_awaited()


@pytest.mark.parametrize("raw", [DEGENERATE, b""])
def test_degenerate_recovers(monkeypatch, tmp_path, no_wait, raw):
    cli = fake_cli(monkeypatch, [(0, raw, b""), (0, HEALTHY, b"")])
    traj, stats = asyncio.run(make_proposer().invoke_agent("p", str(tmp_path)))
    assert not traj.errors and stats.input_tokens == 17
    assert cli.await_count == 2
    assert no_wait.await_count == 1


@pytest.mark.parametrize("bad, expected", [
    ((0, DEGENERATE, b""), AgentEmptyResponseError),
    ((0, stream(result("429 rate limit", error=True)), b""), RuntimeError),
    ((1, b"", b"500 server error"), RuntimeError),
])
def test_exhaustion_is_bounded(monkeypatch, tmp_path, no_wait, bad, expected):
    cli = fake_cli(monkeypatch, [bad] * MAX_RETRY_ATTEMPTS)
    with pytest.raises(expected):
        asyncio.run(make_proposer().invoke_agent("p", str(tmp_path)))
    assert cli.await_count == MAX_RETRY_ATTEMPTS
    assert no_wait.await_count == MAX_RETRY_ATTEMPTS - 1


@pytest.mark.parametrize("error_type", [AgentOutputBudgetExceededError, AgentTimeoutError])
def test_typed_nonretryable_error(monkeypatch, tmp_path, no_wait, error_type):
    import antomnievo.proposer.claude_code_proposer as mod

    error = error_type("429")
    invoke = AsyncMock(side_effect=error)
    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    with pytest.raises(error_type) as exc:
        asyncio.run(make_proposer().invoke_agent("p", str(tmp_path)))
    assert exc.value is error
    invoke.assert_awaited_once()
    no_wait.assert_not_awaited()


def test_healthy_response_no_retry(monkeypatch, tmp_path, no_wait):
    cli = fake_cli(monkeypatch, [(0, HEALTHY, b"")])
    traj, stats = asyncio.run(make_proposer().invoke_agent("p", str(tmp_path)))
    assert traj.root_span_list[0].output == "done"
    assert stats.input_tokens == 17
    cli.assert_awaited_once()
    no_wait.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_backoff_releases_semaphore(monkeypatch, tmp_path):
    proposer = make_proposer()
    cli = fake_cli(monkeypatch, [(1, b"", b"429"), (0, HEALTHY, b"")])
    sleeping = asyncio.Event()

    async def backoff(_delay):
        sleeping.set()
        await asyncio.Future()

    monkeypatch.setattr(asyncio, "sleep", backoff)
    first = asyncio.create_task(proposer.invoke_agent("first", str(tmp_path)))
    await asyncio.wait_for(sleeping.wait(), 2)
    assert proposer._sem.locked()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not proposer._sem.locked()
    traj, _ = await asyncio.wait_for(proposer.invoke_agent("second", str(tmp_path)), 2)
    assert not traj.errors and cli.await_count == 2


def test_constructor_options_and_defaults():
    p = make_proposer()
    assert p.perfect_score_threshold == 1.0
    assert p.max_analyses_per_cycle is None
    opts = ClaudeCodeProposer(
        Mock(), Mock(), Mock(), concurrency=3, skip_perfect_score_runs=True,
        last_n_analysis=5, perfect_score_threshold=0.8, max_analyses_per_cycle=0,
    )
    assert opts.concurrency == 3
    assert opts.skip_perfect_score_runs
    assert opts.last_n_analysis == 5
    assert opts.perfect_score_threshold == 0.8
    assert opts.max_analyses_per_cycle == 0
    assert isinstance(opts._config, ClaudeCodeConfig)
