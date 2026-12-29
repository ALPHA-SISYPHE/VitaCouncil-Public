"""真实调度和业务工具，替换模型传输。公开发言不得进入用户来源或写权限。"""
import json

import pytest

from core.group_thread import group_thread
from core.local_archive import encode_turn, decode_turn
from tests.test_coordinator import (DAYS, FOOD, MOVE, RISK, Remote, _command, _payload, _receipt,
                                    _scope, _trace, _week, offline)
from tests.test_team_continuity import _walk


def post(message, action="done", **fields):
    return _command("post_to_group", message=message, action=action, **fields)


def room(messages):
    return next(json.loads(m["content"])["群聊"] for m in messages
                if m["role"] == "assistant" and m["content"].startswith('{"群聊"'))


def case(*roles, text="下午上班前我经常顾不上吃东西，该怎么安排？"):
    client = Remote()
    client.srv = client.service()
    client.text = text
    client.facts = [_scope(text, *roles, ask_only=True, delivery="team")]
    client.replies = [_receipt("可以先把午休留出来，把吃的带在身边。")] * 2
    return client


def run(client):
    trace = client.begin(client.srv, client.text)
    state = client.srv.store.get(trace.session_id)
    assert state.status == "completed", (client.order, [s.outcome for s in state.dispatch_logs])
    return state


def turns(state):
    return [s for s in state.dispatch_logs if s.target_expert]


def test_invitation_changes_order_discussion_returns_to_original_author_without_writes():
    c = case(FOOD)
    p = "面包可以带走，但你午休时间太紧。教练，能不能把出门前的准备挪一下？"
    q = "出门前还有接送安排，没法挪。我更建议把食物提前装好。"
    r = "那就换成前晚能分装的全麦小面包，早上直接带走。"
    c.roles[FOOD] = [post(p, "check", to=MOVE, revisit=True), post(r, reply_to=MOVE)]
    c.roles[MOVE] = [post(q, "challenge", to=FOOD, reply_to=FOOD)]
    state = run(c)
    assert c.order == ["entry", FOOD, MOVE, FOOD, "writer"]
    one, two, three = state.artifacts
    assert [s.chat_message for s in state.artifacts] == [p, q, r]
    assert three.revised_from == one.artifact_id and three.artifact_version == 2
    assert room(c.seen[2][1])["messages"][0]["text"] == p
    recalled = room(c.seen[3][1])
    assert [m["text"] for m in recalled["messages"]] == [p, q]
    assert recalled["messages"][0]["own"]
    assert recalled["messages"][1]["for_you"] == "challenge"
    assert not state.final_plan.meal_plan and not state.final_plan.exercise_and_schedule
    for _, messages in c.seen[1:4]:
        tools = {t["name"] for t in _payload(messages, "你可以直接自然回答")}
        assert not tools.intersection({"apply_scoped_meal_revision", "commit_fitness_plan", "calculate_meal_or_plan"})
        assert "post_to_group" in tools
        assert all(p not in m["content"] and q not in m["content"] for m in messages if m["role"] == "user")
    _, a, b = turns(state)
    assert not a.review_only and a.coordination["access"] == b.coordination["access"] == "consult"
    assert a.coordination["routing"] == "accepted"
    assert {i["action"] for i in b.coordination["requests"]} == {"challenge", "return"}
    cards = group_thread(state)["cards"]
    assert cards[one.artifact_id]["status"] == "replaced"
    assert cards[three.artifact_id]["links"][0] == {"relation": "response", "artifact": two.artifact_id}
    assert group_thread(state) == group_thread(json.loads(encode_turn(state)))
    assert group_thread(state) == group_thread(decode_turn(encode_turn(state)))


@pytest.mark.parametrize("role,peer", [(FOOD, MOVE), (MOVE, FOOD)])
def test_agreed_user_roles_merged_and_revisit_fulfilled_once(role, peer):
    c = case(role, peer)
    c.roles[role] = [post("还要核对午休可用的空档。", "invite", to=peer, revisit=True),
                     post("我同意把准备提前，午休时不额外赶路。", reply_to=peer)]
    c.roles[peer] = [post("午休尽量用来吃饭，避免赶路。", reply_to=role)]
    state = run(c)
    assert c.order == ["entry", role, peer, role, "writer"]
    assert turns(state)[1].coordination["routing"] == "merged"
    assert turns(state)[2].coordination["requests"][0]["action"] == "return"


@pytest.mark.parametrize("action,to", [("ask", None), ("coordinate", None), ("invite", FOOD),
                                      ("done", MOVE), ("revise", None)])
def test_no_phantom_addition(action, to):
    c = case(FOOD)
    c.roles[FOOD] = [post("在办公室能冷藏吗？", action, **({"to": to} if to else {}))]
    assert len(turns(run(c))) == 1


def test_keep_request_cycle_bounded_without_fabricated_public_links():
    c = case(FOOD)
    c.roles[FOOD] = [post("能换一个时段吗？", "challenge", to=MOVE, reply_to=RISK)] * 4
    c.roles[MOVE] = [post("我考虑的时间更紧。", "challenge", to=FOOD)] * 4
    state = run(c)
    assert [s.target_expert for s in turns(state)] == [FOOD, MOVE, FOOD]
    assert not next(iter(group_thread(state)["cards"].values()))["links"]
    assert any(p["disposition"] == "repeat" for p in state.dispatch_logs[-1].coordination["requests"])


def test_new_objection_after_reply_can_recall_the_same_peer():
    c = case(FOOD)
    first = "带着午饭坐车会洒，能留出用餐时间吗？"
    second = "你提到前台能代收，但那里不能冷藏，还能不能改成当场取？"
    c.roles[FOOD] = [post(first, "challenge", to=MOVE), post(second, "challenge", to=MOVE)]
    c.roles[MOVE] = [post("前台能代收，是否更方便？", "challenge", to=FOOD),
                     post("我收回代收的建议，把午休前一段留给你亲自去取。", reply_to=FOOD)]
    state = run(c)
    assert [s.target_expert for s in turns(state)] == [FOOD, MOVE, FOOD, MOVE]
    recalled = room([m for who, m in c.seen if who == MOVE][-1])
    assert any(m.get("text") == second and m.get("for_you") == "challenge" for m in recalled["messages"])
    assert not state.final_plan.exercise_and_schedule and not state.final_plan.meal_plan


def test_pause_allows_peer_invitation_and_continued_consultation_without_approval():
    c = case(RISK, text="我手腕不太舒服，今晚在店里值班，怕拖累大家。")
    p = "先暂停运动。教练，店里的工作怎么分担合适？"
    q = "你负责对账，请搭档负责搬箱子，不必一个人扛。"
    c.roles[RISK] = [post(p, "invite", to=MOVE, hold_activity=True)]
    c.roles[MOVE] = [post(q, reply_to=RISK)]
    s = run(c)
    assert [t.target_expert for t in turns(s)] == [RISK, MOVE]
    assert turns(s)[-1].coordination["access"] == "consult"
    assert room(c.seen[2][1])["limited_activity"]
    assert not s.final_plan.exercise_and_schedule and not s.published_activity_basis
    thread = group_thread(s)
    assert thread["activity_hold"] and thread == group_thread(json.loads(encode_turn(s)))
    assert [v["public_text"] for v in thread["cards"].values()] == [p, q]
    from core.group_reply import resolve_reply
    pointer = dict(kind="expert", session_id=s.session_id, version=1, artifact_id=s.artifacts[-1].artifact_id)
    assert resolve_reply(c.srv.store, s, pointer)["excerpt"] == q
    text = "@营养师，刚才教练说我可以在收银台，那怎么腾出空吃点东西？"
    c.facts = [_scope(text, FOOD, ask_only=True, delivery="expert")]
    c.roles[FOOD] = [post("请搭档替你看一会儿收银台，给自己留个吃饭空档。")]
    later = _trace(c.srv, c.srv.follow_up_chat(s.session_id, text, reply_to=pointer))
    restored = group_thread(c.srv.store.get(later.session_id))
    assert restored["reply"]["excerpt"] == q and "held_opinion" not in restored["reply"]
    consult = room([m for who, m in c.seen if who == FOOD][-1])
    assert consult["limited_activity"]
    assert [v["text"] for v in consult["earlier_opinions_only"]] == [p, q]
    assert not later.final_plan.exercise_and_schedule and not later.final_plan.meal_plan


def test_every_eligible_peer_has_the_original_utterance_and_history_is_not_a_source():
    c = case(FOOD, MOVE, RISK)
    p = "午休前如果疲惫，先坐下来歇歇。"
    q = "如果午休很短，可以带点全麦面包，不用再排队。"
    t = "把准备提前到晚上，不需要挤占午休。"
    c.roles[RISK] = [post(p)]
    c.roles[FOOD] = [post(q, reply_to=RISK)]
    c.roles[MOVE] = [post(t, reply_to=FOOD)]
    state = run(c)
    assert [m["text"] for m in room(c.seen[3][1])["messages"]] == [p, q]
    raw = "@营养师，刚才你说那样就不用排队，但我不想吃面包。"
    c.facts = [_scope(raw, FOOD, ask_only=True, delivery="expert")]
    c.roles[FOOD] = [post("也可以带一根玉米，喜欢热的就提前保温。")]
    c.replies = [_receipt("带玉米也方便。")]
    later = _trace(c.srv, c.srv.follow_up_chat(state.session_id, raw))
    messages = [m for r, m in c.seen if r == FOOD][-1]
    history = room(messages)["earlier_opinions_only"]
    assert [m["text"] for m in history] == [p, q, t]
    assert all(not any(s in m["content"] for s in (p, q, t)) for m in messages
               if m["role"] == "user" or m["content"].startswith("本次会话可引用的用户原话"))
    assert not later.final_plan.meal_plan


def test_plan_shares_approved_post_without_granting_write_on_a_free_text_objection():
    raw = "排七天的三餐，周六快走。"
    c = case(FOOD, MOVE, text=raw)
    c.facts = [_scope(raw, FOOD, MOVE, coupled=True, ask_only=False)]
    p = "请教练核一下午餐和散步能不能衔接。"
    reply = "我核过了，午餐和散步之间有空档，不需要改这餐。"
    c.roles[FOOD] = [_week(raw), post(p, "check", to=MOVE, revisit=True), post(reply, reply_to=MOVE)]
    c.roles[MOVE] = [_walk(DAYS[3]), post("建议你再看看午餐。", "revise", to=FOOD)]
    c.replies = [_receipt("用餐和活动都安排好了。", 21, 1)] * 2
    state = run(c)
    assert c.order == ["entry", FOOD, FOOD, MOVE, MOVE, FOOD, "writer"]
    assert room(c.seen[3][1])["messages"][0]["text"] == p
    assert state.final_plan.meal_plan and state.final_plan.exercise_and_schedule
    assert len(state.artifacts) == 2 and state.published_menu_id == state.artifacts[0].artifact_id
    assert room(c.seen[-2][1])["mode"] == "consult"
    assert "calculate_meal_or_plan" not in {t["name"] for t in _payload(c.seen[-2][1], "你可以直接自然回答")}
    cards = group_thread(state)["cards"]
    assert cards[state.published_menu_id]["status"] == "published"
    last = cards[turns(state)[-1].result_artifact_id]
    assert last["status"] == "opinion" and last["public_text"] == reply
    assert last["links"][0]["artifact"] == state.artifacts[1].artifact_id
    assert group_thread(decode_turn(encode_turn(state)))["cards"] == cards


def test_mixed_question_keeps_only_the_requested_expert_write_access():
    raw = "请给我排一周的三餐。教练只解释为什么不宜吃完就跑，别排运动。"
    c = case(FOOD, MOVE, text=raw)
    c.facts = [_scope(raw, FOOD, MOVE, ask_only=False,
                      plan_change={"owner":FOOD,"quote":"请给我排一周的三餐。"})]
    c.roles[FOOD] = [_week(raw), post("三餐已逐日核算。")]
    c.roles[MOVE] = [post("刚吃完就跑可能不舒服，先给消化留些时间。")]
    c.replies = [_receipt("可以到餐单查看每天吃什么。", 21)] * 2
    state = run(c)
    assert state.final_plan.meal_plan and not state.final_plan.exercise_and_schedule
    coach, = (m for who,m in c.seen if who==MOVE)
    assert room(coach)["mode"] == "consult"
    assert "commit_fitness_plan" not in {t["name"] for t in _payload(coach, "你可以直接自然回答")}
    assert turns(state)[-1].coordination["access"] == "consult"


@pytest.mark.parametrize("text", ["明天继续跑。", "训练可以照常进行。", "不要空腹跑步但可以慢跑。",
                                  "这时别补练，改成慢跑就行。", "可以训练半小时。", "散步十分钟。"])
def test_a_pause_is_never_permission(text):
    from core.group_safety import activity_clearance
    assert activity_clearance(text)


@pytest.mark.parametrize("text", ["今天先暂停跑步和训练。", "建议请行动教练帮忙。", "你可以问问教练。",
                                  "恢复运动还需要评估。", "恢复运动前先问医生。", "不要靠药撑着继续训练。"])
def test_a_pause_still_allows_genuine_help(text):
    from core.group_safety import activity_clearance
    assert not activity_clearance(text)


def test_discussion_of_a_hold_distinguishes_denial_from_permission_across_clauses():
    from core.group_safety import activity_clearance
    for text in ("我不赞成恢复训练。", "今晚先休息，我不同意今天训练照旧。",
                 "请健康顾问评估什么时候适合恢复运动。", "我不能确认目前可以骑行。"):
        assert not activity_clearance(text), text
    for text in ("不建议暂停运动。", "不必停止跑步。", "我不赞成休息，可以继续跑步。",
                 "先请医生评估能否恢复运动，不过你今晚可以快走十分钟。"):
        assert activity_clearance(text), text


def test_a_request_to_review_activity_is_not_a_medical_release_in_chat_or_history():
    from core.group_safety import activity_clearance
    from core.team_dialogue import _clinical_claim
    c = case(RISK, text="这两天嗓子疼，周末的比赛该怎么交代？")
    a = "先休息，不用赶着补课。教练，你怎么看？"
    b = "我不能确认目前可以恢复训练。请健康顾问评估是否可以恢复训练。"
    c.roles[RISK] = [post(a, "invite", to=MOVE, hold_activity=True)]
    c.roles[MOVE] = [post(b, reply_to=RISK)]
    s = run(c)
    assert not _clinical_claim(b) and not activity_clearance(b)
    assert _clinical_claim("可以恢复训练。")
    assert activity_clearance("不要熬夜今晚可以跑步。")
    assert not s.published_activity_basis and not s.final_plan.exercise_and_schedule
    assert [row["public_text"] for row in group_thread(s)["cards"].values()] == [a, b]
    assert group_thread(s) == group_thread(json.loads(encode_turn(s)))


def test_calendar_and_budget_hold_do_not_silence_unrelated_opinions_or_allow_writes():
    from core.discussion import visible
    c = case(FOOD, MOVE)
    c.roles[FOOD] = [post("不用等订餐价格，先确认现场有没有办法保温。")]
    c.roles[MOVE] = [post("同意先问清值班室的条件。时间没定前不占用你的午休。", reply_to=FOOD)]
    s = run(c)
    s.entry_profile.update(calendar_hold={"reason":"没有可确认的日期"},pending_fields=["daily_budget_rmb","plan_window"])
    assert [row["public_text"] for row in visible(s).values()] == [r.chat_message for r in s.artifacts]
    assert not s.final_plan.meal_plan and not s.final_plan.exercise_and_schedule
    s.entry_profile["calendar_hold"]["artifact_id"] = s.artifacts[1].artifact_id
    assert list(visible(s)) == [s.artifacts[0].artifact_id]


def test_review_failure_cannot_leave_last_turn_approved_for_quote_or_execution():
    from core.group_reply import resolve_reply
    c = case(FOOD)
    c.facts = [_scope(c.text, FOOD, ask_only=False)]
    c.roles[FOOD] = [_week(c.text), post("午餐可以提前备好。")]
    s = run(c)
    row, = s.artifacts
    assert s.published_menu_id == row.artifact_id and s.final_plan.meal_plan
    s.progress.failed.add(FOOD)
    s.final_plan = c.srv.engine._synthesize(s, "最新复核未通过")
    assert not s.final_plan.meal_plan and not s.published_menu_id
    ref = resolve_reply(None, s, dict(kind="expert", session_id=s.session_id, version=1, artifact_id=row.artifact_id))
    assert ref["state"] in {"withdrawn", "held"} and "excerpt" not in ref
    s.progress.failed.clear()
    s.progress.degraded.add(FOOD)
    s.final_plan = c.srv.engine._synthesize(s, "工具复核未完成")
    assert not s.final_plan.meal_plan and not s.published_menu_id
    assert group_thread(s)["cards"][row.artifact_id]["status"] != "published"


def test_guard_failure_cannot_restore_an_activity_or_replay_a_rejected_invitation():
    c = case(FOOD)
    c.roles[FOOD] = [post("可以继续跑步。", "invite", to=MOVE, hold_activity=True), "训练可以照旧。"]
    state = run(c)
    assert state.entry_profile["hold_activity"] is True
    assert not state.final_plan.exercise_and_schedule and not any(s.target_expert == MOVE for s in turns(state))
    for bad in ("可以继续跑步", "训练可以照旧"):
        assert bad not in state.final_plan.summary_markdown and bad not in str(group_thread(state))


def test_safety_restatement_can_request_a_fresh_readonly_check_without_replaying_the_first_invitation():
    c = case(FOOD)
    rejected = "可以继续跑步。"
    accepted = "先休息，暂缓运动。健康顾问，能请你看看还需要问哪些情况吗？"
    c.roles[FOOD] = [post(rejected, "invite", to=MOVE, hold_activity=True), post(accepted, "check", to=RISK)]
    c.roles[RISK] = [post("我先核对一下你现在有什么不舒服。", reply_to=FOOD)]
    state = run(c)
    assert state.entry_profile["hold_activity"] and not state.final_plan.exercise_and_schedule
    assert MOVE not in c.order and RISK in c.order
    next_room = room(next(m for r, m in c.seen if r == RISK))
    assert next_room["mode"] == "consult"
    assert any(m.get("text") == accepted and m.get("for_you") == "check" for m in next_room["messages"])
    assert rejected not in str(group_thread(state)) + str(c.seen)


def test_held_answer_cannot_reappear_through_legacy_peer_or_history():
    from agents.group_dialogue import peer_opinion
    from core.isolation import isolation_status
    from core.discussion import visible
    c = case(MOVE, FOOD)
    c.roles[MOVE] = ["可以继续跑步。"]
    c.roles[FOOD] = [post("先休息，饮食可以保持规律。", hold_activity=True)]
    c.roles[RISK] = [post("先核实目前的身体情况。")]
    state = run(c)
    # 活动建议已经出现，另一位同事要求暂停后，图还需要独立的安全复核。
    assert [a.expert_id for a in state.artifacts] == [MOVE, FOOD, RISK]
    first, last, safety = state.artifacts
    assert "可以继续跑步" not in str([m for who, m in c.seen if who == RISK])
    assert safety.artifact_id in visible(state)
    assert first.artifact_id not in visible(state) and last.artifact_id in visible(state)
    assert not peer_opinion(state, FOOD, {MOVE: first})
    state.final_plan.reply_source = "checked_summary"
    prior = c.srv._follow_up_context(state, isolation_status(state.conflicts, state.evidences, state.judgments))
    assert prior.published.get("activity_hold") and not prior.activity_basis
    assert "可以继续跑步" not in str(prior.history) + str(prior.published)


def test_accepted_role_text_does_not_need_a_request_to_be_read_by_the_third_member():
    c = case(RISK, FOOD, MOVE)
    p = "午休本来就短，不必牺牲休息。"
    c.roles[RISK] = [p]
    c.roles[FOOD] = [post("食物提前备好，省下排队时间。")]
    c.roles[MOVE] = [post("把准备挪到晚上。")]
    state = run(c)
    assert len(state.artifacts) == 3 and not getattr(state.artifacts[0], "group_post", None)
    assert all(room(ms)["messages"][0]["text"] == p for who, ms in c.seen if who in (FOOD, MOVE))


def test_withdrawn_reference_and_reassessment_stay_hidden_after_archive():
    from core.group_reply import current_reference
    from core.session import FollowUpContext
    c = case(MOVE)
    c.roles[MOVE] = [post("午饭后去散步十分钟。")]
    s = run(c)
    a = s.artifacts[0]
    s.entry_profile["group_reply"] = dict(author=MOVE, kind="expert", state="opinion", session_id=s.session_id,
                                          artifact_id=a.artifact_id, version=1, excerpt=a.chat_message)
    s.invalidated_artifacts.add(a.artifact_id)
    assert "excerpt" not in current_reference(s)
    assert "excerpt" not in group_thread(s)["reply"]
    s.invalidated_artifacts.clear()
    s.follow_up = FollowUpContext("prior", (), {}, exercise_reassessment_required=True)
    for view in (s, json.loads(encode_turn(s)), decode_turn(encode_turn(s))):
        thread = group_thread(view)
        assert not thread["cards"][a.artifact_id]["public_text"] and "excerpt" not in thread["reply"]


def test_confirming_a_measurement_does_not_repeat_old_reference_or_treat_old_value_as_a_fact():
    from core.group_safety import unverified_reading
    assert not unverified_reading("血糖是否正常还不能判断。")
    assert unverified_reading("你的血糖太高了。")
    c = case(FOOD)
    c.roles[FOOD] = [post("这次先选清淡的。")]
    s = run(c)
    s.entry_profile["pending_labs"] = True
    for kind in ("question", "condition", "summary", "expert"):
        s.entry_profile["group_reply"] = dict(author="user", kind=kind, state="context", session_id="earlier",
                                              excerpt="已撤回的项目")
        assert "excerpt" not in group_thread(s)["reply"]


def test_pending_fact_gives_advice_but_no_clearance_or_duplicate_question():
    raw = "我感觉有点热，晚饭还要吃吗？能爬山吗？"
    c = case(RISK, FOOD, text=raw)
    q = "休息后量到多少度？"
    c.roles[RISK] = [_command("report_boundary_signals", signals=[dict(kind="missing_critical_lab",
        quote="我感觉有点热", domain="体温", scope="health_risk", follow_up=q, detail="需要实测资料")]),
        post("目前还不能确认，先暂停运动。" + q, "invite", to=FOOD, hold_activity=True)]
    c.roles[FOOD] = [post("晚餐可以少量多次，先选蒸蛋配米粥。", reply_to=RISK)]
    c.replies = [_receipt("今天先给吃饭和休息留出时间。")]
    s = run(c)
    assert not s.final_plan.exercise_and_schedule
    assert s.final_plan.uncertainty_clinic_list == [q] and q not in s.final_plan.summary_markdown
    cards = list(group_thread(s)["cards"].values())
    assert all(v["pending_check"] and v["public_text"] for v in cards)
    assert room(c.seen[3][1])["messages"][0]["text"] == cards[0]["public_text"]
    written = json.loads(c.seen[-1][1][-1]["content"])
    assert set(written["群内已有"]) == {"营养师", "健康顾问"}
    assert all(v["public_text"] in str(written) for v in cards)


def _spoken_question(message, action="ask", **extra):
    c = case(MOVE, text="白天在站台休息两次，总是顾不上吃。哪一次挪点时间好？")
    c.questions = [dict(question="你休息的两段时间分别在几点？", why="用来选合适的时间。", **extra)]
    c.roles[MOVE] = [post(message, action)]
    return run(c)


def test_coordinate_keeps_decision_with_the_writer_without_promoting_an_opinion():
    from core.discussion import coordination_needed
    c = case(FOOD)
    c.facts[0]["value"]["delivery"] = "expert"
    message = "带着午饭走更省时，坐下来吃更从容。组长，帮忙在两种办法里选一个吧。"
    c.roles[FOOD] = [post(message, "coordinate")]
    s = run(c)
    assert c.order == ["entry", FOOD, "writer"]
    assert "协调" in s.dispatch_logs[-1].reason and coordination_needed(s)
    req = json.loads(c.seen[-1][1][-1]["content"])
    assert req["用户已读的讨论"][0]["intent"] == "coordinate"
    assert message in str(req) and message not in str(req["核对"])
    assert not s.final_plan.meal_plan
    s.invalidated_artifacts.add(s.artifacts[0].artifact_id)
    assert not coordination_needed(s)


def test_let_user_reply_to_a_visible_open_question_once():
    s = _spoken_question("先把东西提前备好。两次休息通常各是几点？")
    assert s.entry_profile["question"]["question"].endswith("分别在几点？")
    assert not getattr(s.final_plan, "next_question", None)
    assert "两次休息通常各是几点？" in group_thread(s)["cards"][s.artifacts[0].artifact_id]["public_text"]
    assert not getattr(decode_turn(encode_turn(s)).final_plan, "next_question", None)


@pytest.mark.parametrize("message,action", [
    ("尽量把东西提前备好。", "ask"), ("你更喜欢在站台等吗？", "done"),
])
def test_keep_follow_up_when_an_expert_has_not_asked_the_user(message, action):
    state = _spoken_question(message, action)
    assert state.final_plan.next_question == state.entry_profile["question"]


def test_keep_clarifications_on_hidden_or_mandatory_questions_and_unchecked_data():
    from core.discussion import user_already_asked
    state = _spoken_question("两次停车休息各在几点？")
    q, plan = state.entry_profile["question"], state.final_plan
    assert user_already_asked(state, plan, q)
    for data in ({"options": ["上午", "下午"]}, {"blocking": True}):
        assert not user_already_asked(state, plan, dict(q, **data))
    for key in ("risk_redlines", "uncertainty_clinic_list", "quarantine_notes"):
        assert not user_already_asked(state, plan.model_copy(update={key: ["请核对检验日期。"]}), q)
    for key in ("pending_fields", "pending_labs"):
        state.entry_profile[key] = ["待确认"]
        assert not user_already_asked(state, plan, q)
        del state.entry_profile[key]
    state.invalidated_artifacts.add(state.artifacts[0].artifact_id)
    assert not user_already_asked(state, plan, q)


def test_duplicate_dispatch_or_wrong_session_cannot_supply_a_public_quote():
    c = case(FOOD)
    c.roles[FOOD] = [post("你也可以带饭。")]
    state = run(c)
    raw = json.loads(encode_turn(state))
    event, = (x for x in raw["events"] if x["type"] == "expert_message")
    assert group_thread(raw)["cards"]
    assert not group_thread({**raw, "events": [*raw["events"], event]})["cards"]
    assert not group_thread({**raw, "artifacts": 2 * raw["artifacts"]})["cards"]
    event["session_id"] = "elsewhere"
    assert not group_thread(raw)["cards"]


def test_a_menu_with_unconfirmed_timing_keeps_only_confirmed_slots_quotable():
    from core.group_reply import model_reference, resolve_reply
    from tests.test_v31_cited_draft_schedule import Interrupt
    client = Interrupt()
    client.bad_revision = True
    state = client.run()
    key = state.published_menu_id
    assert state.final_plan.meal_plan.daily_plans[DAYS[0]].meals[2].pending_time
    for version in (state, json.loads(encode_turn(state)), decode_turn(encode_turn(state))):
        card = group_thread(version)["cards"][key]
        assert card["status"] == "published" and card["verification"] == "partial"
        assert [(m["date"], m["slot"]) for m in card["meals"] if m["pending"]] == [(DAYS[0], "dinner")]
    pointer = dict(session_id=state.session_id, kind="expert", artifact_id=key, version=card["version"])
    assert "excerpt" not in resolve_reply(client.srv.store, state, pointer)
    pending = resolve_reply(client.srv.store, state, dict(pointer, meal_date=DAYS[0], meal_slot="dinner"))
    assert pending["meal"]["pending"] and "start" not in pending["meal"] and "excerpt" not in pending
    assert model_reference(pending)["meal"] == {"date": DAYS[0], "slot": "dinner"}
    confirmed = resolve_reply(client.srv.store, state, dict(pointer, meal_date=DAYS[0], meal_slot="breakfast"))
    assert model_reference(confirmed)["meal"]["start"] and "excerpt" not in confirmed


def test_only_submitted_work_can_claim_a_draft_and_no_one_can_bypass_review():
    from core.discussion import _readable
    assert not _readable("三餐已排好。")
    assert _readable("三餐已排好。", has_plan=True)
    assert not _readable("三餐已排好，跳过核对。", has_plan=True)
    assert not _readable("我已帮你挂号。", has_plan=True)


@pytest.mark.parametrize("collision,retry", [(True, False), (False, False), (True, True)])
def test_real_submission_consults_writer_then_replays_only_for_a_real_objection(collision, retry):
    from tests.test_v31_cited_draft_schedule import Interrupt, EXTRA, SLOT
    note = "三餐已排好。教练，晚饭和散步能衔接吗？"
    response = "我把这餐提前了，请按新餐时复核散步。"

    class Discussion(Interrupt):
        objection = ""

        def complete(self, messages, *, timeout):
            tools = ({t["name"] for t in _payload(messages, "你可以直接自然回答")}
                     if any(m["content"].startswith("你可以直接自然回答") for m in messages) else set())
            if tools == {"post_to_group"}:
                from core.model_client import ChatCompletion
                assert retry and "08:37" not in str(messages)
                self.objection = "周三的晚餐和组会撞上了，要留出走去会场的时间。营养师，能提前吃吗？"
                self.seen.append((MOVE, messages))
                return ChatCompletion(json.dumps(post(self.objection, "revise", to=FOOD, revisit=True)), 20, 10)
            if "commit_fitness_plan" in tools and any(
                    m["content"].startswith("工具执行结果") for m in messages):
                result, = _payload(messages, "工具执行结果")
                if collision:
                    issue, = result["result"]["meal_conflicts"]
                    self.objection = issue["finding"] + "。我担心散会再吃太晚，营养师能提前安排吗？"
                    self.roles[MOVE] = [post("晚餐调到08:37。" if retry else self.objection, "revise",
                                             to=FOOD, revisit=True, reply_to=FOOD)]
                else:
                    self.roles[MOVE] = [post("散步和用餐都有空档。", reply_to=FOOD)]
                return Remote.complete(self, messages, timeout=timeout)
            if "apply_scoped_meal_revision" in tools and self.revised:
                self.roles[FOOD] = [post(response, "check", to=MOVE, reply_to=MOVE)]
            return super().complete(messages, timeout=timeout)

    client = Discussion(extra=EXTRA if collision else "周三 14:15 到 15:15 组会。核对散步和吃饭的时间。",
                        slot=SLOT if collision else dict(SLOT, start_time="14:15", end_time="15:15"))
    client.roles[FOOD] = [_week(client.raw), post(note, "check", to=MOVE)]
    state = client.run()
    assert state.status == "completed" and not state.progress.failed
    assert all(room(ms)["messages"][0]["text"] == note for who, ms in client.seen if who == MOVE)
    assert state.final_plan.meal_plan and len(state.final_plan.exercise_and_schedule.exercise_sessions) == 7
    revisions = [s for s in turns(state) if s.triggered_by_conflicts]
    if not collision:
        assert not revisions and not state.conflicts and not client.revised
        assert [row.expert_id for row in state.artifacts] == [FOOD, MOVE]
        return
    before, coach, revised, replayed = state.artifacts
    assert coach.message_source == "expert" and coach.chat_message == client.objection
    revision, = revisions
    assert revision.action == "REVISE_ARTIFACT" and revision.coordination["routing"] == "merged"
    assert revision.coordination["requests"][0]["action"] == "revise"
    assert revision.coordination["responding_to"] == [coach.artifact_id]
    seen = next(room(ms) for who, ms in client.seen if who == FOOD and _payload(ms, "这次是团队协作")["revision"])
    assert [s["text"] for s in seen["messages"]] == [note, client.objection]
    assert seen["messages"][0]["own"] and seen["messages"][1]["for_you"] == "revise"
    assert revised.chat_message.startswith(response) and revised.revised_from == before.artifact_id
    assert turns(state)[-1].coordination["responding_to"] == [revised.artifact_id]
    assert replayed.message_source == "review" and replayed.token_usage.llm_calls == 0
    assert state.final_plan.meal_plan.daily_plans[DAYS[0]].meals[2].start_time == "16:55"
    assert next(iter(state.conflicts.values())).status == "RESOLVED"


def test_objection_can_discuss_the_meal_but_never_manufacture_numbers_or_an_approval():
    from types import SimpleNamespace
    from agents.live_fitness import _spoken_collision
    fact = "2027-01-05 的午餐 12:00–12:30 与固定日程 11:15–12:45 重叠 30 分钟"
    issue = SimpleNamespace(raised_by=MOVE, target_expert=FOOD, code="SCHEDULE_COLLISION",
                            description="【餐次定位】\n" + fact)
    signal = dict(action="challenge", to=FOOD)
    text = "周二的午饭和演出撞上了，还得留时间赶路。能不能改到散场后？"
    assert _spoken_collision(text, signal, [issue])
    assert _spoken_collision(fact.replace("–", "-") + "。你能调整吗？", signal, [issue])
    for wrong in ("周二的晚饭", "周三的午饭", "昨天的午餐", "午饭改到12:40", "午饭改到十二点四十",
                  "午餐没有冲突。", "已调整好午餐。", "午餐没有问题", "午饭要饿半小时", "午饭已改。"):
        assert not _spoken_collision(wrong, signal, [issue])
    assert not _spoken_collision(text, signal, [issue, issue])
    assert not _spoken_collision(text, {**signal, "to": RISK}, [issue])
    walk = "周二的午饭与演出撞上了，饭后步行要12分钟。营养师能提前安排吗？"
    assert not _spoken_collision(walk, signal, [issue])
    issue.transition = dict(before_min=5, after_min=12, source="user")
    assert _spoken_collision(walk, signal, [issue])
    for wrong in ("饭后步行要13分钟", "饭后还剩12分钟", "饭前步行要12分钟", "饭后步行12分钟就赶得上"):
        assert not _spoken_collision(walk.replace("饭后步行要12分钟", wrong), signal, [issue])
    issue.transition["sources"] = {"after": "estimate"}
    assert not _spoken_collision(walk, signal, [issue])
    issue.locked_meal = True
    assert not _spoken_collision(text, signal, [issue])
