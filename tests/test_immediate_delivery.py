"""插话命中本地即时提醒时，HTTP 回执和快照不应等待在途专家完成。"""

import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from core.artifacts import build_expert_result
from core.engine import EngineLimits
from core.model_client import ModelCallManager
from core.schemas import RiskArtifact, SessionAck, SessionSnapshot
from core.service import EngineService
from tests.test_workspace_api import _private, api


URGENT = "我一直胸闷，喘不过气。"
FAMILY = "我爸爸一直胸闷，喘不过气。"


class _HeldExpert:
    def __init__(self):
        self.entered, self.release = Event(), Event()

    def invoke(self, expert_id, profile, blackboard_context):
        self.entered.set()
        if not self.release.wait(10):
            raise TimeoutError
        return build_expert_result(expert_id, RiskArtifact(), "插话前的候选意见。")


@pytest.fixture
def in_flight(api, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("本测试禁止联网或调用模型")

    expert = _HeldExpert()
    manager = ModelCallManager(extract_profile=False, max_retries=0)
    monkeypatch.setattr(ModelCallManager, "client", property(forbidden))
    with ThreadPoolExecutor(max_workers=1) as runner:
        service = EngineService(expert, runner=runner, model_manager=manager,
                                limits=EngineLimits(max_expert_calls=1))
        # api 夹具禁用本地配置加载。Windows 事件循环创建 socketpair 后再禁止新连接。
        with TestClient(api.create_app(service)) as http, monkeypatch.context() as guard:
            guard.setattr(socket, "create_connection", forbidden)
            guard.setattr(socket.socket, "connect", forbidden)
            try:
                start = _private(http.post("/api/chat/start", json={
                    "profile": {"raw_text": "请先核对目前的安排。"}})).json()
                sid = start["session_id"]
                assert start == {"session_id": sid, "status": "running"}
                assert expert.entered.wait(5)
                yield http, service, sid, expert.release
                assert not manager.records(sid)
            finally:
                expert.release.set()


def _condition(http, sid, text):
    response = _private(http.post(f"/api/chat/{sid}/condition", json={"new_condition_text": text}))
    assert SessionAck.model_validate_json(response.content).model_dump() == response.json()
    return response.json()


def _snapshot(http, sid):
    response = _private(http.get(f"/api/chat/{sid}/snapshot"))
    assert SessionSnapshot.model_validate_json(response.content).model_dump(mode="json") == response.json()
    return response.json()


@pytest.mark.parametrize("text,family", [(URGENT, False), (FAMILY, True)])
def test_immediate_condition_reaches_http_before_expert_returns(in_flight, text, family):
    http, service, sid, release = in_flight
    before = _snapshot(http, sid)
    assert "immediate_alerts" not in before
    ack = _condition(http, sid, text)
    expected = list(service.store.get(sid).immediate_alerts)
    assert expected and all(line.startswith("你提到的家人或他人：") is family for line in expected)
    assert ack == {"session_id": sid, "status": "running", "immediate_alerts": expected}
    assert _condition(http, sid, text) == ack
    # 读取即时提醒不新增事件，也不提前发布候选。
    pending = _snapshot(http, sid)
    assert pending["status"] == "running" and pending["final_plan"] is None
    assert pending["safety_interrupted"] and pending["immediate_alerts"] == expected
    assert pending["events"] == before["events"] and "meal_preparation" not in pending
    copy = service.get_trace(sid, after_event_id=before["events"][-1]["event_id"])
    assert not copy.events and copy.immediate_alerts == expected
    copy.immediate_alerts.clear()
    assert _snapshot(http, sid)["immediate_alerts"] == expected
    release.set()
    assert service.wait(sid, timeout=5).status == "completed"
    final = _snapshot(http, sid)
    plan = final["final_plan"]
    assert final["immediate_alerts"] == plan["risk_redlines"] == expected == list(dict.fromkeys(expected))
    assert not final["artifacts"] and plan["meal_plan"] is None and plan["exercise_and_schedule"] is None
    assert [row["type"] for row in final["events"]][-2:] == ["plan_updated", "session_completed"]
    assert final["events"][-2]["payload"]["risk_redlines"] == expected
    assert all("immediate_alerts" not in row["payload"] for row in final["events"])


def test_repeated_condition_preserves_both_subjects_in_arrival_order(in_flight):
    http, service, sid, release = in_flight
    other = _condition(http, sid, FAMILY)["immediate_alerts"]
    both = _condition(http, sid, URGENT)["immediate_alerts"]
    assert both[:len(other)] == other and len(both) > len(other)
    assert all(not line.startswith("你提到的家人或他人：") for line in both[len(other):])
    assert _condition(http, sid, FAMILY)["immediate_alerts"] == both
    release.set()
    assert service.wait(sid, timeout=5).final_plan.risk_redlines == both


@pytest.mark.parametrize("text", ["每天预算改成30元", "我没有呼吸困难。"])
def test_normal_condition_preserves_previous_response_shape(in_flight, text):
    http, service, sid, release = in_flight
    assert _condition(http, sid, text) == {"session_id": sid, "status": "running"}
    pending = _snapshot(http, sid)
    release.set()
    assert service.wait(sid, timeout=5).status == "completed"
    final = _snapshot(http, sid)
    for snapshot in (pending, final):
        assert "immediate_alerts" not in snapshot and "safety_interrupted" not in snapshot
    assert final["final_plan"]["risk_redlines"] == []
