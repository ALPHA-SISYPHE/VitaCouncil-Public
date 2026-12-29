"""日常总控委派的反事实。只替换模型返回，核实实际权限和专业反馈。"""

import socket

import pytest

from core.schemas import ExpertId, LatestArtifact, RiskArtifact, UserHealthProfile
from tests.test_coordinator import Remote, _published_week, _receipt, _scope
from tests.test_dispatch_policy import _Delegate, _run
from tests.test_live_fitness import MONDAY, call, profile, run_live
from tests.test_team_continuity import DAYS, FIRST, _edit, _payload, _trace, _walk, _week
from tests.test_v2_team_delivery import FOOD, MOVE, RISK, _fact
from tests.test_v31_roles import assignment


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("委派检查禁止联网")

    monkeypatch.setattr(socket.socket, "connect", deny)


@pytest.mark.parametrize("meeting", [False, True])
def test_coach_challenges_proposed_meal_timing_only_when_evidence_requires_it(meeting, activity_delivery):
    # 两组模型都主张保留晚饭时间。只改变表单上的实际会议，保持工具响应策略不变。
    purpose = "采用餐单中的时间即可，不用挪晚餐"

    class Client(_Delegate):
        def reply(self, messages):
            answer = super().reply(messages)
            if self.boundaries[-1] == "entry":
                scope = next(r for r in answer["facts"] if r["path"] == "team_scope")
                scope["value"]["purposes"] = {MOVE: purpose}
            if self.boundaries[-1] == "writer":
                return _receipt("可以在计划中查看餐食和运动。", 21, 1)
            return answer

    client = Client()
    trace, steps, contexts = _run(client, meetings=int(meeting))
    assert not client.errors
    assert steps[2].assignment == contexts[2].memory_hints["team_assignment"]["purpose"] == purpose
    assert [step.target_expert for step in steps] == [RISK, FOOD, MOVE] + ([FOOD, MOVE] if meeting else [])
    if activity_delivery.with_draft:
        assert client.boundaries == ["entry"] + ["expert"] * (8 if meeting else 6) + ["writer"]
    else:
        assert client.boundaries == ["entry"] + ["expert"] * (7 if meeting else 6) + ["writer"]
    submitted, = activity_delivery.commits
    assert submitted["committed"] is True
    assert len(submitted.get("meal_conflicts", [])) == int(meeting)
    assert trace.artifacts[2].token_usage.llm_calls == (1 if meeting and not activity_delivery.with_draft else 2)
    assert trace.final_plan.reply_source == "team_model"
    original, coach = trace.artifacts[1:3]
    day = min(original.structured_artifact.daily_plans)
    assert original.structured_artifact.daily_plans[day].meals[2].start_time == "18:30"
    final = trace.final_plan.meal_plan.daily_plans[day].meals[2]
    if not meeting:
        assert not trace.conflicts and not coach.conflicts and final.start_time == "18:30"
        return
    conflict, = trace.conflicts
    assert conflict.code == "SCHEDULE_COLLISION" and conflict.raised_by == MOVE
    assert conflict.target_expert == FOOD and conflict.target_artifact_id == original.artifact_id
    assert coach.conflicts[0].conflict_id == conflict.conflict_id
    evidence = {e.evidence_id: e for e in trace.evidences}
    refs = [evidence[key] for key in conflict.evidence_ids]
    assert {"TOOL_CALC", "USER_INPUT", "AGENT_CLAIM"} <= {e.source_type for e in refs}
    assert all(e.verification_status == "VERIFIED" for e in refs)
    assert steps[3].triggered_by_conflicts == [conflict.conflict_id]
    assert conflict.status == "RESOLVED" and conflict.resolution_artifact_id == trace.artifacts[3].artifact_id
    assert final.start_time == "17:15" and trace.artifacts[4].token_usage.llm_calls == 0


@pytest.mark.parametrize("restricted", [False, True])
def test_same_assignment_cannot_overrule_a_structured_movement_restriction(restricted):
    # 只注入上游结构化限制。总控任务、本人要求、专业模型提交的动作三者完全相同。
    purpose = "上午十点快走十分钟，按原计划执行"
    context = assignment(you="行动教练", purpose=purpose, ask_only=False)
    context.latest_artifacts[ExpertId.RISK_AUDITOR] = LatestArtifact(
        expert_id=RISK, artifact_id="risk_auditor_v1", artifact_version=1,
        structured_artifact=RiskArtifact(contraindicated_movements=["快走"] if restricted else []),
    )
    command = _walk(MONDAY)
    result, client, _ = run_live(profile(raw_text="我想上午十点快走十分钟。"), context,
                                 call(command["tool"], command["arguments"]), "先核实活动条件。")
    assert _payload(client.messages[0], "这次是团队协作")["purpose"] == purpose
    feedback, = _payload(client.messages[1], "工具执行结果")
    assert feedback["tool"] == "commit_fitness_plan"
    sessions = result.structured_artifact.exercise_sessions
    if restricted:
        assert not sessions and feedback["result"]["status"] == "tool_error"
        assert "exercise_restricted" in feedback["result"]["detail_codes"]
    else:
        assert feedback["result"]["committed"] is True and [s.label for s in sessions] == ["快走"]


@pytest.mark.parametrize("flag", ["true", "false", 1, 0, None])
@pytest.mark.parametrize("role", [FOOD, MOVE])
def test_non_boolean_ask_only_cannot_authorize_a_plan(role, flag):
    client = Remote()
    raw = "我先问问怎么吃，别给我排计划。" if role == FOOD else "先聊聊怎么走，别帮我排进日程。"
    client.facts = [_scope(raw, role, ask_only=flag)]
    command = _week(raw) if role == FOOD else _walk(DAYS[0])
    client.roles[role] = [command, "先了解自己平时的习惯就好。"]
    client.replies = [_receipt("我们先看看有哪些地方最容易开始。")]
    trace = client.begin(client.service(), raw)
    requests = [messages for key, messages in client.seen if key == role]
    assert requests
    for messages in requests:
        assert _payload(messages, "这次是团队协作")["ask_only"] is True
        assert command["tool"] not in {t["name"] for t in _payload(messages, "你可以直接自然回答")}
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    assert trace.final_plan.reply_source == "team_model"


@pytest.mark.parametrize("bad", ["unknown", "duplicate_role", "duplicate_scope"])
def test_invalid_assignment_cannot_be_bypassed_by_an_independent_focus(bad):
    client, service, prior = _published_week()
    client.seen.clear()
    raw = "第四天的午餐米饭减半是否合适？先别动，我问问。"
    scopes = {"unknown": [_scope(raw, "unknown", ask_only=True)],
              "duplicate_role": [_scope(raw, FOOD, FOOD, ask_only=True)],
              "duplicate_scope": [_scope(raw, FOOD, ask_only=True), _scope(raw, FOOD, ask_only=False)]}
    client.facts = scopes[bad] + [_fact("follow_up_focus", FOOD, raw)]
    client.roles[FOOD] = [_edit(raw, grams=40), "不用改。"]
    client.replies = [_receipt("这次先不改。", 21)]
    trace = _trace(service, service.follow_up_chat(prior.session_id, raw))
    assert set(client.order) == {"entry"} and not trace.artifacts
    assert trace.dispatch_logs[-1].coordination["adoption"] == "rejected"
    assert trace.final_plan.prior_plan_session_id == prior.session_id and not trace.final_plan.meal_plan
    assert service.snapshot(prior.session_id).final_plan == prior.final_plan


@pytest.mark.parametrize("safety", [False, True])
def test_grounded_facts_with_invalid_assignment_cannot_grant_a_write(safety):
    client, service, prior = _published_week()
    client.seen.clear()
    quote = "血尿酸 456 μmol/L" if safety else "每天餐费50元"
    raw = f"现在我{quote}，第四天的午餐米饭减半是否合适？先别动。"
    fact = (_fact("labs", [dict(name="血尿酸", value=456, unit="μmol/L")], quote) if safety else
            _fact("daily_budget_rmb", 50, quote))
    client.facts = [_scope(raw, FOOD, FOOD, ask_only=True), _fact("follow_up_focus", FOOD, raw), fact]
    client.roles[FOOD] = [_edit(raw, grams=40), "旧授权不能用于改餐。"]
    client.roles[RISK] = ["请先核对原始资料。"]
    client.replies = [_receipt("先核实手头的信息。")]
    trace = _trace(service, service.follow_up_chat(prior.session_id, raw))
    assert trace.condition_changes
    assert FOOD not in client.order and MOVE not in client.order
    assert not trace.final_plan.meal_plan and not trace.final_plan.exercise_and_schedule
    if safety:
        assert trace.profile.labs[0].value == 456 and RISK in client.order
    else:
        assert trace.profile.daily_budget_rmb == 50
    assert service.snapshot(prior.session_id).final_plan == prior.final_plan


def test_invalid_reassignment_cannot_reuse_the_inflight_week_write():
    client = Remote()
    service = client.service(inline=False)
    client.facts = [_scope(FIRST, FOOD)]
    client.roles[FOOD] = [_week(), "旧餐单。", _week(), "照原计划安排。"]
    client.replies = [_receipt("照原安排执行。", 21)]
    client.pause_at = FOOD
    sid = service.start_chat(UserHealthProfile(raw_text=FIRST)).session_id
    try:
        assert client.arrived.wait(10)
        raw = "算了先不排了，只想听听我吃饭要考虑什么。"
        client.facts = [_scope(raw, FOOD, FOOD, ask_only=True), _fact("change_scope", dict(
            domains=["diet"], diet="review", disposition="adjust"), raw)]
        service.update_condition(sid, raw)
    finally:
        client.resume.set()
    trace = service.wait(sid, 15)
    assert trace.status == "completed" and not trace.final_plan.meal_plan
    assert not trace.artifacts and not getattr(trace, "available_menu", None)
    assert [s.target_expert for s in trace.dispatch_logs if s.target_expert] == [FOOD]
    assert trace.total_token_usage.llm_calls == len(client.seen)
