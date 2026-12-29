"""配餐场景条件的逐日、逐餐解析与匹配。"""

from __future__ import annotations

import re
from datetime import date, timedelta


SCENE_PATTERNS = {
    "canteen": re.compile(r"食堂|canteen", re.I),
    "home": re.compile(r"自炊|做饭|在家|家中|居家|住所|住处|租房|出租屋|宿舍|厨房|"
                       r"home(?:\s*cook(?:ing)?)?", re.I),
    "takeaway": re.compile(r"外卖|takeaway|take[ -]?out", re.I),
    "convenience": re.compile(r"便利店|convenience(?:\s*store)?", re.I),
}
SLOTS = {"breakfast": re.compile(r"早餐|早饭|早上|早晚", re.I),
         "lunch": re.compile(r"午餐|午饭|中饭|中午", re.I),
         "dinner": re.compile(r"晚餐|晚饭|晚间|晚上|夜间|夜里|早晚", re.I)}
WEEKDAY = {"一": "Mon", "二": "Tue", "三": "Wed", "四": "Thu",
           "五": "Fri", "六": "Sat", "日": "Sun", "天": "Sun"}
ALL_DAYS = tuple(WEEKDAY.values())


def _day_scope(text: str) -> list[str]:
    days: list[str] = []
    if re.search(r"工作日|平日|周一(?:到|至)周五|星期一(?:到|至)星期五", text):
        days.extend(("Mon", "Tue", "Wed", "Thu", "Fri"))
    if re.search(r"周末|周六日|周六、?周日|周六和周日|周六(?:到|至)周日|星期六(?:到|至)星期日", text):
        days.extend(("Sat", "Sun"))
    text = re.sub(r"周一(?:到|至)周五|星期一(?:到|至)星期五|工作日|平日|周末|周六日|周六、?周日|周六和周日|周六(?:到|至)周日|星期六(?:到|至)星期日", "", text)
    for match in re.finditer(r"(?:星期|周)([一二三四五六日天])", text):
        days.append(WEEKDAY[match.group(1)])
    return list(dict.fromkeys(days))


def _date_scope(text: str, start_date: date) -> list[str]:
    matches = []
    for match in re.finditer(r"(?:(20\d{2})[-/年])?(\d{1,2})[-/月](\d{1,2})日?", text):
        year, month, day = match.groups()
        if year:
            try:
                matches.append(date(int(year), int(month), int(day)).isoformat())
            except ValueError:
                continue
        else:
            for offset in range(7):
                candidate = start_date + timedelta(days=offset)
                if candidate.month == int(month) and candidate.day == int(day):
                    matches.append(candidate.isoformat())
    return list(dict.fromkeys(matches))


def parse_scoped_scene_rules(text: str, start_date: str) -> list[dict]:
    """只把带有明确日期、星期或餐次的原话绑定到对应餐次。

    未标日期与餐次的场景继续由既有全局场景约束处理。默认场景表达作为偏好，
    只有“只能、必须、仅限”等明确措辞才形成硬限制。
    """
    try:
        first_day = date.fromisoformat(start_date)
    except (TypeError, ValueError):
        first_day = date.today()
    rules = []
    for clause in re.split(r"[，,。；;！？!?\n]+", text):
        clause = clause.strip()
        if not clause:
            continue
        days, dates = _day_scope(clause), _date_scope(clause, first_day)
        slots = [slot for slot, pattern in SLOTS.items() if pattern.search(clause)]
        if not days and not dates and not slots:
            continue
        positive, excluded = [], []
        for scene, pattern in SCENE_PATTERNS.items():
            for match in pattern.finditer(clause):
                prefix = clause[max(0, match.start() - 14):match.start()]
                if re.search(r"(?:不能|不可|不要|不在|不去|不选|避免|不得|禁止|no|not|avoid)\s*(?:在|去|到)?\s*$", prefix, re.I):
                    excluded.append(scene)
                elif not (scene == "home" and match.group() == "厨房"):
                    positive.append(scene)
        positive, excluded = list(dict.fromkeys(positive)), list(dict.fromkeys(excluded))
        if not positive and not excluded:
            continue
        priority = ("hard" if excluded or re.search(
            r"只能|仅限|必须|只(?:能|可)在|固定在|不得|禁止", clause) else "preference")
        rules.append(dict(scenes=positive, excluded_scenes=excluded,
                          days=days, dates=dates, meal_slots=slots,
                          priority=priority, quote=clause))
    # 多个抽取来源可能引用同一条原话，保持单份可追溯规则。
    unique, seen = [], set()
    for rule in rules:
        key = (tuple(rule["scenes"]), tuple(rule["excluded_scenes"]), tuple(rule["days"]),
               tuple(rule["dates"]), tuple(rule["meal_slots"]), rule["priority"], rule["quote"])
        if key not in seen:
            seen.add(key)
            unique.append(rule)
    return unique


def scoped_scenes_for(day: date, meal_slot: str, rules: list[dict],
                      global_scenes: list[str]) -> tuple[list[str], list[str]]:
    """返回该餐可用的硬限制场景与软偏好场景。"""
    matching = [rule for rule in rules
                if (not rule.get("days") or day.strftime("%a") in rule["days"])
                and (not rule.get("dates") or day.isoformat() in rule["dates"])
                and (not rule.get("meal_slots") or meal_slot in rule["meal_slots"])]
    allowed = list(global_scenes)
    preferred: list[str] = []
    for rule in matching:
        scenes = [scene for scene in rule.get("scenes", []) if scene in global_scenes]
        excluded = [scene for scene in rule.get("excluded_scenes", []) if scene in global_scenes]
        if rule.get("priority") == "hard":
            if scenes:
                allowed = [scene for scene in allowed if scene in scenes]
            allowed = [scene for scene in allowed if scene not in excluded]
        else:
            preferred.extend(scenes)
            allowed = [scene for scene in allowed if scene not in excluded]
    return allowed, list(dict.fromkeys(preferred))
