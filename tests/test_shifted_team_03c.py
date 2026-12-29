"""已发布和拟重排的内容在插话、校验及中断时必须清楚区分。"""
from copy import copy

from core.group_thread import group_thread
from core.schemas import UserHealthProfile
from tests.test_calendar_revision_03c import TODAY, NEW, command
from tests.test_coordinator import DAYS, FOOD, MOVE, Remote, _scope, _receipt, _fact, _week, offline
from tests.test_group_discussion_03c import case, post, run
from tests.test_team_continuity import _command, _walk


def test_joint_date_correction_after_first_draft_recomputes_new_slots_before_new_activity():
    c = Remote()
    srv = c.service(inline=False)
    srv._clock = lambda: TODAY
    raw = "从明天起安排两天的晚餐和一次快走，列出每天吃什么和走路时间。"
    change = "我写错了，整份计划改到下周一1月4日开始，仍然两天。"
    c.facts = [_scope(raw, FOOD, MOVE, ask_only=False, show=["meals", "activities"]),
               _fact("plan_window", "tomorrow", "明天起"), _fact("plan_duration", 2, "两天")]
    submit = _command("calculate_meal_or_plan", **command(slots=["dinner"], authorization_quote=raw))
    c.roles[FOOD] = [submit, post("晚餐按两天排好，教练请核对。", "check", to=MOVE)]
    c.roles[MOVE] = [post("我先核对时间。")]
    c.pause_at = MOVE
    sid = srv.start_chat(UserHealthProfile(raw_text=raw)).session_id
    try:
        assert c.arrived.wait(10)
        c.facts = [_fact("change_scope", dict(disposition="adjust", domains=["calendar", "diet", "movement"],
                                               diet="review"), change),
                   _scope(change, MOVE, FOOD, ask_only=False, reschedule=dict(start_quote=NEW))]
        c.roles[FOOD] = [submit, post("周一、周二的晚餐都按新日期核过了。", "check", to=MOVE)]
        c.roles[MOVE] = [_walk("2027-01-04"), post("核过两天的新餐时，周一上午可以快走。", reply_to=FOOD)]
        c.replies = [_receipt("可以按更正后的日期查看两顿晚餐和一次快走。", 2, 1)] * 2
        srv.update_condition(sid, change)
    finally:
        c.resume.set()
    srv.wait(sid, 30)
    state = srv.store.get(sid)
    assert state.status == "completed" and not state.progress.failed
    assert [s.target_expert for s in state.dispatch_logs if s.target_expert
            and s.coordination.get("change") == 1] == [FOOD, MOVE]
    assert [a.expert_id for a in state.artifacts] == [FOOD, FOOD, MOVE]
    assert state.artifacts[0].artifact_id in state.invalidated_artifacts
    assert state.entry_profile["team_scope"]["show"] == ["meals", "activities"]
    plan = state.final_plan
    assert list(plan.meal_plan.daily_plans) == ["2027-01-04", "2027-01-05"]
    assert [x.date for x in plan.exercise_and_schedule.exercise_sessions] == ["2027-01-04"]
    assert all(iso in plan.summary_markdown for iso in ("2027-01-04", "2027-01-05"))
    assert "2026-12-29" not in plan.summary_markdown


def test_failed_activity_replan_cannot_publish_the_old_version_beside_a_failure_note():
    c = case(FOOD, MOVE, text="安排一周三餐和一次快走，每天吃的都列出来。")
    c.facts = [_scope(c.text, FOOD, MOVE, coupled=True, ask_only=False, show=["meals", "activities"])]
    c.roles[FOOD] = [_week(c.text), post("七天的餐单已拟好，请再核对活动。", "check", to=MOVE)]
    c.roles[MOVE] = [_walk(DAYS[0]), post("快走时段与餐时不冲突。")]
    c.replies = [_receipt("本周三餐和快走已一起核对。", 21, 1)] * 2
    published = run(c)
    assert published.final_plan.exercise_and_schedule.exercise_sessions
    # 模拟已经拿到一版有效活动，但条件变化后的另一次复核失败。餐单仍独立有效。
    s = copy(published)
    s.published_activity_basis = s.published_menu_id = None
    s.progress = copy(published.progress)
    s.progress.failed = {MOVE}
    s.final_plan = c.srv.engine._synthesize(s, "最新排程复核失败")
    assert not s.final_plan.exercise_and_schedule and not s.published_activity_basis
    assert s.final_plan.meal_plan and s.published_menu_id
    assert not ({j.node_id for j in s.judgments if j.owner == MOVE} & set(s.final_plan.adopted_judgment_ids))
    cards = group_thread(s)["cards"]
    assert cards[s.artifacts[0].artifact_id]["status"] == "published"
    assert cards[s.artifacts[-1].artifact_id]["status"] != "published"
    assert "还没完成核对" in s.final_plan.summary_markdown and "10:00" not in s.final_plan.summary_markdown
