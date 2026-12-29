"""只使用 pytest 临时目录、合成会话和离线引擎，覆盖本机存档的作用域及可恢复内容。"""
from concurrent.futures import ThreadPoolExecutor
import socket
from threading import Event
from uuid import uuid4

import pytest

from api import expert_threads
from core.local_archive import LocalArchive, current_scope, encode_turn, scope_for
from core.mock_service import MockEngineService
from core.schemas import UserHealthProfile
from tests.test_v2_archive import open_client
from tests.test_workspace_api import api, _follow, _private, _start


_HISTORY = "/api/local/history"
_RECORD = _HISTORY + "/history-test"
_EXPERT = "/api/experts/risk_auditor"
_REPORT = "体检报告（已核对）\n· 项目 合成值｜日期 待核实｜结果 7.812｜单位 U/L｜参考区间 2-9"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    # api.main 在导入时也会构造默认应用，不能让环境中的目录影响测试。
    monkeypatch.delenv("VITACOUNCIL_DATA_DIR", raising=False)
    connect = socket.socket.connect

    def local_only(sock, address):
        if not isinstance(address, tuple) or address[0] not in ("127.0.0.1", "::1"):
            pytest.fail("离线存档测试不能访问外部服务")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_kw: pytest.fail("不应连接外部服务"))


def _message(text, thread=None):
    body = {"profile": {"raw_text": text}, "turn_id": str(uuid4())}
    if thread:
        body["thread_id"] = thread
    return body


def _expert(client, text="合成会话", **kwargs):
    return _private(client.post(_EXPERT + "/turn", json=_message(text), **kwargs)).json()["thread_id"]


def _database(client):
    return client.app.state.service.store.archive


def _sid(client, text):
    return _private(client.post("/api/chat/start", json={"profile": {"raw_text": text}})).json()["session_id"]


@pytest.mark.parametrize("kind", ["expert", "team"])
@pytest.mark.parametrize("marker", ["已核对", "更正", "撤回"])
def test_old_flattened_report_title_is_private_without_rewriting_saved_body(open_client, kind, marker):
    raw = _REPORT.replace("已核对", marker)
    if marker == "撤回":
        raw = "体检报告（撤回）\n· 原项目 合成值｜原日期 待核实"
    old = " ".join(raw.split())[:42]
    assert "合成值" in old
    with open_client() as client:
        key = _expert(client, raw) if kind == "expert" else _sid(client, raw)
        if kind == "team":
            _follow(client, key, "后续对照。")
        assert _private(client.get(_HISTORY)).json()[0]["title"] == "体检报告解读"
        with _database(client).connect() as db:
            db.execute("UPDATE turns SET title=?,pinned=1", (old,))
            before = [tuple(r) for r in db.execute("SELECT key,created,updated,data FROM turns ORDER BY key")]
        # 兼容运行期间读到的旧索引，不能依赖再次启动才遮蔽。
        assert "合成值" not in _private(client.get(_HISTORY)).text
    for _ in range(2):
        with open_client() as client:
            row, = _private(client.get(_HISTORY)).json()
            detail = _private(client.get(_RECORD)).json()
            assert row["title"] == detail["record"]["title"] == "体检报告解读"
            assert row["pinned"] and detail["record"]["pinned"]
            if kind == "expert":
                assert detail["transcript"][0]["content"] == raw
            else:
                assert detail["turns"][0]["profile"]["raw_text"] == raw
            with _database(client).connect() as db:
                assert [tuple(r) for r in db.execute("SELECT key,created,updated,data FROM turns ORDER BY key")] == before
                assert {r[0] for r in db.execute("SELECT title FROM turns")} == {"体检报告解读"}
            assert not client.app.state.service.calls
    with open_client() as client:
        _private(client.patch(_RECORD, json={"title": "体检资料下次复查"}), 204)
    with open_client() as client:
        assert _private(client.get(_RECORD)).json()["record"]["title"] == "体检资料下次复查"


@pytest.mark.parametrize('reading', ['468 μmol/L', '4.68 mmol／L', '5.1 mg/dL', '7 µmol/l', '150 毫克每分升'])
def test_free_text_concentration_hidden_in_index_without_rewriting_legacy_records(open_client, reading):
    raw = '昨天体检为' + reading + '，报告说的是什么？'
    with open_client() as client:
        _expert(client, raw)
        assert _private(client.get(_HISTORY)).json()[0]["title"] == '体检报告解读'
        with _database(client).connect() as db:
            db.execute("UPDATE turns SET title=?", (raw,))
            original = db.execute("SELECT title, data FROM turns").fetchone()
        assert reading not in _private(client.get(_HISTORY)).text
        detail = _private(client.get(_RECORD)).json()
        assert detail["record"]["title"] == '体检报告解读'
        assert detail["transcript"][0]["content"] == raw
        with _database(client).connect() as db:
            assert tuple(original) == tuple(db.execute("SELECT title, data FROM turns").fetchone())


def test_plain_numbers_and_manual_titles_are_preserved_but_report_rows_are_not_titles(open_client):
    with open_client() as client:
        _expert(client, "每天 42 元，做 7 天安排")
        assert _private(client.get(_HISTORY)).json()[0]["title"] == "每天 42 元，做 7 天安排"
        _private(client.patch(_RECORD, json={"title": "记录 7 · 体检报告（更正）说明"}), 204)
        assert _private(client.get(_RECORD)).json()["record"]["title"] == "记录 7 · 体检报告（更正）说明"
        _private(client.patch(_RECORD, json={"title": "我的问题 " + " ".join(_REPORT.split())[:42]}), 204)
        assert _private(client.get(_RECORD)).json()["record"]["title"] == "体检报告解读"


@pytest.mark.parametrize("warm", [False, True])
def test_whole_conversation_delete_removes_every_branch_and_preserves_other_contexts(open_client, warm):
    other_owner = str(uuid4())
    other = {"X-Vita-Workspace": other_owner}
    with open_client() as client:
        root = _start(client)
        left = _follow(client, root, "另一页的追问")
        right = _follow(client, root, "先前页面的追问")
        leaf = _follow(client, left, "返回另一页再问")
        saved_keys = {root, left, right, leaf}
        separate = _private(client.post("/api/chat/start", headers={"X-Vita-Conversation": "keep"},
                                        json={"profile": {"raw_text": "同工作区另一会话"}})).json()["session_id"]
        same_name = _private(client.post("/api/chat/start", headers=other,
                                         json={"profile": {"raw_text": "不同工作区同名会话"}})).json()["session_id"]
    with open_client() as client:
        if warm:
            assert len(_private(client.get(_RECORD)).json()["turns"]) == 4
            _private(client.get(f"/api/chat/{left}/snapshot"))
        _private(client.delete(_RECORD, headers={"X-Vita-Workspace": str(uuid4())}), 404)
        assert len(_database(client).list(scope_for(client.headers["X-Vita-Workspace"], "").owner,
                                           "history-test")) == 4
        assert _private(client.delete(_RECORD, headers={"X-Vita-Conversation": ""}), 204).content == b""
        _private(client.delete(_RECORD), 404)
        _private(client.get(_RECORD), 404)
        assert [r["id"] for r in _private(client.get(_HISTORY)).json()] == ["keep"]
        store = client.app.state.service.store
        assert not saved_keys.intersection(store.all_sessions())
        for sid in saved_keys:
            _private(client.get(f"/api/chat/{sid}/snapshot"), 404)
        assert _private(client.get(_RECORD, headers=other)).json()["record"]["sessionId"] == same_name
        assert _private(client.get(f"/api/chat/{separate}/snapshot")).json()["session_id"] == separate
        assert not client.app.state.service.calls
    with open_client() as client:
        with _database(client).connect() as db:
            assert {r[0] for r in db.execute("SELECT key FROM turns")} == {same_name, separate}
        _private(client.get(_RECORD), 404)


def test_whole_delete_clears_multiple_expert_threads_and_their_receipts(open_client):
    first = _message("一个窗口")
    second = _message("另一个窗口")
    with open_client() as client:
        replies = [_private(client.post(_EXPERT + "/turn", json=item)).json() for item in (first, second)]
        assert replies[0]["thread_id"] != replies[1]["thread_id"]
    with open_client() as client:
        # 只将一个线程恢复到内存，另一个仍只在归档。
        assert _private(client.post(_EXPERT + "/turn", json=first)).json() == replies[0]
        _private(client.delete(_RECORD), 204)
        assert not client.app.state.expert_threads.entries
        for saved, msg in zip(replies, (first, second)):
            _private(client.post(_EXPERT + "/turns/receipt", json={
                "thread_id": saved["thread_id"], "turn_id": msg["turn_id"]}), 404)
            _private(client.get(_EXPERT + "/turns/" + msg["turn_id"] + "/progress"), 404)
        assert not client.app.state.service.calls
    with open_client() as client:
        assert _private(client.get(_HISTORY)).json() == []


def test_busy_team_prevents_partial_deletion_until_stopped(open_client):
    with open_client() as client:
        parent = _start(client)
        service = client.app.state.service
        queued = []
        service.runner.submit = queued.append
        child = _follow(client, parent, "在途问题")
        _private(client.delete(_RECORD), 409)
        assert [r["session_id"] for r in _private(client.get(_RECORD)).json()["turns"]] == [parent, child]
        _private(client.post(f"/api/chat/{child}/cancel"))
        _private(client.delete(_RECORD), 204)
        assert _private(client.get(_HISTORY)).json() == []
        assert not service.store.all_sessions()


def test_busy_expert_delete_conflicts_without_losing_the_last_receipt(open_client, monkeypatch):
    started, release = Event(), Event()
    run = expert_threads.run_expert_turn
    with open_client() as client, ThreadPoolExecutor(max_workers=1) as pool:
        thread = _expert(client)

        def wait(*args):
            started.set()
            assert release.wait(12)
            return run(*args)

        monkeypatch.setattr(expert_threads, "run_expert_turn", wait)
        message = _message("等待的追问", thread)
        pending = pool.submit(client.post, _EXPERT + "/turn", json=message)
        try:
            assert started.wait(8)
            _private(client.delete(_RECORD), 409)
            assert len(_private(client.get(_RECORD)).json()["transcript"]) == 2
            _private(client.post(_EXPERT + "/turns/" + message["turn_id"] + "/cancel"))
            _private(client.delete(_RECORD), 204)
        finally:
            release.set()
        _private(pending.result(10), 409)
        assert _private(client.get(_HISTORY)).json() == []


@pytest.mark.parametrize("temporary_first", [True, False])
def test_hot_team_isolation_is_symmetric_and_transient_turns_do_not_persist(open_client, temporary_first):
    transient = {"X-Vita-Workspace": "", "X-Vita-Conversation": ""}
    with open_client() as client:
        saved = client.post("/api/chat/start", json={"profile": {"raw_text": "离线合成样本"}},
                            headers=transient if temporary_first else {})
        sid = _private(saved).json()["session_id"]
        same = transient if temporary_first else {}
        different = {} if temporary_first else transient
        base = "/api/chat/" + sid
        _private(client.get(base + "/snapshot", headers=different), 404)
        _private(client.get(base + "/progress", headers=different), 404)
        _private(client.delete(base, headers=different), 404)
        _private(client.post(base + "/follow-up", headers=different, json={"text": "合成追问"}), 404)
        assert _private(client.get(base + "/snapshot", headers=same)).json()["session_id"] == sid
        _private(client.delete(_RECORD, headers=transient), 404)
        assert len(_private(client.get(_HISTORY)).json()) == int(not temporary_first)
    with open_client() as reopened:
        assert len(_private(reopened.get(_HISTORY)).json()) == int(not temporary_first)


@pytest.mark.parametrize("temporary_first", [True, False])
def test_temporary_and_ordinary_expert_receipts_are_separate_even_with_same_request_id(open_client, temporary_first):
    transient = {"X-Vita-Workspace": "", "X-Vita-Conversation": ""}
    with open_client() as client:
        same = transient if temporary_first else {}
        different = {} if temporary_first else transient
        msg = _message("相同文本与合成请求标识")
        first = _private(client.post(_EXPERT + "/turn", headers=same, json=msg)).json()
        key = first["thread_id"]
        receipt = {"thread_id": key, "turn_id": msg["turn_id"]}
        url = _EXPERT + "/turns/" + msg["turn_id"]
        _private(client.get(url + "/progress", headers=different), 404)
        _private(client.post(url + "/cancel", headers=different), 404)
        _private(client.post(_EXPERT + "/turns/receipt", headers=different, json=receipt), 404)
        _private(client.delete(_EXPERT + "/threads/" + key, headers=different), 404)
        assert _private(client.post(_EXPERT + "/turns/receipt", headers=same, json=receipt)).json() == first
        second = _private(client.post(_EXPERT + "/turn", headers=different, json=msg)).json()
        assert second["thread_id"] != key
        assert _private(client.post(_EXPERT + "/turn", headers=same, json=msg)).json() == first
        assert _private(client.get(url + "/progress", headers=same)).json()["phase"] == "done"
        assert _private(client.get(url + "/progress", headers=different)).json()["phase"] == "done"
        assert _private(client.post(url + "/cancel", headers=same)).json() == first
        assert _private(client.post(url + "/cancel", headers=different)).json() == second
        ordinary = second if temporary_first else first
        row, = _private(client.get(_HISTORY)).json()
        assert row["threadId"] == ordinary["thread_id"]
    with open_client() as client:
        assert _private(client.post(_EXPERT + "/turn", json=msg)).json() == ordinary
        assert not client.app.state.service.calls


def test_unchanged_checkpoints_skip_writes_but_changed_data_and_failed_writes_are_not_lost(tmp_path, monkeypatch):
    from core.local_archive import LocalSessionStore

    archive = LocalArchive(tmp_path / "fixture.sqlite3")
    store = LocalSessionStore(archive)
    scope = scope_for(str(uuid4()), "repeat")
    reset = current_scope.set(scope)
    try:
        state = store.create(UserHealthProfile(raw_text="合成归档" * 500), mode="dynamic", use_memory=False)
        attempts = []
        put = archive.put

        def observed(*args, **kwargs):
            attempts.append(args[2])
            if len(attempts) == 2:
                raise OSError("模拟存储不可用")
            return put(*args, **kwargs)

        monkeypatch.setattr(archive, "put", observed)
        store.checkpoint(state)
        for _ in range(40):
            store.checkpoint(state)
        assert len(attempts) == 1
        archive.annotate(scope.owner, scope.conversation, "我的备注", True)
        state.profile_manager.assumptions.append("没有增加事件也可能有重要上下文变更。")
        with pytest.raises(OSError):
            store.checkpoint(state)
        store.checkpoint(state)
        store.checkpoint(state)
        assert len(attempts) == 3
        saved = archive.get(state.session_id, scope.owner)
        assert saved["data"] == encode_turn(state)
        assert saved["title"] == "我的备注" and saved["pinned"]
        store.fail(state, "合成停止")
        assert len(attempts) == 4
        assert store.forget_conversation(scope)
        store.checkpoint(state)
        assert archive.list(scope.owner) == []
    finally:
        current_scope.reset(reset)


def test_long_timeline_projects_older_turns_and_keeps_latest_context_without_replay(open_client):
    runtime = MockEngineService(synchronous=True)
    snapshots = []
    with open_client(runtime=runtime) as client:
        for i in range(12):
            text = f"离线第{i+1}轮" + "甲乙丙丁" * 350
            if not i:
                current = _private(client.post("/api/chat/start", json={"profile": {
                    "raw_text": text, "daily_budget_rmb": 42, "dietary_preferences": ["合成偏好"],
                }})).json()["session_id"]
            else:
                current = _follow(client, current, text)
            snapshots.append(_private(client.get(f"/api/chat/{current}/snapshot")).json())
    with open_client() as client:
        runtime = client.app.state.service
        assert not runtime.store.all_sessions()
        row, = _private(client.get(_HISTORY)).json()
        assert row["sessionId"] == current and not runtime.store.all_sessions()
        turns = _private(client.get(_RECORD)).json()["turns"]
        assert len(turns) == len(snapshots)
        assert turns[-2:] == snapshots[-2:]
        assert set(runtime.store.all_sessions()) == {item["session_id"] for item in snapshots[-2:]}
        for item, source in zip(turns[:-2], snapshots[:-2]):
            assert item == {
                "session_id": source["session_id"], "status": source["status"],
                "profile": {"raw_text": source["profile"]["raw_text"]},
                "dispatch_logs": source["dispatch_logs"],
                "events": [e for e in source["events"] if e["type"] in ("expert_message", "quarantine_alert", "error")],
                "condition_changes": [{"new_condition_text": c["new_condition_text"]}
                                      for c in source["condition_changes"]],
                "final_plan": {"summary_markdown": source["final_plan"]["summary_markdown"]},
            }
        assert _private(client.get(_RECORD)).json()["turns"] == turns
        assert not runtime.calls
        # 完整旧证据和产物仍可单独读取。新追问继续继承已经确认的事实。
        assert _private(client.get(f"/api/chat/{snapshots[0]['session_id']}/snapshot")).json() == snapshots[0]
        child = _follow(client, current, "沿用先前约定")
        profile = _private(client.get(f"/api/chat/{child}/snapshot")).json()["profile"]
        assert profile["daily_budget_rmb"] == 42 and profile["dietary_preferences"] == ["合成偏好"]


def test_old_failed_and_condition_turns_keep_their_messages_after_reopen(open_client):
    runtime = MockEngineService(synchronous=True)
    delayed = []
    runtime.runner.submit = delayed.append
    with open_client(runtime=runtime) as client:
        first = _start(client)
        _private(client.post(f"/api/chat/{first}/condition", json={"new_condition_text": "合成补充信息"}))
        delayed.pop()()
        before = _private(client.get(f"/api/chat/{first}/snapshot")).json()
        assert before["condition_changes"]
        halted = _follow(client, first, "这一轮用户取消")
        cancelled = _private(client.post(f"/api/chat/{halted}/cancel")).json()
        runtime.runner.submit = lambda fn: fn()
        third = _follow(client, halted, "继续")
        _follow(client, third, "再问")
    with open_client() as client:
        turns = _private(client.get(_RECORD)).json()["turns"]
        assert turns[0]["condition_changes"] == [{"new_condition_text": "合成补充信息"}]
        assert turns[1]["status"] == "failed" and turns[1]["final_plan"] is None
        assert turns[1]["events"][-1] == cancelled["events"][-1]
        assert not client.app.state.service.calls


def test_history_delete_does_not_wait_on_a_locked_parent_or_delete_part_of_the_tree(open_client):
    ready, release = Event(), Event()
    with open_client() as client, ThreadPoolExecutor(max_workers=1) as pool:
        parent = _start(client)
        leaf = _follow(client, parent, "已保存的分支")
        store = client.app.state.service.store

        def hold_parent():
            with store.lock(parent):
                ready.set()
                assert release.wait(8)

        work = pool.submit(hold_parent)
        try:
            assert ready.wait(5)
            _private(client.delete(_RECORD), 409)
        finally:
            release.set()
        work.result(8)
        assert [row["session_id"] for row in _private(client.get(_RECORD)).json()["turns"]] == [parent, leaf]
        _private(client.delete(_RECORD), 204)
        assert not store.all_sessions()


def test_deleting_a_waiting_group_retires_its_timer_and_late_checkpoint(open_client):
    runtime = MockEngineService(synchronous=True, behaviour={"risk_auditor": "clarify"})
    with open_client(runtime=runtime) as client:
        sid = _start(client)
        waiting = runtime.store.get(sid)
        assert waiting.status == "waiting_clarification" and waiting.clarification_timer
        _private(client.delete(_RECORD), 204)
        assert waiting.clarification_timer is None and waiting.finished.is_set()
        runtime._expire(sid)
        runtime.store.checkpoint(waiting)
        assert _private(client.get(_HISTORY)).json() == []
    with open_client() as reopened:
        _private(reopened.get(_RECORD), 404)
        assert not reopened.app.state.service.calls


def test_history_rejects_a_comparison_from_outside_the_actual_parent_chain(open_client, monkeypatch):
    with open_client() as client:
        root = _start(client)
        sibling = _follow(client, root, "另一页")
        current = _follow(client, root, "本页")
        service = client.app.state.service
        get = service.get_trace

        def broken(key):
            trace = get(key)
            if key == current:
                return trace.model_copy(update={"published_basis_session_id": sibling})
            return trace

        monkeypatch.setattr(service, "get_trace", broken)
        detail = _private(client.get(_RECORD)).json()
        assert detail["previousSnapshot"] is None
        assert detail["turns"][-1]["parent_session_id"] == root


def test_history_uses_actual_parent_for_comparison_not_the_other_tab(open_client):
    with open_client() as client:
        root = _start(client)
        original = _private(client.get(f"/api/chat/{root}/snapshot")).json()
        left = _follow(client, root, "同一页先问")
        left_child = _follow(client, left, "同一页再问")
        adjacent = _private(client.get(_RECORD)).json()
        assert "previousSnapshot" not in adjacent
        assert adjacent["turns"][-2]["session_id"] == left
        right = _follow(client, root, "另一页直接从首轮追问")
    with open_client() as client:
        detail = _private(client.get(_RECORD)).json()
        assert [row["session_id"] for row in detail["turns"]] == [root, left, left_child, right]
        assert detail["previousSnapshot"] == original
        assert detail["turns"][-1]["parent_session_id"] == root
        assert set(client.app.state.service.store.all_sessions()) == {root, right}
        assert not client.app.state.service.calls


@pytest.mark.parametrize("missing", [False, True], ids=["independent-root", "parent-removed"])
def test_no_unrelated_fallback_when_the_latest_turn_has_no_available_parent(open_client, missing):
    with open_client() as client:
        other_root = _start(client)
        current = _start(client)
        if missing:
            parent = current
            current = _follow(client, parent, "父轮稍后已被单独删除")
            _private(client.delete(f"/api/chat/{parent}"), 204)
    with open_client() as client:
        detail = _private(client.get(_RECORD)).json()
        assert [row["session_id"] for row in detail["turns"]] == [other_root, current]
        assert detail["previousSnapshot"] is None
        assert client.app.state.service.store.all_sessions() == [current]
        assert not client.app.state.service.calls
