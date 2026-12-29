"""本机历史重开、压缩投影与暂停状态。仅使用临时 SQLite、合成资料和离线引擎。"""
from __future__ import annotations

from datetime import datetime, timezone
import socket
from uuid import uuid4

import pytest

from core.local_archive import current_scope, scope_for
from core.schemas import ConditionUpdate, FinalHealthPlan, UserHealthProfile
from core.session import PendingCondition
from tests.test_v2_archive import open_client
from tests.test_workspace_api import api, _follow, _private, _start


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("VITACOUNCIL_DATA_DIR",raising=False)
    connect = socket.socket.connect
    def local(sock,address):
        if not isinstance(address,tuple) or address[0] not in {"127.0.0.1","::1"}:
            pytest.fail("禁止访问外部服务")
        return connect(sock,address)
    monkeypatch.setattr(socket.socket,"connect",local)
    monkeypatch.setattr(socket,"create_connection",lambda *a,**kw:pytest.fail("禁止访问外部服务"))


HISTORY = "/api/local/history/history-test"
CHANGE = "刚补充脚伤，这一段先不动"
REPORT = "体检报告（已核对）\n· 项目 检测甲｜日期 2026-12-05｜结果 3.1｜单位 U/L｜参考区间 1-5"


@pytest.mark.parametrize("personal", [True, False])
def test_compressed_previous_turn_preserves_invalidated_ids_and_immediate_safety_messages(open_client, personal):
    with open_client() as c:
        first = _start(c)
        second = _follow(c,first,"接着确认第二轮")
        last = _follow(c,second,"接着确认第三轮")
        store = c.app.state.service.store
        turn = store.get(first)
        turn.entry_profile["interactive"] = True
        stale = turn.artifacts[0].artifact_id
        turn.invalidated_artifacts.add(stale)
        turn.immediate_alerts = ("合成测试用安全提醒",)
        turn.self_immediate_alert = personal
        store.checkpoint(turn)
    with open_client() as c:
        data = _private(c.get(HISTORY)).json()
        prior, parent, current = data["turns"]
        assert [prior["session_id"],parent["session_id"],current["session_id"]] == [first,second,last]
        assert prior["superseded"] == [stale]
        assert prior["immediate_alerts"] == ["合成测试用安全提醒"] and prior["safety_interrupted"]
        assert prior.get("self_immediate_alert", False) is personal
        assert "self_immediate_alert" not in parent and "self_immediate_alert" not in current
        assert "artifacts" not in prior and "entry_profile" not in prior
        assert not c.app.state.service.calls
        assert first not in c.app.state.service.store.all_sessions()


def test_archived_team_turn_keeps_exercise_pause_without_reopening_a_snapshot(open_client):
    with open_client() as c:
        scope = current_scope.set(scope_for(c.headers["X-Vita-Workspace"], "history-test"))
        try:
            state = c.app.state.service.store.create(
                UserHealthProfile(raw_text="合成扭伤后已核验餐单"), mode="dynamic", use_memory=False)
            state.status = "completed"
            state.final_plan = FinalHealthPlan(
                summary_markdown="已保留核验餐单，运动暂停。", meal_plan=None,
                exercise_and_schedule=None, exercise_stop="扭伤期间暂停负重。")
            c.app.state.service.store.checkpoint(state)
        finally:
            current_scope.reset(scope)
        rows = _private(c.get("/api/local/history")).json()
        assert rows[0]["planned"] is False
        assert rows[0]["exercisePaused"] is True
        assert "snapshot" not in rows[0]
    with open_client() as c:
        rows = _private(c.get("/api/local/history")).json()
        assert rows[0]["exercisePaused"] is True
        assert not c.app.state.service.calls


def test_compressed_confirmed_stop_stays_with_its_own_turn(open_client):
    with open_client() as c:
        first = _start(c)
        store = c.app.state.service.store
        state = store.get(first)
        state.final_plan = FinalHealthPlan(summary_markdown="合成停练说明", exercise_stop="本轮暂停运动。")
        store.checkpoint(state)
        second = _follow(c, first, "请解释其他安排")
        latest = _follow(c, second, "继续说明")
    with open_client() as c:
        data = _private(c.get(HISTORY)).json()
        prior, _, current = data["turns"]
        assert prior["session_id"] == first and prior["final_plan"]["exercise_stop"] == "本轮暂停运动。"
        assert "artifacts" not in prior and not prior.get("immediate_alerts")
        assert current["session_id"] == latest and not data["record"]["exercisePaused"]
        assert first not in c.app.state.service.store.all_sessions() and not c.app.state.service.calls


@pytest.mark.parametrize("personal", [True, False])
def test_immediate_history_index_survives_partial_migration_without_loading_turns(open_client, personal):
    """3.1 的中间版已有 exercise_paused，但缺少正式 exercise_stop 的提醒没有进入索引。"""
    with open_client() as c:
        sid = _start(c)
        store = c.app.state.service.store
        state = store.get(sid)
        state.final_plan = FinalHealthPlan(summary_markdown="合成提醒内容", reply_source="safety")
        state.immediate_alerts = ("只允许出现在详情的内容",)
        state.self_immediate_alert = personal
        store.checkpoint(state)
        listing, = _private(c.get("/api/local/history")).json()
        assert listing["exercisePaused"] is personal and listing["safetyNotice"] is True
        assert listing["planned"] is False
        assert listing["messages"] == [] and "snapshot" not in listing
        assert all(text not in str(listing) for text in (*state.immediate_alerts, state.final_plan.summary_markdown))
        keep = "SELECT key,created,updated,parent,status,title,pinned,data FROM turns"
        with store.archive.connect() as db:
            original = tuple(db.execute(keep).fetchone())
            db.execute("ALTER TABLE turns DROP COLUMN safety_notice")
            db.execute("UPDATE turns SET exercise_paused=0")
    for _ in range(2):
        with open_client() as c:
            store = c.app.state.service.store
            assert _private(c.get("/api/local/history")).json() == [listing]
            assert not store.all_sessions() and not c.app.state.service.calls
            with store.archive.connect() as db:
                assert tuple(db.execute(keep).fetchone()) == original
            detail = _private(c.get(HISTORY)).json()
            assert detail["record"] == listing
            assert detail["turns"][0]["immediate_alerts"] == list(state.immediate_alerts)
            assert not c.app.state.service.calls


@pytest.mark.parametrize("personal", [True, False])
def test_sidebar_follows_current_turn_and_only_carries_confirmed_self_reassessment(open_client, personal):
    with open_client() as c:
        sid = _start(c)
        store = c.app.state.service.store
        state = store.get(sid)
        state.self_immediate_alert = personal
        state.immediate_alerts = ("合成安全提醒",)
        state.final_plan = FinalHealthPlan(summary_markdown="合成提醒内容", reply_source="safety")
        store.checkpoint(state)
        newer = _follow(c, sid, "再解释一下餐费。")
        assert store.get(newer).exercise_reassessment_required is personal
    with open_client() as c:
        latest, = _private(c.get("/api/local/history")).json()
        assert latest["sessionId"] == newer
        assert latest["exercisePaused"] is personal
        assert latest["safetyNotice"] is personal
        assert not c.app.state.service.calls


def test_rejected_intake_survives_index_upgrade_without_rewriting_the_original(open_client, monkeypatch):
    from tests.test_coordinator import Remote

    client = Remote()
    runtime = client.service()
    def unavailable(messages, *, timeout):
        raise TimeoutError()

    monkeypatch.setattr(client, "complete", unavailable)
    with open_client(runtime=runtime) as c:
        sid = _start(c)
        store = runtime.store
        state = store.get(sid)
        assert state.status == "completed" and not state.artifacts
        assert state.dispatch_logs[-1].coordination["adoption"] == "rejected"
        listing, = _private(c.get("/api/local/history")).json()
        assert listing["intakeIncomplete"] and not listing["planned"] and not listing["stoppedByUser"]
        assert not listing["safetyNotice"] and listing["messages"] == []
        assert state.final_plan.summary_markdown not in str(listing)
        keep = "SELECT key,created,updated,parent,status,title,pinned,data FROM turns"
        with store.archive.connect() as db:
            original = tuple(db.execute(keep).fetchone())
            db.execute("ALTER TABLE turns DROP COLUMN intake_incomplete")
    for _ in range(2):
        with open_client() as c:
            assert _private(c.get("/api/local/history")).json() == [listing]
            assert _private(c.get(HISTORY)).json()["record"] == listing
            with c.app.state.service.store.archive.connect() as db:
                assert tuple(db.execute(keep).fetchone()) == original
            assert not c.app.state.service.calls


def test_history_tells_user_stop_from_technical_interruption_and_review(open_client):
    from core.mock_service import MockEngineService

    runtime = MockEngineService(synchronous=True)
    runtime.runner.submit = lambda _: None
    with open_client(runtime=runtime) as c:
        sid = _start(c)
        state = runtime.store.get(sid)
        state.entry_profile.update(interactive=True, movement_review=True)
        runtime.store.checkpoint(state)
        pending, = _private(c.get("/api/local/history")).json()
        assert pending["status"] == "running"
        assert not pending["exercisePaused"] and not pending["safetyNotice"] and not pending["stoppedByUser"]
        _private(c.post(f"/api/chat/{sid}/cancel"))
    with open_client() as c:
        stopped, = _private(c.get("/api/local/history")).json()
        assert stopped["status"] == "failed" and stopped["stoppedByUser"]
        assert not stopped["exercisePaused"] and not stopped["safetyNotice"] and not stopped["planned"]
        assert not c.app.state.service.calls


@pytest.mark.parametrize("pending,review", [(True, True), (True, False), (False, True)])
def test_restart_does_not_reinstate_activity_before_a_pending_change_was_processed(open_client,pending,review):
    with open_client() as c:
        store = c.app.state.service.store
        scope = current_scope.set(scope_for(c.headers["X-Vita-Workspace"],"history-test"))
        try:
            state = store.create(UserHealthProfile(raw_text="合成中断"),mode="dynamic",use_memory=False)
            state.entry_profile.update(interactive=True,movement_review=review)
            if pending:
                state.pending_conditions.append(PendingCondition(
                    ConditionUpdate(new_condition_text=CHANGE),datetime.now(timezone.utc)))
            store.checkpoint(state)
        finally:
            current_scope.reset(scope)
    with open_client() as c:
        detail = _private(c.get(HISTORY)).json()
        current, = detail["turns"]
        assert current["status"] == "failed" and current["activity_paused"]
        interrupted, = _private(c.get("/api/local/history")).json()
        assert not interrupted["stoppedByUser"] and not interrupted["exercisePaused"] and not interrupted["safetyNotice"]
        expected = [CHANGE] if pending else []
        assert current.get("pending_changes", []) == expected
        assert not current.get("available_menu") and not current.get("writing")
        full = _private(c.get("/api/chat/"+state.session_id+"/snapshot")).json()
        assert full["activity_paused"] and full.get("pending_changes", []) == expected
        assert not c.app.state.service.calls
        # 再接两轮，使中断的轮次进入历史压缩路径。
        newer = _follow(c,state.session_id,"继续确认当前情况")
        _follow(c,newer,"请继续")
    with open_client() as c:
        prior, _, _ = _private(c.get(HISTORY)).json()["turns"]
        assert prior["session_id"] == state.session_id and prior["status"] == "failed"
        assert prior["activity_paused"] and prior.get("pending_changes", []) == expected
        assert "artifacts" not in prior
        assert not c.app.state.service.calls


def send(c,expert,question,thread=None):
    body = {"turn_id":str(uuid4()),"profile":{"raw_text":question}}
    if thread:
        body["thread_id"] = thread
    return _private(c.post("/api/experts/"+expert+"/turn",json=body)).json()


@pytest.mark.parametrize("expert", ["fitness_schedule", "risk_auditor", "nutritionist"])
@pytest.mark.parametrize("person", ["我", "我爸爸"])
def test_urgent_solo_history_prioritizes_safety_but_only_flags_my_own_activity(open_client, expert, person):
    with open_client() as c:
        sent = send(c, expert, f"{person}一直胸闷，喘不过气。")
        listing, = _private(c.get("/api/local/history")).json()
        assert listing["threadId"] == sent["thread_id"]
        assert listing["safetyNotice"] is True and not listing["planned"]
        assert listing["exercisePaused"] is (person == "我" and expert == "fitness_schedule")
        assert "singleResult" not in listing and listing["messages"] == []
        with c.app.state.service.store.archive.connect() as db:
            db.execute("ALTER TABLE turns DROP COLUMN safety_notice")
            db.execute("UPDATE turns SET exercise_paused=0")
    with open_client() as c:
        assert _private(c.get("/api/local/history")).json() == [listing]
        assert not c.app.state.service.calls


@pytest.mark.parametrize("expert,question,change",[
    ("fitness_schedule","合成运动安排","我现在持续胸口痛，喘不过气。"),
    ("risk_auditor",REPORT,REPORT.replace("已核对","更正").replace("3.1","2.9")),
    ("risk_auditor",REPORT,"体检报告（撤回）\n· 原项目 检测甲｜原日期 2026-12-05"),
])
def test_replaced_single_answer_stays_retired_after_reopening_and_continuing(open_client,expert,question,change):
    with open_client() as c:
        first = send(c,expert,question)
        key = first["thread_id"]
        updated = send(c,expert,change,key)
    with open_client() as c:
        data = _private(c.get(HISTORY)).json()
        assert data["singleResult"] == updated["result"]
        assert not data["previousSingle"]
        assert data["transcript"][0]["content"] == question
        assert data["transcript"][1]["content"] == first["result"]["chat_message"]
        assert data["transcript"][1]["superseded"]
        assert not data["transcript"][-1].get("superseded")
        assert not c.app.state.service.calls
        send(c,expert,"继续解释当前情况",key)
    with open_client() as c:
        transcript = _private(c.get(HISTORY)).json()["transcript"]
        assert transcript[1]["superseded"] and not transcript[-1].get("superseded")
        assert len(transcript)==6 and not c.app.state.service.calls
