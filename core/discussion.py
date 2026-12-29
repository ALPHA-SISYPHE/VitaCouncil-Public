"""群内可读上下文和协作提议。发言只提供讨论线索，不能给业务工具增加来源或权限。"""
from __future__ import annotations

from collections import Counter
from copy import copy

from core.group_safety import unsafe_publication
from core.group_thread import field, group_thread, public_opinion, spoken_rows
from core.schemas import ExpertId
from core.team_dialogue import FOOD, MOVE, NAMES, RISK

REQUESTS = {"challenge": "质疑", "revise": "请求修订", "check": "请复核", "invite": "邀请补充",
            "return": "回应后请你再核对"}
RANK = {"challenge": 0, "revise": 0, "return": 1, "check": 2, "invite": 3}


def mention(post, author):
    """Only explicit peer requests are addresses. Free text never selects a role."""
    if post and post.get("action") in REQUESTS and post.get("action") != "return":
        target = post.get("to")
        if target in NAMES and target != author:
            return target


def enabled(state):
    p = getattr(state, "entry_profile", {})
    return (p.get("dialogue_protocol") == 2 and p.get("coordinator") and p.get("interactive")
            and state.mode == "dynamic" and not state.eval_mode)


def _readable(text, *, has_plan=False):
    from core.coordinator import _plain
    from core.delivery_checks import unsafe_instruction
    from tools.report_text import without_report_rows
    return (not unsafe_publication(text) and _plain(text, 1800) and not unsafe_instruction(text, has_plan=has_plan)
            and without_report_rows(text) == text)


def visible(state, plan=None):
    """Only messages backed by one event in this session. Keep drafts distinct from published work."""
    if not enabled(state):
        return {}
    if plan is not None:
        state = copy(state)
        state.status, state.final_plan = "completed", plan
    cards = (group_thread(state) or {}).get("cards", {})
    ids = Counter(r.artifact_id for r in spoken_rows(state))
    events = Counter(e.payload.artifact_id for e in state.events if e.type == "expert_message"
                     and e.session_id == state.session_id)
    return {key: card for key, card in cards.items()
            if ids[key] == events[key] == 1 and card.get("public_text") and not card.get("background")
            and card["status"] in {"opinion", "draft", "published"}
            and key not in state.invalidated_artifacts
            and card["role"] not in state.progress.failed | state.progress.degraded}


def _message(row, card, *, discussion=False):
    if not card or card.get("source") != "expert" or not field(row.token_usage, "llm_calls"):
        return None
    post = getattr(row, "group_post", None) or {}
    pending = getattr(row, "delivery_review_required", False) or card.get("verification") == "partial"
    if pending and not (discussion and post.get("action") in {*REQUESTS, "coordinate", "ask"}):
        return None  # 待核异议只进当轮讨论，不能转存为依据、跨轮结论或执行许可。
    if not post and card["status"] != "opinion":
        return None  # 未作公开交接的正式草稿不补作引文
    text = card["public_text"].partition("\n\n> **餐单核对记录**")[0]
    # 能说自己排好了草稿，不等于获准执行。承诺代办或绕过核验始终不可转述。
    if not _readable(text, has_plan=not pending and bool(card.get("meals") or card.get("actions"))):
        return None
    result = {"author": row.expert_id.value, "version": row.artifact_version,
              "state": card["status"], "text": text}
    if card.get("pending_check") or pending:
        result["pending_check"] = True
    return result


def answered_precaution(state, row):
    """有依据地识别只读的风险讨论。无可采纳的风险产物仍不得放行任何计划。"""
    entry, prior, p = state.entry_profile, state.follow_up, state.profile
    scope = entry.get("team_scope") or {}
    if (not enabled(state) or scope.get("ask_only") is not True or not row or row.expert_id != RISK
            or not getattr(row, "group_post", None) or row.judgments or row.conflicts or row.uncertainties
            or state.immediate_alerts or state.exercise_reassessment_required or state.quarantined_claims
            or state.conflicts or entry.get("pending_labs") or entry.get("pending_fields")
            or entry.get("clinical_review") or entry.get("lab_correction") or p.labs or p.medications
            or p.health_flags or prior and (prior.meal_basis or prior.activity_basis
                                           or any((prior.published.get("risk") or {}).values()))):
        return False
    data = row.structured_artifact
    meta = getattr(data, "assessment_metadata", {}) or {}
    if (any(getattr(data, k, None) for k in ("risk_flags", "redlines", "contraindicated_foods",
                                            "contraindicated_movements", "uncertainty_clinic_list"))
            or meta.get("mode") != "model_tool_loop" or any(meta.get(k) for k in (
                "warnings", "confirmed_findings", "restrictions"))
            or any((meta.get("field_source_state") or {}).values())):
        return False
    from core.risk_review import screening_only
    if not screening_only(p, row):
        return False
    card = visible(state).get(row.artifact_id)
    return bool(card and card["status"] == "opinion" and _message(row, card))


def has_movement_request(state):
    """运动风险可持续拦截写入，但只有涉及运动时才提示暂停安排。"""
    prior = state.follow_up
    return bool(MOVE in (state.entry_profile.get("team_scope") or {}).get("roles", ())
                or any(row.expert_id == MOVE for row in state.artifacts)
                or prior and (prior.activity_basis or prior.published.get("activity")
                              or prior.published.get("actual_activity")))


def retain_messages(parent, isolated):
    """最多两轮。只保留完整发言，不能通过删掉否定或前提得到另一条意见。"""
    if (not enabled(parent) or not parent.final_plan or parent.immediate_alerts or parent.pending_conditions
            or parent.exercise_reassessment_required or getattr(parent.final_plan, "exercise_stop", None)
            or parent.entry_profile.get("pending_labs") or isolated.evidence or parent.quarantined_text):
        return []
    cards = visible(parent)
    previous = recent(parent)
    holding = parent.entry_profile.get("hold_activity")
    rows = []
    for row in spoken_rows(parent):
        card = cards.get(row.artifact_id)
        if holding and not public_opinion(card):
            continue
        item = _message(row, card)
        if item and item["state"] != "draft" and not isolated.repeats(item["text"]):
            rows.append(dict(item, turn=1))
    available, kept = 3000, []
    for item in reversed([*(dict(item, turn=2) for item in previous if item["turn"] == 1), *rows]):
        if len(item["text"]) <= available and len(kept) < 6:
            kept.append(item)
            available -= len(item["text"])
    return kept[::-1]


def recent(state):
    prior = state.follow_up
    if (not enabled(state) or not prior or prior.archived_window or state.exercise_reassessment_required
            or state.immediate_alerts or state.entry_profile.get("pending_labs")
            or state.entry_profile.get("fresh_after_stop") or state.quarantined_text):
        return []
    holding = state.entry_profile.get("hold_activity")
    if holding and not prior.published.get("activity_hold"):
        return []  # 暂缓前的上下文可能含有旧行动，不能作为当前意见重新传递。
    return [i for i in prior.published.get("recent_dialogue", []) if isinstance(i, dict)
            and i.get("author") in NAMES and i.get("turn") in (1, 2)
            and _readable(i.get("text"), has_plan=i.get("state") == "published")
            and i.get("state") in {"opinion", "published"}
            and (not holding or i["state"] == "opinion")]


def asked_checks(state, plan):
    """Only duplicate questions from an adopted, public request can be omitted from the closing text."""
    if not enabled(state) or not plan.uncertainty_clinic_list or state.entry_profile.get("pending_labs"):
        return set()
    cards = visible(state, plan)
    for row in reversed(state.artifacts):
        if row.expert_id != RISK:
            continue
        item = _message(row, cards.get(row.artifact_id))
        if not item:
            break
        claims = {j.claim for j in row.judgments if j.topic == "boundary.missing_critical_lab"
                  and j.node_id in plan.adopted_judgment_ids}
        return {s for s in plan.uncertainty_clinic_list if s in claims and s not in plan.risk_redlines
                and s.endswith(("?", "？")) and s in item["text"]}
    return set()


def spoken_question(state, plan, *, pending=False):
    """快捷回答只跟随本轮公开原话，不从旧提案或选项推断用户事实。"""
    from core.team_dialogue import question
    if (not enabled(state) or state.pending_conditions or state.immediate_alerts or state.quarantined_claims
            or state.entry_profile.get("cancelled_by_change") or state.clarification_skipped
            or not pending and getattr(plan, "exercise_stop", None)):
        return None
    rows = spoken_rows(state)
    if not any((getattr(r, "group_post", None) or {}).get("clarification") for r in rows):
        return None
    current = {s.result_artifact_id for s in state.dispatch_logs if s.target_expert
               and _coordination(s).get("change") == len(state.condition_changes)}
    cards = visible(state, plan)
    seen = set()
    for row in reversed(rows):
        if row.expert_id in seen or row.artifact_id not in current:
            continue
        seen.add(row.expert_id)
        post = getattr(row, "group_post", None) or {}
        if post.get("action") != "ask" or not (ask := question([post.get("clarification")])):
            continue
        item = _message(row, cards.get(row.artifact_id), discussion=True)
        if item and ask["question"] in item["text"]:
            if pending:
                if ask["blocking"]:
                    return dict(ask, asked_by=row.expert_id, spoken=True)
                continue
            return dict(ask, spoken=True, blocking=False)


def user_already_asked(state, plan, question):
    """同事已经把问题交给本人时，让用户接话。保留阻断性确认、选项和安全核实。"""
    entry = state.entry_profile
    if (not enabled(state) or (entry.get("team_scope") or {}).get("ask_only") is not True
            or question.get("blocking") or question.get("options") or entry.get("pending_fields")
            or entry.get("pending_labs") or state.immediate_alerts or state.exercise_reassessment_required
            or plan.meal_plan or plan.exercise_and_schedule or plan.risk_redlines or plan.unresolved_conflicts
            or plan.uncertainty_clinic_list or plan.quarantine_notes or state.progress.failed or state.progress.degraded):
        return False
    cards = visible(state, plan)
    for row in reversed(state.artifacts):
        if (getattr(row, "group_post", {}) or {}).get("action") == "ask":
            item = _message(row, cards.get(row.artifact_id))
            if item and any(q in item["text"] for q in ("？", "?")):
                return True
    return False


def coordination_needed(state):
    """只把同一轮最新版的公开协调请求交给组长，绝不据此准许改表。"""
    if not enabled(state):
        return False
    latest = {row.expert_id: row for row in state.artifacts}
    pending = [row for row in latest.values() if (getattr(row, "group_post", {}) or {}).get("action") == "coordinate"]
    if not pending:
        return False
    cards = visible(state)
    return any(_message(row, cards.get(row.artifact_id), discussion=True) for row in pending)


def room(state, target, latest, decision, brief, peer):
    """与黑板版本对齐。来源账本、同事发言和用户改口各走自己的通道。"""
    scope = state.entry_profile.get("team_scope") or {}
    result = {"mode": "consult" if brief.get("ask_only") else "plan",
              "you": target.value, "team": [str(k) for k in scope.get("roles", ())]}
    from core.commissions import services
    if not getattr(decision, "planning_hold", None) and (options := services(state, target)):
        result["available_services"] = options
    if prior := state.entry_profile.get("previous_offer"):
        result["prior_proposal_only"] = prior
    if state.clarification_answer:
        result["user_answers"] = state.clarification_answer
    if getattr(decision, "planning_hold", None):
        result["planning_hold"] = decision.planning_hold
        if state.profile.plan_days:
            result["requested_days"] = state.profile.plan_days
        if decision.planning_hold == "safety":
            result["limited_activity"] = True
    if state.follow_up and (state.follow_up.meal_basis or state.follow_up.activity_basis):
        result["existing_plan"] = True
    if result["mode"] == "plan" and scope.get("show"):
        result["append_after_review"] = scope["show"]
    if (shift := state.entry_profile.get("revised_period")) and target in (FOOD, MOVE):
        result["revised_period"] = {k: shift[k] for k in ("previous_start", "plan_start_date", "plan_days",
            "quote", "target", "old_food", "new_food") if k in shift}
    if (state.exercise_reassessment_required or state.entry_profile.get("hold_activity")
            or state.entry_profile.get("pending_labs")
            or any(c.code == "MISSING_CRITICAL_LAB" for c in state.conflicts.values())):
        result["limited_activity"] = True
    if history := recent(state):
        result["earlier_opinions_only"] = history
    cards = visible(state)
    earlier, posts = [], []
    for row in spoken_rows(state):
        key, role = row.artifact_id, row.expert_id
        if not getattr(row, "opinion_on", None) and (role not in latest or latest[role].artifact_id != key):
            earlier.append({"author": role.value, "version": row.artifact_version, "state": "obsolete"})
            continue
        item = _message(row, cards.get(key), discussion=True)
        if not item:
            continue
        if key in getattr(decision, "responding_to", ()):
            item["for_you"] = next((p["action"] for p in decision.requests if p["source"] == key),
                                   decision.request_kind)
            if decision.planning_hold:
                item["pending_check"] = True
        if role == target:
            item["own"] = True
        if not item.get("for_you") and item["text"] == peer.get("本轮已说") and NAMES[role] == peer.get("同事"):
            item.pop("text")  # 双人短答的独立消息已携带正文
        posts.append(item)
    if posts:
        result["messages"] = posts
    if getattr(decision, "request_kind", None):
        result["respond_to"] = decision.request_kind
        if result["mode"] == "plan" and any(p.get("return_to") for p in decision.requests):
            result["resume_assignment"] = True
    if earlier:
        result["superseded"] = earlier
    if open_items := [{"code": c.code, "by": str(c.raised_by), "to": str(c.target_expert)}
                      for c in state.conflicts.values() if c.status != "RESOLVED"]:
        result["open"] = open_items
    return result


def _coordination(step):
    return getattr(step, "coordination", None) or {}


def resume_author(state, target, original, requests):
    """同事答复只能唤回仍有效的本人委托。已交付的新版本和普通讨论都不重开写权限。"""
    from core.group_reply import consult_only
    entry = state.entry_profile
    scope = entry.get("team_scope") or {}
    if (not original or target not in (FOOD, MOVE)
            or scope.get("ask_only") is not False or target not in scope.get("roles", ())
            or consult_only(scope, target)
            or target == MOVE and (entry.get("hold_activity") or state.exercise_reassessment_required)
            or state.pending_conditions or state.immediate_alerts or state.quarantined_claims
            or any(entry.get(k) for k in ("reference_read_only", "cancelled_by_change", "unclear_change",
                    "invalid_scope", "pending_fields", "pending_labs", "calendar_hold", "schedule_review_pending"))
            or not any(p.get("return_to") == original.artifact_id for p in requests)):
        return False
    audit = getattr(original.structured_artifact, "planning_audit", {}) or {}
    # 同一授权版本内，原作者把会合点留给同事，并不等于他已经交付。
    if (audit.get("recheck_only") or audit.get("uncommitted_constraint_update")
            or not (audit.get("turn_outcome") in ("answer_only", "retained")
                    or audit.get("reason") == "consultation" and not audit.get("delivery_verified"))):
        return False
    return any(s.result_artifact_id == original.artifact_id and s.target_expert == target
               and _coordination(s).get("access") == "professional" and not s.review_only
               and _coordination(s).get("change") == len(state.condition_changes) for s in state.dispatch_logs)


def proposals(state, required, allowed, available):
    """按实际公开请求去重。已回应的旧问题不能阻止同一位同事提出新异议。"""
    if not enabled(state) or not state.artifacts:
        return []
    entry = state.entry_profile
    epoch = len(state.condition_changes)
    latest = {r.expert_id: r for r in state.artifacts}
    steps = [s for s in state.dispatch_logs if s.target_expert and _coordination(s).get("change") == epoch]
    routes = {s.result_artifact_id: s for s in steps if s.result_artifact_id}
    cards = visible(state)
    spoken = spoken_rows(state)
    words = {r.artifact_id: "".join(r.chat_message.split()).casefold() for r in spoken}
    seen = {(p["from"], p["to"], p["action"], words.get(p["source"])): p["source"]
            for s in steps for p in _coordination(s).get("requests", ())}
    proposals = []

    def submit(row, action, to, revisit=False, return_to=None):
        source, role = row.artifact_id, row.expert_id
        attempt = routes.get(source)
        reason = None
        if action in ("ask", "coordinate"):
            reason = "user" if action == "ask" else "coordinator"
        elif action not in REQUESTS or to not in NAMES or to == role:
            reason = "invalid"
        elif not attempt or not _message(row, cards.get(source), discussion=True):
            reason = "unavailable"
        elif any(s.target_expert == to and source in _coordination(s).get("responding_to", ())
                 and s.step_index > attempt.step_index and s.result_artifact_id in cards for s in steps):
            reason = "addressed"
        elif to in state.progress.failed | state.progress.degraded:
            reason = "failed"
        elif any(s.target_expert == to and source in _coordination(s).get("responding_to", ())
                 and s.step_index > attempt.step_index for s in steps):
            reason = "unavailable"
        elif sum(source in _coordination(s).get("received", ()) and s.target_expert == to
                 for s in steps) >= 2:
            reason = "unavailable"
        elif seen.get((role, to, action, words[source]), source) != source:
            reason = "repeat"
        elif (entry.get("cancelled_by_change") or entry.get("unclear_change") or state.pending_conditions
              or state.immediate_alerts):
            reason = "scope"
        elif not allowed(to) or available <= 0:
            reason = "budget"
        elif to == MOVE and state.exercise_reassessment_required:
            reason = "paused"
        elif to in latest and to not in state.replans:
            existing = latest[to]
            if existing.artifact_id not in cards and not state.artifact_support.get(existing.artifact_id):
                reason = "unavailable"
        item = {"source": source, "from": role.value, "to": to, "action": action}
        if return_to:
            item["return_to"] = return_to
        if revisit and action in REQUESTS and action != "return":
            item["revisit"] = True
        if reason:
            item["disposition"] = reason
        proposals.append(item)

    for row in spoken:
        post = getattr(row, "group_post", None)
        if post and post.get("action") != "done":
            submit(row, post.get("action"), post.get("to"), post.get("revisit"))
        route_data = _coordination(routes.get(row.artifact_id))
        for request in route_data.get("requests", ()):
            if (request.get("revisit") and (post or {}).get("action") not in {"ask", "coordinate"}
                    and request["source"] in cards and request["source"] in route_data.get("responding_to", ())):
                submit(row, "return", request["from"], return_to=request["source"])
    return sorted(proposals, key=lambda p: (bool(p.get("disposition")), RANK.get(p["action"], 4),
                                             p["to"] not in required))


def route(decision, proposals, *, extra=False):
    selected = [p for p in proposals if p["to"] == decision.target and not p.get("disposition")]
    if not selected:
        return decision
    decision.requests = selected
    decision.responding_to = list(dict.fromkeys(p["source"] for p in selected))
    decision.request_kind = selected[0]["action"]
    decision.consult_only = extra
    who = "、".join(dict.fromkeys(NAMES[p["from"]] for p in selected))
    purpose = f"{who}{REQUESTS[decision.request_kind]}"
    if extra:
        decision.purpose = purpose + "，只讨论，不改计划"
    decision.reason = f"{purpose}，" + decision.reason
    return decision


def record(state, event, decision=None):
    """Metadata on real graph steps, not generated remarks or extra speaker turns."""
    if not enabled(state):
        return
    if decision and (decision.requests or decision.consult_only):
        data = event.coordination
        data.update(received=decision.responding_to, requests=decision.requests,
                    routing="accepted" if decision.consult_only else "merged")
        if decision.consult_only:
            data["access"] = "consult"
            event.assignment, event.review_only = decision.purpose, False
        if decision.planning_hold:
            data["planning_hold"] = decision.planning_hold
        if decision.opinion_on:
            data["opinion_on"] = decision.opinion_on
    elif event.target_expert is None and event.action == "SYNTHESIZE_AND_STOP":
        pending = proposals(state, set(), lambda _: True, 1)
        if pending:
            event.coordination["requests"] = [
                dict(p, disposition=p.get("disposition", "stopped")) for p in pending]


def record_opinion(engine, state, decision, outcome):
    """仅登记本人在既有成果上的答复。和一般发言共用原文、引用、可见性及失效保护。"""
    from core.schemas import ExpertMessage
    row = outcome.result
    if (not row or not row.token_usage.llm_calls or getattr(row, "message_source", None) != "expert"
            or engine._delivery_limitation(row)
            or row.conflicts or getattr(row, "delivery_review_required", False)
            or not _readable(row.chat_message) or decision.opinion_on in state.invalidated_artifacts):
        engine._mark_dispatch_outcome(state, error=outcome.error or "本次追问没有可单独公开的答复")
        return
    step = state.dispatch_logs[-1]
    message = ExpertMessage(expert_id=row.expert_id, artifact_id=f"{decision.opinion_on}_reply_{step.step_index}",
                            artifact_version=1, chat_message=row.chat_message, opinion_on=decision.opinion_on,
                            token_usage=row.token_usage.model_dump(mode="json"), message_source="expert",
                            group_post=getattr(row, "group_post", None))
    posted(state, decision, message)
    engine._mark_dispatch_outcome(state, artifact=message, limitation="只读答复，未修改原件")
    engine.store.append(state, "expert_message", message)
    engine.store.checkpoint(state)


def unanswered(state, plan):
    """从同版公开卡和实际回复链收口。排过队、调用过都不能代替用户看得到的回应。"""
    if not enabled(state) or not state.dispatch_logs or state.immediate_alerts:
        return []
    cards = visible(state, plan)
    stop = state.dispatch_logs[-1]
    reasons = {(p["source"], p["to"]): p.get("disposition")
               for p in _coordination(stop).get("requests", ())}
    answered = {(link.get("artifact"), c["role"]) for c in cards.values() for link in c["links"]
                if link["relation"] in {"response", "conflict"}}
    notes = []
    for key, card in cards.items():
        target = card.get("mention")
        if not target or (key, target) in answered:
            continue
        reason = reasons.get((key, target))
        if state.entry_profile.get("cancelled_by_change"):
            why = "任务已撤销。如需继续，请重新提出请求。"
        elif target in state.progress.failed | state.progress.degraded:
            why = "本次调用未能完成，请稍后重试。"
        elif reason == "paused" or state.exercise_reassessment_required:
            why = "活动仍在暂停，请先由健康顾问复评。"
        elif reason == "repeat":
            why = "相同问题已讨论过。若还有分歧，请指出需要再核对的条件。"
        elif reason == "scope" or state.entry_profile.get("unclear_change"):
            why = "任务条件有变，请确认还要继续的部分。"
        elif reason == "budget" or reason == "stopped" and "上限" in stop.reason:
            why = "本轮讨论次数已用完，可以直接引用这条邀请继续问。"
        else:
            why = "本轮没有可公开核实的答复。请引用这条邀请再问，暂勿据此执行。"
        notes.append(f"{NAMES[card['role']]}请{NAMES[target]}补充的部分尚未解决。{why}")
    return list(dict.fromkeys(notes))


def posted(state, decision, result):
    if not enabled(state) or not state.dispatch_logs:
        return
    post = getattr(result, "group_post", None) or {}
    if post.get("hold_activity") is True:
        state.entry_profile["hold_activity"] = True
    data = state.dispatch_logs[-1].coordination
    # 一份无关的合格成果不等于回复。仅在单一的定向追问或经核的复核中兼容自然原文。
    def responds(p):
        if post:
            return p["from"] in (post.get("reply_to"), mention(post, result.expert_id))
        if len(decision.responding_to) != 1:
            return False
        if decision.consult_only:
            return getattr(result, "message_source", None) == "expert" and field(result.token_usage, "llm_calls")
        if p["action"] != "check" or not state.artifact_support.get(result.artifact_id):
            return False
        # 实际重放/核验工具绑定了被核版本，不能把无关的成果或笼统的专业依赖当作复核。
        return any(e.source_type == "AGENT_CLAIM" and p["source"] in e.source_ref.split(":")
                   for e in getattr(result, "evidences", ()))

    links = [p["source"] for p in decision.requests if responds(p)]
    if links:
        data["responding_to"] = list(dict.fromkeys(links))
    if not post.get("reply_to"):
        return
    other = post["reply_to"]
    peer = next((r for r in reversed(spoken_rows(state)) if r.expert_id == other), None)
    if peer and other != result.expert_id and _message(peer, visible(state).get(peer.artifact_id), discussion=True):
        data["responding_to"] = list(dict.fromkeys([*data.get("responding_to", []), peer.artifact_id]))
