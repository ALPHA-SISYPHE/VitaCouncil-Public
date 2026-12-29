"""条件重算可能同时消除多处撞餐。只替换模型指令，实际工具、调度、复核和发布照常执行。"""

from datetime import date
import socket

import pytest

from core.conflict_identity import identify_meal_collision
from core.engine import EngineLimits, EXPERT_ORDER
from core.model_client import ModelCallManager
from core.scheduler import Decision
from core.schemas import ConditionUpdate, ConflictSignal, DispatchAction, UserHealthProfile
from core.service import EngineService, InlineRunner
from eval.trace_audit import audit_snapshot
from tests.test_course_coordination import _CoupledPlanning, FOOD, MOVE, _profile
from tests.test_team_continuity import _payload
from tools.meal_revision import locator


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("冲突复核回归禁止联网")

    monkeypatch.setattr(socket.socket, "connect", deny)


class _ShiftedDinners(_CoupledPlanning):
    def __init__(self, *, short_gap):
        super().__init__(FOOD, True, True, False)
        self.short_gap = short_gap
        self.menu_calls = 0
        self.revisions = []

    def reply(self, messages):
        response = super().reply(messages)
        if not isinstance(response, dict):
            return response
        if response.get("tool") == "calculate_meal_or_plan":
            self.menu_calls += 1
            if self.menu_calls == 2:
                # 重算保留 19 餐，另两餐同样提前。反例故意少留一分钟。
                for meal in response["arguments"]["meals"]:
                    weekday = date.fromisoformat(meal["date"]).weekday()
                    if meal["meal_slot"] == "dinner" and weekday in (1, 3):
                        if self.short_gap and weekday == 3:
                            meal.update(start_time="18:21", end_time="18:51")
                        else:
                            meal.update(start_time="18:20", end_time="18:50")
        if response.get("tool") == "apply_scoped_meal_revision":
            # 只信当次发给营养师的机器定位。若它还是旧时间，工具会拒收。
            report, = _payload(messages, "协作上下文")["active_conflicts"]
            self.revisions.append(report)
            profile = UserHealthProfile.model_validate(_payload(messages, "调用方提供"))
            _, _, start, end, _ = locator(ConflictSignal.model_validate(report), profile)
            response["arguments"].update(expected_start_time=start, expected_end_time=end,
                                         new_start_time="18:10", new_end_time="18:40")
        return response


def _run(mode, *, short_gap=False, cap=9):
    client = _ShiftedDinners(short_gap=short_gap)
    profile = _profile(2)
    for slot in profile.fixed_schedule:
        slot.start_time, slot.end_time = "19:00", "21:00"
    change = ConditionUpdate(new_condition_text="改成每天饭钱三十，早点儿睡，十点半睡到早上七点半。",
                             structured_patch=dict(daily_budget_rmb=30, sleep_window="22:30-07:30"))
    service = EngineService(runner=InlineRunner(), clock=lambda: date(2026, 12, 21), coordinator=True,
                            course_coordinator=True, limits=EngineLimits(max_expert_calls=cap),
                            model_manager=ModelCallManager(client, extract_profile=True, max_retries=0))
    ack = service.start_chat(profile, mode=mode, eval_mode=True, intervention=change)
    trace = service.get_trace(ack.session_id)
    assert trace.status == "completed" and client.menu_calls == 2
    assert not client.errors
    assert audit_snapshot(trace)["audit"]["passed"]
    steps = [d for d in trace.dispatch_logs if d.target_expert]
    assert [s.target_expert for s in steps[:3]] == list(EXPERT_ORDER)
    if mode == "round_robin":
        assert [s.target_expert for s in steps] == (list(EXPERT_ORDER) * 3)[:len(steps)]
    menus = [a for a in trace.artifacts if a.expert_id == FOOD]
    assert len(trace.condition_changes) == 1
    assert menus[1].artifact_id in trace.condition_changes[0].result_artifact_ids
    assert len(trace.conflicts) == 2
    assert all(c.target_artifact_id == menus[0].artifact_id for c in trace.conflicts)
    assert all(c.timing_issue["short_min"] == 10 for c in trace.conflicts)
    return trace, client, steps, menus


@pytest.mark.parametrize("mode", ["dynamic", "round_robin"])
def test_one_condition_replan_can_resolve_two_conflicts_without_a_redundant_edit(mode):
    trace, client, steps, menus = _run(mode)
    old, new = menus
    assert not client.revisions and new.revised_from == old.artifact_id
    assert len(steps) == (5 if mode == "dynamic" else 6)
    first, second = trace.conflicts
    replan = next(d for d in steps if d.result_artifact_id == new.artifact_id)
    # 不能把额外复核写进原派单，或把修订工具的权限扩大到两个餐位。
    assert replan.triggered_by_conflicts == [first.conflict_id]
    for conflict in (first, second):
        assert conflict.status == "RESOLVED" and conflict.resolved_by == "engine"
        assert conflict.resolution_artifact_id == new.artifact_id
        assert any(d.action == "VERIFY_CLAIM" and d.triggered_by_conflicts == [conflict.conflict_id]
                   and d.result_artifact_id == new.artifact_id for d in trace.dispatch_logs)
    assert not trace.final_plan.unresolved_conflicts
    assert trace.final_plan.meal_plan and trace.final_plan.exercise_and_schedule.exercise_sessions


@pytest.mark.parametrize("mode, cap", [("dynamic", 5), ("round_robin", 6)])
def test_replan_one_minute_short_keeps_the_other_conflict_open_at_the_cap(mode, cap):
    trace, client, _, menus = _run(mode, short_gap=True, cap=cap)
    assert len(menus) == 2 and not client.revisions
    first, second = trace.conflicts
    assert first.status == "RESOLVED" and first.resolution_artifact_id == menus[1].artifact_id
    assert second.status == "UNRESOLVED" and not second.resolution_artifact_id
    assert trace.final_plan.unresolved_conflicts == [second]
    assert not trace.final_plan.meal_plan


@pytest.mark.parametrize("mode", ["dynamic", "round_robin"])
def test_one_minute_short_uses_current_version_when_asking_for_another_edit(mode):
    trace, client, steps, menus = _run(mode, short_gap=True)
    old, intermediate, final = menus
    first, second = trace.conflicts
    assert first.resolution_artifact_id == intermediate.artifact_id
    assert second.status == "RESOLVED" and second.resolution_artifact_id == final.artifact_id
    assert final.revised_from == intermediate.artifact_id
    assert [s.triggered_by_conflicts for s in steps if s.result_artifact_id == final.artifact_id] == [
        [second.conflict_id]]
    report, = client.revisions
    assert report["target_artifact_id"] == intermediate.artifact_id
    assert report["timing_issue"]["short_min"] == 1
    observation, = [c for a in trace.artifacts if a.expert_id == MOVE for c in a.conflicts
                    if c.target_artifact_id == intermediate.artifact_id and c.conflict_id == second.conflict_id]
    assert report["evidence_ids"] == observation.evidence_ids != second.evidence_ids
    day, index, left, right, _ = locator(second, trace.profile)
    assert (left, right) == ("18:30", "19:00") and second.target_artifact_id == old.artifact_id
    old_days, new_days = intermediate.structured_artifact.daily_plans, final.structured_artifact.daily_plans
    assert [(d, i) for d, row in old_days.items() for i, meal in enumerate(row.meals)
            if meal != new_days[d].meals[i]] == [(day, index)]
    assert trace.final_plan.meal_plan.daily_plans[day].meals[index].start_time == "18:10"


def _before_review():
    """从实际离线图还原重算后的登记点，此时行动教练尚未复查新餐单。"""
    trace, client, steps, (old, new) = _run("dynamic")
    service = EngineService(runner=InlineRunner(), model_manager=ModelCallManager(client, max_retries=0))
    state = service.store.create(trace.profile, mode=trace.mode, use_memory=False, eval_mode=True)
    state.artifacts = trace.artifacts[:trace.artifacts.index(new) + 1]
    state.evidences = [e for a in state.artifacts for e in a.evidences]
    evidence = {e.evidence_id: e for e in state.evidences}
    state.artifact_support = {a.artifact_id: tuple(e.evidence_id for e in a.evidences) for a in (old, new)}
    state.condition_changes = trace.condition_changes
    state.condition_changes[0].result_artifact_ids.clear()
    state.replans[FOOD] = [0]
    state.invalidated_artifacts.add(old.artifact_id)
    for report in trace.conflicts:
        identity = identify_meal_collision(report, old, evidence, trace.profile)
        assert identity is not None
        state.meal_collisions[report.conflict_id] = identity
        state.conflicts[report.conflict_id] = report.model_copy(update={
            "status": "OPEN", "resolved_by": None, "resolved_at": None, "resolution_artifact_id": None})
    step = next(s for s in steps if s.result_artifact_id == new.artifact_id)
    decision = Decision(step.action, step.reason, FOOD, conflicts=list(step.triggered_by_conflicts))
    return service.engine, state, new, decision


@pytest.mark.parametrize("change", ["broken_chain", "missing_catalog", "quarantine", "locked", "changed_slot",
                                    "quarantine_both",
                                    "only_one_edit", "no_change", "invalidated"])
def test_additional_review_requires_a_supported_replan_of_the_same_unlocked_meal(change):
    engine, state, new, decision = _before_review()
    first, second = state.conflicts.values()
    day, index = state.meal_collisions[second.conflict_id].meal
    meal = new.structured_artifact.daily_plans[day].meals[index]
    if change == "broken_chain":
        new.revised_from = "unrelated"
    elif change == "missing_catalog":
        state.artifact_support[new.artifact_id] = ()
    elif change in ("quarantine", "quarantine_both"):
        state.quarantined_evidence.add(second.evidence_ids[0])
        if change == "quarantine_both":
            state.quarantined_evidence.add(first.evidence_ids[0])
    elif change == "locked":
        meal.locked = True
    elif change == "changed_slot":
        meal.meal_slot = "breakfast"
    elif change == "only_one_edit":
        decision.action = DispatchAction.REVISE_ARTIFACT
    elif change == "no_change":
        state.replans.clear()
    elif change == "invalidated":
        state.invalidated_artifacts.add(new.artifact_id)
    engine._resolve_from_revision(state, new, decision, [], audited_budget=True)
    assert decision.conflicts == [first.conflict_id]
    assert state.conflicts[second.conflict_id].status == "OPEN"
    assert state.conflicts[second.conflict_id].resolution_artifact_id is None
    if change in ("broken_chain", "missing_catalog", "quarantine_both", "invalidated"):
        assert state.conflicts[first.conflict_id].status == "OPEN"


def test_recheck_without_new_observation_uses_original_transition_and_does_not_invent_new_evidence():
    engine, state, new, decision = _before_review()
    _, second = state.conflicts.values()
    day, index = state.meal_collisions[second.conflict_id].meal
    meal = new.structured_artifact.daily_plans[day].meals[index]
    meal.start_time, meal.end_time = "18:21", "18:51"
    engine._resolve_from_revision(state, new, decision, [], audited_budget=True)
    revise = Decision(DispatchAction.REVISE_ARTIFACT, "核对剩余餐位", FOOD, conflicts=[second.conflict_id])
    projected, = engine._context(state, revise, FOOD).active_conflicts
    assert locator(projected, state.profile)[2:4] == ("18:21", "18:51")
    assert projected.timing_issue["short_min"] == 1
    assert projected.evidence_ids == second.evidence_ids and "引擎按原报告复核" in projected.description
    assert state.conflicts[second.conflict_id] == second and second.timing_issue["short_min"] == 10
    state.quarantined_evidence.add(second.evidence_ids[0])
    assert not engine._context(state, revise, FOOD).active_conflicts
