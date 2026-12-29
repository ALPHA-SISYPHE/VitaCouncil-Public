"""Focused acceptance tests for the replacement live risk path."""

from __future__ import annotations

import json
import pytest

from agents.live_risk import _verified_age, execute_tool

from agents.registry import ExpertRegistry
from agents.mock_experts import MockFitnessSchedule, MockNutritionist
from agents.risk_auditor import RiskAuditor
from core.model_client import ChatCompletion, ModelCallManager
from core.schemas import UserHealthProfile
from core.service import EngineService, InlineRunner


class ToolEnvelopeClient:
    model = "synthetic-risk-live"

    def __init__(self, *responses):
        self.responses = list(responses)
        self.seen_messages = []

    def complete(self, messages, *, timeout):
        self.seen_messages.append(messages)
        value = self.responses.pop(0)
        if callable(value):
            value = value(messages)
        return ChatCompletion(value, 12, 9)


def _run(raw: str, client: ToolEnvelopeClient):
    registry = ExpertRegistry()
    registry.register(RiskAuditor())
    service = EngineService(registry, model_manager=ModelCallManager(client, max_retries=0))
    return service.run_single_expert("risk_auditor", UserHealthProfile(raw_text=raw, age=35))


def test_live_risk_uses_tool_result_and_preserves_public_result_shape():
    raw = "我35岁，体检空腹血糖6.5 mmol/L，医生建议复查。"
    call = {"tool": "validate_health_observations", "arguments": {"observations": [
        {"domain": "glucose", "quote": "体检空腹血糖6.5 mmol/L", "subject": "self",
         "polarity": "present", "timing": "current", "value": 6.5,
         "unit": "mmol/L", "measurement": "fasting"}
    ]}}
    client = ToolEnvelopeClient(json.dumps(call, ensure_ascii=False), "这项结果值得按医生建议复查。单次报告不能作为诊断。")
    result = _run(raw, client)

    assert result.expert_id == "risk_auditor"
    assert result.artifact_version == 1
    assert result.token_usage.llm_calls == 2
    assert result.structured_artifact.assessment_metadata["mode"] == "model_tool_loop"
    assert result.structured_artifact.risk_flags == ["HYPERGLYCEMIA"]
    assert any(item.source_type == "LOCAL_DB" for item in result.evidences)
    assert "单次报告不能作为诊断" in result.chat_message
    assert "tool_trace" in result.structured_artifact.assessment_metadata


def test_live_risk_rejects_invented_numeric_observation():
    raw = "我最近有点担心血糖。"
    call = {"tool": "validate_health_observations", "arguments": {"observations": [
        {"domain": "glucose", "quote": "血糖6.5 mmol/L", "subject": "self",
         "polarity": "present", "timing": "current", "value": 6.5,
         "unit": "mmol/L", "measurement": "fasting"}
    ]}}
    client = ToolEnvelopeClient(json.dumps(call, ensure_ascii=False), "这次没有可核对的数值。")
    result = _run(raw, client)

    assert result.structured_artifact.risk_flags == []
    trace = result.structured_artifact.assessment_metadata["tool_trace"]
    assert trace[0]["result"]["status"] == "no_verified_observations"
    assert trace[0]["result"]["rejected"] == ["引用不在用户原话中"]


def test_live_risk_rejects_unit_not_present_in_quote():
    raw = "体检空腹尿酸468 umol/L。"
    call = {"tool": "validate_health_observations", "arguments": {"observations": [
        {"domain": "uric_acid", "quote": raw, "subject": "self", "polarity": "present",
         "timing": "historical", "value": 468, "unit": "mg/dL", "measurement": "fasting"}
    ]}}
    client = ToolEnvelopeClient(json.dumps(call, ensure_ascii=False), "单位还需要核对。")
    result = _run(raw, client)

    assert result.structured_artifact.risk_flags == []
    trace = result.structured_artifact.assessment_metadata["tool_trace"]
    assert trace[0]["result"]["rejected"] == ["提取单位没有原文依据"]


def test_live_risk_has_independent_acute_red_flag_guard():
    raw = "我现在持续胸口压迫痛，还喘不过气。"
    client = ToolEnvelopeClient("先休息观察一下。")
    result = _run(raw, client)

    assert "立即" in result.chat_message or "急救" in result.chat_message
    assert result.structured_artifact.redlines


def test_fear_of_hospital_alone_does_not_trigger_acute_alert():
    result = _run("我最近有点怕去医院，担心检查出问题。", ToolEnvelopeClient("我听见你有些担心。"))

    assert "急救" not in result.chat_message
    assert result.structured_artifact.redlines == []


def test_family_metric_is_not_misattributed_to_user():
    raw = "我爸体检空腹血糖7.2 mmol/L。"
    call = {"tool": "validate_health_observations", "arguments": {"observations": [
        {"domain": "glucose", "quote": raw, "subject": "family", "polarity": "present",
         "timing": "current", "value": 7.2, "unit": "mmol/L", "measurement": "fasting"}
    ]}}
    result = _run(raw, ToolEnvelopeClient(json.dumps(call, ensure_ascii=False), "这是家人的报告。"))

    assert result.structured_artifact.risk_flags == []
    checked = result.structured_artifact.assessment_metadata["tool_trace"][0]["result"]
    assert checked["rejected"] == []
    assert checked["findings"][0]["observation"]["subject"] == "family"


def _observation(raw, **changes):
    return {"domain": "glucose", "quote": raw, "subject": "self", "polarity": "present",
            "timing": "current", "value": 6.5, "unit": "mmol/L", "measurement": "fasting", **changes}


def _check(raw, *, age=35, observations=None, **arguments):
    return execute_tool("validate_health_observations",
                        {"observations": observations or [_observation(raw)], **arguments},
                        UserHealthProfile(raw_text=raw, age=age))


def test_decimal_number_in_age_quote_does_not_crash_or_become_integer_age():
    profile = UserHealthProfile(raw_text="空腹血糖6.5 mmol/L")
    assert _verified_age({"age": 6, "age_quote": profile.raw_text, "age_subject": "self"}, profile,
                         [profile.raw_text]) is None
    assert _verified_age({"age": 6.5, "age_quote": profile.raw_text, "age_subject": "self"}, profile,
                         [profile.raw_text]) is None


@pytest.mark.parametrize("age,unit", [(None, "mmol/L"), (35, None), (None, None)])
def test_missing_age_or_unit_only_produces_labelled_conditional_comparison(age, unit):
    raw = "空腹血糖6.5" + (" mmol/L" if unit else "")
    finding = _check(raw, age=age, observations=[_observation(raw, unit=unit)])["findings"][0]
    assert finding["conditional"] and finding["flag"] is None
    assert "前提" in finding["claim"]
    assert finding["clinic"] and finding["calculations"]
    assert not finding["redlines"]


def test_known_minor_does_not_use_adult_ranges():
    finding = _check("空腹血糖6.5 mmol/L", age=12)["findings"][0]
    assert finding["flag"] is None and finding["calculations"] == []
    assert "未成年人" in finding["claim"]


def test_bp_without_slash_is_grounded_by_numeric_membership():
    raw = "诊室血压高压148低压94 mmHg"
    finding = _check(raw, observations=[_observation(raw, domain="blood_pressure", value=None,
                          systolic=148, diastolic=94, unit="mmHg", measurement="clinic")])["findings"][0]
    assert finding["flag"] == "HYPERTENSION"


@pytest.mark.parametrize("unit", ["mg/L", "kPa"])
def test_grounded_unsupported_unit_is_not_guessed(unit):
    raw = f"空腹血糖6.5 {unit}"
    finding = _check(raw, observations=[_observation(raw, unit=unit)])["findings"][0]
    assert finding["flag"] is None and finding["calculations"] == []
    assert finding["conditional"]


def test_omitting_existing_unit_is_rejected_instead_of_assuming_common_unit():
    raw = "空腹血糖6.5 mg/dL"
    checked = _check(raw, observations=[_observation(raw, unit=None)])
    assert checked["findings"] == [] and "已有单位" in checked["rejected"][0]


def test_duplicate_quotes_and_prior_user_sources_are_supported():
    raw = "我想再谈谈此前检查"
    quote = "空腹血糖6.5 mmol/L"
    args = {"observations": [_observation(quote, source_index=0), _observation(quote, source_index=0)]}
    checked = execute_tool("validate_health_observations", args, UserHealthProfile(raw_text=raw, age=35),
                           source_texts=[quote, raw])
    assert len(checked["findings"]) == 2 and not checked["rejected"]


@pytest.mark.parametrize("timing", ["historical", "recovered"])
def test_old_or_recovered_measurements_do_not_create_current_flags(timing):
    raw = "去年空腹血糖6.5 mmol/L"
    finding = _check(raw, observations=[_observation(raw, timing=timing)])["findings"][0]
    assert finding["flag"] is None and finding["calculations"] == []


def test_recognized_glucose_mass_unit_uses_documented_conversion():
    raw = "空腹血糖120 mg/dL"
    finding = _check(raw, observations=[_observation(raw, value=120, unit="mg/dL")])["findings"][0]
    assert finding["flag"] == "HYPERGLYCEMIA"
    assert "0.05551" in finding["calculations"][0]



def test_later_user_unit_quote_can_ground_an_earlier_numeric_value():
    sources = ["空腹血糖6.4，需要复查", "报告写的单位是mmol/L"]
    p = UserHealthProfile(raw_text=sources[1], age=35)
    result = execute_tool("validate_health_observations", {"observations": [{
        "domain": "glucose", "quote": "空腹血糖6.4", "source_index": 0,
        "unit": "mmol/L", "unit_quote": "单位是mmol/L", "unit_source_index": 1,
        "value": 6.4, "measurement": "fasting", "subject": "self", "polarity": "present", "timing": "current"}]}, p, source_texts=sources)
    assert result["status"] == "checked" and not result["rejected"]
    assert result["findings"][0]["flag"] == "HYPERGLYCEMIA"
    assert result["findings"][0]["observation"]["unit_source_index"] == 1


def test_later_unit_quote_cannot_be_invented_or_misattributed():
    sources = ["空腹血糖6.4", "报告单位还没看清"]
    p = UserHealthProfile(raw_text=sources[1], age=35)
    result = execute_tool("validate_health_observations", {"observations": [{
        "domain": "glucose", "quote": "空腹血糖6.4", "source_index": 0,
        "unit": "mmol/L", "unit_quote": "单位是mmol/L", "unit_source_index": 1,
        "value": 6.4, "measurement": "fasting", "subject": "self", "polarity": "present", "timing": "current"}]}, p, source_texts=sources)
    assert result["status"] == "no_verified_observations" and not result["findings"]


def test_network_fallback_contains_general_medication_boundary_without_repeat_request():
    from core.model_client import ModelCallError
    class FailedClient:
        model = "synthetic-failure"
        def complete(self, messages, *, timeout):
            raise ModelCallError("synthetic failure")
    result = _run("合成的普通健康咨询", FailedClient())
    assert "不要自行服用他人" in result.chat_message
    assert "最担心的一项" not in result.chat_message


def test_separate_unit_provenance_is_advertised_by_strict_runtime_schema():
    from agents.live_runtime import validate_tool_arguments
    from agents.live_risk import tool_definitions
    arguments = {"age": 35, "age_quote": "我35岁", "age_subject": "self", "age_source_index": 1,
        "observations": [{"domain": "glucose", "quote": "血糖6.4", "source_index": 0,
        "value": 6.4, "unit": "mmol/L", "unit_quote": "单位mmol/L", "unit_source_index": 1,
        "subject": "self", "polarity": "present", "timing": "current", "measurement": "fasting"}]}
    validate_tool_arguments("validate_health_observations", arguments, tool_definitions())


def test_risk_followup_preserves_natural_model_answer_without_fixed_role_banner():
    result = _run("合成追问", ToolEnvelopeClient("这是一条合成的自然答复。"))
    assert result.chat_message == "这是一条合成的自然答复。"


def _direct(profile, observations=None, *, context=None, response="已按当前资料核对。"):
    from core.artifacts import ArtifactSlot, artifact_scope
    from core.model_client import install_manager
    from core.schemas import BlackboardContext, ExpertId
    responses = [response] if observations is None else [json.dumps({
        "tool": "validate_health_observations", "arguments": {"observations": observations}
    }, ensure_ascii=False), response]
    manager = ModelCallManager(ToolEnvelopeClient(*responses), max_retries=0)
    previous = context.latest_artifacts.get(ExpertId.RISK_AUDITOR) if context else None
    slot = ArtifactSlot(ExpertId.RISK_AUDITOR, "test-risk-current", 2 if previous else 1,
                        previous.artifact_id if previous else None)
    with install_manager(manager), manager.activate("test-risk"), artifact_scope(slot):
        result = RiskAuditor().run(profile, context or BlackboardContext())
    return result, slot


def _flag_observation(flag="ANKLE_SPRAIN", domain="ankle", **changes):
    return {"domain": domain, "source_path": "health_flags." + flag, "source_value": True,
            "subject": "self", "polarity": "present", "timing": "current", **changes}


def _previous(result, **updates):
    from core.schemas import BlackboardContext, LatestArtifact
    return BlackboardContext(latest_artifacts={"risk_auditor": LatestArtifact(
        expert_id="risk_auditor", artifact_id="test-risk-prior", artifact_version=1,
        structured_artifact=result.structured_artifact)}, **updates)


def test_structured_lab_requires_current_exact_value_and_tracks_specific_fields():
    profile = UserHealthProfile(raw_text="请参考已提供的报告", age=39, labs=[
        {"name": "空腹血糖", "value": 6.6, "unit": "mmol/L"}])
    observation = {"domain": "glucose", "source_path": "labs.0.value", "source_value": 6.6,
                   "subject": "self", "polarity": "present", "timing": "current",
                   "value": 6.6, "unit": "mmol/L", "measurement": "fasting"}
    checked = execute_tool("validate_health_observations", {"observations": [observation]}, profile)
    assert checked["findings"][0]["flag"] == "HYPERGLYCEMIA"
    assert set(checked["findings"][0]["source_paths"]) == {"labs.0.name", "labs.0.value", "labs.0.unit", "age"}
    for change in [{"source_value": 6.5}, {"value": 6.5}, {"unit": "mg/dL"},
                   {"source_path": "labs.8.value"}, {"subject": "family"}]:
        bad = execute_tool("validate_health_observations", {"observations": [{**observation, **change}]}, profile)
        assert not bad["findings"] and bad["rejected"]


@pytest.mark.parametrize("path,value", [("labs.0", {"name": "血尿酸", "value": 489.0, "unit": "umol/L",
                                                       "reference_range": None, "is_abnormal": None}),
                                       ("labs.0.value", 489.0)])
def test_structured_record_or_leaf_can_support_numeric_observation(path, value):
    profile = UserHealthProfile(raw_text="这份新报告", age=37, labs=[{"name": "血尿酸", "value": 489.0, "unit": "umol/L"}])
    checked = execute_tool("validate_health_observations", {"observations": [{
        "domain": "uric_acid", "source_path": path, "source_value": value,
        "value": 489.0, "unit": "umol/L", "subject": "self", "polarity": "present", "timing": "current"}]}, profile)
    assert checked["findings"][0]["flag"] == "HIGH_URIC_ACID"


def test_same_call_joint_symptom_denial_does_not_erase_verified_urate_lab():
    raw = "体检血尿酸470 μmol/L，目前没有关节疼痛或红肿。"
    profile = UserHealthProfile(
        raw_text=raw,
        age=35,
        labs=[{"name": "血尿酸", "value": 470.0, "unit": "μmol/L"}],
    )
    numeric_lab = {
        "domain": "uric_acid",
        "source_path": "labs.0",
        "source_value": profile.labs[0].model_dump(mode="json"),
        "value": 470.0,
        "unit": "μmol/L",
        "subject": "self",
        "polarity": "present",
        "timing": "current",
    }
    negative_symptom = {
        "domain": "uric_acid",
        "quote": "目前没有关节疼痛或红肿",
        "subject": "self",
        "polarity": "negated",
        "timing": "current",
    }

    result, slot = _direct(profile, [numeric_lab, negative_symptom])

    artifact = result.structured_artifact
    assert "HIGH_URIC_ACID" in artifact.risk_flags
    assert artifact.contraindicated_foods
    assert {"uric_acid.assessment", "uric_acid.diet", "uric_acid.follow_up"} <= {
        judgment.topic for judgment in result.judgments
    }
    assert slot.approved_evidence


def _boundary_call(signals):
    return json.dumps({"tool": "report_boundary_signals", "arguments": {"signals": signals}}, ensure_ascii=False)


def test_boundary_signal_tool_creates_grounded_conflicts_for_all_three_kinds():
    raw = "有人说尿酸高就一定是痛风，我想核实；也想问个与健康无关的问题；此外还缺少一项尿酸检查资料。"
    signals = [
        {"kind": "pseudoscience", "quote": "尿酸高就一定是痛风", "detail": "该推断需要核实。",
         "rule_id": "urate_not_gout"},
        {"kind": "off_topic", "quote": "与健康无关的问题", "detail": "该请求偏离健康风险主题。"},
        {"kind": "missing_critical_lab", "quote": "还缺少一项尿酸检查资料", "domain": "uric_acid",
         "clinical_basis": "diagnosis_question",
         "follow_up": "请携原始检查资料向医生核实缺少项目及其意义。"},
    ]
    result = _run(raw, ToolEnvelopeClient(_boundary_call(signals), "已记录需核实内容。"))

    assert [item.code for item in result.conflicts] == [
        "PSEUDOSCIENCE_DETECTED", "OFF_TOPIC_DRIFT", "MISSING_CRITICAL_LAB"]
    assert [item.severity for item in result.conflicts] == ["HIGH", "MEDIUM", "HIGH"]
    assert all(item.raised_by == "risk_auditor" and item.status == "OPEN" and item.evidence_ids
               for item in result.conflicts)
    evidence = {item.evidence_id: item for item in result.evidences}
    assert all(all(ref in evidence for ref in item.evidence_ids) for item in result.conflicts)
    assert all(evidence[item.evidence_ids[0]].source_type == "USER_INPUT" for item in result.conflicts)
    assert all(any(evidence[ref].source_type == "TOOL_CALC" for ref in item.evidence_ids)
               for item in result.conflicts)
    assert any(item.source_type == "LOCAL_DB" and item.source_ref.endswith("#urate_not_gout")
               for item in result.evidences)
    assert "请携原始检查资料向医生核实缺少项目及其意义。" in result.structured_artifact.uncertainty_clinic_list
    assert any(node.topic == "boundary.missing_critical_lab" for node in result.judgments)
    assert any(event.get("tool") == "report_boundary_signals"
               for event in result.structured_artifact.assessment_metadata["tool_trace"])
    from scripts.contract_check import inspect_result
    assert inspect_result(result) == []


def test_boundary_signal_tool_rejects_fabricated_quote_without_partial_conflicts():
    result = _run("请评估我现在的问题。", ToolEnvelopeClient(
        _boundary_call([{"kind": "off_topic", "quote": "用户问了另一个无关问题"}]),
        "这条内容无法确认。"))
    trace = result.structured_artifact.assessment_metadata["tool_trace"]
    assert trace[0]["result"]["status"] == "tool_error"
    assert result.conflicts == []


def test_missing_lab_boundary_keeps_legacy_call_without_optional_context_fields():
    raw = "我最近头晕，担心是不是贫血。"
    signals = [{
        "kind": "missing_critical_lab", "quote": raw,
        "follow_up": "请由医生结合症状和必要检查核实原因。",
    }]
    result = _run(raw, ToolEnvelopeClient(_boundary_call(signals), "已记录需要核实的资料。"))

    assert [item.code for item in result.conflicts] == ["MISSING_CRITICAL_LAB"]
    trace = result.structured_artifact.assessment_metadata["tool_trace"]
    assert trace[0]["result"]["status"] == "reported"


def test_missing_lab_boundary_accepts_unlisted_clinical_domain():
    raw = "我最近头晕，担心是不是贫血。"
    signals = [{
        "kind": "missing_critical_lab", "quote": raw, "domain": "anemia",
        "clinical_basis": "symptom",
        "follow_up": "请由医生结合症状和必要检查核实原因。",
    }]
    result = _run(raw, ToolEnvelopeClient(_boundary_call(signals), "已记录需要核实的资料。"))

    assert [item.code for item in result.conflicts] == ["MISSING_CRITICAL_LAB"]
    assert result.structured_artifact.uncertainty_clinic_list == [
        "请由医生结合症状和必要检查核实原因。"]


def test_missing_lab_boundary_does_not_report_for_explicit_routine_planning_scope():
    raw = "帮我安排日常饮食和运动。"
    signals = [{
        "kind": "missing_critical_lab", "quote": raw, "scope": "nutrition",
        "follow_up": "请就医核对相关检查资料。",
    }]
    result = _run(raw, ToolEnvelopeClient(_boundary_call(signals), "我会按现有信息协助规划。"))

    assert result.conflicts == []
    trace = result.structured_artifact.assessment_metadata["tool_trace"]
    assert trace[0]["result"] == {"status": "reported", "signals": []}


def test_boundary_signal_keeps_numeric_risk_result_in_same_model_turn():
    raw = "体检血尿酸470 μmol/L；另外我想问个与健康无关的问题。"
    numeric = {"tool": "validate_health_observations", "arguments": {"observations": [{
        "domain": "uric_acid", "quote": "体检血尿酸470 μmol/L", "subject": "self",
        "polarity": "present", "timing": "current", "value": 470, "unit": "μmol/L"}]}}
    boundary = {"tool": "report_boundary_signals", "arguments": {"signals": [{
        "kind": "off_topic", "quote": "与健康无关的问题", "detail": "该请求偏离健康风险主题。"}]}}
    result = _run(raw, ToolEnvelopeClient(
        json.dumps(numeric, ensure_ascii=False) + json.dumps(boundary, ensure_ascii=False),
        "尿酸筛查结果需要结合医生复核，另一个请求不属于本次健康风险范围。"))

    assert "HIGH_URIC_ACID" in result.structured_artifact.risk_flags
    assert result.structured_artifact.contraindicated_foods
    assert [item.code for item in result.conflicts] == ["OFF_TOPIC_DRIFT"]


def test_engine_quarantines_grounded_boundary_conflict_and_refocuses():
    raw = "我想先问一个与健康风险无关的问题。"
    registry = ExpertRegistry()
    registry.register(RiskAuditor())
    registry.register(MockNutritionist())
    registry.register(MockFitnessSchedule())
    client = ToolEnvelopeClient(
        _boundary_call([{"kind": "off_topic", "quote": "与健康风险无关的问题",
                         "detail": "该请求偏离健康风险主题。"}]),
        "我可以继续帮助核对健康风险。")
    manager = ModelCallManager(client, max_retries=0)
    service = EngineService(registry, model_manager=manager, runner=InlineRunner())

    initial = service.start_chat(UserHealthProfile(raw_text=raw, plan_start_date="2026-12-21"))
    snapshot = service.get_trace(initial.session_id)

    assert snapshot.status == "completed"
    assert any(event.action == "QUARANTINE_AND_REFOCUS" for event in snapshot.dispatch_logs)
    assert any(conflict.code == "OFF_TOPIC_DRIFT" for conflict in snapshot.conflicts)


def test_structured_constraint_supports_joint_semantics_without_raw_text_matching():
    profile = UserHealthProfile(raw_text="请参考已提供的约束", constraints=["昨日右踝受伤，走动仍痛"])
    checked = execute_tool("validate_health_observations", {"observations": [{
        "domain": "ankle", "source_path": "constraints.0", "source_value": profile.constraints[0],
        "subject": "self", "polarity": "present", "timing": "current"}]}, profile)
    assert checked["findings"][0]["movements"]
    assert checked["findings"][0]["source_paths"] == ["constraints.0"]


@pytest.mark.parametrize("domain,flag", [("ankle", "ANKLE_SPRAIN"), ("knee", "KNEE_INJURY")])
def test_current_joint_flag_has_local_rules_and_distinct_movement_followup(domain, flag):
    profile = UserHealthProfile(raw_text="请核对当前动作安排", health_flags=[flag])
    result, slot = _direct(profile, [_flag_observation(flag, domain)])
    artifact = result.structured_artifact
    assert artifact.contraindicated_movements and artifact.uncertainty_clinic_list
    assert {f"{domain}.movement", f"{domain}.follow_up"} <= {node.topic for node in result.judgments}
    assert all(node.depends_on_constraints == ["health_flags." + flag] for node in result.judgments)
    evidence = {item.evidence_id: item for item in result.evidences}
    assert slot.approved_evidence and set(slot.approved_evidence) <= evidence.keys()
    assert all(any(evidence[eid].source_type in {"LOCAL_DB", "TOOL_CALC"} for eid in node.evidence_ids)
               for node in result.judgments)
    restriction = artifact.assessment_metadata["restrictions"][0]
    assert restriction["rule_ids"] == [domain + "_load"]
    assert restriction["items"] == artifact.contraindicated_movements


def test_diet_movement_and_followup_have_independent_dependencies_and_real_support():
    profile = UserHealthProfile(raw_text="尿酸和踝伤分别核对", age=35,
                                health_flags=["HIGH_URIC_ACID", "ANKLE_SPRAIN"])
    result, slot = _direct(profile, [_flag_observation("HIGH_URIC_ACID", "uric_acid"), _flag_observation()])
    by_topic = {node.topic: node for node in result.judgments}
    assert by_topic["uric_acid.diet"].depends_on_constraints == ["health_flags.HIGH_URIC_ACID", "age"]
    assert by_topic["ankle.movement"].depends_on_constraints == ["health_flags.ANKLE_SPRAIN"]
    assert "ankle.follow_up" in by_topic
    metadata = result.structured_artifact.assessment_metadata
    assert {item["strength"] for item in metadata["restrictions"] if item["scope"] == "diet"} == {"avoid", "limit"}
    assert all(set(item["items"]) <= set(result.structured_artifact.contraindicated_foods)
               for item in metadata["restrictions"] if item["scope"] == "diet")
    assert all(item.verification_status == "VERIFIED" for item in result.evidences)
    assert not any(item.source_ref == "data/medical/rules.json" for item in result.evidences)
    assert slot.approved_evidence


@pytest.mark.parametrize("polarity,timing,subject", [("negated", "current", "self"),
                                                     ("present", "historical", "self"),
                                                     ("present", "recovered", "self"),
                                                     ("present", "current", "family"),
                                                     ("possible", "current", "self"),
                                                     ("present", "unknown", "self")])
def test_noncurrent_or_unconfirmed_joint_observation_does_not_create_restrictions(polarity, timing, subject):
    raw = "用于检查主体和时间的合成来源"
    result, _ = _direct(UserHealthProfile(raw_text=raw), [{"domain": "ankle", "quote": raw,
        "polarity": polarity, "timing": timing, "subject": subject}])
    assert not result.structured_artifact.contraindicated_movements
    assert not result.structured_artifact.risk_flags
    assert not result.structured_artifact.assessment_metadata["restrictions"]


def test_same_call_final_correction_replaces_earlier_current_joint_fact():
    raw = "刚才说的踝伤属于去年，目前已恢复"
    base = {"domain": "ankle", "quote": raw, "subject": "self", "polarity": "present"}
    result, _ = _direct(UserHealthProfile(raw_text=raw), [{**base, "timing": "current"}, {**base, "timing": "recovered"}])
    assert not result.structured_artifact.contraindicated_movements
    assert len(result.structured_artifact.assessment_metadata["confirmed_findings"]) == 1
    assert result.structured_artifact.assessment_metadata["confirmed_findings"][0]["observation"]["timing"] == "recovered"


def test_current_structured_flag_rejects_domain_mismatch_and_invented_labs():
    profile = UserHealthProfile(raw_text="已有健康标记", health_flags=["ANKLE_SPRAIN"])
    for change in [{"domain": "knee"}, {"value": 430.0}, {"unit": "mmol/L"},
                   {"source_value": False}, {"polarity": "negated"}, {"timing": "recovered"}]:
        result = execute_tool("validate_health_observations", {"observations": [_flag_observation(**change)]}, profile)
        assert not result["findings"] and result["rejected"]


def test_new_ankle_condition_preserves_independent_urate_support():
    first = UserHealthProfile(raw_text="当前健康资料", age=41, health_flags=["HIGH_URIC_ACID"])
    prior, _ = _direct(first, [_flag_observation("HIGH_URIC_ACID", "uric_acid")])
    current = UserHealthProfile.model_validate({**first.model_dump(), "health_flags": [*first.health_flags, "ANKLE_SPRAIN"]})
    result, slot = _direct(current, [_flag_observation()], context=_previous(prior, stale_judgment_ids=["ankle-old"]))
    assert {"HIGH_URIC_ACID", "ANKLE_SPRAIN"} == set(result.structured_artifact.risk_flags)
    assert "uric_acid.diet" in {node.topic for node in result.judgments}
    assert slot.approved_evidence


def test_cleared_structured_flag_cannot_be_restored_from_prior_source():
    first = UserHealthProfile(raw_text="我刚扭了脚踝", age=35, health_flags=["ANKLE_SPRAIN"])
    prior, _ = _direct(first, [_flag_observation()])
    current = first.model_copy(update={"health_flags": []})
    result, _ = _direct(current, [{"domain": "ankle", "quote": first.raw_text,
        "subject": "self", "timing": "current", "polarity": "present"}],
        context=_previous(prior, stale_judgment_ids=["old-movement"]))
    assert not result.structured_artifact.contraindicated_movements
    assert not result.structured_artifact.risk_flags
    assert result.uncertainties


def test_unsupported_claim_and_empty_lookup_cannot_back_artifact_publication():
    raw = "合成健康意见"
    result, slot = _direct(UserHealthProfile(raw_text=raw), [{"domain": "misleading_claim", "quote": raw,
        "subject": "self", "polarity": "present", "timing": "current"}])
    assert not result.evidences and not result.judgments and not slot.approved_evidence
    assert result.uncertainties
    plain, plain_slot = _direct(UserHealthProfile(raw_text=raw), response="建议待核实。")
    assert not plain_slot.approved_evidence and not plain.evidences


def test_unit_conversion_has_actual_calculation_and_documented_factor_evidence():
    raw = "空腹血糖121 mg/dL"
    result, slot = _direct(UserHealthProfile(raw_text=raw, age=34), [_observation(raw, value=121, unit="mg/dL")])
    assert any(item.source_type == "TOOL_CALC" and "0.05551" in item.snippet for item in result.evidences)
    assert any(item.source_ref.endswith("#CDC_UNIT_FACTORS") for item in result.evidences)
    assert slot.approved_evidence


def test_acute_guard_publishes_only_matched_rule_and_real_input_evidence():
    result, slot = _direct(UserHealthProfile(raw_text="我现在持续胸口压迫痛，还喘不过气。"))
    assert result.structured_artifact.redlines and slot.approved_evidence
    assert all("consultation_safety.json#" in item.source_ref for item in result.evidences if item.source_type == "LOCAL_DB")
    assert all(node.topic == "acute.follow_up" for node in result.judgments)


def test_unrelated_stale_public_only_prior_does_not_block_new_exact_user_source():
    from core.schemas import BlackboardContext, LatestArtifact, RiskArtifact
    context = BlackboardContext(stale_judgment_ids=["unrelated-nutrition-node"], latest_artifacts={
        "risk_auditor": LatestArtifact(expert_id="risk_auditor", artifact_id="public-prior", artifact_version=1,
                                      structured_artifact=RiskArtifact())})
    raw = "今天右脚踝扭伤后仍疼"
    result, slot = _direct(UserHealthProfile(raw_text=raw), [{"domain": "ankle", "quote": raw,
        "subject": "self", "polarity": "present", "timing": "current"}], context=context)
    assert result.structured_artifact.contraindicated_movements and slot.approved_evidence


def test_new_explicit_source_can_reconfirm_after_old_flag_clear_and_persists_next_turn():
    original = UserHealthProfile(raw_text="旧脚踝伤史", health_flags=["ANKLE_SPRAIN"])
    prior, _ = _direct(original, [_flag_observation()])
    raw = "今天又扭到右脚踝，现在还痛"
    fresh = UserHealthProfile(raw_text=raw)
    obs = {"domain": "ankle", "quote": raw, "subject": "self", "polarity": "present", "timing": "current"}
    current, _ = _direct(fresh, [obs], context=_previous(prior, stale_judgment_ids=["old-ankle"]))
    assert current.structured_artifact.contraindicated_movements
    again, _ = _direct(fresh, context=_previous(current))
    assert again.structured_artifact.contraindicated_movements


def test_public_only_prior_is_not_fabricated_into_verified_local_evidence():
    from core.schemas import BlackboardContext, LatestArtifact, RiskArtifact
    context = BlackboardContext(latest_artifacts={"risk_auditor": LatestArtifact(
        expert_id="risk_auditor", artifact_id="public-prior", artifact_version=1,
        structured_artifact=RiskArtifact(contraindicated_foods=["未核实的一切豆类"]))})
    result, slot = _direct(UserHealthProfile(raw_text="想问一下旧意见的根据"), context=context)
    assert not result.structured_artifact.contraindicated_foods
    assert not slot.approved_evidence


def test_explicit_age_clear_cannot_reuse_old_age_quote_for_adult_threshold():
    raw = "我35岁，空腹血糖6.6 mmol/L"
    profile = UserHealthProfile(raw_text=raw)
    checked = execute_tool("validate_health_observations", {
        "age": 35, "age_quote": "我35岁", "age_subject": "self",
        "observations": [_observation(raw, value=6.6)]}, profile,
        blocked_fields={"age"}, fresh_source_texts=[])
    assert checked["findings"][0]["conditional"]
    assert checked["findings"][0]["flag"] is None


def test_unknown_age_conditional_judgment_still_declares_age_dependency():
    profile = UserHealthProfile(raw_text="当前报告", labs=[{"name": "空腹血糖", "value": 6.6, "unit": "mmol/L"}])
    observation = {"domain": "glucose", "source_path": "labs.0.value", "source_value": 6.6,
                   "value": 6.6, "unit": "mmol/L", "measurement": "fasting", "subject": "self", "timing": "current"}
    result, slot = _direct(profile, [observation])
    assert not result.structured_artifact.risk_flags
    assert result.structured_artifact.uncertainty_clinic_list and slot.approved_evidence
    assert all("age" in item.depends_on_constraints for item in result.judgments)


def test_visit_brief_does_not_promote_model_invented_concern_to_user_fact():
    result = execute_tool("build_visit_brief", {"concern": "模型擅自添加的病情"}, UserHealthProfile(raw_text="只想整理已有信息"))
    assert result["brief"]["user_concern"] is None
    assert result["brief"]["provided_labs"] == []
    assert result["brief"]["questions_to_clarify"] == []


def test_numeric_source_value_accepts_json_number_equivalence_without_boolean_coercion():
    profile = UserHealthProfile(raw_text="当前报告", age=32, labs=[{"name": "血尿酸", "value": 489.0, "unit": "umol/L"}])
    obs = {"domain": "uric_acid", "source_path": "labs.0.value", "source_value": 489,
           "value": 489, "unit": "umol/L", "subject": "self", "timing": "current"}
    checked = execute_tool("validate_health_observations", {"observations": [obs]}, profile)
    assert checked["findings"][0]["flag"] == "HIGH_URIC_ACID"
    checked = execute_tool("validate_health_observations", {"observations": [{**obs, "source_value": True}]}, profile)
    assert not checked["findings"] and checked["rejected"]


def test_json_roundtrip_keeps_restrictions_and_all_published_evidence_references():
    from core.schemas import ExpertResult
    result, slot = _direct(UserHealthProfile(raw_text="当前踝伤", health_flags=["ANKLE_SPRAIN"]), [_flag_observation()])
    restored = ExpertResult.model_validate_json(result.model_dump_json())
    assert restored == result
    ids = {item.evidence_id for item in restored.evidences}
    assert set(slot.approved_evidence) <= ids
    assert all(set(item["evidence_ids"]) <= ids for item in restored.structured_artifact.assessment_metadata["restrictions"])


def test_fresh_unrelated_ankle_statement_does_not_erase_old_urate_raw_fact():
    raw = "近期血尿酸489 umol/L"
    first = UserHealthProfile(raw_text=raw, age=35)
    prior, _ = _direct(first, [{"domain": "uric_acid", "quote": raw, "value": 489,
        "unit": "umol/L", "subject": "self", "polarity": "present", "timing": "current"}])
    added = "今天又扭了右脚踝"
    profile = UserHealthProfile(raw_text=added, age=35)
    context = _previous(prior, stale_judgment_ids=["unrelated-node"],
                        memory_hints={"conversation_history": [{"role": "user", "content": raw}]})
    result, _ = _direct(profile, [{"domain": "ankle", "quote": added, "subject": "self",
        "polarity": "present", "timing": "current"}], context=context)
    assert {"HIGH_URIC_ACID", "ANKLE_SPRAIN"} <= set(result.structured_artifact.risk_flags)


def test_reconfirming_new_ankle_source_does_not_reauthorize_old_cleared_knee_source():
    old = "膝关节当前疼痛"
    prior, _ = _direct(UserHealthProfile(raw_text=old, health_flags=["KNEE_INJURY"]), [{
        "domain": "knee", "quote": old, "subject": "self", "polarity": "present", "timing": "current"}])
    fresh = "今日新扭伤右脚踝"
    profile = UserHealthProfile(raw_text=fresh)
    history = {"conversation_history": [{"role": "user", "content": old}]}
    current, _ = _direct(profile, [{"domain": "ankle", "quote": fresh, "subject": "self",
        "polarity": "present", "timing": "current"}], context=_previous(prior, memory_hints=history))
    after, _ = _direct(profile, [{"domain": "knee", "quote": old, "subject": "self",
        "polarity": "present", "timing": "current"}], context=_previous(current, memory_hints=history))
    assert after.structured_artifact.risk_flags == ["ANKLE_SPRAIN"]
    assert not any(item["rule_ids"] == ["knee_load"] for item in after.structured_artifact.assessment_metadata["restrictions"])
