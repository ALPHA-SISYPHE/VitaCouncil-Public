"""Offline protocol acceptance and independent catalog arithmetic; no model intelligence claim."""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from core.model_client import ChatCompletion, ModelCallManager
from core.schemas import ExpertResult, UserHealthProfile


class ScriptedClient:
    """A deterministic transport fixture, never evidence of live semantic quality."""
    model = "offline-tool-protocol-substitute"

    def __init__(self, responses):
        self.responses = list(responses) if isinstance(responses, list) else [responses]
        self.requests = []

    def complete(self, messages, *, timeout):
        self.requests.append(messages)
        if not self.responses:
            raise RuntimeError("No scripted response remains")
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return ChatCompletion(json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value, 12, 5)


def synthetic_profile() -> UserHealthProfile:
    return UserHealthProfile(raw_text="合成案例：请核算从2026-12-29开始的一周三餐。排除另行计划的训练，我日常久坐、很少走动。", plan_start_date="2026-12-29",
                             age=31, sex="female", height_cm=165, weight_kg=60, daily_budget_rmb=50)


def scripted_responses(expert_id: str) -> list:
    """Explicit tool choices for reproducible protocol/calculation checks only."""
    if expert_id == "risk_auditor":
        return [{"tool": "validate_health_observations", "arguments": {"observations": [
            {"domain": "uric_acid", "quote": "血尿酸470 μmol/L", "subject": "self", "polarity": "present",
             "timing": "current", "value": 470, "unit": "μmol/L", "measurement": "fasting"}]}},
                "这项结果需要结合原报告和临床情况复核。"]
    if expert_id != "nutritionist":
        raise ValueError("Unknown fixture expert")
    meals = [{"date": (date(2026, 12, 29) + timedelta(days=i)).isoformat(), "meal_slot": slot,
              "scene": "home", "components": [{"food_id": "rice", "grams": 60},
              {"food_id": "tofu", "grams": 100}, {"food_id": "broccoli", "grams": 150}]}
             for i in range(7) for slot in ("breakfast", "lunch", "dinner")]
    return [{"tool": "estimate_energy_needs", "arguments": {"special_population": False, "activity_level": "inactive",
             "activity_basis": "non_training_daily_activity", "basis_quote": "排除另行计划的训练，我日常久坐、很少走动"}},
            {"tool": "calculate_meal_or_plan", "arguments": {"scope": "full_week", "meals": meals,
             "authorization_quote": "请核算从2026-12-29开始的一周三餐"}},
            "已按提交的食材完成计算。此菜单仅用于协议测试，不代表个性化营养建议。"]


def scripted_intents() -> dict:
    """Compatibility name; values are now tool-loop response sequences."""
    return {expert: scripted_responses(expert) for expert in ("risk_auditor", "nutritionist")}


def recalculate_nutrition(result: ExpertResult, budget: float | None = None,
                          *, expected_start: str | None = None) -> dict:
    """Recompute catalog meals from source rows without production calculators.

    Unknown/external amounts cannot pass an exact catalog calculation. A declared
    seven-day start is required; numeric agreement is not proof of dietary quality.
    """
    base = ROOT / "data" / "nutrition"
    foods = {row["food_id"]: row for row in json.loads((base / "foods.json").read_text(encoding="utf-8"))["foods"]}
    doc = json.loads((base / "prices.json").read_text(encoding="utf-8"))
    prices = {row["food_id"]: row for row in doc["prices"]}
    checks, days = {}, {}
    start = date.fromisoformat(expected_start) if expected_start else None
    plans = result.structured_artifact.daily_plans
    checks["continuous_seven_days"] = bool(start) and list(plans) == [(start + timedelta(days=i)).isoformat() for i in range(7)]
    for key, day in plans.items():
        energy = cost = 0.0
        macros = dict.fromkeys(("protein_g", "fat_g", "carbohydrate_g"), 0.0)
        valid = [getattr(meal, "meal_slot", None) for meal in day.meals] == ["breakfast", "lunch", "dinner"]
        for index, meal in enumerate(day.meals):
            kcal = ingredient_cost = 0.0
            meal_macros = dict.fromkeys(macros, 0.0)
            components = getattr(meal, "components", [])
            component_ok = bool(components) and getattr(meal, "meal_kind", "catalog") == "catalog"
            for item in components:
                fid, grams = item.get("food_id"), item.get("grams")
                okay = fid in foods and isinstance(grams, (int, float)) and not isinstance(grams, bool) and math.isfinite(grams) and grams > 0
                component_ok &= okay
                if not okay:
                    continue
                row = foods[fid]
                kcal += row["nutrients_per_100g"]["energy_kcal"] * grams / row["basis_g"]
                ingredient_cost += prices[fid]["rmb_per_edible_100g"] * grams / 100
                for nutrient in macros:
                    meal_macros[nutrient] += row["nutrients_per_100g"][nutrient] * grams / row["basis_g"]
            scene = doc["scene_factors"].get(getattr(meal, "scene", None))
            component_ok &= scene is not None
            meal_cost = round(ingredient_cost * scene["ingredient_multiplier"] + scene["service_per_meal_rmb"], 2) if scene else None
            checks[f"{key}_meal_{index}_energy"] = component_ok and round(kcal, 2) == meal.meal_kcal
            checks[f"{key}_meal_{index}_cost"] = component_ok and meal_cost == meal.cost_rmb
            valid &= component_ok
            energy += round(kcal, 2)
            cost += meal_cost or 0
            for nutrient, value in meal_macros.items():
                macros[nutrient] += round(value, 2)
        checks[f"{key}_components"] = valid
        checks[f"{key}_energy_total"] = valid and round(energy, 2) == day.total_intake_kcal
        checks[f"{key}_cost_total"] = valid and round(cost, 2) == day.total_cost_rmb
        for nutrient, value in macros.items():
            checks[f"{key}_{nutrient}"] = valid and day.macros_g is not None and round(value, 2) == day.macros_g.get(nutrient)
        if budget is not None:
            checks[f"{key}_budget"] = valid and round(cost, 2) <= budget and day.budget_passed is True
        days[key] = dict(recalculated_kcal=round(energy, 2), recalculated_rmb=round(cost, 2),
                         target_kcal=day.daily_target_kcal, baseline_kcal=day.baseline_tdee_kcal,
                         macros_g={name: round(value, 2) for name, value in macros.items()})
    return dict(passed=bool(checks) and all(checks.values()), checks=checks, days=days,
                scope="catalog arithmetic only; no semantic or dietary-quality verdict")


def run_offline(output: Path) -> int:
    from agents.registry import ExpertRegistry
    from agents.risk_auditor import RiskAuditor
    from agents.nutritionist import Nutritionist
    from core.service import EngineService, InlineRunner
    from scripts.contract_check import inspect_result

    output.mkdir(parents=True, exist_ok=True)
    passed = True
    for expert in ("nutritionist", "risk_auditor"):
        client = ScriptedClient(scripted_responses(expert))
        registry = ExpertRegistry()
        registry.register(Nutritionist() if expert == "nutritionist" else RiskAuditor())
        service = EngineService(registry, runner=InlineRunner(), clock=lambda: date(2026, 12, 29),
                                model_manager=ModelCallManager(client, max_retries=0))
        profile = synthetic_profile() if expert == "nutritionist" else UserHealthProfile(raw_text="合成案例：血尿酸470 μmol/L。", age=35)
        result = service.run_single_expert(expert, profile)
        checks = {"public_contract": not inspect_result(result), "official_identity": result.artifact_id.startswith(expert + "_single_"),
                  "counted_by_a": result.token_usage.llm_calls == len(client.requests), "has_tool_trace": bool(
                      getattr(result.structured_artifact, "planning_audit", getattr(result.structured_artifact, "assessment_metadata", {})).get("tool_trace"))}
        calculation = recalculate_nutrition(result, 50, expected_start="2026-12-29") if expert == "nutritionist" else None
        checks["deterministic_business"] = calculation["passed"] if calculation else "HIGH_URIC_ACID" in result.structured_artifact.risk_flags
        record = {"mode": "offline_tool_protocol_substitute", "actual_model_called": False,
                  "recorded_at": datetime.now(timezone.utc).isoformat(), "checks": checks, "passed": all(checks.values()),
                  "independent_calculation": calculation, "result": result.model_dump(mode="json"),
                  "limitation": "Scripted tool choices and token counts do not verify real model intelligence."}
        passed &= record["passed"]
        (output / f"{expert}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{expert}: {'passed' if record['passed'] else 'failed'} (offline protocol)")
    return 0 if passed else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", required=True)
    parser.add_argument("--output", type=Path, default=Path("eval/logs/offline_medical"))
    args = parser.parse_args()
    raise SystemExit(run_offline(args.output))
