"""课程调度配对回归。只替换模型回答，LangGraph、三位专家和发布审查都执行正式实现。"""
from collections import Counter
from datetime import date
import socket
from unittest.mock import patch

import pytest

from core.conflict_review import menu_collisions
from core.engine import EngineLimits
from core.model_client import ModelCallManager
from core.schemas import ConditionUpdate, UserHealthProfile
from core.service import EngineService, InlineRunner
from eval.trace_audit import audit_snapshot
from tests.test_engine_alignment import AlignmentClient, START
from tests.test_team_continuity import _trace

RISK, FOOD, MOVE = "risk_auditor", "nutritionist", "fitness_schedule"
ORDER = [RISK, FOOD, MOVE]
RAW = ("血尿酸 495 μmol/L，右膝盖之前跑步落过毛病现在下楼还隐隐作痛。"
       "我每天吃饭最多花 42 块钱，不吃内脏也不吃香菜。23:30 睡 07:30 起。"
       "帮我把下周吃和练合在一起排明白，避开表格里的固定安排。")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("调度对照禁止访问网络")

    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


class ComparisonClient(AlignmentClient):
    """复用同一套工具回答，不给替身提供调度模式、调用上限或干预脚本。"""

    def __init__(self):
        super().__init__(first=True)
        self.extracts = []

    def reply(self, messages):
        result = super().reply(messages)
        if isinstance(result, dict) and "facts" in result:
            self.extracts.append(messages[0]["content"])
            # 日程来自统一表单。主动返回同一条可通过校验的产品分工建议，测试评估口径会忽略它。
            result["facts"] = [fact for fact in result["facts"] if fact["path"] != "fixed_schedule"]
            result["facts"].append(dict(path="team_scope", value=[RISK], quote="血尿酸 495 μmol/L", confidence=1))
        if isinstance(result, dict) and result.get("tool") == "calculate_meal_or_plan":
            # 预算在画像和条件补丁中传递，避免复查时重复写入首轮的固定金额。
            result["arguments"]["constraints"] = []
        return result


def _profile(meetings=0):
    slots = [dict(day_of_week=d, start_time="18:00", end_time="19:30", label="项目例会", is_fixed=True)
             for d in ("Tue", "Thu")[:meetings]]
    return UserHealthProfile(raw_text=RAW, plan_start_date=START, weight_kg=65, fixed_schedule=slots)


def _run(mode, profile, limits, update=None, *, evaluation=True):
    client = ComparisonClient()
    manager = ModelCallManager(client, extract_profile=True, max_retries=0)
    service = EngineService(model_manager=manager, runner=InlineRunner(), limits=limits,
                            clock=lambda: date(2026, 12, 21))
    engine = service.engine
    assert engine.limits == limits
    assert {"entry", "plan", "execute"} <= engine.workflow.get_graph().nodes.keys()
    # 旁路记录真实调用及实际传给专家的条件。两个 wraps 均执行原方法。
    with (patch.object(engine.workflow, "invoke", wraps=engine.workflow.invoke) as graph,
          patch.object(engine.registry, "invoke", wraps=engine.registry.invoke) as experts):
        ack = service.start_chat(profile.model_copy(deep=True), mode=mode, eval_mode=evaluation,
                                 intervention=update.model_copy(deep=True) if update else None)
        trace = _trace(service, ack)
    graph.assert_called_once()
    state = service.store.get(trace.session_id)
    assert state.eval_mode is evaluation and trace.mode == mode and not state.use_memory
    assert len(client.extracts) == 1 and not client.errors
    assert not state.progress.failed and not state.progress.degraded
    calls = [step for step in trace.dispatch_logs if step.target_expert]
    roles = [item.target_expert for item in calls]
    assert roles == [call.args[0] for call in experts.call_args_list] == [a.expert_id for a in trace.artifacts]
    assert [item.result_artifact_id for item in calls] == [a.artifact_id for a in trace.artifacts]
    assert len(calls) == state.progress.calls <= limits.max_expert_calls
    assert max(Counter(roles).values()) <= 1 + limits.max_revisions
    assert trace.round_count <= limits.max_rounds
    assert trace.dispatch_logs[-1].action == "SYNTHESIZE_AND_STOP"
    assert all(record.ok for record in manager.records(trace.session_id))
    # 这组替身每次专家调用都发一次工具指令、一次收尾，加入口抽取一次。
    assert trace.total_token_usage.llm_calls == 1 + 2 * len(calls)
    if evaluation:
        assert "team_scope" not in client.extracts[0] and "team_scope" not in state.entry_profile
        assert all("meal_time_recheck" not in call.args[2].memory_hints for call in experts.call_args_list)
        assert roles[:3] == ORDER
        assert all(step.action == "INVOKE_EXPERT" for step in calls[:3])
        if mode == "round_robin":
            assert roles == (ORDER * (1 + limits.max_revisions))[:len(roles)]
            assert all(step.action == "INVOKE_EXPERT" for step in calls)
    else:
        assert "team_scope" in client.extracts[0] and state.entry_profile["team_scope"]["roles"] == [RISK]
    before = trace.condition_changes[0].before_profile if update else trace.profile
    assert all(call.args[1] == before for call in experts.call_args_list[:3])
    assert all(call.args[1] == trace.profile for call in experts.call_args_list[3:])
    checked = audit_snapshot(trace)
    assert checked["audit"]["passed"], checked["audit"]["failures"]
    return trace, calls, client.extracts[0], checked


def _action_content(trace):
    """证据 ID 随独立会话变化，先逐项反查，再用来源类型比较两组的交付。"""
    plan = trace.final_plan.exercise_and_schedule
    assert plan and plan.exercise_sessions
    evidence = {e.evidence_id: e for e in trace.evidences}
    result = plan.model_dump()
    for row in result["replaced_exercises"]:
        cited = [evidence[key] for key in row.pop("evidence_ids")]
        assert cited and all(e.verification_status == "VERIFIED" for e in cited)
        row["sources"] = [e.source_type for e in cited]
    return result


def _pair(*, meetings=0, update=None, cap=9):
    profile = _profile(meetings)
    limits = EngineLimits(max_expert_calls=cap, max_revisions=3, max_rounds=6)
    dynamic, rotation = [_run(mode, profile, limits, update) for mode in ("dynamic", "round_robin")]
    left, right = dynamic[0], rotation[0]
    assert left.session_id != right.session_id and dynamic[2] == rotation[2]
    assert left.profile == right.profile and left.round_count == right.round_count
    assert len(left.condition_changes) == len(right.condition_changes) == int(update is not None)
    if update:
        assert left.condition_changes[0].before_profile == right.condition_changes[0].before_profile
    if cap == 9:
        assert left.final_plan.meal_plan and left.final_plan.meal_plan == right.final_plan.meal_plan
        assert not menu_collisions(left.final_plan.meal_plan, left.profile)
        assert _action_content(left) == _action_content(right)
        assert not left.final_plan.unresolved_conflicts and not right.final_plan.unresolved_conflicts
    return dynamic, rotation


def test_no_conflict_stops_after_one_pass_even_when_product_would_select_one_expert():
    control, _, _, _ = _run("dynamic", _profile(), EngineLimits(), evaluation=False)
    assert [a.expert_id for a in control.artifacts] == [RISK]
    for trace, steps, _, _ in _pair():
        assert trace.round_count == 1 and not trace.conflicts
        assert len(steps) == 3 and trace.total_token_usage.llm_calls == 7


@pytest.mark.parametrize("meetings", [1, 2])
def test_same_collisions_same_meal_edits_and_full_action_rechecks(meetings):
    dynamic, rotation = _pair(meetings=meetings)
    assert [step.target_expert for step in dynamic[1][3:]] == [FOOD, MOVE] * meetings
    assert [step.action for step in dynamic[1][3:]] == ["REVISE_ARTIFACT", "INCREMENTAL_REPLAN"] * meetings
    assert len(rotation[1]) == 3 + 3 * meetings
    for trace, steps, _, report in (dynamic, rotation):
        assert len(trace.conflicts) == meetings and trace.round_count == meetings + 1
        assert len(report["revisions"]) == meetings
        by_resolution = {c.resolution_artifact_id: c for c in trace.conflicts}
        targets = []
        for revision in report["revisions"]:
            conflict = by_resolution[revision["to_artifact_id"]]
            assert conflict.code == "SCHEDULE_COLLISION" and conflict.status == "RESOLVED"
            dispatch = next(d for d in steps if d.result_artifact_id == revision["to_artifact_id"])
            assert dispatch.target_expert == FOOD and conflict.conflict_id in dispatch.triggered_by_conflicts
            assert revision["compared_meal_count"] == 21 and revision["unchanged_meal_count"] == 20
            edit, = revision["changed_meals"]
            targets.append((edit["date"], edit["meal_index"]))
            assert edit["before"]["start_time"] == "18:30"
            assert edit["after"] == {**edit["before"], "start_time": "17:30", "end_time": "18:00"}
        assert sorted(targets) == [(START, 2), ("2026-12-31", 2)][:meetings]


@pytest.mark.parametrize("text, changes, targets, dynamic_tail, rotation_tail", [
    ("改为 22:30 睡，07:30 起。", {"sleep_window": "22:30-07:30"}, [MOVE], [MOVE], ORDER),
    ("每天餐费改为 30 元。", {"daily_budget_rmb": 30}, [FOOD], [FOOD, MOVE], [RISK, FOOD]),
    ("周四 15:00 到 16:00 开会。", {"fixed_schedule": [
        dict(day_of_week="Thu", start_time="15:00", end_time="16:00", label="例会", is_fixed=True),
    ]}, [FOOD, MOVE], [FOOD, MOVE], ORDER),
])
def test_same_intervention_applied_once_after_three_experts(text, changes, targets, dynamic_tail, rotation_tail):
    update = ConditionUpdate(new_condition_text=text, structured_patch=changes)
    dynamic, rotation = _pair(update=update)
    assert all(step.action == "INCREMENTAL_REPLAN" for step in dynamic[1][3:])
    for (trace, steps, _, report), tail in ((dynamic, dynamic_tail), (rotation, rotation_tail)):
        assert [step.target_expert for step in steps[3:]] == tail
        events = [e.type for e in trace.events if e.type in {"expert_message", "condition_invalidated"}]
        assert events == ["expert_message"] * 3 + ["condition_invalidated"] + ["expert_message"] * len(tail)
        change, = trace.condition_changes
        assert change.new_condition_text == text and change.structured_patch == update.structured_patch
        assert change.target_experts == targets
        assert change.after_profile == trace.profile and change.before_profile != trace.profile
        for field, value in changes.items():
            assert trace.profile.model_dump(mode="json", exclude_none=True)[field] == value
        assert change.updated_ids and change.preserved_ids
        assert set(change.updated_ids).isdisjoint(trace.final_plan.adopted_judgment_ids)
        assert [a.expert_id for a in trace.artifacts if a.artifact_id in change.result_artifact_ids] == targets
        assert all(r["unchanged_meal_count"] == 21 for r in report["revisions"])
        if "sleep_window" in changes:
            assert all(day.sleep_hours_per_day == 9 for day in trace.final_plan.exercise_and_schedule.daily_totals.values())
        if "daily_budget_rmb" in changes:
            assert all(day["budget_rmb"] == 30 and day["budget_passed"] for day in report["nutrition_audit"]["daily"])


def test_same_four_call_limit_stops_without_publishing_unchecked_results():
    dynamic, rotation = _pair(meetings=1, cap=4)
    for trace, steps, _, _ in (dynamic, rotation):
        assert len(steps) == 4 and trace.total_token_usage.llm_calls == 9
        assert trace.final_plan.exercise_and_schedule is None
    assert dynamic[1][-1].action == "REVISE_ARTIFACT" and dynamic[1][-1].target_expert == FOOD
    assert dynamic[0].conflicts[0].status == "RESOLVED" and dynamic[0].final_plan.meal_plan
    assert rotation[1][-1].target_expert == RISK
    assert rotation[0].conflicts[0].status == "UNRESOLVED" and rotation[0].final_plan.meal_plan is None
    assert rotation[0].final_plan.unresolved_conflicts
