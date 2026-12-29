"""离线引擎集成。模型只返回预定结构指令，复算、审核、调度和三位专家均走正式路径。"""

from __future__ import annotations

import json
import socket
from datetime import date, timedelta

import pytest

from core.model_client import ChatCompletion, ModelCallManager
from core.mock_service import MockEngineService
from core.schemas import SessionSnapshot, UserHealthProfile
from core.service import EngineService, FollowUpNotReady, InlineRunner, SessionNotFound
from tools.nutrition_tools import calculate_components


START = date(2026, 12, 30)
DAYS = [(START + timedelta(days=index)).isoformat() for index in range(7)]
SLOTS = ("breakfast", "lunch", "dinner")
FIRST = "离线核算。每天餐费42元。不吃牛肉。请排七天三餐。"
EDIT = "仅更换指定午餐。"


def _meal(day=DAYS[3], slot="lunch", food="rice", grams=80):
    return dict(date=day, meal_slot=slot, scene="home",
                components=[dict(food_id=food, grams=grams), dict(food_id="tofu", grams=100)])


def _command(tool, **args):
    return dict(tool=tool, arguments=args)


def _week(quote=FIRST, *, external=False, constraints=None, days=DAYS):
    rows = [_meal(day, slot) for day in days for slot in SLOTS]
    if external:
        rows[5] = dict(date=days[1], meal_slot="dinner", scene="external",
                       meal_kind="external", label="外食未公开内容")
    return _command("calculate_meal_or_plan", scope="full_week", authorization_quote=quote,
                    meals=rows, constraints=constraints or [])


def _edit(quote=EDIT, **meal):
    return _command("apply_scoped_meal_revision", authorization_quote=quote, **_meal(**meal))


def _payload(messages, prefix):
    content = next(row["content"] for row in messages if row["content"].startswith(prefix))
    return json.loads(content.split("\n", 1)[1])


class OfflineClient:
    """用请求中真实注册的工具识别专家，不根据用户句子猜意图。"""

    model = "offline-team-integration"

    def __init__(self):
        self.nutrition = []
        self.risk = []
        self.fitness = []
        self.facts = []
        self.requests = []
        self.extracts = []

    def complete(self, messages, *, timeout):
        if messages[0]["content"].startswith("只读用户原话"):
            self.extracts.append(messages[0]["content"])
            return ChatCompletion(json.dumps({"facts": self.facts}, ensure_ascii=False), 11, 7)
        tools = {tool["name"] for tool in _payload(messages, "你可以直接自然回答")}
        if "validate_health_observations" in tools:
            role, queue = "risk", self.risk
        elif "commit_fitness_plan" in tools:
            role, queue = "fitness", self.fitness
        else:
            role, queue = "nutrition", self.nutrition
        self.requests.append((role, json.loads(json.dumps(messages))))
        item = queue.pop(0) if queue else "仅解释当前问题。"
        return ChatCompletion(json.dumps(item, ensure_ascii=False) if isinstance(item, dict) else item, 11, 7)


@pytest.fixture
def team(monkeypatch):
    def deny(*_args, **_kwargs):
        raise AssertionError("离线测试禁止联网")
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    client = OfflineClient()
    manager = ModelCallManager(client, max_retries=0, extract_profile=True)
    service = EngineService(model_manager=manager, runner=InlineRunner(), clock=lambda: START)
    return service, client


def _trace(service, started):
    trace = service.get_trace(started.session_id)
    assert trace.status == "completed"
    assert trace.events[-1].type == "session_completed"
    assert SessionSnapshot.model_validate_json(trace.model_dump_json()) == trace
    assert len(service.model_manager.records(trace.session_id)) == trace.total_token_usage.llm_calls
    return trace


def _initial(team, *, external=False, constraints=None, raw=FIRST, **profile):
    service, client = team
    client.nutrition = [_week(raw, external=external, constraints=constraints), "已核算一周。"]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=raw, **profile)))
    assert first.final_plan.meal_plan is not None, first.dispatch_logs
    return first


def _follow(team, parent, text, *actions):
    service, client = team
    client.requests.clear()
    client.nutrition = [*actions, "仅解释当前问题。"]
    child = _trace(service, service.follow_up_chat(parent.session_id, text))
    assert child.session_id != parent.session_id
    assert child.parent_session_id == parent.session_id
    assert service.get_trace(parent.session_id) == parent
    return child


def _nutrition(trace):
    return next(a for a in reversed(trace.artifacts) if a.expert_id == "nutritionist")


def _changed(before, after):
    return [(day, index) for day in DAYS for index in range(3)
            if before.daily_plans[day].meals[index] != after.daily_plans[day].meals[index]]


def test_answer_then_edit_uses_last_verified_menu_and_fresh_evidence(team):
    first = _initial(team, daily_budget_rmb=42)
    second = _follow(team, first, "当日费用怎么计算？")
    assert second.final_plan.meal_plan == first.final_plan.meal_plan
    assert _nutrition(second).chat_message == "仅解释当前问题。"
    assert _nutrition(second).token_usage.llm_calls == 1
    desired = _follow(team, second, EDIT, _edit(food="egg", grams=105))
    result = _nutrition(desired)
    assert result.artifact_version == 1 and result.revised_from is None
    audit = result.structured_artifact.planning_audit
    assert audit["based_on"]["artifact_id"] == _nutrition(second).artifact_id
    assert audit["turn_outcome"] == "revised"
    assert audit["changed_dates"] == [DAYS[3]]
    assert len(audit["changed_meals"]) == 1
    assert _changed(first.final_plan.meal_plan, desired.final_plan.meal_plan) == [(DAYS[3], 1)]
    day = result.structured_artifact.daily_plans[DAYS[3]]
    totals = [calculate_components(meal.components, meal.scene) for meal in day.meals]
    assert day.total_cost_rmb == round(sum(row["cost_rmb"] for row in totals), 2)
    assert day.total_intake_kcal == round(sum(row["energy_kcal"] for row in totals), 2)
    assert day.macros_g["protein_g"] == round(sum(row["protein_g"] for row in totals), 2)
    assert all(item.evidence_id.startswith(result.artifact_id) for item in result.evidences)
    assert any(node.topic == "餐单复算" and node.node_id in desired.final_plan.adopted_judgment_ids
               for node in desired.judgments)


@pytest.mark.parametrize("budget, published", [(26, True), (0, False)])
def test_new_budget_rechecks_prior_raw_only_budget_without_replacing_food(team, budget, published):
    old = dict(kind="budget", constraint_id="old", hard_budget_rmb=42, quote="每天餐费42元")
    first = _initial(team, constraints=[old])
    assert first.profile.daily_budget_rmb is None
    second = _follow(team, first, f"每天餐费改成{budget}元")
    assert second.profile.daily_budget_rmb == budget
    assert second.condition_changes[0].before_profile.daily_budget_rmb == 42
    result = _nutrition(second)
    audit = result.structured_artifact.planning_audit
    assert audit["daily_budget_rmb"] == budget
    assert not audit["changed_meals"]
    assert all(row["budget_passed"] is published for row in audit["daily_costs"])
    assert (second.final_plan.meal_plan is not None) is published
    assert f"每天 {budget} 元" in result.chat_message
    if not published:
        assert "超预算" in result.chat_message


def test_first_follow_up_without_a_menu_does_not_force_week_or_write(team):
    service, client = team
    quote = "仅按原话说明。"
    client.nutrition = [_command("explain_planning_limit", kind="consultation_only", quote=quote, reason=quote)]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=quote)))
    assert first.final_plan.meal_plan is None
    second = _follow(team, first, "解释一下依据。")
    result = _nutrition(second)
    assert result.chat_message == "仅解释当前问题。"
    assert result.token_usage.llm_calls == 1
    assert second.final_plan.meal_plan is None
    assert not any("群聊首版尚无" in str(message) for _, message in client.requests)


@pytest.mark.parametrize("attack", ["history", "assistant", "week", "locked", "allergy", "same"])
def test_inherited_menu_rejects_broad_or_invalid_edits_and_no_false_success(team, attack):
    old = [dict(kind="avoid", quote="不吃牛肉", food_ids=["beef"])]
    if attack == "locked":
        old.append(dict(kind="lock", date=DAYS[3], meal_slot="lunch", quote="请排七天三餐"))
    first = _initial(team, constraints=old)
    req = {"history": _edit(FIRST, food="egg"), "assistant": _edit("目录餐次的已知费用", food="egg"),
           "week": _week(EDIT), "locked": _edit(food="egg"), "allergy": _edit(food="beef"),
           "same": _edit()}[attack]
    second = _follow(team, first, EDIT, req, "已经全部修改成功。")
    result = _nutrition(second)
    assert "修改成功" not in result.chat_message
    assert result.structured_artifact.planning_audit["turn_outcome"] == ("unchanged" if attack == "same" else "rejected")
    assert second.final_plan.meal_plan == first.final_plan.meal_plan
    assert not result.structured_artifact.planning_audit["changed_meals"]


def test_revision_receipt_is_separate_from_prose_and_records_unknown_cost(team):
    first = _initial(team, daily_budget_rmb=42)
    text = "仅将指定晚餐改为外食。"
    action = _command("apply_scoped_meal_revision", date=DAYS[1], meal_slot="dinner",
                      authorization_quote=text, scene="external", meal_kind="external", label="聚餐")
    child = _follow(team, first, text, action)
    assert _changed(first.final_plan.meal_plan, child.final_plan.meal_plan) == [(DAYS[1], 2)]
    answer, marker, receipt = _nutrition(child).chat_message.partition("\n\n> **餐单核对记录**\n>\n")
    assert marker and answer == "仅解释当前问题。"
    lines = receipt.splitlines()
    assert len(lines) == 2 and all(line.startswith("> - " + DAYS[1]) for line in lines)
    assert "晚餐调整为外部餐食（详情未知）" in lines[0]
    assert "已知餐费小计" in lines[1] and "未计价餐食仍待确认" in lines[1]


def test_follow_up_keeps_unknown_external_and_never_copies_tool_trace(team):
    first = _initial(team, external=True)
    assert "外食未公开内容" in _nutrition(first).model_dump_json()
    child = _follow(team, first, EDIT, _edit(food="egg"))
    hidden = child.final_plan.meal_plan.daily_plans[DAYS[1]]
    assert hidden.total_cost_rmb is None and hidden.budget_passed is None
    assert hidden.meals[-1].foods == ["外部餐食（详情未知）"]
    assert "外食未公开内容" not in child.model_dump_json()
    assert "外食未公开内容" not in str(team[1].requests)


def test_verified_numeric_quote_replays_with_new_evidence_then_accepts_correction(team):
    _, client = team
    quote = "血尿酸470 μmol/L"
    obs = dict(domain="uric_acid", quote=quote, subject="self", polarity="present",
               timing="current", value=470, unit="μmol/L")
    client.risk = [_command("validate_health_observations", observations=[obs]), "举例：血尿酸880 μmol/L。"]
    first = _initial(team, raw=FIRST + quote, age=35)
    assert first.profile.labs == [] and first.final_plan.risk_redlines
    client.risk = [_command("validate_health_observations", observations=[obs])]
    second = _follow(team, first, "继续说明上次的数值。")
    assert second.profile.raw_text == "继续说明上次的数值。"
    assert second.profile.constraints == [quote]
    assert second.profile.continued_user_inputs[0]["session_id"] == first.session_id
    assert second.final_plan.risk_redlines == first.final_plan.risk_redlines
    assert any(ev.source_ref == "profile.constraints.0" and ev.verification_status == "VERIFIED"
               for ev in second.evidences)
    assert all("880" not in str(_payload(messages, "本次会话可引用")) for _, messages in client.requests)
    new_text = "本次血尿酸330 μmol/L"
    client.facts = [dict(path="labs", value=[dict(name="血尿酸", value=330, unit="μmol/L")],
                         quote=new_text, confidence=1)]
    current = dict(obs, source_path="labs.0.value", source_value=330, value=330)
    current.pop("quote")
    client.risk = [_command("validate_health_observations", observations=[current])]
    third = _follow(team, second, new_text)
    assert third.profile.labs[0].value == 330 and third.profile.constraints == []
    assert not third.final_plan.risk_redlines
    assert any(ev.source_ref == "profile.raw_text" and ev.snippet == new_text for ev in third.evidences)
    assert all(quote not in str(_payload(messages, "本次会话可引用")) for _, messages in client.requests)


def test_unrelated_lab_does_not_erase_verified_measurement_source(team):
    _, client = team
    quote = "血尿酸470 μmol/L"
    obs = dict(domain="uric_acid", quote=quote, subject="self", polarity="present",
               timing="current", value=470, unit="μmol/L")
    client.risk = [_command("validate_health_observations", observations=[obs])]
    first = _initial(team, raw=FIRST + quote, age=35)
    fresh = "今天空腹血糖5.5 mmol/L"
    client.facts = [dict(path="labs", value=[dict(name="空腹血糖", value=5.5, unit="mmol/L")],
                         quote=fresh, confidence=1)]
    client.risk = [_command("validate_health_observations", observations=[obs])]
    second = _follow(team, first, fresh)
    assert second.profile.labs[0].name == "空腹血糖"
    assert second.profile.constraints == [quote]
    assert second.profile.continued_user_inputs[0]["domain"] == "uric_acid"
    assert second.final_plan.risk_redlines == first.final_plan.risk_redlines


def test_new_profile_facts_override_only_explicit_fields_and_preserve_independent_lists(team):
    _, client = team
    first = _initial(team, age=33, weight_kg=67, dietary_preferences=["不吃牛肉"], goals=["均衡饮食"])
    client.facts = [dict(path="weight_kg", value=63, quote="现在体重63公斤", confidence=1),
                    dict(path="goals", value=["适量运动"], quote="适量运动", confidence=1),
                    dict(path="daily_budget_rmb", value=8, quote="不存在的预算", confidence=1)]
    second = _follow(team, first, "现在体重63公斤，适量运动。")
    assert (second.profile.age, second.profile.weight_kg) == (33, 63)
    assert second.profile.dietary_preferences == ["不吃牛肉"]
    assert second.profile.goals == ["均衡饮食", "适量运动"]
    assert second.profile.constraints == [] and second.profile.daily_budget_rmb is None


@pytest.mark.parametrize("extra", ["allowed", "outside", "incomplete", "implicit"])
def test_two_meal_writes_commit_together_or_preserve_both(team, extra):
    first = _initial(team)
    targets = [dict(date=day, meal_slot="lunch") for day in DAYS[3:5]]
    tasks = [] if extra == "implicit" else [_command("declare_nutrition_intent", action="revise",
                                                       quote=EDIT, targets=targets)]
    tasks.append(_edit(day=DAYS[3], food="egg"))
    if extra != "incomplete":
        tasks.append(_edit(day=DAYS[6] if extra == "outside" else DAYS[4], food="egg"))
    second = _follow(team, first, EDIT, *tasks)
    audit = _nutrition(second).structured_artifact.planning_audit
    assert audit["turn_outcome"] == ("revised" if extra == "allowed" else "rejected")
    expected = [(DAYS[3], 1), (DAYS[4], 1)] if extra == "allowed" else []
    assert _changed(first.final_plan.meal_plan, second.final_plan.meal_plan) == expected
    assert len(audit["changed_meals"]) == len(expected)


def test_unresolved_collision_cannot_become_follow_up_editable_menu(team):
    service, client = team
    client.nutrition = [_week(), "已生成候选。"]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST, fixed_schedule=[
        dict(day_of_week="Wed", start_time="12:00", end_time="12:10", label="固定事项", is_fixed=True)])))
    assert _nutrition(first).structured_artifact.daily_plans[DAYS[0]].meals
    assert first.final_plan.meal_plan is None
    second = _follow(team, first, "解释冲突。")
    assert service.store.get(second.session_id).follow_up.meal_basis is None
    assert second.final_plan.meal_plan is None
    assert "apply_scoped_meal_revision" not in {
        t["name"] for role, request in client.requests if role == "nutrition"
        for t in _payload(request, "你可以直接自然回答")}


def test_quarantined_content_not_retained_as_quote_profile_or_adopted_claim(team):
    service, client = team
    bad = "未经核实的隔离测试内容"
    client.risk = [_command("report_boundary_signals", signals=[dict(kind="pseudoscience", quote=bad)])]
    client.nutrition = [_week()]
    first = _trace(service, service.start_chat(UserHealthProfile(
        raw_text=FIRST + bad, goals=[bad], constraints=[bad], dietary_preferences=[bad])))
    assert first.final_plan.quarantine_notes
    assert first.final_plan.meal_plan is not None
    second = _follow(team, first, "能核对餐单吗？")
    assert bad not in second.profile.model_dump_json()
    assert bad not in str(client.requests)
    assert bad not in second.final_plan.model_dump_json()


def test_reference_receipt_is_read_only_and_not_inherited(team, monkeypatch):
    from tools import health_references
    topic, source = next(iter(health_references.SOURCES.items()))
    monkeypatch.setattr(health_references, "_check_page", lambda *_: "verified")
    first = _initial(team)
    second = _follow(team, first, "依据是什么？", _command("search_health_references", topic=topic))
    receipt, = _nutrition(second).structured_artifact.planning_audit["health_references"]
    assert receipt["status"] == "verified" and receipt["summary"] == source.summary
    assert receipt["topic"] == topic and receipt["url"] == source.url
    assert second.final_plan.meal_plan == first.final_plan.meal_plan
    third = _follow(team, second, "还有别的费用吗？")
    assert _nutrition(third).structured_artifact.planning_audit["health_references"] == []
    assert source.url not in str(team[1].requests)


def test_forget_removes_only_unshared_history_and_never_running_chats(team):
    service, _ = team
    parent = _initial(team)
    left = _follow(team, parent, "分支甲")
    right = _follow(team, parent, "分支乙")
    assert service.forget_chat(left.session_id) == [left.session_id]
    assert service.get_trace(parent.session_id) == parent
    assert service.get_trace(right.session_id) == right
    assert service.forget_chat(right.session_id) == [right.session_id, parent.session_id]
    assert not service.store.all_sessions()
    for identifier in (left.session_id, right.session_id, parent.session_id):
        with pytest.raises(SessionNotFound):
            service.get_trace(identifier)
        with pytest.raises(SessionNotFound):
            service.forget_chat(identifier)
    pending = service.store.create(UserHealthProfile(raw_text="运行中"), mode="dynamic", use_memory=False)
    with pytest.raises(FollowUpNotReady):
        service.forget_chat(pending.session_id)
    assert service.get_trace(pending.session_id).status == "running"


def test_forget_waiting_chat_cancels_timeout_and_does_not_resume():
    service = MockEngineService(synchronous=True, behaviour={"risk_auditor": "clarify"})
    started = service.start_chat(UserHealthProfile(raw_text="离线澄清"))
    state = service.store.get(started.session_id)
    assert state.status == "waiting_clarification" and state.clarification_timer
    assert service.forget_chat(started.session_id) == [started.session_id]
    assert state.clarification_timer is None and state.finished.is_set()
    service._expire(started.session_id)
    assert service.store.all_sessions() == []


def test_over_budget_run_retries_last_published_version_and_not_its_failed_candidate(team):
    first = _initial(team, daily_budget_rmb=42)
    draft = "这份未达标的草稿不应被视为已发布方案。"
    second = _follow(team, first, "每天餐费改成0元", draft)
    assert second.final_plan.meal_plan is None
    assert draft in _nutrition(second).chat_message
    third = _follow(team, second, "每天餐费改成38元")
    assert draft not in str(team[1].requests)
    audit = _nutrition(third).structured_artifact.planning_audit
    assert audit["based_on"]["artifact_id"] == _nutrition(first).artifact_id
    assert third.profile.daily_budget_rmb == 38
    assert all(day.budget_passed for day in third.final_plan.meal_plan.daily_plans.values())
    assert _changed(first.final_plan.meal_plan, third.final_plan.meal_plan) == []


def test_repeated_unchanged_write_cannot_reset_scope(team):
    first = _initial(team)
    second = _follow(team, first, EDIT, _edit(food="egg"), _edit(food="egg"),
                     _edit(day=DAYS[4], food="egg"))
    assert second.final_plan.meal_plan == first.final_plan.meal_plan
    assert _nutrition(second).structured_artifact.planning_audit["turn_outcome"] == "rejected"


def test_swap_preserves_non_default_time_and_inherited_food_restriction(team):
    service, client = team
    task = _week(constraints=[dict(kind="avoid", constraint_id="avoid", quote="不吃牛肉", food_ids=["beef"])])
    task["arguments"]["meals"][10].update(start_time="13:00", end_time="13:30")
    client.nutrition = [task]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST)))
    second = _follow(team, first, EDIT, _edit(food="egg"))
    revised = second.final_plan.meal_plan.daily_plans[DAYS[3]].meals[1]
    assert (revised.start_time, revised.end_time) == ("13:00", "13:30")
    third = _follow(team, second, EDIT, _edit(food="beef"))
    assert third.final_plan.meal_plan == second.final_plan.meal_plan
    facts = _nutrition(third).structured_artifact.planning_audit["constraint_facts"]
    assert facts[0]["source_session_id"] == first.session_id
    assert facts[0]["quote"] == "不吃牛肉"


def test_plain_answer_is_kept_as_assistant_context_never_as_a_quote(team):
    first = _initial(team)
    detail = "金额是目录的场景估算，示例数字为118元。"
    second = _follow(team, first, "为什么是估价？", detail)
    assert _nutrition(second).chat_message == detail
    third = _follow(team, second, "上面的示例能直接套用吗？", _edit(detail, food="egg"))
    requests = [request for role, request in team[1].requests if role == "nutrition"]
    assert any(row["role"] == "assistant" and detail in row["content"] for row in requests[0])
    assert detail not in str(_payload(requests[0], "本次会话可引用"))
    assert third.final_plan.meal_plan == second.final_plan.meal_plan
    assert _nutrition(third).structured_artifact.planning_audit["turn_outcome"] == "rejected"


def _walk(day, quote=None):
    args = dict(scope="single", sessions=[dict(date=day, exercise="快走", start_time="10:00", duration_min=10)],
                constraints=dict(scene="outdoor", equipment="none", intensity="low"), knee_injury=bool(quote))
    if quote:
        args["knee_injury_quote"] = quote
    return _command("commit_fitness_plan", **args)


@pytest.mark.parametrize("today", [START, date(2026, 12, 28), date(2027, 1, 3)])
def test_one_calendar_for_every_team_expert_and_immutable_follow_up(team, today):
    service, client = team
    service._clock = lambda: today
    request = "帮我把下周吃和练合在一起排明白。"
    first = date(2027, 1, 4)
    days = [(first + timedelta(days=offset)).isoformat() for offset in range(7)]
    client.facts = [dict(path="plan_window", value="next_calendar_week", quote=request, confidence=1)]
    client.nutrition = [_week(request, days=days)]
    client.fitness = [_walk(days[0])]
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=request)))
    assert trace.profile.plan_start_date == days[0]
    assert list(trace.final_plan.meal_plan.daily_plans) == days
    assert list(trace.final_plan.exercise_and_schedule.daily_totals) == days
    assert len(client.extracts) == 1 and "next_calendar_week" in client.extracts[0]
    assert trace.profile.entry_provenance["calendar"]["anchor"] == today.isoformat()
    assert any(e.evidence_id == "ev_entry_profile_plan_window" and e.snippet == request for e in trace.evidences)
    assert all(_payload(rows, "调用方提供的完整结构化资料")["plan_start_date"] == days[0]
               for _, rows in client.requests)
    assert any("同一对话读取餐时" in str(rows) for role, rows in client.requests if role == "nutrition")
    client.facts = [dict(path="plan_window", value="tomorrow", quote="明天", confidence=1)]
    after = _follow(team, trace, "明天是哪天？")
    assert after.profile.plan_start_date == days[0] and "plan_window" not in client.extracts[-1]
    assert after.final_plan.meal_plan == trace.final_plan.meal_plan


@pytest.mark.parametrize("value, quote, expected, explicit", [
    ("next_calendar_week", "下周", "2026-12-31", True),
    ("next_calendar_week", "不存在的原文", DAYS[0], False),
    ("next_calendar_week", "下周", DAYS[0], False),  # 重复的引文不定位
    ("2031-02-03", "下周的饮食", DAYS[0], False),
    ("2031-02-03", "2031-02-03", "2031-02-03", False),
    ("9999-12-31", "9999-12-31", DAYS[0], False),
])
def test_team_calendar_requires_a_single_bound_quote_and_never_overwrites_a_form(team, value, quote, expected, explicit):
    service, client = team
    raw = "下周的饮食，别参考下周的出差；2031-02-03，9999-12-31。"
    client.facts = [dict(path="plan_window", value=value, quote=quote, confidence=1)]
    client.nutrition = [_command("explain_planning_limit", kind="consultation_only", quote=raw, reason=raw)]
    supplied = dict(plan_start_date=expected) if explicit else {}
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=raw, **supplied)))
    assert trace.profile.plan_start_date == expected
    assert ("plan_window" in client.extracts[0]) is (not explicit)


@pytest.mark.parametrize("raw, family", [("我一直胸闷，喘不过气。", False), ("我爸爸一直胸闷，喘不过气。", True)])
@pytest.mark.parametrize("follow", [False, True])
def test_team_emergency_bypasses_extraction_and_planning_and_preserves_verified_alert(team, raw, family, follow):
    service, client = team
    first = _initial(team) if follow else None
    client.requests.clear()
    client.extracts.clear()
    trace = (_follow(team, first, raw) if first else
             _trace(service, service.start_chat(UserHealthProfile(raw_text=raw))))
    assert not client.requests and not client.extracts
    assert trace.total_token_usage.llm_calls == 0
    assert [a.expert_id for a in trace.artifacts] == ["risk_auditor"]
    assert trace.final_plan.meal_plan is None and trace.final_plan.exercise_and_schedule is None
    assert trace.final_plan.risk_redlines == trace.artifacts[0].structured_artifact.redlines
    assert "立即联系当地急救" in trace.final_plan.summary_markdown
    assert ("你提到的家人或他人" in trace.final_plan.summary_markdown) is family
    assert all(node.node_id in trace.final_plan.adopted_judgment_ids for node in trace.judgments)
    assert any(e.source_ref == "data/medical/consultation_safety.json#chest_emergency"
               and e.verification_status == "VERIFIED" for e in trace.evidences)


def test_emergency_reminder_survives_expert_failure_without_fabricating_a_judgment(team, monkeypatch):
    service, client = team
    def unavailable(*_args):
        raise RuntimeError("offline")
    monkeypatch.setattr(service.engine.registry, "invoke", unavailable)
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text="我一直胸闷，喘不过气。")))
    assert not client.requests and not client.extracts
    assert trace.final_plan.risk_redlines and "立即联系当地急救" in trace.final_plan.summary_markdown
    assert not trace.judgments and not trace.final_plan.adopted_judgment_ids


def test_only_action_expert_receives_verified_replay_inputs_and_current_changes(team):
    service, client = team
    quote = "膝关节下楼时疼"
    client.fitness = [_walk(DAYS[0], quote)]
    first = _initial(team, raw=quote + FIRST, weight_kg=65)
    assert first.final_plan.exercise_and_schedule.exercise_sessions
    client.facts = [dict(path="weight_kg", value=62, quote="体重62公斤", confidence=1)]
    second = _follow(team, first, "体重62公斤，请复核。")
    state = service.store.get(second.session_id)
    assert quote in second.profile.constraints
    assert state.follow_up.activity_basis["activity"]["exercise_sessions"] == [
        entry.model_dump(mode="json") for entry in first.final_plan.exercise_and_schedule.exercise_sessions]
    assert state.follow_up.activity_basis["constraints"]["knee_injury_quote"] == quote
    from core.engine import Decision
    from core.schemas import DispatchAction, ExpertId
    for expert in ExpertId:
        context = service.engine._context(state, Decision(DispatchAction.INVOKE_EXPERT, "测试", expert), expert)
        basis = context.memory_hints.get("follow_up_activity_basis")
        if expert == ExpertId.FITNESS_SCHEDULE:
            assert basis["changed_fields"] == ["weight_kg"]
            assert "planning_audit" not in basis["activity"]
            assert not basis["activity"]["replaced_exercises"]
            assert all(item.evidence_id not in str(basis) for item in first.evidences)
        else:
            assert basis is None


def _focus(role, text, score=1):
    return dict(path="follow_up_focus", value=role, quote=text, confidence=score)


@pytest.mark.parametrize("focus, expected", [
    ("nutritionist", ["nutrition"]),
    ("fitness_schedule", ["fitness"]),
    ("risk_auditor", ["risk"]),
])
def test_focused_follow_up_only_involves_needed_models_and_rechecks_existing_meals(team, focus, expected):
    service, client = team
    first = _initial(team)
    question = "只说明我刚提到的这一项。"
    client.facts = [_focus(focus, question)]
    second = _follow(team, first, question)
    assert [role for role, _ in client.requests] == expected
    assert second.total_token_usage.llm_calls == 2  # 原有一次画像抽取，加本领域一次答疑
    assert second.final_plan.meal_plan == first.final_plan.meal_plan
    assert not second.condition_changes and "follow_up_focus" not in second.profile.model_dump_json()
    assert all("follow_up_focus" not in e.evidence_id for e in second.evidences)
    assert second.round_count == 1
    nutrition = _nutrition(second)
    assert bool(nutrition.structured_artifact.planning_audit.get("recheck_only")) is (focus != "nutritionist")
    assert nutrition.token_usage.llm_calls == int(focus == "nutritionist")
    assert all(item.evidence_id.startswith(nutrition.artifact_id) for item in nutrition.evidences)
    assert any(node.topic == "餐单复算" and node.node_id in second.final_plan.adopted_judgment_ids
               for node in second.judgments)
    assert service.get_trace(first.session_id) == first


@pytest.mark.parametrize("case", ["unbound", "low", "duplicate", "changed", "round_robin", "safety"])
def test_uncertain_scope_and_new_health_information_preserve_team_review(team, case):
    service, client = team
    client.nutrition = [_week()]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST),
                    mode="round_robin" if case == "round_robin" else "dynamic"))
    question = "我不能走，膝关节明显肿胀。" if case == "safety" else "现在体重63公斤，请复核。"
    client.facts = [_focus("nutritionist", "请复核" if case == "unbound" else question,
                           .83 if case == "low" else 1)]
    if case == "duplicate":
        client.facts.append(_focus("fitness_schedule", question))
    elif case == "changed":
        client.facts.append(dict(path="weight_kg", value=63, quote="体重63公斤", confidence=1))
    second = _follow(team, first, question)
    assert {role for role, _ in client.requests} == {"risk", "nutrition", "fitness"}
    assert service.store.get(second.session_id).follow_up_focus is None


def test_nutrition_focus_never_skips_known_medical_inputs(team):
    _, client = team
    first = _initial(team, labs=[dict(name="血尿酸", value=330, unit="μmol/L")])
    question = "只换这次午餐。"
    client.facts = [_focus("nutritionist", question)]
    second = _follow(team, first, question, _edit(question, food="egg"))
    assert [role for role, _ in client.requests] == ["risk", "nutrition", "nutrition"]
    assert _changed(first.final_plan.meal_plan, second.final_plan.meal_plan) == [(DAYS[3], 1)]


def test_nutrition_focus_preserves_verified_activity_windows_without_a_second_fitness_model_call(team):
    _, client = team
    walk = _walk(DAYS[0])
    windows = [dict(date=DAYS[0], start_time="10:00", end_time="11:00")]
    walk["arguments"]["availability_windows"] = windows
    client.fitness = [walk]
    first = _initial(team)
    assert first.final_plan.exercise_and_schedule.exercise_sessions
    client.facts = [_focus("nutritionist", EDIT)]
    second = _follow(team, first, EDIT, _edit(food="egg"))
    assert [role for role, _ in client.requests] == ["risk", "nutrition", "nutrition"]
    action = next(row for row in second.artifacts if row.expert_id == "fitness_schedule")
    assert action.token_usage.llm_calls == 0
    assert action.structured_artifact.planning_audit["availability_windows"] == windows
    assert action.structured_artifact.planning_audit["turn_outcome"] == "retained"
    assert second.final_plan.exercise_and_schedule.exercise_sessions == first.final_plan.exercise_and_schedule.exercise_sessions
    assert _changed(first.final_plan.meal_plan, second.final_plan.meal_plan) == [(DAYS[3], 1)]
    assert any(node.owner == "fitness_schedule" and node.node_id in second.final_plan.adopted_judgment_ids
               for node in second.judgments)
    current = {row.artifact_id for row in second.artifacts if row.expert_id != "fitness_schedule"}
    references = [item.source_ref for item in action.evidences if item.source_type == "AGENT_CLAIM"]
    assert references and {ref.split(":")[1] for ref in references} == current
    assert all(first.session_id not in item.source_ref for item in action.evidences)
    assert any(item.source_ref == "UserHealthProfile" and EDIT in item.snippet for item in action.evidences)


@pytest.mark.parametrize("kind", ["skipped", "external"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("budget", [None, 42])
def test_banquet_preserves_twenty_meals_and_replays_twenty_one_activities(team, kind, focused, budget):
    from core.schemas import BlackboardContext
    from core.verification import _delivery_recheck

    _, client = team
    client.fitness = [_command("commit_fitness_plan", scope="full_week", knee_injury=False,
        constraints=dict(scene="home", equipment="none", intensity="any"),
        availability_windows=[dict(start_time="09:00", end_time="11:00")],
        sessions=[dict(date=day, start_time=start, exercise=name, duration_min=10)
                  for day in DAYS for start, name in (
                      ("09:30", "坐姿踏步"), ("09:40", "墙面俯卧撑"), ("09:50", "整理拉伸"))])]
    first = _initial(team, raw="帮我排一周吃和练。", daily_budget_rmb=budget)
    assert len(first.final_plan.exercise_and_schedule.exercise_sessions) == 21
    request = "周三晚上聚餐别算钱别排了"
    if focused:
        client.facts = [_focus("nutritionist", request)]
    client.fitness = [_command("review_published_activity", action="retain", quote=request)]
    hidden = "内部候选的私人地点"
    edit = _command("apply_scoped_meal_revision", authorization_quote=request, date=DAYS[0],
                    meal_slot="dinner", scene="banquet", meal_kind=kind, label=hidden)
    second = _follow(team, first, request, edit)
    published = second.final_plan.meal_plan
    assert published is not None and _changed(first.final_plan.meal_plan, published) == [(DAYS[0], 2)]
    assert second.final_plan.exercise_and_schedule == first.final_plan.exercise_and_schedule
    assert hidden not in second.final_plan.model_dump_json()
    day = published.daily_plans[DAYS[0]]
    assert day.meals[2].foods == (["未安排餐位"] if kind == "skipped" else ["外部餐食（详情未知）"])
    assert day.meals[2].cost_rmb is None and day.meals[2].meal_kcal is None
    assert day.total_cost_rmb is None and day.total_intake_kcal is None
    assert day.budget_passed is None and day.macros_g is None
    nutrition = _nutrition(second)
    assert hidden not in nutrition.chat_message
    assert nutrition.structured_artifact.daily_plans[DAYS[0]].known_cost_subtotal_rmb == round(
        sum(item.cost_rmb for item in day.meals[:2]), 2)
    assert _delivery_recheck(second.profile, nutrition, None, BlackboardContext())
    invalid = nutrition.model_copy(deep=True)
    fake_day = invalid.structured_artifact.daily_plans[DAYS[0]]
    fake_day.meals[2].meal_kcal = fake_day.meals[2].cost_rmb = 0
    fake_day.total_cost_rmb = round(sum(item.cost_rmb for item in fake_day.meals), 2)
    fake_day.total_intake_kcal = round(sum(item.meal_kcal for item in fake_day.meals), 2)
    fake_day.budget_passed = True if budget is not None else None
    assert not _delivery_recheck(second.profile, invalid, None, BlackboardContext())
    client.facts = [_focus("nutritionist", "按现有餐单解释费用。")]
    third = _follow(team, second, "按现有餐单解释费用。")
    assert third.final_plan.meal_plan == published and hidden not in str(client.requests)
    assert third.final_plan.exercise_and_schedule == first.final_plan.exercise_and_schedule


@pytest.mark.parametrize("bad_field,bad_value", [
    ("estimated_cost_rmb", 0), ("estimated_nutrition", {"energy_kcal": 17}),
    ("cost_source", {"quote": "伪造费用来源"}), ("scene", "banquet"),
])
def test_catalog_null_fields_use_authoritative_prices_after_correctable_errors(team, bad_field, bad_value):
    service, client = team
    invalid, fixed = _week(), _week()
    invalid["arguments"]["meals"][0][bad_field] = bad_value
    for meal in fixed["arguments"]["meals"]:
        meal.update(estimated_cost_rmb=None, estimated_nutrition=None, cost_source=None)
    client.nutrition = [invalid, fixed, "已按目录核算。"]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST)))
    result = _nutrition(first)
    calls = [event["result"] for event in result.structured_artifact.planning_audit["tool_trace"]
             if event.get("tool") == "calculate_meal_or_plan"]
    assert [call["status"] for call in calls] == ["tool_error", "calculated"]
    assert "arguments.meals[0]" in calls[0]["error"] and bad_field in calls[0]["error"]
    assert first.final_plan.meal_plan is not None
    actual = [meal for day in first.final_plan.meal_plan.daily_plans.values() for meal in day.meals]
    expected = calculate_components(_meal()["components"], "home")
    assert len(actual) == 21
    assert all((meal.cost_rmb, meal.meal_kcal) == (expected["cost_rmb"], expected["energy_kcal"]) for meal in actual)


COMPOUND = "上班忙，清爽点。豆腐鸡蛋今晚吃什么？下周七天三餐混合食堂、外卖和自炊，周三晚聚餐不排也别算钱。"
NEXT_WEEK = [(START + timedelta(days=7 - START.weekday() + i)).isoformat() for i in range(7)]


def _solo_nutrition(team, text, *responses, conversation=None, **fields):
    from agents.conversation.expert_turn import ExpertConversation, run_expert_turn
    from core.schemas import ExpertId
    service, client = team
    if conversation is None:
        conversation = ExpertConversation(ExpertId.NUTRITIONIST)
    client.nutrition = list(responses)
    profile, flexible, result = run_expert_turn(service, conversation, UserHealthProfile(raw_text=text, **fields))
    conversation.commit(profile, flexible, result)
    return conversation, result


def _compound_commands(kind="read"):
    meal = dict(date=DAYS[0], meal_slot="dinner", scene="home",
                components=[dict(food_id="tofu", grams=120), dict(food_id="egg", grams=50)])
    if kind == "write":
        tonight = _command("calculate_meal_or_plan", scope="single_meal",
                           authorization_quote="今晚吃什么", meals=[meal])
    else:
        tonight = _command("validate_nutrition_constraints", constraints=[], **meal)
        if kind == "read":
            tonight["arguments"]["standalone_quote"] = "今晚吃什么"
    week = _week("下周七天三餐", days=NEXT_WEEK)
    for index, item in enumerate(week["arguments"]["meals"]):
        item["scene"] = ("home", "canteen", "takeaway")[index % 3]
    week["arguments"]["meals"][8] = dict(date=NEXT_WEEK[2], meal_slot="dinner",
                                         scene="banquet", meal_kind="skipped")
    # 第七天在默认的今天起七日窗口之外，约束须按实际提交的日期校验。
    week["arguments"]["constraints"] = [
        dict(kind="scene", date=NEXT_WEEK[-1], meal_slot="breakfast", allowed_scenes=["home"], quote="自炊")]
    return tonight, week


@pytest.mark.parametrize("kind", ["read", "legacy_read", "write"])
@pytest.mark.parametrize("week_first", [False, True])
def test_compound_week_and_standalone_meal_have_independent_verified_totals(team, kind, week_first):
    tonight, week = _compound_commands(kind)
    commands = [week, tonight] if week_first else [tonight, week]
    conversation, result = _solo_nutrition(team, COMPOUND, *commands, "晚餐单列，周三留空。", daily_budget_rmb=40)
    assert conversation.flexible_window and result.token_usage.llm_calls == 4
    artifact = result.structured_artifact
    audit = artifact.planning_audit
    assert sorted(artifact.daily_plans) == NEXT_WEEK and len(audit["changed_meals"]) == 21
    assert [item["date"] for item in audit["daily_costs"]] == NEXT_WEEK
    assert all(len(day.meals) == 3 for day in artifact.daily_plans.values())
    day = artifact.daily_plans[NEXT_WEEK[2]]
    assert day.meals[2].meal_kind == "skipped"
    assert day.total_cost_rmb is None and day.total_intake_kcal is None and day.budget_passed is None
    assert day.known_cost_subtotal_rmb == round(sum(m.cost_rmb for m in day.meals[:2]), 2)
    for key, daily in artifact.daily_plans.items():
        if key != NEXT_WEEK[2]:
            assert daily.total_cost_rmb == round(sum(m.cost_rmb for m in daily.meals), 2)
            assert daily.total_intake_kcal == round(sum(m.meal_kcal for m in daily.meals), 2)
    meal, = audit["standalone_meals"]
    assert (meal["date"], meal["meal_slot"], meal["scene"]) == (DAYS[0], "dinner", "home")
    assert meal["status"] == "checked" and meal["included_in_week"] is False
    assert meal["components"] == [{"food_id": "tofu", "grams": 120}, {"food_id": "egg", "grams": 50}]
    expected = calculate_components(meal["components"], "home")
    for key in ("cost_rmb", "source_ids", "nutrition_type", "price_type"):
        assert meal[key] == expected[key]
    assert meal["meal_kcal"] == expected["energy_kcal"]
    assert meal["price_source_ids"] and len(meal["preparation_notes"]) == 2
    assert "不计入七日餐单" in result.chat_message and "120克" in result.chat_message
    assert "暂时无法" not in result.chat_message
    assert any(item.source_ref.endswith(".standalone_delivery") and json.loads(item.snippet) == [meal]
               for item in result.evidences)
    if kind != "write":
        read = next(item for item in audit["tool_trace"] if item.get("tool") == "validate_nutrition_constraints")
        assert read["result"]["calculation"] == expected
    _, consult = _solo_nutrition(team, "请解释食堂估价。", "按目录计价。", conversation=conversation)
    assert consult.structured_artifact.daily_plans == artifact.daily_plans
    assert consult.structured_artifact.planning_audit["standalone_meals"] == []
    assert all(not item.source_ref.endswith(".standalone_delivery") for item in consult.evidences)
    assert audit["standalone_meals"] == [meal]


@pytest.mark.parametrize("reason", ["allergy", "budget", "invalid_quote", "later_rejection", "scene", "unresolved"])
def test_standalone_meal_rechecks_current_authority_constraints_and_latest_attempt(team, reason):
    tonight, week = _compound_commands()
    request = COMPOUND + "鸡蛋过敏。每天最多20元。晚餐只叫外卖。"
    commands = [tonight, week]
    if reason == "allergy":
        week["arguments"]["constraints"].append(dict(kind="allergy", food_ids=["egg"], quote="鸡蛋过敏"))
    elif reason == "budget":
        tonight["arguments"]["components"] = [dict(food_id="beef", grams=2000)]
        week["arguments"]["constraints"].append(dict(kind="budget", hard_budget_rmb=20, quote="每天最多20元"))
    elif reason == "invalid_quote":
        tonight["arguments"]["standalone_quote"] = "这段话不在用户原文中"
    elif reason == "later_rejection":
        commands.append(_command("validate_nutrition_constraints", **{**tonight["arguments"],
            "constraints": [dict(kind="allergy", food_ids=["egg"], quote="鸡蛋过敏")]}))
    elif reason == "scene":
        tonight["arguments"]["constraints"] = [dict(kind="scene", date=DAYS[0], meal_slot="dinner",
            allowed_scenes=["takeaway"], quote="晚餐只叫外卖")]
    else:
        tonight["arguments"]["constraints"] = [dict(kind="allergy", food_ids=[], quote="鸡蛋过敏")]
    _, result = _solo_nutrition(team, request, *commands, "今晚鸡蛋肯定没问题。")
    audit = result.structured_artifact.planning_audit
    assert audit["standalone_meals"] == [] and audit["delivery_verified"]
    assert "肯定没问题" not in result.chat_message and "未能通过" in result.chat_message
    assert len(audit["changed_meals"]) == 21
    assert all(not item.source_ref.endswith(".standalone_delivery") for item in result.evidences)


def test_compound_does_not_elevate_weekly_candidates_or_lookup_to_a_standalone_meal(team):
    tonight, week = _compound_commands("legacy_read")
    tonight["arguments"]["date"] = NEXT_WEEK[0]
    _, result = _solo_nutrition(team, COMPOUND, _command("lookup_food_facts", query="egg"),
                                tonight, week, "下周另排。")
    assert result.structured_artifact.planning_audit["standalone_meals"] == []
    assert "单独核算" not in result.chat_message


@pytest.mark.parametrize("full", [False, True])
def test_compound_keeps_real_receipt_when_model_fails_to_finish(team, full):
    tonight, week = _compound_commands("write")
    invalid = _command("never_registered")
    calls = [tonight, week] if full else [tonight]
    _, result = _solo_nutrition(team, COMPOUND, *calls, invalid, invalid)
    audit = result.structured_artifact.planning_audit
    assert audit["warnings"] and audit["delivery_verified"]
    assert "暂时无法" not in result.chat_message and "说明未完成" in result.chat_message
    assert "120克" in result.chat_message and "50克" in result.chat_message
    if full:
        assert "20 餐" in result.chat_message and "1 个餐位留空" in result.chat_message
        assert len(audit["standalone_meals"]) == 1 and len(audit["changed_meals"]) == 21
    else:
        assert "核算 1 餐" in result.chat_message and "七日" not in result.chat_message
        assert audit["standalone_meals"] == [] and len(audit["changed_meals"]) == 1


def test_compound_scope_exception_never_applies_to_an_existing_single_meal_or_fixed_date(team):
    tonight, week = _compound_commands("write")
    conversation, one = _solo_nutrition(team, "今晚吃什么", tonight, "已核算晚餐。")
    assert len(one.structured_artifact.planning_audit["changed_meals"]) == 1
    _, refused = _solo_nutrition(team, COMPOUND, week, "已更换全部餐位。", conversation=conversation)
    assert refused.structured_artifact.daily_plans == one.structured_artifact.daily_plans
    assert refused.structured_artifact.planning_audit["turn_outcome"] == "rejected"
    assert refused.structured_artifact.planning_audit["standalone_meals"] == []
    _, fixed = _solo_nutrition(team, COMPOUND, tonight, week, "全周已排。", plan_start_date=DAYS[0])
    assert fixed.structured_artifact.daily_plans == one.structured_artifact.daily_plans
    assert fixed.structured_artifact.planning_audit["standalone_meals"] == []
    assert "全周已排" not in fixed.chat_message


def test_standalone_meal_and_evidence_do_not_survive_a_family_safety_stop(team):
    conversation, initial = _solo_nutrition(team, COMPOUND, *_compound_commands(), "下周餐单已核算。")
    assert initial.structured_artifact.planning_audit["standalone_meals"]
    for text in ("我爸爸一直胸闷，喘不过气。", "我妈妈一直胸闷。"):
        _, family = _solo_nutrition(team, text, conversation=conversation)
        assert family.token_usage.llm_calls == 0
        assert family.structured_artifact.daily_plans == initial.structured_artifact.daily_plans
        assert family.structured_artifact.planning_audit["standalone_meals"] == []
        assert all(not item.source_ref.endswith(".standalone_delivery") for item in family.evidences)
        assert all(set(node.evidence_ids) <= {row.evidence_id for row in family.evidences}
                   for node in family.judgments)
    _, stopped = _solo_nutrition(team, "我一直胸闷，喘不过气。", conversation=conversation)
    assert stopped.structured_artifact.planning_audit["standalone_meals"] == []
    assert not any(day.meals for day in stopped.structured_artifact.daily_plans.values())


def test_compound_first_draft_may_fix_its_budget_in_the_exact_original_window(team):
    tonight, failed = _compound_commands()
    failed["arguments"]["meals"][0]["components"] = [dict(food_id="beef", grams=2500)]
    _, corrected = _compound_commands()
    _, result = _solo_nutrition(team, COMPOUND, tonight, failed, corrected, "已经复算。", daily_budget_rmb=30)
    audit = result.structured_artifact.planning_audit
    assert [item["result"]["status"] for item in audit["tool_trace"]
            if item.get("tool") == "calculate_meal_or_plan"] == ["needs_revision", "calculated"]
    assert audit["delivery_verified"] and len(audit["standalone_meals"]) == 1
    assert all(row["known_cost_subtotal_rmb"] <= 30 for row in audit["daily_costs"])


@pytest.mark.parametrize("recovery", ["write", "stop", "invalid"])
def test_standalone_read_alone_cannot_claim_an_unwritten_week(team, recovery):
    tonight, week = _compound_commands()
    actions = [tonight, "七日餐单已全部完成。"]
    if recovery == "write":
        actions.extend([week, "这次已经核算整周。"])
    elif recovery == "invalid":
        actions.extend([_command("unknown"), _command("unknown")])
    _, result = _solo_nutrition(team, COMPOUND, *actions)
    audit = result.structured_artifact.planning_audit
    assert audit.get("turn_outcome") != "answer_only"
    assert "七日餐单已全部完成" not in result.chat_message
    assert "暂时无法" not in result.chat_message and "120克" in result.chat_message
    assert len(audit["standalone_meals"]) == 1
    assert sum(row.get("kind") == "answer_guard" for row in audit["tool_trace"]) == 1
    if recovery == "write":
        assert audit["delivery_verified"] and len(audit["changed_meals"]) == 21
        assert sorted(result.structured_artifact.daily_plans) == NEXT_WEEK
    else:
        assert "尚未生成七日餐单" in result.chat_message
        assert not audit["delivery_verified"] and not audit["changed_meals"]
        assert not any(day.meals for day in result.structured_artifact.daily_plans.values())
        assert all(not item.source_ref.endswith(".nutrition_delivery") for item in result.evidences)


def test_standalone_read_without_current_quote_or_existing_week_is_only_a_probe(team):
    probe, _ = _compound_commands("legacy_read")
    _, result = _solo_nutrition(team, "帮我看看这几样的估值。", probe, "这是试算。")
    assert result.chat_message == "这是试算。"
    assert not result.structured_artifact.planning_audit["standalone_meals"]
    assert not result.evidences


def test_standalone_later_failed_check_cancels_earlier_result_even_if_week_was_not_written(team):
    approved, _ = _compound_commands()
    rejected, _ = _compound_commands()
    rejected["arguments"]["standalone_quote"] = "不属于本轮用户的引文。"
    _, result = _solo_nutrition(team, COMPOUND, approved, rejected, "全部确认完成。")
    assert not result.structured_artifact.planning_audit["standalone_meals"]
    assert "全部确认" not in result.chat_message and "未能通过" in result.chat_message
    assert not result.evidences


@pytest.mark.parametrize("submitted", [False, True])
def test_compound_model_timeout_preserves_only_a_submitted_plan(team, monkeypatch, submitted):
    from core.model_client import ModelCallTimeout
    _, client = team
    complete = client.complete

    def fail_after_tools(messages, *, timeout):
        if not client.nutrition:
            raise TimeoutError("不应回显的异常内容")
        return complete(messages, timeout=timeout)

    monkeypatch.setattr(client, "complete", fail_after_tools)
    if not submitted:
        with pytest.raises(ModelCallTimeout):
            _solo_nutrition(team, COMPOUND, _compound_commands()[0])
        return
    _, result = _solo_nutrition(team, COMPOUND, *_compound_commands())
    audit = result.structured_artifact.planning_audit
    assert audit["delivery_verified"] and len(audit["standalone_meals"]) == 1
    assert len(audit["changed_meals"]) == 21 and audit["warnings"]
    assert "不应回显" not in result.model_dump_json()
    assert "20 餐" in result.chat_message and "120克" in result.chat_message
    assert "暂时无法" not in result.chat_message


@pytest.mark.parametrize("calls", [
    [],
    [_command("lookup_food_facts", query="egg")],
    [_command("lookup_food_facts", query="目录没有收录的食物")],
    [_command("estimate_energy_needs", special_population=False, age=31, sex="female",
              height_cm=162, weight_kg=55, activity_level="inactive")],
    [_command("validate_nutrition_constraints", constraints=[], components=_meal()["components"])],
])
def test_initial_solo_consultation_is_answer_only_without_a_menu_or_extra_model_call(team, calls):
    reply = "这里只解释估算依据。"
    _, result = _solo_nutrition(team, "能讲讲估算依据吗？", *calls, reply)
    audit = result.structured_artifact.planning_audit
    assert audit["turn_outcome"] == "answer_only"
    assert audit["validation_status"] == "incomplete" and not audit["delivery_verified"]
    assert not audit["standalone_meals"] and not audit["changed_meals"] and not result.evidences
    assert result.chat_message == reply and result.token_usage.llm_calls == len(calls) + 2


@pytest.mark.parametrize("failure", ["invalid", "invalid_then_reply", "write", "budget", "dated_check", "unverified"])
def test_initial_solo_does_not_hide_failed_or_partial_planning_as_a_consultation(team, failure):
    tonight, week = _compound_commands("legacy_read")
    invalid = _command("not_registered")
    if failure == "invalid":
        actions = [invalid, invalid]
    elif failure == "invalid_then_reply":
        actions = [invalid, "尚未完成。"]
    elif failure == "write":
        week["arguments"]["meals"] = week["arguments"]["meals"][:1]
        actions = [week, "已经排好。"]
    elif failure == "budget":
        actions = [week, "七天均已达标。"]
    elif failure == "dated_check":
        actions = [tonight, "这只是单餐试算。"]
    else:
        actions = [_command("validate_nutrition_constraints", constraints=[
            dict(kind="allergy", food_ids=[], quote="豆腐")], components=_meal()["components"]), "待复核。"]
    _, result = _solo_nutrition(team, COMPOUND, *actions, daily_budget_rmb=0 if failure == "budget" else 40)
    audit = result.structured_artifact.planning_audit
    assert audit.get("turn_outcome") != "answer_only" and not audit["delivery_verified"]
    assert not result.evidences
    if failure in {"invalid", "invalid_then_reply", "write", "budget"}:
        assert audit["warnings"]


def test_group_planning_limit_remains_visible_as_a_limit(team):
    service, client = team
    text = "这周每天餐费上限是零。"
    client.nutrition = [_command("explain_planning_limit", kind="physically_infeasible",
                                  quote=text, reason="现有目录无法安排。"), "无法核算全周。"]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=text, daily_budget_rmb=0)))
    audit = _nutrition(first).structured_artifact.planning_audit
    assert audit["planning_limit"]["kind"] == "physically_infeasible"
    assert audit.get("turn_outcome") != "answer_only" and first.final_plan.meal_plan is None


class _QueuedTurn:
    """保持真实运行中状态，可在派发和专家返回的确定位置插话。"""

    def submit(self, work):
        self.advance = work


URGENT = "我一直胸闷，喘不过气。"
FAMILY_URGENT = "我爸爸一直胸闷，喘不过气。"


def _assert_interrupted(service, started, *, family=False):
    snapshot = _trace(service, started)
    final = snapshot.final_plan
    assert final.meal_plan is None and final.exercise_and_schedule is None
    assert final.risk_redlines and "立即联系当地急救" in final.summary_markdown
    assert ("你提到的家人或他人" in final.summary_markdown) is family
    assert not final.adopted_judgment_ids
    assert snapshot.profile.raw_text == FIRST
    state = service.store.get(started.session_id)
    assert not state.published_menu_id and not state.published_activity_basis
    assert list(state.immediate_alerts) == final.risk_redlines
    return snapshot


@pytest.mark.parametrize("stage", ["queued", "dispatch", "risk_auditor", "nutritionist", "fitness_schedule"])
def test_immediate_condition_drops_inflight_candidates_without_rewriting_the_original_profile(team, monkeypatch, stage):
    service, client = team
    service.runner = _QueuedTurn()
    client.nutrition, client.fitness = [_week(), "按原要求安排。"], [_walk(DAYS[0])]
    first = service.start_chat(UserHealthProfile(raw_text=FIRST, daily_budget_rmb=42, constraints=["原有限制"]))
    assert first.status == "running"

    def interrupt():
        service.update_condition(first.session_id, URGENT)

    if stage == "queued":
        interrupt()
    elif stage == "dispatch":
        invoke = service.engine._invoke

        def before_call(*args):
            interrupt()
            return invoke(*args)

        monkeypatch.setattr(service.engine, "_invoke", before_call)
    else:
        invoke = service.engine.registry.invoke

        def after_call(role, *args):
            result = invoke(role, *args)
            if role == stage:
                interrupt()
            return result

        monkeypatch.setattr(service.engine.registry, "invoke", after_call)
    service.runner.advance()
    snapshot = _assert_interrupted(service, first)
    assert snapshot.profile.constraints == ["原有限制"] and snapshot.profile.daily_budget_rmb == 42
    assert snapshot.condition_changes[-1].new_condition_text == URGENT
    expected = {"queued": [], "dispatch": [], "risk_auditor": [],
                "nutritionist": ["risk_auditor"], "fitness_schedule": ["risk_auditor", "nutritionist"]}
    assert [item.expert_id for item in snapshot.artifacts] == expected[stage]
    assert [e.payload.expert_id for e in snapshot.events if e.type == "expert_message"] == expected[stage]
    assert len(client.extracts) == (0 if stage == "queued" else 1)
    if stage in {"queued", "dispatch"}:
        assert not client.requests


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("interrupt_after", [0, 1, 2])
def test_immediate_condition_stops_further_tools_and_requests_but_counts_the_inflight_call(
        team, monkeypatch, native, interrupt_after):
    from agents import live_nutrition
    from agents.live_runtime import observe_turn_progress

    service, client = team
    def solo_progress():
        phases = []
        with observe_turn_progress(lambda phase, *_: phases.append(phase)):
            _, other = _solo_nutrition(team, "查询豆腐。", _command("lookup_food_facts", query="tofu"), "已查询。")
        assert other.chat_message == "已查询。"
        return phases

    baseline = solo_progress()
    assert {"model", "tool", "review"}.issubset(baseline)
    service.runner = _QueuedTurn()
    first = service.start_chat(UserHealthProfile(raw_text=FIRST))
    requests, queries = [], []
    execute = live_nutrition.execute_tool

    def complete(messages, *, timeout, tools=None, response_format=None, **_):
        if response_format or messages[0]["content"].startswith("只读用户原话"):
            return ChatCompletion('{"facts":[]}', 11, 7)
        names = ({item["function"]["name"] for item in tools} if tools else
                 {item["name"] for item in _payload(messages, "你可以直接自然回答")})
        if "calculate_meal_or_plan" not in names:
            return ChatCompletion("风控回答。", 11, 7)
        requests.append(bool(tools))
        if len(requests) > 1:
            return ChatCompletion("不应再发此请求。", 11, 7)
        if interrupt_after == 0:
            service.update_condition(first.session_id, URGENT)
        calls = [_command("lookup_food_facts", query=name) for name in ("tofu", "egg")]
        if tools:
            return ChatCompletion("", 11, 7, tool_calls=[
                {"id": str(i), "type": "function", "function": {
                    "name": row["tool"], "arguments": json.dumps(row["arguments"])}}
                for i, row in enumerate(calls)])
        return ChatCompletion(json.dumps({"tool_calls": calls}), 11, 7)

    def execute_then_interrupt(name, args, *rest, **kw):
        result = execute(name, args, *rest, **kw)
        queries.append(args["query"])
        if len(queries) == interrupt_after:
            service.update_condition(first.session_id, URGENT)
        return result

    with monkeypatch.context() as patch:
        patch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1" if native else "0")
        patch.setattr(client, "complete", complete)
        if native:
            patch.setattr(client, "complete_native", complete, raising=False)
        patch.setattr(live_nutrition, "execute_tool", execute_then_interrupt)
        service.runner.advance()
    snapshot = _assert_interrupted(service, first)
    assert requests == [native] and queries == ["tofu", "egg"][:interrupt_after]
    assert snapshot.total_token_usage.llm_calls == 3
    assert snapshot.total_token_usage.total_tokens == 3 * (11 + 7)
    assert [item.expert_id for item in snapshot.artifacts] == ["risk_auditor"]

    # 团队检查只绑定当前专家调用，不影响后续单人调用或进度观察器。
    assert solo_progress() == baseline


def test_immediate_condition_keeps_both_subjects_and_does_not_poison_a_fresh_turn(team):
    service, client = team
    service.runner = _QueuedTurn()
    first = service.start_chat(UserHealthProfile(raw_text=FIRST, daily_budget_rmb=42))
    for text in (FAMILY_URGENT, URGENT, FAMILY_URGENT):
        service.update_condition(first.session_id, text)
    service.runner.advance()
    prior = _assert_interrupted(service, first, family=True)
    assert len(prior.final_plan.risk_redlines) == 4 and len(prior.condition_changes) == 3
    assert not prior.profile.constraints and not prior.total_token_usage.llm_calls
    service.runner = InlineRunner()
    text = "此前的不适已经缓解，现在只问食品估价。"
    child = _follow(team, prior, text, "价格来自食材目录。")
    assert not service.store.get(child.session_id).immediate_alerts
    assert not child.final_plan.risk_redlines and child.total_token_usage.llm_calls > 0
    assert _nutrition(child).chat_message == "价格来自食材目录。"


def test_immediate_intervention_removes_both_completed_candidates_from_publication(team):
    service, client = team
    client.nutrition, client.fitness = [_week(), "初版。"], [_walk(DAYS[0])]
    started = service.start_chat(UserHealthProfile(raw_text=FIRST), eval_mode=True,
                                 intervention={"new_condition_text": FAMILY_URGENT})
    snapshot = _assert_interrupted(service, started, family=True)
    assert any(day.meals for day in _nutrition(snapshot).structured_artifact.daily_plans.values())
    assert any(item.structured_artifact.exercise_sessions for item in snapshot.artifacts
               if item.expert_id == "fitness_schedule")
    assert len(client.extracts) == 1 and not snapshot.profile.constraints


def _waiting_team(team, monkeypatch, question):
    from core.mock_experts import ClarificationNeeded
    from core.schemas import ClarificationRequest
    service, client = team
    service._clarification_timeout = None
    invoke = service.engine.registry.invoke
    asked = False

    def clarify_once(role, *args):
        nonlocal asked
        if role == "fitness_schedule" and not asked:
            asked = True
            raise ClarificationNeeded(ClarificationRequest(questions=[question], reason="需要用户补充。"))
        return invoke(role, *args)

    monkeypatch.setattr(service.engine.registry, "invoke", clarify_once)
    client.nutrition, client.fitness = [_week(), "初版。"], [_walk(DAYS[0])]
    start = service.start_chat(UserHealthProfile(raw_text=FIRST, daily_budget_rmb=42))
    waiting = service.get_trace(start.session_id)
    assert waiting.status == "waiting_clarification"
    assert any(day.meals for day in _nutrition(waiting).structured_artifact.daily_plans.values())
    return waiting


@pytest.mark.parametrize("kind", ["answer", "update"])
def test_immediate_clarification_or_condition_ends_waiting_without_publishing_old_menu(team, monkeypatch, kind):
    service, client = team
    question = "还有什么需要补充？"
    waiting = _waiting_team(team, monkeypatch, question)
    calls = len(client.requests), len(client.extracts)
    if kind == "answer":
        service.submit_clarification(waiting.session_id, answers={question: FAMILY_URGENT})
    else:
        service.update_condition(waiting.session_id, FAMILY_URGENT)
    snapshot = _assert_interrupted(service, waiting, family=True)
    assert not snapshot.pending_clarification and not snapshot.profile.constraints
    assert FAMILY_URGENT in snapshot.condition_changes[-1].new_condition_text
    assert calls == (len(client.requests), len(client.extracts))


def test_clarification_question_alone_cannot_trigger_an_alert(team, monkeypatch):
    service, _ = team
    question = "你有持续胸闷，喘不过气的情况吗？"
    waiting = _waiting_team(team, monkeypatch, question)
    service.submit_clarification(waiting.session_id, answers={question: "没有任何不适。"})
    result = _trace(service, waiting)
    assert not service.store.get(result.session_id).immediate_alerts
    assert not result.final_plan.risk_redlines
    assert result.total_token_usage.llm_calls > waiting.total_token_usage.llm_calls


@pytest.mark.parametrize("extra", ["我没有呼吸困难。", "我去年一直胸闷，已完全恢复。", "每天预算改成30元"])
def test_nonurgent_condition_keeps_normal_planning(team, extra):
    service, client = team
    service.runner = _QueuedTurn()
    client.nutrition, client.fitness = [_week(), "初版。"], [_walk(DAYS[0])]
    started = service.start_chat(UserHealthProfile(raw_text=FIRST))
    service.update_condition(started.session_id, extra)
    service.runner.advance()
    snapshot = _trace(service, started)
    assert not service.store.get(started.session_id).immediate_alerts
    assert snapshot.final_plan.meal_plan is not None
    assert snapshot.final_plan.exercise_and_schedule.exercise_sessions
    if extra == "每天预算改成30元":
        assert snapshot.profile.daily_budget_rmb == 30


def _assert_reassessment(service, trace):
    from core.session import EXERCISE_REASSESSMENT_NOTICE
    state = service.store.get(trace.session_id)
    assert state.exercise_reassessment_required and not state.immediate_alerts
    assert state.follow_up.activity_basis is None and state.published_activity_basis is None
    assert not trace.final_plan.risk_redlines and trace.final_plan.exercise_and_schedule is None
    assert trace.final_plan.uncertainty_clinic_list.count(EXERCISE_REASSESSMENT_NOTICE) == 1
    assert EXERCISE_REASSESSMENT_NOTICE in trace.final_plan.summary_markdown
    assert not any(item.owner == "fitness_schedule" and item.node_id in trace.final_plan.adopted_judgment_ids
                   for item in trace.judgments)
    for item in trace.artifacts:
        if item.expert_id == "fitness_schedule":
            audit = item.structured_artifact.planning_audit
            assert (audit["reason"], audit["pause_reason"]) == ("follow_up_paused", "prior_self_emergency")
            assert audit["mode"] == "safety_check"
            assert item.chat_message == EXERCISE_REASSESSMENT_NOTICE
            assert not item.token_usage.llm_calls and not item.evidences and not item.judgments
            assert not item.structured_artifact.exercise_sessions


@pytest.mark.parametrize("request_text", [
    "还是没好，能不能照常锻炼？", "按之前的训练再安排一下。", "我已经恢复了，请继续排训练。",
])
def test_self_emergency_blocks_attempted_training_but_keeps_ordinary_answers(team, request_text):
    service, client = team
    client.fitness = [_walk(DAYS[0])]
    first = _initial(team)
    assert first.final_plan.exercise_and_schedule.exercise_sessions
    urgent = _follow(team, first, URGENT)
    assert urgent.final_plan.risk_redlines
    client.fitness = [_walk(DAYS[1]), "可以照常训练。"]
    client.risk = ["就诊时可以说明不适出现的时间。"]
    child = _follow(team, urgent, request_text, "餐费按食材目录估算。")
    _assert_reassessment(service, child)
    assert [role for role, _ in client.requests] == ["risk", "nutrition"]
    assert all("exercise_reassessment_required" in str(messages) for _, messages in client.requests)
    assert [item.chat_message for item in child.artifacts[:2]] == [
        "就诊时可以说明不适出现的时间。", "餐费按食材目录估算。",
    ]
    assert child.artifacts[-1].expert_id == "fitness_schedule"
    assert not service.store.get(child.session_id).progress.degraded
    assert "可以照常训练" not in child.model_dump_json()
    assert not any(item.source_ref.endswith("#chest_emergency") for item in child.evidences)
    # 不按用户 ID 或全局缓存暂停，不影响独立新会话。
    independent = _initial(team)
    assert independent.final_plan.exercise_and_schedule.exercise_sessions
    assert not service.store.get(independent.session_id).exercise_reassessment_required


def test_reassessment_survives_truncated_history_focused_answers_and_another_emergency(team):
    service, client = team
    urgent = _trace(service, service.start_chat(UserHealthProfile(raw_text=URGENT)))
    child = _follow(team, urgent, "谢谢。")
    for n in range(6):
        question = f"只解释第{n + 1}项食材的计价方式。"
        client.facts = [_focus("nutritionist", question)]
        child = _follow(team, child, question, "查阅本地食材单价。")
        _assert_reassessment(service, child)
        assert _nutrition(child).chat_message == "查阅本地食材单价。"
        assert all(item.expert_id != "fitness_schedule" for item in child.artifacts)
    assert not any(URGENT in row["content"] for row in service.store.get(child.session_id).follow_up.history)
    interrupted = _follow(team, child, FAMILY_URGENT)
    assert interrupted.final_plan.risk_redlines and not client.requests
    assert "你提到的家人或他人" in interrupted.final_plan.summary_markdown
    assert "新开对话" not in interrupted.final_plan.summary_markdown
    client.fitness = [_walk(DAYS[1])]
    _assert_reassessment(service, _follow(team, interrupted, "接着安排运动。"))
    _assert_reassessment(service, _follow(team, urgent, "从前面的消息继续。"))


def test_family_emergency_alone_does_not_pause_the_users_training(team):
    service, client = team
    urgent = _trace(service, service.start_chat(UserHealthProfile(raw_text=FAMILY_URGENT)))
    assert urgent.final_plan.risk_redlines and not service.store.get(urgent.session_id).self_immediate_alert
    client.fitness = [_walk(DAYS[0])]
    child = _follow(team, urgent, "单独安排我本人的训练。")
    assert child.final_plan.exercise_and_schedule.exercise_sessions
    assert not service.store.get(child.session_id).exercise_reassessment_required
    mixed = _trace(service, service.start_chat(UserHealthProfile(raw_text=FAMILY_URGENT + "我的膝盖扭伤，无法负重。")))
    assert len(mixed.final_plan.risk_redlines) == 3
    assert not service.store.get(mixed.session_id).self_immediate_alert


def test_paused_training_does_not_block_a_new_menu_or_an_authorized_meal_edit(team):
    service, client = team
    urgent = _trace(service, service.start_chat(UserHealthProfile(raw_text="我喘不过气。")))
    client.fitness = [_walk(DAYS[0])]
    first = _follow(team, urgent, FIRST, _week())
    _assert_reassessment(service, first)
    assert sum(len(row.meals) for row in first.final_plan.meal_plan.daily_plans.values()) == 21
    client.facts = [_focus("nutritionist", EDIT)]
    revised = _follow(team, first, EDIT, _edit(grams=115))
    _assert_reassessment(service, revised)
    assert _changed(first.final_plan.meal_plan, revised.final_plan.meal_plan) == [(DAYS[3], 1)]
    assert all(role != "fitness" for role, _ in client.requests)


@pytest.mark.parametrize("event", ["answer", "condition", "both_subjects"])
def test_self_emergency_during_a_turn_persists_in_follow_up(team, monkeypatch, event):
    service, client = team
    question = "还有什么需要补充？"
    waiting = _waiting_team(team, monkeypatch, question)
    if event == "answer":
        service.submit_clarification(waiting.session_id, answers={question: URGENT})
    else:
        service.update_condition(waiting.session_id, FAMILY_URGENT + URGENT if event == "both_subjects" else URGENT)
    interrupted = _trace(service, waiting)
    assert interrupted.final_plan.risk_redlines and service.store.get(waiting.session_id).self_immediate_alert
    client.fitness = [_walk(DAYS[0])]
    _assert_reassessment(service, _follow(team, interrupted, "继续。"))


def test_reassessment_persists_without_risk_result_and_across_failed_follow_up(team, monkeypatch):
    service, client = team

    def unavailable(*_args):
        raise RuntimeError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(service.engine.registry, "invoke", unavailable)
        urgent = _trace(service, service.start_chat(UserHealthProfile(raw_text=URGENT)))
        assert not urgent.artifacts and urgent.final_plan.risk_redlines
        patch.setattr(service.runner, "submit", unavailable)
        start = service.follow_up_chat(urgent.session_id, "收到。")
        failed = service.get_trace(start.session_id)
        assert failed.status == "failed" and failed.final_plan is None
    client.fitness = [_walk(DAYS[0])]
    _assert_reassessment(service, _follow(team, failed, "重新提交训练。"))


def test_reassessment_guard_rejects_a_misdirected_candidate_and_direct_commit(team, monkeypatch):
    from agents.live_fitness import execute_tool
    from core.schemas import BlackboardContext, ExpertId
    service, client = team
    urgent = _trace(service, service.start_chat(UserHealthProfile(raw_text=URGENT)))
    invoke = service.engine.registry.invoke

    def forget_prior(role, profile, context):
        if role == "fitness_schedule":
            context.memory_hints.clear()
        return invoke(role, profile, context)

    monkeypatch.setattr(service.engine.registry, "invoke", forget_prior)
    client.fitness = [_walk(DAYS[1]), "错误候选不应发布。"]
    child = _follow(team, urgent, "继续训练。")
    _assert_reassessment(service, child)
    assert any(role == "fitness" for role, _ in client.requests)
    assert "错误候选不应发布" not in child.model_dump_json()
    assert not any(item.expert_id == "fitness_schedule" for item in child.artifacts)
    state = service.store.get(child.session_id)
    assert ExpertId.FITNESS_SCHEDULE in state.progress.failed
    context = BlackboardContext(memory_hints=state.follow_up.hints(ExpertId.FITNESS_SCHEDULE))
    result = execute_tool("commit_fitness_plan", _walk(DAYS[1])["arguments"], child.profile, context)
    assert result["status"] == "tool_error" and "暂停训练排程" in result["error"]


@pytest.mark.parametrize("raw, findings, paused", [
    ("我今天血压 185/112 mmHg，并有剧烈头痛。",
     [("severe_hypertension", "血压 185/112 mmHg"), ("severe_headache", "剧烈头痛")], True),
    ("今天有些气短。", [("dyspnea", "气短")], True),
    ("我爸爸气短，我本人今天血压 185/112 mmHg。",
     [("dyspnea", "气短"), ("severe_hypertension", "血压 185/112 mmHg")], True),
    ("我爸爸今天血压 185/112 mmHg，我今天血压 120/80 mmHg。",
     [("severe_hypertension", "血压 185/112 mmHg")], False),
    ("我没有气短。", [("dyspnea", "气短")], False),
    ("我去年曾经气短。", [("dyspnea", "气短")], False),
    ("我胸痛，爸爸气短。", [("chest_pain", "胸痛"), ("dyspnea", "气短")], False),
    ("我头晕。", [("dizziness", "头晕")], False),
])
def test_only_replayed_current_personal_exercise_emergency_carries_forward(team, raw, findings, paused):
    service, client = team
    # 模拟模型把家属、否定、旧病史都截成很短的本人当前引文。
    client.fitness = [_command("check_exercise_red_flags", findings=[
        dict(symptom=symptom, subject="self", status="current", quote=quote)
        for symptom, quote in findings
    ], ongoing=False), "停止训练。"]
    urgent = _trace(service, service.start_chat(UserHealthProfile(raw_text=raw)))
    state = service.store.get(urgent.session_id)
    assert not state.immediate_alerts and state.exercise_reassessment_required is paused
    if paused:
        action = urgent.artifacts[-1]
        assert action.structured_artifact.planning_audit["red_flag_check"]["level"] == "emergency"
        assert action.judgments[0].node_id in urgent.final_plan.adopted_judgment_ids
        assert urgent.final_plan.exercise_and_schedule is not None
        assert not urgent.final_plan.exercise_and_schedule.exercise_sessions
        assert state.artifact_support[action.artifact_id]
        client.fitness = [_walk(DAYS[1])]
        _assert_reassessment(service, _follow(team, urgent, "接着排训练。"))


def test_unverified_emergency_metadata_cannot_set_exercise_pause(team, monkeypatch):
    service, client = team
    invoke = service.engine.registry.invoke

    def damaged_receipt(role, profile, context):
        result = invoke(role, profile, context)
        if role == "fitness_schedule":
            result.structured_artifact.planning_audit["red_flag_check"]["active_symptoms"] = ["blackout"]
        return result

    monkeypatch.setattr(service.engine.registry, "invoke", damaged_receipt)
    client.fitness = [_command("check_exercise_red_flags", findings=[
        dict(symptom="dyspnea", subject="self", status="current", quote="气短"),
    ]), "停止训练。"]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text="我有气短。")))
    state = service.store.get(first.session_id)
    assert first.artifacts[-1].structured_artifact.planning_audit["red_flag_check"]["level"] == "emergency"
    assert not state.artifact_support[first.artifacts[-1].artifact_id]
    assert not state.exercise_reassessment_required


@pytest.mark.parametrize("raw, subjects", [
    ("我喘不过气。", ["self"]),
    ("爸爸喘不过气。", ["family"]),
    ("我没有喘不过气。", []),
    ("我去年喘不过气。", []),
    ("我没有喘不过气不过我爸爸喘不过气。", ["family"]),
    ("我爸爸没有喘不过气不过我喘不过气。", ["self"]),
    ("我喘不过气不过我爸爸没有喘不过气。", ["self"]),
    ("我不喘不过我爸爸喘不过气。", ["family"]),
    ("爸爸喘不过气，不过我也喘不过气。", ["family", "self"]),
])
def test_airway_phrase_preserves_subject_negation_and_real_transitions(team, raw, subjects):
    from agents.safety_redflags import resolve_safety_alerts, safety_alerts
    resolved = resolve_safety_alerts(safety_alerts(raw))
    assert all(rule["rule_id"] == "airway_emergency" for rule in resolved.values())
    assert ["self" if message == rule["message"] else "family" for message, rule in resolved.items()] == subjects
    service, client = team
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=raw)))
    assert service.store.get(trace.session_id).self_immediate_alert is ("self" in subjects)
    if subjects:
        assert trace.final_plan.risk_redlines == list(resolved)
        assert not client.requests and not client.extracts
        assert any(item.source_ref.endswith("#airway_emergency") and item.verification_status == "VERIFIED"
                   for item in trace.evidences)
    else:
        assert not trace.final_plan.risk_redlines and client.requests


# 跨年使用同一对话，服务时钟由原轮 12/30 切换至 1/13，不模拟当前真实日期。
RENEW = "重新排下周七日三餐和训练。"
LATER = date(2027, 1, 13)
LATER_WEEK = [(date(2027, 1, 18) + timedelta(days=i)).isoformat() for i in range(7)]


def _window_fact(quote=RENEW, value="next_calendar_week", confidence=1):
    return dict(path="plan_window", quote=quote, value=value, confidence=confidence)


def test_new_calendar_after_expiry_preserves_limits_but_not_previous_slots(team):
    service, client = team
    client.fitness = [_walk(DAYS[0])]
    parent = _initial(team, daily_budget_rmb=42, constraints=[
        dict(kind="avoid", quote="不吃牛肉", food_ids=["beef"]),
        dict(kind="lock", date=DAYS[3], meal_slot="lunch", quote="请排七天三餐")])
    assert parent.final_plan.exercise_and_schedule.exercise_sessions
    service._clock = lambda: LATER
    client.facts = [_window_fact()]
    client.fitness = [_walk(LATER_WEEK[2])]
    new = _follow(team, parent, RENEW, _week(RENEW, days=LATER_WEEK))
    assert new.profile.plan_start_date == LATER_WEEK[0]
    assert new.profile.entry_provenance["calendar"]["anchor"] == LATER.isoformat()
    assert new.profile.daily_budget_rmb == 42
    assert any(e.evidence_id == "ev_entry_profile_plan_window" and e.snippet == RENEW for e in new.evidences)
    assert list(new.final_plan.meal_plan.daily_plans) == LATER_WEEK
    assert sum(len(day.meals) for day in new.final_plan.meal_plan.daily_plans.values()) == 21
    assert list(new.final_plan.exercise_and_schedule.daily_totals) == LATER_WEEK
    assert len(new.final_plan.exercise_and_schedule.exercise_sessions) == 1
    old = service.store.get(new.session_id).follow_up
    assert old.activity_basis is None and not old.can_focus
    assert old.meal_basis["meals"] == []
    assert [f["kind"] for f in old.meal_basis["constraint_facts"]] == ["avoid"]
    assert all(_payload(rows, "调用方提供的完整结构化资料")["plan_start_date"] == LATER_WEEK[0]
               for _, rows in client.requests)
    assert all(any("上一期计划已过期" in msg["content"] for msg in rows) for _, rows in client.requests)
    assert "plan_window" in client.extracts[-1]
    client.facts = []
    amended = _follow(team, new, EDIT, _edit(day=LATER_WEEK[3], food="egg"))
    assert "plan_window" not in client.extracts[-1]
    assert amended.final_plan.meal_plan.daily_plans[LATER_WEEK[3]].meals[1].foods != (
        new.final_plan.meal_plan.daily_plans[LATER_WEEK[3]].meals[1].foods)


@pytest.mark.parametrize("facts", [
    [], [_window_fact("不在原话中")], [_window_fact(confidence=0.88)],
    [_window_fact(), _window_fact(value="today")], [_window_fact(value="2027-01-01")],
])
def test_old_week_does_not_become_a_new_plan_without_one_clear_period(team, facts):
    service, client = team
    parent = _initial(team)
    service._clock = lambda: LATER
    client.facts = facts
    child = _follow(team, parent, RENEW if facts else "回顾一下上次吃的什么。")
    assert child.profile.plan_start_date == DAYS[0]
    assert child.final_plan.meal_plan is None and child.final_plan.exercise_and_schedule is None
    assert not any(e.evidence_id == "ev_entry_profile_plan_window" for e in child.evidences)
    assert service.store.get(child.session_id).follow_up.meal_basis is None
    assert "plan_window" in client.extracts[-1]


def test_historical_constraints_survive_a_review_before_the_new_week(team):
    service, client = team
    parent = _initial(team, constraints=[dict(kind="avoid", quote="不吃牛肉", food_ids=["beef"])])
    service._clock = lambda: LATER
    review = _follow(team, parent, "上期餐费怎么算的？")
    assert not review.final_plan.meal_plan
    client.facts = [_window_fact()]
    unsafe = _week(RENEW, days=LATER_WEEK)
    unsafe["arguments"]["meals"][0] = _meal(day=LATER_WEEK[0], slot="breakfast", food="beef")
    child = _follow(team, review, RENEW, unsafe)
    assert child.profile.plan_start_date == LATER_WEEK[0]
    assert not child.final_plan.meal_plan
    trace = _nutrition(child).structured_artifact.planning_audit["tool_trace"]
    assert any("beef" in row.get("result", {}).get("error", "") for row in trace)


def test_closed_form_period_stays_fixed_across_follow_ups(team):
    service, client = team
    parent = _initial(team, plan_start_date=DAYS[0])
    parent = _follow(team, parent, "这份餐单的依据呢？")
    service._clock = lambda: LATER
    client.facts = [_window_fact()]
    child = _follow(team, parent, RENEW, _week(RENEW, days=LATER_WEEK))
    assert child.profile.plan_start_date == DAYS[0]
    assert "plan_window" not in client.extracts[-1]
    assert child.final_plan.meal_plan is None and child.final_plan.exercise_and_schedule is None
    assert service.store.get(child.session_id).calendar_locked


def test_renewed_single_meal_is_never_backfilled_with_expired_week(team):
    service, client = team
    parent = _initial(team, external=True)
    service._clock = lambda: LATER
    text = "那今天的晚餐呢？"
    client.facts = [_window_fact(text, value="today")]
    action = _command("calculate_meal_or_plan", scope="single_meal", authorization_quote=text,
                      meals=[_meal(day=LATER.isoformat(), slot="dinner")])
    child = _follow(team, parent, text, action)
    assert child.profile.plan_start_date == LATER.isoformat()
    assert sum(len(day.meals) for day in child.final_plan.meal_plan.daily_plans.values()) == 1
    assert child.final_plan.meal_plan.daily_plans[LATER.isoformat()].meals[0].start_time == "18:30"
