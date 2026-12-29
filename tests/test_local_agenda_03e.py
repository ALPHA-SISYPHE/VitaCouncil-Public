"""合成本机工作区。模型适配器离线，调度、归档、日程、专家工具和发布走产品路径。"""
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from core import agenda
from core.local_archive import current_scope
from core.model_client import ChatCompletion, ModelCallManager
from core.service import EngineService, InlineRunner
from core.schemas import FinalHealthPlan, UserHealthProfile
from tests.test_joint_redating_03c import reopen_team
from tests.test_team_continuity import DAYS, FIRST, START, OfflineClient, _walk, _week
from tests.test_workspace_api import api, _private

BASE = "/api/local/agenda"
GROUP = "项目交流"
SINGLE = {"X-Vita-Conversation": "solo"}


def _add(day=DAYS[0]):
    return dict(action="add", date=day, start_time="14:00", end_time="16:00", label=GROUP)


@pytest.fixture
def workspace(tmp_path, api):
    model = OfflineClient()
    service = EngineService(model_manager=ModelCallManager(model, max_retries=0, extract_profile=True),
                            runner=InlineRunner(), clock=lambda: START)
    headers = {"X-Vita-Workspace": str(uuid4()), "X-Vita-Conversation": "group"}
    with TestClient(api.create_app(service, data_dir=tmp_path), headers=headers) as client:
        yield client, service, model


def _fixed(c, rev, *changes, headers=None, status=200):
    return _private(c.post(BASE + "/fixed", json={"revision": rev, "changes": changes}, headers=headers), status).json()


def _share(c, rev, enabled):
    return _private(c.put(BASE + "/sharing", json={"revision": rev, "enabled": enabled})).json()


def _get(c, headers=None):
    return _private(c.get(BASE, headers=headers)).json()


def test_owner_only_workbench_without_conversation(workspace):
    c, _, _ = workspace
    empty = {"X-Vita-Conversation": ""}
    view = _fixed(c, 0, _add(), headers=empty)
    assert view["entries"][0]["local"] and view["enabled"]
    assert _get(c)["entries"][0]["local"] is False
    assert not _share(c, 1, False)["entries"] and _get(c, empty)["entries"] == view["entries"]


def test_single_occurrence_and_workspace_boundaries(workspace, api, tmp_path):
    c, _, _ = workspace
    assert c.get("/api/local/history").headers["X-Vita-Agenda"] == "supported"
    view = _fixed(c, 0, _add(), _add("2027-01-06"))
    first, second = view["entries"]
    assert view["enabled"] and _get(c, SINGLE)["revision"] == 1
    other = _get(c, SINGLE)["entries"]
    assert not other[0]["local"] and "source" not in other[0]
    assert not _get(c, {"X-Vita-Workspace": str(uuid4())})["entries"]
    _private(c.get(BASE, headers={"X-Vita-Workspace": ""}), 404)
    _private(c.get(BASE, headers={"Origin": "https://foreign.invalid"}), 403)
    _fixed(c, 1, {"action": "move", "id": first["id"], "date": DAYS[1]}, headers=SINGLE)
    _fixed(c, 1, {"action": "cancel", "id": first["id"]}, status=409)
    _fixed(c, 2, _add(), _add(DAYS[1]), status=409)
    assert _get(c)["entries"] == [dict(first, date=DAYS[1]), second]
    _share(c, 2, False)
    assert not _get(c, SINGLE)["entries"]
    _fixed(c, 3, {"action": "cancel", "id": first["id"]}, headers=SINGLE, status=409)
    assert _fixed(c, 3, {"action": "cancel", "id": first["id"]})["entries"] == [second]
    from core.mock_service import MockEngineService
    with TestClient(api.create_app(MockEngineService(synchronous=True), data_dir=tmp_path),
                    headers=dict(c.headers)) as reopened:
        assert _get(reopened)["entries"] == [second]
        assert _private(reopened.delete(BASE + "?revision=4")).json() == {
            "revision": 5, "enabled": True, "entries": []}


def test_formal_plan_archive_and_occupied_single_turn_inputs(workspace):
    c, service, model = workspace
    _fixed(c, 0, _add())
    model.nutrition = [_week(), "已经排好。"]
    model.fitness = [_walk(DAYS[0])]
    sid = _private(c.post("/api/chat/start", json={"profile": {"raw_text": FIRST}})).json()["session_id"]
    snapshot = _private(c.get("/api/chat/" + sid + "/snapshot")).json()
    assert snapshot["final_plan"]["meal_plan"]
    rows = _get(c, SINGLE)["entries"]
    assert len([r for r in rows if r["kind"] == "meal"]) == 21
    assert len([r for r in rows if r["kind"] == "activity"]) == 1
    assert all("source" not in row and "quote" not in row for row in rows)
    model.requests.clear()
    path = "/api/experts/nutritionist/turn"
    first = _private(c.post(path, headers=SINGLE, json={"profile": {"raw_text": "下午能吃加餐吗？"}})).json()
    assert GROUP in str(model.requests) and FIRST not in str(model.requests)
    assert _get(c, SINGLE)["entries"] == rows
    _share(c, _get(c)["revision"], False)
    model.requests.clear()
    _private(c.post(path, headers=SINGLE, json={"thread_id": first["thread_id"],
                                               "profile": {"raw_text": "能举个例子吗？"}}))
    assert GROUP not in str(model.requests)
    assert len(_get(c)["entries"]) == 23
    _private(c.delete("/api/local/history/group"), 204)
    assert not _get(c)["entries"]


@pytest.mark.parametrize("temporary", [False, True])
def test_group_order_real_engine_is_not_a_draft_or_assumed_authorization(workspace, temporary):
    c, service, model = workspace
    service.engine.coordinator = True
    text = "请把今天 14:00 到 16:00 的项目交流登记到工作台。"
    model.facts = [dict(path="fixed_order", quote=text, confidence=1, value={"authorized": True, "changes": [_add()]})]
    model.complete = lambda messages, **_: ChatCompletion(json.dumps({"facts": model.facts}, ensure_ascii=False), 11, 7)
    headers = {"X-Vita-Workspace": ""} if temporary else {}
    sid = _private(c.post("/api/chat/start", json={"profile": {"raw_text": text}}, headers=headers)).json()["session_id"]
    snapshot = _private(c.get(f"/api/chat/{sid}/snapshot", headers=headers)).json()
    assert snapshot["status"] == "completed" and GROUP in snapshot["final_plan"]["summary_markdown"]
    view = _get(c)
    effective = (snapshot["agenda_entries"] if temporary else view["entries"])[0]
    assert snapshot["profile"]["fixed_schedule"][0]["agenda_id"] == effective["id"]
    if temporary:
        assert not view["entries"] and not _private(c.get("/api/local/history")).json()
        assert snapshot["agenda_entries"][0]["date"] == DAYS[0]
    else:
        assert view["entries"][0]["date"] == DAYS[0]
        assert view["entries"][0]["source"] == sid
        assert "agenda_entries" not in snapshot


def test_shared_busy_window_is_avoided_by_the_real_single_nutrition_tool(workspace):
    from tests.test_v2_meal_period import command
    c, _, model = workspace
    _fixed(c, 0, dict(_add(), start_time="17:45", end_time="19:30"))
    raw = "请安排从今天起三天的晚餐。"
    model.facts = [dict(path="offer_reply", quote=raw, confidence=1, value="accept")]
    model.nutrition = [{"tool": "calculate_meal_or_plan", "arguments": command(
        slots=["dinner"], period_days=3, authorization_quote=raw)}, "三天的晚餐已经安排好了。"]
    response = c.post("/api/experts/nutritionist/turn", headers=SINGLE,
                      json={"profile": {"raw_text": raw, "plan_start_date": DAYS[0], "plan_days": 3}})
    assert response.status_code == 200, response.text
    artifact = response.json()["result"]["structured_artifact"]
    dinners = [r for r in _get(c)["entries"] if r["kind"] == "meal"]
    assert len(dinners) == 3, {k: v for k, v in artifact.get("planning_audit", {}).items()
                              if k in ("mode", "validation_status", "reason", "delivery_verified", "tool_trace")}
    assert dinners[0]["end_time"] <= "17:45" or dinners[0]["start_time"] >= "19:30"
    assert dinners[1]["start_time"] == dinners[2]["start_time"] != dinners[0]["start_time"]
    assert all(r["details"] and not r["local"] and "source" not in r for r in dinners)
    _fixed(c, _get(c)["revision"], {"action": "cancel", "id": dinners[0]["id"]}, status=409)


def test_same_chat_move_cancel_and_unchanged_slot_are_seen_in_the_actual_prompt(workspace):
    c, service, model = workspace
    service.engine.coordinator = True
    prompts = []

    def response(messages, **_):
        prompts.append(json.dumps(messages, ensure_ascii=False))
        return ChatCompletion(json.dumps({"facts": model.facts}, ensure_ascii=False), 11, 7)

    model.complete = response

    def say(text, changes, parent=None):
        model.facts = [dict(path="fixed_order", quote=text, confidence=1,
                            value={"authorized": True, "changes": changes})]
        endpoint = f"/api/chat/{parent}/follow-up" if parent else "/api/chat/start"
        body = {"text": text} if parent else {"profile": {"raw_text": text}}
        sid = _private(c.post(endpoint, json=body)).json()["session_id"]
        snapshot = _private(c.get(f"/api/chat/{sid}/snapshot")).json()
        assert snapshot["status"] == "completed" and snapshot["final_plan"]["fixed_receipt"]
        return sid

    first = say("把今明两天下午两点到四点的项目交流放进工作台。", [_add(), _add(DAYS[1])])
    old, keep = _get(c)["entries"]
    second = say("今天那次改到上午十点到十一点。", [
        dict(action="move", id=old["id"], start_time="10:00", end_time="11:00")], first)
    assert old["id"] in prompts[-1] and keep["id"] in prompts[-1]
    changed, unchanged = _get(c)["entries"]
    assert unchanged == keep and changed["id"] == old["id"] and changed["start_time"] == "10:00"
    say("取消今天这一场。", [dict(action="cancel", id=old["id"])], second)
    assert _get(c)["entries"] == [keep]
    assert "14:00" in _private(c.get(f"/api/chat/{first}/snapshot")).json()["final_plan"]["fixed_receipt"]
    obsolete = "明天这次也取消。"
    model.facts = [dict(path="fixed_order", quote=obsolete, confidence=1, value={
        "authorized": True, "changes": [dict(action="cancel", id=keep["id"])]})]
    sid = _private(c.post(f"/api/chat/{first}/follow-up", json={"text": obsolete})).json()["session_id"]
    latest = _private(c.get(f"/api/chat/{sid}/snapshot")).json()["final_plan"]
    assert "未写入" in latest["summary_markdown"] and "fixed_receipt" not in latest
    assert _get(c)["entries"] == [keep]


def test_late_group_completion_never_overwrites_latest_decision(workspace):
    c, service, _ = workspace
    from core.local_archive import scope_for
    scope = scope_for(c.headers["X-Vita-Workspace"], "group")
    token = current_scope.set(scope)
    try:
        state = service.store.create(UserHealthProfile(raw_text="登记项目交流"), mode="dynamic",
                                     use_memory=False, today=START)
        receipt = agenda.prepare_fixed(state, [_add()])
        state.entry_profile["fixed_receipt"] = receipt
        plan = FinalHealthPlan(summary_markdown=receipt, fixed_receipt=receipt)
        service.store.append(state, "plan_updated", plan)
        _fixed(c, 0, _add(DAYS[2]))
        service.store.complete(state, plan, reason="ready")
        assert [r["date"] for r in _get(c)["entries"]] == [DAYS[2]]
        assert "未写入" in plan.summary_markdown and not getattr(plan, "fixed_receipt", None)
        assert state.events[-1].payload == plan
    finally:
        current_scope.reset(token)


def test_older_hold_cannot_skip_a_consult_that_changed_the_facts(reopen_team):
    from tests.test_joint_redating_03c import MOVE, _fact, _published, _scope, _shift, _trace, post

    model, service, first, prior = _published(start_service=reopen_team)
    held = _shift(model, service, first, prior, quote="无原话")
    snapshot = service.get_trace(held.session_id)
    question = "先别动表，教练，我现在不吃辣，进出园区的时间是怎么估算的？"
    model.facts = [_scope(question, MOVE, ask_only=True), _fact("dietary_preferences", ["不吃辣"], "不吃辣")]
    model.roles[MOVE] = [post("按进出园区实际所用的时间留出余量。")]
    consult = _trace(service, service.follow_up_chat(held.session_id, question))
    assert "不吃辣" in consult.profile.dietary_preferences
    before = agenda.agenda_request(service.store.archive, current_scope.get())
    retry = _shift(model, service, snapshot, prior)
    assert not retry.published_menu_id and not retry.published_activity_basis
    assert "未写入" in retry.final_plan.summary_markdown
    assert before == agenda.agenda_request(service.store.archive, current_scope.get())


@pytest.mark.parametrize("form_dates", [True, False], ids=["form", "expert-tool"])
def test_shared_agenda_follows_actual_meal_dates_beyond_first_week(workspace, form_dates):
    from tests.test_v2_meal_period import command
    from tools.meal_revision import minutes
    c, _, model = workspace
    first, second = "2027-01-18", "2027-01-19"
    busy, = _fixed(c, 0, dict(_add(first), start_time="17:15", end_time="19:45"))["entries"]
    raw = f"请从{first}起安排两天晚餐，每晚在家，17:30到20:45之间用餐半小时，避开日程。"
    model.facts = [dict(path="offer_reply", quote=raw, confidence=1, value="accept")]
    profile = {"raw_text": raw, "plan_days": 2}
    if form_dates:
        profile["plan_start_date"] = first
    args = command(slots=["dinner"], start_date=first, period_days=2, authorization_quote=raw,
                   constraints=[dict(kind="scene", meal_slot="dinner", allowed_scenes=["home"], quote=raw,
                                     available_start_time="17:30", available_end_time="20:45")])
    model.nutrition = [dict(tool="calculate_meal_or_plan", arguments=args), "两天的晚餐已排好。"]
    response = c.post("/api/experts/nutritionist/turn", headers=SINGLE, json={"profile": profile})
    assert response.status_code == 200, response.text
    rows = _get(c)["entries"]
    assert [row for row in rows if row["kind"] == "fixed"] == [busy]
    dinners = [row for row in rows if row["kind"] == "meal"]
    assert [row["date"] for row in dinners] == [first, second]
    assert all(minutes(row["end_time"]) - minutes(row["start_time"]) == 30 for row in dinners)
    assert "19:45" <= dinners[0]["start_time"] < dinners[0]["end_time"] <= "20:45"
    assert "17:30" <= dinners[1]["start_time"] < "19:45"
