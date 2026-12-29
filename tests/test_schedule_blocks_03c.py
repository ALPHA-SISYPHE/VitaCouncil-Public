"""同一事项重复占用须核对整份提案，所有输入均由本地合成。"""
from copy import deepcopy
from datetime import date

import pytest

from core.local_archive import decode_turn, encode_turn
from core.profile_extract import _repair_schedule, _validated, verify_entry_provenance
from core.schedule_blocks import validated_blocks
from tests.test_profile_extraction import proposal
from tests.test_v31_relative_schedule import joint, read


_WEEK = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_PAIRS = (("08:05", "10:00"), ("13:30", "15:20"))
_TIMES = "08:05到10:00和13:30到15:20"
_SOURCE = "周一周四都是" + _TIMES + "要监考"
_TODAY = date(2026, 12, 27)


def _rows(days=("Mon", "Thu"), label="监考", pairs=_PAIRS):
    return [dict(day_of_week=day, label=label, start_time=a, end_time=b, is_fixed=True)
            for day in days for a, b in pairs]


@pytest.mark.parametrize("text", [
    _SOURCE,
    "我周一和周四都要监考，上午八点零五分到十点、下午一点半到三点二十",
    "星期一、星期四上午8点05分—10点及下午1点半至3点20分，都要监考",
    "本人礼拜一礼拜四都有 08：05～10：00 和 13：30～15：20 监考",
    "下周一、周四这两天都监考，08:05-10:00、13:30-15:20",
    "每周一、周四均为08:05-10:00以及13:30-15:20监考",
    "周一周四每天都要监考，13:30至15:20，08:05至10:00",
    "周一周四都要监考，早八点零五到十点、下午一点半到三点二十，这四段都避开",
])
def test_complete_proposals_respect_weekdays_minutes_and_order(text):
    proposed = _rows()[::-1]
    original = deepcopy(proposed)
    parsed = validated_blocks(proposed, text, text)
    assert proposed == original
    assert parsed == [dict(row, end_day_of_week=None) for row in proposed]


@pytest.mark.parametrize("scope,days", [
    ("周一至周三", _WEEK[:3]),
    ("星期六到星期一", ("Sat", "Sun", "Mon")),
    ("工作日", _WEEK[:5]),
    ("每天", _WEEK),
])
def test_entire_repeat_set_is_checked_even_for_more_than_two_periods(scope, days):
    raw = scope + "都要值守，08:05–10:00、13:30–15:20和19:00–21:00"
    values = _rows(days, "值守", (*_PAIRS, ("19:00", "21:00")))
    assert len(validated_blocks(values, raw, raw)) == 3 * len(days)
    with pytest.raises(ValueError):
        validated_blocks(values[:-1], raw, raw)


@pytest.mark.parametrize("dates", [
    "2026-12-28和2026-12-31",
    "2026-12-28（周一）、2026-12-31（星期四）",
])
def test_each_explicit_date_is_bound_and_cannot_turn_into_a_weekly_recurrence(dates):
    raw = dates + "都是" + _TIMES + "要监考"
    values = [dict(row, date="2026-12-28" if row["day_of_week"] == "Mon" else "2026-12-31")
              for row in _rows()]
    assert len(validated_blocks(values, raw, raw)) == 4
    for changed in (_rows(), [*values[:-1], dict(values[-1], date="2027-01-07")]):
        with pytest.raises(ValueError):
            validated_blocks(changed, raw, raw)


@pytest.mark.parametrize("mutation", [
    {"day_of_week": "Tue"}, {"date": "2026-12-28"}, {"is_fixed": False}, {"is_fixed": 1},
    {"end_day_of_week": "Tue"}, {"extra": True}, {"label": "监"}, {"label": "考试"},
    {"start_time": "08:00"}, {"end_time": "10:05"}, {"start_time": "01:30"},
    {"end_time": "15:20"}, {"day_of_week": None}, {"repeat": dict(every_minutes=60)},
])
def test_one_bad_row_rejects_the_whole_matrix(mutation):
    values = _rows()
    values[0].update(mutation)
    with pytest.raises(ValueError):
        validated_blocks(values, _SOURCE, _SOURCE)


@pytest.mark.parametrize("broken", [
    [], _rows()[:1], _rows()[:2], _rows()[::2], _rows()[:-1], _rows() + _rows()[:1],
    [*_rows()[:-1], _rows()[0]], [{k: v for k, v in row.items() if k != "is_fixed"} for row in _rows()],
])
def test_no_automatic_completion_or_duplicate_acceptance(broken):
    with pytest.raises(ValueError):
        validated_blocks(broken, _SOURCE, _SOURCE)


@pytest.mark.parametrize("raw,quote", [
    ("我同事" + _SOURCE, _SOURCE), ("她说，" + _SOURCE, _SOURCE), ("不是我，" + _SOURCE, _SOURCE),
    ("如果" + _SOURCE, _SOURCE), ("原来" + _SOURCE, _SOURCE), ("小李" + _SOURCE, _SOURCE),
    (_SOURCE + "？", _SOURCE), (_SOURCE + "取消了", _SOURCE), (_SOURCE + "。后来改了。", _SOURCE),
    (_SOURCE + "，不过周四下午不用。", _SOURCE), (_SOURCE + "。周一上午空出来了。", _SOURCE),
    (_SOURCE + "，这三段都避开。", _SOURCE), (_SOURCE + "，周一除外。", _SOURCE),
    (_SOURCE, _SOURCE[2:]), (_SOURCE, _SOURCE[:-1]), (_SOURCE, _SOURCE.split("和")[0]),
    ("下" + _SOURCE, _SOURCE), (_SOURCE + "。" + _SOURCE, _SOURCE),
    ("周一周四都要监考，" + _TIMES, "周一周四都要监考，08:05到10:00"),
])
def test_shortened_source_cannot_hide_qualifications(raw, quote):
    with pytest.raises(ValueError):
        validated_blocks(_rows(), quote, raw)


@pytest.mark.parametrize("text", [
    "周一周四分别" + _TIMES + "监考", "周一周四" + _TIMES + "监考",
    "周一或周四都是" + _TIMES + "监考", "周一周四都有08:05到10:00或13:30到15:20监考",
    "周一周四都有08:05到10:00监考，13:30到15:20上课", "周一周四都是" + _TIMES + "不监考",
    "周一周四都有八点零五到十点、下午一点半到三点二十监考",
    "周一周四都有上午八点零五到十点和一点半到三点二十监考",
    "周一周四都有08:05到10:00、13:30到15:20左右监考",
    "周一周四都有08:05到10:00、13:30到15:20监考，16:00还有事",
    "周一周四都有08:05到10:00、13:30到15:20去监考室",
    "周一周四都有08:05到10:00、13:30到15:20小李监考",
])
def test_no_inferred_meridiem_ownership_event_or_unstated_repeat(text):
    with pytest.raises(ValueError):
        validated_blocks(_rows(), text, text)


@pytest.mark.parametrize("label", ["空闲", "有空", "空档", "可用", "个人支配", "休息", "午休", "训练", "快走", "早餐"])
def test_availability_or_requests_must_not_be_marked_busy(label):
    raw = "周一周四都是" + _TIMES + label
    with pytest.raises(ValueError):
        validated_blocks(_rows(label=label), raw, raw)


@pytest.mark.parametrize("raw", [
    "周一周四都要监考，08:05到10:00", "周一" + _TIMES + "要监考",
    "周一周四都有事。08:05到10:00和13:30到15:20在机房", "明天08:05到10:00和13:30到15:20监考",
    "周一周四08:05到10:00和13:30到15:20每小时都要记录五分钟",
    "周一上午八点至十点值班。周四下午一点至三点开会。",
])
def test_single_independent_and_periodic_cases_are_passed_back_to_existing_handlers(raw):
    assert validated_blocks(_rows(), raw, raw) is None


def test_integrated_first_pass_replays_every_item_and_does_not_retry():
    raw = "请给我安排两天的饮食和活动。" + _SOURCE + "，这四段都避开。"
    facts = [joint(raw), proposal("fixed_schedule", _rows(), _SOURCE)]
    state, model = read(raw, facts, today=_TODAY)
    assert len(model.calls) == 1 and not state.entry_profile.get("schedule_review_pending")
    profile = decode_turn(encode_turn(state)).profile
    assert len(profile.fixed_schedule) == 4
    proof = verify_entry_provenance(profile)
    assert proof["paths"]["fixed_schedule"]["quote"] == _SOURCE
    row = proof["paths"]["fixed_schedule"]
    profile.fixed_schedule[0].start_time = row["value"][0]["start_time"] = "08:00"
    profile.entry_evidence[row["evidence_id"]]["value"][0]["start_time"] = "08:00"
    assert "fixed_schedule" not in verify_entry_provenance(profile)["accepted_paths"]


def test_integrated_repair_is_metered_and_never_uses_a_partial_replacement():
    first = proposal("fixed_schedule", _rows()[:2], _SOURCE)
    full = proposal("fixed_schedule", _rows(), _SOURCE)
    state, model = read(_SOURCE, [joint(_SOURCE), first], [full], today=_TODAY)
    assert len(model.calls) == 2 and len(state.profile.fixed_schedule) == 4
    invalid, calls = read(_SOURCE, [joint(_SOURCE), first], [first], today=_TODAY)
    assert len(calls.calls) == 2 and not invalid.profile.fixed_schedule
    assert invalid.entry_profile["schedule_review_pending"]
    absent = {"facts": []}
    assert not _repair_schedule(absent, _SOURCE, None, "offline", can_retry=False, schedule_today=_TODAY)
    assert absent == {"facts": []}
    with pytest.raises(ValueError):
        _validated("fixed_schedule", _rows()[:2], _SOURCE, _SOURCE)


_CAMPUS = "我在学校做迎新，"
_DUTIES = "周三周四都是08:00到10:00和13:00到17:00要签到值班"
_SHIFTS = (("08:00", "10:00"), ("13:00", "17:00"))


def _duty_rows(label="签到值班"):
    return _rows(("Wed", "Thu"), label, _SHIFTS)


@pytest.mark.parametrize("background", [
    _CAMPUS, "我目前在实验室做实验，", "本人在园区参加培训，", "我自己在公司，", "我在车站做志愿服务,",
])
@pytest.mark.parametrize("label", ["签到值班", "值班", "要签到值班"])
@pytest.mark.parametrize("whole", [True, False])
def test_stated_location_and_activity_do_not_replace_the_actual_event(background, label, whole):
    sentence = background + _DUTIES + "。"
    quote = sentence if whole else _DUTIES
    raw = "这周三周四请排好两天的三餐和活动。" + sentence + "想每天白天有两次短距离散步。"
    result = _validated("fixed_schedule", _duty_rows(label), quote, raw)
    assert result == [dict(row, end_day_of_week=None) for row in _duty_rows(label)]
    assert all("date" not in row for row in result)


@pytest.mark.parametrize("label", [
    "迎新", "在学校", "迎新值班", "签到", "签", "班", "排班", "学校签到", "上班", "打卡值班",
])
def test_explicit_self_background_never_licenses_invented_or_shortened_event(label):
    raw = _CAMPUS + _DUTIES
    with pytest.raises(ValueError):
        _validated("fixed_schedule", _duty_rows(label), raw, raw)


@pytest.mark.parametrize("event", ["小李值班", "老师签到值班", "班长监考", "搭档开会", "我们轮流签到"])
def test_model_cannot_include_another_subject_in_the_label_to_bypass_ownership(event):
    quote = _DUTIES.replace("签到值班", event)
    with pytest.raises(ValueError):
        _validated("fixed_schedule", _duty_rows(event), quote, _CAMPUS + quote)


@pytest.mark.parametrize("background", [
    "我同学在学校做迎新，", "我在学校替同事报备，", "我在学校看了小李的排班，", "我在学校代报，",
    "同伴在学校做迎新，", "在学校做迎新，", "我在学校听说，", "我在学校问了一下，",
    "我在学校看到通知，", "我在学校做迎新，不过老师，", "我在学校不做迎新，", "我在学校本来做迎新，",
    "我在学校也许要做迎新，", "我在学校做迎新换班，", "我在学校有空，", "我在学校没安排，",
    "如果我在学校做迎新，", "原来我在学校做迎新，", "我在学校做迎新但小王，", "小李说我在学校做迎新，",
])
def test_background_cannot_hide_a_contradiction_or_someone_elses_duties(background):
    raw = background + _DUTIES
    for quote in (raw, _DUTIES):
        with pytest.raises(ValueError):
            _validated("fixed_schedule", _duty_rows(), quote, raw)


@pytest.mark.parametrize("qualifier", [
    "刚才写错了", "上面说反了", "先前那条作废", "后来改了", "改到周五了", "改成下午了", "那不算数",
    "不过周四不值班", "周三上午不用", "其中一段轮换", "这四段是小王的", "后两段免了", "这四段换人了",
    "周三下午空出来了", "其实只有三段", "后来我请假了", "没有这回事", "已经撤掉了", "四段均待定",
    "签到值班改了，帮我排餐", "如果周四不用签到就安排散步", "值班不算，请给我看每天餐费",
    "不是我在值班", "其中一段要同事替班", "四段都改为出去散步", "这四段不需要了，午饭照旧",
    "下半天临时不来了", "后面那段要改", "四段只算前三段", "这三段都避开", "周四轮到小李值班",
])
@pytest.mark.parametrize("position", ["before", "after", "same"])
def test_rest_of_message_cannot_retract_the_schedule_behind_a_short_quote(qualifier, position):
    raw = {"before": qualifier + "。" + _CAMPUS + _DUTIES,
           "after": _CAMPUS + _DUTIES + "。" + qualifier,
           "same": _CAMPUS + _DUTIES + "，" + qualifier}[position] + "。"
    with pytest.raises(ValueError):
        _validated("fixed_schedule", _duty_rows(), _DUTIES, raw)


@pytest.mark.parametrize("extra", [
    "每天餐费只有55元", "请分别给我看餐费和总价", "如果食堂关门，就点外卖", "除了芹菜，其他菜都能吃",
    "晚饭改成外卖", "不需要排早饭", "有空帮我看一下预算", "如果方便帮我安排散步",
    "只有两次散步", "走路还是快走可以再商量", "如果有必要再改运动强度",
])
@pytest.mark.parametrize("position", ["before", "after", "same"])
def test_unrelated_budget_food_or_activity_qualification_does_not_invalidate_duties(extra, position):
    raw = {"before": extra + "。" + _CAMPUS + _DUTIES,
           "after": _CAMPUS + _DUTIES + "。" + extra,
           "same": _CAMPUS + _DUTIES + "，" + extra}[position] + "。"
    assert len(_validated("fixed_schedule", _duty_rows("值班"), _DUTIES, raw)) == 4


@pytest.mark.parametrize("error", [
    "date", "silent_day", "missing", "extra", "one_time", "missing_day", "hidden_prefix",
    "invented_event", "one_label", "times", "wrong_minute", "partial_event", "clock_omitted",
])
def test_self_prefix_does_not_weaken_cross_product_or_source_checks(error):
    raw, quote = _CAMPUS + _DUTIES + "。", _DUTIES
    rows = _duty_rows()
    if error == "date":
        rows[0]["date"] = "2026-12-30"
    elif error == "silent_day":
        raw = raw.replace("都是", "")
        quote = quote.replace("都是", "")
    elif error == "missing":
        rows.pop()
    elif error == "extra":
        rows.append(rows[0].copy())
    elif error == "one_time":
        rows[1]["end_time"] = "17:15"
    elif error == "missing_day":
        rows[1]["day_of_week"] = "Thu"
    elif error == "hidden_prefix":
        quote = "学校做迎新，" + _DUTIES
    elif error == "invented_event":
        rows = _duty_rows("签到值守")
    elif error == "one_label":
        rows[2]["label"] = "值班"
    elif error == "times":
        rows[0]["start_time"], rows[-1]["start_time"] = rows[-1]["start_time"], rows[0]["start_time"]
    elif error == "wrong_minute":
        rows[0]["start_time"] = "08:01"
    elif error == "partial_event":
        quote = _DUTIES[:-2]
    elif error == "clock_omitted":
        quote = _DUTIES.split("和")[0]
    with pytest.raises(ValueError):
        _validated("fixed_schedule", rows, quote, raw)


@pytest.mark.parametrize("whole,label", [(True, "签到值班"), (False, "值班")])
def test_complete_joint_plan_and_reloaded_evidence_preserve_four_shifts(whole, label):
    from tests.test_v31_weekday_confirmation import DAYS, FOOD, MOVE, _fact, _receipt, _scope, services
    from tests.test_v2_meal_period import command, rotation
    from tests.test_team_continuity import _command
    first = "这周三周四两天帮我安排三餐和散步。"
    duties = _CAMPUS + _DUTIES + "。"
    goal = "每天白天两次散步，每次15分钟"
    raw = first + duties + goal + "。每天餐费别过55，早晚在家吃，中午在食堂。把六顿和每天的餐钱、四次散步发群里。"
    quote = duties if whole else _DUTIES
    client, service = services()
    client.facts = [
        _scope(raw, FOOD, MOVE, ask_only=False, coupled=True, show=["activities", "daily_costs", "meals"]),
        _fact("plan_window", "weekday", first), _fact("plan_duration", 2, "这周三周四两天"),
        _fact("fixed_schedule", _duty_rows(label), quote), _fact("daily_budget_rmb", 55, "每天餐费别过55"),
        _fact("constraints", ["早晚在家吃，中午在食堂"], "早晚在家吃，中午在食堂"), _fact("goals", [goal], goal),
    ]
    args = command(authorization_quote=raw, rotation=[rotation(slot, scene="canteen" if slot == "lunch" else "home")
                   for slot in ("breakfast", "lunch", "dinner")])
    client.roles[FOOD] = [_command("calculate_meal_or_plan", **args), "已核算。"]
    sessions = [dict(date=day, start_time=start, duration_min=15, exercise="散步")
                for day in DAYS for start in ("10:15", "11:10")]
    client.roles[MOVE] = [_command("commit_fitness_plan", scope="partial_week", knee_injury=False,
                          sessions=sessions, constraints=dict(scene="outdoor", equipment="none", intensity="low")),
                          "已避开值班时段。"]
    client.replies = [_receipt("两天的三餐和散步都已安排。", 6, 4)]
    trace = client.begin(service, raw)
    state = decode_turn(encode_turn(service.store.get(trace.session_id)))
    assert client.order.count("entry") == 1
    assert not state.entry_profile.get("schedule_review_pending") and not state.entry_profile.get("pending_fields")
    assert (state.profile.plan_start_date, state.profile.plan_days, state.profile.daily_budget_rmb) == (DAYS[0], 2, 55)
    assert state.profile.constraints == ["早晚在家吃，中午在食堂"] and state.profile.goals == [goal]
    proof = verify_entry_provenance(state.profile)["paths"]["fixed_schedule"]
    assert proof["quote"] == quote
    assert proof["value"] == [dict(r, end_day_of_week=None) for r in _duty_rows(label)]
    assert len(state.profile.fixed_schedule) == 4
    meals = trace.final_plan.meal_plan.daily_plans
    assert list(meals) == DAYS and all(len(day.meals) == 3 and day.total_cost_rmb <= 55 for day in meals.values())
    walks = trace.final_plan.exercise_and_schedule.exercise_sessions
    assert [(s.date, s.start_time, s.end_time) for s in walks] == [
        (day, a, b) for day in DAYS for a, b in [("10:15", "10:30"), ("11:10", "11:25")]]
    for scheduled in [*walks, *(meal for day in meals.values() for meal in day.meals)]:
        assert all(scheduled.end_time <= a or b <= scheduled.start_time for a, b in _SHIFTS)
