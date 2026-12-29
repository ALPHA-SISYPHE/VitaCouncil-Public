"""B integration tests: deterministic protocol clients do not claim semantic skill."""
import json
from datetime import date
from pathlib import Path

import pytest

from core.model_client import ModelCallError, ModelCallManager, ModelConfigError, install_manager
from core.schemas import BlackboardContext, ExpertResult, LatestArtifact, UserHealthProfile
from scripts.medical_acceptance import ScriptedClient, recalculate_nutrition, scripted_responses, synthetic_profile


def _run(expert, profile, responses):
    from agents.registry import ExpertRegistry
    from agents.nutritionist import Nutritionist
    from agents.risk_auditor import RiskAuditor
    from core.service import EngineService, InlineRunner
    client = ScriptedClient(responses)
    registry = ExpertRegistry()
    registry.register(Nutritionist() if expert == "nutritionist" else RiskAuditor())
    service = EngineService(registry, runner=InlineRunner(), clock=lambda: date(2026, 12, 29),
                            model_manager=ModelCallManager(client, max_retries=0))
    return service.run_single_expert(expert, profile), client


def _nutrition_result():
    return _run("nutritionist", synthetic_profile(), scripted_responses("nutritionist"))


def test_risk_single_entry_keeps_public_identity_evidence_and_a_ledger():
    result, client = _run("risk_auditor", UserHealthProfile(raw_text="合成案例：血尿酸470 μmol/L。", age=35),
                          scripted_responses("risk_auditor"))
    assert result.artifact_id.startswith("risk_auditor_single_")
    assert result.artifact_version == 1 and result.revised_from is None
    assert result.token_usage.llm_calls == len(client.requests) == 2
    assert result.token_usage.total_tokens == 34
    assert "HIGH_URIC_ACID" in result.structured_artifact.risk_flags
    ids = {item.evidence_id for item in result.evidences}
    assert result.judgments and all(set(item.evidence_ids) <= ids for item in result.judgments)
    assert {item.source_type for item in result.evidences} >= {"USER_INPUT", "LOCAL_DB"}
    assert ExpertResult.model_validate_json(result.model_dump_json()) == result


def test_nutrition_tool_loop_is_independently_recalculated_across_year_boundary():
    result, client = _nutrition_result()
    audit = recalculate_nutrition(result, 50, expected_start="2026-12-29")
    assert audit["passed"], [key for key, passed in audit["checks"].items() if not passed]
    assert len(client.requests) == result.token_usage.llm_calls == 3
    assert result.token_usage.total_tokens == 51
    assert "2027-01-01" in audit["days"]
    expected = round(584.90 - 7.01 * 31 + 5.72 * 165 + 11.71 * 60, 2)
    assert all(day["baseline_kcal"] == expected for day in audit["days"].values())
    assert all(day["target_kcal"] is None for day in audit["days"].values())


def test_nutrition_public_meals_survive_extension_removal_for_c_reader():
    from agents.fitness_schedule import read_daily_plan
    from core.engine import Engine
    result, _ = _nutrition_result()
    restored = ExpertResult.model_validate_json(result.model_dump_json())
    artifact = Engine._without_extensions(restored.structured_artifact)
    assert artifact.model_extra == {}
    board = BlackboardContext(latest_artifacts={"nutritionist": LatestArtifact(
        expert_id=result.expert_id, artifact_id=result.artifact_id, artifact_version=1, structured_artifact=artifact)})
    day, entry = read_daily_plan(BlackboardContext.model_validate_json(board.model_dump_json()), "2026-12-30")
    assert entry.artifact_id == result.artifact_id
    assert len(day.meals) == 3 and day.total_intake_kcal > 0
    assert all(meal.foods for meal in day.meals)
    assert day.total_cost_rmb == round(sum(meal.cost_rmb for meal in day.meals), 2)


def test_natural_answer_does_not_create_a_fabricated_plan():
    result, client = _run("nutritionist", UserHealthProfile(raw_text="合成咨询：介绍一下你可以协助的范围。"), ["可以帮助解释营养资料。"])
    assert result.token_usage.llm_calls == len(client.requests) == 1
    assert not any(day.meals for day in result.structured_artifact.daily_plans.values())
    assert not result.structured_artifact.planning_audit["verified"]


@pytest.mark.parametrize("failure", [ModelConfigError("private-secret"), ModelCallError("private-secret")])
def test_model_failure_returns_redacted_degraded_result(failure):
    result, client = _run("risk_auditor", UserHealthProfile(raw_text="合成咨询"), [failure])
    assert len(client.requests) == 1 and result.uncertainties
    assert "private-secret" not in result.model_dump_json()
    assert not result.structured_artifact.risk_flags


def test_invalid_tool_request_is_repaired_once_and_counted():
    responses = [{"tool": "unregistered", "arguments": {}}, {"tool": "check_red_flags", "arguments": {}}, "已检查有限急症红旗。"]
    result, client = _run("risk_auditor", UserHealthProfile(raw_text="合成普通咨询"), responses)
    assert result.token_usage.llm_calls == len(client.requests) == 3
    trace = result.structured_artifact.assessment_metadata["tool_trace"]
    assert sum(item.get("kind") == "invalid_tool_request" for item in trace) == 1
    assert sum(item.get("kind") == "tool_call" for item in trace) == 1


def test_medical_data_corrupt_reference_fails_independent_validation(tmp_path):
    import runpy
    import shutil
    base = tmp_path / "data" / "medical"
    shutil.copytree(Path(__file__).resolve().parents[1] / "data" / "medical", base)
    doc = json.loads((base / "rules.json").read_text(encoding="utf-8"))
    doc["rules"][0]["source_id"] = "nonexistent-source"
    (base / "rules.json").write_text(json.dumps(doc), encoding="utf-8")
    validator = runpy.run_path(str(Path(__file__).with_name("validate_data.py")))
    with pytest.raises(ValueError, match="不存在"):
        validator["validate_medical"](tmp_path)


@pytest.mark.parametrize("mutation", ["food_value", "negative_weight", "price_reference", "price_anchor"])
def test_nutrition_validator_rejects_corrupted_provenance_or_values(tmp_path, mutation):
    import runpy
    import shutil
    base = tmp_path / "data" / "nutrition"
    shutil.copytree(Path(__file__).resolve().parents[1] / "data" / "nutrition", base)
    file_name = "foods.json" if mutation in {"food_value", "negative_weight"} else "prices.json"
    doc = json.loads((base / file_name).read_text(encoding="utf-8"))
    if mutation == "food_value":
        doc["foods"][0]["nutrients_per_100g"]["energy_kcal"] += 1
    elif mutation == "negative_weight":
        doc["foods"][0]["default_portion_g"] = -1
    elif mutation == "price_reference":
        doc["prices"][0]["reference_quantity"] *= 2
    else:
        doc["prices"][0]["reference_id"] = "yingkou_20260721_02"
    (base / file_name).write_text(json.dumps(doc), encoding="utf-8")
    validator = runpy.run_path(str(Path(__file__).with_name("validate_data.py")))
    with pytest.raises(ValueError):
        validator["validate_nutrition"](tmp_path)


def _future_week_responses():
    from copy import deepcopy
    from datetime import timedelta
    responses = deepcopy(scripted_responses("nutritionist"))
    arguments = responses[1]["arguments"]
    arguments["authorization_quote"] = "请核算从2027-01-05开始的一周三餐"
    for meal in arguments["meals"]:
        meal["date"] = (date.fromisoformat(meal["date"]) + timedelta(days=7)).isoformat()
    return responses


def test_public_engine_keeps_caller_start_date_when_model_requests_another_window():
    profile = synthetic_profile().model_copy(update={"raw_text": "合成案例：请核算从2027-01-05开始的一周三餐。"})
    snapshot = profile.model_dump()
    result, _ = _run("nutritionist", profile, _future_week_responses())
    assert min(result.structured_artifact.daily_plans) == "2026-12-29"
    assert not any(day.meals for day in result.structured_artifact.daily_plans.values())
    trace = result.structured_artifact.planning_audit["tool_trace"]
    assert any(item["result"].get("reason") == "plan_window_mismatch" for item in trace)
    assert profile.model_dump() == snapshot


def test_b_conversation_selects_model_week_and_preserves_it_during_local_revision():
    from agents.conversation.dialogue import ConsultationService
    responses = _future_week_responses() + [
        {"tool": "apply_scoped_meal_revision", "arguments": {
            "date": "2027-01-06", "meal_slot": "lunch", "scene": "home",
            "components": [{"food_id": "tofu", "grams": 200}],
            "authorization_quote": "只替换第二天午餐"}}, "已计算该餐改动。"]
    client = ScriptedClient(responses)
    service = ConsultationService(manager=ModelCallManager(client, max_retries=0), today=date(2026, 12, 29))
    try:
        first = service.send("nutritionist", "合成案例：请核算从2027-01-05开始的一周三餐。")
        assert min(first.result.structured_artifact.daily_plans) == "2027-01-05"
        assert sum(len(day.meals) for day in first.result.structured_artifact.daily_plans.values()) == 21
        old = first.result.structured_artifact.daily_plans["2027-01-05"].model_dump()
        second = service.send("nutritionist", "只替换第二天午餐，其他餐次保持原样。")
        assert min(second.result.structured_artifact.daily_plans) == "2027-01-05"
        assert second.result.structured_artifact.daily_plans["2027-01-05"].model_dump() == old
        assert service.session("nutritionist").profile.plan_start_date == "2026-12-29"
        assert second.result.revised_from == first.result.artifact_id
    finally:
        service.close()


def test_failed_followup_keeps_plan_but_does_not_claim_prior_turn_changes():
    from agents.conversation.dialogue import ConsultationService
    client = ScriptedClient(scripted_responses("nutritionist") + [ModelCallError("synthetic timeout")])
    service = ConsultationService(manager=ModelCallManager(client, max_retries=0), today=date(2026, 12, 29))
    try:
        first = service.send("nutritionist", synthetic_profile().raw_text)
        assert first.result.structured_artifact.planning_audit["changed_meals"]
        before = {key: day.model_dump() for key, day in first.result.structured_artifact.daily_plans.items()}
        second = service.send("nutritionist", "合成的预算后续请求")
        plan = second.result.structured_artifact
        assert {key: day.model_dump() for key, day in plan.daily_plans.items()} == before
        assert plan.planning_audit["changed_meals"] == []
        assert plan.planning_audit["changed_dates"] == []
    finally:
        service.close()
