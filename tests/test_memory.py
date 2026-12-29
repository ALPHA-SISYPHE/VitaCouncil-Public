"""3.0 长期档案的离线合成夹具。句子是测试输入，不来自真人，不调用外部服务。"""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from uuid import uuid4
import json
import socket

import pytest

from core.local_archive import LocalArchive, RequestScope
from core.memory import MemoryBook, acknowledge, edit, requested
from core.memory_notes import NoteInput, apply_proposals, apply_report_notes, catalog, project
from core.mock_experts import MockRegistry
from core.model_client import ChatCompletion, ModelCallManager
from core.schemas import UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_v2_archive import open_client
from tests.test_workspace_api import api, _private
from tools.report_text import REPORT_MEMORY, without_report_rows

DAY = date(2026, 12, 27)
NOW = "2026-12-27T10:05:00+08:00"
BASE = "/api/local/memory"
TEAM = "/api/chat/start"
FOOD = "nutritionist"
COACH = "fitness_schedule"
RISK = "risk_auditor"
ALLOW = {"X-Vita-Memory": "1"}
SCENE = "我住的地方只有一个小电煮锅"
TIME = "我周五晚常和家人吃饭"
INJURY = "我扭了右脚，今天走路仍然疼"
BP = "我上次量的血压似乎偏高，记不清读数了"
MEASURE = "我今天量了血压 122/78 mmHg"
FRIEND = "我替室友问她发来的报告，肾功能是什么意思"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("VITACOUNCIL_DATA_DIR", raising=False)
    def deny(*_args, **_kwargs):
        pytest.fail("长期档案离线测试禁止联网")
    monkeypatch.setattr(socket, "create_connection", deny)
    # Windows asyncio 用回环实现 socketpair，Starlette 通过内存传输。
    connect = socket.socket.connect
    def loopback(sock,address):
        if not isinstance(address,tuple) or address[0] not in {"127.0.0.1","::1"}:
            deny()
        return connect(sock,address)
    monkeypatch.setattr(socket.socket, "connect", loopback)


def route(**roles):
    return {"subject": "self", "recall": roles}


def row(quote, kind="scene", scope="usual", **other):
    return dict(subject="self", quote=quote, kind=kind, scope=scope, certainty="confirmed") | other


def draft(quote=SCENE, **other):
    return dict(quote=quote, kind="scene", scope="usual", certainty="confirmed") | other


def update(notes, raw, *proposals, today=DAY, selection=None):
    apply_report_notes(notes, raw, today, NOW, "history-test")
    return apply_proposals(notes, catalog(notes, today), [selection or route(), *proposals], raw,
                           UserHealthProfile(raw_text=raw), today, NOW, "team", "history-test")


def recalled(notes, role=FOOD, today=DAY):
    selected = {role: {note.id for note in notes}}
    return project(notes, selected, role, today).get("personal_context", [])


def test_unclear_ownership_ambiguous_sources_and_privileged_fields_never_enter_storage():
    notes = []
    for raw, request in [
        (SCENE, row(SCENE, subject="family")),
        (SCENE, row(SCENE, subject="hypothesis")),
        (SCENE, row(SCENE, origin="forged")),
        (SCENE, row(SCENE, fields={"daily_budget_rmb": 0})),
        (SCENE, row(SCENE+"。")),
        (SCENE+"，"+SCENE, row(SCENE)),
        (FRIEND, row(FRIEND, "health")),
        ("我爸的"+BP+"，是我代问", row(BP, "measurement")),
        ("以上一份为准", row(SCENE)),
        (SCENE, row(SCENE, target=3, op="correct")),
        ("去年有次量过", row("去年有次量过", "measurement", observed_on="2026-01-01")),
        ("我的联系方式是 000 0000 0000", row("我的联系方式是 000 0000 0000", "other")),
    ]:
        update(notes, raw, request)
    assert notes == []
    update(notes, TIME, row(TIME, "schedule"))
    assert [n.quote for n in notes] == [TIME]  # 不能因生活场景中出现“家人”而抹去本人习惯
    assert update(notes, FRIEND, row(FRIEND), selection={"subject":"other","recall":{FOOD:[1]}}) == {}
    assert [n.quote for n in notes] == [TIME]


def test_today_exception_does_not_rewrite_habit_or_suspend_an_allergy():
    notes = []
    update(notes, SCENE, row(SCENE))
    today = "我今天能借到厨房"
    update(notes, today, row(today, scope="today", target=1, op="change"))
    assert [x["quote"] for x in recalled(notes)] == [today]
    assert recalled(notes)[0]["state"] == "today"
    assert [x["quote"] for x in recalled(notes, today=DAY+timedelta(days=1))] == [SCENE]
    allergy = "我对芝麻过敏"
    update(notes, allergy, row(allergy, "allergy"))
    trial = "今天倒是想试试"
    update(notes, trial, row(trial, "allergy", "today", target=1))
    assert allergy in {x["quote"] for x in recalled(notes)}
    assert not recalled(notes, COACH)


def test_unbounded_transaction_does_not_become_a_week_of_preferences():
    notes = []
    update(notes, SCENE, row(SCENE))
    for kind, quote in [("budget", "宵夜十块左右吧"), ("scene", "还有半盒牛奶"),
                        ("schedule", "出门前就一刻钟"), ("goal", "给我弄个快手早饭")]:
        update(notes, quote, row(quote, kind, "phase"))
    assert [n.quote for n in notes] == [SCENE]
    end = DAY + timedelta(days=2)
    phase = "这三天午餐都只能在路上吃"
    update(notes, phase, row(phase, "scene", "phase", until=end.isoformat()))
    assert phase in {n["quote"] for n in recalled(notes, today=end)}
    assert [n["quote"] for n in recalled(notes, today=end + timedelta(days=1))] == [SCENE]


def test_time_does_not_grant_recovery_and_wrong_expert_cannot_see_injury():
    notes = []
    update(notes, INJURY, row(INJURY, "injury", "phase"))
    assert not recalled(notes)
    later = DAY+timedelta(days=30)
    assert recalled(notes, COACH, later)[0]["state"] == "review"
    assert not project(notes, {}, COACH, later)
    recovered = "右脚现在已经完全恢复"
    update(notes, recovered, {"subject":"self","op":"resolve","target":1,"quote":recovered}, today=later)
    assert not recalled(notes, COACH, later)
    assert notes[0].closed == "resolved"


def test_recall_is_role_scoped_and_never_contains_owner_conversation_or_unrelated_data():
    notes = []
    for raw, kind in [(SCENE, "scene"), (TIME, "schedule"), (BP,"measurement"), (INJURY,"injury")]:
        update(notes, raw, row(raw, kind))
    selected = update(notes, "今天吃什么", selection=route(nutritionist=[2,4,True,150], fitness_schedule=[2,4]))
    result = project(notes, selected, FOOD, DAY)
    assert [entry["quote"] for entry in result["personal_context"]] == [SCENE]
    assert "history-test" not in str(result)
    assert [entry["quote"] for entry in project(notes, selected, COACH, DAY)["personal_context"]] == [INJURY]
    assert not project(notes, selected, RISK, DAY)


def test_dismissing_measurement_followup_does_not_erase_it_or_turn_location_into_a_reading():
    notes = []
    update(notes, BP, row(BP, "measurement", "measurement", certainty="uncertain", remind_on="2026-12-29"))
    update(notes, "是在校医院。不必再提醒我。",
           row("是在校医院。", "measurement", "measurement"),
           dict(subject="self", op="dismiss", quote="不必再提醒我。", target=1))
    note, = notes
    assert note.quote == BP and note.status(DAY) == "review"
    assert not note.remind_on and not note.closed


def test_description_without_a_reading_can_only_be_recalled_as_an_uncertain_clue():
    notes = []
    update(notes, BP, row(BP, "measurement"))
    assert notes[0].status(DAY) == "review" and notes[0].certainty == "uncertain"
    assert "fields" not in notes[0].projection(DAY)


def test_new_measurement_and_correction_have_different_lifecycles_and_resolve_reminder():
    notes = []
    update(notes, BP, row(BP, "measurement", "measurement", certainty="uncertain", remind_on="2026-12-29"))
    old = recalled(notes, RISK)[0]
    assert old["state"] == "review" and old["certainty"] == "uncertain" and "fields" not in old
    assert old["follow_up"] == "2026-12-29"
    update(notes, MEASURE, row(MEASURE, "measurement", "measurement", target=1))
    assert notes[0].closed == "previous" and not notes[0].remind_on
    assert [x["quote"] for x in recalled(notes, RISK)] == [MEASURE]
    later = "又测了一次 119/77 mmHg"
    update(notes, later, row(later, "measurement", "measurement", target=1))
    assert [x["quote"] for x in recalled(notes, RISK)] == [later, MEASURE]
    corrected = "第一次是 123/78 mmHg"
    update(notes, corrected, row(corrected, "measurement", "measurement", op="correct", target=2))
    assert [x["quote"] for x in recalled(notes, RISK)] == [corrected, later]
    assert notes[-1].changed == "correction"
    withdraw = "刚才新改的这次别再记了"
    update(notes, withdraw, {"op":"withdraw","target":1,"quote":withdraw,"subject":"self"})
    assert [x["quote"] for x in recalled(notes, RISK)] == [later]


def test_report_rows_are_updated_and_withdrawn_by_name_and_original_date():
    notes = []
    line = "· 项目 空腹血糖｜日期 2026-12-23｜结果 5.2｜单位 mmol/L｜参考区间 待核实"
    raw = REPORT_MEMORY+"\n体检报告（已核对）\n"+line
    update(notes, raw, row(line, "measurement", "measurement"))
    assert len(notes) == 1 and notes[0].source == "report" and notes[0].observed_on == "2026-12-23"
    revised = line.replace("12-23", "12-24").replace("5.2","5.3")+"｜原项目 空腹血糖｜原日期 2026-12-23"
    update(notes, "体检报告（更正）\n"+revised, row(revised, "measurement", "measurement", op="correct",target=1))
    assert len(notes) == 1 and notes[0].observed_on == "2026-12-24" and "5.2" not in notes[0].quote
    update(notes, "体检报告（撤回）\n· 原项目 空腹血糖｜原日期 2026-12-24")
    assert not notes


def test_report_consent_only_applies_to_one_block_and_matching_conversation():
    notes = []
    first = "· 项目 检测甲｜日期 2026-12-23｜结果 5.2｜单位 mmol/L｜参考区间 1-8"
    second = first.replace("12-23","12-24").replace("5.2","6.1")
    header = "体检报告（已核对）\n"
    update(notes, header+first, row(first, "measurement", "measurement"), row("5.2", "other"))
    assert not notes
    shared = REPORT_MEMORY+"\n"+header+first
    for prefix in ("代问\n", "室友的报告\n", "我爸的\n"):
        update(notes, prefix+shared, row(first, "measurement", "measurement"))
    assert not notes
    update(notes, shared.replace("检测甲","姓名未填"), row("姓名未填","other"))
    assert not notes
    mixed = "帮我看一下\n"+shared+"\n"+header+second
    assert without_report_rows(mixed) == "帮我看一下"
    update(notes, mixed, row(second, "measurement", "measurement"), row("6.1", "other"))
    assert [n.quote for n in notes] == [first]
    update(notes, REPORT_MEMORY+"\n"+header+second)
    apply_report_notes(notes, shared, DAY, NOW, "another-thread")
    assert len(notes) == 3
    update(notes, "体检报告（撤回）\n· 原项目 检测甲｜原日期 2026-12-23")
    assert [(n.quote,n.conversation) for n in notes] == [(second,"history-test"), (first,"another-thread")]
    update(notes, shared.replace("mmol/L","待核实"))
    assert notes[-1].source == "report" and notes[-1].status(DAY) == "review"
    assert notes[-1].quote.endswith("单位 待核实｜参考区间 1-8")
    assert not recalled(notes, FOOD) and not recalled(notes, COACH)


def test_report_grant_is_staged_until_success_and_survives_missing_model_candidates(tmp_path):
    book = MemoryBook(LocalArchive(tmp_path/"memory.sqlite"))
    scope = RequestScope("synthetic-owner","test-id")
    book.change(scope.owner, "", lambda p:setattr(p, "enabled", True))
    text = REPORT_MEMORY+"\n体检报告（已核对）\n· 项目 甲项｜日期 2026-12-23｜结果 5.2｜单位 mmol/L｜参考区间 待核实"
    token = requested.set("turn")
    try:
        turn = book.begin(scope, RISK, DAY)
        turn.allow(text)
        turn.accept(text, [], UserHealthProfile(raw_text=text))
        assert not book.read(scope.owner).notes
        assert turn.commit() and not turn.commit()
        stored, = book.read(scope.owner).notes
        assert stored.quote == text.splitlines()[-1]
        assert stored.conversation == scope.conversation
        # 本轮报告未授权跨对话新增。另一对话同名同日的旧值既不能带进本轮，也不能被覆盖。
        other = book.begin(RequestScope(scope.owner,"other"), RISK, DAY)
        unshared = text.split("\n",1)[1].replace("5.2","4.1")
        other.allow(unshared)
        other.prompt()
        other.accept(unshared,[route(risk_auditor=[1])],UserHealthProfile(raw_text=unshared))
        assert not other.hints(RISK) and not other.commit()
        assert book.read(scope.owner).notes == [stored]
        page = book.read(scope.owner)
        corrected = stored.quote.replace("12-23","12-21").replace("5.2","5.1")
        entry = NoteInput(quote=corrected, kind="measurement", scope="measurement",
                          certainty="confirmed", observed_on="2026-12-23")
        with pytest.raises(ValueError):
            edit(page, entry, DAY, stored.id)
        edit(page, entry.model_copy(update={"observed_on":"2026-12-21"}), DAY, stored.id)
        assert page.notes[0].quote == corrected and page.notes[0].source == "report"
        assert page.notes[0].observed_on == "2026-12-21" and page.notes[0].corrected_on == DAY.isoformat()
        turn = book.begin(scope, RISK, DAY)
        turn.allow(text.replace("5.2", "6.3"))
        book.clear(scope.owner)
        assert not turn.commit() and not book.read(scope.owner).notes
    finally:
        requested.reset(token)


@pytest.mark.parametrize("operation", ["disable","edit","clear"])
def test_revocation_beats_inflight_response_even_after_consent_is_restored(tmp_path, operation):
    book = MemoryBook(LocalArchive(tmp_path/"memory.sqlite"))
    scope = RequestScope("synthetic-owner","test-id")
    page = book.change(scope.owner, "", lambda p:setattr(p, "enabled", True))
    page = book.change(scope.owner, page.revision, lambda p:edit(p,NoteInput(**draft()),DAY))
    token = requested.set("turn")
    try:
        turn = book.begin(scope, FOOD, DAY)
        turn.allow(TIME)
        assert SCENE not in turn.prompt()
        turn.accept(TIME, [route(nutritionist=[1]), row(TIME, "schedule")], UserHealthProfile(raw_text=TIME))
        assert turn.hints(FOOD)["personal_context"][0]["quote"] == SCENE
        if operation == "clear":
            book.clear(scope.owner)
            book.change(scope.owner,"",lambda p:setattr(p,"enabled",True))
        elif operation == "disable":
            disabled = book.change(scope.owner,page.revision,lambda p:setattr(p,"enabled",False))
            book.change(scope.owner,disabled.revision,lambda p:setattr(p,"enabled",True))
        else:
            book.change(scope.owner,page.revision,lambda p:p.notes.clear())
        assert not turn.hints(FOOD) and not turn.commit()
        assert not any(n.quote == TIME for n in book.read(scope.owner).notes)
    finally:
        requested.reset(token)


def test_can_cancel_a_future_reminder_without_claiming_it(tmp_path):
    book = MemoryBook(LocalArchive(tmp_path / "test.db"))
    page = book.change("owner", "", lambda p: setattr(p, "enabled", True))
    draft_note = NoteInput(**draft(remind_on="2026-12-29"))
    page = book.change("owner", page.revision, lambda p: edit(p, draft_note, DAY))
    note, = page.notes
    acknowledge(page, note.id, DAY, "dismiss")
    assert note.quote == SCENE and not note.remind_on and not note.reminded_on


def test_reminder_shown_at_most_once_then_snoozed_or_retired(tmp_path):
    from core.memory import Changed
    book = MemoryBook(LocalArchive(tmp_path/"memory.sqlite"))
    page = book.change("owner","",lambda p:setattr(p,"enabled",True))
    note = NoteInput(**draft(remind_on="2026-12-29"))
    page = book.change("owner",page.revision,lambda p:edit(p,note,DAY))
    key = page.notes[0].id
    with pytest.raises(Changed):
        acknowledge(page,key,DAY,"shown")
    due = DAY+timedelta(days=2)
    claimed = book.change("owner",page.revision,lambda p:acknowledge(p,key,due,"shown"))
    with pytest.raises(Changed):
        book.change("owner",page.revision,lambda p:acknowledge(p,key,due,"shown"))
    with pytest.raises(Changed):
        acknowledge(claimed,key,due,"shown")
    acknowledge(claimed,key,due,"later")
    assert claimed.notes[0].remind_on == "2026-12-31" and not claimed.notes[0].reminded_on
    acknowledge(claimed,key,due+timedelta(days=2),"dismiss")
    assert not claimed.notes[0].remind_on


def patch(c, op, **kwargs):
    prior = _private(c.get(BASE)).json()
    return _private(c.patch(BASE,json={"revision":prior["revision"],"op":op,**kwargs})).json()


def test_api_default_denial_consent_ownership_correction_and_complete_erasure(open_client):
    with open_client() as c:
        assert c.get("/api/local/history").headers["X-Vita-Memory"] == "supported"
        empty = _private(c.get(BASE)).json()
        assert not empty["enabled"] and empty["entries"] == []
        _private(c.get(BASE, headers={"Origin":"https://unrelated.invalid"}),403)
        _private(c.get(BASE, headers={"Origin":str(c.base_url).replace("http://","https://").rstrip("/")}),403)
        _private(c.patch(BASE,json={"op":"save","revision":"","note":draft()}),422)
        _private(c.patch(BASE,json={"op":"save","revision":"","note":draft(owner="invalid")}),422)
        _private(c.patch(BASE,json={"op":"consent","enabled":"yes","revision":""}),422)
        patch(c,"consent",enabled=True)
        _private(c.patch(BASE,json={"op":"save","revision":_private(c.get(BASE)).json()["revision"],
            "note":draft("电话 000 0000 0000")}),422)
        added = patch(c,"save",note=draft())
        key = added["entries"][0]["id"]
        revised = patch(c,"save",key=key,note=draft("我家可以使用烤箱"))
        assert revised["entries"][0]["changed"] == "correction" and SCENE not in str(revised)
        _private(c.patch(BASE,json={"op":"delete","key":key,"revision":added["revision"]}),409)
    with open_client(workspace=str(uuid4())) as other:
        assert not _private(other.get(BASE)).json()["entries"]
        _private(other.patch(BASE,json={"revision":"","op":"delete","key":key}),404)
    with open_client(workspace="") as private:
        _private(private.get(BASE),404)
        _private(private.delete(BASE),404)
    with open_client() as c:
        assert _private(c.get(BASE)).json() == revised
        disabled = patch(c,"consent",enabled=False)
        assert not disabled["enabled"] and disabled["entries"]
        assert patch(c,"delete",key=key)["entries"] == []
        _private(c.delete(BASE),204)
        assert _private(c.get(BASE)).json() == empty


class EntryClient:
    model = "offline-personal-memory"

    def __init__(self):
        self.extractions = []
        self.messages = []
        self.candidates = []
        self.facts = []

    def complete(self, messages, *, timeout):
        if messages[0]["content"].startswith("只读用户原话"):
            self.extractions.append(messages)
            return ChatCompletion(json.dumps(dict(facts=self.facts,candidates=self.candidates),ensure_ascii=False),8,4)
        self.messages.append(messages)
        return ChatCompletion("已按本次问题答复。",7,4)


def engine(*, spy=False):
    client = EntryClient()
    registry = MockRegistry()
    actual = SimpleNamespace(invoke=registry.invoke) if spy else None
    manager = ModelCallManager(client,max_retries=0,extract_profile=True)
    runtime = EngineService(registry=actual,model_manager=manager,runner=InlineRunner(),clock=lambda:DAY)
    return runtime,client,registry.context.calls


def send(c, role, raw, *, allow=True, thread=None, user=None):
    payload = {"turn_id":str(uuid4()), "profile":{"raw_text":raw}}
    if thread:
        payload["thread_id"] = thread
    if user:
        payload["profile"]["user_id"] = user
    return _private(c.post(f"/api/experts/{role}/turn",json=payload,headers=ALLOW if allow else {})).json()


def test_real_expert_entry_recall_no_extra_call_and_revoked_note_cannot_be_restored_from_old_summary(open_client):
    service,client,_ = engine()
    with open_client(runtime=service) as c:
        client.candidates = [route(fitness_schedule=[]),row(SCENE,topic="电煮锅")]
        send(c,COACH,SCENE)
        assert _private(c.get(BASE)).json()["entries"] == []
        patch(c,"consent",enabled=True)
        send(c,COACH,SCENE,allow=False)
        assert not _private(c.get(BASE)).json()["entries"]
        send(c,COACH,SCENE,user="not-the-browser-owner")
        assert not _private(c.get(BASE)).json()["entries"]
        sent = send(c,COACH,SCENE)
        assert sent["result"]["token_usage"]["llm_calls"] == 2
        note, = _private(c.get(BASE)).json()["entries"]
        assert note["quote"] == SCENE and note["source"] == COACH
        assert note["conversation"] == "history-test" and note["origin"]
        client.candidates = [route(nutritionist=[1])]
        send(c,FOOD,"那今晚做什么")
        assert SCENE in str(client.messages[-1]) and SCENE not in str(client.extractions[-1])
        assert "history-test" not in str(client.messages[-1]) and "history-test" not in str(client.extractions[-1])
        patch(c,"delete",key=note["id"])
        client.candidates.append(row(SCENE))
        send(c,COACH,"随便说两句",thread=sent["thread_id"])
        assert not _private(c.get(BASE)).json()["entries"]
        send(c,FOOD,"那今晚做什么")
        assert SCENE not in str(client.messages[-1])
        assert len(client.extractions) == len(client.messages) == 7


def test_real_team_engine_uses_independent_grant_and_scoped_projection_with_verified_budget(open_client):
    service,client,calls = engine(spy=True)
    raw = "我每天餐费最多 45 元"
    with open_client(runtime=service) as c:
        patch(c,"consent",enabled=True)
        client.candidates = [route(nutritionist=[]),row(raw,"budget")]
        client.facts = [{"path":"daily_budget_rmb","quote":raw,"value":45,"confidence":1}]
        start = _private(c.post(TEAM,json={"profile":{"raw_text":raw},"use_memory":True},headers=ALLOW)).json()
        trace = _private(c.get("/api/chat/"+start["session_id"]+"/snapshot")).json()
        assert trace["status"] == "completed"
        assert trace["events"][0]["payload"]["use_memory"]
        note, = _private(c.get(BASE)).json()["entries"]
        assert note["source"] == "team"
        client.candidates = [route(nutritionist=[1],fitness_schedule=[1],risk_auditor=[1])]
        client.facts = []
        calls.clear()
        send(c,FOOD,"接下来早餐怎么安排")
        assert calls[-1][1].memory_hints["personal_context"][0]["fields"] == {"daily_budget_rmb":45}
        calls.clear()
        _private(c.post(TEAM,json={"profile":{"raw_text":"帮我排一天"},"use_memory":True},headers=ALLOW))
        assert any("personal_context" in ctx.memory_hints for role,ctx in calls if role==FOOD)
        assert all("personal_context" not in ctx.memory_hints for role,ctx in calls if role!=FOOD)
        for headers, use in [({},True),(ALLOW,False)]:
            calls.clear()
            _private(c.post(TEAM,json={"profile":{"raw_text":"帮我排第二天"},"use_memory":use},headers=headers))
            assert calls and all("personal_context" not in ctx.memory_hints for _,ctx in calls)


def test_team_report_corrections_survive_restart_and_old_authorization_is_not_replayed(open_client):
    text = "体检报告（已核对）\n· 项目 检测甲｜日期 2026-12-23｜结果 2.8｜单位 U/L｜参考区间 1-7"
    def follow(c, sid, question):
        return _private(c.post(f"/api/chat/{sid}/follow-up",json={"text":question},headers=ALLOW)).json()["session_id"]
    with open_client() as c:
        patch(c,"consent",enabled=True)
        start = _private(c.post(TEAM,json={"profile":{"raw_text":REPORT_MEMORY+"\n"+text},
                                           "use_memory":True},headers=ALLOW)).json()
        prior, = _private(c.get(BASE)).json()["entries"]
        assert prior["source"] == "report" and "2.8" in prior["quote"]
    with open_client() as c:
        sid = follow(c,start["session_id"],text.replace("已核对","更正").replace("2.8","3.1"))
        note, = _private(c.get(BASE)).json()["entries"]
        assert note["id"] == prior["id"] and "3.1" in note["quote"] and "2.8" not in note["quote"]
        patch(c,"delete",key=note["id"])
    with open_client() as c:
        assert not _private(c.get(BASE)).json()["entries"]
        follow(c,sid,"我先看看别的")
        assert not _private(c.get(BASE)).json()["entries"]
