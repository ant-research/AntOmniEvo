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

    # One minimal start/end event pair the real parser understands.
    payload = (
        b'{"type": "message_start", "message": {"role": "assistant"}}\n'
        b'{"type": "message_end", "message": {"role": "assistant", "content": []}}\n'
    )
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
    assert len(seen_lines) == 10000  # streamed line-by-line, not as one blob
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


def test_streamed_and_string_parsing_are_equivalent(tmp_path):
    """_pi_lines must not change parser semantics: feeding the SAME NDJSON
    as a complete string and as a line iterable must yield identical
    Trajectory + UsageStats (covers strip/blank-line/CRLF drift)."""
    import datetime

    from antomnievo.common.utils.trajectory_parser import parse_pi_json_output

    ndjson_lines = [
        "",
        "   ",  # blank + whitespace-only lines are noise
        '{"type": "message_start", "message": {"role": "assistant"}}',
        '{"type": "message_end", "message": {"role": "assistant", '
        '"content": [{"type": "text", "text": "hello"}, '
        '{"type": "thinking", "thinking": "hm"}], '
        '"usage": {"input": 10, "output": 5, "cacheRead": 2, "cacheWrite": 1}}}',
        "",  # blank line mid-stream — parser must skip and both paths agree
        '{"type": "message_start", "message": {"role": "assistant"}}',
        '{"type": "message_end", "message": {"role": "assistant", '
        '"content": [{"type": "text", "text": "world"}], '
        '"usage": {"input": 7, "output": 3}}}',
        "not-json-at-all,",  # malformed line: skipped (preexisting behavior)
        # ONE event split across two physical lines? NDJSON never does this;
        # such a file is malformed and the string/iter paths must agree.
        '{"type": "trailing-broken"',
    ]
    as_str = "\n".join(ndjson_lines) + "\r\n"  # trailing CRLF included
    # File-like: one already-split line per yield (exactly what _line_iter
    # produces from the spill fd), preserving the trailing CRLF line.
    as_lines = iter(ndjson_lines + ["\r\n"])

    def stable(traj):
        """Span trees minus volatile fields (uuid ids, wall-clock times)."""
        def proj(span):
            return {
                "name": span.name, "span_type": span.span_type,
                "input": span.input, "output": span.output,
                "children": [proj(c) for c in span.children],
            }
        return {
            "spans": [proj(s) for s in traj.root_span_list],
            "errors": traj.errors,
        }

    via_str = parse_pi_json_output(as_str)
    via_iter = parse_pi_json_output(iter(as_lines))
    assert stable(via_str[0]) == stable(via_iter[0]), \
        "streaming changed Trajectory semantics"
    assert via_str[1] == via_iter[1], "streaming changed UsageStats"
    # sanity: the parse actually consumed the content — two model spans,
    # first with hello-text + hm-thinking children, and both usages summed
    assert len(via_str[0].root_span_list) == 2
    first = via_str[0].root_span_list[0]
    assert first.output == "hello"
    assert [c.output for c in first.children if c.span_type == "thinking"] == ["hm"]
    assert via_str[1].input_tokens == 17
    assert via_str[1].output_tokens == 8
    assert via_str[1].cache_read_input_tokens == 2
    assert via_str[1].cache_creation_input_tokens == 1


def test_budget_uses_small_monkeypatched_limit(isolated_tempdir, monkeypatch):
    """Budget paths guarded with a tiny limit — no 64 MiB allocations."""
    monkeypatch.setattr(u, "_MAX_STDOUT_BYTES", 1024)

    # exactly at limit passes
    ok, exc = _invoke(stdout_payload=b"x" * 1024)
    assert exc is None and len(ok) == 1024

    # one byte over fails, non-retryable, spill cleaned
    _, exc = _invoke(stdout_payload=b"y" * 1025)
    assert isinstance(exc, AgentOutputBudgetExceededError)
    assert "1025" in str(exc) and "1024" in str(exc)
    assert _leftover_spills(isolated_tempdir) == []


def test_budget_violation_never_calls_parse_fn(isolated_tempdir, monkeypatch):
    monkeypatch.setattr(u, "_MAX_STDOUT_BYTES", 64)

    def boom(lines):
        raise AssertionError("parse_fn must not run on over-budget output")
        yield  # pragma: no cover

    def run():
        cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

        def spawn(cmd, kwargs):
            return _FakeProc(stdout_payload=b"x" * 65)

        async def main():
            return await u.invoke_pi_coding_agent(
                "p", str(isolated_tempdir), cfg, parse_fn=boom
            )

        with patch.object(u.asyncio, "create_subprocess_exec",
                          new=_fake_exec_factory(spawn)), \
             patch.object(u, "communicate_with_timeout", new=_fake_communicate):
            return asyncio.run(main())

    with pytest.raises(AgentOutputBudgetExceededError):
        run()
    assert _leftover_spills(isolated_tempdir) == []


def test_huge_stdout_on_crash_reaches_error_message_only_as_tail(isolated_tempdir):
    """A crashing Pi with runaway stdout must not embed megabytes in the
    RuntimeError message — only the last _STDOUT_TAIL_BYTES."""
    huge = b"S" * (2 * 1024 * 1024) + b"[[TAIL-MARKER]]"
    _, exc = _invoke(stdout_payload=huge, returncode=1)
    assert isinstance(exc, RuntimeError)
    assert "[[TAIL-MARKER]]" in str(exc)
    assert str(exc).count("S") <= u._STDOUT_TAIL_BYTES, \
        "unbounded stdout reached the error message"


def test_spill_files_removed_when_exec_fails(isolated_tempdir):
    """create_subprocess_exec raising (e.g. missing binary) must not leak
    either spill file."""
    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

    async def failing_exec(*cmd, **kwargs):
        raise FileNotFoundError("pi: no such binary")

    async def main():
        return await u.invoke_pi_coding_agent("p", str(isolated_tempdir), cfg)

    with patch.object(u.asyncio, "create_subprocess_exec", new=failing_exec):
        with pytest.raises(FileNotFoundError):
            asyncio.run(main())
    assert _leftover_spills(isolated_tempdir) == []


def test_spill_files_removed_on_cancellation(isolated_tempdir):
    """Task cancellation is the third propagation path (vs timeout/banner
    errors) — the finally must still close+unlink both spill fds."""
    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

    def spawn(cmd, kwargs):
        return _FakeProc(stdout_payload=b"partial")

    async def hanging_communicate(process, timeout, label):
        await asyncio.Event().wait()  # never resolves; cancelled from outside

    async def main():
        return await u.invoke_pi_coding_agent("p", str(isolated_tempdir), cfg)

    async def canceller():
        task = asyncio.ensure_future(main())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with patch.object(u.asyncio, "create_subprocess_exec",
                      new=_fake_exec_factory(spawn)), \
         patch.object(u, "communicate_with_timeout", new=hanging_communicate):
        asyncio.run(canceller())

    leftovers = _leftover_spills(isolated_tempdir)
    assert leftovers == [], f"spill files leaked on cancellation: {leftovers}"


def test_real_subprocess_writes_into_spill_fds(isolated_tempdir):
    """END-TO-END with a REAL child process (all other tests fake
    create_subprocess_exec, which cannot notice fd-inheritance/dup2/close_fds
    regressions in how the bare int fds are handed to asyncio).

    /bin/echo as the "agent": it prints its argv to the passed stdout fd.
    """
    import shutil

    if not shutil.which("echo") and not os.path.exists("/bin/echo"):
        pytest.skip("no /bin/echo on this platform")

    cfg = u.PiCodingAgentConfig(pi_path="/bin/echo", model="m", timeout=10)
    collector = {}

    def collect(lines):
        collector["lines"] = list(lines)

    async def main():
        return await u.invoke_pi_coding_agent(
            "p", str(isolated_tempdir), cfg, parse_fn=collect
        )

    out = asyncio.run(main())
    assert out is None  # parse_fn's return passes through
    # echo printed the real argv into the spill fd: prove the child's bytes
    # landed on OUR file, i.e. fd inheritance truly works.
    assert any("--mode" in line for line in collector["lines"]), collector
    assert any("json" in line for line in collector["lines"])
    assert _leftover_spills(isolated_tempdir) == []


def test_spill_files_removed_when_parse_fn_raises(isolated_tempdir):
    """A consumer exception mid-stream is yet another path the finally
    must survive (and must propagate, not be swallowed)."""
    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

    def bad_consumer(lines):
        for _ in lines:
            pass
        raise ValueError("consumer bug")

    def spawn(cmd, kwargs):
        return _FakeProc(stdout_payload=b"a\nb\n")

    async def main():
        return await u.invoke_pi_coding_agent(
            "p", str(isolated_tempdir), cfg, parse_fn=bad_consumer
        )

    with patch.object(u.asyncio, "create_subprocess_exec",
                      new=_fake_exec_factory(spawn)), \
         patch.object(u, "communicate_with_timeout", new=_fake_communicate):
        with pytest.raises(ValueError):
            asyncio.run(main())

    assert _leftover_spills(isolated_tempdir) == []


def test_long_prompt_plus_parse_fn_cleans_both_temp_files(isolated_tempdir):
    """The @file path AND the spill path share one finally; with parse_fn
    active both temp-file kinds must vanish together."""
    long_prompt = "P" * (u._MAX_PROMPT_ARG_BYTES + 1)
    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")
    files_seen = {}

    async def fake_exec(*cmd, **kwargs):
        files_seen["prompt"] = [a for a in cmd if isinstance(a, str) and a.startswith("@")]
        return _FakeProc(stdout_payload=b"{}")

    async def main():
        return await u.invoke_pi_coding_agent(
            long_prompt, str(isolated_tempdir), cfg, parse_fn=lambda lines: "done"
        )

    with patch.object(u.asyncio, "create_subprocess_exec", new=fake_exec), \
         patch.object(u, "communicate_with_timeout", new=_fake_communicate):
        assert asyncio.run(main()) == "done"

    assert files_seen["prompt"], "long prompt did not go through @file"
    assert _leftover_spills(isolated_tempdir) == []
    assert [f for f in os.listdir(isolated_tempdir)
            if f.startswith(".pi_prompt_")] == []


def test_empty_stdout_streams_zero_lines_to_parse_fn(isolated_tempdir):
    """Empty output (Pi exited instantly with nothing) must surface as an
    EMPTY stream to parse_fn, never as an error or a single newline."""
    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")
    lines_seen = []

    def spawn(cmd, kwargs):
        return _FakeProc(stdout_payload=b"")

    async def main():
        return await u.invoke_pi_coding_agent(
            "p", str(isolated_tempdir), cfg, parse_fn=lines_seen.extend
        )

    with patch.object(u.asyncio, "create_subprocess_exec",
                      new=_fake_exec_factory(spawn)), \
         patch.object(u, "communicate_with_timeout", new=_fake_communicate):
        asyncio.run(main())

    assert lines_seen == []
    assert _leftover_spills(isolated_tempdir) == []


def test_nonzero_exit_with_both_streams_empty_uses_placeholders(isolated_tempdir):
    """The '' -> '(no stderr output)' / '(no stdout output)' placeholder
    branch of the error message."""
    _, exc = _invoke(stdout_payload=b"", stderr_payload=b"", returncode=7)
    assert isinstance(exc, RuntimeError)
    assert "(no stderr output)" in str(exc)
    assert "(no stdout output)" in str(exc)
