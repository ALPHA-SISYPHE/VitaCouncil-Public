r"""离线演示：独立点名 → 实际撞餐 → 定向改餐 → JSON 读餐与复核。

运行：.\.venv\Scripts\python.exe -m examples.mock_experts_demo
所有餐费和能量均为协议测试样例；这里的顺序编排不代替 A 的正式调度。
"""

from agents.registry import MockExpertRegistry
from core.schemas import (
    BlackboardContext, ConflictCode, ConflictSignal, ExpertId, ExpertResult,
    LatestArtifact, ScheduleSlot, UserHealthProfile,
)


TUESDAY = "2026-12-15"


def handoff(
    *results: ExpertResult, conflicts: list[ConflictSignal] | None = None
) -> BlackboardContext:
    """只传 LatestArtifact 四个公共字段，并模拟 A/C 之间的 JSON 传输。"""
    context = BlackboardContext(
        latest_artifacts={result.expert_id: LatestArtifact(
            expert_id=result.expert_id,
            artifact_id=result.artifact_id,
            artifact_version=result.artifact_version,
            structured_artifact=result.structured_artifact,
        ) for result in results},
        active_conflicts=conflicts or [],
    )
    return BlackboardContext.model_validate_json(context.model_dump_json())


def main() -> None:
    print("【Mock 离线联调】数值仅供协议测试；不调用模型，不提供个人健康建议。")
    profile = UserHealthProfile(
        raw_text="每日预算45元，2026年12月14日起做七天计划；周二19点有组会。",
        plan_start_date="2026-12-14", daily_budget_rmb=45.0,
        fixed_schedule=[ScheduleSlot(
            day_of_week="Tue", start_time="19:00", end_time="20:00",
            label="组会", is_fixed=True,
        )],
    )
    registry = MockExpertRegistry()

    # 每次传空上下文，展示三位专家均可独立点名，不启动其他专家。
    independent = {}
    for expert_id in ExpertId:
        result = registry.invoke(expert_id, profile, BlackboardContext())
        independent[expert_id] = result
        assert result.artifact_version == 1 and result.token_usage.llm_calls == 0
        print(f"独立调用 {expert_id}: v{result.artifact_version}，{type(result.structured_artifact).__name__}")

    first = independent[ExpertId.NUTRITIONIST]
    first_before = first.model_dump_json()
    first_day = first.structured_artifact.daily_plans[TUESDAY]
    assert (first_day.meals[2].start_time, first_day.meals[2].end_time) == ("19:00", "19:30")
    print(f"{TUESDAY} v1 晚餐：19:00–19:30；产物 {first.artifact_id}")

    action = registry.invoke("fitness_schedule", profile, handoff(first))
    collisions = [signal for signal in action.conflicts
                  if signal.code == ConflictCode.SCHEDULE_COLLISION]
    assert len(collisions) == 1
    assert collisions[0].target_artifact_id == first.artifact_id
    print(f"行动专家：{collisions[0].code}，{collisions[0].description}")

    # A 在正式系统中保存前版和开放冲突后再调营养；此处只手工展示同一数据流。
    second = registry.invoke(
        "nutritionist", profile, handoff(first, action, conflicts=collisions),
    )
    assert second.artifact_version == 2 and second.revised_from == first.artifact_id

    # C 的读法：经过 JSON 往返后，按日期取餐次，从同一条目读版本。
    entry = handoff(second).latest_artifacts["nutritionist"]
    tuesday = entry.structured_artifact.daily_plans[TUESDAY]
    dinner = tuesday.meals[2]
    assert set(entry.model_dump()) == {
        "expert_id", "artifact_id", "artifact_version", "structured_artifact",
    }
    assert (dinner.start_time, dinner.end_time) == ("18:00", "18:30")
    assert tuesday.total_intake_kcal == sum(meal.meal_kcal for meal in tuesday.meals) == 2100.0
    assert tuesday.total_cost_rmb == sum(meal.cost_rmb for meal in tuesday.meals) == 45.0
    assert tuesday.budget_passed is True
    assert first.model_dump_json() == first_before
    for day, plan in first.structured_artifact.daily_plans.items():
        if day != TUESDAY:
            assert entry.structured_artifact.daily_plans[day] == plan
    print(f"JSON 读餐：{TUESDAY} v{entry.artifact_version} 晚餐 {dinner.start_time}–{dinner.end_time}")
    print(f"三餐合计：{tuesday.total_intake_kcal:g} kcal，{tuesday.total_cost_rmb:g} 元；预算通过。")
    print(f"修订引用：{second.artifact_id} ← {second.revised_from}；原件与其余六天保持一致。")

    review = registry.invoke("fitness_schedule", profile, handoff(second, action))
    assert not [signal for signal in review.conflicts
                if signal.code == ConflictCode.SCHEDULE_COLLISION]
    assert collisions[0].status == "OPEN"
    assert all(result.token_usage.total_tokens == result.token_usage.llm_calls == 0
               for result in [*independent.values(), action, second, review])
    print("复核通过：新晚餐与组会无重叠；所有模型用量为零。")
    print("原冲突仍由 A 记录和结案；真实专家、正式调度与事件回放待团队联调。")


if __name__ == "__main__":
    main()
