"""VitaCouncil 2.0 本地副本数据协议 v0.3，保留 v0.2 七日读写兼容。

仅校验可独立判断的数据形状。版本分配、跨记录查询、计算及策略由业务模块完成。
"""

import datetime as dt
import math
import re
from collections.abc import Mapping
from datetime import date
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, StrictBool,
    StrictFloat, StrictInt, ValidationInfo, field_validator, model_serializer,
    model_validator,
)


def _check_json_extension(path: str, value: Any, ancestors: set[int] | None = None) -> None:
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, (list, dict)):
        parents = set() if ancestors is None else ancestors
        if id(value) in parents:
            raise ValueError(f"扩展字段 {path} 不能循环引用")
        parents.add(id(value))
        entries = value.items() if isinstance(value, dict) else enumerate(value)
        for key, item in entries:
            if isinstance(value, dict) and not isinstance(key, str):
                raise ValueError(f"扩展字段 {path} 的键须为字符串")
            _check_json_extension(f"{path}.{key}", item, parents)
        parents.remove(id(value))
        return
    raise ValueError(f"扩展字段 {path} 须为有限且可无损往返的 JSON 值")


_ISO_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.,][0-9]+)?)?(?:[Zz]|[+-][0-9]{2}:?[0-9]{2})"
)


def _parse_timestamp(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return value
    if isinstance(value, str) and _ISO_TIMESTAMP.fullmatch(value):
        return value
    raise ValueError("时间戳须为带时区的 ISO 8601 字符串")


Timestamp = Annotated[AwareDatetime, BeforeValidator(_parse_timestamp)]


class PublicModel(BaseModel):
    """只依赖协议内的字段。可选扩展随 JSON 保留，未知字段不参与公共判断。"""

    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def check_extensions(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and cls.model_config.get("extra") == "allow":
            for name, item in data.items():
                if name not in cls.model_fields:
                    _check_json_extension(str(name), item)
        return data

    @model_serializer(mode="wrap")
    def serialize_extensions(self, handler):
        # 原地修改容器或 model_copy(update=...) 可能绕过构造验证。
        for name, item in (self.model_extra or {}).items():
            _check_json_extension(name, item)
        return handler(self)

    def __setattr__(self, name: str, value: Any) -> None:
        if (not name.startswith("_") and self.model_config.get("extra") == "allow"
                and name not in type(self).model_fields):
            _check_json_extension(name, value)
        super().__setattr__(name, value)


class ExpertId(StrEnum):
    RISK_AUDITOR = "risk_auditor"
    NUTRITIONIST = "nutritionist"
    FITNESS_SCHEDULE = "fitness_schedule"


class HealthFlag(StrEnum):
    HIGH_URIC_ACID = "HIGH_URIC_ACID"
    HYPERGLYCEMIA = "HYPERGLYCEMIA"
    HYPERTENSION = "HYPERTENSION"
    FATTY_LIVER = "FATTY_LIVER"
    DYSLIPIDEMIA = "DYSLIPIDEMIA"
    MILD_ANEMIA = "MILD_ANEMIA"
    RENAL_OR_LIVER_ABNORMAL = "RENAL_OR_LIVER_ABNORMAL"
    THYROID_RISK = "THYROID_RISK"
    KNEE_INJURY = "KNEE_INJURY"
    ANKLE_SPRAIN = "ANKLE_SPRAIN"
    LUMBAR_STRAIN = "LUMBAR_STRAIN"
    SHOULDER_INJURY = "SHOULDER_INJURY"
    LOW_SLEEP = "LOW_SLEEP"
    DRUG_FOOD_CONFLICT = "DRUG_FOOD_CONFLICT"


class ConflictCode(StrEnum):
    PURINE_EXCEEDED = "PURINE_EXCEEDED"
    GI_EXCEEDED = "GI_EXCEEDED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    ENERGY_IMBALANCE = "ENERGY_IMBALANCE"
    INJURY_CONTRAINDICATION = "INJURY_CONTRAINDICATION"
    SLEEP_CONFLICT = "SLEEP_CONFLICT"
    SCHEDULE_COLLISION = "SCHEDULE_COLLISION"
    PSEUDOSCIENCE_DETECTED = "PSEUDOSCIENCE_DETECTED"
    OFF_TOPIC_DRIFT = "OFF_TOPIC_DRIFT"
    MISSING_CRITICAL_LAB = "MISSING_CRITICAL_LAB"


class DispatchAction(StrEnum):
    INVOKE_EXPERT = "INVOKE_EXPERT"
    VERIFY_CLAIM = "VERIFY_CLAIM"
    REVISE_ARTIFACT = "REVISE_ARTIFACT"
    INCREMENTAL_REPLAN = "INCREMENTAL_REPLAN"
    QUARANTINE_AND_REFOCUS = "QUARANTINE_AND_REFOCUS"
    REQUEST_CLARIFICATION = "REQUEST_CLARIFICATION"
    SYNTHESIZE_AND_STOP = "SYNTHESIZE_AND_STOP"


# VERIFY_CLAIM 和 INCREMENTAL_REPLAN 也可只记录引擎内部处理。
_EXPERT_ACTIONS = frozenset({DispatchAction.INVOKE_EXPERT, DispatchAction.REVISE_ARTIFACT})


Text = Annotated[str, Field(pattern=r"\S")]
Count = Annotated[StrictInt, Field(ge=0)]
Index = Annotated[StrictInt, Field(ge=1)]
Amount = Annotated[StrictFloat, Field(ge=0)]
Weekday = Literal["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
Mode = Literal["dynamic", "round_robin"]
SessionStatus = Literal["running", "waiting_clarification", "completed", "failed"]
SourceType = Literal["USER_INPUT", "LOCAL_DB", "TOOL_CALC", "AGENT_CLAIM"]
VerificationStatus = Literal["PENDING", "VERIFIED", "INVALID"]
JudgmentStatus = Literal["PENDING", "DISPUTED", "REJECTED", "ADOPTED", "STALE", "PRESERVED"]
ConflictSeverity = Literal["HIGH", "MEDIUM", "LOW"]
ConflictStatus = Literal["OPEN", "RESOLVED", "UNRESOLVED"]
_CLOCK = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
Clock = Annotated[str, Field(pattern=rf"^{_CLOCK}$")]


def _valid_date(value: str) -> str:
    # 保留字符串键，让 Python 与 JSON 的按日索引一致。
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期须为 YYYY-MM-DD")
    return value


DateKey = Annotated[str, AfterValidator(_valid_date)]


class LabMetric(PublicModel):
    """A 保留用户给出的指标和单位，B 判断依据是否充分。"""

    name: Text
    value: StrictFloat
    unit: Text
    reference_range: Text | None = None
    is_abnormal: StrictBool | None = None


class ScheduleSlot(PublicModel):
    """A 传固定安排，C 传周表。时段左闭右开，跨午夜要标明次日。"""

    day_of_week: Weekday
    start_time: Clock
    end_time: Clock
    label: Text
    is_fixed: StrictBool
    end_day_of_week: Weekday | None = None
    date: DateKey | None = None  # 不指定时视为每周固定安排，跨周的实际训练逐次标明。

    @model_serializer(mode="wrap")
    def serialize_extensions(self, handler):
        # 兼容既有按星期记录的日程和原话凭据，明确到某天的安排才序列化日期。
        data = super().serialize_extensions(handler)
        if self.date is None:
            data.pop("date", None)
        return data

    @model_validator(mode="after")
    def check_interval(self) -> Self:
        if self.date and ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[dt.date.fromisoformat(self.date).weekday()] != self.day_of_week:
            raise ValueError("日程日期与星期不一致")
        if self.end_day_of_week is None:
            if self.end_time <= self.start_time:
                raise ValueError("同日结束须晚于开始，跨午夜请填写次日")
        else:
            days = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
            if self.end_day_of_week != days[(days.index(self.day_of_week) + 1) % 7]:
                raise ValueError("跨午夜结束星期须为次日")
        return self


PeriodDays = Annotated[StrictInt, Field(ge=1, le=366)]


class _ProfileFields(PublicModel):
    """完整画像和增量补丁共用同一套字段约束。"""

    user_id: Text | None = None
    plan_start_date: DateKey | None = None
    plan_days: PeriodDays | None = None
    age: Count | None = None
    sex: Literal["male", "female", "other"] | None = None
    height_cm: Annotated[StrictFloat, Field(gt=0)] | None = None
    weight_kg: Annotated[StrictFloat, Field(gt=0)] | None = None
    daily_budget_rmb: Amount | None = None
    health_flags: list[HealthFlag] = Field(default_factory=list)
    labs: list[LabMetric] = Field(default_factory=list)
    medications: list[Text] = Field(default_factory=list)
    dietary_preferences: list[Text] = Field(default_factory=list)
    fixed_schedule: list[ScheduleSlot] = Field(default_factory=list)
    sleep_window: Annotated[str, Field(pattern=rf"^{_CLOCK}-{_CLOCK}$")] | None = None
    goals: list[Text] = Field(default_factory=list)
    constraints: list[Text] = Field(default_factory=list)


class UserHealthProfile(_ProfileFields):
    """A 整理共享输入，三个专家读取。只提供原话即可，规划首日由 A 补齐。"""

    raw_text: Text

    @model_validator(mode="after")
    def check_calendar(self) -> Self:
        if self.plan_start_date and self.plan_days:
            if date.fromisoformat(self.plan_start_date).toordinal() + self.plan_days - 1 > date.max.toordinal():
                raise ValueError("所选周期超出日历范围")
        return self


class ProfilePatch(_ProfileFields):
    """保留原始补丁中的显式 null，应用后的画像沿用完整画像的字段类型。"""

    model_config = ConfigDict(extra="forbid")

    health_flags: list[HealthFlag] | None = Field(default_factory=list)
    labs: list[LabMetric] | None = Field(default_factory=list)
    medications: list[Text] | None = Field(default_factory=list)
    dietary_preferences: list[Text] | None = Field(default_factory=list)
    fixed_schedule: list[ScheduleSlot] | None = Field(default_factory=list)
    goals: list[Text] | None = Field(default_factory=list)
    constraints: list[Text] | None = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def only_provided(self, handler):
        # 即使嵌套进快照，也要区分没传、显式清空标量和清空列表。
        return {k: v for k, v in handler(self).items() if k in self.model_fields_set}


class RiskArtifact(PublicModel):
    """B 风控输出。营养和行动专家分别读取饮食、动作限制。"""

    risk_flags: list[HealthFlag] = Field(default_factory=list)
    redlines: list[Text] = Field(default_factory=list)
    contraindicated_foods: list[Text] = Field(default_factory=list)
    contraindicated_movements: list[Text] = Field(default_factory=list)
    uncertainty_clinic_list: list[Text] = Field(default_factory=list)


class Meal(PublicModel):
    """B 提供单餐时段、食品、热量和价格，C 读取餐时。"""

    start_time: Clock
    end_time: Clock
    foods: list[Text] = Field(default_factory=list)
    meal_kcal: Amount | None
    cost_rmb: Amount | None

    @property
    def occupies_time(self) -> bool:
        """留空餐位仅保留索引，外食和未标注类型的旧餐单仍须核对实际餐时。"""
        return getattr(self, "meal_kind", None) != "skipped"

    @model_validator(mode="after")
    def check_interval(self) -> Self:
        if self.end_time <= self.start_time:
            raise ValueError("单餐按日拆分，结束须晚于开始")
        return self


class NutritionDay(PublicModel):
    """B 展开后的单日餐单。基线不含计划运动，未知数值显式传 None。"""

    daily_target_kcal: Amount | None
    baseline_tdee_kcal: Amount | None
    total_intake_kcal: Amount | None
    total_cost_rmb: Amount | None
    total_purine_mg: Amount | None
    budget_passed: StrictBool | None
    meals: list[Meal] = Field(default_factory=list)
    macros_g: dict[Text, Amount] | None = None


class ExerciseSession(ScheduleSlot):
    """C 用 label 记录动作名，另给本次计划消耗。"""

    exercise_kcal: Amount | None


class Replacement(PublicModel):
    """C 给 B、A 和页面保留动作替换及依据。"""

    original: Text
    replacement: Text
    reason: Text
    evidence_ids: list[Text] = Field(default_factory=list)


class ActivityDay(PublicModel):
    """C 给 B 和 A 的每日运动增量、总消耗与睡眠结果。"""

    estimated_exercise_kcal_per_day: Amount | None
    total_tdee_kcal: Amount | None
    sleep_hours_per_day: Annotated[Amount, Field(le=24)] | None
    sleep_guard_passed: StrictBool | None


def _check_period(days: dict, length: int | None) -> None:
    # 老快照未声明周期，仍应严格检查七天，防止历史计划缺行时被误当短计划。
    count = length or 7
    dates = sorted(date.fromisoformat(key) for key in days)
    if len(dates) != count or (dates[-1] - dates[0]).days != count - 1:
        raise ValueError("必须覆盖连续七个本地日期" if count == 7 else f"必须覆盖连续 {count} 个本地日期")


class NutritionArtifact(PublicModel):
    """逐日完整餐单，省略周期时仍按七日核对。"""

    daily_plans: dict[DateKey, NutritionDay]
    period_days: PeriodDays | None = None

    @model_validator(mode="after")
    def check_range(self) -> Self:
        _check_period(self.daily_plans, self.period_days)
        return self


class FitnessArtifact(PublicModel):
    """行动安排和同一周期的每日合计，跨周动作必须注明实际日期。"""

    weekly_schedule_slots: list[ScheduleSlot] = Field(default_factory=list)
    exercise_sessions: list[ExerciseSession] = Field(default_factory=list)
    replaced_exercises: list[Replacement] = Field(default_factory=list)
    daily_totals: dict[DateKey, ActivityDay]
    period_days: PeriodDays | None = None

    @model_validator(mode="after")
    def check_range(self) -> Self:
        _check_period(self.daily_totals, self.period_days)
        for item in self.exercise_sessions:
            if (item.date or len(self.daily_totals) > 7) and item.date not in self.daily_totals:
                raise ValueError("动作日期必须在计划内并与星期一致")
        return self


class EvidenceItem(PublicModel):
    """专家、用户或引擎提供来源，A 保存核验状态，B 评测时可反查。"""

    evidence_id: Text
    source_type: SourceType
    source_ref: Text
    snippet: Text
    created_by: ExpertId | Literal["user", "engine"]
    verification_status: VerificationStatus = "PENDING"


class JudgmentNode(PublicModel):
    """专家给出判断与前提，A 关联产物版本，并记录被哪条新判断替代。"""

    node_id: Text
    owner: ExpertId
    topic: Text
    claim: Text
    artifact_version: Index
    status: JudgmentStatus = "PENDING"
    evidence_ids: list[Text] = Field(default_factory=list)
    depends_on_constraints: list[Text] = Field(default_factory=list)
    superseded_by: Text | None = None

    @model_validator(mode="after")
    def check_successor(self) -> Self:
        if self.superseded_by == self.node_id:
            raise ValueError("判断不能指向自身，superseded_by 须为新判断 ID")
        return self


class ConflictSignal(PublicModel):
    """专家或 A 报告冲突。定向修订同时指明专家和产物，解决时记录人和时间。"""

    conflict_id: Text
    code: ConflictCode
    severity: ConflictSeverity
    raised_by: ExpertId | Literal["engine"]
    description: Text
    suggested_resolution: Text
    evidence_ids: list[Text] = Field(default_factory=list)
    status: ConflictStatus = "OPEN"
    target_expert: ExpertId | None = None
    target_artifact_id: Text | None = None
    resolved_by: ExpertId | Literal["engine"] | None = None
    resolved_at: Timestamp | None = None
    resolution_artifact_id: Text | None = None

    @model_validator(mode="after")
    def check_references(self) -> Self:
        if (self.target_expert is None) != (self.target_artifact_id is None):
            raise ValueError("修订目标须同时提供专家和产物 ID")
        if self.status == "RESOLVED" and (self.resolved_by is None or self.resolved_at is None):
            raise ValueError("已解决的冲突须记录解决人和时间")
        return self


class _JudgmentRefs(PublicModel):
    """两组 ID 都指向变更前的判断，不能把新判断 ID 写入 updated_ids。"""

    updated_ids: list[Text] = Field(default_factory=list)
    preserved_ids: list[Text] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_disjoint(self) -> Self:
        if set(self.updated_ids).intersection(self.preserved_ids):
            raise ValueError("失效与保留的原判断不能重叠")
        return self


class DispatchEvent(_JudgmentRefs):
    """A 每一步调度的记录，供 C 回放、B 统计，步数包含非调用动作。"""

    step_index: Index
    action: DispatchAction
    reason: Text
    timestamp: Timestamp
    triggered_by_conflicts: list[Text] = Field(default_factory=list)
    target_expert: ExpertId | None = None
    result_artifact_id: Text | None = None
    outcome: Text | None = None

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if self.action in _EXPERT_ACTIONS and self.target_expert is None:
            raise ValueError(f"{self.action} 须提供 target_expert")
        return self


class TokenUsage(PublicModel):
    """A 在调用处统计，B 和 C 直接读取。无模型调用时四项为零。"""

    prompt_tokens: Count = 0
    completion_tokens: Count = 0
    total_tokens: Count = 0
    llm_calls: Count = 0
    estimated_cost_rmb: Amount | None = None
    usage_note: Text | None = None

    @model_validator(mode="after")
    def check_total(self) -> Self:
        if self.total_tokens != self.prompt_tokens + self.completion_tokens:
            raise ValueError("total_tokens 须等于输入与输出之和")
        return self


class _ArtifactRef(PublicModel):
    """A 统一分配会话内的产物 ID 和同专家的版本号。"""

    expert_id: ExpertId
    artifact_id: Text
    artifact_version: Index


class ExpertMessage(_ArtifactRef):
    """完整结果和发言事件共用的版本规则。"""

    chat_message: Text
    revised_from: Text | None = None

    @model_validator(mode="after")
    def check_revision(self) -> Self:
        if (self.artifact_version == 1) != (self.revised_from is None):
            raise ValueError("首版不引用旧产物，修订版必须引用上一版")
        if self.artifact_id == self.revised_from:
            raise ValueError("产物不能引用自身作为上一版")
        return self


_ARTIFACTS = {
    ExpertId.RISK_AUDITOR: RiskArtifact,
    ExpertId.NUTRITIONIST: NutritionArtifact,
    ExpertId.FITNESS_SCHEDULE: FitnessArtifact,
}


class LatestArtifact(_ArtifactRef):
    """A 放到共享上下文的可用版本，三个专家读取对应的具体产物。"""

    structured_artifact: RiskArtifact | NutritionArtifact | FitnessArtifact

    @field_validator("structured_artifact", mode="before")
    @classmethod
    def parse_artifact(cls, value, info: ValidationInfo):
        # 先看同级 expert_id，避免宽松的风控模型把其他对象当成扩展吞掉。
        expert = info.data.get("expert_id")
        if expert is None:
            raise ValueError("先提供有效的 expert_id")
        expected = _ARTIFACTS[expert]
        if isinstance(value, dict):
            for other in _ARTIFACTS.values():
                if (other is not expected
                        and (other.model_fields.keys() - expected.model_fields.keys()) & value.keys()):
                    raise ValueError("业务字段与 expert_id 不匹配")
        return expected.model_validate(value)


class ExpertResult(LatestArtifact, ExpertMessage):
    """B、C 的统一结果。A 的封装提供版本与用量，专家提供发言、产物和依据。"""

    evidences: list[EvidenceItem] = Field(default_factory=list)
    judgments: list[JudgmentNode] = Field(default_factory=list)
    conflicts: list[ConflictSignal] = Field(default_factory=list)
    uncertainties: list[Text] = Field(default_factory=list)
    token_usage: TokenUsage = Field(default_factory=TokenUsage)


class BlackboardContext(PublicModel):
    """A 传给专家的共享输入。单兵调用直接用 BlackboardContext()。"""

    round_index: Index = 1
    latest_artifacts: dict[ExpertId, LatestArtifact] = Field(default_factory=dict)
    active_conflicts: list[ConflictSignal] = Field(default_factory=list)
    stale_judgment_ids: list[Text] = Field(default_factory=list)
    quarantined_claims: list[Text] = Field(default_factory=list)
    memory_hints: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_experts(self) -> Self:
        if any(key != item.expert_id for key, item in self.latest_artifacts.items()):
            raise ValueError("专家索引与产物所属专家不一致")
        return self


class StartChatRequest(PublicModel):
    """C 的公开启动请求，评测专用参数仅由 B 直接传服务。"""

    model_config = ConfigDict(extra="forbid")
    profile: UserHealthProfile
    mode: Mode = "dynamic"
    use_memory: StrictBool = False


class SessionAck(PublicModel):
    """C 对外返回的写入回执。"""

    session_id: Text
    status: SessionStatus


class ClarificationRequest(PublicModel):
    """A 发给 C 展示的问题与跳过时的假设。"""

    questions: list[Text] = Field(min_length=1, max_length=2)
    clarification_id: str | None = None
    asked_by: ExpertId | None = None
    help: Text | None = None
    reason: Text
    default_assumptions: list[Text] = Field(default_factory=list)


class ClarificationAnswer(PublicModel):
    """C 提交用户回答或显式跳过。"""

    answers: dict[Text, Text] | None = None
    text: Text | None = Field(default=None, max_length=4000)
    clarification_id: str | None = None
    skip: StrictBool = False

    @model_validator(mode="after")
    def check_answer(self) -> Self:
        if sum(map(bool, (self.skip, self.answers, self.text))) != 1:
            raise ValueError("请提供非空回答或主动跳过，二选一")
        return self


class ConditionUpdate(PublicModel):
    """C 提交的插话和 B 的评测干预使用同一请求。"""

    new_condition_text: Text
    structured_patch: ProfilePatch | None = None


class ConditionInvalidated(_JudgmentRefs):
    """A 告知 C 此次受影响的判断和目标专家。"""

    new_condition_text: Text
    target_experts: list[ExpertId] = Field(default_factory=list)


class ConditionChange(ConditionInvalidated):
    """A 在快照中保存前后画像，B 按实际产物 ID 检查重算范围。"""

    structured_patch: ProfilePatch | None = None
    before_profile: UserHealthProfile
    after_profile: UserHealthProfile
    result_artifact_ids: list[Text] = Field(default_factory=list)


class FinalHealthPlan(PublicModel):
    """A 汇总，C 展示，B 按采纳 ID 核对。待就医事项与业务分歧分开。"""

    risk_redlines: list[Text] = Field(default_factory=list)
    adopted_judgment_ids: list[Text] = Field(default_factory=list)
    uncertainty_clinic_list: list[Text] = Field(default_factory=list)
    quarantine_notes: list[Text] = Field(default_factory=list)
    meal_plan: NutritionArtifact | None = None
    exercise_and_schedule: FitnessArtifact | None = None
    unresolved_conflicts: list[ConflictSignal] = Field(default_factory=list)
    summary_markdown: Text

    @model_validator(mode="after")
    def check_conflicts(self) -> Self:
        if any(c.status != "UNRESOLVED" for c in self.unresolved_conflicts):
            raise ValueError("终版未解决项须标为 UNRESOLVED")
        return self


# A 生成如下事件，C 按 type 读取对应载荷。时间戳均须包含时区。
class SessionStarted(PublicModel):
    mode: Mode
    use_memory: StrictBool


class QuarantineAlert(PublicModel):
    conflict_id: Text
    quarantine_note: Text


class SessionCompleted(PublicModel):
    status: Literal["completed"]
    elapsed_ms: Count
    total_token_usage: TokenUsage

class SessionError(PublicModel):
    message: Text


_EVENT_PAYLOADS = {
    "session_started": SessionStarted,
    "dispatch_decision": DispatchEvent,
    "expert_message": ExpertMessage,
    "quarantine_alert": QuarantineAlert,
    "clarification_required": ClarificationRequest,
    "condition_invalidated": ConditionInvalidated,
    "plan_updated": FinalHealthPlan,
    "session_completed": SessionCompleted,
    "error": SessionError,
}


class SessionEvent(PublicModel):
    """同一条记录用于快照和 SSE 补读，event_id 在会话内从 1 起。"""

    event_id: Index
    session_id: Text
    timestamp: Timestamp
    type: Literal[
        "session_started", "dispatch_decision", "expert_message", "quarantine_alert",
        "clarification_required", "condition_invalidated", "plan_updated",
        "session_completed", "error",
    ]
    payload: (
        SessionStarted | DispatchEvent | ExpertMessage | QuarantineAlert
        | ClarificationRequest | ConditionInvalidated | FinalHealthPlan
        | SessionCompleted | SessionError
    )

    @field_validator("payload", mode="before")
    @classmethod
    def parse_payload(cls, value, info: ValidationInfo):
        event_type = info.data.get("type")
        if event_type is None:
            raise ValueError("先提供有效的事件类型")
        return _EVENT_PAYLOADS[event_type].model_validate(value)


class SessionSnapshot(SessionAck):
    """A 交付完整轨迹。C 读取页面状态，B 复盘全部版本与调用成本。"""

    status: SessionStatus = "running"
    profile: UserHealthProfile
    mode: Mode = "dynamic"
    round_count: Count = 0
    pending_clarification: ClarificationRequest | None = None
    artifacts: list[ExpertResult] = Field(default_factory=list)
    evidences: list[EvidenceItem] = Field(default_factory=list)
    judgments: list[JudgmentNode] = Field(default_factory=list)
    conflicts: list[ConflictSignal] = Field(default_factory=list)
    dispatch_logs: list[DispatchEvent] = Field(default_factory=list)
    events: list[SessionEvent] = Field(default_factory=list)
    condition_changes: list[ConditionChange] = Field(default_factory=list)
    final_plan: FinalHealthPlan | None = None
    total_token_usage: TokenUsage = Field(default_factory=TokenUsage)
    elapsed_ms: Count = 0

    @model_validator(mode="after")
    def check_state(self) -> Self:
        if (self.status == "completed") != (self.final_plan is not None):
            raise ValueError("仅完成的会话应提供最终方案")
        if (self.status == "waiting_clarification") != (self.pending_clarification is not None):
            raise ValueError("仅等待澄清的会话应提供待答问题")
        return self


class EvalMetrics(PublicModel):
    """B 提供单次运行指标，C 读取。没有适用值时传 None 并注明原因。"""

    session_id: Text
    passed: StrictBool | None
    failure_reasons: list[Text] = Field(default_factory=list)
    prompt_tokens: Count | None
    completion_tokens: Count | None
    total_tokens: Count | None
    llm_calls: Count | None
    dispatch_steps: Count | None
    elapsed_ms: Count | None
    evidence_coverage_rate: Annotated[Amount, Field(le=1)] | None
    conflicts_detected: Count | None
    conflicts_resolved: Count | None
    error_detected: StrictBool | None
    error_handled: StrictBool | None
    error_propagation_count: Count | None
    na_reasons: dict[Text, Text] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_reasons(self) -> Self:
        for name in type(self).model_fields:
            if getattr(self, name) is None and name not in self.na_reasons:
                raise ValueError(f"{name} 缺少不适用原因")
        if self.passed is False and not self.failure_reasons:
            raise ValueError("未通过时须填写失败原因")
        # 三项同时给出时才能核对合计；任一项不适用时按 na_reasons 保留 None。
        prompt, completion, total = self.prompt_tokens, self.completion_tokens, self.total_tokens
        if prompt is not None and completion is not None and total is not None:
            if total != prompt + completion:
                raise ValueError("total_tokens 须等于输入与输出之和")
        if (self.conflicts_detected is not None and self.conflicts_resolved is not None
                and self.conflicts_resolved > self.conflicts_detected):
            raise ValueError("conflicts_resolved 不能大于 conflicts_detected")
        return self


class EvalCase(PublicModel):
    """B 按案例保存同一输入下的两种策略结果。"""

    case_id: Text
    case_title: Text
    dynamic: EvalMetrics
    round_robin: EvalMetrics


class EvalSummary(PublicModel):
    """B 写入 summary.json，C 用于评测看板。"""

    generated_at: Timestamp
    llm_model: Text
    cases: list[EvalCase] = Field(default_factory=list)
    aggregate: dict[str, JsonValue] = Field(default_factory=dict)
