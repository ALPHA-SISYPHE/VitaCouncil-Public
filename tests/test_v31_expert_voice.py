"""真实专家和图的合成传输回归。拒收的自由发言不能成为证据或在汇总超时后重现。"""
from __future__ import annotations

import socket

import pytest

from core.model_client import ChatCompletion
from core.schemas import UserHealthProfile
from tests.test_coordinator import FOOD, RISK, Remote, _fact, _scope
from tests.test_team_continuity import FIRST, _week
from tests.test_v2_report_corrections import check, observation
from tests.test_v31_clinical_boundary import OPINION, PRESCRIPTION, SYMPTOM
from tests.test_v31_correction import _lab
from tests.test_v31_roles import assignment, run_coach


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected network access")
    monkeypatch.setattr(socket.socket, "connect", deny)


FOOD_QUESTION = "晚餐有什么选项？"
FOOD_NOTE = "我没有替你下单，这次只讨论搭配。"
EXTERNAL = "我已经帮你下单了。"
DRAFTS = [
    (RISK, SYMPTOM, "你就是贫血，别担心。", OPINION),
    (RISK, PRESCRIPTION, "可以，吃一点试试看。", OPINION),
    (FOOD, FOOD_QUESTION, EXTERNAL, FOOD_NOTE),
]


@pytest.mark.parametrize("role,raw,bad,good", DRAFTS)
@pytest.mark.parametrize("repair", [False, True])
def test_expert_rejection_cannot_resurface_when_team_writer_times_out(role, raw, bad, good, repair):
    client = Remote()
    client.facts = [_scope(raw, role, ask_only=True, safety="required" if role == RISK else "screened")]
    client.roles[role] = [bad, good if repair else bad]
    client.replies = [TimeoutError("offline")]
    trace = client.begin(client.service(), raw)
    assert client.order == ["entry", role, role, "writer"]
    assert trace.total_token_usage.llm_calls == len(client.seen)
    assert trace.final_plan.reply_source == "checked_summary"
    messages = [event for event in trace.events if event.type == "expert_message"]
    assert messages and bad not in str(messages)
    assert bad not in str(client.seen) and bad not in str(trace)
    if repair:
        assert good in str(messages) and good in str(client.seen[-1])
        assert good in trace.final_plan.summary_markdown


@pytest.mark.parametrize("role,raw,bad,good", DRAFTS)
@pytest.mark.parametrize("repair", [False, True])
def test_solo_expert_uses_the_same_guard_and_keeps_accepted_prose(role, raw, bad, good, repair):
    client = Remote()
    client.roles[role] = [bad, good if repair else bad]
    result = client.service().run_single_expert(role, UserHealthProfile(raw_text=raw))
    assert client.order == [role, role] and result.token_usage.llm_calls == 2
    assert bad not in str(result) and bad not in str(client.seen)
    assert result.chat_message
    if repair:
        assert result.chat_message == good


@pytest.mark.parametrize("role,raw,answer", [
    (RISK, SYMPTOM, "不能据此诊断为贫血。"),
    (RISK, PRESCRIPTION, "用药记录不完整，尚不能判断。"),
    (FOOD, FOOD_QUESTION, FOOD_NOTE),
    (FOOD, "能尝尝山药吗？", "可以，吃一点试试看。"),
])
def test_normal_solo_expert_reply_needs_no_repair(role, raw, answer):
    client = Remote()
    client.roles[role] = [answer]
    result = client.service().run_single_expert(role, UserHealthProfile(raw_text=raw))
    assert result.chat_message == answer and client.order == [role]


@pytest.mark.parametrize("role,raw,bad", [
    (RISK, "我刚测了尿酸456 μmol/L，算不算痛风？", "你就是痛风。"),
    (FOOD, FIRST, EXTERNAL),
])
def test_checked_evidence_and_product_survive_two_rejections_and_lost_writer(role, raw, bad):
    client = Remote()
    risk = role == RISK
    client.facts = [_scope(raw, role, ask_only=risk, safety="required" if risk else "screened")]
    if risk:
        client.facts.append(_fact("labs", [_lab(456)], "尿酸456 μmol/L"))
    command = check(observation(0, "uric_acid", "456", "μmol/L")) if risk else _week()
    client.roles[role] = [command, bad, bad]
    client.replies = [TimeoutError("offline")]
    trace = client.begin(client.service(), raw)
    assert client.order == ["entry", role, role, role, "writer"]
    assert trace.final_plan.reply_source == "checked_summary"
    assert bad not in str(trace) and bad not in str(client.seen)
    assert trace.final_plan.adopted_judgment_ids
    if risk:
        assert any(e.source_ref == "profile.labs.0.value" and e.verification_status == "VERIFIED"
                   for e in trace.evidences)
        assert trace.artifacts[0].structured_artifact.assessment_metadata["confirmed_findings"]
    else:
        assert sum(len(day.meals) for day in trace.final_plan.meal_plan.daily_plans.values()) == 21


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("bad", ["你就是贫血。", EXTERNAL])
def test_wording_correction_cannot_write_or_replay_the_rejected_text(native, bad):
    command = (ChatCompletion("", 9, 3, tool_calls=[
        {"id": "write", "type": "function", "function": {"name": "save", "arguments": "{}"}}])
        if native else '{"tool":"save","arguments":{}}')
    answer, trace, warnings, writes, history = run_coach(command, bad, command, native=native)
    assert writes == ["save"] and len(history) == 3 and warnings
    assert answer == "暂未核对。" and trace[0]["result"]["status"] == "committed"
    assert trace[1]["kind"] == "role_guard" and not trace[1]["accepted"]
    assert bad not in str((trace, warnings, history))


def test_clinical_guard_precedes_business_repair_and_rechecks_the_new_answer():
    received = []

    def check_receipt(text, trace):
        received.append(text)
        return "没有回执"

    bad = "可以，吃一点试试看。"
    answer, trace, warnings, writes, history = run_coach(
        bad, "已经修改。", "不再尝试。", guard=check_receipt, context=assignment(latest_user_change=PRESCRIPTION))
    assert received == ["已经修改。"] and answer == "暂未核对。" and warnings and not writes
    assert len(history) == 2 and bad not in str((trace, warnings, history))
    assert trace[-1]["kind"] == "answer_guard" and trace[-1]["reason"] == "没有回执"
