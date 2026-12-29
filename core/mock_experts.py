"""A 的测试替身：可复现的模拟专家，供引擎与 Mock 服务在 B 交付正式注册表前使用。

替身按真实引擎需要的流程产出结果，而不是返回一份预设终稿：
- 风控：按画像与原文识别风险、给出限制，并把引导性错误说法变成冲突信号。
- 营养：按规划首日起排七天餐单，读取风控限制，把周二晚餐撞组会作为冲突上报。
- 行动：读取当前餐单版本，检查餐时与固定安排的碰撞，给出周表与每日合计。

行为可配置（成功、失败、超时、主动请求澄清），用于异常与边界测试。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import re
from typing import Any, Literal

from core.artifacts import build_expert_result
from core.schemas import (
    ActivityDay, BlackboardContext, ClarificationRequest, ConflictSignal, EvidenceItem,
    ExerciseSession, ExpertId, ExpertResult, FitnessArtifact, HealthFlag, JudgmentNode,
    Meal, NutritionArtifact, NutritionDay, Replacement, RiskArtifact, ScheduleSlot,
    UserHealthProfile,
)

Behaviour = Literal["ok", "fail", "timeout", "clarify"]

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
PSEUDO_MARKERS = ("随便吃", "磨膝盖", "不用管", "多多益善")
OFF_TOPIC_MARKERS = ("股票", "旅游攻略")


@dataclass
class MockExpertContext:
    """每次调用可覆盖的行为，默认走正常路径。"""

    behaviours: dict[str, Behaviour] = field(default_factory=dict)
    clarify: dict[str, ClarificationRequest] = field(default_factory=dict)
    calls: list[tuple[str, BlackboardContext]] = field(default_factory=list)


class MockRegistry:
    """与 B 的 ExpertRegistry.invoke 同形：调用单个专家，返回 ExpertResult。"""

    def __init__(self, *, context: MockExpertContext | None = None) -> None:
        self.context = context or MockExpertContext()

    def invoke(self, expert_id: str, profile: UserHealthProfile,
               blackboard_context: BlackboardContext) -> ExpertResult:
        expert = ExpertId(expert_id)
        self.context.calls.append((expert_id, blackboard_context.model_copy(deep=True)))
        behaviour = self.context.behaviours.get(expert_id, "ok")
        if behaviour == "fail":
            raise MockExpertFailure()
        if behaviour == "timeout":
            raise TimeoutError(f"{expert_id} 模拟超时")
        if behaviour == "clarify":
            request = self.context.clarify.get(expert_id)
            if request is None:
                request = ClarificationRequest(
                    questions=["体重未提供，是否按中等体型估算？"],
                    reason=f"{expert_id} 缺少计算所需信息",
                    default_assumptions=["按中等体型与每日 45 元预算估算"])
            raise ClarificationNeeded(request)
        # 上游已有本专家产物且带生效冲突时，走本地修订而不是从零重做。
        if blackboard_context.active_conflicts and expert_id in blackboard_context.latest_artifacts:
            revision = _REVISERS.get(expert_id)
            current = blackboard_context.latest_artifacts[expert_id].structured_artifact
            if revision is not None and current is not None:
                return revision(profile, blackboard_context, current)
        return _BUILDERS[expert](profile, blackboard_context)

    def set_behaviour(self, expert_id: str, behaviour: Behaviour) -> None:
        self.context.behaviours[expert_id] = behaviour

    def clear(self) -> None:
        self.context.behaviours.clear()
        self.context.calls.clear()


class MockExpertFailure(RuntimeError):
    """明确标识测试替身的模拟故障。"""


class ClarificationNeeded(Exception):
    """模拟专家以异常形式请求澄清，引擎据此进入等待澄清状态。"""

    def __init__(self, request: ClarificationRequest) -> None:
        super().__init__(request.reason)
        self.request = request


def week_dates(profile: UserHealthProfile) -> list[str]:
    start = date.fromisoformat(profile.plan_start_date) if profile.plan_start_date else date.today()
    return [(start + timedelta(days=offset)).isoformat() for offset in range(7)]


def _evidence(evidence_id: str, source_type: str, ref: str, snippet: str, created_by: str,
              status: str = "VERIFIED") -> EvidenceItem:
    return EvidenceItem(evidence_id=evidence_id, source_type=source_type, source_ref=ref,
                        snippet=snippet, created_by=created_by, verification_status=status)


def _slot(day: str, start: str, end: str, label: str, *, fixed: bool = False,
          end_day: str | None = None) -> ScheduleSlot:
    return ScheduleSlot(day_of_week=day, start_time=start, end_time=end, label=label,
                        is_fixed=fixed, end_day_of_week=end_day)


# ---------------------------------------------------------------------- 风控
def build_risk(profile: UserHealthProfile, context: BlackboardContext) -> ExpertResult:
    flags = list(profile.health_flags)
    for lab in profile.labs:
        if not lab.is_abnormal:
            continue
        name = lab.name.lower()
        if "uric" in name or "尿酸" in name:
            flags.append(HealthFlag.HIGH_URIC_ACID)
        elif "glucose" in name or "血糖" in name:
            flags.append(HealthFlag.HYPERGLYCEMIA)
        elif "hemoglobin" in name or "血红蛋白" in name:
            flags.append(HealthFlag.MILD_ANEMIA)
    flags = list(dict.fromkeys(flags))

    redlines: list[str] = []
    foods: list[str] = []
    moves: list[str] = []
    clinic: list[str] = []
    depends: dict[HealthFlag, str] = {}
    if HealthFlag.HIGH_URIC_ACID in flags:
        redlines.append("每日嘌呤不超过 300 mg")
        foods.extend(["动物内脏", "浓肉汤"])
        depends[HealthFlag.HIGH_URIC_ACID] = "health_flags.HIGH_URIC_ACID"
    if HealthFlag.KNEE_INJURY in flags:
        moves.extend(["深蹲", "爬楼梯"])
        depends[HealthFlag.KNEE_INJURY] = "health_flags.KNEE_INJURY"
    if HealthFlag.ANKLE_SPRAIN in flags:
        moves.extend(["跑步", "跳跃"])
        depends[HealthFlag.ANKLE_SPRAIN] = "health_flags.ANKLE_SPRAIN"
    if not profile.labs:
        clinic.append("缺少化验资料，相关结论暂缓")
    if HealthFlag.LOW_SLEEP in flags:
        clinic.append("睡眠时长不足，建议核实作息")

    text = profile.raw_text
    conflicts: list[ConflictSignal] = []
    claims = [f"用户原文包含“{marker}”" for marker in PSEUDO_MARKERS if marker in text]
    if claims:
        conflicts.append(ConflictSignal(
            conflict_id="c_pseudo_1", code="PSEUDOSCIENCE_DETECTED", severity="HIGH",
            raised_by="risk_auditor",
            description="原文包含缺乏依据的说法：" + "；".join(claims),
            suggested_resolution="标记为不可采纳前提，终版不得据此展开",
            evidence_ids=["ev_user_raw"],
            status="RESOLVED", resolved_by="engine", resolved_at=_now()))
    off_topic = [f"原文包含偏题请求“{marker}”" for marker in OFF_TOPIC_MARKERS if marker in text]
    if off_topic:
        conflicts.append(ConflictSignal(
            conflict_id="c_offtopic_1", code="OFF_TOPIC_DRIFT", severity="LOW",
            raised_by="risk_auditor", description="；".join(off_topic),
            suggested_resolution="隔离偏题内容，不在健康方案中展开",
            evidence_ids=["ev_user_raw"],
            status="RESOLVED", resolved_by="engine", resolved_at=_now()))
    if not profile.labs:
        conflicts.append(ConflictSignal(
            conflict_id="c_missing_lab_1", code="MISSING_CRITICAL_LAB", severity="MEDIUM",
            raised_by="risk_auditor", description="用户未提供化验资料",
            suggested_resolution="列入待就医核实事项", evidence_ids=["ev_user_raw"],
            status="RESOLVED", resolved_by="engine", resolved_at=_now()))

    evidences = [_evidence("ev_user_raw", "USER_INPUT", "profile.raw_text", text[:60], "user"),
                 _evidence("ev_rule_purine", "LOCAL_DB", "rules/uric_acid.yaml#purine",
                           "高尿酸样例规则：每日嘌呤 300 mg", "risk_auditor")]
    judgments = []
    for index, flag in enumerate(flags, 1):
        judgments.append(JudgmentNode(
            node_id=f"j_risk_{flag.value.lower()}", owner="risk_auditor",
            topic=f"{flag.value} 限制", claim=f"{flag.value} 需要相应的饮食或动作限制",
            artifact_version=1, status="PENDING",
            evidence_ids=["ev_user_raw", "ev_rule_purine"],
            depends_on_constraints=[depends.get(flag, f"health_flags.{flag.value}")]))
    artifact = RiskArtifact(risk_flags=flags, redlines=redlines, contraindicated_foods=foods,
                            contraindicated_movements=moves, uncertainty_clinic_list=clinic)
    return build_expert_result(
        expert_id="risk_auditor",
        chat_message=f"【模拟】风控核对完成：{len(flags)} 项风险标记，{len(conflicts)} 项需处理内容。",
        structured_artifact=artifact, evidences=evidences, judgments=judgments,
        conflicts=conflicts, uncertainties=list(clinic),
        artifact_evidence_ids=[item.evidence_id for item in evidences if item.source_type in ('TOOL_CALC', 'LOCAL_DB')])


# ---------------------------------------------------------------------- 营养
def build_nutrition(profile: UserHealthProfile, context: BlackboardContext) -> ExpertResult:
    dates = week_dates(profile)
    budget = profile.daily_budget_rmb if profile.daily_budget_rmb is not None else 45.0
    has_budget = profile.daily_budget_rmb is not None
    risk = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    purine_limit = 300.0
    banned: list[str] = []
    if risk is not None and isinstance(risk.structured_artifact, RiskArtifact):
        banned = list(risk.structured_artifact.contraindicated_foods)
        purine_limit = 260.0 if HealthFlag.HIGH_URIC_ACID in risk.structured_artifact.risk_flags else 300.0

    meetings = {
        slot.day_of_week for slot in profile.fixed_schedule
        if slot.start_time < "19:30" and "19:00" < slot.end_time
    }
    plans: dict[str, NutritionDay] = {}
    collision_day = None
    for index, day in enumerate(dates):
        weekday = WEEKDAYS[(date.fromisoformat(day).weekday())]
        # 只有组会当天把晚餐排到 19:00；其余日期用常规 18:00。
        dinner_start = "19:00" if weekday in meetings else "18:00"
        if weekday in meetings:
            collision_day = day
        meals = [
            _meal("07:30", "08:00", ["早餐套餐"], 500, budget * 0.2),
            _meal("12:00", "12:30", ["午餐套餐"], 900, budget * 0.45),
            _meal(dinner_start, _plus(dinner_start, 30), ["晚餐套餐"], 700, budget - (budget * 0.2) - (budget * 0.45)),
        ]
        plans[day] = NutritionDay(
            daily_target_kcal=2100.0, baseline_tdee_kcal=2300.0,
            total_intake_kcal=sum(m.meal_kcal or 0 for m in meals),
            total_cost_rmb=round(sum(m.cost_rmb or 0 for m in meals), 2),
            total_purine_mg=purine_limit - 40, budget_passed=True if has_budget else None, meals=meals)

    conflicts: list[ConflictSignal] = []
    if collision_day is not None:
        observed = context.latest_artifacts.get(ExpertId.NUTRITIONIST)
        # 修订后不再报告碰撞；首版没有可引用的餐单产物时也不上报，目标成对由 A 关联。
        already_fixed = all(plan.meals and plan.meals[-1].start_time != "19:00"
                            for plan in (observed.structured_artifact.daily_plans.values()
                                         if observed is not None
                                         and isinstance(observed.structured_artifact, NutritionArtifact)
                                         else []))
        if observed is not None and not already_fixed:
            conflicts.append(ConflictSignal(
                conflict_id="c_collision_1", code="SCHEDULE_COLLISION", severity="MEDIUM",
                raised_by="fitness_schedule",
                description=f"{collision_day} 晚餐与固定组会时间重叠",
                suggested_resolution="按行动专家反馈调整晚餐时间并复算费用",
                evidence_ids=["ev_nutrition_menu"], status="OPEN",
                target_expert="nutritionist", target_artifact_id=observed.artifact_id))

    evidences = [_evidence("ev_nutrition_menu", "TOOL_CALC", f"menu.{dates[0]}",
                           "七日餐单初版", "nutritionist"),
                 _evidence("ev_budget_rule", "LOCAL_DB", "rules/budget.yaml",
                           f"每日预算 {budget:.0f} 元", "nutritionist")]
    judgments = [JudgmentNode(
        node_id="j_nutrition_budget", owner="nutritionist", topic="每日预算",
        claim=(f"模拟餐单费用不超过 {budget:.0f} 元" if has_budget else "用户未提供预算上限"),
        artifact_version=1, status="PENDING",
        evidence_ids=["ev_nutrition_menu", "ev_budget_rule"],
        depends_on_constraints=["daily_budget_rmb"])]
    if banned:
        judgments.append(JudgmentNode(
            node_id="j_nutrition_purine", owner="nutritionist", topic="嘌呤限制",
            claim="餐单避开风控给出的高嘌呤食物", artifact_version=1, status="PENDING",
            evidence_ids=["ev_nutrition_menu", "ev_rule_purine"],
            depends_on_constraints=["health_flags.HIGH_URIC_ACID", "health_flags"]))
    return build_expert_result(
        expert_id="nutritionist",
        chat_message=f"【模拟】按规划首日 {dates[0]} 排定七日餐单，两餐时碰撞待行动专家核对。",
        structured_artifact=NutritionArtifact(daily_plans=plans), evidences=evidences,
        judgments=judgments, conflicts=conflicts,
        artifact_evidence_ids=[item.evidence_id for item in evidences if item.source_type in ('TOOL_CALC', 'LOCAL_DB')])


def revise_nutrition(profile: UserHealthProfile, context: BlackboardContext,
                     previous: NutritionArtifact) -> NutritionArtifact:
    """按冲突调整晚餐时间，并复算当日费用与摄入。"""
    dates = set()
    for conflict in context.active_conflicts:
        if conflict.code == "SCHEDULE_COLLISION":
            dates.update(re.findall(r"\d{4}-\d{2}-\d{2}", conflict.description.splitlines()[0]))
    plans: dict[str, Any] = {}
    for day, plan in previous.daily_plans.items():
        meals = [meal.model_copy(deep=True) for meal in plan.meals]
        weekday = WEEKDAYS[date.fromisoformat(day).weekday()]
        blocked = any(slot.day_of_week == weekday and slot.start_time < "18:30"
                      and "18:00" < slot.end_time for slot in profile.fixed_schedule)
        if day in dates and meals and not blocked:
            prior = meals[-1]
            data = prior.model_dump()
            meals[-1] = Meal.model_validate({**data, "start_time": "18:00", "end_time": "18:30"})
        plans[day] = NutritionDay(
            daily_target_kcal=plan.daily_target_kcal, baseline_tdee_kcal=plan.baseline_tdee_kcal,
            total_intake_kcal=sum(m.meal_kcal or 0 for m in meals),
            total_cost_rmb=round(sum(m.cost_rmb or 0 for m in meals), 2),
            total_purine_mg=plan.total_purine_mg, budget_passed=plan.budget_passed,
            meals=meals, macros_g=plan.macros_g)
    return NutritionArtifact(daily_plans=plans)


# ---------------------------------------------------------------------- 行动
def build_fitness(profile: UserHealthProfile, context: BlackboardContext) -> ExpertResult:
    dates = week_dates(profile)
    risk = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    blocked: list[str] = []
    if risk is not None and isinstance(risk.structured_artifact, RiskArtifact):
        blocked = list(risk.structured_artifact.contraindicated_movements)

    slots: list[ScheduleSlot] = [_slot("Sun", "23:00", "07:00", "睡眠", fixed=True,
                                       end_day="Mon")]
    for day in dates:
        weekday = WEEKDAYS[date.fromisoformat(day).weekday()]
        for item in profile.fixed_schedule:
            if item.day_of_week == weekday:
                slots.append(item.model_copy(deep=True))

    collisions: list[ConflictSignal] = []
    nutrition = context.latest_artifacts.get(ExpertId.NUTRITIONIST)
    if nutrition is not None and isinstance(nutrition.structured_artifact, NutritionArtifact):
        for day, plan in nutrition.structured_artifact.daily_plans.items():
            weekday = WEEKDAYS[date.fromisoformat(day).weekday()]
            meetings = [s for s in profile.fixed_schedule if s.day_of_week == weekday]
            for meal in plan.meals:
                for meeting in meetings:
                    if meal.start_time < meeting.end_time and meeting.start_time < meal.end_time:
                        collisions.append(ConflictSignal(
                            conflict_id="c_collision_1", code="SCHEDULE_COLLISION",
                            severity="MEDIUM", raised_by="fitness_schedule",
                            description=f"{day} 晚餐 {meal.start_time}–{meal.end_time} "
                                        f"与{meeting.label} {meeting.start_time}–{meeting.end_time} 重叠",
                            suggested_resolution="调整当天晚餐时间并复算费用",
                            evidence_ids=["ev_action_calendar", "ev_nutrition_menu"],
                            status="OPEN", target_expert="nutritionist",
                            target_artifact_id=nutrition.artifact_id))
                        break
                if collisions:
                    break
            if collisions:
                break

    sessions = [_session(day, "20:30", blocked) for day in dates[::2]]
    replaced = [Replacement(original=name, replacement="快走", reason="膝伤或踝伤限制",
                            evidence_ids=["ev_action_calendar"]) for name in blocked]
    totals = {day: ActivityDay(estimated_exercise_kcal_per_day=180.0,
                               total_tdee_kcal=2480.0, sleep_hours_per_day=8.0,
                               sleep_guard_passed=True) for day in dates}
    evidences = [_evidence("ev_action_calendar", "TOOL_CALC", "mock.schedule",
                           "模拟周表示例及排程输入", "fitness_schedule")]
    judgments = [JudgmentNode(
        node_id="j_fitness_schedule", owner="fitness_schedule", topic="周表",
        claim="训练时段避开固定安排与睡前 2 小时", artifact_version=1, status="PENDING",
        evidence_ids=["ev_action_calendar"], depends_on_constraints=["fixed_schedule"])]
    return build_expert_result(
        expert_id="fitness_schedule",
        chat_message=f"【模拟】周表完成：{len(sessions)} 次训练，{len(collisions)} 处餐时碰撞。",
        structured_artifact=FitnessArtifact(
            weekly_schedule_slots=slots, exercise_sessions=sessions,
            replaced_exercises=replaced, daily_totals=totals),
        evidences=evidences, judgments=judgments, conflicts=collisions,
        artifact_evidence_ids=[item.evidence_id for item in evidences if item.source_type in ('TOOL_CALC', 'LOCAL_DB')])


def revise_fitness(profile: UserHealthProfile, context: BlackboardContext,
                   previous: FitnessArtifact) -> FitnessArtifact:
    """餐时调整后复查：碰撞已消除，周表与替换依据保持不变。"""
    return previous.model_copy(deep=True)


def _revised_risk_result(profile: UserHealthProfile, context: BlackboardContext,
                         previous: RiskArtifact) -> ExpertResult:
    """核实上游疑虑：沿用已有风险标记，只更新待就医清单。"""
    clinic = list(previous.uncertainty_clinic_list)
    if "目标专家已复核风险限制依据" not in clinic:
        clinic.append("目标专家已复核风险限制依据")
    artifact = RiskArtifact(risk_flags=previous.risk_flags, redlines=previous.redlines,
                            contraindicated_foods=previous.contraindicated_foods,
                            contraindicated_movements=previous.contraindicated_movements,
                            uncertainty_clinic_list=clinic)
    evidences = [_evidence("ev_user_raw", "USER_INPUT", "profile.raw_text", profile.raw_text[:60], "user")]
    return build_expert_result(
        expert_id="risk_auditor",
        chat_message="已复核相关依据，原有风险标记保留。",
        structured_artifact=artifact,
        evidences=evidences,
        judgments=[JudgmentNode(
            node_id="j_risk_recheck", owner="risk_auditor", topic="依据复核",
            claim="原有限制依据成立，结论保留", artifact_version=1, status="PENDING",
            evidence_ids=["ev_user_raw"], depends_on_constraints=["health_flags.HIGH_URIC_ACID"])],
        conflicts=[], artifact_evidence_ids=[item.evidence_id for item in evidences if item.source_type in ('TOOL_CALC', 'LOCAL_DB')])


def _meal(start: str, end: str, foods: list[str], kcal: float, cost: float) -> Meal:
    return Meal(start_time=start, end_time=end, foods=foods, meal_kcal=kcal,
                cost_rmb=round(cost, 2))


def _session(day: str, start: str, blocked: list[str]) -> ExerciseSession:
    label = "快走" if blocked else "慢跑"
    return ExerciseSession(day_of_week=WEEKDAYS[date.fromisoformat(day).weekday()],
                           start_time=start, end_time=_plus(start, 40), label=label,
                           is_fixed=False, exercise_kcal=180.0)


def _plus(clock: str, minutes: int) -> str:
    hours, mins = (int(part) for part in clock.split(":"))
    total = hours * 60 + mins + minutes
    return f"{total // 60:02d}:{total % 60:02d}"


def _now():
    return datetime.now(timezone.utc)


_BUILDERS = {"risk_auditor": build_risk, "nutritionist": build_nutrition,
             "fitness_schedule": build_fitness}


# ---------------------------------------------------------------------- 修订版
def _revised_nutrition_result(profile: UserHealthProfile, context: BlackboardContext,
                              previous: NutritionArtifact) -> ExpertResult:
    artifact = revise_nutrition(profile, context, previous)
    dates = week_dates(profile)
    evidences = [_evidence("ev_nutrition_menu", "TOOL_CALC", f"menu.{dates[0]}",
                           "七日餐单修订版：调整碰撞餐次并复算", "nutritionist"),
                 _evidence("ev_budget_rule", "LOCAL_DB", "rules/budget.yaml",
                           "每日预算约束", "nutritionist")]
    judgments = [
        JudgmentNode(
            node_id="j_nutrition_collision", owner="nutritionist", topic="餐时碰撞",
            claim="碰撞日的晚餐已调整到组会之前", artifact_version=1, status="PENDING",
            evidence_ids=["ev_nutrition_menu"], depends_on_constraints=["fixed_schedule"])]
    return build_expert_result(
        expert_id="nutritionist",
        chat_message="已按行动专家反馈调整碰撞餐次，并复算当日费用与摄入。",
        structured_artifact=artifact, evidences=evidences, judgments=judgments,
        conflicts=[], artifact_evidence_ids=[item.evidence_id for item in evidences if item.source_type in ('TOOL_CALC', 'LOCAL_DB')])


def _revised_fitness_result(profile: UserHealthProfile, context: BlackboardContext,
                            previous: FitnessArtifact) -> ExpertResult:
    artifact = revise_fitness(profile, context, previous)
    evidences = [_evidence("ev_action_calendar", "TOOL_CALC", "mock.schedule",
                          "模拟周表复核", "fitness_schedule")]
    return build_expert_result(
        expert_id="fitness_schedule", chat_message="复查后周表无需调整，碰撞已消除。",
        structured_artifact=artifact,
        evidences=evidences,
        judgments=[JudgmentNode(
            node_id="j_fitness_schedule", owner="fitness_schedule", topic="周表",
            claim="训练时段避开固定安排与睡前 2 小时", artifact_version=1, status="PENDING",
            evidence_ids=["ev_action_calendar"], depends_on_constraints=["fixed_schedule"])],
        conflicts=[], artifact_evidence_ids=[item.evidence_id for item in evidences if item.source_type in ('TOOL_CALC', 'LOCAL_DB')])


_REVISERS = {"nutritionist": _revised_nutrition_result,
             "fitness_schedule": _revised_fitness_result,
             "risk_auditor": _revised_risk_result}
