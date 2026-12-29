"""离线模型只提供工具指令，正式的核算、采纳、修订及单专家交付均照常运行。"""

import json
import socket
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api.meal_prep import prepare_meals
from core.model_client import ModelCallManager
from core.schemas import ExpertId, ExpertResult, SessionSnapshot, UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_engine_alignment import AlignmentClient, FIRST as COLLISION, START as FIXED_START
from tests.test_team_continuity import (
    COMPOUND, DAYS, EDIT, FAMILY_URGENT, FIRST, LATER, LATER_WEEK, NEXT_WEEK, OfflineClient, RENEW, START, URGENT,
    _command, _compound_commands, _edit, _focus, _follow, _initial, _meal, _nutrition,
    _solo_nutrition, _trace, _week, _window_fact, team,
)
from tests.test_workspace_api import _private, api
from tools import nutrition_tools as catalog


def test_home_rows_replay_the_published_menu_without_mutating_or_aliasing_it(team):
    first = _initial(team, external=True)
    original = first.model_dump_json()
    result = prepare_meals(first)
    assert len(result) == 20
    assert (DAYS[1], 2) not in {(row["date"], row["meal_index"]) for row in result}
    foods = catalog.load_foods()
    assert result[0] == {
        "date": DAYS[0], "meal_index": 0, "meal_slot": "breakfast",
        "ingredients": [{"food_id": key, "name": foods[key]["name"], "grams": grams,
                         "basis": catalog.preparation_note(foods[key])} for key, grams in (("rice", 80), ("tofu", 100))],
    }
    assert prepare_meals(SessionSnapshot.model_validate_json(original)) == result
    result[0]["ingredients"][0]["grams"] = 999
    assert first.model_dump_json() == original
    assert prepare_meals(first)[0]["ingredients"][0]["grams"] == 80
    first_copy = first.model_copy(deep=True)
    _nutrition(first_copy).structured_artifact.daily_plans[DAYS[1]].meals[2].nutrition.clear()
    assert prepare_meals(first_copy) == []
    # 直接拿团队中的候选冒充单专家交付，不能绕过终版核对。
    assert prepare_meals(_nutrition(first)) == []
    assert prepare_meals(first.artifacts[0]) == []


def test_current_follow_up_uses_fresh_amounts_and_current_evidence(team):
    first = _initial(team)
    second = _follow(team, first, EDIT, _edit(grams=115))
    prior, rows = prepare_meals(first), prepare_meals(second)
    assert len(prior) == len(rows) == 21
    assert [i for i, (a, b) in enumerate(zip(prior, rows)) if a != b] == [10]
    assert rows[10]["date"] == DAYS[3] and rows[10]["ingredients"][0]["grams"] == 115
    _, client = team
    question = "只说明风险。"
    client.facts = [_focus("risk_auditor", question)]
    retained = _follow(team, second, question)
    assert _nutrition(retained).structured_artifact.planning_audit["recheck_only"]
    assert prepare_meals(retained) == rows


def test_review_of_expired_plan_and_renewal_never_republish_old_rows(team):
    service, client = team
    first = _initial(team, constraints=[
        dict(kind="budget", quote="每天餐费42元", hard_budget_rmb=42),
        dict(kind="avoid", quote="不吃牛肉", food_ids=["beef"])])
    conversation, posted = _solo_nutrition(team, FIRST, _week(), "已核算。")
    service._clock = lambda: LATER
    question = "解释一下上次的估价。"
    assert prepare_meals(_follow(team, first, question)) == []
    _, review = _solo_nutrition(team, question, "按目录计价。", conversation=conversation)
    assert prepare_meals(review) == []
    client.facts = [_window_fact()]
    new_week = _week(RENEW, days=LATER_WEEK)
    new_week["arguments"]["meals"][0]["components"][0]["grams"] = 105
    renewed = _follow(team, first, RENEW, new_week)
    _, updated = _solo_nutrition(team, RENEW, new_week, "本周已复算。", conversation=conversation)
    for item in (renewed, updated):
        rows = prepare_meals(item)
        assert len(rows) == 21 and {row["date"] for row in rows} == set(LATER_WEEK)
        assert rows[0]["ingredients"][0]["grams"] == 105
    # 投影函数无隐含的服务器时钟。读取原始历史快照仍得到当时的交付。
    assert prepare_meals(first) == prepare_meals(posted)
    assert prepare_meals(first)[0]["date"] == DAYS[0]


def test_only_latest_replayed_catalog_revision_can_supply_ingredients(team):
    class HomeClient(AlignmentClient):
        def reply(self, messages):
            cmd = super().reply(messages)
            if isinstance(cmd, dict) and cmd.get("tool") == "calculate_meal_or_plan":
                for meal in cmd["arguments"]["meals"]:
                    meal["scene"] = "home"
            return cmd

    manager = ModelCallManager(HomeClient(True), extract_profile=True, max_retries=0)
    service = EngineService(model_manager=manager, runner=InlineRunner(), clock=lambda: START)
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=COLLISION, plan_start_date=FIXED_START),
                                               eval_mode=True))
    menus = [row for row in first.artifacts if row.expert_id == ExpertId.NUTRITIONIST]
    assert [row.artifact_version for row in menus] == [1, 2, 3]
    assert len(prepare_meals(first)) == 21
    # 早版组件不是当前交付来源。即使早版仍完整，也不在最新核算失败时回退。
    menus[0].structured_artifact.daily_plans[FIXED_START].meals[0].components = []
    assert len(prepare_meals(first)) == 21
    broken = first.model_copy(deep=True)
    _nutrition(broken).revised_from = menus[0].artifact_id
    assert prepare_meals(broken) == []
    first.artifacts.append(menus[1])
    assert prepare_meals(first) == []
    first.artifacts.pop()
    menus[-1].structured_artifact.daily_plans[FIXED_START].meals[0].components = []
    assert prepare_meals(first) == []


def test_mixed_scenes_and_week_external_estimate_are_separated(team):
    tonight, week = _compound_commands()
    week["arguments"]["meals"][1]["scene"] = "convenience"
    week["arguments"]["meals"][1]["components"][0]["food_id"] = "bread"
    conversation, single = _solo_nutrition(team, COMPOUND, tonight, week, "另有今晚的核算。", daily_budget_rmb=40)
    audit = single.structured_artifact.planning_audit
    assert audit["standalone_meals"] and not audit["complete"] and audit["delivery_verified"]
    raw = single.model_dump_json()
    rows = prepare_meals(single)
    assert [(row["date"], row["meal_index"], row["meal_slot"]) for row in rows] == [
        (day, 0, "breakfast") for day in NEXT_WEEK]
    assert all(ingredient["food_id"] != "egg" for row in rows for ingredient in row["ingredients"])
    assert prepare_meals(ExpertResult.model_validate_json(raw)) == rows and single.model_dump_json() == raw
    _, retained = _solo_nutrition(team, "解释食堂计价。", "按目录核算。", conversation=conversation)
    assert prepare_meals(retained) == rows
    _, only = _solo_nutrition(team, COMPOUND, tonight, "只有单独核算。", "这次不生成周单。")
    assert not only.structured_artifact.planning_audit["delivery_verified"]
    assert prepare_meals(only) == []


def test_published_single_meal_uses_the_real_array_index_and_catalog_basis(team):
    text = "请只安排午餐。"
    lunch = _meal(food="apple", grams=87.5)
    command = _command("calculate_meal_or_plan", scope="single_meal", authorization_quote=text, meals=[lunch])
    _, single = _solo_nutrition(team, text, command, "另有一些不应当作食材的说明，某物999克。")
    assert single.structured_artifact.planning_audit["delivery_verified"]
    row, = prepare_meals(single)
    assert (row["date"], row["meal_index"], row["meal_slot"]) == (DAYS[3], 0, "lunch")
    assert row["ingredients"][0]["grams"] == 87.5
    assert row["ingredients"][0]["basis"] == catalog.preparation_note(catalog.load_foods()["apple"])
    assert "999" not in str(row)


def test_single_expert_and_thread_require_their_own_current_receipts(team):
    service, client = team
    client.nutrition = [_week(), "已复算。"]
    first = service.run_single_expert("nutritionist", UserHealthProfile(raw_text=FIRST))
    assert len(prepare_meals(first)) == 21
    conv, posted = _solo_nutrition(team, FIRST, _week(), "已复算。")
    _, family = _solo_nutrition(team, FAMILY_URGENT, conversation=conv)
    assert family.structured_artifact.daily_plans == posted.structured_artifact.daily_plans
    assert prepare_meals(family) == []
    _, urgent = _solo_nutrition(team, URGENT, conversation=conv)
    assert prepare_meals(urgent) == []
    _, blocked = _solo_nutrition(team, FIRST, _week(), "口头声称已完成。", daily_budget_rmb=0)
    assert prepare_meals(blocked) == []
    _, plain = _solo_nutrition(team, "只解释。", "据说大米800克。")
    assert prepare_meals(plain) == []


def test_actual_safety_stop_quarantine_and_unpublished_candidate_are_excluded(team):
    service, client = team
    client.nutrition = [_week(), "初步核算。"]
    interrupted = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST), eval_mode=True,
                                                      intervention={"new_condition_text": FAMILY_URGENT}))
    assert _nutrition(interrupted).structured_artifact.planning_audit["delivery_verified"]
    assert interrupted.final_plan.meal_plan is None and prepare_meals(interrupted) == []
    client.fitness = [_command("check_exercise_red_flags", findings=[
        dict(symptom="dyspnea", subject="self", status="current", quote="气短")]), "请暂停。"]
    stopped = _initial(team, raw=FIRST + "我今天有气短。")
    assert stopped.artifacts[-1].structured_artifact.planning_audit["reason"] == "red_flag"
    assert prepare_meals(stopped) == []
    bad = "未经核实的隔离测试内容"
    client.risk = [_command("report_boundary_signals", signals=[dict(kind="pseudoscience", quote=bad)])]
    quarantined = _initial(team, raw=FIRST + bad)
    assert quarantined.final_plan.quarantine_notes and prepare_meals(quarantined) == []
    client.nutrition = [_week(), "初步核算。"]
    held = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST, fixed_schedule=[
        dict(day_of_week="Wed", start_time="12:00", end_time="12:10", label="固定事项", is_fixed=True)])))
    assert _nutrition(held).structured_artifact.daily_plans[DAYS[0]].meals
    assert held.final_plan.meal_plan is None and prepare_meals(held) == []


def test_team_requires_exact_match_to_final_latest_review_and_global_evidence(team):
    first = _initial(team)

    def wrong_receipt(item):
        node = next(row for row in item.judgments if row.topic == "餐单复算")
        node.evidence_ids = [item.evidences[0].evidence_id]

    for corrupt in (
        lambda item: setattr(item, "status", "running"),
        lambda item: setattr(item, "status", "failed"),
        lambda item: setattr(item, "session_id", "earlier"),
        lambda item: setattr(item, "safety_interrupted", True),
        lambda item: setattr(item.profile, "daily_budget_rmb", 0),
        lambda item: setattr(item.profile, "plan_start_date", DAYS[1]),
        lambda item: item.final_plan.adopted_judgment_ids.clear(),
        lambda item: setattr(item.final_plan, "meal_plan", None),
        lambda item: setattr(item.final_plan.meal_plan.daily_plans[DAYS[0]].meals[0], "start_time", "06:00"),
        lambda item: setattr(item.final_plan.meal_plan.daily_plans[DAYS[1]], "total_intake_kcal", 0),
        lambda item: item.final_plan.meal_plan.daily_plans[DAYS[1]].meals[0].foods.clear(),
        lambda item: item.final_plan.meal_plan.daily_plans[DAYS[1]].meals.pop(),
        lambda item: item.dispatch_logs.clear(),
        lambda item: item.evidences.clear(),
        lambda item: setattr(next(row for row in item.judgments if row.topic == "餐单复算"), "status", "STALE"),
        lambda item: setattr(next(row for row in item.judgments if row.topic == "餐单复算"), "artifact_version", 5),
        lambda item: _nutrition(item).judgments.clear(),
        lambda item: setattr(_nutrition(item), "artifact_version", 7),
        wrong_receipt,
    ):
        copy = first.model_copy(deep=True)
        corrupt(copy)
        assert prepare_meals(copy) == [], corrupt


@pytest.mark.parametrize("group", [False, True])
def test_no_partial_list_when_one_ingredient_or_its_proof_cannot_be_rechecked(team, group):
    first = _initial(team) if group else _solo_nutrition(team, FIRST, _week(), "已复算。")[1]
    assert len(prepare_meals(first)) == 21
    for corrupt in (
        lambda r, audit, m: audit.update(delivery_verified=False),
        lambda r, audit, m: audit.update(uncommitted_constraint_update=True),
        lambda r, audit, m: audit.update(validation_status="needs_revision"),
        lambda r, audit, m: audit.update(mode="offline_fallback"),
        lambda r, audit, m: audit.update(turn_outcome="rejected"),
        lambda r, audit, m: audit.update(planning_limit={"kind": "physically_infeasible"}),
        lambda r, audit, m: audit.pop("upstream_risk"),
        lambda r, audit, m: audit.pop("constraint_facts"),
        lambda r, audit, m: audit.pop("daily_budget_rmb"),
        lambda r, audit, m: audit["upstream_risk"]["sources"].append({"artifact_id": "stale"}),
        lambda r, audit, m: audit.update(data_versions={"foods": "old"}),
        lambda r, audit, m: audit.update(unresolved_constraints=["未核对"]),
        lambda r, audit, m: audit["upstream_risk"]["excluded"].append("tofu"),
        lambda r, audit, m: setattr(m, "scene", "unknown"),
        lambda r, audit, m: setattr(m, "meal_slot", "breakfast"),
        lambda r, audit, m: setattr(m, "date", DAYS[0]),
        lambda r, audit, m: setattr(m, "meal_kind", "external"),
        lambda r, audit, m: setattr(m, "cost_rmb", 0),
        lambda r, audit, m: setattr(m, "meal_kcal", 0),
        lambda r, audit, m: m.components.clear(),
        lambda r, audit, m: m.components[0].update(food_id="bad"),
        lambda r, audit, m: m.components[0].update(grams=True),
        lambda r, audit, m: m.components[0].update(grams=float("nan")),
        lambda r, audit, m: m.components[0].update(grams=3001),
        lambda r, audit, m: m.components[0].update(grams=120),
        lambda r, audit, m: m.components[0].update(grams=80.000001),
        lambda r, audit, m: audit["changed_meals"][-1]["after"]["components"][0].update(grams=95),
        lambda r, audit, m: m.components[0].update(basis="自报的说明"),
        lambda r, audit, m: m.nutrition.update(protein_g=0),
        lambda r, audit, m: m.nutrition["source_ids"].clear(),
        lambda r, audit, m: m.foods.append("文字里的伪造食材100克"),
        lambda r, audit, m: setattr(r.evidences[-1], "snippet", json.dumps({"coverage": audit["coverage"]})),
        lambda r, audit, m: setattr(r.evidences[-1], "source_ref", "prior.nutrition_delivery"),
        lambda r, audit, m: setattr(r.evidences[0], "verification_status", "INVALID"),
        lambda r, audit, m: r.evidences.clear(),
        lambda r, audit, m: r.judgments.clear(),
    ):
        copy = first.model_copy(deep=True)
        result = _nutrition(copy) if group else copy
        menu = result.structured_artifact
        corrupt(result, menu.planning_audit, menu.daily_plans[DAYS[-1]].meals[-1])
        assert prepare_meals(copy) == [], corrupt


def test_agreeing_change_receipt_and_meal_cannot_replace_a_catalog_check(team):
    # 公开名称、宏量汇总和价格都未涉及钠。单独改掉该字段，必须由目录复算拦住。
    first = _initial(team)
    menu = _nutrition(first).structured_artifact
    menu.daily_plans[DAYS[0]].meals[0].nutrition["sodium_mg"] = 0
    menu.planning_audit["changed_meals"][0]["after"]["nutrition"]["sodium_mg"] = 0
    assert first.final_plan.meal_plan is not None and prepare_meals(first) == []


def test_missing_catalog_does_not_break_delivery(team, monkeypatch):
    first = _initial(team)

    def unavailable():
        raise FileNotFoundError

    monkeypatch.setattr(catalog, "load_foods", unavailable)
    assert prepare_meals(first) == []


@pytest.fixture
def workspace(api, monkeypatch):
    # api 夹具在导入真实应用之前停用本地凭据加载。所有请求走进程内 ASGI，模型只回放指令。
    model = OfflineClient()
    manager = ModelCallManager(model, max_retries=0, extract_profile=True)
    service = EngineService(model_manager=manager, runner=InlineRunner(), clock=lambda: START)

    def denied(*_args, **_kwargs):
        pytest.fail("离线测试禁止联网")

    # Windows 的事件循环自身需要 socketpair，进入 TestClient 后再拦截业务连接。
    with TestClient(api.create_app(service)) as http, monkeypatch.context() as guard:
        guard.setattr(socket, "create_connection", denied)
        guard.setattr(socket.socket, "connect", denied)
        yield http, service, model


def _mixed_week():
    week = _week(external=True)
    for meal in week["arguments"]["meals"]:
        if meal["meal_slot"] == "lunch":
            meal["scene"] = "canteen"
    return week


def _check_home_rows(rows, *, changed=False):
    expected = [(day, index) for day in DAYS for index in (0, 1, 2)
                if (index != 1 or changed and day == DAYS[3]) and (day, index) != (DAYS[1], 2)]
    assert [(item["date"], item["meal_index"]) for item in rows] == expected
    if changed:
        lunch, = [row for row in rows if row["meal_slot"] == "lunch"]
        rice = lunch["ingredients"][0]
        assert rice["food_id"] == "rice" and rice["grams"] == 112
        assert rice["basis"] == catalog.preparation_note(catalog.load_foods()["rice"])


def test_turn_and_receipt_reproject_only_the_latest_verified_version(workspace, monkeypatch):
    http, _, model = workspace
    base = "/api/experts/nutritionist"
    first, second, rejected = [str(uuid4()) for _ in range(3)]
    model.facts = [dict(path="offer_reply", value="accept", quote=FIRST, confidence=1)]
    model.nutrition = [_mixed_week(), "已复算。", _edit(grams=112), "已修改。"]
    posted = _private(http.post(base + "/turn", json={"turn_id": first, "profile": {"raw_text": FIRST}})).json()
    thread = posted["thread_id"]
    _check_home_rows(posted["result"]["meal_preparation"])

    def receipt(turn, status=200):
        body = {"thread_id": thread, "turn_id": turn}
        return _private(http.post(base + "/turns/receipt", json=body), status).json()

    assert receipt(first) == posted
    model.facts = [dict(path="offer_reply", value="accept", quote=EDIT, confidence=1)]
    edit = {"turn_id": second, "thread_id": thread, "profile": {"raw_text": EDIT}}
    updated = _private(http.post(base + "/turn", json=edit)).json()
    assert updated["result"]["artifact_version"] == 2
    assert updated["result"]["revised_from"] == posted["result"]["artifact_id"]
    _check_home_rows(updated["result"]["meal_preparation"], changed=True)
    calls = len(model.requests), len(model.extracts)
    assert receipt(second) == updated
    assert _private(http.post(base + "/turn", json=edit)).json() == updated
    assert "meal_preparation" not in str(receipt(first, 409))
    assert receipt(str(uuid4())) is None
    # 临时无法复算时，即便原回执已展示过，也不能从缓存中泄露上次的投影。
    with monkeypatch.context() as stale:
        stale.setattr(catalog, "data_versions", lambda: {"foods": "old"})
        bare = receipt(second)["result"]
        assert bare == {k: v for k, v in updated["result"].items() if k != "meal_preparation"}
    assert receipt(second) == updated and calls == (len(model.requests), len(model.extracts))
    assert "meal_preparation" not in str(model.requests)
    # 即使接待误报允许，旧原话也不能批准本轮修改。
    model.facts = [dict(path="offer_reply", value="accept", quote="只解释。", confidence=1)]
    model.nutrition = [_edit(quote=FIRST, grams=150), "未获授权。"]
    body = {"turn_id": rejected, "thread_id": thread, "profile": {"raw_text": "只解释。"}}
    refused = _private(http.post(base + "/turn", json=body)).json()
    assert refused["result"]["structured_artifact"]["planning_audit"]["turn_outcome"] == "rejected"
    assert "meal_preparation" not in refused["result"] and receipt(rejected) == refused
    assert "meal_preparation" not in str(receipt(second, 409))


def test_snapshot_adds_rows_only_to_the_verified_http_copy(workspace, monkeypatch):
    http, service, model = workspace
    model.nutrition = [_mixed_week(), "已复算。"]
    request = {"profile": {"raw_text": FIRST, "daily_budget_rmb": 42}}
    first = _private(http.post("/api/chat/start", json=request)).json()["session_id"]

    def snapshot(key):
        return _private(http.get(f"/api/chat/{key}/snapshot")).json()

    def check_version(key, changed):
        original = service.get_trace(key)
        raw = original.model_dump(mode="json")
        assert "meal_preparation" not in raw and raw["final_plan"]["meal_plan"]
        payload = snapshot(key)
        _check_home_rows(payload.pop("meal_preparation"), changed=changed)
        assert payload == raw and service.get_trace(key) == original

    check_version(first, False)
    model.nutrition = [_edit(grams=112), "已修改。"]
    follow = _private(http.post(f"/api/chat/{first}/follow-up", json={"text": EDIT})).json()
    latest = follow["session_id"]
    assert latest != first
    check_version(latest, True)
    check_version(first, False)
    damaged = service.get_trace(latest)
    damaged.final_plan.adopted_judgment_ids.clear()
    with monkeypatch.context() as missing:
        missing.setattr(service, "get_trace", lambda _key: damaged)
        assert "meal_preparation" not in snapshot(latest)
    check_version(latest, True)
    request = {"text": "每天餐费改成0元"}
    denied = _private(http.post(f"/api/chat/{latest}/follow-up", json=request)).json()
    blocked = snapshot(denied["session_id"])
    assert blocked["final_plan"]["meal_plan"] is None and "meal_preparation" not in blocked
    assert "meal_preparation" not in str(model.requests)
