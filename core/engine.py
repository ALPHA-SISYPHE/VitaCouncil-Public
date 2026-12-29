"""群聊引擎：调度、版本、冲突、澄清、条件变更与最终汇总。

对外入口由 core.service.EngineService 包装。本模块只负责一次会话内部的推进逻辑；
专家经注册表适配接口调用，默认使用 A 的测试替身，B 交付正式注册表后替换。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4

from langsmith import tracing_context

from core import condition_prefetch, model_client
from core.action_review import ActionReplay, verify_action
from core.artifacts import ArtifactSlot, artifact_scope, canonical_result
from core.conflict_identity import fixed_time, identify_meal_collision
from core.conflict_review import confirms_resolution, menu_collisions
from core.model_client import ModelCallError, ModelCallManager, ModelConfigError
from core.dependencies import artifact_dependency_changed, profile_dependency_changed, same_verified_restrictions
from core.isolation import business_fields, ISOLATION_CODES, isolation_status, retain_for_context
from core.profile import ProfileManager, diff_profiles
from core.schemas import (
    BlackboardContext, ClarificationRequest, ConditionChange, ConditionInvalidated,
    ConditionUpdate, ConflictSignal, DispatchAction, DispatchEvent, EvidenceItem, ExpertId,
    ExpertMessage, ExpertResult, FinalHealthPlan, FitnessArtifact, JudgmentNode, LatestArtifact, NutritionArtifact, ProfilePatch, PublicModel, QuarantineAlert,
    SessionCompleted, SessionError, SessionStarted, UserHealthProfile,
)
from core.session import (
    InvalidSessionState, PendingCondition, RunProgress, SessionState,
    SessionStore, TerminalSessionError,
)
from core.mock_experts import ClarificationNeeded, MockExpertFailure, MockRegistry
from core.verification import has_catalog_support, review_candidate
from core.scheduler import Decision, dynamic_step
from core.workflow import build_workflow
from core import coordinator as coordination, team_dialogue

logger = logging.getLogger(__name__)

EXPERT_ORDER: tuple[ExpertId, ...] = (
    ExpertId.RISK_AUDITOR, ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE)
EXPERT_BY_ID = {expert.value: expert for expert in EXPERT_ORDER}
INVALIDATING_STATUSES = frozenset({"ADOPTED", "PRESERVED", "PENDING", "DISPUTED"})


SEVERITY_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
FIELD_OWNERS = {
    "daily_budget_rmb": (ExpertId.NUTRITIONIST,),
    "dietary_preferences": (ExpertId.NUTRITIONIST,),
    "fixed_schedule": (ExpertId.FITNESS_SCHEDULE, ExpertId.NUTRITIONIST),
    "sleep_window": (ExpertId.FITNESS_SCHEDULE,),
}

MAX_EXPERT_CALLS = 9      # 全会话专家调用上限（总规划第三节）
MAX_REVISIONS = 3         # 每位专家局部修订上限
MAX_ROUNDS = 6            # 调度轮次保险丝，正常会话远小于该值
_IMMEDIATE_STOP = "优先处理紧急情况，暂停本轮饮食和运动规划"


class ExpertRegistryLike(Protocol):
    """与 B 的 ExpertRegistry.invoke 同形，A 只依赖该形状。"""

    def invoke(self, expert_id: str, profile: UserHealthProfile,
               blackboard_context: BlackboardContext) -> ExpertResult: ...


@dataclass
class EngineLimits:
    """两种调度策略共用同一组上限，保证对照口径一致。"""

    max_expert_calls: int = MAX_EXPERT_CALLS
    max_revisions: int = MAX_REVISIONS
    max_rounds: int = MAX_ROUNDS


@dataclass
class ExpertOutcome:
    expert_id: ExpertId
    result: ExpertResult | None = None
    error: str | None = None
    clarification: ClarificationRequest | None = None
    artifact_support: tuple[str, ...] = ()
    action_checked: ActionReplay | None = None
    retryable: bool = False

    @property
    def ok(self) -> bool:
        return self.result is not None

    @property
    def needs_clarification(self) -> bool:
        return self.clarification is not None


class Engine:
    def __init__(self, store: SessionStore, registry: ExpertRegistryLike, *,
                 model_manager: ModelCallManager | None = None,
                 limits: EngineLimits | None = None, team_writer=None, coordinator: bool = False,
                 course_coordinator: bool = False) -> None:
        self.store = store
        self.registry = registry
        self.model_manager = model_manager or model_client.default_manager()
        self.team_writer = team_writer
        self.coordinator = coordinator
        self.course_coordinator = course_coordinator
        limits = limits or EngineLimits()
        self.limits = EngineLimits(
            min(MAX_EXPERT_CALLS, max(0, limits.max_expert_calls)),
            min(MAX_REVISIONS, max(0, limits.max_revisions)),
            max(1, limits.max_rounds),
        )
        self.workflow = build_workflow(self)

    def run_single(self, expert_id: str, profile: UserHealthProfile) -> ExpertResult:
        target = self._as_expert(expert_id)
        scope = "single_" + uuid4().hex
        outcome = self._call_expert(target, profile, BlackboardContext(), scope)
        notice = self.model_manager.failure_notice(scope)
        if outcome.result is None:
            raise ModelCallError(notice or outcome.error or f"{expert_id} 需要补充资料")
        if notice:
            return outcome.result.model_copy(update={"chat_message": outcome.result.chat_message + "\n\n" + notice})
        return outcome.result

    def run_chat(self, state: SessionState) -> None:
        """专家失败作为调度结果，内部异常则进入会话失败状态。"""
        try:
            self._advance(state)
        except TerminalSessionError:
            return
        except Exception as exc:
            logger.error("会话内部执行失败：%s", type(exc).__name__)
            # 只保留此前已公开且仍有效的意见。失败态不合成正式结果，也不再调用模型。
            from core import discussion
            if (discussion.enabled(state) and not state.pending_conditions and not state.immediate_alerts
                    and not state.exercise_reassessment_required and not state.entry_profile.get("cancelled_by_change")):
                state.entry_profile["interrupted_discussion"] = True
            self._fail(state, "会话内部执行失败")

    def _advance(self, state: SessionState) -> None:
        run = state.progress
        with self.store.lock(state.session_id):
            if not state.events:
                if (self.team_writer or self.coordinator) and state.mode == "dynamic" and not state.eval_mode:
                    state.entry_profile["interactive"] = True
                    if self.coordinator:
                        state.entry_profile["coordinator"] = True
                        state.entry_profile["dialogue_protocol"] = 2
                elif state.eval_mode and self.course_coordinator and self.coordinator:
                    # 两组共用语义边界和计费。不能启用日常直答、缩小首轮或触发交互澄清。
                    state.entry_profile["coordinator"] = True
                self.store.append(state, "session_started",
                                  SessionStarted(mode=state.mode, use_memory=state.use_memory))
        with tracing_context(enabled=False):
            self.workflow.invoke(
                {"session": state},
                config={"recursion_limit": 8 * self.limits.max_expert_calls + 100},
            )

    def _record_immediate_alerts(self, state: SessionState, text: str) -> None:
        """只用已有本地规则核对一条用户原话。保留每条提示的主体，不用专家问题代替回答。"""
        if isinstance(self.registry, MockRegistry):
            return
        from agents.safety_redflags import is_immediate_alert, resolve_safety_alerts, safety_alerts
        alerts = resolve_safety_alerts(safety_alerts(text))
        immediate = {message: rule for message, rule in alerts.items() if is_immediate_alert(rule["rule_id"])}
        if immediate:
            with self.store.lock(state.session_id):
                state.immediate_alerts = tuple(dict.fromkeys((*state.immediate_alerts, *alerts)))
                # 家属提示带主体前缀。本人和紧急级别必须同时来自同一条规则。
                state.self_immediate_alert |= any(message == rule["message"] for message, rule in immediate.items())

    def _extract_entry_profile(self, state: SessionState) -> None:
        self._record_immediate_alerts(state, state.profile.raw_text)
        if state.immediate_alerts:
            return
        fresh = state.entry_profile.get("fresh_after_stop")
        if state.follow_up is not None and not fresh:
            self._update_follow_up_profile(state)
            return
        if isinstance(self.registry, MockRegistry) or not self.model_manager.extract_profile:
            return
        from core.profile_extract import extract_entry_profile
        accepted = extract_entry_profile(state.profile_manager, model_manager=self.model_manager,
                              ledger=self.model_manager.bind(state.session_id), state=state,
                              lock=self.store.lock(state.session_id), resolve_calendar=True,
                              resolve_duration=not state.eval_mode or not state.entry_profile.get("coordinator"),
                              resolve_team=(state.mode == "dynamic" and not state.eval_mode
                                            or bool(state.entry_profile.get("coordinator"))),
                              review_schedule=not state.eval_mode,
                              conversation=team_dialogue.recent_context(state) if fresh else None)
        if not accepted and not state.follow_up and state.entry_profile.get("dialogue_protocol") == 2:
            with self.store.lock(state.session_id):
                if state.pending_conditions and not state.terminal and not state.immediate_alerts:
                    # 补充只引用本次插话。首问接待失败时，不能把缺失的首问事实当作默认值排表。
                    state.entry_profile["unread_initial_request"] = True

    def _update_follow_up_profile(self, state: SessionState) -> None:
        # 从新原话提取本人明确事实。继承的资料不阻挡本轮更正，
        # 但提问或假设本身不算条件改变，也不自动加入可引用条件。
        with self.store.lock(state.session_id):
            manager = state.profile_manager
            if manager.entry_attempted:
                return
            manager.entry_attempted = True
            text = state.profile.raw_text
        confirmed = self._condition_facts(state, ConditionUpdate(new_condition_text=text), entry=True)
        with self.store.lock(state.session_id):
            if state.terminal:
                return
            if state.entry_profile.get("coordinator"):
                from core.report_state import reconcile_follow_up
                reconcile_follow_up(state, confirmed)
                from core.periodic_followup import prepare_periodic_followup
                prepare_periodic_followup(state, confirmed)
                if state.entry_profile.get("pending_labs"):
                    # 核对单已经要求完整的检验行。不能再用未经核验的入口猜测预填“是这个数吗”。
                    state.entry_profile.pop("question", None)
            if state.entry_profile.get("direct_reply"):
                return
            calendar = state.entry_profile.get("calendar")
            duration = state.entry_profile.get("duration")
            from core.calendar_revision import apply_revision, hold, updated_profile
            held_period = getattr(state, "_held_period", None)
            if held_period and (state.entry_profile.get("team_scope") or {}).get("ask_only") is False:
                if not calendar and (getattr(confirmed, "team", None) or {}).get("reschedule"):
                    state.follow_up = held_period
                else:
                    hold(state, "原表已经暂停，尚未确认本次要用的新日期")
            if not calendar and (shift := apply_revision(state, text, confirmed)):
                manager.profile = updated_profile(manager.profile, shift)
                duration = None
            elif held_period and state.follow_up is held_period and not state.entry_profile.get("calendar_hold"):
                hold(state, "原表已经暂停，尚未核实本次改期范围")
            elif calendar and not state.calendar_locked:
                # 旧期已封存或上轮缺首日，按本次独立引文重新核定。
                provenance = {"calendar": calendar, "fields": []}
                evidence = {calendar["evidence_id"]: {
                    "quote": calendar["quote"], "value": calendar["plan_start_date"]}}
                if (duration and not state.eval_mode and state.entry_profile.get("coordinator")
                        and all(any(e.evidence_id == row["evidence_id"] and e.snippet == row["quote"]
                                    and e.source_ref == "profile.raw_text" and e.verification_status == "VERIFIED"
                                    for e in state.evidences) for row in (calendar, duration))):
                    provenance["duration"] = duration
                    evidence[duration["evidence_id"]] = {"quote": duration["quote"], "value": duration["plan_days"]}
                manager.profile = manager.profile.model_copy(update={
                    "plan_start_date": calendar["plan_start_date"],
                    "plan_days": None,
                    "entry_provenance": provenance, "entry_evidence": evidence,
                })
            if duration and (not state.follow_up.archived_window or calendar):
                count = duration["plan_days"]
                if count != (manager.profile.plan_days or 7):
                    state.follow_up = state.follow_up.for_new_period(state.follow_up.archived_window)
                manager.profile = UserHealthProfile.model_validate({
                    **manager.profile.model_dump(), "plan_days": count,
                })
            focus = state.entry_profile.get("follow_up_focus")
            if (not focus and duration and not confirmed and not state.pending_conditions
                    and state.mode == "dynamic" and not state.eval_mode
                    and (state.follow_up.meal_basis or {}).get("period_choice_required")
                    and duration["quote"].strip() == text.strip()):
                # 用户只给出上轮所缺的周期。长度来自已核对的结构化证据。
                focus = ExpertId.NUTRITIONIST
            allowed = {"daily_budget_rmb"} if focus == ExpertId.NUTRITIONIST else set()
            if focus and not set(confirmed or {}) - allowed and not state.pending_conditions:
                state.follow_up_focus = ExpertId(focus)
            if confirmed:
                patch = manager.incremental_patch(text, confirmed)
                fields = patch.model_dump(exclude={"constraints"})
                prior_quotes = (state.profile.model_extra or {}).get("continued_user_inputs", [])
                if "labs" in confirmed and prior_quotes:
                    # 复用风控核验的结构化指标归属。补录另一类检验不能清掉无关原始测量。
                    from core.risk_review import _bound_input
                    incoming = state.profile.model_copy(update={"labs": confirmed["labs"]})
                    previous = {row["quote"] for row in prior_quotes
                                if any(_bound_input(incoming, {"domain": row["domain"], "source_path": f"labs.{i}"}, set())
                                       for i in range(len(incoming.labs)))}
                    if previous:
                        fields["constraints"] = [value for value in state.profile.constraints if value not in previous]
                if "constraints" in confirmed:
                    current = fields.get("constraints", state.profile.constraints)
                    fields["constraints"] = list(dict.fromkeys([*current, *confirmed["constraints"]]))
                patch = type(patch).model_validate(fields)
            else:
                patch = manager.patch_from_text(text)
                if "daily_budget_rmb" not in patch.model_fields_set:
                    return
                if state.follow_up_focus != ExpertId.NUTRITIONIST:
                    state.follow_up_focus = None
            if any(getattr(state.profile, key) != getattr(patch, key) for key in patch.model_fields_set):
                # 同一次用户输入只落一次变更；沿用已有重算与证据记录，不复制旧版判断 ID。
                self._apply_condition(state, ConditionUpdate(new_condition_text=text, structured_patch=patch),
                                      extracted=confirmed)

    def _condition_facts(self, state, update, *, entry=False):
        if isinstance(state, condition_prefetch.ConditionInput):
            return self._read_condition(state, update, condition_update=True, review_schedule=True,
                                        resolve_team=True, conversation=state.conversation)
        coordinated = bool(state.entry_profile.get("coordinator"))
        if (state.immediate_alerts or (update.structured_patch is not None and not (coordinated and state.eval_mode))
                or not self.model_manager.extract_profile
                or isinstance(self.registry, MockRegistry)):
            return None
        renew = bool(entry and state.follow_up and not state.calendar_locked
                     and (state.follow_up.archived_window or state.entry_profile.get("first_plan")
                          or "plan_window" in state.entry_profile.get("pending_fields", ())))
        interactive = bool(state.entry_profile.get("interactive"))
        resolve_focus = bool(entry and state.follow_up and state.follow_up.can_focus
                             and state.mode == "dynamic" and not state.eval_mode)
        if resolve_focus:
            from agents.safety_redflags import safety_alerts
            resolve_focus = not safety_alerts(update.new_condition_text)
        conversation = team_dialogue.recent_context(state) if interactive and entry else None
        if coordinated and not entry:
            conversation = coordination.change_context(state, update)
        if (not entry and state.entry_profile.get("confirm_edit") and state.clarification_answer
                and update.new_condition_text in state.clarification_answer.values()):
            from core.report_state import model_profile
            conversation = {**(conversation or {}), "original_request": model_profile(state.profile).raw_text,
                            "question": state.clarification_request.questions,
                            "question_options": state.clarification_request.options}
        filling = bool(not entry and state.entry_profile.get("confirm_edit") and state.clarification_answer
                       and update.new_condition_text in state.clarification_answer.values()
                       and not state.calendar_locked and not state.entry_profile.get("revised_period")
                       and not (state.follow_up and (state.follow_up.meal_basis or state.follow_up.activity_basis)))
        reading = self._read_condition(
            state, update, state=state if entry else None,
            lock=self.store.lock(state.session_id) if entry else None,
            resolve_calendar=renew or filling, resolve_focus=resolve_focus, resolve_duration=entry or filling,
            condition_update=not entry, review_schedule=not state.eval_mode,
            resolve_team=interactive and entry or coordinated, course=coordinated and state.eval_mode,
            conversation=conversation, memory_turn=getattr(state, "_memory", None))
        if not entry:
            self._accept_reading(state, reading)
        return reading.facts

    def _read_condition(self, source, update, **options):
        from core.profile_extract import extract_entry_profile, verify_entry_provenance
        fresh = ProfileManager.start(UserHealthProfile(raw_text=update.new_condition_text), today=source.calendar_today)
        extract_entry_profile(fresh, model_manager=self.model_manager,
                              ledger=self.model_manager.bind(source.session_id), **options)
        paths = verify_entry_provenance(fresh.profile)["accepted_paths"]
        proof = (fresh.profile.model_extra or {}).get("entry_provenance", {})
        facts = team_dialogue.GroundedUpdate({path: getattr(fresh.profile, path) for path in paths},
                                           fresh.change_scope, team=fresh.team_scope, question=fresh.question,
                                           invalid_scope=fresh.invalid_scope, fixed_order=getattr(fresh, "fixed_order", None))
        facts.calendar = proof.get("calendar")
        facts.duration = proof.get("duration")
        return condition_prefetch.Reading(facts, tuple(proof.get("pending_fields", ())),
                                          bool(proof.get("schedule_review_pending")))

    def _accept_reading(self, state, reading):
        with self.store.lock(state.session_id):
            if state.terminal or state.immediate_alerts:
                return
            pending = (set(state.entry_profile.get("pending_fields", ()))
                       | set(reading.pending_fields)) - set(reading.facts)
            if getattr(reading.facts, "calendar", None):
                pending.discard("plan_window")
            if getattr(reading.facts, "duration", None):
                pending.discard("plan_duration")
            if pending:
                state.entry_profile["pending_fields"] = sorted(pending)
            else:
                state.entry_profile.pop("pending_fields", None)
            if reading.schedule_review_pending:
                state.entry_profile["schedule_review_pending"] = True
            elif "fixed_schedule" in reading.facts:
                state.entry_profile.pop("schedule_review_pending", None)

    @contextmanager
    def _prepared(self, state, extra=None):
        """The single session worker reads the queue. Model I/O never holds the store lock."""
        facts = {}
        while True:
            with self.store.lock(state.session_id):
                updates = [item.update for item in state.pending_conditions]
                if extra is not None:
                    updates.append(extra)
                pending = next((u for u in updates if id(u) not in facts), None)
                if pending is None or state.terminal:
                    yield facts
                    return
                job = next((getattr(item, "_prefetch", None) for item in state.pending_conditions
                            if item.update is pending), None)
            if job is None:
                facts[id(pending)] = self._condition_facts(state, pending)
            else:
                # 优先使用同一队列项的结果。即便请求失败，也不重新询问同一个问题。
                reading = job.result()
                with self.store.lock(state.session_id):
                    if state.terminal or state.immediate_alerts:
                        facts[id(pending)] = None
                    else:
                        self._accept_reading(state, reading)
                        facts[id(pending)] = reading.facts

    @staticmethod
    def _required_roles(state: SessionState) -> tuple[ExpertId, ...]:
        """明确的单领域追问只让相关专家答疑，已有计划仍在本轮复算与审核。"""
        from tools.report_text import report_changes, without_report_rows
        raw = state.profile.raw_text
        if state.eval_mode:
            return EXPERT_ORDER
        if state.entry_profile.get("coordinator"):
            return coordination.required_roles(state)
        needs_review = (state.mode == "dynamic" and not state.eval_mode and not state.pending_conditions
                        and not state.condition_changes)
        if needs_review and state.entry_profile.get("pending_fields"):
            # 时长、日期或预算待确认，先保留必要的安全核对，不让两位规划专家白做一版。
            return (ExpertId.RISK_AUDITOR,)
        scope = state.entry_profile.get("team_scope")
        report_scope = scope if state.entry_profile.get("interactive") else None
        if needs_review and report_changes(raw) and (not without_report_rows(raw) or report_scope):
            # 更正会强制旧风险结论失效。仍可按本轮原话分工，不能沿用被更正的结论。
            # 新问题、已发布计划依赖、健康复核分别计入。无明确范围时仍走原保守路径。
            needed = {ExpertId.RISK_AUDITOR}
            if report_scope:
                needed.update(ExpertId(name) for name in report_scope["roles"])
                if report_scope.get("coupled") and ExpertId.FITNESS_SCHEDULE in needed:
                    needed.add(ExpertId.NUTRITIONIST)
            if state.follow_up:
                if state.follow_up.meal_basis:
                    needed.add(ExpertId.NUTRITIONIST)
                if state.follow_up.activity_basis:
                    needed.add(ExpertId.FITNESS_SCHEDULE)
            if report_scope and ExpertId.NUTRITIONIST in needed and state.profile.fixed_schedule:
                needed.add(ExpertId.FITNESS_SCHEDULE)
            return tuple(role for role in EXPERT_ORDER if role in needed)
        if ((not state.follow_up or state.entry_profile.get("fresh_after_stop"))
                and scope and state.mode == "dynamic" and not state.eval_mode
                and not state.pending_conditions):
            from agents.safety_redflags import safety_alerts
            required = {ExpertId(name) for name in scope["roles"]}
            if scope.get("coupled") and ExpertId.FITNESS_SCHEDULE in required:
                # A declared meal prerequisite wins over an incomplete participant list.
                required.add(ExpertId.NUTRITIONIST)
            for change in state.condition_changes:
                required.update(change.target_experts)
            p = state.profile
            original = state.condition_changes[0].before_profile if state.condition_changes else p
            if (scope.get("safety") in ("required", "unknown") or p.health_flags or p.labs or p.medications
                    or original.constraints and "constraints" not in state.entry_profile.get("accepted", ())
                    or safety_alerts(p.raw_text)):
                required.add(ExpertId.RISK_AUDITOR)
            if ExpertId.NUTRITIONIST in required and p.fixed_schedule:
                required.add(ExpertId.FITNESS_SCHEDULE)
            return tuple(expert for expert in EXPERT_ORDER if expert in required)
        if not state.follow_up:
            return EXPERT_ORDER
        previous, profile = state.follow_up, state.profile
        interactive = (state.entry_profile.get("interactive") and scope and previous.can_focus
                       and not state.pending_conditions and not state.condition_changes)
        if not state.follow_up_focus and not interactive:
            return EXPERT_ORDER
        required = {ExpertId(role) for role in scope["roles"]} if interactive else set()
        if state.follow_up_focus:
            required.add(state.follow_up_focus)
        if interactive and (scope.get("coupled") or profile.fixed_schedule):
            if ExpertId.NUTRITIONIST in required and profile.fixed_schedule:
                required.add(ExpertId.FITNESS_SCHEDULE)
            if scope.get("coupled") and ExpertId.FITNESS_SCHEDULE in required:
                required.add(ExpertId.NUTRITIONIST)
        risk = previous.published.get("risk", {})
        from agents.safety_redflags import safety_alerts
        clean = (interactive and scope.get("safety") == "screened"
                 and tuple(profile.constraints) == previous.screened_constraints
                 and not safety_alerts(profile.raw_text))
        if (previous.activity_basis or profile.health_flags or profile.labs or profile.medications
                or (profile.constraints or interactive) and not clean or previous.exercise_reassessment_required
                or risk.get("redlines") or risk.get("to_confirm")):
            # 即使用户只改了一餐，旧训练也必须在本轮风控结果下重新提交。
            required.add(ExpertId.RISK_AUDITOR)
        if previous.meal_basis:
            required.add(ExpertId.NUTRITIONIST)
        if previous.activity_basis:
            required.add(ExpertId.FITNESS_SCHEDULE)
        return tuple(expert for expert in EXPERT_ORDER if expert in required)

    def _plan_step(self, state: SessionState) -> Decision | None:
        run = state.progress
        extra = (state.intervention if state.eval_mode and not run.interventions_done
                 and len(run.first_attempted) == len(EXPERT_ORDER) and state.round_count == 0 else None)
        if extra is not None:
            self._record_immediate_alerts(state, extra.new_condition_text)
        with self._prepared(state, extra) as facts:
            if state.terminal:
                return None
            self._apply_pending(state, facts)
            if state.entry_profile.get("coordinator") and not state.eval_mode and not state.immediate_alerts:
                from core.agenda import apply_occupancy
                apply_occupancy(state)
            ready = run.first_attempted.issuperset(self._required_roles(state))
            if ready and state.round_count == 0:
                state.round_count = 1
                if state.eval_mode and not run.interventions_done and state.intervention is not None:
                    self._apply_condition(state, state.intervention, facts[id(state.intervention)])
                    run.interventions_done = True
            if ((ready or state.mode == "dynamic") and not state.immediate_alerts
                    and not state.entry_profile.get("cancelled_by_change") and self._maybe_clarify(state)):
                return None
            return self._decide(state, run)

    def _begin_step(self, state: SessionState, decision: Decision) -> bool:
        run = state.progress
        with self.store.lock(state.session_id):
            if state.terminal or state.pending_conditions:
                return False
            target = decision.target
            if target is None:
                raise InvalidSessionState("决定调用专家但没有目标专家")
            self._record_dispatch(state, decision.action, decision.reason,
                                  target=target, triggered=decision.conflicts,
                                  stale=decision.stale_ids,
                                  preserved=self._replan_preserved(state, target), decision=decision)
            if state.mode == "round_robin" and target in run.first_attempted:
                run.next_round_robin = (EXPERT_ORDER.index(target) + 1) % len(EXPERT_ORDER)
            run.calls += 1
            if target in run.retry_pending:
                run.retry_pending.remove(target)
                run.retried.add(target)
            if target not in run.first_attempted:
                run.first_attempted.add(target)
            else:
                run.revisions[target] = run.revisions.get(target, 0) + 1
                state.round_count = max(state.round_count, run.revisions[target] + 1)
            return True

    def _review_step(self, state: SessionState, decision: Decision, outcome: ExpertOutcome) -> None:
        target = decision.target
        assert target is not None
        run = state.progress
        with self._prepared(state) as facts:
            if state.terminal:
                return
            prior_profile = state.profile.model_copy(deep=True)
            seen_changes = len(state.condition_changes)
            self._apply_pending(state, facts)
            if state.immediate_alerts and len(state.condition_changes) > seen_changes:
                # 已发请求可能返回，但紧急插话后不能把它登记为当前意见或再发出澄清。
                self._mark_dispatch_outcome(state, error="收到紧急补充，原候选未登记")
                return
            if state.entry_profile.get("interactive") and len(state.condition_changes) > seen_changes:
                # 插话前的调用即使成功返回，也不能替用户决定新条件是否无关。
                # 本轮的新调用重新读黑板。旧调用计入预算，但不进入消息、产物或证据。
                if (not state.entry_profile.get("coordinator") or target in self._required_roles(state)):
                    state.replans.setdefault(target, [])
                self._mark_dispatch_outcome(state, error="用户补充了条件，旧建议暂停，按新情况复核")
                return
            latest_replan = any(target in change.target_experts
                                for change in state.condition_changes[seen_changes:])
            if (outcome.result is not None and prior_profile != state.profile
                    and self._candidate_inputs_changed(target, outcome.result, prior_profile, state.profile)):
                state.replans.setdefault(target, [])
                self._mark_dispatch_outcome(state, error="调用期间相关条件已变更，原候选未登记")
                return
            if decision.opinion_on:
                # 普通追问不是业务复核。失败不能撤销原件，成功也不能据此写入、解除风险或消除冲突。
                from core.discussion import record_opinion
                record_opinion(self, state, decision, outcome)
                return
            if outcome.needs_clarification:
                run.failed.add(target)
                if state.clarification_request is None and not state.clarification_used:
                    state.clarification_request = outcome.clarification
                    run.clarifying_expert = target
                self._mark_dispatch_outcome(state, error=f"{target.value} 请求澄清")
            elif outcome.result is None:
                run.failed.add(target)
                if outcome.retryable and target not in run.retried:
                    run.retry_pending.add(target)
                self._mark_dispatch_outcome(state, error=outcome.error)
            else:
                paused = target == ExpertId.FITNESS_SCHEDULE and state.exercise_reassessment_required
                if paused:
                    plan = outcome.result.structured_artifact
                    audit = getattr(plan, "planning_audit", None)
                    if (plan.exercise_sessions or plan.weekly_schedule_slots or plan.replaced_exercises
                            or not isinstance(audit, dict) or audit.get("reason") != "follow_up_paused"
                            or audit.get("pause_reason") != ("stopped_reference" if state.stopped_reference
                                                            else "prior_self_emergency")):
                        run.failed.add(target)
                        self._mark_dispatch_outcome(state, error="此前停练提醒尚待复评，训练候选未登记")
                        return
                previous = next((item for item in reversed(state.artifacts)
                                 if item.artifact_id == outcome.result.revised_from), None)
                prior_support = state.artifact_support.get(previous.artifact_id, ()) if previous else ()
                prior_valid = (previous is not None and previous.artifact_id not in state.invalidated_artifacts
                               and self._has_verified_support(state, prior_support))
                audited_prior = previous if prior_valid and has_catalog_support(previous, prior_support) else None
                # 服务端明确暂停的空日程是有效回执，无须把它标为模型降级。
                limitation = None if paused else self._delivery_limitation(outcome.result)
                changed = frozenset(field for change in state.condition_changes
                                    for field in diff_profiles(change.before_profile, change.after_profile))
                context = self._context(state, decision, target)
                review = review_candidate(state.profile, outcome.result, outcome.artifact_support,
                                          internal_mock=isinstance(self.registry, MockRegistry),
                                          prior=audited_prior, changed=changed, action_checked=outcome.action_checked,
                                          context=context)
                rejection = review.rejection
                if decision.consult_only:
                    data = review.result.structured_artifact
                    if (any(day.meals for day in getattr(data, "daily_plans", {}).values())
                            or any(getattr(data, k, None) for k in
                                   ("exercise_sessions", "weekly_schedule_slots", "activity_log"))):
                        rejection = "只读讨论不能提交业务安排"
                baseline = previous or getattr(state, "_draft_menu", None)
                if (target == ExpertId.NUTRITIONIST and baseline and
                        (edit := state.entry_profile.get("meal_time_edit")) and baseline.artifact_id == edit["artifact_id"]
                        and not self._only_changed_clock(baseline, review.result, edit)):
                    rejection = "未能只调整指定餐位的时间，未采纳改动"
                from core.calendar_revision import publication_issue, hold
                if reason := publication_issue(state, review.result):
                    hold(state, reason, artifact=review.result.artifact_id)
                if (prior_valid and target == ExpertId.RISK_AUDITOR and limitation
                        and review.support and not rejection and not isinstance(self.registry, MockRegistry)
                        and self._same_risk_on_recheck(state, decision, previous, prior_support, review.result)):
                    # 核对通过的是旧版本。未采纳的候选仍计费、占用轮次并保留拒收记录。
                    self._mark_dispatch_outcome(state, error="复查达到调用上限，新版本未采纳")
                    self._record_dispatch(state, DispatchAction.VERIFY_CLAIM,
                                          "对当前输入独立复算，结论、限制与来源相同，沿用已核实的风控版本",
                                          target=None, result_id=previous.artifact_id)
                    return
                if prior_valid and (limitation or not review.support):
                    rejection = rejection or "修订缺少当前版本的有效依据，保留原有效产物"
                if rejection is not None:
                    run.failed.add(target)
                    self._mark_dispatch_outcome(state, error=rejection)
                else:
                    run.failed.discard(target)
                    if limitation:
                        run.degraded.add(target)
                    else:
                        run.degraded.discard(target)
                    if decision.planning_hold and target != ExpertId.RISK_AUDITOR and not (
                            state.entry_profile.get("team_scope") or {}).get("ask_only"):
                        if target in (state.entry_profile.get("team_scope") or {}).get("roles", ()):
                            state.replans.setdefault(target, [])
                    self._ingest(state, review.result, decision, review.support,
                                 audited_budget=review.audited_budget,
                                 completes_replan=not latest_replan and not decision.planning_hold,
                                 limitation=limitation)
                    if outcome.action_checked is not None and review.support:
                        from agents.live_fitness import is_personal_emergency
                        state.self_immediate_alert |= is_personal_emergency(
                            state.profile, context, review.result.structured_artifact)
                if review.checked:
                    self._record_dispatch(state, DispatchAction.VERIFY_CLAIM, "；".join(review.checked),
                                          target=None, triggered=decision.conflicts,
                                          result_id=review.result.artifact_id if rejection is None else None)

    def _same_risk_on_recheck(self, state, decision, prior, prior_support, candidate):
        """仅允许无新条件的重复核对。被拒的候选不能提供新的安全授权。"""
        from agents.live_runtime import CALL_LIMIT_NOTICE, READ_ONLY_LIMIT_NOTICE

        role = ExpertId.RISK_AUDITOR
        if (decision.action != DispatchAction.INVOKE_EXPERT or decision.conflicts
                or role in state.replans or role in state.progress.failed | state.progress.degraded
                or state.condition_changes or state.pending_conditions or state.immediate_alerts
                or state.exercise_reassessment_required or state.entry_profile.get("requires_safety_review")
                or state.quarantined_claims or prior.conflicts or candidate.conflicts
                or any(c.status == "OPEN" and (c.raised_by == role or self._target_for(c) == role
                                               or c.severity == "HIGH") for c in state.conflicts.values())):
            return False
        if next((a for a in reversed(state.artifacts) if a.expert_id == role), None) is not prior:
            return False
        active = {j.node_id for j in state.judgments if j.owner == role
                  and j.artifact_version == prior.artifact_version and j.status in ("ADOPTED", "PRESERVED")}
        if not active or active != {j.node_id for j in prior.judgments}:
            return False
        notices = {CALL_LIMIT_NOTICE, READ_ONLY_LIMIT_NOTICE}
        if (not notices.intersection(candidate.uncertainties)
                or [u for u in candidate.uncertainties if u not in notices] != prior.uncertainties):
            return False
        # 两份均须独立通过当前输入、规则、引用和完整覆盖核验。版本号不同不影响事实比较。
        old = review_candidate(state.profile, prior, prior_support)
        if old.rejection or not old.support:
            return False
        left, right = old.result.structured_artifact, candidate.structured_artifact
        return (business_fields(left) == business_fields(right)
                and left.assessment_metadata["confirmed_findings"] == right.assessment_metadata["confirmed_findings"]
                and same_verified_restrictions(old.result, candidate))

    @staticmethod
    def _delivery_limitation(result: ExpertResult) -> str | None:
        audit = getattr(result.structured_artifact, "planning_audit", None)
        if isinstance(audit, dict) and audit.get("mode") == "offline_fallback":
            return "行动模型降级，离线候选仅供追溯"
        markers = ("模型调用失败", "重复错误已停止", "本轮模型调用上限")
        if any(marker in note for note in result.uncertainties for marker in markers):
            return "模型或工具降级，候选供追溯"
        if (isinstance(audit, dict) and audit.get("reason") == "consultation"
                and result.chat_message.strip()):
            return None
        artifact = result.structured_artifact
        if (isinstance(artifact, FitnessArtifact) and not result.judgments and not result.evidences
                and not artifact.weekly_schedule_slots and not artifact.exercise_sessions
                and all(day.sleep_hours_per_day is None and day.estimated_exercise_kcal_per_day is None
                        for day in artifact.daily_totals.values())):
            return "仅返回行动占位周表，业务结果待补"
        return None

    def _decide(self, state: SessionState, run: RunProgress) -> Decision:
        if state.immediate_alerts:
            # 首问走风控本地核验。插话和澄清另存原文，不能拿原首问当作新提醒的证据。
            if not state.condition_changes and not run.first_attempted and run.calls < self.limits.max_expert_calls:
                return Decision(DispatchAction.INVOKE_EXPERT, "优先核对紧急求助提醒", ExpertId.RISK_AUDITOR)
            state.round_count = max(1, state.round_count)
            return Decision(DispatchAction.SYNTHESIZE_AND_STOP, _IMMEDIATE_STOP)
        if state.entry_profile.get("direct_reply") and not state.condition_changes:
            return Decision(DispatchAction.SYNTHESIZE_AND_STOP, "由 VitaCouncil 直接回应，无需新专业判断")
        if state.entry_profile.get("cancelled_by_change") and not state.entry_profile.get("requires_safety_review"):
            return Decision(DispatchAction.SYNTHESIZE_AND_STOP, "用户撤销本轮任务，不采纳在途结果")
        if (state.entry_profile.get("coordinator") and not state.eval_mode
                and not run.calls and not self._required_roles(state)):
            if state.entry_profile.get("fixed_receipt"):
                return Decision(DispatchAction.SYNTHESIZE_AND_STOP, "按当前委托核对固定事项")
            state.entry_profile["intake_failed"] = True
            return Decision(DispatchAction.SYNTHESIZE_AND_STOP, "没有核准的新任务范围，保留此前成果")
        open_conflicts = sorted(
            (item for item in state.conflicts.values() if item.status == "OPEN"),
            key=lambda item: SEVERITY_ORDER[item.severity],
        )
        for conflict in open_conflicts:
            if conflict.code in ISOLATION_CODES and conflict.conflict_id not in state.isolated_conflicts:
                return Decision(DispatchAction.QUARANTINE_AND_REFOCUS, f"隔离待核实或偏题内容 {conflict.code}",
                                conflicts=[conflict.conflict_id], quarantine=conflict)
        if run.calls >= self.limits.max_expert_calls:
            return Decision(DispatchAction.SYNTHESIZE_AND_STOP,
                            f"达到专家调用上限 {self.limits.max_expert_calls}，保留未解事项")
        # A conflict authorizes a proposal only for an unlocked meal. Keep the
        # conflict open for the person who owns the commitment; do not retry it.
        pending = [c for c in open_conflicts if c.code not in ISOLATION_CODES
                   and not (state.entry_profile.get("interactive") and c.code == "SCHEDULE_COLLISION"
                            and getattr(c, "locked_meal", False))]
        if state.eval_mode or state.mode == "round_robin":
            first = next((role for role in EXPERT_ORDER if role not in run.first_attempted), None)
            if first is not None:
                policy = "受控评测" if state.eval_mode else "固定轮询"
                return Decision(DispatchAction.INVOKE_EXPERT, f"{policy}首轮按固定顺序调用 {first.value}",
                                first, stale_ids=self._stale_ids(state, first))
        if state.mode == "dynamic":
            decision = dynamic_step(state, self._required_roles(state), pending, self.limits,
                                    self._target_for, self._role_conflicts, self._stale_ids,
                                    self._has_verified_support)
            if decision is not None:
                return decision
        if self.limits.max_rounds == 1:
            return Decision(DispatchAction.SYNTHESIZE_AND_STOP, "达到调度轮次上限 1")

        revision_limit = min(self.limits.max_revisions, self.limits.max_rounds - 1)

        def available(expert: ExpertId) -> bool:
            return (run.revisions.get(expert, 0) < revision_limit
                    and (expert not in run.failed or expert in run.retry_pending))

        if state.mode == "round_robin" and (pending or state.replans or run.retry_pending):
            for offset in range(len(EXPERT_ORDER)):
                target = EXPERT_ORDER[(run.next_round_robin + offset) % len(EXPERT_ORDER)]
                if available(target):
                    return Decision(
                        DispatchAction.INVOKE_EXPERT, f"轮询策略按固定顺序复查 {target.value}",
                        target, self._role_conflicts(state, target, pending),
                        stale_ids=self._stale_ids(state, target),
                    )
        if pending or state.replans or open_conflicts or run.failed or run.degraded:
            incomplete = run.failed | run.degraded
            failures = ("；未能完成完整业务：" + "、".join(expert.value for expert in EXPERT_ORDER if expert in incomplete)
                        if incomplete else "")
            exhausted = [role.value for role in EXPERT_ORDER if run.revisions.get(role, 0) >= revision_limit
                         and (role in state.replans or any(self._target_for(c) == role for c in pending))]
            if exhausted:
                failures += "；修订上限内未能解决：" + "、".join(exhausted)
            return Decision(DispatchAction.SYNTHESIZE_AND_STOP,
                            "仍有待处理事项，记录为未解并按当前有效材料收口" + failures,
                            conflicts=[c.conflict_id for c in open_conflicts])
        from core.discussion import coordination_needed
        if coordination_needed(state):
            return Decision(DispatchAction.SYNTHESIZE_AND_STOP, "专家提请组长协调取舍，执行结果仍按独立核对交付")
        if state.follow_up_focus:
            return Decision(DispatchAction.SYNTHESIZE_AND_STOP, "已完成本轮答疑和相关计划核对")
        return Decision(DispatchAction.SYNTHESIZE_AND_STOP, "没有待处理冲突，本轮所需专家已返回，按有效依据收口")

    @staticmethod
    def _target_for(conflict: ConflictSignal) -> ExpertId | None:
        if conflict.code in ISOLATION_CODES:
            return None
        if conflict.target_expert is not None:
            return ExpertId(str(conflict.target_expert))
        return EXPERT_BY_ID.get(str(conflict.raised_by))

    # ------------------------------------------------------------------ 调用
    def _invoke(self, state: SessionState, target: ExpertId, decision: Decision) -> ExpertOutcome:
        with self.store.lock(state.session_id):
            if state.immediate_alerts and state.pending_conditions:
                return ExpertOutcome(target, error="收到紧急补充，取消尚未开始的调用")
            context = self._context(state, decision, target).model_copy(deep=True)
            profile = state.profile.model_copy(deep=True)
            if target == state.progress.clarifying_expert:
                profile.constraints.extend(f"未确认的澄清假设：{text}"
                                           for text in state.clarification_assumptions)
            previous = next((item for item in reversed(state.artifacts) if item.expert_id == target), None)
            evidences = {item.evidence_id: item for item in state.evidences}
            judgments = {item.node_id for item in state.judgments}
            conflicts = dict(state.conflicts)
            calls = state._expert_calls = model_client.CallGroup(state.session_id)
        from agents.live_runtime import observe_turn_progress, stop_on_team_alert
        last_tool = None

        def observe(phase, completed, tool):
            nonlocal last_tool
            last_tool = tool or last_tool
            with self.store.lock(state.session_id):
                if state.status == "running" and not state.immediate_alerts:
                    state.expert_activity = (target, phase, completed, last_tool)

        try:
            def interrupted():
                return (state.terminal or bool(state.immediate_alerts) or
                        bool(state.entry_profile.get("interactive") and state.pending_conditions))

            def hold_activity():
                with self.store.lock(state.session_id):
                    if not interrupted() and state.entry_profile.get("dialogue_protocol") == 2:
                        state.entry_profile.update(hold_activity=True, current_activity_hold=True)

            with stop_on_team_alert(interrupted, hold_activity=hold_activity), observe_turn_progress(observe):
                return self._call_expert(target, profile, context, state.session_id, previous=previous,
                                         evidences=evidences, judgments=judgments, conflicts=conflicts, calls=calls)
        finally:
            with self.store.lock(state.session_id):
                state.expert_activity = None
                del state._expert_calls

    def _call_expert(self, target: ExpertId, profile: UserHealthProfile, context: BlackboardContext,
                     scope: str, *, previous: ExpertResult | None = None,
                     evidences: dict[str, EvidenceItem] | None = None,
                     judgments: set[str] | None = None,
                     conflicts: dict[str, ConflictSignal] | None = None,
                     calls: model_client.CallGroup | None = None) -> ExpertOutcome:
        version = previous.artifact_version + 1 if previous is not None else 1
        slot = ArtifactSlot(target, f"{target.value}_{scope}_v{version}", version,
                            previous.artifact_id if previous is not None else None)
        calls = calls or model_client.CallGroup(scope)
        try:
            with (model_client.install_manager(self.model_manager),
                  self.model_manager.activate(scope), self.model_manager.capture(calls), artifact_scope(slot)):
                result = self.registry.invoke(target.value, profile.model_copy(deep=True),
                                              context.model_copy(deep=True))
            checked = (target == ExpertId.FITNESS_SCHEDULE and result.artifact_id == slot.artifact_id
                       and not self._delivery_limitation(result)
                       and verify_action(profile, context, result, slot.approved_evidence))
            result, support = canonical_result(
                result, slot, self.model_manager.summarize_records(calls.records),
                known_evidence=evidences or {}, known_judgments=judgments or set(),
                known_conflicts=conflicts or {}, start_date=profile.plan_start_date,
            )
        except ClarificationNeeded as exc:
            return ExpertOutcome(target, clarification=exc.request)
        except ModelConfigError:
            return ExpertOutcome(target, error="模型配置不完整，请检查所选模型的本机凭据")
        except model_client.ModelCallTimeout:
            return ExpertOutcome(target, error=f"{target.value} 模型请求超时，已用完本次请求重试预算")
        except TimeoutError:
            # 模型请求失败时不叠加专家重试。工具自身超时仍受每位专家一次的限制。
            retryable = all(record.ok for record in calls.records)
            return ExpertOutcome(target, error=f"{target.value} 执行超时", retryable=retryable)
        except ModelCallError:
            return ExpertOutcome(target, error=f"{target.value} 模型请求失败")
        except Exception as exc:
            reason = "模拟失败" if isinstance(exc, MockExpertFailure) else type(exc).__name__
            logger.warning("专家 %s 执行失败：%s", target.value, reason)
            return ExpertOutcome(target, error=f"{target.value} 执行失败：{reason}")
        replay = (ActionReplay(profile, context.latest_artifacts, result.model_copy(deep=True), support, context)
                  if checked else None)
        return ExpertOutcome(target, result=result, artifact_support=support, action_checked=replay)

    @staticmethod
    def _only_changed_clock(before, after, edit):
        """只允许同一餐的两个钟点变化。菜品、份量、价格和其余日期逐项比对。"""
        old = before.structured_artifact.daily_plans
        fresh = after.structured_artifact.daily_plans
        if old.keys() != fresh.keys():
            return False
        moved = []
        for day, menu in old.items():
            if len(menu.meals) != len(fresh[day].meals):
                return False
            for a, b in zip(menu.meals, fresh[day].meals):
                if a == b:
                    continue
                if a.model_copy(update={"start_time": b.start_time, "end_time": b.end_time}) != b:
                    return False
                moved.append((day, a.meal_slot))
        return moved == [(edit["date"], edit["meal_slot"])]

    def _context(self, state: SessionState, decision: Decision, target: ExpertId) -> BlackboardContext:
        current = {item.expert_id: item for item in state.artifacts}
        isolated = isolation_status(state.conflicts, state.evidences, state.judgments)
        latest = {
            key: LatestArtifact(
                expert_id=item.expert_id, artifact_id=item.artifact_id,
                artifact_version=item.artifact_version, structured_artifact=item.structured_artifact,
            )
            for key, source in current.items() if source.artifact_id not in state.invalidated_artifacts
            if (item := retain_for_context(source, isolated)) is not None
        }
        active = []
        for cid in decision.conflicts:
            conflict = state.conflicts[cid]
            if conflict.target_expert == target and target in latest:
                # 当次修订读取最新候选，轨迹保留原冲突所指的历史版本。
                if (target == ExpertId.NUTRITIONIST and conflict.description.startswith("【餐次定位")
                        and conflict.target_artifact_id != latest[target].artifact_id):
                    from core.conflict_review import current_meal_conflict
                    observer = current[conflict.raised_by] if conflict.raised_by in latest else None
                    conflict = current_meal_conflict(state, conflict, current[target], observer, self._has_verified_support)
                    if conflict is None:
                        continue
                else:
                    conflict = conflict.model_copy(update={"target_artifact_id": latest[target].artifact_id})
            active.append(conflict)
        stale_nodes = [node for node in state.judgments
                       if node.status in ("STALE", "DISPUTED") and node.owner == target]
        stale = [node.node_id for node in stale_nodes]
        hints = state.follow_up.hints(target) if state.follow_up else {}
        if state.stopped_reference:
            previous = hints.setdefault("previous_published_turn", {})
            previous.update(exercise_reassessment_required=True, stopped_reference=True,
                            exercise_notice=state.exercise_notice)
            previous.pop("activity", None)
            previous.pop("actual_activity", None)
            hints.pop("follow_up_activity_basis", None)
        if state.entry_profile.get("fresh_after_stop"):
            hints.pop("previous_published_turn", None)
            hints["stopped_request"] = state.follow_up.history[-1]["content"]
        if state.entry_profile.get("interactive") or state.entry_profile.get("coordinator"):
            hints.update(team_dialogue.assignment(state, target, latest, decision,
                                                 remaining=max(0, self.limits.max_expert_calls - state.progress.calls)))
            if target == ExpertId.RISK_AUDITOR and hints.get("group_discussion") and not decision.consult_only:
                from tools.planning_review import review_request
                if request := review_request(state):
                    hints["planning_review"] = request
            if target == ExpertId.FITNESS_SCHEDULE and not state.eval_mode:
                hints["interactive_schedule"] = True
                from core.periodic_followup import add_periodic_hints
                add_periodic_hints(state, hints)
        if memory_turn := getattr(state, "_memory", None):
            hints.update(memory_turn.hints(target))
        if target in {ExpertId.FITNESS_SCHEDULE, ExpertId.NUTRITIONIST}:
            hints["calendar_today"] = state.calendar_today.isoformat()
        if (target == ExpertId.FITNESS_SCHEDULE and not state.eval_mode
                and decision.action == DispatchAction.INCREMENTAL_REPLAN and not active
                and not state.replans.get(target) and not state.immediate_alerts
                and not any(c.status == "OPEN" for c in state.conflicts.values())
                and not state.quarantined_claims and not state.exercise_reassessment_required):
            # 同轮餐时修订后只复核已通过的动作。任何后到的条件、风控变更、
            # 未验候选都不能借此路径取得沿用权限。
            previous = current.get(target)
            menu = current.get(ExpertId.NUTRITIONIST)
            if (previous and menu and previous.artifact_id in state.invalidated_artifacts
                    and ExpertId.NUTRITIONIST in latest and previous.structured_artifact.exercise_sessions
                    and self._has_verified_support(state, state.artifact_support.get(previous.artifact_id, ()))
                    and has_catalog_support(menu, state.artifact_support.get(menu.artifact_id, ()))
                    and any(c.code == "SCHEDULE_COLLISION" and c.status == "RESOLVED"
                            and c.resolution_artifact_id == menu.artifact_id for c in state.conflicts.values())
                    and not (state.progress.degraded or state.progress.failed)):
                index = next(i for i, r in enumerate(state.artifacts) if r.artifact_id == previous.artifact_id)
                after = state.artifacts[index + 1:]
                # 追问也可能先核过已发布的训练、再因餐时变动使该次核验过期。
                # 只重算这份同轮输入。历史判断仍保留 STALE，其他待核节点一律不豁免。
                menu_only = stale_nodes and all(
                    node.status == "STALE" and node.artifact_version == previous.artifact_version
                    and node.node_id in {j.node_id for j in previous.judgments}
                    and "nutritionist.daily_plans" in node.depends_on_constraints
                    and not node.superseded_by for node in stale_nodes
                )
                if (menu_only and after and all(r.expert_id == ExpertId.NUTRITIONIST for r in after)
                        and not any(node.node_id in change.updated_ids
                                    for change in state.condition_changes for node in stale_nodes)):
                    from agents.fitness_followup import checked_session_inputs
                    args = checked_session_inputs(previous.structured_artifact)
                    if args:
                        hints["meal_time_recheck"] = args
                        stale = []
        basis = hints.get("follow_up_activity_basis")
        if basis is not None:
            if (state.profile.plan_start_date != basis["plan_start_date"]
                    or ExpertId.RISK_AUDITOR in state.progress.failed | state.progress.degraded):
                hints.pop("follow_up_activity_basis")
            else:
                basis["changed_fields"] = sorted({
                    field for change in state.condition_changes
                    for field in diff_profiles(change.before_profile, change.after_profile)
                    if field in UserHealthProfile.model_fields and field != "raw_text"
                })
        if state.entry_profile.get("joint_reschedule"):
            from core.calendar_revision import revision_hints
            revision_hints(state, target, hints)
        # 失效稿不回到团队黑板，只给原作者一份用于受限修订的副本。
        draft = getattr(state, "_draft_menu", None)
        if (target == ExpertId.NUTRITIONIST and (edit := state.entry_profile.get("meal_time_edit"))
                and (original := current.get(target) or draft) and original.artifact_id == edit["artifact_id"]
                and not active and (draft or target in state.replans and len(state.condition_changes) == 1)
                and not state.pending_conditions and not state.immediate_alerts and not state.quarantined_claims
                and not state.progress.failed and not state.progress.degraded
                and (original is draft or self._has_verified_support(state, state.artifact_support.get(original.artifact_id, ())))
                and (source := retain_for_context(original, isolated)) is not None):
            latest[target] = LatestArtifact(expert_id=target, artifact_id=source.artifact_id,
                                             artifact_version=source.artifact_version,
                                             structured_artifact=source.structured_artifact.model_copy(deep=True))
            hints["meal_time_edit"] = dict(edit)
            if original is draft:
                hints["team_assignment"]["latest_user_change"] = state.profile.raw_text
        elif (target == ExpertId.NUTRITIONIST and state.entry_profile.get("meal_time_edit")
              and (draft or target in state.replans) and not active):
            # 原稿不可用时操作范围为空，不能转成重新制订整份餐单。
            hints["meal_time_edit"] = {}
        schedule_check = (state.entry_profile.get("schedule_check") and state.follow_up
                          and state.follow_up.can_focus and not state.follow_up.archived_window
                          and len(state.condition_changes) == 1 and not state.pending_conditions
                          and not state.immediate_alerts and not state.quarantined_claims
                          and not state.progress.failed and not state.progress.degraded)
        review_only = (hints.get("team_assignment") or {}).get("review_only")
        if (not decision.consult_only and not (target == ExpertId.FITNESS_SCHEDULE and state.entry_profile.get("hold_activity"))
                and (schedule_check or review_only or state.follow_up_focus and state.follow_up_focus != target) and not decision.conflicts
                and not stale and decision.action == DispatchAction.INVOKE_EXPERT
                and (hints.get("follow_up_activity_basis") or hints.get("follow_up_meal_basis"))):
            hints["follow_up_recheck_only"] = True
        return BlackboardContext(
            round_index=max(1, state.round_count), latest_artifacts=latest,
            active_conflicts=active, stale_judgment_ids=stale,
            quarantined_claims=list(state.quarantined_claims),
            memory_hints=hints,
        )

    # ------------------------------------------------------------------ 结果登记
    def _ingest(self, state: SessionState, result: ExpertResult, decision: Decision,
                support: tuple[str, ...], *, audited_budget: bool = False, completes_replan: bool = True,
                limitation: str | None = None) -> None:
        state.artifacts.append(result)
        if (result.expert_id == ExpertId.NUTRITIONIST and state.profile.plan_days is None
                and has_catalog_support(result, support) and result.structured_artifact.period_days):
            state.profile_manager.profile = state.profile.model_copy(
                update={"plan_days": result.structured_artifact.period_days})
        state.artifact_support[result.artifact_id] = support
        known = {item.evidence_id for item in state.evidences}
        state.evidences.extend(item for item in result.evidences if item.evidence_id not in known)
        incoming = self._ingest_conflicts(state, result)
        if incoming:
            result = result.model_copy(update={"conflicts": incoming})
            state.artifacts[-1] = result
        self._invalidate_consumers(state, result)
        self._ingest_judgments(state, result)
        from core.discussion import posted
        posted(state, decision, result)
        if result.expert_id == ExpertId.RISK_AUDITOR and support and not limitation:
            from core.risk_review import apply_activity_review
            apply_activity_review(state, result, self._has_verified_support(state, support))
        self._mark_dispatch_outcome(state, artifact=result, limitation=limitation)
        message = ExpertMessage(
            expert_id=result.expert_id, artifact_id=result.artifact_id,
            artifact_version=result.artifact_version, revised_from=result.revised_from,
            chat_message=result.chat_message,
        )
        if state.entry_profile.get("interactive"):
            if team_dialogue.background_review(state, result) or (not result.token_usage.llm_calls and not result.conflicts):
                message.review_only = True
            if result.expert_id == ExpertId.RISK_AUDITOR:
                self._check_held_menu(state, result)
            if result.expert_id == ExpertId.FITNESS_SCHEDULE and support and not limitation:
                state.entry_profile.pop("movement_review", None)
        self.store.append(state, "expert_message", message)
        self._resolve_from_revision(state, result, decision, incoming, audited_budget=audited_budget)
        if completes_replan:
            for index in state.replans.pop(result.expert_id, []):
                state.condition_changes[index].result_artifact_ids.append(result.artifact_id)
        if result.expert_id == ExpertId.NUTRITIONIST and decision.action is DispatchAction.INCREMENTAL_REPLAN:
            self._queue_stale_action_review(state, result)
        if state.entry_profile.get("interactive"):
            self._preview(state)
        self.store.checkpoint(state)

    def _preview(self, state):
        """Only the published projection is suitable for early reading, never a raw tool result."""
        from copy import copy
        state._available_menu = None
        if (state.immediate_alerts or state.pending_conditions or state.entry_profile.get("review_menu") is not None
                or not any(a.expert_id == ExpertId.NUTRITIONIST for a in state.artifacts)):
            return
        view = copy(state)
        view.entry_profile = dict(state.entry_profile)
        view.conflicts = {k: c.model_copy(update={"status": "UNRESOLVED"}) if c.status == "OPEN" else c
                          for k, c in state.conflicts.items()}
        preview = self._synthesize(view, "预览")
        if view.published_menu_id and preview.meal_plan:
            state._available_menu = preview.meal_plan.model_dump(mode="json")

    def _check_held_menu(self, state, result):
        """Defer independence until a grounded movement-only finding is actually replayed."""
        index = state.entry_profile.pop("review_menu", None)
        if index is None:
            return
        menu = next((r for r in reversed(state.artifacts) if r.expert_id == ExpertId.NUTRITIONIST), None)
        if menu is None or menu.artifact_id in state.invalidated_artifacts:
            return
        risk = result.structured_artifact
        restrictions = (getattr(risk, "assessment_metadata", {}) or {}).get("restrictions", [])
        change = state.condition_changes[index]
        # A previous injury cannot clear an unrelated new condition. Check the actual
        # source in the profile that was used to review this change.
        sources = {f"constraints.{i}" for i, value in enumerate(change.after_profile.constraints)
                   if value and value not in change.before_profile.constraints
                   and value in change.new_condition_text}
        if (self._has_verified_support(state, state.artifact_support[result.artifact_id])
                and not risk.contraindicated_foods and restrictions
                and all(item.get("scope") == "movement" for item in restrictions)
                and any(path in sources for item in restrictions for path in item.get("source_paths", []))
                and not any(c.severity == "HIGH" for c in result.conflicts)):
            state.entry_profile["meal_clearance"] = [index, menu.artifact_id, result.artifact_id]
            self._record_dispatch(state, DispatchAction.VERIFY_CLAIM,
                                  "补充情况只改变运动限制，已核对的餐食保留", target=None,
                                  result_id=menu.artifact_id)
            return
        # 无法证明相互独立，走原先的膳食重核流程。模型说“无关”不是发布许可。
        state.invalidated_artifacts.add(menu.artifact_id)
        state.replans.setdefault(ExpertId.NUTRITIONIST, []).append(index)
        if ExpertId.NUTRITIONIST not in change.target_experts:
            change.target_experts.append(ExpertId.NUTRITIONIST)

    @staticmethod
    def _queue_stale_action_review(state: SessionState, nutrition: ExpertResult) -> None:
        """Recheck an already-produced action plan against a newly accepted menu."""
        previous = next((item for item in state.artifacts if item.artifact_id == nutrition.revised_from), None)
        if not any(day.meals for item in (nutrition, previous) if item
                   for day in item.structured_artifact.daily_plans.values()):
            return  # 两次都只是答疑，没有新餐时需要核对。实际失效的依赖仍由 _invalidate_consumers 处理。
        latest_action = next(
            (item for item in reversed(state.artifacts)
             if item.expert_id == ExpertId.FITNESS_SCHEDULE
             and item.artifact_id not in state.invalidated_artifacts),
            None,
        )
        if latest_action is None:
            return  # the normal first-pass action call has not happened yet
        # An empty entry is sufficient to route the expert; condition-change
        # indexes, when present, are already maintained by _invalidate_consumers.
        state.replans.setdefault(ExpertId.FITNESS_SCHEDULE, [])

    @staticmethod
    def _invalidate_consumers(state: SessionState, result: ExpertResult) -> None:
        previous = next((item for item in state.artifacts if item.artifact_id == result.revised_from), None)
        if previous is None:
            return

        # 运动依赖原餐单的餐位、时段和食物。仅实付或剩余额度变化不能使原训练失效。
        if result.expert_id == ExpertId.NUTRITIONIST:
            older = business_fields(previous.structured_artifact)
            newer = business_fields(result.structured_artifact)
            for raw, projection in ((previous, older), (result, newer)):
                for key, day in raw.structured_artifact.daily_plans.items():
                    for i, meal in enumerate(day.meals):
                        projection["daily_plans"][key]["meals"][i]["occupies_time"] = meal.occupies_time
        else:
            older = previous.structured_artifact.model_dump()
            newer = result.structured_artifact.model_dump()
        prefix = result.expert_id.value
        same_restrictions = (
            result.expert_id == ExpertId.RISK_AUDITOR
            and state.artifact_support.get(previous.artifact_id)
            and state.artifact_support.get(result.artifact_id)
            and same_verified_restrictions(previous, result)
        )
        for index, node in enumerate(state.judgments):
            if node.owner == result.expert_id or node.status not in INVALIDATING_STATUSES:
                continue
            paths = [dep.partition(".")[2] for dep in node.depends_on_constraints
                     if dep == prefix or dep.startswith(prefix + ".")]
            if same_restrictions:
                paths = [path for path in paths if path != "assessment_metadata.restrictions"]
            if any(artifact_dependency_changed(prefix, path, older, newer) for path in paths):
                state.judgments[index] = node.model_copy(update={"status": "STALE"})
                state.invalidated_artifacts.update(
                    item.artifact_id for item in state.artifacts
                    if item.expert_id == node.owner and item.artifact_version == node.artifact_version)
                conditions = state.replans.setdefault(node.owner, [])
                for change_index in state.replans.get(result.expert_id, []):
                    if change_index not in conditions:
                        conditions.append(change_index)
                    change = state.condition_changes[change_index]
                    if node.owner not in change.target_experts:
                        change.target_experts.append(node.owner)
                    if node.node_id not in change.updated_ids:
                        change.updated_ids.append(node.node_id)
                    if node.node_id in change.preserved_ids:
                        change.preserved_ids.remove(node.node_id)

    def _ingest_judgments(self, state: SessionState, artifact: ExpertResult) -> None:
        candidate_evidence = {item.evidence_id: item for item in artifact.evidences}
        if isinstance(self.registry, MockRegistry):
            # The teaching fixture also cites deterministic results from another mock expert.
            latest = {item.expert_id: item for item in state.artifacts}
            for example in latest.values():
                if example.artifact_id not in state.invalidated_artifacts:
                    for item in example.evidences:
                        candidate_evidence.setdefault(item.evidence_id, item)
        for node in artifact.judgments:
            if node.status in ("PENDING", "ADOPTED", "PRESERVED"):
                node = node.model_copy(update={
                    "status": "ADOPTED" if self._has_verified_support(
                        state, node.evidence_ids, evidence=candidate_evidence) else "DISPUTED"
                })
            for index, prior in enumerate(state.judgments):
                if (prior.owner == node.owner and prior.topic == node.topic
                        and prior.depends_on_constraints == node.depends_on_constraints
                        and prior.artifact_version < node.artifact_version
                        and prior.status != "REJECTED" and prior.superseded_by is None
                        and not (prior.status == "PRESERVED" and node.status != "ADOPTED")):
                    # 相同前提下通过复核的同一结论仍保留原判断，同时记录新版本的反查入口。
                    retained = prior.status == "PRESERVED" and prior.claim == node.claim
                    state.judgments[index] = prior.model_copy(
                        update={"status": "PRESERVED" if retained else "STALE", "superseded_by": node.node_id})
            state.judgments.append(node)

    @staticmethod
    def _has_verified_support(state: SessionState, evidence_ids: list[str] | tuple[str, ...],
                              *, evidence: dict[str, EvidenceItem] | None = None) -> bool:
        by_id = evidence if evidence is not None else {item.evidence_id: item for item in state.evidences}
        cited = [by_id.get(eid) for eid in evidence_ids]
        if set(evidence_ids) & state.quarantined_evidence:
            return False
        return bool(cited) and all(item is not None and item.verification_status == "VERIFIED"
                                   for item in cited) and any(
            item.source_type in ("TOOL_CALC", "LOCAL_DB") for item in cited if item is not None)

    def _related_conflicts(self, state: SessionState, conflict: ConflictSignal,
                           pending: list[ConflictSignal]) -> list[str]:
        identity = state.meal_collisions.get(conflict.conflict_id)
        if identity is None:
            return [conflict.conflict_id]
        return [
            item.conflict_id for item in pending
            if item.target_expert == conflict.target_expert
            and (other := state.meal_collisions.get(item.conflict_id)) is not None
            and other.meal == identity.meal
        ]

    def _role_conflicts(self, state: SessionState, expert: ExpertId,
                        pending: list[ConflictSignal]) -> list[str]:
        first = next((item for item in pending if self._target_for(item) == expert), None)
        return self._related_conflicts(state, first, pending) if first is not None else []

    def _ingest_conflicts(self, state: SessionState, artifact: ExpertResult) -> list[ConflictSignal]:
        incoming: dict[str, ConflictSignal] = {}
        evidences = {item.evidence_id: item for item in state.evidences}
        historical = {item.artifact_id: item for item in state.artifacts}
        latest = {item.expert_id: item for item in state.artifacts}
        for conflict in artifact.conflicts:
            report = conflict.model_copy(update={
                "status": "OPEN", "resolved_by": None, "resolved_at": None, "resolution_artifact_id": None,
            })
            if report.model_extra is not None:
                report.model_extra.pop("reopens", None)
            cid = report.conflict_id
            target = historical.get(report.target_artifact_id)
            identity = identify_meal_collision(report, target, evidences, state.profile)
            if identity is not None and identity not in menu_collisions(
                    target.structured_artifact, state.profile, conflict=report, identity=identity):
                identity = None
            if identity is not None and state.entry_profile.get("interactive"):
                meal = target.structured_artifact.daily_plans[identity.day].meals[identity.meal_index]
                if getattr(meal, "locked", False) or getattr(meal, "recorded", False):
                    report.locked_meal = True

            # Closed observations on old versions do not reopen a conflict. A new
            # overlapping current version is a new occurrence with its own audit trail.
            prior_id = next((
                known_id for known_id, previous in reversed(state.meal_collisions.items())
                if identity is not None and previous == identity
                and state.conflicts[known_id].raised_by == report.raised_by
            ), None)
            prior = state.conflicts.get(prior_id or cid)
            latest_target = latest.get(report.target_expert)
            if prior is not None:
                if prior.status == "OPEN" or cid in state.conflicts or (
                        target is None or target is not latest_target or target.artifact_id in state.invalidated_artifacts):
                    cid = prior.conflict_id
                elif identity is not None:
                    # Compatible optional extension, derived by A and never read as authority.
                    report = report.model_copy(update={"reopens": prior.conflict_id})
            if cid not in state.conflicts:
                state.conflicts[cid] = report
                if identity is not None:
                    state.meal_collisions[cid] = identity
            if cid in incoming:
                report = report.model_copy(update={
                    "evidence_ids": list(dict.fromkeys([*incoming[cid].evidence_ids, *report.evidence_ids]))
                })
            incoming[cid] = report.model_copy(update={"conflict_id": cid})
        return list(incoming.values())

    def _resolve_from_revision(self, state: SessionState, artifact: ExpertResult,
                               decision: Decision, incoming: list[ConflictSignal], *, audited_budget: bool) -> None:
        from core.conflict_review import menu_descends_from
        historical = {item.artifact_id: item for item in state.artifacts}
        # 条件变化可使整份餐单重算。复核同一版本链上其他已证实的撞餐，
        # 不扩大派单或单餐修订工具的权限，也不凭版本变化直接结案。
        review_ids = list(decision.conflicts)
        support = state.artifact_support.get(artifact.artifact_id, ())
        replan = (artifact.expert_id == ExpertId.NUTRITIONIST and bool(state.replans.get(artifact.expert_id))
                  and decision.action in (DispatchAction.INCREMENTAL_REPLAN, DispatchAction.INVOKE_EXPERT))
        checked_menu = (replan and has_catalog_support(artifact, support)
                        and self._has_verified_support(state, support))
        if checked_menu:
            review_ids.extend(cid for cid in state.meal_collisions if cid not in decision.conflicts
                              and state.conflicts[cid].raised_by == ExpertId.FITNESS_SCHEDULE)
        for conflict_id in review_ids:
            conflict = state.conflicts[conflict_id]
            if (conflict.status != "OPEN" or artifact.expert_id != self._target_for(conflict)
                    or any(item.conflict_id == conflict_id for item in incoming)):
                continue
            identity = state.meal_collisions.get(conflict_id)
            if identity is None and conflict.description.startswith("【餐次定位"):
                continue
            if identity is None and any(item.code == conflict.code and item.description == conflict.description
                                        for item in incoming):
                continue
            before = historical.get(conflict.target_artifact_id or artifact.revised_from)
            if identity is not None:
                if (artifact.artifact_id in state.invalidated_artifacts
                        or not menu_descends_from(artifact, conflict.target_artifact_id, historical)):
                    continue
                # 派单点名的那一餐同样要核查来源。纯公开协议旧餐单仍按公开时段复算。
                needs_catalog = (conflict_id not in decision.conflicts or getattr(conflict, "transition", None)
                                 or has_catalog_support(before, state.artifact_support.get(before.artifact_id, ())))
                if replan and needs_catalog and not (checked_menu and self._has_verified_support(state, conflict.evidence_ids)):
                    continue
            confirmed = confirms_resolution(
                conflict, before, artifact, state.profile, identity, audited_budget=audited_budget)
            if (conflict.code in {"SCHEDULE_COLLISION", "BUDGET_EXCEEDED"}
                    and not isinstance(self.registry, MockRegistry)):
                reason = ("旧约束与新产物已独立复核，冲突已消除" if confirmed
                          else "新产物未证明原约束冲突已消除，保留未解状态")
                self._record_dispatch(state, DispatchAction.VERIFY_CLAIM, reason, target=None,
                                      triggered=[conflict_id], result_id=artifact.artifact_id)
            if confirmed:
                state.conflicts[conflict_id] = conflict.model_copy(update={
                    "status": "RESOLVED", "resolved_by": "engine",
                    "resolved_at": datetime.now(timezone.utc),
                    "resolution_artifact_id": artifact.artifact_id,
                })

    # ------------------------------------------------------------------ 隔离与澄清
    def _quarantine_conflict(self, state: SessionState, conflict: ConflictSignal | None) -> None:
        if conflict is None:
            raise InvalidSessionState("隔离操作缺少冲突")
        note = ("资料缺失，相关结论待核实" if conflict.code == "MISSING_CRITICAL_LAB"
                else f"{conflict.code}：已隔离相关内容，详见冲突记录")
        state.isolated_conflicts.add(conflict.conflict_id)
        if conflict.code != "MISSING_CRITICAL_LAB":
            isolated = isolation_status(state.conflicts, state.evidences, state.judgments)
            state.quarantined_evidence.update(isolated.evidence)
            state.quarantined_text.add(conflict.description.strip().casefold())
            state.quarantined_text.update(
                item.snippet.strip().casefold() for item in state.evidences
                if item.evidence_id in conflict.evidence_ids
            )
            state.conflicts[conflict.conflict_id] = conflict.model_copy(update={
                "status": "RESOLVED", "resolved_by": "engine",
                "resolved_at": datetime.now(timezone.utc),
            })
            for index, node in enumerate(state.judgments):
                if node.node_id in isolated.judgments:
                    state.judgments[index] = node.model_copy(update={"status": "REJECTED"})
        if note not in state.quarantined_claims:
            state.quarantined_claims.append(note)
        self.store.append(state, "quarantine_alert",
                          QuarantineAlert(conflict_id=conflict.conflict_id, quarantine_note=note))

    def _maybe_clarify(self, state: SessionState) -> bool:
        """可选澄清最多一轮，专家主动请求时发出，评测模式直接跳过。返回是否已进入等待。"""
        if state.clarification_used or state.eval_mode:
            return False
        request = state.clarification_request
        ask = state.entry_profile.get("question") or {}
        from core.discussion import spoken_question
        from uuid import uuid4
        if not request and state.progress.calls and not state.pending_conditions:
            spoken = spoken_question(state, None, pending=True)
            if spoken:
                # 同事还能独立完成的工作先走完。已有独立成果立即发布，问题随之保留为可续答选项。
                if (set(self._required_roles(state)) - state.progress.first_attempted
                        or state.entry_profile.get("fixed_receipt")
                        or any(state.artifact_support.get(row.artifact_id) for row in state.artifacts
                               if row.expert_id not in (ExpertId.RISK_AUDITOR, spoken["asked_by"])
                               and row.artifact_id not in state.invalidated_artifacts)):
                    return False
                ask = spoken
        blocked_change = (state.entry_profile.get("coordinator") and state.entry_profile.get("unclear_change")
                          and state.condition_changes and not state.entry_profile.get("requires_safety_review")
                          and not state.exercise_reassessment_required and not state.pending_conditions)
        before_edit = (state.follow_up and (state.follow_up.meal_basis or state.follow_up.activity_basis)
                       and not state.condition_changes and not state.pending_conditions and not state.artifacts
                       and not state.entry_profile.get("pending_fields")
                       and team_dialogue.can_ask_before_edit(state))
        # 没有旧计划时也不能替用户选定互斥目标。先排除必须立即处理的安全问题，
        # 已有的已核准计划则仍用上面的编辑规则，不能拿澄清代替风险复核。
        first_choice = (state.entry_profile.get("coordinator") and ask.get("blocking")
                        and not state.progress.calls and not state.condition_changes and not state.pending_conditions
                        and not (state.follow_up and (state.follow_up.meal_basis or state.follow_up.activity_basis))
                        and not state.entry_profile.get("pending_fields")
                        and not state.entry_profile.get("schedule_review_pending")
                        and not state.entry_profile.get("fixed_receipt"))
        if first_choice and ExpertId.RISK_AUDITOR in self._required_roles(state):
            # 只交付必要的风险核实和待定问题，没有代用户做选择的授权。
            state.entry_profile.update(unclear_change=True, requires_safety_review=True)
            return False
        if (not request and ask.get("blocking") and state.entry_profile.get("interactive")
                and (blocked_change or before_edit or first_choice or ask.get("spoken"))):
            request = ClarificationRequest(
                questions=[ask["question"]], reason=ask["why"], options=ask["options"],
                asked_by=ask.get("asked_by"), help=ask.get("help"),
                default_assumptions=["先不做安排，等你决定。" if first_choice else "先不改动已有安排，你可以稍后再说。"])
            state.entry_profile["confirm_edit"] = True
            if ask.get("asked_by"):
                state.progress.clarifying_expert = ask["asked_by"]
            state.clarification_request = request
        if request is None:
            return False
        if not request.clarification_id:
            request.clarification_id = uuid4().hex
        self._record_dispatch(state, DispatchAction.REQUEST_CLARIFICATION,
                              request.reason, target=None)
        self.store.mark_waiting(state, request)
        self.store.append(state, "clarification_required", request)
        return True

    def answer_clarification(self, state: SessionState) -> None:
        answers = state.clarification_answer
        if (state.entry_profile.get("confirm_edit") and not answers and not state.pending_conditions
                and not state.immediate_alerts):
            # A skipped edit never authorizes the original ambiguous change.
            self._stop(state, "用户暂不确定，本轮不提交安排")
            return
        for text in (answers or {}).values():
            self._record_immediate_alerts(state, text)
        # A suggested question belongs to the assistant, not to the user's quote/permission sources.
        confirm = bool(state.entry_profile.get("confirm_edit") and answers and len(answers) == 1)
        update = None
        if answers:
            text = next(iter(answers.values())) if confirm else "；".join(f"{q}：{a}" for q, a in answers.items())
            update = ConditionUpdate(new_condition_text=text)
        with self._prepared(state, update) as facts:
            self._apply_pending(state, facts)
            target = state.progress.clarifying_expert
            if answers:
                state.evidences.append(EvidenceItem(
                    evidence_id=f"ev_clarify_{state.session_id}", source_type="USER_INPUT",
                    source_ref=f"{state.session_id}.clarification",
                    snippet=update.new_condition_text if confirm else "；".join(f"{q}→{a}" for q, a in answers.items()),
                    created_by="user", verification_status="VERIFIED"))
                extracted = facts[id(update)]
                focus = self._clarified_focus(state, extracted, update.new_condition_text) if confirm else None
                impact = getattr(extracted, "scope", None) or {}
                scope = getattr(extracted, "team", None) or {}
                consult = (confirm and not extracted and impact.get("disposition") == "consult"
                           and scope.get("ask_only") is True and not scope.get("plan_change")
                           and not getattr(extracted, "invalid_scope", False))
                if consult and (prior := state.follow_up) and prior.meal_basis and prior.activity_basis and not (
                        state.artifacts or state.condition_changes or state.pending_conditions):
                    # 用户在等待取舍时另问一个问题。保留来源和讨论，不把未定的表派给各专业重发。
                    state.entry_profile["review_source"] = prior.published_session_id or prior.parent_session_id
                    state.follow_up = replace(prior, meal_basis=None, activity_basis=None, can_focus=False,
                                              published={k: v for k, v in prior.published.items()
                                                         if k not in {"meals", "activity", "actual_activity"}})
                if focus or consult:
                    # A one-off decision must not become a permanent constraint. Retain its own
                    # condition event and the entire independent risk / menu / activity replay.
                    update = update.model_copy(update={"structured_patch": ProfilePatch()})
                self._apply_condition(state, update, extracted)
                if confirm and state.entry_profile.get("deferred_choice"):
                    self._stop(state, "用户暂缓取舍，本轮不提交安排")
                    return
                if focus:
                    state.follow_up_focus = focus
                current = state.entry_profile.get("team_scope") or {}
                if (confirm and current.get("ask_only") is False and not state.calendar_locked
                        and not state.immediate_alerts and not state.entry_profile.get("unclear_change")
                        and not (state.follow_up and (state.follow_up.meal_basis or state.follow_up.activity_basis))):
                    # 仅在首次尚未发布、用户刚补齐确切期间时采用抽取器已核定的值，不接受客户端补丁。
                    period = {}
                    if cal := getattr(extracted, "calendar", None):
                        period["plan_start_date"] = cal["plan_start_date"]
                        state.entry_profile["calendar"] = cal
                    if span := getattr(extracted, "duration", None):
                        period["plan_days"] = span["plan_days"]
                        state.entry_profile["duration"] = span
                    if period:
                        # 初始原话只能证明原先的选择。新引文归属于这次补答，不能伪装成初始证据。
                        profile = state.profile.model_dump()
                        for key, field in (("calendar", "plan_start_date"), ("duration", "plan_days")):
                            if field in period:
                                old = profile.get("entry_provenance", {}).pop(key, None)
                                if old:
                                    profile.get("entry_evidence", {}).pop(old["evidence_id"], None)
                                state.entry_profile[key]["evidence_id"] = f"ev_clarify_{state.session_id}"
                        state.profile_manager.profile = UserHealthProfile.model_validate({**profile, **period})
                        state.condition_changes[-1].after_profile = state.profile.model_copy(deep=True)
                if target is not None and (not confirm or target in current.get("roles", ())):
                    state.progress.failed.discard(target)
                    state.replans.setdefault(target, [])
            else:
                state.quarantined_claims.append("用户跳过澄清，按声明的保守假设继续")
                if target is not None and state.clarification_request is not None:
                    state.clarification_assumptions = list(state.clarification_request.default_assumptions)
                    state.progress.failed.discard(target)
                    state.replans.setdefault(target, [])
        self.run_chat(state)

    @staticmethod
    def _clarified_focus(state, extracted, answer):
        from agents.safety_redflags import safety_alerts
        impact = getattr(extracted, "scope", None)
        scope = state.entry_profile.get("team_scope") or {}
        if (not impact or extracted or getattr(extracted, "invalid_scope", False)
                or not state.follow_up or not state.follow_up.can_focus
                or state.follow_up.archived_window or state.pending_conditions or state.condition_changes
                or state.artifacts or state.immediate_alerts or state.quarantined_claims or safety_alerts(answer)
                or state.entry_profile.get("pending_fields") or state.entry_profile.get("schedule_review_pending")
                or state.mode != "dynamic" or state.eval_mode):
            return None
        if (impact.get("disposition") not in (None, "adjust")
                or (getattr(extracted, "team", None) or {}).get("ask_only")):
            return None
        if (impact["domains"] == ["diet"] and (not scope or scope.get("safety") == "screened"
                                               and ExpertId.NUTRITIONIST in scope["roles"])):
            return ExpertId.NUTRITIONIST
        # 只改已发布训练的一处，不把本次确认变为永久身体限制。原有风控、餐时、
        # 动作逐项复核仍然执行。任何新事实、含糊授权或安全变化都不能走此路径。
        after = getattr(extracted, "team", None) or {}
        if (state.entry_profile.get("coordinator") and state.follow_up.activity_basis
                and impact["domains"] == ["movement"] and impact["diet"] == "independent"
                and impact.get("disposition") == "adjust" and after.get("ask_only") is False
                and after.get("safety") == "screened"
                and (not scope or scope.get("safety") == "screened"
                     and ExpertId.FITNESS_SCHEDULE in scope.get("roles", ()))
                and after.get("roles") == [ExpertId.FITNESS_SCHEDULE]):
            return ExpertId.FITNESS_SCHEDULE
        return None

    # ------------------------------------------------------------------ 条件变更
    def enqueue_condition(self, state: SessionState, update: ConditionUpdate) -> None:
        with self.store.lock(state.session_id):
            if state.terminal:
                raise TerminalSessionError("会话已结束，不能再改条件")
            state.profile_manager.validate_patch(update.structured_patch)
            self._record_immediate_alerts(state, update.new_condition_text)
            if state.entry_profile.get("interactive"):
                state.entry_profile.pop("question", None)
                state.entry_profile.pop("direct_reply", None)
                if state.entry_profile.pop("fixed_receipt", None):
                    from core.agenda import discard_fixed
                    discard_fixed(state)
                state._available_menu = None
            state.pending_conditions.append(
                PendingCondition(update=update, received_at=datetime.now(timezone.utc)))
            if not isinstance(self.registry, MockRegistry):
                condition_prefetch.start(state, self.model_manager, self._condition_facts)
            if state.immediate_alerts and state.pending_clarification is not None:
                # 等待澄清时没有工作线程消费队列，不能等定时跳过才交付安全提醒。
                self.store.resolve_clarification(state, None, False)
                self._apply_pending(state)
                self._stop(state, _IMMEDIATE_STOP)

    def _apply_pending(self, state: SessionState, facts=None) -> None:
        while state.pending_conditions:
            pending = state.pending_conditions[0]
            update = pending.update
            self._apply_condition(state, update, facts[id(update)] if facts else None, received=pending.received_at)
            state.pending_conditions.pop(0)

    def _apply_condition(self, state: SessionState, update: ConditionUpdate, extracted=..., *,
                         received: datetime | None = None) -> ConditionChange:
        if extracted is ...:
            extracted = self._condition_facts(state, update)
        with self.store.lock(state.session_id):
            before = state.profile.model_copy(deep=True)
            earlier_show = (state.entry_profile.get("team_scope") or {}).get("show")
            state.entry_profile.pop("meal_clearance", None)
            queued = bool(received and not state.eval_mode and state.entry_profile.get("coordinator")
                          and state.entry_profile.get("interactive"))
            incoming = queued or update.new_condition_text != state.profile.raw_text
            if incoming:
                state.follow_up_focus = None  # 运行中补充了新条件，重新检查涉及的专家。
            effective = update.structured_patch
            if incoming and state.entry_profile.get("coordinator"):
                coordination.accept_change(state, update, extracted)
                if order := getattr(extracted, "fixed_order", None):
                    from core.commissions import stage
                    stage(state, order)
                if state.entry_profile.get("deferred_choice"):
                    effective = ProfilePatch()
                if state.entry_profile.get("cancelled_by_change") and not state.entry_profile.get("requires_safety_review"):
                    effective = ProfilePatch()
            if effective is None and state.immediate_alerts:
                # 求助原话留在 ConditionChange，不将他人症状或问题文字写成本人长期限制。
                effective = ProfilePatch()
            if effective is None:
                effective = (state.profile_manager.incremental_patch(update.new_condition_text, extracted)
                             if extracted is not None else state.profile_manager.patch_from_text(update.new_condition_text))
            after = state.profile_manager.apply_patch(effective)
            shift = None
            if incoming and queued and update.structured_patch is None:
                from core.calendar_revision import apply_revision, updated_profile
                shift = apply_revision(state, update.new_condition_text, extracted, interrupt=True)
                if shift:
                    after = updated_profile(after, shift)
                    state.profile_manager.profile = after.model_copy(deep=True)
                    scope = state.entry_profile["team_scope"]
                    if (earlier_show and not scope.get("show") and
                            (getattr(extracted, "scope", None) or {}).get("disposition") == "adjust"):
                        # 同一次任务只改日期，沿用之前已要求的展示列。可展示的实际内容由发布版本决定。
                        scope["show"] = list(earlier_show)
            if update.new_condition_text != state.profile.raw_text:
                from core.report_state import apply_report
                after = apply_report(after, update.new_condition_text)
                state.profile_manager.profile = after.model_copy(deep=True)
            if state.follow_up and "constraints" in effective.model_fields_set:
                for profile in (state.profile, after):
                    extra = profile.model_extra or {}
                    carried = extra.pop("continued_user_inputs", [])
                    if retained := [row for row in carried if row["quote"] in profile.constraints]:
                        extra["continued_user_inputs"] = retained
            changed = diff_profiles(before, after)
            # Appending the utterance is bookkeeping. Explicit dependencies on constraints
            # still participate in _invalidate_judgments via the before/after profiles.
            if (update.structured_patch is None and extracted is not None and "constraints" not in extracted
                    and effective.model_fields_set - {"constraints"}):
                changed = [name for name in changed if name != "constraints"]
            stale, preserved, owners = self._invalidate_judgments(state, changed, before, after)
            impact = getattr(extracted, "scope", None)
            if incoming and state.entry_profile.get("coordinator") and not state.eval_mode:
                owners = coordination.permitted_replans(state, owners, changed, stale)
                if shift:
                    state.invalidated_artifacts.update(a.artifact_id for a in state.artifacts
                                                       if a.expert_id != ExpertId.RISK_AUDITOR)
                    owners = {ExpertId(r) for r in state.entry_profile["team_scope"]["roles"]}
                    # 新原话已进 constraints，尚未登记 change。此处只召回需更新的安全复核；
                    # 新增风险依赖由登记后的 required_roles 和调度器独立补齐。
                    if (state.entry_profile.get("requires_safety_review") or state.entry_profile.get("clinical_review")
                            or state.profile.health_flags or state.profile.labs or state.profile.medications
                            or any(a.expert_id == ExpertId.RISK_AUDITOR for a in state.artifacts)
                            or any(j.owner == ExpertId.RISK_AUDITOR and j.node_id in stale for j in state.judgments)):
                        owners.add(ExpertId.RISK_AUDITOR)
            if (state.entry_profile.get("coordinator") and not state.artifacts
                    and state.follow_up and update.new_condition_text == state.profile.raw_text):
                # 本轮首次抽取的事实没有令任何当轮成果失效，参与范围按实际任务和历史依赖确定。
                owners = set(self._required_roles(state))
            if state.entry_profile.get("interactive") and update.new_condition_text != state.profile.raw_text:
                state.entry_profile.pop("review_menu", None)
                if impact:
                    state.entry_profile["last_change"] = impact
                if (not state.entry_profile.get("cancelled_by_change") and impact and impact["diet"] == "independent" and
                        set(impact["domains"]) <= {"movement", "safety"} and
                        not set(changed) - {"constraints", "goals", "sleep_window"}):
                    menu = next((r for r in reversed(state.artifacts) if r.expert_id == ExpertId.NUTRITIONIST), None)
                    if (menu and menu.artifact_id not in state.invalidated_artifacts
                            and menu.expert_id not in state.progress.failed | state.progress.degraded
                            and menu.expert_id not in state.replans
                            and has_catalog_support(menu, state.artifact_support.get(menu.artifact_id, ()))
                            and self._has_verified_support(state, state.artifact_support[menu.artifact_id])
                            and not any(n.node_id in stale and n.topic == "餐单复算" for n in state.judgments)):
                        owners.discard(ExpertId.NUTRITIONIST)
                        if "safety" in impact["domains"]:
                            owners.add(ExpertId.RISK_AUDITOR)
                            state.entry_profile["review_menu"] = len(state.condition_changes)
                if ExpertId.FITNESS_SCHEDULE in owners:
                    state.entry_profile["movement_review"] = True
            # 只移动固定安排时，已核算餐单仍是餐时复核的输入，不把它整份作废。
            # 行动专家基于真实餐位核对冲突；发现撞餐后才按目标餐位交回营养师。
            # 发布前仍独立检查 menu_collisions。费用、健康限制等同时变化时不能复用。
            if (changed == ["fixed_schedule"] and not state.entry_profile.get("meal_time_edit") and state.mode == "dynamic"
                    and not state.eval_mode and not isinstance(self.registry, MockRegistry)):
                menu = next((r for r in reversed(state.artifacts) if r.expert_id == ExpertId.NUTRITIONIST), None)
                if (menu is not None and menu.artifact_id not in state.invalidated_artifacts
                        and menu.expert_id not in state.progress.failed | state.progress.degraded
                        and menu.expert_id not in state.replans
                        and has_catalog_support(menu, state.artifact_support.get(menu.artifact_id, ()))
                        and self._has_verified_support(state, state.artifact_support[menu.artifact_id])):
                    owners.discard(ExpertId.NUTRITIONIST)
            targets = [expert for expert in EXPERT_ORDER if expert in owners]
            change = ConditionChange(
                new_condition_text=update.new_condition_text, structured_patch=update.structured_patch,
                before_profile=before, after_profile=after, updated_ids=stale,
                preserved_ids=preserved, target_experts=targets,
            )
            index = len(state.condition_changes)
            if queued:
                # 排队时间和纳入时间是两件事。历史重开不从失效事件时间反推用户何时发言。
                state.entry_profile.setdefault("group_received", {})[str(index)] = received.isoformat()
            state.condition_changes.append(change)
            for expert in targets:
                state.progress.failed.discard(expert)
                state.progress.retried.discard(expert)
                state.progress.retry_pending.discard(expert)
                state.replans.setdefault(expert, []).append(index)
                state.invalidated_artifacts.update(item.artifact_id for item in state.artifacts
                                                   if item.expert_id == expert)
            self.store.append(state, "condition_invalidated", ConditionInvalidated(
                new_condition_text=update.new_condition_text, updated_ids=stale,
                preserved_ids=preserved, target_experts=targets))
            if "fixed_schedule" in changed:
                remaining = {fixed_time(slot) for slot in after.fixed_schedule}
                removed = []
                for cid, identity in state.meal_collisions.items():
                    conflict = state.conflicts[cid]
                    if conflict.status == "OPEN" and identity.fixed_time not in remaining:
                        state.conflicts[cid] = conflict.model_copy(update={
                            "status": "RESOLVED", "resolved_by": "engine", "resolved_at": datetime.now(timezone.utc),
                        })
                        removed.append(cid)
                if removed:
                    self._record_dispatch(state, DispatchAction.VERIFY_CLAIM, "原固定安排已由用户移除",
                                          target=None, triggered=removed)
            return change

    def _invalidate_judgments(self, state: SessionState, changed: list[str],
                              before: UserHealthProfile, after: UserHealthProfile
                              ) -> tuple[list[str], list[str], set[ExpertId]]:
        before_data, after_data = before.model_dump(), after.model_dump()
        owners = {expert for name in changed for expert in FIELD_OWNERS.get(name, EXPERT_ORDER)}
        stale, preserved = [], []
        for index, node in enumerate(state.judgments):
            if node.status not in INVALIDATING_STATUSES:
                continue
            hit = any(profile_dependency_changed(dep, before_data, after_data)
                      for dep in node.depends_on_constraints)
            if hit:
                stale.append(node.node_id)
                owners.add(node.owner)
                state.judgments[index] = node.model_copy(update={"status": "STALE"})
            elif node.status in ("ADOPTED", "PRESERVED") and self._has_verified_support(state, node.evidence_ids):
                preserved.append(node.node_id)
                state.judgments[index] = node.model_copy(update={"status": "PRESERVED"})
        return stale, preserved, owners

    @staticmethod
    def _candidate_inputs_changed(target: ExpertId, result: ExpertResult,
                                  before: UserHealthProfile, after: UserHealthProfile) -> bool:
        # Untyped goal/constraint edits trigger a conservative follow-up.
        # Rejecting an in-flight artifact requires a specific affected input.
        changed = set(diff_profiles(before, after)) - {"goals", "constraints"}
        if any(target in FIELD_OWNERS.get(name, EXPERT_ORDER) for name in changed):
            return True
        before_data, after_data = before.model_dump(), after.model_dump()
        return any(profile_dependency_changed(dep, before_data, after_data)
                   for node in result.judgments for dep in node.depends_on_constraints)

    @staticmethod
    def _stale_ids(state: SessionState, target: ExpertId) -> list[str]:
        return [node.node_id for node in state.judgments if node.owner == target and node.status == "STALE"]

    @staticmethod
    def _replan_preserved(state: SessionState, target: ExpertId) -> list[str]:
        preserved = {node.node_id for node in state.judgments if node.status == "PRESERVED"}
        return list(dict.fromkeys(
            node_id for index in state.replans.get(target, ())
            for node_id in state.condition_changes[index].preserved_ids if node_id in preserved
        ))

    # ------------------------------------------------------------------ 调度记录
    def _record_dispatch(self, state: SessionState, action: DispatchAction, reason: str, *,
                         target: ExpertId | None, triggered: list[str] | None = None,
                         stale: list[str] | None = None, preserved: list[str] | None = None,
                         result_id: str | None = None, decision: Decision | None = None) -> DispatchEvent:
        with self.store.lock(state.session_id):
            event = DispatchEvent(
                step_index=len(state.dispatch_logs) + 1, action=action, reason=reason,
                timestamp=datetime.now(timezone.utc),
                triggered_by_conflicts=list(triggered or []), target_expert=target, result_artifact_id=result_id,
                updated_ids=list(stale or []), preserved_ids=list(preserved or []))
            if state.entry_profile.get("coordinator") and target is not None:
                event.assignment, event.review_only = coordination.delegation(state, target, triggered, action)
            if state.entry_profile.get("coordinator"):
                event.coordination = coordination.decision_record(state, event)
                from core.discussion import record
                record(state, event, decision)
            state.dispatch_logs.append(event)
            self.store.append(state, "dispatch_decision", event)
            return event

    @staticmethod
    def _mark_dispatch_outcome(state: SessionState, *, error: str | None = None,
                               artifact: ExpertResult | None = None, limitation: str | None = None) -> None:
        if not state.dispatch_logs:
            return
        data = state.dispatch_logs[-1].model_dump()
        if artifact is not None:
            data.update(result_artifact_id=artifact.artifact_id,
                        outcome=limitation or f"{artifact.expert_id} 返回 v{artifact.artifact_version}")
        else:
            data["outcome"] = error or "执行失败"
        state.dispatch_logs[-1] = DispatchEvent.model_validate(data)

    # ------------------------------------------------------------------ 收口
    def finish_turn(self, state: SessionState, choice: Decision) -> None:
        """冻结发布依据，锁外表达。写作期间的新条件拥有否决权，绝不重放上一轮的工具。"""
        from copy import copy
        lock = self.store.lock(state.session_id)
        with lock:
            if state.terminal or state.pending_conditions:
                return
            coordinated = state.entry_profile.get("coordinator")
            if (state.entry_profile.get("cancelled_by_change") and not state.immediate_alerts
                    and not state.entry_profile.get("requires_safety_review")):
                from core.service import _USER_STOP
                self._record_dispatch(state, choice.action, choice.reason, target=None)
                self._fail(state, _USER_STOP)
                return
            if coordinated and state.exercise_reassessment_required:
                # 本人急症后只有重新评估才能解除暂停，任何自由生成的文案都不能授权恢复。
                self._stop(state, choice.reason, triggered=choice.conflicts)
                return
            if coordinated and state.entry_profile.get("direct_reply") and not state.immediate_alerts:
                self._stop(state, choice.reason, team_reply=state.entry_profile["direct_reply"])
                return
            if coordinated and state.entry_profile.get("calendar_hold"):
                self._stop(state, choice.reason, triggered=choice.conflicts)
                return
            if (not (state.entry_profile.get("interactive") or coordinated) or state.immediate_alerts
                    or not coordinated and (not self.team_writer or len(team_dialogue.valid_participants(state)) < 2)
                    or coordinated and not state.progress.calls):
                self._stop(state, choice.reason, triggered=choice.conflicts)
                return
            view = copy(state)
            # 草稿核验只作用于写手读到的一致视图。等待总控时用户可以随时补充或修改条件。
            view.entry_profile = dict(state.entry_profile)
            if coordinated:
                view.entry_profile["delivery_checks"] = list(state.entry_profile.get("delivery_checks", ()))
            view.conflicts = {k: c.model_copy(update={"status": "UNRESOLVED"}) if c.status == "OPEN" else c
                              for k, c in state.conflicts.items()}
            draft = self._synthesize(view, choice.reason)
            if coordinated and (original := coordination.specialist_reply(view, draft)):
                self._stop(state, choice.reason, triggered=choice.conflicts, expert_reply=original)
                return
            state._writing = True

        def reserve():
            # 整轮至多两次交付请求，连同内容纠偏。新条件或取消立即撤销旧稿的写作资格。
            with lock:
                used = state.entry_profile.get("writer_calls", 0)
                if used >= 2 or state.terminal or state.pending_conditions or state.immediate_alerts:
                    return False
                state.entry_profile["writer_calls"] = used + 1
                return True

        try:
            reply = (coordination.write_reply(view, draft, self.model_manager, reserve)
                     if coordinated else self.team_writer(view, draft, self.model_manager))
        except Exception as exc:
            # 总结不持有写权限，也不能因为其服务异常就丢弃前面已验证的结果。
            logger.warning("团队答复改用核对摘要 (%s)", type(exc).__name__)
            reply = None
        with lock:
            state._writing = False
            if coordinated and not state.terminal and view.entry_profile.get("delivery_checks"):
                state.entry_profile["delivery_checks"] = view.entry_profile["delivery_checks"]
            if state.terminal or state.pending_conditions:
                return
            self._stop(state, choice.reason, triggered=choice.conflicts, team_reply=reply, writer_attempted=True)

    def _stop(self, state: SessionState, reason: str, *, triggered: list[str] | None = None,
              team_reply: str | None = None, writer_attempted: bool = False, expert_reply: str | None = None) -> None:
        with self.store.lock(state.session_id):
            if state.terminal:
                raise TerminalSessionError("会话只能发布一个终态")
            self._record_dispatch(state, DispatchAction.SYNTHESIZE_AND_STOP, reason,
                                  target=None, triggered=triggered)
            for cid, conflict in state.conflicts.items():
                if conflict.status == "OPEN":
                    state.conflicts[cid] = conflict.model_copy(update={"status": "UNRESOLVED"})
            plan = self._synthesize(state, reason)
            if state.entry_profile.get("interactive") or state.entry_profile.get("coordinator"):
                if team_reply:
                    plan.summary_markdown = team_reply
                if stop := getattr(plan, "exercise_stop", None):
                    if stop not in plan.summary_markdown.split("\n\n", 1)[0]:
                        plan.summary_markdown = f"**{stop}**\n\n" + plan.summary_markdown
                plan.reply_source = "team_model" if team_reply else "checked_summary" if writer_attempted else "expert"
                if state.entry_profile.get("coordinator"):
                    if (state.entry_profile.get("cancelled_by_change") and not state.immediate_alerts
                            and not state.exercise_reassessment_required and "撤销" not in plan.summary_markdown):
                        plan.summary_markdown = "本轮规划已撤销，只核对你补充的健康情况。\n\n" + plan.summary_markdown
                    if state.immediate_alerts:
                        plan.reply_source = "safety"
                    elif state.exercise_reassessment_required:
                        plan.reply_source = "safety"
                        notice = getattr(plan, "exercise_stop", None) or state.exercise_notice
                        notes = [notice, *plan.risk_redlines, *plan.uncertainty_clinic_list]
                        if state.published_menu_id and plan.meal_plan:
                            notes.append("本轮核过的餐食可在餐单里查看。")
                        plan.summary_markdown = "\n\n".join(dict.fromkeys(notes))
                    elif team_reply:
                        plan.reply_source = "coordinator" if state.entry_profile.get("direct_reply") else "team_model"
                    elif expert_reply:
                        plan.summary_markdown = expert_reply
                        plan.reply_source = "expert"
                    else:
                        plan.reply_source = "checked_summary"
                        if writer_attempted:
                            if reviewed := coordination.checked_schedule_note(state, plan):
                                plan.summary_markdown = reviewed + "\n\n" + plan.summary_markdown
                            plan.summary_markdown += "\n\n这次没能完成综合整理。上面保留了可以核对的内容。"
                        elif state.entry_profile.get("deferred_choice"):
                            plan.deferred_choice = True
                        elif (not state.clarification_skipped and not state.progress.calls
                              and not state.entry_profile.get("cancelled_by_change")
                              and not state.entry_profile.get("pending_fields")
                              and not state.entry_profile.get("schedule_review_pending")):
                            if notice := self.model_manager.failure_notice(state.session_id):
                                plan.summary_markdown = ("这次接待中断了，没有请同事处理，也没有更改安排。"
                                                         "重试时可以直接用原话。\n\n" + notice)
                            else:
                                plan.summary_markdown = ("我没能确认你这次想解决哪件事，还没有请同事处理或更改安排。"
                                                         "可以换个说法再试一次。")
                    if (state.entry_profile.get("direct_reply") or state.clarification_skipped
                            or state.entry_profile.get("deferred_choice")
                            or state.entry_profile.get("intake_failed")):
                        if previous := coordination.previous_plan(state):
                            plan.prior_plan_session_id = previous
                if (not state.eval_mode and not state.immediate_alerts and not state.clarification_skipped
                        and (not state.clarification_used and not state.condition_changes
                             or state.entry_profile.get("unclear_change"))
                        and not state.quarantined_claims and (ask := state.entry_profile.get("question"))):
                    from core.discussion import user_already_asked
                    if not user_already_asked(state, plan, ask):
                        plan.next_question = ask
            from core.discussion import spoken_question, unanswered
            if not (getattr(plan, "next_question", None) or {}).get("blocking"):
                if prompt := spoken_question(state, plan):
                    plan.next_question = prompt
            if notes := unanswered(state, plan):
                plan.summary_markdown += "\n\n" + "\n".join(notes)
            if getattr(plan, "exercise_stop", None):
                from core.delivery_summary import stopped_meal_note
                if note := stopped_meal_note(state, plan):
                    plan.summary_markdown += "\n\n" + note
            if getattr(plan, "canteen_checks", None) and getattr(plan, "reply_source", None) in (
                    "team_model", "checked_summary"):
                from core.delivery_summary import canteen_reminder
                from core.coordinator import needs_canteen_note
                if needs_canteen_note(state, plan):
                    plan.summary_markdown += "\n\n" + canteen_reminder(plan.canteen_checks)
            if state.entry_profile.get("coordinator") and not state.eval_mode and getattr(plan, "reply_source", None) in (
                    "team_model", "checked_summary"):
                from core.group_plan import appendix
                if detail := appendix(state, plan):
                    plan.summary_markdown += "\n\n" + detail
            if state.entry_profile.get("redated_menu"):
                from core.menu_redating import rollback_redating
                rollback_redating(state, plan)
            if state.entry_profile.get("coordinator") and not state.immediate_alerts and not state.eval_mode:
                if ((state.clarification_skipped or state.entry_profile.get("deferred_choice"))
                        and state.clarification_request and state.clarification_request.help
                        and not state.exercise_reassessment_required):
                    plan.summary_markdown = state.clarification_request.help + "\n\n" + plan.summary_markdown
                from core.commissions import attach_offer
                attach_offer(state, plan)
                if receipt := state.entry_profile.get("fixed_receipt"):
                    plan.fixed_receipt = receipt
                    if not state.progress.calls:
                        plan.summary_markdown = receipt
                        plan.reply_source = "checked_summary"
                    else:
                        plan.summary_markdown += "\n\n" + receipt
            self.store.append(state, "plan_updated", plan)
            state.token_usage = self.model_manager.summarize(state.session_id)
            state.finished_at = self.store.now()
            self.store.append(state, "session_completed", SessionCompleted(
                status="completed", elapsed_ms=state.elapsed_ms(), total_token_usage=state.token_usage))
            self.store.complete(state, plan, reason=reason)

    @staticmethod
    def _without_extensions(model: PublicModel) -> PublicModel:
        return type(model).model_validate(business_fields(model))

    def _synthesize(self, state: SessionState, reason: str) -> FinalHealthPlan:
        # 只从本次复核重新建立可继承的凭据，上一轮的原件保留在原会话中。
        state.published_menu_id = state.published_activity_basis = None
        latest = {item.expert_id: item for item in state.artifacts}
        # 当轮经独立回放的运动急症仍应交付原提醒和引文，暂停说明只用于后续轮。
        paused = bool(state.follow_up and state.follow_up.exercise_reassessment_required) or state.stopped_reference
        unresolved = [item for item in state.conflicts.values()
                      if item.status == "UNRESOLVED" and item.code != "MISSING_CRITICAL_LAB"]
        all_conflicts = list(state.conflicts.values())

        isolated = isolation_status(state.conflicts, state.evidences, state.judgments)
        repeats_isolated_text = isolated.repeats

        # Timing is separable from independently verified portions and prices.
        # Relax only conflicts whose exact meal and fixed interval replay on
        # the current menu; never relax dietary, safety or unknown conflicts.
        menu = latest.get(ExpertId.NUTRITIONIST)
        timing: dict[tuple[str, int], str] = {}
        localized: set[str] = set()
        if (state.entry_profile.get("interactive") and menu and not isinstance(self.registry, MockRegistry)
                and has_catalog_support(menu, state.artifact_support.get(menu.artifact_id, ()))):
            original = menu.structured_artifact
            for collision in sorted(menu_collisions(original, state.profile), key=lambda item: item.fixed_index):
                fixed = state.profile.fixed_schedule[collision.fixed_index]
                timing[collision.meal] = f"与 {fixed.start_time}–{fixed.end_time} 的固定安排重叠"
            for report in unresolved:
                identity = state.meal_collisions.get(report.conflict_id)
                if (not identity or report.code != "SCHEDULE_COLLISION" or
                        report.raised_by != ExpertId.FITNESS_SCHEDULE or
                        identity not in menu_collisions(original, state.profile, conflict=report, identity=identity)):
                    continue
                localized.add(report.conflict_id)
                fixed = state.profile.fixed_schedule[identity.fixed_index]
                note = timing.get(identity.meal, f"赶往或离开 {fixed.start_time}–{fixed.end_time} 的安排需要时间")
                if getattr(report, "locked_meal", False) and "保留你的约定" not in note:
                    note += "，保留你的约定，等你确认哪项可以挪"
                timing[identity.meal] = note

        def blocked(result: ExpertResult) -> bool:
            return any(
                (conflict.code not in ISOLATION_CODES and conflict.status == "UNRESOLVED"
                 and conflict.conflict_id not in localized)
                and (result.expert_id in (conflict.target_expert, conflict.raised_by)
                     or conflict.target_artifact_id == result.artifact_id)
                for conflict in all_conflicts
            )

        def current_dependencies(node: JudgmentNode) -> bool:
            for dep in node.depends_on_constraints:
                owner = EXPERT_BY_ID.get(dep.partition(".")[0])
                if owner is not None and owner != node.owner:
                    upstream = latest.get(owner)
                    if owner in failed_plans or upstream is None or upstream.artifact_id in state.invalidated_artifacts:
                        return False
            return True

        if (state.entry_profile.get("schedule_review_pending") and not isinstance(self.registry, MockRegistry)
                and (action := latest.get(ExpertId.FITNESS_SCHEDULE)) is not None
                and action.artifact_id not in state.invalidated_artifacts
                and action.expert_id not in state.progress.failed | state.progress.degraded and not blocked(action)
                and self._has_verified_support(state, state.artifact_support.get(action.artifact_id, ()))):
            from core.profile_extract import periodic_activity_clearance
            if proof := periodic_activity_clearance(state, action):
                state.entry_profile["periodic_activity_clearance"] = proof
                state.entry_profile.pop("schedule_review_pending", None)
        from core.periodic_followup import check_periodic_publication
        check_periodic_publication(state, latest.get(ExpertId.FITNESS_SCHEDULE))
        check_time = (state.entry_profile.get("schedule_review_pending") or state.entry_profile.get("cancelled_by_change")
                      or state.entry_profile.get("pending_fields") or state.entry_profile.get("unclear_change"))
        from core import discussion
        # 未通过最新条件复核的旧版仍保存在讨论记录，不能既发布“已核验”又让人不要执行。
        # 文案纠偏和组长写作失败不属于专家重排失败，独立核过的产物仍可交付。
        failed_plans = ((state.progress.failed | state.progress.degraded) & {ExpertId.FITNESS_SCHEDULE, ExpertId.NUTRITIONIST}
                        if discussion.enabled(state) else set())

        def publish(expert: ExpertId):
            if expert in failed_plans:
                return None
            if (state.follow_up and state.follow_up.archived_window == state.profile.plan_start_date
                    and expert != ExpertId.RISK_AUDITOR):
                return None
            if (state.immediate_alerts or check_time) and expert != ExpertId.RISK_AUDITOR:
                return None
            if paused and expert == ExpertId.FITNESS_SCHEDULE:
                return None
            result = latest.get(expert)
            if result is not None:
                result = retain_for_context(result, isolated)
            if (result is None or result.artifact_id in state.invalidated_artifacts or blocked(result)
                    or not self._has_verified_support(state, state.artifact_support[result.artifact_id])):
                return None
            nodes = [node for node in state.judgments
                     if node.owner == expert and node.artifact_version == result.artifact_version
                     and node.node_id not in isolated.judgments]
            catalog = has_catalog_support(result, state.artifact_support[result.artifact_id])
            is_numeric_menu = isinstance(result.structured_artifact, NutritionArtifact) and not isinstance(self.registry, MockRegistry)
            if not is_numeric_menu and any(
                    node.status not in ("ADOPTED", "PRESERVED") or not current_dependencies(node)
                    or not self._has_verified_support(state, node.evidence_ids) for node in nodes):
                return None
            if catalog and ((not timing and menu_collisions(result.structured_artifact, state.profile))
                            or not any(node.topic == "餐单复算" and node.status in {"ADOPTED", "PRESERVED"}
                                       and self._has_verified_support(state, node.evidence_ids) for node in nodes)):
                return None
            artifact = self._without_extensions(result.structured_artifact)
            if isinstance(artifact, FitnessArtifact) and not isinstance(self.registry, MockRegistry):
                from core.action_review import publish_activity_details
                publish_activity_details(result.structured_artifact, artifact)
                # A replay validates exercise increments, not the upstream daily baseline.
                for day in artifact.daily_totals.values():
                    day.total_tdee_kcal = None
            if is_numeric_menu:
                # The catalog check covers meal quantities, costs and macros only.
                if not catalog and any(
                        item.source_ref == result.artifact_id + ".meal_timing"
                        and item.evidence_id in state.artifact_support[result.artifact_id]
                        and item.verification_status == "VERIFIED" for item in result.evidences):
                    # 核对过的外食时段可供排程，但不产生可继承、可改菜的目录餐单。
                    artifact.timing_source = result.artifact_id
                    for key, day in artifact.daily_plans.items():
                        meal, = day.meals
                        meal.meal_slot = result.structured_artifact.daily_plans[key].meals[0].meal_slot
                        meal.meal_kind = meal.scene = "external"
                if catalog:
                    original = result.structured_artifact
                    for key, day in artifact.daily_plans.items():
                        for source, meal in zip(original.daily_plans[key].meals, day.meals):
                            # 经核验的枚举帮助区分部分餐次。原始工具轨迹和外食描述均不发布。
                            for field, allowed in (
                                ("meal_slot", ("breakfast", "lunch", "dinner")),
                                ("meal_kind", ("catalog", "external", "skipped")),
                                ("scene", ("home", "canteen", "takeaway", "convenience", "external", "banquet")),
                            ):
                                value = getattr(source, field, None)
                                if value in allowed:
                                    setattr(meal, field, value)
                            if getattr(source, "meal_kind", None) in {"external", "skipped"}:
                                meal.foods = ["外部餐食（详情未知）" if source.meal_kind == "external" else "未安排餐位"]
                        day.daily_target_kcal = None
                        day.baseline_tdee_kcal = None
                        day.total_purine_mg = None
                    from tools.nutrition_delivery import show_verified_meal_details
                    show_verified_meal_details(original, artifact)
                    for (day, index), note in timing.items():
                        artifact.daily_plans[day].meals[index].pending_time = note
            return None if repeats_isolated_text(business_fields(artifact)) else artifact

        adopted = []
        selected_claims = set()
        for node in state.judgments:
            if node.owner in failed_plans:
                continue
            if check_time and node.owner != ExpertId.RISK_AUDITOR:
                continue
            if (state.entry_profile.get("last_change", {}).get("disposition") in ("consult", "replace")
                    and node.owner != ExpertId.RISK_AUDITOR and any(
                        row.expert_id == node.owner and row.artifact_version == node.artifact_version
                        and row.artifact_id in state.invalidated_artifacts for row in state.artifacts)):
                continue
            if paused and node.owner == ExpertId.FITNESS_SCHEDULE:
                continue
            owner_latest = latest.get(node.owner)
            if (owner_latest is None or blocked(owner_latest) or node.node_id in isolated.judgments
                    or node.status not in ("ADOPTED", "PRESERVED")
                    or not current_dependencies(node)
                    or repeats_isolated_text([node.topic, node.claim])
                    or not self._has_verified_support(state, node.evidence_ids)):
                continue
            key = (node.owner, node.topic, node.claim, tuple(node.depends_on_constraints))
            if key in selected_claims:
                continue
            if node.status == "PRESERVED" or (
                node.artifact_version == owner_latest.artifact_version
                and owner_latest.artifact_id not in state.invalidated_artifacts
            ):
                adopted.append(node)
                selected_claims.add(key)

        risk = publish(ExpertId.RISK_AUDITOR)
        clinic = list(risk.uncertainty_clinic_list) if risk is not None else []
        if (any(conflict.code == "MISSING_CRITICAL_LAB" for conflict in all_conflicts)
                and (not clinic or state.entry_profile.get("dialogue_protocol") != 2)):
            clinic.append("缺少关键资料，相关判断仍需核实")
        redlines = list(risk.redlines) if risk is not None else []
        if state.immediate_alerts:
            # 即使专家执行失败，独立的本地安全提示仍可交付；不补造专家判断或依据。
            redlines = list(state.immediate_alerts)
            adopted = [node for node in adopted if node.owner == ExpertId.RISK_AUDITOR and node.claim in redlines]
        elif paused:
            clinic.append(state.exercise_notice)
        from core.risk_review import needs_safety_review, planning_holds
        risk_ready = bool(risk and ExpertId.RISK_AUDITOR not in state.progress.failed | state.progress.degraded)
        holds = (planning_holds(state, latest.get(ExpertId.RISK_AUDITOR), supported=risk_ready)
                 if state.entry_profile.get("coordinator") else {})
        missing_safety = state.entry_profile.get("coordinator") and needs_safety_review(state) and not risk_ready
        if missing_safety and not state.immediate_alerts:
            scope = state.entry_profile.get("team_scope") or {}
            planning = {ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE}
            requested = set(scope.get("roles", ())) | set(latest)
            if planning & requested and not scope.get("ask_only"):
                from core.risk_review import screening_only
                if discussion.enabled(state) and screening_only(state.profile, latest.get(ExpertId.RISK_AUDITOR)):
                    clinic.append("已做急症筛查，但这不能确认方案是否适合你。依赖安全核验的安排尚未发布，"
                                  "需要先由专业人员评估适用限制。")
                else:
                    clinic.append("安全前提还没核实，暂不发布依赖它的饮食或运动安排。")
            elif (not clinic and not redlines
                  and not discussion.answered_precaution(state, latest.get(ExpertId.RISK_AUDITOR))):
                clinic.append("这次的健康判断还缺少可靠依据，请核对原始信息后再判断。")
        elif holds and not state.immediate_alerts:
            scope = state.entry_profile.get("team_scope") or {}
            for role in holds:
                if role in scope.get("roles", ()) and scope.get("ask_only") is False:
                    if role == ExpertId.FITNESS_SCHEDULE and state.entry_profile.get("hold_activity"):
                        continue  # The actual pause and its source are presented below.
                    what = "饮食" if role == ExpertId.NUTRITIONIST else "运动"
                    clinic.append(f"{what}安排暂未发布，{holds[role]}。")
        adopted = [node for node in adopted if node.owner not in holds]
        meal_plan = (None if ExpertId.NUTRITIONIST in holds or state.entry_profile.get("review_menu") is not None
                     else publish(ExpertId.NUTRITIONIST))
        # 只有本次收口认可的目录餐单能作为下一轮的复算起点。单凭最新候选、
        # 专家自报的 complete 标记或一段历史回复都不足以授权继承。
        menu = latest.get(ExpertId.NUTRITIONIST)
        if (meal_plan is not None and menu is not None
                and menu.expert_id not in state.progress.failed | state.progress.degraded
                and has_catalog_support(menu, state.artifact_support.get(menu.artifact_id, ()))):
            state.published_menu_id = menu.artifact_id
        action = latest.get(ExpertId.FITNESS_SCHEDULE)
        activity = None if ExpertId.FITNESS_SCHEDULE in holds else publish(ExpertId.FITNESS_SCHEDULE)
        if state.entry_profile.get("hold_activity"):
            # 专家只能收紧。保留独立红旗核验的空日程及就医提示，不把它当作活动计划作废。
            stopping = (action and (getattr(action.structured_artifact, "planning_audit", None) or {}).get(
                "reason") == "red_flag" and activity and not activity.exercise_sessions)
            if not stopping:
                activity = None
                adopted = [node for node in adopted if node.owner != ExpertId.FITNESS_SCHEDULE]
            if (not stopping and not paused and not state.immediate_alerts and not redlines
                    and (not discussion.enabled(state) or discussion.has_movement_request(state))):
                clinic.append("运动安排暂缓，安全条件还需要核实。")
        if (activity is not None and (activity.exercise_sessions or getattr(activity, "activity_log", None)) and action is not None
                and not isinstance(self.registry, MockRegistry)
                and not {action.expert_id, ExpertId.RISK_AUDITOR} & (state.progress.failed | state.progress.degraded)):
            audit = getattr(action.structured_artifact, "planning_audit", {}) or {}
            # 只有引擎已按当时风险和餐时回放通过的公开行动产物才能交给续轮复算。
            # 替代动作的旧证据编号、工具轨迹和未公开扩展均不转入本轮。
            if (isinstance(audit, dict) and audit.get("mode") == "model_tool_loop"
                    and isinstance(audit.get("constraints"), dict) and not repeats_isolated_text(audit["constraints"])):
                state.published_activity_basis = dict(
                    session_id=state.session_id, artifact_id=action.artifact_id,
                    artifact_version=action.artifact_version, plan_start_date=state.profile.plan_start_date,
                    activity={**activity.model_dump(mode="json"), "replaced_exercises": []},
                    scope=audit.get("scope"), constraints=audit["constraints"],
                    availability_windows=audit.get("availability_windows"),
                    health_flags=state.profile.model_dump(mode="json")["health_flags"],
                    risk=risk.model_dump(mode="json") if risk is not None else None,
                )
        from core.delivery_summary import canteen_checks, compose
        summary = compose(state, latest, meal_plan=meal_plan, activity=activity, risk=risk,
                          redlines=redlines, clinic=clinic, unresolved=unresolved, paused=paused, isolated=isolated)
        if notice := self.model_manager.failure_notice(state.session_id):
            summary += "\n\n" + notice
        plan = FinalHealthPlan(
            risk_redlines=redlines,
            adopted_judgment_ids=[node.node_id for node in adopted],
            uncertainty_clinic_list=clinic, quarantine_notes=list(state.quarantined_claims),
            meal_plan=meal_plan, exercise_and_schedule=activity,
            unresolved_conflicts=[c.model_copy(update={"localized": True}) if c.conflict_id in localized else c
                                  for c in unresolved], summary_markdown=summary,
        )
        if checks := canteen_checks(state, meal_plan, menu):
            plan.canteen_checks = checks
        if state.stopped_reference and not state.immediate_alerts:
            plan.exercise_stop = state.exercise_notice
        if ((state.entry_profile.get("interactive") or state.entry_profile.get("coordinator"))
                and activity and not activity.exercise_sessions
                and action and not isinstance(self.registry, MockRegistry)):
            team_dialogue.publish_stop(state, plan, action, latest, adopted, risk)
        return plan

    # ------------------------------------------------------------------ 工具
    def _fail(self, state: SessionState, message: str) -> None:
        try:
            with self.store.lock(state.session_id):
                if state.terminal:
                    logger.info("会话 %s 已有终态，不覆盖为失败", state.session_id)
                    return
                # 与正常结束一致：先写终态事件，再翻转状态。
                if state.pending_conditions:
                    try:
                        self._apply_pending(state)
                    except Exception:
                        message = "会话失败，部分已接收条件未能应用"
                state.token_usage = self.model_manager.summarize(state.session_id)
                if state.entry_profile.get("redated_menu"):
                    from core.menu_redating import rollback_redating
                    rollback_redating(state)
                self.store.append(state, "error", SessionError(message=message))
                self.store.fail(state, message)
        except TerminalSessionError:
            logger.info("会话 %s 已有终态，不再写错误事件", state.session_id)

    @staticmethod
    def _as_expert(expert_id: str) -> ExpertId:
        try:
            return ExpertId(expert_id)
        except ValueError:
            raise ValueError(f"未知专家：{expert_id}") from None
