"""Offline adversarial regression tests for Claude's attempt-scoped outputs."""
import asyncio
import json
import os
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from antomnievo.common.utils.errors import AgentClassifiedError, AgentTimeoutError
from antomnievo.model.candidate_data import ChangeLogEntry, RunAnalysis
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


def dirty(cwd, value, record=None):
    staged = Path(cwd)
    (staged / "SKILL.md").write_text(value)
    (staged / f"{value}.txt").write_text(value)
    if record:
        record(staged)
        return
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
async def test_mutation_retry_isolates_artifact_and_changelog(setup, monkeypatch, second_writes, record_change):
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
            dirty(cwd, "accepted", lambda staged: record_change(parent.artifact_dir, staged))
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
        files, log = live_outputs(store, child)
        assert files == {"SKILL.md": "accepted", "accepted.txt": "accepted"}
        prior, change = log.splitlines()
        assert prior == '{"prior":true}'
        assert ChangeLogEntry.model_validate_json(change).files_modified == ["SKILL.md", "accepted.txt"]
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
    store, parent, _child, proposer = setup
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
            out.write_text(RunAnalysis(data_id="q").model_dump_json())
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    call = proposer._invoke_analysis_agent(f"Write {dest}", parent, str(dest), data_id="q", run_files=[])
    if second_writes:
        trajectory, stats = await call
        assert not trajectory.errors and stats.input_tokens == 3
        assert RunAnalysis.model_validate_json(dest.read_text()).data_id == "q"
    else:
        with pytest.raises(AgentClassifiedError, match="Analysis result file was not written") as exc:
            await call
        assert exc.value.usage_stats.input_tokens == 3
        assert (dest.read_text() if dest.exists() else None) == original
    assert len(workspaces) == 2 and workspaces[0] != workspaces[1]
    assert_clean(*workspaces)


@pytest.mark.asyncio
async def test_parallel_analysis_only_publishes_own_result(setup, monkeypatch):
    store, parent, _child, proposer = setup
    dests = {q: Path(store.analysis_result_path(parent.candidate_id, q)) for q in ("a", "b")}
    both_entered = asyncio.Event()
    entered = {}

    async def invoke(prompt, cwd, config, parse_fn):
        q = "a" if prompt.startswith("a ") else "b"
        other = "b" if q == "a" else "a"
        entered[q] = Path(cwd).parent
        local = Path(cwd) / dests[q].relative_to(parent.data_dir)
        local.write_text(RunAnalysis(data_id=q).model_dump_json())
        # Rogue extra file is isolated; each analysis publishes its own result.
        (Path(cwd) / dests[other].relative_to(parent.data_dir)).write_text(f"wrong from {q}")
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), 2)
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    await asyncio.gather(*(
        proposer._invoke_analysis_agent(f"{q} write {dest}", parent, str(dest), data_id=q, run_files=[])
        for q, dest in dests.items()
    ))
    for q, dest in dests.items():
        assert RunAnalysis.model_validate_json(dest.read_text()).data_id == q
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


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [
    "", '{"type":"result"', '{"type":"result"}', '{"type":"result","result":""}',
    '{"type":"result","subtype":"success","result":"yes"}\n{"type":"result","subtype":"success","result":"yes"}',
])
async def test_incomplete_tool_session_never_publishes(setup, monkeypatch, record_change, terminal):
    store, parent, child, proposer = setup

    async def invoke(prompt, cwd, config, parse_fn):
        Path(cwd, "SKILL.md").write_text("partial edit")
        record_change(parent.artifact_dir, cwd)
        return parse_fn([
            '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t","name":"Edit"}],'
            '"usage":{"input_tokens":42}}}',
            *terminal.splitlines(),
        ])

    invoke_mock = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(mod, "invoke_claude_code", invoke_mock)
    result = await mutate(store, parent, child, proposer)
    assert not result.success and "terminal result" in result.error_message
    assert result.stats.input_tokens == 42
    invoke_mock.assert_awaited_once()
    baseline(store, child)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing", "malformed", "wrong file", "late edit", "blank subject", "blank body", "no newline"])
async def test_changelog_must_describe_the_final_edit(setup, monkeypatch, record_change, invalid):
    store, parent, child, proposer = setup

    async def invoke(prompt, cwd, config, parse_fn):
        artifact = Path(cwd, "SKILL.md")
        artifact.write_text("first edit")
        path = Path(cwd).parent / "data" / "changelog.jsonl"
        if invalid == "missing":
            return healthy()
        record_change(parent.artifact_dir, cwd)
        prior, line = path.read_text().splitlines()
        entry = ChangeLogEntry.model_validate_json(line)
        if invalid == "late edit":
            artifact.write_text("later edit")
        if invalid == "wrong file":
            entry.files_modified = ["other.md"]
        if invalid == "blank subject":
            entry.subject = " "
        if invalid == "blank body":
            entry.body = " " * 60
        line = "bad JSON" if invalid == "malformed" else entry.model_dump_json()
        ending = "" if invalid == "no newline" else "\n"
        path.write_text(f"{prior}\n{line}{ending}")
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    result = await mutate(store, parent, child, proposer)
    assert not result.success and "changelog" in result.error_message.lower()
    assert result.stats.input_tokens == 2
    baseline(store, child)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["broken", "wrong id", "missing timestamps", "bad index", "blank file"])
async def test_invalid_analysis_remains_pending(setup, monkeypatch, case):
    store, parent, _child, proposer = setup
    dest = Path(store.analysis_result_path(parent.candidate_id, "q"))
    previous = RunAnalysis(data_id="q").model_dump_json()
    dest.write_text(previous)
    run = Path(store.run_file_path(parent.candidate_id, "q", "run_1.json"))
    run.parent.mkdir(parents=True)
    run.write_text("{}")
    os.utime(dest, (1, 1))

    async def invoke(prompt, cwd, config, parse_fn):
        analysis = RunAnalysis(data_id="q", trajectory_analysis=["missing rule in SKILL.md"]).model_dump(mode="json")
        analysis["actions"] = [{
            "file": " " if case == "blank file" else "SKILL.md", "operation": "add",
            "artifact_issue": "missing rule", "change": "add a rule", "resolves": [-1 if case == "bad index" else 0],
        }]
        raw = {
            "broken": "{",
            "wrong id": RunAnalysis(data_id="different").model_dump_json(),
            "missing timestamps": '{"data_id":"q"}',
            "bad index": json.dumps(analysis),
            "blank file": json.dumps(analysis),
        }[case]
        (Path(cwd) / dest.relative_to(parent.data_dir)).write_text(raw)
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    with pytest.raises(AgentClassifiedError, match="Invalid analysis result") as exc:
        await proposer._analyze_single_data_id(parent, "q", [run.name], lambda *_: "analyze", "analysis")
    assert exc.value.usage_stats.input_tokens == 2
    assert dest.read_text() == previous
    assert store.find_unanalyzed_runs(parent.candidate_id) == {"q": [run.name]}


@pytest.mark.asyncio
async def test_stage_only_requested_analysis_inputs(setup, monkeypatch):
    store, parent, _child, proposer = setup
    data = Path(parent.data_dir)
    for name in ("system_run/q/run_1.json", "system_run/q/run_2.json", "system_run/z/run_1.json",
                 "val_system_run/q/run_1.json"):
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).write_text(name)
    dest = Path(store.analysis_result_path(parent.candidate_id, "q"))

    async def invoke(prompt, cwd, config, parse_fn):
        staged = Path(cwd)
        assert {str(p.relative_to(staged)) for p in staged.rglob("*") if p.is_file()} == {
            "system_run/q/run_1.json", "changelog.jsonl"
        }
        assert prompt == str(staged / "system_run/q/run_1.json")
        (staged / dest.relative_to(data)).write_text(RunAnalysis(data_id="q").model_dump_json())
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    await proposer._analyze_single_data_id(parent, "q", ["run_1.json"], lambda _, runs, __: runs[0], "analysis")
    assert dest.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 3, 5, 6, 200])
async def test_cli_diff_spanning_two_files_is_accepted(setup, monkeypatch, record_change, limit):
    store, parent, child, proposer = setup

    async def invoke(prompt, cwd, config, parse_fn):
        Path(cwd, "SKILL.md").write_text("updated\n")
        Path(cwd, "second.md").write_text("line\n" * 250)
        record_change(parent.artifact_dir, cwd, max_diff_lines=limit)
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    result = await mutate(store, parent, child, proposer)
    assert result.success, result.error_message
    assert Path(child.artifact_dir, "second.md").read_text() == "line\n" * 250


@pytest.mark.asyncio
async def test_stale_analysis_rejected_before_replace(setup, monkeypatch):
    store, parent, _child, proposer = setup
    dest = Path(store.analysis_result_path(parent.candidate_id, "q"))
    previous = RunAnalysis(data_id="q", trajectory_analysis=["existing observation"]).model_dump_json()
    dest.write_text(previous)

    async def invoke(prompt, cwd, config, parse_fn):
        output = Path(cwd) / dest.relative_to(parent.data_dir)
        output.write_text(RunAnalysis(data_id="q").model_dump_json())
        os.utime(output, (1, 1))
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    with pytest.raises(AgentClassifiedError, match="not written"):
        await proposer._invoke_analysis_agent("analyze", parent, str(dest), data_id="q", run_files=[])
    assert dest.read_text() == previous


@pytest.mark.asyncio
async def test_cancel_during_copy_waits_for_worker_before_cleanup(setup, monkeypatch):
    store, parent, child, proposer = setup
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    original = mod.ClaudeAttemptWorkspace
    stages = []

    def delayed_copy(*args, **kwargs):
        stages.append(Path(args[2]))
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return original(*args, **kwargs)

    cli = AsyncMock()
    monkeypatch.setattr(mod, "ClaudeAttemptWorkspace", delayed_copy)
    monkeypatch.setattr(mod, "invoke_claude_code", cli)
    task = asyncio.create_task(mutate(store, parent, child, proposer))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        assert stages[0].is_dir()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert_clean(*stages)
    cli.assert_not_awaited()
    baseline(store, child)


@pytest.mark.asyncio
async def test_historical_log_without_newline_can_be_extended(setup, monkeypatch, record_change):
    store, parent, child, proposer = setup
    log = Path(store.changelog_path(child.candidate_id))
    log.write_text('{"prior":true}')

    async def invoke(prompt, cwd, config, parse_fn):
        Path(cwd, "SKILL.md").write_text("changed")
        record_change(parent.artifact_dir, cwd)
        return healthy()

    monkeypatch.setattr(mod, "invoke_claude_code", invoke)
    result = await mutate(store, parent, child, proposer)
    assert result.success, result.error_message
    prior, added = log.read_text().splitlines()
    assert prior == '{"prior":true}'
    assert ChangeLogEntry.model_validate_json(added).files_modified == ["SKILL.md"]


@pytest.mark.asyncio
async def test_concurrent_change_during_copy_is_not_overwritten(setup, monkeypatch):
    store, parent, child, proposer = setup
    original = mod.ClaudeAttemptWorkspace
    live = Path(child.artifact_dir, "SKILL.md")

    def concurrent_copy(*args, **kwargs):
        staged = original(*args, **kwargs)
        live.write_text("newer candidate")
        return staged

    cli = AsyncMock()
    monkeypatch.setattr(mod, "ClaudeAttemptWorkspace", concurrent_copy)
    monkeypatch.setattr(mod, "invoke_claude_code", cli)
    result = await mutate(store, parent, child, proposer)
    assert not result.success and "changed while copying" in result.error_message
    cli.assert_not_awaited()
    assert live.read_text() == "newer candidate"
