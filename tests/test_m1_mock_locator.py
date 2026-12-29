"""Synthetic C-shaped signals consumed only by B's offline mock revision."""
import pytest

from agents.mock_experts import MockNutritionist
from core.schemas import BlackboardContext, ScheduleSlot
from tests.test_mock_experts import collision, context, dinner, profile


def c_locator(index=0, meal_index=2, date="2026-12-15", start="19:00", end="19:30",
              label="组会", weekday="Tue", fixed_start="19:00", fixed_end="20:00"):
    return (f"【餐次定位】{date} meals[{meal_index}] {start}–{end} "
            f"【固定安排】fixed_schedule[{index}] {label} {weekday} {fixed_start}–{fixed_end}"
            "\n晚餐与固定安排重叠；后续自由文字包含2027-01-02 08:00–09:00，不参与定位。")


def revise(description, user=None, old_target=False):
    user = user or profile()
    expert = MockNutritionist()
    original = expert.run(user, BlackboardContext())
    signal = collision("old_artifact" if old_target else original.artifact_id, description=description)
    board = context(original, conflicts=[signal])
    original_json, board_json, profile_json = original.model_dump_json(), board.model_dump_json(), user.model_dump_json()
    revised = expert.run(user, board)
    assert original.model_dump_json() == original_json
    assert board.model_dump_json() == board_json
    assert user.model_dump_json() == profile_json
    return original, revised


@pytest.mark.parametrize("index", [0, 1])
def test_same_dinner_multiple_fixed_slots_and_free_labels(index):
    user = profile(fixed_schedule=[ScheduleSlot(day_of_week="Tue", start_time="19:00", end_time="20:00",
                                               label=label, is_fixed=True) for label in ("组会", "讨论")])
    original, changed = revise(c_locator(index=index, label="自由名称 2027-01-03 08:00–09:00 早餐"), user)
    assert dinner(changed).start_time == "18:00"
    for date, day in original.structured_artifact.daily_plans.items():
        updated = changed.structured_artifact.daily_plans[date]
        if date == "2026-12-15":
            assert updated.meals[:2] == day.meals[:2]
            assert updated.total_intake_kcal == day.total_intake_kcal
            assert updated.total_cost_rmb == day.total_cost_rmb
        else:
            assert updated == day


@pytest.mark.parametrize("changes", [
    {"index": 9}, {"meal_index": 0}, {"meal_index": 5}, {"end": "19:45"},
    {"date": "2026-12-16"}, {"fixed_start": "18:50"}, {"fixed_end": "20:30"}, {"weekday": "Wed"},
])
def test_wrong_indices_dates_and_times_do_not_fall_back_to_free_description(changes):
    original, changed = revise(c_locator(**changes))
    assert changed.structured_artifact == original.structured_artifact


@pytest.mark.parametrize("description", [
    "【餐次定位】broken\n2026-12-15 晚餐19:00–19:30与组会重叠",
    "【餐次定位2026-12-15 晚餐19:00–19:30与组会重叠",
    "【Mock 餐时定位broken\n2026-12-15 晚餐与组会重叠",
])
def test_damaged_explicit_marker_never_uses_legacy_guess(description):
    original, changed = revise(description)
    assert changed.structured_artifact == original.structured_artifact


def test_stale_target_and_nonoverlapping_index_do_not_revise():
    original, changed = revise(c_locator(), old_target=True)
    assert changed.structured_artifact == original.structured_artifact
    user = profile(fixed_schedule=[
        ScheduleSlot(day_of_week="Tue", start_time="09:00", end_time="10:00", label="早会", is_fixed=True),
        ScheduleSlot(day_of_week="Tue", start_time="19:00", end_time="20:00", label="组会", is_fixed=True),
    ])
    # There is another real collision, but it cannot make the named nonoverlapping slot valid.
    original, changed = revise(c_locator(fixed_start="09:00", fixed_end="10:00"), user)
    assert changed.structured_artifact == original.structured_artifact


def test_old_mock_marker_remains_compatible():
    original, changed = revise("【Mock 餐时定位】2026-12-15 meals[2] 19:00–19:30\n任意描述19:30–20:00")
    assert dinner(changed).start_time == "18:00"
    assert changed.revised_from == original.artifact_id
