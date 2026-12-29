"""按本人的新请求复核上轮确认的活动时段；不继承历史助手的执行许可。"""
from copy import deepcopy
from datetime import date
import re

from core.periodic_schedule import (
    _clock, _minutes, activity_explanation_matches, check_activity, has_periodic_rule,
)
from tools.quoted_numbers import literal_value


_MOVE = "fitness_schedule"
_NUMBER = r"[0-9一两二三四五六七八九十]+"
_COUNT = rf"(?P<count>{_NUMBER})(?:次|段|个时段|个空档)"
_LENGTH = rf"(?:(?:每次|每段|各)?(?P<minutes>{_NUMBER})分钟)?"
_REFERENCE = r"(?:(?:刚才|刚刚|刚|上次|前面|上面|之前)?(?:说好|定好|确认好|确认|选好|定)的|上述|前述)?(?:这|那)?"
_PUT = r"(?:放进|放到|放在|加入|加到|加进|排到|排在|排进|排入|写进|写入|记进|记到|记入|添加到|列入)"
_PLAN = r"(?:日程表?|时间表|活动表|安排|计划表?)"
_REQUEST = re.compile(
    rf"(?:那就?|好的?[，,]?)?@?[，,]?(?:麻烦|请)?你?(?:帮我|给我|替我)?"
    rf"(?:把|将)?{_REFERENCE}{_COUNT}{_LENGTH}(?:的)?(?:活动|运动|舒展|拉伸|训练)?[，,]?"
    rf"{_PUT}@?的?(?:我的)?{_PLAN}(?:里|中|上)?(?:吧|就行)?"
    r"(?:[。!！,，](?:我会|我就|我)?(?:按这个做|照着做|照做|按时做|谢谢))?[。!！]?"
)
_HELD = ("pending_fields", "pending_labs", "invalid_scope", "schedule_review_pending", "calendar_hold",
         "unclear_change", "cancelled_by_change", "clinical_review", "requires_safety_review",
         "hold_activity", "stopped_reference", "redated_menu", "direct_reply", "unread_initial_request")
_INVALID = (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError)


def _routine(state):
    p = state.profile
    return (state.mode == "dynamic" and not state.eval_mode and not state.calendar_locked
            and not (state.immediate_alerts or state.exercise_reassessment_required or state.pending_conditions
                     or state.condition_changes or state.progress.failed or state.progress.degraded or state.progress.revisions
                     or state.conflicts or state.invalidated_artifacts or state.quarantined_claims
                     or state.quarantined_evidence or state.quarantined_text or state.stopped_reference
                     or p.fixed_schedule or p.labs or p.medications or p.health_flags
                     or any(state.entry_profile.get(name) for name in _HELD)))


def _request(text, actual, today, windows, minutes):
    """日期、数量和任何重述的时长必须逐字对应同一份新的排程指令。"""
    from core.profile_extract import _FULL_DATE, _MONTH_DAY, _ONCE, _WEEKDAY_DATE, _check_mentioned_dates
    text = re.sub(r"^[@＠]行动教练[，,]?", "", re.sub(r"\s+", "", text))
    if "@" in text:
        return False
    days = sorted((m for p in (_FULL_DATE, _MONTH_DAY, _ONCE, _WEEKDAY_DATE)
                   for m in p.finditer(text)), key=lambda m: m.start())
    if not days or len(days) > 2:
        return False
    end = days[0].end()
    if len(days) == 2:
        left, right = days
        if (left.re == _WEEKDAY_DATE) == (right.re == _WEEKDAY_DATE):
            return False
        join = text[end:right.start()]
        if join not in ("", "(", "（") or join and text[right.end():right.end()+1] != {"(": ")", "（": "）"}[join]:
            return False
        end = right.end() + len(join)
    _check_mentioned_dates(text, today, actual)
    request = _REQUEST.fullmatch(text[:days[0].start()] + "@" + text[end:])
    return (bool(request) and int(literal_value(request["count"])) == len(windows)
            and (not request["minutes"] or int(literal_value(request["minutes"])) == minutes))


def _prior_inputs(context):
    return [m["content"] for m in context.history if m.get("role") == "user"][-2:]


def _verified(state):
    """重读本人两轮原话，不使用回复卡片的描述、草稿、窗口猜测或助手的确认。"""
    from core.profile_extract import _verify_periodic_windows, _periodic_request
    entry, prior = state.entry_profile, state.follow_up
    carry = entry["periodic_carry"]
    if (carry.get("parent") != prior.parent_session_id or prior.archived_window or prior.exercise_reassessment_required
            or prior.meal_basis or prior.published.get("meals") or prior.published.get("actual_activity")
            or not _routine(state)):
        raise ValueError("unavailable source")
    duty, answer = _prior_inputs(prior)
    if not has_periodic_rule(duty):
        raise ValueError("missing original duty")
    source, actual, count, minutes = _periodic_request(duty, date.fromisoformat(carry["anchor"]))
    confirmed_on = date.fromisoformat(carry["confirmed_on"])
    iso = actual.isoformat()
    first = date.fromisoformat(state.profile.plan_start_date)
    if not (confirmed_on <= state.calendar_today <= actual and 0 <= (actual - first).days < (state.profile.plan_days or 7)):
        raise ValueError("expired or different period")
    if carry["existing"]:
        # 已发布版只能原样复核，不替当前轮次创建一组训练。
        basis = prior.activity_basis
        items = basis["activity"]["exercise_sessions"]
        windows = [[s["start_time"], s["end_time"]] for s in items]
        if (not prior.published.get("activity") or len(items) != count
                or any(s["date"] != iso or _minutes(s["end_time"]) - _minutes(s["start_time"]) != minutes
                       or not source.contains_free_interval(_minutes(s["start_time"]), _minutes(s["end_time"]))
                       for s in items)):
            raise ValueError("different published activity")
    else:
        row = carry["row"]
        verified = _verify_periodic_windows(row, answer, duty, carry["anchor"], confirmed_on)
        if (prior.activity_basis or prior.published.get("activity") or row["path"] != "available_window"
                or not verified or verified != carry["confirmation"]):
            raise ValueError("invalid availability source")
        windows = verified["windows"]
    if not _request(state.profile.raw_text, actual, state.calendar_today, windows, minutes):
        raise ValueError("different request")
    return source, actual, minutes, windows, duty


def inherit_periodic_windows(parent, state, isolated):
    """只在用户明确引用上次时段时保留同一父链的一轮核验材料。"""
    entry = parent.entry_profile
    prior, text = state.follow_up, re.sub(r"\s+", "", state.profile.raw_text)
    if (not prior or not entry.get("coordinator") or state.mode != "dynamic"
            or not re.search(_PUT, text) or not re.search(_PLAN, text)
            or not re.search(rf"{_NUMBER}(?:次|段|个时段|个空档)", text)
            or not (re.search(r"这|那|刚|上次|上述|前述|之前|定的|确认的", text) or state.entry_profile.get("group_reply"))):
        return
    record = entry.get("periodic_windows_confirmed")
    inputs = _prior_inputs(prior)
    existing = bool(prior.activity_basis or prior.published.get("activity"))
    if not record and not ((existing or parent.follow_up and parent.follow_up.activity_basis)
                           and len(inputs) == 2 and has_periodic_rule(inputs[0])):
        return
    # 缺失或已失效的核验材料不可被当作一条独立的新排程请求。
    state.entry_profile["periodic_carry"] = {}
    state.entry_profile.pop("first_plan", None)
    if (parent.status != "completed" or not parent.final_plan or not _routine(parent)
            or parent.final_plan.unresolved_conflicts or parent.final_plan.quarantine_notes
            or parent.final_plan.risk_redlines or parent.final_plan.uncertainty_clinic_list
            or not parent.follow_up or prior.parent_session_id != parent.session_id
            or len(inputs) != 2 or inputs[-1] != parent.profile.raw_text or isolated.repeats(inputs)
            or isolated.evidence or isolated.missing or parent.profile.constraints != state.profile.constraints
            or (entry.get("team_scope") or {}).get("ask_only") is not True
            or (entry.get("team_scope") or {}).get("roles") != [_MOVE]
            or (entry.get("team_scope") or {}).get("safety") != "screened"
            or (entry.get("team_scope") or {}).get("coupled") is not False):
        return
    try:
        carry = dict(parent=parent.session_id, existing=existing, confirmed_on=parent.calendar_today.isoformat(),
                     anchor=entry.get("pending_schedule_anchor") or parent.calendar_today.isoformat())
        if not existing:
            if parent.follow_up.activity_basis or parent.follow_up.published.get("activity"):
                return
            carry.update(row=deepcopy(entry["periodic_window_input"]), confirmation=deepcopy(record))
        state.entry_profile["periodic_carry"] = carry
        _verified(state)
    except _INVALID:
        state.entry_profile["periodic_carry"] = {}


def _authorized(state):
    entry = state.entry_profile
    scope = entry["team_scope"]
    if (not entry.get("coordinator") or not entry.get("interactive") or entry.get("reference_read_only")
            or scope.get("roles") != [_MOVE] or scope.get("primary") not in (None, _MOVE)
            or scope.get("ask_only") is not False or scope.get("coupled") is not False
            or scope.get("safety") != "screened" or scope.get("reschedule") or entry.get("duration")
            or entry.get("calendar") or entry.get("question") or not entry.get("attempted")):
        raise ValueError("no independent authorization")
    ref = entry.get("group_reply")
    if ref and (ref.get("session_id") != state.follow_up.parent_session_id or ref.get("author") != _MOVE
                or ref.get("kind") != "expert" or ref.get("state") not in ("opinion", "published")
                or ref.get("source") != "expert" or ref.get("paused_activity") or ref.get("unverified_risk")):
        raise ValueError("unavailable reference")
    source, actual, minutes, windows, duty = _verified(state)
    quote = scope["quote"]
    if (state.profile.raw_text.count(quote) != 1
            or not _request(quote, actual, state.calendar_today, windows, minutes)):
        raise ValueError("unconfirmed request")
    return source, actual, minutes, windows, duty


def prepare_periodic_followup(state, confirmed):
    """本人本轮明确要求排入日程后，才可将已确认的时段交给教练。"""
    entry = state.entry_profile
    if "periodic_carry" not in entry or (entry.get("team_scope") or {}).get("ask_only") is True:
        return
    try:
        if (set(confirmed or {}) - {"goals"} or getattr(confirmed, "invalid_scope", False)
                or getattr(confirmed, "team", None) != entry.get("team_scope")):
            raise ValueError("other change")
        _, actual, minutes, windows, _ = _authorized(state)
        entry["periodic_request"] = dict(date=actual.isoformat(), minutes_each=minutes, windows=deepcopy(windows))
    except _INVALID:
        entry["schedule_review_pending"] = True


def add_periodic_hints(state, hints):
    """只向行动教练提供本人已确认的时段和用于核对过渡的周期空隙。"""
    entry, task = state.entry_profile, hints.get("team_assignment")
    if "periodic_carry" not in entry or not task or task.get("ask_only") or task.get("review_only"):
        return
    try:
        source, actual, minutes, windows, _ = _authorized(state)
        if not entry.get("periodic_request"):
            raise ValueError("no current request")
        if entry["periodic_carry"]["existing"]:
            task.update(ask_only=True, purpose="此前已有对应活动。只用 review_published_activity 原样核对，不重复登记。")
            return
        left, right = map(_minutes, source.bounds)
        occupied = source.occupied()
        free = []
        for a, b in windows:
            start = max([left] + [e for _, e in occupied if e <= _minutes(a)])
            end = min([right] + [s for s, _ in occupied if s >= _minutes(b)])
            window = dict(date=actual.isoformat(), start_time=_clock(start), end_time=_clock(end), precision="minute")
            if window not in free:
                free.append(window)
        task["confirmed_activity_times"] = dict(
            date=actual.isoformat(), intervals=deepcopy(windows), minutes_each=minutes, availability_windows=free,
            note="本人上轮明确确认了 intervals，本轮明确要求排入日程。只按这些起止时间提交活动。"
                 "availability_windows 是周期占用之间的范围，供核对活动前后过渡。"
                 "遵守本人姿势限制，说明实际动作。不得增加或挪动活动。若有冲突请指出。")
    except _INVALID:
        task.update(ask_only=True, purpose="原活动时段与本次申请尚未核对一致。不给出可直接执行的新安排。")


def check_periodic_publication(state, result):
    """收口仅复核已获授权的当前工具产物，永不主动解除任何既存安全限制。"""
    from core.profile_extract import DAYS, _activity_times_match, _check_mentioned_dates
    entry = state.entry_profile
    if "periodic_carry" not in entry or result is None:
        return
    try:
        plan = result.structured_artifact
        if not plan.exercise_sessions and not getattr(plan, "activity_log", None):
            return
        source, actual, minutes, windows, duty = _authorized(state)
        iso = actual.isoformat()
        if (entry.get("periodic_request") != dict(date=iso, minutes_each=minutes, windows=windows)
                or result.expert_id != _MOVE or result.artifact_id in state.invalidated_artifacts):
            raise ValueError("different request")
        if entry["periodic_carry"]["existing"]:
            old = state.follow_up.activity_basis["activity"]
            current = plan.model_dump(mode="json")
            if (plan.planning_audit.get("turn_outcome") != "retained" or getattr(plan, "activity_log", None)
                    or any(current[k] != old[k] for k in ("exercise_sessions", "weekly_schedule_slots"))):
                raise ValueError("duplicate or changed activity")
            return
        support = state.artifact_support[result.artifact_id]
        tool, = [e for e in result.evidences if e.source_type == "TOOL_CALC"
                 and e.source_ref == "agents.live_fitness.commit_fitness_plan"]
        if (tool.created_by != _MOVE or tool.evidence_id not in support or tool.verification_status != "VERIFIED"
                or tool not in state.evidences or not any(
                    node.status == "ADOPTED" and node.owner == _MOVE and node.artifact_version == result.artifact_version
                    and tool.evidence_id in node.evidence_ids for node in state.judgments)):
            raise ValueError("unverified action")
        proof = check_activity(source, iso, list(DAYS)[actual.weekday()], len(windows), minutes, plan)
        if (not proof or proof["activities"] != windows or not _activity_times_match(result.chat_message, windows)
                or not activity_explanation_matches(duty, plan, result.chat_message, len(windows), minutes)):
            raise ValueError("different activity")
        _check_mentioned_dates(result.chat_message, state.calendar_today, actual)
        entry["periodic_execution"] = dict(proof, artifact_id=result.artifact_id,
                                            artifact_version=result.artifact_version, evidence_id=tool.evidence_id)
    except _INVALID:
        entry["schedule_review_pending"] = True
