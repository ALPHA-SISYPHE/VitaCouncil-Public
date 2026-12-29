"""离线审计回归。模型替身只发出工具参数，调度、专家、核验和终版发布走正式路径。"""
import json
import socket
from datetime import date

import pytest

from core.model_client import ModelCallManager
from core.schemas import SessionSnapshot
from core.service import EngineService, InlineRunner
from eval.trace_audit import audit_snapshot, main
from tests.test_engine_alignment import run_case
from tests.test_eval_cases_and_audit import _snapshot
from tests.test_team_continuity import OfflineClient, _command, _follow, _meal, _nutrition, _trace
from tests.test_v2_action_period import _plan, _profile
from tests.test_v2_meal_period import MARKER, START, TOOL, command

N, F, R = "nutritionist", "fitness_schedule", "risk_auditor"
LAST, REST = "2027-01-09", "2027-01-08"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("离线审计禁止网络访问")

    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


def _team(days, roles, *, menu=None, rests=(), weight=60, budget=60):
    client = OfflineClient()
    client.facts = [dict(path="team_scope", value=list(roles), quote=MARKER, confidence=1)]
    client.nutrition = [_command(TOOL, **(menu or command())), "已核算。"]
    client.fitness = [_command("commit_fitness_plan", **_plan(rest_dates=list(rests))), "已复核。"]
    manager = ModelCallManager(client, max_retries=0, extract_profile=True)
    service = EngineService(model_manager=manager, runner=InlineRunner(), clock=lambda: date.fromisoformat(START))
    profile = _profile(days, raw_text=MARKER, plan_start_date=START, weight_kg=weight, daily_budget_rmb=budget)
    trace = _trace(service, service.start_chat(profile))
    assert [a.expert_id for a in trace.artifacts] == list(roles)
    return trace, (service, client)


def _passed(trace, **inputs):
    before = trace.model_dump_json()
    result = audit_snapshot(trace, **inputs)
    assert result["audit"]["passed"], result["audit"]["failures"]
    assert before == trace.model_dump_json()
    assert json.loads(json.dumps(result, allow_nan=False))["schema"] == "artifact_to_plan_trace.v1"
    return result


def _failed(trace, expected, **inputs):
    result = audit_snapshot(trace, **inputs)["audit"]
    assert not result["passed"]
    assert any(expected in item for item in result["failures"]), result["failures"]


@pytest.mark.parametrize("days, slots", [(1, ["lunch"]), (5, ["lunch", "dinner"]), (90, ["lunch"])])
def test_partial_period_hides_unverified_targets_and_only_totals_requested_meals(days, slots):
    menu = command(slots, constraints=[dict(kind="target", target_kcal=2222, quote=MARKER)])
    trace, _ = _team(days, [N], menu=menu)
    source = _nutrition(trace).structured_artifact
    assert source.daily_plans[START].daily_target_kcal == 2222
    assert trace.final_plan.meal_plan.daily_plans[START].daily_target_kcal is None
    report = _passed(trace)["nutrition_audit"]
    summary = report["period_summary"]
    assert summary["period_days"] == days and summary["planned_meals"] == days * len(slots)
    assert summary["total_cost_rmb"] == round(sum(r["calculated_total_cost_rmb"] for r in report["daily"]), 2)
    assert summary["budget_passed"] is None and not summary["whole_days"]
    assert summary["all_requested_slots_present"]
    source.daily_plans[START].budget_passed = True
    trace.final_plan.meal_plan.daily_plans[START].budget_passed = True
    _failed(trace, "budget_passed")


def test_seven_day_container_for_one_requested_meal_does_not_invent_six_zero_days():
    menu = dict(scope="single_meal", authorization_quote=MARKER, meals=[_meal(day="2027-01-03")])
    trace, team = _team(None, [N], menu=menu)
    report = _passed(trace)["nutrition_audit"]
    assert report["period_summary"]["period_days"] == 1
    assert report["period_summary"]["start_date"] == "2027-01-03"
    assert len(report["daily"]) == 7 and report["daily"][0]["known_cost_subtotal_rmb"] is None
    assert report["daily"][0]["calculated_total_intake_kcal"] is None
    child = _follow(team, trace, "请解释餐费。")
    rechecked = _passed(child, parent_snapshot=trace)["nutrition_audit"]
    assert rechecked["period_summary"] == report["period_summary"]
    assert rechecked["follow_up"]["unchanged_meal_count"] == 1
    trace.final_plan.meal_plan.daily_plans[START].total_cost_rmb = 0
    _failed(trace, "日餐费合计错误")


def test_external_or_skipped_meals_are_never_priced_as_zero():
    menu = command(meals=[dict(date=LAST, meal_slot="dinner", meal_kind="external", scene="banquet"),
                          dict(date=REST, meal_slot="lunch", meal_kind="skipped", scene="external")])
    trace, _ = _team(9, [N], menu=menu)
    report = _passed(trace)["nutrition_audit"]
    summary = report["period_summary"]
    assert summary["unknown_cost_meals"] == 2 and summary["catalog_meals"] == 25
    assert summary["total_cost_rmb"] is summary["budget_passed"] is None
    for day in report["daily"][-2:]:
        assert day["calculated_total_cost_rmb"] is day["calculated_total_intake_kcal"] is None
        assert day["known_cost_subtotal_rmb"] > 0 and day["budget_passed"] is None
    for plan in (trace.final_plan.meal_plan, _nutrition(trace).structured_artifact):
        daily = plan.daily_plans[LAST]
        daily.meals[-1].cost_rmb = daily.meals[-1].meal_kcal = 0
        daily.total_cost_rmb = sum(m.cost_rmb for m in daily.meals)
        daily.total_intake_kcal = sum(m.meal_kcal for m in daily.meals)
        daily.budget_passed = True
    _failed(trace, "外食或未安排餐位")


def test_partial_known_subtotal_one_cent_over_budget_and_wrong_total():
    trace = _snapshot(unknown_cost=True)
    trace.profile.daily_budget_rmb = 1.99
    _failed(trace, "2026-12-24 budget_passed")
    for plan in (trace.final_plan.meal_plan, _nutrition(trace).structured_artifact):
        for daily in plan.daily_plans.values():
            daily.budget_passed = False
    _passed(trace)
    _failed(_snapshot(daily_cost=3.01), "日餐费合计错误")


@pytest.mark.parametrize("change, expected", [
    ("slot", "餐位"), ("date", "单餐日期"), ("summary", "known_cost_subtotal_rmb"),
    ("invalid_summary", "period_summary"), ("published_slot", "终版餐单"), ("profile", "日期范围"),
    ("daily_receipt", "daily_costs.known_cost_subtotal_rmb"),
])
def test_wrong_dates_slots_and_aggregate_receipts_are_not_accepted(change, expected):
    trace, _ = _team(9, [N], menu=command(["lunch", "dinner"]))
    source = _nutrition(trace).structured_artifact
    final = trace.final_plan.meal_plan
    assert final
    if change == "slot":
        for plan in (source, final):
            plan.daily_plans[LAST].meals[0].meal_slot = "dinner"
    elif change == "date":
        source.daily_plans[LAST].meals[0].date = "2027-01-02"
    elif change == "summary":
        source.planning_audit["period_summary"]["known_cost_subtotal_rmb"] += .01
    elif change == "invalid_summary":
        source.planning_audit["period_summary"] = None
    elif change == "daily_receipt":
        source.planning_audit["daily_costs"][-1]["known_cost_subtotal_rmb"] = 0
    elif change == "published_slot":
        final.daily_plans[LAST].meals[0].meal_slot = "breakfast"
    else:
        trace.profile.plan_start_date = REST
    _failed(trace, expected)


@pytest.mark.parametrize("roles", [[F], [N, F], [R]])
def test_actual_role_subset_checks_actions_even_without_meals(roles):
    trace, _ = _team(9, roles, rests=[REST])
    result = _passed(trace)
    assert bool(result["nutrition_audit"]["daily"]) == (N in roles)
    daily = result["energy_overlay_audit"]
    if F not in roles:
        assert daily == []
        return
    assert len(daily) == 9
    assert daily[0]["session_count"] == 3 and daily[0]["calculated_exercise_kcal"] > 0
    assert daily[7]["session_count"] == 0 and daily[7]["calculated_exercise_kcal"] == 0
    assert all(row["status"] == "unknown" for row in daily)
    # 同一星期五从第一周挪到第二周。同步改来源与终版，确保只靠版本比对无法发现。
    for plan in (trace.artifacts[-1].structured_artifact, trace.final_plan.exercise_and_schedule):
        plan.exercise_sessions[0].date = REST
    broken = SessionSnapshot.model_validate_json(trace.model_dump_json())
    _failed(broken, f"{START} 运动增量")
    _failed(broken, f"{REST} 运动增量")
    _failed(broken, "行动日程")


def test_unknown_weight_and_final_only_tampering():
    trace, _ = _team(9, [F], weight=None, rests=[REST])
    report = _passed(trace)["energy_overlay_audit"]
    assert report and all(item["calculated_exercise_kcal"] is None for item in report)
    trace.final_plan.exercise_and_schedule.exercise_sessions[0].label = "更改动作"
    _failed(trace, "终版行动计划")


def test_preserved_latest_catalog_review_needs_verified_tool_support():
    trace, _ = _team(5, [N], menu=command(
        ["lunch"], constraints=[dict(kind="target", target_kcal=2222, quote=MARKER)]))
    review = next(node for node in trace.judgments if node.topic == "餐单复算")
    assert review.node_id in trace.final_plan.adopted_judgment_ids
    review.status = "PRESERVED"
    _passed(trace)
    proof = next(item for item in trace.evidences if item.evidence_id in review.evidence_ids)
    proof.verification_status = "INVALID"
    _failed(trace, "证据完整的餐单复算判断")
    proof.verification_status = "VERIFIED"
    proof.source_type = "USER_INPUT"
    _failed(trace, "证据完整的餐单复算判断")


def test_legacy_seven_day_scheduling_and_safety_without_sessions():
    normal = run_case(extract_budget=False)
    report = _passed(normal)
    assert normal.profile.daily_budget_rmb is None
    assert report["nutrition_audit"]["daily"][0]["budget_rmb"] == 42
    assert [item["unchanged_meal_count"] for item in report["revisions"]] == [20, 20]
    paused = run_case(False)
    assert all(row["calculated_exercise_kcal"] is None for row in _passed(paused)["energy_overlay_audit"])


def test_description_may_not_expand_the_evidence_authorized_slot():
    tampered = _snapshot(extra_change=True, conflict_description="【餐次定位】2026-12-25 meals[0]")
    _failed(tampered, "2026-12-25")
    pending = _snapshot()
    pending.evidences[0].verification_status = "PENDING"
    _failed(pending, "未核验证据")
    wrong = _snapshot(evidence_ref="nutritionist:other_v1:2026-12-23:meals[2]",
                      conflict_description="【餐次定位】2026-12-23 meals[2]")
    _failed(wrong, "无法定位授权餐次")


def test_partial_period_revision_uses_actual_meal_index_and_exact_date():
    # 在真实两餐产物上构造一条同会话冲突链。此处晚餐下标是 1，不能按三餐下标或星期寻址。
    original, _ = _team(9, [N], menu=command(["lunch", "dinner"]))
    fixture = _snapshot()
    first, second = fixture.artifacts
    source = _nutrition(original).structured_artifact
    first.structured_artifact = source
    second.structured_artifact = source.model_copy(deep=True)
    fixture.profile = original.profile
    fixture.final_plan.meal_plan = original.final_plan.meal_plan.model_copy(deep=True)
    fixture.final_plan.exercise_and_schedule = None
    fixture.judgments[0].topic = "餐单复算"
    fixture.evidences[0].source_ref = f"nutritionist:{first.artifact_id}:{LAST}:meals[1]"
    for plan in (second.structured_artifact, fixture.final_plan.meal_plan):
        plan.daily_plans[LAST].meals[1].start_time = "18:15"
    revision = _passed(fixture)["revisions"][0]
    assert revision["unchanged_meal_count"] == 17
    assert revision["revision_source"] == "targeted_schedule_conflict"
    # 展示层只保留先出现的同一判断，当前版本仍需独立具备工具证据。
    prior = fixture.judgments[0].model_copy(update=dict(node_id="prior", artifact_version=1, status="PRESERVED"))
    fixture.judgments.insert(0, prior)
    fixture.final_plan.adopted_judgment_ids = [prior.node_id]
    _passed(fixture)
    prior.claim = "与本版不同的结论"
    _failed(fixture, "证据完整的餐单复算判断")
    prior.claim = fixture.judgments[1].claim
    for plan in (second.structured_artifact, fixture.final_plan.meal_plan):
        plan.daily_plans["2027-01-02"].meals[1].start_time = "18:15"
    _failed(fixture, "冲突定位以外的餐次")


def test_calendar_shift_and_missing_action_source_do_not_pass():
    trace, _ = _team(9, [N, F])
    trace.artifacts = [item for item in trace.artifacts if item.expert_id != F]
    _failed(trace, "行动专家来源")
    trace.final_plan.exercise_and_schedule.daily_totals.pop(START)
    _failed(trace, "餐单与行动计划的日期范围")


def test_follow_up_same_weekday_on_different_weeks_preserves_exactly_seventeen_meals():
    original, team = _team(9, [N], menu=command(["lunch", "dinner"]))
    message = f"{LAST} 晚餐改为外食，其余不变。"
    edit = _command("apply_scoped_meal_revision", date=LAST, meal_slot="dinner", meal_kind="external",
                    scene="external", authorization_quote=message)
    child = _follow(team, original, message, edit)
    before = original.model_dump_json()
    assert _passed(child)["nutrition_audit"]["follow_up"]["unchanged_meal_count"] is None
    receipt = _passed(child, parent_snapshot=original)["nutrition_audit"]["follow_up"]
    assert receipt["changed_meals"] == [dict(date=LAST, meal_slot="dinner")]
    assert receipt["unchanged_meal_count"] == 17
    assert original.model_dump_json() == before
    _failed(child, "based_on", parent_snapshot=child)
    wrong = child.model_copy(deep=True)
    event = _nutrition(wrong).structured_artifact.planning_audit["tool_trace"][0]
    assert event["tool"] == "apply_scoped_meal_revision"
    event["arguments"]["date"] = "2027-01-02"
    _failed(wrong, "定向修订工具指令以外")
    for plan in (child.final_plan.meal_plan, _nutrition(child).structured_artifact):
        plan.daily_plans["2027-01-02"].meals[1].foods = ["同星期的另一顿晚餐"]
    _failed(child, "2027-01-02", parent_snapshot=original)


def test_follow_up_then_conflict_replays_each_signed_off_menu_and_actual_tool_arguments():
    from tests.test_v2_team_delivery import MeetingClient, _meeting_follow_up, DAYS
    parent, child = _meeting_follow_up(MeetingClient(True), check=1)
    for original, kept in [(None, None), (parent, 20)]:
        report = _passed(child, parent_snapshot=original)["nutrition_audit"]["follow_up"]
        assert report["unchanged_meal_count"] == kept
        assert report["changed_meals"] == [{"date": DAYS[0], "meal_slot": "dinner"}]
    for part, key, value in [
        ("args", "meal_index", 0), ("args", "new_start_time", "12:00"),
        ("args", "conflict_ids", ["unrelated"]), ("row", "observed_artifact_version", 77),
        ("row", "after", {}), ("row", "before", {}), ("info", "changed_dates", []),
        ("info", "revision_input_artifact_id", "another"), ("info", "tool_trace", []),
    ]:
        changed = SessionSnapshot.model_validate_json(child.model_dump_json())
        info = _nutrition(changed).structured_artifact.planning_audit
        event = info["tool_trace"][0]
        {"args": event["arguments"], "row": event["result"]["changed_meals"][0], "info": info}[part][key] = value
        _failed(changed, "追问协作", parent_snapshot=parent)


def test_cli_replays_a_follow_up_with_an_explicit_source(tmp_path):
    original, team = _team(5, [N])
    child = _follow(team, original, "只解释价格。")
    paths = {key: tmp_path / f"{key}.json" for key in ("original", "child", "trace", "audit")}
    paths["original"].write_text(original.model_dump_json(), encoding="utf-8")
    paths["child"].write_text(child.model_dump_json(), encoding="utf-8")
    args = [str(paths["child"]), "--parent-snapshot", str(paths["original"]),
            "--trace-out", str(paths["trace"]), "--audit-out", str(paths["audit"])]
    assert main(args) == 0
    exported = json.loads(paths["trace"].read_text(encoding="utf-8"))
    assert exported["nutrition_audit"]["follow_up"]["unchanged_meal_count"] == 15
    paths["original"].write_text(child.model_dump_json(), encoding="utf-8")
    assert main(args) == 1
    assert not json.loads(paths["audit"].read_text(encoding="utf-8"))["passed"]
