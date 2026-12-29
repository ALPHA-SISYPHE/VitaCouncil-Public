"""Nutrition-owned bounded revisions; no shared state or conflict-status writes."""
from __future__ import annotations

from datetime import date, timedelta
import re

from core.schemas import ExpertId
from tools.activity_timing import meal_conflicts
from tools.meal_serving import missing_main_ingredients

_CLOCK = r"((?:[01]\d|2[0-3]):[0-5]\d)"
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def collaboration_mode(context):
    if context is None:
        return False
    targeted = any(item.target_expert == ExpertId.NUTRITIONIST for item in context.active_conflicts)
    if targeted:
        return True
    # 此标记由现有连续咨询宿主设置；群聊无此权限，不从用户文字猜授权。
    if context.memory_hints.get("allow_plan_window_change") is True:
        return False
    return ExpertId.NUTRITIONIST in context.latest_artifacts and context.round_index > 1


def current_conflicts(context):
    if context is None:
        return []
    entry = context.latest_artifacts.get(ExpertId.NUTRITIONIST)
    if entry is None:
        return []
    return [item for item in context.active_conflicts if item.status == "OPEN"
            and item.target_expert == ExpertId.NUTRITIONIST and item.target_artifact_id == entry.artifact_id]


def minutes(clock):
    if not isinstance(clock, str) or re.fullmatch(_CLOCK, clock) is None:
        raise ValueError("Time must be HH:MM")
    return int(clock[:2]) * 60 + int(clock[3:])


def window(day, start, end):
    left, right = minutes(start), minutes(end)
    if left >= right:
        raise ValueError("A meal must stay within one day with positive duration")
    base = date.fromisoformat(day).weekday() * 1440
    return base + left, base + right


def fixed_windows(profile, day):
    """保留 fixed_schedule 原索引。指定日期的安排只影响当日及跨午夜的次日。"""
    target = date.fromisoformat(day)
    result = []
    for slot in profile.fixed_schedule:
        if slot.date is not None:
            first = date.fromisoformat(slot.date)
            if target != first and not (slot.end_day_of_week and target - first == timedelta(days=1)):
                result.append(None)
                continue
        left = _DAYS.index(slot.day_of_week) * 1440 + minutes(slot.start_time)
        right = _DAYS.index(slot.day_of_week) * 1440 + minutes(slot.end_time)
        if slot.end_day_of_week is not None:
            right += 1440
        result.append((left, right))
    return result


def overlap(left, right):
    if right is None:
        return False
    return any(max(left[0], right[0] + offset) < min(left[1], right[1] + offset)
               for offset in (-10080, 0, 10080))


def locator(conflict, profile):
    """Only parse documented machine headers. Free business prose is never regex-parsed."""
    first = conflict.description.splitlines()[0]
    if first.startswith("【餐次定位"):
        pattern = r"【餐次定位】\s*(\d{4}-\d{2}-\d{2}) meals\[(\d+)\] " + _CLOCK + "–" + _CLOCK
        pattern += r" 【固定安排】fixed_schedule\[(\d+)\] .* (Mon|Tue|Wed|Thu|Fri|Sat|Sun) " + _CLOCK + "–" + _CLOCK
        match = re.fullmatch(pattern, first)
        if match is None:
            raise ValueError("Malformed machine meal locator; no fallback guessing")
        day, index, start, end, fixed_index, weekday, fixed_start, fixed_end = match.groups()
        fixed_index = int(fixed_index)
        if fixed_index >= len(profile.fixed_schedule):
            raise ValueError("fixed_schedule index is unavailable")
        slot = profile.fixed_schedule[fixed_index]
        if (weekday, fixed_start, fixed_end) != (slot.day_of_week, slot.start_time, slot.end_time):
            raise ValueError("Fixed schedule locator is stale")
        return day, int(index), start, end, fixed_index
    if first.startswith("【Mock 餐时定位"):
        match = re.fullmatch(r"【Mock 餐时定位】(\d{4}-\d{2}-\d{2}) meals\[(\d+)\] " + _CLOCK + "–" + _CLOCK, first)
        if match is None:
            raise ValueError("Malformed machine meal locator; no fallback guessing")
        day, index, start, end = match.groups()
        return day, int(index), start, end, None
    return None


def portion_edit(old, item, changes):
    """以原餐为基准，只变更指定原料。折算后仍须完整走一次目录、场景与预算复核。"""
    from math import isfinite

    if (old.meal_kind != "catalog" or old.scene != item.get("scene")
            or item.get("meal_kind", "catalog") != "catalog" or "components" in item
            or not isinstance(changes, list) or not 1 <= len(changes) <= 24):
        raise ValueError("份量修正仅限原场景的目录餐，不与整餐重填同时使用。")
    original = [part["food_id"] for part in old.components]
    revised = {}
    for change in changes:
        if (not isinstance(change, dict) or set(change) - {"food_id", "grams", "fraction", "replace_with"}
                or not isinstance(change.get("food_id"), str) or original.count(change["food_id"]) != 1
                or change["food_id"] in revised or not {"grams", "fraction", "replace_with"}.intersection(change)
                or {"grams", "fraction"} <= change.keys()):
            raise ValueError("只可更正原餐内唯一的食材。同一项用克数或原份量比例二选一。")
        key = change["food_id"]
        old_grams = old.components[original.index(key)]["grams"]
        value = change.get("grams", change.get("fraction", 1))
        if type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= (3000 if "grams" in change else 8):
            raise ValueError("请核对实际份量或比例。")
        amount = value if "grams" in change else old_grams * value
        new_id = change.get("replace_with", key)
        if not isinstance(new_id, str) or ("replace_with" in change and (amount == 0 or new_id in original)):
            raise ValueError("替代项必须是本餐尚未包含的有效食材。")
        revised[key] = dict(food_id=new_id, grams=round(amount, 3)) if amount else None
    parts = [updated for p in old.components if (updated := revised.get(p["food_id"], p)) is not None]
    if not parts or len({p["food_id"] for p in parts}) != len(parts):
        raise ValueError("调整后不能整餐为空或重复计入食材。")
    recipe = dict(getattr(old, "recipe", {}))
    remaining = {p["food_id"] for p in parts}
    if remaining != set(original) and ("actual" not in item or not remaining.issubset(original)
                                        or missing_main_ingredients(recipe.get("dish_name", ""), remaining)):
        recipe.pop("dish_name", None)
    return {**recipe, **item, "components": parts}


def apply_revision(args, profile, plan, context, *, facts, risk, sources, make_meal, check_meal, recalculate):
    if not isinstance(args.get("reason"), str) or not args["reason"].strip():
        raise ValueError("A nonempty reason is required")
    entry = context.latest_artifacts.get(ExpertId.NUTRITIONIST) if context else None
    if entry is None:
        raise ValueError("A current nutrition artifact is required for collaboration")
    ids = args.get("conflict_ids")
    if not isinstance(ids, list) or not ids or any(not isinstance(cid, str) or not cid for cid in ids) or len(ids) != len(set(ids)):
        raise ValueError("Explicit unique conflict_ids are required")
    available = {item.conflict_id: item for item in current_conflicts(context)}
    if any(cid not in available for cid in ids):
        raise ValueError("Conflict is not OPEN, not targeted to nutrition, or not for the current artifact")
    day_key, index = args.get("date"), args.get("meal_index")
    if not isinstance(day_key, str) or day_key not in plan.daily_plans or isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(plan.daily_plans[day_key].meals):
        raise ValueError("Meal date or index is not present in the current artifact")
    old = plan.daily_plans[day_key].meals[index]
    if getattr(old, "recorded", False) or any(getattr(old, "meal_slot", None) in row["meal_slots"]
                                             for row in getattr(plan.daily_plans[day_key], "payment_groups", [])):
        raise ValueError("已记录的用餐不能因日程反馈而移动或替换。")
    if not old.occupies_time:
        raise ValueError("留空餐位未占用时间，无需协作移时")
    expected = args.get("expected_start_time"), args.get("expected_end_time")
    previous_logs = plan.planning_audit.get("collaboration_revision_log", [])
    previous_change = next((row for row in reversed(previous_logs) if row["date"] == day_key and row["meal_index"] == index), None)
    fixed = fixed_windows(profile, day_key)
    old_window = window(day_key, old.start_time, old.end_time)
    located = []
    for cid in ids:
        conflict = available[cid]
        if conflict.code not in {"SCHEDULE_COLLISION", "BUDGET_EXCEEDED"}:
            raise ValueError("This conflict does not authorize a meal revision")
        position = locator(conflict, profile)
        if position is not None:
            if position[:4] != (day_key, index, *expected):
                raise ValueError("Proposed meal does not match the conflict locator")
        elif conflict.code == "SCHEDULE_COLLISION":
            # 自由反馈只提取稳定的日期/时钟记号，业务含义仍由模型提出并由现值验证。
            mentioned_dates = set(re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", conflict.description.splitlines()[0]))
            if len(mentioned_dates) == 1 and day_key not in mentioned_dates:
                raise ValueError("Proposed date differs from the feedback date")
            times = re.findall(_CLOCK, conflict.description.splitlines()[0])
            if times and not any(tuple(times[i:i + 2]) == expected for i in range(len(times) - 1)):
                raise ValueError("Expected times differ from the feedback times")
            focused = {key: day for key, day in plan.daily_plans.items() if not mentioned_dates or key in mentioned_dates}
            candidates = [(key, i) for key, day in focused.items() for i, meal in enumerate(day.meals)
                          if meal.occupies_time and any(overlap(window(key, meal.start_time, meal.end_time), item)
                                                       for item in fixed_windows(profile, key))]
            if candidates != [(day_key, index)] and previous_change is None:
                raise ValueError("Free feedback cannot identify a unique currently colliding meal")
        else:
            raise ValueError("Budget feedback lacks a checkable authorized meal locator")
        located.append((conflict, position))
    if (old.start_time, old.end_time) != expected:
        if previous_change and (previous_change["before"]["start_time"], previous_change["before"]["end_time"]) == expected and not any(
                meal_conflicts(profile, day_key, old, getattr(c, "transition", None)) for c, _ in located):
            return {"status": "unchanged", "reason": "conflict_already_removed", "changed_meals": [], "conflict_ids": ids}, plan
        raise ValueError("Expected original meal times are stale")
    schedule = any(conflict.code == "SCHEDULE_COLLISION" for conflict, _ in located)
    if schedule:
        for conflict, position in located:
            if conflict.code != "SCHEDULE_COLLISION":
                continue
            fixed_index = position[4] if position is not None else args.get("fixed_schedule_index")
            if fixed_index is not None:
                if isinstance(fixed_index, bool) or not isinstance(fixed_index, int) or not 0 <= fixed_index < len(fixed):
                    raise ValueError("Invalid fixed_schedule index")
                if not meal_conflicts(profile, day_key, old, getattr(conflict, "transition", None), fixed_index):
                    return {"status": "unchanged", "reason": "conflict_no_longer_overlaps", "changed_meals": [], "conflict_ids": ids}, plan
            elif not meal_conflicts(profile, day_key, old, getattr(conflict, "transition", None)):
                return {"status": "unchanged", "reason": "conflict_no_longer_overlaps", "changed_meals": [], "conflict_ids": ids}, plan
    if any(fact["kind"] == "lock" and fact.get("date") in (None, day_key)
           and fact.get("meal_slot") in (None, getattr(old, "meal_slot", ("breakfast", "lunch", "dinner")[index] if index < 3 else None)) for fact in facts):
        raise ValueError("The user locked this meal")
    if hasattr(old, "locked") and old.locked is True:
        raise ValueError("The user locked this meal")
    start = args.get("new_start_time", old.start_time)
    end = args.get("new_end_time", old.end_time)
    if ("new_start_time" in args) != ("new_end_time" in args):
        raise ValueError("Both new times must be supplied together")
    proposed_window = window(day_key, start, end)
    replacing = "components" in args or "scene" in args
    if not replacing and proposed_window[1] - proposed_window[0] < old_window[1] - old_window[0]:
        raise ValueError("Revision must preserve the original available meal duration")
    if schedule and (start, end) == expected:
        raise ValueError("Changing foods alone does not resolve a time conflict")
    if any(overlap(proposed_window, item) for item in fixed):
        raise ValueError("Proposed meal still overlaps a fixed schedule")
    proposed = dict(start_time=start, end_time=end, scene=args.get("scene", getattr(old, "scene", None)))
    if any(meal_conflicts(profile, day_key, proposed, c.transition) for c, _ in located
           if getattr(c, "transition", None) is not None):
        raise ValueError("该餐仍没有留足排队、准备或赶往下一地点的时间，请调整时段。")
    for i, meal in enumerate(plan.daily_plans[day_key].meals):
        if i != index and meal.occupies_time and overlap(proposed_window, window(day_key, meal.start_time, meal.end_time)):
            raise ValueError("Proposed meal overlaps another meal")
    new = old.model_copy(deep=True)
    if replacing:
        if not args.get("components") or not args.get("scene"):
            raise ValueError("Replacement requires components and scene")
        if any(not getattr(meal, "components", None) or not getattr(meal, "nutrition", None) for meal in plan.daily_plans[day_key].meals):
            raise ValueError("Missing component details prevent an independent full-day replacement calculation; time-only remains available")
        slot = getattr(old, "meal_slot", ("breakfast", "lunch", "dinner")[index])
        item = {"date": day_key, "meal_slot": slot, "scene": args["scene"], "components": args["components"], "start_time": start, "end_time": end}
        if "preparation" in args:
            item["preparation"] = args["preparation"]
        excluded = check_meal(item, facts, risk)
        new = make_meal(item, excluded, sources)
    else:
        slot = getattr(old, "meal_slot", ("breakfast", "lunch", "dinner")[index] if index < 3 else None)
        check_meal({"date": day_key, "meal_slot": slot, "scene": getattr(old, "scene", None),
                    "meal_kind": "public", "start_time": start, "end_time": end}, facts, risk)
        new.start_time, new.end_time = start, end
    before, after = old.model_dump(mode="json"), new.model_dump(mode="json")
    if before == after:
        return {"status": "unchanged", "changed_meals": [], "conflict_ids": ids}, plan
    candidate = plan.model_copy(deep=True)
    candidate.daily_plans[day_key].meals[index] = new
    if replacing:
        for i, meal in enumerate(candidate.daily_plans[day_key].meals):
            item = {"date": day_key, "meal_slot": getattr(meal, "meal_slot", ("breakfast", "lunch", "dinner")[i]), "scene": getattr(meal, "scene", None), "components": meal.components,
                    "start_time": meal.start_time, "end_time": meal.end_time}
            check_meal(item, facts, risk)
        recalculate(candidate, {day_key})
        after = new.model_dump(mode="json")
        if any(row.get("kind") == "meal_budget_exceeded" for row in candidate.planning_audit["constraint_violations"]):
            raise ValueError("替换后餐费超过当前单餐上限。")
        if any(row.get("kind") == "combined_budget_unverified" for row in candidate.planning_audit["constraint_violations"]):
            raise ValueError("替换后两餐的合计费用未通过原有上限。")
        if candidate.daily_plans[day_key].budget_passed is False:
            raise ValueError("Replacement exceeds the unchanged daily budget")
        if any(row["date"] == day_key and row["target_passed"] is False for row in candidate.planning_audit["daily_targets"]):
            raise ValueError("Replacement cannot meet the current daily energy target")
        if any(row.get("kind") == "inventory_exceeded" for row in candidate.planning_audit["constraint_violations"]):
            raise ValueError("Replacement exceeds the remaining inventory")
    budget = candidate.planning_audit.get("daily_budget_rmb", profile.daily_budget_rmb)
    known = sum(meal.cost_rmb or 0 for meal in candidate.daily_plans[day_key].meals)
    if any(conflict.code == "BUDGET_EXCEEDED" for conflict, _ in located):
        original_known = sum(meal.cost_rmb or 0 for meal in plan.daily_plans[day_key].meals)
        if budget is None or original_known <= budget:
            raise ValueError("Budget feedback is not supported by a current overage")
        if any(meal.cost_rmb is None for meal in candidate.daily_plans[day_key].meals) or known > budget:
            raise ValueError("The targeted budget conflict remains unresolved")
    delta = {"date": day_key, "meal_index": index, "conflict_ids": ids, "before": before, "after": after,
             "reason": args["reason"], "observed_artifact_id": entry.artifact_id, "observed_artifact_version": entry.artifact_version,
             "recalculated_day": replacing, "cost_change_rmb": round(new.cost_rmb - old.cost_rmb, 2) if new.cost_rmb is not None and old.cost_rmb is not None else None}
    candidate.planning_audit.setdefault("collaboration_revision_log", []).append(delta)
    if candidate.planning_audit.get("revision_input_artifact_id") != entry.artifact_id:
        candidate.planning_audit["changed_meals"] = []
        candidate.planning_audit["changed_dates"] = []
    candidate.planning_audit["revision_input_artifact_id"] = entry.artifact_id
    candidate.planning_audit.setdefault("changed_meals", []).append(delta)
    candidate.planning_audit["changed_dates"] = sorted(set(candidate.planning_audit.get("changed_dates", []) + [day_key]))
    return {"status": "revised", "changed_meals": [delta], "conflict_ids": ids,
            "daily_costs": [row for row in candidate.planning_audit.get("daily_costs", []) if row["date"] == day_key]}, candidate
