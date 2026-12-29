"""插话不能抹掉首问证据，也不能沿用已经撤销的写权限。"""
import pytest

from core.schemas import UserHealthProfile
from tests.test_coordinator import FOOD, MOVE, Remote, _fact, _scope, _receipt, offline


SPAN = "下周一至周五"
RAW = f"帮我安排{SPAN}的三餐。每天餐费42元。不吃花生。"
NEW = "午饭改成能带走的。每天餐费35元。"


def intake(start="weekday", duration=5):
    return [_scope(RAW, FOOD, MOVE, ask_only=False),
            _fact("plan_window", start, SPAN),
            _fact("plan_duration", duration, SPAN),
            _fact("daily_budget_rmb", 42, "每天餐费42元"),
            _fact("dietary_preferences", ["不吃花生"], "不吃花生")]


def interrupt(facts, text=NEW, mode="adjust", scope=True):
    client = Remote()
    service = client.service(inline=False)
    client.facts = facts
    client.pause_at = "entry"
    client.replies = [_receipt("可以先准备好饭盒。")]
    client.roles[FOOD] = ["饭盒最好前一晚备好。"]
    sid = service.start_chat(UserHealthProfile(raw_text=RAW)).session_id
    try:
        assert client.arrived.wait(10)
        impact = dict(domains=["diet"], diet="review", disposition=mode)
        client.facts = [_fact("change_scope", impact, text)]
        if scope:
            client.facts.append(_scope(text, FOOD, ask_only=mode == "consult"))
        if text == NEW:
            client.facts.append(_fact("daily_budget_rmb", 35, "每天餐费35元"))
        service.update_condition(sid, text)
    finally:
        client.resume.set()
    service.wait(sid, 15)
    return service.store.get(sid), client


@pytest.mark.parametrize("start", ["weekday", "next_calendar_week", "下周一"])
def test_original_window_and_diet_survive_an_inflight_change_of_budget(start):
    state, client = interrupt(intake(start))
    assert state.status == "completed"
    before = state.condition_changes[0].before_profile
    assert before.daily_budget_rmb == 42 and state.profile.daily_budget_rmb == 35
    for profile in (before, state.profile):
        assert profile.plan_start_date == "2027-01-04" and profile.plan_days == 5
        assert profile.dietary_preferences == ["不吃花生"]
    assert state.entry_profile["team_scope"]["roles"] == [FOOD]
    assert state.entry_profile["calendar"]["quote"] == SPAN
    assert client.order.count("entry") == 2 and FOOD in client.order
    assert not state.entry_profile.get("pending_fields")


@pytest.mark.parametrize("problem", ["wrong_length", "no_window", "low_score", "missing_confidence", "wrong_week"])
def test_uncertain_window_never_publishes_a_default_plan(problem):
    facts = intake()
    if problem == "wrong_length":
        facts[2]["value"] = 4
    if problem == "no_window":
        del facts[1:3]
    if problem == "low_score":
        facts[1]["confidence"] = 0.6
    if problem == "missing_confidence":
        del facts[1]["confidence"]
    if problem == "wrong_week":
        facts[1]["value"] = "current_calendar_week"
    state, client = interrupt(facts)
    assert "plan_window" in state.entry_profile.get("pending_fields", ())
    assert client.order.count("entry") == 2
    assert FOOD not in client.order and MOVE not in client.order
    assert not (state.final_plan and state.final_plan.meal_plan)


@pytest.mark.parametrize("text,mode,scope", [
    ("算了，先全部撤销。", "cancel", False),
    ("别动表，先说说饭盒怎么选。", "consult", True),
    ("不用了，我还没想好换成什么。", "replace", False),
])
def test_old_proposal_cannot_restart_a_cancelled_or_read_only_turn(text, mode, scope):
    state, client = interrupt(intake(), text, mode, scope)
    assert not (state.final_plan and state.final_plan.meal_plan)
    assert MOVE not in client.order
    if scope:
        assert state.entry_profile["team_scope"]["ask_only"]
    else:
        assert not state.entry_profile.get("team_scope") and FOOD not in client.order
    if mode == "cancel":
        assert state.entry_profile.get("cancelled_by_change") and not state.final_plan


def test_urgent_interruption_preempts_intake_entirely():
    state, client = interrupt(intake(), "现在胸痛，呼吸困难。", scope=False)
    assert state.immediate_alerts and "calendar" not in state.entry_profile
    assert client.order == ["entry"] and not state.final_plan.meal_plan
