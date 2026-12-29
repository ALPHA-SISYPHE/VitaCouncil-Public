"""餐前准备和赶场时间的共用核验。判定只看日历和已核准的分钟数，绝不解析发言。"""

from __future__ import annotations

from datetime import date
import re

from tools.quoted_numbers import literal_value

_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_PREP = {"canteen": 15, "home": 15, "takeaway": 5, "convenience": 5,
         "external": 10, "banquet": 10}
# 仅为可更正的行程假设，不是食堂实际排队、供应时间或医学阈值。
_DEFAULT_AFTER = 10
_MAX_TRANSIT = 180
_SCOPES = ("breakfast", "lunch", "dinner", "exercise")


def transition_schema():
    minutes = {"type": "integer", "minimum": 0, "maximum": _MAX_TRANSIT}
    return {
        "type": "array", "minItems": 1, "maxItems": 60,
        "description": (
            "按生活条件预留分钟数。可对某日或全周期的餐次、整段运动分别指定，单日优先。"
            "before_min 为上一件事结束到开始吃饭/开练的路程与排队/换衣总和，"
            "after_min 为结束至赶到下一地点的洗澡、路程等总和。"
            "source=user 须附用户连续原文 quote，假设用 estimate，勿把假设说成实测。"
        ),
        "items": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "date": {"type": "string", "format": "date"},
                "scope": {"type": "string", "enum": list(_SCOPES)},
                "before_min": minutes, "after_min": minutes,
                "source": {"type": "string", "enum": ["user", "estimate"]},
                "quote": {"type": "string", "minLength": 1, "maxLength": 180},
            },
            "required": ["scope", "before_min", "after_min", "source"],
        },
    }


def _validate(rule):
    if (not isinstance(rule, dict) or rule.get("source") not in ("user", "estimate")
            or any(type(rule.get(key)) is not int or not 0 <= rule[key] <= _MAX_TRANSIT
                   for key in ("before_min", "after_min"))):
        raise ValueError("转场须注明依据并给出 0 至 180 分钟的整数。")


class _ReviewedTransitions(list):
    """只读原样重放的临时标记。不向模型参数、日程或历史记录增加字段。"""


def check_transitions(rows, days, sources, *, previous=()):
    if rows is None:
        return []
    if not isinstance(rows, list) or len(rows) > 60:
        raise ValueError("转场条件须为最多 60 项的列表。")
    seen, checked = set(), []
    for row in rows:
        _validate(row)
        scope, day = row.get("scope"), row.get("date")
        if (set(row) - {"scope", "date", "before_min", "after_min", "source", "quote"}
                or scope not in _SCOPES or "date" in row and day not in days or (day, scope) in seen):
            raise ValueError("请核对转场的日期和适用餐次或运动，同日同一项目只能有一条。")
        seen.add((day, scope))
        quote = row.get("quote")
        if row["source"] == "user" or quote is not None:
            if (not isinstance(quote, str) or not 1 <= len(quote.strip()) <= 180
                    or (row not in previous and not any(quote in text for text in sources))):
                raise ValueError("用户给出的转场条件须有连续原话，未提供时请按假设注明 estimate。")
        checked.append(dict(row))
    return _ReviewedTransitions(checked) if rows is previous and not sources else checked


_SIDES = ("before", "after")
_MEAL_WORDS = {"breakfast": "早", "lunch": "午", "dinner": "晚"}
_MINUTES = r"(?:\d{1,3}|[零〇一二两三四五六七八九十百]{1,5})"
_DURATION = re.compile(rf"(?<![\d.零〇一二两三四五六七八九十百])(?:"
                       rf"(?P<hours>[123一二两三])个?(?P<half>半)?小时(?:(?P<tail>{_MINUTES})分钟)?"
                       rf"|(?P<minutes>{_MINUTES})分钟|半个?小时|一刻钟)")
_BOUNDARIES = {
    "meal": re.compile(r"(?:饭|餐|吃饭|用餐|进食)(?:之)?(?P<side>前后|前|后)|吃完|吃好|(?:餐|饭)结束"
                       r"|(?P<arrival>去食堂|到食堂|取餐|排队打饭|备餐)"),
    "exercise": re.compile(r"(?:运动|锻炼|训练|跑步|散步|快走|开练|练|跑)(?:之)?(?P<side>前后|前|后)"
                           r"|(?:运动|训练|锻炼|跑步|散步|快走)结束|练完|跑完"),
}
_DAY = re.compile(r"(?<![\d:])(?:(?:\d{4}[年-])?\d{1,2}[月-]\d{1,2}(?:日|号)?(?![\d:])|\d{1,2}[日号])"
                  r"|(?:周|星期)[一二三四五六日天]")
_REVISED = re.compile(r"改(?:为|成|用|到)|更正|应(?:该)?是|实际(?:上)?是|而是|说错|不对|[，,]是$")
_NEGATED = re.compile(r"不(?:是|用|必|要|需|再|想|曾|算|走|留|预留|去)|无需|别给|取消|并非|没(?:有)?说|从没")
_RETRACTED = re.compile(r"^(?:[，,](?:但|但是|后来)?)?(?:(?:这|那)(?:个|段|项)?(?:时间)?|已经?|我|这样|是){0,4}"
                        r"(?:不对|取消|撤销|作废|说错|记错|算错|不是我的|不(?:是|算)(?:转场|路程|预留|通勤)|吗|[?？])")
_EVENT = r"(?:散步|快走|跑步|运动|训练|锻炼|吃饭|用餐|开会|会议|上课|[早午晚][餐饭])"
_EVENT_DURATION = re.compile(_EVENT + r"(?:时间|用时|时长|花费?|共计?|持续|需要|要|为|是|了|约|大概)*$")
_DURATION_OF_EVENT = re.compile(r"^(?:是|为|用来|用于|的)(?:单独|独立)?" + _EVENT + r"(?:时间|时长|用时)")
_TRANSIT = re.compile(r"转场|路程|赶路|通勤|步行|走|换洗|洗澡|换衣|换装|去场馆|回家|准备|预留|缓冲|排队|取餐")


def _duration_minutes(match):
    try:
        if match["minutes"]:
            return literal_value(match["minutes"].replace("〇", "零"))
        if match["hours"]:
            return (literal_value(match["hours"]) * 60 + (30 if match["half"] else 0)
                    + literal_value(match["tail"] or "0"))
        return 15 if match[0] == "一刻钟" else 30
    except ValueError:
        return None


def _applies_to_day(labels, day):
    if not labels:
        return True
    if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return False
    try:
        when = date.fromisoformat(day)
    except ValueError:
        return False
    for label in labels:
        parts = [int(n) for n in re.findall(r"\d+", label)]
        if parts and parts != [when.year, when.month, when.day][-len(parts):]:
            return False
        if not parts and label[-1].replace("天", "日") != "一二三四五六日"[when.weekday()]:
            return False
    return True


def _directions(left, project):
    """只用紧邻该数字的时段界限。不同活动的方向不能相互借用。"""
    anchors = list(_BOUNDARIES[project].finditer(left))
    other = "meal" if project == "exercise" else "exercise"
    if any(not anchors or m.start() > anchors[-1].start() for m in _BOUNDARIES[other].finditer(left)):
        return set()
    each = re.search(r"各|都|均|分别", left)
    if not anchors:
        if each and re.search(r"来回|往返|前后|两边", left):
            return set(_SIDES)
        return None
    sides = [m["side"] or ("前" if m.groupdict().get("arrival") else "后") for m in anchors]
    if sides[-1] == "前后" or len(set(sides[-2:])) == 2 and re.search(r"各|都|均|分别|共|合计|总计", left):
        return set(_SIDES) if each else set()
    return {"before" if sides[-1] == "前" else "after"}


def _quoted_minutes(text, row, active, inherited, day):
    """核对候选值是否有对应的字面依据。无权以新值覆盖原排程。"""
    project = "exercise" if row["scope"] == "exercise" else "meal"
    boundaries = {}
    for sentence in re.split(r"[。；;！!]", text):
        labels, slot, previous, last = [], None, set(), 0
        amounts = list(_DURATION.finditer(sentence))
        for i, match in enumerate(amounts):
            left = sentence[last:match.start()]
            last = match.end()
            right = sentence[last:amounts[i + 1].start() if i + 1 < len(amounts) else None]
            if current := _DAY.findall(left):
                labels, slot, previous = current, None, set()
            if slots := re.findall(r"([早午晚])[餐饭]", left):
                slot = slots[-1]
            if (not _applies_to_day(labels, day)
                    or project == "meal" and slot and slot != _MEAL_WORDS.get(row["scope"])):
                previous = set()
                continue
            minutes = _duration_minutes(match)
            directions = _directions(left, project)
            if directions is None and _REVISED.search(left):
                directions = previous
            if directions is None:
                # 不带方向的时间只可对应唯一的、尚未被全期估计解释的转场。
                candidates = {s for s, amount in active.items() if amount == minutes} - inherited
                directions = candidates if len(candidates) == 1 and _TRANSIT.search(left) else set()
            previous = directions
            if (_EVENT_DURATION.search(left) or _DURATION_OF_EVENT.search(right)
                    or _NEGATED.search(re.split(r"[，,]", left)[-1]) or _RETRACTED.search(right)):
                continue
            for side in directions:
                boundaries[side] = minutes
    return {s for s, minutes in active.items() if boundaries.get(s) == minutes}


def _sources(row, rows, day):
    """只核实模型已选项目、方向和分钟，不从引文新建行程或调整占用。"""
    active = {s: row[s + "_min"] for s in _SIDES if row.get(s + "_min")}
    if row.get("source") != "user" or not active:
        return {}
    text = re.sub(r"\s+", "", (row.get("quote") or "").replace("\n", "，"))
    estimates = next((r for r in rows if r.get("scope") == row["scope"] and not r.get("date")
                      and row.get("date") and r.get("source") == "estimate"), {})
    # 同项的单日规则可能直接带入全期估计。一个无方向的引文不能把两份相等的预留都变成用户要求。
    inherited = {s for s, minutes in active.items() if estimates.get(s + "_min") == minutes}
    supported = _quoted_minutes(text, row, active, inherited, day)
    # 只读兼容明确隐去原文的旧转场凭据，且相对全期估计只有一端改变。新提交必须有时长。
    changed = active.keys() - inherited
    if (isinstance(rows, _ReviewedTransitions) and inherited and len(changed) == 1
            and re.search(r"私下|私密|保密|脱敏|隐去|遮盖|未公开", text)
            and re.search(r"(?:转场|通勤|换场|路程)(?:时间)?(?:依据|凭据|来源|引文|记录|凭证)$", text)
            and not (_DURATION.search(text) or _DAY.search(text) or _NEGATED.search(text) or re.search(r"\d", text))):
        supported = changed
    return {s: "user" if s in supported else "estimate" for s in active}


def transition_source(rule, side):
    """排程仍用原规则，只有展示与答复核验按方向取来源。"""
    return rule.get("sources", {}).get(side, rule.get("source", "estimate"))


def _attributed(row, rows, day):
    sources = _sources(row, rows, day)
    return {**row, "sources": sources} if "estimate" in sources.values() else row


def transition_overview(rows):
    """工具只返回核准的来源与分钟，不回显原话。混合来源以各方向为准。"""
    result = []
    for row in rows:
        item = {k: v for k, v in _attributed(row, rows, row.get("date")).items() if k != "quote"}
        if "sources" in item and "user" not in item["sources"].values():
            item["source"] = "estimate"
        result.append(item)
    return result


def timing_for(rows, day, scope):
    choices = [r for r in rows if r["scope"] == scope and r.get("date", day) == day]
    row = max(choices, key=lambda r: "date" in r, default={})
    return {k: v for k, v in _attributed(row, rows, day).items() if k not in ("scope", "date")}


def _value(meal, key):
    return meal.get(key) if isinstance(meal, dict) else getattr(meal, key, None)


def meal_is_locked(plan, meal):
    slot = _value(meal, "meal_slot")
    return bool(_value(meal, "locked") or _value(meal, "recorded") or _value(meal, "actual_cost_rmb") is not None
                or any(slot in row.get("meal_slots", []) for row in _value(plan, "payment_groups") or []
                       if isinstance(row, dict)))


def meal_transition(meal, rows=(), day=None, index=None, *, assume=True):
    scene = _value(meal, "scene")
    slot = _value(meal, "meal_slot") or (_SCOPES[index] if index in (0, 1, 2) else None)
    custom = timing_for(rows, day, slot)
    if custom:
        return {**custom, **({"scene": scene} if scene in _PREP else {})}
    # 旧版未给出场景的餐位保留原始半开区间语义，不凭空生成店铺属性。
    if not assume or scene not in _PREP:
        return None
    # 在家吃完即可参加线上安排，不能无依据把每个家庭时段都推断为需要跨楼。
    after = 0 if scene in ("home", "takeaway") else _DEFAULT_AFTER
    return {"before_min": _PREP[scene], "after_min": after, "source": "estimate", "scene": scene}


def _minutes(clock):
    if not isinstance(clock, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
        raise ValueError("时段须为有效的 HH:MM")
    return int(clock[:2]) * 60 + int(clock[3:])


def _slot_windows(slot, ordinal):
    """用绝对日序计算，保留前夜跨午夜或次日凌晨的转场，避免跨周串日。"""
    if slot.date:
        starts = (date.fromisoformat(slot.date).toordinal(),)
    else:
        offset = (_WEEKDAYS.index(slot.day_of_week) - (ordinal - 1)) % 7
        starts = (ordinal + offset - 7, ordinal + offset)
    for start in starts:
        base = (start - ordinal) * 1440
        yield (base + _minutes(slot.start_time),
               base + _minutes(slot.end_time) + (1440 if slot.end_day_of_week else 0))


def timing_issues(profile, day, meal, transition=None, fixed_index=None):
    """返回每个冲突的具体缺口。改餐场景只改变估计的准备时长，不能覆盖用户给定值。"""
    if _value(meal, "meal_kind") == "skipped":
        return {}
    start, end = _minutes(_value(meal, "start_time")), _minutes(_value(meal, "end_time"))
    if start >= end:
        raise ValueError("餐次须在一天内，结束晚于开始。")
    before = after = 0
    if transition is not None:
        _validate(transition)
        before, after = transition["before_min"], transition["after_min"]
        scene = _value(meal, "scene")
        if (transition["source"] == "estimate" and transition.get("scene") in _PREP
                and scene in _PREP and scene != transition["scene"]):
            previous_scene = transition["scene"]
            previous_after = 0 if previous_scene in ("home", "takeaway") else _DEFAULT_AFTER
            if (before, after) == (_PREP[previous_scene], previous_after):
                before = _PREP[scene]
                after = 0 if scene in ("home", "takeaway") else _DEFAULT_AFTER
    if fixed_index is not None and (type(fixed_index) is not int or not 0 <= fixed_index < len(profile.fixed_schedule)):
        raise ValueError("指定固定日程不存在。")
    ordinal = date.fromisoformat(day).toordinal()
    issues = {}
    for i, slot in enumerate(profile.fixed_schedule):
        if fixed_index is not None and i != fixed_index:
            continue
        for left, right in _slot_windows(slot, ordinal):
            if not (start - before < right and left < end + after):
                continue
            if right <= start:
                direction, needed, gap = "before", before, start - right
            elif left >= end:
                direction, needed, gap = "after", after, left - end
            else:
                direction, needed, gap = "overlap", min(end, right) - max(start, left), 0
            issues[i] = {"direction": direction, "needed_min": needed, "gap_min": gap,
                         "short_min": needed - gap}
            break
    return issues


def meal_conflicts(profile, day, meal, transition=None, fixed_index=None):
    """返回与此餐时间或转场相撞的固定日程索引，供提出、修改、独立确认三处复算。"""
    return list(timing_issues(profile, day, meal, transition, fixed_index))
