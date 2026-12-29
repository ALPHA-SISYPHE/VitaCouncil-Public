"""Use real activity validation, group posting and engine replay with an offline transport."""
from copy import deepcopy
import json

import pytest

from core.group_reply import ReplyTarget
from tests.test_coordinator import FOOD, MOVE, Remote, _receipt, _scope, _trace, _week
from tests.test_fitness_followup import DAYS, MENU, _review, _run, continuation, offline
from tests.test_group_discussion_03c import post
from tests.test_live_fitness import call
from tests.test_live_runtime import NativeCompletion
from tests.test_team_continuity import _walk
from tests.test_v31_activity import COMMIT, REVIEW, _native, _request


def _native_step(key, tool, **args):
    return NativeCompletion(tool_calls=[_request(key, tool, args)])


def _ask(continuation, *, read_only=False):
    p, context = continuation
    hints = context.memory_hints
    hints.pop("follow_up_recheck_only")
    if not read_only:
        hints.pop("follow_up_activity_basis")
        hints["previous_published_turn"].pop("activity")
    hints.update(team_assignment=dict(coordinator="VitaCouncil", ask_only=read_only,
                                      addressed_to_you=read_only, review_only=False),
                 group_dialogue={}, group_discussion={
                      "mode": "consult" if read_only else "plan",
                      "respond_to": "check", "messages": [
                          dict(author=FOOD, state="draft", for_you="check", text="早餐和晨练能兼顾吗？")]})
    p.raw_text = "周三和周四早上想跟练。之前的早餐时间能赶上吗？"
    return p, context


def test_partial_submission_does_not_replace_the_coachs_reply_with_a_count(monkeypatch, continuation):
    p, context = _ask(continuation)
    meal = context.latest_artifacts[MENU].structured_artifact.daily_plans[DAYS[1]].meals[0]
    meal.start_time, meal.end_time = "09:15", "09:45"
    proposal = _walk(DAYS[0])["arguments"]
    text = "周三可以保留晨练。周四早餐吃到 09:45，离 10:00 只剩 15 分钟，不够餐后一小时，先不排这场。"
    result, manager = _native(
        monkeypatch, (p, context), _native_step("work", COMMIT, **proposal),
        _native_step("speak", "post_to_group", message=text, action="done", reply_to=FOOD))
    assert manager.native_calls == 2 and result.message_source == "expert"
    assert result.chat_message == text and result.group_post == dict(action="done", reply_to=FOOD)
    assert [s.date for s in result.structured_artifact.exercise_sessions] == [DAYS[0]]
    feedback = json.loads(manager.messages[1][-1]["content"])["discussion"]["days"]
    assert feedback[0]["sessions"] == ["10:00–10:10 快走"]
    assert feedback[1]["sessions"] == []
    assert feedback[1]["post_meal"] == [{"meal_end": "09:45", "guard_until": "10:45"}]
    assert "discussion" not in result.structured_artifact.planning_audit


def test_generic_reference_allows_explaining_a_hypothesis_but_never_writes(monkeypatch, continuation):
    p, context = _ask(continuation, read_only=True)
    p.raw_text = "那我如果把这顿早餐推迟到九点吃完还能跟上吗？"
    context.memory_hints["group_discussion"].pop("respond_to")
    context.memory_hints["team_assignment"]["reply_context"] = {
        "kind": "expert", "author": FOOD, "state": "published", "excerpt": "两天早饭都排好了。"}
    original = deepcopy(context)
    text = "如果九点才吃完，离九点半开练只剩半小时，达不到排程预留的一小时。要跟上就得早点吃完，原表没改。"
    result, manager = _native(
        monkeypatch, (p, context), _native_step("check", REVIEW, action="retain", quote=p.raw_text,
                                                show_dates=[DAYS[1]]),
        _native_step("answer", "post_to_group", message=text, action="done"))
    assert result.chat_message == text and result.message_source == "expert"
    assert result.structured_artifact.planning_audit["turn_outcome"] == "retained"
    assert result.structured_artifact.planning_audit["changed_dates"] == [] and original == context
    assert all(t["function"]["name"] != COMMIT for options in manager.options for t in options["tools"])
    row, = json.loads(manager.messages[1][-1]["content"])["discussion"]["days"]
    assert row["date"] == DAYS[1] and row["post_meal"][0]["guard_until"] == "08:30"


@pytest.mark.parametrize("start", ["07:15", "08:00"])
def test_blocked_slot_keeps_real_explanation_and_rejection_audit(continuation, start):
    p, context = _ask(continuation)
    plan = _walk(DAYS[0])["arguments"]
    plan["sessions"][0]["start_time"] = start
    answer = "早餐和餐后预留挡住了这个时段，没有排上晨练。下午还有连续空档吗？"
    result = _run(p, context, call(COMMIT, plan),
                  call("post_to_group", dict(message=answer, action="ask", reply_to=FOOD)))
    assert result.message_source == "expert" and result.chat_message == answer
    assert result.group_post["action"] == "ask" and result.delivery_review_required
    assert not result.structured_artifact.exercise_sessions
    row, = result.structured_artifact.planning_audit["tool_trace"]
    assert row["result"]["failure_codes"] == ["slot"] and "arguments" not in row


def test_repeated_fabrication_after_timing_failure_gets_a_concrete_tool_receipt(continuation):
    p, context = _ask(continuation)
    plan = _walk(DAYS[0])["arguments"]
    plan["sessions"][0]["start_time"] = "07:55"
    lie = call("post_to_group", dict(message="我已经排好这场训练，绝对安全。", action="revise", to=FOOD))
    result = _run(p, context, call(COMMIT, plan), lie, lie)
    assert result.message_source == "tool" and not getattr(result, "group_post", None)
    assert "餐后 60 分钟" in result.chat_message and "没有新增" in result.chat_message
    assert not result.structured_artifact.exercise_sessions


def test_consultation_cannot_claim_a_new_session_after_valid_review(continuation):
    p, context = _ask(continuation, read_only=True)
    lie = call("post_to_group", dict(message="已经帮你补上两场训练。", action="done"))
    result = _run(p, context, _review(p, "retain"), lie, lie)
    assert result.message_source == "tool" and "均保留" in result.chat_message
    assert "补上" not in result.chat_message and not getattr(result, "group_post", None)
    assert result.structured_artifact.planning_audit["changed_dates"] == []


def test_runtime_correction_keeps_only_the_final_speaker(continuation):
    p, context = _ask(continuation, read_only=True)
    lie = call("post_to_group", dict(message="已经帮你补上两场训练。", action="revise", to=FOOD))
    answer = "早餐后有一小时以上的间隔，原来的晨练不必挪。"
    result = _run(p, context, _review(p, "retain"), lie,
                  call("post_to_group", dict(message=answer, action="done")))
    assert result.message_source == "expert" and result.chat_message == answer
    assert result.group_post == {"action": "done"} and result.delivery_review_required


@pytest.mark.parametrize("lie", [
    "周三和周四都可以完整跟练。",
    "周四正常训练，提前几分钟去就行。",
    "吃完休息十分钟就可以训练。",
    "餐后半小时就能跟完全程。",
])
def test_no_clearance_on_missing_day_or_during_guard(continuation, lie):
    p, context = _ask(continuation)
    proposal = _walk(DAYS[0])["arguments"]
    wrong = call("post_to_group", dict(message=lie, action="done"))
    result = _run(p, context, call(COMMIT, proposal), wrong, wrong)
    assert result.message_source == "tool" and result.chat_message != lie
    assert len(result.structured_artifact.exercise_sessions) == 1
    assert not getattr(result, "group_post", None)


def test_group_can_retry_a_short_window_without_dropping_transit(monkeypatch, continuation):
    p, context = _ask(continuation)
    proposal = _walk(DAYS[0])["arguments"]
    proposal["availability_windows"] = [dict(date=DAYS[0], start_time="08:10", end_time="08:45",
                                              precision="minute")]
    proposal["constraints"]["transitions"] = [
        dict(scope="exercise", before_min=5, after_min=5, source="estimate")]
    proposal["sessions"][0]["start_time"] = "08:15"
    repaired = deepcopy(proposal)
    repaired["sessions"][0]["start_time"] = "08:30"
    answer = "早餐后留到 08:30 再快走，08:40 结束，最后五分钟用来收拾。"
    result, manager = _native(
        monkeypatch, (p, context), _native_step("short", COMMIT, **proposal),
        _native_step("retry", COMMIT, **repaired),
        _native_step("post", "post_to_group", message=answer, action="done"))
    feedback = json.loads(manager.messages[1][-1]["content"])
    assert feedback["available_windows"][DAYS[0]] == [dict(
        start_time="08:30", end_time="08:40", max_duration_min=10, latest_start_time="08:30")]
    assert [s.start_time for s in result.structured_artifact.exercise_sessions] == ["08:30"]
    assert result.chat_message == answer and result.message_source == "expert"
    assert result.delivery_review_required


@pytest.mark.parametrize("status", ["held", "historical", "replaced", "withdrawn"])
def test_obsolete_reference_never_licenses_current_claims(continuation, status):
    p, context = _ask(continuation, read_only=True)
    context.memory_hints["team_assignment"]["reply_context"] = {
        "kind": "expert", "author": FOOD, "state": status}
    invented = "照那张旧餐单，明天早饭推后完全没问题。"
    result = _run(p, context, _review(p, "retain"),
                  call("post_to_group", dict(message=invented, action="done")))
    assert result.message_source == "tool" and invented not in result.chat_message
    assert not getattr(result, "group_post", None)


def test_late_meal_guard_is_explicitly_next_day_and_pending_meals_are_not_evidence(continuation):
    from tools.activity_discussion import timing_feedback
    _, context = continuation
    menu = context.latest_artifacts[MENU].structured_artifact
    first, second = DAYS[:2]
    meal = menu.daily_plans[first].meals[0]
    meal.start_time, meal.end_time = "23:10", "23:38"
    menu.daily_plans[second].meals[0].pending_time = "待确认"
    late, pending = timing_feedback(DAYS, menu, None, [first, second])["days"]
    assert late["post_meal"] == [{"meal_end": "23:38", "guard_until": "次日 00:38"}]
    assert "post_meal" not in pending


def test_engine_publishes_actual_follow_up_on_a_colleague_message():
    client = Remote()
    service = client.service()
    raw = "排一周餐单，周六十点快走。"
    client.facts = [_scope(raw, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(raw), post("周六早餐八点吃完。")]
    client.roles[MOVE] = [_walk(DAYS[3]), post("周六上午快走。")]
    client.replies = [_receipt("详见安排。", 21, 1)]
    prior = client.begin(service, raw)
    menu = next(row for row in prior.artifacts if row.expert_id == FOOD)
    pointer = ReplyTarget(session_id=prior.session_id, kind="expert",
                          artifact_id=menu.artifact_id, version=menu.artifact_version)
    question = "@行动教练 她说的这顿要是吃到九点四十，还能照原来时间走吗？先不改。"
    client.facts = [_scope(question, MOVE, ask_only=True)]
    answer = "如果吃到九点四十，离原定的十点只有二十分钟，达不到餐后一小时的排程间隔，不能照旧开练。原表还没改。"
    client.roles[MOVE] = [dict(tool=REVIEW, arguments=dict(action="retain", quote=question)), post(answer)]
    client.replies = [_receipt("早餐推迟会影响晨练。", 21, 1)] * 2
    trace = _trace(service, service.follow_up_chat(prior.session_id, question, reply_to=pointer))
    coach = next(row for row in trace.artifacts if row.expert_id == MOVE)
    card = trace.group_thread["cards"][coach.artifact_id]
    assert card["public_text"] == answer == coach.chat_message and card["source"] == "expert"
    assert trace.final_plan.meal_plan == prior.final_plan.meal_plan
    assert trace.final_plan.exercise_and_schedule == prior.final_plan.exercise_and_schedule


@pytest.mark.parametrize("route", ["ask", "challenge"])
def test_engine_publishes_concrete_rejection_without_a_fictitious_schedule(route):
    from tests.test_coordinator import RISK
    from tests.test_group_discussion_03c import room
    client = Remote()
    service = client.service()
    raw = "排一周餐单，周三只有早上八点十分到八点半能快走。"
    client.facts = [_scope(raw, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(raw), post("周三早餐八点吃完。还能接着走吗？", "invite", to=MOVE)]
    walk = _walk(DAYS[0])
    walk["arguments"]["sessions"][0]["start_time"] = "08:15"
    walk["arguments"]["availability_windows"] = [dict(date=DAYS[0], start_time="08:10",
                                                       end_time="08:30", precision="minute")]
    answer = "早餐后按排程留到九点，已经错过你能出门的时段，周三没排快走。要保住这段晨练，早餐能再提前吗？"
    if route == "challenge":
        answer = "早餐后按排程留到九点，已经错过你能出门的时段。健康顾问，不吃早餐赶晨练有必要吗？"
        client.roles[RISK] = [post("没必要为了挤出时间跳过早餐。", reply_to=MOVE)]
    client.roles[MOVE] = [walk, post(answer, route, reply_to=FOOD, **({"to": RISK} if route == "challenge" else {}))]
    client.replies = [_receipt("早餐后没有合适的晨练时间。", 21)] * 2
    trace = client.begin(service, raw)
    coach = next(row for row in trace.artifacts if row.expert_id == MOVE)
    card = trace.group_thread["cards"][coach.artifact_id]
    assert card["public_text"] == answer == coach.chat_message and card["source"] == "expert"
    assert card["status"] == "opinion" and "actions" not in card
    assert not coach.structured_artifact.exercise_sessions
    assert trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert coach.delivery_review_required and coach.group_post["action"] == route
    from core import discussion
    assert card["pending_check"]
    assert discussion._message(coach, card) is None
    pending = discussion._message(coach, card, discussion=True)
    assert pending["text"] == answer and pending["pending_check"]
    request = json.loads(next(ms for who, ms in client.seen if who == "writer")[-1]["content"])
    assert any(line.get("text") == answer and line.get("pending_check") for line in request["用户已读的讨论"])
    assert answer not in str(request["同事依据"])
    if route == "challenge":
        from core.group_reply import resolve_reply
        from core.isolation import isolation_status
        target = next(ms for who, ms in client.seen if who == RISK)
        assert room(target)["mode"] == "consult"
        assert any(m.get("text") == answer and m.get("for_you") == route and m.get("pending_check")
                   for m in room(target)["messages"])
        assert all(answer not in m["content"] for m in target if m["role"] == "user")
        step = next(s for s in trace.dispatch_logs if s.target_expert == RISK)
        assert step.coordination["access"] == "consult" and step.coordination["routing"] == "accepted"
        state = service.store.get(trace.session_id)
        context = service._follow_up_context(state, isolation_status(state.conflicts, state.evidences, state.judgments))
        assert answer not in str(context.published.get("recent_dialogue"))
        pointer = ReplyTarget(session_id=trace.session_id, kind="expert",
                              artifact_id=coach.artifact_id, version=coach.artifact_version)
        ref = resolve_reply(None, state, pointer)
        assert ref["pending_check"] and "excerpt" not in ref
