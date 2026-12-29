"""单专家连续咨询与幂等回执。普通对话可持久化，临时对话只在本机内存中。"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from agents.conversation.expert_turn import ExpertConversation, run_expert_turn
from agents.live_runtime import observe_turn_progress, stop_on_team_alert
from api.meal_prep import prepare_meals
from core.mock_experts import ClarificationNeeded
from contextlib import nullcontext
from core import agenda
from core.local_archive import RequestScope, current_scope, expert_safety
from core.model_client import ModelCallError, ModelCallTimeout, ModelConfigError
from core.schemas import ExpertId, ExpertResult, UserHealthProfile
from core.service import EngineService, FOLLOW_UP_TEXT_LIMIT

_IDLE_SECONDS = 30 * 60
_MAX_THREADS = 64
_MAX_TURNS = 40
_MAX_USER_CHARS = 32_000
_NO_STORE = {"Cache-Control": "no-store"}


class ExpertTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: UserHealthProfile
    offer_id: str | None = Field(default=None, min_length=1, max_length=64)
    thread_id: str | None = Field(default=None, min_length=1, max_length=128)
    turn_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_.:-]{1,128}$")

    @field_validator("profile")
    @classmethod
    def check_profile(cls, profile: UserHealthProfile) -> UserHealthProfile:
        if len(profile.raw_text) > FOLLOW_UP_TEXT_LIMIT:
            raise ValueError("本轮问题过长")
        if profile.plan_start_date and date.fromisoformat(profile.plan_start_date) > date.max - timedelta(days=(profile.plan_days or 7) - 1):
            raise ValueError("规划首日无法覆盖所选周期")
        return profile


class TurnReceiptRequest(BaseModel):
    """只核对已发送的续问。无需重传问题、档案或模型参数。"""

    model_config = ConfigDict(extra="forbid")
    thread_id: str = Field(min_length=1, max_length=128)
    turn_id: str = Field(min_length=1, max_length=128)


class ExpertTurnResponse(BaseModel):
    thread_id: str
    result: ExpertResult
    service_offer: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    _report_change: bool = PrivateAttr(default=False)

    @classmethod
    def latest(cls, key: str, conversation: ExpertConversation, previous: ExpertResult | None) -> ExpertTurnResponse:
        """回执、重试和重开使用相同投影。更正标记不进入归档、评测或模型上下文。"""
        reviewed = conversation.supersedes_previous_report and conversation.review_report_pair(previous)
        packet = cls(thread_id=key, result=conversation.active_result() if reviewed else conversation.previous)
        packet.service_offer = getattr(packet.result, "service_offer", None)
        packet._report_change = reviewed
        return packet

    def for_workspace(self) -> ExpertTurnResponse:
        # 只投影给浏览器。会话持有的版本和下一轮模型上下文不携带备餐清单。
        result = self.result
        if self._report_change:
            result = result.model_copy(update={"supersedes_previous_report": True})
        elif "supersedes_previous_report" in (result.model_extra or {}):
            # 旧扩展字段本身不能充当本次更正的凭证。
            result = result.model_copy()
            result.model_extra.pop("supersedes_previous_report")
        if rows := prepare_meals(result):
            result = result.model_copy(update={"meal_preparation": rows})
        return self.model_copy(update={"result": result}) if result is not self.result else self


ProgressTool = Literal[
    "lookup_health_guidance", "validate_health_observations", "check_red_flags",
    "build_visit_brief", "report_boundary_signals", "search_health_references",
    "find_care_directory", "lookup_food_facts", "estimate_energy_needs",
    "calculate_meal_or_plan", "validate_nutrition_constraints", "apply_scoped_meal_revision", "review_planning_scope",
    "declare_nutrition_intent", "explain_planning_limit", "lookup_exercises",
    "check_available_slots", "commit_fitness_plan", "check_exercise_red_flags", "review_published_activity",
    "estimate_activity", "find_activity",
]


class _TurnProgress(BaseModel):
    """只允许公开阶段、已返回的模型次数和最近实际发起的白名单工具名。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    phase: Literal["preparing", "model", "tool", "review", "done"] = "preparing"
    model_calls: int = Field(default=0, ge=0)
    tool: ProgressTool | None = None


class TeamProgress(_TurnProgress):
    expert_id: ExpertId


def _uuid4(value: str | None) -> bool:
    try:
        return bool(value) and UUID(value).version == 4
    except ValueError:
        return False


def _error(status: int, message: str) -> HTTPException:
    return HTTPException(status, detail=message, headers=_NO_STORE)


class _PrivateRoute(APIRoute):
    """默认的校验错误会回传输入对象，健康资料接口只返回简短说明。"""

    def get_route_handler(self):
        route = super().get_route_handler()

        async def handle(request: Request) -> Response:
            if len(await request.body()) > 64 * 1024:
                raise _error(413, "本轮资料过长，请精简后重试。")
            try:
                response = await route(request)
            except RequestValidationError:
                raise _error(422, "请检查专家、会话标识和个人资料，问题须为 1 至 8000 字。") from None
            response.headers.update(_NO_STORE)
            return response

        return handle


@dataclass
class _Entry:
    conversation: ExpertConversation
    initial_turn: str | None
    owner: str | None
    touched: float
    busy: bool = False
    processed: set[str] = field(default_factory=set)
    last_turn: str | None = None
    last_fingerprint: bytes | None = None
    active_turn: str | None = None
    progress: _TurnProgress | None = None
    last_model_calls: int = 0
    scope: RequestScope | None = None
    previous_result: ExpertResult | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    deleted: bool = False


class SavedExpert(BaseModel):
    """只保存已完成回合和回执，不保存网络、进度或执行中的请求。"""
    conversation: ExpertConversation
    initial_turn: str | None
    owner: str | None
    processed: set[str]
    last_turn: str | None
    digest: str
    last_model_calls: int
    previous_result: ExpertResult | None = None

    @classmethod
    def encode(cls, entry: _Entry) -> bytes:
        return cls(conversation=entry.conversation, initial_turn=entry.initial_turn, owner=entry.owner,
                   processed=entry.processed, last_turn=entry.last_turn, previous_result=entry.previous_result,
                   digest=(entry.last_fingerprint or b"").hex(),
                   last_model_calls=entry.last_model_calls).model_dump_json().encode()

    def reviewed_conversation(self) -> ExpertConversation:
        """旧回执只在读取时复核，不修改已保存的对话和原文。"""
        state = self.conversation
        index = len(state.history) - 3
        if index not in state.retired_answers and state.review_report_pair(self.previous_result):
            return replace(state, retired_answers=state.retired_answers | {index})
        return state

    def restore(self, scope: RequestScope) -> _Entry:
        return _Entry(self.reviewed_conversation(), self.initial_turn, self.owner, time.monotonic(),
                      processed=self.processed, last_turn=self.last_turn, scope=scope,
                      previous_result=self.previous_result, last_fingerprint=bytes.fromhex(self.digest),
                      last_model_calls=self.last_model_calls)


def _same_workspace(entry: _Entry, scope: RequestScope | None) -> bool:
    # 临时线程与普通工作区双向隔离，包括尚未落盘的请求和已完成的回执。
    return (entry.scope.owner if entry.scope else "") == (scope.owner if scope else "")


class _Threads:
    def __init__(self, runtime: EngineService):
        self.runtime = runtime
        self.archive = getattr(runtime.store, "archive", None)
        self.entries: dict[str, _Entry] = {}
        self.lock = threading.Lock()

    def _expire(self, now: float) -> None:
        for key, entry in list(self.entries.items()):
            if not entry.busy and now - entry.touched >= _IDLE_SECONDS:
                del self.entries[key]

    def _get(self, expert: ExpertId, key: str) -> _Entry:
        entry = self.entries.get(key)
        scope = current_scope.get()
        if not entry and self.archive and scope and scope.owner:
            row = self.archive.get(key, scope.owner)
            if row and row["kind"] == expert.value:
                entry = SavedExpert.model_validate_json(row["data"]).restore(
                    RequestScope(row["owner"], row["conversation"]))
                self.entries[key] = entry
        if (entry is None or entry.conversation.expert != expert
                or not _same_workspace(entry, scope)):
            raise _error(404, "这次咨询已过期或不存在，请新建咨询。")
        return entry

    def delete(self, expert: ExpertId, key: str) -> None:
        with self.lock:
            self._expire(time.monotonic())
            entry = self._get(expert, key)
            if entry.scope:
                self.archive.delete(key)
            # 正在执行的调用允许结束，但不能重建已删除的会话或回传旧结果。
            entry.deleted = True
            entry.cancelled.set()
            del self.entries[key]

    def delete_conversation(self, scope: RequestScope) -> bool:
        # 先阻止新回合提交，再按工作区和对话一次清理所有冷、热分支。
        with self.lock:
            keys = [key for key, entry in self.entries.items() if entry.scope == scope]
            if any(self.entries[key].busy for key in keys):
                raise _error(409, "本轮咨询仍在处理，请停止或等候完成后再删除。")
            if not self.runtime.store.forget_conversation(scope):
                return False
            for key in keys:
                del self.entries[key]
            return True

    def cancel(self, expert: ExpertId, turn: str) -> ExpertTurnResponse | None:
        """按请求标识撤销提交权。若回执先到，返回已经提交的那份答复。"""
        if _uuid4(turn):
            with self.lock:
                scope = current_scope.get()
                matches = {key for key, row in self.entries.items()
                           if row.conversation.expert == expert
                           and _same_workspace(row, scope)
                           and turn in (row.active_turn, row.last_turn)}
                if self.archive and scope and scope.owner:
                    matches.update(self.archive.latest_keys(scope.owner, expert.value, turn))
                if len(matches) == 1:
                    key = matches.pop()
                    row = self._get(expert, key)
                    if row.last_turn == turn:
                        return ExpertTurnResponse.latest(key, row.conversation, row.previous_result)
                    row.cancelled.set()
                    if row.conversation.previous is None:
                        del self.entries[key]
                    else:
                        # 已发网络请求可能稍后才返回。新问题直接使用上一次提交的快照，
                        # 不等待旧 I/O，也不让旧 finally 释放新一轮的占用标记。
                        self.entries[key] = replace(row, conversation=deepcopy(row.conversation),
                                                    busy=False, active_turn=None, progress=None,
                                                    cancelled=threading.Event())
                    return None
        raise _error(404, "未找到本轮请求。")

    def progress(self, expert: str, turn: str) -> _TurnProgress:
        # 查询不会延长会话空闲时间。兼容老式 /turn 标识，但不给可猜的标识开放进度。
        if _uuid4(turn):
            with self.lock:
                self._expire(time.monotonic())
                matches = [item for item in self.entries.values()
                           if item.conversation.expert.value == expert
                           and _same_workspace(item, current_scope.get())
                           and (item.active_turn == turn or turn in item.processed)]
                # 旧客户端可能在不同线程重用相同标识，归属不明确时不返回任何一方。
                if len(matches) == 1:
                    entry = matches[0]
                    if turn == entry.last_turn:
                        return _TurnProgress(phase="done", model_calls=entry.last_model_calls)
                    if turn == entry.active_turn and entry.progress is not None:
                        return entry.progress
        raise _error(404, "未找到本轮进度。")

    def receipt(self, expert: ExpertId, request: TurnReceiptRequest) -> ExpertTurnResponse | None:
        """停止等待后只读找回当前线程最新一条回执，绝不发起模型调用或重放旧版本。"""
        if not _uuid4(request.turn_id):
            raise _error(422, "请使用有效的发送标识。")
        with self.lock:
            self._expire(time.monotonic())
            entry = self._get(expert, request.thread_id)
            if entry.busy:
                raise _error(409, "上一条消息仍在处理，新问题尚未发送。请稍后再试。")
            if request.turn_id == entry.last_turn:
                return ExpertTurnResponse.latest(request.thread_id, entry.conversation, entry.previous_result)
            if request.turn_id in entry.processed:
                raise _error(409, "此会话已有更新的答复，请回到最新对话或新建咨询。")
            return None

    def _reserve(self, expert: ExpertId, request: ExpertTurnRequest, now: float) -> tuple[str, _Entry]:
        self._expire(now)
        if request.thread_id is not None:
            return request.thread_id, self._get(expert, request.thread_id)
        scope = current_scope.get()
        if request.turn_id:
            for key, entry in self.entries.items():
                if (entry.conversation.expert == expert and entry.initial_turn == request.turn_id
                        and _same_workspace(entry, scope)):
                    return key, entry
            if self.archive and scope and scope.owner:
                previous = self.archive.initial_key(scope.owner, expert.value, request.turn_id)
                if previous:
                    return previous, self._get(expert, previous)
        if len(self.entries) >= _MAX_THREADS:
            available = [key for key, entry in self.entries.items() if not entry.busy]
            if not available:
                raise _error(503, "当前咨询较多，请稍后重试。")
            del self.entries[min(available, key=lambda key: self.entries[key].touched)]
        key = secrets.token_urlsafe(32)
        self.entries[key] = _Entry(ExpertConversation(expert), request.turn_id, request.profile.user_id, now)
        if self.archive and scope and scope.owner:
            self.entries[key].scope = RequestScope(scope.owner, scope.conversation or secrets.token_urlsafe(18))
        return key, self.entries[key]

    def send(self, expert: ExpertId, request: ExpertTurnRequest) -> ExpertTurnResponse:
        from core import commissions
        profile, turn = request.profile, request.turn_id
        if request.offer_id and not request.thread_id:
            raise _error(409, "请从原对话查看最新安排。")
        # 丢包后首轮没有 thread_id 可用，重试标识也必须不可预测，避免不同浏览器撞号。
        tracked = _uuid4(turn)
        if request.thread_id is None and turn and not tracked:
            raise _error(422, "首次发送请省略 turn_id 或使用随机 UUID v4。")
        # exclude_unset 保留“未传”和“显式清空”的差异，缓存不重复保存原始请求体。
        payload = json.dumps(profile.model_dump(mode="json", exclude_unset=True), sort_keys=True)
        fingerprint = hashlib.sha256(payload.encode()).digest()
        with self.lock:
            key, entry = self._reserve(expert, request, time.monotonic())
            state = entry.conversation
            if profile.user_id is not None and profile.user_id != entry.owner:
                raise _error(404, "这次咨询已过期或不存在，请新建咨询。")
            if entry.busy:
                raise _error(409, "上一条消息仍在处理，请稍后重试。")
            if turn and turn in entry.processed:
                if turn == entry.last_turn and fingerprint == entry.last_fingerprint:
                    return ExpertTurnResponse.latest(key, state, entry.previous_result)
                # 更早的结果不可回写覆盖当前版本，也不要用同一标识发送不同内容。
                raise _error(409, "这条消息已处理，请勿重复提交或复用发送标识。")
            if request.offer_id and not commissions.match(getattr(state.previous, "service_offer", None),
                                                          request.offer_id, profile.raw_text):
                raise _error(409, "这条提议已更新，请按当前安排继续。")
            chars = sum(len(item["content"]) for item in state.history if item["role"] == "user")
            if (not self.archive and
                    (len(state.history) >= 2 * _MAX_TURNS or chars + len(profile.raw_text) > _MAX_USER_CHARS)):
                # 不无声截断早期禁忌、引用或改口，提示开启新咨询。
                raise _error(409, "本次咨询已达长度上限，请新建咨询并重新说明重要条件。")
            entry.busy = True
            if tracked:
                entry.active_turn, entry.progress = turn, _TurnProgress()

        def observe(phase: str, completed: int, tool: str | None) -> None:
            with self.lock:
                if (self.entries.get(key) is entry and entry.active_turn == turn
                        and entry.progress is not None):
                    entry.progress = _TurnProgress(
                        phase=phase, model_calls=completed, tool=tool or entry.progress.tool)

        # 模型与工具 I/O 不占用全局锁，其他会话可并行，失败不写入历史或消耗版本号。
        try:
            with stop_on_team_alert(entry.cancelled.is_set), observe_turn_progress(observe if tracked else None):
                book = getattr(self.runtime.store, "memory", None)
                turn_memory = (book.begin(entry.scope, expert.value, self.runtime._clock())
                               if book and entry.scope and entry.owner is None else None)
                if turn_memory:
                    turn_memory.allow(profile.raw_text)
                options = {"memory_turn": turn_memory} if turn_memory else {}
                if entry.scope:
                    revision, rows = agenda.begin(self.archive, entry.scope, self.runtime._clock())
                    if rows:
                        options["agenda_rows"] = rows
                with commissions.individual(state, profile.raw_text) as dialog:
                    merged, flexible, result = run_expert_turn(self.runtime, state, profile, **options)
                proposal = dialog.get("offered")
                audit = getattr(result.structured_artifact, "planning_audit", None) or {}
                if (proposal and proposal[0] == result.chat_message.strip() and not result.conflicts
                        and not audit.get("delivery_verified") and not audit.get("uncommitted_constraint_update")
                        and audit.get("reason") not in ("red_flag", "follow_up_paused")
                        and not getattr(result.structured_artifact, "exercise_sessions", None)):
                    if offer := commissions.offer_for(expert, proposal[1], dialog["services"]):
                        result.service_offer = offer
                elif getattr(state.previous, "declined_service", False) or dialog.get("reply") == "decline":
                    result.declined_service = True
            with self.lock:
                if self.entries.get(key) is not entry:
                    if entry.cancelled.is_set() and not entry.deleted:
                        raise _error(409, "已停止这一轮。")
                    raise _error(404, "这次咨询已删除。")
                with (self.archive.writer() if entry.scope else nullcontext()) as db:
                    if entry.scope:
                        artifact = result.structured_artifact
                        audit = getattr(artifact, "assessment_metadata", None) or getattr(artifact, "planning_audit", None) or {}
                        paused, _ = expert_safety(expert.value, audit, bool(state.emergency_proof))
                        try:
                            agenda.publish_single(db, entry.scope, key, revision, artifact, paused)
                        except agenda.AgendaConflict as exc:
                            raise _error(409, str(exc)) from None
                    entry.previous_result = state.previous
                    state.commit(merged, flexible, result)
                    entry.last_turn, entry.last_fingerprint = turn, fingerprint
                    entry.last_model_calls = entry.progress.model_calls if entry.progress is not None else 0
                    if turn:
                        entry.processed.add(turn)
                    entry.touched = time.monotonic()
                    if entry.scope:
                        artifact = result.structured_artifact
                        audit = getattr(artifact, "planning_audit", None) or {}
                        planned = bool(getattr(artifact, "exercise_sessions", None) or getattr(artifact, "activity_log", None) or (
                            audit.get("validation_status") != "needs_revision"
                            and any(d.meals for d in getattr(artifact, "daily_plans", {}).values())))
                        paused, notice = expert_safety(expert.value, getattr(artifact, "assessment_metadata", None) or audit,
                                                       bool(state.emergency_proof))
                        self.archive.put(entry.scope, key, expert.value, state.history[0]["content"],
                                         "completed", SavedExpert.encode(entry), initial=entry.initial_turn,
                                         planned=planned, latest_turn=entry.last_turn, transaction=db,
                                         exercise_paused=paused, safety_notice=notice)
                if entry.scope:
                    # 只有已提交的本轮原话可以用于整理。停止、失败、幂等重发均不落档。
                    if turn_memory:
                        turn_memory.commit()
                return ExpertTurnResponse.latest(key, state, entry.previous_result)
        finally:
            with self.lock:
                entry.busy = False
                entry.active_turn, entry.progress = None, None
                if state.previous is None and self.entries.get(key) is entry:
                    self.entries.pop(key, None)


def mount_expert_threads(app: FastAPI, runtime: EngineService) -> None:
    threads = _Threads(runtime)
    app.state.expert_threads = threads
    router = APIRouter(prefix="/api/experts/{expert_id}", route_class=_PrivateRoute)

    @router.get("/turns/{turn_id}/progress", response_model=_TurnProgress)
    async def turn_progress(expert_id: str, turn_id: str) -> _TurnProgress:
        """只读当前或最近完成的一轮，查询失败不区分专家、标识、过期或删除。"""
        return threads.progress(expert_id, turn_id)

    @router.post("/turns/{turn_id}/cancel", response_model=ExpertTurnResponse | None, include_in_schema=False)
    def cancel_turn(expert_id: ExpertId, turn_id: str) -> ExpertTurnResponse | None:
        saved = threads.cancel(expert_id, turn_id)
        return saved.for_workspace() if saved else None

    @router.post("/turns/receipt", response_model=ExpertTurnResponse | None)
    def turn_receipt(expert_id: ExpertId, request: TurnReceiptRequest) -> ExpertTurnResponse | None:
        saved = threads.receipt(expert_id, request)
        return saved.for_workspace() if saved else None

    @router.post("/turn", response_model=ExpertTurnResponse)
    def expert_turn(expert_id: ExpertId, request: ExpertTurnRequest) -> ExpertTurnResponse:
        """首轮省略 thread_id。每次发送生成随机 UUID v4 作 turn_id，网络重试复用原请求。"""
        try:
            return threads.send(expert_id, request).for_workspace()
        except HTTPException:
            raise
        except ModelConfigError:
            raise _error(503, "专家服务尚未配置，请检查所选模型的本机凭据。") from None
        except (ModelCallTimeout, TimeoutError):
            if runtime.model_manager.uses_responses:
                raise _error(504, "NC 请求超时，未切换模型。请重试。") from None
            raise _error(504, "本轮等待超时，请重试。") from None
        except ClarificationNeeded:
            raise _error(422, "请补充本次咨询所需的资料后重试。") from None
        except (ModelCallError, ValueError) as exc:
            if isinstance(exc, ModelCallError) and runtime.model_manager.uses_responses:
                raise _error(502, "NC 未能完成本轮核对，未切换模型。先前记录已保留，请重试。") from None
            raise _error(502, "本轮未能完成可靠核对，先前记录已保留，请重试。") from None
        except Exception:
            raise _error(502, "专家服务暂时不可用，请稍后重试。") from None

    @router.delete("/threads/{thread_id}", status_code=204)
    def delete_thread(expert_id: ExpertId, thread_id: str) -> Response:
        threads.delete(expert_id, thread_id)
        return Response(status_code=204)

    app.include_router(router)
