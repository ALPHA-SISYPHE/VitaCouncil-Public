"""C live model/tool loop tests using a synthetic model transport only."""

from __future__ import annotations

from datetime import date
import json
import pytest

from agents.fitness_schedule import FitnessScheduleExpert, _knee_injury, load_exercise_library
from agents.live_fitness import (
    OFFLINE_NOTE, execute_tool, load_fitness_skill, tool_definitions,
)
from agents.live_runtime import _parse_tool_calls
from agents.registry import MockExpertRegistry
from core.action_review import verify_action
from core.artifacts import ArtifactSlot, artifact_scope, canonical_result
from core.model_client import ChatCompletion, ModelCallManager, install_manager
from core.schemas import (
    BlackboardContext, ConflictCode, ExpertId, FitnessArtifact, LatestArtifact,
    NutritionArtifact, RiskArtifact, ScheduleSlot, UserHealthProfile,
)

START = "2026-12-14"
MONDAY = "2026-12-14"
TUESDAY = "2026-12-15"
SATURDAY = "2026-12-19"
SUNDAY = "2026-12-20"


class SyntheticClient:
    model = "synthetic-only"

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.messages = []

    def complete(self, messages, *, timeout):
        self.messages.append(messages)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return ChatCompletion(response, 3, 2)


def call(name, arguments):
    return json.dumps({"tool": name, "arguments": arguments}, ensure_ascii=False)


def batch(*calls):
    return json.dumps({"tool_calls": [
        {"tool": name, "arguments": arguments} for name, arguments in calls
    ]}, ensure_ascii=False)


def run_live(profile, context, *responses):
    client = SyntheticClient(*responses)
    manager = ModelCallManager(client, max_retries=0)
    with install_manager(manager), manager.activate("live-fitness-test"):
        with artifact_scope(ArtifactSlot(ExpertId.FITNESS_SCHEDULE, "fitness_live_v1", 1, None)):
            result = FitnessScheduleExpert().run(profile, context)
    return result, client, manager


def profile(**overrides):
    data = dict(
        raw_text="2026年12月14日起做计划。",
        plan_start_date=START,
    )
    data.update(overrides)
    return UserHealthProfile(**data)


def base_context():
    return BlackboardContext()


def nutrition_context(menu, *, baseline=2300.0, banned=None):
    plans = {
        day: plan.model_copy(update={"baseline_tdee_kcal": baseline})
        for day, plan in menu.structured_artifact.daily_plans.items()
    }
    return BlackboardContext(latest_artifacts={
        ExpertId.NUTRITIONIST: LatestArtifact(
            expert_id=ExpertId.NUTRITIONIST,
            artifact_id=menu.artifact_id,
            artifact_version=menu.artifact_version,
            structured_artifact=NutritionArtifact(daily_plans=plans),
        ),
        ExpertId.RISK_AUDITOR: LatestArtifact(
            expert_id=ExpertId.RISK_AUDITOR,
            artifact_id="risk_live_v1",
            artifact_version=1,
            structured_artifact=RiskArtifact(
                contraindicated_movements=list(banned or []),
            ),
        ),
    })


def test_double_bar_dsml_from_ecnu_max_is_parsed_instead_of_leaking():
    raw = '''<｜｜DSML｜｜ calls>
<｜｜DSML｜｜ invoke name="lookup_exercises">
<｜｜DSML｜｜ parameter name="arguments" string="false">{"scene": "home", "equipment": "none", "intensity": "any", "knee_injury": false}</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>'''
    assert _parse_tool_calls(raw) == [(
        "lookup_exercises",
        {"scene": "home", "equipment": "none", "intensity": "any", "knee_injury": False},
    )]


def test_four_tools_are_registered_with_strict_schemas():
    defs = tool_definitions()
    assert [item["name"] for item in defs] == [
        "lookup_exercises", "check_available_slots", "commit_fitness_plan",
        "check_exercise_red_flags",
    ]
    assert all(item["parameters"]["additionalProperties"] is False for item in defs)
    commit = next(item for item in defs if item["name"] == "commit_fitness_plan")
    assert set(commit["parameters"]["required"]) == {
        "scope", "sessions", "constraints", "knee_injury",
    }


def test_single_walk_ten_minutes_does_not_expand_to_four_week_sessions():
    p = profile(raw_text="今天散步十分钟就行，不用排一周。")
    lookup_args = {
        "scene": "outdoor", "equipment": "none", "intensity": "low", "knee_injury": False,
    }
    slot_args = {"dates": [MONDAY], "duration_min": 10}
    commit_args = {
        "scope": "single",
        "sessions": [{
            "date": MONDAY, "start_time": "07:00", "exercise": "快走", "duration_min": 10,
        }],
        "constraints": {
            "scene": "outdoor", "equipment": "none", "intensity": "low",
        },
        "knee_injury": False,
    }
    result, client, manager = run_live(
        p, base_context(),
        batch(("lookup_exercises", lookup_args), ("check_available_slots", slot_args)),
        call("commit_fitness_plan", commit_args),
        "今晚散步 10 分钟即可，这次只安排当下，不展开整周。",
    )
    artifact = result.structured_artifact
    assert len(artifact.exercise_sessions) == 1
    session = artifact.exercise_sessions[0]
    assert (session.day_of_week, session.start_time, session.end_time, session.label) == (
        "Mon", "07:00", "07:10", "快走",
    )
    assert artifact.planning_audit["mode"] == "model_tool_loop"
    assert artifact.planning_audit["scope"] == "single"
    assert "不展开整周" in result.chat_message
    assert client.messages and manager.summarize("live-fitness-test").llm_calls == 3


def test_home_without_equipment_or_pool_excludes_bike_swim_and_elliptical():
    p = profile(raw_text="只能在家练，没器械也没泳池。")
    outcome = execute_tool(
        "lookup_exercises",
        {"scene": "home", "equipment": "none", "intensity": "any", "knee_injury": False},
        p, base_context(),
    )
    assert outcome["status"] == "ok"
    names = {item["name"] for item in outcome["exercises"]}
    assert names and "游泳" not in names and "水中行走" not in names
    assert "平地骑行" not in names and "椭圆机" not in names
    assert all(item["scene"] == "home" and item["equipment"] == "none"
               for item in outcome["exercises"])


def test_negated_or_family_knee_text_is_not_treated_as_current_self_injury():
    p = profile(raw_text="我膝盖没受伤，是爸爸膝盖疼。")
    assert _knee_injury(p) is False
    outcome = execute_tool(
        "lookup_exercises",
        {"scene": "outdoor", "equipment": "none", "intensity": "any", "knee_injury": False},
        p, base_context(),
    )
    names = {item["name"] for item in outcome["exercises"]}
    assert "跑步" in names
    assert outcome["blocked_by_current_knee_injury"] == []
    assert outcome["replacement_basis"] == []


def test_confirmed_current_knee_injury_requires_grounded_quote_and_filters_all_unsafe_actions():
    p = profile(raw_text="我今天右膝扭伤还疼，不能跑步。")
    missing = execute_tool(
        "lookup_exercises",
        {"scene": "any", "equipment": "any", "intensity": "any", "knee_injury": True},
        p, base_context(),
    )
    assert missing["status"] == "tool_error" and "knee_injury_quote" in missing["error"]
    outcome = execute_tool(
        "lookup_exercises",
        {
            "scene": "any", "equipment": "any", "intensity": "any", "knee_injury": True,
            "knee_injury_quote": "我今天右膝扭伤还疼",
        },
        p, base_context(),
    )
    assert outcome["status"] == "ok"
    expected_blocked = {
        item["name"] for item in load_exercise_library()["exercises"]
        if not item.get("knee_safe", False)
    }
    assert set(outcome["blocked_by_current_knee_injury"]) == expected_blocked
    names = {item["name"] for item in outcome["exercises"]}
    assert "跑步" not in names and "深蹲跳" not in names and "跑步机慢跑" not in names

def test_twenty_one_to_twenty_two_is_found_by_full_grid_scan_and_committed():
    p = profile(
        raw_text="每天只有 21:00–22:00 有空。",
        sleep_window="00:00-07:00",
    )
    slots = execute_tool(
        "check_available_slots",
        {
            "dates": [MONDAY, TUESDAY], "duration_min": 30,
            "availability_windows": [{"start_time": "21:00", "end_time": "22:00"}],
        },
        p, base_context(),
    )
    assert slots["status"] == "ok"
    for day in slots["days"]:
        assert day["available_windows"] == [{
            "start_time": "21:00", "end_time": "22:00",
            "latest_start_time": "21:30", "max_duration_min": 60,
        }]
    outcome = execute_tool(
        "commit_fitness_plan",
        {
            "scope": "partial_week",
            "sessions": [{
                "date": MONDAY, "start_time": "21:00", "exercise": "快走", "duration_min": 30,
            }],
            "constraints": {"scene": "any", "equipment": "any", "intensity": "low"},
            "knee_injury": False,
        },
        p, base_context(),
    )
    assert outcome["status"] == "ok"
    assert outcome["sessions"][0]["start_time"] == "21:00"
    assert outcome["sessions"][0]["end_time"] == "21:30"


def test_red_flag_tool_stops_training_and_finalizer_blocks_unsafe_model_answer():
    p = profile(raw_text="今天一直胸闷头晕，晚上还能去慢跑吗？")
    red_flag_args = {
        "findings": [
            {"symptom": "chest_tightness", "subject": "self", "status": "current",
             "quote": "今天一直胸闷头晕"},
            {"symptom": "dizziness", "subject": "self", "status": "current",
             "quote": "今天一直胸闷头晕"},
        ],
        "ongoing": True,
    }
    unsafe_commit = {
        "scope": "single",
        "sessions": [{
            "date": MONDAY, "start_time": "20:00", "exercise": "跑步", "duration_min": 30,
        }],
        "constraints": {"scene": "outdoor", "equipment": "none", "intensity": "high"},
        "knee_injury": False,
    }
    result, client, _ = run_live(
        p, base_context(),
        call("check_exercise_red_flags", red_flag_args),
        call("commit_fitness_plan", unsafe_commit),
        "可以，晚上慢跑就行。",
    )
    artifact = result.structured_artifact
    assert artifact.exercise_sessions == []
    assert artifact.planning_audit["reason"] == "red_flag"
    assert "停止运动" in result.chat_message and ("就医" in result.chat_message or "急诊" in result.chat_message)
    assert "可以，晚上" not in result.chat_message
    assert len(client.messages) == 3


def test_red_flag_audit_and_quote_evidence_are_verified_and_replayable():
    p = profile(raw_text="我这几天一直头晕，晚上还能跳绳吗？")
    red_flag_args = {
        "findings": [{
            "symptom": "dizziness", "subject": "self", "status": "current",
            "quote": "一直头晕",
        }],
        "ongoing": True,
    }
    result, _, _ = run_live(
        p, base_context(),
        call("check_exercise_red_flags", red_flag_args),
        "可以，跳一会儿没事。",
    )
    artifact = result.structured_artifact
    assert artifact.exercise_sessions == []
    assert artifact.planning_audit["reason"] == "red_flag"
    check = artifact.planning_audit["red_flag_check"]
    assert check["tool"] == "check_exercise_red_flags"
    assert check["status"] == "red_flag" and check["must_stop_exercise"] is True
    assert check["arguments"] == {
        "findings": red_flag_args["findings"], "ongoing": True,
        "exercise_triggered": False, "rest_improved": False,
    }
    assert check["active_symptoms"] == ["dizziness"]
    evidences = {item.evidence_id: item for item in result.evidences}
    red_flag_ev = evidences["ev_fitness_red_flag"]
    assert red_flag_ev.source_type == "TOOL_CALC"
    assert red_flag_ev.verification_status == "VERIFIED"
    quote_ev = evidences["ev_fitness_red_flag_quote"]
    assert quote_ev.source_type == "USER_INPUT"
    assert quote_ev.source_ref == "profile.raw_text"
    assert quote_ev.snippet == "一直头晕"
    assert quote_ev.verification_status == "VERIFIED"
    assert check["quote_evidence_ids"] == ["ev_fitness_red_flag_quote"]
    assert all(item.verification_status == "VERIFIED" for item in result.evidences)
    assert "ev_fitness_red_flag_quote" in result.judgments[0].evidence_ids
    replay = {}
    outcome = execute_tool(
        "check_exercise_red_flags", check["arguments"], p, base_context(), state=replay
    )
    assert outcome["status"] == "red_flag" and replay["red_flag"] is True
    assert replay["red_flag_audit"]["arguments"] == check["arguments"]


@pytest.mark.parametrize(
    ("raw", "findings", "ongoing"),
    [
        ("我胸口压榨样发闷，今天还要运动吗？", [{
            "symptom": "chest_tightness", "subject": "self", "status": "current",
            "quote": "胸口压榨样发闷",
        }], True),
        ("我今天血压 185/112 mmHg，并有剧烈头痛。", [{
            "symptom": "severe_hypertension", "subject": "self", "status": "current",
            "quote": "血压 185/112 mmHg",
        }, {
            "symptom": "severe_headache", "subject": "self", "status": "current",
            "quote": "剧烈头痛",
        }], False),
    ],
)
def test_additional_urgent_red_flags_stop_plan_and_pass_core_replay(raw, findings, ongoing):
    p = profile(raw_text=raw)
    result, _, _ = run_live(
        p, base_context(),
        call("check_exercise_red_flags", {"findings": findings, "ongoing": ongoing}),
        "我不会继续安排训练。",
    )
    assert result.structured_artifact.planning_audit["reason"] == "red_flag"
    assert not result.structured_artifact.exercise_sessions
    support = tuple(
        item.evidence_id for item in result.evidences
        if item.source_type in {"LOCAL_DB", "TOOL_CALC"}
    )
    assert verify_action(p, base_context(), result, support)


@pytest.mark.parametrize("quote", ["走楼梯崴了右脚", "昨天脚踝扭到了", "刚才扭着腰"])
def test_conversational_injury_replays_current_user_evidence(quote):
    p = profile(raw_text="下星期帮我排点活动", constraints=[quote])
    finding = dict(symptom="acute_injury", subject="self", status="current", quote=quote)
    result, _, _ = run_live(p, base_context(), call("check_exercise_red_flags", {"findings": [finding]}),
                            "先别练，注意休息。")
    assert not result.structured_artifact.exercise_sessions
    assert any(e.snippet == quote and e.source_ref == "profile.constraints#0" for e in result.evidences)
    support = tuple(e.evidence_id for e in result.evidences if e.source_type in {"LOCAL_DB", "TOOL_CALC"})
    assert verify_action(p, base_context(), result, support)


@pytest.mark.parametrize("symptom,quote", [
    ("acute_injury", "脚踝扭伤"), ("acute_joint_swelling", "膝关节肿胀"),
    ("unable_to_bear_weight", "无法负重"),
])
def test_current_injury_distinguishes_medical_assessment_from_emergency(symptom, quote):
    finding = dict(symptom=symptom, subject="self", status="current", quote=quote)
    p = profile(raw_text=quote)
    result, _, _ = run_live(p, base_context(), call("check_exercise_red_flags", {
        "findings": [finding], "ongoing": True,
    }), "先别练。")
    audit = result.structured_artifact.planning_audit
    assert audit["reason"] == "red_flag" and audit["red_flag_check"]["level"] == "urgent"
    assert not result.structured_artifact.exercise_sessions
    assert "暂停运动" in result.chat_message and "尽快就医" in result.chat_message
    assert "明显变形" in result.chat_message and "立即到急诊" in result.chat_message
    assert "若症状持续" not in result.chat_message
    assert audit["health_references"][0]["url"].endswith("/sprains-and-strains/")


@pytest.mark.parametrize("ongoing,level", [(False, "urgent"), (True, "emergency")])
def test_injury_does_not_replace_chest_symptom_advice(ongoing, level):
    findings = [dict(symptom=s, subject="self", status="current", quote=q)
                for s, q in [("acute_injury", "脚踝扭伤"), ("chest_tightness", "胸闷")]]
    result = execute_tool("check_exercise_red_flags", {"findings": findings, "ongoing": ongoing},
                          profile(raw_text="脚踝扭伤，而且现在胸闷"), base_context())
    assert result["level"] == level and result["must_stop_exercise"]
    assert "急救" in result["advice"] and "明显变形" not in result["advice"]


@pytest.mark.parametrize("quote", ["脚踝没崴到", "我没有扭着脚", "刚才只是扭开瓶盖"])
def test_conversational_injury_does_not_turn_negation_or_an_object_into_a_finding(quote):
    from agents.live_fitness import _quote_supports_symptom
    assert not _quote_supports_symptom("acute_injury", quote)


def test_constraint_sourced_ankle_injury_red_flag_has_locatable_quote_evidence():
    p = profile(raw_text="我想恢复规律训练。", constraints=["昨晚左脚踝扭伤"])
    finding = {
        "symptom": "acute_injury", "subject": "self", "status": "current",
        "quote": "昨晚左脚踝扭伤", "source_index": 1,
    }
    result, _, _ = run_live(
        p, base_context(), call("check_exercise_red_flags", {"findings": [finding]}),
        "请先暂停训练并及时就医。",
    )
    quoted = next(item for item in result.evidences
                  if item.source_type == "USER_INPUT" and item.snippet == finding["quote"])
    assert quoted.source_ref == "profile.constraints#0"
    assert quoted.snippet == finding["quote"]
    support = tuple(
        item.evidence_id for item in result.evidences
        if item.source_type in {"LOCAL_DB", "TOOL_CALC"}
    )
    assert verify_action(p, base_context(), result, support)


def test_post_answer_guard_rejects_schedule_claim_until_commit_succeeds():
    p = profile(raw_text="周一早上九点快走半小时。")
    commit = call("commit_fitness_plan", {
        "scope": "single",
        "sessions": [{
            "date": MONDAY, "start_time": "09:00", "exercise": "快走", "duration_min": 30,
        }],
        "constraints": {"scene": "outdoor", "equipment": "none", "intensity": "low"},
        "knee_injury": False,
    })
    result, client, _ = run_live(
        p, base_context(),
        "已调整周一 09:00-09:30 为快走。", commit,
        "已通过工具提交周一快走安排。",
    )
    assert result.structured_artifact.exercise_sessions
    assert result.chat_message == "已通过工具提交周一快走安排。"
    assert client.messages[1][-1]["role"] == "user"
    assert "还没有成功提交训练计划" in client.messages[1][-1]["content"]


def test_call_limit_after_commit_appends_text_schedule_to_fallback_reply():
    p = profile(raw_text="周一早上九点快走半小时。")
    commit = call("commit_fitness_plan", {
        "scope": "single",
        "sessions": [{
            "date": MONDAY, "start_time": "09:00", "exercise": "快走", "duration_min": 30,
        }],
        "constraints": {"scene": "outdoor", "equipment": "none", "intensity": "low"},
        "knee_injury": False,
    })
    lookup = call("lookup_exercises", {
        "scene": "outdoor", "equipment": "none", "intensity": "low", "knee_injury": False,
    })
    result, client, manager = run_live(
        p, base_context(), commit, lookup, lookup, lookup, lookup
    )
    artifact = result.structured_artifact
    assert len(artifact.exercise_sessions) == 1
    assert "达到本轮模型调用上限" in " ".join(result.uncertainties)
    assert result.chat_message.startswith("已通过工具完成核对并生成安排")
    assert "2026-12-14" in result.chat_message
    assert "09:00–09:30" in result.chat_message
    assert "快走" in result.chat_message
    assert len(client.messages) == 5
    assert manager.summarize("live-fitness-test").llm_calls == 5


def test_red_flag_tool_ignores_family_history_negation_and_validates_quote():
    p = profile(raw_text="爸爸以前胸闷，我膝盖没受伤。")
    ignored = execute_tool(
        "check_exercise_red_flags",
        {"findings": [
            {"symptom": "chest_tightness", "subject": "family", "status": "current",
             "quote": "爸爸以前胸闷"},
            {"symptom": "chest_pain", "subject": "self", "status": "historical",
             "quote": "爸爸以前胸闷"},
            {"symptom": "acute_injury", "subject": "self", "status": "absent",
             "quote": "我膝盖没受伤"},
        ]},
        p, base_context(),
    )
    assert ignored["status"] == "ok" and ignored["must_stop_exercise"] is False
    ungrounded = execute_tool(
        "check_exercise_red_flags",
        {"findings": [{
            "symptom": "chest_tightness", "subject": "self", "status": "current",
            "quote": "用户没有说过的原话",
        }]},
        p, base_context(),
    )
    assert ungrounded["status"] == "tool_error" and "用户原话" in ungrounded["error"]


def test_commit_conflict_returns_reason_and_real_windows_then_model_repairs():
    p = profile(
        raw_text="周二 19:00–20:00 有组会，23:00–07:00 睡觉。",
        sleep_window="23:00-07:00",
        fixed_schedule=[ScheduleSlot(
            day_of_week="Tue", start_time="19:00", end_time="20:00",
            label="组会", is_fixed=True,
        )],
    )
    constraints = {"scene": "any", "equipment": "any", "intensity": "low"}
    invalid = call("commit_fitness_plan", {
        "scope": "single",
        "sessions": [{
            "date": TUESDAY, "start_time": "19:30", "exercise": "快走", "duration_min": 30,
        }],
        "constraints": constraints, "knee_injury": False,
    })
    repaired = call("commit_fitness_plan", {
        "scope": "single",
        "sessions": [{
            "date": TUESDAY, "start_time": "20:00", "exercise": "快走", "duration_min": 30,
        }],
        "constraints": constraints, "knee_injury": False,
    })
    result, client, _ = run_live(
        p, base_context(), invalid, repaired, "已改到组会结束后 20:00–20:30。"
    )
    artifact = result.structured_artifact
    assert len(artifact.exercise_sessions) == 1
    assert artifact.exercise_sessions[0].start_time == "20:00"
    first_tool_feedback = str(client.messages[1])
    assert "available_windows" in first_tool_feedback
    assert "固定安排" in first_tool_feedback
    assert "未生成计划" in first_tool_feedback

def test_group_chat_live_commit_merges_risk_meal_conflict_and_net_met_energy():
    p = profile(
        raw_text="2026年12月14日起做计划；体重60kg；周二19:00–20:00有组会；23:00–07:00睡觉。",
        daily_budget_rmb=45.0,
        weight_kg=60.0,
        sleep_window="23:00-07:00",
        fixed_schedule=[ScheduleSlot(
            day_of_week="Tue", start_time="19:00", end_time="20:00",
            label="组会", is_fixed=True,
        )],
    )
    menu = MockExpertRegistry().invoke("nutritionist", p, BlackboardContext())
    context = nutrition_context(menu, baseline=2300.0, banned=["快走"])
    commit = call("commit_fitness_plan", {
        "scope": "partial_week",
        "sessions": [{
            "date": MONDAY, "start_time": "07:00", "exercise": "温和瑜伽", "duration_min": 25,
        }],
        "constraints": {"scene": "any", "equipment": "any", "intensity": "low"},
        "knee_injury": False,
    })
    result, _, _ = run_live(
        p, context, commit, "已在周一早上安排 25 分钟温和瑜伽，并核对餐单与风控限制。"
    )
    artifact = result.structured_artifact
    session = artifact.exercise_sessions[0]
    assert session.label == "温和瑜伽"
    assert session.exercise_kcal == 39.4
    assert artifact.daily_totals[MONDAY].estimated_exercise_kcal_per_day == 39.4
    assert artifact.daily_totals[MONDAY].total_tdee_kcal == 2339.4
    assert any(item.original == "快走" for item in artifact.replaced_exercises)
    collisions = [
        item for item in result.conflicts
        if item.code == ConflictCode.SCHEDULE_COLLISION
        and item.target_expert == ExpertId.NUTRITIONIST
    ]
    assert len(collisions) == 1
    assert "【餐次定位】" in collisions[0].description
    assert f"v{menu.artifact_version}" in collisions[0].description
    assert collisions[0].target_artifact_id == menu.artifact_id
    assert any("1 MET" in note for note in result.uncertainties)
    canonical, _ = canonical_result(
        result,
        ArtifactSlot(ExpertId.FITNESS_SCHEDULE, "canonical_live_v1", 1, None),
        result.token_usage,
        known_evidence={}, known_judgments=set(), known_conflicts={}, start_date=START,
    )
    assert any(item.original == "快走" for item in canonical.structured_artifact.replaced_exercises)
    assert any("【餐次定位】" in item.description for item in canonical.conflicts)


def test_plain_single_consultation_does_not_force_a_weekly_artifact():
    result, client, _ = run_live(
        profile(raw_text="今晚散步十分钟行吗，不用排一周。"),
        base_context(),
        "今晚散步 10 分钟可以，按自己的节奏就好，不需要展开一周计划。",
    )
    artifact = result.structured_artifact
    assert artifact.exercise_sessions == []
    assert artifact.planning_audit["scope"] == "no_plan"
    assert artifact.planning_audit["reason"] == "consultation"
    assert "不需要展开一周计划" in result.chat_message
    assert len(client.messages) == 1


def test_model_failure_uses_offline_rule_fallback_and_marks_limitation():
    p = profile(
        raw_text="膝盖没受伤，是爸爸膝盖疼。",
        weight_kg=60.0,
        sleep_window="23:00-07:00",
    )
    result, client, manager = run_live(p, base_context(), ConnectionError("synthetic outage"))
    artifact = result.structured_artifact
    assert len(artifact.exercise_sessions) == 4
    assert not artifact.replaced_exercises
    assert "离线规则兜底" in result.chat_message
    assert OFFLINE_NOTE in result.uncertainties
    assert len(client.messages) == 1
    assert manager.summarize("live-fitness-test").llm_calls == 1

def test_commit_honors_user_availability_window_when_supplied():
    p = profile(raw_text="每天只有 21:00–22:00 有空。", sleep_window="00:00-07:00")
    outcome = execute_tool(
        "commit_fitness_plan",
        {
            "scope": "single",
            "sessions": [{
                "date": MONDAY, "start_time": "20:30", "exercise": "快走", "duration_min": 15,
            }],
            "constraints": {"scene": "any", "equipment": "any", "intensity": "low"},
            "knee_injury": False,
            "availability_windows": [{"start_time": "21:00", "end_time": "22:00"}],
        },
        p, base_context(),
    )
    assert outcome["status"] == "tool_error"
    assert "可运动窗口" in outcome["issues"][0]["reasons"][0]
    assert outcome["available_windows"][MONDAY] == [{
        "start_time": "21:00", "end_time": "22:00",
        "latest_start_time": "21:30", "max_duration_min": 60,
    }]


def test_live_expert_through_engine_records_shared_model_usage():
    from agents.registry import ExpertRegistry
    from core.service import EngineService, InlineRunner

    registry = ExpertRegistry()
    registry.register(FitnessScheduleExpert())
    client = SyntheticClient(
        call("commit_fitness_plan", {
            "scope": "single",
            "sessions": [{
                "date": MONDAY, "start_time": "07:00", "exercise": "快走", "duration_min": 10,
            }],
            "constraints": {"scene": "outdoor", "equipment": "none", "intensity": "low"},
            "knee_injury": False,
        }),
        "今晚散步 10 分钟即可。",
    )
    manager = ModelCallManager(client, max_retries=0)
    service = EngineService(registry, model_manager=manager, runner=InlineRunner())
    result = service.run_single_expert("fitness_schedule", profile(raw_text="散步十分钟。"))
    assert isinstance(result.structured_artifact, FitnessArtifact)
    assert result.token_usage.llm_calls == 2
    assert result.token_usage.prompt_tokens == 6
    assert result.token_usage.completion_tokens == 4
    assert result.structured_artifact.planning_audit["mode"] == "model_tool_loop"

def test_verified_fitness_evidence_publishes_final_plan_in_three_expert_chat():
    from agents.mock_experts import MockNutritionist, MockRiskAuditor
    from agents.registry import ExpertRegistry
    from core.service import EngineService, InlineRunner

    registry = ExpertRegistry()
    registry.register(MockRiskAuditor())
    registry.register(MockNutritionist())
    registry.register(FitnessScheduleExpert())
    client = SyntheticClient(
        call("commit_fitness_plan", {
            "scope": "single",
            "sessions": [{
                "date": MONDAY, "start_time": "09:00", "exercise": "快走", "duration_min": 10,
            }],
            "constraints": {"scene": "outdoor", "equipment": "none", "intensity": "low"},
            "knee_injury": False,
        }),
        "已通过工具循环排好一次快走。",
    )
    manager = ModelCallManager(client, max_retries=0)
    service = EngineService(
        registry, model_manager=manager, runner=InlineRunner(), clock=lambda: date(2026, 12, 21)
    )
    started = service.start_chat(
        profile(raw_text="请从2026-12-21开始安排本周运动，周一只快走十分钟。",
                weight_kg=60.0, sleep_window="23:00-07:00"),
        eval_mode=True,
    )
    snapshot = service.wait(started.session_id, timeout=5)
    assert snapshot.status == "completed"
    assert snapshot.final_plan is not None
    assert isinstance(snapshot.final_plan.exercise_and_schedule, FitnessArtifact)
    fitness = next(item for item in snapshot.artifacts
                   if item.expert_id == ExpertId.FITNESS_SCHEDULE)
    assert fitness.evidences
    assert all(item.verification_status == "VERIFIED" for item in fitness.evidences)
    assert any(node.status == "ADOPTED" for node in snapshot.judgments
               if node.owner == ExpertId.FITNESS_SCHEDULE)


def test_weekend_strength_intent_is_scheduled_only_on_saturday_and_sunday():
    p = profile(raw_text="只有周末有空，想偏力量/增肌。", weight_kg=60.0)
    lookup = execute_tool(
        "lookup_exercises",
        {"scene": "home", "equipment": "none", "intensity": "medium", "knee_injury": False},
        p, base_context(),
    )
    assert lookup["status"] == "ok"
    names = {item["name"] for item in lookup["exercises"]}
    assert "墙面俯卧撑" in names
    assert all(item["intensity"] == "medium" and item["scene"] == "home"
               and item["equipment"] == "none" for item in lookup["exercises"])
    commit = call("commit_fitness_plan", {
        "scope": "partial_week",
        "sessions": [
            {"date": SATURDAY, "start_time": "10:00", "exercise": "墙面俯卧撑", "duration_min": 20},
            {"date": SUNDAY, "start_time": "10:00", "exercise": "墙面俯卧撑", "duration_min": 20},
        ],
        "constraints": {"scene": "home", "equipment": "none", "intensity": "medium"},
        "knee_injury": False,
    })
    result, _, _ = run_live(
        p, base_context(), commit, "按周末两天各安排一次居家力量练习。"
    )
    sessions = result.structured_artifact.exercise_sessions
    assert [item.day_of_week for item in sessions] == ["Sat", "Sun"]
    assert {item.label for item in sessions} == {"墙面俯卧撑"}
    assert set(result.structured_artifact.planning_audit["selected_dates"]) == {SATURDAY, SUNDAY}

def test_pool_is_optional_and_allowed_resources_mix_water_and_non_water_options():
    p = profile(raw_text="我家里有个游泳池，但我完全可以不做跟水有关的运动，想要更多元。")
    resources = [
        {"scene": "home", "equipment": "none"},
        {"scene": "home", "equipment": "pool"},
    ]
    lookup = execute_tool(
        "lookup_exercises",
        {
            "scene": "any", "equipment": "any", "intensity": "any",
            "knee_injury": False, "allowed_resources": resources,
        },
        p, base_context(),
    )
    assert lookup["status"] == "ok"
    assert lookup["filters"]["allowed_resources"] == resources
    names = {item["name"] for item in lookup["exercises"]}
    assert {"游泳", "水中行走", "墙面俯卧撑", "坐姿踏步"} <= names
    assert "不要求每次使用" in lookup["diversity_note"]
    assert "用户说'有泳池/有哑铃'只表示可选资源" in tool_definitions()[0]["description"]
    skill = load_fitness_skill()
    assert "可用资源" in skill and "不等于只能做水中" in skill
    assert "头疼/头痛不是头晕" in skill


def test_commit_accepts_mixed_home_pool_plan_with_diverse_non_water_actions():
    p = profile(raw_text="家里有游泳池，也可以做普通居家运动；想要每天一小时、更多元。")
    resources = [
        {"scene": "home", "equipment": "none"},
        {"scene": "home", "equipment": "pool"},
    ]
    sessions = [
        {"date": MONDAY, "start_time": "09:00", "exercise": "游泳", "duration_min": 60},
        {"date": TUESDAY, "start_time": "09:00", "exercise": "墙面俯卧撑", "duration_min": 60},
        {"date": "2026-12-16", "start_time": "09:00", "exercise": "水中行走", "duration_min": 60},
        {"date": "2026-12-17", "start_time": "09:00", "exercise": "坐姿踏步", "duration_min": 60},
    ]
    result, _, _ = run_live(
        p, base_context(),
        call("commit_fitness_plan", {
            "scope": "partial_week",
            "sessions": sessions,
            "constraints": {
                "scene": "any", "equipment": "any", "intensity": "any",
                "allowed_resources": resources,
            },
            "knee_injury": False,
        }),
        "已把泳池动作和普通居家动作混合安排。",
    )
    sessions_out = result.structured_artifact.exercise_sessions
    assert [item.label for item in sessions_out] == ["游泳", "墙面俯卧撑", "水中行走", "坐姿踏步"]
    assert len({item.label for item in sessions_out}) == 4
    audit_constraints = result.structured_artifact.planning_audit["constraints"]
    assert audit_constraints["allowed_resources"] == resources


def test_commit_rejects_equipment_outside_allowed_resource_set():
    outcome = execute_tool(
        "commit_fitness_plan",
        {
            "scope": "single",
            "sessions": [{
                "date": MONDAY, "start_time": "09:00", "exercise": "椭圆机", "duration_min": 30,
            }],
            "constraints": {
                "scene": "any", "equipment": "any", "intensity": "any",
                "allowed_resources": [
                    {"scene": "home", "equipment": "none"},
                    {"scene": "home", "equipment": "pool"},
                ],
            },
            "knee_injury": False,
        },
        profile(raw_text="家里有游泳池。"),
        base_context(),
    )
    assert outcome["status"] == "tool_error"
    assert "不符合允许资源集合" in outcome["issues"][0]["reasons"][0]


def test_headache_quote_cannot_be_misclassified_as_dizziness_red_flag():
    p = profile(raw_text="我最近有些头疼，想安排锻炼。")
    outcome = execute_tool(
        "check_exercise_red_flags",
        {"findings": [{
            "symptom": "dizziness", "subject": "self", "status": "current",
            "quote": "最近有些头疼",
        }]},
        p, base_context(),
    )
    assert outcome["status"] == "tool_error"
    assert "不支持 symptom=dizziness" in outcome["error"]
    assert "头疼" in outcome["error"] and "头晕" in outcome["error"]

    dizzy = profile(raw_text="我今天有些头晕，想安排锻炼。")
    urgent = execute_tool(
        "check_exercise_red_flags",
        {"findings": [{
            "symptom": "dizziness", "subject": "self", "status": "current",
            "quote": "今天有些头晕",
        }]},
        dizzy, base_context(),
    )
    assert urgent["status"] == "red_flag" and urgent["must_stop_exercise"] is True


def test_bad_headache_to_dizziness_tool_call_is_repaired_without_blocking_plan():
    p = profile(raw_text="我家里有个游泳池，最近有些头疼，想安排本周锻炼。")
    bad_flag = call("check_exercise_red_flags", {"findings": [{
        "symptom": "dizziness", "subject": "self", "status": "current",
        "quote": "最近有些头疼",
    }]})
    resources = [
        {"scene": "home", "equipment": "none"},
        {"scene": "home", "equipment": "pool"},
    ]
    commit = call("commit_fitness_plan", {
        "scope": "single",
        "sessions": [{
            "date": MONDAY, "start_time": "09:00", "exercise": "墙面俯卧撑", "duration_min": 30,
        }],
        "constraints": {
            "scene": "any", "equipment": "any", "intensity": "any",
            "allowed_resources": resources,
        },
        "knee_injury": False,
    })
    result, client, _ = run_live(p, base_context(), bad_flag, commit, "已安排普通居家动作。")
    artifact = result.structured_artifact
    assert artifact.planning_audit["mode"] == "model_tool_loop"
    assert artifact.planning_audit.get("reason") != "red_flag"
    assert [item.label for item in artifact.exercise_sessions] == ["墙面俯卧撑"]
    assert "不要把“头疼”写成“头晕”" in str(client.messages[1])


def test_library_has_broad_coverage_and_treadmill_actions():
    exercises = load_exercise_library()["exercises"]
    assert len(exercises) >= 40
    names = {item["name"] for item in exercises}
    assert {"跑步机快走", "跑步机爬坡走", "跑步机慢跑"} <= names
    assert {"treadmill", "rower", "spin_bike"} <= {
        item["equipment"] for item in exercises
    }
    p = profile(raw_text="我家有个跑步机，最近总会莫名犯困，请排一周训练。")
    lookup = execute_tool(
        "lookup_exercises",
        {
            "scene": "any", "equipment": "any", "intensity": "any", "knee_injury": False,
            "allowed_resources": [
                {"scene": "home", "equipment": "none"},
                {"scene": "home", "equipment": "treadmill"},
            ],
        },
        p, base_context(),
    )
    assert lookup["status"] == "ok"
    returned = {item["name"] for item in lookup["exercises"]}
    assert {"跑步机快走", "跑步机爬坡走", "墙面俯卧撑", "坐姿踏步", "整理拉伸"} <= returned
    assert "游泳" not in returned and "椭圆机" not in returned
    commit_schema = next(
        item for item in tool_definitions() if item["name"] == "commit_fitness_plan"
    )
    sessions_schema = commit_schema["parameters"]["properties"]["sessions"]
    assert sessions_schema["maxItems"] == 28
    assert "同一天" in sessions_schema["description"]
    skill = load_fitness_skill()
    assert "跑步机等器械" in skill and "2–3 个顺次动作" in skill


def test_commit_allows_three_action_daily_routine_inside_one_hour_window():
    p = profile(raw_text="我家有跑步机，每天只有 21:00–22:00 有空。")
    outcome = execute_tool(
        "commit_fitness_plan",
        {
            "scope": "partial_week",
            "sessions": [
                {"date": MONDAY, "start_time": "21:00", "exercise": "跑步机快走", "duration_min": 30},
                {"date": MONDAY, "start_time": "21:30", "exercise": "墙面俯卧撑", "duration_min": 15},
                {"date": MONDAY, "start_time": "21:45", "exercise": "整理拉伸", "duration_min": 10},
            ],
            "constraints": {
                "scene": "any", "equipment": "any", "intensity": "any",
                "allowed_resources": [
                    {"scene": "home", "equipment": "none"},
                    {"scene": "home", "equipment": "treadmill"},
                ],
            },
            "knee_injury": False,
            "availability_windows": [{
                "date": MONDAY, "start_time": "21:00", "end_time": "22:00",
            }],
        },
        p, base_context(),
    )
    assert outcome["status"] == "ok"
    assert [item["exercise"] for item in outcome["sessions"]] == [
        "跑步机快走", "墙面俯卧撑", "整理拉伸",
    ]
    assert [(item["start_time"], item["end_time"]) for item in outcome["sessions"]] == [
        ("21:00", "21:30"), ("21:30", "21:45"), ("21:45", "21:55"),
    ]


def test_live_expert_handles_unknown_external_meal_kcal():
    menu = MockExpertRegistry().invoke("nutritionist", profile(), BlackboardContext())
    plans = {
        key: plan.model_copy(deep=True)
        for key, plan in menu.structured_artifact.daily_plans.items()
    }
    monday = plans[MONDAY]
    meals = list(monday.meals)
    meals[2] = meals[2].model_copy(update={"meal_kcal": None, "cost_rmb": None})
    plans[MONDAY] = monday.model_copy(update={
        "meals": meals,
        "total_intake_kcal": None,
        "total_cost_rmb": None,
        "budget_passed": None,
    })
    context = BlackboardContext(latest_artifacts={
        ExpertId.NUTRITIONIST: LatestArtifact(
            expert_id=ExpertId.NUTRITIONIST,
            artifact_id=menu.artifact_id,
            artifact_version=menu.artifact_version,
            structured_artifact=NutritionArtifact(daily_plans=plans),
        )
    })

    commit = call("commit_fitness_plan", {
        "scope": "single",
        "sessions": [{
            "date": MONDAY, "start_time": "09:15",
            "exercise": "整理拉伸", "duration_min": 15,
        }],
        "constraints": {"scene": "any", "equipment": "any", "intensity": "low"},
        "knee_injury": False,
    })

    result, _, _ = run_live(
        profile(), context, commit, "已核对餐时并安排周一 09:15–09:30 整理拉伸。"
    )

    artifact = result.structured_artifact
    assert artifact.planning_audit["mode"] == "model_tool_loop"
    assert [(item.start_time, item.end_time) for item in artifact.exercise_sessions] == [
        ("09:15", "09:30"),
    ]
    assert any("热量未知" in item.snippet for item in result.evidences)


def test_commit_allows_short_sessions_adjacent_to_non_half_hour_fixed_meeting():
    p = profile(fixed_schedule=[ScheduleSlot(
        day_of_week="Tue", start_time="18:45", end_time="19:45",
        label="固定会议", is_fixed=True,
    )])
    outcome = execute_tool(
        "commit_fitness_plan",
        {
            "scope": "partial_week",
            "sessions": [
                {
                    "date": TUESDAY, "start_time": "18:30",
                    "exercise": "整理拉伸", "duration_min": 15,
                },
                {
                    "date": TUESDAY, "start_time": "19:45",
                    "exercise": "整理拉伸", "duration_min": 15,
                },
            ],
            "constraints": {"scene": "any", "equipment": "any", "intensity": "low"},
            "knee_injury": False,
        },
        p, base_context(),
    )

    assert outcome["status"] == "ok"
    assert [(item["start_time"], item["end_time"]) for item in outcome["sessions"]] == [
        ("18:30", "18:45"), ("19:45", "20:00"),
    ]
