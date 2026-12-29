"""Offline tests for the M2 three-expert live acceptance CLI."""

from __future__ import annotations

from datetime import date, timedelta

from core.schemas import (
    ActivityDay,
    DispatchEvent,
    EvidenceItem,
    ExerciseSession,
    ExpertId,
    ExpertResult,
    FinalHealthPlan,
    FitnessArtifact,
    Meal,
    NutritionArtifact,
    NutritionDay,
    RiskArtifact,
    SessionSnapshot,
    TokenUsage,
)
from scripts.run_m2_three_experts_live import (
    evaluate_snapshot,
    format_report,
    make_acceptance_profile,
)

START = date(2026, 12, 21)
DAYS = [(START + timedelta(days=index)).isoformat() for index in range(7)]
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _good_snapshot() -> tuple[SessionSnapshot, object]:
    profile = make_acceptance_profile(START)
    meals = [
        Meal(start_time="07:30", end_time="08:00", foods=["早餐"], meal_kcal=500,
             cost_rmb=10, meal_slot="breakfast"),
        Meal(start_time="12:00", end_time="12:30", foods=["午餐"], meal_kcal=700,
             cost_rmb=15, meal_slot="lunch"),
        Meal(start_time="18:30", end_time="19:00", foods=["晚餐"], meal_kcal=600,
             cost_rmb=15, meal_slot="dinner"),
    ]
    nutrition = NutritionArtifact(daily_plans={
        day: NutritionDay(
            daily_target_kcal=None, baseline_tdee_kcal=None, total_intake_kcal=None,
            total_cost_rmb=None, total_purine_mg=None, budget_passed=None,
            meals=[meal.model_copy(deep=True) for meal in meals],
        )
        for day in DAYS
    })
    sessions = []
    labels = (("快走", "墙面俯卧撑"), ("太极", "整理拉伸"))
    for index, day in enumerate(DAYS):
        weekday = WEEKDAYS[date.fromisoformat(day).weekday()]
        first, second = labels[index % len(labels)]
        sessions.extend([
            ExerciseSession(day_of_week=weekday, start_time="09:00", end_time="09:20",
                            label=first, is_fixed=False, exercise_kcal=None),
            ExerciseSession(day_of_week=weekday, start_time="09:35", end_time="09:55",
                            label=second, is_fixed=False, exercise_kcal=None),
        ])
    fitness = FitnessArtifact(
        weekly_schedule_slots=[],
        exercise_sessions=sessions,
        replaced_exercises=[],
        daily_totals={
            day: ActivityDay(estimated_exercise_kcal_per_day=None, total_tdee_kcal=None,
                             sleep_hours_per_day=8.0, sleep_guard_passed=True)
            for day in DAYS
        },
        planning_audit={
            "mode": "model_tool_loop",
            "constraints": {"allowed_resources": [
                {"scene": "home", "equipment": "none"},
                {"scene": "home", "equipment": "pool"},
                {"scene": "outdoor", "equipment": "none"},
            ]},
            "warnings": [],
        },
    )
    nutrition_evidence = [
        EvidenceItem(
            evidence_id=f"ev_meal_{day}", source_type="AGENT_CLAIM",
            source_ref=f"nutritionist:nutrition_v1:{day}", snippet=f"{day} 三餐餐时",
            created_by=ExpertId.FITNESS_SCHEDULE, verification_status="VERIFIED",
        )
        for day in DAYS
    ]
    usage = TokenUsage(prompt_tokens=1, completion_tokens=1, total_tokens=2, llm_calls=1)
    results = [
        ExpertResult(expert_id=ExpertId.RISK_AUDITOR, artifact_id="risk_v1", artifact_version=1,
                     chat_message="风险已核对", structured_artifact=RiskArtifact(),
                     token_usage=usage),
        ExpertResult(expert_id=ExpertId.NUTRITIONIST, artifact_id="nutrition_v1", artifact_version=1,
                     chat_message="餐单已核算", structured_artifact=nutrition,
                     token_usage=usage),
        ExpertResult(expert_id=ExpertId.FITNESS_SCHEDULE, artifact_id="fitness_v1", artifact_version=1,
                     chat_message="已按模型工具循环排程", structured_artifact=fitness,
                     evidences=nutrition_evidence, token_usage=usage),
    ]
    dispatches = [
        DispatchEvent(
            step_index=index + 1, action="INVOKE_EXPERT", reason="test",
            timestamp="2026-12-20T00:00:00+00:00", target_expert=expert,
            outcome=f"{expert.value} 返回 v1",
        )
        for index, expert in enumerate(
            (ExpertId.RISK_AUDITOR, ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE)
        )
    ]
    final_plan = FinalHealthPlan(
        meal_plan=nutrition, exercise_and_schedule=fitness, summary_markdown="ok"
    )
    snapshot = SessionSnapshot(
        session_id="test-session", status="completed", profile=profile,
        artifacts=results, dispatch_logs=dispatches, final_plan=final_plan,
        total_token_usage=TokenUsage(prompt_tokens=3, completion_tokens=3,
                                     total_tokens=6, llm_calls=3),
        elapsed_ms=100,
    )
    return snapshot, profile


def test_acceptance_scenario_requests_all_three_m2_behaviors():
    profile = make_acceptance_profile(START)
    assert profile.plan_start_date == "2026-12-21"
    assert profile.fixed_schedule[0].day_of_week == "Tue"
    assert "可选游泳池和跑步机" in profile.raw_text
    assert "每天多几个动作" in profile.raw_text
    assert profile.daily_budget_rmb == 52


def test_evaluator_passes_complete_real_shape_snapshot():
    snapshot, profile = _good_snapshot()
    report = evaluate_snapshot(snapshot, profile)
    assert report["passed"], report["issues"]
    assert report["meal_plan"] == {"present": True, "days": 7, "meals": 21}
    assert report["action_plan"]["mode"] == "model_tool_loop"
    assert report["action_plan"]["multi_action_days"] == 7
    assert report["action_plan"]["non_pool_exercises"]
    assert "结论：PASS" in format_report(report)


def test_evaluator_rejects_single_action_days_and_missing_final_artifacts():
    snapshot, profile = _good_snapshot()
    fitness = snapshot.final_plan.exercise_and_schedule
    fitness.exercise_sessions = [
        item for item in fitness.exercise_sessions if item.label == "快走"
    ]
    snapshot.final_plan.exercise_and_schedule = fitness
    snapshot.final_plan.meal_plan = None
    report = evaluate_snapshot(snapshot, profile)
    assert not report["passed"]
    assert any("多动作日" in item or "两个及以上动作" in item for item in report["issues"])
    assert "最终方案未发布结构化餐单" in report["issues"]