"""真实引擎和专业工具，模型传输使用合成回执。"""
import pytest

from core.risk_review import verified_risk
from core.schemas import ExpertId
from tests.test_group_discussion_03c import (
    FOOD, MOVE, RISK, DAYS, _command, _scope, _week, _walk, _payload, _receipt, _trace,
    case, run, post, room, offline, decode_turn, encode_turn, group_thread,
)


def access(c, target):
    messages = next(messages for role, messages in c.seen if role == target)
    return room(messages), {tool["name"] for tool in _payload(messages, "你可以直接自然回答")}


def prepare(diet="routine", movement="defer"):
    raw = "医生让我暂停锻炼，帮我安排七天的三餐和一次散步。"
    c = case(FOOD, MOVE, RISK, text=raw)
    c.facts = [_scope(raw, FOOD, MOVE, RISK, safety="required", ask_only=False, delivery="team")]
    check = _command("review_planning_scope", diet=diet, movement=movement, quote="医生让我暂停锻炼")
    c.roles[RISK] = [check, post("运动先暂停。吃饭怎么安排？", "invite", to=FOOD, hold_activity=True)]
    c.roles[FOOD] = ([_week(raw)] if diet == "routine" else []) + [post("早餐可选粥。", reply_to=RISK)]
    c.roles[MOVE] = [post("等复评前先休息。")]
    c.replies = [_receipt("三餐已安排，运动暂缓。", 21)] * 2
    return c


@pytest.mark.parametrize("quote,window,start,count", [
    ("下周一到周日每天三顿都排好", "next_calendar_week", "2027-01-04", 7),
    ("12月30和31号两天的三餐排好", "month_day", "2026-12-30", 2),
    ("明天和后天两天的三餐排好", "tomorrow", "2026-12-30", 2),
])
def test_other_topic_history_does_not_taint_the_selected_period(quote, window, start, count):
    from datetime import date
    from core.profile_extract import _calendar_span
    from tests.test_v2_team_delivery import _fact
    cases = [("请把" + quote + sep + "以前晚饭后快走半小时，现在怎么办？", True) for sep in ("。", "，", "")]
    cases += [("昨天说请把" + quote + "。", False), ("请把" + quote + "。取消了。", False),
              ("请把" + quote + "。日期待定。", False)]
    for text, valid in cases:
        facts = [_scope(text, FOOD, MOVE, ask_only=False, roles=[FOOD, MOVE]),
                 _fact("plan_window", window, quote), _fact("plan_duration", count, quote)]
        if valid:
            assert _calendar_span(facts, text, date(2026, 12, 29))[2:] == (start, count)
        else:
            with pytest.raises(ValueError):
                _calendar_span(facts, text, date(2026, 12, 29))


@pytest.mark.parametrize("extra", ["昨天的电影取消了", "同学推荐食堂二楼，", "1月12日的旧训练已经取消。"])
def test_source_partition_is_used_for_the_whole_calendar_and_does_not_grant_authority(extra):
    from datetime import date
    from core.profile_extract import _calendar_span
    from tests.test_v2_team_delivery import _fact
    request = "我想请你帮我定下周一到周日每天的三餐，可以吗？"
    raw = extra + request
    def facts(text, active=True):
        return [_scope(text, FOOD, roles=[FOOD], ask_only=not active),
                _fact("period_source", dict(request=request, other=[extra]), text),
                _fact("plan_window", "next_calendar_week", "下周一到周日"),
                _fact("plan_duration", 7, "下周一到周日")]

    today = date(2026, 12, 29)
    assert _calendar_span(facts(raw), raw, today)[2:] == ("2027-01-04", 7)
    for text, active in [(raw, False), (raw + "这份也取消。", True)]:
        with pytest.raises(ValueError):
            _calendar_span(facts(text, active), text, today)
    wrong = facts(raw)
    wrong[-1]["value"] = 5
    with pytest.raises(ValueError):
        _calendar_span(wrong, raw, today)


def test_delegated_author_can_finish_after_the_first_peer_response():
    raw = "安排周六一次快走，请营养师先核对早餐和运动的衔接。"
    c = case(MOVE, FOOD, text=raw)
    c.facts = [_scope(raw, MOVE, FOOD, ask_only=False, delivery="team",
                      plan_change=dict(owner=MOVE, quote="安排周六一次快走"))]
    c.roles[MOVE] = [post("请核对上午的空档。", "check", to=FOOD, revisit=True),
                     _walk(DAYS[3]), post("按早餐后的空档安排。", reply_to=FOOD)]
    c.roles[FOOD] = [post("上午可以，最晚十点半结束。", reply_to=MOVE)]
    c.replies = [_receipt("已按讨论结果安排快走。", 0, 1)] * 2
    state = run(c)
    assert state.published_activity_basis and not state.published_menu_id
    assert not ({"calculate_meal_or_plan", "apply_scoped_meal_revision"} & access(c, FOOD)[1])
    last = [m for role, m in c.seen if role == MOVE][-1]
    assert room(last)["resume_assignment"] and room(last)["mode"] == "plan"


@pytest.mark.parametrize("withdraw", [False, True])
def test_unrelated_withdrawal_cannot_cancel_an_authorized_task(withdraw):
    from datetime import date
    from core.profile_extract import _calendar_span
    from tests.test_v2_team_delivery import _fact
    meal, exercise = "请把下周一到周日的三餐定下来", "训练取消了，我这几天怎么休息？"
    raw = exercise + meal + ("。三餐也取消。" if withdraw else "")
    facts = [_scope(raw, FOOD, MOVE, roles=[FOOD, MOVE], ask_only=False,
                    tasks={FOOD: meal, MOVE: exercise}, plan_change=dict(owner=FOOD, quote=meal)),
             _fact("plan_window", "next_calendar_week", "下周一到周日"),
             _fact("plan_duration", 7, "下周一到周日")]
    if withdraw:
        with pytest.raises(ValueError):
            _calendar_span(facts, raw, date(2026, 12, 29))
    else:
        assert _calendar_span(facts, raw, date(2026, 12, 29))[2:] == ("2027-01-04", 7)


def test_requested_week_is_delivered_while_movement_remains_paused():
    c = prepare()
    s = run(c)
    food, tools = access(c, FOOD)
    assert food["mode"] == "plan" and food["messages"][0]["for_you"] == "invite"
    assert "calculate_meal_or_plan" in tools
    coach, tools = access(c, MOVE)
    assert coach["mode"] == "consult" and "commit_fitness_plan" not in tools
    assert s.published_menu_id and sum(len(day.meals) for day in s.final_plan.meal_plan.daily_plans.values()) == 21
    assert not s.final_plan.exercise_and_schedule and s.entry_profile["hold_activity"]
    assert group_thread(decode_turn(encode_turn(s))) == group_thread(s)
    assert s.final_plan.reply_source == "team_model" and "三餐已安排，运动暂缓" in s.final_plan.summary_markdown


@pytest.mark.parametrize("reply,accepted", [
    ("三餐已安排，跑步暂停。请医生评估是否可以恢复跑步。", True),
    ("不建议跑步。", True),
    ("餐单已排好。可以恢复。", False),
    ("已安排跑步。", False),
    ("三餐已安排，训练照旧。", False),
    ("我已帮你预约了医生。", False),
])
def test_delivery_checks_apply_to_the_corresponding_task(reply, accepted):
    c = prepare()
    c.replies = [_receipt(reply, 21)] * 2
    s = run(c)
    assert (s.final_plan.reply_source == "team_model") == accepted
    assert s.published_menu_id and not s.final_plan.exercise_and_schedule
    if not accepted:
        assert reply not in s.final_plan.summary_markdown and "运动安排暂缓" in s.final_plan.summary_markdown


@pytest.mark.parametrize("domain,history,reverse", [
    ("knee", "我膝盖旧伤", False), ("ankle", "右脚踝以前扭伤过", True),
])
def test_history_does_not_invalidate_current_review_or_erase_safety_hold(domain, history, reverse):
    from tests.test_v2_team_delivery import _fact
    from tools.planning_review import review_request
    from core.schemas import BlackboardContext

    current = "医生让我暂停锻炼"
    c = prepare()
    c.text = history + "，" + c.text
    c.facts = [_scope(c.text, FOOD, MOVE, RISK, safety="required", ask_only=False, delivery="team"),
               _fact("constraints", [history, current], history + "，" + current)]
    observations = [
        dict(domain=domain, subject="self", timing="historical", source_path="constraints.0", source_value=history),
        dict(domain=domain, subject="self", timing="current", source_path="constraints.1", source_value=current),
    ]
    if reverse:
        observations.reverse()
    c.roles[RISK].insert(0, _command("validate_health_observations", observations=observations))
    s = run(c)
    risk = s.artifacts[0]
    meta = risk.structured_artifact.assessment_metadata
    assert [row["observation"]["source_path"] for row in meta["confirmed_findings"]] == ["constraints.1"]
    assert risk.structured_artifact.contraindicated_movements and "commit_fitness_plan" not in access(c, MOVE)[1]
    assert s.published_menu_id and sum(len(day.meals) for day in s.final_plan.meal_plan.daily_plans.values()) == 21
    assert not s.final_plan.exercise_and_schedule and s.entry_profile["hold_activity"]
    profile = s.profile.model_copy(update={"plan_days": None})
    context = BlackboardContext(round_index=1, memory_hints={"planning_review": review_request(s)})
    assert verified_risk(profile, risk, frozenset(), context=context)
    # Even the superseded receipt must match the source on independent replay.
    meta["tool_trace"][0]["result"]["findings"][int(reverse)]["claim"] = "篡改历史回执"
    assert not verified_risk(profile, risk, frozenset(), context=context)


def test_diet_cannot_use_the_review_of_another_scope_or_an_unrelated_successful_receipt():
    c = prepare(diet="defer")
    s = run(c)
    food, tools = access(c, FOOD)
    assert food["mode"] == "consult" and "calculate_meal_or_plan" not in tools
    assert not s.published_menu_id and not s.final_plan.meal_plan
    assert s.artifact_support[s.artifacts[0].artifact_id]


def test_schedule_can_be_reviewed_while_a_meal_needs_professional_verification():
    c = case(FOOD, MOVE, RISK, text="我有特殊的进食要求，帮我安排三餐，周六快走十分钟。")
    c.facts = [_scope(c.text, FOOD, MOVE, RISK, safety="required", ask_only=False, delivery="team")]
    c.roles[RISK] = [_command("review_planning_scope", quote="特殊的进食要求", diet="defer", movement="routine"),
                     post("饮食限制要再核实。帮忙看看周六的空档。", "check", to=MOVE)]
    c.roles[MOVE] = [_walk(DAYS[3]), post("周六可以留出空档。", reply_to=RISK)]
    c.roles[FOOD] = [post("可以先核对餐盒的配料表。")]
    c.replies = [_receipt("已安排步行，三餐还待核实。", 0, 1)] * 2
    s = run(c)
    assert not s.final_plan.meal_plan and "calculate_meal_or_plan" not in access(c, FOOD)[1]
    assert "commit_fitness_plan" in access(c, MOVE)[1]
    assert len(s.final_plan.exercise_and_schedule.exercise_sessions) == 1


def test_replay_requires_the_current_request_and_evidence():
    from tools.planning_review import review_request
    from core.schemas import BlackboardContext
    c = prepare()
    s = run(c)
    result = s.artifacts[0]
    review = review_request(s)
    # The original review predates the menu's selected period.
    profile = s.profile.model_copy(update={"plan_days": None})
    context = BlackboardContext(round_index=1, memory_hints={"planning_review": review})
    assert verified_risk(profile, result, frozenset(), context=context)
    assert not verified_risk(profile, result, frozenset())
    meta = result.structured_artifact.assessment_metadata
    meta["tool_trace"][0]["result"]["holds"].clear()
    assert not verified_risk(profile, result, frozenset(), context=context)


@pytest.mark.parametrize("supplement", ["consult", "ok", "reassessed"])
def test_an_ordinary_hold_changes_only_after_a_new_assessment_and_active_request(supplement):
    c = prepare()
    first = run(c)
    c.seen = []
    if supplement == "consult":
        raw = "能不能继续锻炼？只聊聊。"
    elif supplement == "ok":
        raw = "我确认，周六排一次快走。"
    else:
        raw = "今天康复科医生已复评，先前的锻炼限制已经解除。周六排一次快走。"
    c.facts = [_scope(raw, MOVE, RISK, safety="required", ask_only=supplement == "consult", delivery="team")]
    extra = ({"reassessment": dict(assessor="康复科医生", time="今天", decision="先前的锻炼限制已经解除")}
             if supplement == "reassessed" else {})
    c.roles[RISK] = ([] if supplement == "consult" else [
        _command("review_planning_scope", quote=raw, movement="routine", **extra)]) + [
        post("请核对之前的活动条件。", "check", to=MOVE)]
    c.roles[MOVE] = ([_walk(DAYS[3])] if extra else []) + [post("先核对周六时间。", reply_to=RISK)]
    c.replies = [_receipt("核对了周六的空档。", 21, int(bool(extra)))] * 2
    later = _trace(c.srv, c.srv.follow_up_chat(first.session_id, raw))
    child = c.srv.store.get(later.session_id)
    assert not first.final_plan.exercise_and_schedule and first.entry_profile["hold_activity"]
    assert bool(child.entry_profile.get("activity_reassessment")) == bool(extra)
    assert bool(child.entry_profile.get("hold_activity")) != bool(extra)
    assert ("commit_fitness_plan" in access(c, MOVE)[1]) == bool(extra)
    assert bool(child.final_plan.exercise_and_schedule) == bool(extra)
