"""VitaCouncil 最小可用 HTTP 层。

直接调用 ``core.service.EngineService``，不复制调度或会话逻辑：
- 单兵抽测：POST /api/experts/{expert_id}/run
- 群聊启动：POST /api/chat/start
- 会诊续轮：POST /api/chat/{session_id}/follow-up
- 轨迹补读：GET  /api/chat/{session_id}/stream
- 当前快照：GET  /api/chat/{session_id}/snapshot
- 澄清回答：POST /api/chat/{session_id}/clarify
- 改条件：  POST /api/chat/{session_id}/condition
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, TypeVar, get_args

from fastapi import Body, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from agents.registry import create_real_registry
from api.expert_threads import ProgressTool, TeamProgress, mount_expert_threads
from api.meal_prep import prepare_meals
from api.report import router as report_router
from core.group_reply import ReplyTarget
from core.model_client import ModelCallError, ModelCallManager, ModelConfigError, redact
from core.product_model import CredentialError, EFFORT_LABELS, NC_MODEL, product_model
from core.schemas import (
    ClarificationAnswer,
    ConditionUpdate,
    ExpertId,
    ExpertResult,
    SessionAck,
    SessionSnapshot,
    StartChatRequest,
    UserHealthProfile,
)
from core.service import (
    FOLLOW_UP_TEXT_LIMIT,
    ClarificationNotPending,
    EngineService,
    FollowUpNotReady,
    SessionNotFound,
    TerminalSessionError,
)
from core.session import InvalidSessionState

ROOT_DIR = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT_DIR / "web"
_T = TypeVar("_T")


class FollowUpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, Field(pattern=r"\S", max_length=FOLLOW_UP_TEXT_LIMIT)]
    reply_to: ReplyTarget | None = None
    offer_id: str | None = Field(None, min_length=1, max_length=64)


def create_real_service() -> EngineService:
    """Pin one provider at startup. The SDK stays lazy and never consults another profile."""
    model = product_model()
    launched = os.environ.get("VITACOUNCIL_LAUNCH_PROVIDER")
    if launched and launched != model.provider:
        raise ModelConfigError("启动期间模型配置已变更，请重新启动。")
    return EngineService(create_real_registry(), clarification_timeout=None, coordinator=True, solo_request_limit=3,
                         model_manager=ModelCallManager(max_retries=0, config_loader=model.config))


def _call_service(function: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """把 core.service 的公开异常映射为协议约定的 HTTP 状态码。"""
    try:
        return function(*args, **kwargs)
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    except (ClarificationNotPending, FollowUpNotReady) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except TerminalSessionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ModelConfigError as exc:
        raise HTTPException(status_code=503, detail=redact(str(exc))) from None
    except ModelCallError as exc:
        raise HTTPException(status_code=502, detail=redact(str(exc))) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except InvalidSessionState:
        raise HTTPException(status_code=500, detail="会话状态不符合协议") from None


def _parse_cursor(last_event_id: str | None, after_event_id: int) -> int:
    if last_event_id is None or not last_event_id.strip():
        return after_event_id
    try:
        cursor = int(last_event_id.strip())
    except ValueError:
        raise HTTPException(
            status_code=422, detail="Last-Event-ID 须为非负整数"
        ) from None
    if cursor < 0:
        raise HTTPException(status_code=422, detail="Last-Event-ID 须为非负整数")
    return cursor


def create_app(service: EngineService | None = None, *, data_dir: Path | None = None) -> FastAPI:
    """创建应用。测试可注入 MockEngineService，生产默认使用真实注册表。"""
    def warm_local() -> None:
        try:
            runtime.model_manager.client.warm_local()
        except ModelConfigError:
            pass  # /api/workspace reports a missing key without blocking access to local history.
        except Exception as exc:
            logging.getLogger(__name__).warning("模型组件将在需要时加载 (%s)", type(exc).__name__)

    @asynccontextmanager
    async def lifespan(_app):
        warm = (asyncio.create_task(asyncio.to_thread(warm_local))
                if service is None and data_dir is not None else None)
        try:
            yield
        finally:
            if warm:
                await warm

    app = FastAPI(
        title="VitaCouncil API",
        version="3.2-local",
        description="VitaCouncil 专家咨询、协作规划与连续追问",
        lifespan=lifespan,
    )
    runtime = service or create_real_service()
    if data_dir is None and service is None and os.environ.get("VITACOUNCIL_DATA_DIR"):
        data_dir = Path(os.environ["VITACOUNCIL_DATA_DIR"])
    if data_dir is not None:
        from api.local_history import mount_history
        from core.local_archive import LocalArchive
        from core.memory import MemorySessionStore
        if runtime.store.all_sessions():
            raise RuntimeError("请在服务启动时启用本机档案")
        store = MemorySessionStore(LocalArchive(data_dir / "conversations.sqlite3"), clock=runtime.store.now)
        runtime.store = runtime.engine.store = store
        mount_history(app, runtime)
    app.state.service = runtime
    mount_expert_threads(app, runtime)
    app.include_router(report_router)

    @app.get("/api/workspace")
    def workspace() -> dict[str, str]:
        """只显示本机配置类型，不探测远端、不回显任意配置或凭据。"""
        storage = {"history": "local"} if data_dir is not None else {}
        if service is not None:
            return {"model": "自定义服务", "mode": "custom", **storage}
        try:
            client = runtime.model_manager.client
            name = client.model
        except ModelConfigError as exc:
            label = f"{exc.label} · 请检查本机密钥" if isinstance(exc, CredentialError) else "未配置模型"
            return {"model": label, "mode": "unconfigured", **storage}
        if getattr(client, "uses_responses", False) is True and name == NC_MODEL:
            effort = client.reasoning_effort
            return {"model": f"NC GPT-6.3 Astra · {EFFORT_LABELS[effort]}推理",
                    "model_id": name, "reasoning_effort": effort, "mode": "live", **storage}
        return {"model": "ECNU-MAX" if name.casefold() == "ecnu-max" else "已配置模型",
                "mode": "live", **storage}

    @app.get("/api/workspace/care")
    def care_directory():
        from tools.care_directory import directory_snapshot
        return directory_snapshot()

    @app.get("/api/workspace/resources")
    async def workspace_resources() -> dict[str, list[dict[str, str]]]:
        """仅投影随应用发布的目录。搜索在浏览器中进行，不鉴定网页内容或查询号源。"""
        from tools.health_reference_catalog import DIRECTORIES, SOURCES
        from tools.health_references import _allowed_url

        return {
            "sources": [
                {"topic": topic, "title": source.title, "organization": source.organization,
                 "url": source.url, "locator": source.locator}
                for topic, source in SOURCES.items() if _allowed_url(source.url)
            ],
            "directories": [
                {key: item[key] for key in ("title", "organization", "region", "url", "steps")}
                for item in DIRECTORIES if _allowed_url(item["url"], directory=True)
            ],
        }

    @app.middleware("http")
    async def disable_development_asset_cache(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if path.startswith("/api/") and "Cache-Control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = (
                "no-store, no-cache, must-revalidate, max-age=0"
            )
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.post("/api/experts/{expert_id}/run", response_model=ExpertResult)
    def run_expert(
        expert_id: ExpertId,
        profile: UserHealthProfile = Body(...),
    ) -> ExpertResult:
        return _call_service(runtime.run_single_expert, expert_id.value, profile)

    def chat_ack(snapshot) -> SessionAck:
        ack = SessionAck(session_id=snapshot.session_id, status=snapshot.status)
        if alerts := getattr(snapshot, "immediate_alerts", None):
            ack.immediate_alerts = list(alerts)
            if (getattr(snapshot, "self_immediate_alert", False) is True and snapshot.mode == "dynamic"
                    and getattr(getattr(runtime, "engine", None), "coordinator", False)):
                ack.self_immediate_alert = True
        return ack

    @app.post("/api/chat/start", response_model=SessionAck)
    def start_chat(request: StartChatRequest) -> SessionAck:
        snapshot = _call_service(
            runtime.start_chat,
            request.profile,
            mode=request.mode,
            use_memory=request.use_memory,
        )
        return chat_ack(snapshot)

    @app.post("/api/chat/{session_id}/follow-up", response_model=SessionAck)
    def follow_up(session_id: str, request: FollowUpRequest) -> SessionAck:
        reference = {"reply_to": request.reply_to} if request.reply_to else {}
        if request.offer_id:
            reference["offer_id"] = request.offer_id
        snapshot = _call_service(runtime.follow_up_chat, session_id, request.text, **reference)
        return chat_ack(snapshot)

    @app.delete("/api/chat/{session_id}", status_code=204)
    def forget_chat(session_id: str) -> Response:
        _call_service(runtime.forget_chat, session_id)
        return Response(status_code=204)

    @app.post("/api/chat/{session_id}/cancel", response_model=SessionSnapshot)
    def cancel_chat(session_id: str) -> SessionSnapshot:
        return _call_service(runtime.cancel, session_id)

    @app.get("/api/chat/{session_id}/progress", response_model=TeamProgress | None)
    def team_progress(session_id: str) -> TeamProgress | None:
        current = _call_service(runtime.get_expert_activity, session_id)
        if not current:
            return None
        expert, phase, completed, tool = current
        return TeamProgress(expert_id=expert, phase=phase, model_calls=completed,
                            tool=tool if tool in get_args(ProgressTool) else None)

    @app.get("/api/chat/{session_id}/snapshot", response_model=SessionSnapshot)
    def snapshot(session_id: str) -> SessionSnapshot:
        trace = _call_service(runtime.get_trace, session_id)
        if rows := prepare_meals(trace):
            return trace.model_copy(update={"meal_preparation": rows})
        return trace

    @app.get("/api/chat/{session_id}/stream")
    async def stream(
        session_id: str,
        request: Request,
        after_event_id: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> EventSourceResponse:
        cursor = _parse_cursor(last_event_id, after_event_id)
        initial_events, initial_done = _call_service(
            runtime.read_events, session_id, cursor
        )

        async def event_generator() -> AsyncIterator[ServerSentEvent]:
            nonlocal cursor
            events, done = initial_events, initial_done
            while True:
                for event in events:
                    yield ServerSentEvent(id=str(event.event_id), data=event.model_dump_json())
                    cursor = event.event_id
                if done:
                    return
                if await request.is_disconnected():
                    return
                await asyncio.sleep(0.2)
                try:
                    events, done = runtime.read_events(session_id, cursor)
                except SessionNotFound:
                    # A deleted, paused thread may still have a live stream.
                    return

        return EventSourceResponse(
            event_generator(),
            ping=15,
            headers={
                "Cache-Control": "no-store, no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/chat/{session_id}/clarify", response_model=SessionAck)
    def clarify(session_id: str, answer: ClarificationAnswer) -> SessionAck:
        result = _call_service(
            runtime.submit_clarification,
            session_id,
            answers=answer.answers,
            skip=answer.skip,
            **({"text": answer.text} if answer.text else {}),
            **({"clarification_id": answer.clarification_id} if answer.clarification_id else {}),
        )
        return chat_ack(result)

    @app.post("/api/chat/{session_id}/condition", response_model=SessionAck)
    def change_condition(session_id: str, update: ConditionUpdate) -> SessionAck:
        reference = {}
        if getattr(update, "reply_to", None) is not None:
            try:
                reference["reply_to"] = ReplyTarget.model_validate(update.reply_to)
            except ValueError:
                raise HTTPException(422, "请从原消息重新选择引用。") from None
        result = _call_service(
            runtime.update_condition,
            session_id,
            update.new_condition_text,
            update.structured_patch,
            **reference,
        )
        ack = chat_ack(result)
        if getattr(result, "activity_paused", False):
            ack.activity_paused = True
        return ack

    return app


app = create_app()


__all__ = ["app", "create_app", "create_real_service"]
