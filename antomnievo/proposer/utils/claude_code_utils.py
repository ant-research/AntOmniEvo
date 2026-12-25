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
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TypeVar, overload

from antomnievo.common.utils.errors import (
    AgentClassifiedError,
    AgentOutputBudgetExceededError,
    AgentTimeoutError,
    classify_claude_error_text,
)
from antomnievo.common.utils.subprocess_utils import communicate_with_timeout
from antomnievo.common.utils.trajectory_parser import parse_stream_json

logger = logging.getLogger(__name__)

T = TypeVar("T")
_MAX_STDOUT_BYTES = 64 * 1024 * 1024
_MAX_PROMPT_ARG_BYTES = 100_000
_RESULT_TAIL_BYTES = 1024 * 1024
_MIN_HOOK_VERSION = (2, 1, 295)
_HOOK_VERSION_TIMEOUT = 10


class ClaudeHookConfigurationError(ValueError):
    """Claude cannot be launched with the required safety hook."""


def _hook_settings() -> str:
    # CLI settings merge hooks with user/project hooks. Do not override the
    # user's global disableAllHooks preference to activate every other hook.
    try:
        script = Path(__file__).with_name("claude_safety_hook.py").resolve(strict=True)
    except OSError as exc:
        raise ClaudeHookConfigurationError("Required Claude safety hook is missing; reinstall the package.") from exc
    # Exec-form command hooks avoid shell quoting and expansion across platforms.
    return json.dumps({
        "hooks": {"PreToolUse": [{"hooks": [{
            "type": "command", "command": sys.executable, "args": ["-I", str(script)],
            "onFailure": "block",
        }]}]},
    })


def _managed_settings_dir(env: dict[str, str]) -> Path:
    # https://code.claude.com/docs/en/managed-settings
    if sys.platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode")
    if sys.platform == "win32":
        return Path(env.get("ProgramFiles", r"C:\Program Files")) / "ClaudeCode"
    return Path("/etc/claude-code")


def _candidate_settings(cwd: str, env: dict[str, str]) -> Iterable[Path]:
    """Yield file-based settings that could disable our required hook.

    Claude reads project settings in the starting directory and local
    settings there or at the git root. A worktree's .git file counts too.
    Conservatively reject an explicit disable at any examined scope, even
    if a higher-precedence local value would otherwise re-enable hooks.
    """
    working = Path(cwd).resolve()
    configured_home = env.get("HOME") or env.get("USERPROFILE")
    home = Path(configured_home) if configured_home else Path.home()
    user_config = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    if not user_config.is_absolute():
        user_config = working / user_config
    yield user_config / "settings.json"
    yield working / ".claude" / "settings.json"
    yield working / ".claude" / "settings.local.json"
    for parent in (working, *working.parents):
        marker = parent / ".git"
        if not marker.exists():
            continue
        yield parent / ".claude" / "settings.local.json"
        # Claude also loads local settings from a linked worktree's main
        # checkout. Git stores that location in the worktree's commondir.
        if marker.is_file():
            with marker.open(encoding="utf-8") as handle:
                entry = handle.read(4096).strip()
            if not entry.startswith("gitdir: "):
                raise ClaudeHookConfigurationError("Cannot verify Claude hook settings for this Git worktree.")
            git_dir = (parent / entry.removeprefix("gitdir: ")).resolve()
            common_file = git_dir / "commondir"
            if common_file.is_file():
                with common_file.open(encoding="utf-8") as handle:
                    common = (git_dir / handle.read(4096).strip()).resolve()
                if common.name == ".git":
                    yield common.parent / ".claude" / "settings.local.json"
                else:
                    raise ClaudeHookConfigurationError(
                        "Cannot verify Claude hook settings for this Git worktree's main checkout."
                    )
        break
    managed = _managed_settings_dir(env)
    yield managed / "managed-settings.json"
    drop_ins = managed / "managed-settings.d"
    try:
        for path in sorted(drop_ins.iterdir()):
            if not path.name.startswith(".") and path.suffix == ".json":
                yield path
    except FileNotFoundError:
        pass


def _verify_settings_allow_hook(cwd: str, env: dict[str, str]) -> None:
    # Settings inspection is limited to documented JSON settings files. We
    # never read credentials or log file contents. Remote/MDM managed policy
    # is not discoverable here; the operator must confirm it permits our hook.
    if env.get("CLAUDE_CODE_SAFE_MODE") == "1":
        raise ClaudeHookConfigurationError(
            "Claude safe mode may suppress the required safety hook; use a configuration that permits it."
        )
    try:
        for path in _candidate_settings(cwd, env):
            try:
                with path.open(encoding="utf-8") as handle:
                    settings = json.load(handle)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, UnicodeError) as exc:
                raise ClaudeHookConfigurationError(
                    f"Cannot verify Claude hook settings in {path.name}; correct or repair the settings file."
                ) from exc
            if not isinstance(settings, dict):
                raise ClaudeHookConfigurationError(
                    f"Cannot verify Claude hook settings in {path.name}; expected a JSON object."
                )
            for key in ("disableAllHooks", "allowManagedHooksOnly"):
                if key in settings and settings[key] is not False:
                    raise ClaudeHookConfigurationError(
                        f"Claude {key} conflicts with the required safety hook in {path.name}; "
                        "use a configuration that permits this hook."
                    )
            # Managed plugin-only policy can suppress settings-defined hooks.
            # A non-boolean/non-array value (apart from null, which removes
            # the setting) is treated as true by supported Claude versions. Reject known and malformed conflicts without
            # attempting to change administrator policy.
            # https://code.claude.com/docs/en/managed-settings
            if "strictPluginOnlyCustomization" in settings:
                restriction = settings["strictPluginOnlyCustomization"]
                if restriction is not False and restriction is not None and (
                    not isinstance(restriction, list) or "hooks" in restriction
                ):
                    raise ClaudeHookConfigurationError(
                        f"Claude strictPluginOnlyCustomization conflicts with the required safety hook "
                        f"in {path.name}; use a configuration that permits this hook."
                    )
    except OSError as exc:
        raise ClaudeHookConfigurationError("Cannot verify Claude managed hook settings.") from exc


async def _verify_hook_preflight(config: "ClaudeCodeConfig", cwd: str, env: dict[str, str]) -> None:
    """Reject known conflicts and CLIs without fail-closed hook support.

    --version is local only. Claude Code 2.1.295 introduced command hooks'
    onFailure:block; earlier or unrecognized versions are not safe to run
    here. See https://code.claude.com/docs/en/hooks#block-the-action-when-a-hook-fails
    """
    _verify_settings_allow_hook(cwd, env)
    try:
        process = await asyncio.create_subprocess_exec(
            config.claude_code_path, "--version", cwd=cwd, env=env,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await communicate_with_timeout(process, _HOOK_VERSION_TIMEOUT, "Claude Code version check")
    except (OSError, AgentTimeoutError) as exc:
        raise ClaudeHookConfigurationError("Cannot verify Claude CLI version; install Claude Code 2.1.295 or newer.") from exc
    version = re.fullmatch(rb"([0-9]+)\.([0-9]+)\.([0-9]+)(?: +\(Claude Code\))?", (stdout or b"").strip())
    if process.returncode != 0 or version is None or tuple(map(int, version.groups())) < _MIN_HOOK_VERSION:
        raise ClaudeHookConfigurationError(
            "Claude Code 2.1.295 or newer is required for fail-closed safety hooks; update the CLI."
        )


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


def _failure_result(stdout: BinaryIO):
    """Best-effort parse of bounded partial output without masking exit/timeout."""
    try:
        size = os.fstat(stdout.fileno()).st_size
        if size > _MAX_STDOUT_BYTES:
            # Bound total diagnostic work even for runaway output. Keep early
            # assistant usage and terminal totals; parse each complete event once.
            window = _RESULT_TAIL_BYTES
            stdout.seek(0)
            if size <= 2 * window:
                return parse_stream_json(_lines(stdout, size))
            head = stdout.read(window).rpartition(b"\n")[0]
            stdout.seek(size - window - 1)
            tail = stdout.read(window + 1).partition(b"\n")[2]
            trajectory, stats = parse_stream_json((head + b"\n" + tail).decode(errors="replace"))
            trajectory.metadata["claude_output_truncated"] = True
            return trajectory, stats
        stdout.seek(0)
        return parse_stream_json(_lines(stdout, size))
    except Exception:
        logger.debug("Could not parse Claude Code failure result", exc_info=True)
        return None, None


def _plain_diagnostics(stream: BinaryIO, limit: int) -> str:
    """Legacy plain-text diagnostics only; omit JSON and a clipped first line."""
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - limit))
    raw = stream.read(limit)
    if size > limit:
        raw = raw.partition(b"\n")[2]
    lines = []
    for line in raw.decode(errors="replace").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("{", "[")):
            continue
        try:
            json.loads(stripped)
        except json.JSONDecodeError:
            lines.append(stripped)
        else:
            # Keep a standalone plain numeric HTTP status from legacy CLIs.
            if stripped in {"401", "403", "429", "500", "502", "503", "504", "529"}:
                lines.append(stripped)
    return "\n".join(lines)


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
        AgentOutputBudgetExceededError: The CLI exceeded the stdout budget (even on a nonzero exit).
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

    await _verify_hook_preflight(config, cwd, env)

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
        except AgentTimeoutError as exc:
            # communicate() cannot collect redirected streams after killing the child.
            _log_timeout_tail(stdout, "stdout", 4000)
            _log_timeout_tail(stderr, "stderr", 1000)
            trajectory, stats = _failure_result(stdout)
            exc.trajectory = trajectory
            exc.usage_stats = stats
            raise
        # Resource exhaustion takes precedence over a retryable exit diagnostic.
        size = os.fstat(stdout.fileno()).st_size
        if size > _MAX_STDOUT_BYTES:
            exc = AgentOutputBudgetExceededError("Claude Code stdout exceeded the output budget")
            exc.trajectory, exc.usage_stats = _failure_result(stdout)
            raise exc
        if process.returncode != 0:
            stderr_msg = _tail(stderr, 4 * 1024) or "(no stderr output)"
            stdout_msg = _tail(stdout, 16 * 1024) or "(no stdout output)"
            logger.error("Claude Code stdout: %s", stdout_msg)
            logger.error("Claude Code stderr: %s", stderr_msg)
            trajectory, stats = _failure_result(stdout)
            classifications = trajectory.metadata.get("claude_error_classifications", []) if trajectory else []
            if classifications:
                # Fatal and unknown results cannot be masked by a concurrent transient error.
                classification = ("fatal" if "fatal" in classifications else
                                  "retryable" if all(c == "retryable" for c in classifications) else "unknown")
            else:
                # JSON event bodies (including result usage, timestamps and tool output)
                # are diagnostics, not authority for a retry. Only plain legacy text
                # is eligible for fallback classification.
                classification = classify_claude_error_text(
                    _plain_diagnostics(stderr, 4 * 1024) + "\n" + _plain_diagnostics(stdout, 16 * 1024)
                )
            details = f" stderr={stderr_msg}, stdout={stdout_msg}"
            if trajectory and trajectory.errors:
                details = " " + "; ".join(trajectory.errors) + details
            raise AgentClassifiedError(
                f"Claude Code exited with code {process.returncode}:{details}",
                classification, trajectory=trajectory, usage_stats=stats,
            )

        stdout.seek(0)
        if parse_fn is not None:
            return parse_fn(_lines(stdout, size))
        return stdout.read(size).decode()
