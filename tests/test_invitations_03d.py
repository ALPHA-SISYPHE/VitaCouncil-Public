"""真实图与工具，只有模型传输用合成回执。"""
import pytest

from tests.test_group_discussion_03c import (
    FOOD, MOVE, RISK, _command, _payload, _scope, _trace, case, decode_turn, encode_turn,
    group_thread, offline, post, room, run, turns,
)


@pytest.mark.parametrize("target", [FOOD, MOVE])
def test_screening_is_not_clearance_but_invitation_still_reaches_colleague(target):
    c = case(target, text="还在等复查，先帮我排两天值守期间的三餐和休息。")
    c.facts = [_scope(c.text, target, RISK, ask_only=False, safety="required", delivery="team")]
    ask = "先不要训练。夜班休息区没有冰箱，怎么解决？"
    answer = "可以带常温保存的独立包装食品，打开后及时吃完。" if target == FOOD else "和搭档轮流值守，留出休息时间。"
    c.roles[RISK] = [_command("check_red_flags"), post(ask, "invite", to=target, hold_activity=True)]
    c.roles[target] = [post(answer, reply_to=RISK)]
    c.replies = []
    s = run(c)
    assert [step.target_expert for step in turns(s)] == [RISK, target]
    messages = next(ms for who, ms in c.seen if who == target)
    context = room(messages)
    assert context["mode"] == "consult" and context["limited_activity"]
    assert context["messages"][0]["text"] == ask and context["messages"][0]["for_you"] == "invite"
    assert not {t["name"] for t in _payload(messages, "你可以直接自然回答")} & {
        "commit_fitness_plan", "apply_scoped_meal_revision", "calculate_meal_or_plan"}
    assert not s.artifact_support[s.artifacts[0].artifact_id]
    assert not s.final_plan.meal_plan and not s.final_plan.exercise_and_schedule
    assert answer not in s.final_plan.summary_markdown and ask not in s.final_plan.summary_markdown
    assert "安全" in s.final_plan.summary_markdown
    thread = group_thread(s)
    assert thread == group_thread(decode_turn(encode_turn(s)))
    a, b = thread["cards"].values()
    assert a["mention"] == target and b["public_text"] == answer
    assert b["reference_only"]
    assert b["links"][0]["artifact"] == s.artifacts[0].artifact_id


def test_continue_the_primary_task_after_a_check_without_another_invite():
    c = case(FOOD, text="前面说的两天都要，室友可以代我买菜。")
    c.facts = [_scope(c.text, FOOD, RISK, ask_only=False, safety="required", delivery="team")]
    c.roles[RISK] = [_command("check_red_flags"), post("仍要休息。", hold_activity=True)]
    c.roles[FOOD] = [post("按你说的两天，分别考虑常温奶和豆浆。")]
    state = run(c)
    assert [s.target_expert for s in turns(state)] == [RISK, FOOD]
    assert not state.final_plan.meal_plan


def test_invited_peer_failure_is_not_an_answer():
    c = case(FOOD)
    c.roles[FOOD] = [post("能帮我看下午的空档吗？", "check", to=MOVE)]
    c.roles[MOVE] = [TimeoutError()] * 3
    s = run(c)
    assert "行动教练" in s.final_plan.summary_markdown and "重试" in s.final_plan.summary_markdown
    assert turns(s)[0].result_artifact_id
    assert s.dispatch_logs[-1].coordination["requests"][0]["disposition"] != "addressed"


def test_an_unrelated_first_turn_does_not_count_as_an_answer():
    c = case(FOOD, MOVE)
    c.roles[FOOD] = [post("取餐要排队，午休还能留多久？", "check", to=MOVE)]
    c.roles[MOVE] = [post("晚上建议留出休息时间。"), post("可以请同事代取，午休就不必排队。", reply_to=FOOD)]
    s = run(c)
    a, b, c = turns(s)
    assert b.coordination["received"] == [a.result_artifact_id] and not b.coordination.get("responding_to")
    assert c.coordination["responding_to"] == [a.result_artifact_id] and c.coordination["access"] == "consult"


def test_internal_interruption_retains_only_published_opinions(monkeypatch):
    c = case(FOOD, MOVE)
    c.roles[FOOD] = [post("带一份不用冷藏的面包，免得错过午餐。", "invite", to=MOVE)]
    original = c.srv.engine._invoke
    def interrupt(state, target, decision):
        if target == MOVE:
            raise RuntimeError("interrupted")
        return original(state, target, decision)
    monkeypatch.setattr(c.srv.engine, "_invoke", interrupt)
    from core.schemas import UserHealthProfile
    trace = c.srv.start_chat(UserHealthProfile(raw_text=c.text))
    s = c.srv.store.get(trace.session_id)
    assert s.status == "failed" and not s.final_plan
    card, = group_thread(decode_turn(encode_turn(s)))["cards"].values()
    assert card["interrupted"] and card["public_text"] == s.artifacts[0].chat_message
    s.immediate_alerts = ("紧急提醒",)
    assert not next(iter(group_thread(s)["cards"].values()))["public_text"]


def test_plain_mention_does_not_authorize_dispatch():
    c = case(FOOD)
    c.roles[FOOD] = [post("有人提过 @行动教练 的建议，先看你手头有什么。")]
    s = run(c)
    assert len(turns(s)) == 1
    assert "mention" not in next(iter(group_thread(s)["cards"].values()))


def test_unrelated_verified_work_does_not_answer_peer_or_prevent_natural_followup():
    from tests.test_group_discussion_03c import DAYS, _week, _walk, _receipt
    c = case(FOOD, MOVE, text="排七天的三餐，周六快走。")
    c.facts = [_scope(c.text, FOOD, MOVE, coupled=True, ask_only=False)]
    question = "取餐排队时间太长，能不能请人代取？"
    answer = "可以请同事代取，先问清交接地点。"
    c.roles[FOOD] = [_week(c.text), post(question, "check", to=MOVE)]
    c.roles[MOVE] = [_walk(DAYS[3]), post("周六快走安排好了。"), answer]
    c.replies = [_receipt("三餐和活动都已安排。", 21, 1)] * 2
    state = run(c)
    a, b, reply = turns(state)
    assert not b.coordination.get("responding_to") and state.artifact_support[b.result_artifact_id]
    assert reply.coordination["responding_to"] == [a.result_artifact_id]
    assert len(state.artifacts) == 2 and state.final_plan.exercise_and_schedule
    assert group_thread(decode_turn(encode_turn(state)))["cards"][reply.result_artifact_id]["public_text"] == answer


def test_quick_answers_follow_the_visible_expert_question_and_context_only():
    from core.discussion import spoken_question
    c = case(MOVE, text="值班时怎么安排休息？")
    q = dict(question="值班时能换岗吗？", why="能换岗就可以轮流休息。", options=["可以轮流", "我单独值班"])
    c.roles[MOVE] = [post("先把水放在手边。" + q["question"], "ask", clarification=q)]
    s = run(c)
    ask = dict(q, blocking=False, spoken=True)
    assert decode_turn(encode_turn(s)).final_plan.next_question == ask
    raw = q["options"][1]
    c.facts = [_scope(raw, MOVE, ask_only=True, delivery="expert")]
    c.roles[MOVE] = [post("利用工作间隙短暂休息，不要擅自离岗。")]
    later = _trace(c.srv, c.srv.follow_up_chat(s.session_id, raw))
    assert q["question"] in str([m for role, m in c.seen if role == MOVE][-1])
    assert not later.final_plan.exercise_and_schedule and not getattr(later.final_plan, "next_question", None)
    s.artifacts[0].group_post["clarification"]["question"] = "不在正文里的问题"
    assert spoken_question(s, s.final_plan) is None
    s.artifacts[0].group_post["clarification"] = ask
    s.invalidated_artifacts.add(s.artifacts[0].artifact_id)
    assert spoken_question(s, s.final_plan) is None


@pytest.mark.parametrize("authorize", [True, False])
def test_resume_only_the_delegated_work_after_peer_check(authorize):
    from tests.test_group_discussion_03c import DAYS, _week, _receipt
    c = case(FOOD, text="给我排一周的三餐。")
    c.facts = [_scope(c.text, FOOD, ask_only=False)]
    c.roles[FOOD] = [_week(c.text), post("先核对实际休息时间。")]
    c.replies = [_receipt("三餐已安排。", 21)] * 2
    first = run(c)
    old = first.final_plan.meal_plan
    raw = "展厅十二点半才放人。请核对第一天午餐和返岗路程，" + (
        "按实际空档改好午餐，不安排运动。" if authorize else "只讨论，不要改动。")
    permit = {"plan_change": dict(owner=FOOD, quote=raw)} if authorize else {}
    c.facts = [_scope(raw, FOOD, MOVE, coupled=True, ask_only=not authorize, **permit)]
    c.roles[FOOD] = [post("请确认路上需要的时间。", "check", to=MOVE, revisit=True)]
    c.roles[MOVE] = [post("扣掉步行时间，12:45 才能到餐厅。", reply_to=FOOD)]
    if authorize:
        c.roles[FOOD].append(_command("apply_scoped_meal_revision", date=DAYS[0], meal_slot="lunch",
                                      start_time="12:45", end_time="13:05", authorization_quote=raw))
    c.roles[FOOD].append(post("给去餐厅留出了时间。", reply_to=MOVE))
    c.replies = [_receipt("只核对午餐，其他保持不变。", 21)] * 2
    t = _trace(c.srv, c.srv.follow_up_chat(first.session_id, raw))
    s = c.srv.store.get(t.session_id)
    last = [ms for role, ms in c.seen if role == FOOD][-1]
    assert bool(room(last).get("resume_assignment")) is authorize
    assert ("apply_scoped_meal_revision" in {item["name"] for item in _payload(last, "你可以直接自然回答")}) is authorize
    assert not t.final_plan.exercise_and_schedule
    if authorize:
        meal = t.final_plan.meal_plan.daily_plans[DAYS[0]].meals[1]
        assert (meal.start_time, meal.end_time) == ("12:45", "13:05")
        assert all(m == before for day, meals in t.final_plan.meal_plan.daily_plans.items()
                   for m, before in zip(meals.meals, old.daily_plans[day].meals, strict=True) if m != meal)
        assert turns(s)[-1].coordination["responding_to"] == [s.artifacts[1].artifact_id]
    else:
        assert not t.final_plan.meal_plan or t.final_plan.meal_plan.daily_plans == old.daily_plans
