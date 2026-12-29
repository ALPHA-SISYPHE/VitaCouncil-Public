"""营养 3.0 离线开发断言。输入是工具协议夹具和核账样例，不代表真实用户或模型表现。"""
from copy import deepcopy
import json
import socket

import pytest

from agents import live_nutrition as n
from api.meal_prep import prepare_meals
from core.artifacts import ArtifactSlot, artifact_scope
from core.model_client import install_manager
from core.schemas import BlackboardContext, ExpertId, UserHealthProfile
from core.verification import _delivery_recheck
from eval.trace_audit import audit_snapshot
from tests.test_live_nutrition import collaboration_plan, revision_args, revision_context, revise
from tests.test_live_runtime import NativeCompletion, NativeSyntheticManager, native_call
from tests.test_team_continuity import team, _command, _follow, _nutrition, _trace
from tests.test_v2_meal_period import START, TOOL, command, invoke, part
from tools.nutrition_delivery import matches_amount
from tools.nutrition_tools import calculate_components


REVISION = "apply_scoped_meal_revision"
BASE = "单餐协议核验"
PORTIONS = [part("cooked_rice", 150), part("egg", 100), part("tomato", 150),
            part("bok_choy", 150), part("oil", 8)]
STORE = [part("bread", 90), part("boiled_egg", 50), part("milk", 200)]
PHO = [part("rice_noodles", 230), part("cooked_beef", 90), part("beef_broth", 300),
       part("oil", 5), part("bean_sprouts", 75)]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def stop(*args, **kwargs):
        pytest.fail("营养协议核验禁止访问网络")
    monkeypatch.setattr(socket, "create_connection", stop)
    monkeypatch.setattr(socket.socket, "connect", stop)


def _profile(text=BASE, **kw):
    return UserHealthProfile(raw_text=text, plan_start_date=START, plan_days=1, **kw)


def _meal(scene="canteen", components=PORTIONS, slot="dinner", **kw):
    meal = dict(date=START, meal_slot=slot, scene=scene, **kw)
    if components is not None:
        meal["components"] = deepcopy(components)
    return meal


def _single(text=BASE, meal=None, **kw):
    return dict(scope="single_meal", authorization_quote=text, meals=[meal or _meal()], **kw)


def _calc(args, *, profile=None, ctx=None, menu=None, tool=TOOL):
    p = profile or _profile(args["authorization_quote"])
    return n.execute_tool(tool, args, p, menu or n._empty_artifact(p), blackboard_context=ctx)


def _team(team, args, **kwargs):
    service, client = team
    text = args["authorization_quote"]
    client.facts = [dict(path="team_scope", value=["nutritionist"], quote=text, confidence=1)]
    client.nutrition = [_command(TOOL, **args), "核验。"]
    trace = _trace(service, service.start_chat(_profile(text, **kwargs)))
    assert trace.final_plan.meal_plan, (_nutrition(trace).chat_message, _nutrition(trace).structured_artifact.planning_audit["tool_trace"])
    return trace


def _audit(trace, **kw):
    result = audit_snapshot(trace, **kw)
    assert result["audit"]["passed"], result["audit"]["failures"]
    return result["nutrition_audit"]


@pytest.mark.parametrize("scene,parts,keyword,how", [
    ("canteen", PORTIONS, "番茄炒蛋一份", "窗口"),
    ("takeaway", PHO, "一碗", "备注"),
    ("home", PORTIONS, "米饭一小碗", "熟饭"),
    ("convenience", STORE, "水煮蛋一个", "包装"),
])
def test_scenes_have_real_orders_and_portions(scene, parts, keyword, how):
    args = _single(meal=_meal(scene, parts), quick_receipt=True)
    result, client = invoke(_profile(), [_command(TOOL, **args)])
    day = result.structured_artifact.daily_plans[START]
    meal = day.meals[0]
    assert len(client.requests) == 1 and keyword in result.chat_message and how in result.chat_message
    assert meal.serving["order"] in result.chat_message and meal.serving["sources"][0]["url"].startswith("https://")
    assert all(row["source_code"] and row["basis"] for row in meal.serving["ingredients"])
    assert day.budget_passed is meal.budget_rmb is day.daily_budget_rmb is None
    assert meal.cost_rmb == calculate_components(parts, scene)["cost_rmb"]
    assert meal.meal_kcal == calculate_components(parts, scene)["energy_kcal"]
    assert _delivery_recheck(_profile(), result, None, None)
    if scene == "home":
        assert meal.serving["minutes"] and "150克" in result.chat_message and prepare_meals(result)
    else:
        assert not prepare_meals(result)


@pytest.mark.parametrize("fail", [False, True])
def test_native_receipt_only_after_complete_success(monkeypatch, fail):
    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1")
    args = _single(meal=_meal("convenience", STORE), quick_receipt=True)
    calls = [native_call("meal", TOOL, json.dumps(args, ensure_ascii=False))]
    if fail:
        calls.insert(0, native_call("invalid", "lookup_food_facts", "{}"))
    manager = NativeSyntheticManager([NativeCompletion(tool_calls=calls), NativeCompletion("已复核。")])
    slot = ArtifactSlot(ExpertId.NUTRITIONIST, "nutritionist_single_native_v1", 1, None)
    with install_manager(manager), artifact_scope(slot):
        result = n.Nutritionist().run(_profile(), BlackboardContext())
    assert manager.native_calls == 1 + int(fail)
    assert ("水煮蛋" in result.chat_message) is not fail


def test_quick_receipt_never_shortcuts_safety_alert(monkeypatch):
    args = _single(quick_receipt=True)
    monkeypatch.setattr(n, "safety_alerts", lambda *_: ["fixture_alert"])
    response, client = invoke(_profile(), [_command(TOOL, **args), "安全核验。"])
    assert len(client.requests) == 2 and "安全核验" in response.chat_message


def test_ask_only_exposes_no_menu_write_and_takes_one_text_turn():
    context = BlackboardContext(round_index=1, memory_hints={"team_assignment": {"ask_only": True}})
    assert not {TOOL, REVISION, "declare_nutrition_intent"} & {t["name"] for t in n.tool_definitions(context)}
    response, client = invoke(_profile(), ["答疑。"], context)
    assert len(client.requests) == 1 and response.chat_message == "答疑。"
    assert not response.structured_artifact.daily_plans[START].meals
    assert response.structured_artifact.planning_audit["turn_outcome"] == "answer_only"


def test_home_single_uses_remaining_stock_and_does_not_quote_a_checkout_price():
    stock = [part("tomato", 80), part("egg", 100)]
    args = _single(meal=_meal("home", stock, preparation="soup"), inventory=stock, quick_receipt=True)
    result, client = invoke(_profile(), [_command(TOOL, **args)])
    audit = result.structured_artifact.planning_audit
    assert len(client.requests) == 1 and audit["delivery_verified"]
    assert audit["period_summary"]["remaining_inventory_g"] == {"tomato": 0, "egg": 0}
    assert "现有食材够用" in result.chat_message and "食材估值" in result.chat_message
    assert "不用另买" in result.chat_message and "没有鸡蛋" not in result.chat_message
    ingredients = result.structured_artifact.daily_plans[START].meals[0].serving["ingredients"]
    assert [(p["food_id"], p["from_stock"]) for p in ingredients] == [("tomato", True), ("egg", True)]
    over = deepcopy(args)
    over["inventory"][1]["grams"] = 50
    rejected, _ = _calc(over)
    assert rejected["status"] == "needs_revision"
    with pytest.raises(ValueError, match="合并克数"):
        _calc(dict(args, inventory=stock + [stock[0]]))
    with pytest.raises(ValueError, match="居家"):
        _calc(dict(args, meals=[_meal()]))


def test_food_units_and_grab_and_go_substitution_are_realistic():
    def portion(grams):
        _, p = _calc(_single(meal=_meal(components=[part("cooked_rice", grams), *PORTIONS[1:]])))
        return p.daily_plans[START].meals[0].serving["order"]
    assert "四分之三小碗" in portion(110)
    assert "三分之一小碗" in portion(55)
    assert "米饭半小碗" in portion(75)
    _, plan = _calc(_single(meal=_meal("convenience", [
        part("boiled_egg", 100), part("milk", 250), part("banana", 100)])))
    alternative = plan.daily_plans[START].meals[0].serving["alternative"]
    assert alternative and "鹰嘴豆" not in alternative and "替换后" in alternative


def test_read_only_numbers_are_bound_to_successful_tool_results_without_extra_round_trips():
    ctx = BlackboardContext(round_index=1, memory_hints={"team_assignment": {"ask_only": True}})
    text = "只读咨询核验，预算十四元。"
    p = _profile(text)
    trial = _command("validate_nutrition_constraints", **_meal("convenience", STORE), constraints=[])
    proof = calculate_components(STORE, "convenience")
    answer = (f"按预算 14 元挑选。估计 {proof['cost_rmb']} 元，"
              f"约 {round(proof['energy_kcal'])} kcal，蛋白质约 {round(proof['protein_g'])} 克。")
    result, client = invoke(p, [trial, answer], ctx)
    assert len(client.requests) == 2 and result.chat_message == answer
    audit = result.structured_artifact.planning_audit
    assert audit["turn_outcome"] == "answer_only" and not audit["delivery_verified"]
    assert audit["consultation_check"]["verified_numbers"] == 3 and not audit["consultation_check"]["omitted_fields"]
    trial_row, = audit["trial_estimates"]
    assert trial_row["cost_rmb"] == proof["cost_rmb"] and trial_row["energy_kcal"] == proof["energy_kcal"]
    assert [i["grams"] for i in trial_row["ingredients"]] == [90, 50, 200]
    assert all(i["code"] and i["basis"] and i["name"] for i in trial_row["ingredients"])
    assert not result.judgments and not result.evidences
    forged = "看配料表再决定。只花 3.36 元。热量 927 千卡。蛋白质 51 克。"
    result, client = invoke(p, [trial, forged], ctx)
    assert len(client.requests) == 2 and "看配料表" in result.chat_message
    assert not any(v in result.chat_message for v in ["3.36", "927", "51"])
    assert result.structured_artifact.planning_audit["consultation_check"]["omitted_fields"] == [
        "cost_rmb", "energy_kcal", "protein_g"]
    response, client = invoke(p, ["建议对照 100 克的标签。含 32g 蛋白质，预计 16 元。"], ctx)
    assert len(client.requests) == 1 and "100 克" in response.chat_message and "16 元" not in response.chat_message
    assert "32g" not in response.chat_message


@pytest.mark.parametrize("quote,amount,valid", [
    ("花了二十三元", 23, True), ("支付了十一点八元", 11.8, True), ("付了 0 元", 0, True),
    ("花了￥6.25", 6.25, True), ("花了 27 元，另付 3 元", 3, False),
    ("预算 18 元", 18, False), ("18 元以内", 18, False), ("用了 8 克", 8, False),
    ("花了18.80元", 18, False), ("花了 30 分钟", 30, False), ("花了 6.888元", 6.89, False),
])
def test_payment_checks_money_and_one_transaction(quote, amount, valid):
    assert matches_amount(quote, amount, payment=True) is valid


@pytest.mark.parametrize("quote,amount", [
    ("实付二十六块五", 26.5), ("付了14块8毛", 14.8), ("刚付二十二元三角五分。", 22.35),
    ("花了 8 元 5 分", 8.05), ("十块二毛五", 10.25), ("实付一百零三块二", 103.2),
    ("这餐十八块两个人吃", 18), ("花了12元一份", 12),
])
def test_colloquial_cost_uses_the_whole_price(quote, amount):
    assert matches_amount(quote, amount, payment=True)
    assert not matches_amount(quote, amount + 1, payment=True)
    if int(amount) != amount:
        assert not matches_amount(quote, int(amount), payment=True)


def test_full_quote_includes_fen_for_daily_and_actual():
    from core.profile_extract import budget_quote
    from tools.nutrition_delivery import payment_evidence
    text = "每天预算三十一块五，实付二十八块三毛四。"
    assert budget_quote("每天预算三十一块五", 31.5, text)
    assert not budget_quote("每天预算三十一块", 31, text)
    assert not matches_amount("预算三十一块五", 31.5, payment=True)
    assert not matches_amount("二十块五以内", 20.5, payment=True)
    for quote, n in [("实付二十八块", 28), ("八块三毛四", 8.34), ("实付二十八块三毛", 28.3)]:
        with pytest.raises(ValueError, match="实付金额"):
            payment_evidence(dict(quote=quote, amount_rmb=n), [text])


def test_actual_keeps_dish_and_rechecks_components_when_soup_not_eaten():
    text = "一份越南牛肉河粉。"
    raw = "已经吃了。实付二十七块五，汤没喝，粉一半，肉都吃完了。"
    portions = [part("rice_noodles", 300), *PHO[1:]]
    _, plan = _calc(_single(text, _meal("takeaway", portions, dish_name="越南牛肉河粉", preparation="soup")))
    old = plan.daily_plans[START].meals[0]
    assert "一碗半" not in old.serving["order"] and "一碗" in old.serving["order"]
    request = dict(date=START, meal_slot="dinner", authorization_quote=raw,
                   actual=dict(quote="实付二十七块五", amount_rmb=27.5),
                   portion_changes=[dict(food_id="rice_noodles", fraction=.5), dict(food_id="beef_broth", fraction=0)])
    _, revised = _calc(request, profile=_profile(raw), menu=plan, tool=REVISION)
    day = revised.daily_plans[START]
    dinner = day.meals[0]
    assert "越南牛肉河粉" in dinner.serving["order"] and "150 克" in dinner.serving["order"]
    assert "只要" not in dinner.serving["order"]
    assert day.total_cost_rmb == day.actual_spend_rmb == dinner.cost_rmb == 27.5
    assert dinner.recorded and dinner.components == [part("rice_noodles", 150), PHO[1], *PHO[3:]]
    assert old.components == portions and old.meal_kcal > dinner.meal_kcal
    no_beef = dict(request, portion_changes=[dict(food_id="cooked_beef", fraction=0)])
    _, changed = _calc(no_beef, profile=_profile(raw), menu=plan, tool=REVISION)
    assert "dish_name" not in changed.daily_plans[START].meals[0].recipe


def test_single_limit_does_not_create_daily_budget_or_carry_to_other_slot(team):
    text = "单餐核验，早餐十五元以内。"
    cap = dict(kind="budget", meal_slot="breakfast", quote="十五元以内", hard_budget_rmb=15)
    row = _meal("convenience", STORE, slot="breakfast")
    trace = _team(team, _single(text, row, constraints=[cap], quick_receipt=True))
    day = trace.final_plan.meal_plan.daily_plans[START]
    assert day.daily_budget_rmb is day.budget_passed is day.remaining_budget_rmb is None
    assert day.meals[0].budget_rmb == 15 and day.meals[0].budget_passed
    assert _audit(trace)["period_summary"]["budget_passed"] is None
    text += "第二天早餐十二元以内。"
    args = command(["breakfast", "lunch"], constraints=[cap, dict(cap, date="2027-01-02", hard_budget_rmb=12, quote="十二元以内")],
                   authorization_quote=text)
    _, menu = _calc(args, profile=UserHealthProfile(raw_text=text, plan_start_date=START, plan_days=2))
    assert [[m.budget_rmb for m in d.meals] for d in menu.daily_plans.values()] == [[15, None], [12, None]]


def test_unaffordable_or_unsupported_item_does_not_turn_into_success():
    text = "单餐上限一元"
    cap = dict(kind="budget", meal_slot="dinner", hard_budget_rmb=1, quote=text)
    args = _single(text, _meal("convenience", STORE), constraints=[cap], quick_receipt=True)
    result, menu = _calc(args)
    assert result["status"] == "needs_revision" and not menu.planning_audit["delivery_verified"]
    assert result["constraint_violations"][0]["kind"] == "meal_budget_exceeded"
    with pytest.raises(ValueError, match="unavailable"):
        _calc(_single(text, _meal("convenience", [part("rice", 80)])))
    cap["hard_budget_rmb"] = 100
    with pytest.raises(ValueError, match="金额"):
        _calc(args)


def test_combined_paid_then_record_and_correct_without_charging_twice(team):
    text = "核验，早午餐已经花了二十三元。"
    paid = dict(date=START, meal_slots=["breakfast", "lunch"], quote="早午餐已经花了二十三元", amount_rmb=23)
    first = _team(team, _single(text, prior_spend=[paid]), daily_budget_rmb=40)
    report = _audit(first)
    dinner = first.final_plan.meal_plan.daily_plans[START].meals[0]
    assert report["period_summary"]["total_cost_rmb"] == 23 + dinner.cost_rmb
    assert report["period_summary"]["budget_passed"] is True
    assert "quote" not in first.final_plan.meal_plan.daily_plans[START].payment_groups[0]
    follow = "补记晚餐实付十元。"
    step = _command(REVISION, authorization_quote=follow, **_meal(components=None),
                    actual=dict(quote="晚餐实付十元", amount_rmb=10))
    child = _follow(team, first, follow, step)
    assert child.final_plan.meal_plan, _nutrition(child).chat_message
    ledger = child.final_plan.meal_plan.daily_plans[START]
    assert ledger.actual_spend_rmb == ledger.total_cost_rmb == 33
    assert ledger.remaining_budget_rmb == 7
    _audit(child, parent_snapshot=first)
    fix = "更正实吃饭量为原来一半。"
    step = _command(REVISION, authorization_quote=fix, **_meal(components=None),
                    actual=dict(quote=fix), portion_changes=[dict(food_id="cooked_rice", fraction=.5)])
    third = _follow(team, child, fix, step)
    assert third.final_plan.meal_plan, _nutrition(third).chat_message
    ledger = third.final_plan.meal_plan.daily_plans[START]
    assert ledger.actual_spend_rmb == ledger.total_cost_rmb == 33
    assert ledger.meals[0].meal_kcal < dinner.meal_kcal
    assert "米饭半小碗" in ledger.meals[0].serving["order"]
    _audit(third, parent_snapshot=child)


def test_group_payment_unknown_and_wrong_amounts(team):
    text = "早午餐合计花了23元"
    row = dict(date=START, meal_slots=["breakfast", "lunch"], quote=text, amount_rmb=23)
    args = _single(text, _meal("external", None, meal_kind="external"), prior_spend=[row])
    first = _team(team, args, daily_budget_rmb=40)
    day = first.final_plan.meal_plan.daily_plans[START]
    assert day.total_cost_rmb is day.budget_passed is None
    assert day.actual_spend_rmb == day.known_cost_subtotal_rmb == 23 and day.remaining_budget_rmb == 17
    _audit(first)
    for positions in ([row, row], [dict(row, amount_rmb=23.1)], [dict(row, quote="旧记录花了23元")]):
        with pytest.raises(ValueError):
            _calc(dict(args, prior_spend=positions))
    with pytest.raises(ValueError, match="合计实付"):
        _calc(dict(args, meals=[_meal(slot="lunch")]))


@pytest.mark.parametrize("known", [True, False])
def test_recorded_mixed_dish_keeps_basis_and_optional_price(team, known):
    text = "核验已吃越南牛肉河粉，实付二十六元。"
    payment = dict(quote="已吃越南牛肉河粉")
    if known:
        payment = dict(quote="实付二十六元", amount_rmb=26)
    args = _single(text, _meal("banquet", PHO, dish_name="越南牛肉河粉", actual=payment))
    trace = _team(team, args)
    _audit(trace)
    meal = trace.final_plan.meal_plan.daily_plans[START].meals[0]
    assert meal.recorded and meal.cost_rmb == payment.get("amount_rmb")
    assert meal.price_type == ("user_reported" if known else "unknown")
    # 米粉与牛肉按熟重，绿豆芽按生重，查表每 100 克各为 108、162、30 千卡。
    assert meal.meal_kcal == round(2.3 * 108 + .9 * 162 + 3 * 13 + .05 * 884 + .75 * 30, 2)
    assert "越南牛肉河粉" in meal.serving["order"]
    trace_row = _nutrition(trace).structured_artifact.planning_audit["tool_trace"][0]["result"]["meals"][0]
    assert "SR28" in trace_row["composition_source"] and len(trace_row["ingredients"]) == 5
    assert sum(i["energy_kcal"] for i in trace_row["ingredients"]) == pytest.approx(meal.meal_kcal, abs=.01)
    assert "场景估价" not in str(meal.foods) and not prepare_meals(trace)
    assert all("历史" not in s["support"] for s in meal.serving["sources"])
    with pytest.raises(ValueError, match="菜名与成分"):
        _calc(_single(text, _meal("banquet", [part("rice_noodles", 230)], dish_name="越南牛肉河粉", actual=payment)))


@pytest.mark.parametrize("slot,amount", [("breakfast", 0), ("dinner", 41)])
def test_unknown_food_can_have_a_real_price_but_no_nutrients(team, slot, amount):
    text = f"每日餐费40元。实付{amount}元。"
    capture = dict(quote=f"实付{amount}元", amount_rmb=amount)
    meal = _meal("external", None, slot, meal_kind="external", actual=capture)
    args = _single(text, meal, constraints=[dict(kind="budget", quote="每日餐费40元", hard_budget_rmb=40)])
    trace = _team(team, args)
    day = trace.final_plan.meal_plan.daily_plans[START]
    assert day.total_intake_kcal is day.meals[0].meal_kcal is None
    assert day.total_cost_rmb == amount and day.actual_spend_rmb == amount
    assert day.budget_passed is (False if amount > 40 else None)
    assert "草案未达标" not in _nutrition(trace).chat_message
    _audit(trace)
    source = _nutrition(trace).model_copy(deep=True)
    source.structured_artifact.daily_plans[START].meals[0].nutrition["protein_g"] = 1.0
    assert not _delivery_recheck(trace.profile, source, None, None)


def test_actual_requires_own_quote_and_keeps_no_unsupported_price():
    text = "晚餐实付17元。预算是20元。"
    for payment in (dict(quote="实付17元", amount_rmb=7), dict(quote="早餐实付17元", amount_rmb=17),
                    dict(quote="预算是20元", amount_rmb=20), dict(quote=text, estimated_cost_rmb=17)):
        with pytest.raises(ValueError):
            _calc(_single(text, _meal(actual=payment)))
    actual = dict(quote="实付17元", amount_rmb=17)
    _, plan = _calc(_single(text, _meal(actual=actual)))
    meal = plan.daily_plans[START].meals[0]
    with pytest.raises(ValueError):
        _calc(_single(text), menu=plan)
    assert meal.cost_rmb == 17 and meal.recorded


def test_same_payment_quote_cannot_be_charged_to_two_different_meals():
    text = "实付十五元"
    actual = dict(quote=text, amount_rmb=15)
    args = dict(scope="single_day", authorization_quote=text, meals=[
        _meal("external", None, slot, meal_kind="external", actual=actual) for slot in ("breakfast", "lunch")])
    with pytest.raises(ValueError, match="同一笔实付"):
        _calc(args)


def test_external_with_no_price_does_not_create_a_zero_receipt():
    args = _single(meal=_meal("external", None, meal_kind="external"))
    _, menu = _calc(args, profile=_profile(daily_budget_rmb=40))
    day = menu.daily_plans[START]
    assert day.known_cost_subtotal_rmb is day.total_cost_rmb is day.remaining_budget_rmb is None
    assert menu.planning_audit["period_summary"]["known_cost_subtotal_rmb"] is None


@pytest.mark.parametrize("change", [
    [{"food_id": "egg", "fraction": -1}], [{"food_id": "egg", "grams": True}],
    [{"food_id": "egg", "grams": 30, "fraction": 1}], [{"food_id": "egg", "replace_with": "tomato"}],
    [{"food_id": "milk", "fraction": .5}], [{"food_id": "egg", "grams": 1}, {"food_id": "egg", "grams": 2}],
    [{"food_id": p["food_id"], "grams": 0} for p in PORTIONS],
])
def test_portion_edits_reject_invalid_changes_atomically(change):
    _, plan = _calc(_single())
    before = plan.model_dump_json()
    revision = dict(authorization_quote=BASE, **_meal(components=None), portion_changes=change)
    with pytest.raises(ValueError):
        _calc(revision, menu=plan, tool=REVISION)
    assert plan.model_dump_json() == before


def test_partial_update_preserves_other_day_ingredients_and_allergies():
    p = UserHealthProfile(raw_text=BASE, plan_start_date=START, plan_days=2)
    meals = [_meal("home"), dict(_meal("home"), date="2027-01-02")]
    diet = dict(kind="avoid", food_ids=["beef"], quote=BASE)
    args = dict(scope="period", meal_slots=["dinner"], meals=meals, constraints=[diet], authorization_quote=BASE)
    _, menu = _calc(args, profile=p)
    revision = dict(authorization_quote=BASE, **_meal("home", components=None), portion_changes=[
        dict(food_id="cooked_rice", fraction=.5), dict(food_id="tomato", grams=0),
        dict(food_id="egg", grams=120, replace_with="tofu")])
    receipt, candidate = _calc(revision, menu=menu, profile=p, tool=REVISION)
    assert receipt["changed_dates"] == [START] and receipt["status"] == "calculated"
    assert candidate.daily_plans["2027-01-02"] == menu.daily_plans["2027-01-02"]
    assert candidate.daily_plans[START].meals[0].components == [
        part("cooked_rice", 75), part("tofu", 120), part("bok_choy", 150), part("oil", 8)]
    for malformed in (dict(revision, scene="canteen"), dict(revision, components=PORTIONS),
                      dict(revision, portion_changes=[dict(food_id="egg", replace_with="cooked_beef")])):
        with pytest.raises(ValueError):
            _calc(malformed, menu=menu, profile=p, tool=REVISION)


@pytest.mark.parametrize("kind,food", [("avoid", "boiled_egg"), ("allergy", "boiled_egg"), ("allergy", "wonton_wrapper")])
def test_same_ingredient_and_derivatives_cannot_bypass_exclusion(kind, food):
    text = "鸡蛋类限制核验"
    fact = dict(kind=kind, food_ids=["egg"], quote=text)
    with pytest.raises(ValueError, match="active food constraints"):
        _calc(_single(text, _meal("home", [part(food, 80)]), constraints=[fact]))


def _ctx(state="active", subject="self", kind="allergy", *, certainty="confirmed"):
    row = dict(id="note1", subject=subject, state=state, kind=kind, certainty=certainty, quote="鸡蛋过敏", recorded_on=START)
    return BlackboardContext(memory_hints={"personal_context": [row], "expert_thread": True})


def test_projected_restrictions_need_binding_and_do_not_revive_withdrawn_ids():
    ctx = _ctx()
    link = dict(memory_id="note1", food_ids=["egg"])
    excluded = _single(meal=_meal("convenience", STORE), memory_foods=[link])
    with pytest.raises(ValueError, match="active food constraints"):
        _calc(excluded, ctx=ctx)
    with pytest.raises(ValueError, match="编号不一致"):
        _calc(dict(excluded, memory_foods=[dict(link, food_ids=["milk"])]), ctx=ctx)
    allowed = _single(meal=_meal("home", [part("rice", 80), part("tofu", 140)]))
    receipt, _ = _calc(allowed, ctx=ctx)
    assert receipt["status"] == "needs_revision" and receipt["unresolved_constraints"]
    receipt, plan = _calc(dict(allowed, memory_foods=[link]), ctx=ctx)
    assert receipt["status"] == "calculated" and plan.planning_audit["memory_bindings"]
    with pytest.raises(ValueError, match="撤回"):
        _calc(dict(allowed, constraints=[dict(action="retract", constraint_id="memory_note1", quote=BASE)]),
              ctx=ctx, menu=plan)
    for invalid in (_ctx(state="resolved"), _ctx(state="expired"), _ctx(subject="other"), BlackboardContext()):
        assert not n.current_notes(invalid)
        rebuilt = n.bind_menu(plan, invalid)
        assert not rebuilt.planning_audit["memory_bindings"] and not rebuilt.planning_audit["constraint_facts"]
        with pytest.raises(ValueError):
            _calc(excluded, ctx=invalid)
    with pytest.raises(ValueError, match="active food constraints"):
        _calc(excluded, ctx=_ctx("review", certainty="uncertain"))


def test_time_lock_is_visible_and_interactive_revision_cannot_move_it(team):
    args = _single(constraints=[dict(kind="lock", quote=BASE, date=START, meal_slot="dinner")])
    result = _team(team, args)
    assert result.final_plan.meal_plan.daily_plans[START].meals[0].locked
    _audit(result)
    p, plan = collaboration_plan()
    key = min(plan.daily_plans)
    plan.planning_audit["constraint_facts"].append(dict(kind="lock", date=key, meal_slot="dinner",
        constraint_id="time", food_ids=[], source_index=0, quote=p.raw_text, hard_budget_rmb=None))
    n._recalculate_days(plan)
    assert plan.daily_plans[key].meals[2].locked
    ctx = revision_context(plan)
    ctx.memory_hints["team_assignment"] = {"ask_only": False}
    with pytest.raises(ValueError, match="locked"):
        revise(p, plan, ctx)
    ctx.memory_hints.clear()
    ctx.active_conflicts[0].transition = dict(before_min=0, after_min=20, scope="dinner", source="estimate")
    with pytest.raises(ValueError, match="locked"):
        revise(p, plan, ctx)


def test_real_transition_must_fit_after_revision():
    p, plan = collaboration_plan()
    ctx = revision_context(plan)
    ctx.active_conflicts[0].transition = dict(before_min=0, after_min=20, scope="dinner", source="estimate")
    with pytest.raises(ValueError, match="留足"):
        revise(p, plan, ctx)
    outcome, fixed = revise(p, plan, ctx, revision_args(start="17:55", end="18:25"))
    assert outcome["status"] == "revised"
    key = min(plan.daily_plans)
    assert fixed.daily_plans[key].meals[2].end_time == "18:25"
    assert fixed.daily_plans[key].total_cost_rmb == plan.daily_plans[key].total_cost_rmb
    assert fixed.daily_plans[key].meals[2].serving == plan.daily_plans[key].meals[2].serving


@pytest.mark.parametrize("attack", ["price", "ingredient", "actual", "order", "locked", "pending_time", "extra"])
def test_public_meal_integrity_is_replayed(team, attack):
    trace = _team(team, _single())
    _audit(trace)
    meal = trace.final_plan.meal_plan.daily_plans[START].meals[0]
    if attack == "price":
        meal.cost_rmb += .01
    elif attack == "ingredient":
        meal.serving["ingredients"][0]["grams"] += 1
    elif attack == "actual":
        trace.final_plan.meal_plan.daily_plans[START].actual_spend_rmb = 45
    elif attack == "order":
        meal.serving["order"] = "未核实菜名"
    elif attack == "locked":
        meal.locked = True
    elif attack == "pending_time":
        meal.pending_time = "未核实提醒"
    else:
        meal.actual = dict(quote="私有引文")
    assert not audit_snapshot(trace)["audit"]["passed"]


@pytest.mark.parametrize("days", [90, 366])
def test_long_menu_replays_finite_number_of_days_and_correct_spend(days):
    p = UserHealthProfile(raw_text=BASE, plan_start_date=START, plan_days=days, daily_budget_rmb=80)
    receipt, menu = _calc(command(authorization_quote=BASE), profile=p)
    summary = receipt["period_summary"]
    assert summary["period_days"] == days and summary["planned_meals"] == days * 3
    assert all(day.budget_passed and len(day.meals) == 3 for day in menu.daily_plans.values())
    assert summary["total_cost_rmb"] == round(sum(day.total_cost_rmb for day in menu.daily_plans.values()), 2)
    assert len({m.serving["order"] for d in menu.daily_plans.values() for m in d.meals}) >= 6


@pytest.mark.parametrize("quote,amount", [
    ("实付41元", 41), ("早餐已支付8元", 8), ("午饭限额18元", 18), ("每餐15元", 15),
    ("余额20元", 20), ("早午餐合计花了二十三元", 23), ("15元/餐", 15)
])
def test_daily_limit_provenance_excludes_payment_and_slot_prices(quote, amount):
    from core.profile_extract import budget_quote
    daily = "每日餐费40元"
    for sep in ["，", "。", " "]:
        raw = daily + sep + quote
        assert budget_quote(daily, 40, raw)
        assert not budget_quote(quote, amount, raw)
    revised = daily + "，改为36元。"
    assert not budget_quote(daily, 40, revised)
    assert budget_quote("改为36元", 36, revised)


def test_quick_selection_checks_model_supplied_candidates_without_reducing_budget():
    text = "单餐限额十五元，不吃花生。"
    limits = [dict(kind="budget", hard_budget_rmb=15, meal_slot="dinner", quote="限额十五元"),
              dict(kind="avoid", food_ids=["peanut"], quote="不吃花生")]
    first = _meal("convenience", [part("cooked_chicken", 200), part("bagel", 100), part("milk", 250)])
    options = [dict(components=[part("tofu", 100)]), dict(components=[part("peanut", 50)]),
               dict(components=STORE)]
    args = _single(text, first, constraints=limits, alternatives=options, quick_receipt=True)
    response, client = invoke(_profile(text), [_command(TOOL, **args)])
    meal = response.structured_artifact.daily_plans[START].meals[0]
    assert len(client.requests) == 1 and "水煮蛋" in response.chat_message
    assert meal.cost_rmb <= 15 and meal.budget_rmb == 15 and meal.components == STORE
    assert response.structured_artifact.planning_audit["tool_trace"][0]["result"]["selected_candidate"] == 3
    for bad in (dict(args, alternatives=[dict(components=STORE, scene="canteen")]),
                dict(args, meals=[dict(first, actual=dict(quote=text))]),
                dict(args, meals=[dict(first, dish_name="花生")])):
        with pytest.raises(ValueError, match="备选"):
            _calc(bad)


def test_no_match_receipt_never_converts_failure_to_published_success():
    text = "晚餐限额一元"
    limits = [dict(kind="budget", hard_budget_rmb=1, meal_slot="dinner", quote=text)]
    args = _single(text, _meal("convenience", STORE), constraints=limits, quick_receipt=True)
    result, client = invoke(_profile(text), [_command(TOOL, **args), "已完成。", "已完成。"])
    assert len(client.requests) <= 3 and not result.judgments and not result.evidences
    assert "价签" in result.chat_message and "1 元" in result.chat_message and "已完成" not in result.chat_message
    assert not result.structured_artifact.planning_audit["delivery_verified"]


def test_model_may_repair_one_bad_candidate_but_not_an_overwritten_limit():
    text = "本餐十五元"
    limits = [dict(kind="budget", hard_budget_rmb=15, meal_slot="dinner", quote=text)]
    bad = _single(text, _meal("convenience", [part("cooked_chicken", 260), part("bagel", 90)]),
                  constraints=limits, quick_receipt=True)
    repaired = _single(text, _meal("convenience", STORE), quick_receipt=True)
    result, _ = invoke(_profile(text), [_command(TOOL, **bad), _command(TOOL, **repaired), "复核。"])
    meal = result.structured_artifact.daily_plans[START].meals[0]
    assert meal.components == STORE and meal.budget_rmb == 15
    assert result.structured_artifact.planning_audit["delivery_verified"]


def test_replacements_are_concrete_and_respect_price_and_restrictions():
    def option(limit, extra=None):
        text = f"本餐上限{limit}元。" + ("避开豆腐。" if extra else "")
        caps = [dict(kind="budget", quote=f"上限{limit}元", hard_budget_rmb=limit, meal_slot="dinner")]
        receipt, plan = _calc(_single(text, constraints=caps + (extra or [])))
        assert receipt["status"] == "calculated"
        return plan.daily_plans[START].meals[0].serving["alternative"]

    standard = option(8)
    assert "番茄炒豆腐" in standard and "6.11 元" in standard
    assert "番茄炒豆腐" not in option(6)
    # 对照回避豆腐单品，其他配料和预算保持一致。
    assert "豆腐" not in option(8, [dict(kind="avoid", food_ids=["tofu"], quote="避开豆腐")])
    paid = dict(date=START, meal_slots=["breakfast", "lunch"], quote="早午餐支出34元", amount_rmb=34)
    _, plan = _calc(_single(paid["quote"], prior_spend=[paid]), profile=_profile(paid["quote"], daily_budget_rmb=40))
    assert "6.11 元" not in plan.daily_plans[START].meals[0].serving["alternative"]


def test_unlock_requires_explicit_retraction_and_recorded_amount_survives_replanning():
    text = "锁定晚餐。仅此餐解除锁定，米饭减半。"
    fact = dict(kind="lock", constraint_id="fixture-lock", date=START, meal_slot="dinner", quote="锁定晚餐")
    _, menu = _calc(_single(text, constraints=[fact]))
    changes = dict(authorization_quote="米饭减半", **_meal(components=None),
                   portion_changes=[dict(food_id="cooked_rice", fraction=.5)])
    with pytest.raises(ValueError, match="locked"):
        _calc(changes, menu=menu, profile=_profile(text), tool=REVISION)
    changes["constraints"] = [dict(action="retract", constraint_id="fixture-lock", quote="仅此餐解除锁定")]
    _, revised = _calc(changes, menu=menu, profile=_profile(text), tool=REVISION)
    assert not getattr(revised.daily_plans[START].meals[0], "locked", False)
    paid = dict(date=START, meal_slots=["breakfast", "lunch"], quote="早午餐支出23元", amount_rmb=23)
    p = _profile(paid["quote"], daily_budget_rmb=40)
    _, menu = _calc(_single(paid["quote"], prior_spend=[paid]), profile=p)
    _, revised = _calc(dict(scope="period", authorization_quote=paid["quote"], meal_slots=["dinner"],
                             period_days=1, meals=[_meal()]), profile=p, menu=menu)
    assert revised.daily_plans[START].actual_spend_rmb == 23
    assert revised.daily_plans[START].remaining_budget_rmb == 11.22


@pytest.mark.parametrize("clause,amount,valid", [
    ("一天吃饭最多四十二", 42, True), ("每天饭钱控制在 36", 36, True),
    ("每日餐饮不超过三十五", 35, True), ("三餐上限50", 50, True),
    ("一天吃饭最多四次", 4, False), ("一天吃饭最多四十二分钟", 42, False),
    ("一天吃饭最多四十二", 40, False), ("一天交通上限四十二", 42, False),
    ("每天走路最多42公里", 42, False), ("每顿饭钱顶多15", 15, False),
    ("饭钱一天四十", 40, True), ("每天饭钱38", 38, True), ("一天餐费三十五封顶", 35, True),
    ("晚饭钱一天三十", 30, False), ("每天饭钱剩下十块", 10, False),
    ("每日伙食只剩8元", 8, False), ("每天餐费结余6元", 6, False),
    ("饭钱一天四十分钟", 40, False), ("饭钱一天四次", 4, False), ("昨天的饭钱四十", 40, False),
])
def test_daily_bound_with_omitted_currency_needs_food_context_and_correct_unit(clause, amount, valid):
    from core.profile_extract import budget_quote
    assert budget_quote(clause, amount, clause + "，其他条件另议。") is valid


def test_receipt_clause_can_end_in_ascii_period_but_not_part_of_decimal():
    from tools.nutrition_delivery import payment_evidence
    payment = dict(quote="实付18元", amount_rmb=18)
    assert payment_evidence(payment, ["实付18元.给我记一下"]) == payment
    with pytest.raises(ValueError):
        payment_evidence(dict(quote="实付18", amount_rmb=18), ["实付18.5元"])
    with pytest.raises(ValueError):
        payment_evidence(dict(quote="5元", amount_rmb=5), ["实付18.5元"])


@pytest.mark.parametrize("raw,quote,amount,other", [
    ("我想每天 35 块预算一个月瘦 8 斤", "每天 35 块预算", 35, 1),
    ("每天四十元预算两周三餐", "每天四十元预算", 40, 2),
    ("每天四十二元预算三人吃", "每天四十二元预算", 42, 3),
    ("每天预算45元改为三十五块预算一星期", "改为三十五块", 35, 45),
])
def test_daily_budget_followed_by_time_and_quantity(raw, quote, amount, other):
    from core.profile_extract import budget_quote
    assert budget_quote(quote, amount, raw)
    assert not budget_quote(raw, other)


@pytest.mark.parametrize("receipt", [
    {"status": "needs_revision", "meals": [{"date": "2026-12-23"}]},
    {"status": "calculated", "meals": [{}], "daily_targets": [], "daily_costs": [], "changed_meals": []},
])
def test_incomplete_receipt_can_still_explain_the_problem(receipt):
    from agents.live_nutrition import _menu_feedback
    assert _menu_feedback(receipt) is receipt


def test_cross_year_period_with_number_bound_and_busy_evenings_has_auditable_evidence():
    from core.schemas import ScheduleSlot
    text = "每日饮食控制在三十八。跨年七日三餐工具核验。"
    constraints = [dict(kind="budget", quote="每日饮食控制在三十八", hard_budget_rmb=38)]
    profile = UserHealthProfile(raw_text=text, plan_start_date="2026-12-28", plan_days=7, fixed_schedule=[
        ScheduleSlot(day_of_week=day, start_time="18:30", end_time="20:00", is_fixed=True, label="固定安排")
        for day in ("Tue", "Thu")])
    ctx = BlackboardContext(round_index=1, memory_hints={"team_assignment": {"ask_only": False}})
    args = command(authorization_quote=text, constraints=constraints)
    result, _ = invoke(profile, [_command(TOOL, **args), "核验。"], ctx)
    menu = result.structured_artifact
    assert max(menu.daily_plans) == "2027-01-03" and menu.planning_audit["period_summary"]["planned_meals"] == 21
    assert menu.planning_audit["daily_budget_rmb"] == 38
    assert _delivery_recheck(profile, result, None, ctx)


@pytest.mark.parametrize("rewrite", [True, False])
def test_real_food_amount_difference_heads_the_solo_reply(rewrite):
    parts = [part("cooked_rice", 220), part("tofu", 150), part("bok_choy", 200)]
    original = _single(meal=_meal("home", parts))
    first, _ = invoke(_profile(), [_command(TOOL, **original), "首版。"])
    ctx = BlackboardContext(latest_artifacts={ExpertId.NUTRITIONIST: first}, memory_hints={
        "expert_thread": True, "allow_plan_window_change": True,
        "conversation_history": [{"role": "user", "content": BASE}]})
    correction = "仅把已核算熟饭减半，比较能量。"
    value = (dict(components=[part("cooked_rice", 110), *parts[1:]]) if rewrite
             else dict(portion_changes=[dict(food_id="cooked_rice", fraction=.5)]))
    request = _command(REVISION, date=START, meal_slot="dinner", scene="home",
                       authorization_quote=correction, **value)
    response, _ = invoke(_profile(correction), [request, "未经核实的食物类比。"], ctx, 2)
    answer = response.chat_message.partition("\n\n>")[0]
    assert "少了 143 千卡" in answer and "220 克改为 110 克" in answer
    assert "其他食材和份量不变" in answer and "类比" not in answer
    assert response.structured_artifact.daily_plans[START].meals[0].components[1:] == parts[1:]


def test_published_locked_transition_has_one_local_pending_time_and_no_food_revision():
    from tests.test_team_continuity import DAYS, _week
    from tests.test_v3_team import Team, FOOD, MOVE
    from tests.test_v3_activity_calendar import _entry, _request, _fixed, HOME, PLAN, profile

    client = Team()
    text = "核验一周三餐和一次拉伸。第一天晚餐保持不动。"
    client.scope(text, (FOOD, MOVE), coupled=True)
    lock = dict(kind="lock", date=DAYS[0], meal_slot="dinner", quote="第一天晚餐保持不动")
    client.nutrition = [_week(text, constraints=[lock]), "餐单核验。"]
    client.fitness = [_command(PLAN, **_request(_entry("15:00", "轻柔拉伸", 10, DAYS[0]), constraints=HOME)),
                      "活动核验。"]
    service = client.service()
    p = profile(raw_text=text, plan_start_date=DAYS[0], weight_kg=60,
                fixed_schedule=[_fixed("17:00", "18:25", day="Wed", date=DAYS[0])])
    result = _trace(service, service.start_chat(p))
    assert [a.expert_id for a in result.artifacts] == [FOOD, MOVE]
    signal, = result.conflicts
    assert signal.status == "UNRESOLVED" and signal.locked_meal
    days = result.final_plan.meal_plan.daily_plans
    pending = [(k, i) for k, d in days.items() for i, m in enumerate(d.meals) if hasattr(m, "pending_time")]
    assert pending == [(DAYS[0], 2)]
    dinner = days[DAYS[0]].meals[2]
    assert dinner.start_time == "18:30" and dinner.locked and "保留你的约定" in dinner.pending_time
    _audit(result)
    dinner.pending_time = "未核验的时间"
    assert not audit_snapshot(result)["audit"]["passed"]


def test_named_dish_stays_intact_when_a_follow_up_omits_scene_or_records_explicit_catalog():
    text = "越南牛肉河粉。补记原餐实付23元。"
    _, plan = _calc(_single(text, _meal("takeaway", PHO, dish_name="越南牛肉河粉", preparation="soup")))
    update = dict(date=START, meal_slot="dinner", authorization_quote=text)
    for request in (dict(update, portion_changes=[dict(food_id="rice_noodles", fraction=.5)]),
                    dict(update, components=[part("rice_noodles", 115), *PHO[1:]]),
                    dict(update, meal_kind="catalog", actual=dict(quote="实付23元", amount_rmb=23))):
        _, revised = _calc(request, profile=_profile(text), menu=plan, tool=REVISION)
        meal = revised.daily_plans[START].meals[0]
        assert meal.scene == "takeaway" and meal.recipe == plan.daily_plans[START].meals[0].recipe
        if "actual" in request:
            assert meal.cost_rmb == 23 and meal.recorded and meal.components == PHO
        else:
            assert meal.components[0]["grams"] == 115 and meal.components[1:] == PHO[1:]
