"""Offline acceptance for the A engine handoff."""

from collections import Counter
from importlib.util import find_spec
from threading import Event

import pytest

from agents.registry import MockExpertRegistry, create_real_registry
from core import model_client
from core.artifacts import build_expert_result, current_artifact_id
from core.engine import EngineLimits
from core.schemas import ConflictSignal, EvidenceItem, RiskArtifact, ScheduleSlot
from core.service import EngineService, InlineRunner
from scripts.medical_acceptance import ScriptedClient, scripted_responses, synthetic_profile
from tests.test_engine_review import Scenario, make_profile


class NoNetwork:
    model = "offline"

    def complete(self, *args, **kwargs):
        pytest.fail("unexpected model request")


def offline_manager():
    return model_client.ModelCallManager(NoNetwork(), max_retries=0)


def run(registry, profile=None, *, manager=None, **kwargs):
    service = EngineService(registry, runner=InlineRunner(), model_manager=manager or offline_manager(),
                            limits=EngineLimits(max_expert_calls=8, max_revisions=2))
    ack = service.start_chat(profile or make_profile(), **kwargs)
    snapshot = service.get_trace(ack.session_id)
    assert snapshot.status == "completed"
    return service, snapshot


class CStyleReports(MockExpertRegistry):
    """Produce C's evidence paths and locator using B Mock's checkable observations."""

    def invoke(self, expert_id, profile, context):
        result = super().invoke(expert_id, profile, context)
        if expert_id != "fitness_schedule":
            return result
        evidences = {item.evidence_id: item for item in result.evidences}
        for signal in result.conflicts:
            calendar, meal = (evidences[eid] for eid in signal.evidence_ids)
            index = int(calendar.source_ref.split("[")[1].removesuffix("]"))
            appointment = profile.fixed_schedule[index]
            menu, suffix = meal.source_ref.split(".daily_plans.")
            day, meal_path = suffix.split(".", 1)
            locator = signal.description.splitlines()[0].removeprefix("【Mock 餐时定位】")
            signal.description = (
                f"【餐次定位】{locator} 【固定安排】fixed_schedule[{index}] {appointment.label} "
                f"{appointment.day_of_week} {appointment.start_time}–{appointment.end_time}\n"
                f"营养师观察版本为 {menu}。"
            )
            calendar.source_ref = calendar.source_ref.replace("profile.", "UserHealthProfile.")
            meal.source_ref = f"nutritionist:{menu}:{day}:{meal_path}"
        return result


def test_versioned_c_reports_retain_first_evidence_and_distinct_slots():
    profile = make_profile(plan_start_date="2026-12-29", fixed_schedule=[
        ScheduleSlot(day_of_week=day, start_time=start, end_time=end, label="同名", is_fixed=True)
        for day, start, end in [("Tue", "19:00", "19:15"), ("Tue", "19:15", "20:00"), ("Fri", "19:00", "20:00")]
    ])
    _, snapshot = run(CStyleReports(), profile)
    menus = [a for a in snapshot.artifacts if a.expert_id == "nutritionist"]
    assert [a.artifact_version for a in menus] == [1, 2, 3]
    assert len(snapshot.conflicts) == 3
    assert all(s.status == "RESOLVED" and s.target_artifact_id == menus[0].artifact_id for s in snapshot.conflicts)
    friday = next(s for s in snapshot.conflicts if "2027-01-01" in s.description)
    reports = [s for a in snapshot.artifacts for s in a.conflicts if s.conflict_id == friday.conflict_id]
    assert [s.target_artifact_id for s in reports] == [a.artifact_id for a in menus[:2]]
    assert reports[0].evidence_ids == friday.evidence_ids
    assert reports[1].evidence_ids != friday.evidence_ids
    assert not snapshot.final_plan.unresolved_conflicts
    assert all(menus[-1].structured_artifact.daily_plans[day].meals[2].start_time == "18:00"
               for day in ("2026-12-29", "2027-01-01"))


class BadRevision:
    def __init__(self, field):
        self.registry = create_real_registry()
        self.field = field

    def invoke(self, expert_id, profile, context):
        menu = context.latest_artifacts.get("nutritionist")
        if expert_id == "fitness_schedule" and menu is not None and not context.active_conflicts:
            result = self.registry.invoke(expert_id, profile, context)
            signal = ConflictSignal(
                conflict_id="synthetic_review", code="BUDGET_EXCEEDED", severity="MEDIUM",
                raised_by=expert_id, target_expert="nutritionist", target_artifact_id=menu.artifact_id,
                description="合成复核信号", suggested_resolution="检查来源",
            )
            return result.model_copy(update={"conflicts": [signal]})
        if expert_id == "nutritionist" and menu is not None:
            artifact = menu.structured_artifact.model_copy(deep=True)
            day = artifact.daily_plans[profile.plan_start_date]
            if self.field == "cost":
                day.total_cost_rmb += 1
            elif self.field == "display":
                day.meals[0].foods[0] = "与食材目录不一致的合成名称"
            source = menu.artifact_id if self.field == "stale" else current_artifact_id()
            evidence = EvidenceItem(evidence_id="claimed_ok", source_type="TOOL_CALC",
                                    source_ref=f"{source}.nutrition_calculation",
                                    snippet="合成错误合计", created_by=expert_id, verification_status="VERIFIED")
            return build_expert_result(expert_id, artifact, "合成版本", evidences=[evidence],
                                       artifact_evidence_ids=[evidence.evidence_id])
        return self.registry.invoke(expert_id, profile, context)


def real_script():
    return model_client.ModelCallManager(
        ScriptedClient(scripted_responses("risk_auditor") + scripted_responses("nutritionist")),
        max_retries=0,
    )


def real_profile():
    p = synthetic_profile()
    p.raw_text += " 血尿酸470 μmol/L。"
    return p


def test_real_registration_catalog_review_and_nonclinical_scope():
    manager = real_script()
    service, snapshot = run(None, real_profile(), manager=manager)
    assert [a.expert_id for a in snapshot.artifacts] == ["risk_auditor", "nutritionist", "fitness_schedule"]
    live = find_spec("agents.live_fitness") is not None
    assert snapshot.total_token_usage.llm_calls == (6 if live else 5)
    assert snapshot.artifacts[-1].token_usage.llm_calls == (1 if live else 0)
    if live:
        assert snapshot.artifacts[-1].structured_artifact.planning_audit["mode"] == "offline_fallback"
    assert snapshot.final_plan.meal_plan is not None
    menu_candidate = next(x for x in snapshot.artifacts if x.expert_id == "nutritionist")
    key = "2026-12-29"
    assert menu_candidate.structured_artifact.daily_plans[key].baseline_tdee_kcal is not None
    assert snapshot.final_plan.meal_plan.daily_plans[key].baseline_tdee_kcal is None
    assert snapshot.final_plan.exercise_and_schedule is None
    from tools.risk_data import RiskObservation
    if "source_path" in RiskObservation.model_fields:  # B M2 supplies individual rule and calculation references.
        risk = snapshot.artifacts[0]
        assert risk.structured_artifact.redlines
        assert snapshot.final_plan.risk_redlines == risk.structured_artifact.redlines
        assert all(e.verification_status == "VERIFIED" for e in risk.evidences)
        assert set(j.node_id for j in risk.judgments) <= set(snapshot.final_plan.adopted_judgment_ids)
    else:  # M1 gives only a generic summary, even on the same model input.
        assert snapshot.final_plan.risk_redlines == []
    assert any(step.action == "VERIFY_CLAIM" and "目录复算通过" in step.reason for step in snapshot.dispatch_logs)
    after = snapshot.events[-2].event_id
    assert service.get_trace(snapshot.session_id, after_event_id=after).events == snapshot.events[-1:]


@pytest.mark.parametrize("field", ["cost", "display", "stale"])
def test_inconsistent_catalog_revision_does_not_replace_or_close(field):
    _, snapshot = run(BadRevision(field), real_profile(), manager=real_script())
    menus = [a for a in snapshot.artifacts if a.expert_id == "nutritionist"]
    assert [a.artifact_version for a in menus] == [1]
    assert snapshot.conflicts[0].status == "UNRESOLVED"
    assert snapshot.final_plan.meal_plan is None
    expected = "缺少当前版本" if field == "stale" else "未通过目录复算"
    assert any(expected in (step.outcome or "") for step in snapshot.dispatch_logs)


def test_version_bound_unrelated_evidence_cannot_publish():
    class Unrelated(Scenario):
        def invoke(self, expert_id, profile, context):
            if expert_id != "risk_auditor":
                return super().invoke(expert_id, profile, context)
            evidence = EvidenceItem(evidence_id="unrelated", source_type="TOOL_CALC",
                                    source_ref=f"{current_artifact_id()}.apple_count",
                                    snippet="无关计数", created_by=expert_id, verification_status="VERIFIED")
            return build_expert_result(
                expert_id, RiskArtifact(redlines=["合成占位主张"]), "合成候选", evidences=[evidence],
                artifact_evidence_ids=[evidence.evidence_id],
                judgments=[dict(node_id="claim", topic="合成主张", claim="合成占位主张",
                                evidence_ids=[evidence.evidence_id])],
            )

    _, snapshot = run(Unrelated(conflicts=False))
    assert snapshot.final_plan.risk_redlines == []
    assert "claim" not in snapshot.final_plan.adopted_judgment_ids
    assert next(e for e in snapshot.evidences if e.evidence_id == "unrelated").verification_status == "PENDING"


class RecordingScenario(Scenario):
    def __init__(self, *, timeout=False, stuck=False):
        super().__init__("stuck" if stuck else "fix", conflicts=stuck)
        self.timeout = timeout
        self.attempts = []

    def invoke(self, expert_id, profile, context):
        self.attempts.append((expert_id, profile.model_dump()))
        model_client.call_model([{"role": "user", "content": expert_id}])
        if self.timeout and len(self.attempts) == 1:
            raise TimeoutError("synthetic")
        return super().invoke(expert_id, profile, context)


@pytest.mark.parametrize("mode", ["dynamic", "round_robin"])
def test_expert_timeout_retry_counts_and_reuses_uncommitted_version(mode):
    registry = RecordingScenario(timeout=True)
    manager = model_client.ModelCallManager(ScriptedClient(["ok"] * 4), max_retries=0)
    _, snapshot = run(registry, manager=manager, mode=mode)
    expected = (["risk_auditor", "risk_auditor", "nutritionist", "fitness_schedule"]
                if mode == "dynamic" else ["risk_auditor", "nutritionist", "fitness_schedule", "risk_auditor"])
    assert [item[0] for item in registry.attempts] == expected
    assert snapshot.total_token_usage.llm_calls == 4
    assert sum(item.token_usage.llm_calls for item in snapshot.artifacts) == 3
    risk = next(a for a in snapshot.artifacts if a.expert_id == "risk_auditor")
    assert risk.artifact_version == 1 and risk.revised_from is None
    assert any("执行超时" in (step.outcome or "") for step in snapshot.dispatch_logs)


def test_pair_has_same_intervention_inputs_and_caps_with_fixed_round_robin():
    results = {}
    for mode in ("dynamic", "round_robin"):
        reg = RecordingScenario(stuck=True)
        manager = model_client.ModelCallManager(ScriptedClient(["ok"] * 8), max_retries=0)
        _, trace = run(reg, manager=manager, mode=mode, eval_mode=True,
                       intervention={"new_condition_text": "降预算", "structured_patch": {"daily_budget_rmb": 30}})
        assert len(trace.condition_changes) == 1
        assert [data["daily_budget_rmb"] for _, data in reg.attempts[:3]] == [45, 45, 45]
        assert all(data["daily_budget_rmb"] == 30 for _, data in reg.attempts[3:])
        assert len(reg.attempts) == trace.total_token_usage.llm_calls <= 8
        assert max(Counter(expert for expert, _ in reg.attempts).values()) <= 3
        results[mode] = reg.attempts
    assert results["dynamic"][:3] == results["round_robin"][:3]
    order = ["risk_auditor", "nutritionist", "fitness_schedule"]
    assert [expert for expert, _ in results["round_robin"]] == (order * 3)[:len(results["round_robin"])]
    assert len(results["dynamic"]) < len(results["round_robin"])


def test_change_during_nutrition_discards_stale_candidate_and_spares_other_roles():
    started, release = Event(), Event()

    class WaitForPatch(Scenario):
        def invoke(self, expert_id, profile, context):
            if expert_id == "nutritionist" and profile.daily_budget_rmb == 45:
                started.set()
                assert release.wait(5)
            return super().invoke(expert_id, profile, context)

    registry = WaitForPatch(conflicts=False)
    service = EngineService(registry, model_manager=offline_manager())
    ack = service.start_chat(make_profile())
    try:
        assert started.wait(5)
        service.update_condition(ack.session_id, "预算调整", {"daily_budget_rmb": 42})
    finally:
        release.set()
    trace = service.wait(ack.session_id, timeout=5)
    assert trace.status == "completed"
    assert [name for name, _, _ in registry.history] == [
        "risk_auditor", "nutritionist", "nutritionist", "fitness_schedule"]
    assert [budget for _, budget, _ in registry.history] == [45, 45, 42, 42]
    assert trace.dispatch_logs[-1].action == "SYNTHESIZE_AND_STOP"
    menus = [a for a in trace.artifacts if a.expert_id == "nutritionist"]
    assert len(menus) == 1 and menus[0].artifact_version == 1
    assert trace.condition_changes[0].target_experts == ["nutritionist"]
    assert trace.condition_changes[0].result_artifact_ids == [menus[0].artifact_id]
    assert any("原候选未登记" in (step.outcome or "") for step in trace.dispatch_logs)


@pytest.mark.parametrize("controlled", [False, True])
def test_condition_replan_rechecks_new_menu_after_action_ran_without_meals(controlled):
    started, release = Event(), Event()

    class WaitForPatchAndCollision(Scenario):
        def __init__(self):
            super().__init__(conflicts=True)
            self.action_menu_ids = []

        def invoke(self, expert_id, profile, context):
            if expert_id == "nutritionist" and profile.daily_budget_rmb == 45:
                started.set()
                assert release.wait(5)
            if expert_id == "fitness_schedule":
                menu = context.latest_artifacts.get("nutritionist")
                self.action_menu_ids.append(menu.artifact_id if menu is not None else None)
            result = super().invoke(expert_id, profile, context)
            if expert_id == "fitness_schedule":
                menu = context.latest_artifacts.get("nutritionist")
                if menu is not None:
                    meal = menu.structured_artifact.daily_plans["2027-01-07"].meals[0]
                    overlaps = any(
                        meal.start_time < slot.end_time and slot.start_time < meal.end_time
                        for slot in profile.fixed_schedule if slot.day_of_week == "Thu"
                    )
                    if not overlaps:
                        result.conflicts = []
            return result

    registry = WaitForPatchAndCollision()
    service = EngineService(
        registry, model_manager=offline_manager(),
        limits=EngineLimits(max_expert_calls=8, max_revisions=3),
    )
    profile = make_profile()
    ack = service.start_chat(profile, eval_mode=controlled)
    try:
        assert started.wait(5)
        service.update_condition(ack.session_id, "预算调整", {"daily_budget_rmb": 42})
    finally:
        release.set()

    trace = service.wait(ack.session_id, timeout=5)
    menus = [item for item in trace.artifacts if item.expert_id == "nutritionist"]
    assert trace.status == "completed"
    assert registry.action_menu_ids == ([None] if controlled else []) + [menus[0].artifact_id]
    assert [item.artifact_version for item in menus] == [1, 2]
    assert trace.final_plan.meal_plan is not None
    assert trace.conflicts and trace.conflicts[0].status == "RESOLVED"
    assert not __import__("core.conflict_review", fromlist=["menu_collisions"]).menu_collisions(
        trace.final_plan.meal_plan, trace.profile
    )


def test_replan_propagates_changed_meal_path_and_preserves_original_other_day():
    from core.mock_experts import MockRegistry

    class Scoped(MockRegistry):
        def invoke(self, expert_id, profile, context):
            result = super().invoke(expert_id, profile, context)
            if expert_id == "nutritionist" and profile.daily_budget_rmb == 42:
                meal = result.structured_artifact.daily_plans["2027-01-07"].meals[0]
                meal.start_time = "07:45"
            if expert_id == "fitness_schedule":
                template = result.judgments[0]
                result.judgments = [template.model_copy(update={
                    "node_id": f"fixture_{day}", "topic": f"餐时依据 {day}", "claim": f"合成日程 {day}",
                    "depends_on_constraints": [f"nutritionist.daily_plans.{day}.meals[0].start_time"],
                }) for day in ("2027-01-07", "2027-01-08")]
            return result

    _, trace = run(Scoped(), make_profile(fixed_schedule=[]), eval_mode=True,
                   intervention={"new_condition_text": "预算调整", "structured_patch": {"daily_budget_rmb": 42}})
    change = trace.condition_changes[0]
    assert set(change.target_experts) == {"nutritionist", "fitness_schedule"}
    assert "fixture_2027-01-07" in change.updated_ids
    assert "fixture_2027-01-08" in change.preserved_ids
    judgments = {node.node_id: node for node in trace.judgments}
    assert judgments["fixture_2027-01-08"].status == "PRESERVED"
    assert judgments["fixture_2027-01-07"].status == "STALE"
    assert judgments["fixture_2027-01-07"].superseded_by is not None
    assert "fixture_2027-01-08" in trace.final_plan.adopted_judgment_ids
    assert len(change.result_artifact_ids) == 2


def test_applied_catalog_evidence_does_not_establish_an_unrelated_claim():
    class UnrelatedCatalog:
        def __init__(self):
            self.delegate = create_real_registry()

        def invoke(self, expert_id, profile, context):
            candidate = self.delegate.invoke(expert_id, profile, context)
            if expert_id == "nutritionist":
                candidate.judgments[0].claim = "仅凭价格就能断言某个医学结论"
                candidate.judgments[0].status = "ADOPTED"
            return candidate

    _, trace = run(UnrelatedCatalog(), real_profile(), manager=real_script())
    assert trace.final_plan.meal_plan is not None
    arbitrary = next(node for node in trace.judgments if node.claim.startswith("仅凭价格"))
    assert arbitrary.status == "DISPUTED"
    assert arbitrary.node_id not in trace.final_plan.adopted_judgment_ids
    assert "仅凭价格" not in trace.final_plan.summary_markdown
    audited = next(node for node in trace.judgments if node.topic == "餐单复算")
    assert audited.node_id in trace.final_plan.adopted_judgment_ids
    assert any(step.action == "VERIFY_CLAIM" and step.result_artifact_id
               for step in trace.dispatch_logs)


def test_evaluation_turns_off_memory_and_records_placeholder_action_limit():
    _, trace = run(None, real_profile(), manager=real_script(), eval_mode=True, use_memory=True)
    assert trace.events[0].payload.use_memory is False
    assert "fitness_schedule" in trace.dispatch_logs[-1].reason
    expected = "行动模型降级" if find_spec("agents.live_fitness") else "占位周表"
    assert any(expected in (entry.outcome or "") for entry in trace.dispatch_logs)
    assert trace.final_plan.exercise_and_schedule is None


def test_resolved_meal_collision_reopens_as_new_occurrence_only_on_current_version():
    p = make_profile(plan_start_date="2026-12-29", fixed_schedule=[
        ScheduleSlot(day_of_week="Tue", start_time="19:00", end_time="20:00", label="合成", is_fixed=True)])
    svc, trace = run(CStyleReports(), p)
    state = svc.store.get(trace.session_id)
    original = trace.conflicts[0]
    report = next(a for a in trace.artifacts if a.conflicts and a.expert_id == "fitness_schedule")
    first_menu = next(a for a in trace.artifacts if a.expert_id == "nutritionist")
    historical = report.conflicts[0].model_copy(update={"conflict_id": "stale_duplicate"})
    assert svc.engine._ingest_conflicts(state, report.model_copy(update={"conflicts": [historical]}))[0].conflict_id == original.conflict_id
    assert len(state.conflicts) == 1 and original.status == "RESOLVED"

    current_menu = first_menu.model_copy(update={"artifact_id": "nutritionist_test_v3", "artifact_version": 3,
                                                  "revised_from": original.resolution_artifact_id})
    state.artifacts.append(current_menu)
    proofs = [e for e in state.evidences if e.evidence_id in original.evidence_ids]
    evidence = next(e for e in proofs if e.source_type == "AGENT_CLAIM")
    current_evidence = evidence.model_copy(update={
        "evidence_id": "renewed_meal_ref", "source_ref": evidence.source_ref.replace(first_menu.artifact_id, current_menu.artifact_id),
    })
    state.evidences.append(current_evidence)
    recurrence = historical.model_copy(update={
        "conflict_id": "confirmed_recurrence", "target_artifact_id": current_menu.artifact_id,
        "evidence_ids": [current_evidence.evidence_id, next(e.evidence_id for e in proofs if e.source_type == "USER_INPUT")],
    })
    svc.engine._ingest_conflicts(state, report.model_copy(update={"conflicts": [recurrence]}))
    assert state.conflicts[original.conflict_id].status == "RESOLVED"
    assert state.conflicts["confirmed_recurrence"].status == "OPEN"
    assert state.conflicts["confirmed_recurrence"].reopens == original.conflict_id


def test_meal_time_revision_cannot_trade_a_fixed_collision_for_an_intermeal_collision():
    from core.conflict_review import confirms_resolution

    _, trace = run(Scenario(), make_profile())
    menus = [a for a in trace.artifacts if a.expert_id == "nutritionist"]
    first, final = menus[0], menus[-1]
    after = final.model_copy(deep=True)
    new_day = after.structured_artifact.daily_plans["2027-01-07"]
    new_day.meals.append(new_day.meals[0].model_copy(update={"start_time": "15:15", "end_time": "15:45"}))
    collision = next(c for c in trace.conflicts if c.conflict_id == "c_meal")
    assert not confirms_resolution(collision, first, after, trace.profile)


def test_versioned_risk_references_require_same_verified_sources():
    from types import SimpleNamespace
    from core.dependencies import same_verified_restrictions

    def result(version, snippet="输入", status="VERIFIED", claim="限制"):
        eid = f"risk_v{version}.input"
        evidence = EvidenceItem(evidence_id=eid, source_type="USER_INPUT", source_ref="raw_text",
                                snippet=snippet, created_by="risk_auditor", verification_status=status)
        row = {"claim": claim, "evidence_ids": [eid]}
        artifact = SimpleNamespace(assessment_metadata={"restrictions": [row]})
        return SimpleNamespace(structured_artifact=artifact, evidences=[evidence])

    assert same_verified_restrictions(result(1), result(2))
    assert not same_verified_restrictions(result(1), result(2, snippet="另一输入"))
    assert not same_verified_restrictions(result(1), result(2, status="PENDING"))
    assert not same_verified_restrictions(result(1), result(2, claim="另一限制"))


def test_action_audit_label_and_pending_tool_are_insufficient():
    from core.action_review import verify_action
    from core.schemas import BlackboardContext
    from core.verification import review_candidate

    profile = real_profile()
    _, trace = run(None, profile, manager=real_script())
    result = trace.artifacts[-1].model_copy(deep=True)
    result.structured_artifact.planning_audit = {"mode": "model_tool_loop"}
    result.evidences = [EvidenceItem(evidence_id="tool", source_type="TOOL_CALC", source_ref="tool",
                                     snippet="未复算", created_by="fitness_schedule")]
    assert not verify_action(profile, BlackboardContext(), result, ("tool",))
    review = review_candidate(profile, result, ("tool",))
    assert not review.support
    assert review.result.evidences[0].verification_status == "PENDING"
    # A producer flag plus a bare boolean used to validate an arbitrary tool.
    result.evidences[0].verification_status = "VERIFIED"
    assert not review_candidate(profile, result, ("tool",), action_checked=True).support


def test_canonical_action_replay_binds_versions_and_evidence():
    from core.action_review import ActionReplay
    from core.schemas import BlackboardContext, LatestArtifact

    profile = real_profile()
    _, trace = run(None, profile, manager=real_script())
    menu, result = trace.artifacts[-2:]
    current = LatestArtifact(expert_id=menu.expert_id, artifact_id=menu.artifact_id,
                             artifact_version=menu.artifact_version, structured_artifact=menu.structured_artifact)
    ctx = BlackboardContext(latest_artifacts={menu.expert_id: current})
    replay = ActionReplay(profile, ctx.latest_artifacts, result.model_copy(deep=True), ("tool",))
    assert replay.matches(profile, ctx, result, ("tool",))
    assert not replay.matches(profile, ctx, result, ("other",))
    assert not replay.matches(profile.model_copy(update={"weight_kg": 99}), ctx, result, ("tool",))
    stale = ctx.model_copy(deep=True)
    stale.latest_artifacts[menu.expert_id].artifact_id = "older"
    assert not replay.matches(profile, stale, result, ("tool",))
    result.artifact_version += 1
    assert not replay.matches(profile, ctx, result, ("tool",))
