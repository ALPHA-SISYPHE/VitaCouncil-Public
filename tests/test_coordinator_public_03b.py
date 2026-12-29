"""日常群聊的交付上下文。模型由本地脚本代替，检查真实调用边界、复核和回退。"""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from core import coordinator as co
from core.isolation import isolation_status
from tests.test_coordinator import FOOD, MOVE, Remote, _receipt, _scope, offline
from tests.test_v31_referenced_activity_interval import _turn


def _request(client):
    writer = [messages for role, messages in client.seen if role == "writer"]
    system, request = writer[-1]
    return system["content"], json.loads(request["content"])


def test_group_consultation_preserves_both_contributions_and_one_writer_call():
    client = Remote()
    text = "我不想错过早班车，晨跑容易耽误吃早餐，怎么取舍？先不排计划。"
    client.facts = [_scope(text, MOVE, FOOD, ask_only=True)]
    client.roles[MOVE] = ["别为了跑步误车，早上时间紧就把跑步挪到下班后。"]
    client.roles[FOOD] = ["早餐可以提前准备，别为了赶车空腹出门。"]
    answer = "早上把时间留给早餐和通勤。跑步挪到下班后，就不用在吃饭和赶车之间二选一。"
    client.replies = [_receipt(answer)]
    trace = client.begin(client.service(), text)
    system, request = _request(client)
    assert client.order == ["entry", MOVE, FOOD, "writer"]
    assert trace.final_plan.reply_source == "team_model" and trace.final_plan.summary_markdown == answer
    assert request["群内已有"] == {"行动教练": "专业发言", "营养师": "专业发言"}
    assert set(request["同事依据"]) == set(request["群内已有"])
    assert "下班后" in str(request["同事依据"]["行动教练"])
    assert "提前准备" in str(request["同事依据"]["营养师"])
    assert "综合咨询" in system and "别再复述共同前提" in system
    assert "同事的发言已在群里" not in system


def test_group_skill_does_not_replace_reception_or_course_delivery():
    reception, delivery = co._skill()
    group_reception, group_delivery = co._skill(group=True)
    assert reception == group_reception
    assert "同事的发言已在群里" in delivery
    assert "接续一段群聊" in group_delivery and "接续一段群聊" not in delivery + reception


@pytest.mark.parametrize("condition", ["missing", "review_only", "version", "author", "text", "review",
                                        "invalidated", "degraded", "no_model", "unverified", "clinical"])
def test_hidden_or_unavailable_artifact_is_never_described_as_a_public_contribution(condition):
    text = {"unverified": "我已经帮你预约了门诊。", "clinical": "诊断为糖尿病。"}.get(condition, "可以提前准备早餐。")
    row = SimpleNamespace(expert_id=FOOD, artifact_version=2, artifact_id="reply", chat_message=text,
                          message_source="review" if condition == "review" else "expert", conflicts=[],
                          structured_artifact=SimpleNamespace(), token_usage=SimpleNamespace(
                              llm_calls=0 if condition == "no_model" else 1))
    payload = dict(artifact_id=row.artifact_id, expert_id=MOVE if condition == "author" else FOOD,
                   artifact_version=1 if condition == "version" else 2, review_only=condition == "review_only",
                   chat_message="不匹配的发言" if condition == "text" else text)
    state = SimpleNamespace(artifacts=[row], entry_profile={}, published_menu_id=None,
                            progress=SimpleNamespace(degraded={FOOD} if condition == "degraded" else set(), failed=set()),
                            invalidated_artifacts={"reply"} if condition == "invalidated" else set(),
                            events=[] if condition == "missing" else [SimpleNamespace(
                                type="expert_message", payload=payload)])
    scope = {"核对": {"meals": 0, "activities": 0}, "同事依据": {"营养师": {"判断": ["仅投影核准内容"]}}}
    request = co._group_context(state, {}, scope)
    assert request["群内已有"] == {}
    assert text not in str(request) and "不匹配的发言" not in str(request)


@pytest.mark.parametrize("writer, expected", [
    ("早餐08:00结束，10:00开始快走，中间隔了120分钟。", "team_model"),
    ("早餐08:00结束，10:00开始快走，中间能休息120分钟。", "checked_summary"),
    (TimeoutError(), "checked_summary"),
])
def test_read_only_clock_keeps_the_review_and_discloses_a_failed_summary(writer, expected):
    state, client, prior = _turn(answer="早餐和快走只相隔30分钟。", writer=writer)
    system, request = _request(client)
    assert request["群内已有"] == {"行动教练": "工具核算"}
    assert "只读核时" in system and "举例优先给整场" not in system
    assert "excerpt" not in request["引用定位（不是本轮事实或修改授权）"]
    assert state.final_plan.reply_source == expected
    assert state.final_plan.meal_plan == prior.final_plan.meal_plan
    assert state.final_plan.exercise_and_schedule == prior.final_plan.exercise_and_schedule
    assert client.order.count("writer") == (2 if isinstance(writer, str) and expected == "checked_summary" else 1)
    if expected == "checked_summary":
        text = state.final_plan.summary_markdown
        assert "没能完成综合整理" in text and "120 分钟" in text and "能休息" not in text
    isolated = isolation_status(state.conflicts, state.evidences, state.judgments)
    task, scope = co._projection(state, state.final_plan, isolated)
    original = deepcopy((task, scope))
    projected = co._group_context(state, task, scope)
    assert original == (task, scope)
    assert "activity_blocks" in scope["核对"] and "activity_blocks" not in request["核对"]
    for key in ("cited_schedule", "meals", "activities", "pending", "safety", "check", "waiting_for", "unavailable"):
        assert projected["核对"][key] == request["核对"][key] == scope["核对"][key]


def test_delivery_prioritises_unresolved_and_safety_over_rearrangement():
    facts = {"revisions": ["保留原餐位。"], "before_appointments": [{"剩余分钟": 6}], "meals": 1, "activities": 1}
    assert "实际差异" in co._group_focus(facts, {})
    assert "还不能确定" in co._group_focus({**facts, "pending_time": ["待确认"]}, {})
    for key in ("exercise_stop", "paused", "planning_cancelled", "unverified_activity_interval"):
        assert not co._group_focus({**facts, key: True}, {})


def test_amendment_keeps_accompanying_evidence_but_leads_with_the_reviewed_changes():
    state = SimpleNamespace(artifacts=[], events=[], entry_profile={})
    facts = {"meals": 6, "activities": 2, "sample_meals": [{"time": "07:15–07:45"}],
             "revisions": ["只动了第一天的晚餐。"], "before_appointments": [{"剩余分钟": 4}],
             "safety": ["保留原限制。"], "pending": []}
    initial = deepcopy(facts)
    request = co._group_context(state, {}, {"核对": facts, "同事依据": {}})
    assert facts == initial == request["核对"]
    assert list(facts) == list(initial)
    order = list(request["核对"])
    priority = ["safety", "revisions", "before_appointments", "sample_meals"]
    assert [key for key in order if key in priority] == priority


def test_a_shared_interval_size_does_not_mean_a_shared_context():
    schedule = {"gaps": [{"side": "before", "minutes": 12}, {"side": "after", "minutes": 12}]}
    assert "不能漏掉一段" in co._group_focus({"cited_schedule": schedule}, {})
    pair = {"gaps": [schedule["gaps"][0]], "activity_interval": True}
    assert "两个端点" in co._group_focus({"cited_schedule": pair}, {})


@pytest.mark.parametrize("claim", ["", "食堂肯定开餐。", "我已经核实食堂供餐。"])
def test_read_only_review_keeps_unverified_canteen_boundary_without_sending_a_second_note(monkeypatch, claim):
    from tests import test_v31_referenced_activity_interval as interval

    week = interval._week

    def menu(quote):
        command = week(quote)
        for meal in command["arguments"]["meals"]:
            meal["scene"] = "canteen"
        return command

    monkeypatch.setattr(interval, "_week", menu)
    fixed = dict(day_of_week="Sat", date=interval.DAY, start_time="06:20", end_time="06:55",
                 is_fixed=True, label="晨读")
    reply = "早餐08:00结束，10:00开始快走，中间隔了120分钟。"
    state, client, prior = _turn(answer="早餐和快走只相隔30分钟。", writer=reply + claim, fixed=[fixed])
    plan = state.final_plan
    assert prior.final_plan.canteen_checks == plan.canteen_checks
    assert "问过食堂" in prior.final_plan.summary_markdown and "问过食堂" not in plan.summary_markdown
    assert state.entry_profile["reference_read_only"] and not co.needs_canteen_note(state, plan)
    if claim:
        assert plan.reply_source == "checked_summary" and claim not in plan.summary_markdown
        assert "没能完成综合整理" in plan.summary_markdown and "120 分钟" in plan.summary_markdown
        assert client.order.count("writer") == 2
    else:
        assert plan.reply_source == "team_model" and plan.summary_markdown.startswith(reply)
        assert client.order.count("writer") == 1
    system, request = _request(client)
    assert request["核对"].get("canteen_unconfirmed") is True
    assert "canteen_check_count" not in request["核对"]
    assert "系统会附上具体餐次" not in system
