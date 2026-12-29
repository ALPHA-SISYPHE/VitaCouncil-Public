"""独立检查版本化业务资料。资料缺失、引用损坏及非有限值都会失败。"""

from __future__ import annotations

import json
import math
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]


def read_json(path: Path) -> dict:
    def reject_constant(value):
        raise ValueError(f"{path.name} 包含非有限JSON值 {value}")
    return json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_constant)


def _require(test: bool, message: str) -> None:
    if not test:
        raise ValueError(message)


def _index(rows: list[dict], key: str) -> dict:
    identifiers = [row[key] for row in rows]
    _require(all(isinstance(value, str) and value.strip() for value in identifiers), f"{key}为空")
    _require(len(set(identifiers)) == len(identifiers), f"{key}重复")
    return dict(zip(identifiers, rows))


def validate_medical(root: Path = ROOT) -> dict:
    base = root / "data" / "medical"
    rules_doc, sources_doc = (read_json(base / name) for name in ("rules.json", "sources.json"))
    _require(bool(rules_doc["version"]) and rules_doc["version"] == sources_doc["version"],
             "风控来源与规则版本不一致")
    sources = _index(sources_doc["sources"], "source_id")
    rules = _index(rules_doc["rules"], "rule_id")
    _require(bool(sources) and bool(rules), "风控资料为空")
    for source in sources.values():
        _require(urlsplit(source["url"]).scheme == "https", "医学来源须有HTTPS定位")
        _require(bool(source["locator"]) and bool(source["limits"]) and
                 bool(source["verified_summary"]), "医学来源缺少位置、摘要或适用局限")
        _require(date.fromisoformat(source["checked_on"]) <= date.today(), "医学来源核验日期在未来")
    for rule in rules.values():
        _require(rule["source_id"] in sources, f"规则{rule['rule_id']}引用不存在的来源")
        for field in ("subject", "domain", "preconditions", "logic", "outcome", "impact",
                      "missing_action", "source_locator"):
            _require(bool(rule[field]), f"规则{rule['rule_id']}缺少{field}")
        for value in rule["logic"].values():
            if isinstance(value, (int, float)):
                _require(math.isfinite(value) and value >= 0, "医学阈值须为有限非负数")
    return dict(version=rules_doc["version"], rules=len(rules), sources=len(sources))


def main() -> int:
    try:
        result = {"medical": validate_medical(), "nutrition": validate_nutrition()}
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(f"资料校验失败 {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def validate_nutrition(root: Path = ROOT) -> dict:
    """独立复核食物原值、换算价格和餐食引用，不调用生产计算函数。"""
    base = root / "data" / "nutrition"
    sources_doc, foods_doc, prices_doc, extract = (
        read_json(base / name) for name in
        ("sources.json", "foods.json", "prices.json", "usda_sr28_extract.json"))
    sources = _index(sources_doc["sources"], "source_id")
    foods = _index(foods_doc["foods"], "food_id")
    prices = _index(prices_doc["prices"], "food_id")
    original_rows = _index(extract["rows"], "food_id")
    reference_doc = read_json(base / "price_reference_extract.json")
    references = _index(reference_doc["rows"], "reference_id")
    equations_doc = read_json(base / "eer_equations.json")
    _require(bool(foods), "食物资料为空")
    _require(len(prices) == len(foods), "每种食物须有一条明确价格状态")
    _require(len(foods) >= 40, "自由组合所需的食材目录不完整")
    _require(extract["version"] == "SR28-2015", "USDA原始行版本与预期不符")
    _require("USDA_SR28" in sources and "YINGKOU_20260721" in sources,
             "缺少营养值或价格依据来源")
    for source in sources.values():
        _require(urlsplit(source["url"]).scheme == "https", "营养来源须使用HTTPS")
        _require(bool(source.get("locator")) and bool(source.get("limitations")),
                 "营养来源缺少定位或适用局限")
        stamp = source.get("retrieved_at") or source.get("checked_on")
        if stamp:
            _require(date.fromisoformat(stamp) <= date.today(), "营养来源日期在未来")
    _require(reference_doc["source_id"] in sources and
             reference_doc["source_response_sha256"] == sources[reference_doc["source_id"]]["sha256"],
             "价格原文摘录与来源哈希不一致")
    _require(equations_doc["source_id"] in sources and
             equations_doc["transport_response_sha256"] == sources[equations_doc["source_id"]]["transport_response_sha256"],
             "EER方程摘录与来源哈希不一致")
    expected_equations = {
        ("male", "inactive"): (753.07, -10.83, 6.50, 14.10),
        ("male", "low_active"): (581.47, -10.83, 8.30, 14.94),
        ("male", "active"): (1004.82, -10.83, 6.52, 15.91),
        ("male", "very_active"): (-517.88, -10.83, 15.61, 19.11),
        ("female", "inactive"): (584.90, -7.01, 5.72, 11.71),
        ("female", "low_active"): (575.77, -7.01, 6.60, 12.14),
        ("female", "active"): (710.25, -7.01, 6.54, 12.34),
        ("female", "very_active"): (511.83, -7.01, 9.07, 12.56),
    }
    equation_rows = {(row["sex"], row["activity_level"]): tuple(row[field] for field in
        ("constant", "age_coefficient", "height_coefficient", "weight_coefficient"))
        for row in equations_doc["equations"]}
    _require(equation_rows == expected_equations and equations_doc["minimum_age_years"] == 19,
             "EER方程摘录与已核验成人参数不一致")
    _require(set(equations_doc.get("activity_categories", {})) ==
             {"inactive", "low_active", "active", "very_active"},
             "EER活动档位必须覆盖四个成人条件区间")
    expected_pal_bands = {
        "inactive": (1.0, 1.53),
        "low_active": (1.53, 1.68),
        "active": (1.68, 1.85),
        "very_active": (1.85, 2.50),
    }
    _require({level: (row["pal_min_inclusive"], row["pal_max_exclusive"])
              for level, row in equations_doc["activity_categories"].items()} == expected_pal_bands,
             "Health Canada成人EER活动系数边界必须为1.00–<1.53、1.53–<1.68、1.68–<1.85、1.85–<2.50")

    nutrient_codes = {"energy_kcal": "208", "protein_g": "203", "fat_g": "204",
                      "carbohydrate_g": "205", "fiber_g": "291", "sodium_mg": "307"}
    for food in foods.values():
        for field in ("name", "category", "state", "weight_basis", "source_locator",
                      "source_description", "source_food_code"):
            _require(bool(food.get(field)), f"食物{food['food_id']}缺少{field}")
        _require(food["source_id"] in sources, f"食物{food['food_id']}引用不存在来源")
        _require(food["source_id"] == "USDA_SR28", f"食物{food['food_id']}不在本期白名单数据源")
        _require(food["weight_basis"] == "edible_portion_g", "食物克数口径必须为可食部克数")
        _require(food["state"] in {"raw", "cooked", "ready_to_eat"}, "食物生熟状态无效")
        for field in ("edible_fraction", "basis_g", "default_portion_g"):
            value = food[field]
            _require(isinstance(value, (int, float)) and not isinstance(value, bool)
                     and math.isfinite(value), f"食物{food['food_id']}的{field}不是有限数")
        _require(0 < food["edible_fraction"] <= 1 and food["basis_g"] > 0
                 and food["default_portion_g"] > 0, "食物可食部或份量基准无效")
        _require(food["purine_mg_per_100g"] is None,
                 "未核实嘌呤值必须保留为未知")
        row = original_rows.get(food["food_id"])
        _require(row is not None, f"食物{food['food_id']}缺少USDA原始行")
        _require(row["ndb_no"] == food["source_food_code"] == row["description_row"][0],
                 f"食物{food['food_id']} NDB编号不匹配")
        _require(row["description_row"][2] == food["source_description"],
                 f"食物{food['food_id']}原始名称不匹配")
        nutrient_values = food["nutrients_per_100g"]
        _require(set(nutrient_values) == set(nutrient_codes),
                 f"食物{food['food_id']}营养字段集合不一致")
        _require(set(row["nutrient_rows"]) == set(nutrient_codes.values()),
                 f"食物{food['food_id']}缺少原始营养行")
        for field, code in nutrient_codes.items():
            raw_row = row["nutrient_rows"][code]
            _require(raw_row[0] == food["source_food_code"] and raw_row[1] == code,
                     f"食物{food['food_id']}营养行编号错误")
            raw_value = float(raw_row[2])
            value = nutrient_values[field]
            _require(math.isfinite(raw_value) and isinstance(value, (int, float))
                     and not isinstance(value, bool) and math.isfinite(value) and value >= 0,
                     f"食物{food['food_id']}营养值无效")
            _require(math.isclose(value, raw_value, rel_tol=0, abs_tol=1e-9),
                     f"食物{food['food_id']}的{field}与原始行不一致")
    _require(set(original_rows) == set(foods), "原始食物行与对外目录不一致")

    factors = prices_doc["scene_factors"]
    _require(bool(factors) and all(scene in {"home", "canteen", "takeaway", "convenience"}
                                   for scene in factors), "价格场景因子无效")
    for scene, setting in factors.items():
        for field in ("ingredient_multiplier", "service_per_meal_rmb"):
            value = setting[field]
            _require(isinstance(value, (int, float)) and not isinstance(value, bool)
                     and math.isfinite(value) and value >= 0, f"场景{scene}价格因子无效")
    for price in prices.values():
        food_id = price["food_id"]
        _require(price["price_id"] and price["source_id"] in sources,
                 f"价格{food_id}缺少来源或编号")
        _require(price["price_type"] in {"converted_estimate", "scenario_synthetic"},
                 f"价格{food_id}性质未分类")
        reference = references.get(price["reference_id"])
        _require(reference is not None, f"价格{food_id}引用未知原始商品")
        _require(price["reference_price_rmb"] == reference["current_price_rmb"],
                 f"价格{food_id}未对应官方当日原值")
        _require(price["anchor_name"] == reference["commodity"] + reference["specification"],
                 f"价格{food_id}参考商品名称错配")
        if price.get("reference_quantity_is_assumed"):
            _require(price["price_type"] == "scenario_synthetic", "包装量未知时不得称真实价格换算")
        if price["price_type"] == "converted_estimate":
            _require(price["reference_quantity"] == 500, "本期公开价格基准应为500单位")
            _require(price["reference_unit"] == ("ml" if reference["commodity"] == "鲜奶" else "g"),
                     f"价格{food_id}引用单位不匹配")
        _require(bool(price.get("method")) and bool(price.get("limitations")),
                 f"价格{food_id}缺少方法或局限")
        for field in ("rmb_per_edible_100g", "scenario_multiplier"):
            value = price[field]
            _require(isinstance(value, (int, float)) and not isinstance(value, bool)
                     and math.isfinite(value) and value >= 0, f"价格{food_id}的{field}无效")
        for field in ("reference_price_rmb", "reference_quantity", "grams_per_reference_unit"):
            value = price[field]
            _require(isinstance(value, (int, float)) and not isinstance(value, bool)
                     and math.isfinite(value) and value > 0, f"价格{food_id}的{field}无效")
        recomputed = (price["reference_price_rmb"] /
                      (price["reference_quantity"] * price["grams_per_reference_unit"])
                      * 100 * price["scenario_multiplier"])
        _require(math.isclose(recomputed, price["rmb_per_edible_100g"],
                              rel_tol=0, abs_tol=0.000001),
                 f"价格{food_id}换算错误")
    _require(set(prices) == set(foods), "价格与食物目录编号不一致")

    return dict(version=foods_doc["version"], foods=len(foods), prices=len(prices),
                scenes=len(factors), sources=len(sources))


if __name__ == "__main__":
    raise SystemExit(main())
