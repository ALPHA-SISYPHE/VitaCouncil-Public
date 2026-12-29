"""Exercise the live risk producer and independent EngineService checks, offline."""
from __future__ import annotations

import json
import socket
from datetime import date

import pytest

from agents import live_risk, live_runtime
from agents.conversation.expert_turn import ExpertConversation, run_expert_turn
from core.model_client import ChatCompletion, ModelCallManager
from core.profile import ProfileManager
from core.risk_review import verified_risk
from core.schemas import ExpertId, SessionSnapshot, UserHealthProfile
from core.service import EngineService, InlineRunner
from core.verification import review_candidate

RISK = ExpertId.RISK_AUDITOR
CHECK = "validate_health_observations"
BRIEF = "build_visit_brief"
DAY = "2026-12-19"
INTENT = "到门诊前我想把检查结果理清楚"
URATE = {"name": "血尿酸", "value": 510.0, "unit": "μmol/L", "reference_range": "208–428"}
GLUCOSE = {"name": "空腹血糖", "value": 5.62, "unit": "mmol/L", "reference_range": "3.90–6.10"}


def row(item):
    return (f'· 项目 {item["name"]}｜日期 {DAY}｜结果 {item["value"]:g}｜单位 {item["unit"]}'
            f'｜参考区间 {item["reference_range"]}')


FIRST = INTENT + "\n体检报告（已核对）\n" + row(URATE) + "\n" + row(GLUCOSE)
UPDATED = dict(URATE, value=310.0)
SECOND = "体检报告（更正）\n" + row(UPDATED)
COMPACT = "血尿酸｜310｜μmol/L｜参考区间 208–428"


def observation(item, index, domain, **override):
    args = {"domain": domain, "subject": "self", "timing": "current", "measurement": "fasting",
            "source_path": f"labs.{index}", "source_value": dict(item), "value": item["value"], "unit": item["unit"]}
    return dict(args, **override)


def call(tool, **args):
    return {"tool": tool, "arguments": args}


def check(*items):
    return call(CHECK, observations=list(items))


def combined(*items):
    return {"tool_calls": list(items)}


def initial_check():
    return check(observation(URATE, 0, "uric_acid"), observation(GLUCOSE, 1, "glucose"))


def correction_check():
    return check(observation(UPDATED, 0, "uric_acid", source_value=COMPACT),
                 observation(GLUCOSE, 1, "glucose"))


class OfflineClient:
    """Only replace the model transport. No replacement evidence, agent or reviewer."""
    model = "offline-report-receipts"

    def __init__(self):
        self.risk = []
        self.messages = []

    def complete(self, messages, *, timeout):
        wire = next((m["content"] for m in messages if m["content"].startswith("你可以直接自然回答")), "")
        names = {item["name"] for item in json.loads(wire.split("\n", 1)[1])} if wire else set()
        if CHECK in names:
            self.messages.append(json.loads(json.dumps(messages)))
            output = self.risk.pop(0) if self.risk else "已按当前资料核对。"
        elif "declare_nutrition_intent" in names and not any(m["role"] == "assistant" for m in messages):
            output = call("declare_nutrition_intent", action="answer_only", quote=messages[-1]["content"])
        else:
            output = "本次仅解释资料。"
        return ChatCompletion(json.dumps(output, ensure_ascii=False) if isinstance(output, dict) else output, 13, 5)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("offline only")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(live_runtime, "supports_native_tools", lambda: False)


def service():
    client = OfflineClient()
    manager = ModelCallManager(client, extract_profile=False, max_retries=0)
    engine = EngineService(model_manager=manager, runner=InlineRunner(), clock=lambda: date(2026, 12, 25))
    return engine, client


def risk_of(trace):
    return next(item for item in reversed(trace.artifacts) if item.expert_id == RISK)


def start(engine, text=FIRST, **fields):
    request = UserHealthProfile(raw_text=text, **fields)
    return engine.get_trace(engine.start_chat(request).session_id)


def revised(engine, parent, text=SECOND):
    return engine.get_trace(engine.follow_up_chat(parent.session_id, text).session_id)


def invoke(engine, thread, text, **fields):
    active, flexible, result = run_expert_turn(engine, thread, UserHealthProfile(raw_text=text, **fields))
    thread.commit(active, flexible, result)
    return active, result


def assert_verified(trace, expected_topics):
    assert trace.status == "completed" and trace.events[-1].type == "session_completed"
    assert SessionSnapshot.model_validate_json(trace.model_dump_json()) == trace
    artifact = risk_of(trace)
    assert verified_risk(trace.profile, artifact, frozenset())
    inputs = [item for item in trace.evidences if item.created_by == RISK and item.source_type == "USER_INPUT"]
    assert inputs and all(item.verification_status == "VERIFIED" for item in inputs)
    paths = {item.source_ref: json.loads(item.snippet)["source_value"] for item in inputs
             if item.source_ref in {"profile.labs.0", "profile.labs.1"}}
    assert paths == {"profile.labs." + str(i): lab.model_dump(mode="json")
                     for i, lab in enumerate(trace.profile.labs)}
    nodes = [node for node in trace.judgments if node.owner == RISK]
    assert {node.topic for node in nodes} == expected_topics
    assert all(node.status in {"ADOPTED", "PRESERVED"} for node in nodes)
    assert all(node.node_id in trace.final_plan.adopted_judgment_ids for node in nodes)
    return artifact


def test_full_team_replays_complete_lab_fields_after_correction_and_preserves_original_inputs():
    engine, client = service()
    invocation = initial_check()
    client.risk = [invocation, "按当前检查结果解释。"]
    before = start(engine, age=36)
    risk = assert_verified(before, {"uric_acid.assessment", "uric_acid.diet",
                                    "uric_acid.follow_up", "glucose.assessment"})
    assert risk.structured_artifact.contraindicated_foods and "HIGH_URIC_ACID" in risk.structured_artifact.risk_flags
    original = before.model_dump_json()
    trace = risk.structured_artifact.assessment_metadata["tool_trace"]
    assert trace[0]["arguments"]["observations"] == invocation["arguments"]["observations"]
    assert "is_abnormal" not in trace[0]["arguments"]["observations"][0]["source_value"]
    assert trace[0]["result"]["findings"][0]["observation"]["source_value"] == {**URATE, "is_abnormal": None}
    client.risk = [correction_check(), "按更正后的资料解释。"]
    after = revised(engine, before)
    latest = assert_verified(after, {"uric_acid.assessment", "glucose.assessment"})
    assert verified_risk(after.profile, latest, frozenset({"labs", "constraints"}))
    assert not latest.structured_artifact.contraindicated_foods and not latest.structured_artifact.risk_flags
    assert not latest.structured_artifact.assessment_metadata["restrictions"]
    checked = latest.structured_artifact.assessment_metadata["tool_trace"][0]
    assert checked["arguments"]["observations"][0]["source_value"] == COMPACT
    assert checked["result"]["findings"][0]["observation"]["source_value"] == {**UPDATED, "is_abnormal": None}
    assert after.profile.labs[1] == before.profile.labs[1]
    assert engine.get_trace(before.session_id).model_dump_json() == original
    assert len(client.messages) == 4 and not client.risk


def test_unknown_age_produces_conditional_evidence_without_new_restrictions():
    engine, client = service()
    client.risk = [initial_check(), "年龄未知，仅解释条件。"]
    before = start(engine)
    report = risk_of(before).structured_artifact
    inputs = [item for item in before.evidences if item.created_by == RISK and item.source_type == "USER_INPUT"]
    assert len(inputs) == 2 and all(ev.verification_status == "VERIFIED" for ev in inputs)
    assert verified_risk(before.profile, risk_of(before), frozenset())
    assert not report.risk_flags and not report.contraindicated_foods
    assert all(row["conditional"] for row in report.assessment_metadata["confirmed_findings"])


@pytest.mark.parametrize("source_value", [
    "血尿酸｜510｜μmol/L｜参考区间 208–428",
    "尿酸｜310｜μmol/L｜参考区间 208–428",
    "血尿酸｜310｜mmol/L｜参考区间 208–428",
    "血尿酸｜310｜μmol/L｜参考区间 208-428",
    "血尿酸｜310｜μmol/L",
    COMPACT + "｜额外判断",
    COMPACT + "\n补充内容",
    310, True, None,
    {"name": "血尿酸", "value": 310, "unit": "μmol/L"},
    dict(UPDATED, confidence=1),
    dict(UPDATED, is_abnormal=False),
    dict(UPDATED, value="310"),
    dict(UPDATED, value=True),
])
def test_false_or_incomplete_lab_values_are_rejected_with_a_pointer_not_an_accepted_result(source_value):
    active = ProfileManager.start(UserHealthProfile(raw_text=SECOND, age=36)).profile
    item = observation(UPDATED, 0, "uric_acid", source_value=source_value)
    result = live_risk.execute_tool(CHECK, {"observations":[item]}, active)
    assert result["status"] == "no_verified_observations" and not result["findings"]
    assert result["rejected"]
    assert result["retry_labs"] == [{"domain":"uric_acid", "name":"血尿酸", "source_path":"labs.0.value",
                                     "source_value":310.0, "value":310.0, "unit":"μmol/L"}]


@pytest.mark.parametrize("changes", [
    {"unit":"mg/dL"}, {"value":510}, {"subject":"family"}, {"reference_range":"1–2"},
    {"domain":"glucose"}, {"source_path":"labs.1"}, {"unit_quote":"μmol/L"},
])
def test_exact_display_value_alone_cannot_override_a_mismatched_claim(changes):
    current = ProfileManager.start(UserHealthProfile(raw_text=SECOND, age=36)).profile
    item = {**observation(UPDATED, 0, "uric_acid", source_value=COMPACT), **changes}
    result = live_risk.execute_tool(CHECK, {"observations": [item]}, current)
    assert result["rejected"] and not result["findings"]


def test_display_row_and_omitted_nonempty_flags_cannot_hide_a_disagreement():
    lab = dict(UPDATED, is_abnormal=False)
    active = UserHealthProfile(raw_text="核对已有资料", age=36, labs=[lab])
    for candidate in (COMPACT, UPDATED, {**UPDATED, "is_abnormal": True}, {**UPDATED, "is_abnormal": 0}):
        item = observation(UPDATED, 0, "uric_acid", source_value=candidate)
        result = live_risk.execute_tool(CHECK, {"observations":[item]}, active)
        assert result["rejected"] and not result["findings"]
    exact = observation(UPDATED, 0, "uric_acid", source_value=lab)
    assert live_risk.execute_tool(CHECK, {"observations":[exact]}, active)["status"] == "checked"


def test_independent_engine_rejects_a_tampered_receipt_even_after_canonicalization():
    engine, client = service()
    client.risk = [initial_check(), "解释。"]
    active, result = invoke(engine, ExpertConversation(RISK), FIRST, age=36)
    support = tuple(item.evidence_id for item in result.evidences)
    assert review_candidate(active, result, support).support == support
    damaged = result.model_copy(deep=True)
    first = next(item for item in damaged.evidences if item.source_ref == "profile.labs.0")
    first.snippet = json.dumps({"source_path":"labs.0", "source_value": URATE}, ensure_ascii=False)
    review = review_candidate(active, damaged, support)
    assert not review.support
    assert next(item for item in review.result.evidences if item.source_ref == "profile.labs.0").verification_status == "INVALID"


def test_partial_check_requires_only_the_failed_row_to_be_retried():
    engine, client = service()
    invalid = observation(URATE, 0, "uric_acid", source_value=COMPACT)
    correct = observation(URATE, 0, "uric_acid", source_path="labs.0.value", source_value=510)
    valid = observation(GLUCOSE, 1, "glucose")
    client.risk = [check(invalid, valid), "未经复核的断言", check(correct), "两项已重新核对。"]
    trace = start(engine, age=36)
    risk = risk_of(trace)
    assert verified_risk(trace.profile, risk, frozenset())
    assert "未经复核的断言" not in risk.chat_message and "重新核对" in risk.chat_message
    assert len(client.messages) == 4 and "labs.0.value" in client.messages[2][-1]["content"]
    audit = risk.structured_artifact.assessment_metadata
    assert {row["topic"] for row in audit["confirmed_findings"]} == {"uric_acid", "glucose"}
    assert sum(row["kind"] == "answer_guard" for row in audit["tool_trace"]) == 1
    assert audit["tool_trace"][0]["result"]["rejected"]
    assert not any("未纳入风险结论" in note for note in risk.uncertainties)
    assert all(item.verification_status == "VERIFIED" for item in trace.evidences if item.created_by == RISK)


def test_unresolved_report_stops_after_one_guard_and_does_not_claim_success():
    engine, client = service()
    failed = check(observation(URATE, 0, "uric_acid", source_value=COMPACT))
    client.risk = [failed, "错误声称已核实", failed, "再次错误声称已核实"]
    active, result = invoke(engine, ExpertConversation(RISK), FIRST, age=36)
    assert len(client.messages) == 4 and not client.risk
    assert "错误声称" not in result.chat_message and "未能核对" in result.chat_message
    assert not result.structured_artifact.risk_flags and not result.judgments
    assert not verified_risk(active, result, frozenset())


def test_paraphrases_never_enter_visit_notes_but_confirmed_report_remains_usable():
    engine, client = service()
    attempt = call(BRIEF, concern="不可追溯的改写", notes=["编造的既往症状"], questions=["伪造问题？"])
    client.risk = [combined(initial_check(), attempt), "就诊要点仅含检查结果。"]
    trace = start(engine, age=36)
    artifact = assert_verified(trace, {"uric_acid.assessment", "uric_acid.diet",
                                       "uric_acid.follow_up", "glucose.assessment"})
    audit = artifact.structured_artifact.assessment_metadata
    receipt = next(item["result"] for item in audit["tool_trace"] if item.get("tool") == BRIEF)
    assert receipt["status"] == "ready" and receipt["scope"] == "confirmed_records_only"
    brief = audit["visit_brief"]
    assert not brief["user_concern"] and not brief["notes"] and not brief["questions_to_clarify"]
    assert "不可追溯" not in str(brief) and "编造" not in str(brief) and "伪造" not in str(brief)
    assert [(lab["date"],lab["value"],lab["reference_range"]) for lab in brief["provided_labs"]] == [
        (DAY,"510","208–428"), (DAY,"5.62","3.90–6.10")]
    assert "未能与原话核对" in brief["boundary"]
    assert "没有建立个人档案" in receipt["message"]


def test_unverified_visit_purpose_is_retried_using_an_exact_quote():
    engine, client = service()
    failed = call(BRIEF, concern="改写的不实病情")
    client.risk = [failed, "空白清单也声称已建档", call(BRIEF, concern=INTENT), "已核对就诊要点。"]
    _, result = invoke(engine, ExpertConversation(RISK), INTENT)
    assert len(client.messages) == 4
    assert "连续原话" in client.messages[2][-1]["content"]
    assert "已建档" not in result.chat_message
    assert result.structured_artifact.assessment_metadata["visit_brief"]["user_concern"] == INTENT


def test_last_failed_visit_receipt_cannot_reopen_earlier_sheet_or_claim_completion():
    engine, client = service()
    failed = call(BRIEF, concern="改写的内容")
    client.risk = [call(BRIEF, concern=INTENT), failed, "假称已经建档", failed, "假称已经建档"]
    _, result = invoke(engine, ExpertConversation(RISK), INTENT)
    assert len(client.messages) == 5
    assert "假称" not in result.chat_message and "尚未生成" in result.chat_message
    assert "visit_brief" not in result.structured_artifact.assessment_metadata


def test_ordinary_scalar_pointer_needs_no_recovery_or_compact_serialization():
    engine, client = service()
    client.risk = [check(observation(URATE, 0, "uric_acid", source_path="labs.0.value", source_value=510)),
                   "已按原始数字核实。"]
    trace = start(engine, age=36)
    artifact = risk_of(trace)
    assert verified_risk(trace.profile, artifact, frozenset())
    assert len(client.messages) == 2
    evidence = next(item for item in trace.evidences if item.source_ref == "profile.labs.0.value")
    assert json.loads(evidence.snippet)["source_value"] == 510.0
    assert evidence.verification_status == "VERIFIED"


def test_reconfirmed_visit_sheet_only_uses_latest_report_after_correction():
    engine, client = service()
    thread = ExpertConversation(RISK)
    visit = call(BRIEF, concern=INTENT, notes=["未提供的主诉"], questions=["是否需要携带其他材料？"])
    client.risk = [combined(initial_check(), visit), "核对后整理要点。"]
    _, before = invoke(engine, thread, FIRST, age=36)
    client.risk = [combined(correction_check(), visit), "已更新要点。"]
    profile, after = invoke(engine, thread, SECOND)
    assert verified_risk(profile, after, frozenset({"labs", "constraints"}))
    old = before.structured_artifact.assessment_metadata["visit_brief"]
    latest = after.structured_artifact.assessment_metadata["visit_brief"]
    assert [r["value"] for r in old["provided_labs"]] == ["510", "5.62"]
    assert [r["value"] for r in latest["provided_labs"]] == ["310", "5.62"]
    assert "510" not in str(latest)
    assert not latest["notes"] and latest["user_concern"] == INTENT
    assert latest["questions_to_clarify"] == ["是否需要携带其他材料？"]
