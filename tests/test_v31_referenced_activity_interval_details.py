"""Read-only interval details must come from the verified release, never from an old quote alone."""
from copy import deepcopy

import pytest

from agents.live_fitness import _grounded_meal_answer, _meal_review_receipt, reviewed_activity_interval
from core.coordinator import checked_schedule_note
from core.schemas import ScheduleSlot
from tests.test_coordinator import MOVE, RISK, offline
from tests.test_v31_referenced_activity_interval import DAY, _turn, released


QUESTION = "散步只排在下午吗？我想知道从午饭结束到走路隔了多久，先别改。"
POINT = dict(date=DAY, meal_slot="lunch", exercise="散步", start_time="13:45")
QUOTED = "11:35–11:45 步行去教室\n11:50–13:30 实验课\n13:45–14:05 散步"
GAP = "午餐11:35结束，到13:45开始散步相隔130分钟。"
ANSWER = ("下午只有一段散步，13:45–14:05。" + GAP + "中间11:50–13:30是实验课。"
          "午饭后按你给的时间预留10分钟步行去教室，这段路和散步分开计算。")


def _fixed(start="11:50", end="13:30", title="实验课", day=DAY):
    return ScheduleSlot(day_of_week="Sat", date=day, start_time=start, end_time=end, label=title, is_fixed=True)


@pytest.fixture
def scenario(released):
    profile = released.profile.model_copy(deep=True)
    profile.fixed_schedule = [_fixed()]
    plan = released.artifacts[-1].structured_artifact.model_copy(deep=True)
    menu = released.final_plan.meal_plan.model_copy(deep=True)
    lunch = menu.daily_plans[DAY].meals[1]
    lunch.start_time, lunch.end_time = "11:05", "11:35"
    walk = plan.exercise_sessions[0]
    walk.start_time, walk.end_time, walk.label = "13:45", "14:05", "散步"
    walk.guide.update(before_min=10, after_min=5)
    plan.planning_audit["constraints"]["transitions"] = [
        dict(scope="lunch", before_min=0, after_min=10, source="user", quote="午餐后走十分钟去教室"),
        dict(scope="exercise", before_min=10, after_min=5, source="estimate"),
    ]
    return profile, menu, plan


def _check(inputs, displayed=QUOTED):
    return reviewed_activity_interval(*inputs, POINT, QUESTION, DAY, displayed=displayed)


def _answers(review, text):
    return _grounded_meal_answer(text, review, DAY, require_intervals=True)


def test_separate_journey_and_walk_with_real_calendar_boundaries(scenario):
    original = deepcopy(scenario)
    review = _check(scenario)
    assert scenario == original
    gap, = review["gaps"]
    assert gap["minutes"] == 130 and gap["clock_duration"] == "2小时10分钟"
    assert gap["reserves"] == [
        dict(scope="meal", side="after", source="user", minutes=10, transfer="步行去教室"),
        dict(scope="exercise", side="before", source="estimate", minutes=10),
    ]
    assert review["intervening"] == [dict(start="11:50", end="13:30", label="实验课", minutes=100)]
    assert "remaining_minutes" not in str(review) and "11:45" not in str(review)
    assert "午餐后走十分钟去教室" not in str(review)
    receipt = _meal_review_receipt(review)
    assert all(t in receipt for t in ("下午", "130 分钟", "午餐后", "10 分钟步行去教室", "和散步分开计算",
                                      "11:50–13:30", "实验课", "运动前准备按计划", "原安排没改"))
    assert _answers(review, receipt) and _answers(review, ANSWER)


@pytest.mark.parametrize("detail", [
    "散步只排在下午13:45–14:05，共20分钟。", "散步13:45–14:05（20分钟）。",
    "下午散步13:45至14:05，时长为20分钟。", "下午只有一段20分钟的散步。",
    "中间有11:50–13:30的固定安排。", "中间的固定日程是11:50–13:30。",
    "11:50–13:30有固定时段。", "实验课（11:50–13:30）占用中间一段时间。",
    "中间11:50–13:30是实验课，共100分钟。", "中间是实验课，午餐后按你给的时间预留10分钟转场。",
    "午餐后按你给的时间预留10分钟步行去教室，运动前按计划预留10分钟准备。",
    "午饭后按你给的时间预留10分钟步行去教室，这段路不算作散步。",
])
def test_extra_detail_requires_its_own_evidence(scenario, detail):
    review = _check(scenario)
    assert _answers(review, detail + GAP)
    assert _answers(review, GAP.replace("130分钟", "2小时10分钟（130分钟）") + detail)


@pytest.mark.parametrize("detail", [
    "上午还有散步。", "上午只有散步。", "散步只有上午13:45–14:05这一段。",
    "散步13:45–14:05，共130分钟。", "散步13:45–14:05，时长为10分钟。",
    "散步13:45–14:05（100分钟）。", "今天有一段130分钟的散步。",
    "实验课在13:45–14:05。", "固定安排是13:45–14:05。", "13:45–14:05是实验课。",
    "中间的固定安排是11:50–13:45。", "11:50–13:30是另一门课。", "实验课是11:45–13:30。",
    "实验课在11:50–13:30，共130分钟。", "中间11:50–13:30是实验课，时长10分钟。",
    "午餐11:50–13:30是实验课。", "中间没有实验课。", "没有其他安排。",
    "餐后按你给的时间预留10分钟步行去医院。", "餐后按你给的时间预留10分钟散步。",
    "餐后按你给的时间预留10分钟转场，计入散步时长。", "散步就是步行去教室。",
    "午饭后按你给的时间预留10分钟步行去教室，是下午的散步。", "运动前按你给的时间预留10分钟准备。",
    "餐后按你给的时间预留10分钟转场，运动前也按你给的时间预留10分钟。",
    "餐后按你给的时间预留15分钟步行去教室。", "饭后走10分钟肯定能赶到。",
    "步行去教室实际用了10分钟。", "这130分钟都可以休息。", "最多能歇10分钟。",
    "午餐还要走130分钟。", "已将当天的午饭换到上午。",
])
def test_combinations_that_recycle_true_numbers_still_fail(scenario, detail):
    assert not _answers(_check(scenario), GAP + detail)


@pytest.mark.parametrize("text", [
    "午餐11:35结束，散步13:45–14:05，共20分钟。",
    "午餐11:35结束，散步13:45–14:05，共130分钟。",
    "午餐11:35结束，到13:45开始散步的时间没核实。中间11:50–13:30是实验课。",
    "午餐11:35吃完，到13:45开始散步有100分钟，实验课11:50–13:30，共130分钟。",
    "午餐11:35吃完，到13:45开始散步有10分钟。餐后按你给的时间预留130分钟步行去教室。",
])
def test_an_event_duration_does_not_count_as_the_required_gap(scenario, text):
    assert not _answers(_check(scenario), text)


@pytest.mark.parametrize("title", ["内部面谈", "其他行程"])
def test_reference_does_not_authorize_an_unpublished_fixed_title(scenario, title):
    scenario[0].fixed_schedule = [_fixed(title=title)]
    review = _check(scenario)
    assert title not in str(review)
    assert review["intervening"][0]["label"] == "固定安排"
    assert not _answers(review, ANSWER)
    assert _answers(review, _meal_review_receipt(review))


@pytest.mark.parametrize("displayed", [None, "", "实验课", "11:50–13:20 实验课", "11:50–13:30\n实验课",
                                      "11:50–13:30 私密事项，步行去医院"])
def test_names_and_routes_are_an_intersection_not_an_import(scenario, displayed):
    review = _check(scenario, displayed)
    assert "实验课" not in str(review) and "医院" not in str(review) and "教室" not in str(review)
    assert review["intervening"][0]["label"] == "固定安排"
    assert _answers(review, _meal_review_receipt(review))


def test_fixed_times_and_routes_are_never_reconstructed_from_a_quote(scenario):
    scenario[0].fixed_schedule = []
    review = _check(scenario)
    assert not review.get("intervening")
    assert "实验课" not in str(review) and "教室" not in str(review)
    assert not _answers(review, ANSWER)
    assert not _answers(review, GAP + "中间包含固定安排。")
    assert _answers(review, GAP)


@pytest.mark.parametrize("quote", ["不走路去教室", "有车走高速去教室", "步行去图书馆", "坐车去教室"])
def test_a_destination_in_the_expert_excerpt_alone_is_not_enough(scenario, quote):
    scenario[2].planning_audit["constraints"]["transitions"][0]["quote"] = quote
    review = _check(scenario)
    assert "教室" not in str(review) and "图书馆" not in str(review)


@pytest.mark.parametrize("start,end", [("11:40", "13:30"), ("11:50", "13:40")])
def test_neither_transfer_can_borrow_time_from_the_other_side_of_class(scenario, start, end):
    scenario[0].fixed_schedule = [_fixed(start, end)]
    review = _check(scenario)
    assert not review["gaps"][0].get("reserves")
    assert review["gaps"][0]["minutes"] == 130
    assert "remaining_minutes" not in str(review)
    assert _answers(review, _meal_review_receipt(review))
    assert not _answers(review, GAP + "午餐后按你给的时间预留10分钟转场。")


def test_two_events_cannot_be_merged_into_one_or_reordered(scenario):
    scenario[0].fixed_schedule = [_fixed("13:00", "13:30"), _fixed("11:50", "12:30")]
    review = _check(scenario, "")
    assert [r["start"] for r in review["intervening"]] == ["11:50", "13:00"]
    assert _answers(review, _meal_review_receipt(review))
    assert not _answers(review, GAP + "中间11:50–13:30是固定安排。")


def test_correction_in_different_units_is_verified_by_the_full_writer():
    result = "上午快走10:00开始，早餐08:00结束，间隔2小时。中间08:30–09:30有固定安排。"
    fixed = dict(day_of_week="Sat", date=DAY, start_time="08:30", end_time="09:30",
                 label="内部面谈", is_fixed=True)
    state, client, prior = _turn(fixed=[fixed], answer="早餐后多久快走尚未核实。", writer=result)
    assert client.order == ["entry", RISK, MOVE, MOVE, "writer"]
    assert state.final_plan.reply_source == "team_model"
    assert state.final_plan.summary_markdown.startswith(result)
    assert state.final_plan.exercise_and_schedule == prior.final_plan.exercise_and_schedule
    note = checked_schedule_note(state, state.final_plan)
    assert "08:30–09:30" in note and "内部面谈" not in note


def test_before_meal_receipt_does_not_invent_a_journey_to_food(released):
    profile, menu, plan = released.profile, released.final_plan.meal_plan, released.artifacts[-1].structured_artifact
    pair = dict(date=DAY, meal_slot="lunch", exercise="快走", start_time="10:00")
    review = reviewed_activity_interval(profile, menu, plan, pair, "快走结束后隔多久吃午餐？", DAY)
    note = _meal_review_receipt(review)
    assert "午餐前按计划预留 15 分钟准备" in note
    assert "运动后转场" in note and "步行去" not in note
    assert _answers(review, note)
