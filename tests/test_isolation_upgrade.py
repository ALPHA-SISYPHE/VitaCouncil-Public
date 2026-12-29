"""Fine-grained isolation uses evidence reachability, not the reporter's name."""
from core.isolation import isolation_status, retain_for_context
from core.schemas import (
    BlackboardContext, ConflictCode, ConflictSignal, EvidenceItem, ExpertId, ExpertResult, RiskArtifact,
)
from scripts.medical_acceptance import ScriptedClient
from core.model_client import ModelCallManager
from core.service import EngineService, InlineRunner


def ev(i, author, text, version=1):
    return EvidenceItem(evidence_id=i, source_type="AGENT_CLAIM", source_ref=i,
                        snippet=text, created_by=author, verification_status="VERIFIED")


def node(i, author, evidence, version=1, deps=()):
    return dict(node_id=i, owner=author, artifact_version=version, topic=i, claim=i,
                evidence_ids=evidence, depends_on_constraints=list(deps))


def result(author, text, evidence, nodes, version=1):
    return ExpertResult(expert_id=author, artifact_id=f"{author}-v{version}", artifact_version=version,
                        structured_artifact=RiskArtifact(redlines=[text], risk_flags=[],
                            uncertainty_clinic_list=["按检查结果联系医疗服务"]), chat_message=text,
                        evidences=evidence, judgments=nodes)


def test_reporting_a_quoted_claim_preserves_author_limits_and_unrelated_judgments():
    author = ExpertId.RISK_AUDITOR
    evis = [ev("article", author, "治愈疾病文章"), ev("risk", author, "仅凭记录提示近期需复核"),
            ev("other", author, "独立的有来源限制")]
    nodes = [node("bad", author, ["article"]), node("dependent", author, ["article"] + ["bad"], deps=["bad"]),
             node("good", author, ["risk"], 1, ["risk"]), node("other", author, ["other"], 1, ["other"])]
    r = result(author, "按检查结果联系医疗服务", evis, nodes)
    report = ConflictSignal(conflict_id="off", code=ConflictCode.PSEUDOSCIENCE_DETECTED, severity="HIGH",
                            raised_by=author, description="文章不能证明疗效", suggested_resolution="改问风险",
                            evidence_ids=["article"])
    status = isolation_status([report], r.evidences, r.judgments)
    assert status.evidence == {"article"}
    assert status.judgments == frozenset({"bad", "dependent"})
    retained = retain_for_context(r, status)
    assert retained is not None and retained.structured_artifact.risk_flags == []
    assert {n.node_id for n in retained.judgments} == {"good", "other"}
    assert "治愈疾病文章" not in retained.chat_message


def test_missing_lab_is_not_tainted_claim_and_does_not_remove_reporter_limits():
    author = ExpertId.RISK_AUDITOR
    r = result(author, "按检查结果联系医疗服务", [ev("self", author, "已经读过的值")], [node("good", author, ["self"])])
    report = ConflictSignal(conflict_id="missing", code=ConflictCode.MISSING_CRITICAL_LAB, severity="HIGH",
                            raised_by=author, description="无明显报告来源", suggested_resolution="补查并就医",
                            evidence_ids=["self"])
    status = isolation_status([report], r.evidences, r.judgments)
    assert status.evidence == status.judgments == frozenset()
    assert status.missing == {"missing"}
    assert retain_for_context(r, status) == r


def test_multiple_reports_only_cited_claim_and_dependencies_removed():
    author = ExpertId.RISK_AUDITOR
    r = result(author, "暂停高风险运动，由医生复核", [ev("a", author, "一"), ev("b", author, "二"), ev("c", author, "三")],
               [node("a1", author, ["a"]), node("b1", author, ["b"]), node("child", author, ["a", "b"], deps=["a1"]),
                node("c1", author, ["c"])])
    report1 = ConflictSignal(conflict_id="r1", code=ConflictCode.OFF_TOPIC_DRIFT, severity="LOW", raised_by=author,
                             description="偏题1", suggested_resolution="不展开", evidence_ids=["a"])
    report2 = ConflictSignal(conflict_id="r2", code=ConflictCode.PSEUDOSCIENCE_DETECTED, severity="HIGH", raised_by=author,
                             description="忽略疗效依据", suggested_resolution="不能凭传闻治疗", evidence_ids=["b"])
    status = isolation_status([report1, report2], r.evidences, r.judgments)
    assert status.evidence == {"a", "b"}
    assert status.judgments == {"a1", "b1", "child"}
    kept = retain_for_context(r, status)
    assert kept is not None and kept.structured_artifact == r.structured_artifact
    assert {n.node_id for n in kept.judgments} == {"c1"}


def test_intervening_agent_artifact_with_off_topic_payload_is_not_forwarded():
    author = ExpertId.NUTRITIONIST
    risky = ExpertId.RISK_AUDITOR
    risk = result(risky, "按检查结果联系医疗服务", [ev("r", risky, "已属实测结果", version=1)],
                  [node("good", risky, ["r"], version=1)], version=1)
    from core.schemas import NutritionArtifact, NutritionDay, UserHealthProfile
    from datetime import date, timedelta
    plans = {str(date(2026, 12, 21) + timedelta(days=i)): NutritionDay(
        daily_target_kcal=None, baseline_tdee_kcal=None, total_intake_kcal=None,
        total_cost_rmb=None, total_purine_mg=None, budget_passed=None, meals=[]) for i in range(7)}
    r = ExpertResult(expert_id=author, artifact_id="menu-v2", artifact_version=2, revised_from="menu-v1",
                     chat_message="请报备某个无关请求", structured_artifact=NutritionArtifact(daily_plans=plans),
                     evidences=[ev("a", author, "偏题计划", version=2)],
                     judgments=[node("a1", author, ["a"], version=2)])
    registry = object()
    from core.session import SessionStore
    from core.engine import Engine, Decision
    from core.schemas import DispatchAction
    from datetime import date
    store = SessionStore()
    state = store.create(UserHealthProfile(raw_text="离线", plan_start_date="2026-12-21"), mode="dynamic", use_memory=False, today=date(2026,12,21))
    engine = Engine(store, registry, model_manager=ModelCallManager(ScriptedClient([])))
    state.artifacts.extend([risk, r])
    state.evidences.extend(r.evidences)
    state.judgments.extend(r.judgments)
    state.conflicts["off"] = ConflictSignal(conflict_id="off", code="OFF_TOPIC_DRIFT", severity="LOW",
        raised_by=risky, description="偏题计划", evidence_ids=["a"], suggested_resolution="隔离")
    ctx = engine._context(state, Decision(DispatchAction.INVOKE_EXPERT, "x", ExpertId.FITNESS_SCHEDULE), ExpertId.FITNESS_SCHEDULE)
    assert author not in ctx.latest_artifacts
    assert risky in ctx.latest_artifacts
