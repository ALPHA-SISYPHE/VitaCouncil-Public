"""Only stop identical clinical checks in consecutive model responses. Preserve every receipt."""
import json

import pytest

from agents.live_runtime import run_model_tool_loop
from core.model_client import install_manager
from core.schemas import BlackboardContext, UserHealthProfile
from tests.test_live_runtime import NativeCompletion, NativeSyntheticManager, native_call

CHECK = "validate_health_observations"
TOOLS = [{"name": CHECK, "parameters": {"type": "object", "properties": {
    "observations": {"type": "array", "items": {"type": "integer"}}},
    "required": ["observations"], "additionalProperties": False}}]


def run(monkeypatch, sequence, *, native=False, checked=True, changing=False):
    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1" if native else "0")
    responses = []
    for i, batch in enumerate(sequence):
        if isinstance(batch, str):
            responses.append(NativeCompletion(batch))
            continue
        args = [{"observations": [v]} for v in batch]
        if native:
            calls = [native_call(f"call{i}-{j}", CHECK, json.dumps(a)) for j, a in enumerate(args)]
            responses.append(NativeCompletion(tool_calls=calls))
        else:
            assert len(args) == 1
            responses.append(NativeCompletion(json.dumps({"tool": CHECK, "arguments": args[0]})))
    manager = NativeSyntheticManager(responses)
    count = 0

    def execute(name, args):
        nonlocal count
        count += 1
        return {"status": "checked" if checked else "no_verified_observations",
                "version": count if changing else 1, "findings": [{"flag": "sample"}] if checked else [],
                "rejected": [] if checked else ["引文不符"]}

    with install_manager(manager):
        result = run_model_tool_loop(UserHealthProfile(raw_text="核对这次的资料"), BlackboardContext(),
                                     skill="test", expert_id="risk_auditor", tools=TOOLS, execute=execute,
                                     fallback="尚未核准", max_calls=8)
    return result, manager.messages if native else manager.text_messages


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("checked", [False, True])
def test_identical_observations_cost_at_most_four_requests_and_get_one_reminder(monkeypatch, native, checked):
    (answer, trace, warnings), messages = run(monkeypatch, [[1]] * 8, native=native, checked=checked)
    assert len(messages) == 4 and answer == "尚未核准"
    assert len([item for item in trace if item["kind"] == "tool_call"]) == 4
    assert sum("连续两次" in m["content"] for m in messages[2] if m["role"] == "system") == 1
    assert len(warnings) == 1 and "提前收口" in warnings[0]
    assert ("已有成功产物" in warnings[0]) is checked


@pytest.mark.parametrize("native", [False, True])
def test_evidence_changes_are_not_counted_as_repeats(monkeypatch, native):
    (answer, _, warnings), msgs = run(monkeypatch, [[1], [1], [1], [2], [2], "已重新核对。"], native=native)
    assert len(msgs) == 6 and not warnings and answer == "已重新核对。"
    (answer, _, warnings), msgs = run(monkeypatch, [[1]] * 5 + ["已核对。"], native=native, changing=True)
    assert len(msgs) == 6 and not warnings and answer == "已核对。"


def test_repeated_items_in_one_parallel_batch_are_not_four_separate_decisions(monkeypatch):
    (answer, trace, warnings), msgs = run(monkeypatch, [[1, 1, 1, 1], [1], "结束核对。"], native=True)
    assert len(msgs) == 3 and not warnings and answer == "结束核对。"
    assert len([item for item in trace if item["kind"] == "tool_call"]) == 5
    assert not any("连续两次" in m["content"] for m in msgs[-1] if m["role"] == "system")
