"""Calendar and clock regressions using the real validators and no network."""
import json
from datetime import date, timedelta

import pytest

from agents.live_nutrition import _contradicts_menu_calendar, _menu_feedback
from core.profile_extract import _validated, verify_entry_provenance
from core.schemas import UserHealthProfile
from tests.test_team_continuity import _nutrition, _trace, _walk, _week, team


def _slot(day, start, end, label="排练", **extra):
    return dict(day_of_week=day, label=label, start_time=start, end_time=end, **extra)


@pytest.mark.parametrize("quote, start, end", [
    ("周三晚上 7 点到 9 点排练", "19:00", "21:00"),
    ("星期三下午2点15分至3点半排练", "14:15", "15:30"),
    ("周三上午十点半到十一点排练", "10:30", "11:00"),
    ("周三 18：15—20：30 排练", "18:15", "20:30"),
    ("周三傍晚六点至晚上八点排练", "18:00", "20:00"),
    ("周三 16 点至 18 点排练", "16:00", "18:00"),
    ("周三中午十二点到下午两点排练", "12:00", "14:00"),
])
def test_confirm_clock_pair_against_literal_date_and_label(quote, start, end):
    row, = _validated("fixed_schedule", [_slot("Wed", start, end)], quote, quote)
    assert row == _slot("Wed", start, end, is_fixed=True, end_day_of_week=None)


@pytest.mark.parametrize("quote", [
    "周三7点到9点排练", "周三早上七点到九点排练", "周三晚上7点半到9点排练",
    "周三晚上 7 点到 9 点半排练", "周四晚上7点到9点排练", "周三晚上 7 点排练",
    "周三晚上7点到9点上课", "我妈周三晚上7点至9点排练", "周三晚上7点45到9点排练",
    "周三晚上7点到9点排练，晚上8点休息", "周三晚上7点到次日9点排练",
])
def test_mismatched_unattributed_or_ambiguous_times_do_not_become_fixed(quote):
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [_slot("Wed", "19:00", "21:00")], quote, quote)


def test_explicit_midnight_rollover_and_sleep_times():
    quote = "周五晚上十一点到次日凌晨一点排练"
    row, = _validated("fixed_schedule", [_slot("Fri", "23:00", "01:00", end_day_of_week="Sat")], quote, quote)
    assert row["end_day_of_week"] == "Sat"
    raw = "晚上 11 点睡、早上 7 点起"
    assert _validated("sleep_window", "23:00-07:00", raw, raw) == "23:00-07:00"
    with pytest.raises(ValueError):
        _validated("sleep_window", "23:00-07:00", raw.split("、")[0], raw)


def test_two_recurring_commitments_and_shared_week_in_every_expert_request(team):
    service, client = team
    service._clock = lambda: date(2026, 12, 25)
    busy = "下周二和周四晚上 7 点到 9 点要开会"
    phrase = "下周的三餐和运动"
    raw = busy + "，安排" + phrase
    client.facts = [
        dict(path="fixed_schedule", quote=busy, confidence=1,
             value=[_slot(day, "19:00", "21:00", "开会") for day in ("Tue", "Thu")]),
        dict(path="plan_window", quote=phrase, confidence=1, value="next_calendar_week"),
    ]
    days = [(date(2026, 12, 28) + timedelta(days=i)).isoformat() for i in range(7)]
    client.nutrition = [_week(raw, days=days), "已按日程安排。"]
    client.fitness = [_walk(days[0])]
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=raw)))
    assert verify_entry_provenance(trace.profile)["accepted_paths"] == ["fixed_schedule"]
    assert [slot.day_of_week for slot in trace.profile.fixed_schedule] == ["Tue", "Thu"]
    assert list(trace.final_plan.meal_plan.daily_plans) == days
    assert list(trace.final_plan.exercise_and_schedule.daily_totals) == days
    prompts = [messages for role, messages in client.requests if role == "nutrition"]
    assert '"2026-12-29": "周二"' in str(prompts[0]) and '"2026-12-31": "周四"' in str(prompts[0])
    receipt = next(m for m in prompts[1] if m["content"].startswith("工具执行结果"))
    output = json.loads(receipt["content"].split("\n", 1)[1])[0]["result"]
    assert output["weekdays"][days[2]] == "周三"
    assert len(output["meals"]) == len(output["changed_meals"]) == 21
    assert "after" not in output["changed_meals"][0]
    assert output["meals"][0]["start_time"] == "07:30"
    assert _nutrition(trace).structured_artifact.planning_audit["changed_meals"][0]["after"]["components"]


@pytest.mark.parametrize("label", ["12/30（周二）", "2026-12-30 周二", "12月30日 · 星期四"])
def test_untrue_weekday_is_corrected_without_resubmitting_the_plan(team, label):
    service, client = team
    raw = "给我排一周餐单。"
    client.nutrition = [_week(raw), label + "晚餐已经提前。", "已按本次核算安排，详见计划。"]
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=raw)))
    menu = _nutrition(trace)
    assert trace.final_plan.meal_plan and menu.chat_message == "已按本次核算安排，详见计划。"
    kinds = [row["kind"] for row in menu.structured_artifact.planning_audit["tool_trace"]]
    assert kinds.count("answer_guard") == 1 and kinds.count("tool_call") == 1
    assert not _contradicts_menu_calendar("周二，以及 12/30（周三），明年 2027-12-30 周四",
                                         menu.structured_artifact)


def test_short_or_rejected_receipts_remain_unchanged():
    for row in [{"status": "calculated", "meals": [{}]}, {"status": "tool_error", "error": "检查餐位"}]:
        assert _menu_feedback(row) is row
