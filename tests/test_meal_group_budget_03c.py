"""同日两餐合计限额与日预算、单餐限额、合并实付分别核对。"""
from copy import deepcopy
from datetime import date
import json

import pytest

from agents import live_nutrition as nutrition
from agents.medical_common import user_sources
from core.budget_review import delivery_budget
from core.isolation import isolation_status
from core.model_client import ChatCompletion, ModelCallManager
from core.profile_extract import budget_quote
from core.schemas import BlackboardContext, EvidenceItem, ExpertResult, UserHealthProfile
from core.service import EngineService, InlineRunner
from core.verification import _delivery_recheck, review_candidate
from tests.test_profile_extraction import proposal
from tools.meal_group_budget import proposed_pair
from tools.nutrition_tools import calculate_components


DATE = "2029-02-02"
SLOTS = ["breakfast", "dinner"]
REQUEST = "明天仅安排早餐和晚餐两顿"
CAP = "加起来不超过四十块"
RAW = REQUEST + "，早饭点外卖，晚饭自己做，" + CAP + "，不吃虾。"
PARTS = [dict(food_id="rice", grams=80), dict(food_id="tofu", grams=120), dict(food_id="tomato", grams=125)]
BASE = [dict(kind="scene", meal_slot="breakfast", allowed_scenes=["takeaway"], quote="早饭点外卖"),
        dict(kind="scene", meal_slot="dinner", allowed_scenes=["home"], quote="晚饭自己做"),
        dict(kind="avoid", quote="不吃虾", food_ids=["shrimp"])]
LIMIT = dict(kind="budget", hard_budget_rmb=40, quote=CAP)
MEALS = [dict(meal_slot=slot, date=DATE, scene=scene, components=deepcopy(PARTS))
         for slot, scene in zip(SLOTS, ["takeaway", "home"])]


def _profile(raw=RAW, **extra):
    return UserHealthProfile(raw_text=raw, plan_start_date=DATE, plan_days=1, **extra)


def _run(profile=None, scope="single_day", limit=LIMIT, meals=MEALS, **changes):
    profile = profile or _profile()
    ctx = BlackboardContext()
    args = dict(scope=scope, authorization_quote=REQUEST, meals=deepcopy(meals),
                constraints=deepcopy(BASE) + ([dict(limit)] if limit else []))
    if scope == "period":
        args.update(meal_slots=SLOTS)
    args.update(changes)
    out, menu = nutrition.execute_tool("calculate_meal_or_plan", args, profile, nutrition._empty_artifact(profile),
                                       source_texts=user_sources(profile), blackboard_context=ctx)
    proof = EvidenceItem(evidence_id="tool", source_type="TOOL_CALC", source_ref="menu.nutrition_delivery",
                         snippet="离线目录复核", created_by="nutritionist")
    model = ExpertResult(expert_id="nutritionist", artifact_id="menu", artifact_version=1,
                         chat_message="已按用户要求核算两餐。", structured_artifact=menu, evidences=[proof])
    return profile, out, model


@pytest.mark.parametrize("scope", ["period", "single_day"])
@pytest.mark.parametrize("date_key", [{}, dict(date=DATE)])
@pytest.mark.parametrize("quote", [CAP, RAW, "四十块"])
def test_two_scenes_one_total_no_daily_or_single_meal_claim(scope, date_key, quote):
    p = _profile(constraints=[CAP])
    p, out, model = _run(p, scope, limit=dict(LIMIT, quote=quote, **date_key))
    menu = model.structured_artifact
    day = menu.daily_plans[DATE]
    assert out["status"] == "calculated" and out["verified"]
    assert [m.meal_slot for m in day.meals] == SLOTS
    costs = [calculate_components(PARTS, scene)["cost_rmb"] for scene in ("takeaway", "home")]
    assert costs[0] != costs[1] and [m.cost_rmb for m in day.meals] == costs
    assert day.total_cost_rmb == round(sum(costs), 2)
    assert all(m.budget_rmb is None and m.budget_passed is None for m in day.meals)
    assert day.daily_budget_rmb is day.remaining_budget_rmb is day.budget_passed is None
    assert p.daily_budget_rmb is delivery_budget(p, menu) is out["daily_budget_rmb"] is None
    assert out["daily_costs"][0]["combined_budget"] == dict(
        date=DATE, meal_slots=SLOTS, limit_rmb=40, total_cost_rmb=day.total_cost_rmb, passed=True)
    assert out["budget_passed"] is None and out["period_summary"]["whole_days"] is False
    check = review_candidate(p, model, ("tool",), context=BlackboardContext())
    assert check.rejection is None and check.support == ("tool",) and not check.audited_budget
    assert not budget_quote(quote, 40, p.raw_text)


@pytest.mark.parametrize("words,value", [
    ("两顿合计45元以内", 45), ("一共不能超过四十八元", 48), ("共计最多48.50元", 48.50),
    ("总计三十块五以内", 30.5), ("合起来 38.20 元封顶", 38.2), ("合计三十元五角以下", 30.5),
])
@pytest.mark.parametrize("names,slots", [
    ("午饭和晚饭", ["lunch", "dinner"]), ("早餐与中餐", ["breakfast", "lunch"]),
    ("晚饭、早饭", ["breakfast", "dinner"]), ("午餐加上晚餐", ["lunch", "dinner"]),
])
def test_amount_units_and_slot_aliases(words, value, names, slots):
    p = _profile("请安排" + names + "，" + words + "。")
    assert proposed_pair(p, dict(LIMIT, quote=words, hard_budget_rmb=value)) == slots


@pytest.mark.parametrize("raw", [
    "今天安排早餐和午餐，晚餐在家，" + CAP, "明天安排早餐，" + CAP, "早餐和晚餐的交通费" + CAP,
    "同事的早餐和晚餐，" + CAP, "例如早餐和晚餐，" + CAP, "如果早餐和晚餐，" + CAP,
    "早餐和晚餐，" + CAP + "，" + CAP, "早餐和晚餐，" + CAP + "，后来改为35元。",
    "早餐和晚餐，实付" + CAP, "早餐和晚餐，" + CAP + "左右", "每天早餐和晚餐，" + CAP,
    "早餐和晚餐，" + CAP + "，取消。", "早餐和晚餐，" + CAP + "，交通费另计。",
    "早餐或晚餐，" + CAP, "早餐加上晚餐，单餐" + CAP, "从今天到明天早餐和晚餐，" + CAP,
    "2029年2月3日早餐和晚餐，" + CAP, "2月3号早餐和晚餐，" + CAP, "早餐和晚餐，" + CAP + "钱一天。",
])
def test_ambiguous_or_different_limits_are_not_permission(raw):
    assert proposed_pair(_profile(raw), LIMIT) is None


@pytest.mark.parametrize("quote,amount", [
    ("四十", 40), ("十块", 10), ("加起来", 40), (CAP, 4), (CAP, 400), (CAP, True), (CAP, 39.99),
])
def test_budget_must_come_from_a_complete_valid_source(quote, amount):
    assert proposed_pair(_profile(), dict(LIMIT, quote=quote, hard_budget_rmb=amount)) is None


@pytest.mark.parametrize("change", [dict(meal_slot="dinner"), dict(date="2029-02-01")])
def test_reject_relabelled_aggregate(change):
    with pytest.raises(ValueError, match="合计上限"):
        _run(limit=LIMIT | change)


@pytest.mark.parametrize("meals", [MEALS[:1], [dict(MEALS[0], meal_slot="lunch"), MEALS[1]],
                                  [*MEALS, dict(MEALS[1], meal_slot="lunch")]])
def test_cannot_drop_replace_or_add_slots_when_applying_the_cap(meals):
    with pytest.raises(ValueError, match="合计上限"):
        _run(meals=meals)


def test_budget_not_from_text_alone_and_form_budget_keeps_its_own_semantics():
    p, out, model = _run(limit=None)
    assert "combined_budget" not in out["daily_costs"][0] and p.daily_budget_rmb is None
    assert _delivery_recheck(p, model, None, None)
    p, out, model = _run(_profile(daily_budget_rmb=80))
    assert out["daily_budget_rmb"] == delivery_budget(p, model.structured_artifact) == 80
    assert out["daily_costs"][0]["combined_budget"]["limit_rmb"] == 40
    assert out["budget_passed"] is None and _delivery_recheck(p, model, None, None)


@pytest.mark.parametrize("amount,delta", [(1, None), (0, None), (None, -0.01), (None, 0), (None, .01)])
def test_boundary_uses_the_actual_two_prices_rounded_to_cents(amount, delta):
    total = round(sum(calculate_components(PARTS, s)["cost_rmb"] for s in ("takeaway", "home")), 2)
    limit = amount if amount is not None else round(total + delta, 2)
    quote = f"合计{limit:.2f}元以内"
    p, out, model = _run(_profile(RAW.replace(CAP, quote)), limit=dict(LIMIT, quote=quote, hard_budget_rmb=limit))
    passes = total <= limit
    assert out["daily_costs"][0]["combined_budget"]["passed"] is passes
    assert out["verified"] is passes
    assert _delivery_recheck(p, model, None, None) is passes
    assert (out["status"] == "needs_revision") is not passes


@pytest.mark.parametrize("kind", ["skipped", "external"])
def test_unpriced_meal_cannot_claim_a_verified_total(kind):
    meals = [MEALS[0], dict(date=DATE, meal_slot="dinner", meal_kind=kind, scene="external", label="尚未定价")]
    p, out, model = _run(meals=meals, constraints=[LIMIT])
    assert out["daily_costs"][0]["combined_budget"]["passed"] is None
    assert out["status"] == "needs_revision" and not out["verified"]
    assert not _delivery_recheck(p, model, None, None)


@pytest.mark.parametrize("bad", [
    "date", "limit", "quote", "slot", "day-budget", "source-index", "pretend-history", "cost", "kcal",
    "macro", "scene", "ingredients", "serving", "drop-cap", "drop-cap-and-report", "receipt", "fake-pass",
    "report-slots", "duplicate", "remove-meal", "user-change", "calendar", "tag", "unknown-restriction",
])
def test_independent_recalculation_rejects_a_mutated_candidate(bad):
    p, _, model = _run()
    menu = model.structured_artifact
    audit = menu.planning_audit
    day = menu.daily_plans[DATE]
    cap = audit["constraint_facts"][-1]
    report = audit["daily_costs"][0]["combined_budget"]
    if bad == "date":
        cap["date"] = "2029-02-03"
    elif bad == "limit":
        cap["hard_budget_rmb"] = report["limit_rmb"] = 300
    elif bad == "quote":
        cap["quote"] = "不存在的限额"
    elif bad == "slot":
        cap["meal_slots"][0] = "lunch"
    elif bad == "day-budget":
        audit["daily_budget_rmb"] = 40
    elif bad == "source-index":
        cap["source_index"] = 4
    elif bad == "pretend-history":
        cap["source_session_id"] = "not-a-real-origin"
    elif bad == "cost":
        day.meals[0].cost_rmb += 1
    elif bad == "kcal":
        day.meals[1].meal_kcal += 1
    elif bad == "macro":
        day.macros_g["protein_g"] += 1
    elif bad == "scene":
        day.meals[0].scene = "home"
    elif bad == "ingredients":
        day.meals[0].components[0]["grams"] += 10
    elif bad == "serving":
        day.meals[0].serving["order"] = "未经核验"
    elif bad == "drop-cap":
        audit["constraint_facts"].pop()
    elif bad == "drop-cap-and-report":
        audit["constraint_facts"].pop()
        audit["daily_costs"][0].pop("combined_budget")
    elif bad == "receipt":
        report["total_cost_rmb"] = 0
    elif bad == "fake-pass":
        report["passed"] = 1
    elif bad == "report-slots":
        report["meal_slots"] = ["breakfast", "lunch"]
    elif bad == "duplicate":
        audit["constraint_facts"].append(deepcopy(cap))
    elif bad == "remove-meal":
        day.meals.pop()
    elif bad == "user-change":
        p.raw_text = p.raw_text.replace(CAP, "合计35元以内")
    elif bad == "calendar":
        p.plan_start_date = "2029-02-03"
    elif bad == "tag":
        audit["constraint_facts"][-2]["food_ids"] = ["tofu"]
    elif bad == "unknown-restriction":
        audit["upstream_risk"]["unmapped"] = ["不可核实"]
    assert not _delivery_recheck(p, model, None, None)


def _restored():
    p, _, model = _run()
    basis = nutrition.published_meal_basis(
        "original", p, model, model.structured_artifact, isolation_status([], [], []))
    assert basis["daily_budget_rmb"] is None and basis["constraint_facts"][-1]["meal_slots"] == SLOTS
    assert basis["constraint_facts"][-1]["source_session_id"] == "original"
    follow_up = _profile("只问换晚餐要多少钱，不改餐单。")
    ctx = BlackboardContext(memory_hints=dict(follow_up_meal_basis=basis))
    restored = nutrition._restore_published_meals(follow_up, basis)
    restored.planning_audit["upstream_risk"] = nutrition.risk_food_constraints(ctx)
    nutrition._recalculate_days(restored)
    candidate = model.model_copy(update={"structured_artifact": restored})
    return follow_up, candidate, ctx


def test_same_pair_rechecks_against_only_its_own_previous_source():
    p, model, ctx = _restored()
    assert _delivery_recheck(p, model, None, ctx)
    assert not _delivery_recheck(p, model, None, None)
    changed = ctx.model_copy(deep=True)
    changed.memory_hints["follow_up_meal_basis"]["constraint_facts"][-1]["hard_budget_rmb"] = 41
    assert not _delivery_recheck(p, model, None, changed)
    assert _delivery_recheck(p, model, None, ctx)
    from core.session import FollowUpContext
    old = FollowUpContext("previous", (), {}, meal_basis=ctx.memory_hints["follow_up_meal_basis"])
    fresh = old.for_new_period(DATE)
    assert not any("meal_slots" in f for f in (fresh.meal_basis or {}).get("constraint_facts", []))


@pytest.mark.parametrize("portion,passes", [(100, True), (800, False)])
def test_scoped_change_keeps_the_price_of_the_untouched_meal_and_the_combined_limit(portion, passes):
    _, model, ctx = _restored()
    p = _profile("只把晚餐改成牛肉。")
    plan = model.structured_artifact
    before = plan.model_dump()
    args = dict(date=DATE, meal_slot="dinner", scene="home", authorization_quote=p.raw_text,
                components=[dict(food_id="beef", grams=portion)])
    result, candidate = nutrition.execute_tool("apply_scoped_meal_revision", args, p, plan)
    assert plan.model_dump() == before
    assert candidate.daily_plans[DATE].meals[0] == plan.daily_plans[DATE].meals[0]
    assert result["daily_costs"][0]["combined_budget"]["passed"] is passes
    assert result["daily_costs"][0]["combined_budget"]["limit_rmb"] == 40
    assert (result["status"] == "calculated") is passes and result["daily_budget_rmb"] is None
    updated = model.model_copy(update={"structured_artifact": candidate})
    assert _delivery_recheck(p, updated, None, ctx) is passes


@pytest.mark.parametrize("key,value", [
    ("date", "2029-02-03"), ("budget_passed", True), ("daily_budget_rmb", 40),
    ("total_cost_rmb", 0), ("remaining_budget_rmb", 30),
])
def test_group_receipt_cannot_misreport_the_day_or_become_a_daily_allowance(key, value):
    p, model, ctx = _restored()
    model.structured_artifact.planning_audit["daily_costs"][0][key] = value
    assert not _delivery_recheck(p, model, None, ctx)


def test_saved_pair_cannot_disappear_from_a_later_candidate_without_new_authority():
    p, model, ctx = _restored()
    audit = model.structured_artifact.planning_audit
    audit["constraint_facts"] = [row for row in audit["constraint_facts"] if "meal_slots" not in row]
    audit["daily_costs"][0].pop("combined_budget")
    assert not _delivery_recheck(p, model, None, ctx)


@pytest.mark.parametrize("portion,passes", [(100, True), (800, False)])
def test_read_only_trial_keeps_the_other_meal_and_rejects_a_combined_overrun(portion, passes):
    p, model, ctx = _restored()
    plan = model.structured_artifact
    before = plan.model_dump()
    args = dict(date=DATE, meal_slot="dinner", scene="home",
                components=[dict(food_id="beef", grams=portion)], constraints=[])
    result, returned = nutrition.execute_tool("validate_nutrition_constraints", args, p, plan, blackboard_context=ctx)
    assert returned.model_dump() == before
    assert result["hard_daily_budget_rmb"] is None
    assert (result["known_cost_subtotal_rmb"] <= LIMIT["hard_budget_rmb"]) is passes
    assert (result["status"] == "passed") is passes
    if not passes:
        assert "合计" in result["violations"][0]


def test_full_service_uses_only_the_price_of_the_requested_two_meals_and_keeps_the_avoidance():
    """使用真实入口、目录、复核与发布。传输仅提供独立合成提案。"""
    class Transport:
        model = "offline-pair-service"
        submitted = False

        def complete(self, messages, *, timeout):
            system = messages[0]["content"]
            if "本次一并完成接待" in system or system.startswith("只读用户原话"):
                focus = dict(roles=["nutritionist"], primary="nutritionist", ask_only=False,
                             coupled=False, safety="screened")
                reply = dict(facts=[
                    proposal("team_scope", focus, RAW),
                    proposal("plan_window", "tomorrow", REQUEST), proposal("plan_duration", 1, REQUEST),
                    proposal("constraints", [REQUEST, "早饭点外卖", "晚饭自己做", CAP, "不吃虾"], RAW)
                ], uncertainties=[])
            elif "对照核对表进行交付" in system:
                reply = dict(reply="明天的两餐已核算。早餐下单前请确认配料不含虾，晚饭在家做。",
                             meals=2, activities=0, pending=[])
            elif not self.submitted:
                self.submitted = True
                reply = dict(tool="calculate_meal_or_plan", arguments=dict(
                    scope="single_day", authorization_quote=REQUEST, meals=MEALS, constraints=[*BASE, LIMIT]))
            else:
                reply = "估价按这两份餐食的用料和场景计算。"
            return ChatCompletion(reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False), 11, 7)

    service = EngineService(model_manager=ModelCallManager(Transport(), extract_profile=True, max_retries=0),
                            runner=InlineRunner(), clock=lambda: date(2029, 2, 1),
                            clarification_timeout=None, coordinator=True)
    first = service.start_chat(UserHealthProfile(raw_text=RAW))
    state = service.store.get(first.session_id)
    assert state.profile.daily_budget_rmb is None and state.profile.plan_days == 1
    assert state.final_plan.meal_plan and state.final_plan.reply_source == "team_model"
    meals = state.final_plan.meal_plan.daily_plans[DATE].meals
    assert [(m.meal_slot, m.scene) for m in meals] == [("breakfast", "takeaway"), ("dinner", "home")]
    audit = state.artifacts[0].structured_artifact.planning_audit
    assert audit["constraint_facts"][-1]["source_index"] > 0
    assert audit["constraint_facts"][-2]["food_ids"] == ["shrimp"]
    assert audit["daily_costs"][0]["combined_budget"]["passed"] is True
    assert any(node.status == "ADOPTED" and node.topic == "餐单复算" for node in state.judgments)
