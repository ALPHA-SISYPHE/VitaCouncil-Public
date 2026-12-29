"""Offline checks of group activity continuity, including independent engine replay."""

from copy import deepcopy
from datetime import timedelta
import json
import socket

import pytest

from agents.live_fitness import execute_tool, run_live_fitness
from core.action_review import verify_action
from core.artifacts import ArtifactSlot, artifact_scope
from core.model_client import ModelCallManager, install_manager
from core.schemas import (
    BlackboardContext, ExpertId, HealthFlag, LatestArtifact, Meal, NutritionArtifact, NutritionDay,
    RiskArtifact, ScheduleSlot, UserHealthProfile,
)
from core.service import EngineService, InlineRunner
from tests.test_live_fitness import SyntheticClient, call, run_live
from tests.test_live_runtime import NativeCompletion, NativeSyntheticManager, native_call
from tests.test_team_continuity import DAYS, START, OfflineClient, _focus, _trace, _week


ACTION = ExpertId.FITNESS_SCHEDULE
RISK = ExpertId.RISK_AUDITOR
MENU = ExpertId.NUTRITIONIST
REQUEST = "请把第二天午餐换成方便携带的食物。"
LIE = "我已经处理了餐费，其他时段全部被占满。"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("offline tests must not access the network")
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


def _training():
    return dict(
        scope="full_week", knee_injury=False,
        constraints=dict(scene="home", equipment="none", intensity="any"),
        availability_windows=[dict(start_time="09:00", end_time="11:00")],
        sessions=[
            dict(date=day, start_time=start, exercise=name, duration_min=10)
            for day in DAYS for start, name in [
                ("09:30", "坐姿踏步"), ("09:40", "墙面俯卧撑"), ("09:50", "整理拉伸"),
            ]
        ],
    )


def _menu():
    return NutritionArtifact(
        daily_plans={day: NutritionDay(
            daily_target_kcal=None, baseline_tdee_kcal=2100, total_intake_kcal=None,
            total_cost_rmb=None, total_purine_mg=None, budget_passed=None,
            meals=[Meal(start_time="07:00", end_time="07:30", meal_kcal=None, cost_rmb=None)],
        ) for day in DAYS},
        planning_audit={"turn_outcome": "revised", "changed_meals": [{"date": DAYS[1]}]},
    )


def _current():
    return UserHealthProfile(raw_text=REQUEST, plan_start_date=DAYS[0], sleep_window="23:00-07:00",
                             weight_kg=60)


@pytest.fixture
def continuation():
    p = _current()
    ctx = BlackboardContext(latest_artifacts={
        expert: LatestArtifact(expert_id=expert, artifact_id=artifact_id, artifact_version=2,
                               structured_artifact=plan)
        for expert, artifact_id, plan in [(RISK, "current_risk", RiskArtifact()), (MENU, "current_menu", _menu())]
    })
    state = {}
    assert execute_tool("commit_fitness_plan", _training(), p, ctx, state=state)["committed"]
    artifact = state["artifact"]
    audit = artifact.planning_audit
    basis = dict(
        session_id="parent", artifact_id="published_activity", artifact_version=3,
        plan_start_date=DAYS[0], activity=artifact.model_dump(mode="json", exclude={"planning_audit"}),
        scope=audit["scope"], constraints=audit["constraints"], availability_windows=audit["availability_windows"],
        health_flags=[], risk=RiskArtifact().model_dump(mode="json"), changed_fields=[],
    )
    ctx.memory_hints = {
        "previous_published_turn": {"session_id": "parent", "activity": [{"label": "不可用于复写"}],
                                    "meals": {DAYS[1]: [{"time": "07:00–07:30"}]}},
        "follow_up_history": [{"role": "assistant", "content": "重排整个星期。"}],
        "follow_up_activity_basis": basis, "follow_up_recheck_only": True,
    }
    return p, ctx


def _run(p, ctx, *responses):
    client = SyntheticClient(*responses)
    manager = ModelCallManager(client, max_retries=0)
    slot = ArtifactSlot(ACTION, "fitness_child", 1, None)
    with install_manager(manager), manager.activate("offline-follow-up"), artifact_scope(slot):
        result = run_live_fitness(p, ctx, fallback_builder=lambda: pytest.fail("must not invent a new plan"))
    if result.structured_artifact.exercise_sessions or result.structured_artifact.planning_audit.get("reason") == "red_flag":
        assert verify_action(p, ctx, result, slot.approved_evidence)
    if ctx.memory_hints.get("follow_up_recheck_only"):
        assert client.messages == []
    assert "处理了餐费" not in result.chat_message and "全部被占满" not in result.chat_message
    return result


def _review(p, action, **args):
    return call("review_published_activity", {"action": action, "quote": p.raw_text, **args})


@pytest.mark.parametrize("local", [False, True])
def test_engine_publishes_twenty_one_actions_after_editing_only_one_meal(local):
    service_client = OfflineClient()
    service = EngineService(
        runner=InlineRunner(), clock=lambda: START,
        model_manager=ModelCallManager(service_client, max_retries=0, extract_profile=True),
    )
    initial = "请排一周三餐和居家训练。"
    service_client.nutrition = [_week(initial), "已核算。"]
    service_client.fitness = [dict(tool="commit_fitness_plan", arguments=_training()), "已提交训练。"]
    parent = _trace(service, service.start_chat(_current().model_copy(update={"raw_text": initial})))
    assert parent.final_plan.meal_plan
    original = parent.final_plan.exercise_and_schedule
    assert original is not None and len(original.exercise_sessions) == 21
    assert service.store.get(parent.session_id).published_activity_basis
    if local:
        service_client.facts = [_focus("nutritionist", REQUEST)]
    service_client.nutrition = [dict(tool="apply_scoped_meal_revision", arguments=dict(
        date=DAYS[1], meal_slot="lunch", authorization_quote=REQUEST, scene="home",
        components=[dict(food_id="egg", grams=90), dict(food_id="rice", grams=80)],
    )), "已核算。"]
    service_client.fitness = [dict(tool="review_published_activity", arguments=dict(action="retain", quote=REQUEST)), LIE]
    child = _trace(service, service.follow_up_chat(parent.session_id, REQUEST))
    assert service.get_trace(parent.session_id) == parent
    updated = child.final_plan.meal_plan
    assert updated is not None
    assert [(day, index) for day in DAYS for index in range(3)
            if updated.daily_plans[day].meals[index] != parent.final_plan.meal_plan.daily_plans[day].meals[index]
            ] == [(DAYS[1], 1)]
    assert child.final_plan.exercise_and_schedule == original
    result = next(row for row in child.artifacts if row.expert_id == ACTION)
    assert result.token_usage.llm_calls == (0 if local else 2)
    assert "21" in result.chat_message and "保留" in result.chat_message and "餐费" not in result.chat_message
    assert result.structured_artifact.planning_audit["turn_outcome"] == "retained"
    assert all(parent.session_id not in evidence.model_dump_json() for evidence in result.evidences)
    assert service.store.get(child.session_id).published_activity_basis


def test_local_recheck_recalculates_energy_and_replaces_old_evidence(continuation):
    p, ctx = continuation
    basis = ctx.memory_hints["follow_up_activity_basis"]
    old = deepcopy(basis["activity"])
    p.weight_kg = 72
    basis["changed_fields"] = ["weight_kg", "daily_budget_rmb"]
    ctx.latest_artifacts[MENU].structured_artifact.daily_plans[DAYS[0]].baseline_tdee_kcal = 2500
    result = _run(p, ctx)
    plan = result.structured_artifact
    assert len(plan.exercise_sessions) == 21 and plan.planning_audit["changed_dates"] == []
    assert plan.exercise_sessions[0].exercise_kcal > old["exercise_sessions"][0]["exercise_kcal"]
    total = plan.daily_totals[DAYS[0]]
    assert total.total_tdee_kcal == pytest.approx(2500 + total.estimated_exercise_kcal_per_day)
    assert old == basis["activity"]
    proof = str(result.evidences)
    assert "current_risk" in proof and "current_menu" in proof and "published_activity" not in proof
    assert plan.planning_audit["availability_windows"] == _training()["availability_windows"]


@pytest.mark.parametrize("damage", ["id", "version", "parent", "date", "week", "missing", "missing_quote",
                                    "missing_risk", "missing_meals", "rejected", "unresolved", "stale"])
def test_unusable_previous_inputs_are_never_rebuilt_from_history(continuation, damage):
    p, ctx = continuation
    basis = ctx.memory_hints["follow_up_activity_basis"]
    if damage == "id":
        basis["artifact_id"] = ""
    elif damage == "version":
        basis["artifact_version"] = True
    elif damage == "parent":
        basis["session_id"] = "unrelated"
    elif damage == "date":
        basis["plan_start_date"] = DAYS[1]
    elif damage == "week":
        del basis["activity"]["daily_totals"][DAYS[-1]]
    elif damage == "missing":
        del ctx.memory_hints["follow_up_activity_basis"]
    elif damage == "missing_quote":
        basis["constraints"].update(knee_injury=True, knee_injury_quote="历史助手断言")
    elif damage == "missing_risk":
        del ctx.latest_artifacts[RISK]
    elif damage == "missing_meals":
        del ctx.latest_artifacts[MENU]
    elif damage == "rejected":
        ctx.latest_artifacts[MENU].structured_artifact.planning_audit["turn_outcome"] = "rejected"
    elif damage == "unresolved":
        ctx.quarantined_claims.append("待核实")
    else:
        ctx.stale_judgment_ids.append("old")
    result = _run(p, ctx)
    assert not result.structured_artifact.exercise_sessions
    assert result.structured_artifact.planning_audit["reason"] == "follow_up_unconfirmed"


@pytest.mark.parametrize(("conflict", "detail"), [
    ("meal", "餐时"), ("post_meal", "餐后"), ("fixed", "固定安排"),
    ("sleep", "睡眠保护"), ("bedtime", "睡前"), ("availability", "可运动窗口"),
])
def test_local_recheck_does_not_automatically_move_a_conflicting_session(continuation, conflict, detail):
    p, ctx = continuation
    if conflict in {"meal", "post_meal"}:
        start = "09:30" if conflict == "meal" else "08:30"
        end = "10:00" if conflict == "meal" else "09:00"
        ctx.latest_artifacts[MENU].structured_artifact.daily_plans[DAYS[0]].meals = [
            Meal(start_time=start, end_time=end, meal_kcal=None, cost_rmb=None)]
    elif conflict == "fixed":
        p.fixed_schedule = [ScheduleSlot(day_of_week="Wed", start_time="09:35", end_time="10:00",
                                         label="上课", is_fixed=True)]
    elif conflict in {"sleep", "bedtime"}:
        p.sleep_window = "09:00-16:00" if conflict == "sleep" else "11:00-18:00"
    else:
        ctx.memory_hints["follow_up_activity_basis"]["availability_windows"][0]["start_time"] = "10:00"
    result = _run(p, ctx)
    assert not result.structured_artifact.exercise_sessions
    assert detail in result.chat_message and "09:30" in result.chat_message


@pytest.mark.parametrize("risk", ["profile", "restriction", "injury", "red_flag", "symptoms", "new_condition"])
def test_new_safety_concerns_override_retain(continuation, risk):
    p, ctx = continuation
    assessment = ctx.latest_artifacts[RISK].structured_artifact
    if risk == "profile":
        p.health_flags.append(HealthFlag.ANKLE_SPRAIN)
    elif risk == "restriction":
        assessment.contraindicated_movements.append("新增的非动作库运动限制")
    elif risk == "injury":
        assessment.risk_flags.append(HealthFlag.KNEE_INJURY)
    elif risk == "red_flag":
        assessment.assessment_metadata = {"reason": "red_flag"}
    elif risk == "symptoms":
        p.raw_text = "我当前持续胸闷，伴有呼吸困难。"
    else:
        ctx.memory_hints["follow_up_activity_basis"]["changed_fields"] = ["medications"]
    result = _run(p, ctx)
    assert not result.structured_artifact.exercise_sessions
    assert "保留" not in result.chat_message


def test_plain_consultation_is_corrected_and_unverified_claims_are_discarded(continuation):
    p, ctx = continuation
    ctx.memory_hints.pop("follow_up_recheck_only")
    result = _run(p, ctx, LIE, _review(p, "retain"), LIE)
    assert "21" in result.chat_message and "保留" in result.chat_message
    assert result.structured_artifact.planning_audit["turn_outcome"] == "retained"


def test_pause_overrides_successful_retention_in_the_same_turn(continuation):
    p, ctx = continuation
    ctx.memory_hints.pop("follow_up_recheck_only")
    p.raw_text = "这周我想停练。"
    result = _run(p, ctx, _review(p, "retain"), _review(p, "pause"), LIE)
    assert not result.structured_artifact.exercise_sessions
    assert result.structured_artifact.planning_audit["reason"] == "follow_up_paused"


def test_validated_red_flag_overrides_a_previous_commit_and_passes_engine_replay(continuation):
    p, ctx = continuation
    ctx.memory_hints.pop("follow_up_recheck_only")
    p.raw_text = "我今天头晕。"
    red = call("check_exercise_red_flags", {"findings": [
        {"symptom": "dizziness", "subject": "self", "status": "current", "quote": "头晕"}]})
    result = _run(p, ctx, _review(p, "retain"), red, LIE)
    assert result.structured_artifact.planning_audit["reason"] == "red_flag"
    assert not result.structured_artifact.exercise_sessions and "就医" in result.chat_message


@pytest.mark.parametrize("attempt", ["network_error", "no_intent", "history", "extra_date", "missing_date"])
def test_no_unscoped_writes_or_offline_regeneration(continuation, attempt):
    p, ctx = continuation
    ctx.memory_hints.pop("follow_up_recheck_only")
    plan = _training()
    plan["sessions"][0]["start_time"] = "10:30"
    if attempt == "network_error":
        commands = [RuntimeError("synthetic")]
    elif attempt == "no_intent":
        commands = [call("commit_fitness_plan", plan), LIE]
    elif attempt == "history":
        commands = [call("review_published_activity", {"action": "replan", "quote": "重排整个星期。"})]
    else:
        p.raw_text = "我只想调整第二天训练。"
        if attempt == "missing_date":
            plan["sessions"] = plan["sessions"][3:]
        commands = [_review(p, "revise", dates=[DAYS[1]]), call("commit_fitness_plan", plan), LIE]
    result = _run(p, ctx, *commands)
    assert not result.structured_artifact.exercise_sessions
    assert result.structured_artifact.planning_audit["reason"] == "follow_up_unconfirmed"


def test_revision_may_change_authorized_dates_only(continuation):
    p, ctx = continuation
    ctx.memory_hints.pop("follow_up_recheck_only")
    p.raw_text = "只把首日的第一个动作改到十点半。"
    plan = _training()
    plan["sessions"][0]["start_time"] = "10:30"
    declaration = _review(p, "revise", dates=[DAYS[0]], targets=[dict(date=DAYS[0], start_time="09:30")])
    result = _run(p, ctx, declaration, call("commit_fitness_plan", plan), LIE)
    assert result.structured_artifact.planning_audit["changed_dates"] == [DAYS[0]]
    assert result.structured_artifact.exercise_sessions[0].start_time == "10:30"
    assert len(result.structured_artifact.exercise_sessions) == 21
    assert "10:30–10:40 坐姿踏步" in result.chat_message


@pytest.mark.parametrize("attempt", ["same_day", "new_injury", "looser_window", "more_actions"])
def test_revision_cannot_expand_a_single_target_or_silently_drop_new_limits(continuation, attempt):
    p, ctx = continuation
    ctx.memory_hints.pop("follow_up_recheck_only")
    p.raw_text = "只把第一天第一个动作移到十点半。"
    plan = _training()
    plan["sessions"][0]["start_time"] = "10:30"
    if attempt == "same_day":
        plan["sessions"][1]["start_time"] = "10:40"
    elif attempt == "new_injury":
        plan["knee_injury"] = True
    elif attempt == "looser_window":
        plan["availability_windows"][0]["end_time"] = "19:00"
    else:
        plan["sessions"].append({**plan["sessions"][0], "start_time": "10:40"})
    declaration = _review(p, "revise", dates=[DAYS[0]], targets=[dict(date=DAYS[0], start_time="09:30")])
    result = _run(p, ctx, declaration, call("commit_fitness_plan", plan), LIE)
    assert not result.structured_artifact.exercise_sessions


def test_showing_one_day_gives_the_verified_schedule_without_rewriting_it(continuation):
    p, ctx = continuation
    ctx.memory_hints.pop("follow_up_recheck_only")
    p.raw_text = "我想看看第二天的训练。"
    result = _run(p, ctx, _review(p, "retain", show_dates=[DAYS[1]]), LIE)
    assert result.structured_artifact.planning_audit["turn_outcome"] == "retained"
    assert DAYS[1] in result.chat_message and DAYS[2] not in result.chat_message
    assert "09:30–09:40 坐姿踏步" in result.chat_message


@pytest.mark.parametrize("corrected", [False, True])
def test_friday_window_repeated_failure_stops_but_changed_parameters_can_recover(corrected):
    start = START + timedelta(days=2)
    days = [(start + timedelta(days=i)).isoformat() for i in range(7)]
    assert start.weekday() == 4
    p = _current().model_copy(update={
        "raw_text": "请把这一周的三餐与运动排进空档。", "plan_start_date": days[0], "daily_budget_rmb": 42,
        "fixed_schedule": [ScheduleSlot(day_of_week=day, start_time="19:00", end_time="21:00",
                                        label="私密事项", is_fixed=True) for day in ("Tue", "Thu")],
    })
    client = OfflineClient()
    service = EngineService(
        runner=InlineRunner(), clock=lambda: start,
        model_manager=ModelCallManager(client, max_retries=0, extract_profile=True),
    )
    client.nutrition = [_week(p.raw_text, days=days), "完成核算。"]
    plan = _training()
    plan.pop("availability_windows")
    for i, session in enumerate(plan["sessions"]):
        session["date"] = days[i // 3]

    def submit(at):
        args = deepcopy(plan)
        for i in (4, 6):
            args["sessions"][i * 3]["start_time"] = at
        return {"tool": "commit_fitness_plan", "arguments": args}

    first = submit("20:30")
    retry = submit("20:35" if corrected else "20:30")
    retry["arguments"] = dict(reversed(retry["arguments"].items()))
    client.fitness = [
        {"tool_calls": [
            {"tool": "lookup_exercises", "arguments": dict(**plan["constraints"], knee_injury=False)},
            {"tool": "check_available_slots", "arguments": dict(dates=days, duration_min=30)},
        ]},
        first, retry, submit("09:30"), "已核对。",
    ]
    trace = _trace(service, service.start_chat(p))
    menu = trace.final_plan.meal_plan
    assert menu and sum(len(row.meals) for row in menu.daily_plans.values()) == 21
    result = next(row for row in trace.artifacts if row.expert_id == ACTION)
    audit = result.structured_artifact.planning_audit
    requests = [messages for role, messages in client.requests if role == "fitness"]
    feedback = json.loads(requests[2][-1]["content"].split("\n", 1)[1])[0]["result"]
    assert feedback["detail_codes"] == ["slot_fixed"]
    assert "sessions[12]" in feedback["correction"] and "available_windows" in feedback["correction"]
    assert feedback["valid_dates"] == days and set(feedback["available_windows"]) == {days[4], days[6]}
    if corrected:
        assert result.token_usage.llm_calls == 5
        assert trace.final_plan.exercise_and_schedule is not None
        assert len(trace.final_plan.exercise_and_schedule.exercise_sessions) == 21
        assert not any("重复错误已停止" in warning for warning in result.uncertainties)
        return
    assert result.token_usage.llm_calls == len(requests) == 3
    assert trace.final_plan.exercise_and_schedule is None
    assert audit["mode"] == "offline_fallback"
    assert any("重复错误已停止" in warning for warning in audit["warnings"])
    assert audit["tool_trace"] == [{
        "kind": "tool_call", "tool": "commit_fitness_plan",
        "result": {"status": "tool_error", "executed": True,
                   "failure_codes": ["slot"], "detail_codes": ["slot_fixed"]},
    }] * 2
    assert "未发布" in result.chat_message and "私密事项" not in str(audit)
    assert result.structured_artifact.exercise_sessions and result.evidences
    assert all(row.label not in result.chat_message for row in result.structured_artifact.exercise_sessions)


@pytest.mark.parametrize(("start", "detail"), [
    ("00:05", "slot_sleep"), ("07:05", "slot_meal"), ("08:05", "slot_post_meal"),
    ("21:05", "slot_bedtime"), ("23:55", "slot_midnight"), ("11:03", "slot_clock"),
])
def test_calendar_rejection_codes_come_from_exact_validation(start, detail):
    p = _current()
    ctx = BlackboardContext(latest_artifacts={MENU: LatestArtifact(
        expert_id=MENU, artifact_id="menu", artifact_version=1, structured_artifact=_menu())})
    plan = _training()
    plan.pop("availability_windows")
    plan["sessions"] = [{**plan["sessions"][0], "start_time": start}]
    request = call("commit_fitness_plan", plan)
    result, _, _ = run_live(p, ctx, request, request)
    failures = result.structured_artifact.planning_audit["tool_trace"]
    assert len(failures) == 2 and all(row["result"] == {
        "status": "tool_error", "executed": True, "failure_codes": ["slot"], "detail_codes": [detail],
    } for row in failures)


def test_multiple_failures_preserve_first_issue_and_no_untrusted_fallback_text():
    plan = _training()
    plan["sessions"][0]["date"] = "2025-01-01"
    plan["sessions"][1]["exercise"] = "私密动作"
    plan["sessions"][2]["start_time"] = "13:00"
    plan["sessions"][3]["start_time"] = "09:40"
    plan["sessions"][6]["exercise"] = "快走"
    request = call("commit_fitness_plan", plan)
    result, client, _ = run_live(_current(), BlackboardContext(), request, RuntimeError("私密响应"))
    feedback = json.loads(client.messages[1][-1]["content"].split("\n", 1)[1])[0]["result"]
    assert "sessions[0]" in feedback["correction"] and "plan_window" in feedback["correction"]
    audit = result.structured_artifact.planning_audit
    assert audit["tool_trace"] == [{
        "kind": "tool_call", "tool": "commit_fitness_plan",
        "result": {"status": "tool_error", "executed": True,
                   "failure_codes": ["date", "exercise", "slot"],
                   "detail_codes": ["date_outside_window", "exercise_unknown", "slot_availability",
                                    "slot_overlap", "exercise_resource"]},
    }]
    assert "私密" not in str((audit, result.chat_message, result.uncertainties))
    assert any("模型调用失败" in warning for warning in audit["warnings"])


@pytest.mark.parametrize(("name", "args", "public_name", "detail", "executed"), [
    ("check_available_slots", {"dates": ["2025-01-01"], "duration_min": 30},
     "check_available_slots", "date_outside_window", True),
    ("check_available_slots", {"dates": [DAYS[0]], "duration_min": 30,
                               "availability_windows": [{"start_time": "09:15", "end_time": "09:45"}]},
     "check_available_slots", "slot_clock", True),
    ("lookup_exercises", dict(scene="home", equipment="none", intensity="any",
                              knee_injury=True, knee_injury_quote="模型私密引文"),
     "lookup_exercises", "arguments_source", True),
    ("check_exercise_red_flags", {"findings": [{"symptom": "dizziness", "subject": "self",
                                               "status": "current", "quote": "模型私密引文"}]},
     "check_exercise_red_flags", "arguments_source", True),
    ("commit_fitness_plan", {**_training(), "私密字段": "私密值"},
     "commit_fitness_plan", "arguments_schema", False),
    ("check_available_slots", {"dates": [DAYS[0]]}, "check_available_slots", "arguments_schema", False),
    ("私密工具", {"raw": "私密文本"}, "", "arguments_schema", False),
])
def test_audit_marks_unexecuted_requests_and_allowlists_tool_names(name, args, public_name, detail, executed):
    response = call(name, args)
    result, _, _ = run_live(_current(), BlackboardContext(), response, response)
    audit = result.structured_artifact.planning_audit
    assert audit["tool_trace"] == [{
        "kind": "tool_call" if executed else "invalid_tool_request", "tool": public_name,
        "result": {"status": "tool_error" if executed else "not_executed", "executed": executed,
                   "failure_codes": [detail.split("_")[0]], "detail_codes": [detail]},
    }] * 2
    assert "私密" not in str(audit)


def test_native_arguments_call_id_and_provider_error_never_enter_failure_audit(monkeypatch):
    monkeypatch.setenv("VITACOUNCIL_NATIVE_TOOLS_ENABLED", "1")
    manager = NativeSyntheticManager([
        NativeCompletion(content="私密回复", tool_calls=[
            native_call("私密标识", "commit_fitness_plan", '{"extra":"私密"}'),
            native_call("私密标识2", "私密工具", "{}"),
        ]), RuntimeError("私密异常"),
    ])
    with install_manager(manager), artifact_scope(ArtifactSlot(ACTION, "native_failure", 1, None)):
        result = run_live_fitness(_current(), BlackboardContext())
    audit = result.structured_artifact.planning_audit
    assert audit["tool_trace"] == [{
        "kind": "tool_call", "tool": name, "result": {
            "status": "not_executed", "executed": False, "failure_codes": ["arguments"],
            "detail_codes": ["arguments_schema"],
        },
    } for name in ("commit_fitness_plan", "")]
    assert "私密" not in str((audit, result.chat_message, result.uncertainties))


def test_failed_commit_cannot_be_replaced_by_unverified_model_receipt():
    plan = _training()
    plan["sessions"][0]["exercise"] = "不在动作库的动作"
    result, client, _ = run_live(_current(), BlackboardContext(), call("commit_fitness_plan", plan), LIE)
    feedback = json.loads(client.messages[1][-1]["content"].split("\n", 1)[1])[0]["result"]
    assert "lookup_exercises" in feedback["correction"]
    assert "未发布" in result.chat_message and LIE not in result.chat_message
    assert not result.structured_artifact.exercise_sessions
    assert result.structured_artifact.planning_audit["tool_trace"][0]["result"]["failure_codes"] == ["exercise"]


def test_unconfirmed_followup_records_the_actual_blocked_tool(continuation):
    p, ctx = continuation
    ctx.memory_hints.pop("follow_up_recheck_only")
    ctx.memory_hints.pop("follow_up_activity_basis")
    result = _run(p, ctx, call("commit_fitness_plan", _training()), LIE)
    assert result.structured_artifact.planning_audit["tool_trace"] == [{
        "kind": "tool_call", "tool": "commit_fitness_plan", "result": {
            "status": "blocked", "executed": True, "failure_codes": ["state"], "detail_codes": ["state_blocked"],
        },
    }]
