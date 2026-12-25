"""Recover known token counts when Claude's terminal result is absent or partial."""

import json

from antomnievo.common.utils.trajectory_parser import parse_stream_json
from antomnievo.model.usage_stats import UsageStats


def assistant(msg_id=None, **usage):
    message = {"content": [], "usage": usage}
    if msg_id is not None:
        message["id"] = msg_id
    return {"type": "assistant", "message": message}


def parse(*events):
    return parse_stream_json(iter(json.dumps(event) for event in events))[1]


def test_partial_usage_deduplicates_by_message_id():
    assert parse(
        assistant("a", input_tokens=10, output_tokens=1, cache_creation_input_tokens=3),
        assistant("a", input_tokens=10, output_tokens=5),
        assistant("a", output_tokens=2, cache_read_input_tokens=8),
        assistant("b", input_tokens=20, output_tokens=4, cache_creation_input_tokens=2),
        assistant("b", input_tokens=20, output_tokens=4, cache_creation_input_tokens=2),
    ) == UsageStats(
        input_tokens=30, output_tokens=9, cache_creation_input_tokens=5, cache_read_input_tokens=8,
    )


def test_authoritative_result_overrides_partial_counters_even_if_zero():
    assert parse(
        assistant("a", input_tokens=50, output_tokens=30, cache_creation_input_tokens=10, cache_read_input_tokens=5),
        {"type": "result", "usage": {
            "input_tokens": 40, "output_tokens": 20, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 2,
        }},
    ) == UsageStats(input_tokens=40, output_tokens=20, cache_read_input_tokens=2)


def test_partial_terminal_usage_preserves_available_assistant_counters():
    assert parse(
        assistant("a", input_tokens=10, output_tokens=20, cache_read_input_tokens=30),
        {"type": "result", "usage": {"input_tokens": 8, "output_tokens": None}},
    ) == UsageStats(input_tokens=8, output_tokens=20, cache_read_input_tokens=30)


def test_missing_or_invalid_message_id_is_not_assumed_unique():
    assert parse(
        assistant(input_tokens=5, output_tokens=1),
        assistant(input_tokens=5, output_tokens=4),
        assistant("known", input_tokens=5, output_tokens=4),
        assistant("known_2", input_tokens=2, output_tokens=1),
        assistant(3, input_tokens=5, output_tokens=6),
    ) == UsageStats(input_tokens=7, output_tokens=6)


def test_only_anonymous_usage_retains_observed_lower_bound():
    assert parse(
        assistant(input_tokens=10, output_tokens=3),
        assistant(input_tokens=10, output_tokens=4),
        assistant(input_tokens=7, cache_read_input_tokens=2),
    ) == UsageStats(input_tokens=10, output_tokens=4, cache_read_input_tokens=2)


def test_invalid_values_and_unknown_usage_fields_do_not_invent_tokens():
    assert parse(
        assistant("a", input_tokens=-1, output_tokens="5", cache_creation_input_tokens=True),
        assistant("b", input_tokens=None, cache_read_input_tokens=1.5, unrelated=99),
        {"type": "result", "usage": {}},
    ) == UsageStats()


def test_malformed_later_events_do_not_discard_earlier_known_usage():
    raw = [
        json.dumps(assistant("a", input_tokens=42, output_tokens=7)),
        '{"type":"assistant","message":null}',
        '{"type":"assistant","message":{"id":"a","usage":{"output_tokens":9},"content":null}}',
        '{"type":"user","message":{"content":[null]}}',
        '{"type":"result",',
    ]
    _, stats = parse_stream_json(raw)
    assert stats == UsageStats(input_tokens=42, output_tokens=9)
