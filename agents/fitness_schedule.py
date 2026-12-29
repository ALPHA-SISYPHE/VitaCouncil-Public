"""C 的真实行动专家：按公共协议排一周行动表并核对餐时、睡眠与能量。

只使用本地动作库和确定性计算，不调用模型。产物 ID、版本和用量由 A 的调用封装分配。
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
import json
from pathlib import Path
from typing import Any

from agents.base import BaseExpert
from core.artifacts import build_expert_result
from core.schemas import (
    ActivityDay, BlackboardContext, ConflictCode, ConflictSignal, EvidenceItem,
    ExerciseSession, ExpertId, ExpertResult, FitnessArtifact, HealthFlag,
    JudgmentNode, LatestArtifact, Meal, NutritionArtifact, NutritionDay, Replacement,
    RiskArtifact, ScheduleSlot, UserHealthProfile,
)

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAY_MINUTES = 24 * 60
DAY_SLOTS = 48
MEAL_GUARD_MINUTES = 60
SLEEP_GUARD_MINUTES = 120
SLEEP_GOAL_HOURS = 7.0
CANDIDATE_STARTS = ("07:00", "10:00", "15:30", "17:30", "20:00", "20:30")


@lru_cache(maxsize=1)
def load_exercise_library() -> dict[str, Any]:
    """读取 C 维护的本地动作库；结果在进程内缓存。"""
    path = Path(__file__).resolve().parents[1] / "data" / "exercises.json"
    from tools.activity_reference import scheduled_activities

    library = json.loads(path.read_text(encoding="utf-8"))
    existing = {row["name"] for row in library["exercises"]}
    library["exercises"].extend(row for row in scheduled_activities() if row["name"] not in existing)
    return library


def latest_nutrition(context: BlackboardContext) -> LatestArtifact | None:
    """取当前上下文中的营养师产物；单兵与群聊共用同一路径。"""
    return context.latest_artifacts.get(ExpertId.NUTRITIONIST)


def read_daily_plan(
    context: BlackboardContext, day_key: str
) -> tuple[NutritionDay | None, LatestArtifact | None]:
    """按 YYYY-MM-DD 读一天餐单，同时返回所在产物版本，供证据反查。"""
    entry = latest_nutrition(context)
    if entry is None:
        return None, None
    artifact = entry.structured_artifact
    if not isinstance(artifact, NutritionArtifact):
        return None, entry
    return artifact.daily_plans.get(day_key), entry


def week_dates(profile: UserHealthProfile, context: BlackboardContext) -> list[str]:
    """以画像规划首日为准；缺日期时沿用上游餐单首日，再退回本地当天。"""
    nutrition = latest_nutrition(context)
    if profile.plan_start_date:
        start = date.fromisoformat(profile.plan_start_date)
    elif nutrition is not None and isinstance(nutrition.structured_artifact, NutritionArtifact):
        start = date.fromisoformat(min(nutrition.structured_artifact.daily_plans))
    else:
        start = date.today()
    count = profile.plan_days
    if not count and nutrition and isinstance(nutrition.structured_artifact, NutritionArtifact):
        count = nutrition.structured_artifact.period_days
    return [(start + timedelta(days=index)).isoformat() for index in range(count or 7)]


def _clock_to_minutes(clock: str) -> int:
    hour, minute = clock.split(":")
    return int(hour) * 60 + int(minute)


def _minutes_to_clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _weekday(day_key: str) -> str:
    return WEEKDAYS[date.fromisoformat(day_key).weekday()]


def _date_index(days: list[str], weekday: str) -> int | None:
    for index, day in enumerate(days):
        if _weekday(day) == weekday:
            return index
    return None


def _interval_indices(
    day_index: int, start_min: int, end_min: int, day_count: int = 7
) -> set[int]:
    """把起止分钟映射为周期内的半小时格，负分钟和跨日自动落到相邻日期。"""
    if day_index < 0 or day_index >= day_count or end_min <= start_min:
        return set()
    first = (day_index * DAY_MINUTES + start_min) // 30
    last = (day_index * DAY_MINUTES + end_min - 1) // 30
    upper = day_count * DAY_SLOTS - 1
    return {index for index in range(max(0, first), min(upper, last) + 1)}


def _slot_indices(slot: ScheduleSlot, days: list[str]) -> set[int]:
    return {cell for start, end in _slot_occurrences(slot, days)
            for cell in _interval_indices(0, start, end, len(days))}


def _sleep_bounds(profile: UserHealthProfile) -> tuple[int, int] | None:
    if not profile.sleep_window:
        return None
    start_text, end_text = profile.sleep_window.split("-")
    return _clock_to_minutes(start_text), _clock_to_minutes(end_text)


def _sleep_hours(bounds: tuple[int, int]) -> float:
    start, end = bounds
    span = end - start if end > start else end + DAY_MINUTES - start
    return round(span / 60, 1)


def _sleep_indices(bounds: tuple[int, int], day_count: int = 7) -> set[int]:
    start, end = bounds
    indices: set[int] = set()
    for day_index in range(day_count):
        if end <= start:
            indices |= _interval_indices(day_index, 0, end, day_count)
            indices |= _interval_indices(day_index, start, DAY_MINUTES, day_count)
        else:
            indices |= _interval_indices(day_index, start, end, day_count)
    return indices


def _sleep_guard_indices(bounds: tuple[int, int], day_count: int = 7) -> set[int]:
    """睡前 2 小时不安排运动；跨日窗口按相邻日期切分。"""
    start, _ = bounds
    guard_start = start - SLEEP_GUARD_MINUTES
    indices: set[int] = set()
    for day_index in range(day_count):
        if guard_start >= 0:
            indices |= _interval_indices(day_index, guard_start, start, day_count)
        else:
            indices |= _interval_indices(day_index, DAY_MINUTES + guard_start, DAY_MINUTES, day_count)
            indices |= _interval_indices(day_index, 0, start, day_count)
    return indices


def _meal_indices(
    days: list[str], nutrition: LatestArtifact | None
) -> set[int]:
    if nutrition is None or not isinstance(nutrition.structured_artifact, NutritionArtifact):
        return set()
    indices: set[int] = set()
    for day, plan in nutrition.structured_artifact.daily_plans.items():
        if day not in days:
            continue
        day_index = days.index(day)
        for meal in plan.meals:
            if not meal.occupies_time:
                continue
            start = _clock_to_minutes(meal.start_time)
            end = _clock_to_minutes(meal.end_time)
            indices |= _interval_indices(day_index, start, end, len(days))
            indices |= _interval_indices(day_index, end, end + MEAL_GUARD_MINUTES, len(days))
    return indices


def _session_indices(
    day_index: int, start: str, duration_min: int, day_count: int = 7
) -> set[int]:
    """按规划首日后的日期索引取整周半小时格，不再只按时辰复用第一天。"""
    start_min = _clock_to_minutes(start)
    return _interval_indices(day_index, start_min, start_min + duration_min, day_count)


def _slot_occurrences(slot: ScheduleSlot, days: list[str], *, margin: int = 0):
    """相对起始日的占用分钟，包含前一晚跨入首日的部分。"""
    first = date.fromisoformat(days[0])
    if slot.date:
        occurrences = [(date.fromisoformat(slot.date) - first).days]
    else:
        offset = (WEEKDAYS.index(slot.day_of_week) - first.weekday()) % 7
        occurrences = range(offset - 7, len(days) + int(bool(margin)), 7)
    for index in occurrences:
        left = index * DAY_MINUTES + _clock_to_minutes(slot.start_time)
        right = (index + int(bool(slot.end_day_of_week))) * DAY_MINUTES + _clock_to_minutes(slot.end_time)
        if right > -margin and left < len(days) * DAY_MINUTES + margin:
            yield max(left, -margin), min(right, len(days) * DAY_MINUTES + margin)


def _meal_interval_abs(day_index: int, meal: Meal) -> tuple[int, int]:
    """餐次按所在日期的真实半开区间；结束早于开始时视为跨午夜。"""
    start = day_index * DAY_MINUTES + _clock_to_minutes(meal.start_time)
    end = day_index * DAY_MINUTES + _clock_to_minutes(meal.end_time)
    if end <= start:
        end += DAY_MINUTES
    return start, end


def _intervals_overlap(first: tuple[int, int], second: tuple[int, int]) -> bool:
    """半开区间判重叠；首尾相接不算冲突。"""
    return first[0] < second[1] and second[0] < first[1]


def _time_tag(clock: str) -> str:
    return clock.replace(":", "")


def _fixed_evidence_id(index: int, slot: ScheduleSlot) -> str:
    return (f"ev_fixed_{index}_{slot.day_of_week}_"
            f"{_time_tag(slot.start_time)}_{_time_tag(slot.end_time)}")


def _meal_evidence_id(day: str, index: int, meal: Meal) -> str:
    return (f"ev_meal_{day}_{index}_"
            f"{_time_tag(meal.start_time)}_{_time_tag(meal.end_time)}")


def _energy_kcal(met: float, weight_kg: float | None, duration_min: int) -> float | None:
    """计划运动额外消耗：运动时段总消耗减去已被基线计入的 1 MET 静息。"""
    if weight_kg is None:
        return None
    net_met = met - 1
    if net_met <= 0:
        return 0.0
    return round(net_met * 3.5 * weight_kg / 200 * duration_min, 1)


def _knee_injury(profile: UserHealthProfile) -> bool:
    """离线兜底只采用已结构化确认的本人当前伤病，不再按字面关键词猜测。"""
    return HealthFlag.KNEE_INJURY in profile.health_flags


def _build_evidence(
    profile: UserHealthProfile,
    context: BlackboardContext,
    days: list[str],
    nutrition: LatestArtifact | None,
    tool_reference: str = "agents.fitness_schedule.build_weekly_schedule",
) -> list[EvidenceItem]:
    library = load_exercise_library()
    evidences = [
        EvidenceItem(
            evidence_id="ev_action_library",
            source_type="LOCAL_DB",
            source_ref="data/exercises.json",
            snippet=(f"本地动作库 v{library.get('version', '1.0')} 和 2024 成人活动参考选项，"
                     f"共 {len(library['exercises'])} 个动作；"
                     f"能量公式 {library.get('energy_formula', 'MET 估算')}"),
            created_by=ExpertId.FITNESS_SCHEDULE,
            verification_status="VERIFIED",
        ),
        EvidenceItem(
            evidence_id="ev_schedule_tool",
            source_type="TOOL_CALC",
            source_ref=tool_reference,
            snippet=(f"{len(days)}×48 半小时格；固定安排 {len(profile.fixed_schedule)} 项；"
                     f"餐后 {MEAL_GUARD_MINUTES} 分钟、睡前 {SLEEP_GUARD_MINUTES} 分钟不安排运动；"
                     f"睡眠目标 {SLEEP_GOAL_HOURS:g} 小时；规划首日 {days[0]}"),
            created_by=ExpertId.FITNESS_SCHEDULE,
            verification_status="VERIFIED",
        ),
        EvidenceItem(
            evidence_id="ev_input_profile",
            source_type="USER_INPUT",
            source_ref="UserHealthProfile",
            snippet=(f"原话：{profile.raw_text}；睡眠窗口：{profile.sleep_window or '未提供'}；"
                     f"体重：{profile.weight_kg if profile.weight_kg is not None else '未提供'}"),
            created_by=ExpertId.FITNESS_SCHEDULE,
            verification_status="VERIFIED",
        ),
    ]
    if nutrition is not None:
        evidences.append(EvidenceItem(
            evidence_id="ev_nutrition_menu",
            source_type="AGENT_CLAIM",
            source_ref=f"nutritionist:{nutrition.artifact_id}:{days[0]}",
            snippet=f"营养师 v{nutrition.artifact_version} 餐单，按日期和版本读取 {len(days)} 天内的餐时与基线",
            created_by=ExpertId.FITNESS_SCHEDULE,
            verification_status="VERIFIED",
        ))
    risk = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    if risk is not None:
        evidences.append(EvidenceItem(
            evidence_id="ev_risk_limits",
            source_type="AGENT_CLAIM",
            source_ref=f"risk_auditor:{risk.artifact_id}",
            snippet=f"风控 v{risk.artifact_version} 的动作限制",
            created_by=ExpertId.FITNESS_SCHEDULE,
            verification_status="VERIFIED",
        ))
    for index, slot in enumerate(profile.fixed_schedule):
        cross_day = (f"（次日 {slot.end_day_of_week}）" if slot.end_day_of_week else "")
        evidences.append(EvidenceItem(
            evidence_id=_fixed_evidence_id(index, slot),
            source_type="USER_INPUT",
            source_ref=f"UserHealthProfile.fixed_schedule[{index}]",
            snippet=(f"{slot.date + ' ' if slot.date else ''}{slot.day_of_week} {slot.start_time}–{slot.end_time}{cross_day}"
                     f"，{slot.label}"),
            created_by=ExpertId.FITNESS_SCHEDULE,
            verification_status="VERIFIED",
        ))
    if nutrition is not None and isinstance(nutrition.structured_artifact, NutritionArtifact):
        for day, plan in nutrition.structured_artifact.daily_plans.items():
            if day not in days:
                continue
            for index, meal in enumerate(plan.meals):
                kcal_text = (f"{meal.meal_kcal:g} kcal"
                             if meal.meal_kcal is not None else "热量未知")
                evidences.append(EvidenceItem(
                    evidence_id=_meal_evidence_id(day, index, meal),
                    source_type="AGENT_CLAIM",
                    source_ref=f"nutritionist:{nutrition.artifact_id}:{day}:meals[{index}]",
                    snippet=(f"{day} meals[{index}] {meal.start_time}–{meal.end_time}；"
                             f"{'、'.join(meal.foods)}；{kcal_text}"),
                    created_by=ExpertId.FITNESS_SCHEDULE,
                    verification_status="VERIFIED",
                ))
    return evidences


def build_weekly_schedule(
    profile: UserHealthProfile, context: BlackboardContext, days: list[str]
) -> tuple[FitnessArtifact, list[EvidenceItem], list[JudgmentNode], list[ConflictSignal], list[str], list[str]]:
    """排七天行动表，返回产物、依据、判断、冲突、发言要点和不确定性。"""
    library = load_exercise_library()
    exercises: list[dict[str, Any]] = library["exercises"]
    by_name = {item["name"]: item for item in exercises}
    nutrition = latest_nutrition(context)
    nutrition_artifact = nutrition.structured_artifact if nutrition is not None else None
    evidences = _build_evidence(profile, context, days, nutrition)
    risk = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    knee_injury = _knee_injury(profile)
    evidence_ids = ["ev_action_library", "ev_schedule_tool", "ev_input_profile"]
    if risk is not None:
        evidence_ids.append("ev_risk_limits")
    if nutrition is not None:
        evidence_ids.append("ev_nutrition_menu")

    uncertainties: list[str] = []
    notes: list[str] = []
    conflicts: list[ConflictSignal] = []

    blocked_names: set[str] = set()
    if risk is not None and isinstance(risk.structured_artifact, RiskArtifact):
        blocked_names.update(risk.structured_artifact.contraindicated_movements)
    if knee_injury:
        blocked_names.update(item["name"] for item in exercises if not item.get("knee_safe"))
    trainable_exercises = [
        item for item in exercises
        if item.get("knee_safe") and item["name"] not in blocked_names
    ]

    replacements: list[Replacement] = []
    for name in sorted(blocked_names):
        item = by_name.get(name)
        candidate = str(item["replacement"]) if item and item.get("replacement") else None
        target = by_name.get(candidate) if candidate else None
        if (target is None or not target.get("knee_safe") or target["name"] in blocked_names):
            uncertainties.append(f"“{name}”无未被禁用的可用替代，未安排该动作。")
            continue
        reason = str(item.get("reason") or "禁忌动作，改用低冲击替代")
        replacements.append(Replacement(
            original=name,
            replacement=candidate,
            reason=f"{reason}；替代动作 {candidate} 未被禁用",
            evidence_ids=evidence_ids,
        ))

    if not trainable_exercises:
        conflicts.append(ConflictSignal(
            conflict_id="c_fitness_injury_no_action",
            code=ConflictCode.INJURY_CONTRAINDICATION,
            severity="HIGH",
            raised_by=ExpertId.FITNESS_SCHEDULE,
            description=(f"排除 {('、'.join(sorted(blocked_names))) or '无'} 后没有可用训练动作，"
                         f"本次未生成训练时段"),
            suggested_resolution="请风控复核禁忌范围或补充未被禁用的替代动作",
            evidence_ids=evidence_ids,
            status="OPEN",
        ))

    sleep_bounds = _sleep_bounds(profile)
    occupied: set[int] = set()
    for slot in profile.fixed_schedule:
        occupied |= _slot_indices(slot, days)
    if sleep_bounds is not None:
        occupied |= _sleep_indices(sleep_bounds, len(days))
        occupied |= _sleep_guard_indices(sleep_bounds, len(days))
    occupied |= _meal_indices(days, nutrition)

    weekly_slots: list[ScheduleSlot] = []
    for day in days:
        weekday = _weekday(day)
        weekly_slots.extend(
            slot.model_copy(update={"date": day}, deep=True) for slot in profile.fixed_schedule
            if slot.day_of_week == weekday and (not slot.date or slot.date == day)
        )
    if sleep_bounds is not None:
        start, end = sleep_bounds
        start_text, end_text = _minutes_to_clock(start), _minutes_to_clock(end)
        for index, day in enumerate(days):
            weekday = _weekday(day)
            end_day = (WEEKDAYS[(WEEKDAYS.index(weekday) + 1) % len(WEEKDAYS)]
                       if end <= start else None)
            weekly_slots.append(ScheduleSlot(
                date=day, day_of_week=weekday, start_time=start_text, end_time=end_text,
                label="睡眠", is_fixed=True, end_day_of_week=end_day,
            ))

    sessions: list[ExerciseSession] = []
    unplaced_days: list[str] = []
    if not trainable_exercises:
        uncertainties.append("排除禁忌动作后没有可用训练动作，本次未生成训练时段。")
    for offset, day in enumerate(days[::2]):
        exercise = (trainable_exercises[offset % len(trainable_exercises)]
                    if trainable_exercises else None)
        if exercise is None:
            break
        day_index = days.index(day)
        duration = int(exercise["duration_min"])
        chosen: tuple[str, set[int]] | None = None
        for candidate in CANDIDATE_STARTS:
            indices = _session_indices(day_index, candidate, duration, len(days))
            if not indices & occupied:
                chosen = (candidate, indices)
                break
        if chosen is None:
            unplaced_days.append(day)
            continue
        start, indices = chosen
        occupied |= indices
        end = _minutes_to_clock(_clock_to_minutes(start) + duration)
        session = ExerciseSession(
            date=day, day_of_week=_weekday(day), start_time=start, end_time=end,
            label=str(exercise["name"]), is_fixed=False,
            exercise_kcal=_energy_kcal(float(exercise["met"]), profile.weight_kg, duration),
        )
        sessions.append(session)
        weekly_slots.append(ScheduleSlot(
            date=day, day_of_week=session.day_of_week, start_time=start, end_time=end,
            label=session.label, is_fixed=False,
        ))

    if unplaced_days:
        conflicts.append(ConflictSignal(
            conflict_id="c_fitness_no_slot",
            code=ConflictCode.SCHEDULE_COLLISION,
            severity="MEDIUM",
            raised_by=ExpertId.FITNESS_SCHEDULE,
            description=(f"{'、'.join(unplaced_days)} 无可用半小时训练时段，"
                         f"受固定安排、餐后 1 小时或睡前 2 小时限制"),
            suggested_resolution="放宽训练时段或调整固定安排后重排",
            evidence_ids=evidence_ids,
            status="OPEN",
        ))

    if nutrition is None:
        uncertainties.append("未提供营养师餐单；本次未进行餐时核对。")
    elif not isinstance(nutrition_artifact, NutritionArtifact):
        uncertainties.append("营养师产物类型不匹配；本次未进行餐时核对。")
    else:
        notes.append(f"已读取营养师 v{nutrition.artifact_version} 的 {len(days)} 天餐单。")
        missing_days = [day for day in days if day not in nutrition_artifact.daily_plans]
        if missing_days:
            uncertainties.append(
                f"餐单缺少 {'、'.join(missing_days)}，未核对该日餐时。"
            )
        fixed = [list(_slot_occurrences(slot, days)) for slot in profile.fixed_schedule]
        for day_index, day in enumerate(days):
            plan = nutrition_artifact.daily_plans.get(day)
            if plan is None:
                continue
            for meal_index, meal in enumerate(plan.meals):
                if not meal.occupies_time:
                    continue
                meal_interval = _meal_interval_abs(day_index, meal)
                meal_ev = _meal_evidence_id(day, meal_index, meal)
                for slot_index, meeting in enumerate(profile.fixed_schedule):
                    if not any(_intervals_overlap(meal_interval, slot) for slot in fixed[slot_index]):
                        continue
                    fixed_ev = _fixed_evidence_id(slot_index, meeting)
                    locator = (
                        f"【餐次定位】{day} meals[{meal_index}] "
                        f"{meal.start_time}–{meal.end_time} "
                        f"【固定安排】fixed_schedule[{slot_index}] {meeting.label} "
                        f"{meeting.day_of_week} {meeting.start_time}–{meeting.end_time}"
                    )
                    conflicts.append(ConflictSignal(
                        conflict_id=(
                            f"c_fitness_meal_{day}_"
                            f"{_time_tag(meal.start_time)}_{_time_tag(meal.end_time)}"
                            f"_fixed_{slot_index}_"
                            f"{_time_tag(meeting.start_time)}_{_time_tag(meeting.end_time)}"
                        ),
                        code=ConflictCode.SCHEDULE_COLLISION,
                        severity="MEDIUM",
                        raised_by=ExpertId.FITNESS_SCHEDULE,
                        description=(
                            f"{locator}\n{day} 餐次 {meal.start_time}–{meal.end_time} "
                            f"与{meeting.label} {meeting.start_time}–{meeting.end_time} 重叠；"
                            f"餐单版本 v{nutrition.artifact_version}"
                        ),
                        suggested_resolution="调整该日餐时并复算费用与摄入",
                        evidence_ids=[meal_ev, fixed_ev, "ev_nutrition_menu", "ev_input_profile"],
                        status="OPEN",
                        target_expert=ExpertId.NUTRITIONIST,
                        target_artifact_id=nutrition.artifact_id,
                    ))
            if (len(plan.meals) >= 3 and plan.daily_target_kcal is not None and plan.total_intake_kcal is not None
                    and plan.daily_target_kcal > 0
                    and abs(plan.total_intake_kcal - plan.daily_target_kcal)
                    / plan.daily_target_kcal > 0.05):
                conflicts.append(ConflictSignal(
                    conflict_id=f"c_fitness_energy_{day}",
                    code=ConflictCode.ENERGY_IMBALANCE,
                    severity="LOW",
                    raised_by=ExpertId.FITNESS_SCHEDULE,
                    description=(f"{day} 餐单 v{nutrition.artifact_version} 目标 "
                                 f"{plan.daily_target_kcal:g} kcal、实际摄入 "
                                 f"{plan.total_intake_kcal:g} kcal，偏差超过 5%"),
                    suggested_resolution="核对目标口径或按实际摄入调整餐单",
                    evidence_ids=["ev_nutrition_menu", "ev_schedule_tool"],
                    status="OPEN",
                    target_expert=ExpertId.NUTRITIONIST,
                    target_artifact_id=nutrition.artifact_id,
                ))

    daily_totals: dict[str, ActivityDay] = {}
    for day in days:
        weekday = _weekday(day)
        day_sessions = [item for item in sessions if item.date == day]
        if profile.weight_kg is None:
            exercise_kcal: float | None = None
        else:
            exercise_kcal = sum(
                (item.exercise_kcal for item in day_sessions if item.exercise_kcal is not None),
                0.0,
            )
        baseline = None
        if isinstance(nutrition_artifact, NutritionArtifact):
            plan = nutrition_artifact.daily_plans.get(day)
            baseline = plan.baseline_tdee_kcal if plan is not None else None
        total_tdee = (baseline + exercise_kcal
                      if baseline is not None and exercise_kcal is not None else None)
        daily_totals[day] = ActivityDay(
            estimated_exercise_kcal_per_day=exercise_kcal,
            total_tdee_kcal=total_tdee,
            sleep_hours_per_day=_sleep_hours(sleep_bounds) if sleep_bounds else None,
            sleep_guard_passed=True if sleep_bounds else None,
        )

    if profile.weight_kg is None:
        uncertainties.append("未提供体重，运动消耗无法估算。")
    if not isinstance(nutrition_artifact, NutritionArtifact):
        uncertainties.append("未提供餐单和基线消耗，未计算总能量消耗。")
    elif any(
        (nutrition_artifact.daily_plans.get(day) is None
         or nutrition_artifact.daily_plans[day].baseline_tdee_kcal is None)
        for day in days
    ):
        uncertainties.append("部分日期缺少基线消耗，未计算这些日期的总能量消耗。")
    if isinstance(nutrition_artifact, NutritionArtifact) and profile.weight_kg is not None:
        uncertainties.append(
            "运动额外消耗按 (MET-1) 计算，对照 1 MET 静息；总能量消耗 = 基线 + 额外消耗。"
            "默认基线已含同一时段静息、不含本计划运动。"
            "若基线不含该静息，或被替代活动高于 1 MET，需按营养师口径重算。"
        )
    if sleep_bounds is None:
        uncertainties.append("未提供睡眠窗口，未核对睡前 2 小时限制。")
    elif _sleep_hours(sleep_bounds) < SLEEP_GOAL_HOURS:
        conflicts.append(ConflictSignal(
            conflict_id="c_fitness_sleep_goal",
            code=ConflictCode.SLEEP_CONFLICT,
            severity="MEDIUM",
            raised_by=ExpertId.FITNESS_SCHEDULE,
            description=(f"睡眠窗口 {profile.sleep_window} 只有 {_sleep_hours(sleep_bounds):g} 小时，"
                         f"低于 {SLEEP_GOAL_HOURS:g} 小时目标"),
            suggested_resolution="调整睡眠窗口或确认目标后可放宽",
            evidence_ids=["ev_input_profile", "ev_schedule_tool"],
            status="OPEN",
        ))

    artifact = FitnessArtifact(
        period_days=len(days) if len(days) != 7 else None,
        weekly_schedule_slots=weekly_slots,
        exercise_sessions=sessions,
        replaced_exercises=replacements,
        daily_totals=daily_totals,
    )
    meal_text = ("餐后 1 小时" if isinstance(nutrition_artifact, NutritionArtifact)
                 else "餐后限制因未提供餐单未核对")
    judgments = [JudgmentNode(
        node_id="j_fitness_schedule",
        owner=ExpertId.FITNESS_SCHEDULE,
        topic="周表与替代动作",
        claim=(f"{len(sessions)} 次训练避开固定安排和睡前 2 小时；"
               f"{meal_text}；{len(replacements)} 个禁忌动作已给出替代依据"),
        artifact_version=1,
        status="PENDING",
        evidence_ids=evidence_ids,
        depends_on_constraints=(
            ["fixed_schedule", "sleep_window"]
            + (["health_flags.KNEE_INJURY"] if knee_injury else [])
            + (["nutritionist.daily_plans"] if nutrition is not None else [])
        ),
    )]
    return artifact, evidences, judgments, conflicts, notes, uncertainties


class FitnessScheduleExpert(BaseExpert):
    """行动专家：模型主导工具循环，确定性规则仅作显式离线兜底。"""

    expert_id = ExpertId.FITNESS_SCHEDULE

    def __init__(self, *, use_live_loop: bool = True) -> None:
        self.use_live_loop = use_live_loop

    def _run_deterministic(
        self, profile: UserHealthProfile, blackboard_context: BlackboardContext
    ) -> ExpertResult:
        """离线/模型不可用时的旧规则兜底，不冒充自然语言语义理解。"""
        days = week_dates(profile, blackboard_context)
        artifact, evidences, judgments, conflicts, notes, uncertainties = build_weekly_schedule(
            profile, blackboard_context, days
        )
        nutrition = latest_nutrition(blackboard_context)
        meal_conflicts = [
            item for item in conflicts if item.code == ConflictCode.SCHEDULE_COLLISION
            and item.target_expert == ExpertId.NUTRITIONIST
        ]
        kcal_values = [
            item.estimated_exercise_kcal_per_day
            for item in artifact.daily_totals.values()
            if item.estimated_exercise_kcal_per_day is not None
        ]
        weekly_kcal = round(sum(kcal_values), 1)
        daily_kcal = round(weekly_kcal / len(days), 1)
        period = "本周" if len(days) == 7 else f"{len(days)} 天"
        energy_text = (
            f"{period}累计计划运动消耗 {weekly_kcal:g} kcal，平均每日约 {daily_kcal:g} kcal"
            f"（高出 1 MET 静息的额外消耗）"
            if profile.weight_kg is not None else "运动消耗因缺少体重未估算"
        )
        parts = [
            f"已排出 {len(artifact.exercise_sessions)} 次训练，筛除禁忌动作并为 "
            f"{len(artifact.replaced_exercises)} 个给出替代依据",
            energy_text,
        ]
        if nutrition is not None and isinstance(nutrition.structured_artifact, NutritionArtifact):
            parts.append(f"餐单 v{nutrition.artifact_version} 餐时核对出 {len(meal_conflicts)} 处冲突")
        else:
            parts.append("未提供餐单，餐时未核对。")
        if notes:
            parts.extend(notes)
        return build_expert_result(
            self.expert_id,
            artifact,
            "；".join(parts),
            evidences=evidences,
            judgments=judgments,
            conflicts=conflicts,
            uncertainties=uncertainties,
            artifact_evidence_ids=[
                item.evidence_id for item in evidences
                if item.source_type in ("LOCAL_DB", "TOOL_CALC")
            ],
        )

    def run(
        self, profile: UserHealthProfile, blackboard_context: BlackboardContext
    ) -> ExpertResult:
        """模型主导语义与选动作；模型不可用时显式回退到确定性规则。"""
        if not self.use_live_loop:
            return self._run_deterministic(profile, blackboard_context)
        from agents.live_fitness import run_live_fitness

        return run_live_fitness(
            profile,
            blackboard_context,
            fallback_builder=lambda: self._run_deterministic(profile, blackboard_context),
        )


__all__ = [
    "FitnessScheduleExpert", "load_exercise_library", "latest_nutrition",
    "read_daily_plan", "week_dates", "build_weekly_schedule",
]
