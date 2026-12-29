"""核对只读答复中的日期、餐次和费用。凭据不进入排餐或修改授权。"""
from __future__ import annotations

from datetime import date
import hashlib
import json
import math
import re

from tools.meal_serving import ingredient_references
from tools.nutrition_delivery import matches_amount, slot_limit
from tools.nutrition_period import SLOTS
from tools.nutrition_tools import calculate_components, load_foods
from tools.quoted_numbers import literal_value


def menu_origin(profile, basis):
    """关联同一用户、版本和原始用量。只在内部续轮资料中保存摘要。"""
    data = {k: v for k, v in basis.items() if k != "consultation_origin"}
    return hashlib.sha256(json.dumps([profile.user_id, data], ensure_ascii=False, sort_keys=True,
                                     allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def _priced(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def eligible_menu(audit):
    return (audit.get("validation_status") == "passed"
            and all(audit.get(k) is True for k in ("verified", "complete", "publishable", "delivery_verified"))
            and audit.get("budget_passed") is not False
            and not any(audit.get(k) for k in ("constraint_violations", "unresolved_constraints",
                        "uncommitted_constraint_update", "planning_limit", "standalone_meals", "warnings"))
            and not any(row.get("review_required") for row in audit.get("constraint_facts", [])))


def replayed_menu(profile, context, plan, *, restored):
    """只认当轮从正式用量重建并逐日重算的餐单。历史展示只用于交叉核对。"""
    hints = context.memory_hints
    prior = hints.get("previous_published_turn") or {}
    basis = hints.get("follow_up_meal_basis") or {}
    visible = prior.get("meals")
    audit = plan.planning_audit
    if (not restored or not isinstance(visible, dict) or not visible
            or context.active_conflicts or context.stale_judgment_ids or context.quarantined_claims
            or any(prior.get(k) for k in ("archived_window", "meal_status", "stopped_reference"))
            or not prior.get("session_id") or basis.get("session_id") != prior["session_id"]
            or basis.get("consultation_origin") != menu_origin(profile, basis)
            or audit.get("based_on") != {k: basis[k] for k in ("session_id", "artifact_id", "artifact_version")}
            or audit.get("scope") != "published_menu_recheck" or audit.get("turn_outcome") != "answer_only"
            or audit.get("changed_meals") or audit.get("changed_dates") or not eligible_menu(audit)
            or audit.get("memory_bindings", {}) != basis.get("memory_bindings", {})
            or profile.plan_start_date != min(plan.daily_plans)
            or profile.plan_days is not None and profile.plan_days != len(plan.daily_plans)
            or set(visible) != set(plan.daily_plans)):
        return False
    for day, entry in plan.daily_plans.items():
        published = visible[day]
        if (not isinstance(published, list) or not entry.meals or len(published) != len(entry.meals)
                or getattr(entry, "payment_groups", None) or not _priced(entry.total_cost_rmb)):
            return False
        for shown, meal in zip(published, entry.meals):
            if (not isinstance(shown, dict) or shown.get("pending_time") or meal.date != day
                    or meal.meal_kind != "catalog" or meal.recorded or not _priced(meal.cost_rmb)
                    or shown.get("time") != f"{meal.start_time}–{meal.end_time}"
                    or shown.get("foods") != meal.foods or shown.get("cost_rmb") != meal.cost_rmb
                    or shown.get("meal_kcal") != meal.meal_kcal):
                return False
    return plan


_NUMBER = r"[\d零一二两三四五六七八九十百]+"
_DATE = re.compile(
    r"(?<![\d:：])(?:(?P<year>\d{4})\s*[-年/]\s*)?(?P<month>\d{1,2})\s*[-月/]\s*"
    r"(?P<day>\d{1,2})(?![\d:：])\s*[日号]?"
    r"|(?:周|星期|礼拜)(?P<weekday>[一二三四五六日天])"
    rf"|第\s*(?P<ordinal>{_NUMBER})\s*天"
    r"|(?<![\d:：月])(?P<bare>\d{1,2})\s*[日号]")
_SLOT = re.compile(r"[早午晚][餐饭]")
_SLOT_KEYS = dict(zip("早午晚", SLOTS))
_CLOCK = re.compile(r"(?<!\d)([01]?\d|2[0-3])[:：]([0-5]\d)(?!\d)")
_DAY_TOTAL = re.compile(r"全天|当天|当日|本日|这天|一日|日合计|三餐(?:共|合计)|一天(?:共|合计)")
_PERIOD_TOTAL = re.compile(rf"(?:(?P<count>{_NUMBER})\s*天|全程|全部日期|整个?周期|这几天|全周|一周)"
                           r"[^，。；\n]{0,10}(?:共|总计|合计|总额|总价|总费用|总餐费)")
_TRIAL = re.compile(r"试算|假如|假设|如果|要是|若(?:把|换|改)|假定|模拟")
_COMMITTED = re.compile(r"已(?:经)?(?:改|替换|换|更新|写入|调整)")
_ORIGINAL = re.compile(r"(?:当前|原|正式)(?:餐单|计划|方案)(?:中|上|的)?(?:预计|约|费用|价格|餐费|总计|共)")
_OTHER = re.compile(r"我(?:的)?(?:爸|妈|朋友|同事|同学|室友)|替别人|帮别人|代问|他人")
_UNBOUND = re.compile(r"室友|朋友|同事|同学|家人|他人|别人|候选|备选|草稿|实付|已支付|实际花费|实时价格|已过期|已失效")


def _date_key(text, days):
    """多种日期写法须交集唯一，不能用金额或相邻日期反推星期。"""
    if re.search(r"[昨今明后][天日]|上周|上星期", text):
        raise ValueError("relative date without calendar anchor")
    matches = list(_DATE.finditer(text))
    if not matches:
        return None
    candidates = set(days)
    for match in matches:
        if match["ordinal"]:
            number = int(literal_value(match["ordinal"]))
            candidates &= {days[number - 1]} if 1 <= number <= len(days) else set()
        elif match["weekday"]:
            weekday = "一二三四五六日".index(match["weekday"].replace("天", "日"))
            candidates = {key for key in candidates if date.fromisoformat(key).weekday() == weekday}
        elif match["bare"]:
            candidates = {key for key in candidates if date.fromisoformat(key).day == int(match["bare"])}
        else:
            md = f'{int(match["month"]):02}-{int(match["day"]):02}'
            candidates = {key for key in candidates if key[5:] == md and (
                not match["year"] or key[:4] == match["year"])}
    day, = candidates
    return day


def _trial(plan, events, text):
    """只将一次成功试算绑定到它自己的餐位，已知小计须另证所有餐位均已核价。"""
    calls = [e for e in events if e.get("kind") == "tool_call" and e.get("tool") == "validate_nutrition_constraints"]
    if not calls:
        return None
    event, = calls
    result, args = event["result"], event["arguments"]
    day, slot = args["date"], args["meal_slot"]
    entry = plan.daily_plans[day]
    meal, = [m for m in entry.meals if m.meal_slot == slot]
    calc = result["calculation"]
    if (result.get("status") != "passed" or result.get("violations") or result.get("unresolved_constraints")
            or result.get("standalone_source") or not _priced(calc.get("cost_rmb"))
            or getattr(meal, "locked", False)
            or calc != calculate_components(args["components"], args.get("scene", "home"))
            or not _TRIAL.search(text) or _ORIGINAL.search(text)):
        raise ValueError("unverified trial")
    ingredients = {row["food_id"] for row in args["components"]}
    for label in re.findall(r"(?:换成|改成|替换为)([^，,。；（(\n]+)", text):
        if any(not names.intersection(ingredients) for names in ingredient_references(label, load_foods())):
            raise ValueError("trial ingredient")
    for new, old in re.findall(r"用([^，,。；\n]{1,28}?)(?:替换|换掉|代替)([^，,。；\n]+)", text):
        source = {part["food_id"]: part["grams"] for part in meal.components}
        proposed = {part["food_id"]: part["grams"] for part in args["components"]}
        for label, parts, diff in ((new, proposed, proposed.keys() - source.keys()),
                                   (old, source, source.keys() - proposed.keys())):
            choices = ingredient_references(label, load_foods())
            if not choices or any(not names.intersection(diff) for names in choices):
                raise ValueError("substitution")
            if grams := re.search(r"(\d+(?:\.\d+)?)\s*(?:克|g)", label):
                item, = diff
                if float(grams[1]) != parts[item]:
                    raise ValueError("substitution portion")
        if "不变" in text and any(source[k] != proposed[k] for k in proposed.keys() & source.keys()):
            raise ValueError("other portions")
    total = None
    if {m.meal_slot for m in entry.meals} == set(SLOTS) and len(entry.meals) == len(SLOTS):
        total = round(math.fsum([calc["cost_rmb"], *(m.cost_rmb for m in entry.meals if m != meal)]), 2)
        if total != result.get("known_cost_subtotal_rmb"):
            raise ValueError("inconsistent trial total")
    return dict(date=day, meal_slot=slot, cost_rmb=calc["cost_rmb"], day_total_rmb=total)


def _trial_limit(plan, events, trial, amount):
    """试换价格和单餐上限各自回查，不能用用户问题中出现的数字代替有效事实。"""
    day, slot = trial["date"], trial["meal_slot"]
    meal, = [m for m in plan.daily_plans[day].meals if m.meal_slot == slot]
    facts = plan.planning_audit["constraint_facts"]
    result, = [e["result"] for e in events if e.get("kind") == "tool_call"
               and e["tool"] == "validate_nutrition_constraints"]
    return (trial["cost_rmb"] <= amount and meal.budget_passed is True
            and amount == meal.budget_rmb == slot_limit(facts, day, slot)
            and amount == slot_limit(result["constraint_facts"], day, slot)
            and any(f["kind"] == "budget" and f.get("meal_slot") == slot and f.get("date") in (None, day)
                    and f.get("hard_budget_rmb") == amount and matches_amount(f.get("quote"), amount)
                    for f in facts))


def _meal_description(text, meal, *, short_staple=False):
    """只将写出了实际菜品的行计入整张餐单的展示覆盖率。"""
    clocks = [f"{int(h):02}:{m}" for h, m in _CLOCK.findall(text)]
    if clocks and clocks not in ([meal.start_time], [meal.start_time, meal.end_time]):
        raise ValueError("meal time")
    order = meal.serving["order"]
    content = _SLOT.split(text)[-1].strip(" \t:：|｜。，、-￥¥")
    if re.fullmatch(r"(?:的|在家|居家|食堂|外卖|便利店|估计|估价|约|预计|花费|餐费|费用|合计|共|为|\s)*", content):
        return False
    # 同一份点单中，各食材的先后次序、阿拉伯数字和汉字写法可以不同。
    def compact(value):
        return re.sub(r"\s+", "", value).translate(str.maketrans("零一二三四五六七八九", "0123456789"))

    phrases = []
    for part in re.split("[，、,]", compact(order)):
        alternatives = {part}
        if weight := re.search(r"（熟饭(\d+克)）", part):
            name = re.split("[0-9半少约]", part, 1)[0]
            alternatives.add(name + weight[1])
            if short_staple and name in {"米饭", "糙米饭"}:
                alternatives.update({name, "配" + name})
        phrases.append(alternatives)
    present = 0
    for part in re.split("[，、,＋+]", compact(content)):
        if not part or re.fullmatch(r"(?:估计|估价|约|预计|花费|餐费|费用|合计|共|为|。)+", part):
            continue
        if part.rstrip("。") == compact(meal.serving["title"]):
            continue
        choices = next((row for row in phrases if part.rstrip("。") in row), None)
        if not choices:
            raise ValueError("meal description")
        phrases.remove(choices)
        present += 1
    return bool(present and not phrases)


def single_meal_rows(plan, text, amounts, raw):
    """单日只排一餐时，日期也可直接定位那一餐。逐行核对价格前后出现的完整菜名。"""
    days = sorted(plan.daily_plans)
    if not days or not amounts or _UNBOUND.search(text) or _COMMITTED.search(text) or _OTHER.search(raw):
        raise ValueError("unbound table")
    slot, = plan.planning_audit["meal_slots"]
    if (len(amounts) != len(days) or any(len(day.meals) != 1 or day.meals[0].meal_slot != slot
                                        for day in plan.daily_plans.values()) or _TRIAL.search(text)):
        raise ValueError("partial table")
    bound, cursor = {}, 0
    for row in text.splitlines(keepends=True):
        charges = [(a - cursor, b - cursor, v) for a, b, v in amounts if cursor <= a < cursor + len(row)]
        cursor += len(row)
        if not row.strip():
            continue
        if (any(_SLOT_KEYS[key[0]] != slot for key in _SLOT.findall(row))
                or _DAY_TOTAL.search(row) or _PERIOD_TOTAL.search(row) or _CLOCK.search(row)
                or re.search(r"预算|上限|限额|合计|小计|总计|一共|全天|每天共|实收|每人共|不超|以内", row)):
            raise ValueError("not a meal price")
        if not charges:
            if bound or not re.search(r"清单|餐单|点单|一览|明细|菜单", row):
                raise ValueError("unbound row")
            labels = list(_DATE.finditer(row))
            if labels:
                if (len(labels) != 2 or _date_key(labels[0][0], days) != days[0]
                        or _date_key(labels[1][0], days) != days[-1]
                        or not re.fullmatch(r"\s*[-–—~～至到]\s*", row[labels[0].end():labels[1].start()])):
                    raise ValueError("unbound heading")
            continue
        (start, end, amount), = charges
        day = _date_key(row[:start], days)
        if day is None or day in bound or not _priced(amount):
            raise ValueError("ambiguous day")
        meal = plan.daily_plans[day].meals[0]
        if (meal.cost_rmb != amount or meal.meal_kind != "catalog" or meal.recorded
                or re.match(r"\s*(?:\d|[零一二三四五六七八九十]+[角毛分])", row[end:])):
            raise ValueError("meal price")
        left = _DATE.sub("", row[:start])
        left = _SLOT.sub("", left)
        left = re.sub(r"（\s*）|\(\s*\)", "", left).strip(" \t|｜:：、-")
        left = re.sub(r"(?:估价|估计|预计|约|价格|餐费|元|¥|￥)+$", "", left).strip("，,。")
        right = row[end:].strip(" \r\n\t:：|｜。，,")
        if bool(left) == bool(right) or not _meal_description(left or right, meal, short_staple=True):
            raise ValueError("incomplete order")
        bound[day] = dict(date=day, meal_slot=slot, cost_rmb=amount)
    if set(bound) != set(days):
        raise ValueError("missing row")
    return dict(status="verified", daily_costs=[], meals=[bound[d] for d in days],
                trial_costs=[], period_total_rmb=None, daily_budget_rmb=None,
                covers_all_meals=True, covers_all_daily_costs=False)


def _unpriced_rows(plan, text, amounts, days):
    """逐餐写了菜但只报日合计时，仍核对每行实际展示的内容，不替专家补报单餐价。"""
    day = days[0] if len(days) == 1 else None
    named = set()
    cursor = 0
    for start, end, _ in [*amounts, (len(text), len(text), None)]:
        block = text[cursor:start]
        cursor = end
        lines = re.split(r"[。\n；]", block)
        for i, line in enumerate(lines):
            if _DATE.search(line):
                day = _date_key(line, days)
            if i == len(lines) - 1 and start != len(text):
                continue  # 紧随其后的价格会和这一行一同核对。
            if not re.search(r"[早午晚][餐饭]\s*[:：]", line):
                continue
            slots = _SLOT.findall(line)
            if not day or len(slots) != 1:
                raise ValueError("ambiguous row")
            slot = _SLOT_KEYS[slots[0][0]]
            meal, = [m for m in plan.daily_plans[day].meals if m.meal_slot == slot]
            if _meal_description(line.strip(), meal):
                named.add((day, slot))
    return named


def check_menu_costs(plan, text, amounts, events, raw):
    """一笔金额只对应一个语境。任何不一致都不能产生整表已展示的凭据。"""
    try:
        if not plan or _UNBOUND.search(text) or _COMMITTED.search(text) or _OTHER.search(raw):
            raise ValueError("unavailable")
        days = sorted(plan.daily_plans)
        audit = plan.planning_audit
        summary = audit["period_summary"]
        budget = audit["daily_budget_rmb"]
        trial = _trial(plan, events, text)
        daily, meals, trials = {}, {}, {}
        named = set() if trial else _unpriced_rows(plan, text, amounts, days)
        period_total = limit = None
        day = days[0] if len(days) == 1 else None
        slot = None
        cursor = 0
        for index, (start, end, amount) in enumerate(amounts):
            if start < cursor or not _priced(amount):
                raise ValueError("ambiguous amount")
            prefix, after = text[cursor:start], text[end:]
            cursor = end
            if re.match(r"[ \t]*(?:\d|[零一二三四五六七八九十]+[角毛分])", after):
                raise ValueError("incomplete amount")
            located = _date_key(prefix, days)
            if located:
                day, slot = located, None
            line = prefix.split("\n")[-1].strip()
            label = list(_SLOT.finditer(line))
            if label:
                slot = _SLOT_KEYS[label[-1][0][0]]
            if (re.search(r"(?:预算|上限|限额)(?:为|是|约)?\s*$", line)
                    or re.match(r"\s*(?:的)?(?:预算|上限|限额|以内|之内)", after)
                    or re.search(r"(?:低于|不超(?:过)?|不高于)\s*$", line)):
                if (trial and day == trial["date"] and slot == trial["meal_slot"]
                        and "cost_rmb" in trials and "day_total_rmb" not in trials
                        and not re.search(r"每日|每天|全天|当天|当日|一天|两餐|三餐|合计|总共", line)
                        and _trial_limit(plan, events, trial, amount)):
                    trials["meal_limit_rmb"] = amount
                    continue
                if (budget != amount or audit["budget_passed"] is not True
                        or label and not re.search(r"每日|每天|全天|当天|当日", line)):
                    raise ValueError("budget")
                limit = amount
            elif period := _PERIOD_TOTAL.search(line):
                count = period["count"]
                if (trial or not summary["whole_days"] or amount != summary["total_cost_rmb"]
                        or count and literal_value(count) != len(days)
                        or "周" in period[0] and len(days) != 7):
                    raise ValueError("period")
                period_total = amount
            elif not day or trial and trial["date"] != day:
                raise ValueError("date")
            elif _DAY_TOTAL.search(line[label[-1].end():] if label else line) or (
                    not label and (located or re.search("合计|小计|总计", line))):
                entry = plan.daily_plans[day]
                if (not summary["whole_days"] or
                        amount != (trial["day_total_rmb"] if trial else entry.total_cost_rmb)):
                    raise ValueError("day total")
                if trial:
                    trials["day_total_rmb"] = amount
                else:
                    daily[day] = dict(date=day, total_cost_rmb=amount)
            elif label and slot:
                meal, = [m for m in plan.daily_plans[day].meals if m.meal_slot == slot]
                if trial:
                    if trial["meal_slot"] != slot or amount != trial["cost_rmb"]:
                        raise ValueError("trial amount")
                    trials["cost_rmb"] = amount
                else:
                    if amount != meal.cost_rmb:
                        raise ValueError("meal amount")
                    tail = re.split(r"[。\n；！？]", after, 1)[0]
                    if (index + 1 == len(amounts) or end + len(tail) < amounts[index + 1][0]) and (
                            _SLOT.search(tail) or ingredient_references(tail, load_foods())):
                        raise ValueError("unbound meal detail")
                    if _meal_description(line, meal):
                        named.add((day, slot))
                    meals[day, slot] = dict(date=day, meal_slot=slot, cost_rmb=amount)
            else:
                raise ValueError("unbound")
        for day, slot in sorted(named):
            meals.setdefault((day, slot), dict(date=day, meal_slot=slot, cost_rmb=None))
        if not (meals or daily or period_total is not None or trials or limit is not None):
            raise ValueError("no menu amount")
        return dict(status="verified", daily_costs=list(daily.values()), meals=list(meals.values()),
                    trial_costs=[dict(date=trial["date"], meal_slot=trial["meal_slot"], **trials)] if trials else [],
                    period_total_rmb=period_total, daily_budget_rmb=limit,
                    covers_all_meals=bool(named) and len(named) == summary["planned_meals"],
                    covers_all_daily_costs=set(daily) == set(days))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        try:
            if any(row.get("tool") == "validate_nutrition_constraints" for row in events):
                raise ValueError("trial")
            return single_meal_rows(plan, text, amounts, raw)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
            return {"status": "rejected"}
