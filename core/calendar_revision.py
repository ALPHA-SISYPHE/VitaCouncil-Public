"""群聊中的整期改期。模型提出用户原话，宿主核算新首日，不给普通画像补丁开放日期。"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
import re

from core.schemas import EvidenceItem, ExpertId, UserHealthProfile

PROMPT = """
若本人明确改正整个计划首日、整表日期或正在安排的起点，team_scope.value 增加
reschedule={"start_quote":"只逐字摘录新起点，若还写了末日或星期须一并保留"}。
保留原来的天数与有效任务。变更整段起点属于 calendar，要重新安排的饮食与运动都列入本轮分工。
移动已发布的餐食和活动时，按关联任务分工。若另有一天限定用餐时间或停一次活动，保留这段原话，
在 reschedule 增加 exception_quote 指向该日的完整要求，不能把单日的例外当成每天的规则或固定占用。
原菜品、份量、活动种类和时长照旧，只改日期和时间，且餐食与活动共用的新空档适用于每一天时，
另加 window_quote 摘录这段共同空档的完整起止时间。若有一天取消活动，exception_quote 须含该日及取消原话，
也包括该日最早何时才有空。所有日期都明确要求同一开餐时刻时，meal_start_quote 只填该时刻的原词。
如另有某日必须保留的活动起止时刻，用 activity_quote 单独摘录这天、两个时刻和活动的原句。
整段日期已写明就摘录完整新日期范围。只有逐日对应而没有范围时才单取新首日。原条件的复述不重复登记为变更。
仅在本人明确要求执行整表变更时提供这些引文，有其他未解决的改动先询问，不能忽略。
若移表同时还明确要替换一顿的食材，reschedule 中另加
meal={"day":从1数的天序号,"slot":"breakfast/lunch/dinner 中的一个","old":"原食材原词","new":"新食材原词"}。
只有日期改变才提交 reschedule。只是更换某餐、说明某日有事、引用、比较、代人询问或想了解可行性都不改期。
"""

_NO_AUTHORIZATION = re.compile(
    r"如果|假如|假设|可能|暂定|不确定|还没定|待定|说不准|或者|要不要|能否|是否|先不改|不要改|不用改|不改期|不挪|别挪|"
    r"别改|不想改|不动表|先问|仅问|只是问|只问|不授权|不执行|先别|先不要|举例|上周|去年|"
    r"原定于|别人|代问|转述|示例|不要换|不用换|别换|取消改期|[「」『』“”\"]")
_AMBIGUOUS = re.compile(r"还是(?!原来|照旧|之前|按原|旧的|原先)|不要动|别动")
_DATE = re.compile(r"(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[号日]?|\d{4}[-/]\d{1,2}[-/]\d{1,2}"
                   r"|(?:下下|下|本|这)?个?(?:周|星期|礼拜)[一二三四五六日天1-7]|[今明后][天日]")
_WHOLE = re.compile(r"首日|表头|起点|起始日|起止|日期|整(?:个|张|份|段|体|期)|全[表部]|餐单|食谱|计划|改期|重新排")
_LOCAL = re.compile(r"第[一二三四五六七八九十两0-9]+天的?[早中午晚]|[早中午晚][餐饭]|[这那一](?:一)?[顿餐]|其中一天"
                    r"|这[段次节门]|散步|出发|开会|会议|排练|约会|值班|签到|预约|上课|培训|考试|交班|打卡")
_SHIFT = re.compile(r"(?:改|挪|移|推迟|提前|顺延|调|调整|纠正|更正)(?:到|为|成|至|从)(?:从)?\s*$")
_BEGIN = re.compile(r"^\s*(?:开始|起(?:算|排)?|为首日|做第一天|当第一天)")
_SEPARATOR = r"[，,;；。!?！？\n]"
_SLOT = {"早餐": "breakfast", "午餐": "lunch", "晚餐": "dinner",
         "早饭": "breakfast", "午饭": "lunch", "晚饭": "dinner"}


def _period_change(raw, quote=None):
    """单独改某天的餐时或说明约会，不能被旧日期保护误判为整表改期。"""
    for token in _DATE.finditer(raw):
        if quote and not (raw.index(quote) <= token.start() < raw.index(quote) + len(quote)):
            continue
        prefix, after = raw[:token.start()], raw[token.end():]
        head = re.split(_SEPARATOR, prefix)[-1]
        if _LOCAL.search(head) and not re.search(r"整(?:张|份|段|体|期)|首日|起始日|表头", head):
            continue
        if _SHIFT.search(head) or (_BEGIN.match(after) and re.search(r"(?:从|自|按|改|改为|起点是)\s*$", head)):
            return True
        if (_WHOLE.search(head) and re.search(r"改|挪|移|更正|纠正|调整|起算|顺延|应[是为]|有误|错", head)
                and not re.search(r"(?:不是|不在|此前|原来|原定|之前|上次|并非|别|不从)\s*$", head)):
            return True
        # 允许「入职是…，不是明天。餐单改到这天开始」等先纠正、再明确沿用原任务的说法。
        if (re.search(r"说错|记错|写错|不对|纠正|更正|日期错|时间错", prefix)
                and re.search(r"(?:不是|并非)(?:今天|明天|后天|下?周|\d)|(?:改到|改从|从)(?:这|那)天", after)
                and re.search(r"照排|照样|保留|不变|改到|开始|起算|整张|照旧|重新排", after)):
            return True
    return False


def _ambiguous(raw, *, selection=None):
    if _NO_AUTHORIZATION.search(raw):
        return True
    if selection:
        # 两专业共同调时已有本轮授权和两段定位引文。保留其他项目不撤销对所选时段的委托。
        return any(_AMBIGUOUS.search(part) for part in re.split(_SEPARATOR, raw)
                   if any(q in part or part in q for q in (selection["start_quote"], selection["window_quote"])))
    if _AMBIGUOUS.search(raw):
        return True
    # 独立的价格询问不撤回前一句已授权的改期。疑问本身涉及日期或范围时继续保留旧表。
    for part in re.finditer(r"[^;；。!?！？\n]*[?？]", raw):
        if (_DATE.search(part[0]) or re.search(r"改|换|调|挪|移动|推迟|作废|取消", part[0])
                or not re.search(r"多少钱|多少[元块钱]|花费|总价|餐费|价钱|预算", part[0])):
            return True
    return False


def proposal(data, raw):
    """保留一项来自本轮分工的指针，解析失败也不能退回旧日期。"""
    if not isinstance(data, dict) or set(data) - {"start_quote", "meal", "exception_quote", "window_quote",
                                                "meal_start_quote", "activity_quote"}:
        return {}
    if "activity_quote" in data and "window_quote" not in data:
        return {}
    if "meal_start_quote" in data:
        clock = data["meal_start_quote"]
        if not isinstance(clock, str) or not clock.strip() or clock not in raw or "window_quote" not in data:
            return {}
    q = data.get("start_quote")
    if not isinstance(q, str) or not q.strip() or raw.count(q) != 1 or len(q) > 120:
        return {}
    for key in data.keys() & {"exception_quote", "window_quote", "activity_quote"}:
        detail = data[key]
        if not isinstance(detail, str) or not detail.strip() or raw.count(detail) != 1 or len(detail) > 240:
            return {}
    return data


_LIST_DATE = r"(?:(?:\d{4}年)?\d{1,2}月)?\d{1,2}[日号]"
_ENUMERATION = re.compile(
    rf"(?:开始|起(?:算|排)?)\s*[，,]\s*(?:即|也就是|分别是)?\s*"
    rf"(?P<dates>{_LIST_DATE}(?:\s*[、,，和与及]\s*{_LIST_DATE})+)")


def _start(quote, raw, today, days, *, previous=None):
    from core.profile_extract import (_FULL_DATE, _WEEKDAY_DATE, _weekday_date, _span_dates,
                                      _quoted_calendar_date, _SPAN_COUNT, _period_count)
    from core.spoken_period import _PAIR, _MD, _year_date, _week_matches
    if not quote.strip() or raw.count(quote) != 1:
        raise ValueError("unbound selection")
    pos = raw.index(quote)
    # 定位用完整引文。核对相邻字符时，句界属于原话，不能把下一句的数字拼到末日上。
    quote = re.sub(rf"(?:{_SEPARATOR}|\s)+$", "", quote)
    if not quote:
        raise ValueError("empty selection")
    # 原表长度已知时，沿用同一期间解析器核对相邻末日。后续仍须匹配天数和星期。
    if previous and (span := _PAIR.match(raw, pos)) and span.end() > pos + len(quote):
        quote = span.group()
    # 同一首日后再次逐日列举时，短引文也不能绕过对原话中每个日号的检查。
    if rows := _ENUMERATION.search(raw, pos):
        begin, end = rows.span("dates")
        limit = pos + len(quote)
        if begin < limit < end or limit > end or _ENUMERATION.search(raw, end):
            raise ValueError("truncated enumeration")
        anchor = quote[:begin-pos].rstrip(" ，,")
        start = _start(anchor, raw[:begin] + raw[end:], today, days)
        items = list(re.finditer(r"(?:(?:(\d{4})年)?(\d{1,2})月)?(\d{1,2})[日号]", rows["dates"]))
        if len(items) != days:
            raise ValueError("duration conflict")
        for i, item in enumerate(items):
            expected = start + timedelta(days=i)
            if (int(item[1] or expected.year), int(item[2] or expected.month), int(item[3])) != (
                    expected.year, expected.month, expected.day):
                raise ValueError("date list mismatch")
        return start
    left, right = raw[:pos], raw[pos+len(quote):]
    head, tail = re.split(_SEPARATOR, left)[-1], re.split(_SEPARATOR, right)[0]
    if (re.search(r"(?:不(?:是|要|能|改|从)|并非|别|原定|上|每|下|这|本|第|大|昨|明年)\s*$", left)
            or re.search(r"(?:不(?:要|必|能|用|会|想|准|同意|希望|许|可|是)|没(?:有)?|别|并非|拒绝|取消|上次|原(?:定|来)|之前|旧的)"
                         r".{0,14}(?:排|移|改|更正|调整|挪|推迟|开始|起点|首日|日期|定|是|为|从|按)", head)
            or re.search(r"(?:不(?:要|能|用|会|想|准|同意|希望)?|没(?:有)?|别|并非|取消|拒绝|原定|原来|旧的?|之前)"
                         r"(?:再|是|把|将|从|改|挪|移|定|排|订|安排|到|为|成|在|于|至|\s)*$", head)
            or re.search(r"取消|不是|并非|不再|不要|别排|改回|原来|原定|之前|作废|说错|写错|记错|旧日期|或|还是", quote)
            or re.search(r"^\s*(?:\d|作废|取消|不算|不对|不行|不合适|不方便|不再|说错|写错|记错|错了|暂定)", right)
            or re.search(r"^\s*(?:到|至|和|与|及|、|或|[-–—~～])\s*(?:\d|[今明后本这下周星礼])", right)):
        raise ValueError("not the new date")
    if any(_period_count(m[1]) != days for m in _SPAN_COUNT.finditer(right)
           if (re.search(r"(?:^|起|开始|[，,]|这|共|排|连续|合计|为期|改成|改为)\s*$", right[:m.start()])
               and not re.search(r"^\s*(?:有|没|在|只|能|要|需要|用|得|可|吃|自|外|上)", right[m.end():]))):
        raise ValueError("duration conflict")
    pair = _PAIR.search(quote)
    literal = list(_FULL_DATE.finditer(quote))
    weekdays = list(_WEEKDAY_DATE.finditer(quote))
    relative = list(re.finditer(r"(?<![大昨明今])[今明后][天日]", quote))
    if (re.search(r"[大昨明今][今明后][天日]", quote)
            or relative and relative[0].start() == 0 and re.search(r"[明今]\s*$", left)):
        raise ValueError("truncated relative day")
    # 序号定位某一天，时长才决定总天数。两者使用同一份已经选定的期间原文。
    positions = [m for m in _DAY.finditer(quote) if m["n"] or m["first"] or m["middle"] or m["end"]]
    if any(_period_count(m[1]) != days for m in _SPAN_COUNT.finditer(quote)
           if not any(p.start() <= m.start() and m.end() <= p.end() for p in positions)):
        raise ValueError("duration conflict")
    if positions and literal and not pair:
        start = _quoted_calendar_date(literal[0][0], quote, raw)
        last, prev_end = -1, 0
        for pos_ref, stamp in zip(positions, literal, strict=True):
            index = _day_index(pos_ref, start, days, today)
            if (last >= index or not prev_end <= pos_ref.start() < pos_ref.end() <= stamp.start()
                    or (last == -1 and index)
                    or _quoted_calendar_date(stamp[0], quote, raw) != start + timedelta(days=index)):
                raise ValueError("date and position disagree")
            last, prev_end = index, stamp.end()
        if ((len(literal) > 1 and last != days - 1) or weekdays or relative or _MD.search(quote)):
            raise ValueError("ambiguous dated positions")
    elif pair:
        if (len(list(_PAIR.finditer(quote))) != 1 or len(literal) > 1 or len(weekdays) > 2
                or not (pair["year"] or not literal) or pair["n"] and _period_count(pair["n"]) != days):
            raise ValueError("multiple ranges")
        start = _year_date(today, pair["m1"], pair["d1"], pair["year"])
        end = date((start + timedelta(days=days-1)).year, int(pair["m2"] or pair["m1"]), int(pair["d2"]))
        if (end != start + timedelta(days=days-1) or pair["join"] in "和与及、" and days != 2
                or not _week_matches(pair["a"], start, today) or not _week_matches(pair["b"], end, today)):
            raise ValueError("period changed")
    elif len(literal) > 1 or len(weekdays) > 1:
        start, end, _, _ = _span_dates(quote, today)
        if end != start + timedelta(days=days-1):
            raise ValueError("period changed")
    elif literal:
        if _MD.search(quote):
            raise ValueError("unmatched month and day")
        start = _quoted_calendar_date(literal[0][0], quote, raw)
    elif token := _MD.search(quote):
        if not token[0].endswith(("日", "号")) or len(list(_MD.finditer(quote))) != 1:
            raise ValueError("incomplete date")
        start = _year_date(today, token["month"], token["day"])
    elif weekdays:
        start = _weekday_date(weekdays[0], today)
    elif relative:
        start = today + timedelta(days="今明后".index(relative[0][0][0]))
    else:
        raise ValueError("no date")
    if (start < today or start > date.max - timedelta(days=max(6, days-1))
            or weekdays and not _week_matches(weekdays[0][0], start, today)
            or len(relative) > 1 or relative and start != today + timedelta(days="今明后".index(relative[0][0][0]))):
        raise ValueError("inconsistent date")
    # 提案不能截去紧邻的年份、星期、月份或第二个日期。
    for pattern in (_FULL_DATE, _PAIR, _WEEKDAY_DATE, _MD):
        for m in pattern.finditer(raw):
            if m.start() < pos+len(quote) and m.end() > pos and (m.start() < pos or m.end() > pos+len(quote)):
                raise ValueError("truncated range")
    if previous and days > 1:
        # 逐日确认时，只有完整的旧日→新日逐项对应才能解释其余日期。
        old = date.fromisoformat(previous)
        pairs = [d + timedelta(days=i) for i in range(days) for d in (old, start)]
        tokens = list(_DATE.finditer(raw))
        if len(tokens) == len(pairs) and tokens[1][0] in quote and all(
                (t := _DAY.fullmatch(m[0].removeprefix(f"{d.year}年"))) and t["month"]
                and (int(t["month"]), int(t["day"])) == (d.month, d.day)
                for m, d in zip(tokens, pairs)):
            return start
    for m in _DATE.finditer(raw):
        if m.end() > pos and m.start() < pos + len(quote):
            if m.start() < pos or m.end() > pos + len(quote):
                raise ValueError("truncated selection")
            continue
        gap = raw[m.end():pos] if m.end() <= pos else raw[pos+len(quote):m.start()]
        if re.search(r"(?:不是|并非|不在|原定|原来|之前|旧的?)\s*$", raw[:m.start()]):
            continue
        if re.search(r"^\s*(?:起[算排]?|开始|为首日|做第一天|当第一天)", raw[m.end():]) or _SHIFT.search(raw[:m.start()]):
            if previous and pair:
                # 已确认整段日期后，逐项重述必须与原表日序完全一致。
                origin = date.fromisoformat(previous)
                source_days = list(_DAY.finditer(re.split(_SEPARATOR, raw[:m.start()])[-1]))
                dest = _DAY.fullmatch(m[0].removeprefix(f"{start.year}年"))
                if (len(source_days) == 1 and dest
                        and _day_index(source_days[0], origin, days, today) == _day_index(dest, start, days, today)):
                    continue
            raise ValueError("another start")
        if not re.fullmatch(r"[\s(（)），,]*(?:也?就是|也?即|应该是|应[是为]|是|对应|当天是)?[\s(（)）]*", gap):
            continue
        if _WEEKDAY_DATE.fullmatch(m[0]):
            agrees = _week_matches(m[0], start, today)
        elif t := _MD.fullmatch(m[0]):
            agrees = (int(t["month"]), int(t["day"])) == (start.month, start.day)
        elif _FULL_DATE.fullmatch(m[0]):
            agrees = _quoted_calendar_date(m[0], m[0], raw) == start
        else:
            agrees = bool(re.fullmatch(r"[今明后][天日]", m[0])) and start == today + timedelta(days="今明后".index(m[0][0]))
        if not agrees:
            raise ValueError("adjacent date mismatch")
    return start


def _target(raw, change, start, days):
    from core.profile_extract import _period_count
    edit = re.compile(r"(?:替?换|改(?:成|为|掉)|替代|改吃|去掉|加上|另加|加一|删掉|取消|不吃|不要吃|不再吃)")
    # 只有整期平移或平移并精准替换一顿，不能悄悄忽略食材、数量或另一餐的新增要求。
    def other_edit(text):
        if q := change.get("start_quote"):
            text = text.replace(q, "【期间】", 1)
        text = re.sub(r"(?:替?换(?:成|为|到)?|改(?:成|为))\s*【期间】", "【期间】", text)
        return bool(edit.search(text) or re.search(r"(?:早|午|晚|[一二两三四五六七八九十]顿)[餐饭]?.{0,6}"
                    r"(?:改到|提前|推迟|挪到|多加|少放|多放|减半)", text))
    if "meal" not in change:
        if other_edit(raw):
            raise ValueError("missing target")
        return {}
    meal = change["meal"]
    if (not isinstance(meal, dict) or set(meal) != {"day", "slot", "old", "new"}
            or type(meal["day"]) is not int or not 1 <= meal["day"] <= days
            or any(not isinstance(meal[k], str) or not re.fullmatch(r"[\w·]{1,20}", meal[k])
                   or edit.search(meal[k]) or re.search(r"别|不要|不许|不用|不必|除外|作废", meal[k])
                   for k in ("old", "new"))
            or meal["old"] == meal["new"]):
        raise ValueError("invalid target")
    requests = list(re.finditer(
        r"第([0-9一二三四五六七八九十两]+)天(?:的)?(早餐|早饭|午餐|午饭|晚餐|晚饭)(?:的)?\s*"
        + re.escape(meal["old"]) + r"\s*(?:(?:替换|换)(?:成|为)?|改(?:成|为))\s*" + re.escape(meal["new"]), raw))
    if len(requests) != 1:
        raise ValueError("unbound meal")
    match, = requests
    before, after = raw[:match.start()], raw[match.end():]
    if (_period_count(match[1]) != meal["day"] or _SLOT[match[2]] != meal["slot"]
            or re.search(r"别|不(?:要|用|能|想|必|许|准|同意|希望|做|再|把|改|是|动)|没有|无法|暂缓|假如|如果|作废|取消|能否|是否",
                         re.split(_SEPARATOR, before)[-1])
            or not re.match(r"^\s*(?:$|[，,。；;！!\n]|就好[了啦]?([，,。！!\n]|$))", after)
            or re.match(r"^[\s，,]*(?:不|别|禁止|作废|算了|取消|仅问|先问|只是问|暂缓|说错)", after)
            or other_edit(before + "。" + after)):
        raise ValueError("unbound meal")
    return dict(target=[(start + timedelta(days=meal["day"]-1)).isoformat(), meal["slot"]],
                old_food=meal["old"], new_food=meal["new"])


_DAY = re.compile(
    r"第(?P<n>[0-9一二三四五六七八九十两]+)天|(?P<middle>正?中间[那这的]?一?天)|(?P<end>最后一?天|末日)"
    r"|(?P<first>首日|头一天)|(?:(?P<month>\d{1,2})月)?(?P<day>\d{1,2})[日号]"
    r"|(?P<week>(?:下下|下|这|本)?(?:周|星期|礼拜)[一二三四五六日天])")
_OMIT = re.compile(
    r"(?:不再?|不用|别|不必|不要|取消|暂停|停掉|去掉|免去|不安排)(?:再|去|安排|当天的?|那天的?)?"
    r"(?P<activity>走路|散步|快走|步行|慢走|走|跑步|慢跑|运动|训练|锻炼|活动)|"
    r"(?P<before>散步|快走|步行|走路|跑步|慢跑|运动|训练|锻炼|活动)(?:就)?(?:取消|暂停|停一次|免了)")
_WALK = {"步行", "走", "走路", "散步", "快走", "慢走"}


_UNCLEAR_EXCEPTION = re.compile(r"倒数|除外|之外|每天|每日|其余都|改回|撤销|不取消|不是|不方便|不能吃|没空|占用")


def _day_index(match, start, days, today):
    """序数、日号和星期都必须在新日历内唯一定位。偶数天没有唯一的中间日。"""
    from core.profile_extract import _period_count
    from core.spoken_period import _week_matches
    if match["n"]:
        index = _period_count(match["n"]) - 1
    elif match["middle"]:
        index = days // 2 if days % 2 else -1
    elif match["first"] or match["end"]:
        index = 0 if match["first"] else days - 1
    else:
        def matches(day):
            if match["week"]:
                return _week_matches(match["week"], day, today)
            return (int(match["month"] or day.month), int(match["day"])) == (day.month, day.day)
        index, = [i for i in range(days) if matches(start + timedelta(days=i))]
    if not 0 <= index < days:
        raise ValueError("ambiguous day")
    return index


def _rest_date(detail, index, prior, start, days):
    from core.menu_redating import _dates
    omission, = list(_OMIT.finditer(detail))
    action = omission["activity"] or omission["before"]
    rows = prior.activity_basis["activity"]["exercise_sessions"]
    old = _dates(prior.activity_basis["plan_start_date"], days)[index]
    matched = [s for s in rows if s.get("date") == old]
    if (not matched or len(matched) == len(rows) or any(
            action not in ("活动", "运动", "锻炼", "训练", s["label"])
            and not (action in {"走", "步行", "走路"} and s["label"] in _WALK) for s in matched)):
        raise ValueError("activity scope")
    return (start + timedelta(days=index)).isoformat()


def _shared_window(raw, change, start, days, prior, today):
    """共同空档只给两位原作者改时刻。保留项目，单日停止及可用边界须另有原文。"""
    from core.profile_extract import _CLOCK, _INTERVAL, _clock_pair, _clock_values
    quote = change["window_quote"]
    (left, right), (begin, end) = _clock_pair(quote)
    slot, = prior.meal_basis["meal_slots"]
    if (not _INTERVAL.fullmatch(quote[left.end():right.start()]) or begin >= end
            or _DAY.search(quote) or _OMIT.search(quote)):
        raise ValueError("invalid shared window")
    window = dict(slot=slot, start=begin, end=end)
    result = dict(window_quote=quote, meal_window=window)
    rest = raw.replace(quote, "", 1)
    if activity := change.get("activity_quote"):
        # 仅限原有动作。时间交给原作者，发布时再与真实提交的动作区间核对。
        index, = {_day_index(d, start, days, today) for d in _DAY.finditer(activity)}
        (a, b), (at, until) = _clock_pair(activity)
        if (activity not in rest or not _INTERVAL.fullmatch(activity[a.end():b.start()])
                or not begin <= at < until <= end or _OMIT.search(activity)):
            raise ValueError("unverified activity interval")
        result["activity_time"] = dict(date=(start + timedelta(days=index)).isoformat(), start=at, end=until)
        rest = rest.replace(activity, "", 1)
    if when := change.get("meal_start_quote"):
        # 由模型选择开餐时刻，工具独立验证每次引文、可用区间及实际结果。
        (token,), (at,) = _clock_values(when, 1)
        if (token.group() != when or not begin <= at < end
                or not any(m.group() == when for m in _CLOCK.finditer(rest))):
            raise ValueError("meal time outside window")
        window["meal_start"] = at
        rest = _CLOCK.sub(lambda m: "" if m.group() == when else m.group(), rest)
    if detail := change.get("exception_quote"):
        if _UNCLEAR_EXCEPTION.search(detail):
            raise ValueError("unbound exception")
        index, = {_day_index(day, start, days, today) for day in _DAY.finditer(detail)}
        result["rest_date"] = _rest_date(detail, index, prior, start, days)
        result["exception_quote"] = detail
        if window.get("meal_start"):
            detail = _CLOCK.sub(lambda m: "" if m.group() == when else m.group(), detail)
        rest = rest.replace(detail, "", 1)
        if _CLOCK.search(detail):
            _, (earliest,) = _clock_values(detail, 1)
            if earliest >= end:
                raise ValueError("empty window")
            window["not_before"] = {result["rest_date"]: earliest}
    if _CLOCK.search(rest) or _OMIT.search(rest):
        raise ValueError("unbound time or cancellation")
    return result


def _exception(raw, change, start, days, prior, today):
    """在组长已提议联合移表后核对可执行的单日例外。不可借此增加动作或替换餐食。"""
    from core.profile_extract import _CLOCK, _INTERVAL, _clock_pair
    if change.get("window_quote"):
        return _shared_window(raw, change, start, days, prior, today)
    q = change["start_quote"]
    text = raw.replace(q, "【期间】", 1)
    if rows := _ENUMERATION.search(raw, raw.index(q)):
        text = text.replace(rows["dates"], "", 1)
    item = change.get("exception_quote")
    details = [m[0] for m in re.finditer(r"[^;；。!?！？\n]+", text) if _CLOCK.search(m[0]) or _OMIT.search(m[0])]
    if not details:
        if (item or _DAY.search(text) or not re.search(r"照旧|不变|原样|保留|沿用", text)
                or re.search(r"休息|停|不练|不跑|不去|提前|缩短|增加|减少", text)):
            raise ValueError("missing exception")
        return {}
    if len(details) != 1 or item and item.strip("，,；;。！! \n") not in details[0]:
        raise ValueError("ambiguous exception")
    detail, = details
    # 只有一个清楚的日序、一个时间窗、至多一项取消授权。引文之外不能另有一天的改动。
    day, = list(_DAY.finditer(text))
    if day[0] not in detail or _UNCLEAR_EXCEPTION.search(detail):
        raise ValueError("unbound exception")
    index = _day_index(day, start, days, today)
    stamp = (start + timedelta(days=index)).isoformat()
    result = {"exception_quote": detail}
    if _CLOCK.search(detail):
        if not (pair := _clock_pair(detail)):
            raise ValueError("unconfirmed time")
        (left, right), (begin, end) = pair
        if (not _INTERVAL.fullmatch(detail[left.end():right.start()]) or begin >= end
                or not re.search(r"吃饭|用餐|就餐|吃[早午晚]|[早午晚][餐饭]", detail)):
            raise ValueError("meal time")
        slots = {key for word, key in _SLOT.items() if word in detail} or set(prior.meal_basis["meal_slots"])
        slot, = slots
        if slot not in prior.meal_basis["meal_slots"]:
            raise ValueError("meal slot")
        result["meal_window"] = dict(date=stamp, slot=slot, start=begin, end=end)
    if _OMIT.search(detail):
        result["rest_date"] = _rest_date(detail, index, prior, start, days)
    elif re.search(r"休息|暂停|取消|不练|不跑|不去|不走|不动|不再|停一次|不安排", text):
        raise ValueError("unverified activity exception")
    return result


def _project_activity(prior, record):
    """只投影可重放的输入。不可把已完成的活动、消耗、一次性时间许可或医疗授权转到新日期。"""
    from agents.fitness_followup import PublishedActivity
    from agents.fitness_schedule import _weekday
    from core.menu_redating import _dates
    basis = deepcopy(prior.activity_basis)
    basis["changed_fields"] = []
    checked = PublishedActivity.model_validate(basis)
    old = _dates(record["previous_start"], record["plan_days"])
    new = _dates(record["plan_start_date"], record["plan_days"])
    move = dict(zip(old, new))
    plan = basis["activity"]
    rows = plan["exercise_sessions"]
    if (checked.plan_start_date != old[0] or sorted(plan["daily_totals"]) != old
            or checked.scope == "activity_log" or not rows or plan.get("activity_log") or plan.get("replaced_exercises")
            or checked.health_flags or checked.constraints.get("knee_injury")
            or any(t.get("date") for t in checked.constraints.get("transitions", ()))
            or any(set(w) != {"start_time", "end_time"} for w in checked.availability_windows or ())
            or prior.published.get("activity") != [
                dict(day=s["date"], time=f"{s['start_time']}–{s['end_time']}", label=s["label"]) for s in rows]):
        raise ValueError("invalid activity origin")
    for row in rows + plan["weekly_schedule_slots"]:
        if row["is_fixed"] or row.get("end_day_of_week"):
            raise ValueError("nonportable activity")
        row["date"] = move[row["date"]]
        row["day_of_week"] = _weekday(row["date"])
    for row in rows:
        row["exercise_kcal"] = None
    basis["plan_start_date"] = new[0]
    if record.get("window_quote"):
        window = record["meal_window"]
        basis["availability_windows"] = [dict(start_time=window["start"], end_time=window["end"])]
    plan["daily_totals"] = {move[d]: {k: None for k in row} for d, row in plan["daily_totals"].items()}
    return PublishedActivity.model_validate(basis).model_dump(mode="json")


def prior_activity_by_position(state):
    """供组长对照新日期下的实际差异，原表时间、日号仍保存在历史发布记录中。"""
    from core.menu_redating import _dates
    record = state.entry_profile["revised_period"]
    old = _dates(record["previous_start"], record["plan_days"])
    new = _dates(record["plan_start_date"], record["plan_days"])
    mapped = dict(zip(old, new))
    return [dict(row, day=mapped[row["day"]]) for row in state.follow_up.published["activity"]]


def revision_hints(state, target, hints):
    """普通追问中的临时日历。沿用正式复核工具和相同的独立回放，不在黑板上冒充新发布。"""
    if target not in {ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE}:
        return
    record = state.entry_profile["revised_period"]
    revision = hints.get("group_discussion", {}).get("revised_period", {})
    revision.update({k: record[k] for k in ("meal_window", "rest_date", "window_quote", "activity_time") if k in record})
    if target == ExpertId.NUTRITIONIST:
        if record.get("window_quote"):
            revision["review"] = ("原餐食已按日序对应到新日期。与教练共用每天的新空档，按用户要求预留活动和转场。"
                                  "只改餐时，多餐先 declare_nutrition_intent revise 列出需调时间的 targets，"
                                  "再逐个 apply_scoped_meal_revision，只传日期、餐别、起止时间和本轮授权原文。")
        elif record.get("meal_window"):
            revision["review"] = "按新日期只用 apply_scoped_meal_revision 调整指定餐时。原场景、食材、做法和份量完全保留。"
        return
    from core.menu_redating import prior_meals_by_position
    if (state.immediate_alerts or state.exercise_reassessment_required or state.entry_profile.get("hold_activity")
            or state.progress.failed or state.progress.degraded or state.pending_conditions
            or any(c.new_condition_text != state.profile.raw_text for c in state.condition_changes)):
        return
    # 只有本次已绑定到日期和餐时的例外可以重放。任何后来的其他变更都不能继承许可。
    basis = _project_activity(state.follow_up, record)
    hints["follow_up_activity_basis"] = basis
    prior = hints["previous_published_turn"]
    prior["meals"] = prior_meals_by_position(state.follow_up)
    prior["activity"] = prior_activity_by_position(state)
    revision["review"] = ("原动作按日序投影到新日期，须重新核验。仅停一天时 review_published_activity 选 revise，"
                          "dates 只列 rest_date，再用 commit_fitness_plan 传 scope=scoped、sessions=[]。"
                          "没有取消动作时用 retain 复核。")
    if record.get("window_quote"):
        revision["review"] = ("以本轮核过的餐时和新的共同空档为准。review_published_activity 选 revise，"
                              "dates 列出需要调时或取消的日期。commit_fitness_plan 传 scope=scoped 和这些日期"
                              "保留的动作，名称和时长不变，跳过 rest_date。")


def _activity_matches(state, result, record):
    from agents.fitness_followup import checked_session_inputs, PublishedActivity
    basis = PublishedActivity.model_validate(_project_activity(state.follow_up, record))
    expected = basis.commit_arguments()
    expected["sessions"] = [s for s in expected["sessions"] if s["date"] != record.get("rest_date")]
    plan = result.structured_artifact
    actual = checked_session_inputs(plan)
    if actual and record.get("window_quote"):
        # 时间由教练选择，工具核验冲突与转场。额外核对每天的动作、时长、授权日期和空档。
        from agents.fitness_schedule import _clock_to_minutes
        window = record["meal_window"]
        if bound := record.get("activity_time"):
            if not any((s.date, s.start_time, s.end_time) == (bound["date"], bound["start"], bound["end"])
                       for s in plan.exercise_sessions):
                return False
        for row in actual["sessions"]:
            if (row["start_time"] < window["start"] or _clock_to_minutes(row["start_time"])
                    + row["duration_min"] > _clock_to_minutes(window["end"])):
                return False
        for data in (actual, expected):
            data["sessions"] = sorted((s["date"], s["exercise"], s["duration_min"]) for s in data["sessions"])
    return (not getattr(plan, "activity_log", None) and not result.conflicts
            and sorted(plan.daily_totals) == sorted(basis.activity.daily_totals)
            and actual == expected)


def hold(state, reason, *, artifact=None, next_step=None):
    entry = state.entry_profile
    entry["calendar_hold"] = {"reason": reason, "change": len(state.condition_changes)}
    if artifact:
        entry["calendar_hold"]["artifact_id"] = artifact
    if next_step or entry.get("joint_reschedule"):
        entry["calendar_hold"]["next_step"] = next_step or "请确认要调整的那一天和需要保留的时段。"
    entry["pending_fields"] = sorted(set(entry.get("pending_fields", ())) | {"plan_window"})
    state._available_menu = None


def apply_revision(state, raw, facts, *, interrupt=False):
    """只重算已经核实的等长期间，禁止通过评论、普通日程或表单补丁改变起点。"""
    from agents.safety_redflags import _FAMILY_REFERENCE
    from core.discussion import enabled
    entry, profile = state.entry_profile, state.profile
    scope = entry.get("team_scope") or {}
    original = getattr(facts, "team", None) or {}
    if (not enabled(state) or state.immediate_alerts or entry.get("cancelled_by_change")
            or entry.get("deferred_choice")):
        return None
    change = original.get("reschedule")
    if scope.get("ask_only") is not False:
        if change == {}:
            hold(state, "本次改期未获核准，未更改原表", next_step="可在原对话继续调整需要保留或取消的安排。")
        return None
    # 本轮提案已有完整且可回放的原文归属时，限定改期核验的输入。
    # 仍须独立验证旧版本、具体目标、冲突、时长、锁定状态及所有专业约束。
    full_text = raw
    if change and original.get("task_source"):
        from core.profile_extract import _TaskSource
        try:
            source = _TaskSource.model_validate(original["task_source"], context=raw)
        except ValueError:
            source = None
        if source and all(v in source.request for k, v in change.items() if k.endswith("_quote")):
            raw = source.request
    if change is None and not _period_change(raw):
        return None
    prior = state.follow_up
    days = profile.plan_days
    if days is None and prior and (prior.meal_basis or {}).get("requested_scope") == "full_week":
        days = 7  # 旧档案须由 redate_meals 逐日复查 21 餐，任意其他缺失的时长仍待确认。
    if not interrupt and (not prior or prior.archived_window or entry.get("first_plan")):
        return None
    joint = bool(prior and prior.activity_basis and prior.meal_basis)
    shared = joint and (change or {}).get("window_quote")
    reason = "还不能确认这次是否把餐食和活动一起移到新日期"
    step = "请确认整表的改期范围和需要保留的部分。"
    try:
        if (not change or not days or original.get("ask_only") is not False or original.get("roles") != scope.get("roles")
                or state.calendar_locked or _FAMILY_REFERENCE.search(raw)
                or _ambiguous(raw, selection=change if shared else None)
                or (joint and scope.get("plan_change"))
                or (not shared and not _period_change(raw, change["start_quote"]))
                or not joint and "window_quote" in change
                or entry.get("invalid_scope") or entry.get("unclear_change") or entry.get("reference_read_only")
                or entry.get("group_reply") and (interrupt or not prior or not prior.meal_basis)
                or entry.get("change_replies") or state.exercise_reassessment_required
                or entry.get("pending_labs") or entry.get("hold_activity") or entry.get("schedule_review_pending")
                or state.quarantined_claims or state.progress.degraded or state.progress.failed
                or any(slot.date for slot in profile.fixed_schedule) or any(slot.date for slot in (facts or {}).get("fixed_schedule", ()))
                or any(c.status != "RESOLVED" for c in state.conflicts.values())):
            raise ValueError("unavailable")
        if interrupt and (prior or (facts.scope or {}).get("disposition") not in ("adjust", "replace")
                          or "calendar" not in (facts.scope or {}).get("domains", ())):
            raise ValueError("not a confirmed adjustment")
        reason = "新首日、列出的日期和原计划天数未能对应"
        step = "请确认连续日期，或说明这次是否要改天数。"
        start = _start(change["start_quote"], raw, state.calendar_today, days,
                       previous=profile.plan_start_date if joint else None)
        if start.isoformat() == profile.plan_start_date and not entry.get("pending_fields"):
            return None
        old = profile.plan_start_date
        target = {}
        projected = None
        if prior and (prior.meal_basis or prior.activity_basis or prior.published.get("meals")
                      or prior.published.get("activity")):
            from core.menu_redating import redate_meals
            if joint:
                reason = "日期已核对，但餐食和活动的改动范围尚未核准"
                step = "请确认要一起移动哪些安排，哪些时段需要例外处理。"
                if (set(scope["roles"]) != {ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE}
                        or scope.get("safety") != "screened" or scope.get("coupled") is not True
                        or original.get("coupled") is not True or original.get("safety") != "screened"
                        or full_text.count(original["quote"]) != 1 or set(facts or {}) - {"constraints"}
                        or "meal" in change or entry.get("group_reply") or entry.get("follow_up_focus")
                        or entry.get("question", {}).get("blocking")):
                    raise ValueError("joint scope")
                reason = "日期已核对，但单日餐时或暂停活动的范围还不明确"
                step = "请指出哪一天、哪顿饭可以用的起止时间，以及当天是否保留活动。"
                target = _exception(raw, change, start, days, prior, state.calendar_today)
                if any(note not in target.get("exception_quote", "") and note not in target.get("window_quote", "")
                       and note not in change.get("activity_quote", "")
                       and note not in profile.constraints for note in facts.get("constraints", ())):
                    raise ValueError("other changes")
                if not shared:
                    _target(_OMIT.sub("", raw), change, start, days)
                reason = "已核对新日期，但无法确认原餐单和活动仍能一同复用"
                step = "请核对是否有已执行的安排、固定日程或另行锁定的餐位。"
                _project_activity(prior, dict(previous_start=old, plan_start_date=start.isoformat(), plan_days=days))
            else:
                if (set(scope["roles"]) != {ExpertId.NUTRITIONIST} or scope.get("safety") != "screened"
                        or scope.get("coupled") or set(facts or {}) - {"constraints", "goals"}
                        or "exception_quote" in change):
                    raise ValueError("edit scope")
                target = _target(raw, change, start, days)
            projected = redate_meals(state, start.isoformat(), days, joint=joint)
            if not projected:
                raise ValueError("unverified base")
        elif "meal" in change or "exception_quote" in change:
            raise ValueError("no prior meal")
        index = len(state.condition_changes)
        eid = "ev_group_shift_" + (str(index) if interrupt else "follow_up")
        if any(e.evidence_id == eid for e in state.evidences):
            raise ValueError("duplicate evidence")
        reference = f"condition_changes.{index}.new_condition_text" if interrupt else "profile.raw_text"
        proof = EvidenceItem(evidence_id=eid, source_type="USER_INPUT", source_ref=reference,
                             snippet=full_text, created_by="user", verification_status="VERIFIED")
        record = dict(anchor=state.calendar_today.isoformat(), previous_start=old, plan_start_date=start.isoformat(),
                      plan_days=days, quote=change["start_quote"], evidence_id=eid, source_ref=reference,
                      selection="reschedule", **target)
        if projected:
            state.follow_up = projected
            entry["redated_menu"] = record
            if joint:
                entry["joint_reschedule"] = True
                scope["show"] = list(dict.fromkeys([*scope.get("show", ()), "meals", "activities"]))
        entry["calendar"] = record
        entry["revised_period"] = record
        state.evidences.append(proof)
        entry.pop("calendar_hold", None)
        pending = set(entry.get("pending_fields", ())) - {"plan_window"}
        if pending:
            entry["pending_fields"] = sorted(pending)
        else:
            entry.pop("pending_fields", None)
        state.profile_manager.assumptions.clear()
        state._available_menu = None
        return record
    except (ValueError, KeyError, AttributeError, TypeError, IndexError, OverflowError):
        if joint:
            hold(state, reason, next_step=step)
        else:
            hold(state, "未能核实新的起止日期或改动范围")
        return None


def updated_profile(profile, record):
    data = profile.model_dump()
    data["plan_start_date"] = record["plan_start_date"]
    data["entry_provenance"] = {**(data.get("entry_provenance") or {}), "calendar": record}
    data["entry_evidence"] = {**(data.get("entry_evidence") or {}), record["evidence_id"]: {
        "quote": record["quote"], "value": record["plan_start_date"], "source_ref": record["source_ref"]}}
    return UserHealthProfile.model_validate(data)


def publication_issue(state, result):
    """专家不能写入日期，但明确报告日期不符时必须中止相关排程。"""
    from core.discussion import enabled
    if (not enabled(state) or result.expert_id not in {ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE}
            or (state.entry_profile.get("team_scope") or {}).get("ask_only") is not False):
        return None
    post = getattr(result, "group_post", {}) or {}
    body = result.chat_message
    if post.get("period_mismatch") is True or re.search(
            r"(?:日期|首日|日历|起始日|计划窗口|起止日).{0,12}(?:错[了误位]|不[符对一致]|未[对改更]|仍是旧|没[有能]?[改对更])"
            r"|(?:旧日期|旧日历|日期不匹配|错了[一二两三四五六七\d]+天)"
            r"|(?:没能|未能|还没|无法).{0,6}(?:调|改|移|换|挪)(?:到|成|为).{0,14}(?:日期|那几天|那天|日|号)", body):
        return "专家指出实际日期和用户要求尚未对齐"
    joint = bool(state.entry_profile.get("joint_reschedule"))
    if result.expert_id == ExpertId.NUTRITIONIST and (record := state.entry_profile.get("redated_menu")):
        from core.menu_redating import valid_redated_edit
        if not valid_redated_edit(state.follow_up, result, record.get("target"),
                                  old_food=record.get("old_food"), new_food=record.get("new_food"),
                                  joint=joint, meal_window=record.get("meal_window")):
            if joint:
                return "新餐时和原餐食未能同时通过核对，原表没有改动"
            return "新日期与指定餐次未能同时核实，原表没有改动"
    if joint and result.expert_id == ExpertId.FITNESS_SCHEDULE:
        try:
            if _activity_matches(state, result, state.entry_profile["revised_period"]):
                return None
        except (ValueError, KeyError, AttributeError, TypeError, IndexError, OverflowError):
            pass
        return "活动复核未能同时满足新日历、暂停日期和原来的时段要求"
    return None
