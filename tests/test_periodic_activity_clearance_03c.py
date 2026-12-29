"""用独立时段和正式模型结构检查同日周期占用与只读续问。"""
from copy import deepcopy
from datetime import date, timedelta

import pytest

from core.profile_extract import (
    _periodic_request, _validated, extract_entry_profile, periodic_activity_clearance, verify_entry_provenance,
)
from core.schemas import EvidenceItem, ExpertResult, FitnessArtifact, JudgmentNode, UserHealthProfile
from core.session import FollowUpContext, SessionStore
from tests.test_profile_extraction import Client, default_manager, proposal, response
from tests.test_v31_relative_schedule import read


TODAY = date(2028, 12, 29)
DAY = "2029-01-01"
DUTY = "我下周一上午八点十分到十一点五十五，每小时的头一刻钟和最后五分钟都走不开"
GOAL = "帮我插两次各六分钟的活动"
RAW = DUTY + "。" + GOAL + "，只能坐着。"
ROW = dict(start_time="08:10", end_time="11:55", label="走不开", is_fixed=True,
           repeat=dict(every_minutes=60, busy_minutes=15, last_minutes=5))
OCCUPIED = [["08:10", "08:15"], ["08:55", "09:00"], ["09:00", "09:15"], ["09:55", "10:00"],
            ["10:00", "10:15"], ["10:55", "11:00"], ["11:00", "11:15"]]
ACTIVITY = [["08:20", "08:26"], ["09:40", "09:46"]]
FOLLOW = "这两段都能用，1月1日08:20到08:26、09:40到09:46，都可以。能说说如何做吗？"
ROLE = dict(roles=["fitness_schedule"], primary="fitness_schedule", coupled=False, safety="screened",
            ask_only=False)


@pytest.mark.parametrize("token,iso,weekday", [
    ("今天", "2028-12-29", "Fri"), ("明日", "2028-12-30", "Sat"), ("后天", "2028-12-31", "Sun"),
    ("星期一", DAY, "Mon"), ("周五", "2028-12-29", "Fri"), ("这周六", "2028-12-30", "Sat"),
    ("本周日", "2028-12-31", "Sun"), ("下个礼拜一", DAY, "Mon"), ("下下周一", "2029-01-08", "Mon"),
    ("2029年1月1日", DAY, "Mon"), ("2029-01-01", DAY, "Mon"), ("2029/1/1", DAY, "Mon"),
])
def test_partial_hour_edges_and_calendar_binding(token, iso, weekday):
    raw = RAW.replace("下周一", token)
    schedule = _validated("fixed_schedule", [ROW], raw, raw, schedule_today=TODAY)
    assert [[slot["start_time"], slot["end_time"]] for slot in schedule] == OCCUPIED
    assert all((slot["date"], slot["day_of_week"]) == (iso, weekday) for slot in schedule)
    _, goal_date, count, duration = _periodic_request(raw, TODAY)
    assert (goal_date.isoformat(), count, duration) == (iso, 2, 6)


@pytest.mark.parametrize("token", [
    "本周一", "周末", "每周一", "上周一", "明后天", "昨天", "明天或后天", "周五和周日", "2029-02-29",
    "2028-12-28", "下周二2029-01-01", "2029年13月1日",
])
def test_no_guessing_the_date(token):
    raw = RAW.replace("下周一", token)
    with pytest.raises(ValueError):
        _periodic_request(raw, TODAY)


@pytest.mark.parametrize("rule,params,expected", [
    ("每小时的最后五分钟走不开", (0, 5), OCCUPIED[1::2]),
    ("每小时的前十五分钟走不开", (15, 0), OCCUPIED[::2]),
    ("每小时的头一刻钟和最后五分钟走不开", (15, 5), OCCUPIED),
])
def test_head_and_tail_do_not_overlap_or_expand_past_the_user_boundary(rule, params, expected):
    raw = DUTY.split("，")[0] + "，" + rule
    value = dict(ROW, repeat=dict(every_minutes=60, busy_minutes=params[0], last_minutes=params[1]))
    rows = _validated("fixed_schedule", [value], raw, raw, schedule_today=TODAY)
    assert [[r["start_time"], r["end_time"]] for r in rows] == expected
    assert _validated("fixed_schedule", rows, raw, raw, schedule_today=TODAY) == rows
    with pytest.raises(ValueError):
        _validated("fixed_schedule", [dict(value, repeat=dict(value["repeat"], last_minutes=3))],
                   raw, raw, schedule_today=TODAY)


@pytest.mark.parametrize("change", [
    ("我", "同事"), ("我", "我们"), ("我", "我同事"), ("我", "替我"), ("走不开", "并非走不开"),
    ("最后五分钟", "后五分钟"), ("最后五分钟", "最后四十五分钟"), ("头一刻钟", "开头几分钟"),
    ("两次", "两三次"), ("各六分钟", "各六分钟左右"), ("两次各", "两次"), ("下周一", "每周一"),
    ("八点十分", "八点几分"), ("八点十分", "八点十分钟"), ("十一点五十五", "八点十五"),
    ("只能坐着", "有时也要记录读数"), ("只能坐着", "我另有会议"), ("只能坐着", "还要值班"),
    ("只能坐着", "全程不能活动"), ("只能坐着", "整段时间都要接电话"), ("只能坐着", "中间需要暂停"),
    ("只能坐着", "每小时都要再留五分钟"), ("只能坐着", "间隔至少二十分钟"), ("只能坐着", "提前五分钟准备"),
    ("只能坐着", "09:42到09:58开会"), ("只能坐着", "1月2日还要做"), ("只能坐着", "同事说要这样排"),
])
def test_scope_must_not_omit_another_occupation_or_change(change):
    with pytest.raises(ValueError):
        _periodic_request(RAW.replace(*change), TODAY)


def _candidate():
    wrong = dict(ROW, repeat=dict(ROW["repeat"], busy_minutes=10))
    state, _ = read(RAW, [proposal("team_scope", ROLE, RAW), proposal("goals", [GOAL], GOAL),
                          proposal("fixed_schedule", [wrong], DUTY)], [], today=TODAY)
    assert state.entry_profile["schedule_review_pending"]
    assert verify_entry_provenance(state.profile)["accepted_paths"] == ["goals"]
    evidence = EvidenceItem(evidence_id="tool", source_type="TOOL_CALC",
                            source_ref="agents.live_fitness.commit_fitness_plan", created_by="fitness_schedule",
                            verification_status="VERIFIED", snippet="经确认的活动表")
    judgment = JudgmentNode(node_id="node", owner="fitness_schedule", topic="活动", claim="两个时段",
                            artifact_version=1, evidence_ids=["tool"], status="ADOPTED")
    state.evidences.append(evidence)
    state.judgments.append(judgment)
    slots = [dict(date=DAY, day_of_week="Mon", start_time=a, end_time=b, is_fixed=False, label="安静活动")
             for a, b in ACTIVITY]
    activity = [dict(slot, exercise_kcal=None, guide=dict(before_min=1, after_min=2)) for slot in slots]
    windows = [dict(date=DAY, start_time=a, end_time=b, precision="minute")
               for a, b in [("08:15", "08:55"), ("09:15", "09:55")]]
    audit = dict(mode="model_tool_loop", selected_dates=[DAY], scope="partial_week", availability_windows=windows)
    totals = {(TODAY + timedelta(days=i)).isoformat(): dict(estimated_exercise_kcal_per_day=None,
              total_tdee_kcal=None, sleep_hours_per_day=None, sleep_guard_passed=None) for i in range(7)}
    plan = FitnessArtifact(weekly_schedule_slots=slots, exercise_sessions=activity, daily_totals=totals,
                           planning_audit=audit)
    result = ExpertResult(expert_id="fitness_schedule", artifact_id="coach", artifact_version=1,
                          chat_message="周一（1月1日）建议 08:20–08:26 和 09:40–09:46。",
                          structured_artifact=plan, evidences=[evidence], judgments=[judgment])
    state.artifacts.append(result)
    state.artifact_support["coach"] = ("tool",)
    return state, result


def test_proof_only_attests_to_the_intersection_and_does_not_write_schedule_or_clear_pending_itself():
    state, result = _candidate()
    before = state.profile.model_dump()
    assert periodic_activity_clearance(state, result) == dict(
        date=DAY, outer=["08:10", "11:55"], occupied=OCCUPIED, windows=[["08:15", "08:55"], ["09:15", "09:55"]],
        activities=ACTIVITY, minutes_each=6, artifact_id="coach", artifact_version=1,
        evidence_id="tool", goal_evidence_id="ev_entry_profile_goals")
    assert state.entry_profile["schedule_review_pending"] and state.profile.model_dump() == before
    assert not state.profile.fixed_schedule


@pytest.mark.parametrize("target,change", [
    ("scope", dict(ask_only=True)), ("scope", dict(safety="required")), ("scope", dict(safety="unknown")),
    ("scope", dict(coupled=True)), ("scope", dict(roles=["fitness_schedule", "nutritionist"])),
    ("entry", dict(clinical_review=True)), ("entry", dict(group_reply=True)), ("entry", dict(hold_activity=True)),
    ("entry", dict(pending_fields=["plan_window"])), ("entry", dict(schedule_review_pending=False)),
    ("entry", dict(invalid_scope=True)), ("entry", dict(coordinator=False)), ("entry", dict(unclear_change=True)),
    ("state", "self_immediate_alert"), ("state", "eval_mode"), ("state", "immediate_alerts"),
    ("state", "conflicts"), ("state", "quarantined_claims"), ("state", "pending_conditions"),
    ("state", "invalidated_artifacts"), ("state", "follow_up"), ("state", "condition_changes"),
    ("profile", "medications"), ("profile", "health_flags"), ("profile", "fixed_schedule"),
    ("profile", "labs"), ("profile", "plan_start_date"),
    ("evidence", "DISPUTED"), ("evidence", "PENDING"), ("evidence", "missing"), ("evidence", "source"),
    ("evidence", "goals"), ("evidence", "unverified"), ("evidence", "unknown_support"),
    ("evidence", "version"), ("evidence", "quote"), ("evidence", "wrong_expert"), ("evidence", "duplicate"),
    ("window", dict(date="2029-01-02")), ("window", dict(weekdays=["Mon"])),
    ("window", dict(start_time="08:14")), ("window", dict(end_time="08:56")),
    ("window", dict(start_time="08:20")), ("window", dict(end_time="08:27")),
    ("window", dict(start_time="08:00")), ("window", dict(end_time="12:30")),
    ("window", dict(precision="hour")), ("window", dict(start_time="8:15")),
    ("session", dict(start_time="08:19")), ("session", dict(end_time="08:25")),
    ("session", dict(date="2029-01-02")), ("session", dict(day_of_week="Tue")),
    ("session", dict(end_day_of_week="Tue")), ("session", dict(is_fixed=True)),
    ("guide", dict(before_min=6)), ("guide", dict(after_min=30)), ("guide", dict(before_min=-1)),
    ("guide", dict(after_min=True)), ("guide", dict(after_min=2.0)),
    ("audit", dict(mode="offline")), ("audit", dict(selected_dates=[DAY, "2029-01-02"])),
    ("audit", dict(scope="no_plan")), ("audit", dict(availability_windows=[])),
    ("audit", dict(reason="consultation")), ("audit", dict(turn_outcome="failed")),
    ("reply", "下周二 08:20到08:26 和 09:40到09:46。"), ("reply", "1月2日安排。"),
    ("reply", "08:21到08:27 和 09:40到09:46。"), ("reply", "08:20到08:26。"),
    ("reply", "08:20、08:26、09:40、09:46。"), ("reply", "08:20到08:26，09:40到09:46，10:00开始。"),
    ("plan", "extra"), ("plan", "missing"), ("plan", "mismatch"), ("plan", "overlap"), ("plan", "outside"),
])
def test_artifact_or_review_mismatch_cannot_remove_the_pending_flag(target, change):
    state, result = _candidate()
    plan = result.structured_artifact
    audit = plan.planning_audit
    if target == "scope":
        state.entry_profile["team_scope"].update(change)
    elif target == "entry":
        state.entry_profile.update(change)
    elif target == "state":
        setattr(state, change, True)
    elif target == "profile":
        setattr(state.profile, change, "2029-01-02" if change == "plan_start_date" else ["condition"])
    elif target == "evidence":
        if change in ("DISPUTED", "PENDING"):
            state.judgments[0].status = change
        elif change == "missing":
            state.artifact_support.clear()
        elif change == "source":
            result.evidences[0].source_ref = "not-a-tool"
        elif change == "goals":
            state.evidences = [state.evidences[-1]]
        elif change == "unverified":
            state.evidences[-1].verification_status = "PENDING"
        elif change == "unknown_support":
            state.artifact_support["coach"] += ("unknown",)
        elif change == "version":
            state.judgments[0].artifact_version += 1
        elif change == "quote":
            state.profile.entry_evidence["ev_entry_profile_goals"]["quote"] = "不相关"
        elif change == "wrong_expert":
            state.judgments[0].owner = "nutritionist"
        elif change == "duplicate":
            state.artifacts.append(result)
    elif target == "window":
        audit["availability_windows"][0].update(change)
    elif target == "session":
        for key, value in change.items():
            setattr(plan.exercise_sessions[0], key, value)
            setattr(plan.weekly_schedule_slots[0], key, value)
    elif target == "guide":
        plan.exercise_sessions[0].guide.update(change)
    elif target == "audit":
        audit.update(change)
    elif target == "reply":
        result.chat_message = change
    elif target == "plan":
        if change == "extra":
            plan.weekly_schedule_slots.append(deepcopy(plan.weekly_schedule_slots[0]))
        elif change == "missing":
            plan.exercise_sessions.pop()
        elif change == "mismatch":
            plan.weekly_schedule_slots[0].start_time = "08:21"
        elif change == "overlap":
            for rows in (plan.weekly_schedule_slots, plan.exercise_sessions):
                rows[1] = deepcopy(rows[0])
            result.chat_message = "已核对。"
        elif change == "outside":
            audit["availability_windows"].append(dict(date=DAY, start_time="11:56", end_time="11:58"))
    assert periodic_activity_clearance(state, result) is None


def _follow(raw=FOLLOW, previous=RAW, windows=ACTIVITY, score=1., scope=None, quote=None,
            anchor=TODAY.isoformat(), now=TODAY, extra=()):
    state = SessionStore().create(UserHealthProfile(raw_text=raw), mode="dynamic", use_memory=False, today=now)
    state.entry_profile.update(coordinator=True, interactive=True, schedule_review_pending=True)
    if anchor:
        state.entry_profile["pending_schedule_anchor"] = anchor
    state.follow_up = FollowUpContext("prior", (dict(role="user", content=previous),), {})
    facts = [proposal("team_scope", ROLE | dict(ask_only=True) | (scope or {}), raw)]
    if windows is not None:
        facts.append(proposal("available_window", windows, quote or raw, score))
    client = Client(response([*facts, *extra]), response([]))
    assert extract_entry_profile(state.profile_manager, model_manager=default_manager(client), state=state,
                                 resolve_team=True, review_schedule=True, resolve_calendar=True)
    assert not state.profile.fixed_schedule and not state.artifacts and not state.artifact_support
    assert "available_window" not in state.profile.model_dump()
    return state


@pytest.mark.parametrize("day", ["1月1日", "01月01号", "2029年1月1日", "下周一", "周一"])
def test_new_confirmed_windows_allow_only_this_consultation(day):
    state = _follow(FOLLOW.replace("1月1日", day))
    assert not state.entry_profile.get("schedule_review_pending")
    assert state.entry_profile["periodic_windows_confirmed"] == dict(
        date=DAY, windows=ACTIVITY, minutes_each=6, ask_only=True)
    assert state.entry_profile["team_scope"]["ask_only"] is True
    assert state.entry_profile["accepted"] == [] and not state.evidences


def test_relative_day_stays_anchored_to_the_original_turn_at_midnight():
    now = TODAY + timedelta(days=1)
    previous = RAW.replace("下周一", "明天")
    state = _follow(FOLLOW.replace("1月1日", "今天"), previous=previous, now=now)
    assert state.entry_profile["periodic_windows_confirmed"]["date"] == now.isoformat()
    state = _follow(FOLLOW.replace("1月1日", "明天"), previous=previous, now=now)
    assert state.entry_profile["schedule_review_pending"]


@pytest.mark.parametrize("updates", [
    dict(windows=None), dict(windows=ACTIVITY[0]), dict(windows=ACTIVITY[1:]), dict(windows=ACTIVITY[::-1]),
    dict(score=.89), dict(anchor=None), dict(anchor="invalid"), dict(anchor="2029-01-09"),
    dict(scope=dict(ask_only=False)), dict(scope=dict(coupled=True)), dict(scope=dict(safety="unknown")),
    dict(scope=dict(roles=["nutritionist"], primary="nutritionist")), dict(quote="都可以"),
    dict(extra=[proposal("available_window", ACTIVITY, FOLLOW)]),
    dict(extra=[proposal("fixed_schedule", [], FOLLOW)]), dict(extra=[proposal("change_scope", {}, FOLLOW)]),
    dict(previous=RAW.replace("两次", "三次")), dict(previous=RAW.replace("六分钟", "八分钟")),
    dict(previous=RAW.replace("下周一", "下周二")), dict(previous=RAW + "另外要开会。"),
    dict(raw=FOLLOW.replace("1月1日", "")), dict(raw=FOLLOW.replace("1月1日", "1月2日")),
    dict(raw=FOLLOW.replace("1月1日", "2028年1月1日")), dict(raw=FOLLOW.replace("1月1日", "上周一")),
    dict(raw=FOLLOW.replace("1月1日", "1月1日或1月2日")), dict(raw=FOLLOW.replace("两段", "三段")),
    dict(raw=FOLLOW.replace("都可以", "不可以")), dict(raw=FOLLOW.replace("都可以", "都可以吗")),
    dict(raw=FOLLOW.replace("都可以", "第一段可以")), dict(raw=FOLLOW.replace("都可以", "如果都可以")),
    dict(raw=FOLLOW.replace("都可以", "应该都可以")), dict(raw=FOLLOW.replace("都可以", "都可以，但得开会")),
    dict(raw=FOLLOW.replace("都可以", "我同事都可以")), dict(raw=FOLLOW.replace("能用", "不能用")),
    dict(raw=FOLLOW + "另外要开会。"), dict(raw=FOLLOW + "明天也行。"), dict(raw=FOLLOW + "10:20要忙。"),
    dict(raw=FOLLOW.replace("08:26", "08:27"), windows=[["08:20", "08:27"], ACTIVITY[1]]),
    dict(raw=FOLLOW.replace("08:20到08:26", "08:10到08:16"), windows=[["08:10", "08:16"], ACTIVITY[1]]),
    dict(raw=FOLLOW.replace("08:20到08:26", "07:20到07:26"), windows=[["07:20", "07:26"], ACTIVITY[1]]),
    dict(raw=FOLLOW.replace("09:40到09:46", "08:24到08:30"), windows=[ACTIVITY[0], ["08:24", "08:30"]]),
    dict(raw=FOLLOW.replace("09:40到09:46", "09:50到09:56"), windows=[ACTIVITY[0], ["09:50", "09:56"]]),
])
def test_uncertain_confirmation_fails_closed(updates):
    state = _follow(**updates)
    assert state.entry_profile.get("schedule_review_pending")
    assert "periodic_windows_confirmed" not in state.entry_profile


@pytest.mark.parametrize("valid", [True, False])
def test_service_requires_the_whole_coach_window_and_only_answers_the_follow_up(valid):
    """只替换远端传输，使用实际排程工具、会话继承、审核和交付。"""
    import json

    from core.model_client import ChatCompletion, ModelCallManager
    from core.service import EngineService, InlineRunner

    class Transport:
        model = "offline-periodic-service"
        follow = False
        submitted = False

        def complete(self, messages, *, timeout):
            system = messages[0]["content"]
            if "只更正 fixed_schedule" in system:
                reply = dict(facts=[])
            elif "本次一并完成接待" in system or system.startswith("只读用户原话"):
                if self.follow:
                    facts = [proposal("team_scope", ROLE | dict(ask_only=True), FOLLOW),
                             proposal("available_window", ACTIVITY, FOLLOW)]
                else:
                    wrong = dict(ROW, repeat=dict(ROW["repeat"], busy_minutes=10))
                    facts = [proposal("team_scope", ROLE, RAW), proposal("goals", [GOAL], GOAL),
                             proposal("constraints", ["只能坐着"], "只能坐着"),
                             proposal("fixed_schedule", [wrong], DUTY)]
                reply = dict(facts=facts, uncertainties=[])
            elif "对照核对表进行交付" in system:
                reply = dict(reply="可以在座位上轻松伸展。" if self.follow else "可以在活动表中查看两个时段。",
                             meals=0, activities=0 if self.follow else 2, pending=[])
            elif self.follow:
                reply = "可以在座位上轻松伸展。"
            elif not self.submitted:
                self.submitted = True
                bounds = [("08:15" if valid else "08:10", "08:55"), ("09:15", "09:55")]
                reply = dict(tool="commit_fitness_plan", arguments=dict(
                    scope="partial_week", knee_injury=False,
                    sessions=[dict(date=DAY, start_time=a, duration_min=6, exercise="轻柔拉伸") for a, _ in ACTIVITY],
                    constraints=dict(scene="any", equipment="none", intensity="low"),
                    availability_windows=[dict(date=DAY, start_time=a, end_time=b, precision="minute")
                                          for a, b in bounds]))
            else:
                reply = "周一（1月1日）建议 08:20–08:26 和 09:40–09:46。"
            return ChatCompletion(reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False), 11, 7)

    client = Transport()
    service = EngineService(model_manager=ModelCallManager(client, extract_profile=True, max_retries=0),
                            runner=InlineRunner(), clock=lambda: TODAY, clarification_timeout=None, coordinator=True)
    first = service.start_chat(UserHealthProfile(raw_text=RAW))
    parent = service.store.get(first.session_id)
    assert parent.judgments[0].status == "ADOPTED"
    if valid:
        assert parent.entry_profile["periodic_activity_clearance"]["activities"] == ACTIVITY
        assert len(parent.final_plan.exercise_and_schedule.exercise_sessions) == 2
        assert not parent.entry_profile.get("schedule_review_pending")
    else:
        assert parent.entry_profile["schedule_review_pending"] and not parent.final_plan.exercise_and_schedule
        client.follow = True
        second = service.follow_up_chat(first.session_id, FOLLOW)
        child = service.store.get(second.session_id)
        assert child.entry_profile["pending_schedule_anchor"] == TODAY.isoformat()
        assert child.entry_profile["periodic_windows_confirmed"]["windows"] == ACTIVITY
        assert not child.entry_profile.get("schedule_review_pending") and not child.final_plan.exercise_and_schedule
        assert child.final_plan.summary_markdown == "可以在座位上轻松伸展。"
        assert parent.entry_profile["schedule_review_pending"] and not parent.final_plan.exercise_and_schedule
