"""Completed sessions can be continued without rewriting their published turn."""

from __future__ import annotations

from fastapi.testclient import TestClient

from api.main import create_app
from core.mock_service import MockEngineService
from core.service import FollowUpNotReady
from core.schemas import UserHealthProfile


def _profile() -> UserHealthProfile:
    return UserHealthProfile(
        raw_text="最近体检尿酸偏高，想了解日常饮食和活动。",
        plan_start_date="2026-12-24",
        age=30,
        sex="female",
        height_cm=165,
        weight_kg=60,
    )


def test_follow_up_creates_a_new_turn_and_preserves_the_published_parent():
    service = MockEngineService(synchronous=True)
    parent = service.start_chat(_profile())
    parent = service.wait(parent.session_id, timeout=1)
    assert parent.status == "completed"
    assert parent.final_plan is not None

    child = service.follow_up_chat(parent.session_id, "晚餐能换成方便带走的选择吗？")
    assert child.session_id != parent.session_id
    child = service.wait(child.session_id, timeout=1)
    assert child.status == "completed"
    assert child.final_plan is not None
    assert child.profile.raw_text == "晚餐能换成方便带走的选择吗？"

    unchanged_parent = service.get_trace(parent.session_id)
    assert unchanged_parent.status == "completed"
    assert unchanged_parent.final_plan == parent.final_plan
    assert unchanged_parent.events[-1].type == "session_completed"

    context = service.store.get(child.session_id).follow_up
    assert context is not None
    assert context.parent_session_id == parent.session_id
    assert context.history[0] == {"role": "user", "content": parent.profile.raw_text}
    assert context.published["meals"]
    assert context.published["risk"]

    # The previous answer is available as reference context, while the current
    # turn's profile remains only the user's new wording.
    calls = [ctx for _, ctx in service.calls]
    follow_up_contexts = [ctx for ctx in calls if "previous_published_turn" in ctx.memory_hints]
    assert follow_up_contexts
    current = next(
        ctx.memory_hints["previous_published_turn"]
        for ctx in follow_up_contexts
        if "meals" in ctx.memory_hints["previous_published_turn"]
    )
    assert current["session_id"] == parent.session_id
    assert "meals" in current
    assert follow_up_contexts[0].memory_hints["follow_up_history"]


def test_follow_up_endpoint_is_recoverable_and_rejects_a_running_parent():
    service = MockEngineService(synchronous=True)
    with TestClient(create_app(service)) as client:
        started = client.post(
            "/api/chat/start",
            json={"profile": _profile().model_dump(mode="json"), "use_memory": False},
        )
        assert started.status_code == 200
        parent_id = started.json()["session_id"]

        missing = client.post(
            "/api/chat/missing/follow-up", json={"text": "再问一个问题"}
        )
        assert missing.status_code == 404

        invalid = client.post(
            f"/api/chat/{parent_id}/follow-up", json={"text": "   "}
        )
        assert invalid.status_code == 422

        parent = service.store.create(_profile(), mode="dynamic", use_memory=False,
                                      today=service._clock())
        waiting = client.post(
            f"/api/chat/{parent.session_id}/follow-up", json={"text": "再问一个问题"}
        )
        assert waiting.status_code == 409
        assert service.store.get(parent.session_id).status == "running"


def test_follow_up_service_rejects_empty_and_overlong_text():
    service = MockEngineService(synchronous=True)
    parent = service.start_chat(_profile())
    try:
        service.follow_up_chat(parent.session_id, "  ")
    except ValueError as exc:
        assert "非空" in str(exc)
    else:
        raise AssertionError("empty follow-up should be rejected")

    try:
        service.follow_up_chat(parent.session_id, "问" * 8001)
    except ValueError as exc:
        assert "8000" in str(exc)
    else:
        raise AssertionError("overlong follow-up should be rejected")
