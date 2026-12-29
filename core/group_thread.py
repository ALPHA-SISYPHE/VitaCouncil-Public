"""群聊的只读视图。链接均锚定已发布事件，不能从自然语言推测作者或前后关系。"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping


def field(obj, key, default=None):
    """在工作会话及压缩档案中读取同一份服务端字段。"""
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def meal_rows(artifact):
    for day, menu in sorted(field(artifact, "daily_plans", {}).items()):
        for index, meal in enumerate(field(menu, "meals", [])):
            slot = field(meal, "meal_slot")
            if slot not in ("breakfast", "lunch", "dinner"):
                continue
            yield {"date": day, "slot": slot, "index": index,
                   "start": field(meal, "start_time"), "end": field(meal, "end_time"),
                   "title": field(field(meal, "serving"), "title"), "cost": field(meal, "cost_rmb"),
                   "pending": bool(field(meal, "pending_time"))}


def _actions(artifact):
    return [{"date": field(item, "date"), "start": field(item, "start_time"),
             "end": field(item, "end_time"), "title": field(item, "label")}
            for item in field(artifact, "exercise_sessions", [])]


def schedule_consultation(state):
    """没有在用计划的只读咨询不依赖上轮排期或预算。保留缺口，等用户真正重启规划再核。"""
    entry = field(state, "entry_profile", {}) or {}
    scope = entry.get("team_scope") or {}
    prior = field(state, "follow_up")
    if (entry.get("dialogue_protocol") != 2 or not entry.get("coordinator") or not entry.get("interactive")
            or field(state, "mode") != "dynamic" or field(state, "eval_mode")
            or scope.get("ask_only") is not True or not scope.get("roles") or scope.get("plan_change")
            or not prior or scope.get("pending_inquiry")
            or entry.get("invalid_scope") or entry.get("unclear_change") or entry.get("pending_labs")
            or entry.get("cancelled_by_change") or field(state, "immediate_alerts")
            or set(entry.get("pending_fields", ())) - {"plan_window", "plan_duration", "daily_budget_rmb"}
            or not (entry.get("pending_fields") or entry.get("schedule_review_pending"))
            or field(prior, "meal_basis") or field(prior, "activity_basis")
            or any(field(prior, "published", {}).get(k) for k in ("meals", "activity", "actual_activity"))):
        return False
    for row in field(state, "artifacts", ()):
        data = field(row, "structured_artifact")
        if (field(data, "exercise_sessions") or field(data, "weekly_schedule_slots")
                or any(field(d, "meals") for d in field(data, "daily_plans", {}).values())):
            return False
    return True


def _risk_basis(state, row):
    """只投影本版的可核依据。发过言、被下游引用都不能作为放行证明。"""
    key = field(row, "artifact_id")
    support = (field(state, "artifact_support") or {}).get(key, ())
    if not support or key in field(state, "invalidated_artifacts", ()):
        return False
    own = {field(item, "evidence_id") for item in field(row, "evidences", ())}
    if set(support) - own or set(support).intersection(field(state, "quarantined_evidence", ())):
        return False
    sources = {field(item, "evidence_id"): item for item in field(state, "evidences", ())}
    cited = [sources.get(i) for i in support]
    return (all(field(item, "verification_status") == "VERIFIED" for item in cited)
            and any(field(item, "source_type") in ("TOOL_CALC", "LOCAL_DB") for item in cited))


def _injury_notice(state, row, event, audit):
    """只投影本轮确已发出、查证并采纳的急诊条件。绝不复显被暂扣的行动原文。"""
    from agents.live_fitness import INJURY_EMERGENCY_SIGNS, INJURY_STOP_NOTICE

    check = audit.get("red_flag_check") or {}
    plan = field(state, "final_plan")
    if (field(state, "status") != "completed" or not field(plan, "exercise_stop")
            or field(plan, "quarantine_notes") or field(plan, "unresolved_conflicts")
            or field(field(plan, "exercise_and_schedule"), "exercise_sessions")
            or field(state, "pending_conditions") or field(row, "message_source") != "tool"
            or field(row, "chat_message") != INJURY_STOP_NOTICE or field(event, "chat_message") != INJURY_STOP_NOTICE
            or not isinstance(check, Mapping) or check.get("tool") != "check_exercise_red_flags"
            or check.get("status") != "red_flag" or check.get("level") != "urgent"
            or check.get("must_stop_exercise") is not True or not _risk_basis(state, row)):
        return None
    adopted = field(plan, "adopted_judgment_ids", ())
    if any(field(node, "owner") == "fitness_schedule" and field(node, "topic") == "运动安全红旗"
           and field(node, "artifact_version") == field(row, "artifact_version")
           and field(node, "node_id") in adopted and field(node, "status") == "ADOPTED"
           and not field(node, "superseded_by") for node in field(state, "judgments", ())):
        return INJURY_EMERGENCY_SIGNS
    return None


def _reviewed_menu(state, audit):
    """程序复算的来源只认本轮复核记录及其持有的已发布餐单，不从同名菜品推断。"""
    basis = field(field(state, "follow_up"), "meal_basis") or {}
    source = audit.get("based_on") or {}
    if (audit.get("recheck_only") is not True or audit.get("verification_failed")
            or audit.get("validation_status") != "passed" or not audit.get("delivery_verified")
            or audit.get("changed_meals") or audit.get("changed_dates")
            or not basis.get("meals") or not isinstance(source, dict)
            or any(not source.get(k) or source[k] != basis.get(k)
                   for k in ("session_id", "artifact_id", "artifact_version"))):
        return None
    return {"kind": "expert", "session_id": source["session_id"], "artifact_id": source["artifact_id"],
            "version": source["artifact_version"]}


def _source(row, event, audit):
    source = field(row, "message_source")
    if source in ("tool", "review"):
        return source
    if source == "expert" and field(field(row, "token_usage"), "llm_calls"):
        return source
    if not field(field(row, "token_usage"), "llm_calls") or audit.get("recheck_only"):
        return "review"
    if field(row, "expert_id") == "fitness_schedule" and (
            field(row, "conflicts") or field(field(row, "structured_artifact"), "exercise_sessions")
            or audit.get("reason") == "red_flag"):
        # 工具核对后交接的文本可能由程序生成，不能把它标成模型自由发言。
        return "tool"
    # Older tool runs may have spent tokens without producing a public
    # answer. A successful calculation or a matching prefix is not authorship.
    if "tool_trace" in audit:
        trace = audit.get("tool_trace")
        final = next((item for item in reversed(trace) if isinstance(item, dict)
                      and item.get("kind") == "answer"), None) if isinstance(trace, (tuple, list)) else None
        original = final and final.get("text")
        text = field(row, "chat_message", "").strip()
        if (not isinstance(original, str) or not original.strip()
                or final.get("source") == "verified_receipt"
                or original.strip() != text and not (
                    field(row, "expert_id") == "nutritionist" and
                    text.startswith(original.strip() + "\n\n> **餐单核对记录**\n>\n"))):
            return "tool"
    return "expert"


def _limited(state, row, text):
    """对比实际被隔离的证据和说法。缺客观资料本身并不污染其他发言。"""
    from core.isolation import ISOLATION_CODES

    entry = field(state, "entry_profile", {})
    conflicts = field(state, "conflicts", {}).values()
    ids = {field(e, "evidence_id") for e in field(row, "evidences", ())}
    bad = set(field(state, "quarantined_evidence", ()))
    fragments = set(field(state, "quarantined_text", ()))
    missing = False
    for issue in conflicts:
        code = field(issue, "code")
        if code == "MISSING_CRITICAL_LAB":
            missing = True
        elif code in ISOLATION_CODES:
            bad.update(field(issue, "evidence_ids", ()))
            fragments.add(field(issue, "description", "").strip().casefold())
    if bad:
        fragments.update(field(e, "snippet", "").strip().casefold() for e in field(state, "evidences", ())
                         if field(e, "evidence_id") in bad)
    if (ids & bad or any(part and part in text.casefold() for part in fragments)
            or any(set(field(node, "evidence_ids", ())) & bad for node in field(row, "judgments", ()))):
        return True
    if field(state, "quarantined_claims") and not (missing or bad or fragments):
        return True  # 无法定位的旧式隔离不得自动解锁
    role = field(row, "expert_id")
    data = field(row, "structured_artifact")
    calendar = entry.get("calendar_hold")
    if calendar and (field(calendar, "artifact_id") == field(row, "artifact_id")
                     or any(meal_rows(data)) or field(data, "exercise_sessions")
                     or field(data, "weekly_schedule_slots") or field(data, "activity_log")):
        return True
    meta = field(data, "assessment_metadata", {}) or {}
    rejected = any(isinstance(item, dict) and item.get("tool") == "validate_health_observations"
                   and (item.get("result") or {}).get("rejected") for item in meta.get("tool_trace", []))
    if entry.get("pending_labs") or rejected or missing:
        # 撤回、缺单位等情形不能把新旧读数发布成已核实的事实。
        from core.group_safety import unverified_reading
        if unverified_reading(text):
            return True
    from core.group_safety import activity_clearance
    plan = field(state, "final_plan")
    reassess = (field(state, "exercise_reassessment_required") or field(state, "self_immediate_alert")
                or field(field(state, "follow_up"), "exercise_reassessment_required")
                or entry.get("stopped_reference"))
    paused = reassess or field(plan, "exercise_stop") or entry.get("hold_activity")
    if paused and any(field(data, key) for key in ("exercise_sessions", "weekly_schedule_slots", "activity_log")):
        return True
    if paused and role == "fitness_schedule" and (reassess
            or field(row, "message_source") != "expert" and not field(plan, "exercise_stop")):
        return True
    if (missing or paused or entry.get("pending_labs")) and activity_clearance(text):
        return True
    if entry.get("movement_review") and role == "fitness_schedule" and field(data, "exercise_sessions"):
        return True
    return False


def _reviewed_time_edit(state, row):
    """仅供回看。旧时间已失效，只有正式发布且逐餐核实的同一份内容可说明修订缘由。"""
    entry = field(state, "entry_profile", {})
    edit = entry.get("meal_time_edit") or {}
    plan = field(state, "final_plan")
    current = field(state, "published_menu_id")
    if (not current or not isinstance(edit, Mapping) or edit.get("artifact_id") != field(row, "artifact_id")
            or field(state, "status") != "completed" or not field(plan, "meal_plan")
            or any(m["pending"] for m in meal_rows(field(plan, "meal_plan")))
            or current in field(state, "invalidated_artifacts", ()) or field(row, "delivery_review_required")
            or field(row, "message_source") != "expert" or not field(row, "group_post")
            or field(plan, "exercise_stop") or field(plan, "quarantine_notes") or field(plan, "unresolved_conflicts")
            or field(state, "exercise_reassessment_required") or field(state, "quarantined_claims")
            or any(entry.get(k) for k in ("hold_activity", "requires_safety_review", "pending_labs", "pending_fields",
                                          "stopped_reference", "cancelled_by_change", "schedule_review_pending"))):
        return False
    from core.engine import Engine
    from core.schemas import ExpertResult
    try:
        # 历史接口读取原始归档，实时会话使用模型。复用写入时的唯一差异核验。
        updated, = (r for r in field(state, "artifacts", ()) if field(r, "artifact_id") == current)
        before, after = ExpertResult.model_validate(row), ExpertResult.model_validate(updated)
        return (after.expert_id == before.expert_id and after.revised_from == before.artifact_id
                and after.artifact_version == before.artifact_version + 1
                and Engine._only_changed_clock(before, after, edit))
    except (ValueError, TypeError, AttributeError, KeyError):
        return False


def _card(row, event, state, replaced, held, protocol=False):
    key = field(row, "artifact_id")
    role = str(field(row, "expert_id"))
    data = field(row, "structured_artifact")
    audit = field(data, "planning_audit", {}) or field(data, "assessment_metadata", {}) or {}
    plan = field(state, "final_plan")
    meals = list(meal_rows(data))
    actions = _actions(data)
    changed = [i for i in audit.get("changed_meals", []) if i.get("before") and i["before"] != i.get("after")]
    for meal in meals:
        if any(i.get("date") == meal["date"] and (
                i.get("meal_slot") == meal["slot"] or i.get("meal_index") == meal["index"]) for i in changed):
            meal["changed"] = True
    from core.coordinator import _CLINICAL
    from core.delivery_checks import unverified_action
    from core.team_dialogue import _clinical_claim
    text = field(row, "chat_message", "")
    rejected = _CLINICAL.search(text) or _clinical_claim(text) or unverified_action(text, published=bool(meals or actions))
    if protocol:
        from core.group_safety import unsafe_publication
        rejected = rejected or field(event, "chat_message") != text or unsafe_publication(text)
        if not rejected and not held:
            held = _limited(state, row, text)
    progress = field(state, "progress")
    failed = protocol and role in field(progress, "failed", ())
    if rejected or held or role == "fitness_schedule" and field(plan, "exercise_stop"):
        status = "held"
    elif key in replaced:
        status = "replaced"
    elif key in field(state, "invalidated_artifacts", ()) or failed:
        status = "withdrawn"
    elif (protocol and not meals and not actions and field(row, "message_source") == "expert"
          and not field(event, "review_only") and not audit.get("uncommitted_constraint_update")
          and audit.get("turn_outcome") != "rejected" and audit.get("reason") != "red_flag"):
        status = "opinion"
    elif field(state, "status") != "completed":
        status = "draft"
    elif meals:
        menu = field(plan, "meal_plan")
        status = "published" if menu and key in (field(state, "published_menu_id"), field(menu, "timing_source")) else "draft"
    elif actions:
        status = "published" if field(field(plan, "exercise_and_schedule"), "exercise_sessions") else "draft"
    else:
        status = "opinion"
    card = {"role": role, "version": field(row, "artifact_version"), "status": status,
            "source": _source(row, event, audit), "links": []}
    if rejected:
        card["blocked"] = True
    elif (role == "fitness_schedule" and status == "held" and not held and key not in replaced
          and not actions and audit.get("reason") == "red_flag"):
        if notice := _injury_notice(state, row, event, audit):
            card["urgent_notice"] = notice
    if field(event, "review_only"):
        card["background"] = True
        if role == "risk_auditor":
            card["risk_basis"] = (status not in {"withdrawn", "held", "replaced"}
                                  and role not in field(progress, "degraded", ()) and _risk_basis(state, row))
    if meals:
        card["meals"] = meals
        if status == "published" and card["source"] == "review" and (origin := _reviewed_menu(state, audit)):
            card["reviewed_from"] = origin
    if actions and status not in {"held", "withdrawn"}:
        card["actions"] = actions
    if protocol:
        # 份量和费用可以独立发布，最终核对留空的餐时不在专家候选原稿上。
        if status == "published" and role == "nutritionist" and meals:
            pending = {(m["date"], m["index"]) for m in meal_rows(field(plan, "meal_plan")) if m["pending"]}
            for meal in meals:
                meal["pending"] |= (meal["date"], meal["index"]) in pending
        stale = (status == "replaced" and key in field(state, "invalidated_artifacts", ())
                 and not field(row, "conflicts") and not _reviewed_time_edit(state, row))
        if status in {"held", "withdrawn"} or rejected or stale or field(state, "pending_conditions"):
            card.update(public_text="", verification="withheld")
        else:
            # 不根据内部日志编写话术。公开渠道只取核对通过的同版消息。
            card.update(public_text=text, verification={"opinion": "opinion", "published": "verified"}.get(
                status, "draft"))
            if status == "published" and role == "nutritionist" and any(m["pending"] for m in meals):
                card["verification"] = "partial"
            elif status == "published" and role == "nutritionist" and key == field(field(plan, "meal_plan"), "timing_source"):
                card["verification"] = "timing"
        if (field(row, "delivery_review_required") and status in {"opinion", "draft"}
                or field(state, "entry_profile", {}).get("pending_labs") or any(
                field(i, "code") == "MISSING_CRITICAL_LAB" for i in field(state, "conflicts", {}).values())):
            card["pending_check"] = True
        if field(row, "group_post"):
            card["discussion"] = True
            from core.discussion import mention
            target = mention(field(row, "group_post"), role)
            if (target and card["source"] == "expert" and card["public_text"] and not card.get("background")
                    and field(field(row, "token_usage"), "llm_calls")):
                card["mention"] = target
    return card


def public_opinion(card):
    """可讨论的专业意见。没有行动、餐单或写入权限。"""
    return bool(card and card.get("status") == card.get("verification") == "opinion"
                and card.get("source") == "expert" and card.get("public_text")
                and not any(card.get(k) for k in ("background", "blocked", "actions", "meals")))


def safe_pointer(state, ref, cards=None):
    """Keep the original pointer for navigation. During withdrawal the excerpt must disappear as well."""
    entry = field(state, "entry_profile", {})
    if not ref or entry.get("dialogue_protocol") != 2:
        return ref
    if ref.get("kind") not in {"expert", "summary"}:
        if entry.get("pending_labs") or entry.get("lab_correction"):
            return {k: v for k, v in ref.items() if k != "excerpt"}
        return ref
    own = ref.get("session_id") == field(state, "session_id")
    stopped = (entry.get("stopped_reference") or field(state, "immediate_alerts")
               or field(state, "self_immediate_alert") or field(state, "exercise_reassessment_required")
               or field(field(state, "follow_up"), "exercise_reassessment_required"))
    paused = stopped or entry.get("hold_activity")
    pending = field(state, "pending_conditions") or entry.get("pending_labs") or entry.get("lab_correction")
    hidden = None
    if own and ref.get("kind") == "expert":
        card = (cards or {}).get(ref.get("artifact_id"))
        if not card or card.get("version") != ref.get("version"):
            hidden = "held"
        elif card["status"] in {"withdrawn", "held", "replaced"} or card.get("blocked"):
            hidden = card["status"]
        elif not card.get("public_text"):
            pending = True
    if paused and (ref.get("author") == "fitness_schedule" and (stopped or not ref.get("held_opinion"))
                   or ref.get("kind") == "summary" and (stopped or not ref.get("non_activity_summary"))):
        hidden = "held"
    if not hidden and not pending:
        return ref
    public = {k: v for k, v in ref.items() if k not in {"excerpt", "retained_as", "reviewed_unchanged"}}
    if ref.get("state") != "draft":
        public["state"] = hidden or "held"
    if ref.get("meal"):
        public["meal"] = {k: ref["meal"][k] for k in ("date", "slot")}
    return public


def spoken_rows(state):
    """业务版本和围绕它的只读发言按事件顺序合并。发言不进入成果/来源账本。"""
    rows = list(field(state, "artifacts", ()))
    posts = [field(e, "payload") for e in field(state, "events", ())
             if field(e, "type") == "expert_message" and field(e, "session_id") == field(state, "session_id")]
    if not any(field(p, "opinion_on") for p in posts):
        return rows
    order = {field(p, "artifact_id"): i for i, p in enumerate(posts)}
    current = {field(a, "expert_id"): field(a, "artifact_id") for a in rows}
    allowed = {(field(s, "result_artifact_id"), field(s, "target_expert")) for s in field(state, "dispatch_logs", ())
               if (field(s, "coordination") or {}).get("access") == "consult"}
    for p in posts:
        key, role, parent = field(p, "artifact_id"), field(p, "expert_id"), field(p, "opinion_on")
        if (parent and (key, role) in allowed and current.get(role) == parent
                and parent not in field(state, "invalidated_artifacts", ()) and order.get(parent, len(posts)) < order[key]):
            rows.append(p)
    return sorted(rows, key=lambda r: order.get(field(r, "artifact_id"), len(posts)))


def group_thread(state):
    """以最少字段恢复版本、依据和修订。不抄录工具参数、档案、检验数据和内部提示。"""
    entry = field(state, "entry_profile", {})
    if not (entry.get("coordinator") and entry.get("interactive")) or field(state, "eval_mode"):
        return None
    protocol = entry.get("dialogue_protocol") == 2 and field(state, "mode") == "dynamic"
    messages = [field(e, "payload") for e in field(state, "events", ()) if field(e, "type") == "expert_message"
                and (not protocol or field(e, "session_id") == field(state, "session_id"))]
    events = {field(payload, "artifact_id"): payload for payload in messages}
    results = [row for row in spoken_rows(state) if field(row, "artifact_id") in events]
    if protocol:
        counts = Counter(field(item, "artifact_id") for item in messages)
        versions = Counter(field(row, "artifact_id") for row in results)
        results = [r for r in results if (key := field(r, "artifact_id")) and counts[key] == versions[key] == 1]
    dispatch = {field(step, "result_artifact_id"): step for step in field(state, "dispatch_logs", ())
                if field(step, "target_expert") and field(step, "result_artifact_id")}
    replaced = {field(r, "revised_from") for r in results if field(r, "revised_from")}
    held = bool(field(state, "immediate_alerts") or field(state, "status") == "failed"
                or field(state, "quarantined_claims") and not protocol)
    conflicts = field(state, "conflicts", {})
    collisions = field(state, "meal_collisions", {})
    changes = field(state, "condition_changes", ())
    # 暂缓执行不等同于急停。用同一个快照事实约束实时群聊、历史回看和跨轮讨论。
    prior = field(state, "follow_up")
    activity_hold = protocol and entry.get("hold_activity")
    aware = bool(field(prior, "published", {}).get("activity_hold"))
    cards, raised = {}, {}
    for row in results:
        key = field(row, "artifact_id")
        event = events[key]
        if field(row, "expert_id") != field(event, "expert_id") or (
                field(row, "artifact_version") != field(event, "artifact_version")):
            continue
        aware = aware or bool(field(field(row, "group_post"), "hold_activity"))
        before_hold = activity_hold and not aware and field(row, "expert_id") == "fitness_schedule"
        interrupted = (protocol and field(state, "status") == "failed" and entry.get("interrupted_discussion")
                       and not field(state, "immediate_alerts") and not field(state, "pending_conditions")
                       and (field(dispatch.get(key), "coordination") or {}).get("change") == len(changes))
        card = _card(row, event, state, replaced, (held and not interrupted) or before_hold, protocol)
        if interrupted:
            if public_opinion(card) and not card.get("pending_check") and field(row, "expert_id") not in (
                    set(field(field(state, "progress"), "degraded", ())) | set(field(field(state, "progress"), "failed", ()))):
                card["interrupted"] = True
            else:
                card = _card(row, event, state, replaced, True, protocol)
        if (protocol and public_opinion(card) and
                (field(dispatch.get(key), "coordination") or {}).get("planning_hold")):
            card["reference_only"] = True
        links = card["links"]
        step = dispatch.get(key)
        # 只连向已存在的、位于本轮更早位置的原件。同一对象仅保留最具体的关系。
        def link(target, relation, **details):
            if target in cards and not any(i.get("artifact") == target for i in links):
                links.append(dict(artifact=target, relation=relation, **details))

        for issue in field(row, "conflicts", ()):
            cid = field(issue, "conflict_id")
            if field(issue, "raised_by") != field(row, "expert_id") or cid not in conflicts:
                continue
            raised[cid] = key
            original = field(issue, "target_artifact_id")
            point = collisions.get(cid)
            meal = next((m for m in cards.get(original, {}).get("meals", [])
                         if m["date"] == field(point, "day") and m["index"] == field(point, "meal_index")), None)
            link(original, "conflict", **({"meal": meal} if meal else {}))
        for cid in field(step, "triggered_by_conflicts", []):
            issue = conflicts.get(cid)
            if issue and field(issue, "target_expert") == field(row, "expert_id"):
                link(raised.get(cid), "response", resolved=bool(
                    field(issue, "status") == "RESOLVED" and field(issue, "resolution_artifact_id") == key))
        if protocol:
            for origin in (field(step, "coordination") or {}).get("responding_to", []):
                link(origin, "response")
                if origin in cards:
                    card["discussion"] = cards[origin]["discussion"] = True
        for item in field(row, "evidences", []):
            if field(item, "source_type") != "AGENT_CLAIM":
                continue
            ref = field(item, "source_ref", "")
            for prior, source in cards.items():
                qualified = source["role"] + ":" + prior
                if source["role"] != card["role"] and (ref in (prior, qualified) or ref.startswith(
                        (prior + ".", qualified + ":"))):
                    link(prior, "uses")
        before = field(row, "revised_from")
        if (before in cards and cards[before]["role"] == card["role"]
                and cards[before]["version"] + 1 == card["version"]):
            link(before, "revision")
        for index, change in enumerate(changes):
            if (key in field(change, "result_artifact_ids", ()) and
                    (str(index) in entry.get("group_received", {}) or field(change, "new_condition_text") !=
                     field(field(field(state, "profile_manager"), "profile"), "raw_text"))):
                links.append({"relation": "change", "change_index": index})
        cards[key] = card
    thread = {"cards": cards}
    if protocol:
        thread["protocol"] = 2
    plan = field(state, "final_plan")
    if (activity_hold and not held and not field(plan, "exercise_stop") and field(plan, "reply_source") != "safety"
            and not entry.get("stopped_reference") and not field(state, "self_immediate_alert")
            and not field(prior, "exercise_reassessment_required")):
        thread["activity_hold"] = True
    if (field(state, "status") == "completed" and plan and not held and not schedule_consultation(state)
            and not field(plan, "meal_plan") and not field(plan, "exercise_and_schedule")
            and not field(plan, "exercise_stop") and not field(plan, "risk_redlines")
            and field(plan, "reply_source") in {"team_model", "checked_summary"}):
        labels = (("plan_window", "开始日期"), ("plan_duration", "计划天数"), ("daily_budget_rmb", "每天餐费上限"))
        missing = [label for key, label in labels if key in (entry.get("pending_fields") or ())]
        if entry.get("schedule_review_pending"):
            missing.append("固定日程")
        if missing:
            thread["pending_plan"] = missing

    def public_pointer(ref):
        visible = safe_pointer(state, ref, cards) if protocol else ref
        return {key: value for key, value in visible.items()
                if key not in {"retained_as", "non_activity_summary", "held_opinion"}}

    if entry.get("group_reply"):
        thread["reply"] = public_pointer(entry["group_reply"])
    if entry.get("change_replies"):
        thread["change_replies"] = {key: public_pointer(ref) for key, ref in entry["change_replies"].items()}
    if received := entry.get("group_received"):
        thread["received"] = received
    if pending := field(state, "pending_conditions"):
        thread["waiting"] = [
            {"received": stamp.isoformat() if hasattr(stamp := field(item, "received_at"), "isoformat") else stamp,
             **({"reply": public_pointer(ref)} if (ref := field(field(item, "update"), "reply_to")) else {})}
            for item in pending
        ]
    if entry.get("addressed"):
        thread["addressed"] = entry["addressed"]
    return thread
