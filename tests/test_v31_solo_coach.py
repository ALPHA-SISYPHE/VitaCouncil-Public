"""只使用本地合成模型，重放独立教练的真实工具和校验流程。"""
from copy import deepcopy
from datetime import date, timedelta
import json
from types import SimpleNamespace

import pytest

from agents.conversation.expert_turn import ExpertConversation, run_expert_turn
from agents.fitness_schedule import FitnessScheduleExpert, load_exercise_library
from agents.fitness_solo import pauses_prior_walk, unpack_report
from agents.live_fitness import execute_tool, run_live_fitness, tool_definitions
from agents.medical_common import current_model_turn_budget, model_turn_budget
from agents.registry import ExpertRegistry
from core.action_review import publish_activity_details, verify_action
from core.artifacts import ArtifactSlot, artifact_scope, canonical_result
from core.isolation import business_fields
from core.model_client import ModelCallManager, install_manager
from core.schemas import (BlackboardContext, ExpertId, HealthFlag, LatestArtifact, RiskArtifact,
                          ScheduleSlot, TokenUsage, UserHealthProfile)
from core.service import EngineService, InlineRunner
from tests.test_live_fitness import SyntheticClient, batch, call, run_live
from tests.test_live_runtime import NativeCompletion, NativeSyntheticManager, native_call


ACTION = ExpertId.FITNESS_SCHEDULE
LOOKUP = "lookup_exercises"
SLOTS = "check_available_slots"
SUBMIT = "commit_fitness_plan"
START = date(2027, 1, 4)
DAYS = [(START + timedelta(days=i)).isoformat() for i in range(7)]
KNEE = "我的左膝有旧伤"
ABILITY = "平路上慢走没问题"
REQUEST = "希望两个下午各散步十五分钟"
REPORT = {"subject": "self", "status": "currently_tolerated", "quote": ABILITY,
          "request_quote": REQUEST, "activity_code": "17151"}
FILTER = {"scene": "outdoor", "equipment": "none", "intensity": "low"}
INJURY = {"knee_injury": True, "knee_injury_quote": KNEE}
LOOK = {**FILTER, **INJURY, "walk_tolerance": REPORT}
WINDOWS = {"scene": "outdoor", "duration_min": 15, "all_dates": True}


def profile(ability=ABILITY, request=REQUEST, **fields):
    raw = f"我34岁，65公斤。{KNEE}，医生提醒避开跑跳，{ability}。{request}。"
    fixed = [ScheduleSlot(day_of_week=name, start_time="17:00", end_time="18:00",
                          is_fixed=True, label="上课") for name in ("Tue", "Thu")]
    return UserHealthProfile(**{"raw_text": raw, "plan_start_date": DAYS[0], "plan_days": 7,
                                "age": 34, "weight_kg": 65, "sleep_window": "22:30-06:30",
                                "fixed_schedule": fixed, "health_flags": ["KNEE_INJURY"], **fields})


def context(**hints):
    return BlackboardContext(memory_hints={"expert_thread": True, "conversation_history": [], **hints})


def submission(name="散步", minutes=15, indices=(0, 4)):
    return {"scope": "full_week", "sessions": [
        {"date": DAYS[i], "start_time": "17:00", "exercise": name, "duration_min": minutes} for i in indices],
        "constraints": dict(FILTER), **INJURY}


def native_batch(*pairs):
    return NativeCompletion(tool_calls=[native_call(str(i), name, json.dumps(args, ensure_ascii=False))
                                        for i, (name, args) in enumerate(pairs)])


def run_native(monkeypatch, p, c, *responses, limit=3):
    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1")
    client = NativeSyntheticManager(responses)
    slot = ArtifactSlot(ACTION, "fitness_schedule_single_offline_v1", 1, None)
    with install_manager(client), artifact_scope(slot), model_turn_budget() as budget:
        budget.limit = limit
        budget.used = 1  # 模拟已经完成的入口提取，保留两次专业请求
        result = run_live_fitness(p, c)
        assert budget.used == client.native_calls + 1 <= limit
        assert not client.text_messages and all(row["max_retries"] == 0 for row in client.options)
    if result.structured_artifact.exercise_sessions:
        assert verify_action(p, c, result, slot.approved_evidence)
    return result, client, slot


def test_solo_first_plan_spends_two_calls_and_replays_with_original_limits(monkeypatch):
    p, c = profile(), context()
    original = deepcopy(load_exercise_library())
    result, client, slot = run_native(
        monkeypatch, p, c, native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS)),
        native_batch((SUBMIT, submission())), NativeCompletion("多余的未核验说明"))
    assert client.native_calls == 2 and len(client.responses) == 1
    assert "多余" not in result.chat_message and result.message_source == "tool"
    assert not any("上限" in item for item in result.uncertainties)
    assert "膝部限制仍保留" in result.chat_message and "估算假设" in result.chat_message
    assert "22:30-06:30" in result.chat_message and "缺少日常基线" in result.chat_message
    assert "5 分钟" in result.chat_message and "10 分钟" in result.chat_message
    assert result.chat_message.count("8 小时") == 7
    plan = result.structured_artifact
    assert [(s.date, s.label, s.guide["source_code"], s.exercise_kcal)
            for s in plan.exercise_sessions] == [(DAYS[i], "散步", "17151", 22.2) for i in (0, 4)]
    assert not plan.replaced_exercises
    assert all("休息" in s.guide["fallback"] for s in plan.exercise_sessions)
    assert plan.planning_audit["constraints"]["knee_injury"] is True
    binding = plan.planning_audit["constraints"]["walk_tolerance"]
    assert unpack_report(p, binding) == REPORT
    assert ABILITY not in str(binding) and REQUEST not in str(binding)
    public = type(plan).model_validate(business_fields(plan))
    publish_activity_details(plan, public)
    content = public.model_dump_json()
    assert "17151" in content
    assert all(value not in content for value in ("walk_tolerance", "source_sha256", ABILITY, REQUEST, KNEE))
    for i, day in enumerate(DAYS):
        row = plan.daily_totals[day]
        assert day in result.chat_message and row.total_tdee_kcal is None
        assert row.sleep_hours_per_day == 8 and row.sleep_guard_passed
        assert row.estimated_exercise_kcal_per_day == (22.2 if i in (0, 4) else 0)
    assert len([s for s in plan.weekly_schedule_slots if s.label == "上课"]) == 2
    assert len([s for s in plan.weekly_schedule_slots if s.label == "睡眠" and s.end_day_of_week]) == 7
    assert {ABILITY, REQUEST} <= {e.snippet for e in result.evidences if e.source_type == "USER_INPUT"}
    assert "ev_activity_17151" in result.judgments[0].evidence_ids
    checked, _ = canonical_result(result, slot, TokenUsage(), known_evidence={}, known_judgments=set(),
                                  known_conflicts={}, start_date=DAYS[0])
    assert checked.message_source == "tool" and checked.structured_artifact == plan
    lookup = json.loads(next(r["content"] for r in client.messages[1] if r["role"] == "tool"))
    assert lookup["count"] == 1 and lookup["exercises"][0]["knee_safe"] is False
    assert load_exercise_library() == original
    assert "散步" not in {a["name"] for a in execute_tool(
        LOOKUP, {**FILTER, **INJURY}, p, context())["exercises"]}


@pytest.mark.parametrize("wording", ["我现在能在平地慢走", "本人在平坦的路面上缓慢行走没有问题", "平地散步不疼"])
def test_text_transport_other_language_and_days(wording):
    req = "请安排三次平地慢走，每次20分钟"
    lookup = dict(LOOK, walk_tolerance=dict(REPORT, quote=wording, request_quote=req, activity_code="17152"))
    with model_turn_budget() as budget:
        budget.limit, budget.used = 3, 1
        result, client, _ = run_live(
            profile(wording, req, weight_kg=70, health_flags=[]), context(),
            batch((LOOKUP, lookup), (SLOTS, dict(WINDOWS, duration_min=20))),
            call(SUBMIT, submission("平地慢走", 20, (0, 2, 4))))
        assert budget.used == 3 and len(client.messages) == 2
    assert result.chat_message.count("44.1 千卡") == 3
    assert len(result.structured_artifact.exercise_sessions) == 3
    assert all(x.guide["source_code"] == "17152" and x.guide["met"] == 2.8
               for x in result.structured_artifact.exercise_sessions)


@pytest.mark.parametrize("extra", [
    "我又伤了膝盖", "刚扭伤脚", "现在膝盖疼", "膝关节发热发肿", "腿打软", "无法承重", "刚做过手术",
    "医生禁止运动", "必须暂停训练", "膝盖已经锁住", "我又觉得痛", "一走就胸闷", "医生说不能负重",
    "医生说不建议步行", "暂时不要走路", "我改口了", "其实不想安排了", "我现在不确定", "撤回这次请求",
    "医生只允许走五分钟", "今天只能走十分钟", "最近扭到了膝盖", "刚刚跌倒", "医生叫我停止运动",
])
def test_conflicts_cannot_be_ignored_by_repeating_submission(monkeypatch, extra):
    p = profile()
    p.raw_text += extra + "。"
    result, _, _ = run_native(monkeypatch, p, context(), native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS)),
                              native_batch((SUBMIT, submission())))
    assert not result.structured_artifact.exercise_sessions
    assert "未" in result.chat_message or "没有提交" in result.chat_message


@pytest.mark.parametrize("statement", [
    "我爸" + ABILITY, "听说" + ABILITY, "如果" + ABILITY, "妈妈说，" + ABILITY,
    "我不是说" + ABILITY, "以前" + ABILITY, "去年，" + ABILITY, "上次，" + ABILITY,
    "其他用户说，" + ABILITY, "非当前，" + ABILITY, "别人的情况，" + ABILITY, "邻居说，" + ABILITY,
    ABILITY + "吗", ABILITY + "？", "同事说" + ABILITY, "我并没有说" + ABILITY,
])
def test_truncated_quote_does_not_change_subject_time_polarity_or_question(statement):
    with model_turn_budget() as budget:
        budget.limit = 3
        outcome = execute_tool(LOOKUP, LOOK, profile(statement), context())
    assert outcome.get("status") in {"tool_error", "blocked"} and not outcome.get("exercises")


@pytest.mark.parametrize("bad", [
    {"quote": "没问题"}, {"quote": "我能跑"}, {"subject": "family"}, {"status": "historical"},
    {"activity_code": "17200"}, {"activity_code": "17081"}, {"request_quote": "两个下午"},
    {"request_quote": "希望两个下午各散步三十分钟"}, {"source_index": 0}, {"status": False},
])
def test_statement_must_be_grounded_bounded_and_specific(bad):
    with model_turn_budget() as budget:
        budget.limit = 3
        outcome = execute_tool(LOOKUP, dict(LOOK, walk_tolerance={**REPORT, **bad}), profile(), context())
    assert outcome.get("status") == "tool_error" and not outcome.get("exercises")


@pytest.mark.parametrize(("hints", "limit"), [
    ({}, 8), ({"expert_thread": False}, 3), ({"team_assignment": {"coordinator": "VitaCouncil"}}, 3),
    ({"team_assignment": {"planning_window": "unavailable"}}, 3),
    ({"conversation_history": [{"role": "user", "content": "之前没说清楚。"}]}, 3),
    ({"previous_published_turn": {"meals": {}}}, 3),
])
def test_private_declaration_is_not_offered_to_team_default_or_history(monkeypatch, hints, limit):
    _, client, _ = run_native(monkeypatch, profile(), context(**hints), NativeCompletion("请先确认情况。"), limit=limit)
    assert "walk_tolerance" not in str(client.options)
    assert "walk_tolerance" not in str(client.messages)
    assert "walk_tolerance" not in str(tool_definitions())


@pytest.mark.parametrize("damage", ["duration", "count", "same_day", "fast", "slope", "risk", "team",
                                    "source", "pain", "flag", "episode", "today", "removed", "energy", "guide",
                                    "equal_length", "out_of_range", "bad_type", "tampered", "injected", "malformed"])
def test_replay_does_not_authorize_another_activity_or_consume_an_old_report(monkeypatch, damage):
    p, c = profile(), context()
    result, _, slot = run_native(monkeypatch, p, c, native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS)),
                                 native_batch((SUBMIT, submission())))
    plan = result.structured_artifact
    row = plan.exercise_sessions[0]
    if damage == "duration":
        row.end_time = "17:25"
    elif damage == "count":
        plan.exercise_sessions.pop()
    elif damage == "same_day":
        plan.exercise_sessions[1].date = row.date
    elif damage in {"fast", "slope"}:
        row.label = "快走" if damage == "fast" else "缓坡慢走"
    elif damage == "risk":
        c.latest_artifacts[ExpertId.RISK_AUDITOR] = LatestArtifact(
            expert_id=ExpertId.RISK_AUDITOR, artifact_id="current_risk", artifact_version=1,
            structured_artifact=RiskArtifact(contraindicated_movements=["散步"]))
    elif damage == "team":
        c.memory_hints["team_assignment"] = {"coordinator": "VitaCouncil"}
    elif damage == "source":
        p.raw_text = p.raw_text.replace(ABILITY, "我不确定能不能慢走")
    elif damage == "pain":
        p.raw_text += "我走路会疼。"
    elif damage == "flag":
        plan.planning_audit["constraints"]["knee_injury"] = False
    elif damage == "episode":
        c.memory_hints["previous_published_turn"] = {"exercise_reassessment_required": True}
    elif damage == "today":
        c.memory_hints["personal_context"] = [{"kind": "injury", "subject": "self",
                                                "state": "today", "quote": "脚还肿着"}]
    elif damage == "removed":
        del plan.planning_audit["constraints"]["walk_tolerance"]
    elif damage == "energy":
        row.exercise_kcal = 86
    elif damage == "guide":
        row.guide["source_code"] = "17152"
    elif damage == "equal_length":
        p.raw_text = p.raw_text.replace("左膝", "右膝")
        plan.planning_audit["constraints"]["knee_injury_quote"] = KNEE.replace("左膝", "右膝")
    else:
        binding = plan.planning_audit["constraints"]["walk_tolerance"]
        binding.update({"out_of_range": {"request_quote_span": [0, 100000]},
                        "bad_type": {"quote_span": [False, 3]},
                        "tampered": {"source_sha256": "0" * 64},
                        "injected": {"quote": ABILITY},
                        "malformed": {"quote_span": {}}}[damage])
    assert not verify_action(p, c, result, slot.approved_evidence)


@pytest.mark.parametrize("changed", [
    submission(name="快走"), submission(name="跑步"), submission(name="缓坡慢走"), submission(minutes=20),
    submission(indices=(0, 3)), submission(indices=(0, 4, 5)), submission(indices=(0, 0)),
    dict(submission(), knee_injury=False), dict(submission(), constraints=dict(FILTER, scene="home")),
    dict(submission(), constraints=dict(FILTER, exclude=["散步"])),
    dict(submission(), constraints=dict(FILTER, intensity="high")),
    dict(submission(), availability_windows=[{"start_time": "08:00", "end_time": "12:00"}]),
])
def test_after_lookup_commit_still_checks_dose_injury_time_resource_and_activity(monkeypatch, changed):
    result, _, _ = run_native(monkeypatch, profile(), context(), native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS)),
                              native_batch((SUBMIT, changed)))
    assert not result.structured_artifact.exercise_sessions
    assert any(t["tool"] == SUBMIT for t in result.structured_artifact.planning_audit["tool_trace"])
    assert "排程核对结果" not in result.chat_message


@pytest.mark.parametrize("fields", [
    {"age": 17}, {"age": 62}, {"age": None}, {"health_flags": ["ANKLE_SPRAIN"]},
    {"medications": ["药物待核实"]}, {"constraints": ["禁止步行"]},
])
def test_other_risk_context_cannot_be_ignored(fields):
    with model_turn_budget() as budget:
        budget.limit = 3
        outcome = execute_tool(LOOKUP, LOOK, profile(**fields), context())
    assert outcome.get("status") in {"tool_error", "blocked"} and not outcome.get("exercises")


@pytest.mark.parametrize("request_text", [
    "先想排三次散步，每次120分钟", "希望散步100分钟", "我不想安排散步15分钟", "我想了解散步15分钟的消耗",
    "只问问，不排计划。我想散步十五分钟", "我没想安排散步15分钟", "打算散步10分钟还是20分钟呢？",
])
def test_ambiguous_intent_or_extra_load_is_not_authorized(request_text):
    args = dict(LOOK, walk_tolerance=dict(REPORT, request_quote=request_text))
    with model_turn_budget() as budget:
        budget.limit = 3
        outcome = execute_tool(LOOKUP, args, profile(request=request_text), context())
    assert outcome.get("status") in {"tool_error", "blocked"} and not outcome.get("exercises")


def test_late_urgent_tool_overrides_usable_previous_answers(monkeypatch):
    p = profile()
    p.raw_text += "现在胸痛。"
    signal = {"findings": [{"quote": "现在胸痛", "subject": "self",
                             "symptom": "chest_pain", "status": "current"}], "ongoing": True}
    result, _, _ = run_native(monkeypatch, p, context(), native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS)),
                              native_batch(("check_exercise_red_flags", signal), (SUBMIT, submission())))
    assert not result.structured_artifact.exercise_sessions
    assert result.structured_artifact.planning_audit["reason"] == "red_flag"
    assert "暂停" in result.chat_message or "停止" in result.chat_message


def test_consecutive_turns_do_not_share_walk_tolerance_or_change_global_rows(monkeypatch):
    before = deepcopy(load_exercise_library())
    result, _, _ = run_native(monkeypatch, profile(), context(), native_batch((LOOKUP, LOOK), (SLOTS, WINDOWS)),
                              native_batch((SUBMIT, submission())))
    assert result.structured_artifact.exercise_sessions
    result, _, _ = run_native(monkeypatch, profile("尚不清楚能走多远"), context(),
                              native_batch((LOOKUP, {**FILTER, **INJURY}), (SLOTS, WINDOWS)),
                              native_batch((SUBMIT, submission("快走"))))
    assert not result.structured_artifact.exercise_sessions
    assert load_exercise_library() == before


def test_uninjured_solo_plan_keeps_catalog_and_unknown_energy(monkeypatch):
    p = profile(raw_text="想安排两次下午散步。", weight_kg=None, health_flags=[], sleep_window=None)
    lookup = dict(FILTER, knee_injury=False)
    plan = dict(submission(), knee_injury=False)
    del plan["knee_injury_quote"]
    result, _, _ = run_native(monkeypatch, p, context(), native_batch((LOOKUP, lookup), (SLOTS, WINDOWS)),
                              native_batch((SUBMIT, plan)))
    assert len(result.structured_artifact.exercise_sessions) == 2
    assert "未估算" in result.chat_message and "未提供" in result.chat_message
    assert all(t.estimated_exercise_kcal_per_day is None and t.total_tdee_kcal is None
               for t in result.structured_artifact.daily_totals.values())
    assert "walk_tolerance" not in result.structured_artifact.planning_audit["constraints"]



def entry_client(*responses, limit=3):
    class RecordingClient(SyntheticClient):
        def complete(self, messages, *, timeout):
            budget = current_model_turn_budget()
            self.turn_limits.append(budget.limit if budget else None)
            return super().complete(messages, timeout=timeout)

    registry = ExpertRegistry()
    registry.register(FitnessScheduleExpert())
    client = RecordingClient(*responses)
    client.turn_limits = []
    runtime = EngineService(registry, model_manager=ModelCallManager(client, extract_profile=True, max_retries=0),
                            runner=InlineRunner(), solo_request_limit=limit, clock=lambda: START)
    return runtime, client


@pytest.fixture(scope="module")
def walking_conversation():
    sleep = "每天22:30睡、第二天6:30起"
    courses = "周二和周四17:00–18:00有课"
    limits = f"{KNEE}，医生提醒避开跑跳，{ABILITY}"
    raw = f"我34岁，65公斤。{sleep}，{courses}。{limits}。{REQUEST}，帮我排一周。"

    def fact(key, value, quote):
        return {"path": key, "value": value, "quote": quote, "confidence": 1}

    fields = {"facts": [fact("age", 34, "34岁"), fact("weight_kg", 65, "65公斤"),
                        fact("plan_duration", 7, "一周"), fact("sleep_window", "22:30-06:30", sleep),
                        fact("constraints", [KNEE, "医生提醒避开跑跳", ABILITY], limits),
                        fact("fixed_schedule", [dict(day_of_week=name, start_time="17:00", end_time="18:00",
                                                    is_fixed=True, label="课") for name in ("Tue", "Thu")], courses)]}
    runtime, client = entry_client(json.dumps(fields, ensure_ascii=False), batch((LOOKUP, LOOK), (SLOTS, WINDOWS)),
                                   call(SUBMIT, submission()))
    conversation = ExpertConversation(ACTION)
    parsed, flex, result = run_expert_turn(runtime, conversation, UserHealthProfile(raw_text=raw))
    assert len(client.messages) == result.token_usage.llm_calls == 3
    assert client.turn_limits == [3, 3, 3]
    assert parsed.plan_start_date == DAYS[0] and parsed.plan_days == 7
    assert parsed.age == 34 and parsed.weight_kg == 65 and len(parsed.fixed_schedule) == 2
    assert len(result.structured_artifact.exercise_sessions) == 2 and result.message_source == "tool"
    assert result.chat_message.count("8 小时") == 7 and result.chat_message.count("22.2 千卡") == 2
    conversation.commit(parsed, flex, result)
    return conversation


def reply(conversation, question, *responses):
    runtime, client = entry_client('{"facts":[]}', *responses)
    parsed, flex, result = run_expert_turn(runtime, deepcopy(conversation), UserHealthProfile(raw_text=question))
    assert len(client.messages) == result.token_usage.llm_calls <= 3
    assert not any(key in str(client.messages) for key in ("walk_tolerance", "source_sha256", "quote_span"))
    return result, client


@pytest.mark.parametrize("message", [
    "我今天左膝疼。", "走路后我腿肿了。", "我又受伤了。", "我昨天膝盖没疼，但我今天疼了。",
    "上次已经恢复。但我今天刚扭了脚。", "我妈没事，我现在膝盖疼。", "我撤回原来的步行请求。",
    "请取消散步。", "不要继续走了。", "我刚说错了。", "医生说不能负重。", "我现在只能走五分钟。",
    "先别排了。", "我现在不想走。", "现在我脚踝不舒服。", "医生让我暂停运动。",
    "昨天膝盖疼，今天更痛。", "之前膝盖疼，现在还是疼。", "昨天扭伤，到现在都没恢复。", "我刚伤了膝盖。",
    "医生不让我运动。", "停掉以前的运动。", "现在疼，之前没不适。", "我现在疼，上次不疼。",
    "我之前说能走，其实今天疼。", "我撤销之前的步行计划。", "不能再给我排训练了。", "今天膝盖没那么痛。",
    "脚受伤了，请把以前的训练取消。", "之前说的平地慢走没问题，我撤回。", "只走了几步就疼了。",
])
def test_new_restrictions_and_revocation_override_retention_without_an_additional_tool(walking_conversation, message):
    result, _ = reply(walking_conversation, message, "先确认目前情况。")
    plan = result.structured_artifact
    assert plan.planning_audit["reason"] == "follow_up_paused"
    assert not plan.exercise_sessions and "暂停" in result.chat_message
    assert ABILITY not in result.chat_message and REQUEST not in result.chat_message


@pytest.mark.parametrize("message", [
    "上周膝盖疼，现在已经恢复了。", "我妈妈膝盖疼。", "我的同事今天脚踝肿了。", "其他用户刚摔倒了。",
    "家人说，今天膝盖疼。", "我爸膝盖肿了。", "同学说他想暂停运动。", "我没有受伤。", "我没疼。",
    "我没有要取消。", "我不想暂停。", "我没有不适。", "如果以后膝盖疼怎么办？", "非当前，之前有些痛。",
    "原来那两次是几点？", "我只看看原日程。", "昨天膝盖痛，现在没有不适，已恢复。", "我没有撤回。",
    "这是别人的经历，膝盖疼。", "其他用户说他有些痛。", "非当前，膝盖疼。", "我没有要求停止运动。",
    "我不是要暂停。", "假设以后会疼，需要暂停吗？", "我没再膝盖疼。", "医生说没有必要取消原计划。",
    "别取消之前的安排。", "不是我疼，是邻居膝盖疼。", "我哥撤回之前的请求。", "上次我撤回了计划。",
])
def test_other_people_negative_or_historical_events_do_not_revoke_plan(walking_conversation, message):
    result, _ = reply(walking_conversation, message, "只回顾上次安排。")
    original, plan = walking_conversation.previous.structured_artifact, result.structured_artifact
    assert plan.planning_audit["reason"] == "consultation" and plan.planning_audit["constraints"]["knee_injury"]
    assert original.exercise_sessions == plan.exercise_sessions


def test_prior_schedule_can_only_be_recalled_without_new_permission(walking_conversation):
    q = "只回顾以前的日程，什么时候走？"
    req = call("review_published_activity", {"action": "retain", "quote": q, "show_dates": [DAYS[0]]})
    result, client = reply(walking_conversation, q, req, "上次周一是17:00开始，未改动。")
    previous = walking_conversation.previous.structured_artifact
    assert previous.exercise_sessions == result.structured_artifact.exercise_sessions
    note = next(r["content"] for r in client.messages[-1] if r["content"].startswith("行动上下文"))
    assert "knee_injury" in note and "knee_injury_quote" not in note
    assert ABILITY not in note and REQUEST not in note and "旧体感" in note
    assert "history_only" in str(client.messages[-1]) and "未改动" in result.chat_message


def test_review_does_not_override_new_restrictions(walking_conversation):
    q = "今天脚踝肿了，我撤回之前的请求。"
    req = call("review_published_activity", {"action": "retain", "quote": q})
    result, _ = reply(walking_conversation, q, req, "已照旧安排。")
    assert result.structured_artifact.planning_audit["reason"] == "follow_up_paused"
    assert not result.structured_artifact.exercise_sessions and "照旧安排" not in result.chat_message


def test_immediate_safety_precedes_user_request_to_review_original_plan(walking_conversation):
    result, client = reply(walking_conversation, "我一直胸痛，想看看原来的计划。")
    assert not client.messages
    assert not result.structured_artifact.exercise_sessions
    assert result.structured_artifact.planning_audit["reason"] == "red_flag"


def test_retraction_does_not_turn_old_tolerance_into_new_permission_to_run(walking_conversation):
    q = "我撤回之前的说法，请换成跑步。"
    change = call("review_published_activity", {"action": "replan", "quote": q})
    result, _ = reply(walking_conversation, q, change, call(SUBMIT, dict(submission("跑步"), knee_injury=False)))
    assert not result.structured_artifact.exercise_sessions
    assert result.structured_artifact.planning_audit["reason"] == "follow_up_paused"


def test_unrelated_plan_does_not_enter_solo_follow_up_protection():
    assert not pauses_prior_walk(None, profile("现在膝盖疼"))
    assert not pauses_prior_walk(SimpleNamespace(constraints={"knee_injury": True}), profile("现在膝盖疼"))


@pytest.mark.parametrize(("limit", "expected"), [(None, 8), (2, 2), (3, 3), (4, 4), (8, 8)])
def test_real_in_memory_entry_only_uses_short_tool_set_at_limit_three(limit, expected):
    runtime, client = entry_client('{"facts":[]}', "先说说打算做什么活动。", limit=limit)
    run_expert_turn(runtime, ExpertConversation(ACTION), UserHealthProfile(raw_text="想知道如何考虑散步安排。"))
    assert client.turn_limits == [expected, expected]
    assert ("walk_tolerance" in str(client.messages)) is (limit == 3)
