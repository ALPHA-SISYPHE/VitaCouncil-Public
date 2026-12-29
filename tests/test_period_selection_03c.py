"""只替换提案来源。普通选期独立核验日期、长度与后面的工作日程。"""
from copy import deepcopy
from datetime import date

import pytest

from core.local_archive import decode_turn, encode_turn
from core.profile_extract import extract_entry_profile
from core.schemas import UserHealthProfile
from core.session import SessionStore
from tests.test_profile_extraction import Client, default_manager, proposal, response


TODAY = date(2026, 12, 28)
FIRST = "2027-01-04"
SCOPE = dict(roles=["nutritionist", "fitness_schedule"], coupled=True, ask_only=False, safety="screened")
WEEK = "从下周一开始，请帮我排五天的三餐和散步"
REQUEST = WEEK + "。周二、周四例外，要去公司开会。"


def _facts(raw, start="weekday", n=5, window=None, length=None):
    rows = [proposal("team_scope", deepcopy(SCOPE), raw)]
    if start is not None:
        rows.append(proposal("plan_window", start, window or raw))
    if n is not None:
        rows.append(proposal("plan_duration", n, length or raw))
    return rows


def _read(raw, facts, *, course=False):
    state = SessionStore().create(UserHealthProfile(raw_text=raw), mode="dynamic", use_memory=False,
                                  today=TODAY, eval_mode=course)
    state.entry_profile.update(coordinator=True, interactive=True)
    absent_scope = not any(row["path"] == "team_scope" for row in facts)
    client = Client(response(facts), response(facts))
    assert extract_entry_profile(state.profile_manager, model_manager=default_manager(client), state=state,
                                 resolve_team=True, review_schedule=not course, resolve_calendar=True,
                                 resolve_duration=True)
    assert len(client.calls) == (2 if absent_scope else 1)
    return state


def _check(raw, facts, day, n):
    state = _read(raw, facts)
    assert not state.entry_profile.get("pending_fields")
    assert (state.profile.plan_start_date, state.profile.plan_days) == (day, n)
    archived = decode_turn(encode_turn(state))
    for path, key, value in [("plan_window", "calendar", day), ("plan_duration", "duration", n)]:
        proof = archived.profile.entry_provenance[key]
        assert proof == archived.entry_profile[key]
        assert proof["quote"] in [r["quote"] for r in facts if r["path"] in ("plan_window", "plan_duration")]
        assert archived.profile.entry_evidence["ev_entry_profile_" + path] == dict(value=value, quote=proof["quote"])


@pytest.mark.parametrize("detail", [
    "周二周四例外。", "周二和周四我要到岗。", "周三上课。", "周二有课，周四开会。",
    "周五我在学校。", "周一和周二我都居家办公。", "周四早上要通勤。周五有会议。",
    "周二、周四是例外，周一、周三、周五都在家。", "下周二、下周四要去公司。周三上课。",
    "周二、周四的早课要提前出门。", "星期二和星期四每天8点到10点要签到。",
])
@pytest.mark.parametrize("short", [True, False])
def test_constraints_do_not_reset_the_period_or_need_to_enumerate_every_day(detail, short):
    raw = WEEK + "。" + detail
    rows = _facts(raw, window="下周一" if short else raw, length="五天" if short else raw)
    _check(raw, rows, FIRST, 5)


@pytest.mark.parametrize("detail", ["周二、周四要上课。", "周二周四有早八，", "周五开会。周三在家办公，"])
@pytest.mark.parametrize("selected,n,length", [
    ("下周一开始请排好五天的三餐。", 5, "五天"),
    ("下周一周二两天帮我安排三餐。", 2, "两天"),
])
@pytest.mark.parametrize("short", [True, False])
def test_context_can_precede_the_selected_weekdays(detail, selected, n, length, short):
    raw = detail + selected
    rows = _facts(raw, n=n, window=selected if short else raw, length=length if short else raw)
    _check(raw, rows, FIRST, n)


@pytest.mark.parametrize("case", ["wrong_quote", "week_mismatch", "skipped_day", "new_start"])
def test_context_before_selection_cannot_substitute_for_the_plan_quote(case):
    detail = "本周二、周四上课。" if case == "week_mismatch" else "周二、周四上课。"
    selected = "下周一周三两天请排三餐。" if case == "skipped_day" else "下周一开始请排两天。"
    raw = detail + selected + ("改成下周三开始。" if case == "new_start" else "")
    rows = _facts(raw, n=2, window=detail if case == "wrong_quote" else selected, length="两天")
    state = _read(raw, rows)
    assert "plan_window" in state.entry_profile["pending_fields"] and "calendar" not in state.entry_profile


@pytest.mark.parametrize("head,notes,n,start,expected", [
    ("下周一开始请排好两天的三餐和散步", "周一、周二我都居家办公", 2, "weekday", FIRST),
    ("下周一开始请排好两天的三餐和散步", "周一、周二我都居家办公", 2, "next_calendar_week", FIRST),
    ("这周三周四两天安排三餐", "周三周四都是8到10点要上课", 2, "weekday", "2026-12-30"),
    ("周三和周四这两天排好三餐", "星期三有课，星期四8:30有会议", 2, "周三", "2026-12-30"),
    ("从星期四开始连续三天排餐", "星期五在学校", 3, "星期四", "2026-12-31"),
    ("下周一至周五连续五天", "周二、周四例外", 5, "weekday", FIRST),
    ("本周日和下周一这两天", "周日要上班，周一有会要开", 2, "weekday", "2027-01-03"),
    ("下周一开始两天", "周一、周二", 2, "weekday", FIRST),
])
@pytest.mark.parametrize("sep", ["，", "。"])
def test_period_and_context_in_the_same_or_different_sentences(head, notes, n, start, expected, sep):
    raw = head + sep + notes + "。请排餐食和活动。"
    _check(raw, _facts(raw, start=start, n=n), expected, n)


@pytest.mark.parametrize("detail", [
    "本周二和周四例外。", "下下周二下下周四开会。", "改成下周三起。", "只排三天。", "日期待定。",
    "周一和周三。", "周一周二周三周四周日。", "周二周四只排这两天。", "周二上课，周四重新排。",
    "周五至周二。", "下周三开始另排三天。", "取消了。", "这几天不确定。",
])
def test_change_of_start_week_or_explicit_duration_still_blocks_even_with_short_proposals(detail):
    raw = WEEK + "。" + detail
    state = _read(raw, _facts(raw, window="下周一", length="五天"))
    assert "plan_window" in state.entry_profile["pending_fields"]
    assert "calendar" not in state.entry_profile


@pytest.mark.parametrize("error", [
    "ask_only", "no_scope", "bad_role", "bad_safety", "unverified_scope", "wrong_source", "low_date", "low_length",
    "wrong_count", "bool_count", "wrong_start", "wrong_week", "duplicate_window", "duplicate_length", "duplicate_scope",
    "only_background", "only_duration", "missing_start", "missing_duration", "wrong_window_type", "truncated_week",
])
def test_repeated_weekdays_cannot_authorize_inaccurate_or_unsupported_proposals(error):
    rows = _facts(REQUEST)
    scope, window, period = rows
    if error == "ask_only":
        scope["value"]["ask_only"] = True
    elif error == "no_scope":
        rows.remove(scope)
    elif error == "bad_role":
        scope["value"]["roles"] = ["risk_auditor"]
    elif error == "bad_safety":
        scope["value"]["safety"] = "unchecked"
    elif error == "unverified_scope":
        scope["confidence"] = .89
    elif error == "wrong_source":
        window["quote"] = "未出现的原话"
    elif error == "low_date":
        window["confidence"] = .89
    elif error == "low_length":
        period["confidence"] = .89
    elif error == "wrong_count":
        period["value"] = 2
    elif error == "bool_count":
        period["value"] = True
    elif error == "wrong_start":
        window["value"] = "today"
    elif error == "wrong_week":
        window["value"] = "本周一"
    elif error.startswith("duplicate_"):
        rows.append(deepcopy({"duplicate_window": window, "duplicate_length": period, "duplicate_scope": scope}[error]))
    elif error == "only_background":
        window["quote"] = "周二、周四例外"
    elif error == "only_duration":
        period["quote"] = "五天"
        rows.remove(window)
    elif error == "missing_start":
        rows.remove(window)
    elif error == "missing_duration":
        rows.remove(period)
    elif error == "wrong_window_type":
        window["value"] = 3
    elif error == "truncated_week":
        window["quote"] = "周一开始"
    state = _read(REQUEST, rows)
    assert "plan_window" in state.entry_profile["pending_fields"]
    assert "calendar" not in state.entry_profile


@pytest.mark.parametrize("subject", ["我朋友", "室友", "同事", "假如", "例如", "如果", "昨天说，", "不是"])
def test_do_not_transfer_the_period_from_another_person_or_hypothetical(subject):
    raw = subject + REQUEST
    state = _read(raw, _facts(raw, window="下周一", length="五天"))
    assert "plan_window" in state.entry_profile["pending_fields"]


@pytest.mark.parametrize("raw", [
    "下周三到周五这三天排餐。", "周三周四两天排餐。", "周三周五两天帮我安排活动。", "下周一开始请排两天。",
    "2027-01-04 到 2027-01-05 请排三餐。", "2027年1月4日（周一）至5日（周二）安排两天。",
    "2027年1月4日起排两天。", "1月4号到5号排餐。", "下周四周二两天帮我安排。",
])
def test_missing_period_proposals_cannot_choose_today_or_create_a_window(raw):
    state = _read(raw, _facts(raw, None, None))
    assert "plan_window" in state.entry_profile["pending_fields"]
    assert "calendar" not in state.entry_profile and "duration" not in state.entry_profile
    assert not state.evidences


@pytest.mark.parametrize("raw", [
    "帮我只安排两天。", "周三和周四有课，帮我排两天。", "星期三星期五上课，先安排两天。",
    "周二和周四我都在家办公。只排两天。", "周二开会，周五上课。排两天。", "这周三有课，帮我排两天。",
])
@pytest.mark.parametrize("full", [True, False])
def test_duration_only_and_background_weekdays_have_no_start_authority(raw, full):
    state = _read(raw, _facts(raw, None, 2, length=raw if full else "两天"))
    assert not state.entry_profile.get("pending_fields") and "calendar" not in state.entry_profile
    assert state.profile.plan_days == 2 and state.profile.plan_start_date == TODAY.isoformat()
    assert state.entry_profile["accepted"] == ["plan_duration"]


def test_existing_complete_duration_proposal_is_still_the_sole_source_of_its_start():
    quote = "下周二起连续三天"
    raw = quote + "排三餐。周三有课。"
    _check(raw, _facts(raw, None, 3, length=quote), "2027-01-05", 3)


@pytest.mark.parametrize("raw,day,n", [
    ("2027年1月4日（下周一）到2027年1月5日（下周二）排两天餐。", FIRST, 2),
    ("2027-01-04 (周一) – 2027-01-05 (周二) 安排两天。", FIRST, 2),
    ("2027年1月4日 周一 至 5 日 周二，排两天。", FIRST, 2),
    ("2027年1月4日（下周一）开始五天。周二和周四上课。", FIRST, 5),
    ("2026年12月31日（周四）到2027年1月2日（周六），连续三天。", "2026-12-31", 3),
    ("2028年2月28日（周一）至3月1日（周三），帮我排三天的三餐。", "2028-02-28", 3),
])
def test_full_dates_with_explicit_weekdays_match_the_calendar(raw, day, n):
    _check(raw, _facts(raw, day, n), day, n)


@pytest.mark.parametrize("detail", ["周二、周四要上课。", "周四在家办公。", "周一周三有会。"])
@pytest.mark.parametrize("short", [True, False])
def test_full_start_and_duration_do_not_require_a_repeated_list_of_days(detail, short):
    raw = "2027年1月4日开始排五天，" + detail
    rows = _facts(raw, FIRST, 5, "2027年1月4日" if short else raw, "五天" if short else raw)
    _check(raw, rows, FIRST, 5)


@pytest.mark.parametrize("phrase,start,quote,expected", [
    ("明天（周二）", "tomorrow", "明天", "2026-12-29"),
    ("周二（明天）", "weekday", "周二", "2026-12-29"),
    ("周三（后天）", "weekday", "周三", "2026-12-30"),
    ("明日 (2026-12-29)", "tomorrow", "明日", "2026-12-29"),
    ("明天（2026年12月29日）", "2026-12-29", "2026年12月29日", "2026-12-29"),
    ("2026年12月29日（明天）", "2026-12-29", "2026年12月29日", "2026-12-29"),
])
def test_matching_aliases_of_one_day_can_be_verified_from_a_short_quote(phrase, start, quote, expected):
    raw = phrase + "请排两天。"
    _check(raw, _facts(raw, start, 2, quote, "两天"), expected, 2)


@pytest.mark.parametrize("phrase,start,quote", [
    ("明天（周一）", "tomorrow", "明天"),
    ("周二（后天）", "weekday", "周二"),
    ("明天（下周二）", "tomorrow", "明天"),
    ("明日 (2026-12-30)", "tomorrow", "明日"),
    ("明天（2026年12月30日）", "2026-12-30", "2026年12月30日"),
    ("2026年12月30日（明天）", "2026-12-30", "2026年12月30日"),
    ("2027年1月4日开始", "today", "2027年1月4日"),
    ("2027年1月4日（周二）开始", FIRST, "2027年1月4日"),
])
def test_conflicting_day_aliases_block_a_short_quote_even_if_one_part_is_right(phrase, start, quote):
    raw = phrase + "请排两天。"
    state = _read(raw, _facts(raw, start, 2, quote, "两天"))
    assert "plan_window" in state.entry_profile["pending_fields"]
    assert "calendar" not in state.entry_profile


@pytest.mark.parametrize("raw", [
    "2027年1月4日（周二）开始排两天。", "2027年1月4日（本周一）开始排两天。",
    "2027-01-04 周三，帮我排两天。", "本周一（2027年1月4日）开始排两天。",
    "2027年1月4日（周一）到2027年1月5日（周三）排两天。",
    "2027年1月4日（周一）到2027年1月5日（本周二）排两天。",
    "2027年1月4日（周一）和2027年1月6日（周三）排两天。", "2027年1月4日（周一）至3日（周日）排两天。",
    "2027年1月4日（周一）和5日（周二）只排三天。", "2027年1月4日（周一）到5日（周二）还是别的日期。",
])
def test_contradictory_week_date_or_length_never_passes(raw):
    state = _read(raw, _facts(raw, FIRST, 2))
    assert "plan_window" in state.entry_profile["pending_fields"] and "calendar" not in state.entry_profile


@pytest.mark.parametrize("raw", [
    "周三周四三天排三餐。", "下周一开始五天，周二周四例外。", "这周三周四两天排三餐。周三上课。",
])
def test_course_input_does_not_acquire_an_interactive_calendar_hold(raw):
    state = _read(raw, _facts(raw, None, None), course=True)
    assert not state.entry_profile.get("pending_fields") and "calendar" not in state.entry_profile
