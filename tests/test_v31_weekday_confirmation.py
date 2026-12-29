"""接待指定的相邻星期及确认期间。只替换模型传输，实际运行日历、团队和工具。"""
from copy import deepcopy
from datetime import date

import pytest

from core.local_archive import decode_turn, encode_turn
from core.profile_extract import _calendar_start
from core.schemas import UserHealthProfile
from tests.test_coordinator import Remote, FOOD, MOVE, RISK, _fact, _scope, _receipt, _trace, offline
from tests.test_team_continuity import _command
from tests.test_v2_meal_period import command, rotation

TODAY = date(2026, 12, 28)
DAYS = ["2026-12-30", "2026-12-31"]
PAIR = "周三和周四这两天都在学校"
CONFIRM = "这周三和周四，2026 年 12 月 30 日到 31 日，只排这两天"
REQUEST = "帮我排两天的食堂三餐和散步，每天饭钱最多四十元。"


def task(text, **overrides):
    return _scope(text, FOOD, MOVE, **dict({"ask_only": False, "coupled": True}, **overrides))


def proposal(text, *, start="weekday", duration=2, quote=None):
    return [task(text), *([_fact("plan_window", start, quote or text)] if start is not None else []),
            *([_fact("plan_duration", duration, quote or text)] if duration is not None else [])]


def prepare(client, raw):
    args = command(authorization_quote=raw, rotation=[rotation(slot, scene="canteen")
                   for slot in ("breakfast", "lunch", "dinner")])
    client.roles[FOOD] = [dict(tool="calculate_meal_or_plan", arguments=args), "餐费已核算。"]
    client.roles[MOVE] = [_command("commit_fitness_plan", scope="partial_week", knee_injury=False,
                          sessions=[dict(date=day, start_time="17:10", duration_min=20, exercise="散步")
                                    for day in DAYS], constraints=dict(scene="outdoor", equipment="none",
                                                                      intensity="low")), "两天都安排了散步。"]
    client.roles[RISK] = ["本轮仅做核对。"]
    client.replies = [_receipt("两天的三餐和散步都已安排。", 6, 2)]


def services(today=TODAY):
    client = Remote()
    service = client.service()
    service._clock = lambda: today
    return client, service


def pending(client, service, *, first="周三起连续两天", count=2):
    raw = first + "。帮我排食堂三餐和散步，每天饭钱最多四十元。"
    client.facts = proposal(raw, start="today", duration=count, quote=first)
    client.facts.extend([_fact("constraints", [first], first), _fact("daily_budget_rmb", 40, "每天饭钱最多四十元")])
    parent = client.begin(service, raw)
    assert "plan_window" in service.store.get(parent.session_id).entry_profile["pending_fields"]
    assert parent.profile.plan_days == count
    assert not parent.final_plan.meal_plan and not parent.final_plan.exercise_and_schedule
    return parent


def assert_delivery(trace, service):
    state = service.store.get(trace.session_id)
    assert not state.entry_profile.get("pending_fields")
    assert (trace.profile.plan_start_date, trace.profile.plan_days, trace.profile.daily_budget_rmb) == (DAYS[0], 2, 40)
    menu = trace.final_plan.meal_plan
    assert list(menu.daily_plans) == DAYS
    assert all(len(d.meals) == 3 and d.total_cost_rmb <= 40 for d in menu.daily_plans.values())
    activity = trace.final_plan.exercise_and_schedule
    assert list(activity.daily_totals) == DAYS
    assert [(s.date, s.label, s.start_time, s.end_time) for s in activity.exercise_sessions] == [
        (d, "散步", "17:10", "17:30") for d in DAYS]
    restored = decode_turn(encode_turn(state))
    for path, key, value in (("plan_window", "calendar", DAYS[0]), ("plan_duration", "duration", 2)):
        proof = restored.profile.entry_provenance[key]
        assert proof == restored.entry_profile[key]
        eid = "ev_entry_profile_" + path
        assert restored.profile.entry_evidence[eid] == {"value": value, "quote": proof["quote"]}
        row, = [e for e in restored.evidences if e.evidence_id == eid]
        assert row.snippet == proof["quote"] and row.snippet in trace.profile.raw_text


@pytest.mark.parametrize("spelling", ["2028 年 2 月 29 日", "2028　年　02　月　29　号", "2028年 2 月29 日"])
def test_spaced_explicit_calendar_is_still_literal(spelling):
    for value in (spelling, "2028-02-29"):
        assert _calendar_start(value, spelling, "从" + spelling + "开始", TODAY) == "2028-02-29"


@pytest.mark.parametrize("quote,start,duration", [
    (PAIR, "weekday", 2), (PAIR, None, 2), ("本星期三至星期四这两天", "本星期三", 2),
    ("周三、周四这2天", "weekday", None), (CONFIRM, "weekday", 2), (CONFIRM, "2026-12-30", 2),
    (CONFIRM, None, 2), (CONFIRM, "2026-12-30", None), (CONFIRM, None, {"through":"2026-12-31"}),
    ("2026年12月30号至12月31号", "2026-12-30", 2),
    ("2026/12/30 到 2026/12/31", None, 2), ("2026-12-30–2026-12-31", "2026-12-30", 2),
])
def test_structured_span_can_prove_both_fields_in_either_order(quote, start, duration):
    raw = quote + "。" + REQUEST
    client, service = services()
    client.facts = list(reversed(proposal(raw, start=start, duration=duration, quote=quote)))
    client.facts.append(_fact("daily_budget_rmb", 40, "每天饭钱最多四十元"))
    prepare(client, raw)
    trace = client.begin(service, raw)
    assert client.order.count("entry") == 1
    assert client.order.index(FOOD) < client.order.index(MOVE)
    assert_delivery(trace, service)


@pytest.mark.parametrize("start,duration", [
    ("2026-12-30", 2), ("weekday", 2), (None, 2), ("2026-12-30", None),
])
def test_explicit_follow_up_resolves_only_the_unpublished_request(start, duration):
    client, service = services()
    parent = pending(client, service)
    frozen = encode_turn(service.store.get(parent.session_id))
    text = "我说的是" + CONFIRM + "。" + REQUEST
    client.facts = proposal(text, start=start, duration=duration, quote=CONFIRM)
    prepare(client, text)
    child = _trace(service, service.follow_up_chat(parent.session_id, text))
    assert frozen == encode_turn(service.store.get(parent.session_id))
    assert client.order.count("entry") == 2
    assert client.order.index(RISK) < client.order.index(FOOD) < client.order.index(MOVE)
    assert_delivery(child, service)


@pytest.mark.parametrize("quote,count,start,first", [
    ("下周一至周五连续五天", 5, "weekday", "2027-01-04"),
    ("周日和周一这两天", 2, "weekday", "2027-01-03"),
    ("本周日和下周一这两天", 2, "weekday", "2027-01-03"),
    ("2026年12月31日到2027年1月2日", 3, "2026-12-31", "2026-12-31"),
    ("2028 年 2 月 28 日至 3 月 1 日", 3, "2028-02-28", "2028-02-28"),
    ("周三和周四，2027 年 1 月 6 日到 7 日", 2, "2027-01-06", "2027-01-06"),
    ("周三和周四这两天，一天饭钱四十元", 2, "weekday", "2026-12-30"),
])
def test_literal_future_windows_use_the_actual_calendar(quote, count, start, first):
    client, service = services()
    text = quote + "，排这段时间的餐单和散步。"
    client.facts = proposal(text, start=start, duration=count, quote=quote)
    client.replies = [_receipt("建议先确认需求。")]
    trace = client.begin(service, text)
    assert (trace.profile.plan_start_date, trace.profile.plan_days) == (first, count)
    assert not service.store.get(trace.session_id).entry_profile.get("pending_fields")


@pytest.mark.parametrize("quote,start,count", [
    ("周三和周五这两天", "weekday", 2), ("周四和周三这两天", "weekday", 2),
    ("这周日和周一这两天", "weekday", 2), ("周三或周四这两天", "weekday", 2),
    ("周三还是周四这两天", "weekday", 2), ("周三至周五这两天", "weekday", 3),
    ("周三和周四这两天", "周四", 2), ("本周三和周四这两天", "周三", 2),
    ("室友周三和周四这两天", "weekday", 2), ("昨天说，周三和周四这两天", "weekday", 2),
    ("如果周三和周四这两天", "weekday", 2), ("周三和周四这两天取消了", "weekday", 2),
    ("周三、周四、周五这三天", "weekday", 3), ("周三和周四这两天", "2026-12-30", 2),
    ("2026 年 12 月 30 日到 32 日", "2026-12-30", 2),
    ("2026 年 12 月 31 日到 1 日", "2026-12-31", 2),
    ("2026 年 12 月 30 日到 1 月 1 日", "2026-12-30", 3),
    ("2026 年 12 月 25 日到 26 日", "2026-12-25", 2),
    ("2027 年 2 月 28 日至 29 日", "2027-02-28", 2),
    ("这周二和周三，2026年12月30日到31日", "2026-12-30", 2),
    ("下周三和周四，2026年12月30日到31日", "2026-12-30", 2),
    ("这周三和周四，2026年12月30日到2027年1月1日", "weekday", 2),
    (CONFIRM, "today", 2), (CONFIRM, "tomorrow", 2), (CONFIRM, "2026-12-31", 2),
    (CONFIRM, None, 3), (CONFIRM, "2026-12-30", True), (CONFIRM, "2026-12-30", {"through":"2027-01-01"}),
])
def test_conflicting_or_unconfirmed_period_cannot_publish_defaults(quote, start, count):
    client, service = services()
    raw = quote + "。帮我排餐单和活动。"
    client.facts = proposal(raw, start=start, duration=count, quote=quote)
    trace = client.begin(service, raw)
    assert "plan_window" in service.store.get(trace.session_id).entry_profile["pending_fields"]
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert FOOD not in client.order and MOVE not in client.order


@pytest.mark.parametrize("wrong", ["ask_only", "window_score", "length_score", "two_windows", "two_lengths",
                                   "partial", "scope_score", "two_scopes", "wrong_source", "no_scope"])
def test_invalid_proposal_does_not_grant_another_chance_or_write(wrong):
    client, service = services()
    raw = CONFIRM + "。请排食堂餐单和散步。"
    facts = proposal(raw, start="2026-12-30", quote=CONFIRM)
    if wrong == "ask_only":
        facts[0]["value"]["ask_only"] = True
    elif wrong.endswith("_score"):
        facts[["scope_score","window_score","length_score"].index(wrong)]["confidence"] = .89
    elif wrong.startswith("two_"):
        facts.append(deepcopy(facts[["two_scopes","two_windows","two_lengths"].index(wrong)]))
    elif wrong == "partial":
        facts[1]["quote"] = "2026 年 12 月 30 日"
        facts[2]["quote"] = "只排这两天"
    elif wrong == "wrong_source":
        facts[2]["quote"] = "不存在的周期"
    elif wrong == "no_scope":
        facts[0]["value"]["roles"] = [RISK]
    client.facts = facts
    client.replies = [_receipt("请先确认日期。")]
    trace = client.begin(service, raw)
    assert "plan_window" in service.store.get(trace.session_id).entry_profile["pending_fields"]
    assert client.order.count("entry") == 1 and FOOD not in client.order and MOVE not in client.order


@pytest.mark.parametrize("both,ask_only", [(True,True), (False,True), (True,False), (False,False)])
def test_explicit_form_dates_and_current_published_calendar_stay_closed(both, ask_only):
    client, service = services()
    raw = CONFIRM + "。" + REQUEST
    client.facts = proposal(raw, start="2026-12-30", quote=CONFIRM)
    client.replies = [_receipt("先查看已提交的安排。")]
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=raw, plan_start_date="2027-01-04",
                                                               plan_days=4)))
    assert trace.profile.plan_start_date == "2027-01-04" and trace.profile.plan_days == 4
    assert all("plan_window" not in messages[0]["content"] for role, messages in client.seen if role == "entry")
    client, service = services()
    client.facts = [*proposal(raw, start="2026-12-30", quote=CONFIRM),
                    _fact("daily_budget_rmb", 40, "每天饭钱最多四十元")]
    prepare(client, raw)
    first = client.begin(service, raw)
    assert_delivery(first, service)
    prior = deepcopy(first.final_plan)
    new = "下周一至周三这三天，给我解释一下原先的安排。"
    client.facts = [task(new, ask_only=ask_only), _fact("plan_duration", 3, new)]
    if both:
        client.facts.append(_fact("plan_window", "weekday", new))
    client.replies = [_receipt("先查看原先的安排。", 6, 2)]
    after = _trace(service, service.follow_up_chat(first.session_id, new))
    assert after.profile.plan_start_date == DAYS[0] and after.profile.plan_days == 2
    assert service.store.get(first.session_id).final_plan == prior


def test_only_confirming_date_does_not_adopt_an_old_length_or_silent_default():
    client, service = services()
    parent = pending(client, service, first="周三起连续四天", count=4)
    raw = "从 2026 年 12 月 30 日起安排。"
    client.facts = [task(raw), _fact("plan_window", "2026-12-30", raw)]
    client.replies = [_receipt("计划天数还需要确认。")]
    child = _trace(service, service.follow_up_chat(parent.session_id, raw))
    state = service.store.get(child.session_id)
    assert state.entry_profile["pending_fields"] == ["plan_duration"]
    assert child.profile.plan_start_date == DAYS[0] and child.profile.plan_days is None
    assert not child.final_plan.meal_plan and not child.final_plan.exercise_and_schedule
    assert FOOD not in client.order and MOVE not in client.order


@pytest.mark.parametrize("stale", [False, True])
def test_an_unpublished_period_never_expires_by_an_unconfirmed_start(stale):
    client, service = services()
    parent = pending(client, service)
    service._clock = lambda: date(2027, 1, 4)
    text = CONFIRM if stale else "这周三和周四，2027 年 1 月 6 日到 7 日，只排这两天"
    raw = text + "。请安排三餐和散步。"
    client.facts = proposal(raw, start="2026-12-30" if stale else "2027-01-06", quote=text)
    client.replies = [_receipt("可以先看本轮核对记录。")]
    trace = _trace(service, service.follow_up_chat(parent.session_id, raw))
    state = service.store.get(trace.session_id)
    assert not state.follow_up.archived_window
    if stale:
        assert "plan_window" in state.entry_profile["pending_fields"]
        assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
        assert FOOD not in client.order and MOVE not in client.order
    else:
        assert state.entry_profile["calendar"]["anchor"] == "2027-01-04"
        assert not state.entry_profile.get("pending_fields")
        assert trace.profile.plan_start_date == "2027-01-06" and trace.profile.plan_days == 2


@pytest.mark.parametrize("value,text", [
    ("2026-12-27", "从 2026 年 12 月 27 日起，排两天。"),
    ("2027-02-29", "从 2027 年 2 月 29 日起，排两天。"),
    ("today", "从 2026 年 12 月 30 日起，排两天。"),
    ("tomorrow", "从这周三起，排两天。"),
    ("next_calendar_week", "从下周三起，排两天。"),
    ("2026-12-30", "不是 2026 年 12 月 30 日到 31 日这两天。"),
])
def test_a_pending_start_cannot_silently_grant_an_expired_or_conflicting_start(value, text):
    client, service = services()
    parent = pending(client, service)
    client.facts = proposal(text, start=value)
    client.replies = [_receipt("需要再确认一次开始日期。")]
    trace = _trace(service, service.follow_up_chat(parent.session_id, text))
    assert "plan_window" in service.store.get(trace.session_id).entry_profile["pending_fields"]
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert FOOD not in client.order and MOVE not in client.order


def test_a_hold_cannot_turn_an_advisory_answer_into_an_edit():
    client, service = services()
    parent = pending(client, service)
    raw = "2026 年 12 月 30 日是星期几？只问一下，先别排。"
    client.facts = [task(raw, ask_only=True), _fact("plan_window", DAYS[0], raw)]
    client.replies = [_receipt("计划未更新。")]
    trace = _trace(service, service.follow_up_chat(parent.session_id, raw))
    assert "plan_window" in service.store.get(trace.session_id).entry_profile["pending_fields"]
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert FOOD not in client.order and MOVE not in client.order


def test_citation_of_pending_material_and_immediate_alert_cannot_grant_a_period():
    from core.group_reply import ReplyTarget
    client, service = services()
    parent = pending(client, service)
    raw = CONFIRM + "。" + REQUEST
    client.facts = proposal(raw, start=DAYS[0], quote=CONFIRM)
    client.replies = [_receipt("计划未更新。")]
    target = ReplyTarget(session_id=parent.session_id, kind="question")
    trace = _trace(service, service.follow_up_chat(parent.session_id, raw, reply_to=target))
    assert "plan_window" in service.store.get(trace.session_id).entry_profile["pending_fields"]
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    count = len(client.order)
    emergency = _trace(service, service.follow_up_chat(parent.session_id, "我现在胸痛，呼吸困难，还在冒冷汗。" + raw))
    assert len(client.order) == count and emergency.immediate_alerts
    assert not emergency.final_plan.meal_plan and not emergency.final_plan.exercise_and_schedule
