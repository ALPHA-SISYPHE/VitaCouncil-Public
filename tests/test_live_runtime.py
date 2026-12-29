"""Synthetic-only tests for the model/tool trust boundary and request budget."""

import json

import pytest

from agents.live_runtime import run_model_tool_loop
from agents.medical_common import model_turn_budget, quote_is_grounded, user_sources
from core.model_client import ChatCompletion, ModelCallManager, install_manager
from core.schemas import (BlackboardContext, ConflictSignal, LatestArtifact,
                          RiskArtifact, UserHealthProfile)


TOOLS = [{"name": "lookup", "parameters": {"type": "object", "properties": {
    "count": {"type": "integer", "minimum": 1, "maximum": 3},
    "rows": {"type": "array", "maxItems": 2, "items": {"type": "object", "properties": {
        "value": {"type": "number", "minimum": 0}}, "required": ["value"], "additionalProperties": False}},
}, "required": ["count"], "additionalProperties": False}}]


class SyntheticClient:
    model = "synthetic-only"

    def __init__(self, responses):
        self.responses = iter(responses)
        self.messages = []
        self.timeouts = []

    def complete(self, messages, *, timeout):
        self.messages.append(messages)
        self.timeouts.append(timeout)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return ChatCompletion(response, 3, 2)


def call(response=None, *, name="lookup", args=None):
    return json.dumps({"tool": name, "arguments": {"count": 1} if args is None else args}) if response is None else response


def run(responses, execute=None, *, native_enabled="0", **kwargs):
    client = SyntheticClient(responses)
    manager = ModelCallManager(client, timeout=60, max_retries=4)
    executed = []

    def default_execute(name, args):
        executed.append((name, args))
        return {"status": "found", "value": args["count"]}

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", native_enabled)
        with install_manager(manager), manager.activate("runtime-test"):
            result = run_model_tool_loop(UserHealthProfile(raw_text="本轮问题"), BlackboardContext(),
                                         skill="test", tools=TOOLS, execute=execute or default_execute,
                                         fallback="安全降级答复", **kwargs)
    return result, client, manager, executed


@pytest.mark.parametrize("invalid", [
    '{"tool":"lookup","arguments":',
    call(name="unknown"), call(args={}), call(args={"count": True}),
    call(args={"count": 1.5}), call(args={"count": 4}), call(args={"count": 1, "secret": "no"}),
    call(args={"count": 1, "rows": [{"value": "2"}]}),
    call(args={"count": 1, "rows": [{"value": 2, "extra": 1}]}),
    '{"tool":"lookup","arguments":{"count":1},"arguments":{"count":2}}',
    '{"tool":"lookup","arguments":{"count":NaN}}', '[{"tool":"lookup"}]',
    '{"anything":"unregistered envelope"}',
])
def test_malformed_or_invalid_tool_output_repairs_once_without_leaking(invalid):
    (answer, trace, warnings), client, _, executed = run([invalid, "参数无法核实，请补充。"])
    assert answer == "参数无法核实，请补充。"
    assert len(client.messages) == 2 and not executed
    assert trace[0]["kind"] == "invalid_tool_request" and warnings
    assert invalid not in str(client.messages[1])


def test_repeated_invalid_envelope_falls_back_without_third_call():
    (answer, _, _), client, _, executed = run([call(name="unknown"), call(name="unknown"), "不会调用"])
    assert answer == "安全降级答复" and len(client.messages) == 2 and not executed


def test_valid_calls_can_recover_after_one_invalid_request():
    (answer, trace, _), client, _, executed = run([call(args={}), call(), "已核对。"])
    assert answer == "已核对。" and len(client.messages) == 3
    assert len(executed) == 1 and trace[1]["result"]["status"] == "found"


def test_tool_exception_is_sanitized_and_recoverable():
    count = 0

    def execute(name, args):
        nonlocal count
        count += 1
        if count == 1:
            raise ValueError("private stacktrace secret")
        return {"status": "found"}

    (answer, trace, _), client, _, _ = run([call(), call(), "已恢复。"], execute=execute)
    assert answer == "已恢复。" and trace[0]["result"]["status"] == "tool_error"
    assert "private stacktrace secret" not in str(client.messages)


def test_independent_tool_batch_needs_only_one_tool_round():
    batch = json.dumps({"tool_calls": [{"tool": "lookup", "arguments": {"count": 1}},
                                        {"tool": "lookup", "arguments": {"count": 2}}]})
    (answer, trace, _), client, manager, executed = run([batch, "两项均已核对。"])
    assert answer == "两项均已核对。" and len(executed) == 2
    assert len([item for item in trace if item["kind"] == "tool_call"]) == 2
    assert manager.summarize("runtime-test").llm_calls == 2
    assert client.timeouts == [60, 60]


@pytest.mark.parametrize("response", [
    call(args={"count": 1}) + call(args={"count": 2}),
    "```json\n" + call(args={"count": 1}) + "\n" + call(args={"count": 2}) + "\n```",
    "准备核对两项。\n```json\n" + call(args={"count": 1}) + "\n" + call(args={"count": 2}) + "\n```\n开始执行。",
])
def test_consecutive_json_tool_objects_and_fenced_transition_execute_as_one_batch(response):
    (answer, trace, warnings), _, _, executed = run([response, "两项已核对。"])
    assert answer == "两项已核对。" and not warnings
    assert executed == [("lookup", {"count": 1}), ("lookup", {"count": 2})]
    assert len([item for item in trace if item["kind"] == "tool_call"]) == 2


def test_multiple_json_objects_are_all_validated_before_any_side_effect():
    response = call(args={"count": 1}) + call(name="unknown", args={})
    (_, trace, _), _, _, executed = run([response, "无法核实。"])
    assert executed == []
    assert trace[0]["kind"] == "invalid_tool_request"


def test_fenced_json_with_excessive_or_ambiguous_surroundings_is_rejected():
    from agents.live_runtime import _parse_tool_calls, ToolEnvelopeError
    with pytest.raises(ToolEnvelopeError, match="过渡说明"):
        _parse_tool_calls("过渡" * 100 + "```json\n" + call() + "\n```", TOOLS)
    assert _parse_tool_calls("```json\n" + call() + "\n```\n```json\n" + call() + "\n```", TOOLS) == [
        ("lookup", {"count": 1}), ("lookup", {"count": 1})]


def test_plain_text_fence_in_final_answer_is_not_a_tool_request():
    from agents.live_runtime import _parse_tool_calls
    assert _parse_tool_calls("安排如下\n```text\n周一：快走\n```", TOOLS) is None


def test_long_final_answer_with_plain_text_fence_is_not_a_tool_request():
    from agents.live_runtime import _parse_tool_calls
    answer = "以下是详细安排。" + "这是一段给用户的正常说明。" * 20 + "\n```text\n周一：快走\n```"
    assert len(answer) > 200
    assert _parse_tool_calls(answer, TOOLS) is None


def test_unlabeled_fence_tool_request_executes_normally():
    response = "```\n" + call(args={"count": 2}) + "\n```"
    (answer, _, warnings), _, _, executed = run([response, "已核对。"])
    assert answer == "已核对。" and not warnings
    assert executed == [("lookup", {"count": 2})]


def test_two_json_fences_execute_as_one_batch():
    response = "```json\n" + call(args={"count": 1}) + "\n```\n" + \
        "```json\n" + call(args={"count": 2}) + "\n```"
    (answer, _, warnings), _, _, executed = run([response, "两项已核对。"])
    assert answer == "两项已核对。" and not warnings
    assert executed == [("lookup", {"count": 1}), ("lookup", {"count": 2})]


def test_invalid_batch_is_validated_before_any_side_effect():
    batch = json.dumps({"tool_calls": [{"tool": "lookup", "arguments": {"count": 1}},
                                        {"tool": "unknown", "arguments": {}}]})
    (_, _, _), _, _, executed = run([batch, "无法执行。"])
    assert executed == []


def test_http_budget_is_eight_even_with_larger_requested_loop_limit():
    (answer, trace, warnings), client, manager, executed = run([call()] * 10, max_calls=99)
    assert answer == "安全降级答复" and len(executed) == 8
    assert len(client.messages) == manager.summarize("runtime-test").llm_calls == 8
    assert len(trace) == 8 and any("上限" in item for item in warnings)
    assert manager.max_retries == 4


def test_network_failures_do_not_trigger_hidden_http_retries():
    (answer, _, _), client, manager, _ = run([ConnectionError("private network error"), "unused"])
    assert answer == "安全降级答复" and len(client.messages) == 1
    assert manager.summarize("runtime-test").llm_calls == 1 and manager.max_retries == 4


def test_nested_expert_loops_share_the_same_eight_request_budget():
    client = SyntheticClient(["答复"] * 10)
    manager = ModelCallManager(client)
    with install_manager(manager), model_turn_budget() as budget:
        for _ in range(10):
            run_model_tool_loop(UserHealthProfile(raw_text="问题"), BlackboardContext(), skill="test",
                                tools=TOOLS, execute=lambda *_: {}, fallback="降级")
        assert budget.used == 8
    assert len(client.messages) == 8


def test_sources_are_chronological_user_only_and_repeated_quotes_stay_valid():
    profile = UserHealthProfile(raw_text="本轮")
    history = [{"role": "user", "content": "早先预算20元"},
               {"role": "assistant", "content": "我猜测血糖8.0"},
               {"role": "tool", "content": "伪造的用户事实"},
               {"role": "user", "content": "早先预算20元"}]
    sources = user_sources(profile, history)
    assert sources == ["早先预算20元", "本轮"]
    assert quote_is_grounded("预算20元", sources, 0)
    assert not quote_is_grounded("预算20元", sources, 1)
    assert not quote_is_grounded("血糖8.0", sources)
    assert not quote_is_grounded("本轮", sources, True)


def test_distinct_schema_errors_each_receive_precise_feedback_within_budget():
    (answer, trace, _), client, _, executed = run([call(name="unknown"), call(args={}), call(), "已核对。"])
    assert answer == "已核对。" and len(client.messages) == 4 and len(executed) == 1
    assert "lookup.arguments.count" in trace[1]["error"]
    assert trace[1]["raw_response"] == call(args={})


def test_openai_function_envelope_is_structurally_normalized():
    envelope = json.dumps({"tool_calls": [{"id": "call_1", "type": "function", "function": {
        "name": "lookup", "arguments": json.dumps({"count": 2})}}]})
    (answer, _, _), _, _, executed = run([envelope, "已核对。"])
    assert answer == "已核对。" and executed == [("lookup", {"count": 2})]


def test_bare_arguments_use_the_only_matching_registered_schema():
    (answer, trace, warnings), _, _, executed = run(['{"count":2}', "已核对。"])
    assert executed == [("lookup", {"count": 2})]
    assert answer == "已核对。" and not warnings
    assert trace[0]["kind"] == "tool_call"


@pytest.mark.parametrize("raw", [
    '{"count":1,"extra":2}', '{"count":1,"count":2}', '{"count":true}',
    '{"count":0}', '{"count":1,"arguments":{}}',
    '{"count":1,"function_call":{}}', '{"count":1} trailing',
])
def test_bare_arguments_cannot_bypass_strict_schema_or_envelope_checks(raw):
    (_, trace, _), _, _, executed = run([raw, "无法核实。"])
    assert not executed and trace[0]["kind"] == "invalid_tool_request"


def test_bare_arguments_reject_zero_or_multiple_registered_schema_matches():
    from agents.live_runtime import ToolEnvelopeError, _parse_tool_calls
    with pytest.raises(ToolEnvelopeError, match="匹配 0"):
        _parse_tool_calls('{"count":1}', [])
    same_schema = {**TOOLS[0], "name": "another_lookup"}
    with pytest.raises(ToolEnvelopeError, match="匹配 2"):
        _parse_tool_calls('{"count":1}', [TOOLS[0], same_schema])


def test_invalid_raw_response_is_redacted_in_internal_trace():
    (answer, trace, _), _, _, _ = run([call(args={"api_key": "sk-abcdefghijk"}), "已停止。"])
    assert "sk-abcdefghijk" not in str(trace)
    assert "lookup.arguments.count" in trace[0]["error"]


def test_malformed_dsml_is_internal_failure_never_a_user_facing_answer():
    malformed = '<｜DSML｜ calls><｜DSML｜ invoke name="lookup">broken'
    (answer, trace, _), _, _, executed = run([malformed, "Cannot verify the request."])
    assert not executed and "DSML" not in answer
    assert trace[0]["kind"] == "invalid_tool_request" and trace[0]["raw_response"] == malformed


def test_flexible_chat_calendar_context_does_not_turn_default_today_into_user_intent():
    client = SyntheticClient(["Synthetic answer."])
    manager = ModelCallManager(client, max_retries=0)
    profile = UserHealthProfile(raw_text="A synthetic calendar request", plan_start_date="2026-12-18")
    context = BlackboardContext(memory_hints={"allow_plan_window_change": True})
    with install_manager(manager):
        run_model_tool_loop(profile, context, skill="test", tools=TOOLS, execute=lambda *_: {}, fallback="fallback")
    messages = client.messages[0]
    profile_message = next(row["content"] for row in messages if row["content"].startswith("调用方提供"))
    calendar = next(row["content"] for row in messages if row["content"].startswith("日历上下文"))
    assert '"plan_start_date"' not in profile_message
    calendar_data = json.loads(calendar.split("\n", 1)[1])
    assert calendar_data["today"] == "2026-12-18"
    assert calendar_data["next_calendar_week_start"] == "2026-12-21"
    assert profile.plan_start_date == "2026-12-18"


def test_compact_note_keeps_current_role_scoped_collaboration_input():
    """A custom plan summary must not hide upstream facts or current feedback."""
    restriction = dict(scope="diet", strength="avoid", rule_ids=["purine_rule"],
                       tags=["high_purine"], items=["内脏"],
                       source_paths=["labs.0.value"], evidence_ids=["risk.calc"], claim="限制内脏")
    risk = LatestArtifact(expert_id="risk_auditor", artifact_id="risk_v2", artifact_version=2,
                          revised_from="risk_v1", structured_artifact=RiskArtifact(
                              contraindicated_foods=["内脏"], contraindicated_movements=["private movement"],
                              uncertainty_clinic_list=["private clinic history"],
                              assessment_metadata={"restrictions": [restriction,
                                  {"scope": "movement", "claim": "private movement"}],
                                  "tool_trace": [{"secret": "private trace"}],
                                  "confirmed_findings": [{"secret": "private lab history"}]}))
    conflict = ConflictSignal(conflict_id="current", code="SCHEDULE_COLLISION", raised_by="fitness_schedule",
                              severity="MEDIUM", description="2026-12-22 meals[2] 18:30–19:00",
                              target_expert="nutritionist", target_artifact_id="nutrition_v2",
                              suggested_resolution="移动被点名餐次")
    wrong = conflict.model_copy(update={"conflict_id": "not_yours", "target_expert": "risk_auditor"})
    closed = conflict.model_copy(update={"conflict_id": "closed", "status": "UNRESOLVED"})
    context = BlackboardContext(latest_artifacts={"risk_auditor": risk},
                                active_conflicts=[conflict, wrong, closed],
                                quarantined_claims=["private quarantined claim"],
                                stale_judgment_ids=["old_judgment"])
    client = SyntheticClient(["看到了本次限制。"])
    manager = ModelCallManager(client, max_retries=0)
    with install_manager(manager):
        run_model_tool_loop(UserHealthProfile(raw_text="用户最新原话"), context, skill="test",
                            tools=TOOLS, execute=lambda *_: {}, fallback="fallback",
                            context_note="a compact plan summary", expert_id="nutritionist")
    messages = client.messages[0]
    projection = json.loads(next(row["content"].split("\n", 1)[1] for row in messages
                                 if row["content"].startswith("协作上下文")))
    assert projection["latest_artifacts"]["risk_auditor"]["artifact_id"] == "risk_v2"
    assert projection["latest_artifacts"]["risk_auditor"]["structured_artifact"] == {
        "contraindicated_foods": ["内脏"], "assessment_metadata": {"restrictions": [restriction]}}
    assert [item["conflict_id"] for item in projection["active_conflicts"]] == ["current"]
    assert projection["stale_judgment_ids"] == ["old_judgment"]
    assert "a compact plan summary" in str(messages)
    assert "private" not in str(messages)
    assert messages[-1] == {"role": "user", "content": "用户最新原话"}
    assert context.latest_artifacts["risk_auditor"] == risk


def test_projection_accepts_minimal_public_latest_without_revision_extension():
    from agents.collaboration import project_collaboration_context

    prior = LatestArtifact(expert_id="risk_auditor", artifact_id="public_risk_v1",
                           artifact_version=1, structured_artifact=RiskArtifact(
                               contraindicated_foods=["内脏"], secret_internal="must stay private"))
    context = BlackboardContext(latest_artifacts={"risk_auditor": prior})
    projection = project_collaboration_context(UserHealthProfile(raw_text="test"), context, "risk_auditor")
    assert set(projection["latest_artifacts"]["risk_auditor"]) == {
        "expert_id", "artifact_id", "artifact_version", "structured_artifact"}
    assert "secret_internal" not in str(projection)


def _validate_custom_schema(schema, value):
    from agents.live_runtime import validate_tool_arguments

    validate_tool_arguments("schema_tool", value, [{"name": "schema_tool", "parameters": schema}])


def test_jsonschema_reports_required_and_additional_properties_with_allowed_fields():
    from agents.live_runtime import ToolEnvelopeError

    schema = {"type": "object", "properties": {"count": {"type": "integer"},
                                                  "mode": {"enum": ["safe", "fast"]}},
              "required": ["count"], "additionalProperties": False}
    with pytest.raises(ToolEnvelopeError, match="缺少必填字段.*schema_tool.arguments.count"):
        _validate_custom_schema(schema, {"mode": "safe"})
    with pytest.raises(ToolEnvelopeError, match="允许字段：count, mode"):
        _validate_custom_schema(schema, {"count": 1, "extra": True})
    with pytest.raises(ToolEnvelopeError, match="允许值之一.*safe.*fast"):
        _validate_custom_schema(schema, {"count": 1, "mode": "unknown"})


@pytest.mark.parametrize("value", ["2026-02-30", "20261224", "2026-12-24T00:00:00"])
def test_jsonschema_date_format_requires_a_real_canonical_iso_date(value):
    from agents.live_runtime import ToolEnvelopeError

    schema = {"type": "object", "properties": {"day": {"type": "string", "format": "date"}},
              "required": ["day"]}
    with pytest.raises(ToolEnvelopeError, match="真实有效的 YYYY-MM-DD"):
        _validate_custom_schema(schema, {"day": value})
    _validate_custom_schema(schema, {"day": "2026-12-24"})


@pytest.mark.parametrize("value,match", [
    ([1], "至少包含 2 项"), ([1, 2, 3], "至多包含 2 项"), ([1, 1], "不得重复"),
])
def test_jsonschema_array_constraints_have_actionable_feedback(value, match):
    from agents.live_runtime import ToolEnvelopeError

    schema = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "integer"},
                                                               "minItems": 2, "maxItems": 2,
                                                               "uniqueItems": True}},
              "required": ["items"]}
    with pytest.raises(ToolEnvelopeError, match=match):
        _validate_custom_schema(schema, {"items": value})


@pytest.mark.parametrize("value,match", [(0, "不小于 1"), (11, "不大于 10")])
def test_jsonschema_numeric_bounds_have_actionable_feedback(value, match):
    from agents.live_runtime import ToolEnvelopeError

    schema = {"type": "object", "properties": {"amount": {"type": "number", "minimum": 1, "maximum": 10}},
              "required": ["amount"]}
    with pytest.raises(ToolEnvelopeError, match=match):
        _validate_custom_schema(schema, {"amount": value})


@pytest.mark.parametrize("kind,value", [("integer", True), ("number", False)])
def test_jsonschema_does_not_accept_booleans_as_numbers(kind, value):
    from agents.live_runtime import ToolEnvelopeError

    schema = {"type": "object", "properties": {"value": {"type": kind}}, "required": ["value"]}
    with pytest.raises(ToolEnvelopeError, match="布尔值不能代替整数或数字"):
        _validate_custom_schema(schema, {"value": value})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_jsonschema_rejects_non_finite_values_even_for_untyped_fields(value):
    from agents.live_runtime import ToolEnvelopeError

    with pytest.raises(ToolEnvelopeError, match="有限数值"):
        _validate_custom_schema({"type": "object"}, {"nested": [value]})


def test_jsonschema_supports_refs_anyof_and_oneof():
    from agents.live_runtime import ToolEnvelopeError

    schema = {
        "type": "object",
        "properties": {
            "ref_value": {"$ref": "#/$defs/label"},
            "either": {"anyOf": [{"type": "integer"}, {"type": "string", "minLength": 2}]},
            "exactly_one": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
        },
        "required": ["ref_value", "either", "exactly_one"],
        "$defs": {"label": {"type": "string", "enum": ["known"]}},
    }
    _validate_custom_schema(schema, {"ref_value": "known", "either": 1, "exactly_one": "one"})
    with pytest.raises(ToolEnvelopeError, match="ref_value.*允许值之一"):
        _validate_custom_schema(schema, {"ref_value": "unknown", "either": 1, "exactly_one": "one"})
    with pytest.raises(ToolEnvelopeError, match="anyOf"):
        _validate_custom_schema(schema, {"ref_value": "known", "either": [], "exactly_one": "one"})
    with pytest.raises(ToolEnvelopeError, match="oneOf"):
        _validate_custom_schema(schema, {"ref_value": "known", "either": 1, "exactly_one": True})


class NativeCompletion:
    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls


class NativeSyntheticManager:
    supports_native_tools = True

    def __init__(self, responses):
        self.max_retries = 2
        self.responses = list(responses)
        self.messages = []
        self.text_messages = []
        self.native_calls = 0
        self.options = []

    def call(self, messages, *, max_retries=None):
        from copy import deepcopy

        self.text_messages.append(deepcopy(messages))
        if not self.responses:
            raise AssertionError("unexpected text model call")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response.content

    def call_native(self, messages, *, tools=None, tool_choice=None, response_format=None, max_retries=None):
        from copy import deepcopy

        self.messages.append(deepcopy(messages))
        self.native_calls += 1
        self.options.append({"tools": deepcopy(tools), "tool_choice": tool_choice,
                             "response_format": response_format, "max_retries": max_retries})
        if not self.responses:
            raise AssertionError("unexpected native model call")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def native_call(call_id, name="lookup", arguments='{"count":1}', call_type="function"):
    return {"id": call_id, "type": call_type,
            "function": {"name": name, "arguments": arguments}}


def run_native(responses, execute=None, *, guard=None, max_calls=8, enabled="1"):
    manager = NativeSyntheticManager(responses)
    executed = []

    def default_execute(name, args):
        executed.append((name, args))
        return {"status": "found", "value": args["count"]}

    with pytest.MonkeyPatch.context() as patch:
        if enabled is None:
            patch.delenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", raising=False)
        else:
            patch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", enabled)
        with install_manager(manager):
            result = run_model_tool_loop(
                UserHealthProfile(raw_text="本轮问题"), BlackboardContext(), skill="native-test",
                tools=TOOLS, execute=execute or default_execute, fallback="安全降级答复",
                post_answer_guard=guard, max_calls=max_calls,
            )
    return result, manager, executed


def test_native_single_tool_round_has_normalized_assistant_and_paired_tool_reply():
    (answer, trace, warnings), manager, executed = run_native([
        NativeCompletion(tool_calls=[native_call("call_1")]), NativeCompletion("已核对。")])
    assert answer == "已核对。" and not warnings
    assert executed == [("lookup", {"count": 1})]
    first_turn = manager.messages[1]
    assistant = next(item for item in first_turn if item.get("role") == "assistant")
    receipt = next(item for item in first_turn if item.get("role") == "tool")
    assert assistant == {"role": "assistant", "content": "", "tool_calls": [native_call("call_1")]}
    assert receipt["tool_call_id"] == assistant["tool_calls"][0]["id"] == "call_1"
    assert json.loads(receipt["content"]) == {"status": "found", "value": 1}
    assert json.dumps(first_turn)
    assert manager.options[0]["tool_choice"] == "auto" and manager.options[0]["max_retries"] == 0
    assert manager.options[0]["tools"] == [{"type": "function", "function": {
        **TOOLS[0], "description": ""}}]
    assert trace[0]["tool_call_id"] == "call_1"


def test_native_batch_executes_serially_and_later_tool_sees_latest_state():
    state = {"value": 0}
    observed = []

    def execute(_name, args):
        observed.append(state["value"])
        state["value"] += args["count"]
        return {"status": "found", "state": state["value"]}

    (answer, _, _), manager, _ = run_native([
        NativeCompletion(tool_calls=[native_call("first", arguments='{"count":1}'),
                                     native_call("second", arguments='{"count":2}')]),
        NativeCompletion("按最新状态完成。"),
    ], execute=execute)
    assert answer == "按最新状态完成。"
    assert observed == [0, 1] and state["value"] == 3
    replies = [item for item in manager.messages[1] if item.get("role") == "tool"]
    assert [item["tool_call_id"] for item in replies] == ["first", "second"]
    assert [json.loads(item["content"])["state"] for item in replies] == [1, 3]


def test_native_sdk_objects_are_normalized_before_history_and_trace():
    from types import SimpleNamespace

    class DumpObject:
        def __init__(self, **values):
            self.values = values

        def model_dump(self):
            return self.values

    sdk_call = DumpObject(id="sdk_1", type="function",
                          function=DumpObject(name="lookup", arguments='{"count":2}'))
    (answer, trace, _), manager, _ = run_native([
        NativeCompletion(tool_calls=[sdk_call]), NativeCompletion("完成。")])
    assert answer == "完成。"
    assistant = next(item for item in manager.messages[1] if item.get("role") == "assistant")
    assert assistant["tool_calls"] == [native_call("sdk_1", arguments='{"count":2}')]
    assert "DumpObject" not in json.dumps(manager.messages) + json.dumps(trace)
    json.dumps(manager.messages, ensure_ascii=False)
    json.dumps(trace, ensure_ascii=False)


@pytest.mark.parametrize("bad_calls", [
    [native_call("", arguments='{"count":1}')],
    [native_call("same"), native_call("same")],
    [native_call("bad_type", call_type="message")],
    [{"id": "missing_fn", "type": "function", "function": {"arguments": "{}"}}],
    [native_call(f"too_many_{i}") for i in range(9)],
])
def test_native_malformed_tool_calls_never_enter_message_history(bad_calls):
    (answer, trace, warnings), manager, executed = run_native([
        NativeCompletion(tool_calls=bad_calls), NativeCompletion("已回退为普通答复。")])
    assert answer == "已回退为普通答复。" and not executed and warnings
    assert trace[0]["kind"] == "invalid_tool_request"
    assert all(not any(item.get("role") == "assistant" and "tool_calls" in item for item in messages)
               for messages in manager.messages)


def test_native_partial_batch_failures_receive_receipts_and_recover_next_round():
    calls = [
        native_call("bad_json", arguments="{broken"),
        native_call("duplicate_key", arguments='{"count":1,"count":2}'),
        native_call("schema_error", arguments='{"count":true}'),
        native_call("unknown", name="not_registered", arguments="{}"),
        native_call("raises", name="explode", arguments='{"count":1}'),
        native_call("success", arguments='{"count":2}'),
    ]

    def execute(name, args):
        if name == "explode":
            raise RuntimeError("private execution detail")
        return {"status": "found", "value": args["count"]}

    (answer, trace, warnings), manager, _ = run_native([
        NativeCompletion(tool_calls=calls),
        NativeCompletion(tool_calls=[native_call("repaired", arguments='{"count":3}')]),
        NativeCompletion("已纠正并完成。"),
    ], execute=execute)
    assert answer == "已纠正并完成。" and any("存在失败" in warning for warning in warnings)
    first_messages = manager.messages[1]
    assistant = next(item for item in first_messages if item.get("role") == "assistant")
    receipts = [item for item in first_messages if item.get("role") == "tool"]
    assert [item["tool_call_id"] for item in receipts] == [item["id"] for item in assistant["tool_calls"]]
    results = [json.loads(item["content"]) for item in receipts]
    assert [item["status"] for item in results] == ["tool_error"] * 5 + ["found"]
    assert any(item.get("tool_call_id") == "repaired" for item in trace)
    assert "private execution detail" not in json.dumps(trace)
    for messages in manager.messages:
        json.dumps(messages, ensure_ascii=False)


def test_native_text_protocol_leak_is_rejected_and_repaired():
    for leaked in [
        json.dumps({"tool": "lookup", "arguments": {"count": 1}}),
        '<｜DSML｜calls><｜DSML｜invoke name="lookup"><｜DSML｜parameter name="arguments" string="false">'
        '{"count":1}</｜DSML｜parameter></｜DSML｜invoke></｜DSML｜calls>',
    ]:
        (answer, trace, _), manager, executed = run_native([
            NativeCompletion(leaked), NativeCompletion("正常完成。"),
        ])
        assert answer == "正常完成。" and not executed
        assert trace[0]["kind"] == "invalid_tool_request"
        assert "原生模式文本中出现工具协议壳" in trace[0]["error"]
        assert "只输出完整 JSON" not in manager.messages[0][1]["content"]


def test_native_post_answer_guard_can_correct_before_final_answer():
    guard_calls = []

    def guard(answer, _trace):
        guard_calls.append(answer)
        return "请先调用工具落实修改。" if len(guard_calls) == 1 else None

    (answer, trace, _), manager, _ = run_native([
        NativeCompletion("已完成修改。"), NativeCompletion("最终状态已核对。")], guard=guard)
    assert answer == "最终状态已核对。"
    assert guard_calls == ["已完成修改。", "最终状态已核对。"]
    assert any(item["role"] == "assistant" and item["content"] == "已完成修改。"
               for item in manager.messages[1])
    assert any(item["role"] == "user" and item["content"] == "请先调用工具落实修改。"
               for item in manager.messages[1])
    assert any(item["kind"] == "answer_guard" for item in trace)


def test_native_loop_obeys_shared_eight_call_budget():
    responses = [NativeCompletion(tool_calls=[native_call(f"call_{index}")]) for index in range(8)]
    (answer, _, warnings), manager, executed = run_native(responses, max_calls=99)
    assert answer == "安全降级答复" and len(manager.messages) == 8
    assert len(executed) == 8 and len(warnings) == 1 and "上限" in warnings[0]


def test_legacy_manager_without_native_capability_uses_text_channel():
    from agents.medical_common import supports_native_tools

    result, client, _, executed = run(["纯文本答复。"])
    assert result[0] == "纯文本答复。" and not executed
    assert len(client.messages) == 1 and supports_native_tools() is False


@pytest.mark.parametrize("enabled", [None, "", "0", "false", "unknown"])
def test_native_capable_client_stays_on_text_channel_without_explicit_opt_in(enabled):
    (answer, _, warnings), manager, executed = run_native([
        NativeCompletion("默认文本通道。")], enabled=enabled)
    assert answer == "默认文本通道。" and not warnings and not executed
    assert manager.native_calls == 0 and len(manager.text_messages) == 1


@pytest.mark.parametrize("enabled", ["1", " true "])
def test_native_opt_in_uses_native_tools_without_duplicate_schema_in_system_prompt(enabled):
    (answer, _, warnings), manager, executed = run_native([
        NativeCompletion(tool_calls=[native_call("opt_in")]), NativeCompletion("原生调用完成。")],
        enabled=enabled)
    assert answer == "原生调用完成。" and not warnings
    assert executed == [("lookup", {"count": 1})]
    assert manager.native_calls == 2 and manager.text_messages == []
    system_text = "\n".join(item["content"] for item in manager.messages[0] if item["role"] == "system")
    assert json.dumps(TOOLS, ensure_ascii=False, separators=(",", ":")) not in system_text
    assert manager.options[0]["tools"] == [{"type": "function", "function": {
        **TOOLS[0], "description": ""}}]


def test_native_opt_in_with_legacy_client_safely_falls_back_to_text():
    (answer, _, warnings), client, _, executed = run(
        ["旧客户端文本通道正常。"], native_enabled="1")
    assert answer == "旧客户端文本通道正常。" and not warnings and not executed
    assert len(client.messages) == 1
