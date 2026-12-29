"""核验模型明确提交的多日多段固定占用。原话只用于比对，不补写缺漏项目。"""

from __future__ import annotations

from datetime import date, timedelta
import re

from core.periodic_schedule import has_periodic_rule
from core.schemas import ProfilePatch
from tools.quoted_numbers import literal_value


_WEEK = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_WEEKDAY = r"(?:周|星期|礼拜)[一二三四五六日天]"
_DAY = re.compile(
    rf"(?P<iso>(?<!\d)\d{{4}}-\d\d-\d\d(?!\d))(?:\s*(?P<open>[（(])?(?P<annotation>{_WEEKDAY})(?(open)[）)]))?"
    rf"|(?P<week>下下|下|这|本|每)?(?P<weekday>{_WEEKDAY})|(?P<daily>每个?工作日|工作日|每日|每天)")
_SEPARATOR = re.compile(r"[、，,]?(?:以及|和|与|及|还有|加上)?")
_SHARED = r"(?:都(?:是|有)?|均(?:为|有)?|各(?:自)?|每[天日](?:都|均)?)"
_SUBJECT = r"(?:我(?:本人|自己)?|本人)?"
_SELF_CONTEXT = re.compile(
    r"(?:我(?:本人|自己)?|本人)(?:目前|现在|这周|本周|正在)?(?:在|到)"
    r"[\u4e00-\u9fffA-Za-z0-9]{1,28}[，,]")
_OTHER_OWNER = re.compile(
    r"我们|大家|同组|同伴|队友|搭档|他人|别人|人家|小组|班长|组长|老师|领导|负责人|同学|学[长姐]|"
    r"(?:小|老|阿)[\u4e00-\u9fff](?=要|负责|来|去|值|监|签到|上班|开会)")
_INDIRECT = re.compile(
    r"代班|替|转达|转发|转告|委托|通知|告诉|听|说|写|问|有人|要求|原来|之前|先前|假定|打算|"
    r"查看|看到|看了|收到|拿到|代报|让|给|指派|但|然而|却|只是|后来|其实|本来|曾经|的排班")
_LEAD = re.compile(_SUBJECT + _SHARED + "?" + _SUBJECT +
                   r"(?:需要|必须|须要|要|得|有|是|为|去|参加|要参加|安排了|上|去上|在上|正在|在)?")
_FRAME = re.compile(_SUBJECT + _SHARED + "?" + _SUBJECT + r"(?:从|自|时间是|时段是)?")
_EXCEPTION = re.compile(
    r"分别|轮流|轮换|交替|二选一|任选|其中|例外|除外|除了|除去|只有|仅限|取消|改期|变动|改为|改到|改成|"
    r"弄错|说反|更正|改口|撤销|挪到|不用|不必|不需要|不算|并非|不确定|推迟|假如|假设|如果|可能|也许|"
    r"空出来|腾出来|有空|空着|没课|用不着|能抽身|无须|并不|不再|没有安排|代替|转达|转告|"
    r"改了|不是|没了|不去了|不参加|可用|还没定|待定|不一定|轮着|交错|暂停|停了|有变|放假|"
    r"调到|调成|调了|改在|改掉|改回|改下|改一下|推后|提前了|换班|代班|请假|撤掉|不对|有误|算了|"
    r"免了|免去|错了|写反|记反|不成立|无效|没定|不作数|不作准|没有这回事|没这回事|不是真的|"
    r"不来|不在岗|要改|只算|只剩|临时调整|临时变更")
_DUTY_REF = re.compile(
    r"值[守班]|签到|打卡|排班|上班|在岗|轮班|占用|固定|日程|时段|空档|上课|有课|开会|"
    r"前面|上面|刚才|所说|前述|上述|那[天段场次个]|这[几段场次个]|[一二两三四五六七八九十\d]+段|"
    r"[上下]午|早上|晚上|[今明后]天|[0-9]+[月日号]")
_OTHER_REQUEST = re.compile(
    r"预算|费用|餐[费钱单食]|[早午晚三]餐|[早午晚]饭|吃|食堂|外卖|食材|菜|元|块钱|"
    r"散步|快走|走走|走路|锻炼|运动|跑步|训练|花费|总价|价格|比价")
_NOT_EVENT = re.compile(
    r"休息|午休|休假|休班|放假|自由|空窗|闲暇|机动|自选|备选|课余|时段|时间|个人支配|"
    r"场地|地点|[想请问]|^[我在是要有到从去得均各都需]$|^(?:本人|自己|白天|上午|下午|晚上|中午)$")
_COUNT = re.compile(r"(?:这|那|共|一共)?([一二两三四五六七八九十百\d]+)(?:天|段|场|次)")
_AVOID = re.compile(r"(?:这|那|共|一共)?([一二两三四五六七八九十百\d]+)(?:段|场|次)(?:都|均)?(?:要|请)?避开")
_FIELD_NAMES = {"date", "day_of_week", "label", "is_fixed", "start_time", "end_time", "end_day_of_week"}


def _weekday(name):
    return _WEEK["一二三四五六日".index(name[-1].replace("天", "日"))]


def _context_ok(prefix, before, after, label):
    """本人背景可以在引文外，仍逐句核实归属。另一项明确请求中的限定词不修饰值班。"""
    from core.profile_extract import _CLOCK, _NOT_BUSY

    prefix = re.sub(r"\s+", "", prefix)
    if not re.fullmatch(_SUBJECT, prefix) and (
            not _SELF_CONTEXT.fullmatch(prefix) or _NOT_BUSY.search(prefix)
            or _OTHER_OWNER.search(prefix) or _INDIRECT.search(prefix) or _EXCEPTION.search(prefix)):
        return False
    for text in (before, after):
        for clause in re.split(r"[，,;；。!?！？\n]", text):
            part = re.sub(r"\s+", "", clause)
            if not part:
                continue
            linked = (label in part or _DUTY_REF.search(part) or _CLOCK.search(part)
                      or any(not day["daily"] for day in _DAY.finditer(part)))
            # 即使未逐字重复事项，后文的撤回、例外、空档或改口也可能指向这份日程。
            if _EXCEPTION.search(part) and (linked or not _OTHER_REQUEST.search(part)):
                return False
            if linked and re.search(
                    r"不(?:用|去|做|再|是|必|值|上|开|签|需)|没[有了]|无须|免[签值]|空出|轮到|换人|"
                    r"(?:归|属于|由|是)(?!我|本人).{1,8}(?:的$|负责|接手|代[替班])", part):
                return False
            if linked and _OTHER_OWNER.search(part) or label in part and (_NOT_BUSY.search(part) or _INDIRECT.search(part)):
                return False
    return True


def _calendar(head, tokens):
    from core.profile_extract import ScheduleMismatch

    if len(tokens) == 1 and tokens[0]["daily"]:
        return [(day, None) for day in (_WEEK[:5] if "工作日" in tokens[0][0] else _WEEK)]
    days = []
    for i, token in enumerate(tokens):
        if token["daily"] or bool(token["iso"]) != bool(tokens[0]["iso"]):
            raise ScheduleMismatch("day")
        if token["iso"]:
            day = _WEEK[date.fromisoformat(token["iso"]).weekday()]
            if token["annotation"] and _weekday(token["annotation"]) != day:
                raise ScheduleMismatch("day")
        else:
            day = _weekday(token["weekday"])
            if i and token["week"] and token["week"] != tokens[0]["week"]:
                raise ScheduleMismatch("day")
        if i:
            link = re.sub(r"\s+", "", head[tokens[i-1].end():token.start()])
            if link in ("到", "至", "-", "–", "—", "~", "～") and len(tokens) == 2 and not token["iso"]:
                left, right = _WEEK.index(days[0][0]), _WEEK.index(day)
                days.extend((_WEEK[(left+j) % 7], None) for j in range(1, (right-left) % 7))
            elif not _SEPARATOR.fullmatch(link):
                raise ScheduleMismatch("day")
        days.append((day, token["iso"]))
    if len(days) < 2 or len(set(days)) != len(days):
        raise ScheduleMismatch("day")
    return days


def _event_matches(label, lead, tail, days, count, *, recurring):
    """事项可前置或后置，余下的词只能表达主语、共有关系、语气或时段位置。"""
    from core.profile_extract import _EMPTY_LABEL, _NOT_BUSY, ScheduleMismatch

    def compact(s):
        return re.sub(r"\s+", "", s).strip("，,：:")

    lead, tail = compact(lead), compact(tail)
    if _NOT_BUSY.search(re.sub("每天|每日", "", lead + tail)):
        raise ScheduleMismatch("quote")
    label = compact(label)
    if not recurring and not re.search(_SHARED, (lead + tail).replace(label, "")):
        raise ScheduleMismatch("day")
    for match in _COUNT.finditer(lead + tail):
        if literal_value(match[1]) != (days if match[0].endswith("天") else count):
            raise ScheduleMismatch("day")
    lead, tail = _COUNT.sub("", lead), _COUNT.sub("", tail)
    if (not re.search(r"[a-zA-Z\u4e00-\u9fff]", label) or _EMPTY_LABEL.fullmatch(label)
            or _NOT_EVENT.search(label) or _DAY.search(label) or _OTHER_OWNER.search(label)):
        raise ScheduleMismatch("label")

    def event(phrase):
        before, _, after = phrase.partition(label)
        # “要签到值班”的事项可以逐字取“签到值班”或“值班”，不能截成只占用签到的几分钟。
        if label in {"值班", "值守", "上岗", "上班"}:
            before = re.sub(r"(?:签到|打卡|报到)$", "", before)
        return (label in phrase and _LEAD.fullmatch(before)
                and re.fullmatch(r"(?:的?时间|时间是|时段是|从|在|为|定在)?", after))

    if not (event(lead) and _FRAME.fullmatch(tail) or event(tail) and _FRAME.fullmatch(lead)):
        raise ScheduleMismatch("label")


def _separate_sleep(text):
    """同句中的独立入睡、起床时间不构成第二段值班。保留所有原始字符位置。"""
    from core.profile_extract import _clock_pair

    if "睡" not in text or "起" not in text:
        return text
    for part in re.finditer(r"[^，,]+", text):
        pair = _clock_pair(part[0])
        if not pair:
            continue
        (a, b), _ = pair
        if (re.fullmatch(r"\s*(?:我\s*)?(?:平时|每天|每日|一般|通常|习惯)?\s*", part[0][:a.start()])
                and re.fullmatch(r"\s*(?:入睡|睡觉|睡)\s*、?\s*(?:次日|第二天|翌日)?\s*", part[0][a.end():b.start()])
                and re.fullmatch(r"\s*起(?:床|来)?\s*", part[0][b.end():])):
            # 只剔除句首或句末的完整睡眠分句。不能借一段睡眠拼接不相邻的两个值班片段。
            if part.start() == 0:
                n = min(len(text), part.end() + 1)
                return " " * n + text[n:]
            if part.end() == len(text):
                return text[:part.start()-1] + " " * (len(part[0]) + 1)
    return text


def _bound_dates(raw, anchor, sentence, head, tokens, begin):
    """两种跨句表达必须在原始引文里绑定到同一份日期清单，不把短期的每天扩大到整周。"""
    from core.profile_extract import _WEEKDAY_DATE, _span_dates, ScheduleMismatch
    from core.spoken_period import _PAIR, _year_date, _week_matches
    if not anchor:
        return None
    if tokens[0]["daily"] in ("每日", "每天"):
        previous = list(re.finditer(r"[^;；。!?！？\n]+", raw[:sentence.start()]))
        if not previous:
            return None
        lead = previous[-1]
        named = list(_WEEKDAY_DATE.finditer(lead[0]))
        if len(named) != 2 or not re.search(r"这?两天|这?2天|这两日|这2日", lead[0]):
            return None
        if (begin > lead.start() + named[0].start() or _OTHER_OWNER.search(lead[0])
                or _EXCEPTION.search(lead[0]) or re.search(r"还是|或者?|他们|她们|之前|先前|转述|朋友|同事|原来", lead[0])
                or _DAY.search(raw[:lead.start()]) or _DAY.search(lead[0][named[-1].end():])):
            raise ScheduleMismatch("quote")
        first, last, _, _ = _span_dates(lead[0], anchor)
        if last != first + timedelta(days=1):
            raise ScheduleMismatch("day")
    elif pair := _PAIR.search(head):
        if (not pair["a"] or not pair["b"] or len(tokens) != 2 or len(list(_PAIR.finditer(head))) != 1
                or begin > sentence.start() + pair.start() or not re.fullmatch(_SUBJECT, head[:pair.start()].strip())
                or pair["n"] or pair["join"] not in "和与及、"):
            raise ScheduleMismatch("day")
        first = _year_date(anchor, pair["m1"], pair["d1"], pair["year"])
        last = first + timedelta(days=1)
        if (first < anchor or last.month != int(pair["m2"] or pair["m1"]) or last.day != int(pair["d2"])
                or not _week_matches(pair["a"], first, anchor) or not _week_matches(pair["b"], last, anchor)):
            raise ScheduleMismatch("day")
    else:
        return None
    return [(_WEEK[x.weekday()], x.isoformat()) for x in (first, last)]


def validated_blocks(value: list[dict], quote: str, raw: str, *, anchor=None) -> list[dict] | None:
    """返回模式与 _validated 一致。单段、独立陈述或日内周期规则仍交给原校验器。"""
    from agents.safety_redflags import _FAMILY_REFERENCE
    from core.profile_extract import (_CLOCK, _INTERVAL, _UNBOUND, ScheduleMismatch, _clock_minutes, _clock_pair)

    if not isinstance(quote, str) or not quote.strip() or raw.count(quote) != 1:
        raise ScheduleMismatch("quote")
    begin = raw.index(quote)
    end = begin + len(quote)
    found = None
    for sentence in re.finditer(r"[^;；。!?！？\n]+", raw):
        if sentence.end() <= begin or sentence.start() >= end:
            continue
        text = _separate_sleep(sentence.group())
        clocks = list(_CLOCK.finditer(text))
        if len(clocks) < 4 or has_periodic_rule(text):
            continue
        head = text[:clocks[0].start()]
        tokens = list(_DAY.finditer(head))
        if len(tokens) > 1 and not tokens[0]["daily"] and tokens[-1]["daily"] in ("每日", "每天"):
            tokens.pop()  # 前面已经列明星期，这里的“每天”只说明重复关系。
        if len(tokens) < 2 and not (tokens and tokens[0]["daily"]):
            continue
        if found is not None:
            raise ScheduleMismatch("day")
        found = (sentence, text, head, tokens, clocks)
    if not found:
        return None

    sentence, text, head, tokens, clocks = found
    first_day = sentence.start() + tokens[0].start()
    if (begin > first_day or begin > sentence.start() and raw[begin:first_day].strip()
            or _FAMILY_REFERENCE.search(raw) or _UNBOUND.search(raw)
            or raw[sentence.end():sentence.end()+1] in ("?", "？")):
        raise ScheduleMismatch("quote")
    if not isinstance(value, list) or not value or any(
            not isinstance(row, dict) or set(row) - _FIELD_NAMES or row.get("is_fixed") is not True
            or row.get("end_day_of_week") is not None for row in value):
        raise ScheduleMismatch("fields")
    parsed = ProfilePatch.model_validate({"fixed_schedule": value}).model_dump(mode="json")["fixed_schedule"]
    label = parsed[0]["label"]
    if label not in quote or any(row["label"] != label for row in parsed):
        raise ScheduleMismatch("label")
    bound = _bound_dates(raw, anchor, sentence, head, tokens, begin)
    dates = bound or _calendar(head, tokens)
    if len(clocks) % 2:
        raise ScheduleMismatch("hours")
    pairs = []
    for left, right in zip(clocks[::2], clocks[1::2], strict=True):
        pair = _clock_pair(text[left.start():right.end()])
        if (not pair or not _INTERVAL.fullmatch(text[left.end():right.start()])
                or _clock_minutes(right) is None or pair[1][0] >= pair[1][1]):
            raise ScheduleMismatch("hours")
        pairs.append(tuple(pair[1]))
    pairs.sort()
    if any(first[1] > second[0] for first, second in zip(pairs, pairs[1:])):
        raise ScheduleMismatch("hours")
    repeated = []
    for left, right in zip(clocks[1:-1:2], clocks[2::2], strict=True):
        link = re.sub(r"\s+", "", text[left.end():right.start()])
        repeated.append(link.startswith(label))
        if repeated[-1]:
            link = link[len(label):]
        if not link or not _SEPARATOR.fullmatch(link):
            raise ScheduleMismatch("hours")
    lead = head[tokens[-1].end():]
    after = text[clocks[-1].end():]
    tail = re.split("[，,]", after if label in lead else after.lstrip("，,"), maxsplit=1)[0].rstrip()
    if any(repeated) and (not all(repeated) or tail.strip() != label):
        raise ScheduleMismatch("label")
    duty_end = sentence.start() + clocks[-1].end() + (after.index(tail) + len(tail) if tail else 0)
    context_prefix = head[:tokens[0].start()]
    if bound and (named := re.search(r"(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]", context_prefix)):
        context_prefix = context_prefix[:named.start()]
    if (end < duty_end or _EXCEPTION.search(raw[first_day:duty_end])
            or not _context_ok(context_prefix, raw[:sentence.start()], raw[duty_end:], label)):
        raise ScheduleMismatch("quote")
    expected = {(day, iso, start, stop) for day, iso in dates for start, stop in pairs}
    for total in _AVOID.finditer(raw):
        if literal_value(total[1]) != len(expected):
            raise ScheduleMismatch("hours")
    _event_matches(label, lead, tail, len(dates), len(expected), recurring=bool(tokens[0]["daily"]))
    if bound:
        by_day = dict(bound)
        for row in parsed:
            day = by_day.get(row["day_of_week"])
            if not day or row.get("date") not in (None, day):
                raise ScheduleMismatch("day")
            row["date"] = day
    submitted = {(r["day_of_week"], r.get("date"), r["start_time"], r["end_time"]) for r in parsed}
    if len(parsed) != len(expected) or submitted != expected:
        raise ScheduleMismatch("day" if {(d, iso) for d, iso, *_ in submitted} != set(dates) else "hours")
    return parsed
