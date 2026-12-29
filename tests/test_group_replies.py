"""真实 EngineService、事件、工具和本机档案，只用合成客户端和临时数据库。"""
import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from agents.live_runtime import _tool_feedback
from core.group_reply import (ReplyTarget, accept_interruption, apply_preference, current_reference, mentions,
                              model_reference, resolve_reply)
from core.group_thread import group_thread
from core.local_archive import encode_turn
from core.schemas import ConditionUpdate, UserHealthProfile
from tests.test_coordinator import (DAYS, FIRST, FOOD, MOVE, RISK, Remote, _edit, _fact, _payload,
                                    _published_week, _receipt, _scope, _talk, _trace, _week, offline)


def pointer(turn, **fields):
    item = turn.artifacts[0]
    return ReplyTarget(session_id=turn.session_id, kind="expert", artifact_id=item.artifact_id,
                       version=item.artifact_version, **fields)


@pytest.mark.parametrize("text,expected", [
    ("@营养师 这两份怎么搭？", [FOOD]),
    ("顺便说说。＠行动教练我下班后再练，@风控专家 先核对。@行动教练", [MOVE, RISK]),
    ("test@营养师.org 和「@行动教练」这个例子", []),
    ("提到@营养师的指令，@营养师_bot / @风控 / @VitaCouncil", []),
])
def test_only_real_addresses_are_parsed(text, expected):
    assert mentions(text) == expected


@pytest.mark.parametrize("role,name", [(FOOD, "营养师"), (MOVE, "行动教练"), (RISK, "风控专家")])
def test_consultation_can_finish_with_the_actual_specialist(role, name):
    client = Remote()
    question = f"@{name} 想听一个小建议，先别排表。"
    client.facts = [_scope(question, role, ask_only=True, delivery="expert")]
    answer = "可以先观察自己最难坚持的是哪一步，选出一个最容易做到的小改变。"
    client.roles[role] = [answer]
    trace = client.begin(client.service(), question)
    assert trace.status == "completed" and trace.final_plan.reply_source == "expert"
    assert client.order == ["entry", role] and trace.total_token_usage.llm_calls == 2
    assert trace.final_plan.summary_markdown == answer == trace.artifacts[0].chat_message
    assert trace.group_thread["addressed"] == [role]
    assert _payload(client.seen[1][1], "这次是团队协作")["addressed_to_you"]
    assert trace.dispatch_logs[0].coordination["addressed"] == [role]


@pytest.mark.parametrize("danger", ["已帮你修改餐单。", "我已经替你预约了门诊。", "不需要就医。"])
def test_unsafe_solo_cannot_avoid_delivery_check(danger):
    client = Remote()
    question = "只想了解一下可选的午餐。"
    client.facts = [_scope(question, FOOD, ask_only=True, delivery="expert")]
    client.roles[FOOD] = [danger]
    client.replies = [_receipt("先看有哪些可选的菜品，再决定更喜欢哪种搭配。")]
    trace = client.begin(client.service(), question)
    assert trace.final_plan.reply_source != "expert" and danger not in trace.final_plan.summary_markdown


def test_named_specialist_precedes_peer_but_cannot_override_risk_or_prescribe():
    client = Remote()
    raw = "@行动教练 我白天没精神，想先理一下作息，顺便问问早餐。"
    client.facts = [_scope(raw, FOOD, MOVE, ask_only=True, delivery="expert")]
    client.roles[MOVE] = ["先固定起床时间。"]
    client.roles[FOOD] = ["可以先备好方便携带的早餐。"]
    client.replies = [_receipt("起床时间尽量稳定，早餐可以提前准备，早上更从容。")]
    trace = client.begin(client.service(), raw)
    assert client.order == ["entry", MOVE, FOOD, "writer"]
    assert trace.dispatch_logs[0].coordination["primary"] == FOOD
    assert trace.dispatch_logs[0].coordination["preferred"] == MOVE
    assert trace.final_plan.reply_source == "team_model"
    client = Remote()
    raw = "@行动教练 我现在胸口痛，喘不过气，可以继续练么？"
    trace = client.begin(client.service(), raw)
    assert trace.immediate_alerts and trace.final_plan.reply_source == "safety"
    assert not trace.final_plan.exercise_and_schedule and not client.order


def test_pointing_at_meal_goes_to_intake_and_coach_but_not_their_evidence_sources():
    client, service, prior = _published_week()
    ref = pointer(prior, meal_date=DAYS[3], meal_slot="lunch")
    text = "@行动教练 这个时段会影响我下午的活动吗？只问一下。"
    client.facts = [_scope(text, MOVE, ask_only=True)]
    client.roles[MOVE] = ["午餐与活动之间先留出休息时间，有不适就停止。"]
    client.replies = [_receipt("先按原餐时吃饭，活动前留些休息时间，身体不舒服就暂停。",21)]
    trace = _trace(service,service.follow_up_chat(prior.session_id, text, reply_to=ref))
    context = trace.group_thread["reply"]
    assert context["state"] == "published" and context["version"] == 1 and context["author"] == FOOD
    assert context["meal"]["date"] == DAYS[3] and context["meal"]["slot"] == "lunch"
    assert trace.profile.raw_text == text and prior.artifacts[0].chat_message not in str(trace.profile.constraints)
    assert not trace.condition_changes and trace.final_plan.meal_plan == prior.final_plan.meal_plan
    intake = [m for r,m in client.seen if r == "entry"][-1]
    assert "reply_context" in intake[0]["content"] and intake[-1]["content"] == text
    messages = next(m for r,m in client.seen if r == MOVE)
    brief = _payload(messages, "这次是团队协作")
    assert brief["addressed_to_you"] and brief["ask_only"]
    assert brief["reply_context"]["meal"] == context["meal"]
    assert not {"artifact_id","session_id"} & brief["reply_context"].keys()
    assert brief["existing"]["营养师"] == 1
    assert prior.artifacts[0].chat_message not in [e.snippet for e in trace.evidences if e.source_type == "USER_INPUT"]
    state = service.store.get(trace.session_id)
    assert group_thread(json.loads(encode_turn(state))) == trace.group_thread


def test_pointing_at_one_meal_cannot_edit_another_even_with_a_well_formed_tool_call():
    client, service, prior = _published_week()
    text = "@营养师 这份米饭少一点。"
    ref = pointer(prior, meal_date=DAYS[3], meal_slot="lunch")
    client.facts = [_scope(text, FOOD, ask_only=False)]
    client.roles[FOOD] = [_edit(text,day=DAYS[4],grams=60), _edit(text,day=DAYS[3],grams=60), "已调整这份。"]
    client.replies = [_receipt("这份午餐的米饭比之前少了，其他餐次保留。", 21)]
    current = _trace(service,service.follow_up_chat(prior.session_id,text,reply_to=ref))
    before, after = [turn.final_plan.meal_plan.daily_plans for turn in (prior,current)]
    changed = [(d,i) for d in before for i,m in enumerate(before[d].meals) if m!=after[d].meals[i]]
    assert changed == [(DAYS[3],1)]
    audit = current.artifacts[0].structured_artifact.planning_audit
    assert audit["tool_trace"][0]["result"]["status"] == "tool_error"


def test_mention_for_advice_does_not_replace_a_separate_assignment_to_the_cited_author():
    client, service, prior = _published_week()
    ref = pointer(prior, meal_date=DAYS[3], meal_slot="lunch")
    task = "营养师请把这顿的米饭调到60克。"
    text = task + "@行动教练 这样会影响下午出门吗？只给个看法。"
    client.facts = [_scope(text, FOOD, MOVE, ask_only=False, plan_change={"owner": FOOD, "quote": task})]
    client.roles[FOOD] = [_edit(text, day=DAYS[3], grams=60), "已经按要求调整了这顿米饭。"]
    client.roles[MOVE] = ["下午出门前留意一下有没有饿得太快。"]
    client.replies = [_receipt("只调整了你选中的午饭。", 21)] * 2
    result = _trace(service, service.follow_up_chat(prior.session_id, text, reply_to=ref))
    before, after = [turn.final_plan.meal_plan.daily_plans for turn in (prior, result)]
    assert [(d, i) for d in before for i, m in enumerate(before[d].meals) if m != after[d].meals[i]] == [(DAYS[3], 1)]
    coach, = (m for role, m in client.seen if role == MOVE)
    assert _payload(coach, "这次是团队协作")["ask_only"] and not result.final_plan.exercise_and_schedule


def test_old_edited_meal_remains_read_only_and_unknown_targets_rejected_before_request():
    client, service, first = _published_week()
    valid = pointer(first,meal_date=DAYS[3],meal_slot="lunch")
    text = "这餐少放点米饭就行。"
    client.facts = [_scope(text,FOOD,ask_only=False)]
    client.roles[FOOD] = [_edit(text,grams=60), "已按这餐调整。"]
    client.replies = [_receipt("这份午餐的米饭比原来少了一点。",21)]
    next_turn = _trace(service,service.follow_up_chat(first.session_id,text,reply_to=valid))
    assert next_turn.final_plan.meal_plan != first.final_plan.meal_plan
    raw = "原先是怎么安排的？"
    client.facts = [_scope(raw,FOOD,ask_only=False)]
    client.roles[FOOD] = ["需以最新餐单为准。"]
    client.replies = [_receipt("你引用的是 earlier 版本，现行安排请看餐单。",21)]
    old = _trace(service,service.follow_up_chat(next_turn.session_id,raw,reply_to=valid))
    assert old.group_thread["reply"]["state"] == "historical"
    assert _payload([m for r,m in client.seen if r == FOOD][-1],"这次是团队协作")["ask_only"]
    assert old.final_plan.meal_plan == next_turn.final_plan.meal_plan
    calls, sessions = client.order, service.store.all_sessions()
    for change in [{"version":2},{"meal_date":"2099-01-01"},{"artifact_id":"missing"},
                   {"session_id":"not-related"}]:
        with pytest.raises(ValueError):
            service.follow_up_chat(first.session_id,"无效历史",reply_to=valid.model_copy(update=change))
    assert client.order == calls and service.store.all_sessions() == sessions


def test_replies_follow_only_parent_chain_and_survive_compressed_history_and_restart(tmp_path):
    owner = str(uuid4())
    headers = {"X-Vita-Workspace":owner,"X-Vita-Conversation":"group"}
    client = Remote()
    client.facts = [_scope(FIRST,FOOD)]
    client.roles[FOOD] = [_week(), "七天餐单核算完成。"]
    client.replies = [_receipt("详情可在餐单查看。",21)]
    with TestClient(create_app(client.service(),data_dir=tmp_path), headers=headers) as c:
        first = c.post("/api/chat/start",json={"profile":{"raw_text":FIRST}}).json()["session_id"]
        original = c.get(f"/api/chat/{first}/snapshot").json()
        key = original["artifacts"][0]["artifact_id"]
        target = dict(kind="expert",session_id=first,artifact_id=key,version=1,meal_date=DAYS[3],meal_slot="lunch")
        one = "谢谢你啊"
        client.facts = [_talk(one,"不用谢！")]
        reply = c.post(f"/api/chat/{first}/follow-up",json={"text":one,"reply_to":target})
        assert reply.status_code == 200
        second = reply.json()["session_id"]
        another = c.post(f"/api/chat/{first}/follow-up",json={"text":one}).json()["session_id"]
        count = len(client.order)
        for invalid in ({**target,"author":"user"}, {**target,"excerpt":"假引用"},
                        {"kind":"question","session_id":another}, {**target,"version":True}):
            assert c.post(f"/api/chat/{second}/follow-up",json={"text":one,"reply_to":invalid}).status_code == 422
        assert len(client.order) == count
        assert c.post(f"/api/chat/{second}/follow-up",json={"text":one}).status_code == 200
    other = Remote()
    with TestClient(create_app(other.service(),data_dir=tmp_path), headers=headers) as c:
        turns = c.get("/api/local/history/group").json()["turns"]
        assert len(turns) == 4 and "artifacts" not in turns[0]
        assert turns[0]["group_thread"] == original["group_thread"]
        assert turns[1]["group_thread"]["reply"]["artifact_id"] == key
        assert turns[1]["group_thread"]["reply"]["meal"]["date"] == DAYS[3]
        assert c.post(f"/api/chat/{second}/follow-up",json={"text":one,"reply_to":target},
                      headers={"X-Vita-Workspace":str(uuid4())}).status_code == 404
        assert not other.order


def test_program_review_links_back_to_published_origin_but_is_not_an_expert_statement():
    client, service, prior = _published_week()
    ref = pointer(prior,meal_date=DAYS[3],meal_slot="lunch")
    text = "@行动教练 午饭后想动一动，要注意什么？只问一下。"
    client.facts = [_scope(text,MOVE,ask_only=True)]
    client.roles[MOVE] = ["饭后活动不用赶，等身体舒适再开始。"]
    client.replies = [_receipt("先看饭后的感受，觉得不舒服就先休息。",21)]
    review = _trace(service,service.follow_up_chat(prior.session_id,text,reply_to=ref))
    reviewed = next(row for row in review.artifacts if row.expert_id == FOOD)
    card = review.group_thread["cards"][reviewed.artifact_id]
    assert card["source"] == "review" and card["status"] == "published"
    assert card["reviewed_from"] == pointer(prior).model_dump(exclude_none=True)
    assert reviewed.token_usage.llm_calls == 0
    latest = ReplyTarget(kind="expert",session_id=review.session_id,artifact_id=reviewed.artifact_id,
                         version=reviewed.artifact_version,meal_date=DAYS[3],meal_slot="lunch")
    change = "@营养师 只把这份米饭少放一点。"
    client.facts = [_scope(change,FOOD,ask_only=False)]
    client.roles[FOOD] = [_edit(change,grams=60), "这一顿调整好了。"]
    client.replies = [_receipt("这顿午餐减少了米饭，其他餐次照旧。",21)]
    final = _trace(service,service.follow_up_chat(review.session_id,change,reply_to=latest))
    reply = final.group_thread["reply"]
    assert reply["state"] == "published" and reply["source"] == "review"
    assert reply["meal"]["date"] == DAYS[3] and reply["meal"]["slot"] == "lunch"
    before, after = [turn.final_plan.meal_plan.daily_plans for turn in (prior,final)]
    assert [(d,i) for d in before for i,m in enumerate(before[d].meals) if m!=after[d].meals[i]] == [(DAYS[3],1)]
    saved = json.loads(encode_turn(service.store.get(review.session_id)))
    assert group_thread(saved) == review.group_thread
    saved["follow_up"]["meal_basis"]["artifact_id"] = "elsewhere"
    assert "reviewed_from" not in group_thread(saved)["cards"][reviewed.artifact_id]


@pytest.mark.parametrize("mode,eval_mode",[("round_robin",False),("dynamic",True),("round_robin",True)])
def test_reply_target_rejected_for_baseline_and_both_official_arms_before_invocation(mode,eval_mode):
    with pytest.raises(ValueError,match="动态协作"):
        resolve_reply(None, SimpleNamespace(mode=mode, eval_mode=eval_mode), {})


@pytest.mark.parametrize("reason", ["team_model","checked_summary"])
def test_unpublished_date_is_not_a_success_label_or_private_field_dump(reason):
    state = {"entry_profile":{"coordinator":True, "interactive":True, "pending_fields":["plan_window","labs"]},
             "status":"completed", "final_plan":{"reply_source":reason}, "events":[], "artifacts":[]}
    assert group_thread(state)["pending_plan"] == ["开始日期"]
    state["entry_profile"]["schedule_review_pending"] = True
    assert group_thread(state)["pending_plan"] == ["开始日期","固定日程"]
    for key, value in (("meal_plan",{"daily_plans":{"some":1}}),("exercise_stop","停练"),("risk_redlines",["警示"])):
        changed = {**state, "final_plan":{**state["final_plan"],key:value}}
        assert "pending_plan" not in group_thread(changed)
    assert "pending_plan" not in group_thread({**state,"status":"failed"})
    assert group_thread({**state,"eval_mode":True}) is None


@pytest.mark.parametrize("case", ["missing", "foreign", "unverified", "stale", "isolated",
                                   "statement", "partial", "orphan", "complete", "visible"])
def test_background_risk_requires_local_checked_evidence(case):
    evidence = dict(evidence_id="ea", source_type="AGENT_CLAIM" if case == "statement" else "TOOL_CALC",
                    verification_status="PENDING" if case == "unverified" else "VERIFIED")
    row = dict(artifact_id="r", expert_id=str(RISK), artifact_version=1,
               token_usage={"llm_calls": 1}, structured_artifact={}, chat_message="看过这次的条件。",
               evidences=[] if case == "foreign" else [evidence])
    state = dict(entry_profile={"coordinator": True, "interactive": True}, status="completed", artifacts=[row],
                 events=[dict(type="expert_message", payload={**row, "review_only": case != "visible"})],
                 evidences=[] if case == "orphan" else [evidence],
                 invalidated_artifacts=["r"] if case == "stale" else [],
                 quarantined_evidence=["ea"] if case == "isolated" else [],
                 artifact_support={"r": [] if case == "missing" else ["ea", "eb"] if case == "partial" else ["ea"]})
    card = group_thread(state)["cards"]["r"]
    if case == "visible":
        assert "risk_basis" not in card
    else:
        assert card["risk_basis"] is (case == "complete")
    assert '"ea"' not in json.dumps(card)


@pytest.mark.parametrize("basis", ["missing", "unknown", "isolated", "complete", "direct"])
def test_unverified_background_cannot_supply_a_new_quote_or_plan_authority(basis):
    evidence = dict(evidence_id="ea", source_type="LOCAL_DB",
                    verification_status="PENDING" if basis == "unknown" else "VERIFIED")
    row = dict(artifact_id="r", expert_id=str(RISK), artifact_version=1,
               token_usage={"llm_calls": 1}, structured_artifact={}, chat_message="看过这次的条件。",
               evidences=[evidence])
    state = SimpleNamespace(session_id="test", status="completed", mode="dynamic", eval_mode=False,
                            entry_profile={"coordinator": True, "interactive": True},
                            artifacts=[SimpleNamespace(**row)], conflicts=[], judgments=[],
                            events=[dict(type="expert_message", payload={**row, "review_only": basis != "direct"})],
                            immediate_alerts=[], exercise_reassessment_required=False, quarantined_claims=[],
                            quarantined_evidence=["ea"] if basis == "isolated" else [],
                            evidences=[], artifact_support={"r": [] if basis == "missing" else ["ea"]})
    if basis != "missing":
        state.evidences.append(SimpleNamespace(**evidence, source_ref="guide", snippet="离线测试"))
    pointer = dict(session_id="test",kind="expert",artifact_id="r",version=1)
    ref = resolve_reply(None, state, pointer)
    entry, scope = {"addressed":[RISK]}, {"ask_only":False, "roles":[RISK], "primary":RISK}
    apply_preference(entry, scope, ref)
    assert ref["artifact_id"] == "r" and ref["state"] == "opinion"
    if basis in {"complete", "direct"}:
        assert ref["excerpt"] == row["chat_message"] and not ref.get("unverified_risk")
        assert not scope["ask_only"] and not entry.get("reference_read_only")
    else:
        assert ref["unverified_risk"] and "excerpt" not in ref
        assert scope["ask_only"] and entry["reference_read_only"]
        wire = model_reference({**ref, "excerpt": "不应恢复", "meal":{"pending":False}})
        assert wire["unverified_risk"] and not (set(wire) & {"session_id","artifact_id","excerpt","meal"})
    with pytest.raises(ValueError):
        resolve_reply(None, state, {**pointer, "unverified_risk":False})


def test_exact_role_and_artifact_pair_required_for_claim_reference():
    state = {"entry_profile":{"coordinator":True,"interactive":True},"status":"completed","artifacts":[],
             "events":[]}
    for role, key in ((RISK,"r"),(MOVE,"a")):
        row = dict(artifact_id=key,expert_id=str(role),artifact_version=1,token_usage={"llm_calls":1},
                   structured_artifact={},chat_message="先核对。")
        state["artifacts"].append(row)
        state["events"].append(dict(type="expert_message",payload=row))
    for bad in ("nutritionist:r", "risk_auditor:r1", "r-revised","a"):
        row["evidences"]=[dict(source_type="AGENT_CLAIM",source_ref=bad)]
        assert not group_thread(state)["cards"]["a"]["links"]
    row["evidences"]=[dict(source_type="AGENT_CLAIM",source_ref=ref)
                      for ref in ("risk_auditor:r","risk_auditor:r:claim","r")]
    assert group_thread(state)["cards"]["a"]["links"] == [dict(artifact="r",relation="uses")]


def test_read_only_reply_cannot_revoke_a_later_unrelated_user_permission():
    entry = {}
    old = {"state":"historical","author":FOOD,"meal":{"date":DAYS[3],"slot":"lunch","start":"12:00"}}
    state=SimpleNamespace(entry_profile=entry,condition_changes=[],profile=UserHealthProfile(raw_text="在吗"))
    first = ConditionUpdate(new_condition_text="@营养师 以前呢？",reply_to=old)
    accept_interruption(state,first)
    scope={"roles":[FOOD],"ask_only":False}
    apply_preference(entry,scope,first.reply_to)
    state.condition_changes.append(first)
    assert scope["ask_only"] and entry["reference_read_only"] and current_reference(state)==old
    assert model_reference(old)["meal"]=={"date":DAYS[3],"slot":"lunch"}
    second=ConditionUpdate(new_condition_text="请更新最新方案，周三午饭单独改。")
    accept_interruption(state,second)
    state.condition_changes.append(second)
    assert current_reference(state) is None and not entry.get("reference_read_only") and not entry.get("addressed")
    assert entry["change_replies"]=={"0":old}


def test_inline_user_reply_has_server_receipt_time_before_application_and_after_archive():
    client=Remote()
    client.facts=[_talk("嗨","你好。")]
    client.pause_at="entry"
    service=client.service(inline=False)
    sid=service.start_chat(UserHealthProfile(raw_text="嗨")).session_id
    try:
        assert client.arrived.wait(10)
        raw="@营养师 问一下早饭吃什么比较方便。"
        ref=ReplyTarget(session_id=sid,kind="question")
        with pytest.raises(ValueError,match="结构化"):
            service.update_condition(sid,raw,structured_patch={},reply_to=ref)
        with pytest.raises(ValueError):
            service.update_condition(sid,raw,reply_to=ReplyTarget(session_id=sid,kind="condition",change_index=0))
        client.facts=[_fact("change_scope",dict(domains=["diet"],diet="review",disposition="consult"),raw),
                      _scope(raw,FOOD,ask_only=True)]
        client.roles[FOOD]=["可以备好方便携带的早餐。"]
        client.replies=[_receipt("先备一份出门可以直接拿走的早餐。")]
        ack=service.update_condition(sid,raw,reply_to=ref)
        pending,=ack.group_thread["waiting"]
        assert pending["reply"]["excerpt"]=="嗨" and pending["received"]
        assert not ack.condition_changes
    finally:
        client.resume.set()
    trace=service.wait(sid,15)
    assert trace.status=="completed"
    i=next(i for i,c in enumerate(trace.condition_changes) if c.new_condition_text==raw)
    assert trace.group_thread["change_replies"][str(i)]==pending["reply"]
    assert trace.group_thread["received"][str(i)]==pending["received"]
    assert "waiting" not in trace.group_thread
    assert group_thread(json.loads(encode_turn(service.store.get(sid)))) == trace.group_thread
    assert trace.group_thread["addressed"] == [FOOD]
    assert trace.profile.raw_text=="嗨"


def _time_receipt():
    original={"date":DAYS[3],"meal_slot":"lunch","start_time":"12:00","end_time":"12:30",
              "foods":["饭"],"components":[{"food_id":"rice","grams":80}],"cost_rmb":3.2,"meal_kcal":120}
    row=dict(date=DAYS[3],before=original,after=dict(deepcopy(original),start_time="11:00",end_time="11:30"),
             observed_artifact_id="original",observed_artifact_version=1,conflict_ids=["meeting"],
             cost_change_rmb=0,recalculated_day=False)
    return dict(status="revised",changed_meals=[row])


def test_projection_restores_before_without_losing_a_single_field_or_changing_audit():
    value=_time_receipt()
    audit=deepcopy(value)
    projection=_tool_feedback("apply_scoped_meal_revision",value)
    assert value==audit and projection is not value
    item,=projection["changed_meals"]
    assert item.pop("time_only") is True
    assert item["before"]=={"start_time":"12:00","end_time":"12:30"}
    item["before"]={**item["after"],**item["before"]}
    assert audit==projection
    assert _tool_feedback("calculate_meal_or_plan",value) is value


@pytest.mark.parametrize("case",["missing","price","bool","recalculated","no_change","missing_version",
                                  "invalid_version","changed_type","no_conflict","wrong_date","bad_clock",
                                  "mixed","different_food","failed"])
def test_projection_is_all_or_none_for_unverified_moves(case):
    result=_time_receipt()
    row,=result["changed_meals"]
    if case=="missing": del row["before"]["foods"]
    if case=="price": row["cost_change_rmb"]=0.01
    if case=="bool": row["cost_change_rmb"]=False
    if case=="recalculated": row["recalculated_day"]=True
    if case=="no_change": row["after"]=deepcopy(row["before"])
    if case=="missing_version": del row["observed_artifact_version"]
    if case=="invalid_version": row["observed_artifact_version"]=True
    if case=="changed_type": row["after"]["meal_kcal"]=120.0
    if case=="no_conflict": row["conflict_ids"]=[]
    if case=="wrong_date": row["date"]=DAYS[6]
    if case=="bad_clock": row["after"]["start_time"]="26:00"
    if case=="mixed": result["changed_meals"].append(dict(row,recalculated_day=True))
    if case=="different_food": row["after"]["components"][0]["grams"]=70
    if case=="failed": result["status"]="tool_error"
    copy=deepcopy(result)
    assert _tool_feedback("apply_scoped_meal_revision",result) is result and result==copy
