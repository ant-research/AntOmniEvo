"""Offline tests of documented Claude print-mode stdin semantics."""
import asyncio
import os
import stat
import sys
import tempfile
from unittest.mock import AsyncMock

import pytest

from antomnievo.common.utils.errors import AgentTimeoutError
from antomnievo.proposer.utils import claude_code_utils as claude


@pytest.fixture
def tracked_files(monkeypatch, tmp_path):
    original = tempfile.TemporaryFile
    files = []

    def temporary_file():
        file = original(dir=tmp_path)
        files.append(file)
        return file

    monkeypatch.setattr(tempfile, "TemporaryFile", temporary_file)
    yield files
    assert all(file.closed for file in files)
    assert not list(tmp_path.iterdir())


@pytest.mark.slow
@pytest.mark.asyncio
async def test_prompt_argv_and_file_stdin(monkeypatch, tmp_path, tracked_files):
    spawn = asyncio.create_subprocess_exec
    seen = []

    async def fake_cli(*cmd, **kwargs):
        seen.append(cmd)
        if "stdin" in kwargs:
            assert cmd[-1] == "-p"
            mode = os.fstat(kwargs["stdin"]).st_mode
            assert stat.S_ISREG(mode) and mode & 0o077 == 0
            script = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
            args = []
        else:
            script = "import sys; sys.stdout.buffer.write(sys.argv[1].encode())"
            args = [cmd[-1]]
        return await spawn(sys.executable, "-c", script, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_cli)
    prompts = ["short", "字" * 40000, "a" * 200000 + "\n"]
    got = await asyncio.gather(
        *(claude.invoke_claude_code(p, str(tmp_path), claude.ClaudeCodeConfig()) for p in prompts)
    )
    assert got == prompts
    assert seen[0][-2:] == ("-p", "short")
    assert all(cmd[-1] == "-p" for cmd in seen[1:])
    assert len(tracked_files) == 8


@pytest.mark.slow
@pytest.mark.asyncio
async def test_long_prompt_cancellation_reaps_and_closes(monkeypatch, tmp_path, tracked_files):
    spawn = asyncio.create_subprocess_exec
    started = asyncio.Event()
    children = []

    async def fake_cli(*cmd, **kwargs):
        child = await spawn(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
        children.append(child)
        started.set()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_cli)
    task = asyncio.create_task(
        claude.invoke_claude_code("x" * 150000, str(tmp_path), claude.ClaudeCodeConfig())
    )
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert children[0].returncode is not None
    assert len(tracked_files) == 3


@pytest.mark.asyncio
async def test_long_prompt_exec_failure_closes_files(monkeypatch, tmp_path, tracked_files):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError))
    with pytest.raises(FileNotFoundError):
        await claude.invoke_claude_code("x" * 150000, str(tmp_path), claude.ClaudeCodeConfig())
    assert len(tracked_files) == 3


@pytest.mark.slow
@pytest.mark.asyncio
async def test_long_prompt_timeout_reaps_and_closes(monkeypatch, tmp_path, tracked_files):
    spawn = asyncio.create_subprocess_exec
    children = []

    async def fake_cli(*cmd, **kwargs):
        child = await spawn(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_cli)
    with pytest.raises(AgentTimeoutError):
        await claude.invoke_claude_code(
            "x" * 150000, str(tmp_path), claude.ClaudeCodeConfig(timeout=0.05)
        )
    assert children[0].returncode is not None
    assert len(tracked_files) == 3
