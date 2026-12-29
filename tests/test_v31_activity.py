"""合成续问，覆盖行动教练的真实提示、工具、阻断与引擎回放，不访问模型服务。"""

from copy import deepcopy
import json

import pytest

from agents import live_runtime
from agents.fitness_followup import published_activity
from agents.live_fitness import run_live_fitness
from core.action_review import verify_action
from core.artifacts import ArtifactSlot, artifact_scope
from core.model_client import install_manager
from core.schemas import BlackboardContext, ScheduleSlot, UserHealthProfile
from tests.test_fitness_followup import ACTION, DAYS, MENU, RISK, continuation, offline
from tests.test_live_fitness import call, run_live
from tests.test_live_runtime import NativeCompletion, NativeSyntheticManager, native_call


DAY = DAYS[3]
REVIEW = "review_published_activity"
COMMIT = "commit_fitness_plan"
ANSWER = "指的是第四天的运动，早上只留十分钟坐姿踏步，其他日子不变。"
QUESTION = "第四天想改训练，还是早餐？"
REVISE = {"action": "revise", "dates": [DAY], "quote": ANSWER}
SESSION = {"date": DAY, "start_time": "09:30", "exercise": "坐姿踏步", "duration_min": 10}
PATCH = {"scope": "scoped", "sessions": [SESSION]}


@pytest.fixture
def editing(continuation):
    profile, context = continuation
    profile.raw_text = "第四天一早排得太满啦。"
    del context.memory_hints["follow_up_recheck_only"]
    context.memory_hints["team_assignment"] = {
        "coordinator": "VitaCouncil", "ask_only": False,
        "answered_question": QUESTION, "latest_user_change": ANSWER,
    }
    return profile, context


def _native(monkeypatch, editing, *responses):
    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1")
    manager = NativeSyntheticManager(responses)
    slot = ArtifactSlot(ACTION, "new_activity", 1, None)
    with install_manager(manager), artifact_scope(slot):
        result = run_live_fitness(*editing)
    if result.structured_artifact.exercise_sessions:
        assert verify_action(*editing, result, slot.approved_evidence)
    return result, manager


def _request(key, name, args):
    return native_call(key, name, json.dumps(args, ensure_ascii=False))


def _feedback(messages):
    return json.loads(messages[-1]["content"].split("\n", 1)[1])[0]["result"]


def test_native_latest_answer_authorizes_one_short_session_but_preserves_other_days(
        monkeypatch, editing, activity_delivery):
    profile, context = editing
    internal_id = "private_prior_turn_684093"
    for key in ("previous_published_turn", "follow_up_activity_basis"):
        context.memory_hints[key]["session_id"] = internal_id
    prior = published_activity(profile, context, DAYS)
    menu = deepcopy(context.latest_artifacts[MENU])
    result, manager = _native(
        monkeypatch, editing,
        NativeCompletion(tool_calls=[_request("review", REVIEW, REVISE)]),
        NativeCompletion(tool_calls=[_request("edit", COMMIT, PATCH)]),
        NativeCompletion("全周重排。"),
    )
    initial = manager.messages[0]
    assert internal_id not in str(manager.messages)
    assert context.memory_hints["previous_published_turn"]["session_id"] == internal_id
    assert published_activity(profile, context, DAYS) == prior
    assert initial[-2:] == [{"role": "assistant", "content": QUESTION}, {"role": "user", "content": ANSWER}]
    note = next(x["content"] for x in initial if x["content"].startswith("行动上下文"))
    assert json.loads(note.split("\n", 1)[1])["published_activity_review"]["quote_source"] == "latest_user_change"
    tools = {t["function"]["name"]: t["function"]["parameters"] for t in manager.options[0]["tools"]}
    assert "latest_user_change" in tools[REVIEW]["properties"]["quote"]["description"]
    assert "scoped" in tools[COMMIT]["properties"]["scope"]["enum"]
    ready = json.loads(manager.messages[1][-1]["content"])
    assert len(ready["previous_sessions"]) == 3 and ready["status"] == "ready"
    submitted, = activity_delivery.commits
    if activity_delivery.with_draft:
        assert manager.native_calls == len(manager.messages) == 3
        receipt = json.loads(manager.messages[2][-1]["content"])
        assert receipt == submitted
    else:
        assert manager.native_calls == len(manager.messages) == 2
        assert len(manager.responses) == 1 and not manager.text_messages
        receipt = submitted
    assert receipt["committed"] and [r["date"] for r in receipt["sessions"]] == [DAY]
    updated = result.structured_artifact
    assert updated.planning_audit["changed_dates"] == [DAY]
    assert updated.planning_audit["constraints"] == prior.constraints
    assert updated.planning_audit["availability_windows"] == prior.availability_windows
    assert [(s.start_time, s.end_time, s.label) for s in updated.exercise_sessions if s.date == DAY] == [
        ("09:30", "09:40", SESSION["exercise"])]
    assert [s for s in updated.exercise_sessions if s.date != DAY] == [
        s for s in prior.activity.exercise_sessions if s.date != DAY]
    assert context.latest_artifacts[MENU] == menu
    assert "全周重排" not in result.chat_message


@pytest.mark.parametrize("old", ["第四天一早排得太满啦。", QUESTION, "重排整个星期。"])
def test_old_request_assistant_question_or_history_cannot_grant_a_write(editing, old):
    result, client, _ = run_live(*editing, call(REVIEW, dict(REVISE, quote=old)),
                                 call(COMMIT, PATCH), "改好了。", "已修改。")
    error = _feedback(client.messages[1])
    assert error["detail_codes"] == ["arguments_source"] and "latest_user_change" in error["error"]
    assert not result.structured_artifact.exercise_sessions and "未改排" in result.chat_message


def test_scoped_retry_uses_the_right_index_and_finds_a_ten_minute_gap(editing):
    p, c = editing
    # 两个固定安排之间要各留五分钟转场，原可用窗口内恰好还能排十分钟。
    p.fixed_schedule = [ScheduleSlot(date=DAY, day_of_week="Sat", start_time=start, end_time=end,
                                     label="上课", is_fixed=True)
                        for start, end in [("09:00", "09:25"), ("09:45", "11:00")]]
    c.memory_hints["follow_up_activity_basis"]["changed_fields"] = ["fixed_schedule"]
    wrong = dict(PATCH, sessions=[dict(SESSION, start_time="10:05")])
    result, client, _ = run_live(
        p, c, call(REVIEW, dict(REVISE, quote=p.raw_text)), call(REVIEW, REVISE),
        call("check_available_slots", {"dates": [DAY], "duration_min": 10}),
        call(COMMIT, wrong), call(COMMIT, PATCH), "完成。",
    )
    windows = _feedback(client.messages[3])["days"][0]["available_windows"]
    assert windows == [{"start_time": "09:30", "end_time": "09:40", "latest_start_time": "09:30",
                        "max_duration_min": 10}]
    error = _feedback(client.messages[4])
    assert error["issues"][0]["index"] == 0 and "scope=scoped" in error["correction"]
    assert error["available_windows"][DAY] == windows
    assert result.structured_artifact.planning_audit["changed_dates"] == [DAY]


@pytest.mark.parametrize("damage", ["profile", "risk", "missing_meals", "latest_alert"])
def test_definitive_block_stops_after_first_tool_with_no_published_plan(editing, damage):
    _, c = editing
    if damage == "profile":
        c.memory_hints["follow_up_activity_basis"]["changed_fields"] = ["constraints"]
    elif damage == "risk":
        c.latest_artifacts[RISK].structured_artifact.contraindicated_movements.append("坐姿踏步")
    elif damage == "missing_meals":
        del c.latest_artifacts[MENU]
    else:
        c.memory_hints["team_assignment"]["latest_user_change"] += "我现在持续胸痛，呼吸困难。"
    result, client, _ = run_live(*editing, *([call(REVIEW, REVISE)] * 8))
    audit = result.structured_artifact.planning_audit
    assert len(client.messages) == 1 and not result.structured_artifact.exercise_sessions
    assert audit["reason"] == "follow_up_unconfirmed"
    assert [t["result"]["status"] for t in audit["tool_trace"]] == ["blocked"]
    assert "上限" not in str(result.uncertainties)
    if damage == "latest_alert":
        assert "暂停" in result.chat_message and "就医" in result.chat_message


def test_blocked_native_batch_keeps_the_other_receipts_and_stops(monkeypatch, editing):
    editing[1].memory_hints["follow_up_activity_basis"]["changed_fields"] = ["health_flags"]
    result, manager = _native(monkeypatch, editing, NativeCompletion(tool_calls=[
        _request("block", REVIEW, REVISE), _request("schema", COMMIT, {"bad": True}),
        _request("blocked-write", COMMIT, PATCH),
    ]))
    failures = result.structured_artifact.planning_audit["tool_trace"]
    assert [row["result"]["status"] for row in failures] == ["blocked", "not_executed", "blocked"]
    assert manager.native_calls == 1 and not result.structured_artifact.exercise_sessions


def test_native_retry_cannot_bypass_repeat_detection_with_new_call_ids(monkeypatch, editing):
    stale = dict(REVISE, quote=QUESTION)
    result, manager = _native(monkeypatch, editing, *[
        NativeCompletion(tool_calls=[_request(key, REVIEW, stale)]) for key in ("first", "second", "third")])
    assert manager.native_calls == 2
    assert "未改排" in result.chat_message and not result.structured_artifact.exercise_sessions


def test_spoken_correction_preserves_unrelated_safety_context_for_the_coach(monkeypatch):
    # 服务层已按来源剔除依赖旧读数的意见。口语读数脱敏不应再删掉独立安全限制。
    raw = "之前记错了，请撤回尿酸397，训练还是按原来的吗？"
    i = raw.index("397")
    profile = UserHealthProfile(raw_text=raw).model_copy(update={"withdrawn_lab_span": [i, i + 3]})
    caution = "上轮踝部限制仍待复核"
    context = BlackboardContext(memory_hints={
        "previous_published_turn": {"session_id": "private_owner", "risk": {"redlines": [caution]}},
        "follow_up_history": [{"role": "assistant", "content": "周末场地还没确定。"}],
    })
    messages = []
    monkeypatch.setattr(live_runtime, "supports_native_tools", lambda: False)
    monkeypatch.setattr(live_runtime, "budgeted_call", lambda payload: messages.extend(payload) or "先核对限制。")
    live_runtime.run_model_tool_loop(profile, context, skill="合成行动教练", tools=[], expert_id=ACTION,
                                     execute=lambda *_: pytest.fail("unexpected tool"), fallback="未核实")
    assert caution in str(messages) and "周末场地" in str(messages)
    assert all(t not in str(messages) for t in ("397", "withdrawn_lab_span", "private_owner"))
    assert profile.raw_text == raw
