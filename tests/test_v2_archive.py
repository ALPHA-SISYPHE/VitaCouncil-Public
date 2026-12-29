"""Ordinary and temporary conversations use the same engine, with separate storage policies."""
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from core.mock_service import MockEngineService
from tests.test_workspace_api import api, _private, _start, _follow


@pytest.fixture
def open_client(tmp_path, api):
    key = str(uuid4())

    def open_session(*, workspace=key, name="history-test", runtime=None):
        service = runtime or MockEngineService(synchronous=True)
        app = api.create_app(service, data_dir=tmp_path)
        return TestClient(app, headers={"X-Vita-Workspace": workspace, "X-Vita-Conversation": name})
    return open_session


def test_team_restart_continues_without_side_effects_and_deletes_history(open_client):
    with open_client() as c:
        sid = _start(c)
        child = _follow(c, sid, "继续查看原来的方案。")
        first = _private(c.get("/api/local/history/history-test")).json()
        assert [t["session_id"] for t in first["turns"]] == [sid, child]
        _private(c.patch("/api/local/history/history-test", json={"title": "计划", "pinned": True}), 204)
    with open_client(workspace=str(uuid4())) as c:
        assert _private(c.get("/api/local/history")).json() == []
        _private(c.get("/api/local/history/history-test"), 404)
        _private(c.get(f"/api/chat/{child}/snapshot"), 404)
        _private(c.delete(f"/api/chat/{child}"), 404)
    with open_client() as c:
        info, = _private(c.get("/api/local/history")).json()
        assert info["title"] == "计划" and info["pinned"]
        data = _private(c.get("/api/local/history/history-test")).json()
        assert data["turns"] == first["turns"]
        assert not c.app.state.service.calls
        last = _follow(c, child, "接着刚才的安排")
    with open_client() as c:
        assert len(_private(c.get("/api/local/history/history-test")).json()["turns"]) == 3
        _private(c.delete(f"/api/chat/{last}"), 204)
    with open_client() as c:
        assert _private(c.get("/api/local/history")).json() == []
        for key in (sid, child, last):
            _private(c.get(f"/api/chat/{key}/snapshot"), 404)


@pytest.mark.parametrize("expert", ["risk_auditor", "nutritionist", "fitness_schedule"])
def test_expert_restart_success_receipts_and_isolation(open_client, expert):
    url = f"/api/experts/{expert}"
    body = {"turn_id": str(uuid4()), "profile": {"raw_text": "仅本地离线样本"}}
    with open_client() as c:
        response = _private(c.post(url + "/turn", json=body)).json()
        thread = response["thread_id"]
    with open_client(workspace=str(uuid4())) as other:
        _private(other.post(url + "/turn", json={**body, "thread_id": thread}), 404)
        _private(other.delete(f"{url}/threads/{thread}"), 404)
    with open_client() as c:
        assert _private(c.post(url + "/turn", json=body)).json() == response
        assert not c.app.state.service.calls
        second = _private(c.post(url + "/turn", json={"turn_id": str(uuid4()), "thread_id": thread,
                            "profile": {"raw_text": "继续之前的咨询"}})).json()
        assert second["result"]["artifact_version"] == 2
    with open_client() as c:
        data = _private(c.get("/api/local/history/history-test")).json()
        assert data["singleResult"] == second["result"]
        assert data["previousSingle"] == response["result"]
        assert [r["content"] for r in data["transcript"][::2]] == ["仅本地离线样本", "继续之前的咨询"]
        _private(c.delete(f"{url}/threads/{thread}"), 204)
    with open_client() as c:
        assert _private(c.get("/api/local/history")).json() == []


def test_temporary_requests_never_persist_and_cross_origin_is_refused(open_client):
    with open_client(workspace="") as c:
        sid = _start(c)
        _private(c.post("/api/experts/risk_auditor/turn", json={"profile": {"raw_text": "临时会话"}}))
        _private(c.get("/api/local/history"), 404)
        with c.app.state.service.store.archive.connect() as db:
            assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == 0
    with open_client() as c:
        _private(c.get(f"/api/chat/{sid}/snapshot"), 404)
        _private(c.get("/api/local/history", headers={"Origin": "https://foreign.invalid"}), 403)


@pytest.mark.parametrize("cancel", [True, False])
def test_inflight_cancel_or_restart_is_terminal_but_can_continue(open_client, cancel):
    runtime = MockEngineService(synchronous=True)
    waiting = []
    runtime.runner.submit = lambda fn: waiting.append(fn)
    with open_client(runtime=runtime) as c:
        sid = _start(c)
        if cancel:
            assert _private(c.post(f"/api/chat/{sid}/cancel")).json()["status"] == "failed"
    with open_client() as c:
        snapshot = _private(c.get(f"/api/chat/{sid}/snapshot")).json()
        assert snapshot["status"] == "failed"
        assert snapshot["events"][-1]["type"] == "error"
        assert not c.app.state.service.calls
        _follow(c, sid, "保留已有资料，再核对一次")
        assert c.app.state.service.calls
