"""Exercise real expert prompts and both model transports with local synthetic completions."""
import json
import socket

import pytest

from agents.fitness_followup import published_activity
from agents.live_fitness import execute_tool
from agents.live_runtime import run_model_tool_loop
from agents.medical_common import model_turn_budget
from core.model_client import ChatCompletion, ModelCallManager, install_manager
from core.schemas import BlackboardContext, ExpertId, UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_fitness_followup import DAYS, _review, _run, continuation  # noqa: F401
from tests.test_live_fitness import MONDAY, call, profile, run_live


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", raising=False)
    monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("Offline test made a network call"))


class Replies:
    model = "offline-role-fixture"

    def __init__(self, *responses, native=False):
        self.responses = iter(responses)
        self.uses_responses = native
        self.requests = []

    def complete(self, messages, *, timeout):
        assert not self.uses_responses
        return self._next(messages)

    def complete_native(self, messages, *, tools, tool_choice, response_format, timeout):
        assert self.uses_responses
        return self._next(messages)

    def _next(self, messages):
        self.requests.append(messages)
        item = next(self.responses)
        return item if isinstance(item, ChatCompletion) else ChatCompletion(item, 9, 3)


def assignment(**extra):
    return BlackboardContext(memory_hints={"team_assignment": {
        "coordinator": "VitaCouncil", "purpose": "核实当前限制是否影响这次选择",
        "remaining_calls": 5, "ask_only": True, "colleagues": [], **extra,
    }})


@pytest.mark.parametrize("expert,title,task", [
    (ExpertId.RISK_AUDITOR, "健康顾问", "复查前要弄清哪些情况？"),
    (ExpertId.NUTRITIONIST, "营养师", "在食堂怎么选配菜？"),
    (ExpertId.FITNESS_SCHEDULE, "行动教练", "晚上总想刷手机，有什么办法早点放下？"),
])
def test_single_expert_and_one_person_team_use_distinct_briefs(expert, title, task):
    client = Replies("先从最容易做到的选择开始。", "这次只说这一点。")
    service = EngineService(model_manager=ModelCallManager(client), runner=InlineRunner())
    profile = UserHealthProfile(raw_text=task, plan_start_date="2026-12-28")
    solo = service.run_single_expert(expert, profile)
    context = assignment(you=title, focus_quote=task)
    joined = service.engine._call_expert(expert, profile, context, "team-roles").result
    assert solo.expert_id == joined.expert_id == expert
    assert solo.token_usage.llm_calls == joined.token_usage.llm_calls == 1
    direct, invited = client.requests
    assert f"VitaCouncil 的{title}" in direct[0]["content"] == invited[0]["content"]
    assert all(name in direct[0]["content"] for name in ("健康顾问", "营养师", "行动教练"))
    assert any(row["content"].startswith("这次是单独交流") for row in direct)
    assert not any(row["content"].startswith("这次是团队协作") for row in direct)
    brief = next(row["content"] for row in invited if row["content"].startswith("这次是团队协作"))
    rules, data = brief.split("\n", 1)
    assert title in rules and "VitaCouncil" in rules
    assert json.loads(data) == context.memory_hints["team_assignment"]
    assert invited[-1] == direct[-1] == {"role": "user", "content": task}
    assert "其他专家将在本轮" not in str(invited) and "行动专家在同一对话读取" not in str(invited)


def run_coach(*responses, native=False, max_calls=8, guard=None, context=None):
    client = Replies(*responses, native=native)
    manager = ModelCallManager(client)
    executed = []

    def execute(name, args):
        executed.append(name)
        return {"status": "committed"}

    with install_manager(manager), manager.activate("coach"), model_turn_budget() as budget:
        answer, trace, warnings = run_model_tool_loop(
            UserHealthProfile(raw_text="中间还得留出换衣服的时间吧？"),
            context or assignment(you="行动教练", colleagues=["营养师"], ask_only=False),
            skill="合成教练", tools=[{"name": "save", "description": "offline",
                                      "parameters": {"type": "object", "properties": {}}}],
            execute=execute, expert_id=ExpertId.FITNESS_SCHEDULE, fallback="暂未核对。",
            max_calls=max_calls, post_answer_guard=guard,
        )
    assert manager.summarize("coach").llm_calls == budget.used == len(client.requests)
    assert all(row.ok and row.attempt == 1 for row in manager.records("coach"))
    return answer, trace, warnings, executed, client.requests


@pytest.mark.parametrize("draft", [
    "我代表整个团队，所有人都同意了。",
    "我是 VitaCouncil 的协调员，我来安排分工。",
    "我是营养师，今天的晚餐我改好了。",
    "**营养师**：我同意改餐。\n**行动教练**：我也同意。",
])
def test_spokesperson_impersonation_and_staged_dialogue_require_real_rewrite(draft):
    response = "我们可以把换衣服的时间也算进去。只凭餐时还不能确定能否赶上。"
    answer, trace, warnings, writes, history = run_coach(draft, response, native=True)
    assert answer == response and not warnings and not writes
    assert len(history) == 2 and history[1][-2] == {"role": "assistant", "content": draft}
    assert history[1][-1]["role"] == "system" and "行动教练" in history[1][-1]["content"]
    assert trace == [{"kind": "role_guard", "accepted": False}, {"kind": "answer", "text": response}]


@pytest.mark.parametrize("answer", [
    "我是 VitaCouncil 的行动教练。我们先把转场时间留出来。",
    "营养师说晚饭还要排队，我建议先核对供餐时间。",
    "我不能代表团队确认改餐。现在只有训练时间可以核对。",
    "营养师：晚饭时间待定。\n行动教练：我还缺出发时间。",
])
def test_citing_colleagues_and_using_we_are_not_impersonation(answer):
    result, trace, warnings, _, history = run_coach(answer)
    assert result == answer and len(history) == 1 and not warnings
    assert trace == [{"kind": "answer", "text": answer}]


@pytest.mark.parametrize("native", [False, True])
def test_speaker_rewrite_cannot_duplicate_a_previous_write(native):
    command = (ChatCompletion("", 9, 3, tool_calls=[
        {"id": "write", "type": "function", "function": {"name": "save", "arguments": "{}"}}])
        if native else '{"tool":"save","arguments":{}}')
    answer, trace, warnings, writes, history = run_coach(
        command, "我是健康顾问，已经确认了。", command, native=native)
    assert writes == ["save"] and len(history) == 3 and warnings
    assert answer == "暂未核对。" and trace[0]["result"]["status"] == "committed"
    assert trace[-1] == {"kind": "role_guard", "accepted": False}


@pytest.mark.parametrize("limit,used", [(1, 1), (8, 2)])
def test_wrong_identity_is_repaired_at_most_once_and_inside_budget(limit, used):
    draft = "我代表全体专家团来回答。"
    answer, _, warnings, _, history = run_coach(draft, draft, "不能再来一次。", max_calls=limit)
    assert answer == "暂未核对。" and warnings and len(history) == used


def test_rewording_still_passes_the_expert_business_guard():
    def guard(text, trace):
        return "缺少回执" if "已修改" in text else None

    answer, trace, warnings, writes, history = run_coach(
        "我代表专家团来回答。", "训练已修改。", "不应再重试。", guard=guard)
    assert answer == "暂未核对。" and warnings and not writes and len(history) == 2
    assert trace[-1]["kind"] == "answer_guard" and trace[-1]["reason"] == "缺少回执"


def test_role_repair_does_not_delay_an_exercise_stop():
    raw = "我现在脚踝扭伤了，一踩地就疼。"
    call = {"tool": "check_exercise_red_flags", "arguments": {
        "findings": [{"symptom": "acute_injury", "quote": "脚踝扭伤了",
                      "subject": "self", "status": "current"}],
        "ongoing": True, "exercise_triggered": False, "rest_improved": False,
    }}
    client = Replies(json.dumps(call, ensure_ascii=False), "我代表全体专家团同意继续。")
    service = EngineService(model_manager=ModelCallManager(client), runner=InlineRunner())
    profile = UserHealthProfile(raw_text=raw, plan_start_date="2026-12-28")
    result = service.engine._call_expert(ExpertId.FITNESS_SCHEDULE, profile, assignment(), "team-stop").result
    assert result.token_usage.llm_calls == len(client.requests) == 1
    assert "暂停运动" in result.chat_message and "就医" in result.chat_message
    assert not result.structured_artifact.exercise_sessions
    assert result.structured_artifact.planning_audit["red_flag_check"]["must_stop_exercise"] is True


def _read_only_tools(client):
    protocol = next(row["content"] for row in client.messages[0] if "可用工具：\n" in row["content"])
    tools = {t["name"]: t["parameters"]["properties"] for t in json.loads(protocol.split("可用工具：\n")[1])}
    assert "commit_fitness_plan" not in tools
    assert {"find_activity", "lookup_exercises", "check_available_slots", "check_exercise_red_flags"} <= tools.keys()
    assert tools["estimate_activity"]["action"]["enum"] == ["estimate"]
    return tools


def _walk():
    return {"scope": "single", "knee_injury": False,
            "constraints": {"scene": "outdoor", "equipment": "none", "intensity": "low"},
            "sessions": [{"date": MONDAY, "start_time": "10:00", "exercise": "快走", "duration_min": 10}]}


def test_team_consultation_cannot_create_a_workout_even_via_direct_tool_execution():
    p = profile(raw_text="把十点到十点半留给散步合适吗？")
    ctx, state = assignment(), {}
    blocked = execute_tool("commit_fitness_plan", _walk(), p, ctx, state=state)
    assert blocked["status"] == "tool_error" and blocked["detail_codes"] == ["state_blocked"]
    assert not state.get("artifact")
    advice = "10:00–10:30 可以当成备选时段，我没把它写进日程。"
    result, client, _ = run_live(p, ctx, call("commit_fitness_plan", _walk()), "我已经帮你排好了。", advice)
    _read_only_tools(client)
    assert len(client.messages) == 3 and result.chat_message == advice
    assert "只答疑" in client.messages[-1][-1]["content"]
    assert not result.structured_artifact.exercise_sessions


def test_native_ask_only_batch_rejects_writes_and_still_returns_available_slots():
    p = profile(raw_text="上午还有十分钟能走走吗？别排课。")
    tools = [
        ("write", "commit_fitness_plan", _walk()),
        ("read", "check_available_slots", {"dates": [MONDAY], "duration_min": 10}),
    ]
    calls = [{"id": key, "type": "function", "function": {
        "name": name, "arguments": json.dumps(args, ensure_ascii=False)}} for key, name, args in tools]
    advice = "上午有时间，可以先走十分钟。"
    client = Replies(ChatCompletion("", 9, 3, tool_calls=calls), advice, native=True)
    service = EngineService(model_manager=ModelCallManager(client), runner=InlineRunner())
    result = service.engine._call_expert(ExpertId.FITNESS_SCHEDULE, p, assignment(), "coach-native").result
    receipts = [r for r in client.requests[-1] if r["role"] == "tool"]
    assert [r["tool_call_id"] for r in receipts] == ["write", "read"]
    assert [json.loads(r["content"])["status"] for r in receipts] == ["tool_error", "ok"]
    assert not result.structured_artifact.exercise_sessions and result.chat_message == advice


def test_team_consultation_never_builds_an_offline_schedule_on_model_failure():
    result, _, _ = run_live(profile(), assignment(), RuntimeError("offline failure"))
    assert result.structured_artifact.planning_audit["reason"] == "model_unavailable"
    assert not result.structured_artifact.exercise_sessions
    assert not getattr(result.structured_artifact, "activity_log", None)


@pytest.mark.parametrize("action", ["record", "correct"])
def test_estimation_stays_available_even_when_writing_activity_is_forbidden(action):
    p = profile(raw_text="羽毛球半小时能消耗多少？先不要记。", weight_kg=60)
    ctx, state = assignment(), {}
    ctx.memory_hints["calendar_today"] = MONDAY
    args = {"activity_code": "15030", "active_min": 30, "action": "estimate"}
    blocked = execute_tool("estimate_activity", {**args, "action": action, "quote": p.raw_text}, p, ctx, state=state)
    assert blocked["status"] == "tool_error" and blocked["detail_codes"] == ["state_blocked"]
    estimated = execute_tool("estimate_activity", args, p, ctx, state=state)
    assert estimated["activity"]["net_kcal"] == 141.8 and estimated["activity"]["gross_kcal"] == 173.2
    assert not state.get("artifact")
    result, client, _ = run_live(p, ctx, call("estimate_activity", args), "净消耗约 141.8 千卡。")
    _read_only_tools(client)
    assert result.chat_message == "净消耗约 141.8 千卡。"
    assert not getattr(result.structured_artifact, "activity_log", None)


@pytest.mark.parametrize("via_model", [True, False])
def test_ask_only_allows_replay_but_never_a_change_to_prior_sessions(continuation, via_model):
    p, ctx = continuation
    ctx.memory_hints.update(assignment().memory_hints)
    basis = published_activity(p, ctx, DAYS)
    changed = basis.commit_arguments()
    changed["sessions"][0]["start_time"] = "09:20"
    state = {}
    blocked = execute_tool("commit_fitness_plan", changed, p, ctx, state=state)
    assert blocked["detail_codes"] == ["state_blocked"] and not state.get("artifact")
    if via_model:
        del ctx.memory_hints["follow_up_recheck_only"]
        result, client, _ = run_live(p, ctx, _review(p, "replan"), _review(p, "retain"), "已原样复核。")
        tools = _read_only_tools(client)
        assert tools["review_published_activity"]["action"]["enum"] == ["retain", "clarify"]
        assert len(client.messages) == 3
    else:
        result = _run(p, ctx)  # Includes verify_action replay and prohibits a hidden model request.
    plan = result.structured_artifact
    assert plan.exercise_sessions == basis.activity.exercise_sessions
    assert plan.planning_audit["turn_outcome"] == "retained"
    assert plan.planning_audit["changed_dates"] == []


@pytest.mark.parametrize("team", [{"coordinator": "VitaCouncil", "ask_only": False}, {"ask_only": True}])
def test_authorized_team_and_legacy_assignment_keep_schedule_and_record_tools(team):
    ctx = BlackboardContext(memory_hints={"team_assignment": team, "calendar_today": MONDAY})
    p = profile(raw_text="帮我安排上午十点快走十分钟。")
    result, _, _ = run_live(p, ctx, call("commit_fitness_plan", _walk()), "已安排。")
    assert len(result.structured_artifact.exercise_sessions) == 1
    p = profile(raw_text="今天打了半小时羽毛球，记一下。", weight_kg=60)
    args = {"action": "record", "activity_code": "15030", "active_min": 30, "quote": p.raw_text}
    result, _, _ = run_live(p, ctx, call("estimate_activity", args), "已记录。")
    assert result.structured_artifact.activity_log[0]["net_kcal"] == 141.8
