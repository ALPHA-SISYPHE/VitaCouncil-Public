"""已授权联合排程的中途插话。模拟传输，使用真实服务端指针、条件生效顺序和冲突工具。"""
from copy import deepcopy

import pytest

from core import coordinator
from core.local_archive import decode_turn, encode_turn
from core.group_reply import ReplyTarget
from core.schemas import UserHealthProfile
from core.session import PendingCondition
from tests.test_coordinator import DAYS, FOOD, MOVE, RISK, Remote, _command, _fact, _payload, _receipt, _scope, _week, offline

FIRST = "请给我安排七天的三餐和散步，三餐都在食堂吃，每天上午走二十分钟。"
EXTRA = "周三 17:45 到 19:15 组会。晚饭要提前，饭后去会场得十分钟。请一起核对散步，其他天不改。"
SLOT = dict(day_of_week="Wed", start_time="17:45", end_time="19:15", label="组会", is_fixed=True)


def _joint(text):
    return _scope(text, FOOD, MOVE, ask_only=False, coupled=True)


def _change(raw, slot):
    return [_fact("change_scope", dict(domains=["calendar", "diet", "movement"], diet="review",
                                      disposition="adjust"), raw),
            _joint(raw), _fact("fixed_schedule", [slot], raw)]


class Interrupt(Remote):
    """插话到达时，由服务端解析真实原件。只替换模型回包。"""
    def __init__(self, *, when="movement", raw=FIRST, extra=EXTRA, slot=SLOT, days=DAYS):
        super().__init__()
        self.when, self.raw, self.extra, self.slot, self.days = when, raw, extra, slot, days
        self.facts = [_joint(raw)]
        self.incoming = _change(extra, slot)
        self.roles[FOOD] = [_week(raw), "餐单完成。"]
        self.replies = [_receipt("可以到餐单和日历中查看具体安排。", len(days)*3, len(days))] * 2
        self.inserted = self.revised = False
        self.target = {}
        self.srv = self.service()
        self.requests = []
        self.bad_revision = False

    def walk(self):
        return _command("commit_fitness_plan", scope="partial_week", knee_injury=False,
                        sessions=[dict(date=day, start_time="10:00", duration_min=20, exercise="散步")
                                  for day in self.days],
                        constraints=dict(scene="outdoor", equipment="none", intensity="low"))

    def complete(self, messages, *, timeout):
        system = messages[0]["content"]
        writer = "对照核对表进行交付" in system
        expert = any(m["content"].startswith("你可以直接自然回答") for m in messages)
        if expert:
            tools = {t["name"] for t in _payload(messages, "你可以直接自然回答")}
            brief = _payload(messages, "这次是团队协作")
            self.requests.append((brief, tools))
            if "commit_fitness_plan" in tools:
                self.roles[MOVE] = ["已核对" if any(m["content"].startswith("工具执行结果") for m in messages) else self.walk()]
        if not self.inserted and (self.when == "writer" and writer or self.when == "movement"
                                  and expert and "commit_fitness_plan" in tools):
            self.inserted = True
            sid, = self.srv.store.all_sessions()
            state = self.srv.store.get(sid)
            menu = next(a for a in state.artifacts if a.expert_id == FOOD)
            self.facts = self.incoming
            ref = ReplyTarget(session_id=sid, kind="expert", artifact_id=menu.artifact_id,
                              version=menu.artifact_version, **self.target)
            self.srv.update_condition(sid, self.extra, reply_to=ref)
        if expert and not self.revised and "apply_scoped_meal_revision" in tools and brief["revision"]:
            self.revised = True
            collision, = _payload(messages, "协作上下文")["active_conflicts"]
            sid, = self.srv.store.all_sessions()
            state = self.srv.store.get(sid)
            day, index = state.meal_collisions[collision["conflict_id"]].meal
            source = next(a for a in state.artifacts if a.expert_id == FOOD).structured_artifact
            m = source.daily_plans[day].meals[index]
            request = _command("apply_scoped_meal_revision", date=day, meal_index=index,
                               conflict_ids=[collision["conflict_id"]],
                               expected_start_time=m.start_time, expected_end_time=m.end_time,
                               new_start_time="16:55", new_end_time="17:25", reason="给会前步行留出时间")
            if self.bad_revision:
                request["arguments"]["date"] = self.days[1]
            self.roles[FOOD] = [request, "只提前这一餐，仍按原来的食材和份量。"]
        return super().complete(messages, timeout=timeout)

    def run(self):
        snapshot = self.srv.start_chat(UserHealthProfile(raw_text=self.raw))
        assert self.inserted
        return self.srv.store.get(snapshot.session_id)


@pytest.mark.parametrize("when", ["movement", "writer"])
def test_current_draft_can_continue_authorized_work_only_on_the_calendar_collision(when):
    client = Interrupt(when=when)
    s = client.run()
    assert s.status == "completed" and not s.progress.failed and not s.progress.degraded
    assert s.entry_profile.get("draft_schedule_adjustment") and not s.entry_profile.get("reference_read_only")
    first = s.artifacts[0]
    assert s.entry_profile["change_replies"]["0"]["artifact_id"] == first.artifact_id
    assert s.entry_profile["change_replies"]["0"]["state"] == "draft"
    assert s.entry_profile["group_received"]["0"]
    assert s.condition_changes[0].target_experts == [MOVE]
    assert s.profile.fixed_schedule[0].start_time == SLOT["start_time"]
    assert client.revised
    changed = []
    for day, old in first.structured_artifact.daily_plans.items():
        current = s.final_plan.meal_plan.daily_plans[day]
        for i, (before, after) in enumerate(zip(old.meals, current.meals, strict=True)):
            assert (after.foods, after.cost_rmb, after.meal_kcal) == (before.foods, before.cost_rmb, before.meal_kcal)
            if (before.start_time, before.end_time) != (after.start_time, after.end_time):
                changed.append((day, i, after.start_time, after.end_time))
    assert changed == [(DAYS[0], 2, "16:55", "17:25")]
    collision, = s.conflicts.values()
    assert collision.status == "RESOLVED" and collision.target_artifact_id == first.artifact_id
    assert collision.resolution_artifact_id == s.published_menu_id
    assert s.meal_collisions[collision.conflict_id].meal == (DAYS[0], 2)
    assert all(item.verification_status == "VERIFIED" for item in s.evidences
               if item.evidence_id in collision.evidence_ids)
    moves = [a for a in s.artifacts if a.expert_id == MOVE]
    actual = s.final_plan.exercise_and_schedule.exercise_sessions
    assert [(r.start_time, r.end_time, r.label) for r in actual] == [("10:00", "10:20", "散步")] * 7
    assert all(m.structured_artifact.exercise_sessions == moves[0].structured_artifact.exercise_sessions for m in moves)
    assert all(not m.token_usage.llm_calls for m in moves[1:])
    assert len(moves) == (3 if when == "writer" else 2)
    assert all("calculate_meal_or_plan" not in tools
               for b, tools in client.requests if "latest_user_change" in b)
    assert all(b["revision"] and b["reply_context"]["state"] == "draft"
               for b, tools in client.requests if "apply_scoped_meal_revision" in tools)
    if when == "writer":
        assert not any("commit_fitness_plan" in t for b, t in client.requests if "latest_user_change" in b)


def test_wrong_day_blocked_even_if_the_conflict_id_is_real():
    client = Interrupt()
    client.bad_revision = True
    s = client.run()
    assert client.revised
    collision, = s.conflicts.values()
    assert collision.status == "UNRESOLVED"
    assert all(not a.structured_artifact.planning_audit.get("changed_meals") for a in s.artifacts[1:]
               if a.expert_id == FOOD)
    assert all(m.start_time != "16:55" for d in s.final_plan.meal_plan.daily_plans.values() for m in d.meals)


def test_fixed_event_colliding_with_training_cannot_restore_the_previous_walk():
    when = dict(SLOT, start_time="09:55", end_time="10:35")
    text = "周三 09:55 到 10:35 组会。核对散步和吃饭的时间。"
    client = Interrupt(when="writer", slot=when, extra=text)
    s = client.run()
    assert s.entry_profile.get("draft_schedule_adjustment")
    movement = [r for r in s.artifacts if r.expert_id == MOVE]
    assert movement[0].structured_artifact.exercise_sessions
    assert not s.final_plan.exercise_and_schedule or not s.final_plan.exercise_and_schedule.exercise_sessions
    assert not any("commit_fitness_plan" in tools for b, tools in client.requests if "latest_user_change" in b)
    assert not client.revised


def test_non_conflicting_calendar_change_never_reopens_a_meal():
    client = Interrupt(when="writer", slot=dict(SLOT, start_time="14:15", end_time="16:00"),
                       extra="周三 14:15 到 16:00 组会。核对散步和吃饭的时间。")
    s = client.run()
    assert s.entry_profile.get("draft_schedule_adjustment")
    assert not s.conflicts and not client.revised
    assert s.published_menu_id == s.artifacts[0].artifact_id
    assert len(s.final_plan.exercise_and_schedule.exercise_sessions) == 7


@pytest.mark.parametrize("case", ["consult", "ask_only", "missing", "no_team", "cross_role", "meal", "replace"])
def test_disallowed_drafts_never_expose_write_tools(case):
    prefix = "@行动教练 " if case == "cross_role" else ""
    client = Interrupt(when="writer", extra=prefix + EXTRA)
    if case == "consult":
        client.incoming[0]["value"]["disposition"] = "consult"
    if case == "replace":
        client.incoming[0]["value"]["disposition"] = "replace"
    if case == "ask_only":
        client.incoming[1]["value"]["ask_only"] = True
    if case == "missing":
        del client.incoming[1]["value"]["ask_only"]
    if case == "no_team":
        client.incoming.pop(1)
    if case == "meal":
        client.target = dict(meal_date=DAYS[2], meal_slot="lunch")
    s = client.run()
    assert not client.revised and not s.entry_profile.get("draft_schedule_adjustment")
    assert s.entry_profile.get("reference_read_only") and s.entry_profile["team_scope"]["ask_only"]
    assert all(b["ask_only"] and not tools.intersection(
        {"commit_fitness_plan", "apply_scoped_meal_revision", "calculate_meal_or_plan"})
               for b, tools in client.requests if "latest_user_change" in b)


@pytest.fixture(scope="module")
def queued():
    from unittest.mock import patch
    original = coordinator.accept_change
    saved = []

    def capture(state, update, suggestion):
        # 记录采纳瞬间的服务器状态。后续只在反序列化副本上制造反例。
        pending, = state.pending_conditions
        saved.append((encode_turn(state), deepcopy(update), deepcopy(suggestion), pending.received_at))
        original(state, update, suggestion)

    with patch.object(coordinator, "accept_change", capture):
        Interrupt(when="writer").run()
    assert len(saved) == 1
    return saved[0]


def prior(queued):
    data, update, proposal, stamp = deepcopy(queued)
    s = decode_turn(data)
    s.pending_conditions = [PendingCondition(update=update, received_at=stamp)]
    return s, update, proposal


def test_reconstructed_queue_revalidates_current_evidence(queued):
    s, u, p = prior(queued)
    coordinator.accept_change(s, u, p)
    assert s.entry_profile["draft_schedule_adjustment"] and s.entry_profile["team_scope"]["ask_only"] is False
    coordinator.permitted_replans(s, set(), ["daily_budget_rmb", "fixed_schedule"], [])
    assert s.entry_profile["reference_read_only"] and not s.entry_profile.get("draft_schedule_adjustment")


@pytest.mark.parametrize("case", [
    "wrong_version", "mismatched_artifact", "someone_else", "other_expert", "superseded", "withdrawn", "old",
    "held", "missing_receipt", "missing_evidence", "unverified", "excluded", "failed", "degraded", "stale_movement",
    "safety_domain", "clinical", "red_flag", "paused", "blocked", "no_calendar", "bad_quote", "extra_fact",
    "no_prior_permission", "implicit_permission", "new_role", "authority_changed", "new_owner", "cancelled",
    "uncertain", "queued_later", "stopped", "wrong_primary_record", "missing_days", "no_diet", "pending_confirmation",
])
def test_interrupted_scope_does_not_depend_on_time_order_or_a_reference_alone(queued, case):
    s, u, p = prior(queued)
    first, walk = s.artifacts
    entry = s.entry_profile
    ref = u.reply_to
    if case == "wrong_version":
        ref["version"] += 1
    elif case == "mismatched_artifact":
        ref["artifact_id"] = walk.artifact_id
    elif case == "someone_else":
        ref["session_id"] = "another"
    elif case == "other_expert":
        ref["author"] = MOVE
    elif case == "superseded":
        s.artifacts.append(first.model_copy(update={"artifact_id": "new-menu", "artifact_version": 2,
                                                    "revised_from": first.artifact_id}))
    elif case == "withdrawn":
        s.invalidated_artifacts.add(first.artifact_id)
    elif case in ("old", "held"):
        ref["state"] = "historical" if case == "old" else "held"
    elif case == "missing_receipt":
        s.events.clear()
    elif case == "missing_evidence":
        s.artifact_support.pop(first.artifact_id)
    elif case == "unverified":
        first.structured_artifact.planning_audit["delivery_verified"] = False
    elif case == "excluded":
        s.quarantined_evidence.update(s.artifact_support[first.artifact_id])
    elif case in ("failed", "degraded"):
        getattr(s.progress, case).add(FOOD)
    elif case == "stale_movement":
        s.invalidated_artifacts.add(walk.artifact_id)
    elif case == "safety_domain":
        p.scope["domains"].append("safety")
    elif case == "clinical":
        entry["clinical_review"] = True
    elif case == "red_flag":
        s.immediate_alerts = ("需要核实",)
    elif case == "paused":
        s.self_immediate_alert = True
    elif case == "blocked":
        p.question = {"blocking": True}
    elif case == "no_calendar":
        p.scope["domains"] = ["diet", "movement"]
    elif case == "bad_quote":
        p.team["quote"] = FIRST
    elif case == "extra_fact":
        p["daily_budget_rmb"] = 20
    elif case == "no_prior_permission":
        s.profile_manager.team_scope["ask_only"] = entry["team_scope"]["ask_only"] = True
    elif case == "implicit_permission":
        for task in (s.profile_manager.team_scope, entry["team_scope"]):
            task.pop("ask_only", None)
    elif case == "new_role":
        entry["team_scope"]["roles"] = s.profile_manager.team_scope["roles"] = [FOOD]
    elif case == "authority_changed":
        p.team["roles"] = [MOVE]
    elif case == "new_owner":
        p.team["plan_change"] = {"owner": MOVE, "quote": EXTRA}
    elif case == "cancelled":
        entry["cancelled_by_change"] = True
    elif case == "uncertain":
        p.invalid_scope = True
    elif case == "queued_later":
        s.pending_conditions.append(s.pending_conditions[0])
    elif case == "stopped":
        s.status = "completed"
    elif case == "wrong_primary_record":
        s.profile_manager.team_scope["quote"] = "别人的授权"
    elif case == "missing_days":
        p["fixed_schedule"][0].date = "2030-01-02"
    elif case == "no_diet":
        p.scope["diet"] = "independent"
    elif case == "pending_confirmation":
        entry["schedule_review_pending"] = True
    coordinator.accept_change(s, u, p)
    assert not entry.get("draft_schedule_adjustment")
    assert not entry.get("team_scope") or entry["team_scope"].get("ask_only") is True


@pytest.fixture(scope="module")
def dispatches():
    from unittest.mock import patch
    real = coordinator.draft_schedule_handoff
    saved = {}

    def capture(state, target, latest, decision, brief):
        if target not in saved:
            saved[target] = (encode_turn(state), deepcopy(latest), deepcopy(decision), deepcopy(brief))
        return real(state, target, latest, decision, brief)

    with patch.object(coordinator, "draft_schedule_handoff", capture):
        Interrupt(when="writer").run()
    return saved


@pytest.mark.parametrize("event", [
    "valid", "stale_evidence", "unverified_menu", "wrong_day", "lost_context", "changed_energy",
    "changed_weight", "changed_exercise", "risk", "withdrawn_menu", "another_change", "unknown_scope",
])
def test_existing_activity_requires_an_independent_replay_before_handoff(dispatches, event):
    blob, latest, decision, brief = deepcopy(dispatches[MOVE])
    state = decode_turn(blob)
    meal, exercise = state.artifacts
    assert coordinator.draft_schedule_handoff(state, MOVE, latest, decision, brief)["meal_time_recheck"]
    plan = exercise.structured_artifact
    if event == "stale_evidence":
        state.quarantined_evidence.update(state.artifact_support[exercise.artifact_id])
    elif event == "unverified_menu":
        state.artifact_support.pop(meal.artifact_id)
    elif event == "withdrawn_menu":
        state.invalidated_artifacts.add(meal.artifact_id)
    elif event == "wrong_day":
        plan.exercise_sessions[0].date = "2030-01-02"
    elif event == "lost_context":
        latest.pop(FOOD)
    elif event == "changed_energy":
        plan.daily_totals[DAYS[0]].estimated_exercise_kcal_per_day = 850
    elif event == "changed_weight":
        state.profile.weight_kg = 81
    elif event == "changed_exercise":
        plan.exercise_sessions[0].label = "不存在的练习"
    elif event == "risk":
        state.entry_profile["requires_safety_review"] = True
    elif event == "another_change":
        state.condition_changes.append(state.condition_changes[0])
    elif event == "unknown_scope":
        plan.planning_audit.pop("constraints")
    result = coordinator.draft_schedule_handoff(state, MOVE, latest, decision, brief)
    if event == "valid":
        assert result["meal_time_recheck"] and not result["team_assignment"]["ask_only"]
    else:
        assert "meal_time_recheck" not in result
        assert result["team_assignment"]["ask_only"] and result["team_assignment"]["review_only"]


@pytest.mark.parametrize("event", ["no_collision", "other_date", "old_version", "locked", "unverified", "closed"])
def test_draft_menu_can_only_receive_the_newly_verified_collision(dispatches, event):
    from dataclasses import replace
    blob, latest, decision, brief = deepcopy(dispatches[FOOD])
    state = decode_turn(blob)
    assert not coordinator.draft_schedule_handoff(state, FOOD, latest, decision, brief)["team_assignment"]["ask_only"]
    cid, = decision.conflicts
    conflict = state.conflicts[cid]
    if event == "no_collision":
        state.meal_collisions.clear()
    elif event == "other_date":
        state.meal_collisions[cid] = replace(state.meal_collisions[cid], fixed_time=("Thu", "17:45", "19:15", None))
    elif event == "old_version":
        conflict.target_artifact_id = "old-menu"
    elif event == "locked":
        conflict.locked_meal = True
    elif event == "unverified":
        state.quarantined_evidence.update(conflict.evidence_ids)
    elif event == "closed":
        state.conflicts[cid] = conflict.model_copy(update={"status": "RESOLVED"})
    assert coordinator.draft_schedule_handoff(state, FOOD, latest, decision, brief)["team_assignment"]["ask_only"]
