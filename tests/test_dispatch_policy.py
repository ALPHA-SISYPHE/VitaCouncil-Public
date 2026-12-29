"""3.1 调度独立性。跑真实图和专家或注入待决状态，全部禁用网络。"""

from datetime import date
import socket
from unittest.mock import patch

import pytest

from core.conflict_review import menu_collisions
from core.engine import EngineLimits
from core.model_client import ModelCallManager
from core.scheduler import FOOD, MOVE, RISK
from core.schemas import ConflictSignal, DispatchAction as Action, UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_coordinator import Remote, _receipt, _scope
from tests.test_engine_alignment import facts
from tests.test_team_continuity import _payload
from tests.test_v2_dispatch_comparison import ComparisonClient, RAW, _profile


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("调度独立性验收不应访问网络")

    monkeypatch.setattr(socket.socket, "connect", deny)


class _Delegate(ComparisonClient):
    """协调模型漏派风险核对，且想先让行动专家处理依赖餐时的任务。"""

    def __init__(self, can_move_meal=True):
        super().__init__()
        self.can_move_meal = can_move_meal
        self.boundaries = []

    def reply(self, messages):
        system = messages[0]["content"]
        if "本次一并完成接待" in system:
            self.boundaries.append("entry")
            rows = [r for r in facts(True) if r["path"] != "fixed_schedule"]
            return {"facts": [*rows, _scope(RAW, MOVE, FOOD, coupled=True)]}
        if "对照核对表" in system:
            self.boundaries.append("writer")
            if not self.can_move_meal:
                raise TimeoutError()
            return _receipt("晚饭已提前，可以先从轻松的步行开始。", meals=21, activities=1)
        self.boundaries.append("expert")
        result = super().reply(messages)
        if self.can_move_meal and isinstance(result, dict) and result.get("tool") == "apply_scoped_meal_revision":
            # 产品路径额外检查赶路时间。保留对照用的 18:00 结束会在这里被工具拒绝。
            result["arguments"].update(new_start_time="17:15", new_end_time="17:45")
        return result


def _run(client, cap=9, meetings=1):
    manager = ModelCallManager(client, max_retries=0, extract_profile=True)
    service = EngineService(model_manager=manager, runner=InlineRunner(), coordinator=True,
                            limits=EngineLimits(max_expert_calls=cap), clock=lambda: date(2026, 12, 21))
    registry = service.engine.registry
    with patch.object(registry, "invoke", wraps=registry.invoke) as calls:
        trace = service.get_trace(service.start_chat(_profile(meetings)).session_id)
    state = service.store.get(trace.session_id)
    assert trace.status == "completed" and state.entry_profile["team_scope"]["roles"] == [MOVE, FOOD]
    dispatches = [d for d in trace.dispatch_logs if d.target_expert]
    assert [d.target_expert for d in dispatches] == [call.args[0] for call in calls.call_args_list]
    assert trace.total_token_usage.llm_calls == len(client.boundaries) == len(manager.records(trace.session_id))
    assert state.progress.calls == len(dispatches) <= cap
    return trace, dispatches, [c.args[2] for c in calls.call_args_list]


def test_real_graph_overrules_primary_and_rechecks_exact_meal_without_more_coordination(activity_delivery):
    client = _Delegate()
    trace, steps, contexts = _run(client)
    assert not client.errors
    assert [d.target_expert for d in steps] == [RISK, FOOD, MOVE, FOOD, MOVE]
    assert [s.coordination["adoption"] for s in steps[:3]] == ["added", "reordered", "accepted"]
    assert all(s.coordination["proposed"] == [MOVE, FOOD] for s in steps)
    assert steps[-1].coordination["versions"][FOOD] == 2
    if activity_delivery.with_draft:
        assert client.boundaries == ["entry"] + ["expert"] * 8 + ["writer"]
    else:
        assert client.boundaries == ["entry"] + ["expert"] * 7 + ["writer"]
    assert [a.token_usage.llm_calls for a in trace.artifacts] == [
        2, 2, 2 if activity_delivery.with_draft else 1, 2, 0]
    submitted, = activity_delivery.commits
    assert submitted["committed"] is True and len(submitted["meal_conflicts"]) == 1
    assert trace.artifacts[-1].token_usage.llm_calls == 0  # 确定性工具复核
    first, second = (contexts[i].latest_artifacts[FOOD] for i in (2, 4))
    assert (first.artifact_version, second.artifact_version) == (1, 2)
    conflict, = trace.conflicts
    assert (conflict.raised_by, conflict.target_expert, conflict.status) == (MOVE, FOOD, "RESOLVED")
    assert steps[3].triggered_by_conflicts == [conflict.conflict_id]
    assert steps[3].action == "REVISE_ARTIFACT" and steps[4].action == "INCREMENTAL_REPLAN"
    assert first.artifact_id == conflict.target_artifact_id
    assert second.artifact_id == conflict.resolution_artifact_id
    old, new = first.structured_artifact.daily_plans, second.structured_artifact.daily_plans
    changed = [(day, i) for day, row in old.items() for i, meal in enumerate(row.meals) if meal != new[day].meals[i]]
    assert changed == [(min(old), 2)]
    assert new[min(old)].meals[2].start_time == "17:15"
    assert len(trace.final_plan.exercise_and_schedule.exercise_sessions) == 1
    assert not menu_collisions(trace.final_plan.meal_plan, trace.profile)
    assert trace.final_plan.reply_source == "team_model"


def test_failed_revision_without_progress_is_not_reissued_or_recorded_as_success():
    client = _Delegate(can_move_meal=False)
    trace, steps, _ = _run(client)
    assert client.errors and all(err["result"]["status"] == "tool_error" for err in client.errors)
    assert [s.target_expert for s in steps] == [RISK, FOOD, MOVE, FOOD]
    before, after = [r for r in trace.artifacts if r.expert_id == FOOD]
    assert before.structured_artifact.daily_plans == after.structured_artifact.daily_plans
    conflict, = trace.conflicts
    assert conflict.status == "UNRESOLVED" and not conflict.resolution_artifact_id
    stop = trace.dispatch_logs[-1]
    assert "未变化" in stop.reason and conflict.conflict_id in stop.triggered_by_conflicts
    assert trace.final_plan.reply_source == "checked_summary"
    assert any(getattr(m, "pending_time", None) for d in trace.final_plan.meal_plan.daily_plans.values() for m in d.meals)


def test_two_stalled_meals_do_not_bounce_back_to_the_first_unresolved_slot():
    trace, steps, _ = _run(_Delegate(can_move_meal=False), meetings=2)
    assert len(steps) == 5 and all(s.action == "REVISE_ARTIFACT" for s in steps[3:])
    attempted = [cid for step in steps[3:] for cid in step.triggered_by_conflicts]
    assert len(set(attempted)) == len(trace.conflicts) == 2
    assert set(attempted) == set(trace.dispatch_logs[-1].triggered_by_conflicts)
    assert all(c.status == "UNRESOLVED" for c in trace.conflicts)
    assert sum(bool(getattr(m, "pending_time", None)) for d in trace.final_plan.meal_plan.daily_plans.values()
               for m in d.meals) == 2


def test_cap_stops_even_when_latest_menu_needs_another_check():
    trace, steps, _ = _run(_Delegate(), cap=4)
    assert [s.target_expert for s in steps] == [RISK, FOOD, MOVE, FOOD]
    assert "上限" in trace.dispatch_logs[-1].reason
    assert trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule


def test_read_only_discussion_can_continue_without_making_a_meal_plan():
    client = Remote()
    raw = "我在想吃完饭散个步怎么弄好点，你们俩聊聊注意啥？先别给我排啊"
    client.facts = [_scope(raw, MOVE, FOOD, coupled=True, ask_only=True)]
    client.roles[FOOD] = ["可以选清淡的晚餐。"]
    client.roles[MOVE] = ["散步根据自己的感受量力而行。"]
    client.replies = [_receipt("晚饭清淡些，之后如果舒服再散散步。")]
    trace = client.begin(client.service(), raw)
    assert client.order == ["entry", FOOD, MOVE, "writer"]
    assert trace.final_plan.reply_source == "team_model"
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    for _, request in client.seen[1:-1]:
        assert _payload(request, "这次是团队协作")["ask_only"]
        assert not {"commit_fitness_plan", "calculate_meal_or_plan"}.intersection(
            item["name"] for item in _payload(request, "你可以直接自然回答"))
    assert all("排程" not in s.reason for s in trace.dispatch_logs if s.target_expert)


def _pending(*roles, coupled=False, cap=9, revisions=3):
    service = EngineService(runner=InlineRunner(), coordinator=True,
                            limits=EngineLimits(max_expert_calls=cap, max_revisions=revisions))
    s = service.store.create(UserHealthProfile(raw_text="接着说。"), mode="dynamic", use_memory=False)
    s.entry_profile.update(coordinator=True, interactive=True, team_scope={
        "primary": roles[0], "roles": list(roles), "safety": "screened", "coupled": coupled})
    return service.engine, s


def _conflict(state, key, *, code="BUDGET_EXCEEDED", target=FOOD, level="MEDIUM"):
    state.conflicts[key] = ConflictSignal(conflict_id=key, raised_by=MOVE, code=code, severity=level,
                                          description="合成分歧", suggested_resolution="请核对",
                                          target_expert=target, target_artifact_id=f"{target}_v1")


@pytest.mark.parametrize("extra", [
    {"last_change": {"domains": ["movement", "safety"]}},
    {"requires_safety_review": True, "last_change": {"domains": ["diet"]}},
    {"clinical_review": True},
])
def test_failed_safety_check_cannot_be_overridden_by_earlier_or_later_screened_scope(extra):
    engine, s = _pending(MOVE)
    s.entry_profile.update(extra)
    review = engine._decide(s, s.progress)
    assert review.target == RISK
    assert engine._begin_step(s, review)
    s.progress.failed.add(RISK)
    decision = engine._decide(s, s.progress)
    assert decision.action == "SYNTHESIZE_AND_STOP" and "安全前提" in decision.reason


def test_exhausted_retry_cannot_admit_a_dependent_task():
    engine, s = _pending(MOVE, coupled=True, revisions=0)
    choice = engine._decide(s, s.progress)
    assert choice.target == FOOD and engine._begin_step(s, choice)
    s.progress.failed.add(FOOD)
    s.progress.retry_pending.add(FOOD)
    choice = engine._decide(s, s.progress)
    assert choice.action == "SYNTHESIZE_AND_STOP" and "餐时依据" in choice.reason


def test_consultation_flag_never_bypasses_safety():
    engine, s = _pending(FOOD, MOVE, coupled=True)
    s.entry_profile["team_scope"].update(ask_only=True, safety="unknown")
    assert engine._begin_step(s, engine._decide(s, s.progress))
    assert s.progress.first_attempted == {RISK}
    s.progress.failed.add(RISK)
    assert engine._decide(s, s.progress).action == "SYNTHESIZE_AND_STOP"


@pytest.mark.parametrize("coupled,first", [(True, FOOD), (False, MOVE)])
def test_same_condition_change_obeys_primary_only_for_independent_work(coupled, first):
    engine, s = _pending(MOVE, FOOD, coupled=coupled)
    s.replans = {FOOD: [], MOVE: []}
    s.progress.first_attempted.update(s.replans)
    s.progress.calls = 2
    decision = engine._decide(s, s.progress)
    assert decision.target == first and decision.action == "INCREMENTAL_REPLAN"


def test_joint_replan_recovers_the_real_dependency_even_if_new_proposal_calls_tasks_independent():
    trace, _, _ = _run(_Delegate(), meetings=0)
    engine, s = _pending(MOVE, FOOD, coupled=False)
    s.artifacts.extend(a for a in trace.artifacts if a.expert_id in {FOOD, MOVE})
    s.invalidated_artifacts.update(a.artifact_id for a in s.artifacts)
    s.replans = {MOVE: [], FOOD: []}
    s.progress.first_attempted.update(s.replans)
    s.progress.calls = 2
    assert not s.profile.fixed_schedule
    action = s.artifacts[-1]
    assert action.expert_id == MOVE
    assert any("nutritionist.daily_plans" in n.depends_on_constraints for n in action.judgments)
    decision = engine._decide(s, s.progress)
    assert decision.target == FOOD and decision.action == "INCREMENTAL_REPLAN"
    assert "餐时" in decision.reason and not engine._context(s, decision, FOOD).latest_artifacts
    assert engine._begin_step(s, decision)
    s.progress.failed.add(FOOD)
    stop = engine._decide(s, s.progress)
    assert stop.action == "SYNTHESIZE_AND_STOP" and "餐时依据" in stop.reason
    assert MOVE in s.replans


def test_new_safety_gap_and_existing_risk_review_are_one_dispatch():
    engine, s = _pending(MOVE, RISK)
    s.progress.first_attempted.add(MOVE)
    _conflict(s, "lab", code="MISSING_CRITICAL_LAB", target=RISK, level="HIGH")
    isolate = engine._decide(s, s.progress)
    assert isolate.action == "QUARANTINE_AND_REFOCUS"
    engine._quarantine_conflict(s, isolate.quarantine)
    choice = engine._decide(s, s.progress)
    assert choice.target == RISK and choice.conflicts == ["lab"]
    assert engine._begin_step(s, choice)
    assert engine._decide(s, s.progress).action == "SYNTHESIZE_AND_STOP"
    assert s.conflicts["lab"].status == "OPEN"  # 复核不能凭空补出化验结果


def test_untried_conflict_has_its_own_context_instead_of_repeating_the_first_id():
    engine, s = _pending(FOOD, MOVE)
    s.progress.first_attempted.add(FOOD)
    _conflict(s, "first")
    _conflict(s, "second")
    choice = engine._decide(s, s.progress)
    assert choice.conflicts == ["first"]
    assert engine._begin_step(s, choice)
    next_step = engine._decide(s, s.progress)
    assert next_step.target == FOOD and next_step.conflicts == ["second"]
    context = engine._context(s, next_step, FOOD)
    assert [c.conflict_id for c in context.active_conflicts] == ["second"]


@pytest.mark.parametrize("severity,expected", [("LOW", MOVE), ("HIGH", FOOD)])
def test_last_slot_protects_independent_first_turn_except_for_high_severity(severity, expected):
    engine, s = _pending(MOVE, FOOD, cap=2)
    s.progress.first_attempted.add(FOOD)
    s.progress.calls = 1
    _conflict(s, "unresolved", level=severity)
    assert engine._decide(s, s.progress).target == expected
    assert s.conflicts["unresolved"].status == "OPEN"


def test_high_priority_safety_dispute_precedes_pending_replan():
    engine, s = _pending(FOOD, MOVE, RISK)
    s.progress.first_attempted.update((FOOD, MOVE, RISK))
    s.progress.calls = 3
    s.replans[FOOD] = []
    _conflict(s, "safety", target=RISK, code="INJURY_CONTRAINDICATION", level="HIGH")
    choice = engine._decide(s, s.progress)
    assert choice.target == RISK and choice.conflicts == ["safety"]
    assert choice.action == "REVISE_ARTIFACT"
    assert FOOD in s.replans


def test_exhausted_high_priority_review_keeps_the_dependent_replan_blocked():
    engine, s = _pending(MOVE, RISK, revisions=1)
    s.progress.first_attempted.update((MOVE, RISK))
    s.progress.calls = 3
    s.progress.revisions[RISK] = 1
    s.replans[MOVE] = []
    _conflict(s, "unsafe", target=RISK, code="INJURY_CONTRAINDICATION", level="HIGH")
    choice = engine._decide(s, s.progress)
    assert choice.action == "SYNTHESIZE_AND_STOP" and choice.target is None
    assert choice.conflicts == ["unsafe"] and s.conflicts["unsafe"].status == "OPEN"
    assert MOVE in s.replans and s.progress.calls == 3


def test_unconfirmed_interruption_blocks_previous_replans_and_open_repairs_without_erasing_them():
    engine, s = _pending(FOOD, MOVE)
    s.progress.first_attempted.update([FOOD, MOVE])
    s.progress.calls = 2
    s.replans = {MOVE: [], FOOD: []}
    _conflict(s, "budget")
    s.entry_profile["unclear_change"] = True
    assert not engine._required_roles(s)
    hold = engine._decide(s, s.progress)
    assert hold.action == "SYNTHESIZE_AND_STOP" and hold.conflicts == ["budget"]
    assert s.conflicts["budget"].status == "OPEN" and set(s.replans) == {FOOD, MOVE}
    s.entry_profile["requires_safety_review"] = True
    assert engine._decide(s, s.progress).target == RISK


def test_quarantined_meal_cannot_satisfy_dependency_even_with_valid_price_evidence():
    client = _Delegate()
    trace, _, _ = _run(client)
    menu = next(r for r in trace.artifacts if r.expert_id == FOOD)
    engine, s = _pending(MOVE, FOOD, coupled=True)
    s.progress.first_attempted.add(FOOD)
    s.artifacts.append(menu)
    s.evidences.extend(menu.evidences)
    s.artifact_support[menu.artifact_id] = [e.evidence_id for e in menu.evidences
                                           if e.source_type == "TOOL_CALC" and e.verification_status == "VERIFIED"]
    assert engine._decide(s, s.progress).target == MOVE
    # 一个独立于费用证据的隔离判断使整个餐单不再允许送到行动专家的黑板。
    item = next(d.meals[0].foods[0] for d in menu.structured_artifact.daily_plans.values() if d.meals)
    s.conflicts["noise"] = ConflictSignal(conflict_id="noise", raised_by=FOOD, code="OFF_TOPIC_DRIFT",
                                          severity="LOW", description=item, suggested_resolution="隔离")
    engine._quarantine_conflict(s, s.conflicts["noise"])
    assert engine._has_verified_support(s, s.artifact_support[menu.artifact_id])
    decision = engine._decide(s, s.progress)
    assert decision.action == "SYNTHESIZE_AND_STOP" and "餐时依据" in decision.reason
