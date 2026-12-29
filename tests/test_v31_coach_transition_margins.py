"""餐位交接保留客观时差、逐项预留和余量。仅使用离线原生传输替身。"""
from copy import deepcopy
import json

import pytest

from agents.live_fitness import _grounded_meal_answer, _meal_review_receipt, reviewed_meal_schedule
from core.schemas import ScheduleSlot
from tests.test_fitness_followup import DAYS, continuation, offline
from tests.test_live_runtime import NativeCompletion
from tests.test_v31_activity import REVIEW, _native, _request
from tests.test_v31_coach_group import RECALCULATED, _schedule_args, cited, dinner, recalculate


CHECK = "散步后有45分钟，扣计划预留的10分钟转场最多剩35分钟，再扣取餐预留15分钟按计划余20分钟。饭后到组会只有15分钟，预留10分钟后约余5分钟，实际路程还要确认。"
ORIGINAL = ("散步结束到开饭能歇 45 分钟（16:20–17:05），吃完到组会还有 15 分钟（17:35–17:50）。"
            "餐后这段更紧，如果需要赶路，记得留出路程时间，原计划不改。")
CLOCK = ("周二，按最新时间核算：\n\n"
         "- 散步结束 → 开饭（16:20–17:05）：**45 分钟**\n"
         "- 晚饭结束 → 组会开始（17:35–17:50）：**15 分钟**\n\n"
         "饭后这段更紧，还要算上去组会的路程。\n\n只核算时间，原计划不变。")
RULES = [
    dict(scope="exercise", source="estimate", before_min=5, after_min=10),
    dict(scope="dinner", source="estimate", before_min=15, after_min=10),
]


def _answers(check, text):
    return _grounded_meal_answer(text, check, DAYS[0], require_intervals=True)


@pytest.fixture
def checked(recalculate):
    args = _schedule_args(recalculate)
    args["meal"].scene = "canteen"
    args["plan"].exercise_sessions[0].guide.update(before_min=5, after_min=10)
    args["plan"].planning_audit = dict(constraints=dict(transitions=deepcopy(RULES)))
    return args


@pytest.mark.parametrize("answer,valid", [
    (CHECK, True), (RECALCULATED, True), (ORIGINAL, False),
    ("散步结束到开饭有45分钟，饭后到组会15分钟，路程就是10分钟。", False),
])
def test_retention_passes_the_same_clock_differences_and_reserves_without_an_extra_call(
        monkeypatch, recalculate, answer, valid):
    profile, ctx = recalculate
    profile.raw_text = "@行动教练 走完离开饭能歇多久？吃完到组会还剩多久，哪段紧？不改。"
    ctx.memory_hints["team_assignment"]["ask_only"] = True
    ctx.memory_hints["follow_up_activity_basis"]["constraints"]["transitions"] = deepcopy(RULES)
    _schedule_args(recalculate)["meal"].scene = "canteen"
    before = deepcopy(ctx)
    result, manager = _native(monkeypatch, recalculate, NativeCompletion(tool_calls=[
        _request("retained", REVIEW, dict(action="retain", quote=profile.raw_text))]), NativeCompletion(answer))
    assert ctx == before and manager.native_calls == 2 and not manager.text_messages
    assert "commit_fitness_plan" not in {v["function"]["name"] for v in manager.options[0]["tools"]}
    checked = json.loads(manager.messages[1][-1]["content"])["meal_review"]
    assert [(r["minutes"], r["remaining_minutes"]) for r in checked["gaps"]] == [(45, 20), (15, 5)]
    assert result.structured_artifact.planning_audit["changed_dates"] == []
    assert not result.conflicts
    assert (result.meal_answer_check == "verified") is valid
    if valid:
        assert result.message_source == "expert" and result.chat_message == answer
    else:
        assert result.message_source == "tool" and result.chat_message == _meal_review_receipt(checked)
        assert all(t in result.chat_message for t in (
            "45 分钟", "35 分钟", "20 分钟", "15 分钟", "5 分钟", "饭后的间隔更紧", "路程"))
        assert _answers(checked, result.chat_message)


@pytest.mark.parametrize("answer", [
    CHECK, RECALCULATED, CLOCK,
    "散步结束到开饭有45分钟，扣除运动后的10分钟预留，最多还有35分钟。吃完到组会间隔15分钟，按计划还剩5分钟，实际路程未知。",
    "散步结束到开饭有45分钟，按计划给运动后留出10分钟，最多剩35分钟；再预留15分钟取餐，按这个估计最多能休息20分钟。晚餐结束到组会有15分钟，饭后预留10分钟，约余5分钟，实际路程还未知。",
    "散步到开饭共45分钟，扣除预留10分钟最多剩35分钟，取餐还要另外算。饭后到组会相隔15分钟，路程未确认。",
    "晚饭后到组会间隔15分钟，计划预留10分钟，约余5分钟。散步到晚餐相隔45分钟，按计划最多可休息20分钟。",
    "散步结束到开饭相隔45分钟，估计最多能歇20分钟。吃完到组会有15分钟，实际路程还不清楚。",
])
def test_correct_explanations_are_preserved_without_text_matching(checked, answer):
    original = deepcopy(checked)
    schedule = reviewed_meal_schedule(**checked)
    assert checked == original
    assert _answers(schedule, answer)


@pytest.mark.parametrize("answer", [
    ORIGINAL,
    "散步结束到开饭有45分钟可以休息，晚饭后到组会还有15分钟。",
    "散步到开饭相隔45分钟，可以全部用来休息。晚饭后到组会还有15分钟。",
    "散步到开饭能休45分钟。晚饭后到组会还有15分钟。",
    "散步到开饭相隔45分钟，预留10分钟，最多能歇35分钟。晚饭后到组会还有15分钟。",
    "散步到开饭相隔45分钟。晚饭后到组会还有15分钟，取餐预留10分钟，最多剩5分钟。",
    "散步到开饭相隔45分钟，晚饭后到组会还有15分钟，去会场只需15分钟。",
    "散步到晚饭有45分钟，饭后到组会能歇15分钟。",
    "散步到晚饭最多能休息45分钟，饭后到组会15分钟。",
    "散步结束到开饭间隔45分钟，最多能歇35分钟。晚饭结束到组会还有15分钟。",
    "散步后到开饭有45分钟，按你说的路程预留10分钟。饭后到组会还有15分钟。",
    "散步到开饭相隔45分钟，转场10分钟。饭后到组会有15分钟，路程只要10分钟。",
    "散步结束到开饭相隔45分钟，扣掉预留10分钟，最多剩45分钟。饭后到组会15分钟。",
    "散步到开饭有45分钟，扣掉运动后预留15分钟，最多剩20分钟。饭后到组会15分钟。",
    "散步到开饭有45分钟，扣掉预留10分钟，最多剩5分钟。饭后到组会15分钟。",
    "散步后到晚饭有45分钟，预留10分钟，最多剩35分钟。饭后到组会预留10分钟，最多剩5分钟。",
    CHECK.replace("最多剩35", "最多剩15"), CHECK.replace("预留15分钟按计划", "预留10分钟按计划"),
    CHECK.replace("余5分钟", "余35分钟"), CHECK.replace("扣计划预留", "扣你说的"),
    CHECK.replace("按计划余20", "保证能休息20"), CHECK.replace("实际路程还要确认", "路程就是10分钟"),
])
def test_no_assumed_route_or_clock_for_rest_even_if_numbers_appear_elsewhere(checked, answer):
    assert not _answers(reviewed_meal_schedule(**checked), answer)


@pytest.mark.parametrize("text,valid", [
    ("散步后到开饭相隔45分钟，扣掉计划预留的10分钟转场和15分钟取餐，最多能歇20分钟。饭后到组会相隔15分钟，扣除预留的10分钟路程，最多剩5分钟，实际要看路程。", True),
    ("散步结束到开饭有 45 分钟（16:20–17:05）。扣除预留的 10 分钟转场、15 分钟餐前准备，估计最多能歇 20 分钟。吃完到组会只有 15 分钟，按计划预留 10 分钟赶路，最多剩下 5 分钟。", True),
    ("散步后到开饭有45分钟，按计划预留10分钟转场、15分钟取餐，最多能歇20分钟。饭后到组会只有15分钟，预留10分钟赶路后，还剩约5分钟，能否赶到要看路程。", True),
    ("散步到开饭相隔45分钟，按计划预留10分钟转场和15分钟取餐，估计最多能歇20分钟。饭后到组会相隔15分钟，按计划预留10分钟转场，最多还剩5分钟。", True),
    ("散步到开饭间隔45分钟，运动后转场和餐前准备共预留25分钟，最多能歇20分钟。饭后到组会相隔15分钟，按计划预留10分钟转场，最多还剩5分钟。", True),
    ("饭后更紧。散步 16:20 结束，17:05 开饭，共45分钟。按计划扣除运动后转场10分钟和餐前准备15分钟，最多歇20分钟。17:35 吃完到 17:50 组会有15分钟，再扣预计10分钟赶路，剩约5分钟。", True),
    ("散步后到开饭相隔45分钟，扣掉计划预留的15分钟转场和10分钟取餐，最多能歇20分钟。饭后到组会相隔15分钟，扣除预留的10分钟路程，最多剩5分钟，实际要看路程。", False),
    ("散步结束到吃饭有45分钟，吃完离组会15分钟。只能休息5分钟。", False),
    ("散步结束到吃饭有45分钟，吃完离组会15分钟。路上不用时间，可以直接去。", False),
    ("散步到开饭45分钟，按计划预留10分钟和你给的15分钟取餐，最多能歇20分钟。饭后到组会有15分钟。", False),
    ("散步到开饭45分钟，按计划给餐前准备和转场一共预留35分钟，最多能歇20分钟。饭后到组会有15分钟。", False),
    ("散步到开饭45分钟，按你的要求给餐前准备和转场一共预留25分钟，最多能歇20分钟。饭后到组会有15分钟。", False),
    ("散步到开饭45分钟，预留10分钟运动后转场和5分钟取餐，最多能歇20分钟。饭后到组会有15分钟。", False),
])
def test_joint_reserves_are_bound_to_the_same_source_and_interval(checked, text, valid):
    assert _answers(reviewed_meal_schedule(**checked), text) is valid


def test_day_specific_user_transit_wins_without_exporting_the_quote(checked):
    plan = checked["plan"]
    plan.exercise_sessions[0].guide["after_min"] = 8
    plan.planning_audit["constraints"]["transitions"].append(dict(
        date=checked["day"], scope="exercise", source="user",
        quote="用户私下补充的转场依据", before_min=5, after_min=8))
    schedule = reviewed_meal_schedule(**checked)
    first = schedule["gaps"][0]
    assert first["reserves"] == [
        dict(scope="exercise", side="after", source="user", minutes=8, remaining_minutes=37),
        dict(scope="meal", side="before", source="estimate", minutes=15, remaining_minutes=22),
    ]
    assert "用户私下补充" not in str(schedule)
    good = "散步结束到开饭有45分钟，按你给的转场预留8分钟，最多剩37分钟，另留15分钟取餐，约余22分钟。饭后到组会相隔15分钟。"
    assert _answers(schedule, good)
    assert not _answers(schedule, good.replace("预留8", "预留10"))
    assert not _answers(schedule, good.replace("另留15", "按你说的预留15"))
    assert _answers(schedule, _meal_review_receipt(schedule))


def test_one_sided_transfer_time_is_not_a_promise_that_no_queue_is_needed(checked):
    rules = checked["plan"].planning_audit["constraints"]["transitions"]
    rules.append(dict(date=checked["day"], scope="dinner", source="user",
                      quote="晚餐吃完走十分钟去开会", before_min=0, after_min=10))
    schedule = reviewed_meal_schedule(**checked)
    before, after = schedule["gaps"]
    assert before["reserves"] == [
        dict(scope="exercise", side="after", source="estimate", minutes=10, remaining_minutes=35)]
    assert after["reserves"] == [
        dict(scope="meal", side="after", source="user", minutes=10, remaining_minutes=5)]
    receipt = _meal_review_receipt(schedule)
    assert "按你给的时间预留 0 分钟" not in receipt and "按你给的时间预留 10 分钟" in receipt
    assert _answers(schedule, receipt)
    assert not _answers(schedule, receipt.replace("按计划预留 10", "按你给的时间预留 0"))


def test_only_the_adjacent_end_of_a_multi_segment_block_counts(checked):
    plan = checked["plan"]
    plan.planning_audit = {}
    last = plan.exercise_sessions[0]
    first = last.model_copy(deep=True, update=dict(start_time="15:45", end_time="16:00"))
    first.guide["after_min"] = 30
    plan.exercise_sessions.insert(0, first)
    checked["meal"].scene = None
    check = reviewed_meal_schedule(**checked)
    assert len(check["activities"]) == 1 and len(check["activities"][0]["segments"]) == 2
    first_gap, second_gap = check["gaps"]
    assert first_gap["reserves"] == [dict(scope="exercise", side="after", source="estimate",
                                           minutes=10, remaining_minutes=35)]
    assert "remaining_minutes" not in second_gap
    assert _answers(check, "训练结束到开饭有45分钟，按计划预留10分钟转场，最多能歇35分钟。饭后到组会有15分钟，路程还不清楚。")
    assert not _answers(check, "训练后到晚饭有45分钟，饭后到组会有15分钟，按计划预留10分钟转场。")


def test_exercise_after_a_meal_uses_first_segment_before_not_after(checked):
    plan = checked["plan"]
    session = plan.exercise_sessions[0]
    session.start_time, session.end_time = "19:45", "20:05"
    checked["profile"].fixed_schedule[0].start_time = "14:30"
    checked["profile"].fixed_schedule[0].end_time = "16:30"
    check = reviewed_meal_schedule(**checked)
    assert [(r["minutes"], r["remaining_minutes"]) for r in check["gaps"]] == [(35, 20), (130, 115)]
    assert check["gaps"][1]["reserves"][-1] == dict(
        scope="exercise", side="before", minutes=5, source="estimate", remaining_minutes=115)


def test_intervening_event_prevents_a_false_rest_margin(checked):
    checked["profile"].fixed_schedule.append(ScheduleSlot(
        day_of_week="Tue", start_time="16:30", end_time="16:45", label="值日", is_fixed=True))
    check = reviewed_meal_schedule(**checked)
    walk, duty, meeting = check["gaps"]
    assert walk["minutes"] == 45 and "remaining_minutes" not in walk
    assert duty["minutes"] == 20 and duty["remaining_minutes"] == 5
    assert meeting["minutes"] == 15 and meeting["remaining_minutes"] == 5
    assert not _answers(check, "散步到开饭有45分钟，按计划最多歇20分钟。饭后到组会15分钟。")


@pytest.mark.parametrize("bad", [-5, True, 0.5, "10", 99, None])
def test_invalid_or_inconsistent_guides_cannot_create_a_budget(checked, bad):
    checked["plan"].exercise_sessions[0].guide["after_min"] = bad
    check = reviewed_meal_schedule(**checked)
    assert "remaining_minutes" not in check["gaps"][0]
    assert _answers(check, RECALCULATED)
    assert not _answers(check, CHECK)


@pytest.mark.parametrize("bad", [[dict()], [None], "invalid", RULES + RULES, [
    dict(scope="exercise", before_min=5, after_min=10, source="user")]])
def test_malformed_or_unattributed_rules_do_not_supply_a_margin(checked, bad):
    checked["plan"].planning_audit["constraints"]["transitions"] = bad
    check = reviewed_meal_schedule(**checked)
    assert not any(g.get("reserves") for g in check["gaps"])
    assert _answers(check, RECALCULATED)
    assert not _answers(check, CHECK)
