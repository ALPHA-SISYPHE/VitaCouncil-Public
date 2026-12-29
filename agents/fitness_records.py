"""已完成活动的工具回执。实绩不生成虚构的开始时间，也不会把热量变成进食处方。"""

from __future__ import annotations

import re

from core.schemas import EvidenceItem, ExpertId, JudgmentNode
from tools.activity_energy import apply_records, estimate
from tools.activity_reference import METHOD_URL, guidance_reference, source_reference
from agents.fitness_followup import published_activity, thread_activity
from agents.fitness_schedule import latest_nutrition


def preview_mismatch(answer, preview):
    """只核对答复里声称已完成的写入、明确标注的热量与本轮回执，不猜测原话意图。"""
    if not preview:
        return False
    if re.search(r"已经?(?:经|替你|为你|帮你|成功|正式|将这次活动)?(?:记录|记下|记入|录入|保存|更新|写入|计入|更正)", answer):
        return True
    row = preview["activity"]
    numbers = re.finditer(r"(额外消耗|净消耗|总消耗|累计消耗|消耗)[约为是大概 ]{0,4}"
                          r"([0-9]{1,7}(?:\.[0-9]+)?)\s*(?:千卡|大卡|kcal)", answer, re.I)
    for m in numbers:
        choices = {"额外消耗": ["net_kcal"], "净消耗": ["net_kcal"],
                   "总消耗": ["gross_kcal"]}.get(m[1], ["net_kcal", "gross_kcal"])
        values = [row[key] for key in choices if row[key] is not None]
        if preview["net_per_kg"] is not None and "每公斤" in answer[max(0,m.start()-10):m.start()]:
            values.append(preview["net_per_kg"])
        if not any(abs(float(m[2]) - v) <= max(1, v * 0.03) for v in values):
            return True
    return False


def preview_receipt(payload):
    """只读工具已算出结果时，即使自然语言总结失败，仍保留用户可用的核算。"""
    row = payload["activity"]
    intensity = f"按{row['reference']}（{row['intensity']}）估计"
    active = ("约 " if row["active_estimated"] else "") + str(row["active_min"])
    text = f"{row['label']} 实际活动 {active} 分钟，{intensity}。"
    if row["net_kcal"] is not None:
        text += f"额外消耗约 {row['net_kcal']:g} 千卡，含静息在内共约 {row['gross_kcal']:g} 千卡。"
    elif payload["net_per_kg"] is not None:
        text += f"19–59 岁成人每公斤体重的额外消耗约为 {payload['net_per_kg']:g} 千卡，未套用个人体重。"
    else:
        text += "年龄不在此表适用范围，未估算个人消耗。"
    if row.get("assumption"):
        text += row["assumption"].rstrip("。") + "。"
    return text + "这次只做估算，未写入活动记录。"


def _receipt(payload, plan):
    row, lines = payload["activity"], []
    active, elapsed = row["active_min"], row["elapsed_min"]
    amount = ("约 " if row["active_estimated"] else "") + str(active)
    duration = f"共 {elapsed} 分钟，其中实际活动 {amount} 分钟" if elapsed and elapsed != active else f"实际活动 {amount} 分钟"
    lines.append(f"{row['date']} {row['label']}，{duration}。")
    if row["net_kcal"] is not None:
        lines.append(f"活动时段含静息共约 {row['gross_kcal']:g} 千卡，"
                     f"扣掉静息后额外消耗约 {row['net_kcal']:g} 千卡。")
    elif payload["net_per_kg"] is not None:
        lines.append(f"每公斤体重约多消耗 {payload['net_per_kg']:g} 千卡。还缺体重，个人热量先留空。")
    else:
        lines.append("这份强度参考适用于 19–59 岁成人，未套算你的个人热量。")
    if payload["action"] == "correct":
        before = payload["previous_net_kcal"]
        change = payload["change_net_kcal"]
        correction = f"已替换原先的 {before:g} 千卡估算，" if before is not None else "已更正原记录，"
        if change:
            correction += f"比上次{'增加' if change > 0 else '减少'}约 {abs(change):g} 千卡，"
        lines.append(correction + "没有重复累加。")
    if row.get("replaces_start_time"):
        lines.append(f"当天 {row['replaces_start_time']} 的训练按这次实际完成量计。")
    if row["baseline_included"]:
        lines.append("这项活动已在日常消耗中计入，不再另加。")
    day = plan.daily_totals.get(row["date"])
    if day and (total := day.estimated_exercise_kcal_per_day) is not None and total != row["net_kcal"]:
        lines.append(f"当天计划与实绩合计，基线以外约 {total:g} 千卡。")
    if day and day.total_tdee_kcal is not None:
        lines.append(f"含日常消耗基线，当天总消耗预计约 {day.total_tdee_kcal:g} 千卡。")
    if row.get("assumption"):
        lines.append(row["assumption"].rstrip("。") + "。")
    lines.append(f"按[成人体力活动纲要 {row['source_code']}]({row['source_url']}) 中的"
                 f"{row['reference']}（{row['intensity']}，{row['met']:g} MET）粗估。")
    return "".join(lines)


def _evidence(row):
    return [
        EvidenceItem(
            evidence_id="ev_activity_source", source_type="TOOL_CALC", source_ref=row["source_url"],
            snippet=(f"2024 成人体力活动纲要，{row['source_code']}，{row['reference']}，"
                     f"{row['intensity']}，{row['met']:g} MET。仅作成人群体估算。"),
            created_by=ExpertId.FITNESS_SCHEDULE, verification_status="VERIFIED"),
        EvidenceItem(
            evidence_id="ev_activity_energy", source_type="TOOL_CALC", source_ref=METHOD_URL,
            snippet=(f"{row['date']} 实际活动{'约' if row['active_estimated'] else ''}{row['active_min']} 分钟。"
                     f"额外千卡按 ({row['met']:g} − 1) × 3.5 × 体重（公斤）÷ 200 × 活动分钟估算。"
                     "等待未计入，修正时替换同一条记录。"),
            created_by=ExpertId.FITNESS_SCHEDULE, verification_status="VERIFIED"),
    ]


def estimate_and_record(args, profile, context, days, state, *, empty_artifact, recommit):
    """新实绩与更正只接收本轮授权。上一轮有计划时再走原提交工具，重验当前限制。"""
    if state.red_flag:
        raise ValueError("当前有运动安全提醒，请先暂停并按提醒处理。")
    basis = published_activity(profile, context, days) or thread_activity(profile, context, days)
    previous = basis.activity if basis else None
    rows = getattr(previous, "activity_log", [])
    payload, records = estimate(args, profile, context, previous=rows, plan=previous)
    if records is None:
        return payload
    # 模型可能先要求复核原训练。只准在完全未改动的复核结果上补实绩，不吞掉其他修改。
    retained = (previous is not None and state.artifact is not None
                and (getattr(state.artifact, "planning_audit", {}) or {}).get("turn_outcome") == "retained"
                and state.artifact.exercise_sessions == previous.exercise_sessions)
    if state.artifact is not None and not retained:
        raise ValueError("本轮已有提交，未重复写入活动。")
    if basis is None and context.memory_hints.get("follow_up_activity_basis"):
        raise ValueError("无法核对上一版活动，请先确认记录和日期。")
    if previous and previous.exercise_sessions:
        if not retained:
            result = recommit(basis.commit_arguments())
            if not result.get("committed"):
                return {**result, "estimate": payload, "recorded": False}
        plan = state.artifact
        meta = state.metadata
    else:
        plan = empty_artifact(profile, days, "activity_log")
        plan.planning_audit = {"mode": "model_tool_loop", "scope": "activity_log",
                               "constraints": {"scene": "any", "equipment": "any", "intensity": "any",
                                               "allowed_resources": [{"scene": "any", "equipment": "any"}],
                                               "knee_injury": False, "knee_injury_quote": None},
                               "selected_dates": []}
        meta = {"evidences": [], "judgments": [], "conflicts": [], "uncertainties": [], "notes": [],
                "scope": "activity_log"}
    nutrition = latest_nutrition(context)
    apply_records(plan, records, nutrition.structured_artifact if nutrition else None)
    row = payload["activity"]
    day = plan.daily_totals.get(row["date"])
    payload.update(recorded=True, committed=True,
                   actual_net_kcal=plan.actual_totals[row["date"]],
                   day_increment_kcal=day.estimated_exercise_kcal_per_day if day else None)
    plan.planning_audit.update(activity_change=dict(args), turn_outcome="recorded", changed_dates=[row["date"]])
    refs = [source_reference(row), guidance_reference("energy")]
    for entry in plan.planning_audit.get("health_references", []):
        if entry not in refs:
            refs.append(entry)
    plan.planning_audit["health_references"] = refs
    evidence = _evidence(row)
    evidence.append(EvidenceItem(
        evidence_id="ev_activity_input", source_type="USER_INPUT", source_ref="profile.raw_text",
        snippet=args["quote"], created_by=ExpertId.FITNESS_SCHEDULE, verification_status="VERIFIED"))
    meta["evidences"].extend(evidence)
    meta["judgments"].append(JudgmentNode(
        node_id="j_activity_actual", owner=ExpertId.FITNESS_SCHEDULE,
        topic="活动实绩复算", claim=f"{row['date']} 的 {row['label']} 按实际活动时间重算，同一场活动只计一次。",
        artifact_version=1, status="PENDING", evidence_ids=[item.evidence_id for item in evidence],
        depends_on_constraints=["weight_kg", "raw_text"],
    ))
    meta["uncertainties"].extend(payload["notes"])
    meta["activity_receipt"] = _receipt(payload, plan)
    state.artifact, state.metadata = plan, meta
    return payload
