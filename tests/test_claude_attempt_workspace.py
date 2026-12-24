"""Offline adversarial regression tests for Claude's attempt-scoped outputs."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.common.utils.errors import AgentClassifiedError, AgentTimeoutError
from antomnievo.model.trajectory import Span, Trajectory
from antomnievo.model.tunable_artifact_schema import FileSchema, FolderSchema
from antomnievo.model.usage_stats import UsageStats
from antomnievo.proposer import claude_code_proposer as mod
from antomnievo.store.candidate_store import LocalCandidateStore


@pytest.fixture
def setup(tmp_path):
    store = LocalCandidateStore(str(tmp_path))
    parent = store.create_root()
    Path(parent.artifact_dir, "SKILL.md").write_text("original")
    Path(store.changelog_path(parent.candidate_id)).write_text('{"prior":true}\n')
    child = store.create_child(parent.candidate_id)
    assert child is not None
    proposer = mod.ClaudeCodeProposer(
        FolderSchema(name="artifact", description="fixture", files=[
            FileSchema(name="SKILL.md", description="instructions"),
        ]),
        store, Mock(), concurrency=2,
    )
    return store, parent, child, proposer


def healthy(tokens=2):
    return Trajectory(root_span_list=[
        Span(name="model", span_type="model", output="done"),
    ]), UsageStats(input_tokens=tokens)


def degenerate():
    return Trajectory(root_span_list=[
        Span(name="model", span_type="model", output="partial"),
        Span(name="model", span_type="model"),
        Span(name="model", span_type="model"),
    ]), UsageStats(input_tokens=1)


def dirty(cwd, value):
    staged = Path(cwd)
    (staged / "SKILL.md").write_text(value)
    (staged / f"{value}.txt").write_text(value)
    with (staged.parent / "data" / "changelog.jsonl").open("a") as stream:
        stream.write('{"' + value + '":true}\n')


def live_outputs(store, child):
    artifact = Path(child.artifact_dir)
    return ({p.name: p.read_text() for p in artifact.iterdir()},
            Path(store.changelog_path(child.candidate_id)).read_text())


def baseline(store, child):
    assert live_outputs(store, child) == (
        {"SKILL.md": "original"}, '{"prior":true}\n',
    )


def assert_clean(*paths):
    assert all(not p.exists() for p in paths)


async def mutate(store, parent, child, proposer):
    return await proposer._run_mutation_pipeline(
        parent.candidate_id, child.candidate_id,
        f"Edit {child.artifact_dir}/SKILL.md and append {store.changelog_path(child.candidate_id)}",
        "Propose",
    )


@pytest.mark.parametrize("second_writes", [False, True])
@pytest.mark.asyncio
async def test_mutation_retry_isolates_artifact_and_changelog(setup, monkeypatch, second_writes):
    store, parent, child, proposer = setup
    workspaces = []

    async def invoke(prompt, cwd, config, parse_fn):
        stage = Path(cwd).parent
        workspaces.append(stage)
        assert child.artifact_dir not in prompt
        assert child.data_dir not in prompt
        assert str(stage / "artifact" / "SKILL.md") in prompt
        assert str(stage / "data" / "changelog.jsonl") in prompt
        baseline(store, child)
        assert (Path(cwd) / "SKILL.md").read_text() == "original"
        assert (stage / "data" / "changelog.jsonl").read_text() == '{"prior":true}\n'
        if len(workspaces) == 1:
            dirty(cwd, "failed")
            return degenerate()
        assert_clean(workspaces[0])
        assert not (Path(cwd) / "failed.txt").exists()
        if second_writes:
            dirty(cwd, "accepted")
        else:
            # Even a successful changelog-only edit must not leak out.
            with (stage / "data" / "changelog.jsonl").open("a") as stream:
                stream.write('{"changelog_only":true}\n')
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = await mutate(store, parent, child, proposer)
    assert len(workspaces) == 2 and workspaces[0] != workspaces[1]
    assert result.stats.input_tokens == 3
    assert_clean(*workspaces)
    if second_writes:
        assert result.success
        assert live_outputs(store, child) == (
            {"SKILL.md": "accepted", "accepted.txt": "accepted"},
            '{"prior":true}\n{"accepted":true}\n',
        )
    else:
        assert not result.success
        assert "No tunable-artifact" in result.error_message
        baseline(store, child)


@pytest.mark.parametrize("mode", ["fatal", "timeout"])
@pytest.mark.asyncio
async def test_mutation_terminal_failure_discards_all_writes(setup, monkeypatch, mode):
    store, parent, child, proposer = setup
    workspaces = []

    async def invoke(prompt, cwd, config, parse_fn):
        workspaces.append(Path(cwd).parent)
        dirty(cwd, "failed")
        if mode == "timeout":
            raise AgentTimeoutError("timed out")
        return Trajectory(root_span_list=[], errors=["401 unauthorized"]), UsageStats(input_tokens=7)

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = await mutate(store, parent, child, proposer)
    assert not result.success
    assert len(workspaces) == 1
    baseline(store, child)
    assert_clean(*workspaces)


@pytest.mark.asyncio
async def test_mutation_cancellation_discards_all_writes(setup, monkeypatch):
    store, parent, child, proposer = setup
    entered = asyncio.Event()
    workspaces = []

    async def invoke(prompt, cwd, config, parse_fn):
        workspaces.append(Path(cwd).parent)
        dirty(cwd, "cancelled")
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    task = asyncio.create_task(mutate(store, parent, child, proposer))
    await asyncio.wait_for(entered.wait(), 2)
    baseline(store, child)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    baseline(store, child)
    assert_clean(*workspaces)
    assert not proposer._sem.locked()


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("second_writes", [False, True])
@pytest.mark.asyncio
async def test_analysis_retry_requires_fresh_result(setup, monkeypatch, existing, second_writes):
    store, parent, child, proposer = setup
    dest = Path(store.analysis_result_path(parent.candidate_id, "q"))
    if existing:
        dest.write_text("previous result")
    original = dest.read_text() if existing else None
    workspaces = []
    relative = dest.relative_to(parent.data_dir)

    async def invoke(prompt, cwd, config, parse_fn):
        stage = Path(cwd).parent
        workspaces.append(stage)
        out = Path(cwd) / relative
        assert str(out) in prompt and str(dest) not in prompt
        assert (dest.read_text() if dest.exists() else None) == original
        assert (out.read_text() if out.exists() else None) == original
        if len(workspaces) == 1:
            out.write_text("dirty failed output")
            return degenerate()
        assert_clean(workspaces[0])
        if second_writes:
            out.write_text("fresh successful output")
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    call = proposer._invoke_analysis_agent(f"Write {dest}", parent, str(dest))
    if second_writes:
        trajectory, stats = await call
        assert not trajectory.errors and stats.input_tokens == 3
        assert dest.read_text() == "fresh successful output"
    else:
        with pytest.raises(AgentClassifiedError, match="Analysis result file was not written") as exc:
            await call
        assert exc.value.usage_stats.input_tokens == 3
        assert (dest.read_text() if dest.exists() else None) == original
    assert len(workspaces) == 2 and workspaces[0] != workspaces[1]
    assert_clean(*workspaces)


@pytest.mark.asyncio
async def test_parallel_analysis_only_publishes_own_result(setup, monkeypatch):
    store, parent, child, proposer = setup
    dests = {q: Path(store.analysis_result_path(parent.candidate_id, q)) for q in ("a", "b")}
    both_entered = asyncio.Event()
    entered = {}

    async def invoke(prompt, cwd, config, parse_fn):
        q = "a" if prompt.startswith("a ") else "b"
        other = "b" if q == "a" else "a"
        entered[q] = Path(cwd).parent
        local = Path(cwd) / dests[q].relative_to(parent.data_dir)
        local.write_text(f"good {q}")
        # Rogue extra file is isolated; each analysis publishes its own result.
        (Path(cwd) / dests[other].relative_to(parent.data_dir)).write_text(f"wrong from {q}")
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), 2)
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    await asyncio.gather(*(
        proposer._invoke_analysis_agent(f"{q} write {dest}", parent, str(dest))
        for q, dest in dests.items()
    ))
    assert dests["a"].read_text() == "good a"
    assert dests["b"].read_text() == "good b"
    assert entered["a"] != entered["b"]
    assert_clean(*entered.values())


@pytest.mark.asyncio
async def test_live_path_bypass_is_detected_and_never_retried(setup, monkeypatch):
    store, parent, child, proposer = setup
    attempts = []

    async def invoke(prompt, cwd, config, parse_fn):
        attempts.append(Path(cwd).parent)
        # Deliberate bypass of the prompt's remapped paths; staging is not a
        # security sandbox, so detect the direct write rather than retrying.
        Path(child.artifact_dir, "SKILL.md").write_text("direct live write")
        dirty(cwd, "staged")
        return degenerate()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = await mutate(store, parent, child, proposer)
    assert not result.success
    assert "outside its staged attempt" in result.error_message
    assert len(attempts) == 1
    assert_clean(*attempts)
    assert not Path(child.artifact_dir, "staged.txt").exists()
    assert Path(store.changelog_path(child.candidate_id)).read_text() == '{"prior":true}\n'
