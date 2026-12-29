"""对公开答复逐段核对，餐前餐后同样的分钟数不能互借来源。"""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agents.live_fitness import _grounded_meal_answer, _meal_review_receipt
from agents.live_runtime import _tool_feedback
from core.coordinator import _group_context


@pytest.fixture
def review():
    day = "2027-02-02"
    block = dict(day=day, date_label="2 月 2 日（周二）", time="15:20–15:40", minutes=20,
                 segments=[dict(time="15:20–15:40", what="散步")])
    before = dict(side="before", kind="activity", label="散步", start="15:20", end="15:40",
                  minutes=65, remaining_minutes=45, reserves=[
                      dict(scope="exercise", side="after", minutes=8, source="estimate", remaining_minutes=57),
                      dict(scope="meal", side="before", minutes=12, source="estimate", remaining_minutes=45)])
    after = dict(side="after", kind="fixed", label="排练", start="17:35", end="18:15",
                 minutes=20, remaining_minutes=8, reserves=[
                     dict(scope="meal", side="after", minutes=12, source="user", remaining_minutes=8)])
    return dict(status="current", date=day, weekday="周二", slot="dinner", start="16:45", end="17:15",
                gaps=[before, after], activities=[block])


FIRST = "散步15:40结束，到16:45晚餐相隔65分钟。"
LAST = "17:15吃完到17:35排练有20分钟。"
PREP = "运动后按计划预留8分钟，取餐预计留出12分钟，最多能歇45分钟。"
TRIP = "扣掉你说的步行12分钟，最多还剩8分钟。"


def valid(schedule, text):
    return _grounded_meal_answer(text, schedule, schedule["date"], require_intervals=True)


@pytest.mark.parametrize("prep", [
    PREP,
    "运动后转场8分钟（预计），餐前准备12分钟（估计），最多能歇45分钟。",
    "运动后转场估计8分钟，餐前准备估计12分钟，最多能歇45分钟。",
    "运动后预计用8分钟，餐前估计要12分钟，最多能歇45分钟。",
    "按计划扣去运动后8分钟、餐前12分钟，最多能歇45分钟。",
    "运动后转场预留8分钟、餐前准备预留12分钟，都是计划估计，最多能歇45分钟。",
    "运动后预计留八分钟，取餐估计要十二分钟，最多可休息四十五分钟。",
    "预计运动后转场8分钟、取餐12分钟，算下来最多能歇45分钟。",
])
def test_attribution_before_and_after_the_number_is_validated(review, prep):
    assert valid(review, "饭后更紧。\n" + FIRST + prep + "\n" + LAST + TRIP)


@pytest.mark.parametrize("trip", [
    TRIP, "扣掉你明确说的步行12分钟，还剩8分钟。", "走路12分钟是你自己说的，剩8分钟缓冲。",
    "步行12分钟（你提到的），还剩8分钟。", "按你原话里走路的十二分钟算，最多剩八分钟。",
    "你之前说要步行12分钟，算下来最多有8分钟缓冲。", "走去排练按你给的12分钟算，最多余8分钟。",
])
def test_supported_user_travel_time_can_be_worded_naturally(review, trip):
    assert valid(review, FIRST + PREP + LAST + trip)


@pytest.mark.parametrize("prep", [
    "按计划预留运动后8分钟，扣掉你明确说的餐前预留12分钟，最多能歇45分钟。",
    "按计划预留运动后8分钟，餐前预留12分钟（你提到的），最多能歇45分钟。",
    "按计划预留运动后8分钟，取餐预留12分钟是你之前说的，最多能歇45分钟。",
    "预计运动后8分钟、你给的餐前12分钟，最多能歇45分钟。",
    "按计划预留餐前8分钟和运动后12分钟，最多能歇45分钟。",
    "运动后按计划预留8分钟，可以歇57分钟。",
    "运动后按计划预留8分钟，可以休息65分钟。",
    "按计划预留运动后8分钟，餐前估计要12分钟，最多能歇57分钟。",
    "按计划预留运动后8分钟，餐前估计要12分钟，保证能歇45分钟。",
    "按计划预留运动后8分钟，餐前估计要12分钟，最多能歇八分钟。",
    "运动后转场估计12分钟，餐前准备估计8分钟，最多能歇45分钟。",
    "餐前是你原话中预留的十二分钟。",
    "按计划扣掉运动后8分钟，加上你明确给的12分钟，最多能歇45分钟。",
])
def test_never_use_equal_amounts_to_switch_sources_or_give_rest_assurances(review, prep):
    assert not valid(review, FIRST + prep + LAST + TRIP)


@pytest.mark.parametrize("trip", [
    "扣掉我们估的12分钟步行，最多还剩8分钟。", "步行预留12分钟（计划估计），还剩8分钟。",
    "步行12分钟是我们估的，剩8分钟缓冲。", "步行只需12分钟，肯定来得及。",
    TRIP + "饭前这段更紧。", TRIP + "晚餐前的间隔更短。",
    "按你给的时间走8分钟，还剩12分钟。", "把这20分钟都用来休息。",
    "按你给的时间预留12分钟，保证能赶上排练。"
])
def test_user_provided_budget_is_not_a_measured_fact_or_our_estimate(review, trip):
    assert not valid(review, FIRST + PREP + LAST + trip)


def test_full_receipt_is_replayable(review):
    original = deepcopy(review)
    assert valid(review, _meal_review_receipt(review))
    assert original == review


def test_coach_and_coordinator_receive_matching_evidence_without_rewriting_tool_data(review):
    event = dict(status="unchanged", committed=True, meal_review=review)
    scope = {"核对": {"cited_schedule": review}, "同事依据": {}}
    state = SimpleNamespace(artifacts=[], events=[], entry_profile={"reference_read_only": True})
    before = deepcopy((event, scope))
    feedback = _tool_feedback("review_published_activity", event)["meal_review"]
    assert feedback == _group_context(state, {}, scope)["核对"]["cited_schedule"]
    assert (event, scope) == before
    assert [(r["purpose"], r["basis"], r["minutes"]) for g in feedback["gaps"] for r in g["reserves"]] == [
        ("运动后转场", "计划估计", 8), ("餐前准备", "计划估计", 12), ("餐后转场", "用户给出的时长", 12)]
    assert _tool_feedback("another_tool", event) is event
    assert _meal_review_receipt(feedback) == _meal_review_receipt(review)


def test_residual_and_clock_order_can_be_reversed(review):
    after = review["gaps"][1]
    after.update(start="18:15", end="19:30", minutes=60, remaining_minutes=48)
    after["reserves"][0]["remaining_minutes"] = 48
    text = FIRST + PREP + "17:15吃完到18:15排练相隔60分钟，扣掉你说的步行12分钟，最多剩48分钟。"
    assert valid(review, text + "饭后的间隔更短。饭前的余量更少。")
    assert not valid(review, text + "饭前的间隔更短。")
    assert not valid(review, text + "饭后的余量更少。")
    assert valid(review, _meal_review_receipt(review))
