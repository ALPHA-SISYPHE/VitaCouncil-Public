"""正式行动工具、复算和正式引擎。测试传输仅返回合成意图与参数，没有外部模型或网络。"""
from __future__ import annotations

import socket

import pytest

from agents.live_fitness import execute_tool
from agents.registry import MockExpertRegistry
from core.action_review import publish_activity_details, verify_action
from core.schemas import BlackboardContext, ExpertId, LatestArtifact
from tests.test_live_fitness import MONDAY, TUESDAY, call, nutrition_context, profile, run_live
from tests.test_team_continuity import DAYS, _command, _trace, team  # noqa: F401
from tools import activity_reference as refs

RAW = "帮我记录今天和朋友打羽毛球，在馆里80分钟，上场大概45分钟。"
ARGS = dict(action="record", activity_code="15030", quote=RAW, active_min=45,
            elapsed_min=80, active_estimated=True, assumption="休闲双打，上场时间是估计。")


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("此组测试禁止联网")
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(refs, "_ONLINE", {})


def _context(previous=None, *, with_menu=False):
    if with_menu:
        menu = MockExpertRegistry().invoke("nutritionist", profile(), BlackboardContext())
        context = nutrition_context(menu, baseline=2000)
    else:
        context = BlackboardContext()
    context.memory_hints.update(expert_thread=True, calendar_today=MONDAY)
    if previous:
        context.latest_artifacts[ExpertId.FITNESS_SCHEDULE] = LatestArtifact(
            expert_id=ExpertId.FITNESS_SCHEDULE, artifact_id=previous.artifact_id,
            artifact_version=previous.artifact_version, structured_artifact=previous.structured_artifact)
    return context


def _verified(p, b, result):
    ids = tuple(e.evidence_id for e in result.evidences if e.source_type in {"LOCAL_DB", "TOOL_CALC"})
    return verify_action(p, b, result, ids)


def _record(args, prior=None, *, with_menu=False):
    p = profile(raw_text=args["quote"], weight_kg=60, age=31)
    b = _context(prior, with_menu=with_menu)
    result, client, _ = run_live(p, b, call("estimate_activity", args), "我猜消耗9999千卡，已经加到周计划。")
    assert "9999" not in result.chat_message
    assert _verified(p, b, result), result.chat_message
    return result, client, p, b


def test_records_are_not_fictitious_time_slots_and_correction_replaces_one_entry():
    first, _, p, b = _record(ARGS, with_menu=True)
    before = first.structured_artifact
    row, = before.activity_log
    assert not before.exercise_sessions
    assert row["date"] == MONDAY and row["active_min"] == 45 and row["elapsed_min"] == 80
    assert row["source_url"] == "https://pacompendium.com/sports/"
    assert row["gross_kcal"] == 259.9 and row["net_kcal"] == 212.6
    assert before.daily_totals[MONDAY].total_tdee_kcal == 2212.6
    assert before.actual_totals == {MONDAY: 212.6}
    corrected, client, _, _ = _record(dict(action="correct", id=row["id"], quote="实际只上场30分钟。",
                                         active_min=30), first, with_menu=True)
    assert any(row["id"] in msg["content"] for msg in client.messages[0])
    after = corrected.structured_artifact
    fixed, = after.activity_log
    assert (fixed["id"], fixed["active_min"], fixed["elapsed_min"]) == (row["id"], 30, 80)
    assert fixed["active_estimated"] is False
    assert (fixed["net_kcal"], fixed["gross_kcal"]) == (141.8, 173.2)
    assert after.actual_totals == {MONDAY: 141.8}
    assert after.daily_totals[MONDAY].estimated_exercise_kcal_per_day == 141.8
    assert after.daily_totals[MONDAY].total_tdee_kcal == 2141.8
    assert before.daily_totals[TUESDAY] == after.daily_totals[TUESDAY]
    assert before.actual_totals == {MONDAY: 212.6} and _verified(p, b, first)
    assert "212.6" in corrected.chat_message and "141.8" in corrected.chat_message
    assert "没有重复累加" in corrected.chat_message
    assert "活动时段含静息共约 173.2 千卡，扣掉静息后额外消耗约 141.8 千卡" in corrected.chat_message
    assert "比上次减少约 70.8 千卡" in corrected.chat_message
    assert "当天总消耗预计约 2141.8 千卡" in corrected.chat_message


def test_integration_replays_log_only_then_correction(team):
    service, client = team
    client.fitness = [_command("estimate_activity", **ARGS), "自主估算"]
    initial = _trace(service, service.start_chat(profile(plan_start_date=DAYS[0], raw_text=RAW, weight_kg=60)))
    original = initial.final_plan.exercise_and_schedule
    assert original and not original.exercise_sessions, initial.dispatch_logs
    row, = original.activity_log
    assert row["net_kcal"] == 212.6 and "quote" not in row
    text = "把刚才实际打球的时间更正为30分钟。"
    client.fitness = [_command("estimate_activity", action="correct", id=row["id"], quote=text, active_min=30),
                      "自主更正"]
    child = _trace(service, service.follow_up_chat(initial.session_id, text))
    updated = child.final_plan.exercise_and_schedule
    assert updated and updated.actual_totals == {DAYS[0]: 141.8}, child.dispatch_logs
    assert len(updated.activity_log) == 1 and updated.activity_log[0]["id"] == row["id"]
    assert original.actual_totals == {DAYS[0]: 212.6}


def test_regenerated_planned_day_uses_actual_activity_once_alongside_remaining_session():
    p = profile(raw_text="周一打羽毛球后再在家舒展。", weight_kg=60)
    ctx = _context(with_menu=True)
    args = dict(scope="partial_week", knee_injury=False,
                constraints={"scene": "any", "equipment": "any", "intensity": "any"},
                sessions=[dict(date=MONDAY, start_time="10:00", exercise="羽毛球", duration_min=50),
                          dict(date=MONDAY, start_time="16:00", exercise="轻柔拉伸", duration_min=10)])
    original, _, _ = run_live(p, ctx, call("commit_fitness_plan", args), "核对完成。")
    assert _verified(p, ctx, original)
    saved, _, _, _ = _record(ARGS, original, with_menu=True)
    plan = saved.structured_artifact
    assert plan.activity_log[0]["replaces_start_time"] == "10:00"
    assert plan.exercise_sessions == original.structured_artifact.exercise_sessions
    remaining = plan.exercise_sessions[1].exercise_kcal
    assert plan.daily_totals[MONDAY].estimated_exercise_kcal_per_day == round(remaining+212.6, 1)
    corrected, _, _, _ = _record(dict(action="correct", id=plan.activity_log[0]["id"],
                                         quote="只上场30分钟。", active_min=30), saved, with_menu=True)
    final = corrected.structured_artifact
    assert final.daily_totals[MONDAY].total_tdee_kcal == round(2000+remaining+141.8, 1)
    assert len(final.activity_log) == 1 and final.actual_totals[MONDAY] == 141.8


def test_already_included_does_not_raise_daily_expenditure_and_duplicate_requires_explicit_request():
    first, _, _, _ = _record({**ARGS, "baseline_included": True}, with_menu=True)
    assert first.structured_artifact.daily_totals[MONDAY].total_tdee_kcal == 2000
    failure = execute_tool("estimate_activity", ARGS, profile(raw_text=RAW), _context(first))
    assert failure["status"] == "tool_error" and "additional" in failure["error"]
    another, _, _, _ = _record(dict(action="record", quote="下午又打了20分钟羽毛球。",
                                      activity_code="15030", active_min=20, additional=True), first, with_menu=True)
    plan = another.structured_artifact
    assert len({r["id"] for r in plan.activity_log}) == 2
    assert plan.actual_totals[MONDAY] == 307.1
    assert plan.daily_totals[MONDAY].total_tdee_kcal == 2094.5


@pytest.mark.parametrize("bad", [
    {"quote": "用户没有提供这个说明"}, {"date": TUESDAY}, {"active_min": True},
    {"active_min": -1}, {"elapsed_min": 20}, {"activity_code": "15998"},
    {"met": 5.5}, {"replaces_start_time": "12:00"}, {"action": "correct", "id": "missing"},
    {"label": "冒用项目"}, {"active_estimated": True, "assumption": ""},
])
def test_rejects_untrusted_records_or_unverified_values(bad):
    p = profile(raw_text=RAW, weight_kg=60)
    state = {}
    res = execute_tool("estimate_activity", {**ARGS, **bad}, p, _context(), state=state)
    assert res.get("status") == "tool_error" and state.get("artifact") is None, res


def test_estimates_do_not_log_or_make_up_body_weight_or_apply_adult_tables_outside_age():
    state = {}
    args = dict(action="estimate", activity_code="15030", active_min=30)
    for age, weight in ((31, None), (17, 54), (64, 70)):
        res = execute_tool("estimate_activity", args, profile(age=age, weight_kg=weight), _context(), state=state)
        assert res["activity"]["net_kcal"] is None and res["activity"]["gross_kcal"] is None
        assert (res["net_per_kg"] is not None) == (weight is None)
        assert "id" not in res["activity"] and not state.get("artifact")


def test_replay_rejects_tampered_activity_and_public_projection_omits_inputs():
    first, _, p, b = _record(ARGS)
    checked = first.structured_artifact
    public = checked.model_copy(deep=True)
    del public.activity_log
    checked.activity_log[0]["quote"] = "不可公开的输入"
    publish_activity_details(checked, public)
    assert "quote" not in public.activity_log[0]
    del checked.activity_log[0]["quote"]
    assert _verified(p, b, first)
    checked.activity_log[0]["net_kcal"] = 777.0
    assert not _verified(p, b, first)


def test_lookup_by_name_and_code_distinguishes_effort():
    rows = refs.find_activity({"term":"羽毛球"})["matches"]
    assert rows[0]["name"] == "羽毛球"
    assert {r["met"] for r in rows} >= {5.5, 7, 9}
    assert refs.find_activity({"term": "15030"})["matches"][0] == rows[0]
    assert not refs.find_activity({"term": "完全未核实项目"})["matches"]
    assert not refs.find_activity({"term": "novel", "online_section": "sports"})["matches"]


def test_online_matching_limits_requests_to_fixed_sections_and_rejects_conflicts(monkeypatch):
    calls, cache = [], {}
    def page(section):
        calls.append(section)
        if section == "walking":
            return b"<table><tr><td>17190</td><td>99</td><td>walk</td></tr></table>"
        return (b"<table><tr><td>15030</td><td>5.5</td><td>social practice</td></tr>"
                b"<tr><td>15998</td><td>4.5</td><td>Novel court sport</td></tr>"
                b"<tr><td>15999</td><td>2.5</td><td>https://invalid</td></tr></table>")
    monkeypatch.setattr(refs, "_read_page", page)
    def find(section):
        return refs.find_activity(dict(term="Novel", online_section=section), allow_online=True, checked_sections=cache)
    first = find("sports")
    assert first["matches"][0]["code"] == "15998"
    assert find("sports") == first
    assert refs.get_reference("15998")["met"] == 4.5
    with pytest.raises(ValueError):
        refs.get_reference("15999")
    bad = find("walking")
    assert "暂未核实" in bad["note"] and find("walking") == bad
    assert "两个栏目" in find("running")["note"]
    with pytest.raises(ValueError):
        find("https://untrusted.invalid/")
    assert calls == ["sports", "walking"]
    with pytest.raises(ValueError, match="不一致"):
        refs._section_rows("sports",b"<table><tr><td>15030</td><td>9.9</td><td>different</td></tr></table>")


def test_other_people_never_inherit_my_weight_or_change_my_activity_log():
    p = profile(raw_text=RAW, age=34, weight_kg=63)
    for subject in ("family", "other"):
        params = {**ARGS, "subject":subject}
        res = execute_tool("estimate_activity", params, p, _context())
        assert res["status"]=="tool_error"
        preview = execute_tool("estimate_activity", {**params,"action":"estimate"}, p, _context())
        assert preview["activity"]["weight_kg"] is None and preview["activity"]["net_kcal"] is None
        assert preview["net_per_kg"] > 0


def test_retaining_training_then_recording_the_same_activity_remains_replayable():
    p = profile(raw_text="想打半小时羽毛球。", weight_kg=60)
    args = dict(scope="single", knee_injury=False,
                constraints={"scene":"court", "equipment":"racket", "intensity":"any"},
                sessions=[dict(date=MONDAY, start_time="10:00", exercise="羽毛球", duration_min=30)])
    first, _, _ = run_live(p, _context(), call("commit_fitness_plan",args), "已核对。")
    b,p = _context(first),profile(raw_text=RAW,weight_kg=60)
    done, _, _ = run_live(p,b,call("review_published_activity",{"action":"retain", "quote":RAW}),
                           call("estimate_activity",ARGS),"这次已更新。")
    assert _verified(p,b,done) and done.structured_artifact.actual_totals=={MONDAY:212.6}
    assert done.structured_artifact.activity_log[0]["replaces_start_time"]=="10:00"
    sources = done.structured_artifact.planning_audit["health_references"]
    assert {s["id"] for s in sources} == {"activity-energy", "activity-intensity", "met-15030"}


def test_tiny_activity_and_zero_minute_correction_keep_a_real_zero():
    base=dict(action="record",quote="刚才只散步了三分钟。",activity_code="17151",active_min=3)
    first,_,_,_=_record(base)
    row,=first.structured_artifact.activity_log
    assert row["net_kcal"]==4.1
    change=dict(action="correct",id=row["id"],quote="记错了，其实一分钟也没走。",active_min=0)
    final,_,_,_=_record(change,first)
    assert final.structured_artifact.actual_totals=={MONDAY:0.0}
    assert "约 0 千卡" in final.chat_message


def test_catalog_and_online_results_can_be_used_by_the_same_tools_without_external_terms(monkeypatch):
    for code, term in (("16060","步行通勤"), ("05050","做饭"), ("17165","遛狗"), ("11004","走步机")):
        assert code in {r["code"] for r in refs.find_activity({"term":term})["matches"]}
    calls = []
    def section(name):
        calls.append(name)
        return b"<table><tr><td>15997</td><td>3.7</td><td>Demonstration rally</td></tr></table>"
    monkeypatch.setattr(refs,"_read_page",section)
    ctx = _context()
    p=profile(raw_text="打了十分钟互动球。",weight_kg=60)
    row=dict(action="record", quote=p.raw_text, activity_code="15997", active_min=10,
             label="互动球",assumption="按有来回的非竞赛活动类比。")
    result,_,_=run_live(p,ctx,call("find_activity",dict(term="Demonstration",online_section="sports")),
                         call("estimate_activity",row),"已记下。")
    assert _verified(p,ctx,result)
    assert calls==["sports"]
    assert result.structured_artifact.activity_log[0]["met"]==3.7
    assert result.structured_artifact.activity_log[0]["label"]=="互动球"
    # A later minute correction keeps the proxy without retaining the old estimate of duration.
    p=profile(raw_text="更正为六分钟。",weight_kg=60)
    again,_,_=run_live(p,_context(result),call("estimate_activity",dict(action="correct",quote=p.raw_text,
                        id=result.structured_artifact.activity_log[0]["id"], active_min=6)),"已更正。")
    assert _verified(p,_context(result),again)
    assert again.structured_artifact.activity_log[0]["active_min"] == 6 and calls==["sports"]


@pytest.mark.parametrize("answer",["已经记录到本周。","额外消耗约 1900 千卡。","总消耗约 141.8 千卡。"])
def test_readonly_receipt_cannot_be_presented_as_a_write_or_an_unrelated_number(answer):
    p=profile(weight_kg=60,raw_text="预估一下休闲羽毛球打三十分钟会消耗多少。")
    args=dict(action="estimate",activity_code="15030",active_min=30)
    result,_,_=run_live(p,_context(),call("estimate_activity",args),answer)
    assert "未写入" in result.chat_message and "141.8" in result.chat_message
    assert "173.2" in result.chat_message
    assert not getattr(result.structured_artifact,"activity_log",None)
    assert {row["id"] for row in result.structured_artifact.planning_audit["health_references"]} == {
        "activity-energy","met-15030"}


def test_natural_response_with_matching_estimate_is_not_replaced():
    p=profile(weight_kg=60,raw_text="预估一下。")
    args=dict(action="estimate",activity_code="15030",active_min=30)
    answer="若只是轻松对打，按上场半小时来估，额外消耗约 142 千卡。等场的时间不用算进去。"
    result,_,_=run_live(p,_context(),call("estimate_activity",args),answer)
    assert result.chat_message==answer


def _two_days():
    p = profile(raw_text="可以在户外散步，也可以用球拍打羽毛球。", weight_kg=60)
    context = _context(with_menu=True)
    constraints = dict(scene="any", equipment="any", intensity="any", allowed_resources=[
        dict(scene="court", equipment="racket"), dict(scene="outdoor", equipment="none")])
    args = dict(scope="partial_week", knee_injury=False, constraints=constraints, sessions=[
        dict(date=MONDAY, start_time="10:00", exercise="羽毛球", duration_min=30),
        dict(date=MONDAY, start_time="16:00", exercise="散步", duration_min=25),
        dict(date=TUESDAY, start_time="10:00", exercise="羽毛球", duration_min=30),
    ])
    plan, _, _ = run_live(p, context, call("commit_fitness_plan", args), "已核对。")
    assert _verified(p, context, plan), plan.chat_message
    return plan


def _scoped_change(previous, quote, original_time, replacement, *, weight=60):
    p = profile(raw_text=quote, weight_kg=weight)
    context = _context(previous, with_menu=True)
    target = dict(date=MONDAY, start_time=original_time)
    review = dict(action="revise", quote=quote, dates=[MONDAY], targets=[target])
    submission = dict(scope="scoped", sessions=[dict(date=MONDAY, **replacement)])
    updated, _, _ = run_live(p, context, call("review_published_activity", review),
                             call("commit_fitness_plan", submission), "完成。")
    return updated, p, context


@pytest.mark.parametrize("weight", [60, 65])
def test_partial_replacement_compares_only_comparable_days_and_preserves_other_sessions(weight):
    previous = _two_days()
    request = "只把周一早上的球换成散步半小时，其他不动。"
    replacement = dict(start_time="10:00", exercise="散步", duration_min=30)
    result, p, context = _scoped_change(previous, request, "10:00", replacement, weight=weight)
    before, after = previous.structured_artifact, result.structured_artifact
    assert _verified(p, context, result), result.chat_message
    assert after.planning_audit["changed_dates"] == [MONDAY]
    assert [s.label for s in after.exercise_sessions] == ["散步", "散步", "羽毛球"]
    assert [(s.date, s.start_time, s.end_time) for s in before.exercise_sessions] == [
        (s.date, s.start_time, s.end_time) for s in after.exercise_sessions]
    if weight == 60:
        assert after.daily_totals[TUESDAY] == before.daily_totals[TUESDAY]
        assert "减少约 100.9 千卡" in result.chat_message
    else:
        assert "额外消耗预计从" not in result.chat_message
    assert before.exercise_sessions[0].label == "羽毛球"


@pytest.mark.parametrize("exercise,start,minutes", [
    ("羽毛球", "10:30", 30), ("散步", "10:00", 30), ("羽毛球", "10:00", 20),
])
def test_completed_session_cannot_be_moved_replaced_or_resized_to_count_it_again(exercise, start, minutes):
    saved, _, _, _ = _record(ARGS, _two_days(), with_menu=True)
    request = "想改周一早上的那场训练。"
    result, _, _ = _scoped_change(saved, request, "10:00", dict(
        start_time=start, exercise=exercise, duration_min=minutes))
    assert "已有实绩" in result.chat_message and "更正活动记录" in result.chat_message
    assert not result.structured_artifact.exercise_sessions
    assert saved.structured_artifact.actual_totals == {MONDAY: 212.6}


def test_completed_session_does_not_prevent_other_changes_on_the_same_day():
    saved, _, _, _ = _record(ARGS, _two_days(), with_menu=True)
    request = "下午的步改成四点半去走，还是25分钟。"
    result, p, context = _scoped_change(saved, request, "16:00", dict(
        start_time="16:30", exercise="散步", duration_min=25))
    assert _verified(p, context, result), result.chat_message
    assert result.structured_artifact.actual_totals == {MONDAY: 212.6}
    assert result.structured_artifact.daily_totals == saved.structured_artifact.daily_totals
    assert result.structured_artifact.exercise_sessions[1].start_time == "16:30"
