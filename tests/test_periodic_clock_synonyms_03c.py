"""逐段核对小时同义表述，并分清已排活动和解释中未采用的可用整窗。"""
from datetime import date

import pytest

from core.profile_extract import _activity_times_match, _periodic_request, _validated, periodic_activity_clearance
from tests.test_periodic_activity_clearance_03c import ACTIVITY, DAY, _candidate


TODAY = date(2029, 2, 1)
SOURCE = "我明日上午九点到中午十二点之间，每个钟头的前五分钟和最后一刻钟必须抄表"
REQUEST = "帮我安排两次各七分钟的坐姿舒展，不能走开，动作要轻。"
RAW = SOURCE + "。" + REQUEST
ROW = dict(label="抄表", start_time="09:00", end_time="12:00", is_fixed=True,
           repeat=dict(every_minutes=60, busy_minutes=5, last_minutes=15))
BUSY = [("09:00", "09:05"), ("09:45", "10:00"), ("10:00", "10:05"),
        ("10:45", "11:00"), ("11:00", "11:05"), ("11:45", "12:00")]
SPARE = ["10:15", "10:55"]


@pytest.mark.parametrize("period", ["每个钟头", "每钟头", "每小时", "每个小时"])
@pytest.mark.parametrize("end", ["之间", "期间", ""])
@pytest.mark.parametrize("tail", ["最后一刻钟", "末尾十五分钟"])
def test_clock_hour_synonyms_preserve_every_boundary(period, end, tail):
    text = RAW.replace("每个钟头", period).replace("之间", end).replace("最后一刻钟", tail)
    evidence = text.split("。")[0]
    slots = _validated("fixed_schedule", [ROW], evidence, text, schedule_today=TODAY)
    assert [(s["start_time"], s["end_time"]) for s in slots] == BUSY
    assert all(s["date"] == "2029-02-02" and s["day_of_week"] == "Fri" for s in slots)
    source, actual, count, duration = _periodic_request(text, TODAY)
    assert (actual, count, duration) == (date(2029, 2, 2), 2, 7)
    assert source.bounds == ("09:00", "12:00")


@pytest.mark.parametrize("term", ["每半个钟头", "每半钟头", "每半小时"])
def test_half_hour_never_uses_full_hour_rule(term):
    text = RAW.replace("每个钟头", term)
    source = _periodic_request(text, TODAY)[0]
    assert (source.every, len(source.occupied())) == (30, 12)
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [ROW], text, text, schedule_today=TODAY)
    assert len(_validated("fixed_schedule", [dict(ROW, repeat=dict(ROW["repeat"], every_minutes=30))],
                          text, text, schedule_today=TODAY)) == 12
    with pytest.raises(ValueError):
        _periodic_request(text.replace("九点", "九点十分"), TODAY)


@pytest.mark.parametrize("before,after", [
    ("我明日", "同事明日"), ("我明日", "我们明日"), ("我明日", "听说我明日"), ("我明日", "如果我明日"),
    ("我明日", "我明天或后天"), ("之间", "之间另有会议"), ("之间", "之前"), ("之间", "之后"),
    ("每个钟头", "每隔几个钟头"), ("每个钟头", "每个钟头和每半个钟头"),
    ("必须抄表", "不必抄表"), ("必须抄表", "不用抄表"), ("必须抄表", "有时要抄表"),
    ("最后一刻钟", "最后半个钟头"), ("最后一刻钟", "后十五分钟"), ("最后一刻钟", "最后一次例外"),
    ("坐姿舒展，不能走开", "走路，不能走开"), ("坐姿舒展，不能走开", "坐姿舒展，完全没空"),
    ("不能走开", "不能走开，也不能活动"), ("不能走开", "不能走开，还要多留一刻钟"),
    ("不能走开", "一个钟头不能走开"), ("不能走开", "不能走开，整段不能做"),
    ("不能走开", "不能走开，后半段忙"), ("不能走开", "不能走开，十点半有会议"),
    ("动作要轻", "别再排活动"), ("动作要轻", "不能安排活动"), ("动作要轻", "做不了"),
])
def test_place_restriction_does_not_override_conflicts_or_denials(before, after):
    with pytest.raises(ValueError):
        _periodic_request(RAW.replace(before, after), TODAY)


def test_duty_itself_keeps_the_same_literal_busy_meaning():
    source = SOURCE.replace("必须抄表", "都不能走开")
    slot = dict(ROW, label="不能走开")
    expected = _validated("fixed_schedule", [slot], source, source, schedule_today=TODAY)
    assert [(s["start_time"], s["end_time"]) for s in expected] == BUSY
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [slot], source[1:], source, schedule_today=TODAY)
    denied = source.replace("都不能走开", "并非都不能走开")
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [slot], denied, denied, schedule_today=TODAY)


def _with_spare():
    state, result = _candidate()
    windows = result.structured_artifact.planning_audit["availability_windows"]
    windows.append(dict(date=DAY, start_time=SPARE[0], end_time=SPARE[1], precision="minute"))
    return state, result


@pytest.mark.parametrize("note", [
    "10:15–10:55 也够用。", "备选空档：10:15到10:55 同样可用，本次未选用。",
    "10:15–10:55 也是空档，但选第一和第二个空档会更早结束。", "10:15至10:55 够用，仅作备选。",
])
def test_unchosen_whole_window_is_not_an_extra_activity(note):
    state, result = _with_spare()
    result.chat_message += note
    proof = periodic_activity_clearance(state, result)
    assert proof["windows"][-1] == SPARE and proof["activities"] == ACTIVITY
    # 只读续问无教练整窗证据，即使同一句说明也不能追加窗口。
    assert not _activity_times_match(result.chat_message, ACTIVITY)


@pytest.mark.parametrize("note", [
    "10:16–10:55 也够用。", "10:10–10:55 也是空档。", "10:15–10:56 也够用。",
    "10:15–10:55 还要再做一组。", "10:15–10:55 也够用，再安排一组。", "再排 10:15–10:55 也够用。",
    "10:15–10:55 也够用，但改选第三个空档。", "10:15–10:55 也够用，但选第一和第三个空档更好。",
    "10:15–10:55 也够用，但选第一和第二个空档再加练。", "10:15–10:55 也够用。10:15–10:55 也够用。",
    "10:15–10:55 也够用，但选第一和第二个空档都不行。", "10:15–10:55 也够用。再补第三段。",
    "10:15–10:55 也够用，但选第一和第二个空档之前先运动一组。",
    "10:15–10:55 也够用，但选第一和第二个空档可以将三次放松分散开。",
    "10:15–10:55 也够用，但选第一和第二个空档要避开占用。",
    "10:15 起也够用。", "10:15–10:55 不够用。", "这次放在 10:15–10:55。", "08:15–08:55 也够用。",
    "08:20–08:26 也够用。", "10:15–10:21 是空档。", "1月2日。10:15–10:55 也够用。",
])
def test_unverified_window_extra_activity_wrong_date_or_wrong_ordinal_still_block(note):
    state, result = _with_spare()
    result.chat_message += note
    assert periodic_activity_clearance(state, result) is None


def test_whole_window_cannot_replace_a_missing_activity_or_wrong_quote():
    state, result = _with_spare()
    result.chat_message = "08:20到08:26。10:15–10:55 也够用。"
    assert periodic_activity_clearance(state, result) is None
    result.chat_message = "08:20到08:26和09:40到09:46。10:15–10:55 也够用。"
    state.profile.entry_evidence["ev_entry_profile_goals"]["quote"] = "缺失原话"
    assert periodic_activity_clearance(state, result) is None
