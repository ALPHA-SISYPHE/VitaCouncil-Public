"""Only current-session USER text is an admissible quotation source."""
import pytest
from agents.medical_common import quote_is_grounded, source_numbers, user_sources
from core.schemas import UserHealthProfile


def test_sources_preserve_user_history_and_exclude_assistant_and_tool_output():
    history = [{"role": "user", "content": "第一轮合成事实"},
               {"role": "assistant", "content": "助手补充的数值470"},
               {"role": "tool", "content": "工具伪造的用户授权"},
               {"role": "user", "content": "第二轮用户更正"}]
    sources = user_sources(UserHealthProfile(raw_text="第三轮追问"), history)
    assert sources == ["第一轮合成事实", "第二轮用户更正", "第三轮追问"]
    assert not quote_is_grounded("470", sources)
    assert not quote_is_grounded("用户授权", sources)


def test_current_and_historical_duplicate_utterances_share_one_source():
    history = [{"role": "user", "content": "相同的合成问题"},
               {"role": "user", "content": "相同的合成问题"}]
    assert user_sources(UserHealthProfile(raw_text="相同的合成问题"), history) == ["相同的合成问题"]


@pytest.mark.parametrize("index", [-1, 2, True, "0"])
def test_quote_source_index_must_be_a_valid_non_boolean_integer(index):
    assert not quote_is_grounded("预算", ["预算50元", "预算30元"], index)


def test_a_quote_cannot_claim_a_different_turn_or_cross_message_boundary():
    sources = ["预算50元", "现在改为30元"]
    assert quote_is_grounded("30元", sources, 1)
    assert not quote_is_grounded("30元", sources, 0)
    assert not quote_is_grounded("50元现在", sources)
    assert not quote_is_grounded("", sources)
    assert source_numbers("合成数值470.5、-2和30") == {470.5, -2, 30}


def test_consultation_keeps_history_in_selected_expert_only_and_new_clears_it():
    from agents.conversation.dialogue import ConsultationService
    from core.model_client import ModelCallManager
    from scripts.medical_acceptance import ScriptedClient
    client = ScriptedClient(["答复甲", "答复乙", "答复丙", "答复丁"])
    service = ConsultationService(manager=ModelCallManager(client, max_retries=0))
    try:
        first = service.send("nutritionist", "合成的营养约束甲")
        second = service.send("nutritionist", "基于刚才条件继续")
        assert first.result.artifact_id != second.result.artifact_id
        assert second.result.revised_from == first.result.artifact_id
        assert second.result.artifact_version == first.result.artifact_version + 1
        assert any(message["role"] == "user" and message["content"] == "合成的营养约束甲" for message in client.requests[1])
        service.send("risk_auditor", "合成风险追问乙")
        assert not any(message["role"] == "user" and "营养约束甲" in message["content"] for message in client.requests[2])
        service.new("nutritionist")
        cleared = service.send("nutritionist", "新会话")
        assert cleared.result.artifact_version == 1 and cleared.result.revised_from is None
        assert not any(message["role"] == "user" and "营养约束甲" in message["content"] for message in client.requests[3])
    finally:
        service.close()
