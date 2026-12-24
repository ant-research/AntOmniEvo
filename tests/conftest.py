"""Shared fixtures for offline CLI tests."""
from unittest.mock import AsyncMock

import pytest


@pytest.fixture(autouse=True)
def mock_preflight_for_existing_cli_stubs(request, monkeypatch):
    # These modules already replace the CLI subprocess, and test separate
    # contracts such as output spilling, lifecycle and command construction.
    # Dedicated hook-hardening tests exercise the real preflight logic.
    if request.module.__name__ in {
        "test_agent_lifecycle",
        "test_claude_output_spill",
        "test_claude_prompt_file",
        "test_claude_safety",
        "test_claude_retry",
        "test_claude_reflection",
        "test_proposer",
    }:
        from antomnievo.proposer.utils import claude_code_utils

        monkeypatch.setattr(claude_code_utils, "_verify_hook_preflight", AsyncMock())
