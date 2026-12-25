"""Exercise the actual command-hook protocol locally, without Claude."""
import asyncio
import json
import os
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.proposer.utils import claude_code_utils as claude

pytestmark = pytest.mark.slow


def hook(tool, **inputs):
    settings = json.loads(claude._hook_settings())
    assert "disableAllHooks" not in settings
    hook_config = settings["hooks"]["PreToolUse"][0]["hooks"][0]
    return subprocess.run(
        [hook_config["command"], *hook_config["args"]],
        input=json.dumps({
            "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": inputs,
        }),
        text=True, capture_output=True, check=False,
    )


@pytest.mark.parametrize(("tool", "inputs"), [
    ("Read", {"file_path": "/data/val_system_run/x.json"}),
    ("Grep", {"path": "data/val_system_run", "pattern": "x"}),
    ("Glob", {"pattern": "data/*_system_run/*"}),
    ("Bash", {"command": "cat data/v*/trace.json"}),
    ("mcp__example__tool", {"nested": {"path": "val_system_run/x"}}),
    ("Write", {"file_path": "data/changelog.jsonl", "content": "{}"}),
    ("Edit", {"file_path": "data/changelog.jsonl", "old_string": "x", "new_string": "y"}),
    ("Bash", {"command": "echo '{}' >> data/changelog.jsonl"}),
    ("Bash", {"command": "python -c \"open('changelog.jsonl','w')\""}),
    ("Bash", {"command": "cat changelog.jsonl | tee changelog.jsonl"}),
    ("Bash", {"command": "append-changelog a b changelog.jsonl; echo x >> changelog.jsonl"}),
    ("Bash", {"command": "append-changelog a b changelog.jsonl --body - << EOF\n$(touch file)\nEOF"}),
    ("Bash", {}),
    ("Edit", {}),
])
def test_denies(tool, inputs):
    result = hook(tool, **inputs)
    assert result.returncode == 2
    assert result.stderr


@pytest.mark.parametrize(("tool", "inputs"), [
    ("Read", {"file_path": "data/system_run/x.json"}),
    ("Read", {"file_path": "data/changelog.jsonl"}),
    ("Write", {"file_path": "artifact/main.py", "content": "hello"}),
    ("Write", {"file_path": "artifact/README.md", "content": "Use append-changelog for changelog.jsonl"}),
    ("Edit", {"file_path": "artifact/main.py", "old_string": "x", "new_string": "changelog.jsonl"}),
    ("Bash", {"command": "cat data/changelog.jsonl"}),
    ("Bash", {"command": "validate-analysis analysis.json"}),
    ("Bash", {"command": "append-changelog a b changelog.jsonl --type fix --subject 'test' --body 'ok'"}),
    ("Bash", {"command": "append-changelog a b changelog.jsonl --type fix --subject 'test' --body - << 'EOF'\nDetails\nEOF"}),
])
def test_allows(tool, inputs):
    assert hook(tool, **inputs).returncode == 0


def test_malformed_json_blocks():
    hook_config = json.loads(claude._hook_settings())["hooks"]["PreToolUse"][0]["hooks"][0]
    result = subprocess.run([hook_config["command"], *hook_config["args"]], input="{", text=True, capture_output=True)
    assert result.returncode == 2


def test_cli_registers_and_executes_hook(monkeypatch, tmp_path):
    async def spawn(*cmd, stdout, **kwargs):
        assert "--dangerously-skip-permissions" in cmd
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        hooks = settings["hooks"]["PreToolUse"]
        assert "matcher" not in hooks[0]  # all tool types
        hook_config = hooks[0]["hooks"][0]
        denied = subprocess.run(
            [hook_config["command"], *hook_config["args"]],
            input=json.dumps({
                "hook_event_name": "PreToolUse", "tool_name": "Read",
                "tool_input": {"file_path": "val_system_run/example.json"},
            }),
            text=True, capture_output=True, check=False,
        )
        assert denied.returncode == 2
        os.write(stdout, b"ok")
        return Mock(returncode=0, communicate=AsyncMock(return_value=(None, None)))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert asyncio.run(claude.invoke_claude_code("p", str(tmp_path), claude.ClaudeCodeConfig())) == "ok"
