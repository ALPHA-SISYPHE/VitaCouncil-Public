"""Independent B architecture regressions; all model calls are synthetic."""
import json
import pytest
from datetime import datetime, timezone

from agents.live_runtime import run_model_tool_loop
from agents.medical_common import model_turn_budget, user_sources
from agents.live_risk import execute_tool, tool_definitions as risk_tool_definitions
from agents import live_nutrition as nutrition
from core.model_client import ChatCompletion, ModelCallManager, install_manager
from core.schemas import (BlackboardContext, ConflictSignal, ExpertId, UserHealthProfile, LatestArtifact,
                          RiskArtifact, ConditionUpdate, ProfilePatch, DispatchEvent)


class Client:
    model = "synthetic"
    def __init__(self, responses):
        self.responses = list(responses); self.messages = []
    def complete(self, messages, *, timeout):
        self.messages.append(json.loads(json.dumps(messages)))
        value = self.responses.pop(0)
        return ChatCompletion(value, 1, 1)


def envelope(name, args=None):
    return json.dumps({"tool": name, "arguments": args or {}})


def tool(name, props=None, required=()):
    return {"name": name, "parameters": {"type": "object", "properties": props or {}, "required": list(required), "additionalProperties": False}}


def test_runtime_reaches_six_to_eight_calls_with_real_eight_budget():
    lookup = tool("lookup", {"count": {"type": "integer"}}, ("count",))
    client = Client([envelope("lookup", {"count": i}) for i in range(8)])
    manager = ModelCallManager(client, max_retries=0)
    with install_manager(manager):
        result = run_model_tool_loop(UserHealthProfile(raw_text="query"), BlackboardContext(), skill="test",
            tools=[lookup], execute=lambda n, a: {"status": "found"}, fallback="fallback", max_calls=8)
    assert len(client.messages) == 8
    assert len(result[1]) == 8


def test_runtime_repeated_read_only_query_closes_after_successful_write():
    write = tool("write", {"value": {"type": "integer"}}, ("value",))
    read = tool("lookup", {"count": {"type": "integer"}}, ("count",))
    responses = [envelope("write", {"value": 1}), envelope("lookup", {"count": 1}),
                 envelope("lookup", {"count": 1}), envelope("lookup", {"count": 1}), envelope("lookup", {"count": 1})]
    client = Client(responses); manager = ModelCallManager(client, max_retries=0)
    with install_manager(manager):
        result = run_model_tool_loop(UserHealthProfile(raw_text="query"), BlackboardContext(), skill="test",
            tools=[write, read], execute=lambda n, a: {"status": "found"}, fallback="fallback", max_calls=8)
    assert len(client.messages) == 5
    assert any("提前收口" in item for item in result[2])


def test_user_sources_include_constraints_and_prefixed_payload():
    profile = UserHealthProfile(raw_text="base", constraints=["2026-12-22 至 2026-12-24｜新增左脚踝扭伤"])
    sources = user_sources(profile)
    assert "新增左脚踝扭伤" in sources and sources[-2].startswith("2026-12-22")


def test_risk_title_is_normalized_before_schema_rejection():
    profile = UserHealthProfile(raw_text="血尿酸 470 μmol/L", age=35)
    args = {"observations": [{"title": "display", "domain": "uric_acid", "quote": "血尿酸 470 μmol/L",
        "subject": "self", "polarity": "present", "timing": "current", "value": 470,
        "unit": "μmol/L", "measurement": "fasting"}]}
    result = execute_tool("validate_health_observations", args, profile)
    assert result["findings"] and result["findings"][0]["flag"] == "HIGH_URIC_ACID"


def test_blood_pressure_unit_is_inferred_from_unique_quote():
    profile = UserHealthProfile(raw_text="血压 148/94 mmHg", age=35)
    args = {"observations": [{"domain": "blood_pressure", "quote": "血压 148/94 mmHg", "subject": "self",
        "polarity": "present", "timing": "current", "systolic": 148, "diastolic": 94, "measurement": "clinic"}]}
    result = execute_tool("validate_health_observations", args, profile)
    assert result["findings"] and result["findings"][0]["flag"] == "HYPERTENSION"


def test_lab_normalization_preserves_public_lab_unit_and_source_path():
    profile = UserHealthProfile(raw_text="血尿酸 470 umol/L", labs=[{"name": "血尿酸", "value": 470, "unit": "umol/L"}], age=35)
    args = {"observations": [{"domain": "uric_acid", "quote": "血尿酸 470 umol/L", "source_path": "labs.0",
        "source_value": {"name": "血尿酸", "value": 470, "unit": "umol/L"}, "subject": "self",
        "polarity": "present", "timing": "current", "value": 470, "unit": "μmol/L", "measurement": "fasting"}]}
    result = execute_tool("validate_health_observations", args, profile)
    assert result["findings"] and result["findings"][0]["observation"]["source_path"] == "labs.0"


def test_post_answer_guard_receives_needs_revision_after_interleaved_lookup():
    write = tool("write", {"status": {"type": "string"}}, ("status",)); read = tool("lookup", {}, ())
    client = Client([envelope("write", {"status": "needs_revision"}), envelope("lookup"), "已完成修改", "仍未完成"])
    manager = ModelCallManager(client, max_retries=0); seen = []
    def execute(name, args):
        seen.append(name); return {"status": "needs_revision"} if name == "write" else {"status": "found"}
    def guard(answer, trace):
        writes = [x for x in trace if x.get("kind") == "tool_call" and x.get("tool") == "write"]
        return "please commit" if writes and writes[-1]["result"]["status"] == "needs_revision" else None
    with install_manager(manager):
        run_model_tool_loop(UserHealthProfile(raw_text="x"), BlackboardContext(), skill="test",
            tools=[write, read], execute=execute, fallback="honest", post_answer_guard=guard, max_calls=4)
    assert any(row.get("role") == "assistant" and row.get("content") == "已完成修改" for row in client.messages[-1])



def test_runtime_guard_keeps_rejected_answer_as_assistant_and_returns_honest_fallback_at_budget_end():
    client = Client(["已完成修改"]); manager = ModelCallManager(client, max_retries=0)
    with install_manager(manager):
        answer, trace, warnings = run_model_tool_loop(
            UserHealthProfile(raw_text="change"), BlackboardContext(), skill="test", tools=[],
            execute=lambda *_: {}, fallback="未能确认修改已落盘", max_calls=1,
            post_answer_guard=lambda *_: "请先落盘")
    assert answer == "未能确认修改已落盘"
    assert any(item.get("kind") == "answer_guard" and item["accepted"] is False for item in trace)
    assert warnings


def test_runtime_read_only_repeats_close_after_prior_successful_artifact():
    read = tool("lookup_items", {"count": {"type": "integer"}}, ("count",))
    prior = LatestArtifact(expert_id="nutritionist", artifact_id="n1", artifact_version=1,
                           structured_artifact=nutrition._empty_artifact(UserHealthProfile(raw_text="prior")))
    from core.schemas import Meal
    next(iter(prior.structured_artifact.daily_plans.values())).meals = [
        Meal(start_time="07:00", end_time="07:30", foods=["rice"], meal_kcal=100, cost_rmb=1)]
    context = BlackboardContext(latest_artifacts={"nutritionist": prior})
    client = Client([envelope("lookup_items", {"count": 1}) for _ in range(8)])
    manager = ModelCallManager(client, max_retries=0)
    with install_manager(manager):
        answer, trace, warnings = run_model_tool_loop(
            UserHealthProfile(raw_text="query"), context, skill="test", tools=[read],
            execute=lambda *_: {"status": "found"}, fallback="prior artifact retained", max_calls=8)
    assert len(client.messages) == 4
    assert len(trace) == 4 and "prior artifact retained" == answer
    assert any("提前收口" in item for item in warnings)


def test_risk_observation_title_passes_actual_runtime_tool_loop():
    from agents.live_runtime import run_model_tool_loop
    profile = UserHealthProfile(raw_text="血尿酸 470 μmol/L", age=35)
    payload = {"observations": [{"title": "display label", "domain": "uric_acid",
        "quote": "血尿酸 470 μmol/L", "subject": "self", "polarity": "present",
        "timing": "current", "value": 470, "unit": "μmol/L", "measurement": "fasting"}]}
    client = Client([envelope("validate_health_observations", payload), "已按报告数值核对"])
    manager = ModelCallManager(client, max_retries=0)
    with install_manager(manager):
        answer, trace, warnings = run_model_tool_loop(
            profile, BlackboardContext(), skill="risk", tools=risk_tool_definitions(),
            execute=lambda name, args: execute_tool(name, args, profile),
            fallback="unverified", expert_id="risk_auditor")
    assert answer == "已按报告数值核对" and not warnings
    assert trace[0]["result"]["findings"][0]["flag"] == "HIGH_URIC_ACID"
    assert "title" not in trace[0]["arguments"]["observations"][0]


def test_boundary_signal_same_domain_missing_lab_is_rejected_after_verified_numeric_observation():
    profile = UserHealthProfile(raw_text="血尿酸 495 μmol/L", age=35)
    observation = {"domain": "uric_acid", "quote": "血尿酸 495 μmol/L", "subject": "self",
        "polarity": "present", "timing": "current", "value": 495, "unit": "μmol/L", "measurement": "fasting"}
    quote = "血尿酸 495 μmol/L"
    args = {"signals": [{"kind": "missing_critical_lab", "domain": "uric_acid", "quote": quote,
        "clinical_basis": "diagnosis_question",
        "follow_up": "带原始检查资料向医生核实"}], "verified_observations": [observation]}
    result = execute_tool("report_boundary_signals", args, profile, verified_domains={"uric_acid"})
    assert result == {"status": "reported", "signals": []}


def test_group_first_turn_exposes_full_week_write_with_empty_or_populated_risk_artifact():
    for risk in (RiskArtifact(), RiskArtifact(risk_flags=["HIGH_URIC_ACID"])):
        context = BlackboardContext(latest_artifacts={"risk_auditor": LatestArtifact(
            expert_id="risk_auditor", artifact_id="risk-v1", artifact_version=1, structured_artifact=risk)})
        assert nutrition.collaboration_mode(context)
        names = {item["name"] for item in nutrition.tool_definitions(context)}
        assert "calculate_meal_or_plan" in names
        assert "apply_scoped_meal_revision" not in names


def test_nutrition_skill_contains_group_assumptions_weekly_scope_and_lock_rule():
    from agents.conversation.skill_loader import load_skill
    skill = load_skill("nutritionist")
    assert "21" in skill and "下周三餐" in skill
    assert 'kind="lock"' in skill and "明确要求" in skill


def test_engine_constraint_replan_revalidates_old_risk_and_new_constraint_through_core_review():
    from datetime import date
    from agents.registry import ExpertRegistry
    from agents.risk_auditor import RiskAuditor
    from agents.mock_experts import MockFitnessSchedule, MockNutritionist
    from core.service import EngineService, InlineRunner
    from core.risk_review import verified_risk

    raw = "我体检血尿酸 470 μmol/L，年龄35岁"
    old = {"domain": "uric_acid", "quote": "血尿酸 470 μmol/L", "subject": "self",
           "polarity": "present", "timing": "current", "value": 470,
           "unit": "μmol/L", "measurement": "fasting"}
    new = {"domain": "ankle", "source_path": "constraints.0",
           "source_value": "新增左脚踝扭伤，当前走路会痛", "subject": "self",
           "polarity": "present", "timing": "current"}
    client = Client([envelope("validate_health_observations", {"observations": [old]}),
                     "已核对当前检验值", envelope("validate_health_observations", {"observations": [old, new]}),
                     "已保留尿酸风险并新增脚踝活动限制"])
    manager = ModelCallManager(client, max_retries=0)
    registry = ExpertRegistry()
    registry.register(RiskAuditor()); registry.register(MockNutritionist()); registry.register(MockFitnessSchedule())
    service = EngineService(registry, runner=InlineRunner(), model_manager=manager,
                            clock=lambda: date(2026, 12, 22))
    started = service.start_chat(
        UserHealthProfile(raw_text=raw, age=35, plan_start_date="2026-12-21"), eval_mode=True,
        intervention=ConditionUpdate(new_condition_text="补充脚踝情况", structured_patch=ProfilePatch(
            constraints=["新增左脚踝扭伤，当前走路会痛"])))
    snapshot = service.wait(started.session_id, timeout=30)
    risk_results = [item for item in snapshot.artifacts if item.expert_id == "risk_auditor"]
    assert len(risk_results) >= 2
    latest = risk_results[-1]
    assert "HIGH_URIC_ACID" in latest.structured_artifact.risk_flags
    assert "ANKLE_SPRAIN" in latest.structured_artifact.risk_flags
    assert "constraints.0" in str(latest.structured_artifact.assessment_metadata["confirmed_findings"])
    assert any("constraints.0" in str(item.source_ref) for item in latest.evidences)
    assert verified_risk(snapshot.profile, latest, frozenset({"constraints"}))


def test_trace_audit_requires_quarantine_dispatch_for_isolation_resolution():
    from test_eval_cases_and_audit import _snapshot
    from eval.trace_audit import audit_snapshot

    snapshot = _snapshot(conflict_code="OFF_TOPIC_DRIFT", conflict_status="RESOLVED", resolution_id=None)
    no_dispatch = audit_snapshot(snapshot)
    assert not no_dispatch["audit"]["passed"]
    q = DispatchEvent(step_index=2, action="QUARANTINE_AND_REFOCUS", reason="isolate and refocus",
                      timestamp="2026-12-19T12:01:00Z", triggered_by_conflicts=["conflict_schedule"])
    with_dispatch = snapshot.model_copy(update={"dispatch_logs": [*snapshot.dispatch_logs, q]})
    checked = audit_snapshot(with_dispatch)
    assert checked["audit"]["passed"], checked["audit"]["failures"]


@pytest.mark.parametrize("risk", [None, RiskArtifact(), RiskArtifact(risk_flags=["HIGH_URIC_ACID"])])
def test_group_first_turn_actually_builds_21_meals_after_guard(risk):
    from core.artifacts import ArtifactSlot, artifact_scope
    p = UserHealthProfile(raw_text="请帮我安排下周三餐", plan_start_date="2026-12-21", daily_budget_rmb=52)
    entries = {} if risk is None else {"risk_auditor": LatestArtifact(
        expert_id="risk_auditor", artifact_id="risk1", artifact_version=1, structured_artifact=risk)}
    context = BlackboardContext(latest_artifacts=entries)
    plan = nutrition._empty_artifact(p)
    meals = [{"date": day, "meal_slot": slot, "scene": "home", "components": [{"food_id": "rice", "grams": 100}]}
             for day in plan.daily_plans for slot in nutrition.SLOTS]
    client = Client(["请先补充偏好", envelope("calculate_meal_or_plan", {
        "scope": "full_week", "meals": meals, "authorization_quote": p.raw_text}),
        "假设：按目录估价，在家烹调。\n\n已列出七天三餐。"])
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(ArtifactSlot("nutritionist", "n1", 1, None)):
        result = nutrition.Nutritionist().run(p, context)
    assert sum(len(day.meals) for day in result.structured_artifact.daily_plans.values()) == 21
    assert len(client.messages) == 3
    assert not result.chat_message.startswith("{")
    assert any(item.get("kind") == "answer_guard" for item in result.structured_artifact.planning_audit["tool_trace"])
    assert "保守假设" in str(client.messages[0])


@pytest.mark.parametrize("status", ["needs_revision", "tool_error", "rejected"])
def test_nutrition_real_guard_tracks_last_write_across_read_query(monkeypatch, status):
    from core.artifacts import ArtifactSlot, artifact_scope
    seen = {}
    def loop(profile, context, **kwargs):
        seen["guard"] = kwargs["post_answer_guard"]
        assert kwargs["post_answer_guard"]("已完成", [
            {"kind": "tool_call", "tool": "calculate_meal_or_plan", "result": {"status": status}},
            {"kind": "tool_call", "tool": "lookup_food_facts", "result": {"status": "found"}}])
        return "尚未完成", [], []
    monkeypatch.setattr(nutrition, "run_model_tool_loop", loop)
    with artifact_scope(ArtifactSlot("nutritionist", "n1", 1, None)):
        nutrition.Nutritionist().run(UserHealthProfile(raw_text="安排一周"), BlackboardContext())
    assert seen


@pytest.mark.parametrize("claim", ["已删掉周三晚餐", "去掉那顿了", "已取消", "不排了", "不算这顿费用了", "已改好了", "挪到八点了"])
def test_nutrition_zero_write_claims_require_structured_intent_or_commit(monkeypatch, claim):
    from test_live_nutrition import collaboration_plan
    from core.artifacts import ArtifactSlot, artifact_scope
    p, plan = collaboration_plan()
    context = BlackboardContext(memory_hints={"conversation_history": []}, latest_artifacts={
        "nutritionist": LatestArtifact(expert_id="nutritionist", artifact_id="n1", artifact_version=1, structured_artifact=plan)})
    def loop(profile, context, **kwargs):
        assert kwargs["post_answer_guard"](claim, [])
        assert kwargs["post_answer_guard"]("说明当前餐单", [{"kind": "tool_call", "tool": "declare_nutrition_intent",
            "result": {"status": "declared", "action": "answer_only"}}]) is None
        return "保留原方案，修改尚未确认", [], []
    monkeypatch.setattr(nutrition, "run_model_tool_loop", loop)
    with artifact_scope(ArtifactSlot("nutritionist", "n2", 2, "n1")):
        nutrition.Nutritionist().run(p, context)


def test_collision_only_exempts_target_lock_for_time_move():
    from test_live_nutrition import collaboration_plan, revision_context, revision_args, revise
    p, plan = collaboration_plan()
    locks = [{"constraint_id": slot, "kind": "lock", "date": "2026-12-21", "meal_slot": slot,
              "food_ids": [], "quote": p.raw_text, "source_index": 0} for slot in ["breakfast", "dinner"]]
    plan.planning_audit["constraint_facts"] = locks
    original = plan.model_dump(mode="json")
    result, revised = revise(p, plan, revision_context(plan))
    assert result["status"] == "revised"
    assert revised.daily_plans["2026-12-21"].meals[0] == plan.daily_plans["2026-12-21"].meals[0]
    assert revised.planning_audit["constraint_facts"] == locks
    assert plan.model_dump(mode="json") == original
    # A budget conflict targeting another locked meal does not authorize lifting its lock.
    context = revision_context(plan, index=0, described_times=("07:30", "08:00"))
    context.active_conflicts[0].code = "BUDGET_EXCEEDED"
    args = {**revision_args(), "meal_index": 0, "expected_start_time": "07:30", "expected_end_time": "08:00",
            "new_start_time": "07:00", "new_end_time": "07:30"}
    with pytest.raises(ValueError, match="locked"):
        revise(p, plan, context, args)


def test_collision_does_not_unlock_food_replacement():
    from test_live_nutrition import collaboration_plan, revision_context, revision_args, revise
    p, plan = collaboration_plan()
    plan.planning_audit["constraint_facts"] = [{"constraint_id": "dinner", "kind": "lock", "date": "2026-12-21",
        "meal_slot": "dinner", "food_ids": [], "quote": p.raw_text, "source_index": 0}]
    with pytest.raises(ValueError, match="locked"):
        revise(p, plan, revision_context(plan), {**revision_args(), "scene": "home", "components": [{"food_id": "rice", "grams": 80}]})


def test_planning_audit_contains_short_provenance_without_raw_text():
    p = UserHealthProfile(raw_text="我不吃牛肉。" + "另外还有很多无关说明。" * 80, plan_start_date="2026-12-21")
    plan = nutrition._empty_artifact(p)
    args = {"scope": "single_meal", "authorization_quote": "我不吃牛肉", "constraints": [
        {"kind": "avoid", "food_ids": ["beef"], "quote": "我不吃牛肉"}],
        "meals": [{"date": "2026-12-21", "meal_slot": "breakfast", "scene": "home", "components": [{"food_id": "rice", "grams": 100}]}]}
    _, result = nutrition.execute_tool("calculate_meal_or_plan", args, p, plan)
    audit = json.dumps(result.planning_audit, ensure_ascii=False)
    assert p.raw_text not in audit and "source_text" not in audit
    assert result.planning_audit["source_reference"]["quote"] == "我不吃牛肉"


@pytest.mark.parametrize("scope", ["nutrition", "exercise", "sleep", "clinical_follow_up", "health_risk"])
def test_boundary_tool_rejects_system_scopes_as_off_topic(scope):
    p = UserHealthProfile(raw_text="请帮我处理这个健康管理请求")
    with pytest.raises(ValueError, match="not off_topic"):
        execute_tool("report_boundary_signals", {"signals": [{"kind": "off_topic", "scope": scope,
                     "quote": p.raw_text}]}, p)


@pytest.mark.parametrize("unit", ["μmol/L", "µmol/L", "umol/L", "微摩尔每升"])
def test_urate_units_are_equivalent_and_unique_quote_unit_is_inferred(unit):
    p = UserHealthProfile(raw_text=f"血尿酸 478 {unit}", age=35)
    checked = execute_tool("validate_health_observations", {"observations": [{"domain": "uric_acid",
        "quote": p.raw_text, "value": 478, "subject": "self", "polarity": "present", "timing": "current"}]}, p)
    assert checked["findings"][0]["flag"] == "HIGH_URIC_ACID"


def test_risk_guard_blocks_no_tool_answer_when_constraints_change():
    from core.artifacts import ArtifactSlot, artifact_scope
    from agents.live_risk import run as risk_run
    from agents.medical_common import input_profile_snapshot
    old = UserHealthProfile(raw_text="血尿酸 478 μmol/L", age=35)
    profile = old.model_copy(update={"constraints": ["左脚踝刚刚扭伤"]})
    previous = RiskArtifact(assessment_metadata={"_b_input_snapshot": input_profile_snapshot(old, "risk_auditor")})
    context = BlackboardContext(latest_artifacts={"risk_auditor": LatestArtifact(
        expert_id="risk_auditor", artifact_id="r1", artifact_version=1, structured_artifact=previous)})
    args = {"observations": [{"domain": "ankle", "quote": profile.constraints[0], "subject": "self",
                             "polarity": "present", "timing": "current"}]}
    client = Client(["旧风险已经清空", envelope("validate_health_observations", args), "已核对新增伤情"])
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(ArtifactSlot("risk_auditor", "r2", 2, "r1")):
        result = risk_run(profile, context)
    assert len(client.messages) == 3
    assert result.structured_artifact.risk_flags == ["ANKLE_SPRAIN"]
    assert result.structured_artifact.assessment_metadata["confirmed_findings"][0]["observation"]["source_path"] == "constraints.0"


def test_prior_risk_is_revalidated_with_tool_trace_for_a_replay():
    from core.artifacts import ArtifactSlot, artifact_scope
    from core.risk_review import verified_risk
    from agents.live_risk import run as risk_run
    old = UserHealthProfile(raw_text="血尿酸 478 μmol/L", age=35)
    old_obs = {"domain": "uric_acid", "quote": old.raw_text, "value": 478, "unit": "μmol/L",
               "subject": "self", "polarity": "present", "timing": "current"}
    client = Client([envelope("validate_health_observations", {"observations": [old_obs]}), "已核对"])
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(ArtifactSlot("risk_auditor", "r1", 1, None)):
        previous = risk_run(old, BlackboardContext())
    profile = old.model_copy(update={"constraints": ["左脚踝刚刚扭伤"]})
    context = BlackboardContext(latest_artifacts={"risk_auditor": LatestArtifact(
        expert_id="risk_auditor", artifact_id="r1", artifact_version=1, structured_artifact=previous.structured_artifact)})
    new_obs = {"domain": "ankle", "quote": profile.constraints[0], "subject": "self", "polarity": "present", "timing": "current"}
    client = Client([envelope("validate_health_observations", {"observations": [new_obs]}), "已核对新旧风险"])
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(ArtifactSlot("risk_auditor", "r2", 2, "r1")):
        result = risk_run(profile, context)
    assert set(result.structured_artifact.risk_flags) == {"HIGH_URIC_ACID", "ANKLE_SPRAIN"}
    assert verified_risk(profile, result, frozenset({"constraints"}))



def test_nutrition_runtime_fixes_budget_after_interleaved_lookup_before_final_answer():
    from core.artifacts import ArtifactSlot, artifact_scope
    p = UserHealthProfile(raw_text="把今天早餐安排在预算内", plan_start_date="2026-12-21", daily_budget_rmb=1)
    def calculation(grams):
        return envelope("calculate_meal_or_plan", {"scope": "single_day", "authorization_quote": p.raw_text,
            "meals": [{"date": "2026-12-21", "meal_slot": slot, "scene": "home",
                       "components": [{"food_id": "rice", "grams": grams}]} for slot in nutrition.SLOTS]})
    client = Client([calculation(300), envelope("lookup_food_facts", {"query": "rice"}),
                     "已经全部改好", calculation(40), "已按工具核算早餐费用。"])
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(ArtifactSlot("nutritionist", "n1", 1, None)):
        result = nutrition.Nutritionist().run(p, BlackboardContext(memory_hints={"conversation_history": []}))
    trace = result.structured_artifact.planning_audit["tool_trace"]
    assert len(client.messages) == 5
    assert trace[0]["result"]["status"] == "needs_revision"
    assert trace[1]["tool"] == "lookup_food_facts"
    assert any(item.get("kind") == "answer_guard" for item in trace)
    assert result.structured_artifact.daily_plans["2026-12-21"].budget_passed is True
    assert "已经全部改好" not in result.chat_message


def test_nutrition_safe_limit_can_finish_without_fabricated_21_meals():
    from core.artifacts import ArtifactSlot, artifact_scope
    p = UserHealthProfile(raw_text="我目前需要先接受临床评估", plan_start_date="2026-12-21")
    client = Client([envelope("explain_planning_limit", {"kind": "clinical_confirmation", "quote": p.raw_text,
                        "reason": "先完成临床评估再确定安全饮食安排"}), "先完成评估，再一起安排餐单。"])
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(ArtifactSlot("nutritionist", "n1", 1, None)):
        result = nutrition.Nutritionist().run(p, BlackboardContext())
    assert not any(day.meals for day in result.structured_artifact.daily_plans.values())
    assert result.structured_artifact.planning_audit["planning_limit"]["kind"] == "clinical_confirmation"
    assert len(client.messages) == 2


@pytest.mark.parametrize("code", ["OFF_TOPIC_DRIFT", "PSEUDOSCIENCE_DETECTED"])
def test_quarantine_resolution_requires_dispatch_for_the_same_conflict(code):
    from test_eval_cases_and_audit import _snapshot
    from eval.trace_audit import audit_snapshot
    snapshot = _snapshot(conflict_code=code, resolution_id=None)
    unrelated = DispatchEvent(step_index=2, action="QUARANTINE_AND_REFOCUS", reason="other",
        timestamp="2026-12-19T12:01:00Z", triggered_by_conflicts=[])
    assert not audit_snapshot(snapshot.model_copy(update={"dispatch_logs": [unrelated]}))["audit"]["passed"]
    matching = unrelated.model_copy(update={"triggered_by_conflicts": [snapshot.conflicts[0].conflict_id]})
    audit = audit_snapshot(snapshot.model_copy(update={"dispatch_logs": [matching]}))["audit"]
    assert audit["passed"], audit["failures"]


def test_quarantine_action_cannot_bypass_schedule_resolution_artifact_requirement():
    from test_eval_cases_and_audit import _snapshot
    from eval.trace_audit import audit_snapshot
    snapshot = _snapshot(resolution_id=None)
    q = DispatchEvent(step_index=2, action="QUARANTINE_AND_REFOCUS", reason="test",
        timestamp="2026-12-19T12:01:00Z", triggered_by_conflicts=[snapshot.conflicts[0].conflict_id])
    checked = audit_snapshot(snapshot.model_copy(update={"dispatch_logs": [q]}))["audit"]
    assert not checked["passed"]
    assert any("resolution_artifact_id" in item for item in checked["failures"])


def test_missing_lab_evidence_is_not_pollution():
    from test_eval_cases_and_audit import _snapshot
    from eval.trace_audit import audit_snapshot
    snapshot = _snapshot(conflict_code="MISSING_CRITICAL_LAB", quarantine=True)
    audit = audit_snapshot(snapshot)["audit"]
    assert audit["passed"], audit["failures"]


def test_condition_replan_can_fill_zero_to_21_meals():
    from test_eval_cases_and_audit import _snapshot
    from eval.trace_audit import audit_snapshot
    snapshot = _snapshot(include_condition_change=True)
    first = snapshot.artifacts[0].model_copy(deep=True)
    for daily in first.structured_artifact.daily_plans.values():
        daily.meals = []
    snapshot = snapshot.model_copy(update={"artifacts": [first, snapshot.artifacts[1]]})
    audit = audit_snapshot(snapshot)["audit"]
    assert audit["passed"], audit["failures"]


@pytest.mark.parametrize("change", [{"value": 479}, {"unit": "mmol/L"}, {"source_value": {"name": "血尿酸", "value": 999, "unit": "umol/L"}}])
def test_unit_normalization_never_repairs_forged_lab_values(change):
    p = UserHealthProfile(raw_text="血尿酸478 umol/L", age=35, labs=[{"name": "血尿酸", "value": 478, "unit": "umol/L"}])
    obs = {"domain": "uric_acid", "source_path": "labs.0", "source_value": p.labs[0].model_dump(mode="json"),
           "subject": "self", "polarity": "present", "timing": "current", "value": 478, "unit": "μmol/L"}
    checked = execute_tool("validate_health_observations", {"observations": [{**obs, **change}]}, p)
    assert not checked["findings"] and checked["rejected"]


def test_ambiguous_units_are_not_guessed():
    p = UserHealthProfile(raw_text="数值478 μmol/L，另一处写 mmol/L", age=35)
    checked = execute_tool("validate_health_observations", {"observations": [{"domain": "uric_acid", "quote": p.raw_text,
        "subject": "self", "polarity": "present", "timing": "current", "value": 478}]}, p)
    assert not checked["findings"]


def test_nutrition_meal_locked_extension_is_restored_in_result_and_audit():
    from test_live_nutrition import collaboration_plan, revision_context, revise
    p, plan = collaboration_plan()
    plan.daily_plans["2026-12-21"].meals[2].locked = True
    outcome, result = revise(p, plan, revision_context(plan))
    assert outcome["status"] == "revised"
    assert result.daily_plans["2026-12-21"].meals[2].locked is True
    assert outcome["changed_meals"][0]["before"]["locked"] is True
    assert outcome["changed_meals"][0]["after"]["locked"] is True
    assert plan.daily_plans["2026-12-21"].meals[2].locked is True



def test_constraint_source_reference_is_explicit_and_full_text_is_preserved():
    from agents.live_risk import _user_source_ref
    from agents.medical_common import quote_is_grounded
    p = UserHealthProfile(raw_text="original", constraints=["2026-12-22 至 2026-12-24｜临时条件"])
    sources = user_sources(p)
    assert quote_is_grounded(p.constraints[0], sources)
    assert quote_is_grounded("临时条件", sources)
    assert _user_source_ref("临时条件", sources, len(sources) - 1, p) == "profile.constraints#0"



def test_replan_without_previous_artifact_requires_current_old_lab_to_be_rechecked():
    from core.artifacts import ArtifactSlot, artifact_scope
    from agents.live_risk import run as risk_run
    from core.risk_review import verified_risk
    p = UserHealthProfile(raw_text="请继续依据报告安排", age=35,
        labs=[{"name": "血尿酸", "value": 478, "unit": "umol/L"}], constraints=["左脚踝新近扭伤"])
    new = {"domain": "ankle", "source_path": "constraints.0", "source_value": p.constraints[0],
           "subject": "self", "polarity": "present", "timing": "current"}
    old = {"domain": "uric_acid", "source_path": "labs.0", "source_value": p.labs[0].model_dump(mode="json"),
           "subject": "self", "polarity": "present", "timing": "current", "value": 478, "unit": "μmol/L"}
    client = Client([envelope("validate_health_observations", {"observations": [new]}), "只检查了新伤情",
                     envelope("validate_health_observations", {"observations": [old, new]}), "新旧风险均已核对"])
    context = BlackboardContext(stale_judgment_ids=["old-risk"])
    with install_manager(ModelCallManager(client, max_retries=0)), artifact_scope(ArtifactSlot("risk_auditor", "r2", 2, "r1")):
        result = risk_run(p, context)
    assert len(client.messages) == 4
    assert set(result.structured_artifact.risk_flags) == {"HIGH_URIC_ACID", "ANKLE_SPRAIN"}
    assert verified_risk(p, result, frozenset({"constraints"}))
