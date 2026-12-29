"""已发布的单餐清单和单餐替换试算，工具按原始食材与场景离线重放。"""
from copy import deepcopy
from datetime import date
import json
import re
import socket

import pytest

from core.isolation import isolation_status
from core.group_plan import readback
from core.schemas import BlackboardContext, UserHealthProfile
from tests.test_coordinator import _scope, FOOD, _trace, _receipt, _command
from tests.test_group_discussion_03c import post
from tests.test_v2_meal_period import invoke, n, part
from tests.test_v31_weekday_confirmation import services
from tools.nutrition_consultation import check_consultation
from tools.nutrition_tools import calculate_components


START, NEXT = "2027-03-03", "2027-03-04"
CAP = "每顿不超过25元"
REQUEST = "周三和周四给我排晚餐"
RAW = REQUEST + "，" + CAP + "，点外卖。"
MEALS = [
    dict(date=START, meal_slot="dinner", scene="takeaway", components=[
        part("cooked_rice", 190), part("chicken", 130), part("broccoli", 160), part("oil", 7)]),
    dict(date=NEXT, meal_slot="dinner", scene="takeaway", components=[
        part("cooked_rice", 190), part("tomato", 180), part("egg", 75), part("oil", 8)]),
]
ARGS = dict(scope="period", authorization_quote=REQUEST, meal_slots=["dinner"], meals=MEALS,
            constraints=[dict(kind="budget", hard_budget_rmb=25, quote=CAP, meal_slot="dinner")])


@pytest.fixture(scope="module", autouse=True)
def _offline():
    def deny(*args, **kwargs):
        pytest.fail("咨询重放禁止联网")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", deny)
        patch.setattr(socket, "create_connection", deny)
        yield


@pytest.fixture(scope="module")
def published():
    p = UserHealthProfile(raw_text=RAW, plan_start_date=START, plan_days=2)
    first, _ = invoke(p, [dict(tool="calculate_meal_or_plan", arguments=ARGS), "两餐已核算。"])
    menu = first.structured_artifact
    basis = n.published_meal_basis("origin", p, first, menu, isolation_status([], [], []))
    assert basis["consultation_origin"]
    visible = {key: [dict(time=f"{meal.start_time}–{meal.end_time}", foods=meal.foods,
                          cost_rmb=meal.cost_rmb, meal_kcal=meal.meal_kcal)
                     for meal in day.meals] for key, day in menu.daily_plans.items()}
    ctx = BlackboardContext(memory_hints=dict(
        previous_published_turn={"session_id": "origin", "meals": visible}, follow_up_meal_basis=basis,
        team_assignment={"coordinator": "VitaCouncil", "ask_only": True}, group_dialogue={}))
    p.raw_text = "把两天点什么、花多少钱贴出来，照旧别改。"
    return p, ctx, menu


def _table(menu, *, price_first=True, short=False):
    rows = ["**3月3日–4日晚饭清单**", ""]
    for label, day in zip(("3月3号（周三）", "3月4日（周四）"), menu.daily_plans.values()):
        m, = day.meals
        order = m.serving["order"]
        if short:
            order = re.sub(r"米饭[^，]*（熟饭\s*\d+\s*克）", "配米饭", order)
        price = f"约{m.cost_rmb:.2f}元"
        line = f"- **{label}｜{price}**：{order}。" if price_first else f"{label} 晚餐：{order}，{price}。"
        rows.append(line)
    return "\n".join(rows)


@pytest.mark.parametrize("price_first,short", [(True, True), (True, False), (False, False)])
def test_original_order_and_estimate_can_share_a_row_in_either_order(published, price_first, short):
    p, ctx, menu = deepcopy(published)
    text = _table(menu, price_first=price_first, short=short)
    result, client = invoke(p, [text], ctx)
    audit = result.structured_artifact.planning_audit
    assert len(client.requests) == 1 and result.message_source == "expert"
    assert result.chat_message == text and result.structured_artifact.daily_plans == menu.daily_plans
    receipt = audit["consultation_check"]["published_menu"]
    assert receipt["status"] == "verified" and receipt["covers_all_meals"]
    assert not receipt["daily_costs"] and not receipt["covers_all_daily_costs"]
    assert receipt["daily_budget_rmb"] is receipt["period_total_rmb"] is None
    assert receipt["meals"] == [dict(date=d, meal_slot="dinner", cost_rmb=row.meals[0].cost_rmb)
                                for d, row in menu.daily_plans.items()]


def test_unbacked_detached_payment_reminder_does_not_replace_valid_dated_orders(published):
    p, ctx, menu = deepcopy(published)
    table = _table(menu)
    text = table + "\n\n打包费可能另收，下单前请核对实付每份不超过27元。"
    result, _ = invoke(p, [text], ctx)
    assert result.message_source == "review" and result.chat_message == table
    audit = result.structured_artifact.planning_audit
    assert audit["tool_trace"][-1]["text"] == text
    assert audit["consultation_check"]["omitted_fields"] == ["unverified_order_limit"]
    assert audit["consultation_check"]["verified_numbers"] == 2
    assert not audit["changed_meals"] and result.structured_artifact.daily_plans == menu.daily_plans


@pytest.mark.parametrize("change", ["wrong_day", "wrong_weekday", "wrong_slot", "wrong_dish", "wrong_amount",
                                     "duplicate", "invented", "candidate", "paid", "daily", "wrong_header",
                                     "another_person", "retraction", "untrusted", "extra_food", "trial"])
def test_invalid_rows_and_misleading_qualifiers_fail_closed(published, change):
    p, ctx, menu = deepcopy(published)
    first = menu.daily_plans[START].meals[0]
    text = _table(menu)
    old, new = {
        "wrong_day": ("3月3号", "3月4号"), "wrong_weekday": ("周三", "周五"),
        "wrong_slot": ("晚饭", "午饭"), "wrong_dish": (first.serving["order"], "牛肉面"),
        "wrong_amount": (f"{first.cost_rmb:.2f}元", f"{first.cost_rmb + 1:.2f}元"),
        "duplicate": ("3月4日（周四）", "3月3日（周三）"), "invented": ("清单", "清单共30元"),
        "candidate": ("清单", "候选清单"), "paid": ("约", "实付"), "daily": ("约", "全天合计约"),
        "wrong_header": ("3月3日–4日", "3月3日–7日"), "another_person": ("清单", "朋友的清单"),
        "retraction": ("清单", "清单"), "untrusted": ("清单", "清单"),
        "extra_food": ("：", "：牛肉、"), "trial": ("约", "试算约"),
    }[change]
    text = text.replace(old, new, 1)
    if change == "retraction":
        text += "\n\n上面的金额有误，下单前请核对每份不超过22元。"
    if change == "untrusted":
        ctx.memory_hints["previous_published_turn"]["session_id"] = "elsewhere"
    result, _ = invoke(p, [text], ctx)
    assert result.message_source != "expert" and result.chat_message != text
    assert result.structured_artifact.planning_audit["consultation_check"]["published_menu"] == {"status": "rejected"}


def _swap(p, ctx, menu):
    p.raw_text = "4号那份鸡蛋换成虾还能在25块以内吗？先告诉我，原菜单别动。"
    parts = deepcopy(MEALS[1]["components"])
    parts[2] = part("shrimp", 80)
    args = dict(components=parts, date=NEXT, meal_slot="dinner", scene="takeaway", constraints=[])
    result, _ = n.execute_tool("validate_nutrition_constraints", args, p, menu, blackboard_context=ctx)
    assert result["status"] == "passed"
    price = calculate_components(parts, "takeaway")["cost_rmb"]
    answer = f"4号晚饭如果用 **80 克虾仁**替换鸡蛋，其他用量不变，估计约 **{price:g} 元**，在25元以内。只是试算，原餐单没改。"
    event = dict(kind="tool_call", tool="validate_nutrition_constraints", arguments=args, result=result)
    return event, answer


def test_trial_and_single_meal_cap_have_distinct_verified_sources(published):
    p, ctx, menu = deepcopy(published)
    event, text = _swap(p, ctx, menu)
    result, client = invoke(p, [dict(tool=event["tool"], arguments=event["arguments"]), text], ctx)
    assert len(client.requests) == 2 and result.message_source == "expert" and result.chat_message == text
    assert result.structured_artifact.daily_plans == menu.daily_plans
    audit = result.structured_artifact.planning_audit
    assert not audit["changed_meals"] and audit["turn_outcome"] == "answer_only"
    check = audit["consultation_check"]
    assert check["verified_numbers"] == 2 and not check["omitted_fields"]
    proof = check["published_menu"]
    assert proof["status"] == "verified" and proof["daily_budget_rmb"] is None
    assert not proof["meals"] and not proof["daily_costs"] and not proof["covers_all_meals"]
    assert proof["trial_costs"] == [dict(date=NEXT, meal_slot="dinner", meal_limit_rmb=25,
                                         cost_rmb=event["result"]["calculation"]["cost_rmb"])]


@pytest.mark.parametrize("change", ["amount", "limit", "scope", "day", "slot", "grams", "old", "new", "receipt",
                                     "drop_cap", "failed", "multiple", "commit", "wrong_original", "actual"])
def test_trial_never_borrows_a_limit_or_authorizes_an_edit(published, change):
    p, ctx, menu = deepcopy(published)
    event, text = _swap(p, ctx, menu)
    events = [event]
    if change == "receipt":
        event["result"]["constraint_facts"] = []
    elif change == "drop_cap":
        menu.planning_audit["constraint_facts"].clear()
    elif change == "failed":
        event["result"]["status"] = "unverified"
    elif change == "multiple":
        events.append(deepcopy(event))
    else:
        price = event["result"]["calculation"]["cost_rmb"]
        before, after = dict(amount=(f"{price:g} 元", "1 元"), limit=("25元", "35元"),
            scope=("在25元", "全天在25元"), day=("4号", "3号"), slot=("晚饭", "午饭"),
            grams=("80 克", "180 克"), old=("鸡蛋", "豆腐"), new=("虾仁", "猪肉"),
            commit=("没改", "已更新"), wrong_original=("估计约", "原餐单约"), actual=("估计约", "实付"))[change]
        text = text.replace(before, after)
    checked, proof = check_consultation(text, p.raw_text, events, replay=menu)
    assert checked != text and proof["published_menu"]["status"] == "rejected"


@pytest.mark.parametrize("trial", [False, True])
def test_group_passes_only_the_verified_prices_to_the_writer(trial):
    client, service = services(date(2027, 3, 3))
    p = UserHealthProfile(raw_text=RAW, plan_start_date=START, plan_days=2)
    client.facts = [_scope(RAW, FOOD, ask_only=False)]
    client.roles[FOOD] = [_command("calculate_meal_or_plan", **ARGS), post("两天的晚餐都按外卖估过价。")]
    client.replies = [_receipt("两天晚餐已经核算。", 2)]
    first = _trace(service, service.start_chat(p))
    menu = first.artifacts[0].structured_artifact
    event, swap = _swap(p, BlackboardContext(), menu)
    raw = p.raw_text if trial else "请把两天点什么、花多少钱贴出来，照旧别改。"
    text = swap if trial else _table(menu)
    actions = [_command(event["tool"], **event["arguments"])] if trial else []
    client.facts = [_scope(raw, FOOD, ask_only=True, delivery="team")]
    client.roles[FOOD] = [*actions, post(text)]
    client.replies = [_receipt("两天原餐单都没有改动。", 2)]
    trace = _trace(service, service.follow_up_chat(first.session_id, raw))
    state = service.store.get(trace.session_id)
    response, = trace.artifacts
    assert response.chat_message == text and response.message_source == "expert"
    assert trace.final_plan.meal_plan == first.final_plan.meal_plan
    assert trace.final_plan.reply_source == "team_model"
    check = readback(state, state.final_plan)
    assert check["status"] == "verified" and check["covers_all_meals"] is not trial
    facts = json.loads(client.seen[-1][1][-1]["content"])["核对"]
    assert facts["planned_meal_costs_rmb"] == {d: row.total_cost_rmb for d, row in menu.daily_plans.items()}
    if trial:
        assert facts["trial_only_rmb"] == check["trial_costs"] == [
            dict(date=NEXT, meal_slot="dinner", cost_rmb=event["result"]["calculation"]["cost_rmb"], meal_limit_rmb=25)]
    else:
        assert "trial_only_rmb" not in facts
