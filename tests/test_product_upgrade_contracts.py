"""产品旅程的离线 HTTP 契约检查。

所有请求注入 MockEngineService，不读取凭据、不请求 ECNU‑MAX。
这组检查只能证明 HTTP / 快照 /事件契约，不证明医疗语义或真实模型体验。
"""

from __future__ import annotations

import json
import re

from fastapi.testclient import TestClient

from api.main import create_app
from core.mock_service import MockEngineService


def _profile() -> dict:
    return {
        "raw_text": "最近爬楼膝盖偶尔不舒服，想了解平常吃饭和活动要注意什么。",
        "plan_start_date": "2026-12-21",
        "age": 28,
        "sex": "female",
        "height_cm": 165,
        "weight_kg": 58,
        "daily_budget_rmb": 48,
    }


def _events(body: str) -> list[dict]:
    output: list[dict] = []
    for block in body.replace("\r\n", "\n").strip().split("\n\n"):
        data = "\n".join(line[6:] for line in block.splitlines() if line.startswith("data: "))
        if data:
            output.append(json.loads(data))
    return output


def test_product_single_expert_flows_keep_plain_reply_and_artifact_aligned():
    with TestClient(create_app(MockEngineService(synchronous=True))) as client:
        for expert_id in ("risk_auditor", "nutritionist"):
            response = client.post(f"/api/experts/{expert_id}/run", json=_profile())
            assert response.status_code == 200
            result = response.json()
            assert result["expert_id"] == expert_id
            assert result["chat_message"].strip()
            assert isinstance(result["structured_artifact"], dict)
            assert result["artifact_version"] >= 1


def test_product_team_flow_exposes_dispatch_results_and_terminal_event():
    with TestClient(create_app(MockEngineService(synchronous=True))) as client:
        started = client.post(
            "/api/chat/start", json={"profile": _profile(), "mode": "dynamic", "use_memory": False}
        )
        assert started.status_code == 200
        session_id = started.json()["session_id"]

        snapshot_response = client.get(f"/api/chat/{session_id}/snapshot")
        assert snapshot_response.status_code == 200
        snapshot = snapshot_response.json()
        assert snapshot["status"] == "completed"
        assert snapshot["final_plan"] is not None
        assert snapshot["events"][-1]["type"] == "session_completed"

        stream_response = client.get(f"/api/chat/{session_id}/stream")
        assert stream_response.status_code == 200
        events = _events(stream_response.text)
        assert events[-1]["type"] == "session_completed"
        assert [event["event_id"] for event in events] == list(range(1, len(events) + 1))
        ids = [int(item) for item in re.findall(r"(?m)^id: (\d+)\r?$", stream_response.text)]
        assert ids == [event["event_id"] for event in events]


def test_product_waiting_state_exposes_clarification_without_a_plan():
    service = MockEngineService(behaviour={"risk_auditor": "clarify"}, synchronous=True)
    with TestClient(create_app(service)) as client:
        response = client.post("/api/chat/start", json={"profile": _profile()})
        assert response.status_code == 200
        sid = response.json()["session_id"]
        snapshot = client.get(f"/api/chat/{sid}/snapshot").json()
        assert snapshot["status"] == "waiting_clarification"
        assert snapshot["pending_clarification"]["questions"]
        assert snapshot["final_plan"] is None
        assert snapshot["events"][-1]["type"] == "clarification_required"


def test_product_partial_delivery_records_failed_expert_without_dropping_other_artifacts():
    service = MockEngineService(behaviour={"risk_auditor": "fail"}, synchronous=True)
    with TestClient(create_app(service)) as client:
        response = client.post("/api/chat/start", json={"profile": _profile()})
        assert response.status_code == 200
        sid = response.json()["session_id"]
        snapshot = client.get(f"/api/chat/{sid}/snapshot").json()
        assert snapshot["status"] == "completed"
        assert snapshot["events"][-1]["type"] == "session_completed"
        summary = snapshot["final_plan"]["summary_markdown"]
        assert "健康风险" in summary and "还没完成核对" in summary
        assert "暂时不要" in summary and "risk_auditor" not in summary
        assert "餐单" in summary and "运动" in summary
        assert {a["expert_id"] for a in snapshot["artifacts"]} == {"nutritionist", "fitness_schedule"}
        assert any(item["target_expert"] == "risk_auditor" and not item["result_artifact_id"]
                   for item in snapshot["dispatch_logs"])


def test_product_session_failure_publishes_terminal_error_without_a_plan(monkeypatch):
    service = MockEngineService(synchronous=True)

    def fail(_state):
        raise RuntimeError("offline test engine interruption")

    monkeypatch.setattr(service.engine, "_advance", fail)
    with TestClient(create_app(service)) as client:
        response = client.post("/api/chat/start", json={"profile": _profile()})
        assert response.status_code == 200
        sid = response.json()["session_id"]
        snapshot = client.get(f"/api/chat/{sid}/snapshot").json()
        assert snapshot["status"] == "failed"
        assert snapshot["final_plan"] is None
        final_event = snapshot["events"][-1]
        assert final_event["type"] == "error"
        assert final_event["payload"]["message"]
        assert _events(client.get(f"/api/chat/{sid}/stream").text)[-1] == final_event

def test_product_unknown_session_is_recoverable_404_and_assets_are_versioned():
    with TestClient(create_app(MockEngineService(synchronous=True))) as client:
        assert client.get("/api/chat/not-a-session/snapshot").status_code == 404
        assert client.get("/api/chat/not-a-session/stream").status_code == 404
        page = client.get("/")
        assert page.status_code == 200
        assert "VitaCouncil" in page.text
        paths = re.findall(r'(?:src|href)="(/static/assets/[^" ]+)"', page.text)
        assert any(path.endswith('.js') for path in paths)
        assert any(path.endswith('.css') for path in paths)
        for path in paths:
            asset = client.get(path)
            assert asset.status_code == 200
            assert len(asset.content) > 1000
