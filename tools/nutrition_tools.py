"""有版本的营养资料查询、可食部换算和成人能量估计。"""

from __future__ import annotations

import json
import math
from pathlib import Path
from contextlib import contextmanager
from contextvars import ContextVar

DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "nutrition"


_catalog = ContextVar("nutrition_catalog_snapshot", default=None)


@contextmanager
def catalog_snapshot():
    """一次工具执行共用同一份只读目录。退出时丢弃，后续调用仍会重新核对磁盘资料。"""
    if _catalog.get() is not None:
        yield
        return
    token = _catalog.set({})
    try:
        yield
    finally:
        _catalog.reset(token)


def _read(name: str) -> dict:
    cache = _catalog.get()
    if cache is not None and name in cache:
        return cache[name]
    document = json.loads((DATA_DIR / name).read_text(encoding="utf-8"))
    if cache is not None:
        cache[name] = document
    return document


def load_foods() -> dict[str, dict]:
    return {item["food_id"]: item for item in _read("foods.json")["foods"]}


def load_sources() -> dict[str, dict]:
    return {item["source_id"]: item for item in _read("sources.json")["sources"]}


def load_scene_factors() -> dict[str, dict]:
    return _read("prices.json")["scene_factors"]


def load_prices() -> dict[str, dict]:
    return {item["food_id"]: item for item in _read("prices.json")["prices"]}


# 系数核对加拿大卫生部公开的 2023 成人 EER 表，原始来源与代理传输记录见 sources.json。
# 适用类别与四组系数摘录见 eer_equations.json，单位是岁、cm、kg、kcal/日。
# 系数核对加拿大卫生部公开的 2023 成人 EER 表，活动量映射存在个体误差。
# 计划新增运动不在此处累计。
EER_COEFFICIENTS = {
    ("male", "inactive"): (753.07, -10.83, 6.50, 14.10),
    ("male", "low_active"): (581.47, -10.83, 8.30, 14.94),
    ("male", "active"): (1004.82, -10.83, 6.52, 15.91),
    ("male", "very_active"): (-517.88, -10.83, 15.61, 19.11),
    ("female", "inactive"): (584.90, -7.01, 5.72, 11.71),
    ("female", "low_active"): (575.77, -7.01, 6.60, 12.14),
    ("female", "active"): (710.25, -7.01, 6.54, 12.34),
    ("female", "very_active"): (511.83, -7.01, 9.07, 12.56),
}


def estimate_eer(*, age: float | None, sex: str | None,
                 height_cm: float | None, weight_kg: float | None,
                 activity_level: str | None, special_population: bool = False) -> tuple[float | None, str]:
    """仅在适用信息明确时计算，无默认性别、活动量或减重热量缺口。"""
    values = (age, height_cm, weight_kg)
    if special_population:
        return None, "孕哺期或特殊临床情况不使用本版普通成人 EER。"
    if any(v is None or isinstance(v, bool) or not isinstance(v, (int, float))
           or not math.isfinite(v) or v <= 0 for v in values):
        return None, "EER 需要明确的年龄、身高和体重。"
    if age < 19:
        return None, "本版成人 EER 仅适用于 19 岁及以上人群。"
    coefficients = EER_COEFFICIENTS.get((sex, activity_level))
    if coefficients is None:
        return None, "EER 需要明确的生理性别及日常活动类别，职业不能替代活动资料。"
    source = load_sources().get("HEALTH_CANADA_EER_2023", {})
    if source.get("verification_status") != "verified" or source.get("usable_for_estimation") is not True:
        return None, "成人 EER 方程的来源正文尚未核验，当前停用能量估算。"
    c0, ca, ch, cw = coefficients
    value = c0 + ca * age + ch * height_cm + cw * weight_kg
    if not math.isfinite(value) or value <= 0:
        return None, "输入超出方程可用范围，请核实资料后由专业人员评估。"
    return round(value, 2), "Health Canada 所列 NASEM 2023 EER 普通成人估计，存在个体预测误差与人群外推局限。未另加计划运动热量，但所选活动类别是否已包含运动需另行确认。"


def estimate_eer_range(*, age: float | None, sex: str | None, height_cm: float | None,
                       weight_kg: float | None, activity_levels: list[str] | None = None,
                       special_population: bool = False) -> tuple[float | None, float | None, str]:
    """在活动类别不确定时返回允许类别的条件范围，不替用户猜一个类别。"""
    levels = list(dict.fromkeys(activity_levels or ["inactive", "low_active", "active", "very_active"]))
    estimates = [estimate_eer(age=age, sex=sex, height_cm=height_cm, weight_kg=weight_kg,
                              activity_level=level, special_population=special_population)[0]
                 for level in levels]
    estimates = [value for value in estimates if value is not None]
    if not estimates:
        return None, None, "EER 需要明确的年龄、性别、身高、体重且不属于特殊临床人群。"
    return min(estimates), max(estimates), (
        "按 Health Canada 所列 NASEM 2023 成人 EER 估计。活动类别范围未确认时仅提供条件区间，"
        "并非个体处方，存在预测误差；未另加计划运动热量，但所选活动类别是否已包含运动需另行确认。")



def preparation_note(food: dict) -> str:
    """解释食用处理，避免把 USDA 的 raw 当作要求所有食物烹熟。"""
    if food["state"] == "cooked":
        return "熟制后可食部重量"
    if food["food_id"] == "avocado":
        return "生鲜果肉重量"
    if food["food_id"] in {"salt", "chili_powder", "fish_sauce", "soy_sauce", "sesame_oil"}:
        return "调味用量"
    if food["food_id"] in {"apple", "banana", "orange", "pear", "peach", "strawberry"}:
        return "生鲜可食部重量"
    if food["food_id"] == "tofu":
        return "使用前重量，按包装要求熟制"
    if food["food_id"] == "milk":
        return "包装重量，采用可直接饮用产品"
    if food["food_id"] in {"yogurt", "bread"}:
        return "即食重量"
    if food["food_id"] == "oil":
        return "烹调使用量"
    if food["state"] == "raw":
        return "原料生重，按食品安全要求熟制后食用"
    return "即食重量"


def calculate_components(components: list[dict], scene: str,
                         foods: dict[str, dict] | None = None,
                         prices: dict[str, dict] | None = None, *, recorded=False) -> dict:
    """由原始食材明细逐项计算，场景系数只作用于价格。"""
    foods = load_foods() if foods is None else foods
    prices = load_prices() if prices is None else prices
    if not components:
        raise ValueError("At least one catalog component is required")
    scene_info = _read("prices.json")["scene_factors"].get(scene)
    outside = recorded is True and scene in {"banquet", "external"}
    if scene_info is None and not outside:
        raise ValueError("Catalog calculations require a supported price scene")
    names = ("energy_kcal", "protein_g", "fat_g", "carbohydrate_g", "fiber_g", "sodium_mg")
    totals = {name: 0.0 for name in names}
    unknown = set()
    ingredient_cost = 0.0
    price_known = not outside
    for item in components:
        fid, grams = item["food_id"], item["grams"]
        if (fid not in foods or isinstance(grams, bool) or not isinstance(grams, (int, float))
                or not math.isfinite(grams) or grams <= 0 or grams > 3000):
            raise ValueError("食材编号和正的可食部克数必须有效")
        food = foods[fid]
        if not outside and scene not in food.get("available_scenes", []):
            raise ValueError(f"food_id {fid} is unavailable in scene {scene}")
        for name in names:
            value = food["nutrients_per_100g"].get(name)
            if value is None:
                unknown.add(name)
            else:
                totals[name] += value * grams / food["basis_g"]
        if fid not in prices or prices[fid].get("rmb_per_edible_100g") is None:
            price_known = False
        else:
            ingredient_cost += prices[fid]["rmb_per_edible_100g"] * grams / 100
    result = {name: None if name in unknown else round(value, 2) for name, value in totals.items()}
    result["cost_rmb"] = (round(ingredient_cost * scene_info["ingredient_multiplier"]
                                + scene_info["service_per_meal_rmb"], 2)
                          if price_known else None)
    result["price_type"] = "unknown" if outside else "scenario_synthetic"
    result["nutrition_type"] = "catalog_estimate"
    result["source_ids"] = sorted({foods[item["food_id"]]["source_id"] for item in components})
    result["purine_mg"] = None
    return result


# 同一份目录标签用于用户明确提出的回避项和上游风控声明。
CATEGORY_ALIASES = {"动物内脏": "animal_offal", "酒精": "alcohol", "含糖饮料": "sugary_drink"}


def restriction_tags(foods=None) -> list[str]:
    catalog = load_foods() if foods is None else foods
    return sorted(set(CATEGORY_ALIASES.values()) |
                  {tag for food in catalog.values() for tag in food.get("restriction_tags", [])})


def excluded_foods(facts, risk, foods=None):
    """保留原约束的来源与编号，核对时覆盖同一原料的生熟及衍生形式。"""
    catalog = load_foods() if foods is None else foods
    blocked = set(risk.get("excluded", []))
    tags = set()
    for fact in facts:
        if fact["kind"] not in {"allergy", "intolerance", "avoid", "hard"}:
            continue
        blocked.update(fact["food_ids"])
        tags.update(fact.get("restriction_tags", []))
        # 鸡蛋过敏仍要排除含蛋面皮。仅说不喜欢某个单品，不扩大成该类食物。
        if fact["kind"] in {"allergy", "intolerance"}:
            for key in fact["food_ids"]:
                tags.update(catalog[key]["restriction_tags"])
    if not blocked and not tags:
        return set()
    families = {catalog[key].get("family_id", key) for key in blocked if key in catalog}
    return blocked | {key for key, row in catalog.items()
                      if row.get("family_id", key) in families or tags.intersection(row["restriction_tags"])}


def risk_food_constraints(context) -> dict:
    """只信当前公共意见；扩展中的标签必须能回查本地规则，不解释自由中文。"""
    from core.schemas import ExpertId
    from tools.risk_data import load_knowledge
    entry = context.latest_artifacts.get(ExpertId.RISK_AUDITOR) if context else None
    if entry is None:
        return {"excluded": [], "limited": [], "unmapped": [], "dependencies": [], "sources": [], "advisories": [], "tags_without_catalog_matches": []}
    artifact = entry.structured_artifact
    public = list(getattr(artifact, "contraindicated_foods", []) or [])
    rules, _, _ = load_knowledge()
    tag_strength = {}
    for rule in rules.values():
        for strength, key in (("avoid", "avoid_food_tags"), ("limit", "limit_food_tags")):
            for tag in rule.get("logic", {}).get(key, []):
                tag_strength[tag] = strength
    metadata = getattr(artifact, "assessment_metadata", {}) or {}
    restrictions = metadata.get("restrictions", []) if isinstance(metadata, dict) else []
    selected, supported, dependencies, sources, advisories = {}, set(), [], [], []
    for item in restrictions:
        if not isinstance(item, dict) or item.get("scope") != "diet":
            continue
        strength, ids, tags = item.get("strength"), item.get("rule_ids", []), item.get("tags", [])
        key = {"avoid": "avoid_food_tags", "limit": "limit_food_tags"}.get(strength)
        if not key or not ids or any(rule_id not in rules for rule_id in ids):
            continue
        allowed = {tag for rule_id in ids for tag in rules[rule_id].get("logic", {}).get(key, [])}
        if not tags or not set(tags) <= allowed or not item.get("evidence_ids") or not item.get("source_paths"):
            continue
        # 硬禁忌需公共字段对应；已核验的 limit 是建议，不要求伪装成公共禁食项。
        labels = [label for label in item.get("items", []) if label in public]
        if strength == "avoid" and not labels:
            continue
        for tag in tags:
            if selected.get(tag) != "avoid":
                selected[tag] = strength
        supported.update(labels)
        dependencies.extend(item["source_paths"])
        sources.append({"artifact_id": entry.artifact_id, "artifact_version": entry.artifact_version,
                        "rule_ids": ids, "tags": tags, "strength": strength,
                        "evidence_ids": item["evidence_ids"], "claim": item.get("claim", "")})
        if strength == "limit":
            advisories.append({"items": [label for label in item.get("items", []) if isinstance(label, str)],
                               "claim": item.get("claim", ""), "rule_ids": ids, "tags": tags,
                               "source_paths": item["source_paths"], "evidence_ids": item["evidence_ids"]})
    for label in public:
        tag = CATEGORY_ALIASES.get(label)
        if tag in tag_strength:
            selected[tag] = tag_strength[tag]
            supported.add(label)
    foods = load_foods()
    unmatched = [tag for tag in selected if not any(tag in food.get("restriction_tags", []) for food in foods.values())]
    ids_for = lambda strength: sorted(fid for fid, food in foods.items()
        if any(selected.get(tag) == strength for tag in food.get("restriction_tags", [])))
    return {"excluded": ids_for("avoid"), "limited": ids_for("limit"),
            "unmapped": [label for label in public if label not in supported], "tags_without_catalog_matches": unmatched,
            "dependencies": sorted(set([*(["risk_auditor.contraindicated_foods"] if public else []),
                                        *(["risk_auditor.assessment_metadata.restrictions"] if sources else []), *dependencies])),
            "sources": sources, "advisories": advisories}


def data_versions() -> dict[str, str]:
    return {name: _read(name + ".json")["version"]
            for name in ("foods", "sources", "prices")}
