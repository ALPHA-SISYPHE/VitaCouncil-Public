"""C 模块：12/14 行动专家继承、按日读餐与模拟回放验证。

全部离线运行，不调用模型、不读取密钥；产物编号与事件由 A 的引擎封装提供。
"""

from __future__ import annotations

from agents.fitness_schedule import (
    FitnessScheduleExpert, latest_nutrition, load_exercise_library, read_daily_plan,
)
from agents.registry import ExpertRegistry, MockExpertRegistry
from core.artifacts import ArtifactSlot, artifact_scope, canonical_result
from core.mock_service import MockEngineService
from core.schemas import (
    BlackboardContext, ConflictCode, ExpertId, ExpertResult, HealthFlag, LatestArtifact,
    NutritionArtifact, RiskArtifact, ScheduleSlot, TokenUsage, UserHealthProfile,
)
from core.service import EngineService, InlineRunner


TUESDAY = "2026-12-15"
WEEK = {f"2026-12-{day}" for day in range(14, 21)}


def profile(**overrides) -> UserHealthProfile:
    data = dict(
        raw_text="每日预算45元，2026年12月14日起做七天计划；周二19点有组会。",
        plan_start_date="2026-12-14",
        daily_budget_rmb=45.0,
        fixed_schedule=[ScheduleSlot(
            day_of_week="Tue", start_time="19:00", end_time="20:00",
            label="组会", is_fixed=True,
        )],
    )
    data.update(overrides)
    return UserHealthProfile(**data)


def handoff(*results: ExpertResult, conflicts=None):
    """只传 LatestArtifact 的四个公共字段，并模拟一次 JSON 传输。"""
    context = BlackboardContext(
        latest_artifacts={result.expert_id: LatestArtifact(
            expert_id=result.expert_id,
            artifact_id=result.artifact_id,
            artifact_version=result.artifact_version,
            structured_artifact=result.structured_artifact,
        ) for result in results},
        active_conflicts=conflicts or [],
    )
    return context.model_validate_json(context.model_dump_json())


def run_real_expert(profile: UserHealthProfile, context: BlackboardContext) -> ExpertResult:
    """直接给真实专家分配一次产物身份，便于传入指定的上游上下文。"""
    with artifact_scope(ArtifactSlot(ExpertId.FITNESS_SCHEDULE, "test_fitness_v1", 1, None)):
        return FitnessScheduleExpert(use_live_loop=False).run(profile, context)


def shift_clock(clock: str, minutes: int) -> str:
    total = int(clock[:2]) * 60 + int(clock[3:]) + minutes
    return f"{total // 60:02d}:{total % 60:02d}"


def clock_minutes(clock: str) -> int:
    return int(clock[:2]) * 60 + int(clock[3:])


def overlaps(a_start: str, a_end: str, b_start: str, b_end: str) -> bool:
    return clock_minutes(a_start) < clock_minutes(b_end) and clock_minutes(b_start) < clock_minutes(a_end)


def risk_context(*movements: str) -> BlackboardContext:
    """构造只含风控动作限制的共享上下文，不调用模型或 Mock。"""
    return BlackboardContext(latest_artifacts={
        ExpertId.RISK_AUDITOR: LatestArtifact(
            expert_id=ExpertId.RISK_AUDITOR,
            artifact_id="risk_test_v1",
            artifact_version=1,
            structured_artifact=RiskArtifact(
                risk_flags=[],
                redlines=[],
                contraindicated_foods=[],
                contraindicated_movements=list(movements),
                uncertainty_clinic_list=[],
            ),
        )
    })


def nutrition_context(menu, day: str, meal_index: int, start: str, end: str,
                      *, artifact_id: str | None = None, version: int | None = None):
    """复制 Mock 餐单并替换一餐时段，保持其他餐次和日期不变。"""
    plans = {
        key: plan.model_copy(deep=True)
        for key, plan in menu.structured_artifact.daily_plans.items()
    }
    plan = plans[day]
    meals = [
        meal.model_copy(update={"start_time": start, "end_time": end})
        if index == meal_index else meal
        for index, meal in enumerate(plan.meals)
    ]
    plans[day] = plan.model_copy(update={"meals": meals})
    return BlackboardContext(latest_artifacts={
        ExpertId.NUTRITIONIST: LatestArtifact(
            expert_id=ExpertId.NUTRITIONIST,
            artifact_id=artifact_id or menu.artifact_id,
            artifact_version=version if version is not None else menu.artifact_version,
            structured_artifact=NutritionArtifact(daily_plans=plans),
        )
    })


def action_profile(**overrides):
    data = dict(
        raw_text="膝伤，2026年12月14日起做七天计划；周二19点有组会；睡眠23:00-07:00。",
        plan_start_date="2026-12-14",
        health_flags=[HealthFlag.KNEE_INJURY],
        weight_kg=60.0,
        sleep_window="23:00-07:00",
        fixed_schedule=[ScheduleSlot(
            day_of_week="Tue", start_time="19:00", end_time="20:00",
            label="组会", is_fixed=True,
        )],
    )
    data.update(overrides)
    return UserHealthProfile(**data)


def test_fitness_expert_single_call_through_engine():
    registry = ExpertRegistry()
    registry.register(FitnessScheduleExpert(use_live_loop=False))
    service = EngineService(registry, runner=InlineRunner())

    result = service.run_single_expert("fitness_schedule", profile())

    assert result.expert_id == ExpertId.FITNESS_SCHEDULE
    assert result.artifact_version == 1 and result.revised_from is None
    assert set(result.structured_artifact.daily_totals) == WEEK
    assert result.token_usage.total_tokens == result.token_usage.llm_calls == 0
    assert any("未提供营养师餐单" in note for note in result.uncertainties)
    first_day = result.structured_artifact.daily_totals["2026-12-14"]
    assert first_day.estimated_exercise_kcal_per_day is None
    assert first_day.total_tdee_kcal is None
    assert any("未提供体重" in note for note in result.uncertainties)
    assert any("未提供睡眠窗口" in note for note in result.uncertainties)
    assert "未提供餐单，餐时未核对。" in result.chat_message
    assert any("未提供餐单和基线消耗" in note for note in result.uncertainties)
    assert "餐后限制因未提供餐单未核对" in result.judgments[0].claim
    assert "餐后 1 小时" not in result.judgments[0].claim


def test_read_full_week_and_normal_vs_revised_day():
    registry = MockExpertRegistry()
    first = registry.invoke("nutritionist", profile(), BlackboardContext())
    first_before = first.model_dump_json()
    first_context = handoff(first)

    entry = latest_nutrition(first_context)
    assert entry is not None and entry.artifact_version == 1
    assert set(entry.structured_artifact.daily_plans) == WEEK
    normal = read_daily_plan(first_context, "2026-12-14")[0]
    tuesday_v1, _ = read_daily_plan(first_context, TUESDAY)
    assert normal is not None and len(normal.meals) == 3
    assert (tuesday_v1.meals[2].start_time, tuesday_v1.meals[2].end_time) == ("19:00", "19:30")

    action = registry.invoke("fitness_schedule", profile(), first_context)
    collisions = [item for item in action.conflicts
                  if item.code == ConflictCode.SCHEDULE_COLLISION]
    assert len(collisions) == 1
    assert collisions[0].target_expert == ExpertId.NUTRITIONIST
    assert collisions[0].target_artifact_id == first.artifact_id

    second = registry.invoke(
        "nutritionist", profile(), handoff(first, action, conflicts=collisions),
    )
    second_context = handoff(second)
    entry_v2 = latest_nutrition(second_context)
    tuesday_v2, source = read_daily_plan(second_context, TUESDAY)

    assert entry_v2 is not None and entry_v2.artifact_version == 2
    assert second.revised_from == first.artifact_id
    assert source is entry_v2
    assert (tuesday_v2.meals[2].start_time, tuesday_v2.meals[2].end_time) == ("18:00", "18:30")
    assert tuesday_v2.total_intake_kcal == 2100.0
    assert tuesday_v2.total_cost_rmb == 45.0
    assert first.model_dump_json() == first_before
    for day, plan in first.structured_artifact.daily_plans.items():
        if day != TUESDAY:
            assert second.structured_artifact.daily_plans[day] == plan

    review = registry.invoke("fitness_schedule", profile(), handoff(second, action))
    assert not [item for item in review.conflicts
                if item.code == ConflictCode.SCHEDULE_COLLISION]


def test_mock_engine_single_call_and_late_join_replay():
    service = MockEngineService(synchronous=True)
    single = service.run_single_expert("fitness_schedule", profile())
    assert single.expert_id == ExpertId.FITNESS_SCHEDULE
    assert single.artifact_id.startswith("fitness_schedule_single_")
    assert single.artifact_version == 1 and single.revised_from is None

    session_id = service.start_chat(profile()).session_id
    done = service.wait(session_id, timeout=5)
    assert done.status == "completed" and done.final_plan is not None

    full = service.get_trace(session_id)
    full_ids = [event.event_id for event in full.events]
    assert full_ids == list(range(1, len(full_ids) + 1))

    from_start, ended = service.read_events(session_id, 0)
    assert ended is True
    assert [event.event_id for event in from_start] == full_ids

    cursor = 4
    tail, ended_after = service.read_events(session_id, cursor)
    assert ended_after is True
    tail_ids = [event.event_id for event in tail]
    assert tail_ids == list(range(cursor + 1, len(full_ids) + 1))
    assert [event.event_id for event in from_start][:cursor] + tail_ids == full_ids
    assert service.read_events(session_id, len(full_ids)) == ([], True)

    partial = service.get_trace(session_id, after_event_id=cursor)
    assert all(event.event_id > cursor for event in partial.events)
    assert [event.event_id for event in partial.events] == tail_ids
    assert partial.status == "completed" and partial.final_plan is not None


def test_real_fitness_expert_independent_knee_meeting_sleep():
    registry = ExpertRegistry()
    registry.register(FitnessScheduleExpert(use_live_loop=False))
    service = EngineService(registry, runner=InlineRunner())
    p = action_profile()

    result = service.run_single_expert("fitness_schedule", p)
    artifact = result.structured_artifact

    assert set(artifact.daily_totals) == WEEK
    assert len(artifact.exercise_sessions) == 4
    assert all(item.end_day_of_week is None for item in artifact.exercise_sessions)
    assert all(day.sleep_hours_per_day == 8.0 and day.sleep_guard_passed is True
               for day in artifact.daily_totals.values())
    first_day = artifact.daily_totals["2026-12-14"]
    assert first_day.estimated_exercise_kcal_per_day > 0
    assert first_day.total_tdee_kcal is None

    library = load_exercise_library()
    banned = {item["name"] for item in library["exercises"] if not item["knee_safe"]}
    assert not {session.label for session in artifact.exercise_sessions} & banned
    assert any(item.original == "跑步" and item.replacement == "快走"
               for item in artifact.replaced_exercises)
    assert all(item.evidence_ids for item in artifact.replaced_exercises)
    assert any(item.source_type == "TOOL_CALC" for item in result.evidences)
    assert result.judgments and result.judgments[0].evidence_ids
    assert "本周累计计划运动消耗" in result.chat_message
    assert "平均每日约" in result.chat_message
    assert "每日计划运动消耗" not in result.chat_message
    assert "给出替代依据" in result.chat_message
    assert "项替代" not in result.chat_message
    assert "未提供餐单，餐时未核对。" in result.chat_message
    assert any("未提供餐单和基线消耗" in note for note in result.uncertainties)
    assert "餐后限制因未提供餐单未核对" in result.judgments[0].claim
    assert "餐后 1 小时" not in result.judgments[0].claim

    meeting = p.fixed_schedule[0]
    for session in artifact.exercise_sessions:
        if session.day_of_week == meeting.day_of_week:
            assert not (session.start_time < meeting.end_time
                        and meeting.start_time < session.end_time)

    sleep_slots = [slot for slot in artifact.weekly_schedule_slots if slot.label == "睡眠"]
    assert len(sleep_slots) == 7
    sunday = next(slot for slot in sleep_slots if slot.day_of_week == "Sun")
    assert (sunday.start_time, sunday.end_time, sunday.end_day_of_week) == (
        "23:00", "07:00", "Mon"
    )


def test_real_fitness_expert_reads_menu_and_merges_baseline():
    menu = MockExpertRegistry().invoke("nutritionist", profile(), BlackboardContext())
    baseline = 2300.0
    plans = {
        day: plan.model_copy(update={"baseline_tdee_kcal": baseline})
        for day, plan in menu.structured_artifact.daily_plans.items()
    }
    context = BlackboardContext(latest_artifacts={
        ExpertId.NUTRITIONIST: LatestArtifact(
            expert_id=ExpertId.NUTRITIONIST,
            artifact_id=menu.artifact_id,
            artifact_version=menu.artifact_version,
            structured_artifact=NutritionArtifact(daily_plans=plans),
        )
    })
    result = run_real_expert(action_profile(), context)
    artifact = result.structured_artifact

    collisions = [item for item in result.conflicts
                  if item.code == ConflictCode.SCHEDULE_COLLISION
                  and item.target_expert == ExpertId.NUTRITIONIST]
    assert len(collisions) == 1
    collision = collisions[0]
    assert collision.target_artifact_id == menu.artifact_id
    assert TUESDAY in collision.description and "19:00" in collision.description
    assert f"v{menu.artifact_version}" in collision.description
    assert f"v{menu.artifact_version}" in result.chat_message
    assert "餐后 1 小时" in result.judgments[0].claim
    assert "未提供餐单未核对" not in result.judgments[0].claim

    monday = "2026-12-14"
    plan = plans[monday]
    totals = artifact.daily_totals[monday]
    # 60 kg：(MET-1)×3.5×60/200×分钟。快走 3.5/30min → 78.8，四次合计 415.8。
    assert [item.exercise_kcal for item in artifact.exercise_sessions] == [
        78.8, 100.8, 126.0, 110.2,
    ]
    assert totals.estimated_exercise_kcal_per_day == 78.8
    assert totals.total_tdee_kcal == 2378.8
    assert totals.total_tdee_kcal == (
        plan.baseline_tdee_kcal + totals.estimated_exercise_kcal_per_day
    )
    assert artifact.daily_totals["2026-12-15"].total_tdee_kcal == baseline
    assert any("1 MET" in note and "基线 + 额外消耗" in note for note in result.uncertainties)
    for session in artifact.exercise_sessions:
        if session.day_of_week != "Mon":
            continue
        for meal in plan.meals:
            guard_end = shift_clock(meal.end_time, 60)
            assert not (session.start_time < guard_end
                        and meal.start_time < session.end_time)


def test_real_fitness_expert_avoids_day_specific_training_and_internship():
    p = action_profile(fixed_schedule=[
        ScheduleSlot(day_of_week="Wed", start_time="09:00", end_time="18:00",
                     label="培训", is_fixed=True),
        ScheduleSlot(day_of_week="Fri", start_time="10:00", end_time="18:00",
                     label="实习", is_fixed=True),
    ])
    result = run_real_expert(p, BlackboardContext())
    sessions = result.structured_artifact.exercise_sessions

    assert {item.day_of_week for item in sessions} == {"Mon", "Wed", "Fri", "Sun"}
    for meeting in p.fixed_schedule:
        assert not [
            item for item in sessions
            if item.day_of_week == meeting.day_of_week
            and overlaps(item.start_time, item.end_time,
                         meeting.start_time, meeting.end_time)
        ]
    assert not [
        item for item in sessions
        if (item.day_of_week, item.start_time) == ("Wed", "10:00")
        or (item.day_of_week, item.start_time) == ("Fri", "15:30")
    ]
    assert not [item for item in result.conflicts if item.conflict_id == "c_fitness_no_slot"]


def test_real_fitness_expert_respects_full_first_day_without_rejecting_week():
    p = action_profile(fixed_schedule=[ScheduleSlot(
        day_of_week="Mon", start_time="00:00", end_time="00:00",
        end_day_of_week="Tue", label="首日全天占用", is_fixed=True,
    )])
    result = run_real_expert(p, BlackboardContext())
    sessions = result.structured_artifact.exercise_sessions

    assert {item.day_of_week for item in sessions} == {"Wed", "Fri", "Sun"}
    no_slot = [item for item in result.conflicts if item.conflict_id == "c_fitness_no_slot"]
    assert len(no_slot) == 1 and "2026-12-14" in no_slot[0].description


def test_real_fitness_expert_excludes_risk_banned_movements_and_targets():
    result = run_real_expert(action_profile(), risk_context("快走", "跑步"))
    artifact = result.structured_artifact
    labels = {item.label for item in artifact.exercise_sessions}

    assert "快走" not in labels and "跑步" not in labels
    assert all(
        item.original != "快走" and item.replacement not in {"快走", "跑步"}
        for item in artifact.replaced_exercises
    )
    assert any("快走" in note and "替代" in note for note in result.uncertainties)
    assert not [
        item for item in result.conflicts
        if item.code == ConflictCode.INJURY_CONTRAINDICATION
    ]


def test_real_fitness_expert_degrades_when_no_action_available():
    banned = [item["name"] for item in load_exercise_library()["exercises"]]
    result = run_real_expert(action_profile(), risk_context(*banned))

    assert not result.structured_artifact.exercise_sessions
    blocking = [item for item in result.conflicts
                if item.code == ConflictCode.INJURY_CONTRAINDICATION]
    assert len(blocking) == 1 and blocking[0].severity == "HIGH"


def test_real_fitness_expert_reports_two_conflicts_for_one_meal_two_slots():
    menu = MockExpertRegistry().invoke("nutritionist", profile(), BlackboardContext())
    p = profile(fixed_schedule=[
        ScheduleSlot(day_of_week="Tue", start_time="19:00", end_time="19:20",
                     label="短会", is_fixed=True),
        ScheduleSlot(day_of_week="Tue", start_time="19:20", end_time="20:00",
                     label="长会", is_fixed=True),
    ])
    result = run_real_expert(p, handoff(menu))
    collisions = [item for item in result.conflicts
                  if item.code == ConflictCode.SCHEDULE_COLLISION
                  and item.target_expert == ExpertId.NUTRITIONIST]

    assert len(collisions) == 2
    assert len({item.conflict_id for item in collisions}) == 2
    assert all("【餐次定位】" in item.description for item in collisions)
    assert any("fixed_schedule[0]" in item.description for item in collisions)
    assert any("fixed_schedule[1]" in item.description for item in collisions)
    assert all(len(set(item.evidence_ids)) == len(item.evidence_ids) for item in collisions)
    assert set(collisions[0].evidence_ids) != set(collisions[1].evidence_ids)

    canonical, _ = canonical_result(
        result,
        ArtifactSlot(ExpertId.FITNESS_SCHEDULE, "canonical_fitness_v1", 1, None),
        TokenUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0, llm_calls=0),
        known_evidence={},
        known_judgments=set(),
        known_conflicts={},
        start_date="2026-12-14",
    )
    assert len([item for item in canonical.conflicts
                if item.code == ConflictCode.SCHEDULE_COLLISION
                and item.target_expert == ExpertId.NUTRITIONIST]) == 2


def test_real_fitness_expert_allows_adjacent_non_half_hour_boundary():
    menu = MockExpertRegistry().invoke("nutritionist", profile(), BlackboardContext())
    p = profile(fixed_schedule=[ScheduleSlot(
        day_of_week="Tue", start_time="19:17", end_time="20:00",
        label="尾段会议", is_fixed=True,
    )])
    context = nutrition_context(menu, TUESDAY, 2, "19:00", "19:17")
    result = run_real_expert(p, context)

    assert not [item for item in result.conflicts
                if item.code == ConflictCode.SCHEDULE_COLLISION
                and item.target_expert == ExpertId.NUTRITIONIST]


def test_real_fitness_expert_handles_unknown_external_meal_kcal():
    menu = MockExpertRegistry().invoke("nutritionist", profile(), BlackboardContext())
    plans = {
        key: plan.model_copy(deep=True)
        for key, plan in menu.structured_artifact.daily_plans.items()
    }
    tuesday = plans[TUESDAY]
    meals = list(tuesday.meals)
    meals[2] = meals[2].model_copy(update={"meal_kcal": None, "cost_rmb": None})
    plans[TUESDAY] = tuesday.model_copy(update={
        "meals": meals,
        "total_intake_kcal": None,
        "total_cost_rmb": None,
        "budget_passed": None,
    })
    context = BlackboardContext(latest_artifacts={
        ExpertId.NUTRITIONIST: LatestArtifact(
            expert_id=ExpertId.NUTRITIONIST,
            artifact_id=menu.artifact_id,
            artifact_version=menu.artifact_version,
            structured_artifact=NutritionArtifact(daily_plans=plans),
        )
    })

    result = run_real_expert(profile(fixed_schedule=[]), context)

    meal_evidence = next(item for item in result.evidences
                         if item.evidence_id.startswith(f"ev_meal_{TUESDAY}_2_"))
    assert "热量未知" in meal_evidence.snippet
    assert result.structured_artifact.exercise_sessions


def test_real_fitness_expert_uses_revised_meal_guard_window():
    menu = MockExpertRegistry().invoke("nutritionist", profile(), BlackboardContext())
    p = action_profile(fixed_schedule=[
        ScheduleSlot(day_of_week="Mon", start_time="07:00", end_time="07:29",
                     label="占用一", is_fixed=True),
        ScheduleSlot(day_of_week="Mon", start_time="10:00", end_time="10:29",
                     label="占用二", is_fixed=True),
        ScheduleSlot(day_of_week="Mon", start_time="15:30", end_time="17:59",
                     label="占用三", is_fixed=True),
        ScheduleSlot(day_of_week="Mon", start_time="20:30", end_time="20:59",
                     label="占用四", is_fixed=True),
    ])
    v1 = nutrition_context(menu, "2026-12-14", 2, "19:00", "19:30",
                           artifact_id="meal_v1", version=1)
    v2 = nutrition_context(menu, "2026-12-14", 2, "18:00", "18:30",
                           artifact_id="meal_v2", version=2)

    before = run_real_expert(p, v1)
    after = run_real_expert(p, v2)
    monday_before = [item for item in before.structured_artifact.exercise_sessions
                     if item.day_of_week == "Mon"]
    monday_after = [item for item in after.structured_artifact.exercise_sessions
                    if item.day_of_week == "Mon"]

    assert not monday_before
    assert any("2026-12-14" in item.description for item in before.conflicts
               if item.conflict_id == "c_fitness_no_slot")
    assert len(monday_after) == 1
    assert (monday_after[0].start_time, monday_after[0].end_time) == ("20:00", "20:30")
    assert not [item for item in after.conflicts if item.conflict_id == "c_fitness_no_slot"]
