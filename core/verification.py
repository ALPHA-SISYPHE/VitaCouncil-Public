"""Verifiable input provenance and arithmetic for candidate evidence."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

from core.action_review import ActionReplay
from core.budget_review import delivery_budget
from core.dependencies import at_path
from core.isolation import isolation_status
from core.risk_review import screening_only, verified_risk
from core.schemas import (BlackboardContext, EvidenceItem, ExpertResult, FitnessArtifact, HealthFlag, JudgmentNode,
                          NutritionArtifact, RiskArtifact, UserHealthProfile)
from tools.nutrition_tools import calculate_components, load_foods, catalog_snapshot
from tools.nutrition_delivery import (bill, check_payment_groups, expected_serving, matches_amount,
                                      locked_slot, payment_evidence, receipt_origin, slot_limit)
from tools.nutrition_memory import bound_facts


@dataclass(frozen=True)
class Review:
    result: ExpertResult
    support: tuple[str, ...]
    checked: tuple[str, ...]
    rejection: str | None = None
    audited_budget: bool = False


def _matches_input(evidence: EvidenceItem, profile: UserHealthProfile) -> bool | None:
    ref = evidence.source_ref
    constraint = re.fullmatch(r"profile\.constraints#([0-9]{1,9})", ref)
    source = re.fullmatch(r"conversation\.user_input(?:\[([0-9]{1,9})\]|#([0-9]{1,9}))", ref)
    if constraint or source:
        from agents.medical_common import user_sources
        values = profile.constraints if constraint else user_sources(profile)
        index = int(constraint[1] if constraint else source[1] or source[2])
        return index < len(values) and bool(evidence.snippet.strip()) and evidence.snippet in values[index]
    if ref in {"profile.raw_text", "UserHealthProfile.raw_text"}:
        return bool(evidence.snippet.strip()) and evidence.snippet.strip() in profile.raw_text
    if ref == "profile.daily_budget_rmb":
        value = profile.daily_budget_rmb
        return value is not None and evidence.snippet in (
            str(value), f"每日预算输入为 {value!r} 元；未知预算不判定达标。")
    fixed = re.fullmatch(r"(?:profile|UserHealthProfile)\.fixed_schedule\[([0-9]{1,9})\]", ref)
    if fixed:
        index = int(fixed[1])
        if index >= len(profile.fixed_schedule):
            return False
        slot = profile.fixed_schedule[index]
        stamp = f"{slot.start_time}–{slot.end_time}"
        return stamp in evidence.snippet and slot.label in evidence.snippet and slot.day_of_week in evidence.snippet
    if ref.startswith("profile."):
        path = ref.removeprefix("profile.")
        data = profile.model_dump(mode="json")
        value = at_path(data, path)
        if path.startswith("health_flags.") and path.count(".") == 1:
            flag = path.partition(".")[2]
            if flag in HealthFlag._value2member_map_:
                value = flag in data["health_flags"]
        if path == "age":
            return value is not None and str(value) == evidence.snippet
        try:
            payload = json.loads(evidence.snippet)
        except (TypeError, ValueError):
            return None
        if isinstance(payload, dict) and payload.get("source_path") == path and "source_value" in payload:
            quoted = payload["source_value"]
            return value == quoted and isinstance(value, bool) == isinstance(quoted, bool)
    return None


def _reported_totals(menu: NutritionArtifact, budget: float | None) -> bool:
    """Verify declared per-meal sums. Catalog/clinical values need their own evidence."""
    for day in menu.daily_plans.values():
        if not day.meals:
            return False
        for total, amounts in (
            (day.total_cost_rmb, [meal.cost_rmb for meal in day.meals]),
            (day.total_intake_kcal, [meal.meal_kcal for meal in day.meals]),
        ):
            if total is None or any(value is None for value in amounts):
                return False
            if not math.isclose(total, math.fsum(amounts), abs_tol=0.005, rel_tol=0):
                return False
        if budget is not None and (day.budget_passed is not True or day.total_cost_rmb > budget):
            return False
    return True


def _matches_labels(meal, foods: dict) -> bool:
    amounts = [f"{foods[part['food_id']]['name']}{part['grams']:g}克" for part in meal.components]
    return any(meal.foods == [amount + suffix for amount in amounts]
               for suffix in ("（可食部）", "（可食部，场景估价）"))


def _catalog_recheck(profile: UserHealthProfile, result: ExpertResult) -> bool:
    # Use the existing independent catalog recomputation, which reads the local data only.
    from scripts.medical_acceptance import recalculate_nutrition

    try:
        report = recalculate_nutrition(
            result, profile.daily_budget_rmb, expected_start=profile.plan_start_date)
        if not report["checks"] or not all(ok is True for ok in report["checks"].values()):
            return False
        foods = load_foods()
        return all(
            _matches_labels(meal, foods)
            for day in result.structured_artifact.daily_plans.values() for meal in day.meals
        )
    except (ValueError, TypeError, LookupError, AttributeError, ArithmeticError, OSError):
        return False


_MACROS = ("protein_g", "fat_g", "carbohydrate_g")


@catalog_snapshot()
def _delivery_recheck(profile: UserHealthProfile, result: ExpertResult,
                      prior: ExpertResult | None, context: BlackboardContext | None,
                      changed: frozenset[str] = frozenset(), *, timing_evidence=None) -> bool:
    """Check B's partial delivery without using the expert's verification flags."""
    menu = result.structured_artifact
    observed = False
    try:
        audit = getattr(menu, "planning_audit", {})
        budget = delivery_budget(profile, menu, changed)
        if profile.plan_days is not None and len(menu.daily_plans) != profile.plan_days:
            return False
        slots = audit.get("meal_slots", ["breakfast", "lunch", "dinner"])
        if (not isinstance(slots, list) or not slots or len(set(slots)) != len(slots)
                or not set(slots) <= {"breakfast", "lunch", "dinner"}):
            return False
        if audit.get("complete") is True:
            for day in menu.daily_plans.values():
                if len(day.meals) != len(slots):
                    return False
                if "meal_slots" in audit and {getattr(m, "meal_slot", None) for m in day.meals} != set(slots):
                    return False
        # B's M2 delivery reference is versioned. Dropping the entire source
        # block cannot make a stale or missing link valid.
        from tools.nutrition_tools import risk_food_constraints
        upstream = risk_food_constraints(context)
        if upstream != audit.get("upstream_risk") or upstream["unmapped"]:
            return False
        if upstream["dependencies"] and not any(
                set(upstream["dependencies"]) <= set(node.depends_on_constraints)
                for node in result.judgments):
            return False
        foods = load_foods()
        facts = audit.get("constraint_facts", [])
        from tools.meal_group_budget import check_pair_source
        if not check_pair_source(profile, menu, context):
            return False
        personal = bound_facts(context, audit.get("memory_bindings", {}))
        if (personal != [f for f in facts if f.get("memory_id")]
                or any(f["kind"] in {"allergy", "avoid"} and not f["food_ids"] for f in personal)):
            return False
        for fact in facts:
            if fact.get("kind") == "budget" and fact.get("meal_slot"):
                if fact["meal_slot"] not in {"breakfast", "lunch", "dinner"} or not matches_amount(
                        fact.get("quote"), fact.get("hard_budget_rmb")):
                    return False
                if fact["quote"] not in profile.raw_text:
                    existing = (context.memory_hints.get("follow_up_meal_basis") or {}).get("constraint_facts", []) if context else []
                    old = getattr(prior.structured_artifact, "planning_audit", {}) if prior is not None else {}
                    if fact not in existing and fact not in old.get("constraint_facts", []):
                        return False
        for key, day in menu.daily_plans.items():
            if not day.meals:
                if any(value is not None for value in (day.total_cost_rmb, day.total_intake_kcal,
                                                       day.budget_passed, day.macros_g)):
                    return False
                continue
            amounts = []
            groups = getattr(day, "payment_groups", [])
            if groups:
                if any(not receipt_origin(profile, context, prior, key, None, "payment_groups", row) for row in groups):
                    return False
                if check_payment_groups(groups, [row["quote"] for row in groups], {key}) != groups:
                    return False
                observed = True
            enriched = any(hasattr(m, "recorded") for m in day.meals)
            prior_day = prior.structured_artifact.daily_plans.get(key) if prior is not None else None
            inherited_day = prior_day is not None and len(day.meals) == len(prior_day.meals)
            for index, meal in enumerate(day.meals):
                kind = getattr(meal, "meal_kind", None)
                components = getattr(meal, "components", [])
                if kind in {"catalog", "external", "skipped"}:
                    inherited_day = False
                if kind == "catalog":
                    calculated = calculate_components(components, meal.scene, foods=foods,
                                                      recorded=getattr(meal, "recorded", False))
                    observed = True
                    if not _matches_labels(meal, foods):
                        return False
                elif kind in {"external", "skipped"} and not components:
                    # 未安排餐位不代表没有消费或摄入。两类占位均须保留未知值。
                    calculated = {"energy_kcal": None, "cost_rmb": None}
                elif prior_day is not None and index < len(prior_day.meals) and not components:
                    # A public-only copy can lose B's optional components during a time-only revision.
                    old_meal = prior_day.meals[index]
                    if (meal.foods, meal.meal_kcal, meal.cost_rmb) != (old_meal.foods, old_meal.meal_kcal, old_meal.cost_rmb):
                        return False
                    details = getattr(old_meal, "nutrition", {})
                    calculated = {"energy_kcal": old_meal.meal_kcal, "cost_rmb": old_meal.cost_rmb,
                                  **{name: details.get(name) for name in _MACROS}}
                    observed |= old_meal.meal_kcal is not None
                else:
                    return False
                if enriched or hasattr(meal, "serving") or hasattr(meal, "actual"):
                    if (type(meal.recorded) is not bool or meal.recorded != hasattr(meal, "actual")
                            or meal.date != key or meal.meal_slot not in slots
                            or getattr(meal, "locked", False) is not locked_slot(facts, day, key, meal.meal_slot)):
                        return False
                    if meal.recorded:
                        if kind not in {"catalog", "external"} or not receipt_origin(
                                profile, context, prior, key, meal.meal_slot, "actual", meal.actual):
                            return False
                        actual = payment_evidence(meal.actual, [meal.actual["quote"]])
                        price = actual.get("amount_rmb")
                        calculated.update(cost_rmb=price, price_type="user_reported" if price is not None else "unknown")
                        observed |= price is not None
                    limit = slot_limit(facts, key, meal.meal_slot)
                    passed = meal.cost_rmb <= limit if limit is not None and meal.cost_rmb is not None else None
                    if (meal.budget_rmb != limit or meal.budget_passed is not passed or
                            (passed is False and not meal.recorded)):
                        return False
                    if kind == "catalog":
                        recipe = getattr(meal, "recipe", {})
                        if set(recipe) - {"dish_name", "preparation"} or ("dish_name" in recipe and not receipt_origin(
                                profile, context, prior, key, meal.meal_slot, "dish_name", recipe["dish_name"])):
                            return False
                        if (meal.price_type != calculated["price_type"] or meal.nutrition != calculated
                                or meal.serving != expected_serving(meal, facts, upstream, audit.get("inventory"),
                                                                   audit=audit, day=day)):
                            return False
                    else:
                        placeholder = "unplanned" if kind == "skipped" else "unknown"
                        details = dict.fromkeys((*_MACROS, "fiber_g", "sodium_mg", "purine_mg"))
                        details.update(nutrition_type=placeholder, price_type=placeholder)
                        details.update(calculated)
                        if (hasattr(meal, "serving") or hasattr(meal, "recipe") or
                                meal.price_type != details["price_type"] or meal.nutrition != details):
                            return False
                if meal.meal_kcal != calculated["energy_kcal"] or meal.cost_rmb != calculated["cost_rmb"]:
                    return False
                amounts.append(calculated)

            def total(field):
                values = [row.get(field) for row in amounts]
                return None if any(x is None for x in values) else round(math.fsum(values), 2)

            cost, energy = total("cost_rmb"), total("energy_kcal")
            if enriched or groups:
                account = bill(day, budget)
                cost = account["total"]
                if (day.known_cost_subtotal_rmb != account["subtotal"]
                        or day.remaining_budget_rmb != account["remaining"]
                        or day.actual_spend_rmb != account["actual"] or day.daily_budget_rmb != budget
                        or account["passed"] is False and not account["actual_only"]):
                    return False
            macros = {field: total(field) for field in _MACROS}
            complete_macros = macros if all(x is not None for x in macros.values()) else None
            if (day.total_cost_rmb, day.total_intake_kcal) != (cost, energy):
                return False
            if enriched and day.total_purine_mg != total("purine_mg"):
                return False  # 目录缺值不能被当作零，或据此宣称某个摄入上限通过。
            if day.macros_g is not None and day.macros_g != complete_macros:
                # A public copy may have only the already verified aggregates.
                if not inherited_day or day.macros_g != prior_day.macros_g:
                    return False
            if enriched or groups:
                if day.budget_passed is not account["passed"]:
                    return False
                continue
            if budget is not None and math.fsum(item["cost_rmb"] or 0 for item in amounts) > budget:
                return False
            expected = True if budget is not None and cost is not None and len(day.meals) == 3 else None
            if day.budget_passed is not expected:
                return False
        if timing_evidence is not None:
            from tools.external_meal_time import replay
            checked = replay(profile, menu, context)
            return (not observed and checked is not None and prior is None and budget is None
                    and timing_evidence.snippet == json.dumps(checked, ensure_ascii=False))
        return observed
    except (ValueError, TypeError, LookupError, AttributeError, ArithmeticError, OSError, ImportError):
        return False


_CATALOG_FIELDS = {"nutrition_calculation", "nutrition_delivery", "calculation"}


def has_catalog_support(result: ExpertResult, support: tuple[str, ...]) -> bool:
    refs = {f"{result.artifact_id}.{field}" for field in _CATALOG_FIELDS}
    return any(item.evidence_id in support and item.source_ref in refs and item.source_type == "TOOL_CALC"
               for item in result.evidences)


def review_candidate(profile: UserHealthProfile, result: ExpertResult, support: tuple[str, ...],
                     *, internal_mock: bool = False, action_checked: ActionReplay | None = None,
                     prior: ExpertResult | None = None,
                     changed: frozenset[str] = frozenset(), context: BlackboardContext | None = None) -> Review:
    menu = result.structured_artifact
    is_menu = isinstance(menu, NutritionArtifact)
    has_catalog_rows = is_menu and any(
        getattr(meal, "components", None) for day in menu.daily_plans.values() for meal in day.meals)
    by_id: dict[str, EvidenceItem] = {}
    reasons: list[str] = []
    action_checked = (
        isinstance(action_checked, ActionReplay) and isinstance(menu, FitnessArtifact)
        and bool(support) and action_checked.matches(profile, context, result, support)
        and all(e.verification_status == "VERIFIED" for e in result.evidences)
    )
    if action_checked:
        reasons.append("按当前画像、餐单与风控版本回放排程工具，产物、引用和判断一致")
    risk_checked = False
    if isinstance(menu, RiskArtifact) and not internal_mock:
        isolated = isolation_status(result.conflicts, result.evidences, result.judgments)
        risk_checked = verified_risk(profile, result, changed, context=context)
        support = tuple(eid for eid in support if eid not in isolated.evidence)
        reasons.append("顾问分项核验已按当前委托和用户来源独立复算"
                       if risk_checked and any(j.topic == "planning.scope" for j in result.judgments)
                       else "当前画像、风控规则与工具结果逐项复核一致，仅限所引规则"
                       if risk_checked else "仅复核了急症筛查，未形成可用于规划的专业结论"
                       if screening_only(profile, result) else "风控依据或适用范围无法独立复核，保留待核实")
    rejected = None
    audited_budget = False
    verified_inputs = invalid_inputs = 0
    catalog_checks: dict[str, bool] = {}
    for evidence in result.evidences:
        status = "PENDING"
        if evidence.verification_status == "INVALID":
            status = "INVALID"
        elif action_checked:
            status = evidence.verification_status
        elif internal_mock and evidence.source_type != "AGENT_CLAIM":
            # The built-in testing registry owns its deterministic fixture evidence.
            status = evidence.verification_status
        elif evidence.source_type == "USER_INPUT":
            matches = _matches_input(evidence, profile)
            if matches is not None:
                status = "VERIFIED" if matches else "INVALID"
                verified_inputs += int(matches)
                invalid_inputs += int(not matches)
        elif risk_checked and evidence.evidence_id not in isolated.evidence and evidence.source_type in ("LOCAL_DB", "TOOL_CALC"):
            status = "VERIFIED"
        elif is_menu and evidence.source_type == "TOOL_CALC":
            ref = evidence.source_ref
            field = ref.removeprefix(result.artifact_id + ".")
            if ref != field and field == "meal_timing":
                # 仅凭当前用户给定的外食时段供行动专家核对，不授予目录餐单或预算凭据。
                passed = _delivery_recheck(profile, result, prior, context, changed, timing_evidence=evidence)
                status = "VERIFIED" if passed else "INVALID"
                reasons.append("外食时段核对通过，菜品与费用未知" if passed else "外食时段未通过核对")
                if not passed and evidence.evidence_id in support:
                    rejected = "外食时段与本轮用户原话不一致"
            elif ref != field and field in _CATALOG_FIELDS:
                if field not in catalog_checks:
                    catalog_checks[field] = (_delivery_recheck(profile, result, prior, context, changed)
                                             if field == "nutrition_delivery" else _catalog_recheck(profile, result))
                catalog_checked = catalog_checks[field]
                status = "VERIFIED" if catalog_checked else "INVALID"
                reasons.append("目录复算通过" if catalog_checked else "目录复算未通过")
                if evidence.evidence_id in support:
                    if catalog_checked:
                        audited_budget = (delivery_budget(profile, menu, changed) is not None
                                              if field == "nutrition_delivery" else profile.daily_budget_rmb is not None)
                    else:
                        rejected = "声明已核验的餐单未通过目录复算"
            elif ref != field and field in {"test", "daily_plans"} and not has_catalog_rows:
                # Older composed registries can supply an explicitly version-bound rollup.
                # This confirms the sum of reported numbers, not their source in a catalog.
                passed = _reported_totals(menu, profile.daily_budget_rmb)
                status = "VERIFIED" if passed else "INVALID"
                reasons.append("餐次汇总复算通过" if passed else "餐次汇总复算未通过")
                audited_budget |= passed and evidence.evidence_id in support and profile.daily_budget_rmb is not None
        by_id[evidence.evidence_id] = evidence.model_copy(update={"verification_status": status})

    # A catalog citation only supports the plan after its structured ingredients
    # have been checked against that very catalog.
    if catalog_checks and all(catalog_checks.values()):
        for eid, evidence in by_id.items():
            if (evidence.source_type == "LOCAL_DB" and evidence.source_ref == "data/nutrition/foods.json"
                    and evidence.verification_status != "INVALID"):
                by_id[eid] = evidence.model_copy(update={"verification_status": "VERIFIED"})

    all_supported = bool(support) and all(
        eid in by_id and by_id[eid].verification_status == "VERIFIED" for eid in support)
    supported = support if all_supported else ()
    if isinstance(menu, RiskArtifact) and not internal_mock:
        # A verified judgment does not implicitly authorize every risk field.
        if not risk_checked or set(support) != set(by_id) - isolated.evidence or len(support) != len(set(support)):
            supported = ()
    if internal_mock and is_menu:
        audited_budget = bool(supported) and _reported_totals(menu, profile.daily_budget_rmb)
    if verified_inputs or invalid_inputs:
        reasons.append(f"输入来源核对：匹配 {verified_inputs} 项，无效 {invalid_inputs} 项")
    if support and not supported:
        reasons.append("整份产物缺少覆盖当前版本的有效依据")
    judgments = list(result.judgments)
    if not internal_mock and not risk_checked and not action_checked:
        # Numeric/provenance checks cannot certify arbitrary claims by the producer.
        judgments = [node.model_copy(update={"status": "DISPUTED"})
                     if node.status in {"PENDING", "ADOPTED", "PRESERVED"} else node for node in judgments]
        # A per-meal rollup can prove arithmetic without certifying the food or the plan.
        if (is_menu and not has_catalog_rows and not support and profile.daily_budget_rmb is not None
                and len(menu.daily_plans) == (profile.plan_days or 7) and all(len(d.meals) == 3 for d in menu.daily_plans.values())
                and _reported_totals(menu, profile.daily_budget_rmb)):
            receipts = [e.evidence_id for e in by_id.values()
                        if e.source_type == "USER_INPUT" and e.source_ref == "profile.daily_budget_rmb"
                        and e.verification_status == "VERIFIED"]
            identity = result.artifact_id + ".engine_daily_sums"
            if receipts and identity not in by_id and all(node.node_id != identity + ".check" for node in judgments):
                sums = {date: math.fsum(m.cost_rmb for m in day.meals)
                        for date, day in menu.daily_plans.items()}
                by_id[identity] = EvidenceItem(
                    evidence_id=identity, source_type="TOOL_CALC", created_by="engine",
                    source_ref=result.artifact_id + ".daily_plans.meals.cost_rmb",
                    snippet=json.dumps(sums, sort_keys=True), verification_status="VERIFIED")
                judgments.append(JudgmentNode(
                    node_id=identity + ".check", owner=result.expert_id, artifact_version=result.artifact_version,
                    topic="申报金额复算", claim="逐餐申报金额之和未超过每日预算，未核实价格来源或餐单适用性。",
                    evidence_ids=[*receipts, identity], depends_on_constraints=["daily_budget_rmb", "plan_start_date"],
                    status="PENDING"))
        if is_menu and has_catalog_support(result, supported):
            node_id = result.artifact_id + ".engine_catalog_review"
            claimed = {item.node_id for item in judgments}
            while node_id in claimed:
                node_id += ".1"
            judgments.append(JudgmentNode(
                node_id=node_id, owner=result.expert_id, artifact_version=result.artifact_version,
                topic="餐单复算", claim="目录餐次的已知费用和营养数值通过复算，未知项保留。",
                evidence_ids=list(supported), depends_on_constraints=["daily_budget_rmb"],
                status="PENDING",
            ))
    return Review(result.model_copy(update={"evidences": list(by_id.values()), "judgments": judgments}),
                  supported, tuple(dict.fromkeys(reasons)), rejected, audited_budget)
