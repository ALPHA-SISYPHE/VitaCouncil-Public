"""Model-led nutrition: source/ID/numeric checks, persistent facts and atomic edits.

Source membership is provenance, not independent proof of semantic authorization.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, timedelta
from typing import Any

from agents.base import BaseExpert
from agents.conversation.skill_loader import load_skill
from agents.live_runtime import run_model_tool_loop
from agents.group_dialogue import menu_feedback, public_turn, with_source
from agents.medical_common import evidence, result_id, user_sources
from agents.safety_redflags import safety_alerts
from core.artifacts import build_expert_result, current_artifact_id
from core.schemas import BlackboardContext, ExpertId, ExpertResult, Meal, NutritionArtifact, NutritionDay, UserHealthProfile
from tools.health_references import execute_reference_tool, reference_metadata, reference_session, reference_tool_definitions
from tools.nutrition_period import (
    PORTION_NOTICE, SLOTS, TIMES, WEEKDAYS, compose_period, period_fields, period_window,
    portion_review, scene_permitted, scene_rule,
)
from tools.nutrition_tools import CATEGORY_ALIASES, restriction_tags, catalog_snapshot, calculate_components, data_versions, estimate_eer, estimate_eer_range, load_foods, load_sources, load_prices, load_scene_factors, preparation_note, risk_food_constraints, excluded_foods
from tools.meal_serving import PREPARATIONS, check_recipe, ingredient_references
from tools.meal_group_budget import bind_pair, combined_cost, expand_pair_limits
from tools import external_meal_time
from tools.nutrition_memory import bind_menu, current_notes
from tools.nutrition_consultation import check_consultation, trial_estimates
from tools.published_menu_consultation import eligible_menu, menu_origin, replayed_menu
from tools.nutrition_delivery import (bill, check_payment_groups, expected_serving,
                                      locked_slot, matches_amount, payment_evidence, slot_limit)
from tools.meal_revision import collaboration_mode as _protocol_collaboration_mode, current_conflicts, apply_revision, locator, portion_edit


def _follow_up(context):
    return context is not None and isinstance(context.memory_hints.get("previous_published_turn"), dict)


def _pending_period(context):
    basis = context.memory_hints.get("follow_up_meal_basis") if _follow_up(context) else None
    return isinstance(basis, dict) and not basis.get("meals") and basis.get("period_choice_required") is True


def _continued_meals(context):
    if _follow_up(context):
        return True
    if not _expert_thread(context):
        return False
    previous = context.latest_artifacts.get(ExpertId.NUTRITIONIST)
    return previous is not None and any(day.meals for day in previous.structured_artifact.daily_plans.values())


def _expert_thread(context):
    return context is not None and context.memory_hints.get("expert_thread") is True


def _ask_only(context):
    if _expert_thread(context) and context.memory_hints.get("ask_only"):
        return True
    assignment = context.memory_hints.get("team_assignment") if context is not None else None
    return (isinstance(assignment, dict) and assignment.get("ask_only") is True
            and (assignment.get("coordinator") == "VitaCouncil" or not current_conflicts(context)))


def _meal_time_edit(context):
    """None 沿用原协议。失效的移时委派返回空范围，不能退回整表写入。"""
    if (context is None or "meal_time_edit" not in context.memory_hints
            or _ask_only(context) or current_conflicts(context)):
        return None
    edit = context.memory_hints["meal_time_edit"]
    task = context.memory_hints.get("team_assignment") or {}
    change = task.get("latest_user_change")
    prior = context.latest_artifacts.get(ExpertId.NUTRITIONIST)
    if (not isinstance(edit, dict) or not prior or edit.get("artifact_id") != prior.artifact_id
            or not isinstance(edit.get("date"), str) or edit.get("meal_slot") not in SLOTS
            or task.get("review_only") or context.memory_hints.get("follow_up_recheck_only")
            or context.quarantined_claims or any(c.status == "OPEN" for c in context.active_conflicts)
            or not isinstance(change, str) or not change.strip() or safety_alerts(change, {})):
        return {}
    day = prior.structured_artifact.daily_plans.get(edit["date"])
    return edit if sum(getattr(m, "meal_slot", None) == edit["meal_slot"] for m in getattr(day, "meals", [])) == 1 else {}


def collaboration_mode(context):
    """Recognize EngineService group turns without changing the public protocol."""
    if _follow_up(context):
        # 续轮本身没有首版排满全周的义务。只有本轮指向当前餐单的冲突走协作修订。
        return bool(current_conflicts(context))
    if _protocol_collaboration_mode(context):
        return True
    if context is None:
        return False
    try:
        if current_artifact_id().startswith("nutritionist_single_"):
            return False
    except RuntimeError:
        pass  # Tool-schema inspection outside EngineService has no artifact slot.
    hints = context.memory_hints or {}
    is_single_facade = hints.get("allow_plan_window_change") is True or "conversation_history" in hints
    return not is_single_facade and context.round_index >= 1

CATALOG_SCENES = {"home", "canteen", "takeaway", "convenience"}
SCENES = CATALOG_SCENES | {"external", "banquet"}
SCENE_LABELS = {"home": "居家", "canteen": "食堂", "takeaway": "外卖", "convenience": "便利店",
                "external": "外食", "banquet": "聚餐"}
SLOT_LABELS = dict(zip(SLOTS, ("早餐", "午餐", "晚餐")))
NUTRIENTS = ("energy_kcal", "protein_g", "fat_g", "carbohydrate_g", "fiber_g", "sodium_mg")
HARD_KINDS = {"allergy", "intolerance", "avoid", "hard"}
KINDS = HARD_KINDS | {"preference", "tolerate", "budget", "scene", "lock", "target"}
SCOPES = {"single_meal", "single_day", "full_week", "period"}
ACTIVITY_BASES = {"unknown", "includes_exercise", "non_training_daily_activity"}
ACTIVITY_LABELS = {"inactive": "最低活动档", "low_active": "低活动档",
                   "active": "活跃档", "very_active": "高活动档"}


def _compact_provenance(value):
    """Migrate legacy audit sources without duplicating the user's whole turn."""
    if isinstance(value, dict):
        return {key: _compact_provenance(item) for key, item in value.items() if key != "source_text"}
    if isinstance(value, list):
        return [_compact_provenance(item) for item in value]
    return value


def _compact_context(plan, *, brief=False):
    foods, prices = load_foods(), load_prices()
    dates = sorted(key for key, day in plan.daily_plans.items() if day.meals)
    # 完整餐单和已知费用保留在正式产物，长计划只预览首尾。按日明细由只读工具取回。
    visible = set(dates if len(dates) <= 7 else dates[:1] + dates[-1:])
    projection = {"period_summary": plan.planning_audit.get("period_summary"),
            "preview_only": len(visible) < len(dates),
            "inventory": plan.planning_audit.get("inventory", []),
            "plan": {key: [{"index": index, "slot": getattr(meal, "meal_slot", None), "scene": getattr(meal, "scene", None),
            "start_time": meal.start_time, "end_time": meal.end_time, "foods": meal.foods,
            "kind": getattr(meal, "meal_kind", "catalog"), "components": getattr(meal, "components", []),
            "cost_rmb": meal.cost_rmb, "kcal": meal.meal_kcal,
            "order": getattr(meal, "serving", {}).get("order"),
            "recipe": getattr(meal, "recipe", {}), "recorded": getattr(meal, "recorded", False),
            "locked": getattr(meal, "locked", False),
            "budget_rmb": getattr(meal, "budget_rmb", None)} for index, meal in enumerate(day.meals)]
            for key, day in plan.daily_plans.items() if key in visible},
        "constraint_facts": plan.planning_audit.get("constraint_facts", []),
        "daily_budget_rmb": plan.planning_audit.get("daily_budget_rmb"),
        "daily_costs": [{k: row[k] for k in ("date", "total_cost_rmb", "budget_passed", "overage_rmb",
                                             "remaining_budget_rmb", "actual_spend_rmb") if k in row}
                        for row in plan.planning_audit.get("daily_costs", []) if row["date"] in visible],
        "energy_estimate": plan.planning_audit.get("energy_estimate"),
        "food_columns": ["id", "name", "state", "basis_g", "kcal", "protein_g", "fat_g", "carbohydrate_g", "rmb_per_edible_100g", "price_type", "restriction_tags", "available_scenes"],
        "food_rows": [[key, row["name"], row["state"], row["basis_g"],
            *[row["nutrients_per_100g"][field] for field in ("energy_kcal", "protein_g", "fat_g", "carbohydrate_g")],
            prices[key]["rmb_per_edible_100g"], prices[key]["price_type"], row["restriction_tags"], row["available_scenes"]]
            for key, row in foods.items()],
        "scene_factors": load_scene_factors(),
        "basis_note": "All grams are edible ingredient weight in the stated raw/cooked/ready_to_eat state; raw ingredients must be prepared safely. Per100g data: USDA_SR28. Prices: historical YINGKOU_20260721 anchors and explicit synthetic scenario estimates, not local quotes. Exact submitted meals require calculate_meal_or_plan."}
    if brief:
        # 全表只在 lookup 中按需调取；每轮保留可用编号、生熟、单价和场景，避免重复原料与审计。
        projection.update(
            food_columns=["id", "name", "state", "kcal_per_100g", "rmb_per_edible_100g"],
            food_rows=[[k, f["name"], f["state"], f["nutrients_per_100g"]["energy_kcal"],
                        round(prices[k]["rmb_per_edible_100g"], 3)] for k, f in foods.items()],
            convenience_only_choose=[k for k, f in foods.items() if "convenience" in f["available_scenes"]
                                     and k not in {"oil", "tofu", "peanut"}],
            basis_note="原料按可食部生重 raw、熟重 cooked 或成品重 ready_to_eat；历史食材价乘场景系数另加服务费，非实时报价。")
        for rows in projection["plan"].values():
            for row in rows:
                if row.get("order"):
                    row.pop("foods", None)
    return projection


def _empty_artifact(profile: UserHealthProfile) -> NutritionArtifact:
    start = date.fromisoformat(profile.plan_start_date) if profile.plan_start_date else date.today()
    return NutritionArtifact(period_days=profile.plan_days,
        daily_plans={(start + timedelta(days=i)).isoformat(): NutritionDay(
        daily_target_kcal=None, baseline_tdee_kcal=None, total_intake_kcal=None, total_cost_rmb=None,
        total_purine_mg=None, budget_passed=None, meals=[], macros_g=None,
        known_cost_subtotal_rmb=None, nutrition_complete=False) for i in range(profile.plan_days or 7)}, planning_audit={
        "scope": "no_plan_yet", "daily_budget_rmb": profile.daily_budget_rmb,
        "data_versions": data_versions(), "constraint_facts": [], "constraint_events": [], "standalone_meals": [],
        "complete": False, "verified": False})


def _number(value: Any, name: str, *, positive=False, maximum=None) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or value < 0 or (positive and value == 0) or (maximum is not None and value > maximum)):
        raise ValueError(f"{name} must be a finite {'positive' if positive else 'nonnegative'} number")
    return float(value)


def _source(quote: Any, index: Any, sources: list[str]) -> dict:
    if not isinstance(quote, str) or not quote.strip():
        raise ValueError("A nonempty verbatim user quote is required")
    if len(quote) > 400:
        raise ValueError("Use a focused verbatim quote of at most 400 characters, not the full user turn")
    if index is None:
        matches = [i for i, text in enumerate(sources) if quote in text]
        if not matches:
            raise ValueError("Quote must come from current-session user text, never assistant text")
        index = matches[-1]
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(sources) or quote not in sources[index]:
        raise ValueError("Quote is absent from the indexed user source")
    # Keep audit provenance compact: the quote and its index are sufficient to
    # re-ground the fact; copying the entire user turn into every meal fact is
    # both redundant and harmful to collaboration payload size.
    return {"quote": quote, "source_index": index}


def _energy_quote_present(source, sources):
    """Verify literal provenance only. Never infer activity or training from a word."""
    if not isinstance(source, dict) or not isinstance(quote := source.get("quote"), str) or not quote.strip():
        return False
    index = source.get("source_index")
    if type(index) is int and 0 <= index < len(sources) and quote in sources[index]:
        return True
    # History and current constraints can change order between turns.
    try:
        source.update(_source(quote, None, sources))
    except ValueError:
        return False
    return True


def _energy_context(estimate, level_source_ok):
    """The formula can be verified. A person's activity category remains conditional."""
    if estimate.get("status") != "estimated" or estimate.get("source_verified") is not True:
        return
    inputs = estimate.get("inputs") or {}
    level = inputs.get("activity_level")
    category = ACTIVITY_LABELS.get(level)
    if category:
        assumption = "依据日常活动描述暂按" if level_source_ok else "日常活动分档缺少单独引文，仅假设为"
        wording = assumption + category + "。分档有误差，步行或体力活动不同会改变估计。"
    else:
        wording = "按所选活动情景估算，端点只反映不同分档的计算值，不是个人置信区间。"
    estimate.update(
        estimate_kind="conditional_point" if category else "conditional_scenarios",
        activity_level_verification=("user_source_membership_only; semantics_interpreted_by_model"
                                     if level_source_ok else "scenario_only"),
        note=("Health Canada 所列 NASEM 2023 普通成人能量方程。" + wording
              + "存在个体预测误差和人群外推局限。未另加计划运动热量。不能据此确定个人维持量或保证体重变化。"))


def _restore_energy_baseline(plan: NutritionArtifact, sources: list[str]) -> NutritionArtifact:
    """旧估计只保留 EER；有来源的非训练活动声明才可恢复条件基线。"""
    estimate = plan.planning_audit.get("energy_estimate")
    if estimate is None and all(day.baseline_tdee_kcal is None for day in plan.daily_plans.values()):
        return plan
    candidate = plan.model_copy(deep=True)
    estimate = candidate.planning_audit.get("energy_estimate")
    if not isinstance(estimate, dict):
        estimate = candidate.planning_audit["energy_estimate"] = {}
    baseline = None
    reason = "activity_basis_unknown_or_legacy"
    basis = estimate.get("activity_basis", "unknown")
    level_source = estimate.get("activity_level_source")
    level_source_ok = _energy_quote_present(level_source, sources)
    basis_ok = _energy_quote_present(estimate.get("activity_basis_source"), sources)
    if level_source is not None and not level_source_ok:
        reason = "activity_level_source_unavailable"
    elif basis in {"non_training_daily_activity", "includes_exercise"} and not basis_ok:
        reason = "activity_basis_source_unavailable"
    elif estimate.get("status") != "estimated" or estimate.get("source_verified") is not True:
        estimate.update(conditional_range_kcal_per_day=None, status="unavailable", estimate_kind="unavailable")
        reason = "estimate_unavailable"
    elif basis == "non_training_daily_activity":
        baseline = estimate.get("eer_kcal_per_day")
        reason = "conditional_on_model_interpreted_non_training_activity" if baseline is not None else "no_single_eer_estimate"
    elif basis == "includes_exercise":
        reason = "activity_level_includes_exercise_cannot_separate_baseline"
    if reason in {"activity_level_source_unavailable", "activity_basis_source_unavailable"}:
        # The period composer also reads the range when the user gave no
        # explicit target. Do not optimize a new menu against a stale quote.
        estimate.update(conditional_range_kcal_per_day=None, status="unavailable", estimate_kind="unavailable",
                        activity_level_verification="unavailable", activity_basis_verification="unavailable",
                        note="上次活动依据已无法核实，先前估计仅供回顾，本轮不据此安排摄入量。")
    _energy_context(estimate, level_source_ok)
    estimate.update(activity_basis=basis, baseline_tdee_kcal=baseline, baseline_reason=reason,
                    activity_includes_exercise=({"includes_exercise": True, "non_training_daily_activity": False}.get(basis)
                                                if basis_ok else None),
                    includes_new_planned_exercise=False if baseline is not None else None,
                    exercise_calories_added_separately=False)
    for day in candidate.daily_plans.values():
        day.baseline_tdee_kcal = baseline
    return candidate


def _components(value: Any) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise ValueError("At least one catalog component is required")
    foods, clean = load_foods(), []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"food_id", "grams"}:
            raise ValueError("Each component requires only food_id and grams")
        if not isinstance(item["food_id"], str) or item["food_id"] not in foods:
            raise ValueError("Unknown catalog food_id")
        clean.append({"food_id": item["food_id"], "grams": _number(item["grams"], "grams", positive=True, maximum=3000)})
    return clean


def _rank(fact: dict, sources: list[str]) -> int:
    if fact.get("source_session_id"):
        return -1  # 跨轮旧引文只保留溯源，旧索引不能指向本轮用户文字。
    index = fact.get("source_index")
    if isinstance(index, int) and 0 <= index < len(sources) and fact.get("quote", "") in sources[index]:
        return index
    return max((i for i, text in enumerate(sources) if fact.get("quote") and fact["quote"] in text), default=-1)


def unresolved_food_constraint(fact):
    """Only an explicitly identified avoidance category can have zero catalog matches."""
    if fact["kind"] not in HARD_KINDS or fact["food_ids"]:
        return False
    tags = fact.get("restriction_tags")
    if fact["kind"] not in {"avoid", "hard"} or not isinstance(tags, list) or not tags:
        return True
    quote = fact.get("quote", "")
    grounded = {tag for label, tag in CATEGORY_ALIASES.items() if label in quote}
    return not set(tags) <= grounded or any(
        set(tags).intersection(row.get("restriction_tags", [])) for row in load_foods().values())


def _catalog_constraint_values(item, foods):
    """Use identical catalog expansion for historical assertions and new writes."""
    ids = item.get("food_ids", [])
    if not isinstance(ids, list) or any(not isinstance(key, str) or key not in foods for key in ids):
        raise ValueError("Constraint contains an unknown food_id")
    tags = item.get("restriction_tags", [])
    if not isinstance(tags, list) or (tags and (item.get("kind") not in HARD_KINDS
            or any(not isinstance(tag, str) or tag not in restriction_tags(foods) for tag in tags))):
        raise ValueError("restriction_tags 只用于已知忌口或过敏类别，请核对可用标签。")
    tag_set = set(tags)
    expanded = set(ids)
    if tag_set:
        # 事实保留可追溯的原料编号。含同一原料的熟制品、复合配料由 excluded_foods 独立展开。
        for tag in tag_set:
            tagged = [k for k, v in foods.items() if tag in v.get("restriction_tags", [])]
            expanded.update([tag] if tag in tagged else tagged)
    return sorted(expanded), sorted(tag_set)


def _new_constraints(changes, plan, profile, current_index, sources):
    """A re-stated historical fact is a no-op. Any actual change still needs authorization."""
    if not isinstance(changes, list):
        raise ValueError("constraints must be structured model facts")
    audit = plan.planning_audit
    prior = audit.get("constraint_facts", [])
    # Published and pending team facts keep their original session identity. Their
    # indices never enter this turn's user_sources and cannot authorize a change.
    historical = [row for row in [*prior, *audit.get("previous_budget_sources", [])]
                  if row.get("source_session_id")]
    accepted, resolved = [], set()
    for item in changes:
        if not isinstance(item, dict) or item.get("action", "assert") != "assert":
            accepted.append(item)
            continue
        # Compare structured payloads, never infer a restriction or authorize a new value from history.
        skip = {"quote", "source_index", "source_session_id", "action", "constraint_id"}
        payload = {"food_ids": [], "hard_budget_rmb": None,
                   **{k: v for k, v in item.items() if k not in skip}}
        payload["food_ids"], tags = _catalog_constraint_values(payload, load_foods())
        if tags:
            payload["restriction_tags"] = tags
        if payload["hard_budget_rmb"] is not None:
            _number(payload["hard_budget_rmb"], "hard_budget_rmb")

        def same_value(fact):
            old = {"food_ids": [], "hard_budget_rmb": None, **{k: v for k, v in fact.items() if k not in skip}}
            if old == payload:
                return True
            # Omitting a grounded, catalog-absent category cannot clear it.
            return (payload.get("kind") in {"avoid", "hard"} and not tags and not payload["food_ids"]
                    and fact["quote"] == item["quote"] and fact.get("restriction_tags")
                    and not unresolved_food_constraint(fact)
                    and {k: v for k, v in old.items() if k != "restriction_tags"} == payload)

        quote = item.get("quote")
        if (isinstance(quote, str) and quote.strip() and len(quote) <= 400
                and any(item.get("constraint_id") in (None, fact.get("constraint_id"))
                        and item.get("source_index") in (None, fact["source_index"])
                        and quote in fact["quote"] and same_value(fact) for fact in historical)):
            continue
        try:
            index = _source(quote, item.get("source_index"), sources)["source_index"]
        except ValueError as exc:
            if historical:
                raise ValueError("上轮条件已保留。请省略重复的 constraints，更正只能引用本轮用户原话。") from exc
            raise
        if index == current_index:
            accepted.append(item)
            continue
        if any(item.get("constraint_id") in (None, fact["constraint_id"])
               and fact.get("quote") in sources[index] and same_value(fact) for fact in prior):
            continue
        # The profile may already supply a budget before the first menu is written.
        if (profile.daily_budget_rmb is not None and audit.get("daily_budget_rmb") == profile.daily_budget_rmb
                and payload == {"kind": "budget", "food_ids": [], "hard_budget_rmb": profile.daily_budget_rmb}
                and not any(item.get("constraint_id") == fact["constraint_id"] for fact in prior)):
            continue
        if payload.get("restriction_tags") and payload.get("kind") in {"avoid", "hard"}:
            old = next((fact for fact in prior if (
                item.get("constraint_id") in (None, fact["constraint_id"])
                and fact.get("quote") == item["quote"] and _rank(fact, sources) == index
                and unresolved_food_constraint(fact)
                and {k: v for k, v in fact.items() if k not in skip}
                == {k: v for k, v in payload.items() if k != "restriction_tags"})), None)
            # The only permitted refinement of an old unmapped category is an exact,
            # source-grounded catalog label. No changed value, scope or retraction.
            if (old and not unresolved_food_constraint({**old, "restriction_tags": payload["restriction_tags"]})):
                item = {**item, "constraint_id": old["constraint_id"]}
                resolved.add(len(accepted))
        accepted.append(item)
    return accepted, resolved


class _InvalidMealWindow(ValueError):
    """The model must repair the invalid fields without dropping unrelated conditions."""


def _validate_service_windows(changes):
    """Check structural field compatibility only. Do not classify the user's words."""
    from tools.meal_revision import minutes

    if not isinstance(changes, list):
        return
    invalid = []
    for index, item in enumerate(changes):
        if not isinstance(item, dict) or not {"available_start_time", "available_end_time"}.intersection(item):
            continue
        key = f"arguments.constraints[{index}]"
        if item.get("kind") != "scene" or item.get("action", "assert") != "assert":
            invalid.append(key)
            continue
        try:
            start = minutes(item.get("available_start_time"))
            end = minutes(item.get("available_end_time"))
        except ValueError:
            start, end = 0, 0
        if start >= end:
            raise _InvalidMealWindow(
                f"{key} 的 scene 供餐窗口须同时给出同一天 HH:MM 格式的 available_start_time 和 "
                "available_end_time，结束晚于开始。只记录真实供餐时间，不要填入固定日程。")
    if invalid:
        labels = "、".join(invalid[:8]) + (f" 等 {len(invalid)} 项" if len(invalid) > 8 else "")
        raise _InvalidMealWindow(
            f"{labels} 字段不兼容。available_start_time、available_end_time 只表示 kind=scene 的可供餐时间。"
            "固定会议、课程等占用由 fixed_schedule 单独核对。若误写成 lock，请删除对应整条日程条件，"
            "不要改成 scene 或只删时间。真实锁餐请保留 lock、原话及适用日期和餐次，去掉这两个供餐字段。"
            "保留其他有效条件和原请求范围，修正后重新提交，勿原样重试。")


def _fixed_schedule_note(profile):
    """Only render existing structured busy times. A calendar block is never a meal lock."""
    if not profile.fixed_schedule:
        return ""
    times = []
    for slot in profile.fixed_schedule[:8]:
        day = slot.date or "每周" + "一二三四五六日"[WEEKDAYS.index(slot.day_of_week)]
        end = ("次日" if slot.end_day_of_week else "") + slot.end_time
        times.append(f"{day} {slot.start_time}–{end}")
    rest = f"等共 {len(profile.fixed_schedule)} 项" if len(profile.fixed_schedule) > len(times) else ""
    return ("系统已登记 fixed_schedule 占用时段（不可用）" + "、".join(times) + rest + "。"
            "直接避开，不要再把这些占用写入 constraints、lock 或供餐窗口。"
            "用 scope=period 时，未指定具体餐时可省略起止时间，工具会按实际日期避让。")


def _constraints(profile, plan, changes, sources, *, extra_date=None, requested_slots=None):
    if not isinstance(changes, list):
        raise ValueError("constraints must be structured model facts")
    _validate_service_windows(changes)
    audit = getattr(plan, "planning_audit", {}) or {}
    active = {fact["constraint_id"]: {key: value for key, value in fact.items() if key != "source_text"}
              for fact in audit.get("constraint_facts", [])}
    events = [{key: value for key, value in event.items() if key != "source_text"}
              for event in audit.get("constraint_events", [])]
    foods = load_foods()
    submitted_dates = set()
    for item in expand_pair_limits(profile, changes, plan.daily_plans, requested_slots):
        if not isinstance(item, dict) or set(item) - {"constraint_id", "action", "kind", "food_ids", "restriction_tags", "hard_budget_rmb", "quote", "source_index", "date", "meal_slot", "allowed_scenes", "available_start_time", "available_end_time", "target_kcal"}:
            raise ValueError("Invalid constraint fields")
        source = _source(item.get("quote"), item.get("source_index"), sources)
        action, fid = item.get("action", "assert"), item.get("constraint_id")
        if isinstance(fid, str) and (fid.startswith("memory_") or active.get(fid, {}).get("memory_id")):
            raise ValueError("无权通过普通限制修改或撤回个人档案。")
        if action == "retract":
            if not isinstance(fid, str) or fid not in active:
                raise ValueError("Retraction requires an existing constraint_id")
            if source["source_index"] < _rank(active[fid], sources):
                raise ValueError("An older source cannot retract a newer constraint")
            removed = active.pop(fid)
            events.append({"action": action, "constraint_id": fid,
                           **{k: removed[k] for k in ("date", "meal_slot", "meal_slots") if k in removed},
                           "hard_budget_rmb": removed.get("hard_budget_rmb"), **source})
            continue
        if action != "assert" or not isinstance(item.get("kind"), str) or item["kind"] not in KINDS:
            raise ValueError("Unknown constraint action or kind")
        ids, tags = _catalog_constraint_values(item, foods)
        budget = item.get("hard_budget_rmb")
        if budget is not None:
            budget = _number(budget, "hard_budget_rmb")
        if item["kind"] == "budget" and budget is None:
            raise ValueError("A budget fact requires hard_budget_rmb")
        if item["kind"] == "budget" and item.get("meal_slot") and not matches_amount(source["quote"], budget):
            raise ValueError("单餐限额必须引用原文中的对应金额和货币单位。")
        if item["kind"] != "budget" and budget is not None:
            raise ValueError("Only a budget fact can set hard_budget_rmb")
        if fid is None:
            key = json.dumps([item["kind"], ids, source["source_index"], source["quote"]], ensure_ascii=False)
            if tags:
                key += json.dumps(tags)
            # One verbatim user sentence can specify distinct days or slots.
            if item.get("date") or item.get("meal_slot"):
                key += json.dumps([item.get("date"), item.get("meal_slot")])
            fid = "constraint_" + hashlib.sha256(key.encode()).hexdigest()[:12]
        if not isinstance(fid, str) or not fid.strip():
            raise ValueError("constraint_id must be nonempty")
        fact = {"constraint_id": fid, "kind": item["kind"], "food_ids": ids, "hard_budget_rmb": budget, **source}
        if tags:
            fact["restriction_tags"] = tags
        for field in ("date", "meal_slot", "allowed_scenes", "available_start_time", "available_end_time", "target_kcal"):
            if field in item:
                fact[field] = item[field]
        if fact["kind"] == "budget":
            bind_pair(profile, fact, plan.daily_plans, requested_slots)
            if "meal_slots" in fact:
                if fact.get("date") not in plan.daily_plans or fact["date"] in submitted_dates:
                    raise ValueError("同一对餐位只能声明一次合计限额。")
                submitted_dates.add(fact["date"])
                if sources[source["source_index"]] not in profile.raw_text:
                    raise ValueError("两餐合计上限须出自本轮原话。")
                # 换引文或补填日期后重算，同一笔已核验的合计限额仍保留第一次的来源和编号。
                if item.get("constraint_id") is None and any(
                        {**prior, **source, "constraint_id": fid} == fact for prior in active.values()):
                    continue
        if fact.get("date") not in (None, extra_date) and fact["date"] not in plan.daily_plans:
            raise ValueError("Constraint date is outside the plan")
        if fact.get("meal_slot") is not None and fact["meal_slot"] not in SLOTS:
            raise ValueError("Unknown constraint meal_slot")
        if (item["kind"] == "scene" or "allowed_scenes" in fact) and (
                item["kind"] not in {"scene", "preference"} or not isinstance(fact.get("allowed_scenes"), list)
                or not fact["allowed_scenes"] or any(not isinstance(scene, str) or scene not in SCENES
                                                    for scene in fact["allowed_scenes"])):
            raise ValueError("Scene constraint requires allowed_scenes")
        if item["kind"] == "target":
            fact["target_kcal"] = _number(item.get("target_kcal"), "target_kcal", positive=True)
        if fid in active and source["source_index"] < _rank(active[fid], sources):
            continue  # An older assertion cannot override a later user correction.
        if active.get(fid) != fact:
            active[fid] = fact
            events.append({"action": "assert", **fact})
    if submitted_dates and submitted_dates != set(plan.daily_plans):
        raise ValueError("逐日两餐合计上限须覆盖所有日期；可省略 date 提交一条原文限额。")
    facts = list(active.values())
    excluded = excluded_foods(facts, {}, foods)
    unresolved = [fact["constraint_id"] for fact in facts if unresolved_food_constraint(fact)]
    budgets = [event for event in events if event.get("hard_budget_rmb") is not None
               and not event.get("meal_slot") and "meal_slots" not in event]
    # Latest user source wins even if the model emits older facts last.
    latest_budget = max(enumerate(budgets), key=lambda pair: (_rank(pair[1], sources), pair[0]))[1] if budgets else None
    budget = (None if latest_budget["action"] == "retract" else latest_budget["hard_budget_rmb"]) if latest_budget else profile.daily_budget_rmb
    return facts, events, excluded, budget, unresolved


def _check_catalog_input(item):
    if (item.get("scene", "home") not in CATALOG_SCENES
            and not ("actual" in item and item.get("scene") in {"external", "banquet"})):
        raise ValueError("目录餐 catalog 的 scene 只能用 home、canteen、takeaway 或 convenience。"
                         "若确实是外食或聚餐，请指定 meal_kind=external 并移除 components。")
    # 可空的外食字段填 null 与省略等价。数字 0 也属于代填费用，不能混入目录核算。
    supplied = [key for key in ("estimated_cost_rmb", "estimated_nutrition", "cost_source")
                if item.get(key) is not None]
    if supplied:
        raise ValueError("目录餐 catalog 不接受 " + "、".join(supplied) + "。请从所有目录餐删除外食估值和费用来源字段，"
                         "只填场景、日期、餐位和 components 里的 food_id 与 grams，再提交原范围并由目录计算。")


def _make_meal(item, excluded, sources):
    slot, scene, kind = item.get("meal_slot"), item.get("scene"), item.get("meal_kind", "catalog")
    if not all(isinstance(value, str) for value in (slot, scene, kind)) or slot not in SLOTS or scene not in SCENES or kind not in {"catalog", "external", "skipped"}:
        raise ValueError("Unknown meal slot, scene or kind")
    components = []
    recipe = {k: item[k] for k in ("dish_name", "preparation") if k in item}
    if recipe and kind != "catalog":
        raise ValueError("具体菜品按目录原料拆算。外食占位不使用做法与菜名字段。")
    if recipe.get("dish_name"):
        _source(recipe["dish_name"], None, sources)
    actual = payment_evidence(item["actual"], sources) if "actual" in item else None
    if actual is not None and (kind == "skipped" or any(item.get(k) is not None for k in (
            "estimated_cost_rmb", "estimated_nutrition", "cost_source", "estimate_basis"))):
        raise ValueError("实付与估价不可同时提交，也不能把未安排餐位记成已用餐。")
    if kind == "catalog":
        _check_catalog_input(item)
        components = _components(item.get("components"))
        bad = sorted({part["food_id"] for part in components} & excluded)
        if bad:
            raise ValueError("Meal violates active food constraints: " + ", ".join(bad))
        totals, foods = calculate_components(components, scene, recorded=actual is not None), load_foods()
        check_recipe(recipe, components, foods)
        suffix = "（可食部）" if actual is not None else "（可食部，场景估价）"
        labels = [f"{foods[part['food_id']]['name']}{part['grams']:g}克{suffix}" for part in components]
    else:
        if item.get("components"):
            raise ValueError("External/skipped meals cannot contain catalog components")
        label = item.get("label", "未安排餐位" if kind == "skipped" else "外部就餐（详情未知）")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("label must be a nonempty string when supplied")
        labels = [label + ("（外部就餐，成分或费用未知）" if kind == "external" else "")]
        totals = {key: None for key in NUTRIENTS}
        totals.update(cost_rmb=None, purine_mg=None, nutrition_type="unknown", price_type="unknown")
        if kind == "skipped":
            if any(item.get(key) is not None for key in ("estimated_cost_rmb", "estimated_nutrition", "cost_source")):
                raise ValueError("Skipped meals cannot contain estimates")
            # 未安排餐位只说明本计划留空，不证明用户不吃或无需付费。
            totals.update(nutrition_type="unplanned", price_type="unplanned")
        else:
            cost, nutrients = item.get("estimated_cost_rmb"), item.get("estimated_nutrition")
            if cost is not None or nutrients is not None:
                if not isinstance(item.get("estimate_basis"), str) or not item["estimate_basis"].strip():
                    raise ValueError("External estimates require estimate_basis")
                totals["estimate_basis"] = item["estimate_basis"]
            if cost is not None:
                totals.update(cost_rmb=_number(cost, "estimated_cost_rmb"), price_type="model_estimate")
                if item.get("cost_source") is not None:
                    ref = item["cost_source"]
                    if not isinstance(ref, dict) or set(ref) - {"quote", "source_index"}:
                        raise ValueError("Invalid cost_source")
                    totals.update(cost_source=_source(ref.get("quote"), ref.get("source_index"), sources), price_type="user_reported")
            elif item.get("cost_source") is not None:
                raise ValueError("cost_source requires estimated_cost_rmb")
            if nutrients is not None:
                if not isinstance(nutrients, dict) or set(nutrients) - set(NUTRIENTS):
                    raise ValueError("Unknown nutrient estimate")
                totals.update({key: None if value is None else _number(value, key) for key, value in nutrients.items()})
                totals["nutrition_type"] = "model_estimate"
    if actual is not None:
        if kind == "external":
            labels = ["已用餐（菜品待补充）"]
        totals.update(cost_rmb=actual.get("amount_rmb"),
                      price_type="user_reported" if "amount_rmb" in actual else "unknown")
    start, end = item.get("start_time", TIMES[slot][0]), item.get("end_time", TIMES[slot][1])
    if not isinstance(start, str) or not isinstance(end, str) or start >= end:
        raise ValueError("Meal must have an increasing same-day time interval")
    return Meal(start_time=start, end_time=end, foods=labels,
        meal_kcal=totals["energy_kcal"], cost_rmb=totals["cost_rmb"], date=item["date"],
        meal_slot=slot, scene=scene, meal_kind=kind, components=components, nutrition=totals,
        price_type=totals["price_type"], recorded=actual is not None,
        **({"recipe": recipe} if recipe else {}), **({"actual": actual} if actual is not None else {}))


@catalog_snapshot()
def _recalculate_days(plan, dates=None):
    audit, costs, all_slots, unknown, violations = plan.planning_audit, [], True, False, []
    budget = audit.get("daily_budget_rmb")
    facts = audit.get("constraint_facts", [])
    requested_slots = audit.get("meal_slots") or list(SLOTS)
    planned = {key: day for key, day in plan.daily_plans.items() if day.meals}
    single = audit.get("requested_scope") in {"single_day", "single_meal"} and len(planned) == 1
    if single:
        requested_slots = [getattr(meal, "meal_slot", None) for meal in next(iter(planned.values())).meals]
    expected_days = sorted(planned if single else plan.daily_plans)
    stock = {part["food_id"]: part["grams"] for part in audit.get("inventory", [])}
    targets, bills = [], {}
    estimated_overage = False
    for key, day in plan.daily_plans.items():
        complete = len(day.meals) == 3 and ({getattr(meal, "meal_slot", None) for meal in day.meals} == set(SLOTS) or all(not hasattr(meal, "meal_slot") for meal in day.meals))
        requested_present = complete or (len(day.meals) == len(requested_slots)
                                         and {getattr(m, "meal_slot", None) for m in day.meals} == set(requested_slots))
        if not single or day.meals:
            all_slots &= requested_present
        values = [{**(getattr(meal, "nutrition", {}) or {}), "energy_kcal": meal.meal_kcal, "cost_rmb": meal.cost_rmb} for meal in day.meals]
        def total(field):
            return None if not values or any(value.get(field) is None for value in values) else round(math.fsum(value[field] for value in values), 2)
        ledger = bills[key] = bill(day, budget)
        group = combined_cost(facts, key, day)
        if group and group["passed"] is not True:
            violations.append({"kind": "combined_budget_unverified", **group})
        if dates is None or key in dates:
            day.total_intake_kcal, day.total_cost_rmb = total("energy_kcal"), ledger["total"]
            if all(hasattr(meal, "nutrition") for meal in day.meals):
                day.total_purine_mg = total("purine_mg")
        macros = {name: total(name) for name in ("protein_g", "fat_g", "carbohydrate_g")}
        if dates is None or key in dates:
            day.macros_g = macros if all(value is not None for value in macros.values()) else None
        subtotal = ledger["subtotal"] or 0
        budget_state = ledger["passed"]
        estimated_overage |= budget_state is False and not ledger["actual_only"]
        if dates is None or key in dates:
            day.budget_passed = budget_state
            day.known_cost_subtotal_rmb = ledger["subtotal"]
            if day.meals and any(hasattr(m, "recorded") for m in day.meals):
                day.actual_spend_rmb = ledger["actual"]
                day.remaining_budget_rmb = ledger["remaining"]
                day.daily_budget_rmb = budget
            day.nutrition_complete = complete and day.total_intake_kcal is not None and day.macros_g is not None
        target_passed = None if not complete or day.daily_target_kcal is None or day.total_intake_kcal is None else abs(day.total_intake_kcal - day.daily_target_kcal) <= day.daily_target_kcal * .05
        targets.append({"date": key, "daily_target_kcal": day.daily_target_kcal, "intake_kcal": day.total_intake_kcal, "target_passed": target_passed})
        for index, meal in enumerate(day.meals):
            slot = getattr(meal, "meal_slot", SLOTS[index] if index < len(SLOTS) else None)
            active = [fact for fact in facts if _applies(fact, key, slot)]
            excluded = excluded_foods(active, audit.get("upstream_risk", {}))
            limit = slot_limit(facts, key, slot)
            if hasattr(meal, "recorded"):
                if locked_slot(facts, day, key, slot):
                    meal.locked = True
                meal.budget_rmb = limit
                meal.budget_passed = (meal.cost_rmb <= limit if limit is not None and meal.cost_rmb is not None else None)
                if meal.budget_passed is False and not meal.recorded:
                    violations.append({"date": key, "meal_slot": slot, "kind": "meal_budget_exceeded",
                                       "budget_rmb": limit, "cost_rmb": meal.cost_rmb})
                if (meal.meal_kind == "catalog" and not hasattr(meal, "serving")
                        and not any(p["food_id"] in excluded for p in meal.components)):
                    meal.serving = expected_serving(meal, facts, audit.get("upstream_risk", {}), audit.get("inventory"),
                                                    audit=audit, day=day)
            if stock and getattr(meal, "scene", None) == "home":
                for part in getattr(meal, "components", []):
                    fid = part["food_id"]
                    if fid in stock:
                        stock[fid] -= part["grams"]
                        if stock[fid] < -1e-6:
                            violations.append({"date": key, "meal_slot": slot, "kind": "inventory_exceeded", "food_ids": [fid]})
            bad = sorted({part["food_id"] for part in getattr(meal, "components", [])} & excluded)
            if bad:
                violations.append({"date": key, "meal_slot": slot, "food_ids": bad})
            for fact in facts:
                if fact["kind"] != "scene" or not _applies(fact, key, slot):
                    continue
                if not scene_permitted(fact, getattr(meal, "scene", None), key, slot, facts):
                    violations.append({"date": key, "meal_slot": slot, "kind": "scene_unavailable_or_unknown"})
                if "available_start_time" in fact and (meal.start_time < fact["available_start_time"] or meal.end_time > fact["available_end_time"]):
                    violations.append({"date": key, "meal_slot": slot, "kind": "outside_service_window"})
        unknown |= bool(values) and (day.total_intake_kcal is None or day.macros_g is None or any(
            value.get("nutrition_type") in {None, "unknown", "model_estimate", "unplanned"} for value in values))
        costs.append({"date": key, "total_cost_rmb": day.total_cost_rmb, "known_cost_subtotal_rmb": getattr(day, "known_cost_subtotal_rmb", subtotal if day.meals else None),
                      "daily_budget_rmb": budget, "overage_rmb": round(max(0.0, subtotal - budget), 2) if budget is not None else None,
                      "remaining_budget_rmb": ledger["remaining"],
                      **({"combined_budget": group} if group else {}),
                      **({"actual_spend_rmb": ledger["actual"]} if ledger["actual"] is not None else {}),
                      "budget_passed": day.budget_passed, "all_slots_present": complete})
    passed = [day.budget_passed for day in planned.values()]
    audit["budget_passed"] = False if False in passed else True if passed and all(value is True for value in passed) else None
    target_failed = any(row["target_passed"] is False for row in targets)
    # 实际发生的超支仍需记账并明确告知，不能为了通过预算而删掉用户实付记录。
    blocked = bool(violations or audit.get("unresolved_constraints") or estimated_overage or target_failed)
    # 历史单餐可能包装在七日对象中。保留旧 complete 的全窗口语义，实际请求覆盖率单独记录。
    full_window = len(planned) == len(plan.daily_plans)
    audit.update(constraint_violations=violations, complete=all_slots and full_window and not unknown and not blocked
                 and audit["budget_passed"] is not False, daily_costs=costs)
    audit["verified"] = audit["complete"]
    audit["publishable"] = any(day.meals for day in plan.daily_plans.values()) and not blocked
    audit["delivery_verified"] = audit["publishable"]
    entries = [meal for day in planned.values() for meal in day.meals]
    missing = sum(ledger["missing"] for ledger in bills.values())
    amounts = [ledger["subtotal"] for ledger in bills.values() if ledger["subtotal"] is not None]
    known = round(math.fsum(amounts), 2) if amounts else None
    audit["period_summary"] = {
        "start_date": expected_days[0], "end_date": expected_days[-1], "period_days": len(expected_days),
        "meal_slots": requested_slots, "planned_meals": len(entries),
        "catalog_meals": sum(getattr(meal, "meal_kind", None) == "catalog" for meal in entries),
        "unknown_cost_meals": missing, "known_cost_subtotal_rmb": known if entries else None,
        "total_cost_rmb": known if entries and not missing and all_slots else None,
        "budget_passed": audit["budget_passed"],
        "all_requested_slots_present": bool(entries) and all_slots,
        "whole_days": bool(entries) and all_slots and len(requested_slots) == len(SLOTS),
    }
    if stock:
        audit["period_summary"]["remaining_inventory_g"] = {key: round(value, 3) for key, value in stock.items()}
    audit["coverage"] = {"planned_meals": len(entries), "expected_meals": len(requested_slots) * len(expected_days),
                         "nutrition_complete": all(getattr(day, "nutrition_complete", False) for day in plan.daily_plans.values()),
                         "unresolved_constraints": audit.get("unresolved_constraints", [])}
    audit["validation_status"] = "needs_revision" if blocked else "passed" if audit["verified"] else "unverified" if all_slots and full_window else "incomplete"
    audit["daily_targets"] = targets
    return costs


def _validate_scope(scope, meals, plan):
    if not isinstance(scope, str) or scope not in SCOPES:
        raise ValueError("An explicit known scope is required")
    if not isinstance(meals, list) or not 1 <= len(meals) <= len(plan.daily_plans) * len(SLOTS):
        raise ValueError("Submit one or more meal entries within the current period")
    pairs = []
    for item in meals:
        if not isinstance(item, dict) or not isinstance(item.get("date"), str) or item["date"] not in plan.daily_plans or item.get("meal_slot") not in SLOTS:
            raise ValueError("Meal date and slot must be in the current plan")
        pairs.append((item["date"], item["meal_slot"]))
    if len(set(pairs)) != len(pairs):
        raise ValueError("Duplicate date and meal_slot")
    if scope == "single_meal" and len(meals) != 1:
        raise ValueError("single_meal permits exactly one meal")
    if scope == "single_day" and (len({day for day, _ in pairs}) != 1 or len(meals) > 3):
        raise ValueError("single_day permits at most three slots on one date")
    if scope == "full_week" and (len(plan.daily_plans) != 7 or set(pairs) != {(day, slot) for day in plan.daily_plans for slot in SLOTS}):
        raise ValueError("full_week requires each slot, including explicit external/skipped placeholders")


def _applies(fact, day, slot):
    return fact.get("date") in (None, day) and fact.get("meal_slot") in (None, slot)


@catalog_snapshot()
def pending_meal_basis(session_id, profile, result, isolated, prior_basis=None):
    """Replay a verified period question. Never carry a draft, tool authority or old menu."""
    from core.budget_review import delivery_budget
    from core.profile_extract import budget_quote, verify_entry_provenance

    menu = getattr(result, "structured_artifact", None)
    audit = getattr(menu, "planning_audit", None)
    if (not session_id or not isinstance(menu, NutritionArtifact) or result.expert_id != ExpertId.NUTRITIONIST
            or not isinstance(audit, dict) or audit.get("period_choice_required") is not True
            or any(day.meals for day in menu.daily_plans.values()) or (prior_basis or {}).get("meals")
            or any(audit.get(key) for key in ("delivery_verified", "publishable", "changed_meals", "changed_dates",
                   "standalone_meals", "planning_limit", "uncommitted_constraint_update", "constraint_violations",
                   "unresolved_constraints", "warnings"))):
        return None
    try:
        sources = user_sources(profile)
        current = sources.index(profile.raw_text)
        intent = audit["turn_intent"]
        if (intent.get("status") != "declared" or intent.get("action") != "choose_period"
                or _source(intent["quote"], intent["source_index"], sources)["source_index"] != current
                or isolated.repeats(intent)):
            return None
        # A pending question has no adopted menu. Replay the successful tool declaration
        # against the user sources instead of granting authority to the assistant's reply.
        event, = [row for row in audit["tool_trace"] if row.get("kind") == "tool_call"
                  and row.get("tool") == "declare_nutrition_intent"
                  and row.get("result") == {**intent, "period_choice_required": True}]
        args = event["arguments"]
        if (args["action"] != "choose_period" or args["quote"] != intent["quote"]
                or args.get("source_index", current) != current):
            return None
        base = _empty_artifact(profile)
        existing = (prior_basis or {}).get("constraint_facts", [])
        base.planning_audit["constraint_facts"] = existing
        changes = args.get("constraints", [])
        if any(row.get("action", "assert") != "assert" or row.get("date") or row.get("kind") == "lock"
               or row.get("quote") not in profile.raw_text or row.get("source_index", current) != current
               for row in changes):
            return None
        facts, events, _, _, unresolved = _constraints(profile, base, changes, sources)
        if (unresolved or facts != audit["constraint_facts"] or events != audit["constraint_events"]
                or any(row not in facts for row in existing) or isolated.repeats(facts)):
            return None
        budget = delivery_budget(profile, menu)
        kept, budgets = [], []
        for fact in facts:
            if fact.get("date") or fact.get("kind") not in KINDS - {"lock"}:
                return None
            if fact.get("source_session_id"):
                if fact not in existing or fact["kind"] == "budget":
                    return None
                kept.append(fact)
                continue
            if fact["source_index"] != current or fact["quote"] not in profile.raw_text:
                return None
            grounded = {**fact, "source_session_id": session_id}
            if fact["kind"] == "budget" and not fact.get("meal_slot"):
                if (fact["hard_budget_rmb"] != budget
                        or not budget_quote(fact["quote"], budget, profile.raw_text)):
                    return None
                budgets.append(grounded)
            else:
                kept.append(grounded)
        if not budgets and budget is not None:
            evidence = verify_entry_provenance(profile)["paths"].get("daily_budget_rmb", {})
            if evidence.get("source") == "utterance" and not isolated.repeats(evidence["quote"]):
                budgets.append(dict(kind="budget", quote=evidence["quote"], food_ids=[], hard_budget_rmb=budget,
                                    source_index=current, source_session_id=session_id))
            else:
                budgets = [row for row in (prior_basis or {}).get("budget_sources", [])
                           if row["hard_budget_rmb"] == budget and not isolated.repeats(row)]
        return dict(session_id=session_id, artifact_id=result.artifact_id, artifact_version=result.artifact_version,
                    meals=[], constraint_facts=_compact_provenance(kept), daily_budget_rmb=budget,
                    period_choice_required=True, budget_sources=_compact_provenance(budgets))
    except (AttributeError, TypeError, ValueError, KeyError, IndexError, OverflowError):
        return None


@catalog_snapshot()
def published_meal_basis(session_id, profile, result, published, isolated, prior_basis=None):
    """从已发布版本投影可复算字段。去掉模型轨迹、旧证据和未获采纳的扩展。"""
    from core.budget_review import delivery_budget
    from tools.nutrition_delivery import legacy_bowl_receipt
    menu = result.structured_artifact
    audit = getattr(menu, "planning_audit", {})
    if (not isinstance(audit, dict) or audit.get("meal_timing") or audit.get("constraint_violations")
            or audit.get("unresolved_constraints") or audit.get("uncommitted_constraint_update")):
        return None
    meals, facts, legacy_bowls = [], [], {}
    payments = []
    try:
        budget = delivery_budget(profile, menu)
        for key, day in published.daily_plans.items():
            payments.extend(getattr(menu.daily_plans[key], "payment_groups", []))
            original = menu.daily_plans[key].meals
            if len(original) != len(day.meals):
                return None
            for source, visible in zip(original, day.meals):
                kind = source.meal_kind
                if (kind not in {"catalog", "external", "skipped"}
                        or source.meal_slot not in SLOTS or source.scene not in SCENES):
                    return None
                item = dict(date=key, meal_slot=source.meal_slot, meal_kind=kind, scene=source.scene,
                            start_time=visible.start_time, end_time=visible.end_time)
                if kind == "catalog":
                    item["components"] = _components(source.components)
                    item.update(getattr(source, "recipe", {}))
                    if (getattr(source, "serving", None) == getattr(visible, "serving", None)
                            and (stamp := legacy_bowl_receipt(source, audit, menu.daily_plans[key]))):
                        legacy_bowls[f"{key}/{source.meal_slot}"] = stamp
                if getattr(source, "recorded", False):
                    item["actual"] = dict(source.actual)
                if getattr(source, "locked", False) is True:
                    item["locked"] = True
                meals.append(item)
        if not meals or len({(item["date"], item["meal_slot"]) for item in meals}) != len(meals):
            return None
        sources = user_sources(profile)
        for fact in audit.get("constraint_facts", []):
            # 预算独立复核，并由新画像统一管理。历史预算事件不能覆盖新上限。
            if fact.get("memory_id") or (fact["kind"] == "budget" and not fact.get("meal_slot") and "meal_slots" not in fact):
                continue
            if fact.get("source_session_id"):
                if fact not in (prior_basis or {}).get("constraint_facts", []):
                    return None
            else:
                _source(fact["quote"], fact["source_index"], sources)
            if isolated.repeats(fact):
                return None
            allowed = ("constraint_id", "kind", "food_ids", "restriction_tags", "quote", "source_index", "date", "meal_slot",
                       "allowed_scenes", "available_start_time", "available_end_time", "target_kcal", "scene_rules",
                       *(("hard_budget_rmb", "meal_slots") if fact.get("kind") == "budget" else ()))
            facts.append({**{k: fact[k] for k in allowed if k in fact},
                          "source_session_id": fact.get("source_session_id", session_id)})
    except (KeyError, ValueError, TypeError, AttributeError, IndexError):
        return None  # 纯公共旧件依旧可展示，缺计算资料时不猜测克数或餐位。
    basis = dict(session_id=session_id, artifact_id=result.artifact_id, artifact_version=result.artifact_version,
                meals=meals, constraint_facts=facts, daily_budget_rmb=budget, payment_groups=payments,
                **({"legacy_bowl_receipts": legacy_bowls} if legacy_bowls else {}),
                memory_bindings=audit.get("memory_bindings", {}),
                requested_scope=audit.get("requested_scope"),
                period_days=menu.period_days, start_date=min(menu.daily_plans),
                meal_slots=audit.get("meal_slots", []), inventory=audit.get("inventory", []))
    if eligible_menu(audit) and not result.uncertainties and not result.conflicts:
        basis["consultation_origin"] = menu_origin(profile, basis)
    return basis


@catalog_snapshot()
def _restore_published_meals(profile, basis):
    """用本轮目录恢复原始用量。权限和预算来自本轮，证据由本轮重新生成。"""
    # 到期续排只沿用长期限制。历史首日、库存和旧餐次不能覆盖新窗口。
    has_meals = bool(basis.get("meals"))
    start = (basis.get("start_date") if has_meals else None) or profile.plan_start_date
    # None is meaningful for a legacy seven-day container holding a single meal.
    # Its actual scope comes from the requested slots, never from a new profile duration.
    period = basis.get("period_days", profile.plan_days) if has_meals else profile.plan_days
    plan = _empty_artifact(profile.model_copy(update={"plan_start_date": start, "plan_days": period}))
    receipts = basis.get("legacy_bowl_receipts")
    for item in basis["meals"]:
        verified_sources = [item.get("dish_name", ""), item.get("actual", {}).get("quote", "")]
        meal = _make_meal(item, set(), verified_sources)
        if item.get("locked") is True:
            meal.locked = True
        # 仅重建原餐时带入复算指纹。私有属性不进入交付字段，新建或替换的餐不继承。
        if isinstance(receipts, dict) and (stamp := receipts.get(f"{meal.date}/{meal.meal_slot}")):
            meal._legacy_bowl_receipt = stamp
        plan.daily_plans[item["date"]].meals.append(meal)
    if has_meals:
        for payment in basis.get("payment_groups", []):
            day = plan.daily_plans[payment["date"]]
            day.payment_groups = [*getattr(day, "payment_groups", []), dict(payment)]
    if not has_meals and basis.get("period_choice_required") is True:
        plan.planning_audit.update(
            constraint_facts=_compact_provenance(basis["constraint_facts"]),
            previous_budget_sources=_compact_provenance(basis.get("budget_sources", [])),
            pending_constraints_from={key: basis[key] for key in ("session_id", "artifact_id", "artifact_version")})
        return plan
    if has_meals:
        scope = basis.get("requested_scope")
        if scope is None and period is None and len({row["date"] for row in basis["meals"]}) == 1:
            # Older saved bases did not carry requested_scope.
            scope = "single_meal" if len(basis["meals"]) == 1 else "single_day"
        if scope in SCOPES:
            plan.planning_audit["requested_scope"] = scope
    plan.planning_audit.update(
        scope="published_menu_recheck", constraint_facts=basis["constraint_facts"],
        memory_bindings=basis.get("memory_bindings", {}),
        meal_slots=(basis.get("meal_slots") or list(SLOTS)) if has_meals else [],
        inventory=basis.get("inventory", []) if has_meals else [],
        previous_budget_rmb=basis["daily_budget_rmb"],
        based_on={key: basis[key] for key in ("session_id", "artifact_id", "artifact_version")})
    return plan


class _MealSceneConflict(ValueError):
    def __init__(self, fact, item):
        day, slot = item.get("date"), item.get("meal_slot")
        allowed = "、".join(SCENE_LABELS[key] for key in fact["allowed_scenes"])
        self.detail = f"{day} {SLOT_LABELS.get(slot, '该餐')}目前限定在{allowed}。"
        super().__init__(self.detail + "请核对原 scene 条件。仅在本轮明确指定该餐例外时，"
                         "用 apply_scoped_meal_revision 的 scene_exception_quote 引用本轮原话。"
                         "保留其他条件，不要撤销整段安排。")


def _record_scene_exception(args, source, facts, events, sources, current_index):
    """Bind a model-declared current-turn exception to one existing slot and exact prior rules."""
    quote = _source(args["scene_exception_quote"], current_index, sources)
    if current_index is None or source["source_index"] != current_index:
        raise ValueError("指定餐次的场景例外必须来自本轮。")
    day, slot, scene = args["date"], args["meal_slot"], args["scene"]
    if args.get("constraints"):
        raise ValueError("单餐场景例外沿用其他条件，请省略 constraints，不得撤销或改写长期限制。")
    if args.get("meal_kind") == "skipped":
        raise ValueError("留空不能作为场景例外。")
    affected = [f for f in facts if f["kind"] == "scene" and _applies(f, day, slot)
                and not scene_permitted(f, scene, day, slot, facts)]
    if not affected:
        return
    if any(_rank(f, sources) == current_index for f in affected):
        raise _MealSceneConflict(affected[0], args)
    saved = {"kind": "scene_exception", "date": day, "meal_slot": slot, "allowed_scenes": [scene],
             "constraint_id": f"scene_exception_{day}_{slot}", "food_ids": [],
             "scene_rules": {f["constraint_id"]: scene_rule(f) for f in affected}, **quote}
    if any(f["constraint_id"] == saved["constraint_id"] and f["kind"] != "scene_exception" for f in facts):
        raise ValueError("场景例外编号与其他条件冲突。")
    facts[:] = [f for f in facts if f["constraint_id"] != saved["constraint_id"]]
    facts.append(saved)
    events.append({"action": "assert", **saved})


def _check_meal_constraints(item, facts, risk):
    slot, day = item.get("meal_slot"), item.get("date")
    for fact in facts:
        if (_applies(fact, day, slot) and fact["kind"] == "scene"
                and not scene_permitted(fact, item.get("scene"), day, slot, facts)):
            raise _MealSceneConflict(fact, item)
        if _applies(fact, day, slot) and fact["kind"] == "scene" and "available_start_time" in fact:
            start = item.get("start_time", TIMES.get(slot, (None, None))[0])
            end = item.get("end_time", TIMES.get(slot, (None, None))[1])
            if start is None or end is None or start < fact["available_start_time"] or end > fact["available_end_time"]:
                raise ValueError("Meal time falls outside the available scene service window")
    excluded = excluded_foods([fact for fact in facts if _applies(fact, day, slot)], risk)
    if item.get("meal_kind", "catalog") == "catalog":
        _check_catalog_input(item)
        parts = _components(item.get("components"))
        calculate_components(parts, item.get("scene", "home"), recorded="actual" in item)
        bad = sorted({part["food_id"] for part in parts} & excluded)
        if bad:
            raise ValueError("Meal violates active food constraints: " + ", ".join(bad))
    return excluded


def tool_definitions(blackboard_context=None, *, include_revision=True):
    def obj(properties, required=()):
        return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}
    source = {"quote": {"type": "string", "minLength": 1}, "source_index": {"type": "integer", "minimum": 0}}
    component = obj({"food_id": {"type": "string"}, "grams": {"type": "number", "exclusiveMinimum": 0, "maximum": 3000}}, ("food_id", "grams"))
    constraint = obj({**source, "constraint_id": {"type": "string", "minLength": 1}, "action": {"type": "string", "enum": ["assert", "retract"]},
        "kind": {"type": "string", "enum": sorted(KINDS)}, "food_ids": {"type": "array", "items": {"type": "string"}}, "hard_budget_rmb": {"type": "number", "minimum": 0},
        "date": {"type": "string"}, "meal_slot": {"type": "string", "enum": list(SLOTS)}, "allowed_scenes": {"type": "array", "items": {"type": "string", "enum": sorted(SCENES)}},
        "available_start_time": {"type": "string", "pattern": "^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"}, "available_end_time": {"type": "string", "pattern": "^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"}, "target_kcal": {"type": "number", "exclusiveMinimum": 0}}, ("quote",))
    constraint["properties"]["kind"]["description"] = (
        "budget 加 meal_slot 是单餐限额，可用 date 限定当天。每日预算不加 meal_slot。"
        "同一天两餐共用一个上限时，只报一条 budget，引用完整的合计和限额，填 date，省略 meal_slot。"
        "多天都适用时可省略 date，须引用包含逐日范围和合计上限的原文。"
        "只提交要安排的两个餐位，用 combined_budget 逐日核对合计。用户只问总价时无需设置上限。"
        "lock 仅表示用户明确要求某餐保持不变，只附日期、餐次和原话。"
        "会议、通勤、课程等占用由 fixed_schedule 处理，不属于饮食限制。")
    for key in ("available_start_time", "available_end_time"):
        constraint["properties"][key]["description"] = (
            "仅 kind=scene 的供餐窗口使用，起止成对填写。lock 和其他类型必须省略，不能填入会议等占用时段。")
    if blackboard_context is not None:
        constraint["properties"]["allowed_scenes"]["description"] = (
            "通常、主要或优先的就餐方式用 kind=preference，只影响候选排序。仅明确限于某些场景才用 kind=scene。")
        constraint["properties"]["restriction_tags"] = {
            "type": "array", "minItems": 1, "uniqueItems": True,
            "items": {"type": "string", "enum": restriction_tags()},
            "description": "按目录标记成组排除。回避类别无收录食材时用明确标签和含类别名称的用户原话。"
                           + json.dumps(CATEGORY_ALIASES, ensure_ascii=False),
        }
    meal = {"date": {"type": "string", "format": "date"}, "meal_slot": {"type": "string", "enum": list(SLOTS)},
        "scene": {"type": "string", "enum": sorted(SCENES),
                  "description": "规划使用 home/canteen/takeaway/convenience。external 和 banquet 留外食占位，或带 actual 拆算已吃的餐。"},
        "start_time": {"type": "string", "pattern": "^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"}, "end_time": {"type": "string", "pattern": "^(?:[01][0-9]|2[0-3]):[0-5][0-9]$"},
        "meal_kind": {"type": "string", "enum": ["catalog", "external", "skipped"],
                      "description": "默认 catalog，提供 components。仍要用餐但菜品未知选 external，按用户给出的用餐时间和时长填起止时刻。明确取消用餐才选 skipped。后二者不填 components。"},
        "components": {"type": "array", "items": component}, "label": {"type": "string", "minLength": 1},
        "preparation": {"type": "string", "enum": list(PREPARATIONS), "description": "可选做法。炒菜计油，免开火用可直接吃的食物。"},
        "dish_name": {"type": "string", "minLength": 1, "maxLength": 30,
                      "description": "仅用户点名的混合菜，逐字引用菜名并用 components 拆算。普通推荐省略，工具由实际配料组合菜名。"},
        "actual": {**obj({"quote": {"type": "string", "minLength": 1, "maxLength": 180},
                          "amount_rmb": {"type": "number", "minimum": 0, "maximum": 100000}}, ("quote",)),
                   "description": "仅已吃的餐。实际金额用用户一笔实付的连续原话和金额，未说价格省略金额。已知菜品仍按目录拆算。"},
        "estimated_cost_rmb": {"type": ["number", "null"], "minimum": 0, "description": "仅限有依据的外食估价。目录餐省略。"},
        "estimated_nutrition": {**obj({key: {"type": ["number", "null"], "minimum": 0} for key in NUTRIENTS}),
                                "type": ["object", "null"], "description": "仅限有依据的外食估值。目录餐省略。"},
        "estimate_basis": {"type": "string", "minLength": 1},
        "cost_source": {**obj(source, ("quote",)), "type": ["object", "null"], "description": "仅限用户提供外食费用时引用。"}}
    common = {"authorization_quote": {"type": "string", "minLength": 1}, "source_index": source["source_index"], "constraints": {"type": "array", "items": constraint}}
    memory = current_notes(blackboard_context)
    if memory:
        common["memory_foods"] = {"type": "array", "maxItems": len(memory),
            "description": "已授权的饮食档案。每个过敏或回避项均须按当前 memory_id 对应编号或类别，日常习惯可给可用场景。旧引文不能用作本轮授权。",
            "items": obj({"memory_id": {"type": "string", "enum": sorted(memory)},
                          "food_ids": constraint["properties"]["food_ids"],
                          "restriction_tags": constraint["properties"]["restriction_tags"],
                          "allowed_scenes": constraint["properties"]["allowed_scenes"]}, ("memory_id",))}
    paid = {"type": "array", "minItems": 1, "maxItems": 21,
            "items": obj({"date": meal["date"],
                          "meal_slots": {"type": "array", "minItems": 1, "maxItems": 3, "uniqueItems": True, "items": meal["meal_slot"]},
                          **meal["actual"]["properties"]}, ("date", "meal_slots", "amount_rmb", "quote")),
            "description": "之前几餐合计已花的金额。覆盖餐位可不排、或只留 external，不能编造分摊或重复估价。"}
    def tool(name, description, parameters):
        return {"name": name, "description": description, "parameters": parameters}
    levels = list(ACTIVITY_LABELS)
    definitions = [
        tool("lookup_food_facts", "查目录ID、营养和来源，未知菜品返回未收录。", obj({"query": {"type": "string", "minLength": 1, "maxLength": 80}, "grams": {"type": "number", "exclusiveMinimum": 0, "maximum": 3000}}, ("query",))),
        tool("estimate_energy_needs", "普通成人条件估算。activity_quote 引用日常活动原话，basis_quote 引用是否计入训练的依据。活动不清给条件范围。仅明确不含训练的日常活动单值可作条件基线，缺少基线仍可排餐。", obj({"age": {"type": ["number", "null"], "exclusiveMinimum": 0}, "sex": {"type": ["string", "null"], "enum": ["male", "female", "other", None]},
            "height_cm": {"type": ["number", "null"], "exclusiveMinimum": 0}, "weight_kg": {"type": ["number", "null"], "exclusiveMinimum": 0},
            "activity_basis": {"type": "string", "enum": sorted(ACTIVITY_BASES)}, "basis_quote": {"type": "string", "minLength": 1}, "source_index": source["source_index"],
            "activity_quote": {"type": "string", "minLength": 1, "maxLength": 400},
            "activity_source_index": source["source_index"],
            "activity_level": {"type": ["string", "null"], "enum": [*levels, None]}, "activity_levels": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "enum": levels}}, "special_population": {"type": "boolean"}}, ("special_population",))),
        tool("calculate_meal_or_plan",
             "核算并写入用户指定范围。多日用 period，period_days 和 calendar_months 二选一，meal_slots 默认三餐。"
             "长周期请用 rotation 的分组候选，特例列入 meals。单日/单餐/完整一周可直接提交全部 meals。"
             "目录餐仅提交场景食材，不填估值。constraints 省略沿用，retract 撤回。"
             "fixed_schedule 单独记录占用，请避开，不要把日程另填成 lock 或 scene 供餐窗口。",
             obj({**common, "scope": {"type": "string", "enum": sorted(SCOPES)}, "prior_spend": paid,
                  "alternatives": {"type": "array", "minItems": 1, "maxItems": 3,
                      "description": "单餐备选，原搭配未通过时依次核算同场景组合。限规划，不可替换用户点名的菜或实吃记录。",
                      "items": obj({"components": meal["components"], "preparation": meal["preparation"]},
                                   ("components",))},
                  "quick_receipt": {"type": "boolean", "description": "只要立刻点单或快速选一餐时为 true，核算通过后直接展示可点份量、替换和价格。"},
                  **period_fields(meal, component, obj),
                  "meals": {"type": "array", "maxItems": 21,
                            "items": obj(meal, ("date", "meal_slot", "scene"))}},
                 ("scope", "authorization_quote"))),
        tool("validate_nutrition_constraints", "只读核算一餐的营养、价格、来源和限制。用户同时要今天一餐与未来整周时，今天这一餐在此传日期、餐位、场景和 standalone_quote，未来七天另用 full_week。",
             obj({"components": {"type": "array", "items": component}, "constraints": {"type": "array", "items": constraint},
                  "scene": meal["scene"], "date": meal["date"], "meal_slot": meal["meal_slot"],
                  "standalone_quote": {"type": "string", "minLength": 1, "maxLength": 400,
                                       "description": "仅在用户还要求周计划以外的一餐时，引用本轮用户提出该单餐的原话。普通试算请省略。"}},
                 ("components", "constraints"))),
        tool("apply_scoped_meal_revision", "仅调整或补记指定日期一餐。省略 scene 沿用原场景，省略食材可只改时间或补记原餐实付。",
             obj({**common, **meal, "portion_changes": {
                 "type": "array", "minItems": 1, "maxItems": 24,
                 "description": "仅更正原餐中的指定配料，不填 components。grams 为实吃克数，fraction 为原量乘数，二选一，0 表示没吃。replace_with 可换食材。",
                 "items": obj({"food_id": {"type": "string"}, "replace_with": {"type": "string"},
                               "grams": {"type": "number", "minimum": 0, "maximum": 3000},
                               "fraction": {"type": "number", "minimum": 0, "maximum": 8}}, ("food_id",))}},
                 ("date", "meal_slot", "authorization_quote"))),
    ]
    if blackboard_context is not None:
        # 无运行上下文的离线工具列表只提供本地能力。单兵入口也会传空黑板。
        definitions.extend(reference_tool_definitions())
        if _ask_only(blackboard_context):
            # 续聊可能只接着一次问候或暂缓选择。未交付餐单时没有可查的餐位。
            basis = blackboard_context.memory_hints.get("follow_up_meal_basis")
            if (_continued_meals(blackboard_context) and
                    (not _follow_up(blackboard_context) or isinstance(basis, dict) and basis.get("meals"))):
                definitions.append(tool("lookup_meal_plan", "只读查询已核算餐单。默认一天，最多七天。",
                    obj({"start_date": meal["date"], "days": {"type": "integer", "minimum": 1, "maximum": 7}},
                        ("start_date",))))
            return [t for t in definitions if t["name"] in {
                "lookup_meal_plan", "lookup_food_facts", "validate_nutrition_constraints",
                "estimate_energy_needs", "search_health_references"}]
        if (_follow_up(blackboard_context) and not current_conflicts(blackboard_context)
                and any(c.target_expert == ExpertId.NUTRITIONIST for c in blackboard_context.active_conflicts)):
            # 失效的协作指令不能转成一次用户授权写入。
            return [item for item in definitions if item["name"] in {"lookup_food_facts", "validate_nutrition_constraints"}]
    edit = _meal_time_edit(blackboard_context)
    if edit is not None:
        if not edit or not include_revision:
            return []
        fields = {k: {**meal[k], "enum": [edit[k]]} for k in ("date", "meal_slot")}
        fields.update(start_time=meal["start_time"], end_time=meal["end_time"],
                      authorization_quote=common["authorization_quote"])
        return [tool("apply_scoped_meal_revision", "仅修改指定餐位的起止时间。授权引文只取本次用户补充。",
                     obj({**fields, "source_index": source["source_index"]}, fields))]
    if not current_conflicts(blackboard_context):
        scope = {}
        if _pending_period(blackboard_context):
            include_revision = False
        elif _continued_meals(blackboard_context):
            revision = next(item for item in definitions if item["name"] == "apply_scoped_meal_revision")
            revision["parameters"]["properties"]["scene_exception_quote"] = {
                "type": "string", "minLength": 1, "maxLength": 400,
                "description": "仅在用户本轮明确指定这一餐改换场景时，引用连续原话。只对指定日期、餐次和新场景生效。"
                               "保留原场景规则、时段、预算、锁定和忌口，省略 constraints。"}
            definitions.append(tool("lookup_meal_plan",
                "只读查询已排餐次、克数、餐时、估价及当日合计。start_date 起最多七天，默认一天。",
                obj({"start_date": meal["date"], "days": {"type": "integer", "minimum": 1, "maximum": 7}},
                    ("start_date",))))
            scope = {"targets": {"type": "array", "minItems": 1, "maxItems": 21, "uniqueItems": True,
                                 "items": obj({"date": meal["date"], "meal_slot": meal["meal_slot"]},
                                              ("date", "meal_slot"))},
                     "full_week": {"type": "boolean"}, "full_period": {"type": "boolean"}}
        definitions.append(tool("declare_nutrition_intent",
            "咨询可选 answer_only。需要排餐且用户还没指定周期时用 choose_period 显示快捷选择，不提交餐单。"
            + ("修改请用 revise，先列出本轮全部 targets。只有明确重排全部日期才用 full_period=true。" if scope else ""),
            obj({"action": {"type": "string", "enum": ["answer_only", "revise", "choose_period"]}, **source, **scope,
                 "constraints": {"type": "array", "items": constraint,
                                 "description": "仅在首次 choose_period 时保留本轮新增的长期限制，不能撤回或覆盖旧条件。"}},
                ("action", "quote"))))
    if not collaboration_mode(blackboard_context):
        return [item for item in definitions if include_revision or item["name"] != "apply_scoped_meal_revision"]
    if current_conflicts(blackboard_context):
        selected = [item for item in definitions if item["name"] in {"lookup_food_facts", "validate_nutrition_constraints"}]
        properties = {"conflict_ids": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string"}},
            "date": meal["date"], "meal_index": {"type": "integer", "minimum": 0},
            "expected_start_time": meal["start_time"], "expected_end_time": meal["end_time"],
            "new_start_time": meal["start_time"], "new_end_time": meal["end_time"],
            "fixed_schedule_index": {"type": "integer", "minimum": 0},
            "components": meal["components"], "scene": meal["scene"], "preparation": meal["preparation"],
            "reason": {"type": "string", "minLength": 1}}
        selected.append(tool("apply_scoped_meal_revision", "仅按当前OPEN定向反馈改指定餐位。先核对原版本、日期索引、时段及真实重叠；纯移时保留所有费用营养。失败保留原方案。", obj(properties, ("conflict_ids", "date", "meal_index", "expected_start_time", "expected_end_time", "reason"))))
    else:
        selected = [item for item in definitions if item["name"] != "apply_scoped_meal_revision"]
        selected.append(tool("explain_planning_limit",
            "仅在急症风险、需要临床确认、物理不可行要求或确属非排餐咨询时说明不能安全排餐的依据；普通缺偏好或菜单应采用保守假设排餐。",
            obj({"kind": {"type": "string", "enum": ["urgent_safety", "clinical_confirmation", "physically_infeasible", "consultation_only", "out_of_scope"]},
                 "reason": {"type": "string", "minLength": 1}, **source}, ("kind", "reason", "quote"))))
    return selected


def _meal_calendar(profile, days):
    """按本次真实餐位重新投影占用，早先的默认窗口不限制本轮查询。"""
    from core.commissions import solo_turn
    dialog = solo_turn.get()
    if not dialog or not dialog.get("agenda"):
        return profile
    from core.agenda import occupied_profile
    return occupied_profile(profile, dialog["agenda"], own_kinds=("meal",), extra_dates=set(days))


def _period_submission(args, profile, plan, flexible, sources, risk):
    days, slots = period_window(args, profile, plan.daily_plans, flexible)
    profile = _meal_calendar(profile, days)
    if not args.get("rotation") and not args.get("meals"):
        raise ValueError("请在 rotation 中提供候选，或在 meals 中写入每一个指定餐次。")
    prior = plan.planning_audit
    proposed = _empty_artifact(profile.model_copy(update={"plan_start_date": days[0], "plan_days": len(days)}))
    proposed.planning_audit = _compact_provenance(prior)
    audit = proposed.planning_audit
    audit.pop("repeat_source", None)
    if args.get("repeat_quote"):
        audit["repeat_source"] = _source(args["repeat_quote"], sources.index(profile.raw_text), sources)
    if sorted(plan.daily_plans) != days:
        audit["window_change"] = {"before": sorted(plan.daily_plans), "after": days}
    for key, day in proposed.daily_plans.items():
        day.baseline_tdee_kcal = (audit.get("energy_estimate") or {}).get("baseline_tdee_kcal")
        old = plan.daily_plans.get(key)
        if old is not None:
            day.meals = [m.model_copy(deep=True) for m in old.meals if getattr(m, "meal_slot", None) in slots]
            if getattr(old, "payment_groups", []):
                day.payment_groups = [dict(group) for group in old.payment_groups]
    checked = _constraints(profile, proposed, args.get("constraints", []), sources, requested_slots=slots)
    facts, _, _, budget, _ = checked
    # 覆盖旧计划时，即使缩小周期也不能静默移除仍有效的锁餐。
    for key, day in plan.daily_plans.items():
        if key not in proposed.daily_plans and getattr(day, "payment_groups", []):
            raise ValueError("缩短日期范围不能移除已核验的合并支出。")
        for old in day.meals:
            slot = getattr(old, "meal_slot", None)
            if key in proposed.daily_plans and slot in slots:
                continue
            if (getattr(old, "locked", False) or getattr(old, "recorded", False)
                    or any(f["kind"] == "lock" and _applies(f, key, slot) for f in facts)):
                raise ValueError("缩短计划会移除已锁定餐位，请先核对该餐。")
    values = dict(args)
    if "prior_spend" not in values:
        values["prior_spend"] = [row for d in proposed.daily_plans.values() for row in getattr(d, "payment_groups", [])]
    if "inventory" not in args and prior.get("inventory"):
        values["inventory"] = prior["inventory"]
    limits = [budget] if budget is not None else []
    limits.extend(f["hard_budget_rmb"] for f in facts if "meal_slots" in f and f["meal_slots"] == slots
                  and f.get("date") in proposed.daily_plans)
    meals, inventory = compose_period(values, profile, proposed, slots, facts, risk, min(limits, default=None), sources,
                                      components=_components, make_meal=_make_meal, applies=_applies)
    audit.update(meal_slots=slots, inventory=inventory)
    return proposed, meals, checked


@catalog_snapshot()
def execute_tool(name: str, args: dict[str, Any], profile: UserHealthProfile, plan: NutritionArtifact,
                 source_texts: list[str] | None = None, *,
                 allow_plan_window_change: bool = False, blackboard_context: BlackboardContext | None = None) -> tuple[dict[str, Any], NutritionArtifact]:
    edit = _meal_time_edit(blackboard_context)
    if edit and source_texts is None:
        source_texts = user_sources(profile, blackboard_context.memory_hints.get("conversation_history"))
    sources = [profile.raw_text] if source_texts is None else list(source_texts)
    if any(not isinstance(text, str) for text in sources):
        raise ValueError("source_texts must contain user source strings")
    collaborative = collaboration_mode(blackboard_context)
    if not isinstance(getattr(plan, "planning_audit", None), dict):
        plan = plan.model_copy(deep=True)
        plan.planning_audit = dict(_empty_artifact(profile).planning_audit)
    definitions = {item["name"]: item for item in tool_definitions(blackboard_context)}
    if edit is not None:
        if not edit or safety_alerts(profile.raw_text, {}):
            raise ValueError("本次移时缺少有效的原餐或授权，不能修改餐单。")
        change = blackboard_context.memory_hints["team_assignment"]["latest_user_change"]
        index = sources.index(change) if change in sources else None
        if (index is None or name not in definitions or not isinstance(args, dict)
                or set(args) - definitions[name]["parameters"]["properties"].keys()
                or any(args.get(k) != edit[k] for k in ("date", "meal_slot"))
                or args.get("source_index", index) != index):
            raise ValueError(f"只能引用本次补充，修改 {edit['date']} {SLOT_LABELS[edit['meal_slot']]}的起止时间。")
        args = {"source_index": index, **args}
    if name not in definitions or not isinstance(args, dict):
        raise ValueError("Unknown nutrition tool or invalid arguments")
    schema = definitions[name]["parameters"]
    if set(args) - set(schema["properties"]) or any(key not in args for key in schema.get("required", ())):
        raise ValueError("Unknown or missing required tool arguments")
    if name == "search_health_references":
        return execute_reference_tool(name, args), plan
    if "alternatives" in args:
        options, requested = args["alternatives"], args.get("meals")
        if (name != "calculate_meal_or_plan" or args.get("scope") != "single_meal"
                or not isinstance(options, list) or not 1 <= len(options) <= 3
                or not isinstance(requested, list) or len(requested) != 1 or not isinstance(requested[0], dict)
                or "components" not in requested[0] or {"actual", "dish_name"}.intersection(requested[0])
                or requested[0].get("meal_kind", "catalog") != "catalog"
                or any(not isinstance(o, dict) or "components" not in o or set(o) - {"components", "preparation"}
                       for o in options)):
            raise ValueError("备选只能用于同一餐位、同一场景的普通规划，不能替代指定菜品或实吃记录。")
        # 全部候选从同一份原餐和原始约束独立核算，失败尝试不能污染后一项。
        base = {k: v for k, v in args.items() if k != "alternatives"}
        shared = {k: v for k, v in requested[0].items() if k not in {"components", "preparation"}}
        last, problem = None, None
        for index, meal in enumerate([requested[0], *({**shared, **o} for o in options)]):
            try:
                outcome, updated = execute_tool(name, dict(base, meals=[meal]), profile, plan, sources,
                    allow_plan_window_change=allow_plan_window_change, blackboard_context=blackboard_context)
            except ValueError as exc:
                problem = exc
                continue
            last = (outcome, updated)
            if outcome.get("status") == "calculated":
                outcome["selected_candidate"] = index
                return last
        if last is not None:
            return last
        raise ValueError(f"所有候选均未通过核对。{problem}")
    plan = bind_menu(plan, blackboard_context, args.get("memory_foods"))
    if "quick_receipt" in args and (type(args["quick_receipt"]) is not bool or
                                    args["quick_receipt"] and args.get("scope") != "single_meal"):
        raise ValueError("快速回执仅适用于单餐。")
    # Give the exact offending indices before historical no-op assertions are removed.
    _validate_service_windows(args.get("constraints"))
    if not collaborative:
        plan = _restore_energy_baseline(plan, sources)
    continued = _continued_meals(blackboard_context)
    # 上轮仅答疑或安全停止时也不得拿历史原话授权本轮新建餐单。
    current_index = sources.index(profile.raw_text) if not edit and (continued or _expert_thread(blackboard_context)) else None
    if name == "lookup_meal_plan":
        first, count = args["start_date"], args.get("days", 1)
        keys = sorted(plan.daily_plans)
        if first not in keys or type(count) is not int or not 1 <= count <= 7:
            raise ValueError(f"可查日期为 {keys[0]} 到 {keys[-1]}，单次查询 1–7 天。")
        chosen = keys[keys.index(first):keys.index(first) + count]
        if not any(plan.daily_plans[k].meals for k in chosen):
            return {"status": "empty", "days": {},
                    "note": "本次可查范围内没有可用餐次。未定稿或暂停的餐单不在查询范围，勿要求用户补交系统原稿。"}, plan
        return {"status": "found", "period_summary": plan.planning_audit.get("period_summary"),
                "days": {k: plan.daily_plans[k].model_dump(mode="json") for k in chosen}}, plan
    if name == "declare_nutrition_intent":
        reference = _source(args["quote"], args.get("source_index", current_index), sources)
        declaration = {"status": "declared", "action": args["action"], **reference}
        if args["action"] not in {"answer_only", "revise", "choose_period"}:
            raise ValueError("Unknown nutrition intent")
        if args["action"] == "revise" and _pending_period(blackboard_context):
            raise ValueError("尚无餐单，无须修改授权。请用本轮用户原话提交首版。")
        if args.get("constraints") and args["action"] != "choose_period":
            raise ValueError("修改限制请随餐次一起核验。")
        if args["action"] == "choose_period":
            if (args.get("targets") or args.get("full_week") or args.get("full_period")
                    or reference["source_index"] != sources.index(profile.raw_text)
                    or plan.planning_audit.get("changed_meals") or plan.planning_audit.get("turn_intent")):
                raise ValueError("本轮已提交餐次或限定修改目标，不能同时改选周期。")
            if profile.plan_days and not any(day.meals for day in plan.daily_plans.values()):
                raise ValueError(f"用户已选择 {profile.plan_days} 天，请直接按指定范围排餐。")
            candidate = plan.model_copy(deep=True)
            if args.get("constraints"):
                old = {f["constraint_id"] for f in candidate.planning_audit.get("constraint_facts", [])}
                if (any(day.meals for day in plan.daily_plans.values()) or any(
                        row.get("action", "assert") != "assert" or row.get("constraint_id") in old
                        or row.get("date") or row.get("kind") == "lock" or row["quote"] not in profile.raw_text
                        for row in args["constraints"])):
                    raise ValueError("选择周期时仅保留本轮新增的长期条件。")
                facts, events, _, budget, pending = _constraints(profile, plan, args["constraints"], sources)
                candidate.planning_audit.update(constraint_facts=facts, constraint_events=events,
                                                 daily_budget_rmb=budget, unresolved_constraints=pending)
            candidate.planning_audit.update(period_choice_required=True, turn_intent=declaration)
            return {**declaration, "period_choice_required": True}, candidate
        if continued:
            if reference["source_index"] != current_index:
                raise ValueError("修改意图只能引用本轮用户原话。")
            targets = args.get("targets", [])
            if any(item["date"] not in plan.daily_plans or item["meal_slot"] not in SLOTS for item in targets):
                raise ValueError("请指定当前计划内的有效餐次。")
            full = args.get("full_period", False)
            week = args.get("full_week", False)
            if week and (len(plan.daily_plans) != 7 or full):
                raise ValueError("full_week 仅适用于整份七日计划。")
            if (targets and (week or full)) or (args["action"] == "answer_only" and (targets or week or full)):
                raise ValueError("请选择仅咨询、指定餐位或整体重排中的一项。")
            declaration.update(targets=targets, full_week=week, full_period=full)
            plan = plan.model_copy(deep=True)
            if plan.planning_audit.get("changed_meals"):
                raise ValueError("请先声明本轮修改范围，再提交餐次。")
            if "turn_intent" in plan.planning_audit and plan.planning_audit["turn_intent"] != declaration:
                raise ValueError("本轮已确定修改范围，不能自动扩大。")
            plan.planning_audit["turn_intent"] = declaration
        elif args["action"] == "answer_only":
            plan = plan.model_copy(deep=True)
            plan.planning_audit["turn_intent"] = declaration
        if continued and args["action"] == "answer_only" and profile.fixed_schedule:
            # Let the expert refer to the same half-open calendar check used for publication.
            from core.conflict_review import menu_collisions
            conflicts = sorted({(c.day, c.meal_index) for c in menu_collisions(plan, profile)})
            return {**declaration, "schedule_conflicts": [
                {"date": key, "meal_slot": getattr(plan.daily_plans[key].meals[i], "meal_slot", None),
                 "start_time": plan.daily_plans[key].meals[i].start_time} for key, i in conflicts[:8]],
                "conflicting_meal_count": len(conflicts),
                "note": "只以上述实算重叠为准，首尾相接不算撞餐。行动专家会核实并反馈，无需自行改餐。"}, plan
        return declaration, plan
    if name == "explain_planning_limit":
        reference = _source(args["quote"], args.get("source_index"), sources)
        candidate = plan.model_copy(deep=True)
        candidate.planning_audit["planning_limit"] = {"kind": args["kind"], "reason": args["reason"], **reference}
        return {"status": "limited", "kind": args["kind"], "reason": args["reason"]}, candidate
    if collaborative and not edit and name == "apply_scoped_meal_revision":
        facts, _, _, _, _ = _constraints(profile, plan, [], sources)
        # 仅兼容旧离线协议的移时豁免。交互任务或已标记的冲突不构成解锁授权。
        collision_targets = set()
        for conflict in current_conflicts(blackboard_context):
            if conflict.conflict_id not in args.get("conflict_ids", []):
                continue
            if getattr(getattr(conflict, "code", None), "value", getattr(conflict, "code", None)) != "SCHEDULE_COLLISION":
                continue
            if (getattr(conflict, "transition", None) is not None or getattr(conflict, "locked_meal", False)
                    or "team_assignment" in blackboard_context.memory_hints or _follow_up(blackboard_context)):
                continue
            try:
                position = locator(conflict, profile)
            except ValueError:
                position = None
            if position is not None:
                collision_targets.add((position[0], position[1]))
        target = (args.get("date"), args.get("meal_index"))
        target_is_collided = target in collision_targets and "components" not in args and "scene" not in args
        revision_plan = plan
        restore_locked = False
        if target_is_collided:
            day_meals = plan.daily_plans[target[0]].meals
            if not 0 <= target[1] < len(day_meals):
                raise ValueError("Conflict meal index is outside the current plan")
            target_slot = getattr(day_meals[target[1]], "meal_slot", SLOTS[target[1]] if target[1] < 3 else None)
            facts = [fact for fact in facts
                     if not (fact.get("kind") == "lock" and _applies(fact, target[0], target_slot))]
            if getattr(day_meals[target[1]], "locked", False):
                revision_plan = plan.model_copy(deep=True)
                revision_plan.daily_plans[target[0]].meals[target[1]].locked = False
                restore_locked = True
        outcome, revised = apply_revision(args, profile, revision_plan, blackboard_context, facts=facts,
            risk=risk_food_constraints(blackboard_context), sources=sources, make_meal=_make_meal,
            check_meal=_check_meal_constraints, recalculate=_recalculate_days)
        if restore_locked:
            revised.daily_plans[target[0]].meals[target[1]].locked = True
            for change in outcome.get("changed_meals", []):
                change["before"]["locked"] = True
                change["after"]["locked"] = True
        return outcome, revised
    if name == "lookup_food_facts":
        query = args["query"]
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 80:
            raise ValueError("query must contain 1 to 80 characters")
        query, grams = query.strip().lower(), _number(args.get("grams", 100), "grams", positive=True, maximum=3000)
        matches = [row for row in load_foods().values() if query == row["food_id"].lower() or query in row["name"].lower()]
        return {"status": "found" if matches else "not_found", "query": query, "items": [{"food_id": row["food_id"], "name": row["name"], "grams": grams,
            "nutrients_per_100g": row["nutrients_per_100g"], "nutrition_for_grams": {key: None if value is None else round(value * grams / row["basis_g"], 2) for key, value in row["nutrients_per_100g"].items()},
            "restriction_tags": row["restriction_tags"], "source_id": row["source_id"],
            "state": row["state"], "weight_basis": row["weight_basis"], "preparation_note": preparation_note(row),
            "price_per_edible_100g": load_prices()[row["food_id"]]["rmb_per_edible_100g"],
            "price_type": load_prices()[row["food_id"]]["price_type"],
            "price_source_id": load_prices()[row["food_id"]]["source_id"]} for row in matches[:5]],
            "scene_factors": load_scene_factors()}, plan
    if name == "estimate_energy_needs":
        if not isinstance(args["special_population"], bool):
            raise ValueError("special_population must be boolean")
        inputs = {key: args.get(key, getattr(profile, key)) for key in ("age", "sex", "height_cm", "weight_kg")}
        inputs["special_population"] = args["special_population"]
        activity, levels, allowed = args.get("activity_level"), args.get("activity_levels"), ACTIVITY_LABELS
        if activity is not None and (not isinstance(activity, str) or activity not in allowed):
            raise ValueError("Unknown activity_level")
        if levels is not None and (not isinstance(levels, list) or not levels or any(not isinstance(level, str) or level not in allowed for level in levels)):
            raise ValueError("Unknown activity_levels")
        if activity is not None and levels is not None:
            raise ValueError("Use one activity_level or a conditional range")
        basis = args.get("activity_basis", "unknown")
        if not isinstance(basis, str) or basis not in ACTIVITY_BASES:
            raise ValueError("Unknown activity_basis")
        basis_source = (_source(args.get("basis_quote"), args.get("source_index"), sources)
                        if basis != "unknown" else None)
        level_source = (_source(args.get("activity_quote"), args.get("activity_source_index"), sources)
                        if "activity_quote" in args or "activity_source_index" in args else None)
        value = None
        if activity is not None:
            value, note = estimate_eer(**inputs, activity_level=activity)
            low = high = value
        else:
            low, high, note = estimate_eer_range(**inputs, activity_levels=levels)
        source = load_sources().get("HEALTH_CANADA_EER_2023", {})
        outcome = {"status": "estimated" if low is not None else "unavailable", "eer_kcal_per_day": value,
            "conditional_range_kcal_per_day": [low, high] if low is not None else None, "inputs": {**inputs, "activity_level": activity, "activity_levels": levels},
            "note": note, "source_id": "HEALTH_CANADA_EER_2023", "source_url": source.get("url"), "source_verified": source.get("verification_status") == "verified" and source.get("usable_for_estimation") is True,
            "activity_basis": basis, "activity_basis_source": basis_source,
            "activity_level_source": level_source,
            "activity_basis_verification": "user_source_membership_only; semantics_interpreted_by_model",
            "activity_includes_exercise": {"unknown": None, "includes_exercise": True, "non_training_daily_activity": False}[basis],
            "weight_loss_deficit_applied": False}
        candidate = plan.model_copy(deep=True)
        candidate.planning_audit["energy_estimate"] = outcome
        candidate = _restore_energy_baseline(candidate, sources)
        return candidate.planning_audit["energy_estimate"], candidate
    risk = risk_food_constraints(blackboard_context)
    if name == "validate_nutrition_constraints":
        standalone = None
        if "standalone_quote" in args:
            if not all(args.get(key) for key in ("date", "meal_slot", "scene")):
                raise ValueError("独立餐核算需要 date、meal_slot 和 scene。")
            standalone = _source(args["standalone_quote"], sources.index(profile.raw_text), sources)
        facts, _, _, budget, unresolved = _constraints(
            profile, plan, args["constraints"], sources, extra_date=args.get("date"))
        errors = []
        try:
            _check_meal_constraints({"components": args["components"], "scene": args.get("scene", "home"), "date": args.get("date"), "meal_slot": args.get("meal_slot")}, facts, risk)
        except ValueError as exc:
            errors.append(str(exc))
        subtotal = calculation = None
        if not errors:
            calculation = calculate_components(args["components"], args.get("scene", "home"))
            subtotal = calculation["cost_rmb"]
            if args.get("date") in plan.daily_plans:
                actual_day = plan.daily_plans[args["date"]]
                pair = combined_cost(facts, args["date"], actual_day,
                                     trial=(args.get("meal_slot"), calculation["cost_rmb"]))
                if pair and args.get("meal_slot") in pair["meal_slots"] and pair["passed"] is not True:
                    errors.append(f"试算后两餐估价未通过合计 {pair['limit_rmb']:g} 元的上限。")
                known = [meal.cost_rmb for meal in actual_day.meals
                         if getattr(meal, "meal_slot", None) != args.get("meal_slot") and meal.cost_rmb is not None]
                for group in getattr(actual_day, "payment_groups", []):
                    if args.get("meal_slot") in group["meal_slots"]:
                        errors.append("已计入合并实付，不能再次试算为新增费用。")
                    known.append(group["amount_rmb"])
                if known:
                    subtotal = round(sum(known) + (subtotal or 0), 2)
            if (not (args.get("date") and args.get("meal_slot"))
                    and any("meal_slots" in fact for fact in facts)):
                errors.append("已有两餐合计限额，试算替换请明确原日期和餐位。")
            if budget is not None and subtotal is not None and subtotal > budget:
                errors.append("Known meal costs exceed the unchanged daily budget")
            limit = slot_limit(facts, args.get("date"), args.get("meal_slot"))
            if limit is not None and (calculation["cost_rmb"] is None or calculation["cost_rmb"] > limit):
                errors.append(f"这餐的估价未通过单餐 {limit:g} 元的上限。")
        return {"status": "rejected" if errors else "unverified" if unresolved or risk["unmapped"] else "passed",
                "violations": errors, "known_cost_subtotal_rmb": subtotal, "calculation": calculation,
                "standalone_source": standalone, "unresolved_constraints": [*unresolved, *risk["unmapped"]],
                "hard_daily_budget_rmb": budget, "constraint_facts": facts, "risk_constraints": risk}, plan
    source = _source(args.get("authorization_quote"), args.get("source_index", current_index), sources)
    if name == "apply_scoped_meal_revision" and "scene" not in args:
        selected_day = plan.daily_plans.get(args["date"])
        origin = [m for m in getattr(selected_day, "meals", [])
                  if getattr(m, "meal_slot", None) == args["meal_slot"]]
        if len(origin) != 1 or not getattr(origin[0], "scene", None) or "scene_exception_quote" in args:
            raise ValueError("原餐场景无法唯一确认，或申请了临时例外，请给出明确的场景。")
        args = dict(args, scene=origin[0].scene)
    resolved = set()
    if current_index is not None and args.get("constraints"):
        changes, resolved = _new_constraints(args["constraints"], plan, profile, current_index, sources)
        args = {**args, "constraints": changes}
    # 初次排餐可不注册修订工具；餐项字段取计算工具，避免依赖隐藏工具。
    meal_keys = ({"date", "meal_slot", "scene", "start_time", "end_time"} if edit else
                 set(definitions["calculate_meal_or_plan"]["parameters"]["properties"]["meals"]["items"]["properties"]))
    meals, scope = ([{key: value for key, value in args.items() if key in meal_keys}], "single_meal") if name == "apply_scoped_meal_revision" else (args.get("meals"), args.get("scope"))
    # 用户选择的餐位只能收窄常规改餐范围。已登记的调度冲突由上面的专用工具另行核验。
    assignment = (blackboard_context.memory_hints.get("team_assignment") or {}) if blackboard_context else {}
    ref = assignment.get("reply_context") or {}
    if ref.get("state") == "published" and (focus := ref.get("meal")):
        if (focus.get("pending") or assignment.get("ask_only") or scope != "single_meal"
                or not isinstance(meals, list) or len(meals) != 1 or not isinstance(meals[0], dict)
                or any(meals[0].get(k) != focus.get(f) for k, f in (("date", "date"), ("meal_slot", "slot")))
                or source["source_index"] != (current_index if current_index is not None else sources.index(profile.raw_text))):
            raise ValueError("只能按本轮用户原话修改引用定位的一餐，不能改动其他餐次或沿用旧授权。")
    if plan.planning_audit.get("period_choice_required"):
        raise ValueError("选择周期后再提交，需要用户的本轮授权。")
    if plan.planning_audit.get("turn_intent", {}).get("action") == "answer_only":
        raise ValueError("仅咨询时不能写入餐单。")
    if scope != "period" and any(k in args for k in ("rotation", "period_days", "calendar_months", "meal_slots", "start_date", "repeat_quote")):
        raise ValueError("周期参数只能用于 scope=period。")
    if scope == "full_week" and profile.plan_days not in (None, 7):
        raise ValueError(f"当前范围是 {profile.plan_days} 天，请用 scope=period 覆盖指定日期。")
    if (scope in ("single_meal", "single_day") and profile.plan_days and profile.plan_days > 1
            and not any(day.meals for day in plan.daily_plans.values())):
        raise ValueError("已明确多日周期，请用 period 和所需 meal_slots 提交整个范围。")
    window_plan = plan
    validated = None
    if scope == "period":
        window_plan, meals, validated = _period_submission(args, profile, plan, allow_plan_window_change, sources, risk)
    if scope == "full_week" and isinstance(meals, list) and all(isinstance(item, dict) for item in meals):
        proposed = sorted({item.get("date") for item in meals if isinstance(item.get("date"), str)})
        current = sorted(plan.daily_plans)
        if proposed != current:
            if allow_plan_window_change is not True:
                return {"status": "rejected", "reason": "plan_window_mismatch",
                        "fixed_start_date": current[0], "requested_dates": proposed,
                        "message": "Public invocation must preserve the caller's plan_start_date."}, plan
            if len(proposed) != 7:
                raise ValueError("A requested full-week window requires exactly seven dates")
            start = date.fromisoformat(proposed[0])
            if proposed != [(start + timedelta(days=i)).isoformat() for i in range(7)]:
                raise ValueError("The requested full-week dates must be consecutive")
            # B's conversation facade opts in. Never modify the caller's profile.
            window_plan = _empty_artifact(profile.model_copy(update={"plan_start_date": proposed[0]}))
            window_plan.planning_audit = plan.model_copy(deep=True).planning_audit
            window_plan.planning_audit["window_change"] = {"before": current, "after": proposed}
            baseline = plan.planning_audit.get("energy_estimate", {}).get("baseline_tdee_kcal")
            for day in window_plan.daily_plans.values():
                day.baseline_tdee_kcal = baseline
    _validate_scope(scope, meals, window_plan)
    if _expert_thread(blackboard_context):
        from core.commissions import solo_turn
        allowed = (solo_turn.get() or {}).get("meal_slots")
        if allowed and any(m["meal_slot"] not in allowed for m in meals):
            raise ValueError("本轮只授权这些餐次：" + "、".join(allowed) + "。请收窄范围后重新核算。")
        if scope != "period":
            profile = _meal_calendar(profile, window_plan.daily_plans)
    inventory = None
    if "inventory" in args and scope != "period":
        if (scope != "single_meal" or meals[0].get("scene") != "home"
                or any(day.meals for day in plan.daily_plans.values())):
            raise ValueError("单餐余料只能在首次安排居家一餐时填写，不能改写原计划库存。")
        inventory = _components(args["inventory"])
        if len({part["food_id"] for part in inventory}) != len(inventory):
            raise ValueError("同种余料请合并克数后提交。")
    payments = []
    if "prior_spend" in args:
        payments = check_payment_groups(args["prior_spend"], [profile.raw_text], {m["date"] for m in meals})
        current_payments = [row for d in plan.daily_plans.values() for row in getattr(d, "payment_groups", [])]
        if (any(day.meals for day in plan.daily_plans.values()) and payments != current_payments
                and not plan.planning_audit.get("turn_intent", {}).get("full_period")):
            raise ValueError("已有餐单的支出请用对应日期餐次的 actual 补记，不能改写未授权餐次。")
    if name == "apply_scoped_meal_revision" and not any(
            getattr(m, "meal_slot", None) == args["meal_slot"] for m in plan.daily_plans[args["date"]].meals):
        raise ValueError("当前计划在指定 date 没有该餐位，不能把新增餐位当成替换。")
    # 约束日期以最终选定的窗口为准，默认空窗口不代表用户本轮授权范围。
    facts, events, _, budget, unresolved = validated or _constraints(
        profile, window_plan, args.get("constraints", []), sources,
        requested_slots=[row["meal_slot"] for row in meals])
    if current_index is not None:
        if source["source_index"] != current_index:
            raise ValueError("改餐授权必须出自本轮用户原话。")
        known = {fact["constraint_id"]: fact for fact in plan.planning_audit.get("constraint_facts", [])}
        for index, item in enumerate(args.get("constraints", [])):
            modifies = (item.get("action") == "retract" or item.get("constraint_id") in known
                        or item.get("kind") in {"budget", "lock"})
            if (index not in resolved and (_follow_up(blackboard_context) or modifies)
                    and (item.get("source_index", current_index) != current_index
                         or item["quote"] not in profile.raw_text)):
                raise ValueError("更改原有条件需要本轮用户原话。原条件自动沿用，请省略重复的 constraints，保留本轮授权。")
            old_fact = known.get(item.get("constraint_id"))
            if (old_fact and old_fact["kind"] in HARD_KINDS | {"lock"}
                    and item.get("action") != "retract" and item.get("kind") != old_fact["kind"]):
                raise ValueError("不能用不同类型的条件覆盖既有禁忌或锁定餐位。")
        if _follow_up(blackboard_context) and profile.daily_budget_rmb is not None and budget != profile.daily_budget_rmb:
            raise ValueError("提交的预算与当前画像不一致。")
        if any(day.meals for day in plan.daily_plans.values()):
            intent = plan.planning_audit.get("turn_intent", {})
            requested = {(item["date"], item["meal_slot"]) for item in meals}
            targets = {(row["date"], row["meal_slot"]) for row in intent.get("targets", [])}
            prior_edits = {(row["date"], row["meal_slot"]) for row in plan.planning_audit.get("changed_meals", [])}
            outside_scope = not requested <= targets if targets else len(requested | prior_edits) > 1
            # 首次生成的未通过草案允许原范围重算。复用旧轮、扩大日期或餐位仍须显式授权。
            retry = (((_expert_thread(blackboard_context) and not continued) or _pending_period(blackboard_context))
                     and not intent and plan.planning_audit.get("validation_status") == "needs_revision"
                     and plan.planning_audit.get("requested_scope") == scope
                     and requested == {(key, meal.meal_slot) for key, day in plan.daily_plans.items()
                                       for meal in day.meals})
            if (scope == "period" and (set(window_plan.daily_plans) != set(plan.daily_plans)
                    or any((key, m.meal_slot) not in requested for key, day in plan.daily_plans.items() for m in day.meals))):
                outside_scope = True
            if not retry and not intent.get("full_week") and not intent.get("full_period") and outside_scope:
                raise ValueError("请仅提交已授权的餐位。修改多餐须先列出本轮用户指定的日期和餐次。")
    if "scene_exception_quote" in args:
        _record_scene_exception(args, source, facts, events, sources, current_index)
    if any(set(item) - meal_keys for item in meals):
        raise ValueError("Unknown meal field")
    replacements = []
    for index, item in enumerate(meals):
        try:
            if (args.get("quick_receipt") and item.get("scene") == "convenience"
                    and not item.get("actual") and any(p.get("food_id") in {"tofu", "oil", "peanut"}
                                                       for p in item.get("components", []) if isinstance(p, dict))):
                raise ValueError("便利店快速点单请从即食区或店员可加热的熟食中选择，不能把原料当成现成餐食。")
            if "actual" in item:
                payment_evidence(item["actual"], [profile.raw_text])
            old = next((m for m in window_plan.daily_plans[item["date"]].meals
                        if getattr(m, "meal_slot", None) == item["meal_slot"]), None)
            if old is not None and getattr(old, "recorded", False):
                # 对已吃餐次更正份量时，保留原实付。不得把历史消费悄悄改回估价。
                if name != "apply_scoped_meal_revision" or item.get("meal_kind", "catalog") == "skipped":
                    raise ValueError("不能用排餐或留空覆盖已经记录的消费。")
                if "actual" not in item or "amount_rmb" not in item["actual"]:
                    item = dict(item, actual=old.actual)
            if old is not None and name == "apply_scoped_meal_revision":
                if "portion_changes" in args:
                    item = portion_edit(old, item, args["portion_changes"])
                elif (item.get("components") and old.scene == item["scene"] and old.meal_kind == "catalog"
                      and item.get("meal_kind", "catalog") == "catalog"
                      and [p["food_id"] for p in _components(item["components"])] == [p["food_id"] for p in old.components]):
                    item = {**getattr(old, "recipe", {}), **item}
                if ("components" not in item and item.get("meal_kind", old.meal_kind) == old.meal_kind
                        and old.scene == item["scene"]
                        and ("actual" in item or "start_time" in item or "end_time" in item)):
                    item = {**getattr(old, "recipe", {}), "meal_kind": old.meal_kind, **item}
                    if old.meal_kind == "catalog":
                        item["components"] = old.components
                if not {"start_time", "end_time"}.intersection(item):
                    item = dict(item, start_time=old.start_time, end_time=old.end_time)
            if current_index is not None and not {"start_time", "end_time"}.intersection(item):
                if old is not None:
                    # 换食材不应悄悄撤销上一轮已避开固定安排的时间。
                    item = dict(item, start_time=old.start_time, end_time=old.end_time)
            revision = name == "apply_scoped_meal_revision"
            if (revision or scope != "period" and _expert_thread(blackboard_context)) and item.get("meal_kind", "catalog") != "skipped":
                from tools.meal_revision import fixed_windows, overlap, window
                key, slot = item["date"], item["meal_slot"]
                span = window(key, item.get("start_time", TIMES[slot][0]), item.get("end_time", TIMES[slot][1]))
                for event, busy in zip(profile.fixed_schedule, fixed_windows(profile, key)):
                    if (revision or getattr(event, "agenda_id", None)) and overlap(span, busy):
                        raise ValueError(f"该餐与固定日程重叠，{key} {event.start_time}–{event.end_time} 已占用，请调整餐时。")
                if revision and any(overlap(span, window(key, old.start_time, old.end_time))
                       for old in window_plan.daily_plans[key].meals
                       if getattr(old, "meal_slot", None) != slot and getattr(old, "meal_kind", None) != "skipped"):
                    raise ValueError("该餐与其他餐次重叠，请核对餐时。")
            active_excluded = _check_meal_constraints(item, facts, risk)
            previously_verified = []
            if old is not None:
                previously_verified = [getattr(old, "actual", {}).get("quote", ""),
                                       getattr(old, "recipe", {}).get("dish_name", "")]
            replacements.append(_make_meal(item, active_excluded, [*sources, *previously_verified]))
        except _MealSceneConflict:
            raise
        except ValueError as exc:
            raise ValueError(f"arguments.meals[{index}]: {exc}") from exc
    candidate, changed = window_plan.model_copy(deep=True), []
    if inventory is not None:
        candidate.planning_audit["inventory"] = inventory
    is_revision = name == "apply_scoped_meal_revision" and any(day.meals for day in plan.daily_plans.values())
    if not is_revision:
        candidate.planning_audit["requested_scope"] = scope
    candidate.planning_audit.update(constraint_facts=facts, constraint_events=events, daily_budget_rmb=budget, unresolved_constraints=unresolved)
    candidate.planning_audit.update(upstream_risk=risk, unresolved_constraints=[*unresolved, *risk["unmapped"]])
    for group in payments:
        day = candidate.daily_plans[group["date"]]
        current = getattr(day, "payment_groups", [])
        day.payment_groups = [g for g in current if g["meal_slots"] != group["meal_slots"]] + [group]
    for meal in replacements:
        day = candidate.daily_plans[meal.date]
        old = next((current for current in day.meals if getattr(current, "meal_slot", None) == meal.meal_slot), None)
        if locked_slot(facts, day, meal.date, meal.meal_slot):
            meal.locked = True
        meal.budget_rmb = slot_limit(facts, meal.date, meal.meal_slot)
        meal.budget_passed = (meal.cost_rmb <= meal.budget_rmb
                              if meal.budget_rmb is not None and meal.cost_rmb is not None else None)
        if meal.meal_kind == "catalog":
            meal.serving = expected_serving(meal, facts, risk, candidate.planning_audit.get("inventory"),
                                            audit=candidate.planning_audit, day=day)
        if edit and meal != old.model_copy(update={"start_time": args["start_time"], "end_time": args["end_time"]}):
            raise ValueError("移时不能改变原餐的菜品、费用或其他内容。")
        if old is None or old.model_dump(mode="json") != meal.model_dump(mode="json"):
            prior_locks = {f["constraint_id"] for f in plan.planning_audit.get("constraint_facts", [])
                           if f.get("kind") == "lock" and _applies(f, meal.date, meal.meal_slot)}
            released = {f.get("constraint_id") for f in args.get("constraints", []) if f.get("action") == "retract"}
            if old is not None and (getattr(meal, "locked", False) or (getattr(old, "locked", False)
                                    and not (prior_locks and prior_locks <= released))):
                raise ValueError("The user locked this meal")
            changed.append({"date": meal.date, "meal_slot": meal.meal_slot, "before": old.model_dump(mode="json") if old else None, "after": meal.model_dump(mode="json")})
        if old is not None:
            day.meals[day.meals.index(old)] = meal
        else:
            day.meals.append(meal)
            day.meals.sort(key=lambda current: SLOTS.index(getattr(current, "meal_slot", meal.meal_slot)))
    for day_key, day in candidate.daily_plans.items():
        targets = [fact["target_kcal"] for fact in facts if fact["kind"] == "target" and fact.get("date") in (None, day_key)]
        if targets:
            day.daily_target_kcal = targets[-1]
        elif any(f["kind"] == "target" and f.get("date") in (None, day_key)
                 for f in plan.planning_audit.get("constraint_facts", [])):
            day.daily_target_kcal = None
    if not is_revision and scope != "period":
        candidate.planning_audit["meal_slots"] = [slot for slot in SLOTS if any(
            getattr(m, "meal_slot", None) == slot for day in candidate.daily_plans.values() for m in day.meals)]
    costs = _recalculate_days(candidate)
    changed_dates = [day for day in sorted(set(plan.daily_plans) | set(candidate.daily_plans))
                     if day not in plan.daily_plans or day not in candidate.daily_plans
                     or plan.daily_plans[day].model_dump(mode="json") != candidate.daily_plans[day].model_dump(mode="json")]
    candidate.planning_audit.update(scope="model_composed", source_reference=source,
        scope_basis="model_interpretation; source membership and structural bounds checked; semantic authorization not independently verified", changed_meals=changed, changed_dates=changed_dates)
    candidate.planning_audit.pop("meal_timing", None)
    timing = None
    if (replacements and all(m.meal_kind == "external" and not m.recorded for m in replacements)
            and name == "calculate_meal_or_plan"):
        timing = external_meal_time.receipt(profile, candidate, args, blackboard_context)
        if timing:
            candidate.planning_audit["meal_timing"] = timing
            for entry in candidate.daily_plans.values():
                entry.meals[0].foods = [external_meal_time.LABEL]
            for row in changed:
                row["after"]["foods"] = [external_meal_time.LABEL]
    return {"status": "needs_revision" if candidate.planning_audit["validation_status"] == "needs_revision" else "calculated", "draft_retained": True,
        **({"meal_timing": timing} if timing else {}),
        "complete": candidate.planning_audit["complete"], "verified": candidate.planning_audit["verified"], "budget_passed": candidate.planning_audit["budget_passed"], "daily_budget_rmb": budget,
        "daily_costs": costs, "daily_targets": candidate.planning_audit["daily_targets"], "constraint_violations": candidate.planning_audit["constraint_violations"], "unresolved_constraints": candidate.planning_audit["unresolved_constraints"],
        "period_summary": candidate.planning_audit["period_summary"], "from_rotation": bool(args.get("rotation")),
        "requested_scope": candidate.planning_audit.get("requested_scope"),
        "changed_meals": changed, "changed_dates": changed_dates, "meals": [meal.model_dump(mode="json") for meal in replacements]}, candidate


def _separate_submission(profile, plan, args, today):
    """首次排餐时，允许同轮的当天一餐和未来周期各自通过原工具校验。"""
    audit = plan.planning_audit
    if (not today or audit.get("uncommitted_constraint_update") or audit.get("turn_intent")
            or not (args.get("meals") or args.get("rotation"))):
        return plan, False
    scope, previous = args["scope"], audit.get("requested_scope")
    today_meal = (scope == "single_meal" and min(plan.daily_plans) > today and len(args["meals"]) == 1
                  and args["meals"][0]["date"] == today
                  and args["meals"][0].get("meal_kind", "catalog") == "catalog")
    # 续期时空窗口可已定位到未来。先算今天仍须走原目录工具，周单随后独立核验。
    before_week = (today_meal and audit.get("scope") == "no_plan_yet" and not audit.get("planning_limit")
                   and not any(day.meals for day in plan.daily_plans.values()))
    if not before_week and not audit.get("delivery_verified"):
        return plan, False
    separate = today_meal and previous in ("full_week", "period")
    if not before_week and not separate:
        if (scope not in ("full_week", "period") or previous != "single_meal"
                or (scope == "period" and args.get("start_date", profile.plan_start_date or today) <= today)
                or any(meal["date"] <= today for meal in args.get("meals", []))):
            return plan, False
        old = [meal for day in plan.daily_plans.values() for meal in day.meals]
        if len(old) != 1 or old[0].date != today or old[0].meal_kind != "catalog":
            return plan, False
    # 两次调用仍分别核对本轮原话、范围和全部适用约束。失败时原产物不动。
    draft_profile = profile.model_copy(update={"plan_start_date": today, "plan_days": 1}) if today_meal else profile
    draft = _empty_artifact(draft_profile)
    draft.planning_audit = plan.model_copy(deep=True).planning_audit
    draft.planning_audit.update(changed_meals=[], changed_dates=[])
    return draft, separate


def _standalone_receipts(plan, today, events):
    """只复核本轮真实工具调用中的当日配料，永不把周外一餐装进日合计。"""
    audit = plan.planning_audit
    has_meals = any(day.meals for day in plan.daily_plans.values())
    if (not today or audit.get("uncommitted_constraint_update") or audit.get("unresolved_constraints")
            or audit.get("planning_limit") or audit.get("turn_outcome") == "rejected"):
        return [], False
    if has_meals and (min(plan.daily_plans) <= today or audit.get("requested_scope") not in ("full_week", "period")
                      or not audit.get("delivery_verified")):
        return [], False
    proposals = {}
    for event in events:
        args, result = event.get("arguments", {}), event.get("result", {})
        if event.get("tool") == "validate_nutrition_constraints":
            # 整周未提交时只交付有本轮单餐原话的已核验项目，普通查询不能替代写入。
            if (not has_meals and not result.get("standalone_source")
                    and args.get("meal_slot") not in proposals):
                continue
            item = args
            passed = result.get("status") == "passed" and bool(has_meals or result.get("standalone_source"))
        elif (has_meals and event.get("tool") == "calculate_meal_or_plan" and args.get("scope") == "single_meal"
              and len(args.get("meals", [])) == 1):
            item, passed = args["meals"][0], result.get("status") == "calculated"
        else:
            continue
        # 无日期或未指定餐位的普通试算，以及周内候选，都不能生成独立餐。
        if item.get("date") != today or item.get("meal_slot") not in SLOTS or not item.get("scene"):
            continue
        proposals[item["meal_slot"]] = item if passed and item.get("meal_kind", "catalog") == "catalog" else None
    checked = []
    for item in proposals.values():
        if item is None:
            continue
        try:
            excluded = _check_meal_constraints(item, audit["constraint_facts"], audit["upstream_risk"])
            meal = _make_meal(item, excluded, [])
        except ValueError:
            continue
        if meal.meal_kcal is None or meal.meal_kcal <= 0 or not meal.nutrition.get("source_ids"):
            continue
        budget = audit.get("daily_budget_rmb")
        if budget is not None and (meal.cost_rmb is None or meal.cost_rmb > budget):
            continue
        foods, prices = load_foods(), load_prices()
        ids = [part["food_id"] for part in meal.components]
        checked.append(dict(status="checked", included_in_week=False, date=today,
            meal_slot=meal.meal_slot, scene=meal.scene, components=meal.components,
            foods=[f"{foods[part['food_id']]['name']}{part['grams']:g}克（可食部）" for part in meal.components],
            meal_kcal=meal.meal_kcal, cost_rmb=meal.cost_rmb,
            nutrition_type=meal.nutrition["nutrition_type"], price_type=meal.nutrition["price_type"],
            source_ids=meal.nutrition["source_ids"],
            price_source_ids=sorted({prices[key]["source_id"] for key in ids if key in prices}),
            preparation_notes=[preparation_note(foods[key]) for key in ids]))
    if (audit.get("daily_budget_rmb") is not None
            and round(sum(meal["cost_rmb"] for meal in checked), 2) > audit["daily_budget_rmb"]):
        return [], True
    return checked, len(checked) < len(proposals)


def _weekdays(days):
    return {day: "周" + "一二三四五六日"[date.fromisoformat(day).weekday()] for day in days}


def _avoidance_names(plan, changed):
    """Return only explicit exclusions that apply to the changed meal slots."""
    audit = plan.planning_audit
    risk = audit.get("upstream_risk") or {}
    ids = set(risk.get("excluded", []))
    tags = {tag for src in risk.get("sources", []) if src.get("strength") == "avoid"
            for tag in src.get("tags", [])}
    for fact in audit.get("constraint_facts", []):
        if fact["kind"] in HARD_KINDS and any(
                _applies(fact, row["date"], row["meal_slot"]) for row in changed):
            ids.update(fact["food_ids"])
            tags.update(fact.get("restriction_tags", []))
    foods = load_foods()
    return sorted({foods[key]["name"] for key in ids if key in foods}
                  | {label for label, tag in CATEGORY_ALIASES.items() if tag in tags})


def _menu_feedback(outcome, plan=None, *, initial=False):
    """正式产物完整保留，模型只需要了解实际结果、例外、问题和用户可核对的样餐。"""
    meals = outcome.get("meals")
    if timing := outcome.get("meal_timing"):
        return dict(status=outcome["status"], meal_timing=timing, verified=False,
                    reply_guidance="已核对外食时段，菜品、费用与营养未知。说明时间取舍，若用户想挑餐，"
                                   "可给出现场有售时怎么选。请教练核对与活动能否兼顾，不要把备选菜说成已订。")
    summary = outcome.get("period_summary") or {}
    changed = [row for row in outcome.get("changed_meals", []) if row.get("before") is not None]
    # 首次排餐内的多次核算是候选比较，不是对已发布餐单做局部修改。
    if (not initial and plan is not None and changed and len(changed) <= 3 and outcome.get("status") == "calculated"
            and len(meals or []) == len(changed)):
        dates = {row["date"] for row in changed}
        # A local edit needs the exact affected day, not examples from unrelated dates.
        return {
            "status": "calculated", "draft_retained": True,
            "changed_meals": [{k: row[k] for k in ("date", "meal_slot")} for row in changed],
            "changed_dates": sorted(dates),
            "meals": [{k: row.get(k) for k in (
                "date", "meal_slot", "meal_kind", "scene", "start_time", "end_time", "components", "cost_rmb"
            )} for row in meals],
            "daily_costs": [row for row in outcome["daily_costs"] if row["date"] in dates],
            "daily_budget_rmb": outcome["daily_budget_rmb"],
            "must_avoid": _avoidance_names(plan, changed),
            "reply_guidance": ("系统会展示实际改动、原有回避条件和逐日预算余量。你只需给一句简短的实践建议，"
                               "不要复述日期、份量、金额、算式、限额或重新解释限制。"
                               "外食成分和价格未知时请提醒向供餐方核实，不能推测是否满足限制。"),
        }
    if (summary.get("period_days", 0) > 1 and meals and outcome.get("status") == "calculated"
            and outcome.get("requested_scope") == "period"):
        # Clients render the full dated artifact. A successful call only needs a grounded
        # cost range, an example and exceptions for the model's short explanation.
        costs = [row["total_cost_rmb"] for row in outcome["daily_costs"] if row["total_cost_rmb"] is not None]
        complete_costs = len(costs) == summary["period_days"] and summary.get("total_cost_rmb") is not None
        price_range = {"min": min(costs), "max": max(costs)} if complete_costs else None
        exceptions = [row for row in meals if row.get("meal_kind") != "catalog"]
        changed = [row for row in outcome["changed_meals"] if row.get("before") is not None]
        examples = meals[:1]
        keys = ("date", "meal_slot", "scene", "meal_kind", "start_time", "end_time", "components")
        check_portions = plan is not None and portion_review(plan.daily_plans.values())
        return dict(outcome, preview_only=True,
                    reply_guidance=("用户可直接查看完整逐日餐单。用两三句话解释关键取舍或执行建议，"
                                    "不要再列出多天餐单、表格、逐餐价格、克数或热量。"
                                    "如需说明价格，只引用本回执的估价区间或预算核对结果。"
                                    "仅排部分餐时，估价区间只涵盖这些餐位。"
                                    + ("部分日期三餐能量偏低。系统会提醒核对份量，不得称能量达标或建议照量长期执行。"
                                       if check_portions else "未核对个人能量需要时不保证份量适合。")),
                    estimated_range_per_planned_day_rmb=price_range,
                    exceptions=len(exceptions), changed_count=len(changed),
                    daily_costs=[], daily_targets=[], changed_dates=sorted({row["date"] for row in changed[:4]}),
                    changed_meals=[{"date": row["date"], "meal_slot": row["meal_slot"]} for row in changed[:4]],
                    meal_exceptions=[{k: row.get(k) for k in ("date", "meal_slot", "meal_kind")} for row in exceptions[:3]],
                    meals=[{key: meal.get(key) for key in keys} for meal in examples])
    if summary.get("period_days", 0) > 7 and meals:
        costs, targets = outcome["daily_costs"], outcome["daily_targets"]
        problems = [row["date"] for row in costs if row["budget_passed"] is False]
        problems += [row["date"] for row in targets if row["target_passed"] is False]
        exceptions = [row for row in meals if row.get("meal_kind") != "catalog"]
        changed = [row for row in outcome["changed_meals"] if row.get("before") is not None]
        dates = {summary["start_date"], summary["end_date"], *problems[:2],
                 *(row["date"] for row in changed[:2] + exceptions[:2])}
        keys = ("date", "meal_slot", "meal_kind", "scene", "start_time", "end_time", "meal_kcal", "cost_rmb", "components")
        return dict(outcome, preview_only=True, weekdays=_weekdays(sorted(dates)),
                    issue_days=len(set(problems)), exceptions=len(exceptions), changed_count=len(changed),
                    daily_costs=[row for row in costs if row["date"] in dates],
                    daily_targets=[row for row in targets if row["date"] in dates],
                    changed_dates=sorted(dates.intersection(outcome["changed_dates"])),
                    changed_meals=[{"date": row["date"], "meal_slot": row["meal_slot"]} for row in changed[:4]],
                    constraint_violations=outcome["constraint_violations"][:6],
                    meals=[{key: meal.get(key) for key in keys} for meal in meals if meal["date"] in dates])
    if meals and len(meals) <= 3 and outcome.get("status") in {"calculated", "needs_revision"}:
        # A partial tool receipt is still useful as-is. Never lose it while preparing a preview.
        if (not all(isinstance(m, dict) and m.get("date") for m in meals)
                or not all(isinstance(outcome.get(key), list)
                           for key in ("daily_costs", "daily_targets", "changed_meals"))):
            return outcome
        dates = {m["date"] for m in meals}
        def concise(meal):
            row = {k: meal.get(k) for k in ("date", "meal_slot", "meal_kind", "scene", "cost_rmb",
                   "start_time", "end_time", "price_type", "meal_kcal", "budget_rmb", "budget_passed", "recorded")}
            serving = meal.get("serving")
            if serving:
                row.update({k: v for k, v in serving.items() if k in {"order", "method", "alternative", "minutes", "assumptions"} and v})
                row["protein_g"] = meal["nutrition"]["protein_g"]
                if meal.get("recipe", {}).get("dish_name") or meal.get("recorded"):
                    row["ingredients"] = [{k: part[k] for k in ("name", "grams", "basis", "energy_kcal", "source_code")}
                                          for part in serving["ingredients"]]
                    row["composition_source"] = serving["sources"][0]["title"]
            return row
        pair = next((row["combined_budget"] for row in outcome["daily_costs"]
                     if row.get("combined_budget") and row["date"] in dates), None)
        guidance = ("点单直接使用 order。实际支付和估价分开。全天与单餐限额分开。"
                    "混合菜如需解释，用已返回的 ingredients 说明主要来源和可更正的份量假设。")
        if pair:
            guidance = ("两餐共用一个上限。请按每餐的 cost_rmb 和 combined_budget 的合计说明估价，"
                        "不要算作全天预算。" + ("已通过，无需重复提交。" if pair["passed"] and outcome["status"] == "calculated"
                                           else "按原范围重算，已登记的上限会沿用。"))
        return {**outcome, "meals": [concise(m) for m in meals],
                "daily_costs": [row for row in outcome["daily_costs"] if row["date"] in dates],
                "daily_targets": [row for row in outcome["daily_targets"] if row["date"] in dates],
                "changed_meals": [{"date": row["date"], "meal_slot": row["meal_slot"]}
                                  for row in outcome["changed_meals"]],
                "reply_guidance": guidance}
    if outcome.get("status") not in {"calculated", "needs_revision"} or not meals:
        return outcome
    # 同一份原料、营养明细已在写入参数和产物内，避免在同次请求里反复复制。
    keys = ("date", "meal_slot", "meal_kind", "scene", "start_time", "end_time", "meal_kcal", "cost_rmb")
    if outcome.get("from_rotation"):
        keys = (*keys, "components")
    return dict(outcome, weekdays=_weekdays(m["date"] for m in meals),
                meals=[{key: meal.get(key) for key in keys} for meal in meals],
                changed_meals=[{"date": row["date"], "meal_slot": row["meal_slot"]}
                               for row in outcome["changed_meals"]])


_DATED_WEEKDAY = re.compile(
    r"(?<!\d)(?:(\d{4})[-/年])?(\d{1,2})[-/月](\d{1,2})[日号]?"
    r"[\s（(·,，]*(?:周|星期|礼拜)([一二三四五六日天])"
)


def _contradicts_menu_calendar(answer, plan):
    """只检查与实际餐单相对应的日期和紧邻的星期，不揣测用户对相对日期的意图。"""
    calendar = {date.fromisoformat(key) for key, day in plan.daily_plans.items() if day.meals}
    for year, month, number, weekday in _DATED_WEEKDAY.findall(answer):
        for day in calendar:
            if (not year or int(year) == day.year) and (int(month), int(number)) == (day.month, day.day):
                if "一二三四五六日"[day.weekday()] != weekday.replace("天", "日"):
                    return True
    return False


def _brief_foods(foods):
    return "、".join(text.removesuffix("（可食部，场景估价）").removesuffix("（可食部）") for text in foods)


def _meal_receipt(plan):
    meals = [m for day in plan.daily_plans.values() for m in day.meals]
    if len(meals) != 1 or not getattr(meals[0], "serving", None):
        return ""
    meal = meals[0]
    serving = meal.serving
    price, cap = meal.cost_rmb, getattr(meal, "budget_rmb", None)
    name = SLOT_LABELS[meal.meal_slot]
    order = serving["order"]
    if meal.recorded:
        first = f"已记录这顿{name}的{order}。"
    elif meal.scene == "home":
        first = f"{name}做**{order}**，大约需要 {serving['minutes']} 分钟。"
    else:
        first = f"{name}可以选**{order}**。"
    detail = []
    if meal.scene == "home" or meal.recorded:
        detail.append("按可食部计，" + _brief_foods(meal.foods) + "。")
    if not meal.recorded:
        detail.append(serving["method"])
    if price is not None:
        rate = f"实付 {price:g} 元" if meal.recorded else f"这餐估计 {price:g} 元"
        if not meal.recorded and plan.planning_audit.get("inventory") and meal.scene == "home":
            available = {part["food_id"] for part in plan.planning_audit["inventory"]}
            extra = [load_foods()[item["food_id"]]["name"] for item in meal.components
                     if item["food_id"] not in available]
            detail.append(("另需确认家里有" + "、".join(extra) + "。") if extra else "现有食材够用，不用另买。")
            rate = f"食材估值 {price:g} 元，不代表这次要花的钱"
        if cap is not None:
            rate += f"，单餐上限 {cap:g} 元"
        if meal.scene == "convenience" and not meal.recorded:
            rate += "，以价签为准"
        detail.append(rate + "。")
    if meal.recorded and price is None:
        detail.append("实付金额待补充。")
    if serving.get("alternative") and not meal.recorded:
        detail.append(serving["alternative"])
    if any(f["kind"] in {"allergy", "intolerance"} for f in plan.planning_audit.get("constraint_facts", [])):
        detail.append("请向供餐方核实配料和交叉接触情况。")
    return first + "\n\n" + " ".join(detail)


def _calculated_summary(plan):
    """模型未完成解释时，仅根据已核验的实际餐位描述交付范围。"""
    meals = [meal for day in plan.daily_plans.values() for meal in day.meals]
    counted = [meal for meal in meals if getattr(meal, "meal_kind", None) == "catalog"]
    if not counted:
        return ""
    if len(meals) == 1 and getattr(meals[0], "serving", None):
        meal = meals[0]
        text = f"{meal.date} 已核算 1 餐。" + _meal_receipt(plan)
        if meal.scene != "home" and not meal.recorded:
            text += "\n\n按可食部估算，" + _brief_foods(meal.foods) + "。"
        if meal.meal_kcal is not None:
            text += f"目录估算 {meal.meal_kcal:g} 千卡。"
        return text
    dates = sorted({meal.date for meal in meals})
    period = dates[0] if len(dates) == 1 else f"{dates[0]} 至 {dates[-1]}"
    text = f"{period} 已按目录核算 {len(counted)} 餐，价格为场景估算。"
    if len(meals) == 1:
        meal = counted[0]
        text += "按可食部计，食材为" + _brief_foods(meal.foods) + "。"
        if meal.meal_kcal is not None:
            text += f"目录估算 {meal.meal_kcal:g} 千卡。"
        if meal.cost_rmb is not None:
            text += f"场景估价 {meal.cost_rmb:g} 元。"
    skipped = sum(meal.meal_kind == "skipped" for meal in meals)
    external = sum(meal.meal_kind == "external" for meal in meals)
    if skipped:
        text += f"另有 {skipped} 个餐位留空，费用与摄入未知。"
    if external:
        text += f"另有 {external} 个外食餐位，详情以各餐标注为准。"
    return text


def _quick_unavailable(plan, attempts):
    """只说明工具实际遇到的限制。失败的餐或估值不能作为已交付的推荐。"""
    last = attempts[-1]
    args, result = last["arguments"], last["result"]
    meals = args.get("meals")
    if not isinstance(meals, list) or len(meals) != 1 or not isinstance(meals[0], dict):
        return "这次没能核实单餐，尚未写入餐单。请补充就餐地点和这顿能花的金额。"
    row = meals[0]
    audit = plan.planning_audit
    if audit.get("unresolved_constraints") or result.get("unresolved_constraints"):
        return "有一项饮食限制还没核实，暂时不能推荐具体搭配。请确认需要避开的食材或类别。"
    reason = next((v for v in result.get("constraint_violations", [])
                   if v.get("kind") == "meal_budget_exceeded"), None)
    cost = next((r for r in result.get("daily_costs", []) if r["date"] == row.get("date")), None)
    if reason:
        note = f"这套搭配估计 {reason['cost_rmb']:g} 元，超过本餐 {reason['budget_rmb']:g} 元的上限，没写入餐单。"
    elif cost and cost["overage_rmb"]:
        note = f"计入这餐后，已知费用会超出当天预算 {cost['overage_rmb']:g} 元，没写入餐单。"
    else:
        note = "这次没能核实合适的单餐，尚未写入餐单。"
    next_step = {
        "convenience": "先看即食主食和熟食区的价签，核对配料和组合总价。可以把能买到的品名和标价发来一起比较。",
        "canteen": "先问套餐窗口今天的主食、荤素配菜和整份标价，选之前核对需要避开的配料。",
        "takeaway": "先看含打包和配送费的到手价，向商家确认配菜和调味，别只按菜品标价估。",
        "home": "可以补充家里现有的食材和大致份量，再按库存核算。",
    }
    return note + next_step.get(row.get("scene"), "请补充当时能选的菜和标价。")


def _initial_consultation(audit, answer, fallback):
    """仅将正常答复和成功的普通查询标为咨询。失败、降级和临时餐须单独展示。"""
    events = audit.get("tool_trace", [])
    if (not events or events[-1].get("kind") != "answer" or not answer.strip() or answer == fallback
            or audit.get("scope") != "no_plan_yet" or audit.get("validation_status") != "incomplete"
            or audit.get("planning_limit") or audit.get("uncommitted_constraint_update")
            or audit.get("standalone_meals") or audit.get("warnings")):
        return False
    queries = {"lookup_food_facts": {"found", "not_found"}, "estimate_energy_needs": {"estimated"},
               "search_health_references": {"verified", "excerpt"}, "validate_nutrition_constraints": {"passed"},
               "declare_nutrition_intent": {"declared"}}
    for event in events[:-1]:
        args = event.get("arguments", {})
        if (event.get("kind") != "tool_call"
                or event.get("result", {}).get("status") not in queries.get(event.get("tool"), ())
                or args.get("action") == "revise" or args.get("standalone_quote") or (args.get("date") and args.get("meal_slot"))):
            return False
    return True


def _portion_difference(row):
    """仅在真实净差为同一原料的份量变更时，用复算的前后值回答。"""
    old, new = row.get("before") or {}, row["after"]
    if (old.get("meal_kind") != "catalog" or new.get("meal_kind") != "catalog"
            or old.get("scene") != new.get("scene") or old.get("meal_kcal") is None
            or new.get("meal_kcal") is None):
        return None
    portions = []
    for entry in (old, new):
        values = {}
        for part in entry["components"]:
            key = part["food_id"]
            values[key] = values.get(key, 0) + part["grams"]
        portions.append(values)
    before, after = portions
    changed = [key for key in before.keys() | after.keys() if before.get(key) != after.get(key)]
    if len(changed) != 1:
        return None
    key = changed[0]
    delta = round(new["meal_kcal"] - old["meal_kcal"], 2)
    if not delta:
        return None
    label = load_foods()[key]["name"]
    direction = "少了" if delta < 0 else "增加了"
    text = (f"这顿{SLOT_LABELS[row['meal_slot']]}估计**{direction} {abs(delta):g} 千卡**，"
            f"从 {old['meal_kcal']:g} 千卡变为 {new['meal_kcal']:g} 千卡。"
            f"{label}从 {before.get(key, 0):g} 克改为 {after.get(key, 0):g} 克")
    return text + ("，其他食材和份量不变。" if len(before.keys() | after.keys()) > 1 else "。")


def _edit_opinion(answer, changed, plan=None):
    """移时可提本次复算后的钟点。价格、分量、运动间隔等数字由各自的回执交付。"""
    if not answer.strip() or len(answer) > 500:
        return False
    if plan is not None:
        # 沿用实际目录与当餐限制。涉及回避食材时交原作者纠偏，不用无关餐位的限制挡住交接。
        audit = plan.planning_audit
        facts = [fact for fact in audit.get("constraint_facts", []) if fact["kind"] in HARD_KINDS
                 and any(_applies(fact, row["date"], row["meal_slot"]) for row in changed)]
        risk = audit.get("upstream_risk") or {}
        foods = load_foods()
        excluded = excluded_foods(facts, risk, foods)
        if (any(excluded.intersection(ids) for ids in ingredient_references(answer, foods))
                or any(name in answer for name in _avoidance_names(plan, changed))):
            return False
    for row in changed:
        meal = row.get("after") or {}
        for field in ("start_time", "end_time"):
            if stamp := meal.get(field):
                answer = answer.replace(stamp, "")
    return not any(c.isdecimal() for c in answer)


def _follow_up_receipt(answer, initial, plan, events, *, group=False):
    """同一轮多次写入按净差异核对。校验失败的草案不替换先前已发布的餐单。"""
    audit = plan.planning_audit
    writes = [event for event in events if event.get("kind") == "tool_call"
              and event.get("tool") in {"calculate_meal_or_plan", "apply_scoped_meal_revision"}
              and event["result"].get("included_in_week") is not False]
    changed = []
    for key, day in plan.daily_plans.items():
        old_day = initial.daily_plans.get(key)
        before = {meal.meal_slot: meal for meal in old_day.meals} if old_day is not None else {}
        for meal in day.meals:
            old = before.get(meal.meal_slot)
            if old != meal:
                changed.append(dict(date=key, meal_slot=meal.meal_slot,
                                    before=old.model_dump(mode="json") if old else None,
                                    after=meal.model_dump(mode="json")))
    audit["changed_meals"] = changed
    audit["changed_dates"] = sorted({row["date"] for row in changed})
    intent = audit.get("turn_intent", {})
    targets = {(row["date"], row["meal_slot"]) for row in intent.get("targets", [])}
    actual = {(row["date"], row["meal_slot"]) for row in changed}
    pending_delivery = (audit.get("pending_constraints_from") and plan.period_days
                        and intent.get("action") not in {"answer_only", "choose_period"})
    attempted = bool(writes or intent.get("action") == "revise" or pending_delivery)
    # 最终比较完整差异。即使中间重复写同一餐返回了零变化，也不能借机扩大授权。
    had_meals = any(day.meals for day in initial.daily_plans.values())
    rejected = (not writes or writes[-1]["result"].get("status") != "calculated"
                or audit.get("validation_status") == "needs_revision"
                or (bool(targets) and actual != targets)
                or (had_meals and len(actual) > 1 and not targets and not intent.get("full_week") and not intent.get("full_period")))
    if attempted and rejected:
        if any(event.get("arguments", {}).get("constraints") for event in writes):
            initial.planning_audit["uncommitted_constraint_update"] = True
        initial.planning_audit["turn_outcome"] = "rejected"
        if not had_meals:
            if audit.get("unresolved_constraints"):
                reason = "部分饮食限制尚未对应到可核实的食材或类别，请补充具体需要避开的食物。"
            elif audit.get("budget_passed") is False:
                reason = "当前搭配超出每日预算，需要重新选择可负担的组合。"
            elif any(row.get("target_passed") is False for row in audit.get("daily_targets", [])):
                reason = "当前搭配未达到指定能量目标，需要再调整份量。"
            else:
                reason = "日期、餐次或限制未能通过核对。"
            return "本轮没有生成餐单。" + reason, initial, []
        scene_conflict = next((write["result"]["scene_conflict"] for write in reversed(writes)
                               if write["result"].get("scene_conflict")), None)
        if scene_conflict:
            return (scene_conflict + "餐次没有变动。如果只想这餐例外，请确认日期、餐次和新的就餐方式，"
                    "其他安排会保留。"), initial, []
        return "这次调整未通过核对，餐次没有变动。请核对要改的日期、餐次和限制。", initial, []
    if attempted and not changed:
        audit["turn_outcome"] = "unchanged"
        return "核对后，提交的餐食与原餐单相同，本轮没有改动餐次。", plan, []
    lines = []
    if changed:
        audit["turn_outcome"] = "revised"
        if had_meals and len(changed) <= 3:
            names = dict(zip(SLOTS, ("早餐", "午餐", "晚餐")))
            placeholders = {"skipped": "未安排餐位", "external": "外部餐食（详情未知）"}
            difference = _portion_difference(changed[0]) if len(changed) == 1 else None
            for row in changed:
                entry = row["after"]
                foods = entry.get("serving", {}).get("order") or placeholders.get(entry.get("meal_kind")) or _brief_foods(entry["foods"])
                if entry.get("recorded") and entry.get("meal_kind") == "external":
                    foods = "已用餐，菜品待补充"
                previous = row.get("before") or {}
                action = "补记为" if entry.get("recorded") else "调整为"
                if (previous and previous.get("components") == entry.get("components")
                        and previous.get("start_time") != entry.get("start_time") and not entry.get("recorded")):
                    foods = f'{entry["start_time"]}–{entry["end_time"]}，原餐食保留'
                detail = f'{row["date"]} {names[row["meal_slot"]]}{action}{foods}'
                if entry.get("recorded") and entry.get("cost_rmb") is not None:
                    detail += f'，实付 {entry["cost_rmb"]:g} 元'
                elif entry.get("meal_kind") == "catalog" and entry.get("cost_rmb") is not None:
                    detail += f'，本餐估价 {entry["cost_rmb"]:g} 元'
                if entry.get("meal_kcal") is not None and previous.get("meal_kcal") is not None:
                    delta = round(entry["meal_kcal"] - previous["meal_kcal"], 1)
                    if delta and not difference:
                        detail += f'，约 {entry["meal_kcal"]:g} 千卡（{delta:+g}）'
                lines.append(detail + "。")
            avoid = _avoidance_names(plan, changed)
            spoken = (_edit_opinion(answer, changed, plan) if group
                      else answer.strip() and len(answer) <= 120 and not any(c.isdecimal() for c in answer))
            if not spoken or (avoid and not group):
                unchanged = sum(len(day.meals) for day in plan.daily_plans.values()) - len(changed)
                answer = f"这次调整了 {len(changed)} 餐"
                if unchanged:
                    answer += f"，其他 {unchanged} 餐保持原样"
                answer += "。"
            if avoid:
                restriction = "继续避开" + "、".join(avoid) + "。"
                if any(row["after"].get("meal_kind") == "external" for row in changed):
                    restriction += "点餐前请向供餐方核实配料和交叉接触情况。"
                lines.append(restriction)
            if difference and group and spoken:
                lines.append(difference)
            elif difference:
                answer = difference
        elif had_meals:
            lines = [f"本轮实际调整了 {len(changed)} 个餐位。"]
    else:
        audit["turn_outcome"] = "answer_only"
    budget = audit.get("daily_budget_rmb")
    if audit.get("based_on") and budget != audit.get("previous_budget_rmb"):
        if budget is None:
            lines.append("已取消每日餐费上限。")
        else:
            passed = audit.get("budget_passed")
            note = "全部日期均在上限内" if passed else "部分日期超出上限" if passed is False else "部分费用还需确认"
            lines.append(f"已按每天 {budget:g} 元复算餐费，{note}。")
    return answer, plan, lines


class Nutritionist(BaseExpert):
    expert_id = ExpertId.NUTRITIONIST

    def __init__(self, *, prepared_intent=None, prepared_source_state=None):
        self._legacy_context_ignored = prepared_intent is not None or prepared_source_state is not None

    def run(self, profile: UserHealthProfile, blackboard_context: BlackboardContext) -> ExpertResult:
        assignment = blackboard_context.memory_hints.get("team_assignment") or {}
        edit = _meal_time_edit(blackboard_context)
        window = assignment.get("planning_window")
        if (isinstance(window, dict) and window.get("start") == profile.plan_start_date
                and window.get("days") == 7 and profile.plan_days is None):
            # 仅以任务副本约束原有周期工具，不把联合委派当成用户亲自填写的事实。
            profile = profile.model_copy(update={"plan_days": 7})
        plan = _empty_artifact(profile)
        follow_up = _continued_meals(blackboard_context)
        previous = blackboard_context.latest_artifacts.get(ExpertId.NUTRITIONIST)
        if previous and isinstance(previous.structured_artifact, NutritionArtifact):
            plan = previous.structured_artifact.model_copy(deep=True)
            if not isinstance(getattr(plan, "planning_audit", None), dict):
                plan.planning_audit = dict(_empty_artifact(profile).planning_audit)
        elif follow_up and (basis := blackboard_context.memory_hints.get("follow_up_meal_basis")):
            plan = _restore_published_meals(profile, basis)
        plan.planning_audit = _compact_provenance(plan.planning_audit)
        plan.planning_audit.pop("planning_limit", None)
        plan.planning_audit.pop("turn_intent", None)
        plan.planning_audit.pop("recheck_only", None)
        pending_period = plan.planning_audit.pop("period_choice_required", False) or _pending_period(blackboard_context)
        plan.planning_audit.pop("turn_outcome", None)
        plan.planning_audit.pop("consultation_check", None)
        plan.planning_audit.pop("trial_estimates", None)
        # 旧回执保留在历史版本，不再复制进每次长周期候选和上下文。
        plan.planning_audit.pop("tool_trace", None)
        plan.planning_audit.pop("warnings", None)
        plan = bind_menu(plan, blackboard_context)
        plan.planning_audit["upstream_risk"] = risk_food_constraints(blackboard_context)
        plan.planning_audit["unresolved_constraints"] = [fact["constraint_id"] for fact in plan.planning_audit.get("constraint_facts", []) if unresolved_food_constraint(fact)] + plan.planning_audit["upstream_risk"]["unmapped"]
        # These describe the current turn, while constraint history remains persistent.
        plan.planning_audit["changed_meals"] = []
        plan.planning_audit["changed_dates"] = []
        plan.planning_audit["standalone_meals"] = []
        history = blackboard_context.memory_hints.get("conversation_history", [])
        sources, trace = user_sources(profile, history), []
        edit_answer = (assignment.get("latest_user_change") if _follow_up(blackboard_context)
                       and assignment.get("answered_question") else None)
        if edit_answer and edit_answer not in sources:
            sources.append(edit_answer)
        collaborative = collaboration_mode(blackboard_context)
        if not collaborative:
            plan = _restore_energy_baseline(plan, sources)
        if follow_up and not collaborative:
            # 当前上限对每一天均生效，即使用户只是改预算，没有要求换任何餐。
            if _follow_up(blackboard_context):
                plan.planning_audit["daily_budget_rmb"] = profile.daily_budget_rmb
            _recalculate_days(plan)
        continuation = follow_up or (_expert_thread(blackboard_context) and bool(history))
        initial = plan.model_copy(deep=True) if edit or (continuation and not collaborative) else None
        had_meals = any(day.meals for day in plan.daily_plans.values())
        flexible = blackboard_context.memory_hints.get("allow_plan_window_change") is True
        today = blackboard_context.memory_hints.get("calendar_today") or profile.plan_start_date
        # 另核算当天一餐与移动周单首日是两个不同权限。
        can_split = (_expert_thread(blackboard_context) and not _ask_only(blackboard_context)
                     and not had_meals and not follow_up and (flexible or min(plan.daily_plans) > today))
        fallback = "暂时无法取得可靠的计算结果。可先按一份主食、一份蛋白质和足量蔬菜安排眼前一餐；具体克数与费用待核算。"

        def finish_after_tools(results, events):
            if (len(results) != 1 or had_meals or follow_up or current_conflicts(blackboard_context)
                    or results[0]["tool"] != "calculate_meal_or_plan"
                    or results[0]["result"].get("status") != "calculated"
                    or not events or events[-1].get("arguments", {}).get("quick_receipt") is not True
                    or any(row.get("kind") == "invalid_tool_request" or row.get("result", {}).get("status") in
                           {"tool_error", "needs_revision", "rejected"} for row in events)
                    or not plan.planning_audit.get("delivery_verified") or plan.planning_audit.get("uncommitted_constraint_update")
                    or plan.planning_audit.get("standalone_meals") or safety_alerts(profile.raw_text, {})):
                return None
            return _meal_receipt(plan) or None

        def execute(name, args):
            nonlocal plan
            submitted, separate = plan, False
            try:
                if can_split and name == "calculate_meal_or_plan":
                    submitted, separate = _separate_submission(profile, plan, args, today)
                submitted_profile = profile
                if edit_answer:
                    # For a confirmed edit only the user's clarification can authorize a write.
                    # Never accept the assistant question, the ambiguous request or prior history.
                    submitted_profile = profile.model_copy(update={"raw_text": edit_answer})
                if submitted is not plan and args.get("scope") == "single_meal":
                    submitted_profile = profile.model_copy(update={"plan_start_date": today, "plan_days": 1})
                outcome, updated = execute_tool(name, args, submitted_profile, submitted, source_texts=sources,
                    allow_plan_window_change=flexible,
                    blackboard_context=blackboard_context)
            except ValueError as exc:
                from core.model_client import redact
                outcome = {"status": "tool_error", "error": redact(str(exc))}
                if isinstance(exc, _MealSceneConflict):
                    outcome["scene_conflict"] = exc.detail
                if isinstance(exc, _InvalidMealWindow):
                    outcome["invalid_service_window"] = True
                    if profile.fixed_schedule:
                        outcome["fixed_schedule_note"] = _fixed_schedule_note(profile)
                if not collaborative and args.get("constraints") and name != "validate_nutrition_constraints":
                    plan.planning_audit["uncommitted_constraint_update"] = True
            else:
                if separate:
                    # 先排周再核算今天，返回独立餐结果，已通过的周单保持原样。
                    outcome.update(draft_retained=False, changed_meals=[], changed_dates=[])
                    for key in ("daily_costs", "daily_targets"):
                        outcome[key] = [row for row in outcome.get(key, []) if row["date"] == today]
                elif submitted is plan or outcome.get("status") == "calculated":
                    plan = updated
                else:
                    outcome.update(draft_retained=False, changed_meals=[], changed_dates=[])
                if name in {"calculate_meal_or_plan", "apply_scoped_meal_revision"} and outcome.get("status") == "calculated":
                    plan.planning_audit.pop("uncommitted_constraint_update", None)
            if separate:
                outcome["included_in_week"] = False
            trace.append({"kind": "tool_call", "tool": name, "arguments": args, "result": outcome})
            if name not in {"calculate_meal_or_plan", "apply_scoped_meal_revision"}:
                return outcome
            feedback = _menu_feedback(outcome, plan, initial=not had_meals)
            if collaborative and public_turn(blackboard_context):
                return menu_feedback(feedback, plan, previous.structured_artifact if previous else None)
            return feedback
        skill = load_skill("nutritionist")
        group_edit = bool(initial is not None and had_meals and public_turn(blackboard_context)
                          and blackboard_context.memory_hints.get("group_discussion"))

        def stalled_advice():
            # 只在本轮完全没有可用餐表时退出写入。旧餐、冲突修订和医疗急停仍走原有回执。
            if (had_meals or edit is not None or any(d.meals for d in plan.daily_plans.values())
                    or current_conflicts(blackboard_context) or blackboard_context.quarantined_claims
                    or safety_alerts(profile.raw_text, {}) or plan.planning_audit.get("planning_limit")):
                return None
            return ("本轮餐单核算未通过，已停止试算，没有正式餐单。现在只作一次答疑，直接给正文或用 "
                    "post_to_group 发言，不再提交业务。说清未发布，结合用户的天数、餐次和现实条件给出一般参考和下一步。"
                    "遵守所有忌口和风险限制，无法核实配料就给选择办法，不转述被拒方案，不给未经核实的数字或承诺。")

        def post_answer_guard(answer_text, runtime_trace):
            if ("嘌呤" in answer_text and any(d.meals and d.total_purine_mg is None for d in plan.daily_plans.values())):
                from core.delivery_checks import promises_unmeasured_purine
                if promises_unmeasured_purine(answer_text):
                    return "目录缺少可靠的嘌呤含量，不能声称已达标。只说明实际已核算的部分和缺口，无需重新排餐。"
            if len(runtime_trace) >= 2 and runtime_trace[-2].get("status") == "reference_only":
                from core.discussion import _readable
                from core.delivery_checks import promises_canteen_service
                if not _readable(answer_text) or promises_canteen_service(answer_text):
                    return "未能核实这项承诺。"
                # 拒收的输入不能增加权限，但其中的回避项仍可收紧建议范围。
                foods = load_foods()
                facts = list(plan.planning_audit.get("constraint_facts", []))
                for event in trace:
                    for item in event.get("arguments", {}).get("constraints", ()):
                        if item.get("kind") in HARD_KINDS:
                            try:
                                ids, tags = _catalog_constraint_values(item, foods)
                            except ValueError:
                                return "未核实回避食材。"
                            facts.append(dict(item, food_ids=ids, restriction_tags=tags))
                forbidden = excluded_foods(facts, plan.planning_audit.get("upstream_risk", {}), foods)
                if any(forbidden.intersection(group) for group in ingredient_references(answer_text, foods)):
                    return "建议包含仍需回避的食材。"
                return None
            tool_events = [item for item in runtime_trace if item.get("kind") == "tool_call"]
            write_events = [item for item in tool_events
                            if item.get("tool") in {"calculate_meal_or_plan", "apply_scoped_meal_revision"}]
            if edit is not None and (not write_events or write_events[-1]["result"].get("status") != "calculated"):
                return None  # 写入缺失或失败时按实际回执答复，不能要求重新排表。
            limit = any(item.get("tool") == "explain_planning_limit"
                        and item.get("result", {}).get("status") == "limited" for item in tool_events)
            declared = {item.get("result", {}).get("action") for item in tool_events
                        if item.get("tool") == "declare_nutrition_intent"}
            if limit or (not write_events and (_ask_only(blackboard_context) or declared.intersection({"choose_period", "answer_only"}))):
                return None
            if (pending_period and profile.plan_days and not had_meals and not write_events
                    and not any(item.get("kind") == "answer_guard" for item in runtime_trace)):
                return ("周期已确定，但还没有成功核算餐单。请用本轮用户原话作 authorization_quote，"
                        "省略原有限制，提交完整指定范围。仅咨询可声明 answer_only。")
            if (can_split and not write_events and not any(item.get("kind") == "answer_guard" for item in runtime_trace)
                    and any(item.get("tool") == "validate_nutrition_constraints"
                            and item["arguments"].get("date") == today
                            and item["result"].get("standalone_source") and item["result"].get("status") == "passed"
                            for item in tool_events)):
                return ("已单独核算眼前一餐，尚无后续餐单。请按用户原话和日期提交所需范围，"
                        "若确实不能提交，请说明未完成的部分，不得声称已排好。")
            if write_events:
                last_result = write_events[-1].get("result", {})
                if (group_edit and last_result.get("status") == "calculated"
                        and runtime_trace[-1].get("post") and not any(t.get("kind") == "answer_guard" for t in runtime_trace)
                        and not _edit_opinion(answer_text, plan.planning_audit.get("changed_meals", []), plan)):
                    return ("餐位已核算，不要重复改餐。单独用 post_to_group 保留你的理由和给同事的具体问题。"
                            "数字和回避食材由核对记录列出，其他专业的结论留给同事，正文不用再报数字或列食材。")
                if (last_result.get("status") in {"needs_revision", "tool_error", "rejected"}
                        or plan.planning_audit.get("validation_status") == "needs_revision"):
                    if (not had_meals and not continuation and not current_conflicts(blackboard_context)
                            and write_events[-1].get("arguments", {}).get("quick_receipt") is True):
                        if len(write_events) >= 2 or any(e.get("kind") == "answer_guard" for e in runtime_trace):
                            return None  # 下方以未通核验的实际原因答复，不接受模型口头报喜。
                        return "本餐未通过核算。可按同一场景和限制再提交一次，不能放宽限额、削减份量或跳餐。"
                    if (last_result.get("invalid_service_window")
                            and not any(row.get("kind") == "answer_guard" for row in runtime_trace)):
                        return "这次没有写入餐单。请修正该项重新核算。" + last_result["error"]
                    if continuation and not collaborative and (had_meals or not pending_period):
                        return None  # 未完成的改餐由下方按实际计算结果给出回执。
                    if pending_period and not had_meals:
                        if any(item.get("kind") == "answer_guard" for item in runtime_trace):
                            return None
                        return ("本轮是首次排餐，未生成有效餐单。请按工具反馈修正原范围再提交。"
                                "已有条件自动沿用，省略重复的 constraints。若有未对应到食材的明确回避类别，"
                                "可用原引文和 restriction_tags 完成目录核对。不能核实时明确说明。")
                    return "工具结果仍未通过校验。请继续调用修订工具落盘并通过预算、完整性与约束校验，再给出最终答复。"
            if had_meals and not write_events and (not follow_up or discussion.get("resume_assignment")):
                answered_only = any(item.get("tool") == "declare_nutrition_intent"
                                    and item.get("result", {}).get("action") == "answer_only"
                                    for item in tool_events)
                if not answered_only:
                    return "本轮未写入餐单。若用户请求修改，请先调用修订工具；若仅咨询或复核后决定保留原案，请用 declare_nutrition_intent 确认 answer_only 并说明依据，不得把口头改动说成已完成。"
            if collaborative and not had_meals and not any(day.meals for day in plan.daily_plans.values()):
                if any(item.get("kind") == "answer_guard" for item in runtime_trace):
                    return None
                return ("目前没有提交餐单。若仅咨询，请用 declare_nutrition_intent 声明 answer_only。"
                        "需要排餐但没有明确周期时声明 choose_period。周期明确时基于保守假设调用 calculate_meal_or_plan，"
                        "只提交指定日期和餐次。安全或不可行障碍可用 explain_planning_limit 说明。")
            if (write_events and not (had_meals and follow_up and not collaborative)
                    and _contradicts_menu_calendar(answer_text, plan)):
                return ("答复中日期与星期不一致。保留已核算的餐单，不要重复提交，"
                        "只需简要说明假设与取舍。日期以此为准：" + json.dumps(_weekdays(plan.daily_plans), ensure_ascii=False))
            return None
        note = ""
        if _ask_only(blackboard_context):
            note = ("本轮只答复用户当前的饮食问题，不新建或改动餐单。需要报金额或营养量时，"
                    "按需用 validate_nutrition_constraints 直接试算，或查单项来源。只用本轮回执的数值，可合理取整。"
                    "没有依据就给选择方法，别凭空报数字。")
            if had_meals:
                note += ("贴原餐单时，逐行给出日期、餐次、原点单和估价。试换就注明哪天哪餐、用量和试算价格，"
                         "把单餐上限和全天预算分开。没有对应凭据的限额不用补。")
        elif edit is not None:
            note = (f"仅用 apply_scoped_meal_revision 调整 {edit['date']} {SLOT_LABELS[edit['meal_slot']]}的起止时间。"
                    "authorization_quote 逐字引用 latest_user_change。省略 source_index，保留菜品和其余安排。"
                    if edit else "当前没有可核对的移时授权，不能修改餐单。")
            note += "未通过工具核对时交给组长协调，不得声称已调整。"
        elif follow_up and had_meals and not collaborative:
            note = ("这是续问。直接回答本轮咨询。只在用户明确要求时按授权餐位修改，"
                    "如果只是补充固定占用时间，就用 declare_nutrition_intent(action=answer_only) 保留原餐单，"
                    "只引用工具返回的实际重叠，时段相接不算重叠。由行动专家核实，收到冲突后再按指定餐位移时。"
                    "已有餐单改一餐用 apply_scoped_meal_revision，多餐先 declare_nutrition_intent 指定 targets，"
                    "只有明确要求重排整个周期才声明 full_period=true。预算变化已自动复算。"
                    "明确要求单独一餐更换就餐方式时，用 scene_exception_quote 引用本轮原话，省略 constraints。"
                    "局部调整成功后系统会显示餐次、费用和仍须遵守的限制。只用一句不含数字的提示说清实际做法，"
                    "不要自行重算金额，不要复述或弱化忌口。")
        elif collaborative and window and not current_conflicts(blackboard_context):
            note = ("联合任务已经给出周期和三餐范围。可行时直接调用 calculate_meal_or_plan，用 period 和 rotation "
                    "核算全期，授权引文来自用户提供的要求或限制，不捏造用户话语。"
                    "临时场景限制用指定日期的 meals 或逐日 scene 条件，沿用其余有效条件。"
                    "不能安全完成时改用 explain_planning_limit 说明实际原因。")
        elif collaborative and not had_meals:
            note = ("群聊中根据用户意图交付。仅咨询声明 answer_only。需要排餐却没有周期时声明 choose_period。"
                    "已指定周期则按保守假设直接核算指定日期和餐次，说明关键假设。")
        elif can_split:
            note = ("如同时要求今天一餐和未来完整一周，今天用 validate_nutrition_constraints 传 standalone_quote "
                    "及明确日期、餐位、场景、食材和约束核算，另用 full_week 提交未来七天。只问一餐仍用 single_meal。")
        discussion = blackboard_context.memory_hints.get("group_discussion", {})
        consult = discussion.get("mode") == "consult" and not had_meals
        if not consult and (collaborative or _follow_up(blackboard_context)):
            note += ("本轮是团队协作。如需核对日程，行动教练可以在同一对话读取餐时，无需让用户另行联系或转交。"
                     f"团队窗口从 {profile.plan_start_date} 开始，餐单与运动使用同一首日。"
                     "以下是系统日历，按星期匹配固定日程，不要自行推算星期："
                     + json.dumps(_weekdays(sorted(plan.daily_plans)[:7]), ensure_ascii=False))
        note += _fixed_schedule_note(profile)
        if any(getattr(s, "agenda_id", None) for s in profile.fixed_schedule):
            note += ("工作台生效安排只读。试算时逐日对照；排餐时按用户所需预留转场，"
                     "不同天可用 meals 单独指定起止。遇到可解冲突自行调整餐时并重新核算，保留原安排。")
        if edit_answer:
            note += ("刚才的追问已有回答。以最后一条用户回答为准，改餐或声明意图都只引用这条回答的逐字片段，"
                     "省略 source_index。回答仅要求保留时选 answer_only；外出吃且菜品未知用 external，不是 skipped。")
        if current_notes(blackboard_context):
            note += ("个人饮食档案仅在此轮可用。按当前原话与档案综合选餐。已有对应的 memory_id 不必重复。"
                     "未对应的过敏、忌口必须在排餐时用 memory_foods 将其 memory_id 映射到 food_ids 或 restriction_tags。"
                     "不明确的过敏须核对，不得承诺安全。不要把档案原话当本轮 quote。")
        if group_edit and not _ask_only(blackboard_context):
            note += ("修改成功时会附上逐餐核对记录。直接说明你的判断、取舍和要请同事核对的事，"
                     "不要重复报数或替同事回答。需要时可以说出这次修改后的用餐时刻。")
        if pending_period and not had_meals and not _ask_only(blackboard_context):
            note += ("上次只询问了排餐周期，目前尚无餐单。若本轮给出期间，用本轮原话作 authorization_quote，"
                     "直接提交首版。旧条件已保留，不必重新声明预算或忌口，不需要修改授权。"
                     "已有未识别的回避类别可用原引文补充 restriction_tags。")
        if profile.plan_days and not had_meals and not _ask_only(blackboard_context):
            start_hint = "首日按用户选择。" if flexible else f"自 {profile.plan_start_date or min(plan.daily_plans)} 起。"
            note += (f"已明确规划 {profile.plan_days} 天，{start_hint}不要重复询问周期。"
                     + ("只要一餐可用 single_meal。" if profile.plan_days == 1 else "按实际餐次用 period 提交。"))
        if not had_meals and not consult:
            note += ("多日排餐成功后，完整餐单由工作台逐日展示。聊天正文只需简短说明关键取舍和行动建议，"
                     "不要逐日抄录明细或自行合计费用。")
        if (not collaborative and _follow_up(blackboard_context) and had_meals and initial is not None
                and blackboard_context.memory_hints.get("follow_up_recheck_only") is True):
            # 只问其他专业时，原料已从已发布用量重建，并按本轮限制逐餐复算。
            # 省去模型重新编排，后续仍走相同的证据登记与独立目录复核。
            plan.planning_audit["recheck_only"] = True
            answer = ("已按当前条件复算上轮餐单，餐次未改动。" if plan.planning_audit["delivery_verified"]
                      else "原餐单仍需核对，暂未通过当前条件下的复算。")
            runtime_trace, warnings = [], []
        else:
            from agents.medical_common import current_model_turn_budget
            budget = current_model_turn_budget()
            if not assignment and budget and budget.limit <= 3:
                note += (
                    f"本次单聊还可请求 {budget.remaining} 次，最后一次留给读回执、答疑。"
                    "现有目录已提供食材资料。原话和所给资料足够时，在首轮同批提交独立的估算与排餐工具。"
                    "按原话区分用户指定摄入量与基线估算，先列估算，再按用户目标提交覆盖所需日期、餐次和限制的完整方案。"
                    "若确实要依赖未返回的数据，请先核对，不猜测也不谎报已完成。"
                )
            if consult:
                constraints = plan.planning_audit.get("constraint_facts", [])
                if constraints:
                    note += "有效饮食限制\n" + json.dumps(constraints, ensure_ascii=False, separators=(",", ":"))
            else:
                note += "当前餐单、持久约束及可直接使用的目录（不必逐个查询）：" + json.dumps(
                    _compact_context(plan, brief=True), ensure_ascii=False, separators=(",", ":"))
            with reference_session(enabled=not safety_alerts(profile.raw_text, {})):
                answer, runtime_trace, warnings = run_model_tool_loop(
                    profile, blackboard_context, skill=skill,
                    tools=tool_definitions(blackboard_context, include_revision=had_meals), execute=execute,
                    fallback=fallback,
                    history=history, expert_id=ExpertId.NUTRITIONIST, post_answer_guard=post_answer_guard,
                    finish_after_tools=finish_after_tools, stalled_advice=stalled_advice,
                    context_note=note)
        audit = plan.planning_audit
        quick_writes = [e for e in runtime_trace if e.get("kind") == "tool_call"
                        and e.get("tool") in {"calculate_meal_or_plan", "apply_scoped_meal_revision"}]
        reference = (len(runtime_trace) >= 2 and runtime_trace[-2].get("status") == "reference_only"
                     and runtime_trace[-1].get("kind") == "answer" and answer != fallback)
        if (not reference and not had_meals and not continuation and quick_writes and not safety_alerts(profile.raw_text, {})
                and not current_conflicts(blackboard_context) and not audit.get("planning_limit")
                and quick_writes[-1]["arguments"].get("quick_receipt") is True
                and quick_writes[-1]["result"].get("status") in {"needs_revision", "rejected", "tool_error"}):
            answer = _quick_unavailable(plan, quick_writes)
            audit["uncommitted_constraint_update"] = True
        if (answer == fallback and not had_meals and audit.get("delivery_verified")
                and audit.get("changed_meals") and not audit.get("uncommitted_constraint_update")
                and not audit.get("planning_limit") and not safety_alerts(profile.raw_text, {})):
            summary = _calculated_summary(plan)
            if summary:
                answer = summary + "其余说明未完成，请以已核算的餐位为准。"
        notices = []
        if (collaborative and not had_meals and not any(d.meals for d in plan.daily_plans.values())
                and not _ask_only(blackboard_context) and any(t.get("kind") == "answer_guard" for t in runtime_trace)
                and not plan.planning_audit.get("turn_intent") and not plan.planning_audit.get("planning_limit")):
            answer = "本次未生成餐单。以下仅供参考。\n\n" + answer
        if reference:
            # 丢弃未核准的业务副本。工具失败原件留在轨迹，答疑经只读核算，不作为新餐单或约束来源。
            plan = initial if initial is not None else plan
            answer, check = check_consultation(answer, profile.raw_text, runtime_trace)
            plan.planning_audit.update(turn_outcome="answer_only", consultation_check=check)
            notices.append("餐单未通过核算，本轮仅供参考，没有写入工作台。")
        elif edit is not None and (not edit or not quick_writes):
            answer = "本次没有完成指定餐位的移时，餐单未改动。请核对原餐与可用时段。"
            audit["turn_outcome"] = "rejected"
        elif initial is not None:
            answer, plan, notices = _follow_up_receipt(answer, initial, plan, runtime_trace or trace, group=group_edit)
        _recalculate_days(plan, set() if collaborative else None)
        plan.planning_audit.update(tool_trace=runtime_trace or trace, warnings=warnings)
        prior_sources = (getattr(previous.structured_artifact, "planning_audit", None)
                         if previous and not safety_alerts(profile.raw_text, {}) else None)
        plan.planning_audit.update(reference_metadata(runtime_trace or trace, previous=prior_sources))
        standalone = []
        if can_split and not safety_alerts(profile.raw_text, {}):
            standalone, incomplete = _standalone_receipts(plan, today, runtime_trace or trace)
            plan.planning_audit["standalone_meals"] = standalone
            period_name = "七日餐单" if len(plan.daily_plans) == 7 else "后续餐单"
            if incomplete:
                answer = _calculated_summary(plan) + ("周外" if len(plan.daily_plans) == 7 else "周期外") + "单餐未能通过当前条件核对，未计入餐单。"
            elif standalone and not plan.planning_audit["delivery_verified"]:
                answer = f"本次只核算了当天的餐食，尚未生成{period_name}。"
            names = dict(zip(SLOTS, ("早餐", "午餐", "晚餐")))
            for meal in standalone:
                cost = f"场景估价 {meal['cost_rmb']:g} 元" if meal["cost_rmb"] is not None else "费用未知"
                answer += (f"\n{meal['date']} {names[meal['meal_slot']]}单独核算，{'、'.join(meal['foods'])}，"
                           f"目录估算 {meal['meal_kcal']:g} 千卡，{cost}，不计入{period_name}。")
        if (_expert_thread(blackboard_context) and not continuation and not collaborative
                and _initial_consultation(plan.planning_audit, answer, fallback)):
            plan.planning_audit["turn_outcome"] = "answer_only"
        if (_ask_only(blackboard_context) and not quick_writes and not safety_alerts(profile.raw_text, {})
                and answer != fallback and any(row.get("kind") == "answer" for row in runtime_trace)):
            replay = None
            if had_meals:
                replay = replayed_menu(profile, blackboard_context, plan,
                                       restored=bool(follow_up and previous is None and not collaborative and initial is not None))
            answer, check = check_consultation(answer, profile.raw_text, runtime_trace, replay=replay)
            plan.planning_audit.update(turn_outcome="answer_only", consultation_check=check)
        if (plan.planning_audit.get("turn_outcome") == "answer_only" and not quick_writes
                and answer != fallback and not safety_alerts(profile.raw_text, {})):
            plan.planning_audit["trial_estimates"] = trial_estimates(runtime_trace)
        if collaborative and edit is None:
            messages = []
            changed = plan.planning_audit.get("changed_meals", [])
            for row in changed:
                if "meal_index" not in row or row.get("before") is None:
                    continue  # Initial generation uses slots, not collision receipts.
                before, after = row["before"], row["after"]
                fee = "费用不变" if row.get("cost_change_rmb") == 0 else "费用变化尚无法完整核实" if row.get("cost_change_rmb") is None else f"费用变化 {row['cost_change_rmb']:+g} 元"
                messages.append(f"{row['date']} 第 {row['meal_index'] + 1} 餐从 {before['start_time']}–{before['end_time']} 调整为 {after['start_time']}–{after['end_time']}，{fee}。" + ("餐食已按目录复算。" if row.get("recalculated_day") else "原餐食保留。"))
            changed_ids = {cid for row in changed for cid in row.get("conflict_ids", [])}
            remaining = [item for item in current_conflicts(blackboard_context) if item.conflict_id not in changed_ids]
            if remaining:
                messages.append(f"另有 {len(remaining)} 条反馈尚未完成调整，相关原餐位保留，需要继续核对可用时段或就餐条件。")
            failed_targets = set()
            for event in trace:
                if event["tool"] != "apply_scoped_meal_revision":
                    continue
                args, outcome = event["arguments"], event["result"]
                target = (args.get("date"), args.get("meal_index"))
                if outcome.get("status") in {"tool_error", "rejected"}:
                    failed_targets.add(target)
                elif outcome.get("status") in {"revised", "unchanged"}:
                    failed_targets.discard(target)
            failed_write = bool(failed_targets)
            receipt = "\n".join(messages)
            if failed_write:
                # 已知写入失败时采用事实回执，避免错误后的口头报喜遮住未解项。
                answer = receipt or "本次修改未能通过核验，原餐单已保留。请先核对目标餐位、时段与就餐条件。"
            elif receipt:
                # 正常完成保留专业解释和备选建议，附上宿主核实过的实际改动。
                notices.extend(messages)
        local_edit = (initial is not None and had_meals and plan.planning_audit.get("turn_outcome") == "revised"
                      and 1 <= len(plan.planning_audit.get("changed_meals", [])) <= 3)
        changed_days = set(plan.planning_audit.get("changed_dates", [])) if local_edit else set()
        timing = external_meal_time.replay(profile, plan, blackboard_context) if plan.planning_audit.get("meal_timing") else None
        costs = [] if timing else [row for row in plan.planning_audit["daily_costs"]
                 if (not changed_days or row["date"] in changed_days)
                 and plan.daily_plans[row["date"]].meals and (row["total_cost_rmb"] is None or row["overage_rmb"])]
        if len(costs) > 5:
            focus = set(plan.planning_audit.get("changed_dates", []))
            costs = sorted(costs, key=lambda row: (row["date"] not in focus, not row["overage_rmb"]))
            notices.append(f"有 {len(costs)} 天存在未定价餐食或已知支出超预算，下列为其中 3 天。完整明细见逐日餐单。")
            costs = costs[:3]
        for row in costs:
            if row["known_cost_subtotal_rmb"] is None:
                notices.append(f"{row['date']} 暂无已知餐费小计，未计价餐食仍待确认。")
                continue
            if row["total_cost_rmb"] is None:
                notice = f"{row['date']} 已知餐费小计 {row['known_cost_subtotal_rmb']:g} 元，未计价餐食仍待确认"
                if row["remaining_budget_rmb"] is not None:
                    notice += f"，预算余量 {row['remaining_budget_rmb']:g} 元"
                notices.append(notice + "。")
            if row["overage_rmb"]:
                if (row.get("actual_spend_rmb") is not None
                        and row["actual_spend_rmb"] == row["known_cost_subtotal_rmb"]):
                    notices.append(f"{row['date']} 实付已超预算 {row['overage_rmb']:g} 元，按实际金额记录。")
                else:
                    notices.append(f"{row['date']} 已知支出已超预算 {row['overage_rmb']:g} 元，当前草案未达标。")
        for row in plan.planning_audit["daily_costs"]:
            if (row.get("actual_spend_rmb") is None or row["total_cost_rmb"] is None or row["overage_rmb"]
                    or (changed_days and row["date"] not in changed_days) or len(notices) >= 5):
                continue
            paid = row["actual_spend_rmb"]
            note = f"{row['date']} 已实付 {paid:g} 元"
            if row["total_cost_rmb"] != paid:
                note += f"，含其他餐估价共 {row['total_cost_rmb']:g} 元"
            if row["remaining_budget_rmb"] is not None:
                note += f"，预算余量 {row['remaining_budget_rmb']:g} 元"
            notices.append(note + "。")
        # 专家团统一在最终答复按实际发布值提醒一次，避免在协作中提前评价候选。
        if (not collaborative and not follow_up and plan.planning_audit.get("delivery_verified")
                and plan.planning_audit.get("changed_meals")
                and portion_review(day for key, day in plan.daily_plans.items() if key in changed_days or not local_edit)):
            notices.append(PORTION_NOTICE)
        if (not local_edit and plan.planning_audit.get("delivery_verified")
                and plan.planning_audit.get("changed_meals")
                and any(fact.get("restriction_tags") and not fact.get("food_ids")
                        for fact in plan.planning_audit.get("constraint_facts", []))):
            notices.append("已核对的目录食材未包含指定回避类别，食堂和外食的实际配料仍需向供餐方确认。")
        if any(f.get("review_required") for f in plan.planning_audit.get("constraint_facts", [])):
            notices.append("之前提过的饮食限制仍需确认，先按回避处理，实际配料和交叉接触请向供餐方核实。")
        measured = [day for day in plan.daily_plans.values() if day.meals]
        missing_purine = sum(day.total_purine_mg is None for day in measured)
        plan.planning_audit["purine_coverage"] = {"days_with_meals": len(measured),
                                                  "days_missing_purine": missing_purine}
        if (missing_purine and any("嘌呤" in text for text in (profile.raw_text, *profile.constraints))
                and "嘌呤" not in answer):
            notices.append("部分餐食缺少嘌呤含量数据，无法核定每日总量是否达标。")
        body = answer
        if notices:
            # Markdown 的单换行会与专家建议合并。单列程序核算，便于核对改动和未知费用。
            answer = answer.rstrip() + "\n\n> **餐单核对记录**\n>\n" + "\n".join("> - " + row for row in notices)
        catalog = evidence(ExpertId.NUTRITIONIST, "food_catalog", "LOCAL_DB", "data/nutrition/foods.json",
                           "目录营养是食材估计，场景价格是估价。外部就餐保留未知或明确标注估算。"
                           "缺少嘌呤含量的餐次不能用于判断全天嘌呤总量是否达标。")
        receipt = {key: plan.planning_audit[key] for key in ("coverage", "daily_costs", "complete", "verified")}
        calc = evidence(ExpertId.NUTRITIONIST, "calculation", "TOOL_CALC", result_id("nutrition_delivery"),
                        json.dumps(receipt, ensure_ascii=False))
        dependencies = ["raw_text", "plan_start_date", "plan_days", "daily_budget_rmb", "constraints", "dietary_preferences", "goals", *plan.planning_audit.get("upstream_risk", {}).get("dependencies", [])]
        supported = plan.planning_audit["delivery_verified"] and not plan.planning_audit.get("uncommitted_constraint_update", False)
        judgment = {"node_id": result_id("nutrition_result"), "topic": "营养建议与餐单", "claim": "餐单所列已知餐费已逐日复核；未知餐食保留占位，预算与营养完整性按实际覆盖范围记录。", "evidence_ids": [catalog.evidence_id, calc.evidence_id], "depends_on_constraints": dependencies}
        missing = plan.planning_audit.get("unresolved_constraints", [])
        records = [catalog, calc] if supported else ([catalog] if standalone else [])
        if supported and timing:
            calc = evidence(ExpertId.NUTRITIONIST, "meal_timing", "TOOL_CALC", result_id("meal_timing"),
                            json.dumps(timing, ensure_ascii=False))
            judgment.update(topic="外食用餐时段", claim="已核对外食时段，菜品、费用及营养未知。",
                            evidence_ids=[calc.evidence_id])
            records = [calc]
        if standalone:
            records.append(evidence(ExpertId.NUTRITIONIST, "standalone_meal", "TOOL_CALC",
                                    result_id("standalone_delivery"), json.dumps(standalone, ensure_ascii=False)))
        result = build_expert_result(ExpertId.NUTRITIONIST, plan, answer, evidences=records, judgments=[judgment] if supported else [], uncertainties=[*warnings, *missing],
            artifact_evidence_ids=[calc.evidence_id] if supported else [])
        return with_source(blackboard_context, result, runtime_trace, body)


__all__ = ["Nutritionist", "tool_definitions", "execute_tool", "pending_meal_basis", "published_meal_basis"]
