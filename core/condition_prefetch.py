"""在旧专家请求返回前读取第一次普通插话。图中的会话工作线程仍是唯一采纳者。"""
from __future__ import annotations

from concurrent.futures import Future
from contextvars import Context
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from threading import BoundedSemaphore, Thread

from core import coordinator, team_dialogue
from core.model_client import CallGroup
from core.session import SessionState
from tools.report_text import report_changes


# 只接受能立即开始的工作。容量用尽时由原会话线程按原流程读取，不另排后台队列。
_slots = BoundedSemaphore(2)


@dataclass(frozen=True)
class ConditionInput:
    session_id: str
    calendar_today: date
    conversation: dict


@dataclass(frozen=True)
class Reading:
    facts: team_dialogue.GroundedUpdate
    pending_fields: tuple[str, ...]
    schedule_review_pending: bool


def start(state: SessionState, manager, reader) -> None:
    """在会话锁内调用。只复制获准的上下文，不复制工作线程、档案句柄或黑板。"""
    expert = getattr(state, "_expert_calls", None)
    entry = state.entry_profile
    if (not expert or not expert.in_flight.is_set() or not manager.extract_profile
            or state.status != "running" or state.mode != "dynamic" or state.eval_mode
            or not entry.get("interactive") or not entry.get("coordinator")
            or state.immediate_alerts or state.exercise_reassessment_required
            or state.use_memory or getattr(state, "_memory", None) is not None
            or state.condition_changes or len(state.pending_conditions) != 1
            or state.follow_up or state.intervention or state.pending_clarification or state.clarification_used
            or any(entry.get(k) for k in ("group_reply", "addressed", "confirm_edit", "clinical_review",
                                          "requires_safety_review", "pending_fields", "schedule_review_pending"))):
        return
    item, = state.pending_conditions
    update = item.update
    raw = update.new_condition_text
    if (update.structured_patch is not None or update.model_extra or "@" in raw or "＠" in raw
            or team_dialogue.requires_clinical_review(raw) or report_changes(raw)):
        return
    request = ConditionInput(state.session_id, state.calendar_today, deepcopy(coordinator.change_context(state, update)))
    copied = update.model_copy(deep=True)
    if not expert.in_flight.is_set() or not _slots.acquire(blocking=False):
        return
    job = Future()

    def read():
        # 取消和紧急提醒仅用于拦截后续请求。工作线程不能写会话或调用记忆接口。
        try:
            calls = CallGroup(request.session_id, stopped=lambda: state.terminal or bool(state.immediate_alerts))
            with manager.capture(calls):
                result = reader(request, copied)
        except BaseException as exc:
            # 与标准 Future 一样把异常交回消费方，避免工作线程退出后 result() 永久等待。
            job.set_exception(exc)
        else:
            job.set_result(result)
        finally:
            _slots.release()

    try:
        Thread(target=Context().run, args=(read,), name="vita-condition", daemon=True).start()
    except (RuntimeError, OSError):
        _slots.release()
        return
    # PendingCondition 的持久化字段仍只有用户输入和接收时刻。重启不恢复在途工作。
    item._prefetch = job
