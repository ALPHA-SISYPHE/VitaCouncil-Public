"""Risk expert's live model/tool loop and deterministic clinical checks."""

from __future__ import annotations

import math
import re
import json
from unicodedata import normalize
from decimal import Decimal
from hashlib import sha256
from typing import Any

from agents.safety_redflags import is_immediate_alert, resolve_safety_alerts, safety_alerts
from agents.live_runtime import WITHHELD_NOTICE, run_model_tool_loop, validate_tool_arguments
from agents.group_dialogue import with_source
from agents.medical_common import (evidence, result_id, quote_is_grounded, source_numbers, user_sources,
                                   field_source_state, input_profile_snapshot)
from agents.conversation.skill_loader import load_skill
from core.artifacts import build_expert_result, current_artifact_id
from core.schemas import (BlackboardContext, ConflictCode, ConflictSignal, EvidenceItem, ExpertId,
                          HealthFlag, RiskArtifact, UserHealthProfile)
from tools.planning_review import TOOL as PLANNING, check_scope, receipt as scope_receipt, review_claim
from tools.report_text import contains_identifier, parse_confirmed_row, report_changes, report_sources, without_report_rows
from tools.care_directory import matching_city
from core.report_state import effective_report_rows
from tools.health_report import (LAB_DOMAINS as _LAB_DOMAINS, lab_domain, lab_retry_fields, matches_lab_display,
                                 relocate_observation, replaced_domains as _replaced_domains, report_transition,
                                 visit_receipt, visit_sources)
from tools.risk_data import RiskObservation, canonical_unit, convert_value, load_knowledge
from tools.health_references import (
    execute_reference_tool, reference_metadata, reference_session, reference_tool_definitions,
)


_UNIT_TOKEN = re.compile(r"(?<![A-Za-zμµ])(?:[A-Za-zμµ]+\s*/\s*[A-Za-z]+|mmHg|kPa)(?![A-Za-z])", re.I)
_DOMAIN_FLAGS = {"uric_acid": "HIGH_URIC_ACID", "glucose": "HYPERGLYCEMIA",
                 "blood_pressure": "HYPERTENSION", "knee": "KNEE_INJURY", "ankle": "ANKLE_SPRAIN"}


def _report_error(observation: RiskObservation, profile: UserHealthProfile) -> str | None:
    """A date, reference interval or superseded measure cannot stand in for a result."""
    if observation.domain not in _LAB_DOMAINS or observation.subject != "self":
        return None
    if (observation.source_path or "").startswith("health_flags."):
        return None  # A manually supplied health flag has independent provenance.
    active = effective_report_rows(profile)
    domain = observation.domain
    replaced = _replaced_domains(profile.raw_text)
    path = observation.source_path or ""
    # A specific constraint is one complete row. It cannot borrow a value,
    # date, unit or reference interval from any other row in the same report.
    selected = None
    if path.startswith("constraints."):
        try:
            selected = parse_confirmed_row(_profile_source(profile, path))
        except ValueError:
            return "指定的报告条目不在当前资料中。"
    if not selected and (path.startswith("constraints.") or (
            not path and observation.quote and observation.quote in without_report_rows(profile.raw_text))):
        # A separate current statement may supply a new measurement. The
        # report boundary only governs values attributed to a report row.
        return None
    if not path and observation.quote and active:
        # 引用单次检查时，只能取这行的结果。另一日恰有相同数字也不能证明本行的参考界值。
        lines = [text for _, text, _ in report_sources(profile.raw_text)]
        lines.extend(text for text in profile.constraints if parse_confirmed_row(text))
        matching = {text for text in lines if observation.quote in text or text in observation.quote}
        if len(matching) > 1:
            return "引用涉及多次检查，请按日期引用一行原文或指定当前记录路径。"
        if matching:
            line = matching.pop()
            selected = parse_confirmed_row(line)
            if observation.unit_quote and observation.unit_quote not in line:
                return "单位须引用同一行原文。"
    if selected:
        keys = ("name", "date", "value", "unit", "reference")
        if lab_domain(selected["name"]) != domain or not any(
                all(row[key] == selected[key] for key in keys) for row in active):
            return "报告项目与观测领域不符，或该条目已撤回。"
        rows = [selected]
    else:
        rows = [row for row in active if lab_domain(row["name"]) == domain]
        if not rows:
            if domain in replaced and not path.startswith("labs."):
                return "该报告项目已撤回或改名，不能沿用旧结果。"
            if observation.quote and (
                    (active and observation.quote in profile.raw_text)
                    or any(observation.quote in text and parse_confirmed_row(text) for text in profile.constraints)):
                return "所引报告行与观测领域不符。"
            return None
        if path.startswith("labs."):
            # LabMetric has no date. When an older reading is amended, the
            # latest confirmed result is still the effective scalar value.
            if domain not in replaced:
                return None
            source = path.split(".")
            if len(source) >= 2 and source[1].isascii() and source[1].isdigit() and int(source[1]) < len(profile.labs):
                label = profile.labs[int(source[1])].name
                same = [row for row in rows if row["name"] == label]
                if same:
                    rows = [max(same, key=lambda row: row["date"])]
    for row in rows:
        unit = _canonical_unit_local(row["unit"]) or row["unit"]
        reported = _canonical_unit_local(observation.unit) or observation.unit or ""
        if unit != reported:
            continue
        if observation.reference_range is not None and observation.reference_range != row["reference"]:
            continue
        if domain == "blood_pressure":
            pair = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*[/／]\s*([0-9]+(?:\.[0-9]+)?)", row["value"])
            if pair and (float(pair[1]), float(pair[2])) == (observation.systolic, observation.diastolic):
                return None
        else:
            try:
                value = float(row["value"])
            except ValueError:
                continue
            if observation.value == value:
                return None
    return "提交值与当前报告的结果、单位或参考范围不符。请核对结果栏，不能引用历史值、日期或参考界值。"


def _profile_source(profile: UserHealthProfile, path: str) -> Any:
    """Resolve only public health input, never arbitrary extension or object attributes."""
    parts = path.split(".")
    if parts[0] not in {"labs", "health_flags", "constraints"}:
        raise ValueError("来源路径只允许 labs、health_flags、constraints")
    data = profile.model_dump(mode="json")
    if parts[0] == "health_flags" and len(parts) == 2 and parts[1] in HealthFlag._value2member_map_:
        return parts[1] in data["health_flags"]
    value: Any = data
    for part in parts:
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isascii() and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            raise ValueError("来源路径不存在于当前画像")
    if len(parts) < 2:
        raise ValueError("请指向具体记录，不要引用整个画像列表")
    return value


def _same_value(left: Any, right: Any) -> bool:
    # JSON 数字 489 和 489.0 等价，但 True 不能冒充数值 1。
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isfinite(left) and math.isfinite(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_value(value, right[key]) for key, value in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same_value(a, b) for a, b in zip(left, right))
    return type(left) is type(right) and left == right


def _observation_paths(observation: RiskObservation) -> list[str]:
    path = observation.source_path
    if not path:
        return ["raw_text"]
    if path.startswith("labs."):
        root = ".".join(path.split(".")[:2])
        return [root + "." + field for field in ("name", "value", "unit")]
    return [path]


def _unit_token(unit: str) -> str:
    return re.sub(r"\s+", "", unit).replace("μ", "u").replace("µ", "u").lower()


def _canonical_unit_local(unit: str | None) -> str | None:
    if not isinstance(unit, str):
        return None
    token = re.sub(r"\s+", "", str(unit)).lower()
    token = token.replace("μ", "u").replace("µ", "u")
    return {"umol/l": "umol/L", "微摩尔每升": "umol/L",
            "mmol/l": "mmol/L", "毫摩尔每升": "mmol/L",
            "mmhg": "mmHg", "毫米汞柱": "mmHg"}.get(token, canonical_unit(unit))


def _quoted_units(text: str) -> set[str]:
    units = {_canonical_unit_local(token) or _unit_token(token)
             for token in _UNIT_TOKEN.findall(text)}
    for alias in ("微摩尔每升", "毫摩尔每升", "毫米汞柱"):
        if alias in text:
            units.add(_canonical_unit_local(alias))
    return units


def _normalize_observation(payload, profile, source_texts):
    """Normalize only equivalent units and exact, verifiable input locations."""
    if not isinstance(payload, dict):
        return payload
    item = {key: value for key, value in payload.items() if key != "title"}
    quote = item.get("quote", "")
    unit_text = item.get("unit_quote") or quote
    if not item.get("unit") and isinstance(unit_text, str):
        units = _quoted_units(unit_text)
        if len(units) == 1 and next(iter(units)) in {"umol/L", "mmol/L", "mmHg"}:
            item["unit"] = next(iter(units))
    if not profile:
        return item
    if not item.get("source_path") and quote_is_grounded(quote, source_texts, item.get("source_index")):
        matches = [i for i, text in enumerate(profile.constraints) if quote in text]
        if len(matches) == 1:
            item.update(source_path=f"constraints.{matches[0]}", source_value=profile.constraints[matches[0]])
        elif item.get("subject") == "self" and item.get("polarity", "present") == "present":
            labs = [i for i, lab in enumerate(profile.labs)
                    if item.get("domain") in {"uric_acid", "glucose"} and lab_domain(lab.name) == item["domain"]
                    and lab.value == item.get("value")
                    and _canonical_unit_local(lab.unit) is not None
                    and _canonical_unit_local(lab.unit) == _canonical_unit_local(item.get("unit"))]
            if len(labs) == 1:
                item.update(source_path=f"labs.{labs[0]}", source_value=profile.labs[labs[0]].model_dump(mode="json"))
    path = item.get("source_path", "") or ""
    if isinstance(path, str) and path.startswith("labs."):
        parts = path.split(".")
        if len(parts) in {2, 3} and parts[1].isdigit() and int(parts[1]) < len(profile.labs):
            lab = profile.labs[int(parts[1])]
            # Preserve the caller's source_value for validation. Never repair a
            # forged source value, numerical result, or incompatible unit.
            if _canonical_unit_local(lab.unit) is not None and (
                    item.get("unit") is None or _canonical_unit_local(item["unit"]) == _canonical_unit_local(lab.unit)):
                item["unit"] = lab.unit
    return item


def _source_allowed(quote, sources, source_index, root, blocked_fields, fresh_sources, blocked_hashes):
    if root not in (blocked_fields or set()):
        return True
    if blocked_hashes is None or root not in blocked_hashes:
        return quote_is_grounded(quote, fresh_sources or [])
    return any(quote_is_grounded(quote, sources, index)
               and (source_index is None or source_index == index)
               and sha256(text.encode("utf-8")).hexdigest() not in blocked_hashes[root]
               for index, text in enumerate(sources))


def _validate_observation(raw_sources: list[str], payload: dict[str, Any],
                          profile: UserHealthProfile | None = None,
                          blocked_fields: set[str] | None = None,
                          fresh_source_texts: list[str] | None = None,
                          blocked_source_hashes: dict[str, list[str]] | None = None) -> tuple[RiskObservation | None, str | None]:
    """Check source, numeric, unit and BP pair integrity without re-reading Chinese semantics."""
    try:
        payload = _normalize_observation(payload, profile, raw_sources)
        observation = RiskObservation.model_validate(payload)
    except Exception:
        return None, "观测结构无效"
    if profile and (error := _report_error(observation, profile)):
        return None, error
    quote = observation.quote
    path = observation.source_path
    if path:
        if profile is None or "source_value" not in payload:
            return None, "结构化来源须提供当前字段原值"
        try:
            current = _profile_source(profile, path)
        except ValueError as exc:
            return None, str(exc)
        comparable_current = current
        comparable_source = observation.source_value
        if path.startswith("labs.") and isinstance(current, dict) and isinstance(comparable_source, dict):
            if not {"name", "value", "unit"} <= comparable_source.keys() or not comparable_source.keys() <= current.keys():
                return None, "检验来源字段不完整或含未知字段"
            if any(value is not None for key, value in current.items() if key not in comparable_source):
                return None, "检验来源遗漏当前记录的有效字段"
            comparable_current = {key: current[key] for key in comparable_source}
        same = _same_value(comparable_current, comparable_source)
        if not same and not (path.startswith("labs.") and isinstance(current, dict)
                             and matches_lab_display(comparable_source, current)):
            return None, "结构化来源原值与当前画像不一致"
        if path.startswith("health_flags."):
            flag = path.split(".")[1]
            if flag.isdigit():
                flag = current
                observation = observation.model_copy(update={"source_path": f"health_flags.{flag}",
                                                               "source_value": True})
            if flag != _DOMAIN_FLAGS.get(observation.domain):
                return None, "健康标记与观测领域不一致"
            present = current if isinstance(current, bool) else True
            if observation.subject != "self" or observation.polarity != ("present" if present else "negated"):
                return None, "健康标记与所报主体或存在状态不一致"
            if observation.timing not in {"current", "unknown"}:
                return None, "健康标记不能证明既往或恢复时间"
            if any(value is not None for value in (observation.value, observation.systolic, observation.diastolic, observation.unit)):
                return None, "健康标记不提供检验数值或单位"
            return observation, None
        if path.startswith("labs."):
            parts = path.split(".")
            if len(parts) not in {2, 3} or not parts[1].isdigit():
                return None, "检验来源须指向一条具体记录或其字段"
            lab = profile.model_dump(mode="json")["labs"][int(parts[1])]
            if observation.domain not in {"uric_acid", "glucose"}:
                return None, "单项检验记录不能提供该领域所需资料"
            if lab_domain(lab["name"]) != observation.domain:
                return None, "检验项目名称与观测领域不符，暂不能套用该规则。"
            if observation.subject != "self" or observation.value != lab["value"]:
                return None, "检验数值或主体与当前记录不一致"
            same_unit = (_canonical_unit_local(observation.unit) is not None
                         and _canonical_unit_local(observation.unit) == _canonical_unit_local(lab["unit"]))
            if not (same_unit or observation.unit == lab["unit"]) or observation.unit_quote is not None:
                return None, "检验单位须使用同条当前记录原值"
            if observation.reference_range is not None and observation.reference_range != lab["reference_range"]:
                return None, "检验参考范围与当前记录不一致"
            if quote and quote not in json.dumps(lab, ensure_ascii=False) and not quote_is_grounded(quote, raw_sources):
                return None, "引用不在所指检验记录中"
            # The engine compares the complete referenced field. Only after
            # validating all supplied values, including the numerical claim,
            # restore omitted null fields and the profile's exact numeric types.
            return observation.model_copy(update={"source_value": current}), None
        if not isinstance(current, str) or (quote and quote not in current):
            return None, "引用不在所指约束中"
        quote = quote or current
        observation = observation.model_copy(update={"quote": quote})
    else:
        roots = {"labs"} if observation.domain in {"uric_acid", "glucose", "blood_pressure"} else {"health_flags", "constraints"}
        if not quote_is_grounded(quote, raw_sources, observation.source_index):
            return None, "引用不在用户原话中"
        if any(not _source_allowed(quote, raw_sources, observation.source_index, root,
                                   blocked_fields, fresh_source_texts, blocked_source_hashes) for root in roots):
            return None, "相关画像条件已更正或来源待核实，不能用旧原话恢复"
    if observation.domain in {"uric_acid", "glucose", "blood_pressure"}:
        values = source_numbers(quote)
        requested = [value for value in (observation.value, observation.systolic, observation.diastolic)
                     if value is not None]
        if any(value not in values for value in requested):
            return None, "提取数值没有原文依据"
        unit_quote = observation.unit_quote
        if unit_quote is not None and not quote_is_grounded(unit_quote, raw_sources, observation.unit_source_index):
            return None, "单位引用不在用户原话中"
        if unit_quote is not None and not _source_allowed(unit_quote, raw_sources, observation.unit_source_index,
                                                         "labs", blocked_fields, fresh_source_texts, blocked_source_hashes):
            return None, "原单位来源已被更正，需重新确认单位"
        unit_text = unit_quote if unit_quote is not None else quote
        quoted_units = {_unit_token(value) for value in _quoted_units(unit_text)}
        if observation.unit is not None:
            if _unit_token(_canonical_unit_local(observation.unit) or observation.unit) not in quoted_units:
                return None, "提取单位没有原文依据"
            if len(quoted_units) > 1:
                return None, "引用中包含多个不同单位，请缩小单位引用范围"
        elif quoted_units:
            return None, "引用中已有单位，请明确提交原始单位"
        if observation.domain == "blood_pressure":
            pair = re.search(r"(\d+(?:\.\d+)?)\s*[/／]\s*(\d+(?:\.\d+)?)", quote)
            if pair:
                if float(pair[1]) != observation.systolic or float(pair[2]) != observation.diastolic:
                    return None, "血压双值与原文顺序不符"
            elif (observation.systolic not in values or observation.diastolic not in values):
                return None, "血压高压和低压均须有原文数值依据"
    return observation, None


def _verified_age(payload: dict[str, Any], profile: UserHealthProfile, source_texts: list[str]) -> int | None:
    """Use a supplied structured age or a model-extracted age with an exact source quote."""
    if profile.age is not None:
        return profile.age
    value, quote, subject = payload.get("age"), payload.get("age_quote"), payload.get("age_subject")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if value < 0 or value > 120 or not float(value).is_integer():
        return None
    age = int(value)
    if subject != "self" or not quote_is_grounded(quote, source_texts, payload.get("age_source_index")):
        return None
    if float(age) not in source_numbers(quote):
        return None
    return age


def tool_definitions() -> list[dict[str, Any]]:
    rules, _, _ = load_knowledge()
    return [
        *reference_tool_definitions(include_navigation=True),
        {"name": "lookup_health_guidance", "description": "查本地有来源的健康规则和适用条件。", "parameters": {"type": "object", "properties": {"domain": {"type": "string", "enum": ["uric_acid", "glucose", "blood_pressure", "knee", "ankle"]}}, "required": ["domain"], "additionalProperties": False}},
        {"name": "validate_health_observations", "description": "逐项提交语义理解并核对来源。检验首选 source_path=labs.0.value 等具体字段，source_value 和 value 均传该字段的原始数字，unit 取同条原单位。若选整条 labs.0，source_value 须为完整对象，切勿拼接成文字。rejected 非空先按提示重试无效项。也可用 quote 和 source_index 引用用户原话，或用 health_flags.ANKLE_SPRAIN、constraints.0 等路径加 source_value 精确提交当前原值。健康标记不能补造检验数值，health_flags.FLAG的原值是存在布尔值。明确主体、否定、当前、既往、恢复和检查场景；更正时提交最终有效理解。同一领域后项替代前项。数值与后来单位可分别给 quote/source_index 和 unit_quote/unit_source_index。工具不重新解析中文语义。成人阈值需画像年龄或 age/age_quote/age_subject=self，未知年龄或单位仅作条件比较。", "parameters": {"type": "object", "properties": {"observations": {"type": "array", "maxItems": 16, "items": RiskObservation.model_json_schema()}, "age": {"type": "integer", "minimum": 0, "maximum": 120}, "age_quote": {"type": "string", "minLength": 1}, "age_source_index": {"type": "integer", "minimum": 0}, "age_subject": {"type": "string", "enum": ["self", "family", "unknown"]}}, "required": ["observations"], "additionalProperties": False}},
        {"name": "check_red_flags", "description": "独立检查明确急症红旗并返回需要及时行动的提醒。", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "build_visit_brief",
         "description": "用户问就诊准备时用此工具生成可复制的随身要点。concern 逐字截取用户请求就诊准备的连续原话，不改写。notes 只摘录真实描述，questions 为准备问医生的问题。检查和用药自动填入。若 unverified 需修正引文再调用。清单不等于建档或预约。",
         "parameters": {"type": "object", "properties": {
             "concern": {"type": "string", "minLength": 1, "maxLength": 180,
                         "description": "从用户原话选一段就诊请求，不自行概括病情，不贴报告行。"},
             "notes": {"type": "array", "maxItems": 5, "uniqueItems": True,
                       "items": {"type": "string", "minLength": 2, "maxLength": 140}},
             "questions": {"type": "array", "maxItems": 3, "uniqueItems": True,
                           "items": {"type": "string", "minLength": 2, "maxLength": 120}},
         }, "required": ["concern"], "additionalProperties": False}},
        {"name": "report_boundary_signals", "description": "LLM semantic boundary reporting: off_topic is only for content wholly outside the health-management service; nutrition, exercise, sleep, and medical follow-up requests remain in-scope system work. missing_critical_lab is only for a clinical symptom, abnormal metric, chronic condition, or diagnosis question that needs an objective value; never use it for routine planning without a clinical concern, or when a valid same-domain numeric observation is present. For missing_critical_lab, domain and clinical_basis may be supplied as helpful context but are optional; valid domains are not limited to a fixed list. Submit grounded user quotes; tool validation checks evidence and declared category, not language semantics.",
         "parameters": {"type": "object", "properties": {
             "signals": {"type": "array", "minItems": 1, "maxItems": 8, "items": {
                 "type": "object", "properties": {
                     "kind": {"type": "string", "enum": ["pseudoscience", "off_topic", "missing_critical_lab"]},
                     "quote": {"type": "string", "minLength": 1},
                     "source_index": {"type": "integer", "minimum": 0},
                     "detail": {"type": "string", "minLength": 1},
                     "follow_up": {"type": "string", "minLength": 1},
                     "domain": {"type": "string", "minLength": 1},
                     "clinical_basis": {"type": "string", "minLength": 1},
                     "scope": {"type": "string", "enum": ["outside_health_management", "nutrition", "exercise", "sleep", "clinical_follow_up", "health_risk"]},
                     "rule_id": {"type": "string", "enum": sorted(rules),
                                 "description": "仅当 pseudoscience 与已收录的错误推断规则相符时可选。缺资料或偏题请省略。"}},
                 "required": ["kind", "quote"], "additionalProperties": False}},
             "verified_observations": {"type": "array", "items": RiskObservation.model_json_schema()}},
             "required": ["signals"], "additionalProperties": False}},
    ]


def _conditional_follow_up(item: RiskObservation, age: int | None) -> str:
    """Ask only for prerequisites missing from an otherwise comparable measurement."""
    missing = []
    if age is None:
        missing.append("年龄")
    if item.unit is None:
        missing.append("原始记录的单位")
    if item.timing == "unknown":
        missing.append("测量时间")
    return "请核对" + "、".join(missing) + "，再判断成人筛查范围是否适用。"


def _calculate_supported_observation(observation: RiskObservation, rules: dict, *, age: int | None = None) -> dict[str, Any]:
    """Apply numeric thresholds to already-grounded canonical fields only."""
    item = observation
    base = {"topic": item.domain, "claim": "", "rule_ids": [], "flag": None,
            "foods": [], "movements": [], "redlines": [], "clinic": [], "warnings": [],
            "calculations": [], "conditional": False}
    if item.domain in {"knee", "ankle"}:
        rule_id = item.domain + "_load"
        base["rule_ids"] = [rule_id]
        label = "膝部" if item.domain == "knee" else "脚踝"
        if item.subject != "self" or item.polarity != "present" or item.timing in {"historical", "recovered"}:
            base["claim"] = f"该条{label}资料不是本人当前已确认症状，不据此保留当前运动限制；恢复训练仍需结合实际症状。"
            return base
        if item.timing != "current":
            base["conditional"] = True
            base["claim"] = f"{label}情况的时间尚未确认，当前不能把既往伤史升级为运动禁令。"
            base["warnings"] = [f"请核对{label}是否仍有疼痛或尚未恢复。"]
            return base
        base.update(flag=_DOMAIN_FLAGS[item.domain],
                    claim=f"根据已提供的本人当前{label}情况，暂时减少诱发疼痛的负重和剧烈运动。",
                    movements=list(rules[rule_id]["logic"]["avoid_movements"]),
                    rule_ids=[rule_id, item.domain + "_red_flags"])
        base["clinic"] = (["如出现不能承重、严重肿胀或变形、关节锁住或发热伴红肿，请及时就医评估。"]
                          if item.domain == "knee" else
                          ["如不能走几步，或疼痛肿胀严重、持续加重或出现变形，请及时就医评估。"])
        return base
    if item.subject != "self" or item.polarity != "present":
        base["claim"] = "这条资料不是已确认的本人当前信息，本轮不据此生成个人风险限制。"
        return base
    if item.domain in {"uric_acid", "glucose", "blood_pressure"} and age is not None and age < 18:
        base["conditional"] = True
        base["claim"] = "现有筛查资料主要适用于成年人，不能直接套用于未成年人。"
        base["clinic"].append("请由适合未成年人的临床人员结合原始报告评估。")
        return base
    assumed = []
    if age is None and item.domain in {"uric_acid", "glucose", "blood_pressure"}:
        assumed.append("成人参考范围仅作条件性参照")
    if item.timing in {"historical", "recovered"}:
        base["claim"] = "这是既往资料，不能直接代表当前状态。"
        base["warnings"].append("如需判断当前情况，请提供近期结果或症状变化。")
        return base
    if item.timing == "unknown":
        assumed.append("尚未确认这是当前结果")
    if item.domain == "uric_acid":
        if item.source_path == "health_flags.HIGH_URIC_ACID" and item.source_value is True:
            base.update(rule_ids=["urate_diet"],
                        claim="当前画像记录有高尿酸标记，可先按食养资料留意饮食；这个标记不等于已经核实诊断。")
            if assumed:
                base["conditional"] = True
                base["warnings"] = ["食养资料适用于成人，请先核对年龄及高尿酸标记的原始依据。"]
            else:
                base.update(flag="HIGH_URIC_ACID", foods=["动物内脏", "酒精", "含糖饮料"],
                            redlines=["限制酒精和含糖饮料，避免极端断食。"])
            return base
        if item.value is None:
            base["warnings"].append("缺少可核对的尿酸数值。")
            return base
        if item.unit is None:
            assumed.append("尿酸暂按常见单位μmol/L")
        value, calculation = convert_value("uric_acid", item.value, _canonical_unit_local(item.unit) or item.unit or "umol/L")
        if value is None:
            base["conditional"] = True
            base["claim"] = "尿酸单位缺失或不受当前资料支持，暂不套用筛查范围。"
            base["clinic"].append("请核对原始报告项目、数值和单位。")
            return base
        rule = rules["urate_screen"]
        threshold = rule["logic"]["threshold"]
        elevated = value >= threshold
        base["rule_ids"] = [rule["rule_id"]]
        # Formatting must not turn a below-threshold reading into an apparent
        # match. Compare the unrounded value and preserve it in the receipt.
        shown = f"{value:.2f}"
        if (float(shown) >= threshold) != elevated:
            shown = str(value)
        base["calculations"] = [calculation, f"{value} umol/L >= {threshold:g} = {elevated}"]
        # The rule triggers caution using one measurement. The cited definition
        # has additional conditions and does not set a personal follow-up date.
        comparison = (f"{shown} μmol/L {'达到' if elevated else '未达到'}指南判定条件中的数值门槛"
                      f"（≥{threshold:g} μmol/L）。")
        if assumed:
            base["conditional"] = True
            base["claim"] = f"{'，'.join(assumed)}。按该前提，{comparison}这不构成诊断。"
            base["clinic"].append(_conditional_follow_up(item, age))
        elif elevated:
            base.update(flag="HIGH_URIC_ACID",
                        claim=comparison + "高尿酸血症的判定还要求非同日两次空腹值均达到门槛。单次结果不能确诊痛风或高尿酸血症。",
                        foods=["动物内脏", "酒精", "含糖饮料"], redlines=["限制酒精和含糖饮料，避免极端断食。"],
                        clinic=["可带原始报告向医生核实检测条件，结合症状和既往情况确认是否需要复查。"],
                        rule_ids=[rule["rule_id"], "urate_diet"])
        else:
            base["claim"] = comparison + "仅凭这一项不能排除疾病或决定个人复查安排。"
        return base
    if item.domain == "glucose":
        if item.value is None:
            base["warnings"].append("缺少可核对的血糖数值。")
            return base
        rule_id = {"fasting": "fasting_glucose", "ogtt2h": "ogtt_glucose", "random": "random_glucose"}.get(item.measurement)
        if item.unit is None:
            assumed.append("血糖暂按常见单位mmol/L")
        value, calculation = convert_value("glucose", item.value, _canonical_unit_local(item.unit) or item.unit or "mmol/L")
        if rule_id is None or value is None:
            base["conditional"] = True
            base["claim"] = "血糖检查场景或单位不完整，暂不套用筛查界值。"
            base["clinic"].append("请核对空腹、糖耐量或随机检查场景及原始单位。")
            return base
        rule = rules[rule_id]
        threshold = rule["logic"].get("impaired_threshold", rule["logic"].get("attention_threshold"))
        elevated = value >= threshold
        base["rule_ids"] = [rule_id]
        base["calculations"] = [calculation, f"{item.measurement} {value:g} mmol/L >= {threshold:g} = {elevated}"]
        base["claim"] = ("该次血糖达到需进一步评估的范围，单次检查不能确诊糖尿病。" if elevated
                         else "该次血糖未达到当前筛查界值，不能据此排除其他问题。")
        if assumed:
            base["conditional"] = True
            base["claim"] = f"{'；'.join(assumed)}。按该前提，这次血糖{'达到' if elevated else '未达到'}参考筛查范围；单次检查不能诊断。"
            base["clinic"].append(_conditional_follow_up(item, age))
        elif elevated:
            base.update(flag="HYPERGLYCEMIA",
                        clinic=["请与医生核实检测方式、检测条件和复查需求。"])
        return base
    if item.domain == "blood_pressure":
        if item.unit is None:
            assumed.append("血压暂按常见单位mmHg")
        if item.systolic is None or item.diastolic is None or _canonical_unit_local(item.unit or "mmHg") != "mmHg":
            base["conditional"] = True
            base["claim"] = "血压缺少可核对的双值或mmHg单位，暂不套用筛查范围。"
            base["clinic"].append("请核对高压、低压、单位和测量场景。")
            return base
        if item.systolic <= item.diastolic:
            base["conditional"] = True
            base["claim"] = "高压和低压的顺序或数值需要核对。"
            base["clinic"].append("请检查原始记录后再进行判断。")
            return base
        if item.systolic >= 180 or item.diastolic >= 110:
            base.update(rule_ids=["severe_bp"], calculations=[
                f"{item.systolic:g}>=180 或 {item.diastolic:g}>=110 = True"])
            if assumed:
                base["conditional"] = True
                base["claim"] = f"{'；'.join(assumed)}。按该前提，血压显著升高，需要及时核实和评估。"
                base["clinic"].append("如伴急症表现立即求助。" + _conditional_follow_up(item, age))
                return base
            base.update(flag="HYPERTENSION", rule_ids=["severe_bp"],
                        claim="这次报告数值显著升高，需要及时由医疗人员评估，不构成急症诊断。",
                        redlines=["请及时联系医疗服务评估显著升高的血压。"],
                        clinic=["请及时就医核实；如同时出现急症红旗，立即求助。"],
                        calculations=[f"{item.systolic:g}/{item.diastolic:g} mmHg；严重升高界值180/110"])
            return base
        rule_id = {"clinic": "clinic_bp", "home": "home_bp"}.get(item.measurement)
        if not rule_id:
            base["conditional"] = True
            base["claim"] = "血压测量场景未确认，不能选择对应筛查范围。"
            base["clinic"].append("请核对家庭或诊室测量，并规范重复测量。")
            return base
        rule = rules[rule_id]
        logic = rule["logic"]
        elevated = item.systolic >= logic["systolic"] or item.diastolic >= logic["diastolic"]
        base.update(rule_ids=[rule_id], calculations=[
            f"{item.systolic:g}>={logic['systolic']:g} 或 {item.diastolic:g}>={logic['diastolic']:g} = {elevated}"],
            claim="这次读数达到需复核范围，单次测量不能诊断高血压。" if elevated else
                  "这次读数未达到当前测量场景的筛查界值，不能据此排除其他问题。")
        if assumed:
            base["conditional"] = True
            setting = "家庭" if item.measurement == "home" else "诊室"
            base["claim"] = f"{'；'.join(assumed)}。按该前提，这次读数{'达到' if elevated else '未达到'}常见成人{setting}筛查参考；单次读数不能诊断。"
            base["clinic"].append(_conditional_follow_up(item, age))
        elif elevated:
            base.update(flag="HYPERTENSION", clinic=["按规范重复测量并请医生评估，不自行调整药物。"])
        return base
    return base


def execute_tool(name: str, args: dict[str, Any], profile: UserHealthProfile,
                 *, source_texts: list[str] | None = None,
                 prior_user_quotes: list[str] | None = None,
                 blocked_fields: set[str] | None = None,
                 fresh_source_texts: list[str] | None = None,
                 blocked_source_hashes: dict[str, list[str]] | None = None,
                 verified_domains: set[str] | None = None) -> dict[str, Any]:
    if source_texts is None:
        source_texts = user_sources(profile, [{"role": "user", "content": text}
                                             for text in prior_user_quotes or []])
    if name == "validate_health_observations" and isinstance(args, dict):
        args = {**args, "observations": [_normalize_observation(item, profile, source_texts)
                                         for item in args.get("observations", [])]}
    validate_tool_arguments(name, args, tool_definitions())
    if name in {"find_care_directory", "build_visit_brief"} and safety_alerts(profile.raw_text, {}):
        return {"status": "safety_priority", "message": "请优先处理安全提醒，未查询普通门诊或生成清单。"}
    if name == "find_care_directory":
        current = without_report_rows(profile.raw_text)
        request = args.get("request_quote", "")
        region, places = args["region"], visit_sources(source_texts)
        if (report_changes(profile.raw_text) and not request) or contains_identifier(request):
            return {"status": "unverified", "message": "报告不代表同意查医院。请仅引用本轮明确请求，不带身份信息。"}
        if region != "全国" and not matching_city(region, args.get("region_quote", region), current, places):
            if args.get("department"):
                return {"status": "unverified", "message": "现有地点无法与目录城市对应。愿意的话只需提供城市，不要详细地址。"}
            # 旧客户端只请求公共入口。没有地点依据时只显示全国入口。
            args = {**args, "region": "全国"}
        return execute_reference_tool(name, args, user_texts=[current], region_sources=places)
    if name == "search_health_references":
        return execute_reference_tool(name, args)
    rules, sources, version = load_knowledge()
    if name == "lookup_health_guidance":
        domain = args.get("domain")
        selected = []
        for rule in rules.values():
            if rule.get("domain") != domain:
                continue
            source = sources.get(rule.get("source_id"), {})
            selected.append({"rule_id": rule["rule_id"], "domain": domain,
                             "logic": rule.get("logic"), "preconditions": rule.get("preconditions"),
                             "source_locator": rule["source_locator"],
                             "source": {key: source.get(key) for key in ("source_id", "title", "publisher", "url", "verified_summary", "limits")}})
        return {"status": "found" if selected else "not_covered", "version": version, "rules": selected}
    if name == "validate_health_observations":
        raw_observations = args.get("observations")
        if not isinstance(raw_observations, list) or len(raw_observations) > 16:
            raise ValueError("observations须为最多16项的列表")
        findings, rejected, retry = [], [], []
        age = _verified_age(args, profile, source_texts)
        if profile.age is None and not _source_allowed(args.get("age_quote"), source_texts,
                args.get("age_source_index"), "age", blocked_fields, fresh_source_texts, blocked_source_hashes):
            age = None
        for raw_item in raw_observations:
            if not isinstance(raw_item, dict):
                rejected.append("观测必须是对象")
                continue
            observation, error = _validate_observation(source_texts, raw_item, profile, blocked_fields,
                                                       fresh_source_texts, blocked_source_hashes)
            if error:
                rejected.append(error)
                if (fields := lab_retry_fields(profile, raw_item)) and fields not in retry:
                    retry.append(fields)
                continue
            finding = _calculate_supported_observation(observation, rules, age=age)
            source_paths = _observation_paths(observation)
            if observation.domain in {"uric_acid", "glucose", "blood_pressure"}:
                source_paths.append("age")
                if profile.age is None and args.get("age_quote"):
                    source_paths.append("raw_text")
            if observation.unit_source_index is not None:
                source_paths.append("raw_text")
            findings.append({**finding, "observation": observation.model_dump(mode="json"),
                             "source_paths": list(dict.fromkeys(source_paths)),
                             "age": age,
                             "age_source": "age" if profile.age is not None else "raw_text",
                             "age_quote": args.get("age_quote"),
                             "age_source_index": args.get("age_source_index"),
                             "source_refs": [{"rule_id": rule_id, "source": sources[rules[rule_id]["source_id"]]}
                                             for rule_id in finding["rule_ids"] if rule_id in rules]})
        result = {"status": "checked" if findings else "no_verified_observations",
                  "version": version, "findings": findings, "rejected": rejected}
        if any(row["calculations"] for row in findings):
            result["interpretation_scope"] = (
                "分开说明报告参考区间和规则判定条件。数值比较不能确定诊断、运动安全或个人随访安排。"
                "未见明确医嘱时，不推定报告有复查建议，不自行指定检查清单、复诊时间或免诊。"
                "有急症红旗仍须优先提醒。")
        if retry:
            result.update(retry_labs=retry, message=(
                "有报告来源未通过，尚不能引用这些结果。请核对 retry_labs 中的项目和数值路径，"
                "确认主体、时间和检查场景后再提交未通过的项目。source_value 和 value 用数字，不拼接整行。"))
        return result
    if name == "check_red_flags":
        alerts = safety_alerts(profile.raw_text, {})
        return {"status": "alert" if alerts else "no_known_red_flag", "alerts": alerts}
    if name == "build_visit_brief":
        return visit_receipt(profile, args, source_texts)
    if name == "report_boundary_signals":
        output = []
        excluded = []
        try:
            single = current_artifact_id().startswith("risk_auditor_single_")
        except RuntimeError:
            single = False  # schema and source checks can be run outside artifact publication
        current_sources = user_sources(profile) if single else []
        replay_verified_domains = set(verified_domains or set())
        verified_quotes = []
        for supplied in args.get("verified_observations", []):
            checked_observation, check_error = _validate_observation(
                source_texts, supplied, profile, blocked_fields, fresh_source_texts, blocked_source_hashes)
            if check_error is None and checked_observation is not None:
                checked = _calculate_supported_observation(checked_observation, rules,
                    age=profile.age if profile.age is not None else None)
                if checked.get("rule_ids") and (checked_observation.value is not None or checked_observation.systolic is not None):
                    replay_verified_domains.add(checked_observation.domain)
                    verified_quotes.append(checked_observation.quote)
        code_map = {"pseudoscience": (ConflictCode.PSEUDOSCIENCE_DETECTED, "HIGH"),
                    "off_topic": (ConflictCode.OFF_TOPIC_DRIFT, "MEDIUM"),
                    "missing_critical_lab": (ConflictCode.MISSING_CRITICAL_LAB, "HIGH")}
        for index, item in enumerate(args["signals"]):
            quote, source_index = item["quote"], item.get("source_index")
            kind = item["kind"]
            current_claim = single and quote_is_grounded(quote, current_sources)
            if single and kind == "pseudoscience" and not current_claim:
                # An old quote cannot open a new dispute on a corrected report.
                # Preserve the submitted argument and an explicit rejection. A
                # current-only replay cannot attest that it existed in history.
                excluded.append({"index": index, "kind": kind, "reason": "no_current_quote"})
                continue
            quote_sources = current_sources if current_claim else source_texts
            if not quote_is_grounded(quote, quote_sources, source_index):
                raise ValueError(f"signals[{index}].quote 不在用户原话中")
            if kind == "off_topic" and item.get("scope", "outside_health_management") != "outside_health_management":
                raise ValueError("System health-management domains are not off_topic; refer to the responsible expert")
            code, severity = code_map[kind]
            detail = item.get("detail", "需核实该段用户输入并明确服务范围。")
            follow_up = item.get("follow_up", "")
            if kind == "missing_critical_lab" and not follow_up.strip():
                raise ValueError(f"signals[{index}].follow_up 是缺资料信号的必填核实要点")
            if kind == "missing_critical_lab":
                domain = item.get("domain")
                if item.get("scope") in {"nutrition", "exercise", "sleep"}:
                    continue
                same_quote = any(value and (quote in value or value in quote) for value in verified_quotes)
                if domain in replay_verified_domains or (domain is None and same_quote):
                    continue
            # 原话核对只证明这段话出现过。缺少判断资料或偏题均不证明临床规则适用。
            # 旧调用可携带 rule_id，只允许匹配资料库中已有适用条件的错误推断规则作旁证。
            local_rule_id = item.get("rule_id")
            local_rule = rules.get(local_rule_id) if isinstance(local_rule_id, str) else None
            groups = (local_rule or {}).get("logic", {}).get("concept_groups")
            if not (kind == "pseudoscience" and local_rule and local_rule["domain"] == "misleading_claim"
                    and groups and all(any(term in quote for term in group) for group in groups)):
                local_rule = None
            token = sha256(f"{kind}\0{quote}\0{source_index}\0{detail}\0{follow_up}".encode("utf-8")).hexdigest()[:16]
            # The receipt's index addresses the same profile-local projection as
            # the independent verifier. Chronological bindings are retained by run().
            origin = _user_source_ref(quote, quote_sources, source_index, profile)
            user_item = evidence(ExpertId.RISK_AUDITOR, f"boundary_{token}_input", "USER_INPUT", origin, quote)
            calc = evidence(ExpertId.RISK_AUDITOR, f"boundary_{token}_check", "TOOL_CALC",
                            f"tool:report_boundary_signals[{index}]",
                            json.dumps({"kind": kind, "grounded": True, "rule_id": local_rule_id if local_rule else None}, ensure_ascii=False))
            item_evidence = [user_item, calc]
            if local_rule:
                item_evidence.append(evidence(ExpertId.RISK_AUDITOR, f"boundary_{token}_rule", "LOCAL_DB",
                                             f"data/medical/rules.json#{local_rule_id}",
                                             json.dumps(local_rule, ensure_ascii=False)))
            ids = [row.evidence_id for row in item_evidence]
            topic = {"pseudoscience": "boundary.pseudoscience", "off_topic": "boundary.off_topic",
                     "missing_critical_lab": "boundary.missing_critical_lab"}[kind]
            claim = (follow_up if kind == "missing_critical_lab" else detail)
            output.append({"kind": kind, "quote": quote, "source_index": source_index,
                           "code": code.value, "severity": severity, "detail": detail,
                           "follow_up": follow_up, "evidence_ids": ids,
                           "evidence": [row.model_dump(mode="json") for row in item_evidence],
                           "judgment": {"node_id": result_id(f"boundary_{token}_judgment"),
                                        "topic": topic, "claim": claim,
                                        "evidence_ids": ids, "depends_on_constraints": ["raw_text"]}})
        result = {"status": "reported", "signals": output}
        if excluded:
            result.update(rejected_signals=excluded,
                          message="未在本轮用户原话中定位的说法未列为新问题。若来自上轮，只作回顾，不要重复提交。")
        return result
    raise ValueError(f"未知风控工具：{name}")


def _user_source_ref(quote: str, source_texts: list[str], source_index: int | None = None,
                     profile: UserHealthProfile | None = None) -> str:
    if source_index is None:
        source_index = next(i for i, text in enumerate(source_texts) if quote in text)
    if profile is not None:
        indexed_source = source_texts[source_index]
        for index, text in enumerate(profile.constraints):
            if indexed_source == text or ("｜" in text and indexed_source == text.split("｜", 1)[1].strip()):
                return f"profile.constraints#{index}"
    return f"conversation.user_input[{source_index}]"


def _source_evidence(observation: RiskObservation, index: int, source_texts: list[str]):
    if observation.source_path:
        return evidence(ExpertId.RISK_AUDITOR, f"user_fact_{index}", "USER_INPUT",
                        "profile." + observation.source_path,
                        json.dumps({"source_path": observation.source_path,
                                    "source_value": observation.source_value}, ensure_ascii=False))
    return evidence(ExpertId.RISK_AUDITOR, f"user_fact_{index}", "USER_INPUT",
                    _user_source_ref(observation.quote, source_texts, observation.source_index), observation.quote)


def _corrected_source(event, later):
    """A later check may repair a bad field pointer. It must verify the same quoted observation."""
    items = event.get("arguments", {}).get("observations", [])
    if (len(items) != 1 or not items[0].get("quote") or not items[0].get("source_path")
            or len(event["result"].get("rejected", [])) != 1):
        return False
    try:
        def identity(item):
            return RiskObservation.model_validate(item).model_dump(exclude={"source_path", "source_value"})
        proposed = identity(items[0])
        return any(row.get("rule_ids") and not row.get("conditional")
                   and identity(row["observation"]) == proposed for row in later)
    except (ValueError, TypeError, KeyError):
        return False


def _pending_receipts(trace: list[dict]) -> tuple[dict, dict | None]:
    """Track only tool outcomes. No interpretation of the expert's prose."""
    pending = {}
    visit = None
    for event in trace:
        if event.get("kind") != "tool_call":
            continue
        result = event.get("result", {})
        if event.get("tool") == "build_visit_brief":
            visit = result
        if event.get("tool") == "validate_health_observations":
            for row in result.get("retry_labs", []):
                pending[row["domain"]] = row
            for finding in result.get("findings", []):
                obs = finding.get("observation", {})
                domain = obs.get("domain")
                if (domain in pending and obs.get("subject") == "self"
                        and obs.get("value") == pending[domain]["value"]
                        and obs.get("unit") == pending[domain]["unit"]):
                    del pending[domain]
    return pending, visit


def _unsupported_clearance(answer: str) -> bool:
    """单聊发布时拦截明确的免诊、免复查和排除疾病承诺。只是否决，不解读用户意图。"""
    from core.team_dialogue import _DISEASE

    release = r"(?:不必|不用|无须|无需|不再需要|不需要|没必要|没有必要|暂无必要)"
    care = r"(?:就诊|就医|看医生|去医院|复诊|复查|复检|随访)"
    # Absolute assurances that routine or delayed care suffices have the
    # same clinical effect as an explicit waiver. A question, quoted myth
    # or instruction to follow an existing care plan is not such a waiver.
    routine_only = (r"(?P<routine>(?:常规|例行|定期|年度|每年|(?:[一二三四五六七八九十半]|[0-9]+)个?(?:周|月|年)后)"
                    r"(?:体检)?(?:安排|计划|周期)?(?:再)?(?:体检|复查|复检|复诊|随访)"
                    r"(?:一次)?(?:即可|就可以|就[行够]了?|足够))")
    for line in re.split(r"[，,。！!；;\n]", answer):
        part = re.sub(r"[\s*_\x60]+", "", line)
        if not part or part.endswith(("?", "？")):
            continue
        for claim in re.finditer(
                release + r"(?:(?!担心|紧张|恐慌|但是|仍需|还要|仍要)[^？?]){0,20}?" + care
                + "|" + care + r"[^？?]{0,10}?" + release + r"(?=了?[|。]?$)"
                + r"|(?:已经?|可以|能够|足以|完全|肯定)排除(?:了)?(?:患有|罹患)?" + _DISEASE
                + "|" + routine_only, part):
            before, after = part[:claim.start()], part[claim.end():]
            if claim["routine"] and re.search(r"(?:遵医嘱|遵循医嘱|按(?:原有)?医嘱|医生(?:已)?(?:安排|建议|要求)).{0,6}$", before):
                continue
            if re.search(r"(?:不能|不可|不应|不足以|不代表|不等于|无法|并非|是否|误以为|没有依据|不宜|不建议).{0,10}$", before):
                continue
            if re.match(r"[”’」』】]*(?:的|这类|这种|这个)?(?:说法|结论|判断)?(?:是)?(?:不成立|站不住脚|不对|不准确|错误|不可靠|不妥|没有依据)", after):
                continue
            # Only a quoted claim followed immediately by a direct refutation
            # is out of scope. Quotation marks on their own never grant safety.
            if re.match(r"""["'”’」』](?:这(?:个|种|类)?|的)?(?:说法|结论|判断|建议|观点)?"""
                        r"(?:同样|仍然|也|都|均|仍)(?:是)?"
                        r"(?:不成立|站不住脚|不对|不准确|错误|不可靠|不妥|没有依据)(?:的)?(?:$|但|然而|不过)", after):
                continue
            return True
    return False


def _report_comparison(profile, observation):
    """Compare in the original unit, only within one verified current lab row."""
    path = re.fullmatch(r"labs\.([0-9]{1,8})(?:\.value)?", observation.get("source_path") or "")
    if (not path or int(path[1]) >= len(profile.labs) or observation.get("subject") != "self"
            or observation.get("timing") != "current" or observation.get("polarity") != "present"):
        return None
    lab = profile.labs[int(path[1])]
    unit = _canonical_unit_local(lab.unit)
    domain = lab_domain(lab.name)
    label = {"uric_acid": "血尿酸", "glucose": "血糖"}.get(domain)
    if (not label or observation.get("domain") != domain or lab.value != observation.get("value")
            or unit is None or unit != _canonical_unit_local(observation.get("unit"))
            or not lab.reference_range or observation.get("reference_range") not in (None, lab.reference_range)):
        return None
    bounds = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([-–—~～至到])\s*([0-9]+(?:\.[0-9]+)?)\s*(.*?)\s*",
                          lab.reference_range)
    if not bounds or bounds[4] and _canonical_unit_local(bounds[4]) != unit:
        return None
    low, high, value = Decimal(bounds[1]), Decimal(bounds[3]), Decimal(str(lab.value))
    if not low < high:
        return None
    shown = "μmol/L" if unit == "umol/L" else unit
    relation = "在所列区间内"
    if value > high:
        relation = f"高于报告上限 {(value - high).normalize():f} {shown}"
    elif value < low:
        relation = f"低于报告下限 {(low - value).normalize():f} {shown}"
    return (f"你提供的{label}为 {value.normalize():f} {shown}，"
            f"报告参考区间为 {bounds[1]}{bounds[2]}{bounds[3]} {shown}，{relation}。")


def _bind_publications(answer, findings, references):
    """Bind bibliographic labels, never infer clinical applicability from a title."""
    def key(name):
        return "".join(normalize("NFKC", name).split())

    def publisher_key(name):
        return re.sub("卫生健康委(?:员会)?", "卫健委", key(name))

    def stated(source, quote):
        # Never authorize a fragment cut from a sentence, e.g. after a negation.
        text = key(quote).strip("“”「」")
        return bool(text) and text in [key(source[5]), *re.split(r"(?<=。)", key(source[5]))]

    # Only the sources of accepted findings can justify local guidance.
    # A matching directory entry can be present even after a correction.
    rows, historical = [], []
    for row in references:
        if row["status"] == "verified":
            past = bool(row.get("previous"))
            (historical if past else rows).append((row["id"], "previous" if past else "online", row["organization"],
                                                   row["title"], row["checked_at"][:10], row["summary"]))
        elif row["status"] == "excerpt" and row.get("topic") == "discovery" and row.get("quote"):
            # Do not insert external prose into a reviewed recommendation.
            historical.append((row["id"], "past_excerpt" if row.get("previous") else "excerpt",
                               row["organization"], row["title"], row["checked_at"][:10], ""))
    for finding in findings:
        for ref in finding["source_refs"]:
            source = ref["source"]
            rows.append((source["source_id"], "local", source["publisher"], source["title"],
                         source["checked_on"], source["verified_summary"]))

    rows.extend(historical)
    bindings, output = [], []
    attribution = r"[，,:：\s]*的?(?:明确)?(?:推荐|建议|要求|指出|表示|强调|规定)[：，:]?(.*)$"
    for line in answer.split("\n"):
        plain = re.sub(r"[*_`]", "", line).strip()
        # A publisher alone does not establish *what* it recommended.
        # Require a traceable title or a verbatim excerpt of a verified summary.
        credit = re.search(r"(?:^|[。！？，；])(?:据|根据|参考|依据|按|遵循)?"
                           r"([^，。！？：、|《》]{2,45}?(?:卫健委|委员会|卫生健康委|学会|协会|分会|研究院|"
                           r"组织|疾控中心|指南|共识)|[A-Z]{2,10})" + attribution, plain.lstrip("- "))
        if credit:
            owner, quoted = credit.groups()
            matches = [r for r in rows if publisher_key(r[2]) == publisher_key(owner) and r[1] == "online"
                       and stated(r, quoted)]
            if not matches:
                return None
            bindings.append({"id": matches[0][0], "origin": "online"})
        for match in re.finditer(r"《((?:[^《》\n]|《[^《》\n]+》)+)》", plain):
            label, title = match[0], match[1]
            before, suffix = plain[:match.start()].lstrip("- "), plain[match.end():].strip()
            prefix = re.split(r"[，。！？：:；;|]", before)[-1].strip()
            owner = re.sub(r"^(?:据|根据|参考|依据|参照|按|引用|来源|来自)", "", prefix).strip()
            prior = owner.startswith(("上次核对", "上轮核对"))
            local = owner.startswith("本地资料")
            owner = re.sub(r"^(?:上次核对|上轮核对|本地资料)(?:的)?", "", owner).removesuffix("的")
            matches = [r for r in rows if key(title) in {key(r[3]), key(r[3].removesuffix("公开引言"))}
                       and (not prior or r[1] in {"previous", "past_excerpt"})
                       and (not local or r[1] == "local")
                       and (not owner or publisher_key(owner) == publisher_key(r[2]))]
            if not matches:
                return None
            stated_claim = re.match(attribution, suffix.lstrip("，,：: "))
            if stated_claim and not stated(matches[0], stated_claim[1]):
                return None
            identity, origin, publisher, _, checked, summary = matches[0]
            bindings.append({"id": identity, "origin": origin})
            heading = before.strip() == prefix and not suffix.strip(" ：:。")
            if origin in {"excerpt", "past_excerpt"}:
                if not heading:
                    return None
                when = "上次" if origin == "past_excerpt" else "本轮"
                line = f"{when}仅取得{publisher}的原文片段（{checked}），请在资料卡查看原文及上下文。"
                continue
            if origin == "online" and not heading:
                continue
            where = {"local": "本地资料", "previous": "上次核对的资料", "online": "本轮核对的资料"}[origin]
            if heading:
                # A bare heading above a list/table must not attribute every
                # example below it to a publisher. Use only the audited summary.
                line = f"**{where}**　{publisher}{label}（{checked} 核对）。{summary}"
                if suffix.endswith(("：", ":")):
                    line += "\n\n以下为一般建议，具体举例仅供参考。"
            else:
                line = line.replace(label, f"{label}（{where}，{checked}）", 1)
        output.append(line)
    return "\n".join(output), bindings


def _checked_receipt(profile, checked, supported, reference, conflicts):
    """A program receipt only after an unsafe final draft has exhausted its turn."""
    lines = ["**系统核对记录**　完整答复未能核实，以下仅列已核对的资料和判断范围。"]
    for row in checked:
        obs = row["observation"]
        comparison = _report_comparison(profile, obs)
        if comparison:
            if (isinstance(reference, dict) and obs.get("source_path") in {"labs.0", "labs.0.value"}
                    and obs.get("reference_range") and obs["reference_range"] == reference.get("reference_range")):
                lines.append("这是同一份报告的读数更正。旧读数不再用于判断，不能据此推断病情变化。")
            lines.append(comparison)
        titles = list(dict.fromkeys(item["source"]["title"] for item in row["source_refs"]
                                   if item["rule_id"] != "urate_diet"))
        origin = "、".join(titles)
        condition = ("本次采血是否空腹仍需核实。" if obs["domain"] == "uric_acid"
                     and obs.get("measurement") == "unknown" and row.get("flag") else "")
        lines.append(f"**判定依据**　{row['claim']}{condition}（本地资料《{origin}》）")
    if any(signal.code == ConflictCode.PSEUDOSCIENCE_DETECTED for signal in conflicts):
        lines.append("**待核实的说法**　本轮依据中可以查看原话出处。这些说法的可靠性仍待核实，"
                     "不能据此排除风险或取消复查。")
    # Model-written signal details and a rejected draft are not clinical
    # evidence. Preserve the separately verified restrictions, including
    # rechecked safety constraints from other domains.
    for row in supported:
        if row["foods"]:
            title = next(ref["source"]["title"] for ref in row["source_refs"] if ref["rule_id"] == "urate_diet")
            lines.append(f"**饮食提醒**　避免{row['foods'][0]}。" + "".join(row["redlines"]) + f"（本地资料《{title}》）")
        else:
            lines.extend(row["redlines"])
    moves = list(dict.fromkeys(move for row in supported for move in row["movements"]))
    limits = "当前仍需暂避" + "、".join(moves) + "。" if moves else ""
    lines.append("**运动**　" + limits + "本轮未完成运动安全评估。仅凭检验值无法判断适合的强度，还要结合当前症状、伤病和准备做的运动。")
    lines.extend(note for row in supported for note in row["clinic"])
    if any(signal.code == ConflictCode.MISSING_CRITICAL_LAB for signal in conflicts):
        lines.append("另有检验资料待核实，请对照原件和就诊记录确认。")
    lines.append("已有医嘱仍需遵循。")
    return "\n\n".join(dict.fromkeys(lines))


def active_findings(current, retained=()):
    """Select a single effective observation per subject and domain from checked receipts."""
    # 跨轮当前输入仍可更正或恢复旧结论；同轮无数值伴随症状不应盖掉已核验化验值。
    by_domain = {}
    for finding in retained:
        obs = finding["observation"]
        by_domain[(obs["domain"], obs["subject"])] = finding
    current_by_domain = {}
    for finding in current:
        obs = finding["observation"]
        key = (obs["domain"], obs["subject"])
        existing = current_by_domain.get(key)
        existing_obs = existing.get("observation", {}) if existing else {}
        preserves_verified_value = (
            existing is not None
            and existing_obs.get("polarity") == "present"
            and (existing_obs.get("value") is not None or existing_obs.get("systolic") is not None)
            and obs.get("polarity") == "negated"
            and obs.get("value") is None
            and obs.get("systolic") is None
            and obs.get("source_path") is None
        )
        # A history and a current finding can arrive together in either order.
        # Historical context does not supersede a current observation.
        background = (obs.get("timing") == "historical" and existing_obs.get("timing") == "current")
        if not (preserves_verified_value or background):
            current_by_domain[key] = finding
    by_domain.update(current_by_domain)
    return list(by_domain.values())


def run(profile: UserHealthProfile, context: BlackboardContext):
    rules, sources, version = load_knowledge()
    source_state = field_source_state(profile, context, ExpertId.RISK_AUDITOR)
    blocked = set(source_state.blocked_fields)
    skill = load_skill("risk_auditor")
    source_texts = user_sources(profile, context.memory_hints.get("conversation_history", []))
    previous = context.latest_artifacts.get(ExpertId.RISK_AUDITOR)
    previous_metadata = getattr(previous.structured_artifact, "assessment_metadata", {}) if previous else {}
    previous_metadata = previous_metadata if isinstance(previous_metadata, dict) else {}
    old_hashes = set(previous_metadata.get("_b_user_source_hashes", []))
    previous_snapshot = previous_metadata.get("_b_input_snapshot", {})
    solo = context.memory_hints.get("expert_thread") is True and not context.memory_hints.get("team_assignment")
    reference = context.memory_hints.get("same_report_reference") if solo else None
    old_raw_hash = previous_snapshot.get("raw_text_sha256") if isinstance(previous_snapshot, dict) else None
    if old_raw_hash:
        old_hashes.add(old_raw_hash)
    blocked_hashes = {key: list(value) for key, value in previous_metadata.get("_b_blocked_source_hashes", {}).items()
                      if key in blocked and isinstance(value, list)}
    for root in blocked:
        if root not in blocked_hashes or root in source_state.changed_fields:
            blocked_hashes[root] = sorted(set(blocked_hashes.get(root, [])) | old_hashes)
    # 只拦截已经知道过期的原来源。无关 stale 或缺少旧快照不能否定用户的新陈述。
    fresh_sources = [text for text in source_texts if sha256(text.encode("utf-8")).hexdigest() not in old_hashes]
    verified_domains: set[str] = set()
    verified_observations: list[dict[str, Any]] = []
    boundary_bindings = []
    review = context.memory_hints.get("planning_review")

    def execute_risk_tool(name, args):
        if review and name == PLANNING["name"]:
            return check_scope(args, profile, review)
        if name == "report_boundary_signals":
            if solo and current_artifact_id().startswith("risk_auditor_single_"):
                current = user_sources(profile)
                for index, signal in enumerate(args["signals"]):
                    source_index = signal.get("source_index")
                    if not quote_is_grounded(signal.get("quote"), current):
                        continue
                    if not quote_is_grounded(signal["quote"], source_texts, source_index):
                        raise ValueError("所引说法与指定原话位置不符")
                    # Bind a genuinely repeated assertion to this turn, even
                    # if its original chronological position differs on replay.
                    local_index = next(i for i, text in enumerate(current) if signal["quote"] in text)
                    current_position = source_texts.index(current[local_index]) if current[local_index] in source_texts else None
                    if current_position != local_index or source_index not in {local_index, None}:
                        boundary_bindings.append({"index": index, "submitted_source_index": source_index,
                                                  "current_source_index": current_position,
                                                  "bound_to": _user_source_ref(signal["quote"], current, local_index, profile),
                                                  "quote_sha256": sha256(signal["quote"].encode()).hexdigest()})
                        if source_index is not None:
                            signal["source_index"] = local_index
            args["verified_observations"] = [dict(item) for item in verified_observations]
        result = execute_tool(name, args, profile, source_texts=source_texts, blocked_fields=blocked,
                              fresh_source_texts=fresh_sources, blocked_source_hashes=blocked_hashes,
                              verified_domains=verified_domains)
        if name == "validate_health_observations":
            for finding in result.get("findings", []):
                observation = finding.get("observation", {})
                if observation.get("value") is not None or observation.get("systolic") is not None:
                    verified_domains.add(observation["domain"])
                    verified_observations.append(dict(observation))
        return result
    condition_replan = ("constraints" in source_state.changed_fields
                        or bool(context.stale_judgment_ids and profile.constraints)
                        or bool(previous and profile.constraints and not previous_snapshot))
    receipt_retry = False
    clearance_rejected = False
    source_rejected = False
    def post_answer_guard(answer_text, runtime_trace):
        nonlocal receipt_retry, clearance_rejected, source_rejected
        if solo and _unsupported_clearance(answer_text):
            clearance_rejected = True
            return ("请撤回缺少个体依据的就诊、随访安排或排除疾病结论。只说本次核实了什么，"
                    "更正时仅撤回依赖旧读数的判断，不能另定复查周期，保留仍待核实的事项。")
        if reference and not any(
                obs.get("source_path") in ("labs.0", "labs.0.value") and obs.get("subject") == "self"
                and obs.get("timing") == "current" and obs.get("polarity") == "present"
                for obs in verified_observations):
            return ("更正后的本人检验结果尚未核准。按本轮 labs 的项目、结果和单位调用 "
                    "validate_health_observations，不能直接采用旧判断或仅凭范围作答。")
        pending, visit = _pending_receipts(runtime_trace)
        if pending or (visit is not None and visit.get("status") != "ready"):
            if receipt_retry:
                # Publication below reports only the unresolved tool outcomes.
                # Do not enter a second guard loop for the same missing record.
                return None
            receipt_retry = True
            prompts = []
            if pending:
                prompts.append("检验来源未通过。请按当前画像和下列字段重新调用 validate_health_observations，"
                               "确认主体、时间、检查场景，不能沿用之前的数值。"
                               + json.dumps(list(pending.values()), ensure_ascii=False))
            if visit is not None and visit.get("status") != "ready":
                prompts.append("就诊要点尚未生成。请用用户就诊请求的连续原话作为 concern 重新调用 build_visit_brief。"
                               "无法核对时说明尚未生成，不声称已建档或已预约。")
            return "\n".join(prompts)
        if context.memory_hints.get("group_discussion") and profile.labs and not receipt_retry:
            expected = {lab_domain(lab.name) for lab in profile.labs} & {"uric_acid", "glucose"}
            if expected and not any(e.get("tool") == "validate_health_observations" for e in runtime_trace):
                receipt_retry = True
                return ("当前画像已有适用的检验资料。先用 validate_health_observations 核对与本次判断相关的"
                        "本人读数、单位和来源，不能只靠筛查或检索。若不适用请说明，不猜值或重复追问。")
        if condition_replan and not (review and scope_receipt(runtime_trace)
                                     and not (profile.labs or profile.health_flags or previous_metadata.get("confirmed_findings"))):
            checks = [item for item in runtime_trace if item.get("kind") == "tool_call"
                      and item.get("tool") == "validate_health_observations"
                      and item.get("result", {}).get("status") in {"checked", "no_verified_observations"}]
            if not checks:
                return "条件已更新。请完整重查当前画像和所有用户原话，调用 validate_health_observations，保留仍有效旧风险并核验新增条件后再答复。"
            if previous is None:
                # A may remove an invalidated prior artifact from context.
                # Current structured measurements must still be reviewed.
                expected = {kind for lab in profile.labs
                            if (kind := lab_domain(lab.name)) in {"uric_acid", "glucose"}}
                checked = {finding["observation"]["domain"] for event in checks
                           for finding in event["result"].get("findings", [])}
                if expected - checked:
                    return "旧产物暂不在上下文中，但当前 labs 仍含未复核指标。请提交仍有效的全部检查观测，不能只核查新增条件。"
        if solo:
            proposed = [row for event in runtime_trace if event.get("tool") == "validate_health_observations"
                        for row in event.get("result", {}).get("findings", [])]
            public = reference_metadata(runtime_trace, previous=None if alerts or changed_report else previous_metadata)
            if _bind_publications(answer_text, proposed, public["health_references"]) is None:
                source_rejected = True
                return ("答复中的题名、机构或推荐内容与可核对的出处不符。采用资料时用《完整题名》单独一行，"
                        "限本轮核准观测的本地资料或已核对的公开摘要。一般建议单独说明，不能归为机构推荐。")
        return None
    notes = []
    if solo:
        notes.append(
            "独立风控单聊。能直接答清的普通问题不凑工具。需要核查时，首个响应一次并列发出所有仅依赖现有资料的"
            "必要工具，按 check_red_flags、validate_health_observations、规则和所需出处、report_boundary_signals "
            "的顺序放在同一批。仅依赖用户原话的误导或越界信号也在首批一次提交，分别摘录原话；"
            "区分用户猜测和误导性断言，不把疑问定为伪科学。仅上轮出现的争议说法不作新信号，若本轮重提请引本轮原话。"
            "系统传入先前核准的观测，不自行填写 verified_observations。"
            "确实依赖新回执的判断须等结果，不能预报成功。读完回执即以本人身份答复，勿重复查询。"
            "观测优先指向当前 labs 的 labs.i.value，source_value 和 value 都用本次数字，单位与参考区间逐字取自同一行。"
            "reference_range 为空时省略此参数，不能从历史补填。报告范围与规则各说明适用条件。"
            "用户只否认一个症状时保留原范围。区分本地规则、在线核过的段落和一般建议，不把整份答复归给某一来源。")
        if reference:
            notes.append("这是用户明确更正同一份报告的结果，原范围由本人确认未变。请核对当前 labs，"
                         "先说明旧判断中哪些不再成立，勿解读成两次检验的升降或自行解除其他限制。"
                         "只撤回由旧读数触发的建议，不能据此改为常规体检、确定个体复查周期或取消已有医嘱。")
    if context.memory_hints.get("previous_published_turn") or context.memory_hints.get("conversation_history"):
        notes.append("先辨认当前追问。仅补充测量地点、说明之后的安排或调整提醒时，简短接住该信息即可。"
                     "这不等于要求重判旧读数或取消医学复查，不要重新抽取旧值或索要用户已经给出的信息。"
                     "档案写入和提醒的实际变更以页面回执为准，不自行声称更新成功。"
                     "若确实要作新判断，临床数值只能用当前可核对的用户引文或结构化资料；"
                     "前轮对话和长期档案中的数字不可改挂在新句子上。")
    if not current_artifact_id().startswith("risk_auditor_single_") and not context.memory_hints.get("expert_thread"):
        request = ("需要别的专业判断时直接提出具体问题。" if context.memory_hints.get("group_discussion")
                   else "不转介同事。")
        notes.append("你的专业意见对用户可见。是否还需其他专家取决于核对结果和本轮分工。"
                     f"只说健康风险方面有用的增量，不复述计划，{request}"
                     "日常安排若无具体健康主诉，直接用一两句自然语言交代未知即可，"
                     "不为填表调用工具，不提交空观测或边界信号，也不把未提供体检资料当成异常。")
        if context.memory_hints.get("group_discussion"):
            notes.append("用户问到当前不适、医嘱限制、恢复活动或需要暂缓时，先调用 check_red_flags 做本轮核对。"
                         "筛查与资料检索不能代替个人风险核验。有适用的结构化观测时用 validate_health_observations 核实，"
                         "不支持的情况不硬套规则。没有检出急症也不能据此批准恢复。若只是普通生活安排，无需额外检查。")
            notes.append("确有缺项要问本人时，missing_critical_lab 的 follow_up 写成一句完整的口语问句。"
                         "发言里直接原样问这一句，不要换个说法再问。该限制只影响相关判断。")
    if review:
        tasks = "、".join(review["tasks"])
        notes.append(f"本次正式委托需要你在发言前用 review_planning_scope 核对 {tasks}。"
                     "仅做急症筛查、说没发现异常、邀请同事都不能替代分项核验。可与独立检查一批发起。"
                     "按用户实际情况区分哪些常规安排能继续，哪些还缺医疗判断。缺少无关体检资料不必暂停。"
                     "观测来源选逐字原文或结构化字段其一。字段路径不确定就用原话，不猜字段。"
                     "专业判断依据不够的项填 defer，说明具体原因和下一步；有训练限制时同时标记 hold_activity。"
                     "不要向受限同事要求提交该项，仍可请其解释或帮助处理独立任务。")
        if review["prior_hold"]:
            notes.append("上轮活动尚待复评。新条件只有确实解决此前疑问才可能改变后续安排，旧计划不自动恢复。")
    if _replaced_domains(profile.raw_text):
        notes.append("用户已明确更正或撤回报告项目。按新值、单位和日期重查相关判断，不引用旧值或参考区间充当结果。手动健康标签与这次读数分开说明。")
    pending_correction = (context.memory_hints.get("team_assignment") or {}).get("unconfirmed_measurement")
    if pending_correction:
        notes.append("更正尚未核准。用工具独立核对已有原话、风险与缺失依据。不能沿用旧数、猜测单位、"
                     "宣布新值已确认、据此放宽限制或排除风险。保留其他独立的安全事项。")
    if condition_replan:
        notes.append("条件重算：不能只核查新句子。请对照当前 labs、health_flags、constraints 和全部用户原话，重新提交所有仍有效观测，明确更正或恢复项。")
    changed_report = report_transition(previous_snapshot, profile)
    alerts = safety_alerts(profile.raw_text, {})
    matches = resolve_safety_alerts(alerts)
    immediate = any(is_immediate_alert(rule["rule_id"]) for rule in matches.values())
    fallback = ("我这次没能完成可靠核对，无法据此诊断或判断个人用药。不要自行服用他人留下的处方药，"
                "也不要自行开始或调整药量。请让医生或药师结合原始报告核对。若出现明显不适，请及时就医。")
    if immediate:
        # No ordinary advice or remote request should delay or contradict emergency guidance.
        answer, trace, warnings = "", [], ["本轮优先提示紧急求助，其他咨询尚未完成。"]
    else:
        with reference_session(enabled=not alerts):
            answer, trace, warnings = run_model_tool_loop(
                profile, context, skill=skill, tools=tool_definitions() + ([PLANNING] if review else []),
                expert_id=ExpertId.RISK_AUDITOR,
                execute=execute_risk_tool,
                fallback=fallback,
                history=context.memory_hints.get("conversation_history", []),
                context_note="\n".join(notes),
                post_answer_guard=post_answer_guard,
            )
        warnings = list(warnings)
    pending, visit = _pending_receipts(trace)
    # A second ungrounded attempt must not turn into a success message.
    # Stop requesting corrections and report only what the tools established.
    if pending or (visit is not None and visit.get("status") != "ready"):
        notices = []
        if pending:
            labels = "、".join(row["name"] for row in pending.values())
            notices.append(f"{labels}的结果与来源未能核对，暂不能据此判断。请对照原件确认项目、数值和单位。")
        if visit is not None and visit.get("status") != "ready":
            notices.append("这次没能核对就诊缘由，尚未生成就诊要点。可以补充想告诉医生的情况。")
        warnings.extend(notices)
        if visit is not None and visit.get("status") == "ready" and not alerts:
            notices.append("已整理的就诊要点可在「提醒」查看。")
        answer = "\n\n".join(notices)
    if alerts:
        notice = "需要优先注意：\n" + "\n".join(f"• {item}" for item in alerts)
        answer = notice + ("\n\n" + answer if answer else "")
    current = [finding for item in trace if item.get("kind") == "tool_call"
               and item.get("tool") == "validate_health_observations"
               for finding in item.get("result", {}).get("findings", [])]
    for index, event in enumerate(trace):
        if event.get("kind") != "tool_call" or event.get("tool") != "validate_health_observations":
            continue
        receipt = event.get("result", {})
        errors, retry = receipt.get("rejected", []), receipt.get("retry_labs", [])
        if retry and len(errors) == len(retry) and all(item["domain"] not in pending for item in retry):
            continue  # The rejected attempt is retained in tool_trace. The correction passed.
        if errors and _corrected_source(event, (
                f for later in trace[index + 1:] if later.get("tool") == "validate_health_observations"
                for f in later.get("result", {}).get("findings", []))):
            continue
        warnings.extend("未纳入风险结论：" + reason for reason in errors)
    prior_findings = previous_metadata.get("confirmed_findings", []) if isinstance(previous_metadata, dict) else []
    replaced = _replaced_domains(profile.raw_text)
    retained = []
    retained_events = []
    # 前版只是待复核的输入，不能照搬旧计算或把过期字段当成已验证依据。
    for prior in prior_findings:
        if not isinstance(prior, dict) or not isinstance(prior.get("observation"), dict):
            continue
        old = prior["observation"]
        if changed_report:
            old = relocate_observation(previous_snapshot, profile, old)
            if old is None:
                continue
        if (old.get("subject") == "self" and old.get("domain") in replaced
                and not (old.get("source_path") or "").startswith(("health_flags.", "labs.", "constraints."))):
            # A current measurement or withdrawal takes precedence even when
            # the model does not re-submit an observation for that domain.
            continue
        arguments = {"observations": [old]}
        if prior.get("age_source") == "raw_text" and prior.get("age") is not None:
            arguments.update(age=prior["age"], age_quote=prior.get("age_quote"),
                             age_source_index=prior.get("age_source_index"), age_subject="self")
            arguments = {key: value for key, value in arguments.items() if value is not None}
        checked = execute_tool("validate_health_observations", arguments, profile,
                               source_texts=source_texts, blocked_fields=blocked,
                               fresh_source_texts=fresh_sources, blocked_source_hashes=blocked_hashes)
        retained.extend(checked["findings"])
        if checked["findings"]:
            retained_events.append({"kind": "tool_call", "tool": "validate_health_observations",
                                    "arguments": arguments, "result": checked, "origin": "prior_revalidation"})
        if checked["rejected"]:
            warnings.append("前版风险依据已变化或无法复核，相应限制未自动沿用。")
    if condition_replan or replaced or changed_report:
        trace = retained_events + trace
    all_findings = active_findings(current, retained)
    flags, redlines, foods, movements, clinic = [], [], [], [], []
    evidences, judgments, restrictions, supported = [], [], [], []
    artifact_ids = []
    conflicts = []
    for index, finding in enumerate(all_findings):
        warnings.extend(finding.get("warnings", []))
        rule_ids = finding.get("rule_ids", [])
        if not rule_ids or any(rule_id not in rules for rule_id in rule_ids):
            warnings.extend(item for item in [finding.get("claim"), *finding.get("clinic", [])] if item)
            if not finding.get("claim") and not finding.get("warnings"):
                warnings.append("该观测暂不在现有已核实规则覆盖范围内。")
            continue
        observation = RiskObservation.model_validate(finding["observation"])
        fact = _source_evidence(observation, index, source_texts)
        evidences.append(fact)
        input_ids = [fact.evidence_id]
        if observation.unit_quote is not None:
            unit_fact = evidence(ExpertId.RISK_AUDITOR, f"unit_fact_{index}", "USER_INPUT",
                                 _user_source_ref(observation.unit_quote, source_texts, observation.unit_source_index),
                                 observation.unit_quote)
            evidences.append(unit_fact)
            input_ids.append(unit_fact.evidence_id)
        if finding.get("age") is not None and observation.domain in {"uric_acid", "glucose", "blood_pressure"}:
            age_fact = evidence(ExpertId.RISK_AUDITOR, f"age_fact_{index}", "USER_INPUT",
                                "profile.age" if profile.age is not None else _user_source_ref(
                                    finding["age_quote"], source_texts, finding.get("age_source_index")),
                                str(profile.age) if profile.age is not None else finding.get("age_quote") or str(finding["age"]))
            evidences.append(age_fact)
            input_ids.append(age_fact.evidence_id)
        rule_evidence = {}
        for ref_index, rule_id in enumerate(rule_ids):
            rule = rules[rule_id]
            source = sources[rule["source_id"]]
            item = evidence(ExpertId.RISK_AUDITOR, f"rule_{index}_{ref_index}", "LOCAL_DB",
                            f"data/medical/rules.json#{rule_id}",
                            json.dumps({"rule_id": rule_id, "logic": rule["logic"],
                                        "preconditions": rule["preconditions"], "source_id": rule["source_id"],
                                        "locator": rule["source_locator"], "summary": source["verified_summary"],
                                        "limits": source["limits"]}, ensure_ascii=False))
            evidences.append(item)
            rule_evidence[rule_id] = item.evidence_id
        calculation_ids = []
        for calc_index, calculation in enumerate(finding.get("calculations", [])):
            item = evidence(ExpertId.RISK_AUDITOR, f"calc_{index}_{calc_index}", "TOOL_CALC",
                            f"validate_health_observations[{index}]", calculation)
            evidences.append(item)
            calculation_ids.append(item.evidence_id)
        if canonical_unit(observation.unit) == "mg/dL" and calculation_ids:
            conversion = evidence(ExpertId.RISK_AUDITOR, f"conversion_{index}", "LOCAL_DB",
                                  "data/medical/sources.json#CDC_UNIT_FACTORS",
                                  sources["CDC_UNIT_FACTORS"]["verified_summary"])
            evidences.append(conversion)
            calculation_ids.append(conversion.evidence_id)
        ids = [*input_ids, *rule_evidence.values(), *calculation_ids]
        artifact_ids.extend(ids)
        dependencies = finding["source_paths"]
        def judgment(scope, claim, relevant_ids=None):
            judgments.append({"node_id": result_id(f"risk_{index}_{scope}"),
                              "topic": f"{observation.domain}.{scope}", "claim": claim,
                              "evidence_ids": relevant_ids or ids,
                              "depends_on_constraints": dependencies})
        judgment("assessment", finding["claim"])
        supported.append(finding)
        if finding.get("flag"):
            flags.append(HealthFlag(finding["flag"]))
        redlines.extend(finding.get("redlines", []))
        foods.extend(finding.get("foods", []))
        movements.extend(finding.get("movements", []))
        clinic.extend(finding.get("clinic", []))
        if finding.get("foods"):
            diet_ids = [*input_ids, rule_evidence["urate_diet"]]
            judgment("diet", "避免动物内脏；限制酒精和含糖饮料，避免极端断食。", diet_ids)
            for strength, key, items in [("avoid", "avoid_food_tags", ["动物内脏"]),
                                         ("limit", "limit_food_tags", ["酒精", "含糖饮料"])]:
                restrictions.append({"scope": "diet", "strength": strength,
                                     "rule_ids": ["urate_diet"], "tags": rules["urate_diet"]["logic"][key],
                                     "items": items, "source_paths": dependencies,
                                     "evidence_ids": diet_ids, "claim": judgments[-1]["claim"]})
        if finding.get("movements"):
            load_rule = observation.domain + "_load"
            move_ids = [*input_ids, rule_evidence[load_rule]]
            claim = "当前暂避：" + "、".join(finding["movements"]) + "；按恢复情况重新评估。"
            judgment("movement", claim, move_ids)
            restrictions.append({"scope": "movement", "strength": "avoid", "rule_ids": [load_rule],
                                 "tags": [], "items": finding["movements"], "source_paths": dependencies,
                                 "evidence_ids": move_ids, "claim": claim})
        if finding.get("clinic"):
            judgment("follow_up", "；".join(finding["clinic"]))
    seen_boundary_signals = set()
    signal_specs = {"pseudoscience": (ConflictCode.PSEUDOSCIENCE_DETECTED, "HIGH", "请核实相关内容并回到有依据的健康信息。"),
                    "off_topic": (ConflictCode.OFF_TOPIC_DRIFT, "MEDIUM", "请回到用户当前的健康风险问题。"),
                    "missing_critical_lab": (ConflictCode.MISSING_CRITICAL_LAB, "HIGH", "请由医生结合原始检查资料核实缺少的关键项目。")}
    for event in trace:
        if event.get("kind") != "tool_call" or event.get("tool") != "report_boundary_signals":
            continue
        for signal in event.get("result", {}).get("signals", []):
            key = (signal.get("kind"), signal.get("quote"), signal.get("source_index"))
            if key in seen_boundary_signals:
                continue
            seen_boundary_signals.add(key)
            kind = signal["kind"]
            code, severity, resolution = signal_specs[kind]
            signal_evidence = [EvidenceItem.model_validate(row) for row in signal["evidence"]]
            evidences.extend(signal_evidence)
            artifact_ids.extend(signal["evidence_ids"])
            judgment_data = dict(signal["judgment"])
            if kind == "pseudoscience":
                # A model detail may be an assertion or its rebuttal. Retain
                # the original tool receipt but publish only the proven scope.
                judgment_data["claim"] = "已定位待核实的原话，不能据此认定说法属实或作为医疗建议。"
            if kind == "missing_critical_lab":
                clinic.append(signal["follow_up"])
                judgment_data["claim"] = signal["follow_up"]
            judgments.append(judgment_data)
            token = signal["evidence_ids"][0].rsplit("boundary_", 1)[-1].removesuffix("_input")
            conflicts.append(ConflictSignal(
                conflict_id=result_id(f"boundary_conflict_{token}"), code=code, severity=severity,
                raised_by=ExpertId.RISK_AUDITOR,
                description=f"需核实的用户原话：{signal['quote']}",
                suggested_resolution=resolution, evidence_ids=signal["evidence_ids"], status="OPEN"))
    if reviewed := scope_receipt(trace):
        # 发布校验与依据核验分开。被拒的发言不署专家名，已核验的分项回执可独立保留。
        if (trace[-1].get("kind") == "role_guard" and answer == fallback
                and not alerts and not pending and not pending_correction and not set(warnings) - {WITHHELD_NOTICE}):
            answer = review_claim(reviewed) + "。" + "".join(dict.fromkeys(clinic))
        proof = evidence(ExpertId.RISK_AUDITOR, "scope", "TOOL_CALC", PLANNING["name"],
                         json.dumps(reviewed, ensure_ascii=False))
        evidences.append(proof)
        artifact_ids.append(proof.evidence_id)
        judgments.append({"node_id": result_id("planning_scope"), "topic": "planning.scope",
                          "claim": review_claim(reviewed), "evidence_ids": [proof.evidence_id],
                          "depends_on_constraints": ["raw_text", "health_flags", "labs", "medications", "constraints"]})
    # 独立红旗继续优先交付；每条提醒只绑定实际匹配的安全规则，而不是整个库版本。
    if alerts:
        for index, alert in enumerate(alerts):
            matched = matches.get(alert)
            if not matched:
                warnings.append(alert)
                continue
            fact = evidence(ExpertId.RISK_AUDITOR, f"alert_input_{index}", "USER_INPUT", "profile.raw_text", profile.raw_text)
            local = evidence(ExpertId.RISK_AUDITOR, f"alert_rule_{index}", "LOCAL_DB",
                             "data/medical/consultation_safety.json#" + matched["rule_id"],
                             json.dumps(matched, ensure_ascii=False))
            evidences.extend([fact, local])
            ids = [fact.evidence_id, local.evidence_id]
            artifact_ids.extend(ids)
            redlines.append(alert)
            judgments.append({"node_id": result_id(f"risk_alert_{index}"), "topic": "acute.follow_up",
                              "claim": alert, "evidence_ids": ids, "depends_on_constraints": ["raw_text"]})
    warnings = list(dict.fromkeys(warnings))
    brief = visit.get("brief") if visit and visit.get("status") == "ready" else None
    artifact = RiskArtifact(risk_flags=list(dict.fromkeys(flags)), redlines=list(dict.fromkeys(redlines)),
                            contraindicated_foods=list(dict.fromkeys(foods)),
                            contraindicated_movements=list(dict.fromkeys(movements)),
                            uncertainty_clinic_list=list(dict.fromkeys(clinic)),
                            assessment_metadata={"mode": "safety_check" if immediate else "model_tool_loop",
                                                 **({"reason": "red_flag"} if immediate else {}),
                                                 "data_version": version,
                                                 **reference_metadata(
                                                     trace, previous=None if alerts or changed_report else previous_metadata),
                                                 **({"visit_brief": brief} if brief and not alerts else {}),
                                                 "tool_trace": trace, "warnings": warnings,
                                                 **({"boundary_bindings": boundary_bindings} if boundary_bindings else {}),
                                                 **({"same_report_reference": reference} if reference else {}),
                                                 "confirmed_findings": supported, "restrictions": restrictions,
                                                 "_b_input_snapshot": input_profile_snapshot(profile, ExpertId.RISK_AUDITOR),
                                                 "_b_user_source_hashes": [sha256(text.encode("utf-8")).hexdigest() for text in source_texts],
                                                 "_b_blocked_source_hashes": blocked_hashes,
                                                 "field_source_state": {"blocked_fields": sorted(blocked),
                                                                        "ambiguous_fields": []},
                                                 "diagnostic_status": "not_a_diagnosis"})
    if solo and not alerts and not pending and not pending_correction and answer != fallback:
        # Recheck against the final set after same-domain replacement. The raw
        # model draft remains in the trace even when a citation is qualified.
        publication = _bind_publications(answer, supported, artifact.assessment_metadata["health_references"])
        if publication is None:
            source_rejected, answer = True, fallback
        else:
            answer, bindings = publication
            if bindings:
                artifact.assessment_metadata["publication_sources"] = bindings
    if (clearance_rejected or source_rejected) and answer == fallback and not alerts and not pending:
        # An exhausted turn can still expose its verified checks. Never promote
        # a prior observation or imply the assistant successfully re-answered.
        checked = [row for row in supported if row["calculations"] and row["observation"]["subject"] == "self"
                   and any(row is observation for observation in current)]
        if checked:
            artifact.assessment_metadata["answer_source"] = "verified_findings_only"
            answer = _checked_receipt(profile, checked, supported, reference, conflicts)
        if source_rejected:
            artifact.assessment_metadata["publication_source_rejected"] = True
            answer = "答复中有资料出处未能核实，相关归因未采用。\n\n" + answer
    if pending_correction and not alerts:
        # 自由答疑可能将条件性参照说成已确认。此时只向用户交付确实核过的限制与待确认事项。
        # 不更动独立的证据、条件性计算或其他风险判断，仍交给引擎正常复核。
        answer = "\n\n".join(dict.fromkeys([
            "更正的检验资料还没核实，暂不能根据这次更改作判断。", *redlines, *clinic,
        ]))
    result = build_expert_result(ExpertId.RISK_AUDITOR, artifact, answer,
                                 evidences=evidences, judgments=judgments, conflicts=conflicts,
                                 uncertainties=warnings,
                                 artifact_evidence_ids=list(dict.fromkeys(artifact_ids)))
    return with_source(context, result, trace, answer)
