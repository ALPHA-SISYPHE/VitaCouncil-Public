"""Reusing an earlier coach message requires a real, uninterrupted retention chain."""
from dataclasses import replace

import pytest

from core.coordinator import _reviewed_schedule
from core.group_reply import ReplyTarget, resolve_reply, model_reference
from core.group_thread import group_thread
from core.isolation import isolation_status
from core.local_archive import encode_turn, decode_turn
from core.schemas import UserHealthProfile
from tests.test_coordinator import FOOD, MOVE, RISK, Remote, _scope, _receipt, _trace, _week, offline
from tests.test_team_continuity import _walk
from tests.test_v31_referenced_activity_interval import DAY, QUESTION, CORRECT, REVIEW, SELECTED


def _start():
    client = Remote()
    service = client.service()
    text = "请排七天的餐单，周六上午快走。"
    client.facts = [_scope(text, FOOD, MOVE, coupled=True)]
    client.roles[FOOD] = [_week(text), "一周三餐已排好。"]
    client.roles[MOVE] = [_walk(DAY), "周六上午快走。"]
    client.replies = [_receipt("早餐后再快走，详细时间可在计划中查看。", 21, 1)]
    prior = _trace(service, service.start_chat(UserHealthProfile(raw_text=text)))
    coach = next(row for row in prior.artifacts if row.expert_id == MOVE)
    target = ReplyTarget(session_id=prior.session_id, kind="expert",
                         artifact_id=coach.artifact_id, version=coach.artifact_version)
    return client, service, target


def _ask(client, service, parent_id, target):
    client.facts = [_scope(QUESTION, MOVE, ask_only=True, delivery="expert")]
    client.roles[MOVE] = [dict(tool=REVIEW, arguments=dict(action="retain", quote=QUESTION, interval=SELECTED)), CORRECT]
    client.replies = [_receipt(CORRECT, 21, 1)] * 2
    client.seen.clear()
    turn = service.follow_up_chat(parent_id, QUESTION, reply_to=target)
    return service.store.get(turn.session_id)


def _resolve(service, turn, target):
    context = service._follow_up_context(turn, isolation_status(turn.conflicts, turn.evidences, turn.judgments))
    return resolve_reply(service.store, turn, target, prior=context)


def test_older_identical_action_through_explicit_retains_stays_read_only():
    client, service, target = _start()
    first = service.store.get(target.session_id)
    old = encode_turn(first)
    second = _ask(client, service, first.session_id, target)
    assert _resolve(service, second, target)["reviewed_unchanged"]
    for _ in range(2):
        state = _ask(client, service, second.session_id, target)
        ref = state.entry_profile["group_reply"]
        assert ref["session_id"] == first.session_id and ref["artifact_id"] == target.artifact_id
        assert ref["retained_as"]["session_id"] == second.session_id
        assert ref["reviewed_unchanged"] is True and ref["state"] == "published"
        assert not {"session_id","artifact_id","retained_as"} & model_reference(ref).keys()
        assert "retained_as" not in group_thread(state)["reply"]
        assert state.entry_profile["reference_read_only"] and not state.entry_profile.get("accepted")
        assert state.final_plan.summary_markdown == CORRECT and state.final_plan.reply_source == "expert"
        assert state.final_plan.exercise_and_schedule == first.final_plan.exercise_and_schedule
        assert state.final_plan.meal_plan == first.final_plan.meal_plan
        assert _reviewed_schedule(state, state.final_plan)["gaps"][0]["minutes"] == 120
        clone = decode_turn(encode_turn(state))
        assert group_thread(clone)["reply"] == group_thread(state)["reply"]
        second = state
    assert encode_turn(first) == old
    for field in ("artifact_id","session_id","version"):
        old_value = ref[field]
        ref[field] = 15 if field=="version" else "wrong"
        assert not _reviewed_schedule(state, state.final_plan)
        ref[field] = old_value
    ref["retained_as"]["artifact_id"] = "wrong"
    assert not _reviewed_schedule(state, state.final_plan)


@pytest.mark.parametrize("fault", [
    "profile", "redline", "pause", "interval", "identity", "origin", "archived", "retired",
    "replanned", "unverified", "readonly", "revised", "changed", "cancelled", "mixed", "ledger", "error",
])
def test_equal_titles_and_dates_do_not_restore_broken_retains(fault):
    client, service, target = _start()
    second = _ask(client, service, target.session_id, target)
    assert _resolve(service, second, target).get("reviewed_unchanged")
    activity = next(a for a in second.artifacts if a.expert_id == MOVE)
    audit = activity.structured_artifact.planning_audit
    if fault == "profile":
        second.profile.plan_days = 4
    elif fault == "redline":
        second.final_plan.risk_redlines.append("合成提醒。")
    elif fault == "pause":
        second.final_plan.exercise_stop = "暂停。"
    elif fault == "interval":
        second.published_activity_basis["activity"]["exercise_sessions"][0]["start_time"] = "06:05"
    elif fault == "identity":
        second.published_activity_basis["artifact_id"] = "unrelated"
    elif fault == "origin":
        second.follow_up = replace(second.follow_up, published_session_id="other")
    elif fault == "archived":
        second.follow_up = replace(second.follow_up, archived_window={"start":"2000-01-01"})
    elif fault == "retired":
        second.invalidated_artifacts.add(activity.artifact_id)
    elif fault == "replanned":
        audit["turn_outcome"] = "replanned"
    elif fault == "unverified":
        audit["verification_failed"] = True
    elif fault == "readonly":
        second.entry_profile.pop("reference_read_only", None)
    elif fault == "revised":
        activity.revised_from = "another"
    elif fault == "changed":
        audit["changed_dates"] = [DAY]
    elif fault == "cancelled":
        second.status = "failed"
    elif fault == "mixed":
        second.final_plan.meal_plan.daily_plans[DAY].meals[0].start_time = "06:05"
    elif fault == "ledger":
        second.published_activity_basis["constraints"] = {}
    elif fault == "error":
        second.progress.degraded.add(RISK)
    ref = _resolve(service, second, target)
    assert ref["state"] in {"held","historical"}
    assert not {"retained_as", "reviewed_unchanged", "excerpt"} & ref.keys()
