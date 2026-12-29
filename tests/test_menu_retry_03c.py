"""失败改期只允许从确已发布的原件重新核对。所有会话和插话均由离线夹具产生。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace

import pytest

from core.group_reply import ReplyTarget
from core.isolation import isolation_status
from core.local_archive import decode_turn, encode_turn
from core.menu_redating import previous_after_hold
from core.schemas import FinalHealthPlan
from tests.test_menu_redating_03c import (
    EDIT, FOOD, NEW, OLD, TARGET, _change, _fact, _offline, _receipt, _release, _scope, _trace,
)


_SHIFT = dict(start_quote="12月31日和1月1日", meal=dict(day=2, slot="lunch", old="牛肉", new="鸡蛋"))
_READ = "先不改日期了，请按我刚说的条件核对原表每天的费用。"
_BUDGET = "每天预算改成45元。"


def _isolation(parent):
    return isolation_status(parent.conflicts, parent.evidences, parent.judgments)


def _prepare(team, text=EDIT, *, shift=_SHIFT, food="egg", extra=()):
    client, _, first, prior = team
    attrs = {} if shift is None else dict(reschedule=deepcopy(shift))
    client.facts = [_scope(text, FOOD, ask_only=text == _READ, **attrs), *extra]
    client.roles[FOOD] = ["已核对原表。"]
    if text != _READ:
        op = _change(prior.meal_basis, (OLD[1], "lunch"), food, text)
        op["arguments"]["date"] = TARGET[0]
        client.roles[FOOD] = [op, "已核对第二天午餐。"]
    client.replies = [_receipt("本轮已核对。", meals=6)] * 2
    return ReplyTarget(kind="expert", session_id=first.session_id,
                       artifact_id=prior.meal_basis["artifact_id"], version=prior.meal_basis["artifact_version"])


def _follow(team, parent, text=EDIT, **kwargs):
    service = team[1]
    ref = _prepare(team, text, **kwargs)
    return _trace(service, service.follow_up_chat(parent.session_id, text, reply_to=ref))


@pytest.mark.parametrize("shift", [
    None, {}, {"new_date": NEW[0]}, {"start_quote": "不在原话"},
    dict(_SHIFT, meal=dict(_SHIFT["meal"], day=1)),
    dict(_SHIFT, meal=dict(_SHIFT["meal"], slot="dinner")),
    dict(_SHIFT, meal=dict(_SHIFT["meal"], new="海鲜")),
])
def test_unconfirmed_proposal_does_not_block_read_or_exact_retry(shift):
    team = _release()
    _, service, first, prior = team
    held = _follow(team, first, shift=shift)
    failed = service.store.get(held.session_id)
    assert failed.entry_profile["calendar_hold"] and failed.entry_profile["pending_fields"] == ["plan_window"]
    assert not failed.entry_profile.get("redated_menu") and not held.final_plan.meal_plan
    assert not failed.published_menu_id and not failed.artifacts
    frozen = encode_turn(failed)
    restored = decode_turn(frozen)
    previous = previous_after_hold(restored, _isolation(restored))
    assert previous == prior and previous is not prior
    previous.meal_basis["meals"].clear()
    assert restored.follow_up == prior

    read = _follow(team, held, _READ, shift=None)
    child = service.store.get(read.session_id)
    assert child.follow_up.meal_basis == prior.meal_basis
    assert child.follow_up.parent_session_id == held.session_id
    assert child.follow_up.published_session_id == first.session_id
    assert not child.entry_profile.get("pending_fields")
    assert read.profile.plan_start_date == OLD[0] and read.final_plan.meal_plan == first.final_plan.meal_plan
    retry = _follow(team, held)
    assert tuple(retry.final_plan.meal_plan.daily_plans) == NEW
    result = next(a for a in retry.artifacts if a.expert_id == FOOD)
    audit = result.structured_artifact.planning_audit
    assert audit["based_on"]["session_id"] == first.session_id and audit["changed_dates"] == [NEW[1]]
    assert encode_turn(failed) == frozen and service.get_trace(first.session_id) == first


def test_new_budget_recorded_before_proposal_rejection_still_governs_recheck():
    team = _release()
    _, service, first, prior = team
    held = _follow(team, first, EDIT + _BUDGET, shift=None, extra=[_fact("daily_budget_rmb", 45, _BUDGET)])
    assert held.profile.daily_budget_rmb == 45 and not held.final_plan.meal_plan
    child = _follow(team, held, _READ, shift=None)
    assert child.profile.daily_budget_rmb == 45
    assert service.store.get(child.session_id).follow_up.meal_basis == prior.meal_basis
    result = next(a for a in child.artifacts if a.expert_id == FOOD)
    audit = result.structured_artifact.planning_audit
    assert audit["previous_budget_rmb"] == 60 and audit["daily_budget_rmb"] == 45
    assert not audit["changed_meals"] and all(row["daily_budget_rmb"] == 45 for row in audit["daily_costs"])


def _interrupt(text, patch):
    team = _release()
    client, service, first, _ = team
    _prepare(team, food="chicken")  # 与获授权的新食材不一致，必须拒收。
    client.pause_at = FOOD
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(service.follow_up_chat, first.session_id, EDIT)
        try:
            assert client.arrived.wait(10)
            sid, = [key for key in service.store.all_sessions() if key != first.session_id]
            assert service.store.get(sid).entry_profile.get("redated_menu")
            client.facts = [_scope(text, FOOD, ask_only=False),
                            _fact("change_scope", dict(disposition="adjust", domains=["diet"], diet="review"), text)]
            if text == _BUDGET:
                client.facts.append(_fact("daily_budget_rmb", 45, text))
            service.update_condition(sid, text, structured_patch=patch)
        finally:
            client.resume.set()
        held = _trace(service, future.result(timeout=10))
    parent = service.store.get(held.session_id)
    assert parent.entry_profile["calendar_hold"] and not parent.entry_profile.get("redating_rolled_back")
    assert parent.follow_up.meal_basis["redated_from"]["start_date"] == OLD[0]
    assert not parent.published_menu_id and not held.final_plan.meal_plan and held.condition_changes
    return team, parent


@pytest.mark.parametrize("patch", [None, {"daily_budget_rmb": 45}])
def test_interrupted_rejected_shift_recovers_old_release_and_preserves_new_budget(patch):
    team, parent = _interrupt(_BUDGET, patch)
    _, service, first, prior = team
    frozen = encode_turn(parent)
    saved = decode_turn(frozen)
    assert saved.profile.plan_start_date == NEW[0] and saved.profile.daily_budget_rmb == 45
    assert previous_after_hold(saved, _isolation(saved)) == prior
    read = _follow(team, parent, _READ, shift=None)
    child = service.store.get(read.session_id)
    assert child.follow_up.meal_basis == prior.meal_basis
    assert child.follow_up.published_session_id == first.session_id and child.follow_up.parent_session_id == parent.session_id
    assert read.profile.plan_start_date == OLD[0] and read.profile.daily_budget_rmb == 45
    assert read.profile.constraints == saved.profile.constraints
    assert any(msg["role"] == "user" and msg["content"] == _BUDGET for msg in child.follow_up.history)
    assert tuple(read.final_plan.meal_plan.daily_plans) == OLD
    assert not any(a["food_id"] == "chicken" for a in child.follow_up.meal_basis["meals"][-2]["components"])
    assert encode_turn(parent) == frozen


def test_new_food_restriction_cannot_be_overwritten_by_the_rejected_proposal():
    restrictions = ["我不能吃牛肉"]
    team, parent = _interrupt("我不能吃牛肉。", dict(dietary_preferences=restrictions))
    _, service, _, _ = team
    saved = decode_turn(encode_turn(parent))
    assert previous_after_hold(saved, _isolation(saved)) is None
    read = _follow(team, parent, _READ, shift=None)
    child = service.store.get(read.session_id)
    assert read.profile.dietary_preferences == restrictions and not read.final_plan.meal_plan
    assert child.follow_up.meal_basis is None and not child.follow_up.published.get("meals")
    assert child.entry_profile["group_reply"]["state"] == "historical"
    assert child.entry_profile["pending_fields"] == ["plan_window"]


@pytest.fixture(scope="module")
def interrupted():
    team, parent = _interrupt(_BUDGET, dict(daily_budget_rmb=45))
    return team[1], encode_turn(parent)


@pytest.mark.parametrize("invalid", [
    "version", "display", "meal", "source", "pointer", "dates", "period", "scope", "signature", "provenance",
    "untracked_budget", "wrong_amount", "missing_budget", "cleared_budget", "other_field", "unverified_text",
    "unsafe", "hold", "pending", "cancel", "archived", "mixed", "other_owner", "unknown_reference", "notes",
    "ready", "isolation", "running", "used", "already_published", "wrong_role",
])
def test_recovery_is_atomic_and_never_uses_pending_candidate_or_unverified_budget(interrupted, invalid):
    service, raw = interrupted
    parent = decode_turn(raw)
    entry, prior, change = parent.entry_profile, parent.follow_up, parent.condition_changes[0]
    basis = prior.meal_basis
    isolated = _isolation(parent)
    if invalid == "version":
        basis["artifact_version"] += 1
    elif invalid == "display":
        prior.published["meals"][OLD[1]][1]["meal_kcal"] += 1
    elif invalid == "meal":
        basis["meals"][4]["components"][0]["grams"] += 5
    elif invalid == "source":
        basis["session_id"] = "wrong"
    elif invalid == "pointer":
        entry["redated_menu"]["previous_start"] = NEW[0]
    elif invalid == "dates":
        basis["redated_from"]["start_date"] = "2026-12-29"
    elif invalid == "period":
        basis["period_days"] = 3
    elif invalid == "scope":
        entry["team_scope"]["safety"] = "unknown"
    elif invalid == "signature":
        basis.pop("prior_consultation_origin")
    elif invalid == "provenance":
        basis["constraint_facts"][0]["source_session_id"] = "unrelated"
    elif invalid == "untracked_budget":
        parent.condition_changes.clear()
    elif invalid == "wrong_amount":
        change.structured_patch.daily_budget_rmb = 99
    elif invalid == "missing_budget":
        change.before_profile.daily_budget_rmb = None
    elif invalid == "cleared_budget":
        change.structured_patch.daily_budget_rmb = None
    elif invalid == "other_field":
        change.after_profile.constraints = ["其他要求"]
    elif invalid == "unverified_text":
        change.structured_patch = None
        change.new_condition_text = "假设预算改成45元，牛肉换鸡蛋会怎样？"
    elif invalid == "unsafe":
        parent.immediate_alerts = ("需要核实",)
    elif invalid == "hold":
        entry["hold_activity"] = True
    elif invalid == "pending":
        entry["pending_fields"].append("labs")
    elif invalid == "cancel":
        entry["cancelled_by_change"] = True
    elif invalid == "archived":
        parent.follow_up = replace(prior, archived_window=OLD[0])
    elif invalid == "mixed":
        prior.published["activity"] = [{"date": OLD[0]}]
    elif invalid == "other_owner":
        parent.profile.user_id = "someone-else"
    elif invalid == "unknown_reference":
        entry["group_reply"] = {"kind": "expert", "state": "historical"}
    elif invalid == "notes":
        parent.final_plan.quarantine_notes = ["等待复核"]
    elif invalid == "ready":
        parent.final_plan = FinalHealthPlan(summary_markdown="已核对。", meal_plan=parent.artifacts[0].structured_artifact)
    elif invalid == "isolation":
        isolated = replace(isolated, missing=frozenset({"pending"}))
    elif invalid == "running":
        parent.status = "running"
    elif invalid == "used":
        parent.clarification_used = True
    elif invalid == "already_published":
        parent.published_menu_id = parent.artifacts[0].artifact_id
    elif invalid == "wrong_role":
        entry["group_reply"] = {"kind": "expert", "state": "published", "author": "fitness_schedule"}
    frozen = encode_turn(parent)
    assert previous_after_hold(parent, isolated) is None
    assert encode_turn(parent) == frozen
    # 正式发布分支独立处理。其余任何默认分支都不应取走失败投影。
    if invalid != "ready":
        context = service._follow_up_context(parent, isolated)
        assert context.meal_basis is None and not context.published.get("meals")


@pytest.mark.parametrize("case", ["missing", "no_plan", "intake", "skipped_edit", "budget", "rolled_back"])
def test_default_service_branches_cannot_recover_without_a_verified_origin(interrupted, case):
    service, raw = interrupted
    parent = decode_turn(raw)
    parent.follow_up.meal_basis.pop("prior_consultation_origin")
    parent.condition_changes.clear()
    if case == "no_plan":
        parent.final_plan = None
    elif case == "intake":
        parent.artifacts.clear()
        parent.entry_profile["intake_failed"] = True
    elif case == "skipped_edit":
        parent.clarification_skipped = parent.entry_profile["confirm_edit"] = True
    elif case == "budget":
        parent.artifacts[0].structured_artifact.planning_audit["budget_passed"] = False
    elif case == "rolled_back":
        parent.entry_profile["redating_rolled_back"] = True
    elif case == "missing":
        parent.follow_up.meal_basis.pop("redated_from")
    isolated = _isolation(parent)
    assert previous_after_hold(parent, isolated) is None
    assert service._follow_up_context(parent, isolated).meal_basis is None


@pytest.mark.parametrize("text", [
    "我还得避开牛肉。", "每天预算改成45元，我还不能吃牛肉。", "每天预算改成45元。早餐要早一点。",
    "每天预算改成50元。", "每天预算改成45元？", "如果预算改成45元呢？", "先别改成每天预算45元。",
    "是室友每天预算改成45元。", "每周预算改成45元。", "午餐预算改成45元。", "我只问问，不要改动。",
])
def test_budget_boundary_structured_amount_alone_cannot_hide_ordinary_interruption(text):
    team, parent = _interrupt(text, {"daily_budget_rmb": 45})
    service = team[1]
    saved = decode_turn(encode_turn(parent))
    isolated = _isolation(saved)
    assert saved.profile.daily_budget_rmb == 45  # 只判断可否继承，不能撤回已写入的补丁。
    assert saved.condition_changes[0].new_condition_text == text
    assert previous_after_hold(saved, isolated) is None
    context = service._follow_up_context(saved, isolated)
    assert context.meal_basis is None and not context.published.get("meals")
    assert any(msg["role"] == "user" and msg["content"] == text for msg in context.history)


@pytest.mark.parametrize("text,amount,patch", [
    ("餐费降到 35.50 元！", 35.5, True), ("每天的饮食预算上限不超过人民币 43 元。", 43, True),
    ("每天预算改成45元。", 45, False), ("每日预算为45元。", 45, True),
    ("每天预算改成0元。", 0, True),
])
def test_budget_boundary_pure_interruptions_recover_only_the_original_basis(text, amount, patch):
    team, parent = _interrupt(text, {"daily_budget_rmb": amount} if patch else None)
    original = team[-1]
    saved = decode_turn(encode_turn(parent))
    frozen = encode_turn(saved)
    assert saved.profile.daily_budget_rmb == amount
    assert previous_after_hold(saved, _isolation(saved)) == original
    assert encode_turn(saved) == frozen


@pytest.mark.parametrize("problem", [
    None, "quote", "amount", "assistant", "status", "fields", "missing", "duplicate", "changed_prefix", "short",
])
def test_budget_boundary_initial_joint_request_requires_verified_current_user_evidence(problem):
    team = _release()
    _, service, first, prior = team
    text = EDIT + _BUDGET
    held = _follow(team, first, text, shift=None, extra=[_fact("daily_budget_rmb", 45, _BUDGET)])
    saved = decode_turn(encode_turn(service.store.get(held.session_id)))
    ev, = [e for e in saved.evidences if e.evidence_id == "ev_entry_profile_daily_budget_rmb"]
    if problem == "quote":
        ev.snippet = "每天预算改成35元。"
    elif problem == "amount":
        saved.profile.daily_budget_rmb = 35
        saved.condition_changes[0].after_profile.daily_budget_rmb = 35
        saved.condition_changes[0].structured_patch.daily_budget_rmb = 35
    elif problem == "assistant":
        ev.source_ref = "assistant.chat_message"
    elif problem == "status":
        ev.verification_status = "PENDING"
    elif problem == "fields":
        saved.entry_profile["accepted"].clear()
    elif problem == "missing":
        saved.evidences.remove(ev)
    elif problem == "duplicate":
        saved.evidences.append(ev.model_copy(deep=True))
    elif problem == "changed_prefix":
        original = EDIT + "假设" + _BUDGET
        change = saved.condition_changes[0]
        saved.profile.raw_text = change.new_condition_text = original
        change.before_profile.raw_text = change.after_profile.raw_text = original
    elif problem == "short":
        ev.snippet = "45元"
    frozen = encode_turn(saved)
    assert previous_after_hold(saved, _isolation(saved)) == (None if problem else prior)
    assert encode_turn(saved) == frozen


@pytest.mark.parametrize("problem", [None, "missing_link", "extra_note", "deferred", "other_field"])
def test_budget_boundary_all_changed_amounts_must_form_an_unbroken_chain(interrupted, problem):
    _, raw = interrupted
    parent = decode_turn(raw)
    base = parent.condition_changes[0]
    following = base.model_copy(deep=True)
    following.before_profile = base.after_profile.model_copy(deep=True)
    following.new_condition_text = "餐费改为38元。"
    following.structured_patch.daily_budget_rmb = 38
    following.after_profile.daily_budget_rmb = parent.profile.daily_budget_rmb = 38
    parent.condition_changes.append(following)
    parent.entry_profile["group_received"]["1"] = parent.entry_profile["group_received"]["0"]
    if problem == "missing_link":
        following.before_profile.daily_budget_rmb = 50
    elif problem == "extra_note":
        following.after_profile.constraints = parent.profile.constraints = ["我不能吃牛肉"]
    elif problem == "deferred":
        following.new_condition_text = "餐费改为38元。暂时先不生效。"
    elif problem == "other_field":
        following.structured_patch = type(following.structured_patch).model_validate({
            "daily_budget_rmb": 38, "goals": []})
    result = previous_after_hold(parent, _isolation(parent))
    if problem is None:
        assert result.meal_basis["start_date"] == OLD[0] and result.meal_basis["daily_budget_rmb"] == 60
        assert parent.profile.daily_budget_rmb == 38
    else:
        assert result is None


@pytest.mark.parametrize("channel", ["entry", "spoken", "patch", "two_interruptions", "missing", "ambiguous"])
def test_source_channel_budget_cannot_be_reclassified_after_reload(channel):
    if channel == "entry":
        team = _release()
        held = _follow(team, team[2], _BUDGET + EDIT, shift=None, extra=[_fact("daily_budget_rmb", 45, _BUDGET)])
        state = team[1].store.get(held.session_id)
        assert state.profile.daily_budget_rmb == 45 and state.condition_changes
    else:
        team, state = _interrupt(_BUDGET, None if channel == "spoken" else {"daily_budget_rmb": 45})
    parent = decode_turn(encode_turn(state))
    if channel == "missing":
        parent.entry_profile.pop("group_received")
    elif channel == "ambiguous":
        parent.entry_profile["group_received"]["0"] = ""
    elif channel == "two_interruptions":
        change = parent.condition_changes[0]
        second = change.model_copy(deep=True)
        second.new_condition_text = "每天预算设为42元。"
        second.before_profile = change.after_profile.model_copy(deep=True)
        second.structured_patch.daily_budget_rmb = 42
        second.after_profile.daily_budget_rmb = parent.profile.daily_budget_rmb = 42
        parent.condition_changes.append(second)
        assert previous_after_hold(parent, _isolation(parent)) is None
        parent.entry_profile["group_received"]["1"] = parent.entry_profile["group_received"]["0"]
    expected = None if channel in ("missing", "ambiguous") else team[-1]
    assert previous_after_hold(parent, _isolation(parent)) == expected


@pytest.mark.parametrize("case", ["original", "changed_fact", "changed_user", "missing", "renamed", "extra_origin"])
def test_source_channel_recovery_does_not_create_new_consultation_authority(case):
    from core.menu_redating import redate_meals
    team, parent = _interrupt(_BUDGET, {"daily_budget_rmb": 45})
    source = deepcopy(team[-1])
    source.meal_basis.pop("consultation_origin")
    # 通过旧基底重新建立一份没有答疑凭据的投影。只在离线副本上设置旧日期。
    old = decode_turn(encode_turn(parent))
    old.status = "running"
    old.follow_up = deepcopy(source)
    old.entry_profile = {}
    old.condition_changes.clear()
    old.profile.plan_start_date = OLD[0]
    old.profile.daily_budget_rmb = 60
    parent.follow_up = redate_meals(old, NEW[0], 2)
    assert parent.follow_up is not None
    saved = decode_turn(encode_turn(parent))
    basis = saved.follow_up.meal_basis
    assert "consultation_origin" not in basis and "prior_consultation_origin" not in basis
    if case == "changed_fact":
        basis["constraint_facts"][0]["source_session_id"] = "different"
    elif case == "changed_user":
        saved.profile.user_id = "another"
        change = saved.condition_changes[0]
        change.before_profile.user_id = change.after_profile.user_id = saved.profile.user_id
    elif case == "missing":
        basis.pop("redating_check")
    elif case == "renamed":
        basis["prior_consultation_origin"] = basis.pop("redating_check")
    elif case == "extra_origin":
        basis["consultation_origin"] = basis["redating_check"]
    frozen = encode_turn(saved)
    result = previous_after_hold(saved, _isolation(saved))
    assert result == (source if case == "original" else None)
    assert encode_turn(saved) == frozen
