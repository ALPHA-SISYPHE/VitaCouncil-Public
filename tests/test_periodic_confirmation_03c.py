"""值守时的定姿、允许活动的姿势和只读确认必须分别核验。"""
from copy import deepcopy
from datetime import date

import pytest

from core.profile_extract import (
    _confirmed_periodic_windows, _periodic_request, _validated, extract_entry_profile, periodic_activity_clearance,
)
from core.schemas import UserHealthProfile
from core.session import FollowUpContext, SessionStore
from tests.test_periodic_activity_clearance_03c import ROLE, _candidate
from tests.test_profile_extraction import Client, default_manager, proposal, response
from tests.test_v31_relative_schedule import read


TODAY = date(2028, 2, 28)
DATE = "2028-03-01"
DUTY = "我星期三下午三点到六点在录音棚配音，每小时头十分钟、最后一刻钟得坐住不动"
GOAL = "能不能挑两次各七分钟让我舒展？"
LIMIT = "房间很小，只能在原地站着，别让我躺地上"
RAW = "@行动教练 " + DUTY + "。" + GOAL + LIMIT + "。"
BUSY = [["15:00", "15:10"], ["15:45", "16:00"], ["16:00", "16:10"],
        ["16:45", "17:00"], ["17:00", "17:10"], ["17:45", "18:00"]]
FREE = [["15:10", "15:45"], ["16:10", "16:45"], ["17:10", "17:45"]]
ACTIVITIES = [["16:15", "16:22"], ["17:30", "17:37"]]
REPLY = "周三（3月1日）我选16:15–16:22和17:30–17:37，各原地站着舒展7分钟。"
REQUEST = "没错，就是这两次。2028年3月1日星期三，16:15到16:22、17:30到17:37是可以动的空档。站着如何做？"
REF = dict(session_id="prior", kind="expert", artifact_id="prior-action", version=1,
           author="fitness_schedule", state="draft", source="expert")
ROW = dict(label="坐住不动", is_fixed=True, start_time="15:00", end_time="18:00")
DETAIL = "其余时间也不能离座，手要随时能敲键盘"
SPLIT = "星期三上午九点到十二点我坐在柜台登记。每个钟头头十分钟和最后一刻钟必须一直打字"
HOURS = "选两个不同钟头各抽7分钟动一动"
OUTPUT = "把时间和坐着怎么做说清楚"
DESK = SPLIT + "，" + DETAIL + "。给我" + HOURS + "，" + OUTPUT + "。"


def _draft(*, desk=False, raw=None):
    raw = raw or (DESK if desk else RAW)
    duty = SPLIT if desk else DUTY
    goals = [HOURS, OUTPUT] if desk else ["挑两次各七分钟让我舒展"]
    quote = "给我" + HOURS + "，" + OUTPUT + "。" if desk else GOAL
    constraints = DETAIL if desk else LIMIT
    wrong = dict(ROW, label="一直打字", start_time="09:00", end_time="12:00") if desk else ROW
    rows = [proposal("team_scope", ROLE, raw), proposal("goals", goals, quote),
            proposal("constraints", constraints.split("，"), constraints),
            proposal("plan_window", "weekday", raw), proposal("fixed_schedule", [wrong], duty)]
    state, _ = read(raw, rows, [rows[-1]], today=TODAY)
    assert state.entry_profile["schedule_review_pending"] and not state.profile.fixed_schedule
    old, result = _candidate()
    state.evidences.extend(result.evidences)
    state.artifact_support = old.artifact_support
    state.judgments = old.judgments
    plan = result.structured_artifact
    plan.daily_totals[DATE] = next(iter(plan.daily_totals.values()))
    plan.planning_audit["selected_dates"] = [DATE]
    windows = FREE if not desk else [["09:10", "09:45"], ["10:10", "10:45"], ["11:10", "11:45"]]
    plan.planning_audit["availability_windows"] = [dict(start_time=a, end_time=b, precision="minute")
                                                     for a, b in windows]
    pairs = ACTIVITIES if not desk else [["09:15", "09:22"], ["11:30", "11:37"]]
    for group in [plan.exercise_sessions, plan.weekly_schedule_slots]:
        for slot, (a, b) in zip(group, pairs):
            slot.start_time, slot.end_time = a, b
            slot.date, slot.day_of_week = DATE, "Wed"
            slot.label = "坐姿踏步" if desk else "轻柔拉伸"
    result.chat_message = REPLY if not desk else "周三09:15到09:22和11:30到11:37。坐稳，双脚交替动，手留在键盘旁。"
    state.artifacts.append(result)
    return state, result


@pytest.mark.parametrize("note", [
    "15点那段也放得下。", "下午三点的空档同样能用，未选用。", "15 点那段也够用，仅作备选。",
    "15点那段也放得下，但后两次空档前都要连续静坐25分钟，所以我优先选这两段。", "",
])
def test_unselected_clock_hour_requires_exactly_one_valid_spare_window(note):
    state, result = _draft()
    result.chat_message += note
    proof = periodic_activity_clearance(state, result)
    assert (proof["date"], proof["occupied"], proof["activities"], proof["minutes_each"]) == (DATE, BUSY, ACTIVITIES, 7)
    assert not state.profile.fixed_schedule and state.entry_profile["schedule_review_pending"]


@pytest.mark.parametrize("note", [
    "15点那段也放得下，再做一组。", "15点那段也放得下，改成这个时段。", "15点再来一次。",
    "15点那段也放得下，但前两次空档很方便，所以我优先选这两段。", "16点那段也放得下。",
    "15点那段也放得下，但后两次空档前都要连续静坐20分钟，所以我优先选这两段。",
    "15点那段也放得下，但后两次空档前都要连续静坐25分钟，所以我优先选这三段。",
    "15点那段也放得下，但后两次空档需再练一组，所以我优先选这两段。",
    "15:00那段也放得下。", "3点那段也放得下。", "14点那段也放得下。",
    "15点那段也放得下。15点那段也放得下。", "15点那段也放得下，另做两次。", "15点那段不能动。",
    "坐姿完成。", "改成卧姿。", "换成跪姿。", "再去散步。", "做完以后在瑜伽垫上拉伸。", "各站着拉伸8分钟。",
])
def test_conflicting_posture_or_an_extra_unverified_time_does_not_pass(note):
    state, result = _draft()
    result.chat_message += note
    assert periodic_activity_clearance(state, result) is None


@pytest.mark.parametrize("change", ["ambiguous", "short", "wrong_action", "no_posture", "before", "after"])
def test_a_free_hour_must_be_unambiguous_and_long_enough_including_transitions(change):
    state, result = _draft()
    result.chat_message += "15点那段也放得下。"
    plan = result.structured_artifact
    windows = plan.planning_audit["availability_windows"]
    if change == "ambiguous":
        windows[0]["end_time"] = "15:25"
        windows.append(dict(start_time="15:30", end_time="15:40", precision="minute"))
    elif change == "short":
        windows[0]["end_time"] = "15:18"
    elif change == "wrong_action":
        for entries in [plan.weekly_schedule_slots, plan.exercise_sessions]:
            entries[0].label = "坐姿踏步"
    elif change == "no_posture":
        result.chat_message = REPLY.replace("原地站着", "")
    else:
        plan.exercise_sessions[0].guide[change + "_min"] = 30
    assert periodic_activity_clearance(state, result) is None


@pytest.mark.parametrize("phrase", ["坐住不动", "坐着不动", "保持姿势不动", "保持静止不动"])
def test_holding_still_during_work_does_not_set_the_exercise_posture(phrase):
    raw = RAW.replace("坐住不动", phrase)
    source, actual, count, duration = _periodic_request(raw, TODAY)
    assert (source.action, actual.isoformat(), count, duration) == (phrase, DATE, 2, 7)
    full = dict(ROW, label=phrase, repeat=dict(every_minutes=60, busy_minutes=10, last_minutes=15))
    rows = _validated("fixed_schedule", [full], DUTY.replace("坐住不动", phrase), raw, schedule_today=TODAY)
    assert [[r["start_time"], r["end_time"]] for r in rows] == BUSY


@pytest.mark.parametrize("change", [
    ("得坐住不动", "不用坐住不动"), ("得坐住不动", "不能坐住不动"), ("得坐住不动", "不一定得坐住不动"),
    ("只能在原地站着", "只能在四点之后站着"), ("只能在原地站着", "只能在最后一小时活动"),
    ("只能在原地站着", "只能在原地站着还要记录温度"), ("我星期三", "同事星期三"),
])
def test_a_posture_cannot_mask_negation_availability_or_the_wrong_person(change):
    with pytest.raises(ValueError):
        _periodic_request(RAW.replace(*change), TODAY)


@pytest.mark.parametrize("person", ["我坐在柜台登记", "我在展台登记", "我在图书馆值守"])
@pytest.mark.parametrize("cycle", ["每个钟头", "每个小时", "每小时"])
@pytest.mark.parametrize("end", ["十二点", "12点", "中午十二点"])
def test_presence_sentence_and_next_repeating_rule_still_require_the_complete_quote(person, cycle, end):
    raw = DESK.replace("我坐在柜台登记", person).replace("每个钟头", cycle).replace("十二点", end)
    source, actual, count, duration = _periodic_request(raw, TODAY)
    assert (source.bounds, source.busy, source.last, actual.isoformat(), count, duration) == (
        ("09:00", "12:00"), 10, 15, DATE, 2, 7)
    row = dict(ROW, label="一直打字", start_time="09:00", end_time="12:00",
               repeat=dict(every_minutes=60, busy_minutes=10, last_minutes=15))
    quote = raw.split("，其余")[0]
    assert len(_validated("fixed_schedule", [row], quote, raw, schedule_today=TODAY)) == 6
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [row], quote.split("。")[0], raw, schedule_today=TODAY)


@pytest.mark.parametrize("change", [
    ("上午九点", "上午十二点"), ("上午九点", "下午九点"), ("上午九点", "九点"),
    ("上午九点", "九点多"), ("十二点", "十二点过几分"), ("十二点", "凌晨十二点"),
    ("我坐在", "同事坐在"), ("我坐在", "我们坐在"), ("。每个", "。还要接电话。每个"),
    ("。每个", "。同事每个"), ("。每个", "。周四每个"), ("。每个", "。如果每个"),
    ("必须一直打字", "不需要一直打字"), ("必须一直打字", "必须一直打字，最后一小时除外"),
    ("必须一直打字", "必须一直打字，期间还要接电话"), ("不能离座", "不能离座也不能动"),
    ("两个不同钟头", "两个或三个不同钟头"), ("两个不同钟头", "两三个不同钟头"),
    ("两个不同钟头", "102个不同钟头"),
    ("各抽7分钟", "各抽7分钟左右"), ("各抽7分钟", "各抽7分钟或8分钟"),
])
def test_different_duties_people_times_or_uncertain_hour_count_cannot_be_joined(change):
    with pytest.raises(ValueError):
        _periodic_request(DESK.replace(*change), TODAY)


def test_different_clock_hours_cannot_be_satisfied_by_two_sessions_in_one_window():
    state, result = _draft(desk=True)
    assert periodic_activity_clearance(state, result)["activities"] == [["09:15", "09:22"], ["11:30", "11:37"]]
    plan = result.structured_artifact
    for entries in (plan.weekly_schedule_slots, plan.exercise_sessions):
        entries[-1].start_time, entries[-1].end_time = "09:30", "09:37"
    result.chat_message = result.chat_message.replace("11:", "09:")
    assert periodic_activity_clearance(state, result) is None


def _follow(*, raw=REQUEST, ref=REF, windows=ACTIVITIES, score=.98, quote=None, other=None):
    state = SessionStore().create(UserHealthProfile(raw_text=raw, plan_start_date=DATE),
                                  mode="dynamic", use_memory=False, today=TODAY)
    state.entry_profile.update(coordinator=True, interactive=True, schedule_review_pending=True,
                               pending_schedule_anchor=TODAY.isoformat(), group_reply=deepcopy(ref))
    state.follow_up = FollowUpContext("prior", (dict(role="user", content=RAW),), {})
    facts = [proposal("team_scope", ROLE | dict(ask_only=True), raw)]
    if windows is not None:
        facts.append(proposal("available_window", windows, quote or raw, score))
    if other:
        facts.append(other)
    client = Client(response(facts), response([]))
    assert extract_entry_profile(state.profile_manager, model_manager=default_manager(client), state=state,
                                 resolve_team=True, review_schedule=True, resolve_calendar=True)
    assert state.entry_profile["team_scope"]["ask_only"] is True
    assert not state.profile.fixed_schedule
    return state


@pytest.mark.parametrize("start", ["", "对，就这两次。", "没错，就是这两次。", "好的，这两段！"])
@pytest.mark.parametrize("day", ["2028年3月1日周三", "2028-03-01（星期三）", "3月1日(周三)", "周三（2028年3月1日）"])
def test_reply_to_a_pending_draft_can_confirm_only_the_current_users_independent_times(start, day):
    raw = REQUEST.replace("没错，就是这两次。", start).replace("2028年3月1日星期三", day)
    state = _follow(raw=raw)
    assert not state.entry_profile.get("schedule_review_pending")
    assert state.entry_profile["periodic_windows_confirmed"] == dict(
        date=DATE, windows=ACTIVITIES, minutes_each=7, ask_only=True)
    assert not state.entry_profile["accepted"] and not state.evidences


@pytest.mark.parametrize("change", [
    ("就是这两次", "就是这三次"), ("星期三", "星期四"), ("星期三", "下周三"),
    ("2028年3月1日", "2027年3月1日"), ("2028年3月1日", "3月2日"), ("2028年3月1日星期三，", ""),
    ("是可以动的空档", "第一段是可以动的空档"), ("是可以动的空档", "不是可以动的空档"),
    ("是可以动的空档", "是可以动的空档吗"), ("是可以动的空档", "是可以动的空档，但要开会"),
    ("是可以动的空档", "是可以动的空档，但第二段不行"), ("是可以动的空档", "是可以动的空档，可能改期"),
    ("站着如何做", "请安排这两次"), ("站着如何做", "16:50再加一次"), ("站着如何做", "周四也可以"),
    ("16:15", "16:10"), ("17:37", "17:39"),
])
def test_draft_reply_cannot_mask_disagreement_or_create_permissions(change):
    state = _follow(raw=REQUEST.replace(*change))
    assert state.entry_profile.get("schedule_review_pending") and "periodic_windows_confirmed" not in state.entry_profile


@pytest.mark.parametrize("options", [
    dict(ref=REF | dict(state="held")), dict(ref=REF | dict(state="historical")), dict(ref=REF | dict(state="opinion")),
    dict(ref=REF | dict(author="nutritionist")), dict(ref=REF | dict(source="review")),
    dict(ref=REF | dict(session_id="other")), dict(ref=REF | dict(paused_activity=True)), dict(ref=REF | dict(version=False)),
    dict(ref=REF | dict(artifact_id="   ")),
    dict(score=.89), dict(windows=None), dict(windows=ACTIVITIES[:1]), dict(windows=ACTIVITIES[::-1]),
    dict(quote="就是这两次"), dict(other=proposal("available_window", ACTIVITIES, REQUEST)),
])
def test_unavailable_parent_or_unverified_proposal_stays_pending(options):
    state = _follow(**options)
    assert state.entry_profile.get("schedule_review_pending") and "periodic_windows_confirmed" not in state.entry_profile


def test_non_mapping_reference_never_confirms_an_existing_pending_window():
    state = _follow(windows=None)
    state.entry_profile["group_reply"] = True
    data = dict(facts=[proposal("available_window", ACTIVITIES, REQUEST)])
    assert _confirmed_periodic_windows(data, REQUEST, RAW, state, ROLE | dict(ask_only=True)) is None
