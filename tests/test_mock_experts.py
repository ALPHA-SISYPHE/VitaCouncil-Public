"""A 点名调用、C 按日读餐的离线交接验收；仅消费公共接口。"""

from datetime import date, timedelta

import pytest

import core
from agents.base import BaseExpert
from agents.mock_experts import (
    MockFitnessSchedule, MockNutritionist, MockRiskAuditor,
)
from agents.registry import ExpertRegistry, MockExpertRegistry
from core.schemas import (
    ActivityDay, BlackboardContext, ConflictCode, ConflictSignal, ExpertId,
    ExpertResult, FitnessArtifact, LatestArtifact, NutritionArtifact, RiskArtifact,
    ScheduleSlot, UserHealthProfile,
)


EXPERTS = (
    (ExpertId.RISK_AUDITOR, MockRiskAuditor, RiskArtifact),
    (ExpertId.NUTRITIONIST, MockNutritionist, NutritionArtifact),
    (ExpertId.FITNESS_SCHEDULE, MockFitnessSchedule, FitnessArtifact),
)
LATEST_FIELDS = {"expert_id", "artifact_id", "artifact_version", "structured_artifact"}
TUESDAY = "2026-12-15"


def profile(**changes):
    values = dict(
        raw_text="每天预算45元，周二19点有组会，想要一份七天计划。",
        plan_start_date="2026-12-14",
        daily_budget_rmb=45.0,
        fixed_schedule=[ScheduleSlot(
            day_of_week="Tue", start_time="19:00", end_time="20:00",
            label="组会", is_fixed=True,
        )],
    )
    return UserHealthProfile(**(values | changes))


def latest(result):
    """严格缩减为四字段，防止实现借用 ExpertResult 的额外信息。"""
    return LatestArtifact.model_validate(result.model_dump(include=LATEST_FIELDS))


def context(*results, conflicts=(), round_index=1):
    value = BlackboardContext(
        round_index=round_index,
        latest_artifacts={item.expert_id: latest(item) for item in results},
        active_conflicts=list(conflicts),
    )
    return BlackboardContext.model_validate_json(value.model_dump_json())


def dinner(result, day=TUESDAY):
    return result.structured_artifact.daily_plans[day].meals[2]


def collision(artifact_id, **changes):
    values = dict(
        conflict_id="test_collision", code=ConflictCode.SCHEDULE_COLLISION,
        severity="MEDIUM", raised_by=ExpertId.FITNESS_SCHEDULE,
        description=f"{TUESDAY} 晚餐与组会重叠",
        suggested_resolution="调整当天晚餐时间",
        target_expert=ExpertId.NUTRITIONIST,
        target_artifact_id=artifact_id,
    )
    return ConflictSignal(**(values | changes))


class ConsumerExpert(BaseExpert):
    """C 可以用最小子类接入，不依赖任何 Mock 私有实现。"""

    expert_id = ExpertId.FITNESS_SCHEDULE

    def __init__(self, output=None):
        self.output = output
        self.calls = []

    def run(self, profile, blackboard_context):
        self.calls.append((profile, blackboard_context))
        return self.output


def consumer_result():
    unknown = ActivityDay(
        estimated_exercise_kcal_per_day=None, total_tdee_kcal=None,
        sleep_hours_per_day=None, sleep_guard_passed=None,
    )
    days = {
        (date(2026, 12, 14) + timedelta(days=i)).isoformat(): unknown.model_copy()
        for i in range(7)
    }
    return ExpertResult(
        expert_id=ExpertId.FITNESS_SCHEDULE, artifact_id="consumer_v1",
        artifact_version=1, chat_message="C 的最小测试专家",
        structured_artifact=FitnessArtifact(daily_totals=days),
    )


def test_consumer_subclass_can_register_and_receive_exact_inputs():
    output = consumer_result()
    expert = ConsumerExpert(output)
    registry = ExpertRegistry()
    registry.register(expert)
    user, board = profile(), BlackboardContext()
    assert registry.invoke("fitness_schedule", user, board) is output
    assert expert.calls == [(user, board)]


def test_base_expert_requires_run_implementation():
    with pytest.raises(TypeError):
        BaseExpert()


def test_duplicate_registration_does_not_replace_original():
    registry = ExpertRegistry()
    first, duplicate = ConsumerExpert(consumer_result()), ConsumerExpert()
    registry.register(first)
    with pytest.raises(ValueError):
        registry.register(duplicate)
    assert registry.invoke("fitness_schedule", profile(), BlackboardContext()) is first.output
    assert not duplicate.calls


@pytest.mark.parametrize("bad_expert", [object(), ConsumerExpert])
def test_registration_rejects_non_instances(bad_expert):
    with pytest.raises(TypeError):
        ExpertRegistry().register(bad_expert)


@pytest.mark.parametrize("bad_id", [None, "not_an_expert", "", 123])
def test_registration_rejects_invalid_expert_identity(bad_id):
    expert = ConsumerExpert()
    expert.expert_id = bad_id
    with pytest.raises(ValueError):
        ExpertRegistry().register(expert)


def test_registration_rejects_missing_identity():
    class MissingIdentity(BaseExpert):
        def run(self, profile, blackboard_context):
            return consumer_result()

    with pytest.raises(ValueError):
        ExpertRegistry().register(MissingIdentity())


@pytest.mark.parametrize("expert_id", ["not_an_expert", "fitness_schedule", None])
def test_unknown_or_unregistered_expert_is_an_explicit_error(expert_id):
    with pytest.raises(KeyError):
        ExpertRegistry().invoke(expert_id, profile(), BlackboardContext())


@pytest.mark.parametrize("bad_output", [None, {}, "result"])
def test_registry_rejects_wrong_return_type(bad_output):
    registry = ExpertRegistry()
    registry.register(ConsumerExpert(bad_output))
    with pytest.raises(TypeError):
        registry.invoke("fitness_schedule", profile(), BlackboardContext())


def test_registry_rejects_result_for_a_different_expert():
    wrong = ExpertResult(
        expert_id=ExpertId.RISK_AUDITOR, artifact_id="wrong_identity",
        artifact_version=1, chat_message="错误身份", structured_artifact=RiskArtifact(),
    )
    registry = ExpertRegistry()
    registry.register(ConsumerExpert(wrong))
    with pytest.raises(ValueError):
        registry.invoke("fitness_schedule", profile(), BlackboardContext())


def test_real_expert_failure_propagates_without_mock_fallback():
    class FailingExpert(ConsumerExpert):
        def run(self, profile, blackboard_context):
            raise RuntimeError("real expert unavailable")

    registry = ExpertRegistry()
    registry.register(FailingExpert())
    with pytest.raises(RuntimeError, match="real expert unavailable"):
        registry.invoke("fitness_schedule", profile(), BlackboardContext())


@pytest.mark.parametrize("expert_id,expert_class,artifact_type", EXPERTS)
def test_three_ids_dispatch_independently(
    monkeypatch, expert_id, expert_class, artifact_type,
):
    def unexpected_call(*args, **kwargs):
        pytest.fail("调用指定专家时不应串调其他专家")

    for other_id, other_class, _ in EXPERTS:
        if other_id != expert_id:
            monkeypatch.setattr(other_class, "run", unexpected_call)
    result = MockExpertRegistry().invoke(expert_id, profile(), BlackboardContext())
    assert result.expert_id == expert_id
    assert isinstance(result.structured_artifact, artifact_type)


@pytest.mark.parametrize("expert_id,expert_class,artifact_type", EXPERTS)
def test_raw_only_input_is_offline_and_has_traceable_mock_output(
    monkeypatch, expert_id, expert_class, artifact_type,
):
    def forbidden_model_call(*args, **kwargs):
        pytest.fail("Mock 不应调用模型")

    monkeypatch.setattr(core, "call_model", forbidden_model_call, raising=False)
    result = MockExpertRegistry().invoke(
        expert_id, UserHealthProfile(raw_text="想做一周计划"), BlackboardContext(),
    )
    assert isinstance(result.structured_artifact, artifact_type)
    assert "mock" in result.chat_message.lower() or "模拟" in result.chat_message
    assert result.artifact_id.startswith("mock_")
    assert result.artifact_version == 1 and result.revised_from is None
    assert result.evidences and result.judgments and result.uncertainties
    assert result.token_usage.prompt_tokens == 0
    assert result.token_usage.completion_tokens == 0
    assert result.token_usage.total_tokens == 0
    assert result.token_usage.llm_calls == 0
    evidence_ids = {item.evidence_id for item in result.evidences}
    assert len(evidence_ids) == len(result.evidences)
    for item in result.evidences:
        assert item.source_ref.strip() and item.snippet.strip()
    for item in result.judgments:
        assert item.owner == expert_id and item.artifact_version == 1
        assert item.evidence_ids and set(item.evidence_ids) <= evidence_ids
    assert ExpertResult.model_validate_json(result.model_dump_json()) == result
    if expert_id == ExpertId.NUTRITIONIST:
        days = result.structured_artifact.daily_plans
        assert min(days) == date.today().isoformat()
        for day in days.values():
            assert day.daily_target_kcal is None
            assert day.baseline_tdee_kcal is None
            assert day.total_purine_mg is None
            assert day.budget_passed is None
    elif expert_id == ExpertId.FITNESS_SCHEDULE:
        days = result.structured_artifact.daily_totals
        assert min(days) == date.today().isoformat()
        assert (
            result.structured_artifact.weekly_schedule_slots
            or result.structured_artifact.exercise_sessions
        )
        assert all(day.total_tdee_kcal is None for day in days.values())
        assert all(day.sleep_hours_per_day is None for day in days.values())


@pytest.mark.parametrize("start", ["2026-12-29", "2027-01-29", "2028-02-26"])
def test_nutrition_and_activity_cover_same_seven_days_across_months(start):
    user = profile(plan_start_date=start)
    registry = MockExpertRegistry()
    nutrition = registry.invoke("nutritionist", user, BlackboardContext())
    activity = registry.invoke("fitness_schedule", user, context(nutrition))
    expected = [
        (date.fromisoformat(start) + timedelta(days=i)).isoformat() for i in range(7)
    ]
    assert sorted(nutrition.structured_artifact.daily_plans) == expected
    assert sorted(activity.structured_artifact.daily_totals) == expected


@pytest.mark.parametrize("budget,passed", [(45.0, True), (20.0, False), (None, None)])
def test_daily_totals_follow_meal_details_and_budget_is_not_invented(budget, passed):
    result = MockExpertRegistry().invoke(
        "nutritionist", profile(daily_budget_rmb=budget), BlackboardContext(),
    )
    for day in result.structured_artifact.daily_plans.values():
        assert len(day.meals) == 3
        assert day.total_intake_kcal == sum(meal.meal_kcal for meal in day.meals) == 2100.0
        assert day.total_cost_rmb == sum(meal.cost_rmb for meal in day.meals) == 45.0
        assert day.budget_passed is passed
    if passed is not True:
        assert result.uncertainties


@pytest.mark.parametrize("expert_id,expert_class,artifact_type", EXPERTS)
def test_versions_use_only_own_context_and_do_not_leak_between_sessions(
    expert_id, expert_class, artifact_type,
):
    registry = MockExpertRegistry()
    user = profile()
    initial = [registry.invoke(item[0], user, BlackboardContext()) for item in EXPERTS]
    own = next(item for item in initial if item.expert_id == expert_id)
    board = context(*initial, round_index=99)
    board_before = board.model_dump_json()
    second = registry.invoke(expert_id, user, board)
    repeated = registry.invoke(expert_id, user, board)
    assert second.artifact_version == repeated.artifact_version == 2
    assert second.revised_from == repeated.revised_from == own.artifact_id
    assert all(item.artifact_version == 2 for item in second.judgments)
    assert board.model_dump_json() == board_before
    other_only = context(*(item for item in initial if item.expert_id != expert_id))
    independent = registry.invoke(expert_id, user, other_only)
    fresh = registry.invoke(expert_id, user, BlackboardContext())
    another_registry = MockExpertRegistry().invoke(expert_id, user, BlackboardContext())
    assert independent.artifact_version == fresh.artifact_version == another_registry.artifact_version == 1
    assert independent.revised_from is fresh.revised_from is another_registry.revised_from is None
    ids = [item.artifact_id for item in (*initial, second, repeated, independent, fresh, another_registry)]
    assert len(set(ids)) == len(ids)
    assert all(item.startswith("mock_") for item in ids)


def test_json_handoff_revises_only_target_tuesday_and_preserves_original():
    registry = MockExpertRegistry()
    user = profile()
    original = registry.invoke("nutritionist", user, BlackboardContext())
    original_before = original.model_dump_json()
    assert (dinner(original).start_time, dinner(original).end_time) == ("19:00", "19:30")
    action = registry.invoke("fitness_schedule", user, context(original))
    collisions = [item for item in action.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]
    assert len(collisions) == 1
    signal = collisions[0]
    assert signal.status == "OPEN"
    assert signal.target_expert == ExpertId.NUTRITIONIST
    assert signal.target_artifact_id == original.artifact_id
    assert signal.evidence_ids
    assert set(signal.evidence_ids) <= {item.evidence_id for item in action.evidences}
    board = context(original, action, conflicts=collisions)
    assert set(board.latest_artifacts["nutritionist"].model_dump()) == LATEST_FIELDS
    board_before = board.model_dump_json()
    revised = registry.invoke("nutritionist", user, board)
    assert revised.artifact_version == 2 and revised.revised_from == original.artifact_id
    assert revised.artifact_id != original.artifact_id
    assert (dinner(revised).start_time, dinner(revised).end_time) == ("18:00", "18:30")
    tuesday = revised.structured_artifact.daily_plans[TUESDAY]
    assert tuesday.total_intake_kcal == sum(meal.meal_kcal for meal in tuesday.meals) == 2100.0
    assert tuesday.total_cost_rmb == sum(meal.cost_rmb for meal in tuesday.meals) == 45.0
    assert tuesday.budget_passed is True
    assert original.model_dump_json() == original_before
    assert board.model_dump_json() == board_before
    for day, old in original.structured_artifact.daily_plans.items():
        new = revised.structured_artifact.daily_plans[day]
        if day != TUESDAY:
            assert new == old
        else:
            assert new.meals[:2] == old.meals[:2]
            assert new.meals[2].foods == old.meals[2].foods
    review = registry.invoke("fitness_schedule", user, context(revised, action))
    assert not [item for item in review.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]


@pytest.mark.parametrize("case", [
    "no_conflict", "wrong_artifact", "wrong_expert", "unresolved", "resolved",
    "no_overlap", "wrong_code",
])
def test_dinner_does_not_change_without_current_applicable_open_conflict(case):
    registry = MockExpertRegistry()
    user = profile()
    original = registry.invoke("nutritionist", user, BlackboardContext())
    changes = {}
    if case == "wrong_artifact":
        changes["target_artifact_id"] = "obsolete_menu"
    elif case == "wrong_expert":
        changes["target_expert"] = ExpertId.RISK_AUDITOR
    elif case == "unresolved":
        changes["status"] = "UNRESOLVED"
    elif case == "resolved":
        changes.update(status="RESOLVED", resolved_by="engine", resolved_at="2026-12-14T10:00:00+08:00")
    elif case == "wrong_code":
        changes["code"] = ConflictCode.BUDGET_EXCEEDED
    elif case == "no_overlap":
        user = profile(fixed_schedule=[])
    signals = [] if case == "no_conflict" else [collision(original.artifact_id, **changes)]
    revised = registry.invoke("nutritionist", user, context(original, conflicts=signals))
    assert revised.structured_artifact == original.structured_artifact
    assert revised.artifact_version == 2 and revised.revised_from == original.artifact_id


def test_obsolete_signal_cannot_revise_the_next_menu_version():
    registry = MockExpertRegistry()
    user = profile()
    first = registry.invoke("nutritionist", user, BlackboardContext())
    second = registry.invoke("nutritionist", user, context(first))
    third = registry.invoke(
        "nutritionist", user, context(second, conflicts=[collision(first.artifact_id)]),
    )
    assert third.artifact_version == 3 and third.revised_from == second.artifact_id
    assert third.structured_artifact == second.structured_artifact
    assert dinner(third).start_time == "19:00"


@pytest.mark.parametrize("start,end", [("18:30", "19:00"), ("19:30", "20:00")])
def test_adjacent_fixed_slot_does_not_count_as_overlap(start, end):
    user = profile(fixed_schedule=[ScheduleSlot(
        day_of_week="Tue", start_time=start, end_time=end,
        label="相邻安排", is_fixed=True,
    )])
    registry = MockExpertRegistry()
    nutrition = registry.invoke("nutritionist", user, BlackboardContext())
    action = registry.invoke("fitness_schedule", user, context(nutrition))
    assert not [item for item in action.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]


def test_cross_midnight_fixed_slot_detects_the_next_days_breakfast():
    user = profile(fixed_schedule=[ScheduleSlot(
        day_of_week="Mon", start_time="23:00", end_time="08:00",
        end_day_of_week="Tue", label="跨夜值班", is_fixed=True,
    )])
    registry = MockExpertRegistry()
    nutrition = registry.invoke("nutritionist", user, BlackboardContext())
    action = registry.invoke("fitness_schedule", user, context(nutrition))
    signals = [item for item in action.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]
    assert signals
    assert all(item.target_artifact_id == nutrition.artifact_id for item in signals)


def test_blocked_replacement_does_not_move_dinner_into_another_fixed_slot():
    user = profile()
    user.fixed_schedule.append(ScheduleSlot(
        day_of_week="Tue", start_time="18:00", end_time="18:30",
        label="课程", is_fixed=True,
    ))
    registry = MockExpertRegistry()
    original = registry.invoke("nutritionist", user, BlackboardContext())
    revised = registry.invoke(
        "nutritionist", user, context(original, conflicts=[collision(original.artifact_id)]),
    )
    assert revised.structured_artifact == original.structured_artifact
    assert revised.uncertainties


@pytest.mark.parametrize("target_date", [TUESDAY, "2026-12-17"])
def test_one_dated_conflict_revises_only_its_own_day_among_multiple_collisions(target_date):
    user = profile(fixed_schedule=[ScheduleSlot(
        day_of_week=weekday, start_time="19:00", end_time="20:00",
        label=f"{weekday} 组会", is_fixed=True,
    ) for weekday in ("Tue", "Thu")])
    registry = MockExpertRegistry()
    original = registry.invoke("nutritionist", user, BlackboardContext())
    original_before = original.model_dump_json()
    action = registry.invoke("fitness_schedule", user, context(original))
    collisions = [item for item in action.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]
    assert len(collisions) == 2
    target = [item for item in collisions if target_date in item.description]
    assert len(target) == 1
    board = context(original, action, conflicts=target)
    board_before = board.model_dump_json()
    assert set(board.latest_artifacts["nutritionist"].model_dump()) == LATEST_FIELDS
    revised = registry.invoke("nutritionist", user, board)
    assert revised.artifact_version == 2 and revised.revised_from == original.artifact_id
    for day_key, old_day in original.structured_artifact.daily_plans.items():
        new_day = revised.structured_artifact.daily_plans[day_key]
        if day_key == target_date:
            assert (new_day.meals[2].start_time, new_day.meals[2].end_time) == ("18:00", "18:30")
            assert new_day.meals[:2] == old_day.meals[:2]
            assert new_day.total_intake_kcal == old_day.total_intake_kcal == 2100.0
            assert new_day.total_cost_rmb == old_day.total_cost_rmb == 45.0
        else:
            assert new_day == old_day
    assert original.model_dump_json() == original_before
    assert board.model_dump_json() == board_before


@pytest.mark.parametrize("description", [
    "晚餐与组会重叠，尚未确认哪一天",
    "2026-12-15 或 2026-12-17 的晚餐与组会重叠",
    "2026-12-22 晚餐与组会重叠",
])
def test_undated_ambiguous_or_out_of_week_conflict_does_not_revise_a_meal(description):
    registry = MockExpertRegistry()
    user = profile()
    original = registry.invoke("nutritionist", user, BlackboardContext())
    signal = collision(original.artifact_id, description=description)
    revised = registry.invoke("nutritionist", user, context(original, conflicts=[signal]))
    assert revised.structured_artifact == original.structured_artifact
    assert revised.artifact_version == 2 and revised.revised_from == original.artifact_id


def test_lowering_budget_rechecks_every_existing_day_without_a_schedule_conflict():
    registry = MockExpertRegistry()
    original = registry.invoke("nutritionist", profile(), BlackboardContext())
    original_before = original.model_dump_json()
    board = context(original)
    revised = registry.invoke("nutritionist", profile(daily_budget_rmb=35.0), board)
    assert revised.artifact_version == 2 and revised.revised_from == original.artifact_id
    assert set(board.latest_artifacts["nutritionist"].model_dump()) == LATEST_FIELDS
    for day_key, day_plan in revised.structured_artifact.daily_plans.items():
        assert day_plan.meals == original.structured_artifact.daily_plans[day_key].meals
        assert day_plan.total_cost_rmb == sum(meal.cost_rmb for meal in day_plan.meals) == 45.0
        assert day_plan.total_intake_kcal == sum(meal.meal_kcal for meal in day_plan.meals) == 2100.0
        assert day_plan.budget_passed is False
    assert any(item.code == ConflictCode.BUDGET_EXCEEDED for item in revised.conflicts)
    assert all(item.budget_passed is True for item in original.structured_artifact.daily_plans.values())
    assert original.model_dump_json() == original_before


@pytest.mark.parametrize("new_budget,expected", [(None, None), (45.0, True)])
def test_clearing_or_restoring_budget_removes_obsolete_budget_failure(new_budget, expected):
    registry = MockExpertRegistry()
    original = registry.invoke(
        "nutritionist", profile(daily_budget_rmb=35.0), BlackboardContext(),
    )
    original_before = original.model_dump_json()
    assert all(item.budget_passed is False for item in original.structured_artifact.daily_plans.values())
    assert any(item.code == ConflictCode.BUDGET_EXCEEDED for item in original.conflicts)
    board = context(original)
    revised = registry.invoke("nutritionist", profile(daily_budget_rmb=new_budget), board)
    assert set(board.latest_artifacts["nutritionist"].model_dump()) == LATEST_FIELDS
    assert revised.artifact_version == 2 and revised.revised_from == original.artifact_id
    for day_key, day_plan in revised.structured_artifact.daily_plans.items():
        assert day_plan.budget_passed is expected
        assert day_plan.total_cost_rmb == 45.0
        assert day_plan.meals == original.structured_artifact.daily_plans[day_key].meals
    assert not any(item.code == ConflictCode.BUDGET_EXCEEDED for item in revised.conflicts)
    assert original.model_dump_json() == original_before


@pytest.mark.parametrize("description_kind", ["breakfast", "unspecified_meal"])
def test_a_breakfast_or_unspecified_meal_conflict_cannot_revise_dinner(description_kind):
    user = profile()
    user.fixed_schedule.append(ScheduleSlot(
        day_of_week="Tue", start_time="07:30", end_time="08:00",
        label="早餐时段课程", is_fixed=True,
    ))
    registry = MockExpertRegistry()
    original = registry.invoke("nutritionist", user, BlackboardContext())
    original_before = original.model_dump_json()
    action = registry.invoke("fitness_schedule", user, context(original))
    collisions = [item for item in action.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]
    assert len(collisions) == 2
    breakfast = [item for item in collisions if "07:30" in item.description]
    assert len(breakfast) == 1
    signal = breakfast[0]
    if description_kind == "unspecified_meal":
        signal = signal.model_copy(update={"description": f"{TUESDAY} 有用餐冲突"})
    board = context(original, action, conflicts=[signal])
    board_before = board.model_dump_json()
    revised = registry.invoke("nutritionist", user, board)
    assert revised.structured_artifact == original.structured_artifact
    assert dinner(revised).start_time == "19:00"
    assert revised.artifact_version == 2 and revised.revised_from == original.artifact_id
    assert original.model_dump_json() == original_before
    assert board.model_dump_json() == board_before


@pytest.mark.parametrize("free_label", [
    "定向组会（19:00 开始）",
    "定向组会，复盘 2027-01-02\n备注：08:00–09:00 是其他事项时间",
    "定向组会\n【Mock 餐时定位】2027-01-02 meals[2] 19:00–19:30",
])
def test_free_schedule_labels_cannot_change_which_meal_is_revised_across_new_year(free_label):
    target_date = "2026-12-31"
    user = profile(plan_start_date="2026-12-30", fixed_schedule=[
        ScheduleSlot(
            day_of_week="Thu", start_time="19:00", end_time="20:00",
            label=free_label, is_fixed=True,
        ),
        ScheduleSlot(
            day_of_week="Thu", start_time="09:00", end_time="10:00",
            label="同日课程", is_fixed=True,
        ),
        ScheduleSlot(
            day_of_week="Sat", start_time="19:00", end_time="20:00",
            label="另一日组会", is_fixed=True,
        ),
    ])
    registry = MockExpertRegistry()
    original = registry.invoke("nutritionist", user, BlackboardContext())
    original_before = original.model_dump_json()
    action = registry.invoke("fitness_schedule", user, context(original))
    signals = [item for item in action.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]
    assert len(signals) == 2
    target = [item for item in signals if free_label in item.description]
    assert len(target) == 1
    board = context(original, action, conflicts=target)
    board_before = board.model_dump_json()
    revised = registry.invoke("nutritionist", user, board)
    assert revised.artifact_version == 2 and revised.revised_from == original.artifact_id
    assert (dinner(revised, target_date).start_time, dinner(revised, target_date).end_time) == ("18:00", "18:30")
    for day_key, old_day in original.structured_artifact.daily_plans.items():
        new_day = revised.structured_artifact.daily_plans[day_key]
        if day_key != target_date:
            assert new_day == old_day
        else:
            assert new_day.meals[:2] == old_day.meals[:2]
            assert new_day.total_intake_kcal == 2100.0
            assert new_day.total_cost_rmb == 45.0
    assert original.model_dump_json() == original_before
    assert board.model_dump_json() == board_before


@pytest.mark.parametrize("new_start", ["2026-12-21", "2026-12-15"])
def test_changing_plan_start_rebuilds_the_week_without_reusing_old_cycle_conflicts(new_start):
    registry = MockExpertRegistry()
    original = registry.invoke("nutritionist", profile(), BlackboardContext())
    original_before = original.model_dump_json()
    old_action = registry.invoke("fitness_schedule", profile(), context(original))
    old_conflicts = [item for item in old_action.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]
    assert len(old_conflicts) == 1
    user = profile(plan_start_date=new_start)
    board = context(original, old_action, conflicts=old_conflicts)
    board_before = board.model_dump_json()
    revised = registry.invoke("nutritionist", user, board)
    expected_dates = [
        (date.fromisoformat(new_start) + timedelta(days=i)).isoformat() for i in range(7)
    ]
    assert sorted(revised.structured_artifact.daily_plans) == expected_dates
    assert revised.artifact_version == 2 and revised.revised_from == original.artifact_id
    assert all(day.meals[2].start_time == "19:00" for day in revised.structured_artifact.daily_plans.values())
    new_action = registry.invoke("fitness_schedule", user, context(revised, old_action))
    assert sorted(new_action.structured_artifact.daily_totals) == expected_dates
    assert new_action.artifact_version == 2 and new_action.revised_from == old_action.artifact_id
    assert original.model_dump_json() == original_before
    assert board.model_dump_json() == board_before


@pytest.mark.parametrize("has_old_week", [False, True])
def test_fitness_reports_skipped_meal_check_when_no_current_week_menu_is_available(has_old_week):
    registry = MockExpertRegistry()
    user = profile(plan_start_date="2026-12-21")
    board = BlackboardContext()
    if has_old_week:
        old_menu = registry.invoke("nutritionist", profile(), BlackboardContext())
        board = context(old_menu)
    result = registry.invoke("fitness_schedule", user, board)
    assert not [item for item in result.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]
    skip_words = ("未核对", "未核查", "未检查", "未进行", "未执行", "未做", "跳过")
    assert "餐" in result.chat_message
    assert any(word in result.chat_message for word in skip_words)
    assert any("餐" in item and any(word in item for word in skip_words) for item in result.uncertainties)


@pytest.mark.parametrize("meal_name,start,end", [
    ("早餐", "07:30", "08:00"),
    ("午餐", "12:00", "12:30"),
    ("晚餐", "19:00", "19:30"),
])
def test_schedule_collision_suggestion_identifies_the_meal_that_actually_overlaps(meal_name, start, end):
    user = profile(fixed_schedule=[ScheduleSlot(
        day_of_week="Tue", start_time=start, end_time=end,
        label="固定课程", is_fixed=True,
    )])
    registry = MockExpertRegistry()
    nutrition = registry.invoke("nutritionist", user, BlackboardContext())
    action = registry.invoke("fitness_schedule", user, context(nutrition))
    signals = [item for item in action.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]
    assert len(signals) == 1
    suggestion = signals[0].suggested_resolution
    assert meal_name in suggestion
    if meal_name == "晚餐":
        assert "18:00" in suggestion and "18:30" in suggestion
    else:
        assert "晚餐" not in suggestion and "18:00" not in suggestion


@pytest.mark.parametrize("description", [
    "2026-12-15 原晚餐 19:00–19:30 与组会重叠",
    "2026-12-15 晚餐与组会重叠",
])
def test_hand_written_public_protocol_dinner_examples_remain_accepted(description):
    registry = MockExpertRegistry()
    original = registry.invoke("nutritionist", profile(), BlackboardContext())
    signal = collision(original.artifact_id, description=description)
    revised = registry.invoke("nutritionist", profile(), context(original, conflicts=[signal]))
    assert (dinner(revised).start_time, dinner(revised).end_time) == ("18:00", "18:30")
    assert revised.revised_from == original.artifact_id


@pytest.mark.parametrize("locator", [
    "【Mock 餐时定位】2026-12-15 meals[2] 19:00–19:30 损坏后缀",
    "【Mock 餐时定位】2026-12-15 meals[0] 19:00–19:30",
    "【Mock 餐时定位】2026-12-15 meals[2] 19:00–19:45",
])
def test_invalid_or_mismatched_mock_locator_cannot_fall_back_to_other_description_text(locator):
    registry = MockExpertRegistry()
    original = registry.invoke("nutritionist", profile(), BlackboardContext())
    original_before = original.model_dump_json()
    signal = collision(
        original.artifact_id,
        description=locator + "\n2026-12-15 晚餐与组会重叠",
    )
    revised = registry.invoke("nutritionist", profile(), context(original, conflicts=[signal]))
    assert revised.structured_artifact == original.structured_artifact
    assert original.model_dump_json() == original_before


def test_hand_written_conflict_with_a_different_explicit_meal_cannot_target_dinner_by_time_alone():
    registry = MockExpertRegistry()
    original = registry.invoke("nutritionist", profile(), BlackboardContext())
    signal = collision(
        original.artifact_id,
        description="2026-12-15 早餐 19:00–19:30 与组会重叠",
    )
    revised = registry.invoke("nutritionist", profile(), context(original, conflicts=[signal]))
    assert revised.structured_artifact == original.structured_artifact


def test_fitness_marks_weekly_meal_check_incomplete_when_one_day_has_no_meals():
    user = profile(plan_start_date="2026-12-30", fixed_schedule=[
        ScheduleSlot(
            day_of_week=weekday, start_time="19:00", end_time="20:00",
            label="固定组会", is_fixed=True,
        ) for weekday in ("Wed", "Fri")
    ])
    registry = MockExpertRegistry()
    nutrition = registry.invoke("nutritionist", user, BlackboardContext())
    missing_date = "2027-01-01"
    incomplete_day = nutrition.structured_artifact.daily_plans[missing_date]
    incomplete_day.meals = []
    incomplete_day.total_intake_kcal = None
    incomplete_day.total_cost_rmb = None
    incomplete_day.budget_passed = None
    board = context(nutrition)
    assert board.latest_artifacts["nutritionist"].structured_artifact.daily_plans[missing_date].meals == []
    action = registry.invoke("fitness_schedule", user, board)
    signals = [item for item in action.conflicts if item.code == ConflictCode.SCHEDULE_COLLISION]
    assert len(signals) == 1 and "2026-12-30" in signals[0].description
    incomplete_words = ("未完成", "不完整", "尚未全部", "未能完成", "未全部", "未覆盖")
    assert "餐" in action.chat_message
    assert any(word in action.chat_message for word in incomplete_words)
    assert any(
        missing_date in item and any(word in item for word in incomplete_words)
        for item in action.uncertainties
    )
