"""合成的跨月联合改期。只替换模型返回，检查真实服务、目录、排程、历史和交付。"""
from copy import deepcopy
from datetime import date, timedelta

import pytest

from core.calendar_revision import _start
from core.isolation import isolation_status
from core.local_archive import encode_turn, decode_turn
from tests.test_coordinator import FOOD, MOVE, RISK, Remote, _fact, _scope, _receipt, offline
from tests.test_group_discussion_03c import post
from tests.test_team_continuity import _command, _trace
from tests.test_v2_meal_period import command


TODAY = date(2027, 3, 24)
OLD = [(TODAY + timedelta(days=i)).isoformat() for i in range(5)]
NEW = [(date(2027, 3, 30) + timedelta(days=i)).isoformat() for i in range(5)]
FIRST = "请给我排五天午餐和每天上午十点的散步，午餐叫外卖，每份最多35元，不吃芹菜。"
START = "下周二3月30号开始，30号、31号、4月1号、2号、3号"
SHIFT = f"整张表挪到{START}。第三天只能在13:00到13:30吃午餐，当天不散步了。其他照旧。"


def _published(*, slot="lunch", transitions=False, start_service=None):
    client = Remote()
    service = start_service(client) if start_service else client.service()
    service._clock = lambda: TODAY
    original = FIRST if slot == "lunch" else FIRST.replace("午餐", "晚餐").replace("上午十点", "下午五点")
    scene = "午餐叫外卖" if slot == "lunch" else "晚餐叫外卖"
    client.facts = [_scope(original, FOOD, MOVE, coupled=True, ask_only=False),
                    _fact("plan_duration", 5, "五天"),
                    _fact("dietary_preferences", ["不吃芹菜"], "不吃芹菜"),
                    _fact("constraints", [scene, "每份最多35元"], scene + "，每份最多35元")]
    args = command(slots=[slot], period_days=5, authorization_quote=original, constraints=[
        dict(kind="avoid", food_ids=["celery"], quote="不吃芹菜"),
        dict(kind="budget", hard_budget_rmb=35, meal_slot=slot, quote="每份最多35元"),
        dict(kind="scene", meal_slot=slot, allowed_scenes=["takeaway"], quote=scene)])
    args["rotation"][0]["scene"] = "takeaway"
    client.roles[FOOD] = [_command("calculate_meal_or_plan", **args),
                          post("已经核过费用，请教练看一下活动时间。", "check", to=MOVE)]
    limits = dict(scene="outdoor", equipment="none", intensity="low")
    if transitions:
        limits["transitions"] = [dict(scope="exercise", before_min=5, after_min=0, source="estimate"),
                                 dict(scope=slot, before_min=10, after_min=0, source="estimate")]
    start = "10:00" if slot == "lunch" else "17:00"
    window = (("09:30", "11:00") if slot == "lunch" else ("16:30", "20:00"))
    client.roles[MOVE] = [_command("commit_fitness_plan", scope="period", knee_injury=False,
                          sessions=[dict(date=d, start_time=start, exercise="散步", duration_min=15) for d in OLD],
                          availability_windows=[dict(start_time=window[0], end_time=window[1])],
                          constraints=limits), post("每天走一段，和吃饭时间不冲突。", reply_to=FOOD)]
    client.replies = [_receipt("可以查看这几天的用餐和散步时间。", 5, 5)] * 2
    first = client.begin(service, original)
    parent = service.store.get(first.session_id)
    prior = service._follow_up_context(parent, isolation_status(parent.conflicts, parent.evidences, parent.judgments))
    assert prior.can_focus and prior.meal_basis and prior.activity_basis, first.final_plan.summary_markdown
    assert list(prior.published["meals"]) == OLD
    return client, service, first, prior


def _shift(client, service, first, prior, *, raw=SHIFT, quote=START, changed=True,
           day_index=2, remove=True, meal_delta=None, extra_fact=False, coupled=True, exception_quote=None,
           scope_quote=None, action_index=2, source=None):
    proposed = dict(start_quote=quote)
    if exception_quote:
        proposed["exception_quote"] = exception_quote
    client.facts = [_scope(scope_quote or raw, FOOD, MOVE, coupled=coupled, ask_only=False, reschedule=proposed)]
    if source:
        client.facts.append(_fact("period_source", source, raw))
    if extra_fact:
        note = raw.split("。")[1]
        client.facts.append(_fact("constraints", [note], note))
    client.roles[RISK] = [post("本轮没有补充身体不适，仍按轻松活动核对。")]
    client.roles[FOOD] = []
    if changed:
        row = deepcopy(prior.meal_basis["meals"][day_index])
        row.update(date=NEW[day_index], start_time="13:00", end_time="13:30")
        row.update(meal_delta or {})
        client.roles[FOOD].append(_command("apply_scoped_meal_revision", authorization_quote=raw, **row))
    client.roles[FOOD].append(post("已按新日期核过餐单，请教练复核。", "check", to=MOVE))
    if remove:
        client.roles[MOVE] = [_command("review_published_activity", action="revise", quote=raw, dates=[NEW[action_index]]),
                              _command("commit_fitness_plan", scope="scoped", sessions=[])]
    else:
        client.roles[MOVE] = [_command("review_published_activity", action="retain", quote=raw)]
    client.roles[MOVE].append(post("已按新的日期核对散步时段。", reply_to=FOOD))
    client.replies = [_receipt("已核对新日期的用餐和散步。", 5, 4 if remove else 5)] * 2
    client.seen.clear()
    result = _trace(service, service.follow_up_chat(first.session_id, raw))
    assert service.get_trace(first.session_id) == first
    return service.store.get(result.session_id)


def test_independent_background_does_not_change_joint_revision():
    intro = "室友上周搬家了"
    state = _shift(*_published(), raw=intro + "，" + SHIFT, source=dict(request=SHIFT, other=[intro]))
    assert state.published_menu_id and state.published_activity_basis
    assert list(state.final_plan.meal_plan.daily_plans) == NEW
    assert state.entry_profile["revised_period"]["rest_date"] == NEW[2]


@pytest.mark.parametrize("extra", [False, True])
def test_joint_shift_replays_the_two_releases_on_new_dates_and_protects_every_other_row(extra):
    client, service, first, prior = _published()
    state = _shift(client, service, first, prior, extra_fact=extra)
    plan = state.final_plan
    assert plan.meal_plan and plan.exercise_and_schedule, (plan.summary_markdown, state.entry_profile,
        [(r.expert_id, r.chat_message) for r in state.artifacts], state.dispatch_logs[-1].reason)
    assert state.published_menu_id and state.published_activity_basis
    assert list(plan.meal_plan.daily_plans) == list(plan.exercise_and_schedule.daily_totals) == NEW
    assert [s.date for s in plan.exercise_and_schedule.exercise_sessions] == [d for d in NEW if d != NEW[2]]
    assert all((s.label, s.start_time, s.end_time) == ("散步", "10:00", "10:15")
               for s in plan.exercise_and_schedule.exercise_sessions)
    assert state.published_activity_basis["availability_windows"] == prior.activity_basis["availability_windows"]
    for i, d in enumerate(NEW):
        meal, = plan.meal_plan.daily_plans[d].meals
        old, = first.final_plan.meal_plan.daily_plans[OLD[i]].meals
        assert meal.foods == old.foods and meal.scene == old.scene == "takeaway" and meal.cost_rmb == old.cost_rmb
        assert (meal.start_time, meal.end_time) == (("13:00", "13:30") if i == 2 else (old.start_time, old.end_time))
    menu = next(r for r in state.artifacts if r.expert_id == FOOD).structured_artifact
    assert menu.planning_audit["based_on"]["session_id"] == first.session_id
    assert menu.planning_audit["changed_dates"] == [NEW[2]]
    assert menu.planning_audit["constraint_facts"] == prior.meal_basis["constraint_facts"]
    author = next(r for r in state.artifacts if r.expert_id == FOOD)
    assert author.message_source == "expert" and author.group_post["action"] == "check"
    assert "已按新日期核过餐单，请教练复核。" in author.chat_message and "继续避开" in author.chat_message
    moved = next(r for r in state.artifacts if r.expert_id == MOVE)
    assert moved.message_source == "expert" and moved.group_post["reply_to"] == FOOD
    assert any("已按新日期核过餐单，请教练复核。" in str(messages) for who, messages in client.seen if who == MOVE)
    assert RISK in client.order and client.order.index(FOOD) < client.order.index(MOVE)
    assert all(d in plan.summary_markdown for d in NEW) and not any(d in plan.summary_markdown for d in OLD)
    assert decode_turn(encode_turn(state)).final_plan == plan
    assert state.follow_up.published == prior.published


@pytest.mark.parametrize("invalid", [
    "30号、31号、4月2号、3号、4号", "30号、31号、1号、1号、3号",
    "30号、31号、1号、2号", "30号、31号、5月1号、2号、3号",
])
def test_calendar_enumeration_is_verified_even_if_the_proposal_omitted_it(invalid):
    anchor = START.split("，")[0]
    with pytest.raises(ValueError):
        _start(anchor, f"整表挪到{anchor}，{invalid}。", TODAY, 5)


@pytest.mark.parametrize("submitted", [True, False])
def test_spoken_evening_window_and_walk_exception_use_original_versions_even_with_a_short_date_quote(submitted):
    client, service, first, prior = _published(slot="dinner", transitions=True)
    detail = "中间那天只能晚上七点半到八点吃饭，不走了"
    raw = f"活动周推迟了，改成{START}。{detail}。别的日子还走，晚餐都照旧。"
    state = _shift(client, service, first, prior, raw=raw, quote=START.split("，")[0], scope_quote=raw[8:],
                   exception_quote=detail if submitted else None,
                   meal_delta=dict(start_time="19:30", end_time="20:00"))
    plan = state.final_plan
    assert plan.meal_plan and plan.exercise_and_schedule, plan.summary_markdown
    assert plan.meal_plan.daily_plans[NEW[2]].meals[0].start_time == "19:30"
    assert [s.date for s in plan.exercise_and_schedule.exercise_sessions] == [d for d in NEW if d != NEW[2]]
    assert state.published_activity_basis["constraints"] == prior.activity_basis["constraints"]
    assert state.follow_up.activity_basis == prior.activity_basis
    assert state.entry_profile["revised_period"]["rest_date"] == NEW[2]
    assert state.entry_profile["revised_period"]["meal_window"]["end"] == "20:00"


@pytest.mark.parametrize("params", [
    dict(changed=False), dict(day_index=1), dict(action_index=3), dict(remove=False),
    dict(meal_delta=dict(start_time="13:20", end_time="13:50")),
    dict(meal_delta=dict(scene="home")), dict(meal_delta=dict(components=[dict(food_id="tofu", grams=200)])),
])
def test_valid_dates_do_not_authorize_ignoring_the_local_limit_or_changing_another_day(params):
    state = _shift(*_published(), **params)
    plan = state.final_plan
    assert not plan.meal_plan and not plan.exercise_and_schedule
    assert not state.published_menu_id and not state.published_activity_basis
    assert state.entry_profile["calendar_hold"].get("next_step")
    assert state.entry_profile.get("joint_reschedule")


@pytest.mark.parametrize("change", [
    "第三天只能在一点到一点半吃饭，不走。", "只在13:00到13:30吃饭，不散步。",
    "第三天只有13:00到13:30可以吃饭，第四天不散步。", "第七天不散步。",
    "第三天取消跑步。", "第三天不能吃午餐。", "第三天午饭暂停，晚餐13:00到13:30。",
    "第三天13:00到13:30吃午餐，晚餐也挪到这里。", "第三天午餐改吃猪肉。",
])
def test_no_guesses_on_unbound_omitted_or_mixed_edits(change):
    state = _shift(*_published(), raw=f"计划日期改成{START}。{change}其他照旧。")
    assert not state.entry_profile.get("joint_reschedule")
    assert not state.final_plan.meal_plan and not state.final_plan.exercise_and_schedule
    assert state.entry_profile["calendar_hold"].get("next_step")
    assert state.profile.plan_start_date == OLD[0]


def test_days_preserved_with_no_meal_or_activity_edits():
    state = _shift(*_published(), raw=f"整张表挪到{START}，菜品和散步时间都照旧。", changed=False, remove=False)
    plan = state.final_plan
    assert plan.meal_plan and plan.exercise_and_schedule, plan.summary_markdown
    assert [s.date for s in plan.exercise_and_schedule.exercise_sessions] == NEW
    assert list(plan.meal_plan.daily_plans) == NEW
    for row in state.artifacts:
        if row.expert_id in {MOVE, FOOD}:
            assert row.structured_artifact.planning_audit["changed_dates"] == []


@pytest.fixture
def reopen_team(tmp_path):
    from core.local_archive import LocalArchive, LocalSessionStore, current_scope, scope_for
    from core.model_client import ModelCallManager
    from core.service import EngineService, InlineRunner

    def open_team(client):
        return EngineService(model_manager=ModelCallManager(client, extract_profile=True, max_retries=0),
                             runner=InlineRunner(), clock=lambda: TODAY, coordinator=True,
                             store=LocalSessionStore(LocalArchive(tmp_path / "synthetic.sqlite3")),
                             clarification_timeout=None)

    token = current_scope.set(scope_for("synthetic-offline", "joint-review"))
    try:
        yield open_team
    finally:
        current_scope.reset(token)


@pytest.mark.parametrize("through_consult", [False, True])
def test_held_joint_plan_can_be_rechecked_only_after_user_confirms_replacement(through_consult, reopen_team):
    client, service, first, prior = _published(start_service=reopen_team)
    held = _shift(client, service, first, prior, quote="不是原话")
    assert held.entry_profile["calendar_hold"] and not held.published_menu_id
    frozen = encode_turn(held)
    snapshot = service.get_trace(held.session_id)
    question = "先别动表，教练，为什么走路还要算进出园区的时间？"
    client.facts = [_scope(question, MOVE, ask_only=True)]
    client.roles[MOVE] = [post("进出园区也要花时间，留出余量才不会耽误下一件事。")]
    consult = _trace(service, service.follow_up_chat(held.session_id, question))
    assert not consult.final_plan.meal_plan and not consult.final_plan.exercise_and_schedule
    assert any(row.expert_id == MOVE and "进出园区" in row.chat_message for row in consult.artifacts)
    after = service.store.get(consult.session_id)
    assert not after.published_menu_id and not after.published_activity_basis
    assert not after.follow_up.meal_basis and not after.follow_up.activity_basis
    if through_consult:
        # 重新打开整个合成档案，必须从最近的咨询轮找回原版本。恢复本身不能触发模型。
        calls = len(client.seen)
        service = reopen_team(client)
        assert service.get_trace(consult.session_id) == consult and len(client.seen) == calls
        for key in ("hold_activity", "cancelled_by_change"):
            blocked = decode_turn(encode_turn(after))
            blocked.entry_profile[key] = True
            assert service._review_source(blocked, isolation_status(blocked.conflicts, blocked.evidences, blocked.judgments)) is blocked
    retry = _shift(client, service, consult if through_consult else snapshot, prior)
    assert retry.published_menu_id and retry.published_activity_basis, retry.final_plan.summary_markdown
    assert retry.follow_up.published_session_id == first.session_id
    assert retry.follow_up.parent_session_id == (consult if through_consult else snapshot).session_id
    assert list(retry.final_plan.meal_plan.daily_plans) == NEW
    assert encode_turn(held) == frozen


def test_question_during_clarification_preserves_origin_but_not_execution(reopen_team):
    client, service, first, prior = _published(start_service=reopen_team)
    raw = "展览还要延期，午饭和散步都要挪到别的五天。具体哪天开始还不知道，原表先停下。"
    ask = "等通知到了，能告诉我新的首日吗？"
    client.facts = [_scope(raw, FOOD, MOVE, coupled=True, ask_only=False)]
    client.questions = [dict(question=ask, why="日期还没确定。", blocking=True)]
    waiting = service.follow_up_chat(first.session_id, raw)
    sid = waiting.session_id
    assert service.snapshot(sid).pending_clarification.questions == [ask]
    note = "先不定。教练，假设我十一点四十出门，来回走十五分钟，还要五分钟取餐，十二点能开吃吗？"
    client.questions = []
    client.seen.clear()
    client.facts = [_scope(note, MOVE, ask_only=True),
                    _fact("change_scope", dict(domains=["movement"], disposition="consult", diet="independent"), note)]
    answer = "十一点五十五分走完，取餐后正好十二点，没有额外余量。"
    client.roles[MOVE] = [post(answer)]
    client.replies = [_receipt(answer)] * 2
    service.submit_clarification(sid, answers={ask: note})
    turn = service.store.get(sid)
    assert turn.status == "completed" and not turn.published_menu_id and not turn.published_activity_basis
    assert not turn.final_plan.meal_plan and not turn.final_plan.exercise_and_schedule
    assert note not in turn.profile.constraints and turn.condition_changes[-1].new_condition_text == note
    assert FOOD not in client.order and MOVE in client.order
    assert any(note in str(m) for k, m in client.seen if k == MOVE)
    assert any(a.expert_id == MOVE and answer in a.chat_message for a in turn.artifacts)
    service = reopen_team(client)
    retry = _shift(client, service, service.get_trace(sid), prior)
    assert retry.published_menu_id and retry.published_activity_basis, retry.final_plan.summary_markdown
    assert retry.follow_up.published_session_id == first.session_id and retry.follow_up.parent_session_id == sid
    assert list(retry.final_plan.meal_plan.daily_plans) == NEW


def test_repeated_dates_must_match_the_day_order_in_a_confirmed_range():
    text = "参展改到3月30日到4月3日。24号的午餐挪到3月30日，25号的午餐挪到3月31日。"
    assert _start("3月30日到4月3日", text, TODAY, 5, previous=OLD[0]).isoformat() == NEW[0]
    with pytest.raises(ValueError):
        _start("3月30日到4月3日", text.replace("25号", "26号"), TODAY, 5, previous=OLD[0])


def test_positioned_dates_are_checked_against_each_other_and_the_real_period_length():
    span = "第一天改为2027年3月30日，最后一天是2027年4月3日"
    for quote in (span, span.replace("最后一天", "第五天"), span.replace("第一天", "首日")):
        assert _start(quote, "把原表改期。" + quote, TODAY, 5, previous=OLD[0]).isoformat() == NEW[0]
    for bad in (span.replace("3日", "2日"), span.replace("第一天", "第三天"),
                span.replace("最后一天", "第四天"), span + "共四天"):
        with pytest.raises(ValueError):
            _start(bad, "把原表改期。" + bad, TODAY, 5, previous=OLD[0])


def test_calendar_selection_keeps_the_original_sentence_boundary():
    span = "首日改为2027年3月30日，末日是2027年4月3日"
    raw = f"把整份表推后。{span}。30号照旧带饭。"
    for quote in (span, span + "。"):
        assert _start(quote, raw, TODAY, 5, previous=OLD[0]).isoformat() == NEW[0]
    # 仍然不能切掉日期的一部分或隐去相邻的新起点。
    for suffix in ("0号", "。整份表改为4月5日。"):
        with pytest.raises(ValueError):
            _start(span, span + suffix, TODAY, 5, previous=OLD[0])


@pytest.mark.parametrize("breach", [None, "other_date", "duration", "dish", "window", "read_only",
                                     "exact", "wrong_start", "timed", "wrong_walk"])
def test_shifted_break_carries_original_contents_and_rechecks_both_experts(breach):
    client, service, first, prior = _published()
    span = "3月30日到4月3日"
    window = "每天休息时间变成12:30到14:00"
    exception = "4月1号不散步，到12:55才换完班"
    raw = f"书展志愿服务整个换到{span}。{window}，还是点原来的外卖。{exception}。请按这个重排用餐和散步，菜别动。"
    proposal = dict(start_quote=span, window_quote=window, exception_quote=exception)
    if breach in {"timed", "wrong_walk"}:
        when = "首日保留12:35到12:50的散步"
        raw += when + "。"
        proposal["activity_quote"] = when
    if breach in {"exact", "wrong_start"}:
        raw += "每天都13:10开饭。"
        proposal["meal_start_quote"] = "13:10"
    client.facts = [_scope(raw, FOOD, MOVE, coupled=True, ask_only=breach == "read_only", reschedule=proposal)]
    client.roles[RISK] = [post("仍然按原有的轻活动核对。")]
    client.roles[FOOD] = [_command("declare_nutrition_intent", action="revise", quote=raw,
                                   targets=[dict(date=d, meal_slot="lunch") for d in NEW])]
    for d in NEW:
        delta = {}
        if d == NEW[2] and breach == "dish":
            delta["components"] = [dict(food_id="tofu", grams=200)]
        start = "12:45" if d == NEW[2] and breach == "window" else "13:10"
        if d == NEW[0] and breach == "wrong_start":
            start = "13:15"
        client.roles[FOOD].append(_command("apply_scoped_meal_revision", date=d, meal_slot="lunch",
                                          start_time=start, end_time="13:40", authorization_quote=raw, **delta))
    client.roles[FOOD].append(post("给交班留了时间，教练能在饭前走完吗？", "check", to=MOVE))
    skip = NEW[1] if breach == "other_date" else NEW[2]
    sessions = [dict(date=d, start_time="12:40" if breach == "wrong_walk" else "12:35",
                     exercise="散步", duration_min=10 if breach == "duration" else 15)
                for d in NEW if d != skip]
    client.roles[MOVE] = [_command("review_published_activity", action="revise", quote=raw, dates=NEW),
                          _command("commit_fitness_plan", scope="scoped", sessions=sessions),
                          post("可以，走完还能留出取餐的时间。", reply_to=FOOD)]
    client.replies = [_receipt("已一起核对新的午休。", 5, 4)] * 2
    snap = _trace(service, service.follow_up_chat(first.session_id, raw))
    state = service.store.get(snap.session_id)
    if breach and breach not in {"exact", "timed"}:
        if breach == "read_only":
            assert not state.entry_profile.get("revised_period") and state.profile.plan_start_date == OLD[0]
        else:
            assert state.entry_profile.get("calendar_hold") and state.entry_profile.get("joint_reschedule")
            assert not state.published_menu_id and not state.published_activity_basis
        return
    assert state.published_menu_id and state.published_activity_basis, (state.entry_profile,
        [(r.expert_id, r.chat_message) for r in state.artifacts], snap.final_plan.summary_markdown)
    assert state.published_activity_basis["availability_windows"] == [dict(start_time="12:30", end_time="14:00")]
    assert [(s.date, s.start_time, s.end_time) for s in snap.final_plan.exercise_and_schedule.exercise_sessions] == [
        (d, "12:35", "12:50") for d in NEW if d != NEW[2]]
    current = next(r.structured_artifact for r in snap.artifacts if r.expert_id == FOOD)
    source = next(r.structured_artifact for r in first.artifacts if r.expert_id == FOOD)
    for old, new in zip(OLD, NEW):
        meal, = snap.final_plan.meal_plan.daily_plans[new].meals
        before, = first.final_plan.meal_plan.daily_plans[old].meals
        assert (meal.start_time, meal.end_time) == ("13:10", "13:40")
        assert (meal.foods, meal.cost_rmb) == (before.foods, before.cost_rmb)
        assert current.daily_plans[new].meals[0].components == source.daily_plans[old].meals[0].components
    assert service.get_trace(first.session_id) == first
