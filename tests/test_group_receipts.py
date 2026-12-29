"""总控只能依据专业工具确认的当前版本交付，入口的意图标签不能覆盖复核结果。"""
import json

import pytest

from core.group_reply import ReplyTarget, resolve_reply, model_reference
from core.schemas import UserHealthProfile
from tests.test_coordinator import DAYS, FOOD, MOVE, Remote, _receipt, _scope, _trace, _week, _payload, offline
from tests.test_team_continuity import _walk
from tests.test_v31_activity import REVIEW
from tools.nutrition_period import PORTION_NOTICE


@pytest.mark.parametrize("offline_failure", [TimeoutError(), "晨读完离吃饭有99分钟，吃完离快走有100分钟。"])
def test_writer_failure_keeps_the_current_calculation_without_masking_the_failure(offline_failure):
    client = Remote()
    service = client.service()
    first = "请排七天的餐单，周六上午快走。"
    client.facts = [_scope(first, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(first), "一周三餐已排好。"]
    client.roles[MOVE] = [_walk(DAYS[3]), "周六上午快走。"]
    client.replies = [_receipt("早餐后再快走，详细时间可在计划中查看。", 21, 1)]
    profile = UserHealthProfile(raw_text=first, fixed_schedule=[
        dict(day_of_week="Sat", start_time="06:20", end_time="06:55", label="晨读", is_fixed=True)])
    prior = _trace(service, service.start_chat(profile))
    menu = next(row for row in prior.artifacts if row.expert_id == FOOD)
    target = ReplyTarget(session_id=prior.session_id, kind="expert", artifact_id=menu.artifact_id,
                         version=menu.artifact_version, meal_date=DAYS[3], meal_slot="breakfast")
    question = "@行动教练 晨读完离吃饭还有多久，吃完离快走呢？"
    client.facts = [_scope(question, MOVE, ask_only=True, delivery="expert")]
    client.roles[MOVE] = [dict(tool=REVIEW, arguments=dict(action="retain", quote=question)),
                          "晨读到早餐空出95分钟，早餐结束到快走相隔75分钟。"]
    client.replies = ([offline_failure] if isinstance(offline_failure, Exception) else
                      [_receipt(offline_failure, 21, 1)] * 2)
    client.seen.clear()
    result = _trace(service, service.follow_up_chat(prior.session_id, question, reply_to=target))
    plan = result.final_plan
    assert plan.reply_source == "checked_summary"
    assert client.order.count("writer") == (1 if isinstance(offline_failure, Exception) else 2)
    assert plan.meal_plan == prior.final_plan.meal_plan
    assert plan.exercise_and_schedule == prior.final_plan.exercise_and_schedule
    text = plan.summary_markdown
    assert text.startswith("**日程工具核对结果**") and "没能完成综合整理" in text
    assert all(w in text for w in ("35 分钟", "120 分钟", "晨读", "快走", PORTION_NOTICE))
    assert not any(w in text for w in ("95分钟", "75分钟", "99分钟", "100分钟"))
    from core.coordinator import checked_schedule_note
    latest = service.store.get(result.session_id)
    latest.self_immediate_alert = True
    assert latest.exercise_reassessment_required
    assert not checked_schedule_note(latest, plan)


@pytest.mark.parametrize("read_only,direct", [(True, False), (False, False), (True, True)])
def test_coordinator_checks_both_intervals_after_actual_retention(read_only, direct):
    client = Remote()
    service = client.service()
    first = "请排七天的餐单，周六上午快走。"
    client.facts = [_scope(first, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(first), "一周三餐已排好。"]
    client.roles[MOVE] = [_walk(DAYS[3]), "周六上午快走。"]
    client.replies = [_receipt("早餐后再快走，详细时间可在计划中查看。", 21, 1)]
    profile = UserHealthProfile(raw_text=first, fixed_schedule=[
        dict(day_of_week="Sat", start_time="06:20", end_time="06:55", label="晨读", is_fixed=True)])
    prior = _trace(service, service.start_chat(profile))
    menu = next(row for row in prior.artifacts if row.expert_id == FOOD)
    target = ReplyTarget(session_id=prior.session_id, kind="expert", artifact_id=menu.artifact_id,
                         version=menu.artifact_version, meal_date=DAYS[3], meal_slot="breakfast")
    question = "@行动教练 晨读完离吃饭还有多久，吃完离快走呢？"
    client.facts = [_scope(question, MOVE, ask_only=read_only, **({"delivery":"expert"} if direct else {}))]
    client.roles[MOVE] = [dict(tool=REVIEW, arguments=dict(action="retain", quote=question)),
                          "晨读到早餐空出35分钟，早餐结束到快走相隔120分钟。"]
    incomplete = "晨读结束后几点开饭还没核实。吃完到快走有120分钟。"
    good = "周六晨读06:55结束，07:30开饭，中间35分钟。早餐08:00结束，离10:00的快走还有120分钟。"
    client.replies = [_receipt(incomplete, 21, 1), _receipt(good, 21, 1)]
    client.seen.clear()
    result = _trace(service, service.follow_up_chat(prior.session_id, question, reply_to=target))
    for role, messages in client.seen:
        if role == MOVE:
            assert _payload(messages, "这次是团队协作")["ask_only"] is True
            tools = {item["name"] for item in json.loads(messages[1]["content"].split("\n", 1)[1])}
            assert REVIEW in tools and "commit_fitness_plan" not in tools
    writers = [messages for role, messages in client.seen if role == "writer"]
    if direct:
        assert not writers
        assert result.final_plan.reply_source == "expert"
        assert result.final_plan.summary_markdown == "晨读到早餐空出35分钟，早餐结束到快走相隔120分钟。"
        assert result.final_plan.meal_plan == prior.final_plan.meal_plan
        assert result.final_plan.exercise_and_schedule == prior.final_plan.exercise_and_schedule
        return
    facts = json.loads(writers[0][1]["content"])["核对"]
    assert [(g["label"], g["minutes"]) for g in facts["cited_schedule"]["gaps"]] == [
        ("晨读", 35), ("快走", 120)]
    assert result.final_plan.meal_plan == prior.final_plan.meal_plan
    assert result.final_plan.exercise_and_schedule == prior.final_plan.exercise_and_schedule
    latest = service.store.get(result.session_id)
    from core.isolation import isolation_status
    from core.group_reply import apply_preference
    context = service._follow_up_context(latest, isolation_status(latest.conflicts, latest.evidences, latest.judgments))
    ref = resolve_reply(service.store, latest, target, prior=context)
    assert ref["state"] == "published" and ref["reviewed_unchanged"]
    assert model_reference(ref)["meal"]["start"] == "07:30"
    edit = {"roles":[FOOD],"ask_only":False}
    apply_preference({"addressed":[FOOD]}, edit, ref)
    assert edit["ask_only"]
    # A missing receipt never authorizes matching on titles, dates or equal-looking meal times.
    context.meal_basis["meals"][0]["start_time"] = "04:59"
    stale = resolve_reply(service.store, latest, target, prior=context)
    assert stale["state"] == "historical" and "start" not in model_reference(stale)["meal"]
    assert len(writers) == 2 and incomplete not in writers[1][0]["content"]
    assert result.final_plan.reply_source == "team_model"
    assert result.final_plan.summary_markdown == good + "\n\n" + PORTION_NOTICE


@pytest.mark.parametrize("text,valid", [
    ("拉伸结束到开饭有25分钟，饭后到排练也是25分钟。", True),
    ("拉伸结束到开饭有25分钟，饭后到排练的间隔还不知道。", False),
    ("拉伸到开饭的时间没核实，饭后距排练25分钟。", False),
    ("拉伸到开饭有25分钟，拉伸结束后等25分钟就能吃到饭。之后还有排练。", False),
    ("拉伸17:35结束，晚餐18:00–18:30，排练18:55开始。", True),
    ("1. 拉伸后到开饭：25分钟（17:35–18:00）\n2. 晚餐结束到排练：25分钟（18:30–18:55）", True),
    ("1. 拉伸后到开饭：25分钟（17:35–18:00）\n2. 晚餐结束到排练：15分钟（18:30–18:55）", False),
])
def test_equal_length_gaps_do_not_justify_omitting_either_side(text, valid):
    from agents.live_fitness import _grounded_meal_answer
    meal = dict(status="current", date=DAYS[3], weekday="周六", slot="dinner", start="18:00", end="18:30",
                activities=[dict(time="17:20–17:35", minutes=15, segments=[dict(time="17:20–17:35", what="拉伸")])],
                gaps=[dict(kind="activity", label="拉伸", start="17:20", end="17:35", side="before", minutes=25),
                      dict(kind="fixed", label="排练", start="18:55", end="20:00", side="after", minutes=25)])
    assert _grounded_meal_answer(text, meal, DAYS[0], require_intervals=True) is valid
