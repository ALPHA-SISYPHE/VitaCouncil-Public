"""合成餐单、真实目录复算与离线营养师问答。"""
from copy import deepcopy
import re

import pytest

from agents import live_nutrition as n
from core.isolation import isolation_status
from core.schemas import BlackboardContext, ExpertId, LatestArtifact
from tests.test_v2_meal_period import command, invoke, part, profile, rotation
from tools.nutrition_consultation import check_consultation
from tools.published_menu_consultation import replayed_menu


START = "2027-03-03"
NEXT = "2027-03-04"


@pytest.fixture(scope="module")
def source():
    p = profile(2, start=START, daily_budget_rmb=50, user_id="synthetic_owner")
    args = command(rotation=[rotation(slot, scene="home" if slot == "lunch" else "canteen")
                             for slot in n.SLOTS])
    first, _ = invoke(p, [dict(tool="calculate_meal_or_plan", arguments=args), "已核算。"])
    menu = first.structured_artifact
    assert menu.daily_plans[START].total_cost_rmb != menu.daily_plans[NEXT].total_cost_rmb
    basis = n.published_meal_basis("origin", p, first, menu, isolation_status([], [], []))
    visible = {key: [dict(time=f"{meal.start_time}–{meal.end_time}", foods=meal.foods,
                          cost_rmb=meal.cost_rmb, meal_kcal=meal.meal_kcal)
                     for meal in day.meals] for key, day in menu.daily_plans.items()}
    context = BlackboardContext(memory_hints=dict(
        previous_published_turn={"session_id": "origin", "meals": visible}, follow_up_meal_basis=basis,
        team_assignment={"coordinator": "VitaCouncil", "ask_only": True}, group_dialogue={}))
    p = p.model_copy(update={"raw_text": "查看各餐和总额，先不要修改。"})
    lines = []
    for key, day in menu.daily_plans.items():
        lines.append(f"**{key} 合计 {day.total_cost_rmb:.2f} 元**")
        for meal in day.meals:
            lines.append(f"- {meal.start_time}–{meal.end_time} {n.SLOT_LABELS[meal.meal_slot]}："
                         f"{meal.serving['order']}。{meal.cost_rmb:.2f} 元")
    total = menu.planning_audit["period_summary"]["total_cost_rmb"]
    lines.append(f"两天合计 {total:.2f} 元，未超过每天 50 元预算。")
    return p, context, menu, "\n".join(lines)


def _restored(p, ctx):
    plan = n._restore_published_meals(p, ctx.memory_hints["follow_up_meal_basis"])
    plan = n.bind_menu(plan, ctx)
    plan.planning_audit.update(changed_meals=[], changed_dates=[], turn_outcome="answer_only",
                               daily_budget_rmb=p.daily_budget_rmb)
    n._recalculate_days(plan)
    return plan


def test_published_menu_replay_keeps_exact_answer_without_a_second_model_call(source):
    p, context, menu, answer = deepcopy(source)
    result, client = invoke(p, [answer], context)
    audit = result.structured_artifact.planning_audit
    assert len(client.requests) == 1
    assert result.message_source == "expert" and result.chat_message == audit["tool_trace"][-1]["text"] == answer
    assert result.structured_artifact.daily_plans == menu.daily_plans
    assert audit["turn_outcome"] == "answer_only" and not audit["changed_meals"]
    check = audit["consultation_check"]
    assert check["verified_numbers"] == 10 and not check["omitted_fields"]
    receipt = check["published_menu"]
    assert receipt["status"] == "verified" and receipt["covers_all_meals"] and receipt["covers_all_daily_costs"]
    assert receipt["daily_costs"] == [dict(date=k, total_cost_rmb=d.total_cost_rmb) for k, d in menu.daily_plans.items()]
    assert receipt["meals"] == [dict(date=k, meal_slot=m.meal_slot, cost_rmb=m.cost_rmb)
                                for k, d in menu.daily_plans.items() for m in d.meals]
    assert receipt["daily_budget_rmb"] == 50 and receipt["period_total_rmb"] == audit["period_summary"]["total_cost_rmb"]
    assert receipt["trial_costs"] == []


def test_full_menu_with_only_daily_prices_does_not_invent_per_meal_claims(source):
    p, ctx, _, full = deepcopy(source)
    text = re.sub(r"。\d+\.\d+ 元", "。", full)
    result, _ = invoke(p, [text], ctx)
    receipt = result.structured_artifact.planning_audit["consultation_check"]["published_menu"]
    assert result.message_source == "expert" and result.chat_message == text
    assert receipt["covers_all_meals"] and receipt["covers_all_daily_costs"]
    assert len(receipt["meals"]) == 6 and all(item["cost_rmb"] is None for item in receipt["meals"])


@pytest.mark.parametrize("heading", ["03/03", "3月3号", "周三", "第1天", "第一天", START])
def test_just_one_day_is_not_a_full_display(source, heading):
    p, ctx, menu, _ = deepcopy(source)
    amount = menu.daily_plans[START].total_cost_rmb
    text = f"{heading} 预计 ￥{amount} 元。"
    result, _ = invoke(p, [text], ctx)
    receipt = result.structured_artifact.planning_audit["consultation_check"]["published_menu"]
    assert result.chat_message == text and result.message_source == "expert"
    assert receipt["daily_costs"] == [dict(date=START, total_cost_rmb=amount)]
    assert not receipt["covers_all_meals"] and not receipt["covers_all_daily_costs"]


def test_same_price_on_another_line_is_not_an_authority_for_another_person(source):
    p, ctx, menu, answer = deepcopy(source)
    p.raw_text = "我室友想知道她的餐费。"
    result, _ = invoke(p, [answer], ctx)
    assert result.message_source != "expert" and result.chat_message != answer


def test_daily_amounts_share_a_paragraph_but_not_one_another_dates(source):
    p, ctx, menu, _ = deepcopy(source)
    left, right = (day.total_cost_rmb for day in menu.daily_plans.values())
    text = f"3月3日合计 {left} 元，3月4日合计 {right} 元，均低于 50 元。"
    result, _ = invoke(p, [text], ctx)
    check = result.structured_artifact.planning_audit["consultation_check"]["published_menu"]
    assert result.chat_message == text and check["covers_all_daily_costs"] and not check["covers_all_meals"]


@pytest.mark.parametrize("extra", ["，实际是晚餐。", "，另有花生牛肉面。", "。周三午餐：牛肉。", "，今天全天 1 元。"])
def test_conflicting_meal_detail_after_an_exact_price_is_not_confirmed(source, extra):
    p, ctx, menu, _ = deepcopy(source)
    text = f"周三午餐 {menu.daily_plans[START].meals[1].cost_rmb} 元" + extra
    result, _ = invoke(p, [text], ctx)
    assert result.chat_message != text and result.message_source != "expert"


@pytest.mark.parametrize("change", ["day", "meal", "dish", "time", "invented", "wrong_weekday", "wrong_day_count",
                                     "stale_budget", "mixed_owner", "estimate_as_payment", "candidate", "ambiguous"])
def test_another_price_in_lookup_or_user_text_cannot_validate_a_wrong_claim(source, change):
    p, ctx, menu, answer = deepcopy(source)
    first, second = menu.daily_plans.values()
    a, b = first.meals[:2]
    left, right = {
        "day": (f"{first.total_cost_rmb:.2f} 元", f"{second.total_cost_rmb:.2f} 元"),
        "meal": (f"{a.cost_rmb:.2f} 元", f"{b.cost_rmb:.2f} 元"),
        "dish": (a.serving["order"], b.serving["order"]),
        "time": (a.start_time, b.start_time), "invented": ("合计 ", "合计 98.76 元，另有 "),
        "wrong_weekday": (START, START + "（周一）"), "wrong_day_count": ("两天合计", "五天合计"),
        "stale_budget": ("50 元预算", "60 元预算"), "mixed_owner": ("早餐", "朋友的早餐"),
        "estimate_as_payment": ("合计", "实付"), "candidate": ("合计", "草稿合计"),
        "ambiguous": (START, "当天"),
    }[change]
    answer = answer.replace(left, right, 1)
    p.raw_text += "有人说是 " + right
    lookup = dict(tool="lookup_meal_plan", arguments={"start_date": START, "days": 2})
    result, _ = invoke(p, [lookup, answer], ctx)
    check = result.structured_artifact.planning_audit["consultation_check"]
    assert result.message_source != "expert" and result.chat_message != answer
    assert check["omitted_fields"] == ["cost_rmb"] and check["published_menu"] == {"status": "rejected"}


@pytest.mark.parametrize("reason", ["owner", "session", "artifact", "contents", "pending", "archived", "unpriced",
                                     "stale", "blocked", "review", "wrong_period", "revised", "other_subject", "candidate"])
def test_untrusted_or_unavailable_publications_do_not_grant_readback(source, reason):
    p, ctx, menu, answer = deepcopy(source)
    prior = ctx.memory_hints["previous_published_turn"]
    basis = ctx.memory_hints["follow_up_meal_basis"]
    plan = _restored(p, ctx)
    audit = plan.planning_audit
    if reason == "owner":
        p.user_id = "another_synthetic_owner"
    elif reason == "session":
        prior["session_id"] = "elsewhere"
    elif reason == "artifact":
        basis["artifact_version"] += 1
    elif reason == "contents":
        prior["meals"][START][0]["foods"] = ["其他餐食"]
    elif reason == "pending":
        prior["meals"][START][0]["pending_time"] = True
    elif reason == "archived":
        prior["archived_window"] = "earlier"
    elif reason == "unpriced":
        plan.daily_plans[START].meals[0].cost_rmb = None
    elif reason == "stale":
        ctx.stale_judgment_ids.append("expired")
    elif reason == "blocked":
        audit["constraint_violations"] = [{"kind": "infeasible"}]
    elif reason == "review":
        audit["constraint_facts"].append({"review_required": True})
    elif reason == "wrong_period":
        p.plan_start_date = NEXT
    elif reason == "revised":
        audit["changed_dates"].append(START)
    elif reason == "other_subject":
        basis["memory_bindings"] = {"unavailable": {"food_ids": ["chicken"]}}
        ctx.memory_hints["personal_context"] = [dict(id="unavailable", kind="avoid", subject="other",
                                                     state="active", certainty="confirmed", quote="回避鸡肉")]
    else:
        ctx.latest_artifacts[ExpertId.NUTRITIONIST] = LatestArtifact(
            expert_id=ExpertId.NUTRITIONIST, artifact_id="candidate", artifact_version=1, structured_artifact=menu)
    proof = replayed_menu(p, ctx, plan, restored=reason != "candidate")
    assert proof is False
    assert check_consultation(answer, p.raw_text, [], replay=proof)[1]["published_menu"]["status"] == "rejected"


def _trial(p, ctx, menu):
    args = dict(components=[part("tofu", 175), part("tomato", 110), part("cooked_rice", 145)],
                scene="home", date=START, meal_slot="lunch", constraints=[])
    result, _ = n.execute_tool("validate_nutrition_constraints", args, p, menu, blackboard_context=ctx)
    event = dict(tool="validate_nutrition_constraints", arguments=args, kind="tool_call", result=result)
    fee, daily = result["calculation"]["cost_rmb"], result["known_cost_subtotal_rmb"]
    answer = f"如果周三（3 月 3 日）午餐换成豆腐，午餐估计 {fee} 元，全天预计 {daily} 元，在 50 元预算内。仅试算，原餐单没改。"
    return event, answer


def test_successful_trial_is_separate_from_formal_menu_and_budget(source):
    p, ctx, menu, _ = deepcopy(source)
    p.raw_text = "周三午餐如果换成豆腐，能在当天 50 元以内吗？只问一下。"
    trial, answer = _trial(p, ctx, menu)
    result, client = invoke(p, [dict(tool=trial["tool"], arguments=trial["arguments"]), answer], ctx)
    audit = result.structured_artifact.planning_audit
    assert len(client.requests) == 2 and result.message_source == "expert" and result.chat_message == answer
    assert audit["turn_outcome"] == "answer_only" and not audit["changed_meals"]
    assert result.structured_artifact.daily_plans == menu.daily_plans
    receipt = audit["consultation_check"]["published_menu"]
    assert receipt["status"] == "verified" and not receipt["daily_costs"] and not receipt["meals"]
    assert not receipt["covers_all_daily_costs"] and not receipt["covers_all_meals"]
    assert receipt["trial_costs"] == [dict(date=START, meal_slot="lunch",
                                          cost_rmb=trial["result"]["calculation"]["cost_rmb"],
                                          day_total_rmb=trial["result"]["known_cost_subtotal_rmb"])]


@pytest.mark.parametrize("change", ["failed", "incomplete", "unknown", "wrong_day", "wrong_slot", "old_amount",
                                     "miscalculated", "committed", "unqualified", "multiple", "other_ingredient"])
def test_incomplete_or_misrepresented_substitutions_cannot_inherit_a_day_total(source, change):
    p, ctx, menu, _ = deepcopy(source)
    trial, answer = _trial(p, ctx, menu)
    plan = _restored(p, ctx)
    events = [trial]
    if change == "failed":
        trial["result"]["status"] = "rejected"
    elif change == "incomplete":
        plan.daily_plans[START].meals.pop()
    elif change == "unknown":
        trial["result"]["unresolved_constraints"] = ["pending"]
    elif change == "wrong_day":
        answer = answer.replace("周三（3 月 3 日）", "周四（3 月 4 日）")
    elif change == "wrong_slot":
        answer = answer.replace("午餐", "晚餐")
    elif change == "old_amount":
        answer = answer.replace(str(trial["result"]["known_cost_subtotal_rmb"]), str(menu.daily_plans[START].total_cost_rmb))
    elif change == "miscalculated":
        trial["result"]["known_cost_subtotal_rmb"] += 1
    elif change == "committed":
        answer = "已换好。" + answer
    elif change == "unqualified":
        answer = answer.replace("如果", "").replace("仅试算，", "")
    elif change == "multiple":
        events.append(deepcopy(trial))
    elif change == "other_ingredient":
        answer = answer.replace("换成豆腐", "换成牛肉")
    checked, receipt = check_consultation(answer, p.raw_text, events, replay=plan)
    assert checked != answer and receipt["published_menu"]["status"] == "rejected"
