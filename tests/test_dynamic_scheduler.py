"""Offline product routing proofs using the registered experts and compiled graph."""
import socket
from unittest.mock import patch

import pytest

from core.schemas import ConflictSignal, UserHealthProfile
from tests.test_v2_team_delivery import FOOD, MOVE, RISK, OfflineClient, _fact, _service


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("offline only")

    monkeypatch.setattr(socket.socket, "connect", deny)


def _run(text, roles, *, primary=None, coupled=False, safety="screened", gap=False, **fields):
    client = OfflineClient()
    scope = dict(roles=roles, primary=primary, coupled=coupled, safety=safety)
    client.facts = [_fact("team_scope", scope, text)] if roles else []
    client.nutrition = ["饮食答疑"]
    client.risk = ["风险答疑"]
    client.fitness = ["作息答疑"]
    service = _service(client)
    registry = service.engine.registry
    graph = service.engine.workflow
    invoke = registry.invoke
    nodes = []

    def run_graph(*args, **kwargs):
        for update in graph.stream(*args, stream_mode="updates", **kwargs):
            nodes.extend(update)

    def respond(*args, **kwargs):
        result = invoke(*args, **kwargs)
        if gap and args[0] == FOOD:
            result.conflicts.append(ConflictSignal(
                conflict_id="lab-gap", raised_by=FOOD, code="MISSING_CRITICAL_LAB",
                severity="HIGH", description="缺少检验结果", suggested_resolution="核对资料范围"))
        return result

    with (patch.object(graph, "invoke", side_effect=run_graph),
          patch.object(registry, "invoke", side_effect=respond) as calls):
        ack = service.start_chat(UserHealthProfile(raw_text=text, **fields))
        trace = service.get_trace(ack.session_id)
    order = [call.args[0] for call in calls.call_args_list]
    assert trace.status == "completed"
    assert order == [step.target_expert for step in trace.dispatch_logs if step.target_expert]
    assert order == [name for name in nodes if name in (RISK, FOOD, MOVE)]
    assert order == [e.payload.expert_id for e in trace.events if e.type == "expert_message"]
    assert nodes.count("verify") == len(order)
    assert nodes[-1] == "finish"
    return order, trace, nodes


@pytest.mark.parametrize("text,roles,expected", [
    ("只想核算一日三餐费用", [FOOD], [FOOD]),
    ("只想调整睡觉和起床时间", [MOVE], [MOVE]),
    ("只需要核对体检指标", [RISK], [RISK]),
    ("先谈作息，再单独讲讲饮食费用", [MOVE, FOOD], [MOVE, FOOD]),
    ("先谈饮食费用，另说作息", [FOOD, MOVE], [FOOD, MOVE]),
    ("请大家综合讨论", [], [RISK, FOOD, MOVE]),
])
def test_registered_product_routes(text, roles, expected):
    order, _, _ = _run(text, roles, primary=expected[0])
    assert order == expected


def test_same_goal_new_lab_gap_changes_live_route():
    text = "只想核算一日三餐费用"
    plain, _, _ = _run(text, [FOOD])
    changed, trace, nodes = _run(text, [FOOD], gap=True)
    assert plain == [FOOD] and changed == [FOOD, RISK]
    assert nodes.index("isolate") < nodes.index(RISK)
    assert next(d for d in trace.dispatch_logs if d.target_expert == RISK).triggered_by_conflicts
    assert any(c.code == "MISSING_CRITICAL_LAB" and c.status != "RESOLVED" for c in trace.conflicts)


@pytest.mark.parametrize("roles", [[MOVE, FOOD], [MOVE]])
def test_explicit_dependency_overrides_primary_and_rejects_unsupported_menu(roles):
    order, trace, _ = _run("请行动专家按新餐单排训练", roles, primary=MOVE, coupled=True)
    assert order == [FOOD]
    assert "餐时依据" in trace.dispatch_logs[-1].reason


@pytest.mark.parametrize("safety", ["unknown", "required"])
def test_missing_safety_basis_cannot_authorize_training(safety):
    order, trace, _ = _run("先排训练，身体情况待确认", [MOVE], primary=MOVE, safety=safety)
    assert order == [RISK]
    assert "安全前提" in trace.dispatch_logs[-1].reason


@pytest.mark.parametrize("meetings,update", [(0, False), (1, False), (2, False), (0, True)])
def test_product_registered_chain_and_interruption(meetings, update):
    from datetime import date

    from core.model_client import ModelCallManager, current_session_id
    from core.service import EngineService, InlineRunner
    from tests.test_v2_dispatch_comparison import ComparisonClient, _profile

    class ProductClient(ComparisonClient):
        def reply(self, messages):
            result = super().reply(messages)
            if isinstance(result, dict) and "facts" in result:
                for fact in result["facts"]:
                    if fact["path"] == "team_scope":
                        fact.update(value=dict(roles=[MOVE, FOOD, RISK], primary=MOVE,
                                               safety="required", coupled=True),
                                    quote="帮我把下周吃和练合在一起排明白")
            return result

    client = ProductClient()
    manager = ModelCallManager(client, extract_profile=True, max_retries=0)
    service = EngineService(model_manager=manager, runner=InlineRunner(), clock=lambda: date(2026, 12, 21))
    registry = service.engine.registry
    invoke = registry.invoke
    reads = []

    def observe(role, profile, context):
        if role == MOVE:
            reads.append(context.latest_artifacts[FOOD].artifact_version)
            if update and len(reads) == 1:
                service.update_condition(current_session_id.get(), "每天预算改为40元", {"daily_budget_rmb": 40})
        return invoke(role, profile, context)

    with patch.object(registry, "invoke", side_effect=observe) as calls:
        trace = service.get_trace(service.start_chat(_profile(meetings)).session_id)
    roles = [item.args[0] for item in calls.call_args_list]
    assert trace.status == "completed" and not client.errors
    assert service.store.get(trace.session_id).entry_profile["team_scope"]["coupled"]
    assert trace.final_plan.meal_plan and trace.final_plan.exercise_and_schedule
    assert roles == [RISK, FOOD, MOVE] + [FOOD, MOVE] * (meetings + int(update))
    assert reads == list(range(1, 2 + meetings + int(update)))
    assert len(trace.conflicts) == meetings and all(c.status == "RESOLVED" for c in trace.conflicts)
    if update:
        change, = trace.condition_changes
        assert change.target_experts == [FOOD]
        assert change.updated_ids and change.preserved_ids
        assert set(change.updated_ids).isdisjoint(trace.final_plan.adopted_judgment_ids)
        assert trace.profile.daily_budget_rmb == 40
        assert change.result_artifact_ids


def test_structured_risk_overrides_screened_intent():
    roles, _, _ = _run("只要训练安排", [MOVE], primary=MOVE, health_flags=["KNEE_INJURY"])
    assert roles == [RISK]


def test_unknown_scope_falls_back_to_team():
    roles, _, _ = _run("一起帮我看看", [MOVE], primary="unknown")
    assert roles == [RISK, FOOD, MOVE]


def test_clarification_preempts_missing_experts_and_resumes():
    from core.mock_service import MockEngineService
    from tests.test_engine import profile

    service = MockEngineService(behaviour={FOOD: "clarify"}, synchronous=True)
    sid = service.start_chat(profile()).session_id
    waiting = service.get_trace(sid)
    assert waiting.status == "waiting_clarification"
    assert [d.target_expert for d in waiting.dispatch_logs if d.target_expert] == [RISK, FOOD]
    service.submit_clarification(sid, skip=True)
    trace = service.get_trace(sid)
    assert trace.status == "completed"
    assert [d.target_expert for d in trace.dispatch_logs if d.target_expert] == [RISK, FOOD, FOOD, MOVE]
    assert sum(event.type == "session_completed" for event in trace.events) == 1


def test_plan_superseded_before_execute_is_not_charged():
    from core.mock_service import MockEngineService
    from tests.test_engine import profile

    service = MockEngineService(synchronous=True)
    begin = service.engine._begin_step
    selected = []

    def interrupt(state, decision):
        selected.append(decision.target)
        if len(selected) == 1:
            service.update_condition(state.session_id, "日预算改为40元", {"daily_budget_rmb": 40})
        return begin(state, decision)

    with patch.object(service.engine, "_begin_step", side_effect=interrupt):
        trace = service.get_trace(service.start_chat(profile()).session_id)
    assert trace.status == "completed"
    assert trace.profile.daily_budget_rmb == 40
    assert selected[1:] == [step.target_expert for step in trace.dispatch_logs if step.target_expert]
    assert service.store.get(trace.session_id).progress.calls == len(selected) - 1


def test_lab_gap_preempts_an_unrelated_outstanding_goal():
    text = "先核算餐费，再单独说说作息"
    roles = [FOOD, MOVE]
    plain, _, _ = _run(text, roles, primary=FOOD)
    changed, trace, _ = _run(text, roles, primary=FOOD, gap=True)
    assert plain == [FOOD, MOVE]
    assert changed == [FOOD, RISK, MOVE]
    assert sum(d.action == "QUARANTINE_AND_REFOCUS" for d in trace.dispatch_logs) == 1
