"""单专业答疑的实际回执和总控分工共同决定交付。"""
import pytest

from tests.test_coordinator import FOOD, MOVE, RISK, Remote, _receipt, _scope, _talk, _trace, offline


@pytest.mark.parametrize("role,name,answer", [
    (FOOD, "营养师", "把切好的小番茄和无糖酸奶带上，和主食搭在一起。"),
    (MOVE, "行动教练", "坐稳，慢慢抬起脚跟再放下，幅度以舒服为准，出现不适就先停。"),
])
@pytest.mark.parametrize("mention,read_only,choice", [
    (False, False, None), (True, False, None), (True, True, None), (True, True, "expert")
])
def test_real_consultation_receipt_avoids_second_description(role, name, answer, mention, read_only, choice):
    client = Remote()
    service = client.service()
    client.facts = [_talk("有人吗？", "在呢。")]
    prior = client.begin(service, "有人吗？")
    client.seen.clear()
    raw = "只有几分钟，给我一个方便的小建议吧。" + (f"@{name}" if mention else "")
    client.facts = [_scope(raw, role, ask_only=read_only, purposes={role: "给一个简短的建议"},
                           **({"delivery": choice} if choice else {}))]
    client.roles[role] = [answer]
    trace = _trace(service, service.follow_up_chat(prior.session_id, raw))
    assert client.order == ["entry", role]
    assert trace.final_plan.reply_source == "expert" and trace.final_plan.summary_markdown == answer
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert trace.artifacts[0].chat_message == answer
    assert not trace.group_thread.get("reply_to")
    assert trace.group_thread.get("addressed", []) == ([role] if mention else [])


@pytest.mark.parametrize("change", [
    {"delivery": "team"}, {"delivery": ["unknown"]}, {"delivery": None},
    {"ask_only": "false", "delivery": "expert"}, {"coupled": True}, {"purposes": {}},
])
def test_no_default_delivery_without_reliable_delegation(change):
    client = Remote()
    raw = "@营养师 请给点意见。"
    options = {"ask_only": False, "purposes": {FOOD: "介绍一个做法"}} | change
    client.facts = [_scope(raw, FOOD, **options)]
    client.roles[FOOD] = ["先备一小份水果。"]
    client.replies = [_receipt("如果时间紧，可以先从带一份水果开始。")]
    trace = client.begin(client.service(), raw)
    assert trace.final_plan.reply_source != "expert" and "writer" in client.order


@pytest.mark.parametrize("role,text", [
    (FOOD, "水果这份只要17元，约375千卡。"), (FOOD, "我已经修改了你的安排。"),
    (MOVE, "我已经替你预约了门诊。"), (RISK, "请把情况告诉医生。"),
])
def test_no_implicit_delivery_of_unverified_amounts_actions_or_clinical_advice(role, text):
    client = Remote()
    raw = "怎么做方便？"
    client.facts = [_scope(raw, role, ask_only=False, purposes={role: "介绍一条方便的做法"})]
    client.roles[role] = [text]
    client.replies = [_receipt("先了解实际条件，再决定合适的做法。")]
    trace = client.begin(client.service(), raw)
    assert trace.final_plan.reply_source != "expert"
    assert text not in trace.final_plan.summary_markdown
