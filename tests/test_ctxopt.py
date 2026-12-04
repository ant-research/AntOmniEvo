"""Unit tests for the ctxopt experiment wiring (dataset/loader, system, evaluator)."""
import json
import os
import re

import pytest

from antomnievo.dataset.ctxopt.longbench_data_inst import LongbenchDataInst
from antomnievo.dataset.ctxopt.ctxopt_dataset_loader import load_ctxopt_dataset
from antomnievo.evaluator.ctxopt.ctxopt_evaluator import ContextOptEvaluator
from antomnievo.model.tunable_artifact_defs.ctxopt_tunable_artifact_def import CTXOPT_TUNABLE_ARTIFACT_SCHEMA
from antomnievo.system.ctxopt.ctxopt_system import ContextOptSystem


@pytest.fixture()
def data_dirs(tmp_path):
    cases_dir = tmp_path / "cases.d"
    cases_dir.mkdir()
    for i, case_id in enumerate(["c1", "c2"]):
        (cases_dir / f"{case_id}.json").write_text(json.dumps({
            "id": case_id,
            "query": f"q{i}",
            "golden_answer": f"g{i}",
            "history": [f"h{i}"],  # stays in the case file; not loaded into the inst
            "required_facts": [f"fact{i}"],
            "forbidden_facts": [],
        }))
    splits_dir = tmp_path / "splits"
    splits_dir.mkdir()
    (splits_dir / "train.json").write_text(json.dumps([
        {"case_id": "c1", "elapsed_seconds": 1.0, "context_tokens": 100,
         "compact_calls": 0, "input_tokens": 50, "accuracy": 1},
    ]))
    (splits_dir / "val.json").write_text(json.dumps([
        {"case_id": "c2", "elapsed_seconds": 2.0, "context_tokens": 200,
         "compact_calls": 1, "input_tokens": 60, "accuracy": 0},
    ]))
    return str(splits_dir), str(cases_dir)


def test_load_ctxopt_dataset(data_dirs):
    splits_dir, cases_dir = data_dirs
    train = load_ctxopt_dataset(os.path.join(splits_dir, "train.json"), cases_dir)
    assert len(train) == 1
    inst = train[0]
    assert isinstance(inst, LongbenchDataInst)
    assert inst.id == "c1"
    assert inst.query == "q0"
    assert inst.golden_answer == "g0"
    assert inst.required_facts == ["fact0"]
    # history is deliberately NOT loaded — case bodies are huge and stay in
    # the per-case files that generate.py/evaluate.py read via --cases.
    assert not hasattr(inst, "history")


def test_load_ctxopt_dataset_skips_missing_cases(data_dirs):
    splits_dir, cases_dir = data_dirs
    split_file = os.path.join(splits_dir, "train.json")
    records = json.load(open(split_file))
    records.append({"case_id": "missing", "accuracy": 0})
    with open(split_file, "w") as f:
        json.dump(records, f)
    train = load_ctxopt_dataset(split_file, cases_dir)
    assert [i.id for i in train] == ["c1"]


def test_compact_smoke_filters_non_compacting_cases(data_dirs):
    splits_dir, cases_dir = data_dirs
    split_file = os.path.join(splits_dir, "train.json")
    records = json.load(open(split_file))
    records.append({"case_id": "c2", "context_tokens": 200, "compact_calls": 2})
    with open(split_file, "w") as f:
        json.dump(records, f)
    train = load_ctxopt_dataset(split_file, cases_dir, compact_smoke=True)
    # c1 (compact_calls=0) is dropped; only the compacting case survives.
    assert [i.id for i in train] == ["c2"]


def test_compact_smoke_empty_split_raises(data_dirs):
    splits_dir, cases_dir = data_dirs
    split_file = os.path.join(splits_dir, "train.json")  # only c1, compact_calls=0
    with pytest.raises(ValueError):
        load_ctxopt_dataset(split_file, cases_dir, compact_smoke=True)


def test_baseline_artifact_matches_schema(tmp_path):
    repo_root = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
    policy_path = os.path.join(repo_root, "tasks", "ctxopt-base", "policy.json")
    policy = json.load(open(policy_path))
    # Five-key tunable surface: max_history is frozen at the deployment
    # config (maxHistory=20, above every case's history length — no
    # observable effect in this dataset, so it left the tunable surface).
    assert set(policy.keys()) == {
        "strategy", "compress_threshold", "keep_max_turn",
        "enable_history_turns", "compress_instruction",
    }
    assert policy["strategy"] in ("compact", "slide_window")
    assert 0 < policy["compress_threshold"] <= 1
    assert isinstance(policy["keep_max_turn"], int) and policy["keep_max_turn"] >= 0
    assert policy["enable_history_turns"] is False or policy["enable_history_turns"] is True \
        or isinstance(policy["enable_history_turns"], int)
    assert policy["compress_instruction"]
    # The schema describes all five keys for the proposer.
    desc = CTXOPT_TUNABLE_ARTIFACT_SCHEMA.files[0].description
    for key in ("strategy", "compress_threshold", "keep_max_turn",
                "enable_history_turns", "compress_instruction"):
        assert f"`{key}`" in desc, key
    assert "max_history" not in desc  # frozen key must not tempt the proposer
    assert "slide_window" in desc  # both strategy values explained


def test_system_reads_wire_trajectory_from_evidence(tmp_path):
    """The assembled trajectory is the AGENT's real wire run: one
    agenthub_request span per SSE request with the request payload and the
    streamed response — read from evidence/<hash>/trajectory.json — plus an
    appended rollout_summary span, compact counts from costs.json."""
    case_dir = tmp_path / "c1"
    ev = case_dir / "evidence" / "abc123"
    ev.mkdir(parents=True)
    (ev / "trajectory.json").write_text(json.dumps({
        "session_id": "sess-1",
        "root_span_list": [
            {"name": "agenthub_request", "span_type": "span",
             "input": {"agentId": "ag", "chatInput": [{"content": "材料第 1 批"}]},
             "output": [{"turn": 1, "role": "Agent", "text": "已收到第 1 批"}]},
            {"name": "agenthub_request", "span_type": "span",
             "input": {"agentId": "ag", "chatInput": [{"content": "请回答问题"}]},
             "output": [{"turn": 5, "role": "Agent", "text": "The answer is D"}]},
        ],
    }))
    (case_dir / "rollout.json").write_text(json.dumps({
        "case_id": "c1", "session_id": "sess-1", "content": "D", "errors": [],
        "input_tokens": 100000, "output_tokens": 26,
        "cache_read_input_tokens": 40000, "elapsed_seconds": 12.5,
        "policy": {"compress_threshold": 0.4},
    }))

    system = ContextOptSystem(event_log=str(tmp_path / "no-event.log"))
    result = system._read_case_result(str(case_dir), "c1")
    assert result.output.content == "D"
    assert result.usage.input_tokens == 100000
    assert result.usage.output_tokens == 26
    assert result.usage.cache_read_input_tokens == 40000
    assert result.metrics["system.latency"] == 12.5
    # compact_calls is derived from actual compaction-result events; this
    # run had none, so the metric is simply absent (never fabricated).
    assert "system.compact_calls" not in result.metrics
    assert result.trajectory.trace_id == "sess-1"
    names = [sp.name for sp in result.trajectory.root_span_list]
    assert names == ["agenthub_request", "agenthub_request", "rollout_summary"]
    # Model-call visibility: the wire spans carry what the model was sent
    # and what it answered.
    assert result.trajectory.root_span_list[0].input["chatInput"][0]["content"] == "材料第 1 批"
    assert result.trajectory.root_span_list[1].output[0]["text"] == "The answer is D"
    summary = result.trajectory.root_span_list[-1]
    assert summary.input["policy"]["compress_threshold"] == 0.4
    assert summary.output["content"] == "D"
    assert summary.output["errors"] == []


def test_compaction_spans_attach_in_call_order(tmp_path):
    """Compaction decision/result spans attach to the agenthub_request span
    whose trace they carry (mapping.json), so the trajectory reflects the
    real call order instead of a bolted-on list; unknown traces fall back
    to root level before the summary."""
    case_dir = tmp_path / "c1"
    ev = case_dir / "evidence" / "h"
    ev.mkdir(parents=True)
    (ev / "trajectory.json").write_text(json.dumps({
        "session_id": "sess-1",
        "root_span_list": [
            {"name": "agenthub_request", "span_type": "span", "input": {}, "output": [],
             "metadata": {"trace_id": "trace-A"}},
            {"name": "agenthub_request", "span_type": "span", "input": {}, "output": [],
             "metadata": {"trace_id": "trace-B"}},
        ],
    }))
    (ev / "mapping.json").write_text(json.dumps({
        "session_id": "sess-1", "traces": ["trace-A", "trace-B"],
    }))
    (ev / "costs.json").write_text(json.dumps({"purpose_calls": {"compact": 1}}))
    (case_dir / "rollout.json").write_text(json.dumps({
        "case_id": "c1", "session_id": "sess-1", "content": "B", "errors": [],
        "input_tokens": 5, "output_tokens": 1, "elapsed_seconds": 3.0,
    }))
    dlog = tmp_path / "diagnostic.log"
    dlog.write_text(
        "INFO - event=should_compact_decision session_id=sess-1 "
        "trace_id=trace-A decision=True reason=threshold_exceeded threshold=0.4 "
        "compact_local_token_count=90000 context_window=202752\n"
    )
    elog = tmp_path / "event-digest.log"
    elog.write_text(json.dumps({
        "session_id": "sess-1", "trace_id": "trace-B", "event_type": "MessagesCompactResultEvent",
        "event_data": json.dumps({"action": "applied", "token_count_before": 90000,
                                  "token_count_after": 60000}),
    }) + "\n")
    system = ContextOptSystem(event_log=str(elog), decision_log=str(dlog))
    result = system._read_case_result(str(case_dir), "c1")
    roots = result.trajectory.root_span_list
    # Root level stays in wire-call order; compaction lives inside the owning request.
    assert [sp.name for sp in roots] == ["agenthub_request", "agenthub_request", "rollout_summary"]
    assert [c.name for c in roots[0].children] == ["compaction_decision"]
    assert roots[0].children[0].output["decision"] == "True"
    assert [c.name for c in roots[1].children] == ["context_compaction"]
    assert roots[1].children[0].output["token_count_after"] == 60000


def test_compaction_reads_rotated_logs(tmp_path):
    """The server rotates the logs mid-run; a session's events may be split
    across the live file and a rotated .1. All generations are scanned
    (session ids are single-use, so no cross-rollout mixing)."""
    case_dir = tmp_path / "c1"
    case_dir.mkdir()
    (case_dir / "rollout.json").write_text(json.dumps({
        "case_id": "c1", "session_id": "sess-1", "content": "B", "errors": [],
        "input_tokens": 5, "output_tokens": 1, "elapsed_seconds": 3.0,
    }))
    def row(action, before=None, after=None):
        return json.dumps({"session_id": "sess-1", "trace_id": "t",
                           "event_type": "MessagesCompactResultEvent",
                           "event_data": json.dumps({"action": action,
                                                      "token_count_before": before,
                                                      "token_count_after": after})})
    # One event already rotated to .1, one in the live file.
    (tmp_path / "event-digest.log.1").write_text(row("applied", 1, 2) + "\n")
    (tmp_path / "event-digest.log").write_text(row("applied", 3, 4) + "\n")
    system = ContextOptSystem(
        event_log=str(tmp_path / "event-digest.log"),
        decision_log=str(tmp_path / "none.log"),
    )
    result = system._read_case_result(str(case_dir), "c1")
    comp = [sp for sp in result.trajectory.root_span_list if sp.name == "context_compaction"]
    assert len(comp) == 2  # both generations, no duplicates
    assert sorted(c.input["token_count_before"] for c in comp) == [1, 3]


def test_system_appends_decision_and_failure_and_draft_version(tmp_path):
    """run record additionally carries: the draft_version the rollout ran
    against (candidate<->draft map survives restarts), per-request compaction
    DECISIONS from the diagnostic log (incl. rejected ones), and a
    generate_failure span with the subprocess exit code + stderr tail."""
    dlog = tmp_path / "agentbase-diagnostic.log"
    dlog.write_text(
        "2026-11-30 INFO agentbase.context_compact - event=should_compact_decision "
        "session_id=sess-1 decision=False reason=below_threshold threshold=0.4 "
        "compact_local_token_count=42067 context_window=202752\n"
        "2026-11-30 INFO agentbase.context_compact - event=should_compact_decision "
        "session_id=sess-1 decision=True reason=threshold_exceeded threshold=0.4 "
        "compact_local_token_count=88000 context_window=202752\n"
    )
    case_dir = tmp_path / "c1"
    case_dir.mkdir()
    (case_dir / "rollout.json").write_text(json.dumps({
        "case_id": "c1", "session_id": "sess-1", "content": "B", "errors": [],
        "input_tokens": 5, "output_tokens": 1, "elapsed_seconds": 3.0,
    }))
    system = ContextOptSystem(
        event_log=str(tmp_path / "no-event.log"), decision_log=str(dlog),
    )
    result = system._read_case_result(case_dir=str(case_dir), case_id="c1",
                                      draft_version="ws_draft_123",
                                      generate_exit=2,
                                      generate_stderr_tail="policy mismatch")
    names = [sp.name for sp in result.trajectory.root_span_list]
    assert names == ["compaction_decision", "compaction_decision", "generate_failure", "rollout_summary"]
    # Rejected and accepted decisions both recorded, in log order.
    d0, d1 = result.trajectory.root_span_list[:2]
    assert d0.output == {"decision": "False", "reason": "below_threshold",
                         "threshold": 0.4, "context_window": 202752.0, "token_ratio": None}
    assert d1.output["decision"] == "True"
    assert d1.input["token_count"] == 88000.0
    # Failure span makes infrastructure errors distinguishable.
    fail = result.trajectory.root_span_list[2]
    assert fail.output["generate_exit"] == 2
    assert fail.output["stderr_tail"] == "policy mismatch"
    # draft_version in the summary so the candidate<->draft map is durable.
    summary = result.trajectory.root_span_list[-1]
    assert summary.input["draft_version"] == "ws_draft_123"
    assert summary.output["generate_exit"] == 2


def test_system_appends_compaction_spans_from_event_log(tmp_path):
    """Server MessagesCompactResultEvent rows (filtered by session) land in
    the trajectory with their quantitative outcome: tokens/messages
    before/after, why it ran."""
    other = {"session_id": "other", "event_type": "MessagesCompactResultEvent",
             "event_data": json.dumps({"action": "applied"})}
    mine = {"session_id": "sess-1", "event_type": "MessagesCompactResultEvent",
            "event_data": json.dumps({
                "action": "applied", "reason": "structured_summary_applied",
                "token_count_before": 88482, "token_count_after": 70136,
                "message_count_before": 23, "message_count_after": 22,
                "threshold": 0.4,
            })}
    log = tmp_path / "event-digest.log"
    log.write_text(json.dumps(other) + "\n" + json.dumps(mine) + "\n"
    )
    case_dir = tmp_path / "c1"
    case_dir.mkdir()
    (case_dir / "rollout.json").write_text(json.dumps({
        "case_id": "c1", "session_id": "sess-1", "content": "B", "errors": [],
        "input_tokens": 5, "output_tokens": 1, "elapsed_seconds": 3.0,
    }))
    system = ContextOptSystem(event_log=str(log))
    result = system._read_case_result(str(case_dir), "c1")
    comp = [sp for sp in result.trajectory.root_span_list if sp.name == "context_compaction"]
    assert len(comp) == 1  # the other session's row is filtered out
    span = comp[0]
    assert span.input == {"token_count_before": 88482, "message_count_before": 23}
    assert span.output["token_count_after"] == 70136
    assert span.output["action"] == "applied"
    assert span.output["threshold"] == 0.4
    assert result.trajectory.root_span_list[-1].name == "rollout_summary"


def test_system_falls_back_to_summary_without_evidence(tmp_path):
    case_dir = tmp_path / "c1"
    case_dir.mkdir()
    (case_dir / "rollout.json").write_text(json.dumps({
        "case_id": "c1", "session_id": "sess-1", "content": "B", "errors": [],
        "input_tokens": 5, "output_tokens": 1,
        "cache_read_input_tokens": 0, "elapsed_seconds": 3.0,
        "policy": {"compress_threshold": 0.4},
    }))
    system = ContextOptSystem(event_log=str(tmp_path / "no-event.log"))
    result = system._read_case_result(str(case_dir), "c1")
    assert [sp.name for sp in result.trajectory.root_span_list] == ["rollout_summary"]
    assert result.output.content == "B"
    assert "system.compact_calls" not in result.metrics


def test_system_read_case_missing_rollout(tmp_path):
    result = ContextOptSystem(event_log=str(tmp_path / "no-event.log"))._read_case_result(str(tmp_path / "nope"), "c1")
    assert result.output.content == ""
    assert result.usage is None


def test_evaluator_read_evaluation(tmp_path):
    evaluation = {
        "status": "ok", "case_id": "c1", "case_kind": "mcq",
        "accuracy": 1, "cost_score": 0.2, "weighted_score": 0.9,
        "total_tokens": 125,
        "reason": "mcq_letter_match: pred=D golden=D",
        "compaction_repaired": {"compact_calls": 1, "executions": 0},
    }
    path = tmp_path / "evaluation.json"
    path.write_text(json.dumps(evaluation))

    # Cost is absolute (the script's archived cost_score/weighted_score are
    # ignored): 125 tokens of a 250 budget -> penalty = 0.5*0.5 = 0.25,
    # score = 0.75. The baseline map only feeds the cost_ratio METRIC.
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases",
        token_budget=250,
        cost_weight=0.5,
    )
    result = evaluator._read_evaluation(str(path), "c1")
    assert result.data_id == "c1"
    assert result.metric_name == "ctxopt_weighted"
    assert result.score == pytest.approx(0.75)
    assert result.reason.startswith("mcq_letter_match: pred=D golden=D; accurate, ")
    assert "in 125 x¥10 + cache_hit 0 x¥1 + out 0 x¥50 (per 1M), x0.50 of budget, penalty=0.250" in result.reason
    assert result.metrics["eval.accuracy"] == 1
    assert result.metrics["eval.cost_penalty"] == pytest.approx(0.25)
    assert result.metrics["eval.compact_calls"] == 1.0


def test_evaluator_savings_below_baseline_score_higher(tmp_path):
    evaluation = {
        "status": "ok", "case_id": "c1", "case_kind": "mcq",
        "accuracy": 1, "total_tokens": 25,
        "reason": "mcq_letter_match: pred=D golden=D",
    }
    path = tmp_path / "evaluation.json"
    path.write_text(json.dumps(evaluation))

    # A quarter of a 100-token budget: penalty = 0.5*0.25 = 0.125,
    # score = 0.875 — strictly better than spending the full budget
    # (ratio 1 -> 0.5).
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases",
        token_budget=100,
        cost_weight=0.5,
    )
    result = evaluator._read_evaluation(str(path), "c1")
    assert result.score == pytest.approx(0.875)
    assert result.metrics["eval.cost_penalty"] == pytest.approx(0.125)
    assert "in 25 x¥10 + cache_hit 0 x¥1 + out 0 x¥50 (per 1M), x0.25 of budget, penalty=0.125" in result.reason


def test_evaluator_overspend_scoring_and_reason(tmp_path):
    for spend, expected_score, expected_penalty in [(250, 0.125, 0.875), (300, 0.0, 1.0)]:
        evaluation = {
            "status": "ok", "case_id": "cX", "case_kind": "mcq",
            "accuracy": 1, "total_tokens": spend,
            "reason": "mcq_letter_match: pred=D golden=D",
        }
        path = tmp_path / "evaluation.json"
        path.write_text(json.dumps(evaluation))

        evaluator = ContextOptEvaluator(
            agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
            cases="/tmp/cases",
            token_budget=100,
            cost_weight=0.5,
        )
        result = evaluator._read_evaluation(str(path), "cX")
        assert result.score == pytest.approx(expected_score)
        assert result.metrics["eval.cost_penalty"] == pytest.approx(expected_penalty)
        if expected_score == 0.0:
            # The reason must state that an accurate answer was wiped out by
            # the overspend limit (default over_budget_ratio = 3.0), not leave
            # the zero score mysterious.
            assert "accurate" in result.reason
            assert "overspend limit hit (>=x3 budget) -> score 0" in result.reason


def test_evaluator_prices_discriminate_token_streams(tmp_path):
    """Same token volume, different billing streams -> very different score:
    a cache-heavy rollout is cheap, an output-heavy one wipes out."""
    def score_for(input_t, cache_t, output_t):
        path = tmp_path / f"eval-{input_t}-{cache_t}-{output_t}.json"
        path.write_text(json.dumps({
            "status": "ok", "case_id": "c1", "case_kind": "mcq",
            "accuracy": 1, "input_tokens": input_t, "output_tokens": output_t,
            "cache_read_input_tokens": cache_t, "total_tokens": input_t + output_t,
            "reason": "mcq_letter_match: pred=D golden=D",
        }))
        evaluator = ContextOptEvaluator(
            agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
            cases="/tmp/cases", token_budget=250,
        )
        return evaluator._read_evaluation(str(path), "c1")

    cache_heavy = score_for(25, 1000, 0)
    # cost = (25*10 + 1000*1 + 0*50)/1M = ¥0.00125, budget anchor ¥0.0025
    # -> ratio 0.5 -> penalty 0.25.
    assert cache_heavy.metrics["eval.cost_yuan"] == pytest.approx((25 * 10 + 1000 * 1) / 1e6)
    assert cache_heavy.score == pytest.approx(0.75)

    output_heavy = score_for(0, 0, 250)
    # cost = 250*50/1M = ¥0.0125 = 5x the ¥0.0025 anchor -> >= 3x -> score 0.
    assert output_heavy.metrics["eval.cost_yuan"] == pytest.approx(250 * 50 / 1e6)
    assert output_heavy.score == 0.0


def test_evaluator_read_evaluation_missing_file(tmp_path):
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases",
    )
    result = evaluator._read_evaluation(str(tmp_path / "nope.json"), "c1")
    assert result.score == 0.0
    assert result.reason == "evaluation_file_missing"


def test_system_run_batch_requires_tmp_dir():
    import asyncio

    from antomnievo.model.candidate_data import CandidateMeta

    system = ContextOptSystem(

    )
    meta = CandidateMeta(candidate_id="cand-1", artifact_dir="/tmp")
    with pytest.raises(ValueError, match="tmp_dir"):
        asyncio.run(system.run_batch(meta, []))


def test_cost_penalty_piecewise_shape():
    """Zero spend -> 0; budget parity -> cost_weight; linear in both
    zones; saturates at 1.0 once the overspend limit is reached."""
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases",
        cost_weight=0.5,
        over_budget_ratio=2.0,  # pinned: tests the shape, not the default
    )
    assert evaluator.cost_penalty(0.0) == 0.0
    assert evaluator.cost_penalty(0.5) == pytest.approx(0.25)   # savings zone
    assert evaluator.cost_penalty(1.0) == pytest.approx(0.5)     # at budget
    assert evaluator.cost_penalty(1.5) == pytest.approx(0.75)   # overspend zone
    assert evaluator.cost_penalty(2.0) == pytest.approx(1.0)     # limit reached
    assert evaluator.cost_penalty(5.0) == 1.0                    # saturated
    # Monotonic non-decreasing over the whole range (score is 1 - p).
    values = [evaluator.cost_penalty(r / 20) for r in range(0, 101)]
    assert all(a <= b for a, b in zip(values, values[1:]))
    # Score bounds: accuracy keeps the final score in [0, 1].
    assert all(0.0 <= 1 - v <= 1.0 for v in values)


def test_generate_batch_cmd_shape():
    """Batch mode: ONE generate.py invocation, repeated --case-id, internal
    asyncio concurrency (--concurrency), single --metadata-endpoint root."""
    cmd = ContextOptSystem._build_generate_batch_cmd(
        agentbase_python="py", scripts_dir="/s", version="ws_draft_1",
        artifact_dir="/a", case_ids=["c1", "c2", "c3"], workspace="/w",
        metadata_stub_port=18958, request_timeout=600, concurrency=10,
    )
    assert cmd[:2] == ["py", "/s/generate.py"]
    assert cmd[cmd.index("--concurrency") + 1] == "10"
    case_ids = [v for k, v in zip(cmd, cmd[1:]) if k == "--case-id"]
    assert case_ids == ["c1", "c2", "c3"]
    assert cmd[cmd.index("--metadata-endpoint") + 1] == "http://127.0.0.1:18958"


def test_read_batch_statuses(tmp_path):
    """batch.json parsed into per-case statuses; a missing/corrupt file (a
    crashed batch process) returns None so callers fall back to serial."""
    import antomnievo.system.ctxopt.ctxopt_system as mod

    good = tmp_path / "b1"
    good.mkdir()
    (good / "batch.json").write_text(json.dumps({
        "cases": [
            {"case_id": "c1", "exit": 0, "errors": []},
            {"case_id": "c2", "exit": 2, "errors": ["metadata_transport_failure"]},
        ],
    }))
    statuses = mod.ContextOptSystem._read_batch_statuses(str(good))
    assert statuses["c1"]["exit"] == 0 and statuses["c1"]["stderr_tail"] is None
    assert statuses["c2"]["exit"] == 2
    assert "metadata_transport_failure" in statuses["c2"]["stderr_tail"]
    assert mod.ContextOptSystem._read_batch_statuses(str(tmp_path)) is None
    (good / "batch.json").write_text("not json{")
    assert mod.ContextOptSystem._read_batch_statuses(str(good)) is None


def test_concurrent_run_batches_run_in_parallel(tmp_path):
    """Parallel candidate rollouts: each run_batch derives its own version and
    registers its own manifest before generating — two candidates in flight
    never wait on each other and never share a version (a shared version is
    what used to force the global rollout lock)."""
    import asyncio

    from antomnievo.model.candidate_data import CandidateMeta
    import antomnievo.system.ctxopt.ctxopt_system as mod

    async def scenario():
        # A temp registration dir keeps the test off the shared deployment dir.
        system = ContextOptSystem(concurrency=1, stub_candidates_dir=str(tmp_path / "cand"))
        system._stub_started = True  # resident stub assumed; not spawned here
        in_flight: list[str] = []
        overlaps: set[tuple[str, str]] = set()
        registered: list[tuple[str, str, str]] = []

        async def fake_generate(candidate_meta, data_list, tmp_dir, version, batch_concurrency):
            in_flight.append(candidate_meta.candidate_id)
            await asyncio.sleep(0.05)  # widen the overlap window
            for other in in_flight:
                if other != candidate_meta.candidate_id:
                    overlaps.add((other, candidate_meta.candidate_id)
                                  if other < candidate_meta.candidate_id
                                  else (candidate_meta.candidate_id, other))
            in_flight.remove(candidate_meta.candidate_id)
            registered.append((candidate_meta.candidate_id, version, candidate_meta.artifact_dir))
            return []

        system._run_generate = fake_generate
        metas = [
            CandidateMeta(candidate_id=cid, artifact_dir=f"/a/{cid}", state="pending")
            for cid in ("candA", "candB")
        ]
        await asyncio.gather(*(system.run_batch(m, [], tmp_dir="/tmp/x") for m in metas))
        return overlaps, registered

    overlaps, registered = asyncio.run(scenario())
    # The two rollouts overlapped in time — no serialization.
    assert overlaps == {("candA", "candB")}
    # Each candidate ran under its own derived version, pointing at its own
    # artifact dir, and the manifests landed in the candidates dir.
    versions = {v for _, v, _ in registered}
    assert len(versions) == 2
    for candidate_id, version, artifact_dir in registered:
        assert version == mod.derive_metadata_version(candidate_id)
        manifest = tmp_path / "cand" / f"{version}.json"
        assert json.loads(manifest.read_text()) == {"artifact_dir": artifact_dir}


def test_derive_metadata_version():
    """Deterministic, ws_draft_[1-9][0-9]*-shaped, distinct per candidate."""
    import antomnievo.system.ctxopt.ctxopt_system as mod

    assert mod.derive_metadata_version("candA") == mod.derive_metadata_version("candA")
    assert mod.derive_metadata_version("candA") != mod.derive_metadata_version("candB")
    for cid in ("candA", "root-0", "x" * 100):
        version = mod.derive_metadata_version(cid)
        assert re.fullmatch(r"ws_draft_[1-9][0-9]*", version), version


def test_register_candidate_manifest_is_atomic_and_idempotent(tmp_path):
    """The manifest write is tempfile+rename (readers never see partial JSON)
    and rewriting the same version replaces in place (epoch rerun of the same
    candidate re-registers the same mapping)."""
    import antomnievo.system.ctxopt.ctxopt_system as mod

    cdir = str(tmp_path / "cand")
    mod._register_candidate(cdir, "ws_draft_42", "/a/one")
    first = json.loads((tmp_path / "cand" / "ws_draft_42.json").read_text())
    assert first == {"artifact_dir": "/a/one"}
    mod._register_candidate(cdir, "ws_draft_42", "/a/one")
    assert json.loads((tmp_path / "cand" / "ws_draft_42.json").read_text()) == first
    # No leftover temp files in the registration dir.
    assert sorted(p.name for p in (tmp_path / "cand").iterdir()) == ["ws_draft_42.json"]


def test_ctxopt_smoke_env_overrides(monkeypatch):
    """CTXOPT_SMOKE=1 applies the smoke table; without the flag config.yaml
    passes through unchanged (official values stay the single source)."""
    from antomnievo.common.config.ctxopt_overrides import apply_ctxopt_env_overrides

    official = {"api_keys": ["k"], "ctxopt": {"compact_smoke": False, "train_limit": 182, "val_limit": 66}}

    untouched = apply_ctxopt_env_overrides(json.loads(json.dumps(official)))
    assert untouched == official  # no flag -> file wins, nothing injected

    monkeypatch.setenv("CTXOPT_SMOKE", "1")
    smoked = apply_ctxopt_env_overrides(json.loads(json.dumps(official)))
    assert smoked["ctxopt"]["compact_smoke"] is True
    assert smoked["ctxopt"]["train_limit"] == 10
    assert smoked["ctxopt"]["val_limit"] == 4
    assert smoked["api_keys"] == ["k"]
    # Off-list keys keep their config.yaml values
    assert "generate_concurrency" not in smoked["ctxopt"]


def test_total_concurrency_pool_caps_stacked_batches(tmp_path):
    """The shared ConcurrencyPool is the WHOLE-instance workload cap: two
    candidate batches whose combined --concurrency would exceed
    MAX_TOTAL_CONCURRENCY must serialize on pool slots, never stack on the
    single local server (the empirical 15/20-concurrency failure mode)."""
    import asyncio

    from antomnievo.common.utils.concurrency_pool import ConcurrencyPool
    from antomnievo.model.candidate_data import CandidateMeta

    async def scenario(max_total: int, per_batch_concurrency: int):
        # Fresh pool per scenario: class-level _pool persists across tests.
        ContextOptSystem._pool = None
        ContextOptSystem._pool_lock = asyncio.Lock()
        ContextOptSystem.set_max_total_concurrency(max_total)
        system = ContextOptSystem(
            concurrency=per_batch_concurrency,
            stub_candidates_dir=str(tmp_path / f"cand-{max_total}"),
        )
        system._stub_started = True
        in_flight: list[str] = []
        overlaps: set[tuple[str, str]] = set()
        reserved: list[int] = []

        async def fake_generate(candidate_meta, data_list, tmp_dir, version, batch_concurrency):
            in_flight.append(candidate_meta.candidate_id)
            reserved.append(batch_concurrency)
            await asyncio.sleep(0.05)
            for other in in_flight:
                if other != candidate_meta.candidate_id:
                    overlaps.add((other, candidate_meta.candidate_id)
                                 if other < candidate_meta.candidate_id
                                 else (candidate_meta.candidate_id, other))
            in_flight.remove(candidate_meta.candidate_id)
            return []

        system._run_generate = fake_generate
        inst = type("I", (), {"id": "c1"})
        # 5 cases per batch → each batch asks min(per_batch_concurrency, 5, max_total).
        metas = [CandidateMeta(candidate_id=cid, artifact_dir="/a", state="pending")
                 for cid in ("candA", "candB")]
        await asyncio.gather(*(system.run_batch(m, [inst()] * 5, tmp_dir="/tmp/x") for m in metas))
        return overlaps, reserved

    # 10 total, each batch wants 5 → both fit → parallel + each reserved 5.
    overlaps, reserved = asyncio.run(scenario(max_total=10, per_batch_concurrency=10))
    assert overlaps == {("candA", "candB")}
    assert sorted(reserved) == [5, 5]

    # 8 total: two batches of 5 would stack to 10 > 8 → second MUST wait.
    overlaps, reserved = asyncio.run(scenario(max_total=8, per_batch_concurrency=10))
    assert overlaps == set()
    assert sorted(reserved) == [5, 5]

    # Restore the class default for other tests.
    ContextOptSystem._pool = None
    ContextOptSystem._pool_lock = asyncio.Lock()
    ContextOptSystem.set_max_total_concurrency(20)
