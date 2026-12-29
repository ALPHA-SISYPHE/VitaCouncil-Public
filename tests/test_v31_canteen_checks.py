"""就餐安排不等于已确认窗口供应。离线覆盖真实交付、续轮与错误承诺。"""
from types import SimpleNamespace

import pytest

from core.coordinator import needs_canteen_note
from core.delivery_checks import promises_canteen_service
from core.delivery_summary import canteen_checks, canteen_reminder
from core.schemas import ExpertId, Meal, UserHealthProfile
from tests.test_coordinator import Remote, _scope, _receipt, _trace, _week, FOOD, DAYS, offline


def menu_state():
    meal = Meal(start_time="11:15", end_time="11:40", meal_kcal=300, cost_rmb=7,
                meal_kind="catalog", scene="canteen", meal_slot="lunch", foods=["饭"])
    menu = SimpleNamespace(daily_plans={DAYS[0]: SimpleNamespace(meals=[meal])},
                           planning_audit={"constraint_facts": []})
    row = SimpleNamespace(artifact_id="current", expert_id=ExpertId.NUTRITIONIST, structured_artifact=menu)
    profile = UserHealthProfile(raw_text="定好就餐时间", fixed_schedule=[
        dict(date=DAYS[0], day_of_week="Wed", start_time="11:50", end_time="12:30",
             is_fixed=True, label="不应输出的日程名称")])
    state = SimpleNamespace(eval_mode=False, entry_profile={"coordinator": True},
                            profile=profile, exercise_reassessment_required=False,
                            artifacts=[row], published_menu_id=row.artifact_id, follow_up=None)
    return state, row, menu, meal


def test_window_is_local_and_no_private_details_or_change_authority():
    state, row, menu, meal = menu_state()
    fields = meal.model_dump()
    checks = canteen_checks(state, menu, row)
    assert checks == [dict(date=DAYS[0], meal_slot="lunch", start_time="11:15", end_time="11:40")]
    note = canteen_reminder(checks)
    assert "午餐 11:15" in note and "食堂" in note and "日程名称" not in note
    assert meal.model_dump() == fields
    fact = {"kind": "scene", "allowed_scenes": ["canteen"], "date": DAYS[1],
            "meal_slot": "lunch", "available_start_time": "11:00", "available_end_time": "13:00"}
    menu.planning_audit["constraint_facts"].append(fact)
    assert canteen_checks(state, menu, row) == checks
    fact.update(date=DAYS[0], meal_slot="breakfast")
    assert canteen_checks(state, menu, row) == checks
    fact.update(meal_slot="lunch")
    assert not canteen_checks(state, menu, row)
    del fact["date"], fact["meal_slot"]
    assert not canteen_checks(state, menu, row)
    del fact["available_start_time"]
    assert canteen_checks(state, menu, row) == checks


@pytest.mark.parametrize("key,value", [("meal_kind", "skipped"), ("meal_kind", "external"),
                                       ("scene", "home"), ("scene", "takeaway"), ("recorded", True),
                                       ("pending_time", "需协调"), ("meal_slot", "unknown")])
def test_no_window_prompt_for_unaffected_or_unpublished_items(key, value):
    state, row, menu, meal = menu_state()
    setattr(meal, key, value)
    assert not canteen_checks(state, menu, row)


def test_checks_are_for_delivery_only_and_persist_silently_without_a_new_change():
    state, row, menu, meal = menu_state()
    state.eval_mode = True
    assert not canteen_checks(state, menu, row)
    state.eval_mode = False
    state.published_menu_id = "other"
    assert not canteen_checks(state, menu, row)
    state.published_menu_id = row.artifact_id
    state.profile.fixed_schedule.clear()
    assert not canteen_checks(state, menu, row)
    previous = dict(date=DAYS[0], meal_slot="lunch", start_time="12:00", end_time="12:25")
    state.follow_up = SimpleNamespace(archived_window=None, published={"meals": {DAYS[0]: [{}]}},
                                      meal_basis={"meals": [previous]})
    checks = canteen_checks(state, menu, row)
    assert len(checks) == 1
    plan = SimpleNamespace(canteen_checks=checks)
    assert needs_canteen_note(state, plan)
    state.entry_profile["reference_read_only"] = True
    assert not needs_canteen_note(state, plan)
    state.entry_profile.pop("reference_read_only")
    previous.update(start_time=meal.start_time, end_time=meal.end_time)
    state.follow_up.published.update(canteen_checks=checks)
    assert canteen_checks(state, menu, row) == checks
    assert not needs_canteen_note(state, plan)
    menu.daily_plans[DAYS[0]].payment_groups = [{"meal_slots": ["lunch"]}]
    assert not canteen_checks(state, menu, row)


@pytest.mark.parametrize("claim", ["食堂那时一定开餐。", "我们已经核实食堂开放了。", "保证能打到饭。"])
def test_no_unverified_service_promise(claim):
    assert promises_canteen_service(claim)
    assert not promises_canteen_service("如果食堂已经开餐，可以按计划吃。先确认能不能打到饭。")
    assert not promises_canteen_service("不能保证一定能吃上饭。")


@pytest.mark.parametrize("bad", [None, "食堂肯定开餐。", TimeoutError()])
def test_final_writer_and_fallback_both_keep_an_actionable_note(bad):
    client = Remote()
    text = "请给我排七天的三餐，都在食堂吃。"
    client.facts = [_scope(text, FOOD)]
    command = _week(text)
    for item in command["arguments"]["meals"]:
        item["scene"] = "canteen"
    client.roles[FOOD] = [command, "七天餐单做好了。"]
    client.replies = [_receipt("可以先看第一天的三餐，再按实际供应情况选菜。", meals=21)]
    if bad:
        client.replies.insert(0, bad if isinstance(bad, Exception) else _receipt(bad, meals=21))
    service = client.service()
    profile = UserHealthProfile(raw_text=text, fixed_schedule=[
        dict(date=DAYS[0], day_of_week="Wed", start_time="13:10", end_time="14:10",
             is_fixed=True, label="不应输出的日程名称")])
    trace = _trace(service, service.start_chat(profile))
    plan = trace.final_plan
    assert plan.meal_plan and len(plan.canteen_checks) == 1
    assert plan.canteen_checks[0]["meal_slot"] == "lunch"
    assert plan.reply_source == ("checked_summary" if isinstance(bad, Exception) else "team_model")
    assert "问过食堂" in plan.summary_markdown and "肯定开餐" not in plan.summary_markdown
    assert "日程名称" not in plan.summary_markdown and plan.summary_markdown.count("问过食堂") == 1
    assert client.order.count("writer") == (2 if isinstance(bad, str) else 1)
    assert next(event.payload for event in trace.events if event.type == "plan_updated") == plan
