"""核对由接待模型选中的本人期间。无年份时不从一条约会或天气描述猜计划首日。"""
from __future__ import annotations

from datetime import date, timedelta
import re


_MD = re.compile(r"(?<![\d年])(?P<month>\d{1,2})\s*月\s*(?P<day>\d{1,2})(?![\d:：])(?:\s*[号日])?")
_PAIR = re.compile(
    r"(?<![\d年])(?:(?P<year>\d{4})\s*年\s*)?(?P<m1>\d{1,2})\s*月\s*(?P<d1>\d{1,2})(?!\d)\s*[日号]?\s*"
    r"(?P<a>(?:下下|下|这|本)?(?:周|星期|礼拜)[一二三四五六日天])?\s*"
    r"(?:(?:起|开始)[，, ]*(?:(?:这|共|连续)?(?P<n>[0-9一二三四五六七八九十两]+)天)?)?\s*"
    r"(?P<join>和|与|及|、|到|至|[-–—~～])\s*(?:(?P<m2>\d{1,2})\s*月\s*)?"
    r"(?P<d2>\d{1,2})(?!\d)\s*[日号]\s*(?P<b>(?:下下|下|这|本)?(?:周|星期|礼拜)[一二三四五六日天])?")
_NEG = re.compile(r"去年|上个?月|明年|不确定|待定|可能|也许|大概|不要(?:排|安排|选|在|\d)|别排|还是|或|每年|假如|如果|比如|不是")
_TODAY = {"今天": "today", "今日": "today", "明天": "tomorrow", "明日": "tomorrow",
          "后天": "day_after_tomorrow", "后日": "day_after_tomorrow"}
RELATIVE_OFFSETS = {"today": 0, "tomorrow": 1, "day_after_tomorrow": 2}
_WHEN = re.compile("|".join(_TODAY))


def _week_matches(text, first, today):
    if not text:
        return True
    expected = {"本": 0, "这": 0, "当": 0, "下": 1, "下下": 2}
    qualifier = re.match("下下|下|这|本|当", text)
    if qualifier and (first-today).days + today.weekday() - first.weekday() != expected[qualifier[0]] * 7:
        return False
    day = text[-1].replace("天", "日")
    return first.weekday() == (int(day) - 1 if day.isascii() and day.isdigit() else "一二三四五六日".index(day))


def _check_anchor(source, start, today):
    shifts = list(_WHEN.finditer(source))
    if shifts:
        if (len(shifts) != 1 or start != today + timedelta(days=RELATIVE_OFFSETS[_TODAY[shifts[0][0]]])):
            raise ValueError("relative date mismatch")
    if re.search(r"(?:这|本)(?:个)?(?:周|星期|礼拜)(?![一二三四五六日天])", source):
        if start.isocalendar()[:2] != today.isocalendar()[:2]:
            raise ValueError("not in the current week")
    if re.search(r"(?<!下)下(?:个)?(?:周|星期|礼拜)(?![一二三四五六日天])", source):
        if start.isocalendar()[:2] != (today + timedelta(days=7)).isocalendar()[:2]:
            raise ValueError("not in next week")


def _matches_start(row, start, today, first):
    value, quote = row["value"], row["quote"]
    if value in RELATIVE_OFFSETS:
        return any(_TODAY[m[0]] == value for m in _WHEN.finditer(quote)) and (
            today + timedelta(days=RELATIVE_OFFSETS[value]) == start)
    if value == "weekday" or first and value == first:
        return bool(first and first in quote)
    return value in ("month_day", start.isoformat()) and _MD.search(quote)


def _year_date(today, month, day, year=None):
    # 跨年时只认明确年份或近两周内即将到来的元月，不把任意过期日期往后滚一年。
    first = date(int(year or today.year), int(month), int(day))
    if not year and today.month == 12 and first.month == 1:
        candidate = first.replace(year=today.year+1)
        if (candidate-today).days <= 14:
            return candidate
    return first


def _month_days(raw, today, windows, periods):
    from core.profile_extract import _FULL_DATE, _WEEKDAY_DATE, _period_count, _SPAN_COUNT
    candidates = list(_PAIR.finditer(raw))
    if not candidates and not any(_MD.search(i["quote"]) for i in windows + periods):
        return None
    if len(candidates) > 1:
        raise ValueError("multiple calendar proposals")
    if not candidates:
        if len(windows) != 1:
            raise ValueError("no date selection")
        window, = windows
        token = _MD.search(window["quote"])
        if not token or len(list(_MD.finditer(raw))) != 1 or not token.group().endswith(("日", "号")):
            raise ValueError("missing exact date")
        start = _year_date(today, token["month"], token["day"])
        first = _WEEKDAY_DATE.search(window["quote"])
        if (start < today or first and not _week_matches(first[0], start, today)
                or not _matches_start(window, start, today, first[0] if first else None)):
            raise ValueError("date mismatch")
        _check_anchor(window["quote"], start, today)
        if periods:
            period, = periods
            length = period["value"]
            if (type(length) is not int or not 1 <= length <= 366
                    or not any(_period_count(m[1]) == length for m in _SPAN_COUNT.finditer(period["quote"]))):
                raise ValueError("invalid duration")
        else:
            # 没有提案不能自选时长。只确认日期，时长沿用入口原有策略。
            return window, None, start.isoformat(), None
        return window, period, start.isoformat(), length
    pair, = candidates
    if any(m.start() < pair.start() or m.end() > pair.end() for pattern in (_MD, _FULL_DATE)
           for m in pattern.finditer(raw)):
        raise ValueError("other dates")
    start = _year_date(today, pair["m1"], pair["d1"], pair["year"])
    end = date(start.year, int(pair["m2"] or pair["m1"]), int(pair["d2"]))
    count = (end - start).days + 1
    if (start < today or not 2 <= count <= 366 or pair["join"] in "和与及、" and count != 2
            or pair["n"] and _period_count(pair["n"]) != count
            or not _week_matches(pair["a"], start, today) or not _week_matches(pair["b"], end, today)):
        raise ValueError("conflicting calendar interval")
    source = next(s.group() for s in re.finditer(r"[^;；。!?！？\n]+", raw) if s.start() <= pair.start() < s.end())
    _check_anchor(source, start, today)
    if any(_period_count(m[1]) != count for m in _SPAN_COUNT.finditer(source)
           if re.search(r"(?:这|共|排|连续|合计|为期)\s*$", source[:m.start()])):
        raise ValueError("inconsistent day count")
    proof = next((row for row in windows + periods if pair.group().strip() in row["quote"]), None)
    if not proof:
        raise ValueError("no explicit range binding")
    if windows:
        if pair["year"] and windows[0]["value"] == start.isoformat():
            from core.profile_extract import _quoted_calendar_date
            _quoted_calendar_date(start.isoformat(), windows[0]["quote"], raw)
        elif not _matches_start(windows[0], start, today, pair["a"]):
            raise ValueError("unmatched start")
        window = windows[0]
    else:
        window = dict(proof, path="plan_window", value=start.isoformat() if pair["year"] else "month_day")
    if periods:
        period, = periods
        if (type(period["value"]) is not int or period["value"] != count or
                pair.group().strip() not in period["quote"] and not any(
                    _period_count(n[1]) == count for n in _SPAN_COUNT.finditer(period["quote"]))):
            raise ValueError("unmatched period length")
    else:
        period = dict(proof, path="plan_duration", value=count)
    return window, period, start.isoformat(), count


_JOIN = re.compile(r"\s*(?:[、，,和与及至到–—~～-])?\s*")
_DETAIL = re.compile(
    r"居家|在家|在校|在学校|[在去到]公司|办公室|办公|上班|通勤|上课|有课|课程|早课|早八|开会|有会|会议|值班|排练|"
    r"出差|加班|例外|休息日|到岗|出门|返校|就诊|复诊|接送|签到|值守|"
    r"(?:[0-9一二两三四五六七八九十]+(?:点|时|[:：]\d{2})|[0-9]+到[0-9]+点)")
_CHANGE = re.compile(r"改成|改为|改到|换成|调整到|开始排|开始安排|开始算|起算|只排|只安排|重新排|从头排|排期|首日|日期不对")
_COUNT_WORD = re.compile(r"[0-9一二三四五六七八九十百两]+\s*天")
_EXPLICIT_START = re.compile(r"\s*(?:开始|起)(?!床|身|早|居|跑)")
_BAD_PERIOD = re.compile(r"室友|朋友|同事|邻居|别人|代问|转述|参考例|举例|只问|仅咨询|先不排|不要安排|不(?:是|用|再)排|"
                         r"(?:日期|首日|时间|日子|这几天|哪天|排期).{0,4}(?:待定|可能有变|不确定|还没定|没想好)")


def _weekday_groups(text):
    """相邻的星期表达组成一组；中间隔了语句的星期分别核对。"""
    from core.profile_extract import _WEEKDAY_DATE
    groups = []
    for token in _WEEKDAY_DATE.finditer(text):
        if not groups or not _JOIN.fullmatch(text[groups[-1][-1].end():token.start()]):
            groups.append([])
        groups[-1].append(token)
    return groups


def _clause(raw, group):
    before = re.split("[，,。；;！？!?\n]", raw[:group[0].start()])[-1]
    after = re.split("[，,。；;！？!?\n]", raw[group[-1].end():], maxsplit=1)[0]
    return before, after


def _detail(raw, group):
    before, after = _clause(raw, group)
    if _CHANGE.search(before + after) or _EXPLICIT_START.match(after):
        return False
    if re.match(r"\s*(?:(?:这|共|连续|一共)\s*)?[0-9一二三四五六七八九十百两]+\s*天", after):
        return False
    return bool(_DETAIL.search(before + after))


def background_weekdays(raw, windows):
    """单独的约会或工作星期没有代替模型选择计划首日的权限。"""
    from core.profile_extract import _FULL_DATE
    groups = _weekday_groups(raw)
    return (not windows and groups and not _FULL_DATE.search(raw) and not _MD.search(raw)
            and all(_detail(raw, group) for group in groups))


def _covers(row, raw, start, end):
    q = row["quote"]
    left = raw.index(q)
    return left <= start and end <= left + len(q)


_RELATIVE_PAIR = re.compile(r"([今明后][天日])\s*(和|与|及|、|到|至|[-–—~～])\s*([今明后][天日])")
_DAY_OBJECT = re.compile(r"\s*(?:一整天|这一天|一天|的)?\s*(?:[早中午晚三两][餐饭]|餐单|食谱|活动|散步|运动|计划)")
_DAY_REF = re.compile(r"(?:那一天|那天|当天|这一天)(?:就|请|只)?(?:替我|给我|帮我)?(?:排|安排|定)?")
_NOT_SELECTED = re.compile(
    r"假如|如果|比如|假设|举例|待定|不确定|也许|可能|哪天|要不要|(?:或(?:者)?|还是)\s*[今明后大下周]|取消|改期|作废|"
    r"不是|并非|不从|不选|先不排|别排|不用排|不要排|只问|先别排|不打算|不考虑|不安排|不想排|别从|不要从")
_OTHER_OWNER = re.compile(r"室友|舍友|朋友|同事|同学|邻居|别人|他人|代问|转述|[他她]的|[爸妈哥姐弟妹]的")


def relative_request(raw):
    """只用于发现漏报和冲突。日期、时长和执行决定仍须由模型分别提供。"""
    days = list(_WHEN.finditer(raw))
    if not days:
        return False
    for day in days:
        before, after = _clause(raw, [day])
        if (_EXPLICIT_START.match(after) or _DAY_OBJECT.match(after)
                or re.match(r"\s*(?:请|就|想|只)?(?:给我|帮我)?(?:排|安排|制定)", after)
                or re.search(r"(?:只排|安排|排好|帮我排|给我排|首日是|从)\s*$", before)
                or _RELATIVE_PAIR.match(raw, day.start()) and not _detail(raw, [day])):
            return True
    return any(_DAY_OBJECT.match(raw[t.end():]) or _CHANGE.search(_clause(raw, [t])[0])
               for t in _DAY_REF.finditer(raw))


def check_relative(value, quote, raw, *, grounded=False):
    """在原句坐标上复核所选相对日，不能截掉相邻限定词或把别人的餐单当成本人选择。"""
    left = raw.index(quote)
    tokens = [m for m in _WHEN.finditer(raw) if left <= m.start() and m.end() <= left + len(quote)]
    if not tokens or not any(_TODAY[m[0]] == value for m in tokens):
        raise ValueError("unverified relative date")
    if grounded:
        if any(raw[:m.start()].endswith(("大", "明", "今")) for m in tokens):
            raise ValueError("truncated relative date")
        if not _RELATIVE_PAIR.search(raw) and any(_TODAY[m[0]] != value for m in _WHEN.finditer(raw)):
            raise ValueError("more than one relative date")
        return
    if not _RELATIVE_PAIR.search(raw):
        for other in _WHEN.finditer(raw):
            if _TODAY[other[0]] == value:
                continue
            head, tail = _clause(raw, [other])
            if _EXPLICIT_START.match(tail) or _DAY_OBJECT.match(tail) and not _NOT_SELECTED.search(head):
                raise ValueError("different relative start")
    for m in tokens:
        if _TODAY[m[0]] != value:
            continue
        head, tail = _clause(raw, [m])
        if (re.search(r"[大明今]+$|(?:不|别|不要|排除|除了|错在|推迟到)\s*$", head)
                or _NOT_SELECTED.search(head + m[0] + tail)
                or re.match(r"\s*(?:之后|以后|之前|以前|以外|之后再定|不排|不用排|不要排|先不排|再说)", tail)
                or _OTHER_OWNER.search(head) or _OTHER_OWNER.match(tail)):
            raise ValueError("uncertain relative date")
    if re.search(r"(?:给|帮|为|代)(?:我)?(?:的)?(?:朋友|室友|同事|同学|别人|[他她爸妈哥姐弟妹]+)(?:排|定|做|安排|制定|规划|准备)", raw):
        raise ValueError("another person's plan")


def _relative_span(context, raw, today, windows, periods):
    from core.profile_extract import _confirmed_fact
    pair = _RELATIVE_PAIR.search(raw)
    if not context.allowed:
        return None
    if not pair:
        if windows and any(i.get("value") in tuple(RELATIVE_OFFSETS) for i in windows):
            counts = list(selection_counts(raw))
            if counts and relative_request(raw) and (len(periods) != 1
                    or not _confirmed_fact(periods[0], raw) or type(periods[0]["value"]) is not int
                    or any(n != periods[0]["value"] for n in counts)):
                raise ValueError("unconfirmed relative length")
        return None
    if not any(_WHEN.search(i["quote"]) for i in windows + periods if isinstance(i.get("quote"), str)):
        return None
    if (len(windows) != 1 or len(periods) != 1 or len(list(_WHEN.finditer(raw))) != 2
            or not _valid_selection(context, raw, windows, periods)
            or not any(_covers(i, raw, pair.start(), pair.end()) for i in windows + periods)):
        raise ValueError("unbound relative interval")
    window, period = windows[0], periods[0]
    first = _TODAY[pair[1]]
    n = RELATIVE_OFFSETS[_TODAY[pair[3]]] - RELATIVE_OFFSETS[first] + 1
    check_relative(first, window["quote"], raw, grounded=context.grounded)
    if (window["value"] != first or n < 2 or n != 2 and pair[2] in "和与及、"
            or type(period["value"]) is not int or period["value"] != n
            or any(count != n for count in selection_counts(raw))
            or not (_covers(period, raw, pair.start(), pair.end())
                    or any(count == n for _, count in _counts(period["quote"])))):
        raise ValueError("inconsistent relative interval")
    start = today + timedelta(days=RELATIVE_OFFSETS[first])
    if start > date.max - timedelta(days=6):
        raise ValueError("invalid planning window")
    return window, period, start.isoformat(), n


def _counts(text):
    """先遮住星期，避免把“周四两天”的“四两”读成一整个数。"""
    from core.profile_extract import _WEEKDAY_DATE, _period_count, _SPAN_COUNT
    text = _WEEKDAY_DATE.sub(lambda m: " " * len(m.group()), text)
    for count in _SPAN_COUNT.finditer(text):
        if re.match(r"\s*(?:的)?(?:餐费|饭钱|伙食费|预算|最多|限额|不超|不多于|不超过)", text[count.end():]):
            continue
        yield count, _period_count(count[1])


def selection_counts(text):
    """仅核查明确属于期间的天数，不把一天的价格或两天一次的频率当作总长。"""
    from core.profile_extract import _WEEKDAY_DATE
    for token, count in _counts(text):
        prefix = text[:token.start()].rstrip()
        if (re.search(r"(?:这|共|排|连续|合计|为期|开始|起)\s*$", prefix)
                or any(w.end() == len(prefix) for w in _WEEKDAY_DATE.finditer(prefix))):
            yield count


def _valid_selection(context, raw, windows, periods):
    from agents.safety_redflags import _FAMILY_REFERENCE
    from core.profile_extract import _FULL_DATE, _WEEKDAY_DATE, _confirmed_fact, _unbound_period
    rows = windows + periods
    if (len(windows) > 1 or len(periods) > 1 or not context.allowed
            or not all(_confirmed_fact(row, raw) for row in rows)):
        return False
    if context.grounded:
        # 完整的任务来源和本轮委托已在入口确认。此处只核对日期、数量和引文。
        return True
    # 以原话中确实被选中的日期为锚。前置语境防止截掉“昨天说”等限定，
    # 后续咨询即使没用标点，也不属于这份日期证据。跨句撤销、归属与日期冲突另核。
    anchors = [m for pattern in (_FULL_DATE, _PAIR, _MD, _WEEKDAY_DATE, _WHEN) for m in pattern.finditer(raw)
               if any(_covers(row, raw, m.start(), m.end()) for row in rows)]
    if not anchors:
        return False
    first = min(anchors, key=lambda m: m.start())
    before, _ = _clause(raw, [first])
    end = max(m.end() for m in anchors)
    selected = before + raw[first.start():end]
    return not (_FAMILY_REFERENCE.search(raw) or _unbound_period(raw, before + first[0])
                or _BAD_PERIOD.search(raw) or _NEG.search(selected)
                or re.search(r"不要|每周|每星期|上周|上星期|上礼拜", selected)
                or _NEG.match(raw[end:].lstrip()) or raw[end:end+1] in ("?", "？"))


def _check_other_groups(raw, today, start, length, groups):
    for group in groups:
        if _detail(raw, group):
            # “周二、周四例外”不是五天期间的第二次枚举。显式周次仍不得指向另一周。
            for token in group:
                if token["week"] and not any(
                        _week_matches(token[0], start + timedelta(days=i), today) for i in range(length)):
                    raise ValueError("different named week")
            continue
        before, after = _clause(raw, group)
        if (_CHANGE.search(before + after) or _EXPLICIT_START.match(after) or len(group) != length
                or any(not _week_matches(token[0], start + timedelta(days=i), today)
                       for i, token in enumerate(group))):
            raise ValueError("conflicting repeated weekdays")


def _repeated_start(raw, today, windows, periods):
    from core.profile_extract import _period_weekday, _weekday_date, _span_dates
    groups = _weekday_groups(raw)
    if len(groups) == 1 and len(groups[0]) == 1:
        token = groups[0][0]
        if _EXPLICIT_START.match(raw[token.end():]):
            counts = list(selection_counts(raw))
            if periods and any(n != periods[0]["value"] for n in counts):
                raise ValueError("conflicting selected lengths")
            return None
    if len(groups) < 2:
        return None
    # 先说“周二、周四要上课”，再指定“下周一开始排五天”时，同样只采用排期那一组。
    index = next((i for i, group in enumerate(groups) if not _detail(raw, group)), None)
    if index is None:
        return None
    primary = groups[index]
    first = primary[0]
    anchored = len(primary) == 1 and _EXPLICIT_START.match(raw[first.end():])
    if not anchored and len(primary) != 2:
        return None
    if not windows and anchored:
        # 沿用原有的单提案规则，仅接受本身已含星期、起点和完整时长的周期提案。
        if shared := _period_weekday(periods, raw):
            windows = [shared]
    if len(windows) != 1 or len(periods) != 1:
        raise ValueError("missing weekday proposal")
    window, period = windows[0], periods[0]
    n = period["value"]
    if (type(n) is not int or not 1 <= n <= 366
            or not _covers(window, raw, first.start(), first.end())):
        raise ValueError("invalid repeated duration")
    start = _weekday_date(first, today)
    offset = max(raw.rfind(c, 0, first.start()) for c in "，,。；;！？!?\n") + 1 if index else 0
    end = groups[index + 1][0].start() if index + 1 < len(groups) else len(raw)
    main = raw[offset:end]
    if start > date.max - timedelta(days=max(6, n - 1)):
        raise ValueError("period would overflow")
    if not anchored:
        last = primary[-1]
        span = raw[first.start():last.end()]
        left, right, _, _ = _span_dates(span, today)
        if (start != left or (right - left).days + 1 != n
                or not any(_covers(row, raw, first.start(), last.end()) for row in (window, period))):
            raise ValueError("unverified weekday range")
    else:
        last = first
    counts = list(_counts(main))
    if (any(count != n for _, count in counts) or any(count != n for count in selection_counts(raw))
            or not (any(_covers(period, raw, offset + m.start(), offset + m.end()) for m, _ in counts)
                    or not anchored and _covers(period, raw, first.start(), last.end()))):
        raise ValueError("length not bound to selected dates")
    if (window["value"] not in ("weekday", first.group()) and not
            (first["week"] == "下" and start.weekday() == 0 and window["value"] == "next_calendar_week")):
        raise ValueError("unmatched repeated start")
    _check_anchor(main, start, today)
    _check_other_groups(raw, today, start, n, groups[:index] + groups[index + 1:])
    return window, period, start.isoformat(), n


def _named_day(raw, offset):
    """核对紧接年月日的星期，包括空格和成对括号，保留原文坐标。"""
    from core.profile_extract import _WEEKDAY_DATE
    lead = re.compile(r"\s*([（(]?)\s*").match(raw, offset)
    week = _WEEKDAY_DATE.match(raw, lead.end())
    if week is None:
        return None, offset
    end = week.end()
    if lead[1]:
        closing = re.compile(r"\s*([）)])").match(raw, end)
        if not closing or (lead[1], closing[1]) not in (("（", "）"), ("(", ")")):
            raise ValueError("unclosed weekday")
        end = closing.end()
    return week, end


def _named_range(context, raw, today, windows, periods):
    from core.profile_extract import _FULL_DATE, _SPAN_END, _SPAN_JOIN, _quoted_calendar_date
    dates = list(_FULL_DATE.finditer(raw))
    if not dates:
        return None
    one = dates[0]
    first_week, pos = _named_day(raw, one.end())
    join = _SPAN_JOIN.match(raw, pos)
    if not join:
        others = [group for group in _weekday_groups(raw)
                  if not first_week or group[0].start() != first_week.start()]
        if len(dates) == 1 and others and _EXPLICIT_START.match(raw[pos:]):
            if not windows or not periods or not _valid_selection(context, raw, windows, periods):
                raise ValueError("unbound date with additional weekdays")
            window, period = windows[0], periods[0]
            start = _quoted_calendar_date(one.group(), one.group(), raw)
            n = period["value"]
            if (start < today or type(n) is not int or not 1 <= n <= 366
                    or start > date.max - timedelta(days=max(n - 1, 6))
                    or first_week and not _week_matches(first_week[0], start, today)
                    or _quoted_calendar_date(window["value"], window["quote"], raw) != start
                    or not any(count == n for _, count in _counts(period["quote"]))
                    or any(count != n for count in selection_counts(raw))
                    or not context.grounded and _NEG.search(raw[:pos])):
                raise ValueError("inconsistent date with additional weekdays")
            _check_anchor(re.split("[，,。；;！？!?\n]", raw[:pos])[-1], start, today)
            _check_other_groups(raw, today, start, n, others)
            return window, period, start.isoformat(), n
        return None
    two = _FULL_DATE.match(raw, join.end()) or _SPAN_END.match(raw, join.end())
    if not two:
        return None
    last_week, endpos = _named_day(raw, two.end())
    if not (first_week or last_week):
        return None
    if not _valid_selection(context, raw, windows, periods):
        raise ValueError("unconfirmed dated range")
    if (any(m.start() < one.start() or m.end() > endpos for m in dates + list(_MD.finditer(raw)))
            or not any(_covers(row, raw, one.start(), two.end()) for row in windows + periods)):
        raise ValueError("unbound range")
    first = _quoted_calendar_date(one.group(), one.group(), raw)
    if two.re == _FULL_DATE:
        last = _quoted_calendar_date(two.group(), two.group(), raw)
    else:
        last = first.replace(month=int(two[1] or first.month), day=int(two[2]))
    n = (last - first).days + 1
    if (first < today or first > date.max - timedelta(days=6) or not 2 <= n <= 366
            or join[1] in ("和", "与", "及", "、") and n != 2
            or any(t and not _week_matches(t[0], day, today) for t, day in ((first_week, first), (last_week, last)))):
        raise ValueError("calendar and named weekday disagree")
    groups = _weekday_groups(raw)
    others = [group for group in groups if not (group[0].start() >= one.start() and group[-1].end() <= endpos)]
    _check_other_groups(raw, today, first, n, others)
    source = next(s for s in re.finditer(r"[^;；。!?！？\n]+", raw) if s.start() <= one.start() < s.end())
    _check_anchor(source.group(), first, today)
    if (not context.grounded and (any(_NEG.search(x) for x in re.split("[，,]", source.group()) if re.search(r"\d{4}", x))
            or raw[source.end():source.end()+1] in ("?", "？"))
            or any(count != n for _, count in _counts(source.group()))):
        raise ValueError("conflicting calendar qualifiers")
    if not windows or not periods:
        return None  # 已有单项完整日期提案交由原有规则处理，不在此补写相邻字段。
    window, period = windows[0], periods[0]
    if not (first_week and _covers(window, raw, first_week.start(), first_week.end())
            and window["value"] in ("weekday", first_week[0])):
        if _quoted_calendar_date(window["value"], window["quote"], raw) != first:
            raise ValueError("different full start")
    through = period["value"] == {"through": last.isoformat()}
    if not ((type(period["value"]) is int and period["value"] == n or through)
            and (_covers(period, raw, one.start(), two.end()) or not through
                 and any(count == n for _, count in _counts(period["quote"])))):
        raise ValueError("different full duration")
    return window, period, first.isoformat(), n


def spoken_span(context, raw, today, windows, periods):
    """仅在用户指定执行期间且模型确实选中完整引文时返回首日和长度。"""
    from core.profile_extract import _FULL_DATE, _WEEKDAY_DATE
    if not (_FULL_DATE.search(raw) or _MD.search(raw) or _WEEKDAY_DATE.search(raw)):
        if selected := _relative_span(context, raw, today, windows, periods):
            return selected
    if named := _named_range(context, raw, today, windows, periods):
        return named
    pair = _PAIR.search(raw)
    if _FULL_DATE.search(raw) and not (pair and pair["year"] and pair["a"] and pair["b"]):
        return None
    month_days = bool(_PAIR.search(raw) or any(_MD.search(r["quote"]) for r in windows + periods
                                              if isinstance(r.get("quote"), str)))
    groups = _weekday_groups(raw)
    repeats = len(groups) > 1 or (groups and len(groups[0]) == 1
                                 and _EXPLICIT_START.match(raw[groups[0][0].end():]))
    if not month_days and not repeats:
        return None
    if not _valid_selection(context, raw, windows, periods):
        raise ValueError("unconfirmed spoken period")
    if month_days:
        return _month_days(raw, today, windows, periods)
    return _repeated_start(raw, today, windows, periods)


def explicit_unbound_range(raw, windows=(), *, shared=None):
    """仅用作阻止默认为今天的保护。绝不由此创建日期或执行权限。"""
    from core.profile_extract import _FULL_DATE, _date_join
    if not windows and not shared and relative_request(raw):
        return True
    if full := _FULL_DATE.search(raw):
        try:
            _, end = _named_day(raw, full.end())
        except ValueError:
            return True
        if (_PAIR.search(raw) or _date_join(raw, full)
                or re.match(r"\s*[和与及、到至–—~～-]\s*\d", raw[end:])):
            return True
        return not windows and bool(_EXPLICIT_START.match(raw[end:]))
    if _PAIR.search(raw) or re.search(r"\d{1,2}\s*月\s*\d{1,2}\s*[号日]\s*(?:起|开始)", raw):
        return True
    for group in _weekday_groups(raw):
        before, after = _clause(raw, group)
        if _detail(raw, group):
            continue
        if len(group) > 1:
            return True
        if _EXPLICIT_START.match(after):
            if windows:
                token = group[0]
                return (len(windows) != 1 or windows[0].get("value") not in
                        ("weekday", token[0], "next_calendar_week", "current_calendar_week")
                        or not isinstance(windows[0].get("quote"), str)
                        or raw.count(windows[0]["quote"]) != 1
                        or not _covers(windows[0], raw, token.start(), token.end()))
            if shared:
                continue
            # 仅缺日期提案时保护指定起点。只说排几天、或说哪天上课，都不是选期。
            return bool(_COUNT_WORD.search(raw[group[0].end():]) or re.search(r"排|餐单|计划", before + after))
    return False


def agrees_with_start(quote, raw, value, today):
    """一个起点带两个相邻日期限定时逐一验算，不能只取其一。"""
    from core.profile_extract import _FULL_DATE, _ONCE, _WEEKDAY_DATE, _schedule_date
    first = date.fromisoformat(value)
    left = raw.index(quote)
    tokens = sorted((m for pattern in (_FULL_DATE, _ONCE, _WEEKDAY_DATE) for m in pattern.finditer(raw)),
                    key=lambda m: m.start())
    has_date = _FULL_DATE.search(raw) or _MD.search(raw)
    try:
        for token in tokens:
            if token.re == _FULL_DATE:
                _, end = _named_day(raw, token.end())
            elif token.re == _WEEKDAY_DATE and not has_date:
                end = token.end()
            else:
                continue
            if _EXPLICIT_START.match(raw[end:]) and _schedule_date(token[0], today) != first:
                return False
        # 只核对同一天的两种写法，保留“周三周四”等两个独立日子的原有区间规则。
        for a, b in zip(tokens, tokens[1:]):
            if (a.re == b.re or left >= b.end() or left + len(quote) <= a.start()
                    or not re.fullmatch(r"\s*[（(]?\s*", raw[a.end():b.start()])):
                continue
            for token in (a, b):
                if token.re == _WEEKDAY_DATE:
                    if not _week_matches(token[0], first, today):
                        return False
                elif _schedule_date(token[0], today) != first:
                    return False
    except (ValueError, OverflowError):
        return False
    return True
