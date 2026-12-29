"""只读投影正式餐单中的居家食材。缺少本版证据时不展示备餐清单。"""

from __future__ import annotations

import json
from datetime import date

from agents.live_nutrition import CATALOG_SCENES, SCENES, SLOTS, _recalculate_days, unresolved_food_constraint
from agents.safety_redflags import is_immediate_alert, resolve_safety_alerts
from core.budget_review import delivery_budget
from core.conflict_review import menu_collisions
from core.isolation import business_fields, isolation_status
from core.schemas import BlackboardContext, EvidenceItem, ExpertId, ExpertResult, NutritionArtifact, SessionSnapshot
from core.verification import _matches_labels
from tools import nutrition_tools as catalog
from tools.nutrition_delivery import expected_serving, public_fields, public_meal_fields


def _delivery_evidence(result: ExpertResult) -> tuple[EvidenceItem, EvidenceItem] | None:
    """核对当前版本的原始目录与交付回执，周外估算的回执不能代替餐单。"""
    audit = result.structured_artifact.planning_audit
    if (audit.get("delivery_verified") is not True or audit.get("publishable") is not True
            or audit.get("scope") not in {"model_composed", "published_menu_recheck"}
            or audit.get("validation_status") not in {"passed", "unverified", "incomplete"}
            or audit.get("turn_outcome") not in {None, "revised", "unchanged", "answer_only"}
            or audit.get("uncommitted_constraint_update") or audit.get("planning_limit")
            or audit.get("reason") in {"red_flag", "model_unavailable"}
            or audit.get("mode") in {"safety_check", "offline_fallback"}
            or audit.get("pending_emergency") or audit.get("unresolved_constraints") != []
            or "daily_budget_rmb" not in audit or not isinstance(audit.get("constraint_facts"), list)
            or any(unresolved_food_constraint(fact) for fact in audit["constraint_facts"])
            or audit.get("constraint_violations") != [] or audit.get("data_versions") != catalog.data_versions()):
        return None
    by_id = {item.evidence_id: item for item in result.evidences}
    if len(by_id) != len(result.evidences):
        return None
    source = by_id[result.artifact_id + ".food_catalog"]
    receipt = by_id[result.artifact_id + ".calculation"]
    if (source.source_type != "LOCAL_DB" or source.source_ref != "data/nutrition/foods.json"
            or receipt.source_type != "TOOL_CALC" or receipt.source_ref != result.artifact_id + ".nutrition_delivery"
            or any(item.verification_status != "VERIFIED" or item.created_by != ExpertId.NUTRITIONIST
                   for item in (source, receipt))):
        return None
    fields = ("coverage", "daily_costs", "complete", "verified")
    if json.loads(receipt.snippet) != {key: audit[key] for key in fields}:
        return None
    return source, receipt


def _published_result(snapshot: SessionSnapshot) -> ExpertResult | None:
    final = snapshot.final_plan
    if (snapshot.status != "completed" or getattr(snapshot, "safety_interrupted", False)
            or final is None or final.meal_plan is None
            or final.quarantine_notes or final.unresolved_conflicts or snapshot.pending_clarification):
        return None
    if any(is_immediate_alert(rule["rule_id"]) for rule in resolve_safety_alerts(final.risk_redlines).values()):
        return None
    latest = {row.expert_id: row for row in snapshot.artifacts}
    for row in latest.values():
        plan = row.structured_artifact
        audit = getattr(plan, "assessment_metadata", None) or getattr(plan, "planning_audit", {})
        if audit.get("reason") == "red_flag":
            return None
    menu = latest.get(ExpertId.NUTRITIONIST)
    if not menu or menu.artifact_id != f"nutritionist_{snapshot.session_id}_v{menu.artifact_version}":
        return None
    history = [item for item in snapshot.artifacts if item.expert_id == menu.expert_id]
    if (menu.artifact_version != len(history)
            or menu.revised_from != (history[-2].artifact_id if len(history) > 1 else None)
            or any(item.artifact_version >= menu.artifact_version for item in history[:-1])):
        return None
    dispatch = next((step for step in reversed(snapshot.dispatch_logs) if step.target_expert == menu.expert_id
                     and step.action in {"INVOKE_EXPERT", "REVISE_ARTIFACT", "INCREMENTAL_REPLAN"}), None)
    if not dispatch or dispatch.result_artifact_id != menu.artifact_id:
        return None
    plan = menu.structured_artifact
    risk = {key: item for key, item in latest.items() if key == ExpertId.RISK_AUDITOR}
    if (plan.planning_audit["upstream_risk"] != catalog.risk_food_constraints(BlackboardContext(latest_artifacts=risk))
            or plan.planning_audit["daily_budget_rmb"] != delivery_budget(snapshot.profile, plan)
            or menu_collisions(plan, snapshot.profile)):
        return None
    return menu


def _matches_publication(snapshot: SessionSnapshot, result: ExpertResult,
                         evidence: tuple[EvidenceItem, EvidenceItem]) -> bool:
    """终版去除了食材扩展。只有逐日逐餐与同一份采纳的目录核算一致时才能回取。"""
    final = snapshot.final_plan
    menu = result.structured_artifact
    source, receipt = evidence
    node_id = result.artifact_id + ".engine_catalog_review"
    nodes = [node for node in snapshot.judgments if node.node_id == node_id]
    if len(nodes) != 1 or node_id not in final.adopted_judgment_ids:
        return False
    node = nodes[0]
    if (node.status != "ADOPTED" or node.owner != result.expert_id or node.topic != "餐单复算"
            or node.artifact_version != result.artifact_version or node.superseded_by
            or node.evidence_ids != [receipt.evidence_id]
            or node.model_copy(update={"status": "PENDING"}) not in result.judgments):
        return False
    if any([row for row in snapshot.evidences if row.evidence_id == item.evidence_id] != [item]
           for item in (source, receipt)):
        return False
    isolated = isolation_status(snapshot.conflicts, snapshot.evidences, snapshot.judgments)
    if (node_id in isolated.judgments or {source.evidence_id, receipt.evidence_id} & isolated.evidence
            or min(menu.daily_plans) != snapshot.profile.plan_start_date):
        return False
    # 镜像引擎终版中对外食、留空餐位及未核验日目标的处理，不解析食品展示文字。
    expected = business_fields(menu)
    for key, day in expected["daily_plans"].items():
        day.update(daily_target_kcal=None, baseline_tdee_kcal=None, total_purine_mg=None)
        if any(hasattr(item, "recorded") for item in menu.daily_plans[key].meals):
            day.update(public_fields(menu.daily_plans[key]))
        for meal, original, visible in zip(day["meals"], menu.daily_plans[key].meals,
                                           final.meal_plan.daily_plans[key].meals):
            for field in ("meal_slot", "meal_kind", "scene"):
                if hasattr(visible, field):
                    meal[field] = getattr(original, field)
            if original.meal_kind in {"external", "skipped"}:
                meal["foods"] = ["外部餐食（详情未知）" if original.meal_kind == "external" else "未安排餐位"]
            meal.update(public_meal_fields(original))
    return not isolated.repeats(expected) and expected == final.meal_plan.model_dump()


def _matches_single(result: ExpertResult, evidence: tuple[EvidenceItem, EvidenceItem]) -> bool:
    if (not result.artifact_id.startswith("nutritionist_single_")
            or not result.artifact_id.endswith(f"_v{result.artifact_version}") or result.conflicts
            or result.structured_artifact.planning_audit["upstream_risk"] != catalog.risk_food_constraints(None)):
        return False
    if result.artifact_version == 1:
        if result.revised_from is not None:
            return False
    elif (not result.revised_from.startswith("nutritionist_single_")
          or not result.revised_from.endswith(f"_v{result.artifact_version - 1}")):
        return False
    nodes = [node for node in result.judgments if node.node_id == result.artifact_id + ".nutrition_result"]
    return (len(nodes) == 1 and nodes[0].owner == result.expert_id and not nodes[0].superseded_by
            and nodes[0].artifact_version == result.artifact_version and nodes[0].status == "PENDING"
            and nodes[0].evidence_ids == [item.evidence_id for item in evidence])


@catalog.catalog_snapshot()
def _ingredients(menu: NutritionArtifact) -> list[dict]:
    foods, prices = catalog.load_foods(), catalog.load_prices()
    dates = sorted(menu.daily_plans)
    if (len(dates) != (menu.period_days or 7)
            or (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days != len(dates) - 1):
        return []
    # 变更回执中有精确数量，独立于显示名称及四舍五入后的合计。一次修订可反复改同一餐。
    changed = {(item["date"], item["after"]["meal_slot"]): item["after"]
               for item in menu.planning_audit["changed_meals"]}
    rows = []
    for day in dates:
        meals = menu.daily_plans[day].meals
        slots = [meal.meal_slot for meal in meals]
        if slots != [slot for slot in SLOTS if slot in slots]:
            return []
        for index, meal in enumerate(meals):
            if meal.date != day or meal.scene not in SCENES or meal.start_time >= meal.end_time:
                return []
            if (day, meal.meal_slot) in changed and changed.pop((day, meal.meal_slot)) != meal.model_dump():
                return []
            if meal.meal_kind in {"external", "skipped"}:
                if (meal.components != [] or meal.meal_kcal != meal.nutrition["energy_kcal"]
                        or meal.cost_rmb != meal.nutrition["cost_rmb"]):
                    return []
                continue
            recorded = getattr(meal, "recorded", False)
            if (meal.meal_kind != "catalog" or (meal.scene not in CATALOG_SCENES and not recorded)
                    or not isinstance(meal.components, list)
                    or any(set(part) != {"food_id", "grams"} for part in meal.components)):
                return []
            totals = catalog.calculate_components(meal.components, meal.scene, foods, prices, recorded=recorded)
            if recorded:
                amount = meal.actual.get("amount_rmb")
                totals.update(cost_rmb=amount, price_type="user_reported" if amount is not None else "unknown")
            if hasattr(meal, "serving"):
                audit = menu.planning_audit
                if meal.serving != expected_serving(meal, audit["constraint_facts"], audit["upstream_risk"],
                                                    audit.get("inventory"), audit=audit, day=menu.daily_plans[day]):
                    return []
            if (meal.nutrition != totals or meal.meal_kcal != totals["energy_kcal"]
                    or meal.cost_rmb != totals["cost_rmb"] or not _matches_labels(meal, foods)):
                return []
            if meal.scene == "home" and not getattr(meal, "recorded", False):
                ingredients = []
                stock = {row["food_id"] for row in menu.planning_audit.get("inventory", [])}
                for part in meal.components:
                    food = foods[part["food_id"]]
                    if food["food_id"] != part["food_id"] or not food["name"].strip():
                        return []
                    ingredients.append({"food_id": food["food_id"], "name": food["name"],
                                        "grams": part["grams"], "basis": catalog.preparation_note(food)})
                    if food["food_id"] in stock:
                        ingredients[-1]["from_stock"] = True
                rows.append({"date": day, "meal_index": index, "meal_slot": meal.meal_slot,
                             "ingredients": ingredients})
    # 同步复算天汇总、预算及食材约束。所有写操作只发生在副本上。
    replay = menu.model_copy(deep=True)
    _recalculate_days(replay)
    return rows if not changed and replay == menu else []


def prepare_meals(value: ExpertResult | SessionSnapshot) -> list[dict]:
    """供 HTTP 响应使用，不更改原始轨迹，不从专家发言或周外单餐恢复食材。"""
    try:
        team = isinstance(value, SessionSnapshot)
        result = _published_result(value) if team else value
        if (not isinstance(result, ExpertResult) or getattr(result, "safety_interrupted", False)
                or result.expert_id != ExpertId.NUTRITIONIST
                or not isinstance(result.structured_artifact, NutritionArtifact)):
            return []
        evidence = _delivery_evidence(result)
        if not evidence:
            return []
        if team:
            if not _matches_publication(value, result, evidence):
                return []
        elif not _matches_single(result, evidence):
            return []
        return _ingredients(result.structured_artifact)
    except (LookupError, TypeError, ValueError, AttributeError, ArithmeticError, OSError):
        # 缺项、旧目录、缺失文件或不能复算时，原对话仍可正常读取。
        return []
