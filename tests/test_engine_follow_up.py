from datetime import date

from core.mock_service import MockEngineService
from core.schemas import UserHealthProfile


def test_follow_up_uses_new_user_turn_and_separate_read_only_history():
    service = MockEngineService(synchronous=True, clock=lambda: date(2026, 12, 21))
    first_text = "我最近膝盖不舒服，帮我注意运动限制。"
    first = service.start_chat(
        UserHealthProfile(raw_text=first_text, plan_start_date="2026-12-22")
    )
    old = service.get_trace(first.session_id)
    assert old.status == "completed"
    old_events = old.events

    follow_text = "我刚才说的膝盖现在不疼了，散步要注意什么？"
    second = service.follow_up_chat(first.session_id, follow_text)
    new = service.get_trace(second.session_id)

    assert second.session_id != first.session_id
    assert old.status == "completed"
    assert service.get_trace(first.session_id) == old
    assert new.profile.raw_text == follow_text
    assert new.profile.plan_start_date == "2026-12-22"
    assert new.status == "completed"
    assert all(item.artifact_id not in {old_item.artifact_id for old_item in old.artifacts}
               for item in new.artifacts)

    follow_contexts = [context for _, context in service.calls
                       if context.memory_hints.get("previous_published_turn", {}).get("session_id")
                       == first.session_id]
    assert follow_contexts
    context = follow_contexts[0]
    assert context.latest_artifacts == {}
    history = context.memory_hints["follow_up_history"]
    assert any(row["role"] == "user" and row["content"] == first_text for row in history)
    assert all(row["role"] in {"user", "assistant"} for row in history)
    prior = context.memory_hints["previous_published_turn"]
    assert prior["session_id"] == first.session_id
    assert prior.get("risk") or prior.get("meals") or prior.get("activity")


def test_follow_up_is_rejected_until_parent_turn_is_terminal():
    service = MockEngineService()
    pending = service.store.create(
        UserHealthProfile(raw_text="等待中的请求"), mode="dynamic", use_memory=False
    )

    try:
        service.follow_up_chat(pending.session_id, "继续")
    except ValueError as exc:
        assert "完成本轮" in str(exc)
    else:
        raise AssertionError("nonterminal parent should be rejected")
