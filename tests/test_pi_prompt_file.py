"""Regression tests for the long-prompt @file handling in invoke_pi_coding_agent.

Issue #39: the prompt file name was derived from (pid, whole second), so two
concurrent invocations in the same cwd wrote and unlinked the *same* file —
one Pi process could read the other's prompt, or find the file already gone.
Cleanup also only ran on the success path, leaking the file on timeout /
non-zero exit / cancellation.

These tests drive ``invoke_pi_coding_agent`` with a fake subprocess and only
inspect the @file path it hands to Pi; no real Pi CLI or network is needed.
"""
import asyncio
import os
import tempfile
from unittest.mock import patch

import pytest

import antomnievo.proposer.utils.pi_coding_agent_utils as u

_LONG_A = "A" * 150_000
_LONG_B = "B" * 150_000


class _FakeProc:
    returncode = 0

    def __init__(self, prompt_path=None, inline=None):
        self.prompt_path = prompt_path
        self.inline = inline
        self.captured = None


def _install_fakes(procs):
    """Patch create_subprocess_exec + communicate_with_timeout.

    The fake communicate() reads the @file *after* an ``await`` so that
    concurrent invocations have all had a chance to write (and, in the buggy
    version, overwrite/unlink) the shared file — matching the real race.
    """

    async def fake_exec(*cmd, **kwargs):
        prompt_path, inline = None, None
        for i, arg in enumerate(cmd):
            if arg == "-p" and i + 1 < len(cmd):
                value = cmd[i + 1]
                if isinstance(value, str) and value.startswith("@"):
                    prompt_path = value[1:]
                else:
                    inline = value
                break
        # invoke_pi_coding_agent now streams stdout into a spill-file fd
        # instead of PIPE; emulate the child writing its NDJSON there.
        os.write(kwargs["stdout"], b"{}")
        proc = _FakeProc(prompt_path, inline)
        procs.append(proc)
        return proc

    async def fake_communicate(process, timeout, label):
        await asyncio.sleep(0)  # let sibling invocations reach the read point
        if process.prompt_path is not None:
            try:
                with open(process.prompt_path, encoding="utf-8") as fh:
                    process.captured = fh.read()[0]
            except FileNotFoundError:
                process.captured = "MISSING"
        else:
            process.captured = process.inline[0] if process.inline else None
        return b"{}", b""

    return (
        patch.object(u.asyncio, "create_subprocess_exec", new=fake_exec),
        patch.object(u, "communicate_with_timeout", new=fake_communicate),
    )


def _run_concurrent_long_prompts(tmp_path):
    procs = []
    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

    async def main():
        return await asyncio.gather(
            u.invoke_pi_coding_agent(_LONG_A, str(tmp_path), cfg),
            u.invoke_pi_coding_agent(_LONG_B, str(tmp_path), cfg),
        )

    patches = _install_fakes(procs)
    for p in patches:
        p.start()
    try:
        asyncio.run(main())
    finally:
        for p in reversed(patches):
            p.stop()
    return procs


def test_concurrent_long_prompts_do_not_clobber(tmp_path):
    """Two concurrent long prompts must each reach their own Pi process."""
    procs = _run_concurrent_long_prompts(tmp_path)
    captured = [p.captured for p in procs]
    assert captured == ["A", "B"], (
        "concurrent prompts clobbered each other (one read the other's "
        f"prompt or the file was unlinked early): {captured}"
    )


def test_prompt_file_removed_on_success(tmp_path):
    procs = _run_concurrent_long_prompts(tmp_path)
    assert all(p.prompt_path for p in procs)  # long prompts went through @file
    leftovers = [f for f in os.listdir(tmp_path) if f.startswith(".pi_prompt_")]
    assert leftovers == [], f"prompt files leaked on success: {leftovers}"


def test_prompt_file_removed_on_nonzero_exit(tmp_path):
    procs = []

    async def fake_exec(*cmd, **kwargs):
        prompt_path = None
        for i, arg in enumerate(cmd):
            if arg == "-p" and i + 1 < len(cmd):
                value = cmd[i + 1]
                if isinstance(value, str) and value.startswith("@"):
                    prompt_path = value[1:]
                break
        proc = _FakeProc(prompt_path)
        proc.returncode = 2
        procs.append(proc)
        return proc

    async def fake_communicate(process, timeout, label):
        return b"", b"boom"

    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

    async def main():
        return await u.invoke_pi_coding_agent(_LONG_A, str(tmp_path), cfg)

    with patch.object(u.asyncio, "create_subprocess_exec", new=fake_exec), \
         patch.object(u, "communicate_with_timeout", new=fake_communicate):
        with pytest.raises(RuntimeError):
            asyncio.run(main())

    leftovers = [f for f in os.listdir(tmp_path) if f.startswith(".pi_prompt_")]
    assert leftovers == [], f"prompt file leaked after non-zero exit: {leftovers}"


def test_prompt_file_removed_on_timeout(tmp_path):
    """Timeout must still clean up the prompt file (finally, not success-only)."""
    from antomnievo.common.utils.errors import AgentTimeoutError

    procs = []

    async def fake_exec(*cmd, **kwargs):
        prompt_path = None
        for i, arg in enumerate(cmd):
            if arg == "-p" and i + 1 < len(cmd):
                value = cmd[i + 1]
                if isinstance(value, str) and value.startswith("@"):
                    prompt_path = value[1:]
                break
        proc = _FakeProc(prompt_path)
        procs.append(proc)
        return proc

    async def fake_communicate(process, timeout, label):
        raise AgentTimeoutError("simulated timeout")

    cfg = u.PiCodingAgentConfig(pi_path="pi", model="m")

    async def main():
        return await u.invoke_pi_coding_agent(_LONG_A, str(tmp_path), cfg)

    with patch.object(u.asyncio, "create_subprocess_exec", new=fake_exec), \
         patch.object(u, "communicate_with_timeout", new=fake_communicate):
        with pytest.raises(AgentTimeoutError):
            asyncio.run(main())

    leftovers = [f for f in os.listdir(tmp_path) if f.startswith(".pi_prompt_")]
    assert leftovers == [], f"prompt file leaked after timeout: {leftovers}"
