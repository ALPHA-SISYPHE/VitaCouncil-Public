"""同一份核验版计划可在群里读回。既有费用和试算之间没有授权通道。"""
import json

import pytest

from core.group_plan import appendix, estimate
from tests.test_coordinator import (DAYS, FIRST, FOOD, Remote, _edit, _fact, _receipt, _scope,
                                    _trace, _week, offline)
from tests.test_group_discussion_03c import post


def published(show, *, external=False):
    client = Remote()
    service = client.service()
    client.facts = [_scope(FIRST, FOOD, show=show, ask_only=False, delivery="team")]
    client.roles[FOOD] = [_week(external=external), post("七天的餐单已经核算。")]
    client.replies = [_receipt("可以先看第一天的早餐，晚饭需要时再提前准备。", meals=21)] * 2
    trace = client.begin(service, FIRST)
    state = service.store.get(trace.session_id)
    assert state.status == "completed" and state.final_plan.meal_plan
    return client, service, state


def test_group_can_show_every_meal_and_each_corresponding_estimate_once():
    c, _, s = published(["meals", "daily_costs"])
    text = s.final_plan.summary_markdown
    facts = json.loads(c.seen[-1][1][-1]["content"])["核对"]
    assert facts["group_details"] == {"attached": ["daily_costs", "meals"], "already_shown": []}
    for day, menu in s.final_plan.meal_plan.daily_plans.items():
        assert facts["planned_meal_costs_rmb"][day] == menu.total_cost_rmb
        assert text.count(day) == 1
        assert f"三餐估计 {menu.total_cost_rmb:.2f} 元" in text
    assert text.count("早餐　") == 7 and text.count("午餐　") == 7 and text.count("晚餐　") == 7
    assert "原餐单" not in text and "food_id" not in text


def test_single_edit_can_request_a_complete_new_readout():
    c, service, parent = published([])
    assert not appendix(parent, parent.final_plan)
    text = "请只改第四天午餐的米饭量，再把一周的菜和每天报价都贴出来。"
    c.facts = [_scope(text, FOOD, ask_only=False, show=["meals", "daily_costs"]),
               _fact("follow_up_focus", FOOD, text)]
    c.roles[FOOD] = [_edit(text, grams=40), post("只改了那顿午餐。")]
    c.replies = [_receipt("这次只改了第四天午饭，其他餐次没有变。", meals=21)] * 2
    trace = _trace(service, service.follow_up_chat(parent.session_id, text))
    child = service.store.get(trace.session_id)
    assert child.final_plan.meal_plan
    new = child.final_plan.meal_plan.daily_plans
    old = parent.final_plan.meal_plan.daily_plans
    assert [day for day in new if estimate(new[day]) != estimate(old[day])] == [DAYS[3]]
    lines = appendix(child, child.final_plan)
    assert lines in child.final_plan.summary_markdown and lines.count("午餐　") == 7
    assert "原餐单" not in lines and f"{estimate(new[DAYS[3]]):.2f} 元" in lines


@pytest.mark.parametrize("show", [[], "meals", ["meals", "meals"], ["test"], ["meals", "other"], [True], [{}]])
def test_unsupported_presentation_requests_never_emit_a_copy(show):
    _, _, s = published(show)
    assert not appendix(s, s.final_plan)
    assert "show" not in s.entry_profile["team_scope"]


def test_partial_or_stale_tables_never_give_unknown_times_or_prices():
    _, _, s = published(["meals", "daily_costs"])
    plan = s.final_plan.model_copy(deep=True)
    d = plan.meal_plan.daily_plans[DAYS[0]]
    d.meals[0].pending_time = "尚待本人选择"
    d.meals[0].start_time = "01:01"
    d.meals[0].cost_rmb = None
    assert estimate(d) is None
    body = appendix(s, plan)
    assert "餐费尚未核全" in body and "餐时待定" in body and "01:01" not in body
    s.published_menu_id = None
    assert not appendix(s, plan)


def test_tampered_or_combined_costs_are_not_daily_estimates():
    _, _, s = published(["daily_costs"])
    d = s.final_plan.meal_plan.daily_plans[DAYS[0]]
    assert estimate(d) is not None
    for patch in ({"payment_groups": [{"amount_rmb": 10}]}, {"actual_spend_rmb": 1},
                  {"total_cost_rmb": d.total_cost_rmb + 1}):
        assert estimate(d.model_copy(update=patch)) is None
    assert "早餐　" not in appendix(s, s.final_plan)
