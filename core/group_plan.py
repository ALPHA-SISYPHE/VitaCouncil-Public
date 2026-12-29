"""把本轮已发布的逐日明细交给用户。引用、委派和试算不产生新的业务成果。"""
from __future__ import annotations

from datetime import date
from math import fsum, isfinite
import re

from core.group_safety import unsafe_publication
from core.schemas import ExpertId


_FOOD = ExpertId.NUTRITIONIST
_SLOT = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "snack": "加餐"}


def estimate(day):
    """只读已核算餐位合计。实付、合并付款、未核价及缺餐均不可当成全天估价。"""
    total = day.total_cost_rmb
    if (not day.meals or total is None or total < 0 or not isfinite(total)
            or getattr(day, "payment_groups", None) or getattr(day, "actual_spend_rmb", None) is not None
            or any(getattr(m, "recorded", False) or m.cost_rmb is None or m.cost_rmb < 0
                   or getattr(m, "meal_kind", "") != "catalog" for m in day.meals)):
        return None
    if abs(fsum(m.cost_rmb for m in day.meals) - total) > 0.005:
        return None
    return round(total, 2)


def _selected(state, plan):
    from core.discussion import enabled
    if (not enabled(state) or not plan or state.immediate_alerts or state.exercise_reassessment_required
            or getattr(plan, "exercise_stop", None) or state.pending_conditions or state.quarantined_claims
            or state.entry_profile.get("cancelled_by_change") or state.entry_profile.get("pending_fields")
            or state.entry_profile.get("schedule_review_pending") or plan.unresolved_conflicts
            or plan.quarantine_notes or state.entry_profile.get("pending_labs")):
        return set()
    scope = state.entry_profile.get("team_scope") or {}
    show = {key for key in scope.get("show", ()) if key in ("meals", "daily_costs", "activities")}
    if not (state.published_menu_id and plan.meal_plan):
        show -= {"meals", "daily_costs"}
    if (not state.published_activity_basis or not plan.exercise_and_schedule
            or not plan.exercise_and_schedule.exercise_sessions or state.entry_profile.get("hold_activity")):
        show.discard("activities")
    return show


def readback(state, plan):
    """核对来源与当前可见的原话。只读复算的试价和实际发布的逐日价分别处理。"""
    from core.discussion import enabled, visible
    prior = state.follow_up
    if (not enabled(state) or not prior or not prior.meal_basis or prior.archived_window
            or not plan.meal_plan or not state.published_menu_id
            or (state.entry_profile.get("team_scope") or {}).get("ask_only") is not True):
        return {}
    rows = [r for r in state.artifacts if r.expert_id == _FOOD and r.artifact_id == state.published_menu_id]
    if len(rows) != 1:
        return {}
    row, = rows
    audit = getattr(row.structured_artifact, "planning_audit", None) or {}
    check = audit.get("consultation_check") or {}
    proof = check.get("published_menu") or {}
    if (audit.get("scope") != "published_menu_recheck" or audit.get("turn_outcome") != "answer_only"
            or check.get("omitted_fields") != [] or proof.get("status") != "verified"
            or getattr(row, "message_source", None) != "expert" or not row.token_usage.llm_calls
            or not getattr(row, "group_post", None) or getattr(row, "delivery_review_required", False)
            or any((audit.get("based_on") or {}).get(k) != prior.meal_basis.get(k)
                   for k in ("artifact_id", "artifact_version", "session_id"))):
        return {}
    card = visible(state, plan).get(row.artifact_id)
    if (not card or card.get("verification") != "verified"
            or card.get("public_text") != row.chat_message or card.get("source") != "expert"):
        return {}
    published = plan.meal_plan.daily_plans
    totals = proof.get("daily_costs") or []
    if any(entry["date"] not in published or estimate(published[entry["date"]]) is None
           or estimate(published[entry["date"]]) != entry.get("total_cost_rmb") for entry in totals):
        return {}
    return proof


def presentation(state, plan):
    """正文已由专家完整交付的列不再重发，其他列从正式版本附上。"""
    keys = _selected(state, plan)
    if not keys:
        return {}
    proof = readback(state, plan)
    complete = {k for k in ("meals", "daily_costs") if proof.get("covers_all_" + k) is True}
    return {"attached": sorted(keys - complete), "already_shown": sorted(keys & complete)}


def _line(value):
    # 只显示服务端给出的单行内容，不将用户文本解释为 Markdown 块、外链或系统发言。
    if not isinstance(value, str) or unsafe_publication(value):
        return ""
    return re.sub(r"[<>\[\]#*|\x60]", "", " ".join(value.split()))[:480]


def _meal(m):
    slot = _SLOT.get(getattr(m, "meal_slot", ""), "餐食")
    kind = getattr(m, "meal_kind", "")
    if kind == "skipped":
        return f"{slot}未安排"
    if kind == "catalog":
        name = _line((getattr(m, "serving", {}) or {}).get("order")) or _line("、".join(m.foods))
    else:
        name = "外部餐食，内容待确认"
    stamp = ("已记录" if getattr(m, "recorded", False) else
             "餐时待定" if getattr(m, "pending_time", None) else f"{m.start_time}–{m.end_time}")
    return f"{stamp} {slot}　{name or '详见餐单'}"


def appendix(state, plan):
    show = presentation(state, plan).get("attached")
    if not show:
        return ""
    days = getattr(plan.meal_plan, "daily_plans", {}) if set(show) & {"meals", "daily_costs"} else {}
    sessions = plan.exercise_and_schedule.exercise_sessions if "activities" in show else []
    dates = sorted({d for d, day in days.items() if day.meals} | {s.date for s in sessions if s.date})
    lines = []
    for d in dates:
        day = days.get(d)
        title = f"**{d}（周{'一二三四五六日'[date.fromisoformat(d).weekday()]}）**"
        if "daily_costs" in show and day and day.meals:
            total = estimate(day)
            if total is not None:
                complete = {getattr(m, "meal_slot", None) for m in day.meals} >= {"breakfast", "lunch", "dinner"}
                title += f"　{'三餐' if complete and len(day.meals) == 3 else '已排餐位'}估计 {total:.2f} 元"
            elif getattr(day, "actual_spend_rmb", None) is not None or getattr(day, "payment_groups", None):
                from core.delivery_summary import _meal_cost
                title += "　" + _meal_cost({d: day}, state.profile.daily_budget_rmb)
            else:
                title += "　餐费尚未核全"
        items = []
        if "meals" in show and day:
            for m in day.meals:
                items.append(("" if getattr(m, "pending_time", None) else m.start_time, _meal(m)))
        for s in sessions:
            if s.date == d:
                items.append((s.start_time, f"{s.start_time}–{s.end_time}　{_line(s.label)}"))
        lines.append("\n".join([title, *("- " + name for _, name in sorted(items))]))
    return "\n\n".join(lines)
