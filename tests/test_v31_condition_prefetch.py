"""用离线门闩固定返回顺序，验证插话和专家只共享真实会话账本。"""
from __future__ import annotations

import json
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest

from agents.live_runtime import report_turn_progress
from core import condition_prefetch, model_client
from core.artifacts import build_expert_result
from core.local_archive import decode_turn, encode_turn
from core.model_client import ChatCompletion, ModelCallManager
from core.scheduler import Decision
from core.schemas import ConditionUpdate, DispatchAction, ExpertId, ProfilePatch, RiskArtifact, UserHealthProfile
from core.service import EngineService
from tests.test_coordinator import FOOD, MOVE, FIRST, Remote, _fact, _receipt, _scope, _week


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("仅用进程内传输替身")

    monkeypatch.setattr(socket.socket, "connect", reject)


def test_first_change_reads_while_expert_is_pending_and_never_publishes_the_old_candidate():
    class Client(Remote):
        def complete(self, messages, *, timeout):
            result = super().complete(messages, timeout=timeout)
            if messages[-1]["content"] == change and self.order[-1] == "entry":
                read.set()
            return result

    read = Event()
    change = "计划先放一放，先说说怎么少熬夜，别排日程。"
    client = Client()
    client.facts = [_scope(FIRST, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(), "七天餐单已核算。"]
    client.roles[MOVE] = ["过期的运动意见。", "睡前把手机放远些。"]
    client.replies = [_receipt("可以先把手机放在书桌上，减少睡前刷手机的时间。")]
    client.pause_at = MOVE
    service = client.service(inline=False)
    sid = service.start_chat(UserHealthProfile(raw_text=FIRST)).session_id
    try:
        assert client.arrived.wait(10)
        before = service.snapshot(sid)
        assert before.available_menu
        client.facts = [_scope(change, MOVE, ask_only=True), _fact("change_scope", dict(
            domains=["movement"], diet="independent", disposition="consult"), change)]
        ack = service.update_condition(sid, change)
        assert read.wait(3), "专家尚未返回时应已读取插话"
        assert ack.activity_paused and not hasattr(ack, "available_menu")
        assert not service.snapshot(sid).condition_changes
        assert service.snapshot(sid).profile == before.profile
        state = service.store.get(sid)
        with service.store.lock(sid):
            saved = encode_turn(state)
            recovered = decode_turn(saved)
            assert [p.update.new_condition_text for p in recovered.pending_conditions] == [change]
            assert b"prefetch" not in saved and b"Future" not in saved
    finally:
        client.resume.set()
    trace = service.wait(sid, 12)
    assert trace.status == "completed"
    assert [c.new_condition_text for c in trace.condition_changes] == [change]
    assert "过期的运动意见" not in str(trace.events)
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert client.order == ["entry", FOOD, FOOD, MOVE, "entry", MOVE, "writer"]
    assert trace.total_token_usage.llm_calls == len(client.order)
    assert trace.total_token_usage.total_tokens == 30 * len(client.order)
    assert [r.token_usage.llm_calls for r in trace.artifacts] == [2, 1]


# 同时提及其他安排，避免仅含预算的确定性补丁先行命中，便于单独审查模型结果。
RAW = "其他安排照旧，每天餐费上限改成47元。"
URGENT = "我一直胸闷，喘不过气。"
RISK = ExpertId.RISK_AUDITOR


class Gate:
    """同一会话的专家、插话分别用不同用量。除显式放行之外，两条请求均保持在途。"""

    model = "offline-gates"

    def __init__(self, answers, native):
        self.answers = list(answers)
        self.reads = []
        self.in_expert, self.release_expert = Event(), Event()
        self.in_read, self.release_read = Event(), Event()
        self.reported, self.release_review = Event(), Event()
        if native:
            self.complete_native = self.complete

    def complete(self, messages, *, timeout, **options):
        if messages[0]["content"] == "专家请求":
            self.in_expert.set()
            assert self.release_expert.wait(10)
            return ChatCompletion("专家原答复。", 7, 5)
        self.reads.append((messages[-1]["content"], messages[0]["content"]))
        self.in_read.set()
        assert self.release_read.wait(10)
        result = self.answers.pop(0)
        if isinstance(result, Exception):
            raise result
        return ChatCompletion(json.dumps(dict(facts=result), ensure_ascii=False), 101, 19)

    def invoke(self, expert_id, profile, context):
        report_turn_progress("model")
        text = model_client.call_model([dict(role="user", content="专家请求")])
        report_turn_progress("review")
        self.reported.set()
        assert self.release_review.wait(10)
        return build_expert_result(expert_id, RiskArtifact(), text)


@contextmanager
def held(*answers, native=False):
    gate = Gate(answers, native)
    manager = ModelCallManager(gate, extract_profile=True, max_retries=0, cost_per_million_rmb=(1, 2))
    service = EngineService(gate, coordinator=True, model_manager=manager)
    state = service.store.create(UserHealthProfile(raw_text="请核对当前的饮食安排。"),
                                 mode="dynamic", use_memory=False)
    state.entry_profile.update(interactive=True, coordinator=True)
    task = Decision(DispatchAction.INVOKE_EXPERT, "核对", target=RISK)
    with ThreadPoolExecutor(max_workers=1) as worker:
        old = worker.submit(service.engine._invoke, state, RISK, task)
        try:
            assert gate.in_expert.wait(5)
            yield gate, service, state, old
        finally:
            gate.release_read.set()
            gate.release_expert.set()
            gate.release_review.set()
            old.result(5)
            for item in state.pending_conditions:
                if job := getattr(item, "_prefetch", None):
                    job.result(5)


def consume(service, state):
    with service.engine._prepared(state) as facts:
        if not state.terminal:
            service.engine._apply_pending(state, facts)


def broken_budget():
    return dict(path="daily_budget_rmb", value=47, quote=RAW)


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("correction", [True, False])
def test_interleaved_usage_progress_and_repair_are_isolated(native, correction):
    reply = [_fact("daily_budget_rmb", 47, RAW)] if correction else []
    with held([broken_budget()], reply, native=native) as (gate, service, state, old):
        sid = state.session_id
        manager = service.model_manager
        service.update_condition(sid, RAW)
        assert gate.in_read.wait(3)
        gate.release_read.set()
        item, = state.pending_conditions
        item._prefetch.result(5)
        assert state.profile.daily_budget_rmb is None and "pending_fields" not in state.entry_profile
        assert not state.condition_changes and len(gate.reads) == 2
        assert all(row[0] == RAW for row in gate.reads)
        assert service.get_expert_activity(sid) == (RISK, "model", 0, None)
        gate.release_expert.set()
        assert gate.reported.wait(3)
        assert service.get_expert_activity(sid) == (RISK, "review", 1, None)
        gate.release_review.set()
        usage = old.result(5).result.token_usage
        assert (usage.llm_calls, usage.total_tokens, usage.estimated_cost_rmb) == (1, 12, .000017)
        consume(service, state)
        assert len(state.condition_changes) == 1 and len(gate.reads) == 2
        assert state.entry_profile.get("pending_fields") == (None if correction else ["daily_budget_rmb"])
        assert state.profile.daily_budget_rmb == (47 if correction else None)
        assert [r.prompt_tokens for r in manager.records(sid)] == [101, 101, 7]
        assert manager.bind(sid).usage().total_tokens == 252
        assert manager.summarize(sid, since=2) == usage
        assert not manager.records(None) and not manager.records("other")
        assert service.get_expert_activity(sid) is None and not hasattr(state, "_expert_calls")


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("native", [False, True])
def test_user_stop_or_emergency_outranks_background_correction(cancel, native):
    with held([broken_budget()], native=native) as (gate, service, state, old):
        sid = state.session_id
        service.update_condition(sid, RAW)
        assert gate.in_read.wait(3)
        job = state.pending_conditions[0]._prefetch
        if cancel:
            stopped = service.cancel(sid)
            assert stopped.status == "failed"
        else:
            ack = service.update_condition(sid, URGENT)
            assert ack.immediate_alerts and ack.safety_interrupted
            assert not service.get_expert_activity(sid)
        gate.release_read.set()
        job.result(5)
        gate.release_expert.set()
        gate.release_review.set()
        old.result(5)
        consume(service, state)
        assert len(gate.reads) == 1 and len(service.model_manager.records(sid)) == 2
        assert "pending_fields" not in state.entry_profile and state.profile.daily_budget_rmb is None
        if cancel:
            assert state.terminal and not state.artifacts and state.final_plan is None
            assert service.snapshot(sid) == stopped
        else:
            assert [c.new_condition_text for c in state.condition_changes] == [RAW, URGENT]
            assert state.immediate_alerts and state.self_immediate_alert


def test_second_change_waits_and_uses_the_first_utterance_only_as_context():
    later = "刚才说错了，每天餐费上限是53元。"
    with held([_fact("daily_budget_rmb", 47, RAW)], [_fact("daily_budget_rmb", 53, later)]) as (
            gate, service, state, old):
        sid = state.session_id
        service.update_condition(sid, RAW)
        assert gate.in_read.wait(3)
        service.update_condition(sid, later)
        assert not hasattr(state.pending_conditions[1], "_prefetch")
        gate.release_read.set()
        state.pending_conditions[0]._prefetch.result(5)
        assert len(gate.reads) == 1 and not state.condition_changes
        gate.release_expert.set()
        gate.release_review.set()
        old.result(5)
        consume(service, state)
        assert [r[0] for r in gate.reads] == [RAW, later]
        assert RAW in gate.reads[1][1] and later not in gate.reads[0][1]
        assert [c.after_profile.daily_budget_rmb for c in state.condition_changes] == [47, 53]
        assert [e.type for e in state.events] == ["condition_invalidated"] * 2
        assert service.model_manager.summarize(sid).llm_calls == 3


def test_failed_read_is_charged_once_with_unknown_cost_and_no_retry():
    with held(TimeoutError()) as (gate, service, state, old):
        sid = state.session_id
        service.update_condition(sid, RAW)
        assert gate.in_read.wait(3)
        gate.release_read.set()
        state.pending_conditions[0]._prefetch.result(5)
        gate.release_expert.set()
        gate.release_review.set()
        assert old.result(5).result.token_usage.estimated_cost_rmb == .000017
        consume(service, state)
        assert [r.ok for r in service.model_manager.records(sid)] == [False, True]
        assert service.model_manager.summarize(sid).estimated_cost_rmb is None
        assert len(gate.reads) == 1 and len(state.condition_changes) == 1
        assert state.entry_profile.get("unclear_change")


@pytest.mark.parametrize("case", [
    "formal", "round_robin", "plain", "coordinator_off", "memory", "memory_handle", "clarified",
    "addressed", "group_reply", "reply_to", "mention", "fullwidth", "structured", "urgent",
    "pending_fields", "reassessment", "expert_returned", "full", "startup_failure",
])
def test_unsupported_inputs_and_saturation_never_start_a_background_read(case, monkeypatch):
    with held([]) as (gate, service, state, old):
        raw = {"mention": "@营养师 " + RAW, "fullwidth": "＠行动教练 " + RAW, "urgent": URGENT}.get(case, RAW)
        if case == "formal":
            state.eval_mode = True
        elif case == "round_robin":
            state.mode = "round_robin"
        elif case == "plain":
            state.entry_profile["interactive"] = False
        elif case == "coordinator_off":
            state.entry_profile["coordinator"] = False
        elif case == "memory":
            state.use_memory = True
        elif case == "memory_handle":
            state._memory = object()
        elif case == "clarified":
            state.clarification_used = True
        elif case in ("addressed", "group_reply", "pending_fields"):
            state.entry_profile[case] = ["old"]
        elif case == "reassessment":
            state.self_immediate_alert = True
        elif case == "expert_returned":
            gate.release_expert.set()
            assert gate.reported.wait(3)
        elif case == "full":
            monkeypatch.setattr(condition_prefetch._slots, "acquire", lambda **kwargs: False)
        elif case == "startup_failure":
            def broken(*args, **kwargs):
                raise RuntimeError("unavailable")

            monkeypatch.setattr(condition_prefetch.Thread, "start", broken)
        extras = {"reply_to": {"id": "previous"}} if case == "reply_to" else {}
        if case == "structured":
            extras["structured_patch"] = ProfilePatch(daily_budget_rmb=32)
        service.engine.enqueue_condition(state, ConditionUpdate(new_condition_text=raw, **extras))
        assert not hasattr(state.pending_conditions[0], "_prefetch")
        assert not gate.reads and not state.condition_changes
        if case in ("full", "startup_failure", "structured"):
            gate.release_expert.set()
            gate.release_review.set()
            gate.release_read.set()
            old.result(5)
            consume(service, state)
            assert len(state.condition_changes) == 1
            assert len(gate.reads) == int(case != "structured")
            if case == "structured":
                assert state.profile.daily_budget_rmb == 32
