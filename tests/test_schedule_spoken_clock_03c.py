"""口语钟点由原话核验。模型提案、事项和可用时间仍各自独立。"""
from datetime import date

import pytest

from core.profile import ProfileManager
from core.profile_extract import (
    _available_window, _clarifies_window, _repair_schedule, _validated,
    extract_entry_profile, verify_entry_provenance,
)
from core.schemas import UserHealthProfile
from tests.test_profile_extraction import Client, default_manager, proposal, response


TODAY = date(2026, 12, 28)
SLOT = dict(day_of_week="Thu", start_time="14:50", end_time="16:00", label="监考", is_fixed=True)


def test_spoken_minutes_survive_extraction_with_a_separate_time_and_duration():
    quote = "下周四下午两点五十到四点我要监考"
    raw = quote + "。图书馆一点半开门，路上要走十八分钟。"
    manager = ProfileManager.start(UserHealthProfile(raw_text=raw), today=TODAY)
    client = Client(response([proposal("fixed_schedule", [SLOT], quote)]))
    model = default_manager(client)
    assert extract_entry_profile(manager, model_manager=model, ledger=model.bind("spoken"),
                                 condition_update=True, review_schedule=True)
    assert len(client.calls) == 1
    slot, = manager.profile.fixed_schedule
    assert slot.model_dump() == dict(SLOT, end_day_of_week=None)
    proof = verify_entry_provenance(manager.profile)
    assert proof["accepted_paths"] == ["fixed_schedule"]
    assert proof["paths"]["fixed_schedule"]["quote"] == quote


@pytest.mark.parametrize("wording,start,end", [
    ("下午两点五十到四点", "14:50", "16:00"),
    ("上午 八 点 零五 分 至 九 点 十五", "08:05", "09:15"),
    ("下午三点〇九到五点五十九分", "15:09", "17:59"),
    ("上午十时十分—十一时二十五分", "10:10", "11:25"),
    ("晚上七点四分到八点半", "19:04", "20:30"),
    ("中午十二点四十五到下午两点十五", "12:45", "14:15"),
    ("下午2点50分到16:00", "14:50", "16:00"),
])
def test_only_literal_minutes_and_periods_are_accepted(wording, start, end):
    raw = "周四" + wording + "监考"
    item = dict(SLOT, start_time=start, end_time=end)
    row, = _validated("fixed_schedule", item, raw, raw)
    assert (row["start_time"], row["end_time"]) == (start, end)


@pytest.mark.parametrize("wording,start", [
    ("两点五十到四点", "14:50"), ("下午两点五十开场，四点", "14:50"),
    ("下午两点五十到下午四点", "14:00"), ("下午两点五十到四点", "14:05"),
    ("下午两点五十到四点二十", "14:50"), ("下午两点六十到下午四点", "14:00"),
    ("下午两点五十六七到下午四点", "14:56"), ("下午两点五到下午四点", "14:05"),
    ("下午两点几分到下午四点", "14:00"), ("下午两点一刻到下午四点", "14:00"),
    ("下午两点五十多到下午四点", "14:50"), ("下午两点五十分钟到下午四点", "14:50"),
    ("下午两点五十到四点，五点半还要", "14:50"), ("下午两点五十人到下午四点", "14:50"),
    ("大约下午两点五十到四点", "14:50"), ("下午两点五十到四点左右", "14:50"),
])
def test_ambiguous_malformed_or_rounded_minutes_are_rejected(wording, start):
    raw = "周四" + wording + "监考"
    with pytest.raises(ValueError):
        _validated("fixed_schedule", dict(SLOT, start_time=start), raw, raw)


def test_quote_cannot_cut_the_minutes_off_the_second_clock():
    short = "周四监考从下午两点五十到四点"
    for tail in ("二十", "五分", "半", "左右"):
        with pytest.raises(ValueError):
            _validated("fixed_schedule", SLOT, short, short + tail)


def test_midnight_and_relative_days_still_require_the_right_anchor():
    raw = "周四晚上十一点四十到次日凌晨一点零五监考"
    item = dict(SLOT, start_time="23:40", end_time="01:05", end_day_of_week="Fri")
    assert _validated("fixed_schedule", item, raw, raw)[0]["end_day_of_week"] == "Fri"
    missing = raw.replace("次日", "")
    with pytest.raises(ValueError):
        _validated("fixed_schedule", item, missing, missing)
    once = "明天下午两点五十到四点监考"
    item = {key: value for key, value in SLOT.items() if key != "day_of_week"}
    row, = _validated("fixed_schedule", item, once, once, schedule_today=TODAY)
    assert (row["date"], row["day_of_week"]) == ("2026-12-29", "Tue")
    with pytest.raises(ValueError):
        _validated("fixed_schedule", SLOT, once, once, schedule_today=TODAY)


def test_no_proposal_or_free_time_cannot_create_a_fixed_event():
    raw = "周四下午两点五十到四点监考"
    empty = {"facts": []}
    assert not _repair_schedule(empty, raw, None, "offline", can_retry=False, joint=True)
    assert empty == {"facts": []}
    free = "周四下午两点五十到四点我有空"
    obj = {"facts": [proposal("available_window", ["14:50", "16:00"], free)]}
    assert _available_window(obj, free) == ["14:50", "16:00"]
    assert _clarifies_window(obj, free, "周四 14:50–16:00 可以运动")
    assert not _clarifies_window(obj, free, "周四 14:00–16:00 可以运动")
    assert not _available_window(obj, free + "，但不能运动")
    assert not _repair_schedule(obj, free, None, "offline", can_retry=False, joint=True)
    assert [row["path"] for row in obj["facts"]] == ["available_window"]
    tomorrow = free.replace("周四", "明天")
    with pytest.raises(ValueError):
        _validated("fixed_schedule", dict(SLOT, label="有空", day_of_week="Tue"),
                   tomorrow, tomorrow, schedule_today=TODAY)


def test_schedule_correction_keeps_the_verified_draft_period(monkeypatch):
    raw = "2号14:50到16:00我得去监考"
    period = ["2027-01-01", "2027-01-02"]
    slot = {k: v for k, v in SLOT.items() if k != "day_of_week"}
    seen = []

    def facts(row):
        return {"facts": [proposal("fixed_schedule", [row], raw)]}

    def correct(manager, sid, messages):
        seen.append(messages)
        return facts(slot)

    monkeypatch.setattr("core.profile_extract._read_facts", correct)
    obj = facts(dict(slot, day=2))
    assert not _repair_schedule(obj, raw, None, "offline", period=period)
    first, = seen
    assert first[-1]["content"] == raw and all(day in first[0]["content"] for day in period)
    assert obj == facts(slot)
    row, = _validated("fixed_schedule", [slot], raw, raw, period=period)
    assert (row["date"], row["day_of_week"]) == ("2027-01-02", "Sat")
    for wrong in (dict(slot, day_of_week="Thu"), dict(slot, date="2027-01-01"), dict(slot, start_time="14:00")):
        with pytest.raises(ValueError):
            _validated("fixed_schedule", [wrong], raw, raw, period=period)
    assert _repair_schedule(facts(slot), raw, None, "offline", period=[*period, "2027-02-02"])


@pytest.mark.parametrize("label", ["我有空", "空闲时间", "可用时段", "有时间", "空档"])
def test_available_time_is_not_a_weekday_event_label(label):
    raw = "周四下午两点五十到四点" + label
    with pytest.raises(ValueError):
        _validated("fixed_schedule", dict(SLOT, label=label), raw, raw)
