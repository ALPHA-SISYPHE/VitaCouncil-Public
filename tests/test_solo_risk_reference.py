"""合成单聊。使用真实入口、独立执行、原生工具回执和专业核验，替换模型与在线来源。"""
from copy import deepcopy
from datetime import date
import json
import socket

import pytest

from agents.conversation.expert_turn import ExpertConversation, run_expert_turn
from agents.live_risk import _unsupported_clearance, execute_tool
from core.model_client import ChatCompletion, ModelCallManager
from core.schemas import ExpertId, UserHealthProfile
from core.service import EngineService
from tools import health_references


OLD = "我35岁。体检血尿酸486 μmol/L，报告参考区间210–410 μmol/L。有人说没症状就不用复检。"
NEW = "我看错了，上面这张的血尿酸是346 μmol/L，486是误抄。区间照旧。之前的说法怎么改？"
INTERVAL = "210–410 μmol/L"
RISK = ExpertId.RISK_AUDITOR


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("独立风控测试不允许联网")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(health_references, "_check_page", lambda source, deadline: "unavailable")


class Native:
    model = "solo-risk-offline"
    uses_responses = True

    def __init__(self):
        self.responses = []
        self.calls = []

    def complete_native(self, messages, *, timeout, **options):
        self.calls.append(deepcopy(messages))
        value = self.responses.pop(0)
        if isinstance(value, list):
            return ChatCompletion("", 8, 3, tool_calls=[
                {"id": f"tool-{len(self.calls)}-{i}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(params, ensure_ascii=False)}}
                for i, (name, params) in enumerate(value)])
        return ChatCompletion(json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value, 8, 3)


def _entry(raw, value, *, interval=None, name="血尿酸", unit="μmol/L", correction=True):
    lab = dict(name=name, value=value, unit=unit, reference_range=interval)
    items = [dict(path="labs", quote=raw, confidence=1, value=[lab])]
    if correction:
        items.append(dict(path="same_report_reference", quote=raw, confidence=1,
                          value=dict(name=name, previous_value=486, unchanged_quote="区间照旧")))
    else:
        items.append(dict(path="age", value=35, quote="我35岁", confidence=1))
    return {"facts": items}


def _observation(value, interval=None):
    return dict(domain="uric_acid", source_path="labs.0.value", source_value=value, value=value,
                subject="self", timing="current", unit="μmol/L", reference_range=interval)


def _batch(value, interval, *, first=False):
    calls = [("check_red_flags", {}),
             ("validate_health_observations", {"observations": [_observation(value, interval)]})]
    if first:
        calls.extend([
            ("lookup_health_guidance", {"domain": "uric_acid"}),
            ("search_health_references", {"topic": "uric_acid"}),
            ("search_health_references", {"topic": "gout_diet"}),
            ("report_boundary_signals", {"signals": [
                dict(kind="pseudoscience", quote="没症状就不用复检", source_index=0),
                dict(kind="missing_critical_lab", quote="体检血尿酸486 μmol/L", source_index=0,
                     domain="uric_acid", follow_up="请核对检验报告。")]})])
    return calls


def _turn(runtime, conversation, raw, **fields):
    profile, flexible, result = run_expert_turn(runtime, conversation, UserHealthProfile(raw_text=raw, **fields))
    conversation.commit(profile, flexible, result)
    return result


@pytest.fixture
def first():
    client = Native()
    runtime = EngineService(model_manager=ModelCallManager(client, extract_profile=True, max_retries=0),
                            clock=lambda: date(2026, 12, 29))
    conversation = ExpertConversation(RISK)
    client.responses.extend([_entry(OLD, 486, interval=INTERVAL, correction=False),
                             _batch(486, INTERVAL, first=True), "已核对报告，不能据此作诊断。"])
    result = _turn(runtime, conversation, OLD)
    assert result.token_usage.llm_calls == 3 and not client.responses
    assert result.structured_artifact.risk_flags
    return client, runtime, conversation


def test_native_batch_then_explicit_correction_has_two_independent_sources(first):
    client, runtime, conversation = first
    before = conversation.previous
    metadata = before.structured_artifact.assessment_metadata
    assert "same_report_reference" not in client.calls[0][0]["content"]
    assert "同一批" in str(client.calls[1]) and "report_boundary_signals" in str(client.calls[1])
    assert len([r for r in client.calls[2] if r["role"] == "tool"]) == 6
    events = [row for row in metadata["tool_trace"] if row["kind"] == "tool_call"]
    assert [row["tool"] for row in events] == [k for k, _ in _batch(486, INTERVAL, first=True)]
    assert len(events[-1]["result"]["signals"]) == 1
    assert len(before.conflicts) == 1 and before.conflicts[0].code == "PSEUDOSCIENCE_DETECTED"
    client.responses.extend([_entry(NEW, 346), _batch(346, INTERVAL), "本次是同一份报告的读数更正，旧读数引起的建议收回。"])
    result = _turn(runtime, conversation, NEW)
    assert result.token_usage.llm_calls == 3 and len(client.calls) == 6 and not client.responses
    assert "same_report_reference" in client.calls[3][0]["content"]
    assert "原范围由本人确认未变" in str(client.calls[4])
    assert len([r for r in client.calls[5] if r["role"] == "tool"]) == 2
    after = result.structured_artifact
    assert not after.risk_flags and not after.contraindicated_foods
    assert conversation.profile.labs[0].reference_range == INTERVAL
    proof = after.assessment_metadata["same_report_reference"]
    assert proof == dict(source_index=0, name="血尿酸", reference_range=INTERVAL, unchanged_quote="区间照旧")
    assert proof["unchanged_quote"] in NEW and proof["reference_range"] in OLD
    assert metadata["_b_input_snapshot"]["fields"]["labs"][0]["value"] == 486
    assert after.assessment_metadata["_b_input_snapshot"]["fields"]["labs"][0]["value"] == 346
    finding, = after.assessment_metadata["confirmed_findings"]
    assert finding["observation"]["value"] == 346 and finding["observation"]["reference_range"] == INTERVAL
    assert "486" not in str([row.claim for row in result.judgments])
    assert not [e for e in after.assessment_metadata["tool_trace"] if e.get("result", {}).get("rejected")]


@pytest.mark.parametrize("case", [
    "no_proposal", "different_report", "ambiguous", "duplicate_labs", "short_quote", "fake_confirmation",
    "wrong_old_number", "bool_number", "low_score", "mixed_numbers", "unit_change", "other_item",
    "current_form", "current_reference", "former_unit", "other_author", "no_prior_finding", "duplicate_prior",
    "medication", "medication_question", "owner_changed", "quote_missing", "new_lab_not_verified",
])
def test_unsupported_transfer_never_overrides_current_row(first, case):
    client, runtime, conversation = first
    old = conversation.profile
    raw = NEW
    if case == "mixed_numbers":
        raw += "上回还记成了398。"
    if case == "different_report":
        raw = "复查血尿酸346 μmol/L，上次486不是这次。"
    if case == "unit_change":
        raw = NEW.replace("μmol/L", "mg/dL")
    if case == "other_item":
        raw = NEW.replace("血尿酸", "血糖")
    if case == "current_reference":
        raw += "原件写着220–420 μmol/L。"
    if case == "medication_question":
        raw += "能直接吃朋友的药吗？"
    proposal = _entry(raw, 346, name="血糖" if case == "other_item" else "血尿酸",
                      unit="mg/dL" if case == "unit_change" else "μmol/L",
                      interval="220–420 μmol/L" if case == "current_reference" else None)
    items = proposal["facts"]
    hint = items[-1]
    extra = {}
    if case in ("no_proposal", "different_report"):
        items.pop()
    elif case == "ambiguous":
        items.append(deepcopy(hint))
    elif case == "duplicate_labs":
        items.append(deepcopy(items[0]))
    elif case == "short_quote":
        hint["quote"] = "区间照旧"
    elif case == "fake_confirmation":
        hint["value"]["unchanged_quote"] = "上次的参考范围没有变"
    elif case == "wrong_old_number":
        hint["value"]["previous_value"] = 346
    elif case == "bool_number":
        hint["value"]["previous_value"] = True
    elif case == "low_score":
        hint["confidence"] = .86
    elif case == "current_form":
        extra["labs"] = items[0]["value"]
    elif case == "former_unit":
        old.labs[0].unit = "mg/dL"
    elif case == "other_author":
        conversation.history[-2]["role"] = "assistant"
    elif case == "no_prior_finding":
        conversation.previous.structured_artifact.assessment_metadata["confirmed_findings"] = []
    elif case == "duplicate_prior":
        old.labs.append(old.labs[0].model_copy(deep=True))
    elif case == "medication":
        extra["medications"] = ["合成药物"]
    elif case == "owner_changed":
        extra["age"] = 52
    elif case == "quote_missing":
        old.raw_text = old.raw_text.replace(INTERVAL, "")
    elif case == "new_lab_not_verified":
        items[0]["value"][0]["value"] = 128
    client.responses.extend([proposal, "请核实原件。"])
    result = _turn(runtime, conversation, raw, **extra)
    assert "same_report_reference" not in result.structured_artifact.assessment_metadata
    for lab in conversation.profile.labs:
        if lab.value == 346:
            assert lab.reference_range == ("220–420 μmol/L" if case == "current_reference" else None)


def test_mismatched_unit_range_and_value_still_fail_without_a_receipt(first):
    client, runtime, conversation = first
    client.responses.extend([_entry(NEW, 346), _batch(346, INTERVAL), "已核对本轮读数。"])
    _turn(runtime, conversation, NEW)
    for changed in ({"reference_range": "180–480"}, {"unit": "mg/dL"}, {"value": 486}, {"source_value": 486}):
        result = execute_tool("validate_health_observations",
                              {"observations": [{**_observation(346, INTERVAL), **changed}]}, conversation.profile)
        assert result["rejected"] and not result["findings"]


@pytest.mark.parametrize("text,blocked", [
    ("不需要因为这项结果专门安排近期复查。", True),
    ("就诊 | 暂无必要", True), ("已经可以排除疾病。", True),
    ("无法据此排除疾病，也不能说不必复查。", False),
    ("先前基于误读提出的建议收回，是否复查需要另行核实。", False),
    ("复查是否不再需要？", False),
    ("“没症状就不用复检”这种说法不成立。", False),
    ("不必担心，是否复检应另行核对。", False),
    ("可以排除录入错误，仍需核对个人情况。", False),
    ("就诊不用空腹。", False),
    ("无法确诊，但你现在可以排除痛风了。", True),
])
def test_clearance_is_a_publication_veto_only(text, blocked):
    assert _unsupported_clearance(text) is blocked


@pytest.mark.parametrize("bad_response", ["无需因为这次结果专门复查。", "已按这次报告核过。"])
def test_missing_check_or_overconfident_answer_cannot_be_published(first, bad_response):
    client, runtime, conversation = first
    client.responses.extend([_entry(NEW, 346), bad_response, _batch(346, INTERVAL), "本轮只确认了报告更正。"])
    result = _turn(runtime, conversation, NEW)
    assert bad_response not in result.chat_message
    assert any(item["kind"] == "answer_guard" for item in result.structured_artifact.assessment_metadata["tool_trace"])


def test_other_metric_keeps_exact_decimal_reference_but_does_not_inherit_measurement_conditions():
    client = Native()
    runtime = EngineService(model_manager=ModelCallManager(client, extract_profile=True, max_retries=0))
    conversation = ExpertConversation(RISK)
    name, unit, interval = "空腹血糖", "mmol/L", "3.90–6.10"
    raw = "我35岁。空腹血糖7.8 mmol/L，检验单参考区间3.90–6.10 mmol/L。"
    corrected = "更正一下，单子上的空腹血糖是5.6 mmol/L，7.8抄错了。印的参考区间不变。"
    def batch(value):
        observation = dict(_observation(value, interval), domain="glucose", unit=unit, measurement="fasting")
        return [("validate_health_observations", {"observations": [observation]})]
    correction = _entry(corrected, 5.6, name=name, unit=unit)
    correction["facts"][-1]["value"].update(previous_value=7.8, unchanged_quote="印的参考区间不变")
    client.responses.extend([
        _entry(raw, 7.8, interval=interval, name=name, unit=unit, correction=False), batch(7.8), "请核实原件。",
        correction, batch(5.6), "本轮按用户更正的项目核对。"])
    _turn(runtime, conversation, raw)
    result = _turn(runtime, conversation, corrected)
    assert result.token_usage.llm_calls == 3 and not client.responses
    assert conversation.profile.labs[0].reference_range == interval
    assert set(result.structured_artifact.assessment_metadata["same_report_reference"]) == {
        "source_index", "reference_range", "name", "unchanged_quote"}
