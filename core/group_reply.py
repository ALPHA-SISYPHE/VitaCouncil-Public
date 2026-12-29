"""点名是偏好，引用是带来源的指代。两者都不能证明健康事实或授权执行。"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.group_thread import group_thread, public_opinion
from core.isolation import isolation_status
from core.schemas import ExpertId
from core.session import SessionNotFound

_ROLES = {"风控专家": "risk_auditor", "健康顾问": "risk_auditor", "营养师": "nutritionist", "行动教练": "fitness_schedule"}
_MENTION = re.compile(r"(?:^|[\s,，。.!！?？;；:：、])[@＠](" + "|".join(_ROLES) + r")(?![A-Za-z0-9_]|\.[A-Za-z0-9])")
_INVALID = "这条引用不属于当前对话，或原件已不可用。请取消引用后重试。"


def mentions(text: str) -> list[str]:
    from tools.report_text import without_report_rows

    if "@" not in text and "＠" not in text:
        return []
    return list(dict.fromkeys(_ROLES[m[1]] for m in _MENTION.finditer(without_report_rows(text))))


class ReplyTarget(BaseModel):
    """仅接收指针，不接收客户端转述的原文、角色、状态、任务建议或证据。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    session_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,120}$")
    kind: Literal["expert", "question", "summary", "condition"]
    artifact_id: str | None = Field(None, min_length=1, max_length=240)
    version: int | None = Field(None, ge=1)
    change_index: int | None = Field(None, ge=0)
    meal_date: str | None = Field(None, pattern=r"^\d{4}-\d\d-\d\d$")
    meal_slot: Literal["breakfast", "lunch", "dinner"] | None = None

    @model_validator(mode="after")
    def check_kind(self):
        expert = self.kind == "expert"
        if ((self.kind == "condition") != (self.change_index is not None)
                or expert != bool(self.artifact_id) or expert != (self.version is not None)
                or (self.meal_date is None) != (self.meal_slot is None) or self.meal_date and not expert):
            raise ValueError("请从原消息重新选择引用。")
        return self


def _past_stop(turn):
    return bool(turn.exercise_reassessment_required or getattr(turn.final_plan, "exercise_stop", None)
                or turn.entry_profile.get("hold_activity"))


def _ancestor_path(store, parent, target):
    """只沿当前父链向上。相同工作区、相同会话、相邻时间均不能替代父子关系。"""
    if parent.session_id == target:
        return parent, False
    stopped = _past_stop(parent)
    current = parent.follow_up.parent_session_id if parent.follow_up else None
    scope = getattr(store, "scopes", {}).get(parent.session_id)
    # 有持久档案时只检查索引。不能为了引用一条老消息载入整段病历。
    parents = {r["key"]: (r["parent"], bool(r.get("exercise_paused"))) for r in store.archive.list(scope.owner, scope.conversation)
               if r["kind"] == "team"} if scope else None
    seen = set()
    while current and current not in seen:
        seen.add(current)
        if parents is not None and current not in parents:
            break
        if parents is not None and current != target:
            current, pause = parents[current]
            stopped |= pause
            continue
        with store.lock(current):
            turn = store.get(current)
            if not turn.terminal:
                break
            if current == target:
                return turn, stopped
            stopped |= _past_stop(turn)
            current = turn.follow_up.parent_session_id if turn.follow_up else None
    raise ValueError(_INVALID)


def _ancestor(store, parent, target):
    return _ancestor_path(store, parent, target)[0]


def _safe_excerpt(state, text):
    from tools.report_text import without_report_rows

    value = " ".join(without_report_rows(text).split())
    if not value or isolation_status(state.conflicts, state.evidences, state.judgments).repeats(value):
        return ""
    return value[:240]


def _unchanged_menu_origin(store, parent, source, target, prior):
    """原件与当前餐单之间须逐轮有明确的只复核记录。即使各字段相同也不跨越重做、暂停或断链。"""
    basis = prior.meal_basis or {}
    if (not prior.can_focus or prior.archived_window or prior.exercise_reassessment_required
            or not prior.published.get("meals") or not target.meal_date
            or basis.get("session_id") != parent.session_id or basis.get("artifact_id") != parent.published_menu_id
            or not source.final_plan or not source.final_plan.meal_plan):
        return False
    expected = source.final_plan.meal_plan.daily_plans
    current, visited = parent, set()
    # 只从已验证的直接父轮读记录。限制单次请求载入的历史量，超限仍可回看原文。
    while len(visited) < 24:
        if (current.session_id in visited or current.status != "completed" or not current.final_plan
                or not current.final_plan.meal_plan or current.final_plan.meal_plan.daily_plans != expected
                or current.immediate_alerts or current.exercise_reassessment_required or current.quarantined_claims
                or current.final_plan.unresolved_conflicts or current.final_plan.quarantine_notes
                or current.progress.failed or current.progress.degraded or current.pending_conditions
                or current.published_menu_id != basis.get("artifact_id") or not basis.get("meals")):
            return False
        visited.add(current.session_id)
        card = ((group_thread(current) or {}).get("cards") or {}).get(current.published_menu_id) or {}
        if (card.get("role") != "nutritionist" or card.get("status") != "published" or card.get("blocked")
                or card.get("version") != basis.get("artifact_version")):
            return False
        if current.session_id == source.session_id:
            return current.published_menu_id == target.artifact_id and card["version"] == target.version
        previous = current.follow_up
        origin = card.get("reviewed_from") or {}
        if (card.get("source") != "review" or not previous or not previous.can_focus
                or previous.archived_window or previous.exercise_reassessment_required
                or not previous.meal_basis or not previous.published.get("meals")
                or previous.parent_session_id != origin.get("session_id")
                or previous.meal_basis.get("meals") != basis["meals"]):
            return False
        basis = previous.meal_basis
        try:
            current = _ancestor(store, current, previous.parent_session_id)
        except (SessionNotFound, ValueError):
            return False
    return False


def _retained_activity(store, parent, source, target, prior):
    """Prove an unbroken chain of read-only retains. Equal times alone never identify a release."""
    expected = source.published_activity_basis
    if (not expected or target.session_id != source.session_id
            or expected.get("artifact_id") != target.artifact_id
            or expected.get("artifact_version") != target.version or not source.final_plan
            or not source.final_plan.meal_plan or not source.final_plan.exercise_and_schedule):
        return False
    profile = source.profile.model_dump(mode="json", include=set(type(source.profile).model_fields) - {"raw_text"})
    released = source.final_plan.exercise_and_schedule.model_dump(mode="json")
    if (not released.get("exercise_sessions") or released.get("activity_log") or released.get("replaced_exercises")
            or expected.get("activity") != released):
        return False
    current, visited = parent, set()
    while len(visited) < 24:
        plan = current.final_plan
        basis = prior.activity_basis or {}
        if (not prior.can_focus or prior.archived_window or prior.exercise_reassessment_required
                or not prior.published.get("activity") or prior.published.get("actual_activity")
                or (prior.published_session_id or prior.parent_session_id) != current.session_id
                or current.session_id in visited or current.status != "completed" or not plan
                or current.immediate_alerts or current.exercise_reassessment_required or getattr(plan, "exercise_stop", None)
                or current.condition_changes or current.pending_conditions or current.invalidated_artifacts
                or current.progress.failed or current.progress.degraded or current.quarantined_claims
                or current.conflicts or plan.quarantine_notes or plan.unresolved_conflicts
                or plan.risk_redlines or plan.uncertainty_clinic_list or not plan.meal_plan
                or current.profile.model_dump(mode="json", include=set(profile)) != profile
                or plan.meal_plan.daily_plans != source.final_plan.meal_plan.daily_plans
                or plan.exercise_and_schedule != source.final_plan.exercise_and_schedule
                or basis != current.published_activity_basis
                or basis.get("session_id") != current.session_id or not basis.get("artifact_id")
                or basis != {**expected, "session_id":current.session_id, "artifact_id":basis["artifact_id"]}):
            return False
        card = ((group_thread(current) or {}).get("cards") or {}).get(basis["artifact_id"]) or {}
        if (card.get("role") != "fitness_schedule" or card.get("version") != target.version
                or card.get("status") != "published" or card.get("source") not in {"expert", "tool"}
                or card.get("blocked") or card.get("background")):
            return False
        if current.session_id == target.session_id:
            return current.published_activity_basis == expected
        visited.add(current.session_id)
        row = next((a for a in current.artifacts if a.artifact_id == basis["artifact_id"]), None)
        audit = getattr(row.structured_artifact, "planning_audit", None) if row else None
        prior = current.follow_up
        if (not prior or not prior.activity_basis or prior.parent_session_id != prior.activity_basis.get("session_id")
                or not current.entry_profile.get("reference_read_only") or not isinstance(audit, dict)
                or audit.get("mode") != "model_tool_loop" or audit.get("turn_outcome") != "retained"
                or audit.get("changed_dates") or audit.get("verification_failed") or row.revised_from):
            return False
        try:
            current = _ancestor(store, current, prior.parent_session_id)
        except (SessionNotFound, ValueError):
            return False
    return False


def resolve_reply(store, parent, pointer, *, prior=None, review_id=None):
    """对照已登记事件及最新有效版本。指针不拼接到 raw_text，也不传入 user_sources。"""
    if parent.eval_mode or parent.mode != "dynamic" or not parent.entry_profile.get("coordinator"):
        raise ValueError("只能在专家团的动态协作对话中引用消息。")
    target = ReplyTarget.model_validate(pointer)
    try:
        source, stopped = _ancestor_path(store, parent, target.session_id)
    except SessionNotFound:
        raise ValueError(_INVALID) from None
    thread = group_thread(source)
    if thread is None:
        raise ValueError(_INVALID)
    ref = dict(target.model_dump(exclude_none=True), author="user", state="context")
    text = ""
    if target.kind == "question":
        text = source.profile.raw_text
    elif target.kind == "condition":
        if target.change_index >= len(source.condition_changes):
            raise ValueError(_INVALID)
        text = source.condition_changes[target.change_index].new_condition_text
        if text == source.profile.raw_text and str(target.change_index) not in thread.get("received", {}):
            raise ValueError(_INVALID)
    elif target.kind == "summary":
        if not source.final_plan or source.status != "completed":
            raise ValueError(_INVALID)
        ref["author"] = "coordinator" if getattr(source.final_plan, "reply_source", None) in (
            "team_model", "coordinator") else "system"
        text = source.final_plan.summary_markdown
        if source is parent and source.entry_profile.get("hold_activity") and thread.get("protocol") == 2:
            from core.discussion import has_movement_request
            from core.group_safety import activity_clearance, unsafe_publication
            if (not has_movement_request(source) and not source.exercise_reassessment_required
                    and not getattr(source.final_plan, "exercise_stop", None)
                    and not source.final_plan.exercise_and_schedule and not source.final_plan.risk_redlines
                    and not source.final_plan.uncertainty_clinic_list and not source.quarantined_claims
                    and not activity_clearance(text) and not unsafe_publication(text)):
                ref["non_activity_summary"] = True
    else:
        card = thread["cards"].get(target.artifact_id)
        if (not card or target.version != card["version"] or card.get("blocked")
                or card["source"] == "review" and not card.get("reviewed_from")):
            raise ValueError(_INVALID)
        ref.update(author=card["role"], state=card["status"], source=card["source"])
        if card.get("pending_check") and ref["state"] in {"opinion", "draft"}:
            ref["pending_check"] = True
        if source is parent and thread.get("activity_hold") and public_opinion(card) and not card.get("pending_check"):
            ref["held_opinion"] = True  # 仅允许解释这条同版原话，不继承运动安排。
        text = (card.get("public_text", "") if thread.get("protocol") == 2 else
                next(r.chat_message for r in source.artifacts if r.artifact_id == target.artifact_id))
        # 仅回查本条风控后台发言。没有本版可核依据时，原文只在带警示的原位置可读。
        # 用户选中它不能令其中的建议重新取得事实或执行权限。
        if card["role"] == "risk_auditor" and card.get("background") and card.get("risk_basis") is not True:
            ref["unverified_risk"] = True
            text = ""
        candidates = card.get("meals", [])
        if card.get("verification") == "partial" or ref.get("pending_check"):
            # 原文可能提过尚未采纳的新时刻。按需引用正式餐位，不带候选建议。
            text = ""
        if target.meal_date:
            focus = [m for m in candidates if (m["date"], m["slot"]) == (target.meal_date, target.meal_slot)]
            if len(focus) != 1:
                raise ValueError(_INVALID)
        else:
            focus = candidates if len(candidates) == 1 else [m for m in candidates if m.get("changed")]
        if len(focus) == 1:
            keys = ("date", "slot", "start", "end", "title", "pending")
            if focus[0].get("pending"):
                keys = ("date", "slot", "pending")
            ref["meal"] = {k: focus[0][k] for k in keys}
        if card["status"] == "published" and candidates and prior is not None:
            basis = prior.meal_basis or {}
            if (basis.get("artifact_id") != target.artifact_id or basis.get("session_id") != source.session_id
                    or basis.get("artifact_version") != target.version or not prior.published.get("meals")
                    or prior.archived_window):
                if (_unchanged_menu_origin(store, parent, source, target, prior)
                        and ref.get("meal") and not ref["meal"].get("pending")):
                    ref["reviewed_unchanged"] = True
                else:
                    ref["state"] = "historical"
        if card["status"] == "published" and card.get("actions") and prior is not None:
            if not prior.activity_basis or source.session_id != (prior.published_session_id or prior.parent_session_id):
                if (prior.activity_basis and not stopped and card["role"] == "fitness_schedule"
                        and _retained_activity(store, parent, source, target, prior)):
                    ref["reviewed_unchanged"] = True
                    # Preserve the original pointer for navigation. Only the server uses the later release.
                    ref["retained_as"] = {k: prior.activity_basis[k] for k in ("session_id", "artifact_id", "artifact_version")}
                    ref["retained_as"]["origin"] = [source.session_id, target.artifact_id, target.version]
                else:
                    ref["state"] = "historical"
    if (source.status == "failed" or source.immediate_alerts or source.quarantined_claims
            and not (target.kind == "expert" and thread.get("protocol") == 2 and text
                     and ref["state"] == "opinion" and not stopped)):
        ref["state"] = "held"
    elif source is not parent and ref["state"] in ("context", "opinion"):
        # 暂缓期间仍在讨论同一份原件。只有已核对的公开意见可续引，旧方案本身继续停用。
        if not (source.session_id == review_id and not stopped and target.kind == "expert"
                and public_opinion(card) and not card.get("pending_check")):
            ref["state"] = "historical"
    if prior and prior.archived_window:
        ref["state"] = "historical"
    # 只从所选原件到本轮的真实父链获取停练事实。不同分支、同名计划、代问均不能触发。
    # 旧的专家答复、总结和引用预览可能还带有步行路线，停练后仅返还定位信息。
    if stopped and source.status == "completed" and not source.immediate_alerts and not source.quarantined_claims:
        activity = getattr(source.final_plan, "exercise_and_schedule", None)
        if ((target.kind == "expert" and ref["author"] == "fitness_schedule"
             and card["status"] in {"published", "opinion"})
                or (target.kind == "summary" and getattr(activity, "exercise_sessions", None))):
            ref.update(state="held", paused_activity=True)
        elif target.kind == "expert" and getattr(activity, "exercise_sessions", None):
            text = ""
    # 撤回材料、未通过候选、运动急停和旧版本只保留定位。不要给模型提供旧数字或执行提示。
    if (ref["state"] in {"context", "published", "opinion"} and not parent.exercise_reassessment_required
            and text and "体检报告（" not in text and not parent.entry_profile.get("pending_labs")):
        if excerpt := _safe_excerpt(source, text):
            ref["excerpt"] = excerpt
    return ref


def model_reference(ref):
    """只提供解释指代所需的字段，不外发会话标识和内部产物 ID。"""
    if not ref:
        return {}
    result = {k: ref[k] for k in ("author", "version", "state", "kind", "source", "excerpt", "reviewed_unchanged",
                                  "paused_activity", "pending_check")
              if k in ref}
    if ref.get("unverified_risk"):
        result.pop("excerpt", None)
        result["unverified_risk"] = True
        return result
    if meal := ref.get("meal"):
        result["meal"] = (meal if ref["state"] == "published" and not meal["pending"]
                          else {k: meal[k] for k in ("date", "slot")})
    return result


def current_reference(state):
    entry = state.entry_profile
    ref = entry.get("group_reply")
    for index in reversed(range(len(state.condition_changes))):
        if (str(index) in entry.get("group_received", {})
                or state.condition_changes[index].new_condition_text != state.profile.raw_text):
            ref = entry.get("change_replies", {}).get(str(index))
            break
    if ref and entry.get("dialogue_protocol") == 2:
        from core.group_thread import safe_pointer
        cards = ((group_thread(state) or {}).get("cards", {})
                 if ref.get("session_id") == state.session_id else None)
        return safe_pointer(state, ref, cards)
    return ref


def attach_input(state, text, ref=None):
    if roles := mentions(text):
        state.entry_profile["addressed"] = roles
    if ref:
        state.entry_profile["group_reply"] = ref
        if ref.get("paused_activity"):
            state.entry_profile["stopped_reference"] = True


def accept_interruption(state, update):
    """被采纳的插话才改变当前主答偏好，不改写原消息的引用。"""
    entry = state.entry_profile
    # 只读定位限定触发它的这一条。下一条明确修改由新的分工和用户原话独立决定。
    entry.pop("reference_read_only", None)
    entry.pop("draft_schedule_adjustment", None)
    addressed = mentions(update.new_condition_text)
    if addressed:
        entry["addressed"] = addressed
    else:
        entry.pop("addressed", None)
    if ref := getattr(update, "reply_to", None):
        entry.setdefault("change_replies", {})[str(len(state.condition_changes))] = ref
        if ref.get("paused_activity"):
            entry["stopped_reference"] = True


def current_menu_draft(state, reference):
    """消费队列时重新核对本轮整份餐单。候选本身不授予任何人写入许可。"""
    from core.engine import Engine
    from core.verification import has_catalog_support

    if (not reference or reference.get("kind") != "expert" or reference.get("state") != "draft"
            or reference.get("author") != "nutritionist" or reference.get("source") not in {"expert", "tool"}
            or reference.get("session_id") != state.session_id or reference.get("meal")
            or state.status != "running" or state.follow_up or state.final_plan or state.published_menu_id):
        return None
    latest = next((r for r in reversed(state.artifacts) if r.expert_id == "nutritionist"), None)
    if (not latest or latest.artifact_id != reference.get("artifact_id")
            or latest.artifact_id in state.invalidated_artifacts or latest.expert_id in state.replans):
        return None
    # 接收与采纳之间仍可能出现修订、撤回或隔离；按当前事件和版本重新解析服务端指针。
    try:
        pointer = ReplyTarget(**{k: v for k, v in reference.items() if k in ReplyTarget.model_fields})
        if resolve_reply(None, state, pointer) != reference:
            return None
    except ValueError:
        return None
    menu = latest.structured_artifact
    audit = getattr(menu, "planning_audit", None) or {}
    support = state.artifact_support.get(latest.artifact_id, ())
    if (not isinstance(audit, dict) or audit.get("validation_status") != "passed"
            or audit.get("delivery_verified") is not True or audit.get("publishable") is not True
            or audit.get("uncommitted_constraint_update") or audit.get("verification_failed")
            or not has_catalog_support(latest, support) or not Engine._has_verified_support(state, support)):
        return None
    return menu


def confirmed_schedule_request(state, scope, reference, proposals, prior):
    """本人新增的完整日程和本轮排表委托才可启动新任务，草稿仅定位，绝不沿用草稿中的值。"""
    from core.profile_extract import _planning_task
    if not (prior and reference and scope and state.follow_up and not state.eval_mode):
        return False
    entry, source, profile = state.entry_profile, state.follow_up, state.profile
    if (reference.get("session_id") != source.parent_session_id or reference.get("state") != "draft"
            or reference.get("author") != "fitness_schedule" or reference.get("source") != "expert"
            or reference.get("kind") != "expert" or not reference.get("artifact_id")
            or reference.get("unverified_risk") or reference.get("paused_activity")
            or source.activity_basis or source.meal_basis or source.archived_window
            or profile.labs or profile.medications or profile.health_flags or profile.fixed_schedule
            or state.exercise_reassessment_required or state.immediate_alerts or state.pending_conditions
            or any(entry.get(k) for k in ("clinical_review", "pending_labs", "pending_fields",
                   "schedule_review_pending", "hold_activity", "requires_safety_review", "stopped_reference",
                   "reference_read_only", "invalid_scope", "unclear_change"))
            or scope.get("ask_only") is not False or scope.get("safety") != "screened"
            or not scope.get("coupled") or set(scope["roles"]) != {"nutritionist", "fitness_schedule"}
            or scope.get("plan_change") or scope.get("reschedule") or scope.get("transfer")
            or not _planning_task(proposals, profile.raw_text) or not profile.plan_days
            or not 1 <= profile.plan_days <= 7):
        return False
    quote = scope.get("quote", "")
    # 角色、任务和新日程已有独立核验。附带的问题不会撤销另一句完整委托。
    if re.search(r"如果|假如|假设|只问|先不|先别|不要[安排制发写]|不排|代问", profile.raw_text):
        return False
    return any(re.search(r"排|制定|做[份个张]|发出来|列出|发到|放进", part)
               and not re.search(r"能否|是否|要不要|[?？]", part)
               for part in re.split(r"(?<=[。！？!?；;，,])", quote))


def consult_only(scope, target):
    """点名只改变主答顺序。单人写入授权对其他人只开放咨询。"""
    permission = scope.get("plan_change")
    return (scope.get("ask_only") is True or target in scope.get("read_only_roles", ())
            or bool(target and permission and target != permission.get("owner")))


def apply_preference(entry, scope, reference=None, *, continuing_schedule=False):
    """显式点名优先于建议主答，不能让引用或提及增加写权限。"""
    if not scope:
        return
    requested = entry.get("addressed", [])
    cross = (reference and reference.get("kind") == "expert" and requested
             and reference.get("author") not in requested)
    trusted_states = {"context", "published", "opinion"}
    if continuing_schedule:
        trusted_states.add("draft")
    if reference and (scope.get("ask_only") is not False or reference.get("reviewed_unchanged")
                      or reference.get("unverified_risk")
                      # 跨人引用本身只供咨询。接待已核对的独立委托只给受托人写权，
                      # 另一人被点名主答不撤销它，也不会因此取得权限。
                      or cross and not scope.get("plan_change")
                      or reference["state"] not in trusted_states
                      or (reference.get("meal") or {}).get("pending")):
        scope["ask_only"] = True
        entry["reference_read_only"] = True
    if not requested:
        return
    # 越界任务可以由协调者说明转交原因，不因点名派人代做别人的专业工作。
    assigned = scope["roles"]
    if scope.get("transfer") and not any(role in assigned for role in requested):
        return
    entry["follow_up_focus"] = requested[0] if len(requested) == 1 and (
        not set(assigned) - set(requested) and scope.get("ask_only")) else None


def preferred_role(state):
    scope = state.entry_profile.get("team_scope") or {}
    requested = state.entry_profile.get("addressed", [])
    if requested and scope and not state.eval_mode:
        if role := next((r for r in requested if r in scope["roles"]), None):
            return ExpertId(role)
        if not scope.get("transfer"):
            return ExpertId(requested[0])
    return state.follow_up_focus or scope.get("primary")


def cited_menu(state):
    """点名行动教练时，能定位的有效餐单仍须由营养方在本轮复核后才能交接。"""
    ref = current_reference(state)
    return bool(ref and ref["author"] == "nutritionist" and ref["state"] == "published"
                and state.follow_up and state.follow_up.meal_basis and state.follow_up.published.get("meals"))
