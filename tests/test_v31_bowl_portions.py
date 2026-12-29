"""碗量投影、旧餐复算与跨轮改单的离线测试。只替换模型回包和造旧样本时的份量版本。"""
from copy import deepcopy
from unittest.mock import patch

import pytest

from agents import live_nutrition as nutrition
from api.meal_prep import prepare_meals
from core.isolation import isolation_status
from core.verification import _delivery_recheck
from tests.test_team_continuity import DAYS, EDIT, _changed, _command, _edit, _follow, _initial, team
from tests.test_v2_meal_period import START, TOOL, invoke, part
from tests.test_v3_nutrition import PHO, PORTIONS, _audit, _meal, _profile, _single, offline
from tools import nutrition_delivery as delivery
from tools.meal_serving import build_serving
from tools.nutrition_tools import calculate_components


def _old_build(*args, **kwargs):
    return build_serving(*args, **dict(kwargs, legacy_bowls=True))


@pytest.mark.parametrize("grams,phrase", [
    (5, "少量"), (30, "约四分之一小碗"), (37.5, "四分之一小碗"), (55, "约三分之一小碗"),
    (60, "不到半小碗"), (75, "半小碗"), (90, "半小碗多一点"), (94, "约三分之二小碗"),
    (100, "三分之二小碗"), (110, "约四分之三小碗"), (125, "不到一小碗"), (150, "一小碗"),
    (160, "一小碗多一点"), (180, "约一又四分之一小碗"), (200, "一又三分之一小碗"),
    (210, "不到一小碗半"), (225, "一小碗半"), (240, "一小碗半多一点"), (250, "一又三分之二小碗"),
    (260, "约一又四分之三小碗"), (270, "约一又四分之三小碗"), (280, "不到两小碗"),
    (300, "两小碗"), (337.5, "二又四分之一小碗"),
])
def test_rice_fractions_do_not_leak_into_dish_name(grams, phrase):
    parts = [part("cooked_rice", grams)]
    serving = build_serving(parts, "home", calculate_components(parts, "home"), {})
    weight = "" if grams % 75 == 0 else f"（熟饭 {grams} 克）"
    assert serving["order"] == f"米饭{phrase}{weight}"
    assert serving["title"] == "米饭"
    assert serving["ingredients"][0]["grams"] == grams


@pytest.mark.parametrize("food,grams,basis", [
    ("rice", 80, "生米"), ("brown_rice", 90, "生米"), ("cooked_brown_rice", 260, "熟饭"),
    ("quinoa", 250, "熟藜麦"), ("oats", 60, "燕麦片干重"), ("chicken_broth", 250, "汤底"),
    ("wheat_noodles", 80, "面条干重"), ("dry_rice_noodles", 100, "干粉"),
    ("rice_noodles", 270, "熟粉"), ("vermicelli", 80, "粉丝干重"),
])
def test_same_weight_basis_as_ingredients(food, grams, basis):
    parts = [part(food, grams)]
    totals = calculate_components(parts, "home")
    current = build_serving(parts, "home", totals, {})
    before = _old_build(parts, "home", totals, {})
    assert f"（{basis} {grams} 克）" in current["order"]
    assert current["title"] and "碗" not in current["title"] and "克" not in current["title"]
    for field in ("sources", "assumptions", "ingredients", "minutes", "method"):
        assert current[field] == before[field]


@pytest.mark.parametrize("grams,size", [(130, "，粉面少放"), (260, ""), (350, "，粉面加量")])
def test_takeaway_noodles_separate_dish_count_and_ingredient_weight(grams, size):
    parts = [part("rice_noodles", grams), *PHO[1:]]
    for recorded in (False, True):
        totals = calculate_components(parts, "takeaway", recorded=recorded)
        row = build_serving(parts, "takeaway", totals, {}, recorded=recorded)
        if recorded:
            assert row["order"].startswith(f"牛肉汤粉（熟粉约 {grams} 克）")
            assert row == _old_build(parts, "takeaway", totals, {}, recorded=True)
        else:
            assert row["order"].startswith(f"牛肉汤粉一碗{size}（熟粉 {grams} 克）")
            assert "一碗半" not in row["order"] and "克）" in row["alternative"]


def _one(scene="canteen"):
    p = _profile()
    parts = [part("cooked_rice", 100), part("cooked_rice", 160), *PORTIONS[1:]]
    args = _single(meal=_meal(scene, parts), quick_receipt=True)
    result, client = invoke(p, [_command(TOOL, **args)])
    assert len(client.requests) == 1
    return p, result, result.structured_artifact.daily_plans[START].meals[0]


def _basis(p, result, visible=None):
    return nutrition.published_meal_basis("archived_case", p, result, visible or result.structured_artifact,
                                          isolation_status({}, {}, {}))


def test_quick_receipt_aggregates_weights_in_both_orders_without_changing_bill():
    p, result, meal = _one()
    label = "米饭约一又四分之三小碗（熟饭 260 克）"
    for field in ("order", "alternative"):
        assert meal.serving[field].count(label) == 1
    assert label in result.chat_message
    assert meal.serving["ingredients"][0]["grams"] == 260
    totals = calculate_components(meal.components, meal.scene)
    assert meal.meal_kcal == totals["energy_kcal"] and meal.cost_rmb == totals["cost_rmb"]
    assert _delivery_recheck(p, result, None, None)
    assert "legacy_bowl_receipts" not in _basis(p, result)


def test_replay_checks_entire_legacy_serving_and_meal_prep():
    with patch.object(delivery, "build_serving", _old_build):
        p, old, meal = _one("home")
    assert "米饭一小碗半" in meal.serving["order"] and _delivery_recheck(p, old, None, None)
    assert prepare_meals(old) and "legacy_bowl_receipts" in _basis(p, old)
    for field in ("order", "alternative", "title", "ingredients", "sources", "assumptions"):
        faulty = old.model_copy(deep=True)
        saved = faulty.structured_artifact.daily_plans[START].meals[0].serving
        if isinstance(saved[field], list):
            saved[field].clear()
        else:
            saved[field] += "错误"
        assert not _delivery_recheck(p, faulty, None, None)
        assert not prepare_meals(faulty)
        assert "legacy_bowl_receipts" not in _basis(p, faulty)
    for field in ("meal_kcal", "cost_rmb"):
        faulty = old.model_copy(deep=True)
        item = faulty.structured_artifact.daily_plans[START].meals[0]
        setattr(item, field, getattr(item, field) + 1)
        assert not _delivery_recheck(p, faulty, None, None)


def test_new_and_old_order_fields_cannot_be_mixed_or_copied_from_unpublished_meals():
    with patch.object(delivery, "build_serving", _old_build):
        p, old, meal = _one()
    _, now, current = _one()
    assert "legacy_bowl_receipts" not in _basis(p, old, now.structured_artifact)
    meal.serving["alternative"] = current.serving["alternative"]
    assert not _delivery_recheck(p, old, None, None)
    assert "legacy_bowl_receipts" not in _basis(p, old)


def test_only_the_same_reconstructed_meal_can_use_its_old_bowl_phrase():
    with patch.object(delivery, "build_serving", _old_build):
        p, old, meal = _one()
    basis = _basis(p, old)
    key = f"{START}/dinner"
    assert list(basis["legacy_bowl_receipts"]) == [key] and "serving" not in basis["meals"][0]
    for case in ("same", "other_slot", "bad_digest", "time", "weight", "price", "scene", "no_parent", "inventory"):
        trial = deepcopy(basis)
        stamps = trial["legacy_bowl_receipts"]
        row = trial["meals"][0]
        if case == "other_slot":
            stamps[f"{START}/lunch"] = stamps.pop(key)
        elif case == "bad_digest":
            stamps[key] = "0" * 64
        elif case == "time":
            row.update(start_time="19:45", end_time="20:15")
        elif case == "weight":
            row["components"][0]["grams"] = 90
        elif case == "scene":
            row["scene"] = "home"
        elif case == "inventory":
            trial["inventory"] = [part("cooked_rice", 260)]
        plan = nutrition._restore_published_meals(p, trial)
        item = plan.daily_plans[START].meals[0]
        if case == "price":
            item.cost_rmb += 1
        if case == "no_parent":
            plan.planning_audit.pop("based_on")
        nutrition._recalculate_days(plan)
        assert "legacy_bowl" not in plan.model_dump_json()
        if case == "same":
            assert meal.model_dump(mode="json") == item.model_dump(mode="json")
        else:
            grams = 250 if case == "weight" else 260
            assert f"熟饭 {grams} 克" in item.serving["order"]
            if case == "inventory":
                assert not item.serving["alternative"]


def test_read_only_follow_up_preserves_old_week_then_revises_exactly_one_meal(team):
    with patch.object(delivery, "build_serving", _old_build):
        first = _initial(team, daily_budget_rmb=42)
    _audit(first)
    parent = first.final_plan.meal_plan
    assert "米饭一小碗半" in parent.daily_plans[DAYS[3]].meals[1].serving["order"]
    read = _follow(team, first, "只说明费用，保留原餐单。")
    assert read.final_plan.meal_plan.daily_plans == parent.daily_plans
    _audit(read)
    changed = _follow(team, read, EDIT, _edit(grams=115))
    result = changed.final_plan.meal_plan
    assert _changed(parent, result) == [(DAYS[3], 1)]
    assert "米饭两小碗多一点（生米 115 克）" in result.daily_plans[DAYS[3]].meals[1].serving["order"]
    _audit(changed)
