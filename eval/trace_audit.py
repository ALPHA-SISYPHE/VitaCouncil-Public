"""对群聊 SessionSnapshot 做只读一致性验货并导出标准追溯 JSON。"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from core.budget_review import delivery_budget
from core.conflict_identity import identify_meal_collision
from core.conflict_review import menu_collisions
from core.schemas import PublicModel, SessionSnapshot
from tools.nutrition_delivery import (check_payment_groups, expected_serving, locked_slot, payment_evidence,
                                      public_fields, public_meal_fields, slot_limit)
from tools.nutrition_tools import calculate_components, catalog_snapshot


SLOTS = ("breakfast", "lunch", "dinner")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MEAL_ENUMS = {
    "meal_slot": SLOTS,
    "meal_kind": ("catalog", "external", "skipped"),
    "scene": ("home", "canteen", "takeaway", "convenience", "external", "banquet"),
}
MEAL_FIELDS = (
    "start_time", "end_time", "foods", "meal_kcal", "cost_rmb",
)
_MEAL_PATH = re.compile(
    r"daily_plans(?:\.|\[|/)(\d{4}-\d{2}-\d{2})\]?(?:\.|/)(?:meals(?:\[|/))(\d+)\]?",
    re.IGNORECASE,
)
_TEAMMATE_MEAL_PATH = re.compile(
    r"nutritionist:([^:]+):(\d{4}-\d{2}-\d{2}):meals\[(\d+)\]",
    re.IGNORECASE,
)
_CONFLICT_MEAL_PATH = re.compile(
    r"【餐次定位】\s*(\d{4}-\d{2}-\d{2})\s+meals\[(\d+)\]",
    re.IGNORECASE,
)


def _json_value(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


def _public_protocol_value(value: Any) -> Any:
    """Return nested public model fields while excluding all model extensions."""
    if isinstance(value, PublicModel):
        return {
            name: _public_protocol_value(getattr(value, name))
            for name in type(value).model_fields
        }
    if isinstance(value, dict):
        return {key: _public_protocol_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_public_protocol_value(item) for item in value]
    return value


def _published_nutrition_value(artifact: Any, *, catalog: bool = False, source: bool = True) -> Any:
    """只对候选应用发布裁剪。终版本身仍应如实比较，避免再次裁剪掩盖篡改。"""
    published = _public_protocol_value(artifact)
    if artifact is None:
        return published
    placeholders = {"external": "外部餐食（详情未知）", "skipped": "未安排餐位"}
    hide_targets = catalog or any(
        getattr(meal, "meal_kind", None) in ("external", "skipped")
        for day in artifact.daily_plans.values() for meal in day.meals
    )
    for key, day in artifact.daily_plans.items():
        target = published["daily_plans"][key]
        enriched = any(hasattr(meal, "recorded") for meal in day.meals)
        if catalog and (enriched or not source):
            if source:
                target.update(public_fields(day))
            else:
                target.update(day.model_extra or {})
        if source and hide_targets:
            target.update(daily_target_kcal=None, baseline_tdee_kcal=None, total_purine_mg=None)
        for meal, item in zip(day.meals, target["meals"]):
            if catalog:
                if source and enriched:
                    item.update(public_meal_fields(meal))
                if not source:
                    item.update({k: v for k, v in (meal.model_extra or {}).items() if k != "pending_time"})
                for name, allowed in MEAL_ENUMS.items():
                    value = getattr(meal, name, None)
                    if value in allowed or (not source and hasattr(meal, name)):
                        item[name] = value
            kind = getattr(meal, "meal_kind", None)
            if source and kind in ("external", "skipped"):
                item["foods"] = [placeholders[kind]]
    return published


def _latest(snapshot, role):
    return max((a for a in snapshot.artifacts if a.expert_id == role),
               key=lambda a: a.artifact_version, default=None)


def _meal_map(artifact: Any) -> dict[tuple[str, int], dict[str, Any]]:
    if artifact is None:
        return {}
    result: dict[tuple[str, int], dict[str, Any]] = {}
    for day, plan in artifact.daily_plans.items():
        for index, meal in enumerate(plan.meals):
            result[(day, index)] = meal.model_dump(mode="json")
    return result


def _metadata(plan: Any) -> dict:
    audit = getattr(plan, "planning_audit", None)
    return audit if isinstance(audit, dict) else {}


def _check_window(profile, days, period_days, label, failures):
    """历史快照未声明周期时按照原约定校验七日。"""
    dates = sorted(date.fromisoformat(key).toordinal() for key in days)
    if (not dates or len(dates) != (period_days or 7)
            or dates != list(range(dates[0], dates[0] + len(dates)))
            or (profile.plan_days is not None and len(dates) != profile.plan_days)
            or (profile.plan_start_date and min(days) != profile.plan_start_date)):
        failures.append(f"{label}日期范围与计划首日、周期或连续日期不一致")


def _meal_scope(plan, failures):
    """餐位身份由请求指定，修订授权的下标始终取自当天的实际数组。"""
    audit = _metadata(plan)
    summary = audit.get("period_summary", {})
    if not isinstance(summary, dict):
        failures.append("餐单 period_summary 格式错误")
        summary = {}
    slots = audit.get("meal_slots", summary.get("meal_slots", list(SLOTS)))
    if (not isinstance(slots, list) or not slots or not all(s in SLOTS for s in slots)
            or len(set(slots)) != len(slots)):
        failures.append("餐单 meal_slots 缺失、重复或无效")
        slots = list(SLOTS)
    if "meal_slots" in summary and slots != summary["meal_slots"]:
        failures.append("餐单 meal_slots 与 period_summary 不一致")
    days = sorted(plan.daily_plans)
    if audit.get("requested_scope") in ("single_meal", "single_day"):
        days = [key for key in days if plan.daily_plans[key].meals]
        if len(days) != 1 or (audit["requested_scope"] == "single_meal" and len(slots) != 1):
            failures.append("单日或单餐的日期、餐位数量不一致")
    expected = {(day, slot) for day in days for slot in slots}
    for day in days:
        meals = plan.daily_plans[day].meals
        observed = [getattr(meal, "meal_slot", None) for meal in meals]
        # 七日旧协议只有下标，首次发布的新版需核对每个实际餐位。
        named = "meal_slots" in audit or "meal_slots" in summary or any(s is not None for s in observed)
        if len(meals) != len(slots) or (named and any(observed.count(s) != 1 for s in slots)):
            failures.append(f"{day} 餐位与请求的 meal_slots 不一致")
        if any(getattr(meal, "date", day) != day for meal in meals):
            failures.append(f"{day} 单餐日期未落在对应日期")
    return days, slots, expected


def _artifact_chain(snapshot: SessionSnapshot, failures: list[str]) -> list[dict[str, Any]]:
    grouped: dict[str, list[Any]] = defaultdict(list)
    seen_ids: set[str] = set()
    for artifact in snapshot.artifacts:
        if artifact.artifact_id in seen_ids:
            failures.append(f"产物ID重复：{artifact.artifact_id}")
        seen_ids.add(artifact.artifact_id)
        grouped[str(artifact.expert_id)].append(artifact)

    chains: list[dict[str, Any]] = []
    for expert, artifacts in sorted(grouped.items()):
        artifacts.sort(key=lambda item: item.artifact_version)
        versions: dict[int, Any] = {}
        for artifact in artifacts:
            if artifact.artifact_version in versions:
                failures.append(f"{expert} 版本号重复：v{artifact.artifact_version}")
            versions[artifact.artifact_version] = artifact
        for version, artifact in sorted(versions.items()):
            if version == 1:
                if artifact.revised_from is not None:
                    failures.append(f"{artifact.artifact_id} 首版不得有 revised_from")
            else:
                previous = versions.get(version - 1)
                if previous is None:
                    failures.append(f"{expert} 版本链缺少 v{version - 1}，无法核对 {artifact.artifact_id}")
                elif artifact.revised_from != previous.artifact_id:
                    failures.append(
                        f"{artifact.artifact_id} revised_from 应为 {previous.artifact_id}，"
                        f"实际为 {artifact.revised_from!r}"
                    )

        revisions: list[dict[str, Any]] = []
        for version, artifact in sorted(versions.items()):
            if version <= 1:
                continue
            previous = versions.get(version - 1)
            if previous is None or str(artifact.expert_id) != "nutritionist":
                continue
            before = _meal_map(previous.structured_artifact)
            after = _meal_map(artifact.structured_artifact)
            keys = sorted(set(before) | set(after))
            changed = [
                {"date": day, "meal_index": index,
                 "before": before.get((day, index)), "after": after.get((day, index))}
                for day, index in keys if before.get((day, index)) != after.get((day, index))
            ]
            retained = {
                field: sum(
                    1 for key in set(before) & set(after)
                    if before[key].get(field) == after[key].get(field)
                )
                for field in MEAL_FIELDS
            }
            unchanged = sum(1 for key in set(before) & set(after) if before[key] == after[key])
            revisions.append({
                "from_artifact_id": previous.artifact_id,
                "to_artifact_id": artifact.artifact_id,
                "before_meal_count": len(before),
                "after_meal_count": len(after),
                "changed_meals": changed,
                "unchanged_meal_count": unchanged,
                "compared_meal_count": len(set(before) & set(after)),
                "field_retained_counts": retained,
            })
        chains.append({"expert_id": expert, "versions": [
            {"artifact_id": a.artifact_id, "version": a.artifact_version,
             "revised_from": a.revised_from}
            for a in artifacts
        ], "revisions": revisions})
    return chains


def _meal_allowed_targets(snapshot: SessionSnapshot, conflict: Any) -> set[tuple[str, int]]:
    evidence_by_id = {item.evidence_id: item for item in snapshot.evidences}
    allowed: set[tuple[str, int]] = set()
    target_artifact_id = conflict.target_artifact_id
    has_locator = False
    for evidence_id in conflict.evidence_ids:
        evidence = evidence_by_id.get(evidence_id)
        if evidence is None:
            continue
        ref = evidence.source_ref
        teammate = _TEAMMATE_MEAL_PATH.search(ref)
        path = _MEAL_PATH.search(ref)
        if not (teammate or path):
            continue
        has_locator = True
        # 旧引擎的 AGENT_CLAIM 定位可为 PENDING。终版采纳的判断仍逐项要求 VERIFIED。
        if evidence.verification_status == "INVALID":
            continue
        if teammate:
            if not target_artifact_id or teammate.group(1) == target_artifact_id:
                allowed.add((teammate.group(2), int(teammate.group(3))))
        elif not target_artifact_id or ref.startswith(tuple(target_artifact_id + sep for sep in ".[/")):
            allowed.add((path.group(1), int(path.group(2))))
    # 只有没有结构化定位时才使用旧描述，防止描述扩大范围或覆盖其他版本的引用。
    if not has_locator and (match := _CONFLICT_MEAL_PATH.search(conflict.description)):
        allowed.add((match.group(1), int(match.group(2))))
    return allowed


def _is_descendant_artifact(artifacts_by_id: dict[str, Any], descendant_id: str,
                            ancestor_id: str) -> bool:
    """判断修订结果是否沿同一专家的 revised_from 链继承自某产物。"""
    current = artifacts_by_id.get(descendant_id)
    ancestor = artifacts_by_id.get(ancestor_id)
    if current is None or ancestor is None or current.expert_id != ancestor.expert_id:
        return False
    seen: set[str] = set()
    while current is not None and current.artifact_id not in seen:
        if current.artifact_id == ancestor_id:
            return True
        seen.add(current.artifact_id)
        current = artifacts_by_id.get(current.revised_from) if current.revised_from else None
    return False


def _conflict_code(conflict: Any) -> str:
    return str(getattr(conflict.code, "value", conflict.code))


def _pending_times(snapshot, menu, source, failures):
    """仅允许引擎在真实碰撞的位置补充待确认提示，餐时和内容仍与来源逐项比较。"""
    allowed = defaultdict(set)
    for hit in sorted(menu_collisions(source, snapshot.profile), key=lambda item: item.fixed_index):
        fixed = snapshot.profile.fixed_schedule[hit.fixed_index]
        allowed[hit.meal] = {f"与 {fixed.start_time}–{fixed.end_time} 的固定安排重叠"}
    revisions = {row.artifact_id: row for row in snapshot.artifacts}
    proofs = {row.evidence_id: row for row in snapshot.evidences}
    required = set()
    for conflict in snapshot.conflicts:
        if not (conflict.status == "UNRESOLVED" and conflict.code == "SCHEDULE_COLLISION"
                and conflict.raised_by == "fitness_schedule"):
            continue
        target = revisions.get(conflict.target_artifact_id)
        hit = identify_meal_collision(conflict, target, proofs, snapshot.profile)
        if not hit or hit not in menu_collisions(source, snapshot.profile, conflict=conflict, identity=hit):
            continue
        fixed = snapshot.profile.fixed_schedule[hit.fixed_index]
        required.add(hit.meal)
        if not allowed[hit.meal]:
            allowed[hit.meal].add(f"赶往或离开 {fixed.start_time}–{fixed.end_time} 的安排需要时间")
        if getattr(conflict, "locked_meal", False) and all("保留你的约定" not in s for s in allowed[hit.meal]):
            allowed[hit.meal] = {s + "，保留你的约定，等你确认哪项可以挪" for s in allowed[hit.meal]}
    for key, day in menu.daily_plans.items():
        for index, meal in enumerate(day.meals):
            position = (key, index)
            if hasattr(meal, "pending_time") or position in required:
                note = getattr(meal, "pending_time", None)
                if not isinstance(note, str) or note not in allowed[position]:
                    failures.append(f"{key} 餐位 {index} 的 pending_time 不符合可核验的日程冲突")


def _account_entries(key, day, audit, failures):
    """按原始支付凭据复核覆盖范围。合并支付无逐餐单价，不能再次计费或留作欠款。"""
    groups = getattr(day, "payment_groups", [])
    paid_slots, payments = set(), []
    if groups:
        try:
            checked = check_payment_groups(groups, [r["quote"] for r in groups], {key})
            if checked != groups:
                raise ValueError
            for row in checked:
                paid_slots.update(row["meal_slots"])
                payments.append(row["amount_rmb"])
        except (KeyError, AttributeError, TypeError, ValueError):
            failures.append(f"{key} 合并支付凭据无效或有重复计费")
    facts = audit.get("constraint_facts", [])
    for index, meal in enumerate(day.meals):
        try:
            if not hasattr(meal, "recorded"):
                continue
            slot = meal.meal_slot
            if slot in paid_slots and (meal.cost_rmb is not None or meal.meal_kind != "external"):
                raise ValueError
            if meal.recorded is not hasattr(meal, "actual"):
                raise ValueError
            if meal.recorded:
                actual = payment_evidence(meal.actual, [meal.actual["quote"]])
                if (meal.meal_kind == "skipped" or meal.cost_rmb != actual.get("amount_rmb")
                        or meal.price_type != ("unknown" if meal.cost_rmb is None else "user_reported")):
                    raise ValueError
                if meal.cost_rmb is not None:
                    payments.append(meal.cost_rmb)
            cap = slot_limit(facts, key, slot)
            passed = meal.cost_rmb <= cap if cap is not None and meal.cost_rmb is not None else None
            if (meal.budget_rmb != cap or meal.budget_passed is not passed
                    or getattr(meal, "locked", False) is not locked_slot(facts, day, key, slot)):
                raise ValueError
            if meal.meal_kind == "catalog":
                calculated = calculate_components(meal.components, meal.scene, recorded=meal.recorded)
                if meal.recorded:
                    calculated.update(cost_rmb=meal.cost_rmb, price_type=meal.price_type)
                if (meal.nutrition != calculated or meal.meal_kcal != calculated["energy_kcal"]
                        or meal.cost_rmb != calculated["cost_rmb"] or meal.price_type != calculated["price_type"]
                        or meal.serving != expected_serving(meal, facts, audit["upstream_risk"], audit.get("inventory"),
                                                           audit=audit, day=day)):
                    raise ValueError
        except (KeyError, AttributeError, TypeError, ValueError, ArithmeticError):
            failures.append(f"{key} 餐位 {index} 的实付、限额或目录明细无法复算")
    return paid_slots, payments


@catalog_snapshot()
def _nutrition_audit(snapshot, failures, unknowns):
    menu = snapshot.final_plan.meal_plan if snapshot.final_plan else None
    if menu is None:
        return {"daily": []}
    _check_window(snapshot.profile, menu.daily_plans, menu.period_days, "餐单", failures)
    latest = _latest(snapshot, "nutritionist")
    source = latest.structured_artifact if latest else menu
    audit = _metadata(source)
    reviews = [node for node in snapshot.judgments if latest and node.owner == latest.expert_id
               and node.artifact_version == latest.artifact_version and node.topic == "餐单复算"]
    verified = {e.evidence_id: e.source_type for e in snapshot.evidences if e.verification_status == "VERIFIED"}

    def supported(node):
        return (all(eid in verified for eid in node.evidence_ids)
                and any(verified[eid] in {"TOOL_CALC", "LOCAL_DB"} for eid in node.evidence_ids))

    # 引擎按专家、主题、结论及依赖去重，可能仅展示较早保留的同一判断。
    adopted = set(snapshot.final_plan.adopted_judgment_ids)
    preserved = {(node.claim, tuple(node.depends_on_constraints)) for node in snapshot.judgments
                 if latest and node.owner == latest.expert_id and node.topic == "餐单复算"
                 and node.artifact_version < latest.artifact_version and node.status == "PRESERVED"
                 and node.node_id in adopted and supported(node)}
    catalog = any(node.status in {"ADOPTED", "PRESERVED"} and supported(node)
                  and (node.node_id in adopted or (node.claim, tuple(node.depends_on_constraints)) in preserved)
                  for node in reviews)
    if reviews and not catalog:
        failures.append("终版餐单缺少当前版本已采纳或保留且证据完整的餐单复算判断")
    if latest is None:
        failures.append("终版餐单缺少营养师来源产物")
    else:
        try:
            if (_published_nutrition_value(menu, catalog=catalog, source=False)
                    != _published_nutrition_value(source, catalog=catalog)):
                failures.append(f"终版餐单与营养师最新产物 {latest.artifact_id} 不一致，追溯版本无法闭合")
            if catalog:
                _pending_times(snapshot, menu, source, failures)
        except (KeyError, TypeError, ValueError, AttributeError):
            failures.append("终版餐单公开字段或日程提示无效")
    days, slots, expected = _meal_scope(source, failures)
    try:
        budget = delivery_budget(snapshot.profile, source)
    except (ValueError, TypeError, AttributeError):
        failures.append("餐单每日预算来源与画像或可核实的约束不一致")
        budget = snapshot.profile.daily_budget_rmb

    trace, statuses, costs_by_day = [], [], {}
    missing = 0
    for day, daily in sorted(menu.daily_plans.items()):
        source_day = source.daily_plans.get(day)
        paid_slots, payments = _account_entries(day, source_day, audit, failures) if catalog and source_day else (set(), [])
        kcals = [m.meal_kcal for m in daily.meals]
        costs = [m.cost_rmb for m in daily.meals]
        uncovered = [m for m in daily.meals if getattr(m, "meal_slot", None) not in paid_slots]
        missing_today = sum(m.cost_rmb is None for m in uncovered)
        missing += missing_today
        if (catalog or menu.period_days is not None or "period_summary" in audit) and any(
                getattr(m, "meal_kind", None) in ("external", "skipped")
                and (m.meal_kcal is not None or (m.cost_rmb is not None and not (
                     catalog and m.meal_kind == "external" and getattr(m, "recorded", False) is True
                     and getattr(m, "price_type", None) == "user_reported"))) for m in daily.meals):
            failures.append(f"{day} 外食或未安排餐位的价格与能量必须保持未知")
        if not kcals or None in kcals:
            intake = None
            if kcals:
                unknowns.append(f"{day} 有单餐 meal_kcal 未知，total_intake_kcal 复算结果按未知处理")
            if daily.total_intake_kcal is not None:
                failures.append(f"{day} 无完整餐次热量却填写 total_intake_kcal，可能把None当0")
        else:
            intake = round(math.fsum(kcals), 2)
            if daily.total_intake_kcal is None or not math.isclose(
                    daily.total_intake_kcal, intake, rel_tol=0, abs_tol=0 if catalog else 1):
                failures.append(f"{day} total_intake_kcal 错误：记录 {daily.total_intake_kcal}，单餐合计 {intake}")
        values = [m.cost_rmb for m in uncovered if m.cost_rmb is not None and not (catalog and getattr(m, "recorded", False))]
        subtotal = round(math.fsum(payments + values), 2) if values or payments else None
        total = subtotal if not missing_today else None
        if missing_today:
            unknowns.append(f"{day} 单餐费用不完整，日总费用未知，仅核对已知小计")
        if daily.total_cost_rmb != total:
            failures.append(f"{day} 日餐费合计错误：记录 {daily.total_cost_rmb}，明细合计 {total}")
        if getattr(source_day, "known_cost_subtotal_rmb", subtotal) != subtotal:
            failures.append(f"{day} 已知餐费小计与明细不一致")
        passed = None
        if budget is not None and subtotal is not None:
            if subtotal > budget:
                passed = False
            elif total is not None and len(uncovered) + len(paid_slots) == 3:
                passed = True
            elif total is not None:
                unknowns.append(f"{day} 仅安排部分餐次，全天预算是否达标未知")
        if daily.budget_passed is not passed:
            failures.append(f"{day} budget_passed 与餐次覆盖、已知小计或每日预算不一致，应为 {passed}")
        if costs:
            statuses.append(passed)
        costs_by_day[day] = dict(total_cost_rmb=total, known_cost_subtotal_rmb=subtotal,
                                 daily_budget_rmb=budget, budget_passed=passed, all_slots_present=len(costs) == 3)
        if catalog and source_day and any(hasattr(m, "recorded") for m in source_day.meals):
            actual = round(math.fsum(payments), 2) if payments else None
            remaining = round(budget - subtotal, 2) if budget is not None and subtotal is not None else None
            if (getattr(daily, "actual_spend_rmb", ...) != actual or getattr(daily, "remaining_budget_rmb", ...) != remaining
                    or getattr(daily, "daily_budget_rmb", ...) != budget):
                failures.append(f"{day} 实付合计、日限额或剩余额度无法复算")
            costs_by_day[day]["remaining_budget_rmb"] = remaining
            if payments:
                costs_by_day[day]["actual_spend_rmb"] = actual
        if (catalog and source_day and any(hasattr(m, "recorded") for m in source_day.meals)
                and daily.total_purine_mg is not None
                and any((getattr(m, "nutrition", {}) or {}).get("purine_mg") is None for m in source_day.meals)):
            failures.append(f"{day} 单餐嘌呤含量缺失，不能记录已核实的嘌呤总量")
        if daily.total_purine_mg is None and costs:
            unknowns.append(f"{day} 嘌呤总量为None，保留为未知而非0")
        trace.append({
            "date": day, "meal_kcals": kcals,
            "calculated_total_intake_kcal": intake,
            "recorded_total_intake_kcal": daily.total_intake_kcal,
            "intake_status": "checked" if intake is not None else "unknown",
            "meal_costs_rmb": costs, "calculated_total_cost_rmb": total,
            "recorded_total_cost_rmb": daily.total_cost_rmb,
            "known_cost_subtotal_rmb": subtotal, "budget_rmb": budget,
            "budget_passed": daily.budget_passed, "total_purine_mg": daily.total_purine_mg,
            "purine_status": "unknown" if daily.total_purine_mg is None else "reported",
        })

    if "daily_costs" in audit:
        receipts = audit["daily_costs"]
        if (not isinstance(receipts, list) or len(receipts) != len(costs_by_day)
                or not all(isinstance(r, dict) and isinstance(r.get("date"), str) for r in receipts)
                or {r["date"] for r in receipts} != costs_by_day.keys()):
            failures.append("餐单 daily_costs 日期重复、缺失或无效")
        else:
            for row in receipts:
                for field, value in costs_by_day[row["date"]].items():
                    if row.get(field, ...) != value:
                        failures.append(f"{row['date']} daily_costs.{field} 与餐费复算结果不一致")
    entries = [m for daily in menu.daily_plans.values() for m in daily.meals]
    amounts = [row["known_cost_subtotal_rmb"] for row in costs_by_day.values() if row["known_cost_subtotal_rmb"] is not None]
    known = round(math.fsum(amounts), 2) if amounts else None
    covered = bool(entries) and len(entries) == len(expected)
    for day in days:
        if day not in menu.daily_plans or len(menu.daily_plans[day].meals) != len(slots):
            covered = False
        elif catalog:
            observed = [getattr(m, "meal_slot", None) for m in menu.daily_plans[day].meals]
            covered &= all(observed.count(slot) == 1 for slot in slots)
    summary = {
        "start_date": min(days, default=None), "end_date": max(days, default=None),
        "period_days": len(days), "meal_slots": slots, "planned_meals": len(entries),
        "catalog_meals": sum(getattr(m, "meal_kind", None) == "catalog" for m in entries),
        "unknown_cost_meals": missing, "known_cost_subtotal_rmb": known,
        "total_cost_rmb": known if covered and not missing else None,
        "budget_passed": False if False in statuses else True if statuses and all(statuses) else None,
        "all_requested_slots_present": covered, "whole_days": covered and len(slots) == 3,
    }
    for name, calculated in (
        ("period_summary", summary),
        ("coverage", {"planned_meals": len(entries), "expected_meals": len(expected)}),
    ):
        recorded = audit.get(name)
        if isinstance(recorded, dict):
            for field, value in calculated.items():
                if (field in recorded or catalog) and recorded.get(field, ...) != value:
                    failures.append(f"餐单 {name}.{field} 与复算结果 {value} 不一致")
    if "budget_passed" in audit and audit["budget_passed"] is not summary["budget_passed"]:
        failures.append("餐单预算复算状态与 planning_audit.budget_passed 不一致")
    return {"daily": trace, "period_summary": summary}


def _energy_audit(snapshot, failures, unknowns):
    fitness = snapshot.final_plan.exercise_and_schedule if snapshot.final_plan else None
    if fitness is None:
        return []
    menu = snapshot.final_plan.meal_plan
    days = fitness.daily_totals
    _check_window(snapshot.profile, days, fitness.period_days, "行动计划", failures)
    if menu and days.keys() != menu.daily_plans.keys():
        failures.append("餐单与行动计划的日期范围不一致")
    latest = _latest(snapshot, "fitness_schedule")
    audit = _metadata(latest.structured_artifact) if latest else {}
    live = audit.get("mode") == "model_tool_loop"
    if latest:
        expected = _public_protocol_value(latest.structured_artifact)
        if live:
            for row in expected["daily_totals"].values():
                row["total_tdee_kcal"] = None
        if expected != _public_protocol_value(fitness):
            failures.append(f"终版行动计划与行动专家最新产物 {latest.artifact_id} 不一致")
    elif fitness.period_days is not None or any(item.date for item in fitness.exercise_sessions):
        failures.append("终版行动计划缺少行动专家来源产物")
    else:
        unknowns.append("旧七日汇总缺少行动来源，无法比较版本")

    # 固定日程可以逐周重复。运动明细在一个周期内只能对应到一个实际日期。
    weekdays = {key: WEEKDAYS[date.fromisoformat(key).weekday()] for key in days}
    sessions = defaultdict(list)
    for item in fitness.exercise_sessions:
        day = item.date
        if day is None and len(days) <= 7:
            day = next((key for key, weekday in weekdays.items() if weekday == item.day_of_week), None)
        if not day or weekdays.get(day) != item.day_of_week:
            failures.append(f"行动 {item.label} 的日期 {item.date} 缺失、越界或与星期不符")
            continue
        sessions[day].append(item.exercise_kcal)
    if "selected_dates" in audit and sorted(sessions) != audit["selected_dates"]:
        failures.append("行动 selected_dates 与动作实际日期不一致")
    if live and "selected_dates" in audit:
        def occurrences(rows):
            return Counter((row.date, row.day_of_week, row.start_time, row.end_time, row.label)
                           for row in rows if not row.is_fixed)

        missing = occurrences(fitness.exercise_sessions) - occurrences(fitness.weekly_schedule_slots)
        if missing:
            failures.append(f"行动日程未覆盖准确日期和时段的动作：{next(iter(missing))}")
        if not fitness.exercise_sessions:
            failures.append("已交付的行动计划缺少动作明细")

    trace = []
    for day, activity in sorted(days.items()):
        values = sessions.get(day, [])
        exercise = activity.estimated_exercise_kcal_per_day
        calculated = None
        if live and values and ((snapshot.profile.weight_kg is None and any(v is not None for v in values))
                               or (snapshot.profile.weight_kg is not None and None in values)):
            failures.append(f"{day} 动作能量与体重资料是否可用不一致")
        if values and None not in values:
            calculated = math.fsum(values)
        elif not values and fitness.exercise_sessions and snapshot.profile.weight_kg is not None:
            calculated = 0.0
        if calculated is not None:
            if exercise is None or not math.isclose(exercise, calculated, rel_tol=0, abs_tol=1e-6):
                failures.append(f"{day} 运动增量 {exercise} 与当日动作合计 {calculated:g} 不一致")
        elif (values or live) and exercise is not None:
            failures.append(f"{day} 运动消耗明细未知，不能填报运动增量 {exercise}")
        daily = menu.daily_plans.get(day) if menu else None
        base = daily.baseline_tdee_kcal if daily else None
        total = activity.total_tdee_kcal
        if base is None or exercise is None or total is None:
            unknowns.append(f"{day} baseline/运动增量/total_tdee 有缺失，叠加关系未知")
            status = "unknown"
        else:
            status = "checked"
            if not math.isclose(total, base + exercise, abs_tol=1.0):
                failures.append(f"{day} total_tdee_kcal={total:.1f} 不等于 baseline {base:.1f} + "
                                f"exercise {exercise:.1f} = {base + exercise:.1f}")
        trace.append({
            "date": day, "baseline_tdee_kcal": base,
            "session_count": len(values), "calculated_exercise_kcal": calculated,
            "estimated_exercise_kcal_per_day": exercise,
            "total_tdee_kcal": total, "status": status,
        })
    return trace


def _indexed_meals(plan):
    return {(day, getattr(meal, "meal_slot", None)): meal.model_dump(mode="json")
            for day, row in plan.daily_plans.items() for meal in row.meals
            if getattr(meal, "meal_slot", None) in SLOTS}


def _replay_meal_edits(latest, artifacts, conflicts, basis, failures):
    # 用户授权改餐按 meal_slot 出具回执。之后的专家定向修订则相对
    # 同轮上一版、按 meal_index 记录。先逐版重放，不能把最后一步当成整轮差异。
    cursor = latest
    walked = set()
    while cursor.revised_from and _metadata(cursor.structured_artifact).get("revision_input_artifact_id"):
        info = _metadata(cursor.structured_artifact)
        previous = artifacts.get(cursor.revised_from)
        if (cursor.artifact_id in walked or not previous or previous.expert_id != "nutritionist"
                or info["revision_input_artifact_id"] != previous.artifact_id
                or _metadata(previous.structured_artifact).get("based_on") != basis):
            failures.append("追问协作回执没有对应的上一版餐单或 based_on 不符")
            return None
        walked.add(cursor.artifact_id)
        staged = _indexed_meals(previous.structured_artifact)
        changes = info.get("changed_meals")
        events = info.get("tool_trace")
        if not isinstance(changes, list) or not isinstance(events, list):
            failures.append("追问协作回执缺少餐次或工具记录")
            return None
        receipts = []
        for event in events:
            if not isinstance(event, dict) or event.get("tool") != "apply_scoped_meal_revision":
                continue
            args, result = event.get("arguments"), event.get("result")
            if not isinstance(result, dict) or result.get("status") != "revised":
                continue
            rows = result.get("changed_meals")
            if not isinstance(args, dict) or not isinstance(rows, list) or len(rows) != 1:
                failures.append("追问协作工具的成功回执不完整")
                continue
            row = rows[0]
            day, index = args.get("date"), args.get("meal_index")
            old = previous.structured_artifact.daily_plans.get(day) if isinstance(day, str) else None
            if (old is None or type(index) is not int or not 0 <= index < len(old.meals)
                    or not isinstance(row, dict) or row.get("date") != day or row.get("meal_index") != index
                    or row.get("observed_artifact_id") != previous.artifact_id
                    or row.get("observed_artifact_version") != previous.artifact_version
                    or not row.get("conflict_ids") or row.get("conflict_ids") != args.get("conflict_ids")):
                failures.append("追问协作工具指令、冲突或上一版餐位不一致")
                continue
            key = day, getattr(old.meals[index], "meal_slot", None)
            ids = row["conflict_ids"]
            if (not isinstance(ids, list) or any(not isinstance(cid, str) or cid not in conflicts
                    or conflicts[cid].resolution_artifact_id != cursor.artifact_id for cid in ids)):
                failures.append("追问协作工具回执未引用对应的修订冲突")
            if key not in staged or row.get("before") != staged[key]:
                failures.append(f"追问协作回执与调整前不符：{key}")
            elif isinstance(row.get("after"), dict) and isinstance(row.get("before"), dict):
                for field in ("start_time", "end_time"):
                    previous_time = row["before"].get(field)
                    if (args.get("expected_" + field) != previous_time
                            or args.get("new_" + field, previous_time) != row["after"].get(field)):
                        failures.append(f"追问协作时段与指令不一致：{key}")
                        break
            staged[key] = row.get("after")
            receipts.append(row)
        if (receipts != changes or sorted({r["date"] for r in receipts}) != info.get("changed_dates")
                or staged != _indexed_meals(cursor.structured_artifact)):
            failures.append("追问协作工具回执与实际改动不一致")
        cursor = previous

    return cursor


def _follow_up_audit(latest, artifacts, conflicts, parent, failures, unknowns):
    """追问会另起版本链。没有依据快照时只验证当轮回执，不推断保留率。"""
    source = latest.structured_artifact
    audit = _metadata(source)
    basis = audit.get("based_on")
    if not isinstance(basis, dict) or not basis.get("artifact_id"):
        if parent is not None:
            failures.append("追问餐单缺少可与原快照核对的 based_on 来源")
        return None

    cursor = _replay_meal_edits(latest, artifacts, conflicts, basis, failures)
    if cursor is None:
        return None
    audit = _metadata(cursor.structured_artifact)
    current = _indexed_meals(cursor.structured_artifact)
    changes = audit.get("changed_meals", [])
    edits = {}
    if not isinstance(changes, list):
        failures.append("追问 changed_meals 格式错误")
        changes = []
    for row in changes:
        if (not isinstance(row, dict) or not isinstance(row.get("date"), str)
                or row.get("meal_slot") not in SLOTS):
            failures.append("追问回执缺少日期或餐位")
            continue
        key = row["date"], row["meal_slot"]
        if key in edits or key not in current or current[key] != row.get("after"):
            failures.append(f"追问回执餐次重复或与本轮餐单不一致：{key}")
        edits[key] = row.get("before")
    if sorted({day for day, slot in edits}) != audit.get("changed_dates", []):
        failures.append("追问 changed_dates 与餐次变更回执不一致")
    intent = audit.get("turn_intent") or {}
    if edits and audit.get("turn_outcome") in ("rejected", "unchanged", "answer_only"):
        failures.append("追问声称未改动，却返回了变更餐次")
    if edits and isinstance(intent, dict) and isinstance(intent.get("targets"), list) and intent["targets"]:
        targets = [(row.get("date"), row.get("meal_slot")) for row in intent["targets"] if isinstance(row, dict)]
        if len(targets) != len(edits) or any(key not in targets for key in edits):
            failures.append("追问改动与指定日期、餐位不一致")
    events = audit.get("tool_trace")
    if edits and isinstance(events, list):
        writes = [event for event in events if isinstance(event, dict) and event.get("tool")
                  in ("apply_scoped_meal_revision", "calculate_meal_or_plan")]
        if writes and all(event["tool"] == "apply_scoped_meal_revision" for event in writes):
            args = [event["arguments"] for event in writes if isinstance(event.get("arguments"), dict)]
            if any(not any((row.get("date"), row.get("meal_slot")) == key for row in args) for key in edits):
                failures.append("追问改动了定向修订工具指令以外的餐次")
    report = {"based_on": basis, "changed_meals": [{"date": d, "meal_slot": s} for d, s in sorted(edits)],
              "unchanged_meal_count": None}
    if cursor is not latest:
        initial = {**current, **edits}
        final = _indexed_meals(source)
        report["changed_meals"] = [{"date": d, "meal_slot": s} for (d, s), meal in sorted(final.items())
                                    if initial.get((d, s)) != meal]
    if parent is None:
        unknowns.append("追问未提供原餐单快照，无法独立确认其余餐次是否保留")
        return report
    prior = _latest(parent, "nutritionist")
    if (not prior or not parent.final_plan or not parent.final_plan.meal_plan
            or parent.session_id != basis.get("session_id") or prior.artifact_id != basis.get("artifact_id")
            or prior.artifact_version != basis.get("artifact_version")):
        failures.append("追问 based_on 与提供的原餐单会话或版本不一致")
        return report
    _nutrition_audit(parent, failures, [])
    before = _indexed_meals(prior.structured_artifact)
    diff = {key for key in before.keys() | current.keys() if before.get(key) != current.get(key)}
    if diff != edits.keys() or before.keys() != current.keys():
        failures.append(f"追问实际变更与所报餐位不一致：{sorted(diff ^ edits.keys())}")
    for key, item in edits.items():
        if before.get(key) != item:
            failures.append(f"追问 {key} 改前餐次与原版本不一致")
    if cursor is not latest:
        current = _indexed_meals(source)
        diff = {key for key in before.keys() | current.keys() if before.get(key) != current.get(key)}
        report["changed_meals"] = [{"date": d, "meal_slot": s} for d, s in sorted(diff)]
    report["unchanged_meal_count"] = len((before.keys() & current.keys()) - diff)
    return report


def audit_snapshot(snapshot: SessionSnapshot, *, parent_snapshot: SessionSnapshot | None = None) -> dict[str, Any]:
    """回报失败项、未知项与版本/餐单差异；不改写快照。"""
    failures: list[str] = []
    unknowns: list[str] = []
    artifacts_by_id = {item.artifact_id: item for item in snapshot.artifacts}
    artifact_chains = _artifact_chain(snapshot, failures)

    evidence_by_id = {item.evidence_id: item for item in snapshot.evidences}
    if len(evidence_by_id) != len(snapshot.evidences):
        failures.append("evidence_id 重复，无法唯一反查")
    judgment_by_id = {item.node_id: item for item in snapshot.judgments}
    if len(judgment_by_id) != len(snapshot.judgments):
        failures.append("judgment node_id 重复，无法唯一反查")

    quarantined_evidence: set[str] = set()
    conflicts_by_id = {item.conflict_id: item for item in snapshot.conflicts}
    alert_ids = {
        event.payload.conflict_id for event in snapshot.events
        if event.type == "quarantine_alert"
    }
    for conflict_id in alert_ids:
        conflict = conflicts_by_id.get(conflict_id)
        if conflict and _conflict_code(conflict) != "MISSING_CRITICAL_LAB":
            quarantined_evidence.update(conflict.evidence_ids)
    quarantine_dispatch_conflicts = {
        conflict_id
        for dispatch in snapshot.dispatch_logs
        if str(dispatch.action) == "QUARANTINE_AND_REFOCUS"
        for conflict_id in dispatch.triggered_by_conflicts
    }
    for conflict in snapshot.conflicts:
        for evidence_id in conflict.evidence_ids:
            if evidence_id not in evidence_by_id:
                failures.append(f"冲突 {conflict.conflict_id} 引用了不存在的证据：{evidence_id}")
        if conflict.status == "RESOLVED" and not conflict.resolution_artifact_id and (_conflict_code(conflict) not in {"OFF_TOPIC_DRIFT", "PSEUDOSCIENCE_DETECTED"} or conflict.conflict_id not in quarantine_dispatch_conflicts):
            failures.append(f"已解决冲突 {conflict.conflict_id} 缺 resolution_artifact_id")
        if conflict.target_artifact_id and conflict.target_artifact_id not in artifacts_by_id:
            failures.append(f"冲突 {conflict.conflict_id} 的目标产物不存在：{conflict.target_artifact_id}")
        if conflict.resolution_artifact_id and conflict.resolution_artifact_id not in artifacts_by_id:
            failures.append(f"冲突 {conflict.conflict_id} 的 resolution_artifact_id 不存在：{conflict.resolution_artifact_id}")
        if conflict.status == "RESOLVED" and conflict.resolution_artifact_id:
            resolved_artifact = artifacts_by_id.get(conflict.resolution_artifact_id)
            if resolved_artifact and conflict.target_artifact_id and (
                    conflict.resolution_artifact_id == conflict.target_artifact_id
                    or not _is_descendant_artifact(
                        artifacts_by_id, conflict.resolution_artifact_id, conflict.target_artifact_id)):
                failures.append(f"冲突 {conflict.conflict_id} 的解决产物不属于目标产物的后续修订链")

    adopted_ids = snapshot.final_plan.adopted_judgment_ids if snapshot.final_plan else []
    if len(set(adopted_ids)) != len(adopted_ids):
        failures.append("final_plan.adopted_judgment_ids 含重复ID")
    for judgment_id in adopted_ids:
        judgment = judgment_by_id.get(judgment_id)
        if judgment is None:
            failures.append(f"终版引用了不存在的判断：{judgment_id}")
            continue
        if judgment.status not in {"ADOPTED", "PRESERVED"}:
            failures.append(f"终版引用判断 {judgment_id} 状态为 {judgment.status}，不是 ADOPTED/PRESERVED")
        if not judgment.evidence_ids:
            failures.append(f"终版引用判断 {judgment_id} 没有证据ID")
        for evidence_id in judgment.evidence_ids:
            evidence = evidence_by_id.get(evidence_id)
            if evidence is None:
                failures.append(f"判断 {judgment_id} 引用了不存在的证据：{evidence_id}")
            elif evidence.verification_status != "VERIFIED":
                failures.append(f"判断 {judgment_id} 引用了无效或未核验证据：{evidence_id}")
            if evidence_id in quarantined_evidence:
                failures.append(f"终版判断 {judgment_id} 混入已隔离证据：{evidence_id}")
        if not any(a.expert_id == judgment.owner and a.artifact_version == judgment.artifact_version
                   for a in snapshot.artifacts):
            failures.append(f"判断 {judgment_id} 的所属专家/产物版本无法定位")

    condition_trace: list[dict[str, Any]] = []
    for index, change in enumerate(snapshot.condition_changes, start=1):
        updated, preserved = set(change.updated_ids), set(change.preserved_ids)
        overlap = updated & preserved
        if overlap:
            failures.append(f"条件变更 #{index} updated_ids 与 preserved_ids 重叠：{sorted(overlap)}")
        for judgment_id in sorted(updated | preserved):
            if judgment_id not in judgment_by_id:
                failures.append(f"条件变更 #{index} 引用无法定位的旧判断：{judgment_id}")
        for artifact_id in change.result_artifact_ids:
            if artifact_id not in artifacts_by_id:
                failures.append(f"条件变更 #{index} 引用了不存在的结果产物：{artifact_id}")
        condition_trace.append({
            "index": index,
            "new_condition_text": change.new_condition_text,
            "structured_patch": _json_value(change.structured_patch),
            "before_profile": change.before_profile.model_dump(mode="json"),
            "after_profile": change.after_profile.model_dump(mode="json"),
            "target_experts": [str(x) for x in change.target_experts],
            "updated_ids": sorted(updated),
            "preserved_ids": sorted(preserved),
            "result_artifact_ids": change.result_artifact_ids,
        })

    dispatch_trace: list[dict[str, Any]] = []
    revision_dispatches: dict[str, list[Any]] = defaultdict(list)
    unresolved_triggered: set[str] = set()
    for dispatch in sorted(snapshot.dispatch_logs, key=lambda item: (item.timestamp, item.step_index)):
        if dispatch.result_artifact_id and dispatch.result_artifact_id not in artifacts_by_id:
            failures.append(f"调度步骤 {dispatch.step_index} 返回了不存在的产物：{dispatch.result_artifact_id}")
        for conflict_id in dispatch.triggered_by_conflicts:
            conflict = conflicts_by_id.get(conflict_id)
            if conflict is None:
                failures.append(f"调度步骤 {dispatch.step_index} 引用了不存在的冲突：{conflict_id}")
                continue
            if dispatch.action == "REVISE_ARTIFACT" and dispatch.result_artifact_id:
                revision_dispatches[dispatch.result_artifact_id].append(conflict)
                if conflict.status == "RESOLVED":
                    quarantine_resolved = (
                        _conflict_code(conflict) in {"OFF_TOPIC_DRIFT", "PSEUDOSCIENCE_DETECTED"}
                        and conflict.conflict_id in quarantine_dispatch_conflicts
                    )
                    if quarantine_resolved and not conflict.resolution_artifact_id:
                        pass
                    elif not conflict.resolution_artifact_id:
                        failures.append(f"resolved conflict {conflict_id} lacks resolution_artifact_id")
                    elif conflict.resolution_artifact_id not in artifacts_by_id:
                        failures.append(f"conflict {conflict_id} resolution artifact does not exist")
                    elif not _is_descendant_artifact(
                            artifacts_by_id, conflict.resolution_artifact_id, dispatch.result_artifact_id):
                        failures.append(f"conflict {conflict_id} resolution artifact is outside revision chain")
                else:
                    unresolved_triggered.add(conflict_id)
        dispatch_trace.append({
            **dispatch.model_dump(mode="json"),
            "triggered_conflicts": [
                conflicts_by_id[cid].model_dump(mode="json")
                for cid in dispatch.triggered_by_conflicts if cid in conflicts_by_id
            ],
        })

    unresolved_ids = unresolved_triggered | {
        conflict.conflict_id for conflict in snapshot.conflicts
        if conflict.status in {"OPEN", "UNRESOLVED"}
    }
    for conflict_id in sorted(unresolved_ids):
        unknowns.append(f"冲突 {conflict_id} 在会话结束时仍未解决，可能受调度轮数上限影响")

    revision_summary: list[dict[str, Any]] = []
    condition_replan_ids = {
        artifact_id for change in snapshot.condition_changes for artifact_id in change.result_artifact_ids
    }
    for chain in artifact_chains:
        for revision in chain["revisions"]:
            before = artifacts_by_id[revision["from_artifact_id"]].structured_artifact
            after = artifacts_by_id[revision["to_artifact_id"]].structured_artifact
            target = _meal_scope(after, failures)[2] if revision["after_meal_count"] else set()
            allow_initial_completion = (revision["to_artifact_id"] in condition_replan_ids
                                        and revision["before_meal_count"] == 0
                                        and revision["after_meal_count"] == len(target))
            prior = _meal_scope(before, failures)[2] if revision["before_meal_count"] else set()
            if not allow_initial_completion and prior != target:
                failures.append(
                    f"营养师修订 {revision['from_artifact_id']}→{revision['to_artifact_id']} "
                    f"日期或餐位范围改变（{revision['before_meal_count']}→{revision['after_meal_count']}）"
                )
            to_artifact_id = revision["to_artifact_id"]
            related_conflicts = list(revision_dispatches.get(to_artifact_id, []))
            related_conflicts.extend(conflict for conflict in snapshot.conflicts
                                     if conflict.resolution_artifact_id == to_artifact_id
                                     and conflict not in related_conflicts)
            full_day_codes = {"BUDGET_EXCEEDED", "ENERGY_IMBALANCE", "PURINE_EXCEEDED"}
            is_condition_replan = to_artifact_id in condition_replan_ids
            is_full_day_revision = any(_conflict_code(conflict) in full_day_codes
                                       for conflict in related_conflicts)
            is_pure_schedule_revision = (
                bool(related_conflicts)
                and all(_conflict_code(conflict) == "SCHEDULE_COLLISION"
                        for conflict in related_conflicts)
                and not is_condition_replan
            )
            resolved_targets: set[tuple[str, int]] = set()
            if is_pure_schedule_revision:
                for conflict in related_conflicts:
                    resolved_targets |= _meal_allowed_targets(snapshot, conflict)
            changed = {(item["date"], item["meal_index"]) for item in revision["changed_meals"]}
            if changed and is_pure_schedule_revision and not resolved_targets:
                failures.append(
                    f"修订 {to_artifact_id} 有餐次变更，但冲突证据无法定位授权餐次"
                )
            elif changed and is_pure_schedule_revision and resolved_targets and changed - resolved_targets:
                failures.append(
                    f"修订 {to_artifact_id} 改动了冲突定位以外的餐次："
                    f"{sorted(changed - resolved_targets)}"
                )
            if is_condition_replan:
                revision_source = "condition_replan"
            elif is_full_day_revision:
                revision_source = "full_day_conflict"
            elif is_pure_schedule_revision:
                revision_source = "targeted_schedule_conflict"
            elif related_conflicts:
                revision_source = "other_conflict"
            else:
                revision_source = "unattributed"
            revision_summary.append({
                "expert_id": "nutritionist", **revision, "revision_source": revision_source,
                "resolved_conflict_ids": [
                    c.conflict_id for c in snapshot.conflicts
                    if c.status == "RESOLVED" and c.resolution_artifact_id == revision["to_artifact_id"]
                ],
            })

    nutrition_trace = _nutrition_audit(snapshot, failures, unknowns)
    if snapshot.final_plan and snapshot.final_plan.meal_plan:
        latest_menu = _latest(snapshot, "nutritionist")
        if latest_menu:
            receipt = _follow_up_audit(latest_menu, artifacts_by_id, conflicts_by_id,
                                       parent_snapshot, failures, unknowns)
            if receipt is not None:
                nutrition_trace["follow_up"] = receipt
    elif parent_snapshot is not None:
        failures.append("没有可与原快照比较的终版餐单")
    energy_trace = _energy_audit(snapshot, failures, unknowns)

    adopted_trace = []
    for judgment_id in adopted_ids:
        judgment = judgment_by_id.get(judgment_id)
        if not judgment:
            continue
        evidence = [evidence_by_id[eid] for eid in judgment.evidence_ids if eid in evidence_by_id]
        artifact = next((a for a in snapshot.artifacts
                         if a.expert_id == judgment.owner and a.artifact_version == judgment.artifact_version), None)
        adopted_trace.append({
            "judgment": judgment.model_dump(mode="json"),
            "artifact": ({"artifact_id": artifact.artifact_id,
                          "expert_id": str(artifact.expert_id),
                          "artifact_version": artifact.artifact_version,
                          "revised_from": artifact.revised_from} if artifact else None),
            "evidence": [item.model_dump(mode="json") for item in evidence],
        })

    trace = {
        "schema": "artifact_to_plan_trace.v1",
        "session_id": snapshot.session_id,
        "mode": snapshot.mode,
        "status": snapshot.status,
        "profile": snapshot.profile.model_dump(mode="json"),
        "artifacts": [item.model_dump(mode="json") for item in snapshot.artifacts],
        "artifact_version_chains": artifact_chains,
        "revisions": revision_summary,
        "conflicts": [item.model_dump(mode="json") for item in snapshot.conflicts],
        "dispatch_logs": dispatch_trace,
        "events": [item.model_dump(mode="json") for item in snapshot.events],
        "quarantine_events": [
            item.model_dump(mode="json") for item in snapshot.events
            if item.type == "quarantine_alert"
        ],
        "condition_changes": condition_trace,
        "final_plan": ({
            "adopted_judgment_ids": adopted_ids,
            "adopted_judgments_with_evidence": adopted_trace,
            "quarantine_notes": snapshot.final_plan.quarantine_notes,
            "meal_plan": snapshot.final_plan.meal_plan.model_dump(mode="json") if snapshot.final_plan.meal_plan else None,
            "exercise_and_schedule": snapshot.final_plan.exercise_and_schedule.model_dump(mode="json") if snapshot.final_plan.exercise_and_schedule else None,
        } if snapshot.final_plan else None),
        "nutrition_audit": nutrition_trace,
        "energy_overlay_audit": energy_trace,
        "audit": {"passed": not failures, "failure_count": len(failures),
                  "failures": failures, "unknown_count": len(unknowns), "unknowns": unknowns},
    }
    return trace


def load_snapshot(path: Path) -> SessionSnapshot:
    data = json.loads(path.read_text(encoding="utf-8"))
    return SessionSnapshot.model_validate(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="验货 SessionSnapshot 并导出 artifact_to_plan_trace JSON")
    parser.add_argument("snapshot", type=Path, help="SessionSnapshot JSON 输入")
    parser.add_argument("--parent-snapshot", type=Path, help="可选，追问餐单 based_on 指向的已发布原快照")
    parser.add_argument("--trace-out", type=Path, required=True, help="结构化追溯 JSON 输出路径")
    parser.add_argument("--audit-out", type=Path, required=True, help="验货报告 JSON 输出路径")
    args = parser.parse_args(argv)
    try:
        snapshot = load_snapshot(args.snapshot)
        trace = audit_snapshot(snapshot, parent_snapshot=load_snapshot(args.parent_snapshot)
                               if args.parent_snapshot else None)
    except (OSError, json.JSONDecodeError, ValidationError, ValueError) as exc:
        print(f"验货失败：快照读取或协议校验错误：{exc}", file=sys.stderr)
        return 2

    args.trace_out.parent.mkdir(parents=True, exist_ok=True)
    args.audit_out.parent.mkdir(parents=True, exist_ok=True)
    args.trace_out.write_text(json.dumps(trace, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    audit = trace["audit"]
    args.audit_out.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for failure in audit["failures"]:
        print(f"FAIL: {failure}")
    for unknown in audit["unknowns"]:
        print(f"UNKNOWN: {unknown}")
    print(f"追溯导出：{args.trace_out}")
    print(f"验货报告：{args.audit_out}")
    if audit["passed"]:
        print(f"PASS：0 个失败，{audit['unknown_count']} 个未知项如实保留")
        return 0
    print(f"FAIL：{audit['failure_count']} 个问题")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
