"""等长餐单日期更正。仅模型使用离线工具指令，原始发布、目录复算及交付复核均走正式路径。"""
from copy import deepcopy
from dataclasses import replace
from datetime import date
import socket

import pytest

from core.calendar_revision import updated_profile
from core.group_reply import ReplyTarget
from core.isolation import isolation_status
from core.menu_redating import prior_meals_by_position, redate_meals, rollback_redating, valid_redated_edit
from core.schemas import BlackboardContext, ExpertId, FinalHealthPlan
from core.session import SessionStore
from core.verification import _delivery_recheck
from tests.test_coordinator import FOOD, Remote, _fact, _receipt, _scope
from tests.test_team_continuity import START, _command, _trace
from tests.test_v2_meal_period import command, invoke, part


FIRST = "两天三餐，每天60元以内，不吃芹菜，早晚自己做，午餐点外卖。"
EDIT = "请把餐单日期更正到12月31日和1月1日，第二天午餐的牛肉换成鸡蛋，其他五顿不变。"
OLD = ("2026-12-30", "2026-12-31")
NEW = ("2026-12-31", "2027-01-01")
TARGET = (NEW[1], "lunch")
SWAP = dict(old_food="牛肉", new_food="鸡蛋")


@pytest.fixture(scope="module", autouse=True)
def _offline():
    def deny(*args, **kwargs):
        pytest.fail("餐单测试禁止网络访问")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", deny)
        patch.setattr(socket, "create_connection", deny)
        yield


def _release():
    client = Remote()
    client.facts = [_scope(FIRST, FOOD), _fact("plan_duration", 2, "两天"),
                    _fact("daily_budget_rmb", 60, "每天60元以内")]
    args = command(period_days=2, authorization_quote=FIRST, constraints=[
        dict(kind="avoid", food_ids=["celery"], quote="不吃芹菜"),
        dict(kind="scene", meal_slot="lunch", allowed_scenes=["takeaway"], quote="午餐点外卖")])
    args["rotation"][1]["scene"] = "takeaway"
    args["rotation"][1]["groups"][1] = [part("beef", 120)]
    client.roles[FOOD] = [_command("calculate_meal_or_plan", **args), "已安排两天。"]
    client.replies = [_receipt("请查看餐单。", meals=6)]
    service = client.service()
    first = client.begin(service, FIRST)
    parent = service.store.get(first.session_id)
    isolated = isolation_status(parent.conflicts, parent.evidences, parent.judgments)
    prior = service._follow_up_context(parent, isolated)
    assert prior.can_focus and prior.meal_basis["consultation_origin"]
    assert tuple(prior.published["meals"]) == OLD
    return client, service, first, prior


@pytest.fixture(scope="module")
def publication():
    _, _, first, prior = _release()
    return first.profile, prior


@pytest.fixture()
def state(publication):
    profile, prior = publication
    child = SessionStore().create(profile.model_copy(deep=True, update={"raw_text": EDIT}),
                                  mode="dynamic", use_memory=False, today=START)
    child.calendar_locked = False
    child.follow_up = deepcopy(prior)
    return child


def _change(basis, target, food, quote):
    row = deepcopy(next(m for m in basis["meals"] if (m["date"], m["meal_slot"]) == target))
    row["components"] = [part(food, 135) if c["food_id"] == "beef" else c for c in row["components"]]
    return _command("apply_scoped_meal_revision", authorization_quote=quote, **row)


def _candidate(state, moved, target=TARGET, food="egg"):
    profile = state.profile.model_copy(update={"plan_start_date": NEW[0]})
    context = BlackboardContext(memory_hints=moved.hints(ExpertId.NUTRITIONIST))
    calls = [] if target is None else [_change(moved.meal_basis, target, food, profile.raw_text)]
    result, _ = invoke(profile, [*calls, "已核对餐单。"], context)
    assert _delivery_recheck(profile, result, None, context)
    return result


def test_cross_year_overlapping_dates_compare_by_position_and_never_rewrite_release(state):
    prior, profile = deepcopy(state.follow_up), deepcopy(state.profile)
    moved = redate_meals(state, NEW[0], 2)
    assert moved.meal_basis["redated_from"] == {"start_date": OLD[0], "period_days": 2}
    assert "consultation_origin" not in moved.meal_basis
    assert moved.published == prior.published and moved.history == prior.history
    assert tuple(moved.hints(ExpertId.NUTRITIONIST)["previous_published_turn"]["meals"]) == OLD
    visible = prior_meals_by_position(moved)
    assert tuple(visible) == NEW and list(visible.values()) == list(prior.published["meals"].values())
    assert visible[NEW[0]] != prior.published["meals"][NEW[0]]
    result = _candidate(state, moved)
    assert valid_redated_edit(moved, result, TARGET, **SWAP)
    assert valid_redated_edit(moved, result, list(TARGET), **SWAP)
    assert valid_redated_edit(moved, result, TARGET)
    audit = result.structured_artifact.planning_audit
    assert audit["changed_dates"] == [TARGET[0]]
    assert audit["constraint_facts"] == prior.meal_basis["constraint_facts"]
    assert all(row["budget_passed"] for row in audit["daily_costs"])
    for day, meals in result.structured_artifact.daily_plans.items():
        for shown, meal in zip(visible[day], meals.meals):
            assert (meal.foods != shown["foods"]) == ((day, meal.meal_slot) == TARGET)
    visible[NEW[0]][0]["foods"].clear()
    moved.meal_basis["meals"][0]["components"].clear()
    assert state.profile == profile and state.follow_up == prior and moved.published == prior.published


def test_failed_intervening_turn_is_not_publication_and_recovered_warning_is_not_an_edit(state):
    # 入口中断时保留最近一次真正发布的依据。正式版存在修正过的工具告警时没有答疑指纹。
    old = state.follow_up
    old.meal_basis.pop("consultation_origin")
    state.profile.constraints = ["上午在公寓，午餐点外卖"]
    state.follow_up = replace(old, parent_session_id="failed-intake", published_session_id=old.parent_session_id,
                              screened_constraints=tuple(state.profile.constraints))
    state.entry_profile["group_reply"] = dict(kind="expert", state="published", author=FOOD,
        session_id=old.parent_session_id, artifact_id=old.meal_basis["artifact_id"],
        version=old.meal_basis["artifact_version"])
    moved = redate_meals(state, NEW[0], 2)
    result = _candidate(state, moved)
    assert valid_redated_edit(moved, result, TARGET, **SWAP)
    assert result.structured_artifact.planning_audit["based_on"]["session_id"] == old.parent_session_id
    assert state.follow_up.parent_session_id == "failed-intake"


def test_calendar_only_cannot_claim_a_meal_change(state):
    state.profile.raw_text = "日期移到12月31日和1月1日，六餐都照旧。"
    moved = redate_meals(state, NEW[0], 2)
    result = _candidate(state, moved, None)
    assert valid_redated_edit(moved, result)
    assert not valid_redated_edit(moved, result, TARGET)
    assert not valid_redated_edit(moved, result, **SWAP)
    assert not valid_redated_edit(state.follow_up, result)
    assert prior_meals_by_position(None) == {}
    assert prior_meals_by_position(state.follow_up) == state.follow_up.published["meals"]
    assert prior_meals_by_position(replace(moved, archived_window=OLD[0])) == {}


@pytest.mark.parametrize("start, days", [
    (OLD[0], 2), ("2026-12-29", 2), ("2027-02-29", 2), ("9999-12-31", 2), ("20261231", 2),
    (NEW[0], 1), (NEW[0], 3), (NEW[0], 2.0), (NEW[0], True), (None, 2),
])
def test_invalid_new_window_never_renews_a_menu(state, start, days):
    assert redate_meals(state, start, days) is None


@pytest.mark.parametrize("overrides", [
    dict(calendar_locked=True), dict(mode="static"), dict(eval_mode=True), dict(use_memory=True),
    dict(calendar_today=date(2027, 1, 1)), dict(immediate_alerts=("暂停",)), dict(pending_conditions=[object()]),
    dict(quarantined_claims=["需复核"]), dict(invalidated_artifacts={"失效"}), dict(status="completed"),
    dict(entry_profile={"requires_safety_review": True}), dict(entry_profile={"pending_fields": ["labs"]}),
    dict(entry_profile={"reference_read_only": True}), dict(entry_profile={"schedule_review_pending": True}),
])
def test_no_edit_during_unresolved_or_unsupported_turn(state, overrides):
    for key, value in overrides.items():
        setattr(state, key, value)
    assert redate_meals(state, "2027-01-04", 2) is None


@pytest.mark.parametrize("changes", [
    dict(constraints=["新条件"]), dict(daily_budget_rmb=30), dict(plan_start_date=NEW[0]),
    dict(plan_days=3), dict(user_id="someone-else"), dict(medications=["药物待核实"]),
    dict(fixed_schedule=[object()]), dict(sleep_window="23:00-07:00"), dict(raw_text="我现在胸痛，呼吸困难。"),
])
def test_changed_profile_or_alert_cannot_move(state, changes):
    state.profile_manager.profile = state.profile.model_copy(update=changes)
    assert redate_meals(state, NEW[0], 2) is None


@pytest.mark.parametrize("prior", [
    dict(can_focus=False), dict(archived_window=OLD[0]), dict(exercise_reassessment_required=True),
    dict(published_session_id="other"), dict(activity_basis={}), dict(meal_basis=None),
])
def test_no_archived_or_mixed_release(state, prior):
    state.follow_up = replace(state.follow_up, **prior)
    assert redate_meals(state, NEW[0], 2) is None


@pytest.mark.parametrize("field,value", [
    ("session_id", "s_other"), ("artifact_id", "another"), ("version", 2), ("state", "historical"),
    ("state", "held"), ("kind", "question"), ("author", "fitness_schedule"), ("meal", {"pending": True}),
])
def test_explicit_reference_must_point_to_the_same_live_release(state, field, value):
    basis = state.follow_up.meal_basis
    ref = dict(kind="expert", state="published", author=FOOD, session_id=basis["session_id"],
               artifact_id=basis["artifact_id"], version=basis["artifact_version"])
    state.entry_profile["group_reply"] = {**ref, field: value}
    assert redate_meals(state, NEW[0], 2) is None


@pytest.mark.parametrize("field,value", [
    ("risk", {"redlines": ["待核实"]}), ("activity", ["走路"]), ("activity_hold", True),
    ("actual_activity", ["跑步"]), ("meal_status", {"budget_recheck_needed": True}),
    ("canteen_checks", ["待查"]), ("question", "请确认"), ("meals", {}),
])
def test_other_release_dependencies_require_fresh_review(state, field, value):
    state.follow_up.published[field] = value
    assert redate_meals(state, NEW[0], 2) is None


@pytest.mark.parametrize("tamper", [
    "missing", "duplicate", "wrong_day", "wrong_cost", "wrong_time", "wrong_grams", "missing_component",
    "pending_time", "actual", "recorded", "locked", "external", "inventory", "payment_groups",
    "memory_bindings", "legacy_bowl_receipts", "period_choice_required", "date", "scene_rules",
    "target", "lock", "artifact_version", "bad_origin", "stale_origin", "partial", "source", "unknown",
])
def test_incomplete_dated_locked_recorded_or_corrupt_source_never_moves(state, tamper):
    basis, visible = state.follow_up.meal_basis, state.follow_up.published["meals"]
    # 无答疑指纹时也必须逐行重建，不能只依赖摘要校验。
    if tamper not in {"bad_origin", "stale_origin"}:
        basis.pop("consultation_origin")
    row = basis["meals"][0]
    if tamper == "missing":
        basis["meals"].pop()
    elif tamper == "duplicate":
        basis["meals"][1] = deepcopy(row)
    elif tamper == "wrong_day":
        row["date"] = NEW[1]
    elif tamper == "wrong_cost":
        visible[OLD[1]][2]["cost_rmb"] += 1
    elif tamper == "wrong_time":
        row["start_time"] = "06:00"
    elif tamper == "wrong_grams":
        row["components"][0]["grams"] += 1
    elif tamper == "missing_component":
        row.pop("components")
    elif tamper == "pending_time":
        visible[OLD[0]][0]["pending_time"] = True
    elif tamper in {"actual", "recorded", "locked"}:
        row[tamper] = True
    elif tamper == "external":
        row["meal_kind"] = "external"
    elif tamper in {"date", "scene_rules"}:
        basis["constraint_facts"][0][tamper] = OLD[0]
    elif tamper in {"target", "lock", "unknown"}:
        basis["constraint_facts"][0]["kind"] = tamper
    elif tamper == "artifact_version":
        basis["artifact_version"] = True
    elif tamper == "bad_origin":
        basis["consultation_origin"] = "stale"
    elif tamper == "stale_origin":
        basis["artifact_version"] += 1
    elif tamper == "partial":
        basis["meal_slots"] = ["lunch"]
    elif tamper == "source":
        basis["constraint_facts"][0].pop("source_session_id")
    else:
        basis[tamper] = ["data"]
    snapshot = deepcopy(state.follow_up)
    assert redate_meals(state, NEW[0], 2) is None
    assert state.follow_up == snapshot


def test_wrong_slot_and_wrong_replacement_fail_even_if_normal_delivery_passes(state):
    moved = redate_meals(state, NEW[0], 2)
    wrong_day = _candidate(state, moved, (NEW[0], "lunch"))
    assert not valid_redated_edit(moved, wrong_day, TARGET, **SWAP)
    wrong_food = _candidate(state, moved, food="chicken")
    assert not valid_redated_edit(moved, wrong_food, TARGET, **SWAP)
    assert valid_redated_edit(moved, wrong_food, TARGET, old_food="牛肉", new_food="鸡肉")


@pytest.mark.parametrize("attack", [
    "basis", "time", "scene", "expanded", "before", "after", "day", "old", "budget", "constraints",
    "failed", "outcome", "payments", "recorded", "locked", "removed", "added", "side_portion", "reordered",
    "new_only", "no_label", "other_source", "no_target", "repeated", "damaged_map",
])
def test_net_change_is_bound_to_source_dates_and_exact_foods(state, attack):
    moved = redate_meals(state, NEW[0], 2)
    result = _candidate(state, moved)
    menu, target, swap = result.structured_artifact, TARGET, SWAP
    audit, meal = menu.planning_audit, menu.daily_plans[TARGET[0]].meals[1]
    change = audit["changed_meals"][0]
    if attack == "basis":
        audit["based_on"]["artifact_version"] += 1
    elif attack == "time":
        meal.start_time = "11:30"
    elif attack == "scene":
        meal.scene = "home"
    elif attack == "expanded":
        menu.daily_plans[NEW[0]].meals[0].components[0]["grams"] += 20
    elif attack in {"before", "after"}:
        change[attack]["cost_rmb"] += 1
    elif attack == "day":
        audit["changed_dates"] = [NEW[0]]
    elif attack == "old":
        menu.daily_plans[OLD[0]] = menu.daily_plans.pop(NEW[1])
    elif attack == "budget":
        audit["daily_budget_rmb"] += 1
    elif attack == "constraints":
        audit["constraint_facts"].clear()
    elif attack == "failed":
        audit["delivery_verified"] = False
    elif attack == "outcome":
        audit["turn_outcome"] = "rejected"
    elif attack == "payments":
        menu.daily_plans[TARGET[0]].payment_groups = [{"amount_rmb": 0}]
    elif attack in {"recorded", "locked"}:
        setattr(meal, attack, True)
    elif attack == "removed":
        meal.components.pop(0)
    elif attack == "added":
        meal.components.append(part("oil", 5))
    elif attack == "side_portion":
        meal.components[0]["grams"] += 5
    elif attack == "reordered":
        meal.components = list(reversed(change["before"]["components"]))
        swap = {}
    elif attack == "new_only":
        swap = dict(new_food="鸡蛋")
    elif attack == "no_label":
        swap = dict(old_food="未知食材", new_food="鸡蛋")
    elif attack == "other_source":
        swap = dict(old_food="豆腐", new_food="鸡蛋")
    elif attack == "no_target":
        target, swap = None, {}
    elif attack == "repeated":
        audit["changed_meals"].append(deepcopy(change))
    elif attack == "damaged_map":
        moved.meal_basis["redated_from"]["period_days"] = 3
    if attack in {"time", "scene", "recorded", "locked", "removed", "added", "side_portion", "reordered"}:
        # 即使伪造的变更回执和被改动的候选完全相符，也须拒绝。
        change["after"] = meal.model_dump(mode="json")
    assert not valid_redated_edit(moved, result, target, **swap)


def _tentative(state):
    from core.isolation import business_fields
    # 真实续问只接收父画像的业务字段，不能继承早期轮次的原话证据。
    state.profile_manager.profile = type(state.profile).model_validate(business_fields(state.profile))
    original = deepcopy(state.follow_up), deepcopy(state.profile)
    record = dict(previous_start=OLD[0], plan_start_date=NEW[0], plan_days=2,
                  evidence_id="ev_group_shift_follow_up", quote="12月31日和1月1日",
                  source_ref="profile.raw_text", selection="reschedule")
    state.follow_up = redate_meals(state, NEW[0], 2)
    state.profile_manager.profile = updated_profile(state.profile, record)
    state.entry_profile.update(calendar=record, redated_menu=record, revised_period=record,
                               calendar_hold={"reason": "改餐未通过"}, pending_fields=["plan_window"])
    return original


@pytest.mark.parametrize("signed", [True, False])
@pytest.mark.parametrize("terminated", [True, False])
def test_rollback_restores_source_exactly_once_without_resigning(state, signed, terminated):
    if not signed:
        state.follow_up.meal_basis.pop("consultation_origin")
    prior, profile = _tentative(state)
    plan = None if terminated else FinalHealthPlan(summary_markdown="本次没有发布。")
    assert rollback_redating(state, plan)
    assert state.profile == profile and state.follow_up == prior
    assert state.published_menu_id is None and state.entry_profile["redating_rolled_back"] is True
    assert state.entry_profile["calendar_hold"]["reason"] == "改餐未通过"
    assert not ({"pending_fields", "calendar", "redated_menu", "revised_period"} & state.entry_profile.keys())
    assert not rollback_redating(state, plan)
    assert redate_meals(state, NEW[0], 2) is not None


@pytest.mark.parametrize("attack", [
    "release", "candidate_in_plan", "alerts", "pending", "interruption", "quarantine", "risk", "mixed",
    "source", "changed_menu", "wrong_date", "terminal", "stale_user",
])
def test_rollback_cannot_reopen_held_or_superseded_source(state, attack):
    _tentative(state)
    plan = FinalHealthPlan(summary_markdown="待复核")
    if attack == "release":
        state.published_menu_id = "published"
    elif attack == "candidate_in_plan":
        plan.meal_plan = _candidate(state, state.follow_up).structured_artifact
    elif attack == "alerts":
        state.immediate_alerts = ("安全提醒",)
    elif attack == "pending":
        state.entry_profile["pending_fields"].append("labs")
    elif attack == "interruption":
        state.condition_changes.append(object())
    elif attack == "quarantine":
        state.quarantined_claims.append("隔离内容")
    elif attack == "risk":
        plan.risk_redlines.append("待处理")
    elif attack == "mixed":
        state.published_activity_basis = {"activity": "活动"}
    elif attack == "source":
        state.follow_up.meal_basis["prior_consultation_origin"] = "stale"
    elif attack == "changed_menu":
        state.follow_up.meal_basis["meals"][0]["components"][0]["grams"] += 5
    elif attack == "wrong_date":
        state.entry_profile["redated_menu"]["previous_start"] = "2026-12-29"
    elif attack == "terminal":
        state.status = "completed"
    elif attack == "stale_user":
        state.profile.user_id = "another-user"
    prior, profile, entry = deepcopy(state.follow_up), deepcopy(state.profile), deepcopy(state.entry_profile)
    assert not rollback_redating(state, plan)
    assert state.follow_up == prior and state.profile == profile and state.entry_profile == entry


def test_cross_year_rejected_food_then_retry_from_original_published_card():
    client, service, first, prior = _release()
    ref = ReplyTarget(kind="expert", session_id=first.session_id,
                      artifact_id=prior.meal_basis["artifact_id"], version=prior.meal_basis["artifact_version"])
    client.facts = [_scope(EDIT, FOOD, ask_only=False, reschedule=dict(start_quote="12月31日和1月1日",
                      meal=dict(day=2, slot="lunch", old="牛肉", new="鸡蛋")))]

    def revise(parent, food):
        op = _change(prior.meal_basis, (OLD[1], "lunch"), food, EDIT)
        op["arguments"]["date"] = TARGET[0]
        client.roles[FOOD] = [op, "调整完成。"]
        client.replies = [_receipt("改了第二天午餐。", meals=6)]
        return _trace(service, service.follow_up_chat(parent.session_id, EDIT, reply_to=ref))

    held = revise(first, "chicken")
    state = service.store.get(held.session_id)
    assert held.final_plan.meal_plan is None and state.published_menu_id is None
    assert held.profile.plan_start_date == OLD[0] and state.follow_up == prior
    assert state.entry_profile["redating_rolled_back"] and state.entry_profile["calendar_hold"]
    accepted = revise(held, "egg")
    assert accepted.parent_session_id == held.session_id
    assert tuple(accepted.final_plan.meal_plan.daily_plans) == NEW
    source = next(row for row in accepted.artifacts if row.expert_id == FOOD)
    audit = source.structured_artifact.planning_audit
    assert audit["based_on"]["session_id"] == first.session_id
    assert audit["based_on"]["artifact_id"] == ref.artifact_id and audit["changed_dates"] == [NEW[1]]
    assert service.get_trace(first.session_id) == first and service.get_trace(held.session_id) == held
