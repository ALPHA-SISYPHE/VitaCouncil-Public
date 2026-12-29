"""Offline regressions for the December 22 engine handoff."""
import json
from types import SimpleNamespace

import pytest

from core.budget_review import delivery_budget
from core.isolation import isolation_status, retain_for_context
from core.model_client import ModelCallManager
from core.profile_extract import _validated, budget_quote
from core.schemas import ConditionUpdate, UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_engine_alignment import AlignmentClient, FIRST, START, run_case
from tests.test_profile_extraction import Client, proposal, response


@pytest.mark.parametrize("raw,value", [
    ("每天30块", 30), ("生活费35块", 35), ("每天35元全吃学校食堂", 35),
    ("日预算50元。还是控制在40块以内", 40), ("每天餐费30元，176cm 76kg", 30),
    ("每天0元", 0), ("daily RMB 42", 42),
])
def test_budget_anchors_and_delivery(raw, value):
    quote = raw.split("。")[-1]
    assert _validated("daily_budget_rmb", value, quote, raw) == value
    audit = dict(daily_budget_rmb=value, budget_passed=True, constraint_facts=[
        dict(kind="budget", hard_budget_rmb=value, quote=quote)])
    assert delivery_budget(UserHealthProfile(raw_text=raw), SimpleNamespace(planning_audit=audit)) == value


@pytest.mark.parametrize("raw", [
    "每天耳机30元", "每天30大卡", "每天30km", "朋友每天30元", "每月生活费30元",
    "每天30元。还是控制在40块以内", "每天预算30 mmol/L", "每天130块",
])
def test_reject_wrong_amount_or_unit(raw):
    assert not budget_quote(raw, 30)


def test_daily_limit_keeps_the_food_context_of_the_selected_span():
    quote = "三餐都得在单位食堂解决，每天花费别超四十"
    raw = "周三和周四去帮忙，" + quote + "。上午散步十五分钟。"
    assert _validated("daily_budget_rmb", 40, quote, raw) == 40
    audit = dict(daily_budget_rmb=40, budget_passed=True, constraint_facts=[
        dict(kind="budget", hard_budget_rmb=40, quote=quote, source_index=0)])
    assert delivery_budget(UserHealthProfile(raw_text=raw), SimpleNamespace(planning_audit=audit)) == 40
    assert budget_quote("吃饭自己解决，每日最多38", 38)
    assert budget_quote("三餐在学校吃，每日最多38", 38, "帮我排三餐在学校吃，每日最多38")
    assert not budget_quote("每天花费别超四十", 40, raw)
    assert not budget_quote("早餐饭钱，每天最多38", 38)
    assert not budget_quote(quote, 40, raw + "每天预算改为35元")
    for other in ("每天交通最多38", "每天最多38分钟", "每天午餐最多38", "每日剩余38"):
        assert not budget_quote("吃饭自己解决，" + other, 38)


def test_measurements_and_units_bind_separately():
    text = "27M 176cm 76kg"
    for path, value in dict(age=27, sex="male", height_cm=176, weight_kg=76).items():
        assert _validated(path, value, text, text) == value
    with pytest.raises(ValueError):
        _validated("weight_kg", 176, text, text)
    raw = "尿酸495 umol/L、空腹血糖6.8 mmol/L"
    labs = [dict(name="尿酸", value=495, unit="μmol/L"), dict(name="空腹血糖", value=6.8, unit="mmol/L")]
    assert len(_validated("labs", labs, raw, raw)) == 2
    with pytest.raises(ValueError):
        _validated("labs", [dict(labs[0], value=6.8)], raw, raw)


@pytest.mark.parametrize("label,count", [("周一到周五", 5), ("每天", 7), ("工作日", 5), ("Mon", 1)])
def test_recurring_slots(label, count):
    raw = label + " 08:00-09:00 开会"
    slots = [dict(day_of_week=d, start_time="08:00", end_time="09:00", label="开会")
             for d in "Mon Tue Wed Thu Fri Sat Sun".split()[:count]]
    assert len(_validated("fixed_schedule", slots, raw, raw)) == count


@pytest.mark.parametrize("raw", ["周五 23:00 到周六 01:00 值班", "Fri 23:00 跨午夜 01:00 值班"])
def test_midnight(raw):
    slots = [dict(day_of_week="Fri", end_day_of_week="Sat", start_time="23:00", end_time="01:00", label="值班")]
    assert _validated("fixed_schedule", slots, raw, raw)


def test_incremental_fenced_reply_and_explicit_patch():
    text = "预算降到每天25元，空腹血糖6.8 mmol/L"
    reply = response([proposal("daily_budget_rmb", 25, "每天25元"),
                      proposal("labs", [dict(name="空腹血糖", value=6.8, unit="mmol/L")], "空腹血糖6.8 mmol/L")])
    manager = ModelCallManager(Client("```json\n" + reply + "\n```"), extract_profile=True, max_retries=0)
    svc = EngineService(model_manager=manager, runner=InlineRunner())
    p = UserHealthProfile(raw_text="原话", daily_budget_rmb=50, age=37, plan_start_date=START,
                          labs=[dict(name="尿酸", value=420, unit="μmol/L")])
    state = svc.store.create(p, mode="dynamic", use_memory=False)
    svc.engine.enqueue_condition(state, ConditionUpdate(new_condition_text=text))
    with svc.engine._prepared(state) as facts:
        svc.engine._apply_pending(state, facts)
    change = state.condition_changes[0]
    assert change.before_profile.daily_budget_rmb == 50
    assert change.after_profile.daily_budget_rmb == 25
    assert [lab.value for lab in state.profile.labs] == [420, 6.8]
    assert state.profile.age == 37 and state.profile.raw_text == "原话" and text in state.profile.constraints
    assert "risk_auditor" in change.target_experts
    svc.engine._apply_condition(state, ConditionUpdate(new_condition_text=text, structured_patch={"daily_budget_rmb": 0}))
    assert state.profile.daily_budget_rmb == 0 and len(manager.records(state.session_id)) == 1


def test_audit_text_is_not_a_dish():
    class ClientWithBoundary(AlignmentClient):
        def reply(self, messages):
            cmd = super().reply(messages)
            if isinstance(cmd, dict) and cmd.get("tool") == "validate_health_observations":
                extra = dict(tool="report_boundary_signals", arguments=dict(signals=[
                    dict(kind="off_topic", quote="顺便规划旅游路线")]))
                return json.dumps(cmd) + json.dumps(extra)
            return cmd

    manager = ModelCallManager(ClientWithBoundary(True), extract_profile=True, max_retries=0)
    svc = EngineService(model_manager=manager, runner=InlineRunner())
    p = UserHealthProfile(raw_text=FIRST+"顺便规划旅游路线", plan_start_date=START)
    t = svc.get_trace(svc.start_chat(p, eval_mode=True).session_id)
    isolated = isolation_status(t.conflicts, t.evidences, t.judgments)
    assert isolated.repeats(p.raw_text)
    menu = next(a for a in t.artifacts if a.expert_id == "nutritionist")
    menu.structured_artifact.planning_audit["source_text"] = p.raw_text
    assert retain_for_context(menu, isolated)
    assert sum(len(day.meals) for day in t.final_plan.meal_plan.daily_plans.values()) == 21
    assert "顺便规划旅游路线" not in t.final_plan.model_dump_json()
    menu.structured_artifact.daily_plans[START].meals[0].foods.append("顺便规划旅游路线")
    assert retain_for_context(menu, isolated) is None


def test_conflict_terminal_semantics():
    t = run_case(False)
    assert {c.code for c in t.conflicts} == {"MISSING_CRITICAL_LAB", "PSEUDOSCIENCE_DETECTED", "OFF_TOPIC_DRIFT"}
    for c in t.conflicts:
        assert c.resolution_artifact_id is None
        assert c.status == ("UNRESOLVED" if c.code == "MISSING_CRITICAL_LAB" else "RESOLVED")
    assert t.final_plan.uncertainty_clinic_list


@pytest.mark.parametrize("kind,text", [("severe_headache", "剧烈头痛"), ("severe_hypertension", "血压185")])
def test_future_red_flag_contract(monkeypatch, kind, text):
    # Simulate only C's future enum and tool contract. No symptom classification by A.
    from agents import live_fitness
    from core.artifacts import ArtifactSlot, artifact_scope
    from core.red_flag_review import check_red_flag
    from core.schemas import BlackboardContext, ExpertId
    p = UserHealthProfile(raw_text=text, plan_start_date=START)
    ctx = BlackboardContext()
    args = dict(findings=[dict(subject="self", status="current", symptom=kind, quote=text)])
    audit = dict(tool="check_exercise_red_flags", arguments=args, status="red_flag", must_stop_exercise=True)
    slot = ArtifactSlot(ExpertId.FITNESS_SCHEDULE, "test_red_flag", 1, None)

    def replay(name, arguments, profile, context, *, state):
        assert name == audit["tool"] and arguments == args and text in profile.raw_text
        state.update(red_flag=True, red_flag_audit=audit)
        return audit

    monkeypatch.setattr(live_fitness, "execute_tool", replay)
    with artifact_scope(slot):
        result = live_fitness._no_plan_result(p, ctx, live_fitness.week_dates(p, ctx),
                                              "排程安全复核", "red_flag", [], red_flag_check=audit)
    assert check_red_flag(p, ctx, result, slot.approved_evidence)
    result.evidences = [e for e in result.evidences if e.source_type != "USER_INPUT"]
    assert not check_red_flag(p, ctx, result, slot.approved_evidence)


def test_budget_intervention_is_incremental_and_scoped():
    from tests.test_engine_review import Scenario, make_profile
    raw = "这周预算降到每天25元"
    client = Client(response(), response([proposal("daily_budget_rmb", 25, "每天25元")]))
    manager = ModelCallManager(client, extract_profile=True, max_retries=0)
    case = Scenario(conflicts=False)
    svc = EngineService(case, runner=InlineRunner(), model_manager=manager)
    initial = svc.start_chat(make_profile(), eval_mode=True, intervention={"new_condition_text": raw})
    trace = svc.get_trace(initial.session_id)
    assert trace.status == "completed" and len(trace.condition_changes) == 1
    assert case.history[3][:2] == ("nutritionist", 25)
    assert raw in trace.profile.constraints
    assert len(manager.records(initial.session_id)) == 2
