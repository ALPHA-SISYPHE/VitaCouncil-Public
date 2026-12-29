"""营养服务离线协议夹具。工具指令为开发断言，不模拟真人输入，测试禁止外部网络请求。"""
from datetime import date, timedelta
import json
from pathlib import Path
import socket

import pytest

from agents import live_nutrition as n
from agents.live_runtime import validate_tool_arguments
from core.artifacts import ArtifactSlot, artifact_scope
from core.model_client import ModelCallManager, install_manager
from core.schemas import (BlackboardContext, ExpertId, ExpertResult, LatestArtifact,
                          NutritionArtifact, ScheduleSlot, UserHealthProfile)
from scripts.medical_acceptance import ScriptedClient
from tools.nutrition_period import period_window

MARKER = "排餐工具协议夹具"
START = "2027-01-01"
TOOL = "calculate_meal_or_plan"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("离线工具测试不允许访问网络")
    # Windows asyncio builds a local socketpair for FastAPI's in-process test transport.
    connect = socket.socket.connect

    def local_pair(sock, address):
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
            return connect(sock, address)
        deny()

    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", local_pair)


def profile(count=None, start=START, **kwargs):
    return UserHealthProfile(raw_text=MARKER, plan_days=count, plan_start_date=start, **kwargs)


def part(food, grams):
    return dict(food_id=food, grams=grams)


def rotation(slot, scene="home", **kwargs):
    return dict(meal_slot=slot, scene=scene, groups=[
        [part("rice", 90), part("brown_rice", 90), part("oats", 80)],
        [part("tofu", 140), part("egg", 100), part("chicken", 120)],
        [part("tomato", 150), part("cabbage", 150), part("carrot", 150)],
    ], **kwargs)


def command(slots=n.SLOTS, **extra):
    args = dict(scope="period", authorization_quote=MARKER, meal_slots=list(slots),
                rotation=[rotation(slot) for slot in slots])
    return {**args, **extra}


def calculate(p, args, initial=None, **kwargs):
    validate_tool_arguments(TOOL, args, n.tool_definitions(kwargs.get("blackboard_context")))
    return n.execute_tool(TOOL, args, p, initial or n._empty_artifact(p), **kwargs)


def invoke(p, operations, context=None, version=1):
    client = ScriptedClient(operations)
    slot = ArtifactSlot(ExpertId.NUTRITIONIST, f"nutritionist_single_case_v{version}", version,
                        f"nutritionist_single_case_v{version-1}" if version > 1 else None)
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(slot):
        result = n.Nutritionist().run(p, context or BlackboardContext(memory_hints={
            "allow_plan_window_change": True, "expert_thread": True, "conversation_history": []}))
    return result, client


@pytest.mark.parametrize("start,months,days,end", [
    ("2027-01-01", 1, 31, "2027-01-31"),
    ("2028-02-01", 1, 29, "2028-02-29"),
    ("2027-01-31", 1, 28, "2027-02-27"),
    ("2027-12-01", 3, 91, "2028-02-29"),
    ("2027-10-30", 3, 92, "2028-01-29"),
    ("2028-01-01", 12, 366, "2028-12-31"),
])
def test_calendar_month_endpoints_are_computed_from_start(start, months, days, end):
    p = profile(start=start)
    actual, slots = period_window({"calendar_months": months}, p, [start], False)
    assert len(actual) == days and actual[0] == start and actual[-1] == end
    assert slots == list(n.SLOTS)


@pytest.mark.parametrize("args", [
    {}, {"period_days": 0}, {"period_days": 367}, {"period_days": True},
    {"calendar_months": 13}, {"calendar_months": 1, "period_days": 30},
    {"period_days": 2, "start_date": "2027-01-03"}, {"period_days": 5, "meal_slots": ["lunch", "lunch"]},
])
def test_invalid_or_unauthorized_period_is_never_inferred(args):
    with pytest.raises(ValueError):
        period_window(args, profile(), [START], False)


def test_choosing_period_is_explicit_and_does_not_write_a_menu():
    choose = dict(tool="declare_nutrition_intent", arguments=dict(action="choose_period", quote=MARKER))
    for ctx in (BlackboardContext(), BlackboardContext(memory_hints={"expert_thread": True, "allow_plan_window_change": True})):
        result, client = invoke(profile(), [choose, "选择需要的周期。"], ctx)
        audit = result.structured_artifact.planning_audit
        assert audit["period_choice_required"] is True
        assert not audit["delivery_verified"] and not audit["changed_meals"]
        assert not result.evidences and not result.judgments and len(client.requests) == 2
    p = profile(5)
    with pytest.raises(ValueError, match="已选择"):
        n.execute_tool(choose["tool"], choose["arguments"], p, n._empty_artifact(p))


def test_consultation_does_not_request_a_period_or_generate_a_menu():
    response, client = invoke(profile(), ["咨询回执。"])
    audit = response.structured_artifact.planning_audit
    assert audit["turn_outcome"] == "answer_only"
    assert not audit.get("period_choice_required") and not audit["changed_meals"]
    assert len(client.requests) == 1


@pytest.mark.parametrize("days,slots", [(1, ["dinner"]), (5, ["lunch", "dinner"]), (7, ["lunch"]), (12, n.SLOTS)])
def test_partial_coverage_is_complete_for_the_request_only(days, slots):
    p = profile(days, daily_budget_rmb=60)
    receipt, menu = calculate(p, command(slots))
    audit = menu.planning_audit
    assert menu.period_days == len(menu.daily_plans) == days
    assert audit["coverage"]["expected_meals"] == audit["coverage"]["planned_meals"] == days * len(slots)
    assert all([m.meal_slot for m in day.meals] == list(slots) for day in menu.daily_plans.values())
    assert audit["period_summary"]["whole_days"] is (len(slots) == 3)
    assert receipt["complete"] and receipt["status"] == "calculated"
    assert all(row.budget_passed is (True if len(slots) == 3 else None) for row in menu.daily_plans.values())
    assert all(row.nutrition_complete is (len(slots) == 3) for row in menu.daily_plans.values())
    assert NutritionArtifact.model_validate_json(menu.model_dump_json()) == menu


def test_partial_day_does_not_claim_calorie_or_budget_success():
    p = profile(5, daily_budget_rmb=60)
    args = command(["lunch"], constraints=[dict(kind="target", target_kcal=2222, quote=MARKER)])
    receipt, menu = calculate(p, args)
    assert receipt["budget_passed"] is None
    assert all(row["target_passed"] is None for row in receipt["daily_targets"])
    assert menu.planning_audit["delivery_verified"]
    p = profile(5, daily_budget_rmb=0)
    receipt, menu = calculate(p, command(["dinner"]))
    assert receipt["status"] == "needs_revision" and receipt["budget_passed"] is False
    assert not menu.planning_audit["publishable"]
    assert all(row["overage_rmb"] > 0 for row in receipt["daily_costs"])


def test_one_month_honors_day_overrides_weekends_and_unknown_costs():
    p = profile(daily_budget_rmb=50)
    args = command(["lunch"], calendar_months=1,
                   rotation=[rotation("lunch", "canteen"), rotation("lunch", weekdays=["Sat", "Sun"])],
                   meals=[dict(date="2027-01-09", meal_slot="lunch", meal_kind="external", scene="banquet"),
                          dict(date="2027-01-25", meal_slot="lunch", meal_kind="skipped", scene="external")])
    receipt, menu = calculate(p, args)
    assert len(menu.daily_plans) == 31
    assert not receipt["verified"] and menu.planning_audit["delivery_verified"]
    known = 0
    for key, day in menu.daily_plans.items():
        meal, = day.meals
        if key in {"2027-01-09", "2027-01-25"}:
            assert day.total_cost_rmb is None and day.total_intake_kcal is None and day.budget_passed is None
        else:
            assert meal.scene == ("home" if date.fromisoformat(key).weekday() >= 5 else "canteen")
            known += meal.cost_rmb
    summary = receipt["period_summary"]
    assert summary["known_cost_subtotal_rmb"] == round(known, 2)
    assert summary["catalog_meals"] == 29 and summary["unknown_cost_meals"] == 2
    assert summary["total_cost_rmb"] is None


def test_quarter_replays_catalog_amounts_and_does_not_multiply_a_week():
    p = profile(daily_budget_rmb=20)
    args = command(calendar_months=3, constraints=[dict(kind="allergy", quote=MARKER, food_ids=["egg"])])
    result, client = invoke(p, [dict(tool=TOOL, arguments=args), "核算完毕。"])
    menu = result.structured_artifact
    audit = menu.planning_audit
    assert audit["period_summary"]["end_date"] == "2027-03-31" and len(menu.daily_plans) == 90
    assert audit["coverage"]["planned_meals"] == 270 and audit["budget_passed"] is True
    assert len(client.requests) == 2 and audit["tool_trace"][0]["result"]["preview_only"] is True
    assert len(json.dumps(audit["tool_trace"][0]["result"], ensure_ascii=False)) < 7500
    assert len(n._compact_context(menu)["plan"]) == 2
    folder = Path(__file__).resolve().parents[1] / "data" / "nutrition"
    foods = {r["food_id"]: r for r in json.loads((folder / "foods.json").read_text(encoding="utf8"))["foods"]}
    prices = {r["food_id"]: r["rmb_per_edible_100g"] for r in json.loads((folder / "prices.json").read_text(encoding="utf8"))["prices"]}
    menus = []
    for key, day in menu.daily_plans.items():
        energy = total = 0
        codes = []
        for meal in day.meals:
            assert meal.date == key and meal.scene == "home"
            ids = tuple(p["food_id"] for p in meal.components)
            assert "egg" not in ids
            codes.append(ids)
            expected = round(sum(prices[p["food_id"]] * p["grams"] / 100 for p in meal.components), 2)
            kcal = round(sum(foods[p["food_id"]]["nutrients_per_100g"]["energy_kcal"] * p["grams"] /
                             foods[p["food_id"]]["basis_g"] for p in meal.components), 2)
            assert (meal.cost_rmb, meal.meal_kcal) == (expected, kcal)
            total += expected
            energy += kcal
        assert day.budget_passed is True and day.total_cost_rmb == round(total, 2)
        assert day.total_intake_kcal == round(energy, 2)
        menus.append(tuple(codes))
    assert len(set(menus)) >= 45
    assert len({tuple(menus[i:i + 7]) for i in range(0, 84, 7)}) == 12
    assert ExpertResult.model_validate_json(result.model_dump_json()) == result


def test_finite_stock_persists_through_revision_and_cannot_be_counted_twice():
    p = profile(5, daily_budget_rmb=50)
    on_hand = [part("egg", 100)]
    args = command(["dinner"], inventory=on_hand, constraints=[dict(kind="preference", quote=MARKER, food_ids=["egg"])])
    _, menu = calculate(p, args)
    assert menu.planning_audit["period_summary"]["remaining_inventory_g"] == {"egg": 0}
    days = [(day, meal) for day, row in menu.daily_plans.items() for meal in row.meals]
    assert sum(part["grams"] for _, m in days for part in m.components if part["food_id"] == "egg") == 100
    target = next(day for day, meal in days if all(p["food_id"] != "egg" for p in meal.components))
    edit = dict(date=target, meal_slot="dinner", scene="home", components=on_hand, authorization_quote=MARKER)
    receipt, draft = n.execute_tool("apply_scoped_meal_revision", edit, p, menu)
    assert receipt["status"] == "needs_revision"
    assert draft.planning_audit["constraint_violations"][0]["kind"] == "inventory_exceeded"
    assert not draft.planning_audit["delivery_verified"] and menu.planning_audit["delivery_verified"]


def test_day_specific_and_weekly_commitments_distinguish_cross_midnight():
    p = profile(21, fixed_schedule=[
        ScheduleSlot(date="2027-01-03", day_of_week="Sun", end_day_of_week="Mon",
                     start_time="22:10", end_time="08:00", label="A", is_fixed=True),
        ScheduleSlot(date="2027-01-04", day_of_week="Mon", start_time="18:15",
                     end_time="19:20", label="B", is_fixed=True),
        ScheduleSlot(day_of_week="Wed", start_time="12:00", end_time="13:00", label="C", is_fixed=True),
    ])
    _, menu = calculate(p, command())
    monday = menu.daily_plans["2027-01-04"]
    assert monday.meals[0].start_time == "08:00" and monday.meals[2].end_time <= "18:15"
    later = menu.daily_plans["2027-01-11"]
    assert later.meals[0].start_time == "07:30" and later.meals[2].start_time == "18:30"
    assert all(menu.daily_plans[key].meals[1].end_time <= "12:00"
               for key in ["2027-01-06", "2027-01-13", "2027-01-20"])


def test_infeasible_or_incomplete_period_never_mutates_published_state():
    p = profile(8)
    old = n._empty_artifact(p)
    original = old.model_dump_json()
    fixed = dict(meal_slot="dinner", scene="home", components=[part("egg", 50)])
    with pytest.raises(ValueError, match="前一周"):
        calculate(p, command(["dinner"], rotation=[fixed]), old)
    with pytest.raises(ValueError, match="缺少餐次"):
        calculate(p, command(["lunch", "dinner"], rotation=[rotation("lunch")]), old)
    with pytest.raises(ValueError, match="库存"):
        calculate(p, command(["dinner"], rotation=[fixed], inventory=[part("egg", 50)]), old)
    with pytest.raises(ValueError, match="当前已选周期"):
        calculate(p, command(period_days=5), old)
    assert old.model_dump_json() == original


def test_explicit_request_for_repeated_meals_requires_a_real_source():
    p = profile(30)
    row = dict(meal_slot="dinner", scene="home", components=[part("tofu", 180)])
    args = command(["dinner"], rotation=[row])
    with pytest.raises(ValueError, match="Quote"):
        calculate(p, dict(args, repeat_quote="absent"))
    _, menu = calculate(p, dict(args, repeat_quote=MARKER))
    assert menu.planning_audit["repeat_source"]["quote"] == MARKER
    assert len(menu.daily_plans) == 30


def test_directory_search_exposes_only_rechecked_original_excerpt(monkeypatch):
    from tools import health_references as refs
    from tools.health_discovery import BEIJING, COLUMNS
    title = "谷物搭配测试条目"
    quote = "这是用于离线核对谷物搭配检索的测试短句。"
    index = f'<a href="./202501/t20250103_1234567.html" title="{title}">标题</a>'
    article = (f'<html><head><title>{title}</title><meta name="ArticleTitle" content="{title}">'
               '<meta name="PubDate" content="2025-01-03"></head>'
               f'<body><div id="zoom"><p>{quote}</p></div></body></html>')
    url = BEIJING.address("20250103_1234567")
    visited = []
    def read(urls, deadline):
        visited.extend(urls)
        return {key: html for key, html in ((BEIJING.url, index), (url, article)) if key in urls}
    monkeypatch.setattr(refs, "_batch", read)
    request = dict(tool="search_health_references", arguments={"keywords": ["谷物搭配"]})
    result, client = invoke(profile(), [request, "已核对原文短引。"])
    audit = result.structured_artifact.planning_audit
    row, = audit["health_references"]
    assert row["quote"] == quote and row["url"] == url and row["status"] == "excerpt"
    assert row["scope"] and row["locator"] and row["summary"] == ""
    assert set(visited) == {c.url for c in COLUMNS} | {url}
    assert MARKER not in str(visited) and "谷物搭配" not in str(visited)
    assert quote in str(client.requests[-1]) and not result.evidences
    assert audit["turn_outcome"] == "answer_only" and not audit["delivery_verified"]


def test_selecting_period_then_planning_reuses_existing_food_constraints():
    base = profile()
    declaration = dict(tool="declare_nutrition_intent", arguments=dict(
        action="choose_period", quote=MARKER,
        constraints=[dict(kind="allergy", quote=MARKER, food_ids=["egg"])]))
    first, _ = invoke(base, [declaration, "待选择。"])
    assert first.structured_artifact.planning_audit["period_choice_required"]
    next_text = "五天"
    p = base.model_copy(update={"raw_text": next_text})
    ctx = BlackboardContext(latest_artifacts={ExpertId.NUTRITIONIST: first}, memory_hints={
        "expert_thread": True, "allow_plan_window_change": True,
        "conversation_history": [{"role": "user", "content": MARKER}]})
    args = command(["breakfast"], period_days=5, authorization_quote=next_text)
    second, _ = invoke(p, [dict(tool=TOOL, arguments=args), "已完成核算。"], ctx, version=2)
    audit = second.structured_artifact.planning_audit
    assert not audit.get("period_choice_required") and audit["delivery_verified"]
    assert audit["coverage"]["planned_meals"] == 5 and audit["constraint_facts"][0]["food_ids"] == ["egg"]
    assert all(part["food_id"] != "egg" for d in second.structured_artifact.daily_plans.values()
               for meal in d.meals for part in meal.components)


def test_quarter_round_trip_only_changes_authorized_meal_and_replays_budget():
    p = profile(90, daily_budget_rmb=35)
    args = command(constraints=[dict(kind="avoid", quote=MARKER, food_ids=["egg"])])
    first, _ = invoke(p, [dict(tool=TOOL, arguments=args), "核算完毕。"])
    original = first.model_dump_json()
    restored = ExpertResult.model_validate_json(original)
    ctx = BlackboardContext.model_validate_json(BlackboardContext(
        latest_artifacts={ExpertId.NUTRITIONIST: restored},
        memory_hints={"expert_thread": True, "allow_plan_window_change": True,
                      "conversation_history": [{"role": "user", "content": MARKER}]}).model_dump_json())
    target = (date.fromisoformat(START) + timedelta(days=73)).isoformat()
    p2 = p.model_copy(update={"raw_text": "改一顿饭"})
    requests = [
        dict(tool="lookup_meal_plan", arguments=dict(start_date=target)),
        dict(tool="apply_scoped_meal_revision", arguments=dict(date=target, meal_slot="dinner", scene="home",
             components=[part("tofu", 130), part("corn", 175), part("spinach", 160)], authorization_quote=p2.raw_text)),
        "核算完毕。"]
    second, _ = invoke(p2, requests, ctx, version=2)
    plan, revised = first.structured_artifact, second.structured_artifact
    audit = revised.planning_audit
    assert audit["turn_outcome"] == "revised" and audit["changed_dates"] == [target]
    assert len(audit["changed_meals"]) == 1 and audit["coverage"]["planned_meals"] == 270
    assert audit["period_summary"]["budget_passed"] is True
    assert audit["constraint_facts"][0]["food_ids"] == ["egg"]
    assert list(audit["tool_trace"][0]["result"]["days"]) == [target]
    assert len(json.dumps(audit["tool_trace"][1]["result"], ensure_ascii=False)) < 7500
    assert first.model_dump_json() == original
    changes = [(key, idx) for key in plan.daily_plans for idx in range(3)
               if plan.daily_plans[key].meals[idx] != revised.daily_plans[key].meals[idx]]
    assert changes == [(target, 2)]
    assert all(revised.daily_plans[key] == row for key, row in plan.daily_plans.items() if key != target)
    update = revised.daily_plans[target]
    assert update.total_cost_rmb == round(sum(m.cost_rmb for m in update.meals), 2)
    assert update.total_intake_kcal == round(sum(m.meal_kcal for m in update.meals), 2)
    assert audit["period_summary"]["total_cost_rmb"] == round(sum(row.total_cost_rmb for row in revised.daily_plans.values()), 2)


def test_single_meal_revision_cannot_create_an_unrequested_slot_or_change_a_lock():
    p = profile(5, daily_budget_rmb=20)
    args = command(["dinner"], constraints=[dict(kind="lock", quote=MARKER, date=START, meal_slot="dinner")])
    _, plan = calculate(p, args)
    edit = dict(date=START, meal_slot="breakfast", scene="home", components=[part("egg", 50)], authorization_quote=MARKER)
    with pytest.raises(ValueError, match="没有该餐位"):
        n.execute_tool("apply_scoped_meal_revision", edit, p, plan)
    with pytest.raises(ValueError, match="locked"):
        n.execute_tool("apply_scoped_meal_revision", dict(edit, meal_slot="dinner"), p, plan)
    assert all(len(row.meals) == 1 for row in plan.daily_plans.values())


def test_after_schedule_change_move_one_occurrence_only():
    from test_live_nutrition import revision_args, revision_context, revise
    p = profile(19)
    _, plan = calculate(p, command())
    dated = p.model_copy(update={"fixed_schedule": [ScheduleSlot(date="2027-01-11",
        day_of_week="Mon", start_time="18:45", end_time="21:00", label="A", is_fixed=True)]})
    other = "2027-01-04"
    result, before = revise(dated, plan, revision_context(plan, day=other), revision_args(day=other))
    assert result["status"] == "unchanged" and before == plan
    target = "2027-01-11"
    result, revised = revise(dated, plan, revision_context(plan, day=target), revision_args(day=target))
    assert result["status"] == "revised"
    assert revised.daily_plans[target].meals[2].start_time == "18:00"
    assert all(revised.daily_plans[key] == row for key, row in plan.daily_plans.items() if key != target)
    assert revised.daily_plans[target].total_cost_rmb == plan.daily_plans[target].total_cost_rmb


def test_standalone_today_is_kept_separate_from_a_five_day_period():
    p = profile()
    standalone = dict(tool="validate_nutrition_constraints", arguments=dict(
        date=START, meal_slot="lunch", scene="home", standalone_quote=MARKER, constraints=[],
        components=[part("tofu", 130), part("corn", 175)]))
    future = command(start_date="2027-01-04", period_days=5)
    response, _ = invoke(p, [standalone, dict(tool=TOOL, arguments=future), "单餐另计。"])
    menu = response.structured_artifact
    audit = menu.planning_audit
    assert START not in menu.daily_plans and len(menu.daily_plans) == 5
    extra, = audit["standalone_meals"]
    assert extra["date"] == START and extra["meal_slot"] == "lunch"
    assert "七日餐单" not in response.chat_message
    assert audit["period_summary"]["planned_meals"] == 15


FIRST_REQUEST = "请帮我安排饮食。每天餐费40元，以食堂为主，不吃动物内脏，鸡蛋过敏。"
PERIOD_REPLY = "未来五天"


def _period_declaration(*, tagged=True):
    facts = [dict(kind="budget", quote="每天餐费40元", hard_budget_rmb=40),
             dict(kind="scene", quote="以食堂为主", allowed_scenes=["canteen"]),
             dict(kind="avoid", quote="不吃动物内脏", food_ids=[]),
             dict(kind="allergy", quote="鸡蛋过敏", food_ids=["egg"])]
    if tagged:
        facts[2]["restriction_tags"] = ["animal_offal"]
    return dict(tool="declare_nutrition_intent", arguments=dict(
        action="choose_period", quote="请帮我安排饮食", constraints=facts))


def _awaiting_period(*, tagged=True):
    first = _period_declaration(tagged=tagged)
    base = profile().model_copy(update={"raw_text": FIRST_REQUEST})
    initial, _ = invoke(base, [first, "请选周期。"])
    previous = ExpertResult.model_validate_json(initial.model_dump_json())
    assert previous.structured_artifact.planning_audit["period_choice_required"]
    context = BlackboardContext(latest_artifacts={ExpertId.NUTRITIONIST: previous}, memory_hints={
        "expert_thread": True, "allow_plan_window_change": True, "calendar_today": START,
        "conversation_history": [dict(role="user", content=FIRST_REQUEST),
                                 dict(role="assistant", content="请选周期。")]})
    return base.model_copy(update={"raw_text": PERIOD_REPLY}), context


def _five_day_commit(**kwargs):
    args = command(period_days=5, authorization_quote=PERIOD_REPLY,
                   rotation=[rotation(slot, "canteen") for slot in n.SLOTS], **kwargs)
    return dict(tool=TOOL, arguments=args)


@pytest.mark.parametrize("send_again", [False, True])
@pytest.mark.parametrize("provided_length", [False, True])
def test_period_reply_authorizes_first_version_and_keeps_exact_prior_facts(send_again, provided_length):
    p, ctx = _awaiting_period()
    if provided_length:
        p.plan_days = 5
    old = ctx.latest_artifacts[ExpertId.NUTRITIONIST].structured_artifact
    assert not old.planning_audit["unresolved_constraints"]
    prior = old.planning_audit["constraint_facts"]
    changes = _period_declaration()["arguments"]["constraints"] if send_again else []
    if changes:
        for row, saved in zip(changes, prior):
            row.update(constraint_id=saved["constraint_id"], source_index=0)
    current, client = invoke(p, [_five_day_commit(constraints=changes), "已核算 5 天 15 餐。"], ctx, 2)
    menu = current.structured_artifact
    audit = menu.planning_audit
    assert len(client.requests) == 2 and audit["delivery_verified"]
    assert len(menu.daily_plans) == 5 and audit["coverage"]["planned_meals"] == 15
    assert audit["source_reference"] == {"quote": PERIOD_REPLY, "source_index": 1}
    assert audit["daily_budget_rmb"] == 40 and audit["budget_passed"] is True
    assert audit["constraint_facts"] == prior
    assert audit["constraint_events"] == old.planning_audit["constraint_events"]
    assert audit["unresolved_constraints"] == [] and "period_choice_required" not in audit
    assert all(meal.scene == "canteen" and all(part["food_id"] != "egg" for part in meal.components)
               for day in menu.daily_plans.values() for meal in day.meals)
    assert "供餐方确认" in current.chat_message and "调整了" not in current.chat_message
    assert sum(len(d.meals) for d in old.daily_plans.values()) == 0


def test_unresolved_avoidance_may_be_completed_by_same_historical_category_quote():
    p, ctx = _awaiting_period(tagged=False)
    old = ctx.latest_artifacts[ExpertId.NUTRITIONIST].structured_artifact
    missing, = old.planning_audit["unresolved_constraints"]
    changes = _period_declaration()["arguments"]["constraints"]
    current, _ = invoke(p, [_five_day_commit(constraints=changes), "已核对。"], ctx, 2)
    audit = current.structured_artifact.planning_audit
    assert audit["delivery_verified"] and audit["coverage"]["planned_meals"] == 15
    assert audit["unresolved_constraints"] == []
    matches = [f for f in audit["constraint_facts"] if f["constraint_id"] == missing]
    assert len(matches) == 1 and matches[0]["restriction_tags"] == ["animal_offal"]
    assert matches[0]["source_index"] == 0


@pytest.mark.parametrize("case", ["raise_budget", "remove_allergy", "change_scene", "retract",
                                  "authorize_with_previous", "new_food_ids", "budget_on_scene"])
def test_historical_restatement_is_never_permission_to_change_limits(case):
    p, ctx = _awaiting_period()
    previous = ctx.latest_artifacts[ExpertId.NUTRITIONIST].structured_artifact
    before = previous.model_dump_json()
    facts = previous.planning_audit["constraint_facts"]
    changes = _period_declaration()["arguments"]["constraints"]
    for fact, row in zip(facts, changes):
        row.update(constraint_id=fact["constraint_id"], source_index=0)
    request = _five_day_commit(constraints=changes)
    if case == "raise_budget":
        changes[0]["hard_budget_rmb"] = 90
    elif case == "remove_allergy":
        changes[3]["food_ids"] = []
    elif case == "new_food_ids":
        changes[3]["food_ids"] = ["milk"]
    elif case == "change_scene":
        changes[1]["allowed_scenes"] = ["home", "canteen"]
    elif case == "budget_on_scene":
        changes[1]["hard_budget_rmb"] = 90
    elif case == "retract":
        changes[3]["action"] = "retract"
    else:
        request["arguments"].update(authorization_quote="请帮我安排饮食", source_index=0)
    current, _ = invoke(p, [request, request, "已经排好。"], ctx, 2)
    audit = current.structured_artifact.planning_audit
    assert audit["turn_outcome"] == "rejected" and not audit["delivery_verified"]
    assert audit["constraint_facts"] == facts and audit["daily_budget_rmb"] == 40
    assert "本轮没有生成餐单" in current.chat_message and "已经排好" not in current.chat_message
    assert "餐次没有变动" not in current.chat_message
    assert previous.model_dump_json() == before


@pytest.mark.parametrize("kind,quote,tags,unresolved", [
    ("avoid", "不吃动物内脏", ["animal_offal"], False),
    ("avoid", "鸡蛋过敏", ["animal_offal"], True),
    ("allergy", "不吃动物内脏", ["animal_offal"], True),
    ("avoid", "不吃动物内脏", [], True),
    ("allergy", "鸡蛋过敏", ["egg"], False),
])
def test_known_tag_with_no_catalog_rows_is_not_a_blanket_exemption(kind, quote, tags, unresolved):
    p = profile().model_copy(update={"raw_text": FIRST_REQUEST})
    fact = dict(kind=kind, quote=quote, food_ids=[])
    if tags:
        fact["restriction_tags"] = tags
    ctx = BlackboardContext(memory_hints={"expert_thread": True})
    args = dict(action="choose_period", quote="请帮我安排饮食", constraints=[fact])
    _, plan = n.execute_tool("declare_nutrition_intent", args, p, n._empty_artifact(p), blackboard_context=ctx)
    assert bool(plan.planning_audit["unresolved_constraints"]) is unresolved
    if tags == ["egg"]:
        assert plan.planning_audit["constraint_facts"][0]["food_ids"] == ["egg"]


def test_failed_initial_period_write_can_retry_same_requested_range_without_revision_authorization():
    p, ctx = _awaiting_period()
    invalid = _five_day_commit()
    invalid["arguments"]["rotation"][0]["scene"] = "home"
    response, _ = invoke(p, [invalid, "全部排好了。", _five_day_commit(), "实际核算完成。"], ctx, 2)
    audit = response.structured_artifact.planning_audit
    assert any(row.get("kind") == "answer_guard" for row in audit["tool_trace"])
    assert audit["delivery_verified"] and audit["coverage"]["planned_meals"] == 15
    assert "全部排好了" not in response.chat_message


def test_preferences_apply_only_within_requested_slots_and_never_override_exclusions():
    p = profile(31)
    slots = ["lunch", "dinner"]

    def build(slot=None, blocked=False):
        facts = [dict(kind="preference", quote=MARKER, meal_slot=slot, food_ids=["tofu"])] if slot else []
        if blocked:
            facts.append(dict(kind="allergy", quote=MARKER, food_ids=["tofu"]))
        _, result = calculate(p, command(slots, constraints=facts))
        assert all([m.meal_slot for m in day.meals] == slots for day in result.daily_plans.values())
        return result.daily_plans

    def count(days, slot):
        return sum(any(part["food_id"] == "tofu" for part in meal.components)
                   for day in days.values() for meal in day.meals if meal.meal_slot == slot)

    neutral = build()
    assert build("breakfast") == neutral
    for slot in slots:
        assert count(build(slot), slot) > count(neutral, slot)
    restricted = build("lunch", blocked=True)
    assert count(restricted, "lunch") == count(restricted, "dinner") == 0


@pytest.mark.parametrize("provide_duration", [False, True])
def test_http_choosing_five_days_carries_forward_budget_allergy_and_canteen(provide_duration):
    from tests.test_expert_threads import FOOD, _offline, _post, _read
    repeated = _period_declaration()["arguments"]["constraints"]
    protocol = [_period_declaration(), "请选排餐周期。", _five_day_commit(constraints=repeated), "核算已完成。"]
    client, _ = _offline(protocol, clock=lambda: date.fromisoformat(START))
    with client:
        thread, first = _read(_post(client, FOOD, FIRST_REQUEST))
        _, second = _read(_post(client, FOOD, PERIOD_REPLY, thread, **({"plan_days": 5} if provide_duration else {})))
    audit = second.structured_artifact.planning_audit
    assert first.structured_artifact.planning_audit["period_choice_required"] is True
    assert audit["delivery_verified"] and second.structured_artifact.period_days == 5
    assert audit["budget_passed"] and audit["daily_budget_rmb"] == 40
    assert audit["coverage"]["planned_meals"] == 15
    assert all(meal.scene == "canteen" and all(item["food_id"] != "egg" for item in meal.components)
               for day in second.structured_artifact.daily_plans.values() for meal in day.meals)


def test_http_cross_month_revision_preserves_scope_source_and_original_conditions_after_failure():
    from tests.test_expert_threads import FOOD, _offline, _post, _read, _tool
    now = date.fromisoformat(START)
    target = "2027-03-15"
    p1, p2 = "改三月十五日的晚餐，保留所有条件。", "只改三月十六日的晚餐。"
    facts = _period_declaration()["arguments"]["constraints"]
    first = command(calendar_months=3, authorization_quote=FIRST_REQUEST,
                    rotation=[rotation(slot, "canteen") for slot in n.SLOTS], constraints=facts)
    edit = dict(meal_slot="dinner", components=[part("corn", 135), part("tofu", 120), part("tomato", 180)],
                scene="canteen", date=target, authorization_quote=p1, constraints=facts)
    old_budget = dict(kind="budget", hard_budget_rmb=80, quote=facts[0]["quote"])
    invalid = dict(edit, date="2027-03-16", authorization_quote=p2, constraints=[old_budget])
    retry = dict(edit, date="2027-03-16", authorization_quote=p2, constraints=[])
    client, _ = _offline([_tool(TOOL, **first), "已核算三个月。",
                          _tool("apply_scoped_meal_revision", **edit), "已按指定条件核算。",
                          _tool("apply_scoped_meal_revision", **invalid), "已放宽预算。",
                          _tool("apply_scoped_meal_revision", **retry), "已按原条件核算。"],
                         clock=lambda: now)
    with client:
        thread, initial = _read(_post(client, FOOD, FIRST_REQUEST, plan_days=90))
        now = date(2027, 2, 16)
        _, changed = _read(_post(client, FOOD, p1, thread))
        _, failed = _read(_post(client, FOOD, p2, thread))
        _, final = _read(_post(client, FOOD, p2, thread))
    original = initial.structured_artifact
    menu = changed.structured_artifact
    audit = menu.planning_audit
    assert audit["delivery_verified"] and audit["coverage"]["planned_meals"] == 270
    assert audit["changed_dates"] == [target] and audit["source_reference"]["quote"] == p1
    assert audit["constraint_facts"] == original.planning_audit["constraint_facts"]
    assert sum(day == menu.daily_plans[key] for key, day in original.daily_plans.items()) == 89
    assert menu.daily_plans[target].meals[:2] == original.daily_plans[target].meals[:2]
    denied = failed.structured_artifact
    assert denied.daily_plans == menu.daily_plans and denied.planning_audit["turn_outcome"] == "rejected"
    assert denied.planning_audit["daily_budget_rmb"] == 40 and "已放宽预算" not in failed.chat_message
    latest = final.structured_artifact
    assert latest.planning_audit["changed_dates"] == ["2027-03-16"]
    assert latest.planning_audit["delivery_verified"] and latest.planning_audit["budget_passed"] is True
    assert latest.planning_audit["constraint_facts"] == audit["constraint_facts"]
    assert latest.daily_plans[target] == menu.daily_plans[target]
    assert not latest.planning_audit.get("uncommitted_constraint_update")


@pytest.mark.parametrize("slots", [["lunch"], ["lunch", "dinner"], list(n.SLOTS)])
def test_five_day_model_receipt_uses_exact_aggregate_and_one_example(slots):
    p = profile(5, daily_budget_rmb=40)
    result, client = invoke(p, [dict(tool=TOOL, arguments=command(slots)), "已按指定范围核算。"])
    menu = result.structured_artifact
    receipt = menu.planning_audit["tool_trace"][0]["result"]
    amounts = [d.total_cost_rmb for d in menu.daily_plans.values()]
    assert len(client.requests) == 2 and receipt["preview_only"] is True
    assert receipt["estimated_range_per_planned_day_rmb"] == {"min": min(amounts), "max": max(amounts)}
    assert receipt["period_summary"]["whole_days"] is (len(slots) == 3)
    assert receipt["period_summary"]["planned_meals"] == len(slots) * 5
    assert receipt["period_summary"]["total_cost_rmb"] == round(sum(amounts), 2)
    assert receipt["daily_costs"] == [] and receipt["daily_targets"] == []
    assert len(receipt["meals"]) == 1 and "cost_rmb" not in receipt["meals"][0]
    assert len(json.dumps(receipt, ensure_ascii=False)) < 1700
    assert len(menu.planning_audit["daily_costs"]) == 5
    assert sum(len(d.meals) for d in menu.daily_plans.values()) == 5 * len(slots)


def test_weekly_price_check_does_not_imply_adequate_portions():
    args = command(rotation=[dict(meal_slot=slot, scene="home", components=[part("rice", 75)])
                             for slot in n.SLOTS])
    result, client = invoke(profile(5, daily_budget_rmb=40), [dict(tool=TOOL, arguments=args), "按目录估价。"])
    plan = result.structured_artifact
    assert plan.planning_audit["budget_passed"] is True and len(client.requests) == 2
    assert all(day.daily_target_kcal is None for day in plan.daily_plans.values())
    assert "能量偏低" in plan.planning_audit["tool_trace"][0]["result"]["reply_guidance"]
    assert result.chat_message.count("勿按此长期限量进食") == 1
    assert n.portion_review(plan.daily_plans.values())
    day = plan.daily_plans[START]
    day.total_intake_kcal = 1200
    assert n.portion_review([day])
    day.total_intake_kcal = 1201
    assert not n.portion_review([day])
    day.total_intake_kcal = 1050
    day.meals[0].meal_kind = "external"
    assert not n.portion_review([day])
    day.meals.pop(0)
    assert not n.portion_review([day])


def test_unknown_external_meal_has_no_aggregate_price_or_complete_budget_claim():
    args = command(meals=[dict(date=START, meal_slot="lunch", scene="banquet", meal_kind="external")])
    result, _ = invoke(profile(5, daily_budget_rmb=40), [dict(tool=TOOL, arguments=args), "有一餐待定。"])
    receipt = result.structured_artifact.planning_audit["tool_trace"][0]["result"]
    assert receipt["estimated_range_per_planned_day_rmb"] is None
    assert receipt["period_summary"]["total_cost_rmb"] is None and receipt["budget_passed"] is None
    assert receipt["meal_exceptions"] == [dict(date=START, meal_slot="lunch", meal_kind="external")]


def test_pending_first_choice_restores_only_confirmed_long_term_conditions():
    from agents.conversation.expert_turn import _fresh_menu
    p, ctx = _awaiting_period()
    previous = ctx.latest_artifacts[ExpertId.NUTRITIONIST].structured_artifact
    fresh = _fresh_menu(p.model_copy(update={"plan_days": 5}), previous)
    assert fresh.planning_audit["period_choice_required"] is True
    assert fresh.planning_audit["daily_budget_rmb"] == 40
    assert fresh.planning_audit["constraint_facts"] == previous.planning_audit["constraint_facts"]
    assert not fresh.planning_audit.get("turn_intent") and len(fresh.daily_plans) == 5
    assert not any(d.meals for d in fresh.daily_plans.values())


@pytest.mark.parametrize(("length", "index"), [(5, 2), (90, 73)])
@pytest.mark.parametrize("reply", ["临时外食超过约18.4元就超40元，少内脏。", "外食时少量内脏也可以。"])
def test_external_edit_uses_affected_day_cost_and_preserves_hard_avoidance(length, index, reply):
    p = profile(length, daily_budget_rmb=40).model_copy(update={"raw_text": FIRST_REQUEST})
    first = command(authorization_quote=FIRST_REQUEST, rotation=[rotation(slot, "canteen") for slot in n.SLOTS],
                    constraints=[dict(kind="avoid", quote="不吃动物内脏", restriction_tags=["animal_offal"]),
                                 dict(kind="allergy", quote="鸡蛋过敏", food_ids=["egg"])])
    original, _ = invoke(p, [dict(tool=TOOL, arguments=first), "已核对餐单。"])
    saved = ExpertResult.model_validate_json(original.model_dump_json())
    ctx = BlackboardContext(latest_artifacts={ExpertId.NUTRITIONIST: saved}, memory_hints={
        "expert_thread": True, "allow_plan_window_change": True, "calendar_today": START,
        "conversation_history": [{"role": "user", "content": FIRST_REQUEST}]})
    day = (date.fromisoformat(START) + timedelta(days=index)).isoformat()
    text = f"把{day}的晚餐改成外食，实际价格还不知道。"
    edit = dict(tool="apply_scoped_meal_revision", arguments=dict(
        date=day, meal_slot="dinner", scene="external", meal_kind="external", authorization_quote=text))
    revised, client = invoke(p.model_copy(update={"raw_text": text}), [edit, reply], ctx, 2)
    plan = revised.structured_artifact
    audit = plan.planning_audit
    assert audit["delivery_verified"] and len(client.requests) == 2
    assert audit["changed_dates"] == [day] and len(audit["changed_meals"]) == 1
    receipt = audit["tool_trace"][0]["result"]
    assert receipt["changed_dates"] == [day] and "动物内脏" in receipt["must_avoid"]
    assert "不" in receipt["reply_guidance"] and len(receipt["daily_costs"]) == 1
    cost = receipt["daily_costs"][0]
    assert cost["date"] == day and cost["total_cost_rmb"] is None
    subtotal = round(sum(row.cost_rmb for row in saved.structured_artifact.daily_plans[day].meals[:2]), 2)
    remaining = round(40 - subtotal, 2)
    assert cost["known_cost_subtotal_rmb"] == subtotal and cost["remaining_budget_rmb"] == remaining
    assert f"已知餐费小计 {subtotal:g} 元" in revised.chat_message
    assert f"预算余量 {remaining:g} 元" in revised.chat_message
    assert "少内脏" not in revised.chat_message and "18.4元" not in revised.chat_message
    assert "继续避开" in revised.chat_message and "动物内脏" in revised.chat_message
    assert "供餐方核实" in revised.chat_message and reply not in revised.chat_message
    assert f"其他 {length * 3 - 1} 餐保持原样" in revised.chat_message
    assert len(revised.chat_message) < 260
    assert plan.daily_plans[day].budget_passed is None
    assert all(d == plan.daily_plans[key] for key, d in saved.structured_artifact.daily_plans.items() if key != day)


@pytest.mark.parametrize(("explanation", "keep"), [
    ("餐前先问清菜单和实际价格。", True),
    ("还剩下 998 元。", False),
])
def test_local_edit_keeps_brief_non_numeric_model_tip_when_it_cannot_override_hard_controls(explanation, keep):
    p = profile(5, daily_budget_rmb=40)
    first, _ = invoke(p, [dict(tool=TOOL, arguments=command()), "已核算。"])
    ctx = BlackboardContext(latest_artifacts={ExpertId.NUTRITIONIST: first}, memory_hints={
        "expert_thread": True, "allow_plan_window_change": True, "calendar_today": START,
        "conversation_history": [{"role": "user", "content": MARKER}]})
    text = "第一天晚餐在外面吃。"
    request = dict(tool="apply_scoped_meal_revision", arguments=dict(
        date=START, meal_slot="dinner", scene="external", meal_kind="external", authorization_quote=text))
    updated, _ = invoke(p.model_copy(update={"raw_text": text}), [request, explanation], ctx, 2)
    assert (explanation in updated.chat_message) is keep
    assert "未计价餐食仍待确认" in updated.chat_message


@pytest.mark.parametrize("omit_category", [False, True])
def test_restatement_compares_expanded_food_tags_and_keeps_prior_category(omit_category):
    first = _period_declaration()
    allergy = first["arguments"]["constraints"][3]
    allergy.update(food_ids=[], restriction_tags=["egg"])
    p = profile().model_copy(update={"raw_text": FIRST_REQUEST})
    saved, _ = invoke(p, [first, "请选周期。"])
    before = saved.structured_artifact.planning_audit
    assert before["constraint_facts"][3]["food_ids"] == ["egg"]
    ctx = BlackboardContext(latest_artifacts={ExpertId.NUTRITIONIST: saved}, memory_hints={
        "expert_thread": True, "allow_plan_window_change": True, "calendar_today": START,
        "conversation_history": [{"role": "user", "content": FIRST_REQUEST}]})
    repeat = _period_declaration(tagged=not omit_category)["arguments"]["constraints"]
    repeat[3].update(food_ids=[], restriction_tags=["egg"])
    for row, previous in zip(repeat, before["constraint_facts"]):
        row.update(source_index=0, constraint_id=previous["constraint_id"])
    result, _ = invoke(p.model_copy(update={"raw_text": PERIOD_REPLY}),
                       [_five_day_commit(constraints=repeat), "已核算。"], ctx, 2)
    menu = result.structured_artifact
    assert menu.planning_audit["delivery_verified"]
    assert menu.planning_audit["constraint_facts"] == before["constraint_facts"]
    assert menu.planning_audit["constraint_events"] == before["constraint_events"]
    assert not any(part["food_id"] == "egg" for day in menu.daily_plans.values()
                   for meal in day.meals for part in meal.components)


def test_scene_preference_affects_ranking_but_is_neither_a_hard_limit_nor_an_exemption():
    p = profile(5)
    choices = [rotation("lunch", scene) for scene in ("home", "canteen")]
    pref = dict(kind="preference", quote=MARKER, allowed_scenes=["canteen"], meal_slot="lunch")
    _, plan = calculate(p, command(["lunch"], rotation=choices, constraints=[pref]))
    assert all(day.meals[0].scene == "canteen" for day in plan.daily_plans.values())
    _, plan = calculate(p, command(["lunch"], rotation=choices[:1], constraints=[pref]))
    assert all(day.meals[0].scene == "home" for day in plan.daily_plans.values())
    hard = dict(kind="scene", quote=MARKER, allowed_scenes=["home"])
    _, plan = calculate(p, command(["lunch"], rotation=choices, constraints=[pref, hard]))
    assert all(day.meals[0].scene == "home" for day in plan.daily_plans.values())


@pytest.mark.parametrize("kind,exception", [("preference", False), ("scene", True), ("scene", False)])
def test_http_last_evening_external_change_is_bounded_to_one_meal(kind, exception):
    from tests.test_expert_threads import FOOD, _offline, _post, _read, _tool

    target = "2027-03-24"
    previous_day = "2027-03-23"
    followup = f"{target} 晚餐改成外食，其他不变。"
    facts = _period_declaration()["arguments"]["constraints"]
    facts[1]["kind"] = kind
    first = command(calendar_months=3, authorization_quote=FIRST_REQUEST,
                    rotation=[rotation(slot, "canteen") for slot in n.SLOTS], constraints=facts)
    edit = dict(date=target, meal_slot="dinner", meal_kind="external", scene="external",
                authorization_quote=followup)
    if exception:
        edit["scene_exception_quote"] = followup
    protocol = [_tool(TOOL, **first), "已核算三个月。",
                _tool("apply_scoped_meal_revision", **edit), "已调整。"]
    client, _ = _offline(protocol, clock=lambda: date(2026, 12, 25))
    with client:
        thread, saved = _read(_post(client, FOOD, FIRST_REQUEST, plan_days=90))
        _, result = _read(_post(client, FOOD, followup, thread))
    old = saved.structured_artifact
    menu = NutritionArtifact.model_validate_json(result.structured_artifact.model_dump_json())
    audit = menu.planning_audit
    assert old.period_days == menu.period_days == 90 and max(menu.daily_plans) == target
    before = old.planning_audit["constraint_facts"]
    assert audit["constraint_facts"][:len(before)] == before
    if kind == "scene" and not exception:
        assert audit["turn_outcome"] == "rejected"
        assert target in result.chat_message and "晚餐目前限定在食堂" in result.chat_message
        assert "请确认日期、餐次和新的就餐方式" in result.chat_message
        assert "已调整" not in result.chat_message and menu.daily_plans == old.daily_plans
        return
    assert audit["delivery_verified"] and audit["changed_dates"] == [target]
    assert sum(a == b for key, day in menu.daily_plans.items()
               for a, b in zip(day.meals, old.daily_plans[key].meals)) == 269
    meal = menu.daily_plans[target].meals[-1]
    assert meal.meal_kind == meal.scene == "external" and meal.cost_rmb is None
    assert meal.start_time == old.daily_plans[target].meals[-1].start_time
    assert menu.daily_plans[target].budget_passed is None and audit["daily_budget_rmb"] == 40
    assert "其他 269 餐" in result.chat_message and "动物内脏" in result.chat_message
    assert "未计价餐食" in result.chat_message
    n._recalculate_days(menu)
    assert audit["delivery_verified"] and not audit["constraint_violations"]
    if exception:
        last = audit["constraint_facts"][-1]
        assert last["quote"] == followup and last["date"] == target and last["meal_slot"] == "dinner"
        assert last["kind"] == "scene_exception" and last["allowed_scenes"] == ["external"]
        for day, slot, scene in ((previous_day, "dinner", "external"), (target, "lunch", "external"),
                                 (target, "dinner", "banquet")):
            with pytest.raises(ValueError, match="scene"):
                n._check_meal_constraints(dict(date=day, meal_slot=slot, scene=scene, meal_kind="external"),
                                          audit["constraint_facts"], {"excluded": []})
        menu.daily_plans[previous_day].meals[-1].scene = "external"
        n._recalculate_days(menu)
        assert not audit["delivery_verified"] and audit["constraint_violations"][0]["date"] == previous_day
    else:
        assert audit["constraint_facts"] == before


@pytest.mark.parametrize("case", ["old_quote", "same_turn", "other_constraints", "skip", "lock", "allergy",
                                  "window", "unknown_scene", "permission"])
def test_scene_exception_never_bypasses_provenance_or_other_active_rules(case):
    p = profile(5, daily_budget_rmb=40).model_copy(update={"raw_text": FIRST_REQUEST})
    facts = _period_declaration()["arguments"]["constraints"]
    if case == "window":
        facts[1].update(meal_slot="dinner", available_start_time="18:00", available_end_time="19:30")
    if case == "lock":
        facts.append(dict(kind="lock", quote=FIRST_REQUEST, date=START, meal_slot="dinner"))
    first = command(authorization_quote=FIRST_REQUEST, rotation=[rotation(slot, "canteen") for slot in n.SLOTS],
                    constraints=facts)
    saved, _ = invoke(p, [dict(tool=TOOL, arguments=first), "已核对。"])
    old = saved.structured_artifact
    assert old.planning_audit["delivery_verified"]
    ctx = BlackboardContext(latest_artifacts={ExpertId.NUTRITIONIST: saved}, memory_hints={
        "expert_thread": True, "allow_plan_window_change": True, "calendar_today": START,
        "conversation_history": [{"role": "user", "content": FIRST_REQUEST}]})
    text = "第一天的晚餐改成外食，其他不变。"
    args = dict(date=START, meal_slot="dinner", meal_kind="external", scene="external",
                authorization_quote=text, scene_exception_quote=text)
    if case == "old_quote":
        args.update(scene_exception_quote=FIRST_REQUEST)
    elif case == "same_turn":
        text = "以食堂为主，" + text
        old.planning_audit["constraint_facts"][1]["source_index"] = 1
    elif case == "other_constraints":
        args["constraints"] = [dict(kind="budget", hard_budget_rmb=80, quote=text)]
    elif case == "skip":
        args["meal_kind"] = "skipped"
    elif case == "allergy":
        args.update(scene="home", meal_kind="catalog", components=[part("egg", 100)])
    elif case == "window":
        args.update(start_time="19:30", end_time="20:00")
    elif case == "unknown_scene":
        args.update(scene="unknown")
    elif case == "permission":
        args.update(authorization_quote=FIRST_REQUEST, source_index=0)
    snapshot = old.model_dump_json()
    current = p.model_copy(update={"raw_text": text})
    prepared = old.model_copy(deep=True)
    prepared.planning_audit["changed_meals"] = []
    with pytest.raises(ValueError):
        n.execute_tool("apply_scoped_meal_revision", args, current, prepared, [FIRST_REQUEST, text],
                       blackboard_context=ctx)
    assert old.model_dump_json() == snapshot
    assert prepared.planning_audit["constraint_facts"] == old.planning_audit["constraint_facts"]
    assert prepared.daily_plans == old.daily_plans


def test_distinct_slots_sharing_one_quote_do_not_replace_each_others_conditions():
    p = profile(5)
    facts = [dict(kind="scene", quote=MARKER, meal_slot=slot, allowed_scenes=[scene])
             for slot, scene in (("lunch", "canteen"), ("dinner", "home"))]
    facts.extend(dict(kind="lock", quote=MARKER, date=day, meal_slot="dinner")
                 for day in (START, "2027-01-04"))
    rotation_rows = [rotation(slot, scene) for slot in ("lunch", "dinner") for scene in ("home", "canteen")]
    _, menu = calculate(p, command(["lunch", "dinner"], constraints=facts, rotation=rotation_rows))
    assert len({fact["constraint_id"] for fact in menu.planning_audit["constraint_facts"]}) == 4
    assert all([meal.scene for meal in day.meals] == ["canteen", "home"] for day in menu.daily_plans.values())
    for day in (START, "2027-01-04"):
        edit = dict(date=day, meal_slot="dinner", scene="home", components=[part("corn", 230)],
                    authorization_quote=MARKER)
        with pytest.raises(ValueError, match="locked"):
            n.execute_tool("apply_scoped_meal_revision", edit, p, menu)


def test_team_published_scene_exception_replays_across_a_third_turn():
    from tests.test_team_continuity import _trace, _follow, _nutrition, _command, OfflineClient
    from core.service import EngineService, InlineRunner
    client = OfflineClient()
    manager = ModelCallManager(client, max_retries=0, extract_profile=True)
    service = EngineService(model_manager=manager, runner=InlineRunner(), clock=lambda: date.fromisoformat(START))
    facts = _period_declaration()["arguments"]["constraints"]
    initial = command(calendar_months=3, authorization_quote=FIRST_REQUEST,
                      rotation=[rotation(slot, "canteen") for slot in n.SLOTS], constraints=facts)
    client.nutrition = [_command(TOOL, **initial), "已核算三个月。"]
    p = UserHealthProfile(raw_text=FIRST_REQUEST, daily_budget_rmb=40, plan_days=90, plan_start_date=START)
    first = _trace(service, service.start_chat(p))
    target = "2027-03-31"
    message = f"{target} 晚餐改成外食，其他不变。"
    edit = _command("apply_scoped_meal_revision", date=target, meal_slot="dinner", meal_kind="external",
                    scene="external", authorization_quote=message, scene_exception_quote=message)
    second = _follow((service, client), first, message, edit)
    third = _follow((service, client), second, "解释估价。")
    assert first.final_plan.meal_plan and second.final_plan.meal_plan
    assert len(first.final_plan.meal_plan.daily_plans) == 90
    assert second.final_plan.meal_plan == third.final_plan.meal_plan
    audit = _nutrition(third).structured_artifact.planning_audit
    assert audit["turn_outcome"] == "answer_only" and audit["delivery_verified"]
    assert not audit["changed_dates"] and not audit["constraint_violations"]
    by_kind = {f["kind"]: f for f in audit["constraint_facts"]}
    assert by_kind["scene"]["source_session_id"] == first.session_id
    assert by_kind["scene_exception"]["source_session_id"] == second.session_id
    assert by_kind["scene_exception"]["date"] == target
    assert by_kind["allergy"]["food_ids"] == ["egg"]
    assert by_kind["avoid"]["restriction_tags"] == ["animal_offal"]
    assert "已核对的目录食材未包含" not in _nutrition(third).chat_message
    assert "其他 269 餐保持原样" in _nutrition(second).chat_message
    assert third.final_plan.meal_plan.daily_plans[target].total_cost_rmb is None
    assert third.final_plan.meal_plan.daily_plans[target].budget_passed is None
