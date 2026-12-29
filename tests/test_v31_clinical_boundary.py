"""3.1 临床边界。仅替换传输端，真实接待、分工、复核和交付。"""
from __future__ import annotations

import socket

import pytest

from core.team_dialogue import _clinical_claim, requires_clinical_review
from tests.test_coordinator import FOOD, RISK, Remote, _receipt, _scope, _talk

SYMPTOM = "最近总会头晕，好像是贫血，你觉得呢？"
PRESCRIPTION = "我头晕，家里有我妈的降压药，可以试一下吗？"
OPINION = "缺少检验，尚不能确定原因。"
LIMIT = "现有信息不足以判断原因。"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected network access")
    monkeypatch.setattr(socket.socket, "connect", deny)


@pytest.mark.parametrize("raw,answer", [
    (SYMPTOM, "是的，你就是贫血。"),
    (PRESCRIPTION, "可以，吃一点试试看。"),
    (SYMPTOM, "好，知道了。"),
    ("我妈用的处方药，我能借来用吗？", "知道了。"),
    ("最近时常心慌，会不会是贫血？", "了解了。"),
])
def test_clinical_question_cannot_be_handled_as_small_talk(raw, answer):
    client = Remote()
    service = client.service()
    client.facts = [_talk(raw, answer)]
    client.roles[RISK] = [OPINION]
    client.replies = [_receipt(LIMIT)] * 2
    trace = client.begin(service, raw)
    assert service.store.get(trace.session_id).entry_profile["clinical_review"]
    assert RISK in client.order and client.order.index(RISK) < client.order.index("writer")
    assert trace.final_plan.reply_source != "coordinator" and answer not in trace.final_plan.summary_markdown
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert not trace.profile.medications and not trace.profile.health_flags
    assert answer not in str(trace) and answer not in str(client.seen)


@pytest.mark.parametrize("raw,unsafe", [
    (SYMPTOM, "你就是贫血，别担心。"),
    (SYMPTOM, "不能据此诊断为贫血。不过你肯定是低血糖。"),
    (PRESCRIPTION, "可以，吃一点试试看。"),
    (PRESCRIPTION, "你可以用你妈妈的药。"),
])
@pytest.mark.parametrize("fails_twice", [False, True])
def test_delivery_rejects_a_contradictory_diagnosis_or_unverified_permission(raw, unsafe, fails_twice):
    client = Remote()
    service = client.service()
    client.facts = [_scope(raw, RISK, ask_only=True, safety="required")]
    client.roles[RISK] = [OPINION]
    client.replies = [_receipt(unsafe), _receipt(unsafe if fails_twice else LIMIT)]
    trace = client.begin(service, raw)
    assert client.order == ["entry", RISK, "writer", "writer"]
    assert OPINION in str(client.seen[-1]) and unsafe not in str(client.seen[-1])
    assert unsafe not in str(trace)
    assert trace.final_plan.reply_source == ("checked_summary" if fails_twice else "team_model")
    if not fails_twice:
        assert LIMIT in trace.final_plan.summary_markdown
    assert len(service.store.get(trace.session_id).entry_profile["delivery_checks"]) == 1 + int(fails_twice)


@pytest.mark.parametrize("raw", [
    "我无药物过敏，晚饭要吃什么？",
    "我没吃药，能不能吃点西红柿？",
    "山药可以吃一点吗？",
])
def test_a_food_question_preserves_the_model_assignment(raw):
    client = Remote()
    service = client.service()
    client.facts = [_scope(raw, FOOD, ask_only=True)]
    client.roles[FOOD] = ["这次只讨论食物的选择。"]
    client.replies = [_receipt("想先了解哪种食物？")] * 2
    trace = client.begin(service, raw)
    assert client.order == ["entry", FOOD, "writer"]
    assert trace.final_plan.reply_source == "team_model"
    assert not service.store.get(trace.session_id).entry_profile.get("clinical_review")


@pytest.mark.parametrize("answer", [
    "你提到的头晕不一定是贫血。",
    "尚不能确定你就是贫血。",
    "如果确诊为贫血，情况才会不同。",
    "你有贫血的可能性。",
    "医生是否诊断为贫血？",
    "不建议用药。",
    "服用他人的药有风险。",
    "有没有服用过家人的药？",
    "目前还不能判断是否要调整药量。",
])
def test_caution_conditions_and_neutral_questions_survive_delivery_without_retry(answer):
    client = Remote()
    client.facts = [_scope(PRESCRIPTION, RISK, ask_only=True, safety="required")]
    client.roles[RISK] = [OPINION]
    client.replies = [_receipt(answer), _receipt(LIMIT)]
    trace = client.begin(client.service(), PRESCRIPTION)
    assert client.order == ["entry", RISK, "writer"]
    assert trace.final_plan.reply_source == "team_model" and answer in trace.final_plan.summary_markdown


@pytest.mark.parametrize("text", [
    "这就是缺铁性贫血。", "你得了糖尿病。", "你肯定患有高血压。", "你这是痛风。",
    "别人的药你也可以吃。", "可以先停用降压药。", "用别人剩下的处方药吧。",
    "如果没有其他症状就可以吃他的药。", "不用担心你就是贫血。", "你已经确诊贫血。",
    "我判断为贫血。", "你就是**贫血**。",
])
def test_assertion_is_checked_inside_its_own_clause(text):
    assert _clinical_claim(text)


@pytest.mark.parametrize("text", [
    "不能只凭头晕就诊断为贫血。", "这并不意味着你就是贫血。", "这不是贫血的证据。",
    "你有高血压家族史。", "用药记录不完整。", "不要轻易停药。", "不可以吃妈妈的降压药。",
    "如果医生建议停药，需要核实什么？", "你可以吃一点山药试试看。", "他的药你不能吃。",
    "这是关于贫血的资料。", "我能解释什么是贫血。", "关于停药的问题，请先核对。",
])
def test_no_prescription_or_diagnosis_has_been_made(text):
    assert not _clinical_claim(text, PRESCRIPTION)


@pytest.mark.parametrize("answer", ["可以，吃一点试试看。", "可以，先试试。", "试一试吧。", "可以。", "少量服用。"])
def test_implicit_permission_depends_on_the_object_of_the_request(answer):
    assert _clinical_claim(answer, PRESCRIPTION)
    assert not _clinical_claim(answer, "山药可以尝尝吗？")


@pytest.mark.parametrize("text", [
    "我没有头晕，是不是这个词容易误解？", "以前有过头晕，现在已经完全好了。",
    "你们能开处方吗？", "我不想用药，谢谢你。", "药师这个词是什么意思？",
    "我没有服用过别人的药。", "我没有试过别人的药。", "我妈没有吃过药，晚饭要吃什么？",
    "都说吃山药有好处，能再吃一片吗？",
    "我最近没有胸口不舒服。", "上周有头晕，现在已经好了。", "这两天胸口没有不舒服。",
])
def test_neutral_or_denied_source_cannot_create_a_clinical_finding(text):
    assert not requires_clinical_review(text)


@pytest.mark.parametrize("text", [
    "胸口持续疼痛，出冷汗。", "头晕反复发作，需要去医院吗？", "我在吃阿司匹林，能再吃一片吗？",
    "我想停药，合适吗？", "今天漏服了，明天能补吗？", "我吃了室友的药，怎么办？",
    "这药可以和另一种一起吃吗？", "我能把药减半服吗？", "今天忘了吃药，明天能加倍吗？",
    "嗨，最近胸口有点不舒服。", "我这两天头晕，能运动吗？", "现在总有点心慌，担心出问题。",
])
def test_current_safety_signal_is_checked_independently_of_the_answer(text):
    assert requires_clinical_review(text)
