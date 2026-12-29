"""C 模块：最小 API 的离线契约测试。

全部注入 A 的 MockEngineService，不读取密钥、不调用真实模型；测试只验证
HTTP 映射、SSE 游标补读和静态页承载与 core.service.EngineService 对齐。
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from api.main import create_app
from core.mock_service import MockEngineService
from core.schemas import UserHealthProfile


def make_client() -> TestClient:
    return TestClient(create_app(MockEngineService(synchronous=True)))


def profile_payload() -> dict:
    return {
        "raw_text": "每天餐费45元，周二晚上有组会，尿酸偏高。",
        "plan_start_date": "2026-12-14",
        "age": 35,
        "sex": "male",
        "height_cm": 175.0,
        "weight_kg": 70.0,
        "daily_budget_rmb": 45.0,
        "sleep_window": "23:00-07:00",
        "fixed_schedule": [
            {
                "day_of_week": "Tue",
                "start_time": "19:00",
                "end_time": "21:30",
                "label": "组会",
                "is_fixed": True,
            }
        ],
        "labs": [
            {
                "name": "uric_acid",
                "value": 510.0,
                "unit": "umol/L",
                "is_abnormal": True,
            }
        ],
    }


def parse_sse_events(text: str) -> list[dict]:
    events = []
    for block in text.replace("\r\n", "\n").strip().split("\n\n"):
        if not block:
            continue
        data = "\n".join(
            line[6:] for line in block.splitlines() if line.startswith("data: ")
        )
        if data:
            events.append(json.loads(data))
    return events


def test_single_expert_endpoint_directly_returns_expert_result():
    client = make_client()
    response = client.post("/api/experts/nutritionist/run", json=profile_payload())
    assert response.status_code == 200
    body = response.json()
    assert body["expert_id"] == "nutritionist"
    assert body["artifact_version"] == 1
    assert "structured_artifact" in body
    assert body["chat_message"]


def test_single_expert_rejects_unknown_id_as_422():
    client = make_client()
    response = client.post("/api/experts/neurologist/run", json=profile_payload())
    assert response.status_code == 422
    assert "detail" in response.json()


def test_start_and_snapshot_use_engine_service_shape():
    client = make_client()
    started = client.post(
        "/api/chat/start",
        json={"profile": profile_payload(), "mode": "dynamic", "use_memory": False},
    )
    assert started.status_code == 200
    ack = started.json()
    assert set(ack) == {"session_id", "status"}
    assert ack["session_id"].startswith("s")

    snapshot = client.get(f"/api/chat/{ack['session_id']}/snapshot")
    assert snapshot.status_code == 200
    body = snapshot.json()
    assert body["status"] == "completed"
    assert body["profile"]["weight_kg"] == 70.0
    assert body["profile"]["sleep_window"] == "23:00-07:00"
    assert body["final_plan"] is not None
    assert body["events"][-1]["type"] == "session_completed"
    assert any(item["artifact_version"] == 2 for item in body["artifacts"])


def test_sse_replays_ordered_events_and_stops_at_terminal_event():
    client = make_client()
    session_id = client.post(
        "/api/chat/start", json={"profile": profile_payload()}
    ).json()["session_id"]

    response = client.get(f"/api/chat/{session_id}/stream")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse_events(response.text)
    assert events
    assert [item["event_id"] for item in events] == list(range(1, len(events) + 1))
    assert events[-1]["type"] == "session_completed"
    raw_ids = [int(value) for value in __import__("re").findall(r"(?m)^id: (\d+)\r?$", response.text)]
    assert raw_ids == list(range(1, len(events) + 1))
    assert "event:" not in response.text


def test_sse_supports_query_cursor_and_header_takes_priority():
    client = make_client()
    session_id = client.post(
        "/api/chat/start", json={"profile": profile_payload()}
    ).json()["session_id"]
    all_events = parse_sse_events(client.get(f"/api/chat/{session_id}/stream").text)
    assert len(all_events) >= 2
    cursor = all_events[-2]["event_id"]

    query_only = client.get(f"/api/chat/{session_id}/stream?after_event_id={cursor}")
    assert [item["event_id"] for item in parse_sse_events(query_only.text)] == [
        all_events[-1]["event_id"]
    ]

    header_wins = client.get(
        f"/api/chat/{session_id}/stream?after_event_id=0",
        headers={"Last-Event-ID": str(cursor)},
    )
    assert [item["event_id"] for item in parse_sse_events(header_wins.text)] == [
        all_events[-1]["event_id"]
    ]


def test_sse_repeated_testclient_streams_and_cursor_replays_are_stable():
    client = make_client()
    session_id = client.post(
        "/api/chat/start", json={"profile": profile_payload(), "use_memory": False}
    ).json()["session_id"]
    first = client.get(f"/api/chat/{session_id}/stream")
    second = client.get(f"/api/chat/{session_id}/stream?after_event_id=0")
    full_events = parse_sse_events(first.text)
    replay_events = parse_sse_events(second.text)
    assert [event["event_id"] for event in full_events] == [event["event_id"] for event in replay_events]
    cursor = full_events[-2]["event_id"]
    query_replay = client.get(f"/api/chat/{session_id}/stream?after_event_id={cursor}")
    header_replay = client.get(
        f"/api/chat/{session_id}/stream?after_event_id=0",
        headers={"Last-Event-ID": str(cursor)},
    )
    expected = [full_events[-1]["event_id"]]
    assert [event["event_id"] for event in parse_sse_events(query_replay.text)] == expected
    assert [event["event_id"] for event in parse_sse_events(header_replay.text)] == expected


def test_terminal_session_write_endpoints_map_to_409():
    client = make_client()
    session_id = client.post(
        "/api/chat/start", json={"profile": profile_payload()}
    ).json()["session_id"]

    clarify = client.post(
        f"/api/chat/{session_id}/clarify", json={"answers": {"问题": "回答"}}
    )
    assert clarify.status_code == 409
    assert "detail" in clarify.json()

    condition = client.post(
        f"/api/chat/{session_id}/condition",
        json={"new_condition_text": "每天餐费改成35元"},
    )
    assert condition.status_code == 409
    assert "detail" in condition.json()


def test_follow_up_creates_a_new_run_and_keeps_previous_snapshot_sealed():
    client = make_client()
    first = client.post(
        "/api/chat/start", json={"profile": profile_payload(), "mode": "dynamic"}
    )
    assert first.status_code == 200
    previous_id = first.json()["session_id"]
    previous_before = client.get(f"/api/chat/{previous_id}/snapshot").json()
    assert previous_before["status"] == "completed"

    response = client.post(
        f"/api/chat/{previous_id}/follow-up", json={"text": "那我周末可以改成户外快走吗？"}
    )
    assert response.status_code == 200
    ack = response.json()
    assert set(ack) == {"session_id", "status"}
    assert ack["session_id"] != previous_id

    previous_after = client.get(f"/api/chat/{previous_id}/snapshot").json()
    assert previous_after == previous_before
    current = client.get(f"/api/chat/{ack['session_id']}/snapshot").json()
    assert current["status"] == "completed"
    assert current["profile"]["raw_text"] == "那我周末可以改成户外快走吗？"
    assert current["session_id"] == ack["session_id"]

    events = parse_sse_events(client.get(f"/api/chat/{ack['session_id']}/stream").text)
    assert events and events[-1]["type"] == "session_completed"
    assert all(event["session_id"] == ack["session_id"] for event in events)


def test_follow_up_rejects_unknown_nonterminal_and_empty_input():
    client = make_client()
    missing = client.post("/api/chat/not-found/follow-up", json={"text": "继续"})
    assert missing.status_code == 404

    runtime = client.app.state.service
    pending = runtime.store.create(
        UserHealthProfile(raw_text="等待中的会话"),
        mode="dynamic",
        use_memory=False,
    )
    not_ready = client.post(
        f"/api/chat/{pending.session_id}/follow-up", json={"text": "继续"}
    )
    assert not_ready.status_code == 409

    completed_id = client.post(
        "/api/chat/start", json={"profile": profile_payload()}
    ).json()["session_id"]
    for text in ("", "   "):
        invalid = client.post(
            f"/api/chat/{completed_id}/follow-up", json={"text": text}
        )
        assert invalid.status_code == 422


def test_request_validation_and_unknown_session_errors():
    client = make_client()
    invalid_clarify = client.post(
        "/api/chat/missing/clarify", json={"answers": {}, "skip": False}
    )
    assert invalid_clarify.status_code == 422

    missing = client.get("/api/chat/not-found/snapshot")
    assert missing.status_code == 404
    assert missing.json()["detail"]

    invalid_cursor = client.get(
        "/api/chat/not-found/stream", headers={"Last-Event-ID": "-1"}
    )
    assert invalid_cursor.status_code == 422

    missing_stream = client.get("/api/chat/not-found/stream")
    assert missing_stream.status_code == 404


def test_static_single_page_is_served_with_assets():
    client = make_client()
    index = client.get("/")
    assert index.status_code == 200
    assert "VitaCouncil" in index.text
    assert 'id="root"' in index.text
    assert "/static/assets/" in index.text
    assert index.headers["cache-control"].startswith("no-store")

    import re

    js_match = re.search(r'src="(/static/assets/[^"]+\.js)"', index.text)
    css_match = re.search(r'href="(/static/assets/[^"]+\.css)"', index.text)
    assert js_match and css_match

    app_js = client.get(js_match.group(1))
    styles = client.get(css_match.group(1))
    assert app_js.status_code == 200
    assert styles.status_code == 200
    assert app_js.headers["cache-control"].startswith("no-store")
    assert styles.headers["cache-control"].startswith("no-store")
    assert "VitaCouncil" in app_js.text
    assert "健康档案" in app_js.text

    missing = client.get("/static/assets/not-found.js")
    assert missing.status_code == 404
