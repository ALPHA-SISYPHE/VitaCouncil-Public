"""Actual shared state, scheduling and tool receipts. Only the model transport is scripted."""
from __future__ import annotations

import socket
from datetime import timedelta

import pytest

from core.conflict_review import menu_collisions
from core.model_client import ModelCallManager
from core.risk_review import verified_risk
from core.schemas import UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_team_continuity import (
    DAYS, FIRST, START, OfflineClient, _command, _meal, _payload, _trace, _week,
)
from tests.test_v2_risk_receipts import FIRST as CHECKUP, SECOND, initial_check, correction_check


RISK, FOOD, MOVE = "risk_auditor", "nutritionist", "fitness_schedule"


def _fact(path, value, quote, confidence=1):
    return dict(path=path, value=value, quote=quote, confidence=confidence)


def _service(client):
    return EngineService(model_manager=ModelCallManager(client, max_retries=0, extract_profile=True),
                         runner=InlineRunner(), clock=lambda: START)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("离线用例不应发出真实请求")
    monkeypatch.setattr(socket.socket, "connect", deny)


def _first(client, raw=FIRST, mode="dynamic", evaluation=False, **props):
    service = _service(client)
    snapshot = service.start_chat(UserHealthProfile(raw_text=raw, **props), mode=mode, eval_mode=evaluation)
    return _trace(service, snapshot)


def _roles(trace):
    return [a.expert_id.value for a in trace.artifacts]


@pytest.mark.parametrize("roles", [[RISK], [FOOD], [MOVE], [FOOD, MOVE], [RISK, FOOD]])
def test_planning_role_order_comes_from_verified_scope_and_not_prompt_order(roles):
    client = OfflineClient()
    client.facts = [_fact("team_scope", roles[::-1], FIRST)]
    client.risk, client.fitness = ["风险答疑"], ["训练答疑"]
    client.nutrition = [_command("declare_nutrition_intent", action="answer_only", quote=FIRST), "饮食答疑"]
    trace = _first(client)
    assert _roles(trace) == roles
    assert trace.total_token_usage.llm_calls == 1 + len(roles) + int(FOOD in roles)
    assert trace.round_count == 1
    assert trace.dispatch_logs[-1].action == "SYNTHESIZE_AND_STOP"
    assert not any("team_scope" in e.evidence_id for e in trace.evidences)
    summary = trace.final_plan.summary_markdown
    for role, answer in ((RISK, "风险答疑"), (FOOD, "饮食答疑"), (MOVE, "训练答疑")):
        assert (answer in summary) is (role in roles)


@pytest.mark.parametrize("facts", [
    [_fact("team_scope", [FOOD], "不存在的引文")],
    [_fact("team_scope", [FOOD], FIRST, .89)],
    [_fact("team_scope", ["unknown"], FIRST)],
    [_fact("team_scope", [FOOD, FOOD], FIRST)],
    [_fact("team_scope", [FOOD], FIRST)] * 2,
])
def test_unbound_or_ambiguous_team_scope_preserves_safe_review(facts):
    client = OfflineClient()
    client.facts = facts
    assert _roles(_first(client)) == [RISK, FOOD, MOVE]


@pytest.mark.parametrize("mode,evaluation", [("dynamic", True), ("round_robin", False), ("round_robin", True)])
def test_baseline_runs_keep_the_full_team_under_the_same_inputs(mode, evaluation):
    client = OfflineClient()
    client.facts = [_fact("team_scope", [FOOD], FIRST)]
    trace = _first(client, mode=mode, evaluation=evaluation)
    assert _roles(trace) == [RISK, FOOD, MOVE]
    assert "team_scope" not in client.extracts[0]


@pytest.mark.parametrize("extra", [dict(medications=["已填写药物"]), dict(health_flags=["HIGH_URIC_ACID"]),
                                   dict(constraints=["手工输入的安全限制"]),
                                   dict(labs=[dict(name="血尿酸", value=510, unit="μmol/L")])])
def test_role_selection_cannot_bypass_submitted_safety_conditions(extra):
    client = OfflineClient()
    client.facts = [_fact("team_scope", [FOOD], FIRST)]
    assert _roles(_first(client, **extra)) == [RISK, FOOD]


def test_coordinated_meal_times_require_action_even_if_initial_selection_omitted_it():
    client = OfflineClient()
    client.facts = [_fact("team_scope", [FOOD], FIRST)]
    trace = _first(client, fixed_schedule=[dict(day_of_week="Wed", label="日程", is_fixed=True,
                                              start_time="13:00", end_time="14:00")])
    assert _roles(trace) == [FOOD, MOVE]


def test_plain_explanation_of_a_risk_question_does_not_require_a_numeric_claim():
    client = OfflineClient()
    client.facts = [_fact("team_scope", [RISK], FIRST)]
    client.risk = ["可以先准备既往记录，面诊时带上原件。"]
    trace = _first(client)
    assert not trace.final_plan.adopted_judgment_ids
    assert "先准备既往记录" in trace.final_plan.summary_markdown


def test_only_risk_interpretation_published_if_full_team_fell_back_on_checkup_then_correct():
    client = OfflineClient()
    service = _service(client)
    client.risk = [initial_check(), "请核对血尿酸 510 的原始化验单。"]
    client.nutrition = ["饮食专家重复解读。"]
    client.fitness = ["行动专家重复解读。"]
    first = _trace(service, service.start_chat(UserHealthProfile(raw_text=CHECKUP)))
    assert _roles(first) == [RISK, FOOD, MOVE]
    assert "重复解读" not in first.final_plan.summary_markdown
    assert "510" in first.final_plan.summary_markdown
    assert first.final_plan.summary_markdown.count("请核对年龄") <= 1
    client.risk = [correction_check(), "按更正值 310 和保留的 5.62 核对。"]
    current = _trace(service, service.follow_up_chat(first.session_id, SECOND))
    assert _roles(current) == [RISK]
    assert "310" in current.final_plan.summary_markdown and "510" not in current.final_plan.summary_markdown
    assert sorted(x.value for x in current.profile.labs) == [5.62, 310]
    assert current.final_plan.adopted_judgment_ids


def test_a_failed_boundary_call_cannot_cancel_a_verified_reading_or_create_any_claim():
    client = OfflineClient()
    # Omit the follow-up required specifically for this signal. The live tool rejects it.
    client.risk = [initial_check(), _command("report_boundary_signals", signals=[
        dict(kind="missing_critical_lab", quote="血尿酸")]), "请核对血尿酸 510。"]
    trace = _first(client, CHECKUP)
    risk = trace.artifacts[0]
    assert risk.expert_id == RISK
    events = risk.structured_artifact.assessment_metadata["tool_trace"]
    bad = next(t for t in events if t.get("tool") == "report_boundary_signals")
    assert bad["result"]["status"] == "tool_error"
    assert verified_risk(trace.profile, risk, frozenset())
    assert "510" in trace.final_plan.summary_markdown
    assert trace.final_plan.adopted_judgment_ids
    assert not any(c.code == "MISSING_CRITICAL_LAB" for c in trace.conflicts)
    bad["result"]["signals"] = []
    assert not verified_risk(trace.profile, risk, frozenset())
    del bad["result"]["signals"]
    bad["arguments"]["signals"][0]["follow_up"] = "补充记录"
    assert not verified_risk(trace.profile, risk, frozenset())


def test_one_meal_first_turn_summary_uses_real_cost_portion_and_time():
    client = OfflineClient()
    client.facts = [_fact("team_scope", [FOOD], FIRST)]
    client.nutrition = [_command("calculate_meal_or_plan", scope="single_meal", meals=[_meal()],
                                 authorization_quote=FIRST), "模型未复算的数字 9876 元。"]
    trace = _first(client)
    meal = trace.final_plan.meal_plan.daily_plans[DAYS[3]].meals[0]
    summary = trace.final_plan.summary_markdown
    assert all(part in summary for part in ("午餐", meal.start_time, "80克", str(meal.cost_rmb)))
    assert all(part not in summary for part in ("9876", "餐位", "场景估价", "营养师 v1"))


def test_unpriced_reservation_does_not_become_zero_or_budget_pass_in_summary():
    client = OfflineClient()
    client.facts = [_fact("team_scope", [FOOD], FIRST)]
    client.nutrition = [_week(external=True), "本周全部费用已确认。"]
    trace = _first(client, daily_budget_rmb=42)
    day = trace.final_plan.meal_plan.daily_plans[DAYS[1]]
    summary = trace.final_plan.summary_markdown
    assert day.meals[-1].cost_rmb is None
    assert "费用待确认" in summary and "每天均在" not in summary and "全部费用已确认" not in summary
    assert f"{42-sum(m.cost_rmb or 0 for m in day.meals):.2f}".rstrip("0").rstrip(".") in summary


class MeetingClient(OfflineClient):
    """Post a condition before the current expert has returned to LangGraph."""

    def __init__(self, collide, also_budget=False, *, later_dinner=False, last_window="23:00"):
        super().__init__()
        self.facts = [_fact("team_scope", [MOVE, FOOD], FIRST)]
        self.nutrition = [_week(), "初次餐单"]
        self.fitness = [_command("commit_fitness_plan", scope="single", knee_injury=False, sessions=[
            dict(date=DAYS[0], start_time="10:00", duration_min=10, exercise="快走")],
            constraints=dict(scene="outdoor", equipment="none", intensity="low")), "训练安排"] * 4
        self.later_dinner = later_dinner
        if later_dinner:
            self.fitness = [_command(
                "commit_fitness_plan", scope="partial_week", knee_injury=False,
                sessions=[dict(date=DAYS[i], start_time=time, duration_min=10, exercise="快走")
                          for i, time in [(0, "20:00"), (0, "20:25"), (1, "20:00")]],
                constraints=dict(scene="outdoor", equipment="none", intensity="low"),
                availability_windows=[dict(start_time="20:00", end_time=last_window)]), "训练安排"] * 4
        self.collide = collide
        self.also_budget = also_budget
        self.inserted = False
        self.service = _service(self)
        self.revised = False
        self.next_time = "18:00" if collide else "15:00"
        self.end = "20:00" if collide else "16:00"

    def complete(self, messages, *, timeout):
        if messages[0]["content"].startswith("只读用户原话"):
            return super().complete(messages, timeout=timeout)
        names = {t["name"] for t in _payload(messages, "你可以直接自然回答")}
        feedback = any(m["content"].startswith("工具执行结果") for m in messages)
        if not self.inserted and "commit_fitness_plan" in names:
            self.inserted = True
            sid, = self.service.store.all_sessions()
            meeting = f"周三 {self.next_time} 到 {self.end} 开会"
            self.facts = [_fact("fixed_schedule", [dict(day_of_week="Wed", start_time=self.next_time,
                              end_time=self.end, label="开会", is_fixed=True)], meeting)]
            if self.also_budget:
                self.facts.append(_fact("daily_budget_rmb", 25, "每天餐费25元"))
                meeting += "。每天餐费25元"
            self.service.update_condition(sid, meeting)
        if ("apply_scoped_meal_revision" in names and not feedback and not self.revised
                and _payload(messages, "协作上下文")["active_conflicts"]):
            conflict, = _payload(messages, "协作上下文")["active_conflicts"]
            self.revised = True
            self.nutrition = [_command("apply_scoped_meal_revision", date=DAYS[0],
                               meal_index=2, conflict_ids=[conflict["conflict_id"]],
                               expected_start_time="18:30", expected_end_time="19:00",
                               new_start_time="20:15" if self.later_dinner else "17:30",
                               new_end_time="20:45" if self.later_dinner else "18:00", reason="错开固定时间"), "只移动一餐"]
        return super().complete(messages, timeout=timeout)


@pytest.mark.parametrize("collide", [False, True])
def test_inflight_schedule_change_reuses_verified_menu_and_targets_only_actual_overlap(collide):
    client = MeetingClient(collide)
    trace = _trace(client.service, client.service.start_chat(UserHealthProfile(raw_text=FIRST)))
    assert client.inserted and len(trace.condition_changes) == 1
    assert len(trace.profile.fixed_schedule) == 1
    assert trace.profile.fixed_schedule[0].start_time == client.next_time
    assert RISK not in _roles(trace)
    assert any(d.action == "INCREMENTAL_REPLAN" and d.target_expert == MOVE for d in trace.dispatch_logs)
    menu = trace.final_plan.meal_plan
    assert menu and not menu_collisions(menu, trace.profile)
    assert len(trace.final_plan.exercise_and_schedule.exercise_sessions) == 1
    before = trace.artifacts[0].structured_artifact
    assert len(menu.daily_plans) == 7
    assert sum(len(day.meals) for day in menu.daily_plans.values()) == 21
    assert [(c.code, c.status) for c in trace.conflicts] == ([("SCHEDULE_COLLISION", "RESOLVED")] if collide else [])
    assert client.revised == collide
    assert _roles(trace).count(FOOD) == 1 + int(collide)
    changed = []
    for key, day in menu.daily_plans.items():
        for index, (left, right) in enumerate(zip(before.daily_plans[key].meals, day.meals, strict=True)):
            assert left.foods == right.foods and left.cost_rmb == right.cost_rmb
            if left.start_time != right.start_time:
                changed.append((key, index, right.start_time))
    assert changed == ([(DAYS[0], 2, "17:30")] if collide else [])


def _meeting_follow_up(client, *, interrupt=False, check=None, extra=()):
    client.inserted = True  # the new meeting arrives *after* the original turn has ended
    service = client.service
    original = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST)))
    meeting = "周三 18:00 到 20:00 开会"
    slot = dict(day_of_week="Wed", start_time="18:00", end_time="20:00", label="开会", is_fixed=True)
    parent = original
    if interrupt:
        client.facts = [_fact("fixed_schedule", [dict(slot, label="并非原文")], meeting)]
        client.fitness = [_command("review_published_activity", action="retain", quote=meeting), "复核"]
        client.nutrition = [_command("declare_nutrition_intent", action="answer_only", quote=meeting), "原餐单"]
        client.risk = ["已把未核实的时间加入日程。"]
        pending = _trace(service, service.follow_up_chat(parent.session_id, meeting))
        assert "label 必须" in client.extracts[-1]
        assert "固定日程待确认" in pending.final_plan.summary_markdown
        assert "已把未核实" not in pending.final_plan.summary_markdown
        assert not pending.final_plan.meal_plan and not pending.final_plan.exercise_and_schedule
        parent = pending
    client.facts = [_fact("fixed_schedule", [slot], meeting)]
    if check is not None:
        client.facts += [_fact("follow_up_focus", "schedule_check", meeting, check), *extra]
    client.nutrition = [_command("declare_nutrition_intent", action="answer_only", quote=meeting), "核对餐时"]
    client.fitness = [_command("review_published_activity", action="retain", quote=meeting), "复核原计划"]
    current = _trace(service, service.follow_up_chat(parent.session_id, meeting))
    assert current.parent_session_id == parent.session_id
    return original, current


@pytest.mark.parametrize("post_meal", [False, True])
def test_follow_up_meeting_rechecks_only_after_dinner_conflict_is_resolved(post_meal):
    client = MeetingClient(True, later_dinner=post_meal)
    first, second = _meeting_follow_up(client)
    assert _roles(second) == [RISK, FOOD, MOVE, FOOD, MOVE]
    assert [(c.code, c.status) for c in second.conflicts] == [("SCHEDULE_COLLISION", "RESOLVED")]
    initial, final = first.final_plan, second.final_plan
    assert final.meal_plan and not menu_collisions(final.meal_plan, second.profile)
    assert [(key, i) for key, day in initial.meal_plan.daily_plans.items()
            for i, a in enumerate(day.meals) if a != final.meal_plan.daily_plans[key].meals[i]] == [(DAYS[0], 2)]
    assert second.artifacts[-1].token_usage.llm_calls == 0
    support = client.service.store.get(second.session_id).artifact_support[second.artifacts[-1].artifact_id]
    assert support and all(any(e.evidence_id == key and e.verification_status == "VERIFIED"
                              for e in second.evidences) for key in support)
    before = initial.exercise_and_schedule.exercise_sessions
    published = final.exercise_and_schedule.exercise_sessions
    summary = final.summary_markdown
    assert "其余 20 个餐位" in summary and "已调整冲突的时间" not in summary
    if post_meal:
        # A meal change does not grant permission to move already published sessions.
        assert published == [before[0], before[2]]
        assert "暂缓" in summary and "连续 10 分钟" in summary and "其余 2 个动作" in summary
    else:
        assert before == published and len(before) == 1
        assert summary.count("训练动作") == 1 and "保留" in summary


@pytest.mark.parametrize("confidence, extra, skip_initial_models", [
    (1, [], True),
    (.89, [], False),
    (1, [_fact("labs", [], "无效引文")], False),
])
def test_schedule_check_uses_original_tools_without_extra_model_or_edit_grants(
        confidence, extra, skip_initial_models):
    client = MeetingClient(True)
    first, trace = _meeting_follow_up(client, check=confidence, extra=extra)
    assert _roles(trace) == [RISK, FOOD, MOVE, FOOD, MOVE]
    risk, prior, check, changed, after = trace.artifacts
    assert "晚餐 18:30–19:00" in check.chat_message and "请营养师" in check.chat_message
    assert "18:00–20:00" in check.chat_message and "fixed_schedule" not in check.chat_message
    assert "按新餐时复核" in after.chat_message and "全部保留" in after.chat_message
    assert risk.token_usage.llm_calls and changed.token_usage.llm_calls
    assert (prior.token_usage.llm_calls == check.token_usage.llm_calls == 0) == skip_initial_models
    assert after.token_usage.llm_calls == 0
    assert not menu_collisions(trace.final_plan.meal_plan, trace.profile)
    assert trace.final_plan.exercise_and_schedule.exercise_sessions == first.final_plan.exercise_and_schedule.exercise_sessions
    assert trace.final_plan.meal_plan.daily_plans[DAYS[0]].meals[2].start_time == "17:30"


@pytest.mark.parametrize("keep_other", [False, True])
def test_fixed_event_does_not_block_separate_meal_repair_or_erase_unrelated_activity(keep_other):
    client = MeetingClient(True)
    sessions = [(0, "17:55")] + ([(1, "10:00")] if keep_other else [])
    client.fitness[0]["arguments"].update(scope="partial_week", sessions=[
        dict(date=DAYS[i], start_time=t, duration_min=10, exercise="快走") for i, t in sessions])
    first, last = _meeting_follow_up(client, check=1)
    assert len(first.final_plan.exercise_and_schedule.exercise_sessions) == len(sessions)
    assert [(c.code, c.status) for c in last.conflicts] == [("SCHEDULE_COLLISION", "RESOLVED")]
    plan = last.final_plan
    assert plan.meal_plan and not menu_collisions(plan.meal_plan, last.profile)
    assert plan.meal_plan.daily_plans[DAYS[0]].meals[2].start_time == "17:30"
    assert "暂缓" in plan.summary_markdown and "请营养师" not in plan.summary_markdown
    if keep_other:
        assert plan.exercise_and_schedule.exercise_sessions == first.final_plan.exercise_and_schedule.exercise_sessions[1:]
        assert "17:55" in plan.summary_markdown and "其余 1 个动作" in plan.summary_markdown
        assert "全部保留" not in last.artifacts[-1].chat_message
    else:
        assert not plan.exercise_and_schedule or not plan.exercise_and_schedule.exercise_sessions


def test_moved_exercise_group_preserves_rest_times_and_compares_published_turns():
    from core.delivery_summary import _activity_delta
    before = {"activity": [
        {"day": DAYS[0], "time": "17:30–17:55", "label": "快走"},
        {"day": DAYS[0], "time": "17:55–18:10", "label": "整理拉伸"},
        {"day": DAYS[1], "time": "09:00–09:15", "label": "快走"},
    ]}
    after = [(DAYS[0], "17:00", "17:25", "快走"), (DAYS[0], "17:25", "17:40", "整理拉伸"),
             (DAYS[1], "09:00", "09:15", "快走")]
    text = _activity_delta(before, after, DAYS)
    assert "17:30 改为 17:00" in text and "2 个动作" in text and "其余 1 个动作" in text
    after[1] = (DAYS[0], "17:28", "17:40", "整理拉伸")
    text = _activity_delta(before, after, DAYS)
    assert "时长不变" not in text and "17:28" in text


def test_separate_blocks_do_not_require_one_all_day_training_window():
    from core.delivery_summary import _activity_delta

    before = {"activity": [
        {"day": DAYS[0], "time": "07:00–07:20", "label": "快走"},
        {"day": DAYS[0], "time": "07:20–07:30", "label": "整理拉伸"},
        {"day": DAYS[0], "time": "18:00–18:15", "label": "快走"},
        {"day": DAYS[1], "time": "09:00–09:15", "label": "快走"},
    ]}
    text = _activity_delta(before, [(DAYS[1], "09:00", "09:15", "快走")], DAYS)
    assert "07:00–07:30、18:00–18:15" in text and "分别" in text and "连续" not in text
    assert "其余 1 个动作" in text


def test_restate_after_pending_rechecks_last_publication_with_its_own_source():
    client = MeetingClient(True)
    first, final = _meeting_follow_up(client, interrupt=True)
    assert final.parent_session_id != first.session_id
    assert final.published_basis_session_id == first.session_id
    from tools.nutrition_period import portion_review, PORTION_NOTICE
    for completed in (first, final):
        menu = completed.final_plan.meal_plan
        assert completed.final_plan.summary_markdown.count(PORTION_NOTICE) == int(portion_review(menu.daily_plans.values()))
        assert all(PORTION_NOTICE not in result.chat_message for result in completed.artifacts)
    state = client.service.store.get(final.session_id)
    assert state.follow_up.activity_basis["session_id"] == first.session_id
    assert state.follow_up.meal_basis["session_id"] == first.session_id
    assert "固定日程待确认" not in final.final_plan.summary_markdown
    assert not menu_collisions(final.final_plan.meal_plan, final.profile)
    assert (first.final_plan.exercise_and_schedule.exercise_sessions
            == final.final_plan.exercise_and_schedule.exercise_sessions)


def test_recheck_hint_never_clears_unrelated_stale_health_or_missing_support(monkeypatch):
    from dataclasses import replace

    client = MeetingClient(True)
    engine = client.service.engine
    latest = engine._context
    protected = []

    def inspect(state, decision, target):
        current = latest(state, decision, target)
        if "meal_time_recheck" in current.memory_hints:
            move = next(item for item in reversed(state.artifacts) if item.expert_id == MOVE)
            node = next(n for n in state.judgments if n.owner == MOVE and n.status == "STALE")
            assert not current.stale_judgment_ids
            for case in [
                replace(state, immediate_alerts=["有待核对的风险"]),
                replace(state, artifact_support={**state.artifact_support, move.artifact_id: ()}),
                replace(state, replans={target: [0]}),
                replace(state, conflicts={}),
                replace(state, judgments=[*state.judgments, node.model_copy(update={
                    "node_id": "other", "depends_on_constraints": ["health_flags"]})]),
            ]:
                blocked = latest(case, decision, target)
                protected.append(node.node_id in blocked.stale_judgment_ids
                                 and "meal_time_recheck" not in blocked.memory_hints)
        return current

    monkeypatch.setattr(engine, "_context", inspect)
    _meeting_follow_up(client)
    assert len(protected) >= 5 and all(protected)


def test_new_budget_and_fixed_time_together_require_new_cost_review():
    client = MeetingClient(False, also_budget=True)
    trace = _trace(client.service, client.service.start_chat(UserHealthProfile(raw_text=FIRST)))
    assert trace.profile.daily_budget_rmb == 25
    change, = trace.condition_changes
    assert FOOD in change.target_experts and MOVE in change.target_experts
    assert any(d.action == "INCREMENTAL_REPLAN" and d.target_expert == FOOD for d in trace.dispatch_logs)
    assert not trace.final_plan.meal_plan


@pytest.mark.parametrize("last_window, expected", [("23:00", "21:45"), ("21:00", None)])
def test_new_dinner_defers_or_moves_only_the_blocked_exercise(last_window, expected):
    client = MeetingClient(True, later_dinner=True, last_window=last_window)
    trace = _trace(client.service, client.service.start_chat(UserHealthProfile(raw_text=FIRST)))
    assert _roles(trace) == [FOOD, MOVE, FOOD, MOVE]
    assert trace.artifacts[-1].token_usage.llm_calls == 0
    assert [(c.code, c.status) for c in trace.conflicts] == [("SCHEDULE_COLLISION", "RESOLVED")]
    plan = trace.final_plan
    assert plan.meal_plan and not menu_collisions(plan.meal_plan, trace.profile)
    prior_menu = trace.artifacts[0].structured_artifact
    revised_menu = trace.artifacts[2].structured_artifact
    assert sum(a == b for key, daily in revised_menu.daily_plans.items() for a, b in zip(
        prior_menu.daily_plans[key].meals, daily.meals, strict=True)) == 20
    for key, day in plan.meal_plan.daily_plans.items():
        for source, public in zip(revised_menu.daily_plans[key].meals, day.meals, strict=True):
            assert source.model_dump(include=set(public.model_dump())) == public.model_dump()
    assert plan.meal_plan.daily_plans[DAYS[0]].meals[2].start_time == "20:15"
    before = trace.artifacts[1].structured_artifact.exercise_sessions
    published = plan.exercise_and_schedule.exercise_sessions
    assert (published[0], published[-1]) == (before[0], before[2])
    assert before[1].start_time == "20:25"
    assert before[1] not in published
    text = plan.summary_markdown
    assert "20 餐原样保留" in text and "20:15" in text and "其余 2 个动作" in text
    if expected:
        assert len(published) == 3
        assert published[1] == before[1].model_copy(update={"start_time": expected, "end_time": "21:55"})
        assert expected in text and "暂缓" not in text
    else:
        assert len(published) == 2
        assert "暂缓" in text and "连续 10 分钟" in text and "补充" in text


def test_recheck_without_any_other_training_does_not_publish_an_impossible_workout():
    client = MeetingClient(True, later_dinner=True, last_window="21:00")
    request = client.fitness[0]["arguments"]
    request.update(scope="single", sessions=[{**request["sessions"][1], "duration_min": 20}])
    trace = _trace(client.service, client.service.start_chat(UserHealthProfile(raw_text=FIRST)))
    assert trace.final_plan.meal_plan
    assert not trace.final_plan.exercise_and_schedule or not trace.final_plan.exercise_and_schedule.exercise_sessions
    assert trace.artifacts[-1].token_usage.llm_calls == 0
    assert "暂未发布训练" in trace.final_plan.summary_markdown
    assert "请补充可以运动的日期和时段" in trace.artifacts[-1].chat_message


class ScheduleClient(OfflineClient):
    """A valid date/time is insufficient if the proposed label has no source."""

    def __init__(self, *, correct):
        super().__init__()
        self.correct = correct
        self.sentence = "周三下午 2 点到 4 点排练"
        slot = dict(day_of_week="Wed", start_time="14:00", end_time="16:00", is_fixed=True)
        self.corrected = _fact("fixed_schedule", [dict(slot, label="排练")], self.sentence)
        self.facts = [_fact("fixed_schedule", [dict(slot, label="未在原话中的标签")], self.sentence),
                      _fact("daily_budget_rmb", 42, "每天餐费42元")]
        self.nutrition = [_week(), "旧的候选承诺不得进入摘要"]

    def complete(self, messages, *, timeout):
        if "只更正 fixed_schedule" in messages[0]["content"] and self.correct:
            self.facts = [self.corrected, _fact("daily_budget_rmb", 1, "每天餐费42元")]
        return super().complete(messages, timeout=timeout)


@pytest.mark.parametrize("mode", ["dynamic", "round_robin"])
def test_schedule_correction_revalidates_original_source_and_cannot_rewrite_budget(mode):
    client = ScheduleClient(correct=True)
    trace = _first(client, mode=mode, raw=FIRST + client.sentence)
    assert len(client.extracts) == 2
    assert trace.total_token_usage.llm_calls == 2 + len(client.requests)
    assert trace.profile.daily_budget_rmb == 42
    slot, = trace.profile.fixed_schedule
    assert (slot.day_of_week, slot.label, slot.start_time, slot.end_time) == ("Wed", "排练", "14:00", "16:00")
    assert trace.final_plan.meal_plan and not menu_collisions(trace.final_plan.meal_plan, trace.profile)
    assert "待确认" not in trace.final_plan.summary_markdown


class ScoreClient(OfflineClient):
    def __init__(self, *, recover):
        super().__init__()
        self.raw = "下周排餐。周一下午两点到四点排练。每天餐费42元。"
        self.good = [_fact("plan_window", "next_calendar_week", "下周排餐"),
                     _fact("fixed_schedule", dict(day_of_week="Mon", start_time="14:00", end_time="16:00",
                           label="排练", is_fixed=True), "周一下午两点到四点排练"),
                     _fact("daily_budget_rmb", 42, "每天餐费42元")]
        self.facts = [{k: v for k, v in row.items() if k != "confidence"} for row in self.good]
        self.recover = recover

    def complete(self, messages, *, timeout):
        if "上次遗漏了 confidence" in messages[0]["content"] and self.recover:
            self.facts = self.good + [_fact("constraints", ["下周排餐"], "下周排餐")]
        return super().complete(messages, timeout=timeout)


@pytest.mark.parametrize("recover", [True, False])
def test_missing_scores_allow_one_scoped_retry_never_publish_default_instead_of_requested_week(recover):
    client = ScoreClient(recover=recover)
    monday = START + timedelta(days=7 - START.weekday())
    days = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
    client.nutrition = [_week(client.raw, days=days if recover else DAYS), "核算完成"]
    service = _service(client)
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=client.raw)))
    assert len(client.extracts) == 2 and trace.total_token_usage.llm_calls == 2 + len(client.requests)
    if not recover:
        assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
        assert "开始日期" in trace.final_plan.summary_markdown and "每天餐费上限" in trace.final_plan.summary_markdown
        client.facts = client.good
        client.nutrition = [_week(client.raw, days=days), "核算完成"]
        trace = _trace(service, service.follow_up_chat(trace.session_id, client.raw))
    assert trace.profile.plan_start_date == days[0] and trace.profile.daily_budget_rmb == 42
    assert not trace.profile.constraints
    assert [(s.day_of_week, s.label) for s in trace.profile.fixed_schedule] == [("Mon", "排练")]
    assert sorted(trace.final_plan.meal_plan.daily_plans) == days
    assert "计划条件待确认" not in trace.final_plan.summary_markdown


def test_low_confidence_is_not_missing_and_a_singleton_slot_still_must_match():
    from core.profile_extract import _validated
    client = ScoreClient(recover=True)
    client.facts = [dict(row, confidence=.4) for row in client.good]
    trace = _first(client, raw=client.raw)
    assert len(client.extracts) == 1 and not trace.profile.fixed_schedule
    assert trace.profile.plan_start_date == DAYS[0] and trace.profile.daily_budget_rmb is None
    slot = client.good[1]
    with pytest.raises(ValueError):
        _validated("fixed_schedule", dict(slot["value"], day_of_week="Wed"), slot["quote"], client.raw)


@pytest.mark.parametrize("days,holds", [(7, False), (5, True)])
def test_reconfirmed_natural_week_only_covers_redundant_seven_day_length(days, holds):
    client = ScoreClient(recover=True)
    client.facts.append(dict(path="plan_duration", value=days, quote="下周排餐"))
    first = START + timedelta(days=7 - START.weekday())
    dates = [(first + timedelta(days=i)).isoformat() for i in range(7)]
    client.nutrition = [_week(client.raw, days=dates), "核算完成"]
    service = _service(client)
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=client.raw)))
    assert ("计划天数" in trace.final_plan.summary_markdown) is holds
    if holds:
        assert not trace.final_plan.meal_plan and _roles(trace) == [RISK]
        client.recover = False
        client.facts = [_fact("plan_duration", 5, "五天")]
        current = _trace(service, service.follow_up_chat(trace.session_id, "五天"))
        assert current.profile.plan_days == 5
        assert "补充上轮未能核准的计划周期" in client.extracts[-1]
        assert not service.store.get(current.session_id).entry_profile.get("pending_fields")
    else:
        assert sorted(trace.final_plan.meal_plan.daily_plans) == dates


def test_unresolved_schedule_holds_plan_until_user_supplies_a_verified_time():
    client = ScheduleClient(correct=False)
    service = _service(client)
    trace = _trace(service, service.start_chat(UserHealthProfile(raw_text=FIRST + client.sentence)))
    assert len(client.extracts) == 2 and trace.profile.daily_budget_rmb == 42
    assert trace.artifacts[1].structured_artifact.daily_plans[DAYS[0]].meals
    assert not trace.profile.fixed_schedule
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert "固定日程待确认" in trace.final_plan.summary_markdown
    assert "旧的候选" not in trace.final_plan.summary_markdown
    client.facts = []
    follow = _trace(service, service.follow_up_chat(trace.session_id, "继续核对"))
    assert "固定日程待确认" in follow.final_plan.summary_markdown
    client.facts = [client.corrected]
    final = _trace(service, service.follow_up_chat(follow.session_id, client.sentence))
    assert len(final.profile.fixed_schedule) == 1
    assert "固定日程待确认" not in final.final_plan.summary_markdown


@pytest.mark.parametrize(("new_day", "end", "score", "allowed"), [
    ("2026-12-30", "16:00", 1, True), ("2026-12-31", "16:00", 1, False),
    ("2026-12-30", "16:30", 1, False), ("2026-12-30", "16:00", .89, False)])
def test_only_the_same_confirmed_free_time_can_clear_a_pending_proposal(new_day, end, score, allowed):
    from core.profile_extract import _clarifies_window

    original = "2026-12-30 可运动 15:00–16:00"
    raw = f"{new_day} 我有空，15:00–{end}"
    facts = [_fact("available_window", ["15:00", end], raw, score)]
    assert _clarifies_window({"facts": facts}, raw, original) is allowed
    part = _fact("available_window", ["15:00", end], raw.split(" ", 1)[1], score)
    assert _clarifies_window({"facts": [part]}, raw + "。", original) is allowed
    assert not _clarifies_window({"facts": [dict(part, quote=end)]}, raw, original)
    assert not _clarifies_window({"facts": [dict(part, value=["15:30", end])]}, raw, original)
    assert not _clarifies_window({"facts": [part]}, raw + "，但不能运动", original)
    assert not _clarifies_window({"facts": facts}, raw + "，另有会议", original)
    assert not _clarifies_window({"facts": facts}, raw, original + "，18:00 到 19:00 不行")
    assert not _clarifies_window({"facts": facts + [_fact("fixed_schedule", [], raw)]}, raw, original)


@pytest.mark.parametrize("day", ["2026-12-30 和 2026-12-31", "周三和周四", "2026-12-30 周四", "2026-02-30"])
def test_repeated_ambiguous_date_cannot_clear_pending_availability(day):
    from core.profile_extract import _clarifies_window

    raw = day + " 有空 15:00–16:00"
    facts = [_fact("available_window", ["15:00", "16:00"], raw)]
    assert not _clarifies_window({"facts": facts}, raw, raw)
    assert not _clarifies_window({"facts": facts}, raw, "2026-12-30 可运动 15:00–16:00")


def test_available_slot_correction_does_not_register_busy_time_or_replace_prior_appointments():
    class FreeSlotClient(MeetingClient):
        def complete(self, messages, *, timeout):
            if "只更正 fixed_schedule" in messages[0]["content"]:
                self.facts = [_fact("available_window", ["15:00", "16:00"], text)]
            return super().complete(messages, timeout=timeout)

    client = FreeSlotClient(True)
    _, first = _meeting_follow_up(client, check=1)
    text = f"{DAYS[0]} 可以在 15:00–16:00 运动"
    client.facts = [_fact("fixed_schedule", [{"wrong": True}], text),
                    _fact("follow_up_focus", "fitness_schedule", text)]
    client.fitness = [_command("review_published_activity", action="retain", quote=text), "复核"]
    service = client.service
    current = _trace(service, service.follow_up_chat(first.session_id, text))
    assert "available_window" in client.extracts[-1]
    assert current.profile.fixed_schedule == first.profile.fixed_schedule
    assert "available_window" not in current.profile.model_dump_json()
    assert "固定日程待确认" not in current.final_plan.summary_markdown
    assert current.final_plan.meal_plan == first.final_plan.meal_plan
    assert current.final_plan.exercise_and_schedule.exercise_sessions == first.final_plan.exercise_and_schedule.exercise_sessions


def test_inflight_malformed_schedule_gets_one_correction_and_the_real_meal_revision():
    class CorrectedMeeting(MeetingClient):
        def complete(self, messages, *, timeout):
            if self.inserted and messages[0]["content"].startswith("只读用户原话"):
                self.facts[0]["value"][0]["label"] = "开会" if "只更正 fixed_schedule" in messages[0]["content"] else "假标签"
            return super().complete(messages, timeout=timeout)

    client = CorrectedMeeting(True)
    trace = _trace(client.service, client.service.start_chat(UserHealthProfile(raw_text=FIRST)))
    assert len(client.extracts) == 3 and client.revised
    assert len(trace.profile.fixed_schedule) == 1
    assert trace.final_plan.meal_plan.daily_plans[DAYS[0]].meals[2].start_time == "17:30"
    assert trace.artifacts[-1].token_usage.llm_calls == 0
    assert "20 餐原样保留" in trace.final_plan.summary_markdown
