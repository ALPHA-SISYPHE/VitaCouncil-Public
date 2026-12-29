"""Interactive chat regression tests: failures must be explicit and state-safe."""

from __future__ import annotations

import pytest

from core.model_client import ChatCompletion, ModelCallManager
from agents.registry import MockExpertRegistry
from core.schemas import BlackboardContext, UserHealthProfile
from examples.fitness_chat import AgentTurnError, FitnessChatSession


class SyntheticClient:
    model = "synthetic-chat-only"

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.messages = []

    def complete(self, messages, *, timeout):
        self.messages.append(messages)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return ChatCompletion(response, 3, 2)


def manager_for(client: SyntheticClient) -> ModelCallManager:
    return ModelCallManager(client, max_retries=0, timeout=60)


def test_successful_turn_updates_plan_and_history():
    client = SyntheticClient("第一版答复")
    session = FitnessChatSession(
        manager=manager_for(client), retry_delay=0,
    )

    result = session.send("你好")

    assert result.chat_message == "第一版答复"
    assert session.last_result is result
    assert session.turn == 1
    assert session.last_failed_message is None
    assert session.history == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "第一版答复"},
    ]
    assert result.structured_artifact.planning_audit["mode"] == "model_tool_loop"


def test_failed_turn_does_not_replace_previous_plan_or_pollute_history():
    client = SyntheticClient(
        "第一版答复",
        ConnectionError("synthetic outage"),
        TimeoutError("synthetic timeout"),
    )
    session = FitnessChatSession(
        manager=manager_for(client), max_attempts=2, retry_delay=0,
    )
    first = session.send("先给我一个答复")
    previous_history = [dict(item) for item in session.history]
    failed_message = "把每天运动延长到一小时"

    with pytest.raises(AgentTurnError) as caught:
        session.send(failed_message)

    error = caught.value
    assert error.attempts == 2
    assert "模型服务连接失败" in str(error)
    assert "模型请求超时" in str(error)
    assert session.last_result is first
    assert session.turn == 1
    assert session.history == previous_history
    assert session.last_failed_message == failed_message
    assert session.last_result.structured_artifact.planning_audit["mode"] == "model_tool_loop"
    assert "离线规则兜底" not in session.last_result.chat_message
    assert len(client.messages) == 3
    assert all("已尝试" not in item["content"] for item in session.history)


def test_empty_consultation_does_not_replace_previous_valid_schedule():
    prior = MockExpertRegistry().invoke(
        "fitness_schedule",
        UserHealthProfile(raw_text="安排一周训练", plan_start_date="2026-12-21"),
        BlackboardContext(),
    )
    assert prior.structured_artifact.exercise_sessions
    empty_artifact = prior.structured_artifact.model_copy(update={
        "exercise_sessions": [],
        "planning_audit": {"reason": "consultation"},
    })
    consultation = prior.model_copy(update={
        "artifact_id": "fitness_chat_consultation",
        "artifact_version": prior.artifact_version + 1,
        "revised_from": prior.artifact_id,
        "structured_artifact": empty_artifact,
        "chat_message": "本轮只回答咨询，没有提交新训练安排。",
    })
    session = FitnessChatSession(manager=manager_for(SyntheticClient()), retry_delay=0)
    session.last_result = prior
    session.turn = 1
    session._run_expert_once = lambda _profile, _context, **_kwargs: consultation

    returned = session.send("问一个训练相关问题")

    assert returned is consultation
    assert session.last_result is prior
    assert session.turn == 2
    assert session.history[-2:] == [
        {"role": "user", "content": "问一个训练相关问题"},
        {"role": "assistant", "content": consultation.chat_message},
    ]


def test_transient_model_failure_is_retried_once_and_succeeds():
    client = SyntheticClient(ConnectionError("temporary outage"), "自动恢复后的答复")
    session = FitnessChatSession(
        manager=manager_for(client), max_attempts=2, retry_delay=0,
    )

    result = session.send("继续刚才的计划")

    assert result.chat_message == "自动恢复后的答复"
    assert len(client.messages) == 2
    assert session.turn == 1
    assert session.last_failed_message is None
    assert [item["role"] for item in session.history] == ["user", "assistant"]
    assert session.last_result is result


def test_retry_command_replays_the_failed_message_once():
    client = SyntheticClient(
        ConnectionError("first outage"),
        TimeoutError("second timeout"),
        "恢复后的答复",
    )
    session = FitnessChatSession(
        manager=manager_for(client), max_attempts=2, retry_delay=0,
    )
    failed_message = "每天想运动一小时，而且每天换一种运动"

    with pytest.raises(AgentTurnError):
        session.send(failed_message)
    outcome = session.handle_command("/retry")

    assert outcome.retry_message == failed_message
    result = session.send(outcome.retry_message)
    assert result.chat_message == "恢复后的答复"
    assert session.last_failed_message is None
    assert session.last_result is result
    assert session.turn == 1
    assert session.history == [
        {"role": "user", "content": failed_message},
        {"role": "assistant", "content": "恢复后的答复"},
    ]


def test_new_turn_after_failure_uses_clean_history_and_contiguous_turn_number():
    client = SyntheticClient(
        "旧答复",
        ConnectionError("outage"),
        TimeoutError("timeout"),
        "新答复",
    )
    session = FitnessChatSession(
        manager=manager_for(client), max_attempts=2, retry_delay=0,
    )
    session.send("旧问题")
    failed_message = "这句失败请求不能被写进历史"

    with pytest.raises(AgentTurnError):
        session.send(failed_message)
    result = session.send("新的问题")

    assert result.artifact_id == "fitness_chat_2"
    assert session.turn == 2
    assert session.last_failed_message is None
    assert session.history == [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧答复"},
        {"role": "user", "content": "新的问题"},
        {"role": "assistant", "content": "新答复"},
    ]
    assert failed_message not in str(client.messages[-1])


def test_retry_command_without_failed_turn_is_a_noop():
    session = FitnessChatSession(manager=manager_for(SyntheticClient()))

    outcome = session.handle_command("/retry")

    assert outcome.retry_message is None
    assert outcome.should_exit is False


def test_interactive_default_timeout_matches_documented_30_to_90_second_waits():
    session = FitnessChatSession()

    assert session.manager.timeout == 120.0


def test_interactive_main_retry_command_recovers_without_printing_fallback(monkeypatch, capsys):
    import examples.fitness_chat as fitness_chat

    client = SyntheticClient(
        ConnectionError("outage"),
        TimeoutError("timeout"),
        "恢复后的答复",
    )
    inputs = iter(["失败的请求", "/retry", "/quit"])
    monkeypatch.setattr(fitness_chat, "configure_model_for_probe", lambda: "synthetic")
    monkeypatch.setattr(
        fitness_chat,
        "FitnessChatSession",
        lambda: FitnessChatSession(manager=manager_for(client), max_attempts=2, retry_delay=0),
    )
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(inputs))

    assert fitness_chat.main([]) == 0
    output = capsys.readouterr().out
    assert "本轮失败" in output
    assert "正在重试上一轮失败请求" in output
    assert "恢复后的答复" in output
    assert "离线规则兜底" not in output
