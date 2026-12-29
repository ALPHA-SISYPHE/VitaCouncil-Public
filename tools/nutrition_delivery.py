"""餐位限额、实付凭据及能独立回放的公开餐食投影。

用户说的是哪一餐由营养师判断。程序只核验数字、来源、餐位授权与账目，
不把几餐的合并付款拆成虚构的单餐价，不让估价覆盖实付。
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
import re

from tools.meal_serving import build_serving
from tools.nutrition_tools import excluded_foods
from tools.quoted_numbers import quoted_amount

_SLOTS = ("breakfast", "lunch", "dinner")
_AMOUNT = re.compile(r"(?<![\d.+负-])\d+(?:\.\d{1,2})?(?![\d.]|\s*(?:分钟|小时|岁|千?克|斤|kg|g|kcal|千卡|%))"
                     r"|(?<![负零一二三四五六七八九十百千万亿两点])[零一二三四五六七八九十百千万两]+(?:点[零一二三四五六七八九]+)?"
                     r"(?![零一二三四五六七八九十百千万亿两点]|分钟|小时|岁|千?克|斤|千卡)", re.I)
_MEAL_PUBLIC = ("serving", "price_type", "budget_rmb", "budget_passed", "recorded", "locked")
_DAY_PUBLIC = ("actual_spend_rmb", "remaining_budget_rmb", "daily_budget_rmb", "known_cost_subtotal_rmb")


def matches_amount(quote, amount, *, payment=False):
    """仅核对面值和金额单位。多笔款项应分别引用，避免把另一笔钱用作本餐实付。"""
    if (not isinstance(quote, str) or not 1 <= len(quote.strip()) <= 180
            or type(amount) not in (float, int) or not math.isfinite(amount)
            or not 0 <= amount <= 100000 or round(amount, 2) != amount):
        return False
    values = []
    for m in _AMOUNT.finditer(quote):
        left, right = quote[:m.start()], quote[m.end():]
        if not (re.match(r"\s*(?:元|块|人民币|RMB)", right, re.I) or
                re.search(r"(?:花|付|用了|用掉|消费|实收|收款|一共|总共|合计|总计|共|价格|餐费|价钱|结账|预算|不超|最多|上限|限额|RMB|人民币|[¥￥])"
                          r"(?:去|了|过|到|是|为|共|款|掉|掉了|改成|大概|约)?\s*$", left, re.I)):
            continue
        try:
            value, consumed = quoted_amount(m.group(), right)
        except (ValueError, OverflowError, IndexError):
            continue
        # 预算或报价的数字不能直接拿来当已付款凭证。
        if payment and (re.search(r"(?:预算|上限|最多|不超|不超过|限额|预计|估计|大约要|报价)\s*(?:为|是|花)?\s*$", left)
                        or re.match(r"\s*(?:元|块)?(?:以内|上下|左右|以下|预算)", right[consumed:])):
            continue
        values.append(value)
    return values == [amount] if payment else amount in values


def payment_evidence(value, sources):
    if not isinstance(value, dict) or set(value) - {"quote", "amount_rmb"}:
        raise ValueError("实付需给用户原话 quote，金额可填 amount_rmb。")
    quote = value.get("quote")
    if (not isinstance(quote, str) or not 1 <= len(quote.strip()) <= 180 or
            not any(quote in text for text in sources)):
        raise ValueError("实际用餐只能引用用户给出的这笔消费或这次用餐原话。")
    if "amount_rmb" in value:
        # 引文不能把「二十六块五」裁成「二十六块」，或把「18元」裁成「8元」。
        digits = r"[0-9零一二三四五六七八九十百千万两]"
        fraction = r"(?:点|\.)" + digits
        whole = any(
            not (re.match(digits, quote) and re.search(digits + r"[.点]?$", source[:m.start()]))
            and not (re.search(r"(?:[元块毛角]|" + digits + r")\s*$", quote)
                     and re.match(r"(?:" + fraction + "|" + digits + r"(?![人份餐顿天周年月个]))", source[m.end():]))
            for source in sources for m in re.finditer(re.escape(quote), source)
        )
        if not whole or not matches_amount(quote, value["amount_rmb"], payment=True):
            raise ValueError("实付金额与引文不一致，请仅引用该笔花费，金额未知时省略 amount_rmb。")
    return dict(value)


def check_payment_groups(groups, sources, dates):
    if not isinstance(groups, list) or not 1 <= len(groups) <= 21:
        raise ValueError("合并支付需列出日期、涉及的餐位、实付总额和原话。")
    result, touched = [], set()
    for row in groups:
        if not isinstance(row, dict) or set(row) != {"date", "meal_slots", "quote", "amount_rmb"}:
            raise ValueError("合并支付需要 date、meal_slots、amount_rmb 和 quote。")
        slots = row["meal_slots"]
        if (row["date"] not in dates or not isinstance(slots, list) or not slots
                or any(slot not in _SLOTS for slot in slots) or len(slots) != len(set(slots))):
            raise ValueError("支出的日期或餐位无效。")
        positions = {(row["date"], slot) for slot in slots}
        if touched.intersection(positions):
            raise ValueError("同一餐位不能重复扣款。")
        touched.update(positions)
        payment_evidence(dict(quote=row["quote"], amount_rmb=row["amount_rmb"]), sources)
        result.append(dict(row, meal_slots=[s for s in _SLOTS if s in slots]))
    return result


def slot_limit(facts, day, slot):
    """单日该餐次的显式例外优先，同级条件取最新有效来源。"""
    active = [f for f in facts if f["kind"] == "budget" and f.get("meal_slot") == slot
              and slot in _SLOTS and f.get("date") in (None, day)]
    if not active:
        return None
    latest = max(enumerate(active), key=lambda i: (i[1].get("date") is not None,
        -1 if i[1].get("source_session_id") else i[1].get("source_index", -1), i[0]))[1]
    return latest["hard_budget_rmb"]


def locked_slot(facts, day, date, slot):
    """锁定餐位和合并实付占位不可被日程修订覆盖。单餐实付由 recorded 表示。"""
    return (any(f["kind"] == "lock" and f.get("date") in (None, date)
                and f.get("meal_slot") in (None, slot) for f in facts)
            or any(slot in row["meal_slots"] for row in getattr(day, "payment_groups", [])))


def bill(day, budget):
    """逐笔对齐已知金额、合并实付和未定价餐位。合并付款永不虚构逐餐分摊。"""
    groups = getattr(day, "payment_groups", [])
    paid_slots, payments, estimated = set(), [], []
    # 终版有意裁去用户引文，仍需按可见金额和覆盖餐位复算合计。
    # 原始候选的凭据完整性由 payment_evidence 与 receipt_origin 另行逐条核对。
    proofs = [(group["amount_rmb"], group["quote"].strip()) for group in groups if "quote" in group]
    proofs.extend((meal.cost_rmb, meal.actual["quote"].strip()) for meal in day.meals
                  if getattr(meal, "recorded", False) and hasattr(meal, "actual") and meal.cost_rmb is not None)
    if len(set(proofs)) != len(proofs):
        raise ValueError("同一笔实付不可重复使用，请给各餐独立的金额引文或合并记账。")
    priced_count = 0
    for group in groups:
        slots = group["meal_slots"]
        if paid_slots.intersection(slots):
            raise ValueError("同一餐位重复记账。")
        payments.append(group["amount_rmb"])
        paid_slots.update(slots)
    missing = 0
    for meal in day.meals:
        slot = getattr(meal, "meal_slot", None)
        if slot in paid_slots:
            if meal.cost_rmb is not None or getattr(meal, "meal_kind", None) != "external":
                raise ValueError("合计实付已覆盖这餐，不能再计目录价或单餐费用。请保留外食占位。")
            continue
        if meal.cost_rmb is None:
            missing += 1
            continue
        if getattr(meal, "recorded", False):
            payments.append(meal.cost_rmb)
        else:
            estimated.append(meal.cost_rmb)
        priced_count += 1
    actual = round(math.fsum(payments), 2) if payments else None
    subtotal = round(math.fsum(payments + estimated), 2) if payments or estimated else None
    total = subtotal if not missing else None
    covered = len(paid_slots) + priced_count == 3
    passed = None
    if budget is not None and subtotal is not None:
        if subtotal > budget:
            passed = False
        elif covered and total is not None:
            passed = True
    return dict(total=total, subtotal=subtotal, actual=actual, missing=missing, covered=covered,
                actual_only=bool(payments) and not estimated, passed=passed,
                remaining=round(budget - subtotal, 2) if budget is not None and subtotal is not None else None)


def _render_serving(meal, facts, risk, inventory, *, audit, day, legacy_bowls=False):
    active = [f for f in facts if f.get("date") in (None, meal.date) and f.get("meal_slot") in (None, meal.meal_slot)]
    blocked = excluded_foods(active, risk)
    if blocked.intersection(p["food_id"] for p in meal.components):
        raise ValueError("Meal violates active food constraints")
    allowed = not inventory and not any(f["kind"] == "target" for f in active)
    # 只安排一餐时把真实余量留给替代品。多餐共用日限额时仍不可挤占其他餐费。
    limit = slot_limit(facts, meal.date, meal.meal_slot)
    if audit is None:
        limit = meal.cost_rmb
    elif any(meal.meal_slot in fact.get("meal_slots", ()) for fact in active if fact["kind"] == "budget"):
        # 不让任一餐的替换项挤占另一餐的预算。
        if meal.cost_rmb is not None:
            limit = min(meal.cost_rmb, limit) if limit is not None else meal.cost_rmb
    elif audit.get("daily_budget_rmb") is not None:
        available = meal.cost_rmb
        if audit.get("requested_scope") == "single_meal" and day is not None:
            paid = math.fsum(g["amount_rmb"] for g in getattr(day, "payment_groups", []))
            available = round(audit["daily_budget_rmb"] - paid, 2)
        if available is not None:
            limit = min(available, limit) if limit is not None else available
    serving = build_serving(meal.components, meal.scene, meal.nutrition, getattr(meal, "recipe", {}),
                            blocked=blocked | set(risk.get("limited", ())), limit=limit,
                            recorded=meal.recorded, allow_alternative=allowed, legacy_bowls=legacy_bowls)
    if inventory and meal.scene == "home" and not meal.recorded:
        stock = {p["food_id"] for p in inventory}
        for food in serving["ingredients"]:
            if food["food_id"] in stock:
                food["from_stock"] = True
        if any(p.get("from_stock") for p in serving["ingredients"]):
            serving["assumptions"].append("已计入家中余料。餐费按全部用料估值，不代表还需支付的金额。")
    return serving


def _bowl_stamp(meal, serving):
    """复核限定在原餐。绑定日期、餐位、时段、场景、配方、克重、账目和完整点单。"""
    row = meal.model_dump(mode="json", exclude={"serving"})
    data = json.dumps([row, serving], sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _serving_version(meal, facts, risk, inventory, *, audit, day):
    current = _render_serving(meal, facts, risk, inventory, audit=audit, day=day)
    saved = getattr(meal, "serving", None)
    stamp = getattr(meal, "_legacy_bowl_receipt", None)
    restoring = saved is None and stamp and (audit or {}).get("based_on")
    if saved == current or (saved is None and not restoring):
        return current, None
    # 只有碗数文本允许按原算法重放。备选、估价、库存、来源及所有其他字段仍须逐项相等。
    old = _render_serving(meal, facts, risk, inventory, audit=audit, day=day, legacy_bowls=True)
    if old == current or (saved is not None and saved != old):
        return current, None
    verified = _bowl_stamp(meal, old)
    if saved == old or (restoring and stamp == verified):
        return old, verified
    return current, None


def expected_serving(meal, facts, risk, inventory, *, audit=None, day=None):
    return _serving_version(meal, facts, risk, inventory, audit=audit, day=day)[0]


def legacy_bowl_receipt(meal, audit, day):
    """只为严格复算通过的旧点单留指纹。原文既不传给续轮，也不作为业务授权。"""
    saved = getattr(meal, "serving", None)
    if not isinstance(saved, dict) or not hasattr(meal, "recorded"):
        return None
    if not any(marker in str(saved.get(field, "")) for field in ("order", "alternative")
               for marker in ("碗", "少量")):
        return None
    _, stamp = _serving_version(meal, audit.get("constraint_facts", []), audit.get("upstream_risk", {}),
                                audit.get("inventory"), audit=audit, day=day)
    return stamp


def receipt_origin(profile, context, prior, date, slot, field, value):
    """本轮引文或已发布同一餐位的原始凭据。未授权的历史文字不能产生新交易。"""
    text = value["quote"] if isinstance(value, dict) else value
    if isinstance(text, str) and text and text in profile.raw_text:
        return True
    if prior is not None:
        day = prior.structured_artifact.daily_plans.get(date)
        if day is not None and field == "payment_groups" and value in getattr(day, field, []):
            return True
        if day is not None:
            for meal in day.meals:
                if getattr(meal, "meal_slot", None) != slot:
                    continue
                if field == "dish_name":
                    if getattr(meal, "recipe", {}).get(field) == value:
                        return True
                elif getattr(meal, field, None) == value:
                    return True
    basis = (context.memory_hints.get("follow_up_meal_basis") or {}) if context else {}
    if field == "payment_groups":
        return value in basis.get(field, []) and value.get("date") == date
    return any(row.get("date") == date and row.get("meal_slot") == slot and row.get(field) == value
               for row in basis.get("meals", []))


def public_fields(day):
    """不导出身份、用户引文、模型轨迹或未核实的外食描述。"""
    result = {key: getattr(day, key) for key in _DAY_PUBLIC if hasattr(day, key)}
    if getattr(day, "payment_groups", None):
        result["payment_groups"] = [{k: deepcopy(row[k]) for k in ("date", "meal_slots", "amount_rmb")}
                                    for row in day.payment_groups]
    return result


def public_meal_fields(meal):
    return {key: deepcopy(getattr(meal, key)) for key in _MEAL_PUBLIC if hasattr(meal, key)}


def show_verified_meal_details(original, artifact):
    """调用者已核准当前版本。只投影与此版本绑定的受控详情，兼容无扩展旧版。"""
    for key, day in artifact.daily_plans.items():
        source = original.daily_plans[key]
        if not getattr(source, "meals", None) or not any(hasattr(m, "recorded") for m in source.meals):
            continue
        for name, value in public_fields(source).items():
            setattr(day, name, value)
        for raw, visible in zip(source.meals, day.meals):
            for name, value in public_meal_fields(raw).items():
                setattr(visible, name, value)
    return artifact
