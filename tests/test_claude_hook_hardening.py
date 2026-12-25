"""Offline tests for fail-closed Claude hook setup and CLI compatibility."""

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.proposer.utils import claude_code_utils as claude


@pytest.fixture
def settings(tmp_path, monkeypatch):
    config_dir = tmp_path / "claude-config"
    home = tmp_path / "home"
    cwd = tmp_path / "project" / "child"
    managed = tmp_path / "managed"
    for directory in (cwd, managed, home, config_dir):
        directory.mkdir(parents=True)
    env = {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(config_dir)}
    monkeypatch.setattr(claude, "_managed_settings_dir", lambda env: managed)
    (cwd.parent / ".git").mkdir()
    return cwd, env, config_dir, managed


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def test_inline_settings_leave_global_hooks_preference_alone():
    conf = json.loads(claude._hook_settings())
    assert "disableAllHooks" not in conf
    assert conf["hooks"]["PreToolUse"][0]["hooks"][0]["onFailure"] == "block"


@pytest.mark.parametrize("scope", ["user", "project", "local", "root_local", "managed", "drop_in"])
def test_detect_conflicts(settings, scope):
    cwd, env, config_dir, managed = settings
    paths = {
        "user": config_dir / "settings.json",
        "project": cwd / ".claude/settings.json",
        "local": cwd / ".claude/settings.local.json",
        "root_local": cwd.parent / ".claude/settings.local.json",
        "managed": managed / "managed-settings.json",
        "drop_in": managed / "managed-settings.d/20-hooks.json",
    }
    write_json(paths[scope], {
        "allowManagedHooksOnly" if scope in {"managed", "drop_in"} else "disableAllHooks": True,
    })
    with pytest.raises(claude.ClaudeHookConfigurationError, match="required safety hook"):
        claude._verify_settings_allow_hook(str(cwd), env)


@pytest.mark.parametrize("scope", ["managed", "drop_in"])
@pytest.mark.parametrize("value", [True, ["hooks"], ["agents", "hooks"], "hooks", 1, {}])
def test_plugin_only_hook_restriction_is_conflict(settings, scope, value):
    cwd, env, _, managed = settings
    path = (
        managed / "managed-settings.json"
        if scope == "managed"
        else managed / "managed-settings.d/20-plugins.json"
    )
    policy = {"strictPluginOnlyCustomization": value}
    write_json(path, policy)
    with pytest.raises(claude.ClaudeHookConfigurationError, match="strictPluginOnlyCustomization"):
        claude._verify_settings_allow_hook(str(cwd), env)
    assert json.loads(path.read_text()) == policy


@pytest.mark.parametrize("value", [False, None, [], ["agents"], ["skills", "agents", "mcp"]])
def test_plugin_only_policy_without_hook_restriction_is_compatible(settings, value):
    cwd, env, _, managed = settings
    write_json(managed / "managed-settings.json", {"strictPluginOnlyCustomization": value})
    claude._verify_settings_allow_hook(str(cwd), env)


@pytest.mark.asyncio
async def test_plugin_only_hook_restriction_prevents_launch(settings, monkeypatch):
    cwd, _, config_dir, managed = settings
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    write_json(managed / "managed-settings.json", {"strictPluginOnlyCustomization": ["hooks"]})
    launch = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(claude.ClaudeHookConfigurationError, match="strictPluginOnlyCustomization"):
        await claude.invoke_claude_code("p", str(cwd), claude.ClaudeCodeConfig())
    launch.assert_not_called()


def test_default_user_settings_and_preference_not_overridden(settings):
    cwd, env, _, _ = settings
    env.pop("CLAUDE_CONFIG_DIR")
    write_json(Path(env["HOME"]) / ".claude/settings.json", {"disableAllHooks": True})
    write_json(cwd / ".claude/settings.json", {"disableAllHooks": False})
    with pytest.raises(claude.ClaudeHookConfigurationError, match="disableAllHooks"):
        claude._verify_settings_allow_hook(str(cwd), env)


def test_safe_mode_is_conflict(settings):
    cwd, env, _, _ = settings
    env["CLAUDE_CODE_SAFE_MODE"] = "1"
    with pytest.raises(claude.ClaudeHookConfigurationError, match="safe mode"):
        claude._verify_settings_allow_hook(str(cwd), env)


def test_malformed_settings_fail_without_leaking_content(settings):
    cwd, env, config_dir, _ = settings
    (config_dir / "settings.json").write_text('{"token":"not-a-real-token"')
    with pytest.raises(claude.ClaudeHookConfigurationError, match="Cannot verify") as error:
        claude._verify_settings_allow_hook(str(cwd), env)
    assert "not-a-real-token" not in str(error.value)


def test_compatible_settings_preserve_hooks(settings):
    cwd, env, config_dir, _ = settings
    user_settings = {"disableAllHooks": False, "hooks": {"SessionStart": []}}
    write_json(config_dir / "settings.json", user_settings)
    claude._verify_settings_allow_hook(str(cwd), env)
    assert json.loads((config_dir / "settings.json").read_text()) == user_settings


@pytest.mark.asyncio
@pytest.mark.parametrize(("reported", "exit_code", "passes"), [
    (b"2.1.294 (Claude Code)\n", 0, False),
    (b"2.1.295 (Claude Code)\n", 0, True),
    (b"2.10.0\n", 0, True),
    (b"2.1.295-beta\n", 0, False),
    (b"not a version", 0, False),
    (b"2.1.295 (Claude Code)", 1, False),
])
async def test_required_version(settings, monkeypatch, reported, exit_code, passes):
    cwd, env, _, _ = settings
    process = Mock(returncode=exit_code, communicate=AsyncMock(return_value=(reported, b"")))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    if passes:
        await claude._verify_hook_preflight(claude.ClaudeCodeConfig(), str(cwd), env)
    else:
        with pytest.raises(claude.ClaudeHookConfigurationError, match=r"2\.1\.295"):
            await claude._verify_hook_preflight(claude.ClaudeCodeConfig(), str(cwd), env)
    assert spawn.call_args.args == ("claude", "--version")


@pytest.mark.asyncio
async def test_preflight_conflict_prevents_cli_launch(settings, monkeypatch):
    cwd, _env, config_dir, _ = settings
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    write_json(config_dir / "settings.json", {"disableAllHooks": True})
    launch = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(claude.ClaudeHookConfigurationError):
        await claude.invoke_claude_code("p", str(cwd), claude.ClaudeCodeConfig())
    launch.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_version_prevents_main_launch(settings, monkeypatch):
    cwd, _, config_dir, _ = settings
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    launch = AsyncMock(return_value=Mock(
        returncode=0, communicate=AsyncMock(return_value=(b"2.1.294 (Claude Code)", b"")),
    ))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(claude.ClaudeHookConfigurationError):
        await claude.invoke_claude_code("p", str(cwd), claude.ClaudeCodeConfig())
    launch.assert_awaited_once()
    assert launch.call_args.args == ("claude", "--version")


@pytest.mark.asyncio
async def test_current_version_launches_with_fail_closed_hook(settings, monkeypatch):
    cwd, _, config_dir, _ = settings
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    seen = []

    async def launch(*cmd, **kwargs):
        seen.append(cmd)
        if cmd[-1] == "--version":
            output = b"2.1.295 (Claude Code)"
        else:
            conf = json.loads(cmd[cmd.index("--settings") + 1])
            assert "disableAllHooks" not in conf
            assert conf["hooks"]["PreToolUse"][0]["hooks"][0]["onFailure"] == "block"
            os.write(kwargs["stdout"], b"ok")
            output = None
        return Mock(returncode=0, communicate=AsyncMock(return_value=(output, None)))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    assert await claude.invoke_claude_code("p", str(cwd), claude.ClaudeCodeConfig()) == "ok"
    assert len(seen) == 2


def test_worktree_main_checkout_local_conflict(settings):
    cwd, env, _, _ = settings
    marker = cwd.parent / ".git"
    marker.rmdir()
    main = cwd.parent.parent / "main"
    git_dir = main / ".git" / "worktrees" / "child"
    git_dir.mkdir(parents=True)
    marker.write_text(f"gitdir: {git_dir}\n")
    (git_dir / "commondir").write_text("../..\n")
    write_json(main / ".claude" / "settings.local.json", {"disableAllHooks": True})
    with pytest.raises(claude.ClaudeHookConfigurationError, match="disableAllHooks"):
        claude._verify_settings_allow_hook(str(cwd), env)


@pytest.mark.asyncio
@pytest.mark.slow
async def test_hook_runtime_exception_fails_closed_in_fake_cli(settings, monkeypatch, tmp_path):
    """Exercise a real failing hook process and the documented CLI policy.

    The fake dispatcher implements Claude's onFailure contract; this is not
    a live SDK/provider call.
    """
    import subprocess

    cwd, _, config_dir, _ = settings
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    crash = tmp_path / "crashing_hook.py"
    crash.write_text('raise RuntimeError("intentional offline hook failure")')
    forbidden = tmp_path / "tool-executed"

    async def launch(*cmd, **kwargs):
        if cmd[-1] == "--version":
            return Mock(returncode=0, communicate=AsyncMock(
                return_value=(b"2.1.295 (Claude Code)", b"")
            ))
        conf = json.loads(cmd[cmd.index("--settings") + 1])
        cfg = conf["hooks"]["PreToolUse"][0]["hooks"][0]
        proc = subprocess.run(
            [cfg["command"], "-I", str(crash)], capture_output=True, check=False,
        )
        assert proc.returncode == 1
        # Claude documents that an exit other than 0 or 2 blocks only if the
        # registered command hook uses onFailure:block.
        if proc.returncode not in {0, 2} and cfg.get("onFailure") != "block":
            forbidden.write_text("unexpected")
        os.write(kwargs["stdout"], b"blocked")
        return Mock(returncode=0, communicate=AsyncMock(return_value=(None, None)))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    assert await claude.invoke_claude_code("p", str(cwd), claude.ClaudeCodeConfig()) == "blocked"
    assert not forbidden.exists()
