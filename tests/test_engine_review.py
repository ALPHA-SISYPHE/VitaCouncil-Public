"""Independent offline integration tests for the Stage 1 handoff."""

from collections import Counter
from datetime import date, timedelta
from threading import Barrier, Event, Thread, current_thread

import pytest

from core import model_client
from core.artifacts import build_expert_result, current_artifact_id
from core.engine import EngineLimits
from core.schemas import (
    ActivityDay, ConflictSignal, EvidenceItem, FitnessArtifact, Meal, NutritionArtifact,
    NutritionDay, RiskArtifact, SessionSnapshot, UserHealthProfile,
)
from core.service import EngineService, InlineRunner, TerminalSessionError


START = date(2027, 1, 6)
FOCUS_DAY = "2027-01-07"


def make_profile(**updates):
    data = dict(
        raw_text="  离线样例原文  ", plan_start_date=START.isoformat(), daily_budget_rmb=45,
        constraints=["原有条件"], goals=["原目标"],
        fixed_schedule=[dict(day_of_week="Thu", start_time="16:00", end_time="17:00",
                             label="独立测试的固定活动", is_fixed=True)],
    )
    return UserHealthProfile(**(data | updates))


def dates(profile):
    first = date.fromisoformat(profile.plan_start_date)
    return [(first + timedelta(days=i)).isoformat() for i in range(7)]


def signal(cid, code, author, *, target=None, reference=None, severity="MEDIUM", evidence=()):
    return ConflictSignal(
        conflict_id=cid, code=code, raised_by=author, severity=severity,
        description=f"{FOCUS_DAY} 模拟约束 {cid}", suggested_resolution="复核条件",
        target_expert=target, target_artifact_id=reference, evidence_ids=list(evidence),
    )


class Scenario:
    """与 A 自带模拟专家独立，固定日为周四，输出和故障由测试控制。"""

    def __init__(self, revision="fix", conflicts=True, compensate=False):
        self.revision = revision
        self.conflicts = conflicts
        self.compensate = compensate
        self.history = []

    def invoke(self, expert_id, profile, ctx):
        self.history.append((expert_id, profile.daily_budget_rmb, tuple(ctx.active_conflicts)))
        calc = EvidenceItem(
            evidence_id="calc", source_type="TOOL_CALC", source_ref=f"{current_artifact_id()}.test",
            snippet="合成数据的可复查时段或费用", created_by=expert_id,
            verification_status="VERIFIED",
        )
        signals = []
        if expert_id == "nutritionist":
            pricing = 40.0
            if ctx.active_conflicts and self.revision == "raise":
                raise ValueError("私有模拟输入")
            if ctx.active_conflicts and self.revision == "new":
                signals.append(signal("c_new", "INJURY_CONTRAINDICATION", expert_id,
                                      target="fitness_schedule",
                                      reference=ctx.latest_artifacts["fitness_schedule"].artifact_id,
                                      severity="HIGH"))
            previous = ctx.latest_artifacts.get("nutritionist")
            if previous is not None and ctx.active_conflicts and self.revision != "stuck":
                times = ("15:00", "16:00")
            else:
                times = ("16:00", "16:30")
            artifact = NutritionArtifact(daily_plans={
                day: NutritionDay(
                    daily_target_kcal=None, baseline_tdee_kcal=None, total_intake_kcal=100,
                    total_cost_rmb=pricing, total_purine_mg=None, budget_passed=(
                        pricing <= profile.daily_budget_rmb if profile.daily_budget_rmb is not None else None
                    ),
                    meals=[Meal(start_time=times[0] if day == FOCUS_DAY else "10:00",
                                end_time=times[1] if day == FOCUS_DAY else "10:30",
                                foods=["合成样例"], meal_kcal=100, cost_rmb=pricing)],
                ) for day in dates(profile)
            }, display_extra={"nested": [True, None]})
        elif expert_id == "fitness_schedule":
            artifact = FitnessArtifact(daily_totals={
                day: ActivityDay(estimated_exercise_kcal_per_day=None, total_tdee_kcal=None,
                                 sleep_hours_per_day=None, sleep_guard_passed=None)
                for day in dates(profile)
            })
            menu = ctx.latest_artifacts.get("nutritionist")
            if self.conflicts and menu and not ctx.active_conflicts:
                signals.append(signal("c_meal", "SCHEDULE_COLLISION", expert_id,
                                      target="nutritionist", reference=menu.artifact_id, evidence=["calc"]))
            if self.compensate and not ctx.active_conflicts:
                risk = ctx.latest_artifacts["risk_auditor"]
                signals.append(signal("c_priority", "GI_EXCEEDED", expert_id,
                                      target="risk_auditor", reference=risk.artifact_id, severity="HIGH"))
        else:
            artifact = RiskArtifact()
        return build_expert_result(
            expert_id, artifact, "离线产物",
            evidences=[calc],
            judgments=[dict(node_id="j", topic=f"{expert_id} 的数据核对", claim="样例值可复核",
                            evidence_ids=["calc"], depends_on_constraints=[
                                "daily_budget_rmb" if expert_id == "nutritionist" else "sleep_window"
                            ])],
            conflicts=signals, artifact_evidence_ids=["calc"],
        )


def finish(registry, *, profile=None, limits=None, mode="dynamic"):
    service = EngineService(registry, runner=InlineRunner(), limits=limits)
    start = service.start_chat(profile or make_profile(), mode=mode)
    assert start.status == "running"
    done = service.get_trace(start.session_id)
    assert done.status == "completed", done.model_dump()
    return service, done


@pytest.mark.parametrize(
    ("behavior", "status", "nutrition_versions"),
    [("fix", "RESOLVED", [1, 2]), ("stuck", "UNRESOLVED", [1, 2, 3, 4]),
     ("raise", "UNRESOLVED", [1]), ("new", "RESOLVED", [1, 2])],
)
def test_dynamic_recounts_real_overlap_even_if_expert_reports_no_conflict(
    behavior, status, nutrition_versions,
):
    scenario = Scenario(behavior)
    _, result = finish(scenario)
    found = next(c for c in result.conflicts if c.conflict_id == "c_meal")
    versions = [artifact for artifact in result.artifacts if artifact.expert_id == "nutritionist"]
    assert found.status == status
    assert [v.artifact_version for v in versions] == nutrition_versions
    assert all(b.revised_from == a.artifact_id for a, b in zip(versions, versions[1:]))
    assert found.target_artifact_id == versions[0].artifact_id
    if status == "RESOLVED":
        assert found.resolution_artifact_id == versions[-1].artifact_id
        assert versions[-1].structured_artifact.daily_plans[FOCUS_DAY].meals[0].end_time == "16:00"
        if behavior == "new":
            assert result.final_plan.meal_plan is None
        else:
            assert result.final_plan.meal_plan.daily_plans[FOCUS_DAY].meals[0].end_time == "16:00"
            assert not result.final_plan.meal_plan.model_extra
    else:
        assert found.resolution_artifact_id is None and result.final_plan.meal_plan is None
        assert versions[-1].structured_artifact.daily_plans[FOCUS_DAY].meals[0].start_time == "16:00"
    if behavior == "new":
        assert any(c.conflict_id == "c_new" and c.status == "UNRESOLVED" for c in result.conflicts)
        assert any(step.target_expert == "fitness_schedule" and step.action == "REVISE_ARTIFACT"
                   for step in result.dispatch_logs)
    all_ids = {e.evidence_id for e in result.evidences}
    assert all(set(node.evidence_ids) <= all_ids for node in result.judgments)
    assert len({node.node_id for node in result.judgments}) == len(result.judgments)
    assert len({item.artifact_id for item in result.artifacts}) == len(result.artifacts)
    assert SessionSnapshot.model_validate_json(result.model_dump_json()) == result


def test_severity_dispatch_is_bounded_and_round_robin_keeps_order():
    case = Scenario(compensate=True)
    _, result = finish(case, limits=EngineLimits(max_expert_calls=99, max_revisions=99))
    executed = [expert for expert, _, _ in case.history]
    assert executed[:4] == ["risk_auditor", "nutritionist", "fitness_schedule", "risk_auditor"]
    assert len(executed) <= 9 and max(Counter(executed).values()) <= 4
    assert any(c.status == "UNRESOLVED" for c in result.conflicts)

    control = Scenario("stuck")
    _, base = finish(control, mode="round_robin")
    assert [x[0] for x in control.history] == [
        "risk_auditor", "nutritionist", "fitness_schedule",
    ] * 3
    assert base.events[-1].payload.elapsed_ms == base.elapsed_ms
    assert any(c.status == "UNRESOLVED" for c in base.conflicts)


def test_single_uses_managed_packaging_and_unique_ids():
    reg = Scenario(conflicts=False)
    service = EngineService(reg, runner=InlineRunner())
    first = service.run_single_expert("risk_auditor", make_profile())
    second = service.run_single_expert("risk_auditor", make_profile())
    assert [entry[0] for entry in reg.history] == ["risk_auditor", "risk_auditor"]
    assert first.artifact_id != second.artifact_id
    assert first.artifact_version == second.artifact_version == 1
    assert first.revised_from is second.revised_from is None
    assert first.evidences[0].source_ref == f"{first.artifact_id}.test"
    assert first.judgments[0].artifact_version == 1
    assert first.token_usage.llm_calls == second.token_usage.llm_calls == 0


def test_unverified_content_cannot_leak_into_recommendations():
    class Unverified(Scenario):
        def invoke(self, expert_id, profile, ctx):
            if expert_id != "risk_auditor":
                return super().invoke(expert_id, profile, ctx)
            evidence = EvidenceItem(evidence_id="claim", source_type="AGENT_CLAIM",
                                    source_ref="utterance", snippet="isolated marker",
                                    created_by=expert_id, verification_status="VERIFIED")
            return build_expert_result(
                expert_id, RiskArtifact(redlines=["isolated marker"]), "isolated marker",
                evidences=[evidence], judgments=[dict(
                    node_id="forged", topic="猜测", claim="isolated marker", status="ADOPTED",
                    evidence_ids=["claim", "missing"])],
                conflicts=[signal("quarantine", "PSEUDOSCIENCE_DETECTED", expert_id, evidence=["claim"])],
                artifact_evidence_ids=["claim"],
            )

    _, trace = finish(Unverified(conflicts=False))
    assert trace.artifacts[0].structured_artifact.redlines == ["isolated marker"]
    assert trace.final_plan.risk_redlines == []
    assert "forged" not in trace.final_plan.adopted_judgment_ids
    assert "isolated marker" not in trace.final_plan.summary_markdown
    assert trace.final_plan.quarantine_notes
    assert next(node for node in trace.judgments if node.node_id == "forged").status == "REJECTED"



def test_parallel_services_retry_and_apply_fifo_before_the_next_expert():
    both_running = Barrier(3)
    release = Event()
    requests = Counter()
    threads = {}

    class Client:
        model = "local"

        def complete(self, messages, *, timeout):
            raw = messages[0]["content"]
            requests[raw] += 1
            if raw == "first" and requests[raw] == 1:
                raise TimeoutError("synthetic private context")
            return model_client.ChatCompletion("ok", 3 if raw == "first" else 20, None if raw == "first" else 1)

    class Parallel(Scenario):
        def invoke(self, expert_id, profile, ctx):
            if expert_id == "risk_auditor" and profile.raw_text not in threads:
                threads[profile.raw_text] = current_thread()
                both_running.wait(5)
                assert release.wait(5)
            model_client.call_model([{"role": "user", "content": profile.raw_text}])
            return super().invoke(expert_id, profile, ctx)

    manager = model_client.ModelCallManager(Client(), retry_backoff=0, max_retries=1)
    service = EngineService(Parallel(conflicts=False), model_manager=manager)
    first = service.start_chat(make_profile(raw_text="first", fixed_schedule=[]))
    second = service.start_chat(make_profile(raw_text="second", fixed_schedule=[]))
    try:
        both_running.wait(5)
        with pytest.raises(ValueError):
            service.update_condition(first.session_id, "换首日", {"plan_start_date": "2027-02-01"})
        snapshot = service.update_condition(first.session_id, "每天餐费改成35元")
        snapshot.profile.raw_text = "mutated copy"
        fake_event = service.read_events(first.session_id)[0][0]
        fake_event.payload.use_memory = True
        service.update_condition(first.session_id, "明确覆盖", {"goals": None, "constraints": [], "daily_budget_rmb": 0})
    finally:
        release.set()
    a, b = (service.wait(x.session_id, timeout=5) for x in (first, second))
    for thread in threads.values():
        thread.join(2)
        assert not thread.is_alive()
    assert a.status == b.status == "completed"
    assert a.profile.raw_text == "first" and b.profile.raw_text == "second"
    assert [(c.before_profile.daily_budget_rmb, c.after_profile.daily_budget_rmb)
            for c in a.condition_changes] == [(45, 35), (35, 0)]
    assert a.condition_changes[0].structured_patch is None
    assert a.condition_changes[0].result_artifact_ids
    patch = a.condition_changes[1].structured_patch
    assert patch.model_dump() == {"goals": None, "constraints": [], "daily_budget_rmb": 0}
    assert a.profile.goals == a.profile.constraints == []
    assert a.total_token_usage.llm_calls == 5 and a.total_token_usage.total_tokens == 12
    assert a.total_token_usage.estimated_cost_rmb is None
    assert "部分可知" in a.total_token_usage.usage_note
    assert a.artifacts[0].token_usage.llm_calls == 2
    assert [x.token_usage.llm_calls for x in a.artifacts[1:]] == [1, 1, 1]
    assert b.total_token_usage.llm_calls == 3 and b.total_token_usage.total_tokens == 63
    assert not b.condition_changes
    assert not a.events[0].payload.use_memory
    assert a.events[0].event_id == b.events[0].event_id == 1
    assert set(x.artifact_id for x in a.artifacts).isdisjoint(x.artifact_id for x in b.artifacts)
    events, ended = service.read_events(a.session_id, 2)
    assert ended and events == a.events[2:]
    assert service.read_events(a.session_id, a.events[-1].event_id) == ([], True)
    assert service.get_trace(a.session_id).events == a.events
    assert [event.event_id for event in a.events] == list(range(1, len(a.events) + 1))
    assert [event.type for event in a.events if event.type in ("session_completed", "error")] == ["session_completed"]
    condition_indices = [i for i, event in enumerate(a.events) if event.type == "condition_invalidated"]
    nutrition_index = next(i for i, event in enumerate(a.events)
                           if event.type == "expert_message" and event.payload.expert_id == "nutritionist")
    assert max(condition_indices) < nutrition_index


def test_terminal_publication_rejects_a_racing_update():
    service = EngineService(Scenario(conflicts=False))
    synthesizing = Event()
    release = Event()
    attempted = Event()
    outcomes = []
    real_synthesize = service.engine._synthesize

    def paused(state, reason):
        synthesizing.set()
        assert release.wait(5)
        return real_synthesize(state, reason)

    service.engine._synthesize = paused
    sid = service.start_chat(make_profile()).session_id
    assert synthesizing.wait(5)

    def write():
        try:
            attempted.set()
            service.update_condition(sid, "预算改成2元")
        except TerminalSessionError:
            outcomes.append("rejected")

    writer = Thread(target=write)
    writer.start()
    try:
        assert attempted.wait(5)
    finally:
        release.set()
    writer.join(5)
    assert outcomes == ["rejected"]
    trace = service.wait(sid, 5)
    assert trace.profile.daily_budget_rmb == 45 and not trace.condition_changes
    assert trace.events[-1].type == "session_completed"


def test_internal_failure_publishes_only_one_safe_terminal_event():
    service = EngineService(Scenario(conflicts=False), runner=InlineRunner())

    def blow_up(*args):
        raise RuntimeError("synthetic private input")

    service.engine._synthesize = blow_up
    started = service.start_chat(make_profile())
    trace = service.wait(started.session_id, 3)
    assert trace.status == "failed" and trace.final_plan is None
    assert trace.events[-1].type == "error"
    assert "synthetic private input" not in trace.events[-1].payload.message
    ended = service.read_events(started.session_id, trace.events[-1].event_id)
    assert ended == ([], True)


def test_model_http_status_controls_retries_and_response_body_is_never_logged(monkeypatch, caplog):
    import io
    from urllib.error import HTTPError

    stats = Counter()

    class Opener:
        def open(self, request, *, timeout):
            role = request.data.decode()
            status = 503 if "server" in role else 401
            stats[status] += 1
            raise HTTPError(request.full_url, status, "synthetic auth error", {},
                            io.BytesIO(b"synthetic private health information"))

    monkeypatch.setattr(model_client.urllib.request, "build_opener", lambda *_: Opener())
    client = model_client.OpenAICompatibleClient(
        model_client.ModelConfig("offline-test-key", "https://example.invalid/v1", "mock"),
    )
    manager = model_client.ModelCallManager(client, max_retries=2, retry_backoff=0)
    for raw, status, attempts in [("client", 401, 1), ("server", 503, 3)]:
        with manager.activate(raw):
            with pytest.raises(model_client.ModelCallError, match=str(status)) as error:
                manager.call([{"role": "user", "content": raw}])
            assert error.value.__suppress_context__
        assert manager.summarize(raw).llm_calls == attempts
        assert stats[status] == attempts
    assert "synthetic private health information" not in caplog.text
    assert "offline-test-key" not in caplog.text


def test_eval_intervention_occurs_once_after_first_three_experts():
    case = Scenario(conflicts=False)
    service = EngineService(case, runner=InlineRunner())
    result = service.start_chat(make_profile(), eval_mode=True, intervention={
        "new_condition_text": "预算改成30元",
    })
    trace = service.get_trace(result.session_id)
    assert [budget for _, budget, _ in case.history[:3]] == [45, 45, 45]
    assert case.history[3][:2] == ("nutritionist", 30)
    assert len(trace.condition_changes) == 1
    trace_event = [e.type for e in trace.events]
    assert trace_event.index("condition_invalidated") > [
        i for i, kind in enumerate(trace_event) if kind == "expert_message"
    ][2]


def test_clarification_timeout_and_duplicate_submission():
    from core.mock_experts import ClarificationNeeded
    from core.schemas import ClarificationRequest
    from core.service import ClarificationNotPending

    class NeedsQuestion(Scenario):
        def invoke(self, expert_id, profile, ctx):
            if expert_id == "risk_auditor":
                raise ClarificationNeeded(ClarificationRequest(questions=["确认项"], reason="离线澄清"))
            return super().invoke(expert_id, profile, ctx)

    service = EngineService(NeedsQuestion(conflicts=False), runner=InlineRunner(),
                            clarification_timeout=None)
    sid = service.start_chat(make_profile()).session_id
    assert service.get_trace(sid).status == "waiting_clarification"
    with pytest.raises(ValueError):
        service.submit_clarification(sid, {"其他问题": "回答"})
    service.submit_clarification(sid, skip=True)
    with pytest.raises((TerminalSessionError, ClarificationNotPending)):
        service.submit_clarification(sid, skip=True)
    assert service.get_trace(sid).status == "completed"

    auto = EngineService(NeedsQuestion(conflicts=False), clarification_timeout=0)
    trace = auto.wait(auto.start_chat(make_profile()).session_id, timeout=5)
    assert trace.status == "completed"
    assert [event.type for event in trace.events].count("clarification_required") == 1
    assert trace.events[-1].type == "session_completed"



def test_legacy_result_rebases_self_references_and_discards_claimed_usage():
    from core.schemas import ExpertResult

    class Legacy:
        def invoke(self, expert_id, profile, ctx):
            return ExpertResult(
                expert_id=expert_id, artifact_id="legacy", artifact_version=1, chat_message="旧接口",
                structured_artifact=RiskArtifact(),
                token_usage={"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100, "llm_calls": 1},
                evidences=[EvidenceItem(
                    evidence_id="old", source_type="TOOL_CALC", source_ref="legacy.section",
                    snippet="离线旧引用", created_by=expert_id, verification_status="VERIFIED",
                )],
                conflicts=[signal("self", "GI_EXCEEDED", expert_id, target=expert_id, reference="legacy")],
            )

    service = EngineService(Legacy(), runner=InlineRunner())
    result = service.run_single_expert("risk_auditor", make_profile())
    assert result.artifact_id != "legacy" and result.artifact_version == 1
    assert result.conflicts[0].target_artifact_id == result.artifact_id
    assert result.evidences[0].source_ref == result.artifact_id + ".section"
    assert result.token_usage.llm_calls == 0 and result.token_usage.total_tokens == 0


def test_shared_model_usage_is_counted_only_at_session_level_and_costs_use_input_prices():
    class LocalClient:
        model = "cost-test"

        def complete(self, messages, *, timeout):
            return model_client.ChatCompletion("ok", 200, 100)

    manager = model_client.ModelCallManager(LocalClient(), cost_per_million_rmb=(1.0, 2.0))
    service = EngineService(Scenario(conflicts=False), model_manager=manager, runner=InlineRunner())
    run_chat = service.engine.run_chat

    def parse_then_run(state):
        model_client.call_model([{"role": "user", "content": "模拟共享解析"}])
        run_chat(state)

    service.engine.run_chat = parse_then_run
    trace = service.get_trace(service.start_chat(make_profile()).session_id)
    assert trace.total_token_usage.llm_calls == 1
    assert trace.total_token_usage.total_tokens == 300
    assert trace.total_token_usage.estimated_cost_rmb == 0.0004
    assert sum(item.token_usage.llm_calls for item in trace.artifacts) == 0


def test_missing_model_configuration_is_not_logged_as_a_request(monkeypatch):
    from core.model_client import ModelCallManager, ModelConfig, ModelConfigError

    original = ModelConfig.from_env
    monkeypatch.setattr(ModelConfig, "from_env", classmethod(lambda cls: original({})))
    manager = ModelCallManager()
    with pytest.raises(ModelConfigError, match="OPENAI_API_KEY"):
        manager.call([{"role": "user", "content": "不发出请求"}])
    assert manager.records(None) == []


def test_relative_text_uses_the_saved_plan_start():
    service = EngineService(Scenario(conflicts=False), runner=InlineRunner())
    initial = service.start_chat(make_profile(), eval_mode=True, intervention={
        "new_condition_text": "明天起连续 3 天只接受外卖",
    })
    trace = service.get_trace(initial.session_id)
    change = trace.condition_changes[0]
    assert change.after_profile.plan_start_date == "2027-01-06"
    assert change.after_profile.constraints[-1] == "2027-01-07 至 2027-01-09｜明天起连续 3 天只接受外卖"
    assert change.after_profile.raw_text == make_profile().raw_text



def test_missing_critical_lab_is_not_listed_as_an_unresolved_business_conflict():
    class Missing(Scenario):
        def invoke(self, expert_id, profile, ctx):
            if expert_id == "risk_auditor":
                return build_expert_result(
                    expert_id, RiskArtifact(), "缺资料",
                    conflicts=[signal("labs", "MISSING_CRITICAL_LAB", expert_id)],
                )
            return super().invoke(expert_id, profile, ctx)

    _, trace = finish(Missing(conflicts=False))
    assert [(c.conflict_id, c.status) for c in trace.conflicts] == [("labs", "UNRESOLVED")]
    assert trace.final_plan.unresolved_conflicts == []
    assert trace.final_plan.uncertainty_clinic_list



class VersionedMealReports(Scenario):
    """每次行动复核都为仍在同一时段的碰撞重新生成报告。"""

    def __init__(self):
        super().__init__(conflicts=False)

    def invoke(self, expert_id, profile, ctx):
        result = super().invoke(expert_id, profile, ctx)
        menu = ctx.latest_artifacts.get("nutritionist")
        if expert_id == "nutritionist" and menu and ctx.active_conflicts:
            revised = menu.structured_artifact.model_copy(deep=True)
            for conflict in ctx.active_conflicts:
                day = conflict.description.split()[0]
                prior_meal = revised.daily_plans[day].meals[0]
                revised.daily_plans[day].meals[0] = prior_meal.model_copy(
                    update={"start_time": "09:30", "end_time": "10:00"},
                )
            return result.model_copy(update={"structured_artifact": revised})
        if expert_id != "fitness_schedule" or menu is None:
            return result

        evidence = list(result.evidences)
        conflicts = []
        weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        for day, plan in menu.structured_artifact.daily_plans.items():
            weekday = weekdays[date.fromisoformat(day).weekday()]
            for index, slot in enumerate(profile.fixed_schedule):
                meal = plan.meals[0]
                if (
                    weekday != slot.day_of_week
                    or meal.end_time <= slot.start_time or slot.end_time <= meal.start_time
                ):
                    continue
                key = f"{current_artifact_id()}.{day}.{index}"
                evidence.extend([
                    EvidenceItem(
                        evidence_id=f"{key}.calendar", source_type="USER_INPUT",
                        source_ref=f"profile.fixed_schedule[{index}]",
                        snippet=f"{slot.label} {slot.start_time}–{slot.end_time}", created_by=expert_id,
                    ),
                    EvidenceItem(
                        evidence_id=f"{key}.meal", source_type="AGENT_CLAIM",
                        source_ref=f"{menu.artifact_id}.daily_plans.{day}.meals[0]",
                        snippet=f"{meal.start_time}–{meal.end_time}", created_by=expert_id,
                    ),
                ])
                conflicts.append(ConflictSignal(
                    conflict_id=key, code="SCHEDULE_COLLISION", severity="MEDIUM", raised_by=expert_id,
                    description=f"{day} 第 1 餐与 {slot.label} 重叠", suggested_resolution="移动餐次",
                    target_expert="nutritionist", target_artifact_id=menu.artifact_id,
                    evidence_ids=[f"{key}.calendar", f"{key}.meal"],
                ))
        judgment = result.judgments[0].model_copy(update={"depends_on_constraints": ["nutritionist.daily_plans"]})
        return result.model_copy(update={"evidences": evidence, "judgments": [judgment], "conflicts": conflicts})


@pytest.mark.parametrize(
    ("slots", "days"),
    [
        ([("Thu", "10:00"), ("Sat", "10:00"), ("Mon", "10:00")],
         {"2026-12-31", "2027-01-02", "2027-01-04"}),
        ([("Thu", "10:00"), ("Thu", "10:15")], {"2026-12-31"}),
    ],
    ids=["three-dates-across-new-year", "same-label-distinct-calendar-slots"],
)
def test_repeated_meal_conflicts_preserve_calendar_identity_and_version_links(slots, days):
    profile = make_profile(
        plan_start_date="2026-12-30",
        fixed_schedule=[dict(day_of_week=weekday, start_time=start, end_time="11:00",
                             label="固定活动", is_fixed=True) for weekday, start in slots],
    )
    _, trace = finish(VersionedMealReports(), profile=profile)
    menus = [item for item in trace.artifacts if item.expert_id == "nutritionist"]
    assert {
        day for day, plan in menus[-1].structured_artifact.daily_plans.items()
        if plan.meals[0].start_time == "09:30"
    } == days
    assert len(trace.conflicts) == len(slots)
    assert all(conflict.status == "RESOLVED" for conflict in trace.conflicts)
    assert trace.final_plan.unresolved_conflicts == []

    evidences = {item.evidence_id: item for item in trace.evidences}
    canonical = {item.conflict_id: item for item in trace.conflicts}
    assert {evidences[eid].source_ref for signal in canonical.values() for eid in signal.evidence_ids
            if evidences[eid].source_type == "USER_INPUT"} == {
        f"profile.fixed_schedule[{i}]" for i in range(len(slots))
    }
    assert all(signal.target_artifact_id == menus[0].artifact_id for signal in canonical.values())
    assert all(signal.resolution_artifact_id in {item.artifact_id for item in menus[1:]}
               for signal in canonical.values())
    observations = [signal for item in trace.artifacts for signal in item.conflicts]
    assert {signal.conflict_id for signal in observations} == set(canonical)
    for signal in observations:
        assert any(
            evidences[eid].source_ref.startswith(f"{signal.target_artifact_id}.daily_plans.")
            for eid in signal.evidence_ids
        )
    if len(days) > 1:
        assert any(signal.target_artifact_id != canonical[signal.conflict_id].target_artifact_id
                   for signal in observations)
