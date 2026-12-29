"""Offline checks for the durable B-side live-acceptance harness."""

from __future__ import annotations

import json
import os
import socket
from datetime import date

from agents.nutritionist import Nutritionist
from agents.risk_auditor import RiskAuditor
from agents.registry import ExpertRegistry
from core.artifacts import ArtifactSlot, artifact_scope
from core.conflict_review import confirms_resolution
from core.model_client import ChatCompletion, ModelCallManager
from core.schemas import BlackboardContext, ExpertId, LatestArtifact, NutritionArtifact, NutritionDay
from core.service import EngineService, InlineRunner
from core.schemas import UserHealthProfile
from scripts.live_collaboration_acceptance import (
    DeferredScheduleNutritionFixture,
    DurableRecordingClient,
    IncompleteNutritionPlan,
    JsonlEvidenceJournal,
    ProtocolActionFixture,
    RequestCapReached,
    _evaluate_collision,
    build_ecnu_max_manager,
    run_m2_collision_acceptance,
    run_start_chat_and_capture,
)
from test_collaboration_e2e import RequestAwareClient


START = date(2026, 12, 21)


def _profile(*, fixed: bool) -> UserHealthProfile:
    return UserHealthProfile(
        raw_text=("合成离线请求：请核算从2026-12-21开始的一周三餐。"
                  "血尿酸470 μmol/L。"),
        age=35,
        plan_start_date=START.isoformat(),
        daily_budget_rmb=50,
        health_flags=["HIGH_URIC_ACID", "ANKLE_SPRAIN"],
        fixed_schedule=([dict(day_of_week="Tue", start_time="18:45", end_time="19:45",
                              label="固定会议", is_fixed=True)] if fixed else []),
    )


def _service(client, *, fixed: bool):
    registry = ExpertRegistry()
    for expert in (RiskAuditor(), Nutritionist(), ProtocolActionFixture()):
        registry.register(expert)
    return EngineService(registry, runner=InlineRunner(),
                         model_manager=ModelCallManager(client, max_retries=0, timeout=60),
                         clock=lambda: START)


def _recording(client, journal):
    return DurableRecordingClient(client, journal, max_http_requests=12,
                                  expected_model=client.model)


def _deny_network(*args, **kwargs):
    raise AssertionError("Acceptance harness offline tests must never connect to a network")


def test_protocol_fixture_scans_actual_public_meals_and_records_collision(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket.socket, "connect", _deny_network)
    journal = JsonlEvidenceJournal(tmp_path / "trace.jsonl")
    client = RequestAwareClient()
    capture = _recording(client, journal)
    service = _service(capture, fixed=True)
    snapshot = run_start_chat_and_capture(service, _profile(fixed=True), journal)

    assert snapshot.status == "completed", snapshot.model_dump()
    assert not client.errors, repr(client.errors)
    assert any(conflict.code == "SCHEDULE_COLLISION" for conflict in snapshot.conflicts)
    assert any(conflict.status == "RESOLVED" for conflict in snapshot.conflicts)
    resolved = next(conflict for conflict in snapshot.conflicts if conflict.status == "RESOLVED")
    nutrition_results = [item for item in snapshot.artifacts
                         if item.expert_id == "nutritionist"]
    assert len(nutrition_results) == 2
    before, after = [item.structured_artifact for item in nutrition_results]
    target_day = "2026-12-22"
    assert after.daily_plans[target_day].meals[2].end_time <= "18:45"
    assert confirms_resolution(resolved, nutrition_results[0], nutrition_results[-1],
                               _profile(fixed=True))
    verdict = _evaluate_collision(snapshot, _profile(fixed=True))
    assert verdict["passed"], verdict["issues"]
    assert verdict["meal_comparison"]["unchanged_other_meals"] == 20
    assert verdict["revision_turn_quote"]
    for day_key in before.daily_plans:
        for index, meal in enumerate(before.daily_plans[day_key].meals):
            if (day_key, index) != (target_day, 2):
                assert after.daily_plans[day_key].meals[index] == meal
    events = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {event["event"] for event in events} >= {
        "chat_started", "chat_wait_returned", "engine_trace_snapshot",
    }
    assert all("api_key" not in json.dumps(event) for event in events)
    assert capture.request_count == sum(event["event"] == "model_request" for event in events)
    assert any(event["event"] == "model_response" and event["ok"] for event in events)
    final_snapshot = next(event["snapshot"] for event in reversed(events)
                          if event["event"] == "engine_trace_snapshot")
    assert '"tool_trace"' in json.dumps(final_snapshot, ensure_ascii=False)


def test_protocol_fixture_reports_no_conflict_without_spurious_revision(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket.socket, "connect", _deny_network)
    journal = JsonlEvidenceJournal(tmp_path / "trace.jsonl")
    client = RequestAwareClient()
    service = _service(_recording(client, journal), fixed=False)
    snapshot = run_start_chat_and_capture(service, _profile(fixed=False), journal)

    assert snapshot.status == "completed", snapshot.model_dump()
    assert not snapshot.conflicts
    nutrition_versions = [item.artifact_version for item in snapshot.artifacts
                          if item.expert_id == "nutritionist"]
    assert nutrition_versions == [1]
    assert not any(step.action == "REVISE_ARTIFACT" for step in snapshot.dispatch_logs)


def test_deferred_schedule_fixture_keeps_engine_profile_and_discloses_real_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket.socket, "connect", _deny_network)
    journal = JsonlEvidenceJournal(tmp_path / "deferred.jsonl")
    client = RequestAwareClient()
    registry = ExpertRegistry()
    for expert in (RiskAuditor(), DeferredScheduleNutritionFixture(journal), ProtocolActionFixture()):
        registry.register(expert)
    service = EngineService(registry, runner=InlineRunner(),
        model_manager=ModelCallManager(client, max_retries=0), clock=lambda: START)
    profile = _profile(fixed=True)
    original = profile.model_dump(mode="json")
    snapshot = run_start_chat_and_capture(service, profile, journal)
    assert snapshot.status == "completed" and not client.errors
    assert profile.model_dump(mode="json") == original
    assert snapshot.profile.fixed_schedule == profile.fixed_schedule
    first, revision = [], []
    for messages in client.requests:
        tools = json.loads(next(item["content"].split("\n", 1)[1] for item in messages
                                if item["content"].startswith("你可以直接自然回答")))
        names = {item["name"] for item in tools}
        if "calculate_meal_or_plan" in names:
            first.append(messages)
        elif "apply_scoped_meal_revision" in names:
            revision.append(messages)
    assert first and revision
    assert all("18:45" not in json.dumps(messages, ensure_ascii=False)
               and "19:45" not in json.dumps(messages, ensure_ascii=False) for messages in first)
    assert all("18:45" in json.dumps(messages, ensure_ascii=False)
               and "SCHEDULE_COLLISION" in json.dumps(messages) for messages in revision)
    assert _evaluate_collision(snapshot, profile)["passed"]
    records = [json.loads(line) for line in journal.path.read_text(encoding="utf-8").splitlines()]
    disclosure = [item for item in records if item["event"] == "fixture_schedule_disclosure"]
    assert [item["withheld_for_initial_plan"] for item in disclosure] == [True, False]
    assert not disclosure[0]["nutrition_input_fixed_schedule"]
    assert disclosure[1]["nutrition_input_fixed_schedule"] == original["fixed_schedule"]


def test_capture_survives_trace_error_without_close_call(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket.socket, "connect", _deny_network)
    journal = JsonlEvidenceJournal(tmp_path / "trace.jsonl")
    client = RequestAwareClient()
    service = _service(_recording(client, journal), fixed=False)
    original = service.get_trace

    def broken_trace(session_id):
        raise RuntimeError("trace read failure")

    monkeypatch.setattr(service, "get_trace", broken_trace)
    snapshot = run_start_chat_and_capture(service, _profile(fixed=False), journal)

    assert snapshot.status == "completed"
    events = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(event["event"] == "chat_wait_returned" for event in events)
    assert any(event["event"] == "trace_capture_error" for event in events)
    monkeypatch.setattr(service, "get_trace", original)


def test_durable_client_captures_reply_and_enforces_cap_before_second_request(tmp_path):
    class ReplyClient:
        model = "ecnu-max"

        def __init__(self):
            self.calls = 0

        def complete(self, messages, *, timeout):
            self.calls += 1
            return ChatCompletion("captured reply", 11, 7)

    journal = JsonlEvidenceJournal(tmp_path / "calls.jsonl")
    inner = ReplyClient()
    capture = DurableRecordingClient(inner, journal, max_http_requests=1)
    assert capture.complete([{"role": "user", "content": "synthetic"}], timeout=60).content == "captured reply"
    try:
        capture.complete([{"role": "user", "content": "second"}], timeout=60)
    except RequestCapReached:
        pass
    else:
        raise AssertionError("second request must be stopped before transport")

    assert inner.calls == capture.request_count == 1
    events = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [item["event"] for item in events] == ["model_request", "model_response"]
    assert events[-1]["content"] == "captured reply"
    assert events[-1]["prompt_tokens"] == 11 and events[-1]["completion_tokens"] == 7


def test_durable_client_flushes_failed_attempt_before_propagating(tmp_path):
    class FailingClient:
        model = "ecnu-max"

        def complete(self, messages, *, timeout):
            raise TimeoutError("synthetic transport timeout")

    journal = JsonlEvidenceJournal(tmp_path / "failed-call.jsonl")
    capture = DurableRecordingClient(FailingClient(), journal, max_http_requests=1)
    try:
        capture.complete([{"role": "user", "content": "synthetic"}], timeout=60)
    except TimeoutError:
        pass
    else:
        raise AssertionError("transport failure should be propagated")

    events = [json.loads(line) for line in (tmp_path / "failed-call.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [item["event"] for item in events] == ["model_request", "model_response"]
    assert events[-1]["ok"] is False
    assert events[-1]["error_type"] == "TimeoutError"


def test_ecnu_manager_preflight_fixes_model_timeout_and_zero_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket.socket, "connect", _deny_network)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("OPENAI_MODEL", "ecnu-max")
    journal = JsonlEvidenceJournal(tmp_path / "preflight.jsonl")

    manager, capture = build_ecnu_max_manager(journal, max_http_requests=12)

    assert manager.model == capture.model == "ecnu-max"
    assert manager.timeout == 120 and manager.max_retries == 0
    assert capture.request_count == 0
    assert not journal.path.exists() or journal.path.read_text(encoding="utf-8") == ""


def test_ecnu_manager_allows_explicit_timeout_without_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "create_connection", _deny_network)
    monkeypatch.setattr(socket.socket, "connect", _deny_network)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("OPENAI_MODEL", "ecnu-max")
    manager, capture = build_ecnu_max_manager(JsonlEvidenceJournal(tmp_path / "timeout.jsonl"),
                                             max_http_requests=12, timeout=135)
    assert manager.timeout == 135 and manager.max_retries == 0 and capture.request_count == 0


def test_run_metadata_fingerprints_both_runtime_skills():
    from scripts.live_collaboration_acceptance import _run_metadata
    assert {"agents/skills/nutritionist.md", "agents/skills/risk_auditor.md"} <= set(_run_metadata()["source_sha256"])


def test_live_scenario_requires_separate_authorization_before_reading_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)

    try:
        run_m2_collision_acceptance(tmp_path / "must-not-exist.jsonl",
                                    max_http_requests=12,
                                    key_file=tmp_path / "missing-secret.txt")
    except PermissionError:
        pass
    else:
        raise AssertionError("live scenario must require a fresh explicit authorization")

    assert not (tmp_path / "must-not-exist.jsonl").exists()


def test_explicit_key_file_configuration_is_temporary_and_does_not_send(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    key_file = tmp_path / "dummy-key.txt"
    key_file.write_text("offline-test-secret-1234567890\n", encoding="utf-8")
    journal = JsonlEvidenceJournal(tmp_path / "key-preflight.jsonl")

    manager, capture = build_ecnu_max_manager(
        journal, max_http_requests=12, key_file=key_file)

    assert manager.model == "ecnu-max" and manager.max_retries == 0 and manager.timeout == 120
    assert capture.request_count == 0
    assert os.environ.get("OPENAI_API_KEY") is None
    assert os.environ.get("OPENAI_MODEL") is None
    assert not journal.path.exists()


def test_protocol_fixture_records_unassessable_input_without_asserting():
    profile = _profile(fixed=True)
    empty = NutritionArtifact(daily_plans={
        date.fromordinal(START.toordinal() + index).isoformat(): NutritionDay(
            daily_target_kcal=None, baseline_tdee_kcal=None, total_intake_kcal=None,
            total_cost_rmb=None, total_purine_mg=None, budget_passed=None, meals=[])
        for index in range(7)
    })
    latest = LatestArtifact(expert_id="nutritionist", artifact_id="nutrition-v1",
                            artifact_version=1, structured_artifact=empty)
    context = BlackboardContext(latest_artifacts={"nutritionist": latest})
    with artifact_scope(ArtifactSlot(ExpertId.FITNESS_SCHEDULE, "fitness-v1", 1, None)):
        result = ProtocolActionFixture().run(profile, context)

    assert not result.conflicts
    assert result.uncertainties
    assert "不能判断整周无冲突" in result.chat_message


def test_live_acceptance_fixture_rejects_incomplete_plan_before_conflict_scan():
    profile = _profile(fixed=True)
    incomplete = NutritionArtifact(daily_plans={
        date.fromordinal(START.toordinal() + index).isoformat(): NutritionDay(
            daily_target_kcal=None, baseline_tdee_kcal=None, total_intake_kcal=None,
            total_cost_rmb=None, total_purine_mg=None, budget_passed=None, meals=[])
        for index in range(7)
    })
    latest = LatestArtifact(expert_id="nutritionist", artifact_id="nutrition-v1",
                            artifact_version=1, structured_artifact=incomplete)
    context = BlackboardContext(latest_artifacts={"nutritionist": latest})
    fixture = ProtocolActionFixture(require_complete_plan=True)
    with artifact_scope(ArtifactSlot(ExpertId.FITNESS_SCHEDULE, "fitness-v1", 1, None)):
        try:
            fixture.run(profile, context)
        except IncompleteNutritionPlan:
            pass
        else:
            raise AssertionError("incomplete plan must stop before simulated C collision scan")
