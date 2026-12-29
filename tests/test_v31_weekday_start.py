"""真实接待协议：模型指定起点，宿主依据本轮日历独立换算日期并核准证据。"""
from datetime import date, timedelta

import pytest

from core.profile_extract import _calendar_start, _period_weekday
from tests.test_coordinator import Remote, FOOD, MOVE, _scope, _fact, _receipt, offline
from tests.test_team_continuity import _walk
from tests.test_v2_meal_period import command, rotation

TODAY = date(2026, 12, 28)


@pytest.mark.parametrize("day", range(7))
@pytest.mark.parametrize("week,prefix", [(0, "本周"), (1, "下星期"), (1, "下个礼拜"), (2, "下下周")])
def test_qualified_weekday(day, week, prefix):
    selection = prefix + "一二三四五六日"[day]
    quote = "从" + selection + "起"
    for value in ("weekday", selection):
        assert _calendar_start(value, quote, quote+"连续两天", TODAY) == (
            TODAY + timedelta(weeks=week, days=day)).isoformat()


@pytest.mark.parametrize("quote,first", [
    ("下礼拜天起", "2027-01-10"), ("这周日", "2027-01-03"), ("下周2开始", "2027-01-05"),
    ("周二", "2027-01-05"), ("周六", "2027-01-02"), ("星期六", "2027-01-02"),
])
def test_weekday_rollover_does_not_skip_or_duplicate_week(quote, first):
    assert _calendar_start("weekday", quote, quote, date(2027, 1, 2)) == first


@pytest.mark.parametrize("value,quote,raw", [
    ("weekday", "周三", "下周三起排"), ("weekday", "下周一", "下下周一"),
    ("下周六", "下周五", "下周五"), ("weekday", "下周二或周三", "下周二或周三"),
    ("weekday", "下周末", "下周末排两天"), ("weekday", "下周三", "下周三说起下周三"),
    ("weekday", "星期二", "每星期二"), ("weekday", "本周三", "本周三"),
    ("weekday", "下周三 2027年1月3日", "下周三 2027年1月3日"),
    ("weekday", "上周二", "上周二"), ("weekday", "明早", "明早先去学校"),
])
def test_never_select_a_partial_stale_or_ambiguous_day(value, quote, raw):
    with pytest.raises(ValueError):
        _calendar_start(value, quote, raw, date(2027, 1, 2))


@pytest.mark.parametrize("quote,n,confidence", [
    ("下周二要开会，排三天",3,1), ("下周一还是下周二开始三天",3,1),
    ("下周二开始一天",2,1), ("下周二开始的三天",3,.89),
    ("室友从下周二起三天",3,1), ("下周二起三次",3,1), ("下周三起两天",True,1),
    ("这三天",3,1), ("下周二起三天，下周三起三天",3,1),
])
def test_duration_does_not_create_authority_over_other_dates(quote, n, confidence):
    assert not _period_weekday([_fact("plan_duration",n,quote,confidence)], quote)


def run(quote, start, *, confidence=1, second=False):
    raw = quote+"，想排一下食堂三餐和散步。"
    client = Remote()
    service = client.service()
    service._clock = lambda: TODAY
    client.facts = [_scope(raw, FOOD, MOVE, ask_only=False, coupled=True), _fact("plan_duration",3,quote)]
    if start:
        client.facts.append(_fact("plan_window",start,quote,confidence))
        if second:
            client.facts.append(_fact("plan_window",start,quote))
    args = command(authorization_quote=raw, rotation=[rotation(s,scene="canteen")
                   for s in ("breakfast","lunch","dinner")])
    client.roles[FOOD] = [dict(tool="calculate_meal_or_plan",arguments=args),"三天九餐已核算。"]
    client.roles[MOVE] = [_walk("2027-01-05"),"周二上午可以快走。"]
    client.replies = [_receipt("周二上午活动，其余两天的三餐也已排好。",9,1)]
    trace = client.begin(service,raw)
    return trace, client, service.store.get(trace.session_id)


@pytest.mark.parametrize("start", ["weekday", "下周二", None])
@pytest.mark.parametrize("quote", ["下周二开始的三天我都在学校", "从下周二起连续3天", "自下周二起三天"])
def test_period_and_start_have_replayable_independent_evidence(quote,start):
    trace, client, state = run(quote,start)
    assert trace.profile.plan_days == 3 and trace.profile.plan_start_date == "2027-01-05"
    assert state.entry_profile["calendar"]["quote"] == state.entry_profile["duration"]["quote"] == quote
    assert {e.evidence_id for e in state.evidences} >= {"ev_entry_profile_plan_window","ev_entry_profile_plan_duration"}
    assert "pending_fields" not in state.entry_profile
    assert client.order.count("entry") == 1
    assert MOVE in client.order and FOOD in client.order
    expected = ["2027-01-05", "2027-01-06","2027-01-07"]
    assert list(trace.final_plan.meal_plan.daily_plans) == expected
    assert list(trace.final_plan.exercise_and_schedule.daily_totals) == expected
    for role, messages in client.seen:
        if role in (FOOD, MOVE):
            assert "2027-01-05" in str(messages) and "2027-01-07" in str(messages)


@pytest.mark.parametrize("selection,confidence,second", [
    ("today",1,False), ("next_calendar_week",1,False), ("weekday",.87,False),
    ("weekday",1,True), ("2027-01-04",1,False), ("下周一",1,False),
])
def test_rejected_bound_date_cannot_publish_today(selection,confidence,second):
    trace, client, state = run("下周二起连续三天",selection,confidence=confidence,second=second)
    assert "plan_window" in state.entry_profile.get("pending_fields",())
    assert FOOD not in client.order and MOVE not in client.order
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert "开始日期" in trace.final_plan.summary_markdown
