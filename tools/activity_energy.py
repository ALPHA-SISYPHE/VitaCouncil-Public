"""活动实绩与计划分账。更正替换原记录，从明细重算，绝不在旧合计上追加。"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from math import fsum
import re

from agents.fitness_schedule import _energy_kcal, _weekday
from core.schemas import NutritionArtifact
from tools.activity_reference import get_reference

_MAX_RECORDS = 366 * 4
_FIELDS = {"action", "subject", "id", "date", "activity_code", "label", "active_min", "elapsed_min",
           "active_estimated", "assumption", "quote", "replaces_start_time", "additional",
           "baseline_included"}


def estimate_tool():
    minutes = {"type": "integer", "minimum": 0, "maximum": 1440}
    return {
        "name": "estimate_activity",
        "description": (
            "按 find_activity 的五位编码、体重和实际活动分钟核算。仅估算或假设选 estimate。"
            "本人已完成并希望计入的运动用 record，改口用 correct 加原 id，只改有变化的字段。"
            "记录与修改须有本轮原话 quote。若对应已排训练，填 replaces_start_time 抵扣计划，"
            "明确另做一场才填 additional=true。基线已含的通勤等填 baseline_included=true。"
        ),
        "parameters": {
            "type": "object", "additionalProperties": False, "required": ["action"],
            "properties": {
                "action": {"type": "string", "enum": ["estimate", "record", "correct"]},
                "subject": {"type": "string", "enum": ["self", "family", "other"],
                            "description": "代问家人或他人时只估每公斤参考值，不读取本人年龄和体重，不写本人记录。"},
                "quote": {"type": "string", "minLength": 1, "maxLength": 300},
                "id": {"type": "string", "maxLength": 48},
                "date": {"type": "string", "format": "date"},
                "activity_code": {"type": "string", "pattern": "^[0-9]{5}$"},
                "label": {"type": "string", "maxLength": 32, "description": "名称匹配目录时省略，只在类比其他项目时逐字摘录用户原名。玩法、强度写到 assumption，勿自行拼接。"},
                "active_min": {**minutes, "description": "实际运动分钟数，剔除坐等、候场、长休息"},
                "elapsed_min": {**minutes, "description": "含等候的总时长，已知时提供"},
                "active_estimated": {"type": "boolean", "description": "上场时长为粗估或假设时必须为 true"},
                "assumption": {"type": "string", "maxLength": 100, "description": "时长、强度或项目类比的依据及局限"},
                "replaces_start_time": {"type": "string", "pattern": "^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"},
                "additional": {"type": "boolean"},
                "baseline_included": {"type": "boolean"},
            },
        },
    }


def _minutes(value):
    if type(value) is not int or not 0 <= value <= 1440:
        raise ValueError("请给实际运动分钟数（0 到 1440 的整数），不确定可标注估算。")
    return value


def _short(text, limit):
    return (isinstance(text, str) and 0 < len(text.strip()) <= limit
            and not re.search(r"[<>\[\]{}\x00-\x1f]|://", text))


def _calculate(row, weight):
    ref = get_reference(row["source_code"])
    active = _minutes(row["active_min"])
    elapsed = row["elapsed_min"]
    if elapsed is not None and _minutes(elapsed) < active:
        raise ValueError("上场时间不能超过包含候场的总时间，请同时核对这两个时长。")
    if weight is not None and (type(weight) not in (float, int) or not 0 < weight < 1000):
        raise ValueError("体重无法用于估算，请先核对公斤数。")
    met = ref["met"]
    return {**row, "met": met, "reference": ref["name"], "intensity": ref["effort"],
            "source_url": ref["url"], "weight_kg": weight,
            "net_kcal": _energy_kcal(met, weight, active),
            "gross_kcal": round(met * 3.5 * weight / 200 * active, 1) if weight is not None else None}


def _daily_sessions(plan, day):
    if plan is None or day not in plan.daily_totals:
        return []
    return [item for item in plan.exercise_sessions
            if item.date == day or not item.date and item.day_of_week == _weekday(day)]


def changed_completed_session(previous, proposed, records):
    """已完成项目保持原计划锚点，避免改排后实绩和新时间各计一次。"""
    covered = {(row["date"], row["replaces_start_time"]) for row in records if row.get("replaces_start_time")}
    if not covered:
        return None

    def sessions(plan):
        days = {_weekday(day): day for day in plan.daily_totals}
        return {(row.date or days[row.day_of_week], row.start_time): (row.end_time, row.label)
                for row in plan.exercise_sessions}

    old, new = sessions(previous), sessions(proposed)
    return next((key for key in sorted(covered) if key in old and old[key] != new.get(key)), None)


def estimate(args, profile, context, *, previous=(), plan=None):
    """计算一个申请，只有 record/correct 提供可提交的记录集。"""
    if set(args) - _FIELDS or args.get("action") not in {"estimate", "record", "correct"}:
        raise ValueError("请指定仅估算 estimate、记录 record 或更正 correct。")
    for key in ("active_estimated", "baseline_included", "additional"):
        if key in args and type(args[key]) is not bool:
            raise ValueError(f"{key} 须为布尔值。")
    action = args["action"]
    subject = args.get("subject", "self")
    if subject not in ("self", "family", "other") or subject != "self" and action != "estimate":
        raise ValueError("只记录本人的运动，代问他人时仅支持估算。")
    quote = args.get("quote")
    if action != "estimate" and (not isinstance(quote, str) or not 1 <= len(quote.strip()) <= 300
                                 or quote not in profile.raw_text):
        raise ValueError("记录本人已完成的运动或更正时长，请用本轮连续原话，其他情况仅估算。")
    prior = {}
    if action == "correct":
        matches = [r for r in previous if ("id" not in args or r["id"] == args["id"])
                   and ("date" not in args or r["date"] == args["date"])]
        if len(matches) != 1:
            raise ValueError("原记录不唯一或已不存在，请按当前记录的 id 更正。")
        prior = matches[0]
    elif "id" in args:
        raise ValueError("只有更正时才需要原记录 id。")
    today = context.memory_hints.get("calendar_today") or date.today().isoformat()
    day = args.get("date", prior.get("date") or today)
    if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
        raise ValueError("请用实际本地日期。")
    if action != "estimate" and today and day > today:
        raise ValueError("尚未发生的运动只能预估，不能记作实绩。")
    code = args.get("activity_code", prior.get("source_code"))
    ref = get_reference(code)
    label = args.get("label") or (prior.get("label") if prior.get("source_code") == code else None) or ref["name"]
    if label != ref["name"] and (not _short(label, 32) or (label != prior.get("label") and label not in profile.raw_text)):
        raise ValueError("运动名称请沿用核验条目或用户本轮说出的运动原名。")
    active = _minutes(args.get("active_min", prior.get("active_min")))
    estimated = args.get("active_estimated", False if "active_min" in args else prior.get("active_estimated", False))
    extra = args.get("assumption", prior.get("assumption", "") if not {"active_min", "activity_code"} & set(args) else "")
    if not extra and prior and label != ref["name"] and not estimated:
        extra = f"按{ref['name']}类比，动作和强度可能有差异。"
    if not isinstance(extra, str) or extra and not _short(extra, 100):
        raise ValueError("请简短说明估算前提，不放网址或格式标记。")
    if (estimated or label != ref["name"]) and not extra:
        raise ValueError("粗估运动时长或类比另一种活动时，请写明关键假设。")
    elapsed = args.get("elapsed_min", prior.get("elapsed_min"))
    included = args.get("baseline_included", prior.get("baseline_included", False))
    rest = [r for r in previous if r["id"] != prior.get("id")]
    same_day = [r for r in rest if r["date"] == day]
    if action == "record" and any(r["source_code"] == code or r["label"] == label for r in same_day):
        if not args.get("additional"):
            raise ValueError("当天已有同类运动。更正请用原 id，确实又做了一场才标明 additional=true。")
    covered = args.get("replaces_start_time", prior.get("replaces_start_time"))
    if action != "estimate":
        sessions = _daily_sessions(plan, day)
        times = {r.start_time for r in sessions}
        occupied = {r.get("replaces_start_time") for r in same_day}
        if covered is None and times - occupied and not args.get("additional"):
            candidates = [s.start_time for s in sessions
                          if s.label in (label, ref["name"]) and s.start_time not in occupied]
            if len(candidates) == 1:
                covered = candidates[0]
            else:
                raise ValueError("当天还有已排训练。请区分替代哪一场（replaces_start_time）或另外活动（additional）。")
        if covered is not None and (covered not in times or covered in occupied):
            raise ValueError("所指的训练不存在或已有对应实绩，不能重复抵扣。")
        if len(rest) >= _MAX_RECORDS or active + sum(r["active_min"] for r in same_day) > 1440:
            raise ValueError("一天的实际活动不能超过 24 小时，请检查是否重复。")
    number = len(same_day) + 1
    entry = {"id": prior.get("id") or f"act-{day}-{number}", "date": day, "label": label,
             "active_min": active, "elapsed_min": elapsed, "active_estimated": estimated,
             "assumption": extra, "source_code": code, "baseline_included": included}
    if covered:
        entry["replaces_start_time"] = covered
    adult = subject != "self" or profile.age is None or 19 <= profile.age <= 59
    row = _calculate(entry, profile.weight_kg if adult and subject == "self" else None)
    correction = prior.get("net_kcal")
    notes = ["只算实际活动时间，静坐等待未算入。", "标准值适用于 19–59 岁成人，仅作粗估。"]
    if subject != "self":
        notes.append("他人活动仅给适龄成人每公斤参考值，未使用当前用户的年龄、体重或活动记录。")
    elif not adult:
        notes.append("年龄不在本表适用范围，未估算个人热量。")
    elif profile.weight_kg is None:
        notes.append("缺少体重，仅提供每公斤估算，未填入个人热量。")
    if included:
        notes.append("基线已含这段活动，不再叠加。")
    if covered:
        notes.append(f"对应当天 {covered} 的训练，合计中只计实绩。")
    payload = {
        "status": "ok", "action": action, "subject": subject, "activity": row,
        "net_per_kg": round((ref["met"] - 1) * 3.5 * active / 200, 3) if adult else None,
        "formula": "额外千卡 = (MET−1) × 3.5 × 体重(kg) ÷ 200 × 实际分钟",
        "notes": notes, "previous_net_kcal": correction,
        "change_net_kcal": round(row["net_kcal"] - correction, 1)
            if correction is not None and row["net_kcal"] is not None else None,
    }
    if action == "estimate":
        payload["activity"] = {k: v for k, v in row.items() if k != "id"}
        return payload, None
    records = [row if item["id"] == row["id"] else item for item in previous] if prior else [*previous, row]
    return payload, records


def _sum_known(values):
    return None if any(v is None for v in values) else round(fsum(values), 1)


def apply_records(plan, records, nutrition=None):
    """实绩只替代同日、同开始时刻的计划，其他动作及日期保留。仅以原始基线重算。"""
    normalized = [_calculate(item, item.get("weight_kg")) for item in records]
    plan.activity_log = normalized
    by_day = defaultdict(list)
    for item in normalized:
        by_day[item["date"]].append(item)
    actual_totals = {}
    for day, rows in by_day.items():
        actual_totals[day] = _sum_known([row["net_kcal"] for row in rows])
        if day not in plan.daily_totals:
            continue
        active = _daily_sessions(plan, day)
        covered = {row.get("replaces_start_time") for row in rows}
        increments = [item.exercise_kcal for item in active if item.start_time not in covered]
        increments.extend(item["net_kcal"] for item in rows if not item["baseline_included"])
        extra = _sum_known(increments)
        food = nutrition.daily_plans.get(day) if isinstance(nutrition, NutritionArtifact) else None
        baseline = food.baseline_tdee_kcal if food else None
        total = plan.daily_totals[day]
        total.estimated_exercise_kcal_per_day = extra
        total.total_tdee_kcal = round(extra + baseline, 1) if extra is not None and baseline is not None else None
    plan.actual_totals = actual_totals
