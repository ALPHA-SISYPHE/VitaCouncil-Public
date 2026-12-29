"""Independent arithmetic and provenance acceptance, without scripted-language claims."""
import copy

from scripts.contract_check import inspect_result
from scripts.medical_acceptance import recalculate_nutrition
from tests.test_medical_experts import _nutrition_result


def test_original_tool_composed_plan_passes_independent_catalog_checks():
    result, _ = _nutrition_result()
    assert inspect_result(result, require_week_plan=True) == []
    assert recalculate_nutrition(result, 50, expected_start="2026-12-29")["passed"]


def test_tampered_cost_energy_and_macro_fail_independent_arithmetic():
    result, _ = _nutrition_result()
    for field in ("total_cost_rmb", "total_intake_kcal", "protein_g"):
        broken = copy.deepcopy(result)
        first = next(iter(broken.structured_artifact.daily_plans.values()))
        if field == "protein_g":
            first.macros_g[field] += 1
        else:
            setattr(first, field, getattr(first, field) + 100)
        assert not recalculate_nutrition(broken, 50, expected_start="2026-12-29")["passed"]


def test_duplicate_slots_or_unknown_food_cannot_pass_catalog_recalculation():
    result, _ = _nutrition_result()
    broken = copy.deepcopy(result)
    day = next(iter(broken.structured_artifact.daily_plans.values()))
    day.meals[1].meal_slot = "breakfast"
    assert inspect_result(broken, require_week_plan=True)
    assert not recalculate_nutrition(broken, 50, expected_start="2026-12-29")["passed"]
    broken = copy.deepcopy(result)
    next(iter(broken.structured_artifact.daily_plans.values())).meals[0].components[0]["food_id"] = "invented-food"
    assert not recalculate_nutrition(broken, 50, expected_start="2026-12-29")["passed"]


def test_arithmetic_acceptance_requires_predeclared_start_date():
    result, _ = _nutrition_result()
    assert not recalculate_nutrition(result, 50)["checks"]["continuous_seven_days"]
    assert not recalculate_nutrition(result, 50, expected_start="2027-01-05")["passed"]


def test_missing_or_wrong_owner_evidence_is_rejected():
    result, _ = _nutrition_result()
    broken = copy.deepcopy(result)
    broken.judgments[0].evidence_ids[0] = "missing_evidence"
    assert inspect_result(broken)
    broken = copy.deepcopy(result)
    from core.schemas import ExpertId
    broken.evidences[0].created_by = ExpertId.RISK_AUDITOR
    assert inspect_result(broken)


def test_external_unknown_meal_cannot_masquerade_as_exact_catalog_arithmetic():
    result, _ = _nutrition_result()
    broken = copy.deepcopy(result)
    meal = next(iter(broken.structured_artifact.daily_plans.values())).meals[0]
    meal.meal_kind = "external"
    meal.components = []
    assert not recalculate_nutrition(broken, 50, expected_start="2026-12-29")["passed"]


def test_successful_transport_alone_does_not_prove_business_completion():
    from core.model_client import ModelCallManager
    from scripts.medical_acceptance import ScriptedClient
    from agents.conversation.dialogue import ConsultationService
    service = ConsultationService(manager=ModelCallManager(ScriptedClient(["我可以提供一般信息。"]), max_retries=0))
    try:
        reply = service.send("nutritionist", "合成的普通咨询")
        assert reply.usage["llm_calls"] == 1
        assert not reply.result.structured_artifact.planning_audit["complete"]
        assert inspect_result(reply.result, require_week_plan=True)
    finally:
        service.close()


def test_live_probe_guard_stops_before_twenty_first_transport():
    import pytest
    from core.model_client import ModelCallError
    from scripts.medical_acceptance import ScriptedClient
    from scripts.verify_live15 import CappedRecordingManager, MAX_CALLS
    client = ScriptedClient(["synthetic response"] * (MAX_CALLS + 1))
    client.model = "ecnu-max"
    manager = CappedRecordingManager(client=client)
    assert manager.max_retries == 0 and manager.timeout == 60
    with manager.activate("synthetic-cap-test"):
        for _ in range(MAX_CALLS):
            manager.call([{"role": "user", "content": "synthetic request"}])
        with pytest.raises(ModelCallError):
            manager.call([{"role": "user", "content": "must never reach transport"}])
    assert manager.cap_reached and len(client.requests) == MAX_CALLS
    assert len(manager.request_records) == MAX_CALLS
    assert all(row["model"] == "ecnu-max" for row in manager.request_records)


def test_private_scenario_loader_preserves_exact_prompts_and_rejects_wrong_shape(tmp_path):
    import json
    import pytest
    from scripts.verify_live15 import load_scenarios
    prompts = ["  合成原话甲  ", "合成更正乙", "合成追问丙"]
    doc = {"sessions": [{"expert_id": expert, "turns": prompts} for expert in ("nutritionist", "risk_auditor")]}
    path = tmp_path / "private.json"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    assert load_scenarios(path)[0]["turns"] == prompts
    doc["sessions"].reverse()
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError):
        load_scenarios(path)


def test_live_probe_forces_max_redacts_secret_and_stops_after_one_failed_transport(monkeypatch, tmp_path):
    import json
    from contextlib import contextmanager
    from core.model_client import ModelCallError
    from scripts.medical_acceptance import ScriptedClient
    from scripts import verify_live15 as probe
    client = ScriptedClient([ModelCallError("private-credential-marker")])
    client.model = "ecnu-max"
    manager = probe.CappedRecordingManager(client=client)

    @contextmanager
    def fake_configuration(key_file):
        monkeypatch.setenv("OPENAI_API_KEY", "private-credential-marker")
        monkeypatch.setenv("OPENAI_BASE_URL", "https://synthetic.invalid/v1")
        monkeypatch.setenv("OPENAI_MODEL", "ecnu-plus")
        yield

    monkeypatch.setattr(probe, "temporary_configuration", fake_configuration)
    monkeypatch.setattr(probe, "CappedRecordingManager", lambda **kwargs: manager)
    output = tmp_path / "record.json"
    sessions = [{"expert_id": expert, "turns": ["synthetic one", "synthetic two", "synthetic three"]}
                for expert in ("nutritionist", "risk_auditor")]
    assert probe.run_probe(output, sessions) == 1
    text = output.read_text(encoding="utf-8")
    record = json.loads(text)
    assert record["configured_model"] == "ecnu-max"
    assert len(client.requests) == len(record["calls"]) == 1
    assert record["calls"][0]["model"] == "ecnu-max"
    assert record["transport_verification_status"] == "failed_or_partial"
    assert len(record["sessions"]) == len(record["sessions"][0]["turns"]) == 1
    assert "private-credential-marker" not in text
