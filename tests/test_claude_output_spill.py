"""Claude Code output handling, including actual subprocess redirection."""

import asyncio
import json
import os
import stat
import sys
import tempfile
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.common.utils.errors import AgentOutputBudgetExceededError, AgentTimeoutError, is_retryable_agent_error
from antomnievo.common.utils.trajectory_parser import parse_stream_json
from antomnievo.proposer.utils import claude_code_utils as claude


@pytest.fixture(autouse=True)
def spills(tmp_path, monkeypatch):
    """Check handles too: TemporaryFile can unlink a file before it closes."""
    files = []
    original = tempfile.TemporaryFile

    def track(*args, **kwargs):
        f = original(*args, dir=tmp_path, **kwargs)
        files.append(f)
        return f

    monkeypatch.setattr(tempfile, "TemporaryFile", track)
    yield files
    assert all(f.closed for f in files)
    assert not list(tmp_path.iterdir())


def stub_agent(monkeypatch, output=b"", errors=b"", exit_code=0):
    async def spawn(*cmd, stdout, stderr, **kwargs):
        for stream, payload in ((stdout, output), (stderr, errors)):
            info = os.fstat(stream)
            assert stat.S_ISREG(info.st_mode)
            assert not info.st_mode & 0o077
            os.write(stream, payload)
        return Mock(returncode=exit_code, communicate=AsyncMock(return_value=(None, None)))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)


def invoke(tmp_path, **kwargs):
    return asyncio.run(claude.invoke_claude_code("prompt", str(tmp_path), claude.ClaudeCodeConfig(), **kwargs))


def test_budget_in_bytes_and_no_retry(monkeypatch, tmp_path):
    # A size containing "429" must not resemble a transient gateway error.
    output = "界".encode() * 143
    stub_agent(monkeypatch, output)
    monkeypatch.setattr(claude, "_MAX_STDOUT_BYTES", len(output))
    assert invoke(tmp_path) == output.decode()

    monkeypatch.setattr(claude, "_MAX_STDOUT_BYTES", len(output) - 1)
    with pytest.raises(AgentOutputBudgetExceededError):
        invoke(tmp_path)
    parser = Mock()
    with pytest.raises(AgentOutputBudgetExceededError) as exc:
        invoke(tmp_path, parse_fn=parser)
    assert not is_retryable_agent_error(exc.value)
    parser.assert_not_called()


def test_nonzero_exit_bounds_both_diagnostics(monkeypatch, tmp_path, caplog):
    out = b"x" * 20000 + b"OUT-END"
    err = b"y" * 6000 + b"ERR-END"
    stub_agent(monkeypatch, out, err, 7)
    with pytest.raises(RuntimeError, match="code 7") as exc:
        invoke(tmp_path)
    for text in (str(exc.value), caplog.text):
        assert out[-16384:].decode() in text and out[-16385:].decode() not in text
        assert err[-4096:].decode() in text and err[-4097:].decode() not in text


def test_timeout_logs_only_the_last_events(monkeypatch, tmp_path, caplog):
    out = "早期输出" + "界" * 3999 + "!"
    err = b"early error" + b"e" * 999 + b"!"
    stub_agent(monkeypatch, out.encode(), err)
    timeout = AgentTimeoutError("timed out")
    monkeypatch.setattr(claude, "communicate_with_timeout", AsyncMock(side_effect=timeout))

    with pytest.raises(AgentTimeoutError) as exc:
        invoke(tmp_path)

    assert exc.value is timeout
    assert caplog.messages == [
        f"Claude Code partial stdout before kill:\n{out[-4000:]}",
        f"Claude Code partial stderr before kill:\n{err[-1000:].decode()}",
    ]


def test_timeout_survives_failed_tail_read(monkeypatch, tmp_path, caplog):
    stub_agent(monkeypatch, errors=b"last diagnostic")
    timeout = AgentTimeoutError("timed out")
    monkeypatch.setattr(claude, "communicate_with_timeout", AsyncMock(side_effect=timeout))
    monkeypatch.setattr(claude, "_tail", Mock(side_effect=[OSError("read failed"), "last diagnostic"]))
    with pytest.raises(AgentTimeoutError) as exc:
        invoke(tmp_path)

    assert exc.value is timeout
    assert "last diagnostic" in caplog.text


def test_empty_streams(monkeypatch, tmp_path):
    stub_agent(monkeypatch)
    assert invoke(tmp_path, parse_fn=list) == []
    stub_agent(monkeypatch, exit_code=1)
    with pytest.raises(RuntimeError, match=r"no stderr output.*no stdout output"):
        invoke(tmp_path)


def test_second_file_failure_closes_first(monkeypatch, tmp_path, spills):
    create = tempfile.TemporaryFile

    def fail_second():
        if spills:
            raise OSError("cannot create stderr file")
        return create()

    monkeypatch.setattr(tempfile, "TemporaryFile", fail_second)
    with pytest.raises(OSError, match="cannot create stderr file"):
        invoke(tmp_path)
    assert len(spills) == 1


def test_streamed_parse_matches_string(monkeypatch, tmp_path):
    raw = (
        '\r\nnot json\n{"type":"assistant","message":{"content":[{"type":"text","text":"你好"}]}}\r\n'
        '{"type":"result","subtype":"error_max_turns","result":"partial","usage":{"input_tokens":42}}'
    )
    stub_agent(monkeypatch, raw.encode())

    def parse(lines):
        assert iter(lines) is lines
        return parse_stream_json(lines)

    actual, stats = invoke(tmp_path, parse_fn=parse)
    expected, expected_stats = parse_stream_json(raw)
    assert stats == expected_stats
    assert actual.errors == expected.errors
    assert [(s.input, s.output) for s in actual.root_span_list] == [
        (s.input, s.output) for s in expected.root_span_list
    ]


def test_streamed_parse_tolerates_invalid_utf8(monkeypatch, tmp_path):
    # Tool output can carry stray bytes; decoding must not fail the run.
    raw = (
        b'{"type":"assistant","message":{"content":[{"type":"text","text":"\xe4\xb8\xad\xff\xfe"}]}}\n'
        b'{"type":"result","subtype":"success","result":"done","usage":{"input_tokens":7}}'
    )
    stub_agent(monkeypatch, raw)

    actual, stats = invoke(tmp_path, parse_fn=parse_stream_json)
    expected, expected_stats = parse_stream_json(raw.decode(errors="replace"))
    assert stats == expected_stats
    assert actual.errors == expected.errors
    assert [(s.input, s.output) for s in actual.root_span_list] == [
        (s.input, s.output) for s in expected.root_span_list
    ]


def test_parser_failure_closes_files(monkeypatch, tmp_path):
    stub_agent(monkeypatch, b"line\n")

    def fail(lines):
        assert next(iter(lines)) == "line\n"
        raise ValueError("consumer failed")

    with pytest.raises(ValueError, match="consumer failed"):
        invoke(tmp_path, parse_fn=fail)


def test_exec_failure_closes_files(monkeypatch, tmp_path, spills):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError))
    with pytest.raises(FileNotFoundError):
        invoke(tmp_path)
    assert len(spills) == 2


@pytest.mark.asyncio
async def test_concurrent_invocations_are_isolated(monkeypatch, tmp_path):
    async def spawn(*cmd, stdout, **kwargs):
        os.write(stdout, cmd[-1].encode())
        await asyncio.sleep(0)
        return Mock(returncode=0, communicate=AsyncMock(return_value=(None, None)))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    prompts = [str(i) for i in range(20)]
    assert (
        await asyncio.gather(*(claude.invoke_claude_code(p, str(tmp_path), claude.ClaudeCodeConfig()) for p in prompts))
        == prompts
    )


@pytest.fixture
def python_agent(monkeypatch):
    """Run the prompt as a local Python program instead of calling Claude."""
    spawn = asyncio.create_subprocess_exec
    processes = []
    started = asyncio.Event()

    async def run(*cmd, **kwargs):
        p = await spawn(sys.executable, "-c", cmd[-1], **kwargs)
        processes.append(p)
        started.set()
        return p

    monkeypatch.setattr(asyncio, "create_subprocess_exec", run)
    return processes, started


@pytest.mark.slow
@pytest.mark.asyncio
async def test_real_large_output(tmp_path, python_agent):
    script = "import sys; sys.stdout.write('abc\\n' * 262144); sys.stderr.write('x' * 1048576)"
    count = await claude.invoke_claude_code(
        script, str(tmp_path), claude.ClaudeCodeConfig(timeout=10), parse_fn=lambda lines: sum(1 for _ in lines)
    )
    assert count == 262144


@pytest.mark.slow
@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_real_interruption_reaps_child(tmp_path, python_agent, cancel):
    processes, started = python_agent
    config = claude.ClaudeCodeConfig(timeout=10 if cancel else 0.1)
    task = asyncio.create_task(claude.invoke_claude_code("import time; time.sleep(30)", str(tmp_path), config))
    if cancel:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else AgentTimeoutError):
        await task
    assert processes[0].returncode is not None

def test_oversize_result_retains_reported_terminal_usage(monkeypatch, tmp_path):
    ending = json.dumps({
        "type": "result", "subtype": "success", "is_error": False,
        "result": "done", "usage": {"input_tokens": 123, "output_tokens": 7},
    }).encode()
    stub_agent(monkeypatch, b"x" * 1000 + b"\n" + ending)
    monkeypatch.setattr(claude, "_MAX_STDOUT_BYTES", 100)
    monkeypatch.setattr(claude, "_RESULT_TAIL_BYTES", 500)
    with pytest.raises(AgentOutputBudgetExceededError) as exc:
        invoke(tmp_path, parse_fn=parse_stream_json)
    assert exc.value.usage_stats.input_tokens == 123
    assert exc.value.usage_stats.output_tokens == 7
    assert not is_retryable_agent_error(exc.value)
