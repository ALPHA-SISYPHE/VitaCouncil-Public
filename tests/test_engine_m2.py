"""Offline checks of A's request isolation, evidence replay and revision gates."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agents.medical_common import budgeted_call
from agents.registry import create_real_registry
from core import model_client as mc
from core.conflict_review import confirms_resolution
from core.service import EngineService
from tests.test_engine_handoff import real_profile, real_script, run
from tests.test_engine_review import Scenario, make_profile


MESSAGES = [{"role": "user", "content": "offline"}]


def test_environment_timeout_reaches_transport_for_solo_and_chat(monkeypatch):
    monkeypatch.setenv(mc.TIMEOUT_ENV, "135")
    seen = []

    def transport(url, payload, headers, timeout):
        seen.append((mc.current_session_id.get(), timeout))
        return {"choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4}}

    class Caller(Scenario):
        def invoke(self, expert_id, profile, context):
            for _ in range(2):
                assert budgeted_call(MESSAGES) == "ok"
            return super().invoke(expert_id, profile, context)

    client = mc.OpenAICompatibleClient(mc.ModelConfig("dummy", "https://offline.invalid", "offline"),
                                       transport=transport)
    manager = mc.ModelCallManager(client)
    service = EngineService(Caller(conflicts=False), model_manager=manager)
    solo = service.run_single_expert("risk_auditor", make_profile())
    session = service.start_chat(make_profile()).session_id
    trace = service.wait(session, timeout=10)
    assert trace.status == "completed"
    assert len(seen) == 8 and all(t == 135 for _, t in seen)
    assert seen[0][0].startswith("single_") and seen[0] == seen[1]
    assert all(sid == session for sid, _ in seen[2:])
    assert solo.token_usage.total_tokens == 14
    assert trace.total_token_usage.total_tokens == 42
    assert trace.total_token_usage.llm_calls == sum(r.token_usage.llm_calls for r in trace.artifacts) == 6
    assert manager.records(None) == [] and manager.max_retries == 2


@pytest.mark.parametrize("bad", ["nan", "inf", "0", "-1", "invalid"])
def test_invalid_timeout_rejected_before_network_and_explicit_override_wins(monkeypatch, bad):
    monkeypatch.setenv(mc.TIMEOUT_ENV, bad)
    with pytest.raises(mc.ModelConfigError):
        mc.ModelCallManager()
    assert mc.ModelCallManager(timeout=120).timeout == 120


def test_b_zero_retries_do_not_disable_another_session():
    entered, release = Event(), Event()

    class Concurrent:
        model = "offline"

        def complete(self, messages, *, timeout):
            assert timeout == 120
            sid = mc.current_session_id.get()
            if sid == "budgeted":
                entered.set()
                assert release.wait(5)
                raise TimeoutError
            if not manager.records(sid):
                raise TimeoutError
            return mc.ChatCompletion("ok", 4, 5)

    manager = mc.ModelCallManager(Concurrent(), max_retries=1, retry_backoff=0, timeout=120)

    def limited():
        with mc.install_manager(manager), manager.activate("budgeted"):
            with pytest.raises(mc.ModelCallTimeout):
                budgeted_call(MESSAGES)
            assert manager.max_retries == 1

    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(limited)
        try:
            assert entered.wait(5)
            with mc.install_manager(manager), manager.activate("normal"):
                assert manager.max_retries == 1
                assert mc.call_model(MESSAGES) == "ok"
        finally:
            release.set()
        task.result(timeout=5)
    assert [r.attempt for r in manager.records("normal")] == [1, 2]
    assert [r.attempt for r in manager.records("budgeted")] == [1]
    assert manager.records("budgeted")[0].total_tokens is None
    assert manager.summarize("budgeted").estimated_cost_rmb is None
    assert manager.summarize("normal").total_tokens == 9
    assert manager.records(None) == []


def test_model_timeout_is_not_retried_again_at_expert_layer():
    class Timeout:
        model = "offline"

        def complete(self, messages, *, timeout):
            raise TimeoutError

    class Caller(Scenario):
        def invoke(self, expert_id, profile, context):
            if expert_id == "risk_auditor":
                mc.call_model(MESSAGES)
            return super().invoke(expert_id, profile, context)

    manager = mc.ModelCallManager(Timeout(), timeout=120, max_retries=1, retry_backoff=0)
    _, trace = run(Caller(conflicts=False), manager=manager)
    assert trace.total_token_usage.llm_calls == 2
    assert all(r.total_tokens is None for r in manager.records(trace.session_id))
    assert not any(row.expert_id == "risk_auditor" for row in trace.artifacts)
    assert sum("模型请求超时" in (row.outcome or "") for row in trace.dispatch_logs) == 1


@pytest.mark.parametrize("damage", ["cost", "lost_cost", "lost_meal"])
def test_schedule_review_rejects_unrelated_day_damage(damage):
    _, trace = run(Scenario(), make_profile())
    before, after = [a for a in trace.artifacts if a.expert_id == "nutritionist"]
    signal = next(c for c in trace.conflicts if c.conflict_id == "c_meal")
    assert confirms_resolution(signal, before, after, trace.profile)
    day = next(v for k, v in after.structured_artifact.daily_plans.items() if k != "2027-01-07")
    if damage == "lost_meal":
        day.meals.clear()
    else:
        day.meals[0].cost_rmb = 999 if damage == "cost" else None
    assert not confirms_resolution(signal, before, after, trace.profile)


@pytest.mark.parametrize("damage", ["unverified_rule", "stale_id", "claim", "field", "trace", "source"])
def test_tampered_risk_does_not_reach_plan(damage):
    class Tampered:
        def __init__(self):
            self.delegate = create_real_registry()

        def invoke(self, expert_id, profile, context):
            result = self.delegate.invoke(expert_id, profile, context)
            if expert_id != "risk_auditor":
                return result
            rule = next(e for e in result.evidences if e.source_ref.startswith("data/medical/rules.json#"))
            if damage == "unverified_rule":
                rule.snippet = "{}"
            elif damage == "stale_id":
                rule.evidence_id = "another_session.v1.rule"
                result.judgments[0].evidence_ids = [rule.evidence_id]
            elif damage == "claim":
                result.judgments[0].claim = "未核实断言"
            elif damage == "field":
                result.structured_artifact.redlines.append("未核实断言")
            elif damage == "trace":
                data = result.structured_artifact.assessment_metadata
                data["tool_trace"][0]["arguments"]["observations"][0]["value"] = 999
            else:
                result.evidences[0].snippet = "missing quote"
            return result

    _, trace = run(Tampered(), real_profile(), manager=real_script())
    assert trace.final_plan.risk_redlines == []
    assert trace.final_plan.uncertainty_clinic_list == []
    assert "未核实断言" not in trace.final_plan.summary_markdown
    nodes = [n for n in trace.judgments if n.owner == "risk_auditor"]
    assert nodes and all(n.status == "DISPUTED" for n in nodes)
    assert not set(trace.final_plan.adopted_judgment_ids).intersection(n.node_id for n in nodes)


@pytest.mark.parametrize("prefix", ["父亲的", "既往", "误写为"])
def test_quote_alone_cannot_promote_a_misattributed_observation(prefix):
    profile = real_profile()
    profile.raw_text = profile.raw_text.replace("血尿酸", prefix + "血尿酸")
    _, trace = run(None, profile, manager=real_script())
    risk = next(a for a in trace.artifacts if a.expert_id == "risk_auditor")
    assert risk.structured_artifact.redlines  # Producer's tool accepted the substring.
    assert trace.final_plan.risk_redlines == []
    assert all(n.status == "DISPUTED" for n in trace.judgments if n.owner == "risk_auditor")
