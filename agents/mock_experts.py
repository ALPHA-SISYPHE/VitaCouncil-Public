"""离线联调样例，不执行模型调用、医学核验或真实排程。

版本只从传入的本专家 LatestArtifact 推导；mock_ 标识不用于正式会话编号。
"""

from datetime import date, timedelta
import re
from uuid import uuid4

from agents.base import BaseExpert
from core.schemas import (
    ActivityDay, BlackboardContext, ConflictCode, ConflictSignal, EvidenceItem,
    ExerciseSession, ExpertId, ExpertResult, FitnessArtifact, JudgmentNode,
    Meal, NutritionArtifact, NutritionDay, RiskArtifact, ScheduleSlot,
    TokenUsage, UserHealthProfile,
)


WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# 仅为字段、日期和加总测试准备的套餐，并非真实食品资料或个人建议。
MOCK_MEALS = (
    ("07:30", "08:00", "模拟早餐套餐", 500.0, 10.0),
    ("12:00", "12:30", "模拟午餐套餐", 900.0, 20.0),
    ("19:00", "19:30", "模拟晚餐套餐", 700.0, 15.0),
)
MOCK_NOTICE = "模拟联调产物：套餐及活动仅供协议测试，不是个人健康建议。"
_MEAL_LOCATOR_PREFIX = "【Mock 餐时定位】"
_C_MEAL_LOCATOR_PREFIX = "【餐次定位】"


def _new_id(kind: str) -> str:
    return f"mock_{kind}_{uuid4().hex}"


def _minutes(clock: str) -> int:
    hour, minute = map(int, clock.split(":"))
    return hour * 60 + minute


def _week(profile: UserHealthProfile, context: BlackboardContext) -> tuple[list[str], list[str]]:
    assumptions = []
    nutrition = context.latest_artifacts.get(ExpertId.NUTRITIONIST)
    if profile.plan_start_date:
        start = date.fromisoformat(profile.plan_start_date)
        if nutrition and min(nutrition.structured_artifact.daily_plans) != profile.plan_start_date:
            assumptions.append("画像规划首日与已有餐单不一致；本次以画像日期为准。")
    elif nutrition:
        start = date.fromisoformat(min(nutrition.structured_artifact.daily_plans))
        assumptions.append(f"未提供规划首日；模拟沿用已有餐单首日 {start.isoformat()}。")
    else:
        start = date.today()
        assumptions.append(f"未提供规划首日；模拟假设使用本地当天 {start.isoformat()}。")
    return [(start + timedelta(days=i)).isoformat() for i in range(7)], assumptions


def _fixed_overlaps(
    day: str, start_time: str, end_time: str, fixed_schedule: list[ScheduleSlot]
) -> list[tuple[int, ScheduleSlot]]:
    """以本地日历比较左闭右开时段，包含前一天跨午夜的固定安排。"""
    local_day = date.fromisoformat(day)
    overlaps = []
    for index, slot in enumerate(fixed_schedule):
        for offset in (-1, 0):
            slot_day = local_day + timedelta(days=offset)
            if WEEKDAYS[slot_day.weekday()] != slot.day_of_week:
                continue
            slot_start = offset * 1440 + _minutes(slot.start_time)
            slot_end = offset * 1440 + _minutes(slot.end_time)
            if slot.end_day_of_week is not None:
                slot_end += 1440
            if max(_minutes(start_time), slot_start) < min(_minutes(end_time), slot_end):
                overlaps.append((index, slot))
    return overlaps


def _evidence(expert_id: ExpertId, source_type: str, source_ref: str, snippet: str) -> EvidenceItem:
    return EvidenceItem(
        evidence_id=_new_id("evidence"), source_type=source_type,
        source_ref=source_ref, snippet=snippet, created_by=expert_id,
        # VERIFIED 只表示已核对输入文字、样例或本地计算，不核验医学事实。
        verification_status="VERIFIED",
    )


def _result(
    expert_id: ExpertId,
    context: BlackboardContext,
    artifact: RiskArtifact | NutritionArtifact | FitnessArtifact,
    evidences: list[EvidenceItem],
    uncertainties: list[str],
    claim: str,
    dependencies: list[str],
    conflicts: list[ConflictSignal] | None = None,
) -> ExpertResult:
    previous = context.latest_artifacts.get(expert_id)
    version = previous.artifact_version + 1 if previous else 1
    return ExpertResult(
        expert_id=expert_id, artifact_id=_new_id(str(expert_id)),
        artifact_version=version, revised_from=previous.artifact_id if previous else None,
        structured_artifact=artifact, chat_message=f"【Mock 模拟】{claim} {MOCK_NOTICE}",
        evidences=evidences,
        judgments=[JudgmentNode(
            node_id=_new_id("judgment"), owner=expert_id, topic="模拟联调",
            claim=claim, artifact_version=version, status="PENDING",
            evidence_ids=[item.evidence_id for item in evidences],
            depends_on_constraints=dependencies,
        )],
        conflicts=conflicts or [], uncertainties=[MOCK_NOTICE, *uncertainties],
        token_usage=TokenUsage(estimated_cost_rmb=0.0, usage_note="离线模拟，未调用模型。"),
    )


def _recalculate(day: NutritionDay, budget: float | None) -> None:
    day.total_intake_kcal = (
        sum(meal.meal_kcal for meal in day.meals)
        if all(meal.meal_kcal is not None for meal in day.meals) else None
    )
    day.total_cost_rmb = (
        sum(meal.cost_rmb for meal in day.meals)
        if all(meal.cost_rmb is not None for meal in day.meals) else None
    )
    day.budget_passed = (
        day.total_cost_rmb <= budget
        if budget is not None and day.total_cost_rmb is not None else None
    )


def _sample_menu(days: list[str]) -> NutritionArtifact:
    """按本次规划日期新建样例，不能复用旧周期的餐次对象。"""
    return NutritionArtifact(daily_plans={day_key: NutritionDay(
        daily_target_kcal=None, baseline_tdee_kcal=None,
        total_intake_kcal=None, total_cost_rmb=None, total_purine_mg=None,
        budget_passed=None,
        meals=[Meal(start_time=start, end_time=end, foods=[food], meal_kcal=kcal, cost_rmb=cost)
               for start, end, food, kcal, cost in MOCK_MEALS],
    ) for day_key in days})


def _locate_dinner(
    conflict: ConflictSignal, artifact: NutritionArtifact, uncertainties: list[str],
    fixed_schedule: list[ScheduleSlot],
) -> str | None:
    """仅适配约定的模拟定位首行，不解析后续自由业务描述。"""
    first_line = conflict.description.splitlines()[0]
    meal_index = None
    fixed_index = None
    if first_line.startswith("【餐次定位"):
        clock = r"((?:[01]\d|2[0-3]):[0-5]\d)"
        location = re.fullmatch(
            re.escape(_C_MEAL_LOCATOR_PREFIX) + r"\s*(\d{4}-\d{2}-\d{2}) meals\[(\d+)\] "
            + clock + "–" + clock + r" 【固定安排】fixed_schedule\[(\d+)\] .* "
            + r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) " + clock + "–" + clock,
            first_line,
        )
        if location is None:
            uncertainties.append("约定的餐次定位首行无效，未据此改餐。")
            return None
        day_key, index, start, end, fixed_index, weekday, fixed_start, fixed_end = location.groups()
        meal_index, fixed_index = int(index), int(fixed_index)
        described_times = [start, end]
        if fixed_index >= len(fixed_schedule):
            uncertainties.append("餐次定位的固定安排索引不存在，未据此改餐。")
            return None
        slot = fixed_schedule[fixed_index]
        if (weekday, fixed_start, fixed_end) != (slot.day_of_week, slot.start_time, slot.end_time):
            uncertainties.append("餐次定位与当前固定安排时段不一致，未据此改餐。")
            return None
    elif first_line.startswith("【Mock 餐时定位"):
        # 首行只由 Mock 生成。后面的自由日程名称即使带日期、时间或换行，
        # 也不参与定位；标记损坏时不能退回全文搜索来猜测目标。
        location = re.fullmatch(
            re.escape(_MEAL_LOCATOR_PREFIX)
            + r"(\d{4}-\d{2}-\d{2}) meals\[(\d+)\] ((?:[01]\d|2[0-3]):[0-5]\d)–((?:[01]\d|2[0-3]):[0-5]\d)",
            first_line,
        )
        if location is None:
            uncertainties.append("Mock 冲突定位首行无效，未据此改餐。")
            return None
        day_key, index, start, end = location.groups()
        meal_index = int(index)
        described_times = [start, end]
    else:
        # 手工描述中明确的其他餐次不能被相同钟点覆盖；多个餐次也有歧义。
        # 自由名称无法可靠分段时宁可不改餐，避免把早餐信号作用到晚餐。
        named_meals = set(re.findall(r"早餐|午餐|晚餐", conflict.description))
        if named_meals - {"晚餐"}:
            uncertainties.append("手工冲突描述含其他餐次或餐次矛盾，未据此改餐。")
            return None
        described_days = set(re.findall(
            r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", conflict.description
        ))
        if len(described_days) != 1:
            uncertainties.append("冲突描述未给出唯一明确日期，未据此改餐。")
            return None
        day_key = described_days.pop()
        described_times = re.findall(
            r"(?<!\d)(?:[01]\d|2[0-3]):[0-5]\d(?!\d)", conflict.description
        )
    if day_key not in artifact.daily_plans:
        uncertainties.append(f"冲突日期 {day_key} 不在当前餐单中，未据此改餐。")
        return None
    meals = artifact.daily_plans[day_key].meals
    # 仅样例的三餐顺序有此约定；不从食品名称推断通用餐次。
    if len(meals) != 3 or meal_index not in (None, 2):
        uncertainties.append(f"{day_key} 冲突超出模拟晚餐定向修订范围，未据此改餐。")
        return None
    targets_dinner = (
        described_times == [meals[2].start_time, meals[2].end_time]
        if described_times else "晚餐" in conflict.description
    )
    if not targets_dinner:
        uncertainties.append(f"{day_key} 冲突未明确指向当前晚餐，未据此改餐。")
        return None
    if fixed_index is not None and fixed_index not in {
        index for index, _ in _fixed_overlaps(day_key, meals[2].start_time, meals[2].end_time, fixed_schedule)
    }:
        uncertainties.append(f"{day_key} 所指固定安排与晚餐无实际重叠，未据此改餐。")
        return None
    return day_key


def _revise_dinners(
    artifact: NutritionArtifact, profile: UserHealthProfile, context: BlackboardContext,
    evidences: list[EvidenceItem], uncertainties: list[str],
) -> list[str]:
    """只修改副本中被当前开放冲突点名、且替代时段可用的晚餐。"""
    previous = context.latest_artifacts[ExpertId.NUTRITIONIST]
    targeted_days = set()
    for conflict in context.active_conflicts:
        if not (
            conflict.status == "OPEN"
            and conflict.code == ConflictCode.SCHEDULE_COLLISION
            and conflict.target_expert == ExpertId.NUTRITIONIST
            and conflict.target_artifact_id == previous.artifact_id
        ):
            continue
        day_key = _locate_dinner(conflict, artifact, uncertainties, profile.fixed_schedule)
        if day_key is not None:
            targeted_days.add(day_key)
    revised_days = []
    for day_key in sorted(targeted_days):
        day_plan = artifact.daily_plans[day_key]
        dinner = day_plan.meals[2]
        if not _fixed_overlaps(day_key, dinner.start_time, dinner.end_time, profile.fixed_schedule):
            uncertainties.append(f"{day_key} 所指晚餐与当前固定安排无实际重叠，未改餐。")
            continue
        blocked = _fixed_overlaps(day_key, "18:00", "18:30", profile.fixed_schedule)
        other_meal_overlap = any(
            max("18:00", meal.start_time) < min("18:30", meal.end_time)
            for meal in day_plan.meals[:2]
        )
        if blocked or other_meal_overlap:
            uncertainties.append(f"{day_key} 的模拟替代晚餐 18:00–18:30 也有重叠，未改餐。")
            continue
        dinner.start_time, dinner.end_time = "18:00", "18:30"
        revised_days.append(day_key)
        evidences.append(_evidence(
            ExpertId.NUTRITIONIST, "TOOL_CALC",
            f"{previous.artifact_id}.daily_plans.{day_key}.meals + profile.fixed_schedule",
            f"{day_key} 原晚餐与固定安排实际重叠；18:00–18:30 空闲，已重算当天三餐合计。",
        ))
    return revised_days


class MockRiskAuditor(BaseExpert):
    """展示整周风险输入的传递，不执行诊断或医学规则。"""

    expert_id = ExpertId.RISK_AUDITOR

    def run(self, profile: UserHealthProfile, blackboard_context: BlackboardContext) -> ExpertResult:
        evidence = _evidence(
            self.expert_id, "USER_INPUT", "profile.raw_text + profile.health_flags",
            f"用户原文：{profile.raw_text}；输入健康标记：{[str(flag) for flag in profile.health_flags]}。",
        )
        uncertainty = "未核验检验资料、病史或用药，不能据此确认或排除健康风险。"
        artifact = RiskArtifact(
            risk_flags=list(profile.health_flags),
            redlines=["模拟边界：整周只传递已有健康标记，医学限制尚待真实专家核验。"],
            uncertainty_clinic_list=[uncertainty],
        )
        return _result(
            self.expert_id, blackboard_context, artifact, [evidence], [uncertainty],
            "已保留明确提供的健康标记，未从原话推断新诊断。",
            ["raw_text", "health_flags", "labs", "medications"],
        )


class MockNutritionist(BaseExpert):
    """七天样例餐单与有目标、有实际重叠的晚餐时间修订。"""

    expert_id = ExpertId.NUTRITIONIST

    def run(self, profile: UserHealthProfile, blackboard_context: BlackboardContext) -> ExpertResult:
        days, assumptions = _week(profile, blackboard_context)
        previous = blackboard_context.latest_artifacts.get(self.expert_id)
        evidences = [_evidence(
            self.expert_id, "LOCAL_DB", "agents/mock_experts.py:MOCK_MEALS",
            "协议测试套餐：早餐 500 kcal/10 元，午餐 900 kcal/20 元，晚餐 700 kcal/15 元。",
        )]
        uncertainties = [*assumptions, "个人目标、基线消耗、嘌呤和宏量营养素未经推断，保留未知。"]
        revised_days = []
        if previous and sorted(previous.structured_artifact.daily_plans) == days:
            # LatestArtifact 只有四个公共字段；不读取前版发言、证据或冲突。
            artifact = previous.structured_artifact.model_copy(deep=True)
            revised_days = _revise_dinners(
                artifact, profile, blackboard_context, evidences, uncertainties,
            )
        else:
            artifact = _sample_menu(days)
            if previous:
                # 旧版仍由上下文保留，版本引用由 _result 延续；即使新旧日期
                # 部分重叠，也不能把针对旧周期的冲突应用到新建餐单。
                uncertainties.append("规划日期已变化；已重建新周期七天样例，未沿用旧周期冲突，需行动专家重新核对餐时。")
        evidences.append(_evidence(
            self.expert_id, "USER_INPUT", "profile.daily_budget_rmb",
            f"每日预算输入为 {profile.daily_budget_rmb!r} 元；未知预算不判定达标。",
        ))
        # 即使没有改餐，预算也可能变化或被清空。根据本次画像逐日复算，
        # 不沿用前版的达标状态；复制出的餐单不会回写原件。
        for day_plan in artifact.daily_plans.values():
            _recalculate(day_plan, profile.daily_budget_rmb)
        if profile.daily_budget_rmb is None:
            uncertainties.append("未提供每日预算，budget_passed 保留 None。")
        over_budget = [day_key for day_key, plan in artifact.daily_plans.items()
                       if plan.budget_passed is False]
        conflicts = []
        if over_budget:
            uncertainties.append("固定测试套餐超出已知预算；未验证是否存在可行替代餐单。")
            conflicts.append(ConflictSignal(
                conflict_id=_new_id("conflict"), code=ConflictCode.BUDGET_EXCEEDED,
                severity="MEDIUM", raised_by=self.expert_id,
                description=f"测试餐单在 {', '.join(over_budget)} 超出每日预算。",
                suggested_resolution="由真实营养专家检查可行餐单，或澄清预算。",
                evidence_ids=[item.evidence_id for item in evidences],
            ))
        claim = (
            f"仅调整 {', '.join(revised_days)} 晚餐为 18:00–18:30 并重算当日合计。"
            if revised_days else "已提供连续七天三餐样例；没有适用的晚餐修订。"
        )
        return _result(
            self.expert_id, blackboard_context, artifact, evidences, uncertainties,
            claim, ["plan_start_date", "daily_budget_rmb", "fixed_schedule"], conflicts,
        )


class MockFitnessSchedule(BaseExpert):
    """提供示例周表，检查已有餐单和固定安排的实际重叠。"""

    expert_id = ExpertId.FITNESS_SCHEDULE

    def run(self, profile: UserHealthProfile, blackboard_context: BlackboardContext) -> ExpertResult:
        days, assumptions = _week(profile, blackboard_context)
        evidences = [_evidence(
            self.expert_id, "USER_INPUT", "profile.fixed_schedule + profile.sleep_window",
            f"固定安排 {len(profile.fixed_schedule)} 项；睡眠窗口 {profile.sleep_window!r}。",
        )]
        uncertainties = [*assumptions, "活动仅为示例占位，实际运动、能耗及睡眠达标情况需 C 复核。"]
        sleep_hours = None
        if profile.sleep_window:
            start, end = profile.sleep_window.split("-")
            duration = (_minutes(end) - _minutes(start)) % 1440
            if duration:
                sleep_hours = duration / 60.0
            else:
                uncertainties.append("睡眠起止相同，无法区分零小时和二十四小时，保留未知。")
        sessions = []
        for day_key in days:
            weekday = WEEKDAYS[date.fromisoformat(day_key).weekday()]
            sessions.append(ExerciseSession(
                day_of_week=weekday, start_time="16:00", end_time="16:30",
                label="模拟活动占位（待行动专家排程）", is_fixed=False, exercise_kcal=None,
            ))
        artifact = FitnessArtifact(
            weekly_schedule_slots=[slot.model_copy(deep=True) for slot in profile.fixed_schedule],
            exercise_sessions=sessions,
            daily_totals={day_key: ActivityDay(
                estimated_exercise_kcal_per_day=None, total_tdee_kcal=None,
                sleep_hours_per_day=sleep_hours, sleep_guard_passed=None,
            ) for day_key in days},
        )
        nutrition = blackboard_context.latest_artifacts.get(ExpertId.NUTRITIONIST)
        conflicts = []
        check_note = ""
        if nutrition and sorted(nutrition.structured_artifact.daily_plans) == days:
            for day_key, day_plan in nutrition.structured_artifact.daily_plans.items():
                for meal_index, meal in enumerate(day_plan.meals):
                    # 三餐名称仅适用于本样例的顺序；非三餐输入用序号说明，
                    # 不能根据自由食品文本猜餐次或承诺通用自动排餐。
                    meal_name = (
                        ("早餐", "午餐", "晚餐")[meal_index]
                        if len(day_plan.meals) == 3 else f"第 {meal_index + 1} 餐"
                    )
                    suggestion = (
                        f"请营养专家检查 {day_key} 晚餐能否移至 18:00–18:30。"
                        if len(day_plan.meals) == 3 and meal_index == 2
                        else f"请另行调整 {day_key} {meal_name}；当前 Mock 未实现该餐次定向修订，待真实业务接入。"
                    )
                    for slot_index, slot in _fixed_overlaps(
                        day_key, meal.start_time, meal.end_time, profile.fixed_schedule
                    ):
                        schedule_ev = _evidence(
                            self.expert_id, "USER_INPUT", f"profile.fixed_schedule[{slot_index}]",
                            f"{slot.day_of_week} {slot.start_time}–{slot.end_time}：{slot.label}。",
                        )
                        meal_ev = _evidence(
                            self.expert_id, "AGENT_CLAIM",
                            f"{nutrition.artifact_id}.daily_plans.{day_key}.meals[{meal_index}]",
                            f"{day_key} 餐时 {meal.start_time}–{meal.end_time}；仅验证时段，不验证食品健康性。",
                        )
                        evidences.extend([schedule_ev, meal_ev])
                        conflicts.append(ConflictSignal(
                            conflict_id=_new_id("conflict"), code=ConflictCode.SCHEDULE_COLLISION,
                            severity="MEDIUM", raised_by=self.expert_id,
                            # 定位首行和自由名称分开；这是 Mock 内部约定，
                            # 不给公共协议增加必读字段或要求 C 生成此格式。
                            description=(
                                f"{_MEAL_LOCATOR_PREFIX}{day_key} meals[{meal_index}] {meal.start_time}–{meal.end_time}"
                                f"\n{meal_name}与固定安排“{slot.label}”重叠。"
                            ),
                            suggested_resolution=suggestion,
                            target_expert=ExpertId.NUTRITIONIST,
                            target_artifact_id=nutrition.artifact_id,
                            evidence_ids=[schedule_ev.evidence_id, meal_ev.evidence_id],
                        ))
            missing_meal_days = [day_key for day_key, plan in nutrition.structured_artifact.daily_plans.items()
                                 if not plan.meals]
            if missing_meal_days:
                check_note = (
                    f"{', '.join(sorted(missing_meal_days))} 未提供餐次，未完成全周餐时碰撞检查；"
                    f"已提供餐次发现 {len(conflicts)} 个实际重叠。"
                )
        elif nutrition is None:
            check_note = "没有上游餐单，未进行餐时碰撞检查。"
        else:
            check_note = "上游餐单日期与本次规划日期不一致，未进行餐时碰撞检查。"
        if check_note:
            uncertainties.append(check_note)
        claim = "已提供七天活动示例；" + (
            check_note if check_note
            else f"已核对餐时与固定安排，发现 {len(conflicts)} 个实际重叠。"
        )
        return _result(
            self.expert_id, blackboard_context, artifact, evidences, uncertainties,
            claim,
            ["plan_start_date", "fixed_schedule", "sleep_window", "nutritionist.daily_plans"], conflicts,
        )
