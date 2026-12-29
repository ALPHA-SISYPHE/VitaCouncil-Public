"""群聊运行中移时，只用离线工具夹具和脚本式回执。"""
import pytest

from core.schemas import BlackboardContext, ConflictSignal, ExpertId, LatestArtifact
from tests.test_v2_meal_period import MARKER, START, _offline, calculate, command, invoke, n, profile

FOOD = ExpertId.NUTRITIONIST
TOOL = "apply_scoped_meal_revision"
CHANGE = "移时授权夹具"
ARGS = dict(date=START, meal_slot="dinner", start_time="16:45", end_time="17:15",
            authorization_quote=CHANGE)


@pytest.fixture
def draft():
    p = profile(2)
    _, plan = calculate(p, command())
    p.constraints = ["保留条件", CHANGE]
    original = LatestArtifact(expert_id=FOOD, artifact_id="menu-v1", artifact_version=1, structured_artifact=plan)
    ctx = BlackboardContext(round_index=2, latest_artifacts={FOOD: original}, memory_hints={
        "team_assignment": {"coordinator": "VitaCouncil", "latest_user_change": CHANGE},
        "meal_time_edit": {"artifact_id": original.artifact_id, "date": START, "meal_slot": "dinner"}})
    return p, ctx, plan


def test_draft_time_edit_uses_actual_change_and_preserves_every_other_field(draft):
    p, ctx, plan = draft
    before = plan.model_copy(deep=True)
    tool, = n.tool_definitions(ctx)
    assert tool["name"] == TOOL and set(tool["parameters"]["properties"]) == set(ARGS) | {"source_index"}
    result, _ = invoke(p, [dict(tool=TOOL, arguments=ARGS), "原餐食保留。"], ctx, 2)
    menu = result.structured_artifact
    assert plan == before
    meal = before.daily_plans[START].meals[-1]
    meal.start_time, meal.end_time = "16:45", "17:15"
    assert menu.daily_plans == before.daily_plans
    assert menu.planning_audit["source_reference"] == {"quote": CHANGE, "source_index": 2}
    assert menu.planning_audit["turn_outcome"] == "revised"
    assert len(menu.planning_audit["changed_meals"]) == 1
    assert "16:45" in result.chat_message


@pytest.mark.parametrize("extra", [
    {"date": "2027-01-02"}, {"meal_slot": "lunch"}, {"components": []}, {"constraints": []},
    {"scene": "home"}, {"source_index": 0}, {"authorization_quote": MARKER},
    {"start_time": "12:05", "end_time": "12:15"},
])
def test_direct_tool_cannot_bypass_scope_or_overlap(draft, extra):
    p, ctx, plan = draft
    before = plan.model_copy(deep=True)
    with pytest.raises(ValueError):
        n.execute_tool(TOOL, ARGS | extra, p, plan, blackboard_context=ctx)
    assert plan == before


@pytest.mark.parametrize("mode", ["authorized", "stale", "ask_only", "review_only", "alert", "no_source", "open"])
def test_whole_plan_never_writable_and_existing_protocols_win(draft, mode, monkeypatch):
    p, ctx, plan = draft
    if mode == "stale":
        ctx.memory_hints["meal_time_edit"]["artifact_id"] = "other"
    elif mode in ("ask_only", "review_only"):
        ctx.memory_hints["team_assignment"][mode] = True
    elif mode == "alert":
        monkeypatch.setattr(n, "safety_alerts", lambda *args: ["阻断"])
    elif mode == "no_source":
        p.constraints = []
    elif mode == "open":
        ctx.active_conflicts = [ConflictSignal(conflict_id="c", code="SCHEDULE_COLLISION", severity="HIGH",
            raised_by="engine", description="冲突夹具", suggested_resolution="核对原餐",
            target_expert=FOOD, target_artifact_id="menu-v1")]
        schema = next(t["parameters"] for t in n.tool_definitions(ctx) if t["name"] == TOOL)
        assert "conflict_ids" in schema["required"]
    assert "calculate_meal_or_plan" not in {t["name"] for t in n.tool_definitions(ctx)}
    with pytest.raises(ValueError):
        n.execute_tool("calculate_meal_or_plan", command(), p, plan, blackboard_context=ctx)
    if mode != "authorized":
        with pytest.raises(ValueError):
            n.execute_tool(TOOL, ARGS, p, plan, blackboard_context=ctx)


@pytest.mark.parametrize("calls", [[], [dict(tool=TOOL, arguments=ARGS | {"authorization_quote": MARKER})]])
def test_missing_or_failed_write_cannot_claim_success(draft, calls):
    p, ctx, plan = draft
    result, _ = invoke(p, [*calls, "已经移时。"], ctx, 2)
    assert result.structured_artifact.daily_plans == plan.daily_plans
    assert result.structured_artifact.planning_audit["turn_outcome"] == "rejected"
    assert "已经移时" not in result.chat_message
