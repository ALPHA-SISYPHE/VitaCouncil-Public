"""按真实日期展开模型给出的动作组合。只计算时段和轮换顺序。"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Callable

from agents.fitness_schedule import DAY_MINUTES, WEEKDAYS, _minutes_to_clock, _weekday


def weekday_schema() -> dict[str, Any]:
    return {"type": "array", "minItems": 1, "maxItems": 7, "uniqueItems": True,
            "items": {"type": "string", "enum": list(WEEKDAYS)}}


def rotation_schema(time_pattern: str) -> dict[str, Any]:
    return {
        "type": "array", "minItems": 1, "maxItems": 28,
        "description": (
            "仅 period 使用。你设计不同组合，按获准星期在实际可用时段内交替。"
            "每个匹配日选一组顺次执行，其余日期休息。指定 start_time 则固定，"
            "省略时须提供 availability_windows，工具会避开占用并选择合适的起点。"
            "sessions 可覆盖个别日期整日，rest_dates 可另指定休息日。"
        ),
        "items": {
            "type": "object", "additionalProperties": False, "required": ["steps"],
            "properties": {
                "weekdays": weekday_schema(),
                "start_time": {"type": "string", "pattern": time_pattern},
                "steps": {
                    "type": "array", "minItems": 1, "maxItems": 12,
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "required": ["exercise", "duration_min"],
                        "properties": {
                            "exercise": {"type": "string", "minLength": 1},
                            "duration_min": {"type": "integer", "minimum": 5, "maximum": 240},
                        },
                    },
                },
            },
        },
    }


def valid_weekdays(values: Any) -> bool:
    return (isinstance(values, list) and 1 <= len(values) <= 7
            and all(day in WEEKDAYS for day in values) and len(set(values)) == len(values))


def group_windows(entries: list[dict]) -> dict:
    """Only combine identical windows. Counts never imply that every weekday is free."""
    groups: dict[tuple, list[str]] = defaultdict(list)
    for row in entries:
        key = tuple((w["start_time"], w["end_time"], w["latest_start_time"], w["max_duration_min"])
                    for w in row["available_windows"])
        groups[key].append(row["date"])
    ranked = sorted(groups.items(), key=lambda pair: -len(pair[1]))
    rows = []
    for key, dates in ranked[:12]:
        weekdays = {_weekday(day) for day in dates}
        rows.append({
            "count": len(dates), "first_date": dates[0], "last_date": dates[-1],
            "weekdays": [day for day in WEEKDAYS if day in weekdays],
            **({"dates": dates} if len(dates) <= 7 else {}),
            "available_windows": [
                dict(start_time=start, end_time=end, latest_start_time=latest, max_duration_min=duration)
                for start, end, latest, duration in key
            ],
        })
    return {
        "groups": rows, "group_count": len(groups),
        "omitted_dates": sum(len(dates) for _, dates in ranked[len(rows):]),
        "note": "仅合并空窗完全相同的日期。首末日和星期概述分布，具体日期请用 dates 回查，提交时逐日核对。",
    }


def free_ranges(
    offsets: set[int], occupied: list[tuple[int, int, str, str]], day_index: int,
) -> list[tuple[int, int]]:
    """Intersect availability with the exact complement of occupied half-open intervals."""
    base = day_index * DAY_MINUTES
    open_ranges: list[tuple[int, int]] = []
    for cell in sorted(offsets):
        start, end = cell * 30, (cell + 1) * 30
        if open_ranges and open_ranges[-1][1] == start:
            start = open_ranges.pop()[0]
        open_ranges.append((start, end))
    for left, right, *_ in occupied:
        left, right = left - base, right - base
        remaining = []
        for start, end in open_ranges:
            if left >= end or right <= start:
                remaining.append((start, end))
            else:
                if start < left:
                    remaining.append((start, left))
                if end > right:
                    remaining.append((right, end))
        open_ranges = remaining
    return open_ranges


class NoTrainingWindow(ValueError):
    def __init__(self, day: str, duration: int):
        super().__init__(f"{day} 的可用空档无法连续安排 {duration} 分钟的组合")
        self.day = day
        self.duration = duration


def expand_rotation(
    days: list[str], arguments: dict[str, Any], check_step: Callable[[dict], int],
    parse_start: Callable[[str], int], ranges: Callable[[int, str, list], list[tuple[int, int]]],
) -> list[dict]:
    """Choose a feasible, least-used group each day, preferring the least recent on ties."""
    raw = arguments["rotation"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 28:
        raise ValueError("rotation 请提供 1 至 28 个动作组合")
    routines = []
    for group in raw:
        if not isinstance(group, dict) or set(group) - {"weekdays", "start_time", "steps"}:
            raise ValueError("rotation 组合只接受 weekdays、start_time 和 steps")
        weekdays = group.get("weekdays", list(WEEKDAYS))
        if not valid_weekdays(weekdays):
            raise ValueError("weekdays 请从 Mon 至 Sun 选择不重复的星期")
        start = parse_start(group["start_time"]) if "start_time" in group else None
        if start is None and not arguments.get("availability_windows"):
            raise ValueError("请指定组合 start_time 或提供可用时段 availability_windows")
        steps = group.get("steps")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
            raise ValueError("每组 steps 请按顺序列出 1 至 12 个动作")
        duration = 0
        timed = []
        for step in steps:
            if not isinstance(step, dict) or set(step) != {"exercise", "duration_min"}:
                raise ValueError("每步须提供动作原名 exercise 和时长 duration_min")
            length = check_step(step)
            # A non-multiple of five needs a short gap before the next allowed start.
            offset = ((duration + 4) // 5) * 5
            timed.append((offset, step))
            duration = offset + length
        routines.append((weekdays, start, timed, duration))

    rest = arguments.get("rest_dates", [])
    if (not isinstance(rest, list) or any(day not in days for day in rest)
            or len(set(rest)) != len(rest)):
        raise ValueError("rest_dates 只能列出周期内不重复的日期")
    overrides: dict[str, list] = defaultdict(list)
    if not isinstance(arguments.get("sessions", []), list):
        raise ValueError("sessions 须为指定日期的动作列表")
    for row in arguments.get("sessions", []):
        if not isinstance(row, dict) or row.get("date") not in days or row["date"] in rest:
            raise ValueError("sessions 的指定日期须在周期内且不能与 rest_dates 重叠")
        overrides[row["date"]].append(row)

    usage = [(0, -1)] * len(routines)
    selected: dict[int, int] = {}
    sessions = []
    for index, day in enumerate(days):
        if day in rest:
            continue
        if day in overrides:
            sessions.extend(overrides[day])
            continue
        weekday = _weekday(day)
        eligible = [i for i, routine in enumerate(routines) if weekday in routine[0]]
        if not eligible:
            continue
        # Prefer a different combination from last week's same weekday on equal use.
        ordered = sorted(eligible, key=lambda i: (usage[i][0], selected.get(index - 7) == i, usage[i][1]))
        for i in ordered:
            _, fixed, timed, duration = routines[i]
            for left, right in ranges(index, day, timed):
                start = fixed if fixed is not None else ((left + 4) // 5) * 5
                if left <= start and start + duration <= min(right, DAY_MINUTES - 1):
                    break
            else:
                continue
            selected[index] = i
            usage[i] = (usage[i][0] + 1, index)
            sessions.extend(dict(date=day, start_time=_minutes_to_clock(start + offset), **step)
                            for offset, step in timed)
            break
        else:
            # Let precise commit validation explain why a fixed start conflicts.
            fixed_choices = [i for i in eligible if routines[i][1] is not None]
            if not fixed_choices:
                raise NoTrainingWindow(day, min(routines[i][3] for i in eligible))
            _, start, timed, _ = routines[fixed_choices[0]]
            sessions.extend(dict(date=day, start_time=_minutes_to_clock(start + offset), **step)
                            for offset, step in timed)
    return sessions
