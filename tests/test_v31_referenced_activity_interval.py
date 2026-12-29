"""Only remote completions are replaced. Exercise the live engine and verified read-only delivery."""
import json
from dataclasses import replace

import pytest

from agents.live_fitness import (_grounded_meal_answer, _meal_review_receipt, load_fitness_skill,
                                 reviewed_activity_interval)
from core.coordinator import _reviewed_schedule, checked_schedule_note
from core.group_reply import ReplyTarget
from core.schemas import UserHealthProfile
from tests.test_coordinator import DAYS, FOOD, MOVE, RISK, Remote, _payload, _receipt, _scope, _trace, _week, offline
from tests.test_team_continuity import _walk
from tests.test_v31_activity import REVIEW


DAY = DAYS[3]
SELECTED = dict(date=DAY, meal_slot="breakfast", exercise="快走", start_time="10:00")
QUESTION = "从早饭结束到快走开始隔了多久，先别改？"
CORRECT = "周六早餐 08:00 结束，10:00 开始快走，相隔 120 分钟。原安排没改。"


def _turn(*, selected=SELECTED, question=QUESTION, answer=CORRECT, writer="请确认日期和哪一餐。", quote=None,
          delivery="expert", fixed=None, reference=True):
    client = Remote()
    service = client.service()
    first = "请排七天的餐单，周六上午快走。"
    client.facts = [_scope(first, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(first), "一周三餐已排好。"]
    client.roles[MOVE] = [_walk(DAY), "周六上午快走。"]
    client.replies = [_receipt("早餐后再快走，详细时间可在计划中查看。", 21, 1)]
    profile = UserHealthProfile(raw_text=first, fixed_schedule=fixed or [])
    prior = _trace(service, service.start_chat(profile))
    coach = next(row for row in prior.artifacts if row.expert_id == MOVE)
    target = ReplyTarget(session_id=prior.session_id, kind="expert",
                         artifact_id=coach.artifact_id, version=coach.artifact_version)
    client.facts = [_scope(question, MOVE, ask_only=True, delivery=delivery)]
    args = dict(action="retain", quote=quote or question)
    if selected is not None:
        args["interval"] = selected
    client.roles[MOVE] = [dict(tool=REVIEW, arguments=args), answer]
    client.replies = [writer if isinstance(writer, Exception) else _receipt(writer, 21, 1)] * 2
    client.seen.clear()
    started = service.follow_up_chat(prior.session_id, question, reply_to=target if reference else None)
    state = service.store.get(started.session_id)
    assert service.get_trace(prior.session_id) == prior
    return state, client, prior


def _coach_messages(client):
    return [messages for role, messages in client.seen if role == MOVE]


@pytest.mark.parametrize("mention", ["", "@行动教练 "])
def test_coach_reference_selects_pair_without_a_write_or_extra_model_call(mention):
    state, client, prior = _turn(question=mention + QUESTION)
    assert client.order == ["entry", RISK, MOVE, MOVE]
    assert state.final_plan.reply_source == "expert"
    assert state.final_plan.summary_markdown == CORRECT
    assert state.final_plan.exercise_and_schedule == prior.final_plan.exercise_and_schedule
    assert state.final_plan.meal_plan == prior.final_plan.meal_plan
    assert not state.entry_profile.get("accepted")
    first, last = _coach_messages(client)
    tools = {t["name"]: t["parameters"] for t in _payload(first, "你可以直接自然回答")}
    assert "commit_fitness_plan" not in tools
    assert tools[REVIEW]["properties"]["action"]["enum"] == ["retain", "clarify"]
    schema = tools[REVIEW]["properties"]["interval"]
    assert set(schema["required"]) == set(SELECTED) and not schema["additionalProperties"]
    assert "10:00 快走" in schema["description"]
    assert "引用行动原件核对餐时" in first[0]["content"] and "群聊单餐答疑" not in first[0]["content"]
    reviewed = _payload([last[-1]], "工具执行结果")[0]["result"]["meal_review"]
    assert reviewed == _reviewed_schedule(state, state.final_plan)
    assert reviewed["activity_interval"] and reviewed["gaps"][0]["minutes"] == 120
    assert "remaining_minutes" not in str(reviewed)
    row = state.artifacts[-1]
    assert row.meal_answer_check == "verified" and row.reviewed_activity_pair == SELECTED
    assert row.message_source == "expert"
    assert "reviewed_activity_pair" not in row.structured_artifact.planning_audit
    assert "meal_review" not in state.published_activity_basis
    assert row.structured_artifact.planning_audit["changed_dates"] == []
    assert _grounded_meal_answer(_meal_review_receipt(reviewed), reviewed, state.calendar_today.isoformat())


def test_motion_before_a_meal_uses_other_endpoints_and_transition_directions():
    state, client, _ = _turn(selected={**SELECTED, "meal_slot": "lunch"},
                             question="快走结束后隔了多久吃午饭？",
                             answer="快走10:10结束，12:00吃午餐，相隔110分钟。")
    assert client.order == ["entry", RISK, MOVE, MOVE]
    assert state.final_plan.reply_source == "expert"
    gap = _reviewed_schedule(state, state.final_plan)["gaps"][0]
    assert (gap["side"], gap["minutes"]) == ("before", 110)
    assert [(r["scope"], r["side"]) for r in gap["reserves"]] == [("exercise", "after"), ("meal", "before")]
    assert "110 分钟" in checked_schedule_note(state, state.final_plan)


def test_intervening_fixed_time_does_not_create_spare_minutes_or_reveal_a_private_title():
    fixed = dict(day_of_week="Sat", date=DAY, start_time="08:30", end_time="09:30",
                 label="内部面谈", is_fixed=True)
    state, client, _ = _turn(fixed=[fixed])
    reviewed = _reviewed_schedule(state, state.final_plan)
    assert len(reviewed["gaps"]) == 1 and reviewed["gaps"][0]["minutes"] == 120
    assert "内部面谈" not in str(reviewed) and "remaining_minutes" not in str(reviewed)
    assert "120 分钟" in checked_schedule_note(state, state.final_plan)
    assert "writer" not in client.order


@pytest.mark.parametrize("writer", [TimeoutError(), "无法核实间隔。", "早饭08:00结束，10:00快走，隔了145分钟。"])
def test_failed_writer_keeps_the_verified_clock_difference_and_failure_disclosure(writer):
    state, client, prior = _turn(answer="早餐后多久快走还不知道。", writer=writer)
    assert state.artifacts[-1].message_source == "tool"
    assert client.order.count("writer") == (1 if isinstance(writer, Exception) else 2)
    assert state.final_plan.reply_source == "checked_summary"
    assert state.final_plan.meal_plan == prior.final_plan.meal_plan
    assert state.final_plan.exercise_and_schedule == prior.final_plan.exercise_and_schedule
    text = state.final_plan.summary_markdown
    assert text.startswith("**日程工具核对结果**") and "没能完成综合整理" in text
    assert all(t in text for t in ("08:00", "10:00", "120 分钟"))
    assert not any(t in text for t in ("145分钟", "无法核实间隔", "还不知道", "最多剩"))


def test_correction_uses_the_same_calculation_without_forging_a_coach_answer():
    writer = "快走从10:00开始，早餐08:00吃完，这两者隔了两小时。"
    state, client, _ = _turn(answer="从早餐到快走只有30分钟。", writer=writer)
    assert client.order == ["entry", RISK, MOVE, MOVE, "writer"]
    assert state.artifacts[-1].message_source == "tool"
    assert state.final_plan.reply_source == "team_model"
    assert state.final_plan.summary_markdown.startswith(writer)
    facts = json.loads(client.seen[-1][1][1]["content"])["核对"]
    assert facts["cited_schedule"] == _reviewed_schedule(state, state.final_plan)


@pytest.mark.parametrize("options", [
    {"selected": {**SELECTED, "meal_slot": "dinner"}}, {"selected": {**SELECTED, "date": DAYS[0]}},
    {"selected": {**SELECTED, "exercise": "散步"}}, {"selected": {**SELECTED, "start_time": "10:10"}},
    {"question": "下次运动应该穿什么鞋？"}, {"question": "早餐和午餐分别离快走多远？"},
    {"question": "周日早餐到快走呢？"}, {"question": "明天早饭和快走呢？"},
    {"question": "2027-01-03 早饭和快走呢？"}, {"question": "1月3日早饭和快走呢？"},
    {"question": "早饭到 11:15 的快走隔多久？"}, {"quote": "快走开始隔了多久"},
])
def test_unverifiable_pair_cannot_grant_delivery_or_pass_an_invented_writer_time(options):
    state, client, prior = _turn(**options, writer=CORRECT)
    assert not _reviewed_schedule(state, state.final_plan)
    assert not checked_schedule_note(state, state.final_plan)
    assert state.artifacts[-1].message_source == "tool" and state.artifacts[-1].reviewed_activity_pair == {}
    assert client.order.count("writer") == 2 and state.final_plan.reply_source == "checked_summary"
    assert CORRECT not in state.final_plan.summary_markdown
    assert state.final_plan.meal_plan == prior.final_plan.meal_plan
    assert state.final_plan.exercise_and_schedule == prior.final_plan.exercise_and_schedule


@pytest.mark.parametrize("reference", [True, False])
def test_no_selection_is_inferred_from_the_question_or_the_published_schedule(reference):
    state, client, _ = _turn(reference=reference, selected=None)
    assert not hasattr(state.artifacts[-1], "reviewed_activity_pair")
    assert not _reviewed_schedule(state, state.final_plan)
    first, last = _coach_messages(client)
    tools = {t["name"]: t["parameters"] for t in _payload(first, "你可以直接自然回答")}
    assert ("interval" in tools[REVIEW]["properties"]) == reference
    assert "meal_review" not in _payload([last[-1]], "工具执行结果")[0]["result"]
    assert "引用行动原件核对餐时" not in load_fitness_skill()
    assert "引用行动原件核对餐时" not in load_fitness_skill(meal_question=True)


@pytest.fixture(scope="module")
def released():
    return _turn()[0]


@pytest.mark.parametrize("answer", [
    "快走10:00开始。早餐时间不清楚，无法计算。",
    "早餐08:00吃完，快走10:00开始。",
    "早餐08:00吃完，快走10:00开始，隔了10分钟。",
    "早餐10:00吃完，快走08:00开始，隔了120分钟。",
    "早餐08:00吃完，下午10:00快走，隔了120分钟。",
    "早餐08:00吃完，快走10:00开始，能休息120分钟。",
    "早餐08:00吃完，快走10:00开始，空出120分钟。",
    "早餐08:00吃完，快走10:00开始，最多能歇115分钟。",
    "早餐08:00吃完，快走10:00开始，路上实际用了120分钟。",
    "早餐08:00吃完，快走10:00开始，快走120分钟。",
    CORRECT + "期间没有别的安排。", CORRECT + "你可以恢复运动。",
    CORRECT + "已把快走改到上午。", CORRECT + "已经完成训练。",
    CORRECT + "运动后按计划预留5分钟。", CORRECT + "餐后按计划预留5分钟。",
    CORRECT + "运动前按你说的预留5分钟。", CORRECT + "走路实际只用5分钟。",
    CORRECT + "没法核实间隔。", CORRECT + "快走后肯定能赶上。",
])
def test_duration_ownership_and_read_only_limits(released, answer):
    review = _reviewed_schedule(released, released.final_plan)
    assert not _grounded_meal_answer(answer, review, released.calendar_today.isoformat(), require_intervals=True)


@pytest.mark.parametrize("fault", ["wrong_day", "missing_date", "repeated", "joined", "pending", "no_meal",
                                   "duplicate_meal", "untrusted_field", "bad_type", "expired"])
def test_no_guessing_from_clock_similarity_or_a_segment(released, fault):
    plan = released.artifacts[-1].structured_artifact.model_copy(deep=True)
    menu = released.final_plan.meal_plan.model_copy(deep=True)
    selected, today = dict(SELECTED), released.calendar_today.isoformat()
    workout, meals = plan.exercise_sessions[0], menu.daily_plans[DAY].meals
    if fault == "wrong_day":
        workout.date = DAYS[4]
    elif fault == "missing_date":
        workout.date = None
    elif fault == "repeated":
        plan.exercise_sessions.append(workout.model_copy(update={"date": DAYS[4], "day_of_week": "Sun"}))
    elif fault == "joined":
        plan.exercise_sessions.append(workout.model_copy(update={"label": "散步", "start_time": "10:10",
                                                                "end_time": "10:25"}))
    elif fault == "pending":
        meals[0] = meals[0].model_copy(update={"pending_time": True})
    elif fault == "no_meal":
        meals.pop(0)
    elif fault == "duplicate_meal":
        meals.append(meals[0])
    elif fault == "untrusted_field":
        selected["minutes"] = 120
    elif fault == "bad_type":
        selected["date"] = [DAY]
    elif fault == "expired":
        today = DAYS[4]
    assert not reviewed_activity_interval(released.profile, menu, plan, selected, QUESTION, today)


@pytest.mark.parametrize("fault", [
    "version", "artifact", "origin", "author", "history", "source", "scope", "authorization", "prior_pause",
    "emergency", "risk", "reassessment", "quarantine", "pending", "failed", "degraded", "invalidated",
    "stale_menu", "stale_activity", "prior_transit", "live_transit", "wrong_action", "stale_quote", "eval",
])
def test_delivery_rechecks_authority_and_actual_published_inputs(fault, monkeypatch, released):
    state, plan = released, released.final_plan
    assert _reviewed_schedule(state, plan)
    ref = state.entry_profile["group_reply"]
    prior, current = state.follow_up, state.published_activity_basis
    if fault in ("version", "artifact", "origin", "author", "history", "source"):
        key, value = {"version": ("version", 9), "artifact": ("artifact_id", "not-current"),
                      "origin": ("session_id", "not-current"), "author": ("author", FOOD),
                      "history": ("state", "historical"), "source": ("source", "review")}[fault]
        monkeypatch.setitem(ref, key, value)
    elif fault == "scope":
        monkeypatch.setitem(state.entry_profile["team_scope"], "ask_only", False)
    elif fault == "authorization":
        monkeypatch.setitem(state.entry_profile, "accepted", ["fixed_schedule"])
    elif fault == "prior_pause":
        monkeypatch.setattr(state, "follow_up", replace(prior, exercise_reassessment_required=True))
    elif fault == "emergency":
        monkeypatch.setattr(state, "self_immediate_alert", True)
    elif fault == "risk":
        monkeypatch.setattr(plan, "risk_redlines", ["有未处理的风险"])
    elif fault == "reassessment":
        monkeypatch.setitem(state.entry_profile, "requires_safety_review", True)
    elif fault == "quarantine":
        monkeypatch.setattr(plan, "quarantine_notes", ["尚待核对"])
    elif fault == "pending":
        monkeypatch.setitem(state.entry_profile, "pending_fields", ["时段"])
    elif fault in ("failed", "degraded"):
        monkeypatch.setattr(state.progress, fault, {MOVE})
    elif fault == "invalidated":
        monkeypatch.setattr(state, "invalidated_artifacts", {state.artifacts[-1].artifact_id})
    elif fault == "stale_menu":
        monkeypatch.setitem(prior.meal_basis["meals"][0], "start_time", "05:00")
    elif fault == "stale_activity":
        monkeypatch.setitem(prior.activity_basis["activity"]["exercise_sessions"][0], "start_time", "05:00")
    elif fault in ("prior_transit", "live_transit"):
        monkeypatch.setitem(prior.activity_basis if fault == "prior_transit" else current, "constraints", {})
    elif fault == "wrong_action":
        monkeypatch.setitem(state.artifacts[-1].reviewed_activity_pair, "exercise", "散步")
    elif fault == "stale_quote":
        monkeypatch.setattr(state.profile, "raw_text", "我只想知道跑鞋怎么选。")
    elif fault == "eval":
        monkeypatch.setattr(state, "eval_mode", True)
    assert not _reviewed_schedule(state, plan)
    assert not checked_schedule_note(state, plan)


def _live_input(monkeypatch):
    from agents import live_fitness

    captured = []
    original = live_fitness._activity_interval_menu

    def observe(profile, context, review):
        captured.append((profile.model_copy(deep=True), context.model_copy(deep=True)))
        return original(profile, context, review)

    with monkeypatch.context() as scoped:
        scoped.setattr(live_fitness, "_activity_interval_menu", observe)
        _turn()
    (inputs,) = captured
    return inputs


def test_native_tool_loop_and_independent_action_replay(monkeypatch):
    from tests.test_live_runtime import NativeCompletion
    from tests.test_v31_activity import _native, _request

    profile, context = _live_input(monkeypatch)
    original = context.model_copy(deep=True)
    args = dict(action="retain", quote=QUESTION, interval=SELECTED)
    result, manager = _native(monkeypatch, (profile, context),
                              NativeCompletion(tool_calls=[_request("read", REVIEW, args)]), NativeCompletion(CORRECT))
    assert manager.native_calls == 2 and not manager.text_messages
    assert result.message_source == "expert" and result.chat_message == CORRECT
    assert result.meal_answer_check == "verified" and result.reviewed_activity_pair == SELECTED
    receipt = json.loads(manager.messages[1][-1]["content"])
    assert receipt["status"] == "unchanged" and receipt["meal_review"]["gaps"][0]["minutes"] == 120
    assert original == context


def test_quarantine_stale_health_or_wrong_references_do_not_expose_extra_schema(monkeypatch):
    from agents.fitness_followup import ActivityReview, published_activity
    from agents.live_fitness import _activity_interval_menu

    profile, context = _live_input(monkeypatch)
    basis = published_activity(profile, context, DAYS)
    review = ActivityReview(basis, basis.blocker(profile, context))
    assert _activity_interval_menu(profile, context, review) is not None
    task = context.memory_hints["team_assignment"]
    ref = task["reply_context"]
    previous = context.memory_hints["previous_published_turn"]
    audit = context.latest_artifacts[FOOD].structured_artifact.planning_audit
    for target, key, value in [
        (task, "planning_window", {}), (task, "review_only", True), (task, "revision", True),
        (task, "ask_only", False), (task, "latest_user_change", "换个时间"),
        (task, "coordinator", "course"), (task, "lead", "营养师"),
        (ref, "state", "historical"), (ref, "author", FOOD), (ref, "version", 99),
        (ref, "source", "review"), (ref, "paused_activity", True),
        (previous, "archived_window", True), (previous, "exercise_reassessment_required", True),
        (previous, "actual_activity", True), (previous, "meals", {}),
        (audit, "verification_failed", True), (audit, "recheck_only", False),
        (audit, "delivery_verified", False), (audit, "based_on", {"session_id": "wrong"}),
    ]:
        with monkeypatch.context() as scoped:
            scoped.setitem(target, key, value)
            assert _activity_interval_menu(profile, context, review) is None
    for target, key, value in [
        (review, "blocked", "暂停"), (basis, "changed_fields", ["fixed_schedule"]),
        (context, "quarantined_claims", ["未核实"]), (context, "stale_judgment_ids", ["过期"]),
        (context.latest_artifacts[RISK].structured_artifact, "redlines", ["健康限制"]),
        (profile, "medications", ["待查"]),
    ]:
        with monkeypatch.context() as scoped:
            scoped.setattr(target, key, value)
            assert _activity_interval_menu(profile, context, review) is None


def test_meal_departure_does_not_replace_the_later_planned_walk(released):
    plan = released.artifacts[-1].structured_artifact.model_copy(deep=True)
    menu = released.final_plan.meal_plan.model_copy(deep=True)
    lunch = menu.daily_plans[DAY].meals[1]
    lunch.start_time, lunch.end_time = "11:05", "11:35"
    walk = plan.exercise_sessions[0]
    walk.start_time, walk.end_time, walk.label = "14:00", "14:20", "散步"
    walk.guide.update(before_min=10, after_min=5)
    plan.planning_audit["constraints"]["transitions"] = [
        dict(scope="lunch", before_min=0, after_min=10, source="user", quote="午餐后走十分钟去教室"),
        dict(scope="exercise", before_min=10, after_min=5, source="estimate"),
    ]
    selected = dict(date=DAY, meal_slot="lunch", exercise="散步", start_time="14:00")
    question = "散步只排在下午吗？我想知道从午饭结束到走路隔了多久，先别改。"
    today = released.calendar_today.isoformat()
    checked = reviewed_activity_interval(released.profile, menu, plan, selected, question, today)
    assert checked["gaps"][0]["minutes"] == 145
    assert checked["gaps"][0]["reserves"] == [
        dict(scope="meal", side="after", source="user", minutes=10),
        dict(scope="exercise", side="before", source="estimate", minutes=10),
    ]
    assert "remaining_minutes" not in str(checked) and "教室" not in str(checked)
    answer = "散步在下午14:00–14:20。午餐11:35结束，到14:00开始散步，相隔145分钟。"
    assert _grounded_meal_answer(answer, checked, today)
    assert _grounded_meal_answer(_meal_review_receipt(checked), checked, today)
    assert _grounded_meal_answer(answer + "餐后按你给的时间预留10分钟转场，和散步分开。", checked, today)
    for wrong in [answer.replace("145", "10"), answer.replace("下午", "上午"), answer + "最多能歇125分钟。",
                  answer + "餐后能歇135分钟。", answer + "餐后走路实际用了10分钟。",
                  answer + "餐后按你给的时间预留10分钟转场，运动前也按你给的时间预留10分钟。"]:
        assert not _grounded_meal_answer(wrong, checked, today)
