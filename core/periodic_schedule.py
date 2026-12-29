"""核对同日周期占用，逐段检查明确提议的活动，不从占用空隙主动创建日程。"""
from dataclasses import dataclass
import re

from tools.quoted_numbers import literal_value


PROMPT = """
在明确范围内反复短暂占用时，区分外层在场范围与真正不可用的区间。本人说了日期或星期、范围及规则时，
提交 fixed_schedule，一项写明整段 start_time、end_time、is_fixed=true，同时加
repeat={"every_minutes":周期分钟数,"busy_minutes":每个周期开头占用分钟数,"last_minutes":每个周期结尾占用分钟数}。
没有头段或尾段的填0。每小时或每个钟头从钟面整点起算，即使在场范围从半点起。label 逐字摘录占用动作或不可用表述。
quote 必须连续覆盖本人、日期、整段起止和完整的重复规则。不要补写日期和星期。
也可在同一数组逐段列全所有实际占用，不要把整段在场时间报成固定占用或可用窗口。不能明确时请勿猜测。"""

CONFIRM_PROMPT = """
若上轮是周期性值守，本轮本人逐段确认同一天可用的具体时间，只问建议而无新安排，才在 facts 中另报一次
available_window，value 为按原文排序的多个 ["HH:MM","HH:MM"] 数组，quote 复制整条本轮原话，
包含日期、明确可用的依据和所有限制。不是每段都可用、有新占用或指代不清则不要报。"""

_NUMBER = r"(?:[0-9]{1,2}|[一二两三四五六七八九十]{1,3})"
_RULE = re.compile(
    rf"(?:每逢|每到|逢|每个|每)(?P<cycle>整点(?:[和及与、]半点)?|半点[和及与、]整点|"
    rf"(?:半个?)?(?:小时|钟头)|{_NUMBER}分钟)")
_SELF = r"(?:我(?:本人|自己)?|本人)"
_MENTION = re.compile(r"^@[^\s，,。]{1,16}[\s，,]+")
_INDIRECT = re.compile(r"同事|朋友|老师|同伴|别人|搭档|人家|小组|我们|领导|负责人|说|听|替|代为|转达|轮流|轮换|交替")
_LENGTH = rf"(?:{_NUMBER}分钟|[一两二三]刻钟)"
_DURATION = re.compile(rf"(?P<head>.*?)(?P<position>开头|最开始|起始|最初|最前|前|头|最后|末尾)的?(?P<minutes>{_LENGTH})"
                       rf"(?:[和及与、](?:最后|末尾)的?(?P<last>{_LENGTH}))?(?P<tail>.*)")
_DUTY = re.compile(r"^(?:都|均|各)?(?:需要|须要|必须|要|需|得|须)")
_BUSY = re.compile(r"脱不开身|走不开|不能离岗|必须在岗|不能走开|没空|不得离岗|"
                   r"(?:坐住|坐着|站着|站住|保持静止|保持姿势)不动")
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_DIFFERENT = r"个不同的?(?:钟头|小时)"
_UNITS = rf"(?:次|段|组|{_DIFFERENT})"
_COUNT = re.compile(rf"(?<![0-9一两二三四五六七八九十百])(?P<count>{_NUMBER}){_UNITS}[，,、]?"
                    rf"(?:每[次段组]|各)(?:抽|留|用|做)?(?P<duration>{_LENGTH})")
_OUTPUT = re.compile(r"(?:请|再|帮我)?(?:把)?(?:具体)?(?:时间|时刻|动作)(?:和|、|以及)"
                     r"(?:具体)?(?:坐着|站着|原地)?(?:怎么做|怎么动|动作|做法)(?:说清楚|讲清楚|写明|告诉我)")
_REMAINDER = re.compile(r"^(?:其[他余]|剩下|剩余|别的)的?(?:时候|时间|时段)")
_SEATED = re.compile(r"(?:我)?(?:都|也)?(?:(?:不能|不得|不许)离座|(?:只能|只可|必须|需要|要|得)?(?:坐着|保持坐姿|原地坐着|"
                     r"坐在(?:原地|原位|座位|工位|椅子|岗位)上?))")
_STANDING = re.compile(r"(?:我)?(?:都)?(?:只能|只可|必须|需要|要|得)?(?:在?原地|在原位|在工位上?)?"
                       r"(?:站着|站立|保持站姿|站姿)(?:活动|舒展|伸展|做)?")
_NO_FLOOR = re.compile(r"(?:别(?:让我)?|不要(?:让我)?|不想|不能)(?:躺|坐|趴|跪)(?:在|到)?地(?:面)?上?")
_HANDS = re.compile(r"(?:我)?(?:(?:双|两)?手(?:都)?(?:必须|需要|要|得|需)?"
                    r"(?:保持空闲|空着|留在(?:原位|键盘上|工作位置)|不能离开键盘|"
                    r"(?:能|可以)?(?:马上|随时|立即)(?:能|可以)?(?:继续|恢复|接着|回到)?(?:工作|打字|敲键盘|操作键盘|接手工作))"
                    r"|(?:不要|不能|不许)(?:用|占用)(?:双|两)?手)")
_EXTRA_DUTY = re.compile(
    r"全程|整段|整个(?:上|下|晚)?午|始终|一直|例外|除外|除了|除去|另有|另外|改为|取消|临时|有时|"
    r"中途|中间|期间还|还(?:有|需|要|得)|同时(?:有|需|要|得)|前半|后半|最后一(?!刻钟|分钟)|第一(?:次|段|个)|"
    r"禁止(?:活动|运动)|不能(?:活动|运动|动弹|休息|分心)|不可(?:活动|运动|休息)|不许动|不得动|"
    r"不要(?:再)?排|别(?:再)?排|不(?:能|用|再)?安排|不(?:能|用|再)?排|无法(?:活动|运动|安排|做)|不能做|做不了|"
    r"会议|开会|中断|暂停|仅限|只在|仅在|只能在|提前|推后|连续|间隔|轮班|换班|占用")


def has_periodic_rule(text):
    return bool(_RULE.search(re.sub(r"\s+", "", text)))


def joined_duty_text(raw):
    """在场说明紧接周期规则时等长替换句号，后续仍核验日期、本人及完整引文。"""
    if not has_periodic_rule(raw):
        return raw
    return re.sub(r"[。；;](?=\s*" + _RULE.pattern + ")", "，", raw)


def _minutes(clock):
    if not isinstance(clock, str) or not _CLOCK.fullmatch(clock):
        raise ValueError("clock")
    hour, minute = map(int, clock.split(":"))
    return 60 * hour + minute


def _duration(word):
    return int(literal_value(word[:-2])) * (15 if word.endswith("刻钟") else 1)


def duty_statement(text):
    """仅明确的不可抽身表达可在否决检查前整体识别，其他否定仍须拒绝。"""
    return _BUSY.sub("值守", text)


def _work_limit(clause):
    """只剥离完整的地点、姿势或手部要求。不能删去未知尾句、否定、例外或另一项工作。"""
    clause = _REMAINDER.sub("", re.sub(r"\s+", "", clause))
    if _SEATED.fullmatch(clause):
        return "seated"
    if _HANDS.fullmatch(clause):
        return "hands"
    if _STANDING.fullmatch(clause):
        return "standing"
    if _NO_FLOOR.fullmatch(clause):
        return "no_floor"
    return None


def periodic_duty(text):
    """同句里，重复占用的引文可以止于完整的规则与动作。"""
    clauses = re.split("([，,])", text)
    while len(clauses) > 1 and _work_limit(clauses[-1]):
        del clauses[-2:]
    return "".join(clauses).rstrip()


def distinct_hours_match(raw, starts):
    """只在本人要求不同钟头时逐段比较钟面小时。"""
    return (not re.search(_DIFFERENT, re.sub(r"\s+", "", raw))
            or len({v[:2] for v in starts}) == len(starts))


def activity_explanation_matches(raw, plan, reply, count, duration):
    """明示次数、时长及工位限制必须和已提交的动作一致。"""
    reply = re.sub(r"[\s*]+", "", reply)
    per_session = (rf"(?:每(?:次|段|组)(?:做|持续|为)?|各(?:原地)?(?:站着|坐着|站姿|坐姿)?"
                   rf"(?:舒展|活动|拉伸|踏步)?)({_LENGTH})")
    if (any(_duration(n) != duration for n in re.findall(per_session, reply))
            or any(int(literal_value(n)) != count for n in re.findall(
                rf"(?:安排|共做|一共|总共|分成|共安排)了?({_NUMBER})(?:次|段|组)", reply))
            or re.search(rf"(?:额外|再|另外)(?:加|做|排|安排|补|练)({_NUMBER})(?:次|段|组)", reply)):
        return False
    if not distinct_hours_match(raw, [s.start_time for s in plan.exercise_sessions]):
        return False
    # “值守时坐住不动”和“活动只能站着”分属两个时间段，不能彼此替代。
    request = re.sub(r"[^;；。!?！？\n]+", lambda m: m[0][len(periodic_duty(m[0])):]
                     if has_periodic_rule(m[0]) else m[0], joined_duty_text(raw))
    clauses = re.split(r"[，,;；。!?！？\n]", re.sub(r"[^\S\n]+", "", request))
    limits = {_work_limit(part) for part in clauses}
    hands = "hands" in limits
    seated = "seated" in limits or re.search(r"坐姿|坐着|坐在原位|原地坐", request)
    standing = "standing" in limits or re.search(r"站姿|站着|站立", request)
    if not (hands or seated or standing or "no_floor" in limits):
        return True
    # 原有单纯的活动申请可能只提供时段；明确指定工位时还需正面证据。
    workstation = hands or any(_REMAINDER.match(part) for part in clauses)
    if hands and not re.search(r"(?:手(?:臂)?(?:都)?(?:(?:留在|放在|放回|不离开|在)(?:原位|键盘|工作位置|桌面|工位)|"
                               r"保持空闲|不用动|不动|空着|(?:可以|可|能)?随时(?:能|可以)?(?:工作|打字|操作|接手))|"
                               r"(?:不用|无需|不必|不占用)(?:双|两)?手)", reply):
        return False
    for session in plan.exercise_sessions:
        movement = session.label + session.guide.get("cue", "")
        instruction = re.sub(r"(?:无需|不必|不用|不需要|不要|避免)(?:起身|离座|站立|摆臂)(?:或摆臂)?", "",
                             movement + "。" + reply)
        if standing or "no_floor" in limits:
            action = re.sub(r"(?:无需|不用|不必|不需要|不要|避免)(?:躺下|躺地上|坐下|下地|趴下|跪下)", "", instruction)
            if re.search(r"躺|卧|趴|跪|地板|垫上|瑜伽垫", action):
                return False
            if standing and (seated or not re.search(r"站姿|站着|站立", action)
                             or re.search(r"坐姿|坐着|坐下做|散步|快走|跑步|走动|跳跃", action)):
                return False
        if seated and (re.search(r"起身|离座|站立|站起|快走|散步|走动|跳跃|跑步", instruction)
                       or workstation and not re.search(r"坐姿|坐位|坐着|坐稳|坐在|椅上", movement)):
            return False
        if hands and (not re.search(r"脚|足|腿|膝|踝|踏步", movement)
                      or re.search(r"哑铃|弹力带|握住|握紧|抓住|摆臂|抬手|举手|双手(?:扶|握|撑|举|抬)|推举|"
                                   r"(?:双臂|手臂|胳膊)(?:向|抬|举|伸|展开|摆)", instruction)):
            return False
    return True


def _clock(minutes):
    return f"{minutes // 60:02}:{minutes % 60:02}"


def request_shape(raw):
    """只核对一次明确的段数与单段时长，省略、约数和二选一都不可推算。"""
    text = re.sub(r"\s+", "", raw)
    request, = _COUNT.finditer(text)
    if (re.search(r"大约|约|至少|至多|最多|最少|左右|或|也许|可能|大概|差不多|两三|三四|四五|任意", text)
            or len(re.findall(rf"{_NUMBER}{_UNITS}", text)) != 1):
        raise ValueError("ambiguous count")
    count, minutes = int(literal_value(request["count"])), _duration(request["duration"])
    if not (count >= 1 and minutes >= 1):
        raise ValueError("invalid count")
    return count, minutes


def goal_matches(goals, count, duration):
    """只能有一个明确的活动目标，若另列动作说明，不给它增加新的活动权限。"""
    items = [item for item in goals["value"] if not _OUTPUT.fullmatch(re.sub(r"\s+", "", item))]
    return (len(items) == 1 and len(goals["value"]) <= 2 and request_shape(items[0]) == (count, duration)
            and request_shape(goals["quote"]) == (count, duration))


def check_request(raw):
    """整条申请只能含一个值守规则，拒绝遗漏其他占用、例外、延时或前后缓冲。"""
    text = re.sub(r"[^\S\n]+", "", joined_duty_text(raw))
    # “不能占用双手”限定动作，“动作说明”是输出要求，均不表示另一项时间占用或转述。
    text = re.sub(r"[^，,;；。!?！？\n]+", lambda m: "" if _work_limit(m[0]) else m[0], text)
    # 只有直接限定周期内动作的“一直”才不扩大到整个值守期间。
    bounded = re.sub(r"((?:分钟|刻钟)(?:都|均|各)?(?:必须|需要|要|得|须))一直(?=[一-龥]{1,12}[，,。；;!！?？\n]|[一-龥]{1,12}$)",
                     r"\1", text)
    if len(list(_RULE.finditer(text))) != 1 or _EXTRA_DUTY.search(bounded):
        raise ValueError("additional constraint")
    duty, = (sentence for sentence in re.split(r"[;；。!?！？\n]", text) if _RULE.search(sentence))
    rest = text.replace(duty, "", 1)
    # 与坐姿要求在同一句的「不能走开」只限定地点。值守原句中的同一说法仍表示实际占用。
    for sentence in re.split(r"[;；。!?！？\n]", rest):
        if _COUNT.search(sentence) and re.search(r"坐姿|坐着|坐在原位|原地坐", sentence):
            local = re.sub(r"(?:(?<=，)|(?<=,))(?:我)?(?:不能走开|不能离岗|不得离岗)(?=[，,]|$)", "", sentence)
            rest = rest.replace(sentence, local, 1)
    # 将明确提出的活动本身留在原处，以免“我要做两次，每次八分钟”被截断成另一项工作。
    rest = _OUTPUT.sub("", _COUNT.sub("活动", rest)).replace("动作说明", "")
    for part in re.split(r"[，,;；。!?！？\n]", rest):
        if (_REMAINDER.match(part) or re.match(
                r"^(?:我|本人|(?:双|两)?手)?(?:也|都)?(?:必须|需要|务必|只能|不能|不得|得|要)"
                r"(?!轻|安静|简单|具体|告诉我|给我|安排|做活动|活动)", part)):
            raise ValueError("additional duty")
    if (_BUSY.search(rest) or _INDIRECT.search(rest)
            or re.search(rf"{_LENGTH}|小时|钟头|时段|整点|半点|日程|值守|值班|忙|离不开|没时间|[0-9]+[月日号]", rest)):
        raise ValueError("additional schedule")
    return request_shape(raw)


def check_windows(source, count, duration, windows):
    """核对当前原话中的具体窗口。只读续问不从这些时段产生固定日程。"""
    if not isinstance(windows, list) or len(windows) != count:
        raise ValueError("windows")
    previous_end = -1
    for pair in windows:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("window shape")
        start, end = map(_minutes, pair)
        if start < previous_end or end - start != duration or not source.contains_free_interval(start, end):
            raise ValueError("window conflict")
        previous_end = end


def describes_spare_hour(text, start, end, hour, activities, windows, duration, reserved, occupied):
    """“三点那段也放得下”只能指向一个未选的核准空档，并且须有足够的活动及过渡时间。"""
    possible = [(a, b) for a, b in windows if _minutes(a) // 60 == hour and _minutes(b) <= (hour + 1) * 60]
    if len(possible) != 1:
        return False
    a, b = possible[0]
    if any(a < stop and b > begin for begin, stop in activities) or _minutes(b) - _minutes(a) < duration + reserved:
        return False
    prefix = re.split(r"[。！？；;!?\n]", text[:start])[-1].strip()
    suffix = re.split(r"[。！？；;!?\n]", text[end:], maxsplit=1)[0].strip()
    if prefix or not (note := re.fullmatch(
            r"(?:的|那|那个|那一)?(?:段|空档|空当|时段)(?:也|同样)(?:放得下|够用|可用|能用)"
            r"(?:[，,](?P<why>.+))?", suffix)):
        return False
    reason = note["why"]
    if not reason or re.fullmatch(r"(?:但|不过)?(?:这次|本次)?(?:不选用|未选用|不选|不安排|仅作备选)", reason):
        return True
    # 只有明确选择了前几段或后几段时，才能核对“为什么没选”中的序号。
    chosen = re.fullmatch(rf"(?:但|不过)(?P<side>前|后)(?P<n>{_NUMBER})(?:次|段|个)(?:空档|空当|时段)"
                          rf"(?P<why>[^，,]*)[，,](?:所以)?(?:我)?(?:优先)?选(?:了)?这(?P<pick>{_NUMBER}|些|几)段",
                          re.sub(r"\s+", "", reason))
    if not chosen or re.search(r"改|换|取消|再做|加做|补|新增|提前|推迟|不|没|例外|还要|另|运动|禁|再练", chosen["why"]):
        return False
    n = int(literal_value(chosen["n"]))
    if chosen["pick"] not in ("些", "几") and int(literal_value(chosen["pick"])) != n:
        return False
    expected = sorted(windows)[:n] if chosen["side"] == "前" else sorted(windows)[-n:]
    if re.search(r"分钟|刻钟|小时|钟头", chosen["why"]):
        wait = re.fullmatch(rf"前(?:都|均)?(?:要|需|得)?连续(?:静坐|坐着|坐住|值守)({_LENGTH})", chosen["why"])
        if not wait:
            return False
        # 相邻周期的尾段与头段相接时，二者才共同构成连续值守时长。
        for start, _ in expected:
            left = start
            for a, b in reversed(occupied):
                if b == left:
                    left = a
            if _minutes(start) - _minutes(left) != _duration(wait[1]):
                return False
    return n == len(activities) == len(expected) and all(a <= s < t <= b for (a, b), (s, t) in zip(expected, activities))


def describes_spare_window(text, start, end, pair, activities, windows):
    """另句说明未选空档时，复核整窗、未占用状态，以及正文里明确选择的序号。"""
    if pair not in windows or any(pair[0] < b and pair[1] > a for a, b in activities):
        return False
    if re.search(r"(?:再|额外|另(?:外)?|还(?:要|可以)?)(?:加|补|排|安排|插入|做|练|运动)|"
                 r"(?:多做|多练|多排|新增|增加|追加|加做|加练|补做|补上|补练)|"
                 r"不(?:可用|够用|能用|合适|行|能做|能练|可行)|已取消|已撤销|改选", text):
        return False
    prefix = re.split(r"[。！？；;!?\n]", text[:start])[-1].strip()
    suffix = re.split(r"[。！？；;!?\n]", text[end:], maxsplit=1)[0].strip()
    if (not re.fullmatch(r"(?:(?:另一个|其余的?|中间的?|备选的?)?(?:空档|空当|可用时段)[：:]?)?", prefix)
            or not (note := re.fullmatch(
                r"(?:这段)?(?:也|同样)?(?:够用|可用|有空|能用|是空档|是可用时段)(?:[，,](?P<reason>.+))?", suffix))):
        return False
    reason = note["reason"]
    if not reason or re.fullmatch(r"(?:但|不过)?(?:这次|本次)?(?:不选用|未选用|不选|不安排|仅作备选)", reason):
        return True
    chosen = re.fullmatch(rf"(?:但|不过|只是)(?:我)?(?:建议)?(?:选|选用|选择)"
                          rf"(?P<sequence>第{_NUMBER}个?(?:[和与及、]第{_NUMBER}个?)*)"
                          r"(?:空档|空当|时段)(?P<why>[^，,]*)", reason)
    if not chosen or re.search(r"改|再|加|另|还要|不|没|无|未|取消|安排|换|分钟|钟头|小时|"
                               r"练|补|插|先做|运动|忙|占用|禁|撤|停用|放弃|推迟|挪|例外", chosen["why"]):
        return False
    if any(int(literal_value(n)) != len(activities) for n in re.findall(
            rf"({_NUMBER})(?:次|段|组)", chosen["why"])):
        return False
    indices = [int(literal_value(v)) for v in re.findall(rf"第({_NUMBER})", chosen["sequence"])]
    selected = [i for i, (a, b) in enumerate(sorted(windows), 1)
                if any(a <= start < end <= b for start, end in activities)]
    return indices == selected


def check_activity(source, iso, weekday, count, duration, plan):
    """交叉核对原话、教练工具提交的可用窗、逐项运动和前后留白。"""
    audit = plan.planning_audit
    windows = audit.get("availability_windows")
    if (audit.get("mode") != "model_tool_loop" or audit.get("selected_dates") != [iso]
            or audit.get("scope") not in ("single", "partial_week") or audit.get("reason") or audit.get("turn_outcome")
            or getattr(plan, "activity_log", None) or len(plan.exercise_sessions) != count
            or len(plan.weekly_schedule_slots) != count or not windows or iso not in plan.daily_totals):
        return None
    allowed = []
    for window in windows:
        if (set(window) - {"date", "start_time", "end_time", "precision", "weekdays"}
                or window.get("precision", "minute") != "minute"
                or window.get("date", iso) != iso or window.get("weekdays", [weekday]) != [weekday]
                or "date" in window and "weekdays" in window):
            return None
        start, end = _minutes(window["start_time"]), _minutes(window["end_time"])
        if not source.contains_free_interval(start, end) or any(start < b and end > a for a, b in allowed):
            return None
        allowed.append((start, end))
    activities, reserved = [], []
    for session, slot in zip(plan.exercise_sessions, plan.weekly_schedule_slots):
        if (session.date != iso or session.day_of_week != weekday or session.end_day_of_week is not None
                or session.is_fixed or any(getattr(slot, key) != getattr(session, key)
                                           for key in ("date", "day_of_week", "start_time", "end_time",
                                                       "is_fixed", "end_day_of_week", "label"))):
            return None
        a, b = _minutes(session.start_time), _minutes(session.end_time)
        before, after = session.guide["before_min"], session.guide["after_min"]
        if b - a != duration or any(type(v) is not int or v < 0 for v in (before, after)):
            return None
        start, end = a - before, b + after
        if (not source.contains_free_interval(start, end)
                or not any(left <= start < end <= right for left, right in allowed)
                or reserved and start < reserved[-1][1]):
            return None
        reserved.append((start, end))
        activities.append([session.start_time, session.end_time])
    return dict(date=iso, outer=list(source.bounds),
                occupied=[[_clock(a), _clock(b)] for a, b in source.occupied()],
                windows=[[_clock(a), _clock(b)] for a, b in allowed],
                activities=activities, minutes_each=duration)


@dataclass(frozen=True)
class PeriodicOccupation:
    token: str
    bounds: tuple[str, str]
    action: str
    clause: str
    every: int
    busy: int
    last: int = 0

    def occupied(self):
        """以实际钟面周期为基准，取与外层范围的交集，永不向外延伸。"""
        left, right = map(_minutes, self.bounds)
        segments = []
        for base in range(left - left % self.every, right, self.every):
            for start, end in ((base, base + self.busy), (base + self.every - self.last, base + self.every)):
                a, b = max(left, start), min(right, end)
                if a < b:
                    segments.append((a, b))
        return segments

    def contains_free_interval(self, start, end):
        left, right = map(_minutes, self.bounds)
        return (left <= start < end <= right and
                not any(start < b and end > a for a, b in self.occupied()))

    def checked_rows(self, proposals):
        """接受完整明细，或核对模型明确提出的范围、周期、时长后展开。"""
        if not isinstance(proposals, list) or not proposals or not all(isinstance(row, dict) for row in proposals):
            raise ValueError("fields")
        label = proposals[0].get("label")
        if (not isinstance(label, str) or self.action not in label or label not in self.clause
                or label not in (self.action, self.clause) and not (
                    label.startswith(self.action) and self.clause.endswith(label))):
            raise ValueError("label")
        if any(row.get("is_fixed") is not True or row.get("label") != label for row in proposals):
            raise ValueError("fields")
        expected = [(_clock(a), _clock(b)) for a, b in self.occupied()]
        if len(proposals) == 1 and "repeat" in proposals[0]:
            item = proposals[0].copy()
            rule = item.pop("repeat")
            if (not isinstance(rule, dict) or not all(type(v) is int for v in rule.values())
                    or {"last_minutes": 0, **rule} != {"every_minutes": self.every,
                                                       "busy_minutes": self.busy, "last_minutes": self.last}
                    or (item.get("start_time"), item.get("end_time")) != self.bounds):
                raise ValueError("hours")
            return [dict(item, start_time=a, end_time=b) for a, b in expected]
        if [(row.get("start_time"), row.get("end_time")) for row in proposals] != expected:
            raise ValueError("hours")
        return proposals


def periodic_source(sentence, token, clocks, times, begin, finish):
    """单句内的本人、范围、相位、时长和动作都要明确。整点前与整点起的前几分钟不能混用。"""
    text = periodic_duty(sentence.group())
    left, right = clocks
    body = _MENTION.sub("", text.lstrip())
    actor_start = sentence.start() + len(text) - len(body)
    if (begin > actor_start or finish < sentence.start() + len(text.rstrip()) or _INDIRECT.search(body)
            or re.search(r"例外|除外|除了|偶尔|不一定|酌情|临时取消", body)):
        raise ValueError("quote")
    head = _MENTION.sub("", text[:token.start()].lstrip()).strip()
    lead = text[token.end():left.start()].strip()
    tail = text[right.end():].strip()
    # 允许此前是一段明确的本人地点说明，不跨句借主体。限定词不得被短引文隐藏。
    if ((head and not re.fullmatch(_SELF + r"(?:在[^，,]{1,24}[，,])?", head))
            or not re.fullmatch(rf"(?:{_SELF})?(?:从|自)?", lead)):
        raise ValueError("quote")
    rules = list(_RULE.finditer(tail))
    if len(rules) != 1:
        raise ValueError("hours")
    rule, = rules
    place = tail[:rule.start()].strip()
    if not re.fullmatch(rf"(?:之间|期间)?(?:{_SELF})?(?:[坐站]?在[^，,]{{1,20}})?[，,]?(?:{_SELF})?", place):
        raise ValueError("quote")
    cycle = rule["cycle"]
    if cycle.endswith("分钟"):
        every = int(literal_value(cycle[:-2]))
    else:
        every = 30 if "半" in cycle else 60
    rest = re.sub(r"\s+", "", tail[rule.end():])
    phase = re.match(r"(?:开始|起|后的|开始后的|开始的)", rest)
    if "点" in cycle and not phase:
        raise ValueError("hours")
    rest = re.sub(r"^(?:开始后的|开始的|开始|后的|起(?!始)|的)", "", rest)
    duration = _DURATION.fullmatch(rest)
    if not duration:
        raise ValueError("hours")
    last = _duration(duration["last"]) if duration["last"] else 0
    busy = _duration(duration["minutes"])
    if duration["position"] in ("最后", "末尾"):
        if last:
            raise ValueError("hours")
        busy, last = 0, busy
    a, b = map(_minutes, times)
    aligned = cycle in ("小时", "钟头") or 0 < every <= 60 and a % every == b % every == 0
    if not (aligned and 0 < busy + last < every <= 60 and b - a >= 2 * every):
        raise ValueError("hours")
    before, after = duration["head"], duration["tail"]
    if not (head or re.match(_SELF, lead) or re.match(_SELF, place) or re.search(_SELF + "$", place)
            or re.match(_SELF, before) or re.match(_SELF, after)):
        raise ValueError("quote")
    before, after = (re.sub("^" + _SELF, "", value) for value in (before, after))
    unavailable = re.fullmatch(r"(?:都|均|各)?(" + _BUSY.pattern + r")", after)
    if unavailable and not before:
        action = unavailable[1]
    elif not (_DUTY.match(before) or _DUTY.match(after)):
        raise ValueError("label")
    else:
        action = _DUTY.sub("", before) or _DUTY.sub("", after)
    if (not re.fullmatch(r"[\u4e00-\u9fff]{1,16}", action)
            or _DUTY.sub("", before) and after
            or re.search(r"分钟|时刻|前后|左右|要|必须|需|我|活动|做操|休息|放松|伸展", duty_statement(action))):
        raise ValueError("label")
    return PeriodicOccupation(token.group(), tuple(times), action, tail[rule.start():], every, busy, last)
