"""Team meal-time coordination must not require an exercise prescription."""

import socket

import pytest

from core.action_review import verify_action
from core.conflict_identity import identify_meal_collision
from core.conflict_review import menu_collisions
from core.model_client import ModelCallManager
from core.schemas import UserHealthProfile
from core.service import EngineService, InlineRunner
from tests.test_live_fitness import call
from tests.test_team_continuity import DAYS, FIRST, START, OfflineClient, _command, _payload, _trace, _week
from tests.test_v2_action_period import ACTION, COMMIT, FOOD, _context, _date, _fixed, _plan, _profile, _run


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("No network access in meal consultation tests")
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)


class ConsultClient(OfflineClient):
    """Keep the fitness response conversational even after a new fixed event."""

    def __init__(self, start_time, *, repair=True):
        super().__init__()
        self.facts = [dict(path="team_scope", value=[FOOD.value, ACTION.value], quote=FIRST, confidence=1)]
        self.nutrition = [_week(), "已核算餐单。"]
        self.start_time = start_time
        self.repair = repair
        self.changed = False
        self.repairs = []
        self.service = EngineService(
            model_manager=ModelCallManager(self, max_retries=0, extract_profile=True),
            runner=InlineRunner(), clock=lambda: START,
        )

    def complete(self, messages, *, timeout):
        if messages[0]["content"].startswith("只读用户原话"):
            return super().complete(messages, timeout=timeout)
        names = {item["name"] for item in _payload(messages, "你可以直接自然回答")}
        if "commit_fitness_plan" in names and not self.changed:
            self.changed = True
            sid, = self.service.store.all_sessions()
            text = f"周三 {self.start_time} 到 20:00 有课。"
            event = dict(day_of_week="Wed", start_time=self.start_time, end_time="20:00", label="有课", is_fixed=True)
            self.facts = [dict(path="fixed_schedule", value=[event], quote=text, confidence=1)]
            self.service.update_condition(sid, text)
        if "apply_scoped_meal_revision" in names and not self.repair:
            self.nutrition = ["已调整用餐时间。"]
        elif "apply_scoped_meal_revision" in names and not self.nutrition:
            conflict, = _payload(messages, "协作上下文")["active_conflicts"]
            self.repairs.append(conflict["conflict_id"])
            self.nutrition = [_command(
                "apply_scoped_meal_revision", date=DAYS[0], meal_index=2,
                conflict_ids=self.repairs.copy(), expected_start_time="18:30", expected_end_time="19:00",
                new_start_time="17:30", new_end_time="18:00", reason="避开固定课程",
            ), "已调整用餐时间。"]
        return super().complete(messages, timeout=timeout)


@pytest.mark.parametrize("start_time", ["18:00", "19:00"])
def test_team_updates_only_real_overlap_without_any_exercise_request(start_time):
    client = ConsultClient(start_time)
    trace = _trace(client.service, client.service.start_chat(UserHealthProfile(raw_text=FIRST)))
    assert client.changed and trace.profile.fixed_schedule[0].start_time == start_time
    actions = [item for item in trace.artifacts if item.expert_id == ACTION]
    assert actions and all(item.structured_artifact.planning_audit["reason"] == "consultation" for item in actions)
    assert all(not item.structured_artifact.exercise_sessions for item in actions)
    assert trace.final_plan.exercise_and_schedule is None
    menus = [item for item in trace.artifacts if item.expert_id == FOOD]
    assert len(menus) == (2 if start_time == "18:00" else 1)
    before = menus[0]
    if start_time == "18:00":
        conflict, = trace.conflicts
        assert any(d.action == "REVISE_ARTIFACT" and d.target_expert == FOOD for d in trace.dispatch_logs)
        assert conflict.code == "SCHEDULE_COLLISION" and conflict.status == "RESOLVED"
        assert conflict.raised_by == ACTION and conflict.target_expert == FOOD
        assert conflict.target_artifact_id == before.artifact_id
        assert conflict.resolution_artifact_id == menus[1].artifact_id and conflict.resolved_by == "engine"
        assert client.repairs == [conflict.conflict_id]
        evidence = {item.evidence_id: item for item in trace.evidences}
        location = identify_meal_collision(conflict, before, evidence, trace.profile)
        assert location is not None and location.meal == (DAYS[0], 2) and location.fixed_index == 0
        assert location in menu_collisions(before.structured_artifact, trace.profile)
        assert not menu_collisions(menus[1].structured_artifact, trace.profile)
    else:
        assert not trace.conflicts and not client.repairs
    final = trace.final_plan.meal_plan
    assert final and not menu_collisions(final, trace.profile)
    changed = []
    for day in DAYS:
        old = before.structured_artifact.daily_plans[day].meals
        new = final.daily_plans[day].meals
        assert len(old) == len(new) == 3
        for index, (left, right) in enumerate(zip(old, new)):
            assert (left.foods, left.cost_rmb, left.meal_kcal) == (right.foods, right.cost_rmb, right.meal_kcal)
            if (left.start_time, left.end_time) != (right.start_time, right.end_time):
                changed.append((day, index, right.start_time, right.end_time))
    assert changed == ([(DAYS[0], 2, "17:30", "18:00")] if start_time == "18:00" else [])


def test_a_text_only_reply_to_the_repair_request_cannot_resolve_or_release_a_collision():
    client = ConsultClient("18:00", repair=False)
    trace = _trace(client.service, client.service.start_chat(UserHealthProfile(raw_text=FIRST)))
    assert any(d.action == "REVISE_ARTIFACT" and d.target_expert == FOOD for d in trace.dispatch_logs)
    conflict, = trace.conflicts
    assert conflict.code == "SCHEDULE_COLLISION" and conflict.status == "UNRESOLVED"
    assert not conflict.resolution_artifact_id and not conflict.resolved_by
    assert trace.final_plan.meal_plan is None and trace.final_plan.exercise_and_schedule is None
    assert "已调整用餐时间" not in trace.final_plan.summary_markdown


def test_consultation_uses_real_dates_meal_indexes_and_only_schedule_conflicts():
    p = _profile(8, raw_text="核对餐时即可。", sleep_window="02:00-07:00", fixed_schedule=[
        _fixed(0, "07:25", "08:00", repeat=True), _fixed(7, "12:25", "13:00"),
        _fixed(-1, "23:00", "07:10", overnight=True),
    ])
    meals = [("07:00", "07:30"), ("12:00", "12:30"), ("18:00", "18:30")]
    ctx = _context(8, meals={0: meals, 7: meals})
    entry = ctx.latest_artifacts[FOOD]
    result, client, support = _run(p, ctx, "今天只讨论用餐。")
    assert len(client.messages) == 1 and not result.structured_artifact.exercise_sessions
    assert not verify_action(p, ctx, result, support)
    assert not result.uncertainties
    evidence = {item.evidence_id: item for item in result.evidences}
    assert all(row.code == "SCHEDULE_COLLISION" and row.status == "OPEN"
               and row.target_artifact_id == entry.artifact_id for row in result.conflicts)
    locations = [identify_meal_collision(row, entry, evidence, p) for row in result.conflicts]
    assert len(locations) == 4 and set(locations) == menu_collisions(entry.structured_artifact, p)
    assert {(loc.day, loc.meal_index, loc.fixed_index) for loc in locations} == {
        (_date(0), 0, 0), (_date(0), 0, 2), (_date(7), 0, 0), (_date(7), 1, 1),
    }
    conflict = result.conflicts[0]
    for missing in conflict.evidence_ids[:2]:
        assert identify_meal_collision(
            conflict, entry, {k: v for k, v in evidence.items() if k != missing}, p,
        ) is None


@pytest.mark.parametrize("case", ["absent", "empty", "skipped", "other_date", "external"])
def test_only_present_meal_times_in_the_window_are_checked(case):
    p = _profile(1, raw_text="核对我的用餐时间。", fixed_schedule=[_fixed(0, "07:00", "08:00")])
    ctx = _context(1, meals={} if case != "absent" else None)
    if case == "empty":
        ctx.latest_artifacts[FOOD].structured_artifact.daily_plans[_date(0)].meals.clear()
    elif case in ("skipped", "external"):
        ctx.latest_artifacts[FOOD].structured_artifact.daily_plans[_date(0)].meals[0].meal_kind = case
    elif case == "other_date":
        p.plan_start_date = _date(7)
        p.fixed_schedule = [_fixed(7, "07:00", "08:00")]
    result, _, _ = _run(p, ctx, "只核对餐时。")
    assert len(result.conflicts) == int(case == "external")
    assert not result.structured_artifact.exercise_sessions


@pytest.mark.parametrize("kind", ["skipped", "external", "catalog", None])
def test_committed_schedule_and_menu_review_agree_on_reserved_time(kind):
    p = _profile(1, fixed_schedule=[_fixed(0, "07:00", "08:00")])
    ctx = _context(1, meals={})
    menu = ctx.latest_artifacts[FOOD].structured_artifact
    breakfast = menu.daily_plans[_date(0)].meals[0]
    if kind:
        breakfast.meal_kind = kind
    result, _, _ = _run(p, ctx, call(COMMIT, _plan()), "已核对。")
    assert result.structured_artifact.exercise_sessions
    assert bool(menu_collisions(menu, p)) == (kind != "skipped")
    assert bool(result.conflicts) == (kind != "skipped")
    if kind == "skipped":
        assert any("留空餐位" in note for note in result.uncertainties)
    else:
        assert "餐单版本 v2" in result.conflicts[0].description
        assert "请营养师" in result.chat_message and "07:00" in result.chat_message
        assert "meals[" not in result.chat_message and "v2" not in result.chat_message


@pytest.mark.parametrize(("case", "reason"), [
    ("paused", "follow_up_paused"), ("urgent", "red_flag"), ("failure", "model_unavailable"),
    ("bad_request", "consultation"), ("missing_prior", "follow_up_unconfirmed"),
])
def test_non_consultation_branches_do_not_issue_new_meal_findings(case, reason):
    p = _profile(1, raw_text="核对餐食。", fixed_schedule=[_fixed(0, "07:00", "08:00")])
    ctx = _context(1, meals={})
    assert menu_collisions(ctx.latest_artifacts[FOOD].structured_artifact, p)
    responses = ["本轮只答疑。"]
    if case == "paused":
        ctx.memory_hints["previous_published_turn"] = {"exercise_reassessment_required": True}
    elif case == "urgent":
        p.raw_text = "我现在胸痛。"
        responses.insert(0, call("check_exercise_red_flags", dict(
            ongoing=True, findings=[dict(symptom="chest_pain", subject="self", status="current", quote="胸痛")],
        )))
    elif case == "failure":
        responses = [RuntimeError("synthetic")]
    elif case == "bad_request":
        responses.insert(0, call("commit_fitness_plan", {}))
    else:
        ctx.memory_hints["previous_published_turn"] = {"activity": [{"label": "未经复核"}]}
    result, client, support = _run(p, ctx, *responses)
    assert result.structured_artifact.planning_audit["reason"] == reason
    assert not result.conflicts and not result.structured_artifact.exercise_sessions
    if case == "urgent":
        assert verify_action(p, ctx, result, support)
    if case == "paused":
        assert not client.messages
