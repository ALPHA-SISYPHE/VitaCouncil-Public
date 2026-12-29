"""用实际风控工具与版本核验，模型只用脚本传输。"""
from __future__ import annotations

import pytest

from agents.live_runtime import CALL_LIMIT_NOTICE
from agents.registry import create_real_registry
from core.engine import Decision, Engine
from core.model_client import ModelCallManager
from core.schemas import DispatchAction, ExpertId, UserHealthProfile
from core.session import SessionStore
from scripts.medical_acceptance import ScriptedClient, scripted_responses

RISK = ExpertId.RISK_AUDITOR


def recheck(mode):
    profile = UserHealthProfile(raw_text="血尿酸470 μmol/L，帮我一起核对下安排。", age=31,
                                plan_start_date="2027-01-05")
    client = ScriptedClient(scripted_responses("risk_auditor") * 2)
    store = SessionStore()
    engine = Engine(store, create_real_registry(), model_manager=ModelCallManager(client, max_retries=0))
    state = store.create(profile, mode=mode, use_memory=False, eval_mode=True)
    state.entry_profile.update(coordinator=True, clinical_review=True)
    choice = Decision(DispatchAction.INVOKE_EXPERT, "查验安全依据", RISK)
    assert engine._begin_step(state, choice)
    initial = engine._invoke(state, RISK, choice)
    assert initial.artifact_support and initial.result
    engine._review_step(state, choice, initial)
    assert state.artifact_support[initial.result.artifact_id]
    assert all(n.status == "ADOPTED" for n in state.judgments)
    assert engine._begin_step(state, choice)
    duplicate = engine._invoke(state, RISK, choice)
    assert duplicate.artifact_support and duplicate.result
    duplicate.result.uncertainties.append(CALL_LIMIT_NOTICE)
    return engine, state, choice, duplicate


@pytest.mark.parametrize("mode", ["dynamic", "round_robin"])
def test_failed_duplicate_revision_cannot_revoke_independently_replayed_risk(mode):
    engine, state, choice, duplicate = recheck(mode)
    before = state.artifacts[0].model_dump_json()
    engine._review_step(state, choice, duplicate)
    assert state.progress.calls == 2 and state.progress.revisions[RISK] == 1
    assert len(state.artifacts) == 1 and state.artifacts[0].model_dump_json() == before
    assert state.dispatch_logs[2].result_artifact_id is None
    assert "未采纳" in state.dispatch_logs[2].outcome
    assert RISK not in state.progress.failed | state.progress.degraded
    assert any(step.action == DispatchAction.VERIFY_CLAIM and "沿用" in step.reason
               and step.result_artifact_id == state.artifacts[0].artifact_id for step in state.dispatch_logs)
    plan = engine._synthesize(state, "核对")
    assert set(plan.adopted_judgment_ids) == {n.node_id for n in state.judgments}
    assert not any("安全前提还没核实" in msg for msg in plan.uncertainty_clinic_list)


@pytest.mark.parametrize("change", ["expired", "missing", "new_profile", "new_question", "disputed",
                                     "new_risk", "replan", "isolated", "corrupt", "earlier_failure",
                                     "missing_new_support", "new_warning", "new_notice", "reassessment"])
def test_no_reuse_across_missing_evidence_new_risk_or_required_review(change):
    engine, state, choice, duplicate = recheck("round_robin")
    first = state.artifacts[0]
    if change == "expired":
        state.invalidated_artifacts.add(first.artifact_id)
    elif change == "missing":
        state.evidences[0].verification_status = "INVALID"
    elif change == "new_profile":
        state.profile_manager.profile = state.profile.model_copy(update={"age": 39})
    elif change == "new_question":
        state.profile_manager.profile = state.profile.model_copy(update={"raw_text": "我又受伤了"})
    elif change == "disputed":
        state.judgments[0].status = "DISPUTED"
    elif change == "new_risk":
        duplicate.result.structured_artifact.redlines.append("新的限制")
    elif change == "replan":
        state.replans[RISK] = []
    elif change == "isolated":
        state.quarantined_evidence.add(first.evidences[0].evidence_id)
    elif change == "corrupt":
        first.structured_artifact.assessment_metadata["tool_trace"][0]["arguments"]["observations"][0]["value"] = 490
    elif change == "earlier_failure":
        state.progress.failed.add(RISK)
    elif change == "missing_new_support":
        duplicate.artifact_support = ()
    elif change == "new_warning":
        duplicate.result.uncertainties.append("仍需核对新出现的身体不适")
    elif change == "new_notice":
        state.entry_profile["requires_safety_review"] = True
    else:
        state.self_immediate_alert = True
    engine._review_step(state, choice, duplicate)
    assert RISK in state.progress.failed | state.progress.degraded
    assert not any("沿用" in row.reason for row in state.dispatch_logs)
    plan = engine._synthesize(state, "核对")
    assert not plan.meal_plan and not plan.exercise_and_schedule
