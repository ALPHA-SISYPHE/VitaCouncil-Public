"""Only local protocol calls. No language matching or live transport in these tests."""
from copy import deepcopy
from datetime import date
import json
import socket

import pytest

from agents import live_nutrition as nutrition
from core.isolation import isolation_status
from core.model_client import ModelCallManager
from core.schemas import BlackboardContext, ScheduleSlot, UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_team_continuity import OfflineClient, _command, _follow, _nutrition, _trace
from tests.test_v2_meal_period import TOOL, command, part


START = "2027-01-01"
TARGET = "2027-01-03"
REQUEST = "请核算指定餐位的费用。"
MEETING = "周二和周四晚上有固定会议"
PLAN = f"请核算未来七天三餐。{MEETING}。第一天午餐锁定。每天餐费40元。鸡蛋过敏。"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("No network calls in scoped meal tests")
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


def _team():
    client = OfflineClient()
    service = EngineService(model_manager=ModelCallManager(client, max_retries=0, extract_profile=True),
                            runner=InlineRunner(), clock=lambda: date.fromisoformat(START))
    return service, client


def _first(team, scope, slots, *, target=TARGET, external=False, days=None):
    service, client = team
    p = UserHealthProfile(raw_text=REQUEST, plan_start_date=START, plan_days=days, daily_budget_rmb=40)
    meals = [dict(date=target, meal_slot=slot, scene="home", components=[part("rice", 80), part("tofu", 100)])
             for slot in slots]
    if external:
        meals[-1] = dict(date=target, meal_slot=slots[-1], scene="external", meal_kind="external")
    client.nutrition = [_command(TOOL, scope=scope, authorization_quote=REQUEST, meals=meals), "已核算。"]
    trace = _trace(service, service.start_chat(p))
    return trace


def _basis(first):
    return nutrition.published_meal_basis(first.session_id, first.profile, _nutrition(first),
                                          first.final_plan.meal_plan, isolation_status([], [], []))


@pytest.mark.parametrize(("scope", "slots", "external"), [
    ("single_meal", ["lunch"], False),
    ("single_meal", ["dinner"], False),
    ("single_day", ["lunch", "dinner"], False),
    ("single_day", ["breakfast", "dinner"], True),
    ("single_day", ["breakfast", "lunch", "dinner"], False),
])
def test_team_explanation_keeps_actual_scope_prices_and_original_anchor(scope, slots, external):
    team = _team()
    first = _first(team, scope, slots, external=external)
    assert first.final_plan.meal_plan
    second = _follow(team, first, "费用如何估算？", "按目录估价。")
    old = _nutrition(first).structured_artifact.planning_audit
    audit = _nutrition(second).structured_artifact.planning_audit
    assert second.final_plan.meal_plan == first.final_plan.meal_plan
    assert first.profile.plan_days is None and second.profile.plan_days is None
    assert first.profile.plan_start_date == second.profile.plan_start_date == START
    assert first.final_plan.meal_plan.period_days is second.final_plan.meal_plan.period_days is None
    assert old["requested_scope"] == audit["requested_scope"] == scope
    assert old["period_summary"] == audit["period_summary"]
    assert old["coverage"] == audit["coverage"]
    assert audit["coverage"]["expected_meals"] == audit["coverage"]["planned_meals"] == len(slots)
    summary = audit["period_summary"]
    assert summary["start_date"] == summary["end_date"] == TARGET
    assert summary["period_days"] == 1 and summary["meal_slots"] == slots
    assert summary["all_requested_slots_present"] and summary["whole_days"] == (len(slots) == 3)
    assert summary["total_cost_rmb"] == first.final_plan.meal_plan.daily_plans[TARGET].total_cost_rmb
    assert (summary["total_cost_rmb"] is None) == external
    if scope == "single_meal" and not external:
        assert summary["total_cost_rmb"] == 1.24
    assert audit["turn_outcome"] == "answer_only" and not audit["changed_meals"]
    assert _basis(second)["requested_scope"] == scope


def test_external_only_has_no_catalog_authority_and_cannot_create_an_editable_menu():
    team = _team()
    first = _first(team, "single_meal", ["dinner"], external=True)
    assert first.final_plan.meal_plan is None
    assert any("目录复算" in (event.outcome or "") for event in first.dispatch_logs)
    followup = _follow(team, first, "只解释外食的计价。")
    assert followup.final_plan.meal_plan is None
    assert not _nutrition(followup).structured_artifact.planning_audit.get("based_on")


@pytest.mark.parametrize("slots", [["lunch"], ["breakfast", "dinner"]])
def test_legacy_basis_recovers_single_date_from_actual_meals_and_not_a_new_duration(slots):
    scope = "single_meal" if len(slots) == 1 else "single_day"
    first = _first(_team(), scope, slots)
    basis = json.loads(json.dumps(_basis(first), ensure_ascii=False))
    basis.pop("requested_scope")
    current = first.profile.model_copy(update={"plan_days": 1})
    restored = nutrition._restore_published_meals(current, basis)
    nutrition._recalculate_days(restored)
    assert restored.period_days is None and len(restored.daily_plans) == 7
    assert restored.planning_audit["requested_scope"] == scope
    assert restored.planning_audit["period_summary"] == _nutrition(first).structured_artifact.planning_audit["period_summary"]
    assert current.plan_start_date == START and current.plan_days == 1


def test_renewal_without_prior_meals_never_reuses_a_single_date_scope():
    first = _first(_team(), "single_meal", ["lunch"])
    basis = dict(_basis(first), meals=[])
    current = first.profile.model_copy(update={"plan_start_date": "2027-02-01", "plan_days": 5})
    restored = nutrition._restore_published_meals(current, basis)
    nutrition._recalculate_days(restored)
    assert "requested_scope" not in restored.planning_audit
    assert min(restored.daily_plans) == "2027-02-01" and restored.period_days == 5
    assert not any(day.meals for day in restored.daily_plans.values())


def test_explicit_one_day_period_is_unchanged_and_remains_distinct_from_legacy_single_meal():
    service, client = _team()
    client.nutrition = [_command(TOOL, **command(["lunch"], period_days=1, authorization_quote=REQUEST)), "已核算。"]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=REQUEST, plan_start_date=START)))
    followup = _follow((service, client), first, "解释今天午餐。")
    assert first.profile.plan_days == followup.profile.plan_days == 1
    assert first.profile.plan_start_date == followup.profile.plan_start_date == START
    assert first.final_plan.meal_plan == followup.final_plan.meal_plan
    audit = _nutrition(followup).structured_artifact.planning_audit
    assert audit["requested_scope"] == "period" and audit["coverage"]["expected_meals"] == 1
    assert audit["period_summary"] == _nutrition(first).structured_artifact.planning_audit["period_summary"]


def _profile(raw=PLAN):
    return UserHealthProfile(raw_text=raw, plan_start_date=START, plan_days=7, daily_budget_rmb=40,
                             fixed_schedule=[
                                 ScheduleSlot(day_of_week=day, start_time="18:45", end_time="21:00",
                                              label="固定会议", is_fixed=True)
                                 for day in ("Tue", "Thu")])


def _valid():
    return [
        dict(kind="budget", hard_budget_rmb=40, quote="每天餐费40元"),
        dict(kind="allergy", food_ids=["egg"], quote="鸡蛋过敏"),
        dict(kind="lock", date=START, meal_slot="lunch", quote="第一天午餐锁定"),
    ]


def _misplaced(quote=MEETING):
    return [dict(kind="lock", date=day, meal_slot="dinner", quote=quote,
                 available_start_time="19:00", available_end_time="21:00")
            for day in ("2027-01-05", "2027-01-07")]


def _write(facts):
    return _command(TOOL, **command(period_days=7, authorization_quote="请核算未来七天三餐", constraints=facts))


@pytest.mark.parametrize("guard", [False, True])
@pytest.mark.parametrize("start", ["18:45", "19:00"])
def test_misplaced_busy_windows_have_actionable_feedback_and_corrected_plan_preserves_all_real_rules(guard, start):
    team = _team()
    service, client = team
    invalid = _write([*_valid(), *_misplaced()])
    client.nutrition = [invalid, *(["已经全部安排好了。"] if guard else []), _write(_valid()), "已按登记时间核算。"]
    profile = _profile()
    for row in profile.fixed_schedule:
        row.start_time = start
    first = _trace(service, service.start_chat(profile))
    result = _nutrition(first)
    menu = result.structured_artifact
    audit = menu.planning_audit
    assert first.final_plan.meal_plan and audit["delivery_verified"]
    events = audit["tool_trace"]
    failure = events[0]["result"]
    assert failure["status"] == "tool_error" and failure["invalid_service_window"]
    assert "arguments.constraints[3]" in failure["error"] and "arguments.constraints[4]" in failure["error"]
    assert "删除对应整条日程条件" in failure["error"] and "真实锁餐" in failure["error"]
    assert "fixed_schedule" in failure["fixed_schedule_note"] and start in failure["fixed_schedule_note"]
    assert "每周二" in failure["fixed_schedule_note"] and "每周四" in failure["fixed_schedule_note"]
    first_prompt = next(messages for role, messages in client.requests if role == "nutrition")
    assert any("系统已登记 fixed_schedule" in row["content"] for row in first_prompt)
    assert any(event.get("kind") == "answer_guard" for event in events) is guard
    assert "已经全部安排好了" not in result.chat_message
    assert not audit.get("uncommitted_constraint_update")
    assert [fact["kind"] for fact in audit["constraint_facts"]] == ["budget", "allergy", "lock"]
    assert len(audit["constraint_events"]) == 3
    assert all(day.budget_passed and len(day.meals) == 3 for day in menu.daily_plans.values())
    assert not any(c["food_id"] == "egg" for d in menu.daily_plans.values() for m in d.meals for c in m.components)
    assert all(menu.daily_plans[key].meals[2].end_time <= start for key in ("2027-01-05", "2027-01-07"))
    assert menu.daily_plans[START].meals[2].end_time == "19:00"
    text = "只换第一天午餐。"
    edit = _command("apply_scoped_meal_revision", authorization_quote=text, date=START, meal_slot="lunch",
                    scene="home", components=[part("corn", 230)])
    child = _follow(team, first, text, edit)
    assert child.final_plan.meal_plan == first.final_plan.meal_plan
    assert _nutrition(child).structured_artifact.planning_audit["turn_outcome"] == "rejected"


@pytest.mark.parametrize("quote", [MEETING, "结构化字段测试", "meeting", "请保留午餐"])
def test_invalid_fields_are_rejected_by_type_not_by_language_or_time_match(quote):
    p = _profile(PLAN + quote)
    p.fixed_schedule = []
    old = nutrition._empty_artifact(p)
    original = deepcopy(old)
    args = _write([*_misplaced(quote), *_valid()])["arguments"]
    with pytest.raises(ValueError, match=r"arguments\.constraints\[0\]") as exc:
        nutrition.execute_tool(TOOL, args, p, old)
    assert "arguments.constraints[1]" in str(exc.value)
    assert "不要改成 scene" in str(exc.value)
    assert not nutrition._fixed_schedule_note(p)
    assert old == original


@pytest.mark.parametrize("fields", [
    dict(available_start_time="19:00"),
    dict(available_end_time="21:00"),
    dict(available_start_time="19:00", available_end_time="19:00"),
    dict(available_start_time="21:00", available_end_time="19:00"),
    dict(available_start_time="25:00", available_end_time="26:00"),
])
def test_invalid_scene_windows_require_two_ordered_real_clocks(fields):
    p = _profile()
    args = _write([*_valid(), dict(kind="scene", allowed_scenes=["home"], quote=MEETING, **fields)])["arguments"]
    with pytest.raises(ValueError, match=r"arguments\.constraints\[3\] 的 scene 供餐窗口"):
        nutrition.execute_tool(TOOL, args, p, nutrition._empty_artifact(p))


def test_valid_scene_window_and_lock_are_not_discarded_when_the_quote_also_mentions_a_meeting():
    p = _profile()
    lock = dict(kind="lock", date=TARGET, meal_slot="dinner", quote=PLAN)
    window = dict(kind="scene", meal_slot="dinner", quote=PLAN, allowed_scenes=["home"],
                  available_start_time="17:00", available_end_time="18:00")
    args = _write([lock, window])["arguments"]
    receipt, menu = nutrition.execute_tool(TOOL, args, p, nutrition._empty_artifact(p))
    assert receipt["status"] == "calculated"
    assert all("17:00" <= day.meals[2].start_time < day.meals[2].end_time <= "18:00"
               for day in menu.daily_plans.values())
    assert [row["kind"] for row in menu.planning_audit["constraint_facts"]] == ["lock", "scene"]
    edit = dict(date=TARGET, meal_slot="dinner", scene="home", start_time="17:30", end_time="18:00",
                authorization_quote=PLAN, components=[part("corn", 240)])
    with pytest.raises(ValueError, match="locked"):
        nutrition.execute_tool("apply_scoped_meal_revision", edit, p, menu)


def test_available_time_descriptions_are_present_in_all_meal_tool_definitions():
    for tool in nutrition.tool_definitions(BlackboardContext()):
        constraint = tool["parameters"]["properties"].get("constraints")
        if constraint:
            props = constraint["items"]["properties"]
            assert "fixed_schedule" in props["kind"]["description"]
            for key in ("available_start_time", "available_end_time"):
                assert "kind=scene" in props[key]["description"] and "lock" in props[key]["description"]
