"""Web 单专家续聊。只消费本会话的用户来源及上次可用产物。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from uuid import uuid4

from agents.live_runtime import report_turn_progress
from agents.medical_common import evidence, input_profile_snapshot, model_turn_budget, result_id, user_sources
from agents.safety_redflags import is_immediate_alert, resolve_safety_alerts, safety_alerts
from core.artifacts import ArtifactSlot, artifact_scope, build_expert_result, canonical_result
from core.isolation import business_fields
from core.mock_experts import MockRegistry
from core.model_client import ModelCallError, ModelCallTimeout, ModelConfigError, install_manager
from core.profile import ProfileManager
from core.profile_extract import extract_entry_profile, numbers, verify_entry_provenance
from core.report_state import apply_report, effective_report_rows, relevant_history
from tools.report_text import report_changes
from core.schemas import (
    BlackboardContext, ConflictSignal, EvidenceItem, ExpertId, ExpertResult, FitnessArtifact,
    JudgmentNode, LatestArtifact, NutritionArtifact, RiskArtifact, UserHealthProfile,
)
from core.service import EngineService


def _emergency_proof(profile, history, result) -> tuple[EvidenceItem, ...]:
    """只接受本人已命中的紧急规则，或能用原话复算的运动急症工具。"""
    plan = result.structured_artifact
    audit = getattr(plan, "planning_audit", None) or getattr(plan, "assessment_metadata", None) or {}
    if audit.get("reason") != "red_flag":
        return ()
    rules = resolve_safety_alerts(safety_alerts(profile.raw_text))
    own = {"data/medical/consultation_safety.json#" + rule["rule_id"]
           for text, rule in rules.items() if text == rule["message"] and is_immediate_alert(rule["rule_id"])}
    if own:
        proofs = [item for item in result.evidences if item.source_type == "LOCAL_DB" and item.source_ref in own]
        quotes = [item for item in result.evidences if item.source_type == "USER_INPUT"
                  and item.source_ref == "profile.raw_text" and item.snippet == profile.raw_text][:1]
    elif isinstance(plan, FitnessArtifact):
        from agents.live_fitness import is_personal_emergency
        # 同一会话的重复证据会被重新编号，按原始工具参数和实际引文复核。
        context = BlackboardContext(memory_hints={"conversation_history": history})
        if not is_personal_emergency(profile, context, plan):
            return ()
        active = {row["quote"] for row in audit["red_flag_check"]["arguments"]["findings"]
                  if row["subject"] == "self" and row["status"] == "current"}
        proofs = [item for item in result.evidences if item.source_type == "TOOL_CALC"
                  and item.source_ref == "agents.live_fitness.check_exercise_red_flags"]
        quotes = [item for item in result.evidences if item.source_type == "USER_INPUT" and item.snippet in active]
        if {item.snippet for item in quotes} != active:
            return ()
    else:
        return ()
    if not proofs or not quotes or any(item.verification_status != "VERIFIED" for item in proofs + quotes):
        return ()
    # 后续引用保留历史位置，不能把旧症状标成新问题里的原话。
    index = user_sources(profile, history).index(profile.raw_text)
    return tuple(proofs + [item.model_copy(update={
        "source_ref": f"conversation.user_input[{index}]", "evidence_id": item.evidence_id + ".historical",
    }) if item.source_ref == "profile.raw_text" else item for item in quotes])


@dataclass
class ExpertConversation:
    """一条会话只属于一个专家。调用成功后再由宿主一次性提交本轮。"""

    expert: ExpertId
    profile: UserHealthProfile | None = None
    flexible_window: bool = False
    previous: ExpertResult | None = None
    history: list[dict[str, str]] = field(default_factory=list)
    evidence: dict[str, EvidenceItem] = field(default_factory=dict)
    judgments: set[str] = field(default_factory=set)
    conflicts: dict[str, ConflictSignal] = field(default_factory=dict)
    emergency_proof: tuple[EvidenceItem, ...] = ()
    last_plan_day: str | None = None
    retired_answers: set[int] = field(default_factory=set)

    def history_for_turn(self, incoming: str) -> list[dict[str, str]]:
        messages = [row for i, row in enumerate(self.history) if i not in self.retired_answers]
        return relevant_history(messages, incoming)

    def review_report_pair(self, previous: ExpertResult | None) -> bool:
        """仅按同一会话的相邻原件核对。旧归档缺少核验依据时保留原状态。"""
        if self.expert != ExpertId.RISK_AUDITOR or not previous or not self.previous:
            return False
        audit = getattr(self.previous.structured_artifact, "assessment_metadata", None)
        if not isinstance(audit, dict) or not isinstance(audit.get("same_report_reference"), dict):
            return False
        try:
            return _verified_report_pair(self, previous, audit)
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError):
            return False

    @property
    def supersedes_previous_report(self) -> bool:
        if (self.expert != ExpertId.RISK_AUDITOR or not self.previous
                or len(self.history) - 3 not in self.retired_answers):
            return False
        audit = getattr(self.previous.structured_artifact, "assessment_metadata", None) or {}
        return bool(audit.get("same_report_reference") and audit.get("mode") == "model_tool_loop"
                    and not audit.get("reason") and not audit.get("pending_emergency"))

    def active_result(self) -> ExpertResult | None:
        """保留新轮实际核对过的资料，旧回执仍在存档，工作台和后续模型共用当前投影。"""
        if not self.supersedes_previous_report:
            return self.previous
        plan = self.previous.structured_artifact
        audit = plan.assessment_metadata
        refs = [row for row in audit.get("health_references", []) if not row.get("previous")]
        active = plan.model_copy(update={"assessment_metadata": {**audit, "health_references": refs}})
        return self.previous.model_copy(update={"structured_artifact": active})

    def retire_replaced(self, incoming: str, result: ExpertResult) -> None:
        """保留原话及审计历史。对已撤销的单聊答复，模型续聊与旧对话重开使用同一失效位置。"""
        artifact = result.structured_artifact
        audit = getattr(artifact, "planning_audit", None) or getattr(artifact, "assessment_metadata", None) or {}
        prior = {i for i, row in enumerate(self.history) if row["role"] == "assistant"}
        if (audit.get("reason") in {"red_flag", "follow_up_paused", "follow_up_unconfirmed"}
                or audit.get("pause_reason") == "prior_self_emergency" or audit.get("pending_emergency")):
            self.retired_answers.update(prior)
        elif report_changes(incoming):
            indexed = [dict(row, index=i) for i, row in enumerate(self.history)]
            retained = {row["index"] for row in relevant_history(indexed, incoming) if row["role"] == "assistant"}
            self.retired_answers.update(prior - retained)

    def commit(self, profile: UserHealthProfile, flexible: bool, result: ExpertResult) -> None:
        # 只在宿主确认提交时更新。答疑、家属消息、模型自行宣称恢复都不能解除。
        proof = _emergency_proof(profile, self.history, result)
        if proof:
            self.emergency_proof = proof
        if _has_schedule(result):
            plan = result.structured_artifact
            dates = (_training_dates(plan) if isinstance(plan, FitnessArtifact)
                     else [day for day, row in plan.daily_plans.items() if row.meals])
            if dates:
                self.last_plan_day = max(dates)
        self.retire_replaced(profile.raw_text, result)
        prior = self.previous
        self.profile, self.flexible_window, self.previous = profile, flexible, result
        self.history.extend([
            {"role": "user", "content": profile.raw_text},
            {"role": "assistant", "content": result.chat_message},
        ])
        if self.review_report_pair(prior):
            self.retired_answers.add(len(self.history) - 3)
        self.evidence.update((item.evidence_id, item) for item in result.evidences)
        self.judgments.update(item.node_id for item in result.judgments)
        self.conflicts.update((item.conflict_id, item) for item in result.conflicts)


def _training_dates(artifact: FitnessArtifact) -> list[str]:
    from agents.fitness_schedule import WEEKDAYS
    active = {slot.day_of_week for slot in artifact.exercise_sessions if not slot.date}
    dates = {slot.date for slot in artifact.exercise_sessions if slot.date}
    return sorted(day for day in artifact.daily_totals if day in dates or WEEKDAYS[date.fromisoformat(day).weekday()] in active)


@dataclass(frozen=True)
class _Calendar:
    today: date
    expired: bool
    selected: str | None

    @property
    def review_only(self):
        return self.expired and not self.selected


def _previous_reference(conversation):
    """只认上次本人原话和已核观测共同指向的唯一检验，排除正式报告及跨会话资料。"""
    from core.profile_extract import _lab_matches
    from tools.health_report import lab_domain
    from tools.risk_data import canonical_unit

    old, previous = conversation.profile, conversation.previous
    if (not old or not previous or previous.expert_id != ExpertId.RISK_AUDITOR
            or len(old.labs) != 1 or old.medications or effective_report_rows(old)
            or report_changes(old.raw_text) or len(conversation.history) < 2
            or conversation.history[-2] != {"role": "user", "content": old.raw_text}):
        return None
    lab = old.labs[0]
    interval = lab.reference_range
    if (not interval or old.raw_text.count(interval) != 1 or old.raw_text.count(lab.name) != 1
            or lab.is_abnormal is not None or not canonical_unit(lab.unit)
            or not any(_lab_matches(lab.model_dump(mode="json"), part) for part in old.raw_text.split(interval))):
        return None
    # 只迁移可以在原话中完整定位的有序区间，不换算或重写单位。
    limits = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*[-–—~～至]\s*(\d+(?:\.\d+)?)\s*(.*?)\s*", interval)
    if (not limits or not float(limits[1]) < float(limits[2])
            or limits[3] and canonical_unit(limits[3]) != canonical_unit(lab.unit)):
        return None
    if not limits[3]:
        tail = old.raw_text.partition(interval)[2]
        unit = re.match(r"\s*([µμa-zA-Z]+\s*/\s*[a-zA-Z]+)", tail)
        if unit and canonical_unit(unit[1]) != canonical_unit(lab.unit):
            return None
    audit = getattr(previous.structured_artifact, "assessment_metadata", {}) or {}
    if audit.get("_b_input_snapshot") != input_profile_snapshot(old, ExpertId.RISK_AUDITOR):
        return None
    for row in audit.get("confirmed_findings", []):
        item = row.get("observation", {})
        if (item.get("source_path") in ("labs.0", "labs.0.value") and item.get("subject") == "self"
                and item.get("polarity") == "present" and item.get("timing") == "current"
                and item.get("domain") == lab_domain(lab.name) and item.get("value") == lab.value
                and item.get("unit") == lab.unit and item.get("reference_range") in (None, interval)):
            return lab
    return None


def _corrected_reference(conversation, prior, profile, facts, hint):
    """只迁移有双重来源的区间。结果、单位及新状态必须来自本轮独立核准的 labs。"""
    from core.team_dialogue import _medication_request
    from tools.risk_data import canonical_unit

    old = conversation.profile
    if (not prior or not hint or len(facts.get("labs", ())) != 1 or len(profile.labs) != 1
            or profile.labs != facts["labs"] or profile.medications or _medication_request(profile.raw_text)
            or effective_report_rows(profile)
            or (old.age, old.sex) != (profile.age, profile.sex)):
        return profile, None
    lab = profile.labs[0]
    if (lab.name != prior.name or hint["name"] != lab.name or lab.reference_range is not None
            or lab.is_abnormal is not None or canonical_unit(lab.unit) != canonical_unit(prior.unit)
            or prior.value != hint["previous_value"] or prior.value == lab.value
            or sorted(numbers(profile.raw_text)) != sorted([prior.value, lab.value])):
        return profile, None
    sources = user_sources(profile, conversation.history_for_turn(profile.raw_text))
    if old.raw_text not in sources:
        return profile, None
    lead = {"source_index": sources.index(old.raw_text), "reference_range": prior.reference_range,
            "unchanged_quote": hint["unchanged_quote"], "name": lab.name}
    updated = lab.model_copy(update={"reference_range": prior.reference_range})
    return profile.model_copy(update={"labs": [updated]}), lead


def _checked_reading(result, lab):
    """必须是本轮工具核准的同一条观测，不能仅凭结论文字、引用或前版复算。"""
    from tools.health_report import lab_domain

    audit = result.structured_artifact.assessment_metadata
    if audit.get("mode") != "model_tool_loop" or audit.get("reason") or audit.get("pending_emergency"):
        return False
    for finding in audit["confirmed_findings"]:
        observation = finding["observation"]
        path = observation.get("source_path")
        if (path not in ("labs.0.value", "labs.0") or observation.get("subject") != "self"
                or observation.get("polarity") != "present" or observation.get("timing") != "current"
                or observation.get("domain") != lab_domain(lab.name) or observation.get("unit") != lab.unit
                or observation.get("reference_range") not in (None, lab.reference_range)
                or type(observation.get("value")) not in (int, float) or observation["value"] != lab.value):
            continue
        source = lab.value if path == "labs.0.value" else lab.model_dump(mode="json")
        if observation.get("source_value") != source or isinstance(observation["source_value"], bool):
            continue
        if not any(e.source_type == "USER_INPUT" and e.source_ref == "profile." + path
                   and e.verification_status == "VERIFIED" and e.created_by == ExpertId.RISK_AUDITOR
                   and json.loads(e.snippet) == {"source_path": path, "source_value": source}
                   for e in result.evidences):
            continue
        if any(event.get("kind") == "tool_call" and event.get("tool") == "validate_health_observations"
               and not event.get("origin") and event["result"].get("status") == "checked"
               and finding in event["result"]["findings"] for event in audit["tool_trace"]):
            return True
    return False


def _verified_report_pair(conversation, previous, audit):
    """入口负责理解同一报告的更正意图。这里复核版本、来源、观察对象和受影响的唯一读数。"""
    from core.profile_extract import _lab_matches
    from tools.risk_data import canonical_unit

    profile, result, history = conversation.profile, conversation.previous, conversation.history
    if (previous.expert_id != conversation.expert or result.expert_id != conversation.expert
            or result.revised_from != previous.artifact_id or result.artifact_version != previous.artifact_version + 1
            or len(history) < 4 or len(history) != 2 * result.artifact_version
            or history[-3:] != [{"role": "assistant", "content": previous.chat_message},
                                {"role": "user", "content": profile.raw_text},
                                {"role": "assistant", "content": result.chat_message}]
            or len(profile.labs) != 1 or profile.medications or effective_report_rows(profile)
            or report_changes(profile.raw_text)
            or audit["_b_input_snapshot"] != input_profile_snapshot(profile, conversation.expert)):
        return False
    snapshot = previous.structured_artifact.assessment_metadata["_b_input_snapshot"]
    old = UserHealthProfile(raw_text=history[-4]["content"], **snapshot["fields"])
    before = replace(conversation, profile=old, previous=previous, history=history[:-2])
    prior = _previous_reference(before)
    lab = profile.labs[0]
    hint = audit["same_report_reference"]
    if (not prior or prior.value == lab.value or (old.age, old.sex) != (profile.age, profile.sex)
            or not prior.name == lab.name == hint["name"] or lab.is_abnormal is not None
            or canonical_unit(lab.unit) != canonical_unit(prior.unit)
            or not prior.reference_range == lab.reference_range == hint["reference_range"]
            or not hint["unchanged_quote"].strip() or profile.raw_text.count(hint["unchanged_quote"]) != 1
            or sorted(numbers(profile.raw_text)) != sorted([prior.value, lab.value])
            or not _lab_matches(lab.model_dump(mode="json"), profile.raw_text, profile.raw_text)):
        return False
    index = hint["source_index"]
    sources = user_sources(profile, before.history_for_turn(profile.raw_text))
    return (type(index) is int and 0 <= index < len(sources) and sources[index] == old.raw_text
            and audit["_b_user_source_hashes"][index] == snapshot["raw_text_sha256"]
            and snapshot["raw_text_sha256"] in audit["_b_blocked_source_hashes"]["labs"]
            and "labs" in audit["field_source_state"]["blocked_fields"]
            and _checked_reading(previous, prior) and _checked_reading(result, lab))


def _profile(runtime, conversation, submitted, scope, *, immediate, today, memory_turn=None):
    # 只接受画像业务字段。客户端不能借扩展字段提交历史、核验证明或身份给模型。
    supplied = {k: v for k, v in business_fields(submitted).items()
                if k in submitted.model_fields_set and k != "user_id"}
    current = ProfileManager.start(UserHealthProfile.model_validate(supplied), today=today)
    old = conversation.profile
    flexible = conversation.expert in {ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE} and (
        not submitted.plan_start_date if old is None or "plan_start_date" in supplied
        else conversation.flexible_window)
    expired = bool(conversation.last_plan_day and conversation.last_plan_day < today.isoformat())
    resolve_calendar = flexible and (conversation.expert == ExpertId.FITNESS_SCHEDULE or expired or not old)
    manager = runtime.model_manager
    prior = None
    if not immediate and manager.extract_profile and not isinstance(runtime.engine.registry, MockRegistry):
        if (conversation.expert == ExpertId.RISK_AUDITOR and "labs" not in supplied
                and not report_changes(submitted.raw_text)):
            prior = _previous_reference(conversation)
        recent = (conversation.history_for_turn(submitted.raw_text)[-4:] if memory_turn else [])
        from core.commissions import solo_turn
        solo = solo_turn.get()
        if solo:
            solo["today"] = today
        extract_entry_profile(current, model_manager=manager, ledger=manager.bind(scope), solo=solo,
                              resolve_calendar=resolve_calendar, renew_calendar=resolve_calendar and expired,
                              resolve_duration=conversation.expert != ExpertId.RISK_AUDITOR,
                              memory_turn=memory_turn, solo_risk_reference=prior is not None,
                              conversation=[{"role":row["role"],"content":row["content"][:360]} for row in recent])
    accepted = verify_entry_provenance(current.profile)["accepted_paths"]
    facts = {key: getattr(current.profile, key) for key in accepted}
    base = old or current.profile
    data = business_fields(base)
    # 复用引擎的同名化验/同一固定日程更正语义。普通提问不写入 constraints。
    if facts:
        patch = ProfileManager(base).incremental_patch(submitted.raw_text, facts)
        data.update({name: getattr(patch, name) for name in facts if name != "constraints"})
        if "constraints" in facts:
            data["constraints"] = list(dict.fromkeys([*base.constraints, *facts["constraints"]]))
    if "daily_budget_rmb" not in facts and "daily_budget_rmb" not in supplied:
        # 沿用会诊路径的明确金额补丁，无法无歧义核对的表达继续交给专家。
        amount = current.patch_from_text(submitted.raw_text)
        if "daily_budget_rmb" in amount.model_fields_set:
            data["daily_budget_rmb"] = amount.daily_budget_rmb
    data.update(supplied)
    provenance = (current.profile.model_extra or {}).get("entry_provenance", {})
    calendar = provenance.get("calendar", {}) if resolve_calendar else {}
    selected = calendar.get("plan_start_date")
    if "duration" in provenance or (expired and selected):
        data["plan_days"] = current.profile.plan_days
    if not flexible and data.get("plan_start_date"):
        # 过期表单必须由用户重新指定，不能借日历抽取改动。
        first = data["plan_start_date"]
        if date.fromisoformat(first) + timedelta(days=(data.get("plan_days") or 7) - 1) >= today:
            selected = first
    if resolve_calendar and conversation.expert == ExpertId.FITNESS_SCHEDULE:
        # 表单未锁定时才接受本轮核验过的首日。无新日期的追问沿用有效窗口。
        anchor = data.get("plan_start_date")
        if selected or not anchor or expired or date.fromisoformat(anchor) + timedelta(days=(data.get("plan_days") or 7) - 1) < today:
            data["plan_start_date"] = current.profile.plan_start_date
    elif flexible or not data.get("plan_start_date"):
        # 营养自由日期模式里，profile 记录日历当天，实际周首日来自上次正式餐单。
        data["plan_start_date"] = selected or today.isoformat()
    active = apply_report(UserHealthProfile.model_validate(data), submitted.raw_text)
    reference = None
    if prior and provenance.get("same_report_reference"):
        active, reference = _corrected_reference(conversation, prior, active, facts, provenance["same_report_reference"])
    return active, flexible, _Calendar(today, expired, selected), reference


def _fresh_menu(profile, previous, *, start=None):
    """保留有原话依据的长期限制，不跨期复制餐位、锁定、旧估算或旧回执。"""
    from agents.live_nutrition import _empty_artifact
    fresh = _empty_artifact(profile.model_copy(update={"plan_start_date": start}) if start else profile)
    audit = getattr(previous, "planning_audit", None) or {}
    for key in ("constraint_facts", "constraint_events"):
        fresh.planning_audit[key] = [row for row in audit.get(key, [])
                                     if not row.get("date") and row.get("kind") != "lock"]
    if audit.get("period_choice_required") and not any(day.meals for day in previous.daily_plans.values()):
        fresh.planning_audit["period_choice_required"] = True
        if profile.daily_budget_rmb is None and any(
                fact["kind"] == "budget" for fact in fresh.planning_audit["constraint_facts"]):
            fresh.planning_audit["daily_budget_rmb"] = audit.get("daily_budget_rmb")
    return fresh


def _context(conversation, profile, flexible, submitted, *, immediate, calendar):
    expert, previous, old = conversation.expert, conversation.active_result(), conversation.profile
    latest = {}
    if previous is not None and old is not None:
        artifact = previous.structured_artifact.model_copy(deep=True)
        if conversation.supersedes_previous_report:
            # 更正原话同时含新旧数字。后续引用使用已经核准的 labs 行，
            # 不能截取这条原话中的误读数字重新生成旧限制。只影响 labs，不动其他来源。
            audit = artifact.assessment_metadata
            blocked = audit["_b_blocked_source_hashes"]["labs"]
            current = audit["_b_input_snapshot"]["raw_text_sha256"]
            if current not in blocked:
                blocked.append(current)
        changed = {name for name in UserHealthProfile.model_fields
                   if getattr(old, name) != getattr(profile, name)}
        # 安全前提或固定时间改变时，不能把旧计划自动标成仍适用。
        invalid = {"health_flags", "labs", "medications", "fixed_schedule", "plan_days"}
        if isinstance(artifact, FitnessArtifact):
            invalid.update({"weight_kg", "sleep_window", "constraints"})
        if isinstance(artifact, NutritionArtifact):
            # 抽取工具会把用户指定的改餐范围写入 constraints，仍需原餐单才能局部复算。
            invalid.update(submitted.model_fields_set & {"dietary_preferences", "constraints"})
            audit = getattr(artifact, "planning_audit", None)
            if isinstance(audit, dict):
                audit.pop("retained_from", None)
                if audit.get("reason") == "consultation":
                    audit.pop("reason")
                if "daily_budget_rmb" in submitted.model_fields_set or "daily_budget_rmb" in changed:
                    # 显式预算（包括 null）取代前次模型记录的预算，不触碰其他禁忌。
                    audit["daily_budget_rmb"] = profile.daily_budget_rmb
                    for key in ("constraint_facts", "constraint_events"):
                        audit[key] = [row for row in audit.get(key, [])
                                      if row.get("hard_budget_rmb") is None or row.get("meal_slot")]
                if changed & {"age", "sex", "height_cm", "weight_kg"}:
                    audit.pop("energy_estimate", None)
                    for day in artifact.daily_plans.values():
                        day.baseline_tdee_kcal = None
        if not flexible or (isinstance(artifact, FitnessArtifact) and not calendar.review_only):
            invalid.add("plan_start_date")
        # 紧急提示不执行复算。即使只提到家属，也不能在本人资料变化后重新认可旧方案。
        if immediate:
            invalid.update(changed - {"raw_text"})
        # 停止提醒保留在对话中，不能当成可修订计划，旧的停止标记也不能带到新产物。
        audit = getattr(artifact, "planning_audit", {}) or {}
        usable = audit.get("reason") not in {"red_flag", "model_unavailable"}
        if calendar.expired and (immediate or calendar.selected):
            usable = False
        renew_menu = (not immediate and isinstance(artifact, NutritionArtifact)
                      and ((calendar.expired and calendar.selected) or "plan_days" in changed))
        if renew_menu:
            artifact = _fresh_menu(profile, artifact, start=calendar.selected)
        if expert == ExpertId.RISK_AUDITOR or renew_menu or (usable and not changed.intersection(invalid)):
            latest[expert] = LatestArtifact(
                expert_id=expert, artifact_id=previous.artifact_id,
                artifact_version=previous.artifact_version, structured_artifact=artifact)
    # 每次都是独立单专家调用。使用版本号表达续轮，不能用群聊轮次开启冲突修订工具。
    return BlackboardContext(latest_artifacts=latest, memory_hints={
        "expert_thread": True, "conversation_history": conversation.history_for_turn(submitted.raw_text),
        "allow_plan_window_change": flexible and not calendar.selected and expert == ExpertId.NUTRITIONIST,
        "calendar_today": calendar.today.isoformat()})


def _plan_sources(previous: ExpertResult):
    """临时的家属求助提示和周外单餐都不属于续用计划的依据。"""
    records = previous.evidences
    if isinstance(previous.structured_artifact, NutritionArtifact):
        records = [item for item in records if not item.source_ref.endswith(".standalone_delivery")]
    reminders = {eid for node in previous.judgments if node.topic == "安全提醒" for eid in node.evidence_ids}
    return ([item for item in records if item.evidence_id not in reminders],
            [node for node in previous.judgments if node.topic != "安全提醒"])


def _has_schedule(previous: ExpertResult) -> bool:
    plan = previous.structured_artifact
    if isinstance(plan, FitnessArtifact):
        return bool(plan.exercise_sessions or getattr(plan, "activity_log", None))
    if isinstance(plan, NutritionArtifact):
        audit = getattr(plan, "planning_audit", {}) or {}
        return (audit.get("validation_status") != "needs_revision"
                and audit.get("delivery_verified") is not False
                and not audit.get("uncommitted_constraint_update")
                and any(day.meals for day in plan.daily_plans.values()))
    return False


def _retain_plan(previous: ExpertResult, result: ExpertResult) -> ExpertResult:
    """普通答疑沿用已提交的排程和原证据。安全停止或新计划永远优先。"""
    old, current = previous.structured_artifact, result.structured_artifact
    if isinstance(old, NutritionArtifact) and isinstance(current, NutritionArtifact):
        audit = getattr(current, "planning_audit", {}) or {}
        if (audit.get("turn_outcome") == "answer_only" and old.daily_plans == current.daily_plans
                and any(day.meals for day in old.daily_plans.values())):
            prior = getattr(old, "planning_audit", {}) or {}
            audit.update(reason="consultation", retained_from=prior.get("retained_from", previous.artifact_id))
        return result
    if not isinstance(old, FitnessArtifact) or not isinstance(current, FitnessArtifact):
        return result
    audit = getattr(current, "planning_audit", {}) or {}
    if audit.get("reason") != "consultation" or _has_schedule(result) or not _has_schedule(previous):
        return result
    if old.daily_totals.keys() != current.daily_totals.keys():
        return result
    retained = old.model_copy(deep=True)
    prior = getattr(retained, "planning_audit", {}) or {}
    retained.planning_audit = {
        **prior, "reason": "consultation", "mode": audit.get("mode", "model_tool_loop"),
        "retained_from": prior.get("retained_from", previous.artifact_id),
    }
    records, judgments = _plan_sources(previous)
    return result.model_copy(update={
        "structured_artifact": retained,
        "evidences": records, "judgments": judgments,
        "conflicts": previous.conflicts,
        "uncertainties": list(dict.fromkeys([*previous.uncertainties, *result.uncertainties])),
    })


def _safety_stop(expert, profile, context, matched, previous):
    """只采用已有安全规则。家属的求助提示不作为本人暂停原计划的依据。"""
    own = any(text == rule["message"] for text, rule in matched.items())
    reason = "red_flag" if own else "consultation"
    audit = {"mode": "safety_check", "reason": reason, "tool_trace": []}
    retained = None
    if expert == ExpertId.RISK_AUDITOR:
        artifact = RiskArtifact(redlines=list(matched), assessment_metadata=audit)
    elif not own and previous and expert in context.latest_artifacts and _has_schedule(previous):
        retained = previous
        artifact = previous.structured_artifact.model_copy(deep=True)
        prior = getattr(artifact, "planning_audit", {}) or {}
        artifact.planning_audit = {
            **prior, **audit, "retained_from": prior.get("retained_from", previous.artifact_id),
        }
        if isinstance(artifact, NutritionArtifact):
            artifact.planning_audit.update(turn_outcome="answer_only", changed_meals=[], standalone_meals=[])
    elif expert == ExpertId.FITNESS_SCHEDULE:
        from agents.live_fitness import _empty_artifact, week_dates
        artifact = _empty_artifact(profile, week_dates(profile, context), reason)
        artifact.planning_audit.update(audit)
    else:
        from agents.live_nutrition import _empty_artifact
        artifact = _empty_artifact(profile)
        artifact.planning_audit.update(audit)
    origin = evidence(expert, "alert_input", "USER_INPUT", "profile.raw_text", profile.raw_text)
    records, judgments = [origin], []
    for index, (text, rule) in enumerate(matched.items()):
        key = rule["rule_id"]
        proof = evidence(expert, f"{key}_{index}", "LOCAL_DB", f"data/medical/consultation_safety.json#{key}",
                         rule["message"])
        records.append(proof)
        judgments.append(dict(node_id=result_id(f"alert_{key}_{index}"), topic="安全提醒",
                              claim=text, evidence_ids=[origin.evidence_id, proof.evidence_id],
                              depends_on_constraints=["raw_text"]))
    answer = "\n".join(matched)
    if own and expert == ExpertId.FITNESS_SCHEDULE:
        answer = "请立即停止运动。\n" + answer
    if retained:
        old_records, old_judgments = _plan_sources(retained)
        records.extend(old_records)
        judgments.extend(old_judgments)
    return build_expert_result(expert, artifact, answer, evidences=records, judgments=judgments,
                               conflicts=retained.conflicts if retained else (),
                               uncertainties=["本轮仅提供安全提醒，尚未完成其他核对。"])


def _continue_exercise_pause(conversation, profile, context, result):
    """保留普通答疑和独立餐单，只撤下不能交付的训练及其回执。"""
    plan = result.structured_artifact
    audit = getattr(plan, "planning_audit", None) or getattr(plan, "assessment_metadata", None) or {}
    if audit.get("reason") in {"red_flag", "model_unavailable"} or audit.get("mode") == "offline_fallback":
        return result
    note = ("你此前提到的自身情况触发过紧急提醒，本次咨询已暂停运动安排。"
            "如果当时的不适仍在，请立即联系当地急救。就医核实后，请新建咨询重新评估运动安排。")
    # 只核对输出中虚假的运动回执，不从用户问句推断病情、恢复或训练意图。
    answer = result.chat_message
    receipt = r"已经?(?:为你)?(?:重新)?(?:安排|提交|排好|排入)"
    if not isinstance(plan, FitnessArtifact):
        receipt += r"[^，。；、,;！!？?\n]{0,20}(?:训练|锻炼|运动|快走|跑步)"
    if (re.search(receipt, answer)
            or re.search(r"(?<!不)可以(?:照常|继续|恢复)(?:运动|锻炼|训练)", answer)):
        answer = ""
        # 原始答复也会在过程抽屉中展示。只移除被拦截的答复，保留实际工具核验。
        if isinstance(audit.get("tool_trace"), list):
            audit["tool_trace"] = [row for row in audit["tool_trace"] if row.get("kind") != "answer"]
    if isinstance(plan, FitnessArtifact):
        from agents.live_fitness import _empty_artifact, week_dates
        if plan.exercise_sessions:
            answer = ""
        plan = _empty_artifact(profile, week_dates(profile, context), "follow_up_paused")
        plan.planning_audit.update(mode="safety_check", pause_reason="prior_self_emergency")
    elif isinstance(plan, RiskArtifact):
        plan.redlines.insert(0, note)
    proof = conversation.emergency_proof
    reminder = JudgmentNode(node_id=result_id("prior_emergency"), owner=conversation.expert,
                            topic="安全提醒", claim=note, artifact_version=result.artifact_version,
                            evidence_ids=[item.evidence_id for item in proof], depends_on_constraints=[])
    blocked = isinstance(plan, FitnessArtifact)
    return result.model_copy(update={
        "structured_artifact": plan, "chat_message": note + ("\n\n" + answer if answer else ""),
        "evidences": [*proof, *([] if blocked else result.evidences)],
        "judgments": [reminder, *([] if blocked else result.judgments)],
        "conflicts": [] if blocked else result.conflicts,
        "uncertainties": [] if blocked else result.uncertainties,
    })


def _check_exercise_window(profile, context, result, calendar):
    """核对本轮新提交的动作，历史回顾与表单指定的首日均不平移。"""
    from agents.live_fitness import _no_plan_result, week_dates
    plan = result.structured_artifact
    audit = getattr(plan, "planning_audit", None) or {}
    if audit.get("mode") in {"safety_check", "offline_fallback"} or audit.get("reason") == "red_flag":
        return result
    if not plan.exercise_sessions:
        # 写工具的成功或失败由 live_fitness 的真实回执决定。
        return result
    days = week_dates(profile, context)
    dates = _training_dates(plan)
    previous = context.latest_artifacts.get(ExpertId.FITNESS_SCHEDULE)
    def rows_by_day(schedule):
        from agents.fitness_schedule import WEEKDAYS
        by_day = {}
        for day in _training_dates(schedule):
            weekday = WEEKDAYS[date.fromisoformat(day).weekday()]
            by_day[day] = [item.model_dump() for item in schedule.exercise_sessions
                           if (item.date == day if item.date else item.day_of_week == weekday)]
        return by_day
    old = rows_by_day(previous.structured_artifact) if previous else {}
    new = rows_by_day(plan)
    changed = {day for day in old.keys() | new.keys() if old.get(day) != new.get(day)}
    if (audit.get("scope") == "activity_log" and getattr(plan, "activity_log", None)
            and previous and not changed and plan.exercise_sessions == previous.structured_artifact.exercise_sessions):
        # 记录已经做过的运动没有新增训练日期，原安排无需重新取得改期授权。
        return result
    if (not calendar.review_only and dates and set(dates) <= set(days)
            and all(day >= calendar.today.isoformat() for day in changed)
            and audit.get("selected_dates", dates) == dates):
        return result
    message = ("上期运动安排已结束，本轮未确认新的训练日期，未新增安排。"
               if calendar.review_only and dates and dates[0] >= calendar.today.isoformat()
               else "本轮训练有日期已过或不在计划范围内，未新增安排。请核对规划首日和训练日期。")
    return _no_plan_result(profile, context, days,
                           message, "consultation", [])


def _check_new_menu(profile, context, result, calendar):
    """过期餐单可解释，不因答疑、未确认的换周或错期写入而重新发布。"""
    plan = result.structured_artifact
    audit = getattr(plan, "planning_audit", None) or {}
    if audit.get("reason") == "red_flag" or audit.get("mode") == "safety_check":
        return result
    dates = [key for key, day in plan.daily_plans.items() if day.meals]
    if calendar.selected:
        start = date.fromisoformat(calendar.selected)
        if (not dates or (min(dates) >= max(calendar.selected, calendar.today.isoformat())
                          and max(dates) <= (start + timedelta(days=(profile.plan_days or plan.period_days or 7) - 1)).isoformat())):
            return result
    old = context.latest_artifacts.get(ExpertId.NUTRITIONIST)
    empty = _fresh_menu(profile, old.structured_artifact if old else None)
    empty.planning_audit.update(reason="consultation", turn_outcome="answer_only")
    answer = "上期餐单已结束，本轮没有发布新餐单。"
    if calendar.review_only and not audit.get("changed_meals") and not audit.get("standalone_meals"):
        answer += "\n\n" + result.chat_message
    else:
        answer += "请核对新的用餐日期。"
    return build_expert_result(ExpertId.NUTRITIONIST, empty, answer)


def run_expert_turn(runtime: EngineService, conversation: ExpertConversation,
                    submitted: UserHealthProfile, *, memory_turn=None, agenda_rows=None) -> tuple[UserHealthProfile, bool, ExpertResult]:
    """单轮隔离计量。会话访问令牌不进入产物 ID、模型提示或调用台账。"""
    expert, previous = conversation.expert, conversation.previous
    manager = runtime.model_manager
    scope = "single_" + uuid4().hex
    version = previous.artifact_version + 1 if previous else 1
    slot = ArtifactSlot(expert, f"{expert.value}_{scope}_v{version}", version,
                        previous.artifact_id if previous else None)
    with install_manager(manager), manager.activate(scope), artifact_scope(slot), model_turn_budget() as budget:
        # 真实产品整轮共享额度，入口解析、失败请求和纠偏均在内。不得提高上层已有的限制。
        if (limit := getattr(runtime, "solo_request_limit", None)) is not None:
            budget.limit = min(limit, budget.limit)
        alerts = resolve_safety_alerts(safety_alerts(submitted.raw_text))
        immediate = any(is_immediate_alert(rule["rule_id"]) for rule in alerts.values())
        today = runtime._clock()
        from core.commissions import solo_turn
        dialog = solo_turn.get()
        if dialog and dialog["domain"] and agenda_rows and not immediate:
            # 本轮服务端快照不进入聊天记录。接待选择需要查阅的日期，工具按实际写入日另行取用。
            dialog["agenda"] = agenda_rows
        profile, flexible, calendar, reference = _profile(runtime, conversation, submitted, scope,
                                                          immediate=immediate, today=today, memory_turn=memory_turn)
        before = len(manager.records(scope))
        budget.used += before
        context = _context(conversation, profile, flexible, submitted, immediate=immediate, calendar=calendar)
        # 有接待环节时，工具引文不能替代本轮的执行决定。无有效决定仍可提供咨询。
        if dialog and dialog["domain"] and (manager.extract_profile or dialog["previous"]) and dialog["reply"] != "accept":
            context.memory_hints["ask_only"] = True
        if agenda_rows and not immediate and expert in (ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE):
            from core.agenda import occupied_profile
            kind = "meal" if expert == ExpertId.NUTRITIONIST else "activity"
            relevant = set((dialog or {}).get("agenda_dates", ()))
            if kind == "meal" and expert in context.latest_artifacts:
                relevant.update(context.latest_artifacts[expert].structured_artifact.daily_plans)
            profile = occupied_profile(profile, agenda_rows, own_kinds=(kind,), extra_dates=relevant)
        if memory_turn is not None and not immediate:
            context.memory_hints.update(memory_turn.hints(expert))
        if reference:
            context.memory_hints["same_report_reference"] = reference
        # 风控自身会在本地直返并保留先前核验的风险依据。另两位专家不能等候模型再决定是否停止。
        if immediate and (expert != ExpertId.RISK_AUDITOR or isinstance(runtime.engine.registry, MockRegistry)):
            result = _safety_stop(expert, profile, context, alerts, previous)
        else:
            try:
                result = runtime.engine.registry.invoke(
                    expert.value, profile.model_copy(deep=True), context.model_copy(deep=True))
            except Exception:
                if not alerts:
                    raise
                result = _safety_stop(expert, profile, context, alerts, previous)
            else:
                audit = getattr(result.structured_artifact, "planning_audit", {}) or {}
                own = any(text == rule["message"] for text, rule in alerts.items())
                if own and expert != ExpertId.RISK_AUDITOR and audit.get("reason") != "red_flag":
                    result = _safety_stop(expert, profile, context, alerts, previous)
        if expert == ExpertId.NUTRITIONIST and calendar.expired and not immediate:
            result = _check_new_menu(profile, context, result, calendar)
        if conversation.emergency_proof and not immediate:
            result = _continue_exercise_pause(conversation, profile, context, result)
        elif expert == ExpertId.FITNESS_SCHEDULE:
            result = _check_exercise_window(profile, context, result, calendar)
        report_turn_progress("review")
    artifact = result.structured_artifact
    audit = getattr(artifact, "planning_audit", {}) or getattr(artifact, "assessment_metadata", {}) or {}
    calls = manager.records(scope, since=before)
    failed = bool(calls and not calls[-1].ok)
    unavailable = audit.get("mode") == "offline_fallback" or audit.get("reason") == "model_unavailable"
    # 工具已成功落盘或风控已给出安全提示时保留部分交付。离线排程不能替换有效计划。
    protected = (audit.get("reason") == "red_flag"
                 or expert == ExpertId.RISK_AUDITOR and alerts
                 or isinstance(artifact, FitnessArtifact) and (artifact.exercise_sessions
                    or getattr(artifact, "activity_log", None)) and not unavailable
                 or isinstance(artifact, NutritionArtifact) and audit.get("changed_meals")
                 and audit.get("delivery_verified"))
    if not protected:
        if not calls and (unavailable or any("ModelConfigError" in item for item in result.uncertainties)):
            raise ModelConfigError("模型配置暂不可用")
        if failed or unavailable:
            if calls and "超时" in (calls[-1].error or ""):
                raise ModelCallTimeout("模型请求超时")
            raise ModelCallError("本轮未取得可靠结果")
    start = profile.plan_start_date
    if isinstance(artifact, NutritionArtifact) and flexible:
        start = min(artifact.daily_plans)
    if (previous and not calendar.expired and expert in context.latest_artifacts
            and profile.plan_days == conversation.profile.plan_days):
        result = _retain_plan(previous, result)
    if (isinstance(artifact, NutritionArtifact) and artifact.period_days and not profile.plan_days
            and audit.get("delivery_verified")):
        profile = profile.model_copy(update={"plan_days": artifact.period_days})
    checked, _ = canonical_result(
        result, slot, manager.summarize(scope), known_evidence=conversation.evidence,
        known_judgments=conversation.judgments, known_conflicts=conversation.conflicts,
        start_date=start)
    # Extraction may fail before an expert successfully answers from explicit facts.
    if notice := manager.failure_notice(scope):
        checked = checked.model_copy(update={"chat_message": checked.chat_message + "\n\n" + notice})
    from core.agenda import without_occupancy
    return without_occupancy(profile), flexible, checked
