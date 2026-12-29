"""只核验模型提出的同日两餐合计上限，不据此创建餐次或日预算。"""
from datetime import date, timedelta
import math
import re

from tools.quoted_numbers import quoted_amount


_NAMES = {"早餐": "breakfast", "早饭": "breakfast", "午餐": "lunch", "午饭": "lunch",
          "中餐": "lunch", "中饭": "lunch", "晚饭": "dinner", "晚餐": "dinner"}
_SLOTS = ("breakfast", "lunch", "dinner")
_MEAL = r"[早午中晚][餐饭]"
_PAIR = re.compile(rf"({_MEAL})(?:和|跟|及|与|、|加上|\+|＋)?({_MEAL})")
_SUM = r"(?:合计|共计|总计|一共|总共|[加合](?:起来|在?一起|在?一块儿?)|两[餐顿](?:一起|总预算))"
_AMOUNT = r"(?:[0-9]+(?:\.[0-9]{1,2})?|[零一二三四五六七八九十百千万两]+(?:点[零一二三四五六七八九]{1,2})?)"
_MONEY = re.compile(rf"{_AMOUNT}(?:元|块|人民币|RMB)|[￥¥]", re.I)
_ASK_TOTAL = re.compile(rf"{_SUM}(?:是|花|要花|要)?多少(?:钱|元)?")
_ASK_BREAKDOWN = re.compile(
    r"每(?:一)?[顿餐](?:各自?|分别)?(?:吃(?:啥|什么)|的?(?:菜品|做法|明细|价格|价钱|估价|费用|花费)|"
    r"(?:要|会|得|大概)?(?:用|花|花费|要花)?多少(?:钱|元|块钱?)?)(?=、|和|及|与|还有|分别|各|都|$)")
_LIMIT = re.compile(rf"{_SUM}(?:预算)?(?P<before>不超过?|最多|至多|顶多|别超过?|上限为?|控制在|不能超过?|不得超过|不高于)?"
                    rf"(?P<number>{_AMOUNT})(?P<unit>[元块](?:钱|[零一二三四五六七八九两0-9][角毛]?)?)"
                    rf"(?P<after>以内|以下|封顶|为限)?(?=$|[，。！；,;.!])")
_EXCLUDE = re.compile(
    r"每天|每日|日均|日预算|全天|三餐|每餐|每顿|单餐|一餐|一顿|每周|每月|一周|周末|整周|"
    r"昨天|前天|昨晚|上周|已经|已付|实付|实收|付款|支付|花了|用了|余额|还剩|剩余|报销|退款|"
    r"交通|地铁|车费|打车|购买|差旅|购物|租金|房租|住宿|运费|配送费|份数|人均|每人|[两二三四五\d]人|"
    r"家人|父母|朋友|同事|同学|别人|他人|我们|给[他她]|转述|比如|例如|如果|可能|大概|左右|假设|"
    r"至少|最低|不低于|不少于|不必|不是|并非|不限|不要按|改[为成到]|取消|撤销|作废|[“”‘’「」『』\"']")
_CLAUSE = re.compile(r"[，。！？；,;!?]")
_SELF_MEAL = re.compile(rf"(?:[今明后]天)?我?({_MEAL})我?(?:会|已|已经)?(?:在家|自己|自行|自己在家|在家自己)?解决了?")
_REQUEST = re.compile(r"(?:[帮给为]我(?:就|只|仅)?|就|只|仅)(?:安排|定|订|排|规划)(?:一下|好)?"
                      r"(?:(?:[今明后那]天|当天)的?)?" + _PAIR.pattern)
_HELP = re.compile(r"^(?:我?(?:[今明后]天)?|[今明后]天我)(?:要|得)?去帮(朋友|同事|同学|家人)[\u4e00-\u9fff]+$")


def _requested_names(text):
    """保留原文的金额、日期和否决项，只区分明确自理的一餐与委托安排的两餐。"""
    request = _REQUEST.search(text)
    clauses = _CLAUSE.split(text)
    handled = []
    for index, clause in enumerate(clauses):
        if request and (meal := _SELF_MEAL.fullmatch(clause)):
            handled.append(_NAMES[meal[1]])
            clauses[index] = ""
        # 帮人做事的背景必须与给本人排餐的委托分开，不能略去他人的用餐或费用。
        elif (index == 0 and request and re.match("[帮给为]我", request.group())
              and (helping := _HELP.fullmatch(clause)) and not re.search(r"[餐饭食菜吃喝点订买付钱费他她]|预算|便当", clause)):
            clauses[index] = clause[:helping.start(1)] + clause[helping.end(1):]
    # 逐餐列明细和逐餐设上限是两回事。只移除明确的输出要求，数字、限额词和其他归属逐项复核。
    scope = "，".join(_ASK_BREAKDOWN.sub("", clause) for clause in clauses)
    names = {_NAMES[m] for m in re.findall(_MEAL, scope)}
    if (len(handled) > 1 or names.intersection(handled) or _EXCLUDE.search(scope) or len(names) != 2
            or not any({_NAMES[a], _NAMES[b]} == names for a, b in _PAIR.findall(scope))):
        return None
    return names


def proposed_pair(profile, fact):
    """同一天两个餐位的合计限额。多日委托须核实这是逐日约束，不能把整段上限放大。"""
    raw, quote, value = profile.raw_text, fact.get("quote"), fact.get("hard_budget_rmb")
    if (not profile.plan_days or not profile.plan_start_date or fact.get("kind") != "budget"
            or type(value) not in (int, float) or not 0 <= value <= 100000 or round(value, 2) != value
            or not isinstance(quote, str) or not quote.strip() or raw.count(quote) != 1):
        return None
    text, excerpt = (re.sub(r"\s+", "", s) for s in (raw, quote))
    cap = _LIMIT.search(text)
    if not cap or not (cap["before"] or cap["after"]):
        return None
    repeated = profile.plan_days > 1
    if repeated:
        # Only a daily qualifier in the amount's own clause can be applied once per plan day.
        clause = _CLAUSE.split(text[:cap.start()])[-1]
        daily = [m.group() for m in _EXCLUDE.finditer(clause) if m.group() in ("每天", "每日")]
        if len(daily) != 1 or daily[0] not in excerpt or text.count(daily[0]) != 1:
            return None
        names = _requested_names(text.replace(daily[0], "", 1))
    else:
        names = _requested_names(text)
    # “一块儿”是合计用语的一部分。“加起来多少”只问结果，不是另一笔限额。
    rest = _ASK_TOTAL.sub(" ", text[:cap.start()] + " " + text[cap.end():])
    if not names or re.search(_SUM, rest) or _MONEY.search(rest):
        return None
    # 允许模型只引用“30 元以内”，不能从“130 元以内”截出另一个面值。
    if (text.count(excerpt) != 1 or text.index(excerpt) > cap.start("number")
            or text.index(excerpt) + len(excerpt) < cap.end()):
        return None
    try:
        amount, _ = quoted_amount(cap["number"], cap["unit"])
    except (ValueError, OverflowError, IndexError):
        return None
    if amount != value:
        return None
    # 相对日仅在已有原始日历时核对。禁止借合计限额更改计划日期。
    from core.profile_extract import _FULL_DATE, _ONCE, _WEEKDAY_DATE, _schedule_date
    tokens = [m.group() for pattern in (_FULL_DATE, _ONCE, _WEEKDAY_DATE) for m in pattern.finditer(text)]
    if not repeated and (len(tokens) > 1 or re.search(r"(?:\d+月)?\d+[日号]", _FULL_DATE.sub("", text))):
        return None
    calendar = (getattr(profile, "entry_provenance", None) or {}).get("calendar") or {}
    target = date.fromisoformat(profile.plan_start_date)
    anchor = date.fromisoformat(calendar["anchor"]) if calendar.get("anchor") else target
    for token in tokens:
        if _FULL_DATE.fullmatch(token) or calendar.get("anchor"):
            day = _schedule_date(token, anchor)
            if not day or not 0 <= (day - target).days < profile.plan_days:
                return None
    return [slot for slot in _SLOTS if slot in names]


def _quotes_pair_total(profile, fact):
    """不能核实范围的合计金额也不能改作单餐或全天上限。此检查不创建任何预算。"""
    text, quote = (re.sub(r"\s+", "", s) for s in (profile.raw_text, fact.get("quote") or ""))
    if (not quote or quote not in text or not re.search(_SUM, text)
            or not (_PAIR.search(text) or re.search("两[餐顿]", text))):
        return False
    amounts = _MONEY.findall(re.sub(_SUM, " ", text))
    if not amounts:
        # 询问总价不授权填一个数字。省略单位的明确每日预算仍走原日预算核验。
        from core.profile_extract import budget_quote
        return not budget_quote(fact["quote"], fact.get("hard_budget_rmb"), profile.raw_text)
    for clause in _CLAUSE.split(text):
        words = _ASK_TOTAL.sub(" ", clause)
        marker = re.search(_SUM, words)
        if not marker or not _MONEY.search(words[marker.end():]):
            continue
        if re.search(r"(?:每天|每日|日均|全天|三餐|一天)(?:的)?(?:餐费|预算|饮食|饭钱|伙食费)?$", words[:marker.start()]):
            continue
        if quote in clause or clause in quote or len(amounts) == 1:
            return True
    return False


def bind_pair(profile, fact, dates, slots):
    """只在模型明确提交的日期和两个餐位完全一致时确定合计范围。"""
    pair = proposed_pair(profile, fact)
    if pair is None:
        if _quotes_pair_total(profile, fact):
            raise ValueError("两餐合计上限未核实。请核对同一天的两个餐位和原话中的完整上限，不能改作每日或单餐预算。")
        return
    expected = _days(profile)
    if (not slots or fact.get("meal_slot") or fact.get("food_ids") or fact.get("date") not in expected
            and fact.get("date") is not None or list(dates) != expected or sorted(slots) != sorted(pair)):
        raise ValueError("合计上限只能绑定本次明确要求的同一天两餐，请核对日期和两个餐位。")
    fact["meal_slots"] = pair
    if len(expected) == 1:
        fact["date"] = expected[0]


def _days(profile):
    first = date.fromisoformat(profile.plan_start_date)
    return [(first + timedelta(days=i)).isoformat() for i in range(profile.plan_days)]


def expand_pair_limits(profile, changes, dates, slots):
    """按日期规范化逐日限额，保留每笔独立编号，沿用相同的单日复算、修改和撤回路径。"""
    if not profile.plan_days or profile.plan_days == 1:
        return changes
    result = []
    for row in changes:
        if (not isinstance(row, dict) or row.get("action", "assert") != "assert"
                or row.get("date") or row.get("constraint_id") or not proposed_pair(profile, row)):
            result.append(row)
            continue
        bind_pair(profile, dict(row), dates, slots)
        result.extend(dict(row, date=day) for day in dates)
    return result


def combined_cost(facts, key, day, *, trial=None):
    """只有两餐均有目录价格才断言合计上限通过，未知餐和实付不得套用此预算。"""
    groups = [f for f in facts if f.get("kind") == "budget" and f.get("date") == key and "meal_slots" in f]
    if not groups:
        return None
    if len(groups) != 1:
        raise ValueError("同一对餐位只能声明一次合计限额。")
    fact, = groups
    slots, limit = fact["meal_slots"], fact["hard_budget_rmb"]
    meals = [m for m in day.meals if getattr(m, "meal_slot", None) in slots]
    covered = (len(day.meals) == len(slots) == 2 and [m.meal_slot for m in meals] == slots
               and all(getattr(m, "meal_kind", None) == "catalog" and getattr(m, "recorded", None) is False
                       and m.cost_rmb is not None for m in meals))
    prices = [trial[1] if trial and m.meal_slot == trial[0] else m.cost_rmb for m in meals]
    cost = round(math.fsum(prices), 2) if covered and None not in prices else None
    return dict(date=key, meal_slots=list(slots), limit_rmb=limit, total_cost_rmb=cost,
                passed=cost <= limit if cost is not None else None)


def check_pair_source(profile, menu, context):
    """独立复核本轮或原已发布餐单的限额，防止伪造历史出处、改价和扩大范围。"""
    audit = menu.planning_audit
    facts = audit.get("constraint_facts", [])
    groups = [row for row in facts if "meal_slots" in row]
    reports = [row for row in audit.get("daily_costs", []) if "combined_budget" in row]
    basis = (context.memory_hints.get("follow_up_meal_basis") or {}) if context else {}
    if any(row.get("kind") == "budget" and "meal_slots" not in row and row not in basis.get("constraint_facts", [])
           and _quotes_pair_total(profile, row) for row in facts):
        return False
    inherited = [row for row in basis.get("constraint_facts", [])
                 if "meal_slots" in row and row.get("date") in menu.daily_plans]
    # 原始工具记录仍声明该限额时，单独删去条件或小计不能令审核通过。
    events, removed = {}, set()
    for event in audit.get("constraint_events", []):
        if "meal_slots" in event:
            if event["action"] == "assert":
                events[event["constraint_id"]] = {k: v for k, v in event.items() if k != "action"}
            elif event["action"] == "retract":
                if not event.get("quote") or event["quote"] not in profile.raw_text:
                    return False
                removed.add(event["constraint_id"])
                events.pop(event["constraint_id"], None)
    if (any(row not in groups for row in events.values())
            or any(row not in groups and row["constraint_id"] not in removed for row in inherited)):
        return False
    if not groups:
        return not reports
    if (not profile.plan_days or not profile.plan_start_date or list(menu.daily_plans) != _days(profile)
            or len(groups) != len(menu.daily_plans) or len(reports) != len(groups)
            or len({row["constraint_id"] for row in groups}) != len(groups)):
        return False
    limits = {fact.get("date"): fact for fact in groups}
    bills = {row.get("date"): row for row in reports}
    if set(limits) != set(menu.daily_plans) or set(limits) != set(bills):
        return False
    from agents.medical_common import user_sources
    sources = user_sources(profile)
    for key, day in menu.daily_plans.items():
        fact, report = limits[key], bills[key]
        if (fact["kind"] != "budget" or fact.get("meal_slot") or fact.get("food_ids")
                or type(fact["hard_budget_rmb"]) not in (int, float) or not 0 <= fact["hard_budget_rmb"] <= 100000
                or len(fact["meal_slots"]) != 2 or fact["meal_slots"] != [s for s in _SLOTS if s in fact["meal_slots"]]):
            return False
        if fact.get("source_session_id"):
            if fact not in inherited:
                return False
        else:
            index = fact.get("source_index")
            if (fact not in events.values() or type(index) is not int or not 0 <= index < len(sources)
                    or fact["quote"] not in sources[index]
                    or sources[index] not in profile.raw_text or fact["meal_slots"] != proposed_pair(profile, fact)
                    or [m.meal_slot for m in day.meals] != fact["meal_slots"]
                    or audit.get("meal_slots") != fact["meal_slots"]):
                return False
        receipt = combined_cost(facts, key, day)
        got = report["combined_budget"]
        if not (receipt["passed"] is True and got == receipt and got["passed"] is True
                and all(type(got[k]) in (int, float) for k in ("total_cost_rmb", "limit_rmb"))
                and report["budget_passed"] is day.budget_passed
                and all(report[k] == getattr(day, k) for k in (
                    "daily_budget_rmb", "remaining_budget_rmb", "known_cost_subtotal_rmb", "total_cost_rmb"))):
            return False
    return True
