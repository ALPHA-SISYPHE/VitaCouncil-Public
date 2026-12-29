"""同日两餐的合计、重算及群聊提交。使用合成指令和本地目录，禁止联网。"""
from copy import deepcopy
import socket

import pytest

from agents import live_nutrition as nutrition
from agents.medical_common import user_sources
from core.budget_review import delivery_budget
from core.schemas import BlackboardContext, UserHealthProfile
from core.verification import _delivery_recheck, review_candidate
from tests.test_coordinator import FOOD, _receipt, _scope, _trace
from tests.test_group_discussion_03c import post
from tests.test_v2_meal_period import invoke
from tests.test_v31_weekday_confirmation import services
from tools.meal_group_budget import check_pair_source, proposed_pair
from tools.nutrition_tools import calculate_components


DATE = "2026-12-30"
SLOTS = ["lunch", "dinner"]
REQUEST = "请给我排一下那天的午餐和晚餐"
CAP = "两餐加一块儿最多28元"
RAW = f"后天我要去帮同事搬家，早餐我自己解决。{REQUEST}，午餐到店打包，晚餐在家做。{CAP}，不吃豆腐。分别报价格和加起来要多少钱。"
LIMIT = dict(kind="budget", hard_budget_rmb=28, quote=CAP, date=DATE)
BASE = [dict(kind="scene", meal_slot="lunch", allowed_scenes=["takeaway"], quote="午餐到店打包"),
        dict(kind="scene", meal_slot="dinner", allowed_scenes=["home"], quote="晚餐在家做"),
        dict(kind="avoid", food_ids=["tofu"], quote="不吃豆腐")]


@pytest.fixture(scope="module", autouse=True)
def _offline():
    def deny(*args, **kwargs):
        pytest.fail("两餐核算测试禁止网络访问")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", deny)
        patch.setattr(socket, "create_connection", deny)
        yield


def _profile(raw=RAW, **extra):
    return UserHealthProfile(raw_text=raw, plan_start_date=DATE, plan_days=1,
                             entry_provenance={"calendar": {"anchor": "2026-12-28"}}, **extra)


def _command(scope="single_day", *limits, rice=90):
    meals = [dict(date=DATE, meal_slot=slot, scene=scene,
                  components=[dict(food_id="rice", grams=rice), dict(food_id="tomato", grams=120),
                              dict(food_id="egg", grams=50)]) for slot, scene in zip(SLOTS, ["takeaway", "home"])]
    args = dict(scope=scope, authorization_quote=REQUEST, constraints=deepcopy([*BASE, *limits]), meals=meals)
    if scope == "period":
        args["meal_slots"] = SLOTS.copy()
    return dict(tool="calculate_meal_or_plan", arguments=args)


def _submit(p, cmd, plan=None):
    return nutrition.execute_tool(cmd["tool"], cmd["arguments"], p, plan or nutrition._empty_artifact(p),
                                  source_texts=user_sources(p), blackboard_context=BlackboardContext())


@pytest.mark.parametrize("words,value", [
    ("两顿合在一块儿最多二十八块五", 28.5), ("两餐加一块不超过二十八元", 28),
    ("两顿加在一起最多 28.25 元", 28.25), ("两顿加在一块儿上限28元", 28),
    ("两餐合一块最多一块钱", 1), ("合计一块钱以内", 1),
    ("两餐合在一起至多二十八元", 28), ("两顿加起来别超过28块", 28),
    ("合计二十八块五为限", 28.5),
])
def test_total_word_is_neither_a_separate_price_nor_a_second_cap(words, value):
    p = _profile(RAW.replace(CAP, words))
    assert proposed_pair(p, dict(LIMIT, quote=words, hard_budget_rmb=value)) == SLOTS


@pytest.mark.parametrize("intro,task,slots", [
    ("后天去帮朋友看展，早饭在家解决。", "麻烦给我定一下那天的午饭和晚饭", SLOTS),
    ("我后天去帮朋友搬家。早饭在家解决。", "请给我排午餐和晚餐", SLOTS),
    ("后天早餐我自己解决。", "仅安排中饭和晚饭", SLOTS),
    ("午餐我自己解决，", "只排早餐和晚餐", ["breakfast", "dinner"]),
    ("晚餐已自行解决。", "请帮我安排早饭与中餐", ["breakfast", "lunch"]),
])
def test_only_a_separate_self_managed_meal_is_out_of_scope(intro, task, slots):
    assert proposed_pair(_profile(intro + task + "。" + CAP + "。合计多少？"), LIMIT) == slots


@pytest.mark.parametrize("raw", [
    RAW.replace("早餐我自己解决", "早餐在家"), RAW.replace("早餐我自己解决", "午饭自己解决"),
    RAW.replace("同事搬家", "同事订餐"), RAW.replace("同事搬家", "同事买饭"),
    RAW.replace("同事搬家", "朋友做便当"), RAW.replace("同事搬家", "朋友买菜"),
    RAW.replace("给我", "给朋友"), RAW.replace("给我", "给我们"), RAW.replace("后天", "明天"),
    RAW.replace("早餐我自己解决", "早餐要另加一块钱"), RAW.replace("后天", "明天和后天"),
    RAW.replace(CAP, "每顿" + CAP), RAW.replace(CAP, "每天" + CAP),
    RAW.replace(CAP, "如果" + CAP), RAW.replace(CAP, "实付" + CAP),
    RAW + "还要算上早餐。", RAW + "另交一块钱。", RAW + "取消。", RAW + "总共最多28元。",
    RAW + "再算上朋友的餐。", RAW + "加起来控制在29元。",
])
def test_an_unsupported_aggregate_cannot_be_silently_applied_to_the_day(raw):
    p = _profile(raw)
    assert proposed_pair(p, LIMIT) is None
    cmd = _command("single_day", LIMIT)
    cmd["arguments"]["authorization_quote"] = "午餐和晚餐"
    with pytest.raises(ValueError, match="合计上限"):
        _submit(p, cmd)


@pytest.mark.parametrize("change", [
    dict(quote="8元", hard_budget_rmb=8), dict(quote="28"), dict(quote="两餐加一块儿"),
    dict(hard_budget_rmb=30), dict(meal_slot="lunch"), dict(date="2026-12-31"),
    dict(food_ids=["rice"]),
])
def test_mistyped_budget_has_an_actionable_error_before_publication(change):
    with pytest.raises(ValueError, match="合计上限"):
        _submit(_profile(), _command("single_day", LIMIT | change))


@pytest.mark.parametrize("words,value", [
    ("两餐加一块儿多少", 28), ("两顿加在一起最多28", 28), ("合计二十八块五为限", 28),
    ("两顿合计最多一块钱五角", 1), ("两餐加一块儿28元", 28), ("两餐合计大概28元", 28),
])
def test_a_question_missing_unit_or_uncertain_amount_cannot_authorize_a_cap(words, value):
    p = _profile(RAW.replace(CAP, words))
    fact = dict(LIMIT, quote=words, hard_budget_rmb=value)
    assert proposed_pair(p, fact) is None
    with pytest.raises(ValueError, match="合计上限"):
        _submit(p, _command("period", fact))


@pytest.mark.parametrize("kind", ["pair", "meal", "day", "no_proposal", "question"])
def test_same_number_keeps_its_requested_scope(kind):
    words = dict(meal="每顿最多28元", day="每天餐费最多28元", question="").get(kind, CAP)
    raw = RAW.replace(CAP, words)
    p = _profile(raw)
    limits = [dict(LIMIT, quote=words)]
    if kind == "meal":
        limits = [dict(limits[0], meal_slot=slot) for slot in SLOTS]
    if kind in ("no_proposal", "question"):
        limits = []
    out, plan = _submit(p, _command("single_day", *limits))
    day = plan.daily_plans[DATE]
    assert out["verified"] and p.daily_budget_rmb is None
    assert [m.budget_rmb for m in day.meals] == ([28, 28] if kind == "meal" else [None, None])
    assert day.daily_budget_rmb == delivery_budget(p, plan) == (28 if kind == "day" else None)
    assert ("combined_budget" in out["daily_costs"][0]) is (kind == "pair")


def _trials():
    invalid = _command("single_day", LIMIT)
    invalid["arguments"]["meals"][0]["scene"] = "canteen"
    return [invalid, _command("single_day", LIMIT), _command("period"),
            _command("single_day", dict(kind="budget", hard_budget_rmb=28, quote="28元"), rice=100)]


def test_one_authorized_cap_survives_changed_quote_and_scope_with_initial_error():
    p = _profile(constraints=[CAP])
    ctx = BlackboardContext()
    model, _ = invoke(p, _trials() + ["两餐已经核对。"], ctx)
    menu = model.structured_artifact
    audit = menu.planning_audit
    attempts = [r["result"] for r in audit["tool_trace"] if r.get("kind") == "tool_call"]
    assert [r["status"] for r in attempts] == ["tool_error", "calculated", "calculated", "calculated"]
    assert all(r["daily_costs"][0]["combined_budget"]["passed"] for r in attempts[1:])
    assert attempts[1]["daily_costs"] == attempts[2]["daily_costs"] != attempts[3]["daily_costs"]
    fact, = [f for f in audit["constraint_facts"] if f["kind"] == "budget"]
    event, = [e for e in audit["constraint_events"] if e.get("kind") == "budget"]
    assert event == dict(fact, action="assert")
    assert fact["quote"] == CAP and fact["source_index"] > 0 and fact["meal_slots"] == SLOTS
    assert delivery_budget(p, menu) is None and _delivery_recheck(p, model, None, ctx)
    result = review_candidate(p, model, tuple(e.evidence_id for e in model.evidences), context=ctx)
    assert result.rejection is None and result.support and not result.audited_budget


def test_recalculation_cannot_forget_an_overrun_or_expand_scope():
    p = _profile()
    _, first = _submit(p, _command("single_day", LIMIT))
    before = first.model_dump()
    costly = _command("single_day")
    costly["arguments"]["meals"][1]["components"] = [dict(food_id="beef", grams=800)]
    extra = _command("single_day")
    extra["arguments"]["meals"].append(dict(extra["arguments"]["meals"][1], meal_slot="breakfast"))
    for cmd in (costly, extra):
        out, rejected = _submit(p, cmd, first)
        assert out["status"] == "needs_revision" and not out["verified"]
        assert out["daily_costs"][0]["combined_budget"]["passed"] is not True
        assert not rejected.planning_audit["delivery_verified"]
    with pytest.raises(ValueError, match="只能声明一次"):
        _submit(p, _command("single_day", LIMIT, dict(LIMIT, quote="28元")), first)
    with pytest.raises(ValueError, match="合计上限"):
        _submit(p, _command("period", dict(LIMIT, hard_budget_rmb=29)), first)
    assert first.model_dump() == before


@pytest.mark.parametrize("fake_session", [False, True])
def test_removing_the_receipt_and_relabelling_as_a_meal_limit_fails_review(fake_session):
    p, ctx = _profile(), BlackboardContext()
    model, _ = invoke(p, [_command("single_day", dict(LIMIT, quote="28元")), "两餐已核算。"], ctx)
    menu = model.structured_artifact
    assert _delivery_recheck(p, model, None, ctx)
    audit = menu.planning_audit
    for row in (audit["constraint_facts"][-1], audit["constraint_events"][-1]):
        row.pop("meal_slots")
        row["meal_slot"] = "lunch"
        if fake_session:
            row["source_session_id"] = "unknown"
    nutrition._recalculate_days(menu)
    assert "combined_budget" not in audit["daily_costs"][0]
    assert not check_pair_source(p, menu, ctx)
    assert not _delivery_recheck(p, model, None, ctx)


def test_group_keeps_the_experts_original_prices_and_menu_after_multiple_attempts():
    client, service = services()
    client.facts = [_scope(RAW, FOOD, ask_only=False, delivery="team")]
    ops = _trials()
    costs = [calculate_components(row["components"], row["scene"])["cost_rmb"]
             for row in ops[-1]["arguments"]["meals"]]
    total = round(sum(costs), 2)
    message = (f"午餐在店里点番茄蛋花汤配米饭，估计 {costs[0]:g} 元。"
               f"晚餐回家做同样的饭菜，估计 {costs[1]:g} 元。两餐合计约 {total:g} 元。")
    client.roles[FOOD] = [*ops, post(message)]
    client.replies = [_receipt("后天的午饭和晚饭已核算，到店先确认配料和当天售价。", 2)]
    # 首日和天数在该测试中作为已确认的结构化输入，不依赖接待模型的日期解读。
    p = UserHealthProfile(raw_text=RAW, plan_start_date=DATE, plan_days=1)
    trace = _trace(service, service.start_chat(p))
    expert, = trace.artifacts
    assert expert.message_source == "expert" and expert.chat_message == message
    assert trace.final_plan.reply_source == "team_model"
    assert trace.profile.daily_budget_rmb is None
    menu = trace.final_plan.meal_plan
    assert list(menu.daily_plans) == [DATE]
    day = menu.daily_plans[DATE]
    assert [(m.meal_slot, m.scene, m.cost_rmb) for m in day.meals] == [
        ("lunch", "takeaway", costs[0]), ("dinner", "home", costs[1])]
    verified = expert.structured_artifact.daily_plans[DATE]
    assert all(part["food_id"] != "tofu" for m in verified.meals for part in m.components)
    assert all("豆腐" not in food for m in day.meals for food in m.foods)
    assert day.total_cost_rmb == total
    audit = expert.structured_artifact.planning_audit
    assert audit["daily_costs"][0]["combined_budget"] == dict(date=DATE, meal_slots=SLOTS,
                                                              limit_rmb=28, total_cost_rmb=total, passed=True)
    last = [messages for role, messages in client.seen if role == FOOD][-1]
    feedback = [m["content"] for m in last if "reply_guidance" in m["content"]][-1]
    assert "combined_budget" in feedback and "不要复述日期、份量、金额" not in feedback
    assert any(node.topic == "餐单复算" and node.status == "ADOPTED" for node in trace.judgments)
