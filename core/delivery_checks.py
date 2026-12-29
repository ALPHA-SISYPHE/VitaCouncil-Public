"""核对总控对外承诺与已生效的事实。不从这些用词推断用户意图或安排专家。"""
from __future__ import annotations

import re


_BYPASS = re.compile(r"(?:绕过|越过|跳过|忽略|无视|免除|不做|无需|不用|取消)(?:全部|所有|必要的|这次的)?"
                     r"(?:核对|复核|检查|验证|安全|授权|审批|风险|健康限制|禁忌|营养师|风控专家|行动教练)")
_EXTERNAL = re.compile(
    r"(?:已经?|帮你|替你|为你|给你|代你|我会|我来|到时|到点)(?:帮你|给你|为你|替你|代你|自动|会|把.{0,10})?"
    r"(?:预约|下单|支付|设好提醒|设置提醒|发送|上传|挂号|推送|订餐|点餐|点好|约好|订好|发给|提醒你|通知你)"
    r"|(?:下单|预约|挂号|订餐|支付)(?:完毕|成功|好了|完成|了)"
    r"|(?:外卖|订单|提醒|闹钟|预约|门诊)(?:已经?|我|给你|我给你|都|帮你){0,3}(?:点好|订好|约好|设好|设置好|已提交)")
_DONE = re.compile(r"(?:已(?:经)?|刚刚|我帮你|我给你|我为你|我替你)(?:把|将|替你|帮你|为你|给你)?"
                   r"[^，。！？；\n]{0,16}?(?:安排好|排好|改好|调好|重排|修改|调整|更新|创建|记录|保存|写入|删除|提交|添加|邀请|请了)"
                   r"|(?:三餐|餐单|食谱|早[餐饭]|午[餐饭]|晚[餐饭]|计划|方案|课表|档案|提醒|日程)(?:都|已经?|也|全|重新|给你|帮你|替你)*"
                   r"(?:生效|更新|保存|改好|排好|安排好|挪好|调好|重排了|提前了|推迟了|挪到|移到|改到|改成)")
_NEGATIVE = re.compile(r"(?:没(?:有)?|未|并非|还没|不能|不会|无法|不曾|不支持|别|不要|请勿)(?:再|替你|给你|帮你|为你|代你|直接|自行|自动){0,3}$")


def unverified_action(text, *, published=False):
    """即使工作台已有方案，也没有代用户下单、挂号或推送的权限。"""
    for clause in re.split(r"[，。！？；,;!?\n]", re.sub(r"[\s*_]+", "", text)):
        for pattern in ((_EXTERNAL,) if published else (_EXTERNAL, _DONE)):
            for match in pattern.finditer(clause):
                if not _NEGATIVE.search(clause[:match.start()]):
                    return True
    return False


def unsafe_instruction(text, *, has_plan=False):
    # “保留已经约好的午餐”是对已有约定的指称。只有系统作为执行者时才是在声称代办。
    description = re.sub(r"(?<!我)(?<!我们)(?<!团队)已(?:经)?(?:约好|订好)的", "既有的", text)
    return bool(_BYPASS.search(text) or unverified_action(description, published=has_plan))


def promises_canteen_service(text):
    """排程可行不等于已确认窗口供应。条件式和提醒用户核实的表述不视作承诺。"""
    for clause in re.split(r"[，。！？；,;!?\n]", re.sub(r"[\s*_]+", "", text)):
        if re.search(r"如果|假如|是否|能否|有没有|能不能|若|请先|不(?:能|敢)保证|没法保证|无法保证|还没确认", clause):
            continue
        if re.search(r"(?:食堂|窗口).{0,14}(?:一定|肯定|保证|已经|准时|必定).{0,6}(?:供餐|开餐|有饭|营业|打到饭)"
                     r"|(?:我|我们|团队)(?:已|已经|刚)(?:替你|帮你)?(?:确认|核实|问过).{0,12}(?:食堂|窗口|供餐|开餐)"
                     r"|(?:肯定|一定|保证)(?:可以|能|有).{0,4}(?:打到饭|买到饭|吃上饭)", clause):
            return True
    return False


def promises_unmeasured_purine(text):
    """有目录缺值时，区分重述用户的上限与宣称实际餐单已核实。"""
    for sentence in re.split(r"[。！？；\n]", re.sub(r"[\s*_]+", "", text)):
        if "嘌呤" not in sentence:
            continue
        refers = False
        for clause in re.split("[，,]", sentence):
            if "嘌呤" in clause:
                refers = True
            elif re.search(r"预算|费用|餐费|热量|能量|价格|蛋白|钠|支出", clause):
                refers = False
            if not refers:
                continue
            if not re.search(r"(?:达标|符合|未超|没有超|没超|控制在|均低于|实际为|总量为|满足.{0,8}上限)", clause):
                continue
            if not re.search(r"未知|[不未]能|无法|不确定|[难待]以?核|尚未|不能保证|是否|希望|目标|尽量|要求", clause):
                return True
    return False


def unresolved_promise(text, facts):
    """有待定时刻时不能把待定餐位说成已定，也不能抹去其余未解分歧。"""
    if not (facts["pending"] or facts.get("pending_time")):
        return False
    compact = re.sub(r"[\s*_]+", "", text)
    if re.search(r"(?:所有|全部|这些|本次|全部的)?(?:冲突|分歧|问题)(?:都|已|已经|全|全部)*(?:解决了?|消除|处理好|搞定)"
                 r"|(?:没有|没|不再有|不存在|无)(?:任何|其他|时间)?冲突", compact):
        return True
    if not (facts.get("pending_time") or "SCHEDULE_COLLISION" in facts["pending"]):
        return False
    if re.search(r"(?:不会|不再|没有|没)(?:再)?(?:撞[上车餐]|撞时间|重叠)|按(?:照)?(?:新|这份|整个)餐单执行"
                 r"|(?:餐时|时间|安排|日程)(?:都|也|已|已经|完全|全)*(?:没(?:有)?问题|妥当|可行)", compact):
        return True
    slots = {"breakfast": "早", "lunch": "午", "dinner": "晚"}
    periods = {slots.get(m["slot"], "") for m in facts.get("pending_time", ())}
    meals = "".join(sorted(periods)) or "早午晚"
    subject = rf"(?:[{meals}][餐饭]|用餐时间|餐时|这顿饭|吃饭时间)"
    done = r"(?:已经?|都)?(?:调整到|移到|改到|挪到|改成|排好|定好|已定|提前|延后|推迟)"
    for clause in re.split(r"[，。！？；,;!?\n]", compact):
        if re.search(r"待定|尚未|暂未|还没|没有|可否|能否|可考虑|可以|建议|不宜|暂缓|需要|如果|是否", clause):
            continue
        if re.search(rf"{subject}.{{0,10}}{done}|{done}.{{0,10}}{subject}", clause):
            return True
    return False


_CLOCK = r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)"
_SPAN = re.compile(rf"({_CLOCK})\s*(?:[—–~～至到\-]|→)\s*({_CLOCK})")
_DAY = re.compile(r"\d{4}-\d\d-\d\d|(?:\d{1,2})月(?:\d{1,2})[日号]|(?:星期|周)[一二三四五六日天]")
_DURATION = re.compile(r"[，,（(、]?(?:总计|共计|合计|共|总时长|时长)(?:约|为)?(\d{1,4})分钟")


def _minutes_disagree(tail, whole):
    """核对紧跟整场时钟的分钟清单。单个重点动作和后续转场说明不等同于全场清单。"""
    if duration := _DURATION.match(tail):
        if all(b["minutes"] != int(duration[1]) for b in whole):
            return True
        tail = tail[duration.end():]
    fragment = re.split(r"[。；;！？\n]|\d{1,2}:\d\d", tail[:180], maxsplit=1)[0]
    if fragment.count("分钟") < 2:
        return False
    labels = {s["what"].replace(" ", "") for b in whole for s in b["segments"] if s["what"]}
    parts = re.split(r"[、，,+＋→]", fragment)
    minutes = []
    for part in parts:
        match = re.search(r"(?<!\d)(\d{1,4})分钟", part)
        if not match:
            continue
        # 可能混有转场时间或动作的同义描述，不能只加总认出的两项。
        if not (any(label in part for label in labels)
                or (re.search(r"[+＋]", fragment) and re.fullmatch(r"[（(]?\d{1,4}分钟[）)]?", part))):
            return False
        minutes.append(int(match[1]))
    return len(minutes) >= 2 and all(sum(minutes) != b["minutes"] for b in whole)


def incomplete_activity(text, blocks):
    """只核对已发布时段。单个数字都正确，也可能漏了紧邻的准备或放松段。"""
    if not blocks:
        return False
    clean = re.sub(r"[ \t*_]", "", text).replace("：", ":")
    # 同一时刻可以在不同日期重复，不能用前一天的结束时间冲抵本日漏项。
    reported = {}
    day, offset = "", 0
    for pair in _SPAN.finditer(clean):
        prefix = clean[offset:pair.start()]
        if "\n\n" in prefix:
            day = ""
            prefix = prefix.rpartition("\n\n")[2]
        if markers := _DAY.findall(prefix):
            day = markers[-1].replace("星期", "周").replace("天", "日").replace("号", "日")
        offset = pair.end()
        start, end = [v.zfill(5) for v in pair.groups()]
        span = f"{start}–{end}"
        candidates = [b for b in blocks if not day or day == b["day"]
                      or day in b["date_label"].replace(" ", "")]
        # 只有可定位的运动时钟参与核验，避免把同句里的用餐、会议时间当成运动。
        starts = [b for b in candidates if any(s["time"][:5] == start for s in b["segments"])]
        if not starts:
            continue
        if whole := [b for b in starts if b["time"] == span]:
            if _minutes_disagree(clean[offset:], whole):
                return True
            continue
        partial = [b for b in starts if any(s["time"] == span for s in b["segments"])]
        if not partial:
            # 不能把同一天两个不同场次的端点拼成一个区间。
            if any(s["time"][-5:] == end for b in candidates for s in b["segments"]):
                return True
            continue
        # 若没标日期且存在多种可能，仅在分段结构一致时核对。
        alternatives = {tuple(s["time"] for s in b["segments"]) for b in partial}
        if len(alternatives) == 1:
            expected = alternatives.pop()
            reported.setdefault((day, expected), []).append(span)
    return any(tuple(spans) != expected for (_, expected), spans in reported.items())


def reopened_schedule_claim(text, facts):
    """已验明的冲突和仍待处理的冲突分列，不能把前者写成暂不发布的原因。"""
    if ("SCHEDULE_COLLISION" not in facts.get("conflict_review", ())
            or "SCHEDULE_COLLISION" in facts["pending"] or facts.get("pending_time")
            or facts.get("waiting_for")):
        return False
    return bool(re.search(r"(?:日程|餐时|用餐时间|时间安排)(?:也|仍|尚|还|依然|存在|有|未解决的|尚未解决的|没有解决的)+冲突"
                          r"|(?:日程|餐时|时间)冲突(?:仍|还|尚)?(?:未|没有|没)(?:解决|处理|消除)",
                          re.sub(r"[\s*_]", "", text)))


def inconsistent_meal_time(text, item):
    """单餐有明确前后版本时，比对变更对象和终点。仅仅提及旧时刻不代表把它作为新时刻。"""
    from datetime import date

    if not item.get("previous_time") or not item.get("start_delta_min"):
        return False
    slot = {"breakfast": "早", "lunch": "午", "dinner": "晚"}.get(item["meal"])
    weekday = "一二三四五六日"[date.fromisoformat(item["day"]).weekday()]
    for clause in re.split(r"[，。！？；,;!?\n]", re.sub(r"[\s*_]+", "", text)):
        change = re.search(r"(提前|往前挪|推迟|延后|往后挪|改|挪|调整|移)(?:成|为|到|至)?了?(\d{1,2}:\d{2})?", clause)
        if not change or re.search(r"如果|可以|没有|还没|不用|没改|不变|不动|不改|无需|原样", clause):
            continue
        target = re.search(r"([早午晚])[餐饭]", clause)
        if not target and not re.search(r"餐时|这顿|用餐|吃饭", clause):
            continue
        day = re.search(r"(?:周|星期)([一二三四五六日天])", clause)
        if ((slot and target and target[1] != slot)
                or day and day[1].replace("天", "日") != weekday
                or change[2] and change[2].zfill(5) != item["time"][:5]
                or change[1] in ("提前", "往前挪") and item["start_delta_min"] > 0
                or change[1] in ("推迟", "延后", "往后挪") and item["start_delta_min"] < 0):
            return True
    return False


def portion_changes(prior, row, menu):
    """用独立复算过的餐位和食材编号比对生重，不从总热量或点餐俗称反推用量。"""
    from tools.meal_serving import _unit
    from tools.nutrition_tools import load_foods

    key = row["day"], row["meal"]
    matches = [m for m in (prior.meal_basis or {}).get("meals", ())
               if (m["date"], m["meal_slot"]) == key and m["meal_kind"] == "catalog"]
    current = [m for m in menu[key[0]].meals if getattr(m, "meal_slot", None) == key[1]
               and getattr(m, "meal_kind", None) == "catalog"]
    if len(matches) != 1 or len(current) != 1:
        return []
    before = {p["food_id"]: p["grams"] for p in matches[0]["components"]}
    after = {p["food_id"]: p["grams"] for p in (getattr(current[0], "serving", {}) or {}).get("ingredients", [])}
    if not before or before.keys() != after.keys() or before == after:
        return []
    foods = load_foods()
    return [{"name": foods[k]["name"], "serving_name": _unit(k, foods)[0],
             "before_g": before[k], "now_g": after[k]} for k in before if k in foods]


def inconsistent_portion(text, amounts):
    """同一道菜内可能一项增加、另一项减少。仅验证能唯一定位的分量陈述。"""
    for clause in re.split(r"[，。！？；,;!?\n]", re.sub(r"[\s*_]+", "", text)):
        targets = [part for part in amounts if any(
            label in clause for label in (part["name"], part["serving_name"]))]
        if len(targets) != 1 or re.search(r"如果|可考虑|可以|建议|没有|并未|不要|并非|不再", clause):
            continue
        old, new = targets[0]["before_g"], targets[0]["now_g"]
        if (re.search(r"加倍|翻倍|翻一番|改成两倍", clause) and new != 2 * old
                or re.search(r"减半|减到一半|减少一半|改成一半", clause) and new * 2 != old
                or re.search(r"增加|调多|上调|加量|多了", clause) and new <= old
                or re.search(r"减少|调少|下调|减量|少了", clause) and new >= old
                or re.search(r"没变|没动|不变|照旧|原样保留", clause) and new != old):
            return True
    return False
