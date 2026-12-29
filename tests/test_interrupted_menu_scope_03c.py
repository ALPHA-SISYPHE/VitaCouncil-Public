"""运行中插话只授权局部调整，模型选餐位，服务端保留原版并核对最终改动。"""
from copy import deepcopy

import pytest

from core.engine import Engine
from tests.test_coordinator import DAYS, FOOD, MOVE, RISK, Remote, _command, _fact, _payload, _receipt, _scope, _week, offline


FIRST = "请给我排七天的家常三餐和上午散步，早饭七点半。"
CHANGE = "第三天一早要出发。那天早饭改到六点半，其他都照旧。"


class Conversation(Remote):
    def __init__(self, selection, *, cite=False):
        super().__init__()
        self.api = self.service()
        self.selection = selection
        self.cite = cite
        self.facts = [_scope(FIRST, FOOD, MOVE, coupled=True, ask_only=False)]
        self.roles[FOOD] = [_week(FIRST), "我排好了三餐，请教练看下有没有不合适的地方。"]
        self.roles[RISK] = ["这轮只改用餐时间。"]
        self.replies = [_receipt("可以到餐单和日历里查看安排。", 21, 7)] * 2
        self.sent = False

    def complete(self, messages, *, timeout):
        if any(m["content"].startswith("你可以直接自然回答") for m in messages):
            names = {t["name"] for t in _payload(messages, "你可以直接自然回答")}
            if "commit_fitness_plan" in names:
                walking = _command("commit_fitness_plan", scope="partial_week", knee_injury=False,
                        constraints=dict(scene="outdoor", equipment="none", intensity="low"),
                        sessions=[dict(date=d, start_time="10:00", duration_min=15, exercise="散步") for d in DAYS])
                self.roles[MOVE] = ["已核对" if any(m["content"].startswith("工具执行结果") for m in messages)
                                    else walking]
                if not self.sent:
                    self.sent = True
                    sid, = self.api.store.all_sessions()
                    self.facts = [_fact("change_scope", dict(domains=["calendar", "diet"], disposition="adjust",
                                   meal_time_only=self.selection, diet="review"), CHANGE),
                                  _scope(CHANGE, FOOD, MOVE, coupled=True, ask_only=False)]
                    self.roles[FOOD] = [_command("apply_scoped_meal_revision", date=DAYS[2], meal_slot="breakfast",
                                                 start_time="06:30", end_time="07:00", authorization_quote=CHANGE),
                                        "第三天早餐提前到六点半，食物没换。"]
                    ref = None
                    if self.cite:
                        from core.group_reply import ReplyTarget
                        menu = self.api.store.get(sid).artifacts[0]
                        ref = ReplyTarget(session_id=sid, kind="expert", artifact_id=menu.artifact_id,
                                          version=menu.artifact_version)
                    self.api.update_condition(sid, CHANGE, reply_to=ref)
        return super().complete(messages, timeout=timeout)

    def run(self):
        trace = self.begin(self.api, FIRST)
        assert self.sent
        return self.api.store.get(trace.session_id)


@pytest.mark.parametrize("cite", [False, True])
def test_scoped_update_does_not_replace_the_draft(cite):
    client = Conversation(f"1/{DAYS[2]}/breakfast", cite=cite)
    state = client.run()
    assert "draft_times" in [m for r, m in client.seen if r == "entry"][-1][0]["content"]
    assert state.entry_profile.get("meal_time_edit")
    first, last = [r for r in state.artifacts if r.expert_id == FOOD]
    assert first.artifact_id in state.invalidated_artifacts
    assert state.published_menu_id == last.artifact_id
    assert state.final_plan.meal_plan.daily_plans[DAYS[2]].meals[0].start_time == "06:30"
    assert len(state.final_plan.exercise_and_schedule.exercise_sessions) == 7
    edit = state.entry_profile["meal_time_edit"]
    assert Engine._only_changed_clock(first, last, edit)
    forged = deepcopy(last)
    forged.structured_artifact.daily_plans[DAYS[1]].meals[1].cost_rmb = 99
    assert not Engine._only_changed_clock(first, forged, edit)


def test_verified_time_revision_keeps_the_original_discussion_for_history_only():
    import json
    from core.discussion import visible
    from core.group_reply import ReplyTarget, resolve_reply, model_reference
    from core.group_thread import group_thread
    from core.local_archive import encode_turn, decode_turn
    from tests.test_group_discussion_03c import post

    client = Conversation(f"1/{DAYS[2]}/breakfast", cite=True)
    client.roles[FOOD][-1] = post("我按原来的早餐时间排了，教练能核对上午的散步吗？", "check", to=MOVE)
    state = client.run()
    first, last = [r for r in state.artifacts if r.expert_id == FOOD]
    key = first.artifact_id
    raw = encode_turn(state)
    for turn in (state, decode_turn(raw), json.loads(raw)):
        cards = group_thread(turn)["cards"]
        assert cards[key]["public_text"] == first.chat_message and first.chat_message
        assert cards[key]["status"] == "replaced" and cards[key]["verification"] == "draft"
        assert cards[last.artifact_id]["status"] == "published"
    assert key not in visible(state)
    pointer = ReplyTarget(kind="expert", session_id=state.session_id, artifact_id=key, version=1)
    ref = resolve_reply(client.api.store, state, pointer)
    assert ref["state"] == "replaced" and "excerpt" not in model_reference(ref)
    for reason in ("new_risk", "unpublished", "pending_time", "changed_food"):
        blocked = decode_turn(raw)
        if reason == "new_risk":
            blocked.entry_profile["hold_activity"] = True
        elif reason == "unpublished":
            blocked.published_menu_id = None
        elif reason == "pending_time":
            blocked.final_plan.meal_plan.daily_plans[DAYS[2]].meals[0].pending_time = "新时间待核对"
        else:
            old = next(r for r in blocked.artifacts if r.artifact_id == key)
            old.structured_artifact.daily_plans[DAYS[0]].meals[0].foods = ["另一份餐"]
        assert not group_thread(blocked)["cards"][key]["public_text"]


@pytest.mark.parametrize("selection", [None, "9/2026-12-30/lunch"])
def test_missing_or_unrecognized_slot_never_authorizes_replanning(selection):
    client = Conversation(selection)
    state = client.run()
    assert not state.published_menu_id and not state.final_plan.meal_plan
    assert not state.entry_profile.get("meal_time_edit")
    assert len([r for r in state.artifacts if r.expert_id == FOOD]) == 1


@pytest.mark.parametrize("selection", ["valid", "stale", "consult", "cited_adjustment", "after_question"])
def test_held_draft_is_a_revision_input_only_after_fresh_user_authorization(selection):
    from core.local_archive import encode_turn, decode_turn
    from core.group_reply import ReplyTarget
    from tests.test_v31_cited_draft_schedule import Interrupt, SLOT
    from tests.test_group_discussion_03c import post

    text = "周三傍晚可能要去组会。晚餐挪到会前，菜不换，行不行？先讨论。"
    adjust = selection in {"cited_adjustment", "after_question"}
    if adjust:
        text = "周三傍晚临时需要看摊，晚饭提前些，原来的菜先留着，其余安排照旧。"
    client = Interrupt(when="movement" if adjust else "writer", extra=text)
    client.incoming = [_fact("change_scope", dict(domains=["calendar", "diet"], disposition="adjust" if adjust else "consult",
                                                   diet="review"), text),
                       _scope(text, FOOD, MOVE, coupled=adjust, ask_only=not adjust)]
    client.roles[FOOD].append(post("建议把晚饭提前。菜品不用跟着变。"))
    parent = client.run()
    before = encode_turn(parent)
    initial, response = [a for a in parent.artifacts if a.expert_id == FOOD]
    assert not parent.published_menu_id and not parent.final_plan.meal_plan
    assert initial.artifact_id in parent.invalidated_artifacts
    target = ReplyTarget(session_id=parent.session_id, kind="expert",
                         artifact_id=response.artifact_id, version=response.artifact_version)
    msg = "周三 17:45 到 19:15 组会。就把周三晚饭挪到16:55，菜品和其他安排别动，定下来发给我。"
    if adjust:
        msg = "摊主说会留饭，也不加价。请把周三晚餐提前到16:55，其他都照旧。把餐单和散步定下来吧。"
    last = parent
    if selection == "after_question":
        from tests.test_team_continuity import _trace
        question = "我想先听教练的意见，来回都要走的话怎么留时间？先不动餐单。"
        client.facts = [_scope(question, MOVE, ask_only=True)]
        client.roles[MOVE] = [post("先留出往返和等候时间。")]
        client.replies = [_receipt("可以先考虑往返时间。")] * 2
        last = _trace(client.srv, client.srv.follow_up_chat(parent.session_id, question))
        assert not last.final_plan.meal_plan and not last.final_plan.exercise_and_schedule
    ask = selection == "consult"
    if ask:
        msg = "只是问问提早一小时吃晚饭行吗？不用改。"
    key = f"{9 if selection == 'stale' else 1}/{DAYS[0]}/dinner"
    client.facts = [_scope(msg, FOOD, MOVE, coupled=True, ask_only=ask, meal_time_only=key)]
    if not ask and not adjust:
        client.facts.append(_fact("fixed_schedule", [SLOT], msg.split("。")[0]))
    client.roles[RISK] = [post("没发现新的饮食或活动限制。")]
    client.roles[FOOD] = [_command("apply_scoped_meal_revision", date=DAYS[0], meal_slot="dinner",
                                   start_time="16:55", end_time="17:25", authorization_quote=msg),
                          post("周三晚餐调到16:55，菜品不变。教练，能再核一下散步吗？", "check", to=MOVE)
                          ] if selection == "valid" or adjust else [post("先核实餐位。")]
    client.replies = [_receipt("安排已更新。", 21, 7)] * 2
    client.requests.clear()
    result = client.srv.follow_up_chat(last.session_id, msg, reply_to=target)
    child = client.srv.store.get(result.session_id)
    assert before == encode_turn(parent) and not child.follow_up.meal_basis
    assert not child.follow_up.published.get("meals")
    assert "draft_times" in [m for r, m in client.seen if r == "entry"][-1][0]["content"]
    assert not any("calculate_meal_or_plan" in ts for _, ts in client.requests)
    if selection == "valid" or adjust:
        fresh, = [a for a in child.artifacts if a.expert_id == FOOD]
        assert child.published_menu_id == fresh.artifact_id and child.final_plan.meal_plan
        assert fresh.message_source == "expert" and fresh.group_post["action"] == "check"
        assert "教练，能再核一下散步吗？" in fresh.chat_message
        handoff = next(s for s in child.dispatch_logs if s.target_expert == MOVE)
        assert handoff.coordination["responding_to"] == [fresh.artifact_id]
        assert Engine._only_changed_clock(initial, fresh, dict(date=DAYS[0], meal_slot="dinner"))
        assert len(child.final_plan.exercise_and_schedule.exercise_sessions) == 7
        assert decode_turn(encode_turn(child)).published_menu_id == fresh.artifact_id
    else:
        assert not child.published_menu_id and not child.final_plan.meal_plan
        assert not any("apply_scoped_meal_revision" in ts for _, ts in client.requests)


@pytest.mark.parametrize("joint", [True, False])
def test_schedule_awaiting_confirmation_does_not_discard_the_reviewed_menu(joint):
    from core.group_reply import ReplyTarget
    from core.local_archive import encode_turn
    from tests.test_group_discussion_03c import post
    from tests.test_v31_cited_draft_schedule import Interrupt, SLOT

    text = "30号17:45到19:15要去布置会场。晚饭请帮我挪一下，其他原样保留。"
    client = Interrupt(when="movement", extra=text)
    key = f"1/{DAYS[0]}/dinner"
    # 首次提案的周次和事项无法从引文核准，原餐仍有独立的核验凭据。
    client.incoming = [_fact("change_scope", dict(domains=["calendar", "diet"], disposition="adjust",
                            diet="review", meal_time_only=key), text), _scope(text, FOOD, MOVE, coupled=True, ask_only=False),
                       _fact("fixed_schedule", [SLOT], text)]
    parent = client.run()
    initial = next(r for r in parent.artifacts if r.expert_id == FOOD)
    assert parent.entry_profile["schedule_review_pending"] and not parent.published_menu_id
    assert not parent.final_plan.meal_plan and not parent.final_plan.exercise_and_schedule
    frozen = encode_turn(parent)
    confirmed = "2026年12月30日17:45到19:15布置会场"
    msg = f"确认是{confirmed}，路上十分钟。请只把这天晚饭调到16:55，原菜和其他安排不动。"
    msg += "餐单和散步一起定下来吧。" if joint else "只发餐单，散步让教练口头给意见就行。"
    permit = {} if joint else {"plan_change": dict(owner=FOOD, quote=msg)}
    client.facts = [_scope(msg, FOOD, MOVE, coupled=True, ask_only=False, meal_time_only=key, **permit),
                    _fact("fixed_schedule", [dict(SLOT, date=DAYS[0], label="布置会场")], confirmed)]
    client.roles[RISK] = [post("按已确认的安排预留通勤时间。")]
    client.roles[FOOD] = [_command("apply_scoped_meal_revision", date=DAYS[0], meal_slot="dinner",
                                   start_time="16:55", end_time="17:25", authorization_quote=msg),
                          post("这顿晚饭提前了，教练再看看去会场来得及吗？", "check", to=MOVE)]
    client.replies = [_receipt("餐时已调整。", 21, 7 if joint else 0)] * 2
    client.requests.clear()
    result = client.srv.follow_up_chat(parent.session_id, msg,
        reply_to=ReplyTarget(session_id=parent.session_id, kind="summary"))
    child = client.srv.store.get(result.session_id)
    assert "draft_times" in [m for r, m in client.seen if r == "entry"][-1][0]["content"]
    assert child.profile.fixed_schedule and child.profile.fixed_schedule[0].date == DAYS[0]
    assert child.published_menu_id and bool(child.published_activity_basis) is joint, child.final_plan.summary_markdown
    assert any("commit_fitness_plan" in tools for _, tools in client.requests) is joint
    assert any(brief.get("activity_status") for brief, _ in client.requests) is joint
    author = next(r for r in child.artifacts if r.expert_id == FOOD)
    assert Engine._only_changed_clock(initial, author, dict(date=DAYS[0], meal_slot="dinner"))
    if joint:
        coach = next(r for r in child.artifacts if r.expert_id == MOVE)
        assert coach.message_source == "expert" and coach.chat_message == "已核对"
        assert any(s.coordination.get("responding_to") == [author.artifact_id]
                   for s in child.dispatch_logs if s.target_expert == MOVE)
    assert frozen == encode_turn(parent)


@pytest.mark.parametrize("pickup", ["18:40", "18:55", None])
def test_confirmed_collection_is_scoped_to_real_meal_and_appointment(pickup):
    from core.local_archive import encode_turn, decode_turn
    from tests.test_v31_cited_draft_schedule import Interrupt
    from tests.test_group_discussion_03c import post

    event = "30号有一场彩排，17:30到18:20我在剧场"
    note = f"餐厅已经约好{pickup}取原餐" if pickup else "我还没问过餐厅"
    text = f"{event}。{note}。只改30号晚餐到18:40，其他不动，散步和餐单一起定好。"
    client = Interrupt(extra=text)
    for row in client.roles[FOOD][0]["arguments"]["meals"]:
        row["scene"] = "canteen"
    info = dict(confirmed_pickup=dict(date=DAYS[0], meal_slot="dinner", quote=note)) if pickup else {}
    client.incoming = [
        _fact("change_scope", dict(domains=["calendar", "diet"], disposition="adjust",
              diet="review", meal_time_only=f"1/{DAYS[0]}/dinner"), text),
        _scope(text, FOOD, MOVE, coupled=True, ask_only=False, **info),
        _fact("fixed_schedule", [dict(label="彩排", is_fixed=True, start_time="17:30", end_time="18:20")], event)]
    client.roles[FOOD].extend([_command("apply_scoped_meal_revision", date=DAYS[0], meal_slot="dinner",
                                        start_time="18:40", end_time="19:10", authorization_quote=text),
                               post("原菜不变，请教练再核对时间。", "check", to=MOVE)])
    state = client.run()
    assert state.published_menu_id and state.published_activity_basis, state.final_plan.summary_markdown
    assert state.profile.fixed_schedule[0].date == DAYS[0]
    menu, revised = [a for a in state.artifacts if a.expert_id == FOOD]
    assert Engine._only_changed_clock(menu, revised, dict(date=DAYS[0], meal_slot="dinner"))
    plan = decode_turn(encode_turn(state)).final_plan
    assert bool(getattr(plan, "canteen_checks", None)) == (pickup != "18:40")
    assert ("问过食堂" in plan.summary_markdown) == (pickup != "18:40")


def test_public_edits_keep_only_the_current_verified_clock():
    from agents.live_nutrition import _edit_opinion
    change = [{"after": {"start_time": "12:45", "end_time": "13:15"}}]
    assert _edit_opinion("午餐改到12:45–13:15，教练再看看来得及吗？", change)
    assert not _edit_opinion("午饭还是12:15，费用没变。", change)
    assert not _edit_opinion("可以打八折，最多8块。", change)
    from types import SimpleNamespace
    restricted = SimpleNamespace(planning_audit={"constraint_facts": [
        dict(kind="allergy", food_ids=["peanut"], restriction_tags=["peanut"])]})
    change[0].update(date=DAYS[0], meal_slot="lunch")
    assert _edit_opinion("已给取餐留时间，教练能核对一下吗？", change, restricted)
    assert not _edit_opinion("可以吃一点花生。", change, restricted)
