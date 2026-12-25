"""Claude CLI structured error envelopes take precedence over incidental text."""

import asyncio
import json
import os
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.common.utils.errors import (
    MAX_RETRY_ATTEMPTS,
    AgentClassifiedError,
    is_retryable_agent_error,
)
from antomnievo.common.utils.trajectory_parser import parse_stream_json
from antomnievo.proposer.claude_code_proposer import ClaudeCodeProposer
from antomnievo.proposer.utils import claude_code_utils as cli


def _stream(*events):
    return "\n".join(json.dumps(event) for event in events).encode()


@pytest.fixture
def install_cli(monkeypatch):
    monkeypatch.setattr(cli, "_verify_hook_preflight", AsyncMock(), raising=False)

    def install(output, code=0, err=b""):
        async def spawn(*cmd, stdout, stderr, **kwargs):
            os.write(stdout, output)
            os.write(stderr, err)
            return Mock(returncode=code, communicate=AsyncMock(return_value=(None, None)))
        fake = AsyncMock(side_effect=spawn)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        return fake

    return install


@pytest.mark.parametrize(("event", "expected"), [
    ({"subtype": "success", "is_error": True, "api_error_status": 429, "result": "401 auth"}, ["retryable"]),
    ({"subtype": "success", "api_error_status": "403", "result": "done"}, ["fatal"]),
    ({"subtype": "error_during_execution", "errors": ["rate_limit_error"]}, ["retryable"]),
    ({"subtype": "error_during_execution", "errors": ["rate_limit_exceeded"]}, ["retryable"]),
    ({"subtype": "error_during_execution", "errors": ["overloaded_error"]}, ["retryable"]),
    ({"subtype": "success", "is_error": True, "api_error_status": 401, "result": "HTTP 503"}, ["fatal"]),
    ({"subtype": "success", "is_error": True, "api_error_status": 400, "result": "429"}, ["unknown"]),
    ({"subtype": "success", "is_error": True, "api_error_status": 529, "result": "unavailable"}, ["retryable"]),
    ({"subtype": "error_during_execution", "errors": ["HTTP 500", "429"]}, ["retryable", "retryable"]),
    ({"subtype": "error_during_execution", "errors": ["HTTP 429 Too Many Requests (id 1401)"]}, ["retryable"]),
    ({"subtype": "error_during_execution", "errors": ["invalid payload id 1429"]}, ["unknown"]),
    ({"subtype": "error_during_execution", "errors": ["401 unauthorized", "429"]}, ["fatal", "retryable"]),
    ({"subtype": "error_during_execution", "errors": ["unknown failure", "429"]}, ["unknown", "retryable"]),
    ({"subtype": "error_max_turns", "errors": ["429 rate limit"]}, ["unknown"]),
    ({"subtype": "error_max_budget_usd", "errors": ["HTTP 503"]}, ["unknown"]),
    ({"subtype": "error_max_structured_output_retries", "errors": ["429"]}, ["unknown"]),
    ({"subtype": "error_during_execution", "result": "429 legacy text"}, ["retryable"]),
])
def test_result_classifications(event, expected):
    trajectory, _ = parse_stream_json(_stream({"type": "result", **event}).decode())
    assert trajectory.metadata["claude_error_classifications"] == expected
    assert len(trajectory.errors) == len(expected)
    assert event["subtype"] in trajectory.errors[0]


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize(("event", "retry"), [
    ({"subtype": "success", "is_error": True, "api_error_status": 429, "result": "401"}, True),
    ({"subtype": "success", "is_error": True, "api_error_status": 401, "result": "429"}, False),
    ({"subtype": "error_during_execution", "errors": ["HTTP 500", "429"]}, True),
    ({"subtype": "error_during_execution", "errors": ["unknown bug", "429"]}, False),
    ({"subtype": "error_max_turns", "errors": ["429 rate limit"]}, False),
])
def test_retry_structured_errors(install_cli, tmp_path, exit_code, event, retry):
    mock = install_cli(_stream({"type": "result", **event}), exit_code)
    proposer = ClaudeCodeProposer(Mock(), Mock(), Mock())
    if retry or exit_code:
        with pytest.raises(AgentClassifiedError) as exc:
            asyncio.run(proposer.invoke_agent("p", str(tmp_path)))
        assert is_retryable_agent_error(exc.value) is retry
    else:
        trajectory, _ = asyncio.run(proposer.invoke_agent("p", str(tmp_path)))
        assert trajectory.errors
    assert mock.await_count == (MAX_RETRY_ATTEMPTS if retry else 1)


def test_nonzero_output_numbers_do_not_retry(install_cli, tmp_path):
    raw = _stream(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "429 rate limit"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": "503"}]}},
        {"type": "result", "subtype": "success", "result": "500", "usage": {"input_tokens": 429}},
    )
    mock = install_cli(raw, 1, err=b'{"type":"debug","duration":429}')
    proposer = ClaudeCodeProposer(Mock(), Mock(), Mock())
    with pytest.raises(AgentClassifiedError) as exc:
        asyncio.run(proposer.invoke_agent("p", str(tmp_path)))
    assert not is_retryable_agent_error(exc.value)
    assert mock.await_count == 1
    assert exc.value.usage_stats.input_tokens == 429


def test_success_result_with_incidental_numbers_not_failure():
    output = _stream(
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "429 503"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "500", "usage": {"input_tokens": 429}},
    )
    trajectory, _ = parse_stream_json(output.decode())
    assert trajectory.errors == []


@pytest.mark.parametrize("exit_code", [0, 1])
def test_separate_limits_is_not_a_gateway_failure(install_cli, tmp_path, exit_code):
    text = "Invalid configuration: separate limits must be positive"
    raw = _stream({"type": "result", "subtype": "error_during_execution", "errors": [text]})
    cli_mock = install_cli(raw if not exit_code else b"", exit_code, text.encode())
    proposer = ClaudeCodeProposer(Mock(), Mock(), Mock())
    if exit_code:
        with pytest.raises(AgentClassifiedError) as exc:
            asyncio.run(proposer.invoke_agent("p", str(tmp_path)))
        assert not is_retryable_agent_error(exc.value)
    else:
        trajectory, _ = asyncio.run(proposer.invoke_agent("p", str(tmp_path)))
        assert trajectory.metadata["claude_error_classifications"] == ["unknown"]
    cli_mock.assert_awaited_once()
