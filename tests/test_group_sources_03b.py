"""Archived and live cards share the same public attribution rules."""
import pytest

from core.group_thread import _source, group_thread


@pytest.mark.parametrize("trace,body,expected", [
    (None, "核过了。", "tool"),
    ([], "核过了。", "tool"),
    ([{"kind": "call"}], "核过了。", "tool"),
    ([{"kind": "answer", "text": ""}], "核过了。", "tool"),
    ([{"kind": "answer", "text": "核过了。", "source": "verified_receipt"}], "核过了。", "tool"),
    ([{"kind": "answer", "text": "核过了。"}], "核过了。下文不是原话。", "tool"),
    ([{"kind": "answer", "text": "核过了。"}], "核过了。\n\n> **餐单核对记录**\n>\n> 1 餐", "expert"),
    ([{"kind": "answer", "text": "核过了。"}], "核过了。", "expert"),
])
def test_trace_requires_an_actual_answer_not_a_spent_call(trace, body, expected):
    row = dict(expert_id="nutritionist", token_usage={"llm_calls": 1}, chat_message=body)
    assert _source(row, {}, dict(tool_trace=trace)) == expected
    assert _source(dict(row, token_usage={"llm_calls": 0}), {}, dict(tool_trace=trace)) == "review"


@pytest.mark.parametrize("body,blocked", [
    ("诊断为糖尿病。", True), ("不能诊断为糖尿病。", False),
])
def test_group_projection_applies_the_same_claim_check_to_the_original(body, blocked):
    row = dict(artifact_id="x", expert_id="risk_auditor", artifact_version=1, message_source="expert",
               token_usage={"llm_calls": 1}, chat_message=body, structured_artifact={})
    state = dict(status="completed", entry_profile={"coordinator": True, "interactive": True},
                 artifacts=[row], events=[dict(type="expert_message", payload=row)])
    card = group_thread(state)["cards"]["x"]
    assert bool(card.get("blocked")) is blocked
    assert (card["status"] == "held") is blocked
