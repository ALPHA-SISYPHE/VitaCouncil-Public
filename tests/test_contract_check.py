"""Contract harness regression with local substitutes only; never invokes C."""
import json

import pytest

from agents.mock_experts import MockNutritionist
from core.schemas import (
    ActivityDay, BlackboardContext, ConflictSignal, EvidenceItem, ExerciseSession,
    ExpertId, ExpertResult, FitnessArtifact, JudgmentNode, RiskArtifact, TokenUsage,
)
from scripts import contract_check as check
from tests.test_medical_experts import _nutrition_result


def result_for(expert):
    if expert == ExpertId.NUTRITIONIST:
        return _nutrition_result()[0]
    profile = check.synthetic_profile(expert)
    artifact = RiskArtifact(risk_flags=["HIGH_URIC_ACID"], uncertainty_clinic_list=["建议复查确认"])
    if expert == ExpertId.FITNESS_SCHEDULE:
        artifact = FitnessArtifact(
            weekly_schedule_slots=profile.fixed_schedule,
            exercise_sessions=[ExerciseSession(day_of_week="Wed", start_time="16:00", end_time="16:30",
                                                label="轻缓散步", is_fixed=False, exercise_kcal=75.0)],
            daily_totals={f"2026-12-{day}": ActivityDay(estimated_exercise_kcal_per_day=75.0 if day == 30 else 0.0,
                          total_tdee_kcal=None, sleep_hours_per_day=8.0, sleep_guard_passed=True)
                          for day in range(29, 32)} | {
                f"2027-01-{day:02}": ActivityDay(estimated_exercise_kcal_per_day=0.0, total_tdee_kcal=None,
                                                sleep_hours_per_day=8.0, sleep_guard_passed=True)
                for day in range(1, 5)},
        )
    return ExpertResult(
        expert_id=expert, artifact_id=f"{expert}_single_synthetic", artifact_version=1,
        chat_message="合成职责结果", structured_artifact=artifact,
        evidences=[EvidenceItem(evidence_id="source", source_type="TOOL_CALC", source_ref="synthetic-calculation",
                                snippet="本地替身计算依据", created_by=expert)],
        judgments=[JudgmentNode(node_id="judgment", owner=expert, topic="职责结果", claim="依据本地计算",
                                artifact_version=1, evidence_ids=["source"])],
    )


def install_service(monkeypatch, build=result_for):
    calls = []
    class Service:
        def __init__(self, *args, **kwargs):
            pass
        def run_single_expert(self, expert, profile):
            calls.append((expert, profile.model_copy(deep=True)))
            profile.raw_text = "mutated by substitute"
            return build(expert)
    monkeypatch.setattr(check, "EngineService", Service)
    monkeypatch.setattr(check, "create_real_registry", lambda: object())
    return calls


def test_role_inputs_are_independent_and_match_responsibility():
    risk = check.synthetic_profile(ExpertId.RISK_AUDITOR)
    nutrition = check.synthetic_profile(ExpertId.NUTRITIONIST)
    action = check.synthetic_profile(ExpertId.FITNESS_SCHEDULE)
    assert risk.labs and "我猜" in risk.raw_text and "不用复查" in risk.raw_text
    assert nutrition.daily_budget_rmb == 52 and "七天" in nutrition.raw_text
    assert action.fixed_schedule and action.sleep_window and "KNEE_INJURY" in action.health_flags
    risk.labs.clear()
    assert check.synthetic_profile(ExpertId.RISK_AUDITOR).labs
    assert not nutrition.labs and not nutrition.fixed_schedule


def test_cli_defaults_to_three_independent_scenarios_with_substitutes(monkeypatch, capsys):
    calls = install_service(monkeypatch)
    assert check.main([]) == 0
    assert [expert for expert, _ in calls] == list(ExpertId)
    assert len({profile.raw_text for _, profile in calls}) == 3
    assert all(row["business_status"] == "passed_synthetic" for row in map(json.loads, capsys.readouterr().out.splitlines()))


def test_b_only_cli_never_invokes_action_and_offline_never_claims_business_pass(monkeypatch, capsys):
    calls = install_service(monkeypatch)
    assert check.main(["--offline", "--experts", "risk_auditor", "nutritionist"]) == 0
    assert [expert for expert, _ in calls] == [ExpertId.RISK_AUDITOR, ExpertId.NUTRITIONIST]
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert all(row["business_status"] == "not_verified_offline" for row in rows)
    assert all("真实业务未验证" in row["status"] for row in rows)


@pytest.mark.parametrize("failure", ["empty", "degraded", "missing_evidence", "wrong_identity"])
def test_formal_command_rejects_false_green_with_successful_transport(monkeypatch, failure):
    def build(expert):
        result = result_for(expert)
        result.token_usage = TokenUsage(llm_calls=1)
        if failure == "empty":
            result.structured_artifact = RiskArtifact()
        elif failure == "degraded":
            result.uncertainties = ["模型调用失败，本次降级"]
        elif failure == "missing_evidence":
            result.judgments[0].evidence_ids = ["does-not-exist"]
        else:
            result.artifact_id = "old_artifact"
        return result
    install_service(monkeypatch, build)
    assert check.main(["--experts", "risk_auditor"]) == 2


def test_deterministic_action_can_pass_with_zero_model_calls_and_pending_evidence():
    result = result_for(ExpertId.FITNESS_SCHEDULE)
    assert result.token_usage.llm_calls == 0
    assert result.evidences[0].verification_status == "PENDING"
    assert check.inspect_business(result) == []
    result.structured_artifact.exercise_sessions.clear()
    assert check.inspect_business(result)


def test_mock_shape_cannot_pass_formal_business_even_with_relabelled_id_and_calls():
    result = MockNutritionist().run(check.synthetic_profile(ExpertId.NUTRITIONIST), BlackboardContext())
    result.artifact_id = "nutritionist_single_renamed"
    result.token_usage = TokenUsage(llm_calls=3)
    assert check.inspect_result(result) == []
    assert "模拟产物不能计作正式业务通过" in check.inspect_business(result)


def test_dangling_conflict_reference_and_judgment_identity_are_rejected():
    result = result_for(ExpertId.RISK_AUDITOR)
    result.conflicts = [ConflictSignal(conflict_id="conflict", code="PSEUDOSCIENCE_DETECTED", severity="MEDIUM",
                         raised_by=result.expert_id, description="合成冲突", suggested_resolution="核对依据",
                         evidence_ids=["missing-source"])]
    assert "冲突含无效证据引用" in check.inspect_result(result)
    result.judgments[0].artifact_version = 2
    assert "判断身份或版本不一致" in check.inspect_result(result)
    result.judgments[0].owner = ExpertId.NUTRITIONIST
    assert "判断身份或版本不一致" in check.inspect_result(result)
