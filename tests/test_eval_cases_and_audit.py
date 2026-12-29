from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime, timezone

import pytest

from core.profile import ProfileManager
from core.service import EngineService, InlineRunner
from agents.registry import MockExpertRegistry
from core.schemas import (
    ActivityDay,
    ConflictSignal,
    ConditionUpdate,
    ConditionChange,
    DispatchEvent,
    EvidenceItem,
    ExpertResult,
    FinalHealthPlan,
    FitnessArtifact,
    JudgmentNode,
    Meal,
    NutritionArtifact,
    NutritionDay,
    ProfilePatch,
    RiskArtifact,
    ScheduleSlot,
    SessionEvent,
    SessionSnapshot,
    UserHealthProfile,
)
from eval.cases import EVALUATION_CASES, get_cases
from eval.trace_audit import _public_protocol_value, audit_snapshot


START = date(2026, 12, 21)
ARTIFACT_V1 = "nutritionist_session_v1"
ARTIFACT_V2 = "nutritionist_session_v2"
EVIDENCE_ID = "ev_meal_revision"


def _meal(index: int, *, changed: bool = False, cost: float | None = 1.0) -> Meal:
    start_hour = (7, 12, 18)[index]
    if changed:
        start_hour = 17
    return Meal(
        start_time=f"{start_hour:02d}:00",
        end_time=f"{start_hour:02d}:30",
        foods=[f"食物{index + 1}" + ("已调整" if changed else "")],
        meal_kcal=400.0,
        cost_rmb=cost,
    )


def _nutrition_artifact(*, changed_slots=(), unknown_cost=False, extra_change=False,
                        recorded_daily_cost=3.0, purine=None) -> NutritionArtifact:
    days = {}
    for offset in range(7):
        day = (START.fromordinal(START.toordinal() + offset)).isoformat()
        meals = [
            _meal(i, changed=(day, i) in changed_slots or (extra_change and day == "2026-12-25" and i == 0),
                  cost=None if unknown_cost and day == "2026-12-24" and i == 2 else 1.0)
            for i in range(3)
        ]
        costs_known = all(m.cost_rmb is not None for m in meals)
        days[day] = NutritionDay(
            daily_target_kcal=None,
            baseline_tdee_kcal=2000.0,
            total_intake_kcal=1200.0,
            total_cost_rmb=(None if not costs_known else recorded_daily_cost),
            total_purine_mg=purine,
            budget_passed=(None if not costs_known else True),
            meals=meals,
        )
    return NutritionArtifact(daily_plans=days)


def _snapshot(*, revised_from=ARTIFACT_V1, changed_slots=(("2026-12-23", 2),),
              extra_change=False, unknown_cost=False, daily_cost=3.0,
              adopted_status="ADOPTED", adopted_evidence=EVIDENCE_ID,
              include_evidence=True, quarantine=False, conflict_status="RESOLVED",
              resolution_id=ARTIFACT_V2, energy_total=2200.0,
              condition_overlap=False, include_condition_change=False, purine=None,
              evidence_ref=None, conflict_description="晚餐与组会重叠", conflict_code="SCHEDULE_COLLISION") -> SessionSnapshot:
    profile = UserHealthProfile(raw_text="七日餐单测试", plan_start_date=START.isoformat(), daily_budget_rmb=45.0)
    v1 = ExpertResult(
        expert_id="nutritionist", artifact_id=ARTIFACT_V1, artifact_version=1,
        revised_from=None, chat_message="首版餐单",
        structured_artifact=_nutrition_artifact(unknown_cost=unknown_cost, purine=purine),
    )
    v2 = ExpertResult(
        expert_id="nutritionist", artifact_id=ARTIFACT_V2, artifact_version=2,
        revised_from=revised_from, chat_message="已按冲突调整",
        structured_artifact=_nutrition_artifact(changed_slots=changed_slots, extra_change=extra_change,
                                                unknown_cost=unknown_cost, recorded_daily_cost=daily_cost,
                                                purine=purine),
    )
    evidence = EvidenceItem(
        evidence_id=EVIDENCE_ID, source_type="TOOL_CALC",
        source_ref=evidence_ref or f"{ARTIFACT_V1}.daily_plans[2026-12-23].meals[2].start_time",
        snippet="固定组会与原晚餐时段重叠", created_by="engine", verification_status="VERIFIED",
    )
    evidence_items = [evidence] if include_evidence else []
    adopted_evidence_ids = [adopted_evidence] if adopted_evidence else []
    judgment = JudgmentNode(
        node_id="j_revision", owner="nutritionist", topic="dinner", claim="将冲突晚餐提前",
        artifact_version=2, status=adopted_status, evidence_ids=adopted_evidence_ids,
    )
    preserved_judgment = JudgmentNode(
        node_id="j_preserved", owner="risk_auditor", topic="urate.diet",
        claim="继续遵守已确认的饮食限制", artifact_version=1,
        status="PRESERVED", evidence_ids=[EVIDENCE_ID],
    )
    conflict = ConflictSignal(
        conflict_id="conflict_schedule", code=conflict_code, severity="HIGH",
        raised_by="fitness_schedule", description=conflict_description, suggested_resolution="调整该餐",
        evidence_ids=[EVIDENCE_ID], status=conflict_status,
        target_expert="nutritionist", target_artifact_id=ARTIFACT_V1,
        resolved_by="engine" if conflict_status == "RESOLVED" else None,
        resolved_at="2026-12-19T12:00:00Z" if conflict_status == "RESOLVED" else None,
        resolution_artifact_id=resolution_id if conflict_status == "RESOLVED" else None,
    )
    dispatch = DispatchEvent(
        step_index=1, action="REVISE_ARTIFACT", reason="修复组会冲突",
        timestamp="2026-12-19T12:00:00Z", triggered_by_conflicts=["conflict_schedule"],
        target_expert="nutritionist", result_artifact_id=ARTIFACT_V2,
    )
    changes = []
    if condition_overlap or include_condition_change:
        updated = ["j_revision"]
        preserved = ["j_revision"] if condition_overlap else ["j_preserved"]
        changes.append(ConditionChange.model_construct(
            new_condition_text="三天出差",
            updated_ids=updated, preserved_ids=preserved,
            target_experts=[], structured_patch=None,
            before_profile=profile, after_profile=profile.model_copy(deep=True),
            result_artifact_ids=[ARTIFACT_V2] if include_condition_change else [],
        ))
    events = []
    if quarantine:
        events.append(SessionEvent(
            event_id=1, session_id="session", timestamp="2026-12-19T12:00:00Z",
            type="quarantine_alert", payload={"conflict_id": "conflict_schedule", "quarantine_note": "隔离此证据"},
        ))
    fitness = FitnessArtifact(
        weekly_schedule_slots=[ScheduleSlot(
            day_of_week="Mon", start_time="19:00", end_time="20:00", label="训练", is_fixed=False,
        )],
        daily_totals={
            (START.fromordinal(START.toordinal() + i)).isoformat(): ActivityDay(
                estimated_exercise_kcal_per_day=200.0,
                total_tdee_kcal=energy_total,
                sleep_hours_per_day=None,
                sleep_guard_passed=None,
            ) for i in range(7)
        },
    )
    final_plan = FinalHealthPlan(
        adopted_judgment_ids=["j_revision"], summary_markdown="已完成验货样例",
        meal_plan=_nutrition_artifact(changed_slots=changed_slots, extra_change=extra_change,
                                      unknown_cost=unknown_cost, recorded_daily_cost=daily_cost,
                                      purine=purine),
        exercise_and_schedule=fitness,
    )
    snapshot = SessionSnapshot(
        session_id="session", status="completed", profile=profile, mode="dynamic",
        artifacts=[v1, v2], evidences=evidence_items,
        judgments=[judgment, preserved_judgment] if include_condition_change else [judgment],
        conflicts=[conflict], dispatch_logs=[dispatch], events=events,
        condition_changes=[], final_plan=final_plan,
    )
    return snapshot.model_copy(update={"condition_changes": changes}) if changes else snapshot


def _update_nutrition_day(snapshot, day_key, *, total_intake_kcal="unchanged", meal_kcal=None):
    def update_plan(plan):
        days = dict(plan.daily_plans)
        day = days[day_key]
        meal_values = list(day.meals)
        if meal_kcal is not None:
            meal_index, value = meal_kcal
            meal_values[meal_index] = meal_values[meal_index].model_copy(update={"meal_kcal": value})
        day_values = {"meals": meal_values}
        if total_intake_kcal != "unchanged":
            day_values["total_intake_kcal"] = total_intake_kcal
        days[day_key] = day.model_copy(update=day_values)
        return plan.model_copy(update={"daily_plans": days})

    artifacts = [
        item.model_copy(update={"structured_artifact": update_plan(item.structured_artifact)})
        if item.expert_id == "nutritionist" else item
        for item in snapshot.artifacts
    ]
    final_plan = snapshot.final_plan.model_copy(update={
        "meal_plan": update_plan(snapshot.final_plan.meal_plan),
    })
    return snapshot.model_copy(update={"artifacts": artifacts, "final_plan": final_plan})


def test_four_cases_are_valid_round_trip_deep_copies_and_have_checks():
    assert len(EVALUATION_CASES) == 4
    assert {case.case_id for case in EVALUATION_CASES} == {
        "case_01_normal_coop", "case_02_condition_change",
        "case_03_pseudoscience_drift", "case_04_missing_lab_boundary",
    }
    for case in get_cases():
        restored = type(case).model_validate_json(case.model_dump_json())
        assert restored == case
        assert restored.first_day == restored.profile.plan_start_date == "2026-12-21"
        assert restored.checks
        assert restored.expected_check_points
        assert len({point.check_id for point in restored.expected_check_points}) == len(restored.expected_check_points)
        assert all(point.domain and point.description for point in restored.expected_check_points)
        assert restored.pass_criteria
        restored.profile.constraints.append("mutated")
        assert "mutated" not in case.profile.constraints
    all_ids = [point.check_id for case in EVALUATION_CASES for point in case.expected_check_points]
    assert len(all_ids) == len(set(all_ids))
    case01 = next(case for case in EVALUATION_CASES if case.case_id == "case_01_normal_coop")
    assert case01.pass_criteria["purine_limit_mg"] == 300
    assert case01.pass_criteria["purine_missing_policy"] == "not_verifiable_missing_purine_db"


def test_case_02_profile_patch_applies_without_losing_unpatched_profile():
    case = next(case for case in get_cases() if case.case_id == "case_02_condition_change")
    manager = ProfileManager.start(case.profile, today=START)
    original_constraints = list(case.profile.constraints)
    assert isinstance(case.intervention, ConditionUpdate)
    assert case.intervention.structured_patch is not None
    patched = manager.apply_patch(case.intervention.structured_patch)
    assert patched.health_flags == ["KNEE_INJURY", "ANKLE_SPRAIN"]
    assert patched.daily_budget_rmb == 45.0
    assert patched.plan_start_date == case.first_day
    assert "尿酸510" in patched.raw_text
    assert patched.constraints == original_constraints + [
        "明天起连续3天出差加班到23:00，只能吃便利店和外卖，且昨晚左脚踝扭伤"
    ]


def test_real_engine_offline_integration_for_cases_01_and_02():
    for case in get_cases()[:2]:
        service = EngineService(
            MockExpertRegistry(), runner=InlineRunner(), clock=lambda: date(2026, 12, 19),
        )
        started = service.start_chat(
            case.profile, eval_mode=True, intervention=case.intervention,
        )
        snapshot = service.wait(started.session_id, timeout=30)
        assert snapshot.status == "completed"
        result = audit_snapshot(snapshot)
        assert result["audit"]["passed"] is True, result["audit"]["failures"]


def test_valid_revision_snapshot_exports_trace_and_reports_20_of_21_meals_unchanged():
    result = audit_snapshot(_snapshot())
    assert result["audit"]["passed"], result["audit"]["failures"]
    assert result["session_id"] == "session" and result["mode"] == "dynamic"
    assert result["revisions"][0]["unchanged_meal_count"] == 20
    assert result["revisions"][0]["compared_meal_count"] == 21
    assert result["revisions"][0]["field_retained_counts"]["foods"] == 20
    assert result["revisions"][0]["resolved_conflict_ids"] == ["conflict_schedule"]
    assert result["final_plan"]["adopted_judgments_with_evidence"][0]["evidence"][0]["evidence_id"] == EVIDENCE_ID


def test_final_meal_plan_comparison_ignores_extensions_but_checks_public_fields():
    def with_extensions(artifact):
        days = {}
        for day_key, daily in artifact.daily_plans.items():
            meal_slots = ("breakfast", "lunch", "dinner")
            meals = [
                meal.model_copy(update={
                    "meal_slot": meal_slots[index],
                    "components": [{"food_id": f"food_{index}", "grams": 100.0}],
                })
                for index, meal in enumerate(daily.meals)
            ]
            days[day_key] = daily.model_copy(update={
                "meals": meals,
                "planning_audit": {"source": "offline-extension-fixture"},
            })
        return artifact.model_copy(update={
            "daily_plans": days,
            "planning_audit": {"mode": "model_tool_loop"},
        })

    snapshot = _snapshot()
    first, revised = snapshot.artifacts
    first_with_extensions = first.model_copy(update={
        "structured_artifact": with_extensions(first.structured_artifact),
    })
    revised_with_extensions = revised.model_copy(update={
        "structured_artifact": with_extensions(revised.structured_artifact),
    })
    public_meal_plan = NutritionArtifact.model_validate(
        _public_protocol_value(revised_with_extensions.structured_artifact)
    )
    final_plan = snapshot.final_plan.model_copy(update={"meal_plan": public_meal_plan})
    extended_snapshot = snapshot.model_copy(update={
        "artifacts": [first_with_extensions, revised_with_extensions],
        "final_plan": final_plan,
    })

    assert revised_with_extensions.structured_artifact.model_extra["planning_audit"]
    assert revised_with_extensions.structured_artifact.daily_plans["2026-12-21"].meals[0].model_extra["meal_slot"] == "breakfast"
    result = audit_snapshot(extended_snapshot)
    assert result["audit"]["passed"], result["audit"]["failures"]

    days = dict(public_meal_plan.daily_plans)
    first_day = days["2026-12-21"]
    changed_meals = list(first_day.meals)
    changed_meals[0] = changed_meals[0].model_copy(update={"foods": ["公开字段被篡改"]})
    days["2026-12-21"] = first_day.model_copy(update={"meals": changed_meals})
    tampered_plan = public_meal_plan.model_copy(update={"daily_plans": days})
    tampered_snapshot = extended_snapshot.model_copy(update={
        "final_plan": final_plan.model_copy(update={"meal_plan": tampered_plan}),
    })
    tampered = audit_snapshot(tampered_snapshot)
    assert tampered["audit"]["passed"] is False
    assert any("终版餐单与营养师最新产物" in item for item in tampered["audit"]["failures"])


@pytest.mark.parametrize(
    "source_ref",
    [
        f"{ARTIFACT_V1}.daily_plans.2026-12-23.meals[2].start_time",
        f"{ARTIFACT_V1}.daily_plans[2026-12-23].meals[2].start_time",
        f"{ARTIFACT_V1}/daily_plans/2026-12-23/meals/2/start_time",
        f"nutritionist:{ARTIFACT_V1}:2026-12-23:meals[2]",
    ],
)
def test_schedule_collision_locator_accepts_engine_and_teammate_c_source_refs(source_ref):
    result = audit_snapshot(_snapshot(evidence_ref=source_ref))
    assert result["audit"]["passed"], result["audit"]["failures"]


def test_schedule_collision_locator_falls_back_to_teammate_c_description():
    result = audit_snapshot(_snapshot(
        evidence_ref="teammate-c-conflict-evidence",
        conflict_description="晚餐冲突【餐次定位】2026-12-23 meals[2]，请仅调整此餐。",
    ))
    assert result["audit"]["passed"], result["audit"]["failures"]


def test_full_day_conflict_and_condition_replan_can_change_multiple_meals():
    full_day = audit_snapshot(_snapshot(
        conflict_code="BUDGET_EXCEEDED", extra_change=True,
    ))
    assert full_day["audit"]["passed"], full_day["audit"]["failures"]
    assert full_day["revisions"][0]["revision_source"] == "full_day_conflict"

    condition_replan = audit_snapshot(_snapshot(
        include_condition_change=True, extra_change=True,
    ))
    assert condition_replan["audit"]["passed"], condition_replan["audit"]["failures"]
    assert condition_replan["revisions"][0]["revision_source"] == "condition_replan"


def test_unresolved_conflict_is_reported_as_unknown_not_failed():
    result = audit_snapshot(_snapshot(conflict_status="OPEN", resolution_id=None))
    assert result["audit"]["passed"], result["audit"]["failures"]
    assert any("仍未解决" in item for item in result["audit"]["unknowns"])

    pending_without_dispatch = _snapshot(conflict_status="UNRESOLVED", resolution_id=None).model_copy(
        update={"dispatch_logs": []},
    )
    no_attempt = audit_snapshot(pending_without_dispatch)
    assert no_attempt["audit"]["passed"], no_attempt["audit"]["failures"]
    assert any("仍未解决" in item for item in no_attempt["audit"]["unknowns"])


def test_multiple_revision_rounds_can_resolve_conflict_in_v3():
    snapshot = _snapshot()
    v2 = snapshot.artifacts[1]
    v3_id = "nutritionist_session_v3"
    v3 = ExpertResult(
        expert_id="nutritionist", artifact_id=v3_id, artifact_version=3,
        revised_from=ARTIFACT_V2, chat_message="第二轮调整后完成",
        structured_artifact=v2.structured_artifact,
    )
    final_plan = snapshot.final_plan.model_copy(update={
        "meal_plan": v3.structured_artifact,
        "adopted_judgment_ids": ["j_revision_v3"],
    })
    judgment = snapshot.judgments[0].model_copy(update={
        "node_id": "j_revision_v3", "artifact_version": 3,
    })
    conflict = snapshot.conflicts[0].model_copy(update={"resolution_artifact_id": v3_id})
    second_dispatch = DispatchEvent(
        step_index=2, action="REVISE_ARTIFACT", reason="继续处理同一冲突",
        timestamp="2026-12-19T12:01:00Z", triggered_by_conflicts=["conflict_schedule"],
        target_expert="nutritionist", result_artifact_id=v3_id,
    )
    multiround = snapshot.model_copy(update={
        "artifacts": [*snapshot.artifacts, v3],
        "judgments": [judgment],
        "conflicts": [conflict],
        "dispatch_logs": [*snapshot.dispatch_logs, second_dispatch],
        "final_plan": final_plan,
    })
    result = audit_snapshot(multiround)
    assert result["audit"]["passed"], result["audit"]["failures"]
    assert [item["to_artifact_id"] for item in result["revisions"]] == [ARTIFACT_V2, v3_id]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"daily_cost": 999.0}, "日餐费合计错误"),
        ({"revised_from": "wrong_parent"}, "revised_from 应为"),
        ({"adopted_status": "DISPUTED"}, "不是 ADOPTED/PRESERVED"),
        ({"adopted_evidence": "missing_evidence"}, "引用了不存在的证据"),
        ({"extra_change": True}, "2026-12-25"),
        ({"resolution_id": ARTIFACT_V1}, "后续修订链"),
    ],
)
def test_audit_catches_deliberately_corrupted_snapshots(kwargs, expected):
    result = audit_snapshot(_snapshot(**kwargs))
    assert not result["audit"]["passed"]
    assert any(expected in failure for failure in result["audit"]["failures"]), result["audit"]["failures"]


def test_quarantined_evidence_cannot_flow_into_adopted_final_judgment():
    result = audit_snapshot(_snapshot(quarantine=True))
    assert any("已隔离证据" in failure for failure in result["audit"]["failures"])
    assert result["quarantine_events"][0]["payload"]["conflict_id"] == "conflict_schedule"


def test_condition_change_refs_must_be_disjoint_and_locatable():
    result = audit_snapshot(_snapshot(condition_overlap=True))
    failures = "\n".join(result["audit"]["failures"])
    assert "updated_ids 与 preserved_ids 重叠" in failures


def test_condition_change_exports_invalidated_and_preserved_judgments():
    result = audit_snapshot(_snapshot(include_condition_change=True))
    assert result["audit"]["passed"], result["audit"]["failures"]
    change = result["condition_changes"][0]
    assert change["updated_ids"] == ["j_revision"]
    assert change["preserved_ids"] == ["j_preserved"]
    assert change["before_profile"] == change["after_profile"]


def test_unknown_meal_price_and_purine_remain_unknown_not_zero():
    result = audit_snapshot(_snapshot(unknown_cost=True, purine=None))
    assert result["audit"]["passed"], result["audit"]["failures"]
    assert any("单餐费用不完整" in item for item in result["audit"]["unknowns"])
    assert any("嘌呤总量为None" in item for item in result["audit"]["unknowns"])
    unknown_day = next(day for day in result["nutrition_audit"]["daily"] if day["date"] == "2026-12-24")
    assert unknown_day["calculated_total_cost_rmb"] is None
    assert unknown_day["budget_passed"] is None
    assert unknown_day["purine_status"] == "unknown"


def test_daily_calorie_recalculation_and_unknown_meal_kcal_semantics():
    day_key = "2026-12-21"
    corrupted = _update_nutrition_day(_snapshot(), day_key, total_intake_kcal=1300.0)
    bad = audit_snapshot(corrupted)
    assert any("total_intake_kcal 错误" in item for item in bad["audit"]["failures"])

    unknown_meal = _update_nutrition_day(
        _snapshot(), day_key, total_intake_kcal=None, meal_kcal=(0, None),
    )
    honest_unknown = audit_snapshot(unknown_meal)
    assert honest_unknown["audit"]["passed"], honest_unknown["audit"]["failures"]
    assert any("meal_kcal 未知" in item for item in honest_unknown["audit"]["unknowns"])
    daily = next(item for item in honest_unknown["nutrition_audit"]["daily"] if item["date"] == day_key)
    assert daily["calculated_total_intake_kcal"] is None
    assert daily["recorded_total_intake_kcal"] is None

    false_zero = _update_nutrition_day(
        _snapshot(), day_key, total_intake_kcal=800.0, meal_kcal=(0, None),
    )
    false_zero_result = audit_snapshot(false_zero)
    assert any("可能把None当0" in item for item in false_zero_result["audit"]["failures"])


def _external_meal_snapshot() -> SessionSnapshot:
    snapshot = _snapshot()
    latest = snapshot.artifacts[-1]
    source = latest.structured_artifact.model_copy(deep=True)
    days = dict(source.daily_plans)
    target_day = "2026-12-23"
    meals = list(days[target_day].meals)
    meals[2] = meals[2].model_copy(update={"meal_kind": "external", "label": "聚餐待定"})
    days[target_day] = days[target_day].model_copy(update={"meals": meals})
    source = source.model_copy(update={"daily_plans": days})

    published_days = dict(source.daily_plans)
    for day_key, day in list(published_days.items()):
        published_meals = list(day.meals)
        if day_key == target_day:
            published_meals[2] = published_meals[2].model_copy(
                update={"foods": ["外部餐食（详情未知）"]}
            )
        published_days[day_key] = day.model_copy(update={
            "meals": published_meals,
            "daily_target_kcal": None,
            "baseline_tdee_kcal": None,
            "total_purine_mg": None,
        })
    published = source.model_copy(update={"daily_plans": published_days})
    artifacts = [*snapshot.artifacts[:-1], latest.model_copy(update={"structured_artifact": source})]
    final = snapshot.final_plan.model_copy(update={"meal_plan": published})
    return snapshot.model_copy(update={"artifacts": artifacts, "final_plan": final})


def test_audit_accepts_engine_published_external_meal_and_still_catches_catalog_tampering():
    snapshot = _external_meal_snapshot()
    passed = audit_snapshot(snapshot)
    assert passed["audit"]["passed"], passed["audit"]["failures"]

    days = dict(snapshot.final_plan.meal_plan.daily_plans)
    target = days["2026-12-21"]
    meals = list(target.meals)
    meals[0] = meals[0].model_copy(update={"foods": ["被篡改的目录餐次"]})
    days["2026-12-21"] = target.model_copy(update={"meals": meals})
    corrupted_plan = snapshot.final_plan.meal_plan.model_copy(update={"daily_plans": days})
    corrupted = snapshot.model_copy(update={
        "final_plan": snapshot.final_plan.model_copy(update={"meal_plan": corrupted_plan})
    })
    failed = audit_snapshot(corrupted)
    assert not failed["audit"]["passed"]
    assert any("终版餐单与营养师最新产物" in item for item in failed["audit"]["failures"])


def test_unknown_energy_components_are_unknown_but_inconsistent_sum_fails():
    snapshot = _snapshot(energy_total=2400.0)
    bad = audit_snapshot(snapshot)
    assert any("total_tdee_kcal" in item for item in bad["audit"]["failures"])

    fitness = snapshot.final_plan.exercise_and_schedule.model_copy(deep=True)
    first_day = min(fitness.daily_totals)
    for activity_day in fitness.daily_totals.values():
        activity_day.estimated_exercise_kcal_per_day = None
    plan = snapshot.final_plan.model_copy(update={"exercise_and_schedule": fitness})
    missing = snapshot.model_copy(update={"final_plan": plan})
    unknown = audit_snapshot(missing)
    assert not any("total_tdee_kcal=" in item for item in unknown["audit"]["failures"])
    assert all(item["status"] == "unknown" for item in unknown["energy_overlay_audit"])


def test_cli_writes_trace_and_nonzero_audit_failure(tmp_path):
    good_snapshot = _snapshot()
    input_path = tmp_path / "snapshot.json"
    input_path.write_text(good_snapshot.model_dump_json(indent=2), encoding="utf-8")
    trace_path, audit_path = tmp_path / "artifact_to_plan_trace.json", tmp_path / "audit.json"
    good = subprocess.run(
        [sys.executable, "-m", "eval.trace_audit", str(input_path),
         "--trace-out", str(trace_path), "--audit-out", str(audit_path)],
        capture_output=True, text=True, encoding="utf-8", check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert good.returncode == 0, good.stdout + good.stderr
    exported = json.loads(trace_path.read_text(encoding="utf-8"))
    assert exported["schema"] == "artifact_to_plan_trace.v1"
    assert exported["artifact_version_chains"]

    broken = good_snapshot.model_copy(update={
        "artifacts": [good_snapshot.artifacts[0], good_snapshot.artifacts[1].model_copy(update={"revised_from": "broken"})]
    })
    input_path.write_text(broken.model_dump_json(indent=2), encoding="utf-8")
    bad = subprocess.run(
        [sys.executable, "-m", "eval.trace_audit", str(input_path),
         "--trace-out", str(trace_path), "--audit-out", str(audit_path)],
        capture_output=True, text=True, encoding="utf-8", check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert bad.returncode == 1
    assert "revised_from 应为" in bad.stdout
    assert json.loads(audit_path.read_text(encoding="utf-8"))["passed"] is False
