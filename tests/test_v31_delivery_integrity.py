"""交付按实际活动段、连续时长和处理状态核对，不依赖模型自报的计数。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from core import coordinator
from core.delivery_summary import _activity_delta
from core.isolation import isolation_status

# 两天起止相同，一天是单项，另一天有三段。另加不相邻的晚间活动。
SESSIONS = [
    ("2027-01-08", "11:10", "11:35", "散步"),
    ("2027-01-09", "11:10", "11:15", "热身"),
    ("2027-01-09", "11:15", "11:30", "快走"),
    ("2027-01-09", "11:30", "11:35", "放松"),
    ("2027-01-09", "18:10", "18:25", "散步"),
]


def _validate(text, **changes):
    from core.delivery_summary import activity_blocks
    source = {"meals": 0, "activities": 5, "pending": [], "safety": [], "check": [],
              "activity_blocks": activity_blocks(SESSIONS), **changes}
    state = SimpleNamespace(artifacts=[], profile=SimpleNamespace(raw_text="想轻松一点。"), condition_changes=[])
    reply = json.dumps(dict(reply=text, meals=0, activities=5, pending=source["pending"]))
    return coordinator._validate(reply, state, {"核对": source}, isolation_status({}, {}, []))


@pytest.mark.parametrize("text", [
    "周五 11:10–11:35 散步。\n周六 11:10–11:15 热身，11:15–11:30 快走。",
    "1月9日，11:10 到 11:15 热身、11:30 到 11:35 放松。",
    "星期六 11：15～11：30 快走，11：30～11：35 放松。",
    "周六 11:10–11:30 快走。",
    "周六 11:10–18:25 一起活动。",
    "周六 11:10–11:35，共 15 分钟。",
    "周六 11:10–11:35，热身 5 分钟 + 快走 15 分钟。",
    "周六 11:10–11:35，共 25 分钟（5 分钟热身、15 分钟快走）。",
    "周六 11:10–11:35，5 分钟 + 15 分钟。",
    "周六 11:10–11:35，热身 5 分钟、快走 15 分钟、放松 10 分钟。",
    "周六 11:10–11:15 热身，11:15–11:30 快走，11:15–11:30 再快走。",
])
def test_partial_or_misjoined_activity_is_not_a_complete_receipt(text):
    answer, error = _validate(text)
    assert answer is None and "运动" in error


@pytest.mark.parametrize("text", [
    "周五 11:10–11:35 散步。",
    "周六 11:10–11:35，共 25 分钟。傍晚还有一段散步。",
    "周六 11:10–11:35，热身 5 分钟、快走 15 分钟、放松 5 分钟。",
    "周六 11:10–11:35，共 25 分钟（5 分钟热身、15 分钟快走、5 分钟放松）。",
    "周六 11:10–11:35，其中快走 15 分钟。到食堂走 5 分钟，排队 10 分钟。",
    "周六 11:10–11:35，共 25 分钟，其中快走 15 分钟。",
    "周六 11:10–11:35，到教室步行 5 分钟，课前预留 15 分钟。",
    "周六 11:10–11:35，热身 5 分钟，快走 15 分钟，最后舒展一下 5 分钟。",
    "周六 11:10–11:15 热身，11:15–11:30 快走，11:30–11:35 放松。",
    "1月9日\n- 11：10 至 11：15 热身\n- 11:15-11:30 快走\n- 11:30—11:35 放松",
    "明天可以先看工作台里的活动安排。",
    "周六 18:10–18:25 散步。",
    "周五 11:10–11:35 散步。\n周六 11:10–11:35，热身、快走，再放松。",
])
def test_complete_workout_or_overview_remains_possible(text):
    assert _validate(text) == (text, None)


def test_checked_summary_of_new_segments_includes_the_last_one():
    before = {"activity": [{"day": SESSIONS[0][0], "time": "11:10–11:35", "label": "散步"}]}
    delta = _activity_delta(before, SESSIONS, {s[0] for s in SESSIONS})
    assert "11:30–11:35" in delta and "18:10–18:25" in delta and "11:10–18:25" not in delta


def test_overview_uses_active_minutes_only_and_does_not_merge_separate_sessions():
    from core.delivery_summary import activity_blocks
    blocks = activity_blocks(SESSIONS)
    assert [(b["time"], b["minutes"]) for b in blocks] == [
        ("11:10–11:35", 25), ("11:10–11:35", 25), ("18:10–18:25", 15)]
    assert [s["what"] for s in blocks[1]["segments"]] == ["热身", "快走", "放松"]


def test_resolved_schedule_issue_must_not_reappear_as_an_open_issue():
    bad = "日程仍有冲突，等你确认时间。"
    assert _validate(bad, conflict_review=["SCHEDULE_COLLISION"])[0] is None
    good = "之前的时间冲突已解决，请看看新的时间。"
    assert _validate(good, conflict_review=["SCHEDULE_COLLISION"]) == (good, None)
    assert _validate(bad, pending=["SCHEDULE_COLLISION"])[0] == bad
