from __future__ import annotations

import json
import subprocess
import sys
from datetime import date

import pytest

from agents.registry import MockExpertRegistry
from core.model_client import ChatCompletion, ModelCallError, ModelCallManager
from core.schemas import BlackboardContext, ExpertId, UserHealthProfile
from core.service import EngineService, InlineRunner
from eval.trace_audit import load_snapshot
from scripts.run_m2_unified_collision_live import (
    FirstNutritionScheduleMaskRegistry,
    HardLimitClient,
    REQUEST_TIMEOUT_SECONDS,
    _write_json,
    make_profile,
)


class _FakeClient:
    model = "offline-fake"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, messages, *, timeout: float) -> ChatCompletion:
        self.calls += 1
        return ChatCompletion("offline response", prompt_tokens=11, completion_tokens=5)


class _RecordingRegistry:
    def __init__(self) -> None:
        self.seen: list[tuple[ExpertId, UserHealthProfile]] = []

    def invoke(self, expert_id, profile, blackboard_context):
        self.seen.append((ExpertId(expert_id), profile.model_copy(deep=True)))
        return "offline result"


def test_profile_keeps_tuesday_meeting_structured_and_out_of_raw_text():
    profile = make_profile()

    assert profile.plan_start_date == "2026-12-21"
    assert profile.fixed_schedule[0].day_of_week == "Tue"
    assert (profile.fixed_schedule[0].start_time, profile.fixed_schedule[0].end_time) == (
        "18:00", "19:30",
    )
    assert "470" in profile.raw_text
    assert "52元" in profile.raw_text
    assert profile.labs[0].name == "血尿酸"
    assert profile.labs[0].value == 470.0
    assert profile.labs[0].unit == "μmol/L"
    assert "固定组会" not in profile.raw_text
    assert "18:00" not in profile.raw_text
    assert "19:30" not in profile.raw_text


def test_only_first_nutritionist_call_has_fixed_schedule_hidden():
    delegate = _RecordingRegistry()
    registry = FirstNutritionScheduleMaskRegistry(delegate)  # type: ignore[arg-type]
    profile = make_profile()

    registry.invoke(ExpertId.NUTRITIONIST, profile, BlackboardContext())
    registry.invoke(ExpertId.NUTRITIONIST, profile, BlackboardContext())
    registry.invoke(ExpertId.FITNESS_SCHEDULE, profile, BlackboardContext())

    assert [len(seen.fixed_schedule) for _, seen in delegate.seen] == [0, 1, 1]
    assert registry.profile_schedule_counts == [
        {"nutritionist_call": 1, "initial_call": True, "fixed_schedule_count": 0},
        {"nutritionist_call": 2, "initial_call": False, "fixed_schedule_count": 1},
    ]
    assert len(profile.fixed_schedule) == 1


def test_request_budget_stops_before_the_next_http_attempt():
    fake = _FakeClient()
    budgeted = HardLimitClient(fake, limit=2)
    manager = ModelCallManager(client=budgeted, max_retries=0, timeout=REQUEST_TIMEOUT_SECONDS)

    assert manager.call([{"role": "user", "content": "offline"}]) == "offline response"
    assert manager.call([{"role": "user", "content": "offline"}]) == "offline response"
    with pytest.raises(ModelCallError):
        manager.call([{"role": "user", "content": "offline"}])

    assert fake.calls == 2
    assert len(budgeted.requests) == 2
    assert budgeted.blocked_calls == 1
    assert manager.max_retries == 0
    assert manager.timeout == REQUEST_TIMEOUT_SECONDS
    assert len(manager.records(None)) == 3


def test_snapshot_persistence_and_trace_audit_cli_work_offline(tmp_path):
    from eval.cases import get_cases

    case = get_cases()[0]
    service = EngineService(
        MockExpertRegistry(), runner=InlineRunner(), clock=lambda: date(2026, 12, 21),
    )
    started = service.start_chat(case.profile, eval_mode=True, intervention=case.intervention)
    snapshot = service.wait(started.session_id, timeout=30)
    assert snapshot.status == "completed"

    snapshot_path = tmp_path / "snapshot.json"
    trace_path = tmp_path / "trace.json"
    audit_path = tmp_path / "audit.json"
    _write_json(snapshot_path, snapshot.model_dump(mode="json"))
    restored = load_snapshot(snapshot_path)
    assert restored.session_id == snapshot.session_id

    completed = subprocess.run(
        [
            sys.executable, "-X", "utf8", "-m", "eval.trace_audit", str(snapshot_path),
            "--trace-out", str(trace_path), "--audit-out", str(audit_path),
        ],
        capture_output=True,
        text=True, encoding="utf-8",
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert json.loads(trace_path.read_text(encoding="utf-8"))["session_id"] == snapshot.session_id
    assert json.loads(audit_path.read_text(encoding="utf-8"))["passed"] is True
