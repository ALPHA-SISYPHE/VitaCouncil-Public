"""本机对话索引。客户端只能改标题与置顶，不能回传计划、证据、角色或授权。"""
from __future__ import annotations

import json
import re
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import AliasPath, BaseModel, ConfigDict, Field, field_validator

from api.expert_threads import ExpertTurnResponse, SavedExpert
from api.memory import mount_memory
from api.meal_prep import prepare_meals
from core import agenda
from core.group_thread import group_thread
from core.local_archive import RequestScope, current_scope, scope_for
from core.memory import requested
from core.schemas import DispatchEvent, SessionEvent
from core.session import InvalidSessionState, SessionNotFound


class Sharing(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)
    enabled: bool


class FixedChanges(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)
    changes: list[dict] = Field(min_length=1, max_length=366)


class Annotation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = Field(default=None, min_length=1, max_length=120)
    pinned: bool | None = None


class _ConditionText(BaseModel):
    new_condition_text: str


class _PendingChange(BaseModel):
    update: _ConditionText


class _EarlierTurn(BaseModel):
    """仅校验回看所需的投影。早期的整套计划和内部上下文按需从原快照读取。"""

    session_id: str
    status: Literal["completed", "failed"]
    raw_text: str = Field(validation_alias=AliasPath("profile_manager", "profile", "raw_text"))
    events: list[SessionEvent]
    dispatch_logs: list[DispatchEvent]
    condition_changes: list[_ConditionText]
    summary: str | None = Field(None, validation_alias=AliasPath("final_plan", "summary_markdown"))
    reply_source: str | None = Field(None, validation_alias=AliasPath("final_plan", "reply_source"))
    exercise_stop: str | None = Field(None, validation_alias=AliasPath("final_plan", "exercise_stop"))
    prior_plan: str | None = Field(None, validation_alias=AliasPath("final_plan", "prior_plan_session_id"))
    deferred_choice: bool = Field(False, validation_alias=AliasPath("final_plan", "deferred_choice"))
    coordinated: bool = Field(False, validation_alias=AliasPath("entry_profile", "coordinator"))
    invalidated_artifacts: set[str] = Field(default_factory=set)
    pending_conditions: list[_PendingChange] = Field(default_factory=list)
    movement_review: bool = Field(False, validation_alias=AliasPath("entry_profile", "movement_review"))
    immediate_alerts: list[str] = Field(default_factory=list)
    self_immediate_alert: bool = False

    @field_validator("events", mode="before")
    @classmethod
    def messages(cls, events):
        return [event for event in events if event["type"] in (
            "expert_message", "quarantine_alert", "error", "condition_invalidated")]

    def for_history(self):
        # 旧轮仍须交付失效标记。压缩只省略工作台详情，不能让旧发言重新成为可执行建议。
        held = {}
        if self.invalidated_artifacts:
            held["superseded"] = sorted(self.invalidated_artifacts)
        if self.immediate_alerts:
            held.update(safety_interrupted=True, immediate_alerts=self.immediate_alerts)
            if self.self_immediate_alert:
                held["self_immediate_alert"] = True
        if self.pending_conditions:
            held["pending_changes"] = [item.update.new_condition_text for item in self.pending_conditions]
        if self.pending_conditions or self.status == "failed" and self.movement_review:
            held["activity_paused"] = True
        answer = {"summary_markdown": self.summary}
        if self.reply_source:
            answer["reply_source"] = self.reply_source
        if self.exercise_stop:
            answer["exercise_stop"] = self.exercise_stop
        if self.prior_plan:
            answer["prior_plan_session_id"] = self.prior_plan
        if self.deferred_choice:
            answer["deferred_choice"] = True
        return {"session_id": self.session_id, "profile": {"raw_text": self.raw_text},
                "status": self.status, "events": self.events, "dispatch_logs": self.dispatch_logs,
                "condition_changes": self.condition_changes,
                "final_plan": answer if self.summary else None, **held}


def _owner():
    scope = current_scope.get()
    if not scope or not scope.owner:
        raise HTTPException(404, "找不到本机工作区")
    return scope.owner


def _index(rows):
    # 按创建顺序选最后一轮，避免晚到的旧版本写回或旧分支抢占当前窗口。
    items = {}
    for row in rows:
        conv = row["conversation"]
        team = row["kind"] == "team"
        items[conv] = {
            "id": conv, "title": row["title"], "pinned": bool(row["pinned"]),
            "createdAt": items.get(conv, {}).get("createdAt", row["created"]),
            "updatedAt": row["updated"], "status": row["status"],
            "mode": "team" if team else "expert", "chatMode": "dynamic",
            "expertId": "risk_auditor" if team else row["kind"],
            "sessionId" if team else "threadId": row["key"],
            "messages": [], "archived": True, "planned": bool(row["planned"]),
            "exercisePaused": bool(row.get("exercise_paused", False)),
            "safetyNotice": bool(row.get("safety_notice", False)),
            "stoppedByUser": bool(row.get("user_stopped", False)),
            "intakeIncomplete": bool(row.get("intake_incomplete", False)),
        }
    return sorted(items.values(), key=lambda x: (x["pinned"], x["updatedAt"]), reverse=True)


def mount_history(app: FastAPI, runtime):
    store = runtime.store
    archive = store.archive
    router = APIRouter(prefix="/api/local/history", include_in_schema=False)
    memory = getattr(store, "memory", None)
    if memory:
        mount_memory(app, memory, runtime._clock)

    @app.middleware("http")
    async def isolate(request: Request, call_next):
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        token = request.headers.get("X-Vita-Workspace", "")
        conv = request.headers.get("X-Vita-Conversation", "")
        if token:
            try:
                owner_id = UUID(token)
                if (owner_id.version != 4 or str(owner_id) != token or
                        not re.fullmatch(r"[a-zA-Z0-9_.-]{0,100}", conv)):
                    raise ValueError
                origin = request.headers.get("origin")
                source = urlsplit(origin) if origin else None
                if (request.headers.get("sec-fetch-site") == "cross-site"
                        or source and (source.netloc != request.url.netloc or source.scheme != request.url.scheme)
                        or request.client and request.client.host not in {"127.0.0.1", "::1", "testclient"}):
                    raise ValueError
            except ValueError:
                return JSONResponse({"detail": "请从本机工作区重新打开。"}, status_code=403,
                                    headers={"Cache-Control": "no-store"})
        reset = current_scope.set(scope_for(token, conv))
        action = request.url.path.rsplit("/", 1)[-1]
        permitted = (memory and token and conv and request.method == "POST"
                     and action in {"start", "follow-up", "turn", "condition", "clarify"}
                     and request.headers.get("X-Vita-Memory") == "1")
        reset_memory = requested.set(action if permitted else "")
        try:
            return await call_next(request)
        finally:
            requested.reset(reset_memory)
            current_scope.reset(reset)

    workbench = APIRouter(prefix="/api/local/agenda", include_in_schema=False)

    def agenda_view(**kwargs):
        _owner()
        try:
            return agenda.agenda_request(archive, current_scope.get(), **kwargs)
        except agenda.AgendaConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @workbench.get("")
    def read_agenda():
        return agenda_view()

    @workbench.put("/sharing")
    def share_agenda(update: Sharing):
        return agenda_view(**update.model_dump())

    @workbench.post("/fixed")
    def fixed_appointments(update: FixedChanges):
        return agenda_view(**update.model_dump())

    @workbench.delete("")
    def clear_agenda(revision: int):
        _owner()
        try:
            return agenda.clear(archive, current_scope.get(), revision)
        except agenda.AgendaConflict as exc:
            raise HTTPException(409, str(exc)) from None

    @router.get("")
    def index(response: Response):
        response.headers["X-Vita-Agenda"] = "supported"
        if memory:
            response.headers["X-Vita-Memory"] = "supported"
        return _index(archive.list(_owner()))

    @router.patch("/{conv}")
    def annotate(conv: str, patch: Annotation):
        if not archive.annotate(_owner(), conv, patch.title, patch.pinned):
            raise HTTPException(404, "对话不存在")
        return Response(status_code=204)

    @router.delete("/{conv}", status_code=204)
    def delete(conv: str):
        scope = RequestScope(_owner(), conv)
        try:
            if not app.state.expert_threads.delete_conversation(scope):
                raise HTTPException(404, "对话不存在")
        except InvalidSessionState as exc:
            raise HTTPException(409, str(exc)) from exc
        return Response(status_code=204)

    @router.get("/{conv}")
    def read(conv: str):
        owner = _owner()
        rows = archive.list(owner, conv)
        if not rows:
            raise HTTPException(404, "对话不存在")
        info = _index(rows)[0]
        latest = rows[-1]
        if latest["kind"] != "team":
            item = archive.get(latest["key"], owner)
            if not item:
                raise HTTPException(404, "对话不存在")
            saved = SavedExpert.model_validate_json(item["data"])
            conversation = saved.reviewed_conversation()
            hidden = conversation.retired_answers
            transcript = [dict(row, superseded=True) if i in hidden and row["role"] == "assistant" else row
                          for i, row in enumerate(conversation.history)]
            def projection(result):
                if result is not None:
                    return ExpertTurnResponse(thread_id=latest["key"], result=result).for_workspace().result
            packet = (ExpertTurnResponse.latest(latest["key"], conversation, saved.previous_result).for_workspace()
                      if conversation.previous else None)
            offer = getattr(packet, "service_offer", None)
            return {"record": info, "singleResult": packet.result if packet else None,
                    **({"service_offer": offer} if offer else {}),
                    "previousSingle": None if len(transcript)-3 in hidden else projection(saved.previous_result),
                    "transcript": transcript}
        # 最新轮与其真实父轮供工作台对照。多个页面从同一轮追问时，上一条可能是兄弟分支。
        rows = [row for row in rows if row["kind"] == "team"]
        parent = latest["parent"]
        adjacent = rows[-2]["key"] if len(rows) > 1 else None
        turns = []
        comparison = {}

        def full_trace(sid):
            trace = runtime.get_trace(sid)
            if prep := prepare_meals(trace):
                return trace.model_copy(update={"meal_preparation": prep})
            return trace

        try:
            current = full_trace(latest["key"])
            basis = getattr(current, "published_basis_session_id", None)
            if basis:
                # 对照只沿本对话的父链向上查找，不能采用同一时刻另一个标签页的分支。
                parents = {row["key"]: row["parent"] for row in rows[:-1]}
                while parent in parents and parent != basis:
                    parent = parents.pop(parent)
                if parent != basis or parent not in parents:
                    parent = None
            earlier = rows[:-2] if parent == adjacent else rows[:-1]
            older = [row["key"] for row in earlier if row["status"] in ("completed", "failed")]
            summaries = {}
            for key, body in archive.earlier_bodies(owner, conv, older):
                prior = _EarlierTurn.model_validate_json(body)
                if prior.session_id != key:
                    raise SessionNotFound(key)
                summaries[key] = prior.for_history()
                if prior.coordinated and (thread := group_thread(json.loads(body))):
                    summaries[key]["group_thread"] = thread
            for row in rows:
                sid = row["key"]
                if sid in summaries:
                    turns.append(summaries[sid])
                    continue
                turns.append(current if sid == latest["key"] else full_trace(sid))
            if parent != adjacent:
                # 显式 null 表示无可用父轮，不能回退到时间上相邻但无关的另一轮。
                related = parent and any(row["key"] == parent for row in rows[:-1])
                comparison["previousSnapshot"] = full_trace(parent) if related else None
        except SessionNotFound:
            raise HTTPException(404, "对话不存在") from None
        return {"record": info | {"status": turns[-1].status, "chatMode": turns[-1].mode},
                "turns": turns, **comparison}

    app.include_router(router)
    app.include_router(workbench)
