"""Tests for Pi Coding Agent invocation retry on transient gateway errors.

Covers the pure decision helpers (``classify_agent_error``, ``retry_backoff_seconds``)
and the retry loop inside ``PiCodingAgentProposer.invoke_agent``. The loop is
exercised in isolation via ``__new__`` + the two attributes the method reads
(``self._sem``, ``self._config``), with ``invoke_pi_coding_agent`` and
``parse_pi_json_output`` stubbed — no TunableArtifactSchema/CandidateStore/Evaluator needed.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import antomnievo.proposer.pi_coding_agent_proposer as mod
from antomnievo.common.utils.errors import (
    MAX_RETRY_ATTEMPTS,
    AgentEmptyResponseError,
    AgentTimeoutError,
    classify_agent_error,
)
from antomnievo.model.trajectory import Span, Trajectory
from antomnievo.model.usage_stats import UsageStats


def _make_proposer():
    """A proposer with only the attrs ``invoke_agent`` touches — bypasses the
    heavy BaseProposer construction (TunableArtifactSchema/store/evaluator)."""
    p = mod.PiCodingAgentProposer.__new__(mod.PiCodingAgentProposer)
    p._sem = asyncio.Semaphore(2)
    p._config = MagicMock()
    return p


def _healthy_trajectory() -> Trajectory:
    """A session that did work and ended with a final text message."""
    tool = Span(name="read", span_type="tool_call", input={"path": "/x"})
    return Trajectory(
        root_span_list=[
            Span(name="model", span_type="model", children=[tool]),
            Span(name="model", span_type="model", output="done"),
        ],
        errors=[],
    )


def _degenerate_trajectory() -> Trajectory:
    """Gateway-overload shape: one productive turn, then 4 consecutive empty
    model responses (no text / thinking / tool calls) and a clean CLI exit."""
    tool = Span(name="read", span_type="tool_call", input={"path": "/x"})
    return Trajectory(
        root_span_list=[
            Span(name="model", span_type="model", children=[tool]),
            *[Span(name="model", span_type="model") for _ in range(4)],
        ],
        errors=[],
    )


# ---- pure helpers ----

@pytest.mark.parametrize(
    "text,want",
    [
        ("HTTP 429 Too Many Requests", "retryable"),
        ("rate limit exceeded for kimi-k2.5", "retryable"),
        ("Error: 503 Service Unavailable", "retryable"),
        ("overloaded. Please retry.", "retryable"),
        ("gateway timeout from upstream", "retryable"),
        # observed in production (iter-18 log)
        ("LLM call failed: Connection error.", "retryable"),
        ("antchat 401 服务未授权", "fatal"),
        ("403 Forbidden: invalid api key", "fatal"),
        ("NameError: name '_x' is not defined", "unknown"),
        ("HTTP 500 Internal Server Error", "retryable"),
        ("500 server error", "retryable"),
        ("could not parse record 1500", "unknown"),
        ("file 500 missing", "unknown"),
        ("", "unknown"),
        # fatal wins over a concurrent retryable marker
        ("429 rate limit but really 401 unauthorized", "fatal"),
    ],
)
def test_classify_agent_error(text, want):
    assert classify_agent_error(text) == want


# ---- loop behavior (tenacity-decorated _invoke_pi_once) ----

def _patch_sleep():
    """Replace asyncio.sleep with a no-await AsyncMock so tests don't really wait."""
    return patch.object(asyncio, "sleep", new=AsyncMock())


def test_retries_transient_runtime_error_then_succeeds():
    p = _make_proposer()
    calls = {"n": 0}

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return parse_fn("raw-ok")

    def fake_parse(raw):
        return _healthy_trajectory(), UsageStats()

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         patch.object(mod, "parse_pi_json_output", fake_parse), \
         _patch_sleep() as sleep_mock:
        traj, stats = asyncio.run(p.invoke_agent("p", "/tmp"))

    assert calls["n"] == 3          # 2 failed + 1 success
    assert sleep_mock.await_count == 2
    assert traj.errors == []


def test_no_retry_on_fatal_auth_error():
    p = _make_proposer()

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        raise RuntimeError("antchat 401 unauthorized")

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         _patch_sleep() as sleep_mock:
        with pytest.raises(RuntimeError):
            asyncio.run(p.invoke_agent("p", "/tmp"))

    assert sleep_mock.await_count == 0   # 401 is fatal — surface immediately


def test_unknown_error_not_retried():
    p = _make_proposer()

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        raise RuntimeError("ModuleNotFoundError: no module named 'foo'")

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         _patch_sleep() as sleep_mock:
        with pytest.raises(RuntimeError):
            asyncio.run(p.invoke_agent("p", "/tmp"))

    assert sleep_mock.await_count == 0


def test_retries_trajectory_rate_limit_then_succeeds():
    p = _make_proposer()
    state = {"n": 0}

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        state["n"] += 1
        # The production path streams via parse_fn; emulate that handoff
        # (parse_fn here is the patched fake parser).
        return parse_fn("raw")

    def fake_parse(raw):
        if state["n"] < 2:
            return Trajectory(root_span_list=[], errors=["429 rate limit exceeded"]), UsageStats()
        return _healthy_trajectory(), UsageStats()

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         patch.object(mod, "parse_pi_json_output", fake_parse), \
         _patch_sleep() as sleep_mock:
        traj, stats = asyncio.run(p.invoke_agent("p", "/tmp"))

    assert state["n"] == 2
    assert sleep_mock.await_count == 1
    assert traj.errors == []


def test_no_retry_when_trajectory_error_is_fatal():
    p = _make_proposer()
    state = {"n": 0}

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        state["n"] += 1
        # The production path streams via parse_fn; emulate that handoff
        # (parse_fn here is the patched fake parser).
        return parse_fn("raw")

    def fake_parse(raw):
        return Trajectory(root_span_list=[], errors=["401 unauthorized"]), UsageStats()

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         patch.object(mod, "parse_pi_json_output", fake_parse), \
         _patch_sleep() as sleep_mock:
        traj, stats = asyncio.run(p.invoke_agent("p", "/tmp"))

    assert state["n"] == 1
    assert sleep_mock.await_count == 0
    assert "401" in traj.errors[0]


def test_exhausts_retries_on_runtime_error_then_reraises():
    p = _make_proposer()

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        raise RuntimeError("429 Too Many Requests")

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         _patch_sleep() as sleep_mock:
        with pytest.raises(RuntimeError):
            asyncio.run(p.invoke_agent("p", "/tmp"))

    # 5 attempts → sleeps after attempts 1..4
    assert sleep_mock.await_count == MAX_RETRY_ATTEMPTS - 1


def test_exhausts_trajectory_rate_limit_reraises():
    """When retries are exhausted on the trajectory-error path the original
    RuntimeError is re-raised (``reraise=True``) — the phase is marked failed
    via the exception path, same as exhausting on a non-zero Pi exit."""
    p = _make_proposer()

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        # The production path streams via parse_fn; emulate that handoff
        # (parse_fn here is the patched fake parser).
        return parse_fn("raw")

    def fake_parse(raw):
        return Trajectory(root_span_list=[], errors=["429 rate limit"]), UsageStats()

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         patch.object(mod, "parse_pi_json_output", fake_parse), \
         _patch_sleep() as sleep_mock:
        with pytest.raises(RuntimeError):
            asyncio.run(p.invoke_agent("p", "/tmp"))

    assert sleep_mock.await_count == MAX_RETRY_ATTEMPTS - 1


# ---- degenerate (empty-response) trajectories ----

def test_retries_degenerate_trajectory_then_succeeds():
    """A clean-exit session whose model responses turn empty is retried — this
    failure mode carries no error text, so it never reaches trajectory.errors
    and previously slipped through as a silent success."""
    p = _make_proposer()
    state = {"n": 0}

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        state["n"] += 1
        # The production path streams via parse_fn; emulate that handoff
        # (parse_fn here is the patched fake parser).
        return parse_fn("raw")

    def fake_parse(raw):
        if state["n"] < 3:
            return _degenerate_trajectory(), UsageStats()
        return _healthy_trajectory(), UsageStats()

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         patch.object(mod, "parse_pi_json_output", fake_parse), \
         _patch_sleep() as sleep_mock:
        traj, stats = asyncio.run(p.invoke_agent("p", "/tmp"))

    assert state["n"] == 3
    assert sleep_mock.await_count == 2
    assert traj.errors == []


def test_exhausts_degenerate_trajectory_reraises():
    p = _make_proposer()

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        # The production path streams via parse_fn; emulate that handoff
        # (parse_fn here is the patched fake parser).
        return parse_fn("raw")

    def fake_parse(raw):
        return _degenerate_trajectory(), UsageStats()

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         patch.object(mod, "parse_pi_json_output", fake_parse), \
         _patch_sleep() as sleep_mock:
        with pytest.raises(AgentEmptyResponseError):
            asyncio.run(p.invoke_agent("p", "/tmp"))

    assert sleep_mock.await_count == MAX_RETRY_ATTEMPTS - 1


def test_single_trailing_empty_span_tolerated():
    """One content-free final message right after the last tool call is a
    healthy end (work was done) — must NOT be flagged degenerate."""
    p = _make_proposer()

    async def fake_invoke(prompt, cwd, config, parse_fn=None):
        # The production path streams via parse_fn; emulate that handoff
        # (parse_fn here is the patched fake parser).
        return parse_fn("raw")

    def fake_parse(raw):
        tool = Span(name="write", span_type="tool_call", input={"path": "/x"})
        traj = Trajectory(
            root_span_list=[
                Span(name="model", span_type="model", children=[tool]),
                Span(name="model", span_type="model"),  # one empty final message
            ],
            errors=[],
        )
        return traj, UsageStats()

    with patch.object(mod, "invoke_pi_coding_agent", fake_invoke), \
         patch.object(mod, "parse_pi_json_output", fake_parse), \
         _patch_sleep() as sleep_mock:
        traj, _ = asyncio.run(p.invoke_agent("p", "/tmp"))

    assert sleep_mock.await_count == 0
    assert traj.errors == []


# ---- subprocess lifecycle: timeout must kill + reap the Pi process ----

def test_timeout_kills_and_reaps_pi_subprocess():
    """Regression: ``wait_for(communicate(), timeout)`` abandoning the coroutine
    leaves the Pi subprocess running (observed in production: a stuck Pi lived
    13.5h under the optimizer). On timeout the wrapper must kill + reap it and
    still raise TimeoutError."""
    import antomnievo.proposer.utils.pi_coding_agent_utils as u

    class _FakeProc:
        def __init__(self):
            self.returncode = None
            self.pid = 12345  # communicate_with_timeout logs process.pid on kill
            self.killed = False
            self.reaped = False

        async def communicate(self):
            if not self.killed:
                await asyncio.Future()  # hangs until killed — a stuck Pi
            # Post-SIGKILL, communicate() drains to EOF and reaps; model that,
            # otherwise the wrapper's salvage drain waits out its grace window
            # and the process is never reaped.
            await self.wait()
            return b"", b""

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            self.reaped = True
            return self.returncode

    proc = _FakeProc()
    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m", timeout=0.05)
    with patch.object(u.asyncio, "create_subprocess_exec", new=AsyncMock(return_value=proc)):
        # AgentTimeoutError subclasses asyncio.TimeoutError, which is only an
        # alias of built-in TimeoutError on Python 3.11+ — on 3.10 the raises
        # check must name the concrete class.
        with pytest.raises(AgentTimeoutError):
            asyncio.run(u.invoke_pi_coding_agent("p", "/tmp", cfg))
    assert proc.killed
    assert proc.reaped


@pytest.mark.parametrize("other", ["401 unauthorized", "missing executable"])
def test_mixed_errors_are_not_retried(other):
    p = _make_proposer()
    trajectory = Trajectory(root_span_list=[], errors=["429 rate limit", other])
    invoke = AsyncMock(return_value=(trajectory, UsageStats()))
    with patch.object(mod, "invoke_pi_coding_agent", invoke), _patch_sleep() as sleep_mock:
        actual, _ = asyncio.run(p.invoke_agent("p", "/tmp"))
    assert actual is trajectory
    invoke.assert_awaited_once()
    sleep_mock.assert_not_awaited()
