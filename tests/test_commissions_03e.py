"""Real group workflow. Only the remote transport is replaced."""
import pytest

from core.service import FollowUpNotReady
from core.schemas import UserHealthProfile
from tests.test_group_discussion_03c import (
    FOOD, MOVE, RISK, _scope, _week, _trace, _receipt, _command, case, run, post, offline,
)
from tests.test_planning_review_03e import prepare, access
from tests.test_v2_team_delivery import _fact


def test_reject_booking_keep_separate_meal_commission_and_expire_old_button():
    c = case(MOVE)
    c.roles[MOVE] = [post("留一段午休，方便按时吃饭。", offer=dict(
        service="fixed", question="要登记午休吗？", options=["登记明天十二点到一点的午休", "登记后天十二点到一点的午休"]))]
    prior = run(c)
    offer = prior.final_plan.service_offer
    assert offer and not prior.final_plan.meal_plan
    raw = "不用登记了，直接排七天三餐。"
    c.facts = [_scope(raw, FOOD, ask_only=False, delivery="team", offer_reply="decline")]
    c.roles[FOOD] = [_week(raw), post("已经核算七天的三餐。")]
    c.replies = [_receipt("已安排七天三餐。", 21)] * 2
    result = _trace(c.srv, c.srv.follow_up_chat(prior.session_id, raw))
    child = c.srv.store.get(result.session_id)
    assert child.entry_profile["declined_services"] == ["fixed"]
    assert child.published_menu_id and not child.entry_profile.get("fixed_receipt")
    assert not getattr(child.final_plan, "service_offer", None)
    with pytest.raises(FollowUpNotReady):
        c.srv.follow_up_chat(prior.session_id, offer["options"][0], offer_id=offer["id"])


@pytest.mark.parametrize("skip", [False, True])
def test_answer_for_first_period_is_bound_to_clarification_without_modifying_calendar_on_skip(skip):
    raw = "我下周有两晚排演，帮我排演出前的晚饭，不要替我选日期。"
    c = case(FOOD, text=raw)
    c.facts = [_scope(raw, FOOD, ask_only=False, delivery="team"),
               _fact("plan_window", "next_calendar_week", raw)]
    q = "哪两天排演？"
    c.questions = [dict(question=q, why="要确认用餐日期。", blocking=True,
                        help="从入场时间扣除路程和用餐时间。")]
    waiting = c.srv.start_chat(UserHealthProfile(raw_text=raw))
    question = c.srv.snapshot(waiting.session_id).pending_clarification
    assert question and question.help and question.clarification_id
    text = "下周四和周五，都是18:00入场，两天都吃食堂。"
    c.questions = []
    c.facts = [_scope(text, FOOD, ask_only=False, delivery="team"),
               _fact("plan_window", "weekday", text), _fact("plan_duration", 2, text),
               _fact("constraints", ["都是18:00入场"], text),
               _fact("change_scope", dict(domains=["calendar", "diet"], diet="review", disposition="adjust"), text)]
    c.srv.submit_clarification(waiting.session_id, answers=None if skip else {q: text}, skip=skip)
    state = c.srv.store.get(waiting.session_id)
    if skip:
        assert not state.published_menu_id and not state.artifacts
    else:
        assert state.profile.plan_start_date == "2027-01-07" and state.profile.plan_days == 2
        assert state.entry_profile["calendar"]["evidence_id"].startswith("ev_clarify_")
        assert not state.profile.fixed_schedule and not state.entry_profile.get("pending_fields")
        assert "calculate_meal_or_plan" in access(c, FOOD)[1]


def test_corrected_evidence_stays_valid_even_if_public_draft_is_withheld():
    c = prepare()
    quote = "医生让我暂停锻炼"
    c.facts.append(_fact("constraints", ["医生让我"], quote))
    obs = dict(domain="knee", subject="self", timing="current", quote=quote, source_index=0)
    bad = dict(obs, source_path="constraints.0", source_value="医生让我")
    c.roles[RISK] = [_command("validate_health_observations", observations=[item]) for item in (bad, obs)] + [
        c.roles[RISK][0], post("可以马上恢复跑步。", hold_activity=True), post("明天可以跑步。", hold_activity=True)]
    state = run(c)
    risk = state.artifacts[0]
    meta = risk.structured_artifact.assessment_metadata
    assert meta["tool_trace"][0]["result"]["rejected"] and meta["confirmed_findings"]
    assert risk.message_source == "tool" and "可以" not in risk.chat_message
    assert "calculate_meal_or_plan" in access(c, FOOD)[1]
    assert state.published_menu_id and not state.final_plan.exercise_and_schedule
    assert "commit_fitness_plan" not in access(c, MOVE)[1]
