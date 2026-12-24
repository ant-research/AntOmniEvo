"""Utilities for working with Claude Code: invocation and configuration.

Provides:
- ClaudeCodeConfig: configuration for invoking the Claude Code CLI
- invoke_claude_code: async subprocess invocation of Claude Code CLI
"""

import asyncio
import contextlib
import json
import logging
import os
import shlex
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TypeVar, overload

from antomnievo.common.utils.errors import AgentOutputBudgetExceededError, AgentTimeoutError
from antomnievo.common.utils.subprocess_utils import communicate_with_timeout

logger = logging.getLogger(__name__)

T = TypeVar("T")
_MAX_STDOUT_BYTES = 64 * 1024 * 1024
_MAX_PROMPT_ARG_BYTES = 100_000


def _hook_settings() -> str:
    # Claude supports inline JSON --settings. The packaged hook does not
    # depend on the target cwd, user settings directory, or shell PATH.
    script = Path(__file__).with_name("claude_safety_hook.py").resolve(strict=True)
    command = shlex.join([sys.executable, "-I", str(script)])
    return json.dumps({
        "disableAllHooks": False,
        "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]},
    })



@dataclass
class ClaudeCodeConfig:
    """Configuration for invoking Claude Code CLI."""

    claude_code_path: str = "claude"
    model: str = "kimi-k2.5"
    max_turns: int = 150
    timeout: int = 3600
    api_key: str | None = None
    base_url: str | None = None
    max_context_tokens: int | None = None
    autocompact_pct: int | None = None
    config_dir: str | None = None


def _tail(stream: BinaryIO, limit: int) -> str:
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - limit))
    return stream.read(limit).decode(errors="replace")


def _log_timeout_tail(stream: BinaryIO, name: str, chars: int) -> None:
    # Match the pipe diagnostics while reading at most four bytes per UTF-8 character.
    try:
        tail = _tail(stream, 4 * chars)[-chars:]
    except OSError as exc:
        logger.warning("Could not read Claude Code %s after timeout: %s", name, exc)
        return
    if tail:
        logger.error("Claude Code partial %s before kill:\n%s", name, tail)


def _lines(stream: BinaryIO, remaining: int) -> Iterator[str]:
    # Bound reads even if a descendant inherited the descriptor and is still writing.
    while remaining and (line := stream.readline(remaining)):
        remaining -= len(line)
        # The pipe path decoded the whole stream with errors="replace"; keep
        # tolerating stray non-UTF-8 bytes instead of failing the run.
        yield line.decode(errors="replace")


@overload
async def invoke_claude_code(prompt: str, cwd: str, config: ClaudeCodeConfig, *, parse_fn: None = None) -> str: ...


@overload
async def invoke_claude_code(
    prompt: str, cwd: str, config: ClaudeCodeConfig, *, parse_fn: Callable[[Iterable[str]], T]
) -> T: ...


async def invoke_claude_code(
    prompt: str,
    cwd: str,
    config: ClaudeCodeConfig,
    *,
    parse_fn: Callable[[Iterable[str]], T] | None = None,
) -> str | T:
    """Run Claude Code with file-backed stdout and stderr.

    Args:
        prompt: Prompt sent via -p, or text stdin for prompts too large for argv.
        cwd: Working directory for the subprocess.
        config: Claude Code configuration (path, model, env vars, etc.).
        parse_fn: Optional synchronous consumer of the stream-json lines.
            Consume them before returning, while the file is still open.

    Returns:
        The parser result, or raw stdout when no parser is supplied.

    Raises:
        AgentOutputBudgetExceededError: A successful run exceeded the stdout budget.
        RuntimeError: If Claude Code exits with a non-zero return code.
        AgentTimeoutError: If Claude Code exceeds ``config.timeout``; the
            process and its children are killed before raising.
    """
    cmd = [
        config.claude_code_path,
        "--print",
        "--output-format", "stream-json",
        "--verbose",
        "--model", config.model,
        "--dangerously-skip-permissions",
        "--max-turns", str(config.max_turns),
        "--settings", _hook_settings(),
        "-p",
    ]
    long_prompt = len(prompt) > _MAX_PROMPT_ARG_BYTES or len(prompt.encode("utf-8")) > _MAX_PROMPT_ARG_BYTES
    if not long_prompt:
        cmd.append(prompt)
    # Env var reference: https://code.claude.com/docs/en/env-vars
    env = os.environ.copy()
    # Ensure the venv bin directory (where entry-point scripts like
    # validate-analysis live) is on PATH for the Claude Code subprocess.
    venv_bin = os.path.dirname(sys.executable)
    if venv_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = venv_bin + os.pathsep + env.get("PATH", "")
    # CLAUDECODE: set to 1 in shells spawned by Claude Code. Strip it to prevent
    # the nesting guard from blocking programmatic subprocess usage.
    env.pop("CLAUDECODE", None)
    # CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: equivalent of setting
    # DISABLE_AUTOUPDATER, DISABLE_FEEDBACK_COMMAND, DISABLE_ERROR_REPORTING,
    # and DISABLE_TELEMETRY. Reduces non-essential network traffic.
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    # ANTHROPIC_API_KEY: API key sent as X-Api-Key header. When set, this key
    # is used instead of the Claude subscription.
    if config.api_key:
        env["ANTHROPIC_API_KEY"] = config.api_key
    if config.base_url:
        env["ANTHROPIC_BASE_URL"] = config.base_url
    # CLAUDE_CODE_AUTO_COMPACT_WINDOW: set the context capacity in tokens used
    # for auto-compaction calculations. Defaults to the model's context window.
    # When set, CLAUDE_AUTOCOMPACT_PCT_OVERRIDE is applied as a percentage of
    # this value instead of the model's actual context window.
    if config.max_context_tokens:
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(config.max_context_tokens)
    # CLAUDE_AUTOCOMPACT_PCT_OVERRIDE: trigger auto-compaction at this % of
    # CLAUDE_CODE_AUTO_COMPACT_WINDOW. Default ~93.5%; lower values compact
    # earlier to avoid hitting the token limit.
    if config.autocompact_pct:
        env["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"] = str(config.autocompact_pct)
    if config.config_dir:
        env["CLAUDE_CONFIG_DIR"] = config.config_dir

    # Let the child write directly to private files. Their lifetime includes
    # process cleanup and parsing, even when either raises or is cancelled.
    with (
        tempfile.TemporaryFile() as stdout,
        tempfile.TemporaryFile() as stderr,
        tempfile.TemporaryFile() if long_prompt else contextlib.nullcontext() as stdin,
    ):
        # Claude print mode accepts text via stdin. Unlike Pi, it does not
        # need @file syntax. A private, seekable file avoids feeding a pipe
        # concurrently or retaining another prompt copy during communicate().
        if stdin is not None:
            for offset in range(0, len(prompt), 65536):
                stdin.write(prompt[offset : offset + 65536].encode("utf-8"))
            stdin.seek(0)
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdout=stdout.fileno(),
            stderr=stderr.fileno(),
            env=env,
            **({"stdin": stdin.fileno()} if stdin is not None else {}),
        )
        try:
            await communicate_with_timeout(process, config.timeout, "Claude Code")
        except AgentTimeoutError:
            # communicate() cannot collect redirected streams after killing the child.
            _log_timeout_tail(stdout, "stdout", 4000)
            _log_timeout_tail(stderr, "stderr", 1000)
            raise
        if process.returncode != 0:
            stderr_msg = _tail(stderr, 4 * 1024) or "(no stderr output)"
            stdout_msg = _tail(stdout, 16 * 1024) or "(no stdout output)"
            logger.error("Claude Code stdout: %s", stdout_msg)
            logger.error("Claude Code stderr: %s", stderr_msg)
            raise RuntimeError(
                f"Claude Code exited with code {process.returncode}: stderr={stderr_msg}, stdout={stdout_msg}"
            )

        size = os.fstat(stdout.fileno()).st_size
        if size > _MAX_STDOUT_BYTES:
            # The retry classifier matches substrings like "429" even in byte counts.
            raise AgentOutputBudgetExceededError("Claude Code stdout exceeded the output budget")
        stdout.seek(0)
        if parse_fn is not None:
            return parse_fn(_lines(stdout, size))
        return stdout.read(size).decode()
