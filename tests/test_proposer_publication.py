"""Exercise retry and publication boundaries through the real candidate store."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.model.candidate_data import RunAnalysis
from antomnievo.model.trajectory import Span, Trajectory
from antomnievo.model.usage_stats import UsageStats
from antomnievo.proposer import claude_code_proposer as claude
from antomnievo.proposer import pi_coding_agent_proposer as pi
from antomnievo.proposer.utils import claude_attempt_workspace as workspace
from antomnievo.store.candidate_store import LocalCandidateStore


@pytest.fixture
def candidates(tmp_path):
    store = LocalCandidateStore(str(tmp_path))
    parent = store.create_root()
    Path(parent.artifact_dir, "rule").write_text("original")
    return store, parent, store.create_child(parent.candidate_id)


def done():
    return Trajectory(root_span_list=[Span(name="model", span_type="model", output="done")]), UsageStats(input_tokens=7)


async def mutate(proposer, parent, child):
    return await proposer._run_mutation_pipeline(parent.candidate_id, child.candidate_id, "edit", "Propose")


@pytest.mark.asyncio
@pytest.mark.parametrize("raised", [True, False])
async def test_pi_http_500_does_not_retry_partial_edit(candidates, monkeypatch, raised):
    store, parent, child = candidates
    proposer = pi.PiCodingAgentProposer(Mock(), store, Mock())
    calls = []

    async def attempt(prompt, cwd, config, parse_fn):
        calls.append(cwd)
        if len(calls) > 1:
            return done()
        Path(cwd, "rule").write_text("unfinished")
        if raised:
            raise RuntimeError("Pi exited with code 1: stderr=HTTP 500")
        return Trajectory(errors=["HTTP 500"]), UsageStats(input_tokens=3)

    monkeypatch.setattr(pi, "invoke_pi_coding_agent", attempt)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = await mutate(proposer, parent, child)
    assert not result.success
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_external_edit_during_backoff_cannot_be_claimed(candidates, monkeypatch):
    store, parent, child = candidates
    proposer = claude.ClaudeCodeProposer(Mock(), store, Mock())
    target = Path(child.artifact_dir, "rule")
    transient = Trajectory(errors=["HTTP 429"]), UsageStats(input_tokens=2)
    cli = AsyncMock(side_effect=[transient, done()])
    monkeypatch.setattr(claude, "invoke_claude_code", cli)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=lambda _: target.write_text("external")))
    result = await mutate(proposer, parent, child)
    assert not result.success
    cli.assert_awaited_once()
    assert target.read_text() == "external"
    assert result.stats.input_tokens == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["artifact", "changelog"])
async def test_external_change_after_diff_check_prevents_publication(candidates, monkeypatch, record_change, target):
    store, parent, child = candidates
    proposer = claude.ClaudeCodeProposer(Mock(), store, Mock())
    artifact = Path(child.artifact_dir, "rule")
    changelog = Path(store.changelog_path(child.candidate_id))
    validate = workspace._validate_changes

    def race(*args):
        validate(*args)
        (artifact if target == "artifact" else changelog).write_text("external")

    async def edit(prompt, cwd, config, parse_fn):
        Path(cwd, "rule").write_text("mine")
        record_change(parent.artifact_dir, cwd)
        return done()

    monkeypatch.setattr(workspace, "_validate_changes", race)
    monkeypatch.setattr(claude, "invoke_claude_code", edit)
    result = await mutate(proposer, parent, child)
    assert not result.success and result.stats.input_tokens == 7
    assert artifact.read_text() == ("external" if target == "artifact" else "original")
    assert (changelog.read_text() if changelog.exists() else None) == ("external" if target == "changelog" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["analysis", "run"])
async def test_analysis_rechecks_sources_and_destination_before_replace(candidates, monkeypatch, target):
    store, parent, _child = candidates
    proposer = claude.ClaudeCodeProposer(Mock(), store, Mock())
    dest = Path(store.analysis_result_path(parent.candidate_id, "q"))
    run = Path(store.run_file_path(parent.candidate_id, "q", "run_1.json"))
    run.parent.mkdir(parents=True)
    run.write_text("original")
    validate = workspace.validate_analysis_file

    def race(*args, **kwargs):
        errors = validate(*args, **kwargs)
        (dest if target == "analysis" else run).write_text("external")
        return errors

    async def analyze(prompt, cwd, config, parse_fn):
        staged = Path(cwd) / dest.relative_to(parent.data_dir)
        staged.write_text(RunAnalysis(data_id="q").model_dump_json())
        return done()

    monkeypatch.setattr(workspace, "validate_analysis_file", race)
    monkeypatch.setattr(claude, "invoke_claude_code", analyze)
    with pytest.raises(RuntimeError, match="changed") as exc:
        await proposer._analyze_single_data_id(parent, "q", [run.name], lambda *_: "test", "Analysis")
    assert exc.value.usage_stats.input_tokens == 7
    assert (dest.read_text() if dest.exists() else None) == ("external" if target == "analysis" else None)


def test_publishers_share_one_lock_and_release_it_on_failure(candidates):
    store, _parent, child = candidates
    files = [store.changelog_path(child.candidate_id)]
    owner = workspace.PublicationGuard(child.artifact_dir, files)
    contender = workspace.PublicationGuard(child.artifact_dir, files)

    with pytest.raises(OSError, match="publish failed"), owner.commit():
        with pytest.raises(ValueError, match="already held"), contender.commit():
            pytest.fail("second publisher entered the critical section")
        raise OSError("publish failed")

    with contender.commit():
        Path(child.artifact_dir, "rule").write_text("committed")
    with pytest.raises(ValueError, match="changed"), owner.commit():
        pytest.fail("stale publisher overwrote the winner")


@pytest.mark.asyncio
async def test_conflict_during_log_replace_rolls_back_and_releases_lock(candidates, monkeypatch, record_change):
    store, parent, child = candidates
    proposer = claude.ClaudeCodeProposer(Mock(), store, Mock())
    changelog = Path(store.changelog_path(child.candidate_id))
    replace = workspace.os.replace

    def fail_changelog(src, dst):
        if dst == changelog:
            raise OSError("log unavailable")
        return replace(src, dst)

    async def edit(prompt, cwd, config, parse_fn):
        Path(cwd, "rule").write_text("mine")
        record_change(parent.artifact_dir, cwd)
        return done()

    monkeypatch.setattr(claude, "invoke_claude_code", edit)
    with monkeypatch.context() as m:
        m.setattr(workspace.os, "replace", fail_changelog)
        failed = await mutate(proposer, parent, child)
    assert not failed.success and "log unavailable" in failed.error_message
    assert Path(child.artifact_dir, "rule").read_text() == "original"
    assert not changelog.exists()
    assert (await mutate(proposer, parent, child)).success
