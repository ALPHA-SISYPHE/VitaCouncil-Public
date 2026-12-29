"""Offline activity delivery across real dates, independently replayed by the engine."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
import json
import socket

import pytest

from agents.fitness_schedule import _weekday, week_dates
from agents.live_fitness import _context_note, execute_tool, run_live_fitness, tool_definitions
from core.action_review import verify_action
from core.artifacts import ArtifactSlot, artifact_scope
from core.model_client import ModelCallManager, install_manager
from core.schemas import (
    BlackboardContext, ConflictCode, ExpertId, FitnessArtifact, HealthFlag, LatestArtifact,
    Meal, NutritionArtifact, NutritionDay, RiskArtifact, ScheduleSlot, UserHealthProfile,
)
from tests.test_live_fitness import SyntheticClient, call


FIRST = date(2027, 1, 1)  # Friday
ACTION, RISK, FOOD = ExpertId.FITNESS_SCHEDULE, ExpertId.RISK_AUDITOR, ExpertId.NUTRITIONIST
COMMIT = "commit_fitness_plan"
SLOTS = "check_available_slots"
REVIEW = "review_published_activity"
RAW = "从一月起排九十天居家训练，上午九点至十一点，换几组动作。"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("No network calls in scripted period tests")

    # Windows asyncio builds a local socketpair for FastAPI's in-process test transport.
    connect = socket.socket.connect

    def local_pair(sock, address):
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
            return connect(sock, address)
        deny()

    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", local_pair)


def _date(index):
    return (FIRST + timedelta(days=index)).isoformat()


def _profile(days=90, **fields):
    return UserHealthProfile(**{
        "plan_days": days, "plan_start_date": _date(0), "raw_text": RAW,
        "weight_kg": 60, "sleep_window": "23:00-07:00", **fields,
    })


def _step(name, length=10):
    return dict(exercise=name, duration_min=length)


def _row(index, start="09:00", name="坐姿踏步", length=10):
    return dict(date=_date(index), start_time=start, **_step(name, length))


def _plan(**fields):
    return {
        "scope": "period", "knee_injury": False,
        "constraints": dict(scene="home", equipment="none", intensity="any"),
        "availability_windows": [dict(start_time="09:00", end_time="11:00")],
        "rotation": [
            dict(steps=[_step("坐姿踏步"), _step("墙面俯卧撑"), _step("整理拉伸")]),
            dict(steps=[_step("站姿提踵"), _step("坐姿踏步", 15), _step("整理拉伸", 5)]),
        ],
        **fields,
    }


def _fixed(index, start, end, *, repeat=False, overnight=False):
    return ScheduleSlot(date=None if repeat else _date(index), day_of_week=_weekday(_date(index)),
                        end_day_of_week=_weekday(_date(index + 1)) if overnight else None,
                        start_time=start, end_time=end, label="会议", is_fixed=True)


def _latest(expert, artifact):
    return LatestArtifact(expert_id=expert, artifact_id=f"source_{expert.value}",
                          artifact_version=2, structured_artifact=artifact)


def _context(length=90, *, meals=None, risk=None):
    entries = {RISK: _latest(RISK, risk or RiskArtifact())}
    if meals is not None:
        days = {
            _date(i): NutritionDay(
                daily_target_kcal=1800, baseline_tdee_kcal=2000 + i, total_intake_kcal=500,
                total_cost_rmb=None, total_purine_mg=None, budget_passed=None,
                meals=[Meal(start_time=start, end_time=end, meal_kcal=500, cost_rmb=None)
                       for start, end in meals.get(i, [("07:00", "07:30")])],
            ) for i in range(length)
        }
        entries[FOOD] = _latest(FOOD, NutritionArtifact(daily_plans=days, period_days=length))
    return BlackboardContext(latest_artifacts=entries, memory_hints={"calendar_today": _date(0)})


def _run(p, ctx, *responses):
    client = SyntheticClient(*responses)
    manager = ModelCallManager(client, max_retries=0)
    slot = ArtifactSlot(ACTION, "fitness_period", 1, None)
    with install_manager(manager), manager.activate("offline-period"), artifact_scope(slot):
        result = run_live_fitness(p, ctx)
    if result.structured_artifact.exercise_sessions:
        assert verify_action(p, ctx, result, slot.approved_evidence)
    return result, client, slot.approved_evidence


def _submit(p, ctx, plan):
    state = {}
    result = execute_tool(COMMIT, plan, p, ctx, state=state)
    assert result.get("committed"), result
    return state["artifact"], result


def _on_day(artifact, index):
    return [row for row in artifact.exercise_sessions if row.date == _date(index)]


@pytest.mark.parametrize("length", [1, 5, 8, 31, 90, 366])
def test_period_days_checked_per_date_with_bounded_tool_response(length):
    p, ctx = _profile(length), _context(length, meals={})
    result, client, _ = _run(p, ctx, call(SLOTS, dict(all_dates=True, duration_min=30)),
                             call(COMMIT, _plan()), "已核对完整日期。")
    artifact = result.structured_artifact
    assert artifact.period_days == length
    assert list(artifact.daily_totals) == [_date(i) for i in range(length)]
    assert len(artifact.exercise_sessions) == length * 3
    assert all(row.date and row.day_of_week == _weekday(row.date) for row in artifact.weekly_schedule_slots)
    assert not any(signal.code == ConflictCode.ENERGY_IMBALANCE for signal in result.conflicts)
    for day, total in artifact.daily_totals.items():
        rows = [row for row in artifact.exercise_sessions if row.date == day]
        day_index = (date.fromisoformat(day) - FIRST).days
        assert total.estimated_exercise_kcal_per_day == sum(row.exercise_kcal for row in rows)
        assert total.total_tdee_kcal == 2000 + day_index + total.estimated_exercise_kcal_per_day
    if length > 7:
        assert _on_day(artifact, 0)[0].label != _on_day(artifact, 7)[0].label
    feedback = json.loads(client.messages[-1][-1]["content"].split("\n", 1)[1])[0]["result"]
    assert feedback["session_count"] == 3 * length and feedback["period_days"] == length
    assert feedback["period_exercise_kcal"] == pytest.approx(
        sum(day.estimated_exercise_kcal_per_day for day in artifact.daily_totals.values()))
    assert "weekly_exercise_kcal" not in feedback
    if length >= 31:
        assert len(feedback["session_examples"]) == 6 and "sessions" not in feedback
        assert len(json.dumps(feedback, ensure_ascii=False)) < 2500


def test_upstream_period_available_when_profile_does_not_choose_days():
    ctx = _context(31, meals={})
    p = _profile(None)
    assert len(week_dates(p, ctx)) == 31
    assert len(week_dates(p, BlackboardContext())) == 7
    weekly = next(tool for tool in tool_definitions() if tool["name"] == COMMIT)
    assert weekly["parameters"]["required"] == ["scope", "sessions", "constraints", "knee_injury"]
    _, receipt = _submit(_profile(None), BlackboardContext(), {
        "scope": "single", "constraints": _plan()["constraints"], "knee_injury": False,
        "sessions": [_row(1)],
    })
    assert receipt["period_days"] == 7
    assert receipt["weekly_exercise_kcal"] == receipt["period_exercise_kcal"]


def test_recurring_meeting_one_off_meeting_and_meal_stay_on_the_right_days():
    p = _profile(fixed_schedule=[_fixed(0, "09:00", "09:30", repeat=True),
                                 _fixed(7, "09:30", "09:43")])
    ctx = _context(meals={14: [("08:30", "09:15")]})
    windows = _plan()["availability_windows"]
    query = dict(all_dates=True, duration_min=30, availability_windows=windows)
    grouped = execute_tool(SLOTS, query, p, ctx)
    assert grouped["period_days"] == 90
    assert sum(group["count"] for group in grouped["groups"]) == 90
    assert grouped["group_count"] == 4
    assert "days" not in grouped and "occupied_windows" not in str(grouped)
    assert len(json.dumps(grouped, ensure_ascii=False)) < 1900
    assert execute_tool(SLOTS, dict(**query, dates=[_date(7)]), p, ctx)["status"] == "tool_error"
    detail = execute_tool(SLOTS, dict(dates=[_date(7), _date(14), _date(21)], duration_min=30,
                                     availability_windows=windows), p, ctx)["days"]
    assert [row["available_windows"][0]["start_time"] for row in detail] == ["09:45", "10:15", "09:30"]
    plan, _ = _submit(p, ctx, _plan())
    assert [_on_day(plan, i)[0].start_time for i in [0, 7, 14, 21, 28]] == [
        "09:30", "09:45", "10:15", "09:30", "09:30"]
    assert len([s for s in plan.weekly_schedule_slots if s.is_fixed and s.start_time == "09:30"]) == 1
    assert len([s for s in plan.weekly_schedule_slots if s.is_fixed and s.start_time == "09:00"]) == 13


def test_rotation_has_explicit_weekdays_rest_dates_and_whole_day_overrides():
    p, ctx = _profile(30), _context(30)
    weekdays = ["Mon", "Wed"]
    groups = [{**row, "weekdays": weekdays} for row in _plan()["rotation"]]
    windows = [dict(start_time="09:00", end_time="11:00", weekdays=weekdays),
               dict(start_time="15:00", end_time="16:00", date=_date(1))]
    args = _plan(rotation=groups, availability_windows=windows, rest_dates=[_date(3)],
                 sessions=[_row(1, "15:15"), _row(10, "10:30", "站姿提踵", 18)])
    result, _, _ = _run(p, ctx, call(COMMIT, args), "周一周三轮换，首个周一休息。")
    plan = result.structured_artifact
    assert _on_day(plan, 3) == [] and _on_day(plan, 1)[0].start_time == "15:15"
    assert len(_on_day(plan, 10)) == 1 and _on_day(plan, 10)[0].end_time == "10:48"
    assert all(row.day_of_week in weekdays or row.date == _date(1) for row in plan.exercise_sessions)
    assert plan.daily_totals[_date(3)].estimated_exercise_kcal_per_day == 0
    assert plan.daily_totals[_date(3)].total_tdee_kcal is None
    assert plan.planning_audit["scope"] == "period"
    assert plan.planning_audit["availability_windows"] == windows


@pytest.mark.parametrize("bad", [
    dict(weekdays=[]), dict(weekdays=["Mon", "Mon"]), dict(weekdays=["Monday"]),
    dict(weekdays=["Fri"], date=_date(0)), dict(date=_date(90)), dict(start_time="08:60"),
    dict(start_time="18:00"), dict(unknown=True),
])
def test_invalid_windows_rejected_in_query_and_commit(bad):
    p, ctx = _profile(), _context()
    windows = [{"start_time": "09:00", "end_time": "11:00", **bad}]
    for name, args in [(SLOTS, dict(all_dates=True, duration_min=15)), (COMMIT, _plan())]:
        result = execute_tool(name, {**args, "availability_windows": windows}, p, ctx)
        assert result["status"] == "tool_error" and "state_execution" not in result["detail_codes"]


@pytest.mark.parametrize(("args", "code"), [
    ({"rotation": [{"steps": [_step("未登记动作")]}]}, "exercise_unknown"),
    ({"rotation": [{"steps": [_step("温和瑜伽")]}]}, "exercise_resource"),
    ({"rotation": [{"steps": [_step("坐姿踏步", True)]}]}, "arguments_duration"),
    ({"rotation": [{"start_time": "10:03", "steps": [_step("坐姿踏步")]}]}, "slot_clock"),
    ({"rotation": [{"weekdays": ["Tue", "Tue"], "steps": [_step("坐姿踏步")]}]}, "arguments_schema"),
    ({"rotation": []}, "arguments_schema"),
    ({"rotation": [{"steps": [_step("坐姿踏步", 125)]}]}, "slot_availability"),
    ({"rotation": [{"steps": [_step("坐姿踏步")]}], "availability_windows": []}, "arguments_schema"),
    ({"rest_dates": [_date(0)], "sessions": [_row(0)]}, "arguments_schema"),
    ({"constraints": dict(scene="home", equipment="none", intensity="low")}, "exercise_intensity"),
    ({"sessions": [_row(0), _row(0, "09:05")]}, "slot_overlap"),
    ({"sessions": [_row(0, "08:55")]}, "slot_availability"),
    ({"sessions": [_row(0, "23:50")]}, "slot_midnight"),
    ({"sessions": [_row(0, "23:55")]}, "slot_midnight"),
])
def test_period_inputs_must_pass_same_checks_as_explicit_sessions(args, code):
    state = {}
    result = execute_tool(COMMIT, _plan(**args), _profile(), _context(), state=state)
    assert result["status"] == "tool_error" and code in result["detail_codes"]
    assert not result.get("committed") and not state.get("artifact")


def test_unavailable_date_cannot_be_silently_dropped_or_pushed_to_another_week():
    p, ctx = _profile(fixed_schedule=[_fixed(52, "09:00", "11:00")]), _context()
    blocked = execute_tool(COMMIT, _plan(), p, ctx)
    assert blocked["date"] == _date(52) and blocked["required_minutes"] == 30
    assert blocked["available_windows"] == {_date(52): []}
    fixed = _plan(rotation=[dict(start_time="09:05", steps=[_step("坐姿踏步")])])
    blocked = execute_tool(COMMIT, fixed, p, ctx)
    assert blocked["issues"][0]["date"] == _date(52)
    assert blocked["detail_codes"] == ["slot_fixed"]
    assert blocked["issue_count"] == 1
    fixed["rest_dates"] = [_date(52)]
    plan, _ = _submit(p, ctx, fixed)
    assert len(plan.exercise_sessions) == 89
    assert _on_day(plan, 45)[0].start_time == _on_day(plan, 59)[0].start_time == "09:05"
    assert not _on_day(plan, 52)


def test_guard_intervals_cross_midnight_from_previous_date_and_last_night():
    p = _profile(15, sleep_window=None, fixed_schedule=[
        _fixed(-1, "23:45", "00:20", overnight=True),
        _fixed(6, "23:50", "00:15", overnight=True),
        _fixed(1, "23:30", "00:25", repeat=True, overnight=True),
    ])
    ctx = _context(15, meals={10: [("23:20", "23:50")]})
    query = dict(dates=[_date(i) for i in [0, 2, 7, 9, 11, 14]], duration_min=10)
    detail = execute_tool(SLOTS, query, p, ctx)["days"]
    assert [entry["available_windows"][0]["start_time"] for entry in detail] == [
        "00:20", "00:25", "00:15", "00:25", "00:50", "00:00"]
    args = dict(scope="single", constraints=_plan()["constraints"], knee_injury=False)
    for index, bound, code in [(0, 20, "slot_fixed"), (2, 25, "slot_fixed"), (7, 15, "slot_fixed"),
                                (9, 25, "slot_fixed"), (11, 50, "slot_post_meal")]:
        failed = execute_tool(COMMIT, dict(**args, sessions=[_row(index, f"00:{bound-5:02d}")]), p, ctx)
        assert code in failed["detail_codes"]
        accepted = dict(**args, sessions=[_row(index, f"00:{bound:02d}")])
        assert execute_tool(COMMIT, accepted, p, ctx).get("committed")
    assert execute_tool(COMMIT, dict(**args, sessions=[_row(14, "00:00")]), p, ctx)["committed"]
    p.sleep_window = "00:30-07:00"
    blocked = execute_tool(COMMIT, dict(**args, sessions=[_row(14, "22:30")]), p, ctx)
    assert blocked["detail_codes"] == ["slot_bedtime"]
    assert execute_tool(COMMIT, dict(**args, sessions=[_row(14, "22:20")]), p, ctx)["committed"]


def test_risk_bans_and_injury_filter_apply_even_to_unselected_groups():
    p = _profile(1, raw_text="目前膝伤，保护膝盖。")
    args = _plan()
    args["rotation"].append(dict(weekdays=["Mon"], steps=[_step("跑步")]))
    args["constraints"]["scene"] = "any"
    banned = _context(1, risk=RiskArtifact(contraindicated_movements=["跑步"]))
    assert execute_tool(COMMIT, args, p, banned)["detail_codes"] == ["exercise_restricted"]
    args.update(knee_injury=True, knee_injury_quote="目前膝伤")
    assert execute_tool(COMMIT, args, p, _context(1))["detail_codes"] == ["exercise_restricted"]
    assert execute_tool(COMMIT, _plan(), p, _context(1, risk=RiskArtifact(
        risk_flags=[HealthFlag.KNEE_INJURY])))["detail_codes"] == ["exercise_restricted"]
    assert execute_tool(COMMIT, _plan(), p, _context(1, risk=RiskArtifact(
        assessment_metadata={"reason": "red_flag"})))["detail_codes"] == ["state_blocked"]


def test_tool_result_overridden_by_red_flag_even_after_successful_long_commit():
    p = _profile(raw_text="先安排运动。我现在胸闷，一直没好。")
    result, _, support = _run(p, _context(), call(COMMIT, _plan()), call("check_exercise_red_flags", {
        "findings": [dict(symptom="chest_tightness", subject="self", status="current", quote="我现在胸闷")],
        "ongoing": True,
    }), "已安排训练。")
    plan = result.structured_artifact
    assert plan.planning_audit["reason"] == "red_flag" and not plan.exercise_sessions
    assert "停止运动" in result.chat_message and "已安排训练" not in result.chat_message
    assert verify_action(p, _context(), result, support)


@pytest.mark.parametrize("change", ["date_lost", "wrong_date", "total", "availability", "kcal", "scope"])
def test_independent_engine_replay_rejects_modified_calendar_or_aggregate(change):
    p, ctx = _profile(), _context(meals={})
    result, _, support = _run(p, ctx, call(COMMIT, _plan()), "已核对。")
    changed = result.model_copy(deep=True)
    plan = changed.structured_artifact
    row = _on_day(plan, 73)[0]
    if change == "date_lost":
        row.date = None
    elif change == "wrong_date":
        row.date = _date(80)
    elif change == "total":
        plan.daily_totals[_date(73)].total_tdee_kcal += 1
    elif change == "kcal":
        row.exercise_kcal += 1
    elif change == "availability":
        plan.planning_audit["availability_windows"][0]["weekdays"] = ["Mon"]
    else:
        plan.planning_audit["scope"] = "full_week"
    assert not verify_action(p, ctx, changed, support)


def _followup(original, *, solo=False):
    previous = FitnessArtifact.model_validate_json(original.model_dump_json())
    if solo:
        return BlackboardContext(latest_artifacts={ACTION: _latest(ACTION, previous)}, memory_hints={
            "expert_thread": True, "calendar_today": _date(0),
            "conversation_history": [dict(role="user", content=RAW)],
        })
    audit = previous.planning_audit
    ctx = _context(meals={})
    ctx.memory_hints.update(
        previous_published_turn={"session_id": "parent", "activity": [{"label": "display only"}],
                                 "meals": {_date(73): [{"time": "07:00–07:30"}]}},
        follow_up_activity_basis=dict(
            session_id="parent", artifact_id="weekly_action", artifact_version=3,
            plan_start_date=_date(0), activity=previous.model_dump(mode="json", exclude={"planning_audit"}),
            scope=audit["scope"], constraints=deepcopy(audit["constraints"]),
            availability_windows=deepcopy(audit["availability_windows"]), health_flags=[],
            risk=RiskArtifact().model_dump(mode="json"), changed_fields=[],
        ),
    )
    return ctx


@pytest.mark.parametrize("solo", [True, False])
@pytest.mark.parametrize("one_action", [True, False])
def test_serialized_three_month_plan_supports_scoped_edit_only(solo, one_action):
    p = _profile()
    plan, _ = _submit(p, _context(meals={}), _plan())
    ctx = _followup(plan, solo=solo)
    p.raw_text = "第七十四天只改第一个动作。" if one_action else "只调整第七十四天。"
    args = dict(action="revise", quote=p.raw_text, dates=[_date(73)])
    if one_action:
        args["targets"] = [dict(date=_date(73), start_time="09:00")]
    query = dict(dates=[_date(73)], duration_min=10)
    lookup = execute_tool(SLOTS, query, p, ctx)["days"][0]
    assert len(lookup["previous_sessions"]) == 3
    commit = dict(scope="scoped", sessions=[_row(73, "10:15")])
    result, client, _ = _run(p, ctx, call(REVIEW, args), call(COMMIT, commit), "已改目标动作。")
    updated = result.structured_artifact
    audit = updated.planning_audit
    assert audit["changed_dates"] == [_date(73)] and audit["turn_outcome"] == "revised"
    assert audit["scope"] == "period" and audit["constraints"] == plan.planning_audit["constraints"]
    assert sum(row in updated.exercise_sessions for row in plan.exercise_sessions) == (269 if one_action else 267)
    assert len(_on_day(updated, 73)) == (3 if one_action else 1)
    assert _on_day(updated, 73)[-1].start_time == "10:15"
    assert _date(73) in str(client.messages[1][-1])
    assert len(client.messages[1][-1]["content"]) < 1200
    assert all(_on_day(updated, i) == _on_day(plan, i) for i in range(90) if i != 73)
    assert _on_day(plan, 73)[0].start_time == "09:00"  # Original object remains unchanged.


def test_recheck_preserves_every_action_and_recomputes_energy_with_current_weight():
    p = _profile()
    plan, _ = _submit(p, _context(meals={}), _plan())
    ctx = _followup(plan)
    ctx.memory_hints.update(follow_up_recheck_only=True)
    ctx.memory_hints["follow_up_activity_basis"]["changed_fields"] = ["weight_kg"]
    p.weight_kg = 70
    result, client, _ = _run(p, ctx)
    after = result.structured_artifact
    assert after.planning_audit["turn_outcome"] == "retained"
    assert after.planning_audit["changed_dates"] == [] and not client.messages
    assert [(r.date, r.start_time, r.end_time, r.label) for r in plan.exercise_sessions] == [
        (r.date, r.start_time, r.end_time, r.label) for r in after.exercise_sessions]
    assert after.daily_totals[_date(73)].total_tdee_kcal > plan.daily_totals[_date(73)].total_tdee_kcal


@pytest.mark.parametrize("case", ["extra_day", "more_actions", "new_resource", "new_window",
                                  "out_of_window", "overlap", "wrong_quote", "risk_changed"])
def test_scoped_edit_cannot_extend_permission_or_bypass_safety(case):
    p = _profile()
    plan, _ = _submit(p, _context(meals={}), _plan())
    ctx = _followup(plan)
    p.raw_text = "只调整第七十四天第一个动作。"
    review = dict(action="revise", quote=p.raw_text, dates=[_date(73)],
                  targets=[dict(date=_date(73), start_time="09:00")])
    commit = dict(scope="scoped", sessions=[_row(73, "10:15")])
    if case == "extra_day":
        commit["sessions"].append(_row(80))
    elif case == "more_actions":
        commit["sessions"].append(_row(73, "10:30"))
    elif case == "new_resource":
        commit["constraints"] = dict(scene="outdoor", equipment="none", intensity="any")
    elif case == "new_window":
        commit["availability_windows"] = [dict(start_time="08:00", end_time="11:00")]
    elif case == "out_of_window":
        commit["sessions"] = [_row(73, "08:45")]
    elif case == "overlap":
        commit["sessions"] = [_row(73, "09:15")]
    elif case == "wrong_quote":
        review["quote"] = RAW
    else:
        ctx.latest_artifacts[RISK] = _latest(RISK, RiskArtifact(contraindicated_movements=["坐姿踏步"]))
    result, _, _ = _run(p, ctx, call(REVIEW, review), call(COMMIT, commit), "全部改好了。")
    assert not result.structured_artifact.exercise_sessions and "全部改好了" not in result.chat_message


def test_context_note_does_not_copy_full_menu_or_previous_plan():
    p, ctx = _profile(366), _context(366, meals={})
    plan, _ = _submit(p, ctx, _plan())
    ctx.latest_artifacts[ACTION] = _latest(ACTION, plan)
    note = _context_note(p, ctx, week_dates(p, ctx))
    data = json.loads(note.split("\n", 1)[1])
    assert len(note) < 3500 and data["period_days"] == 366 and data["sample_only"] is True
    assert data["end_date"] == _date(365) and data["start_date"] == _date(0)
    assert len(data["plan_window"]) == len(data["nutrition"]["days"]) == 3
    assert len(data["previous_plan"]["sessions"]) == 6
    assert data["previous_plan"]["session_count"] == 1098
    assert _date(73) not in note


@pytest.mark.parametrize("target_index", [15, 73])
def test_http_edit_in_february_keeps_historical_january_days_and_validates_march_changes(target_index):
    from tests.test_expert_threads import FITNESS, _offline, _post, _read, _tool

    now = FIRST
    day = _date(target_index)
    text = f"只把{day}第一项改到十点十五，其余不动。"
    responses = [
        _tool(SLOTS, all_dates=True, duration_min=30),
        _tool(COMMIT, **_plan()), "已核对三个月的时段。",
        _tool(SLOTS, dates=[day], duration_min=10),
        _tool(REVIEW, action="revise", dates=[day], quote=text,
              targets=[dict(date=day, start_time="09:00")]),
        _tool(COMMIT, scope="scoped", sessions=[_row(target_index, "10:15")]),
        "已调整目标时段。",
    ]
    client, transport = _offline(responses, clock=lambda: now)
    with client:
        thread, first = _read(_post(client, FITNESS, RAW, plan_days=90, weight_kg=65,
                                    sleep_window="23:00-07:00"))
        now = date(2027, 2, 16)
        _, changed = _read(_post(client, FITNESS, text, thread))

    before, after = first.structured_artifact, changed.structured_artifact
    audit = after.planning_audit
    assert changed.revised_from == first.artifact_id and len(transport.requests) == 7
    assert before.period_days == after.period_days == 90
    assert list(after.daily_totals) == [_date(i) for i in range(90)]
    assert len(before.exercise_sessions) == len(after.exercise_sessions) == 270
    if target_index == 15:
        assert after.exercise_sessions == before.exercise_sessions
        assert "已调整目标时段" not in changed.chat_message and "日期已过" in changed.chat_message
        assert audit["retained_from"] == first.artifact_id
    else:
        assert audit["changed_dates"] == [day] and audit["turn_outcome"] == "revised"
        assert all(_on_day(after, i) == _on_day(before, i) for i in range(90) if i != target_index)
        assert _on_day(after, 73)[-1].start_time == "10:15"
        assert sum(row in before.exercise_sessions for row in after.exercise_sessions) == 269
    assert _on_day(after, 0) == _on_day(before, 0)
    assert _on_day(after, 89) == _on_day(before, 89)


def test_three_weekday_variants_do_not_replay_identical_weeks_when_other_options_fit():
    weekdays = ["Mon", "Wed", "Fri"]
    args = _plan(rotation=[dict(weekdays=weekdays, steps=[_step(name)])
                           for name in ["坐姿踏步", "站姿提踵", "墙面俯卧撑"]])
    plan, _ = _submit(_profile(28), _context(28), args)
    assert len(plan.exercise_sessions) == 12
    weeks = [[row.label for row in plan.exercise_sessions[i:i + 3]] for i in range(0, 12, 3)]
    assert all(len(set(week)) == 3 for week in weeks)
    assert all(first != second for first, second in zip(weeks, weeks[1:]))


def test_model_cannot_call_seven_days_of_explicit_rows_a_quarter():
    p, ctx = _profile(), _context()
    args = _plan(sessions=[_row(i) for i in range(7)])
    args.pop("rotation")
    actual, client, _ = _run(p, ctx, call(COMMIT, args), call(COMMIT, _plan()), "已核对九十天。")
    assert "不能把部分日期" in client.messages[1][-1]["content"]
    assert len(actual.structured_artifact.exercise_sessions) == 270


def test_http_failed_scoped_edit_can_retry_against_last_valid_plan():
    from tests.test_expert_threads import FITNESS, _offline, _post, _read, _tool

    invalid, valid = "第七十四天只改第一项，尝试八点。", "还是第七十四天第一项，改到十点。"
    target = _date(73)

    def revision(text, t):
        return [_tool(REVIEW, action="revise", quote=text, dates=[target],
                      targets=[dict(date=target, start_time="09:00")]),
                _tool(COMMIT, scope="scoped", sessions=[_row(73, t)]), "所有日期都改到八点。"]

    client, transport = _offline([_tool(COMMIT, **_plan()), "已排三个月。",
                                  *revision(invalid, "08:00"), *revision(valid, "10:00")],
                                 clock=lambda: FIRST)
    with client:
        thread, first = _read(_post(client, FITNESS, RAW, plan_days=90))
        _, rejected = _read(_post(client, FITNESS, invalid, thread))
        _, changed = _read(_post(client, FITNESS, valid, thread))
    assert rejected.structured_artifact.exercise_sessions == first.structured_artifact.exercise_sessions
    assert "没有" in rejected.chat_message or "未" in rejected.chat_message
    assert "所有日期" not in rejected.chat_message and "所有日期" not in changed.chat_message
    assert len(changed.structured_artifact.exercise_sessions) == 270
    assert changed.structured_artifact.planning_audit["changed_dates"] == [target]
    assert "10:00–10:10 坐姿踏步" in changed.chat_message
    feedback = json.loads(transport.requests[-1][-1]["content"].split("\n", 1)[1])[0]["result"]
    assert feedback["changed_dates"] == [target]
    assert {r["date"] for r in feedback["sessions"]} == {target}
    assert "session_examples" not in feedback
