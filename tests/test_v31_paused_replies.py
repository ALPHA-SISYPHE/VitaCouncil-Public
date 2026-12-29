"""旧行动可以定位、追问。原计划、撤销标记和第三方代问都不等同于本人的新建议。"""
from types import SimpleNamespace

import pytest
from core.group_reply import ReplyTarget, resolve_reply, model_reference, _ancestor_path
from core.local_archive import decode_turn, encode_turn
from core.session import PAUSED_REFERENCE_NOTICE, EXERCISE_REASSESSMENT_NOTICE
from tests.test_coordinator import Remote, DAYS, MOVE, RISK, _scope, _receipt, _trace, _talk, offline
from tests.test_team_continuity import _walk

QUESTION = "@行动教练 这条是我受伤前的，现在还要照着走吗？"


def published():
    client = Remote()
    service = client.service()
    first = "请给我排一次周六上午快走。"
    client.facts = [_scope(first, MOVE)]
    client.roles[MOVE] = [_walk(DAYS[3]), "周六上午快走十分钟。"]
    client.replies = [_receipt("可以到行动安排里查看已核对的时段。", 0, 1)]
    turn = client.begin(service, first)
    coach = next(a for a in turn.artifacts if a.expert_id == MOVE)
    assert turn.final_plan.exercise_and_schedule.exercise_sessions
    key = ReplyTarget(session_id=turn.session_id, kind="expert",
                      artifact_id=coach.artifact_id, version=coach.artifact_version)
    return client, service, turn, key


def notice(client, service, sid, mode):
    raw = "再聊一句。"
    client.facts = [_talk(raw, "我在，想接着聊什么？")]
    turn = _trace(service, service.follow_up_chat(sid, raw))
    state = service.store.get(turn.session_id)
    if mode == "stop":
        state.final_plan.exercise_stop = "合成停练回执。"
    if mode in {"self", "other"}:
        state.immediate_alerts = ("合成提醒。",)
        state.self_immediate_alert = mode == "self"
    if mode != "none":
        state.entry_profile.pop("direct_reply", None)
    return state


@pytest.mark.parametrize("kind", ["expert","summary"])
@pytest.mark.parametrize("mode", ["stop","self","other","none"])
def test_stop_applies_only_between_source_and_current_turn(mode,kind):
    client, service, first, key = published()
    old = service.store.get(first.session_id)
    if kind == "summary":
        key = ReplyTarget(session_id=first.session_id, kind=kind)
    # 止于父链，旁支停练不能倒灌。
    notice(client,service,first.session_id,"stop")
    parent = notice(client,service,first.session_id,mode)
    before = encode_turn(parent)
    ref = resolve_reply(service.store, parent, key)
    assert encode_turn(parent) == before
    assert (ref["state"] == "held") is (mode in {"self","stop"})
    assert bool(ref.get("paused_activity")) is (mode in {"self","stop"})
    if ref.get("paused_activity"):
        assert not {"excerpt", "meal"} & ref.keys()
        visible = model_reference(ref)
        assert not {"session_id", "artifact_id", "excerpt"} & visible.keys()
    assert resolve_reply(service.store, old,key)["state"] in {"published","context"}


@pytest.mark.parametrize("emergency", [True,False])
@pytest.mark.parametrize("via", ["expert","summary"])
def test_reference_does_not_restore_activity_even_when_intake_wants_a_new_plan(emergency,via):
    client, service, turn, key = published()
    parent = notice(client,service,turn.session_id,"self" if emergency else "stop")
    if via == "summary":
        key = ReplyTarget(session_id=turn.session_id, kind="summary")
    client.seen.clear()
    client.facts = [_scope(QUESTION,MOVE,ask_only=False)]
    client.roles[MOVE] = [_walk(DAYS[3]), "可以照旧训练。"]
    client.roles[RISK] = ["暂勿沿用旧建议。"]
    result = _trace(service,service.follow_up_chat(parent.session_id,QUESTION,reply_to=key))
    checked = service.store.get(result.session_id)
    assert result.status=="completed"
    assert result.group_thread["addressed"] == [MOVE]
    assert result.group_thread["reply"]["paused_activity"] is True
    assert checked.entry_profile["reference_read_only"] and checked.exercise_reassessment_required
    assert MOVE not in client.order and "writer" not in client.order
    plan = result.final_plan
    assert plan.reply_source=="safety" and not plan.exercise_and_schedule
    note = EXERCISE_REASSESSMENT_NOTICE if emergency else PAUSED_REFERENCE_NOTICE
    assert plan.summary_markdown.count(note)==1
    assert "可以照旧训练" not in plan.summary_markdown
    assert ("紧急求助提醒" in plan.summary_markdown) is emergency
    assert not checked.published_activity_basis
    assert decode_turn(encode_turn(checked)).exercise_notice==note
    assert all("周六上午快走十分钟。" not in str(messages) for _,messages in client.seen)
    for a in result.artifacts:
        if a.expert_id == MOVE:
            assert a.structured_artifact.planning_audit["pause_reason"] == (
                "prior_self_emergency" if emergency else "stopped_reference")
            assert not a.token_usage.llm_calls and not a.structured_artifact.exercise_sessions
    # 只有急症继承全局硬限制，单独引用旧记录不可伪造一次急症。
    from core.isolation import isolation_status
    later = service._follow_up_context(checked,isolation_status(checked.conflicts,checked.evidences,checked.judgments))
    assert later.exercise_reassessment_required is emergency


@pytest.mark.parametrize("recorded", [True,False])
def test_archive_uses_only_selected_parent_chain_to_find_intermediate_stop(recorded):
    from contextlib import nullcontext
    client, service, first, key = published()
    middle = notice(client,service,first.session_id,"stop" if recorded else "none")
    parent = notice(client,service,middle.session_id,"none")
    seen=[]
    def load(sid):
        seen.append(sid)
        return service.store.get(sid)
    def index(owner,conv):
        assert (owner,conv)==("test","one")
        return [dict(kind="team",key=first.session_id,parent=None,exercise_paused=0),
                dict(kind="team",key=middle.session_id,parent=first.session_id,exercise_paused=int(recorded)),
                dict(kind="team",key="unrelated",parent=first.session_id,exercise_paused=1)]
    store=SimpleNamespace(scopes={parent.session_id:SimpleNamespace(owner="test",conversation="one")},
                          archive=SimpleNamespace(list=index),get=load,lock=lambda k:nullcontext())
    ref=resolve_reply(store,parent,key)
    assert bool(ref.get("paused_activity")) is recorded
    assert seen==[first.session_id]
    assert _ancestor_path(service.store,parent,first.session_id)[1] is recorded


def test_cannot_send_client_authored_stop():
    with pytest.raises(ValueError):
        ReplyTarget.model_validate(dict(session_id="test",kind="summary",paused_activity=True))


@pytest.mark.parametrize("source", ["estimate", "user", None])
@pytest.mark.parametrize("cleared", [True,False])
def test_stopped_meal_receipt_does_not_authorize_travel_or_export(source,cleared):
    from core.delivery_summary import stopped_meal_note
    before=SimpleNamespace(activity_basis={"constraints":{"transitions":[
        {"source":source,"scope":"lunch","after_min":10},
        {"source":"user","scope":"exercise","before_min":10}]}})
    s=SimpleNamespace(eval_mode=False,immediate_alerts=(),quarantined_claims=(),follow_up=before,
                      entry_profile={"coordinator":True})
    p=SimpleNamespace(meal_plan=True,exercise_stop="停练",independent_meals=cleared,reply_source="team_model")
    note=stopped_meal_note(s,p)
    assert ("出行安排" in note) is (source=="user")
    assert ("暂不能调整或导出" in note) is not cleared
    assert p.independent_meals is cleared
    p.reply_source="safety"
    assert not stopped_meal_note(s,p)
    p.reply_source="checked_summary"
    s.immediate_alerts=("合成提醒",)
    assert not stopped_meal_note(s,p)
