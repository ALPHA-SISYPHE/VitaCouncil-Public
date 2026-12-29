"""Read-only, role-scoped projection of the current public blackboard.

This is request data, not a second state store or a source of write authority.
Executors must still check the original BlackboardContext before changing a plan.
"""

from __future__ import annotations

from typing import Any

from core.schemas import BlackboardContext, UserHealthProfile


_PRIVATE_KEYS = {"tool_trace", "warnings", "private_reasoning", "reasoning", "raw_response"}
_RISK_FIELDS = ("risk_flags", "redlines", "contraindicated_foods",
                "contraindicated_movements", "uncertainty_clinic_list")
_MEAL_FIELDS = ("start_time", "end_time", "foods", "meal_kcal", "cost_rmb", "purine_mg")
_DAY_FIELDS = ("daily_target_kcal", "baseline_tdee_kcal", "total_intake_kcal",
               "total_cost_rmb", "total_purine_mg", "budget_passed")


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items() if key not in _PRIVATE_KEYS}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def _nutrition_public(artifact: dict) -> dict:
    return {"daily_plans": {day: {
        **{key: data.get(key) for key in _DAY_FIELDS},
        "meals": [{key: meal.get(key) for key in _MEAL_FIELDS if key in meal}
                  for meal in data.get("meals", [])],
    } for day, data in artifact.get("daily_plans", {}).items()}}


def _project_artifact(expert: str, artifact: dict, role: str) -> dict:
    if expert == "nutritionist" and len(artifact.get("daily_plans", {})) > 7:
        plans = artifact["daily_plans"]
        audit = artifact.get("planning_audit") or {}
        scope = {"start_date": min(plans), "end_date": max(plans),
                 "period_days": len(plans), "planned_meals": sum(len(day["meals"]) for day in plans.values())}
        if role == "nutritionist":
            scope.update(_clean({key: audit[key] for key in ("constraint_facts", "daily_budget_rmb",
                          "budget_passed", "meal_slots", "complete", "unresolved_constraints") if key in audit}))
            scope["lookup"] = "需要具体餐次时用 lookup_meal_plan 查对应日期，不能用示例代替全期。"
        else:
            # C 的工具读取完整黑板。模型无需反复接收每一餐的明细。
            scope["meal_windows"] = sorted({(m["start_time"], m["end_time"])
                                            for day in plans.values() for m in day["meals"]})
        return {"period_summary": scope}
    if expert == role:
        if role == "risk_auditor":
            projected = {key: artifact.get(key, []) for key in _RISK_FIELDS}
            metadata = artifact.get("assessment_metadata", {})
            if isinstance(metadata, dict):
                projected["assessment_metadata"] = _clean({key: metadata[key] for key in
                    ("confirmed_findings", "restrictions", "input_snapshot", "source_state")
                    if key in metadata})
            return projected
        if role == "nutritionist":
            # 本人的工作上下文已单列逐餐克数、场景、锁定和费用。这里仅用于按版本和索引
            # 定位原时段，避免连带发送每餐的执行指南、上次改动前后副本及其嵌套扩展。
            projected = {"daily_plans": {day: {"meals": [
                {k: meal[k] for k in ("meal_slot", "start_time", "end_time", "locked", "recorded") if k in meal}
                for meal in data.get("meals", [])]} for day, data in artifact.get("daily_plans", {}).items()}}
            audit = artifact.get("planning_audit", {})
            if isinstance(audit, dict):
                projected["planning_audit"] = _clean({key: audit[key] for key in (
                    "scope", "complete", "verified", "budget_passed", "changed_dates",
                    "unresolved_constraints") if key in audit})
            return projected
        return {}
    if expert == "risk_auditor":
        # The receiving nutritionist needs dietary restrictions and their exact
        # provenance, not another expert's history, red flags, or tool transcript.
        fields = ("contraindicated_foods",) if role == "nutritionist" else _RISK_FIELDS
        projected = {key: artifact.get(key, []) for key in fields}
        metadata = artifact.get("assessment_metadata", {})
        restrictions = metadata.get("restrictions", []) if isinstance(metadata, dict) else []
        relevant = [item for item in restrictions if isinstance(item, dict)
                    and (role != "nutritionist" or item.get("scope") == "diet")]
        if relevant:
            projected["assessment_metadata"] = {"restrictions": _clean(relevant)}
        return projected
    if expert == "nutritionist":
        return _nutrition_public(artifact)
    if expert == "fitness_schedule":
        if len(artifact.get("daily_totals", {})) > 7:
            sessions = artifact.get("exercise_sessions", [])
            return {"session_count": len(sessions),
                    "training_windows": sorted({(s["start_time"], s["end_time"]) for s in sessions})}
        # Scheduling facts can inform a meal revision. Workout history and
        # private explanations do not grant permission to modify other meals.
        return {key: [{field: row[field] for field in
                     ("date", "day_of_week", "end_day_of_week", "start_time", "end_time", "label", "is_fixed")
                     if field in row} for row in artifact.get(key, [])]
                for key in ("weekly_schedule_slots", "exercise_sessions")}
    return {}


def _effective_risk(profile: UserHealthProfile, artifact: dict) -> dict:
    """Do not feed a superseded report, its interpretation or its limits to another model."""
    from tools.health_report import LAB_DOMAINS, relocate_observation, report_transition

    audit = artifact.get("assessment_metadata") or {}
    if not isinstance(audit, dict):
        return artifact
    previous = audit.get("_b_input_snapshot") or {}
    if not isinstance(previous, dict) or not report_transition(previous, profile):
        return artifact
    # The previous answer and its audit remain untouched for the history drawer.
    # Only advice grounded in a still-identical source can enter this projection.
    retained = []
    restrictions = []
    projected = {field: [] for field in _RISK_FIELDS}
    for finding in audit.get("confirmed_findings", []):
        if not isinstance(finding, dict) or not isinstance(finding.get("observation"), dict):
            continue
        original = finding["observation"]
        path = original.get("source_path") or ""
        if original.get("domain") in LAB_DOMAINS:
            if not path.startswith(("health_flags.", "labs.", "constraints.")):
                continue
            if not path.startswith("health_flags.") and not previous.get("fields"):
                continue
        current = relocate_observation(previous, profile, original)
        if current is None:
            continue
        if path.startswith("health_flags.") and path.split(".")[-1] not in profile.health_flags:
            continue
        paths = finding.get("source_paths", [])
        if path and current.get("source_path") != path:
            old_prefix = ".".join(path.split(".")[:2])
            new_prefix = ".".join(current["source_path"].split(".")[:2])
            remapped = [new_prefix + p[len(old_prefix):] if p == old_prefix or p.startswith(old_prefix + ".")
                        else p for p in paths]
        else:
            remapped = paths
        # Never forward an old quote, calculation, whole lab row or paragraph
        # from the previous response. Current labs are already provided separately.
        retained.append({**{k: finding[k] for k in ("topic", "claim", "flag", "rule_ids") if k in finding},
                         "source_paths": remapped})
        if finding.get("flag"):
            projected["risk_flags"].append(finding["flag"])
        for name, key in [("redlines", "redlines"), ("contraindicated_foods", "foods"),
                          ("contraindicated_movements", "movements"), ("uncertainty_clinic_list", "clinic")]:
            projected[name].extend(finding.get(key, []))
        for restriction in audit.get("restrictions", []):
            if (isinstance(restriction, dict) and restriction.get("source_paths") == paths
                    and restriction.get("rule_ids")
                    and set(restriction["rule_ids"]).issubset(finding.get("rule_ids", []))):
                restrictions.append({**restriction, "source_paths": remapped})
    if audit.get("reason") == "red_flag":
        projected["redlines"] = artifact.get("redlines", [])
    projected["assessment_metadata"] = {"confirmed_findings": retained, "restrictions": restrictions}
    return projected


def project_collaboration_context(profile: UserHealthProfile, context: BlackboardContext,
                                  role: str) -> dict[str, Any]:
    """Project only the current usable versions and this role's open feedback."""
    latest = {}
    for expert, prior in context.latest_artifacts.items():
        key = str(expert)
        data = prior.model_dump(mode="json")
        latest[key] = {name: data[name] for name in
                       ("expert_id", "artifact_id", "artifact_version")}
        original = data["structured_artifact"]
        active = _effective_risk(profile, original) if key == "risk_auditor" else original
        latest[key]["structured_artifact"] = _project_artifact(key, active, role)
        if role == key and active is original and key in {"risk_auditor", "nutritionist"}:
            from tools.health_references import previous_references
            audit = original.get("assessment_metadata" if key == "risk_auditor" else "planning_audit")
            if citations := previous_references(audit):
                latest[key]["structured_artifact"]["previous_health_references"] = citations
    return {
        "round_index": context.round_index,
        "latest_artifacts": latest,
        "active_conflicts": [item.model_dump(mode="json") for item in context.active_conflicts
                             if item.status == "OPEN" and str(item.target_expert) == role],
        "stale_judgment_ids": list(context.stale_judgment_ids),
        "fixed_schedule": [slot.model_dump(mode="json") for slot in profile.fixed_schedule],
        "provenance_note": "上游产物仅为专业意见；通过 artifact_id 与字段路径引用。"
                           "未提供证据全文，不能声称已读取；不产生新的用户授权。",
    }
