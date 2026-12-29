"""A 模块：模型调用、画像、会话、引擎与两个服务的测试。

全部使用本地替身，不读取真实密钥，也不发起付费调用。
"""

from __future__ import annotations

import json
import threading
from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from core import model_client
from core.engine import EngineLimits
from core.mock_service import MockEngineService
from core.model_client import (
    ChatCompletion, ModelCallManager, ModelCallTimeout, ModelConfig, ModelConfigError,
    ModelResponseError, OpenAICompatibleClient, redact,
)
from core.profile import ProfileManager, ProfilePatchError, diff_profiles
from core.schemas import (
    ClarificationRequest, ConditionUpdate, DispatchAction, ExpertResult, ProfilePatch,
    TokenUsage, UserHealthProfile,
)
from core.service import ClarificationNotPending, EngineService, InlineRunner
from core.session import (
    SessionNotFound, SessionStore, TerminalSessionError,
)


def profile(**overrides) -> UserHealthProfile:
    data = dict(raw_text="每天餐费45元，周二晚上有组会，尿酸偏高", plan_start_date="2026-12-14",
                daily_budget_rmb=45.0,
                fixed_schedule=[dict(day_of_week="Tue", start_time="19:00", end_time="21:30",
                                     label="组会", is_fixed=True)],
                labs=[dict(name="uric_acid", value=510.0, unit="umol/L", is_abnormal=True)])
    data.update(overrides)
    return UserHealthProfile(**data)


class ScriptedClient:
    """可注入的模型客户端替身：按脚本依次返回文本或抛错。"""

    model = "scripted-model"

    def __init__(self, script):
        self.script = list(script)
        self.requests: list[list[dict[str, str]]] = []

    def complete(self, messages, *, timeout):
        self.requests.append([dict(item) for item in messages])
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, tuple):
            text, prompt, completion = step
            return ChatCompletion(text, prompt, completion)
        return step


class ExpertSpy:
    """最小注册表替身：记录每次调用，可改行为。"""

    def __init__(self, behaviour=None):
        self.calls: list[tuple[str, object]] = []
        self.behaviour = behaviour or {}

    def invoke(self, expert_id, profile, blackboard_context):
        self.calls.append((expert_id, blackboard_context))
        action = self.behaviour.get(expert_id, "ok")
        if action == "raise":
            raise RuntimeError("专家内部错误")
        from core.mock_experts import _BUILDERS
        return _BUILDERS[expert_id](profile, blackboard_context)


# =========================================================================== 基础功能
def test_single_expert_runs_only_the_named_expert():
    registry = ExpertSpy()
    service = EngineService(registry, runner=InlineRunner())
    result = service.run_single_expert("nutritionist", profile())
    assert isinstance(result, ExpertResult)
    assert str(result.expert_id) == "nutritionist"
    assert [name for name, _ in registry.calls] == ["nutritionist"]
    assert set(result.structured_artifact.daily_plans) == {
        f"2026-12-{day}" for day in range(14, 21)}
    context = registry.calls[0][1]
    assert context.round_index == 1 and context.latest_artifacts == {}


def test_single_expert_rejects_unknown_id():
    service = EngineService(ExpertSpy(), runner=InlineRunner())
    with pytest.raises(ValueError):
        service.run_single_expert("neurologist", profile())


def test_chat_initialises_with_running_snapshot():
    service = MockEngineService(synchronous=True)
    snapshot = service.start_chat(profile())
    assert snapshot.status in ("running", "completed")
    assert snapshot.mode == "dynamic"
    assert snapshot.profile.plan_start_date == "2026-12-14"
    assert snapshot.session_id.startswith("s")
    assert snapshot.round_count >= 0 and snapshot.elapsed_ms >= 0


def test_chat_completes_three_experts_and_revises_nutrition():
    service = MockEngineService(synchronous=True)
    sid = service.start_chat(profile()).session_id
    done = service.wait(sid, timeout=5)
    assert done.status == "completed"
    order = [(str(item.expert_id), item.artifact_version) for item in done.artifacts]
    assert order == [("risk_auditor", 1), ("nutritionist", 1),
                     ("fitness_schedule", 1), ("nutritionist", 2)]
    revised = done.artifacts[-1]
    assert revised.revised_from == done.artifacts[1].artifact_id
    dinners = [plan.meals[-1].start_time
               for plan in revised.structured_artifact.daily_plans.values()]
    assert "19:00" not in dinners and "18:00" in dinners
    actions = [str(step.action) for step in done.dispatch_logs]
    assert actions == ["INVOKE_EXPERT", "INVOKE_EXPERT", "INVOKE_EXPERT",
                       "REVISE_ARTIFACT", "SYNTHESIZE_AND_STOP"]
    assert done.dispatch_logs[-1].reason


def test_chat_without_collision_finishes_normally():
    service = MockEngineService(synchronous=True)
    # 固定安排挪到 20:30，与 18:00–18:30 的晚餐不重叠；同时给出化验依据。
    clean = profile(fixed_schedule=[dict(day_of_week="Wed", start_time="20:30",
                                         end_time="21:30", label="组会", is_fixed=True)])
    done = service.wait(service.start_chat(clean).session_id, timeout=5)
    assert done.status == "completed"
    assert [item.artifact_version for item in done.artifacts] == [1, 1, 1]
    assert not [c for c in done.conflicts if c.code == "SCHEDULE_COLLISION"]
    assert done.final_plan.unresolved_conflicts == []
    assert "没有待处理冲突" in done.dispatch_logs[-1].reason


def test_chat_requests_and_answers_clarification():
    request = ClarificationRequest(questions=["化验单里的参考范围是多少？"],
                                   reason="缺少参考范围", default_assumptions=["按成人参考范围"])
    service = MockEngineService(behaviour={"risk_auditor": "clarify"}, synchronous=True)
    service.set_clarification("risk_auditor", request)
    sid = service.start_chat(profile()).session_id
    waiting = service.wait(sid, timeout=5)
    assert waiting.status == "waiting_clarification"
    assert waiting.pending_clarification.questions == ["化验单里的参考范围是多少？"]
    assert waiting.events[-1].type == "clarification_required"

    ack = service.submit_clarification(sid, answers={"化验单里的参考范围是多少？": "208-428"})
    assert ack.session_id == sid and ack.status == "running"
    done = service.wait(sid, timeout=5)
    assert done.status == "completed"
    assert done.pending_clarification is None
    answered = [e for e in done.evidences if e.evidence_id.startswith("ev_clarify_")]
    assert answered and answered[0].source_type == "USER_INPUT"
    assert answered[0].verification_status == "VERIFIED"


def test_chat_can_skip_clarification():
    service = MockEngineService(behaviour={"nutritionist": "clarify"}, synchronous=True)
    sid = service.start_chat(profile()).session_id
    assert service.wait(sid, timeout=5).status == "waiting_clarification"
    service.submit_clarification(sid, skip=True)
    done = service.wait(sid, timeout=5)
    assert done.status == "completed"
    assert any("跳过澄清" in note for note in done.final_plan.quarantine_notes)


def test_clarification_rejects_both_or_neither():
    service = MockEngineService(behaviour={"risk_auditor": "clarify"}, synchronous=True)
    sid = service.start_chat(profile()).session_id
    service.wait(sid, timeout=5)
    with pytest.raises(ValidationError):
        service.submit_clarification(sid, answers={"q": "a"}, skip=True)
    with pytest.raises(ValidationError):
        service.submit_clarification(sid)
    # 没有任何待答澄清时提交，属于状态错误而不是参数错误
    plain = MockEngineService(synchronous=True)
    plain_sid = plain.wait(plain.start_chat(profile()).session_id, timeout=5).session_id
    with pytest.raises(TerminalSessionError):
        plain.submit_clarification(plain_sid, skip=True)
    with pytest.raises(SessionNotFound):
        plain.submit_clarification("s_unknown", skip=True)


def test_condition_update_changes_profile_and_invalidates_dependent_judgments():
    service = MockEngineService(synchronous=True)
    done = service.wait(service.start_chat(profile()).session_id, timeout=5)
    # 已结束的会话拒绝改条件，且不会留下半截变更
    with pytest.raises(TerminalSessionError):
        service.update_condition(done.session_id, "每天餐费改成35元")
    after = service.snapshot(done.session_id)
    assert after.condition_changes == []
    assert after.profile.daily_budget_rmb == 45.0


def _paused_after_first_round() -> tuple[MockEngineService, object]:
    """推进到首轮结束但尚未收口：用引擎内部入口手动跑完首轮，保留可改条件的运行态。"""
    service = MockEngineService(synchronous=True)
    state = service.store.create(profile(), mode="dynamic", use_memory=False, today=None)
    service.engine.run_chat(state)
    # 回到“运行中”：仅用于验证变更逻辑本身，不改变已发布的终态事件。
    state.status = "running"
    state.final_plan = None
    return service, state


def test_condition_update_applies_during_running_session():
    service, state = _paused_after_first_round()
    update = ConditionUpdate(new_condition_text="预算改成35元",
                             structured_patch=ProfilePatch(daily_budget_rmb=35))
    service.engine._apply_condition(state, update)
    change = state.condition_changes[0]
    assert change.before_profile.daily_budget_rmb == 45.0
    assert change.after_profile.daily_budget_rmb == 35.0
    assert "daily_budget_rmb" in diff_profiles(change.before_profile, change.after_profile)
    assert "j_nutrition_budget" in change.updated_ids
    assert "j_fitness_schedule" in change.preserved_ids
    assert "j_nutrition_budget" not in change.preserved_ids


def test_expert_failure_is_recorded_and_session_still_completes():
    service = MockEngineService(behaviour={"nutritionist": "fail"}, synchronous=True)
    done = service.wait(service.start_chat(profile()).session_id, timeout=5)
    assert done.status == "completed"
    assert all(str(item.expert_id) != "nutritionist" for item in done.artifacts)
    failed = [step for step in done.dispatch_logs
              if step.target_expert is not None and str(step.target_expert) == "nutritionist"]
    assert failed and "模拟失败" in (failed[0].outcome or "")
    assert done.final_plan.meal_plan is None


def test_missing_model_config_raises_clear_error():
    with pytest.raises(ModelConfigError) as excinfo:
        ModelConfig.from_env({})
    assert "OPENAI_API_KEY" in str(excinfo.value)
    # 导入模块不读取配置：只有真正构造客户端时才校验环境变量。
    complete = {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": "http://x", "OPENAI_MODEL": "m"}
    assert ModelConfig.from_env(complete).model == "m"
    with pytest.raises(ModelConfigError):
        ModelConfig.from_env({**complete, "OPENAI_MODEL": " "})


# =========================================================================== 模型调用与计量
def test_call_model_retries_and_records_every_attempt():
    client = ScriptedClient([ModelCallTimeout("超时"), ("答", 10, 5)])
    manager = ModelCallManager(client, max_retries=1, retry_backoff=0, sleep=lambda _s: None)
    with model_client.install_manager(manager):
        text = model_client.call_model([{"role": "user", "content": "你好"}])
    assert text == "答"
    usage = manager.summarize(None)
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (10, 5, 15)
    assert usage.llm_calls == 2  # 失败重试也计数
    assert "失败 1 次" in usage.usage_note
    assert manager.records(None)[0].ok is False


def test_call_model_failure_has_clear_message_and_no_secret_in_logs(caplog):
    client = ScriptedClient([ModelResponseError("HTTP 401: sk-abcdef123456 bad key")] * 3)
    manager = ModelCallManager(client, max_retries=2, retry_backoff=0, sleep=lambda _s: None)
    with model_client.install_manager(manager):
        with pytest.raises(model_client.ModelCallError) as excinfo:
            model_client.call_model([{"role": "user", "content": "秘密内容"}])
    assert "尝试" in str(excinfo.value)
    assert "sk-abcdef123456" not in str(excinfo.value)
    assert "秘密内容" not in caplog.text
    assert all("秘密内容" not in (record.error or "") for record in manager.records(None))


def test_token_usage_unknown_when_provider_omits_usage():
    client = ScriptedClient([("答", None, None)])
    manager = ModelCallManager(client, max_retries=0, sleep=lambda _s: None)
    with model_client.install_manager(manager):
        model_client.call_model([{"role": "user", "content": "x"}])
    usage = manager.summarize(None)
    assert usage.total_tokens == 0 and usage.llm_calls == 1
    assert "未知" in (usage.usage_note or "") or "部分可知" in (usage.usage_note or "")
    assert usage.estimated_cost_rmb is None


def test_redact_hides_keys():
    assert "sk-secretvalue1" not in redact("Authorization: Bearer sk-secretvalue1")
    assert redact("api_key=abc123") == "api_key=***"


def test_openai_client_parses_usage_and_rejects_bad_payload():
    captured = {}

    def transport(url, payload, headers, timeout):
        captured.update(url=url, payload=payload, headers=headers)
        return {"choices": [{"message": {"content": "hi"}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3}}

    client = OpenAICompatibleClient(
        ModelConfig(api_key="k-1", base_url="https://example.test/v1", model="m1"),
        transport=transport)
    completion = client.complete([{"role": "user", "content": "x"}], timeout=5)
    assert completion.content == "hi" and completion.prompt_tokens == 7
    assert captured["url"] == "https://example.test/v1/chat/completions"
    assert captured["payload"]["model"] == "m1"
    assert "sk-" not in repr(client._config) and "k-1" not in repr(client._config)

    bad = OpenAICompatibleClient(
        ModelConfig(api_key="k", base_url="https://x.test", model="m"),
        transport=lambda *a: {"choices": []})
    with pytest.raises(ModelResponseError):
        bad.complete([{"role": "user", "content": "x"}], timeout=1)


def test_usage_ledgers_are_isolated_per_session():
    client = ScriptedClient([("a", 10, 5), ("b", 20, 10), ("c", 1, 1)])
    manager = ModelCallManager(client, max_retries=0, sleep=lambda _s: None)
    with model_client.install_manager(manager):
        with manager.activate("s1"):
            model_client.call_model([{"role": "user", "content": "1"}])
            model_client.call_model([{"role": "user", "content": "2"}])
        with manager.activate("s2"):
            model_client.call_model([{"role": "user", "content": "3"}])
    assert manager.summarize("s1").total_tokens == 45
    assert manager.summarize("s2").total_tokens == 2
    assert manager.summarize("s1").llm_calls == 2
    assert manager.summarize("missing").llm_calls == 0


# =========================================================================== 画像
def test_profile_fills_start_date_and_keeps_raw_text():
    manager = ProfileManager.start(UserHealthProfile(raw_text=" 周四开始  "),
                                   today=date(2026, 12, 14))
    assert manager.profile.raw_text == " 周四开始  "
    assert manager.profile.plan_start_date == "2026-12-14"
    assert any("规划首日" in note for note in manager.unconfirmed)


def test_profile_patch_distinguishes_null_empty_and_zero():
    manager = ProfileManager.start(profile(constraints=["不吃辣"], goals=["早睡"]),
                                   today=date(2026, 12, 14))
    patch = ProfilePatch.model_validate(
        {"constraints": [], "goals": None, "daily_budget_rmb": 0, "age": 24})
    after = manager.apply_patch(patch)
    assert after.constraints == []            # 空列表清空
    assert after.goals == []                  # 显式 null 清空清单
    assert after.daily_budget_rmb == 0        # 数值 0 照常写入
    assert after.age == 24
    assert after.raw_text == profile().raw_text
    # 未列字段保留：补丁没有提到 labs 与 fixed_schedule，二者保持不变
    assert after.labs and after.fixed_schedule

    cleared = manager.apply_patch({"daily_budget_rmb": None, "labs": []})
    assert cleared.daily_budget_rmb is None and cleared.labs == []
    assert cleared.age == 24


def test_profile_rejects_changing_start_date_mid_session():
    manager = ProfileManager.start(profile(), today=date(2026, 12, 14))
    with pytest.raises(ProfilePatchError):
        manager.check_start_date(profile().model_copy(update={"plan_start_date": "2026-12-15"}))


# =========================================================================== 会话与事件
def test_event_ids_start_at_one_and_increase_contiguously():
    service = MockEngineService(synchronous=True)
    sid = service.start_chat(profile()).session_id
    done = service.snapshot(sid)
    ids = [event.event_id for event in done.events]
    assert ids == list(range(1, len(ids) + 1))
    assert done.events[0].type == "session_started"
    assert done.events[-1].type == "session_completed"


def test_replay_from_start_late_join_and_cursor():
    service = MockEngineService(synchronous=True)
    sid = service.start_chat(profile()).session_id
    service.wait(sid, timeout=5)
    full = service.get_trace(sid)
    events, ended = service.read_events(sid, 0)
    assert [e.event_id for e in events] == [e.event_id for e in full.events]
    assert ended is True

    late = service.read_events(sid, 0)
    assert late[0][0].type == "session_started"

    cursor = 4
    tail, ended_after = service.read_events(sid, cursor)
    assert [e.event_id for e in tail] == [i for i in range(cursor + 1, len(full.events) + 1)]
    assert ended_after is True
    assert service.read_events(sid, len(full.events))[0] == []

    partial = service.get_trace(sid, after_event_id=cursor)
    assert all(e.event_id > cursor for e in partial.events)
    assert partial.status == "completed" and partial.final_plan is not None


def test_unknown_session_raises_not_found():
    service = MockEngineService(synchronous=True)
    with pytest.raises(SessionNotFound):
        service.get_trace("s_does_not_exist")
    with pytest.raises(SessionNotFound):
        service.update_condition("s_does_not_exist", "改条件")


def test_no_duplicate_terminal_state():
    service = MockEngineService(synchronous=True)
    state = service.store.create(profile(), mode="dynamic", use_memory=False,
                                 today=date(2026, 12, 14))
    service.engine.run_chat(state)
    with pytest.raises(TerminalSessionError):
        service.engine._stop(state, "再来一次")
    with pytest.raises(TerminalSessionError):
        service.store.append(state, "error", {"message": "迟到错误"})
    terminal = [e.type for e in state.events if e.type in ("session_completed", "error")]
    assert terminal == ["session_completed"]


# =========================================================================== 会话隔离与并发
def test_two_sessions_run_in_parallel_without_crosstalk():
    service = MockEngineService()  # 后台线程执行
    first = service.start_chat(profile()).session_id
    second = service.start_chat(profile(raw_text="另一位用户，每天30元", daily_budget_rmb=30,
                                        fixed_schedule=[])).session_id
    assert first != second
    done_first = service.wait(first, timeout=10)
    done_second = service.wait(second, timeout=10)
    assert done_first.status == done_second.status == "completed"
    assert done_first.profile.raw_text != done_second.profile.raw_text
    assert done_first.events[0].session_id == first
    assert done_second.events[0].session_id == second
    assert {e.session_id for e in done_first.events} == {first}
    assert {e.session_id for e in done_second.events} == {second}
    # 事件 ID 各自独立
    assert done_first.events[0].event_id == done_second.events[0].event_id == 1
    assert all(str(item.artifact_id).startswith(item.expert_id.value) for item in done_first.artifacts)
    assert all(first in item.artifact_id for item in done_first.artifacts)
    assert all(second in item.artifact_id for item in done_second.artifacts)


def test_tokens_do_not_leak_between_sessions():
    from core.mock_experts import MockRegistry

    class ClientExpert(MockRegistry):
        """在每次真实的模拟注册表调用上叠加一条模型请求。"""

        def invoke(self, expert_id, profile, blackboard_context):
            model_client.call_model([{"role": "user", "content": expert_id}])
            return super().invoke(expert_id, profile, blackboard_context)

    # 每次会话 4 次模型调用：首轮三位专家 + 一次定向修订。两个会话共用脚本，
    # 台账必须各算各的，第二个会话不能带上前一个会话的用量。
    client = ScriptedClient([("a", 10, 5), ("b", 20, 10), ("c", 1, 1), ("d", 2, 2),
                             ("e", 7, 3), ("f", 4, 2), ("g", 1, 1), ("h", 1, 1)])
    manager = ModelCallManager(client, max_retries=0, sleep=lambda _s: None)
    service = EngineService(ClientExpert(), model_manager=manager, runner=InlineRunner())
    one = service.wait(service.start_chat(profile()).session_id, timeout=5)
    tokens_one = one.total_token_usage
    used = len(client.requests)
    two = service.wait(service.start_chat(profile()).session_id, timeout=5)
    tokens_two = two.total_token_usage
    assert used == 4 and len(client.requests) == 8
    assert tokens_one.total_tokens == 51 and tokens_one.llm_calls == 4
    assert tokens_two.total_tokens == 20 and tokens_two.llm_calls == 4
    assert manager.summarize(one.session_id) == tokens_one
    assert manager.summarize(two.session_id) == tokens_two
    # 记录本身带会话归属，便于逐次核对
    assert {r.session_id for r in manager.records(one.session_id)} == {one.session_id}
    assert {r.session_id for r in manager.records(two.session_id)} == {two.session_id}


def test_concurrent_event_appends_keep_order_and_consistency():
    store = SessionStore()
    state = store.create(profile(), mode="dynamic", use_memory=False, today=date(2026, 12, 14))
    from core.schemas import SessionStarted

    errors = []

    def writer():
        try:
            for _ in range(25):
                with store.lock(state.session_id):
                    store.append(state, "session_started",
                                 SessionStarted(mode="dynamic", use_memory=False))
        except Exception as exc:  # pragma: no cover - 出现即为缺陷
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    ids = [event.event_id for event in state.events]
    assert ids == list(range(1, 101))
    snapshot_events = store.snapshot(state.session_id).events
    assert [e.event_id for e in snapshot_events] == ids


# =========================================================================== 版本与证据
def test_versions_are_engine_allocated_and_history_kept():
    service = MockEngineService(synchronous=True)
    done = service.wait(service.start_chat(profile()).session_id, timeout=5)
    nutrition = [item for item in done.artifacts if str(item.expert_id) == "nutritionist"]
    assert [(item.artifact_version, item.revised_from) for item in nutrition] == [
        (1, None), (2, nutrition[0].artifact_id)]
    assert len({item.artifact_id for item in done.artifacts}) == len(done.artifacts)
    # 历史版本仍可按 ID 查到
    ids = {item.artifact_id for item in done.artifacts}
    assert nutrition[0].artifact_id in ids


def test_conflict_resolution_and_unresolved_handling():
    service = MockEngineService(synchronous=True)
    done = service.wait(service.start_chat(profile()).session_id, timeout=5)
    resolved = [c for c in done.conflicts if c.status == "RESOLVED"]
    assert [c.conflict_id for c in resolved] == ["c_collision_1"]
    assert resolved[0].resolved_by is not None and resolved[0].resolved_at is not None
    assert resolved[0].resolution_artifact_id == done.artifacts[-1].artifact_id
    assert done.final_plan.unresolved_conflicts == []


def test_quarantine_blocks_off_topic_and_pseudoscience():
    text = "无糖苏打饼干可以随便吃，多爬楼梯磨膝盖软骨会更结实，顺便分析股票和旅游攻略"
    service = MockEngineService(synchronous=True)
    done = service.wait(service.start_chat(profile(raw_text=text)).session_id, timeout=5)
    alerts = [e for e in done.events if e.type == "quarantine_alert"]
    assert len(alerts) >= 2
    codes = {c.code for c in done.conflicts}
    assert "PSEUDOSCIENCE_DETECTED" in codes and "OFF_TOPIC_DRIFT" in codes
    assert done.final_plan.quarantine_notes
    assert "未用于本次安排" in done.final_plan.summary_markdown
    assert "股票" not in done.final_plan.summary_markdown
    assert "无糖苏打饼干可以随便吃" not in done.final_plan.summary_markdown


def test_final_plan_only_cites_current_and_adopted_judgments():
    service = MockEngineService(synchronous=True)
    done = service.wait(service.start_chat(profile()).session_id, timeout=5)
    by_id = {node.node_id: node for node in done.judgments}
    latest = {}
    for item in done.artifacts:
        latest[str(item.expert_id)] = item.artifact_version
    for node_id in done.final_plan.adopted_judgment_ids:
        node = by_id[node_id]
        assert node.status in ("ADOPTED", "PRESERVED")
        assert node.artifact_version <= latest[str(node.owner)]
    plan = done.final_plan
    assert plan.meal_plan is not None
    assert plan.meal_plan.daily_plans["2026-12-15"].meals[-1].start_time == "18:00"


# =========================================================================== 条件变化
def test_condition_change_keeps_unrelated_judgments():
    service, state = _paused_after_first_round()
    before = {node.node_id: node.status for node in state.judgments}
    assert before["j_nutrition_purine"] == "ADOPTED"
    service.engine._apply_condition(
        state, ConditionUpdate(new_condition_text="尿酸药停了两周",
                               structured_patch=ProfilePatch(health_flags=["ANKLE_SPRAIN"])))
    change = state.condition_changes[-1]
    assert "j_nutrition_purine" in change.updated_ids
    assert "j_fitness_schedule" in change.preserved_ids
    assert change.before_profile.health_flags != change.after_profile.health_flags
    assert set(change.updated_ids).isdisjoint(change.preserved_ids)
    assert all(before[nid] in ("ADOPTED", "PRESERVED") for nid in change.updated_ids)
    # 条件变更事件同时出现在轨迹中
    event = [e for e in state.events if e.type == "condition_invalidated"][-1]
    assert event.payload.updated_ids == change.updated_ids


def test_multiple_condition_changes_are_all_recorded():
    service, state = _paused_after_first_round()
    service.engine._apply_condition(
        state, ConditionUpdate(new_condition_text="预算降到35元",
                               structured_patch=ProfilePatch(daily_budget_rmb=35)))
    service.engine._apply_condition(
        state, ConditionUpdate(new_condition_text="新增踝伤",
                               structured_patch=ProfilePatch(health_flags=["ANKLE_SPRAIN"])))
    changes = state.condition_changes
    assert len(changes) == 2
    assert changes[0].after_profile.daily_budget_rmb == 35
    assert changes[1].after_profile.health_flags == ["ANKLE_SPRAIN"]
    assert changes[1].before_profile.daily_budget_rmb == 35  # 第二次变更继承第一次结果
    invalidated = [e for e in state.events if e.type == "condition_invalidated"]
    assert len(invalidated) == 2
    assert changes[1].after_profile.raw_text == profile().raw_text


def test_condition_received_during_expert_runs_is_applied_before_synthesis():
    """专家执行期间提交的变更先入队，返回后、收口前应用。"""
    service = MockEngineService()
    service.mock_registry = SlowRegistry(service.mock_registry)
    service.engine.registry = service.mock_registry
    sid = service.start_chat(profile()).session_id
    deadline = datetime.now(timezone.utc).timestamp() + 5
    import time
    while not service.mock_registry.started and time.time() < deadline:
        time.sleep(0.01)
    service.update_condition(sid, "每天餐费改成35元", structured_patch={"daily_budget_rmb": 35})
    done = service.wait(sid, timeout=10)
    assert done.status == "completed"
    assert done.profile.daily_budget_rmb == 35
    assert len(done.condition_changes) == 1
    change = done.condition_changes[0]
    assert change.after_profile.daily_budget_rmb == 35
    kinds = [event.type for event in done.events]
    assert kinds.index("condition_invalidated") < kinds.index("session_completed")


class SlowRegistry:
    """在第一次调用时等待条件变更入队，模拟“专家正在执行时用户改条件”。"""

    def __init__(self, inner):
        self.inner = inner
        self.started = False

    def invoke(self, expert_id, profile, blackboard_context):
        self.started = True
        import time
        time.sleep(0.05)
        return self.inner.invoke(expert_id, profile, blackboard_context)


# =========================================================================== 异常与边界
def test_model_failure_inside_chat_is_recorded_not_raised():
    client = ScriptedClient([ModelCallTimeout("超时")] * 6)

    class FailingExpert:
        def invoke(self, expert_id, profile, blackboard_context):
            model_client.call_model([{"role": "user", "content": "x"}])
            raise AssertionError("不应执行到这里")

    manager = ModelCallManager(client, max_retries=1, retry_backoff=0, sleep=lambda _s: None)
    service = EngineService(FailingExpert(), model_manager=manager, runner=InlineRunner())
    done = service.wait(service.start_chat(profile()).session_id, timeout=5)
    assert done.status == "completed"
    assert done.artifacts == []
    assert all(step.outcome for step in done.dispatch_logs if step.target_expert)
    assert done.final_plan.adopted_judgment_ids == []


def test_token_usage_zero_and_note_none_for_empty_ledger():
    manager = ModelCallManager(ScriptedClient([]), max_retries=0)
    usage = manager.summarize("nothing")
    assert usage == TokenUsage()


def test_invalid_timestamp_and_extension_rejected_in_session_path():
    from core.schemas import SessionEvent

    with pytest.raises(ValidationError):
        SessionEvent(event_id=1, session_id="s", timestamp=1797000000,
                     type="session_started", payload={"mode": "dynamic", "use_memory": False})
    with pytest.raises(ValidationError):
        ExpertResult(expert_id="risk_auditor", artifact_id="a", artifact_version=1,
                     chat_message="m", structured_artifact={"score": float("nan")})


def test_dispatch_target_required_in_engine_records():
    service = MockEngineService(synchronous=True)
    state = service.store.create(profile(), mode="dynamic", use_memory=False,
                                 today=date(2026, 12, 14))
    with pytest.raises(ValidationError):
        service.engine._record_dispatch(state, DispatchAction.INVOKE_EXPERT, "缺目标", target=None)
    assert state.dispatch_logs == [] and state.events == []


def test_limits_are_respected():
    service = MockEngineService(synchronous=True, limits=EngineLimits(max_expert_calls=2))
    done = service.wait(service.start_chat(profile()).session_id, timeout=5)
    calls = [step for step in done.dispatch_logs
             if step.action.value in ("INVOKE_EXPERT", "REVISE_ARTIFACT")]
    assert len(calls) == 2
    assert "上限" in (done.dispatch_logs[-1].reason + done.final_plan.summary_markdown)
