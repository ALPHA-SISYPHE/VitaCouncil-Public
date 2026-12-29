"""Use production registries with in-process HTTP and a scripted model transport."""
import json

from fastapi.testclient import TestClient

from api.main import create_app
from core.model_client import ModelCallManager
from core.service import EngineService, InlineRunner
from tests.test_engine_alignment import AlignmentClient, FIRST, SECOND, START


def test_http_production_registry_and_cursor_replay():
    transport = AlignmentClient(True)
    manager = ModelCallManager(transport, extract_profile=True, max_retries=0)
    svc = EngineService(model_manager=manager, runner=InlineRunner())
    with TestClient(create_app(svc)) as client:
        profile = dict(raw_text=FIRST, plan_start_date=START)
        sid = client.post("/api/chat/start", json={"profile": profile}).json()["session_id"]
        snapshot = client.get(f"/api/chat/{sid}/snapshot").json()
        assert snapshot["status"] == "completed"
        plan = snapshot["final_plan"]
        assert sum(len(d["meals"]) for d in plan["meal_plan"]["daily_plans"].values()) == 21
        assert plan["exercise_and_schedule"]["exercise_sessions"]
        assert len(snapshot["conflicts"]) == 2
        assert all(c["status"] == "RESOLVED" for c in snapshot["conflicts"])
        assert plan["adopted_judgment_ids"]
        events = snapshot["events"]
        url = f"/api/chat/{sid}/stream"
        def read(cursor):
            data = client.get(url, headers={"Last-Event-ID": str(cursor)})
            return [json.loads(line[6:]) for line in data.text.splitlines() if line.startswith("data: ")]
        assert read(0) == events
        assert read(events[3]["event_id"]) == events[4:]
        assert read(events[-1]["event_id"]) == []
        transport.first = False
        next_profile = dict(raw_text=SECOND, plan_start_date=START)
        other = client.post("/api/chat/start", json={"profile": next_profile}).json()["session_id"]
        assert other != sid
        later = client.get(f"/api/chat/{other}/snapshot").json()
        assert later["status"] == "completed"
        assert later["profile"]["daily_budget_rmb"] == 35
        assert not later["final_plan"]["exercise_and_schedule"]["exercise_sessions"]
        assert client.get(f"/api/chat/{sid}/snapshot").json()["final_plan"] == plan
        assert not transport.errors
