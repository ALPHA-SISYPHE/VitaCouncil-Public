"""日历仍以用户的排期要求和模型给出的逐字提案为准。"""
from datetime import date

import pytest

from core.local_archive import decode_turn, encode_turn
from core.profile_extract import _calendar_start, extract_entry_profile
from core.schemas import UserHealthProfile
from core.session import SessionStore
from tests.test_period_selection_03c import _facts
from tests.test_profile_extraction import Client, default_manager, proposal, response


AFTER = "day_after_tomorrow"
TODAY = date(2026, 12, 30)
PLAN = "后天去帮朋友搬家，我只要那天的午饭和晚饭，帮我排一下。"


def read(text, facts, *corrections, today=TODAY, course=False):
    state = SessionStore().create(UserHealthProfile(raw_text=text), mode="dynamic", use_memory=False,
                                  today=today, eval_mode=course)
    state.entry_profile.update(coordinator=True, interactive=True)
    client = Client(response(facts), *[r if isinstance(r, Exception) else response(r) for r in corrections])
    manager = default_manager(client, retries=2)
    assert extract_entry_profile(state.profile_manager, state=state, model_manager=manager, resolve_team=True,
                                 review_schedule=not course, resolve_calendar=True, resolve_duration=True)
    assert manager.max_retries == 2 and len(client.calls) == len(corrections) + 1
    return state


@pytest.mark.parametrize("today,text,expected", [
    (TODAY, PLAN, "2027-01-01"),
    (date(2028, 2, 27), "给我排后日的三餐。", "2028-02-29"),
    (date(2028, 2, 28), "后天（周三）只排一天的活动。", "2028-03-01"),
    (date(2026, 12, 28), "后天帮我安排一天的晚餐，不要鸡蛋。", "2026-12-30"),
])
def test_day_bound_to_session_date_and_literal_proof(today, text, expected):
    state = read(text, _facts(text, AFTER, 1), today=today)
    assert not state.entry_profile.get("pending_fields")
    assert (state.profile.plan_start_date, state.profile.plan_days) == (expected, 1)
    archive = decode_turn(encode_turn(state))
    assert archive.profile.entry_provenance["calendar"] == {
        "anchor": today.isoformat(), "quote": text, "selection": AFTER, "plan_start_date": expected,
        "evidence_id": "ev_entry_profile_plan_window"}


@pytest.mark.parametrize("raw,first,length,expected", [
    ("明天和后天安排两天的散步。", "tomorrow", 2, "2026-12-31"),
    ("给我排今天到后天这三天的三餐。", "today", 3, "2026-12-30"),
    ("明日至后日，排这两天的餐单。", "tomorrow", 2, "2026-12-31"),
    ("后天起排两天的午餐。", AFTER, 2, "2027-01-01"),
])
def test_relative_interval_is_not_two_guesses(raw, first, length, expected):
    state = read(raw, _facts(raw, first, length))
    assert not state.entry_profile.get("pending_fields")
    assert (state.profile.plan_start_date, state.profile.plan_days) == (expected, length)


@pytest.mark.parametrize("text", [
    "大后天的午饭", "明后天的午饭", "不要后天的午饭", "并非后天的午饭", "别从后天起排",
    "后天以后的午饭", "后天先不排", "如果后天起排", "室友后天的午饭", "后天我还不确定",
    "明天或者后天的午饭", "后天（周四）的午饭", "后天再说", "不是后天开始",
    "帮朋友排后天的午饭", "后天的午饭取消了",
])
def test_substring_does_not_grant_a_date(text):
    text += "。帮忙看看安排。"
    state = read(text, _facts(text, AFTER, 1, window="后天"))
    assert "calendar" not in state.entry_profile
    assert "plan_window" in state.entry_profile["pending_fields"]


@pytest.mark.parametrize("text,selection,n", [
    ("今天和后天", "today", 3), ("明天到后天", AFTER, 2), ("明天和后天", "tomorrow", 1),
    ("后天到明天", AFTER, 2), ("明天和后天这三天", "tomorrow", 2),
    ("后天的午饭", "tomorrow", 1), ("明天的午饭", AFTER, 1),
    ("后天起排两天的午饭", AFTER, 3), ("后天起排两天的午饭", AFTER, None),
    ("今天先准备，后天起排两天的三餐", "today", 2),
])
def test_wrong_selection_and_span_are_pending(text, selection, n):
    text = "帮我排" + text
    state = read(text, _facts(text, selection, n))
    assert "plan_window" in state.entry_profile["pending_fields"]


def test_retry_only_missing_period_not_new_permissions():
    facts = _facts(PLAN, None, None)
    extra = proposal("daily_budget_rmb", 20, PLAN)
    correction = [*_facts(PLAN, AFTER, 1), extra]
    state = read(PLAN, facts, correction)
    assert (state.profile.plan_start_date, state.profile.plan_days) == ("2027-01-01", 1)
    assert state.entry_profile["team_scope"]["roles"] == facts[0]["value"]["roles"]
    assert "daily_budget_rmb" not in state.entry_profile["accepted"]
    assert not state.entry_profile.get("pending_fields")


@pytest.mark.parametrize("result", [
    [], TimeoutError(), [proposal("plan_window", AFTER, PLAN, .7)], [proposal("plan_window", AFTER, "那天")],
    [proposal("plan_window", "tomorrow", PLAN)], [proposal("plan_duration", 1, PLAN)],
])
def test_missing_or_bad_answer_cannot_publish_today(result):
    state = read(PLAN, _facts(PLAN, None, None), result)
    assert "plan_window" in state.entry_profile["pending_fields"]
    assert "calendar" not in state.entry_profile


def test_do_not_change_formal_course_or_consultation_and_no_retry_for_an_appointment():
    for raw in ["后天去公司值班，帮我排一周的饭。", "后天有一节课。"]:
        state = read(raw, _facts(raw, None, None))
        assert "calendar" not in state.entry_profile
        assert not state.entry_profile.get("pending_fields")
    facts = _facts(PLAN, None, None)
    facts[0]["value"]["ask_only"] = True
    state = read(PLAN, facts)
    assert not state.entry_profile.get("pending_fields")
    assert "calendar" not in read(PLAN, _facts(PLAN, AFTER, 1), course=True).entry_profile
    with pytest.raises((ValueError, OverflowError)):
        _calendar_start(AFTER, "后天", "后天的午饭", date.max)


def test_revising_an_entire_period_checks_relative_day_in_original_context():
    from core.calendar_revision import _start
    for relative in ("后天", "后日"):
        assert _start(relative, "整份改到" + relative + "起算。", TODAY, 2) == date(2027, 1, 1)
        for prefix in ("大", "明", "不从"):
            with pytest.raises(ValueError):
                _start(relative, "整份改到" + prefix + relative + "起算。", TODAY, 2)
