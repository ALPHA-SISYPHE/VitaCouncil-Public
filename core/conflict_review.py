"""Use checkable facts from the current artifacts to review a revision."""

import math
import re
from datetime import date

from core.conflict_identity import MealCollision, fixed_time, identify_meal_collision
from core.verification import has_catalog_support
from tools.activity_timing import meal_conflicts, meal_is_locked, timing_issues
from core.schemas import ConflictCode, ConflictSignal, ExpertResult, FitnessArtifact, NutritionArtifact, UserHealthProfile

_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_DATE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")


def _minutes(value: str) -> int:
    hours, minutes = map(int, value.split(":"))
    return 60 * hours + minutes


def _windows(slots, days):
    """按日历定位。固定周程计入首日前一天可能延续到首日的部分。"""
    lo, hi = (date.fromisoformat(day).toordinal() for day in (min(days), max(days)))
    for index, slot in enumerate(slots):
        if slot.date:
            starts = [date.fromisoformat(slot.date).toordinal()]
        else:
            source = lo - 1
            first = source + (_WEEKDAYS.index(slot.day_of_week) - (source - 1)) % 7
            starts = range(first, hi + 1, 7)
        for ordinal in starts:
            base = ordinal * 1440
            yield index, (base + _minutes(slot.start_time),
                          base + _minutes(slot.end_time) + (1440 if slot.end_day_of_week else 0))


def _overlaps(window: tuple[int, int], other: tuple[int, int]) -> bool:
    return max(window[0], other[0]) < min(window[1], other[1])


def _meal_windows(artifact: NutritionArtifact, days: set[str]) -> list[tuple[int, int]]:
    result = []
    for day in days:
        base = date.fromisoformat(day).toordinal() * 1440
        result.extend((base + _minutes(meal.start_time), base + _minutes(meal.end_time))
                      for meal in artifact.daily_plans[day].meals if meal.occupies_time)
    return result


def menu_collisions(menu: NutritionArtifact, profile: UserHealthProfile, *,
                    conflict: ConflictSignal | None = None,
                    identity: MealCollision | None = None) -> set[MealCollision]:
    """普通校验仍使用半开区间，转场只适用于证据明确指向的那一餐。"""
    fixed = list(_windows(profile.fixed_schedule, menu.daily_plans))
    result = set()
    for day, plan in menu.daily_plans.items():
        base = date.fromisoformat(day).toordinal() * 1440
        for meal_index, meal in enumerate(plan.meals):
            if not meal.occupies_time:
                continue
            if identity and identity.meal == (day, meal_index) and getattr(conflict, "transition", None):
                try:
                    blocked = meal_conflicts(profile, day, meal, conflict.transition)
                except (TypeError, ValueError):
                    # 无效转场不能给餐单修订授权，也不能证明冲突已经解决。
                    return set()
                result.update(MealCollision(day, meal_index, i, fixed_time(profile.fixed_schedule[i]))
                              for i in blocked)
                continue
            window = (base + _minutes(meal.start_time), base + _minutes(meal.end_time))
            for slot_index, slot in fixed:
                if _overlaps(window, slot):
                    result.add(MealCollision(day, meal_index, slot_index,
                                             fixed_time(profile.fixed_schedule[slot_index])))
    return result


def introduces_meal_overlap(old: NutritionArtifact, new: NutritionArtifact) -> bool:
    def overlaps(menu):
        return {(day, left, right)
                for day, plan in menu.daily_plans.items()
                for left, first in enumerate(plan.meals)
                for right, second in enumerate(plan.meals[left + 1:], left + 1)
                if first.occupies_time and second.occupies_time
                and max(first.start_time, second.start_time) < min(first.end_time, second.end_time)}
    return bool(overlaps(new) - overlaps(old))


def menu_descends_from(current: ExpertResult, origin: str | None,
                       history: dict[str, ExpertResult]) -> bool:
    """只接受同一位营养师有据可查的连续版本链。"""
    while current.revised_from:
        previous = history.get(current.revised_from)
        if (previous is None or previous.expert_id != current.expert_id
                or previous.artifact_version + 1 != current.artifact_version):
            return False
        if previous.artifact_id == origin:
            return True
        current = previous
    return False


def _matched_meal(old, new, profile, identity):
    if (not 0 <= identity.fixed_index < len(profile.fixed_schedule)
            or fixed_time(profile.fixed_schedule[identity.fixed_index]) != identity.fixed_time):
        return None
    prior = old.daily_plans.get(identity.day)
    latest = new.daily_plans.get(identity.day)
    if (prior is None or latest is None or len(prior.meals) != len(latest.meals)
            or not 0 <= identity.meal_index < len(prior.meals)):
        return None
    original, meal = prior.meals[identity.meal_index], latest.meals[identity.meal_index]
    # 兼容仅含公开 Meal 字段的历史产物。没有餐名时按既有的早午晚位置核对。
    default_slot = ("breakfast", "lunch", "dinner")[identity.meal_index] if identity.meal_index < 3 else None
    if (not original.occupies_time or not meal.occupies_time
            or getattr(original, "meal_slot", default_slot) != getattr(meal, "meal_slot", default_slot)
            or meal_is_locked(prior, original) or meal_is_locked(latest, meal)):
        return None
    return meal


def current_meal_conflict(state, conflict: ConflictSignal, current: ExpertResult,
                          observer: ExpertResult | None, verified) -> ConflictSignal | None:
    """只生成当次协作的定位。保留原始报告、原始依据及冲突编号，不改写历史。"""
    profile = state.profile
    identity = state.meal_collisions.get(conflict.conflict_id)
    history = {a.artifact_id: a for a in state.artifacts}
    if (conflict.status != "OPEN" or getattr(conflict, "locked_meal", False) or not identity
            or not menu_descends_from(current, conflict.target_artifact_id, history)):
        return None
    before = history[conflict.target_artifact_id]
    meal = _matched_meal(before.structured_artifact, current.structured_artifact, profile, identity)
    if meal is None:
        return None
    day, index = identity.meal
    slot = profile.fixed_schedule[identity.fixed_index]
    try:
        issue = timing_issues(profile, day, meal, getattr(conflict, "transition", None),
                              identity.fixed_index).get(identity.fixed_index)
    except (TypeError, ValueError):
        return None
    if not issue:
        return None
    original = before.structured_artifact.daily_plans[day].meals[index]
    if ((meal.start_time, meal.end_time) == (original.start_time, original.end_time)
            and getattr(conflict, "timing_issue", issue) == issue):
        return conflict.model_copy(update={"target_artifact_id": current.artifact_id})
    support = state.artifact_support.get(current.artifact_id, ())
    evidence = {item.evidence_id: item for item in state.evidences}
    if (not has_catalog_support(current, support) or not verified(state, support, evidence=evidence)
            or not verified(state, conflict.evidence_ids, evidence=evidence)):
        return None
    # 优先引用针对当前版本的独立观察。没有新观察时只陈述原报告的复算结果。
    if observer:
        for report in observer.conflicts:
            if (report.conflict_id == conflict.conflict_id and report.target_artifact_id == current.artifact_id
                    and getattr(report, "transition", None) == getattr(conflict, "transition", None)
                    and getattr(report, "timing_issue", None) == issue
                    and verified(state, report.evidence_ids, evidence=evidence)
                    and identify_meal_collision(report, current, evidence, profile) == identity):
                return report
    label = " ".join(slot.label.splitlines())
    header = (f"【餐次定位】{day} meals[{index}] {meal.start_time}–{meal.end_time} "
              f"【固定安排】fixed_schedule[{identity.fixed_index}] {label} "
              f"{slot.day_of_week} {slot.start_time}–{slot.end_time}")
    detail = (f"重叠 {issue['short_min']} 分钟" if issue["direction"] == "overlap"
              else f"转场需 {issue['needed_min']} 分钟，现有 {issue['gap_min']} 分钟，还差 {issue['short_min']} 分钟")
    return conflict.model_copy(update={
        "target_artifact_id": current.artifact_id, "timing_issue": issue,
        "description": f"{header}\n引擎按原报告复核餐单 v{current.artifact_version}，{detail}",
    })


def confirms_resolution(conflict: ConflictSignal, before: ExpertResult | None,
                        after: ExpertResult, profile: UserHealthProfile,
                        identity: MealCollision | None = None, *, audited_budget: bool | None = None) -> bool:
    """Check the conditions this engine can verify without domain judgments."""
    if before is None:
        return False
    old, new = before.structured_artifact, after.structured_artifact
    if conflict.code == ConflictCode.BUDGET_EXCEEDED and isinstance(new, NutritionArtifact):
        return audited_budget is not False and profile.daily_budget_rmb is not None and all(
            day.budget_passed is True and day.total_cost_rmb is not None
            and day.total_cost_rmb <= profile.daily_budget_rmb
            and day.meals and all(meal.cost_rmb is not None for meal in day.meals)
            and math.isclose(day.total_cost_rmb, math.fsum(meal.cost_rmb for meal in day.meals),
                             abs_tol=0.005, rel_tol=0)
            for day in new.daily_plans.values()
        )
    if conflict.code != ConflictCode.SCHEDULE_COLLISION:
        return False
    if isinstance(old, NutritionArtifact) and isinstance(new, NutritionArtifact):
        if set(old.daily_plans) != set(new.daily_plans) or introduces_meal_overlap(old, new):
            return False
        # 时段已避开也不能以漏餐或不一致的金额换取解除。外食未定时保留未知。
        for key, day in new.daily_plans.items():
            prior_day = old.daily_plans[key]
            if len(day.meals) != len(prior_day.meals):
                return False
            if any(a.occupies_time != b.occupies_time for a, b in zip(prior_day.meals, day.meals)):
                return False
            if (getattr(prior_day, "payment_groups", []) != getattr(day, "payment_groups", [])
                    or any(a != b and meal_is_locked(prior_day, a) for a, b in zip(prior_day.meals, day.meals))):
                return False
            costs = [meal.cost_rmb for meal in day.meals]
            if any(a.cost_rmb is not None and b.cost_rmb is None
                   for a, b in zip(prior_day.meals, day.meals)):
                return False
            if day.total_cost_rmb is not None:
                if getattr(day, "payment_groups", None):
                    from tools.nutrition_delivery import bill
                    try:
                        subtotal = bill(day, profile.daily_budget_rmb)["total"]
                    except (ValueError, TypeError, KeyError):
                        return False
                else:
                    subtotal = math.fsum(costs) if None not in costs else None
                if subtotal is None or not math.isclose(day.total_cost_rmb, subtotal, abs_tol=0.005, rel_tol=0):
                    return False
                if (day.budget_passed is True and profile.daily_budget_rmb is not None
                        and day.total_cost_rmb > profile.daily_budget_rmb):
                    return False
            elif prior_day.total_cost_rmb is not None:
                return False
        if identity is not None:
            if (getattr(conflict, "locked_meal", False)
                    or _matched_meal(old, new, profile, identity) is None):
                return False
            prior = menu_collisions(old, profile, conflict=conflict, identity=identity)
            current = menu_collisions(new, profile, conflict=conflict, identity=identity)
            return identity in prior and identity not in current and not current - prior
        days = set(new.daily_plans)
        proposed = set(_DATE.findall(conflict.description.splitlines()[0]))
        focus = proposed if len(proposed) == 1 and proposed <= days else days
        old_windows = _meal_windows(old, focus)
        current_windows = _meal_windows(new, focus)
        previous_other = set(_meal_windows(old, days - focus))
        new_elsewhere = set(_meal_windows(new, days - focus)) - previous_other
    elif isinstance(old, FitnessArtifact) and isinstance(new, FitnessArtifact):
        if len(new.exercise_sessions) < len(old.exercise_sessions):
            return False
        days = set(new.daily_totals)
        if set(old.daily_totals) != days:
            return False
        old_windows = [window for _, window in _windows(old.exercise_sessions, days)]
        current_windows = [window for _, window in _windows(new.exercise_sessions, days)]
        new_elsewhere = set()
    else:
        return False
    fixed = [window for _, window in _windows(profile.fixed_schedule, days)]
    return (any(_overlaps(window, slot) for window in old_windows for slot in fixed)
            and not any(_overlaps(window, slot) for window in [*current_windows, *new_elsewhere]
                        for slot in fixed))
