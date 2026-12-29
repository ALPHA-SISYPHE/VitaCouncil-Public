"""取消、迟到结果、SQLite 恢复与授权。只在 pytest 临时目录操作合成会话。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import socket
import sqlite3
from threading import Event
from uuid import uuid4

import pytest

from api import expert_threads
from core.model_client import ChatCompletion, ModelCallManager
from core.schemas import SessionSnapshot
from core.service import EngineService, InlineRunner
from tests.test_team_continuity import (
    DAYS, EDIT, FIRST, START, OfflineClient, _changed, _edit, _nutrition, _week,
)
from tests.test_v2_archive import open_client
from tests.test_workspace_api import api, _follow, _private, _start


_HISTORY = "/api/local/history"
_RECORD = _HISTORY + "/history-test"
_FOOD = "/api/experts/nutritionist"
_EXPERTS = ("risk_auditor", "nutritionist", "fitness_schedule")


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    # Windows asyncio 的 socketpair 会连接本机。只允许其回环连接。
    connect = socket.socket.connect

    def only_local(sock, address):
        if not isinstance(address, tuple) or address[0] not in ("127.0.0.1", "::1"):
            pytest.fail("离线会话测试不能访问外部服务")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", only_local)
    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_kw: pytest.fail("不应连接外部服务"))


def _turn(text, thread=None, **profile):
    data = {"turn_id": str(uuid4()), "profile": {"raw_text": text, **profile}}
    if thread:
        data["thread_id"] = thread
    return data


def _cancel(base, turn):
    return f"{base}/turns/{turn['turn_id']}/cancel"


def _progress(base, turn):
    return f"{base}/turns/{turn['turn_id']}/progress"


def _receipt(client, base, thread, turn, status=200):
    return _private(client.post(base + "/turns/receipt", json={
        "thread_id": thread, "turn_id": turn["turn_id"]}), status)


def _hold_before_commit(monkeypatch, *turns):
    """实际执行单专家，但把结果挡在提交前。用事件控制顺序，不靠轮询或延时碰运气。"""
    run = expert_threads.run_expert_turn
    gates = {msg["profile"]["raw_text"]: (Event(), Event()) for msg in turns}

    def hold(runtime, state, profile):
        reply = run(runtime, state, profile)
        if current := gates.get(profile.raw_text):
            ready, release = current
            ready.set()
            assert release.wait(15), "没有释放离线回合"
        return reply

    monkeypatch.setattr(expert_threads, "run_expert_turn", hold)
    return list(gates.values())


def _user_text(record):
    return [row["content"] for row in record["transcript"] if row["role"] == "user"]


@pytest.mark.parametrize("old_first", [True, False], ids=["old-finishes-first", "new-finishes-first"])
def test_cancel_allows_immediate_resend_without_old_commit_or_old_finally(open_client, monkeypatch, old_first):
    with open_client() as client, ThreadPoolExecutor(max_workers=2) as pool:
        first = _turn("第一轮已确认。", daily_budget_rmb=42)
        initial = _private(client.post(_FOOD + "/turn", json=first)).json()
        thread = initial["thread_id"]
        old = _turn("这条修改即将取消。", thread, daily_budget_rmb=1)
        new = _turn("保留原预算，继续说。", thread)
        (old_ready, old_go), (new_ready, new_go) = _hold_before_commit(monkeypatch, old, new)
        late = pool.submit(client.post, _FOOD + "/turn", json=old)
        try:
            assert old_ready.wait(8)
            _private(client.get(_progress(_FOOD, old)))
            _private(client.post(_cancel(_FOOD, old), headers={"X-Vita-Workspace": str(uuid4())}), 404)
            _private(client.post(_cancel(_FOOD, old).replace("nutritionist", "risk_auditor")), 404)
            # 迟到的首轮停止请求取回已完成的回执，不能把其后的在途追问也撤销。
            assert _private(client.post(_cancel(_FOOD, first))).json() == initial
            _private(client.get(_progress(_FOOD, old)))
            assert _private(client.post(_cancel(_FOOD, old))).json() is None
            _private(client.get(_progress(_FOOD, old)), 404)
            assert _receipt(client, _FOOD, thread, old).json() is None
            assert _user_text(_private(client.get(_RECORD)).json()) == ["第一轮已确认。"]

            fresh = pool.submit(client.post, _FOOD + "/turn", json=new)
            assert new_ready.wait(8), "重发不应等待上一个慢请求返回"
            if old_first:
                old_go.set()
                _private(late.result(8), 409)
                # 旧 finally 不能把正在执行的新回合误标为空闲。
                _private(client.get(_progress(_FOOD, new)))
                _receipt(client, _FOOD, thread, new, 409)
                _private(client.post(_FOOD + "/turn", json=_turn("不应插队。", thread)), 409)
            new_go.set()
            current = _private(fresh.result(8)).json()
            if not old_first:
                old_go.set()
                _private(late.result(8), 409)
            assert current["thread_id"] == thread
            assert current["result"]["artifact_version"] == 2
            assert current["result"]["revised_from"] == initial["result"]["artifact_id"]
            assert client.app.state.expert_threads.entries[thread].conversation.profile.daily_budget_rmb == 42
            assert _receipt(client, _FOOD, thread, new).json() == current
            assert _receipt(client, _FOOD, thread, old).json() is None
            assert _private(client.post(_cancel(_FOOD, new))).json() == current
            _private(client.post(_cancel(_FOOD, old)), 404)
            assert len(client.app.state.service.calls) == 3
        finally:
            old_go.set()
            new_go.set()
    with open_client() as restored:
        record = _private(restored.get(_RECORD)).json()
        assert _user_text(record) == ["第一轮已确认。", "保留原预算，继续说。"]
        assert record["previousSingle"] == initial["result"]
        assert record["singleResult"] == current["result"]
        assert _receipt(restored, _FOOD, thread, old).json() is None
        assert _receipt(restored, _FOOD, thread, new).json() == current
        assert _private(restored.post(_FOOD + "/turn", json=new)).json() == current
        assert restored.app.state.expert_threads.entries[thread].conversation.profile.daily_budget_rmb == 42
        assert not restored.app.state.service.calls


@pytest.mark.parametrize("expert", _EXPERTS)
def test_first_turn_cancel_then_fresh_question_has_no_orphan_or_late_overwrite(open_client, monkeypatch, expert):
    base = "/api/experts/" + expert
    first = _turn("放弃未确认的首轮。")
    other = _turn("重新提问。")
    (ready, release), = _hold_before_commit(monkeypatch, first)
    with open_client() as client, ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, base + "/turn", json=first)
        try:
            assert ready.wait(8)
            assert _private(client.post(_cancel(base, first))).json() is None
            assert _private(client.get(_HISTORY)).json() == []
            active = _private(client.post(base + "/turn", json=other)).json()
        finally:
            release.set()
        _private(pending.result(8), 409)
        assert _private(client.post(_cancel(base, other))).json() == active
        assert active["result"]["artifact_version"] == 1
        assert len(client.app.state.service.calls) == 2
    with open_client() as restored:
        info, = _private(restored.get(_HISTORY)).json()
        assert info["threadId"] == active["thread_id"]
        assert _user_text(_private(restored.get(_RECORD)).json()) == ["重新提问。"]
        assert _private(restored.post(base + "/turn", json=other)).json() == active
        assert not restored.app.state.service.calls


@pytest.mark.parametrize("expert", _EXPERTS)
def test_expert_delete_during_follow_up_prevents_resurrection_after_restart(open_client, monkeypatch, expert):
    base = "/api/experts/" + expert
    first = _turn("已提交的首轮。")
    with open_client() as client, ThreadPoolExecutor(max_workers=1) as pool:
        saved = _private(client.post(base + "/turn", json=first)).json()
        thread = saved["thread_id"]
        discard = _turn("正在计算，将删除。", thread)
        (ready, release), = _hold_before_commit(monkeypatch, discard)
        pending = pool.submit(client.post, base + "/turn", json=discard)
        try:
            assert ready.wait(8)
            url = base + "/threads/" + thread
            foreign = {"X-Vita-Workspace": str(uuid4())}
            _private(client.delete(url, headers=foreign), 404)
            _private(client.get(_RECORD, headers=foreign), 404)
            _private(client.get(_progress(base, discard), headers=foreign), 404)
            _private(client.delete(url), 204)
            assert _private(client.get(_HISTORY)).json() == []
            _private(client.get(_progress(base, discard)), 404)
            _private(client.post(_cancel(base, discard)), 404)
        finally:
            release.set()
        _private(pending.result(8), 404)
        _private(client.get(_RECORD), 404)
        _receipt(client, base, thread, first, 404)
    with open_client() as restored:
        assert _private(restored.get(_HISTORY)).json() == []
        _receipt(restored, base, thread, first, 404)
        _private(restored.post(base + "/turn", json=discard), 404)
        assert not restored.app.state.service.calls


def _team():
    """用脚本代替模型传输，保留注册表、LangGraph、目录计算、审查和收口。"""
    answers = OfflineClient()
    runtime = EngineService(model_manager=ModelCallManager(answers, max_retries=0, extract_profile=True),
                            runner=InlineRunner(), clock=lambda: START, clarification_timeout=None)
    return runtime, answers


def _snapshot(client, sid):
    return SessionSnapshot.model_validate(_private(client.get(f"/api/chat/{sid}/snapshot")).json())


def _start_week(client, answers):
    raw = FIRST + "保留第一天早餐。"
    constraints = [
        dict(kind="budget", quote="每天餐费42元", hard_budget_rmb=42),
        dict(kind="avoid", quote="不吃牛肉", food_ids=["beef"]),
        dict(kind="lock", quote="保留第一天早餐", date=DAYS[0], meal_slot="breakfast"),
    ]
    answers.nutrition = [_week(quote=raw, constraints=constraints), "离线工具已经核算。"]
    sid = _private(client.post("/api/chat/start", json={"profile": {
        "raw_text": raw, "plan_start_date": DAYS[0], "dietary_preferences": ["不吃牛肉"],
    }})).json()["session_id"]
    trace = _snapshot(client, sid)
    assert trace.status == "completed"
    assert trace.final_plan and trace.final_plan.meal_plan
    assert all(len(day.meals) == 3 for day in trace.final_plan.meal_plan.daily_plans.values())
    assert _nutrition(trace).structured_artifact.planning_audit["delivery_verified"]
    return trace


@pytest.mark.parametrize("case", ["one-meal", "new-budget", "avoid", "locked", "cancelled-quote"])
def test_team_cancel_restart_preserves_approved_basis_and_only_authorized_edits(open_client, case):
    runtime, answers = _team()
    interrupted = "这条追问停止处理。"
    with open_client(runtime=runtime) as client:
        first = _start_week(client, answers)
        first_id = first.session_id
        initial = first.final_plan.meal_plan
        source = _nutrition(first).artifact_id
        assert _private(client.get(_HISTORY)).json()[0]["planned"]
        delayed = []
        runtime.runner.submit = delayed.append
        calls = len(answers.requests), len(answers.extracts)
        stopped_id = _follow(client, first_id, interrupted)
        assert len(delayed) == 1 and _snapshot(client, stopped_id).status == "running"
        if case == "new-budget":
            patch = {"new_condition_text": "每日餐费改成 35 元。", "structured_patch": {"daily_budget_rmb": 35}}
            _private(client.post(f"/api/chat/{stopped_id}/condition", json=patch))
        cancel = f"/api/chat/{stopped_id}/cancel"
        _private(client.post(cancel, headers={"X-Vita-Workspace": str(uuid4())}), 404)
        cancelled = _private(client.post(cancel)).json()
        assert cancelled["status"] == "failed" and cancelled["final_plan"] is None
        assert cancelled["events"][-1]["type"] == "error"
        assert _private(client.post(cancel)).json()["events"] == cancelled["events"]
        # 已入队的任务拿到执行机会时，不能重新运行、扣费或改写终态。
        delayed.pop()()
        assert calls == (len(answers.requests), len(answers.extracts))
        assert _snapshot(client, stopped_id).status == "failed"
        assert _snapshot(client, first_id).final_plan.meal_plan == initial

    runtime, answers = _team()
    with open_client(runtime=runtime) as restored:
        record = _private(restored.get(_RECORD)).json()
        assert [row["session_id"] for row in record["turns"]] == [first_id, stopped_id]
        assert record["turns"][0]["final_plan"]["meal_plan"] == initial.model_dump(mode="json")
        assert record["turns"][-1]["final_plan"] is None
        assert not answers.requests and not answers.extracts
        action = {
            "one-meal": _edit(food="egg", grams=105),
            "new-budget": _edit(food="egg", grams=105),
            "avoid": _edit(food="beef"),
            "locked": _edit(day=DAYS[0], slot="breakfast", food="egg"),
            "cancelled-quote": _edit(quote=interrupted, food="egg"),
        }[case]
        answers.nutrition = [action, "请以核算结果为准。"]
        final_id = _follow(restored, stopped_id, EDIT)
        trace = _snapshot(restored, final_id)
        assert trace.status == "completed" and trace.final_plan.meal_plan
        assert trace.profile.daily_budget_rmb == (35 if case == "new-budget" else 42)
        assert trace.profile.dietary_preferences == ["不吃牛肉"]
        assert trace.profile.plan_start_date == DAYS[0]
        assert trace.parent_session_id == stopped_id
        assert trace.published_basis_session_id == first_id
        reopened = _private(restored.get(_RECORD)).json()
        assert reopened["previousSnapshot"]["session_id"] == first_id
        assert reopened["previousSnapshot"]["final_plan"]["meal_plan"] == initial.model_dump(mode="json")
        assert reopened["turns"][-2]["session_id"] == stopped_id
        assert reopened["turns"][-2]["final_plan"] is None
        context = runtime.store.get(final_id).follow_up
        assert context.meal_basis["session_id"] == first_id
        assert context.meal_basis["artifact_id"] == source
        assert len(context.meal_basis["meals"]) == 21
        assert {fact["kind"] for fact in context.meal_basis["constraint_facts"]} == {"avoid", "lock"}
        assert all(fact["source_session_id"] == first_id for fact in context.meal_basis["constraint_facts"])
        published = trace.final_plan.meal_plan
        nutrition = _nutrition(trace)
        audit = nutrition.structured_artifact.planning_audit
        assert audit["based_on"]["artifact_id"] == source
        assert audit["based_on"]["session_id"] == first_id
        assert all(day.budget_passed for day in published.daily_plans.values())
        assert all(item.evidence_id.startswith(nutrition.artifact_id) for item in nutrition.evidences)
        assert audit["daily_budget_rmb"] == trace.profile.daily_budget_rmb
        if case in ("one-meal", "new-budget"):
            assert _changed(initial, published) == [(DAYS[3], 1)]
            assert audit["turn_outcome"] == "revised" and len(audit["changed_meals"]) == 1
            assert any(node.topic == "餐单复算" and node.node_id in trace.final_plan.adopted_judgment_ids
                       for node in trace.judgments)
        else:
            assert audit["turn_outcome"] == "rejected"
            assert not audit["changed_meals"] and published == initial
        _private(restored.post(f"/api/chat/{final_id}/cancel"))
        assert _snapshot(restored, final_id).final_plan.meal_plan == published
        assert _snapshot(restored, stopped_id).final_plan is None
        assert _snapshot(restored, first_id).final_plan.meal_plan == initial

    runtime, answers = _team()
    with open_client(runtime=runtime) as reopened:
        assert _snapshot(reopened, final_id).final_plan.meal_plan == published
        assert not answers.requests and not answers.extracts
        _private(reopened.delete(f"/api/chat/{final_id}"), 204)
        assert _private(reopened.get(_HISTORY)).json() == []
        for sid in first_id, stopped_id, final_id:
            _private(reopened.get(f"/api/chat/{sid}/snapshot"), 404)


def test_deleted_branch_keeps_unloaded_sibling_and_its_shared_parent(open_client):
    with open_client() as client:
        parent = _start(client)
        left = _follow(client, parent, "第一条分支。")
        right = _follow(client, parent, "第二条分支。")
    with open_client() as reopened:
        # 不先读取历史。兄弟分支此刻只在 SQLite 中。
        _private(reopened.delete(f"/api/chat/{left}"), 204)
        _private(reopened.get(f"/api/chat/{left}/snapshot"), 404)
        assert _snapshot(reopened, right).parent_session_id == parent
        assert _snapshot(reopened, parent).status == "completed"
        assert not reopened.app.state.service.calls
    with open_client() as reopened:
        _private(reopened.delete(f"/api/chat/{right}"), 204)
        assert _private(reopened.get(_HISTORY)).json() == []
        _private(reopened.get(f"/api/chat/{parent}/snapshot"), 404)


@pytest.mark.parametrize("has_planned_column", [False, True], ids=["early-index", "intermediate-index"])
def test_legacy_local_index_migrates_without_replaying_or_rewriting_saved_turns(
        open_client, tmp_path, has_planned_column):
    # 用本测试刚生成的合成记录还原早期 2.0 数据表。不会访问用户的本机目录。
    first = _turn("单人咨询的第一条。")
    with open_client() as client:
        saved = _private(client.post(_FOOD + "/turn", json=first)).json()
        _private(client.patch(_RECORD, json={"title": "迁移前名称", "pinned": True}), 204)
        before = _private(client.get(_RECORD)).json()
    runtime, answers = _team()
    with open_client(name="team-history", runtime=runtime) as client:
        prior = _start_week(client, answers)
        sid = prior.session_id
        index = _private(client.get(_HISTORY)).json()
        plans = {row["id"]: row["planned"] for row in index}
        pauses = {row["id"]: row["exercisePaused"] for row in index}
        assert plans["team-history"]
    original = ("SELECT key,owner,conversation,kind,parent,initial_turn,created,updated,status,title,pinned,data "
                "FROM turns ORDER BY key")
    with closing(sqlite3.connect(tmp_path / "conversations.sqlite3")) as db, db:
        rows = db.execute(original).fetchall()
        assert len(rows) == 2
        # 旧表不含计划标记与最近回执索引。仅在合成档案副本中还原原来的列。
        db.executescript("""
            ALTER TABLE turns RENAME TO modern_turns;
            CREATE TABLE turns(
                key TEXT PRIMARY KEY, owner TEXT NOT NULL, conversation TEXT NOT NULL,
                kind TEXT NOT NULL, parent TEXT, initial_turn TEXT, created INTEGER NOT NULL,
                updated INTEGER NOT NULL, status TEXT NOT NULL, title TEXT NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0, data BLOB NOT NULL
            );
            INSERT INTO turns SELECT key,owner,conversation,kind,parent,initial_turn,created,
                updated,status,title,pinned,data FROM modern_turns;
            DROP TABLE modern_turns;
        """)
        if has_planned_column:
            db.execute("ALTER TABLE turns ADD COLUMN planned INTEGER NOT NULL DEFAULT 0")
    # 两次重启，兼验升级的幂等性和无调用恢复。
    for _ in range(2):
        with open_client() as client:
            records = _private(client.get(_HISTORY)).json()
            assert len(records) == 2 and all(isinstance(item["planned"], bool) for item in records)
            assert {row["id"]: row["planned"] for row in records} == plans
            assert {row["id"]: row["exercisePaused"] for row in records} == pauses
            assert _private(client.post(_cancel(_FOOD, first))).json() == saved
            assert records[0]["title"] == "迁移前名称" and records[0]["pinned"]
            assert _snapshot(client, sid).final_plan == prior.final_plan
            opened = _private(client.get(_RECORD)).json()
            assert opened["transcript"] == before["transcript"]
            assert opened["singleResult"] == saved["result"]
            assert _receipt(client, _FOOD, saved["thread_id"], first).json() == saved
            assert not client.app.state.service.calls
    with closing(sqlite3.connect(tmp_path / "conversations.sqlite3")) as db:
        assert db.execute(original).fetchall() == rows
    with open_client() as client:
        updated = _turn("迁移后继续。", saved["thread_id"])
        next_reply = _private(client.post(_FOOD + "/turn", json=updated)).json()
        assert next_reply["result"]["artifact_version"] == 2
        _private(client.delete(f"{_FOOD}/threads/{saved['thread_id']}"), 204)
        remaining, = _private(client.get(_HISTORY)).json()
        assert remaining["id"] == "team-history" and remaining["sessionId"] == sid


@pytest.mark.parametrize("follow_up", [False, True], ids=["initial", "follow-up"])
def test_cold_cancel_recovers_only_latest_committed_receipt_without_new_calls(open_client, follow_up):
    first = _turn("先前已提交。")
    with open_client() as client:
        saved = _private(client.post(_FOOD + "/turn", json=first)).json()
        latest = first
        if follow_up:
            latest = _turn("又问了一条。", saved["thread_id"])
            saved = _private(client.post(_FOOD + "/turn", json=latest)).json()
    with open_client() as cold:
        # 应用重开后不预读历史、不带 thread_id，只凭本次请求的回执找回已提交的答复。
        _private(cold.post(_cancel(_FOOD, latest), headers={"X-Vita-Workspace": str(uuid4())}), 404)
        if follow_up:
            _private(cold.post(_cancel(_FOOD, first)), 404)
        assert _private(cold.post(_cancel(_FOOD, latest))).json() == saved
        assert _private(cold.post(_cancel(_FOOD, latest))).json() == saved
        assert _receipt(cold, _FOOD, saved["thread_id"], latest).json() == saved
        assert _private(cold.get(_RECORD)).json()["singleResult"] == saved["result"]
        assert not cold.app.state.service.calls
        _private(cold.delete(_FOOD + "/threads/" + saved["thread_id"]), 204)
    with open_client() as deleted:
        _private(deleted.post(_cancel(_FOOD, latest)), 404)
        assert not deleted.app.state.service.calls


def test_ambiguous_cancel_never_selects_just_the_warm_thread(open_client):
    same_id = str(uuid4())
    with open_client() as client:
        replies = []
        for key in ("left", "right"):
            headers = {"X-Vita-Conversation": key}
            one = _private(client.post(_FOOD + "/turn", json=_turn("首轮" + key), headers=headers)).json()
            msg = _turn("追问" + key, one["thread_id"])
            msg["turn_id"] = same_id
            replies.append(_private(client.post(_FOOD + "/turn", json=msg, headers=headers)).json())
        _private(client.post(_cancel(_FOOD, msg)), 404)
    with open_client() as cold:
        _private(cold.post(_cancel(_FOOD, msg)), 404)
        for reply in replies:
            assert _receipt(cold, _FOOD, reply["thread_id"], msg).json() == reply
            # 一个热记录、另一个仍在磁盘时标识同样有歧义。
            _private(cold.post(_cancel(_FOOD, msg)), 404)
        assert not cold.app.state.service.calls


def test_cancel_during_offline_model_wait_discards_late_tool_request(open_client, monkeypatch):
    from agents import live_nutrition

    ready, release = Event(), Event()
    pending_text = "本轮模拟慢传输。"
    submitted, invoked = [], []
    original = live_nutrition.execute_tool

    def observe(name, *args, **kwargs):
        invoked.append(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(live_nutrition, "execute_tool", observe)

    class DelayedAnswer:
        model = "offline-cancellation"

        def complete(self, messages, *, timeout):
            submitted.append(messages[-1]["content"])
            if messages[-1]["content"] == pending_text:
                ready.set()
                assert release.wait(15)
                return ChatCompletion('{"tool":"lookup_food_facts","arguments":{"query":"rice"}}', 12, 6)
            return ChatCompletion("离线答复。", 11, 5)

    manager = ModelCallManager(DelayedAnswer(), extract_profile=False, max_retries=0)
    runtime = EngineService(model_manager=manager, clock=lambda: START)
    with open_client(runtime=runtime) as client, ThreadPoolExecutor(max_workers=1) as pool:
        saved = _private(client.post(_FOOD + "/turn", json=_turn("先问一件事。"))).json()
        thread = saved["thread_id"]
        old = _turn(pending_text, thread)
        task = pool.submit(client.post, _FOOD + "/turn", json=old)
        try:
            assert ready.wait(8)
            assert _private(client.get(_progress(_FOOD, old))).json()["phase"] == "model"
            assert _private(client.post(_cancel(_FOOD, old))).json() is None
            fresh = _private(client.post(_FOOD + "/turn", json=_turn("现在另问一件事。", thread))).json()
        finally:
            release.set()
        _private(task.result(8), 409)
        assert submitted == ["先问一件事。", pending_text, "现在另问一件事。"]
        assert not invoked
        assert fresh["result"]["artifact_version"] == 2
        assert _private(client.get(_RECORD)).json()["singleResult"] == fresh["result"]


def test_long_thread_survives_idle_eviction_restart_and_report_withdrawal(open_client):
    base = "/api/experts/risk_auditor"
    line = "· 项目 合成指标｜日期 2026-12-15｜结果 8.11｜单位 U/L｜参考区间 2-9"
    first = _turn("体检报告（已核对）\n" + line, daily_budget_rmb=42)
    with open_client() as client:
        saved = _private(client.post(base + "/turn", json=first)).json()
        thread = saved["thread_id"]
        revision = _turn("体检报告（更正）\n" + line.replace("8.11", "7.22"), thread)
        _private(client.post(base + "/turn", json=revision))
        # 跨过旧版的 40 轮、32,000 用户字符两道限制。正式会话不应被截成新的专家线程。
        for index in range(41):
            follow = _turn(f"离线记录 {index}。" + "甲乙丙丁" * 200, thread)
            answer = _private(client.post(base + "/turn", json=follow)).json()
            assert answer["thread_id"] == thread and answer["result"]["artifact_version"] == index + 3
        cache = client.app.state.expert_threads.entries
        prior = cache[thread]
        prior.touched -= expert_threads._IDLE_SECONDS + 1
        after_idle = _turn("久置后继续。", thread)
        answer = _private(client.post(base + "/turn", json=after_idle)).json()
        assert cache[thread] is not prior
        assert answer["result"]["artifact_version"] == 44
        assert cache[thread].conversation.profile.daily_budget_rmb == 42
        assert [lab.value for lab in cache[thread].conversation.profile.labs] == [7.22]
    with open_client() as restored:
        record = _private(restored.get(_RECORD)).json()
        assert len(_user_text(record)) == 44 and _user_text(record)[0] == first["profile"]["raw_text"]
        assert record["previousSingle"]["artifact_version"] == 43
        assert _receipt(restored, base, thread, after_idle).json() == answer
        assert not restored.app.state.service.calls
        removal = _turn("体检报告（撤回）\n· 原项目 合成指标｜原日期 2026-12-15", thread)
        _private(restored.post(base + "/turn", json=removal))
    with open_client() as restored:
        result = _private(restored.post(base + "/turn", json=_turn("撤回后继续。", thread))).json()
        assert result["result"]["artifact_version"] == 46
        current = restored.app.state.expert_threads.entries[thread].conversation.profile
        assert not current.labs and all("合成指标" not in row for row in current.constraints)
        assert current.daily_budget_rmb == 42
        assert len(restored.app.state.service.calls) == 1
        _private(restored.delete(base + "/threads/" + thread), 204)
        assert _private(restored.get(_HISTORY)).json() == []


def test_temporary_cancel_and_resend_leave_no_durable_turn_or_receipt(open_client, monkeypatch):
    with open_client(workspace="") as client, ThreadPoolExecutor(max_workers=1) as pool:
        first = _turn("临时首轮。")
        saved = _private(client.post(_FOOD + "/turn", json=first)).json()
        thread = saved["thread_id"]
        discard = _turn("临时追问。", thread)
        (ready, release), = _hold_before_commit(monkeypatch, discard)
        pending = pool.submit(client.post, _FOOD + "/turn", json=discard)
        try:
            assert ready.wait(8)
            assert _private(client.post(_cancel(_FOOD, discard))).json() is None
            replacement = _turn("临时新问题。", thread)
            current = _private(client.post(_FOOD + "/turn", json=replacement)).json()
        finally:
            release.set()
        _private(pending.result(8), 409)
        assert _private(client.post(_cancel(_FOOD, replacement))).json() == current
        assert current["result"]["revised_from"] == saved["result"]["artifact_id"]
        with client.app.state.service.store.archive.connect() as db:
            assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == 0
    with open_client(workspace="") as cold:
        _private(cold.post(_cancel(_FOOD, replacement)), 404)
        _receipt(cold, _FOOD, thread, replacement, 404)
        assert not cold.app.state.service.calls
    with open_client() as normal:
        assert _private(normal.get(_HISTORY)).json() == []
        _private(normal.get(_RECORD), 404)
