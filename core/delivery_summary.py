"""把本轮可交付的判断、餐单、行动与已核对差异组织成同一份答复。"""
from __future__ import annotations

from collections import Counter
from datetime import date
from math import fsum

from core.schemas import ExpertId
from tools.nutrition_period import PORTION_NOTICE, portion_review

_RISK, _MENU, _MOVE = ExpertId.RISK_AUDITOR, ExpertId.NUTRITIONIST, ExpertId.FITNESS_SCHEDULE
_NAMES = {_RISK: "健康风险", _MENU: "饮食", _MOVE: "运动与作息"}
_SLOTS = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐"}
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _stamp(day):
    if not day:
        return "第一个训练日"
    d = date.fromisoformat(day)
    return f"{d.month} 月 {d.day} 日（周{'一二三四五六日'[d.weekday()]}）"


def _display(meal):
    serving = getattr(meal, "serving", None)
    if isinstance(serving, dict) and serving.get("order"):
        return serving["order"]
    kind = getattr(meal, "meal_kind", None)
    if kind == "external":
        if getattr(meal, "recorded", False):
            return "已记录外出就餐" + (f"，实付 {_money(meal.cost_rmb)} 元" if meal.cost_rmb is not None else "")
        return "外出就餐，菜品和花费待确认"
    if kind == "skipped":
        return "这餐留空"
    return "、".join(food.replace("（可食部，场景估价）", "") for food in meal.foods)


def _money(amount):
    return f"{amount:.2f}".rstrip("0").rstrip(".")


def confirmed_pickup(state, meal_plan):
    """用户自报的取餐约定仅消除同一餐的提醒，不转成供餐承诺、日程窗口或执行依据。"""
    scope = state.entry_profile.get("team_scope") or {}
    if not meal_plan or not state.published_menu_id:
        return None
    fact = scope.get("confirmed_pickup")
    if not fact:
        prior = state.follow_up
        old = prior.published.get("confirmed_pickup") if prior and not prior.archived_window else None
        if old and prior.meal_basis and not state.entry_profile.get("revised_period"):
            day = meal_plan.daily_plans.get(old["date"])
            before = prior.published.get("meals", {}).get(old["date"], ())
            if day and len(before) == len(day.meals) and any(
                    getattr(m, "meal_slot", None) == old["meal_slot"] and m.start_time == old["start_time"]
                    and getattr(m, "scene", None) == "canteen" and row["foods"] == m.foods
                    and row["time"] == f"{m.start_time}–{m.end_time}"
                    for row, m in zip(before, day.meals)):
                return old
        return None
    raw = state.condition_changes[-1].new_condition_text if state.condition_changes else state.profile.raw_text
    day = meal_plan.daily_plans.get(fact["date"])
    if raw.count(fact["quote"]) == 1 and day and any(
            getattr(m, "meal_slot", None) == fact["meal_slot"] and m.start_time == fact["start_time"]
            and getattr(m, "scene", None) == "canteen" and getattr(m, "meal_kind", None) == "catalog"
            and not getattr(m, "recorded", False) and not getattr(m, "pending_time", None) for m in day.meals):
        return {k: fact[k] for k in ("date", "meal_slot", "start_time")}


def canteen_checks(state, meal_plan, source):
    """只投影已发布餐位的实际执行前提。供餐窗口与固定行程是两件事。"""
    from tools.meal_revision import fixed_windows, window

    if (state.eval_mode or not state.entry_profile.get("coordinator") or not meal_plan or not source
            or not state.published_menu_id or source.artifact_id != state.published_menu_id):
        return []
    audit = getattr(source.structured_artifact, "planning_audit", {}) or {}
    facts = [fact for fact in audit.get("constraint_facts", ()) if fact.get("kind") == "scene"]
    prior = state.follow_up
    before = {}
    previous_checks = []
    pickup = confirmed_pickup(state, meal_plan)
    if prior and not prior.archived_window and prior.published.get("meals") and prior.meal_basis:
        before = {(m["date"], m["meal_slot"]): (m["start_time"], m["end_time"])
                  for m in prior.meal_basis.get("meals", ())}
        previous_checks = prior.published.get("canteen_checks", ())
    # 只有经过核验的旧餐时可供比较。旧版的食物、供餐时段和话术都不能沿用。
    for row in state.artifacts:
        if (row.expert_id != _MENU or row.artifact_id == source.artifact_id
                or not state.artifact_support.get(row.artifact_id)):
            continue
        for day, menu in row.structured_artifact.daily_plans.items():
            for meal in menu.meals:
                before.setdefault((day, getattr(meal, "meal_slot", None)), (meal.start_time, meal.end_time))
    result = []
    for day, menu in sorted(meal_plan.daily_plans.items()):
        if not menu.meals:
            continue
        appointments = fixed_windows(state.profile, day)
        for meal in menu.meals:
            slot = getattr(meal, "meal_slot", None)
            if (slot not in _SLOTS or getattr(meal, "meal_kind", None) != "catalog"
                    or getattr(meal, "scene", None) != "canteen" or getattr(meal, "recorded", False)
                    or getattr(meal, "pending_time", None)
                    or any(slot in p["meal_slots"] for p in getattr(menu, "payment_groups", ()))):
                continue
            start, end = meal.start_time, meal.end_time
            if any(f.get("date") in (None, day) and f.get("meal_slot") in (None, slot)
                   and f.get("available_start_time") and f.get("available_end_time")
                   and f["available_start_time"] <= start and end <= f["available_end_time"] for f in facts):
                continue
            check = dict(date=day, meal_slot=slot, start_time=start, end_time=end)
            if pickup and all(check[k] == v for k, v in pickup.items()):
                continue
            changed = before.get((day, slot), (start, end)) != (start, end)
            # 与赶场说明使用同一两小时相关性范围，不据此推断食堂几点开门。
            left, right = window(day, start, end)
            nearby = any(w and (0 <= w[0] - right <= 120 or 0 <= left - w[1] <= 120)
                         for w in appointments)
            if changed or nearby or check in previous_checks:
                result.append(check)
    return result


def canteen_reminder(checks):
    if not checks:
        return ""
    if len(checks) > 2:
        return f"有 {len(checks)} 餐要留意食堂的供餐时间，已在餐单里标出。若还没确认，先问问窗口。"
    times = "、".join(f"{_stamp(row['date'])}{_SLOTS[row['meal_slot']]} {row['start_time']}" for row in checks)
    return f"{times} 以食堂实际供餐或留餐安排为准。还没问过食堂的话，建议提前确认。"


def stopped_meal_note(state, plan):
    """饮食与行动同时出现过，停练后保留餐次不等于仍可沿用途中安排。"""
    if (state.eval_mode or state.immediate_alerts or state.quarantined_claims or not plan.meal_plan
            or not getattr(plan, "exercise_stop", None) or getattr(plan, "reply_source", None) == "safety"
            or not state.entry_profile.get("coordinator")):
        return ""
    limits = (state.follow_up.activity_basis or {}).get("constraints", {}) if state.follow_up else {}
    transit = any(t.get("scope") in _SLOTS and t.get("source") == "user"
                  and any(isinstance(t.get(k), int) and t[k] > 0 for k in ("before_min", "after_min"))
                  for t in (limits or {}).get("transitions", []) if isinstance(t, dict))
    if not getattr(plan, "independent_meals", False):
        return ("餐单保留供回看，暂不能调整或导出。" +
                ("原来的餐前餐后出行安排也要重新确认，请勿照旧赶路。" if transit else ""))
    if transit:
        return "保留的是餐食，原来的餐前餐后出行安排请重新确认。"
    return ""


def _changed_menu(rows, previous):
    old = previous.get("meals", {})
    if not old or not isinstance(old, dict) or set(rows) != set(old):
        return []
    changed, total = [], 0
    for key, day in rows.items():
        if len(old[key]) != len(day.meals):
            return []
        for prior, meal in zip(old[key], day.meals):
            total += 1
            if (prior["time"], prior["foods"], prior["cost_rmb"], prior["meal_kcal"]) != (
                    f"{meal.start_time}–{meal.end_time}", meal.foods, meal.cost_rmb, meal.meal_kcal):
                changed.append((key, prior, meal))
    if not changed:
        return [f"原有 {total} 个餐位均保留。"]
    if len(changed) > 3:
        return [f"本次更新了 {len(changed)} 个餐位，保留 {total - len(changed)} 个。"]
    lines = []
    for key, prior, meal in changed:
        label = _SLOTS.get(getattr(meal, "meal_slot", ""), "用餐")
        timing = "时间待定" if getattr(meal, "pending_time", None) else f"{meal.start_time}–{meal.end_time}"
        name = {"external": "外出就餐", "skipped": "留空"}.get(getattr(meal, "meal_kind", ""), _display(meal))
        if getattr(meal, "pending_time", None):
            lines.append(f"**{_stamp(key)}{label}** {name}，时间待定。")
        elif timing != prior["time"] and prior["foods"] == meal.foods:
            lines.append(f"**{_stamp(key)}{label}** 从 {prior['time']} 移到 {timing}，菜品不变。")
        else:
            lines.append(f"**{_stamp(key)}{label}** 改为{name}（{timing}）。")
        if (prior["meal_kcal"] is not None and meal.meal_kcal is not None
                and prior["meal_kcal"] != meal.meal_kcal and getattr(meal, "meal_kind", None) not in {"external", "skipped"}):
            diff = meal.meal_kcal - prior["meal_kcal"]
            lines.append(f"原来约 {_money(prior['meal_kcal'])} 千卡，现在约 {_money(meal.meal_kcal)} 千卡，"
                         f"{'少' if diff < 0 else '多'}了约 **{_money(abs(diff))} 千卡**。")
    if len(changed) < total:
        lines.append(f"其余 {total - len(changed)} 个餐位没有变动。")
    return lines


def _meal_cost(rows, budget):
    if any(getattr(day, "payment_groups", None) or getattr(day, "actual_spend_rmb", None) is not None
           for day in rows.values()):
        from tools.nutrition_delivery import bill
        bills = [bill(day, getattr(day, "daily_budget_rmb", None) or budget) for day in rows.values()]
        paid = fsum(b["actual"] or 0 for b in bills)
        subtotal = fsum(b["subtotal"] or 0 for b in bills)
        text = f"已实付 **{_money(paid)} 元**"
        if subtotal > paid:
            text += f"，算上其他已估价的餐位，合计约 {_money(subtotal)} 元"
        if len(bills) == 1 and bills[0]["remaining"] is not None:
            left = bills[0]["remaining"]
            text += ("，今天还剩 " if left >= 0 else "，当天超出预算 ") + _money(abs(left)) + " 元"
        if missing := sum(b["missing"] for b in bills):
            text += f"，另有 {missing} 个餐位需按实际花费补记"
        return text + "。"
    meals = [meal for day in rows.values() for meal in day.meals]
    unknown = sum(meal.cost_rmb is None for meal in meals)
    known = [meal.cost_rmb for meal in meals if meal.cost_rmb is not None]
    if not known:
        return "本期餐费待确认，暂时无法核对预算。"
    full = all(day.budget_passed is True and day.total_cost_rmb is not None for day in rows.values())
    line = f"餐费估计共 **{_money(fsum(known))} 元**"
    if unknown:
        line = f"已知餐费约 **{_money(fsum(known))} 元**，另有 {unknown} 个餐位费用待确认"
        missing = [day for day in rows.values() if any(meal.cost_rmb is None for meal in day.meals)]
        if budget is not None and len(missing) == 1:
            rest = budget - fsum(meal.cost_rmb or 0 for meal in missing[0].meals)
            if rest >= 0:
                line += f"，当天还留出 {_money(rest)} 元"
            else:
                line += f"，当天已知花费已超预算 {_money(-rest)} 元"
        if any(day.budget_passed is False for day in rows.values() if day not in missing):
            line += "，另有日期超出预算，需调整后再用"
    elif budget is not None and full and all(day.total_cost_rmb <= budget for day in rows.values()):
        line += f"，每天均在 {_money(budget)} 元以内"
    elif any(day.budget_passed is False for day in rows.values()):
        line += "，部分日期超出预算，需调整后再用"
    return line + "。"


def _sessions(activity):
    if not activity or not activity.exercise_sessions:
        return []
    by_weekday = {_DAYS[date.fromisoformat(k).weekday()]: k for k in activity.daily_totals}
    return sorted((slot.date or by_weekday.get(slot.day_of_week, ""), slot.start_time,
                   slot.end_time, slot.label) for slot in activity.exercise_sessions)


def _minutes(clock):
    return int(clock[:2]) * 60 + int(clock[3:])


def activity_blocks(sessions):
    """按当地日期和相邻的半开区间归组。间隙不计运动时间，也不把早晚两次连成一次。"""
    blocks = []
    for day, start, end, label in sorted(sessions):
        if not blocks or blocks[-1]["day"] != day or blocks[-1]["time"][-5:] != start:
            blocks.append({"day": day, "date_label": _stamp(day), "time": start,
                           "minutes": 0, "segments": []})
        block = blocks[-1]
        block["time"] = f"{block['time'][:5]}–{end}"
        block["minutes"] += (_minutes(end) - _minutes(start)) % 1440
        block["segments"].append({"time": f"{start}–{end}", "what": label})
    return blocks


def _activity_detail(sessions):
    """核对稿也按整场交付。过长时给完整时段，不用截短的动作清单代替。"""
    if len(sessions) <= 6:
        return "、".join(f"{s}–{e} {name}" for _, s, e, name in sessions)
    blocks = activity_blocks(sessions)
    if len(blocks) > 6:
        return f"{len(sessions)} 个动作，各时段详见工作台"
    return "、".join(f"{b['time']}（{b['minutes']} 分钟）" for b in blocks)


def _movement_block(rows):
    """Time-independent identity includes order, duration and breaks."""
    return [(name, _minutes(e) - _minutes(s), _minutes(s) - _minutes(rows[0][0])) for s, e, name in rows]


def _activity_delta(previous, sessions, days):
    """Compare published dates and intervals, not the last two internal checks."""
    prior = previous.get("activity")
    if not prior or not sessions:
        return ""
    by_weekday = {_DAYS[date.fromisoformat(k).weekday()]: k for k in days} if len(days) <= 7 else {}
    old = [(by_weekday.get(r["day"], r["day"]), *r["time"].split("–"), r["label"]) for r in prior]
    if any(len(row) != 4 or row[0] not in days for row in old):
        return ""
    before, after = Counter(old), Counter(sessions)
    if before == after:
        return f"{len(sessions)} 个训练动作的时间和内容都保留了。"
    removed = sorted((before - after).elements())
    added = sorted((after - before).elements())
    touched = sorted({k for k, *_ in removed + added})
    kept = (before & after).total()
    if len(touched) > 2:
        return f"**运动** 有 {len(touched)} 天的安排变动，本轮共 {len(sessions)} 个动作。逐日变化见工作台。"
    lines = []
    for day in touched:
        left = [(s, e, name) for k, s, e, name in removed if k == day]
        right = [(s, e, name) for k, s, e, name in added if k == day]
        label = f"**{_stamp(day)}运动**"
        if left and right and _movement_block(left) == _movement_block(right):
            start, new_start = left[0][0], right[0][0]
            lines.append(f"{label} 从 {start} 改为 {new_start} 开始，{len(right)} 个动作的内容和时长不变。")
        elif not right:
            # 早晚分开的两组训练不需要用户提供跨越整天的连续空档。
            blocks = []
            for start, end, _ in left:
                if blocks and blocks[-1][1] == start:
                    blocks[-1] = (blocks[-1][0], end)
                else:
                    blocks.append((start, end))
            if len(blocks) == 1:
                duration = _minutes(left[-1][1]) - _minutes(left[0][0])
                lines.append(f"{label} 原定 {left[0][0]} 开始的 {len(left)} 个动作暂缓。"
                             f"如要恢复，可补充连续 {duration} 分钟的空档。")
            else:
                times = "、".join(f"{s}–{e}" for s, e in blocks)
                lines.append(f"{label} 原定 {times} 的动作暂缓。如要恢复，可分别补充可用时段。")
        else:
            # 新增段可以嵌在保留段之间。展示该日完整结果，差异仍按真实新增/移除项统计。
            detail = _activity_detail([s for s in sessions if s[0] == day])
            lines.append(f"{label} 现安排 {detail}。")
    if kept:
        lines.append(f"其余 {kept} 个动作的时间和内容都保留了。")
    return "".join(lines)


def _answer_roles(state, latest, *, meals, sessions, choices):
    """从实际分工确定需要保留的答疑。计划、核算和修改一律从发布值生成。"""
    from tools.report_text import report_changes

    if choices:
        return {_MENU}
    if state.follow_up_focus:
        return {state.follow_up_focus}
    scoped = set((state.entry_profile.get("team_scope") or {}).get("roles", ()))
    report = report_changes(state.profile.raw_text)
    if meals or sessions:
        # 风控对本次报告的解释、就医准备等不会出现在日历里。
        roles = {_RISK} if report else set()
        if not meals and _MENU in scoped:
            roles.add(_MENU)
        if not sessions and _MOVE in scoped:
            roles.add(_MOVE)
        return roles
    if scoped:
        return scoped
    if report or state.profile.labs:
        return {_RISK}
    # 分工不确定而全组复核时，优先有实际核查依据的答疑，避免把旁听专家的
    # “没有安排”拼成主答复。原始发言全部留在讨论中。
    grounded = set()
    for role, result in latest.items():
        artifact = result.structured_artifact
        meta = getattr(artifact, "assessment_metadata", None) or getattr(artifact, "planning_audit", None) or {}
        if ((role == _RISK and result.judgments) or meta.get("health_references") or meta.get("care_navigation")
                or meta.get("turn_intent")):
            grounded.add(role)
    return grounded or set(latest)


def _schedule_changes(state, rows, sessions, *, describe_meals=True):
    """Only compare independently supported versions in the current round."""
    if not rows or not any(
            c.code == "SCHEDULE_COLLISION" and c.status == "RESOLVED" and c.resolution_artifact_id
            for c in state.conflicts.values()):
        return []
    versions = [r for r in state.artifacts if state.artifact_support.get(r.artifact_id)]
    menus = [r for r in versions if r.expert_id == _MENU]
    if len(menus) < 2 or menus[-1].artifact_id != state.published_menu_id:
        return []
    old = {k: d for k, d in menus[0].structured_artifact.daily_plans.items() if d.meals}
    if set(old) != set(rows) or any(len(old[k].meals) != len(rows[k].meals) for k in rows):
        return []
    moved = []
    retained = 0
    for key, day in rows.items():
        for a, b in zip(old[key].meals, day.meals):
            if (a.foods, a.cost_rmb, a.meal_kcal) != (b.foods, b.cost_rmb, b.meal_kcal):
                continue
            if (a.start_time, a.end_time) == (b.start_time, b.end_time):
                retained += 1
            else:
                slot = _SLOTS.get(getattr(b, "meal_slot", ""), "用餐")
                moved.append(f"{_stamp(key)}{slot}从 {a.start_time}–{a.end_time} "
                             f"移到 {b.start_time}–{b.end_time}")
    if not moved:
        return []
    change = "，".join(moved) if len(moved) <= 3 else f"调整了 {len(moved)} 个餐位的时间"
    lines = [f"**为避开固定日程**，{change}，菜品和费用不变。"] if describe_meals else []
    if retained and describe_meals:
        lines[-1] += f"另有 {retained} 餐原样保留。"
    actions = [_sessions(r.structured_artifact) for r in versions if r.expert_id == _MOVE]
    if sessions and len(actions) > 1 and actions[0] and not (
            state.follow_up and not state.follow_up.archived_window and state.follow_up.published.get("activity")):
        prior = actions[-2]
        if prior == sessions and describe_meals:
            lines.append(f"重新核对餐后间隔后，原有 {len(sessions)} 个训练动作和时间均可保留。")
        elif prior != sessions and not (Counter((day, label) for day, _, _, label in sessions)
                  - Counter((day, label) for day, _, _, label in prior)):
            # 只对照核过的安排。相同动作可以在一天内重复出现，不能按动作名去重。
            before, after = Counter(prior), Counter(sessions)
            changed = list((after - before).elements())
            superseded = list((before - after).elements())
            if changed:
                times = "、".join(f"{_stamp(k)} {s} {name}" for k, s, _, name in changed[:3])
                lines.append(f"为留出餐后间隔，调整了 {len(changed)} 个动作的时间，改为 {times}。")
            pending = []
            for day in sorted({row[0] for row in superseded} - {row[0] for row in changed}):
                times = [(s, e) for k, s, e, _ in superseded if k == day]
                start, end = min(times)[0], max(times)[1]
                minutes = (int(end[:2]) - int(start[:2])) * 60 + int(end[3:]) - int(start[3:])
                pending.append(f"{_stamp(day)}的 {len(times)} 个动作暂缓，还需连续 {minutes} 分钟的空档")
            if pending:
                lines.append("**待确认** " + "；".join(pending) + "。可以补充其他可运动时段。")
            kept = (before & after).total()
            if kept:
                lines.append(f"其余 {kept} 个动作的时间和内容都保留了。")
    return lines


def _consultation(row, isolated):
    artifact = row.structured_artifact
    audit = getattr(artifact, "planning_audit", None) or getattr(artifact, "assessment_metadata", None) or {}
    if (audit.get("recheck_only") or audit.get("turn_outcome") == "rejected" or
            audit.get("uncommitted_constraint_update") or audit.get("reason") in {"red_flag", "model_unavailable"}
            or isolated.repeats(row.chat_message) or isolated.evidence or isolated.text):
        return ""
    if row.expert_id == _MENU and any(d.meals for d in artifact.daily_plans.values()):
        if audit.get("turn_outcome") != "answer_only":
            return ""
    if row.expert_id == _MOVE and artifact.exercise_sessions:
        return ""
    # 完整保留答疑中的限定语。不能把某人未发布的候选餐单或训练抄成团队承诺。
    return row.chat_message.strip().partition("> **餐单核对记录**")[0].strip()


def compose(state, latest, *, meal_plan, activity, risk, redlines, clinic, unresolved, paused, isolated):

    if state.immediate_alerts:
        heading = ("**请暂停运动，优先处理紧急情况**" if state.self_immediate_alert
                   else "**请优先处理紧急情况**")
        return "\n\n".join(dict.fromkeys([heading, *redlines]))
    if (state.entry_profile.get("deferred_choice") or
            state.entry_profile.get("confirm_edit") and state.clarification_skipped and not state.condition_changes):
        if not state.follow_up or not (state.follow_up.meal_basis or state.follow_up.activity_basis):
            return "先不做安排。想好后，随时在这里接着说。"
        return "先不更改原来的安排。想好后，随时在这里接着说。"
    rows = {k: d for k, d in sorted(getattr(meal_plan, "daily_plans", {}).items()) if d.meals}
    sessions = _sessions(activity)
    previous = state.follow_up.published if state.follow_up and not state.follow_up.archived_window else {}
    lines = []
    incomplete = state.progress.failed | state.progress.degraded
    menu = latest.get(_MENU)
    choices = bool(menu and not rows and _MENU not in incomplete
                   and menu.artifact_id not in state.invalidated_artifacts
                   and (getattr(menu.structured_artifact, "planning_audit", None) or {}).get("period_choice_required"))
    roles = _answer_roles(state, latest, meals=rows, sessions=sessions, choices=choices)
    from core.group_thread import schedule_consultation
    only_advice = schedule_consultation(state)
    check_time = state.entry_profile.get("schedule_review_pending") and not only_advice
    if state.entry_profile.get("unclear_change"):
        lines.append("还没确认这次要改哪一部分，原来的修改已经暂停。请告诉我要改的内容和希望保留的部分。"
                     if state.condition_changes else "这次的安排还需要你确认，暂未发布。")
        roles = roles & {_RISK}
    if state.entry_profile.get("calendar_hold") and state.entry_profile.get("pending_fields") == ["plan_window"]:
        hold = state.entry_profile["calendar_hold"]
        reason = hold["reason"]
        if step := hold.get("next_step"):
            lines.append(f"**改期待核对** {reason}。新表还没发布，请先不要照旧日期执行。{step}")
        else:
            lines.append(f"**日期待确认** {reason}。这次的安排未发布，请不要照旧日期执行。"
                         "请把要用的第一天、最后一天和希望保留的内容一起发来，我会重新核对。")
        check_time = True
    elif not only_advice and (missing := state.entry_profile.get("pending_fields")):
        labels = {"plan_window": "开始日期", "plan_duration": "计划天数", "daily_budget_rmb": "每天餐费上限",
                  "labs": "更正的检验项目、数值和单位"}
        fields = [labels[k] for k in missing if k in labels]
        if check_time:
            fields.append("固定日程的星期、时段和事项")
        heading = "**检验资料待确认** " if missing == ["labs"] and not check_time else "**计划条件待确认** 暂未发布安排。"
        lines.append(heading + "请再确认" + "、".join(fields) + "，我会重新核对。")
        check_time = True
    elif check_time:
        lines.append("**固定日程待确认** 暂不发布这次的餐时和运动安排。请确认日期和起止时间，"
                     "说明这段时间是可以用来运动的空档，还是需要避开的安排。若要避开，请一起写上事项。")
    if redlines:
        lines.append("\n".join(dict.fromkeys(redlines)))
    from core import discussion
    if paused:
        lines.append(state.exercise_notice)
    cards = discussion.visible(state) if discussion.enabled(state) else None
    shared = cards and (len(cards) > 1 or any(card.get("mention") for card in cards.values()))
    for role, result in latest.items():
        if role in incomplete or result.artifact_id in state.invalidated_artifacts:
            continue
        if role not in roles or unresolved or (role == _MOVE and paused):
            continue
        # 没核准的时段不能被另一位专家的自由答疑重新说成已生效。
        # 仍单独展示安全提醒、核实过的风险判断和就医事项。
        if check_time and (role != _RISK or not result.judgments):
            continue
        if role == _RISK and risk is None:
            meta = getattr(result.structured_artifact, "assessment_metadata", {}) or {}
            failed_observation = any(
                item.get("tool") == "validate_health_observations" and item.get("result", {}).get("rejected")
                for item in meta.get("tool_trace", ()))
            if result.judgments or failed_observation:
                if not state.quarantined_claims:
                    lines.append("这次没有核实健康判断的依据。请对照原始记录确认项目、日期、数值和单位，再继续咨询。")
                continue
        text = (_consultation(result, isolated) if cards is None or result.artifact_id in cards else "")
        if shared and text and cards[result.artifact_id]["source"] == "expert":
            # 群聊原文已经可见。只标出还在等用户接话的部分，核实事项和安全提示由下方保留。
            if (getattr(result, "group_post", None) or {}).get("action") == "ask":
                lines.append(f"{discussion.NAMES[role]}还在等你回答上面的问题，回复后可以接着讨论。")
            continue
        if text and text not in lines:
            lines = [line for line in lines if line not in text]
            lines.append(text)

    pending = [(date, meal) for date, day in rows.items() for meal in day.meals
               if getattr(meal, "pending_time", None)]
    diffs = _changed_menu(rows, previous)
    shifted = _schedule_changes(state, rows, sessions, describe_meals=not diffs)
    count = sum(len(day.meals) for day in rows.values())
    timing_only = getattr(meal_plan, "timing_source", None)
    if rows and timing_only:
        first = rows[min(rows)].meals[0]
        period = _stamp(min(rows)) if len(rows) == 1 else f"{min(rows)} 至 {max(rows)}"
        lines.append(f"**{period}** 只核对了外食时段 {first.start_time}–{first.end_time}，菜品和费用待确认。")
    elif rows:
        if diffs:
            lines.append("".join(diffs))
        elif count == 1:
            key = min(rows)
            meal = rows[key].meals[0]
            slot = _SLOTS.get(getattr(meal, "meal_slot", ""), "用餐")
            when = "时间待定" if pending else f"{meal.start_time}–{meal.end_time}"
            line = f"**{_stamp(key)}{slot}** {when}，{_display(meal)}。"
            serving = getattr(meal, "serving", {}) or {}
            if serving and not state.entry_profile.get("interactive"):
                line += "按" + "、".join(f.replace("（可食部，场景估价）", "") for f in meal.foods) + "估算。"
            elif serving:
                line = f"**{_stamp(key)}{slot}** " + ("时间待定。" if pending else "")
                line += f"{_display(meal)}。"
                if method := serving.get("method"):
                    line += "\n\n" + method.rstrip("。") + "。"
                if alt := serving.get("alternative"):
                    line += "\n\n" + alt.rstrip("。") + "。"
            if meal.meal_kcal is not None and getattr(meal, "meal_kind", None) not in {"external", "skipped"}:
                line += f"约 {round(meal.meal_kcal)} 千卡。"
            lines.append(line)
        else:
            period = _stamp(min(rows)) if len(rows) == 1 else f"{min(rows)} 至 {max(rows)}"
            clearance = state.entry_profile.get("meal_clearance")
            retained = (state.condition_changes and menu and state.published_menu_id == menu.artifact_id
                        and _RISK in latest and clearance == [
                            len(state.condition_changes) - 1, menu.artifact_id, latest[_RISK].artifact_id])
            status = "已核算" if pending else "已原样保留" if retained else "已排好"
            lines.append(f"**{period}** 的餐单{status}，共 {len(rows)} 天、{count} 个餐位。")
        lines.extend(shifted)
        if count == 1 and state.entry_profile.get("interactive") and (single := next(iter(rows.values())).meals[0]) and (
                getattr(single, "budget_rmb", None) is not None and single.cost_rmb is not None
                and not getattr(single, "recorded", False)):
            lines.append(f"按参考价约 **{_money(single.cost_rmb)} 元**，这顿上限 {_money(single.budget_rmb)} 元。以现场标价为准。")
        else:
            lines.append(_meal_cost(rows, state.profile.daily_budget_rmb))
        if portion_review(rows.values()):
            lines.append(PORTION_NOTICE)

    if records := getattr(activity, "activity_log", []):
        rec = records[-1]
        amount = rec.get("net_kcal")
        spent = f"，额外消耗约 {round(amount)} 千卡" if amount is not None else "；体重或适用范围未核实，暂不算热量"
        lines.append(f"**{_stamp(rec['date'])} 实际活动** {rec['label']} {rec['active_min']} 分钟{spent}。")
    if sessions:
        active = {s[0] for s in sessions}
        if delta := _activity_delta(previous, sessions, activity.daily_totals):
            lines.append(delta)
        else:
            first = next((s for s in sessions if s[0] >= state.calendar_today.isoformat()), sessions[0])
            example = _activity_detail([s for s in sessions if s[0] == first[0]])
            lines.append(f"**运动** 共安排 {len(active)} 天、{len(sessions)} 个动作。"
                         f"{_stamp(first[0])} {example}。")
        if state.entry_profile.get("interactive") and not previous.get("activity"):
            item = next((s for s in activity.exercise_sessions if (s.date or "") >= state.calendar_today.isoformat()),
                        activity.exercise_sessions[0])
            guide = getattr(item, "guide", None)
            if guide:
                details = [str(guide.get(k) or "").strip("。") for k in ("place", "effort", "cue")]
                lines.append("，".join(dict.fromkeys(t for t in details if t)) + "。")
        if activity.replaced_exercises:
            change = activity.replaced_exercises[0]
            lines.append(f"将{change.original}换成{change.replacement}。{change.reason}")

    if rows and not timing_only and not diffs and count > 1:
        target = next((day for day in rows if day >= state.calendar_today.isoformat()), min(rows))
        first = rows[target].meals[0]
        when = "时间待定" if getattr(first, "pending_time", None) else first.start_time
        lines.append(f"**{_stamp(target)}** {when} {_SLOTS.get(getattr(first, 'meal_slot', ''), '')}"
                     f" {_display(first)}。")
    if pending:
        notes = [f"{_stamp(day)}{_SLOTS.get(getattr(m, 'meal_slot', ''), '用餐')}原定 {m.start_time}，{m.pending_time}。"
                 for day, m in pending[:3]]
        lines.append(f"**{len(pending)} 个餐位的时间待调整** 餐食可以参考，先别按原时段出发。" + "".join(notes))
    elif not check_time and not shifted and not diffs and any(item.code == "SCHEDULE_COLLISION" and item.status == "RESOLVED"
                           and item.resolution_artifact_id for item in state.conflicts.values()):
        lines.append("已调整冲突的时间，并重新核对了固定日程。")
    elif state.profile.fixed_schedule and rows and state.published_menu_id and not diffs and not shifted:
        lines.append("餐时已避开你提供的固定日程。")
    if unresolved and (not pending or any(item.code != "SCHEDULE_COLLISION" for item in unresolved)):
        labels = {"SCHEDULE_COLLISION": "用餐或活动与固定日程冲突", "BUDGET_EXCEEDED": "餐费超出预算",
                  "PURINE_EXCEEDED": "饮食限制需要再核对", "ENERGY_IMBALANCE": "能量目标需要再核对"}
        issues = list(dict.fromkeys(labels.get(str(item.code), "建议间仍有分歧") for item in unresolved))
        lines.append("**待处理** " + "、".join(issues) + "。有冲突的部分暂不执行，可补充能调整的条件。")
    if state.quarantined_claims:
        lines.append("无关或缺少可靠依据的内容已单独标注，未用于本次安排。")
    if clinic:
        available = [note for note in clinic if not any(note in line for line in lines)]
        if available:
            lines.append("**还需确认** " + " ".join(dict.fromkeys(available[:2])))
    withheld = set(incomplete)
    if _MENU in latest and not rows and not choices and any(
            d.meals for d in latest[_MENU].structured_artifact.daily_plans.values()):
        withheld.add(_MENU)
    if _MOVE in latest and not sessions and latest[_MOVE].structured_artifact.exercise_sessions:
        withheld.add(_MOVE)
    if _MOVE in latest and not sessions and not check_time:
        audit = getattr(latest[_MOVE].structured_artifact, "planning_audit", {}) or {}
        if (audit.get("reason") in {"follow_up_unconfirmed", "follow_up_paused"} and not paused
                and (cards is None or latest[_MOVE].artifact_id in cards)):
            text = _consultation(latest[_MOVE], isolated)
            if text and text not in lines:
                lines.append(text)
    if check_time:
        withheld -= {_MENU, _MOVE}
    if withheld:
        labels = "、".join(name for role, name in _NAMES.items() if role in withheld)
        lines.append(f"**{labels}** 这部分还没完成核对。请在这里继续补充或重试，暂时不要照候选方案执行。")
    lines = [line for line in dict.fromkeys(lines) if line and not isolated.repeats(line)]
    return "\n\n".join(lines) or "这轮没有可确认的建议。可以继续补充你最想解决的问题。"
