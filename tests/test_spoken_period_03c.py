"""接待时核对两种日历表达。测试以产品的固定会话时钟为准。"""
import pytest

from core.profile_extract import budget_quote
from tests.test_v31_weekday_confirmation import (
    DAYS, FOOD, MOVE, REQUEST, _fact, _receipt, _trace, assert_delivery, offline,
    pending, prepare, proposal, services, task,
)


@pytest.mark.parametrize("quote,first", [
    ("12月30和31号住小公寓，两天的三餐", None),
    ("12月30和31号住民宿。帮我排这两天的三餐，每天大概要花多少钱？", "month_day"),
    ("这周12月30和31号", "month_day"),
    ("12 月 30 日到 31 日", "2026-12-30"),
    ("12月30日周三开始，两天到12月31日周四", "weekday"),
    ("周三周四这两天", "weekday"),
    ("周三周四这两天", None),
    ("周三开始两天，周三、周四都在家", "weekday"),
    ("12月30号开始排两天", "month_day"),
])
def test_spoken_period_reaches_both_experts_and_history(quote, first):
    client, service = services()
    raw = quote + "。" + REQUEST
    client.facts = [*proposal(raw, start=first, quote=quote), _fact("daily_budget_rmb", 40, "每天饭钱最多四十元")]
    prepare(client, raw)
    trace = client.begin(service, raw)
    assert_delivery(trace, service)


@pytest.mark.parametrize("quote,first,start", [
    ("明天12月29日周二开始，两天到12月30日周三", "tomorrow", "2026-12-29"),
    ("2027年1月2日周六和1月3日周日", "2027-01-02", "2027-01-02"),
    ("2027 年 1 月 2 日周六和 1 月 3 日周日", "2027-01-02", "2027-01-02"),
    ("下周一开始请排好两天的三餐和散步，周一、周二我都居家办公", "weekday", "2027-01-04"),
    ("下周一1月4日开始排两天", "weekday", "2027-01-04"),
])
def test_repeat_and_confirmed_periods(quote, first, start):
    client, service = services()
    parent = pending(client, service)
    raw = quote + "。周二周三都是排练日。请给两天的安排。"
    if "居家" in quote:
        raw = quote + "。请给两天的安排。"
    client.facts = proposal(raw, start=first, quote=quote)
    child = _trace(service, service.follow_up_chat(parent.session_id, raw))
    assert child.profile.plan_start_date == start
    assert child.profile.plan_days == 2
    assert not service.store.get(child.session_id).entry_profile.get("pending_fields")


@pytest.mark.parametrize("quote,first", [
    ("12月30和31号", "today"), ("12月30和31号", "2027-12-30"),
    ("明天12月30号和31号", "tomorrow"), ("12月30号周五和31号周六", "month_day"),
    ("12月29号和31号", "month_day"), ("12月31号和1号", "month_day"),
    ("12月30号和32号", "month_day"), ("12月30号和31号这三天", "month_day"),
    ("不是12月30和31号", "month_day"), ("我朋友12月30和31号", "month_day"),
    ("12月30和31号还是1月3号", "month_day"), ("12月29日起排四天", "month_day"),
    ("明天周一开始两天", "tomorrow"), ("本周一开始两天，周三周四有空", "weekday"),
    ("下周一开始两天，周一、周三", "weekday"), ("2027年1月2日周五和1月3日周日", "2027-01-02"),
    ("12月3日、4日", "month_day"), ("周二周四两天", "weekday"),
    ("大概12月30号和31号", "month_day"), ("12月30日、31日。日子不确定", "month_day"),
])
def test_inconsistent_calendar_stays_unpublished(quote, first):
    client, service = services()
    raw = quote + "。" + REQUEST
    client.facts = proposal(raw, start=first, quote=quote)
    trace = client.begin(service, raw)
    assert "plan_window" in service.store.get(trace.session_id).entry_profile["pending_fields"]
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert FOOD not in client.order and MOVE not in client.order


@pytest.mark.parametrize("problem", ["none", "low", "second", "length_only", "not_in_source"])
def test_do_not_silently_substitute_today(problem):
    raw = "12月30号、31号。" + REQUEST
    client, service = services()
    facts = proposal(raw, start="month_day", quote="12月30号、31号")
    if problem == "none":
        facts = [task(raw)]
    elif problem == "low":
        facts[1]["confidence"] = .83
    elif problem == "second":
        facts.append(_fact("plan_window", "today", raw))
    elif problem == "length_only":
        facts = [task(raw), _fact("plan_duration", 2, "两天")]
    else:
        facts[1]["quote"] = "后天"
    client.facts = facts
    trace = client.begin(service, raw)
    assert "plan_window" in service.store.get(trace.session_id).entry_profile["pending_fields"]
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule


def test_budget_does_not_spill_over_to_a_single_meal_or_other_units():
    assert budget_quote("一天餐费别过65", 65)
    assert not budget_quote("每日午餐餐费别过65", 65)
    assert not budget_quote("一天餐费别过65克", 65)
    assert not budget_quote("一天餐费别过65", 6)


@pytest.mark.parametrize("missing", ["plan_window", "plan_duration", "schedule_review_pending", "daily_budget_rmb"])
def test_pending_planning_does_not_block_a_separate_readonly_question(missing):
    from core.group_thread import group_thread, schedule_consultation
    from tests.test_coordinator import _scope
    from tests.test_group_discussion_03c import post
    client, service = services()
    parent = pending(client, service)
    prior = service.store.get(parent.session_id)
    if missing == "schedule_review_pending":
        prior.entry_profile.pop("pending_fields", None)
        prior.entry_profile[missing] = True
    else:
        prior.entry_profile["pending_fields"] = [missing]
    raw = "@行动教练 我不想改表，能坐着松松肩吗？"
    client.facts = [_scope(raw, MOVE, ask_only=True, delivery="expert")]
    client.roles[MOVE] = [post("坐稳，肩膀慢慢放松，不舒服就停。")]
    client.replies = [_receipt("坐稳后轻轻放松肩膀，不舒服就停。")]
    trace = _trace(service, service.follow_up_chat(parent.session_id, raw))
    state = service.store.get(trace.session_id)
    assert MOVE in client.order and schedule_consultation(state)
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert "pending_plan" not in group_thread(state)
    assert "确认" not in trace.final_plan.summary_markdown
    assert state.entry_profile.get(missing) or missing in state.entry_profile["pending_fields"]
    state.entry_profile["team_scope"]["ask_only"] = False
    assert not schedule_consultation(state)
    state.final_plan = service.engine._synthesize(state, "复核新计划")
    state.final_plan.reply_source = "checked_summary"
    assert "待确认" in state.final_plan.summary_markdown
    assert group_thread(state)["pending_plan"]


def test_unconfirmed_planning_inputs_do_not_force_two_colleagues_to_stop_talking():
    from core.group_thread import schedule_consultation
    from tests.test_coordinator import _scope, _payload
    from tests.test_group_discussion_03c import post, room
    client, service = services()
    parent = pending(client, service)
    service.store.get(parent.session_id).entry_profile["pending_fields"] = ["plan_window", "daily_budget_rmb"]
    text = "摄影棚常常临时喊开工，午休被打断怎么吃才不太赶？先聊聊，不用做计划。"
    client.facts = [_scope(text, FOOD, MOVE, ask_only=True, coupled=True)]
    note = "带一份能分开吃的午饭。教练，你看能不能把走路放到收工后？"
    client.roles[FOOD] = [post(note, "check", to=MOVE)]
    client.roles[MOVE] = [post("我同意把午休留给吃饭，不用抢这段时间凑步数。", reply_to=FOOD)]
    client.replies = [_receipt("先吃饭，不必在午休里赶步数。")] * 2
    start = len(client.seen)
    trace = _trace(service, service.follow_up_chat(parent.session_id, text))
    state = service.store.get(trace.session_id)
    assert schedule_consultation(state)
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    peers = {who: messages for who, messages in client.seen[start:] if who in (FOOD, MOVE)}
    assert note in str(room(peers[MOVE])["messages"])
    for messages in peers.values():
        assert room(messages)["mode"] == "consult"
        tools = {t["name"] for t in _payload(messages, "你可以直接自然回答")}
        assert not tools.intersection({"calculate_meal_or_plan", "apply_scoped_meal_revision", "commit_fitness_plan"})


def test_replacing_a_previous_period_is_not_a_cancellation_of_the_confirmed_dates():
    client, service = services()
    parent = pending(client, service)
    quote = "整份安排移到2026年12月30日和31日，原来的排期撤回"
    raw = quote + "。照样吃两天食堂，散步也一起排好。这样一天会花多少钱？"
    client.facts = proposal(raw, start=DAYS[0], quote=quote)
    prepare(client, raw)
    complete = client.complete
    def answer(messages, **kwargs):
        if "独立复核用户最后授权的操作" in messages[0]["content"]:
            import json
            from core.model_client import ChatCompletion
            active = [FOOD, MOVE] if messages[-1]["content"] == raw else []
            return ChatCompletion(json.dumps({"facts": [{"path": "effective_orders", "value": active}]}), 10, 5)
        return complete(messages, **kwargs)
    client.complete = answer
    updated = _trace(service, service.follow_up_chat(parent.session_id, raw))
    assert_delivery(updated, service)
    cancelled = raw.replace("原来的排期撤回", "这个请求撤回")
    client.facts = proposal(cancelled, start=DAYS[0], quote=cancelled)
    stop = _trace(service, service.follow_up_chat(parent.session_id, cancelled))
    assert not stop.final_plan.meal_plan and not stop.final_plan.exercise_and_schedule
