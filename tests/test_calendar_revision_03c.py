"""组长建议的改期必须有来源。验证运行中更正、协作黑板、终态与归档。"""
from datetime import date, timedelta

import pytest

from core.calendar_revision import _start, _target, proposal
from core.group_thread import group_thread
from core.local_archive import encode_turn, decode_turn
from core.schemas import UserHealthProfile
from tests.test_coordinator import FOOD, MOVE, Remote, _scope, _fact, _receipt, offline, _week
from tests.test_group_discussion_03c import post, room
from tests.test_team_continuity import _command
from tests.test_v2_meal_period import command


TODAY = date(2026, 12, 28)
NEW = "下周一1月4日"
ORIGINAL = "明天起排四天晚饭，不吃花生。"
CHANGE = f"我说错了，入职是{NEW}，不是明天。餐单改到这天开始，还是原来的天数。"


@pytest.mark.parametrize("quote,start,count", [
    ("下周一1月4日", "2027-01-04", 4), ("这周三", "2026-12-30", 5),
    ("2026年12月30日、31日", "2026-12-30", 2),
    ("12月31日和1月1日", "2026-12-31", 2), ("2026-12-31 至 2027-01-01", "2026-12-31", 2),
    ("2027-01-04", "2027-01-04", 3), ("1月4日", "2027-01-04", 4),
    ("明天", "2026-12-29", 3), ("明天周二", "2026-12-29", 3),
    ("下周一到周三", "2027-01-04", 3),
])
def test_explicit_period_evidence(quote, start, count):
    assert _start(quote, "改成" + quote + "。其余保留", TODAY, count).isoformat() == start


@pytest.mark.parametrize("raw,quote,days", [
    ("下周一1月3日", "下周一1月3日", 5), ("下周一1月3日", "下周一", 4),
    ("这周二12月31日", "12月31日", 4), ("下周三", "周三", 4),
    ("不是下周三", "下周三", 4), ("上周一", "周一", 3),
    ("2026年12月29日和30日", "12月29日", 2),
    ("12月30、31日", "12月30", 2), ("12月30日和31日", "12月30日和31日", 4),
    ("下周一起四天", "下周一起四天", 3), ("明天周三", "明天周三", 2),
    ("1月5号不对", "1月5号", 4), ("12月27日", "12月27日", 2),
    ("2027年2月29日", "2027年2月29日", 3), ("11:30", "11:30", 3),
])
def test_wrong_or_unbound_period(raw, quote, days):
    with pytest.raises(ValueError):
        _start(quote, raw, TODAY, days)


def test_one_meal_must_match_real_user_authorization():
    raw = "改到2026年12月30日、31日，再把第二天午餐的牛肉换成鸡蛋，其余五顿都不变。"
    meal = dict(day=2, slot="lunch", old="牛肉", new="鸡蛋")
    shift = dict(start_quote="2026年12月30日、31日", meal=meal)
    assert proposal(shift, raw) == shift
    assert _target(raw, shift, date(2026, 12, 30), 2)["target"] == ["2026-12-31", "lunch"]
    assert _target(raw.replace("换成", "换"), shift, date(2026, 12, 30), 2)["target"] == ["2026-12-31", "lunch"]
    for wrong in (dict(day=1), dict(day=True), dict(slot="dinner"), dict(old="猪肉"), dict(new="豆腐")):
        with pytest.raises(ValueError):
            _target(raw, dict(shift, meal={**meal, **wrong}), date(2026, 12, 30), 2)


@pytest.mark.parametrize("text", [
    "我记错了，周四晚上培训改到周五了，晚餐给我提前。",
    "说错了，周一早餐改到七点，周三不动。", "只把周三的午饭改到12:40，其他不动。",
    "下周一开始上课，我记错了午饭的地点。", "周四晚餐说错了，牛肉换成鸡蛋。",
    "只把这顿晚饭移到周五，日期别的都一样。", "我记错了，周三的签到时间是八点。",
    "请把第一天的早餐改到周三的下午。", "只把这次散步改为下周一。",
])
def test_meal_or_appointment_is_not_a_period_revision(text):
    from core.calendar_revision import _period_change
    assert not _period_change(text)


@pytest.mark.parametrize("raw,quote", [
    ("别把整份餐单日期改到下周一", "下周一"),
    ("我没说要把表的起点挪到下周一", "下周一"), ("原来定的是下周一，实际从下周二开始。", "下周一"),
    ("改到下周一也就是1月10日，天数相同", "下周一"), ("整期改到1月4日，1月5日开始。", "1月4日"),
    ("改期到明天（周三）开始。", "明天"), ("改期到1月4日，应该是周二。", "1月4日"),
    ("改到1月4日开始，三天", "1月4日"), ("整张表改到1月4日 开始3天", "1月4日"),
    ("改到下周一到周三，三天", "下周一"), ("日期改成1月4日到1月6日", "1月4日"),
    ("整段改到下周一，日期改为下周二", "下周一"), ("整期改到明天（1月3日）", "明天"),
    ("整期改到2027年1月3日和1月7日", "2027年1月3日"),
])
def test_start_quote_cannot_leave_out_the_conditions_that_invalidate_it(raw, quote):
    with pytest.raises(ValueError):
        _start(quote, raw, TODAY, 2)


@pytest.mark.parametrize("change", [
    "别把第二天午餐的牛肉换成鸡蛋", "先不要把第二天午餐的牛肉换成鸡蛋", "第二天午餐的牛肉换成鸡蛋羹",
    "第二天午餐的牛肉换成鸡蛋和菠菜", "第二天午餐的牛肉换成鸡蛋？", "第二天午餐的牛肉换成鸡蛋先不要做",
    "第二天午餐的牛肉换成鸡蛋，不对", "第二天午餐的牛肉换成鸡蛋，第一天晚餐换成米饭",
    "第二天午餐的牛肉换成鸡蛋，再给我加一份配菜", "第二天午餐的牛肉换成鸡蛋，早餐提前十分钟",
])
def test_mixed_edit_requires_one_complete_unambiguous_food_change(change):
    raw = "把表格日期改到12月30日、31日。" + change + "。"
    proposal_ = dict(start_quote="12月30日、31日", meal=dict(day=2, slot="lunch", old="牛肉", new="鸡蛋"))
    for candidate in (proposal_, dict(start_quote="12月30日、31日")):
        with pytest.raises(ValueError):
            _target(raw, candidate, date(2026, 12, 30), 2)


def test_cost_question_alone_does_not_make_an_explicit_move_hypothetical():
    from core.calendar_revision import _ambiguous, _period_change
    raw = "把整张表移到1月4日开始，还是原来的两天。每天多少钱？"
    assert _period_change(raw, "1月4日") and not _ambiguous(raw)
    assert _start("1月4日", raw, TODAY, 2) == date(2027, 1, 4)
    assert _target(raw, dict(start_quote="1月4日"), date(2027, 1, 4), 2) == {}
    for raw in ("如果改期到1月4日。每天多少钱？", "把整张表移到1月4日要多少钱？",
                "能否改到1月4日？", "改到1月4日。会不会赶不上？"):
        assert _ambiguous(raw)


def during_request(*, phase="entry", change=CHANGE, shift=NEW, mode="adjust", lock=False):
    client = Remote()
    service = client.service(inline=False)
    service._clock = lambda: TODAY
    client.facts = [_scope(ORIGINAL, FOOD, ask_only=False),
                    _fact("plan_window", "tomorrow", "明天起"),
                    _fact("plan_duration", 4, "四天"),
                    _fact("dietary_preferences", ["不吃花生"], "不吃花生")]
    client.roles[FOOD] = [post("我先核对原餐时。")] if phase == FOOD else []
    client.replies = [_receipt("我会按最后的日期核对。")] * 2
    client.pause_at = phase
    profile = UserHealthProfile(raw_text=ORIGINAL, **({"plan_start_date": "2026-12-29"} if lock else {}))
    sid = service.start_chat(profile).session_id
    try:
        assert client.arrived.wait(10)
        impact = dict(disposition=mode, domains=["diet", "calendar"], diet="review")
        client.facts = [_fact("change_scope", impact, change),
                        _scope(change, FOOD, ask_only=mode == "consult",
                               **({"reschedule": dict(start_quote=shift)} if shift else {}))]
        client.roles[FOOD] = [_command("calculate_meal_or_plan",
                              **command(slots=["dinner"], authorization_quote=ORIGINAL)),
                              post("四份晚餐都按新的上班日期核过了。")]
        client.replies = [_receipt("晚餐已调整为一月四日起的四晚。", 4)] * 2
        service.update_condition(sid, change)
    finally:
        client.resume.set()
    service.wait(sid, 20)
    return client, service.store.get(sid)


@pytest.mark.parametrize("phase", ["entry", FOOD])
def test_latest_authorized_period_replans_instead_of_relabelling_a_menu(phase):
    client, state = during_request(phase=phase)
    assert state.status == "completed"
    revision, = state.condition_changes
    assert revision.before_profile.plan_start_date == "2026-12-29"
    assert revision.after_profile.plan_start_date == state.profile.plan_start_date == "2027-01-04"
    assert state.profile.dietary_preferences == ["不吃花生"]
    assert state.profile.plan_days == 4
    assert not state.entry_profile.get("calendar_hold")
    assert revision.target_experts == [FOOD]
    messages = [m for role, m in client.seen if role == FOOD]
    assert room(messages[-1])["revised_period"]["quote"] == NEW
    assert state.final_plan.meal_plan
    assert list(state.final_plan.meal_plan.daily_plans) == [f"2027-01-0{i}" for i in range(4, 8)]
    saved = decode_turn(encode_turn(state))
    proof = saved.entry_profile["calendar"]
    assert proof["quote"] == NEW and proof["previous_start"] == "2026-12-29"
    source, = (e for e in saved.evidences if e.evidence_id == proof["evidence_id"])
    assert source.source_ref == "condition_changes.0.new_condition_text" and source.snippet == CHANGE
    assert all("2026-12-29" not in str(m) for card in group_thread(saved)["cards"].values()
               for m in card.get("meals", ()))


@pytest.mark.parametrize("kwargs", [
    {"shift": None}, {"lock": True}, {"shift": "下周二"}, {"mode": "consult"},
    {"change": f"如果改到{NEW}，能行吗？"}, {"change": f"我妈妈改到{NEW}。"},
    {"change": f"先别改，下周一1月4日还没确定。"}, {"change": "改到下周一1月3日。", "shift": "下周一1月3日"},
])
def test_interruption_without_valid_authorization_never_moves_the_dates(kwargs):
    client, state = during_request(**kwargs)
    assert state.status == "completed" and state.profile.plan_start_date == "2026-12-29"
    assert not state.entry_profile.get("revised_period")
    assert not state.final_plan.meal_plan


@pytest.mark.parametrize("message,signal", [
    ("日历仍是旧日期，暂时别照这份表。", {}),
    ("计划窗口还没改好，请先确认。", {}),
    ("没能改到你入住的日期。", {}),
    ("暂不发布，请先让组长核对。", {"period_mismatch": True}),
])
def test_real_expert_objection_stops_an_otherwise_replayable_week(message, signal):
    client = Remote()
    service = client.service()
    raw = "排一周的三餐，直接发到群里。"
    client.facts = [_scope(raw, FOOD, MOVE, coupled=True, ask_only=False, show=["meals"])]
    client.roles[FOOD] = [_week(raw), post(message, "coordinate", **signal)]
    client.replies = [_receipt("已全部核验，可以照着吃。", meals=21)]
    trace = client.begin(service, raw)
    state = service.store.get(trace.session_id)
    assert state.status == "completed"
    assert state.entry_profile.get("calendar_hold")
    assert len(trace.artifacts[0].structured_artifact.daily_plans) == 7
    assert not state.final_plan.meal_plan and not state.final_plan.exercise_and_schedule
    assert not state.published_menu_id and not state._available_menu
    assert "未发布" in state.final_plan.summary_markdown and "照着吃" not in state.final_plan.summary_markdown
    assert MOVE not in client.order and "writer" not in client.order
    assert not any(card.get("public_text") for card in group_thread(state)["cards"].values())
    assert "排期依据" in state.dispatch_logs[-1].reason
