"""Model-led planning, activity records and independently replayable calendar checks."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
import json
import re
from typing import Any, Callable

from agents.conversation.skill_loader import load_skill
from agents.fitness_schedule import (
    DAY_MINUTES,
    DAY_SLOTS,
    MEAL_GUARD_MINUTES,
    SLEEP_GUARD_MINUTES,
    SLEEP_GOAL_HOURS,
    WEEKDAYS,
    _build_evidence,
    _clock_to_minutes,
    _energy_kcal,
    _fixed_evidence_id,
    _intervals_overlap,
    _meal_evidence_id,
    _meal_interval_abs,
    _minutes_to_clock,
    _session_indices,
    _sleep_bounds,
    _sleep_hours,
    _slot_occurrences,
    _time_tag,
    _weekday,
    latest_nutrition,
    load_exercise_library,
    week_dates,
)
from agents.fitness_followup import (
    ActivityReview, checked_session_inputs, published_activity, receipt, review_source, review_tool, thread_activity,
)
from agents.fitness_period import (
    NoTrainingWindow, expand_rotation, free_ranges, group_windows, rotation_schema,
    valid_weekdays, weekday_schema,
)
from agents.live_runtime import run_model_tool_loop
from agents import fitness_solo
from agents.fitness_records import estimate_and_record, preview_mismatch, preview_receipt
from tools.activity_reference import find_activity, find_tool, guidance_reference, source_reference
from tools.activity_choices import (
    activity_venue, change_minutes, execution_guide, expanded_bans, injury_notice, preference_schema,
    prepare_choices, venue_transit, with_default_transit,
)
from tools.activity_energy import apply_records, changed_completed_session, estimate_tool
from tools.activity_discussion import timing_failure, timing_feedback, timing_receipt, unsupported_reply
from agents.medical_common import model_turn_budget, quote_is_grounded, user_sources
from core.artifacts import build_expert_result
from core.delivery_checks import incomplete_activity, unsafe_instruction
from core.delivery_summary import activity_blocks
from core.model_client import redact
from tools.activity_timing import (
    check_transitions, meal_is_locked, meal_transition, timing_issues, timing_for, transition_schema,
    transition_overview, transition_source,
)
from core.schemas import (
    ActivityDay,
    BlackboardContext,
    ConflictCode,
    ConflictSignal,
    EvidenceItem,
    ExerciseSession,
    ExpertId,
    ExpertResult,
    FitnessArtifact,
    HealthFlag,
    JudgmentNode,
    Meal,
    NutritionArtifact,
    Replacement,
    RiskArtifact,
    ScheduleSlot,
    UserHealthProfile,
)

TIME_PATTERN = r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"
SCENES = ("any", "home", "outdoor", "gym", "court")
INTENSITIES = ("any", "low", "medium", "high")
_INJURY_FLAGS = frozenset({"acute_joint_swelling", "acute_injury", "unable_to_bear_weight"})
RED_FLAG_SYMPTOMS = (
    "chest_pain", "chest_tightness", "dizziness", "blackout", "dyspnea",
    "cold_sweat", "nausea", "acute_joint_swelling", "acute_injury",
    "unable_to_bear_weight", "severe_hypertension", "severe_headache", "palpitation",
)
SYMPTOM_QUOTE_PATTERNS = {
    "chest_pain": re.compile(r"胸(?:口|部|前区)?(?:疼|痛)|心口(?:疼|痛)"),
    "chest_tightness": re.compile(
        r"胸闷|胸(?:口|部)?(?:不舒服|不适)|胸.{0,6}(?:发闷|闷|紧|压迫|压榨|憋)|压迫感"
    ),
    "dizziness": re.compile(r"头晕|眩晕|头昏|晕眩|眼前发黑|黑蒙|头重脚轻"),
    "blackout": re.compile(r"晕厥|昏厥|昏倒|失去意识|意识丧失|短暂昏迷"),
    "dyspnea": re.compile(r"呼吸困难|喘不上气|喘不过气|气短|透不过气|呼吸急促"),
    "cold_sweat": re.compile(r"冷汗|出虚汗|冒冷汗"),
    "nausea": re.compile(r"恶心|想吐|呕吐|反胃"),
    "acute_joint_swelling": re.compile(r"(?:关节|膝|踝|腕|肘|肩).{0,4}(?:肿|积水)|关节肿胀"),
    "acute_injury": re.compile(
        r"扭伤|拉伤|挫伤|摔伤|受伤|急性损伤|(?:扭|崴)(?:到|了|着)?(?:左|右)?(?:脚|踝|膝|手腕|腰)"
        r"|(?:脚踝?|踝关节|膝盖?|手腕|腰)(?:给|又|刚)?(?:扭|崴)(?:到|了|着)"
    ),
    "unable_to_bear_weight": re.compile(r"不能负重|无法负重|不能走|站不住|踩不了地|不能着地"),
    "severe_hypertension": re.compile(r"(?:血压|收缩压|高压)\s*[:：]?\s*(\d{2,3})\s*[/／]\s*(\d{2,3})"),
    "severe_headache": re.compile(r"(?:剧烈|严重|很厉害的?)(?:头痛|头疼)|(?:头痛|头疼)(?:剧烈|严重|得厉害)"),
    "palpitation": re.compile(r"心悸|心慌|明显心跳|心跳(?:得|得特别|特别|非常)?(?:厉害|很快|过快)"),
}
FALLBACK_ANSWER = (
    "暂时无法完成本次行动核对。请补充场地、器械、可用时段和本人当前身体情况；"
    "如有胸闷、胸痛、晕厥或明显呼吸困难，请先暂停运动并及时就医。"
)
OFFLINE_NOTE = (
    "模型或工具循环不可用，本次已切换到离线确定性规则兜底；"
    "该降级不理解自然语言中的否定、家属、单次意图或场地约束，只使用已结构化字段。"
)

# The public audit accepts only these codes. Keep model-facing validation
# details (including source quotes and calendar labels) out of that projection.
_FREE_SLOT = "从该日 available_windows 另选能容纳完整动作的空窗，保留原可用时段限制。"
_LOOKUP = "按原有资源、强度和禁忌重新 lookup_exercises，只用返回的 name 原名。"
_CORRECTIONS = {
    "date_outside_window": "按 plan_window 的 date 和 weekday 核对获准日期，勿假定首日是周一。",
    "slot_clock": "用 HH:MM，训练开始按 5 分钟刻度，可用窗口起止用整点或半点，结束须晚于开始。",
    "slot_availability": _FREE_SLOT,
    "slot_midnight": _FREE_SLOT,
    "slot_fixed": _FREE_SLOT,
    "slot_sleep": _FREE_SLOT,
    "slot_bedtime": _FREE_SLOT,
    "slot_meal": _FREE_SLOT,
    "slot_post_meal": _FREE_SLOT,
    "slot_overlap": "按前一项开始时间加时长计算结束时间，后续动作须在其后且仍在空窗内。",
    "exercise_unknown": _LOOKUP,
    "exercise_restricted": _LOOKUP,
    "exercise_resource": _LOOKUP,
    "exercise_intensity": _LOOKUP,
    "arguments_duration": "duration_min 须为 5 到 240 的整数，且完整时长应能放入空窗。",
    "arguments_source": "只使用可核实的用户原话连续引文，核对对应来源和实际含义。",
    "arguments_schema": "按工具定义逐项核对报错字段、必填项、类型和允许值。",
    "state_blocked": "遵守当前阻断或授权范围，不能继续时如实说明，勿扩大范围。",
    "state_committed": "已有提交回执，请按回执回答，不要重复提交。",
    "state_execution": "未能完成工具核对，请说明未核实的部分。",
}


class _ValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _tool_error(message: str, *codes: str, **fields: Any) -> dict[str, Any]:
    details = list(dict.fromkeys(codes))
    correction = _CORRECTIONS[details[0]]
    if issues := fields.get("issues"):
        correction = (f"先检查 sessions[{issues[0]['index']}]。{correction}"
                      "逐项修正其余问题后按原授权重交完整列表，不要原样重试。")
    return {"status": "tool_error", "error": message, "detail_codes": details,
            "correction": correction, **fields}


def _failure_trace(trace: list[dict[str, Any]], names: set[str]) -> list[dict[str, Any]]:
    """Rebuild failure rows from allowlists, never redact and forward runtime payloads."""
    failures = []
    for row in trace:
        kind = row.get("kind")
        if kind == "invalid_tool_request":
            # Schema errors have a registered path. Never parse raw_response for a name.
            path = str(row.get("error", "")).removeprefix("缺少必填字段：")
            prefix, separator, _ = path.partition(".arguments")
            name = prefix if separator and prefix in names else ""
            status, details = "not_executed", ["arguments_schema"]
        elif kind == "tool_call":
            result = row.get("result")
            if not isinstance(result, dict) or result.get("status") not in ("tool_error", "blocked", "rejected"):
                continue
            name = row.get("tool")
            name = name if isinstance(name, str) and name in names else ""
            status = result["status"]
            args = row.get("arguments")
            if isinstance(args, dict) and "invalid_arguments" in args:
                status, details = "not_executed", ["arguments_schema"]
            elif args == {"arguments": "未执行"}:
                status, details = "not_executed", ["state_execution"]
            else:
                codes = result.get("detail_codes")
                details = ([c for c in codes if isinstance(c, str) and c in _CORRECTIONS]
                           if isinstance(codes, list) else [])
                if not details:
                    details = ["state_blocked" if status != "tool_error" else "state_execution"]
        else:
            continue
        failures.append({"kind": kind, "tool": name, "result": {
            "status": status, "executed": status != "not_executed",
            "failure_codes": list(dict.fromkeys(code.partition("_")[0] for code in details)),
            "detail_codes": list(dict.fromkeys(details)),
        }})
    return failures


def _safe_loop_warnings(warnings: list[str]) -> list[str]:
    # Provider exception messages can contain request or response bodies.
    safe = []
    for warning in warnings:
        if (warning.startswith("模型调用失败：ModelNetworkError") or
                re.fullmatch(r"模型调用失败：ModelCallError（模型调用失败（已尝试 \d+ 次）：模型服务连接失败）", warning)):
            safe.append("模型调用失败，模型服务连接失败。")
        elif warning.startswith("模型调用失败：ModelCallTimeout"):
            safe.append("模型调用失败，模型请求超时。")
        elif warning.startswith("模型调用失败"):
            safe.append("模型调用失败，未能完成本轮核对。")
        elif warning in {
            "模型原生工具调用结构无效，重复错误已停止。", "模型原生工具调用结构无效，已要求修正。",
            "原生工具执行存在失败，重复错误已停止。", "原生工具执行存在失败，已返回逐项错误供修正。",
            "模型工具请求未通过校验，重复错误已停止。", "模型工具请求未通过校验，已返回具体字段错误供修正。",
            "工具执行失败，重复错误已停止。", "工具执行失败，已返回错误供修正。",
            "模型答复未通过落盘一致性检查，已诚实降级，未宣称修改已完成",
            "达到本轮模型调用上限，已保留可核实的工具结果。",
            "已在达到本轮模型调用上限前提前收口：已有成功产物，连续重复只读查询无进展。",
        }:
            safe.append(warning)
        else:
            safe.append("本轮核对存在未确认事项。")
    return safe


@dataclass
class _ToolState:
    artifact: FitnessArtifact | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    red_flag: bool = False
    safety_answer: str | None = None
    red_flag_audit: dict[str, Any] = field(default_factory=dict)
    transitions: list[dict[str, Any]] = field(default_factory=list)
    online: bool = False
    checked_sections: dict[str, dict | None] = field(default_factory=dict)
    estimate: dict[str, Any] | None = None


@lru_cache(maxsize=3)
def load_fitness_skill(*, meal_question: bool = False, activity_interval: bool = False) -> str:
    """Load C's short runtime skill; never expose repository instructions to the model."""
    value = load_skill("fitness_schedule")
    original, heading, interval = value.partition("\n## 引用行动原件核对餐时")
    if meal_question:
        return original
    return original.partition("\n## 群聊单餐答疑")[0] + (heading + interval if activity_interval else "")


def _equipment_values() -> list[str]:
    values = {str(item.get("equipment", "none")) for item in load_exercise_library()["exercises"]}
    return ["any", *sorted(values | {"special"})]


def _filter_object() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            **preference_schema(SCENES, _equipment_values()),
            "scene": {"type": "string", "enum": list(SCENES),
                      "description": "场地要求。球场填 court，多个场景用 allowed_resources，这里填 any"},
            "equipment": {"type": "string", "enum": _equipment_values(),
                          "description": "单一器械限制；若用 allowed_resources，这里填 any；无器械必须传 none"},
            "intensity": {"type": "string", "enum": list(INTENSITIES),
                          "description": "强度：any/low/medium/high"},
            "allowed_resources": {
                "type": "array",
                "minItems": 1,
                "maxItems": 16,
                "uniqueItems": True,
                "description": (
                    "可选：用户实际可用的场地-器械组合集合。'有游泳池/有哑铃'只说明可用，"
                    "不表示必须使用；例如家里泳池且可做普通居家运动时传 "
                    "[{scene:home,equipment:none},{scene:home,equipment:pool}]，可混合水陆动作。"
                    "不要擅自假设未提到的 mat/band/dumbbell 等专用器械；用户没说不能出门时，"
                    "可另列 outdoor/none 作为通用无器械备选。只有用户明确说'只能/必须'时才只列一个组合。"
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "scene": {"type": "string", "enum": list(SCENES)},
                        "equipment": {"type": "string", "enum": _equipment_values()},
                    },
                    "required": ["scene", "equipment"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["scene", "equipment", "intensity"],
        "additionalProperties": False,
    }


def tool_definitions(period_days: int = 7, *, scoped: bool = False) -> list[dict[str, Any]]:
    """Keep the existing weekly contract and offer compact period inputs where needed."""
    availability = {
        "type": "array", "maxItems": 14,
        "description": "用户可运动时段。每项适用于所有日期或指定 date 或 weekdays，查询和提交传同一组。",
        "items": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "format": "date"},
                "weekdays": weekday_schema(),
                "precision": {"type": "string", "enum": ["minute"], "description": "起止不是整点或半点时须填 minute，逐分钟核对。"},
                "start_time": {"type": "string", "pattern": TIME_PATTERN},
                "end_time": {"type": "string", "pattern": TIME_PATTERN},
            },
            "required": ["start_time", "end_time"],
            "additionalProperties": False,
        },
    }
    tools = [
        {
            "name": "lookup_exercises",
            "description": (
                "从本地动作库筛选符合可用场地/器械组合、强度和当前本人禁忌的动作。"
                "用户说'有泳池/有哑铃'只表示可选资源，不是必须使用；可用多个组合时传 "
                "allowed_resources（如 home/none + home/pool），不要只查某一资源。"
                "先由你结合语境区分本人当前伤病、否定未受伤、既往已恢复和家属情况，"
                "再传 knee_injury；为 true 时必须附用户原话连续引用。"
                "风控 contraindicated_movements 由工具自动合并，不能覆盖。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    **_filter_object()["properties"],
                    "knee_injury": {"type": "boolean",
                                    "description": "仅当本人当前确需保护膝关节时为 true"},
                    "knee_injury_quote": {"type": "string", "minLength": 1,
                                          "description": "支持 knee_injury 判断的用户原话连续引用"},
                    "knee_injury_source_index": {"type": "integer", "minimum": 0},
                },
                "required": ["scene", "equipment", "intensity", "knee_injury"],
                "additionalProperties": False,
            },
        },
        {
            "name": "check_available_slots",
            "description": (
                "传 dates 查 1 到 7 个日期（含已排动作），或传 all_dates=true 查整个周期的空档分组。自动扣除固定安排、"
                "睡眠、睡前 2 小时、上游餐时与餐后 1 小时；可选 availability_windows "
                "表达用户可运动时段（非整点或半点用 precision=minute）。支持 transitions 预留交通与洗澡等时间。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "dates": {"type": "array", "minItems": 1, "maxItems": 7, "uniqueItems": True,
                              "items": {"type": "string", "format": "date"}},
                    "duration_min": {"type": "integer", "minimum": 5, "maximum": 240},
                    "all_dates": {"type": "boolean", "enum": [True]},
                    "availability_windows": availability,
                },
                "required": ["duration_min"],
                "oneOf": [{"required": ["dates"]}, {"required": ["all_dates"]}],
                "additionalProperties": False,
            },
        },
        {
            "name": "commit_fitness_plan",
            "description": (
                "提交你选定的单次、部分周或整周安排，工具做确定性硬校验并生成 FitnessArtifact。"
                "支持同一天多个动作按 5 分钟刻度顺次排入；会拒绝未知动作、风控禁用动作、本人当前膝伤禁忌、"
                "不在可用资源集合内的场地/器械组合、强度不符、固定安排/睡眠/餐后保护冲突以及训练重叠。"
                "若计划混合泳池与非水中动作，constraints.allowed_resources 必须同时列出对应可用组合。"
                "失败时返回具体问题与真实空窗，必须按反馈修正后重试，不得宣称已排程。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["single", "partial_week", "full_week"]},
                    "sessions": {
                        "type": "array", "minItems": 1, "maxItems": 28,
                        "description": "可同一天安排多个动作或环节，整周最多28项；完整周计划通常每天2-3项（热身/主项/力量或拉伸），不要默认每天只写一个孤立动作；单次咨询保持1项。",
                        "items": {
                            "type": "object",
                            "properties": {
                                "date": {"type": "string", "format": "date"},
                                "start_time": {"type": "string", "pattern": TIME_PATTERN},
                                "exercise": {"type": "string", "minLength": 1},
                                "duration_min": {"type": "integer", "minimum": 5, "maximum": 240},
                            },
                            "required": ["date", "start_time", "exercise"],
                            "additionalProperties": False,
                        },
                    },
                    "constraints": _filter_object(),
                    "knee_injury": {"type": "boolean"},
                    "knee_injury_quote": {"type": "string", "minLength": 1},
                    "knee_injury_source_index": {"type": "integer", "minimum": 0},
                    "availability_windows": availability,
                },
                "required": ["scope", "sessions", "constraints", "knee_injury"],
                "additionalProperties": False,
            },
        },
        {
            "name": "check_exercise_red_flags",
            "description": (
                "独立检查你从用户原话中提取的当前运动不适。只对 subject=self 且 status=current "
                "的条目触发；家属、否定、既往或已恢复情况不触发。每条必须附用户原话连续引用。"
                "命中红旗时返回必须停止运动并就医的硬指令，阻断常规训练输出。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "findings": {
                        "type": "array", "maxItems": 24,
                        "items": {
                            "type": "object",
                            "properties": {
                                "symptom": {"type": "string", "enum": list(RED_FLAG_SYMPTOMS)},
                                "subject": {"type": "string", "enum": ["self", "family", "other"]},
                                "status": {"type": "string",
                                           "enum": ["current", "historical", "recovered", "absent"]},
                                "quote": {"type": "string", "minLength": 1},
                                "source_index": {"type": "integer", "minimum": 0},
                            },
                            "required": ["symptom", "subject", "status", "quote"],
                            "additionalProperties": False,
                        },
                    },
                    "ongoing": {"type": "boolean"},
                    "exercise_triggered": {"type": "boolean"},
                    "rest_improved": {"type": "boolean"},
                },
                "required": ["findings"],
                "additionalProperties": False,
            },
        },
    ]
    commit = tools[2]["parameters"]
    props = commit["properties"]
    tools[1]["parameters"]["properties"].update(
        transitions=transition_schema(),
        scene={"type": "string", "enum": list(SCENES), "description": "用于估算出行、更衣或洗漱的预留时间。"},
    )
    props["constraints"]["properties"]["transitions"] = transition_schema()
    if period_days != 7:
        props["scope"]["enum"].append("period")
        props["rotation"] = rotation_schema(TIME_PATTERN)
        props["rest_dates"] = {
            "type": "array", "maxItems": period_days, "uniqueItems": True,
            "description": "搭配 rotation 指定另外休息的日期",
            "items": {"type": "string", "format": "date"},
        }
        props["sessions"]["description"] = "明确指定日期的动作。与 rotation 并用时覆盖所列日期整日。"
        commit["required"].remove("sessions")
        tools[2]["description"] += (
            f"当前 {period_days} 天。整段计划用 scope=period 配 rotation，按实际日期核对每组，无须抄写整段。"
        )
    if scoped:
        props["scope"]["enum"].append("scoped")
        props["sessions"]["minItems"] = 0
        props["sessions"]["description"] = (
            "局部调整按本轮获准范围填写替换项，每项给 date、start_time、exercise、duration_min。"
            "仅在明确取消获准项目时传空列表，其他日期不传。"
        )
        commit["required"] = ["scope"]
        tools[2]["description"] += (
            "已声明 revise 时仅传 scope=scoped 和获准日期或指定动作的替换 sessions，"
            "明确取消这些动作时传空列表。原运动条件和其他动作自动保留。"
        )
    return tools


def _validate_clock(
    value: Any, name: str, *, half_hour: bool = False, step_minutes: int | None = None
) -> int:
    if not isinstance(value, str) or not re.fullmatch(TIME_PATTERN, value):
        raise _ValidationError("slot_clock", f"{name} 须为 HH:MM")
    try:
        minutes = _clock_to_minutes(value)
    except (TypeError, ValueError):
        raise _ValidationError("slot_clock", f"{name} 须为 HH:MM") from None
    if not 0 <= minutes < DAY_MINUTES:
        raise _ValidationError("slot_clock", f"{name} 超出当日范围")
    if half_hour and minutes % 30:
        raise _ValidationError("slot_clock", f"{name} 须落在半小时格的整点或半点")
    if step_minutes is not None and minutes % step_minutes:
        raise _ValidationError("slot_clock", f"{name} 须落在 {step_minutes} 分钟刻度")
    return minutes


def _filter_values(
    arguments: dict[str, Any], library: dict[str, Any]
) -> tuple[list[tuple[str, str]], str]:
    scene = arguments.get("scene", "any")
    equipment = arguments.get("equipment", "any")
    intensity = arguments.get("intensity", "any")
    equipments = set(_equipment_values())
    if scene not in SCENES:
        raise ValueError("scene 不在允许值内")
    if equipment != "any" and equipment not in equipments:
        raise ValueError("equipment 不在动作库允许值内")
    if intensity not in INTENSITIES:
        raise ValueError("intensity 不在允许值内")
    raw_resources = arguments.get("allowed_resources")
    if raw_resources is None:
        return [(str(scene), str(equipment))], str(intensity)
    if not isinstance(raw_resources, list) or not raw_resources:
        raise ValueError("allowed_resources 须为非空列表")
    resources: list[tuple[str, str]] = []
    for index, item in enumerate(raw_resources):
        if not isinstance(item, dict) or set(item) != {"scene", "equipment"}:
            raise ValueError(f"allowed_resources[{index}] 须且只能包含 scene、equipment")
        rule_scene = item.get("scene")
        rule_equipment = item.get("equipment")
        if rule_scene not in SCENES:
            raise ValueError(f"allowed_resources[{index}].scene 不在允许值内")
        if rule_equipment != "any" and rule_equipment not in equipments:
            raise ValueError(f"allowed_resources[{index}].equipment 不在动作库允许值内")
        resources.append((str(rule_scene), str(rule_equipment)))
    return list(dict.fromkeys(resources)), str(intensity)


def _resource_rows(resources: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"scene": scene, "equipment": equipment} for scene, equipment in resources]


def _resource_label(resources: list[tuple[str, str]]) -> str:
    return "、".join(f"{scene}/{equipment}" for scene, equipment in resources)


def _exercise_matches_resources(
    item: dict[str, Any], resources: list[tuple[str, str]]
) -> bool:
    item_scene = str(item.get("scene") or "any")
    item_equipment = str(item.get("equipment") or "none")
    for scene, equipment in resources:
        scene_ok = scene == "any" or item_scene in (scene, "any")
        equipment_ok = equipment == "any" or item_equipment == equipment
        if scene_ok and equipment_ok:
            return True
    return False


def _injury_flag(arguments: dict[str, Any], sources: list[str]) -> tuple[bool, str | None]:
    knee = arguments.get("knee_injury", False)
    if not isinstance(knee, bool):
        raise ValueError("knee_injury 须为布尔值")
    quote = arguments.get("knee_injury_quote")
    source_index = arguments.get("knee_injury_source_index")
    if knee and not quote:
        raise _ValidationError("arguments_source", "knee_injury=true 时必须提供 knee_injury_quote，且引用必须来自用户原话")
    if quote is not None:
        if not quote_is_grounded(quote, sources, source_index):
            raise _ValidationError("arguments_source", "knee_injury_quote 不在本次会话用户原话中")
    return knee, quote


def _risk_bans(context: BlackboardContext) -> list[str]:
    risk = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    if risk is None or not isinstance(risk.structured_artifact, RiskArtifact):
        return []
    return expanded_bans(str(name) for name in risk.structured_artifact.contraindicated_movements
                         if isinstance(name, str) and name.strip())


def _allowed_exercises(
    library: dict[str, Any], resources: list[tuple[str, str]], intensity: str,
    knee_injury: bool, risk_bans: list[str],
) -> list[dict[str, Any]]:
    banned = set(risk_bans)
    allowed = []
    for item in library["exercises"]:
        name = str(item["name"])
        if name in banned:
            continue
        if knee_injury and fitness_solo.knee_blocked(item):
            continue
        if not _exercise_matches_resources(item, resources):
            continue
        if intensity != "any" and item.get("intensity") != intensity:
            continue
        allowed.append(item)
    return allowed


def _replacement_plan(
    library: dict[str, Any], blocked_names: set[str], allowed: list[dict[str, Any]]
) -> list[dict[str, str]]:
    by_name = {str(item["name"]): item for item in library["exercises"]}
    allowed_names = {str(item["name"]) for item in allowed}
    available_names = [str(item["name"]) for item in allowed]
    if not available_names:
        return []
    replacements = []
    for name in sorted(blocked_names):
        item = by_name.get(name)
        if item is None:
            continue
        preferred = item.get("replacement")
        replacement = preferred if preferred in allowed_names else available_names[0]
        reason = str(item.get("reason") or "禁忌动作，改用符合场地、器械和当前禁忌的动作")
        replacements.append({
            "original": name,
            "replacement": str(replacement),
            "reason": f"{reason}；替代动作 {replacement} 已通过当前筛选",
        })
    return replacements


def _busy_intervals(
    profile: UserHealthProfile, context: BlackboardContext, days: list[str]
) -> list[tuple[int, int, str, str]]:
    """Return exact half-open occupied intervals relative to the plan start.

    The half-hour grid remains a coarse lookup aid. Commit validation uses these
    minute-level intervals so an exercise ending exactly when a fixed meeting
    starts (or starting exactly when it ends) is not treated as an overlap.
    """
    intervals: list[tuple[int, int, str, str]] = []
    for slot in profile.fixed_schedule:
        for interval in _slot_occurrences(slot, days, margin=180):
            reason = f"固定安排：{slot.label} {slot.day_of_week} {slot.start_time}–{slot.end_time}"
            intervals.append((interval[0], interval[1], reason, "slot_fixed"))

    sleep_bounds = _sleep_bounds(profile)
    if sleep_bounds is not None:
        start, end = sleep_bounds
        sleep_reason = f"睡眠保护：{profile.sleep_window}"
        guard_reason = f"睡前 {SLEEP_GUARD_MINUTES} 分钟保护：{profile.sleep_window}"
        guard_start = start - SLEEP_GUARD_MINUTES
        for day_index in range(len(days)):
            day_start = day_index * DAY_MINUTES
            if end <= start:
                intervals.append((day_start, day_start + end, sleep_reason, "slot_sleep"))
                intervals.append((day_start + start, day_start + DAY_MINUTES, sleep_reason, "slot_sleep"))
            else:
                intervals.append((day_start + start, day_start + end, sleep_reason, "slot_sleep"))
            if guard_start >= 0:
                intervals.append((day_start + guard_start, day_start + start, guard_reason, "slot_bedtime"))
            else:
                midnight = day_start + DAY_MINUTES
                intervals.append((midnight + guard_start, midnight, guard_reason, "slot_bedtime"))
                if start:
                    intervals.append((day_start, day_start + start, guard_reason, "slot_bedtime"))

    nutrition = latest_nutrition(context)
    if nutrition is not None and isinstance(nutrition.structured_artifact, NutritionArtifact):
        for day, plan in nutrition.structured_artifact.daily_plans.items():
            if day not in days:
                continue
            day_index = days.index(day)
            for meal_index, meal in enumerate(plan.meals):
                if not meal.occupies_time:
                    continue
                meal_start, meal_end = _meal_interval_abs(day_index, meal)
                meal_reason = (f"餐时：{day} meals[{meal_index}] "
                               f"{meal.start_time}–{meal.end_time}")
                intervals.append((meal_start, meal_end, meal_reason, "slot_meal"))
                guard_end = meal_end + MEAL_GUARD_MINUTES
                guard_minute = _clock_to_minutes(meal.end_time) + MEAL_GUARD_MINUTES
                guard_clock = ("次日 " if guard_minute >= DAY_MINUTES else "") + _minutes_to_clock(
                    guard_minute % DAY_MINUTES)
                guard_reason = (f"餐后 {MEAL_GUARD_MINUTES} 分钟保护：{day} "
                                f"meals[{meal_index}] 至 {guard_clock}")
                intervals.append((meal_end, guard_end, guard_reason, "slot_post_meal"))
    return intervals


def _interactive_timing(context):
    # 历史快照与课程两种调度沿用原半开区间。显式转场条件各入口一律核验。
    hints = context.memory_hints
    return bool(hints.get("team_assignment") or hints.get("expert_thread") or hints.get("interactive_schedule"))


def _busy_by_day(profile: UserHealthProfile, context: BlackboardContext, days: list[str],
                 transitions=(), availability=None):
    """扣掉转场后查空档和提交校验使用同一组区间，连续多个动作只预留一次。"""
    calendar = defaultdict(list)
    rows = _busy_intervals(profile, context, days)
    nutrition = latest_nutrition(context)
    menu = nutrition.structured_artifact if nutrition else None
    if isinstance(menu, NutritionArtifact):
        offsets = {day: i * DAY_MINUTES for i, day in enumerate(days)}
        for day, plan in menu.daily_plans.items():
            if day not in offsets:
                continue
            for index, meal in enumerate(plan.meals):
                rule = meal_transition(meal, transitions, day, index, assume=_interactive_timing(context))
                if meal.occupies_time and rule and rule["before_min"]:
                    start = offsets[day] + _clock_to_minutes(meal.start_time)
                    rows.append((start - rule["before_min"], start,
                                 f"餐前赶路和取餐预留 {rule['before_min']} 分钟", "slot_meal"))
    for left, right, reason, code in rows:
        # 靠近午夜的上一段安排也可能影响下一天能否准时训练。
        lo, hi = left // DAY_MINUTES, (right - 1) // DAY_MINUTES
        for i in range(max(0, lo - 1), min(len(days), hi + 2)):
            rule = timing_for(transitions, days[i], "exercise")
            before, after = rule.get("before_min", 0), rule.get("after_min", 0)
            if code == "slot_fixed" and not rule and _interactive_timing(context):
                # 只为紧贴固定行程的居家短练留收拾时间，不缩短独立的可用小窗口。
                before = after = 5
            elif code == "slot_bedtime":
                # 睡前保护段本身已留出收拾时间，不再重复扣减。
                before = after = 0
            elif code == "slot_post_meal":
                # 餐后保护的是开练时刻，期间可以换衣、去场地。
                before = after = 0
            if left - after < (i + 1) * DAY_MINUTES and right + before > i * DAY_MINUTES:
                suffix = (f"（另留训练前 {before}、训练后 {after} 分钟转场）" if before or after else "")
                calendar[i].append((left - after, right + before, reason + suffix, code))
    if availability:
        for i, day in enumerate(days):
            rule = timing_for(transitions, day, "exercise")
            precise = any(isinstance(window, dict) and window.get("precision") == "minute"
                          for window in availability)
            if not rule and not precise:
                continue
            _allowed_offsets(availability, day, days)
            spans = sorted((_clock_to_minutes(w["start_time"]), _clock_to_minutes(w["end_time"]))
                           for w in availability if w.get("date", day) == day
                           and _weekday(day) in w.get("weekdays", WEEKDAYS))
            merged = []
            for left, right in spans:
                if merged and merged[-1][1] >= left:
                    left, prior = merged.pop()
                    right = max(right, prior)
                merged.append((left, right))
            base, cursor = i * DAY_MINUTES, 0
            reason = "可用时段还需留出训练前后转场" if rule else "不在可用时段内"
            for left, right in merged:
                start, end = left + rule.get("before_min", 0), right - rule.get("after_min", 0)
                if start >= end:
                    continue
                if start > cursor:
                    calendar[i].append((base + cursor, base + start, reason, "slot_availability"))
                cursor = end
            if cursor < DAY_MINUTES:
                calendar[i].append((base + cursor, base + DAY_MINUTES, reason, "slot_availability"))
    return calendar


def _allowed_offsets(
    availability_windows: list[dict[str, Any]] | None, day: str, dates: list[str]
) -> set[int]:
    if availability_windows is None or availability_windows == []:
        return set(range(DAY_SLOTS))
    if not isinstance(availability_windows, list) or len(availability_windows) > 14:
        raise ValueError("availability_windows 请提供至多 14 个窗口")
    allowed: set[int] = set()
    for index, window in enumerate(availability_windows):
        if (not isinstance(window, dict) or window.get("precision", "minute") != "minute"
                or set(window) - {"precision"} not in (
            {"start_time", "end_time"}, {"date", "start_time", "end_time"},
            {"weekdays", "start_time", "end_time"},
        )):
            raise ValueError(f"availability_windows[{index}] 请提供起止时间，日期与星期不可同时指定")
        if "date" in window and window["date"] not in dates:
            raise _ValidationError("date_outside_window", f"availability_windows[{index}].date 不在本周期内")
        if "weekdays" in window and not valid_weekdays(window["weekdays"]):
            raise ValueError(f"availability_windows[{index}].weekdays 请从 Mon 至 Sun 选择不重复的星期")
        start = _validate_clock(window["start_time"], f"availability_windows[{index}].start_time",
                                half_hour="precision" not in window)
        end = _validate_clock(window["end_time"], f"availability_windows[{index}].end_time",
                              half_hour="precision" not in window)
        if end <= start:
            raise _ValidationError("slot_clock", f"availability_windows[{index}] 结束须晚于开始")
        if window.get("date", day) == day and _weekday(day) in window.get("weekdays", WEEKDAYS):
            allowed.update(range(start // 30, (end + 29) // 30))
    return allowed


def _day_windows(
    profile: UserHealthProfile, context: BlackboardContext, days: list[str],
    date_key: str, duration_min: int,
    availability_windows: list[dict[str, Any]] | None = None,
    *, calendar=None,
) -> dict[str, Any]:
    if date_key not in days:
        raise _ValidationError("date_outside_window", f"日期 {date_key} 不在当前周期 {days[0]} 至 {days[-1]}")
    day_index = days.index(date_key)
    if calendar is None:
        calendar = _busy_by_day(profile, context, days, availability=availability_windows)
    occupied = calendar[day_index]
    offsets = _allowed_offsets(availability_windows, date_key, days)
    available_windows = []
    for left, right in free_ranges(offsets, occupied, day_index):
        first = (left + 4) // 5 * 5
        end = min(right, DAY_MINUTES - 1)
        latest = (end - duration_min) // 5 * 5
        if latest < first:
            continue
        available_windows.append({
            "start_time": _minutes_to_clock(first), "end_time": _minutes_to_clock(end),
            "latest_start_time": _minutes_to_clock(latest), "max_duration_min": end - first,
        })
    base = day_index * DAY_MINUTES
    occupied_windows = [
        {"start_time": _minutes_to_clock(max(0, left - base)),
         "end_time": _minutes_to_clock(min(DAY_MINUTES, right - base)),
         "reasons": [reason]}
        for left, right, reason, _ in sorted(occupied) if right > left
    ]
    return {
        "date": date_key, "weekday": _weekday(date_key),
        "available_windows": available_windows, "occupied_windows": occupied_windows,
    }


def _lookup(profile: UserHealthProfile, context: BlackboardContext,
            arguments: dict[str, Any], sources: list[str]) -> dict[str, Any]:
    library = load_exercise_library()
    resources, intensity = _filter_values(arguments, library)
    knee_injury, quote = _injury_flag(arguments, sources)
    risk_bans = _risk_bans(context)
    if notice := injury_notice(profile, context):
        return {"status": "blocked", "count": 0, "exercises": [], "reason": notice}
    risk = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    active_flags = set(profile.health_flags)
    if risk and isinstance(risk.structured_artifact, RiskArtifact):
        active_flags.update(risk.structured_artifact.risk_flags)
    knee_injury = knee_injury or HealthFlag.KNEE_INJURY in active_flags
    library, _ = prepare_choices(library, arguments, sources, risk_bans)
    if "walk_tolerance" in arguments:
        if not fitness_solo.short_solo_turn(context) or risk_bans:
            raise _ValidationError("exercise_restricted", "本轮不能按个人自述新增活动。")
        library = fitness_solo.scoped_choices(
            library, context, profile, arguments, arguments["walk_tolerance"], knee_injury, quote)
    allowed = _allowed_exercises(library, resources, intensity, knee_injury, risk_bans)
    blocked_risk = sorted(set(risk_bans) & {str(item["name"]) for item in library["exercises"]})
    blocked_knee = sorted({
        str(item["name"]) for item in library["exercises"] if fitness_solo.knee_blocked(item)
    }) if knee_injury else []
    replacement_basis = _replacement_plan(library, set(blocked_risk) | set(blocked_knee), allowed)
    rows = [{
        "name": item["name"],
        "met": item.get("met"),
        "duration_min": item.get("duration_min"),
        "intensity": item.get("intensity"),
        "scene": item.get("scene"),
        "equipment": item.get("equipment"),
        "knee_safe": item.get("knee_safe"),
        **({"reference": item["source_code"], "effort": item["effort"]} if item.get("source_code") else {}),
    } for item in allowed]
    result: dict[str, Any] = {
        "status": "ok",
        "filters": {
            "scene": arguments.get("scene", "any"),
            "equipment": arguments.get("equipment", "any"),
            "allowed_resources": _resource_rows(resources),
            "intensity": intensity,
            "knee_injury": knee_injury, "knee_injury_quote": quote,
        },
        "count": len(rows),
        "exercises": rows,
        "blocked_by_risk": blocked_risk,
        "blocked_by_current_knee_injury": blocked_knee,
        "replacement_basis": replacement_basis,
        "diversity_note": (
            "allowed_resources 是可用资源集合，不要求每次使用其中每项；"
            "用户要求更多元时，请尽量从不同场景、器械和动作名称中选取，不要只重复一两种。"
        ),
    }
    if not rows:
        result["note"] = "当前筛选条件下没有可用动作；不得编造动作，请说明约束冲突或请用户放宽条件。"
    elif "walk_tolerance" in arguments:
        result["note"] = ("仅按本轮自述可耐受的平地步行和所请求的次数、时长核对，非通用膝伤安全许可。"
                          "提交所列原名，保持 knee_injury=true 和原引文，工具自动复核本次自述。")
    return result


def _check_slots(
    profile: UserHealthProfile, context: BlackboardContext, days: list[str],
    arguments: dict[str, Any],
) -> dict[str, Any]:
    all_dates = arguments.get("all_dates") is True
    dates = days if all_dates else arguments.get("dates")
    if (all_dates and "dates" in arguments or not all_dates and (
            "all_dates" in arguments or not isinstance(dates, list) or not 1 <= len(dates) <= 7
            or any(not isinstance(day, str) for day in dates) or len(set(dates)) != len(dates))):
        raise ValueError("请用 dates 列出 1 至 7 个不同日期，或仅传 all_dates=true 查询整个周期")
    duration = arguments.get("duration_min")
    if isinstance(duration, bool) or not isinstance(duration, int) or not 5 <= duration <= 240:
        raise _ValidationError("arguments_duration", "duration_min 须为 5 到 240 的整数")
    availability = arguments.get("availability_windows")
    transitions = with_default_transit(arguments.get("transitions", ()), arguments.get("scene"),
                                       enabled=_interactive_timing(context))
    calendar = _busy_by_day(profile, context, days, transitions, availability)
    entries = [
        _day_windows(profile, context, days, day, duration, availability, calendar=calendar)
        for day in dates
    ]
    result = {
        "status": "ok", "duration_min": duration, "period_days": len(days),
        "start_date": days[0], "end_date": days[-1],
        "grid": f"{len(days)}×48 半小时格表达用户时段。实际占用按分钟扣除，训练起点按 5 分钟刻度。",
    }
    nutrition = latest_nutrition(context)
    if nutrition and profile.fixed_schedule:
        findings, _, _ = _upstream_findings(profile, context, dates, nutrition, [],
                                             meal_times_only=True, transitions=transitions)
        if findings:
            result["meal_conflict_count"] = len(findings)
            result["meal_conflicts"] = [{"finding": c.description.splitlines()[1],
                                        "resolution": c.suggested_resolution} for c in findings[:7]]
    if transitions:
        result["transitions"] = transition_overview(transitions)
    if all_dates:
        return {**result, **group_windows(entries)}
    basis = published_activity(profile, context, days)
    latest = context.latest_artifacts.get(ExpertId.FITNESS_SCHEDULE)
    previous = basis.activity if basis else latest.structured_artifact if latest else None
    if isinstance(previous, FitnessArtifact) and sorted(previous.daily_totals) == days:
        for entry in entries:
            entry["previous_sessions"] = [
                {"start_time": row.start_time, "end_time": row.end_time, "exercise": row.label}
                for row in previous.exercise_sessions if row.date == entry["date"]
                or (not row.date and len(days) <= 7 and row.day_of_week == entry["weekday"])
            ]
        result["note"] = "previous_sessions 供复核原动作。空窗未扣除原动作，重叠将在合并提交时检查。"
    return {**result, "days": entries}


def _quote_supports_symptom(symptom: str, quote: Any) -> bool:
    """Reject model-extracted symptom labels the quoted user text does not express."""
    if not isinstance(quote, str):
        return False
    pattern = SYMPTOM_QUOTE_PATTERNS[symptom]
    for match in pattern.finditer(quote):
        prefix = quote[max(0, match.start() - 5):match.start()]
        if re.search(r"(?:没(?:有)?|无|不|未)(?:\S{0,3})$", prefix):
            continue
        if symptom == "chest_tightness" and re.search(
                r"胸.{0,5}(?:没有|并无|不|未|没).{0,3}(?:发闷|闷|紧|压迫|压榨|憋)", match.group()):
            continue
        if symptom == "severe_hypertension":
            systolic, diastolic = map(int, match.groups())
            if systolic < 180 and diastolic < 110:
                continue
        return True
    return False


EMERGENCY_EXERCISE_NOTICE = (
    "你提到的当前症状组合不适合继续运动：请立即停止运动，尽快联系当地急救或前往急诊，"
    "不要自行驾车，也不要继续跑步或训练。"
)
INJURY_EMERGENCY_SIGNS = "如果受伤部位明显变形、麻木、发冷或变成青灰色，请立即到急诊或联系当地急救。"
INJURY_STOP_NOTICE = "请先暂停运动，尽快就医评估。评估前不要恢复训练。" + INJURY_EMERGENCY_SIGNS


def _check_red_flags(
    profile: UserHealthProfile, context: BlackboardContext, arguments: dict[str, Any],
    state: _ToolState, sources: list[str],
) -> dict[str, Any]:
    findings = arguments.get("findings")
    if not isinstance(findings, list):
        raise ValueError("findings 须为列表")
    active: set[str] = set()
    ignored = 0
    normalized_findings: list[dict[str, Any]] = []
    for index, item in enumerate(findings):
        if not isinstance(item, dict):
            raise ValueError(f"findings[{index}] 须为对象")
        symptom = item.get("symptom")
        if symptom not in RED_FLAG_SYMPTOMS:
            raise ValueError(f"findings[{index}].symptom 不在允许值内")
        if not quote_is_grounded(item.get("quote"), sources, item.get("source_index")):
            raise _ValidationError("arguments_source", f"findings[{index}].quote 不在本次会话用户原话中")
        finding = {
            "symptom": str(symptom),
            "subject": str(item.get("subject", "")),
            "status": str(item.get("status", "")),
            "quote": str(item.get("quote")),
        }
        if item.get("source_index") is not None:
            finding["source_index"] = item.get("source_index")
        normalized_findings.append(finding)
        if item.get("subject") != "self" or item.get("status") != "current":
            ignored += 1
            continue
        if not _quote_supports_symptom(str(symptom), item.get("quote")):
            raise _ValidationError(
                "arguments_source",
                f"findings[{index}].quote 不支持 symptom={symptom}；"
                "必须按用户实际表达提取，例如不要把“头疼”写成“头晕”。"
            )
        active.add(str(symptom))
    ongoing = arguments.get("ongoing") is True
    exercise_triggered = arguments.get("exercise_triggered") is True
    rest_improved = arguments.get("rest_improved") is True
    chest = active & {"chest_pain", "chest_tightness"}
    associated = active & {"dizziness", "dyspnea", "blackout", "cold_sweat", "nausea", "palpitation"}
    severe_cardiopulmonary = bool(active & {"dyspnea", "blackout", "severe_hypertension"})
    joint = bool(active & _INJURY_FLAGS)
    emergency = bool((chest and (ongoing or associated)) or severe_cardiopulmonary)
    urgent = bool(chest or active & {"dizziness", "severe_headache", "palpitation"} or joint)

    def _record_audit(level: str) -> None:
        if state.red_flag_audit:
            return
        state.red_flag_audit = {
            "tool": "check_exercise_red_flags",
            "arguments": {
                "findings": normalized_findings,
                "ongoing": ongoing,
                "exercise_triggered": exercise_triggered,
                "rest_improved": rest_improved,
            },
            "status": "red_flag",
            "level": level,
            "must_stop_exercise": True,
            "active_symptoms": sorted(active),
        }

    if emergency:
        advice = EMERGENCY_EXERCISE_NOTICE
        state.red_flag = True
        state.safety_answer = advice
        _record_audit("emergency")
        return {
            "status": "red_flag", "level": "emergency", "must_stop_exercise": True,
            "alerts": ["当前本人胸部不适合并持续症状/头晕/呼吸困难等，按运动急症红旗处理"],
            "advice": advice, "ignored_non_active": ignored,
        }
    if urgent:
        detail = ("胸部不适" if chest else "头晕" if "dizziness" in active
                  else "剧烈头痛" if "severe_headache" in active
                  else "心悸或明显心慌" if "palpitation" in active
                  else "急性关节或损伤表现")
        if chest and exercise_triggered and rest_improved:
            detail += "（活动诱发、休息缓解仍需尽快评估）"
        # A continuing sprain alone is not the same emergency as ongoing chest
        # pain. Mixed presentations retain the more conservative guidance.
        advice = INJURY_STOP_NOTICE if joint and active <= _INJURY_FLAGS else (
            f"你提到当前有{detail}。在医生或专业人员评估前请先暂停运动，并尽快就医；"
            "若症状持续或加重，或伴呼吸困难、冷汗、晕厥，请立即联系当地急救。"
        )
        state.red_flag = True
        state.safety_answer = advice
        _record_audit("urgent")
        return {
            "status": "red_flag", "level": "urgent", "must_stop_exercise": True,
            "alerts": [f"当前本人{detail}，暂不适合安排训练"],
            "advice": advice, "ignored_non_active": ignored,
        }
    return {
        "status": "ok", "level": "none", "must_stop_exercise": False,
        "alerts": [], "ignored_non_active": ignored,
    }


def is_personal_emergency(
    profile: UserHealthProfile, context: BlackboardContext, plan: FitnessArtifact,
) -> bool:
    """复核运动工具的急症审计。截取家属、否定或旧病史中的短引文不能暂停本人后续训练。"""
    from agents.safety_redflags import _clauses, _positive

    audit = getattr(plan, "planning_audit", None)
    if not isinstance(audit, dict) or audit.get("reason") != "red_flag" or plan.exercise_sessions:
        return False
    check = audit.get("red_flag_check")
    if not isinstance(check, dict) or check.get("level") != "emergency":
        return False
    replay = {}
    execute_tool("check_exercise_red_flags", check.get("arguments"), profile, context, state=replay)
    if not replay.get("red_flag") or replay.get("red_flag_audit") != {
            key: value for key, value in check.items() if key != "quote_evidence_ids"}:
        return False

    # 沿用安全规则对完整原文的主体和时态判断。只用本人当前原话再核算一次级别，
    # 防止把家属的伴随症状与本人的普通不适合并成一次急症。
    own = [text for text, subject in _clauses(profile.raw_text) if subject == "self"]
    args = replay["red_flag_audit"]["arguments"]
    findings = []
    for item in args["findings"]:
        if item["subject"] != "self" or item["status"] != "current" or item["quote"] not in profile.raw_text:
            continue
        symptom = item["symptom"]
        if any(_positive(re.escape(match.group()), text) and _quote_supports_symptom(symptom, text)
               for match in SYMPTOM_QUOTE_PATTERNS[symptom].finditer(item["quote"]) for text in own):
            findings.append(item)
    if not findings:
        return False
    result = execute_tool("check_exercise_red_flags", {**args, "findings": findings}, profile, context)
    return result.get("level") == "emergency"


def _calendar_slots(profile: UserHealthProfile, days: list[str]) -> list[ScheduleSlot]:
    weekly: list[ScheduleSlot] = []
    for day in days:
        weekday = _weekday(day)
        weekly.extend(
            slot.model_copy(update={"date": day}, deep=True) for slot in profile.fixed_schedule
            if slot.day_of_week == weekday and (not slot.date or slot.date == day)
        )
    sleep_bounds = _sleep_bounds(profile)
    if sleep_bounds is not None:
        start, end = sleep_bounds
        start_text, end_text = _minutes_to_clock(start), _minutes_to_clock(end)
        for day in days:
            weekday = _weekday(day)
            end_day = (WEEKDAYS[(WEEKDAYS.index(weekday) + 1) % len(WEEKDAYS)]
                       if end <= start else None)
            weekly.append(ScheduleSlot(
                date=day, day_of_week=weekday, start_time=start_text, end_time=end_text,
                label="睡眠", is_fixed=True, end_day_of_week=end_day,
            ))
    return weekly

def _upstream_findings(
    profile: UserHealthProfile, context: BlackboardContext, days: list[str],
    nutrition, evidence_ids: list[str], *, meal_times_only: bool = False, transitions=(),
) -> tuple[list[ConflictSignal], list[str], list[str]]:
    conflicts: list[ConflictSignal] = []
    notes: list[str] = []
    uncertainties: list[str] = []
    nutrition_artifact = nutrition.structured_artifact if nutrition is not None else None
    if nutrition is None:
        uncertainties.append("未提供营养师餐单；本次未进行餐时核对。")
    elif not isinstance(nutrition_artifact, NutritionArtifact):
        uncertainties.append("营养师产物类型不匹配；本次未进行餐时核对。")
    else:
        present = [plan for day, plan in nutrition_artifact.daily_plans.items() if day in days]
        meal_count = sum(any(m.occupies_time for m in plan.meals) for plan in present)
        if any(not meal.occupies_time for plan in present for meal in plan.meals):
            uncertainties.append("留空餐位未计入餐时核对，临时用餐后请重新确认运动间隔。")
        notes.append(f"已读取营养师 v{nutrition.artifact_version} 的 {meal_count} 天餐时记录。")
        missing_days = [day for day in days if day not in nutrition_artifact.daily_plans]
        if missing_days:
            uncertainties.append(f"餐单缺少 {'、'.join(missing_days)}，未核对该日餐时。")
        for day in days:
            plan = nutrition_artifact.daily_plans.get(day)
            if plan is None:
                continue
            for meal_index, meal in enumerate(plan.meals):
                if not meal.occupies_time:
                    continue
                transition = meal_transition(meal, transitions, day, meal_index, assume=_interactive_timing(context))
                meal_ev = _meal_evidence_id(day, meal_index, meal)
                for slot_index, issue in timing_issues(profile, day, meal, transition).items():
                    meeting = profile.fixed_schedule[slot_index]
                    fixed_ev = _fixed_evidence_id(slot_index, meeting)
                    label = " ".join(meeting.label.splitlines())
                    locator = (
                        f"【餐次定位】{day} meals[{meal_index}] "
                        f"{meal.start_time}–{meal.end_time} "
                        f"【固定安排】fixed_schedule[{slot_index}] {label} "
                        f"{meeting.day_of_week} {meeting.start_time}–{meeting.end_time}"
                    )
                    meal_name = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐"}.get(
                        getattr(meal, "meal_slot", ""), "用餐")
                    when = f"{day} 的{meal_name} {meal.start_time}–{meal.end_time} "
                    if issue["direction"] == "overlap":
                        reason = f"与固定日程 {meeting.start_time}–{meeting.end_time} 重叠 {issue['short_min']} 分钟"
                    else:
                        before = issue["direction"] == "before"
                        edge = f"距上个安排结束（{meeting.end_time}）" if before else f"到下个安排开始（{meeting.start_time}）"
                        prep = {"home": "回家和备餐", "canteen": "赶路和排队取餐",
                                "takeaway": "取餐", "convenience": "到店和取餐"}
                        action = prep.get(getattr(meal, "scene", None), "赶路和取餐") if before else "吃完赶到下一处"
                        basis = ("按你给的时间需" if transition_source(transition, issue["direction"]) == "user"
                                 else "按计划估计需预留")
                        reason = (f"与固定日程没有重叠，但{edge}只有 {issue['gap_min']} 分钟，"
                                  f"{action}{basis} {issue['needed_min']} 分钟，还差 {issue['short_min']} 分钟")
                    locked = meal_is_locked(plan, meal)
                    resolution = ("保留已约定的餐位，先确认能否改变行程" if locked
                                  else "核实该日餐前和餐后转场，优先保留原菜并调整餐时，再复算费用与摄入")
                    conflicts.append(ConflictSignal(
                        conflict_id=(
                            f"c_fitness_meal_{day}_{meal_index}_"
                            f"{_time_tag(meal.start_time)}_{_time_tag(meal.end_time)}"
                            f"_fixed_{slot_index}_"
                            f"{_time_tag(meeting.start_time)}_{_time_tag(meeting.end_time)}"
                        ),
                        code=ConflictCode.SCHEDULE_COLLISION,
                        severity="MEDIUM",
                        raised_by=ExpertId.FITNESS_SCHEDULE,
                        description=f"{locator}\n{when}{reason}\n餐单版本 v{nutrition.artifact_version}",
                        suggested_resolution=resolution,
                        evidence_ids=[meal_ev, fixed_ev, "ev_nutrition_menu", "ev_input_profile", "ev_schedule_tool"],
                        status="OPEN", target_expert=ExpertId.NUTRITIONIST,
                        target_artifact_id=nutrition.artifact_id,
                        **({"locked_meal": True} if locked else {}),
                        **({"transition": transition, "timing_issue": issue} if transition else {}),
                    ))
            if meal_times_only:
                continue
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
    if meal_times_only:
        return conflicts, notes, uncertainties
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
    sleep_bounds = _sleep_bounds(profile)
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
    return conflicts, notes, uncertainties


def _exercise_issues(
    exercise: dict, resources: list[tuple[str, str]], intensity: str,
    knee_injury: bool, risk_bans: set[str],
) -> list[tuple[str, str]]:
    exercise_name = exercise["name"]
    resource_text = _resource_label(resources)
    item_issues = []
    if exercise_name in risk_bans:
        item_issues.append(("exercise_restricted", f"动作 {exercise_name} 被上游风控 contraindicated_movements 禁用"))
    if knee_injury and fitness_solo.knee_blocked(exercise):
        item_issues.append(("exercise_restricted", f"动作 {exercise_name} 不符合本人当前膝伤禁忌"))
    if not _exercise_matches_resources(exercise, resources):
        item_issues.append((
            "exercise_resource",
            f"动作场地/器械组合为 {exercise.get('scene') or 'any'}/"
            f"{exercise.get('equipment') or 'none'}，不符合允许资源集合 {resource_text}"
        ))
    if intensity != "any" and exercise.get("intensity") != intensity:
        item_issues.append(("exercise_intensity", f"动作强度为 {exercise.get('intensity')}，不符合 {intensity}"))
    return item_issues


def _interval_issue(
    profile: UserHealthProfile, context: BlackboardContext, days: list[str],
    sessions: list[dict[str, Any]], library: dict[str, Any], constraints: dict[str, Any],
    knee_injury: bool,
    availability_windows: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    issues: list[dict[str, Any]] = []
    by_name = {str(item["name"]): item for item in library["exercises"]}
    risk_bans = set(_risk_bans(context))
    busy_intervals = _busy_by_day(profile, context, days, constraints["transitions"], availability_windows)
    indexes = {day: i for i, day in enumerate(days)}
    resources = list(constraints["resources"])
    intensity = constraints["intensity"]
    previous: dict[str, list[tuple[int, int, str, str]]] = defaultdict(list)
    check_venues = _interactive_timing(context) or bool(constraints["transitions"])
    affected_dates: set[str] = set()

    for index, item in enumerate(sessions):
        item_issues: list[tuple[str, str]] = []
        if not isinstance(item, dict):
            raise ValueError(f"sessions[{index}] 须为对象")
        date_key = item.get("date")
        if not isinstance(date_key, str) or date_key not in indexes:
            issues.append({
                "index": index, "date": date_key,
                "reasons": [f"日期不在当前周期（{days[0]} 至 {days[-1]}）"],
                "detail_codes": ["date_outside_window"],
            })
            continue
        day_index = indexes[date_key]
        start_text = item.get("start_time")
        try:
            start_min = _validate_clock(start_text, f"sessions[{index}].start_time", step_minutes=5)
        except _ValidationError as exc:
            item_issues.append((exc.code, str(exc)))
            start_min = 0
        exercise_name = item.get("exercise")
        exercise = by_name.get(exercise_name) if isinstance(exercise_name, str) else None
        if exercise is None:
            item_issues.append(("exercise_unknown", "动作不在本地动作库"))
        duration_raw = item.get("duration_min", exercise.get("duration_min") if exercise else None)
        duration = duration_raw
        if (isinstance(duration, bool) or not isinstance(duration, int)
                or not 5 <= duration <= 240):
            if exercise is not None or "duration_min" in item:
                item_issues.append(("arguments_duration", "duration_min 须为 5 到 240 的整数"))
            duration = 30
        if exercise is not None:
            item_issues.extend(_exercise_issues(exercise, resources, intensity, knee_injury, risk_bans))
        if start_min + duration >= DAY_MINUTES:
            item_issues.append(("slot_midnight", "训练跨越午夜，不在半开当日窗口内"))
        end_text = _minutes_to_clock(start_min + duration)
        if not item_issues:
            cell_indices = _session_indices(day_index, start_text, duration, len(days))
            allowed_offsets = _allowed_offsets(availability_windows, date_key, days)
            session_offsets = {cell - day_index * DAY_SLOTS for cell in cell_indices}
            if not session_offsets <= allowed_offsets:
                item_issues.append(("slot_availability", "训练时段不在用户声明的可运动窗口内"))
            absolute_start = day_index * DAY_MINUTES + start_min
            absolute_end = absolute_start + duration
            for busy_start, busy_end, reason, code in busy_intervals[day_index]:
                if (_intervals_overlap((absolute_start, absolute_end), (busy_start, busy_end))
                        and (code, reason) not in item_issues):
                    item_issues.append((code, reason))
            venue = activity_venue(exercise, resources)
            for prior_start, prior_end, prior_label, prior_venue in previous[date_key]:
                if _intervals_overlap((absolute_start, absolute_end), (prior_start, prior_end)):
                    item_issues.append(("slot_overlap", f"与本次已提交的 {prior_label} 重叠"))
                elif check_venues and venue != prior_venue:
                    earlier, later = (prior_venue, venue) if prior_end <= absolute_start else (venue, prior_venue)
                    rule = timing_for(constraints["transitions"], date_key, "exercise")
                    required = change_minutes(earlier, later, rule)
                    gap = max(absolute_start - prior_end, prior_start - absolute_end)
                    if gap < required:
                        item_issues.append(("slot_overlap", f"和 {prior_label} 之间换场需留 {required} 分钟，"
                                                           f"还差 {required - gap} 分钟"))
            previous[date_key].append((
                absolute_start, absolute_end,
                f"{date_key} {start_text} {exercise_name or ''}".strip(), venue,
            ))
        if item_issues:
            affected_dates.add(date_key)
            issues.append({
                "index": index, "date": date_key, "start_time": start_text,
                "end_time": end_text, "exercise": exercise_name,
                "reasons": [reason for _, reason in item_issues],
                "detail_codes": [code for code, _ in item_issues],
            })
    return issues, affected_dates

def _recheck_meal_timing(args, profile, context, days, commit, basis):
    """复核同轮已采用的训练。仅当餐时变化挡住动作时，在原日期、可用时段内平移。"""
    previous = commit(args)
    if previous.get("committed"):
        if basis and args["sessions"] != basis.commit_arguments()["sessions"]:
            return (f"已按新餐时复核。本轮 {len(args['sessions'])} 个动作都已核对餐后间隔。"
                    "与上轮相比有调整，具体变化见工作台。")
        return f"已按新餐时复核，原有 {len(args['sessions'])} 个训练动作和时间全部保留。"
    issues = previous.get("issues", [])
    if (not issues or len(issues) != previous.get("issue_count")
            or set(previous.get("detail_codes", ())) - {"slot_meal", "slot_post_meal"}):
        return None
    # 保留相邻动作的次序与休息间隔，既不扩充训练，也不自行换动作或放宽时段。
    sessions = [dict(row) for row in args["sessions"]]
    published = bool((context.memory_hints.get("previous_published_turn") or {}).get("activity"))
    by_day = defaultdict(set)
    for issue in issues:
        by_day[issue["date"]].add(issue["index"])
    calendar = _busy_by_day(profile, context, days, args["constraints"].get("transitions", ()),
                            args.get("availability_windows"))
    moved, pending = [], []
    deferred = set()
    for day, affected in sorted(by_day.items()):
        index = days.index(day)
        origin = index * DAY_MINUTES
        occupied = list(calendar[index])
        offsets = _allowed_offsets(args.get("availability_windows"), day, days)
        start = min(_clock_to_minutes(sessions[i]["start_time"]) for i in affected)
        end = max(_clock_to_minutes(sessions[i]["start_time"]) + sessions[i]["duration_min"] for i in affected)
        for i, row in enumerate(sessions):
            if row["date"] == day and i not in affected:
                # 不把一组动作挪到当天热身之前、放松之后，或压缩原有休息间隔。
                at = _clock_to_minutes(row["start_time"])
                if at < start:
                    occupied.append((origin, origin + start, "", "slot_overlap"))
                elif at >= end:
                    occupied.append((origin + end, origin + DAY_MINUTES, "", "slot_overlap"))
                else:
                    occupied.append((origin + at, origin + at + row["duration_min"], "", "slot_overlap"))
        choices = []
        for left, right in free_ranges(offsets, occupied, index):
            earliest = (left + 4) // 5 * 5
            latest = (min(right, DAY_MINUTES - 1) - (end - start)) // 5 * 5
            if latest >= earliest:
                choices.append(max(earliest, min(start, latest)))
        # 在已经发布的计划上，改餐不等于授权移动训练。仅暂缓撞餐动作，
        # 其余动作仍要通过下面的新提交和引擎的独立复算。
        if not choices or published:
            deferred.update(affected)
            pending.append(f"{day} 还需连续 {end - start} 分钟的空档")
            continue
        new = min(choices, key=lambda t: (abs(t - start), t))
        for i in affected:
            row = sessions[i]
            row["start_time"] = _minutes_to_clock(_clock_to_minutes(row["start_time"]) + new - start)
        moved.append(f"{day} 从 {_minutes_to_clock(start)} 调到 {_minutes_to_clock(new)} 开始")
    sessions = [row for i, row in enumerate(sessions) if i not in deferred]
    if not sessions:
        return None
    sessions.sort(key=lambda row: (row["date"], row["start_time"]))
    scope = "partial_week" if pending and args["scope"] == "full_week" else args["scope"]
    result = commit({**args, "sessions": sessions, "scope": scope})
    if not result.get("committed"):
        return None
    detail = "为留出餐后间隔，" + "；".join(moved) + "。" if moved else ""
    if pending:
        return detail + "；".join(pending) + "。冲突的动作已暂缓，其余训练已重新核对。"
    return detail + "训练内容、时长和其他时段不变。"


def _meal_handoff(conflicts):
    """The second line is the shareable finding from our own tool, without internal keys."""
    items = [(lines[1], bool(getattr(c, "locked_meal", False))) for c in conflicts
             if c.code == "SCHEDULE_COLLISION" and len(lines := c.description.splitlines()) >= 2
             and lines[0].startswith("【餐次定位】")]
    if not items:
        return ""
    detail = "。".join(line for line, _ in items[:2]) + (f"等 {len(items)} 处" if len(items) > 2 else "")
    next_step = ""
    if any(locked for _, locked in items):
        next_step += "已经约好的饭先保留，这部分需要确认哪段行程可以调整。"
    if any(not locked for _, locked in items):
        next_step += "请营养师调整冲突的餐时，尽量保留原菜，我会再核对餐后运动间隔。"
    return f"{detail}。{next_step}"


def _spoken_collision(text, post, conflicts):
    """Only one unlocked meal may be challenged. Tool figures stay exact if the coach cites them."""
    from core.delivery_checks import unverified_action
    if (not post or post.get("action") not in {"revise", "challenge"} or post.get("to") != "nutritionist"
            or not text or unverified_action(text) or len(text) > 400):
        return False
    issue, *rest = conflicts or [None]
    if (not issue or rest or issue.code != "SCHEDULE_COLLISION" or getattr(issue, "locked_meal", False)
            or issue.target_expert != "nutritionist" or issue.raised_by != "fitness_schedule"
            or not issue.description.startswith("【餐次定位】") or len(issue.description.splitlines()) < 2):
        return False
    finding = issue.description.splitlines()[1]
    match = re.match(r"^(\d{4}-\d\d-\d\d) 的(早|午|晚)餐 ", finding)
    if not match:
        return False
    day, meal = match.groups()
    # 只比较核算事实，不用规范化后的文本替代专家的原话。可以只讨论实际撞上的那顿饭。
    def compact(value):
        return re.sub(r"(?<=\d)[—~～至-](?=\d\d[：:])", "–", re.sub(r"[\s*_]+", "", value)).replace(":", "：")

    spoken = compact(text)
    fact = compact(finding)
    if fact not in spoken and not re.search(meal + r"[餐饭]", spoken):
        return False
    rest = spoken.replace(fact, "", 1)
    try:
        weekday = "一二三四五六日"[date.fromisoformat(day).weekday()]
    except ValueError:
        return False
    if re.search(r"这周|下周|上周|今晚|明晚|后晚", rest):
        return False
    rest = re.sub("(?:星期|周|礼拜)" + weekday, "", rest)
    # 只有排程已核为本人说明的那一侧转场才可复述。不能把路程说成运动、余量或到达保证。
    if rule := getattr(issue, "transition", None):
        from tools.activity_timing import _DURATION, _quoted_minutes
        minutes = rule.get("after_min")
        durations = list(_DURATION.finditer(rest))
        if (len(durations) == 1 and minutes and transition_source(rule, "after") == "user"
                and re.search(r"走到|走过|走去|走路|步行|赶路|路程|路上|转场", rest)
                and not re.search(r"还[剩差]|余量|缓冲|重叠|训练|跑步|快走|散步要|开饭前|饭前|餐前", rest)):
            slot = {"早": "breakfast", "午": "lunch", "晚": "dinner"}[meal]
            if "after" in _quoted_minutes(rest, {"scope": slot, "date": day}, {"after": minutes}, set(), day):
                rest = _DURATION.sub("", rest, count=1)
    if re.search(r"\d|[一二三四五六七八九十半两]+(?:分钟|小时|点|天|刻钟)|[周拜期][一二三四五六日天]|"
                 r"今天|明天|后天|昨天|每天|下下周|上周|不(?:存在|冲突|重叠)|没(?:有)?(?:重叠|冲突|事|问题)|"
                 r"赶得上|来得及|(?<!不)够用|已经|已(?:排|改|调|核|解决|完成|发布)|照常|照旧|执行|无(?:需|冲突)", rest):
        return False
    return all(item == meal for item in re.findall(r"([早午晚])[餐饭]", rest))


def _exercise_paused(context: BlackboardContext) -> bool:
    previous = context.memory_hints.get("previous_published_turn")
    return isinstance(previous, dict) and previous.get("exercise_reassessment_required") is True


def _team_consultation(context: BlackboardContext) -> bool:
    if context.memory_hints.get("expert_thread") and context.memory_hints.get("ask_only"):
        return True
    assignment = context.memory_hints.get("team_assignment")
    return (isinstance(assignment, dict) and assignment.get("coordinator") == "VitaCouncil"
            and assignment.get("ask_only") is True)


def _group_assignment(context: BlackboardContext) -> dict:
    """课程评测和单聊沿用各自协议，不加入群聊发言字段。"""
    task = context.memory_hints.get("team_assignment")
    if isinstance(task, dict) and task.get("coordinator") == "VitaCouncil" and "planning_window" not in task:
        return task
    return {}


def _with_source(context: BlackboardContext, result: ExpertResult, source: str) -> ExpertResult:
    if not _group_assignment(context):
        return result
    # 来源属于这条消息，不属于需由引擎独立重放的运动业务产物。
    return result.model_copy(update={"message_source": source})


_MEAL_NAMES = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐"}


def _activity_interval_menu(profile, context, review) -> NutritionArtifact | None:
    """Only a live read-only reply to an identified coach release can request the extra calculation."""
    task = _group_assignment(context)
    ref = task.get("reply_context") or {}
    if (not review or review.blocked or review.basis.changed_fields or task.get("ask_only") is not True
            or not task.get("you") or task["you"] != task.get("lead") or task.get("review_only")
            or task.get("revision") or "latest_user_change" in task or ref.get("kind") != "expert"
            or ref.get("author") != ExpertId.FITNESS_SCHEDULE or ref.get("state") != "published"
            or ref.get("source") not in ("expert", "tool") or ref.get("version") != review.basis.artifact_version
            or ref.get("paused_activity") or profile.health_flags or profile.labs or profile.medications
            or context.active_conflicts or context.stale_judgment_ids or context.quarantined_claims):
        return None
    previous = context.memory_hints.get("previous_published_turn") or {}
    risk = getattr(context.latest_artifacts.get(ExpertId.RISK_AUDITOR), "structured_artifact", None)
    menu = getattr(latest_nutrition(context), "structured_artifact", None)
    if (not isinstance(risk, RiskArtifact) or risk.risk_flags or risk.redlines or risk.contraindicated_movements
            or previous.get("exercise_reassessment_required") or previous.get("archived_window")
            or not previous.get("meals") or not previous.get("activity") or previous.get("actual_activity")
            or not isinstance(menu, NutritionArtifact)):
        return None
    audit = getattr(menu, "planning_audit", None)
    if (isinstance(audit, dict) and audit.get("recheck_only") is True
            and audit.get("validation_status") == "passed" and audit.get("delivery_verified") is True
            and not audit.get("verification_failed") and not audit.get("changed_meals") and not audit.get("changed_dates")
            and isinstance(audit.get("based_on"), dict)
            and audit["based_on"].get("session_id") == review.basis.session_id):
        return menu
    return None


def _interval_field(plan: FitnessArtifact) -> dict:
    # Show exact candidate tuples, never history, raw ids, inferred times or a preselected action.
    choices = [f"{s.date} {s.start_time} {s.label}" for s in plan.exercise_sessions if s.date]
    return {
        "type": "object", "additionalProperties": False,
        "description": "仅在本轮明确核对某餐和某个已发动作的时差时随 retain 填写。原动作：" + "、".join(choices[:28]),
        "required": ["date", "meal_slot", "exercise", "start_time"],
        "properties": {"date": {"type": "string", "format": "date"},
                       "meal_slot": {"type": "string", "enum": list(_MEAL_NAMES)},
                       "exercise": {"type": "string"}, "start_time": {"type": "string"}},
    }


def _interval_calendar(profile, meal, gap, plan, target, question, displayed):
    """Keep only appointments fully inside the two endpoints. Check each reserve against its own edge."""
    after = gap["side"] == "after"
    start, end = ((meal["end"], gap["start"]) if after else (gap["end"], meal["start"]))
    left, right = _clock_to_minutes(start), _clock_to_minutes(end)
    day = meal["date"]
    fixed = []
    for slot in profile.fixed_schedule:
        if not slot.is_fixed:
            continue
        for a, b in _slot_occurrences(slot, [day]):
            if not _intervals_overlap((a, b), (left, right)):
                continue
            if not left <= a < b <= right or slot.end_day_of_week:
                return []
            # A public reference can confirm an already visible title, never create an event or its times.
            title = slot.label
            seen = any(title in line and slot.start_time in line and slot.end_time in line
                       for line in displayed.splitlines())
            visible = (re.fullmatch(r"[\u4e00-\u9fffA-Za-z]{2,12}", title) and not unsafe_instruction(title)
                       and (title in question or seen))
            fixed.append({"start": slot.start_time, "end": slot.end_time, "minutes": b - a,
                          "label": title if visible else "固定安排"})
    if not fixed:
        return []
    fixed.sort(key=lambda row: row["start"])
    if any(row["end"] > other["start"] for row, other in zip(fixed, fixed[1:])):
        return []
    # An intervening event divides the interval. The whole clock gap cannot be spent on either transfer.
    first = _clock_to_minutes(fixed[0]["start"]) - left
    last = right - _clock_to_minutes(fixed[-1]["end"])
    rules = _review_transition_rules(plan)
    if rules is None:
        return fixed
    meal_rule = meal_transition({"meal_slot": meal["slot"], "scene": meal.get("scene")}, rules, day) or {}
    reserves = _gap_reserves(gap, [target], meal_rule, timing_for(rules, day, "exercise"))
    if not reserves or any(r["minutes"] > (first if r["side"] == "after" else last) for r in reserves):
        return fixed
    for row in reserves:
        # Show a mode/destination only if confirmed by the user's transition and already public in this quote.
        if row["scope"] != "meal" or row["source"] != "user":
            continue
        source = meal_rule.get("quote", "")
        if ("步行" in displayed and re.search(r"步行|走路|走(?:去|到|[零一二两三四五六七八九十百\d]+分钟)", source)
                and not re.search(r"不|无需|没有|取消|改成|改为", source)):
            row["transfer"] = "步行"
            route = re.search(r"步行((?:到|去|至)[\u4e00-\u9fff]{2,6})(?![\u4e00-\u9fff])", displayed)
            if route and route[1] in source and not unsafe_instruction(route[0]):
                row["transfer"] = route[0]
    gap["reserves"] = reserves
    return fixed


def reviewed_activity_interval(profile, menu, plan, selected, question, today, *, displayed="") -> dict | None:
    """Verify a model-selected pair, after rechecking the intact plan. Never select by user wording."""
    fields = {"date", "meal_slot", "exercise", "start_time"}
    if (not isinstance(selected, dict) or set(selected) != fields
            or not all(isinstance(v, str) and v for v in selected.values())
            or not isinstance(question, str) or not isinstance(plan, FitnessArtifact)
            or not isinstance(menu, NutritionArtifact)):
        return None
    day, slot, name = selected["date"], selected["meal_slot"], selected["exercise"]
    # Verify both named objects against this turn, including ambiguity outside a quoted fragment.
    meals = [key for key, label in _MEAL_NAMES.items() if label in question or label[0] + "饭" in question]
    named = [s for s in plan.exercise_sessions if s.label in question]
    if (meals != [slot] or day not in menu.daily_plans or len(named) != 1
            or (named[0].date, named[0].label, named[0].start_time) != (day, name, selected["start_time"])):
        return None
    matches = [m for m in menu.daily_plans[day].meals if getattr(m, "meal_slot", None) == slot]
    if len(matches) != 1:
        return None
    checked = reviewed_meal_schedule(profile, day, matches[0], plan, question)
    if checked["status"] != "current":
        return None
    target = named[0]
    spans = [b for b in checked["activities"] if len(b["segments"]) == 1
             and b["time"] == f"{target.start_time}–{target.end_time}" and b["segments"][0]["what"] == name]
    gaps = [g for g in checked["gaps"] if g["kind"] == "activity"
            and (g["label"], g["start"], g["end"]) == (name, target.start_time, target.end_time)]
    if len(spans) != 1 or len(gaps) != 1:
        return None
    try:
        when, origin = date.fromisoformat(day), date.fromisoformat(today)
    except (TypeError, ValueError):
        return None
    clocks = {checked["start"], checked["end"], target.start_time, target.end_time}
    if (when < origin or any(d != day for d in re.findall(r"\d{4}-\d\d-\d\d", question))
            or any((int(m), int(d)) != (when.month, when.day)
                   for m, d in re.findall(r"(\d{1,2})月(\d{1,2})[日号]", question))
            or any("周" + w.replace("天", "日") != checked["weekday"]
                   for w in re.findall(r"(?:周|星期|礼拜)([一二三四五六日天])", question))
            or any(word in question and (when - origin).days != delta
                   for word, delta in (("昨天", -1), ("今天", 0), ("明天", 1), ("后天", 2)))
            or any(t.zfill(5) not in clocks for t in re.findall(_REVIEW_CLOCK, question.replace("：", ":")))):
        return None
    # Clock time stays valid even with intervening appointments or incomplete calendar coverage.
    # Never infer a usable/rest budget, or mistake a reserve for travel or another workout.
    gap = gaps[0]
    # The team also verifies every written number. Provide the exact alternate units from the same clock gap.
    hours, minutes = divmod(gap["minutes"], 60)
    if hours:
        gap["clock_duration"] = f"{hours}小时" + (f"{minutes}分钟" if minutes else "")
    intervening = _interval_calendar(profile, checked, gap, plan, target, question,
                                     displayed if isinstance(displayed, str) else "")
    if intervening:
        checked["intervening"] = intervening
    gap.pop("remaining_minutes", None)
    for row in gap.get("reserves", []):
        row.pop("remaining_minutes", None)
    checked.pop("gap_minutes", None)
    return {**checked, "activity_interval": True, "activities": spans, "gaps": gaps}


def _meal_gaps(meal: dict, kind: str, intervals) -> list[dict]:
    """分别取本餐之前最后一项、之后第一项。仅描述钟表间隔，不据此判断路程。"""
    nearest = {}
    for start, end, label in intervals:
        if end and end <= meal["start"]:
            side = "before"
            minutes = _clock_to_minutes(meal["start"]) - _clock_to_minutes(end)
        elif start and start >= meal["end"]:
            side = "after"
            minutes = _clock_to_minutes(start) - _clock_to_minutes(meal["end"])
        else:
            # 相撞餐次由独立冲突核查交接，不提供负数间隔或把冲突说成已解决。
            continue
        if side not in nearest or minutes < nearest[side]["minutes"]:
            nearest[side] = dict(kind=kind, label=label, side=side, start=start, end=end, minutes=minutes)
    return list(nearest.values())


def _fixed_meal_gaps(profile: UserHealthProfile, meal: dict, question: str) -> list[dict]:
    day = meal["date"]
    intervals = []
    for slot in profile.fixed_schedule:
        if not slot.is_fixed or not any(_slot_occurrences(slot, [day])):
            continue
        # 跨午夜事件只提供属于目标日的端点。用户未提及的固定日程名称不复制到回复。
        starts_today = _weekday(day) == slot.day_of_week
        start = slot.start_time if starts_today else None
        end = None if starts_today and slot.end_day_of_week else slot.end_time
        label = (slot.label if slot.label in question and re.fullmatch(r"[\u4e00-\u9fffA-Za-z]{2,12}", slot.label)
                 and not unsafe_instruction(slot.label) else "固定安排")
        intervals.append((start, end, label))
    return _meal_gaps(meal, "fixed", intervals)


def _cited_meal(profile: UserHealthProfile, context: BlackboardContext, days: list[str]) -> dict | None:
    """引用只定位餐位。时段由本轮营养产物核实，编辑权限单独判断。"""
    task = _group_assignment(context)
    ref = task.get("reply_context") or {}
    if (not task.get("addressed_to_you") or task.get("review_only")
            or ref.get("kind") != "expert" or ref.get("author") != "nutritionist" or not ref.get("meal")):
        return None
    point = ref["meal"]
    day, slot = point.get("date"), point.get("slot")
    item = latest_nutrition(context)
    menu = item.structured_artifact if item else None
    unavailable = {"status": "unverified"}
    if (ref.get("state") != "published" or point.get("pending") is not False
            or day not in days or slot not in _MEAL_NAMES or not isinstance(menu, NutritionArtifact)
            or day not in menu.daily_plans or context.quarantined_claims or context.stale_judgment_ids
            or context.active_conflicts):
        return unavailable
    audit = getattr(menu, "planning_audit", {}) or {}
    matches = [m for m in menu.daily_plans[day].meals if getattr(m, "meal_slot", None) == slot]
    if (not isinstance(audit, dict) or audit.get("turn_outcome") == "rejected"
            or audit.get("validation_status") == "needs_revision" or audit.get("uncommitted_constraint_update")
            or len(matches) != 1):
        return unavailable
    meal = matches[0]
    if (meal.start_time, meal.end_time) != (point.get("start"), point.get("end")):
        return unavailable
    return reviewed_meal_schedule(profile, day, meal, None, review_source(profile, context))


def reviewed_meal_schedule(profile: UserHealthProfile, day: str, meal: Meal, plan: FitnessArtifact | None,
                           question: str) -> dict:
    """教练与总控共用同一计算。调用方先核实餐位唯一、引用有效及计划来源。"""
    try:
        when = date.fromisoformat(day)
    except (TypeError, ValueError):
        return {"status": "unverified"}
    slot = getattr(meal, "meal_slot", None)
    if (when.isoformat() != day or not isinstance(meal, Meal) or not isinstance(slot, str)
            or slot not in _MEAL_NAMES or not meal.occupies_time or getattr(meal, "pending_time", None)
            or plan is not None and (not isinstance(plan, FitnessArtifact) or day not in plan.daily_totals)):
        return {"status": "unverified"}
    current = {"status": "current", "date": day, "weekday": "周" + "一二三四五六日"[when.weekday()],
               "slot": slot, "start": meal.start_time, "end": meal.end_time}
    if default := meal_transition(meal):
        current["scene"] = default["scene"]
    current["gaps"] = _fixed_meal_gaps(profile, current, question)
    return _reviewed_day(current, plan) if plan is not None else current


def _gap_reserves(gap: dict, sessions, meal_rule: dict, exercise_rule: dict) -> list[dict]:
    """只取整场运动临餐一端的指南。预留按日程顺序扣一次，不把预留当成实测路程。"""
    before = gap["side"] == "before"
    costs = [("meal", gap["side"], meal_rule)]
    if gap["kind"] == "activity":
        edge = "end" if before else "start"
        row = next(s for s in sessions if getattr(s, edge + "_time") == gap[edge])
        guide = getattr(row, "guide", None) or {}
        side = "after" if before else "before"
        key = side + "_min"
        if (not isinstance(guide, dict) or type(guide.get(key)) is not int
                or exercise_rule and guide[key] != exercise_rule.get(key)):
            return []
        costs.insert(0 if before else 1, ("exercise", side, exercise_rule or {key: guide[key], "source": "estimate"}))
    remaining = gap["minutes"]
    reserves = []
    for scope, side, rule in costs:
        minutes = rule.get(side + "_min")
        if minutes is None:
            continue
        if (type(minutes) is not int or not 0 <= minutes <= min(180, remaining)
                or rule.get("source") not in ("estimate", "user")):
            return []
        # 引文可能只支持转场的一侧。另一侧保留已排分钟，但不能借用这侧的来源。
        if minutes:
            remaining -= minutes
            reserves.append(dict(scope=scope, side=side, source=transition_source(rule, side), minutes=minutes,
                                 remaining_minutes=remaining))
    return reserves


def _review_transition_rules(plan: FitnessArtifact) -> list[dict] | None:
    audit = getattr(plan, "planning_audit", None) or {}
    constraints = audit.get("constraints", {}) if isinstance(audit, dict) else {}
    rules = constraints.get("transitions", []) if isinstance(constraints, dict) else []
    try:
        return check_transitions(rules, list(plan.daily_totals), (), previous=rules)
    except ValueError:
        return None


def _reviewed_day(meal: dict, plan: FitnessArtifact) -> dict:
    """仅在原样复核成功后交付当天训练，按连续动作归组，空档不计运动时间。"""
    if meal["status"] != "current":
        return meal
    day = meal["date"]
    sessions = [row for row in plan.exercise_sessions if row.date == day or (
        row.date is None and len(plan.daily_totals) <= 7 and row.day_of_week == _weekday(day))]
    blocks = activity_blocks([(day, row.start_time, row.end_time, row.label) for row in sessions])
    known = {item["name"] for item in load_exercise_library()["exercises"]}
    intervals = []
    for block in blocks:
        parts = block["segments"]
        name = parts[0]["what"] if len(parts) == 1 and parts[0]["what"] in known else "训练"
        intervals.append((block["time"][:5], block["time"][-5:], name))
    activity_gaps = _meal_gaps(meal, "activity", intervals)
    gaps = sorted([dict(g) for g in meal["gaps"]] + activity_gaps, key=lambda g: (g["start"] or "", g["end"] or ""))
    reviewed = {**meal, "activities": blocks, "gaps": gaps}
    for gap in activity_gaps:
        if gap["side"] == "after":
            reviewed["gap_minutes"] = gap["minutes"]
    rules = _review_transition_rules(plan)
    if rules is None:
        return reviewed
    meal_rule = meal_transition({"meal_slot": meal["slot"], "scene": meal.get("scene")}, rules, day) or {}
    exercise_rule = timing_for(rules, day, "exercise")
    for gap in gaps:
        # 若中间还穿插另一件事，只给两端时刻差，不能把整段当成可用时间。
        if any(other["side"] == gap["side"] and other["minutes"] < gap["minutes"] for other in gaps):
            continue
        if reserves := _gap_reserves(gap, sessions, meal_rule, exercise_rule):
            gap.update(reserves=reserves, remaining_minutes=reserves[-1]["remaining_minutes"])
    return reviewed


def _activity_interval_receipt(meal: dict) -> str:
    """Keep the original question's clock difference distinct from any earlier walk to an appointment."""
    name = _MEAL_NAMES[meal["slot"]]
    gap = meal["gaps"][0]
    first, last = gap["start"], gap["end"]
    half = ("上午" if "05:00" <= first < last <= "12:00" else
            "下午" if "12:00" <= first < last <= "18:00" else "")
    text = (f'{meal["date"]}（{meal["weekday"]}）的{gap["label"]}只排在{half} {first}–{last}，'
            f'共 {meal["activities"][0]["minutes"]} 分钟。')
    text += (f'{last} 结束，到 {meal["start"]} 吃{name}' if gap["side"] == "before"
             else f'{name} {meal["end"]} 结束，到 {first} 开始{gap["label"]}')
    text += f'相隔 {gap["minutes"]} 分钟。\n'
    details = []
    for row in gap.get("reserves", []):
        if row["scope"] == "exercise":
            event = "运动前准备" if row["side"] == "before" else "运动后转场"
        else:
            event = name + ("前" if row["side"] == "before" else "后")
        source = "按你给的时间" if row["source"] == "user" else "按计划"
        transfer = row.get("transfer", "")
        if row["scope"] == "meal" and not transfer:
            transfer = "准备" if row["side"] == "before" else "转场"
        sentence = f'{event}{source}预留 {row["minutes"]} 分钟{transfer}'
        if row.get("transfer"):
            sentence += f'，这段路和{gap["label"]}分开计算'
        details.append((row["side"], sentence + "。"))
    text += "".join(s for side, s in details if side == "after")
    for fixed in meal.get("intervening", []):
        text += f'中间 {fixed["start"]}–{fixed["end"]} 是{fixed["label"]}。'
    text += "".join(s for side, s in details if side == "before")
    return text + "间隔不等于休息时间。原安排没改。"


def _reserve_purpose(reserve: dict) -> str:
    if reserve["scope"] == "exercise":
        return "运动前准备" if reserve["side"] == "before" else "运动后转场"
    return "餐前准备" if reserve["side"] == "before" else "餐后转场"


def schedule_for_answer(schedule: dict) -> dict:
    """把各预留的方向和出处放在对应数值旁。只投影本轮已核的结果，不改工具原件。"""
    if (schedule.get("status") != "current" or schedule.get("activity_interval")
            or not any(g.get("reserves") for g in schedule.get("gaps", ()))):
        return schedule
    gaps = []
    for gap in schedule["gaps"]:
        rows = gap.get("reserves")
        if not rows:
            gaps.append(gap)
            continue
        parts = [dict(row, purpose=_reserve_purpose(row),
                      basis="用户给出的时长" if row["source"] == "user" else "计划估计") for row in rows]
        gaps.append(dict(gap, reserves=parts))
    return dict(schedule, gaps=gaps)


def _meal_review_receipt(meal: dict) -> str:
    if meal["status"] != "current":
        if meal.get("activity_interval"):
            return "这次还不能唯一核对用餐和运动的间隔。请确认日期、哪一餐和哪一段运动。原安排没改。"
        return "这条引用的餐时还无法从当前餐单确认。请从最新餐单选中这一餐，或告诉我实际用餐时间。"
    if meal.get("activity_interval"):
        return _activity_interval_receipt(meal)
    name = _MEAL_NAMES[meal["slot"]]
    text = f'{meal["date"]}（{meal["weekday"]}）{name}是 {meal["start"]}–{meal["end"]}。'
    if not meal["gaps"]:
        return text + "当天没有可核对的训练安排。你打算几点开始运动？"
    text += "与下面的安排没有重叠。"
    for row in meal["gaps"]:
        span = "–".join(s for s in (row["start"], row["end"]) if s)
        description = (f'结束后 {row["minutes"]} 分钟开饭' if row["side"] == "before"
                       else f'{name}结束 {row["minutes"]} 分钟后开始')
        text += f'\n{row["label"]} {span}，{description}。'
        for reserve in row.get("reserves", []):
            event = _reserve_purpose(reserve)
            source = "按你给的时间" if reserve["source"] == "user" else "按计划"
            text += (f'{event}{source}预留 {reserve["minutes"]} 分钟，'
                     f'扣除后最多剩 {reserve["remaining_minutes"]} 分钟。')
    if any(g["kind"] == "fixed" for g in meal["gaps"]):
        tighter = ""
        if len(meal["gaps"]) == 2 and {g["side"] for g in meal["gaps"]} == {"before", "after"}:
            first, last = meal["gaps"]
            if first["minutes"] != last["minutes"]:
                tighter = ("饭前" if first["minutes"] < last["minutes"] else "饭后") + "的间隔更紧。"
        return text + "\n" + tighter + "实际能歇多久、能否赶到还要看路程和准备时间。原安排没改。"
    if "gap_minutes" not in meal:
        return text + "\n当天的训练都在这餐之前，原时间保留。"
    return text + "\n原训练时间保留。"


@lru_cache(maxsize=240)
def _gap_duration(minutes: int) -> str:
    from cn2an import an2cn

    h, m = divmod(minutes, 60)
    chinese = "[二两]" if minutes == 2 else an2cn(minutes)
    forms = [f"{minutes}分钟", f"{chinese}分钟", rf"{re.escape(f'{minutes / 60:g}')}个?小时"]
    if h:
        names = [str(h)]
        if h <= 9:
            names.append("一二三四五六七八九"[h - 1])
        if h == 2:
            names.append("两")
        hour = "(?:" + "|".join(names) + ")"
        forms.append(hour + "个?小时" + (f"{m}分钟" if m else ""))
        if m == 30:
            forms.append(hour + "个半小时")
    return r"(?<![\d.零〇一二两三四五六七八九十百千])(?:" + "|".join(forms) + ")"


def _gap_candidates(prefix: str, gaps: list[dict]) -> list[dict]:
    """多个行程不能只比对分钟数集合。结合前后方向、时刻和原事件名称确定每一段。"""
    clauses = re.split("[，。！？；,;\n、]", prefix)
    for clause in reversed(clauses[-6:]):
        if not clause:
            continue
        candidates = gaps
        before = re.search(r"(?:餐|饭)(?:之)?前|开饭前|到开饭|走完到|走完后", clause)
        after = re.search(r"(?:餐|饭)(?:之)?后|吃完|(?:饭|餐)结束", clause)
        if bool(before) != bool(after):
            candidates = [g for g in candidates if g["side"] == ("before" if before else "after")]
        named = [g for g in gaps if g["label"] in clause or g["kind"] == "fixed" and "固定安排" in clause]
        if named:
            candidates = [g for g in candidates if g in named]
        timed = [g for g in gaps if any(t and t in clause for t in (g["start"], g["end"]))]
        if timed:
            candidates = [g for g in candidates if g in timed]
        if before or after or named or timed:
            break
    else:
        candidates = gaps
    return candidates


_GIVEN_BUDGET = re.compile(
    r"(?:你|您|用户)(?:自己|亲口|刚才|刚刚|此前|之前|先前|明确|已经?|本来|原来|的){0,3}"
    r"(?:说|提|给|报|估|预?留|定|指定|要求|确认|原话|时间|说明|告诉|补充)")
_ESTIMATED_BUDGET = re.compile(r"(?:我们?|教练|计划|系统|团队)(?:的|原先|当时|之前|按计划|给你|先){0,3}(?:预?估|预计|假设)")


def _gap_quantity(left: str, right: str, minutes: int, gap: dict, deducted: int, *, clock_only=False) -> str | None:
    """核对答复中的数字归属。只读已生成的陈述，不据此判定用户的意图或权限。"""
    rest_words = r"(?:歇|休息|休整|能休|可休|放松|可用|可支配|自由活动|空闲)"
    rest = re.search(rest_words, left) or re.match(
        r"(?:的|都|全|整|可以|能|可|用于|用来|留给)*" + rest_words, right)
    spare = re.search(r"剩|余|还(?:能|有)|空出|最多|至多|上限|约有", left)
    # 只检查同一个数字紧邻的来源，包含“分钟（你提到的）”等后置说明。
    # 不能把下一项的署名借给上一项，或将“我们估的”解释为用户提供。
    suffix = re.split(r"、|以及|和|再扣|另留|再留|加上|[+＋]", right, maxsplit=1)[0]
    attribution = left + " " + suffix
    provided = _GIVEN_BUDGET.search(attribution)
    ours = _ESTIMATED_BUDGET.search(attribution)
    estimate = re.search(r"估|计划|预计|预留|暂留|先留|另留|留出|假(?:定|设)|按安排", left) or re.match(
        r"(?:的|[（(]|是|为)*(?:预留|预计|估计|估算|预估)", suffix) or ours
    transit = re.search(r"路上|路程|通勤|赶路|走到|赶到|坐车|步行|开车|打车|转场|取餐|排队|只需|耗时|用时", left)
    reserved = re.search(r"扣|预留|先留|另留|留出|留给|减去|减掉|留$", left) or re.match(
        r"(?:的)?(?:转场|路程|准备|通勤|预留|取餐|排队)", right)
    rows = gap.get("reserves", [])
    if clock_only and (rest or spare and not re.search(r"还(?:有|剩)", left)):
        return None
    if clock_only and re.search(r"(?:需要|要|得|另|再|还得|必须)走$", left):
        return None
    if rest or spare and (deducted or reserved or estimate and minutes != gap["minutes"]):
        if rest and not re.search(r"最多|至多|上限|大约|估计|按计划|约能|能(?:歇|休息)约", left):
            return None
        if rest and re.search(r"保证|一定|肯定|至少|完全", left):
            return None
        if "remaining_minutes" not in gap or not rows or minutes != gap["remaining_minutes"] and not (
                not rest and deducted and minutes == rows[deducted - 1]["remaining_minutes"]):
            return None
        return "remaining"
    if not clock_only and estimate and re.search(r"(?:餐|饭|运动|训练)(?:之)?[前后]|备餐|取餐|排队|转场|走路", left):
        reserved = reserved or minutes != gap["minutes"]
    if reserved or transit or provided or ours:
        if not (estimate or provided) or deducted >= len(rows):
            return None
        # 总预留仅能在同一段内相加。不能把不同来源或只提一项的值当作二项之和。
        if (not deducted and len(rows) > 1 and re.search(r"共|合计|总计|一共", left + right)
                and re.search(r"运动|训练|转场", left + right)
                and re.search(r"备餐|餐前|餐后|排队|取餐", left + right)
                and len({r["source"] for r in rows}) == 1
                and (not provided or rows[0]["source"] == "user")
                and (not ours or rows[0]["source"] == "estimate")
                and minutes == sum(r["minutes"] for r in rows)):
            return "total"
        row = rows[deducted]
        if (minutes != row["minutes"] or provided and row["source"] != "user"
                or ours and row["source"] != "estimate"):
            return None
        # 如“预留运动后转换和取餐时间”，只把紧邻此数字的成分归给它。
        label = left + suffix
        if clock_only:
            scope = r"(?:[餐饭])" if row["scope"] == "meal" else rf"(?:{re.escape(gap['label'])}|运动|训练)"
            side = "前" if row["side"] == "before" else "后"
            if (not re.search(scope + r"(?:之)?" + side, label)
                    or row["source"] != "user" and re.search(r"你|用户", label)
                    or row["scope"] == "meal" and re.match(rf"(?:的)?(?:{re.escape(gap['label'])}|运动|训练)", right)):
                return None
        if (re.search(r"取餐|排队|备餐|餐前", label) and (row["scope"], row["side"]) != ("meal", "before")
                or "餐后" in label and (row["scope"], row["side"]) != ("meal", "after")
                or re.search(rf"(?:{re.escape(gap['label'])}|训练|运动)(?:之)?[前后]", left)
                and gap["kind"] == "activity" and row["scope"] != "exercise"):
            return None
        return "reserve"
    return "clock" if minutes == gap["minutes"] else None


def _meal_durations(text: str, meal: dict, *, require_intervals: bool) -> bool:
    """训练时长、单动作时长和餐后间隔分开核算，不能相互借用数值。"""
    lengths = defaultdict(set)
    for block in meal.get("activities", []):
        for name in ("训练", "运动"):
            lengths[name].add(block["minutes"])
        for part in block["segments"]:
            start, end = part["time"].split("–")
            lengths[part["what"]].add(_clock_to_minutes(end) - _clock_to_minutes(start))
    for name, valid in lengths.items():
        pattern = rf"{re.escape(name)}(?:时间|时长|共计|一共|共|约|为|大约)*(\d+)分钟"
        if any(int(minutes) not in valid for minutes in re.findall(pattern, text)):
            return False
        text = re.sub(pattern, "", text)
    gaps = meal["gaps"]
    reported = set()
    deducted = defaultdict(int)
    values = {g["minutes"] for g in gaps}
    for gap in gaps:
        if len(gap.get("reserves", [])) > 1:
            values.add(sum(r["minutes"] for r in gap["reserves"]))
        for row in gap.get("reserves", []):
            values.add(row["minutes"])
            if "remaining_minutes" in row:
                values.add(row["remaining_minutes"])
    # 长时段优先，避免把“1小时15分钟”的后半截当成另一次转场。
    pattern = "|".join(f"(?P<d{n}>{_gap_duration(n)})" for n in sorted(values, reverse=True))
    end = 0
    last_reserve = None
    for match in re.finditer(pattern, text) if pattern else ():
        minutes = int(match.lastgroup[1:])
        prefix = text[:match.start()]
        candidates = _gap_candidates(prefix, gaps)
        between = text[end:match.start()]
        left = re.split("[，。！？；,;\n、]", between)[-1]
        right = re.split("[，。！？；,;\n、]", text[match.end():], maxsplit=1)[0]
        # 并列描述可以共用一次“预留”。必须是同一空档、同一来源且次序正确。
        if last_reserve and candidates == [last_reserve] and not re.search("[，。！？；,;\n]", between):
            joined = re.fullmatch(r"[^、和+＋]{0,12}(?:、|和|以及|加上|[+＋])([^、和+＋]{0,12})", between)
            rows = last_reserve["reserves"]
            n = deducted[last_reserve["kind"], last_reserve["side"]]
            if (joined and n < len(rows) and rows[n]["source"] == rows[n-1]["source"]
                    and not re.search(r"剩|余|休息|歇|实际|实测|保证|改为|更正|你|用户|给的|确认", between)):
                left = "预留" + joined[1]
        last_reserve = None
        end = match.end()
        kinds = {_gap_quantity(left, right, minutes, g, deducted[g["kind"], g["side"]],
                               clock_only=meal.get("activity_interval")) for g in candidates}
        if kinds == {"total"} and len(candidates) == 1:
            gap = candidates[0]
            deducted[gap["kind"], gap["side"]] = len(gap["reserves"])
        elif kinds == {"reserve"} and len(candidates) == 1:
            gap = candidates[0]
            deducted[gap["kind"], gap["side"]] += 1
            last_reserve = gap
        elif kinds == {"clock"}:
            sides = {g["side"] for g in candidates}
            if len(sides) == 1 or re.search(r"各|都|均|两段|前后|同样", prefix[-10:]):
                reported.update((side, minutes) for side in sides)
        elif kinds != {"remaining"} or len(candidates) != 1:
            return False
    if pattern:
        text = re.sub(pattern, "，", text)
    if meal.get("activity_interval") and (gaps[0]["side"], gaps[0]["minutes"]) not in reported:
        return False
    if (require_intervals and len(gaps) == 2 and {g["side"] for g in gaps} == {"before", "after"}
            and any(g["kind"] == "fixed" and g["label"] != "固定安排" for g in gaps)
            and any(g["kind"] == "activity" for g in gaps)):
        # 同时核对运动和点名的固定事件时，两段都须有可核对的分钟数或两个端点。
        clocks = {s.zfill(5) for s in re.findall(_REVIEW_CLOCK, text)}
        for g in gaps:
            endpoints = (g["end"], meal["start"]) if g["side"] == "before" else (meal["end"], g["start"])
            if (g["side"], g["minutes"]) not in reported and not clocks.issuperset(endpoints):
                return False
    # 日期和时钟已经逐个校验。剩余的数字不能从时间分量推演成热量等其他结论。
    text = re.sub(_REVIEW_CLOCK, "", text)
    return not re.search(r"\d|[零〇一二两三四五六七八九十百千半](?:个?小时|分钟|点钟|时半)|[二两三四五六七八九十]点", text)


_REVIEW_CLOCK = r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)"


def _calendar_wording(text: str, gaps: list[dict]) -> bool:
    """只读核对不产生通勤测量、准时保证或新冲突。"""
    # 不能把「无法保证准时」当作「保证准时」。数值仍由下游逐一比对。
    assertions = re.sub(r"(?:无法|不能|没法|难以|不敢|能否|是否|能不能|不)"
                        r"(?:保证|确保|断言|确定)?(?:一定|肯定|可以|保证)", "", text)
    if re.search(r"(?:路上|转场|赶路|步行|排队|取餐|通勤)(?:完全|肯定)?(?:不用|不需|无需|不花|不占)(?:要|任何|预留|留出|花)*时间"
                 r"|(?:一定|肯定|绝对|保证|确保|完全|准能|足够|来得及|可以)(?:你|能|可以|准时|按时){0,3}"
                 r"(?:赶上|赶到|赶得上|到场|到达|来得及|充裕|足够|够用|准时|按时)"
                 r"|(?:准时|按时)(?:到场|到达|赶到|到)?(?:完全)?(?:没问题|不成问题)"
                 r"|(?:分钟|小时)[，,]?(?:都|全|全部|全程|可以|能|可|拿来|用来|用于){1,5}(?:歇|休息|休整)"
                 r"|(?:出发|走到|路上|路程|赶路|赶到|通勤|坐车|转场|步行|开车|打车)[^，。；]{0,8}(?:只要|只需|实际|实测|用时|耗时|花了)\d"
                 r"|(?:时间|日程|安排|餐时)(?:仍|仍然|有|存在|还有|发生|出现)(?:时间)?(?:冲突|重叠)"
                 r"|(?:冲突|重叠)(?:还|仍|尚)?(?:未|没有|没)(?:解决|消除)|已解决(?:时间)?冲突", assertions):
        return False
    if len(gaps) == 2 and {g["side"] for g in gaps} == {"before", "after"}:
        # 比较端点间隔和比较扣除后的余量是两件事。方向相反时不能混用。
        pair = {g["side"]: g for g in gaps}
        for side, detail, adjective in re.findall(
                r"[餐饭]([前后])(?:这段|那段|这一段|那一段|的)*(间隔|时差|余量|缓冲|时间)?(?:要|会|最|更|比较|相对)+"
                r"(紧|短|少|长|多|宽松|充裕)", text):
            left, right = (pair["before"], pair["after"]) if side == "前" else (pair["after"], pair["before"])
            key = "remaining_minutes" if detail in ("余量", "缓冲") else "minutes"
            if not detail and adjective != "短" and adjective != "长" and all("remaining_minutes" in g for g in gaps):
                key = "remaining_minutes"
            if (key not in left or key not in right or left[key] == right[key]
                    or (left[key] < right[key]) != (adjective in ("紧", "短", "少"))):
                return False
    for gap in gaps:
        if (gap["kind"] == "fixed" and gap["label"] == "固定安排"
                and any(t and t in text for t in (gap["start"], gap["end"]))
                and not re.search(r"固定(?:安排|日程|行程|时段)", text)):
            return False
        if gap["kind"] == "fixed" and gap["label"] != "固定安排":
            # 用户点名核对的固定事件不能被一句泛泛的“原训练保留”代替。
            if not (gap["label"] in text or any(t and t in text for t in (gap["start"], gap["end"]))):
                return False
            if any(g["kind"] == "activity" for g in gaps) and not re.search(
                    r"运动|训练|走完|开练|" + "|".join(re.escape(g["label"]) for g in gaps
                                                      if g["kind"] == "activity"), text):
                return False
        if not any(g["label"] == gap["label"] and g["side"] != gap["side"] for g in gaps):
            other_side = "后" if gap["side"] == "before" else "前"
            if re.search(rf'{re.escape(gap["label"])}(?:安排)?在[早午晚]?[餐饭](?:之)?{other_side}', text):
                return False
    return True


def _interval_details(lines: str, meal: dict) -> str | None:
    """Account for optional, explicitly attributed details before checking the main interval."""
    gap = meal["gaps"][0]
    label = re.escape(gap["label"])
    duration = r"(?:[（(，,]?)(?:一共|共计|共|时长|持续|全程|计)?(?:为|是)?(\d{1,4})分钟"
    sep = r"[-–—~～至到→]"

    def clock(value):
        return "0?" + value[1:] if value.startswith("0") else value

    def span(event):
        return rf"(?<!\d){clock(event['start'])}{sep}{clock(event['end'])}(?!\d)"

    fixed_titles = [r"固定(?:安排|日程|时段)"]
    for row in meal.get("intervening", []):
        # A fixed event has its own identity, range and optional duration. Do not mix its endpoints
        # with the meal, the exercise, or a range assembled from two different events.
        title = rf"(?:固定(?:安排|日程|时段)|{re.escape(row['label'])})"
        fixed_titles.append(re.escape(row["label"]))
        dated = span(row)
        event = rf"(?:{title}(?:在|安排在|为|是|时间为|[（(:])?{dated}[）)]?|{dated}(?:的|有|是|为)?{title})"
        pattern = rf"({event})(?:{duration})?"
        actual = _clock_to_minutes(row["end"]) - _clock_to_minutes(row["start"])
        for match in re.finditer(pattern, lines):
            if (match[2] and int(match[2]) != actual
                    or re.search(rf"(?:{label}|运动|训练|[早午晚][餐饭])(?:安排在|在|是|为)?$", lines[:match.start()])):
                return None
        lines = re.sub(pattern, "中间时段", lines)
    title = "(?:" + "|".join(fixed_titles) + ")"
    if re.search(rf"{title}(?:安排在|只有|时间为|为|是|在|[（(:])?{_REVIEW_CLOCK}"
                 rf"|{_REVIEW_CLOCK}(?:的|有|是|为)?{title}", lines):
        return None
    if not meal.get("intervening") and re.search(r"(?:中间|期间|其间|包含|还有|另有).{0,8}固定(?:安排|日程|时段)", lines):
        return None

    actual = meal["activities"][0]["minutes"]
    # Bind the total to a complete, explicitly named activity. A bare number or a total on a
    # different clause must still go through the standard attribution and endpoint checks.
    workout = rf"({label}(?:只|有|安排|排|在|为|是|时间|上午|下午|[（(:]){{0,8}}{span(gap)}(?:这一段|[）)])?)"
    pattern = workout + duration
    if any(int(m[2]) != actual for m in re.finditer(pattern, lines)):
        return None
    lines = re.sub(pattern, r"\1", lines)
    prefix = rf"(?<![\d.十百])(\d{{1,4}})分钟的{label}"
    if any(int(m[1]) != actual for m in re.finditer(prefix, lines)):
        return None
    return re.sub(prefix, gap["label"], lines)


def _interval_wording(text: str, meal: dict) -> bool:
    """Two verified scheduled endpoints do not establish free time, attendance or permission to train."""
    gap = meal["gaps"][0]
    endpoints = ((gap["end"], meal["start"]) if gap["side"] == "before" else (meal["end"], gap["start"]))
    clocks = {s.zfill(5) for s in re.findall(_REVIEW_CLOCK, text)}
    if (not clocks.issuperset(endpoints) or gap["label"] not in text
            or not re.search(_MEAL_NAMES[meal["slot"]][0] + "[饭餐]", text)
            or re.search(r"(?:无法|不能|没法|尚未)(?:算|计算|核实|核对|确认|确定)|算不出|[剩余]|空闲|可用|自由时间|空档|腾出|空出"
                         r"|(?:能|可|足够|实际)(?:以|用来|用于)?(?:休息|歇)|实测|走了|已经?(?:完成|出发|改|调)"
                         r"|(?:可以|建议|已经?)(?:恢复|继续|去)(?:运动|训练|锻炼)|(?:没有|另有|还有)(?:其他|别的|固定)?(?:课|安排|日程)"
                         r"|(?:安排了|还有|没有|另有)[^，。！？；]{0,8}(?:课|会议|别的事)", text)):
        return False
    name = re.escape(gap["label"])
    transfers = [row["transfer"] for row in gap.get("reserves", ()) if row.get("transfer")]
    if transfers and any(not any(text.startswith(item, m.start()) and len(item) > 2 for item in transfers)
                         for m in re.finditer(r"步行(?:去|到|至)", text)):
        return False
    if re.search(rf"(?<!不)(?<!没)(?<!未)(?:算作|算入|计入|就是|抵扣|等于|属于|算在|算进)(?:下午|午间|上午|原定|的|这次)*{name}"
                 rf"|{name}(?:就|也|其实)?(?:是|等于)(?:饭后|餐后|去|那段|的)*(?:步行|转场|通勤)"
                 rf"|(?:转场|步行)[^，。；]{{0,10}}[，,]是(?:上午|下午|午间)?的?{name}"
                 r"|已经?将[^，。；]{0,20}(?:换到|改到|推迟|挪到|提前)", text):
        return False
    for label, half in (("上", "下午"), ("下", "上午")):
        # A question about afternoon-only training must not receive the opposite half-day.
        activity_half = "上" if gap["start"] < "12:00" else "下"
        if activity_half == label and re.search(rf"{name}(?:只|有|安排|排|在|为|是)*{half}"
                                                 rf"|{half}(?:只|有|还|也|安排|排|了|一段|一次)*{name}", text):
            return False
        if any((time.zfill(5) < "12:00") == (label == "上")
               for time in re.findall(half + rf"({_REVIEW_CLOCK})", text)):
            return False
    return not any(row["name"] in text and row["name"] not in gap["label"]
                   for row in load_exercise_library()["exercises"])


def _grounded_meal_answer(answer: str, meal: dict, today: str | None, *, require_intervals: bool = False) -> bool:
    """只核对答复所引的当前餐、日期、已复核时段及其间隔，不从用户用词推断授权。"""
    if not answer or meal["status"] != "current" or unsafe_instruction(answer):
        return False
    # 仅去除连续编号的列表前缀。保留各行边界，避免上一行括号里的时刻被当成下一段的起点。
    numbered = re.compile(r"(?m)^[ \t]*(\d{1,2})[.)、][ \t]+(?=\S)")
    marks = numbered.findall(answer)
    if len(marks) >= 2 and marks == [str(i + 1) for i in range(len(marks))]:
        answer = numbered.sub("", answer)
    lines = re.sub(r"[^\S\n]|[*_]", "", answer).replace("：", ":")
    if meal.get("activity_interval"):
        lines = _interval_details(lines, meal)
        if not lines:
            return False
    text = lines.replace("\n", "")
    if re.search(r"(?:已经?|我帮你|我给你|我把|刚刚)[^，。！？；]{0,14}"
                 r"(?:挪|改排|改到|改为|调到|处理了|登记|补录|取消|移到|提早了|提前了|推迟了|延后了)"
                 r"|我(?:已经?)?(?:替你|为你|帮你)?(?:安排好|排好|改好|调好|重排|调整|修改|挪动)"
                 r"|(?:全部|所有|其他|其余)(?:的)?(?:安排|时段|时间)?.{0,4}(?:占满|排满|都满)"
                 r"|绝对安全|保证安全|肯定没事|没有任何风险", text):
        return False
    day = date.fromisoformat(meal["date"])
    for label, offset in (("昨天", -1), ("今天", 0), ("明天", 1), ("后天", 2)):
        if label in text and (not today or (day - date.fromisoformat(today)).days != offset):
            return False
    if (any("周" + w.replace("天", "日") != meal["weekday"]
            for w in re.findall(r"(?:周|星期|礼拜)([一二三四五六日天])", text))
            or any(s + "餐" != _MEAL_NAMES[meal["slot"]] for s in re.findall(r"([早午晚])[餐饭]", text))):
        return False
    text = text.replace(meal["date"], "")
    text = re.sub(rf"(?:{day.year}年)?0?{day.month}月0?{day.day}[日号]", "", text)
    if not _calendar_wording(text, meal["gaps"]):
        return False
    if meal.get("activity_interval") and not _interval_wording(text, meal):
        return False
    blocks = meal.get("activities", [])
    if incomplete_activity(text, blocks):
        return False
    if not blocks and re.search(r"照常|按原(?:计划|时间)(?:开练|训练|运动|进行)|已安排|不冲突|间隔足够", text):
        return False
    meal_span = (meal["start"], meal["end"])
    spans = {tuple(b["time"].split("–")) for b in blocks}
    spans.update(tuple(s["time"].split("–")) for b in blocks for s in b["segments"])
    workout_times = {time for span in spans for time in span}
    clock = _REVIEW_CLOCK
    if blocks and not re.search(clock + r"|餐|饭|练|运动|时间|间隔|小时|分钟", text):
        return False
    labels = {part["what"] for block in blocks for part in block["segments"]}
    for clause in re.split(r"[，。！？；,;\n]", text):
        if re.search(clock + r"|原计划|原定|照常", clause) and any(
                row["name"] in clause and not any(row["name"] in label for label in labels)
                for row in load_exercise_library()["exercises"]):
            return False
    spans.update((g["start"], g["end"]) for g in meal["gaps"] if g["kind"] == "fixed")
    starts = {start for start, _ in spans} | {meal["start"]}
    ends = {end for _, end in spans} | {meal["end"]}
    # 同一天可先后有两次同名的运动或固定安排。
    by_label = defaultdict(list)
    for gap in meal["gaps"]:
        by_label[re.escape(gap["label"])].append(gap)
    for match in re.finditer(clock, text):
        value = match[0].zfill(5)
        before, after = text[:match.start()], text[match.end():]
        if value not in starts and value not in ends:
            return False
        for label, rows in by_label.items():
            if not any(value in (g["start"], g["end"]) for g in rows) and (
                    re.search(rf"{label}(?:时间|时段)?(?:在|为|是|从)?$", before)
                    or re.match(rf"(?:的|开始|才开始|进行|才)?{label}", after)):
                return False
            if (not any(value == g["start"] for g in rows) and re.match(rf"(?:的)?{label}(?:才)?开始", after)
                    or not any(value == g["end"] for g in rows) and re.match(rf"(?:的)?{label}(?:才)?结束", after)):
                return False
        if value not in starts and (re.search(r"(?:开始|开练)(?:于|时间为)?$", before)
                                    or re.match(r"(?:才|再)?(?:开始|开练)", after)):
            return False
        if value not in ends and (re.search(r"(?:结束|吃完|练完)(?:于|时间为)?$", before)
                                  or re.match(r"(?:训练|运动|用餐)?(?:才|就|一)?(?:吃完|结束|练完)", after)):
            return False
        if value not in meal_span and (re.search(r"[早午晚][餐饭](?:时间|时段|安排)?(?:在|为|是|到)?$", before)
                                       or re.match(r"(?:吃完|用餐结束|[早午晚][餐饭])", after)):
            return False
        if value not in workout_times and (re.search(r"(?:训练|运动|开练)(?:时间)?(?:在|为|是)?$", before)
                                           or re.match(r"(?:才|开始|再)?(?:开练|训练|运动)", after)):
            return False
    spans.add(meal_span)
    for g in meal["gaps"]:
        spans.add((g["end"], meal["start"]) if g["side"] == "before" else (meal["end"], g["start"]))
    for left, right in re.findall(rf"({clock})[-–—~～至到→]({clock})", text):
        if (left.zfill(5), right.zfill(5)) not in spans:
            return False
    if "\n" in lines:
        # 日期、时刻、承诺及完整性仍按全文验证。仅时长归属需要保留自然段。
        text = re.sub(rf"(?:{day.year}年)?0?{day.month}月0?{day.day}[日号]", "", lines.replace(meal["date"], ""))
    return _meal_durations(text, meal, require_intervals=require_intervals)


def _period_sessions(
    arguments: dict, days: list[str], profile: UserHealthProfile, context: BlackboardContext,
    library: dict, resources: list[tuple[str, str]], intensity: str, knee_injury: bool,
) -> list[dict]:
    """Check every proposed step, including variants that might be skipped this period."""
    calendars = {}
    by_name = {item["name"]: item for item in library["exercises"]}
    banned = set(_risk_bans(context))

    def check_step(step: dict) -> int:
        name = step["exercise"]
        if not isinstance(name, str) or name not in by_name:
            raise _ValidationError("exercise_unknown", f"动作 {name} 不在本地动作库")
        issues = _exercise_issues(by_name[name], resources, intensity, knee_injury, banned)
        if issues:
            raise _ValidationError(*issues[0])
        duration = step["duration_min"]
        if type(duration) is not int or not 5 <= duration <= 240:
            raise _ValidationError("arguments_duration", f"{name} 的 duration_min 须为 5 到 240 的整数")
        return duration

    def ranges(index: int, day: str, timed: list):
        # Each routine may use a different venue. Keep the free time for home exercises.
        scenes = {activity_venue(by_name[step["exercise"]], resources) for _, step in timed}
        scene = next((key for key in ("court", "gym", "outdoor") if key in scenes), "home")
        if scene not in calendars:
            rules = with_default_transit(arguments.get("transitions", ()), scene, enabled=_interactive_timing(context))
            calendars[scene] = _busy_by_day(profile, context, days, rules, arguments.get("availability_windows"))
        offsets = _allowed_offsets(arguments.get("availability_windows"), day, days)
        return free_ranges(offsets, calendars[scene][index], index)

    return expand_rotation(
        days, arguments, check_step,
        lambda value: _validate_clock(value, "rotation.start_time", step_minutes=5), ranges,
    )


def _commit_plan(
    profile: UserHealthProfile, context: BlackboardContext, days: list[str],
    arguments: dict[str, Any], sources: list[str], state: _ToolState,
) -> dict[str, Any]:
    if state.red_flag:
        return _tool_error("本轮已命中运动安全红旗，必须停止运动并及时就医，禁止提交常规训练计划。", "state_blocked")
    if _exercise_paused(context):
        return _tool_error("本人此前的紧急求助提醒尚待专业评估，当前对话暂停训练排程。", "state_blocked")
    if state.artifact is not None:
        return _tool_error("本轮已经提交并生成计划，不要重复提交。", "state_committed")
    basis = published_activity(profile, context, days)
    # Retention and the engine's independent replay both use this commit tool.
    # A consultation may only replay inputs rebuilt from the published artifact.
    read_only = _team_consultation(context)
    if read_only and (
            not basis or not basis.activity.exercise_sessions or arguments != basis.commit_arguments()):
        return _tool_error("本轮只答疑，只能原样复核已发布的训练，不能新增或改排。", "state_blocked")
    if basis is not None and basis.activity.exercise_sessions:
        blocked = basis.blocker(profile, context)
        if blocked:
            return _tool_error(blocked, "state_blocked")
    elif basis is None:
        basis = thread_activity(profile, context, days)
    scope = arguments.get("scope")
    if scope not in ("single", "partial_week", "full_week", "period"):
        raise ValueError("scope 须为 single/partial_week/full_week/period")
    if "rotation" in arguments and scope != "period" or "rest_dates" in arguments and "rotation" not in arguments:
        raise ValueError("仅 scope=period 可用 rotation，rest_dates 需配合 rotation")
    if "knee_injury" not in arguments:
        raise ValueError("请确认 knee_injury")
    if scope == "full_week" and len(days) != 7:
        raise ValueError("本周期不是七天，整段排程请用 scope=period")
    sessions = arguments.get("sessions")
    constraints = arguments.get("constraints")
    if not isinstance(constraints, dict) or not {"scene", "equipment", "intensity"} <= constraints.keys():
        raise ValueError("constraints 须明确 scene、equipment 和 intensity")
    library = load_exercise_library()
    resources, intensity = _filter_values(constraints, library)
    prior = basis.constraints.get("transitions", []) if basis else []
    transitions = check_transitions(prior if read_only else constraints.get("transitions", state.transitions or prior),
                                    days, sources, previous=prior)
    if any(item["source"] == "user" and item not in transitions for item in state.transitions):
        raise ValueError("提交时不能删去刚核实的用户转场时间，请保持查询与提交一致。")
    state.transitions = transitions
    scene = str(constraints.get("scene", "any"))
    explicit_transitions = transitions
    arguments = {**arguments, "transitions": transitions}
    equipment = str(constraints.get("equipment", "any"))
    knee_injury, quote = _injury_flag(arguments, sources)
    availability = arguments.get("availability_windows")
    if availability is not None and not isinstance(availability, list):
        raise ValueError("availability_windows 须为列表")
    risk = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    risk_plan = risk.structured_artifact if risk else None
    flags = set(profile.health_flags)
    if isinstance(risk_plan, RiskArtifact):
        flags.update(risk_plan.risk_flags)
        audit = getattr(risk_plan, "assessment_metadata", {}) or {}
        if isinstance(audit, dict) and audit.get("reason") == "red_flag":
            return _tool_error("本轮风控已有安全警示，请暂停运动并先处理警示。", "state_blocked")
    if notice := injury_notice(profile, context):
        return _tool_error(notice, "exercise_restricted")
    library, preferences = prepare_choices(library, constraints, sources, _risk_bans(context),
                                           previous=basis.constraints if basis else None)
    if not knee_injury and HealthFlag.KNEE_INJURY in flags:
        return _tool_error("已确认的膝伤保护与本次筛选不符，请先核对运动限制。", "exercise_restricted")
    walk_report = None
    if "walk_tolerance" in constraints:
        # 仅单聊私有约束携带本轮声明，独立回放也从当前原话和动作目录重建。
        if _risk_bans(context):
            return _tool_error("已有运动限制，不能按个人自述增加活动。", "exercise_restricted")
        walk_report = fitness_solo.unpack_report(profile, constraints["walk_tolerance"])
        library = fitness_solo.scoped_choices(
            library, context, profile, constraints, walk_report, knee_injury, quote,
            submission=arguments)
        preferences["walk_tolerance"] = dict(constraints["walk_tolerance"])
    if "rotation" in arguments:
        try:
            sessions = _period_sessions(arguments, days, profile, context, library,
                                        resources, intensity, knee_injury)
        except NoTrainingWindow as exc:
            windows = _day_windows(profile, context, days, exc.day, 5, availability,
                                   calendar=_busy_by_day(profile, context, days, transitions, availability))
            return _tool_error(str(exc), "slot_availability", date=exc.day,
                               required_minutes=exc.duration,
                               available_windows={exc.day: windows["available_windows"]})
    limit = max(28, 12 * len(days)) if scope == "period" else 28
    if not isinstance(sessions, list) or not 1 <= len(sessions) <= limit:
        raise ValueError(f"本期须有 1 到 {limit} 项训练，请检查覆盖日期、休息日和动作数量")
    if scope == "single" and len(sessions) != 1:
        raise ValueError("scope=single 时 sessions 必须恰好一项")
    transitions = venue_transit(explicit_transitions, sessions, library, resources, enabled=_interactive_timing(context))
    issues, affected_dates = _interval_issue(
        profile, context, days, sessions, library,
        {"resources": resources, "intensity": intensity, "transitions": transitions},
        knee_injury, availability,
    )
    if issues:
        valid_durations = [
            item.get("duration_min") for item in sessions
            if isinstance(item, dict) and isinstance(item.get("duration_min"), int)
            and not isinstance(item.get("duration_min"), bool)
        ]
        max_duration = min(240, max(5, max(valid_durations + [30])))
        available = {}
        calendar = _busy_by_day(profile, context, days, transitions, availability)
        for date_key in sorted(affected_dates)[:7]:
            if date_key in days:
                # 群内首次申请和局部修订都按当日受阻动作查空档，避免半小时默认值挤掉短时段。
                needed = max_duration
                if basis or context.memory_hints.get("group_discussion"):
                    needed = max((sessions[issue["index"]]["duration_min"] for issue in issues
                                  if issue.get("date") == date_key
                                  and type(sessions[issue["index"]].get("duration_min")) is int
                                  and 5 <= sessions[issue["index"]]["duration_min"] <= 240), default=max_duration)
                available[date_key] = _day_windows(
                    profile, context, days, date_key, needed, availability, calendar=calendar
                )["available_windows"]
        return _tool_error(
            "提交的训练安排未通过硬校验，未生成计划；请根据 issues 和 available_windows 修改后重试。",
            *(code for issue in issues for code in issue["detail_codes"]),
            issues=issues[:14], issue_count=len(issues), available_windows=available,
            **({"valid_dates": days} if len(days) <= 7 else {
                "start_date": days[0], "end_date": days[-1], "period_days": len(days),
            }),
        )

    nutrition = latest_nutrition(context)
    nutrition_artifact = nutrition.structured_artifact if nutrition is not None else None
    evidence_ids = ["ev_action_library", "ev_schedule_tool", "ev_input_profile"]
    if context.latest_artifacts.get(ExpertId.RISK_AUDITOR) is not None:
        evidence_ids.append("ev_risk_limits")
    if nutrition is not None:
        evidence_ids.append("ev_nutrition_menu")

    risk_bans = set(_risk_bans(context))
    allowed = _allowed_exercises(library, resources, intensity, knee_injury, list(risk_bans))
    blocked_names = set(risk_bans)
    blocked_names.update(
        str(item["name"]) for item in library["exercises"]
        if knee_injury and fitness_solo.knee_blocked(item)
    )
    replacements = [
        Replacement(original=item["original"], replacement=item["replacement"],
                    reason=item["reason"], evidence_ids=evidence_ids)
        for item in _replacement_plan(library, blocked_names, allowed)
    ]

    by_name = {str(item["name"]): item for item in library["exercises"]}
    exercise_sessions: list[ExerciseSession] = []
    session_rows: list[dict[str, Any]] = []
    weekly_slots = _calendar_slots(profile, days)
    adult = profile.age is None or 19 <= profile.age <= 59
    for item in sessions:
        exercise = by_name[str(item["exercise"])]
        date_key = str(item["date"])
        start_text = str(item["start_time"])
        duration = int(item.get("duration_min", exercise["duration_min"]))
        start_min = _clock_to_minutes(start_text)
        end_text = _minutes_to_clock(start_min + duration)
        session = ExerciseSession(
            date=date_key, day_of_week=_weekday(date_key), start_time=start_text, end_time=end_text,
            label=str(exercise["name"]), is_fixed=False,
            exercise_kcal=_energy_kcal(float(exercise["met"]), profile.weight_kg if adult else None, duration),
            guide=execution_guide(exercise, allowed, transitions, date_key),
        )
        exercise_sessions.append(session)
        session_rows.append({
            "date": date_key,
            "weekday": session.day_of_week,
            "start_time": session.start_time,
            "end_time": session.end_time,
            "exercise": session.label,
            "duration_min": duration,
            "exercise_kcal": session.exercise_kcal,
            "guide": session.guide,
        })
        weekly_slots.append(ScheduleSlot(
            date=date_key, day_of_week=session.day_of_week, start_time=session.start_time,
            end_time=session.end_time, label=session.label, is_fixed=False,
        ))

    sleep_bounds = _sleep_bounds(profile)
    daily_totals: dict[str, ActivityDay] = {}
    sessions_by_day: dict[str, list[ExerciseSession]] = defaultdict(list)
    for session in exercise_sessions:
        sessions_by_day[session.date].append(session)
    for day in days:
        day_sessions = sessions_by_day[day]
        if profile.weight_kg is None or not adult:
            exercise_kcal = None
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

    conflicts, notes, uncertainties = _upstream_findings(
        profile, context, days, nutrition, evidence_ids, transitions=transitions
    )
    if not adult:
        uncertainties.append("本活动强度表适用于 19–59 岁成人，未换算个人消耗。")
    evidences = _build_evidence(
        profile, context, days, nutrition,
        tool_reference="agents.live_fitness.commit_fitness_plan",
    )
    meal_text = ("已列餐时及餐后 1 小时" if isinstance(nutrition_artifact, NutritionArtifact)
                 and any(day.meals for day in nutrition_artifact.daily_plans.values())
                 else "餐后限制因未提供餐单未核对")
    artifact = FitnessArtifact(
        period_days=len(days) if len(days) != 7 else None,
        weekly_schedule_slots=weekly_slots,
        exercise_sessions=exercise_sessions,
        replaced_exercises=replacements,
        daily_totals=daily_totals,
        planning_audit={
            "mode": "model_tool_loop",
            "scope": scope,
            "constraints": {
                "scene": scene, "equipment": equipment,
                "allowed_resources": _resource_rows(resources),
                "intensity": intensity,
                "knee_injury": knee_injury, "knee_injury_quote": quote,
                **({"transitions": explicit_transitions} if explicit_transitions else {}), **preferences,
            },
            "selected_dates": sorted({str(item["date"]) for item in sessions}),
            **({"availability_windows": availability} if availability is not None else {}),
        },
    )
    description = f"核验并安排 {len(exercise_sessions)} 个训练动作"
    if basis is not None:
        if records := getattr(basis.activity, "activity_log", []):
            completed = changed_completed_session(basis.activity, artifact, records)
            if completed:
                return _tool_error(f"{completed[0]} {completed[1]} 的训练已有实绩，不能改排。"
                                   "若实际做的动作或时长有误，请更正活动记录。",
                                   "state_blocked", completed_session=True)
            apply_records(artifact, records, nutrition_artifact)
        changed = basis.changed_dates(artifact)
        artifact.planning_audit.update(turn_outcome="revised" if changed else "retained",
                                       changed_dates=changed)
        if not changed:
            description = f"复核并保留原有 {len(exercise_sessions)} 个训练动作和时间"
    sleep_text = (f"睡眠和睡前 {SLEEP_GUARD_MINUTES} 分钟" if sleep_bounds
                  else "缺少睡眠时段，未核对睡前间隔")
    risk_text = ("本轮风控列出的禁用动作" if context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
                 else "缺少风控结果，未核对上游禁忌")
    judgments = [JudgmentNode(
        node_id="j_fitness_schedule",
        owner=ExpertId.FITNESS_SCHEDULE,
        topic="用户意图与排程校验",
        claim=(
            f"{description}。核对范围包括已给出的固定安排、动作条件与时段重叠。"
            f"其他核对情况为{sleep_text}、{meal_text}、{risk_text}。"
            f"为 {len(replacements)} 个被禁动作给出替代依据。"
        ),
        artifact_version=1,
        status="PENDING",
        evidence_ids=evidence_ids,
        depends_on_constraints=(
            ["fixed_schedule"] + (["sleep_window"] if sleep_bounds else [])
            + (["current_self_knee_injury"] if knee_injury else [])
            + (["risk_auditor.contraindicated_movements"]
               if context.latest_artifacts.get(ExpertId.RISK_AUDITOR) is not None else [])
            + (["nutritionist.daily_plans"] if nutrition is not None else [])
        ),
    )]

    if walk_report is not None:
        fitness_solo.add_walk_evidence(evidences, judgments[0], walk_report)
    refs = [guidance_reference("intensity")]
    if adult and profile.weight_kg is not None:
        refs.append(guidance_reference("energy"))
    for code in dict.fromkeys(s.guide.get("source_code") for s in exercise_sessions):
        if code:
            item = next(s for s in exercise_sessions if s.guide.get("source_code") == code)
            evidences.append(EvidenceItem(
                evidence_id=f"ev_activity_{code}", source_type="TOOL_CALC", source_ref=item.guide["source_url"],
                snippet=(f"2024 成人体力活动纲要 {code}，{item.guide['effort']}。"
                         f"{item.label} 按 {item.guide['met']:g} MET 粗估。"),
                created_by=ExpertId.FITNESS_SCHEDULE, verification_status="VERIFIED",
            ))
            judgments[0].evidence_ids.append(f"ev_activity_{code}")
            if len(refs) < 10:
                refs.append(source_reference(item.guide))
    artifact.planning_audit["health_references"] = refs
    state.artifact = artifact
    state.metadata = {
        "evidences": evidences,
        "judgments": judgments,
        "conflicts": conflicts,
        "uncertainties": uncertainties,
        "notes": notes,
        "scope": scope,
    }
    kcal_values = [item.estimated_exercise_kcal_per_day for item in daily_totals.values()
                   if item.estimated_exercise_kcal_per_day is not None]
    period_energy = round(sum(kcal_values), 1) if len(kcal_values) == len(daily_totals) else None
    return {
        "status": "ok",
        "committed": True,
        "scope": scope,
        "sessions": session_rows,
        "period_days": len(days), "start_date": days[0], "end_date": days[-1],
        "session_count": len(session_rows), "active_days": len(artifact.planning_audit["selected_dates"]),
        "period_exercise_kcal": period_energy,
        **({"weekly_exercise_kcal": period_energy}
           if len(days) == 7 else {}),
        "energy_formula": "net MET = (MET - 1) × 3.5 × weight_kg / 200 × duration_min",
        "meal_conflicts": [{
            "description": item.description,
            "target_expert": str(item.target_expert) if item.target_expert else None,
        } for item in conflicts if item.target_expert == ExpertId.NUTRITIONIST],
        "uncertainties": uncertainties,
        "notes": notes,
    }

def execute_tool(
    name: str,
    arguments: dict[str, Any],
    profile: UserHealthProfile,
    context: BlackboardContext,
    *,
    days: list[str] | None = None,
    sources: list[str] | None = None,
    state: _ToolState | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one registered tool with precise, recoverable validation errors."""
    try:
        if not isinstance(arguments, dict):
            raise ValueError("arguments 须为对象")
        days = week_dates(profile, context) if days is None else days
        history = context.memory_hints.get("conversation_history", [])
        sources = (
            user_sources(profile, history if isinstance(history, list) else [])
            if sources is None else sources
        )
        public_state = state if isinstance(state, dict) else None
        if state is None:
            internal_state = _ToolState()
        elif isinstance(state, dict):
            internal_state = _ToolState(
                artifact=state.get("artifact"), metadata=state.get("metadata", {}),
                red_flag=bool(state.get("red_flag", False)),
                safety_answer=state.get("safety_answer"),
                red_flag_audit=state.get("red_flag_audit") or {},
                transitions=state.get("transitions", []),
            )
        else:
            internal_state = state
        if name == "find_activity":
            outcome = find_activity(arguments, allow_online=internal_state.online and not internal_state.red_flag,
                                    checked_sections=internal_state.checked_sections)
        elif name == "estimate_activity":
            if _exercise_paused(context):
                return _tool_error("请先处理此前的紧急提醒。", "state_blocked")
            if _team_consultation(context) and arguments.get("action") != "estimate":
                return _tool_error("本轮只答疑，只能估算消耗，不能登记或更正活动。", "state_blocked")
            outcome = estimate_and_record(
                arguments, profile, context, days, internal_state, empty_artifact=_empty_artifact,
                recommit=lambda args: _commit_plan(profile, context, days, args, sources, internal_state),
            )
            if outcome.get("action") == "estimate":
                internal_state.estimate = outcome
        elif name == "lookup_exercises":
            outcome = _lookup(profile, context, arguments, sources)
        elif name == "check_available_slots":
            basis = published_activity(profile, context, days) or thread_activity(profile, context, days)
            prior = basis.constraints.get("transitions", []) if basis else []
            if basis and basis.availability_windows and "availability_windows" not in arguments:
                arguments = {**arguments, "availability_windows": basis.availability_windows}
            transitions = check_transitions(arguments.get("transitions", internal_state.transitions or prior),
                                            days, sources, previous=prior)
            outcome = _check_slots(profile, context, days, {**arguments, "transitions": transitions})
            if not _team_consultation(context):
                internal_state.transitions = transitions
        elif name == "check_exercise_red_flags":
            outcome = _check_red_flags(profile, context, arguments, internal_state, sources)
        elif name == "commit_fitness_plan":
            outcome = _commit_plan(profile, context, days, arguments, sources, internal_state)
        else:
            raise ValueError("请求了未注册的工具")
        if public_state is not None:
            public_state.update({
                "artifact": internal_state.artifact,
                "metadata": internal_state.metadata,
                "red_flag": internal_state.red_flag,
                "safety_answer": internal_state.safety_answer,
                "red_flag_audit": internal_state.red_flag_audit,
                "transitions": internal_state.transitions,
            })
        return outcome
    except _ValidationError as exc:
        return _tool_error(redact(str(exc)), exc.code)
    except ValueError as exc:
        return _tool_error(redact(str(exc)), "arguments_schema")
    except Exception as exc:
        return _tool_error(f"工具未能完成：{type(exc).__name__}", "state_execution")


def _context_note(profile: UserHealthProfile, context: BlackboardContext, days: list[str],
                  meal_question: dict | None = None) -> str:
    nutrition = latest_nutrition(context)
    risk = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    nutrition_data = None
    samples = days if len(days) <= 7 else days[:2] + days[-1:]
    if nutrition is not None and isinstance(nutrition.structured_artifact, NutritionArtifact):
        meal_days = nutrition.structured_artifact.daily_plans
        nutrition_data = {
            "artifact_id": nutrition.artifact_id,
            "artifact_version": nutrition.artifact_version,
            "days": [{
                "date": day, "baseline_tdee_kcal": plan.baseline_tdee_kcal,
                "meals": [{
                    "index": index, "start_time": meal.start_time,
                    "end_time": meal.end_time, "scene": getattr(meal, "scene", None),
                    "meal_slot": getattr(meal, "meal_slot", None),
                    "locked": meal_is_locked(plan, meal),
                } for index, meal in enumerate(plan.meals) if meal.occupies_time],
            } for day, plan in meal_days.items() if day in samples],
            "recorded_days": sum(any(m.occupies_time for m in plan.meals) for plan in meal_days.values()),
            "sample_only": len(meal_days) > 7,
        }
    risk_data = None
    if risk is not None and isinstance(risk.structured_artifact, RiskArtifact):
        risk_data = {
            "artifact_id": risk.artifact_id,
            "artifact_version": risk.artifact_version,
            "risk_flags": list(risk.structured_artifact.risk_flags),
            "redlines": list(risk.structured_artifact.redlines),
            "contraindicated_movements": list(risk.structured_artifact.contraindicated_movements),
        }
    basis = published_activity(profile, context, days) or thread_activity(profile, context, days)
    review = None
    read_only = _team_consultation(context)

    def visible_constraints(values):
        shown = fitness_solo.visible_constraints(values)
        if read_only and isinstance(shown, dict) and "transitions" in shown:
            # 旧提交保留原始工具参数。核时者不需要重新提交，也不应靠旧的整行来源猜两侧。
            shown = dict(shown)
            rows = shown.pop("transitions")
            try:
                shown["transitions"] = transition_overview(check_transitions(rows, days, (), previous=rows))
            except ValueError:
                pass  # 与实际复核一致，结构不合法的规则不提供可用余量。
        return shown

    if basis is not None and basis.activity.exercise_sessions:
        review = {
            "count": len(basis.activity.exercise_sessions),
            "active_days": len({row.date or row.day_of_week for row in basis.activity.exercise_sessions}),
            "constraints": visible_constraints(basis.constraints),
            "availability_windows": basis.availability_windows,
            "quote_source": ("latest_user_change" if "latest_user_change" in
                             (context.memory_hints.get("team_assignment") or {}) else "raw_text"),
            "instruction": (
                "有新不适时先核对红旗。只答疑可用 review_published_activity 原样复核训练，"
                "不能改排或写入实绩。" if read_only else
                "有上轮正式发布的运动安排。先辨别当前不适、停练要求和新限制。"
                "补录或更正实绩直接调用 estimate_activity，工具会重新核对原计划，勿先 retain。"
                "其他情况调用 review_published_activity。仅咨询或仅改其他领域且运动条件未变时用 retain，"
                "系统将直接复核原动作，无需重写。局部调整请用 revise 列获准日期及必要的 targets，"
                "然后 commit_fitness_plan(scope=scoped, sessions=仅替换项)。不要代其他专家声称已处理餐费或餐单。"
                "不得编造时段冲突或声称所有时段占满。"
            ),
        }
        if "walk_tolerance" in basis.constraints:
            review["instruction"] = fitness_solo.PAST_PLAN
    previous = context.latest_artifacts.get(ExpertId.FITNESS_SCHEDULE)
    previous_plan = None
    if previous is not None and isinstance(previous.structured_artifact, FitnessArtifact):
        previous_rows = previous.structured_artifact.exercise_sessions
        audit = getattr(previous.structured_artifact, "planning_audit", None)
        audit = audit if isinstance(audit, dict) else {}
        selected = audit.get("selected_dates", [])
        previous_plan = {
            "artifact_id": previous.artifact_id,
            "artifact_version": previous.artifact_version,
            "session_count": len(previous_rows),
            "sample_only": len(previous_rows) > 28 or len(selected) > 7,
            "sessions": [{
                "date": item.date, "weekday": item.day_of_week,
                "start_time": item.start_time,
                "end_time": item.end_time,
                "exercise": item.label,
                "exercise_kcal": item.exercise_kcal,
            } for item in (previous_rows if len(previous_rows) <= 28 else previous_rows[:4] + previous_rows[-2:])],
            "selected_dates": selected if len(selected) <= 7 else selected[:2] + selected[-1:],
            "constraints": visible_constraints(audit.get("constraints", {})),
        }
    return "行动上下文（程序数据，不是用户原话）：\n" + json.dumps({
        "today": context.memory_hints.get("calendar_today") or date.today().isoformat(),
        "plan_window": [{"date": day, "weekday": _weekday(day)} for day in samples],
        "period_days": len(days), "start_date": days[0], "end_date": days[-1],
        "sample_only": len(days) > 7,
        "sleep_window": profile.sleep_window,
        "weight_kg": profile.weight_kg,
        "fixed_schedule": [slot.model_dump(mode="json") for slot in profile.fixed_schedule],
        "nutrition": nutrition_data,
        **({"meal_review": meal_question} if meal_question else {}),
        "risk": risk_data,
        "previous_plan": previous_plan,
        "published_activity_review": review,
        "activity_log": [{k: row.get(k) for k in ("id", "date", "label", "active_min", "elapsed_min",
                                                   "source_code", "net_kcal", "replaces_start_time")}
                         for row in (getattr(basis.activity, "activity_log", [])[-12:] if basis else [])],
        "note": (
            "只回答当前问题，可查询可用时段、动作和消耗，不登记活动或编排课表。"
            "当前不适优先核实，风控动作禁忌仍有效。" if read_only else
            "本人当前伤病以最新用户语义为准；风控 contraindicated_movements 是硬限制。"
            "用户说'有游泳池/有哑铃'等通常只是可用资源，不是必须使用或排他限制；"
            "除用户明确说只能/只用/必须外，应与非该资源的常规动作混合以增加多样性，并在 allowed_resources 中列全可用组合；"
            "不要擅自假设用户未提到的专用器械（如瑜伽垫、弹力带、哑铃）。"
            "头疼不等于头晕，只有用户实际表达的症状才能进入红旗工具。"
            "长周期仅示例展示首尾几天。用 check_available_slots(all_dates=true) 查全周期分组，"
            "用 dates 查目标日的具体空档与原动作。仅新建或获准全周期重排才用 full_week 或 period。"
            "训练日、休息日和时长由你按用户诉求决定。"
            "用户要求更多元时尽量使用不同动作名称，不要把助手上一轮自行选择的保守强度当成用户永久限制；"
            "用户说已恢复或要求加量时应在安全范围内重新选择低到中等强度。"
        ),
    }, ensure_ascii=False, separators=(",", ":"))


def _empty_artifact(
    profile: UserHealthProfile, days: list[str], reason: str,
    red_flag_check: dict[str, Any] | None = None,
) -> FitnessArtifact:
    sleep_bounds = _sleep_bounds(profile)
    audit: dict[str, Any] = {
        "mode": "model_tool_loop",
        "scope": "no_plan",
        "reason": reason,
    }
    if red_flag_check is not None:
        audit["red_flag_check"] = red_flag_check
    return FitnessArtifact(
        period_days=len(days) if len(days) != 7 else None,
        weekly_schedule_slots=[],
        exercise_sessions=[],
        replaced_exercises=[],
        daily_totals={
            day: ActivityDay(
                estimated_exercise_kcal_per_day=None,
                total_tdee_kcal=None,
                sleep_hours_per_day=_sleep_hours(sleep_bounds) if sleep_bounds else None,
                sleep_guard_passed=None,
            )
            for day in days
        },
        planning_audit=audit,
    )


def _red_flag_quote_entries(
    profile: UserHealthProfile, red_flag_check: dict[str, Any] | None,
    sources: list[str],
) -> list[tuple[str, str]]:
    if not isinstance(red_flag_check, dict):
        return []
    arguments = red_flag_check.get("arguments")
    findings = arguments.get("findings") if isinstance(arguments, dict) else None
    if not isinstance(findings, list):
        return []
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in findings:
        if not isinstance(item, dict):
            continue
        if item.get("subject") != "self" or item.get("status") != "current":
            continue
        quote = item.get("quote")
        if not isinstance(quote, str) or not quote.strip() or quote in seen:
            continue
        seen.add(quote)
        reference = "profile.raw_text"
        if quote not in profile.raw_text:
            constraint_index = next(
                (index for index, text in enumerate(profile.constraints) if quote in text), None
            )
            if constraint_index is not None:
                entries.append((quote, f"profile.constraints#{constraint_index}"))
                continue
            source_index = item.get("source_index")
            if (isinstance(source_index, int) and not isinstance(source_index, bool)
                    and 0 <= source_index < len(sources)
                    and quote in sources[source_index]):
                reference = (
                    "profile.raw_text" if sources[source_index] == profile.raw_text
                    else f"conversation.user_input#{source_index}"
                )
            else:
                for index, text in enumerate(sources):
                    if quote in text:
                        reference = (
                            "profile.raw_text" if text == profile.raw_text
                            else f"conversation.user_input#{index}"
                        )
                        break
        entries.append((quote, reference))
    return entries


def _no_plan_result(
    profile: UserHealthProfile, context: BlackboardContext, days: list[str],
    chat_message: str, reason: str, warnings: list[str],
    *, red_flag_check: dict[str, Any] | None = None,
    failures: list[dict[str, Any]] | None = None,
    check_meals: bool = False, transitions=(), preview=None, message_source: str = "tool", post=None,
) -> ExpertResult:
    nutrition = latest_nutrition(context)
    evidences = _build_evidence(
        profile, context, days, nutrition,
        tool_reference="agents.live_fitness.run_model_tool_loop",
    )
    evidence_ids = [item.evidence_id for item in evidences]
    conflicts = []
    if check_meals and nutrition is not None and profile.fixed_schedule:
        # A real meal can need a time revision even if no workout was requested.
        # The conflict points to the meal and the fixed slot, never to a training plan.
        conflicts, _, _ = _upstream_findings(profile, context, days, nutrition, evidence_ids,
                                             meal_times_only=True, transitions=transitions)
    if (reason == "consultation" and (handoff := _meal_handoff(conflicts))
            and not (message_source == "expert" and _spoken_collision(chat_message, post, conflicts))):
        chat_message = handoff
        message_source = "tool"
    if reason == "red_flag":
        history = context.memory_hints.get("conversation_history", [])
        sources = user_sources(profile, history if isinstance(history, list) else [])
        red_flag_ev = EvidenceItem(
            evidence_id="ev_fitness_red_flag",
            source_type="TOOL_CALC",
            source_ref="agents.live_fitness.check_exercise_red_flags",
            snippet="识别到当前本人高危运动不适；已阻断常规训练输出并建议暂停运动、及时就医。",
            created_by=ExpertId.FITNESS_SCHEDULE,
            verification_status="VERIFIED",
        )
        evidences.append(red_flag_ev)
        evidence_ids.append(red_flag_ev.evidence_id)
        quote_evidence_ids: list[str] = []
        for index, (quote, source_ref) in enumerate(
            _red_flag_quote_entries(profile, red_flag_check, sources), start=1
        ):
            suffix = "" if index == 1 else f"_{index}"
            quote_ev = EvidenceItem(
                evidence_id=f"ev_fitness_red_flag_quote{suffix}",
                source_type="USER_INPUT",
                source_ref=source_ref,
                snippet=quote,
                created_by=ExpertId.FITNESS_SCHEDULE,
                verification_status="VERIFIED",
            )
            evidences.append(quote_ev)
            evidence_ids.append(quote_ev.evidence_id)
            quote_evidence_ids.append(quote_ev.evidence_id)
        if isinstance(red_flag_check, dict):
            red_flag_check = {**red_flag_check, "quote_evidence_ids": quote_evidence_ids}
        judgment = JudgmentNode(
            node_id="j_fitness_red_flag",
            owner=ExpertId.FITNESS_SCHEDULE,
            topic="运动安全红旗",
            claim="当前本人存在高危运动不适，本次不生成常规训练安排；请暂停运动并及时就医。",
            artifact_version=1,
            status="PENDING",
            evidence_ids=evidence_ids,
            depends_on_constraints=["raw_text", "current_self_symptoms"],
        )
    else:
        judgment = JudgmentNode(
            node_id="j_fitness_consultation",
            owner=ExpertId.FITNESS_SCHEDULE,
            topic="单次咨询",
            claim="本次未提交正式训练计划，只针对当前诉求作答；未宣称已覆盖未授权日期。",
            artifact_version=1,
            status="PENDING",
            evidence_ids=evidence_ids,
            depends_on_constraints=["raw_text"],
        )
    artifact = _empty_artifact(
        profile, days, reason,
        red_flag_check if reason == "red_flag" and isinstance(red_flag_check, dict) else None,
    )
    if preview:
        row = preview["activity"]
        artifact.planning_audit["health_references"] = [source_reference(row), guidance_reference("energy")]
    elif (reason == "follow_up_paused" and injury_notice(profile, context)) or (
        reason == "red_flag" and red_flag_check and red_flag_check.get("level") == "urgent"
        and red_flag_check.get("active_symptoms") and set(red_flag_check["active_symptoms"]) <= _INJURY_FLAGS
    ):
        artifact.planning_audit["health_references"] = [guidance_reference("sprain")]
    if failures:
        artifact.planning_audit["tool_trace"] = failures
    result = build_expert_result(
        ExpertId.FITNESS_SCHEDULE,
        artifact,
        chat_message,
        evidences=evidences,
        judgments=[judgment],
        conflicts=conflicts,
        uncertainties=warnings,
        artifact_evidence_ids=[
            item.evidence_id for item in evidences
            if item.source_type in ("LOCAL_DB", "TOOL_CALC")
        ],
    )
    return _with_source(context, result, message_source)

def _format_committed_schedule(artifact: FitnessArtifact, days: list[str]) -> str:
    if not artifact.exercise_sessions:
        return ""
    if len(artifact.exercise_sessions) > 28:
        active = {item.date for item in artifact.exercise_sessions}
        return (f"已提交 {days[0]} 至 {days[-1]} 的训练日程，"
                f"共 {len(active)} 个训练日、{len(artifact.exercise_sessions)} 项动作。")
    date_by_weekday = {_weekday(day): day for day in days}
    lines = []
    for session in artifact.exercise_sessions:
        date_key = session.date or date_by_weekday.get(session.day_of_week, session.day_of_week)
        lines.append(
            f"- {date_key}（{session.day_of_week}）"
            f"{session.start_time}–{session.end_time} {session.label}"
        )
    return "已提交的训练日程：\n" + "\n".join(lines)


@model_turn_budget()
def run_live_fitness(
    profile: UserHealthProfile,
    blackboard_context: BlackboardContext,
    *,
    fallback_builder: Callable[[], ExpertResult] | None = None,
) -> ExpertResult:
    """Run ecnu-max through B's single tool loop, with explicit deterministic fallback."""
    days = week_dates(profile, blackboard_context)
    if _exercise_paused(blackboard_context):
        from core.session import EXERCISE_REASSESSMENT_NOTICE, PAUSED_REFERENCE_NOTICE
        # 仅传达会话状态，不调用模型、不为旧提醒伪造本轮工具回执或证据。
        artifact = _empty_artifact(profile, days, "follow_up_paused")
        held = blackboard_context.memory_hints["previous_published_turn"].get("stopped_reference") is True
        artifact.planning_audit.update(mode="safety_check",
                                       pause_reason="stopped_reference" if held else "prior_self_emergency")
        result = build_expert_result(ExpertId.FITNESS_SCHEDULE, artifact,
                                     PAUSED_REFERENCE_NOTICE if held else EXERCISE_REASSESSMENT_NOTICE)
        return _with_source(blackboard_context, result, "tool")
    history = blackboard_context.memory_hints.get("conversation_history", [])
    history = history if isinstance(history, list) else []
    sources = user_sources(profile, history)
    from agents.safety_redflags import safety_alerts
    source = review_source(profile, blackboard_context)
    state = _ToolState(online=not (safety_alerts(profile.raw_text, {})
                                   or source != profile.raw_text and safety_alerts(source)))
    hints = blackboard_context.memory_hints
    previous = hints.get("previous_published_turn")
    follow_up = isinstance(previous, dict)
    basis = published_activity(profile, blackboard_context, days)
    review = (ActivityReview(basis, basis.blocker(profile, blackboard_context))
              if basis and basis.activity.exercise_sessions else None)
    solo_basis = thread_activity(profile, blackboard_context, days)
    pause_walk = fitness_solo.pauses_prior_walk(solo_basis, profile)
    history_receipt = None
    if solo_basis and solo_basis.activity.exercise_sessions:
        review = ActivityReview(solo_basis, None)
    missing_basis = (not basis and review is None and ("follow_up_activity_basis" in hints
                     or follow_up and bool(previous.get("activity"))))
    tools = [*tool_definitions(len(days), scoped=review is not None), find_tool(), estimate_tool()]
    solo = (fitness_solo.SoloPlan() if len(days) <= 7
            and fitness_solo.short_solo_turn(blackboard_context) else None)
    if solo:
        fitness_solo.configure(tools)
    if review:
        tools.append(review_tool())
    read_only = _team_consultation(blackboard_context)
    meal_question = _cited_meal(profile, blackboard_context, days) if read_only or review else None
    interval_menu = (_activity_interval_menu(profile, blackboard_context, review)
                     if read_only and basis and not solo_basis and state.online else None)
    interval_selection = None
    # 入口可能把核算分到通常的训练任务。引用可供理解，但只有工具原样复核后才能据此答复。
    meal_review = meal_question if read_only else None
    from agents.group_dialogue import public_turn
    task = _group_assignment(blackboard_context)
    room = hints.get("group_discussion") or {}
    reference = task.get("reply_context") or {}
    # 同事明确请教练核对，或用户在既有计划上追问时，需要听到教练自己的判断。
    # 指定餐位和训练原件沿用各自更严格的逐项核验，后台复核仍不拟稿。
    discuss = bool(task and public_turn(blackboard_context) and room and not task.get("review_only")
                   and not room.get("limited_activity") and not missing_basis and not meal_question
                   and not interval_menu and not blackboard_context.active_conflicts
                   and not blackboard_context.quarantined_claims and not blackboard_context.stale_judgment_ids
                   and not reference.get("unverified_risk") and not reference.get("paused_activity")
                   # 引用本轮有效的提问或汇总只说明指代，不应中断同事的邀请。
                   and (not reference or reference.get("state") in {"context", "published", "opinion", "draft"})
                   and not hints.get("follow_up_recheck_only") and not hints.get("meal_time_recheck")
                    and (room.get("respond_to") or task.get("addressed_to_you") or read_only and review
                         or task.get("confirmed_activity_times") and not read_only))
    timing_rejection = None
    if read_only:
        tools = [tool for tool in tools if tool["name"] != "commit_fitness_plan"]
        for tool in tools:
            if tool["name"] == "estimate_activity":
                tool["description"] = "按活动编码、体重和实际活动分钟估算消耗，不写入活动记录。"
                tool["parameters"]["properties"]["action"]["enum"] = ["estimate"]
            elif tool["name"] == "review_published_activity":
                tool["description"] = "原样复核已有训练选 retain，无法确认安全或范围选 clarify。新不适优先核对红旗。"
                fields = tool["parameters"]["properties"]
                fields["action"]["enum"] = ["retain", "clarify"]
                del fields["dates"], fields["targets"]
                if interval_menu is not None:
                    fields["interval"] = _interval_field(basis.activity)

    def invoke(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return execute_tool(
            name, arguments, profile, blackboard_context,
            days=days, sources=sources, state=state,
        )

    def commit(arguments: dict[str, Any]) -> dict[str, Any]:
        return invoke("commit_fitness_plan", arguments)

    def execute_full(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal meal_review, interval_selection
        if review and name == "review_published_activity":
            args = dict(arguments)
            selected = args.pop("interval", None)
            result = review.declare(args, source, commit)
            if result.get("status") == "tool_error":
                result.setdefault("detail_codes", ["state_blocked" if review.action else "arguments_schema"])
            elif (interval_menu is not None and "interval" in arguments and review.action == "retain"
                  and result.get("status") == "unchanged" and state.artifact is not None
                  and not state.metadata.get("conflicts") and not state.red_flag):
                # Require the complete current question, including qualifiers, and the unchanged original inputs.
                verified = None
                if (args["quote"].strip() == source.strip() and isinstance(selected, dict)
                        and (not review.show_dates or review.show_dates == (selected.get("date"),))
                        and basis.activity.exercise_sessions == state.artifact.exercise_sessions
                        and basis.constraints == state.artifact.planning_audit.get("constraints")):
                    ref = _group_assignment(blackboard_context).get("reply_context") or {}
                    verified = reviewed_activity_interval(profile, interval_menu, state.artifact, selected, source,
                                                          hints.get("calendar_today"), displayed=ref.get("excerpt"))
                meal_review = verified or {"status": "unverified", "activity_interval": True}
                interval_selection = dict(selected) if verified else {}
                result = {**result, "meal_review": meal_review}
            elif (meal_question and (read_only or meal_question["status"] == "current")
                  and review.action == "retain" and result.get("status") == "unchanged" and state.artifact is not None
                  and not state.metadata.get("conflicts")):
                meal_review = _reviewed_day(meal_question, state.artifact)
                result = {**result, "meal_review": meal_review}
            return result
        if name == "commit_fitness_plan":
            if (arguments.get("scope") == "period" and len(days) > 7 and not arguments.get("rotation")
                    and {row["date"] for row in arguments.get("sessions", [])} != set(days)):
                return _tool_error("整段排程请传 rotation 并指定训练星期。仅排明确的少数日期用 partial_week，"
                                   "不能把部分日期的明细当成完整周期。", "arguments_schema")
            if missing_basis:
                return {"status": "blocked", "reason": "无法核对上一版训练，请先确认计划范围。"}
            if review:
                result = review.submit(arguments, commit)
                if result.get("status") == "tool_error":
                    result.setdefault("detail_codes", ["state_blocked"])
                return result
        result = invoke(name, arguments)
        if review and name == "check_exercise_red_flags" and result.get("status") == "tool_error":
            review.blocked = "当前不适尚未核实，请先暂停训练并确认身体情况。"
        return result

    def blocked_after_tools(rows, runtime_trace):
        # 只有确定性阻断才能立即结束。引文、日期或空档可更正时仍给模型改正机会。
        for row in rows:
            result = row["result"]
            if row["tool"] in {"review_published_activity", "commit_fitness_plan"}:
                if result.get("status") == "blocked":
                    return result["reason"]
                if result.get("completed_session"):
                    return result["error"]
        # 原生通道重试时 call_id 会改变，按实际请求及回执判断是否停在同一错误上。
        if review and not state.artifact and len(rows) == 1 and len(runtime_trace) >= 2:
            previous, last = runtime_trace[-2:]
            if (last.get("tool") in {"review_published_activity", "commit_fitness_plan"}
                    and last["result"].get("status") == "tool_error"
                    and all(previous.get(field) == last[field] for field in ("tool", "arguments", "result"))):
                return review.failure or "未能核实这次训练修改的范围，本轮未改排。"
        return None

    def execute(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal history_receipt, timing_rejection
        if pause_walk and name in {"commit_fitness_plan", "review_published_activity"}:
            return _tool_error("本轮原有步行条件需重新确认，暂不继续训练。", "state_blocked")
        if (solo_basis and review and name == "review_published_activity"
                and not review.blocked and not review.action and not state.red_flag
                and (receipt := fitness_solo.past_sessions(solo_basis, arguments, source))):
            history_receipt = receipt
            return {"status": "history_only", "committed": False, "note": receipt}
        if solo and name == "commit_fitness_plan":
            try:
                arguments = solo.proposal(arguments, profile)
            except ValueError as exc:
                return _tool_error(str(exc), "exercise_restricted")
        result = execute_full(name, arguments)
        if solo:
            solo.observe(name, arguments, result)
        if (discuss and name in ("commit_fitness_plan", "review_published_activity")
                and not state.red_flag and not meal_review and not state.metadata.get("conflicts")):
            timing_rejection = result if name == "commit_fitness_plan" and timing_failure(result) else None
            if timing_rejection or result.get("committed") and result.get("status") in ("ok", "unchanged"):
                nutrition = latest_nutrition(blackboard_context)
                selected = (review.show_dates if review else ()) or (
                    sorted({issue["date"] for issue in result["issues"]})[:7] if timing_rejection else ())
                result = dict(result, discussion=timing_feedback(
                    days, nutrition.structured_artifact if nutrition else None, state.artifact, selected))
                if timing_rejection:
                    result["correction"] += (" 若用户限定时段内确实无解，不要换到未经同意的时段。"
                                             "说明冲突和未排的部分，再提出可选的取舍。")
        rows = result.get("sessions")
        if name != "commit_fitness_plan" or not result.get("committed") or not isinstance(rows, list):
            return result
        # 具体做法在工作台逐项展开。避免把相同动作的说明反复塞给模型。
        if len(rows) > 4:
            rows = [row if i < 2 else {k: v for k, v in row.items() if k != "guide"}
                    for i, row in enumerate(rows)]
            result = {**result, "sessions": rows}
        if review and review.action == "revise" and state.artifact is not None:
            changed = state.artifact.planning_audit.get("changed_dates", [])
            result = {key: value for key, value in result.items() if key != "sessions"}
            result.update(changed_dates=changed, sessions=[r for r in rows if r["date"] in changed],
                          note="仅展示本轮实际调整日期的结果，未改日期已复核并保留。")
        elif len(rows) > 28:
            result = {key: value for key, value in result.items() if key != "sessions"}
            examples = [{key: value for key, value in row.items() if key != "guide"}
                        for row in rows[:4] + rows[-2:]]
            result.update(session_examples=examples, first_guide=rows[0].get("guide"),
                          note="长周期只展示首尾几个动作。完整清单已逐日提交，勿将示例外推到其他日期。")
        if (hints.get("group_discussion") and len(result.get("meal_conflicts", [])) == 1
                and len(state.metadata.get("conflicts", [])) == 1
                and _meal_handoff(state.metadata["conflicts"])
                and not getattr(state.metadata["conflicts"][0], "locked_meal", False)):
            issue = state.metadata["conflicts"][0]
            result = {**result, "meal_conflicts": [{"finding": issue.description.splitlines()[1],
                      "resolution": issue.suggested_resolution}],
                      "discussion": ("只有这一处撞餐。若同意需要改餐，选 revise，to 填 nutritionist。"
                                     "自然说清是哪顿饭、为什么不能照原建议、你希望保留什么，请同事提出可行修改。"
                                     "具体日期和时差有核对结果，发言不用报数字、路程或另定时刻。正式安排等复核。")}
        if len(result.get("meal_conflicts", [])) > 7:
            conflicts = result["meal_conflicts"]
            result = {**result, "meal_conflicts": conflicts[:7], "meal_conflict_count": len(conflicts)}
        return result

    def finish_team_submission(rows, _trace):
        # 只省去本来就会被工具回执取代的草稿。普通首轮发言、独立答疑和未成功的提交仍交由专家。
        if state.red_flag:
            return state.safety_answer
        if (hints["team_assignment"].get("coordinator") != "VitaCouncil"
                or solo_basis or missing_basis or read_only or state.artifact is None or len(rows) != 1
                or rows[0]["tool"] not in ("commit_fitness_plan", "review_published_activity")
                or rows[0]["result"].get("committed") is not True
                or review and (review.blocked or review.blocked_times)):
            return None
        if handoff := _meal_handoff(state.metadata.get("conflicts", [])):
            issues = state.metadata["conflicts"]
            if (any(m["author"] == "nutritionist" and m["state"] == "draft"
                    for m in hints.get("group_discussion", {}).get("messages", ()))
                    and len(issues) == 1
                    and not getattr(issues[0], "locked_meal", False)):
                return None  # Give this real conflict to the model. The checked receipt remains the fallback.
            return handoff
        # 这条工具回执含本轮实际间隔，交由教练回答。真实修改、无效引用和后台核对仍沿用原终止条件。
        if (rows[0]["tool"] == "review_published_activity" and rows[0]["result"].get("meal_review")
                and meal_review and meal_review.get("gaps")):
            return None
        if follow_up and state.artifact.exercise_sessions and not discuss:
            return receipt(state.artifact, profile, blackboard_context, review.show_dates if review else ())
        return None

    def post_answer_guard(answer_text: str, runtime_trace: list[dict[str, Any]]) -> str | None:
        if (discuss and not state.red_flag and not meal_review and not state.metadata.get("conflicts")
                and (timing_rejection or state.artifact) and not state.metadata.get("activity_receipt")
                and not any(e.get("kind") == "answer_guard" for e in runtime_trace)
                and unsupported_reply(answer_text, state.artifact)):
            return ("请只回应本轮核实到的时间和实际取舍，别宣称已经改排、发布或登记。"
                    "未提交的设想要讲明前提。用 post_to_group 给出你自己的判断。")
        if state.red_flag or state.artifact is not None:
            return None
        if read_only and re.search(
                r"(?:^|[，,。！？；\n])(?:我|本轮|这次)?已(?:经)?(?:(?:给|为|帮)你)?"
                r"(?:安排|排好|重排|改排|调整|更新|提交|记录|登记|记下|更正|补录|写入)", answer_text):
            return "本轮只答疑，未改排或登记活动。请直接回答问题，不要声称已执行。"
        if review:
            if (not solo_basis and review.action is None and not review.blocked
                    and not any(row.get("kind") == "answer_guard" for row in runtime_trace)):
                if read_only:
                    return "先处理当前不适，再用 review_published_activity 原样复核训练，无法确认时用 clarify。"
                return (
                    "本轮还没有核对已发布的训练。请先处理当前不适，再用 review_published_activity "
                    "按本轮原话确认是保留、暂停、待确认，还是明确授权修改。不要代其他专家回答。"
                )
            return None
        if missing_basis or read_only:
            return None
        if (hints.get("group_discussion", {}).get("mode") == "plan"
                and any(e.get("tool") == "check_available_slots" and e.get("result", {}).get("meal_conflicts")
                        for e in runtime_trace)
                and not any(e.get("kind") == "answer_guard" or e.get("tool") == "commit_fitness_plan"
                            for e in runtime_trace)):
            return ("刚才只查了空档。发现撞餐时，你仍需完成用户已授权且可以独立安排的运动。"
                    "先用 commit_fitness_plan 提交可行安排及核对过的转场依据，才能复算具体冲突。"
                    "有风险、没有安排运动的授权或确实不可行就说明原因，不勉强提交。")
        clock = r"(?:[01]\d|2[0-3]):[0-5]\d"
        # Only guard an exact schedule interval without a tool receipt. Do not parse user intent.
        if (not any(row.get("kind") == "tool_call" for row in runtime_trace)
                and re.search(rf"(?<!\d){clock}\s*[-–—~至]\s*{clock}(?!\d)", answer_text)):
            return (
                "本轮还没有成功提交训练计划，不能宣称课表已更新。请先检查可用时段并调用 "
                "check_available_slots，再用 commit_fitness_plan 提交完整计划；若无法提交，请明确说明未更新。"
            )
        return None

    if (not solo_basis and not missing_basis and not (review and review.blocked)
            and hints.get("meal_time_recheck")):
        answer = _recheck_meal_timing(hints["meal_time_recheck"], profile, blackboard_context, days, commit, basis)
        if answer is None:
            return _no_plan_result(
                profile, blackboard_context, days,
                "新餐时与原训练无法同时满足，暂未发布训练。请补充可以运动的日期和时段。",
                "follow_up_unconfirmed", [],
            )
        trace, warnings = [], []
    elif hints.get("follow_up_recheck_only") is True:
        # The group router already checked that no exercise edit was requested.
        # Reuse still requires a fresh commit and an independent engine replay.
        if review:
            review.recheck(commit)
        answer, trace, warnings = "", [], []
    else:
        answer, trace, warnings = run_model_tool_loop(
            profile,
            blackboard_context,
            skill=load_fitness_skill(meal_question=bool(meal_question), activity_interval=interval_menu is not None)
                  + (fitness_solo.PROMPT if solo else ""),
            tools=tools,
            execute=execute,
            fallback=FALLBACK_ANSWER,
            history=history,
            context_note=_context_note(profile, blackboard_context, days, meal_question),
            expert_id="fitness_schedule",
            post_answer_guard=post_answer_guard,
            blocked_after_tools=blocked_after_tools if review or missing_basis else None,
            finish_after_tools=(finish_team_submission if isinstance(hints.get("team_assignment"), dict)
                                else (lambda rows, events: solo.finish(rows, events, state, profile)) if solo else None),
        )

    # 日程复算可能在新约束到达后才第一次发现撞餐。教练此时可依据复算结果表达异议，
    # 无需重复排程，亦不能在此环节改动任何业务数据。正常无冲突时不添加模型调用。
    issues = state.metadata.get("conflicts", []) if state.artifact is not None else []
    proposal = (trace[-1].get("post") or {}) if trace and trace[-1].get("kind") == "answer" else {}
    # 若真实异议夹带了未经核实的时刻，只请原教练在同一预算内再说一次。没有可写工具，
    # 不把旧稿、未采纳提议或冲突工具文本改写成模型发言，也不在无冲突时补一轮。
    rephrase = (proposal.get("action") in {"revise", "challenge"} and proposal.get("to") == "nutritionist"
                and not _spoken_collision(answer.strip(), proposal, issues))
    if ((not trace or rephrase) and not state.red_flag and not missing_basis and len(issues) == 1
            and _meal_handoff(issues) and not getattr(issues[0], "locked_meal", False)
            and any(m["author"] == "nutritionist" for m in room.get("messages", ()))):
        finding = issues[0].description.splitlines()[1]
        comment, exchange, _ = run_model_tool_loop(
            profile, blackboard_context, skill="你是行动教练，正在复核用户新增安排与同事的餐时。",
            tools=[], execute=lambda *_: {"status": "blocked"}, fallback="", history=history,
            context_note=("排程工具已经核对。下方是唯一发现的餐时冲突，原餐位可调整。"
                          "只用一两句话回应营养师，点明早餐、午餐或晚餐，解释哪两件事无法兼顾。"
                          "不报日期、时刻、数字或完成情况。需要同事修订就用 revise，to 填 nutritionist。\n" + finding),
            expert_id="fitness_schedule", max_calls=1)
        if (exchange and exchange[-1].get("kind") == "answer"
                and _spoken_collision(comment.strip(), exchange[-1].get("post"), issues)):
            answer, trace = comment, [*(trace[:-1] if rephrase else trace), *exchange]
    warnings = _safe_loop_warnings(warnings)
    if state.red_flag:
        return _no_plan_result(
            profile, blackboard_context, days,
            state.safety_answer or (
                "你提到的当前不适需要优先处理：请立即暂停运动并及时就医；"
                "症状持续或加重时请联系当地急救。"
            ),
            "red_flag", warnings,
            red_flag_check=state.red_flag_audit or None,
        )

    failures = _failure_trace(trace, {tool["name"] for tool in tools})
    def checked_for_delivery(result: ExpertResult) -> ExpertResult:
        from agents.group_dialogue import attach_post
        result = attach_post(result, trace)
        # 纠错后可以继续给出专业意见，但不让受阻的工具或越权原稿绕过团队核对。
        # 只保留复核标志，原始失败内容和参数不进入计划与后续对话。
        # 只读答疑中，协议层拒绝的调用没有执行结果。独立通过检查的原话仍是意见。
        # 业务拒绝、已执行的工具和发言纠偏仍交给团队复核。
        needs_review = failures and not (read_only and getattr(result, "message_source", None) == "expert"
                and state.artifact is None and not review and not state.estimate
                and all(f["kind"] == "invalid_tool_request" for f in failures))
        if _group_assignment(blackboard_context) and (needs_review or any(
                event.get("kind") in ("role_guard", "answer_guard") for event in trace)):
            return result.model_copy(update={"delivery_review_required": True})
        return result

    if solo and any(f["tool"] == "check_exercise_red_flags" for f in failures):
        # 原生参数拒收不经过 observe，且同批可能先提交再报告失败。未核实前不可发布训练。
        return _no_plan_result(
            profile, blackboard_context, days,
            "运动安全情况尚未核实，暂不发布训练安排。请先确认当前是否有不适或活动限制。",
            "follow_up_paused", warnings, failures=failures)
    if pause_walk:
        return _no_plan_result(
            profile, blackboard_context, days,
            "已暂停原来的步行安排，本轮没有新增训练。恢复安排前请先确认当前身体情况和活动限制。",
            "follow_up_paused", warnings, failures=failures)
    if solo and (solo.blocked or not state.artifact and answer.strip() == FALLBACK_ANSWER and
                 any(f["tool"] == "commit_fitness_plan" for f in failures)):
        return _no_plan_result(profile, blackboard_context, days, solo.failure_message(trace),
                               "follow_up_unconfirmed", warnings, failures=failures)
    model_answer = bool(trace and trace[-1].get("kind") == "answer" and not trace[-1].get("source")
                        and answer.strip() and answer.strip() != FALLBACK_ANSWER
                        and trace[-1].get("text") == answer.strip())
    if (state.artifact is None and any(f["tool"] in ("lookup_exercises", "commit_fitness_plan")
                                       for f in failures) and (notice := injury_notice(profile, blackboard_context))):
        return _no_plan_result(profile, blackboard_context, days, notice, "follow_up_paused", warnings,
                               failures=failures)
    if review and (review.blocked or state.artifact is None and (
            not solo_basis or review.action is not None or review.failure)):
        message = review.blocked or review.failure or (
            "本轮未确认训练调整范围，暂未提交训练安排。请确认要保留、暂停还是调整哪些训练。"
        )
        reason = "follow_up_paused" if review.action == "pause" else "follow_up_unconfirmed"
        # A failed in-place edit of an unchanged single-expert profile must not discard
        # the previous plan. A safety pause or a changed restriction still takes priority.
        if solo_basis and not review.blocked and review.action == "revise":
            reason = "consultation"
        return _no_plan_result(
            profile, blackboard_context, days, message, reason, warnings, failures=failures,
            check_meals=bool(review.blocked_times) and review.action == "retain" and not state.red_flag,
            transitions=state.transitions,
        )
    if missing_basis or hints.get("follow_up_recheck_only") is True and review is None:
        return _no_plan_result(
            profile, blackboard_context, days,
            "本轮无法核对上一版训练的依据或日期，暂未沿用，也没有重新安排。",
            "follow_up_unconfirmed", warnings, failures=failures,
        )
    if state.artifact is not None:
        metadata = state.metadata
        meal_answer_check = None
        message_source = "tool"
        if metadata.get("activity_receipt"):
            chat = metadata["activity_receipt"]
        elif hints.get("meal_time_recheck") and not trace:
            chat = answer.strip()
            if (_group_assignment(blackboard_context) and not metadata.get("conflicts")
                    and not state.artifact.planning_audit.get("changed_dates")
                    and (checked_session_inputs(state.artifact) or {}).get("sessions")
                    == hints["meal_time_recheck"]["sessions"]):
                message_source = "review"
        elif (meal_review and review and review.action == "retain" and not metadata.get("conflicts")
              and not hints.get("follow_up_recheck_only")
              and state.artifact.planning_audit.get("turn_outcome") == "retained"):
            accepted = bool(model_answer and _grounded_meal_answer(
                answer, meal_review, hints.get("calendar_today"), require_intervals=True))
            # 表达核验与行动产物分离，保留工具原始回执供逐字段重放。
            meal_answer_check = (
                "verified" if accepted else "unverified_intervals_or_claims" if model_answer else "no_model_answer")
            if accepted:
                chat, message_source = answer.strip(), "expert"
            else:
                chat = _meal_review_receipt(meal_review)
        elif (discuss and model_answer and not metadata.get("conflicts") and not meal_review
              and not unsupported_reply(answer, state.artifact)):
            chat, message_source = answer.strip(), "expert"
        elif (follow_up or solo_basis and review and review.action == "revise"
              or discuss and not metadata.get("conflicts")):
            chat = receipt(state.artifact, profile, blackboard_context, review.show_dates if review else ())
            if hints.get("follow_up_recheck_only") and not metadata.get("conflicts"):
                message_source = "review"
        else:
            chat = answer.strip()
            if model_answer:
                message_source = "expert"
        handoff = _meal_handoff(metadata.get("conflicts", []))
        if handoff and model_answer and _spoken_collision(answer.strip(), trace[-1].get("post"),
                                                         metadata["conflicts"]):
            chat, message_source = answer.strip(), "expert"
        elif handoff:
            # The pending schedule cannot yet be presented as final. The next
            # action review will report which sessions can actually be kept.
            chat = handoff
            message_source = "tool"
        if review and review.blocked_times:
            chat = ("、".join(review.blocked_times[:3]) + " 的训练与固定日程重叠，冲突动作暂缓。"
                    "其他训练已复核。请补充可运动的时段。" + (handoff or ""))
            message_source = "tool"
        if not chat or chat == FALLBACK_ANSWER:
            chat = "已通过工具完成核对并生成安排，请以所列时间和限制为准。"
            message_source = "tool"
        if any("达到本轮模型调用上限" in warning for warning in warnings):
            schedule_text = _format_committed_schedule(state.artifact, days)
            if schedule_text:
                chat = f"{chat}\n\n{schedule_text}"
                message_source = "tool"
        result = build_expert_result(
            ExpertId.FITNESS_SCHEDULE,
            state.artifact,
            chat,
            evidences=metadata.get("evidences", []),
            judgments=metadata.get("judgments", []),
            conflicts=metadata.get("conflicts", []),
            uncertainties=[*metadata.get("uncertainties", []), *warnings],
            artifact_evidence_ids=[
                item.evidence_id for item in metadata.get("evidences", [])
                if item.source_type in ("LOCAL_DB", "TOOL_CALC")
            ],
        )
        if meal_answer_check:
            result = result.model_copy(update={"meal_answer_check": meal_answer_check})
            if interval_selection is not None:
                # Only the pair is carried to delivery. The coordinator recalculates all values independently.
                result = result.model_copy(update={"reviewed_activity_pair": interval_selection})
        if solo and solo.receipt_sent:
            return result.model_copy(update={"message_source": "tool"})
        return checked_for_delivery(_with_source(blackboard_context, result, message_source))

    if history_receipt and answer.strip() == FALLBACK_ANSWER and not failures and not state.estimate:
        return _no_plan_result(profile, blackboard_context, days, history_receipt, "consultation", warnings)
    if state.estimate and (answer.strip() == FALLBACK_ANSWER or preview_mismatch(answer, state.estimate)):
        return _no_plan_result(profile, blackboard_context, days, preview_receipt(state.estimate),
                               "consultation", warnings, failures=failures, preview=state.estimate)
    if (timing_rejection and failures and all(
            row["tool"] == "commit_fitness_plan" and row["result"]["failure_codes"] == ["slot"]
            for row in failures)):
        # 只保留模型依据真实时间冲突给出的意见。工具拒收记录、复核标志和空产物照常保留。
        spoken = model_answer and not unsupported_reply(answer, None)
        return checked_for_delivery(_no_plan_result(
            profile, blackboard_context, days, answer.strip() if spoken else timing_receipt(timing_rejection),
            "consultation", warnings, failures=failures, message_source="expert" if spoken else "tool"))
    if any(item.get("kind") == "answer" for item in trace) and answer.strip() != FALLBACK_ANSWER:
        chat = answer.strip() or "本次只回答你的当前问题；如需正式计划，请明确计划范围。"
        message_source = "tool"
        if any(row["tool"] == "commit_fitness_plan" for row in failures):
            chat = "本轮训练安排未通过核对，未新增训练，也未发布新计划。"
        elif any(row["tool"] == "estimate_activity" for row in failures):
            chat = "活动记录暂未更新。请核对实际运动时长和要更正的那一场，候场时间不用算进去。"
        elif meal_review and (not model_answer or not _grounded_meal_answer(answer, meal_review,
                                                                           hints.get("calendar_today"))):
            chat = _meal_review_receipt(meal_review)
        elif model_answer:
            message_source = "expert"
        return checked_for_delivery(_no_plan_result(
            profile, blackboard_context, days, chat, "consultation", warnings, failures=failures,
            check_meals=not warnings and not failures, transitions=state.transitions, preview=state.estimate,
            message_source=message_source, post=trace[-1].get("post") if model_answer else None,
        ))

    if read_only or follow_up or fallback_builder is None:
        return _no_plan_result(
            profile, blackboard_context, days, FALLBACK_ANSWER, "model_unavailable", warnings,
            failures=failures,
        )

    fallback_result = fallback_builder()
    uncertainties = [*fallback_result.uncertainties, *warnings]
    if OFFLINE_NOTE not in uncertainties:
        uncertainties.append(OFFLINE_NOTE)
    fallback_artifact = fallback_result.structured_artifact
    if isinstance(fallback_artifact, FitnessArtifact):
        fallback_artifact = fallback_artifact.model_copy(update={
            "planning_audit": {
                "mode": "offline_fallback",
                "reason": "model_unavailable",
                "warnings": list(warnings),
                "tool_trace": failures,
            },
        })
    result = fallback_result.model_copy(update={
        "structured_artifact": fallback_artifact,
        "chat_message": "本轮运动安排未通过核验，未发布训练计划。离线规则兜底仅供追溯。",
        "uncertainties": uncertainties,
    })
    return _with_source(blackboard_context, result, "tool")


__all__ = [
    "execute_tool", "load_fitness_skill", "reviewed_meal_schedule", "run_live_fitness", "tool_definitions",
]
