"""接待和营养师均只引用最初的委托时，核对用户最终生效的餐单。"""
import pytest

from tests.test_coordinator import FOOD, _fact, _receipt, _scope, _week, offline
from tests.test_group_discussion_03c import case, post, run


REQUEST = "请帮我把下周一到周日的三餐都安排好。"
WITHDRAWAL = "这份三餐安排取消了。"
DAYS = [f"2027-01-{day:02d}" for day in range(4, 11)]


def submit_week(request, other, effective=None):
    raw = request + "".join(other)
    client = case(FOOD, text=raw)
    client.facts = [
        _scope(REQUEST, FOOD, ask_only=False),
        _fact("plan_window", "next_calendar_week", "下周一到周日"),
        _fact("plan_duration", 7, "下周一到周日"),
        _fact("period_source", dict(request=request, other=other), raw),
    ]
    call = _week(REQUEST, days=DAYS)
    if effective is not None:
        complete = client.complete

        def answer(messages, **kwargs):
            if "独立复核用户最后授权的操作" in messages[0]["content"]:
                import json
                from core.model_client import ChatCompletion
                return ChatCompletion(json.dumps({"facts": [{"path": "effective_orders", "value": effective}]}), 10, 5)
            return complete(messages, **kwargs)
        client.complete = answer
    client.roles[FOOD] = [call, post("下周三餐已逐日核算。")]
    client.replies = [_receipt("下周三餐已安排。", 21)] * 2
    return run(client)


@pytest.mark.parametrize("request_text,other", [
    pytest.param(REQUEST, [WITHDRAWAL], id="withdrawal-in-other"),
    pytest.param(REQUEST + WITHDRAWAL, [], id="withdrawal-in-request"),
])
def test_same_turn_withdrawal_prevents_publication(request_text, other):
    state = submit_week(request_text, other, effective=[])
    assert not state.published_menu_id
    assert not state.final_plan.meal_plan


def test_replaying_the_same_erroneous_assignment_does_not_count_as_verification():
    state = submit_week(REQUEST, [WITHDRAWAL])
    assert not state.published_menu_id and not state.final_plan.meal_plan


@pytest.mark.parametrize("other", [[], ["昨天的电影取消了。"]], ids=["request-only", "unrelated-cancellation"])
def test_authorized_week_still_publishes(other):
    state = submit_week(REQUEST, other, effective=[FOOD])
    assert state.published_menu_id
    days = state.final_plan.meal_plan.daily_plans
    assert sorted(days) == DAYS
    assert all(len(day.meals) == 3 for day in days.values())
