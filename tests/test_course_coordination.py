"""只注入离线模型，四例、三专家、LangGraph、审计和运行脚本均走正式入口。"""
from __future__ import annotations

import json
import socket
from datetime import date, timedelta

import pytest

from core.engine import EXPERT_ORDER
from core.model_client import ChatCompletion, ModelCallManager
from core.product_model import ProductModel
from core.schemas import ConditionUpdate, SessionSnapshot, UserHealthProfile
from core.service import EngineService, InlineRunner
from eval import run_benchmark as bench
from eval.cases import get_cases
from tests.test_coordinator import _fact, _receipt, _scope, _talk
from tests.test_engine_alignment import facts as alignment_facts
from tests.test_team_continuity import _payload, _week
from tests.test_v2_dispatch_comparison import ComparisonClient, _profile

RISK, FOOD, MOVE = EXPERT_ORDER


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args):
        pytest.fail("离线实验不能联网或读取真实凭据")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(ProductModel, "config", deny)
    monkeypatch.setattr(bench, "product_model",
                        lambda: ProductModel("nc", "gpt-6.3-astra", "https://invalid.local", 8051, (), "medium"))


class Remote:
    model = "offline-only"

    def __init__(self, *, direct=False, fail_writer=False, offer_menu=False):
        self.direct = direct
        self.fail_writer = fail_writer
        self.offer_menu = offer_menu
        self.seen = []
        self.briefs = []

    def complete(self, messages, *, timeout):
        prompt = messages[0]["content"]
        raw = messages[-1]["content"]
        if "只读用户原话" in prompt:
            role = "condition" if "change_scope" in prompt else "entry"
            # 故意只提一位专家，要求仅答疑，且附阻塞式澄清，均不得缩减正式任务。
            facts = [_talk(raw, "不需要问任何人。")] if self.direct else [
                _scope(raw, MOVE, ask_only=True, purposes={MOVE: "核对活动时段"})]
            if role == "condition":
                facts = [_scope(raw, FOOD, MOVE, RISK, ask_only=True, coupled=True),
                         _fact("change_scope", {"domains": ["safety", "movement", "diet"], "diet": "review"}, raw),
                         _fact("daily_budget_rmb", 3, "3")]
            result = dict(facts=facts, uncertainties=[dict(question="要不要继续？", why="等待确认", blocking=True)])
        elif "对照核对表进行交付" in prompt:
            role = "writer"
            receipts = json.loads(raw)["核对"]
            result = _receipt("先确定现在能坚持的节奏，身体不适时先休息。", receipts["meals"],
                              receipts["activities"], receipts["pending"])
        else:
            tools = {t["name"] for t in _payload(messages, "你可以直接自然回答")}
            role = (RISK if "validate_health_observations" in tools
                    else MOVE if "check_exercise_red_flags" in tools else FOOD)
            self.briefs.append(_payload(messages, "这次是团队协作"))
            result = {RISK: "不适时先请医生评估。", MOVE: "先休息，等恢复再重新安排。",
                      FOOD: "饮食要照顾你的实际情况。"}[role]
            if role == FOOD and self.offer_menu:
                case = get_cases()[0]
                start = date.fromisoformat(case.first_day)
                result = _week(case.profile.raw_text, days=[(start + timedelta(days=i)).isoformat() for i in range(7)])
                self.offer_menu = False
        self.seen.append((role, prompt, timeout))
        if role == "writer" and self.fail_writer:
            raise TimeoutError
        return ChatCompletion(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False), 10, 3)

    def manager(self):
        return ModelCallManager(self, max_retries=0, timeout=120, extract_profile=True)


def _snapshot(path):
    return SessionSnapshot.model_validate_json((path / "snapshot.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("number,case", list(enumerate(get_cases(), 1)), ids=lambda x: getattr(x, "case_id", str(x)))
def test_pair_preserves_shared_coordination_costs_and_controlled_order(tmp_path, number, case):
    clients = []

    def factory():
        clients.append(Remote())
        return clients[-1].manager()

    dest = tmp_path / "series"
    rows = bench.run_batch(dest, case_number=number, manager_factory=factory)
    assert len(rows) == 2 and {r["mode"] for r in rows} == {"dynamic", "round_robin"}
    assert len({r["sid"] for r in rows}) == 2
    assert bench._read(dest / "manifest.json")["transport"] == "injected"
    saved = bench._read(dest / case.case_id / "case.json")
    assert saved == case.model_dump(mode="json", exclude_unset=True)
    assert clients[0].seen[0] == clients[1].seen[0]
    assert clients[0].seen[-1] == clients[1].seen[-1]
    for row, model in zip(rows, clients, strict=True):
        path = dest / case.case_id / row["mode"]
        snap = _snapshot(path)
        assert row["sid"] == snap.session_id and all(e.session_id == snap.session_id for e in snap.events)
        assert row["status"] == "completed" and row["protocol_errors"] == []
        assert row["audit"]["passed"] and row["source"] == "team_model"
        assert row["roles"][:3] == list(EXPERT_ORDER)
        assert row["selected"] == ([FOOD, MOVE, RISK] if case.intervention else [MOVE])
        assert not snap.events[0].payload.use_memory
        assert not hasattr(snap.final_plan, "next_question")
        assert all(b["coordinator"] == "VitaCouncil" and not b["ask_only"] and not b["review_only"]
                   for b in model.briefs)
        dispatch = [d for d in snap.dispatch_logs if d.target_expert]
        assert all(d.coordination["adoption"] == "controlled_order" for d in dispatch[:3])
        assert all(d.coordination["proposed"] == [MOVE] and d.coordination["change"] == 0 for d in dispatch[:3])
        assert dispatch[2].assignment == "核对活动时段"
        if row["mode"] == "round_robin":
            assert row["roles"] == [EXPERT_ORDER[i % 3] for i in range(len(dispatch))]
            assert all(d.coordination["adoption"] == "controlled_order" for d in dispatch)
        roles = [role for role, _, _ in model.seen]
        assert roles.count("entry") == roles.count("writer") == row["writer_calls"] == 1
        assert roles[:2] == ["entry", RISK] and roles[-1] == "writer"
        assert roles.count("condition") == int(case.intervention is not None)
        assert all(timeout == 120 for _, _, timeout in model.seen)
        assert all(c not in model.seen[0][1] for c in case.checks)
        assert all(text in model.seen[0][1] for text in case.profile.goals + case.profile.constraints)
        assert all(item.check_id not in model.seen[0][1] for item in case.expected_check_points)
        if case.intervention:
            assert case.intervention.new_condition_text not in model.seen[0][1]
        assert row["calls"] == len(roles) == snap.total_token_usage.llm_calls
        assert snap.total_token_usage.total_tokens == 13 * len(roles) and not row["failed_calls"]
        assert all(r["attempt"] == 1 and r["ok"] for r in bench._read(path / "ledger.json"))
        if case.intervention:
            change, = snap.condition_changes
            assert roles[roles.index("condition") - 1] == MOVE
            i = next(i for i, e in enumerate(snap.events) if e.type == "condition_invalidated")
            assert [e.payload.expert_id for e in snap.events[:i] if e.type == "expert_message"] == list(EXPERT_ORDER)
            assert change.structured_patch == case.intervention.structured_patch
            assert change.after_profile.health_flags == ["KNEE_INJURY", "ANKLE_SPRAIN"]
            assert change.after_profile.daily_budget_rmb == 45 and snap.profile.daily_budget_rmb == 45
            assert change.after_profile.constraints == case.intervention.structured_patch.constraints
            assert dispatch[3].target_expert == RISK
            assert dispatch[3].coordination["proposed"] == [FOOD, MOVE, RISK]
            assert dispatch[3].coordination["change"] == 1
            assert dispatch[3].coordination["domains"] == ["safety", "movement", "diet"]
            if row["mode"] == "dynamic":
                assert dispatch[3].action == "INCREMENTAL_REPLAN"
    assert case == get_cases()[number - 1]


@pytest.mark.parametrize("mode", bench.MODES)
def test_formal_refuses_direct_answer_and_keeps_failed_writer_in_the_ledger(tmp_path, mode):
    client = Remote(direct=True, fail_writer=True)
    row = bench.run_session(get_cases()[0], mode, client.manager(), tmp_path)
    snap = _snapshot(tmp_path)
    assert row["roles"][:3] == list(EXPERT_ORDER) and row["selected"] == []
    assert row["failed_calls"] == row["writer_calls"] == 1
    assert row["source"] == "checked_summary"
    assert "不需要问任何人" not in snap.final_plan.summary_markdown
    assert "没能完成综合整理" in snap.final_plan.summary_markdown
    assert "部分可知" in row["usage"]["usage_note"]
    assert row["usage"]["total_tokens"] == 13 * (len(client.seen) - 1)
    assert bench._read(tmp_path / "ledger.json")[-1]["ok"] is False


@pytest.mark.parametrize("mode", bench.MODES)
def test_unverified_clinical_precondition_blocks_even_a_calculated_menu(tmp_path, mode):
    row = bench.run_session(get_cases()[0], mode, Remote(offer_menu=True).manager(), tmp_path)
    snap = _snapshot(tmp_path)
    assert row["roles"][:3] == list(EXPERT_ORDER)
    menu = next(a for a in snap.artifacts if a.expert_id == FOOD)
    assert sum(len(d.meals) for d in menu.structured_artifact.daily_plans.values()) == 21
    assert any(d.action == "VERIFY_CLAIM" and d.result_artifact_id == menu.artifact_id
               and "目录复算通过" in d.reason for d in snap.dispatch_logs)
    assert snap.final_plan.meal_plan is None and snap.final_plan.exercise_and_schedule is None
    assert not set(snap.final_plan.adopted_judgment_ids) & {j.node_id for j in menu.judgments}
    assert "安全前提还没核实" in snap.final_plan.summary_markdown


def test_predefined_constraint_change_is_not_an_automatically_appended_note(tmp_path, monkeypatch):
    from core.engine import Engine
    original = Engine._invalidate_judgments
    changes = []

    def observe(self, state, changed, before, after):
        changes.append(set(changed))
        return original(self, state, changed, before, after)

    monkeypatch.setattr(Engine, "_invalidate_judgments", observe)
    row = bench.run_session(get_cases()[1], "dynamic", Remote().manager(), tmp_path)
    assert row["status"] == "completed"
    assert changes == [{"constraints", "health_flags"}]


@pytest.mark.parametrize("mode", bench.MODES)
def test_formal_calendar_is_delegated_only_after_each_condition_arrives(tmp_path, mode):
    client = Remote()
    case = get_cases()[1]
    first = {"start": case.first_day, "days": 7}
    amended = dict(first, change_window={"start": "2026-12-22", "end": "2026-12-24"})
    row = bench.run_session(case, mode, client.manager(), tmp_path)
    snap = _snapshot(tmp_path)
    later = [b for b in client.briefs if "latest_user_change" in b]
    initial = [b for b in client.briefs if "latest_user_change" not in b]
    assert {b["you"] for b in initial} == {"健康顾问", "营养师", "行动教练"}
    assert all(b["planning_window"] == first for b in initial)
    assert all(case.intervention.new_condition_text not in str(b) for b in initial)
    assert later and all(b["planning_window"] == amended for b in later)
    assert all(b["latest_user_change"] == case.intervention.new_condition_text for b in later)
    assert snap.condition_changes[0].structured_patch == case.intervention.structured_patch
    assert snap.profile.plan_days is case.profile.plan_days is None
    assert row["protocol_errors"] == []


def test_change_window_respects_other_anchors_and_does_not_create_durations():
    from core.profile import change_window
    assert change_window("后天起连续 2 天要开会", "2028-02-27") == {"start": "2028-02-29", "end": "2028-03-01"}
    assert change_window("明天起连续1天出差", "2026-12-31") == {"start": "2027-01-01", "end": "2027-01-01"}
    assert change_window("后天再说，先别动", "2026-12-31") is None
    assert change_window("明天起连续3天出差", None) is None
    assert change_window("明天起连续3天出差", "9999-12-31") is None


@pytest.mark.parametrize("mode", bench.MODES)
def test_saved_conflict_audit_uses_the_same_alias_as_snapshot(tmp_path, monkeypatch, mode):
    original = bench.audit_snapshot
    def with_open_issue(snapshot):
        doc = original(snapshot)
        doc["audit"]["unknowns"].append(f"待核实 risk_auditor_{snapshot.session_id}_v1")
        doc["audit"]["unknown_count"] += 1
        return doc
    monkeypatch.setattr(bench, "audit_snapshot", with_open_issue)
    row = bench.run_session(get_cases()[3], mode, Remote().manager(), tmp_path)
    assert row["audit"] == with_open_issue(_snapshot(tmp_path))["audit"]
    assert f"待核实 risk_auditor_{row['sid']}_v1" in row["audit"]["unknowns"]


def test_protocol_checker_rejects_hidden_routing_and_a_dropped_call(tmp_path):
    case = get_cases()[1]
    client = Remote()
    manager = client.manager()
    bench.run_session(case, "round_robin", manager, tmp_path)
    snap = _snapshot(tmp_path)
    dispatched = [e.payload for e in snap.events if e.type == "dispatch_decision" and e.payload.target_expert]
    assert [s.target_expert for s in dispatched[:4]] == [RISK, FOOD, MOVE, RISK]
    dispatched[3].target_expert = MOVE
    snap.events[0].payload.use_memory = True
    snap.condition_changes[0].after_profile.health_flags = ["KNEE_INJURY"]
    snap.final_plan.reply_source = "coordinator"
    issues = bench.protocol_errors(snap, case, "round_robin", [])
    assert "固定轮询跳过仍可用的专家" in issues
    assert "启动模式或记忆设置不符合约定" in issues
    assert "三位专家首轮返回后、修订及汇总前的干预不符" in issues
    assert "正式评测不允许总控直答" in issues
    assert "模型账本与终版不一致或存在网络重试" in issues


def test_same_series_never_overwrites_failures_or_reuses_results_across_versions(tmp_path, monkeypatch):
    folder = tmp_path / "first"
    rows = bench.run_batch(folder, case_number=1, manager_factory=lambda: Remote(fail_writer=True).manager())
    assert all(r["failed_calls"] for r in rows)

    def unused():
        pytest.fail("不可自动重发")
    assert bench.run_batch(folder, case_number=1, resume=True, manager_factory=unused) == rows
    with pytest.raises(ValueError, match="已存在"):
        bench.run_batch(folder, case_number=1, manager_factory=unused)
    with pytest.raises(ValueError, match="运行方式已变"):
        bench.run_batch(folder, case_number=1, resume=True)
    (folder / get_cases()[0].case_id / "dynamic" / "result.json").rename(folder / "prior.json")
    with pytest.raises(ValueError, match="未完成记录"):
        bench.run_batch(folder, case_number=1, resume=True, manager_factory=unused)
    monkeypatch.setattr(bench, "source_digest", lambda: "other")
    with pytest.raises(ValueError, match="代码"):
        bench.run_batch(folder, case_number=1, resume=True, manager_factory=unused)


def test_runner_default_is_non_network_preview(tmp_path):
    path = tmp_path / "absent"
    assert bench.main(["--out", str(path)]) == 0
    assert not path.exists()


class _CoupledPlanning(ComparisonClient):
    """架构验证。完全相同的专业工具响应，只改变条件入口返回的优先角色和餐时依赖建议。"""

    def __init__(self, primary, coupled, history, false_link):
        super().__init__()
        self.primary = primary
        self.coupled = coupled
        self.labels = []
        self.consult = None if history else Remote()
        self.false_link = false_link

    def reply(self, messages):
        system = messages[0]["content"]
        raw = messages[-1]["content"]
        if "只读用户原话" in system:
            if "change_scope" in system:
                self.labels.append("condition")
                other = MOVE if self.primary == FOOD else FOOD
                return {"facts": [
                    _scope(raw, self.primary, other, coupled=self.coupled),
                    _fact("change_scope", dict(domains=["movement", "diet"], diet="review"), raw)]}
            self.labels.append("entry")
            if self.consult:
                return {"facts": [_scope(raw, MOVE, FOOD)]}
            rows = [item for item in alignment_facts(True) if item["path"] != "fixed_schedule"]
            return {"facts": [*rows, _scope(raw, MOVE, FOOD, RISK, coupled=True)]}
        if "对照核对表进行交付" in system:
            self.labels.append("writer")
            data = json.loads(raw)["核对"]
            text = ("这次只讨论饮食和作息建议，还没有可以照着执行的详细安排。"
                    if self.consult and not self.false_link else "已按最新要求核对饮食和活动，详情可以打开方案查看。")
            return _receipt(text, data["meals"], data["activities"], data["pending"])
        self.labels.append("expert")
        if self.consult:
            return self.consult.complete(messages, timeout=120).content
        return super().reply(messages)


def _transfer(mode, primary, *, coupled, history=True, false_link=False):
    client = _CoupledPlanning(primary, coupled, history, false_link)
    service = EngineService(runner=InlineRunner(), clock=lambda: date(2026, 12, 21), coordinator=True,
                            course_coordinator=True, model_manager=ModelCallManager(
                                client, extract_profile=True, max_retries=0))
    change = ConditionUpdate(new_condition_text="改成每天饭钱三十，早点儿睡，十点半睡到早上七点半。",
                             structured_patch=dict(daily_budget_rmb=30, sleep_window="22:30-07:30"))
    profile = _profile() if history else UserHealthProfile(
        raw_text="每天伙食 42 元，23:30 睡 07:30 起。下周想吃好睡好，给我点建议。",
        daily_budget_rmb=42, sleep_window="23:30-07:30", plan_start_date=_profile().plan_start_date)
    started = service.start_chat(profile, mode=mode, eval_mode=True, intervention=change)
    trace = service.get_trace(started.session_id)
    assert trace.status == "completed" and not client.errors
    assert trace.total_token_usage.llm_calls == len(client.labels) == len(service.model_manager.records(started.session_id))
    phases = [phase for phase in client.labels if phase != "expert"]
    if false_link:
        assert phases == ["entry", "condition", "writer", "writer"]
    else:
        assert phases == ["entry", "condition", "writer"]
    assert bench.audit_snapshot(trace)["audit"]["passed"]
    return trace


@pytest.mark.parametrize("mode", bench.MODES)
@pytest.mark.parametrize("primary,coupled", [(MOVE, False), (FOOD, False), (MOVE, True)])
def test_prior_action_evidence_takes_priority_over_suggested_order(mode, primary, coupled):
    trace = _transfer(mode, primary, coupled=coupled)
    tasks = [d for d in trace.dispatch_logs if d.target_expert]
    later = [FOOD, MOVE] if mode == "dynamic" else list(EXPERT_ORDER)
    assert [d.target_expert for d in tasks] == [*EXPERT_ORDER, *later]
    assert [d.result_artifact_id for d in tasks] == [a.artifact_id for a in trace.artifacts]
    assert all(d.coordination["change"] == 0 for d in tasks[:3])
    assert all(d.coordination["change"] == 1 and d.coordination["primary"] == primary for d in tasks[3:])
    change, = trace.condition_changes
    assert set(change.target_experts) == {FOOD, MOVE}
    old_move = trace.artifacts[2]
    assert any("nutritionist.daily_plans" in j.depends_on_constraints for j in old_move.judgments)
    assert {j.node_id for j in old_move.judgments} <= set(change.updated_ids)
    assert not set(change.updated_ids).intersection(trace.final_plan.adopted_judgment_ids)
    if mode == "dynamic":
        assert tasks[3].coordination["adoption"] == ("reordered" if primary == MOVE else "accepted")
        assert set(change.preserved_ids) <= set(trace.final_plan.adopted_judgment_ids)
        assert tasks[3].coordination["versions"] == {RISK: 1}
    else:
        assert all(d.coordination["adoption"] == "controlled_order" for d in tasks)
    assert tasks[-1].coordination["versions"][FOOD] == 2
    assert all(d.budget_passed and d.total_cost_rmb <= 30 for d in trace.final_plan.meal_plan.daily_plans.values())
    assert sum(len(day.meals) for day in trace.final_plan.meal_plan.daily_plans.values()) == 21
    assert all(d.sleep_hours_per_day == 9 for d in trace.final_plan.exercise_and_schedule.daily_totals.values())
    assert trace.final_plan.exercise_and_schedule.exercise_sessions and not trace.final_plan.unresolved_conflicts
    assert trace.final_plan.reply_source == "team_model"
    assert trace.total_token_usage.llm_calls == 2 * len(tasks) + 3


@pytest.mark.parametrize("mode", bench.MODES)
@pytest.mark.parametrize("primary", [MOVE, FOOD])
def test_independent_tasks_honor_either_proposal_without_refreshing_empty_menu(mode, primary):
    trace = _transfer(mode, primary, coupled=False, history=False)
    tasks = [d for d in trace.dispatch_logs if d.target_expert]
    assert not any("nutritionist.daily_plans" in j.depends_on_constraints for j in trace.judgments)
    assert not any(day.meals for a in trace.artifacts if a.expert_id == FOOD
                   for day in a.structured_artifact.daily_plans.values())
    assert tasks[3].coordination["primary"] == primary
    assert [d.target_expert for d in tasks[:3]] == list(EXPERT_ORDER)
    proposed = [primary, MOVE if primary == FOOD else FOOD]
    assert [d.target_expert for d in tasks[3:]] == (proposed if mode == "dynamic" else list(EXPERT_ORDER))
    assert tasks[3].coordination["adoption"] == ("accepted" if mode == "dynamic" else "controlled_order")
    assert trace.final_plan.meal_plan is trace.final_plan.exercise_and_schedule is None
    assert trace.final_plan.reply_source == "team_model"
    assert "还没有可以照着执行的详细安排" in trace.final_plan.summary_markdown


@pytest.mark.parametrize("mode", bench.MODES)
def test_text_only_reply_cannot_direct_the_user_to_a_nonexistent_plan(mode):
    trace = _transfer(mode, MOVE, coupled=False, history=False, false_link=True)
    assert trace.final_plan.meal_plan is trace.final_plan.exercise_and_schedule is None
    assert "打开方案查看" not in trace.final_plan.summary_markdown
    assert trace.final_plan.reply_source == "checked_summary"


def test_meal_recheck_sends_one_calculable_menu_and_only_a_time_index_on_the_board():
    from agents.collaboration import project_collaboration_context
    from agents.live_nutrition import _compact_context
    from core.schemas import BlackboardContext, LatestArtifact

    trace = _transfer("dynamic", MOVE, coupled=True)
    roles = {a.expert_id: LatestArtifact(
        expert_id=a.expert_id, artifact_id=a.artifact_id, artifact_version=a.artifact_version,
        structured_artifact=a.structured_artifact.model_copy(deep=True)) for a in trace.artifacts[:3]}
    menu = roles[FOOD].structured_artifact
    menu.planning_audit["changed_meals"][0]["after"]["private_extension"] = "not-for-the-prompt"
    roles[MOVE].structured_artifact.exercise_sessions[0].guide = {"internal": "not-for-the-prompt"}
    board = BlackboardContext(latest_artifacts=roles)
    before = board.model_dump_json()
    projected = project_collaboration_context(trace.profile, board, FOOD)
    prior = projected["latest_artifacts"][FOOD]
    assert prior["artifact_id"] == roles[FOOD].artifact_id and prior["artifact_version"] == 1
    old = prior["structured_artifact"]
    actual = _compact_context(menu, brief=True)
    assert "not-for-the-prompt" not in json.dumps(projected)
    assert "changed_meals" not in old["planning_audit"] and "components" not in json.dumps(old)
    assert len(json.dumps(old)) < len(menu.model_dump_json()) / 4
    assert len(old["daily_plans"]) == len(actual["plan"]) == 7
    for day, item in old["daily_plans"].items():
        for meal, full in zip(item["meals"], actual["plan"][day], strict=True):
            assert full["components"] and meal["start_time"] == full["start_time"]
            assert meal["meal_slot"] == full["slot"] and meal["end_time"] == full["end_time"]
    assert before == board.model_dump_json()
