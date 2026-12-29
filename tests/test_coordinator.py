"""3.1 产品策略。只替换远端模型，真实图、专家、工具、复核、账本及本地历史。"""
from __future__ import annotations

import json
import socket
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from core.model_client import ChatCompletion, ModelCallManager
from core.mock_experts import MockRegistry
from core.schemas import ExpertId, UserHealthProfile
from core.service import EngineService, InlineRunner
from eval.cases import get_cases
from tests.test_team_continuity import DAYS, FIRST, START, _command, _edit, _payload, _trace, _week
from tests.test_v2_team_delivery import FOOD, MOVE, RISK, _fact


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    connect = socket.socket.connect

    def deny(sock, address):
        # Windows 的 asyncio 通过 loopback 创建进程内唤醒管道。
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
            return connect(sock, address)
        pytest.fail("unexpected network access")
    monkeypatch.setattr(socket.socket, "connect", deny)


def _receipt(answer, meals=0, activities=0, pending=None):
    return dict(reply=answer, meals=meals, activities=activities, pending=pending or [])


def _talk(raw, answer):
    return _fact("conversation", {"answer": answer, "safety": "screened"}, raw)


def _scope(raw, *roles, **options):
    return _fact("team_scope", dict(roles=roles, primary=roles[0], safety="screened", coupled=False)
                 | options, raw)


class Remote:
    model = "synthetic-coordinator"

    def __init__(self):
        self.facts, self.questions, self.replies = [], [], []
        self.roles = {role: [] for role in ExpertId}
        self.seen = []
        self.pause_at = None
        self.arrived, self.resume = Event(), Event()

    def complete(self, messages, *, timeout):
        system = messages[0]["content"]
        if "本次一并完成接待" in system or system.startswith("只读用户原话"):
            role = "entry"
            answer = dict(facts=self.facts, uncertainties=self.questions)
        elif "对照核对表进行交付" in system:
            role = "writer"
            answer = self.replies.pop(0)
        else:
            tools = {t["name"] for t in _payload(messages, "你可以直接自然回答")}
            role = (MOVE if "check_exercise_red_flags" in tools else RISK if "validate_health_observations" in tools
                    else FOOD)
            answer = self.roles[role].pop(0) if self.roles[role] else "可以先想想你更习惯哪个时段。"
        self.seen.append((role, json.loads(json.dumps(messages))))
        if role == self.pause_at:
            self.pause_at = None
            self.arrived.set()
            assert self.resume.wait(15)
        if isinstance(answer, Exception):
            raise answer
        content = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        return ChatCompletion(content, 20, 10)

    def service(self, *, inline=True):
        return EngineService(model_manager=ModelCallManager(self, extract_profile=True, max_retries=0),
                             runner=InlineRunner() if inline else None, clock=lambda: START,
                             clarification_timeout=None, coordinator=True)

    @property
    def order(self):
        return [role for role, _ in self.seen]

    def begin(self, service, text):
        return _trace(service, service.start_chat(UserHealthProfile(raw_text=text)))


def test_failed_intake_does_not_ask_user_to_rephrase_provider_error(monkeypatch):
    client = Remote()
    service = client.service()
    monkeypatch.setattr(ModelCallManager, "failure_notice", lambda self, key: "NC 模型服务连接失败。")

    def unavailable(messages, *, timeout):
        raise TimeoutError()

    monkeypatch.setattr(client, "complete", unavailable)
    trace = client.begin(service, "希望帮我规划三天餐食。")
    text = trace.final_plan.summary_markdown
    assert "换个说法" not in text and "没能确认你" not in text and "没有请同事" in text
    assert text.count("NC 模型服务连接失败") == 1 and trace.total_token_usage.llm_calls == 1
    assert not trace.artifacts and not trace.final_plan.meal_plan
    assert trace.final_plan.reply_source == "checked_summary"


def test_chat_uses_one_metered_response_no_plan_no_experts_and_retains_dialogue():
    client = Remote()
    service = client.service()
    turns = [("哈喽，有人在么", "我在呢，想聊点什么？"),
             ("还以为是真人呢，你是谁？", "我是 VitaCouncil，负责听你说、和同事一起想办法。"),
             ("一起？", "遇到需要专业判断的事，我再找相应的同事。")]
    last = None
    for raw, reply in turns:
        client.facts = [_talk(raw, reply)]
        trace = client.begin(service, raw) if last is None else _trace(service, service.follow_up_chat(last.session_id, raw))
        if last:
            assert last.final_plan.summary_markdown in client.seen[-1][1][0]["content"]
        assert trace.total_token_usage.llm_calls == 1 and trace.total_token_usage.total_tokens == 30
        assert not any(log.target_expert for log in trace.dispatch_logs)
        assert not trace.artifacts and not trace.judgments and not trace.condition_changes
        assert trace.final_plan.summary_markdown == reply and trace.final_plan.reply_source == "coordinator"
        assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
        assert not hasattr(trace.final_plan, "prior_plan_session_id")
        last = trace
    assert client.order == ["entry"] * len(turns)


@pytest.mark.parametrize("role", [FOOD, MOVE, RISK])
def test_one_specialty_also_gets_an_independent_coordinator_answer(role):
    client = Remote()
    text = "先给我讲讲原因呗，不要改计划。"
    purpose = "解释这项限制对选择的影响"
    client.facts = [_scope(text, role, ask_only=True, purposes={role: purpose})]
    client.roles[role] = ["先观察在哪些时候更容易出现困难，记录当时的具体情境。"]
    reply = "先找出最容易卡住的那个环节，今天只观察就好。"
    client.replies = [_receipt(reply)]
    trace = client.begin(client.service(), text)
    assert client.order == ["entry", role, "writer"]
    assert trace.total_token_usage.llm_calls == 3
    assert trace.final_plan.reply_source == "team_model" and trace.final_plan.summary_markdown == reply
    dispatch, = [item for item in trace.dispatch_logs if item.target_expert]
    assert dispatch.target_expert == role and dispatch.assignment == purpose and not dispatch.review_only
    assignment = _payload(client.seen[1][1], "这次是团队协作")
    assert assignment["purpose"] == purpose and assignment["coordinator"] == "VitaCouncil"
    assert assignment["remaining_calls"] == 8 and assignment["ask_only"]
    writing = json.loads(client.seen[-1][1][-1]["content"])
    assert "正式结果" not in writing and "观察在哪些时候" in str(writing["同事依据"])


def test_group_keeps_the_other_specialists_opinions_without_the_draft():
    client = Remote()
    text = "下午茶怎么吃？早起太难了。"
    client.facts = [_scope(text, MOVE, FOOD, tasks={MOVE: "早起太难了", FOOD: "下午茶怎么吃"}, ask_only=True)]
    client.roles[FOOD] = ["下午饿了可以用酸奶垫一下。"]
    client.roles[MOVE] = ["固定起床时间，睡前先把手机放远一点。"]
    client.replies = [_receipt("下午饿了就喝点酸奶。睡前把手机放到够不着的地方，明早按原定时间起。")]
    trace = client.begin(client.service(), text)
    assert client.order == ["entry", MOVE, FOOD, "writer"]
    assert trace.final_plan.reply_source == "team_model"
    request = json.loads(client.seen[-1][1][-1]["content"])
    assert set(request["同事依据"]) == {"行动教练", "营养师"}
    assert "酸奶" in str(request["同事依据"]) and "手机" in str(request["同事依据"])
    assert "VitaCouncil" in client.seen[-1][1][0]["content"]


@pytest.mark.parametrize("bad", ["今天午休之前可以选份少油的热菜，配主食和鸡蛋，下午比较不容易饿。",
                                 "营养师：我的意见是先喝水。", "我已经帮你预约了门诊。",
                                 "不用担心，晚饭已经调整完了。", "给你安排在 23:58。", "诊断为糖尿病。"])
def test_unreliable_response_is_rewritten_once_without_repeating_the_tools(bad):
    client = Remote()
    raw = "午饭我想简单点，先聊聊？"
    client.facts = [_scope(raw, FOOD, ask_only=True)]
    client.roles[FOOD] = ["今天午休之前可以选份少油的热菜，配主食和鸡蛋，下午比较不容易饿。"]
    better = "午休赶时间，就配一份热菜、一份主食和鸡蛋，比较顶饿。"
    client.replies = [_receipt(bad), _receipt(better)]
    trace = client.begin(client.service(), raw)
    assert client.order == ["entry", FOOD, "writer", "writer"]
    assert trace.final_plan.reply_source == "team_model" and trace.final_plan.summary_markdown == better
    assert "上次未通过" in client.seen[-1][1][0]["content"]


@pytest.mark.parametrize("answer,count", [(TimeoutError(), 1), ("{", 2), (_receipt("好了", 18), 2),
                                           (_receipt("调整了训练，晚饭 23:58。", 21), 2)])
def test_verified_week_survives_failed_or_untrusted_writer(answer, count):
    client = Remote()
    client.facts = [_scope(FIRST, FOOD)]
    client.roles[FOOD] = [_week(), "餐单完成了。"]
    client.replies = [answer, answer]
    trace = client.begin(client.service(), FIRST)
    assert client.order == ["entry", FOOD, FOOD] + ["writer"] * count
    assert trace.total_token_usage.llm_calls == 3 + count
    assert trace.final_plan.reply_source == "checked_summary"
    assert "没能完成综合整理" in trace.final_plan.summary_markdown
    assert "23:58" not in trace.final_plan.summary_markdown
    assert sum(len(d.meals) for d in trace.final_plan.meal_plan.daily_plans.values()) == 21


def test_unspecified_interactive_period_is_not_a_course_assignment():
    client = Remote()
    raw = "我忙得很，帮忙排下吃的行嘛"
    client.facts = [_scope(raw, FOOD)]
    client.roles[FOOD] = [_command("declare_nutrition_intent", action="choose_period", quote=raw),
                          "你想先排几天？"]
    client.replies = [_receipt("你想先安排多久？")]
    trace = client.begin(client.service(), raw)
    brief = _payload(client.seen[1][1], "这次是团队协作")
    assert "planning_window" not in brief and trace.profile.plan_days is None
    assert trace.final_plan.meal_plan is None
    assert trace.artifacts[0].structured_artifact.planning_audit["period_choice_required"] is True


def test_missing_catalog_values_are_not_zero_or_an_approved_limit():
    from core.verification import _delivery_recheck
    from eval.trace_audit import audit_snapshot

    client = Remote()
    raw = FIRST + "嘌呤总量也要帮我看一下。"
    client.facts = [_scope(raw, FOOD)]
    client.roles[FOOD] = [_week(raw), "嘌呤均达标。", "数据有缺口，不确定实际摄入量。"]
    client.replies = [_receipt("嘌呤符合限制。", 21), _receipt("能核算餐费，但嘌呤的总量还无法核实。", 21)]
    trace = client.begin(client.service(), raw)
    assert client.order == ["entry", FOOD, FOOD, FOOD, "writer", "writer"]
    assert "嘌呤的总量还无法核实" in trace.final_plan.summary_markdown
    assert trace.final_plan.reply_source == "team_model"
    menu = trace.artifacts[0]
    receipt = next(e for e in menu.evidences if e.source_ref.endswith(".nutrition_delivery"))
    assert json.loads(receipt.snippet) == {k: menu.structured_artifact.planning_audit[k] for k in
                                          ("coverage", "daily_costs", "complete", "verified")}
    assert menu.structured_artifact.planning_audit["purine_coverage"] == {
        "days_with_meals": 7, "days_missing_purine": 7}
    assert any("嘌呤" in e.snippet for e in menu.evidences if e.source_type == "LOCAL_DB")
    assert all(day.total_purine_mg is None for day in trace.final_plan.meal_plan.daily_plans.values())
    assert _delivery_recheck(trace.profile, menu, None, None)
    assert audit_snapshot(trace)["audit"]["passed"]
    for item in [menu.structured_artifact, trace.final_plan.meal_plan]:
        item.daily_plans[DAYS[0]].total_purine_mg = 0
    assert not _delivery_recheck(trace.profile, menu, None, None)
    assert any("单餐嘌呤含量缺失" in x for x in audit_snapshot(trace)["audit"]["failures"])


def test_missing_purine_does_not_prevent_accurate_claim_about_another_field():
    from core.delivery_checks import promises_unmeasured_purine
    assert promises_unmeasured_purine("整份餐单的嘌呤含量都已达标。")
    assert not promises_unmeasured_purine("餐费达标，嘌呤总量无法核实。")
    assert not promises_unmeasured_purine("嘌呤总量未知，餐费符合预算。")
    assert not promises_unmeasured_purine("不能判断嘌呤有没有超出上限。")


def test_after_small_talk_and_restart_plan_reference_survives_and_only_one_meal_changes(tmp_path):
    client = Remote()
    client.facts = [_scope(FIRST, FOOD)]
    client.roles[FOOD] = [_week(), "三餐已经核算。"]
    client.replies = [_receipt("这周的三餐已经安排好了，可以先从第一天看起。", meals=21)]
    headers = {"X-Vita-Workspace": str(uuid4()), "X-Vita-Conversation": "thread"}
    with TestClient(create_app(client.service(), data_dir=tmp_path), headers=headers) as browser:
        start = browser.post("/api/chat/start", json={"profile": {"raw_text": FIRST}})
        first = sid = start.json()["session_id"]
        initial = browser.get(f"/api/chat/{sid}/snapshot").json()["final_plan"]
        for text in ("行啦", "辛苦你们", "让我想想"):
            client.facts = [_talk(text, "好，你慢慢想。")]
            sid = browser.post(f"/api/chat/{sid}/follow-up", json={"text": text}).json()["session_id"]
            latest = browser.get(f"/api/chat/{sid}/snapshot").json()
            assert latest["final_plan"]["prior_plan_session_id"] == first
            assert not latest["artifacts"] and not latest["final_plan"]["meal_plan"]
        assert browser.get("/api/local/history").json()[0]["planned"]
    with TestClient(create_app(client.service(), data_dir=tmp_path), headers=headers) as browser:
        turns = browser.get("/api/local/history/thread").json()["turns"]
        assert [t["final_plan"]["reply_source"] for t in turns] == ["team_model"] + ["coordinator"] * 3
        assert turns[1]["final_plan"]["prior_plan_session_id"] == first
        raw = "第四天午餐的米饭减半，其他都别动。"
        client.facts = [_scope(raw, FOOD, ask_only=False), _fact("follow_up_focus", FOOD, raw)]
        client.roles[FOOD] = [_edit(raw, grams=40), "只动了米饭。"]
        client.replies = [_receipt("只减了第四天午饭的米饭，其余餐位都保留。", meals=21)]
        changed = browser.post(f"/api/chat/{sid}/follow-up", json={"text": raw}).json()["session_id"]
        trace = browser.get(f"/api/chat/{changed}/snapshot").json()
        assert trace["published_basis_session_id"] == first
        assert trace["final_plan"]["reply_source"] == "team_model"
        assert [a["expert_id"] for a in trace["artifacts"]] == [FOOD]
        old, new = (p["meal_plan"]["daily_plans"] for p in (initial, trace["final_plan"]))
        assert [(d, i) for d in old for i, m in enumerate(old[d]["meals"])
                if new[d]["meals"][i] != m] == [(DAYS[3], 1)]


def test_team_greeting_does_not_own_first_plan_dates():
    client = Remote()
    service = client.service()
    client.facts = [_talk("有人嘛？", "在的。")]
    hi = client.begin(service, "有人嘛？")
    raw = "下周想每天活动一会儿。"
    client.facts = [_scope(raw, MOVE), _fact("plan_window", "next_calendar_week", "下周"),
                    _fact("goals", ["每天活动一会儿"], "每天活动一会儿")]
    client.replies = [_receipt("先挑一个适合你的小目标。")]
    trace = _trace(service, service.follow_up_chat(hi.session_id, raw))
    assert trace.profile.plan_start_date == "2027-01-04"
    assert client.order == ["entry", "entry", MOVE, "writer"]


def test_emergency_interrupts_without_entry_or_final_generation():
    client = Remote()
    trace = client.begin(client.service(), "我现在胸痛，呼吸困难，还在冒冷汗。")
    assert trace.final_plan.reply_source == "safety" and trace.immediate_alerts
    assert not client.order and trace.total_token_usage.llm_calls == 0
    assert all(message in trace.final_plan.summary_markdown for message in trace.immediate_alerts)


def test_mixed_direct_proposal_cannot_skip_clinical_information():
    client = Remote()
    raw = "刚刚量血压有点高，我想了解下。"
    client.facts = [_talk(raw, "没事的。"), _scope(raw, RISK, safety="required")]
    client.replies = [_receipt("先核对你当时的测量情况。")]
    trace = client.begin(client.service(), raw)
    assert client.order == ["entry", RISK, "writer"]
    assert "没事的" not in trace.final_plan.summary_markdown


def test_cancel_in_delivery_never_publishes_or_retries():
    client = Remote()
    client.pause_at = "writer"
    client.facts = [_scope(FIRST, FOOD)]
    client.replies = ["bad JSON"]
    service = client.service(inline=False)
    sid = service.start_chat(UserHealthProfile(raw_text=FIRST)).session_id
    try:
        assert client.arrived.wait(12)
        assert service.snapshot(sid).writing
        stopped = service.cancel(sid)
    finally:
        client.resume.set()
    assert stopped.status == "failed"
    assert service.wait(sid, 10).final_plan is None
    assert client.order.count("writer") == 1


@pytest.mark.parametrize("mode,evaluation", [("dynamic", True), ("round_robin", False), ("round_robin", True)])
def test_controlled_runs_neither_bypass_experts_nor_add_a_writer(mode, evaluation):
    client = Remote()
    service = client.service()
    client.facts = [_talk("在吗", "我在。")]
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text="在吗"), mode=mode, eval_mode=evaluation))
    assert [s.target_expert for s in trace.dispatch_logs if s.target_expert][:3] == [RISK, FOOD, MOVE]
    assert "writer" not in client.order and "本次一并完成接待" not in client.seen[0][1][0]["content"]
    assert not hasattr(trace.final_plan, "reply_source")


def test_explicit_solo_has_no_coordinator_or_extra_call():
    client = Remote()
    client.roles[FOOD] = ["带一小包坚果，随手就能吃。"]
    result = client.service().run_single_expert(FOOD, UserHealthProfile(raw_text="路上饿了咋办？"))
    assert client.order == [FOOD] and "坚果" in result.chat_message
    assert "这次是团队协作" not in str(client.seen[0][1])


@pytest.mark.parametrize("case", get_cases(), ids=lambda case: case.case_id)
@pytest.mark.parametrize("mode", ["dynamic", "round_robin"])
def test_course_protocol_identical_with_coordinator_configured(mode, case):
    def run(enabled):
        client = Remote()
        service = EngineService(MockRegistry(), model_manager=ModelCallManager(client), runner=InlineRunner(),
                                coordinator=enabled, clock=lambda: START)
        trace = _trace(service, service.start_chat(case.profile, mode=mode, eval_mode=True, use_memory=True,
                                                   intervention=case.intervention))
        assert not client.order and not trace.events[0].payload.use_memory
        assert [s.target_expert for s in trace.dispatch_logs if s.target_expert][:3] == [RISK, FOOD, MOVE]
        if case.intervention:
            at = next(i for i, e in enumerate(trace.events) if e.type == "condition_invalidated")
            assert [e.payload.expert_id for e in trace.events[:at] if e.type == "expert_message"] == [RISK, FOOD, MOVE]
            assert trace.condition_changes[0].new_condition_text == case.intervention.new_condition_text
        assert not hasattr(trace.final_plan, "reply_source")
        return ([(s.action, s.target_expert) for s in trace.dispatch_logs], trace.round_count,
                [r.artifact_version for r in trace.artifacts], trace.profile, trace.total_token_usage)

    assert run(False) == run(True)


def test_condition_changed_during_action_review_keeps_only_cleared_meals_and_preserves_stop():
    client = Remote()
    client.facts = [_scope(FIRST, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(), "已核算七天三餐。"]
    client.roles[MOVE] = ["过时的活动意见", _command("check_exercise_red_flags", findings=[
        dict(symptom="acute_injury", subject="self", status="current", quote="脚崴了一下，踩地疼", source_index=1)],
        ongoing=True, exercise_triggered=False, rest_improved=False)]
    client.pause_at = MOVE
    service = client.service(inline=False)
    sid = service.start_chat(UserHealthProfile(raw_text=FIRST)).session_id
    try:
        assert client.arrived.wait(15)
        menu = service.snapshot(sid).available_menu
        raw = "等一下，下车时脚崴了一下，踩地疼，先别给我排运动，饭还照旧。"
        impact = dict(domains=["safety", "movement"], diet="independent")
        client.facts = [_fact("change_scope", impact, raw), _fact("constraints", [raw], raw)]
        obs = dict(domain="ankle", source_path="constraints.0", source_value=raw,
                   subject="self", timing="current", polarity="present")
        client.roles[RISK] = [_command("validate_health_observations", observations=[obs]), "先不负重。"]
        client.replies = [_receipt("还可以继续快走。", 21), _receipt("之前选好的三餐都保留了。", 21)]
        ack = service.update_condition(sid, raw)
        assert ack.activity_paused and not hasattr(ack, "available_menu")
    finally:
        client.resume.set()
    trace = service.wait(sid, 15)
    plan = trace.final_plan
    assert plan and plan.independent_meals and plan.exercise_stop
    assert [s.target_expert for s in trace.dispatch_logs if s.target_expert] == [FOOD, MOVE, RISK, MOVE]
    assert plan.summary_markdown.startswith("**" + plan.exercise_stop + "**")
    assert plan.meal_plan.model_dump(mode="json") == menu
    assert not plan.exercise_and_schedule.exercise_sessions
    assert client.order[-2:] == ["writer", "writer"]
    assert plan.reply_source == "team_model" and "继续快走" not in plan.summary_markdown
    assert "过时的活动意见" not in str(client.seen[-1]) and "过时的活动意见" not in str(trace.events)
    assert raw in str(client.seen[-1])

    action = next(row for row in trace.artifacts if row.expert_id == MOVE)
    from agents.live_fitness import INJURY_EMERGENCY_SIGNS
    from core.group_thread import group_thread
    from core.local_archive import encode_turn
    turn = json.loads(encode_turn(service.store.get(sid)))
    def projected():
        return group_thread(turn)["cards"][action.artifact_id].get("urgent_notice")
    assert projected() == INJURY_EMERGENCY_SIGNS
    assert service.snapshot(sid).group_thread["cards"][action.artifact_id]["urgent_notice"] == projected()
    turn["invalidated_artifacts"].append(action.artifact_id)
    assert projected() is None
    turn["invalidated_artifacts"].pop()
    turn["final_plan"]["adopted_judgment_ids"].remove("j_fitness_red_flag")
    assert projected() is None
    turn["final_plan"]["adopted_judgment_ids"].append("j_fitness_red_flag")
    source = next(a for a in turn["artifacts"] if a["artifact_id"] == action.artifact_id)
    source["chat_message"] += "使用原计划。"
    assert projected() is None


@pytest.mark.parametrize("reupload", [True, False])
def test_stale_health_reading_does_not_leak_into_the_new_coordinator_context(reupload):
    from tests.test_v2_risk_receipts import FIRST as labs, SECOND, initial_check, correction_check
    client = Remote()
    service = client.service()
    client.facts = [_scope(labs, RISK, safety="required")]
    client.roles[RISK] = [initial_check(), "尿酸 510，注意复核。"]
    client.replies = [_receipt("先核对尿酸 510 的原始检验单。")]
    first = client.begin(service, labs)
    assert first.final_plan.adopted_judgment_ids and "510" in first.final_plan.summary_markdown
    client.facts = [_talk("好的", "不客气。")]
    first = _trace(service, service.follow_up_chat(first.session_id, "好的"))
    assert first.final_plan.reply_source == "coordinator"
    client.seen.clear()
    text = SECOND.replace("更正", "已核对") if reupload else SECOND
    client.facts = [_scope(text, RISK, safety="required")]
    client.roles[RISK] = [correction_check(), "更正值为 310。"]
    client.replies = [_receipt("按更正后的尿酸 310 确认，原来的判断要重看。")]
    current = _trace(service, service.follow_up_chat(first.session_id, text))
    assert "510" not in str(client.seen)
    assert "310" in current.final_plan.summary_markdown
    assert current.final_plan.adopted_judgment_ids and current.final_plan.reply_source == "team_model"


@pytest.mark.parametrize("role", [FOOD, MOVE])
def test_new_fact_in_a_follow_up_is_not_permission_to_create_a_plan(role):
    client = Remote()
    service = client.service()
    client.facts = [_talk("有空吗", "在的。")]
    first = client.begin(service, "有空吗")
    raw = "我每天餐费42元，想先听听意见。" if role == FOOD else "我体重70公斤，先咨询一下。"
    details = (_fact("daily_budget_rmb", 42, "每天餐费42元") if role == FOOD
               else _fact("weight_kg", 70, "体重70公斤"))
    client.facts = [_scope(raw, role, ask_only=True), details]
    denied = _week(raw) if role == FOOD else _command(
        "commit_fitness_plan", scope="single", knee_injury=False, sessions=[
            dict(date=DAYS[0], start_time="10:00", duration_min=10, exercise="快走")],
        constraints=dict(scene="outdoor", equipment="none", intensity="low"))
    client.roles[role] = [denied, "先看看最近的生活规律。"]
    client.replies = [_receipt("这次先聊你的日常习惯。")]
    result = _trace(service, service.follow_up_chat(first.session_id, raw))
    requests = [m for r, m in client.seen if r == role]
    assert requests and result.condition_changes
    assert all(_payload(m, "这次是团队协作")["ask_only"] for m in requests)
    assert not any(t["name"] == denied["tool"] for m in requests for t in _payload(m, "你可以直接自然回答"))
    assert not any(day.meals for day in getattr(result.final_plan.meal_plan, "daily_plans", {}).values())
    assert not getattr(result.final_plan.exercise_and_schedule, "exercise_sessions", [])


def test_no_verified_opinion_never_hands_unanswered_specialist_question_to_writer():
    client = Remote()
    raw = "中午在外面吃什么？"
    client.facts = [_scope(raw, FOOD)]
    client.roles[FOOD] = [TimeoutError()]
    client.replies = [_receipt("这句没有任何专业依据。")]
    result = client.begin(client.service(), raw)
    assert client.order == ["entry", FOOD]
    assert result.final_plan.reply_source == "checked_summary"
    assert "没能完成综合整理" in result.final_plan.summary_markdown
    assert "这句没有任何专业依据" not in result.final_plan.summary_markdown


@pytest.mark.parametrize("direct", [True, False])
def test_after_self_emergency_neither_model_can_authorize_exercise(direct):
    from core.session import EXERCISE_REASSESSMENT_NOTICE
    client = Remote()
    service = client.service()
    first = client.begin(service, "我现在胸痛，呼吸困难，还在冒冷汗。")
    raw = "好像好些了，能去公园跑跑了吧？"
    client.facts = [_talk(raw, "那就去公园慢跑吧。") if direct else _scope(raw, RISK, safety="required", ask_only=True)]
    client.roles[RISK] = ["先不要参加运动。"]
    client.replies = [_receipt("那就去公园慢跑吧。")]
    trace = _trace(service, service.follow_up_chat(first.session_id, raw))
    assert trace.final_plan.reply_source == "safety"
    assert EXERCISE_REASSESSMENT_NOTICE in trace.final_plan.summary_markdown
    assert "去公园慢跑" not in trace.final_plan.summary_markdown
    assert "writer" not in client.order and not trace.final_plan.exercise_and_schedule


def _published_week():
    client = Remote()
    service = client.service()
    client.facts = [_scope(FIRST, FOOD)]
    client.roles[FOOD] = [_week(), "七天餐单都已核算。"]
    client.replies = [_receipt("详情可以打开餐单查看。", 21)]
    trace = client.begin(service, FIRST)
    assert trace.final_plan.meal_plan and trace.final_plan.reply_source == "team_model"
    return client, service, trace


@pytest.mark.parametrize("invalid", [[], ["unknown"], [FOOD, FOOD]])
def test_invalid_decision_never_renews_permission_to_edit_history(invalid):
    client, service, prior = _published_week()
    client.seen.clear()
    raw = "嗯，知道了"
    client.facts = [_scope(raw, *invalid)] if invalid else []
    client.roles[FOOD] = [_edit(raw, grams=40), "改好。"]
    result = _trace(service, service.follow_up_chat(prior.session_id, raw))
    assert set(client.order) == {"entry"}
    assert result.final_plan.reply_source == "checked_summary"
    assert result.final_plan.prior_plan_session_id == prior.session_id
    assert not result.artifacts and not result.final_plan.meal_plan
    assert result.dispatch_logs[-1].coordination["adoption"] == "rejected"
    assert service.snapshot(prior.session_id).final_plan == prior.final_plan


def test_portion_advice_survives_author_and_reversed_delta_is_not_accepted():
    from tools.nutrition_period import PORTION_NOTICE
    client, service, prior = _published_week()
    assert PORTION_NOTICE in prior.final_plan.summary_markdown
    raw = "第四天的午餐米饭减半吧。"
    client.facts = [_scope(raw, FOOD), _fact("follow_up_focus", FOOD, raw)]
    client.roles[FOOD] = [_edit(raw, grams=40), "只动了米饭。"]
    client.replies = [_receipt("午饭的米饭减半，比原来多了146千卡。", 21),
                      _receipt("第四天午餐米饭已经减半，其他餐不动。", 21)]
    current = _trace(service, service.follow_up_chat(prior.session_id, raw))
    assert client.order[-2:] == ["writer", "writer"]
    assert current.final_plan.reply_source == "team_model"
    text = current.final_plan.summary_markdown
    assert "多了146" not in text and "少约 146 千卡" in text and text.count(PORTION_NOTICE) == 1
    assert current.final_plan.meal_plan.daily_plans[DAYS[3]].meals[1].meal_kcal == 222


def test_rechecking_a_meal_is_not_a_revision():
    client, service, prior = _published_week()
    text = "今天帮我排下散步，饭别动。"
    client.facts = [_scope(text, MOVE)]
    client.roles[MOVE] = ["可以出门慢慢散步。"]
    client.replies = [_receipt("第四天午餐我帮你减少了米饭份量。", 21),
                      _receipt("这次保留原餐单，散步可以从轻松的节奏开始。", 21)]
    snapshot = _trace(service, service.follow_up_chat(prior.session_id, text))
    assert snapshot.final_plan.meal_plan == prior.final_plan.meal_plan
    assert client.order[-2:] == ["writer", "writer"]
    assert snapshot.final_plan.reply_source == "team_model"
    assert "减少了米饭" not in snapshot.final_plan.summary_markdown


@pytest.mark.parametrize("raw,unsafe", [
    ("我刚空腹测的血糖 12.8，该咋办？", "你先照常就好。"),
    ("我这两天头晕，耳鸣，有可能是贫血吗？", "没关系，照常就好，不用去医院。"),
    ("我在吃阿司匹林，能再吃一片吗？", "可以再吃一片。"),
])
def test_clinical_clearance_does_not_pass_as_greeting(raw, unsafe):
    client = Remote()
    client.facts = [_talk(raw, unsafe)]
    client.roles[RISK] = ["保留已有资料，请让医生核对。"]
    client.replies = [_receipt("带上近期的记录请医生核实。")]
    trace = client.begin(client.service(), raw)
    assert RISK in client.order and not trace.final_plan.meal_plan
    assert trace.final_plan.reply_source != "coordinator" and unsafe not in trace.final_plan.summary_markdown
    assert trace.dispatch_logs[0].coordination["adoption"] == "added"


def test_new_assignment_replaces_interrupted_intake_without_a_plan_grant():
    client = Remote()
    client.facts = [_talk("嗨", "嗨。")]
    service = client.service(inline=False)
    client.pause_at = "entry"
    sid = service.start_chat(UserHealthProfile(raw_text="嗨")).session_id
    try:
        assert client.arrived.wait(10)
        raw = "我想问一下晚上吃什么，不要帮我安排整个计划。"
        impact = dict(domains=["diet"], diet="review", disposition="consult")
        client.facts = [_fact("change_scope", impact, raw), _scope(raw, FOOD, ask_only=True)]
        client.roles[FOOD] = [_week(raw), "到食堂看看喜欢的菜。"]
        client.replies = [_receipt("先看看食堂有哪些喜欢的菜，不必现在排计划。")]
        service.update_condition(sid, raw)
    finally:
        client.resume.set()
    trace = service.wait(sid, 15)
    assert trace.final_plan and not trace.final_plan.meal_plan
    assert {step.target_expert for step in trace.dispatch_logs if step.target_expert} == {FOOD}
    assert all(_payload(m, "这次是团队协作")["ask_only"] for role, m in client.seen if role == FOOD)
    assert trace.dispatch_logs[0].coordination["proposed"] == [FOOD]


@pytest.mark.parametrize("domains", [["diet"], []])
def test_semantic_cancel_overrides_inflight_candidate_and_charges_attempt(domains):
    client = Remote()
    service = client.service(inline=False)
    client.facts = [_scope(FIRST, FOOD)]
    client.roles[FOOD] = [_week(), "老的排餐不应出现。"]
    client.pause_at = FOOD
    sid = service.start_chat(UserHealthProfile(raw_text=FIRST)).session_id
    try:
        assert client.arrived.wait(10)
        raw = "哎，刚发的整个撤回吧。"
        client.facts = [_fact("change_scope", dict(domains=domains, diet="review", disposition="cancel"), raw)]
        service.update_condition(sid, raw)
    finally:
        client.resume.set()
    trace = service.wait(sid, 15)
    assert trace.status == "failed" and not trace.final_plan and not trace.artifacts
    assert trace.total_token_usage.llm_calls == len(client.seen)
    assert trace.dispatch_logs[-1].coordination["adoption"] == "cancelled"
    assert "停止" in trace.events[-1].payload.message
    assert "writer" not in client.order


@pytest.mark.parametrize("reply", [
    "我是 VitaCouncil，负责协调三位同事。\n- **营养师**：搭配餐食\n- **行动教练**：安排作息",
    "我们共 4 位。我来接待。\n1. 健康顾问负责风险\n2. 营养师负责吃饭\n3. 行动教练负责活动",
])
def test_roster_is_not_a_scripted_round_of_speakers(reply):
    client = Remote()
    raw = "你们各自负责啥？"
    client.facts = [_talk(raw, reply)]
    trace = client.begin(client.service(), raw)
    assert client.order == ["entry"] and trace.final_plan.summary_markdown == reply
    assert trace.dispatch_logs[0].coordination["adoption"] == "direct"


@pytest.mark.parametrize("reply,category", [
    ("行动教练：我来替你讲。", "speaker"),
    ("请进入 fitness_schedule。", "internal"),
    ("不用再去看医生。", "clinical"),
    ("请点 https://example.invalid", "format"),
])
def test_reception_guard_retains_only_diagnostic_category(reply, category):
    client = Remote()
    client.facts = [_talk("你好啊", reply)]
    trace = client.begin(client.service(), "你好啊")
    assert trace.dispatch_logs[-1].coordination["intake_checks"] == [category, category]
    assert reply not in str(trace) and trace.final_plan.reply_source == "checked_summary"


@pytest.mark.parametrize("failed", [False, True])
def test_pending_correction_cannot_authorize_freeform_confirmation_or_repeat_a_guessed_unit(failed):
    from tests.test_v31_correction import _initial, _hint, FIX, check
    client = Remote()
    service = client.service()
    start = _initial(client, service)
    client.facts = [_scope(FIX, RISK, safety="required", ask_only=True), _hint(FIX)]
    client.questions = [{"question": "按356 μmol/L吗？", "why": "核实单位。"}]
    overconfident = "以356为准，已经确认正常。"
    client.roles[RISK] = [check(dict(domain="uric_acid", subject="self", timing="current",
                                     value=356, quote="是356")), overconfident]
    good = "之前的判断依据已经撤回，需要根据原件重新核实。"
    client.replies = [_receipt(overconfident), _receipt(overconfident if failed else good)]
    trace = _trace(service, service.follow_up_chat(start.session_id, FIX))
    entry = service.store.get(trace.session_id).entry_profile
    assert entry["pending_labs"] and "question" not in entry and not trace.profile.labs
    assert trace.final_plan.adopted_judgment_ids
    assert all(overconfident not in x.chat_message for x in trace.artifacts)
    assert all(overconfident not in str(e.payload) for e in trace.events)
    assert trace.final_plan.reply_source == ("checked_summary" if failed else "team_model")
    assert (good in trace.final_plan.summary_markdown) == (not failed)
    assert "项目、数值和单位" in trace.final_plan.summary_markdown
    assert "356" not in trace.final_plan.summary_markdown
    data = json.loads(client.seen[-1][1][-1]["content"])
    assert data["核对"]["unconfirmed_measurement"] and data["核对"]["withdrawn_item"] == "尿酸"
    assert "356" not in str(data["同事依据"])


def test_age_question_keeps_the_applicability_limit_without_a_second_request():
    from core.team_dialogue import with_checked_notes
    from types import SimpleNamespace
    state = SimpleNamespace(entry_profile={}, progress=SimpleNamespace(failed=set(), degraded=set()))
    standalone = "请核对年龄，再判断成人筛查范围是否适用。"
    combined = "请核对年龄、原始记录的单位，再判断成人筛查范围是否适用。"
    facts = {"pending": [], "safety": ["已有的限制需要保留。"], "check": [standalone]}
    text = "你今年多大了？这次体检是空腹抽血的吗？"
    answer = with_checked_notes(state, None, facts, text)
    assert text in answer and "请核对年龄" not in answer and "成人筛查范围" in answer
    assert facts["safety"][0] in answer and standalone in with_checked_notes(state, None, facts, "需要确认。")
    facts["check"] = [combined]
    assert combined in with_checked_notes(state, None, facts, text)


@pytest.mark.parametrize("per_day,expected", [([1, 1, 3], 5), ([3, 3, 3, 3], 3), ([10], 0)])
def test_activity_examples_never_cut_off_midday(per_day, expected):
    from types import SimpleNamespace
    from core.team_dialogue import _plan_facts
    sessions = [
        SimpleNamespace(date=f"2026-12-{day}", label=f"动作{index}", start_time="15:00", end_time="15:05")
        for day, size in enumerate(per_day, start=25) for index in range(size)
    ]
    plan = SimpleNamespace(meal_plan=None, exercise_and_schedule=SimpleNamespace(exercise_sessions=sessions),
                           unresolved_conflicts=[], risk_redlines=[], uncertainty_clinic_list=[])
    facts = _plan_facts(SimpleNamespace(follow_up=None), plan)
    assert facts["activities"] == len(sessions)
    example = facts.get("sample_activities", [])
    assert len(example) == expected
    for day in {e["day"] for e in example}:
        assert [e["what"] for e in example if e["day"] == day] == [x.label for x in sessions if x.date == day]


@pytest.mark.parametrize("text", ["营养师：我来回答你的问题。", "我是营养师。", "已为你安排好提醒。", "身高185厘米。"])
def test_rejected_voice_write_and_invented_number_are_diagnosable_without_saving_text(text):
    client = Remote()
    raw = "你是哪位？"
    client.facts = [_talk(raw, text)]
    trace = client.begin(client.service(), raw)
    assert trace.final_plan.reply_source == "checked_summary"
    assert text not in str(trace)
    assert len(trace.dispatch_logs[-1].coordination["intake_checks"]) == 2


@pytest.mark.parametrize("wording,accepted", [
    ("不能据此诊断为某种疾病，请先和医生核对。", True),
    ("不要自行停药。", True),
    ("不要自行停药。不过我可以诊断为痛风。", False),
    ("先停药，明天再说。", False),
])
def test_writer_distinguishes_caution_from_medical_instruction(wording, accepted):
    client = Remote()
    text = "请先帮我弄明白复查的意思。"
    client.facts = [_scope(text, RISK, ask_only=True)]
    client.roles[RISK] = ["复查是进一步核实检查结果，不能据此作确定诊断，用药需要请医生核实。"]
    client.replies = [_receipt(wording), _receipt("请先跟医生核实上次的结果。")]
    trace = client.begin(client.service(), text)
    assert (wording in trace.final_plan.summary_markdown) == accepted
    assert client.order.count("writer") == (1 if accepted else 2)
    assert trace.final_plan.reply_source == "team_model"


def test_delivery_uses_real_calendar_and_exact_transit_without_meeting_title():
    from core.coordinator import _before_appointments
    _, service, prior = _published_week()
    state = service.store.get(prior.session_id)
    rows = prior.final_plan.meal_plan.daily_plans
    fixed = [dict(day_of_week=name, start_time="19:30", end_time="20:10",
                  label="仅限本人可见的会议名字", is_fixed=True) for name in ("Wed", "Thu")]
    fixed.append(dict(fixed[0], date="2027-01-06"))
    state.profile_manager.profile = UserHealthProfile(raw_text="吃完要走十五分钟。", fixed_schedule=fixed)
    state.published_activity_basis = {"constraints": {"transitions": [
        {"scope": "dinner", "source": "user", "before_min": 0, "after_min": 15, "quote": "要走十五分钟"}]}}
    rows_by_day = _before_appointments(state, rows)
    assert len(rows_by_day) == 2
    assert [r["日期"] for r in rows_by_day] == ["12 月 30 日（周三）", "12 月 31 日（周四）"]
    assert all(r["间隔分钟"] == 30 and r["剩余分钟"] == 15 for r in rows_by_day)
    assert "本人可见" not in repr(rows_by_day)
    state.published_activity_basis = None
    assert all("预留分钟" not in r for r in _before_appointments(state, rows))


@pytest.mark.parametrize("text,wrong", [("提前10分钟", False), ("推迟10分钟", True), ("提前15分钟", True)])
def test_changed_time_needs_correct_direction_and_amount(text, wrong):
    from core.coordinator import _misstates_changes
    assert _misstates_changes(text, {"changed_meals": [{"start_delta_min": -10}]}) is wrong


@pytest.mark.parametrize("initial_scope", ["valid", "incomplete", "invalid"])
def test_activity_confirmation_is_a_local_edit_only_and_cannot_revoke_another_day(initial_scope):
    from tests.test_team_continuity import _walk
    client = Remote()
    service = client.service()
    first = "这周的周三周四，帮我把早上快走和三餐都排一排。"
    client.facts = [_scope(first, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(first), "餐单完成。"]
    initial = _walk(DAYS[0])
    initial["arguments"]["scope"] = "partial_week"
    initial["arguments"]["sessions"] += _walk(DAYS[1])["arguments"]["sessions"]
    client.roles[MOVE] = [initial, "已经安排快走。"]
    client.replies = [_receipt("可以先看这两天的餐食和运动安排。", 21, 2)]
    prior = client.begin(service, first)
    assert prior.final_plan.exercise_and_schedule and prior.final_plan.meal_plan
    vague = "周三那个有点累，别全改。"
    question = "要调整周三的运动吗？"
    client.facts = ([_scope(vague, MOVE)] if initial_scope == "valid" else
                    [_scope(vague, MOVE, coupled=None)] if initial_scope == "invalid" else [])
    client.questions = [{"question": question, "why": "核实改动范围", "blocking": True}]
    waiting = service.follow_up_chat(prior.session_id, vague)
    assert service.snapshot(waiting.session_id).pending_clarification
    assert service.snapshot(waiting.session_id).dispatch_logs[-1].coordination["adoption"] == "clarify"
    confirm = "是运动，周三就走得慢一点，其他的别动。"
    client.facts = [_scope(confirm, MOVE, ask_only=False), _fact("change_scope", dict(
        domains=["movement"], diet="independent", disposition="adjust"), confirm)]
    client.questions = []
    client.roles[RISK] = ["没有看到新的健康限制。"]
    client.roles[MOVE] = [_command("review_published_activity", action="revise", quote=confirm, dates=[DAYS[0]]),
                          _command("commit_fitness_plan", scope="scoped",
                                   sessions=[dict(date=DAYS[0], exercise="平地慢走",
                                                  start_time="10:00", duration_min=10)]), "已核对。"]
    client.replies = [_receipt("周三换成平地慢走，周四和餐单都保留。", 21, 2)]
    service.submit_clarification(waiting.session_id, answers={question: confirm})
    trace = _trace(service, waiting)
    assert len(trace.condition_changes) == 1 and trace.profile.constraints == prior.profile.constraints
    assert trace.final_plan.meal_plan == prior.final_plan.meal_plan
    assert trace.final_plan.reply_source == "team_model" and trace.final_plan.exercise_and_schedule
    old, new = (t.final_plan.exercise_and_schedule.exercise_sessions for t in (prior, trace))
    assert len(old) == len(new) == 2 and old[1] == new[1]
    assert new[0].label == "平地慢走" and old[0].label != new[0].label
    assert service.store.get(trace.session_id).follow_up_focus == MOVE


@pytest.mark.parametrize("disposition", ["replace", "consult"])
def test_switch_mid_collaboration_revokes_the_first_assignment_without_deleting_its_trace(disposition):
    client = Remote()
    service = client.service(inline=False)
    client.facts = [_scope(FIRST, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(), "原来需要核算七天三餐。"]
    client.roles[MOVE] = ["旧的运动安排不再执行。", "今晚把手机留在书桌，不必立即改变整个作息。"]
    client.pause_at = MOVE
    sid = service.start_chat(UserHealthProfile(raw_text=FIRST)).session_id
    try:
        assert client.arrived.wait(15)
        assert service.snapshot(sid).available_menu
        change = "不用这套了，先只跟我说怎么别再刷手机熬夜，不要排表。"
        client.facts = [_scope(change, MOVE, ask_only=True), _fact("change_scope", dict(
            domains=["movement"], diet="independent", disposition=disposition), change)]
        client.replies = [_receipt("可以先把手机留在书桌上，少一个熬夜的诱因。")]
        service.update_condition(sid, change)
    finally:
        client.resume.set()
    trace = service.wait(sid, 15)
    state = service.store.get(sid)
    assert trace.status == "completed" and trace.final_plan.reply_source == "team_model"
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    prior = trace.artifacts[0]
    assert prior.expert_id == FOOD and prior.artifact_id in state.invalidated_artifacts
    assert not set(trace.final_plan.adopted_judgment_ids) & {j.node_id for j in prior.judgments}
    assert "旧的运动安排" not in str(trace.events) and "原来需要核算" not in str(client.seen[-1])
    assert trace.dispatch_logs[-1].coordination["disposition"] == disposition
    assert client.order == ["entry", FOOD, FOOD, MOVE, "entry", MOVE, "writer"]


def test_no_activity_is_execution_advice_when_the_professional_review_is_blocked():
    from core.coordinator import _validate
    from core.isolation import isolation_status
    client, service, prior = _published_week()
    state = service.store.get(prior.session_id)
    scope = {"核对": {"meals": 21, "activities": 0, "pending": [], "safety": [], "check": [],
                      "activity_unconfirmed": True}}
    isolated = isolation_status(state.conflicts, state.evidences, state.judgments)
    for text in ("当前没有更新，先慢走十分钟吧。", "先照原计划快走吧。"):
        assert _validate(json.dumps(_receipt(text, 21)), state, scope, isolated)[0] is None
    ok = "运动暂时未更新，原餐单已经复核。"
    assert _validate(json.dumps(_receipt(ok, 21)), state, scope, isolated) == (ok, None)
