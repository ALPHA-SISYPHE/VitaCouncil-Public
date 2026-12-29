"""Offline variations of the synthetic solo-risk and clinical-scope fixtures.

Preserve independently replayable lab evidence. Keep quoted claims, rebuttals,
and active safety limits distinct across versions. No model or network access.
"""
from copy import deepcopy
from datetime import date
import socket

import pytest

from agents import live_risk as risk
from agents.conversation.expert_turn import ExpertConversation
from core.artifacts import ArtifactSlot, artifact_scope
from core.model_client import ModelCallManager
from core.risk_review import verified_risk
from core.schemas import UserHealthProfile
from core.service import EngineService
from tests.test_solo_risk_reference import INTERVAL, NEW, OLD, RISK, Native, _batch, _entry, _turn
from tests.test_v31_clinical_scope import _lab
from tools import health_references


OLD_CLAIM = "没症状就不用复检"
OTHER = "尿酸高就一定是痛风"
MISLEADING = "不必复查，永远不用就医。"
REBUTTAL = "“没有症状就不用复检”同样不成立。请与医生核实是否需要复查。"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("network not permitted")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(health_references, "_check_page", lambda *args, **kwargs: "unavailable")


@pytest.mark.parametrize("reply", [
    REBUTTAL, "「不用就医」这种观点也是错误的。", "“无需随访”仍然不可靠。", "‘不用复查’也不对。",
    "“每年体检就够了”这个判断同样没有依据。", "不能仅因没有不适说不必复查。",
])
def test_explicit_refutation_is_not_a_clearance(reply):
    assert not risk._unsupported_clearance(reply)


@pytest.mark.parametrize("reply", [
    "对你来说“不用复查”。", "他说“不必就医”也没错。", "不必随访。", "“无需复诊”这种说法是合理的。",
    "“无需复查”也不对，但你确实不必就医。", "‘不用复查’仍不可靠。不过你每年体检即可。",
    "“不必复诊”也是错误的。你现在完全可以排除痛风。", "不需要复查，不过有不适再看医生。",
])
def test_quotation_does_not_excuse_endorsement_or_a_later_waiver(reply):
    assert risk._unsupported_clearance(reply)


def first_turn(answer=REBUTTAL):
    transport = Native()
    service = EngineService(model_manager=ModelCallManager(transport, extract_profile=True, max_retries=0),
                            solo_request_limit=3, clock=lambda: date(2026, 12, 29))
    thread = ExpertConversation(RISK)
    batch = _batch(486, INTERVAL, first=True)
    batch[-1][1]["signals"][0]["detail"] = MISLEADING
    transport.responses.extend([_entry(OLD, 486, interval=INTERVAL, correction=False), batch, answer])
    result = _turn(service, thread, OLD)
    assert verified_risk(thread.profile, result, frozenset())
    assert result.token_usage.llm_calls == len(transport.calls) == 3 and not transport.responses
    return transport, service, thread, result


def corrected(raw, signals, answer="只撤回依据旧读数作出的判断。"):
    transport, service, thread, previous = first_turn()
    original = previous.model_dump_json()
    batch = _batch(346, INTERVAL) + [("report_boundary_signals", {"signals": deepcopy(signals)})]
    transport.responses.extend([_entry(raw, 346), batch, answer])
    result = _turn(service, thread, raw)
    assert previous.model_dump_json() == original
    assert len(transport.calls) == 6 and result.token_usage.llm_calls == 3 and not transport.responses
    assert not result.structured_artifact.risk_flags and not result.structured_artifact.contraindicated_foods
    return thread.profile, result


def follow_up(raw, signals, answer="只撤回依据旧读数作出的判断。"):
    profile, result = corrected(raw, signals, answer)
    assert verified_risk(profile, result, frozenset({"labs"}))
    return result


def boundary(result):
    events = result.structured_artifact.assessment_metadata["tool_trace"]
    event, = [e for e in events if e.get("tool") == "report_boundary_signals"]
    return event


def claim(quote=OLD_CLAIM, **kwargs):
    return dict(kind="pseudoscience", quote=quote, detail=MISLEADING, **kwargs)


def test_raw_model_detail_is_not_published_as_expert_claim_or_fallback():
    _, _, _, result = first_turn()
    assert result.chat_message == REBUTTAL
    assert "answer_source" not in result.structured_artifact.assessment_metadata
    signal, = boundary(result)["result"]["signals"]
    assert signal["detail"] == MISLEADING and signal["quote"] == OLD_CLAIM
    node, = [j for j in result.judgments if j.topic == "boundary.pseudoscience"]
    assert MISLEADING not in node.claim and OLD_CLAIM not in node.claim
    assert "原话" in node.claim and node.evidence_ids == signal["evidence_ids"]
    assert result.conflicts[0].evidence_ids == node.evidence_ids


def test_exhausted_turn_reuses_only_verified_findings_and_local_scope():
    _, _, _, result = first_turn(MISLEADING)
    text = result.chat_message
    assert not risk._unsupported_clearance(text)
    assert MISLEADING not in text and OLD_CLAIM not in text
    assert result.structured_artifact.assessment_metadata["answer_source"] == "verified_findings_only"
    for part in ("系统核对记录", INTERVAL, "高于报告上限 76", "本地资料", "动物内脏", "限制酒精", "原话出处",
                 "不能据此排除风险", "采血是否空腹", "未完成运动安全评估", "强度", "已有医嘱"):
        assert part in text
    assert "已在线" not in text and "按报告建议" not in text


@pytest.mark.parametrize("wording", [OLD_CLAIM, "没症状就不用", "此前从未出现的说法"])
def test_missing_current_quote_remains_unpublished_with_original_argument_and_reason(wording):
    result = follow_up(NEW, [claim(wording, source_index=0)])
    event = boundary(result)
    assert event["arguments"]["signals"][0]["quote"] == wording
    assert event["result"]["rejected_signals"][0]["reason"] == "no_current_quote"
    assert not event["result"]["signals"] and not result.conflicts
    assert all(j.topic != "boundary.pseudoscience" for j in result.judgments)
    assert all(".boundary_" not in e.evidence_id for e in result.evidences)


@pytest.mark.parametrize("position", [None, 0, 1])
def test_repeated_current_assertion_remains_a_real_conflict(position):
    # The exact same words occur twice. An old chronological pointer must
    # not make a genuine repeat disappear or turn it into an unsupported fact.
    raw = NEW + "有人又说" + OLD_CLAIM + "。"
    item = claim(**({"source_index": position} if position is not None else {}))
    result = follow_up(raw, [item])
    assert len(result.conflicts) == 1 and OLD_CLAIM in result.conflicts[0].description
    meta = result.structured_artifact.assessment_metadata
    binding, = meta["boundary_bindings"]
    assert binding["submitted_source_index"] == position and binding["current_source_index"] == 1
    assert "rejected_signals" not in boundary(result)["result"]


def test_same_batch_keeps_fresh_claim_when_old_one_is_rejected():
    raw = NEW + "有人说" + OTHER + "。"
    result = follow_up(raw, [claim(source_index=0), claim(OTHER, source_index=1, rule_id="urate_not_gout")])
    assert len(result.conflicts) == 1 and OTHER in result.conflicts[0].description
    assert [item["quote"] for item in boundary(result)["result"]["signals"]] == [OTHER]


def test_same_batch_keeps_fresh_claim_and_missing_different_lab():
    missing = "头晕、怀疑贫血但缺少检查资料"
    raw = NEW + "有人说" + OTHER + "。" + missing + "。"
    questions = [claim(source_index=0), claim(OTHER, source_index=1, rule_id="urate_not_gout"),
                 dict(kind="missing_critical_lab", quote=missing, source_index=1,
                      domain="anemia", follow_up="请向医生核实已有检查及缺少的资料。")]
    profile, result = corrected(raw, questions)
    # The current profile alone supports the complete tool replay. With a
    # declared lab change the independent reviewer holds all missing-lab
    # claims back. Do not discard the new issue to make the latter pass.
    assert verified_risk(profile, result, frozenset())
    assert not verified_risk(profile, result, frozenset({"labs"}))
    assert [c.code for c in result.conflicts] == ["PSEUDOSCIENCE_DETECTED", "MISSING_CRITICAL_LAB"]
    assert OTHER in result.conflicts[0].description and missing in result.conflicts[1].description
    assert result.structured_artifact.uncertainty_clinic_list == [questions[-1]["follow_up"]]
    output = boundary(result)["result"]
    assert [s["quote"] for s in output["signals"]] == [OTHER, missing]
    assert [e["index"] for e in output["rejected_signals"]] == [0]
    assert any(e.source_ref.endswith("#urate_not_gout") for e in result.evidences)


def test_exhausted_correction_with_a_rejected_historical_quote_is_scoped():
    result = follow_up(NEW, [claim(source_index=0)], MISLEADING)
    text = result.chat_message
    assert INTERVAL in text and "同一份报告" in text and "346" in text
    assert not result.conflicts and "486" not in text and "待核实的说法" not in text and "动物内脏" not in text


def test_unrelated_new_claim_does_not_inherit_symptoms_or_medical_advice():
    quote = "果汁可以代替降糖药"
    result = follow_up(NEW + "有人说" + quote + "。", [claim(source_index=0), claim(quote, source_index=1)], MISLEADING)
    assert len(result.conflicts) == 1 and quote in result.conflicts[0].description
    assert "原话出处" in result.chat_message and "可靠性仍待核实" in result.chat_message
    assert not any(term in result.chat_message for term in ("疼痛", "降糖药", OLD_CLAIM, MISLEADING))


def test_red_flag_during_correction_takes_priority_without_a_new_model_turn():
    transport, service, thread, previous = first_turn()
    original = previous.model_dump_json()
    result = _turn(service, thread, NEW + "我一直胸闷，喘不过气。")
    assert result.token_usage.llm_calls == 0 and len(transport.calls) == 3
    assert result.structured_artifact.assessment_metadata["reason"] == "red_flag"
    assert "急救" in result.chat_message and "系统核对记录" not in result.chat_message
    assert any(node.topic == "acute.follow_up" for node in result.judgments)
    assert previous.model_dump_json() == original


def test_team_history_remains_available_and_not_relabelled_as_current():
    profile = UserHealthProfile(raw_text=NEW, age=35)
    args = {"signals": [claim(source_index=0)]}
    with artifact_scope(ArtifactSlot(RISK, "risk_auditor_team_example_v2", 2, "team-previous")):
        receipt = risk.execute_tool("report_boundary_signals", args, profile, source_texts=[OLD, NEW])
        assert receipt["signals"][0]["quote"] == OLD_CLAIM and "rejected_signals" not in receipt
        assert receipt["signals"][0]["evidence"][0]["source_ref"] == "conversation.user_input[0]"
        with pytest.raises(ValueError, match="原话"):
            risk.execute_tool("report_boundary_signals", args, profile, source_texts=[NEW])


def test_active_constraint_has_its_own_provenance_even_if_missing_from_raw_text():
    profile = UserHealthProfile(raw_text=NEW, constraints=[OLD_CLAIM])
    with artifact_scope(ArtifactSlot(RISK, "risk_auditor_single_scope_v2", 2, "single-previous")):
        result = risk.execute_tool("report_boundary_signals", {"signals": [claim(source_index=1)]}, profile)
        signal, = result["signals"]
        assert signal["evidence"][0]["source_ref"] == "profile.constraints#0"


@pytest.mark.parametrize("value,interval,expected", [
    (6.6, "3.50–6.10 mmol/L", "高于报告上限 0.5 mmol/L"),
    (5.3, "3.50–6.10", "在所列区间内"),
    (3.42, "3.50–6.10", "低于报告下限 0.08 mmol/L"),
    (3.5, "3.50–6.10", "在所列区间内"),
    (6.1, "3.50–6.10", "在所列区间内"),
    (6.6, "3.50–6.10 mg/dL", None), (6.6, "≥3.50", None), (6.6, "6.10–3.50", None),
    (6.6, "3.50–6.10 mmol/L，停用药物", None), (6.6, "", None),
])
def test_numeric_reference_comparison_cannot_transfer_units_or_unsafe_content(value, interval, expected):
    profile = UserHealthProfile(raw_text="已提供数值", labs=[
        dict(name="空腹血糖", value=value, unit="mmol/L", reference_range=interval or None)])
    obs = dict(domain="glucose", value=value, unit="mmol/L", source_path="labs.0.value", subject="self",
               timing="current", polarity="present", reference_range=interval or None)
    summary = risk._report_comparison(profile, obs)
    if expected:
        assert expected in summary and "血糖" in summary
    else:
        assert not summary


@pytest.mark.parametrize("alter", [
    {"subject": "family"}, {"timing": "historical"}, {"polarity": "negated"}, {"source_path": "labs.1.value"},
    {"domain": "glucose"}, {"value": 411}, {"reference_range": "200–390"}, {"unit": "mg/dL"},
])
def test_only_same_row_can_be_projected(alter):
    profile, call = _lab()
    checked = risk.execute_tool(call["tool"], call["arguments"], profile)
    obs = checked["findings"][0]["observation"]
    assert risk._report_comparison(profile, obs)
    assert not risk._report_comparison(profile, {**obs, **alter})
