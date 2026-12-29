"""由营养师提出可替换的食材，按实际日历组合、排序和核算。此模块不解析对话。"""
from __future__ import annotations

from calendar import monthrange
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import product
from math import prod

from tools.meal_revision import fixed_windows, minutes, overlap, window
from tools.nutrition_tools import calculate_components, load_foods, excluded_foods
from tools.nutrition_delivery import slot_limit

SLOTS = ("breakfast", "lunch", "dinner")
TIMES = {"breakfast": ("07:30", "08:00"), "lunch": ("12:00", "12:30"), "dinner": ("18:30", "19:00")}
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MAX_DAYS = 366
MAX_VARIANTS = 256
# 只提示限制性份量风险。NICE NG246 §1.16.8–12 的成人低能量范围上沿，
# 不能据此推定个人需求，也不据此替用户生成目标或强制增减食材。
LOW_ENERGY_REVIEW_KCAL = 1200


def portion_review(days):
    """只有完整、全目录的三餐才能作此提醒。部分餐次和外食未提供全天合计。"""
    return any(
        day.total_intake_kcal is not None and day.total_intake_kcal <= LOW_ENERGY_REVIEW_KCAL
        and len(day.meals) == 3 and all(getattr(meal, "meal_kind", "catalog") == "catalog" for meal in day.meals)
        for day in days
    )


PORTION_NOTICE = "有的日期三餐所列能量偏低。份量仅作搭配示例，请先核对个人需要，勿按此长期限量进食。"


def period_fields(meal, component, obj):
    """复用目录餐字段。groups 的每一组只取一项，各组之间可以自由组合。"""
    groups = {"type": "array", "minItems": 1, "maxItems": 12,
              "items": {"type": "array", "minItems": 1, "maxItems": 12, "items": component},
              "description": "逐组各取一种，想固定的食材单独成组。每组元素均为 food_id、grams 对象。"}
    row = obj({**{key: meal[key] for key in ("meal_slot", "scene", "start_time", "end_time",
                                                "meal_kind", "components", "label", "preparation", "dish_name")},
               "weekdays": {"type": "array", "uniqueItems": True, "minItems": 1,
                            "items": {"type": "string", "enum": list(WEEKDAYS)}},
               "groups": groups}, ("meal_slot", "scene"))
    return {
        "start_date": meal["date"], "period_days": {"type": "integer", "minimum": 1, "maximum": MAX_DAYS},
        "calendar_months": {"type": "integer", "minimum": 1, "maximum": 12},
        "meal_slots": {"type": "array", "items": meal["meal_slot"], "minItems": 1, "uniqueItems": True},
        "rotation": {"type": "array", "minItems": 1, "maxItems": 32, "items": row,
                     "description": "按餐次给可选食材 groups，或以 components 给出一个完整搭配。可给多套。指定 weekdays 的行覆盖该餐的通用行。日期特例另写入 meals。"},
        "inventory": {"type": "array", "items": component, "minItems": 1, "maxItems": 64,
                      "description": "用户希望用手头余料做饭时填写，含首次居家单餐。只列明确已有食材的可用克数上限，个数可换算。按目录估值，非新增支出。"},
        "repeat_quote": {"type": "string", "minLength": 1, "maxLength": 400,
                         "description": "仅当用户明确指定长期重复相同搭配时，附原话。"},
    }


def calendar_month_days(start: str, months: int) -> int:
    """给定 ISO 首日，计算到第 N 月对应日或月末（右开）的自然天数。"""
    if type(months) is not int or not 1 <= months <= 12:
        raise ValueError("calendar_months 范围为 1–12。")
    first = date.fromisoformat(start)
    year, index = divmod(first.month - 1 + months, 12)
    year += first.year
    month = index + 1
    return (date(year, month, min(first.day, monthrange(year, month)[1])) - first).days


def period_window(args, profile, current, flexible):
    """自然月以对应日为右开端点。尾月没有相同日号时取其最后一天。"""
    start = args.get("start_date", min(current))
    if not isinstance(start, str) or date.fromisoformat(start).isoformat() != start:
        raise ValueError("start_date 需要 YYYY-MM-DD。")
    if not flexible and start != min(current):
        raise ValueError(f"当前窗口从 {min(current)} 开始，不能更改首日。")
    first = date.fromisoformat(start)
    months = args.get("calendar_months")
    count = args.get("period_days")
    fixed = getattr(profile, "plan_days", None)
    if months is not None:
        if count is not None or type(months) is not int or not 1 <= months <= 12:
            raise ValueError("按月规划请只给 calendar_months，范围 1–12。")
        count = calendar_month_days(start, months)
    if count is None:
        count = fixed
    if count is None:
        raise ValueError("需要明确周期。请填写 period_days 或 calendar_months，未指定时请声明 choose_period。")
    if type(count) is not int or not 1 <= count <= MAX_DAYS:
        raise ValueError("period_days 需要 1–366 的整数。")
    if fixed and count != fixed:
        raise ValueError(f"当前已选周期为 {fixed} 天，请按此范围提交。")
    if first.toordinal() + count - 1 > date.max.toordinal():
        raise ValueError("结束日期超出允许范围。")
    slots = args.get("meal_slots", list(SLOTS))
    if (not isinstance(slots, list) or not slots or any(slot not in SLOTS for slot in slots)
            or len(set(slots)) != len(slots)):
        raise ValueError("meal_slots 需要不重复的早餐、午餐或晚餐标识。")
    days = [(first + timedelta(days=i)).isoformat() for i in range(count)]
    return days, [slot for slot in SLOTS if slot in slots]


def _clock(value):
    return f"{value // 60:02d}:{value % 60:02d}"


def scene_permitted(fact, scene, day, slot, facts):
    """An explicit one-meal exception only covers the previously checked scene rule."""
    if scene in fact["allowed_scenes"]:
        return True
    return any(
        row["kind"] == "scene_exception" and row.get("date") == day and row.get("meal_slot") == slot
        and row.get("allowed_scenes") == [scene]
        and row.get("scene_rules", {}).get(fact["constraint_id"]) == scene_rule(fact)
        for row in facts
    )


def scene_rule(fact):
    return {key: fact.get(key) for key in (
        "date", "meal_slot", "allowed_scenes", "available_start_time", "available_end_time", "quote", "source_index"
    )}


def _schedule(item, day, slot, active, busy, reserved=()):
    """明确餐时只核验。未指定时，优先在通常餐时附近找到不冲突的可用半小时。"""
    start, end = TIMES[slot]
    if ("start_time" in item) != ("end_time" in item):
        raise ValueError("请同时提供餐次起止时间。")
    preferred = minutes(item.get("start_time", start))
    duration = minutes(item.get("end_time", end)) - preferred
    if duration <= 0:
        raise ValueError("餐次结束时间须晚于开始时间。")
    left, right = max(0, preferred - 120), min(1439 - duration, preferred + 120)
    for fact in active:
        if fact["kind"] == "scene":
            if not scene_permitted(fact, item["scene"], day, slot, active):
                return None
            if "available_start_time" in fact:
                left = max(left, minutes(fact["available_start_time"]))
                right = min(right, minutes(fact["available_end_time"]) - duration)
    options = {preferred}
    if "start_time" not in item:
        options.update(range(left, right + 1, 15))
        options.add(right)
        if reserved:
            # 在可用时间内优先留出准备和赶场的余量。估计值仅排序，不覆盖用户指定餐时。
            from tools.activity_timing import meal_transition
            rule = meal_transition(item)
            if rule:
                before, after = rule["before_min"], rule["after_min"]
                base = date.fromisoformat(day).weekday() * 1440
                for block in reserved:
                    options.update((block[0] - base - duration - after, block[1] - base + before))
                clear = {t for t in options if left <= t <= right and not any(
                    overlap((base + t - before, base + t + duration + after), block) for block in reserved)
                    and not any(overlap((base + t, base + t + duration), block) for block in busy)}
                if clear:
                    options = clear
    for pos in sorted(options, key=lambda t: (abs(t - preferred), t)):
        if not left <= pos <= right:
            continue
        span = _clock(pos), _clock(pos + duration)
        if item.get("meal_kind") != "skipped" and any(overlap(window(day, *span), other) for other in busy):
            continue
        return span
    return None


@dataclass(frozen=True)
class _Option:
    row: dict
    foods: tuple
    cost: float | None
    kcal: float | None
    stock: tuple
    interval: tuple
    score: float


def _groups(row, components, foods):
    if "groups" in row and "components" in row:
        raise ValueError("轮换行的 groups 与 components 只能选一种。")
    if row.get("meal_kind", "catalog") != "catalog":
        if row.get("groups") or row.get("components"):
            raise ValueError("外食与留空行不能混入目录食材。")
        return ()
    groups = row.get("groups")
    if groups is None:
        groups = [[part] for part in components(row.get("components"))]
    if not isinstance(groups, list) or not 1 <= len(groups) <= 12:
        raise ValueError("每个轮换行需要 1–12 个食材组。")
    groups = [components(group) for group in groups]
    if prod(len(group) for group in groups) > MAX_VARIANTS:
        raise ValueError(f"每行实际组合限 {MAX_VARIANTS} 种，请拆分为几套相近的搭配。")
    return [[part for part in group if row["scene"] in foods[part["food_id"]]["available_scenes"]]
            for group in groups]


def _stock(parts, row, inventory):
    if row["scene"] != "home" or not inventory:
        return ()
    return tuple((p["food_id"], p["grams"]) for p in parts if p["food_id"] in inventory)


def _enough(options, remaining):
    used = Counter()
    for option in options:
        for key, grams in option.stock:
            used[key] += grams
            if used[key] > remaining[key] + 1e-6:
                return False
    return True


def _shortlist(options):
    """保留多样性优先候选、便宜候选和能量两端。有限候选无解时不宣称全局无解。"""
    if len(options) <= 12:
        return options
    by_price = sorted(options, key=lambda o: o.cost if o.cost is not None else float("inf"))
    by_energy = sorted(options, key=lambda o: o.kcal or 0)
    picks = sorted(options, key=lambda o: o.score)[:8] + by_price[:2] + [by_energy[0], by_energy[-1]]
    return list({id(option): option for option in picks}.values())


def _day_choice(pools, remaining, budget, target, energy_range):
    """对每一天比较候选。先过滤硬约束，再比较目标、饮食偏好和近期重复程度。"""
    best = selected = None
    for options in product(*pools):
        if remaining and not _enough(options, remaining):
            continue
        spans = [opt.interval for opt in options if opt.row.get("meal_kind") != "skipped"]
        if any(start < previous_end for (_, previous_end), (start, _) in zip(spans, spans[1:])):
            continue
        cost = round(sum(o.cost or 0 for o in options), 2)
        excess = round(max(0, cost - budget), 2) if budget is not None else 0
        target_miss = deviation = 0
        if len(options) == 3 and all(o.kcal is not None for o in options):
            kcal = round(sum(o.kcal for o in options), 2)
            if target:
                deviation = abs(kcal - target) / target
                target_miss = max(0, deviation - .05)
            elif energy_range:
                low, high = energy_range
                deviation = max(0, low - kcal, kcal - high) / low
            elif kcal <= LOW_ENERGY_REVIEW_KCAL and all(o.row.get("meal_kind", "catalog") == "catalog" for o in options):
                # 在预算和限制内优先选择没有低能量提示的候选，保留原定份量。
                deviation = (LOW_ENERGY_REVIEW_KCAL - kcal) / LOW_ENERGY_REVIEW_KCAL
        diversity = sum(o.score for o in options)
        if len(options) > 1:
            # 同日各餐尽量不重复组合，允许多次使用同种主食、调料。
            all_foods = [key for opt in options for key in opt.foods]
            diversity += .75 * (len(all_foods) - len(set(all_foods)))
        rank = (excess, target_miss, diversity + deviation * 10, cost)
        if best is None or rank < best:
            selected, best = options, rank
    return selected


def compose_period(args, profile, plan, slots, facts, risk, budget, sources, *,
                   components, make_meal, applies):
    """只从模型本轮给定的实物与份量组装。输入、原有约束和旧餐单均不原地修改。"""
    from random import Random

    days = sorted(plan.daily_plans)
    overrides = {}
    for meal in args.get("meals", []):
        pair = (meal.get("date"), meal.get("meal_slot"))
        if pair[0] not in plan.daily_plans or pair[1] not in slots or pair in overrides:
            raise ValueError("日期特例必须对应范围内唯一的日期和餐次。")
        overrides[pair] = meal

    foods = load_foods()
    rows = defaultdict(list)
    for index, row in enumerate(args.get("rotation", [])):
        slot = row.get("meal_slot")
        if slot not in slots:
            raise ValueError(f"rotation[{index}] 的餐次不在 meal_slots 内。")
        weekdays = row.get("weekdays", [])
        if any(day not in WEEKDAYS for day in weekdays):
            raise ValueError("weekdays 应使用 Mon 至 Sun 的星期标识。")
        groups = _groups(row, components, foods)
        variants = []
        for parts in product(*groups):
            item = {key: value for key, value in row.items() if key not in {"weekdays", "groups"}}
            if parts:
                ids = tuple(sorted(p["food_id"] for p in parts))
                if len(ids) != len(set(ids)):
                    continue
                item["components"] = list(parts)
                data = calculate_components(list(parts), row["scene"], foods)
                variants.append((item, ids, data["cost_rmb"], data["energy_kcal"]))
            else:
                variants.append((item, (), None, None))
        for weekday in weekdays or [None]:
            rows[slot, weekday].append((row, variants))

    inventory = components(args["inventory"]) if args.get("inventory") else []
    remaining = {part["food_id"]: part["grams"] for part in inventory}
    if len(remaining) != len(inventory):
        raise ValueError("库存的每种食材只能给一个克数上限。")
    history = {slot: [] for slot in slots}
    counts = Counter()
    by_weekday = Counter()
    limited = set(risk.get("limited", []))
    estimate = plan.planning_audit.get("energy_estimate") or {}
    energy_range = estimate.get("conditional_range_kcal_per_day")
    meals, menu_history = [], []
    for day in days:
        current = date.fromisoformat(day)
        busy = fixed_windows(profile, day)
        reserved = [block for s, block in zip(profile.fixed_schedule, busy) if block and getattr(s, "agenda_id", None)]
        weekday = WEEKDAYS[current.weekday()]
        randomizer = Random(current.toordinal())  # 相同输入可复查，等价选择不固定为目录第一项。
        pools = []
        for slot in slots:
            active = [f for f in facts if applies(f, day, slot)]
            banned = excluded_foods(active, risk, foods)
            cap = slot_limit(active, day, slot)
            likes = {key for fact in active if fact["kind"] == "preference" for key in fact["food_ids"]}
            preferred_scenes = {scene for fact in active if fact["kind"] == "preference"
                                for scene in fact.get("allowed_scenes", [])}
            if (day, slot) in overrides:
                row = overrides[day, slot]
                meal = make_meal(row, banned, sources)
                ids = tuple(sorted(part["food_id"] for part in meal.components))
                choices = [(row, [(row, ids, meal.cost_rmb, meal.meal_kcal)])]
            else:
                choices = rows.get((slot, weekday)) or rows.get((slot, None))
            if not choices:
                raise ValueError(f"{day} {slot} 缺少餐次，请补充 rotation 或该日特例。")
            options = []
            prior = history[slot]
            for row, variants in choices:
                span = _schedule(row, day, slot, active, busy, reserved)
                if not span:
                    continue
                for item, ids, cost, kcal in variants:
                    if banned.intersection(ids):
                        continue
                    if cap is not None and cost is not None and cost > cap and not item.get("actual"):
                        continue
                    stock = _stock(item.get("components", []), item, remaining)
                    if any(grams > remaining[key] + 1e-6 for key, grams in stock):
                        continue
                    score = counts[slot, ids] * .75 + by_weekday[slot, weekday, ids] * .9
                    score += sum(weight for i, weight in ((1, 6), (2, 2), (7, 3)) if len(prior) >= i and prior[-i] == ids)
                    score += 1.5 * len(limited.intersection(ids)) - 1.25 * len(likes.intersection(ids))
                    if item["scene"] in preferred_scenes:
                        score -= 1.25
                    if stock:
                        score -= 1
                    score += randomizer.random() * .35
                    options.append(_Option(item, ids, cost, kcal, stock, span, score))
            if not options:
                occupied = "、".join(f"{s.start_time}–{s.end_time}" for s, block in zip(profile.fixed_schedule, busy) if block)
                detail = f"当日占用 {occupied}，可改用该日单独餐时。" if occupied else ""
                raise ValueError(f"{day} {slot} 没有符合忌口、库存、场景与可用时间的候选，请调整搭配或餐时。" + detail)
            pools.append(_shortlist(options))
        targets = [f["target_kcal"] for f in facts if f["kind"] == "target" and f.get("date") in (None, day)]
        spent = sum(row["amount_rmb"] for row in args.get("prior_spend", []) if row["date"] == day)
        available = max(0, round(budget - spent, 2)) if budget is not None else None
        selected = _day_choice(pools, remaining, available, targets[-1] if targets else None, energy_range)
        if not selected:
            raise ValueError(f"{day} 当前候选无法同时满足库存或餐时，请提供其他搭配。")
        for slot, option in zip(slots, selected):
            start, end = option.interval
            meals.append(dict(option.row, date=day, start_time=start, end_time=end))
            history[slot].append(option.foods)
            counts[slot, option.foods] += 1
            by_weekday[slot, weekday, option.foods] += 1
            for key, grams in option.stock:
                remaining[key] -= grams
        menu_history.append(tuple(o.foods for o in selected))

    # 不能把一张重复的周表包装成长期计划。显式用户重复授权与证据单独保留。
    if (len(days) > 7 and not args.get("repeat_quote")
            and all(menu_history[i] == menu_history[i - 7] for i in range(7, len(days)))
            and any(any(row) for row in menu_history)):
        raise ValueError("所有新增日期都与前一周相同，请为轮换食材组添加不同食材，或核实是否确实只需重复。")
    return meals, inventory
