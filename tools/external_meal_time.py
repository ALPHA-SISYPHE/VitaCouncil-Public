"""核对模型已提交的外食时段。该凭据不证明菜品、营养、费用，也不产生改餐权限。"""
from datetime import date, timedelta
import re

from tools.activity_timing import _DAY, _DURATION, _applies_to_day, _duration_minutes
from tools.meal_revision import fixed_windows, minutes, overlap, window
from tools.quoted_numbers import literal_value


LABEL = "外部餐食（详情未知）"
_SLOT = {"breakfast": "早", "lunch": "午", "dinner": "晚"}
_CLAUSE = re.compile(r"[，。；！？,;!?\n]")
_OUTSIDE = re.compile(r"盒饭|便当|外卖|外食|外带|配餐|团餐|工作餐|食堂|餐厅|餐馆|送餐|取餐|拿到饭|领饭|领餐")
_FOOD = re.compile(r"[早午晚中][饭餐]|用餐|吃饭|开饭|进餐|就餐|打饭|拿饭|取饭|送到|送来")
_EATING = re.compile(r"吃|用餐|就餐|进餐")
_UNCERTAIN = re.compile(r"如果|假如|假设|例如|比如|大约|差不多|左右|可能|也许|大概|据说|朋友|同事|家人|他人|别人|"
                        r"取消(?:了)?(?:这|该|当天|[早午晚])?(?:顿|餐|饭|[，。；,;]|$)|不吃(?:了|饭|[早午晚])|"
                        r"不再用餐|改到|作废|说错|只问|仅咨询|(?:没有要|不必|不要|别)(?:给我)?(?:排|安排|制订|写入)")
_BETWEEN = re.compile(r"(?:到|至|[-–—~～])")
_DAYS = re.compile(r"([一二两三四五六七\d]+)天")


def _span(raw):
    """一个明确用餐区间，或拿到饭的时间与紧邻的用餐时长。其他活动的分钟数不得借用。"""
    from core.profile_extract import _CLOCK, _clock_pair

    if not _OUTSIDE.search(raw) or _UNCERTAIN.search(raw):
        return None
    clauses = _CLAUSE.split(raw)
    spans = []
    for index, clause in enumerate(clauses):
        if not (_OUTSIDE.search(clause) or _FOOD.search(clause)):
            continue
        if re.search(r"饭[前后]|餐[前后]|前一天|之前|之后|不是|不用|不在|不想|不需要|别按|不要按|最早|最晚|大概", clause):
            continue
        # 只规范明确的点、分写法，再以共享的时刻核验器检查原文中的数值。
        text = re.sub(r"(?<!\d)(\d{1,2})点(\d{2})(?![\d分])", r"\1:\2", clause)
        clocks = list(_CLOCK.finditer(text))
        if not clocks:
            continue
        if len(clocks) == 2 and _BETWEEN.fullmatch(text[clocks[0].end():clocks[1].start()]):
            pair = _clock_pair(text)
            if not pair or not (_EATING.search(text) or re.search("[早午晚][餐饭]", text)):
                return None
            start, end = pair[1]
            spans.append((start, end))
        elif len(clocks) == 1:
            pair = _clock_pair(text + "，" + clocks[0][0])
            if not pair:
                return None
            start = pair[1][0]
            tail = text[clocks[0].end():]
            if not _DURATION.search(tail) and index + 1 < len(clauses):
                tail = clauses[index + 1]
            durations = list(_DURATION.finditer(tail))
            if (len(durations) != 1 or not _EATING.search(tail) or
                    re.search(r"餐[前后]|饭[前后]|走|等|路上|排队|运动|跑|之前|之后|不是|不用|不要|不够|至少|以内|最多", tail)):
                return None
            duration = _duration_minutes(durations[0])
            if not duration or duration > 180:
                return None
            end = minutes(start) + int(duration)
            spans.append((start, f"{end // 60:02}:{end % 60:02}"))
        else:
            return None
    return spans[0] if len(spans) == 1 else None


def _scope(profile, days, slot, span, today):
    if (not profile.plan_days or len(days) != profile.plan_days or not profile.plan_start_date
            or days != [(date.fromisoformat(profile.plan_start_date) + timedelta(days=i)).isoformat()
                        for i in range(len(days))]):
        return False
    raw = re.sub(r"\s+", "", profile.raw_text)
    if _span(raw) != span or slot not in _SLOT:
        return False
    named = set(re.findall(r"([早午晚])[饭餐]", raw))
    if named and named != {_SLOT[slot]}:
        return False
    if not named:
        hour = minutes(span[0]) // 60
        if not {"breakfast": 5 <= hour < 10, "lunch": 11 <= hour < 15,
                "dinner": 17 <= hour < 22}[slot]:
            return False
    from core.profile_extract import _ONCE, _schedule_date
    once = _ONCE.findall(raw)
    if once:
        anchor = ((profile.entry_provenance or {}).get("calendar") or {}).get("anchor") or today
        if (len(once) != 1 or len(days) != 1 or not anchor
                or _schedule_date(once[0], date.fromisoformat(anchor)).isoformat() != days[0]):
            return False
    markers = list(_DAY.finditer(raw))
    labels = [m[0] for m in markers]
    if labels and (any(not any(_applies_to_day([label], day) for day in days) for label in labels)
                   or any(not any(_applies_to_day([label], day) for label in labels) for day in days)):
        return False
    for left, right in zip(markers, markers[1:]):
        if (left[0][0].isdigit() != right[0][0].isdigit()
                and re.fullmatch(r"[（(]?", raw[left.end():right.start()])
                and not any(_applies_to_day([left[0], right[0]], day) for day in days)):
            return False
    counts = _DAYS.findall(raw)
    if any(literal_value(n) != len(days) for n in counts):
        return False
    return len(days) == 1 or bool(labels or counts)


def receipt(profile, plan, args, context):
    """仅回放本轮逐餐或轮换提案。不能把自动排出的默认餐时当成用户给出的时段。"""
    audit = plan.planning_audit
    if (not context or not isinstance(args, dict) or not plan.daily_plans
            or audit.get("scope") != "model_composed" or audit.get("validation_status") != "unverified"
            or audit.get("budget_passed") is not None or audit.get("daily_budget_rmb") is not None
            or audit.get("complete") is not False or audit.get("verified") is not False
            or not audit.get("publishable") or any(audit.get(k) for k in (
                "based_on", "unresolved_constraints", "uncommitted_constraint_update", "constraint_violations",
                "planning_limit", "standalone_meals", "inventory", "memory_bindings"))
            or any(row.get("kind") not in {"lock", "scene", "preference"} for row in audit.get("constraint_facts", []))):
        return None
    hints = context.memory_hints
    assignment = hints.get("team_assignment") or {}
    if (assignment.get("ask_only") or assignment.get("review_only") or context.active_conflicts
            or context.quarantined_claims or (hints.get("follow_up_meal_basis") or {}).get("meals")):
        return None
    from agents.medical_common import user_sources
    source = audit.get("source_reference") or {}
    quote, index = source.get("quote"), source.get("source_index")
    sources = user_sources(profile, hints.get("conversation_history"))
    if (not quote or quote != args.get("authorization_quote") or type(index) is not int
            or not 0 <= index < len(sources) or quote not in sources[index] or sources[index] not in profile.raw_text):
        return None
    days = list(plan.daily_plans)
    slots = audit.get("meal_slots") or []
    if len(slots) != 1 or len(plan.daily_plans[days[0]].meals) != 1:
        return None
    first = plan.daily_plans[days[0]].meals[0]
    span = first.start_time, first.end_time
    try:
        valid = _scope(profile, days, slots[0], span, hints.get("calendar_today"))
    except (ValueError, KeyError, TypeError, OverflowError):
        return None
    if not valid:
        return None
    proposed = [*(args.get("rotation") or []), *(args.get("meals") or [])]
    if (not proposed or not args.get("rotation") and sorted(r.get("date") for r in proposed) != days
            or any((r.get("start_time"), r.get("end_time")) != span
                   or r.get("meal_slot") != slots[0] or r.get("meal_kind") != "external" for r in proposed)):
        return None
    for day, entry in plan.daily_plans.items():
        if (len(entry.meals) != 1 or getattr(entry, "payment_groups", None)
                or any(getattr(entry, k, None) is not None for k in (
                    "daily_target_kcal", "baseline_tdee_kcal", "total_intake_kcal", "total_cost_rmb",
                    "total_purine_mg", "budget_passed", "macros_g"))):
            return None
        meal, = entry.meals
        if (meal.date != day or meal.meal_slot != slots[0] or meal.meal_kind != "external"
                or meal.scene not in {"external", "takeaway", "canteen", "banquet", "convenience"}
                or meal.recorded is not False or meal.cost_rmb is not None or meal.meal_kcal is not None
                or meal.components or meal.price_type != "unknown" or (meal.start_time, meal.end_time) != span
                or any(overlap(window(day, *span), busy) for busy in fixed_windows(profile, day))):
            return None
    return dict(dates=days, meal_slot=slots[0], start_time=span[0], end_time=span[1], source_index=index)


def replay(profile, plan, context):
    audit = plan.planning_audit
    writes = [event for event in audit.get("tool_trace", []) if event.get("kind") == "tool_call"
              and event.get("tool") in {"calculate_meal_or_plan", "apply_scoped_meal_revision"}]
    if (not writes or writes[-1]["tool"] != "calculate_meal_or_plan"
            or writes[-1]["result"].get("status") != "calculated"
            or any(meal.foods != [LABEL] for day in plan.daily_plans.values() for meal in day.meals)):
        return None
    checked = receipt(profile, plan, writes[-1]["arguments"], context)
    return checked if checked and checked == audit.get("meal_timing") == writes[-1]["result"].get("meal_timing") else None
