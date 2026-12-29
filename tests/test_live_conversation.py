"""Real ConsultationService turns using a synthetic model transport only."""

import json

from agents.conversation.dialogue import ConsultationService
from agents.conversation.session import ConsultationSession, Turn
from core.model_client import ChatCompletion, ModelCallManager


class ConversationClient:
    model = "synthetic-conversation"

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.messages = []

    def complete(self, messages, *, timeout):
        self.messages.append(messages)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return ChatCompletion(response, 5, 4)


def observation(quote, **changes):
    return {"domain": "glucose", "quote": quote, "subject": "self", "polarity": "present",
            "timing": "current", "value": 6.5, "unit": "mmol/L", "measurement": "fasting", **changes}


def check(*observations, **args):
    return json.dumps({"tool": "validate_health_observations", "arguments": {
        "observations": list(observations), **args}}, ensure_ascii=False)


def test_genuine_turns_keep_prior_result_then_replace_explicitly_updated_domain():
    old = "我35岁，空腹血糖6.5 mmol/L。"
    current = "现在复查空腹血糖5.2 mmol/L。"
    client = ConversationClient(check(observation(old)), "请按医生建议复查。",
                                "我可以帮你整理就诊问题。",
                                check(observation(current, value=5.2)), "已记录本次复查。")
    service = ConsultationService(manager=ModelCallManager(client))
    service.session("risk_auditor").profile.age = 35
    first = service.send("risk_auditor", old)
    second = service.send("risk_auditor", "就诊时应该问什么？")
    third = service.send("risk_auditor", current)
    assert first.result.structured_artifact.risk_flags == ["HYPERGLYCEMIA"]
    assert second.result.structured_artifact.risk_flags == ["HYPERGLYCEMIA"]
    assert third.result.structured_artifact.risk_flags == []
    assert [first.result.artifact_version, second.result.artifact_version, third.result.artifact_version] == [1, 2, 3]
    assert second.result.revised_from == first.result.artifact_id
    assert first.result.artifact_id in str(client.messages[2])
    assert old in str(client.messages[2])
    assert service.session("risk_auditor").last_result == third.result
    assert service.usage("risk_auditor")["total"]["llm_calls"] == 5


def test_prior_user_quote_can_be_validated_on_later_turn_but_assistant_quote_cannot():
    raw = "空腹血糖6.5 mmol/L"
    fabricated = "尿酸600 umol/L"
    client = ConversationClient("你提到的报告值得核实。另有示例：" + fabricated,
                                check(observation(raw, source_index=0)), "已核实此前原话。",
                                check(observation(fabricated, domain="uric_acid", value=600,
                                                  unit="umol/L", measurement="unknown")), "示例不属于你的报告。")
    service = ConsultationService(manager=ModelCallManager(client))
    service.session("risk_auditor").profile.age = 35
    service.send("risk_auditor", raw)
    valid = service.send("risk_auditor", "请看看我前面说的数值")
    invalid = service.send("risk_auditor", "还有别的检查吗")
    assert valid.tool_events[0]["data"]["findings"][0]["observation"]["quote"] == raw
    assert invalid.tool_events[0]["data"]["rejected"] == ["引用不在用户原话中"]
    assert "HIGH_URIC_ACID" not in invalid.result.structured_artifact.risk_flags


def test_session_reset_does_not_carry_sources_or_usage_into_new_conversation():
    quote = "空腹血糖6.5 mmol/L"
    client = ConversationClient("已记录。", check(observation(quote)), "本次会话没有这个数值。")
    service = ConsultationService(manager=ModelCallManager(client))
    original = service.session("risk_auditor")
    service.send("risk_auditor", quote)
    new = service.new("risk_auditor")
    assert not original.history and not original.ledger_keys
    assert new.session_id != original.session_id
    result = service.send("risk_auditor", "帮我看检查")
    assert result.tool_events[0]["data"]["rejected"] == ["引用不在用户原话中"]
    assert quote not in str(client.messages[1])
    assert service.usage("risk_auditor")["total"]["llm_calls"] == 2


def test_history_keeps_early_user_facts_beyond_recent_dialogue_window():
    session = ConsultationSession("risk_auditor")
    first = session.begin("早先我说过对花生过敏，每天预算20元。")
    session.remember(first, "已记录。")
    for index in range(20):
        turn = session.begin(f"后续问题{index}")
        session.remember(turn, "后续回答")
    assert first.raw_text in [item["content"] for item in session.recent_history(limit=None)]
    assert first.raw_text not in [item["content"] for item in session.recent_history()]
    assert first.raw_text in session.state()["active_quotes"]


def test_complete_caller_profile_and_indexed_sources_reach_model():
    client = ConversationClient("已收到资料。")
    service = ConsultationService(manager=ModelCallManager(client))
    session = service.session("risk_auditor")
    session.profile.age = 36
    session.profile.medications = ["调用方提供的药物"]
    session.profile.caller_extension = {"note": "完整调用方资料"}
    service.send("risk_auditor", "本轮原话")
    prompt = "\n".join(item["content"] for item in client.messages[0])
    assert "完整调用方资料" in prompt and "调用方提供的药物" in prompt
    profile_data = json.loads(next(item["content"].split("\n", 1)[1]
                                  for item in client.messages[0]
                                  if item["content"].startswith("调用方提供")))
    source_data = json.loads(next(item["content"].split("\n", 1)[1]
                                 for item in client.messages[0]
                                 if item["content"].startswith("本次会话可引用")))
    assert profile_data["age"] == 36
    assert profile_data["medications"] == ["调用方提供的药物"]
    assert profile_data["caller_extension"] == {"note": "完整调用方资料"}
    assert profile_data["raw_text"] == "本轮原话"
    assert source_data == [{"source_index": 0, "text": "本轮原话"}]


def test_failed_model_turn_can_retry_without_duplicate_history():
    client = ConversationClient(ConnectionError("synthetic failure"), "现在可以继续。")
    service = ConsultationService(manager=ModelCallManager(client, max_retries=4))
    first = service.send("risk_auditor", "我要咨询")
    assert first.retryable and first.status == "partial"
    second = service.retry("risk_auditor")
    assert second.status == "completed" and not second.retryable
    session = service.session("risk_auditor")
    assert [item["content"] for item in session.history if item["role"] == "user"] == ["我要咨询"]
    assert service.usage("risk_auditor")["total"]["llm_calls"] == 2


def test_repeated_identical_utterance_is_allowed_across_turns():
    session = ConsultationSession("risk_auditor")
    first = session.begin("再次确认")
    session.remember(first, "确认一次")
    second = session.begin("再次确认")
    session.remember(second, "确认两次")
    assert len([item for item in session.history if item["role"] == "user"]) == 2
    session.remember(second, "更新同一回复")
    assert len([item for item in session.history if item["role"] == "user"]) == 2
