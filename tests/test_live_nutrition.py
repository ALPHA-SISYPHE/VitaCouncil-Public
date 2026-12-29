"""Offline tool-boundary and state-transition tests; no model requests."""
import pytest

import agents.live_nutrition as nutrition
from agents.medical_common import user_sources
from core.artifacts import ArtifactSlot, artifact_scope
from core.schemas import BlackboardContext, ExpertId, UserHealthProfile


def profile(text="安排这一周", budget=50):
    return UserHealthProfile(raw_text=text, plan_start_date="2026-12-21", daily_budget_rmb=float(budget))


def meal(day="2026-12-21", slot="breakfast", food="rice", grams=100):
    return {"date": day, "meal_slot": slot, "scene": "home", "components": [{"food_id": food, "grams": grams}]}


def week(plan, grams=100):
    return [meal(day, slot, grams=grams) for day in plan.daily_plans for slot in nutrition.SLOTS]


def test_initial_empty_plan_hides_revision_but_existing_facade_keeps_it(monkeypatch):
    from core.schemas import LatestArtifact
    captured = []

    def capture(*args, **kwargs):
        captured.append({item["name"] for item in kwargs["tools"]})
        return "离线已核对。", [], []

    monkeypatch.setattr(nutrition, "run_model_tool_loop", capture)
    p = profile()
    with artifact_scope(ArtifactSlot(ExpertId.NUTRITIONIST, "empty-plan", 1, None)):
        nutrition.Nutritionist().run(p, BlackboardContext())
    assert "calculate_meal_or_plan" in captured[-1]
    assert "apply_scoped_meal_revision" not in captured[-1]

    _, plan = call(p, nutrition._empty_artifact(p), week(nutrition._empty_artifact(p)), "full_week")
    context = BlackboardContext(memory_hints={"allow_plan_window_change": True},
        latest_artifacts={"nutritionist": LatestArtifact(expert_id="nutritionist",
            artifact_id="existing-plan", artifact_version=1, structured_artifact=plan)})
    with artifact_scope(ArtifactSlot(ExpertId.NUTRITIONIST, "next-plan", 2, "existing-plan")):
        nutrition.Nutritionist().run(p, context)
    assert "apply_scoped_meal_revision" in captured[-1]
    assert "apply_scoped_meal_revision" in {item["name"] for item in nutrition.tool_definitions()}


def test_calculation_schema_does_not_depend_on_registered_revision(monkeypatch):
    original = nutrition.tool_definitions
    monkeypatch.setattr(nutrition, "tool_definitions",
                        lambda context=None: original(context, include_revision=False))
    p = profile()
    result, plan = call(p, nutrition._empty_artifact(p), week(nutrition._empty_artifact(p)), "full_week")
    assert result["verified"] and sum(len(day.meals) for day in plan.daily_plans.values()) == 21


def call(p, plan, meals, scope="single_meal", constraints=None, sources=None, quote=None):
    args = {"scope": scope, "meals": meals, "authorization_quote": quote or p.raw_text}
    if constraints is not None:
        args["constraints"] = constraints
    return nutrition.execute_tool("calculate_meal_or_plan", args, p, plan, source_texts=sources)


def test_history_grounding_includes_only_user_sources():
    p = profile("把米饭改成燕麦")
    sources = user_sources(p, [{"role": "user", "content": "不要牛肉"},
                               {"role": "assistant", "content": "预算只有一元"}])
    assert sources == ["不要牛肉", p.raw_text]
    fact = {"constraint_id": "no_beef", "kind": "avoid", "food_ids": ["beef"], "quote": "不要牛肉", "source_index": 0}
    _, plan = call(p, nutrition._empty_artifact(p), [meal()], constraints=[fact], sources=sources)
    assert plan.planning_audit["constraint_facts"][0]["quote"] == "不要牛肉"
    assert "source_text" not in plan.planning_audit["constraint_facts"][0]
    fact["quote"] = "预算只有一元"
    with pytest.raises(ValueError, match="source|Quote"):
        call(p, plan, [meal()], constraints=[fact], sources=sources)
    assert "semantic authorization not independently verified" in plan.planning_audit["scope_basis"]


def test_full_week_accepts_banquet_unknown_and_skipped_meal_honestly():
    p = profile()
    original = nutrition._empty_artifact(p)
    meals = week(original)
    meals[8] = {"date": "2026-12-23", "meal_slot": "dinner", "scene": "banquet", "meal_kind": "external", "label": "聚餐，菜品未定"}
    meals[10] = {"date": "2026-12-24", "meal_slot": "lunch", "scene": "home", "meal_kind": "skipped", "label": "当天不安排午餐"}
    outcome, plan = call(p, original, meals, "full_week")
    banquet = plan.daily_plans["2026-12-23"]
    assert len(banquet.meals) == 3 and banquet.total_cost_rmb is None
    assert banquet.total_intake_kcal is None and banquet.macros_g is None and banquet.budget_passed is None
    assert banquet.known_cost_subtotal_rmb == 1.06
    skipped = plan.daily_plans["2026-12-24"].meals[1]
    # 留空餐位不能证明零摄入或零费用；原来的 0 断言会掩盖未知值。
    assert skipped.meal_kind == "skipped" and skipped.meal_kcal is None and skipped.cost_rmb is None
    assert outcome["status"] == "calculated" and not outcome["complete"] and not outcome["verified"]
    assert original.daily_plans["2026-12-23"].meals == []


def test_external_estimated_price_is_counted_without_claiming_known_nutrition():
    p = profile()
    external = {"date": "2026-12-21", "meal_slot": "dinner", "scene": "banquet", "meal_kind": "external",
                "label": "聚餐", "estimated_cost_rmb": 18, "estimate_basis": "用户给定餐费", "cost_source": {"quote": "餐费18"}}
    sources = ["餐费18", p.raw_text]
    outcome, plan = call(p, nutrition._empty_artifact(p), [meal(), meal(slot="lunch"), external], "single_day", sources=sources)
    day = plan.daily_plans["2026-12-21"]
    assert day.total_cost_rmb == 19.06 and day.budget_passed is True
    assert day.total_intake_kcal is None and day.meals[2].nutrition["price_type"] == "user_reported"
    assert not outcome["verified"]
    external.pop("estimate_basis")
    with pytest.raises(ValueError, match="estimate_basis"):
        call(p, plan, [external], sources=sources)


def test_newest_budget_wins_even_when_old_fact_emitted_last_and_draft_is_kept():
    p = profile(budget=50)
    old = {"constraint_id": "old_budget", "kind": "budget", "food_ids": [], "hard_budget_rmb": 50, "quote": "每天50", "source_index": 0}
    latest = {"constraint_id": "new_budget", "kind": "budget", "food_ids": [], "hard_budget_rmb": 1, "quote": "改成每天1", "source_index": 1}
    sources = ["每天50", "改成每天1", p.raw_text]
    outcome, draft = call(p, nutrition._empty_artifact(p), week(nutrition._empty_artifact(p)), "full_week", [latest, old], sources)
    assert outcome["status"] == "needs_revision" and outcome["draft_retained"]
    assert outcome["daily_budget_rmb"] == draft.planning_audit["daily_budget_rmb"] == 1
    assert not outcome["complete"] and not outcome["verified"] and outcome["budget_passed"] is False
    assert all(row["overage_rmb"] == .59 and row["budget_passed"] is False for row in outcome["daily_costs"])
    assert all(len(day.meals) == 3 for day in draft.daily_plans.values())
    # The draft can be fixed incrementally without resubmitting facts or the week.
    reduced = meal(grams=1)
    result, revised = nutrition.execute_tool("apply_scoped_meal_revision", {**reduced, "authorization_quote": p.raw_text}, p, draft, sources)
    assert revised.planning_audit["daily_budget_rmb"] == 1
    assert revised.daily_plans["2026-12-21"].budget_passed is False
    result, revised = nutrition.execute_tool("apply_scoped_meal_revision", {**meal(slot="lunch", grams=1), "authorization_quote": p.raw_text}, p, revised, sources)
    assert revised.daily_plans["2026-12-21"].budget_passed is True
    assert result["status"] == "needs_revision"  # other days still need changes


def test_constraints_persist_and_explicit_newer_retraction_is_scoped():
    p = profile("安排早餐")
    sources = ["不吃牛肉，也不喝牛奶", "现在牛奶可以", p.raw_text]
    facts = [{"constraint_id": key, "kind": "avoid", "food_ids": [food], "quote": sources[0], "source_index": 0}
             for key, food in (("beef_rule", "beef"), ("milk_rule", "milk"))]
    _, plan = call(p, nutrition._empty_artifact(p), [meal()], constraints=facts, sources=sources)
    frozen = plan.model_dump_json()
    with pytest.raises(ValueError, match="milk"):
        call(p, plan, [meal(food="milk")], sources=sources)
    assert plan.model_dump_json() == frozen
    retract = {"constraint_id": "milk_rule", "action": "retract", "quote": sources[1], "source_index": 1}
    _, changed = call(p, plan, [meal(food="milk")], constraints=[retract], sources=sources)
    assert [fact["constraint_id"] for fact in changed.planning_audit["constraint_facts"]] == ["beef_rule"]
    with pytest.raises(ValueError, match="beef"):
        call(p, changed, [meal(food="beef")], sources=sources)


def test_budget_correction_on_later_turn_overrides_stale_profile_and_fact():
    original = profile("每天50元安排一周", budget=50)
    old = {"constraint_id": "daily_budget", "kind": "budget", "hard_budget_rmb": 50, "quote": original.raw_text}
    _, plan = call(original, nutrition._empty_artifact(original), week(nutrition._empty_artifact(original)), "full_week", [old])
    revised = profile("现在预算改为每天1元", budget=50)
    new = {"constraint_id": "daily_budget", "kind": "budget", "hard_budget_rmb": 1, "quote": revised.raw_text}
    outcome, draft = call(revised, plan, [meal()], constraints=[new, old], sources=[original.raw_text, revised.raw_text])
    assert draft.planning_audit["daily_budget_rmb"] == 1
    assert outcome["status"] == "needs_revision" and not outcome["complete"]
    assert all(day.budget_passed is False for day in draft.daily_plans.values())
    assert plan.planning_audit["daily_budget_rmb"] == 50


def test_budget_retraction_does_not_restore_stale_profile_cap():
    p = profile("每天预算10元", budget=10)
    fact = {"constraint_id": "budget", "kind": "budget", "hard_budget_rmb": 10, "quote": p.raw_text}
    _, plan = call(p, nutrition._empty_artifact(p), [meal()], constraints=[fact])
    update = profile("取消这个预算限制", budget=10)
    retract = {"constraint_id": "budget", "action": "retract", "quote": update.raw_text}
    _, plan = call(update, plan, [meal()], constraints=[retract], sources=[p.raw_text, update.raw_text])
    assert plan.planning_audit["daily_budget_rmb"] is None
    _, later = call(update, plan, [meal()], sources=[p.raw_text, update.raw_text])
    assert later.planning_audit["daily_budget_rmb"] is None


@pytest.mark.parametrize("scope", [None, "unknown", "", []])
def test_unknown_scope_never_writes(scope):
    p = profile()
    plan = nutrition._empty_artifact(p)
    before = plan.model_dump_json()
    with pytest.raises(ValueError, match="scope"):
        call(p, plan, [meal()], scope)
    assert plan.model_dump_json() == before


def test_missing_scope_and_unknown_revision_date_rejected():
    p = profile()
    plan = nutrition._empty_artifact(p)
    with pytest.raises(ValueError, match="required"):
        nutrition.execute_tool("calculate_meal_or_plan", {"meals": [meal()], "authorization_quote": p.raw_text}, p, plan)
    with pytest.raises(ValueError, match="date"):
        nutrition.execute_tool("apply_scoped_meal_revision", {**meal(day="2027-01-01"), "authorization_quote": p.raw_text}, p, plan)


def test_batch_is_atomic_and_scoped_revision_reports_true_delta():
    p = profile()
    _, plan = call(p, nutrition._empty_artifact(p), week(nutrition._empty_artifact(p)), "full_week")
    original = plan.model_dump_json()
    bad = [meal(grams=200), meal(slot="lunch", food="not_a_food")]
    with pytest.raises(ValueError, match="food_id"):
        call(p, plan, bad, "single_day")
    assert plan.model_dump_json() == original
    args = {**meal(grams=150), "authorization_quote": p.raw_text}
    outcome, changed = nutrition.execute_tool("apply_scoped_meal_revision", args, p, plan)
    assert [(row["date"], row["meal_slot"]) for row in outcome["changed_meals"]] == [("2026-12-21", "breakfast")]
    assert outcome["changed_dates"] == ["2026-12-21"]
    assert all(day == changed.daily_plans[key] for key, day in plan.daily_plans.items() if key != "2026-12-21")
    assert plan.daily_plans["2026-12-21"].meals[1:] == changed.daily_plans["2026-12-21"].meals[1:]
    repeated, _ = nutrition.execute_tool("apply_scoped_meal_revision", args, p, changed)
    assert repeated["changed_meals"] == repeated["changed_dates"] == []


@pytest.mark.parametrize("grams", [True, float("nan"), float("inf"), -1, 0, 3001])
def test_nonfinite_or_invalid_numeric_inputs_rejected(grams):
    p = profile()
    with pytest.raises(ValueError):
        call(p, nutrition._empty_artifact(p), [meal(grams=grams)])


def test_eer_tool_exact_range_missing_and_verified_source_gate(monkeypatch):
    p = UserHealthProfile(raw_text="估算需要多少能量；除了将来另排的训练，我日常久坐、很少走动，活动类别按不含训练的日常生活考虑。", age=29, sex="male", height_cm=176.0, weight_kg=72.0, plan_start_date="2026-12-21")
    plan = nutrition._empty_artifact(p)
    expected = round(753.07 - 10.83 * 29 + 6.50 * 176 + 14.10 * 72, 2)
    result, changed = nutrition.execute_tool("estimate_energy_needs", {"activity_level": "inactive", "special_population": False,
        "activity_basis": "non_training_daily_activity", "basis_quote": "除了将来另排的训练，我日常久坐、很少走动"}, p, plan)
    assert result["eer_kcal_per_day"] == expected and result["source_verified"]
    assert not result["includes_new_planned_exercise"] and not result["weight_loss_deficit_applied"]
    assert all(day.baseline_tdee_kcal == expected and day.daily_target_kcal is None for day in changed.daily_plans.values())
    result, changed = nutrition.execute_tool("estimate_energy_needs", {"activity_levels": ["inactive", "low_active"], "special_population": False}, p, plan)
    assert result["eer_kcal_per_day"] is None and result["conditional_range_kcal_per_day"][0] == expected
    assert all(day.baseline_tdee_kcal is None for day in changed.daily_plans.values())
    incomplete = profile()
    result, _ = nutrition.execute_tool("estimate_energy_needs", {"special_population": False}, incomplete, nutrition._empty_artifact(incomplete))
    assert result["status"] == "unavailable"
    assert call(incomplete, nutrition._empty_artifact(incomplete), [meal()])[0]["status"] == "calculated"
    import tools.nutrition_tools as data_tools
    monkeypatch.setattr(data_tools, "load_sources", lambda: {"HEALTH_CANADA_EER_2023": {"verification_status": "pending", "usable_for_estimation": False}})
    result, _ = nutrition.execute_tool("estimate_energy_needs", {"activity_level": "inactive", "special_population": False}, p, plan)
    assert result["status"] == "unavailable" and result["eer_kcal_per_day"] is None


@pytest.mark.parametrize("level", ["inactive", "low_active", "active", "very_active"])
def test_eer_unknown_activity_basis_never_becomes_an_additive_baseline(level):
    p = UserHealthProfile(raw_text="我想估算能量，但还没说明平时活动是否算上运动", age=29,
                          sex="male", height_cm=176.0, weight_kg=72.0, plan_start_date="2026-12-21")
    result, plan = nutrition.execute_tool("estimate_energy_needs", {"activity_level": level, "special_population": False}, p, nutrition._empty_artifact(p))
    assert result["eer_kcal_per_day"] is not None
    assert result["activity_includes_exercise"] is None and result["includes_new_planned_exercise"] is None
    assert result["baseline_tdee_kcal"] is None and result["baseline_reason"]
    assert all(day.baseline_tdee_kcal is None for day in plan.daily_plans.values())
    # Ordinary meal delivery remains available without a baseline estimate.
    outcome, plan = call(p, plan, [meal()])
    assert outcome["status"] == "calculated" and plan.daily_plans["2026-12-21"].meals


def test_activity_including_training_keeps_eer_and_records_why_baseline_is_unknown():
    p = UserHealthProfile(raw_text="我说的活跃程度包括每周跑步训练", age=29, sex="male",
                          height_cm=176.0, weight_kg=72.0, plan_start_date="2026-12-21")
    result, changed = nutrition.execute_tool("estimate_energy_needs", {"activity_level": "active", "special_population": False,
        "activity_basis": "includes_exercise", "basis_quote": p.raw_text}, p, nutrition._empty_artifact(p))
    assert result["eer_kcal_per_day"] == round(1004.82 - 10.83 * 29 + 6.52 * 176 + 15.91 * 72, 2)
    assert result["activity_includes_exercise"] is True and result["includes_new_planned_exercise"] is None
    assert result["baseline_reason"] == "activity_level_includes_exercise_cannot_separate_baseline"
    assert all(day.baseline_tdee_kcal is None for day in changed.daily_plans.values())


def test_known_non_training_basis_requires_user_source_but_does_not_claim_semantic_verification():
    p = UserHealthProfile(raw_text="排除训练，我的日常步行和家务属于低活动水平", age=29, sex="male",
                          height_cm=176.0, weight_kg=72.0, plan_start_date="2026-12-21")
    args = {"activity_level": "low_active", "special_population": False, "activity_basis": "non_training_daily_activity"}
    for quote in (None, "assistant invented source"):
        with pytest.raises(ValueError, match="quote|Quote"):
            nutrition.execute_tool("estimate_energy_needs", {**args, "basis_quote": quote}, p, nutrition._empty_artifact(p))
    result, plan = nutrition.execute_tool("estimate_energy_needs", {**args, "basis_quote": p.raw_text}, p, nutrition._empty_artifact(p))
    assert result["baseline_tdee_kcal"] == result["eer_kcal_per_day"]
    assert result["activity_includes_exercise"] is False and result["includes_new_planned_exercise"] is False
    assert result["exercise_calories_added_separately"] is False
    assert "semantics_interpreted_by_model" in result["activity_basis_verification"]
    assert all(day.baseline_tdee_kcal == result["eer_kcal_per_day"] for day in plan.daily_plans.values())


def test_legacy_persisted_eer_cannot_restore_baseline_when_meals_or_week_change():
    p = profile("把下一周也排好")
    plan = nutrition._empty_artifact(p)
    plan.planning_audit["energy_estimate"] = {"eer_kcal_per_day": 2400.0, "includes_new_planned_exercise": False}
    for day in plan.daily_plans.values():
        day.baseline_tdee_kcal = 2400.0
    original = plan.model_dump_json()
    _, changed = call(p, plan, [meal()])
    assert changed.planning_audit["energy_estimate"]["eer_kcal_per_day"] == 2400.0
    assert changed.planning_audit["energy_estimate"]["baseline_tdee_kcal"] is None
    assert all(day.baseline_tdee_kcal is None for day in changed.daily_plans.values())
    next_profile = profile("从12月28日安排完整一周")
    next_profile.plan_start_date = "2026-12-28"
    next_meals = week(nutrition._empty_artifact(next_profile))
    _, next_plan = nutrition.execute_tool("calculate_meal_or_plan", {"scope": "full_week", "meals": next_meals,
        "authorization_quote": next_profile.raw_text}, next_profile, plan, allow_plan_window_change=True)
    assert min(next_plan.daily_plans) == "2026-12-28"
    assert all(day.baseline_tdee_kcal is None for day in next_plan.daily_plans.values())
    assert plan.model_dump_json() == original


def test_unavailable_energy_source_or_conditional_activity_never_fills_baseline():
    p = UserHealthProfile(raw_text="排除训练，日常活动可能很低也可能低活跃", age=29, sex="male",
                          height_cm=176.0, weight_kg=72.0, plan_start_date="2026-12-21")
    result, changed = nutrition.execute_tool("estimate_energy_needs", {"activity_levels": ["inactive", "low_active"],
        "special_population": False, "activity_basis": "non_training_daily_activity", "basis_quote": p.raw_text}, p, nutrition._empty_artifact(p))
    assert result["conditional_range_kcal_per_day"] and result["eer_kcal_per_day"] is None
    assert result["baseline_tdee_kcal"] is None
    assert all(day.baseline_tdee_kcal is None for day in changed.daily_plans.values())


def test_run_passes_user_history_and_keeps_overbudget_draft(monkeypatch):
    p = profile("按现在预算安排早餐", budget=1)
    context = BlackboardContext(memory_hints={"conversation_history": [{"role": "user", "content": "每天只有一元"}, {"role": "assistant", "content": "不吃米饭"}]})
    def fake_loop(profile, context, **kwargs):
        outcome = kwargs["execute"]("calculate_meal_or_plan", {"scope": "single_meal", "meals": [meal(grams=300)],
            "authorization_quote": profile.raw_text, "constraints": [{"kind": "budget", "food_ids": [], "hard_budget_rmb": 1, "quote": "每天只有一元"}]})
        assert outcome["status"] == "needs_revision"
        return "需要把这一餐再调低费用。", [], []
    monkeypatch.setattr(nutrition, "run_model_tool_loop", fake_loop)
    slot = ArtifactSlot(ExpertId.NUTRITIONIST, "nutrition_offline", 1, None)
    with artifact_scope(slot):
        result = nutrition.Nutritionist().run(p, context)
    assert result.structured_artifact.daily_plans["2026-12-21"].meals
    assert result.structured_artifact.planning_audit["budget_passed"] is False
    assert result.structured_artifact.planning_audit["tool_trace"][0]["kind"] == "tool_call"
    assert slot.approved_evidence == ()


def test_tool_schemas_are_closed_and_include_full_nested_constraints():
    definitions = nutrition.tool_definitions()
    assert len(definitions) == 6
    for tool in definitions:
        assert tool["parameters"]["additionalProperties"] is False
    for tool in definitions:
        constraints = tool["parameters"]["properties"].get("constraints")
        if constraints:
            assert constraints["items"]["additionalProperties"] is False
            # 17 阶段扩展结构化范围、场景与明确目标，仍拒绝未定义字段。
            assert {"quote", "source_index", "constraint_id", "action", "kind", "food_ids", "hard_budget_rmb", "date", "meal_slot", "allowed_scenes", "available_start_time", "available_end_time", "target_kcal"} == set(constraints["items"]["properties"])


def test_initial_catalog_and_lookup_include_usable_price_and_weight_provenance():
    from tools.nutrition_tools import load_prices
    p = profile()
    plan = nutrition._empty_artifact(p)
    context = nutrition._compact_context(plan)
    columns = context["food_columns"]
    rice = next(dict(zip(columns, row)) for row in context["food_rows"] if row[0] == "rice")
    assert rice["rmb_per_edible_100g"] == load_prices()["rice"]["rmb_per_edible_100g"]
    assert rice["state"] and rice["basis_g"] > 0
    assert context["scene_factors"]["canteen"]["ingredient_multiplier"] >= 0
    found, _ = nutrition.execute_tool("lookup_food_facts", {"query": "rice"}, p, plan)
    item = found["items"][0]
    assert item["price_per_edible_100g"] == rice["rmb_per_edible_100g"]
    assert item["price_source_id"] and item["weight_basis"] and item["preparation_note"]


def test_complete_week_dsml_passes_real_runtime_with_null_external_and_default_labels():
    import json
    from core.model_client import ModelCallManager, install_manager
    from scripts.medical_acceptance import ScriptedClient
    p = profile("安排这一周三餐，周三晚空着，周四外食")
    entries = week(nutrition._empty_artifact(p))
    entries[8] = {"date": entries[8]["date"], "meal_slot": "dinner", "scene": "external", "meal_kind": "skipped", "estimated_cost_rmb": None, "estimated_nutrition": None}
    entries[11] = {"date": entries[11]["date"], "meal_slot": "dinner", "scene": "external", "meal_kind": "external", "estimated_cost_rmb": None, "estimated_nutrition": None}
    arguments = {"scope": "full_week", "authorization_quote": p.raw_text, "source_index": 0, "meals": entries}
    dsml = '<｜DSML｜ calls><｜DSML｜ invoke name="calculate_meal_or_plan"><｜DSML｜ parameter name="arguments" string="false">' + json.dumps(arguments) + '</｜DSML｜ parameter></｜DSML｜ invoke></｜DSML｜ calls>'
    client = ScriptedClient([dsml, "Synthetic final acknowledgement."])
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(ArtifactSlot(ExpertId.NUTRITIONIST, "dsml_week", 1, None)):
        result = nutrition.Nutritionist().run(p, BlackboardContext())
    plan = result.structured_artifact
    assert sum(len(day.meals) for day in plan.daily_plans.values()) == 21
    assert plan.daily_plans[entries[8]["date"]].meals[2].foods == ["未安排餐位"]
    assert plan.daily_plans[entries[11]["date"]].meals[2].cost_rmb is None
    assert "DSML" not in result.chat_message
    assert plan.planning_audit["tool_trace"][0]["result"]["status"] != "tool_error"


def test_domain_value_error_has_parameter_path_in_runtime_tool_result():
    import json
    from core.model_client import ModelCallManager, install_manager
    from scripts.medical_acceptance import ScriptedClient
    p = profile("安排早餐")
    args = {"scope": "single_meal", "authorization_quote": p.raw_text,
            "meals": [{"date": "2026-12-21", "meal_slot": "breakfast", "scene": "home",
                       "components": [{"food_id": "not-in-catalog", "grams": 100}]}]}
    client = ScriptedClient([{"tool": "calculate_meal_or_plan", "arguments": args}, "Unable to calculate."])
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(ArtifactSlot(ExpertId.NUTRITIONIST, "domain_error", 1, None)):
        result = nutrition.Nutritionist().run(p, BlackboardContext())
    event = result.structured_artifact.planning_audit["tool_trace"][0]
    assert event["result"]["status"] == "tool_error"
    assert "arguments.meals[0]" in event["result"]["error"] and "food_id" in event["result"]["error"]


def test_stage17_no_budget_and_unknown_meals_have_honest_publishable_coverage(monkeypatch):
    p = UserHealthProfile(raw_text="安排一周，聚餐待定", plan_start_date="2026-12-21")
    def fake_loop(profile, context, **kwargs):
        entries = week(nutrition._empty_artifact(profile))
        entries[8] = {"date": "2026-12-23", "meal_slot": "dinner", "scene": "banquet", "meal_kind": "external"}
        result = kwargs["execute"]("calculate_meal_or_plan", {"scope": "full_week", "meals": entries, "authorization_quote": p.raw_text})
        assert result["verified"] is False and result["budget_passed"] is None
        return "已安排可确定的餐食。", [], []
    monkeypatch.setattr(nutrition, "run_model_tool_loop", fake_loop)
    slot = ArtifactSlot(ExpertId.NUTRITIONIST, "partial", 1, None)
    with artifact_scope(slot):
        result = nutrition.Nutritionist().run(p, BlackboardContext())
    plan = result.structured_artifact
    assert plan.planning_audit["publishable"] and plan.planning_audit["delivery_verified"]
    assert not plan.planning_audit["verified"]
    assert plan.daily_plans["2026-12-23"].total_cost_rmb is None
    assert "已知餐费小计" in result.chat_message
    assert slot.approved_evidence
    _, full = call(p, nutrition._empty_artifact(p), week(nutrition._empty_artifact(p)), "full_week")
    assert full.planning_audit["verified"] and full.planning_audit["budget_passed"] is None


def test_stage17_current_upstream_limits_checked_even_without_model_constraints(monkeypatch):
    from core.schemas import LatestArtifact, RiskArtifact
    from tools.nutrition_tools import load_foods
    from tools.risk_data import load_knowledge
    assert "animal_offal" in load_knowledge()[0]["urate_diet"]["logic"]["avoid_food_tags"]
    import tools.risk_data as risk_data
    rules, sources, version = load_knowledge()
    # 独立合成规则必须命中真实目录；生产尿酸标签没有对应食物，不能伪称覆盖。
    rules["test_dairy_avoid"] = {"logic": {"avoid_food_tags": ["dairy"]}}
    monkeypatch.setattr(risk_data, "load_knowledge", lambda: (rules, sources, version))
    restricted_food = "milk"
    p = profile()
    context = BlackboardContext(latest_artifacts={"risk_auditor": LatestArtifact(expert_id="risk_auditor", artifact_id="risk_current", artifact_version=2,
        structured_artifact=RiskArtifact(contraindicated_foods=["测试乳制品限制", "未映射意见"], contraindicated_exercises=[], risk_redlines=[], uncertainty_clinic_list=[],
            assessment_metadata={"restrictions": [{"scope": "diet", "strength": "avoid", "rule_ids": ["test_dairy_avoid"], "tags": ["dairy"], "items": ["测试乳制品限制"], "source_paths": ["labs.0.value"], "evidence_ids": ["test_verified"]}]}))})
    args = {"scope": "single_meal", "meals": [meal(food=restricted_food)], "authorization_quote": p.raw_text}
    with pytest.raises(ValueError, match="active food constraints"):
        nutrition.execute_tool("calculate_meal_or_plan", args, p, nutrition._empty_artifact(p), blackboard_context=context)
    valid = {"components": [{"food_id": restricted_food, "grams": 20}], "constraints": []}
    outcome, _ = nutrition.execute_tool("validate_nutrition_constraints", valid, p, nutrition._empty_artifact(p), blackboard_context=context)
    assert outcome["status"] == "rejected" and "未映射意见" in outcome["unresolved_constraints"]
    clear = BlackboardContext(latest_artifacts={"risk_auditor": LatestArtifact(expert_id="risk_auditor", artifact_id="risk_new", artifact_version=3,
        structured_artifact=RiskArtifact(contraindicated_foods=[], contraindicated_exercises=[], risk_redlines=[], uncertainty_clinic_list=[]))})
    outcome, _ = nutrition.execute_tool("calculate_meal_or_plan", args, p, nutrition._empty_artifact(p), blackboard_context=clear)
    assert outcome["status"] == "calculated"


def test_stage17_scene_lock_and_target_constraints_are_enforced_at_write():
    p = profile("午餐食堂，周三外卖，早餐不要改，每天目标一千大卡")
    plan = nutrition._empty_artifact(p)
    facts = [{"kind": "scene", "allowed_scenes": ["canteen"], "meal_slot": "lunch", "quote": p.raw_text},
             {"kind": "target", "target_kcal": 1000, "quote": p.raw_text}]
    with pytest.raises(ValueError, match="scene"):
        call(p, plan, [meal(slot="lunch")], constraints=facts)
    lunch = {**meal(slot="lunch"), "scene": "canteen", "start_time": "11:00", "end_time": "11:40"}
    _, plan = call(p, plan, [lunch], constraints=facts)
    assert plan.daily_plans["2026-12-21"].daily_target_kcal == 1000
    assert plan.daily_plans["2026-12-21"].meals[0].start_time == "11:00"
    _, plan = call(p, plan, [meal()], constraints=[{"kind": "lock", "date": "2026-12-21", "meal_slot": "breakfast", "quote": p.raw_text}])
    with pytest.raises(ValueError, match="locked"):
        call(p, plan, [meal(grams=150)])
    with pytest.raises(ValueError, match="unavailable"):
        call(p, plan, [{**meal(), "scene": "convenience"}])


def collaboration_plan(public=False, budget=50):
    from core.schemas import Meal, NutritionDay, NutritionArtifact, ScheduleSlot
    p = profile(budget=budget)
    p.fixed_schedule = [ScheduleSlot(day_of_week="Mon", start_time="18:45", end_time="20:00", label="meeting", is_fixed=True),
                        ScheduleSlot(day_of_week="Tue", start_time="18:45", end_time="20:00", label="meeting2", is_fixed=True)]
    _, plan = call(p, nutrition._empty_artifact(p), week(nutrition._empty_artifact(p)), "full_week")
    if public:
        plan = NutritionArtifact(daily_plans={key: NutritionDay(**{**{field: getattr(day, field) for field in NutritionDay.model_fields},
            "baseline_tdee_kcal": 2300.0,
            "meals": [Meal(**{field: getattr(item, field) for field in Meal.model_fields}) for item in day.meals]}) for key, day in plan.daily_plans.items()})
    return p, plan


def revision_context(plan, artifact_id="v1", day="2026-12-21", index=2, cid="collision1", *, status="OPEN", target="nutritionist", described_times=("18:30", "19:00")):
    from core.schemas import LatestArtifact, ConflictSignal
    return BlackboardContext(round_index=2, latest_artifacts={"nutritionist": LatestArtifact(expert_id="nutritionist", artifact_id=artifact_id, artifact_version=2 if artifact_id == "v2" else 1, structured_artifact=plan)},
        active_conflicts=[ConflictSignal(conflict_id=cid, code="SCHEDULE_COLLISION", severity="MEDIUM", raised_by="fitness_schedule", target_expert=target,
            target_artifact_id=artifact_id, description=f"【Mock 餐时定位】{day} meals[{index}] {described_times[0]}–{described_times[1]}", suggested_resolution="move", evidence_ids=[], status=status)])


def revision_args(day="2026-12-21", cid="collision1", start="18:00", end="18:30"):
    return {"conflict_ids": [cid], "date": day, "meal_index": 2, "expected_start_time": "18:30", "expected_end_time": "19:00", "new_start_time": start, "new_end_time": end, "reason": "Keep dinner before the meeting"}


def revise(p, plan, context, args=None):
    return nutrition.execute_tool("apply_scoped_meal_revision", args or revision_args(), p, plan, blackboard_context=context)


def test_stage18_public_meal_time_only_preserves_all_values_and_passes_a_review():
    from types import SimpleNamespace
    from core.conflict_review import confirms_resolution
    from core.schemas import NutritionArtifact
    p, plan = collaboration_plan(public=True)
    original = plan.model_dump(mode="json")
    context = revision_context(plan)
    result, changed = revise(p, plan, context)
    assert result["status"] == "revised"
    expected = dict(original["daily_plans"]["2026-12-21"]["meals"][2])
    expected.update(start_time="18:00", end_time="18:30")
    assert changed.daily_plans["2026-12-21"].meals[2].model_dump(mode="json") == expected
    for key in plan.daily_plans:
        if key != "2026-12-21":
            assert plan.daily_plans[key] == changed.daily_plans[key]
    for field in type(plan.daily_plans["2026-12-21"]).model_fields:
        if field != "meals":
            assert getattr(changed.daily_plans["2026-12-21"], field) == getattr(plan.daily_plans["2026-12-21"], field)
    assert plan.model_dump(mode="json") == original
    assert NutritionArtifact.model_validate_json(changed.model_dump_json()) == changed
    assert confirms_resolution(context.active_conflicts[0], SimpleNamespace(structured_artifact=plan), SimpleNamespace(structured_artifact=changed), p)


def test_stage18_tools_never_expose_or_accept_unscoped_writes():
    p, plan = collaboration_plan()
    context = revision_context(plan)
    names = {item["name"] for item in nutrition.tool_definitions(context)}
    assert names == {"lookup_food_facts", "validate_nutrition_constraints", "apply_scoped_meal_revision"}
    with pytest.raises(ValueError, match="Unknown"):
        nutrition.execute_tool("calculate_meal_or_plan", {"scope": "full_week", "meals": week(plan), "authorization_quote": p.raw_text}, p, plan, blackboard_context=context)
    with pytest.raises(ValueError, match="Unknown"):
        revise(p, plan, context, {**revision_args(), "constraints": [{"kind": "budget", "hard_budget_rmb": 999, "quote": p.raw_text}]})
    context.active_conflicts = []
    assert "apply_scoped_meal_revision" not in {item["name"] for item in nutrition.tool_definitions(context)}
    with pytest.raises(ValueError):
        revise(p, plan, context)


def test_stage18_stale_wrong_target_or_malformed_locator_cannot_write():
    p, plan = collaboration_plan()
    before = plan.model_dump_json()
    for context in (revision_context(plan, status="UNRESOLVED"), revision_context(plan, target="fitness_schedule")):
        with pytest.raises(ValueError):
            revise(p, plan, context)
    context = revision_context(plan)
    context.active_conflicts[0].target_artifact_id = "old"
    with pytest.raises(ValueError):
        revise(p, plan, context)
    context = revision_context(plan)
    context.active_conflicts[0].description = "【Mock 餐时定位】broken\n2026-12-21 18:30 dinner"
    with pytest.raises(ValueError, match="Malformed"):
        revise(p, plan, context)
    context = revision_context(plan, described_times=("18:00", "18:30"))
    with pytest.raises(ValueError, match="locator"):
        revise(p, plan, context)
    assert plan.model_dump_json() == before


def test_stage18_duplicate_same_meal_and_rebased_second_day_are_idempotent():
    p, plan = collaboration_plan()
    context = revision_context(plan)
    duplicate = context.active_conflicts[0].model_copy(update={"conflict_id": "duplicate"})
    context.active_conflicts.append(duplicate)
    result, changed = revise(p, plan, context, {**revision_args(), "conflict_ids": ["collision1", "duplicate"]})
    assert len(result["changed_meals"]) == 1
    repeated, twice = revise(p, changed, context)
    assert repeated["status"] == "unchanged" and twice == changed
    new_context = revision_context(changed, artifact_id="v2", day="2026-12-22", cid="day2")
    result, final = revise(p, changed, new_context, revision_args(day="2026-12-22", cid="day2"))
    assert result["changed_meals"][0]["observed_artifact_id"] == "v2"
    assert final.daily_plans["2026-12-21"] == changed.daily_plans["2026-12-21"]
    assert len(final.planning_audit["collaboration_revision_log"]) == 2


@pytest.mark.parametrize("start,end", [("18:40", "19:10"), ("11:50", "12:20"), ("18:00", "18:10"), ("23:50", "00:20")])
def test_stage18_rejects_fixed_meal_shortened_and_cross_midnight_windows(start, end):
    p, plan = collaboration_plan()
    before = plan.model_dump_json()
    with pytest.raises(ValueError):
        revise(p, plan, revision_context(plan), revision_args(start=start, end=end))
    assert plan.model_dump_json() == before


def test_stage18_replacement_recalculates_only_affected_day_and_rejects_unknown_or_bad_food():
    from tools.nutrition_tools import calculate_components
    p, plan = collaboration_plan()
    context = revision_context(plan)
    args = {**revision_args(), "components": [{"food_id": "oats", "grams": 120}], "scene": "home"}
    result, changed = revise(p, plan, context, args)
    expected = calculate_components(args["components"], "home")
    day = changed.daily_plans["2026-12-21"]
    assert day.total_cost_rmb == round(2 * plan.daily_plans["2026-12-21"].meals[0].cost_rmb + expected["cost_rmb"], 2)
    assert day.total_intake_kcal == round(2 * plan.daily_plans["2026-12-21"].meals[0].meal_kcal + expected["energy_kcal"], 2)
    assert changed.daily_plans["2026-12-22"] == plan.daily_plans["2026-12-22"]
    assert result["changed_meals"][0]["recalculated_day"] is True
    for bad in ({**args, "scene": "convenience", "components": [{"food_id": "rice", "grams": 100}]},
                {**args, "components": [{"food_id": "not_food", "grams": 100}]}):
        with pytest.raises(ValueError):
            revise(p, plan, context, bad)
    public_profile, public = collaboration_plan(public=True)
    with pytest.raises(ValueError, match="Missing component"):
        revise(public_profile, public, revision_context(public), args)
    # It remains safe to move that public-only meal.
    assert revise(public_profile, public, revision_context(public))[0]["status"] == "revised"


def test_stage18_allergy_budget_and_lock_remain_hard_during_replacement():
    p, plan = collaboration_plan(budget=2)
    plan.planning_audit["constraint_facts"] = [{"constraint_id": "allergy", "kind": "allergy", "food_ids": ["milk"], "hard_budget_rmb": None, "quote": p.raw_text, "source_text": p.raw_text, "source_index": 0}]
    args = {**revision_args(), "components": [{"food_id": "milk", "grams": 100}], "scene": "home"}
    with pytest.raises(ValueError, match="food constraints"):
        revise(p, plan, revision_context(plan), args)
    args["components"] = [{"food_id": "beef", "grams": 1000}]
    with pytest.raises(ValueError, match="budget"):
        revise(p, plan, revision_context(plan), args)
    plan.planning_audit["constraint_facts"].append({"constraint_id": "lock", "kind": "lock", "food_ids": [], "hard_budget_rmb": None, "date": "2026-12-21", "meal_slot": "dinner", "quote": p.raw_text, "source_text": p.raw_text, "source_index": 0})
    # A targeted schedule collision may move its own dinner even when the user
    # previously marked that slot as locked; the review still checks the change.
    assert revise(p, plan, revision_context(plan))[0]["status"] == "revised"


def test_stage18_run_keeps_success_after_error_and_reports_actual_diffs(monkeypatch):
    p, plan = collaboration_plan(public=True)
    context = revision_context(plan)
    other = revision_context(plan, day="2026-12-22", cid="day2").active_conflicts[0]
    context.active_conflicts.append(other)
    def fake_loop(profile, context, **kwargs):
        assert kwargs["execute"]("apply_scoped_meal_revision", revision_args())["status"] == "revised"
        bad = revision_args(day="2026-12-22", cid="day2", start="18:45", end="19:15")
        assert kwargs["execute"]("apply_scoped_meal_revision", bad)["status"] == "tool_error"
        return "I have solved every conflict!", [], []
    monkeypatch.setattr(nutrition, "run_model_tool_loop", fake_loop)
    with artifact_scope(ArtifactSlot(ExpertId.NUTRITIONIST, "after", 2, "v1")):
        result = nutrition.Nutritionist().run(p, context)
    changed = result.structured_artifact
    assert changed.daily_plans["2026-12-21"].meals[2].start_time == "18:00"
    assert changed.daily_plans["2026-12-22"] == plan.daily_plans["2026-12-22"]
    assert all(day.baseline_tdee_kcal == 2300 for day in changed.daily_plans.values())
    assert "solved every" not in result.chat_message and "1 条反馈" in result.chat_message
    assert len(changed.planning_audit["changed_meals"]) == 1


def test_stage18_free_feedback_focuses_unique_cited_date_without_hiding_other_days():
    p, plan = collaboration_plan()
    context = revision_context(plan, day="2026-12-22")
    context.active_conflicts[0].description = "2026-12-22 晚饭18:30至19:00与当天固定工作18:45至20:00有重叠"
    outcome, changed = revise(p, plan, context, revision_args(day="2026-12-22", start="17:30", end="18:00"))
    assert outcome["status"] == "revised"
    assert changed.daily_plans["2026-12-21"] == plan.daily_plans["2026-12-21"]
    context.active_conflicts[0].description = "有两个时间冲突，请选择一个"
    with pytest.raises(ValueError, match="unique"):
        revise(p, plan, context, revision_args(day="2026-12-22"))


def test_stage18_replacement_can_use_shorter_positive_interval_with_reason():
    p, plan = collaboration_plan()
    args = {**revision_args(start="18:15", end="18:30"), "components": [{"food_id": "yogurt", "grams": 180}, {"food_id": "bread", "grams": 100}],
            "scene": "convenience", "reason": "Ready-to-eat food fits the available fifteen minutes"}
    outcome, changed = revise(p, plan, revision_context(plan), args)
    assert outcome["status"] == "revised"
    assert changed.daily_plans["2026-12-21"].meals[2].start_time == "18:15"


def test_stage18_successful_natural_reason_and_alternative_survive(monkeypatch):
    p, plan = collaboration_plan()
    context = revision_context(plan)
    natural = "保留你喜欢的这份晚餐，提前吃更从容；若组会延期，也可下次再看晚餐时段。"
    def fake_loop(profile, context, **kwargs):
        assert kwargs["execute"]("apply_scoped_meal_revision", revision_args())["status"] == "revised"
        return natural, [], []
    monkeypatch.setattr(nutrition, "run_model_tool_loop", fake_loop)
    with artifact_scope(ArtifactSlot(ExpertId.NUTRITIONIST, "natural", 2, "v1")):
        result = nutrition.Nutritionist().run(p, context)
    assert natural in result.chat_message
    assert "18:00–18:30" in result.chat_message


def test_stage18_keep_original_conversation_survives_without_mutation(monkeypatch):
    p, plan = collaboration_plan()
    context = revision_context(plan)
    context.active_conflicts = []
    natural = "这次新增的安排没有要求我改餐。你原来喜欢的搭配可以继续，之后有变化再一起调整。"
    monkeypatch.setattr(nutrition, "run_model_tool_loop", lambda *args, **kwargs: (natural, [], []))
    with artifact_scope(ArtifactSlot(ExpertId.NUTRITIONIST, "keep", 2, "v1")):
        result = nutrition.Nutritionist().run(p, context)
    assert result.chat_message == natural
    assert result.structured_artifact.daily_plans == plan.daily_plans


def test_stage18_scene_service_window_cannot_be_bypassed_by_time_only_move():
    p, plan = collaboration_plan()
    plan.planning_audit["constraint_facts"] = [{"constraint_id": "service", "kind": "scene", "food_ids": [], "hard_budget_rmb": None,
        "date": "2026-12-21", "meal_slot": "dinner", "allowed_scenes": ["home"], "available_start_time": "18:30", "available_end_time": "19:30",
        "quote": p.raw_text, "source_text": p.raw_text, "source_index": 0}]
    with pytest.raises(ValueError, match="service window"):
        revise(p, plan, revision_context(plan))
    assert plan.daily_plans["2026-12-21"].meals[2].start_time == "18:30"


def test_stage17_validation_budget_and_exact_target_are_not_assumed_passed():
    p = profile(budget=1)
    outcome, _ = nutrition.execute_tool("validate_nutrition_constraints", {"components": [{"food_id": "beef", "grams": 1000}], "constraints": []}, p, nutrition._empty_artifact(p))
    assert outcome["status"] == "rejected" and outcome["known_cost_subtotal_rmb"] > 1
    p = profile()
    _, changed = call(p, nutrition._empty_artifact(p), week(nutrition._empty_artifact(p)), "full_week",
        constraints=[{"kind": "target", "target_kcal": 2000, "quote": p.raw_text}])
    assert all(row["target_passed"] is False for row in changed.planning_audit["daily_targets"])
    assert not changed.planning_audit["publishable"]


def test_stage18_conversation_facade_retains_ordinary_source_authorized_revision():
    p, plan = collaboration_plan()
    context = revision_context(plan)
    context.active_conflicts = []
    context.memory_hints = {"allow_plan_window_change": True, "conversation_history": [{"role": "user", "content": p.raw_text}]}
    assert "calculate_meal_or_plan" in {item["name"] for item in nutrition.tool_definitions(context)}
    outcome, changed = nutrition.execute_tool("apply_scoped_meal_revision", {**meal(grams=150), "authorization_quote": p.raw_text}, p, plan, blackboard_context=context)
    assert outcome["changed_meals"] and changed.daily_plans["2026-12-21"].meals[0].components[0]["grams"] == 150


def test_stage18_repaired_rejection_keeps_natural_success_reply(monkeypatch):
    p, plan = collaboration_plan()
    context = revision_context(plan)
    natural = "我核对后把晚饭提前了，菜式照旧，这样吃饭不用赶。"
    def fake_loop(profile, context, **kwargs):
        assert kwargs["execute"]("apply_scoped_meal_revision", revision_args(start="18:45", end="19:15"))["status"] == "tool_error"
        assert kwargs["execute"]("apply_scoped_meal_revision", revision_args())["status"] == "revised"
        return natural, [], []
    monkeypatch.setattr(nutrition, "run_model_tool_loop", fake_loop)
    with artifact_scope(ArtifactSlot(ExpertId.NUTRITIONIST, "repaired", 2, "v1")):
        result = nutrition.Nutritionist().run(p, context)
    assert natural in result.chat_message
    assert result.structured_artifact.daily_plans["2026-12-21"].meals[2].start_time == "18:00"


def test_stage17_unarranged_slot_does_not_claim_zero_intake_or_spending():
    p = profile()
    entries = week(nutrition._empty_artifact(p))
    entries[2] = {"date": "2026-12-21", "meal_slot": "dinner", "scene": "external", "meal_kind": "skipped"}
    _, plan = call(p, nutrition._empty_artifact(p), entries, "full_week")
    day = plan.daily_plans["2026-12-21"]
    assert day.total_intake_kcal is None and day.total_cost_rmb is None and day.budget_passed is None
    assert day.known_cost_subtotal_rmb == 1.06
    assert plan.planning_audit["delivery_verified"] and not plan.planning_audit["verified"]


def test_stage17_new_scene_restriction_rechecks_untouched_meals_before_publication():
    p = profile("此后午餐只去食堂")
    _, plan = call(p, nutrition._empty_artifact(p), week(nutrition._empty_artifact(p)), "full_week")
    outcome, candidate = call(p, plan, [meal()], constraints=[{"kind": "scene", "meal_slot": "lunch", "allowed_scenes": ["canteen"], "quote": p.raw_text}])
    assert outcome["status"] == "needs_revision"
    assert len(candidate.planning_audit["constraint_violations"]) == 7
    assert not candidate.planning_audit["publishable"]
    assert candidate.daily_plans["2026-12-22"].meals == plan.daily_plans["2026-12-22"].meals


def test_stage17_real_urate_soft_advice_does_not_require_a_public_ban_label():
    from core.schemas import LatestArtifact, RiskArtifact
    from tools.nutrition_tools import risk_food_constraints
    from agents.collaboration import project_collaboration_context
    claim = "避免动物内脏；限制酒精和含糖饮料，避免极端断食。"
    artifact = RiskArtifact(contraindicated_foods=["动物内脏"], assessment_metadata={"restrictions": [
        {"scope": "diet", "strength": "avoid", "rule_ids": ["urate_diet"], "tags": ["animal_offal"], "items": ["动物内脏"], "source_paths": ["labs.0.value"], "evidence_ids": ["diet_ev"], "claim": claim},
        {"scope": "diet", "strength": "limit", "rule_ids": ["urate_diet"], "tags": ["alcohol", "sugary_drink"], "items": ["酒精", "含糖饮料"], "source_paths": ["labs.0.value"], "evidence_ids": ["diet_ev"], "claim": claim}]})
    context = BlackboardContext(latest_artifacts={"risk_auditor": LatestArtifact(expert_id="risk_auditor", artifact_id="real_urate", artifact_version=1, structured_artifact=artifact)})
    risk = risk_food_constraints(context)
    assert risk["advisories"][0]["items"] == ["酒精", "含糖饮料"]
    assert claim in risk["advisories"][0]["claim"]
    assert risk["excluded"] == risk["limited"] == []  # 本机目录未包含这些标签，不捏造命中。
    assert set(risk["tags_without_catalog_matches"]) == {"animal_offal", "alcohol", "sugary_drink"}
    assert "risk_auditor.assessment_metadata.restrictions" in risk["dependencies"]
    p = profile()
    projection = project_collaboration_context(p, context, "nutritionist")
    restrictions = projection["latest_artifacts"]["risk_auditor"]["structured_artifact"]["assessment_metadata"]["restrictions"]
    assert claim in restrictions[-1]["claim"]
    _, plan = nutrition.execute_tool("calculate_meal_or_plan", {"scope": "single_meal", "meals": [meal()], "authorization_quote": p.raw_text}, p, nutrition._empty_artifact(p), blackboard_context=context)
    assert plan.planning_audit["upstream_risk"]["advisories"][0]["claim"] == claim
