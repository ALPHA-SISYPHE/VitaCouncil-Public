"""单聊教练在部分查询出错后的正式回执。只走本地工具和内存模型。"""

from copy import deepcopy
import json

import pytest

from agents.medical_common import model_turn_budget
from tests.test_live_fitness import batch, call, run_live
from tests.test_v31_solo_coach import (
    ABILITY, DAYS, FILTER, KNEE, LOOK, LOOKUP, REPORT, REQUEST, SLOTS,
    SUBMIT, WINDOWS, context, native_batch, profile, run_native, submission,
)


PARTIAL = dict(submission(), scope="partial_week",
               availability_windows=[{"start_time": "16:30", "end_time": "18:00"}])
# 额外查询的日期在周期外，日期和分钟正确的另一批查询仍可用。
OUTSIDE = {"dates": ["2027-02-01"], "duration_min": 15}
MORE = ("find_activity", {"term": "17151"})


def check_report(result):
    plan = result.structured_artifact
    assert plan.planning_audit["scope"] == "partial_week" and not result.conflicts
    assert plan.planning_audit["selected_dates"] == [DAYS[0], DAYS[4]]
    assert result.message_source == "tool"
    text = result.chat_message
    assert text.startswith("**排程核对结果 · 专业工具回执**") and "已提交的训练日程" not in text
    assert "7 天" in text and "2 次散步" in text and "每次 15 分钟" in text
    assert "22:30-06:30" in text and "17:00–18:00" in text and "周二、周四" in text
    assert "膝部限制仍保留" in text and "避开跑跳" in text
    assert "自述" in text and "医疗许可" in text and "医嘱" in text
    assert "2024 成人体力活动纲要" in text and "17151" in text
    assert "19–59 岁" in text and "2.3 MET" in text and "65 公斤" in text
    assert "3.5" in text and "200" in text and "静息" in text and "净消耗" in text
    assert "实际" in text and "转场按估算预留" in text
    assert "餐后间隔尚未核对" in text and "禁忌" in text and "缺少日常基线" in text
    assert not any(s in text for s in (KNEE, REQUEST, ABILITY, "walk_tolerance", "tool_error", "Mon", "Fri"))
    assert len([s for s in plan.weekly_schedule_slots if s.label == "上课"]) == 2
    assert all("休息" in s.guide["fallback"] for s in plan.exercise_sessions)
    for i, day in enumerate(DAYS):
        row, = [line for line in text.splitlines() if line.startswith("| " + day)]
        assert "周" + "一二三四五六日"[i] in row and "8 小时" in row
        if i in (0, 4):
            assert "17:00–17:15 散步" in row and "22.2 千卡" in row
        else:
            assert "未排训练" in row and "0 千卡" in row
    assert all(day.total_tdee_kcal is None for day in plan.daily_totals.values())


@pytest.mark.parametrize("transport", ["native", "text"])
@pytest.mark.parametrize("windows", [WINDOWS, {"dates": [DAYS[0], DAYS[4]], "duration_min": 15}])
def test_an_extra_failed_slot_query_keeps_the_verified_receipt(monkeypatch, transport, windows):
    p, c = profile(), context()
    calls = [(LOOKUP, LOOK), (SLOTS, windows), (SLOTS, OUTSIDE), MORE]
    if transport == "native":
        result, client, _ = run_native(monkeypatch, p, c, native_batch(*calls), native_batch((SUBMIT, PARTIAL)))
        traces = [json.loads(row["content"]) for row in client.messages[1] if row["role"] == "tool"]
        assert [row["status"] for row in traces] == ["ok", "ok", "tool_error", "ok"]
        assert client.native_calls == 2
    else:
        with model_turn_budget() as budget:
            budget.limit, budget.used = 3, 1
            result, client, _ = run_live(p, c, batch(*calls), call(SUBMIT, PARTIAL))
            assert budget.used == 3 and len(client.messages) == 2
    check_report(result)
    assert "空档查询未成功" in result.chat_message and "提交时" in result.chat_message
    assert any("失败" in u for u in result.uncertainties)
    assert not any("上限" in u for u in result.uncertainties)


def test_clean_commit_does_not_invent_any_query_failure(monkeypatch):
    result, _, _ = run_native(monkeypatch, profile(), context(), native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS)),
                              native_batch((SUBMIT, PARTIAL)))
    check_report(result)
    assert "空档查询未成功" not in result.chat_message
    assert not any("失败" in u or "上限" in u for u in result.uncertainties)


def test_split_dates_and_different_duration_queries_do_not_overwrite_valid_slots(monkeypatch):
    by_day = [(SLOTS, {"dates": [DAYS[i]], "duration_min": 15}) for i in (0, 4)]
    other = dict(WINDOWS, duration_min=10)
    result, _, _ = run_native(
        monkeypatch, profile(), context(), native_batch((LOOKUP, LOOK), *by_day, (SLOTS, other), (SLOTS, OUTSIDE)),
        native_batch((SUBMIT, PARTIAL)))
    check_report(result)
    assert "1 次空档查询未成功" in result.chat_message


@pytest.mark.parametrize("windows", [
    {"dates": [DAYS[0]], "duration_min": 15},
    dict(WINDOWS, duration_min=10),
    dict(WINDOWS, availability_windows=[{"start_time": "09:00", "end_time": "11:00"}]),
])
def test_a_failed_query_cannot_cover_missing_dates_dose_or_time(monkeypatch, windows):
    result, _, _ = run_native(
        monkeypatch, profile(), context(), native_batch((LOOKUP, LOOK), (SLOTS, windows), (SLOTS, OUTSIDE)),
        native_batch((SUBMIT, PARTIAL)))
    assert "排程核对结果" not in result.chat_message
    assert not result.structured_artifact.exercise_sessions


@pytest.mark.parametrize("change", ["fast", "longer", "more", "injured", "fixed", "different_walk", "new_symptom"])
def test_slot_error_does_not_override_exercise_or_time_constraints(monkeypatch, change):
    p = profile()
    sub = deepcopy(PARTIAL)
    if change == "fast":
        sub["sessions"][0]["exercise"] = "快走"
    elif change == "longer":
        sub["sessions"][1]["duration_min"] = 20
    elif change == "more":
        sub["sessions"].append({**sub["sessions"][0], "date": DAYS[2]})
    elif change == "injured":
        sub["knee_injury"] = False
    elif change == "fixed":
        sub["sessions"][0]["date"] = DAYS[1]
    elif change == "different_walk":
        sub["sessions"][0]["exercise"] = "平地慢走"
    elif change == "new_symptom":
        p.raw_text += "但现在膝盖肿起来了。"
    result, _, _ = run_native(monkeypatch, p, context(),
                              native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS), (SLOTS, OUTSIDE)),
                              native_batch((SUBMIT, sub)))
    assert not result.structured_artifact.exercise_sessions
    assert "排程核对结果" not in result.chat_message


@pytest.mark.parametrize("red_args", [
    {"findings": "缺字段"},
    {"findings": [{"symptom": "chest_pain", "subject": "self", "status": "current", "quote": "无依据的文本"}]},
])
@pytest.mark.parametrize("order", ["before", "after"])
def test_malformed_safety_check_prevents_publication_even_after_submission(monkeypatch, red_args, order):
    check = ("check_exercise_red_flags", red_args)
    first = [(LOOKUP, LOOK), (SLOTS, WINDOWS), (SLOTS, OUTSIDE)]
    last = [(SUBMIT, PARTIAL)]
    (first if order == "before" else last).append(check)
    result, _, _ = run_native(monkeypatch, profile(), context(), native_batch(*first), native_batch(*last))
    assert not result.structured_artifact.exercise_sessions
    assert "排程核对结果" not in result.chat_message and "安全" in result.chat_message
    assert any(t["tool"] == check[0] for t in result.structured_artifact.planning_audit["tool_trace"])


def test_real_urgent_symptom_keeps_priority_over_slot_errors(monkeypatch):
    p = profile()
    p.raw_text += "我现在胸痛。"
    urgent = {"findings": [{"symptom": "chest_pain", "subject": "self",
                            "status": "current", "quote": "我现在胸痛"}], "ongoing": True}
    result, _, _ = run_native(monkeypatch, p, context(),
                              native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS), (SLOTS, OUTSIDE)),
                              native_batch(("check_exercise_red_flags", urgent), (SUBMIT, PARTIAL)))
    assert result.structured_artifact.planning_audit["reason"] == "red_flag"
    assert not result.structured_artifact.exercise_sessions
    assert "停止运动" in result.chat_message and "排程核对结果" not in result.chat_message


@pytest.mark.parametrize("more", [
    (SLOTS, {"duration_min": 15, "dates": [DAYS[0]],
             "transitions": [{"scope": "exercise", "source": "user", "before_min": 10, "after_min": 10,
                              "quote": "没有原话支持"}]}),
    ("find_activity", {"term": " "}),
    ("estimate_activity", {}),
    (LOOKUP, dict(LOOK, walk_tolerance=dict(REPORT, quote="并无依据"))),
])
def test_other_failed_calls_are_not_relabelled_as_recoverable_slot_errors(monkeypatch, more):
    result, _, _ = run_native(
        monkeypatch, profile(), context(), native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS), more),
        native_batch((SUBMIT, PARTIAL)))
    assert "排程核对结果" not in result.chat_message and "空档查询未成功" not in result.chat_message


def test_commit_mixed_with_another_call_never_gets_early_receipt(monkeypatch):
    result, _, _ = run_native(
        monkeypatch, profile(), context(), native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS), (SLOTS, OUTSIDE)),
        native_batch((SUBMIT, PARTIAL), MORE))
    assert "排程核对结果" not in result.chat_message


@pytest.mark.parametrize("fields", [{"age": 17}, {"age": 65}, {"weight_kg": None}])
def test_unknown_consumption_is_never_converted_to_zero(monkeypatch, fields):
    p = profile(raw_text="请安排两次散步", health_flags=[], sleep_window=None, fixed_schedule=[], **fields)
    query = dict(FILTER, knee_injury=False)
    sub = dict(PARTIAL, knee_injury=False)
    del sub["knee_injury_quote"]
    result, _, _ = run_native(monkeypatch, p, context(),
                              native_batch((LOOKUP, query), (SLOTS, WINDOWS), (SLOTS, OUTSIDE)),
                              native_batch((SUBMIT, sub)))
    text = result.chat_message
    assert "排程核对结果" in text and "0 千卡" not in text and "0 小时" not in text
    assert text.count("| 未提供 | 未估算 |") == 7
    assert not any(v in text for v in ("膝部限制", "医嘱", "固定安排", "睡眠按", "体重 65 公斤"))
    assert "睡前间隔未核对" in text
