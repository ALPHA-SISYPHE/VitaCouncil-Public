"""真实服务与 Mock 服务共用同一套接口。

| 入口 | 协议中的 HTTP 路由 |
|---|---|
| run_single_expert | POST /api/experts/{expert_id}/run |
| start_chat | POST /api/chat/start |
| follow_up_chat | POST /api/chat/{id}/follow-up |
| forget_chat | DELETE /api/chat/{id} |
| get_trace | GET /api/chat/{id}/stream 与 /snapshot |
| submit_clarification | POST /api/chat/{id}/clarify |
| update_condition | POST /api/chat/{id}/condition |

同步/线程语义：start_chat 立即返回 running 快照，推进在后台线程执行；
其余入口同步执行并把结果写回会话；HTTP 层只需返回 session_id 与 status。
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date

from core.engine import Engine, EngineLimits, ExpertRegistryLike
from core.group_reply import ReplyTarget, attach_input, resolve_reply
from core.isolation import business_fields, isolation_status
from core.model_client import ModelCallManager, install_manager
from core.profile import ProfileManager
from core.schemas import (
    ClarificationAnswer, ClarificationRequest, ConditionUpdate, ExpertId, ExpertResult, ProfilePatch,
    SessionEvent, SessionSnapshot, StartChatRequest, UserHealthProfile,
)
from core.session import (
    FollowUpContext, InvalidSessionState, SessionNotFound, SessionState, SessionStore, TerminalSessionError,
)

FOLLOW_UP_TEXT_LIMIT = 8000
_FOLLOW_UP_HISTORY_ITEMS = 8
_FOLLOW_UP_HISTORY_CHARS = 12000
_USER_STOP = "已停止这一轮。可以接着补充要求，或重新安排。"

TraceSlice = tuple[list[SessionEvent], bool]


class _Runner:
    """把一次会话推进放到后台线程。测试可换成同步执行器，避免依赖时序。"""

    def submit(self, work: Callable[[], None]) -> None:
        thread = threading.Thread(target=work, name="vita-session", daemon=True)
        thread.start()


class InlineRunner(_Runner):
    """同步执行器：调用返回时会话已推进到终态，供测试与脚本使用。"""

    def submit(self, work: Callable[[], None]) -> None:
        work()


class EngineService:
    """真实引擎服务。专家通过 B 的注册表适配接口调用。"""

    def __init__(self, registry: ExpertRegistryLike | None = None, *,
                 model_manager: ModelCallManager | None = None,
                 store: SessionStore | None = None,
                 limits: EngineLimits | None = None,
                 runner: _Runner | None = None,
                 clock: Callable[[], date] | None = None,
                 clarification_timeout: float | None = 60.0, team_writer: Callable | None = None,
                 coordinator: bool = False, course_coordinator: bool = False,
                 solo_request_limit: int | None = None) -> None:
        # 独立咨询和群聊分开计数。嵌入式调用可沿用专业工具循环本身的上限。
        if solo_request_limit is not None and (type(solo_request_limit) is not int or solo_request_limit < 1):
            raise ValueError("单聊请求上限须为正整数")
        self.solo_request_limit = solo_request_limit
        if registry is None:
            from agents.registry import create_real_registry
            registry = create_real_registry()
        self.store = store or SessionStore()
        self.engine = Engine(self.store, registry, model_manager=model_manager, limits=limits,
                             team_writer=team_writer, coordinator=coordinator,
                             course_coordinator=course_coordinator)
        self.model_manager = self.engine.model_manager
        self.runner = runner or _Runner()
        self._clock = clock or date.today
        self._clarification_timeout = clarification_timeout

    # ------------------------------------------------------------ 1. 单兵
    def run_single_expert(self, expert_id: str, profile: UserHealthProfile) -> ExpertResult:
        """只调用被点名的一位专家，返回其完整结果。"""
        return self.engine.run_single(expert_id, self._normalize(profile))

    # ------------------------------------------------------------ 2. 群聊启动
    def start_chat(self, profile: UserHealthProfile, *, mode: str = "dynamic",
                   eval_mode: bool = False, use_memory: bool = False,
                   intervention: ConditionUpdate | Mapping | None = None) -> SessionSnapshot:
        """立即返回 running 快照，后台继续推进。"""
        request = StartChatRequest(profile=self._public_input(profile), mode=mode, use_memory=use_memory)
        update = self._as_update(intervention) if intervention is not None else None
        today = self._clock()
        if update is not None:
            ProfileManager.start(request.profile, today=today).validate_patch(update.structured_patch)
        state = self.store.create(request.profile, mode=request.mode,
                                  use_memory=request.use_memory and not eval_mode, eval_mode=eval_mode,
                                  today=today)
        state.intervention = update
        if self.engine.coordinator and state.mode == "dynamic" and not eval_mode:
            attach_input(state, state.profile.raw_text)
            self.engine._record_immediate_alerts(state, state.profile.raw_text)
        snapshot = self.store.snapshot(state.session_id)
        self._submit(state)
        return snapshot

    def _review_source(self, parent, isolated):
        """只读轮次仅传递原件位置。重新沿父链定位，不从咨询产物、历史文字或旧执行许可恢复。"""
        entry, plan = parent.entry_profile, parent.final_plan
        key = entry.get("review_source")
        if not key or any(entry.get(k) for k in ("calendar_hold", "redated_menu", "draft_for_edit")):
            return parent
        scope = entry.get("team_scope") or {}
        if (parent.status != "completed" or not plan or parent.published_menu_id or parent.published_activity_basis
                or plan.meal_plan or plan.exercise_and_schedule or plan.unresolved_conflicts or plan.quarantine_notes
                or parent.immediate_alerts or parent.exercise_reassessment_required or parent.quarantined_claims
                or parent.quarantined_text or parent.quarantined_evidence or parent.pending_conditions
                or any((isolated.evidence, isolated.missing, isolated.text, isolated.judgments))
                or any(entry.get(k) for k in ("hold_activity", "cancelled_by_change", "pending_labs", "unclear_change",
                                              "invalid_scope", "clinical_review", "requires_safety_review"))
                or not (entry.get("direct_reply") or scope.get("ask_only") is True and scope.get("safety") == "screened")
                or parent.condition_changes and entry.get("last_change", {}).get("disposition") != "consult"):
            return parent
        from core.group_reply import _ancestor_path
        try:
            origin, paused = _ancestor_path(self.store, parent, key)
        except (SessionNotFound, ValueError):
            return parent
        before, after = business_fields(origin.profile), business_fields(parent.profile)
        # 对话内容可以改变，事实、时段和权限不可悄悄回退。
        before["raw_text"] = after["raw_text"]
        return origin if not paused and before == after else parent

    def _review_tip(self, parent, review_id, revision):
        """同一复核原件之后仅有连续只读追问时，记下受理时的最新轮，保留用户实际选择的父轮。"""
        tip = parent.session_id
        scope = getattr(self.store, "scopes", {}).get(tip)
        if not scope or not self.store.has_dependants(tip, []):
            return tip
        from core.local_archive import decode_turn
        archive = self.store.archive
        rows = archive.list(scope.owner, scope.conversation)
        index = next((i for i, r in enumerate(rows) if r["key"] == tip), len(rows))
        for row in rows[index + 1:]:
            if row["parent"] != tip or row["kind"] != "team" or row["status"] != "completed":
                break
            saved = archive.get(row["key"], scope.owner)
            if not saved:
                break
            turn = decode_turn(saved["data"])
            entry = turn.entry_profile
            if (entry.get("agenda_revision") != revision or entry.get("agenda_changes")
                    or entry.get("offer_declined") or entry.get("review_source") != review_id):
                break
            isolated = isolation_status(turn.conflicts, turn.evidences, turn.judgments)
            if self._review_source(turn, isolated).session_id != review_id:
                break
            tip = turn.session_id
        return tip

    def follow_up_chat(self, session_id: str, text: str, *, reply_to: ReplyTarget | None = None,
                       offer_id: str | None = None) -> SessionSnapshot:
        """在同一对话下启动新一轮，保留原会诊的终态、证据链及回放。"""
        if not isinstance(text, str) or not text.strip() or len(text) > FOLLOW_UP_TEXT_LIMIT:
            raise ValueError(f"追问须为 1 至 {FOLLOW_UP_TEXT_LIMIT} 字的非空文字")
        with self.store.lock(session_id):
            parent = self.store.get(session_id)
            if not parent.terminal:
                raise FollowUpNotReady("请先完成本轮会诊或回答当前澄清问题")
            from core import commissions
            if offer_id and (reply_to or parent.entry_profile.get("used_offer") or self.store.has_dependants(session_id, [])
                    or not commissions.match(getattr(parent.final_plan, "service_offer", None), offer_id, text)):
                raise FollowUpNotReady("这条提议已更新，请按当前安排继续。")
            isolated = isolation_status(parent.conflicts, parent.evidences, parent.judgments)
            from core.agenda import inherit_temporary, without_occupancy
            data = business_fields(without_occupancy(parent.profile))
            data["raw_text"] = text
            source = self._review_source(parent, isolated)
            review = isolated if source is parent else isolation_status(source.conflicts, source.evidences, source.judgments)
            retained = None
            if source.entry_profile.get("calendar_hold") or source.entry_profile.get("redated_menu"):
                from core.menu_redating import previous_after_hold
                retained = previous_after_hold(source, review)
                if retained:
                    # 仅用已经逐餐复核的原发布版。保留本轮已核实的预算等新事实和旧轮的失败记录。
                    data["plan_start_date"] = retained.meal_basis["start_date"]
            elif source is not parent and source.published_menu_id and source.published_activity_basis:
                # 澄清中转为答疑时，父链直接指向原发布轮。复用同一来源校验，绝不从问答复原餐次。
                original = self._follow_up_context(source, review)
                if original.meal_basis and original.activity_basis:
                    retained = original
            # 暂缓的联合表只作下一次明确改期的复核原件。普通追问、点名和引用均看不到生效表。
            held_period = retained if retained and retained.activity_basis else None
            context = self._follow_up_context(parent, isolated, retained=None if held_period else retained)
            from core.report_state import carried_history, report_follow_up
            context = report_follow_up(carried_history(context, parent), text, parent.profile)
            for key in ("constraints", "goals", "dietary_preferences", "medications"):
                data[key] = [item for item in data[key] if not isolated.repeats(item)]
            # 澄清记录由引擎拼接提问与回答。问题出自助手，不能原样进入用户来源。
            answers = parent.clarification_answer or {}
            combined = "；".join(f"{q}：{a}" for q, a in answers.items())
            if combined in data["constraints"]:
                data["constraints"].remove(combined)
                data["constraints"].extend(a for a in answers.values() if not isolated.repeats(a))
            if context.meal_basis and data["daily_budget_rmb"] is None:
                # 入口抽取遗漏时，上一份通过目录审查的餐单也可能有可追溯的预算。
                data["daily_budget_rmb"] = context.meal_basis["daily_budget_rmb"]
            if context.activity_basis:
                limits = context.activity_basis["constraints"]
                quote = limits.get("knee_injury_quote")
                if (limits.get("knee_injury") is True and isinstance(quote, str) and quote.strip()
                        and quote in parent.profile.raw_text and not isolated.repeats(quote)
                        and quote not in data["constraints"]):
                    data["constraints"].append(quote)
            self._carry_measurement_sources(parent, data, isolated)
            profile = UserHealthProfile.model_validate(data)
            # 在父轮锁内完成关联，删除和新建分支不能交错产生悬空关联。
            today = self._clock()
            start = date.fromisoformat(profile.plan_start_date)
            # 首日未核准时，画像里的缺省日期不能证明一份尚未发布的计划已经过期。
            pending_start = (parent.entry_profile.get("coordinator") and not parent.eval_mode
                             and not parent.calendar_locked and not parent.entry_profile.get("calendar")
                             and "plan_window" in parent.entry_profile.get("pending_fields", ())
                             and parent.final_plan and not parent.final_plan.meal_plan
                             and not parent.final_plan.exercise_and_schedule and not parent.published_menu_id
                             and not parent.published_activity_basis and not context.archived_window
                             and not context.meal_basis and not context.activity_basis
                             and not context.published.get("meals") and not context.published.get("activity"))
            if not pending_start and (today - start).days >= (profile.plan_days or 7):
                # 过去的食谱、临时锁餐和训练只供回顾。长期饮食限制仍沿用已核实的原始引文。
                context = context.for_new_period(start.isoformat())
            # A stopped first question that never finished intake has no plan or
            # confirmed facts to revise. Retain the conversation link and safety
            # context, but let the new request establish its own dates and scope.
            fresh = self._stopped_before_intake(parent)
            if fresh:
                profile = UserHealthProfile(raw_text=text)
            draft = None
            if source.entry_profile.get("draft_for_edit") and not context.archived_window:
                from core.coordinator import interrupted_menu
                draft = interrupted_menu(source, review)
            review_id = source.session_id if (draft or held_period) and not context.archived_window else None
            reference = (resolve_reply(self.store, parent, reply_to, prior=context, review_id=review_id)
                         if reply_to is not None else None)
            if reference and reference.get("paused_activity"):
                # 锁定的是这条历史安排。旧助手的答复可能含原训练或通勤提示，不再作为续问材料。
                context = replace(context, history=tuple(row for row in context.history if row["role"] == "user"),
                                  activity_basis=None, can_focus=False,
                                  published={k: v for k, v in context.published.items()
                                             if k not in {"activity", "actual_activity", "recent_dialogue"}})
            state = self.store.create(profile, mode=parent.mode, use_memory=False, today=today)
            if self.engine.coordinator and state.mode == "dynamic" and not parent.eval_mode:
                attach_input(state, text, reference)
                if getattr(parent.final_plan, "service_offer", None):
                    parent.entry_profile["used_offer"] = True
                commissions.inherit(parent, state, text)
            if fresh:
                state.entry_profile["fresh_after_stop"] = True
            elif (not review_id and parent.entry_profile.get("coordinator") and not parent.calendar_locked
                  and not context.meal_basis and not context.activity_basis and not context.archived_window
                  and not context.published.get("meals") and not context.published.get("activity")
                  and not parent.entry_profile.get("calendar") and not parent.profile.plan_days
                  and not parent.entry_profile.get("pending_fields")):
                # 一段对话的第一次排期可能在寒暄或答疑之后，不能锁死在聊天开始当天。
                state.entry_profile["first_plan"] = True
            # 本轮是拷贝，不等于用户在表单中锁定了日期。
            state.calendar_locked = parent.calendar_locked
            state.follow_up = context
            inherit_temporary(parent, state)
            if review_id:
                state.entry_profile["review_source"] = review_id
                state._agenda_parent = self._review_tip(parent, review_id, state.entry_profile.get("agenda_revision"))
            if held_period and review_id:
                state._held_period = replace(held_period, parent_session_id=parent.session_id, history=context.history,
                                             published_session_id=held_period.published_session_id or held_period.parent_session_id)
            if draft:
                state._draft_menu = draft
            if not fresh and self.engine.coordinator and not parent.eval_mode:
                from core.periodic_followup import inherit_periodic_windows
                inherit_periodic_windows(parent, state, isolated)
            if context.published.get("activity_hold"):
                state.entry_profile["hold_activity"] = True
            if parent.entry_profile.get("schedule_review_pending") and not context.archived_window:
                state.entry_profile["schedule_review_pending"] = True
                state.entry_profile["pending_schedule_anchor"] = (
                    parent.entry_profile.get("pending_schedule_anchor") or parent.calendar_today.isoformat())
            if pending := parent.entry_profile.get("pending_labs"):
                # 旧周归档不代表用户已确认有争议的检验结果。
                state.entry_profile["pending_labs"] = pending
                state.entry_profile["pending_fields"] = ["labs"]
            if parent.entry_profile.get("pending_fields") and not context.archived_window:
                pending = [key for key in parent.entry_profile["pending_fields"]
                           if not (retained and key == "plan_window")]
                if pending:
                    state.entry_profile["pending_fields"] = pending
        if self.engine.coordinator and state.mode == "dynamic" and not state.eval_mode:
            # 即使工作线程仍在排队，HTTP 回执也要立即带回独立的本地安全提醒。
            self.engine._record_immediate_alerts(state, text)
        snapshot = self.store.snapshot(state.session_id)
        self._submit(state)
        return snapshot

    @staticmethod
    def _stopped_before_intake(parent: SessionState) -> bool:
        if (parent.stop_reason != _USER_STOP or not parent.entry_profile.get("interactive")
                or parent.follow_up or parent.entry_profile.get("attempted") or parent.dispatch_logs
                or parent.condition_changes or parent.pending_conditions or parent.immediate_alerts
                or parent.profile_manager.submitted != {"raw_text"} or len(parent.profile.raw_text) > 600):
            return False
        from agents.safety_redflags import safety_alerts
        return not safety_alerts(parent.profile.raw_text)

    def forget_chat(self, session_id: str) -> list[str]:
        """清除服务端内存中的对话和未共享前轮，不重写已发布的事件。"""
        try:
            return self.store.forget(session_id)
        except InvalidSessionState as exc:
            raise FollowUpNotReady(str(exc)) from exc

    @staticmethod
    def _carry_measurement_sources(parent: SessionState, data: dict, isolated) -> None:
        """只把可复核的本人原文片段交给下一轮，不复制助手结论、诊断或旧证据编号。"""
        if parent.final_plan is None:
            return
        # 已有结构化 labs/age 等字段直接由画像传递。没有入表的原话数值需要保留
        # 原始单位及主体，供风险工具与引擎用同一份 profile.constraints 独立复核。
        retained = list((parent.profile.model_extra or {}).get("continued_user_inputs", [])
                        if parent.follow_up else [])
        retained = [row for row in retained if row["quote"] in data["constraints"]]
        adopted = set(parent.final_plan.adopted_judgment_ids)
        cited = {eid: node.topic.partition(".")[0] for node in parent.judgments if node.node_id in adopted
                 and node.owner == ExpertId.RISK_AUDITOR
                 and node.topic in {"uric_acid.assessment", "glucose.assessment", "blood_pressure.assessment"}
                 for eid in node.evidence_ids}
        from tools.report_text import report_changes
        report_lines = [line for line in parent.profile.raw_text.splitlines() if line.startswith("· 项目 ")] if (
            report_changes(parent.profile.raw_text)) else []
        pending = {domain for group in parent.entry_profile.get("pending_labs", ()) for domain in group}
        for item in parent.evidences:
            if cited.get(item.evidence_id) in pending:
                # 更正原话里可能同时出现新旧值。条件性说明不产生可沿用的新测量凭据。
                continue
            if item.snippet and any(item.snippet in line for line in report_lines):
                # 报告逐行留有完整原文，重复保存短引会在更正时成为孤立旧值。
                continue
            if (item.evidence_id not in cited or item.source_type != "USER_INPUT"
                    or item.verification_status != "VERIFIED" or item.evidence_id in isolated.evidence
                    or item.source_ref != "conversation.user_input[0]"
                    or item.snippet not in parent.profile.raw_text or isolated.repeats(item.snippet)
                    or item.snippet in data["constraints"]):
                continue
            data["constraints"].append(item.snippet)
            retained.append({"session_id": parent.session_id, "source_ref": "profile.raw_text",
                             "domain": cited[item.evidence_id],
                             "quote": item.snippet})
        if retained:
            data["continued_user_inputs"] = retained

    @staticmethod
    def _follow_up_context(parent: SessionState, isolated, *, retained: FollowUpContext | None = None) -> FollowUpContext:
        from core import discussion
        history = list(parent.follow_up.history) if parent.follow_up else []
        holding = bool(parent.entry_profile.get("hold_activity"))
        if holding:
            history = [row for row in history if row["role"] == "user"]
        history += [{"role": "user", "content": parent.profile.raw_text}]
        answers = parent.clarification_answer or {}
        combined = "；".join(f"{q}：{a}" for q, a in answers.items())
        for change in parent.condition_changes:
            if change.new_condition_text == parent.profile.raw_text:
                continue
            texts = answers.values() if change.new_condition_text == combined else [change.new_condition_text]
            history.extend({"role": "user", "content": text} for text in texts)
        plan = parent.final_plan
        # 改期失败时，只有通过原件复核的 retained 可用。普通的未完成或预算回退不得重新引入失败投影。
        unavailable_prior = bool(parent.follow_up and parent.follow_up.meal_basis and (
            parent.follow_up.meal_basis.get("redated_from") or not retained and (
                parent.entry_profile.get("calendar_hold") or parent.entry_profile.get("redated_menu"))))
        if retained or (parent.entry_profile.get("redating_rolled_back") and parent.follow_up and not holding and not unavailable_prior
                and not parent.immediate_alerts and not parent.exercise_reassessment_required
                and not isolated.evidence and not isolated.missing and not parent.quarantined_claims
                and not parent.quarantined_evidence and not parent.quarantined_text):
            previous = retained or parent.follow_up
            history = history[-_FOLLOW_UP_HISTORY_ITEMS:]
            while sum(len(m["content"]) for m in history) > _FOLLOW_UP_HISTORY_CHARS:
                history.pop(0)
            return replace(previous, parent_session_id=parent.session_id, history=tuple(history),
                           published_session_id=previous.published_session_id or previous.parent_session_id)
        if (plan and (parent.entry_profile.get("direct_reply") or parent.entry_profile.get("intake_failed"))
                and not parent.artifacts
                and not parent.condition_changes and not parent.immediate_alerts and not isolated.evidence):
            history.append({"role": "assistant", "content": plan.summary_markdown})
            history = history[-_FOLLOW_UP_HISTORY_ITEMS:]
            while sum(len(m["content"]) for m in history) > _FOLLOW_UP_HISTORY_CHARS:
                history.pop(0)
            if parent.follow_up and not unavailable_prior:
                previous = parent.follow_up
                return replace(previous, parent_session_id=parent.session_id, history=tuple(history),
                               published_session_id=previous.published_session_id or previous.parent_session_id)
            return FollowUpContext(parent.session_id, tuple(history), {}, can_focus=True)
        pending_time = (plan and parent.entry_profile.get("schedule_review_pending")
                        and not parent.condition_changes and not plan.unresolved_conflicts
                        and not plan.meal_plan and not plan.exercise_and_schedule
                        and not plan.risk_redlines and not plan.uncertainty_clinic_list
                        and not parent.progress.failed and not parent.progress.degraded)
        skipped_edit = parent.entry_profile.get("confirm_edit") and (
            parent.clarification_skipped or parent.entry_profile.get("deferred_choice"))
        ask = parent.entry_profile.get("question") if skipped_edit else getattr(plan, "next_question", None)
        question = {}
        if ask and not isolated.repeats(ask["question"]):
            question["question"] = ask["question"]
            if ask.get("options") and not any(isolated.repeats(t) for t in ask["options"]):
                question["question_options"] = list(ask["options"])
        if ((plan is None or pending_time or skipped_edit) and parent.follow_up and not unavailable_prior and not parent.immediate_alerts
                and not isolated.evidence and not parent.quarantined_claims):
            # 未形成终版的一轮不获得写入权。下一轮可从最近核准的材料复算，
            # 已接收的新事实仍从当前画像读取，不能回落到早期画像。
            previous = parent.follow_up
            if skipped_edit:
                # 暂缓只保留最新的澄清语境，已有成果与新一轮的执行权限分别核对。
                previous = replace(previous, published={**{k: v for k, v in previous.published.items()
                                    if k not in {"question", "question_options"}}, **question})
            if holding:
                previous = replace(previous, published={**{k: v for k, v in previous.published.items()
                                    if k not in {"activity", "actual_activity", "recent_dialogue"}}, "activity_hold": True})
            return replace(previous, parent_session_id=parent.session_id,
                           published_session_id=(parent.follow_up.published_session_id
                                                 or parent.follow_up.parent_session_id),
                           exercise_reassessment_required=parent.emergency_reassessment,
                           activity_basis=(None if parent.exercise_reassessment_required or holding
                                           else parent.follow_up.activity_basis),
                           history=tuple(history[-_FOLLOW_UP_HISTORY_ITEMS:]), can_focus=False)
        published = {"activity_hold": True} if holding else {}
        if holding:
            from tools.planning_review import digest
            prior = parent.follow_up.published if parent.follow_up else {}
            if prior.get("activity_hold"):
                if anchor := prior.get("activity_anchor"):
                    published["activity_anchor"] = anchor
            else:
                published["activity_anchor"] = digest(parent.condition_changes[-1].new_condition_text
                                                     if parent.condition_changes else parent.profile.raw_text)
        meal_basis = None
        if plan is not None:
            from core.discussion import retain_messages
            if dialogue := retain_messages(parent, isolated):
                published["recent_dialogue"] = dialogue
            published.update(question)
            adopted = set(plan.adopted_judgment_ids)
            claims = [node for node in parent.judgments if node.node_id in adopted
                      and not isolated.repeats([node.topic, node.claim])]
            replies = [f"{node.topic}：{node.claim}" for node in claims]
            # 普通答疑可能没有可采纳的判断。保留公开解释，使下一问能指代它，
            # 但不将助手文字混进用户来源、约束、可计算方案或本轮证据。
            if not plan.unresolved_conflicts and not plan.quarantine_notes:
                cards = discussion.visible(parent) if discussion.enabled(parent) else None
                names = {ExpertId.NUTRITIONIST: "营养", ExpertId.RISK_AUDITOR: "风控",
                         ExpertId.FITNESS_SCHEDULE: "行动"}
                latest = {row.expert_id: row for row in parent.artifacts}
                for expert, result in latest.items():
                    if cards is not None and (result.artifact_id not in cards
                            or getattr(result, "group_post", None) or holding and expert == ExpertId.FITNESS_SCHEDULE):
                        continue
                    if (expert in parent.progress.failed | parent.progress.degraded
                            or result.artifact_id in parent.invalidated_artifacts or result.uncertainties
                            or isolated.repeats(result.chat_message)):
                        continue
                    audit = getattr(result.structured_artifact, "planning_audit", {}) or {}
                    if (not isinstance(audit, dict) or audit.get("validation_status") == "needs_revision"
                            or audit.get("recheck_only") or audit.get("pause_reason") == "prior_self_emergency"
                            or audit.get("uncommitted_constraint_update") or audit.get("turn_outcome") == "rejected"):
                        continue
                    if (expert == ExpertId.NUTRITIONIST and result.artifact_id != parent.published_menu_id
                            and any(day.meals for day in result.structured_artifact.daily_plans.values())):
                        # 未发布的餐单即使没有判断或证据，也不能把草稿当成普通答疑。
                        continue
                    if (audit.get("reason") == "consultation"
                            or audit.get("turn_outcome") == "answer_only"
                            or (not result.judgments and not result.evidences and not result.conflicts)):
                        replies.append(f"{names[expert]}答疑：{result.chat_message}")
            if (parent.entry_profile.get("coordinator") and getattr(plan, "reply_source", None) == "team_model"
                    and not plan.quarantine_notes and not isolated.repeats(plan.summary_markdown)):
                # 续问指向实际读到的回答。助手文字不进入画像、证据或编辑依据。
                history.append({"role": "assistant", "content": plan.summary_markdown})
            elif replies:
                history.append({"role": "assistant", "content": "\n".join(replies)})
            published["risk"] = {
                "redlines": list(plan.risk_redlines),
                "to_confirm": list(plan.uncertainty_clinic_list),
            }
            if claims and any(published["risk"].values()):
                # 输出清单没有引用编号，按已采用的判断记录来源领域。只存索引，不复制原文。
                published["risk_sources"] = {
                    key: [sorted({node.topic.partition(".")[0] for node in claims
                                  if node.owner == ExpertId.RISK_AUDITOR and line in node.claim})
                          for line in values]
                    for key, values in published["risk"].items()
                }
            if plan.meal_plan is not None:
                # 历史展示始终取终版。可编辑副本仅来自确已发布的同一版本。
                published["meals"] = {
                    day: [{"time": f"{meal.start_time}–{meal.end_time}", "foods": list(meal.foods),
                           **({"pending_time": meal.pending_time} if getattr(meal, "pending_time", None) else {}),
                           "cost_rmb": meal.cost_rmb, "meal_kcal": meal.meal_kcal} for meal in entry.meals]
                    for day, entry in plan.meal_plan.daily_plans.items() if entry.meals
                }
                source = next((row for row in reversed(parent.artifacts)
                               if row.artifact_id == parent.published_menu_id
                               and row.expert_id == ExpertId.NUTRITIONIST), None)
                if source is not None and source.artifact_id not in parent.invalidated_artifacts:
                    from agents.live_nutrition import published_meal_basis
                    meal_basis = published_meal_basis(parent.session_id, parent.profile, source,
                                                      plan.meal_plan, isolated,
                                                      parent.follow_up.meal_basis if parent.follow_up else None)
                    if meal_basis and getattr(plan, "canteen_checks", None):
                        published["canteen_checks"] = plan.canteen_checks
                    if meal_basis:
                        from core.delivery_summary import confirmed_pickup
                        if pickup := confirmed_pickup(parent, plan.meal_plan):
                            published["confirmed_pickup"] = pickup
            elif parent.follow_up and parent.follow_up.meal_basis and not unavailable_prior and not plan.unresolved_conflicts:
                # 降低预算后可能全周无解。留住上一次真正发布的用量供下次修正，
                # 不从刚失败的超支候选取餐位，也不把它展示为上轮已发布的计划。
                candidate = next((item for item in reversed(parent.artifacts)
                                  if item.expert_id == ExpertId.NUTRITIONIST), None)
                audit = getattr(candidate.structured_artifact, "planning_audit", {}) if candidate else {}
                prior = parent.follow_up.meal_basis
                if not prior["meals"] and not isolated.repeats(prior):
                    # 回顾旧周或仅核实情况时没有新菜单，已复核的长期限制不应随之丢失。
                    meal_basis = prior
                elif (isinstance(audit, dict) and audit.get("budget_passed") is False
                        and audit.get("based_on", {}).get("artifact_id") == prior["artifact_id"]
                        and not audit.get("uncommitted_constraint_update") and not audit.get("constraint_violations")
                        and not audit.get("unresolved_constraints") and not isolated.repeats(prior)):
                    meal_basis = prior
                    published["meal_status"] = {"budget_recheck_needed": True,
                                                "last_published_session_id": prior["session_id"]}
            if (meal_basis is None and not plan.meal_plan and not plan.unresolved_conflicts
                    and not plan.quarantine_notes and not parent.immediate_alerts
                    and ExpertId.NUTRITIONIST not in parent.progress.failed | parent.progress.degraded
                    and not (parent.follow_up and (parent.follow_up.meal_basis or {}).get("meals"))):
                # 首次只询问周期时没有可发布的餐单。这里只沿用经核对的用户约束，
                # 不给历史候选任何改餐、改价或跨期沿用餐位的权限。
                candidate = next((r for r in reversed(parent.artifacts)
                                  if r.expert_id == ExpertId.NUTRITIONIST), None)
                if (candidate and candidate.artifact_id not in parent.invalidated_artifacts
                        and (getattr(candidate.structured_artifact, "planning_audit", {}) or {})
                        .get("period_choice_required")):
                    from agents.live_nutrition import pending_meal_basis
                    meal_basis = pending_meal_basis(parent.session_id, parent.profile, candidate, isolated,
                                                    parent.follow_up.meal_basis if parent.follow_up else None)
            if plan.exercise_and_schedule is not None:
                if records := getattr(plan.exercise_and_schedule, "activity_log", None):
                    published["actual_activity"] = [{k: item[k] for k in ("date", "label", "active_min", "net_kcal")}
                                                    for item in records]
                published["activity"] = [
                    {"day": item.date or item.day_of_week, "time": f"{item.start_time}–{item.end_time}",
                     "label": item.label}
                    for item in plan.exercise_and_schedule.exercise_sessions
                ]
        # 留完整消息；对过长早期记录不截出容易丢失否定或时间限定的片段。
        retained = []
        remaining = _FOLLOW_UP_HISTORY_CHARS
        for item in reversed(history):
            content = item["content"]
            if isolated.repeats(content):
                continue
            if len(retained) >= _FOLLOW_UP_HISTORY_ITEMS:
                break
            if len(content) > remaining:
                continue
            retained.append(item)
            remaining -= len(content)
        can_focus = bool(plan is not None and not plan.unresolved_conflicts and not plan.quarantine_notes
                         and not parent.progress.failed and not parent.immediate_alerts
                         and ExpertId.RISK_AUDITOR not in parent.progress.degraded
                         and (not published.get("meals") or meal_basis)
                         and (not published.get("activity") or parent.published_activity_basis))
        paused = parent.emergency_reassessment
        scope = parent.entry_profile.get("team_scope") or {}
        screened = ()
        if (can_focus and parent.entry_profile.get("interactive") and not paused
                and scope.get("safety") == "screened" and not parent.immediate_alerts
                and not parent.condition_changes and not any(a.expert_id == ExpertId.RISK_AUDITOR
                                                           for a in parent.artifacts)):
            if not parent.follow_up and "constraints" in parent.entry_profile.get("accepted", ()):
                screened = tuple(parent.profile.constraints)
            elif parent.follow_up:
                screened = parent.follow_up.screened_constraints
        return FollowUpContext(parent.session_id, tuple(reversed(retained)), published, meal_basis,
                               None if paused or holding else parent.published_activity_basis, can_focus,
                               exercise_reassessment_required=paused, screened_constraints=screened)

    def _submit(self, state: SessionState, *, resume: bool = False) -> None:
        self.store.checkpoint(state)
        try:
            self.runner.submit(lambda: self._advance(state, resume=resume))
        except RuntimeError:
            self.engine._fail(state, "无法启动会话工作线程")

    def _advance(self, state: SessionState, *, resume: bool = False) -> None:
        with install_manager(self.model_manager), self.model_manager.activate(state.session_id):
            if resume:
                self.engine.answer_clarification(state)
            else:
                self.engine.run_chat(state)
        if state.status != "waiting_clarification":
            return
        try:
            lock = self.store.lock(state.session_id)
        except SessionNotFound:
            return
        with lock:
            if (self.store.exists(state.session_id) and state.status == "waiting_clarification"
                    and state.clarification_timer is None
                    and self._clarification_timeout is not None):
                timer = threading.Timer(self._clarification_timeout, self._expire, (state.session_id,))
                timer.daemon = True
                state.clarification_timer = timer
                timer.start()

    def cancel(self, session_id: str) -> SessionSnapshot:
        """保留本轮已完成的交流和历史计划，阻止在途结果再被采纳。"""
        with self.store.lock(session_id):
            state = self.store.get(session_id)
            if not state.terminal:
                self.engine._fail(state, _USER_STOP)
            return self.store.snapshot(session_id)

    def _expire(self, session_id: str) -> None:
        try:
            self.submit_clarification(session_id, skip=True)
        except (SessionNotFound, TerminalSessionError, ClarificationNotPending):
            pass  # 人工提交与定时跳过竞争时，只能有一个提交成功。

    # ------------------------------------------------------------ 3. 轨迹
    def get_trace(self, session_id: str, after_event_id: int = 0) -> SessionSnapshot:
        """返回完整快照。after_event_id>0 时事件只含游标之后的部分，供补读使用。"""
        return self.store.snapshot(session_id, after_event_id)

    def get_expert_activity(self, session_id: str) -> tuple[ExpertId, str, int, str | None] | None:
        """可选的当前进度，不读取完整快照，也不创建或重放事件。"""
        with self.store.lock(session_id):
            state = self.store.get(session_id)
            if state.status != "running" or state.immediate_alerts:
                return None
            return state.expert_activity

    def read_events(self, session_id: str, after_event_id: int = 0) -> TraceSlice:
        """事件与结束判断一起返回，C 的 SSE 转发直接使用。"""
        return self.store.read_since(session_id, after_event_id)

    # ------------------------------------------------------------ 4. 澄清
    def submit_clarification(self, session_id: str, answers: dict[str, str] | None = None,
                             skip: bool = False, *, text: str | None = None,
                             clarification_id: str | None = None) -> SessionSnapshot:
        """提交回答或主动跳过。两者只能选一个，其余情况按参数错误处理。"""
        answer = ClarificationAnswer(answers=answers, skip=skip, text=text)
        with self.store.lock(session_id):
            state = self.store.get(session_id)
            if state.terminal:
                raise TerminalSessionError("会话已结束")
            if state.pending_clarification is None:
                raise ClarificationNotPending("当前没有待答复的澄清问题")
            if clarification_id and clarification_id != state.pending_clarification.clarification_id:
                raise ClarificationNotPending("问题已更新，请按当前内容回答。")
            if text:
                answer.answers = {state.pending_clarification.questions[0]: text}
            if answer.answers and set(answer.answers) - set(state.pending_clarification.questions):
                raise ValueError("回答含有当前澄清未提出的问题")
            self.store.resolve_clarification(state, answer.answers, answer.skip)
            if self.engine.coordinator and state.mode == "dynamic" and not state.eval_mode:
                for text in (answer.answers or {}).values():
                    self.engine._record_immediate_alerts(state, text)
            snapshot = self.store.snapshot(session_id)
        self._submit(state, resume=True)
        return snapshot

    # ------------------------------------------------------------ 5. 条件变更
    def update_condition(self, session_id: str, new_condition_text: str,
                         structured_patch: ProfilePatch | Mapping | None = None, *,
                         reply_to: ReplyTarget | None = None) -> SessionSnapshot:
        """运行中改条件：原文必填，补丁只替换所列字段。"""
        update = ConditionUpdate(new_condition_text=new_condition_text,
                                 structured_patch=self._as_patch(structured_patch))
        with self.store.lock(session_id):
            state = self.store.get(session_id)
            if state.terminal:
                raise TerminalSessionError("会话已结束，不能再改条件")
            if reply_to is not None:
                if structured_patch is not None:
                    raise ValueError("引用回复不能附带结构化修改。")
                update.reply_to = resolve_reply(self.store, state, reply_to, prior=state.follow_up)
            self.engine.enqueue_condition(state, update.model_copy(deep=True))
            self.store.checkpoint(state)
            return self.store.snapshot(session_id)

    # ------------------------------------------------------------ 工具
    def snapshot(self, session_id: str) -> SessionSnapshot:
        return self.store.snapshot(session_id)

    def wait(self, session_id: str, timeout: float | None = None) -> SessionSnapshot:
        """等待会话结束。测试与评测脚本使用；HTTP 层不调用。"""
        self.store.get(session_id).finished.wait(timeout)
        return self.store.snapshot(session_id)

    @staticmethod
    def _public_input(profile: UserHealthProfile) -> UserHealthProfile:
        # 新会话不能靠客户端扩展隐藏用户原话中的安全资料。
        if "withdrawn_lab_span" in (profile.model_extra or {}):
            profile = profile.model_copy()
            profile.model_extra.pop("withdrawn_lab_span")
        return profile

    def _normalize(self, profile: UserHealthProfile) -> UserHealthProfile:
        return ProfileManager.start(self._public_input(profile), today=self._clock()).profile

    @staticmethod
    def _as_patch(patch: ProfilePatch | Mapping | None) -> ProfilePatch | None:
        if patch is None or isinstance(patch, ProfilePatch):
            return patch
        return ProfilePatch.model_validate(dict(patch))

    @staticmethod
    def _as_update(intervention: ConditionUpdate | Mapping) -> ConditionUpdate:
        if isinstance(intervention, ConditionUpdate):
            return intervention.model_copy(deep=True)
        return ConditionUpdate.model_validate(dict(intervention)).model_copy(deep=True)


class FollowUpNotReady(ValueError):
    """当前轮尚未封存，不能创建下一轮。"""


class ClarificationNotPending(ValueError):
    """当前会话没有待答澄清。C 对外映射为 409。"""


__all__ = [
    "ClarificationNotPending", "FollowUpNotReady", "EngineService", "InlineRunner", "SessionNotFound",
    "TerminalSessionError",
]
