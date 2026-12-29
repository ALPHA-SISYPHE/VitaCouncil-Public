"""会话状态与事件记录。

A 负责事件的存储与读取机制；SSE 和网络层由 C 实现。这里保证：
- 每个会话独立维护状态，事件 ID 在会话内从 1 连续递增，不复用、不跳号；
- 快照与事件属于同一会话，读不出别的会话的事件；
- 支持从头读、晚连接读、按 after_event_id 补读，并用终态事件判断读取结束；
- 并发写入时事件顺序与状态保持一致。
"""

from __future__ import annotations

import threading
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from pydantic import ValidationError

from core.conflict_identity import MealCollision
from core.profile import ProfileManager
from core.schemas import (
    ClarificationRequest, ConditionChange, ConditionUpdate, ConflictSignal, DispatchEvent,
    EvidenceItem, ExpertId, ExpertResult, FinalHealthPlan, JudgmentNode, SessionEvent,
    SessionSnapshot, SessionStatus, TokenUsage, UserHealthProfile,
)

TERMINAL_EVENTS = frozenset({"session_completed", "error"})
_TERMINAL_STATUS = frozenset({"completed", "failed"})
EXERCISE_REASSESSMENT_NOTICE = (
    "此前你本人收到过紧急求助提醒，能否恢复运动还需要专业人员评估。"
    "本对话暂停安排训练。如果症状仍在，请按先前提醒立即联系当地急救。"
    "经专业人员确认可以恢复运动后，请新开对话重新评估训练安排。"
)
PAUSED_REFERENCE_NOTICE = (
    "不用照这条旧安排走。你后来收到了停练提醒，这条记录只供回看。"
    "请先按最近的安全提醒处理，恢复运动前需要由专业人员评估。"
)


class SessionNotFound(KeyError):
    """未知会话。C 对外映射为 404。"""


class TerminalSessionError(RuntimeError):
    """会话已结束仍尝试写入。C 对外映射为 409。"""


class InvalidSessionState(RuntimeError):
    """当前状态不允许该操作，例如没有待答澄清。"""


@dataclass
class PendingCondition:
    """专家执行期间收到、尚未应用到画像的条件变更。"""

    update: ConditionUpdate
    received_at: datetime


@dataclass(frozen=True)
class FollowUpContext:
    """只读续轮参考。旧轮次中的历史材料不得作为当前轮次证据。"""

    parent_session_id: str
    history: tuple[dict[str, str], ...]
    published: dict[str, Any]
    # 供营养工具复算的最小资料，不把前一轮 ID 放入新会话的 latest_artifacts。
    meal_basis: dict[str, Any] | None = None
    activity_basis: dict[str, Any] | None = None
    can_focus: bool = False
    exercise_reassessment_required: bool = False
    archived_window: str | None = None
    # 取消或待确认的一轮保留实际父节点，但不能冒充上一份已发布安排的出处。
    published_session_id: str | None = None
    # Only previously screened, unchanged, non-clinical instructions may skip a new consultation.
    screened_constraints: tuple[str, ...] = ()

    def for_new_period(self, archived_window: str | None):
        """跨期保留可追溯的长期偏好，移除旧期的库存、锁餐和活动授权。"""
        from dataclasses import replace
        basis = self.meal_basis
        if basis:
            facts = [fact for fact in basis["constraint_facts"]
                     if not fact.get("date") and fact["kind"] != "lock"]
            keep = facts or basis.get("period_choice_required") or basis.get("budget_sources")
            basis = dict(basis, meals=[], constraint_facts=facts) if keep else None
            if basis:
                for name in ("start_date", "period_days", "meal_slots", "inventory"):
                    basis.pop(name, None)
        published = {k: v for k, v in self.published.items() if k != "recent_dialogue"
                     and (archived_window or k not in {"meals", "activity", "meal_status"})}
        return replace(self, archived_window=archived_window, published=published,
                       meal_basis=basis, activity_basis=None, can_focus=False)

    def hints(self, expert: ExpertId) -> dict[str, Any]:
        fields = {
            ExpertId.RISK_AUDITOR: ("risk", "activity"),
            ExpertId.NUTRITIONIST: ("risk", "meals", "meal_status"),
            ExpertId.FITNESS_SCHEDULE: ("risk", "meals", "activity", "actual_activity"),
        }[expert]
        hints = {
            "follow_up_history": list(self.history),
            "previous_published_turn": {
                "session_id": self.published_session_id or self.parent_session_id,
                **{key: self.published[key] for key in fields if key in self.published},
            },
        }
        if self.archived_window:
            # 旧周仅供答疑。上一期的展示字段不能触发本期的编辑/复核权限。
            previous = hints["previous_published_turn"]
            previous["archived_window"] = self.archived_window
            previous["archive"] = {key: previous.pop(key) for key in ("meals", "meal_status", "activity", "actual_activity")
                                   if key in previous}
        if self.exercise_reassessment_required:
            hints["previous_published_turn"]["exercise_reassessment_required"] = True
            if EXERCISE_REASSESSMENT_NOTICE not in self.published.get("risk", {}).get("to_confirm", []):
                hints["previous_published_turn"]["exercise_notice"] = EXERCISE_REASSESSMENT_NOTICE
        if expert == ExpertId.NUTRITIONIST and self.meal_basis is not None:
            hints["follow_up_meal_basis"] = self.meal_basis
        if expert == ExpertId.FITNESS_SCHEDULE and self.activity_basis is not None:
            hints["follow_up_activity_basis"] = self.activity_basis
        return deepcopy(hints)


@dataclass
class SessionState:
    """一次群聊会话的全部状态。写入一律经由 SessionStore，由它加锁。"""

    session_id: str
    profile_manager: ProfileManager
    entry_profile: dict = field(default_factory=dict, init=False)
    mode: str
    use_memory: bool
    eval_mode: bool = False
    calendar_today: date = field(default_factory=date.today)
    calendar_locked: bool = False
    status: SessionStatus = "running"
    round_count: int = 0
    artifacts: list[ExpertResult] = field(default_factory=list)
    evidences: list[EvidenceItem] = field(default_factory=list)
    judgments: list[JudgmentNode] = field(default_factory=list)
    artifact_support: dict[str, tuple[str, ...]] = field(default_factory=dict)
    invalidated_artifacts: set[str] = field(default_factory=set)
    quarantined_evidence: set[str] = field(default_factory=set)
    quarantined_text: set[str] = field(default_factory=set)
    isolated_conflicts: set[str] = field(default_factory=set)
    conflicts: dict[str, ConflictSignal] = field(default_factory=dict)
    meal_collisions: dict[str, MealCollision] = field(default_factory=dict)
    dispatch_logs: list[DispatchEvent] = field(default_factory=list)
    events: list[SessionEvent] = field(default_factory=list)
    condition_changes: list[ConditionChange] = field(default_factory=list)
    replans: dict[ExpertId, list[int]] = field(default_factory=dict)
    pending_conditions: list[PendingCondition] = field(default_factory=list)
    follow_up: FollowUpContext | None = None
    published_menu_id: str | None = None
    published_activity_basis: dict[str, Any] | None = None
    immediate_alerts: tuple[str, ...] = ()
    self_immediate_alert: bool = False
    follow_up_focus: ExpertId | None = None
    pending_clarification: ClarificationRequest | None = None
    clarification_used: bool = False
    clarification_answer: dict[str, str] | None = None
    clarification_skipped: bool = False
    clarification_assumptions: list[str] = field(default_factory=list)
    quarantined_claims: list[str] = field(default_factory=list)
    final_plan: FinalHealthPlan | None = None
    token_usage: TokenUsage = field(default_factory=TokenUsage)
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    stop_reason: str = ""
    clarification_request: ClarificationRequest | None = None
    intervention: ConditionUpdate | None = None
    progress: RunProgress = field(default_factory=lambda: RunProgress())
    # 仅在专家调用期间保留阶段与工具名。不会进入快照、事件、黑板或续轮。
    expert_activity: tuple[ExpertId, str, int, str | None] | None = field(default=None, init=False, repr=False)
    clarification_timer: threading.Timer | None = None
    finished: threading.Event = field(default_factory=threading.Event)

    @property
    def terminal(self) -> bool:
        return self.status in _TERMINAL_STATUS

    @property
    def emergency_reassessment(self) -> bool:
        # 紧急插话、澄清和首问共用同一状态。续轮截断历史或执行失败不代表解除。
        return self.self_immediate_alert or bool(self.follow_up and self.follow_up.exercise_reassessment_required)

    @property
    def stopped_reference(self) -> bool:
        # 追问一条中途已停用的记录只能解释当时状态。不能把普通停练升级成曾发生急症。
        return bool(self.entry_profile.get("stopped_reference") and not self.emergency_reassessment)

    @property
    def exercise_reassessment_required(self) -> bool:
        return self.emergency_reassessment or self.stopped_reference

    @property
    def exercise_notice(self) -> str:
        return PAUSED_REFERENCE_NOTICE if self.stopped_reference else EXERCISE_REASSESSMENT_NOTICE

    @property
    def profile(self) -> UserHealthProfile:
        return self.profile_manager.profile

    def elapsed_ms(self) -> int:
        end = self.finished_at or datetime.now(timezone.utc)
        return max(0, int((end - self.started_at).total_seconds() * 1000))

    def expert_artifact_count(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.artifacts:
            counts[str(item.expert_id)] = counts.get(str(item.expert_id), 0) + 1
        return counts


@dataclass
class RunProgress:
    """澄清暂停期间保留首轮进度与调用上限。"""

    first_attempted: set[ExpertId] = field(default_factory=set)
    calls: int = 0
    revisions: dict[ExpertId, int] = field(default_factory=dict)
    failed: set[ExpertId] = field(default_factory=set)
    degraded: set[ExpertId] = field(default_factory=set)
    retry_pending: set[ExpertId] = field(default_factory=set)
    retried: set[ExpertId] = field(default_factory=set)
    interventions_done: bool = False
    clarifying_expert: ExpertId | None = None
    next_round_robin: int = 0


class SessionStore:
    """线程安全的事件与状态仓库。每个会话一把锁，不同会话互不阻塞。"""

    def __init__(self, *, clock=None) -> None:
        self._sessions: dict[str, SessionState] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._guard = threading.Lock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # ---- 生命周期 ----
    def create(self, profile: UserHealthProfile, *, mode: str, use_memory: bool,
               eval_mode: bool = False, today=None) -> SessionState:
        session_id = f"s{uuid.uuid4().hex}"
        state = SessionState(
            session_id=session_id, profile_manager=ProfileManager.start(profile, today=today),
            mode=mode, use_memory=use_memory, eval_mode=eval_mode,
            calendar_today=today or date.today(), calendar_locked=profile.plan_start_date is not None,
            started_at=self._clock(),
        )
        with self._guard:
            self._sessions[session_id] = state
            self._locks[session_id] = threading.RLock()
        return state

    def now(self) -> datetime:
        return self._clock()

    def checkpoint(self, state: SessionState) -> None:
        """内存模式无需额外写入。本机档案只在可恢复的边界保存。"""

    def has_dependants(self, key: str, removed: list[str]) -> bool:
        return any(other.follow_up and other.follow_up.parent_session_id == key
                   for other in self._sessions.values())

    def exists(self, session_id: str) -> bool:
        return session_id in self._sessions

    def lock(self, session_id: str) -> threading.RLock:
        try:
            return self._locks[session_id]
        except KeyError:
            raise SessionNotFound(session_id) from None

    def get(self, session_id: str) -> SessionState:
        """返回状态对象供引擎读写。调用方须在 lock(session_id) 内修改。"""
        try:
            return self._sessions[session_id]
        except KeyError:
            raise SessionNotFound(session_id) from None

    def all_sessions(self) -> list[str]:
        with self._guard:
            return list(self._sessions)

    def forget(self, session_id: str) -> list[str]:
        """移除指定会话，向前清理仅被此分支使用的终态祖先。保留其他分支。"""
        removed = []
        current = session_id
        while current:
            try:
                with self.lock(current), self._guard:
                    state = self.get(current)
                    if removed and self.has_dependants(current, removed):
                        break
                    if state.status == "running":
                        raise InvalidSessionState("本轮会诊仍在运行，请在结束后删除")
                    if state.clarification_timer is not None:
                        state.clarification_timer.cancel()
                        state.clarification_timer = None
                    state.finished.set()
                    del self._sessions[current]
                    del self._locks[current]
                    removed.append(current)
                    current = state.follow_up.parent_session_id if state.follow_up else None
            except SessionNotFound:
                if not removed:
                    raise
                break  # 共享祖先可能已经被另一条显式删除请求清理。
        return removed

    # ---- 事件 ----
    def append(self, state: SessionState, event_type: str, payload: Any) -> SessionEvent:
        """追加事件。event_id 取当前末尾加一，调用方须持有该会话的锁。"""
        if state.terminal:
            raise TerminalSessionError(f"会话 {state.session_id} 已结束，不能再写事件")
        event = SessionEvent(
            event_id=len(state.events) + 1, session_id=state.session_id,
            timestamp=self._clock(), type=event_type, payload=payload,
        )
        state.events.append(event)
        return event

    def events_after(self, session_id: str, after_event_id: int = 0) -> list[SessionEvent]:
        return self.read_since(session_id, after_event_id)[0]

    def read_since(self, session_id: str, after_event_id: int = 0) -> tuple[list[SessionEvent], bool]:
        """返回独立的增量事件，以及会话是否已经结束。"""
        if type(after_event_id) is not int or after_event_id < 0:
            raise ValueError("事件游标须为非负整数")
        with self.lock(session_id):
            state = self.get(session_id)
            return [event.model_copy(deep=True) for event in state.events[after_event_id:]], state.terminal

    def replay_ended(self, events: list[SessionEvent]) -> bool:
        """读到终态事件即可停止转发。"""
        return any(event.type in TERMINAL_EVENTS for event in events)

    def snapshot(self, session_id: str, after_event_id: int = 0) -> SessionSnapshot:
        if type(after_event_id) is not int or after_event_id < 0:
            raise ValueError("事件游标须为非负整数")
        with self.lock(session_id):
            return self._snapshot(self.get(session_id), after_event_id)

    def _snapshot(self, state: SessionState, after_event_id: int = 0) -> SessionSnapshot:
        data = {
            "session_id": state.session_id, "status": state.status,
            "profile": state.profile, "mode": state.mode, "round_count": state.round_count,
            "pending_clarification": state.pending_clarification,
            "artifacts": list(state.artifacts), "evidences": list(state.evidences),
            "judgments": list(state.judgments),
            "conflicts": [state.conflicts[key] for key in sorted(state.conflicts)],
            "dispatch_logs": list(state.dispatch_logs), "events": state.events[after_event_id:],
            "condition_changes": list(state.condition_changes),
            "final_plan": state.final_plan, "total_token_usage": state.token_usage,
            "elapsed_ms": state.elapsed_ms(),
        }
        if getattr(state, "_temporary_agenda", None):
            from core.agenda import temporary_rows
            data["agenda_entries"] = temporary_rows(state)
        if state.follow_up is not None:
            prior = state.follow_up
            data["parent_session_id"] = prior.parent_session_id
            # 待确认或取消的父轮没有可比较的安排。只给实际发布的续轮提供历史对照指针。
            plan = state.final_plan
            if (plan and (plan.meal_plan or plan.exercise_and_schedule) and not state.immediate_alerts
                    and not prior.archived_window and prior.published_session_id
                    and prior.published_session_id != prior.parent_session_id):
                data["published_basis_session_id"] = prior.published_session_id
        if state.immediate_alerts:
            data["safety_interrupted"] = True
            if state.self_immediate_alert:
                data["self_immediate_alert"] = True
            # 在途专家可能尚未返回。插话回执和重连快照直接交付已识别的提醒。
            data["immediate_alerts"] = list(state.immediate_alerts)
        if state.entry_profile.get("interactive"):
            from core.group_thread import group_thread
            if thread := group_thread(state):
                data["group_thread"] = thread
            data["superseded"] = sorted(state.invalidated_artifacts)
            if not state.terminal or state.status == "failed":
                if state.pending_conditions:
                    data["pending_changes"] = [p.update.new_condition_text for p in state.pending_conditions]
                if state.pending_conditions or state.entry_profile.get("movement_review"):
                    data["activity_paused"] = True
            if not state.terminal:
                if not state.pending_conditions and not state.immediate_alerts and getattr(state, "_available_menu", None):
                    data["available_menu"] = state._available_menu
                if getattr(state, "_writing", False):
                    data["writing"] = True
        try:
            return SessionSnapshot.model_validate(data).model_copy(deep=True)
        except ValidationError as exc:  # 状态自相矛盾时明确暴露，不返回半成品
            raise InvalidSessionState(f"快照不满足协议：{exc.errors()[0]['msg']}") from None

    # ---- 状态迁移 ----
    def mark_waiting(self, state: SessionState, request: ClarificationRequest) -> None:
        # 协议要求服务返回当前快照：等待澄清时状态与待答问题必须同时更新。
        with self.lock(state.session_id):
            state.status = "waiting_clarification"
            state.pending_clarification = request
            state.clarification_used = True
            self.checkpoint(state)

    def resolve_clarification(self, state: SessionState, answers: dict[str, str] | None,
                              skip: bool) -> None:
        with self.lock(state.session_id):
            state.pending_clarification = None
            state.status = "running"
            state.clarification_answer = None if skip else answers
            state.clarification_skipped = skip
            if state.clarification_timer is not None:
                state.clarification_timer.cancel()
                state.clarification_timer = None

    def complete(self, state: SessionState, plan: FinalHealthPlan, *, reason: str) -> None:
        with self.lock(state.session_id):
            if state.terminal:
                raise TerminalSessionError("会话只能发布一个终态")
            from core.agenda import complete_temporary
            complete_temporary(state)
            state.status = "completed"
            state.final_plan = plan
            if state.finished_at is None:
                state.finished_at = self._clock()
            state.stop_reason = reason
            self.checkpoint(state)
            state.finished.set()

    def fail(self, state: SessionState, message: str) -> None:
        with self.lock(state.session_id):
            if state.terminal:
                return
            state.status = "failed"
            state.finished_at = self._clock()
            state.stop_reason = message
            if state.clarification_timer is not None:
                state.clarification_timer.cancel()
                state.clarification_timer = None
            state.pending_clarification = None
            self.checkpoint(state)
            state.finished.set()

    def elapsed_seconds_since(self, state: SessionState) -> float:
        return max(0.0, (self._clock() - state.started_at).total_seconds())
