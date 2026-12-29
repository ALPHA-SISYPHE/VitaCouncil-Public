"""转场只按有依据的方向署名。任何来源修正都不能改变已核算的占用。"""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from agents.fitness_solo import _summary
from agents.live_fitness import (_meal_review_receipt, _upstream_findings, execute_tool, reviewed_meal_schedule)
from core.coordinator import _before_appointments
from tests.test_fitness_followup import DAYS, MENU, continuation, offline
from tests.test_live_fitness import MONDAY, call, profile, run_live
from tests.test_live_runtime import NativeCompletion
from tests.test_team_continuity import _payload
from tests.test_v3_activity_calendar import COURT, PLAN, SLOTS, _context, _entry, _request as commit, _verified
from tests.test_v31_activity import REVIEW, _native, _request
from tests.test_v31_coach_group import _schedule_args, cited, dinner, recalculate
from tests.test_v31_coach_transition_margins import _answers, checked
from tools.activity_timing import check_transitions, timing_for, transition_overview, transition_source


DAY = "2027-02-02"
NEXT = "2027-02-03"


def _rule(quote, before=10, after=10, *, scope="dinner", day=DAY):
    return dict(scope=scope, date=day, source="user", quote=quote, before_min=before, after_min=after)


def _sources(rules, day=DAY, scope="dinner"):
    rule = timing_for(rules, day, scope)
    return [transition_source(rule, side) for side in ("before", "after") if rule.get(side + "_min")]


@pytest.mark.parametrize("scope,quote,before,after,expected", [
    ("dinner", "吃完还要走十分钟去会场", 10, 10, ["estimate", "user"]),
    ("dinner", "饭前先给我留10分钟排队", 10, 10, ["user", "estimate"]),
    ("lunch", "午餐后要走十五分钟", 5, 15, ["estimate", "user"]),
    ("lunch", "午饭前预留八分钟，吃完再留一刻钟", 8, 15, ["user", "user"]),
    ("breakfast", "早餐前后各留十分钟", 10, 10, ["user", "user"]),
    ("breakfast", "早餐前二十分钟，早餐后半小时", 20, 30, ["user", "user"]),
    ("dinner", "吃完要走十五分钟", 15, 10, ["estimate", "estimate"]),
    ("dinner", "午饭后要走十分钟", 10, 10, ["estimate", "estimate"]),
    ("dinner", "只需要走十分钟", 10, 10, ["estimate", "estimate"]),
    ("dinner", "餐后不用走十分钟", 10, 10, ["estimate", "estimate"]),
    ("dinner", "餐前10分钟，餐后10分钟", 10, 10, ["user", "user"]),
    ("dinner", "我吃完得走十分钟", 0, 10, ["user"]),
    ("dinner", "我吃完得走十分钟", 10, 0, ["estimate"]),
    ("exercise", "散步前需要十分钟", 10, 10, ["user", "estimate"]),
    ("exercise", "我跑完要洗澡十分钟", 10, 10, ["estimate", "user"]),
    ("exercise", "运动前后各十分钟", 10, 10, ["user", "user"]),
    ("exercise", "训练前赶路一个半小时", 90, 90, ["user", "estimate"]),
    ("exercise", "锻炼后要一小时十五分钟", 15, 75, ["estimate", "user"]),
    ("exercise", "去场馆12分钟，换洗回家16分钟。", 12, 16, ["user", "user"]),
    ("exercise", "餐后步行十分钟", 10, 10, ["estimate", "estimate"]),
    ("dinner", "锻炼结束之后要走十分钟", 0, 10, ["estimate"]),
    ("exercise", "我在家直接开始", 0, 0, []),
])
def test_evidence_is_bound_to_each_quantity_and_direction(scope, quote, before, after, expected):
    raw = [_rule(quote, before, after, scope=scope)]
    rows = check_transitions(raw, [DAY], [quote])
    assert _sources(rows, scope=scope) == expected
    assert check_transitions(rows, [DAY], (), previous=rows) == raw
    assert quote not in str(transition_overview(rows))
    rule = timing_for(rows, DAY, scope)
    assert [rule["before_min"], rule["after_min"]] == [before, after]
    with pytest.raises(ValueError):
        check_transitions([{**raw[0], "sources": {"before": "user"}}], [DAY], [quote])


def test_daily_scope_remains_independent_of_the_other_days_and_meals():
    shared = dict(scope="dinner", source="estimate", before_min=10, after_min=0)
    first = _rule("需要走十分钟")
    other = _rule("周三晚饭前先留十分钟", day=NEXT)
    rows = [shared, first, other]
    snapshot = deepcopy(rows)
    for rules in (rows, rows[::-1]):
        assert _sources(rules) == ["estimate", "user"]
        assert _sources(rules, NEXT) == ["user", "estimate"]
        assert _sources(rules, "2027-02-04") == ["estimate"]
        assert _sources(rules, scope="lunch") == []
    assert _sources([_rule("2月3日晚饭后走十分钟")]) == ["estimate", "estimate"]
    assert _sources([_rule("周二晚饭前留十分钟，周三晚饭后留十分钟")]) == ["user", "estimate"]
    assert rows == snapshot


@pytest.mark.parametrize("quote", [
    "去会场", "按前面的时间算", "活动转场需要留些时间", "这段路我平时走得快", "请照原安排",
    "十分钟不是我的要求", "请帮我留些准备时间", "开会八分钟", "运动后步行回家八分钟",
    "晚饭后独立散步八分钟", "晚饭后快走八分钟", "晚饭后跑步八分钟", "吃饭用八分钟",
    "饭后八分钟不对", "别给饭后留八分钟", "我没说吃完要走八分钟", "餐后八分钟我说错了",
    "饭后八分钟已经取消", "饭后八分钟改成十二分钟", "午餐后走八分钟", "3号晚餐后走八分钟",
    "周三要开会，晚饭后走八分钟", "周三训练后五分钟晚餐后留八分钟", "饭后走八分钟吗？",
    "我不走八分钟", "晚饭后散步要花八分钟", "饭后八分钟不算路程", "饭后八分钟是散步时间",
    "晚饭后走八分钟，但取消了", "晚餐后八分钟已经撤销", "晚饭前和饭后共八分钟",
    "晚餐后走八分钟这个时间说错了", "饭后八分钟不是路程", "晚餐后要给我预留八分钟吗",
])
def test_unconfirmed_text_does_not_turn_a_daily_difference_into_a_user_request(quote):
    rows = [dict(scope="dinner", source="estimate", before_min=10, after_min=0), _rule(quote, 10, 8)]
    raw = deepcopy(rows)
    for checked_rows in (check_transitions(rows, [DAY], [quote]), check_transitions(rows, [DAY], (), previous=rows)):
        assert _sources(checked_rows) == ["estimate", "estimate"]
        assert checked_rows == raw
    assert rows == raw


def test_only_a_previously_verified_redacted_record_can_establish_one_legacy_override():
    quote = "已脱敏的通勤时间凭据"
    shared = dict(scope="exercise", source="estimate", before_min=12, after_min=5)
    rows = [shared, _rule(quote, 12, 9, scope="exercise")]
    current = check_transitions(rows, [DAY], [quote])
    prior = check_transitions(rows, [DAY], (), previous=rows)
    assert _sources(current, scope="exercise") == ["estimate", "estimate"]
    assert _sources(prior, scope="exercise") == ["estimate", "user"]
    assert prior == rows == current
    assert quote not in str(transition_overview(prior))
    unsupported = [rows[-1]]
    assert _sources(check_transitions(unsupported, [DAY], (), previous=unsupported),
                    scope="exercise") == ["estimate", "estimate"]


@pytest.mark.parametrize("quote,before,after,expected", [
    ("周二饭前十分钟周三饭后十分钟", 10, 10, ["user", "estimate"]),
    ("2月3日饭前十分钟，2月2日饭后十分钟", 10, 10, ["estimate", "user"]),
    ("晚饭后十分钟不对，改为八分钟", 8, 10, ["estimate", "estimate"]),
    ("晚饭后十分钟不对，改为八分钟", 10, 8, ["estimate", "user"]),
    ("晚饭后不需要十分钟而是八分钟", 8, 10, ["estimate", "estimate"]),
    ("晚饭后不是十分钟，是八分钟", 10, 8, ["estimate", "user"]),
    ("饭前八分钟不是饭后八分钟", 8, 8, ["user", "estimate"]),
    ("晚饭后走十分钟去教室，周三改为八分钟", 8, 10, ["estimate", "user"]),
    ("晚饭后步行十分钟去会场，另排一段独立散步十分钟", 10, 10, ["estimate", "user"]),
    ("晚餐前留10分钟，晚饭后留10分钟，饭后改为8分钟", 10, 10, ["user", "estimate"]),
    ("去食堂先留十分钟，吃完步行十分钟去教室", 10, 10, ["user", "user"]),
    ("晚餐前留十分钟训练结束后留十分钟", 10, 10, ["user", "estimate"]),
    ("晚餐后步行八分钟去会场，另安排散步十分钟", 10, 8, ["estimate", "user"]),
    ("餐后走八分钟去教室，运动后留八分钟", 8, 8, ["estimate", "user"]),
    ("晚饭后步行八分钟去教室", 8, 8, ["estimate", "user"]),
    ("餐前和餐后各留八分钟", 8, 8, ["user", "user"]),
])
def test_date_correction_and_event_anchors_follow_the_quantity(quote, before, after, expected):
    rows = [_rule(quote, before, after)]
    assert _sources(rows) == expected


@pytest.mark.parametrize("quote", ["训练十分钟", "晚饭后散步十分钟", "快走十分钟", "跑步十分钟", "会议十分钟"])
def test_activity_duration_is_not_a_transfer(quote):
    assert _sources([_rule(quote, 0, 10, scope="exercise")], scope="exercise") == ["estimate"]


def test_equal_amounts_are_not_interchangeable_in_the_receipt_or_summary(checked):
    plan = checked["plan"]
    rules = plan.planning_audit["constraints"]["transitions"]
    rules[1]["before_min"] = 10
    rules.append(_rule("晚餐吃完还要走十分钟去会场", day=checked["day"]))
    prior = deepcopy(plan)
    review = reviewed_meal_schedule(**checked)
    assert plan == prior
    before, after = review["gaps"]
    assert [r["source"] for r in before["reserves"]] == ["estimate", "estimate"]
    assert after["reserves"][0]["source"] == "user"
    assert (before["remaining_minutes"], after["remaining_minutes"]) == (25, 5)
    receipt = _meal_review_receipt(review)
    assert "餐前准备按计划预留 10 分钟" in receipt and "餐后转场按你给的时间预留 10 分钟" in receipt
    assert _answers(review, receipt)
    for old in ("按你给的时间预留", "按你预留的", "按您指定的时间预留", "按用户要求预留"):
        assert not _answers(review, receipt.replace("餐前准备按计划预留", "餐前准备" + old))


@pytest.mark.parametrize("valid", [True, False])
def test_published_review_preserves_query_replay_and_does_not_rewrite_history(monkeypatch, recalculate, valid):
    p, context = recalculate
    p.raw_text = "@行动教练 散步到吃饭、吃完去组会分别有多少时间？先别改。"
    context.memory_hints["team_assignment"]["ask_only"] = True
    args = _schedule_args(recalculate)
    args["meal"].scene = "canteen"
    rules = [dict(scope="exercise", source="estimate", before_min=5, after_min=10),
             dict(scope="dinner", source="estimate", before_min=10, after_min=0),
             _rule("吃完要步行十分钟去会场", day=args["day"])]
    context.memory_hints["follow_up_activity_basis"]["constraints"]["transitions"] = rules
    before = deepcopy(context)
    reply = ("散步后到晚饭相隔45分钟，扣掉估计的运动后缓冲10分钟，再扣掉"
             + ("估计的" if valid else "你预留的") + "餐前10分钟，最多能歇25分钟。"
             "晚饭后到组会相隔15分钟，按你给的时间预留10分钟，最多还剩5分钟。")
    result, manager = _native(monkeypatch, recalculate, NativeCompletion(tool_calls=[
        _request("retained", REVIEW, dict(action="retain", quote=p.raw_text))]), NativeCompletion(reply))
    assert context == before and manager.native_calls == 2
    shown = _payload(manager.messages[0], "行动上下文")["published_activity_review"]["constraints"]
    assert shown["transitions"][-1]["sources"] == {"before": "estimate", "after": "user"}
    assert "quote" not in shown["transitions"][-1]
    review = json.loads(manager.messages[1][-1]["content"])["meal_review"]
    assert _answers(review, reply) is valid
    assert result.message_source == ("expert" if valid else "tool")
    assert result.chat_message == (reply if valid else _meal_review_receipt(review))
    assert result.structured_artifact.planning_audit["changed_dates"] == []
    assert result.structured_artifact.planning_audit["constraints"]["transitions"] == rules
    assert _answers(review, result.chat_message)


@pytest.mark.parametrize("before", [False, True])
def test_conflict_and_coordinator_only_credit_the_supported_side(dinner, before):
    p, context = dinner
    p.fixed_schedule[0].start_time = "17:35"
    source = context.latest_artifacts[MENU]
    days = source.structured_artifact.daily_plans
    rule = _rule("晚餐前留十分钟" if before else "吃完饭要走十分钟", day=DAYS[-1])
    conflicts, _, _ = _upstream_findings(p, context, [DAYS[-1]], source, [], meal_times_only=True,
                                         transitions=[rule])
    issue, = conflicts
    assert issue.timing_issue["needed_min"] == 10
    assert ("按你给的时间" in issue.description) is not before
    state = SimpleNamespace(mode="dynamic", eval_mode=False, entry_profile={"interactive": True}, profile=p,
                            published_activity_basis={"constraints": {"transitions": [rule]}})
    rows = _before_appointments(state, {DAYS[-1]: days[DAYS[-1]]})
    assert rows[0]["预留分钟"] == 10
    assert rows[0]["预留依据"] == ("计划估计" if before else "用户说明")


def test_exercise_query_commit_and_solo_summary_use_the_same_edges_without_changing_time():
    raw = "训练结束后洗澡要十二分钟。"
    p, context = profile(raw_text=raw), _context()
    rule = _rule(raw, 12, 12, scope="exercise", day=MONDAY)
    query = dict(dates=[MONDAY], duration_min=35, scene="court", transitions=[rule])
    answer = execute_tool(SLOTS, query, p, context, state={})
    assert answer["transitions"][0]["sources"] == {"before": "estimate", "after": "user"}
    assert raw not in str(answer)
    inputs = commit(_entry("18:20", minutes=35), constraints={**COURT, "transitions": [rule]})
    result, _, _ = run_live(p, context, call(SLOTS, query), call(PLAN, inputs), "已核对。")
    assert _verified(p, context, result)
    first = result.structured_artifact.exercise_sessions[0]
    assert first.guide["before_min"] == first.guide["after_min"] == 12
    text = _summary(result.structured_artifact, p)
    assert "活动前按计划估计预留 12 分钟" in text and "结束后按你给的时间预留 12 分钟" in text
