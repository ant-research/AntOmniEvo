"""Utilities for working with Pi Coding Agent: invocation and configuration.

Provides:
- PiCodingAgentConfig: configuration for invoking the Pi Coding Agent CLI
- invoke_pi_coding_agent: async subprocess invocation of the Pi Coding Agent CLI

The transient-failure retry policy (classify_agent_error / RETRYABLE /
log_retry_sleep) lives in ``antomnievo.common.utils.errors``.
"""

import asyncio
import contextlib
import logging
import os
import sys
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar

from antomnievo.common.utils.errors import AgentOutputBudgetExceededError
from antomnievo.common.utils.subprocess_utils import communicate_with_timeout

logger = logging.getLogger(__name__)

T = TypeVar("T")

_DEFAULT_CONFIG_DIR = str(Path(__file__).resolve().parent.parent / "config" / "pi")
_DEFAULT_EXTENSION_DIR = str(Path(__file__).resolve().parent.parent / "config" / "pi" / "extensions")

# Prompts larger than this are passed to the Pi CLI via a temp file (@file)
# instead of a command-line argument: Linux caps a single argv entry at
# MAX_ARG_STRLEN (~128KB), and mutation prompts embedding dozens of analyses
# can exceed it, making subprocess raise "OSError: [Errno 7] Argument list too
# long". 100_000 leaves a safety margin below the kernel limit.
_MAX_PROMPT_ARG_BYTES = 100_000

# Output budgets (bytes). A Pi run streams NDJSON to stdout; PIPE +
# communicate() holds the whole thing in memory, so a chatty or runaway
# session grows unboundedly. Both streams are instead spilled to temp files
# (mkstemp, like the @prompt file) that the subprocess writes directly —
# parent memory stays O(1) during the run. stdout over the hard cap below is
# a non-retryable failure; error paths only ever read the fixed-size tails
# (_STDOUT_TAIL_BYTES / _STDERR_TAIL_BYTES), never whole streams.
_MAX_STDOUT_BYTES = 64 * 1024 * 1024
_STDOUT_TAIL_BYTES = 16 * 1024
_STDERR_TAIL_BYTES = 4 * 1024

# Allowed values for the Pi CLI --thinking flag. None means "do not pass --thinking"
# (the model uses its provider/CLI default).
PiThinkingLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh"]
_VALID_THINKING_LEVELS: frozenset[str] = frozenset(
    ("off", "minimal", "low", "medium", "high", "xhigh")
)

# Provider identifiers passed to the Pi CLI ``--provider`` flag. They map to
# the keys of ``config/pi/models.json``'s ``providers`` object, which selects
# the gateway endpoint/adapter (anthropic-messages vs openai) used to reach the
# litellm backend.
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_OPENAI = "openai"
# ``Literal`` requires literal strings; the constants above are for code that
# references the values at runtime (defaults, comparisons), not the type form.
Provider = Literal["anthropic", "openai"]


@dataclass
class PiCodingAgentConfig:
    """Configuration for invoking the Pi Coding Agent CLI."""

    pi_path: str = "pi"
    model: str = "kimi-k2.5"
    provider: Provider = PROVIDER_ANTHROPIC
    max_turns: int = 150
    timeout: int = 3600
    api_key: str | None = None
    base_url: str | None = None
    thinking: PiThinkingLevel | None = None

    def __post_init__(self) -> None:
        if self.thinking is not None and self.thinking not in _VALID_THINKING_LEVELS:
            raise ValueError(
                f"Invalid thinking level: {self.thinking!r}. "
                f"Must be one of {sorted(_VALID_THINKING_LEVELS)} or None."
            )


def _open_spill(tag: str) -> tuple[int, Path]:
    """Create the temp file a Pi subprocess streams one channel into.

    mkstemp's O_EXCL name guarantees uniqueness across concurrent
    invocations; the 0600 default matches the @prompt file. Like that file,
    the caller unlinks it on every path — success, non-zero exit, timeout,
    cancellation.
    """
    fd, name = tempfile.mkstemp(prefix=f"pi_spill_{tag}_", suffix=".log")
    return fd, Path(name)


def _read_spill(fd: int, tail_bytes: int) -> bytes:
    """Read at most the last ``tail_bytes`` of a spill file."""
    size = os.fstat(fd).st_size
    os.lseek(fd, max(0, size - tail_bytes), os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _line_iter(fd: int) -> Iterable[str]:
    """Yield the spill fd's contents as decoded lines (caller has seeked)."""
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace", closefd=False) as fh:
        # closefd=False: the finally below owns the fd lifecycle; fdopen here
        # is only a decoding convenience.
        yield from fh


async def invoke_pi_coding_agent(
    prompt: str,
    cwd: str,
    config: PiCodingAgentConfig,
    parse_fn: "Callable[[Iterable[str]], T] | None" = None,
) -> "str | T":
    """Invoke Pi Coding Agent CLI as a subprocess and return raw JSON output.

    stdout/stderr are spilled to temp files the subprocess writes directly
    (parent memory stays flat regardless of output size), then read back
    bounded: the success path refuses stdout beyond ``_MAX_STDOUT_BYTES``,
    and error paths keep only the last few KB of each stream.

    Args:
        prompt: The prompt to send to Pi via -p flag.
        cwd: Working directory for the subprocess.
        config: Pi Coding Agent configuration (path, model, env vars, etc.).
        parse_fn: Optional consumer of the NDJSON as a lazy line iterable
            (e.g. ``parse_pi_json_output``). When given, it consumes the
            spill file event-by-event INSIDE this call — the complete output
            is never assembled as a string, so parse-time peak memory is one
            event, not one session — and its return value is returned here.

    Returns:
        Raw stdout from Pi (NDJSON in --mode json format), or whatever
        ``parse_fn`` produced when given.

    Raises:
        RuntimeError: If Pi exits with a non-zero return code.
        AgentTimeoutError: If Pi exceeds ``config.timeout``; the process and
            its children are killed before raising. Not retried by
            ``RETRYABLE`` — a hung session is not a transient gateway error.
    """
    cmd = [
        config.pi_path,
        "--print",
        "--mode", "json",
        "--provider", config.provider,
        "--model", config.model,
        "--no-extensions",
        "--no-skills",
        "--no-context-files",
        "--no-session",
        # Explicitly load extensions:
        # - Block proposer from accessing val set trajectories
        "-e", str(Path(_DEFAULT_EXTENSION_DIR) / "block-val-system-run.ts"),
        # - Enforce using append-changelog CLI instead of direct writes to changelog.jsonl
        "-e", str(Path(_DEFAULT_EXTENSION_DIR) / "enforce-changelog-cli.ts"),
    ]
    prompt_file: Path | None = None
    if len(prompt.encode("utf-8", errors="replace")) > _MAX_PROMPT_ARG_BYTES:
        # Use a unique, atomically-created file. PID + whole-second timestamp
        # collides for concurrent invocations in the same cwd (same process,
        # same second), so two calls overwrite and unlink each other's prompt:
        # one Pi process can read the other's prompt, or find the file gone.
        # mkstemp also creates the file with 0600 permissions instead of the
        # umask-dependent default of write_text().
        fd, prompt_name = tempfile.mkstemp(
            prefix=".pi_prompt_", suffix=".md", dir=cwd,
        )
        prompt_file = Path(prompt_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prompt)
        logger.warning(
            "pi prompt too long for argv (%d bytes) -> passing via @file %s",
            len(prompt), prompt_file.name,
        )
        # @file is Pi CLI syntax: the file's contents are injected as the
        # initial message (--print is already part of cmd above).
        cmd += ["-p", f"@{prompt_file}"]
    else:
        cmd += ["-p", prompt]
    if config.thinking:
        cmd.extend(["--thinking", config.thinking])

    env = os.environ.copy()
    venv_bin = os.path.dirname(sys.executable)
    if venv_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = venv_bin + os.pathsep + env.get("PATH", "")
    env.pop("CLAUDECODE", None)
    env.pop("PI_CODING_AGENT_NESTED", None)
    env["PI_OFFLINE"] = "1"
    env["PI_CODING_AGENT_DIR"] = _DEFAULT_CONFIG_DIR
    if config.api_key:
        cmd.extend(["--api-key", config.api_key])
    stdout_fd, stdout_file = _open_spill("stdout")
    stderr_fd, stderr_file = _open_spill("stderr")
    try:
        # PIPE + communicate() holds the whole stream in memory; passing fds
        # hands the buffering to the filesystem, so a chatty or runaway Pi
        # cannot grow parent memory at all during the run.
        process = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdout=stdout_fd,
            stderr=stderr_fd,
            env=env,
        )
        await communicate_with_timeout(process, config.timeout, "Pi Coding Agent")
        if process.returncode != 0:
            stderr_msg = _read_spill(stderr_fd, _STDERR_TAIL_BYTES).decode(errors="replace") \
                or "(no stderr output)"
            stdout_msg = _read_spill(stdout_fd, _STDOUT_TAIL_BYTES).decode(errors="replace") \
                or "(no stdout output)"
            logger.error(f"Pi Coding Agent stdout: {stdout_msg}")
            logger.error(f"Pi Coding Agent stderr: {stderr_msg}")
            raise RuntimeError(
                f"Pi Coding Agent exited with code {process.returncode}: "
                f"stderr={stderr_msg}, stdout={stdout_msg}"
            )
        stdout_size = os.fstat(stdout_fd).st_size
        if stdout_size > _MAX_STDOUT_BYTES:
            raise AgentOutputBudgetExceededError(
                f"Pi Coding Agent emitted {stdout_size} bytes of NDJSON, "
                f"over the {_MAX_STDOUT_BYTES} byte limit; not retried "
                "(runaway output is not transient)"
            )
        if parse_fn is not None:
            # Stream the spill file line-by-line straight into the consumer:
            # peak memory is one NDJSON event, never the whole session. The
            # file (and fd) must still be alive here, hence in-scope parsing
            # controlled from this function rather than the caller.
            os.lseek(stdout_fd, 0, os.SEEK_SET)
            return parse_fn(_line_iter(stdout_fd))
        return _read_spill(stdout_fd, _MAX_STDOUT_BYTES).decode(errors="replace")
    finally:
        # Clean up on every path: success, non-zero exit, timeout, budget
        # violation and cancellation — same contract as the @prompt file.
        # Writes went to a dup of the same file description, so the position
        # and contents are shared with the child; only the names need care.
        cleanup_files = [stdout_file, stderr_file]
        if prompt_file is not None:
            cleanup_files.append(prompt_file)
        for fd in (stdout_fd, stderr_fd):
            with contextlib.suppress(OSError):
                os.close(fd)
        for path in cleanup_files:
            try:
                path.unlink()
            except OSError:
                logger.warning("failed to clean up pi temp file: %s", path)
