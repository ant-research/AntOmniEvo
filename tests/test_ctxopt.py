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
    # Three-key tunable surface; the seed also declares the frozen keys at
    # their frozen values (searchable keys only — see frozen_key_mutation tests).
    assert set(policy.keys()) == {
        "strategy", "compress_threshold", "compress_instruction",
        "keep_max_turn", "enable_history_turns",
    }
    assert policy["keep_max_turn"] == 1
    assert policy["enable_history_turns"] is True
    assert policy["strategy"] in ("compact", "slide_window")
    assert 0 < policy["compress_threshold"] <= 1
    assert policy["compress_instruction"]
    # The schema describes all three keys for the proposer — and nothing else.
    desc = CTXOPT_TUNABLE_ARTIFACT_SCHEMA.files[0].description
    for key in ("strategy", "compress_threshold", "compress_instruction"):
        assert f"`{key}`" in desc, key
    for hidden in ("keep_max_turn", "enable_history_turns", "max_history"):
        assert hidden not in desc  # out-of-scope keys must be invisible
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

    # Cost scored here (the script's archived cost_score/weighted_score are
    # ignored): ¥0.00125 against the ¥0.0025 fallback anchor with the 3x
    # over-line => penalty = 0.5*0.5/3 = 1/12, score = 1 - 1/12.
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases", cost_baseline_mode="relative",
        token_budget=250,
        cost_weight=0.5,
    )
    result = evaluator._read_evaluation(str(path), "c1")
    assert result.data_id == "c1"
    assert result.metric_name == "ctxopt_weighted"
    assert result.score == pytest.approx(1 - 1/12)
    assert result.reason.startswith("mcq_letter_match: pred=D golden=D; accurate, ")
    assert "in 125 x¥10 + out 0 x¥50 (per 1M, cache excluded), x0.50 of ¥0.0025 baseline, penalty=0.083" in result.reason
    assert result.metrics["eval.accuracy"] == 1
    assert result.metrics["eval.cost_penalty"] == pytest.approx(1/12)
    assert result.metrics["eval.compact_calls"] == 1.0


def test_evaluator_savings_below_baseline_score_higher(tmp_path):
    evaluation = {
        "status": "ok", "case_id": "c1", "case_kind": "mcq",
        "accuracy": 1, "total_tokens": 25,
        "reason": "mcq_letter_match: pred=D golden=D",
    }
    path = tmp_path / "evaluation.json"
    path.write_text(json.dumps(evaluation))

    # Through-zero linear: spend ¥0.00025 against anchor ¥0.001
    # (fallback: 100 tokens x input price), over-line = 3x anchor.
    # penalty = 0.5 * 0.00025/0.003 = 0.5/12; score = 1 - 1/24.
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases", cost_baseline_mode="relative",
        token_budget=100,
        cost_weight=0.5,
    )
    result = evaluator._read_evaluation(str(path), "c1")
    assert result.score == pytest.approx(1 - 0.5 / 12)
    assert result.metrics["eval.cost_penalty"] == pytest.approx(0.5 / 12)
    assert "penalty=0.042" in result.reason


def test_evaluator_overspend_scoring_and_reason(tmp_path):
    # over-line = 3x the ¥0.001 fallback anchor: 300 tokens AT the line
    # zeros out (value >= line), 250 stays linear.
    for spend, expected_score, expected_penalty in [(250, 1 - 5/12, 5/12), (300, 0.0, 1.0)]:
        evaluation = {
            "status": "ok", "case_id": "cX", "case_kind": "mcq",
            "accuracy": 1, "total_tokens": spend,
            "reason": "mcq_letter_match: pred=D golden=D",
        }
        path = tmp_path / "evaluation.json"
        path.write_text(json.dumps(evaluation))

        evaluator = ContextOptEvaluator(
            agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
            cases="/tmp/cases", cost_baseline_mode="relative",
            token_budget=100,
            cost_weight=0.5,
        )
        result = evaluator._read_evaluation(str(path), "cX")
        assert result.score == pytest.approx(expected_score)
        assert result.metrics["eval.cost_penalty"] == pytest.approx(expected_penalty)
        if expected_score == 0.0:
            # The reason must state that an accurate answer was wiped out by
            # the cost over-line (default over_ratio = 3.0), not leave the
            # zero score mysterious.
            assert "accurate" in result.reason
            assert "cost over-line hit (>=x3 baseline) -> score 0" in result.reason


def test_evaluator_prices_discriminate_token_streams(tmp_path):
    """Same token volume, different billing streams -> very different score:
    an input-heavy rollout is cheap, an output-heavy one wipes out. Cache
    tokens never enter either way (excluded from the model)."""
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
            cases="/tmp/cases", cost_baseline_mode="relative", token_budget=250,
        )
        return evaluator._read_evaluation(str(path), "c1")

    # input_tokens is INCLUSIVE of cache (part-of-whole), but cache is
    # excluded from the model: all 1000 tokens bill flat at ¥10/M.
    cache_heavy = score_for(1000, 975, 0)
    # cost = 1000*10/1M = ¥0.01; fallback anchor ¥0.0025, over-line =
    # ¥0.0075 -> past the 3x line -> score 0.
    assert cache_heavy.metrics["eval.cost_yuan"] == pytest.approx(1000 * 10 / 1e6)
    assert cache_heavy.score == 0.0

    output_heavy = score_for(0, 0, 250)
    # cost = 250*50/1M = ¥0.0125 = 5x the_anchor, beyond the 3x over-line
    # -> score 0.
    assert output_heavy.metrics["eval.cost_yuan"] == pytest.approx(250 * 50 / 1e6)
    assert output_heavy.score == 0.0


def test_evaluator_read_evaluation_missing_file(tmp_path):
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases", cost_baseline_mode="relative",
    )
    result = evaluator._read_evaluation(str(tmp_path / "nope.json"), "c1")
    assert result.score == 0.0
    assert result.reason.startswith("evaluation_file_missing")
    # Failure is not free: money rides on the aggregate metrics and the
    # missing case counts in the accuracy denominator as wrong.
    assert result.metrics["eval.accuracy"] == 0.0
    assert result.metrics["eval.cost_yuan"] > 0.0


def test_evaluator_missing_file_bills_partial_rollout_usage(tmp_path):
    """Mid-mortem crash: the sibling rollout.json carried real usage —
    the failure is billed at the actual spend, not the anchor."""
    rollout = {"input_tokens": 40_000, "output_tokens": 0,
               "cache_read_input_tokens": 0, "elapsed_seconds": 5.0}
    (tmp_path / "rollout.json").write_text(json.dumps(rollout))
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases", cost_baseline_mode="relative",
    )
    result = evaluator._read_evaluation(str(tmp_path / "evaluation.json"), "c1")
    assert result.metrics["eval.cost_yuan"] == pytest.approx(40_000 * 10 / 1e6)
    assert result.reason.startswith("evaluation_file_missing; billed metered usage")


def test_evaluator_missing_file_bills_baseline_anchor(tmp_path):
    """Server died before any end frame: no metered usage anywhere —
    bill the case's official-baseline anchor so a crash-prone policy
    never looks cheaper than a working one."""
    splits = tmp_path / "splits"
    splits.mkdir()
    (splits / "val.json").write_text(json.dumps(
        [{"case_id": "c9", "input_tokens": 50_000, "output_tokens": 10_000,
          "cached_tokens": 0, "elapsed_seconds": 100}]))
    (tmp_path / "rollout.json").write_text(json.dumps({}))  # exists, no usage
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases", cost_baseline_mode="relative",
        splits_dir=str(splits),
    )
    result = evaluator._read_evaluation(str(tmp_path / "evaluation.json"), "c9")
    assert result.metrics["eval.cost_yuan"] == pytest.approx(
        (50_000 * 10 + 10_000 * 50) / 1e6)
    assert result.reason.startswith("evaluation_file_missing; no metered usage")


def test_evaluator_case_timeout_bills_burned_cost(tmp_path):
    """Watchdog-killed case: usage was metered before the kill — the
    burned money and a wrong-answer accuracy both join the aggregates."""
    evaluation = {
        "status": "ok", "case_id": "c1", "case_kind": "mcq",
        "accuracy": 1, "total_tokens": 125,
        "reason": "mcq_letter_match: pred=D golden=D",
    }
    tmp_path.joinpath("evaluation.json").write_text(json.dumps(evaluation))
    tmp_path.joinpath("rollout.json").write_text(json.dumps(
        {"elapsed_seconds": 2000.0,
         "errors": ["case_timeout_1800s"]}))
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases", cost_baseline_mode="relative",
        token_budget=250, cost_weight=0.5,
    )
    result = evaluator._read_evaluation(str(tmp_path / "evaluation.json"), "c1")
    assert result.score == 0.0
    assert result.reason.startswith("case_timeout_1800s")
    assert result.metrics["eval.case_timeout"] == 1.0
    assert result.metrics["eval.accuracy"] == 0.0
    # 125 tokens as fresh input at ¥10/M.
    assert result.metrics["eval.cost_yuan"] == pytest.approx(125 * 10 / 1e6)


def test_system_run_batch_requires_tmp_dir():
    import asyncio

    from antomnievo.model.candidate_data import CandidateMeta

    system = ContextOptSystem(

    )
    meta = CandidateMeta(candidate_id="cand-1", artifact_dir="/tmp")
    with pytest.raises(ValueError, match="tmp_dir"):
        asyncio.run(system.run_batch(meta, []))


def test_cost_in_yuan_ignores_cache_entirely():
    """Cache tokens are EXCLUDED from the cost model: the cache hit ratio is
    run-environment luck (server restarts wipe it; identical policies
    measure differently), so every prompt token bills flat at the input
    price and the money depends only on the prompt volume the policy
    forwards plus its output. The cache argument is accepted-and-ignored
    (usage records carry it), keeping the signature stable."""
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases", cost_baseline_mode="relative",
    )
    # Real record shape from the 12-01 official splits: input=147,270
    # (inclusive), cached=130,688 (89% cache hit), output=26.
    cost = evaluator.cost_in_yuan(147_270, 26, 130_688)
    assert cost == pytest.approx((147_270 * 10 + 26 * 50) / 1_000_000)
    # cache_read must not move the number at all
    assert evaluator.cost_in_yuan(147_270, 26, 0) == pytest.approx(cost)
    assert evaluator.cost_in_yuan(1_000_000, 0, 0) == pytest.approx(10.0)
    assert evaluator.cost_in_yuan(1_000_000, 0, 1_000_000) == pytest.approx(10.0)


def test_cost_penalty_through_zero_shape():
    """Linear FROM ZERO against the case baseline; saturates to 1.0 at
    over_ratio x baseline (the hard over-line). Baseline parity costs
    weight/over_ratio, not weight — every yuan saved is equal credit."""
    evaluator = ContextOptEvaluator(
        agentbase_python="python", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/cases", cost_baseline_mode="relative",
        cost_weight=0.5,
        over_ratio=2.0,  # pinned: tests the shape, not the default
    )
    B = 10.0
    assert evaluator.cost_penalty(0.0, B) == 0.0
    assert evaluator.cost_penalty(B, B) == pytest.approx(0.5 / 2)      # parity pays weight/over_ratio
    assert evaluator.cost_penalty(1.5 * B, B) == pytest.approx(0.5 * 1.5 / 2)
    assert evaluator.cost_penalty(2.0 * B, B) == 1.0                    # over-line reached -> 0 score
    assert evaluator.cost_penalty(5.0 * B, B) == 1.0                   # saturated
    # Monotonic non-decreasing over the whole range (score is 1 - p).
    values = [evaluator.cost_penalty(r / 20 * B, B) for r in range(0, 41)]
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


def test_case_hard_timeout_single_sourced():
    """No hardcoded 1800 in the rollout layer: the watchdog is OFF unless
    the caller threads the scorer's time_zero_seconds through, and when set
    it lands on the generate.py command line for BOTH batch and single-case
    builders (the runtime kill line must equal the scoring zero line)."""
    base = dict(
        agentbase_python="py", scripts_dir="/s", version="ws_draft_1",
        artifact_dir="/a", workspace="/w", metadata_stub_port=18958,
        request_timeout=600,
    )
    # default: disabled — the harness imposes no scoring policy on its own
    for build in (ContextOptSystem._build_generate_cmd,
                  ContextOptSystem._build_generate_batch_cmd):
        kwargs = dict(base)
        if build is ContextOptSystem._build_generate_batch_cmd:
            kwargs.update(case_ids=["c1"], concurrency=1)
        else:
            kwargs.update(case_id="c1")
        assert "--case-hard-timeout" not in build(**kwargs)
    # threaded through: both builders stamp the same value on the cmdline
    single = ContextOptSystem._build_generate_cmd(case_hard_timeout=1800, **base, case_id="c1")
    batch = ContextOptSystem._build_generate_batch_cmd(case_hard_timeout=1800, **base, case_ids=["c1"], concurrency=1)
    for cmd in (single, batch):
        assert cmd[cmd.index("--case-hard-timeout") + 1] == "1800"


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


def test_concurrent_run_batches_run_in_parallel(tmp_path, monkeypatch):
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
        import antomnievo.system.ctxopt.ctxopt_system as _m
        monkeypatch.setattr(_m, "artifact_instruction_violation", lambda d: None)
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


def test_total_concurrency_pool_caps_stacked_batches(tmp_path, monkeypatch):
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
        import antomnievo.system.ctxopt.ctxopt_system as _m
        monkeypatch.setattr(_m, "artifact_instruction_violation", lambda d: None)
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


def test_time_penalty_absolute_guard():
    """Time term = ABSOLUTE guard, no baseline/metadata: free below 900s
    (normal-policy spread 12-615s fits with headroom), then linear to a
    zero score at 1800s. Pathological slowpokes (measured p90=2122s,
    max=3079s) pay; no noise coupling whatsoever."""
    from antomnievo.evaluator.ctxopt.ctxopt_evaluator import ContextOptEvaluator

    ev = ContextOptEvaluator()
    # Dead zone: everything a normal policy does is invisible.
    for t in (0, 12, 66, 215, 543, 615, 899, 900):
        assert ev.time_penalty(t) == 0.0
    # Ramp: just past 900s pays time_weight, linear to 1.0 at 1800s.
    assert ev.time_penalty(901) > 0.0
    mid = ev.time_penalty(1350)
    assert mid == ev.time_weight + (1 - ev.time_weight) * 0.5
    assert ev.time_penalty(1500) > mid
    assert ev.time_penalty(1800) == 1.0
    assert ev.time_penalty(3079) == 1.0
    assert ev.time_penalty(1e9) == 1.0
    # weight=0 disables the axis cleanly
    ev0 = ContextOptEvaluator(time_weight=0.0)
    assert ev0.time_penalty(1e9) == 0.0


def test_baseline_elapsed_table(tmp_path):
    """The anchor is per-case from the split metadata, complexity-invariant
    by construction; unknown cases / no splits fall back to None."""
    import json as _json
    from antomnievo.evaluator.ctxopt.ctxopt_evaluator import ContextOptEvaluator

    d = tmp_path / "splits"; d.mkdir()
    (d / "train.json").write_text(_json.dumps([
        {"case_id": "c1", "elapsed_seconds": 100.0},
        {"case_id": "c2", "elapsed_seconds": 300.0},
    ]))
    (d / "test.json").write_text(_json.dumps([{"case_id": "c3", "elapsed_seconds": 50.0}]))
    ev = ContextOptEvaluator(splits_dir=str(d))
    assert ev.baseline_elapsed("c1") == 100.0
    assert ev.baseline_elapsed("c3") == 50.0            # union across splits
    assert ev.baseline_elapsed("missing") is None
    ev2 = ContextOptEvaluator(splits_dir=str(tmp_path / "nowhere"))
    assert ev2.baseline_elapsed("c1") is None            # graceful when splits missing


def test_artifact_instruction_violation(tmp_path):
    """Preflight mirrors agentbase's hard 4KB inline-instruction cap
    (MAX_INLINE_INSTRUCTION_BYTES). A reflection-bloated instruction is
    rejected BEFORE any rollout work — with a reason the proposer will
    read in the generate_failure span — instead of dying as a black-box
    batch crash plus 10 serial reruns."""
    from antomnievo.system.ctxopt.ctxopt_system import artifact_instruction_violation

    # 基线产物通过
    assert artifact_instruction_violation("tasks/ctxopt-base") is None
    # 刚好压线: 4096 字节 = 合法
    ok = tmp_path / "ok"; ok.mkdir()
    (ok / "policy.json").write_text(json.dumps(
        {"compress_instruction": "x" * 4092}))
    assert artifact_instruction_violation(str(ok)) is None  # 4092 ascii bytes + json 框架内联后仍<cap
    # 8K 时代: 5000 字节(昨天被 4K 线误杀的量级)现在合法
    five_k = tmp_path / "five_k"; five_k.mkdir()
    (five_k / "policy.json").write_text(json.dumps(
        {"compress_instruction": "y" * 5000}))
    assert artifact_instruction_violation(str(five_k)) is None
    # 超线(>8K): 拒 + 死因信息带字节数与修复建议
    bad = tmp_path / "bad"; bad.mkdir()
    (bad / "policy.json").write_text(json.dumps(
        {"compress_instruction": "y" * 9000}))
    v = artifact_instruction_violation(str(bad))
    assert v is not None
    reason, detail = v
    assert reason == "invalid_instruction"
    assert "5000 bytes" in detail or "exceeding" in detail
    # 损坏的 policy.json 同样给出可读死因
    ugly = tmp_path / "ugly"; ugly.mkdir()
    (ugly / "policy.json").write_text("not json{")
    v2 = artifact_instruction_violation(str(ugly))
    assert v2 is not None and v2[0] == "invalid_policy_json"
    # 冻结键:keep_max_turn / enable_history_turns 出现且取值与冻结值不同 → 拒
    frozen_bad = tmp_path / "frozen_bad"; frozen_bad.mkdir()
    (frozen_bad / "policy.json").write_text(json.dumps(
        {"compress_instruction": "ok", "keep_max_turn": 3}))
    vf = artifact_instruction_violation(str(frozen_bad))
    assert vf is not None and vf[0] == "frozen_key_mutation" and "keep_max_turn" in vf[1]
    hist_bad = tmp_path / "hist_bad"; hist_bad.mkdir()
    (hist_bad / "policy.json").write_text(json.dumps(
        {"compress_instruction": "ok", "keep_max_turn": 1, "enable_history_turns": False}))
    vh = artifact_instruction_violation(str(hist_bad))
    assert vh is not None and vh[0] == "frozen_key_mutation" and "enable_history_turns" in vh[1]
    # 冻结键取正确值 / 完全省略 → 放行
    frozen_ok = tmp_path / "frozen_ok"; frozen_ok.mkdir()
    (frozen_ok / "policy.json").write_text(json.dumps(
        {"compress_instruction": "ok", "keep_max_turn": 1, "enable_history_turns": True}))
    assert artifact_instruction_violation(str(frozen_ok)) is None


def test_evaluator_case_timeout_scores_zero_with_reason(tmp_path):
    """A case killed by generate.py's hard watchdog (1800s default,
    mirroring time_zero_seconds) lands as a complete zero-score record
    with an explicit timeout reason — distinguishable from a wrong
    answer and from a vanished rollout."""
    import pathlib
    eval_dir = tmp_path / "lb2-x"
    eval_dir.mkdir()
    (eval_dir / "evaluation.json").write_text(json.dumps({
        "status": "ok", "case_id": "lb2-x", "case_kind": "mcq",
        "accuracy": 0, "reason": "mcq_invalid_output: empty",
    }))
    (eval_dir / "rollout.json").write_text(json.dumps({
        "case_id": "lb2-x", "content": "", "elapsed_seconds": 1802.4,
        "errors": ["case_timeout_1800s"],
    }))
    ev = ContextOptEvaluator(
        agentbase_python="p", scripts_dir="/tmp", agentbase_root="/tmp",
        cases="/tmp/c", splits_dir=str(tmp_path / "no-splits"),
    )
    result = ev._read_evaluation(str(eval_dir / "evaluation.json"), "lb2-x")
    assert result.score == 0.0
    assert "case_timeout_1800s" in result.reason
    assert "watchdog" in result.reason
    assert result.metrics["eval.case_timeout"] == 1.0
    assert result.metrics["eval.elapsed_seconds"] == 1802.4
