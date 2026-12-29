"""Synthetic reports and a local replacement transport capture the real model input."""
from __future__ import annotations

import json
import socket
from datetime import date

import pytest

from agents import live_risk, live_runtime
from agents.collaboration import project_collaboration_context
from agents.conversation.expert_turn import ExpertConversation, run_expert_turn
from agents.medical_common import user_sources
from core.model_client import ModelCallManager
from core.profile import ProfileManager
from core.report_state import apply_report, effective_report_rows, model_profile, relevant_history, report_follow_up
from core.risk_review import verified_risk
from core.schemas import BlackboardContext, ExpertId, LatestArtifact, UserHealthProfile
from core.service import EngineService, InlineRunner
from core.session import FollowUpContext
from scripts.medical_acceptance import ScriptedClient

RISK = ExpertId.RISK_AUDITOR
REMOVED = "578.631"
NEW = "331.052"
UNCHANGED = "8.732"
OLD_REPLY = "OLD_ASSISTANT_578.631"
DATE = "2026-12-14"
GLUCOSE = f"· 项目 空腹血糖｜日期 {DATE}｜结果 {UNCHANGED}｜单位 mmol/L｜参考区间 3.9～6.1"
FIRST = "体检报告（已核对）"
WITHDRAW = f"体检报告（撤回）\n· 原项目 血尿酸｜原日期 {DATE}"


def urate(value, day=DATE):
    return f"· 项目 血尿酸｜日期 {day}｜结果 {value}｜单位 μmol/L｜参考区间 150～420"


FORM = "本次还要保留其他安排\n" + FIRST + "\n" + urate(REMOVED) + "\n" + GLUCOSE
CORRECT = "体检报告（更正）\n" + urate(NEW)


def observation(index, domain, value, unit, **fields):
    return dict(domain=domain, subject="self", timing="current", source_path=f"labs.{index}.value",
                source_value=float(value), value=float(value), unit=unit, **fields)


def check(*observations):
    return {"tool": "validate_health_observations", "arguments": {"observations": list(observations)}}


def initial_check():
    return check(observation(0, "uric_acid", REMOVED, "μmol/L"),
                 observation(1, "glucose", UNCHANGED, "mmol/L", measurement="fasting"),
                 dict(domain="ankle", subject="self", timing="current",
                      source_path="health_flags.ANKLE_SPRAIN", source_value=True))


@pytest.fixture
def conversation(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected external connection")
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(live_runtime, "supports_native_tools", lambda: False)
    transport = ScriptedClient([])
    service = EngineService(model_manager=ModelCallManager(transport, extract_profile=False, max_retries=0),
                            runner=InlineRunner(), clock=lambda: date(2026, 12, 25))
    thread = ExpertConversation(RISK)

    def invoke(text, *replies, **fields):
        transport.responses.extend(replies)
        start = len(transport.requests)
        profile, flexible, result = run_expert_turn(service, thread, UserHealthProfile(raw_text=text, **fields))
        thread.commit(profile, flexible, result)
        assert not transport.responses
        return profile, result, json.dumps(transport.requests[start:], ensure_ascii=False)
    return thread, invoke


@pytest.mark.parametrize("update", [CORRECT, WITHDRAW,
    "体检报告（更正）\n· 项目 合成项目｜日期 2026-12-18｜结果 27.9｜单位 X｜参考区间 待核实"
    f"｜原项目 血尿酸｜原日期 {DATE}"])
def test_single_expert_input_omits_superseded_rows_without_erasing_history(conversation, update):
    thread, invoke = conversation
    original, first, _ = invoke(FORM, initial_check(), OLD_REPLY, age=36,
                                health_flags=["ANKLE_SPRAIN"], constraints=["无关的自填约束"])
    assert {"HIGH_URIC_ACID", "HYPERGLYCEMIA", "ANKLE_SPRAIN"} <= set(first.structured_artifact.risk_flags)
    before = first.model_dump_json()
    # Intentionally do not re-submit either unrelated item. They must be
    # re-validated using the complete original records, even after index shifts.
    changes = [observation(0, "uric_acid", NEW, "μmol/L")] if update == CORRECT else []
    active, second, messages = invoke(update, check(*changes), "修订完成")
    assert REMOVED not in messages and OLD_REPLY not in messages
    assert "无关的自填约束" in messages and UNCHANGED in messages
    assert "本次还要保留其他安排" in messages and "ANKLE_SPRAIN" in messages
    assert "动物内脏" not in messages
    upstream = [msg["content"] for req in json.loads(messages) for msg in req
                if msg["content"].startswith("协作上下文")]
    assert upstream and "urate_diet" not in str(upstream)
    if update == CORRECT:
        assert NEW in messages and active.labs[1] == original.labs[1]
    else:
        assert active.labs[0] == original.labs[1]
    assert set(second.structured_artifact.risk_flags) == {"HYPERGLYCEMIA", "ANKLE_SPRAIN"}
    assert verified_risk(active, second, frozenset({"labs", "constraints"}))
    assert original.raw_text == FORM and first.model_dump_json() == before
    assert thread.history[0]["content"] == FORM and thread.history[1]["content"] == OLD_REPLY
    _, _, later = invoke("还需要哪些准备", "继续解释")
    assert REMOVED not in later and OLD_REPLY not in later and UNCHANGED in later
    assert thread.history[1]["content"] == OLD_REPLY


@pytest.mark.parametrize("role", ["risk_auditor", "nutritionist", "fitness_schedule"])
def test_role_scoped_projection_never_revives_a_superseded_restriction(conversation, role):
    _, invoke = conversation
    original, first, _ = invoke(FORM, initial_check(), OLD_REPLY, age=36, health_flags=["ANKLE_SPRAIN"])
    current = apply_report(original.model_copy(update={"raw_text": WITHDRAW}), WITHDRAW)
    context = BlackboardContext(latest_artifacts={RISK: LatestArtifact(
        expert_id=RISK, artifact_id=first.artifact_id, artifact_version=1,
        structured_artifact=first.structured_artifact)})
    untouched = context.model_dump_json()
    projected = json.dumps(project_collaboration_context(current, context, role), ensure_ascii=False)
    assert REMOVED not in projected and "HIGH_URIC_ACID" not in projected
    assert "urate_diet" not in projected and "动物内脏" not in projected
    if role != "nutritionist":
        assert "ANKLE_SPRAIN" in projected and "HYPERGLYCEMIA" in projected
    assert context.model_dump_json() == untouched


@pytest.mark.parametrize("only_one", [True, False])
@pytest.mark.parametrize("change", [CORRECT, WITHDRAW])
def test_inflight_condition_and_current_model_input_separate_from_original(monkeypatch, only_one, change):
    raw = FIRST + "\n" + urate(REMOVED) if only_one else FORM
    manager = ProfileManager.start(UserHealthProfile(raw_text=raw, constraints=["长期偏好甲"]))
    patch = manager.incremental_patch(change, {})
    current = apply_report(manager.apply_patch(patch), change)
    current = current.model_copy(update={"entry_evidence": [{"quote": urate(REMOVED)}]})
    original = current.model_dump_json()
    inputs = []

    def substitute(messages):
        inputs.extend(messages)
        return "已核对"
    monkeypatch.setattr(live_runtime, "supports_native_tools", lambda: False)
    monkeypatch.setattr(live_runtime, "budgeted_call", substitute)
    live_runtime.run_model_tool_loop(current, BlackboardContext(), skill="离线测试", tools=[],
                                    execute=lambda *_: pytest.fail("unexpected tool"), fallback="不可用")
    assert REMOVED not in json.dumps(inputs, ensure_ascii=False)
    assert REMOVED not in str(user_sources(current))
    assert REMOVED not in str(effective_report_rows(current))
    assert current.raw_text == raw and current.model_dump_json() == original
    assert "长期偏好甲" in model_profile(current).constraints
    if not only_one:
        assert UNCHANGED in str(inputs) and "本次还要保留其他安排" in str(inputs)
    if change == CORRECT:
        assert NEW in str(inputs)
    elif only_one:
        assert not current.labs and not effective_report_rows(current)
        assert "撤回" in str(inputs)


def test_unmatched_withdrawal_does_not_remove_manual_lab_or_different_collection_date():
    existing = UserHealthProfile(raw_text=WITHDRAW,
        labs=[{"name": "血尿酸", "value": 304, "unit": "μmol/L"}], constraints=["用餐安排保持不变"])
    manual = apply_report(existing, WITHDRAW)
    assert manual.labs == existing.labs
    older = FIRST + "\n" + urate(NEW, "2026-10-02")
    prior = apply_report(existing.model_copy(update={"raw_text": older}), older)
    later = apply_report(prior.model_copy(update={"raw_text": WITHDRAW}), WITHDRAW)
    assert later.labs[0].value == float(NEW)
    assert later.constraints == prior.constraints


def test_mixed_legacy_report_preserves_other_user_words_and_effective_dates():
    current = UserHealthProfile(raw_text=CORRECT, constraints=[FORM, "第二条独立要求"])
    updated = apply_report(current, CORRECT)
    assert "本次还要保留其他安排" in updated.constraints and "第二条独立要求" in updated.constraints
    assert REMOVED not in str(updated.constraints)
    assert {lab.value for lab in updated.labs} == {float(NEW), float(UNCHANGED)}


def test_report_followup_preserves_unrelated_menu_and_original_review_messages():
    history = ({"role":"user", "content":"早期咨询"}, {"role":"assistant", "content":"可保留的早期答复"},
               {"role":"user", "content":FORM}, {"role":"assistant", "content":OLD_REPLY})
    prior = FollowUpContext("old", history, {"risk":{"redlines":[OLD_REPLY]}, "meals":{"D1":["原菜单"]}},
                            meal_basis={"meals":["原菜单"]}, can_focus=True)
    active = report_follow_up(prior, WITHDRAW)
    assert not active.can_focus and active.meal_basis == prior.meal_basis
    assert "risk" not in active.published and active.published["meals"] == prior.published["meals"]
    assert REMOVED not in str(active.history) and "可保留的早期答复" in str(active.history)
    assert "本次还要保留其他安排" in str(active.history) and REMOVED in str(prior.history)
    later = relevant_history([*history, {"role":"user","content":WITHDRAW},
                              {"role":"assistant","content":"新核对的说明"}], "还有哪些要点")
    assert "新核对的说明" in str(later) and REMOVED not in str(later)


def test_repeated_same_day_add_drops_old_summary_but_keeps_both_original_messages():
    history = [{"role":"user", "content": FORM}, {"role":"assistant", "content": OLD_REPLY}]
    replay = relevant_history(history, FIRST + "\n" + urate(NEW))
    assert REMOVED not in str(replay)
    assert "本次还要保留其他安排" in str(replay)
    assert REMOVED in str(history)


def test_same_turn_add_and_withdraw_does_not_publish_intermediate_value():
    raw = FIRST + "\n" + urate(REMOVED) + "\n" + WITHDRAW
    profile = ProfileManager.start(UserHealthProfile(raw_text=raw)).profile
    assert not profile.labs and not effective_report_rows(profile)
    assert REMOVED not in model_profile(profile).raw_text
    assert REMOVED not in str(user_sources(profile))
    assert profile.raw_text == raw


def test_independent_measurement_in_a_followup_is_not_compared_to_an_older_report_row():
    original = ProfileManager.start(UserHealthProfile(raw_text=FORM, age=36)).profile
    incoming = "随后一次血尿酸为 319.27 μmol/L"
    current = original.model_copy(update={"raw_text": incoming})
    answer = live_risk.execute_tool("validate_health_observations", {"observations": [{
        "domain": "uric_acid", "subject": "self", "timing": "current", "quote": incoming,
        "value": 319.27, "unit": "μmol/L"}]}, current)
    assert not answer["rejected"]
    assert answer["findings"][0]["observation"]["value"] == 319.27


def test_team_followup_rechecks_report_before_exposing_previous_published_risk(monkeypatch):
    old = ProfileManager.start(UserHealthProfile(raw_text=FORM, age=36)).profile
    active = apply_report(old.model_copy(update={"raw_text": CORRECT}), CORRECT)
    context = BlackboardContext(memory_hints={
        "previous_published_turn":{"risk":{"redlines":[OLD_REPLY]}, "meals":{"day1":["原菜单"]}},
        "follow_up_history":[{"role":"user","content":FORM}, {"role":"assistant","content":OLD_REPLY}]})
    original = context.model_dump_json()
    messages = []
    monkeypatch.setattr(live_runtime, "supports_native_tools", lambda: False)
    monkeypatch.setattr(live_runtime, "budgeted_call", lambda payload: messages.extend(payload) or "完成")
    live_runtime.run_model_tool_loop(active, context, skill="合成记录", tools=[], expert_id="risk_auditor",
                                     execute=lambda *_: pytest.fail("unexpected tool"), fallback="失败")
    assert REMOVED not in str(messages) and OLD_REPLY not in str(messages)
    assert "原菜单" in str(messages) and NEW in str(messages) and UNCHANGED in str(messages)
    assert context.model_dump_json() == original
