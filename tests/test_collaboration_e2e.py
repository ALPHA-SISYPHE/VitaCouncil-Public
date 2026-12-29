"""Offline blackboard integration with actual B experts and request-aware clients.

The C-shaped fixture proves protocol consumption only, not C's implementation or
real-model professional judgment. Assertions inspect the actual model requests.
"""

from __future__ import annotations

import json
import re
import socket
from datetime import date, timedelta

import pytest

from agents.base import BaseExpert
from agents.nutritionist import Nutritionist
from agents.registry import ExpertRegistry
from agents.risk_auditor import RiskAuditor
from core.artifacts import build_expert_result, current_artifact_id
from core.model_client import ChatCompletion, ModelCallManager
from core.schemas import (ActivityDay, ConflictSignal, EvidenceItem, ExpertId,
                          ExpertResult, FitnessArtifact, LatestArtifact, Meal,
                          NutritionArtifact, NutritionDay, UserHealthProfile)
from core.service import EngineService, InlineRunner


START = date(2026, 12, 21)
AUTHORIZATION = "请核算从2026-12-21开始的一周三餐"
RISK_QUOTE = "血尿酸470 μmol/L"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("Offline collaboration tests must never connect to a network")
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)


def _payload(messages, prefix):
    content = next(item["content"] for item in messages if item["content"].startswith(prefix))
    return json.loads(content.split("\n", 1)[1])


def _tool_results(messages):
    results = []
    for item in messages:
        if item["content"].startswith("工具执行结果"):
            results.extend(json.loads(item["content"].split("\n", 1)[1]))
    return results


def _week_meals(external=False):
    meals = [{"date": (START + timedelta(days=i)).isoformat(), "meal_slot": slot,
              "scene": "home", "components": [{"food_id": "rice", "grams": 60},
                  {"food_id": "tofu", "grams": 100}, {"food_id": "broccoli", "grams": 150}]}
             for i in range(7) for slot in ("breakfast", "lunch", "dinner")]
    if external:
        meals[8] = {"date": "2026-12-23", "meal_slot": "dinner", "scene": "banquet",
                    "meal_kind": "external", "label": "聚餐待定"}
    return meals


class RequestAwareClient:
    """Choose operations from received tools/context/results, never a fixed queue."""

    model = "offline-request-aware-collaboration-fixture"

    def __init__(self, *, external=False, reject_revision=False, repair_restriction=False):
        self.external = external
        self.reject_revision = reject_revision
        self.repair_restriction = repair_restriction
        self.requests = []
        self.errors = []

    def complete(self, messages, *, timeout):
        self.requests.append(json.loads(json.dumps(messages)))
        try:
            tools = _payload(messages, "你可以直接自然回答")
            names = {item["name"] for item in tools}
            profile = _payload(messages, "调用方提供")
            results = _tool_results(messages)
            if "validate_health_observations" in names:
                if not results:
                    assert RISK_QUOTE in profile["raw_text"]
                    observation = {"domain": "uric_acid", "quote": RISK_QUOTE, "subject": "self",
                        "polarity": "present", "timing": "current", "value": 470,
                        "unit": "μmol/L", "measurement": "fasting"}
                    if profile["labs"]:
                        observation.pop("quote")
                        observation.update(source_path="labs.0.value", source_value=470)
                    observations = [observation]
                    if "ANKLE_SPRAIN" in profile["health_flags"]:
                        observations.append(dict(domain="ankle", source_path="health_flags.ANKLE_SPRAIN",
                            source_value=True, subject="self", polarity="present", timing="current"))
                    output = {"tool": "validate_health_observations", "arguments": {"observations": [{
                        **observation}, *observations[1:]]}}
                else:
                    assert all(item["result"].get("status") != "tool_error" for item in results)
                    output = "尿酸结果已按提供的数值核对；饮食限制与需要复查的事项会分别交接。"
            elif "calculate_meal_or_plan" not in names:
                assert names <= {"lookup_food_facts", "validate_nutrition_constraints", "apply_scoped_meal_revision"}
                collaboration = _payload(messages, "协作上下文")
                conflicts = collaboration["active_conflicts"]
                if not conflicts and "nutritionist" not in collaboration["latest_artifacts"]:
                    return ChatCompletion("本次没有可用前版，不能声称保留或局部修订旧餐单。", 13, 7)
                assert conflicts and "apply_scoped_meal_revision" in names
                current = collaboration["latest_artifacts"]["nutritionist"]
                assert all(item["target_artifact_id"] == current["artifact_id"] for item in conflicts)
                if not results:
                    conflict = conflicts[0]
                    match = re.match(r"【餐次定位】 (\d{4}-\d{2}-\d{2}) meals\[(\d+)\]", conflict["description"])
                    assert match, conflict
                    day, index = match[1], int(match[2])
                    meal = current["structured_artifact"]["daily_plans"][day]["meals"][index]
                    reject_this = self.reject_revision is True or (
                        isinstance(self.reject_revision, set) and day in self.reject_revision)
                    output = {"tool": "apply_scoped_meal_revision", "arguments": {
                        "conflict_ids": [conflict["conflict_id"]], "date": day, "meal_index": index,
                        "expected_start_time": meal["start_time"], "expected_end_time": meal["end_time"],
                        "new_start_time": "18:45" if reject_this else "18:00",
                        "new_end_time": "19:15" if reject_this else "18:30",
                        "reason": "依据当前定位调整本餐，保留其余餐次"}}
                else:
                    # Deliberately lie after a failed write; the host must use
                    # committed deltas, not this string, as its delivery record.
                    output = ("我已成功改好所有餐次，费用和冲突全部达标。"
                              if results[-1]["result"].get("status") == "tool_error" else "已调整指定餐次。")
            else:
                assert "calculate_meal_or_plan" in names
                collaboration = _payload(messages, "协作上下文")
                risk = collaboration["latest_artifacts"]["risk_auditor"]
                assert risk["artifact_id"].startswith("risk_auditor_")
                assert risk["structured_artifact"]["contraindicated_foods"]
                restrictions = risk["structured_artifact"].get("assessment_metadata", {}).get("restrictions", [])
                assert any(item["strength"] == "limit" and "alcohol" in item["tags"] for item in restrictions)
                assert any("断食" in item["claim"] for item in restrictions)
                assert "tool_trace" not in str(collaboration)
                assert "confirmed_findings" not in risk["structured_artifact"].get("assessment_metadata", {})
                if not results or (self.repair_restriction and results[-1]["result"].get("status") == "tool_error"):
                    assert AUTHORIZATION in profile["raw_text"]
                    meals = _week_meals(self.external)
                    if results:
                        assert "food constraints" in results[-1]["result"]["error"]
                        for meal in meals:
                            for part in meal.get("components", []):
                                if part["food_id"] == "tofu":
                                    part["food_id"] = "egg"
                    output = {"tool": "calculate_meal_or_plan", "arguments": {
                        "scope": "full_week", "meals": meals,
                        "authorization_quote": AUTHORIZATION}}
                else:
                    assert results[-1]["result"].get("status") != "tool_error", results
                    costs = results[-1]["result"]["daily_costs"]
                    if self.external:
                        unknown = next(item for item in costs if item["date"] == "2026-12-23")
                        output = (f"已安排七天餐位。周三聚餐费用和成分待定；已知小计"
                                  f"{unknown['known_cost_subtotal_rmb']}元，剩余预算"
                                  f"{unknown['remaining_budget_rmb']}元，不能确认全天达标。")
                    else:
                        output = "已核算七天三餐。金额为目录场景估价；未提供预算时不作预算达标判断。"
            return ChatCompletion(json.dumps(output, ensure_ascii=False) if isinstance(output, dict) else output, 13, 7)
        except Exception as exc:
            self.errors.append(exc)
            raise


class ProtocolActionFixture(BaseExpert):
    """Read real B output using only v0.2 public fields; no action expertise claim."""

    expert_id = ExpertId.FITNESS_SCHEDULE

    def __init__(self, collision_days=()):
        self.received = []
        self.collision_days = collision_days

    def run(self, profile, blackboard_context):
        current = blackboard_context.latest_artifacts[ExpertId.NUTRITIONIST]
        self.received.append(current.model_copy(deep=True))
        assert len(current.structured_artifact.daily_plans) == 7
        assert all(len(day.meals) == 3 for day in current.structured_artifact.daily_plans.values())
        for day in current.structured_artifact.daily_plans.values():
            for meal in day.meals:
                assert meal.start_time < meal.end_time and meal.foods
        evidence = EvidenceItem(evidence_id=current_artifact_id() + ".public_read", source_type="TOOL_CALC",
                                source_ref=current.artifact_id + ".daily_plans",
                                snippet="Protocol fixture read seven days and three public Meal intervals per day.",
                                created_by=self.expert_id, verification_status="VERIFIED")
        conflicts, extra_evidence = [], []
        for fixed_index, day in enumerate(self.collision_days):
            meal = current.structured_artifact.daily_plans[day].meals[2]
            fixed = profile.fixed_schedule[fixed_index]
            if max(meal.start_time, fixed.start_time) >= min(meal.end_time, fixed.end_time):
                continue
            eid = current_artifact_id() + f".collision_{fixed_index}"
            extra_evidence.append(EvidenceItem(evidence_id=eid, source_type="TOOL_CALC",
                source_ref=current.artifact_id + f".daily_plans.{day}.meals[2]",
                snippet="The specified meal overlaps the specified fixed schedule.",
                created_by=self.expert_id, verification_status="VERIFIED"))
            fixed_eid = current_artifact_id() + f".fixed_{fixed_index}"
            extra_evidence.append(EvidenceItem(evidence_id=fixed_eid, source_type="USER_INPUT",
                source_ref=f"profile.fixed_schedule[{fixed_index}]",
                snippet=f"{fixed.day_of_week} {fixed.start_time}–{fixed.end_time} {fixed.label}",
                created_by=self.expert_id, verification_status="VERIFIED"))
            conflicts.append(ConflictSignal(conflict_id=f"meal_collision_{fixed_index}",
                code="SCHEDULE_COLLISION", severity="MEDIUM", raised_by=self.expert_id,
                description=(f"【餐次定位】 {day} meals[2] {meal.start_time}–{meal.end_time} "
                             f"【固定安排】fixed_schedule[{fixed_index}] {fixed.label} "
                             f"{fixed.day_of_week} {fixed.start_time}–{fixed.end_time}"),
                target_expert="nutritionist", target_artifact_id=current.artifact_id,
                suggested_resolution="请在原约束内调整此餐，保留其他餐次。", evidence_ids=[eid, fixed_eid]))
        return build_expert_result(self.expert_id, FitnessArtifact(daily_totals={
            day: ActivityDay(estimated_exercise_kcal_per_day=None, total_tdee_kcal=None,
                             sleep_hours_per_day=None, sleep_guard_passed=None)
            for day in current.structured_artifact.daily_plans}),
            "协议行动替身已读到七天餐时；没有模拟实际训练处方。", evidences=[evidence, *extra_evidence],
            judgments=[dict(node_id=current_artifact_id() + ".read", topic="协议读取", claim="七天餐时可读",
                            evidence_ids=[evidence.evidence_id], depends_on_constraints=["nutritionist.daily_plans"])],
            artifact_evidence_ids=[evidence.evidence_id], conflicts=conflicts)


def _run(*, budget=50, external=False, registry=None, client=None, collision_days=(), public_only=False,
         intervention=None):
    client = client or RequestAwareClient(external=external)
    action = ProtocolActionFixture(collision_days)
    if registry is None:
        registry = PublicContextRegistry() if public_only else ExpertRegistry()
        for expert in (RiskAuditor(), Nutritionist(), action):
            registry.register(expert)
    manager = ModelCallManager(client, max_retries=0)
    service = EngineService(registry, runner=InlineRunner(), model_manager=manager, clock=lambda: START)
    profile = UserHealthProfile(raw_text=f"合成离线请求：{AUTHORIZATION}。{RISK_QUOTE}。", age=35,
        plan_start_date=START.isoformat(), daily_budget_rmb=budget,
        fixed_schedule=[dict(day_of_week=date.fromisoformat(day).strftime("%a"), start_time="18:45",
                             end_time="19:45", label="测试固定会议", is_fixed=True) for day in collision_days])
    if intervention is not None:
        profile = UserHealthProfile.model_validate({**profile.model_dump(),
            "labs": [dict(name="尿酸", value=470, unit="μmol/L")]})
    started = service.start_chat(profile, eval_mode=True, intervention=intervention)
    trace = service.get_trace(started.session_id)
    assert not client.errors, repr(client.errors)
    assert trace.status == "completed", trace.model_dump()
    assert all(item.token_usage.llm_calls <= 8 for item in trace.artifacts)
    assert len(trace.artifacts) <= 9
    return trace, client, action


def public_nutrition(artifact):
    return NutritionArtifact(daily_plans={key: {
        **{field: getattr(day, field) for field in type(day).model_fields if field != "meals"},
        "meals": [{field: getattr(meal, field) for field in type(meal).model_fields} for meal in day.meals],
    } for key, day in artifact.daily_plans.items()})


class PublicContextRegistry(ExpertRegistry):
    """Transform only the copy passed to B, as an actual v0.2 producer may do."""

    def invoke(self, expert_id, profile, blackboard_context):
        context = blackboard_context.model_copy(deep=True)
        if expert_id == "nutritionist" and "nutritionist" in context.latest_artifacts:
            entry = context.latest_artifacts["nutritionist"]
            context.latest_artifacts["nutritionist"] = LatestArtifact(
                expert_id=entry.expert_id, artifact_id=entry.artifact_id, artifact_version=entry.artifact_version,
                structured_artifact=public_nutrition(entry.structured_artifact))
        return super().invoke(expert_id, profile, context)


@pytest.mark.parametrize("budget", [50, None])
def test_stage17_actual_b_artifacts_publish_with_and_without_budget(budget):
    trace, client, action = _run(budget=budget)
    plan = trace.final_plan.meal_plan
    assert plan is not None and len(plan.daily_plans) == 7
    assert action.received and action.received[0].artifact_version == 1
    assert trace.final_plan.risk_redlines
    assert trace.final_plan.uncertainty_clinic_list
    risk = next(item for item in trace.artifacts if item.expert_id == "risk_auditor")
    assert len(risk.judgments) >= 2
    assert all(item.status == "ADOPTED" for item in trace.judgments if item.owner == "risk_auditor")
    # Arithmetic is independently reconstructed from source files, not tool status.
    from scripts.medical_acceptance import recalculate_nutrition
    nutrition = next(item for item in trace.artifacts if item.expert_id == "nutritionist")
    independent = recalculate_nutrition(nutrition, budget, expected_start=START.isoformat())
    assert independent["passed"], independent
    assert all(day.budget_passed is (None if budget is None else True) for day in plan.daily_plans.values())
    assert all(day.total_purine_mg is None for day in plan.daily_plans.values())
    assert trace.total_token_usage.llm_calls == len(client.requests)
    assert any(event.type == "plan_updated" for event in trace.events)


def test_stage17_unknown_external_scope_is_published_honestly():
    trace, _, _ = _run(external=True)
    plan = trace.final_plan.meal_plan
    assert plan is not None
    unknown = plan.daily_plans["2026-12-23"]
    assert unknown.total_cost_rmb is unknown.total_intake_kcal is unknown.budget_passed is None
    assert unknown.meals[2].cost_rmb is unknown.meals[2].meal_kcal is None
    assert "未知" in unknown.meals[2].foods[0]
    nutrition = next(item for item in trace.artifacts if item.expert_id == "nutritionist")
    assert "已知小计" in nutrition.chat_message and "不能确认全天达标" in nutrition.chat_message
    assert nutrition.structured_artifact.planning_audit["verified"] is False
    assert nutrition.structured_artifact.planning_audit["delivery_verified"] is True


def test_stage17_judgment_adoption_does_not_replace_artifact_support(monkeypatch):
    import agents.live_risk as live_risk
    original = live_risk.build_expert_result

    def without_artifact_support(*args, **kwargs):
        kwargs["artifact_evidence_ids"] = []
        return original(*args, **kwargs)

    monkeypatch.setattr(live_risk, "build_expert_result", without_artifact_support)
    trace, _, _ = _run()
    risk = next(item for item in trace.artifacts if item.expert_id == "risk_auditor")
    assert any(node.status == "ADOPTED" for node in trace.judgments if node.owner == "risk_auditor")
    assert trace.final_plan.risk_redlines == []
    assert trace.final_plan.uncertainty_clinic_list == []


@pytest.mark.parametrize("public_only", [False, True])
def test_stage18_engine_rebases_second_old_conflict_and_preserves_non_targets(public_only):
    trace, client, _ = _run(collision_days=("2026-12-22", "2026-12-24"), public_only=public_only)
    versions = [item for item in trace.artifacts if item.expert_id == "nutritionist"]
    assert [item.artifact_version for item in versions] == [1, 2, 3]
    assert all(conflict.status == "RESOLVED" for conflict in trace.conflicts)
    assert all(conflict.target_artifact_id == versions[0].artifact_id for conflict in trace.conflicts)
    seen_targets = []
    for request in client.requests:
        if any(item["content"].startswith("协作上下文") for item in request):
            current = _payload(request, "协作上下文")
            seen_targets.extend(item["target_artifact_id"] for item in current["active_conflicts"])
    assert versions[1].artifact_id in seen_targets  # A rebased the still-open old conflict.
    before = public_nutrition(versions[0].structured_artifact).model_dump()
    after = public_nutrition(versions[-1].structured_artifact).model_dump()
    for day, data in before["daily_plans"].items():
        if day in {"2026-12-22", "2026-12-24"}:
            data["meals"][2]["start_time"], data["meals"][2]["end_time"] = "18:00", "18:30"
    assert after == before
    assert trace.final_plan.meal_plan is not None
    assert all(versions[index].revised_from == versions[index - 1].artifact_id for index in (1, 2))
    assert versions[0].structured_artifact.daily_plans["2026-12-22"].meals[2].start_time == "18:30"


def test_stage18_rejected_write_cannot_be_presented_as_success():
    trace, _, _ = _run(collision_days=("2026-12-22",), client=RequestAwareClient(reject_revision=True))
    versions = [item for item in trace.artifacts if item.expert_id == "nutritionist"]
    assert len(versions) == 4  # Existing A revision limit, independent of model budget.
    assert trace.conflicts[0].status == "UNRESOLVED"
    assert trace.final_plan.meal_plan is None  # Existing A publication gate.
    assert all(public_nutrition(item.structured_artifact) == public_nutrition(versions[0].structured_artifact)
               for item in versions[1:])
    for item in versions[1:]:
        assert "成功改好" not in item.chat_message
        assert "尚未完成调整" in item.chat_message
        assert item.structured_artifact.planning_audit["changed_meals"] == []


def _review_case(*, focus="2026-12-22", fixed=None):
    """Synthetic public objects for a read-only audit of A's existing gate."""
    from core.conflict_review import confirms_resolution
    profile = UserHealthProfile(raw_text="A gate fixture", plan_start_date=START.isoformat(),
        daily_budget_rmb=30, fixed_schedule=fixed or [dict(day_of_week="Tue", start_time="18:45",
        end_time="19:45", label="Fixed gate fixture", is_fixed=True)])
    artifact = NutritionArtifact(daily_plans={
        (START + timedelta(days=i)).isoformat(): NutritionDay(daily_target_kcal=None,
            baseline_tdee_kcal=2000, total_intake_kcal=1500, total_cost_rmb=24,
            total_purine_mg=None, budget_passed=True,
            meals=[Meal(start_time=a, end_time=b, foods=["fixture"], meal_kcal=500, cost_rmb=8)
                   for a, b in (("07:30", "08:00"), ("12:00", "12:30"), ("18:30", "19:00"))])
        for i in range(7)})
    before = ExpertResult(expert_id="nutritionist", artifact_id="review_v1", artifact_version=1,
                          chat_message="Fixture before", structured_artifact=artifact)
    after = ExpertResult(expert_id="nutritionist", artifact_id="review_v2", artifact_version=2,
                         revised_from="review_v1", chat_message="Fixture after",
                         structured_artifact=artifact.model_copy(deep=True))
    after.structured_artifact.daily_plans[focus].meals[2].start_time = "18:00"
    after.structured_artifact.daily_plans[focus].meals[2].end_time = "18:30"
    conflict = ConflictSignal(conflict_id="review", code="SCHEDULE_COLLISION", severity="MEDIUM",
        raised_by="fitness_schedule", description=focus + " fixture collision",
        target_expert="nutritionist", target_artifact_id="review_v1", suggested_resolution="Move fixture meal")
    return confirms_resolution, conflict, before, after, profile


def test_stage18_a_review_requires_before_overlap_dates_counts_and_all_focus_meals():
    review, conflict, before, after, profile = _review_case()
    assert review(conflict, before, after, profile)
    assert not review(conflict, None, after, profile)
    shorter = after.model_copy(deep=True)
    shorter.structured_artifact.daily_plans["2026-12-22"].meals.pop()
    assert not review(conflict, before, shorter, profile)
    changed_days = after.model_copy(deep=True)
    changed_days.structured_artifact.daily_plans["2026-12-28"] = changed_days.structured_artifact.daily_plans.pop("2026-12-21")
    assert not review(conflict, before, changed_days, profile)
    no_original_collision = before.model_copy(deep=True)
    no_original_collision.structured_artifact.daily_plans["2026-12-22"].meals[2].start_time = "18:00"
    no_original_collision.structured_artifact.daily_plans["2026-12-22"].meals[2].end_time = "18:30"
    assert not review(conflict, no_original_collision, after, profile)
    another_collision = after.model_copy(deep=True)
    lunch = another_collision.structured_artifact.daily_plans["2026-12-22"].meals[1]
    lunch.start_time, lunch.end_time = "19:00", "19:30"
    assert not review(conflict, before, another_collision, profile)


def test_stage18_a_focus_rules_adjacent_times_and_new_elsewhere_overlap():
    review, conflict, before, after, profile = _review_case()
    meal = after.structured_artifact.daily_plans["2026-12-22"].meals[2]
    meal.start_time, meal.end_time = "19:45", "20:15"
    assert review(conflict, before, after, profile)  # Half-open adjacency.
    second_fixed = profile.model_copy(deep=True)
    second_fixed.fixed_schedule.append(profile.fixed_schedule[0].model_copy(update={"day_of_week": "Wed"}))
    elsewhere = after.model_copy(deep=True)
    wed = elsewhere.structured_artifact.daily_plans["2026-12-23"].meals[2]
    wed.start_time, wed.end_time = "19:00", "19:30"
    assert not review(conflict, before, elsewhere, second_fixed)
    both_dates = conflict.model_copy(update={"description": "2026-12-22 2026-12-23 fixture collisions"})
    assert not review(both_dates, before, after, second_fixed)  # Multi-date first line focuses whole week.


def test_stage18_a_review_handles_week_boundary_overnight_fixed_slot():
    review, conflict, before, after, profile = _review_case(focus="2026-12-21", fixed=[dict(
        day_of_week="Sun", end_day_of_week="Mon", start_time="23:00", end_time="01:00",
        label="Overnight fixture", is_fixed=True)])
    original = before.structured_artifact.daily_plans["2026-12-21"].meals[0]
    original.start_time, original.end_time = "00:30", "01:00"
    revised = after.structured_artifact.daily_plans["2026-12-21"].meals[0]
    revised.start_time, revised.end_time = "01:00", "01:30"
    assert review(conflict, before, after, profile)


def test_stage18_a_budget_gate_requires_known_seven_day_profile_budget():
    review, conflict, before, after, profile = _review_case()
    conflict = conflict.model_copy(update={"code": "BUDGET_EXCEEDED"})
    assert review(conflict, before, after, profile)
    assert not review(conflict, before, after, profile.model_copy(update={"daily_budget_rmb": None}))
    for field, value in (("total_cost_rmb", None), ("budget_passed", None), ("total_cost_rmb", 31)):
        invalid = after.model_copy(deep=True)
        setattr(invalid.structured_artifact.daily_plans["2026-12-27"], field, value)
        assert not review(conflict, before, invalid, profile)


def test_stage18_a_review_rejects_cost_mismatch_and_intermeal_overlap():
    """Verify 7c47a0c's confirms_resolution gates reject cost and overlap errors."""
    review, conflict, before, after, profile = _review_case()
    bad_cost = after.model_copy(deep=True)
    bad_cost.structured_artifact.daily_plans["2026-12-21"].meals[0].cost_rmb = 999
    assert not review(conflict, before, bad_cost, profile)

    overlap = after.model_copy(deep=True)
    lunch = overlap.structured_artifact.daily_plans["2026-12-22"].meals[1]
    lunch.start_time, lunch.end_time = "18:00", "18:30"
    assert not review(conflict, before, overlap, profile)


def test_stage17_ankle_update_preserves_independent_lab_judgment_and_records_successor():
    trace, _, _ = _run(intervention={"new_condition_text": "补充今天扭到脚踝",
                                    "structured_patch": {"health_flags": ["ANKLE_SPRAIN"]}})
    assert len(trace.condition_changes) == 1
    change = trace.condition_changes[0]
    original = next(item for item in trace.artifacts if item.expert_id == "risk_auditor")
    original_diet = next(node for node in original.judgments if node.topic == "uric_acid.diet")
    assert original_diet.node_id in change.preserved_ids
    latest = [item for item in trace.artifacts if item.expert_id == "risk_auditor"][-1]
    assert latest.structured_artifact.contraindicated_foods == original.structured_artifact.contraindicated_foods
    assert latest.structured_artifact.contraindicated_movements
    ledger = next(node for node in trace.judgments if node.node_id == original_diet.node_id)
    assert ledger.superseded_by in {node.node_id for node in latest.judgments}
    assert latest.artifact_id in change.result_artifact_ids
    assert trace.final_plan.risk_redlines


def test_stage17_test_local_rule_changes_received_limit_and_written_food(monkeypatch):
    """A labelled synthetic rule isolates the handoff; no medical claim is made.

    Production urate tags have no current catalog match. This counterfactual
    changes only the test-local rule tag and exercises a real catalog soy ID.
    """
    import copy
    import agents.live_risk as risk
    import tools.risk_data as risk_data
    baseline, _, _ = _run()
    rules, sources, version = risk_data.load_knowledge()
    rules = copy.deepcopy(rules)
    rules["urate_diet"]["logic"]["avoid_food_tags"] = ["soy"]
    patched = lambda: (rules, sources, version)
    monkeypatch.setattr(risk, "load_knowledge", patched)
    monkeypatch.setattr(risk_data, "load_knowledge", patched)
    client = RequestAwareClient(repair_restriction=True)
    changed, _, action = _run(client=client)
    nutrition = next(item for item in changed.artifacts if item.expert_id == "nutritionist")
    events = nutrition.structured_artifact.planning_audit["tool_trace"]
    assert events[0]["result"]["status"] == "tool_error"
    assert events[1]["result"]["status"] == "calculated"
    before_nutrition = next(item for item in baseline.artifacts if item.expert_id == "nutritionist")
    assert any(part["food_id"] == "tofu" for day in before_nutrition.structured_artifact.daily_plans.values()
               for meal in day.meals for part in meal.components)
    assert all(part["food_id"] != "tofu" for day in nutrition.structured_artifact.daily_plans.values()
               for meal in day.meals for part in meal.components)
    assert action.received[0].artifact_id == nutrition.artifact_id
    assert changed.final_plan.meal_plan is not None


def test_stage17_known_subtotal_over_budget_stays_failed_with_unknown_banquet():
    trace, _, _ = _run(budget=1, external=True)
    nutrition = next(item for item in trace.artifacts if item.expert_id == "nutritionist")
    day = nutrition.structured_artifact.daily_plans["2026-12-23"]
    assert day.total_cost_rmb is None and day.budget_passed is False
    assert day.known_cost_subtotal_rmb > 1
    assert "超预算" in nutrition.chat_message
    assert nutrition.structured_artifact.planning_audit["delivery_verified"] is False
    assert trace.final_plan.meal_plan is None


def test_stage18_partial_success_remains_in_trace_when_a_hides_unresolved_plan():
    trace, _, _ = _run(collision_days=("2026-12-22", "2026-12-24"),
        client=RequestAwareClient(reject_revision={"2026-12-24"}))
    versions = [item for item in trace.artifacts if item.expert_id == "nutritionist"]
    assert len(versions) == 4
    assert versions[-1].structured_artifact.daily_plans["2026-12-22"].meals[2].start_time == "18:00"
    assert versions[-1].structured_artifact.daily_plans["2026-12-24"].meals[2].start_time == "18:30"
    assert any(conflict.status == "RESOLVED" for conflict in trace.conflicts)
    assert any(conflict.status == "UNRESOLVED" for conflict in trace.conflicts)
    assert "尚未完成调整" in versions[-1].chat_message
    assert trace.final_plan.meal_plan is None  # Actual existing A limitation, not hidden by B.


def test_stage18_no_conflict_has_no_spurious_revision():
    trace, _, _ = _run()
    assert [item.artifact_version for item in trace.artifacts if item.expert_id == "nutritionist"] == [1]
    assert trace.conflicts == []
    assert not any(step.action == "REVISE_ARTIFACT" for step in trace.dispatch_logs)
