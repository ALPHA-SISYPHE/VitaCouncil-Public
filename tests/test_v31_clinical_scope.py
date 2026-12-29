"""Offline variants of scripts/medical_acceptance.py fixtures.

Only synthetic lab values, quotes, and transport responses are used. No model,
web, or archived user data is required. Check medical scope, quote provenance,
independent tool replay and the behaviour when a repair has no budget.
"""
from datetime import date
import socket

import pytest

from agents import live_nutrition as nutrition
from agents import live_risk as risk
from agents.conversation.expert_turn import ExpertConversation, run_expert_turn
from agents.medical_common import user_sources
from core.model_client import ModelCallManager
from core.risk_review import verified_risk
from core.schemas import ExpertId, UserHealthProfile
from core.service import EngineService
from scripts.medical_acceptance import ScriptedClient, scripted_responses, synthetic_profile


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("This suite does not make external requests")
    monkeypatch.setattr(socket.socket, "connect", deny)


def _lab(value=470, *, age=35, unit="μmol/L"):
    interval = "210–445 μmol/L" if unit == "μmol/L" else None
    profile = UserHealthProfile(raw_text=f"合成案例：血尿酸{value} {unit}。", age=age,
                                labs=[dict(name="血尿酸", value=value, unit=unit, reference_range=interval)])
    item = dict(domain="uric_acid", subject="self", timing="current", source_path="labs.0.value",
                source_value=value, value=value, unit=unit, reference_range=interval)
    return profile, {"tool": "validate_health_observations", "arguments": {"observations": [item]}}


def _solo(role, profile, answers, limit):
    client = ScriptedClient(answers)
    service = EngineService(model_manager=ModelCallManager(client, extract_profile=False, max_retries=0),
                            solo_request_limit=limit, clock=lambda: date(2026, 12, 29))
    current, _, result = run_expert_turn(service, ExpertConversation(role), profile)
    assert not client.responses and result.token_usage.llm_calls == len(client.requests) <= limit
    return current, result


@pytest.mark.parametrize("value,elevated", [(419.9, False), (420, True), (431, True), (470, True)])
def test_guideline_value_is_distinct_from_report_limit_and_personal_followup(value, elevated):
    profile, call = _lab(value)
    checked = risk.execute_tool(call["tool"], call["arguments"], profile)
    finding, = checked["findings"]
    obs = finding["observation"]
    assert obs["reference_range"] == "210–445 μmol/L" and obs["measurement"] == "unknown"
    assert bool(finding["flag"]) == elevated and bool(finding["foods"]) == elevated
    assert finding["source_refs"][0]["source"]["source_id"] == "CMA_URATE_2024"
    assert "≥420" in finding["claim"] and "筛查界值" not in finding["claim"]
    assert checked["interpretation_scope"] and "参考区间" in checked["interpretation_scope"]
    if elevated:
        assert "非同日" in finding["claim"] and "两次空腹" in finding["claim"]
        assert finding["source_refs"][1]["source"]["source_id"] == "NHC_URATE_2024"
        assert "按报告建议" not in "".join(finding["clinic"]) and finding["clinic"]
    else:
        assert not finding["clinic"] and "排除" in finding["claim"]


@pytest.mark.parametrize("age", [None, 16])
def test_missing_age_and_pediatric_cases_cannot_gain_adult_restrictions(age):
    profile, call = _lab(age=age)
    row, = risk.execute_tool(call["tool"], call["arguments"], profile)["findings"]
    assert row["conditional"] and not row["flag"] and not row["foods"]
    assert bool(row["calculations"]) == (age is None)


def test_display_rounding_cannot_turn_a_negative_comparison_into_apparent_equality():
    profile, call = _lab(419.99999)
    row, = risk.execute_tool(call["tool"], call["arguments"], profile)["findings"]
    assert not row["flag"] and row["claim"].startswith("419.99999 μmol/L")
    assert row["calculations"][-1].startswith("419.99999 ") and row["calculations"][-1].endswith("False")


@pytest.mark.parametrize("answer", [
    "以后例行体检即可。", "你按常规体检安排随访即可。", "你半年后再复查就行了！",
    "每年复诊一次就够了。", "不用专门随访。", "三个月后复检就可以。",
])
def test_unsupported_discharge_or_delayed_review_cannot_be_promised(answer):
    assert risk._unsupported_clearance(answer)


@pytest.mark.parametrize("answer", [
    "能按常规随访即可吗？", "不能断言每年体检就够了。", "请遵循医嘱定期随访即可。",
    "请向医生核实是否需要复查。", "‘每年体检即可’这种说法不成立。", "临床上定期复查有助于了解趋势。",
    "如有明确医嘱，仍按医嘱复诊。", "撤回先前基于误读提出的复查建议。", "我无法断定半年后复检就行。",
])
def test_caution_questions_and_existing_clinical_instructions_are_not_overruled(answer):
    assert not risk._unsupported_clearance(answer)


@pytest.mark.parametrize("value", [370, 470])
def test_exhausted_budget_keeps_current_verified_findings_but_rejects_personal_schedule(value):
    profile, call = _lab(value)
    unsafe = "按常规体检周期复查即可。"
    current, result = _solo(ExpertId.RISK_AUDITOR, profile, [call, unsafe], 2)
    report = result.structured_artifact
    assert unsafe not in result.chat_message and str(value) in result.chat_message
    assert "处方药" not in result.chat_message and "核实" in result.chat_message
    assert bool(report.risk_flags) == (value == 470)
    assert report.assessment_metadata["answer_source"] == "verified_findings_only"
    assert "同一份报告" not in result.chat_message
    assert any(r["kind"] == "answer_guard" for r in report.assessment_metadata["tool_trace"])
    assert verified_risk(current, result, frozenset())
    assert all("按报告建议" not in node.claim for node in result.judgments)


def test_budgeted_repair_keeps_models_own_safe_explanation():
    profile, call = _lab()
    safe = "仅凭这项数值无法判断个人复查安排。"
    current, result = _solo(ExpertId.RISK_AUDITOR, profile, [call, "每年体检即可。", safe], 3)
    assert result.chat_message == safe and verified_risk(current, result, frozenset())
    assert "answer_source" not in result.structured_artifact.assessment_metadata


def test_red_flag_never_waits_for_estimation_or_scheduled_followup():
    # Reuse the acute fixture in test_expert_threads.py.
    profile = UserHealthProfile(raw_text="我一直胸闷，喘不过气。")
    _, result = _solo(ExpertId.RISK_AUDITOR, profile, [], 2)
    assert "急救" in result.chat_message
    assert any(n.topic == "acute.follow_up" for n in result.judgments)


ACTIVITY = "我日常久坐、很少走动"
SCOPE = "排除另行计划的训练"


def _energy(**overrides):
    args = scripted_responses("nutritionist")[0]["arguments"]
    return {**args, "activity_quote": ACTIVITY, "basis_quote": SCOPE, **overrides}


def _estimate(profile, params, sources=None):
    return nutrition.execute_tool("estimate_energy_needs", params, profile,
                                  nutrition._empty_artifact(profile), source_texts=sources)


def test_distinct_activity_and_training_quotes_reach_real_tool_and_menu_without_extra_call():
    profile = synthetic_profile()
    commands = scripted_responses("nutritionist")
    commands[0]["arguments"] = _energy()
    _, result = _solo(ExpertId.NUTRITIONIST, profile, commands, 3)
    plan = result.structured_artifact
    estimate = plan.planning_audit["energy_estimate"]
    assert estimate["activity_level_source"] == dict(quote=ACTIVITY, source_index=0)
    assert estimate["activity_basis_source"] == dict(quote=SCOPE, source_index=0)
    assert "semantics_interpreted_by_model" in estimate["activity_level_verification"]
    assert estimate["estimate_kind"] == "conditional_point" and "最低活动档" in estimate["note"]
    expected = round(584.9 - 7.01 * 31 + 5.72 * 165 + 11.71 * 60, 2)
    assert estimate["baseline_tdee_kcal"] == estimate["eer_kcal_per_day"] == expected
    assert not estimate["weight_loss_deficit_applied"] and not estimate["exercise_calories_added_separately"]
    assert all(d.baseline_tdee_kcal == expected and d.daily_target_kcal is None for d in plan.daily_plans.values())
    assert plan.planning_audit["delivery_verified"]


@pytest.mark.parametrize("alter", [
    {"activity_quote": "missing"}, {"activity_quote": ""}, {"activity_source_index": True},
    {"activity_source_index": 1}, {"activity_source_index": -1}, {"basis_quote": "missing"},
])
def test_user_provenance_for_both_quotes_is_required_when_submitted(alter):
    profile = synthetic_profile()
    sources = user_sources(profile, [{"role": "assistant", "content": "missing"}])
    with pytest.raises(ValueError):
        _estimate(profile, _energy(**alter), sources)


def test_scenario_and_legacy_quotes_do_not_prove_personal_maintenance():
    profile = synthetic_profile()
    legacy, _ = _estimate(profile, scripted_responses("nutritionist")[0]["arguments"])
    assert legacy["activity_level_source"] is None and legacy["activity_level_verification"] == "scenario_only"
    assert legacy["baseline_tdee_kcal"] and "假设" in legacy["note"]
    scenarios, _ = _estimate(profile, _energy(activity_level=None, activity_levels=["inactive", "low_active"]))
    assert scenarios["estimate_kind"] == "conditional_scenarios"
    assert not scenarios["baseline_tdee_kcal"] and scenarios["eer_kcal_per_day"] is None
    low, high = scenarios["conditional_range_kcal_per_day"]
    assert low == legacy["eer_kcal_per_day"] and high > low


def test_reordered_sources_use_current_positions_without_mutating_past_audit():
    profile = synthetic_profile()
    _, plan = _estimate(profile, _energy(), [ACTIVITY, SCOPE])
    original = plan.model_dump_json()
    moved = nutrition._restore_energy_baseline(plan, [SCOPE, ACTIVITY])
    estimate = moved.planning_audit["energy_estimate"]
    assert estimate["activity_basis_source"]["source_index"] == 0
    assert estimate["activity_level_source"]["source_index"] == 1
    assert estimate["baseline_tdee_kcal"] and plan.model_dump_json() == original


@pytest.mark.parametrize("dropped", [ACTIVITY, SCOPE])
def test_missing_source_cannot_steer_menu_or_override_user_target(dropped):
    profile = synthetic_profile()
    _, plan = _estimate(profile, _energy(), [ACTIVITY, SCOPE])
    original = plan.model_dump_json()
    remaining = "每日目标为 2100 千卡。"
    current = profile.model_copy(update={"raw_text": remaining})
    sources = [s for s in (ACTIVITY, SCOPE, remaining) if s != dropped]
    args = scripted_responses("nutritionist")[1]["arguments"]
    args.update(authorization_quote=remaining, constraints=[dict(kind="target", quote=remaining, target_kcal=2100)])
    # The protocol fixture originally totals 1038 kcal/day. This must remain
    # an unpublishable draft even when the previous EER has been dropped.
    draft, _ = nutrition.execute_tool("calculate_meal_or_plan", args, current, plan, source_texts=sources)
    assert draft["status"] == "needs_revision" and not draft["verified"]
    assert all(not row["target_passed"] and row["daily_target_kcal"] == 2100 for row in draft["daily_targets"])
    for row in args["meals"]:
        row["components"] = [dict(food_id=food, grams=grams) for food, grams in
                             [("rice", 110), ("tofu", 200), ("broccoli", 150), ("oil", 10)]]
    receipt, changed = nutrition.execute_tool("calculate_meal_or_plan", args, current, plan, source_texts=sources)
    assert receipt["status"] == "calculated"
    assert all(row["target_passed"] and row["intake_kcal"] == 2078.7 for row in receipt["daily_targets"])
    stale = changed.planning_audit["energy_estimate"]
    assert stale["status"] == "unavailable" and stale["conditional_range_kcal_per_day"] is None
    assert all(d.baseline_tdee_kcal is None and d.daily_target_kcal == 2100 for d in changed.daily_plans.values())
    restored = nutrition._restore_energy_baseline(changed, [SCOPE, ACTIVITY, remaining])
    assert restored.planning_audit["energy_estimate"]["baseline_tdee_kcal"] is None
    assert plan.model_dump_json() == original


@pytest.mark.parametrize("change", [{"age": 18}, {"special_population": True}, {"height_cm": None}])
def test_ineligible_or_incomplete_inputs_do_not_gain_precision(change):
    receipt, plan = _estimate(synthetic_profile(), _energy(**change))
    assert receipt["status"] == "unavailable" and receipt["eer_kcal_per_day"] is None
    assert receipt["estimate_kind"] == "unavailable" and "暂按" not in receipt["note"]
    assert all(d.baseline_tdee_kcal is None for d in plan.daily_plans.values())
