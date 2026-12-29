"""Offline HTTP contracts for workspace metadata, private responses and deletion."""

import asyncio
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from core.mock_service import MockEngineService
from core.model_client import ModelCallManager, ModelConfigError
from core.schemas import UserHealthProfile


@pytest.fixture
def api(monkeypatch):
    # The module constructs its default application at import time.
    monkeypatch.setitem(sys.modules, "examples.fitness_live_probe",
                        SimpleNamespace(configure_model_for_probe=lambda: None))
    from api import main

    return main


@pytest.fixture
def client(api):
    with TestClient(api.create_app(MockEngineService(synchronous=True))) as instance:
        yield instance


def _private(response, status=200):
    assert response.status_code == status
    assert "no-store" in {directive.strip() for directive in response.headers["cache-control"].split(",")}
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    return response


@pytest.mark.parametrize(("model", "label", "mode"), [
    ("eCnU-MaX", "ECNU-MAX", "live"),
    ("private-tenant-model", "已配置模型", "live"),
    (None, "未配置模型", "unconfigured"),
])
def test_workspace_default_service_only_reports_public_labels(api, monkeypatch, model, label, mode):
    def local_client(_manager):
        if model is None:
            raise ModelConfigError("private configuration details")
        return SimpleNamespace(model=model, base_url="https://private.invalid", api_key="synthetic")

    monkeypatch.setattr(ModelCallManager, "client", property(local_client))
    with TestClient(api.create_app()) as app:
        response = _private(app.get("/api/workspace"))
        assert response.json() == {"model": label, "mode": mode}


def test_workspace_injected_service_does_not_inspect_model_configuration(client, monkeypatch):
    def unexpected(_manager):
        pytest.fail("Custom services must not be probed for model details")

    monkeypatch.setattr(ModelCallManager, "client", property(unexpected))
    assert _private(client.get("/api/workspace")).json() == {"model": "自定义服务", "mode": "custom"}


def test_full_app_keeps_expert_turn_and_progress_private_after_deletion(client):
    base = "/api/experts/risk_auditor"
    turn = str(uuid4())
    progress = f"{base}/turns/{turn}/progress"
    _private(client.get(progress), 404)
    body = {"turn_id": turn, "profile": {"raw_text": "仅用于本次离线进度测试"}}
    thread = _private(client.post(f"{base}/turn", json=body)).json()["thread_id"]
    assert _private(client.get(progress)).json() == {"phase": "done", "model_calls": 0, "tool": None}
    _private(client.delete(f"{base}/threads/{thread}"), 204)
    _private(client.get(progress), 404)


def _start(client):
    request = {"profile": {"raw_text": "离线会诊"}, "mode": "dynamic", "use_memory": False}
    return _private(client.post("/api/chat/start", json=request)).json()["session_id"]


def _follow(client, parent, text):
    ack = _private(client.post(f"/api/chat/{parent}/follow-up", json={"text": text}))
    child = ack.json()["session_id"]
    snapshot = _private(client.get(f"/api/chat/{child}/snapshot")).json()
    assert snapshot["parent_session_id"] == parent
    return child


def _assert_forgotten(client, session):
    base = f"/api/chat/{session}"
    for path in ("snapshot", "stream", "progress"):
        assert _private(client.get(f"{base}/{path}"), 404).json() == {"detail": "会话不存在"}
    _private(client.post(f"{base}/follow-up", json={"text": "继续"}), 404)
    _private(client.delete(base), 404)


def test_delete_latest_turn_forgets_unshared_chain_and_preserves_other_chats(client):
    independent = _start(client)
    root = _start(client)
    middle = _follow(client, root, "第一次追问")
    latest = _follow(client, middle, "第二次追问")
    sibling = _follow(client, root, "另一分支")
    assert _private(client.delete(f"/api/chat/{latest}"), 204).content == b""
    for session in (latest, middle):
        _assert_forgotten(client, session)
    for session in (root, sibling, independent):
        assert _private(client.get(f"/api/chat/{session}/snapshot")).json()["session_id"] == session
    _private(client.delete(f"/api/chat/{sibling}"), 204)
    for session in (sibling, root):
        _assert_forgotten(client, session)
    assert _private(client.get(f"/api/chat/{independent}/snapshot")).json()["session_id"] == independent


def test_running_chat_delete_conflict_is_private_and_preserves_session(client):
    state = client.app.state.service.store.create(
        UserHealthProfile(raw_text="运行中的会诊"), mode="dynamic", use_memory=False,
    )
    base = f"/api/chat/{state.session_id}"
    _private(client.delete(base), 409)
    assert _private(client.get(f"{base}/snapshot")).json()["status"] == "running"
    _private(client.post(f"{base}/follow-up", json={"text": " "}), 422)


def test_completed_chat_stream_disallows_storage_and_replay_after_delete(client):
    session = _start(client)
    base = f"/api/chat/{session}"
    response = _private(client.get(f"{base}/stream"))
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "session_completed" in response.text
    _private(client.delete(base), 204)
    _private(client.get(f"{base}/stream", headers={"Last-Event-ID": "1"}), 404)


def test_deleting_paused_follow_up_ends_open_sse_and_removes_whole_chain(api):
    service = MockEngineService(synchronous=True)
    service._clarification_timeout = None
    app = api.create_app(service)

    async def exercise():
        # ASGITransport buffers the stream. Observe the actual first event before issuing DELETE.
        started = asyncio.Event()

        async def observe(scope, receive, send):
            async def relay(message):
                if scope["path"].endswith("/stream") and b"data:" in message.get("body", b""):
                    started.set()
                await send(message)
            await app(scope, receive, relay)

        transport = httpx.ASGITransport(app=observe)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            first = _private(await http.post("/api/chat/start", json={"profile": {"raw_text": "离线会诊"}}))
            root = first.json()["session_id"]
            second = _private(await http.post(f"/api/chat/{root}/follow-up", json={"text": "第一轮追问"}))
            middle = second.json()["session_id"]
            service.set_behaviour("risk_auditor", "clarify")
            last = _private(await http.post(f"/api/chat/{middle}/follow-up", json={"text": "等待澄清"}))
            session = last.json()["session_id"]
            base = f"/api/chat/{session}"
            paused = _private(await http.get(f"{base}/snapshot")).json()
            assert paused["status"] == "waiting_clarification"
            stream = asyncio.create_task(http.get(f"{base}/stream"))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                _private(await http.delete(base), 204)
                response = await asyncio.wait_for(stream, timeout=5)
            finally:
                if not stream.done():
                    stream.cancel()
                    await asyncio.gather(stream, return_exceptions=True)
            events = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
            assert events == paused["events"]
            _private(response)
            for deleted in (root, middle, session):
                _private(await http.get(f"/api/chat/{deleted}/stream"), 404)
                _private(await http.get(f"/api/chat/{deleted}/snapshot"), 404)
            _private(await http.post(f"{base}/clarify", json={"skip": True}), 404)

    asyncio.run(exercise())


def test_team_progress_reports_active_expert_and_resets_between_experts(api):
    from datetime import date
    from threading import Event
    from core.service import EngineService
    from tests.test_team_continuity import OfflineClient, FIRST, _week

    entered, resume = [Event(), Event()], [Event(), Event()]

    class SlowClient(OfflineClient):
        def complete(self, messages, *, timeout):
            response = super().complete(messages, timeout=timeout)
            if messages[0]["content"].startswith("只读用户原话"):
                return response
            role = self.requests[-1][0]
            if role == "nutrition" and not self.nutrition or role == "fitness":
                step = int(role == "fitness")
                entered[step].set()
                assert resume[step].wait(15)
            return response

    transport = SlowClient()
    transport.nutrition = [_week(), "餐单已核算。"]
    runtime = EngineService(model_manager=ModelCallManager(transport, max_retries=0, extract_profile=True),
                            clock=lambda: date(2026, 12, 30))
    with TestClient(api.create_app(runtime)) as browser:
        sid = _private(browser.post("/api/chat/start", json={"profile":{"raw_text": FIRST}})).json()["session_id"]
        path = f"/api/chat/{sid}/progress"
        try:
            for idx, (expert, calls, tool) in enumerate([
                    ("nutritionist", 1, "calculate_meal_or_plan"), ("fitness_schedule", 0, None)]):
                assert entered[idx].wait(8)
                events = runtime.read_events(sid)
                before = len(transport.requests)
                for _ in range(2):
                    progress = _private(browser.get(path))
                    assert progress.json() == dict(expert_id=expert, phase="model", model_calls=calls, tool=tool)
                    assert FIRST not in progress.text and sid not in progress.text
                assert events == runtime.read_events(sid) and len(transport.requests) == before
                resume[idx].set()
        finally:
            for gate in resume:
                gate.set()
        finished = runtime.wait(sid, timeout=8)
        assert finished.status == "completed" and finished.final_plan.meal_plan is not None
        assert _private(browser.get(path)).json() is None
        assert "expert_activity" not in finished.model_dump_json()
        _private(browser.delete(f"/api/chat/{sid}"), 204)
        _private(browser.get(path), 404)


def test_team_progress_never_exposes_unknown_payload_or_stale_emergency_tool(client):
    from core.schemas import ExpertId

    runtime = client.app.state.service
    running = runtime.store.create(UserHealthProfile(raw_text="私密离线模拟"),mode="dynamic",use_memory=False)
    path = f"/api/chat/{running.session_id}/progress"
    assert _private(client.get(path)).json() is None
    with runtime.store.lock(running.session_id):
        running.expert_activity = (ExpertId.NUTRITIONIST, "tool", 1, "private-fixture")
    assert _private(client.get(path)).json() == dict(expert_id="nutritionist",phase="tool",model_calls=1,tool=None)
    with runtime.store.lock(running.session_id):
        running.immediate_alerts = ("fixture",)
    assert _private(client.get(path)).json() is None
