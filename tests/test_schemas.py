"""M0 交接自测。所有输入均为本地示例，不调用模型或服务。"""

import json

import pytest
from pydantic import ValidationError

from core import schemas as s


WEEK = [f"2026-12-{day}" for day in range(14, 21)]
NOW = "2026-12-14T09:00:00+08:00"
MENU = dict(daily_target_kcal=None, baseline_tdee_kcal=None, total_intake_kcal=None,
            total_cost_rmb=None, total_purine_mg=None, budget_passed=None)
ACTIVITY = dict(estimated_exercise_kcal_per_day=None, total_tdee_kcal=None,
                sleep_hours_per_day=None, sleep_guard_passed=None)
SLOT = dict(day_of_week="Sun", start_time="23:00", end_time="07:00",
            end_day_of_week="Mon", label="睡眠", is_fixed=True)


def result(expert, artifact, version=1, previous=None):
    return s.ExpertResult(
        expert_id=expert, artifact_id=f"{expert}_v{version}", artifact_version=version,
        revised_from=previous, chat_message="测试发言", structured_artifact=artifact,
    )


def test_minimal_results_and_independent_defaults():
    profile = s.UserHealthProfile(raw_text="想做一周计划")
    assert profile.plan_start_date is None
    profile.goals.append("早睡")
    assert s.UserHealthProfile(raw_text="另一位用户").goals == []
    for expert, data, expected in [
        ("risk_auditor", {}, s.RiskArtifact),
        ("nutritionist", {"daily_plans": dict.fromkeys(WEEK, MENU)}, s.NutritionArtifact),
        ("fitness_schedule", {"daily_totals": dict.fromkeys(WEEK, ACTIVITY)}, s.FitnessArtifact),
    ]:
        item = result(expert, data)
        restored = s.ExpertResult.model_validate_json(item.model_dump_json())
        assert isinstance(restored.structured_artifact, expected)
        assert restored.revised_from is None and restored.token_usage.llm_calls == 0


def test_cross_expert_read_and_optional_extensions():
    # B 交七天餐单，只有周二有这个例外。C 按日期读，B 再读 C 的运动增量。
    plans = dict.fromkeys(WEEK, MENU)
    plans[WEEK[1]] = dict(MENU, meals=[dict(
        start_time="18:00", end_time="18:30", foods=["套餐"], meal_kcal=700,
        cost_rmb=15, display_hint={"color": "green"},
    )])
    totals = dict.fromkeys(WEEK, ACTIVITY)
    totals[WEEK[1]] = dict(ACTIVITY, estimated_exercise_kcal_per_day=200)
    items = [
        result("risk_auditor", {"risk_flags": ["ANKLE_SPRAIN"]}),
        result("nutritionist", {"daily_plans": plans, "source_note": "样例"}),
        result("fitness_schedule", {"daily_totals": totals, "weekly_schedule_slots": [SLOT]}),
    ]
    ctx = s.BlackboardContext(latest_artifacts={i.expert_id: i for i in items})
    latest = s.BlackboardContext.model_validate_json(ctx.model_dump_json()).latest_artifacts
    assert latest["risk_auditor"].structured_artifact.risk_flags == [s.HealthFlag.ANKLE_SPRAIN]
    nutrition = latest["nutritionist"].structured_artifact
    assert nutrition.source_note == "样例" and nutrition.daily_plans[WEEK[0]].meals == []
    dinner = nutrition.daily_plans["2026-12-15"].meals[0]
    assert dinner.start_time == "18:00" and dinner.display_hint["color"] == "green"
    action = latest["fitness_schedule"].structured_artifact
    assert action.weekly_schedule_slots[0].end_day_of_week == "Mon"
    assert action.daily_totals[WEEK[1]].estimated_exercise_kcal_per_day == 200


def test_revision_and_snapshot_round_trip():
    profile = s.UserHealthProfile(raw_text="每天45元", daily_budget_rmb=45, plan_start_date=WEEK[0])
    after = s.UserHealthProfile(**{**profile.model_dump(), "daily_budget_rmb": 35})
    v1 = result("nutritionist", {"daily_plans": dict.fromkeys(WEEK, MENU)})
    revised = {d: dict(MENU, total_cost_rmb=35) for d in WEEK}
    v2 = result("nutritionist", {"daily_plans": revised}, 2, v1.artifact_id)
    evidence = s.EvidenceItem(evidence_id="e", source_type="USER_INPUT", source_ref="change.1",
                              snippet="改为35元", created_by="user", verification_status="VERIFIED")
    old = s.JudgmentNode(node_id="old", owner="nutritionist", topic="预算", claim="上限45元",
                         status="STALE", artifact_version=1, superseded_by="new")
    new = s.JudgmentNode(node_id="new", owner="nutritionist", topic="预算", claim="上限35元",
                         status="ADOPTED", artifact_version=2, evidence_ids=["e"])
    change = s.ConditionChange(new_condition_text="改为35元", structured_patch={"daily_budget_rmb": 35},
                               before_profile=profile, after_profile=after, updated_ids=["old"],
                               target_experts=["nutritionist"], result_artifact_ids=[v2.artifact_id])
    conflict = s.ConflictSignal(conflict_id="c", code="SCHEDULE_COLLISION", severity="MEDIUM",
                                raised_by="fitness_schedule", description="晚餐与组会重叠",
                                suggested_resolution="改时间", status="UNRESOLVED",
                                target_expert="nutritionist", target_artifact_id=v2.artifact_id)
    plan = s.FinalHealthPlan(summary_markdown="还需确认晚餐时间", adopted_judgment_ids=["new"],
                             meal_plan=v2.structured_artifact, unresolved_conflicts=[conflict],
                             uncertainty_clinic_list=["另有待核实事项"])
    step = s.DispatchEvent(step_index=1, action="INCREMENTAL_REPLAN", timestamp=NOW,
                           reason="更新预算", updated_ids=["old"], result_artifact_id=v2.artifact_id)
    events = [s.SessionEvent(event_id=i, session_id="s", timestamp=NOW, type=kind, payload=data)
              for i, (kind, data) in enumerate([
                  ("dispatch_decision", step), ("plan_updated", plan),
                  ("session_completed", dict(status="completed", elapsed_ms=10, total_token_usage={})),
              ], 1)]
    trace = s.SessionSnapshot(session_id="s", status="completed", profile=after, elapsed_ms=10,
                              artifacts=[v1, v2], evidences=[evidence], judgments=[old, new],
                              condition_changes=[change], conflicts=[conflict], dispatch_logs=[step],
                              events=events, final_plan=plan)
    restored = s.SessionSnapshot.model_validate_json(trace.model_dump_json())
    assert restored == trace
    assert restored.artifacts[1].revised_from == restored.artifacts[0].artifact_id
    assert restored.events[0].payload.updated_ids == [old.node_id]
    assert restored.events[1].payload.adopted_judgment_ids == [old.superseded_by]
    assert restored.judgments[1].evidence_ids == [evidence.evidence_id]
    assert restored.final_plan.unresolved_conflicts[0].target_artifact_id == v2.artifact_id
    assert restored.final_plan.uncertainty_clinic_list == ["另有待核实事项"]
    assert restored.condition_changes[0].structured_patch.model_dump() == {"daily_budget_rmb": 35}


def test_patch_distinguishes_omitted_fields_from_cleared_fields():
    patch = {"daily_budget_rmb": None, "constraints": []}
    update = s.ConditionUpdate(new_condition_text="取消限制", structured_patch=patch)
    assert json.loads(update.model_dump_json())["structured_patch"] == patch
    assert s.ClarificationAnswer(skip=True).answers is None


@pytest.mark.parametrize("expert, data", [
    ("risk_auditor", {"daily_plans": dict.fromkeys(WEEK, MENU)}),
    ("nutritionist", s.RiskArtifact()),
    ("fitness_schedule", {"daily_totals": dict.fromkeys(WEEK[:-1], ACTIVITY)}),
    ("nutritionist", {"daily_plans": dict.fromkeys(WEEK[:-1] + ["2026-12-21"], MENU)}),
    ("nutritionist", {"daily_plans": dict.fromkeys(WEEK, dict(MENU, budget_passed="yes"))}),
])
def test_reject_bad_artifact(expert, data):
    with pytest.raises(ValidationError):
        result(expert, data)


@pytest.mark.parametrize("version, previous", [(0, None), (1, "old"), (2, None), (2, "risk_auditor_v2")])
def test_reject_bad_revisions(version, previous):
    with pytest.raises(ValidationError):
        result("risk_auditor", {}, version, previous)


@pytest.mark.parametrize("model, data", [
    (s.UserHealthProfile, dict(raw_text=" ")),
    (s.UserHealthProfile, dict(raw_text="计划", age="23")),
    (s.UserHealthProfile, dict(raw_text="计划", health_flags=["UNKNOWN"])),
    (s.UserHealthProfile, dict(raw_text="计划", plan_start_date="2026-02-30")),
    (s.ProfilePatch, dict(daily_budget_rmb=-1)),
    (s.ScheduleSlot, dict(SLOT, end_day_of_week=None)),
    (s.ScheduleSlot, dict(SLOT, end_day_of_week="Tue")),
    (s.ScheduleSlot, dict(SLOT, start_time="24:01")),
    (s.TokenUsage, dict(prompt_tokens=10, total_tokens=9)),
    (s.ConditionInvalidated, dict(new_condition_text="换时间", updated_ids=["j"], preserved_ids=["j"])),
    (s.ClarificationAnswer, dict(skip=True, answers={"问题": "回答"})),
    (s.SessionEvent, dict(event_id=1, session_id="s", timestamp=NOW,
                          type="plan_updated", payload={"message": "错误"})),
    (s.DispatchEvent, dict(step_index=1, action="VERIFY_CLAIM", reason="复核",
                           timestamp="2026-12-14T09:00:00")),
    (s.BlackboardContext, dict(latest_artifacts={"nutritionist": result("risk_auditor", {})})),
])
def test_invalid_inputs(model, data):
    with pytest.raises(ValidationError):
        model.model_validate(data)


# 以下为 A 接手后针对审计缺陷的补充测试，均为本地模型校验，不调用模型或服务。


def test_timestamps_reject_numeric_and_keep_iso_8601():
    event = dict(event_id=1, session_id="s", type="session_started",
                 payload={"mode": "dynamic", "use_memory": False})
    assert s.SessionEvent(timestamp=NOW, **event).timestamp.isoformat() == NOW
    assert s.SessionEvent(timestamp="2026-12-14T01:00:00Z", **event).timestamp.utcoffset() is not None
    for numeric in (1797000000, 1797000000.5):
        with pytest.raises(ValidationError):
            s.SessionEvent(timestamp=numeric, **event)
        with pytest.raises(ValidationError):
            s.EvalSummary(generated_at=numeric, llm_model="m")
    with pytest.raises(ValidationError):
        s.EvalSummary(generated_at="2026-12-14T09:00:00", llm_model="m")


@pytest.mark.parametrize("bad, fixed", [
    (dict(prompt_tokens=10, completion_tokens=5, total_tokens=99),
     dict(prompt_tokens=10, completion_tokens=5, total_tokens=15)),
    (dict(conflicts_detected=1, conflicts_resolved=3),
     dict(conflicts_detected=3, conflicts_resolved=3)),
])
def test_eval_metrics_keep_their_own_invariants(bad, fixed):
    base = dict(session_id="s", passed=None, prompt_tokens=None, completion_tokens=None,
                total_tokens=None, llm_calls=None, dispatch_steps=None, elapsed_ms=None,
                evidence_coverage_rate=None, conflicts_detected=None, conflicts_resolved=None,
                error_detected=None, error_handled=None, error_propagation_count=None)
    reasons = {k: "本用例不适用" for k, v in base.items() if v is None}
    with pytest.raises(ValidationError):
        s.EvalMetrics(**{**base, **bad}, na_reasons=reasons)
    accepted = s.EvalMetrics(**{**base, **fixed}, na_reasons=reasons)
    assert accepted.passed is None and accepted.na_reasons


def test_judgment_cannot_supersede_itself():
    node = dict(node_id="j1", owner="nutritionist", topic="预算", claim="上限45元", artifact_version=1)
    assert s.JudgmentNode(**node, superseded_by="j2").superseded_by == "j2"
    assert s.JudgmentNode(**node, status="STALE").superseded_by is None
    with pytest.raises(ValidationError):
        s.JudgmentNode(**node, superseded_by="j1")


def test_invoke_expert_requires_target_but_other_actions_do_not():
    with pytest.raises(ValidationError):
        s.DispatchEvent(step_index=1, action="INVOKE_EXPERT", reason="首轮", timestamp=NOW)
    called = s.DispatchEvent(step_index=1, action="INVOKE_EXPERT", reason="首轮",
                             timestamp=NOW, target_expert="nutritionist")
    assert called.target_expert == s.ExpertId.NUTRITIONIST
    for action in ("SYNTHESIZE_AND_STOP", "QUARANTINE_AND_REFOCUS", "INCREMENTAL_REPLAN"):
        assert s.DispatchEvent(step_index=2, action=action, reason="收口", timestamp=NOW).target_expert is None
    with pytest.raises(ValidationError):
        s.DispatchEvent(step_index=1, action="INVOKE_EXPERT", reason="首轮",
                        timestamp=NOW, target_expert="not_an_expert")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), object(), {1: "x"},
                                 [float("nan")], {"deep": {"deeper": float("inf")}}])
def test_extension_values_must_be_valid_json(bad):
    with pytest.raises(ValidationError):
        s.RiskArtifact(extra_score=bad)
    with pytest.raises(ValidationError):
        s.RiskArtifact.model_validate({"extra_score": bad})
    with pytest.raises(ValueError):
        setattr(s.RiskArtifact(), "extra_score", bad)


def test_valid_extensions_survive_round_trip():
    artifact = s.RiskArtifact(risk_flags=["ANKLE_SPRAIN"], source_note="样例",
                              detail={"rule": "u-7", "ratio": 0.5, "nested": [1, None, True, "文字"]})
    restored = s.RiskArtifact.model_validate_json(artifact.model_dump_json())
    assert restored.source_note == "样例"
    assert restored.detail == {"rule": "u-7", "ratio": 0.5, "nested": [1, None, True, "文字"]}
    result = s.ExpertResult(expert_id="nutritionist", artifact_id="n1", artifact_version=1,
                            chat_message="发言", structured_artifact={"daily_plans": dict.fromkeys(WEEK, MENU)},
                            confidence=0.75)
    assert s.ExpertResult.model_validate_json(result.model_dump_json()).confidence == 0.75


@pytest.mark.parametrize("bad", [0, 1797000000.5, "0", "1797000000", "2026-12-14", "2026-12-14T09:00:00"])
def test_all_public_timestamps_reject_ambiguous_inputs(bad):
    for model, field, data in [
        (s.SessionEvent, "timestamp", dict(event_id=1, session_id="s", type="error", payload={"message": "x"})),
        (s.EvalSummary, "generated_at", dict(llm_model="local")),
        (s.DispatchEvent, "timestamp", dict(step_index=1, action="SYNTHESIZE_AND_STOP", reason="test")),
        (s.ConflictSignal, "resolved_at", dict(
            conflict_id="c", code="SCHEDULE_COLLISION", severity="HIGH", raised_by="engine",
            description="test", suggested_resolution="check", status="RESOLVED", resolved_by="engine",
        )),
    ]:
        with pytest.raises(ValidationError):
            model.model_validate_json(json.dumps({**data, field: bad}))


def test_aware_datetime_is_accepted_and_revision_dispatch_needs_target():
    from datetime import datetime, timedelta, timezone

    aware = datetime(2026, 12, 14, 9, tzinfo=timezone(timedelta(hours=8)))
    item = s.DispatchEvent(step_index=1, action="REVISE_ARTIFACT", target_expert="nutritionist",
                           reason="target exists", timestamp=aware)
    assert item.timestamp == aware
    with pytest.raises(ValidationError):
        s.DispatchEvent(step_index=1, action="REVISE_ARTIFACT", reason="no target", timestamp=aware)
    with pytest.raises(ValidationError):
        s.EvalSummary(generated_at=aware.replace(tzinfo=None), llm_model="local")


def test_patch_list_null_survives_nested_json_roundtrip():
    update = s.ConditionUpdate(new_condition_text="清空", structured_patch={
        "goals": None, "health_flags": [], "daily_budget_rmb": 0,
    })
    encoded = update.model_dump_json()
    assert json.loads(encoded)["structured_patch"] == {"goals": None, "health_flags": [], "daily_budget_rmb": 0}
    decoded = s.ConditionUpdate.model_validate_json(encoded)
    assert decoded.structured_patch.model_fields_set == {"goals", "health_flags", "daily_budget_rmb"}
    assert decoded.structured_patch.goals is None and decoded.structured_patch.constraints == []


def test_extensions_detect_mutation_cycles_and_lossy_tuple():
    from pydantic_core import PydanticSerializationError

    value = s.RiskArtifact(supplement={"details": [True, None]})
    value.supplement["details"].append(float("nan"))
    with pytest.raises(PydanticSerializationError):
        value.model_dump_json()
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValidationError):
        s.RiskArtifact(supplement=cycle)
    with pytest.raises(ValidationError):
        s.RiskArtifact(supplement={"details": ("tuple",)})
