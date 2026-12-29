"""Independent checks using B/C production tools and scripted responses."""
import json
from datetime import date

import pytest

from agents.registry import create_real_registry
from core.action_review import verify_action
from core.model_client import ModelCallManager
from core.risk_review import verified_risk
from core.schemas import BlackboardContext, ConflictSignal, EvidenceItem, JudgmentNode, UserHealthProfile
from core.service import EngineService, InlineRunner
from core.verification import _delivery_recheck
from scripts.medical_acceptance import ScriptedClient, scripted_responses
from tests.test_engine_alignment import START, SECOND, run_case


def service(replies, registry=None):
    return EngineService(registry, runner=InlineRunner(), clock=lambda: date(2026, 12, 21),
                         model_manager=ModelCallManager(ScriptedClient(replies), max_retries=0))


@pytest.mark.parametrize("domain,quote,args", [
    ("ankle", "右脚踝扭伤后还疼", {}),
    ("knee", "右膝下楼还疼", {}),
    ("blood_pressure", "血压148/94 mmHg", dict(systolic=148, diastolic=94, unit="mmHg", measurement="clinic")),
    ("glucose", "空腹血糖6.5 mmol/L", dict(value=6.5, unit="mmol/L", measurement="fasting")),
    ("uric_acid", "上个月体检血尿酸 495 μmol/L", dict(value=495, unit="μmol/L")),
])
def test_rule_and_source_binding(domain, quote, args):
    obs = dict(domain=domain, quote=quote, subject="self", polarity="present", timing="current", **args)
    profile = UserHealthProfile(raw_text="我刚想起来，" + quote + "，请帮忙核对", age=29, plan_start_date=START)
    svc = service([dict(tool="validate_health_observations", arguments=dict(observations=[obs])), "已核对"])
    result = svc.run_single_expert("risk_auditor", profile)
    assert verified_risk(profile, result, frozenset())
    assert not verified_risk(profile.model_copy(update={"raw_text": "其他信息"}), result, frozenset())
    result.structured_artifact.assessment_metadata["tool_trace"][0]["arguments"]["observations"][0]["quote"] = "假引文"
    assert not verified_risk(profile, result, frozenset())


@pytest.mark.parametrize("bad", ["amount", "quote", "cost", "sum", "source", "count", "cleared"])
def test_spoken_budget_rejects_altered_receipt_or_rollup(bad):
    t = run_case(extract_budget=False)
    risk, menu = t.artifacts[:2]
    from core.schemas import LatestArtifact
    current = LatestArtifact(expert_id=risk.expert_id, artifact_id=risk.artifact_id,
                             artifact_version=1, structured_artifact=risk.structured_artifact)
    ctx = BlackboardContext(latest_artifacts={risk.expert_id: current})
    assert _delivery_recheck(t.profile, menu, None, ctx)
    plan = menu.structured_artifact
    audit = plan.planning_audit
    day = plan.daily_plans[START]
    if bad == "amount":
        receipt = audit.pop("constraint_facts")
        assert _delivery_recheck(t.profile, menu, None, ctx)
        assert not _delivery_recheck(t.profile.model_copy(update={"raw_text":"朋友每天预算42元"}), menu, None, ctx)
        audit["constraint_facts"] = receipt
        audit["daily_budget_rmb"] = 420
    elif bad == "quote":
        audit["constraint_facts"][0]["quote"] = "42"
    elif bad == "cost":
        day.meals[0].cost_rmb = 0
    elif bad == "sum":
        day.total_cost_rmb += 1
    elif bad == "source":
        audit["constraint_facts"][0]["source_index"] = 2
    elif bad == "count":
        day.meals.pop()
    changed = frozenset({"daily_budget_rmb"}) if bad == "cleared" else frozenset()
    assert not _delivery_recheck(t.profile, menu, None, ctx, changed)


def test_red_flag_cannot_be_forged_or_reused():
    p = UserHealthProfile(raw_text=SECOND, plan_start_date=START)
    reply = dict(tool="check_exercise_red_flags", arguments=dict(ongoing=True, findings=[
        dict(symptom="dizziness", subject="self", status="current", quote="最近老头晕没劲")]))
    action = service([reply, "停练"]).run_single_expert("fitness_schedule", p)
    support = tuple(e.evidence_id for e in action.evidences if e.source_type in ("LOCAL_DB", "TOOL_CALC"))
    ctx = BlackboardContext()
    check = action.structured_artifact.planning_audit.get("red_flag_check")
    if check:
        assert verify_action(p, ctx, action, support)
        assert not verify_action(p.model_copy(update={"raw_text": "我没有不适"}), ctx, action, support)
        assert not verify_action(p, ctx, action, ())
        check["arguments"]["findings"][0]["subject"] = "family"
    assert not verify_action(p, ctx, action, support)


def test_actual_risk_reporter_keeps_its_verified_findings():
    real = create_real_registry()

    class Reporter:
        def invoke(self, expert_id, profile, context):
            if expert_id != "risk_auditor":
                raise ValueError("only risk in this test")
            result = real.invoke(expert_id, profile, context)
            for name, quote in [("PSEUDOSCIENCE_DETECTED", "未经证实的疗法"), ("OFF_TOPIC_DRIFT", "无关路线")]:
                result.evidences.append(EvidenceItem(evidence_id=name, snippet=quote, source_type="USER_INPUT",
                                                     source_ref="profile.raw_text", created_by=expert_id))
                result.conflicts.append(ConflictSignal(conflict_id="report_"+name, code=name, severity="HIGH",
                    raised_by=expert_id, description=quote, suggested_resolution="隔离", evidence_ids=[name]))
            return result

    svc = service(scripted_responses("risk_auditor"), Reporter())
    p = UserHealthProfile(raw_text="血尿酸470 μmol/L。未经证实的疗法。无关路线。", age=31)
    t = svc.get_trace(svc.start_chat(p, eval_mode=True).session_id)
    assert t.status == "completed"
    assert t.final_plan.risk_redlines and t.final_plan.uncertainty_clinic_list
    assert sum(x.action == "QUARANTINE_AND_REFOCUS" for x in t.dispatch_logs) == 2
    assert all(x not in t.final_plan.summary_markdown for x in ("未经证实的疗法", "无关路线"))
    assert t.final_plan.adopted_judgment_ids


def test_real_boundary_and_numeric_same_turn():
    from tests.test_risk_live import ToolEnvelopeClient, ExpertRegistry, RiskAuditor, MockNutritionist, MockFitnessSchedule
    registry = ExpertRegistry()
    for expert in (RiskAuditor(), MockNutritionist(), MockFitnessSchedule()):
        registry.register(expert)
    raw = "体检血尿酸470 μmol/L；想问个无关的问题。没做过血糖检查。"
    numeric = dict(tool="validate_health_observations", arguments=dict(observations=[dict(
        domain="uric_acid", quote="体检血尿酸470 μmol/L", subject="self", polarity="present",
        timing="current", value=470, unit="μmol/L")]))
    note = "请核对原始检验资料。"
    boundary = dict(tool="report_boundary_signals", arguments=dict(signals=[
        dict(kind="off_topic", quote="无关的问题"),
        dict(kind="missing_critical_lab", quote="没做过血糖检查", follow_up=note)]))
    client = ToolEnvelopeClient(json.dumps(numeric) + json.dumps(boundary), "请核对资料。")
    svc = EngineService(registry, runner=InlineRunner(), model_manager=ModelCallManager(client, max_retries=0))
    p = UserHealthProfile(raw_text=raw, age=31, plan_start_date=START)
    t = svc.get_trace(svc.start_chat(p).session_id)
    assert t.status == "completed" and len(t.conflicts) == 2
    assert t.final_plan.risk_redlines and note in t.final_plan.uncertainty_clinic_list
    adopted = {j.topic for j in t.judgments if j.node_id in t.final_plan.adopted_judgment_ids}
    assert {"uric_acid.assessment", "boundary.missing_critical_lab"} <= adopted
    assert "boundary.off_topic" not in adopted
    risk = t.artifacts[0].model_copy(deep=True)
    assert verified_risk(p, risk, frozenset())
    risk.structured_artifact.uncertainty_clinic_list.append("未获支持的附加建议")
    assert not verified_risk(p, risk, frozenset())
    risk.structured_artifact.uncertainty_clinic_list.pop()
    proof = next(e for e in risk.evidences if e.source_ref.startswith("tool:report_boundary_signals"))
    proof.snippet = "伪造的工具计算"
    assert not verified_risk(p, risk, frozenset())


def test_rollup_proves_only_arithmetic():
    from agents.registry import MockExpertRegistry
    from core.verification import review_candidate
    p = UserHealthProfile(raw_text="请核对预算", daily_budget_rmb=45, plan_start_date=START)
    r = MockExpertRegistry().invoke("nutritionist", p, BlackboardContext())
    check = review_candidate(p, r, ())
    assert not check.support
    assert check.result.judgments[0].status == "DISPUTED"
    assert check.result.judgments[-1].topic == "申报金额复算"
    r.structured_artifact.daily_plans[START].meals[0].cost_rmb += 1
    assert all(j.status == "DISPUTED" for j in review_candidate(p, r, ()).result.judgments)
