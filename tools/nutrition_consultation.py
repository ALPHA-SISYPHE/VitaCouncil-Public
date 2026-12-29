"""只读营养答疑的数值凭据。只核对带单位的金额、能量和营养量，不判断用户意图。"""
from __future__ import annotations

from collections import defaultdict
import math
import re

from tools.nutrition_delivery import matches_amount
from tools.nutrition_tools import load_foods, load_sources, preparation_note

_NUM = r"(?:\d+(?:\.\d+)?|[零一二三四五六七八九十百千万两]+(?:点[零一二三四五六七八九]+)?)"
_UNIT = r"\s*(?P<unit>千卡|大卡|kcal|毫克|mg\b|克|g(?![a-z])|元|块钱|块(?![面肉饼糕糖巧鸡鱼蛋玉豆吐]))"
_AMOUNT = re.compile(r"(?<![\d.])(?P<lo>" + _NUM + r")\s*(?:[~～—至到–-]\s*(?P<hi>" + _NUM + r"))?" + _UNIT, re.I)
_PREFIX_MONEY = re.compile(r"(?:[￥¥]|人民币|RMB)\s*(?P<lo>" + _NUM + r")", re.I)
_NUTRIENTS = {"蛋白质": "protein_g", "蛋白": "protein_g", "脂肪": "fat_g",
              "碳水化合物": "carbohydrate_g", "碳水": "carbohydrate_g",
              "膳食纤维": "fiber_g", "钠": "sodium_mg"}
_NAME = "|".join(_NUTRIENTS)
_BEFORE = re.compile(r"(" + _NAME + r")(?:含量|摄入量)?[\s:：≈=约为有共含近合计大概左右]*$")
_AFTER = re.compile(r"\s*(?:的)?(" + _NAME + r")")
_LIMIT = re.compile(r"预算|上限|限额|以内|不超|最多|不高于|低于|小于|元内|块内")
_KEYS = {"cost_rmb", "energy_kcal", *_NUTRIENTS.values()}


def _located_claims(text):
    for pattern in (_AMOUNT, _PREFIX_MONEY):
        for match in pattern.finditer(text):
            if pattern is _PREFIX_MONEY and _AMOUNT.match(text, match.start("lo")):
                continue  # “￥…元”是同一笔金额。
            unit = (match.groupdict().get("unit") or "元").lower()
            if unit in {"元", "块", "块钱"}:
                key = "cost_rmb"
            elif unit in {"千卡", "大卡", "kcal"}:
                key = "energy_kcal"
            else:
                label = _BEFORE.search(text[:match.start()]) or _AFTER.match(text[match.end():])
                if not label:
                    continue  # 份量不是营养素含量。
                key = _NUTRIENTS[label[1]]
                if key.endswith("_mg") != (unit in {"mg", "毫克"}):
                    key = "unit_mismatch"
            for raw in (match["lo"], match.groupdict().get("hi")):
                if not raw:
                    continue
                try:
                    if raw[0].isdigit():
                        value = float(raw)
                    else:
                        from cn2an import cn2an
                        value = cn2an(raw.replace("两", "二"), "strict")
                except (ValueError, TypeError, IndexError, OverflowError):
                    yield match.start(), match.end(), "unreadable", None, 0
                    continue
                digits = len(raw.split(".")[-1]) if "." in raw else len(raw.split("点")[-1]) if "点" in raw else 0
                yield match.start(), match.end(), key, value, digits


def _claims(text):
    for _, _, key, value, digits in _located_claims(text):
        yield key, value, digits


def _evidence(events):
    values = defaultdict(set)
    def add(row):
        for key in _KEYS:
            value = row.get(key)
            if type(value) in (int, float) and math.isfinite(value):
                values[key].add(value)

    for event in events:
        if event.get("kind") != "tool_call":
            continue
        name, result = event.get("tool"), event.get("result", {})
        status = result.get("status")
        if name == "validate_nutrition_constraints" and status == "passed":
            add(result.get("calculation") or {})
        elif name == "lookup_food_facts" and status == "found":
            for item in result.get("items", []):
                add(item.get("nutrition_for_grams") or {})
                add(item.get("nutrients_per_100g") or {})
        elif name == "lookup_meal_plan" and status == "found":
            for day in result.get("days", {}).values():
                for meal in day.get("meals", []):
                    add(meal.get("nutrition") or {})
                add(dict(cost_rmb=day.get("total_cost_rmb"), energy_kcal=day.get("total_intake_kcal")))
        elif name == "estimate_energy_needs" and status == "estimated":
            for kcal in [result.get("eer_kcal_per_day"), *(result.get("conditional_range_kcal_per_day") or [])]:
                add(dict(energy_kcal=kcal))
        elif name == "search_health_references" and status in {"verified", "excerpt"}:
            for row in [result, *(result.get("health_references") or [])]:
                if isinstance(row, dict) and isinstance(row.get("quote"), str):
                    for key, amount, _ in _claims(row["quote"]):
                        if key in _KEYS and amount is not None and key != "cost_rmb":
                            values[key].add(amount)
    return values


def trial_estimates(events):
    """只返回本轮成功的试算，供查看依据。试算不产生正式计划、判断或消费。"""
    rows = []
    for event in events:
        if event.get("kind") != "tool_call" or event.get("tool") != "validate_nutrition_constraints":
            continue
        result, args = event["result"], event["arguments"]
        if result.get("status") != "passed" or not result.get("calculation") or not args.get("components"):
            continue
        foods = load_foods()
        source = load_sources()["USDA_SR28"]
        parts = []
        for item in args["components"]:
            row = foods[item["food_id"]]
            parts.append(dict(name=row["name"], grams=item["grams"], basis=preparation_note(row),
                              code=row["source_food_code"]))
        calc = result["calculation"]
        record = dict(scene=args.get("scene", "home"), ingredients=parts,
                      energy_kcal=calc["energy_kcal"], protein_g=calc["protein_g"], cost_rmb=calc["cost_rmb"],
                      source_url=source.get("catalog_page") or source["url"])
        if record not in rows:
            rows.append(record)
    return rows


def _priced_list_without_unverified_reminder(answer, replay, raw, events):
    """单独的下单提醒没有限额依据时，只保留原文中能完整逐行复核的点单清单。"""
    from tools.published_menu_consultation import single_meal_rows

    if not replay or any(e.get("tool") == "validate_nutrition_constraints" for e in events):
        return None
    table, sep, note = answer.rstrip().rpartition("\n\n")
    if (not sep or not re.search(r"请(?:先|再)?(?:确认|核对|核实)", note)
            or not re.search(r"下单|付款|点单|结账", note) or not re.search(r"不超|以内|上限|限额", note)
            or re.search(r"已经?|作废|取消|改为|更正|错误|有误|不是|另有|不对|撤销|不算|别按|不要按", note)
            or len(list(_claims(note))) != 1):
        return None
    text = re.sub(r"[*_\x60]", "", table)
    amounts = [(a, b, v) for a, b, key, v, _ in _located_claims(text) if key == "cost_rmb"]
    try:
        proof = single_meal_rows(replay, text, amounts, raw)
        return table, proof
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        return None


def check_consultation(answer, raw, events, *, replay=None):
    """只保留能回查同类数值的陈述。允许将工具数值按正文展示的小数位正常取整。"""
    menu_check = None
    trimmed = False
    if replay is not None:
        from tools.published_menu_consultation import check_menu_costs
        plain = re.sub(r"[*_\x60]", "", answer)
        amounts = [(start, end, value) for start, end, key, value, _ in _located_claims(plain)
                   if key == "cost_rmb"]
        if amounts:
            menu_check = check_menu_costs(replay, plain, sorted(amounts), events, raw)
            if menu_check["status"] != "verified" and (
                    rows := _priced_list_without_unverified_reminder(answer, replay, raw, events)):
                answer, menu_check = rows
                trimmed = True
            if menu_check["status"] != "verified":
                return ("这次未能把餐次和费用与有效记录逐项核对，暂不能确认这些金额。",
                        dict(verified_numbers=0, omitted_fields=["cost_rmb"], published_menu=menu_check))
    known = _evidence(events)
    reported = {(k, v) for k, v, _ in _claims(raw)}
    kept, hidden, supported = [], set(), 0
    for sentence in re.findall(r"[^。！？；\n]+[。！？；]?|\n", answer):
        plain = re.sub(r"[*_`]", "", sentence)
        failed = set()
        for key, value, places in _claims(plain):
            if key not in _KEYS or value is None or not math.isfinite(value):
                failed.add(key)
                continue
            if key == "cost_rmb" and menu_check:
                supported += 1
                continue
            if any(abs(value - candidate) <= .5 * 10 ** -places + 1e-9 for candidate in known[key]):
                supported += 1
                continue
            if (key == "cost_rmb" and _LIMIT.search(plain)
                    and ((key, value) in reported or matches_amount(raw, value))):
                continue
            if sentence.strip(" 。！？；") in raw and (key, value) in reported:
                continue
            failed.add(key)
        if failed:
            hidden.update(failed)
        else:
            kept.append(sentence)
    if hidden:
        answer = "".join(kept).strip()
        fee = "cost_rmb" in hidden
        amount = "、".join((["价格"] if fee else []) + (["营养量"] if hidden - {"cost_rmb"} else []))
        note = f"这次没有足够依据核实具体{amount}，请以实际份量、包装标签" + ("和现场标价" if fee else "") + "为准。"
        answer = (answer + "\n\n" if answer else "") + note
    check = dict(verified_numbers=supported, omitted_fields=sorted(hidden))
    if trimmed:
        check["omitted_fields"].append("unverified_order_limit")
    if menu_check:
        check["published_menu"] = menu_check if not hidden else {"status": "rejected"}
    return answer, check
