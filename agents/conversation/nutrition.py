"""Presentation projection for nutrition artifacts. No parsing or tool routing."""

from core.schemas import ExpertResult, NutritionArtifact


def weekly_summary(result: ExpertResult) -> list[dict]:
    artifact = result.structured_artifact
    if not isinstance(artifact, NutritionArtifact):
        return []
    rows = []
    for day_key, day in sorted(artifact.daily_plans.items()):
        meals = {}
        for index, meal in enumerate(day.meals):
            slot = getattr(meal, "meal_slot", ("breakfast", "lunch", "dinner")[index]
                           if index < 3 else str(index))
            meals[slot] = (getattr(meal, "serving", {}).get("order")
                           or (meal.foods[0] if meal.foods else "未提供餐食名称"))
        rows.append({"date": day_key, "meals": meals, "estimated_cost_rmb": day.total_cost_rmb,
                     "total_intake_kcal": day.total_intake_kcal,
                     "delivered": len(day.meals) == 3, "budget_passed": day.budget_passed})
    return rows


__all__ = ["weekly_summary"]
