"""为已获授权的日期更正提供只读投影和逐餐核对。原发布物始终保留原日期。"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta

from core.schemas import ExpertId, ExpertResult, FinalHealthPlan, UserHealthProfile
from core.session import FollowUpContext, SessionState
from tools.meal_serving import ingredient_references
from tools.nutrition_period import SLOTS
from tools.nutrition_tools import catalog_snapshot, load_foods
from tools.published_menu_consultation import menu_origin

_BAD_SOURCE = (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError)
_ORIGIN = ("session_id", "artifact_id", "artifact_version")


def _dates(start, days):
    first = date.fromisoformat(start)
    if first.isoformat() != start or type(days) is not int or not 1 <= days <= 366:
        raise ValueError("日期或天数无效")
    return [(first + timedelta(days=i)).isoformat() for i in range(days)]


def _same_release(prior, basis, *, joint=False):
    activity = prior.activity_basis
    if joint:
        if (not activity or not prior.published.get("activity")
                or activity["session_id"] != basis["session_id"]
                or not isinstance(activity["artifact_id"], str) or not activity["artifact_id"].strip()
                or activity["artifact_id"] == basis["artifact_id"]
                or type(activity["artifact_version"]) is not int or activity["artifact_version"] < 1):
            return False
    elif activity is not None or prior.published.get("activity"):
        return False
    return (prior.can_focus and not prior.archived_window and not prior.exercise_reassessment_required
            and not any(prior.published.get(k) for k in ("actual_activity", "activity_hold",
                        "meal_status", "canteen_checks", "question"))
            and not any(prior.published.get("risk", {}).values())
            and basis["session_id"] == (prior.published_session_id or prior.parent_session_id)
            and all(isinstance(basis[k], str) and basis[k].strip() for k in ("session_id", "artifact_id"))
            and type(basis["artifact_version"]) is int and basis["artifact_version"] > 0)


def _portable(basis, *, joint=False):
    # 只移动完整目录餐。实付、锁餐、库存、日历规则、旧份量凭据等均不能换日使用。
    slots = basis["meal_slots"]
    if (basis["requested_scope"] not in {"period", "full_week", "single_day"}
            or not slots or slots != [s for s in SLOTS if s in slots] or not joint and slots != list(SLOTS)
            or any(basis.get(k) for k in ("inventory", "memory_bindings", "payment_groups",
                       "legacy_bowl_receipts", "period_choice_required", "budget_sources"))
            or not isinstance(basis["constraint_facts"], list)):
        return False
    for fact in basis["constraint_facts"]:
        if (fact["kind"] not in {"avoid", "hard", "allergy", "intolerance", "preference", "tolerate",
                                "scene", "budget"}
                or any(k in fact for k in ("date", "scene_rules", "target_kcal", "memory_id"))
                or not fact["source_session_id"] or not fact["constraint_id"] or not fact["quote"]
                or type(fact["source_index"]) is not int or fact["source_index"] < 0
                or "meal_slot" in fact and fact["meal_slot"] not in SLOTS
                or fact["kind"] == "budget" and not fact.get("meal_slot")):
            return False
    return all(row["meal_kind"] == "catalog" and row["components"]
               and not any(k in row for k in ("actual", "recorded", "locked", "pending_time"))
               for row in basis["meals"])


def _verified(audit):
    return (audit["validation_status"] == "passed"
            and all(audit[k] is True for k in ("verified", "complete", "publishable", "delivery_verified"))
            and (audit["daily_budget_rmb"] is None or audit["budget_passed"] is True)
            and not any(audit.get(k) for k in ("constraint_violations", "unresolved_constraints",
                        "uncommitted_constraint_update", "planning_limit", "standalone_meals",
                        "constraint_events", "memory_bindings", "inventory", "recheck_only")))


def _restore(basis, visible):
    """复用正式工具重建并与原来可见的每一行交叉核对。"""
    from agents.live_nutrition import _recalculate_days, _restore_published_meals
    profile = UserHealthProfile(raw_text="核对原餐单", plan_start_date=basis["start_date"],
                                plan_days=basis["period_days"], daily_budget_rmb=basis["daily_budget_rmb"])
    plan = _restore_published_meals(profile, deepcopy(basis))
    _recalculate_days(plan)
    if not _verified(plan.planning_audit) or plan.daily_plans.keys() != visible.keys():
        raise ValueError("原餐单未通过复算")
    for key, day in plan.daily_plans.items():
        rows = [{"time": f"{m.start_time}–{m.end_time}", "foods": m.foods,
                 "cost_rmb": m.cost_rmb, "meal_kcal": m.meal_kcal} for m in day.meals]
        if [m.meal_slot for m in day.meals] != basis["meal_slots"] or rows != visible[key]:
            raise ValueError("原餐单与发布内容不符")
    return plan


def _eligible(state, *, rollback=False, continuation=False, joint=False):
    from agents.safety_redflags import safety_alerts
    prior, p, entry = state.follow_up, state.profile, state.entry_profile
    pending = set(entry.get("pending_fields", ())) - ({"plan_window"} if rollback or continuation else set())
    return (prior and prior.meal_basis and state.mode == "dynamic" and not state.eval_mode and not state.use_memory
            and state.terminal == continuation
            and not (state.calendar_locked or state.exercise_reassessment_required
                     or state.pending_conditions or (state.condition_changes and not continuation) or state.immediate_alerts
                     or state.quarantined_claims or state.quarantined_evidence or state.quarantined_text
                     or state.conflicts or state.invalidated_artifacts or state.pending_clarification
                     or p.fixed_schedule or p.sleep_window or p.health_flags or p.labs or p.medications
                     or (not continuation and tuple(p.constraints) != prior.screened_constraints) or safety_alerts(p.raw_text)
                     or pending or any(entry.get(k) for k in ("requires_safety_review", "clinical_review",
                          "pending_labs", "schedule_review_pending", "hold_activity", "reference_read_only")))
            and _same_release(prior, prior.meal_basis, joint=joint) and _portable(prior.meal_basis, joint=joint)
            and (continuation or prior.meal_basis["daily_budget_rmb"] == p.daily_budget_rmb))


def _reference_matches(entry, basis):
    ref = entry.get("group_reply")
    return ref is None or (
        ref["kind"] == "expert" and ref["author"] == "nutritionist" and ref["state"] == "published"
        and ref["session_id"] == basis["session_id"] and ref["artifact_id"] == basis["artifact_id"]
        and type(ref["version"]) is int and ref["version"] == basis["artifact_version"]
        and not ref.get("meal", {}).get("pending"))


def _recovery_check(profile, basis):
    # 与只读答疑凭据区分用途，改名或删除标记都不能使原本没有答疑凭据的版本获得凭据。
    return menu_origin(profile, {"recovery_only": basis})


@catalog_snapshot()
def redate_meals(state: SessionState, start: str, days: int, *, joint=False) -> FollowUpContext | None:
    """调用方核定本轮原话和日期。本函数不授予编辑权，也不修改会话或旧凭据。"""
    prior, p, entry = state.follow_up, state.profile, state.entry_profile
    try:
        if not _eligible(state, joint=joint):
            return None
        basis = prior.meal_basis
        if ("redated_from" in basis or "prior_consultation_origin" in basis or "redating_check" in basis
                or basis["start_date"] != p.plan_start_date or basis["start_date"] == start
                or (basis["period_days"] or 7) != days or (p.plan_days or 7) != days
                or "consultation_origin" in basis and basis["consultation_origin"] != menu_origin(p, basis)):
            return None
        if not _reference_matches(entry, basis):
            return None
        old, new = _dates(basis["start_date"], days), _dates(start, days)
        if joint and (old[0] < state.calendar_today.isoformat() or entry.get("group_reply")
                      or basis.get("consultation_origin") is None):
            return None
        if new[0] < state.calendar_today.isoformat() or old[-1] < state.calendar_today.isoformat():
            return None
        _restore(basis, prior.published["meals"])
        projected = deepcopy(prior)
        moved = projected.meal_basis
        # 原只读答疑凭据绑定原日历，不能为新日期重签。
        if "consultation_origin" in moved:
            moved["prior_consultation_origin"] = moved.pop("consultation_origin")
        else:
            # 原表可能没有只读答疑凭据。仅用于撤销前比对原件，不赋予答疑资格。
            moved["redating_check"] = _recovery_check(p, moved)
        moved.update(start_date=start, redated_from={"start_date": old[0], "period_days": days})
        by_day = dict(zip(old, new))
        for row in moved["meals"]:
            row["date"] = by_day[row["date"]]
        return projected
    except _BAD_SOURCE:
        return None


def _original(state, record):
    """只认投影前的原发布内容。不可从未获发布的工具结果或失败回执恢复用量。"""
    restored = deepcopy(state.follow_up)
    basis = restored.meal_basis
    origin = basis.pop("redated_from")
    if (record["previous_start"] != origin["start_date"] or record["plan_days"] != origin["period_days"]
            or record["plan_start_date"] != basis["start_date"] or basis["start_date"] != state.profile.plan_start_date
            or (state.profile.plan_days or 7) != origin["period_days"]
            or "consultation_origin" in basis or not prior_meals_by_position(state.follow_up)):
        raise ValueError("日期更正来源不一致")
    old = _dates(origin["start_date"], origin["period_days"])
    new = _dates(basis["start_date"], origin["period_days"])
    by_day = dict(zip(new, old))
    for row in basis["meals"]:
        row["date"] = by_day[row["date"]]
    basis["start_date"] = old[0]
    if "prior_consultation_origin" in basis:
        check = basis["consultation_origin"] = basis.pop("prior_consultation_origin")
        expected = menu_origin(state.profile, basis)
    else:
        check = basis.pop("redating_check")
        expected = _recovery_check(state.profile, basis)
    if check != expected:
        raise ValueError("原餐单版本不符")
    _restore(basis, restored.published["meals"])
    return restored


def _unpublished(state, plan):
    return not (state.published_menu_id or state.published_activity_basis or plan and (
        plan.meal_plan or plan.exercise_and_schedule or plan.unresolved_conflicts
        or plan.quarantine_notes or plan.risk_redlines or plan.uncertainty_clinic_list))


def _budget_source(parent, change, index, amount):
    """插话要整句核对。改期首问同时给预算时，另核对入口采纳的独立预算引文。"""
    from core.profile_extract import budget_quote

    text = change.new_condition_text
    entry = parent.entry_profile
    if entry.get("group_received", {}).get(str(index)):
        return parent.profile_manager.patch_from_text(text).daily_budget_rmb == amount
    if index or text != parent.profile.raw_text or "daily_budget_rmb" not in entry.get("accepted", ()):
        return False
    evidence, = [e for e in parent.evidences if e.evidence_id == "ev_entry_profile_daily_budget_rmb"]
    quote = evidence.snippet
    if (evidence.source_type != "USER_INPUT" or evidence.created_by != "user"
            or evidence.source_ref != "profile.raw_text" or evidence.verification_status != "VERIFIED"
            or not budget_quote(quote, amount, text)):
        return False
    # 不能把“假设每天预算改成…”中间截出的数字当成已生效的变更。
    left, _, right = text.partition(quote)
    ends = ("。", "；", ";", "！", "!", "\n")
    return ((not left.strip() or left.rstrip(" \t").endswith(ends))
            and (not right.strip() or quote.rstrip(" \t").endswith(ends) or right.lstrip(" \t").startswith(ends))
            and parent.profile_manager.patch_from_text(quote).daily_budget_rmb == amount)


def _only_budget_changes(parent):
    """原发布的预算和当前预算可以不同。要求从原值到当前值的每一步均有完整记录。"""
    from core.isolation import business_fields
    expected = business_fields(parent.profile)
    expected.update(daily_budget_rmb=parent.follow_up.meal_basis["daily_budget_rmb"],
                    constraints=list(parent.follow_up.screened_constraints))
    for index, change in enumerate(parent.condition_changes):
        if business_fields(change.before_profile) != expected:
            return False
        patch = change.structured_patch
        if patch is None:
            # 口语插话另存了原话备注。只认原预算解析器整句匹配的输入，不放宽其他备注。
            patch = parent.profile_manager.patch_from_text(change.new_condition_text)
            if change.new_condition_text not in expected["constraints"]:
                expected["constraints"].append(change.new_condition_text)
        if (patch.model_fields_set != {"daily_budget_rmb"} or patch.daily_budget_rmb is None
                or not _budget_source(parent, change, index, patch.daily_budget_rmb)):
            return False
        expected["daily_budget_rmb"] = patch.daily_budget_rmb
        if business_fields(change.after_profile) != expected:
            return False
    return expected == business_fields(parent.profile)


@catalog_snapshot()
def previous_after_hold(parent: SessionState, isolated) -> FollowUpContext | None:
    """只给新一轮提供原发布基底。失败轮和用户随后补充的事实均保持原样。"""
    entry, p = parent.entry_profile, parent.profile
    try:
        joint = bool(parent.follow_up and parent.follow_up.activity_basis)
        if (not (entry.get("calendar_hold") or entry.get("redated_menu"))
                or not _unpublished(parent, parent.final_plan) or not _eligible(parent, continuation=True, joint=joint)
                or any((isolated.evidence, isolated.missing, isolated.text, isolated.judgments))
                or any(entry.get(k) for k in ("cancelled_by_change", "unclear_change", "invalid_scope",
                          "deferred_choice", "pending_schedule_anchor", "change_replies"))
                or (entry.get("team_scope") or {}).get("safety") != "screened"
                or not _reference_matches(entry, parent.follow_up.meal_basis)
                or parent.clarification_used or parent.clarification_skipped
                or not _only_budget_changes(parent)):
            return None
        prior = parent.follow_up
        basis = prior.meal_basis
        if joint:
            # 这里只核对同一来源。新日期、时间及本轮授权仍由 apply_revision 重新验证。
            from core.calendar_revision import _project_activity
            old = basis.get("redated_from", {}).get("start_date", basis["start_date"])
            if (not (basis.get("consultation_origin") or basis.get("prior_consultation_origin"))
                    or old < parent.calendar_today.isoformat()):
                return None
            _project_activity(prior, dict(previous_start=old, plan_start_date=old, plan_days=p.plan_days or 7))
        if "redated_from" in basis:
            return _original(parent, entry["redated_menu"])
        if (entry.get("redated_menu") or "prior_consultation_origin" in basis or "redating_check" in basis
                or basis["start_date"] != p.plan_start_date or (basis["period_days"] or 7) != (p.plan_days or 7)
                or "consultation_origin" in basis and basis["consultation_origin"] != menu_origin(p, basis)):
            return None
        _restore(basis, prior.published["meals"])
        return deepcopy(prior)
    except _BAD_SOURCE:
        return None


@catalog_snapshot()
def rollback_redating(state: SessionState, plan: FinalHealthPlan | None = None) -> bool:
    """终态落盘前撤销未获发布的投影，供下一轮重新引用。只恢复日期，不撤回新事实。"""
    entry = state.entry_profile
    record = entry.get("redated_menu")
    if not record or not _unpublished(state, plan):
        return False
    try:
        if not _eligible(state, rollback=True):
            return False
        restored = _original(state, record)
        profile = state.profile.model_dump()
        profile["plan_start_date"] = restored.meal_basis["start_date"]
        for field, key in (("entry_provenance", "calendar"), ("entry_evidence", record["evidence_id"])):
            if field in profile:
                profile[field].pop(key, None)
                if not profile[field]:
                    profile.pop(field)
        profile = UserHealthProfile.model_validate(profile)
    except _BAD_SOURCE:
        return False
    # 所有校验成功才一起恢复。原话、审核失败原因与候选的版本记录仍留在本轮。
    state.follow_up = restored
    state.profile_manager.profile = profile
    entry["redating_rolled_back"] = True
    for key in ("redated_menu", "revised_period", "calendar"):
        if entry.get(key) == record:
            entry.pop(key)
    entry.pop("pending_fields", None)  # _eligible 已排除本次日期确认以外的待答事项。
    return True


def prior_meals_by_position(follow_up: FollowUpContext | None) -> dict:
    """仅供差异说明使用。按周期中的相同位置比较内容，历史展示与来源不变。"""
    if not follow_up or follow_up.archived_window:
        return {}
    visible = follow_up.published.get("meals", {})
    basis = follow_up.meal_basis or {}
    if "redated_from" not in basis:
        return visible
    try:
        origin = basis["redated_from"]
        old = _dates(origin["start_date"], origin["period_days"])
        new = _dates(basis["start_date"], origin["period_days"])
        if set(old) != set(visible) or old == new or (basis["period_days"] or 7) != len(old):
            return {}
        return {dst: deepcopy(visible[src]) for src, dst in zip(old, new)}
    except _BAD_SOURCE:
        return {}


def _portions(components):
    grams = {}
    for part in components:
        key = part["food_id"]
        grams[key] = grams.get(key, 0) + part["grams"]
    return grams


def _replacement(old, new, old_food, new_food):
    before, after = _portions(old.components), _portions(new.components)
    if old_food is None and new_food is None:
        return before != after
    if not all(isinstance(food, str) and food.strip() for food in (old_food, new_food)):
        return False
    # 只核对调用方已从原话逐字确认的食材，不从聊天猜测要换哪一种。
    foods = load_foods()
    removed = ingredient_references(old_food, foods)
    added = ingredient_references(new_food, foods)
    if not removed or not added:
        return False
    sources, replacements = set.intersection(*removed), set.intersection(*added)
    lost = before.keys() - after.keys()
    increased = {k for k in after if after[k] > before.get(k, 0)}
    return (len(lost) == len(increased) == 1 and lost <= sources and increased <= replacements
            and not sources.intersection(after) and not replacements.intersection(lost)
            and all(after[k] >= before[k] for k in before.keys() & after.keys()))


@catalog_snapshot()
def valid_redated_edit(follow_up: FollowUpContext, result: ExpertResult, target=None, *,
                       old_food=None, new_food=None, joint=False, meal_window=None) -> bool:
    """在常规交付复核之外，核实平移的范围、原值和本轮单餐净差。"""
    try:
        basis, menu = follow_up.meal_basis, result.structured_artifact
        audit = menu.planning_audit
        if (result.expert_id != ExpertId.NUTRITIONIST or result.conflicts
                or not _same_release(follow_up, basis, joint=joint) or "redated_from" not in basis
                or not _portable(basis, joint=joint) or joint and (target or old_food or new_food)
                or meal_window and not joint
                or not _verified(audit) or audit["based_on"] != {k: basis[k] for k in _ORIGIN}
                or any(audit[k] != basis[k] for k in ("daily_budget_rmb", "constraint_facts",
                                                      "meal_slots", "requested_scope"))
                or audit["previous_budget_rmb"] != basis["daily_budget_rmb"]):
            return False
        before = _restore(basis, prior_meals_by_position(follow_up))
        if menu.daily_plans.keys() != before.daily_plans.keys() or menu.period_days != before.period_days:
            return False
        changes, seen_window = [], set()
        for key, old_day in before.daily_plans.items():
            day = menu.daily_plans[key]
            if getattr(day, "payment_groups", None) or len(day.meals) != len(old_day.meals):
                return False
            for old, new in zip(old_day.meals, day.meals):
                original, actual = old.model_dump(mode="json"), new.model_dump(mode="json")
                if meal_window and (key, old.meal_slot) == (meal_window.get("date", key), meal_window["slot"]):
                    # 仅餐时例外。重新核算后原食材、料理、费用、份量与全部其余餐位须逐项相同。
                    start = max(meal_window["start"], meal_window.get("not_before", {}).get(key, ""))
                    if (key in seen_window or not start <= new.start_time < new.end_time <= meal_window["end"]
                            or new.start_time != meal_window.get("meal_start", new.start_time)
                            or {**original, "start_time": new.start_time, "end_time": new.end_time} != actual):
                        return False
                    seen_window.add(key)
                    if original != actual:
                        changes.append(dict(date=key, meal_slot=old.meal_slot, before=original, after=actual))
                    continue
                if original == actual:
                    continue
                if (not isinstance(target, (tuple, list)) or tuple(target) != (key, old.meal_slot)
                        or any(actual[k] != original[k] for k in ("date", "meal_slot", "scene", "meal_kind",
                                                                   "start_time", "end_time", "recorded"))
                        or any(k in actual for k in ("locked", "actual", "pending_time"))
                        or not new.components or not _replacement(old, new, old_food, new_food)):
                    return False
                changes.append(dict(date=key, meal_slot=old.meal_slot, before=original, after=actual))
        if audit["changed_meals"] != changes or audit["changed_dates"] != [row["date"] for row in changes]:
            return False
        if meal_window:
            expected = {meal_window["date"]} if "date" in meal_window else set(before.daily_plans)
            return seen_window == expected and (audit["turn_outcome"] == "revised" if changes
                                                else audit["turn_outcome"] in {"unchanged", "answer_only"})
        if target is None:
            return (not changes and old_food is None and new_food is None
                    and audit["turn_outcome"] in {"unchanged", "answer_only"})
        return len(changes) == 1 and audit["turn_outcome"] == "revised"
    except _BAD_SOURCE:
        return False
