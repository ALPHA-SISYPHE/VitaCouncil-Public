"""已声明的真实时间、场地、受伤与餐位锁不可被提交或冲突关闭绕开。"""
from __future__ import annotations

import pytest

from agents.live_fitness import execute_tool
from agents.registry import MockExpertRegistry
from core.conflict_identity import identify_meal_collision
from core.conflict_review import confirms_resolution
from core.schemas import BlackboardContext, HealthFlag, ScheduleSlot
from tests.test_live_fitness import MONDAY, TUESDAY, call, nutrition_context, profile, run_live
from tests.test_v3_activity_energy import _context, _verified
from tools.activity_reference import catalog
from tools.activity_timing import check_transitions, meal_conflicts, timing_for, timing_issues

COURT = dict(scene="court", equipment="racket", intensity="any")
HOME = dict(scene="home", equipment="none", intensity="any")
MIXED = dict(scene="any", equipment="any", intensity="any", allowed_resources=[
    dict(scene="home", equipment="none"), dict(scene="court", equipment="racket")])
PLAN = "commit_fitness_plan"
SLOTS = "check_available_slots"


def _entry(start="18:15", exercise="羽毛球", minutes=25, day=MONDAY):
    return dict(date=day, start_time=start, exercise=exercise, duration_min=minutes)


def _request(*entries, constraints=COURT, **args):
    return dict(scope="single" if len(entries)==1 else "partial_week", sessions=list(entries),
                constraints=constraints, knee_injury=False, **args)


def _fixed(start, end, *, day="Mon", date=None, tomorrow=None):
    return ScheduleSlot(day_of_week=day, start_time=start, end_time=end, date=date,
                        end_day_of_week=tomorrow, label="固定活动", is_fixed=True)


def test_actual_venue_controls_transit_but_unavailable_resources_cannot_be_substituted():
    p = profile(raw_text="在家或球馆都行，只有晚间这一段时间。", weight_kg=60,
                fixed_schedule=[_fixed("15:00", "18:00"), _fixed("19:00", "20:00")])
    b = _context()
    args = dict(dates=[MONDAY], duration_min=20, scene="court")
    slots = execute_tool(SLOTS, args, p, b)
    assert {k:v for k,v in slots["transitions"][0].items() if k.endswith("_min")} == {
        "before_min":15, "after_min":20}
    assert any(r["start_time"] == "18:15" and r["end_time"] == "18:40"
               for r in slots["days"][0]["available_windows"])
    for entry in (_entry("18:00"), _entry("18:20"), _entry("18:10")):
        assert "slot_fixed" in execute_tool(PLAN, _request(entry, constraints=MIXED), p, b)["detail_codes"]
    assert "exercise_resource" in execute_tool(PLAN, _request(_entry(), constraints=HOME), p, b)["detail_codes"]
    result, _, _ = run_live(p, b, call(PLAN, _request(_entry(), constraints=MIXED)), "已核对。")
    assert _verified(p,b,result)
    guide = result.structured_artifact.exercise_sessions[0].guide
    assert guide["before_min"] == 15 and guide["after_min"] == 20 and guide["source_code"] == "15030"
    assert "球拍" in guide["equipment"] and guide["fallback"] and guide["cue"]
    short = _request(_entry("18:05","轻柔拉伸",10),constraints=MIXED,
                     availability_windows=[dict(precision="minute",start_time="18:05",end_time="18:15")])
    home = execute_tool(PLAN, short, p, b)
    assert home["committed"] and home["sessions"][0]["guide"]["before_min"] == 0


def test_minute_precision_and_user_times_survive_query_commit_and_independent_replay():
    raw = "去场馆12分钟，换洗回家16分钟。"
    p, b, state = profile(raw_text=raw), _context(), {}
    rule = dict(source="user", scope="exercise", quote=raw, before_min=12, after_min=16)
    availability = [dict(precision="minute",start_time="18:07",end_time="19:22")]
    query = dict(dates=[MONDAY],duration_min=35,scene="court",transitions=[rule],availability_windows=availability)
    slots = execute_tool(SLOTS, query, p, b, state=state)
    assert slots["days"][0]["available_windows"] == [
        dict(start_time="18:20",end_time="19:06",max_duration_min=46,latest_start_time="18:30")]
    assert "quote" not in slots["transitions"][0]
    wrong = _request(_entry("18:15",minutes=35), constraints={**COURT,"transitions":[]},
                     availability_windows=availability)
    assert "删去" in execute_tool(PLAN,wrong,p,b,state=state)["error"]
    args = _request(_entry("18:20",minutes=35), availability_windows=availability)
    result, _, _ = run_live(p,b,call(SLOTS,query),call(PLAN,args),"核对完毕。")
    assert _verified(p,b,result)
    result.structured_artifact.exercise_sessions[0].guide["before_min"] = 0
    assert not _verified(p,b,result)
    with pytest.raises(ValueError):
        check_transitions([{**rule, "quote":"未经确认"}],[MONDAY],[p.raw_text])
    assert timing_for(check_transitions([rule,dict(source="estimate",scope="exercise",date=MONDAY,
                      before_min=20, after_min=15)],[MONDAY],[p.raw_text]), MONDAY,"exercise")["after_min"] == 15


def test_reserve_once_per_block_and_check_real_change_of_venue_even_if_entered_out_of_order():
    p,b = profile(), _context()
    together = _request(_entry("18:15",minutes=10),_entry("18:25",minutes=20))
    assert execute_tool(PLAN,together,p,b)["committed"]
    home = _entry("18:25","轻柔拉伸",10)
    for entries in [[home,_entry("18:15",minutes=10)],[_entry("18:15",minutes=10),home]]:
        result = execute_tool(PLAN,_request(*entries,constraints=MIXED),p,b)
        assert "换场" in result["issues"][0]["reasons"][0]
    spaced = _request(_entry("18:15",minutes=10),_entry("18:45","轻柔拉伸",10),constraints=MIXED)
    assert execute_tool(PLAN,spaced,p,b)["committed"]


def test_precise_window_cannot_steal_sleep_or_ignore_previous_evening_or_next_morning():
    p=profile(plan_days=1, fixed_schedule=[_fixed("22:00","23:55",day="Sun"),
                                           _fixed("00:00","01:30",day="Tue")])
    for start in ("00:00","23:40"):
        res = execute_tool(PLAN,_request(_entry(start,minutes=10)),p,_context())
        assert "slot_fixed" in res["detail_codes"], res
    p=profile(sleep_window="22:30-06:30")
    for start in ("06:30","20:30"):
        res = execute_tool(PLAN,_request(_entry(start,minutes=10)),p,_context())
        assert set(res["detail_codes"]) & {"slot_sleep","slot_bedtime"}


def test_mixed_period_rotation_preserves_short_home_windows_and_is_replayable():
    p,b=profile(plan_days=90),_context()
    args = dict(scope="period",constraints=MIXED,knee_injury=False, availability_windows=[
        dict(weekdays=["Mon"],start_time="17:30",end_time="18:00"),
        dict(weekdays=["Tue"],start_time="17:30",end_time="19:00")],
        rotation=[dict(weekdays=[day],steps=[dict(exercise=name,duration_min=20)])
                  for day, name in (("Mon","轻柔拉伸"),("Tue","羽毛球"))])
    result,_,_=run_live(p,b,call(PLAN,args),"核对完成。")
    assert _verified(p,b,result)
    rows = result.structured_artifact.exercise_sessions
    assert len(rows)==26
    assert all(r.start_time == ("17:30" if r.day_of_week=="Mon" else "17:45") for r in rows)


def test_custom_interest_has_grounded_name_source_and_real_equipment_and_is_not_shared():
    raw="周一想跟同伴打匹克球，有球拍和场地。"
    p,b=profile(raw_text=raw,weight_kg=60),_context()
    extra=dict(name="匹克球",activity_code="15695",scene="court",equipment="racket",
               assumption="用休闲网球对练类比，场地更小，跑动可能较少。")
    options={**COURT,"custom_activities":[extra]}
    args=_request(_entry(exercise="匹克球"), constraints=options)
    result,_,_=run_live(p,b,call(PLAN,args),"已处理。")
    assert _verified(p,b,result)
    row,=result.structured_artifact.exercise_sessions
    assert row.label=="匹克球" and "类比" in row.guide["assumption"]
    assert row.guide["met"]==catalog()["15695"]["met"]
    assert row.guide["source_url"]=="https://pacompendium.com/sports/"
    normal=execute_tool("lookup_exercises",{**COURT,"knee_injury":False},profile(),b)
    assert not any(r["name"]=="匹克球" for r in normal["exercises"])
    for changes in ({"activity_code":"19999"},{"name":"另一个项目"},{"equipment":"none"}):
        bad=_request(_entry(exercise="匹克球"),constraints={**COURT,"custom_activities":[{**extra,**changes}]})
        assert execute_tool(PLAN,bad,p,b)["status"]=="tool_error"
    assert execute_tool(PLAN,args,profile(),b)["status"]=="tool_error"


def test_avoid_impact_excluded_movements_and_silent_knee_override():
    b=_context()
    params={**HOME,"knee_injury":False,"quiet":True,"exclude":["坐姿踏步"]}
    names={item["name"] for item in execute_tool("lookup_exercises",params,profile(),b)["exercises"]}
    assert "轻柔拉伸" in names and not names.intersection({"坐姿踏步","高抬腿","开合跳","波比跳","深蹲跳"})
    p=profile(health_flags=[HealthFlag.KNEE_INJURY])
    options=execute_tool("lookup_exercises",{**COURT,"knee_injury":False},p,b)
    assert "羽毛球" in options["blocked_by_current_knee_injury"] and options["count"]==0
    assert "exercise_restricted" in execute_tool(PLAN,_request(_entry()),p,b)["detail_codes"]


@pytest.mark.parametrize("age",[17,62])
def test_schedules_outside_reference_age_do_not_report_unverified_calories_or_zero(age):
    result=execute_tool(PLAN,_request(_entry()),profile(weight_kg=60,age=age),_context())
    assert result["sessions"][0]["exercise_kcal"] is None
    assert result["period_exercise_kcal"] is None and result["weekly_exercise_kcal"] is None


@pytest.mark.parametrize("subject,state,allowed",[("self","review",False),("self","active",False),
                                                  ("self","today",False),("family","active",True)])
def test_unresolved_injury_blocks_new_plan_only_for_the_affected_person(subject,state,allowed):
    p,b=profile(),_context()
    b.memory_hints["personal_context"]=[dict(subject=subject,state=state,kind="injury",quote="踝部还没好")]
    result=execute_tool(PLAN,_request(_entry()),p,b)
    assert bool(result.get("committed"))==allowed
    if not allowed:
        assert "还疼" in result["error"]


def _conflict(**props):
    p=profile(raw_text="核对一下午饭来得及吗？",fixed_schedule=[
        _fixed("11:00","11:55"), _fixed("13:00","14:00")])
    menu=MockExpertRegistry().invoke("nutritionist",p,BlackboardContext())
    meal=menu.structured_artifact.daily_plans[MONDAY].meals[1]
    meal.scene="canteen"
    meal.meal_slot="lunch"
    for key, value in props.items():
        setattr(meal,key,value)
    b=nutrition_context(menu)
    b.memory_hints["expert_thread"]=True
    result,_,_=run_live(p,b,"来得及。")
    signal,=result.conflicts
    identity=identify_meal_collision(signal,menu,{e.evidence_id:e for e in result.evidences},p)
    assert identity and identity.meal==(MONDAY,1) and identity.fixed_index==0
    assert "还差 10 分钟" in result.chat_message and "来得及" not in result.chat_message
    assert not result.structured_artifact.exercise_sessions
    return p,menu,signal,identity


def _move(menu,start,end):
    after=menu.model_copy(deep=True)
    meal=after.structured_artifact.daily_plans[MONDAY].meals[1]
    meal.start_time=start
    meal.end_time=end
    return after


def test_account_for_both_ends_of_meal_and_recheck_old_new_and_newly_introduced_gap():
    p,before,signal,identity=_conflict()
    assert signal.timing_issue == dict(direction="before",needed_min=15,gap_min=5,short_min=10)
    assert not confirms_resolution(signal,before,before,p,identity)
    for start,end,ok in (("12:09","12:39",False),("12:10","12:40",True),("12:20","12:50",True),
                         ("12:21","12:51",False),("12:45","13:15",False)):
        assert confirms_resolution(signal,before,_move(before,start,end),p,identity) is ok
    assert not confirms_resolution(signal,before,_move(before,"12:10","12:40"),profile(),identity)


@pytest.mark.parametrize("props",[{"locked":True},{"recorded":True},{"actual_cost_rmb":0.0}])
def test_locked_or_paid_meals_cannot_be_silently_moved_or_marked_resolved(props):
    p,before,signal,identity=_conflict(**props)
    assert signal.locked_meal is True and "保留已约定" in signal.suggested_resolution
    assert not confirms_resolution(signal,before,_move(before,"12:15","12:45"),p,identity)


def test_meal_transit_crosses_midnight_and_respects_absolute_date():
    p=profile(fixed_schedule=[_fixed("23:00","23:55",day="Sun",date="2026-12-13"),
                              _fixed("23:10","00:03",day="Sun",tomorrow="Mon"),
                              _fixed("00:03","01:30",day="Tue")])
    meal={"start_time":"00:05","end_time":"00:35"}
    rule={"source":"estimate","before_min":15,"after_min":10}
    assert meal_conflicts(p,MONDAY,meal)==[]
    assert meal_conflicts(p,MONDAY,meal,rule)==[0,1]
    assert meal_conflicts(p,"2026-12-21",meal,rule)==[1]
    assert timing_issues(p,MONDAY,meal,rule)[1]["short_min"]==13
    late={"start_time":"23:15","end_time":"23:58"}
    assert timing_issues(p,MONDAY,late,rule)[2]==dict(direction="after",needed_min=10,gap_min=5,short_min=5)
    assert meal_conflicts(p,TUESDAY,late,rule)==[]
    assert not meal_conflicts(p,MONDAY,{**meal,"meal_kind":"skipped"},rule)
    with pytest.raises(ValueError):
        meal_conflicts(p,MONDAY,meal,{**rule,"after_min":-1})


def test_model_cannot_publish_after_unresolved_injury_and_answer_preserves_reassessment_question():
    p,b=profile(raw_text="我想再打球。"),_context()
    b.memory_hints["personal_context"]=[dict(kind="injury",subject="self",state="review",quote="上次脚踝还疼。")]
    result,_,_=run_live(p,b,call(PLAN,_request(_entry())),"今天能打球，已排入。")
    assert not result.structured_artifact.exercise_sessions
    assert "还疼或受限吗" in result.chat_message and "已排入" not in result.chat_message
    ref, = result.structured_artifact.planning_audit["health_references"]
    assert ref["url"]=="https://www.nhs.uk/conditions/sprains-and-strains/" and ref["status"]=="catalog"
    rest,_,_=run_live(profile(raw_text="我只是想调整作息。"),b,"试着固定早晨起床时间。")
    assert "起床时间" in rest.chat_message and "还疼" not in rest.chat_message
    assert "health_references" not in rest.structured_artifact.planning_audit


def test_action_verification_is_bound_to_injury_receipt_and_commit_facts_not_progress_text():
    from core.action_review import ActionReplay

    p,b=profile(),_context()
    b.memory_hints.update(team_assignment={"message":"提示一"},personal_context=[],
                          conversation_history=[{"role":"assistant","content":"答复"}])
    result,_,_=run_live(p,b,call(PLAN,_request(_entry())),"完成。")
    checked=ActionReplay(p,b.latest_artifacts,result.model_copy(deep=True),("ok",),b)
    b.memory_hints["team_assignment"]["message"]="提示二"
    b.memory_hints["conversation_history"][0]["content"]="界面摘要"
    b.memory_hints["personal_context"].append(dict(kind="meal",subject="self",state="active"))
    assert checked.matches(p,b,result,("ok",))
    for field,value in (
        ("calendar_today",TUESDAY),
        ("personal_context",[dict(subject="self",kind="injury",state="review",quote="近况待确认")]),
        ("previous_published_turn",{"exercise_reassessment_required":True}),
        ("follow_up_activity_basis",{"artifact_id":"不同版本"}),
        ("conversation_history",[{"role":"user","content":"更新限制"}]),
    ):
        altered=b.model_copy(deep=True)
        altered.memory_hints[field]=value
        assert not checked.matches(p,altered,result,("ok",))
    b.memory_hints["personal_context"].append(dict(kind="injury",subject="self",state="today",quote="当天有伤"))
    assert not checked.matches(p,b,result,("ok",))


def test_same_day_combined_payment_protects_paid_positions_and_allows_unrelated_time_revision():
    p=profile(raw_text="早午两餐已经一起付过了。",fixed_schedule=[_fixed("15:30","18:55")])
    menu=MockExpertRegistry().invoke("nutritionist",p,BlackboardContext())
    day=menu.structured_artifact.daily_plans[MONDAY]
    for m,slot in zip(day.meals,("breakfast","lunch","dinner")):
        m.meal_slot=slot
        m.scene="canteen"
    for m in day.meals[:2]:
        m.meal_kind="external"
        m.cost_rmb=None
    day.payment_groups=[dict(date=MONDAY,meal_slots=["breakfast","lunch"],amount_rmb=30.)]
    b=nutrition_context(menu)
    b.memory_hints.update(interactive_schedule=True)
    report,_,_=run_live(p,b,"核对餐时。")
    c,=report.conflicts
    identity=identify_meal_collision(c,menu,{e.evidence_id:e for e in report.evidences},p)
    assert identity and identity.meal_index==2
    revised=menu.model_copy(deep=True)
    dinner=revised.structured_artifact.daily_plans[MONDAY].meals[2]
    dinner.start_time,dinner.end_time="19:10","19:40"
    assert confirms_resolution(c,menu,revised,p,identity)
    change=revised.model_copy(deep=True)
    change.structured_artifact.daily_plans[MONDAY].payment_groups[0]["amount_rmb"]=10
    assert not confirms_resolution(c,menu,change,p,identity)
    change=revised.model_copy(deep=True)
    change.structured_artifact.daily_plans[MONDAY].meals[0].start_time="07:20"
    assert not confirms_resolution(c,menu,change,p,identity)


def test_homeroom_change_is_reserved_at_fixed_edges_but_can_be_overridden_with_explicit_timing():
    raw="人在家，线上会后直接开始，不需要换场。"
    p,b=profile(raw_text=raw,fixed_schedule=[_fixed("17:30","18:00")]),_context()
    entry=_entry("18:00","墙面俯卧撑",5)
    assert "slot_fixed" in execute_tool(PLAN,_request(entry,constraints=HOME),p,b)["detail_codes"]
    params={**HOME,"transitions":[dict(scope="exercise",source="user",before_min=0,after_min=0,quote=raw)]}
    assert execute_tool(PLAN,_request(entry,constraints=params),p,b)["committed"]
    assert execute_tool(PLAN,_request(entry,constraints=HOME),p,BlackboardContext())["committed"]


def test_interactive_team_revises_only_meal_without_actual_overlap_then_rechecks_original_training(monkeypatch):
    """真实图逐轮重新调用两位专家，测试传输仅读取实际冲突 ID。"""
    import socket

    from tests.test_team_continuity import DAYS, FIRST, _command, _payload, _trace, _week
    from tests.test_v2_team_delivery import FOOD, MOVE
    from tests.test_v3_team import Team

    def deny(*a, **kw):
        raise AssertionError("离线验证禁止联网")

    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)

    class Case(Team):
        def complete(self, messages, *, timeout):
            prompt = messages[0]["content"]
            if not prompt.startswith(("只读用户原话", "你是健康专家团")):
                names = {t["name"] for t in _payload(messages, "你可以直接自然回答")}
                if ("apply_scoped_meal_revision" in names and
                        not any(m["content"].startswith("工具执行结果") for m in messages)):
                    active = _payload(messages, "协作上下文")["active_conflicts"]
                    if active:
                        c, = active
                        self.nutrition = [_command(
                            "apply_scoped_meal_revision", date=DAYS[0], meal_index=2,
                            conflict_ids=[c["conflict_id"]], expected_start_time="18:30", expected_end_time="19:00",
                            new_start_time="18:40", new_end_time="19:10", reason="留足会后备餐时间"), "调整了当晚餐时。"]
            return super().complete(messages, timeout=timeout)

    client = Case()
    raw = FIRST+"晚餐还得留备餐时间，也想在下午做一次居家拉伸。"
    client.scope(raw, (FOOD, MOVE), coupled=True)
    client.nutrition = [_week(raw), "餐单已核算。"]
    client.fitness = [_command(PLAN, **_request(_entry("15:00", "轻柔拉伸", 10, DAYS[0]), constraints=HOME)), "下午已安排。"]
    service = client.service()
    p = profile(raw_text=raw, plan_start_date=DAYS[0], weight_kg=60,
                fixed_schedule=[_fixed("17:00", "18:25", day="Wed", date=DAYS[0])])
    trace = _trace(service, service.start_chat(p))
    assert [a.expert_id for a in trace.artifacts] == [FOOD, MOVE, FOOD, MOVE]
    signal, = trace.conflicts
    assert signal.status == "RESOLVED" and signal.timing_issue == {
        "direction": "before", "gap_min": 5, "needed_min": 15, "short_min": 10}
    assert "备餐" in trace.artifacts[1].chat_message
    before = trace.artifacts[0].structured_artifact
    after = trace.artifacts[2].structured_artifact
    assert [(d, i) for d in DAYS for i in range(3)
            if before.daily_plans[d].meals[i] != after.daily_plans[d].meals[i]] == [(DAYS[0],2)]
    assert before.daily_plans[DAYS[0]].total_cost_rmb == after.daily_plans[DAYS[0]].total_cost_rmb
    assert trace.final_plan.meal_plan.daily_plans[DAYS[0]].meals[2].start_time == "18:40"
    assert trace.final_plan.exercise_and_schedule.exercise_sessions == trace.artifacts[1].structured_artifact.exercise_sessions
    assert not trace.final_plan.unresolved_conflicts
