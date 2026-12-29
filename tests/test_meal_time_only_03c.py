"""合成外食仅时段回放，业务执行和目录复核使用正式路径。"""
import socket

import pytest

from core.isolation import isolation_status
from core.schemas import BlackboardContext, UserHealthProfile
from core.verification import _delivery_recheck, has_catalog_support, review_candidate
from tests.test_coordinator import _scope, FOOD, MOVE, _trace, _receipt, _command
from tests.test_group_discussion_03c import post
from tests.test_v2_meal_period import invoke, n
from tests.test_v31_weekday_confirmation import services
from tools.external_meal_time import LABEL


DAYS = ["2026-12-30", "2026-12-31"]
RAW = "周三和周四在会场值班。外卖12点20才送到，吃完要一刻钟。请把两天中午安排一下。"


@pytest.fixture(scope="module", autouse=True)
def _offline():
    def deny(*args, **kwargs):
        pytest.fail("时段回放不能联网")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", deny)
        patch.setattr(socket, "create_connection", deny)
        yield


def _profile(raw=RAW):
    return UserHealthProfile(raw_text=raw, plan_start_date=DAYS[0], plan_days=2)


def _timing(raw=RAW, *, rotation=False, **changes):
    row = dict(meal_slot="lunch", start_time="12:20", end_time="12:35", scene="external",
               meal_kind="external", label="临时套餐，内容不详") | changes
    fields = dict(rotation=[row]) if rotation else dict(meals=[dict(row, date=d) for d in DAYS])
    return _command("calculate_meal_or_plan", scope="period", authorization_quote=raw,
                    meal_slots=["lunch"], **fields)


def _result(raw=RAW, cmd=None):
    p, ctx = _profile(raw), BlackboardContext()
    result, _ = invoke(p, [cmd or _timing(raw), "两天都预留了吃饭时间，菜品和价格待确认。"], ctx)
    return p, ctx, result


def _review(p, ctx, result):
    return review_candidate(p, result, tuple(e.evidence_id for e in result.evidences), context=ctx)


@pytest.mark.parametrize("rotation", [True, False])
@pytest.mark.parametrize("raw", [
    RAW, "周三周四都是我12:20拿到饭，留15分钟吃。请安排午饭。", "接下来两天12:20–12:35在食堂用餐，帮我安排。",
    "12月30日、12月31日午饭外带。中午12:20到12:35吃午饭，请排好时间。",
    "这两天12:20取餐，吃饭花十五分钟。再留十分钟散步。", "要两天的时间表。工作餐12：20送来，留15分钟用餐。",
])
def test_time_only_evidence_is_never_catalog_or_payment_evidence(raw, rotation):
    p, ctx, result = _result(raw, _timing(raw, rotation=rotation))
    menu = result.structured_artifact
    audit = menu.planning_audit
    assert audit["meal_timing"] == dict(dates=DAYS, meal_slot="lunch", start_time="12:20", end_time="12:35",
                                         source_index=0)
    assert not audit["complete"] and not audit["verified"] and audit["validation_status"] == "unverified"
    assert not _delivery_recheck(p, result, None, ctx)
    assert n.published_meal_basis("demo", p, result, menu, isolation_status([], [], [])) is None
    assert audit["tool_trace"][0]["result"]["meal_timing"] == audit["meal_timing"]
    check = _review(p, ctx, result)
    assert check.rejection is None and check.support and not check.audited_budget
    assert not has_catalog_support(result, check.support)
    assert not any(node.topic == "餐单复算" for node in check.result.judgments)
    for day in menu.daily_plans.values():
        meal, = day.meals
        assert meal.foods == [LABEL] and meal.meal_kind == "external" and not meal.components
        assert meal.cost_rmb is meal.meal_kcal is day.total_cost_rmb is day.budget_passed is None


@pytest.mark.parametrize("raw", [
    RAW.replace("周三和周四", "周三和周五"), RAW.replace("两天", "三天"),
    RAW.replace("周三和周四", "周三12月31日和周四12月30日"), RAW + "后来取消了。",
    RAW.replace("12点20才送到", "12:20之前送到"), "我只问问，不要排餐。" + RAW,
    RAW.replace("12点20", "12点25"), RAW.replace("一刻钟", "二十分钟"),
    RAW.replace("一刻钟", "大概十五分钟"), RAW.replace("外卖", "同事的外卖"),
    RAW.replace("外卖", "如果外卖"), RAW.replace("外卖", "快递"),
    RAW.replace("外卖", "午餐"), RAW.replace("吃完要", "排队要"), RAW.replace("吃完要", "吃完还要走"),
    RAW.replace("吃完要一刻钟。", ""), RAW.replace("外卖12点20才送到，", ""),
    RAW + "外卖12:10送到，吃十分钟。",
    "这两天请排外卖，12:20开会，吃饭一刻钟。", "这两天12:20–12:35到食堂排队。",
])
def test_unconfirmed_external_meals_still_fail_review(raw):
    p, ctx, result = _result(raw)
    assert not result.structured_artifact.planning_audit.get("meal_timing")
    assert not _review(p, ctx, result).support


@pytest.mark.parametrize("what", [
    "date", "slot", "foods", "time", "cost", "claim", "energy", "macros", "target", "baseline",
    "serving", "receipt", "source", "scope", "unpriced", "payment", "raw", "tool", "partial", "ask_only",
])
def test_changed_time_attestation_cannot_grant_authority(what):
    p, ctx, result = _result()
    menu = result.structured_artifact
    audit = menu.planning_audit
    day = menu.daily_plans[DAYS[1]]
    meal, = day.meals
    if what == "date":
        p.plan_start_date = DAYS[1]
    elif what == "slot":
        meal.meal_slot = "breakfast"
    elif what == "foods":
        meal.foods = ["未经核实的五星套餐"]
    elif what == "time":
        meal.end_time = "12:45"
    elif what == "cost":
        meal.cost_rmb = 0
    elif what == "claim":
        result.evidences[0].snippet = "已经核定费用"
    elif what == "energy":
        meal.nutrition["energy_kcal"] = 100
    elif what == "macros":
        day.macros_g = {"protein_g": 1}
    elif what == "target":
        day.daily_target_kcal = 2000
    elif what == "baseline":
        day.baseline_tdee_kcal = 1800
    elif what == "serving":
        meal.serving = {"order": "虚构菜品"}
    elif what == "receipt":
        audit["meal_timing"]["start_time"] = "12:00"
    elif what == "source":
        audit["source_reference"]["source_index"] = 6
    elif what == "scope":
        audit["meal_slots"] = ["lunch", "dinner"]
    elif what == "unpriced":
        meal.meal_kind = "skipped"
    elif what == "payment":
        meal.recorded = True
    elif what == "raw":
        p.raw_text = "我没有说定什么时候吃。"
    elif what == "tool":
        audit["tool_trace"][0]["arguments"]["meals"][0].pop("start_time")
    elif what == "partial":
        audit["tool_trace"][0]["arguments"]["meals"].pop()
    elif what == "ask_only":
        ctx.memory_hints["team_assignment"] = {"ask_only": True}
    check = _review(p, ctx, result)
    assert check.rejection and not check.support


@pytest.mark.parametrize("plan_walk", [False, True])
def test_group_can_check_timing_without_making_up_a_menu(plan_walk):
    raw = RAW + ("饭前排十分钟慢走，帮我挑一款便当。" if plan_walk else "十二点一刻到十二点半的讲座还能听全吗？")
    client, service = services()
    client.facts = [_scope(raw, FOOD, MOVE, coupled=True, ask_only=False)]
    food = "两天都预留12:20到12:35吃饭。若现场有售，可以选清蒸鱼配青菜和米饭。请教练核对时间。"
    client.roles[FOOD] = [_timing(raw), post(food, "check", to=MOVE)]
    move = "时间重叠了，不建议赶着吃完。"
    if plan_walk:
        transitions = [dict(scope="lunch", before_min=5, after_min=5, source="estimate"),
                       dict(scope="exercise", before_min=0, after_min=5, source="estimate")]
        walk = _command("commit_fitness_plan", scope="partial_week", knee_injury=False,
                        constraints=dict(scene="any", equipment="none", intensity="low", transitions=transitions),
                        sessions=[dict(date=day, exercise="散步", start_time="12:00", duration_min=10) for day in DAYS])
        client.roles[MOVE] = [walk]
        move = "两天都从中午十二点散步十分钟，预计再用十分钟返回和取餐。"
    client.roles[MOVE].append(post(move, reply_to=FOOD))
    client.replies = [_receipt("两天的午餐时间已按原话预留。", 2, 2 if plan_walk else 0)]
    trace = _trace(service, service.start_chat(_profile(raw)))
    state = service.store.get(trace.session_id)
    assert client.order.index(FOOD) < client.order.index(MOVE)
    assert "12:20" in str(client.seen[client.order.index(MOVE)][1])
    assert state.artifacts[0].chat_message == food and state.artifacts[0].message_source == "expert"
    assert not has_catalog_support(state.artifacts[0], state.artifact_support[state.artifacts[0].artifact_id])
    assert bool(trace.final_plan.exercise_and_schedule) == plan_walk
    from core.group_thread import group_thread
    from scripts.group_chat import plan_text
    thread = group_thread(state)
    assert not state.published_menu_id
    assert thread["cards"][state.artifacts[0].artifact_id]["verification"] == "timing"
    title, output = plan_text(dict(status="completed", group_thread=thread,
                                   final_plan=trace.final_plan.model_dump(mode="json")))
    assert title == ("外食时段和活动" if plan_walk else "外食时段"), output
    assert "12:20" in output and "费用未知" in output and "估价" not in output
    if plan_walk:
        assert [(a.date, a.start_time) for a in trace.final_plan.exercise_and_schedule.exercise_sessions] == [
            (day, "12:00") for day in DAYS]
    for day in trace.final_plan.meal_plan.daily_plans.values():
        meal, = day.meals
        assert (meal.start_time, meal.end_time, meal.foods) == ("12:20", "12:35", [LABEL])
        assert day.total_cost_rmb is meal.meal_kcal is None
