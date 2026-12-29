"""Read the calendar identities carried by B Mock and C observations."""

import re
from dataclasses import dataclass

from core.schemas import ConflictCode, ConflictSignal, EvidenceItem, ExpertResult, NutritionArtifact, UserHealthProfile


@dataclass(frozen=True)
class MealCollision:
    day: str
    meal_index: int
    fixed_index: int
    fixed_time: tuple[str, str, str, str | None]

    @property
    def meal(self) -> tuple[str, int]:
        return self.day, self.meal_index


def fixed_time(slot):
    return slot.date or slot.day_of_week, slot.start_time, slot.end_time, slot.end_day_of_week


def identify_meal_collision(
    conflict: ConflictSignal, target: ExpertResult | None,
    evidences: dict[str, EvidenceItem], profile: UserHealthProfile,
) -> MealCollision | None:
    if (conflict.code != ConflictCode.SCHEDULE_COLLISION or target is None
            or conflict.target_expert != target.expert_id
            or not isinstance(target.structured_artifact, NutritionArtifact)):
        return None
    menu_id = re.escape(target.artifact_id)
    meals = set()
    fixed = set()
    for eid in conflict.evidence_ids:
        evidence = evidences.get(eid)
        if evidence is None:
            return None
        ref = evidence.source_ref
        if evidence.source_type == "USER_INPUT":
            slot = re.fullmatch(r"(?:profile|UserHealthProfile)\.fixed_schedule\[([0-9]{1,9})\]", ref)
            if slot:
                fixed.add(int(slot[1]))
        elif evidence.source_type in {"AGENT_CLAIM", "TOOL_CALC"}:
            path = re.fullmatch(
                rf"{menu_id}(?:\.structured_artifact)?\.daily_plans\.(\d{{4}}-\d{{2}}-\d{{2}})\.meals\[([0-9]{{1,9}})\]", ref)
            path = path or re.fullmatch(
                rf"nutritionist:{menu_id}:(\d{{4}}-\d{{2}}-\d{{2}}):meals\[([0-9]{{1,9}})\]", ref)
            if path:
                meals.add((path[1], int(path[2])))
    if len(meals) != 1 or len(fixed) != 1:
        return None
    day, index = meals.pop()
    slot = fixed.pop()
    day_plan = target.structured_artifact.daily_plans.get(day)
    if day_plan is None or index >= len(day_plan.meals) or slot >= len(profile.fixed_schedule):
        return None
    fixed_slot = profile.fixed_schedule[slot]
    meal = day_plan.meals[index]
    first = conflict.description.splitlines()[0]
    if first.startswith("【餐次定位"):
        locator = re.fullmatch(
            r"【餐次定位】\s*(\d{4}-\d{2}-\d{2}) meals\[([0-9]{1,9})\] (\d\d:\d\d)–(\d\d:\d\d)"
            r" 【固定安排】fixed_schedule\[([0-9]{1,9})\] .* (Mon|Tue|Wed|Thu|Fri|Sat|Sun) "
            r"(\d\d:\d\d)–(\d\d:\d\d)", first)
        if not locator or locator.groups() != (
                day, str(index), meal.start_time, meal.end_time, str(slot),
                fixed_slot.day_of_week, fixed_slot.start_time, fixed_slot.end_time):
            return None
    return MealCollision(day, index, slot, fixed_time(fixed_slot))
