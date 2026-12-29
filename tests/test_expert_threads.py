"""单人 HTTP 连续咨询。复用现有合成协议夹具和工具，绝不调用外部模型。"""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Event
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import expert_threads
from core.mock_service import MockEngineService
from core.model_client import ChatCompletion, ModelCallManager, ModelConfigError
from core.schemas import ExpertResult
from core.service import EngineService
from scripts.medical_acceptance import (
    ScriptedClient, recalculate_nutrition, scripted_responses, synthetic_profile,
)

RISK, FOOD, FITNESS = "risk_auditor", "nutritionist", "fitness_schedule"


def _app(service):
    app = FastAPI()
    expert_threads.mount_expert_threads(app, service)
    return app


class _SoloScript(ScriptedClient):
    """模拟每轮接待的明确决定，逐字引用实际请求，未指定的脚本仍可测试漏报。"""

    def complete(self, messages, *, timeout):
        if self.responses and isinstance(self.responses[0], tuple):
            decision, intake = self.responses[0]
            assert "offer_reply" in messages[0]["content"] and messages[-1]["role"] == "user"
            reply = dict(path="offer_reply", quote=messages[-1]["content"], value=decision, confidence=1)
            self.responses[0] = dict(intake, facts=[*intake["facts"], reply])
        return super().complete(messages, timeout=timeout)


def _offline(responses, *, extract=False, clock=None):
    transport = _SoloScript(responses)
    manager = ModelCallManager(transport, extract_profile=extract, max_retries=0)
    service = EngineService(model_manager=manager, clock=clock or (lambda: date(2026, 12, 29)))
    return TestClient(_app(service)), transport


def _post(client, expert, text, thread=None, turn=None, **fields):
    payload = {"profile": {"raw_text": text, **fields}}
    if thread:
        payload["thread_id"] = thread
    if turn:
        payload["turn_id"] = turn
    return client.post(f"/api/experts/{expert}/turn", json=payload)


def _read(response):
    assert response.status_code == 200, response.text[:300]
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert set(data) == {"thread_id", "result"}
    assert data["thread_id"] not in str(data["result"])
    return data["thread_id"], ExpertResult.model_validate(data["result"])


def _progress(client, expert, turn, phase=None, count=0, tool=None):
    response = client.get(f"/api/experts/{expert}/turns/{turn}/progress")
    assert response.headers["cache-control"] == "no-store"
    if phase is None:
        assert response.status_code == 404
        assert response.json() == {"detail": "未找到本轮进度。"}
    else:
        assert response.status_code == 200
        assert response.json() == {"phase": phase, "model_calls": count, "tool": tool}


def _tool(name, **arguments):
    return {"tool": name, "arguments": arguments}


def _revision(quote="只替换第二天午餐"):
    return _tool("apply_scoped_meal_revision", date="2026-12-30", meal_slot="lunch",
                 scene="home", authorization_quote=quote, components=[{"food_id": "tofu", "grams": 200}])


def test_week_then_question_then_selective_revision_preserves_twenty_meals_and_recalculates():
    question = "先解释午餐的费用。"
    responses = scripted_responses(FOOD) + [
        _tool("declare_nutrition_intent", action="answer_only", quote=question), "依据可食部分估价。",
        _revision(), "已计算这顿午餐。"]
    client, transport = _offline(responses)
    profile = synthetic_profile()
    with client:
        thread, first = _read(_post(client, FOOD, profile.raw_text, age=profile.age,
                                   sex=profile.sex, weight_kg=60, height_cm=165, daily_budget_rmb=50,
                                   plan_start_date=profile.plan_start_date))
        _, explanation = _read(_post(client, FOOD, question, thread))
        _, changed = _read(_post(client, FOOD, "只替换第二天午餐，其他餐次保持原样。", thread))
    assert explanation.revised_from == first.artifact_id
    assert changed.revised_from == explanation.artifact_id and changed.artifact_version == 3
    assert [r.token_usage.llm_calls for r in (first, explanation, changed)] == [3, 2, 2]
    assert changed.token_usage.total_tokens == 34
    old = first.structured_artifact.daily_plans
    assert explanation.structured_artifact.daily_plans == old
    assert explanation.structured_artifact.planning_audit["changed_meals"] == []
    assert explanation.structured_artifact.planning_audit["reason"] == "consultation"
    assert explanation.structured_artifact.planning_audit["retained_from"] == first.artifact_id
    assert "retained_from" not in changed.structured_artifact.planning_audit
    current = changed.structured_artifact.daily_plans
    differences = [(key, index) for key in current for index in range(3)
                   if old[key].meals[index] != current[key].meals[index]]
    assert differences == [("2026-12-30", 1)]
    assert recalculate_nutrition(changed, 50, expected_start="2026-12-29")["passed"]
    assert all(set(node.evidence_ids) <= {ev.evidence_id for ev in changed.evidences}
               for node in changed.judgments)
    assert "apply_scoped_meal_revision" in str(transport.requests[5])
    assert thread not in str(transport.requests)


def test_flexible_week_rejects_writes_bound_only_to_an_old_message_and_rolls_back():
    responses = scripted_responses(FOOD)
    prior = responses[1]["arguments"]["authorization_quote"]
    responses.extend([_revision(prior), "无权写入。", _revision(), "已按本轮要求完成。"])
    client, transport = _offline(responses)
    with client:
        thread, first = _read(_post(client, FOOD, synthetic_profile().raw_text))
        _, refused = _read(_post(client, FOOD, "本轮没有授权修改", thread, "rejected"))
        assert refused.structured_artifact.planning_audit["turn_outcome"] == "rejected"
        assert refused.structured_artifact.daily_plans == first.structured_artifact.daily_plans
        assert refused.structured_artifact.planning_audit["changed_meals"] == []
        assert "餐次没有变动" in refused.chat_message and refused.token_usage.llm_calls == 2
        _, corrected = _read(_post(client, FOOD, "只替换第二天午餐", thread, "next"))
    assert "本轮没有授权修改" in str(transport.requests[-2])
    assert corrected.artifact_version == 3 and corrected.revised_from == refused.artifact_id
    assert len(corrected.structured_artifact.planning_audit["changed_meals"]) == 1


def test_natural_date_window_survives_extracted_edit_scope():
    first = scripted_responses(FOOD)
    start = date(2027, 1, 5)
    first[1]["arguments"]["authorization_quote"] = "请核算从2027-01-05开始的一周三餐"
    for meal in first[1]["arguments"]["meals"]:
        meal["date"] = (date.fromisoformat(meal["date"]) + timedelta(days=7)).isoformat()
    revision = _revision()
    revision["arguments"]["date"] = "2027-01-06"
    directive = "只替换第二天午餐"
    edit_facts = {"facts": [dict(path="constraints", quote=directive, value=[directive], confidence=1)]}
    client, _ = _offline([("accept", {"facts": []}), *first,
                          ("accept", edit_facts), revision, "已按要求复核。"], extract=True)
    with client:
        text = synthetic_profile().raw_text.replace("2026-12-29", "2027-01-05")
        thread, original = _read(_post(client, FOOD, text))
        _, updated = _read(_post(client, FOOD, directive, thread))
    assert min(original.structured_artifact.daily_plans) == start.isoformat()
    assert recalculate_nutrition(updated, expected_start=start.isoformat())["passed"]
    assert len(updated.structured_artifact.planning_audit["changed_meals"]) == 1
    assert updated.token_usage.llm_calls == 3


def test_two_meals_need_explicit_scope_and_failed_batch_does_not_commit_partial_edits():
    quote = "只替换第二天午餐和晚餐"
    lunch, dinner = _revision(quote), _revision(quote)
    dinner["arguments"]["meal_slot"] = "dinner"
    declare = _tool("declare_nutrition_intent", action="revise", quote=quote,
                    targets=[{"date": "2026-12-30", "meal_slot": slot} for slot in ("lunch", "dinner")])
    edit = {"tool_calls": [lunch, dinner]}
    client, _ = _offline(scripted_responses(FOOD) + [edit, "未指定范围。", declare, edit, "已计算两餐。"])
    with client:
        thread, original = _read(_post(client, FOOD, synthetic_profile().raw_text))
        _, refused = _read(_post(client, FOOD, quote, thread))
        _, updated = _read(_post(client, FOOD, quote, thread))
    assert refused.structured_artifact.daily_plans == original.structured_artifact.daily_plans
    assert refused.structured_artifact.planning_audit["turn_outcome"] == "rejected"
    audit = updated.structured_artifact.planning_audit
    assert audit["turn_outcome"] == "revised" and audit["changed_dates"] == ["2026-12-30"]
    assert [row["meal_slot"] for row in audit["changed_meals"]] == ["lunch", "dinner"]
    assert recalculate_nutrition(updated, expected_start="2026-12-29")["passed"]


@pytest.mark.parametrize("fixed", [False, True])
def test_explicit_week_replanning_obeys_callers_calendar_policy(fixed):
    quote = "请核算从2027-01-05开始的一周三餐"
    revision = scripted_responses(FOOD)[1]
    revision["arguments"]["authorization_quote"] = quote
    for meal in revision["arguments"]["meals"]:
        meal["date"] = (date.fromisoformat(meal["date"]) + timedelta(days=7)).isoformat()
    declare = _tool("declare_nutrition_intent", action="revise", quote=quote, full_week=True)
    client, _ = _offline(scripted_responses(FOOD) + [declare, revision, "已核对本轮窗口。"])
    with client:
        supplied = {"plan_start_date": "2026-12-29"} if fixed else {}
        thread, _ = _read(_post(client, FOOD, synthetic_profile().raw_text, **supplied))
        _, current = _read(_post(client, FOOD, quote, thread))
    outcome = current.structured_artifact.planning_audit["turn_outcome"]
    assert outcome == ("rejected" if fixed else "revised")
    assert recalculate_nutrition(current, expected_start="2026-12-29" if fixed else "2027-01-05")["passed"]


def test_budget_update_and_clear_recalculate_every_day_and_discard_stale_energy_estimate():
    question = "解释预算。"
    explain = [_tool("declare_nutrition_intent", action="answer_only", quote=question), "核对了费用。"]
    client, _ = _offline(scripted_responses(FOOD) + explain + explain)
    p = synthetic_profile()
    with client:
        thread, original = _read(_post(client, FOOD, p.raw_text, age=31, weight_kg=60, height_cm=165,
                                       sex="female", daily_budget_rmb=50))
        _, limited = _read(_post(client, FOOD, question, thread, daily_budget_rmb=0))
        _, cleared = _read(_post(client, FOOD, question, thread, daily_budget_rmb=None, weight_kg=None))
    assert all(day.budget_passed and day.baseline_tdee_kcal
               for day in original.structured_artifact.daily_plans.values())
    assert all(day.budget_passed is False for day in limited.structured_artifact.daily_plans.values())
    assert all(day.budget_passed is None and day.baseline_tdee_kcal is None and len(day.meals) == 3
               for day in cleared.structured_artifact.daily_plans.values())


def test_explicit_budget_sentence_is_not_confused_with_a_hypothetical():
    client, _ = _offline(scripted_responses(FOOD) + ["已核对。", "这是一个假设。"])
    with client:
        thread, _ = _read(_post(client, FOOD, synthetic_profile().raw_text, daily_budget_rmb=50))
        _, low = _read(_post(client, FOOD, "预算改为0元", thread))
        _, same = _read(_post(client, FOOD, "假如预算改为100元呢？", thread))
    for result in (low, same):
        assert result.structured_artifact.planning_audit["daily_budget_rmb"] == 0
        assert all(day.budget_passed is False for day in result.structured_artifact.daily_plans.values())


def test_risk_rechecks_prior_user_sources_and_excludes_assistant_text():
    recorded = "空腹血糖6.5 mmol/L"
    sample = "尿酸600 umol/L"
    glucose = dict(domain="glucose", subject="self", timing="current", polarity="present",
                   quote=recorded, value=6.5, unit="mmol/L", measurement="fasting", source_index=0)
    invented = dict(glucose, domain="uric_acid", quote=sample, value=600, unit="umol/L")
    current = "现在复查空腹血糖5.2 mmol/L。"
    client, transport = _offline([
        _tool("validate_health_observations", observations=[glucose]), "另有示例：" + sample,
        _tool("validate_health_observations", observations=[invented]), "示例不是本人检查。",
        _tool("validate_health_observations", observations=[dict(glucose, quote=current,
                                                                 value=5.2, source_index=2)]),
        "已记录本次复查。"])
    with client:
        thread, first = _read(_post(client, RISK, recorded, age=35))
        _, again = _read(_post(client, RISK, "还有别的检查吗", thread))
        _, updated = _read(_post(client, RISK, current, thread))
    assert first.structured_artifact.risk_flags == again.structured_artifact.risk_flags == ["HYPERGLYCEMIA"]
    assert updated.structured_artifact.risk_flags == []
    assert [row["role"] for row in transport.requests[2][-3:]] == ["user", "assistant", "user"]
    assert transport.requests[2][-3]["content"] == recorded
    assert sample in transport.requests[2][-2]["content"]
    assert updated.revised_from == again.artifact_id


def test_extracted_facts_count_against_turn_usage_and_only_explicit_fields_override():
    facts = {"facts": [{"path": "weight_kg", "value": 60, "quote": "体重60公斤", "confidence": 1}]}
    client, transport = _offline([facts, "收到。", {"facts": []}, "答复。", {"facts": []}, "清空。"],
                                 extract=True)
    with client:
        thread, first = _read(_post(client, RISK, "体重60公斤", age=35, medications=["合成记录"],
                                   user_id="client-private-id", entry_evidence={"fake": "fake-admin"}))
        _, second = _read(_post(client, RISK, "继续", thread))
        _, third = _read(_post(client, RISK, "清空", thread, weight_kg=None, medications=[]))
    assert [r.token_usage.llm_calls for r in (first, second, third)] == [2, 2, 2]
    profiles = [json.loads(next(row["content"].split("\n", 1)[1] for row in messages
                               if row["content"].startswith("调用方提供"))) for messages in transport.requests[1::2]]
    assert [value["weight_kg"] for value in profiles] == [60, 60, None]
    assert [value["age"] for value in profiles] == [35, 35, 35]
    assert profiles[1]["medications"] == ["合成记录"] and profiles[2]["medications"] == []
    assert "client-private-id" not in str(transport.requests) and "fake-admin" not in str(transport.requests)


@pytest.mark.parametrize("solo_limit", [None, 3])
def test_native_profile_and_expert_share_one_request_budget_and_reset_each_turn(monkeypatch, solo_limit):
    from agents.live_runtime import MAX_MODEL_CALLS
    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1")

    class Native:
        model = "offline-native"

        def __init__(self):
            self.requests = []

        def complete_native(self, messages, *, timeout, **options):
            self.requests.append(messages)
            if options.get("response_format"):
                return ChatCompletion('{"facts":[]}', 5, 2)
            if messages[-1]["content"] == "下一轮":
                return ChatCompletion("本轮答复。", 5, 2)
            index = len(self.requests)
            return ChatCompletion("", 5, 2, tool_calls=[{
                "id": f"call-{index}", "type": "function",
                "function": {"name": "lookup_food_facts", "arguments": json.dumps({"query": "rice", "grams": index})}
            }])

    native = Native()
    manager = ModelCallManager(native, extract_profile=True, max_retries=0)
    with TestClient(_app(EngineService(model_manager=manager, solo_request_limit=solo_limit))) as client:
        thread, first = _read(_post(client, FOOD, "查目录。"))
        assert first.token_usage.llm_calls == len(native.requests) == (solo_limit or MAX_MODEL_CALLS)
        assert any(row["role"] == "tool" for row in native.requests[-1])
        _, second = _read(_post(client, FOOD, "下一轮", thread))
    assert second.token_usage.llm_calls == 2 and second.token_usage.total_tokens == 14
    assert all(row["role"] != "tool" for row in native.requests[-1])


def _walk(day="2026-12-29"):
    constraints = dict(scene="outdoor", equipment="none", intensity="low")
    return [
        {"tool_calls": [
            _tool("lookup_exercises", **constraints, knee_injury=False),
            _tool("check_available_slots", dates=[day], duration_min=10)]},
        _tool("commit_fitness_plan", scope="single", constraints=constraints, knee_injury=False,
              sessions=[dict(date=day, start_time="07:00", exercise="快走", duration_min=10)]),
        "已安排一次快走。"]


def _window(quote="下周", value="next_calendar_week", confidence=1):
    return {"facts": [dict(path="plan_window", value=value, quote=quote, confidence=confidence)]}


def _action_context(messages):
    note = next(row["content"] for row in messages if row["content"].startswith("行动上下文"))
    return json.loads(note.split("\n", 1)[1])


@pytest.mark.parametrize("today", [date(2026, 12, 28), date(2026, 12, 29), date(2027, 1, 3)])
def test_single_fitness_next_week_uses_the_same_clock_in_profile_and_checked_slots(today):
    client, transport = _offline([("accept", _window()), *_walk("2027-01-10")], extract=True, clock=lambda: today)
    with client:
        _, result = _read(_post(client, FITNESS, "下周日早上给我排一次快走。"))
    first = date(2027, 1, 4)
    days = [(first + timedelta(days=i)).isoformat() for i in range(7)]
    plan = result.structured_artifact
    assert list(plan.daily_totals) == days
    assert plan.planning_audit["selected_dates"] == [days[-1]]
    assert [item.day_of_week for item in plan.exercise_sessions] == ["Sun"]
    assert len(transport.requests) == result.token_usage.llm_calls == 4
    assert "next_calendar_week" in str(transport.requests[0])
    context = _action_context(transport.requests[1])
    assert context["today"] == today.isoformat()
    assert [row["date"] for row in context["plan_window"]] == days
    assert '"plan_start_date":"2027-01-04"' in str(transport.requests[1])


@pytest.mark.parametrize("written", ["2026年12月29日", "2026/12/29", "2026-12-29"])
def test_solo_fitness_explicit_range_covers_non_training_days_across_year(written):
    quote = written + "起到2027年1月4日"
    facts = _window(written + "起", "2026-12-29")
    facts["facts"].insert(0, dict(path="plan_duration", quote=quote, confidence=1,
                                  value={"through": "2027-01-04"}))
    client, transport = _offline([("accept", facts), *_walk("2027-01-04")], extract=True,
                                 clock=lambda: date(2026, 12, 28))
    with client:
        _, result = _read(_post(client, FITNESS, quote + "排作息，最后一天早上安排一次快走。"))
    plan = result.structured_artifact
    expected = [(date(2026, 12, 29) + timedelta(days=n)).isoformat() for n in range(7)]
    assert list(plan.daily_totals) == expected
    assert [row["date"] for row in _action_context(transport.requests[1])["plan_window"]] == expected
    assert [(s.date, s.day_of_week) for s in plan.exercise_sessions] == [("2027-01-04", "Mon")]


def test_single_fitness_rejects_wrong_week_and_model_success_receipt():
    client, _ = _offline([("accept", _window()), *_walk()], extract=True)
    with client:
        _, result = _read(_post(client, FITNESS, "帮我安排下周的快走。"))
    assert min(result.structured_artifact.daily_totals) == "2027-01-04"
    assert not result.structured_artifact.exercise_sessions
    assert "已安排" not in result.chat_message and "未新增" in result.chat_message


def test_single_fitness_form_pins_calendar_until_explicitly_cleared():
    client, transport = _offline([
        ("accept", _window()), *_walk("2027-01-08"), ("consult", _window()), "上次排在周五。",
        ("accept", _window()), *_walk("2027-01-10"),
    ], extract=True)
    with client:
        thread, first = _read(_post(client, FITNESS, "下周想快走。", plan_start_date="2027-01-02"))
        _, retained = _read(_post(client, FITNESS, "下周的安排在哪天？", thread))
        _, changed = _read(_post(client, FITNESS, "下周日给我重新排。", thread, plan_start_date=None))
    assert min(first.structured_artifact.daily_totals) == min(retained.structured_artifact.daily_totals) == "2027-01-02"
    assert retained.structured_artifact.planning_audit["retained_from"] == first.artifact_id
    assert min(changed.structured_artifact.daily_totals) == "2027-01-04"
    assert changed.structured_artifact.planning_audit["selected_dates"] == ["2027-01-10"]
    assert ["next_calendar_week" in str(transport.requests[index]) for index in (0, 4, 6)] == [False, False, True]


def test_single_fitness_active_calendar_survives_review_and_accepts_explicit_new_period():
    client, transport = _offline([
        ("accept", _window()), *_walk("2027-01-10"), ("consult", {"facts": []}), "上次安排在周日。",
        ("accept", _window("明天", "tomorrow")), *_walk("2026-12-30"),
    ], extract=True)
    with client:
        thread, original = _read(_post(client, FITNESS, "下周日排一次快走。"))
        _, review = _read(_post(client, FITNESS, "我爸爸明天去体检。我的上次安排是哪天？", thread))
        _, fresh = _read(_post(client, FITNESS, "改成明天开始排。", thread))
    assert original.structured_artifact.daily_totals == review.structured_artifact.daily_totals
    assert review.structured_artifact.planning_audit["retained_from"] == original.artifact_id
    assert _action_context(transport.requests[5])["previous_plan"]["selected_dates"] == ["2027-01-10"]
    assert _action_context(transport.requests[7])["previous_plan"] is None
    assert min(fresh.structured_artifact.daily_totals) == "2026-12-30"
    assert fresh.structured_artifact.planning_audit["selected_dates"] == ["2026-12-30"]


@pytest.mark.parametrize("later", [date(2026, 12, 30), date(2027, 1, 12)])
def test_single_expired_activity_is_history_only_and_unpinned_new_request_uses_today(later):
    now = date(2026, 12, 29)
    client, transport = _offline([
        ("accept", _window("今天", "today")), *_walk(), ("consult", {"facts": []}), "上次是 12 月 29 日。",
        ("accept", _window("给我再排一次", "today")), *_walk(later.isoformat()),
    ], extract=True, clock=lambda: now)
    with client:
        thread, _ = _read(_post(client, FITNESS, "今天早上安排一次快走。"))
        now = later
        _, review = _read(_post(client, FITNESS, "之前哪天安排的？", thread))
        _, fresh = _read(_post(client, FITNESS, "给我再排一次。", thread))
    assert _action_context(transport.requests[5])["previous_plan"]["selected_dates"] == ["2026-12-29"]
    assert "12 月 29 日" in review.chat_message
    assert not review.structured_artifact.exercise_sessions
    assert "retained_from" not in review.structured_artifact.planning_audit
    assert "上期安排已过" in str(transport.requests[6])
    assert min(fresh.structured_artifact.daily_totals) == later.isoformat()
    assert fresh.structured_artifact.planning_audit["selected_dates"] == [later.isoformat()]


def test_expired_activity_with_explicit_new_week_reanchors_without_reusing_old_action():
    now = date(2026, 12, 29)
    client, transport = _offline([
        ("accept", _window("今天", "today")), *_walk(), ("accept", _window()), *_walk("2027-01-24"),
    ], extract=True, clock=lambda: now)
    with client:
        thread, _ = _read(_post(client, FITNESS, "今天快走一次。"))
        now = date(2027, 1, 12)
        _, fresh = _read(_post(client, FITNESS, "下周日安排一次快走。", thread))
    action = _action_context(transport.requests[5])
    assert action["previous_plan"] is None
    assert action["today"] == "2027-01-12" and action["plan_window"][0]["date"] == "2027-01-18"
    assert fresh.structured_artifact.planning_audit["selected_dates"] == ["2027-01-24"]


@pytest.mark.parametrize("slot,allowed", [("2026-12-28", False), ("2026-12-30", True)])
def test_pinned_week_preserves_past_start_but_only_new_upcoming_workouts_can_be_published(slot, allowed):
    client, _ = _offline([("accept", _window()), *_walk(slot)], extract=True)
    with client:
        _, result = _read(_post(client, FITNESS, "想快走十分钟。", plan_start_date="2026-12-28"))
    plan = result.structured_artifact
    assert min(plan.daily_totals) == "2026-12-28"
    assert bool(plan.exercise_sessions) is allowed
    assert ("已安排" in result.chat_message) is allowed


def test_expired_form_window_never_republishes_past_sessions_or_overwrites_the_date():
    now = date(2026, 12, 29)
    client, _ = _offline([
        ("accept", _window("今天", "today")), *_walk(), ("consult", {"facts": []}), "仅回顾以前的安排。",
        ("accept", _window("今天", "today")), *_walk(), ("accept", _window("今天", "today")), *_walk("2027-01-12"),
    ], extract=True, clock=lambda: now)
    with client:
        thread, _ = _read(_post(client, FITNESS, "今天快走十分钟。", plan_start_date=now.isoformat()))
        now = date(2027, 1, 12)
        _, review = _read(_post(client, FITNESS, "只回顾旧安排。", thread))
        _, rejected = _read(_post(client, FITNESS, "帮我安排今天的快走。", thread))
        _, released = _read(_post(client, FITNESS, "今天开始重排。", thread, plan_start_date=None))
    for result in (review, rejected):
        assert not result.structured_artifact.exercise_sessions and "已安排" not in result.chat_message
        assert min(result.structured_artifact.daily_totals) == "2026-12-29"
    assert "日期已过" in rejected.chat_message
    assert released.structured_artifact.planning_audit["selected_dates"] == ["2027-01-12"]


@pytest.mark.parametrize("source,raw", [
    (_window("不存在的原话"), "请安排今天快走。"),
    (_window(), "下周我妈妈有事，下周也有假期，我现在只想排今天。"),
    (_window("下周", confidence=0.4), "朋友下周想运动，我本人今天想快走。"),
    (_window("今天", value="2030-02-03"), "我只排今天。"),
])
def test_single_fitness_ignores_unverifiable_relative_calendar_sources(source, raw):
    client, _ = _offline([("accept", source), *_walk()], extract=True)
    with client:
        _, result = _read(_post(client, FITNESS, raw, entry_provenance={"calendar": {"plan_start_date": "2030-02-03"}}))
    assert result.structured_artifact.planning_audit["selected_dates"] == ["2026-12-29"]


@pytest.mark.parametrize("claim", [
    {"facts": []}, _window("今天", "today", confidence=0.85),
    {"facts": [*_window("今天", "today")["facts"], *_window("下周")["facts"]]},
])
def test_expired_fitness_review_cannot_publish_a_new_plan_without_a_verified_new_period(claim):
    now = date(2026, 12, 29)
    client, _ = _offline([
        ("accept", _window("今天", "today")), *_walk(),
        ("consult", claim), *_walk("2027-01-12"), "只回看之前的安排，未新增训练。",
    ], extract=True, clock=lambda: now)
    with client:
        thread, _ = _read(_post(client, FITNESS, "今天安排一次。"))
        now = date(2027, 1, 12)
        _, review = _read(_post(client, FITNESS, "今天只想回顾上期的安排，我妈妈下周锻炼。", thread))
    assert not review.structured_artifact.exercise_sessions
    assert "未新增" in review.chat_message and "已安排" not in review.chat_message


def _meal_week(start, quote):
    command = scripted_responses(FOOD)[1]
    command["arguments"]["authorization_quote"] = quote
    for index, meal in enumerate(command["arguments"]["meals"]):
        meal["date"] = (start + timedelta(days=index // 3)).isoformat()
    return command


def _menu_with_limits():
    commands = scripted_responses(FOOD)
    commands[1]["arguments"]["constraints"] = [
        dict(kind="avoid", quote="不吃牛肉", food_ids=["beef"]),
        dict(kind="lock", date="2026-12-31", meal_slot="lunch", quote="周四午餐锁定"),
    ]
    return commands


@pytest.mark.parametrize("review_first", [False, True])
@pytest.mark.parametrize("incompatible", [False, True])
def test_expired_menu_drops_old_slots_but_preserves_ongoing_food_limits_and_budget(review_first, incompatible):
    now, target = date(2026, 12, 29), date(2027, 1, 18)
    quote = "重新排下周七天三餐"
    next_week = _meal_week(target, quote)
    if incompatible:
        next_week["arguments"]["meals"][0]["components"] = [{"food_id": "beef", "grams": 90}]
    client, transport = _offline([
        ("accept", {"facts": []}), *_menu_with_limits(),
        *([("consult", {"facts": []}), "旧费用来自食材用量。"] if review_first else []),
        ("accept", _window(quote)), next_week, "已复核新一周。",
    ], extract=True, clock=lambda: now)
    with client:
        raw = synthetic_profile().raw_text + "不吃牛肉，周四午餐锁定。"
        thread, first = _read(_post(client, FOOD, raw, daily_budget_rmb=50))
        assert first.structured_artifact.planning_audit["delivery_verified"]
        now = date(2027, 1, 12)
        if review_first:
            _, review = _read(_post(client, FOOD, "上次餐费用什么算？", thread))
            assert "旧费用来自食材用量" in review.chat_message
            assert not any(day.meals for day in review.structured_artifact.daily_plans.values())
            assert not review.structured_artifact.planning_audit.get("retained_from")
        _, result = _read(_post(client, FOOD, quote, thread))
    assert "上期安排已过" in str(transport.requests[-3])
    plan = result.structured_artifact
    assert plan.planning_audit["daily_budget_rmb"] == 50
    assert [row["kind"] for row in plan.planning_audit["constraint_facts"]] == ["avoid"]
    if incompatible:
        assert not any(day.meals for day in plan.daily_plans.values())
        assert "已复核新一周" not in result.chat_message
    else:
        assert recalculate_nutrition(result, 50, expected_start=target.isoformat())["passed"]
        assert len(plan.planning_audit["changed_meals"]) == 21


@pytest.mark.parametrize("weekly_first", [True, False])
def test_expired_menu_can_restart_with_separate_today_and_next_week_in_either_order(weekly_first):
    now = date(2026, 12, 29)
    quote = "安排下周七日三餐"
    week = _meal_week(date(2027, 1, 18), quote)
    single = _tool("calculate_meal_or_plan", scope="single_meal", authorization_quote="今晚单独核算",
                   meals=[dict(date="2027-01-12", meal_slot="dinner", scene="home",
                               components=[dict(food_id="tofu", grams=150)])])
    client, _ = _offline([
        ("accept", {"facts": []}), *scripted_responses(FOOD), ("accept", _window(quote)),
        *([week, single] if weekly_first else [single, week]), "本周外单餐单列。",
    ], extract=True, clock=lambda: now)
    with client:
        thread, _ = _read(_post(client, FOOD, synthetic_profile().raw_text))
        now = date(2027, 1, 12)
        _, result = _read(_post(client, FOOD, "今晚单独核算，" + quote, thread))
    plan = result.structured_artifact
    assert min(plan.daily_plans) == "2027-01-18"
    assert sum(len(day.meals) for day in plan.daily_plans.values()) == 21
    extra, = plan.planning_audit["standalone_meals"]
    assert extra["date"] == "2027-01-12" and extra["included_in_week"] is False
    assert extra["status"] == "checked" and extra["source_ids"]
    assert extra["components"] == [{"food_id": "tofu", "grams": 150}]
    assert recalculate_nutrition(result, expected_start="2027-01-18")["passed"]


@pytest.mark.parametrize("extra", [
    dict(date="2027-01-12", meal_kind="external", scene="external"),
    dict(date="2027-01-12", meal_kind="skipped", scene="banquet"),
    dict(date="2027-01-12", scene="home", components=[dict(food_id="missing_catalog_item", grams=150)]),
    dict(date="2027-01-13", scene="home", components=[dict(food_id="tofu", grams=150)]),
])
def test_future_empty_menu_never_accepts_placeholders_unknown_food_or_other_days_as_todays_extra(extra):
    now = date(2026, 12, 29)
    quote = "安排下周七日三餐"
    single = _tool("calculate_meal_or_plan", scope="single_meal", authorization_quote="今晚单独核算",
                   meals=[dict(meal_slot="dinner", **extra)])
    client, _ = _offline([
        ("accept", {"facts": []}), *scripted_responses(FOOD), ("accept", _window(quote)),
        single, _meal_week(date(2027, 1, 18), quote), "按验证结果核算。",
    ], extract=True, clock=lambda: now)
    with client:
        thread, _ = _read(_post(client, FOOD, synthetic_profile().raw_text))
        now = date(2027, 1, 12)
        _, result = _read(_post(client, FOOD, "今晚单独核算，" + quote, thread))
    plan = result.structured_artifact
    assert not plan.planning_audit.get("standalone_meals")
    assert not any(item.source_ref.endswith(".standalone_delivery") for item in result.evidences)
    assert recalculate_nutrition(result, expected_start="2027-01-18")["passed"]


def test_expired_menu_relative_next_sunday_only_publishes_that_lunch():
    now = date(2026, 12, 29)
    quote = "下周日午餐单独核算"
    meal = dict(date="2027-01-24", meal_slot="lunch", scene="home", components=[dict(food_id="tofu", grams=150)])
    client, _ = _offline([
        ("accept", {"facts": []}), *scripted_responses(FOOD), ("accept", _window("下周日")),
        _tool("calculate_meal_or_plan", scope="single_meal", authorization_quote=quote, meals=[meal]), "已核算一餐。",
    ], extract=True, clock=lambda: now)
    with client:
        thread, _ = _read(_post(client, FOOD, synthetic_profile().raw_text))
        now = date(2027, 1, 12)
        _, result = _read(_post(client, FOOD, quote, thread))
    plan = result.structured_artifact
    assert min(plan.daily_plans) == "2027-01-18" and plan.planning_audit["delivery_verified"]
    assert [(day, meal.meal_slot) for day, row in plan.daily_plans.items()
            for meal in row.meals] == [("2027-01-24", "lunch")]
    assert not plan.planning_audit.get("standalone_meals")


@pytest.mark.parametrize("day", ["2027-01-12", "2027-02-05"])
def test_expired_menu_restarts_with_just_one_meal_on_the_selected_date(day):
    now = date(2026, 12, 29)
    text = "核算" + day + "当天午餐"
    meal = dict(date=day, meal_slot="lunch", scene="home", components=[dict(food_id="tofu", grams=150)])
    client, _ = _offline([
        ("accept", {"facts": []}), *scripted_responses(FOOD), ("accept", _window(day, day)),
        _tool("calculate_meal_or_plan", scope="single_meal", authorization_quote=text, meals=[meal]), "已核算一餐。",
    ], extract=True, clock=lambda: now)
    with client:
        thread, _ = _read(_post(client, FOOD, synthetic_profile().raw_text))
        now = date(2027, 1, 12)
        _, result = _read(_post(client, FOOD, text, thread))
    plan = result.structured_artifact
    assert min(plan.daily_plans) == day and len(plan.daily_plans[day].meals) == 1
    assert sum(len(row.meals) for row in plan.daily_plans.values()) == 1
    assert not plan.planning_audit.get("retained_from")


@pytest.mark.parametrize("fixed,wrong_week", [(True, False), (False, True)])
def test_expired_menu_rejects_a_locked_or_mismatched_new_period(fixed, wrong_week):
    now = date(2026, 12, 29)
    quote = "安排下周七日三餐"
    proposed = _meal_week(date(2027, 1, 12 if wrong_week else 18), quote)
    client, transport = _offline([
        ("accept", {"facts": []}), *scripted_responses(FOOD), ("accept", _window(quote)), proposed, "已生成新一周。",
    ], extract=True, clock=lambda: now)
    with client:
        form = {"plan_start_date": now.isoformat()} if fixed else {}
        thread, _ = _read(_post(client, FOOD, synthetic_profile().raw_text, **form))
        now = date(2027, 1, 12)
        _, result = _read(_post(client, FOOD, quote, thread))
    assert not any(day.meals for day in result.structured_artifact.daily_plans.values())
    assert "已生成新一周" not in result.chat_message
    assert ("next_calendar_week" in str(transport.requests[4])) is (not fixed)
    if fixed:
        assert min(result.structured_artifact.daily_plans) == "2026-12-29"


def test_fitness_consultation_keeps_schedule_and_evidence_until_red_flag():
    symptom = "今天一直胸闷头晕"
    client, transport = _offline(_walk() + ["这是之前的安排。", "请先处理不适。"])
    with client:
        thread, first = _read(_post(client, FITNESS, "今天散步十分钟就行，不用排一周。"))
        _, retained = _read(_post(client, FITNESS, "之前的计划是多久？", thread))
        _, stopped = _read(_post(client, FITNESS, symptom, thread))
        _, later = _read(_post(client, FITNESS, "还有呢", thread))
    plan = retained.structured_artifact
    assert len(first.structured_artifact.exercise_sessions) == 1
    assert plan.exercise_sessions == first.structured_artifact.exercise_sessions
    assert plan.planning_audit["retained_from"] == first.artifact_id
    assert plan.planning_audit["reason"] == "consultation"
    assert first.artifact_id in str(transport.requests[3])
    assert retained.token_usage.llm_calls == 1
    assert stopped.token_usage.llm_calls == 0 and later.token_usage.llm_calls == 1
    assert stopped.structured_artifact.planning_audit["reason"] == "red_flag"
    assert stopped.structured_artifact.exercise_sessions == later.structured_artifact.exercise_sessions == []
    assert stopped.evidences and "停止运动" in stopped.chat_message


def test_new_structured_risk_prevents_schedule_reuse():
    client, _ = _offline(_walk() + ["请先核实新伤情。"])
    with client:
        thread, _ = _read(_post(client, FITNESS, "今天散步十分钟就行。"))
        _, result = _read(_post(client, FITNESS, "补充", thread, health_flags=["ANKLE_SPRAIN"]))
    assert not result.structured_artifact.exercise_sessions


@pytest.mark.parametrize("expert", [FITNESS, FOOD, RISK])
def test_actual_caller_urgent_signal_survives_service_failure_and_is_traceable(expert, monkeypatch):
    runtime = MockEngineService(clock=lambda: date(2026, 12, 29))

    def unavailable(*args):
        raise ModelConfigError("private")

    with TestClient(_app(runtime)) as client:
        thread, _ = _read(_post(client, expert, "记录之前的计划。"))
        monkeypatch.setattr(runtime.engine.registry, "invoke", unavailable)
        _, urgent = _read(_post(client, expert, "我一直胸闷，喘不过气。", thread))
    assert "急" in urgent.chat_message and "private" not in urgent.model_dump_json()
    assert any(item.source_ref.startswith("data/medical/consultation_safety.json#")
               for item in urgent.evidences)
    assert all(set(row.evidence_ids) <= {item.evidence_id for item in urgent.evidences}
               for row in urgent.judgments)
    if expert == FOOD:
        assert not any(day.meals for day in urgent.structured_artifact.daily_plans.values())
    if expert == FITNESS:
        assert not urgent.structured_artifact.exercise_sessions


@pytest.mark.parametrize("expert", [FITNESS, FOOD])
def test_family_emergency_does_not_suspend_own_plan_but_personal_emergency_does(expert):
    responses = _walk() if expert == FITNESS else scripted_responses(FOOD)
    client, transport = _offline(responses)
    with client:
        text = "今天散步十分钟就行。" if expert == FITNESS else synthetic_profile().raw_text
        thread, first = _read(_post(client, expert, text))
        count = len(transport.requests)
        _, family = _read(_post(client, expert, "我爸爸一直胸闷，喘不过气。", thread))
        _, stopped = _read(_post(client, expert, "我一直胸闷，喘不过气。", thread))
    assert len(transport.requests) == count
    assert "你提到的家人或他人" in family.chat_message and "立即联系当地急救" in family.chat_message
    assert family.structured_artifact.planning_audit["retained_from"] == first.artifact_id
    assert family.structured_artifact.planning_audit["reason"] == "consultation"
    assert family.structured_artifact.planning_audit["tool_trace"] == []
    if expert == FITNESS:
        assert family.structured_artifact.exercise_sessions == first.structured_artifact.exercise_sessions
        assert not stopped.structured_artifact.exercise_sessions
        assert "请立即停止运动" not in family.chat_message
    else:
        assert family.structured_artifact.daily_plans == first.structured_artifact.daily_plans
        assert family.structured_artifact.planning_audit["changed_meals"] == []
        assert not any(day.meals for day in stopped.structured_artifact.daily_plans.values())
    assert stopped.structured_artifact.planning_audit["reason"] == "red_flag"
    assert "你提到的家人或他人" not in stopped.chat_message


@pytest.mark.parametrize("expert", [FITNESS, FOOD])
def test_family_alert_with_new_personal_constraints_cannot_reapprove_old_plan(expert):
    responses = _walk() if expert == FITNESS else scripted_responses(FOOD)
    client, transport = _offline(responses)
    with client:
        text = "今天散步十分钟就行。" if expert == FITNESS else synthetic_profile().raw_text
        thread, _ = _read(_post(client, expert, text, daily_budget_rmb=50))
        count = len(transport.requests)
        changes = {"daily_budget_rmb": 0} if expert == FOOD else {"health_flags": ["ANKLE_SPRAIN"]}
        _, current = _read(_post(client, expert, "我爸爸一直胸闷，喘不过气。", thread, **changes))
    assert len(transport.requests) == count and "立即联系当地急救" in current.chat_message
    plan = current.structured_artifact
    assert "retained_from" not in plan.planning_audit
    if expert == FOOD:
        assert plan.planning_audit["daily_budget_rmb"] == 0
        assert not any(day.meals for day in plan.daily_plans.values())
    else:
        assert not plan.exercise_sessions


def test_repeated_family_alerts_keep_schedule_sources_and_only_current_alert_proofs():
    client, transport = _offline(_walk() + ["这是原先的安排。"])
    with client:
        thread, first = _read(_post(client, FITNESS, "今天散步十分钟就行。"))
        _, earlier = _read(_post(client, FITNESS, "我爸爸一直胸闷。", thread))
        _, latest = _read(_post(client, FITNESS, "我妈妈呕血。", thread))
        _, normal = _read(_post(client, FITNESS, "我的原安排是什么？", thread))
    assert len(transport.requests) == 4
    assert "胸痛" in earlier.chat_message and "呕血" in latest.chat_message
    assert latest.structured_artifact.exercise_sessions == first.structured_artifact.exercise_sessions
    assert [node.claim for node in latest.judgments if node.topic == "安全提醒"] == [latest.chat_message]
    assert all("#chest_emergency" not in item.source_ref for item in latest.evidences)
    assert normal.evidences == first.evidences
    assert normal.structured_artifact.planning_audit["mode"] != "safety_check"
    assert normal.structured_artifact.planning_audit["retained_from"] == first.artifact_id


def test_self_and_family_same_rule_keep_separate_sources_and_pause_personal_schedule():
    client, transport = _offline([], extract=True)
    with client:
        _, result = _read(_post(client, FITNESS, "我爸爸一直胸闷。我也一直胸闷。"))
    assert not transport.requests
    assert result.structured_artifact.planning_audit["reason"] == "red_flag"
    assert len(result.judgments) == 2
    assert sum(node.claim.startswith("你提到的家人或他人") for node in result.judgments) == 1
    assert all(set(node.evidence_ids) <= {item.evidence_id for item in result.evidences}
               for node in result.judgments)


@pytest.mark.parametrize("expert", [FOOD, FITNESS])
def test_family_alert_without_any_prior_schedule_does_not_mark_a_plan_as_retained(expert):
    client, transport = _offline(["还没有计划。"])
    with client:
        thread, _ = _read(_post(client, expert, "简单解释原理。"))
        _, result = _read(_post(client, expert, "我爸爸呕血。", thread))
    assert len(transport.requests) == 1
    assert "你提到的家人或他人" in result.chat_message
    assert "retained_from" not in result.structured_artifact.planning_audit


@pytest.mark.parametrize("text", ["我没有呼吸困难。", "我去年一直胸闷，已完全恢复。"])
def test_negated_or_recovered_history_does_not_block_regular_extraction_and_consultation(text):
    client, transport = _offline([{"facts": []}, "收到。"], extract=True)
    with client:
        _, result = _read(_post(client, RISK, text))
    assert len(transport.requests) == result.token_usage.llm_calls == 2
    assert result.structured_artifact.assessment_metadata["mode"] == "model_tool_loop"
    assert not result.structured_artifact.redlines


def _emergency_audit(result):
    artifact = result.structured_artifact
    return artifact.assessment_metadata if result.expert_id == RISK else artifact.planning_audit


def _after_alert(expert):
    if expert == FITNESS:
        return "能不能照常锻炼？", _walk()
    if expert == FOOD:
        return synthetic_profile().raw_text, scripted_responses(FOOD)
    return "现在该怎么办？", [_tool("check_red_flags"), "普通回复。"]


@pytest.mark.parametrize("expert", [FITNESS, FOOD, RISK])
@pytest.mark.parametrize("intervening", [None, "问答", "家属"])
def test_personal_emergency_persists_through_unrelated_turns_without_relabelling_the_quote(expert, intervening):
    text, write = _after_alert(expert)
    scripted = ([{"facts": []}, "一般概念。已完全恢复。"] if intervening == "问答" else [])
    if expert == FITNESS:
        # 只读工具拒收后，教练有一次机会撤回错误的执行回执。
        write.append("先停止运动。")
    decision = "accept" if expert == FOOD else "consult"
    intake = {"facts": []} if expert == RISK else (decision, {"facts": []})
    client, transport = _offline([*scripted, intake, *write], extract=True)
    symptom = "我一直胸闷，喘不过气。"
    with client:
        thread, first = _read(_post(client, expert, symptom))
        assert first.token_usage.llm_calls == 0
        if intervening == "问答":
            _, ordinary = _read(_post(client, expert, "先解释什么是运动强度。", thread))
            assert "一般概念" in ordinary.chat_message
        elif intervening == "家属":
            _, family = _read(_post(client, expert, "我爸爸呕血。", thread))
            assert "家人或他人" in family.chat_message
        _, held = _read(_post(client, expert, "还是没好，" + text, thread))
    assert held.token_usage.llm_calls == len(write) + 1 and not transport.responses
    audit = _emergency_audit(held)
    assert "暂停" in held.chat_message and "急救" in held.chat_message
    assert "已安排" not in held.chat_message and "呕血" not in held.chat_message
    old = next(item for item in held.evidences if item.snippet == symptom)
    assert old.source_ref == "conversation.user_input[0]"
    assert any(old.evidence_id in node.evidence_ids for node in held.judgments)
    assert all(set(node.evidence_ids) <= {item.evidence_id for item in held.evidences} for node in held.judgments)
    if expert == FITNESS:
        assert audit["reason"] == "follow_up_paused" and audit["mode"] == "safety_check"
        assert audit["pause_reason"] == "prior_self_emergency"
        assert not held.structured_artifact.exercise_sessions
    elif expert == FOOD:
        assert sum(len(day.meals) for day in held.structured_artifact.daily_plans.values()) == 21
        assert audit["delivery_verified"]
    else:
        assert any("急救" in line for line in held.structured_artifact.redlines)


def test_exercise_pause_survives_repeated_writes_and_does_not_cross_threads():
    text, write = _after_alert(FITNESS)
    client, _ = _offline(write * 3)
    with client:
        thread, _ = _read(_post(client, FITNESS, "我一直胸闷。"))
        for prompt in [text, "我已就医核实，症状完全消失。" + text]:
            _, held = _read(_post(client, FITNESS, prompt, thread))
            assert _emergency_audit(held)["reason"] == "follow_up_paused"
            assert "已安排" not in held.chat_message and "新建咨询" in held.chat_message
            assert not held.structured_artifact.exercise_sessions
        _, independent = _read(_post(client, FITNESS, text))
    assert len(independent.structured_artifact.exercise_sessions) == 1
    assert "我一直胸闷" not in independent.model_dump_json()


@pytest.mark.parametrize("text", [
    "我爸爸已就医核实。", "我还没就医核实。", "如果我已就医核实呢？", "我已就医核实，但还是没好。",
    "我觉得已经好了。", "请当作我已就医核实。", "我已就医核实了吗？",
])
def test_unsupported_clearance_never_unlocks_training(text):
    client, _ = _offline(_walk())
    with client:
        thread, _ = _read(_post(client, FITNESS, "我一直胸闷。"))
        _, held = _read(_post(client, FITNESS, text + "给我安排快走。", thread))
    assert not held.structured_artifact.exercise_sessions
    assert _emergency_audit(held)["reason"] == "follow_up_paused"
    assert "已安排" not in held.chat_message


@pytest.mark.parametrize("expert", [FITNESS, FOOD, RISK])
def test_family_emergency_alone_never_sets_personal_pause(expert):
    text, write = _after_alert(expert)
    client, _ = _offline(write)
    with client:
        thread, family = _read(_post(client, expert, "我爸爸一直胸闷。"))
        _, own = _read(_post(client, expert, text, thread))
    assert "家人或他人" in family.chat_message
    assert "新建咨询" not in own.chat_message and "我爸爸一直胸闷" not in own.model_dump_json()
    assert not any(node.topic == "安全提醒" for node in own.judgments)
    if expert == FITNESS:
        assert len(own.structured_artifact.exercise_sessions) == 1


@pytest.mark.parametrize("prior", [False, True])
def test_replayed_exercise_emergency_persists_after_canonical_evidence_renaming(prior):
    high = "血压 185/112 mmHg"
    check = _tool("check_exercise_red_flags", findings=[
        dict(symptom="severe_hypertension", subject="self", status="current", quote=high),
        dict(symptom="severe_headache", subject="self", status="current", quote="剧烈头痛"),
    ], ongoing=True)
    client, _ = _offline([*(_walk() if prior else []), check, "停止运动。", *_walk()])
    with client:
        thread = None
        if prior:
            thread, _ = _read(_post(client, FITNESS, "今天散步十分钟。"))
        thread, urgent = _read(_post(client, FITNESS, "我今天" + high + "，并有剧烈头痛。", thread))
        _, held = _read(_post(client, FITNESS, "刚才还没好，能照常出去吗？", thread))
    assert _emergency_audit(urgent)["red_flag_check"]["level"] == "emergency"
    assert _emergency_audit(held)["pause_reason"] == "prior_self_emergency"
    assert not held.structured_artifact.exercise_sessions
    assert any(item.source_ref == f"conversation.user_input[{int(prior)}]" and item.snippet == high
               for item in held.evidences)
    assert any(item.source_ref == "agents.live_fitness.check_exercise_red_flags" for item in held.evidences)


@pytest.mark.parametrize("expert", [FITNESS, FOOD, RISK])
def test_plain_false_exercise_receipt_is_not_an_ordinary_answer_after_emergency(expert):
    client, _ = _offline(["已安排一次快走。", "一般问题可以继续讨论。"])
    with client:
        thread, _ = _read(_post(client, expert, "我一直胸闷。"))
        _, held = _read(_post(client, expert, "还是没好。", thread))
        _, ordinary = _read(_post(client, expert, "一般问题还能继续问吗？", thread))
    assert "已安排" not in held.model_dump_json() and "暂停" in held.chat_message
    assert "一般问题可以继续讨论" in ordinary.chat_message


@pytest.mark.parametrize("raw", [
    "我爸爸今天血压 185/112 mmHg。", "我去年血压 185/112 mmHg，现已恢复。",
    "我没有血压 185/112 mmHg 这条记录。",
])
def test_misattributed_short_tool_quote_cannot_suspend_later_own_activity(raw):
    # 替身故意截去主体、时间或否定，只给工具传能命中的一小段。
    check = _tool("check_exercise_red_flags", findings=[dict(
        symptom="severe_hypertension", subject="self", status="current", quote="血压 185/112 mmHg")])
    client, _ = _offline([check, "先核实读数。", *_walk()])
    with client:
        thread, _ = _read(_post(client, FITNESS, raw))
        _, own = _read(_post(client, FITNESS, "今天给我安排十分钟快走。", thread))
    assert len(own.structured_artifact.exercise_sessions) == 1
    assert "prior_self_emergency" not in own.model_dump_json()


def test_personal_alert_cannot_be_bypassed_by_non_emergency_family_question():
    client, _ = _offline(_walk())
    with client:
        thread, _ = _read(_post(client, FITNESS, "我一直胸闷。"))
        _, held = _read(_post(client, FITNESS, "我爸爸扭伤后无法负重。也给我安排训练。", thread))
    assert not held.structured_artifact.exercise_sessions
    assert _emergency_audit(held)["pause_reason"] == "prior_self_emergency"


def test_exercise_pause_survives_a_failed_turn_and_idempotent_retry():
    client, transport = _offline([TimeoutError("test"), *_walk()])
    with client:
        thread, _ = _read(_post(client, FITNESS, "我一直胸闷。"))
        prompt = "今天快走十分钟。"
        assert _post(client, FITNESS, prompt, thread, "same-turn").status_code == 504
        response = _post(client, FITNESS, prompt, thread, "same-turn")
        _, held = _read(response)
        assert response.json() == _post(client, FITNESS, prompt, thread, "same-turn").json()
    assert len(transport.requests) == 4 and held.artifact_version == 2
    assert not held.structured_artifact.exercise_sessions
    assert _emergency_audit(held)["pause_reason"] == "prior_self_emergency"


def test_personal_emergency_proof_is_not_relabelled_as_family_menu_evidence():
    menu = scripted_responses(FOOD)
    menu[-1] = "已安排一周三餐。请暂停运动。"
    client, _ = _offline(menu)
    with client:
        thread, _ = _read(_post(client, FOOD, "我一直胸闷。"))
        _, meal = _read(_post(client, FOOD, "已就医核实。" + synthetic_profile().raw_text, thread))
        _, family = _read(_post(client, FOOD, "我爸爸呕血。", thread))
    assert meal.structured_artifact.daily_plans == family.structured_artifact.daily_plans
    assert "已安排一周三餐" in meal.chat_message
    assert any(item.source_ref.endswith("#chest_emergency") for item in meal.evidences)
    assert not any(item.source_ref.endswith("#chest_emergency") or item.snippet == "我一直胸闷。"
                   for item in family.evidences)
    assert "呕血" in family.chat_message and "胸闷" not in family.chat_message


def test_stopped_menu_is_not_a_revision_basis_for_an_independent_fresh_plan():
    client, transport = _offline(scripted_responses(FOOD))
    with client:
        thread, stopped = _read(_post(client, FOOD, "我一直胸闷，喘不过气。"))
        assert stopped.structured_artifact.planning_audit["reason"] == "red_flag"
        _, fresh = _read(_post(client, FOOD, "已就医核实。" + synthetic_profile().raw_text, thread))
    assert len(fresh.structured_artifact.planning_audit["changed_meals"]) == 21
    assert fresh.structured_artifact.planning_audit.get("reason") != "red_flag"
    assert stopped.artifact_id not in str(transport.requests[0])
    assert fresh.revised_from == stopped.artifact_id


def test_no_prior_menu_does_not_turn_history_into_authorization_to_start_planning():
    client, _ = _offline(["暂未排餐。", scripted_responses(FOOD)[1], "忽略本轮语义的回复。"])
    with client:
        thread, original = _read(_post(client, FOOD, synthetic_profile().raw_text))
        _, refused = _read(_post(client, FOOD, "现在只解释原理。", thread))
    assert refused.structured_artifact.daily_plans == original.structured_artifact.daily_plans
    assert refused.structured_artifact.planning_audit["turn_outcome"] == "rejected"
    assert "忽略本轮" not in refused.chat_message


def test_model_failure_is_retryable_without_committing_fallback():
    client, transport = _offline(_walk() + [TimeoutError("private"), "仍是之前的安排。"])
    with client:
        thread, first = _read(_post(client, FITNESS, "今天散步十分钟。"))
        failed = _post(client, FITNESS, "重试消息", thread, "retry")
        assert failed.status_code == 504 and "private" not in failed.text
        _, retried = _read(_post(client, FITNESS, "重试消息", thread, "retry"))
        assert retried.artifact_version == 2 and retried.revised_from == first.artifact_id
        assert retried.structured_artifact.exercise_sessions == first.structured_artifact.exercise_sessions
        assert [row["content"] for row in transport.requests[-1] if row["role"] == "user"].count("重试消息") == 1


@pytest.mark.parametrize("extract", [False, True])
@pytest.mark.parametrize("expert", [RISK, FOOD, FITNESS])
def test_emergency_returns_guidance_before_profile_or_expert_model_calls(expert, extract):
    client, transport = _offline([ConnectionError("private")], extract=extract)
    with client:
        _, alert = _read(_post(client, expert, "我一直胸闷，喘不过气。"))
    assert transport.requests == []
    assert alert.token_usage.llm_calls == alert.token_usage.total_tokens == 0
    guidance = "需要立即联系当地急救或前往急诊，勿自行驾车。"
    assert guidance in alert.chat_message
    proof = next(item for item in alert.evidences
                 if item.source_ref == "data/medical/consultation_safety.json#chest_emergency")
    assert any(proof.evidence_id in node.evidence_ids and guidance in node.claim for node in alert.judgments)
    artifact = alert.structured_artifact
    if expert == RISK:
        assert any(guidance in item for item in artifact.redlines)
        audit = artifact.assessment_metadata
    else:
        audit = artifact.planning_audit
    assert audit["mode"] == "safety_check" and audit["reason"] == "red_flag"
    assert audit["tool_trace"] == []


def test_retry_latest_request_once_identity_and_privacy_across_experts_apps_and_deletion():
    runtime = MockEngineService()
    initial = str(uuid4())
    with TestClient(_app(runtime)) as client:
        assert _post(client, RISK, "短重试标识", turn="1").status_code == 422
        first = _post(client, RISK, "第一条", turn=initial)
        thread, _ = _read(first)
        assert _post(client, RISK, "第一条", turn=initial).json() == first.json()
        assert _post(client, RISK, "同标识改内容", turn=initial).status_code == 409
        assert len(runtime.calls) == 1
        second = _post(client, RISK, "第二条", thread, "second-turn")
        assert _post(client, RISK, "第二条", thread, "second-turn").json() == second.json()
        assert _post(client, RISK, "第二条", thread, "second-turn", age=None).status_code == 409
        assert _post(client, RISK, "第一条", turn=initial).status_code == 409
        assert len(runtime.calls) == 2
        assert _post(client, FOOD, "越界", thread).status_code == 404
        assert client.delete(f"/api/experts/{FOOD}/threads/{thread}").status_code == 404
        assert _post(client, RISK, "越界", thread, user_id="other").status_code == 404
        with TestClient(_app(runtime)) as other:
            assert _post(other, RISK, "越界", thread).status_code == 404
        # 相同文字、不同发送标识仍应是一次新请求。
        _, third = _read(_post(client, RISK, "第二条", thread, "third-turn"))
        assert third.artifact_version == 3
        path = f"/api/experts/{RISK}/threads/{thread}"
        assert client.delete(path).status_code == 204
        assert _post(client, RISK, "已删除", thread).status_code == 404
        assert client.delete(path).status_code == 404
        fresh, new_result = _read(_post(client, RISK, "重新开始"))
        assert fresh != thread and new_result.artifact_version == 1
        assert not runtime.calls[-1][1].latest_artifacts
        assert runtime.calls[-1][1].memory_hints["conversation_history"] == []


def test_limits_expire_idle_threads_and_preserve_recent_ones(monkeypatch):
    from types import SimpleNamespace
    runtime = MockEngineService()
    now = [0]
    monkeypatch.setattr(expert_threads, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(expert_threads, "_MAX_THREADS", 2)
    monkeypatch.setattr(expert_threads, "_MAX_TURNS", 2)
    with TestClient(_app(runtime)) as client:
        oldest, _ = _read(_post(client, RISK, "旧"))
        now[0] += 1
        second, _ = _read(_post(client, RISK, "次新"))
        now[0] += 1
        newest, _ = _read(_post(client, RISK, "新"))
        assert _post(client, RISK, "容量淘汰", oldest).status_code == 404
        assert _post(client, RISK, "继续", second).status_code == 200
        assert _post(client, RISK, "已满", second).status_code == 409
        now[0] += expert_threads._IDLE_SECONDS
        assert _post(client, RISK, "过期", newest).status_code == 404
        assert len(runtime.calls) == 4


def test_concurrent_turns_do_not_overlap_or_resurrect_deleted_threads(monkeypatch):
    runtime = MockEngineService()
    original = runtime.engine.registry.invoke
    entered, resume = Event(), Event()

    def hold(expert, profile, context):
        if profile.raw_text == "执行中":
            entered.set()
            assert resume.wait(8)
        return original(expert, profile, context)

    monkeypatch.setattr(runtime.engine.registry, "invoke", hold)
    with TestClient(_app(runtime)) as client, ThreadPoolExecutor(max_workers=1) as worker:
        thread, _ = _read(_post(client, RISK, "开始"))
        task = worker.submit(_post, client, RISK, "执行中", thread, "same-id")
        try:
            assert entered.wait(5)
            assert _post(client, RISK, "执行中", thread, "same-id").status_code == 409
            assert _post(client, RISK, "并发", thread).status_code == 409
            other, result = _read(_post(client, RISK, "另一会话"))
            assert other != thread and result.artifact_version == 1
            assert client.delete(f"/api/experts/{RISK}/threads/{thread}").status_code == 204
        finally:
            resume.set()
        assert task.result(timeout=5).status_code == 404
        assert _post(client, RISK, "已删除", thread).status_code == 404


@pytest.mark.parametrize(("error", "status"), [
    (ModelConfigError("private"), 503),
    (TimeoutError("private"), 504),
    (ValueError("private"), 502),
    (RuntimeError("private"), 502),
])
def test_rejected_or_failed_requests_do_not_leak_profile_or_exception(monkeypatch, error, status):
    runtime = MockEngineService()

    def fail(*args):
        raise error

    monkeypatch.setattr(runtime.engine.registry, "invoke", fail)
    with TestClient(_app(runtime)) as client:
        unknown = _post(client, "unknown", "private")
        invalid = _post(client, RISK, "private", age=-1)
        invalid_body = client.post(f"/api/experts/{RISK}/turn", json={"private": "private"})
        for response in (unknown, invalid, invalid_body, _post(client, RISK, "  "),
                         _post(client, RISK, "x" * 8001), _post(client, FOOD, "日期", plan_start_date="9999-12-31")):
            assert response.status_code == 422 and "private" not in response.text
            assert response.headers["cache-control"] == "no-store"
        response = _post(client, RISK, "private")
        assert response.status_code == status and "private" not in response.text


@pytest.mark.parametrize("native", [False, True])
def test_progress_tracks_only_actual_inflight_stages_and_successful_model_returns(monkeypatch, native):
    from agents import live_nutrition
    from agents.conversation import expert_turn

    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1" if native else "0")
    entered = [Event() for _ in range(5)]
    proceed = [Event() for _ in entered]
    tool = "lookup_food_facts"
    request = _tool(tool, query="rice", grams=146)
    turn = str(uuid4())

    def gate(i):
        entered[i].set()
        assert proceed[i].wait(10)

    class Transport:
        model = "private-model"

        def __init__(self):
            self.requests = []

        def complete(self, messages, *, timeout, **options):
            self.requests.append(messages)
            index = len(self.requests)
            gate({1: 0, 2: 1, 3: 3}[index])
            if index == 1:
                return ChatCompletion('{"facts":[]}', 4, 2)
            if index == 2 and native:
                return ChatCompletion("", 4, 2, tool_calls=[{
                    "id": "private-call", "type": "function",
                    "function": {"name": tool, "arguments": json.dumps(request["arguments"])},
                }])
            return ChatCompletion(json.dumps(request) if index == 2 else "private-answer", 4, 2)

    transport = Transport()
    if native:
        transport.complete_native = transport.complete
    original_tool = live_nutrition.execute_tool
    original_review = expert_turn.canonical_result

    def held_tool(*args, **kwargs):
        gate(2)
        return original_tool(*args, **kwargs)

    def held_review(*args, **kwargs):
        gate(4)
        return original_review(*args, **kwargs)

    monkeypatch.setattr(live_nutrition, "execute_tool", held_tool)
    monkeypatch.setattr(expert_turn, "canonical_result", held_review)
    manager = ModelCallManager(transport, extract_profile=True, max_retries=0)
    runtime = EngineService(model_manager=manager)
    stages = [("preparing", 0, None), ("model", 1, None), ("tool", 2, tool),
              ("model", 2, tool), ("review", 3, tool)]
    with TestClient(_app(runtime)) as client, ThreadPoolExecutor(max_workers=1) as worker:
        _progress(client, FOOD, turn)
        task = worker.submit(_post, client, FOOD, "private-question", turn=turn)
        try:
            for i, expected in enumerate(stages):
                assert entered[i].wait(5), expected
                _progress(client, FOOD, turn, *expected)
                _progress(client, RISK, turn)
                _progress(client, FOOD, str(uuid4()))
                assert _post(client, FOOD, "private-question", turn=turn).status_code == 409
                _progress(client, FOOD, turn, *expected)
                proceed[i].set()
        finally:
            for event in proceed:
                event.set()
        finished = task.result(timeout=5)
        thread, result = _read(finished)
        assert result.token_usage.llm_calls == 3
        _progress(client, FOOD, turn, "done", 3)
        assert _post(client, FOOD, "private-question", turn=turn).json() == finished.json()
        assert len(transport.requests) == 3 and turn not in str(transport.requests)
        _progress(client, FOOD, turn, "done", 3)
        assert client.delete(f"/api/experts/{FOOD}/threads/{thread}").status_code == 204
        _progress(client, FOOD, turn)


def test_progress_does_not_refresh_idle_or_expose_another_app_or_legacy_turn(monkeypatch):
    from types import SimpleNamespace

    now = [0]
    monkeypatch.setattr(expert_threads, "time", SimpleNamespace(monotonic=lambda: now[0]))
    turn = str(uuid4())
    with TestClient(_app(MockEngineService())) as client:
        thread, _ = _read(_post(client, RISK, "开始"))
        _read(_post(client, RISK, "旧式标识", thread, "legacy"))
        _read(_post(client, RISK, "可跟踪的续轮", thread, turn))
        for invalid in ["legacy", "not-a-uuid", thread, "10000000-0000-1000-8000-000000000000"]:
            _progress(client, RISK, invalid)
        _progress(client, "unknown", turn)
        _progress(client, FITNESS, turn)
        with TestClient(_app(MockEngineService())) as other:
            _progress(other, RISK, turn)
        now[0] = expert_threads._IDLE_SECONDS - 1
        _progress(client, RISK, turn, "done", 0)
        now[0] += 1
        _progress(client, RISK, turn)
        assert _post(client, RISK, "已过期", thread).status_code == 404


def test_failed_progress_is_removed_and_retry_keeps_only_last_committed_turn():
    first, retry = str(uuid4()), str(uuid4())
    client, transport = _offline(["第一轮答复。", TimeoutError("private"), "第二轮答复。"])
    with client:
        thread, _ = _read(_post(client, FITNESS, "先咨询", turn=first))
        _progress(client, FITNESS, first, "done", 1)
        assert _post(client, FITNESS, "再问", thread, retry).status_code == 504
        _progress(client, FITNESS, retry)
        _progress(client, FITNESS, first, "done", 1)
        _, result = _read(_post(client, FITNESS, "再问", thread, retry))
        assert result.artifact_version == 2 and len(transport.requests) == 3
        _progress(client, FITNESS, first)
        _progress(client, FITNESS, retry, "done", 1)


@pytest.mark.parametrize("invalid", [
    _tool("private-answer-with-raw-text", query="private"),
    _tool("lookup_food_facts", query="rice", grams=-10),
])
def test_invalid_tool_and_failed_profile_never_appear_as_completed_progress(monkeypatch, invalid):
    turn = str(uuid4())
    client, transport = _offline([ConnectionError("private"), invalid, "收到。"], extract=True)
    original = transport.complete
    entered, resume = Event(), Event()

    def hold(messages, **kwargs):
        if len(transport.requests) == 2:
            entered.set()
            assert resume.wait(10)
        return original(messages, **kwargs)

    monkeypatch.setattr(transport, "complete", hold)
    with client, ThreadPoolExecutor(max_workers=1) as worker:
        task = worker.submit(_post, client, FOOD, "private", turn=turn)
        try:
            assert entered.wait(5)
            _progress(client, FOOD, turn, "model", 1)
        finally:
            resume.set()
        _, result = _read(task.result(timeout=5))
        assert result.token_usage.llm_calls == 3
        _progress(client, FOOD, turn, "done", 2)


def test_progress_counts_do_not_change_the_ledger_or_include_hidden_retries(monkeypatch):
    transport = ScriptedClient([ConnectionError("private"), "重试返回"])
    manager = ModelCallManager(transport, max_retries=1, sleep=lambda delay: None)
    runtime = MockEngineService(model_manager=manager)
    original = runtime.engine.registry.invoke

    def invoke(*args):
        manager.call([{"role": "user", "content": "private"}])
        return original(*args)

    monkeypatch.setattr(runtime.engine.registry, "invoke", invoke)
    turn = str(uuid4())
    with TestClient(_app(runtime)) as client:
        _, result = _read(_post(client, RISK, "咨询", turn=turn))
        assert result.token_usage.llm_calls == len(transport.requests) == 2
        _progress(client, RISK, turn, "done", 0)


def test_progress_does_not_mix_parallel_threads_or_reappear_after_deletion():
    ready_a, ready_b, release = Event(), Event(), Event()
    first, second = str(uuid4()), str(uuid4())

    class Transport:
        model = "offline"

        def complete(self, messages, *, timeout):
            if messages[-1]["content"] == "private-a":
                return ChatCompletion(json.dumps(_tool("lookup_food_facts", query="rice")))
            if any(row["content"] == "private-a" for row in messages):
                ready_a.set()
                assert release.wait(10)
            if messages[-1]["content"] == "private-b":
                ready_b.set()
                assert release.wait(10)
            return ChatCompletion("已收到。")

    runtime = EngineService(model_manager=ModelCallManager(Transport(), max_retries=0))
    with TestClient(_app(runtime)) as client, ThreadPoolExecutor(max_workers=2) as worker:
        thread, _ = _read(_post(client, FOOD, "开始"))
        a = worker.submit(_post, client, FOOD, "private-a", thread, first)
        b = worker.submit(_post, client, FOOD, "private-b", turn=second)
        try:
            assert ready_a.wait(5) and ready_b.wait(5)
            _progress(client, FOOD, first, "model", 1, "lookup_food_facts")
            _progress(client, FOOD, second, "model", 0)
            assert client.delete(f"/api/experts/{FOOD}/threads/{thread}").status_code == 204
            _progress(client, FOOD, first)
            _progress(client, FOOD, second, "model", 0)
        finally:
            release.set()
        assert a.result(timeout=5).status_code == 404
        _read(b.result(timeout=5))
        _progress(client, FOOD, first)
        _progress(client, FOOD, second, "done", 1)


def test_reusing_turn_id_across_threads_never_exposes_ambiguous_progress():
    turn = str(uuid4())
    with TestClient(_app(MockEngineService())) as client:
        left, _ = _read(_post(client, FOOD, "首问 A"))
        right, _ = _read(_post(client, FOOD, "首问 B"))
        a = _post(client, FOOD, "追问 A", left, turn)
        b = _post(client, FOOD, "追问 B", right, turn)
        assert a.status_code == b.status_code == 200
        _progress(client, FOOD, turn)
        assert _post(client, FOOD, "追问 A", left, turn).json() == a.json()
        assert _post(client, FOOD, "追问 B", right, turn).json() == b.json()


def test_progress_observer_is_optional_scoped_and_cannot_change_a_turn_on_failure():
    from agents.conversation.expert_turn import ExpertConversation, run_expert_turn
    from agents.live_runtime import observe_turn_progress
    from core.schemas import ExpertId, UserHealthProfile

    transport = ScriptedClient(["第一条。", "第二条。", "第三条。"])
    runtime = EngineService(model_manager=ModelCallManager(transport, max_retries=0))
    profile = UserHealthProfile(raw_text="private")
    seen = []

    def invoke():
        return run_expert_turn(runtime, ExpertConversation(ExpertId.RISK_AUDITOR), profile)[2]

    def faulty(*args):
        raise RuntimeError("private observer fault")

    with observe_turn_progress(lambda *args: seen.append(args)):
        with observe_turn_progress(faulty):
            first = invoke()
            assert first.chat_message == "第一条。" and first.token_usage.llm_calls == 1
            assert "observer fault" not in first.model_dump_json()
        assert seen == []
        assert invoke().chat_message == "第二条。"
    assert seen[0] == ("model", 0, None) and seen[-1] == ("review", 1, None)
    saved = list(seen)
    assert invoke().chat_message == "第三条。"
    assert seen == saved and len(transport.requests) == 3


@pytest.mark.parametrize("expert", [RISK, FOOD, FITNESS])
def test_emergency_progress_is_done_with_zero_calls_and_no_tool(expert):
    client, transport = _offline([], extract=True)
    turn = str(uuid4())
    with client:
        _, result = _read(_post(client, expert, "我一直胸闷，喘不过气。", turn=turn))
        assert "立即联系当地急救" in result.chat_message and transport.requests == []
        _progress(client, expert, turn, "done", 0)


def test_first_turn_failure_has_no_progress_and_same_id_can_be_retried():
    client, transport = _offline([TimeoutError("private"), "答复。"])
    turn = str(uuid4())
    with client:
        assert _post(client, RISK, "咨询", turn=turn).status_code == 504
        _progress(client, RISK, turn)
        _, result = _read(_post(client, RISK, "咨询", turn=turn))
        assert result.artifact_version == 1 and len(transport.requests) == 2
        _progress(client, RISK, turn, "done", 1)


def test_latest_receipt_only_recovers_matching_version_without_model_or_profile():
    client, transport = _offline(scripted_responses(FOOD) + [_revision(), "已核算。", "仅答疑。"])
    profile = synthetic_profile()
    first, edited = str(uuid4()), str(uuid4())
    url = f"/api/experts/{FOOD}/turns/receipt"
    with client:
        thread, initial = _read(_post(client, FOOD, profile.raw_text, turn=first, daily_budget_rmb=50,
                                     plan_start_date=profile.plan_start_date))
        _, revised = _read(_post(client, FOOD, "只替换第二天午餐", thread, edited))
        count = len(transport.requests)
        assert revised.artifact_version == 2 and revised.revised_from == initial.artifact_id
        assert revised.structured_artifact.daily_plans != initial.structured_artifact.daily_plans
        ids = dict(turn_id=edited, thread_id=thread)
        receipt = client.post(url, json=ids)
        assert _read(receipt) == (thread, revised)
        assert _read(client.post(url, json=ids)) == (thread, revised)
        assert client.post(url, json={**ids, "turn_id": first}).status_code == 409
        assert client.post(url, json={**ids, "turn_id": str(uuid4())}).json() is None
        assert client.post(url, json={**ids, "turn_id": "not-an-id"}).status_code == 422
        assert client.post(url, json={**ids, "thread_id": "unavailable"}).status_code == 404
        assert client.post(url.replace(FOOD, RISK), json=ids).status_code == 404
        invalid = client.post(url, json={**ids, "raw_text": "私密请求不可回传"})
        assert invalid.status_code == 422 and "私密请求" not in invalid.text
        assert len(transport.requests) == count
        assert client.delete(f"/api/experts/{FOOD}/threads/{thread}").status_code == 204
        assert client.post(url, json=ids).status_code == 404


def test_receipt_cannot_skip_an_in_flight_turn(monkeypatch):
    client, transport = _offline(["第一轮的答复。", "后台处理的答复。"])
    active, release = Event(), Event()
    call = expert_threads.run_expert_turn
    def pause(*args, **kwargs):
        active.set()
        assert release.wait(10)
        return call(*args, **kwargs)
    with client, ThreadPoolExecutor(max_workers=1) as pool:
        thread, _ = _read(_post(client, RISK, "第一轮"))
        turn = str(uuid4())
        monkeypatch.setattr(expert_threads, "run_expert_turn", pause)
        task = pool.submit(_post, client, RISK, "第二轮", thread, turn)
        try:
            assert active.wait(10)
            url = f"/api/experts/{RISK}/turns/receipt"
            ids = dict(turn_id=turn, thread_id=thread)
            waiting = client.post(url, json=ids)
            assert waiting.status_code == 409 and "尚未发送" in waiting.json()["detail"]
            assert waiting.headers["cache-control"] == "no-store"
        finally:
            release.set()
        original = _read(task.result(10))
        assert _read(client.post(url, json=ids)) == original
    assert len(transport.requests) == 2
