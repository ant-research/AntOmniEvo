"""Tests for stdout/stderr disk-spill bounding in invoke_pi_coding_agent.

Issue #39 (second half): PIPE + communicate() retains complete stdout/stderr
in memory, so a chatty or runaway Pi session grows parent memory without
bound, squared by concurrent invocations. The fix spills both streams to
mkstemp files the subprocess writes directly, reads them back bounded, and
unlinks them on every path (same contract as the @prompt file).

Like test_pi_prompt_file.py, these tests fake the subprocess and inspect
only the fds / temp files invoke hands out; no real Pi CLI required.
"""
import asyncio
import os
import tempfile
from unittest.mock import patch

import pytest

import antomnievo.proposer.utils.pi_coding_agent_utils as u
from antomnievo.common.utils.errors import (
    AgentOutputBudgetExceededError,
    is_retryable_agent_error,
)


class _FakeProc:
    returncode = 0

    def __init__(self, stdout_payload=b"{}", stderr_payload=b"", returncode=0):
        self._stdout_payload = stdout_payload
        self._stderr_payload = stderr_payload
        self.returncode = returncode

    async def communicate(self):
        return b"", b""


def _fake_exec_factory(spawn):
    """Wrap ``spawn(cmd, kwargs) -> _FakeProc`` into a create_subprocess_exec fake."""

    async def fake_exec(*cmd, **kwargs):
        # Emulate the child writing to the spill fds the parent passed in.
        proc = spawn(cmd, kwargs)  # sync factory: builds the _FakeProc
        if proc._stdout_payload:
            os.write(kwargs["stdout"], proc._stdout_payload)
        if proc._stderr_payload:
            os.write(kwargs["stderr"], proc._stderr_payload)
        return proc

    return fake_exec


async def _fake_communicate(process, timeout, label):
    return b"", b""


def _invoke(stdout_payload=b"{}", stderr_payload=b"", returncode=0):
    """Run one invocation with a fake subprocess; return (result, exc)."""
    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

    def spawn(cmd, kwargs):
        return _FakeProc(stdout_payload, stderr_payload, returncode)

    async def main():
        return await u.invoke_pi_coding_agent("p", tempfile.gettempdir(), cfg)

    try:
        with patch.object(u.asyncio, "create_subprocess_exec",
                          new=_fake_exec_factory(spawn)), \
             patch.object(u, "communicate_with_timeout", new=_fake_communicate):
            return asyncio.run(main()), None
    except Exception as exc:  # noqa: BLE001 - test helper re-raises via tuple
        return None, exc


def _leftover_spills(directory):
    return [f for f in os.listdir(directory) if f.startswith("pi_spill_")]


@pytest.fixture
def isolated_tempdir(tmp_path, monkeypatch):
    """Point mkstemp's default dir at tmp_path so tests can spot leaks."""
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    return tmp_path


def test_output_streamed_to_fd_and_returned(isolated_tempdir):
    payload = b'{"type": "x"}\n' * 100
    result, exc = _invoke(stdout_payload=payload)
    assert exc is None
    assert result == payload.decode()
    assert _leftover_spills(isolated_tempdir) == [], "spill files leaked on success"


def test_spill_files_removed_on_nonzero_exit(isolated_tempdir):
    _, exc = _invoke(stdout_payload=b"x", stderr_payload=b"boom", returncode=2)
    assert isinstance(exc, RuntimeError)
    assert "boom" in str(exc)
    assert _leftover_spills(isolated_tempdir) == [], "spill files leaked on non-zero exit"


def test_spill_files_removed_on_timeout(isolated_tempdir):
    from antomnievo.common.utils.errors import AgentTimeoutError

    def run():
        cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

        def spawn(cmd, kwargs):
            return _FakeProc()

        async def fake_timeout(process, timeout, label):
            raise AgentTimeoutError("simulated timeout")

        async def main():
            return await u.invoke_pi_coding_agent("p", str(isolated_tempdir), cfg)

        with patch.object(u.asyncio, "create_subprocess_exec",
                          new=_fake_exec_factory(spawn)), \
             patch.object(u, "communicate_with_timeout", new=fake_timeout):
            return asyncio.run(main())

    with pytest.raises(AgentTimeoutError):
        run()
    assert _leftover_spills(isolated_tempdir) == [], "spill files leaked on timeout"


def test_stdout_budget_violation_is_fatal_not_retryable(isolated_tempdir):
    _, exc = _invoke(stdout_payload=b"x" * (u._MAX_STDOUT_BYTES + 1))
    assert isinstance(exc, AgentOutputBudgetExceededError), exc
    assert str(u._MAX_STDOUT_BYTES) in str(exc)
    # Violating the output budget must not enter the gateway-error retry path.
    assert not is_retryable_agent_error(exc)
    assert _leftover_spills(isolated_tempdir) == [], "spill files leaked on budget violation"


def test_output_within_budget_passes(isolated_tempdir):
    payload = b"x" * (u._MAX_STDOUT_BYTES - 1)
    result, exc = _invoke(stdout_payload=payload)
    assert exc is None
    assert len(result) == u._MAX_STDOUT_BYTES - 1


def test_stderr_tail_bounded_in_nonzero_exit_message(isolated_tempdir):
    # 1 MiB of stderr, but only the last _STDERR_TAIL_BYTES may reach the log
    # / error message — the rest must stay on disk and be discarded.
    big_stderr = (b"s" * (u._STDERR_TAIL_BYTES - 8)) + b"[[THERE]]"
    _, exc = _invoke(stdout_payload=b"", stderr_payload=b"z" * (1024 * 1024) + big_stderr,
                     returncode=3)
    assert isinstance(exc, RuntimeError)
    assert "[[THERE]]" in str(exc)
    assert str(exc).count("z") < 100, "full unbounded stderr reached the error message"


def test_parse_fn_consumes_spill_without_full_string(isolated_tempdir):
    """With parse_fn the output must stream: the consumer sees each line, the
    full stdout string is never assembled, and results pass through."""
    from antomnievo.common.utils.trajectory_parser import parse_pi_json_output

    # One minimal assistant event the real parser understands.
    payload = b'{"type": "assistant", "message": {"content": []}}\n'
    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")
    seen_lines = []

    def spy_lines(lines):
        for line in lines:
            seen_lines.append(line)
            yield line

    def spawn(cmd, kwargs):
        # Force a big disk footprint: memory must not track it.
        return _FakeProc(stdout_payload=payload * 5000)

    async def main():
        return await u.invoke_pi_coding_agent(
            "p", str(isolated_tempdir), cfg,
            parse_fn=lambda lines: parse_pi_json_output(spy_lines(lines)),
        )

    with patch.object(u.asyncio, "create_subprocess_exec",
                     new=_fake_exec_factory(spawn)), \
         patch.object(u, "communicate_with_timeout", new=_fake_communicate):
        result, exc = asyncio.run(main()), None

    assert exc is None
    trajectory, stats = result
    assert len(seen_lines) == 5000  # streamed line-by-line, not as one blob
    assert all(isinstance(line, str) for line in seen_lines)
    assert trajectory is not None
    assert _leftover_spills(isolated_tempdir) == []


def test_concurrent_invocations_keep_outputs_isolated(isolated_tempdir):
    """N concurrent invokes must each stream their OWN NDJSON through
    parse_fn — no cross-talk, no partial reads, no fd collisions."""
    import json as _json

    n = 20
    payloads = [
        _json.dumps({"idx": i}).encode() + b"\n" for i in range(n)
    ]

    def spawn_for(payload):
        def spawn(cmd, kwargs):
            # emulate the child writing its own payload to its own fd
            os.write(kwargs["stdout"], payload)
            return _FakeProc()
        return spawn

    created = []
    orig_exec = u.asyncio.create_subprocess_exec

    async def fake_exec(*cmd, **kwargs):
        # Yield control so the N invocations truly interleave (fake
        # communicate also releases once); without this, gather runs each
        # invoke to completion before scheduling the next and the run is
        # sequential in disguise.
        await asyncio.sleep(0)
        fd = kwargs["stdout"]
        created.append(fd)
        # write AFTER the yield: fd is still valid because invoke holds it
        # open for exactly the concurrent window
        os.write(fd, payloads[len(created) - 1])
        return _FakeProc()

    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

    def first_int(line_iter):
        for line in line_iter:
            return _json.loads(line)["idx"]
        raise AssertionError("no lines streamed")

    async def main():
        tasks = [
            u.invoke_pi_coding_agent(
                f"p{i}", str(isolated_tempdir), cfg, parse_fn=first_int
            )
            for i in range(n)
        ]
        return await asyncio.gather(*tasks)

    with patch.object(u.asyncio, "create_subprocess_exec", new=fake_exec), \
         patch.object(u, "communicate_with_timeout", new=_fake_communicate):
        results = asyncio.run(main())

    assert sorted(results) == list(range(n)), (
        f"outputs crossed between concurrent invocations: {sorted(results)}"
    )
    # each invocation opened a distinct fd
    assert len(set(created)) == n
    assert _leftover_spills(isolated_tempdir) == []
